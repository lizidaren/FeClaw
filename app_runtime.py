"""
R1b-B2 — Runtime 容器 / 注入接缝 / 纯 ASGI context middleware / 任务监管。

本模块只定义「基础设施」，不改动任何业务逻辑：

* ``Runtime``（frozen dataclass）：持有一个 app 的主库 ``Database``、独立考向库
  ``KaoXiangDatabase``、``TaskSupervisor``、``singletons``、``config`` 快照，
  以及三条**显式路径字段** ``file_lock_db_path`` / ``vector_root`` /
  ``kaoxiang_db_path``（v1.2 §A.1）。后三者不使用 SQLAlchemy，必须作为独立
  路径注入，绝不能塞进 ``SessionLocal`` 的 ContextVar 委托（会得到假隔离）。
* ``ContextVar[Runtime]`` + ``get_runtime()``：无值时回落 ``_default_runtime``
  （生产默认，等价旧全局）。``set_runtime()`` / ``reset_runtime()`` 为 token API。
* ``SessionLocal`` / ``get_db()`` / ``init_db()``（在 ``models.database``）在**调用时**
  通过 ``get_runtime()`` 解析当前 app 的 DB —— 这是「模块级绑定 + 函数内 import +
  迟到模块 + models.SessionLocal 再导出」全部在调用时解析的唯一最小机制。
* ``RuntimeContextMiddleware``：**纯 ASGI**（非 BaseHTTPMiddleware）。它在
  ``await self.app(scope, receive, send)`` 外 set/reset ContextVar，因此对下游
  BaseHTTPMiddleware 的 ``call_next`` 子 task（anyio start_soon 会 copy_context）
  可见。安装时不进入 ``user_middleware`` / ``routes``，R1a 的中间件计数与路由指纹
  逐字节不变。
* ``TaskSupervisor.spawn(coro)`` 用 ``asyncio.create_task``（自动 copy_context）登记，
  ``shutdown()`` cancel+await 全部；为 B3 的 ``copy_context`` 基础设施提供落点。

设计取舍：本模块**顶层不 import config / models.database / models.kaoxiang_models**，
全部用惰性 import（``from __future__ import annotations`` 让类型注解不求值）。
这样 ``import app_runtime`` 零副作用，也不会与 ``models.database``（顶层 import
本模块的 ``get_runtime``）形成环。
"""

from __future__ import annotations

import asyncio
import contextvars
import importlib
import inspect
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Iterator, List, Optional, Protocol, Tuple

# B4 新增的 importlib / inspect / Enum 均为标准库，顶层零副作用；本模块仍不在
# 顶层 import config / models.database / 任何业务单例模块（与 B2 约束一致）。

# ── 类型注解（仅 TYPE_CHECKING，运行期不求值，避免顶层 import 副作用）────────
# Database / KaoXiangDatabase 只作为字符串注解使用；真实对象在下方惰性构造。

__all__ = [
    "Runtime",
    "TaskSupervisor",
    "RuntimeContextMiddleware",
    "get_runtime",
    "set_runtime",
    "reset_runtime",
    "copy_context",
    # ── R11b：客户端通知端口（services 不再反向 import routers）──
    "ClientNotifier",
    "register_client_notifier",
    "get_client_notifier",
    "reset_client_notifier",
    "install_default_client_notifier",
    "create_default_runtime",
    "create_test_runtime",
    "default_lock_db_path",
    "default_vector_root",
    "default_kaoxiang_db_path",
    # ── R1b-B4：进程级单例登记 / 关闭归属 / 群聊双路径收口 ──
    "SingletonKey",
    "ResourceKey",
    "SingletonSpec",
    "PROCESS_SINGLETONS",
    "CLOSE_ORDER",
    "NOT_REGISTERED_NOTES",
    "register_process_singletons",
    "resolve_group_dispatch_service",
    "close_runtime_singletons",
]


# ══════════════════════════════════════════════════════════════════════════
# 默认路径（生产行为不变；config 字段就绪后由 create_default_runtime 优先读取）
# ══════════════════════════════════════════════════════════════════════════

_REPO_ROOT = os.path.dirname(os.path.abspath(__file__))


