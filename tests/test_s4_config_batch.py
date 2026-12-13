"""S4 commit2：批量保存 + 逐项结果 + revision 冲突；删除前端硬编码 wechat streaming。

背景（``notes/refactor/FRONTEND-CONTRACT.md`` §3.4 / §3.8 / §5.1 / §6-S4）：

* ``templates/agent_settings_main.html`` 过去一次保存发 **10 次**逐键
  ``PUT /api/settings``（``:557-577``），其中 ``{key:'streaming', value:'false',
  channel:'wechat'}`` 是**前端写死的常量**，会把用户配置悄悄改错；失败只提示
  「部分配置保存失败」，不说是哪一项。
* 新契约：``GET/PUT /api/ui/settings/agent`` —— 读带 ``source``/``revision``；
  一次提交多键，返回逐项 ``saved``/``failed``（失败可定位到具体键）；
  草稿带 ``base_revision``，服务端 revision 不匹配返回 **409 + conflict**，
  不静默覆盖。

本文件锁定：

1. 一次提交 3 键成功（同一事务），逐项 ``saved`` 与真实落库一致；
2. 部分失败时 ``failed`` 精确到键与错误码，合法项照常保存（一次请求内）；
3. revision 冲突 = 409 + ``conflict:true``，且**不写入任何一项**；
4. 提交阶段 DB 故障 → 所有已接受项 ``failed(code="db_error")``（不谎报成功）；
5. 页面：``wechat streaming=false`` 常量删除、一次保存只发一个请求、
   失败文案「未保存」并列出失败键、不再出现「部分配置保存失败」；
6. 只在 normal 路由表挂载（cold 仍 17），匿名 401。

正例用 per-test 临时 SQLite；反例用会抛异常的替身 session。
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

import models.database as database
import routers.ui_settings as ui_settings
from models.database import (
    AgentConfig,
    AgentProfile,
    Base,
    User,
    load_all_models,
)
from services.tools.base import ConfigReadError
from utils.auth import get_current_user

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USER_ID = 21
AGENT_HASH = "cd34"


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _js_code(text: str) -> str:
    """去掉整行 ``//`` 注释后的 JS 代码（注释里可以写「不再请求 X」的说明）。"""
    return "\n".join(
        "" if line.strip().startswith("//") else line for line in text.splitlines()
    )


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
            username="s4batch",
            password_hash="$2b$fake-hash-not-used",
            is_admin=False,
            created_at=datetime(2026, 1, 1, 8, 0, 0),
        ))
        db.add(AgentProfile(
            id=1,
            user_id=USER_ID,
            hash=AGENT_HASH,
            totp_secret="JBSWY3DPEHPK3PXP",
            name="S4 Batch Agent",
            status="initialized",
            sr_enabled=False,
            created_at=datetime(2026, 1, 2, 9, 0, 0),
        ))
        db.commit()
    finally:
        db.close()
    return engine, Session


def _client(Session, *, user=None) -> TestClient:
    api = FastAPI()
    api.include_router(ui_settings.router)

    fake_user = user or SimpleNamespace(
        id=USER_ID, username="s4batch", is_admin=False
    )

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    api.dependency_overrides[database.get_db] = _get_db
    api.dependency_overrides[get_current_user] = lambda: fake_user
    return TestClient(api)


def _rows(Session):
    db = Session()
    try:
        return {
            (row.key, row.agent_hash): row.value
            for row in db.query(AgentConfig).all()
        }
    finally:
        db.close()


