"""WebChat DSH 式有序时间线（blocks）持久化契约测试。

覆盖：
1. ``_save_conversation_message_store`` 写入的 authority assistant 消息带 ``blocks``
   且按时间顺序（text → tool_call → tool_result → thinking → text）；
2. ``ChatHistory`` 投影里没有 role=reasoning / thinking 行；
3. reasoning 只进时间线，不塞进 structured_events（避免污染 LLM 历史投影）；
4. tool_result 在 blocks 中截断到 ≤2000 字符；
5. 老消息（无 blocks）写入 MessageStore 时序列化形状不变（不新增 blocks 键）；
6. 重连快照 ``_load_message_snapshot`` 原样带出 blocks。
"""

import asyncio
import contextlib
import json
import os
import sys
from types import SimpleNamespace

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from models.chat import ChatEvent, ChatEventType  # noqa: E402
from models.orm import Base, ChatHistory, ConversationSession, load_all_models  # noqa: E402
from services import message_store as ms  # noqa: E402
from services import schema_version as sv  # noqa: E402
from services.chat_service import (  # noqa: E402
    ChatService,
    TIMELINE_TOOL_RESULT_MAX_CHARS,
    _observe_timeline_event,
)
from services.tools.base import Step  # noqa: E402
from services.web_channel_service import WebChannelService  # noqa: E402

_SID = "sess-timeline-1"
_UID = 7
_AGENT = "abcd"


class _Env:
    def __init__(self, engine, SessionFactory):
        self.engine = engine
        self.SessionFactory = SessionFactory


def _make_env(db_file):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
    sv.apply_r4_expand(engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionFactory() as s:
        s.add(ConversationSession(
            session_id=_SID, user_id=_UID, agent_hash=_AGENT,
            messages="[]", topic="[web]", message_count=0,
        ))
        s.commit()
    return _Env(engine, SessionFactory)


@pytest.fixture()
def env(tmp_path):
    e = _make_env(tmp_path / "timeline.sqlite")
    try:
        yield e
    finally:
        e.engine.dispose()


def _make_chat_service(*, flag=True, session=None, factory=None):
    svc = ChatService.__new__(ChatService)
    svc.agent_hash = _AGENT
    svc.channel = "web"
    svc.session_id = _SID
    svc.group_id = None
    svc._user_id = str(_UID)
    svc.context = SimpleNamespace(history=[])
    if flag:
        svc._message_store_enabled = True
        svc._message_store_active = True
        svc._message_store = ms.MessageStore()
        svc._message_store_session = session
        svc._message_store_session_factory = factory
    return svc


def _authority_messages(env):
    with env.SessionFactory() as s:
        raw = s.execute(
            text("SELECT messages FROM conversation_sessions WHERE session_id=:sid"),
            {"sid": _SID},
        ).scalar()
    return json.loads(raw or "[]")


def _projection_rows(env):
    with env.SessionFactory() as s:
        return (
            s.query(ChatHistory)
            .filter(ChatHistory.session_id == _SID)
            .order_by(ChatHistory.id.asc())
            .all()
        )


@contextlib.contextmanager
def _patched_get_session(SessionFactory):
    @contextlib.contextmanager
    def _gs():
        s = SessionFactory()
        try:
            yield s
        finally:
            s.close()

    import services.chat_service as _cs
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_cs, "get_session", _gs)
        yield


# ── 1. authority message 带 blocks 且顺序正确 ──────────────────────────────

