r"""R5b commit1 契约测试：MessageStore 接进 classic Web 两写者（先红后绿）。

覆盖委派要求的 6 条契约：
  ① 同一 DB session 内写权威（``ConversationSession``）+ 必要投影（``ChatHistory``）各一次；
  ② 不同 message_id 并发追加不丢（真线程、各自 session、revision CAS）；
  ③ ``expected_revision`` 冲突返回明确信号（``RevisionConflict`` / 409 领域信号），不静默覆盖；
  ④ 投影写失败 → ``history_persisted=False``，且权威消息也整笔回滚（不显示"已保存"）；
  ⑤ flag 关闭时旧行为逐字不变（不写投影、不写 message_id、不走 CAS）；
  ⑥ flag 开启时同一请求只走一条路（web 与 ChatService 不双写同一条消息）。

另含：终止 DONE 的 ``history_persisted`` 合成（覆盖 MessageStore 结果）、按请求/渠道 flag
解析、群模式即使 flag 开启也保持旧双写路径（R5 范围明确排除群聊）。

约束（与委派一致）：
* 夹具自带临时 SQLite，``load_all_models(strict=True)`` + ``create_all`` + ``apply_r4_expand``；
  **不给 ``ConversationSession.revision`` 加 ORM 映射**（R4 冻结断言要求全新库 create_all
  不自带 revision），CAS 走物理列名 —— 本文件断言「无映射也能 CAS」。
* 不 mock 被测对象：MessageStore / ``add_message`` / ``_save_conversation`` 全为真实实现；
  只用 ``__new__`` 跳过 WebChannelService / ChatService 的重型构造（与既有测试同法）。
* MySQL 行锁 / 真并发唯一约束属 ``-m mysql`` 层，本文件只给 SQLite 条件 UPDATE + 真线程证据，
  **不宣称 MySQL 已验**。
"""

import contextlib
import json
import os
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, inspect, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from models.orm import Base, ChatHistory, ConversationSession, load_all_models  # noqa: E402
from services import message_store as ms  # noqa: E402
from services import schema_version as sv  # noqa: E402
from services.chat_service import ChatService  # noqa: E402
from services.web_channel_service import WebChannelService  # noqa: E402

_SID = "sess-r5b-1"
_UID = 7
_AGENT = "abcd"


# ── 夹具 ────────────────────────────────────────────────────────────────

class _Env:
    def __init__(self, engine, SessionFactory):
        self.engine = engine
        self.SessionFactory = SessionFactory


