"""C-2 回归：设置页写的「深度思考」必须被运行时读到（先红）。

真实浏览器 E2E（2026-12-06）：
    Web 设置页「深度思考」→「保存成功」→ 刷新仍显示已开启，但运行时**不生效**。

根因（写读命名空间错位 + 大小写敏感）：

* 写：``routers/ui_settings.py::_apply_update`` 落 ``channels/web/deep_thinking``
  （与 ``AgentToolsService.set_config(key, channel=...)`` 同口径）；
* 读：``services/agent_executor.py::chat_with_tools`` 只查
  ``agents/<hash>/deep_thinking``，且用 ``_dt.value.strip() == 'True'`` ——
  即使写到了 agents 命名空间，设置页写入的是小写 ``true``，也永远判不真。

本文件锁定：

1. 走**真实写入路径**（设置页 ``PUT /api/ui/settings/agent``）写入后，executor
   的运行时读取为 True；
2. 运行时命名空间统一：``channels/<channel>/<key>`` 优先，回退
   ``agents/<hash>/<key>`` / ``global/<key>``（由 ``get_effective_config`` 合并，
   以实际写入路径为准）；
3. 布尔解析大小写不敏感（``true/True/TRUE/1/yes`` 为真，
   ``false/False/FALSE/0/no/off`` 为假）；
4. 渠道之间不串读（web 的写入不影响 wechat 通道的有效值）；
5. ``chat_with_tools`` 真的把结果用于 ``reasoning_effort``，不是只读不用。

全部用 per-test 临时 SQLite；不连 MySQL/Redis/网络/LLM。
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
import services.agent_executor as agent_executor_module
import services.permission_service as permission_service
from config import settings
from models.database import (
    AgentConfig,
    AgentProfile,
    Base,
    User,
    load_all_models,
)
from services.agent_executor import AgentExecutor
from services.execution_policy import ExecutionContext
from services.tools.base import AgentToolsServiceBase
from utils.auth import get_current_user

USER_ID = 41
AGENT_HASH = "aa11"
OTHER_HASH = "bb22"

DEEP_THINKING = "deep_thinking"


# ────────────────────────────────────────────────────────────────────
# 临时 SQLite：一个用户 + 两个 Agent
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
            username="runtime-config-owner",
            password_hash="$2b$fake-hash-not-used",
            is_admin=False,
            created_at=datetime(2026, 1, 1, 8, 0, 0),
        ))
        for _id, _hash in ((1, AGENT_HASH), (2, OTHER_HASH)):
            db.add(AgentProfile(
                id=_id,
                user_id=USER_ID,
                hash=_hash,
                totp_secret="JBSWY3DPEHPK3PXP",
                name=f"Agent {_hash}",
                status="initialized",
                sr_enabled=False,
                created_at=datetime(2026, 1, 2, 9, 0, 0),
            ))
        db.commit()
    finally:
        db.close()
    return engine, Session


def _patch_sessions(monkeypatch, Session) -> None:
    """``get_effective_config`` / ``set_config`` / ``PermissionService`` 都用
    调用时才 import 的 ``SessionLocal``，必须指到本用例的临时库。"""
    monkeypatch.setattr(database, "SessionLocal", Session)
    monkeypatch.setattr(permission_service, "SessionLocal", Session)


def _seed_config(Session, key: str, value: str, agent_hash: str = AGENT_HASH,
                 channel: str = None) -> None:
    db = Session()
    try:
        db.add(AgentConfig(
            key=key,
            value=value,
            agent_hash=agent_hash,
            channel=channel,
            updated_at=datetime(2026, 3, 1, 10, 0, 0),
        ))
        db.commit()
    finally:
        db.close()


def _seed_channel(Session, key: str, value: str, *, agent_hash: str = AGENT_HASH,
                  channel: str = "web") -> None:
    _seed_config(Session, f"channels/{channel}/{key}", value,
                 agent_hash=agent_hash, channel=channel)


def _seed_agent(Session, key: str, value: str, *,
                agent_hash: str = AGENT_HASH) -> None:
    _seed_config(Session, f"agents/{agent_hash}/{key}", value,
                 agent_hash=agent_hash)


def _config_rows(Session):
    db = Session()
    try:
        return {
            (row.key, row.agent_hash): row.value
            for row in db.query(AgentConfig).all()
        }
    finally:
        db.close()


def _tools(agent_hash: str = AGENT_HASH) -> AgentToolsServiceBase:
    """只带 agent_hash 的服务实例；不跑 __init__（避开 VFS/权限构造）。"""
    svc = AgentToolsServiceBase.__new__(AgentToolsServiceBase)
    svc.agent_hash = agent_hash
    return svc


def _executor(channel: str = "web", agent_hash: str = AGENT_HASH) -> AgentExecutor:
    context = ExecutionContext(
        user_id=str(USER_ID),
        agent_hash=agent_hash,
        channel=channel,
    )
    return AgentExecutor(agent_hash, _tools(agent_hash), execution_context=context)


def _client(Session) -> TestClient:
    api = FastAPI()
    api.include_router(ui_settings.router)

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    fake_user = SimpleNamespace(id=USER_ID, username="u41", is_admin=False)
    api.dependency_overrides[database.get_db] = _get_db
    api.dependency_overrides[get_current_user] = lambda: fake_user
    return TestClient(api)


# ────────────────────────────────────────────────────────────────────
# 1. 真实写入路径（设置页 PUT）→ 运行时读取
# ────────────────────────────────────────────────────────────────────

class TestSettingsWriteReachesRuntime:
    def test_web_put_then_executor_reads_true(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _client(Session)
            base = client.get(
                f"/api/ui/settings/agent?agent_hash={AGENT_HASH}"
            ).json()
            assert base["ok"] is True, base
            field = next(
                f for f in base["fields"]
                if f["key"] == DEEP_THINKING and f["channel"] == "web"
            )
            assert field["value"] is False  # 默认关闭

            saved = client.put(
                "/api/ui/settings/agent",
                json={
                    "agent_hash": AGENT_HASH,
                    "base_revision": base["revision"],
                    "updates": [
                        {"key": DEEP_THINKING, "value": True, "channel": "web"},
                    ],
                },
            )
            assert saved.status_code == 200, saved.text
            assert saved.json()["ok"] is True, saved.text

            # 写入路径确实是 channels/web/deep_thinking（不是 agents/<h>）。
            rows = _config_rows(Session)
            assert rows[(f"channels/web/{DEEP_THINKING}", AGENT_HASH)] == "true"

            # 运行时：同一个值必须被读到。
            executor = _executor(channel="web")
            assert executor._resolve_deep_thinking() is True
        finally:
            engine.dispose()

    def test_executor_default_is_false_when_nothing_saved(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            executor = _executor(channel="web")
            assert executor._resolve_deep_thinking() is False
        finally:
            engine.dispose()


# ────────────────────────────────────────────────────────────────────
# 2. 命名空间优先级（以实际写入路径为准）+ 大小写不敏感
# ────────────────────────────────────────────────────────────────────

TRUE_VALUES = ["true", "True", "TRUE", "1", "yes"]
FALSE_VALUES = ["false", "False", "FALSE", "0", "no", "off"]


class TestRuntimeNamespaceAndCase:
    @pytest.mark.parametrize("raw", TRUE_VALUES)
    def test_channel_value_true_case_variants(self, monkeypatch, raw):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            _seed_channel(Session, DEEP_THINKING, raw)
            assert _executor(channel="web")._resolve_deep_thinking() is True
        finally:
            engine.dispose()

    @pytest.mark.parametrize("raw", FALSE_VALUES)
    def test_channel_value_false_case_variants(self, monkeypatch, raw):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            _seed_channel(Session, DEEP_THINKING, raw)
            assert _executor(channel="web")._resolve_deep_thinking() is False
        finally:
            engine.dispose()

    @pytest.mark.parametrize("raw", ["true", "TRUE"])
    def test_agents_namespace_fallback(self, monkeypatch, raw):
        """只写 ``agents/<h>/deep_thinking``（旧命名空间）时仍必须读到。"""
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            _seed_agent(Session, DEEP_THINKING, raw)
            assert _executor(channel="web")._resolve_deep_thinking() is True
        finally:
            engine.dispose()

    def test_channel_value_wins_over_agents_value(self, monkeypatch):
        """两条都写时以设置页实际写入的渠道值为准（channels 覆盖 agents）。"""
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            _seed_agent(Session, DEEP_THINKING, "true")
            _seed_channel(Session, DEEP_THINKING, "false")
            assert _executor(channel="web")._resolve_deep_thinking() is False

            # 反向再钉一次：渠道 true 覆盖 agents false。
            db = Session()
            try:
                row = db.query(AgentConfig).filter(
                    AgentConfig.key == f"channels/web/{DEEP_THINKING}",
                    AgentConfig.agent_hash == AGENT_HASH,
                ).first()
                row.value = "TRUE"
                row.updated_at = datetime(2026, 3, 2, 10, 0, 0)
                db.commit()
            finally:
                db.close()
            assert _executor(channel="web")._resolve_deep_thinking() is True
        finally:
            engine.dispose()

    def test_channels_do_not_leak_across_channels(self, monkeypatch):
        """Web 的 deep_thinking 不能被微信渠道读到（每个渠道各自命名空间）。"""
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            _seed_channel(Session, DEEP_THINKING, "true", channel="web")
            assert _executor(channel="web")._resolve_deep_thinking() is True
            assert _executor(channel="wechat")._resolve_deep_thinking() is False
        finally:
            engine.dispose()

    def test_other_agent_value_does_not_leak(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            _seed_channel(Session, DEEP_THINKING, "true", agent_hash=OTHER_HASH)
            assert _executor(channel="web", agent_hash=AGENT_HASH)._resolve_deep_thinking() is False
        finally:
            engine.dispose()


# ────────────────────────────────────────────────────────────────────
# 3. chat_with_tools 真的把结果用于 reasoning_effort
# ────────────────────────────────────────────────────────────────────

async def _fake_stream(**kwargs):
    yield {"type": "token", "content": "hi"}
    yield {"type": "done", "content": "hi", "tool_calls": None}


def _drive_chat_with_tools(monkeypatch, executor):
    """把一次 chat_with_tools 跑到首次模型调用，返回传给 LLM 的 kwargs。"""
    captured = {}

    async def _capture_stream(**kwargs):
        captured.update(kwargs)
        async for event in _fake_stream(**kwargs):
            yield event

    executor._agent_profile = SimpleNamespace(
        status="ready", sr_enabled=False, name="A", description="",
    )
    executor._refresh_agent_profile = lambda: None
    executor._skip_smart_router = True
    monkeypatch.setattr(executor, "_get_tool_definitions", lambda: [])
    monkeypatch.setattr(
        agent_executor_module.llm_service, "estimate_tokens", lambda messages: 10
    )
    monkeypatch.setattr(
        agent_executor_module.llm_service, "chat_with_tools_stream", _capture_stream
    )
    monkeypatch.setattr(
        "services.vector_search_service.VectorSearchService", _FakeVectorSearch
    )
    monkeypatch.setattr(settings, "AGENT_LLM_REASONING_EFFORT", "off")

    import asyncio

    async def _run():
        steps = []
        async for step in executor.chat_with_tools(
            [{"role": "user", "content": "hello"}]
        ):
            steps.append(step)
        return steps

    steps = asyncio.run(_run())
    assert steps, "chat_with_tools 没有产出任何 step"
    assert "reasoning_effort" in captured, "没有走到模型调用"
    return captured


class _FakeVectorSearch:
    def __init__(self, **_kwargs):
        pass

    async def search_public_with_quality(self, *_args, **_kwargs):
        return []


class TestChatWithToolsConsumesConfig:
    def test_web_deep_thinking_true_raises_reasoning_effort(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            _seed_channel(Session, DEEP_THINKING, "true")
            captured = _drive_chat_with_tools(monkeypatch, _executor(channel="web"))
        finally:
            engine.dispose()

        assert captured["reasoning_effort"] == "high"

    def test_web_deep_thinking_false_keeps_default_effort(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            _seed_channel(Session, DEEP_THINKING, "false")
            captured = _drive_chat_with_tools(monkeypatch, _executor(channel="web"))
        finally:
            engine.dispose()

        assert captured["reasoning_effort"] == "off"


# ────────────────────────────────────────────────────────────────────
# 4. streaming / show_tool_calls 在运行时没有消费方：设置页必须明示「仅记录」
# ────────────────────────────────────────────────────────────────────

class TestRecordOnlySwitchesAreLabelled:
    """不许静默：仓库内 ``streaming`` 仍只有设置页与 FUSE 定义，
    没有运行时消费方。接不上消费方时，设置页必须标注「仅记录」，避免用户以为
    「保存成功 = 已生效」。深度思考与 Web 的 ``show_tool_calls`` 已有消费方
    （见上文 / ``web_channel_service`` + ``agent_chat.html``），不得标「仅记录」；
    微信的 ``show_tool_calls`` 仍无消费方，保持「仅记录」。
    """

    @staticmethod
    def _template_text() -> str:
        import os

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "templates", "agent_settings_main.html")
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_streaming_and_wechat_show_tool_calls_are_marked_record_only(self):
        text = self._template_text()
        assert "流式输出（仅记录）" in text
        assert text.count("显示工具调用（仅记录）") == 1  # 仅微信
        # Web 已有消费方：不再标注「仅记录」
        assert text.count("显示工具调用") >= 2  # Web 无标注 + 微信带标注
        web_label_idx = text.index(">显示工具调用</label>")
        web_block = text[web_label_idx:web_label_idx + 300]
        assert 'id="web_show_tool_calls"' in web_block
        assert "仅记录" not in web_block

    def test_deep_thinking_is_not_marked_record_only(self):
        text = self._template_text()
        assert "深度思考（仅记录）" not in text
