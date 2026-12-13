"""S7 commit1：``GET /api/ui/dashboard`` 聚合端点 + dashboard 首屏单一数据源。

背景（``notes/refactor/FRONTEND-CONTRACT.md`` §5.1 / §5.4 / §6-S7）：

* dashboard 首屏过去要打 ``/api/console/status`` + ``/api/oauth/me`` +
  ``/api/console/agents``，状态文案与 KPI 还在页面里二次推导；
* S7 把这几块合成**一个**聚合端点：用户摘要 / KPI / Agent 列表 / 最近会话摘要，
  字段全部是服务端唯一来源；页面只渲染。

本文件锁定四件事（全部是**新增**断言，不改任何既有断言）：

1. 端点形状：四个块齐全，Agent 带 S3 的 ``status_label``/``status_tone``，
   会话带 S6 的 ``channel``/``topic_display``；
2. 失败语义：单卡失败 ``value=null + error``（不是 0）；整块失败该块为 ``null``
   且 ``errors[<块>]`` 有原因，HTTP 仍 200；错误文本不泄露 DSN；
3. 鉴权复用 cookie 会话依赖：匿名 401；只在 normal 路由表里挂载（cold 保持 17）；
4. 前端：首屏业务数据只有一个 ``fetch('/api/ui/dashboard')``，不再有
   ``/api/console/status`` / ``/api/console/agents`` / ``Auth.checkSession``
   的多接口拼接，也没有本地状态/KPI 推导。

测试不接触真实 MySQL/Redis/网络：正例用 per-test 临时 SQLite（自建 engine，
不使用 ``tests/conftest.py::real_db`` 的 sys.modules 扫描夹具），反例用会抛
异常的替身 session。
"""

from __future__ import annotations

import os
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import routers.ui as ui
from models.database import (
    AgentProfile,
    Base,
    ChatHistory,
    ConversationSession,
    UploadedFile,
    User,
    get_db,
    load_all_models,
)
from utils.auth_dependencies import get_current_token_payload, get_current_user

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

USER_ID = 7


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _js_code(text: str) -> str:
    """去掉整行 ``//`` 注释后的 JS 代码（注释里允许写「不再请求 X」的说明）。"""
    return "\n".join(
        "" if line.strip().startswith("//") else line for line in text.splitlines()
    )


def _make_engine(*, include_files_table: bool = True):
    """独立临时 SQLite：只建本用例需要的表，不碰模块级 engine。"""
    load_all_models()
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
        User.__table__,
        AgentProfile.__table__,
        ChatHistory.__table__,
        ConversationSession.__table__,
    ]
    if include_files_table:
        tables.append(UploadedFile.__table__)
    Base.metadata.create_all(bind=engine, tables=tables)
    return engine