def test_save_conversation_message_store_writes_ordered_blocks(env):
    events = [
        {"role": "assistant", "content": "先看下文件"},
        {"role": "assistant", "content": "", "tool_name": "file_read",
         "tool_call_id": "call_1", "tool_args": {"path": "/a.txt"}},
        {"role": "tool", "content": "文件内容", "tool_call_id": "call_1",
         "tool_name": "file_read"},
        {"role": "assistant", "content": "最终回答"},
    ]
    timeline = [
        {"type": "text", "text": "先看下文件"},
        {"type": "tool_call", "id": "call_1", "name": "file_read",
         "args": {"path": "/a.txt"}},
        {"type": "tool_result", "id": "call_1", "name": "file_read",
         "content": "文件内容"},
        {"type": "thinking", "text": "推理过程"},
        {"type": "text", "text": "最终回答"},
    ]
    with env.SessionFactory() as db:
        chat = _make_chat_service(session=db)
        outcome = chat._save_conversation(
            "看看 a.txt", "最终回答",
            structured_events=events, blocks=timeline,
        )
        db.commit()

    assert outcome.history_persisted is True
    msgs = _authority_messages(env)
    assert len(msgs) == 1
    blocks = msgs[0]["blocks"]
    assert [b["type"] for b in blocks] == [
        "text", "tool_call", "tool_result", "thinking", "text",
    ]
    assert msg_type_fields(blocks) == [
        ("text", "先看下文件"),
        ("tool_call", "call_1", "file_read", {"path": "/a.txt"}),
        ("tool_result", "call_1", "file_read", "文件内容"),
        ("thinking", "推理过程"),
        ("text", "最终回答"),
    ]

    # ChatHistory 投影：没有 reasoning / thinking 行
    rows = _projection_rows(env)
    assert rows, "应写入投影行"
    assert all(r.role not in ("reasoning", "thinking") for r in rows)
    assert [r.role for r in rows] == ["assistant", "assistant", "tool", "assistant"]


def msg_type_fields(blocks):
    out = []
    for b in blocks:
        if b["type"] == "text":
            out.append((b["type"], b["text"]))
        elif b["type"] == "thinking":
            out.append((b["type"], b["text"]))
        elif b["type"] == "tool_call":
            out.append((b["type"], b["id"], b["name"], b["args"]))
        elif b["type"] == "tool_result":
            out.append((b["type"], b["id"], b["name"], b["content"]))
    return out


# ── 2. reasoning 只进时间线，不进 structured_events / ChatHistory ──────────

@pytest.mark.asyncio
async def test_reasoning_goes_to_timeline_not_structured_events():
    svc = ChatService.__new__(ChatService)
    svc.agent_hash = _AGENT
    svc.channel = "web"
    svc.tools = SimpleNamespace(ui_cards=[])
    svc._session_memory_tool_calls_since = 0
    svc._turn_ui_cards = []
    svc._ui_cards_seen = 0

    async def fake_chat(messages=None):
        yield Step(step_type="token", content="先说一句")
        yield Step(step_type="tool_call", content="", tool_name="file_read",
                   tool_args={"path": "/a.txt"}, tool_call_id="call_1")
        yield Step(step_type="tool_result", content="", tool_name="file_read",
                   tool_result="文件内容", tool_call_id="call_1")
        yield Step(step_type="reasoning", content="深层推理")
        yield Step(step_type="token", content="最终回答")

    svc.executor = SimpleNamespace(chat_with_tools=fake_chat)
    structured_events = []
    timeline = []
    async for evt in svc._stream_ai_response(
            [{"role": "user", "content": "x"}], structured_events):
        _observe_timeline_event(timeline, evt)

    # structured_events 绝不能出现 reasoning/thinking
    assert structured_events
    assert all(ev.get("role") not in ("reasoning", "thinking")
               for ev in structured_events)
    assert [b["type"] for b in timeline] == [
        "text", "tool_call", "tool_result", "thinking", "text",
    ]
    assert timeline[0]["text"] == "先说一句"
    assert timeline[1]["id"] == "call_1"
    assert timeline[3]["text"] == "深层推理"
    assert timeline[4]["text"] == "最终回答"


# ── 3. tool_result 截断 ≤ 2000 字符（含连续 delta 合并） ───────────────────

