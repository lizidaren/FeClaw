"""回归（2026-12-06 实机发现）：

`POST /api/console/agents/{id}/initialize` 不带 body 时不得 500。

原实现：
    body = await request.json() if request.headers.get("content-length") else {}

POST 无 body 时请求头是 `Content-Length: 0`，而字符串 "0" 是**真值**，于是代码去解析
空 body，抛 `json.JSONDecodeError` → 500。前端点「初始化」即中招（实测复现）。
修复后：长度为空或 "0" 时按空字典处理，解析失败也按空字典，不把「没有 body」当坏 JSON。

本测试只验证**请求体解析路径**，把 VFS 初始化替换成 fake，避免写仓库目录。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from config import settings
from main import app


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


def _create_agent(client: TestClient, name: str) -> int:
    r = client.post("/api/console/agents", json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["agent"]["id"]


def test_initialize_without_body_is_not_500(real_db, client, monkeypatch):
    from routers import console

    seen: dict = {}

    def fake_initialize(db, agent, persona, tools_config, agent_config, template_id):
        seen.update(persona=persona, tools=tools_config, config=agent_config, template=template_id)
        agent.status = "initialized"
        return {"status": "success"}

    monkeypatch.setattr(console.agent_init_service, "initialize_agent", fake_initialize)

    _register_and_login(client, "initbody0")
    agent_id = _create_agent(client, "no-body-agent")

    # 关键：不传 body；TestClient 会发 Content-Length: 0
    r = client.post(f"/api/console/agents/{agent_id}/initialize")
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["status"] == "success"
    # 空 body 必须等同于「全部使用默认配置」，而不是被当成坏 JSON
    assert seen == {"persona": None, "tools": None, "config": None, "template": None}


def test_initialize_with_malformed_body_falls_back_to_defaults(real_db, client, monkeypatch):
    from routers import console

    seen: dict = {}

    def fake_initialize(db, agent, persona, tools_config, agent_config, template_id):
        seen.update(persona=persona)
        agent.status = "initialized"
        return {"status": "success"}

    monkeypatch.setattr(console.agent_init_service, "initialize_agent", fake_initialize)

    _register_and_login(client, "initbody1")
    agent_id = _create_agent(client, "bad-body-agent")

    r = client.post(
        f"/api/console/agents/{agent_id}/initialize",
        content=b"{not json",
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 200, r.text
    assert seen.get("persona") is None