def default_lock_db_path() -> str:
    """与历史 ``file_locker.py`` 硬编码一致（Windows 实测落到 ``C:\\tmp\\...``）。"""
    return "/tmp/feclaw_file_locks.db"


def default_vector_root() -> str:
    """与历史 ``NumpyVecStorage.VECTOR_ROOT`` 用 __file__ 派生的结果一致。"""
    return os.path.join(_REPO_ROOT, "data", "vectors")


def default_kaoxiang_db_path() -> str:
    """与历史 ``kaoxiang_models._default_db_path()`` 一致。"""
    return os.path.join(_REPO_ROOT, "data", "kaoxiang.db")


# ══════════════════════════════════════════════════════════════════════════
# TaskSupervisor
# ══════════════════════════════════════════════════════════════════════════

class TaskSupervisor:
    """登记并监管本 app 的后台协程任务。

    ``spawn`` 用 ``asyncio.create_task``（CPython 会自动 ``copy_context()``），
    因此任务内 ``get_runtime()`` 继承创建它的请求/启动上下文，不回落生产 runtime。
    这是给 B3 的 copy_context 基础设施落点：fire-and-forget 协程走这里；裸
    ``loop.run_in_executor`` / ``threading.Thread`` / 子线程 ``asyncio.run`` 仍在
    缝外，需 B3 逐点 ``copy_context().run(...)``（见交付说明）。
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)  # 自动 copy_context
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def shutdown(self) -> None:
        """cancel + await 全部已登记任务（幂等）。"""
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def __iter__(self) -> Iterator[asyncio.Task]:
        return iter(list(self._tasks))

    def __len__(self) -> int:
        return len(self._tasks)


# ══════════════════════════════════════════════════════════════════════════
# Runtime
# ══════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Runtime:
    """一个 app 实例的全部运行期依赖（不可变容器）。

    * ``db`` / ``kaoxiang`` 允许为 ``None``：冷启动 app 的 setup_service 自建
      engine，主库可 lazy 未初始化（R1a 衔接契约）。
    * ``kaoxiang_db_path`` 必须与 ``kaoxiang.db_path`` 一致（``__post_init__``
      断言），确保 ORM 与 ``vector_search_service`` 的直接 sqlite3 共用同一路径，
      不留下两套路径（v1.2 §A.1 / 符号核查 §5）。
    """

    db: Optional[Any] = None
    kaoxiang: Optional[Any] = None
    tasks: TaskSupervisor = field(default_factory=TaskSupervisor)
    singletons: Dict[str, Any] = field(default_factory=dict)
    config: Dict[str, Any] = field(default_factory=dict)
    file_lock_db_path: str = ""
    vector_root: str = ""
    kaoxiang_db_path: str = ""

    def __post_init__(self) -> None:
        if self.kaoxiang is not None:
            kx_path = getattr(self.kaoxiang, "db_path", None)
            if kx_path is not None and kx_path != self.kaoxiang_db_path:
                raise ValueError(
                    "Runtime.kaoxiang_db_path 与 kaoxiang.db_path 必须一致："
                    f"{self.kaoxiang_db_path!r} != {kx_path!r}"
                )


# ══════════════════════════════════════════════════════════════════════════
# ContextVar 接缝
# ══════════════════════════════════════════════════════════════════════════

_runtime_var: "contextvars.ContextVar[Runtime]" = contextvars.ContextVar(
    "feclaw_runtime"
)

# 生产默认 runtime（无值时回落），惰性构造一次，等价旧全局 engine / 路径。
_default_runtime: Optional[Runtime] = None


def get_runtime() -> Runtime:
    """返回当前上下文的 Runtime；无值回落生产默认。

    这是 ``models.database.SessionLocal`` 薄委托在**调用时**解析的目标。
    """
    try:
        return _runtime_var.get()
    except LookupError:
        return _get_default_runtime()


def set_runtime(runtime: Runtime):
    """设置当前上下文 Runtime，返回可传给 :func:`reset_runtime` 的 token。"""
    return _runtime_var.set(runtime)


def reset_runtime(token) -> None:
    """用 :func:`set_runtime` 的 token 还原上一个 Runtime。"""
    _runtime_var.reset(token)


def copy_context():
    """返回当前 contextvars 上下文快照，供 B3 在线程边界显式传播 Runtime。

    B3 用法（裸 ``run_in_executor(None, fn)`` / ``threading.Thread`` / 子线程
    ``asyncio.run`` 等缝外路径）：在事件循环协程内取 ``ctx = copy_context()``，
    在线程体内用 ``ctx.run(fn, *args)`` 调用；则线程内 ``get_runtime()`` 会解析
    到与发起方相同的 Runtime。``asyncio.to_thread`` 已内置此复制，无需处理。
    """
    return contextvars.copy_context()


# ══════════════════════════════════════════════════════════════════════════
# R11b — 客户端通知端口（拆掉 services → routers 反向依赖的注入接缝）
#
# 方向：**传输层**（routers/client_ws.py）在模块导入 / 应用组装时把实现注册进
# 本端口；业务层（services/）只调用 ``get_client_notifier()``，不再 import
# routers。未注册 ⇒ 返回 None，调用方**不推送、记 warning、绝不抛异常**
# （等价旧路径「没有可用客户端连接」）。
#
# 设计取舍：
#   * 端口是**进程级**注册，不放进 ``Runtime.singletons``：真实 ``WSRoom`` 本身
#     就是进程级单例（B4 已登记 ``WS_ROOM``），且后台任务（coprocessor / IRQ /
#     lifespan / 无 context 的线程）解析到的 Runtime 可能不是 app 的 runtime
#     （ContextVar 只在 HTTP/WS scope 内 set）。按 runtime 注册会让这些后台推送
#     静默丢失 —— 那是业务语义变化，超出「不改业务语义」的边界。
#   * 传输层适配器在**调用时**解析模块级 ``manager``，因此既有
#     ``monkeypatch.setattr(routers.client_ws, "manager", fake)`` 语义不变。
#   * 本模块顶层仍只 import 标准库：注册/恢复实现用惰性 import，``import
#     app_runtime`` 依旧零业务副作用。
# ══════════════════════════════════════════════════════════════════════════


class ClientNotifier(Protocol):
    """服务层可依赖的最小客户端推送协议（仅类型描述，不做运行期 isinstance）。"""

    async def send(self, message: Dict[str, Any]) -> bool:
        """按 message 内的 user/session/agent 路由推送（无路由信息则拒发）。"""
        ...

    async def send_to(self, user_id: int, session_id: str, message: Dict[str, Any]) -> bool:
        """只向指定用户的指定会话推送。"""
        ...

    async def send_to_client(
        self,
        message: Dict[str, Any],
        *,
        user_id: Optional[int] = None,
        session_id: Optional[str] = None,
        agent_hash: Optional[str] = None,
    ) -> bool:
        """传输层统一推送入口（与 routers.client_ws.send_to_client 同签名）。"""
        ...

    @property
    def is_connected(self) -> bool:
        """是否至少有一个客户端连接。"""
        ...


_client_notifier: Optional[ClientNotifier] = None


def register_client_notifier(notifier: Optional[ClientNotifier]) -> None:
    """注册（或清除）客户端通知端口实现。由传输层在应用组装时调用。"""
    global _client_notifier
    _client_notifier = notifier


def get_client_notifier() -> Optional[ClientNotifier]:
    """返回已注册的端口；**未注册返回 None**，调用方必须安全降级。"""
    return _client_notifier


def reset_client_notifier() -> None:
    """清除注册（测试「未注册降级」路径用；生产不在启动路径调用）。"""
    global _client_notifier
    _client_notifier = None


def install_default_client_notifier() -> Optional[ClientNotifier]:
    """惰性把传输层的默认适配器注册回来（测试 / 迟到装配用）。

    传输层不可用（未安装 / import 失败）时返回 None 并保持未注册 —— 与
    ``get_client_notifier()`` 的降级语义一致，绝不在这里抛异常。
    """
    try:
        module = importlib.import_module("routers.client_ws")
        factory = getattr(module, "default_client_notifier", None)
        notifier = factory() if callable(factory) else None
        if notifier is not None:
            register_client_notifier(notifier)
        return notifier
    except Exception:  # noqa: BLE001 —— 传输层不可用时保持未注册（安全降级）
        return None


def _get_default_runtime() -> Runtime:
    global _default_runtime
    if _default_runtime is None:
        _default_runtime = create_default_runtime()
    return _default_runtime


# ══════════════════════════════════════════════════════════════════════════
# 纯 ASGI context middleware
# ══════════════════════════════════════════════════════════════════════════

class RuntimeContextMiddleware:
    """纯 ASGI 中间件（不是 BaseHTTPMiddleware）：在请求/WS/lifespan task 内
    set/reset Runtime ContextVar。

    * 在 ``await self.app(scope, receive, send)`` **外** set，故对下游
      BaseHTTPMiddleware 的 ``call_next`` 子 task（anyio start_soon 会
      copy_context）可见；若用 BaseHTTPMiddleware 实现会丢 context。
    * 安装方式见 ``main.create_app``：包装 ``build_middleware_stack()`` 的返回值，
      作为最外层，**不进入** ``user_middleware`` / ``routes``。
    * 每个 scope 独立 set/reset（token API），不泄漏到并发请求。
    """

    def __init__(self, app, runtime: Runtime):
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope, receive, send):
        token = set_runtime(self.runtime)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_runtime(token)


# ══════════════════════════════════════════════════════════════════════════
# 构造入口
# ══════════════════════════════════════════════════════════════════════════

def _config_snapshot(paths: Dict[str, str]) -> Dict[str, Any]:
    """config 快照：只记录非敏感的路径/模式值，绝不复制密钥或 DSN。"""
    from config import settings

    return {
        "setup_complete": bool(getattr(settings, "SETUP_COMPLETE", False)),
        "debug": bool(getattr(settings, "DEBUG", False)),
        "storage_mode": str(getattr(settings, "STORAGE_MODE", "auto")),
        "vector_storage_backend": str(
            getattr(settings, "VECTOR_STORAGE_BACKEND", "numpy")
        ),
        **paths,
    }


def _resolve_default_paths() -> Dict[str, str]:
    """从 config 读三条路径；config 字段尚未落地时回退到历史硬编码默认值。

    用 ``getattr(..., None)`` 让本模块在 commit 1（config 尚未补字段）与 commit 2
    （字段就绪）都能工作，且默认值保持现状、生产行为不变。
    """
    from config import settings

    lock = getattr(settings, "FECLAW_FILE_LOCK_DB", None)
    vector = getattr(settings, "VECTOR_ROOT", None)
    kaoxiang = getattr(settings, "FECLAW_KAOXIANG_DB", None)
    return {
        "file_lock_db_path": lock if lock is not None else default_lock_db_path(),
        "vector_root": vector if vector is not None else default_vector_root(),
        "kaoxiang_db_path": (
            kaoxiang if kaoxiang is not None else default_kaoxiang_db_path()
        ),
    }


def create_default_runtime() -> Runtime:
    """构造生产默认 runtime：复用 ``models.database._default_db``（不重复建
    MySQL engine），考向库用同一 ``kaoxiang_db_path``，三条路径取 config/默认值。
    """
    from models import database as _db
    from models import kaoxiang_models as _kx

    paths = _resolve_default_paths()
    kaoxiang = _kx.create_kaoxiang_database(paths["kaoxiang_db_path"])
    return Runtime(
        db=_db._default_db,
        kaoxiang=kaoxiang,
        tasks=TaskSupervisor(),
        singletons={},
        config=_config_snapshot(paths),
        file_lock_db_path=paths["file_lock_db_path"],
        vector_root=paths["vector_root"],
        kaoxiang_db_path=paths["kaoxiang_db_path"],
    )


def create_test_runtime(tmp_path) -> Runtime:
    """构造测试 runtime：两个独立临时 SQLite（主库 + 考向库） + 三条临时路径。

    供 ``create_app(runtime=rt_A)`` / ``create_app(runtime=rt_B)`` 注入，验证
    DB / 路径隔离。两个 DB 在返回时已 ``init_db()`` 建好表，可直接写入。
    """
    from models.database import create_database
    from models.kaoxiang_models import create_kaoxiang_database

    root = os.fspath(tmp_path)
    os.makedirs(root, exist_ok=True)

    main_path = os.path.join(root, "main.sqlite")
    db = create_database(
        "sqlite:///" + main_path,
        echo=False,
        connect_args={"check_same_thread": False},
    )
    db.init_db()

    kaoxiang_path = os.path.join(root, "kaoxiang.db")
    kaoxiang = create_kaoxiang_database(kaoxiang_path)
    kaoxiang.init_db()

    lock_path = os.path.join(root, "feclaw_file_locks.db")
    vector_root = os.path.join(root, "vectors")
    paths = {
        "file_lock_db_path": lock_path,
        "vector_root": vector_root,
        "kaoxiang_db_path": kaoxiang_path,
    }
    return Runtime(
        db=db,
        kaoxiang=kaoxiang,
        tasks=TaskSupervisor(),
        singletons={},
        config={"test": True, **paths},
        file_lock_db_path=lock_path,
        vector_root=vector_root,
        kaoxiang_db_path=kaoxiang_path,
    )


# ══════════════════════════════════════════════════════════════════════════
# R1b-B4 — 进程级单例登记 / 关闭归属 / 群聊双路径状态收口
#
# 设计取舍（方案附录 A v1.2 §A.3 / 符号核查 §1 scheduler、§2 GroupDispatch、
# §6 与 R1b 复核不一致）：
#   * 本轮「只登记、只收编、只隔离启停」，**不替换**单例的业务语义，不把
#     set_scheduler() 当活跃注入点迁移，不为每个 app 新建独立实例（那是
#     R7/R8/R10 的权威替换）。进程级单例仍是进程全局对象。
#   * 集中式低侵入登记：在 app_runtime.py 用「按模块路径惰性 import + 取
#     模块级单例」描述全部单例（PROCESS_SINGLETONS），业务模块除注释/钩子外
#     一个都不改。惰性 import 保证 `import app_runtime` 顶层零副作用。
#   * 「关闭归属」：Runtime.singletons 是 per-app 的独立 dict；lifespan
#     shutdown 只经 close_runtime_singletons(runtime) 遍历**本 app** 注册表
#     里的 close callable，不直接 import 模块级全局。两个 app 同进程各一份
#     注册表，关闭一个不触碰另一个（用 fake close 记录器验证）。
#   * 已知边界（如实登记，不假装完成）：真实单例是共享进程对象，两个生产
#     app 都登记同一个对象时，关闭仍会作用于共享本体；per-app 独立实例属
#     权威替换，留 R7/R8/R10。见 NOT_REGISTERED_NOTES。
# ══════════════════════════════════════════════════════════════════════════


class SingletonKey(str, Enum):
    """进程级单例「登记清单」的枚举键（值即 runtime.singletons 的键名）。"""

    GROUP_DISPATCH = "group_dispatch_service"           # 唯一持活跃状态，双路径收口目标
    LLM_SERVICE = "llm_service"                         # 共享 httpx.AsyncClient
    WECHAT_SERVICE = "wechat_service"                   # 单例 + polling
    WORK_SESSION_MANAGER = "work_session_manager"        # 类句柄（_instance）
    INTERRUPT_CONTROLLER = "interrupt_controller"        # 类句柄（_instance）
    COPROCESSOR = "coprocessor_service"                 # 类句柄（_agents + 自建 asyncio 轮询）
    APPROVAL_SERVICE = "approval_service"                # 类句柄（_instance/_requests/_cleanup_task）
    WS_ROOM = "ws_room"                                 # WSRoom() 模块级实例
    SANDBOX_FILE_LOCK = "sandbox_file_lock_manager"     # 类句柄（_file_lock_manager）
    SCHEDULER_SERVICE = "scheduler_service._scheduler"  # 模块句柄（_scheduler 恒 None / 孤儿）
    AGENT_TIMER = "agent_timer_service._scheduler"      # 模块句柄（_scheduler 恒 None / 孤儿）
    RERANK_CLIENT = "rerank_shared_client"              # 模块句柄（_shared_rerank_client 惰性）
    REDIS_CLIENT = "redis_client"                       # 模块句柄（_pool/_client 惰性）


class ResourceKey(str, Enum):
    """「app 级资源关闭归属」键。runtime.singletons 中这些键的值必须是零参
    close callable（同步或异步）。close_runtime_singletons 按 CLOSE_ORDER 依次
    调用；未登记的键一律跳过。与目录键（SingletonKey）命名空间分离，避免冲突。"""

    COPROCESSOR = "close:coprocessor"
    WECHAT_POLLING = "close:wechat_polling"
    WECHAT_SESSION = "close:wechat_session"
    LLM_HTTP_CLIENT = "close:llm_http_client"
    RERANK_HTTP_CLIENT = "close:rerank_http_client"
    REDIS = "close:redis"


@dataclass(frozen=True)
class SingletonSpec:
    """一条登记说明：从哪个模块惰性解析哪个属性，以及状态/理由。

    * ``attr=None``：登记「模块句柄」本身（用于恒 None / 惰性重绑定的模块级
      全局，如 _scheduler / _shared_rerank_client / redis pool —— 存模块句柄
      而不是值快照，避免过期）。
    * ``status``：registered / orphan / not_registered（诚实标注，不假装完成）。
    """

    module: str
    attr: Optional[str]
    status: str
    note: str


# 登记清单（按符号核查 §1 / §2 / §6 与 B2 交接，不遗漏、不过度）。
# 惰性 import 路径：顶层不触发任何业务模块加载。
PROCESS_SINGLETONS: Dict[SingletonKey, SingletonSpec] = {
    SingletonKey.GROUP_DISPATCH: SingletonSpec(
        "services.group_service", "group_dispatch_service", "registered",
        "唯一长生命周期且持 _running_tasks/_round_active 的单例（:1293）；"
        "routers/group.py:420 与 reply_buffer_tools._send_to_group 必须解析到同一对象，"
        "不得每请求新建（符号核查 §2 / 方案 A.3）。",
    ),
    SingletonKey.LLM_SERVICE: SingletonSpec(
        "services.llm_service", "llm_service", "registered",
        "共享 httpx.AsyncClient（:1220）；close_http_client()。",
    ),
    SingletonKey.WECHAT_SERVICE: SingletonSpec(
        "services.wechat_service", "wechat_service", "registered",
        "WeChatService 单例（:2312）+ polling（:46-55）；stop_all_polling()/close_session()。",
    ),
    SingletonKey.WORK_SESSION_MANAGER: SingletonSpec(
        "services.interrupt_controller", "WorkSessionManager", "registered",
        "类句柄；_instance（:110）惰性创建，登记类而非值快照。",
    ),
    SingletonKey.INTERRUPT_CONTROLLER: SingletonSpec(
        "services.interrupt_controller", "InterruptController", "registered",
        "类句柄；_instance（:167）惰性创建。",
    ),
    SingletonKey.COPROCESSOR: SingletonSpec(
        "services.interrupt_controller", "CoprocessorService", "registered",
        "类句柄；_agents（:536）。实际在跑的定时来源是它自建的 asyncio 轮询"
        "（:543,593-616 while True + sleep(10)），**不是 APScheduler**；"
        "restart_all()/stop() 由 lifespan 经本注册表收编启停。",
    ),
    SingletonKey.APPROVAL_SERVICE: SingletonSpec(
        "services.approval_service", "ApprovalService", "registered",
        "类句柄；_instance / _requests / _cleanup_task（:109-131）惰性。",
    ),
    SingletonKey.WS_ROOM: SingletonSpec(
        "routers.client_ws", "manager", "registered",
        "manager = WSRoom()（:172）模块级实例。",
    ),
    SingletonKey.SANDBOX_FILE_LOCK: SingletonSpec(
        "services.sandbox_manager", "SandboxManager", "registered",
        "类句柄；_file_lock_manager 类级单例（:121-122），B2 未隔离，"
        "首次实例化用默认 runtime 路径；权威隔离留后续。",
    ),
    SingletonKey.SCHEDULER_SERVICE: SingletonSpec(
        "services.scheduler_service", None, "orphan",
        "模块句柄；_scheduler（:40）当前恒 None，set_scheduler() 是孤儿"
        "（全仓 0 调用点、AsyncIOScheduler 从未实例化/start）。"
        "只登记、不迁移注入点、不删 apscheduler 依赖。",
    ),
    SingletonKey.AGENT_TIMER: SingletonSpec(
        "services.agent_timer_service", None, "orphan",
        "模块句柄；_scheduler（:15）当前恒 None；set_scheduler() 孤儿。仅登记。",
    ),
    SingletonKey.RERANK_CLIENT: SingletonSpec(
        "services.rerank_service", None, "registered",
        "模块句柄；_shared_rerank_client（:15）惰性（默认 None）。"
        "close 经 close_rerank_client()；能集中惰性登记故登记。",
    ),
    SingletonKey.REDIS_CLIENT: SingletonSpec(
        "services.redis_client", None, "registered",
        "模块句柄；_pool/_client（:20-22）惰性。close 经 disconnect()；"
        "能集中惰性登记故登记。",
    ),
}


# 明确「未登记 / 未改」清单（交给后续或按方案刻意不动，不假装完成）：
NOT_REGISTERED_NOTES: Tuple[Tuple[str, str], ...] = (
    (
        "GroupDispatchService() 每请求新实例（routers/group.py:208/326/347/371/457；"
        "reply_buffer_tools.py 旧 :188）",
        "纯 DB/鉴权的短生命周期实例，按方案 A.3 刻意不登记；"
        "B4 只收口 :188 的 flush 路径到唯一单例。",
    ),
    (
        "set_scheduler() ×2 / 两个 _scheduler 作为『活跃注入点』",
        "孤儿：全仓 0 调用点、AsyncIOScheduler 从未实例化/start；"
        "只登记(None 快照/模块句柄)，不迁移、不删依赖、不改 set_scheduler。",
    ),
    (
        "GroupDispatchService V1 死簇（_call_llm_with_tools / _session_memory / "
        "build_context / _compact_context / _execute_group_tool ...）",
        "符号核查 §3 / 方案 A.4：R11c 删除清单，B4 不触碰。",
    ),
    (
        "FUSE 挂载 / DNS / 进程补丁 / 两个 cleanup 协程",
        "前者是 lifespan 本地 fuse_mounted 标志（非进程级单例）；"
        "后者已由 B2 纳入 per-app runtime.tasks，不重复登记。",
    ),
    (
        "LLM/WeChat/Redis/协处理器 的『每-app 独立实例』本体",
        "权威替换留 R7/R8/R10；B4 只登记 + 收编启停路由，不改业务语义。",
    ),
)


# 关闭归属顺序（与旧 lifespan 逐资源清理顺序一致；FUSE 卸载是本地标志，
# 不在此列，仍由 main.lifespan 单独处理）。
CLOSE_ORDER: Tuple[ResourceKey, ...] = (
    ResourceKey.COPROCESSOR,
    ResourceKey.WECHAT_POLLING,
    ResourceKey.LLM_HTTP_CLIENT,
    ResourceKey.RERANK_HTTP_CLIENT,
    ResourceKey.WECHAT_SESSION,
    ResourceKey.REDIS,
)


def _resolve_spec(spec: SingletonSpec) -> Any:
    """按模块路径惰性 import 并取模块级单例 / 类句柄 / 模块句柄。"""
    mod = importlib.import_module(spec.module)
    return getattr(mod, spec.attr) if spec.attr else mod


def _build_owned_closers(singletons: Dict[str, Any]) -> Dict[str, Callable]:
    """从已登记的目录项组装「零参 close callable」（关闭归属）。

    每个 closer 绑定本 runtime 注册表里解析到的对象；缺方法/不可调用即跳过，
    绝不回退到模块级全局。返回 {ResourceKey.value: closer}。
    """
    closers: Dict[str, Callable] = {}

    cp = singletons.get(SingletonKey.COPROCESSOR.value)
    if cp is not None and hasattr(cp, "_agents"):
        async def _stop_all_agents(_cp=cp):
            for agent_hash in list(_cp._agents.keys()):
                await _cp.stop(agent_hash)
        closers[ResourceKey.COPROCESSOR.value] = _stop_all_agents

    wx = singletons.get(SingletonKey.WECHAT_SERVICE.value)
    if wx is not None:
        for spec_key, method in (
            (ResourceKey.WECHAT_POLLING, "stop_all_polling"),
            (ResourceKey.WECHAT_SESSION, "close_session"),
        ):
            fn = getattr(wx, method, None)
            if callable(fn):
                closers[spec_key.value] = fn

    llm = singletons.get(SingletonKey.LLM_SERVICE.value)
    if llm is not None:
        fn = getattr(llm, "close_http_client", None)
        if callable(fn):
            closers[ResourceKey.LLM_HTTP_CLIENT.value] = fn

    rerank = singletons.get(SingletonKey.RERANK_CLIENT.value)
    if rerank is not None:
        fn = getattr(rerank, "close_rerank_client", None)
        if callable(fn):
            closers[ResourceKey.RERANK_HTTP_CLIENT.value] = fn

    redis = singletons.get(SingletonKey.REDIS_CLIENT.value)
    if redis is not None:
        fn = getattr(redis, "disconnect", None)
        if callable(fn):
            closers[ResourceKey.REDIS.value] = fn

    return closers


def register_process_singletons(runtime: Runtime) -> Dict[str, Any]:
    """把进程级单例登记进**本 app** 的 ``runtime.singletons``。

    * 目录项（SingletonKey.*.value）：惰性 import 后存对象 / 类句柄 / 模块句柄；
    * 拥有项（ResourceKey.*.value）：零参 close callable，供关闭归属使用；
    * 已存在的键不覆盖（测试可先注入 fake closer / 隔离标记）；
    * 单个模块 import 失败只跳过该项并记日志，绝不阻断启动、也不回退全局。

    由 main.lifespan 在正常启动分支调用一次；测试 app 的 lifespan 空转，
    不触发本函数，故注册表天然为空、不连真实服务。
    """
    import logging as _logging
    log = _logging.getLogger(__name__)
    s = runtime.singletons
    for key, spec in PROCESS_SINGLETONS.items():
        if spec.status == "not_registered" or key.value in s:
            continue
        try:
            s[key.value] = _resolve_spec(spec)
        except Exception as exc:  # noqa: BLE001 —— 可选模块缺失，跳过登记
            log.warning("[B4] register %s skipped: %s", key.value, type(exc).__name__)
    for rkey, closer in _build_owned_closers(s).items():
        if rkey not in s:
            s[rkey] = closer
    return s


def resolve_group_dispatch_service():
    """群聊双路径状态收口的**唯一入口**：返回 Runtime 登记的同一模块级单例。

    * 优先用 ``get_runtime().singletons`` 里已登记的 GROUP_DISPATCH；
    * 未登记（如 create_test_runtime 空注册表）则惰性 import 模块级单例并
      缓存进本 runtime 的注册表（Runtime 冻结但 dict 内容可变）；
    * **绝不** ``GroupDispatchService()`` 新建实例 —— 新实例持空
      ``_running_tasks`` / ``_round_active``，会让去重/级联守卫与 finally 在
      router(user→群) 与 flush(agent→群) 两条路径间失效（符号核查 §2）。
    """
    rt = get_runtime()
    key = SingletonKey.GROUP_DISPATCH.value
    svc = rt.singletons.get(key)
    if svc is not None:
        return svc
    mod = importlib.import_module(
        PROCESS_SINGLETONS[SingletonKey.GROUP_DISPATCH].module
    )
    getter = getattr(mod, "get_registered_group_dispatch_service", None)
    svc = getter() if callable(getter) else getattr(mod, "group_dispatch_service")
    rt.singletons[key] = svc
    return svc


async def close_runtime_singletons(
    runtime: Runtime, *, logger=None
) -> List[Tuple[str, str]]:
    """关闭一个 app 登记并拥有的进程级单例资源，**只作用于传入 runtime**。

    逐个资源独立 try/except（与旧 lifespan 逐资源清理一致），await 协程结果，
    缺 closer / 不可调用一律跳过；返回 [(name, "closed"|"skipped"|"error")]。
    隔离边界：只遍历 ``runtime.singletons`` 的 CLOSE_ORDER 键，关闭一个 app
    不触碰同进程另一个 app 的注册表（用 fake close 记录器可验证）。
    """
    import logging as _logging
    log = logger or _logging.getLogger(__name__)
    results: List[Tuple[str, str]] = []
    s = runtime.singletons
    for key in CLOSE_ORDER:
        closer = s.get(key.value)
        if not callable(closer):
            results.append((key.value, "skipped"))
            continue
        try:
            result = closer()
            if inspect.isawaitable(result):
                await result
            results.append((key.value, "closed"))
        except Exception as exc:  # noqa: BLE001 —— 单个资源失败不阻塞其余
            log.warning("[B4] close %s failed: %s", key.value, type(exc).__name__)
            results.append((key.value, "error"))
    return results
