"""P0-1 回归：``PUT /api/ui/settings/agent`` 必须过 CSRF 校验。

背景（真实验证）：该写端点此前只挂 ``get_current_user``，没有 CSRF 依赖 ——
不带 token / 带错 token / 跨源 ``Origin`` 都返回 **200 ``ok:true`` 并真的落库**，
与 ``/api/chat/stream`` 等写接口的保护口径不一致。

本文件锁定（与 ``utils.csrf.csrf_protect`` 的既有语义一致）：

1. 浏览器 cookie 会话（有 ``feclaw_jwt``）发 PUT 但不回传 ``X-CSRF-Token``
   → **403 ``csrf_failed``**，且**不写库**；
2. cookie 里的 ``feclaw_csrf`` 与请求头不一致 → **403 ``csrf_failed``**，不写库；
3. 跨源 ``Origin: http://evil.example`` → **403**（该依赖对 Origin 失败返回
   ``origin_rejected``，与其它写接口同一实现；两者都是 CSRF 防线拒绝），不写库；
4. 合法双提交 token + 同源 Origin → **200 ``ok:true``** 并真实落库；
5. GET 是安全方法，不需要 token（登录后刷新设置页不能被 403）；
6. 匿名 PUT 仍是 **401**（依赖顺序：认证在 CSRF 之前，不改既有路由审计口径）。

正例使用 per-test 临时 SQLite；不连接 MySQL/Redis/网络。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import models.database as database
import routers.ui_settings as ui_settings
import services.permission_service as permission_service
from config import settings
from models.database import (
    AgentConfig,
    AgentProfile,
    Base,
    User,
    load_all_models,
)
from utils.auth import get_current_user

USER_ID = 21
AGENT_HASH = "cd34"
CSRF_TOKEN = "csrf-cookie-and-header-token"
SETTINGS_URL = f"/api/ui/settings/agent?agent_hash={AGENT_HASH}"


# ────────────────────────────────────────────────────────────────────
# 临时 SQLite + 最小 app
# ────────────────────────────────────────────────────────────────────

def _make_sessionmaker():
    load_all_models()
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        bind=engine,
        tables=[User.__table__, AgentProfile.__table__, AgentConfig.__table__],
    )
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        db.add(User(
            id=USER_ID,
            username="s4csrf",
            password_hash="$2b$fake-hash-not-used",
            is_admin=False,
            created_at=datetime(2026, 1, 1, 8, 0, 0),
        ))
        db.add(AgentProfile(
            id=1,
            user_id=USER_ID,
            hash=AGENT_HASH,
            totp_secret="JBSWY3DPEHPK3PXP",
            name="S4 CSRF Agent",
            status="initialized",
            sr_enabled=False,
            created_at=datetime(2026, 1, 2, 9, 0, 0),
        ))
        db.commit()
    finally:
        db.close()
    return engine, Session


def _client(Session) -> TestClient:
    api = FastAPI()
    api.include_router(ui_settings.router)

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    api.dependency_overrides[database.get_db] = _get_db
    api.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=USER_ID, username="s4csrf", is_admin=False
    )
    return TestClient(api)


def _patch_sessions(monkeypatch, Session) -> None:
    """端点内的 ``_read_configs`` 走 ``AgentToolsService`` → ``SessionLocal``；
    ``PermissionService`` 是模块级绑定，需单独指向临时库（否则会连默认 DATABASE_URL）。"""
    monkeypatch.setattr(database, "SessionLocal", Session)
    monkeypatch.setattr(permission_service, "SessionLocal", Session)


def _browser(client: TestClient, *, csrf_token: str = None) -> TestClient:
    """模拟浏览器：会话 cookie 存在（值不需要真实，认证已依赖覆盖）。"""
    client.cookies.set("feclaw_jwt", "synthetic-session")
    if csrf_token is not None:
        client.cookies.set("feclaw_csrf", csrf_token)
    return client


def _rows(Session):
    db = Session()
    try:
        return [
            (row.key, row.agent_hash, row.value)
            for row in db.query(AgentConfig).all()
        ]
    finally:
        db.close()


def _revision(client: TestClient) -> str:
    resp = client.get(SETTINGS_URL)
    assert resp.status_code == 200, resp.text
    revision = resp.json()["revision"]
    assert isinstance(revision, str) and revision
    return revision


def _batch(base_revision: str) -> dict:
    return {
        "agent_hash": AGENT_HASH,
        "base_revision": base_revision,
        "updates": [
            {"key": "streaming", "value": "false", "channel": "web"},
        ],
    }


@pytest.fixture(autouse=True)
def _csrf_enabled(monkeypatch):
    """固定 CSRF 行为，避免运行环境 .env 影响判定。"""
    monkeypatch.setattr(settings, "CSRF_ENABLED", True)
    monkeypatch.setattr(settings, "CSRF_REQUIRE_ORIGIN", False)
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")


# ────────────────────────────────────────────────────────────────────
# 1. 拒绝：无 token / 错 token / 跨源 —— 403 且不落库
# ────────────────────────────────────────────────────────────────────

class TestCsrfRejectsWrites:
    def test_put_without_csrf_token_is_403_and_writes_nothing(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _browser(_client(Session))
            resp = client.put("/api/ui/settings/agent", json=_batch(_revision(client)))
            assert resp.status_code == 403, resp.text
            assert resp.json()["detail"]["status"] == "csrf_failed"
            rows = _rows(Session)
        finally:
            engine.dispose()

        assert rows == [], f"CSRF 拒绝的请求不得落库，实际写入 {rows!r}"

    def test_put_with_mismatched_csrf_token_is_403_and_writes_nothing(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _browser(_client(Session), csrf_token="cookie-side-token")
            resp = client.put(
                "/api/ui/settings/agent",
                json=_batch(_revision(client)),
                headers={"X-CSRF-Token": "header-side-token"},
            )
            assert resp.status_code == 403, resp.text
            assert resp.json()["detail"]["status"] == "csrf_failed"
            rows = _rows(Session)
        finally:
            engine.dispose()

        assert rows == [], f"CSRF 拒绝的请求不得落库，实际写入 {rows!r}"

    def test_cross_origin_put_is_rejected_403_and_writes_nothing(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _browser(_client(Session), csrf_token=CSRF_TOKEN)
            resp = client.put(
                "/api/ui/settings/agent",
                json=_batch(_revision(client)),
                headers={
                    "Origin": "http://evil.example",
                    "X-CSRF-Token": CSRF_TOKEN,
                },
            )
            assert resp.status_code == 403, resp.text
            # 跨源在双提交之前就被 Origin 校验拦下；与其它写接口同一实现。
            detail = resp.json().get("detail") or {}
            assert detail.get("status") in ("csrf_failed", "origin_rejected"), resp.text
            rows = _rows(Session)
        finally:
            engine.dispose()

        assert rows == [], f"跨源请求不得落库，实际写入 {rows!r}"


# ────────────────────────────────────────────────────────────────────
# 2. 放行：合法 token / 安全方法 / 匿名仍是 401
# ────────────────────────────────────────────────────────────────────

class TestLegitimateRequestsStillWork:
    def test_put_with_valid_token_and_same_origin_succeeds(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _browser(_client(Session), csrf_token=CSRF_TOKEN)
            revision = _revision(client)
            resp = client.put(
                "/api/ui/settings/agent",
                json=_batch(revision),
                headers={
                    "Origin": "http://testserver",
                    "X-CSRF-Token": CSRF_TOKEN,
                },
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["ok"] is True
            assert data["failed"] == []
            assert data["saved"][0]["value"] is False

            rows = _rows(Session)
            # 写完后能读回（GET 也会重新读取真实落库值）
            after = client.get(SETTINGS_URL).json()
        finally:
            engine.dispose()

        assert rows == [(f"channels/web/streaming", AGENT_HASH, "false")]
        by_key = {(f["key"], f["channel"]): f for f in after["fields"]}
        assert by_key[("streaming", "web")]["value"] is False
        assert by_key[("streaming", "web")]["source"] == "db"

    def test_get_does_not_require_csrf_token(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            resp = _browser(_client(Session)).get(SETTINGS_URL)
        finally:
            engine.dispose()

        assert resp.status_code == 200, resp.text
        assert resp.json()["ok"] is True

    def test_anonymous_put_is_still_401_not_403(self):
        """依赖顺序：认证在 CSRF 之前 —— 匿名不因新增 CSRF 依赖变成 403。"""
        from main import app as main_app

        resp = TestClient(main_app).put(
            "/api/ui/settings/agent",
            json={
                "agent_hash": AGENT_HASH,
                "base_revision": "x",
                "updates": [{"key": "streaming", "value": "false", "channel": "web"}],
            },
        )
        assert resp.status_code == 401, resp.text
