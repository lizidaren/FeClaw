r"""R5a MessageStore 单写入边界验收（SQLite 可验证部分，不接生产调用方）。

对应委派验收清单：
  ① 同 session 写权威 + 投影各一次、来源可追溯；
  ② 两个不同 message_id 并发追加不丢（真线程 / 条件 UPDATE）；
  ③ expected_revision 冲突返 409 且不覆盖；
  ④ history_persisted 在投影写失败时为 false；
  ⑤ 负对照（绕过 CAS 直接 read-modify-write 必须变红 / 必丢消息）；
  ⑥ 不新增第三份正文、旧消息不伪造 ID、message_id 不落物理列。
额外：稳定 message_id 幂等去重、append_with_retry 顺序追加。

夹具全部自带临时 SQLite，按生产语义 load_all_models(strict=True) + create_all +
apply_r4_expand（补 revision 可空列），不复用 conftest.real_db / 不 patch sys.modules，
不触碰任何生产库。MySQL 行锁 / 真并发唯一约束属 -m mysql 层，本文件只给 SQLite
条件 UPDATE + 真线程证据，**不宣称 MySQL 已验**。
"""

import json
import os
import sys
import threading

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

_SID = "sess-ms-1"


class _Env:
    def __init__(self, engine, SessionFactory, store, session_id):
        self.engine = engine
        self.SessionFactory = SessionFactory
        self.store = store
        self.session_id = session_id