def _make_env(db_file, *, drop=()):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
    # revision 物理可空列只由显式 expand 补（ORM 刻意不映射，R4 冻结断言要求）。
    sv.apply_r4_expand(engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionFactory() as s:
        s.add(ConversationSession(
            session_id=_SID, user_id=_UID, agent_hash=_AGENT,
            messages="[]", topic="[web]", message_count=0,
        ))
        s.commit()
    if drop:
        with engine.begin() as conn:
            for table in drop:
                conn.execute(text(f"DROP TABLE {table}"))
    return _Env(engine, SessionFactory)


@pytest.fixture()
def env(tmp_path):
    e = _make_env(tmp_path / "r5b.sqlite")
    try:
        yield e
    finally:
        e.engine.dispose()


def _make_web_service(db, *, flag=True):
    """真实 ``WebChannelService``（``__new__`` 跳过 ownership 查询）。"""
    svc = WebChannelService.__new__(WebChannelService)
    svc.db = db
    svc.user_id = _UID
    svc.channel = "web"
    svc._agent_hash = _AGENT
    # 已解析的 Agent 缓存：``agent_hash`` 属性据此返回，不再回查 ownership。
    svc._agent = SimpleNamespace(hash=_AGENT, user_id=_UID, agent_mode="classic")
    if flag:
        svc._message_store_enabled = True
        svc._message_store_active = True
        svc._message_store = ms.MessageStore()
    return svc


def _make_chat_service(*, flag=True, session=None, factory=None):
    """真实 ``ChatService``（``__new__`` 跳过工具/执行器构造）。"""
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


@contextlib.contextmanager
def _patched_get_session(SessionFactory):
    """旧路径兼容：把 ``services.chat_service.get_session`` 指向临时库（旧行为不变）。"""
    @contextlib.contextmanager
    def _gs():
        s = SessionFactory()
        try:
            yield s
        finally:
            s.close()

    with patch("services.chat_service.get_session", _gs):
        yield


def _authority_messages(env):
    with env.SessionFactory() as s:
        raw = s.execute(
            text("SELECT messages FROM conversation_sessions WHERE session_id=:sid"),
            {"sid": _SID},
        ).scalar()
    return json.loads(raw or "[]")


def _revision(env):
    with env.SessionFactory() as s:
        return int(s.execute(
            text("SELECT COALESCE(revision,0) FROM conversation_sessions WHERE session_id=:sid"),
            {"sid": _SID},
        ).scalar())


def _projection_rows(env):
    with env.SessionFactory() as s:
        return (
            s.query(ChatHistory)
            .filter(ChatHistory.session_id == _SID)
            .order_by(ChatHistory.id.asc())
            .all()
        )


# ── ① 同一 session 写权威 + 投影各一次 ────────────────────────────────────

def test_flag_on_user_message_writes_authority_and_projection_once(env):
    with env.SessionFactory() as db:
        session = db.query(ConversationSession).filter(
            ConversationSession.session_id == _SID).one()
        svc = _make_web_service(db)
        result = svc.add_message(session, "user", "hello", images=[{"url": "vfs://a.png"}])

    assert result is not None and result.history_persisted is True, result
    assert result.attempts == 1

    msgs = _authority_messages(env)
    assert len(msgs) == 1
    assert msgs[0]["role"] == "user" and msgs[0]["content"] == "hello"
    assert msgs[0]["images"] == [{"url": "vfs://a.png"}]
    assert msgs[0]["message_id"] == result.message_ids[0]

    rows = _projection_rows(env)
    assert len(rows) == 1
    row = rows[0]
    assert (row.role, row.content) == ("user", "hello")
    assert row.session_id == _SID and row.channel == "web"
    assert row.user_id == _UID and row.agent_hash == _AGENT
    assert row.meta["message_id"] == result.message_ids[0]
    assert _revision(env) == 1


def test_cas_works_without_orm_revision_mapping(env):
    """A.9：revision 不做 ORM 映射（R4 冻结断言），CAS 仍必须可用。"""
    assert not hasattr(ConversationSession, "revision")
    with env.SessionFactory() as s:
        store = ms.MessageStore()
        r = store.append_messages(
            s, session_id=_SID, expected_revision=0,
            records=[ms.MessageRecord(role="user", content="x")],
        )
        assert r.history_persisted is True
    assert _revision(env) == 1


# ── ⑥ assistant 轮：不重复写 user 行、权威仍是聚合一条 ──────────────────────

def test_flag_on_assistant_turn_does_not_duplicate_user_projection(env):
    events = [
        {"role": "assistant", "content": "hi there"},
        {"role": "assistant", "content": "", "tool_name": "search",
         "tool_call_id": "tc-1", "tool_args": {"q": "x"}},
        {"role": "tool", "content": "result-1", "tool_call_id": "tc-1",
         "tool_name": "search"},
    ]
    with env.SessionFactory() as db:
        chat = _make_chat_service(session=db)
        outcome = chat._save_conversation("hello", "hi there", structured_events=events)
        db.commit()

    assert outcome.history_persisted is True

    rows = _projection_rows(env)
    assert len(rows) == 3, [(r.role, r.content) for r in rows]   # 无重复 user 行
    assert [r.role for r in rows] == ["assistant", "assistant", "tool"]
    assert rows[1].tool_call_id == "tc-1" and rows[1].tool_name == "search"
    assert rows[2].tool_call_id == "tc-1" and rows[2].content == "result-1"

    msgs = _authority_messages(env)
    assert len(msgs) == 1, msgs                    # 权威仍是「聚合一条 assistant」
    assert msgs[0]["role"] == "assistant"
    assert msgs[0]["content"] == "hi there"
    calls = msgs[0]["tool_calls"]
    assert [c["id"] for c in calls] == ["tc-1"]
    assert calls[0]["name"] == "search"
    assert calls[0]["result"] == "result-1"
    assert calls[0]["status"] == "done"


def test_full_turn_user_plus_assistant_writes_each_message_once(env):
    with env.SessionFactory() as db:
        session = db.query(ConversationSession).filter(
            ConversationSession.session_id == _SID).one()
        _make_web_service(db).add_message(session, "user", "hello")
        chat = _make_chat_service(session=db)
        outcome = chat._save_conversation("hello", "hi")
        db.commit()

    assert outcome.history_persisted is True
    msgs = _authority_messages(env)
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    rows = _projection_rows(env)
    assert [r.role for r in rows] == ["user", "assistant"]      # 各一次，无双写
    assert sum(1 for r in rows if r.role == "user") == 1
    assert _revision(env) == 2


# ── ⑤ flag 关闭：旧行为逐字不变 ──────────────────────────────────────────

def test_flag_off_user_message_keeps_legacy_behavior(env):
    with env.SessionFactory() as db:
        session = db.query(ConversationSession).filter(
            ConversationSession.session_id == _SID).one()
        svc = _make_web_service(db, flag=False)
        assert svc.add_message(session, "user", "hello") is None

    msgs = _authority_messages(env)
    assert len(msgs) == 1
    assert "message_id" not in msgs[0]          # 旧路径不注入 message_id
    assert _projection_rows(env) == []          # 旧路径不写投影
    assert _revision(env) == 0                  # 旧路径不走 CAS


def test_flag_off_chat_service_keeps_legacy_history_write(env):
    with env.SessionFactory() as db:
        chat = _make_chat_service(flag=False)
        with _patched_get_session(env.SessionFactory):
            outcome = chat._save_conversation("hello", "hi")
        db.commit()

    assert outcome.history_persisted is True
    rows = _projection_rows(env)
    assert [r.role for r in rows] == ["user", "assistant"]   # 旧：user+assistant 两行
    assert _authority_messages(env) == []                    # 旧：不写权威会话消息


# ── ② 不同 ID 并发追加不丢 ───────────────────────────────────────────────

def test_concurrent_different_ids_are_not_lost(env):
    barrier = threading.Barrier(2)
    errors = []

    def _write(content):
        try:
            with env.SessionFactory() as db:
                session = db.query(ConversationSession).filter(
                    ConversationSession.session_id == _SID).one()
                barrier.wait(timeout=10)
                _make_web_service(db).add_message(session, "user", content)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_write, args=(c,)) for c in ("A", "B")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)

    assert not errors, errors
    assert all(not t.is_alive() for t in threads)

    msgs = _authority_messages(env)
    contents = sorted(m["content"] for m in msgs)
    assert contents == ["A", "B"], msgs          # CAS 重试后两条都在，无覆盖丢失
    assert _revision(env) == 2
    assert len(_projection_rows(env)) == 2


