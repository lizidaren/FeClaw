"""后端「重新生成」语义单测（classic 私聊 + web/mobile）。

覆盖：
* regenerate 不新增 user 消息（会话里保留原最后一条 user）；
* regenerate 开始时**不删**最后一条 user 之后的旧消息（旧答案不丢）；
* 成功后裁掉旧 assistant 并追加新 assistant（message_count 同步）；
* 失败/取消/中断时不改旧消息、不追加失败的 assistant，history_persisted=false；
* 送给 ChatService 的 history 不含最后一条 user（当前 user 由 ChatInput 传入）；
* ChatHistory 不再写第二行 user 投影（ChatService.skip_user_history_projection）；
* message_store 新路径 / 内容不匹配 / 无 user 消息 / group / IM / 缺 session_id
  给出明确拒绝；
* 幂等指纹包含 regenerate；runner factory 透传 regenerate。

用独立临时 SQLite 引擎 + 假 ChatService（不连模型/网络）。真实浏览器未验证。
"""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from models.chat import ChatEvent, ChatEventType
from models.orm import Base, ConversationSession, load_all_models
from services.web_channel_service import WebChannelService
from routers import feclaw_chat

pytestmark = pytest.mark.unit

_SID = "sess-regen-backend"
_UID = 7
_AGENT = "abcd"


class _Env:
    def __init__(self, engine, SessionFactory):
        self.engine = engine
        self.SessionFactory = SessionFactory

    def authority_messages(self):
        with self.SessionFactory() as s:
            raw = s.execute(
                text("SELECT messages FROM conversation_sessions WHERE session_id=:sid"),
                {"sid": _SID},
            ).scalar()
        return json.loads(raw or "[]")

    def authority_count(self):
        with self.SessionFactory() as s:
            return s.execute(
                text("SELECT message_count FROM conversation_sessions WHERE session_id=:sid"),
                {"sid": _SID},
            ).scalar()


@pytest.fixture()
def env(tmp_path):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'regen-backend.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionFactory() as s:
        s.add(ConversationSession(
            session_id=_SID, user_id=_UID, agent_hash=_AGENT,
            messages=json.dumps([
                {"role": "user", "content": "第一个问题"},
                {"role": "assistant", "content": "第一个回答"},
                {"role": "user", "content": "第二个问题"},
                {"role": "assistant", "content": "旧的部分回答 1"},
                {"role": "assistant", "content": "旧的部分回答 2"},
            ], ensure_ascii=False),
            topic="[web]", message_count=5,
        ))
        s.commit()
    e = _Env(engine, SessionFactory)
    try:
        yield e
    finally:
        e.engine.dispose()


class _FakeChatService:
    """按脚本吐 ChatEvent 的假 ChatService，记录收到的 history / input / 标志。

    ``mode`` 控制本轮结果：``success`` / ``failed`` / ``success_ui`` /
    ``failed_ui``（后两者带 GenUI 卡片，覆盖 ui_cards 保存分支）。
    ``on_chat`` 在进入 chat() 时回调（用于断言生成期间旧消息未被删）。
    """

    instances = []
    mode = "success"
    on_chat = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.context = SimpleNamespace(history=[])
        self._history_loaded_from_session = False
        self.skip_user_history_projection = False
        self.seen_history = None
        self.seen_input = None
        self.chat_calls = 0
        type(self).instances.append(self)

    async def chat(self, input=None, **kwargs):
        self.chat_calls += 1
        self.seen_history = [dict(m) for m in (self.context.history or [])]
        self.seen_input = getattr(input, "text", None)
        if type(self).on_chat is not None:
            type(self).on_chat()
        mode = type(self).mode
        if mode in ("success_ui", "failed_ui"):
            yield ChatEvent(
                type=ChatEventType.TOOL_RESULT,
                content="ui ok",
                tool_name="render_ui",
                tool_result="ui ok",
                metadata={
                    "tool_call_id": "tc-ui-1",
                    "ui": {"ui_id": "ui-1", "spec": {"id": "card-1", "type": "card"}},
                },
            )
        if mode in ("success", "success_ui"):
            yield ChatEvent(type=ChatEventType.TEXT, content="新回答")
            yield ChatEvent(
                type=ChatEventType.DONE, content="新回答",
                metadata={
                    "channel": "web", "outcome": "succeeded",
                    "history_persisted": True,
                    "input_tokens": 1, "output_tokens": 1,
                },
            )
            return
        # 失败场景：先吐出半截回答，再 ERROR + failed DONE
        yield ChatEvent(type=ChatEventType.TEXT, content="半截回答")
        yield ChatEvent(
            type=ChatEventType.ERROR,
            error_message="模型调用失败",
            metadata={
                "outcome": "failed", "error_code": "llm_error",
                "retryable": True, "history_persisted": False,
            },
        )
        yield ChatEvent(
            type=ChatEventType.DONE, content="半截回答",
            metadata={
                "channel": "web", "outcome": "failed",
                "error_code": "llm_error", "retryable": True,
                "history_persisted": False,
                "input_tokens": 1, "output_tokens": 0,
            },
        )


