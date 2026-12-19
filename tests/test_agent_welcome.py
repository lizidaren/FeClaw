"""Part 3B —— 学习向导欢迎消息入库（assistant-only）。

覆盖：
1. 学习向导 initialize(mark_configured=true) 后生成 1 个 ConversationSession：
   topic="[web]"、message_count=1、messages 仅 1 条 assistant 且已替换用户名；
   ChatHistory 有 1 条 assistant，没有 user 行；
2. 再次调用不新增第二个 session（幂等）；
3. 自定义 Agent（非 learning）不创建欢迎会话。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import ChatHistory, ConversationSession
from services.template_manager import TemplateManager

_LEARNING_TEMPLATE_ID = "internal::learning"


@pytest.fixture
def page(isolated_runtime):
    app = main.create_app(
        mode="normal",
        expose_docs=False,
        desktop_enabled=False,
        start_background_tasks=False,
        runtime=isolated_runtime,
    )
    return SimpleNamespace(
        client=TestClient(app),
        session=isolated_runtime.db.session_factory,
    )


@pytest.fixture(autouse=True)
def _base_settings(monkeypatch):
    from services import rate_limiter as rl

    for limiter in (
        rl.login_limiter, rl.login_ip_limiter, rl.register_limiter,
        rl.password_change_limiter, rl.totp_verify_limiter, rl.share_unlock_limiter,
    ):
        limiter.clear()
    monkeypatch.setattr(settings, "OAUTH_ENABLED", False)
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "open")
    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "")
    monkeypatch.setattr(settings, "REGISTRATION_DEFAULT_TIER", "free")
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", False)
    yield


def _seed_templates(page):
    db = page.session()
    try:
        TemplateManager.seed_builtin_templates(db)
    finally:
        db.close()


def _register_and_login(page, prefix="welcome"):
    username = prefix + "_" + uuid.uuid4().hex[:8]
    reg = page.client.post("/api/user/register", json={
        "username": username, "password": "pw123456",
    })
    assert reg.status_code == 200, reg.text
    resp = page.client.post("/api/user/login", json={
        "username": username, "password": "pw123456",
    })
    assert resp.status_code == 200, resp.text
    csrf = (resp.json() or {}).get("csrf_token") or page.client.cookies.get("feclaw_csrf")
    if csrf:
        page.client.headers["X-CSRF-Token"] = csrf
    return reg.json()["user_id"], username


def _fake_initialize(calls=None):
    def _fn(db_, agent_, persona, tools_config, agent_config, template_id):
        if calls is not None:
            calls.append(template_id)
        agent_.status = "initialized"
        agent_.initialized_at = datetime.utcnow()
        if template_id:
            agent_.template_id = template_id
            tpl = TemplateManager.get_template(db_, template_id)
            if tpl:
                agent_.template_version = tpl.version
        db_.commit()
        return {"status": "success"}
    return _fn


def _query_welcome_rows(page, agent_hash):
    db = page.session()
    try:
        sessions = (
            db.query(ConversationSession)
            .filter(ConversationSession.agent_hash == agent_hash)
            .all()
        )
        history = (
            db.query(ChatHistory)
            .filter(ChatHistory.agent_hash == agent_hash)
            .order_by(ChatHistory.id)
            .all()
        )
        return sessions, history
    finally:
        db.close()


def test_learning_initialize_creates_assistant_only_welcome_session(page, monkeypatch):
    from routers import console

    _seed_templates(page)
    monkeypatch.setattr(console.agent_init_service, "initialize_agent", _fake_initialize())
    user_id, username = _register_and_login(page)

    created = page.client.post(
        "/api/console/agents",
        json={"name": "学习向导", "template_id": _LEARNING_TEMPLATE_ID},
    )
    assert created.status_code == 200, created.text
    agent = created.json()["agent"]

    resp = page.client.post(
        f"/api/console/agents/{agent['id']}/initialize",
        json={"template_id": _LEARNING_TEMPLATE_ID, "mark_configured": True},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "success"

    sessions, history = _query_welcome_rows(page, agent["hash"])
    assert len(sessions) == 1
    session = sessions[0]
    assert session.user_id == user_id
    assert session.agent_hash == agent["hash"]
    assert session.channel is None
    assert session.topic == "[web]"
    assert session.message_count == 1
    assert session.session_id.startswith("sess_")
    assert len(session.session_id) == len("sess_") + 16

    messages = json.loads(session.messages)
    assert isinstance(messages, list) and len(messages) == 1
    assert messages[0]["role"] == "assistant"
    content = messages[0]["content"]
    assert username in content
    assert "{username}" not in content
    assert "😜" in content
    assert messages[0]["timestamp"]

    assert len(history) == 1
    assert history[0].role == "assistant"
    assert history[0].user_id == user_id
    assert history[0].agent_hash == agent["hash"]
    assert history[0].channel == "web"
    assert history[0].session_id == session.session_id
    assert history[0].content == content
    assert all(row.role != "user" for row in history)

    # 幂等：再次 initialize 不新增第二个 session / ChatHistory
    resp2 = page.client.post(
        f"/api/console/agents/{agent['id']}/initialize",
        json={"template_id": _LEARNING_TEMPLATE_ID, "mark_configured": True},
    )
    assert resp2.status_code == 200, resp2.text
    sessions2, history2 = _query_welcome_rows(page, agent["hash"])
    assert len(sessions2) == 1
    assert len(history2) == 1


def test_learning_initialize_by_hash_creates_welcome_once(page, monkeypatch):
    from routers import console

    _seed_templates(page)
    monkeypatch.setattr(console.agent_init_service, "initialize_agent", _fake_initialize())
    user_id, username = _register_and_login(page, prefix="whash")

    created = page.client.post(
        "/api/console/agents",
        json={"name": "学习向导", "template_id": _LEARNING_TEMPLATE_ID},
    )
    agent = created.json()["agent"]

    resp = page.client.post(
        f"/api/console/agents/by-hash/{agent['hash']}/initialize",
        json={"template_id": _LEARNING_TEMPLATE_ID, "mark_configured": True},
    )
    assert resp.status_code == 200, resp.text

    sessions, history = _query_welcome_rows(page, agent["hash"])
    assert len(sessions) == 1
    assert len(history) == 1
    messages = json.loads(sessions[0].messages)
    assert len(messages) == 1
    assert messages[0]["role"] == "assistant"
    assert username in messages[0]["content"]
    assert "{username}" not in messages[0]["content"]


def test_custom_agent_does_not_create_welcome_session(page, monkeypatch):
    from routers import console

    _seed_templates(page)
    monkeypatch.setattr(console.agent_init_service, "initialize_agent", _fake_initialize())
    user_id, username = _register_and_login(page, prefix="wcustom")

    created = page.client.post("/api/console/agents", json={"name": "自定义"})
    assert created.status_code == 200, created.text
    agent = created.json()["agent"]

    resp = page.client.post(
        f"/api/console/agents/{agent['id']}/initialize",
        json={"mark_configured": True},
    )
    assert resp.status_code == 200, resp.text

    sessions, history = _query_welcome_rows(page, agent["hash"])
    assert sessions == []
    assert history == []
