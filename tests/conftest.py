"""
全局测试配置和 Fixture
"""

import sys
import os
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

# 自动添加项目根目录到 sys.path
_project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

# T19/T01：以下不是 pytest 用例，而是需要真实服务/参数的“手工 E2E 脚本”，
# 它们在**模块级**就执行 argparse 或发起 HTTP 请求 —— pytest 一收集就会
# SystemExit / 连不上 localhost:8080 / 依赖缺失，导致整套测试无法收集。
# 显式跳过收集；手工运行方式写在各自文件头部。
collect_ignore = [
    "stress_test.py",              # FUSE 手工压测（模块级建目录）
    "test_zentrim_api.py",         # 模块级 argparse + 对运行中服务发请求
    "test_subagent_presets.py",    # 依赖 PRESET_ROLES（运行期配置）
    "test_subagent_presets_api.py",
    "test_subagent_summary.py",
]


# ── R1b-B5 退出路径登记（DEPRECATED，短期兼容，行为一字不改）────────────────
# real_db 的「扫描 sys.modules，把所有本仓库模块上的 SessionLocal 名字统一
# patch 成 in-memory 测试工厂」是 B2 委托层落地前的历史兼容机制：全仓 250+ 处
# 存量调用点在调用时仍依赖它把会话指向 in-memory SQLite。方案附录 A §A.7
# （2026-12-05 CI 等价全量对照实测）明确：委托层必须先与存量共存，real_db
# 退役只能在其后「按调用方清单逐个迁移」，不能靠 B5「新测试不用它」一步抹掉。
#
# 删除期限 = R5 之后另立 PR，按调用方清单逐个迁移；新测试禁止复用。
# B5 新增的 isolated_runtime / app_db 与 tests/test_explicit_layers.py 走
# create_test_runtime + ContextVar 委托的显式分层，不复用本 fixture、不 patch
# sys.modules。本登记只加注释 / docstring / 可查询常量，不改任何断言、不动
# sys.modules 扫描逻辑、不改 fixture 行为，保证零新增红、零新增 skip。
REAL_DB_RETIREMENT_NOTICE = (
    "real_db: 短期兼容，删除期限 = R5 之后另立 PR，按调用方清单逐个迁移；"
    "新测试禁止复用（改用 isolated_runtime / app_db 的显式分层）。"
    "依据：方案附录 A §A.7（B2 委托层必须与 real_db 存量共存）。"
)