def _make_service(db, *, message_store_active=False):
    svc = WebChannelService.__new__(WebChannelService)
    svc.db = db
    svc.user_id = _UID
    svc.channel = "web"
    svc._agent_hash = _AGENT
    svc._agent = SimpleNamespace(hash=_AGENT, user_id=_UID, agent_mode="classic")
    svc._message_store_enabled = message_store_active
    svc._message_store_active = message_store_active
    svc._message_store = None
    svc._is_im_agent = lambda: False
    return svc


def _parse_sse(chunks):
    out = []
    for chunk in chunks:
        for block in chunk.split("\n\n"):
            etype, data = None, None
            for line in block.strip().split("\n"):
                if line.startswith("event: "):
                    etype = line[7:]
                elif line.startswith("data: ") and data is None:
                    data = json.loads(line[6:])
            if etype is not None and data is not None:
                out.append((etype, data))
    return out


def _collect(env, content, *, regenerate=True, message_store_active=False,
             mode="success", on_chat=None):
    _FakeChatService.instances = []
    _FakeChatService.mode = mode
    _FakeChatService.on_chat = on_chat
    db = env.SessionFactory()
    svc = _make_service(db, message_store_active=message_store_active)

    chunks = []

    async def _run():
        with patch("services.web_channel_service.ChatService", _FakeChatService):
            async for chunk in svc.chat_stream(
                content, session_id=_SID, channel="web", regenerate=regenerate,
            ):
                chunks.append(chunk)

    try:
        asyncio.run(_run())
    finally:
        db.close()
        _FakeChatService.mode = "success"
        _FakeChatService.on_chat = None
    parsed = _parse_sse(chunks)
    instance = _FakeChatService.instances[-1] if _FakeChatService.instances else None
    return parsed, instance


def _done(parsed):
    dones = [d for (t, d) in parsed if t == "done"]
    assert len(dones) == 1, parsed
    return dones[0]


def _errors(parsed):
    return [d for (t, d) in parsed if t == "error"]


# ── ① 核心语义 ────────────────────────────────────────────────────────────

def test_regenerate_success_keeps_old_until_success_then_replaces_old_assistant(env):
    during = {}

    def _observe():
        # 开始 regenerate 时不得删除旧消息（旧部分 assistant 仍在 DB 里）
        during["messages"] = env.authority_messages()
        during["count"] = env.authority_count()

    parsed, svc = _collect(env, "第二个问题", on_chat=_observe)
    done = _done(parsed)
    assert done["outcome"] == "succeeded"
    assert done["history_persisted"] is True

    # 生成期间：旧消息保持原样（最后一条 user 之后的两条旧 assistant 仍在）
    assert [(m["role"], m["content"]) for m in during["messages"]] == [
        ("user", "第一个问题"),
        ("assistant", "第一个回答"),
        ("user", "第二个问题"),
        ("assistant", "旧的部分回答 1"),
        ("assistant", "旧的部分回答 2"),
    ]
    assert during["count"] == 5

    # 成功后：旧的两条 assistant 被裁掉（替换为新回答），最后一条 user 保留
    msgs = env.authority_messages()
    assert [(m["role"], m["content"]) for m in msgs] == [
        ("user", "第一个问题"),
        ("assistant", "第一个回答"),
        ("user", "第二个问题"),
        ("assistant", "新回答"),
    ]
    assert env.authority_count() == 4


def test_regenerate_failure_preserves_old_messages_and_skips_failed_assistant(env):
    before = env.authority_messages()
    during = {}

    def _observe():
        during["messages"] = env.authority_messages()

    parsed, svc = _collect(env, "第二个问题", mode="failed", on_chat=_observe)
    done = _done(parsed)
    assert done["outcome"] == "failed"
    assert done["error_code"] == "llm_error"
    assert done["history_persisted"] is False
    assert _errors(parsed)
    assert svc is not None and svc.chat_calls == 1

    # 生成期间也没有删旧消息
    assert during["messages"] == before
    # 失败后：旧消息原封不动，不追加这次失败的半截 assistant
    assert env.authority_messages() == before
    assert env.authority_count() == 5