# ── ③ expected_revision 冲突 → 明确 409 领域信号 ─────────────────────────

def test_expected_revision_conflict_is_explicit_signal(env):
    with env.SessionFactory() as s:
        store = ms.MessageStore()
        store.append_messages(
            s, session_id=_SID, expected_revision=0,
            records=[ms.MessageRecord(role="user", content="first")],
        )
    with env.SessionFactory() as s:
        with pytest.raises(ms.RevisionConflict):
            store.append_messages(
                s, session_id=_SID, expected_revision=0,   # 陈旧 revision
                records=[ms.MessageRecord(role="user", content="stale")],
            )
    assert [m["content"] for m in _authority_messages(env)] == ["first"]
    assert _revision(env) == 1
    assert isinstance(ms.RevisionConflict("x"), ms.MessageStoreError)


def test_conflict_exhaustion_maps_to_persistence_outcome(env):
    monkeypatch_target = ms.MessageStore.append_turn

    def _always_conflict(self, *a, **kw):
        raise ms.RevisionConflict("forced")

    ms.MessageStore.append_turn = _always_conflict
    try:
        with env.SessionFactory() as db:
            chat = _make_chat_service(session=db)
            chat._message_store_max_attempts = 2
            outcome = chat._save_conversation("hello", "hi")
    finally:
        ms.MessageStore.append_turn = monkeypatch_target

    assert outcome.history_persisted is False
    assert outcome.error_code == "revision_conflict"


# ── ④ 投影失败 → history_persisted=false 且权威不落库 ────────────────────

def test_projection_failure_marks_history_persisted_false_and_rolls_back(tmp_path):
    env = _make_env(tmp_path / "r5b-drop.sqlite", drop=("chat_history",))
    try:
        with env.SessionFactory() as db:
            session = db.query(ConversationSession).filter(
                ConversationSession.session_id == _SID).one()
            result = _make_web_service(db).add_message(session, "user", "hello")

        assert result is not None
        assert result.history_persisted is False
        assert result.error_code == "history_write_failed"
        assert _authority_messages(env) == []      # 整笔回滚：不显示「已保存」
        assert _revision(env) == 0
    finally:
        env.engine.dispose()


# ── 终止 DONE 的 history_persisted 合成 ──────────────────────────────────