def _seed(Session):
    """一个用户 + 两个 Agent（suspended / initialized）+ 两个会话 + 三条消息。"""
    db = Session()
    try:
        user = User(
            id=USER_ID,
            username="s7owner",
            password_hash="$2b$fake-hash-not-used",
            is_admin=False,
            created_at=datetime(2026, 1, 1, 8, 0, 0),
        )
        db.add(user)
        db.add_all([
            AgentProfile(
                id=1,
                user_id=USER_ID,
                hash="a1b2",
                totp_secret="JBSWY3DPEHPK3PXP",
                name="暂停中的 Agent",
                description="suspended",
                status="suspended",
                created_at=datetime(2026, 1, 2, 9, 0, 0),
            ),
            AgentProfile(
                id=2,
                user_id=USER_ID,
                hash="c3d4",
                totp_secret="JBSWY3DPEHPK3PXP",
                name="运行中的 Agent",
                description="initialized",
                status="initialized",
                created_at=datetime(2026, 1, 3, 9, 0, 0),
            ),
        ])
        db.add_all([
            ConversationSession(
                id=1,
                session_id="sess-web-1",
                user_id=USER_ID,
                agent_hash="c3d4",
                topic="[web] 帮我总结这篇文档",
                messages="[]",
                message_count=4,
                updated_at=datetime(2026, 1, 5, 10, 0, 0),
            ),
            ConversationSession(
                id=2,
                session_id="sess-mobile-1",
                user_id=USER_ID,
                agent_hash="a1b2",
                topic="[mobile] 明天提醒我",
                messages="[]",
                message_count=2,
                updated_at=datetime(2026, 1, 4, 10, 0, 0),
            ),
        ])
        db.add_all([
            ChatHistory(
                user_id=USER_ID, agent_hash="c3d4", role="user",
                content="hi", session_id="sess-web-1",
                created_at=datetime(2026, 1, 5, 10, 0, 0),
            ),
            ChatHistory(
                user_id=USER_ID, agent_hash="c3d4", role="assistant",
                content="hello", session_id="sess-web-1",
                created_at=datetime(2026, 1, 5, 10, 1, 0),
            ),
            ChatHistory(
                user_id=USER_ID, agent_hash="a1b2", role="user",
                content="remind", session_id="sess-mobile-1",
                created_at=datetime(2026, 1, 4, 10, 0, 0),
            ),
        ])
        db.commit()
    finally:
        db.close()


def _client(Session, *, user=None, payload=None) -> TestClient:
    """把 ui.router 挂到一个最小 app 上，用依赖覆盖注入 DB / 会话 / token。"""
    api = FastAPI()
    api.include_router(ui.router)

    fake_user = user or SimpleNamespace(
        id=USER_ID,
        username="s7owner",
        is_admin=False,
        created_at=datetime(2026, 1, 1, 8, 0, 0),
    )

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    api.dependency_overrides[get_db] = _get_db
    api.dependency_overrides[get_current_user] = lambda: fake_user
    api.dependency_overrides[get_current_token_payload] = (
        lambda: payload if payload is not None else {"user_id": USER_ID, "auth_method": "local"}
    )
    return TestClient(api)


@pytest.fixture
def seeded_client():
    engine = _make_engine()
    Session = sessionmaker(bind=engine)
    _seed(Session)
    try:
        yield _client(Session)
    finally:
        engine.dispose()


# ======================================================================
# 1. 端点形状：四个块齐全 + 服务端派生字段
# ======================================================================