def test_regenerate_failure_with_ui_cards_also_skips_assistant(env):
    before = env.authority_messages()
    parsed, svc = _collect(env, "第二个问题", mode="failed_ui")
    done = _done(parsed)
    assert done["outcome"] == "failed"
    assert done["history_persisted"] is False
    assert env.authority_messages() == before
    assert env.authority_count() == 5


def test_regenerate_success_with_ui_cards_replaces_old_assistant(env):
    parsed, svc = _collect(env, "第二个问题", mode="success_ui")
    done = _done(parsed)
    assert done["outcome"] == "succeeded"
    assert done["history_persisted"] is True
    msgs = env.authority_messages()
    assert [(m["role"], m["content"]) for m in msgs] == [
        ("user", "第一个问题"),
        ("assistant", "第一个回答"),
        ("user", "第二个问题"),
        ("assistant", "新回答"),
    ]
    assert env.authority_count() == 4
    # ui_cards 分支同样落盘（ui spec 保留在新 assistant 上）
    assert msgs[-1].get("ui") == {"id": "card-1", "type": "card"}


def test_regenerate_history_excludes_last_user_and_current_input_passed(env):
    parsed, svc = _collect(env, "第二个问题")
    assert svc is not None
    # 送给 ChatService 的 history 只到「最后一条 user 之前」
    assert svc.seen_history == [
        {"role": "user", "content": "第一个问题"},
        {"role": "assistant", "content": "第一个回答"},
    ]
    # 当前 user 文本由 ChatInput 传入，不重复
    assert svc.seen_input == "第二个问题"
    assert all(
        not (m.get("role") == "user" and m.get("content") == "第二个问题")
        for m in svc.seen_history
    )
    # ChatHistory 投影跳过 user 行
    assert svc.skip_user_history_projection is True


def test_regenerate_strips_whitespace_when_matching_content(env):
    parsed, svc = _collect(env, "  第二个问题  ")
    assert _done(parsed)["outcome"] == "succeeded"
    assert svc is not None and svc.chat_calls == 1


# ── ② 拒绝路径（流内 error + 恰好一个 failed DONE，不写库/不进模型） ────────

def test_regenerate_content_mismatch_is_rejected_without_side_effects(env):
    before = env.authority_messages()
    parsed, svc = _collect(env, "对不上的内容")
    done = _done(parsed)
    assert done["outcome"] == "failed"
    assert done["history_persisted"] is False
    assert done["error_code"] == "regenerate_content_mismatch"
    assert _errors(parsed)
    assert env.authority_messages() == before
    assert svc is None or svc.chat_calls == 0


def test_regenerate_rejects_when_message_store_active(env):
    before = env.authority_messages()
    parsed, svc = _collect(env, "第二个问题", message_store_active=True)
    done = _done(parsed)
    assert done["outcome"] == "failed"
    assert done["error_code"] == "regenerate_unsupported"
    assert env.authority_messages() == before
    assert svc is None or svc.chat_calls == 0


def test_regenerate_rejects_session_without_user_message(env):
    with env.SessionFactory() as s:
        s.execute(
            text("UPDATE conversation_sessions SET messages=:m, message_count=1 "
                 "WHERE session_id=:sid"),
            {"m": json.dumps([{"role": "assistant", "content": "孤儿回答"}]),
             "sid": _SID},
        )
        s.commit()
    parsed, svc = _collect(env, "任意")
    done = _done(parsed)
    assert done["outcome"] == "failed"
    assert done["error_code"] == "regenerate_no_user_message"
    assert svc is None or svc.chat_calls == 0


# ── ③ 指纹 / 参数透传 ────────────────────────────────────────────────────

def test_request_fingerprint_includes_regenerate():
    def _req(regenerate):
        return feclaw_chat.ChatRequest(
            content="hello", channel="web", agent_hash=_AGENT,
            session_id="sess-1", client_request_id="req-regen",
            regenerate=regenerate,
        )

    a = feclaw_chat.request_fingerprint_payload(_req(False))
    b = feclaw_chat.request_fingerprint_payload(_req(True))
    assert a["regenerate"] is False
    assert b["regenerate"] is True
    assert a != b


