r"""P0：MySQL 大字段上限（会话 ``messages`` / ``chat_history.content``）回归。

背景（已实测）：MySQL 的 ``TEXT`` 上限是 64KB（**字节**；utf8mb4 下约 2.18 万
汉字）。``conversation_sessions.messages`` 存整段消息 JSON，第 3 条稍长的消息就越界，
``1406 Data too long for column 'messages'`` 让整笔事务回滚；``chat_history.content``
（单条正文 / sandbox 工具结果）有同样的上限。SQLite 的 ``TEXT`` 没有上限，所以默认
单元测试层与预发都漏掉了这类失败。

修复：模型侧 ``models/orm.py::_large_text`` 让这两列**只在 MySQL 方言上**是
``MEDIUMTEXT``（16MB），SQLite 仍是 ``TEXT``；旧库由
``services/schema_version.py`` 的 ``SCHEMA_STEPS`` 两条 ``MODIFY COLUMN`` 升级
（幂等、只放宽、不动作数据）。

本文件只在**真实 MySQL** 上跑：需要 ``TEST_DATABASE_URL`` + ``-m mysql``。
默认层会 skip 并明确报告"未验证"，不拿 SQLite 冒充。
"""

import json
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateColumn

from models.orm import ChatHistory, ConversationSession, User
from services import schema_version as sv
from services.message_store import MessageStore, MessageRecord

pytestmark = pytest.mark.mysql

# utf8mb4 下约 210 KB / 1.1 MB，都远超 TEXT 的 64KB 上限。
BIG_200K = "汉" * 70000
BIG_1M = "z" * 1_100_000
MIGRATION_STEPS = (
    "conversation_sessions.messages_mediumtext",
    "chat_history.content_mediumtext",
)


def _column_type(engine, table, column):
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c"
        ), {"t": table, "c": column}).scalar()


def _render(column, dialect):
    return str(CreateColumn(column).compile(dialect=dialect)).upper()


@pytest.fixture(autouse=True)
def _ensure_widened_columns(mysql_engine):
    """保证测试库列已升级（幂等）：陈旧测试库（老代码建过 TEXT）也能复跑。"""
    sv.apply(mysql_engine, only=MIGRATION_STEPS)


# ── 1. 模型编译：MySQL=MEDIUMTEXT，SQLite=TEXT（SQLite 行为不变）────────────

def test_large_columns_compile_to_mediumtext_only_on_mysql():
    for column in (ConversationSession.__table__.c.messages,
                   ChatHistory.__table__.c.content):
        mysql_ddl = _render(column, mysql_dialect.dialect())
        sqlite_ddl = _render(column, sqlite_dialect.dialect())
        assert "MEDIUMTEXT" in mysql_ddl, mysql_ddl
        assert "MEDIUMTEXT" not in sqlite_ddl, sqlite_ddl
        assert sqlite_ddl.endswith("TEXT NOT NULL"), sqlite_ddl


# ── 2. 旧 TEXT 库：plan 报 pending → MODIFY 到 MEDIUMTEXT → 重复 apply 幂等 ──

def test_legacy_text_columns_are_widened_and_migration_is_idempotent(mysql_engine):
    with mysql_engine.begin() as conn:
        # 模拟修复前的生产库（同一 schema，列是 TEXT）。本用例先于写入用例执行，
        # 表内没有超过 64KB 的旧值。
        for table, column in (("conversation_sessions", "messages"),
                              ("chat_history", "content")):
            conn.execute(text(
                f"ALTER TABLE `{table}` MODIFY COLUMN `{column}` TEXT NOT NULL"))

    assert _column_type(mysql_engine, "conversation_sessions", "messages") == "text"
    assert _column_type(mysql_engine, "chat_history", "content") == "text"

    states = {row["name"]: row["state"] for row in sv.plan(mysql_engine)
              if row["name"] in MIGRATION_STEPS}
    assert states == {name: "pending" for name in MIGRATION_STEPS}, states

    first = sv.apply(mysql_engine, only=MIGRATION_STEPS)
    assert set(first["applied"]) == set(MIGRATION_STEPS), first
    assert _column_type(mysql_engine, "conversation_sessions", "messages") == "mediumtext"
    assert _column_type(mysql_engine, "chat_history", "content") == "mediumtext"

    second = sv.apply(mysql_engine, only=MIGRATION_STEPS)
    assert second["applied"] == [], second
    assert set(second["skipped"]) == set(MIGRATION_STEPS), second


# ── 3. 真写入：单会话 >64KB（200KB / 1.1MB）与 ChatHistory 单条 200KB ───────

def test_session_and_chat_history_accept_messages_over_64kb(mysql_engine):
    sv.apply_r4_expand(mysql_engine)
    sid = "p0msg-" + uuid.uuid4().hex[:12]
    factory = sessionmaker(bind=mysql_engine)
    with factory() as db:
        user = User(username="p0msg_" + uuid.uuid4().hex[:8], password_hash="x",
                    is_active=True, jwt_version=0)
        db.add(user)
        db.flush()
        uid = user.id
        db.add(ConversationSession(session_id=sid, user_id=uid, agent_hash="abcd1234",
                                   messages="[]", message_count=0))
        db.commit()

    try:
        store = MessageStore()
        first = store.append_with_retry(
            session_factory=factory, session_id=sid,
            records=[MessageRecord(role="assistant", content=BIG_200K)], max_attempts=1)
        assert first.history_persisted is True, first
        assert first.new_revision == 1, first

        second = store.append_with_retry(
            session_factory=factory, session_id=sid,
            records=[MessageRecord(role="assistant", content=BIG_1M)], max_attempts=1)
        assert second.history_persisted is True, second
        assert second.new_revision == 2, second     # CAS 语义不变

        with factory() as db:
            session = db.query(ConversationSession).filter_by(session_id=sid).one()
            messages = json.loads(session.messages)
            assert [m["content"] for m in messages] == [BIG_200K, BIG_1M]
            assert session.message_count == 2
            rows = db.query(ChatHistory).filter_by(user_id=uid).order_by(ChatHistory.id).all()
            assert [row.content for row in rows] == [BIG_200K, BIG_1M]
    finally:
        with factory() as db:
            db.query(ChatHistory).filter_by(user_id=uid).delete()
            db.query(ConversationSession).filter_by(session_id=sid).delete()
            db.query(User).filter_by(id=uid).delete()
            db.commit()


def test_chat_history_content_accepts_200kb_tool_result(mysql_engine):
    """``/api/sandbox/execute`` 一类工具结果走 ChatHistory.content（单条正文）。"""
    sid = "p0hist-" + uuid.uuid4().hex[:12]
    factory = sessionmaker(bind=mysql_engine)
    with factory() as db:
        user = User(username="p0hist_" + uuid.uuid4().hex[:8], password_hash="x",
                    is_active=True, jwt_version=0)
        db.add(user)
        db.flush()
        uid = user.id
        db.add(ChatHistory(user_id=uid, agent_hash="abcd1234", role="tool",
                           content=BIG_200K, session_id=sid))
        db.commit()

    try:
        with Session(mysql_engine) as db:
            row = db.query(ChatHistory).filter_by(user_id=uid).one()
            assert row.content == BIG_200K
            assert len(row.content) == 70000
    finally:
        with factory() as db:
            db.query(ChatHistory).filter_by(user_id=uid).delete()
            db.query(User).filter_by(id=uid).delete()
            db.commit()
