"""P0-2 回归：渠道配置必须按 ``agent_hash`` 命名空间隔离，不得跨用户串读。

背景（真实验证）：``services/tools/base.py::get_effective_config(channel)`` 查询
``channels/{channel}/%`` 时**没有按 ``agent_hash`` 过滤**，``.all()`` 后按行顺序
逐条覆盖 —— 两个用户各有一条同名 channel 行时，后读到的那条会盖掉前者。
表现为：取消「Web 深度思考」→「配置已保存」→ 刷新又变回别人的值。

本文件锁定：

1. 服务层：两个 Agent 各写不同 ``channels/web/streaming``，读回必须各自正确；
2. 服务层：``set_config`` 改 A 的渠道值不影响 B 的读取结果；
3. 服务层：全局配置（``global/``，``agent_hash IS NULL``）仍然对所有 Agent 生效
   （隔离只针对渠道/Agent 私有行，不破坏全局兜底）；
4. 端点层：``GET /api/ui/settings/agent`` 对每个 Agent 只返回自己的渠道值；
5. 端点层：``PUT`` 改 A 后再 ``GET`` A 必须保持新值，且 B 不受影响
   （即「保存成功 → 刷新变回」不能重现）。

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
from models.database import (
    AgentConfig,
    AgentProfile,
    Base,
    User,
    load_all_models,
)
from services.tools.base import AgentToolsServiceBase
from utils.auth import get_current_user

USER_A = 31
USER_B = 32
HASH_A = "aa11"
HASH_B = "bb22"


# ────────────────────────────────────────────────────────────────────
# 临时 SQLite：两个用户、两个 Agent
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
            id=USER_A,
            username="owner-a",
            password_hash="$2b$fake-hash-not-used",
            is_admin=False,
            created_at=datetime(2026, 1, 1, 8, 0, 0),
        ))
        db.add(User(
            id=USER_B,
            username="owner-b",
            password_hash="$2b$fake-hash-not-used",
            is_admin=False,
            created_at=datetime(2026, 1, 1, 8, 0, 0),
        ))
        db.add(AgentProfile(
            id=1,
            user_id=USER_A,
            hash=HASH_A,
            totp_secret="JBSWY3DPEHPK3PXP",
            name="Agent A",
            status="initialized",
            sr_enabled=False,
            created_at=datetime(2026, 1, 2, 9, 0, 0),
        ))
        db.add(AgentProfile(
            id=2,
            user_id=USER_B,
            hash=HASH_B,
            totp_secret="JBSWY3DPEHPK3PXP",
            name="Agent B",
            status="initialized",
            sr_enabled=False,
            created_at=datetime(2026, 1, 2, 9, 0, 0),
        ))
        db.commit()
    finally:
        db.close()
    return engine, Session


def _seed_channel(Session, agent_hash: str, key: str, value: str,
                  channel: str = "web") -> None:
    db = Session()
    try:
        db.add(AgentConfig(
            key=f"channels/{channel}/{key}",
            value=value,
            agent_hash=agent_hash,
            channel=channel,
            updated_at=datetime(2026, 3, 1, 10, 0, 0),
        ))
        db.commit()
    finally:
        db.close()


def _seed_global(Session, key: str, value: str) -> None:
    db = Session()
    try:
        db.add(AgentConfig(
            key=f"global/{key}",
            value=value,
            agent_hash=None,
            updated_at=datetime(2026, 3, 1, 10, 0, 0),
        ))
        db.commit()
    finally:
        db.close()


def _service(agent_hash: str) -> AgentToolsServiceBase:
    """只带 agent_hash 的实例；不跑 __init__（避开 VFS/权限构造）。"""
    svc = AgentToolsServiceBase.__new__(AgentToolsServiceBase)
    svc.agent_hash = agent_hash
    return svc


def _patch_sessions(monkeypatch, Session) -> None:
    """``get_effective_config`` / ``set_config`` 用调用时 import 的 SessionLocal；
    ``PermissionService`` 是模块级绑定，需要单独指向临时库。"""
    monkeypatch.setattr(database, "SessionLocal", Session)
    monkeypatch.setattr(permission_service, "SessionLocal", Session)


def _client(Session, *, user_id: int) -> TestClient:
    api = FastAPI()
    api.include_router(ui_settings.router)

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    fake_user = SimpleNamespace(id=user_id, username=f"u{user_id}", is_admin=False)
    api.dependency_overrides[database.get_db] = _get_db
    api.dependency_overrides[get_current_user] = lambda: fake_user
    return TestClient(api)


def _field(client: TestClient, agent_hash: str, key: str, channel: str) -> dict:
    resp = client.get(f"/api/ui/settings/agent?agent_hash={agent_hash}")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"] is True, data
    return next(
        f for f in data["fields"]
        if f["key"] == key and f["channel"] == channel
    )


# ────────────────────────────────────────────────────────────────────
# 1. 服务层：两个 Agent 的渠道值互不串读
# ────────────────────────────────────────────────────────────────────

class TestEffectiveConfigChannelIsolation:
    def test_two_agents_read_their_own_channel_values(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        # 先写 A 再写 B：任何「后写覆盖」的读法都会让 A 读到 B 的 true。
        _seed_channel(Session, HASH_A, "streaming", "false")
        _seed_channel(Session, HASH_B, "streaming", "true")
        try:
            cfg_a = _service(HASH_A).get_effective_config("web")
            cfg_b = _service(HASH_B).get_effective_config("web")
        finally:
            engine.dispose()

        assert cfg_a["streaming"] is False, "Agent A 读到了别的 Agent 的渠道值"
        assert cfg_a.sources["streaming"] == "db"
        assert cfg_b["streaming"] is True, "Agent B 读到了别的 Agent 的渠道值"
        assert cfg_b.sources["streaming"] == "db"

    def test_setting_one_agent_channel_does_not_affect_the_other(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_channel(Session, HASH_B, "deep_thinking", "true")
        try:
            svc_a = _service(HASH_A)
            result = svc_a.set_config("deep_thinking", False, channel="web")
            assert result.startswith("OK"), result

            cfg_a = svc_a.get_effective_config("web")
            cfg_b = _service(HASH_B).get_effective_config("web")
        finally:
            engine.dispose()

        assert cfg_a["deep_thinking"] is False
        assert cfg_b["deep_thinking"] is True, "改 A 的渠道配置影响了 B"

    def test_global_config_still_applies_to_every_agent(self, monkeypatch):
        """隔离只针对渠道/私有行；global/（agent_hash IS NULL）仍是公共兜底。"""
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_global(Session, "session.auto_load", "false")
        try:
            cfg_a = _service(HASH_A).get_effective_config()
            cfg_b = _service(HASH_B).get_effective_config()
        finally:
            engine.dispose()

        assert cfg_a["session.auto_load"] is False
        assert cfg_b["session.auto_load"] is False


# ────────────────────────────────────────────────────────────────────
# 2. 端点层：GET 只返回自己的渠道值；PUT A 不影响 B
# ────────────────────────────────────────────────────────────────────

class TestSettingsEndpointIsolation:
    def test_get_returns_own_agent_values_not_anothers(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_channel(Session, HASH_A, "deep_thinking", "false")
        _seed_channel(Session, HASH_B, "deep_thinking", "true")
        try:
            field_a = _field(_client(Session, user_id=USER_A),
                             HASH_A, "deep_thinking", "web")
            field_b = _field(_client(Session, user_id=USER_B),
                             HASH_B, "deep_thinking", "web")
        finally:
            engine.dispose()

        assert field_a["value"] is False, "Agent A 的 GET 读到了 B 的值"
        assert field_a["source"] == "db"
        assert field_b["value"] is True, "Agent B 的 GET 读到了 A 的值"
        assert field_b["source"] == "db"

    def test_put_then_get_keeps_own_value_and_does_not_touch_other(self, monkeypatch):
        """复现并锁死「保存成功 → 刷新又变回」：A 改完再读必须还是新值。"""
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_channel(Session, HASH_B, "deep_thinking", "true")
        try:
            client_a = _client(Session, user_id=USER_A)
            base = client_a.get(f"/api/ui/settings/agent?agent_hash={HASH_A}").json()
            resp = client_a.put(
                "/api/ui/settings/agent",
                json={
                    "agent_hash": HASH_A,
                    "base_revision": base["revision"],
                    "updates": [
                        {"key": "deep_thinking", "value": "false", "channel": "web"},
                    ],
                },
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["ok"] is True, resp.text

            # 刷新：重新 GET 必须还是 false（不能变回 B 的 true）
            after_a = _field(client_a, HASH_A, "deep_thinking", "web")
            after_b = _field(_client(Session, user_id=USER_B),
                             HASH_B, "deep_thinking", "web")
        finally:
            engine.dispose()

        assert after_a["value"] is False, "A 保存后刷新又变回了别人的值"
        assert after_a["source"] == "db"
        assert after_b["value"] is True, "A 的保存改动了 B 的配置"