class TestDashboardAggregateShape:
    def test_all_blocks_present(self, seeded_client):
        resp = seeded_client.get("/api/ui/dashboard")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert set(data) == {
            "ok", "generated_at", "user", "kpi", "agents", "recent_sessions", "errors",
        }
        assert data["errors"] == {}
        assert data["generated_at"].endswith("Z")

    def test_user_summary_is_read_only_whitelist(self, seeded_client):
        data = seeded_client.get("/api/ui/dashboard").json()
        user = data["user"]
        assert user["username"] == "s7owner"
        assert user["is_admin"] is False
        assert user["auth_method"] == "local"
        # 绝不返回凭证类字段
        raw = seeded_client.get("/api/ui/dashboard").text.lower()
        for forbidden in ("password_hash", "totp_secret", "salt", "jwt_secret", "database_url"):
            assert forbidden not in raw

    def test_auth_method_comes_from_token_payload(self):
        engine = _make_engine()
        Session = sessionmaker(bind=engine)
        _seed(Session)
        try:
            client = _client(Session, payload={"user_id": USER_ID, "auth_method": "platform"})
            assert client.get("/api/ui/dashboard").json()["user"]["auth_method"] == "platform"
        finally:
            engine.dispose()

    def test_kpi_cards_use_real_counts(self, seeded_client):
        kpi = seeded_client.get("/api/ui/dashboard").json()["kpi"]
        by_id = {card["id"]: card for card in kpi["cards"]}
        # 两个不同 session_id ⇒ 2（不是 3 条消息行数）
        assert by_id["conversations"]["value"] == 2
        assert by_id["conversations"]["ok"] is True
        assert by_id["conversations"]["error"] is None
        assert by_id["agents"]["value"] == 2
        assert by_id["files"]["value"] == 0
        # 0 是真实计数，必须 ok=True；只有「查不出来」才是 null
        assert by_id["files"]["ok"] is True
        assert [c["id"] for c in kpi["cards"]] == ["conversations", "agents", "files"]
        assert kpi["errors"] == {}

    def test_agents_carry_s3_derived_fields_and_server_urls(self, seeded_client):
        agents = seeded_client.get("/api/ui/dashboard").json()["agents"]
        assert [a["hash"] for a in agents] == ["c3d4", "a1b2"]  # created_at desc
        by_hash = {a["hash"]: a for a in agents}
        assert by_hash["a1b2"]["status"] == "suspended"
        assert by_hash["a1b2"]["status_label"] == "已暂停"
        assert by_hash["a1b2"]["status_tone"] == "warn"
        assert by_hash["c3d4"]["status_label"] == "运行中"
        assert by_hash["c3d4"]["status_tone"] == "ok"
        assert by_hash["c3d4"]["chat_url"] == "/chat?agent=2"
        assert by_hash["c3d4"]["settings_url"] == "/agent/c3d4/settings"

    def test_recent_sessions_carry_s6_channel_and_topic_display(self, seeded_client):
        sessions = seeded_client.get("/api/ui/dashboard").json()["recent_sessions"]
        assert [s["session_id"] for s in sessions] == ["sess-web-1", "sess-mobile-1"]
        by_id = {s["session_id"]: s for s in sessions}
        assert by_id["sess-web-1"]["channel"] == "web"
        assert by_id["sess-web-1"]["topic_display"] == "帮我总结这篇文档"
        assert by_id["sess-mobile-1"]["channel"] == "mobile"
        assert by_id["sess-mobile-1"]["topic_display"] == "明天提醒我"
        assert by_id["sess-web-1"]["agent_name"] == "运行中的 Agent"
        assert by_id["sess-web-1"]["message_count"] == 4
        # 渠道前缀不再作为正文混进 topic_display
        for session in sessions:
            assert "[web]" not in session["topic_display"]
            assert "[mobile]" not in session["topic_display"]


# ======================================================================
# 2. 失败语义：null + error，不是假 0；不整体 500；不泄露 DSN
# ======================================================================

class _BrokenQuery:
    def filter(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def scalar(self):
        raise RuntimeError(
            "OperationalError: mysql+pymysql://root:s3cr3t@db.internal:3306/feclaw unavailable"
        )

    def all(self):
        raise RuntimeError(
            "OperationalError: mysql+pymysql://root:s3cr3t@db.internal:3306/feclaw unavailable"
        )


class _BrokenSession:
    def query(self, *args, **kwargs):
        return _BrokenQuery()

    def rollback(self):
        pass


def _broken_client() -> TestClient:
    api = FastAPI()
    api.include_router(ui.router)
    api.dependency_overrides[get_db] = lambda: _BrokenSession()
    api.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=USER_ID, username="s7owner", is_admin=False, created_at=None
    )
    api.dependency_overrides[get_current_token_payload] = lambda: {"user_id": USER_ID}
    return TestClient(api)