@pytest.fixture
def real_db():
    """P1.4: 真实 SQLite in-memory 数据库 fixture。

    .. deprecated:: R1b-B5
       短期兼容，删除期限 = R5 之后另立 PR，按调用方清单逐个迁移；新测试禁止复用。
       退出路径全文见模块级 ``REAL_DB_RETIREMENT_NOTICE`` 与上方注释。
       新测试请改用 ``isolated_runtime`` / ``app_db`` 显式分层：B2
       ``create_test_runtime(tmp_path)`` + ``set_runtime/reset_runtime``，不
       patch ``sys.modules``、不触发本 fixture 的扫描兼容机制。依据：方案附录
       A §A.7 与 R1b-B5 退出路径登记。

    替代 mock_db，让测试跑真实的 SQL（commit/rollback/foreign keys/JSON 列等），
    同时不依赖外部 MySQL/Redis 服务。

    默认 opt-in：只在显式声明 `def test_x(real_db):` 时才使用。
    CI 策略：`pytest -m "not real_db"` 跑全套；`real_db` 用例仅 main 分支必跑。

    用法示例：
        def test_user_creation(real_db):
            db = real_db()
            user = User(username="alice", password_hash="x", salt=None)
            db.add(user)
            db.commit()
            assert db.query(User).count() == 1
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    # 延迟导入：避免 conftest.py 加载时触发 main.py 副作用
    from models.database import Base

    # 确保所有模型都被 import（Base.metadata 才能识别全部表）
    # 这些 import 触发 model class 注册到 Base
    from models import database as _db_mod  # noqa: F401
    from models.agent_profile import AgentProfile  # noqa: F401
    from models.agent_buffer import AgentBuffer  # noqa: F401
    from models.group import Group, GroupMember, GroupMessage, GroupMoments  # noqa: F401
    from models.fehub import FePublish, AppData  # noqa: F401
    from models.organization import Organization  # noqa: F401
    from models.zentrim import ZentrimEntry, ZentrimTimeline, ZentrimTimelineEntry, ZentrimReference  # noqa: F401
    from models.kaoxiang_models import KaoxiangKaodian  # noqa: F401

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,  # 共享单连接：让多次 SessionLocal() 看到同一份 in-memory DB
    )
    Base.metadata.create_all(bind=engine)
    TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    # 模拟 SessionLocal 工厂：返回新 session（与真实 SessionLocal 行为一致）
    def session_factory():
        return TestSessionLocal()

    # Patch 所有 import SessionLocal 的位置（与服务模块级 import 兼容）。
    # T19a：仓库里 40+ 个模块在 import 时把 SessionLocal 绑到本地名字上，只 patch
    # 三五个模块会让其余模块（如 routers/*）继续连真实 MySQL —— 在无 MySQL 的
    # 环境里表现为 ConnectionRefused / 0 行导致 404。这里扫描 sys.modules，把
    # 所有本仓库模块上的 `SessionLocal` 名字统一替换成测试工厂。
    import sys as _sys
    from contextlib import ExitStack

    _repo_prefix = _project_root.replace("\\", "/").lower() + "/"
    with ExitStack() as stack:
        for _name, _mod in list(_sys.modules.items()):
            if _mod is None or _name.startswith(("tests", "_pytest", "pytest")):
                continue
            _file = getattr(_mod, "__file__", None)
            if not _file:
                continue
            _norm = _file.replace("\\", "/").lower()
            if _repo_prefix not in _norm:
                continue
            if getattr(_mod, "SessionLocal", None) is None:
                continue
            try:
                stack.enter_context(patch.object(_mod, "SessionLocal", session_factory))
            except Exception:  # 只读属性/异常模块跳过，不影响其余 patch
                continue
        yield session_factory


# ── R1b-B5：新测试显式分层 fixtures（不复用 real_db / 不 patch sys.modules）──
# 与上方 real_db 退出路径登记配套：新测试一律走这里。会话来源由 B2 的
# ContextVar 薄委托在调用时解析当前 Runtime，因此不需要（也不允许）扫描
# sys.modules 去替换模块级 SessionLocal 名字。

@pytest.fixture
def isolated_runtime(tmp_path):
    """R1b-B5：为单个测试构造独立的 per-test Runtime（临时 SQLite）。

    基于 B2 ``create_test_runtime(tmp_path)`` + ``set_runtime/reset_runtime``
    （B4 ``test_runtime_singletons.py`` 的显式分层写法）。**不复用 real_db**、
    **不 patch sys.modules**：``SessionLocal()`` 经 ContextVar 委托解析到本
    runtime 的临时 engine，绕过 real_db 那套 sys.modules 扫描兼容机制。

    teardown：``reset_runtime`` 还原 ContextVar；dispose 两个临时 engine（不
    close 任何业务单例 —— 与 B4 fake-close 边界一致，不碰真实服务）。
    """
    import app_runtime

    rt = app_runtime.create_test_runtime(tmp_path / "isolated")
    token = app_runtime.set_runtime(rt)
    try:
        yield rt
    finally:
        app_runtime.reset_runtime(token)
        rt.db.engine.dispose()
        rt.kaoxiang.engine.dispose()


@pytest.fixture
def app_db(isolated_runtime):
    """R1b-B5：暴露 ``isolated_runtime.db`` 的 session factory。

    与 ``isolated_runtime.db.engine`` 同源（``create_database`` 里
    ``session_factory`` 绑定到同一 engine）；新测试用它读写临时库，不碰模块级
    ``_default_db``。
    """
    return isolated_runtime.db.session_factory


@pytest.fixture
def mock_db():
    """Mock 数据库 SessionLocal，返回 MagicMock 实例。

    使用方式：
        def test_something(mock_db):
            from models.database import SessionLocal
            # SessionLocal() 返回 mock_db.session
            mock_db.session.add.assert_called_once()
    """

    mock_session = MagicMock()
    mock_session.add = MagicMock()
    mock_session.commit = MagicMock()
    mock_session.close = MagicMock()

    with patch("models.database.SessionLocal", return_value=mock_session):
        # 同时 patch 各 service 中 import 的 SessionLocal（模块级 import 需要单独 patch）
        with patch("services.llm_service.SessionLocal", return_value=mock_session):
            with patch("services.permission_service.SessionLocal", return_value=mock_session):
                    with patch("services.agent_executor.SessionLocal", return_value=mock_session):
                        yield mock_session


@pytest.fixture
def mock_httpx_client():
    """Mock httpx.AsyncClient，返回可控制响应的 client 实例。

    用法：
        def test(mock_httpx_client):
            mock_httpx_client["set_post_response"]({"usage": {...}})
    """

    container = {}

    class FakeHttpxResponse:
        """模拟 httpx.Response，同步 raise_for_status 和 json"""
        def __init__(self, json_data=None):
            self._json_data = json_data or {}
            self.status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return self._json_data

    class FakeStreamResponse:
        """模拟流式 httpx 响应"""
        def __init__(self, sse_lines=None):
            self._sse_lines = sse_lines or []
            self.status_code = 200
            self.is_closed = False

        def raise_for_status(self):
            pass

        async def aclose(self):
            self.is_closed = True

        async def aiter_lines(self):
            for line in self._sse_lines:
                yield line

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    def set_post_response(json_data):
        container["post_response"] = json_data

    def set_stream_response(sse_lines):
        container["stream_response"] = sse_lines

    container["set_post_response"] = set_post_response
    container["set_stream_response"] = set_stream_response

    mock_client = MagicMock()

    # 关键在于：MagicMock.__aenter__ 默认返回新 mock，
    # 必须设 __aenter__.return_value = mock_client 让 async with 拿到同一个实例
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    async def mock_post(*args, **kwargs):
        return FakeHttpxResponse(json_data=container.get("post_response", {}))

    def mock_stream(*args, **kwargs):
        return FakeStreamResponse(sse_lines=container.get("stream_response", []))

    mock_client.post = mock_post
    mock_client.stream = mock_stream

    with patch("httpx.AsyncClient", return_value=mock_client):
        yield container


# ── pytest 标记与真实 MySQL fixture（T19a/T20a 的门禁基础）───────────────────
#
# 分层约定（R1c）：默认测试 = unit/component（Python 3.12 + SQLite）。
# mysql / browser / network / sandbox 是需要真实外部服务或特定平台的独立层，
# 默认层不把它们的结果当作等价证明；缺服务时明确 skip 并报告
# "UNVERIFIED / 未验证"。CI 各层的证明范围见 .github/workflows/ci.yml 文件头。

_MARKERS = {
    "unit": "纯单元测试，不依赖外部服务",
    "integration": "跨模块/接口集成测试",
    "real_db": "使用真实 SQL（SQLite in-memory），不是 MagicMock 会话",
    "mysql": "真实 MySQL 集成（并发/行锁/唯一约束/迁移语义）；仅认 TEST_DATABASE_URL，缺则 skip 并报告未验证",
    "browser": "需要浏览器（Playwright + 已安装 Edge）；缺 FECLAW_TEST_BASE_URL 时 skip 并报告未验证",
    "network": "需要出网（默认离线环境不跑）；缺服务时报告未验证",
    "sandbox": "需要 Linux 沙箱（bwrap/helper/seccomp/netns）；在适合平台单独执行，默认 CI 不证明",
    "slow": "耗时较长，可单独排除",
}


def pytest_configure(config):
    """注册标记，消除 `PytestUnknownMarkWarning`（基线里 20+ 条噪声）。"""
    for name, description in _MARKERS.items():
        config.addinivalue_line("markers", f"{name}: {description}")


def pytest_report_header(config):
    """会话开始即声明分层，并报告 MySQL 层是否已验证；不静默冒充全绿。"""
    configured = bool((os.environ.get("TEST_DATABASE_URL") or "").strip())
    mysql_state = (
        "已配置 TEST_DATABASE_URL（由 mysql-contracts 层连接真 MySQL）"
        if configured
        else "UNVERIFIED / 未验证（未设置 TEST_DATABASE_URL）"
    )
    return (
        "FeClaw 分层: 默认=unit/component (Python 3.12 / SQLite); "
        "MySQL/浏览器/网络/Linux 沙箱为独立层, 不作等价证明 | "
        f"MySQL 集成层 (-m mysql): {mysql_state}"
    )


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    """收尾逐项报告外部层验证状态：未提供的服务一律明确标 UNVERIFIED/未验证。"""
    def _flag(name):
        return bool((os.environ.get(name) or "").strip())

    layers = [
        ("MySQL 集成 (-m mysql)", _flag("TEST_DATABASE_URL"), "TEST_DATABASE_URL"),
        ("真 Redis", os.environ.get("FECLAW_TEST_REDIS", "") == "1", "FECLAW_TEST_REDIS=1"),
        ("浏览器 (Playwright/Edge)", _flag("FECLAW_TEST_BASE_URL"), "FECLAW_TEST_BASE_URL"),
    ]
    terminalreporter.write_line("")
    terminalreporter.write_line("FeClaw 分层验证状态（默认 SQLite 层不证明以下外部层）：")
    for label, configured, env in layers:
        state = "已配置（本层单独执行）" if configured else "UNVERIFIED / 未验证（本轮未提供）"
        terminalreporter.write_line(f"  - {label}: {state}  [{env}]")
    terminalreporter.write_line(
        "  - 网络 / Linux 沙箱: UNVERIFIED / 未验证（依赖出网或 bwrap/seccomp/netns，需在适合平台单独执行）"
    )


# 真实 MySQL 集成的连接来源。只允许测试专用库；绝不回退到开发/生产库
# DATABASE_URL。tests/test_ci_test_config_contract.py 会以 AST 固化此约束。
_MYSQL_UNVERIFIED_REASON = (
    "UNVERIFIED / 未验证：未配置有效的 TEST_DATABASE_URL（mysql/mariadb）指向真实 "
    "MySQL。并发、行锁、唯一约束与迁移语义本轮未验证，不得混为产品回归或伪造通过；"
    "请设置 TEST_DATABASE_URL 后单独运行 `pytest -m mysql`。"
)


def _mysql_url():
    """解析真实 MySQL 测试库地址；未配置或非 mysql/mariadb 返回空串。

    只读取 TEST_DATABASE_URL（测试专用库）。绝不回退到 DATABASE_URL：
    那会把集成测试连到开发/生产库，或在无 MySQL 环境里把 SQLite 误当门禁。
    """
    value = (os.environ.get("TEST_DATABASE_URL") or "").strip()
    if value.startswith(("mysql", "mariadb")):
        return value
    return ""


@pytest.fixture(scope="session")
def mysql_engine():
    """真实 MySQL 引擎（session 级）。

    用途：T04/T09/T20 的并发、行锁、唯一约束、迁移语义 —— 这些不能拿 SQLite 冒充。
    缺配置时 **skip 而不是伪造通过**，并在 skip 理由和会话报告中明确标注
    "UNVERIFIED / 未验证"（见 pytest_report_header / pytest_terminal_summary）。
    """
    url = _mysql_url()
    if not url:
        pytest.skip(_MYSQL_UNVERIFIED_REASON)

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from models.database import Base, load_all_models

    load_all_models()
    engine = create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)
    Base.metadata.create_all(bind=engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def mysql_session(mysql_engine):
    """真实 MySQL 上的独立会话（用例结束回滚未提交内容并关闭）。"""
    from sqlalchemy.orm import sessionmaker

    session = sessionmaker(bind=mysql_engine)()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