def test_done_history_persisted_covers_message_store_result():
    from services.web_channel_service import compose_history_persisted

    assert compose_history_persisted(
        known_failure=None, done_meta={"history_persisted": True}, user_persisted=True,
    ) is True
    # 任一侧（权威投影 / ChatService 批）未达契约都为 false
    assert compose_history_persisted(
        known_failure=None, done_meta={"history_persisted": True}, user_persisted=False,
    ) is False
    assert compose_history_persisted(
        known_failure=None, done_meta={"history_persisted": False}, user_persisted=True,
    ) is False
    # 已知失败不得宣称已保存
    assert compose_history_persisted(
        known_failure={"outcome": "failed"}, done_meta={"history_persisted": True},
        user_persisted=True,
    ) is False
    # 旧路径（user_persisted=None）保持原有语义
    assert compose_history_persisted(
        known_failure=None, done_meta={"history_persisted": True}, user_persisted=None,
    ) is True


# ── 按请求 / channel flag ───────────────────────────────────────────────

def test_flag_resolution_defaults_off_and_request_override(monkeypatch):
    from services.message_store import message_store_enabled

    monkeypatch.delenv("FECLAW_MESSAGE_STORE", raising=False)
    assert message_store_enabled() is False                     # 缺省保持旧行为
    assert message_store_enabled(channel="web") is False

    monkeypatch.setenv("FECLAW_MESSAGE_STORE", "on")
    assert message_store_enabled() is True

    monkeypatch.setenv("FECLAW_MESSAGE_STORE", "web")
    assert message_store_enabled(channel="web") is True
    assert message_store_enabled(channel="mobile") is False

    # 按请求覆盖优先于环境默认
    assert message_store_enabled(channel="mobile", request_flag="1") is True
    monkeypatch.setenv("FECLAW_MESSAGE_STORE", "off")
    assert message_store_enabled(channel="web", request_flag="true") is True
    monkeypatch.setenv("FECLAW_MESSAGE_STORE", "on")
    assert message_store_enabled(channel="web", request_flag="0") is False


# ── 群模式：R5 范围排除，flag 开启也保持旧双写路径 ─────────────────────────

def test_group_mode_keeps_legacy_path_even_when_flag_on(env):
    calls = {}

    def _fake_group_save(*args, **kwargs):
        calls["group"] = True
        return True

    with env.SessionFactory() as db:
        chat = _make_chat_service(session=db)
        chat.group_id = "g-1"
        chat._save_conversation_group_mode = _fake_group_save
        outcome = chat._save_conversation("hello", "hi")
        db.commit()

    assert outcome.history_persisted is True
    assert calls.get("group") is True
    assert _authority_messages(env) == []       # 群模式不写 classic 权威消息
    assert _projection_rows(env) == []          # 也不经 MessageStore 写投影


# ── 冲突耗尽：流前失败，绝不进模型，且仍有恰好一个终止 DONE ─────────────────

def test_conflict_exhausted_before_model_yields_single_done(env):
    import asyncio

    from services import web_channel_service as wcs

    constructed = []

    class _BoomChatService:                       # 若被构造/调用就说明进了模型路径
        def __init__(self, *a, **kw):
            constructed.append(kw)

        async def chat(self, *a, **kw):
            constructed.append("chat-called")
            yield None  # pragma: no cover

    original_turn = ms.MessageStore.append_turn

    def _always_conflict(self, *a, **kw):
        raise ms.RevisionConflict("forced")

    ms.MessageStore.append_turn = _always_conflict
    try:
        with patch.object(wcs, "ChatService", _BoomChatService):
            with env.SessionFactory() as db:
                svc = _make_web_service(db)

                async def _run():
                    out = []
                    async for chunk in svc.chat_stream("hello", session_id=_SID, channel="web"):
                        out.append(chunk)
                    return "".join(out)

                sse = asyncio.run(_run())
    finally:
        ms.MessageStore.append_turn = original_turn

    # 允许已构造（构造发生在写用户消息之前），但**绝不能调用 chat()**（未进模型）。
    assert "chat-called" not in constructed
    assert sse.count("event: done") == 1          # 恰好一个终止 DONE
    assert "event: token" not in sse
    done_line = [l for l in sse.splitlines() if l.startswith("data: ")][-1]
    done = json.loads(done_line[len("data: "):])
    assert done["history_persisted"] is False
    assert done["error_code"] == "revision_conflict"
    assert done["outcome"] == "failed"
    assert _authority_messages(env) == []         # 未写入任何权威消息
