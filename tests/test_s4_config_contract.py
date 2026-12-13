"""S4 commit1：配置读取带 ``source`` / ``revision``，且不再吞 DB 错误回落默认值。

背景（``notes/refactor/FRONTEND-CONTRACT.md`` §3.4 / §3.7 / §3.8 / §5.1 / §6-S4）：

* ``AgentToolsService.get_effective_config()`` 过去在 DB 异常时 **回落
  ``DEFAULT_CONFIG`` 并返回**，调用方无从区分「数据库真的没配」与「数据库炸了」；
* ``/api/agent/{h}/config`` 过去在 VFS 读失败时用 ``DEFAULT_SOUL`` /
  ``DEFAULT_IDENTITY`` **冒充真实人格**，响应里也没有「这个值从哪来」与版本号。

本文件锁定：

1. ``get_effective_config()`` 失败必须**抛可区分异常**（``ConfigReadError``），
   绝不返回默认值冒充成功；成功时返回带 ``source`` / ``sources`` / ``revision``
   的 dict 子类（旧调用方 ``cfg[key]`` 不受影响）。
2. ``/api/agent/{h}/config`` 新增 ``source``（``db|env|default|error``）与
   ``revision``；**未配置**时返回空内容 + 明确的「未配置」，不再用
   ``DEFAULT_SOUL`` 冒充；DB/VFS 故障时 ``source=="error"`` 且不返回默认人格。
3. ``revision`` 是稳定摘要：同样内容两次读取相同，内容/更新时间变化后可被检测。
4. ``/api/settings`` 吸收 ``ConfigReadError`` 并显式表达失败（``ok:false`` +
   ``source:"error"``），不返回带默认值的假成功。

正例使用 per-test 临时 SQLite（自建 engine / sessionmaker，随后用 monkeypatch
替换 ``SessionLocal``），反例用会抛异常的替身 session；不连 MySQL/Redis/网络，
也不使用 ``tests/conftest.py::real_db`` 的 sys.modules 扫描夹具。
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
import routers.agent_config as agent_config_module
import routers.feclaw_domain as feclaw_domain_module
from models.database import (
    AgentConfig,
    AgentProfile,
    Base,
    User,
    load_all_models,
)
from services.agent_init_service import DEFAULT_IDENTITY, DEFAULT_SOUL
from services.tools.base import (
    DEFAULT_CONFIG,
    AgentToolsServiceBase,
    ConfigReadError,
    EffectiveConfig,
)
from utils.auth import get_current_user

USER_ID = 11
AGENT_HASH = "ab12"


# ────────────────────────────────────────────────────────────────────
# 临时 SQLite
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
            username="s4owner",
            password_hash="$2b$fake-hash-not-used",
            is_admin=False,
            created_at=datetime(2026, 1, 1, 8, 0, 0),
        ))
        db.add(AgentProfile(
            id=1,
            user_id=USER_ID,
            hash=AGENT_HASH,
            totp_secret="JBSWY3DPEHPK3PXP",
            name="S4 Agent",
            status="initialized",
            sr_enabled=False,
            created_at=datetime(2026, 1, 2, 9, 0, 0),
        ))
        db.commit()
    finally:
        db.close()
    return engine, Session


def _service(agent_hash=AGENT_HASH):
    """只带 ``agent_hash`` 的 AgentToolsServiceBase 实例。

    ``get_effective_config`` 只读 ``self.agent_hash``；不跑 ``__init__``
    可以避开 VFS / 权限服务的构造（那些与本函数的错误语义无关）。
    """
    svc = AgentToolsServiceBase.__new__(AgentToolsServiceBase)
    svc.agent_hash = agent_hash
    return svc


class _FakeVFS:
    """按文件名返回内容；缺失返回 VFS 真实错误文本（见 virtual_filesystem）。"""

    def __init__(self, files=None):
        self.files = dict(files or {})

    def read_file(self, path: str) -> str:
        for suffix, content in self.files.items():
            if path.endswith(suffix):
                return content
        return f"Error: 文件不存在: {path}"


class _FakeToolsService:
    """替换 ``services.agent_tools_service.AgentToolsService``（端点内延迟 import）。"""

    files: dict = {}

    def __init__(self, agent_hash):
        self.agent_hash = agent_hash
        self.vfs = _FakeVFS(self.files)


def _client(Session, *, user=None) -> TestClient:
    """把 ``routers.agent_config`` 挂到最小 app，依赖覆盖注入 DB / 会话。"""
    api = FastAPI()
    api.include_router(agent_config_module.router)

    fake_user = user or SimpleNamespace(id=USER_ID, username="s4owner", is_admin=False)

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    api.dependency_overrides[database.get_db] = _get_db
    api.dependency_overrides[get_current_user] = lambda: fake_user
    return TestClient(api)


# ────────────────────────────────────────────────────────────────────
# 1. get_effective_config：DB 错误不得回落默认值
# ────────────────────────────────────────────────────────────────────

class _BrokenSession:
    def query(self, *args, **kwargs):
        raise RuntimeError(
            "OperationalError: mysql+pymysql://root:s3cr3t@db.internal:3306/feclaw down"
        )

    def close(self):
        pass


class TestGetEffectiveConfigFailure:
    def test_db_error_raises_instead_of_returning_defaults(self, monkeypatch):
        monkeypatch.setattr(database, "SessionLocal", lambda: _BrokenSession())
        with pytest.raises(ConfigReadError) as excinfo:
            _service().get_effective_config()
        # 失败必须可区分（调用方据此表达错误，而不是显示「已生效」）
        assert excinfo.value.error_code == "config_read_error"

    def test_never_returns_default_dict_on_db_error(self, monkeypatch):
        monkeypatch.setattr(database, "SessionLocal", lambda: _BrokenSession())
        try:
            result = _service().get_effective_config()
        except ConfigReadError:
            return
        pytest.fail(f"DB 故障时不得回落默认值冒充成功，实际返回 {result!r}")

    def test_session_creation_failure_is_also_a_config_read_error(self, monkeypatch):
        def _boom():
            raise RuntimeError("could not connect to server")

        monkeypatch.setattr(database, "SessionLocal", _boom)
        with pytest.raises(ConfigReadError):
            _service().get_effective_config()


class TestEffectiveConfigSources:
    def test_all_default_values_are_marked_default(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        monkeypatch.setattr(database, "SessionLocal", Session)
        try:
            cfg = _service().get_effective_config()
        finally:
            engine.dispose()

        assert isinstance(cfg, dict)  # 旧调用方 cfg[key] 不变
        assert isinstance(cfg, EffectiveConfig)
        assert cfg.source == "default"
        assert set(cfg.sources) >= set(DEFAULT_CONFIG)
        for key in DEFAULT_CONFIG:
            assert cfg.sources[key] == "default"
            assert cfg[key] == DEFAULT_CONFIG[key]
        assert isinstance(cfg.revision, str) and cfg.revision

    def test_db_rows_are_marked_db_and_win_over_defaults(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        db = Session()
        try:
            db.add(AgentConfig(
                key=f"agents/{AGENT_HASH}/heartbeat.interval",
                value="123",
                agent_hash=AGENT_HASH,
                updated_at=datetime(2026, 2, 1, 10, 0, 0),
            ))
            db.add(AgentConfig(
                key="global/session.auto_load",
                value="false",
                agent_hash=None,
                updated_at=datetime(2026, 2, 1, 10, 0, 0),
            ))
            db.commit()
        finally:
            db.close()

        monkeypatch.setattr(database, "SessionLocal", Session)
        try:
            cfg = _service().get_effective_config()
        finally:
            engine.dispose()

        assert cfg["heartbeat.interval"] == 123  # 解析成 int，不是字符串
        assert cfg.sources["heartbeat.interval"] == "db"
        assert cfg["session.auto_load"] is False
        assert cfg.sources["session.auto_load"] == "db"
        # 未被覆盖的键仍是默认值，且来源标成 default（不是「假 db」）
        assert cfg.sources["show_tool_calls"] == "default"
        assert cfg.source == "db"

    def test_revision_is_stable_and_changes_with_rows(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        monkeypatch.setattr(database, "SessionLocal", Session)
        try:
            svc = _service()
            first = svc.get_effective_config().revision
            second = svc.get_effective_config().revision
            assert first == second  # 稳定摘要，不是随机数/时间戳

            db = Session()
            try:
                db.add(AgentConfig(
                    key=f"agents/{AGENT_HASH}/streaming",
                    value="false",
                    agent_hash=AGENT_HASH,
                    updated_at=datetime(2026, 2, 2, 10, 0, 0),
                ))
                db.commit()
            finally:
                db.close()

            third = svc.get_effective_config().revision
            assert third != first  # 内容变化可被检测
        finally:
            engine.dispose()


# ────────────────────────────────────────────────────────────────────
# 2. /api/agent/{h}/config：source / revision / 不再用 DEFAULT_* 冒充
# ────────────────────────────────────────────────────────────────────

class TestAgentConfigReadContract:
    def test_unconfigured_returns_explicit_unconfigured_not_default_persona(
        self, monkeypatch
    ):
        engine, Session = _make_sessionmaker()
        _FakeToolsService.files = {}
        monkeypatch.setattr(
            "services.agent_tools_service.AgentToolsService", _FakeToolsService
        )
        try:
            resp = _client(Session).get(f"/api/agent/{AGENT_HASH}/config")
        finally:
            engine.dispose()

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["source"] == "default"
        assert data["configured"] is False
        assert "未配置" in (data["message"] or "")
        # 绝不用默认人格冒充真实内容
        assert data["soul"] == ""
        assert data["identity"] == ""
        assert data["user"] == ""
        assert DEFAULT_SOUL not in resp.text
        assert DEFAULT_IDENTITY not in resp.text
        assert data["sources"] == {
            "soul": "missing",
            "identity": "missing",
            "user": "missing",
            "persona": "missing",
        }
        # 旧字段保留
        for key in ("status", "soul", "identity", "user", "persona"):
            assert key in data
        assert isinstance(data["revision"], str) and data["revision"]

    def test_configured_returns_real_content_and_db_source(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        db = Session()
        try:
            db.add(AgentConfig(
                key=f"agents/{AGENT_HASH}/persona",
                value="===SOUL===\n真实人格",
                agent_hash=AGENT_HASH,
                updated_at=datetime(2026, 2, 3, 10, 0, 0),
            ))
            db.commit()
        finally:
            db.close()

        _FakeToolsService.files = {
            "soul.md": "我的人格",
            "identity.md": "我的身份",
            "user.md": "用户画像",
        }
        monkeypatch.setattr(
            "services.agent_tools_service.AgentToolsService", _FakeToolsService
        )
        try:
            data = _client(Session).get(f"/api/agent/{AGENT_HASH}/config").json()
        finally:
            engine.dispose()

        assert data["ok"] is True
        assert data["source"] == "db"
        assert data["configured"] is True
        assert data["soul"] == "我的人格"
        assert data["identity"] == "我的身份"
        assert data["user"] == "用户画像"
        assert data["persona"] == "===SOUL===\n真实人格"
        assert data["sources"]["soul"] == "vfs"
        assert data["sources"]["persona"] == "db"

    def test_revision_changes_when_content_changes(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _FakeToolsService.files = {"soul.md": "第一版"}
        monkeypatch.setattr(
            "services.agent_tools_service.AgentToolsService", _FakeToolsService
        )
        try:
            client = _client(Session)
            rev1 = client.get(f"/api/agent/{AGENT_HASH}/config").json()["revision"]
            rev1_again = client.get(f"/api/agent/{AGENT_HASH}/config").json()["revision"]
            _FakeToolsService.files = {"soul.md": "第二版"}
            rev2 = client.get(f"/api/agent/{AGENT_HASH}/config").json()["revision"]
        finally:
            engine.dispose()

        assert rev1 == rev1_again
        assert rev2 != rev1

    def test_db_failure_is_source_error_and_never_default_persona(self, monkeypatch):
        engine, Session = _make_sessionmaker()

        class _PersonaBrokenSession:
            """AgentProfile 查询正常；AgentConfig（persona）查询模拟 DB 故障。"""

            def __init__(self, real):
                self._real = real

            def query(self, *entities, **kwargs):
                if AgentConfig in entities:
                    raise RuntimeError(
                        "OperationalError: mysql+pymysql://root:s3cr3t@db.internal:3306/feclaw down"
                    )
                return self._real.query(*entities, **kwargs)

            def close(self):
                self._real.close()

        _FakeToolsService.files = {"soul.md": "真实人格"}  # 即使 VFS 可读也不该掩盖 DB 故障
        monkeypatch.setattr(
            "services.agent_tools_service.AgentToolsService", _FakeToolsService
        )

        api = FastAPI()
        api.include_router(agent_config_module.router)

        def _get_db():
            real = Session()
            wrapped = _PersonaBrokenSession(real)
            try:
                yield wrapped
            finally:
                wrapped.close()

        api.dependency_overrides[database.get_db] = _get_db
        api.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            id=USER_ID, username="s4owner", is_admin=False
        )
        try:
            resp = TestClient(api).get(f"/api/agent/{AGENT_HASH}/config")
        finally:
            engine.dispose()

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is False
        assert data["source"] == "error"
        assert data["error_code"] == "config_read_error"
        # 不得把默认人格当真实内容交出去
        assert DEFAULT_SOUL not in resp.text
        # 不得把 DSN / 口令带出到响应体
        assert "s3cr3t" not in resp.text
        assert "db.internal" not in resp.text


# ────────────────────────────────────────────────────────────────────
# 3. /api/settings：吸收 ConfigReadError，显式表达失败
# ────────────────────────────────────────────────────────────────────

class _HostService:
    """替换端点内延迟 import 的 AgentToolsService；真实实现来自基类。"""

    files: dict = {}

    _parse_config_value = AgentToolsServiceBase._parse_config_value

    def __init__(self, agent_hash):
        self.agent_hash = agent_hash

    def get_effective_config(self, channel=None):
        return AgentToolsServiceBase.get_effective_config(self, channel)


def _settings_client(Session) -> TestClient:
    api = FastAPI()
    api.include_router(feclaw_domain_module.router)
    api.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=USER_ID, username="s4owner", is_admin=False
    )
    return TestClient(api)


class TestSettingsReadContract:
    def test_success_keeps_old_fields_and_adds_source_revision(self, monkeypatch):
        engine, Session = _make_sessionmaker()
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

        monkeypatch.setattr(feclaw_domain_module, "SessionLocal", Session)
        monkeypatch.setattr(database, "SessionLocal", Session)
        monkeypatch.setattr(
            "services.agent_tools_service.AgentToolsService", _HostService
        )
        try:
            resp = _settings_client(Session).get(
                "/api/settings", headers={"host": "ab12.test.local"}
            )
        finally:
            engine.dispose()

        assert resp.status_code == 200, resp.text
        data = resp.json()
        # 旧字段（形状）全部保留
        for key in ("global", "web", "wechat", "sr_enabled"):
            assert key in data
        assert data["global"]["heartbeat.interval"] == 300
        assert data["ok"] is True
        assert data["source"] == "db"
        assert isinstance(data["revision"], str) and data["revision"]

    def test_db_failure_is_expressed_not_faked(self, monkeypatch):
        engine, Session = _make_sessionmaker()

        class _FailingService:
            def __init__(self, agent_hash):
                self.agent_hash = agent_hash

            def get_effective_config(self, channel=None):
                raise ConfigReadError(
                    "OperationalError: mysql+pymysql://root:s3cr3t@db.internal:3306/feclaw"
                )

        monkeypatch.setattr(feclaw_domain_module, "SessionLocal", Session)
        monkeypatch.setattr(
            "services.agent_tools_service.AgentToolsService", _FailingService
        )
        try:
            resp = _settings_client(Session).get(
                "/api/settings", headers={"host": "ab12.test.local"}
            )
        finally:
            engine.dispose()

        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is False
        assert data["source"] == "error"
        assert data["error_code"] == "config_read_error"
        # 失败时不得再交出「带默认值的假配置」
        assert data["global"] is None
        assert data["web"] is None
        assert data["wechat"] is None
        assert "heartbeat.interval" not in resp.text
        assert "s3cr3t" not in resp.text
        assert "db.internal" not in resp.text