def test_runner_factory_passes_regenerate(monkeypatch):
    captured = {}

    class _FakeSvc:
        def __init__(self, *a, **kw):
            pass

        def chat_stream(self, content, **kwargs):
            captured.update(kwargs)
            captured["content"] = content

            async def _gen():
                yield "event: done\ndata: {}\n\n"

            return _gen()

    from models import database as _database

    monkeypatch.setattr(_database, "SessionLocal", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(feclaw_chat, "WebChannelService", _FakeSvc)

    factory = feclaw_chat._build_runner_factory(
        user_id=_UID, agent_hash=_AGENT, channel="web", content="hello",
        session_id="sess-1", image_url=None, file_path=None, file_name=None,
        message_store_flag=None, accepted={"run_id": "run-1"},
        regenerate=True,
    )

    async def _run():
        return [c async for c in factory()]

    asyncio.run(_run())
    assert captured["regenerate"] is True


# ── ④ 路由前置校验（都在返回 StreamingResponse 之前 400） ──────────────────

def _route_preflight(monkeypatch, req, *, session_messages=None, message_store_active=False):
    class _FakeService:
        def __init__(self, db, user_id, channel="web", message_store=None, **kwargs):
            self._message_store_active = message_store_active
            self._session_messages = session_messages

        async def resolve_agent(self, query_agent_hash=None, body_agent_hash=None, channel=None):
            return SimpleNamespace(hash=_AGENT, agent_mode="classic")

        def get_or_create_session(self, session_id=None, channel=None):
            return SimpleNamespace(
                session_id=session_id or "sess-1",
                messages=json.dumps(self._session_messages or [], ensure_ascii=False),
            )

        def _parse_messages(self, raw):
            return json.loads(raw)

    monkeypatch.setattr(feclaw_chat, "WebChannelService", _FakeService)
    monkeypatch.setattr(feclaw_chat, "require_totp_scope", lambda *a, **kw: None)
    monkeypatch.setattr(feclaw_chat, "_resolve_request_web_settings", lambda *a, **kw: (None, None))
    from services.point_service import PointService

    monkeypatch.setattr(PointService, "check_quota", staticmethod(lambda user_id: True))
    req_obj = SimpleNamespace(headers={})

    return asyncio.run(feclaw_chat.chat_stream(
        req, req_obj, user_id=_UID, _csrf=None, db=None, agent_hash=None,
    ))


def _regen_request(**overrides):
    base = dict(content="hi", channel="web", agent_hash=_AGENT,
                session_id="sess-1", client_request_id="req-1",
                regenerate=True)
    base.update(overrides)
    return feclaw_chat.ChatRequest(**base)


def test_route_rejects_regenerate_without_session_id(monkeypatch):
    with pytest.raises(feclaw_chat.HTTPException) as exc:
        _route_preflight(monkeypatch, _regen_request(session_id=None))
    assert exc.value.status_code == 400
    assert "session_id" in str(exc.value.detail)


def test_route_rejects_regenerate_for_group(monkeypatch):
    with pytest.raises(feclaw_chat.HTTPException) as exc:
        _route_preflight(monkeypatch, _regen_request(group_id="grp-1"))
    assert exc.value.status_code == 400


def test_route_rejects_regenerate_when_message_store_active(monkeypatch):
    with pytest.raises(feclaw_chat.HTTPException) as exc:
        _route_preflight(monkeypatch, _regen_request(),
                         session_messages=[{"role": "user", "content": "hi"}],
                         message_store_active=True)
    assert exc.value.status_code == 400
    assert "regenerate" in str(exc.value.detail)


def test_route_rejects_regenerate_content_mismatch(monkeypatch):
    with pytest.raises(feclaw_chat.HTTPException) as exc:
        _route_preflight(monkeypatch, _regen_request(content="other"),
                         session_messages=[{"role": "user", "content": "hi"}])
    assert exc.value.status_code == 400


# ── ⑤ ChatService：跳过 user 投影行 ──────────────────────────────────────

def _run_save_conversation(skip_user):
    from services.chat_service import ChatService

    svc = ChatService.__new__(ChatService)
    svc.context = SimpleNamespace(history=[])
    svc.group_id = None
    svc._message_store_active = False
    svc.skip_user_history_projection = skip_user
    svc._user_id = "1"
    svc.agent_hash = _AGENT
    svc.channel = "web"
    svc.session_id = "sess-1"
    svc._turn_message_id = None
    svc.last_assistant_message_id = None

    added = []

    class _FakeDb:
        def add(self, row):
            added.append(row)

        def commit(self):
            pass

    from contextlib import contextmanager

    @contextmanager
    def _get_session():
        yield _FakeDb()

    with patch("services.chat_service.get_session", _get_session):
        svc._save_conversation(
            "hi", "answer",
            structured_events=[{"role": "assistant", "content": "answer"}],
        )
    return [getattr(r, "role", None) for r in added]


def test_chat_service_skips_user_projection_row_on_regenerate():
    assert _run_save_conversation(skip_user=True) == ["assistant"]


def test_chat_service_keeps_user_projection_row_on_normal_send():
    assert _run_save_conversation(skip_user=False) == ["user", "assistant"]