def _make_env(db_file, *, drop=(), seed_messages="[]"):
    """自带临时 SQLite：40 张表 + 物理 revision 列 + 一条 ConversationSession。

    ``revision`` 刻意用生产路径 ``apply_r4_expand`` 补（ORM 未映射），因此 CAS 走
    物理列名而不依赖 commit3。``drop`` 用于投影失败 / 负对照场景。
    """
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
    # 物理 revision 可空列由显式迁移补（与生产一致；ORM 类不映射该列）
    sv.apply_r4_expand(engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionFactory() as s:
        s.add(ConversationSession(
            session_id=_SID, user_id=1, agent_hash="abcd", messages=seed_messages,
        ))
        s.commit()
    if drop:
        with engine.begin() as conn:
            for table in drop:
                conn.execute(text(f"DROP TABLE {table}"))
    return _Env(engine, SessionFactory, ms.MessageStore(), _SID)


@pytest.fixture()
def env(tmp_path):
    e = _make_env(tmp_path / "ms.sqlite")
    try:
        yield e
    finally:
        e.engine.dispose()


# ── ① 同 session 写权威 + 投影各一次、来源可追溯 ──────────────────────────────

def test_same_session_authoritative_and_projection_once_and_traceable(env):
    rec = ms.MessageRecord(
        role="user", content="hello",
        tool_call_id="tc-1", tool_name="search", tool_args={"q": "x"},
        meta={"wechat_metadata": {"msg_id": "wx-1"}},
        attachments=[{"type": "image"}],
    )
    with env.SessionFactory() as s:
        assert env.store.current_revision(s, session_id=_SID) == 0
        result = env.store.append_messages(
            s, session_id=_SID, records=[rec], expected_revision=0,
        )
    assert result.history_persisted is True
    assert len(result.message_ids) == 1
    assert result.new_revision == 1

    with env.SessionFactory() as s:
        # 权威：恰好一条新消息，带 message_id
        msgs = env.store.read_messages(s, session_id=_SID)
        assert len(msgs) == 1
        assert msgs[0]["role"] == "user" and msgs[0]["content"] == "hello"
        assert msgs[0]["message_id"] == result.message_ids[0]
        # 投影：恰好一行（各写一次），字段按 _save_conversation 语义
        rows = s.query(ChatHistory).filter(ChatHistory.session_id == _SID).all()
        assert len(rows) == 1
        row = rows[0]
        assert row.role == "user" and row.content == "hello"
        assert row.tool_call_id == "tc-1" and row.tool_name == "search"
        assert row.tool_args == {"q": "x"}
        assert row.attachments == [{"type": "image"}]
        assert row.wechat_msg_id == "wx-1"            # 从 meta.wechat_metadata 派生
        # 来源可追溯：投影 meta 带权威 message_id（无 DDL，进 JSON）
        assert row.meta["message_id"] == result.message_ids[0]
        assert env.store.current_revision(s, session_id=_SID) == 1


# ── ② 两个不同 message_id 并发追加不丢（真线程 / 条件 UPDATE）──────────────────

def test_two_distinct_message_ids_concurrent_no_loss(env):
    barrier = threading.Barrier(2)
    out, errs = [], []

    def worker(content, mid):
        # 首次两个真线程都用 expected_revision=0（初始 revision）→ 必然制造 CAS 碰撞
        expected = 0
        barrier.wait(timeout=10)
        for attempt in range(1, 51):
            s = env.SessionFactory()
            try:
                r = env.store.append_messages(
                    s, session_id=_SID,
                    records=[ms.MessageRecord(role="user", content=content, message_id=mid)],
                    expected_revision=expected,
                )
                return (r, attempt)
            except ms.RevisionConflict:
                # 409 → 用全新短 session 重读当前 revision → 携带同一稳定 message_id 重试
                with env.SessionFactory() as probe:
                    expected = env.store.current_revision(probe, session_id=_SID)
            except Exception as exc:  # noqa: BLE001
                errs.append(exc)
                return None
            finally:
                s.close()
        errs.append(AssertionError(f"{content} CAS 重试耗尽"))
        return None

    t1 = threading.Thread(target=lambda: out.append(worker("A", "msg-A")))
    t2 = threading.Thread(target=lambda: out.append(worker("B", "msg-B")))
    t1.start()
    t2.start()
    t1.join(15)
    t2.join(15)
    assert not t1.is_alive() and not t2.is_alive(), "并发线程超时"
    assert not errs, f"并发线程出现未预期异常: {errs}"

    results = [x for x in out if x]
    assert len(results) == 2
    assert all(r.history_persisted for r, _ in results)
    # 至少一次重试 => 条件 UPDATE 真的制造了冲突并被显式重试，而非静默覆盖
    assert any(attempt > 1 for _, attempt in results), "未观察到 CAS 冲突"

    with env.SessionFactory() as s:
        msgs = env.store.read_messages(s, session_id=_SID)
        assert len(msgs) == 2, msgs                       # 不同 ID 不丢消息
        assert {m["content"] for m in msgs} == {"A", "B"}
        assert {m["message_id"] for m in msgs} == {"msg-A", "msg-B"}
        rows = s.query(ChatHistory).filter(ChatHistory.session_id == _SID).all()
        assert len(rows) == 2                               # 投影各一次
        assert env.store.current_revision(s, session_id=_SID) == 2


# ── ③ expected_revision 冲突返 409 且不覆盖 ─────────────────────────────────

def test_stale_expected_revision_conflict_no_overwrite(env):
    with env.SessionFactory() as s:
        first = env.store.append_messages(
            s, session_id=_SID,
            records=[ms.MessageRecord(role="user", content="first", message_id="m-first")],
            expected_revision=0,
        )
        assert first.history_persisted is True

    # 用陈旧的 expected_revision=0 再追加 → 409 领域信号
    with env.SessionFactory() as s:
        with pytest.raises(ms.RevisionConflict):
            env.store.append_messages(
                s, session_id=_SID,
                records=[ms.MessageRecord(role="user", content="stale", message_id="m-stale")],
                expected_revision=0,
            )

    with env.SessionFactory() as s:
        msgs = env.store.read_messages(s, session_id=_SID)
        assert len(msgs) == 1 and msgs[0]["content"] == "first"   # 未覆盖、未追加 stale
        rows = s.query(ChatHistory).filter(ChatHistory.session_id == _SID).all()
        assert len(rows) == 1                                      # 冲突尝试未留投影行
        assert env.store.current_revision(s, session_id=_SID) == 1  # revision 未动


# ── ④ history_persisted 在投影写失败时为 false ───────────────────────────────

def test_history_persisted_false_when_projection_write_fails(tmp_path):
    # 故意 DROP 掉 chat_history 表 → 必要投影 INSERT 真实失败（不 mock 被测对象）
    env = _make_env(tmp_path / "ms-nohist.sqlite", drop=("chat_history",))
    try:
        with env.SessionFactory() as s:
            result = env.store.append_messages(
                s, session_id=_SID,
                records=[ms.MessageRecord(role="user", content="x")],
                expected_revision=0,
            )
        assert result.history_persisted is False
        assert result.error_code == "history_write_failed"
        # 不回显异常文本 / 凭证，只回类名
        assert result.error_message and "no such" not in result.error_message.lower()

        # 整笔回滚：权威消息 / 投影 / revision 都不落库（不把某一条日志成功当成功）
        with env.SessionFactory() as s:
            assert env.store.read_messages(s, session_id=_SID) == []
            assert env.store.current_revision(s, session_id=_SID) == 0
    finally:
        env.engine.dispose()


# ── ⑤ 负对照：绕过 CAS 直接 read-modify-write 必须丢消息 ─────────────────────

def test_negative_control_bypass_cas_lost_update(env):
    """复刻 legacy add_message（无 CAS 的 read-modify-write）。

    Barrier 强制两个真线程都读到同一份旧快照 []，再各自写回 [A] / [B]，
    后写者覆盖先写者 —— 必丢一条。若这里「不丢」，说明 CAS 不是必要的（负对照变红）。
    """
    barrier = threading.Barrier(2)
    errs = []

    def legacy_append(content):
        try:
            # 读：短事务，读完即关（避免持有读快照跨 Barrier 触发 SQLITE_BUSY_SNAPSHOT）
            with env.SessionFactory() as r:
                raw = r.execute(
                    text("SELECT messages FROM conversation_sessions WHERE session_id=:sid"),
                    {"sid": _SID},
                ).scalar() or "[]"
            snap = json.loads(raw)
            barrier.wait(timeout=10)                  # 两个线程都读到了同一份旧快照
            new = snap + [{"role": "user", "content": content}]
            # 写：新事务，直接覆盖（无 CAS、无 revision 条件）
            with env.SessionFactory() as w:
                w.execute(
                    text("UPDATE conversation_sessions SET messages=:m, message_count=:c "
                         "WHERE session_id=:sid"),
                    {"m": json.dumps(new, ensure_ascii=False), "c": len(new), "sid": _SID},
                )
                w.commit()
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    t1 = threading.Thread(target=legacy_append, args=("A",))
    t2 = threading.Thread(target=legacy_append, args=("B",))
    t1.start()
    t2.start()
    t1.join(15)
    t2.join(15)
    assert not t1.is_alive() and not t2.is_alive(), "并发线程超时"
    assert not errs, f"负对照线程出现未预期异常: {errs}"

    with env.SessionFactory() as s:
        final = env.store.read_messages(s, session_id=_SID)
    # 负对照必须「丢」：后写者覆盖先写者，最终只剩 1 条
    assert len(final) == 1, f"负对照应丢消息（last-writer-wins），实际 {final}"
    assert final[0]["content"] in ("A", "B")


# ── ⑥ 不新增第三份正文、旧消息不伪造 ID、message_id 不落物理列 ────────────────

def test_no_third_body_copy_and_legacy_ids_untouched(tmp_path):
    legacy = [{"role": "user", "content": "old", "timestamp": "2020-01-01T00:00:00"}]
    env = _make_env(
        tmp_path / "ms-legacy.sqlite",
        seed_messages=json.dumps(legacy, ensure_ascii=False),
    )
    try:
        with env.SessionFactory() as s:
            r = env.store.append_messages(
                s, session_id=_SID,
                records=[ms.MessageRecord(role="assistant", content="new")],
                expected_revision=0,
            )
            assert r.history_persisted is True

        with env.SessionFactory() as s:
            msgs = env.store.read_messages(s, session_id=_SID)
            assert len(msgs) == 2
            # 旧消息没有 ID：保留 legacy，不伪造、不批量改写
            assert "message_id" not in msgs[0]
            assert msgs[0]["content"] == "old"
            assert msgs[0]["timestamp"] == "2020-01-01T00:00:00"
            # 新消息有稳定 message_id
            assert msgs[1]["message_id"] == r.message_ids[0]

            cols = [c["name"] for c in inspect(env.engine).get_columns("conversation_sessions")]
            assert "message_id" not in cols            # message_id 进 JSON，不改表结构
            assert "revision" in cols                  # revision 是迁移的物理 CAS 列

            # 不写第三份正文：AgentRun 账本 0 行、且表里没有正文列
            assert s.execute(text("SELECT COUNT(*) FROM agent_runs")).scalar() == 0
            run_cols = [c["name"] for c in inspect(env.engine).get_columns("agent_runs")]
            for body in ("content", "messages", "text", "raw_args", "raw_output"):
                assert body not in run_cols

            # 只有一份必要投影（不是第三份正文）
            rows = s.query(ChatHistory).filter(ChatHistory.session_id == _SID).all()
            assert len(rows) == 1
            assert rows[0].content == "new"
    finally:
        env.engine.dispose()


# ── 额外：稳定 message_id 幂等去重 / append_with_retry 顺序追加 ────────────────

def test_duplicate_stable_message_id_rejected(env):
    with env.SessionFactory() as s:
        r = env.store.append_messages(
            s, session_id=_SID,
            records=[ms.MessageRecord(role="user", content="x", message_id="m-1")],
            expected_revision=0,
        )
        assert r.history_persisted is True
    with env.SessionFactory() as s:
        with pytest.raises(ms.DuplicateMessageId):
            env.store.append_messages(
                s, session_id=_SID,
                records=[ms.MessageRecord(role="user", content="dup", message_id="m-1")],
                expected_revision=1,
            )
    with env.SessionFactory() as s:
        assert len(env.store.read_messages(s, session_id=_SID)) == 1


def test_append_with_retry_sequential_increments_revision(env):
    r1 = env.store.append_with_retry(
        env.SessionFactory, session_id=_SID,
        records=[ms.MessageRecord(role="user", content="a", message_id="m-a")],
    )
    r2 = env.store.append_with_retry(
        env.SessionFactory, session_id=_SID,
        records=[ms.MessageRecord(role="assistant", content="b", message_id="m-b")],
    )
    assert r1.history_persisted and r2.history_persisted
    assert r1.attempts == 1 and r2.attempts == 1
    with env.SessionFactory() as s:
        assert len(env.store.read_messages(s, session_id=_SID)) == 2
        assert env.store.current_revision(s, session_id=_SID) == 2