def test_timeline_tool_result_truncated_and_deltas_merged():
    timeline = []
    long_result = "x" * (TIMELINE_TOOL_RESULT_MAX_CHARS + 500)
    events = [
        ChatEvent(type=ChatEventType.TEXT, content="你"),
        ChatEvent(type=ChatEventType.TEXT, content="好"),
        ChatEvent(type=ChatEventType.REASONING, content="想"),
        ChatEvent(type=ChatEventType.REASONING, content="想"),
        ChatEvent(type=ChatEventType.TOOL_CALL, tool_name="read",
                  tool_args={"path": "a"}, content="",
                  metadata={"tool_call_id": "c1"}),
        ChatEvent(type=ChatEventType.TOOL_RESULT, tool_name="read",
                  tool_result=long_result, content="",
                  metadata={"tool_call_id": "c1"}),
    ]
    for ev in events:
        _observe_timeline_event(timeline, ev)

    assert timeline[0] == {"type": "text", "text": "你好"}
    assert timeline[1] == {"type": "thinking", "text": "想想"}
    assert timeline[2]["type"] == "tool_call"
    assert timeline[2]["id"] == "c1"
    assert timeline[2]["args"] == {"path": "a"}
    assert timeline[3]["type"] == "tool_result"
    assert timeline[3]["id"] == "c1"
    assert len(timeline[3]["content"]) == TIMELINE_TOOL_RESULT_MAX_CHARS
    assert len(timeline[3]["content"]) <= 2000


# ── 4. 老消息（无 blocks）序列化形状不变 ──────────────────────────────────

def test_old_message_without_blocks_keeps_serialized_shape(env):
    with env.SessionFactory() as db:
        store = ms.MessageStore()
        result = store.append_messages(
            db, session_id=_SID, expected_revision=0,
            records=[ms.MessageRecord(role="assistant", content="旧回答")],
        )
        assert result.history_persisted is True

    msgs = _authority_messages(env)
    assert len(msgs) == 1
    assert msgs[0]["role"] == "assistant"
    assert msgs[0]["content"] == "旧回答"
    assert "blocks" not in msgs[0]
    assert "tool_calls" not in msgs[0]


def test_legacy_web_add_message_accepts_blocks_and_omits_when_absent(env):
    with env.SessionFactory() as db:
        session = db.query(ConversationSession).filter(
            ConversationSession.session_id == _SID).one()
        svc = WebChannelService.__new__(WebChannelService)
        svc.db = db
        svc.user_id = _UID
        svc.channel = "web"
        svc._agent_hash = _AGENT
        svc._agent = SimpleNamespace(hash=_AGENT, user_id=_UID, agent_mode="classic")
        svc.add_message(session, "assistant", "旧回答")

    msgs = _authority_messages(env)
    assert len(msgs) == 1
    assert "blocks" not in msgs[0]

    with env.SessionFactory() as db:
        session = db.query(ConversationSession).filter(
            ConversationSession.session_id == _SID).one()
        svc = WebChannelService.__new__(WebChannelService)
        svc.db = db
        svc.user_id = _UID
        svc.channel = "web"
        svc._agent_hash = _AGENT
        svc._agent = SimpleNamespace(hash=_AGENT, user_id=_UID, agent_mode="classic")
        blocks = [{"type": "text", "text": "新回答"}]
        svc.add_message(session, "assistant", "新回答", blocks=blocks)

    msgs = _authority_messages(env)
    assert len(msgs) == 2
    assert msgs[1]["blocks"] == blocks


# ── 5. 重连快照原样带出 blocks ────────────────────────────────────────────

def test_load_message_snapshot_carries_blocks(env):
    from routers.feclaw_chat import _load_message_snapshot

    blocks = [
        {"type": "thinking", "text": "想"},
        {"type": "tool_call", "id": "c1", "name": "read", "args": {}},
        {"type": "tool_result", "id": "c1", "name": "read", "content": "ok"},
        {"type": "text", "text": "回答"},
    ]
    with env.SessionFactory() as db:
        chat = _make_chat_service(session=db)
        outcome = chat._save_conversation(
            "hi", "回答",
            structured_events=[{"role": "assistant", "content": "回答"}],
            blocks=blocks,
        )
        db.commit()
        assert outcome.history_persisted is True
        snap = _load_message_snapshot(db, user_id=_UID, session_id=_SID)

    assert snap["available"] is True
    assert len(snap["messages"]) == 1
    assert snap["messages"][0]["blocks"] == blocks
