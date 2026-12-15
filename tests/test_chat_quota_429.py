"""
学生认证 Part 1 —— /api/chat/stream 配额预检（HTTP 429）。

超额时在返回 StreamingResponse 之前直接 429，body 含 /verify-student；
不改变 SSE 内部错误语义（预检失败不阻塞，真实扣减仍在流内兜底）。
"""

import uuid
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import User, UserPoints
from utils.agent_access import get_agent_scoped_user_id


@pytest.fixture
def chat_api(isolated_runtime):
    db = isolated_runtime.db.session_factory()
    try:
        user = User(username="chat_" + uuid.uuid4().hex[:10], password_hash="x")
        db.add(user)
        db.commit()
        db.refresh(user)
        uid = user.id
    finally:
        db.close()

    app = main.create_app(
        mode="normal", expose_docs=False, desktop_enabled=False,
        start_background_tasks=False, runtime=isolated_runtime,
    )
    app.dependency_overrides[get_agent_scoped_user_id] = lambda: uid

    client = TestClient(app)
    return SimpleNamespace(
        client=client, uid=uid, session=isolated_runtime.db.session_factory,
    )


_BODY = {"content": "hi", "channel": "web", "agent_hash": "abcd"}


@pytest.fixture(autouse=True)
def _student_verification_enabled(monkeypatch):
    """既有 429 文案用例测的是「开关打开」时的部署行为。"""
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)
    yield


def _set_exhausted(chat_api):
    db = chat_api.session()
    try:
        db.add(UserPoints(user_id=str(chat_api.uid), daily_points=2, used_today=2,
                          last_reset=date.today()))
        db.commit()
    finally:
        db.close()


def test_quota_exceeded_returns_429_with_verify_url(chat_api, monkeypatch):
    monkeypatch.setattr(settings, "GENERAL_DAILY_POINTS", 2)
    _set_exhausted(chat_api)

    resp = chat_api.client.post("/api/chat/stream", json=_BODY)
    assert resp.status_code == 429, resp.text
    body = resp.json()
    assert body["status"] == "quota_exceeded"
    assert "/verify-student" in body["message"]
    assert body["verification_url"] == "/verify-student"


def test_with_quota_does_not_return_429(chat_api, monkeypatch):
    monkeypatch.setattr(settings, "GENERAL_DAILY_POINTS", 2)
    # 不写 user_points（新用户 check_quota=True）→ 预检放行，走到归属校验（403/404）
    resp = chat_api.client.post("/api/chat/stream", json=_BODY)
    assert resp.status_code != 429, resp.text


def test_quota_exceeded_429_without_verify_url_when_flag_off(
    chat_api, monkeypatch
):
    """STUDENT_VERIFICATION_ENABLED=False（默认）：429 文案不再提及学生认证。"""
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    monkeypatch.setattr(settings, "DAILY_FREE_POINTS", 2)
    _set_exhausted(chat_api)

    resp = chat_api.client.post("/api/chat/stream", json=_BODY)
    assert resp.status_code == 429, resp.text
    body = resp.json()
    assert body["status"] == "quota_exceeded"
    assert body["message"] == "今日对话次数已达上限"
    assert "/verify-student" not in body["message"]
    assert "verification_url" not in body