def _get_settings(client: TestClient) -> dict:
    resp = client.get(f"/api/ui/settings/agent?agent_hash={AGENT_HASH}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _patch_session(monkeypatch, Session) -> None:
    """``get_effective_config()`` 内部用 ``models.database.SessionLocal`` 取配置，
    必须指到本用例的临时库，否则读的是进程级 DATABASE_URL（与种子数据无关）。"""
    monkeypatch.setattr(database, "SessionLocal", Session)


# ────────────────────────────────────────────────────────────────────
# 1. GET：字段 + source + revision
# ────────────────────────────────────────────────────────────────────

class TestSettingsRead:
    def test_unconfigured_fields_are_explicitly_default(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_session(monkeypatch, Session)
        try:
            data = _get_settings(_client(Session))
        finally:
            engine.dispose()

        assert data["ok"] is True
        assert data["source"] == "default"
        assert data["agent_hash"] == AGENT_HASH
        assert isinstance(data["revision"], str) and data["revision"]
        by_key = {(f["key"], f["channel"]): f for f in data["fields"]}
        assert by_key[("heartbeat.interval", None)]["value"] == 900
        assert by_key[("heartbeat.interval", None)]["source"] == "default"
        assert by_key[("heartbeat.interval", None)]["default"] == 900
        assert by_key[("session.auto_load", None)]["source"] == "default"
        assert by_key[("streaming", "wechat")]["source"] == "default"
        assert by_key[("sr_enabled", None)]["value"] is False
        # 渠道分组由服务端给出（前端不自己拼）
        assert data["channel_groups"]

    def test_db_rows_are_source_db_and_change_revision(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_session(monkeypatch, Session)
        db = Session()
        try:
            db.add(AgentConfig(
                key=f"agents/{AGENT_HASH}/heartbeat.interval",
                value="300",
                agent_hash=AGENT_HASH,
                updated_at=datetime(2026, 3, 1, 10, 0, 0),
            ))
            db.commit()
        finally:
            db.close()
        try:
            client = _client(Session)
            data = _get_settings(client)
        finally:
            engine.dispose()

        by_key = {(f["key"], f["channel"]): f for f in data["fields"]}
        assert by_key[("heartbeat.interval", None)]["value"] == 300
        assert by_key[("heartbeat.interval", None)]["source"] == "db"
        assert data["source"] == "db"
        assert data["revision"]

    def test_read_failure_is_expressed_not_defaults(self, monkeypatch):
        engine, Session = _make_sessionmaker()

        def _boom(self, channel=None):
            raise ConfigReadError("OperationalError: mysql+pymysql://root:s3cr3t@db.internal/feclaw")

        monkeypatch.setattr(
            "services.tools.base.AgentToolsServiceBase.get_effective_config", _boom
        )
        try:
            resp = _client(Session).get(
                f"/api/ui/settings/agent?agent_hash={AGENT_HASH}"
            )
        finally:
            engine.dispose()

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is False
        assert data["source"] == "error"
        assert data["fields"] is None
        assert data["revision"] is None
        assert data["error_code"] == "config_read_error"
        assert "heartbeat.interval" not in resp.text  # 不再交出一份假配置
        assert "s3cr3t" not in resp.text


# ────────────────────────────────────────────────────────────────────
# 2. PUT：一次提交多键 + 逐项结果
# ────────────────────────────────────────────────────────────────────

class TestBatchSave:
    def test_three_keys_saved_in_one_request(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_session(monkeypatch, Session)
        try:
            client = _client(Session)
            base = _get_settings(client)
            resp = client.put(
                "/api/ui/settings/agent",
                json={
                    "agent_hash": AGENT_HASH,
                    "base_revision": base["revision"],
                    "updates": [
                        {"key": "heartbeat.interval", "value": "300"},
                        {"key": "streaming", "value": "false", "channel": "web"},
                        {"key": "show_tool_calls", "value": "true", "channel": "web"},
                    ],
                },
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["ok"] is True
            assert data["conflict"] is False
            assert [item["key"] for item in data["saved"]] == [
                "heartbeat.interval", "streaming", "show_tool_calls",
            ]
            assert data["failed"] == []
            # 一次提交后的新 revision 必须与重新读取的一致（稳定摘要）
            assert data["revision"] == _get_settings(client)["revision"]
            assert data["revision"] != base["revision"]

            rows = _rows(Session)
        finally:
            engine.dispose()

        assert rows[(f"agents/{AGENT_HASH}/heartbeat.interval", AGENT_HASH)] == "300"
        # 渠道键沿用 set_config 的口径：channels/{channel}/{key}
        assert rows[(f"channels/web/streaming", AGENT_HASH)] == "false"

    def test_partial_failure_identifies_the_exact_keys(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_session(monkeypatch, Session)
        try:
            client = _client(Session)
            base = _get_settings(client)
            resp = client.put(
                "/api/ui/settings/agent",
                json={
                    "agent_hash": AGENT_HASH,
                    "base_revision": base["revision"],
                    "updates": [
                        {"key": "heartbeat.interval", "value": "120"},
                        {"key": "definitely.not_a_key", "value": "x"},
                        {"key": "session.summary_trigger_count", "value": "abc"},
                    ],
                },
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["ok"] is False
            assert [item["key"] for item in data["saved"]] == ["heartbeat.interval"]
            failed = {item["key"]: item for item in data["failed"]}
            assert set(failed) == {"definitely.not_a_key", "session.summary_trigger_count"}
            assert failed["definitely.not_a_key"]["code"] == "unknown_key"
            assert failed["session.summary_trigger_count"]["code"] == "invalid_value"
            # 逐项结果必须能定位到具体键（不是一句「部分配置保存失败」）
            assert failed["session.summary_trigger_count"]["error"]
            assert data["revision"]  # 新 revision 仍然可继续保存
            rows = _rows(Session)
        finally:
            engine.dispose()

        # 合法项在同一请求内已保存
        assert rows[(f"agents/{AGENT_HASH}/heartbeat.interval", AGENT_HASH)] == "120"

    def test_unknown_channel_is_item_level_failure(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_session(monkeypatch, Session)
        try:
            client = _client(Session)
            base = _get_settings(client)
            data = client.put(
                "/api/ui/settings/agent",
                json={
                    "agent_hash": AGENT_HASH,
                    "base_revision": base["revision"],
                    "updates": [
                        {"key": "streaming", "value": "true", "channel": "telegram"},
                    ],
                },
            ).json()
        finally:
            engine.dispose()

        assert data["ok"] is False
        assert data["failed"][0]["code"] == "invalid_channel"
        assert data["saved"] == []

    def test_sr_enabled_written_on_agent_profile(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_session(monkeypatch, Session)
        try:
            client = _client(Session)
            base = _get_settings(client)
            data = client.put(
                "/api/ui/settings/agent",
                json={
                    "agent_hash": AGENT_HASH,
                    "base_revision": base["revision"],
                    "updates": [{"key": "sr_enabled", "value": "true"}],
                },
            ).json()
            db = Session()
            try:
                agent = db.query(AgentProfile).filter(
                    AgentProfile.hash == AGENT_HASH
                ).first()
                sr_enabled = agent.sr_enabled
            finally:
                db.close()
        finally:
            engine.dispose()

        assert data["ok"] is True
        assert data["saved"][0]["key"] == "sr_enabled"
        assert sr_enabled is True


# ────────────────────────────────────────────────────────────────────
# 3. revision 冲突：明确信号 + 不静默覆盖
# ────────────────────────────────────────────────────────────────────

class TestRevisionConflict:
    def test_stale_base_revision_is_409_and_writes_nothing(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_session(monkeypatch, Session)
        try:
            client = _client(Session)
            base = _get_settings(client)

            # 另一个会话先写入：直接改 DB（模拟并发编辑）
            db = Session()
            try:
                db.add(AgentConfig(
                    key=f"agents/{AGENT_HASH}/heartbeat.interval",
                    value="777",
                    agent_hash=AGENT_HASH,
                    updated_at=datetime(2026, 4, 1, 10, 0, 0),
                ))
                db.commit()
            finally:
                db.close()

            resp = client.put(
                "/api/ui/settings/agent",
                json={
                    "agent_hash": AGENT_HASH,
                    "base_revision": base["revision"],  # 旧版本
                    "updates": [
                        {"key": "heartbeat.interval", "value": "111"},
                    ],
                },
            )
            assert resp.status_code == 409, resp.text
            data = resp.json()
            assert data["ok"] is False
            assert data["conflict"] is True
            assert data["code"] == "revision_conflict"
            assert data["revision"] == _get_settings(client)["revision"]
            rows = _rows(Session)
        finally:
            engine.dispose()

        # 旧版本提交不得覆盖并发写入的值
        assert rows[(f"agents/{AGENT_HASH}/heartbeat.interval", AGENT_HASH)] == "777"

    def test_missing_base_revision_is_explicitly_rejected(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_session(monkeypatch, Session)
        try:
            client = _client(Session)
            resp = client.put(
                "/api/ui/settings/agent",
                json={
                    "agent_hash": AGENT_HASH,
                    "updates": [{"key": "heartbeat.interval", "value": "111"}],
                },
            )
        finally:
            engine.dispose()

        assert resp.status_code == 400, resp.text
        data = resp.json()
        assert data["ok"] is False
        assert data["code"] == "revision_required"


# ────────────────────────────────────────────────────────────────────
# 4. 提交阶段 DB 故障：不谎报成功
# ────────────────────────────────────────────────────────────────────

class _CommitBrokenSession:
    """查询正常、commit 抛异常：模拟提交阶段 DB 故障。"""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def commit(self):
        raise RuntimeError(
            "OperationalError: mysql+pymysql://root:s3cr3t@db.internal/feclaw down"
        )


class TestCommitFailure:
    def test_commit_failure_marks_every_accepted_item_failed(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_session(monkeypatch, Session)
        api = FastAPI()
        api.include_router(ui_settings.router)

        def _get_db():
            real = Session()
            wrapped = _CommitBrokenSession(real)
            try:
                yield wrapped
            finally:
                real.close()

        api.dependency_overrides[database.get_db] = _get_db
        api.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            id=USER_ID, username="s4batch", is_admin=False
        )
        client = TestClient(api)
        try:
            base = _get_settings(client)
            resp = client.put(
                "/api/ui/settings/agent",
                json={
                    "agent_hash": AGENT_HASH,
                    "base_revision": base["revision"],
                    "updates": [
                        {"key": "heartbeat.interval", "value": "120"},
                        {"key": "streaming", "value": "false", "channel": "web"},
                    ],
                },
            )
        finally:
            engine.dispose()

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is False
        assert data["saved"] == []
        assert {item["key"] for item in data["failed"]} == {
            "heartbeat.interval", "streaming",
        }
        for item in data["failed"]:
            assert item["code"] == "db_error"
            assert item["error"]
        assert "s3cr3t" not in resp.text


# ────────────────────────────────────────────────────────────────────
# 5. 前端：删硬编码、一次一个请求、失败可定位
# ────────────────────────────────────────────────────────────────────

class TestSettingsFrontend:
    def test_wechat_streaming_hardcode_is_gone(self):
        code = _js_code(_read("templates/agent_settings_main.html"))
        # 旧常量：{ key: 'streaming', value: 'false', channel: 'wechat' }
        assert "value: 'false'" not in code
        assert "部分配置保存失败" not in code

    def test_save_sends_exactly_one_batch_request(self):
        code = _js_code(_read("templates/agent_settings_main.html"))
        assert code.count("Auth.fetch('/api/ui/settings/agent'") == 1
        assert code.count("method: 'PUT'") == 1
        # 旧的 10 次逐键 PUT /api/settings 必须消失（含循环写法）
        assert "/api/settings" not in code
        assert "for (const u of updates)" not in code
        # 草稿带 base_revision
        assert "base_revision" in code

    def test_save_failure_lists_failed_keys_and_says_not_saved(self):
        code = _js_code(_read("templates/agent_settings_main.html"))
        assert "未保存" in code
        assert "failed" in code
        assert "conflict" in code

    def test_load_reads_fields_revision_from_server(self):
        code = _js_code(_read("templates/agent_settings_main.html"))
        assert "fields" in code
        assert "revision" in code
        # 不再用 `|| 900` 之类的前端默认值兜底
        assert "|| 900" not in code
        assert "|| 50" not in code


# ────────────────────────────────────────────────────────────────────
# 6. 挂载与鉴权
# ────────────────────────────────────────────────────────────────────

class TestMountAndAuth:
    def test_route_mounted_only_in_normal_mode(self):
        import main

        baseline = dict(
            expose_docs=False, desktop_enabled=False, start_background_tasks=False
        )
        normal_paths = [r.path for r in main.create_app(mode="normal", **baseline).routes]
        cold_paths = [r.path for r in main.create_app(mode="cold", **baseline).routes]
        assert "/api/ui/settings/agent" in normal_paths
        assert "/api/ui/settings/agent" not in cold_paths
        assert len(cold_paths) == 17

    def test_anonymous_is_401(self):
        from main import app as main_app

        resp = TestClient(main_app).get(
            f"/api/ui/settings/agent?agent_hash={AGENT_HASH}",
            headers={"Host": "testserver"},
        )
        assert resp.status_code == 401, resp.text
