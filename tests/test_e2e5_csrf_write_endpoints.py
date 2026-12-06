"""E2E-5 / P1 回归：全仓写端点的 CSRF 缺口（先红 / 转绿）

背景（E2E-5 实测，250 条探测）：除 `/api/chat/stream` 等少数端点外，浏览器
cookie 会话下的写端点**不带 `X-CSRF-Token`、甚至带 `Origin: http://evil.example`**
时仍返回 200 并且**真的改状态**（文件被写/被删、agent 被建、会话被建、配置被改）。
根因是这些端点只挂 `get_current_user*`、没挂 `utils.csrf.csrf_protect`。

本文件对 E2E-5 报出的 11 条写端点逐条锁定两件事：

1. **无 token → 403 `csrf_failed`，且状态未改变**（修复前为 200 + 真落库，
   修复前跑本文件可看到红色，原始响应见提交说明/报告）；
2. **合法双提交 token + 同源 → 200，且状态真的改变**（临时 SQLite / 录制的
   storage，不连 MySQL/Redis/COS/网络）。

外加三条横向约束：

* 跨源 `Origin: http://evil.example`（即使带合法 token）→ 403，且不落库；
* 匿名请求仍是 **401**（依赖顺序：`get_current_user*` 在前、`csrf_protect` 在后）；
* Bearer 显式凭据豁免双提交 token（非浏览器客户端不被误伤）。

实现说明：用独立的 normal app（`start_background_tasks=False`）而非模块级
`main.app`，认证依赖用 override 固定为测试用户；数据库用 `isolated_runtime`
的 per-test 临时 SQLite（`SessionLocal` 委托到 ContextVar），不 patch
`sys.modules`、不复用 `real_db`。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
import routers.feclaw_domain as feclaw_domain
import services.file_storage as file_storage
from config import settings
from models.database import (
    AgentConfig,
    AgentProfile,
    ConversationSession,
    User,
    load_all_models,
)
from utils.agent_access import get_agent_scoped_user_id, get_authorized_agent_hash
from utils.auth import get_current_user, get_current_user_id

USER_ID = 21
AGENT_HASH = "cd34"
CSRF_COOKIE = "feclaw_csrf"
CSRF_HEADER = "X-CSRF-Token"
CSRF_TOKEN = "csrf-cookie-and-header-token"
HOST = f"{AGENT_HASH}.feclaw.local"
ORIGIN = f"http://{HOST}"


# ────────────────────────────────────────────────────────────────────
# 临时 SQLite + 最小 normal app + 录制型 storage
# ────────────────────────────────────────────────────────────────────

class FakeStorage:
    """内存 storage：记录 put/delete 的 key，用于断言「真的落库」。"""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []

    def put_object(self, key: str, data: bytes):
        self.objects[key] = data

    def upload_file(self, data: bytes, key: str, *args, **kwargs):
        self.objects[key] = data

    def delete_file(self, key: str) -> bool:
        self.deleted.append(key)
        return self.objects.pop(key, None) is not None

    def generate_presigned_put_url(self, key: str, expired: int = 3600):
        return f"https://storage.invalid/{key}?expired={expired}"

    def get_object(self, key: str):
        return self.objects.get(key)


def _new_app(runtime):
    """构造 normal app（lifespan 空转）并注入 per-test runtime。

    TestClient 在独立线程里跑 ASGI，进程级 ContextVar 不会跨线程传递；
    必须由 app 的 RuntimeContextMiddleware 在请求线程内绑定 runtime，
    否则端点里的 ``SessionLocal`` 会落到默认库（两库分裂）。
    """
    return main.create_app(
        mode="normal",
        expose_docs=False,
        desktop_enabled=False,
        start_background_tasks=False,
        runtime=runtime,
    )


def _seed_db(db_factory):
    load_all_models()
    db = db_factory()
    try:
        db.add(User(
            id=USER_ID,
            username="csrf-write",
            password_hash="$2b$fake-hash-not-used",
            is_admin=False,
            created_at=datetime(2026, 1, 1, 8, 0, 0),
        ))
        db.add(AgentProfile(
            id=1,
            user_id=USER_ID,
            hash=AGENT_HASH,
            totp_secret="JBSWY3DPEHPK3PXP",
            name="original-name",
            status="initialized",
            sr_enabled=False,
            created_at=datetime(2026, 1, 2, 9, 0, 0),
        ))
        db.commit()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _csrf_env(monkeypatch):
    """固定 CSRF 行为，避免运行环境 .env 影响判定。"""
    monkeypatch.setattr(settings, "CSRF_ENABLED", True)
    monkeypatch.setattr(settings, "CSRF_REQUIRE_ORIGIN", False)
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")
    monkeypatch.setattr(settings, "FECLAW_SUBDOMAIN_ENABLED", False)


@pytest.fixture
def api(isolated_runtime, monkeypatch):
    """认证已固定的浏览器会话客户端 + 录制型 storage + 临时库。"""
    _seed_db(isolated_runtime.db.session_factory)
    app = _new_app(isolated_runtime)

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=USER_ID, username="csrf-write", is_admin=False
    )
    app.dependency_overrides[get_current_user_id] = lambda: USER_ID
    app.dependency_overrides[get_agent_scoped_user_id] = lambda: USER_ID
    app.dependency_overrides[get_authorized_agent_hash] = lambda: AGENT_HASH
    # `/api/settings` 与 `/api/agent/initialize` 从 Host 解析 agent hash。
    monkeypatch.setattr(feclaw_domain, "_get_domain", lambda request: HOST)

    storage = FakeStorage()
    monkeypatch.setattr(feclaw_domain, "s", lambda: storage)
    monkeypatch.setattr(file_storage, "create_file_storage", lambda *a, **k: storage)

    client = TestClient(app, base_url=ORIGIN)
    client.cookies.set("feclaw_jwt", "synthetic-session")
    yield SimpleNamespace(
        client=client,
        storage=storage,
        Session=isolated_runtime.db.session_factory,
    )


def _browser(api, *, with_token: bool = False) -> TestClient:
    if with_token:
        api.client.cookies.set(CSRF_COOKIE, CSRF_TOKEN)
    return api.client


def _same_origin_headers(with_token: bool) -> dict:
    headers = {"Origin": ORIGIN}
    if with_token:
        headers[CSRF_HEADER] = CSRF_TOKEN
    return headers


# 11 条写端点：(名称, method, url, kwargs 构造)
# kwargs 是「合法请求」的完整参数；拒绝用例复用同一请求形状，只去掉 token。
def _configure_body():
    return {"soul": "你是 FeClaw", "identity": "身份", "user": "用户"}


def _request_specs():
    return [
        ("file_put", "put", "/api/file?path=notes/a.txt", {"json": {"content": "hello"}}),
        ("file_delete", "delete", "/api/file?path=notes/a.txt", {}),
        ("agent_configure", "post", f"/api/agent/{AGENT_HASH}/configure", {"json": _configure_body()}),
        ("user_agent_config", "put", f"/api/user/agents/{AGENT_HASH}/config", {"json": {"persona": "new persona"}}),
        ("user_agent_settings", "patch", f"/api/user/agents/{AGENT_HASH}/settings", {"json": {"alias": "user-renamed"}}),
        ("console_agent_settings", "patch", f"/api/console/agents/by-hash/{AGENT_HASH}/settings", {"json": {"alias": "console-renamed"}}),
        ("console_agents_create", "post", "/api/console/agents", {"json": {"name": "created", "agent_mode": "classic"}}),
        ("chat_sessions_create", "post", "/api/chat/sessions", {"json": {"agent_hash": AGENT_HASH}}),
        ("settings_put", "put", "/api/settings", {"json": {"key": "sr_enabled", "value": "true"}}),
        ("totp_generate", "post", "/api/totp/generate", {"json": {"agent_hash": AGENT_HASH, "code": "000000"}}),
        ("auth_logout", "post", "/api/auth/logout", {}),
    ]


SPECS = _request_specs()
SPEC_IDS = [s[0] for s in SPECS]


def _send(api, method: str, url: str, kwargs: dict, headers: dict):
    return getattr(api.client, method)(url, headers=headers, **kwargs)


def _agent_row(Session):
    db = Session()
    try:
        return db.query(AgentProfile).filter(AgentProfile.hash == AGENT_HASH).first()
    finally:
        db.close()


def _config_value(Session, name: str):
    db = Session()
    try:
        row = db.query(AgentConfig).filter(
            AgentConfig.key == f"agents/{AGENT_HASH}/{name}"
        ).first()
        return None if row is None else row.value
    finally:
        db.close()


# ────────────────────────────────────────────────────────────────────
# 1. 先红 / 拒绝：11 条端点无 token → 403 csrf_failed，且不落库
# ────────────────────────────────────────────────────────────────────

class TestWriteEndpointsRejectMissingToken:
    @pytest.mark.parametrize("name,method,url,kwargs", SPECS, ids=SPEC_IDS)
    def test_missing_token_is_403_csrf_failed_and_no_state_change(
        self, api, name, method, url, kwargs
    ):
        # DELETE 需要先有对象，否则修复前是 404 而不是「200 真删」。
        api.storage.objects[f"feclaw/agents/{AGENT_HASH}/notes/a.txt"] = b"before"

        api.client.cookies.set(CSRF_COOKIE, CSRF_TOKEN)
        resp = _send(api, method, url, kwargs, headers={"Origin": ORIGIN})

        assert resp.status_code == 403, (
            f"{name} 无 X-CSRF-Token 仍返回 {resp.status_code}：{resp.text}"
        )
        detail = resp.json().get("detail") or {}
        assert detail.get("status") == "csrf_failed", resp.text

        # 断言「被拒绝的请求没有真的改状态」。
        if name == "file_put":
            assert api.storage.objects.get(f"feclaw/agents/{AGENT_HASH}/notes/a.txt") == b"before"
        elif name == "file_delete":
            assert f"feclaw/agents/{AGENT_HASH}/notes/a.txt" in api.storage.objects
        elif name == "agent_configure":
            assert _agent_row(api.Session).configured_at is None
            assert _config_value(api.Session, "persona") is None
        elif name == "user_agent_config":
            assert _config_value(api.Session, "persona") is None
        elif name in ("user_agent_settings", "console_agent_settings"):
            assert _agent_row(api.Session).name == "original-name"
        elif name == "console_agents_create":
            db = api.Session()
            try:
                assert db.query(AgentProfile).count() == 1
            finally:
                db.close()
        elif name == "chat_sessions_create":
            db = api.Session()
            try:
                assert db.query(ConversationSession).count() == 0
            finally:
                db.close()
        elif name == "settings_put":
            assert _agent_row(api.Session).sr_enabled is False

    def test_cross_origin_is_403_even_with_valid_token(self, api):
        """跨源 Origin 在双提交之前就被 Origin 校验拦下；不落库。"""
        api.client.cookies.set(CSRF_COOKIE, CSRF_TOKEN)
        resp = api.client.put(
            "/api/file?path=notes/a.txt",
            json={"content": "hello"},
            headers={"Origin": "http://evil.example", CSRF_HEADER: CSRF_TOKEN},
        )
        assert resp.status_code == 403, resp.text
        detail = resp.json().get("detail") or {}
        assert detail.get("status") in ("csrf_failed", "origin_rejected"), resp.text
        assert api.storage.objects == {}


# ────────────────────────────────────────────────────────────────────
# 2. 转绿：同一 11 条端点，合法 token + 同源 → 200 且真的落库
# ────────────────────────────────────────────────────────────────────

class TestWriteEndpointsAcceptValidToken:
    @pytest.mark.parametrize("name,method,url,kwargs", SPECS, ids=SPEC_IDS)
    def test_valid_token_same_origin_passes_csrf_and_persists(
        self, api, name, method, url, kwargs
    ):
        api.storage.objects[f"feclaw/agents/{AGENT_HASH}/notes/a.txt"] = b"before"
        _browser(api, with_token=True)

        resp = _send(api, method, url, kwargs, headers=_same_origin_headers(True))
        assert resp.status_code == 200, f"{name} 合法 CSRF 却被拒/出错：{resp.text}"

        if name == "file_put":
            assert api.storage.objects[f"feclaw/agents/{AGENT_HASH}/notes/a.txt"] == b"hello"
        elif name == "file_delete":
            assert resp.json().get("status") == "deleted"
            assert f"feclaw/agents/{AGENT_HASH}/notes/a.txt" not in api.storage.objects
        elif name == "agent_configure":
            assert _agent_row(api.Session).configured_at is not None
            persona = _config_value(api.Session, "persona")
            assert persona and "你是 FeClaw" in persona
        elif name == "user_agent_config":
            assert _config_value(api.Session, "persona") == "new persona"
        elif name == "user_agent_settings":
            assert _agent_row(api.Session).name == "user-renamed"
        elif name == "console_agent_settings":
            assert _agent_row(api.Session).name == "console-renamed"
        elif name == "console_agents_create":
            data = resp.json()
            assert data["agent"]["hash"] != AGENT_HASH
            db = api.Session()
            try:
                assert db.query(AgentProfile).count() == 2
            finally:
                db.close()
        elif name == "chat_sessions_create":
            data = resp.json()
            assert data["session_id"].startswith("sess_")
            db = api.Session()
            try:
                assert db.query(ConversationSession).count() == 1
            finally:
                db.close()
        elif name == "settings_put":
            assert _agent_row(api.Session).sr_enabled is True
        elif name == "totp_generate":
            data = resp.json()
            assert data["agent_hash"] == AGENT_HASH
            assert data["qr_data_url"].startswith("data:image/")
        elif name == "auth_logout":
            assert resp.json().get("status") == "ok"

    def test_bearer_client_is_exempt_from_double_submit(self, api):
        """显式 Bearer 凭据（非浏览器）不受双提交 token 影响。"""
        api.client.cookies.set(CSRF_COOKIE, CSRF_TOKEN)
        resp = api.client.put(
            "/api/file?path=notes/a.txt",
            json={"content": "bearer"},
            headers={
                "Origin": ORIGIN,
                "Authorization": "Bearer synthetic-agent-token",
            },
        )
        assert resp.status_code == 200, resp.text
        assert api.storage.objects[f"feclaw/agents/{AGENT_HASH}/notes/a.txt"] == b"bearer"


# ────────────────────────────────────────────────────────────────────
# 3. 匿名仍是 401（依赖顺序：认证在前、CSRF 在后）
# ────────────────────────────────────────────────────────────────────

class TestAnonymousStill401:
    def test_anonymous_file_put_is_401_not_403(self, isolated_runtime):
        """不 override 认证：无 cookie 的写请求必须先是 401，不能变成 403。"""
        app = _new_app(isolated_runtime)
        resp = TestClient(app, base_url=ORIGIN).put(
            "/api/file?path=notes/a.txt",
            json={"content": "x"},
        )
        assert resp.status_code == 401, resp.text

    def test_anonymous_console_agent_create_is_401_not_403(self, isolated_runtime):
        app = _new_app(isolated_runtime)
        resp = TestClient(app, base_url=ORIGIN).post(
            "/api/console/agents",
            json={"name": "x", "agent_mode": "classic"},
        )
        assert resp.status_code == 401, resp.text
