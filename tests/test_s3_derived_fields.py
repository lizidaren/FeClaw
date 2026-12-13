"""S3：Agent 状态展示值由服务端派生，前端只渲染。

背景（``notes/refactor/FRONTEND-CONTRACT.md`` §3.3 / §5.2 / §6-S3）：
过去 ``status`` 在 4 个页面里各推导一次，``dashboard.html`` 还用
``configured_at`` 反推「运行中」，于是 ``suspended + configured_at 非空`` 的
Agent 会显示成「运行中」。

本文件锁定两件事：

1. 服务端在既有 Agent 载荷里**新增** ``status_label`` / ``status_tone``，
   由 ``status``（pending | initialized | suspended）唯一映射，旧字段一律保留；
2. 前端模板**优先消费**这两个字段，并且不再用 ``configured_at`` 推断「运行中」；
   新字段缺失时只允许按 ``status`` 三值回退（向后兼容）。

刻意只覆盖本阶段写范围内的 4 个页面 + Agent 载荷端点；``agent_configure.html``
/ ``routers/agent_config_ui.py`` / ``/api/agent/info``（``routers/feclaw_domain.py``）
不在本阶段写范围内，它们的收口在报告里列为交接点。
"""

from __future__ import annotations

import os
import re
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from config import settings
from main import app

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# S3 写范围内的页面（agent_chat.html 当前不展示 Agent 状态，只做「不再推导」断言）
S3_TEMPLATES = [
    "templates/dashboard.html",
    "templates/agent_dashboard.html",
    "templates/agent_settings_main.html",
    "templates/agent_chat.html",
]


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


def _set_agent_state(real_db, agent_id: int, *, status: str, configured_at=None, initialized_at=None):
    """直接改库构造状态组合（模拟历史数据，不经过业务写路径）。"""
    from models.agent_profile import AgentProfile

    db = real_db()
    agent = db.query(AgentProfile).filter(AgentProfile.id == agent_id).first()
    assert agent is not None
    agent.status = status
    agent.configured_at = configured_at
    agent.initialized_at = initialized_at
    db.commit()
    return agent.hash


def _agent_payloads(client: TestClient, agent_id: int, agent_hash: str) -> dict:
    """四个既有 Agent 载荷端点：列表 / 详情 / by-hash / user 侧。"""
    listed = client.get("/api/console/agents")
    assert listed.status_code == 200, listed.text
    list_item = next(a for a in listed.json()["agents"] if a["hash"] == agent_hash)

    detail = client.get(f"/api/console/agents/{agent_id}")
    assert detail.status_code == 200, detail.text

    by_hash = client.get(f"/api/console/agents/by-hash/{agent_hash}")
    assert by_hash.status_code == 200, by_hash.text

    user_side = client.get(f"/api/user/agents/{agent_hash}")
    assert user_side.status_code == 200, user_side.text

    return {
        "list": list_item,
        "detail": detail.json()["agent"],
        "by_hash": by_hash.json()["agent"],
        "user": user_side.json(),
    }


# ======================================================================
# 1. 服务端派生字段：status_label / status_tone
# ======================================================================

class TestDerivedAgentStatusAPI:
    def test_suspended_with_configured_at_is_not_running(self, real_db, client):
        """核心回归：suspended + configured_at 非空 ⇒「已暂停」，tone 非 ok。"""
        _register_and_login(client, "s3susp0")
        agent = _create_agent(client, "suspended-agent")
        agent_hash = _set_agent_state(
            real_db,
            agent["id"],
            status="suspended",
            configured_at=datetime.utcnow(),
            initialized_at=datetime.utcnow(),
        )

        payloads = _agent_payloads(client, agent["id"], agent_hash)
        for name, payload in payloads.items():
            assert payload.get("status_label") == "已暂停", (name, payload)
            assert payload.get("status_tone") == "warn", (name, payload)
        # 旧字段语义不变（原始 status 仍是 suspended，前端别拿它当 label）
        for name, payload in payloads.items():
            assert payload.get("status") == "suspended", (name, payload)

    def test_initialized_maps_to_running_ok(self, real_db, client):
        _register_and_login(client, "s3init0")
        agent = _create_agent(client, "initialized-agent")
        agent_hash = _set_agent_state(
            real_db,
            agent["id"],
            status="initialized",
            configured_at=datetime.utcnow(),
            initialized_at=datetime.utcnow(),
        )

        payloads = _agent_payloads(client, agent["id"], agent_hash)
        for name, payload in payloads.items():
            assert payload.get("status_label") == "运行中", (name, payload)
            assert payload.get("status_tone") == "ok", (name, payload)

    def test_pending_maps_to_pending_init_not_running(self, real_db, client):
        """pending 即使 configured_at 非空也不能显示「运行中」。"""
        _register_and_login(client, "s3pend0")
        agent = _create_agent(client, "pending-agent")
        agent_hash = _set_agent_state(
            real_db,
            agent["id"],
            status="pending",
            configured_at=datetime.utcnow(),
            initialized_at=None,
        )

        payloads = _agent_payloads(client, agent["id"], agent_hash)
        for name, payload in payloads.items():
            assert payload.get("status_label") == "待初始化", (name, payload)
            assert payload.get("status_tone") != "ok", (name, payload)

    def test_unknown_status_does_not_fall_back_to_running(self, real_db, client):
        _register_and_login(client, "s3unk0")
        agent = _create_agent(client, "unknown-agent")
        agent_hash = _set_agent_state(
            real_db,
            agent["id"],
            status="quarantined",
            configured_at=datetime.utcnow(),
            initialized_at=datetime.utcnow(),
        )

        item = next(
            a for a in client.get("/api/console/agents").json()["agents"] if a["hash"] == agent_hash
        )
        assert item["status_label"] not in ("运行中", "已暂停", "待初始化")
        assert item["status_tone"] != "ok"


# ======================================================================
# 2. 前端：优先消费新字段，删除 configured_at 二次推导
# ======================================================================

class TestDerivedAgentStatusFrontend:
    def test_dashboard_no_longer_derives_running_from_configured_at(self):
        text = _read("templates/dashboard.html")
        assert "agent.configured_at" not in text
        assert "status_label" in text
        assert "status_tone" in text
        # 回退也是按 status 三值映射，suspended 不能落进「运行中」
        assert "已暂停" in text

    def test_agent_dashboard_renders_server_label_and_tone(self):
        text = _read("templates/agent_dashboard.html")
        assert "data.status_label" in text
        assert "data.status_tone" in text
        assert not re.search(r"\.configured_at\b", text)
        # 旧实现：直接把原始 status 拼进文案/class
        assert "textContent = data.status;" not in text
        assert "'status-badge ' + data.status" not in text

    def test_agent_settings_renders_server_label(self):
        text = _read("templates/agent_settings_main.html")
        assert "data.status_label" in text
        assert not re.search(r"\.configured_at\b", text)
        # 旧实现：非 initialized 一律「待初始化」
        assert "data.status === 'initialized' ? '已初始化' : '待初始化'" not in text
        assert "已暂停" in text

    def test_no_page_keeps_the_old_configured_at_inference(self):
        for rel in S3_TEMPLATES:
            text = _read(rel)
            # 注释里说明「不再用 configured_at」是允许的；这里禁止的是**读属性**。
            assert not re.search(r"\.configured_at\b", text), rel
