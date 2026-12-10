"""S6 commit2：会话的渠道与话题由服务端拆开，前端不再把 `[web]/[mobile]` 当前正文。

背景（``notes/refactor/FRONTEND-CONTRACT.md`` §3.16 / §5.2）：

* classic 会话把**渠道标记**塞进 ``topic`` 字段（``[web]`` / ``[mobile]``），
  ``agent_chat.html`` 直接把 ``session.topic`` 当标题渲染 —— 用户看到的是
  「[web]」而不是真实话题；
* 渠道该由谁判定、前缀该不该出现在正文里，属于「可显示值」，必须由服务端算。

本文件锁定：

1. ``GET /api/chat/sessions`` 与 ``GET /api/chat/sessions/{id}`` **新增**
   ``channel`` 与 ``topic_display``：从 ``topic`` 前缀拆出渠道，正文去掉前缀；
   无前缀时 ``channel`` 为 ``None``、``topic_display`` 为原文；
2. 旧字段 ``topic``（含前缀）逐字保留 —— R5b 的 accept / 幂等逻辑与
   ``web_channel_service`` 的 ``[channel]`` 前缀契约都不受影响；
3. 现有列表过滤（只列 ``[web]%`` / ``[mobile]%``）语义不变；
4. 前端 ``agent_chat.html`` 只渲染 ``topic_display``，不再把前缀当正文。
"""

from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient

from config import settings
from main import app

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def _open_registration(monkeypatch):
    monkeypatch.setattr(settings, "OAUTH_ENABLED", False)
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "open")
    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "")


@pytest.fixture(autouse=True)
def _reset_limiters():
    from services import rate_limiter as rl

    for limiter in (rl.login_limiter, rl.login_ip_limiter, rl.register_limiter):
        limiter.clear()
    yield


def _register_and_login(client: TestClient, username: str) -> None:
    r = client.post("/api/user/register", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    r = client.post("/api/user/login", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    csrf = (r.json() or {}).get("csrf_token") or client.cookies.get("feclaw_csrf")
    if csrf:
        client.headers["X-CSRF-Token"] = csrf


def _create_agent(client: TestClient, name: str) -> dict:
    r = client.post("/api/console/agents", json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["agent"]


def _seed_session(real_db, *, user_id: int, agent_hash: str, session_id: str, topic: str) -> None:
    """直接落一行会话（模拟历史数据；不经过 accept / web channel 写路径）。"""
    from models.orm import ConversationSession

    db = real_db()
    db.add(ConversationSession(
        session_id=session_id,
        user_id=user_id,
        agent_hash=agent_hash,
        messages="[]",
        topic=topic,
        message_count=0,
    ))
    db.commit()


def _user_id(real_db, username: str) -> int:
    from models.database import User

    db = real_db()
    user = db.query(User).filter(User.username == username).first()
    assert user is not None
    return user.id


def _seed_all(real_db, client, username: str):
    _register_and_login(client, username)
    agent = _create_agent(client, "s6-chat-agent")
    uid = _user_id(real_db, username)
    _seed_session(real_db, user_id=uid, agent_hash=agent["hash"],
                  session_id="s6-web-1", topic="[web]复盘周报")
    _seed_session(real_db, user_id=uid, agent_hash=agent["hash"],
                  session_id="s6-web-2", topic="[web]")
    _seed_session(real_db, user_id=uid, agent_hash=agent["hash"],
                  session_id="s6-mobile-1", topic="[mobile]手机话题")
    # 无渠道前缀：列表过滤不收它（现有语义），但详情必须原样返回正文
    _seed_session(real_db, user_id=uid, agent_hash=agent["hash"],
                  session_id="s6-none-1", topic="无前缀话题")
    return agent, uid


# ======================================================================
# 1. 列表：channel / topic_display 派生，topic 旧字段不变
# ======================================================================

class TestSessionListChannel:
    def test_list_splits_channel_and_topic_display(self, real_db, client):
        agent, _ = _seed_all(real_db, client, "s6chan0")

        resp = client.get("/api/chat/sessions", params={"agent_hash": agent["hash"]})
        assert resp.status_code == 200, resp.text
        by_id = {s["session_id"]: s for s in resp.json()}

        web_topic = by_id["s6-web-1"]
        assert web_topic["channel"] == "web"
        assert web_topic["topic_display"] == "复盘周报"
        # 旧字段保留（含前缀）—— R5b / web_channel 语义不变
        assert web_topic["topic"] == "[web]复盘周报"

        web_bare = by_id["s6-web-2"]
        assert web_bare["channel"] == "web"
        assert web_bare["topic_display"] == ""
        assert web_bare["topic"] == "[web]"

        mobile = by_id["s6-mobile-1"]
        assert mobile["channel"] == "mobile"
        assert mobile["topic_display"] == "手机话题"
        assert mobile["topic"] == "[mobile]手机话题"

    def test_list_filter_semantics_unchanged(self, real_db, client):
        """只有 [web]% / [mobile]% 会进列表 —— 不因为新增字段放宽过滤。"""
        agent, _ = _seed_all(real_db, client, "s6chan1")

        resp = client.get("/api/chat/sessions", params={"agent_hash": agent["hash"]})
        assert resp.status_code == 200, resp.text
        ids = {s["session_id"] for s in resp.json()}
        assert ids == {"s6-web-1", "s6-web-2", "s6-mobile-1"}
        assert "s6-none-1" not in ids


# ======================================================================
# 2. 详情：无前缀 ⇒ channel=None、topic_display=原文
# ======================================================================

class TestSessionDetailChannel:
    def test_detail_without_prefix_keeps_channel_null(self, real_db, client):
        _seed_all(real_db, client, "s6chan2")

        resp = client.get("/api/chat/sessions/s6-none-1")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["channel"] is None
        assert data["topic_display"] == "无前缀话题"
        # 旧字段原样（无前缀时就是原文）
        assert data["topic"] == "无前缀话题"

    def test_detail_with_prefix_strips_it(self, real_db, client):
        _seed_all(real_db, client, "s6chan3")

        resp = client.get("/api/chat/sessions/s6-web-1")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["channel"] == "web"
        assert data["topic_display"] == "复盘周报"
        assert data["topic"] == "[web]复盘周报"


# ======================================================================
# 3. 前端：只渲染 topic_display
# ======================================================================

class TestChatPageTopicDisplay:
    def test_session_list_renders_topic_display(self):
        text = _read("templates/agent_chat.html")
        assert "topic_display" in text
        # 旧写法：标题/预览直接吃 topic（前缀被当正文）
        assert "session.topic || '对话'" not in text
        assert "session.topic || '新对话'" not in text
        assert "escapeHtml(session.topic || '对话')" not in text
        # 三处消费点都必须走新字段（列表标题 / 预览兜底 / 详情标题）
        assert text.count("session.topic_display") >= 3

    def test_page_keeps_escape_boundary(self):
        """标题仍走 escapeHtml（topic 可来自模型/用户）。"""
        text = _read("templates/agent_chat.html")
        assert re.search(r"escapeHtml\(session\.topic_display", text)
