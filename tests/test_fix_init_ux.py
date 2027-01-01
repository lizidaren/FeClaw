"""P0-D3 / P0-D6 / P1-D4 / P1-D5 回归：初始化覆盖用户人格、单站点白屏、
`configured` 双语义、配置页原始状态枚举。

本轮修复的四个问题（详见 commit）：

* **P0-D3（数据丢失）** ``initialize_agent`` 第 4 步曾**无条件覆盖** VFS 里的
  ``workspace/agent/{BOOTSTRAP,soul,identity,user,memory}.md``。触发路径：
  创建 → 初始化失败（``status=pending``）→ 用户在 ``/configure`` 填好
  soul/identity/user（直接写 VFS）→ 点「重试初始化」→ 用户刚保存的人格被
  ``DEFAULT_SOUL`` / ``DEFAULT_IDENTITY`` / ``DEFAULT_USER`` 覆盖，memory.md
  里的长期记忆同样被清空。persona（AgentConfig）早有保护，VFS 这几个文件没有。
* **P0-D6（白屏）** ``templates/agent_dashboard.html`` 只从 ``location.host``
  解析 agent hash：单站点模式（``/agent/<hash>``，host 是平台域名/IP）永远解析
  不到 → 页面无限停在「加载中...」。
* **P1-D4（两套 configured 语义）** 页面闸门 ``_check_agent_configured`` 只认
  ``agent.configured_at``，而 ``GET /api/agent/{h}/config`` 认「VFS/DB 里有
  内容」⇒ 读接口说 ``configured=true``，访问 ``/agent/<h>/settings`` 仍 302 回
  ``/configure``（存量 ``status=initialized`` 但 ``configured_at IS NULL`` 的
  Agent 会永久卡死）。
* **P1-D5（原始枚举）** ``templates/agent_configure.html`` 的
  ``loadAgentInfo()`` 直接输出 ``data.status``，配置页显示 ``initialized`` /
  ``pending`` 而不是「运行中 / 待初始化」。

测试口径（先红 → 转绿）：本文件在修复前的基线上会红在
``TestRetryInitializeKeepsUserFiles`` / ``TestConfiguredSingleCriterion`` /
``TestDashboardPathModeHash`` / ``TestConfigureStatusLabel``；正对照
``test_new_agent_still_gets_default_persona_files`` 修复前后都必须绿（否则
「已存在则跳过」就退化成了「全都不写」）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

import routers.feclaw_domain as feclaw_domain
from config import settings

pytestmark = pytest.mark.unit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT_HASH = "cd34"
USER_ID = 21
NODE = shutil.which("node")


def _read_template(name: str) -> str:
    with open(os.path.join(ROOT, "templates", name), encoding="utf-8") as fh:
        return fh.read()


def _run_node(js: str) -> str:
    """跑一段独立 JS（node），返回 stdout。缺 node 时 skip（同模板 JS 语法守卫）。"""
    if not NODE:
        pytest.skip("需要 node 才能跑模板内联 JS 的行为断言")
    fd, path = tempfile.mkstemp(suffix=".js")
    os.close(fd)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(js)
        proc = subprocess.run(
            [NODE, path], capture_output=True, text=True, encoding="utf-8"
        )
    finally:
        os.unlink(path)
    assert proc.returncode == 0, f"node 执行失败:\n{proc.stderr}"
    return (proc.stdout or "").strip()


# ======================================================================
# P0-D3：initialize_agent 不得覆盖用户已保存的 VFS 人格 / 记忆
# ======================================================================


class FakeStorage:
    """内存 storage：够 initialize_agent / has_persona_content 用的最小接口。"""

    def __init__(self, objects: dict | None = None):
        self.objects = dict(objects or {})
        self.writes: list[str] = []

    def put_object(self, key, data):
        self.objects[key] = data
        self.writes.append(key)

    def get_file_content(self, key):
        return self.objects.get(key)

    def file_exists(self, key):
        return {"exists": True, "size": len(self.objects[key])} if key in self.objects else None


def _agent_hash_key(name: str, agent_hash: str = AGENT_HASH) -> str:
    return f"feclaw/agents/{agent_hash}/workspace/agent/{name}"


def _initialize(storage) -> object:
    """在 MagicMock DB 上跑一遍 initialize_agent（与既有单测同样的打桩方式）。

    只打桩外部依赖：DB 配置读写、向量索引、settings（STORAGE_PREFIX 等）。
    storage 换成内存实现，因此可以断言「哪些文件被写/被保留」。
    """
    from services.agent_init_service import AgentInitService

    svc = AgentInitService()
    mock_db = MagicMock()
    agent = MagicMock()
    agent.hash = AGENT_HASH
    agent.user_id = 42
    agent.status = "pending"

    with patch.object(svc, "_write_config_db"), patch.object(
        svc, "_read_config_db", return_value=None
    ), patch("services.agent_init_service.settings") as mock_settings, patch(
        "services.vector_search_service.VectorSearchService"
    ):
        mock_settings.MAIN_TEXT_MODEL = "deepseek-flash"
        mock_settings.STORAGE_PREFIX = "feclaw/"
        mock_settings.CONTEXT_LIMIT_TOKENS = 8000
        svc._storage = storage
        svc.initialize_agent(db=mock_db, agent=agent)
    return svc


class TestRetryInitializeKeepsUserFiles:
    """「重试初始化」必须保留用户在配置页保存的人格与已有记忆。"""

    def test_retry_initialize_keeps_user_saved_soul(self):
        """预置 soul.md → 再跑 initialize_agent，内容必须原样保留。

        修复前：initialize_agent 用 ``put_object`` 无条件覆盖 ⇒ soul.md 变成
        DEFAULT_SOUL（用户人格丢失）。
        """
        from services.agent_init_service import DEFAULT_SOUL

        user_soul = "# soul\n\n我是用户亲手写的人格，绝不能被默认值覆盖。"
        storage = FakeStorage({_agent_hash_key("soul.md"): user_soul.encode("utf-8")})

        _initialize(storage)

        assert storage.objects[_agent_hash_key("soul.md")].decode("utf-8") == user_soul
        assert storage.objects[_agent_hash_key("soul.md")].decode("utf-8") != DEFAULT_SOUL
        # 没被重写的证据：soul.md 不在写入列表里
        assert _agent_hash_key("soul.md") not in storage.writes

    def test_retry_initialize_keeps_identity_and_user(self):
        """identity.md / user.md 同样不能被覆盖。"""
        identity = "身份卡：用户自己写的职责"
        user_md = "用户画像：偏好简洁"
        storage = FakeStorage(
            {
                _agent_hash_key("identity.md"): identity.encode("utf-8"),
                _agent_hash_key("user.md"): user_md.encode("utf-8"),
            }
        )

        _initialize(storage)

        assert storage.objects[_agent_hash_key("identity.md")].decode("utf-8") == identity
        assert storage.objects[_agent_hash_key("user.md")].decode("utf-8") == user_md

    def test_retry_initialize_keeps_existing_memory(self):
        """已有 memory.md（长期记忆）不能被 DEFAULT_MEMORY_HEADER 清空。"""
        from services.agent_init_service import DEFAULT_MEMORY_HEADER

        memory = "# memory\n\n- 用户说过的重要偏好（不能丢）"
        storage = FakeStorage({_agent_hash_key("memory.md"): memory.encode("utf-8")})

        _initialize(storage)

        actual = storage.objects[_agent_hash_key("memory.md")].decode("utf-8")
        assert actual == memory
        assert actual != DEFAULT_MEMORY_HEADER

    def test_missing_files_are_filled_on_retry(self):
        """只保留「已存在」的文件，缺失的照旧补齐（不是「全都不写」）。"""
        from services.agent_init_service import DEFAULT_IDENTITY

        storage = FakeStorage({_agent_hash_key("soul.md"): b"kept"})

        _initialize(storage)

        assert storage.objects[_agent_hash_key("soul.md")] == b"kept"
        assert storage.objects[_agent_hash_key("identity.md")].decode("utf-8") == DEFAULT_IDENTITY
        assert _agent_hash_key("BOOTSTRAP.md") not in storage.objects

    def test_new_agent_still_gets_default_persona_files(self):
        """正对照：新建 Agent（文件不存在）仍必须写入全部默认值。"""
        from services.agent_init_service import (
            DEFAULT_IDENTITY,
            DEFAULT_MEMORY_HEADER,
            DEFAULT_SOUL,
            DEFAULT_USER,
        )

        storage = FakeStorage()

        _initialize(storage)

        expected = {
            "soul.md": DEFAULT_SOUL,
            "identity.md": DEFAULT_IDENTITY,
            "user.md": DEFAULT_USER,
            "memory.md": DEFAULT_MEMORY_HEADER,
        }
        for name, content in expected.items():
            key = _agent_hash_key(name)
            assert key in storage.objects, f"新建 Agent 缺少默认文件 {name}"
            assert storage.objects[key].decode("utf-8") == content
        assert _agent_hash_key("BOOTSTRAP.md") not in storage.objects


# ======================================================================
# P1-D4：`configured` 只有一个判据（页面闸门 == 读接口）
# ======================================================================


def _seed_agent(runtime, *, status="initialized", configured_at=None):
    from models.database import AgentProfile, User, load_all_models

    load_all_models()
    db = runtime.db.session_factory()
    try:
        db.add(
            User(
                id=USER_ID,
                username="init-ux",
                password_hash="$2b$fake-hash-not-used",
                is_admin=False,
                created_at=datetime(2026, 1, 1, 8, 0, 0),
            )
        )
        db.add(
            AgentProfile(
                id=1,
                user_id=USER_ID,
                hash=AGENT_HASH,
                totp_secret="JBSWY3DPEHPK3PXP",
                name="init-ux agent",
                status=status,
                configured_at=configured_at,
                sr_enabled=False,
                created_at=datetime(2026, 1, 2, 9, 0, 0),
            )
        )
        db.commit()
    finally:
        db.close()


@pytest.fixture
def persona_storage(monkeypatch):
    """把 agent_init_service 的 storage 换成内存实现（含 VFS 三个人格文件）。"""
    import services.agent_init_service as agent_init_module
    import services.file_storage as file_storage

    storage = FakeStorage(
        {
            _agent_hash_key("soul.md"): "# soul\n\n存量 Agent 已有人格".encode("utf-8"),
            _agent_hash_key("identity.md"): "身份".encode("utf-8"),
            _agent_hash_key("user.md"): "用户".encode("utf-8"),
        }
    )
    monkeypatch.setattr(file_storage, "create_file_storage", lambda *a, **k: storage)
    # 单例上缓存的 storage 需要清掉，才能命中上面的替身
    monkeypatch.setattr(agent_init_module.agent_init_service, "_storage", None)
    return storage


class _FakeVFS:
    """把 VFS 相对路径映射回 FakeStorage 的 key（与真实 VirtualFileSystem 同口径）。"""

    def __init__(self, storage: FakeStorage, agent_hash: str = AGENT_HASH):
        self._storage = storage
        self._agent_hash = agent_hash

    def read_file(self, path: str) -> str:
        name = path.rstrip("/").rsplit("/", 1)[-1]
        raw = self._storage.get_file_content(_agent_hash_key(name, self._agent_hash))
        if raw is None:
            return f"Error: 文件不存在: {path}"
        return raw.decode("utf-8")


class _FakeToolsService:
    """替换 ``services.agent_tools_service.AgentToolsService``（端点内延迟 import）。"""

    storage: FakeStorage | None = None

    def __init__(self, agent_hash):
        self.agent_hash = agent_hash
        self.vfs = _FakeVFS(self.storage, agent_hash)


def _config_client(runtime, monkeypatch, storage):
    """只挂 ``/api/agent/{h}/config`` 的最小 app（临时库 + 内存 VFS）。"""
    from models import database
    from routers import agent_config as agent_config_module
    from utils.auth import get_current_user

    _FakeToolsService.storage = storage
    monkeypatch.setattr(
        "services.agent_tools_service.AgentToolsService", _FakeToolsService
    )

    api = FastAPI()
    api.include_router(agent_config_module.router)

    fake_user = SimpleNamespace(id=USER_ID, username="init-ux", is_admin=False)

    def _get_db():
        db = runtime.db.session_factory()
        try:
            yield db
        finally:
            db.close()

    api.dependency_overrides[database.get_db] = _get_db
    api.dependency_overrides[get_current_user] = lambda: fake_user
    return TestClient(api)


class TestConfiguredSingleCriterion:
    """存量 Agent（已初始化但 configured_at 为空）不能被永久 302 回配置页。"""

    def test_gate_accepts_agent_with_vfs_persona(
        self, isolated_runtime, persona_storage
    ):
        """VFS 里已有人格 ⇒ 页面闸门必须放行（修复前只看 configured_at ⇒ False）。"""
        _seed_agent(isolated_runtime)

        assert feclaw_domain._check_agent_configured(AGENT_HASH) is True

    def test_read_api_and_page_gate_agree(self, isolated_runtime, persona_storage, monkeypatch):
        """同一 Agent 状态下，读接口的 `configured` 与页面闸门必须一致。

        修复前：读接口 True（VFS 有内容）、闸门 False ⇒ 用户被 302 弹回
        /configure，却又看到「已配置」。
        """
        _seed_agent(isolated_runtime)
        client = _config_client(isolated_runtime, monkeypatch, persona_storage)

        resp = client.get(f"/api/agent/{AGENT_HASH}/config")
        assert resp.status_code == 200, resp.text
        data = resp.json()

        assert data["configured"] is True
        assert feclaw_domain._check_agent_configured(AGENT_HASH) is True

    def test_gate_still_blocks_brand_new_agent(self, isolated_runtime, monkeypatch):
        """正对照：待初始化、没有任何人格内容的 Agent 仍必须被挡到 /configure。"""
        import services.agent_init_service as agent_init_module
        import services.file_storage as file_storage

        empty = FakeStorage()
        monkeypatch.setattr(file_storage, "create_file_storage", lambda *a, **k: empty)
        monkeypatch.setattr(agent_init_module.agent_init_service, "_storage", None)
        _seed_agent(isolated_runtime, status="pending")

        assert feclaw_domain._check_agent_configured(AGENT_HASH) is False

    def test_gate_accepts_saved_configured_at(self, isolated_runtime, monkeypatch):
        """正对照：configured_at 已写入（配置页保存过）⇒ 放行，且不依赖 VFS 探测。"""
        _seed_agent(isolated_runtime, configured_at=datetime(2026, 2, 2, 10, 0, 0))

        def _boom(_agent):
            raise AssertionError("configured_at 快路径命中时不应探测 VFS")

        import services.agent_init_service as agent_init_module

        monkeypatch.setattr(
            agent_init_module.agent_init_service, "has_persona_content", _boom
        )
        assert feclaw_domain._check_agent_configured(AGENT_HASH) is True


# ======================================================================
# P0-D6：单站点模式（/agent/<hash>）也要能解析出 agent hash
# ======================================================================


def _page_client(monkeypatch, *, view, path: str):
    """挂单个页面路由的最小 app；认证 / 归属 / 配置态全部打桩。"""

    async def _fake_user(_request):
        return USER_ID

    monkeypatch.setattr(feclaw_domain, "get_user_for_page", _fake_user)
    monkeypatch.setattr(
        feclaw_domain, "_verify_agent_ownership", lambda h, u: h == AGENT_HASH
    )
    monkeypatch.setattr(feclaw_domain, "_check_agent_configured", lambda h: True)
    # 单站点模式：没有 FECLAW_PUBLIC_URL ⇒ 不 302 到子域
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")
    monkeypatch.setattr(settings, "FECLAW_SUBDOMAIN_ENABLED", False)

    api = FastAPI()
    api.add_api_route(
        path, view, methods=["GET"], response_class=HTMLResponse
    )
    return TestClient(api)


_HASH_SNIPPET_RE = re.compile(
    r"const host = window\.location\.host;(.*?const agentHash = [^\n]+;)", re.S
)


def _resolve_hash(host: str, pathname: str) -> str:
    """在 node 里真正执行 dashboard 的 hash 解析片段，返回解析结果。"""
    text = _read_template("agent_dashboard.html")
    match = _HASH_SNIPPET_RE.search(text)
    assert match, "agent_dashboard.html 里找不到 agent hash 解析片段"
    snippet = "const host = window.location.host;" + match.group(1)
    js = (
        "const window = { location: { host: %s, pathname: %s } };\n"
        "const Auth = { parseAgentHash: (h) => {"
        " const m = String(h || '').match(/^([a-f0-9]{4,8})\\./i);"
        " return m ? m[1].toLowerCase() : null; } };\n%s\n"
        "console.log(agentHash === null ? 'null' : agentHash);\n"
    ) % (json.dumps(host), json.dumps(pathname), snippet)
    return _run_node(js)


class TestDashboardPathModeHash:
    """单站点模式（path 里有 hash、host 里没有）也必须拿到 hash。"""

    def test_path_mode_page_renders_and_has_path_fallback(self, monkeypatch):
        """``GET /agent/<hash>`` 在单站点模式必须 200 渲染，且带 pathname 回退。"""
        client = _page_client(
            monkeypatch, view=feclaw_domain.agent_dashboard, path="/agent/{agent_hash}"
        )
        resp = client.get(f"/agent/{AGENT_HASH}", follow_redirects=False)

        assert resp.status_code == 200, resp.text
        body = resp.text
        # 服务端已注入真实 hash（链接 / 快捷入口不会变成空）
        assert f"/agent/{AGENT_HASH}/settings" in body
        # 前端解析必须有 path 回退，否则单站点模式永远「加载中...」
        assert "location.pathname.match" in body
        assert "/^\\/agent\\/([a-f0-9]{4,8})(?:\\/|$)/i" in body

    def test_js_resolves_hash_in_path_mode(self):
        """node 实跑：host 是平台域名、path 是 /agent/<hash> → hash 非空。"""
        assert _resolve_hash("127.0.0.1:8080", "/agent/cd34") == "cd34"
        assert _resolve_hash("feclaw.example.com", "/agent/8d85/files") == "8d85"

    def test_js_still_prefers_subdomain_mode(self):
        """正对照：子域模式（host 带 hash）行为不变，且子域优先于 path。"""
        assert _resolve_hash("cd34.feclaw.local", "/") == "cd34"
        # 子域与 path 同时存在时，子域优先（口径与 agent_settings_main.html 一致）
        assert _resolve_hash("cd34.feclaw.local", "/agent/8d85/settings") == "cd34"

    def test_js_returns_null_when_neither_matches(self):
        """两条路径都没有 hash（地址本身不对）→ null，页面据此报错而不是卡住。"""
        assert _resolve_hash("feclaw.example.com", "/") == "null"


# ======================================================================
# P1-D5：配置页状态文案走统一映射，不再直出 initialized / pending
# ======================================================================

_STATUS_LABEL_RE = re.compile(r"function agentStatusLabel\(status\) \{.*?\n        \}", re.S)


class TestConfigureStatusLabel:
    """配置页不得把后端枚举（initialized / pending）当文案直接显示。"""

    def test_configure_page_renders_mapped_label_not_raw_enum(self, monkeypatch):
        client = _page_client(
            monkeypatch,
            view=feclaw_domain.agent_configure,
            path="/agent/{agent_hash}/configure",
        )
        resp = client.get(f"/agent/{AGENT_HASH}/configure")

        assert resp.status_code == 200, resp.text
        body = resp.text
        # 修复前这里是 `data.status || '未知'`
        assert "data.status || '未知'" not in body
        assert "agentStatusLabel(data.status)" in body
        assert ">initialized<" not in body
        assert ">pending<" not in body
        # 映射文案就位
        assert "运行中" in body
        assert "待初始化" in body

    def test_status_label_maps_all_model_states(self):
        """node 实跑映射函数：三种模型状态 + 未知值。"""
        text = _read_template("agent_configure.html")
        match = _STATUS_LABEL_RE.search(text)
        assert match, "agent_configure.html 里找不到 agentStatusLabel(status)"
        js = (
            match.group(0)
            + "\nconsole.log(['initialized','pending','suspended','weird','']"
            + ".map(agentStatusLabel).join('|'));\n"
        )
        out = _run_node(js)
        assert out == "运行中|待初始化|已暂停|未知状态|未知状态", out
        # 文案里不允许残留英文枚举
        for raw in ("initialized", "pending", "suspended"):
            assert raw not in out
