"""分享链接管理：列表 / 软删除 / 归属校验。"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import ShareMapping


@pytest.fixture(autouse=True)
def _reg_settings(monkeypatch):
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "open")
    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "")
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", False)
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")


@pytest.fixture
def page(isolated_runtime):
    app = main.create_app(
        mode="normal", expose_docs=False, desktop_enabled=False,
        start_background_tasks=False, runtime=isolated_runtime,
    )
    return SimpleNamespace(client=TestClient(app), session=isolated_runtime.db.session_factory)


def _register_login(page):
    username = "share_" + uuid.uuid4().hex[:8]
    r = page.client.post("/api/user/register", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    user_id = r.json()["user_id"]
    r = page.client.post("/api/user/login", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    csrf = (r.json() or {}).get("csrf_token") or page.client.cookies.get("feclaw_csrf")
    if csrf:
        page.client.headers["X-CSRF-Token"] = csrf
    return user_id


def _create_agent(page, name="share-agent"):
    r = page.client.post("/api/console/agents", json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["agent"]


def _insert_share(page, user_id, agent_hash, slug="test-slug"):
    db = page.session()
    try:
        now = datetime.utcnow()
        m = ShareMapping(
            user_id=str(user_id), agent_hash=agent_hash, vfs_path="/workspace/a.md",
            share_hash=uuid.uuid4().hex[:16], slug=slug, mode="share",
            password=None, created_at=now, expires_at=now + timedelta(days=1),
        )
        db.add(m)
        db.commit()
        db.refresh(m)
        return m.id
    finally:
        db.close()


def test_list_and_soft_revoke(page):
    user_id = _register_login(page)
    agent = _create_agent(page)
    sid = _insert_share(page, user_id, agent["hash"])

    r = page.client.get(f"/api/agent/{agent['hash']}/shares")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["id"] == sid
    assert item["has_password"] is False
    assert item["path"] == "/workspace/a.md"
    assert "/s/test-slug" in item["url"]

    r = page.client.delete(f"/api/agent/{agent['hash']}/shares/{sid}")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "revoked"

    db = page.session()
    try:
        m = db.query(ShareMapping).filter(ShareMapping.id == sid).first()
        assert m is not None and m.revoked_at is not None
    finally:
        db.close()

    # 幂等 + 默认 active 不再出现
    r2 = page.client.delete(f"/api/agent/{agent['hash']}/shares/{sid}")
    assert r2.status_code == 200
    r = page.client.get(f"/api/agent/{agent['hash']}/shares")
    assert r.json()["total"] == 0


def test_other_agent_cannot_see(page):
    user_id = _register_login(page)
    a1 = _create_agent(page, "a1")
    a2 = _create_agent(page, "a2")
    _insert_share(page, user_id, a1["hash"])
    r = page.client.get(f"/api/agent/{a2['hash']}/shares")
    assert r.status_code == 200
    assert r.json()["total"] == 0