class TestDashboardFailureBlocks:
    def test_db_failure_returns_null_blocks_not_500_and_not_zero(self):
        resp = _broken_client().get("/api/ui/dashboard")
        # 不整体 500：块级失败用 200 + null + error 表达
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is False
        assert data["kpi"] is None
        assert data["agents"] is None
        assert data["recent_sessions"] is None
        for block in ("kpi", "agents", "recent_sessions"):
            assert block in data["errors"], data["errors"]
            assert data["errors"][block]

    def test_partial_kpi_failure_is_null_value_with_error_not_zero(self):
        """缺 uploaded_files 表：files 卡失败 ⇒ value=null + error；其余卡正常。"""
        engine = _make_engine(include_files_table=False)
        Session = sessionmaker(bind=engine)
        _seed(Session)
        try:
            data = _client(Session).get("/api/ui/dashboard").json()
        finally:
            engine.dispose()

        assert data["ok"] is False
        assert data["kpi"] is not None  # 不是全部失败 ⇒ 保留对象与其余卡片
        by_id = {card["id"]: card for card in data["kpi"]["cards"]}
        assert by_id["files"]["value"] is None
        assert by_id["files"]["ok"] is False
        assert "uploaded_files" in by_id["files"]["error"]
        # 不能是假 0（0 与 None 必须可区分）
        assert by_id["files"]["value"] != 0
        assert by_id["conversations"]["value"] == 2
        assert by_id["conversations"]["ok"] is True
        assert "files" in data["kpi"]["errors"]
        assert "files" not in data["errors"]

    def test_error_text_never_leaks_dsn_or_password(self):
        resp = _broken_client().get("/api/ui/dashboard")
        raw = resp.text
        assert "s3cr3t" not in raw
        assert "mysql+pymysql" not in raw
        assert "db.internal" not in raw
        assert "<dsn>" in raw


# ======================================================================
# 3. 鉴权与挂载：cookie 会话依赖；normal 有、cold 没有
# ======================================================================

class TestMountAndAuth:
    def test_anonymous_is_401_with_existing_session_dependency(self):
        from main import app as main_app

        anon = TestClient(main_app)
        resp = anon.get("/api/ui/dashboard", headers={"Host": "testserver"})
        assert resp.status_code == 401, resp.text

    def test_route_is_mounted_only_in_normal_mode(self):
        import main

        baseline = dict(expose_docs=False, desktop_enabled=False, start_background_tasks=False)
        normal_paths = [r.path for r in main.create_app(mode="normal", **baseline).routes]
        cold_paths = [r.path for r in main.create_app(mode="cold", **baseline).routes]
        assert "/api/ui/dashboard" in normal_paths
        assert "/api/ui/dashboard" not in cold_paths
        assert len(cold_paths) == 17


# ======================================================================
# 4. 前端：首屏单一数据源，删除多接口拼接与本地推导
# ======================================================================

class TestDashboardFrontend:
    def test_first_screen_uses_exactly_one_aggregate_request(self):
        text = _js_code(_read("templates/dashboard.html"))
        assert text.count("fetch('/api/ui/dashboard'") == 1
        # 首屏不再拼多个业务接口（创建 Agent 弹窗的 POST 写操作不属于首屏，保留）
        assert "fetch('/api/console/status')" not in text
        assert "fetch('/api/console/agents')" not in text
        assert "fetch('/api/oauth/me')" not in text
        assert "Auth.checkSession" not in text

    def test_no_local_kpi_or_status_derivation_left(self):
        text = _read("templates/dashboard.html")
        assert "agentStatusFallbackLabel" not in text
        assert "agentStatusFallbackTone" not in text
        assert "conversations_monthly" not in text
        assert "data.conversations" not in text
        # 不再用 configured_at 反推「运行中」
        assert "agent.configured_at" not in text

    def test_page_renders_server_fields_verbatim(self):
        text = _read("templates/dashboard.html")
        for field in (
            "data.user",
            "data.kpi",
            "data.agents",
            "status_label",
            "status_tone",
            "chat_url",
            "settings_url",
        ):
            assert field in text, field
        # 失败态仍显示「— / 统计加载失败」，不把 null 渲染成 0
        assert "'—'" in text
        assert "统计加载失败" in text

    def test_page_keeps_the_single_auth_probe_from_s1(self):
        # S1 契约（test_frontend_contract.py）要求保留唯一会话探测；聚合层不替代它。
        text = _read("templates/dashboard.html")
        assert "Auth.checkAuthBeforeRender" in text
