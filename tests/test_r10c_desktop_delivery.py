r"""R10c commit1 —— desktop 直发接投递账本（稳定 delivery_key，pending → 推送 → 终态）。

需求（方案 §6 R10b「外部投递」/ R10b 交接 §9.1）
-----------------------------------------------------------------
1. ``_push_direct_response`` 的 desktop 分支此前是一次性 WS 推送：没有幂等键、
   没有投递记录。WS 推送是**外部副作用**，不能塞进 DB 事务，正确形态是
   「先记 ``pending`` → 推送 → 记终态」，key 来自稳定来源。
2. target 用 ``desktop:{client_id}``（无单列 client_id 时取平台 user_id →
   session_id → msg_id → agent_hash 的第一个稳定标识）；origin 用
   ``session:{id}`` / ``msg:{id}`` / ``agent:{hash}``。
3. 同 key 第二次不得重复推送；已 ``delivered`` 的行不得再发。
4. 推送异常先落 ``failed`` 再上抛（``_push_direct_response`` 按既有契约吞异常
   返回 False），**不得**标 delivered。
5. 账本不可用（缺表 / 库挂）仍退化直接推送：推送是主目的，不能被账本卡死。
6. flag 缺省关闭（复用 ``FECLAW_REPLY_DELIVERY``）；关闭时不写库，旧行为不变。

边界（明确未验证，不得当成已完成）
----------------------------------
* 真实 Desktop WS 连接/断线/重连未验证：测试用一个只记录消息的 WS 探针替换
  ``routers.client_ws.manager``（外部传输），**不 mock** 被测对象
  （``_push_direct_response`` / 账本 / 状态机）。
* 断连语义（客户端不在线 → ``unknown``）不在本 commit：见 R10c commit2 的阻塞说明。
* MySQL 唯一约束/行锁/多 worker、kill -9 崩溃窗口未验证。
"""

import asyncio
import os
import sys

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from models.orm import Base, load_all_models  # noqa: E402
from services.reply_delivery import (  # noqa: E402
    DELIVERY_FLAG_ENV,
    canonical_payload_digest,
    derive_delivery_key,
)

pytestmark = pytest.mark.unit

AGENT = "ag123456"
SESSION = "sess-desktop-1"


# ══════════════════════════════════════════════════════════════════════════
# 夹具：临时 SQLite + 模块级 SessionLocal 指向它（§A.7：不制造两库分裂）
# ══════════════════════════════════════════════════════════════════════════


class _WSProbe:
    """Desktop WS 外部传输探针：只记录/拒绝消息，不碰账本与推送逻辑。"""

    def __init__(self):
        self.sent = []
        self.behavior = "ok"  # ok | raise
        self.is_connected = True

    async def send(self, message):
        self.sent.append(message)
        if self.behavior == "raise":
            raise RuntimeError("desktop ws transport exploded")
        return True


class _Env:
    def __init__(self, engine, SessionFactory, ws):
        self.engine = engine
        self.SessionFactory = SessionFactory
        self.ws = ws

    def rows(self):
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(text(
                "SELECT * FROM reply_deliveries ORDER BY created_at, idempotency_key"
            )).mappings()]

    def count(self):
        return len(self.rows())

    def events(self):
        return [m.get("type") for m in self.ws.sent]

    def buffer_version(self, agent_hash=AGENT):
        from models.agent_buffer import AgentBuffer

        db = self.SessionFactory()
        try:
            return db.query(AgentBuffer).filter(
                AgentBuffer.agent_hash == agent_hash).one().version
        finally:
            db.close()

    def restore_buffer(self, content, agent_hash=AGENT):
        """恢复同一草稿内容且不 bump version（模拟同一次投递的重试窗口）。"""
        from models.agent_buffer import AgentBuffer

        db = self.SessionFactory()
        try:
            row = db.query(AgentBuffer).filter(
                AgentBuffer.agent_hash == agent_hash).one()
            row.content = content
            row.attachments = []
            db.commit()
        finally:
            db.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r10c_desktop.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False,
                                  bind=engine)

    import models.database as models_db

    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)

    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setattr(rbt, "SessionLocal", SessionFactory)

    # 外部传输：替换 WS manager（不是被测对象）。routers.client_ws 的模块级
    # manager 在 _push_direct_response 调用时才被 import，因此 patch 生效。
    from routers import client_ws as client_ws_mod

    ws = _WSProbe()
    monkeypatch.setattr(client_ws_mod, "manager", ws)

    e = _Env(engine, SessionFactory, ws)
    try:
        yield e
    finally:
        engine.dispose()


def _digest(content, attachments=None):
    return canonical_payload_digest(content, attachments)


# ══════════════════════════════════════════════════════════════════════════
# ① _push_direct_response(desktop)：稳定 session 键 + 同键不重复推送
# ══════════════════════════════════════════════════════════════════════════


def test_desktop_push_uses_stable_session_key_and_sends_once(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    content = "桌面私聊回复"

    first = asyncio.run(rbt._push_direct_response(
        channel="desktop", agent_hash=AGENT, content=content,
        session_id=SESSION,
    ))
    second = asyncio.run(rbt._push_direct_response(
        channel="desktop", agent_hash=AGENT, content=content,
        session_id=SESSION,
    ))

    assert first is True and second is True
    assert env.events() == ["chat_reply", "chat_event"], (
        "桌面推送协议不变：chat_reply + chat_event(done)")
    assert env.ws.sent[0]["text"] == content
    assert env.ws.sent[1]["data"] == {"session_id": SESSION}

    rows = env.rows()
    assert len(rows) == 1, "同 delivery key 第二次不得新增投递记录"
    row = rows[0]
    assert row["channel"] == "desktop"
    assert row["target_ref"] == f"desktop:{SESSION}"
    assert row["state"] == "delivered" and row["delivered_at"] is not None
    expected_key = derive_delivery_key(
        channel="desktop",
        target_ref=f"desktop:{SESSION}",
        payload_digest=_digest(content),
        source_ref=f"session:{SESSION}",
    )
    assert row["idempotency_key"] == expected_key, (
        "key 必须由稳定的 session 来源派生，不能是随机 uuid / 时间戳")


def test_desktop_push_different_session_is_not_deduplicated(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    content = "同一句话两个会话"

    asyncio.run(rbt._push_direct_response(
        channel="desktop", agent_hash=AGENT, content=content,
        session_id="sess-a",
    ))
    asyncio.run(rbt._push_direct_response(
        channel="desktop", agent_hash=AGENT, content=content,
        session_id="sess-b",
    ))

    assert env.events() == ["chat_reply", "chat_event"] * 2
    assert env.count() == 2, "不同会话必须是不同投递，不能被 session 键误合并"


# ══════════════════════════════════════════════════════════════════════════
# ② 推送异常：先落 failed，不标 delivered；同 key 可重试且 key 稳定
# ══════════════════════════════════════════════════════════════════════════


def test_desktop_push_failure_lands_failed_not_delivered(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    env.ws.behavior = "raise"

    ok = asyncio.run(rbt._push_direct_response(
        channel="desktop", agent_hash=AGENT, content="发不出去的桌面回复",
        session_id=SESSION,
    ))
    assert ok is False, "推送失败返回 False（绝不把异常抛给 LLM）"

    rows = env.rows()
    assert [r["state"] for r in rows] == ["failed"]
    assert rows[0]["delivered_at"] is None, "失败不得标记 delivered"
    assert rows[0]["error_code"] == "RuntimeError"


def test_desktop_push_retry_keeps_same_key_and_delivers(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    content = "第一次失败第二次成功"

    env.ws.behavior = "raise"
    first = asyncio.run(rbt._push_direct_response(
        channel="desktop", agent_hash=AGENT, content=content,
        session_id=SESSION,
    ))
    assert first is False
    failed_rows = env.rows()
    assert [r["state"] for r in failed_rows] == ["failed"]

    env.ws.behavior = "ok"
    second = asyncio.run(rbt._push_direct_response(
        channel="desktop", agent_hash=AGENT, content=content,
        session_id=SESSION,
    ))
    assert second is True

    rows = env.rows()
    assert len(rows) == 1, "重试复用同一 delivery 行（同幂等键）"
    assert rows[0]["delivery_id"] == failed_rows[0]["delivery_id"]
    assert rows[0]["idempotency_key"] == failed_rows[0]["idempotency_key"]
    assert rows[0]["state"] == "delivered"
    assert rows[0]["attempt"] >= 2, "失败后重试，attempt 必须单调递增"


# ══════════════════════════════════════════════════════════════════════════
# ③ flush 的 desktop 分支：外层 flush 与发送边界共享同一键（不双记）
# ══════════════════════════════════════════════════════════════════════════


def _make_tools(monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    class _T(rbt.ReplyBufferToolsMixin):
        def __init__(self):
            self.agent_hash = AGENT

    return _T()


def test_flush_desktop_single_delivery_row_with_shared_key(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    tools = _make_tools(monkeypatch)
    content = "桌面 flush 回复"
    rbt.merge_draft(AGENT, content=content)
    version = env.buffer_version()

    out = asyncio.run(tools.reply_buffer_flush(
        channel="desktop", user_id=7, session_id=SESSION))
    assert "推送" in out, out
    assert env.events() == ["chat_reply", "chat_event"]

    rows = env.rows()
    assert len(rows) == 1, (
        "flush 边界与 desktop 推送边界必须共享同一幂等键，否则一条消息两条账")
    row = rows[0]
    assert row["channel"] == "desktop"
    assert row["target_ref"] == "desktop:7"
    assert row["state"] == "delivered" and row["delivered_at"] is not None
    expected_key = derive_delivery_key(
        channel="desktop",
        target_ref="desktop:7",
        payload_digest=_digest(content),
        source_ref=f"buf:{AGENT}:v{version}",
    )
    assert row["idempotency_key"] == expected_key, (
        "desktop flush 的 key 必须来自 buffer 版本而不是随机值")

    # 同一草稿（同 version、同内容）再次 flush：幂等命中，不再推送
    env.restore_buffer(content)
    again = asyncio.run(tools.reply_buffer_flush(
        channel="desktop", user_id=7, session_id=SESSION))
    assert "此前已投递" in again, again
    assert env.events() == ["chat_reply", "chat_event"], "同 key 不得重复推送"
    assert env.count() == 1


def test_flush_desktop_target_falls_back_to_session_without_user_id(
        env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    tools = _make_tools(monkeypatch)
    rbt.merge_draft(AGENT, content="没有 user_id 的桌面回复")

    out = asyncio.run(tools.reply_buffer_flush(
        channel="desktop", session_id=SESSION))
    assert "推送" in out, out
    rows = env.rows()
    assert len(rows) == 1
    assert rows[0]["target_ref"] == f"desktop:{SESSION}", (
        "缺少 user_id 时 target 必须回落到稳定的 session，而不是 '-'")


# ══════════════════════════════════════════════════════════════════════════
# ④ flag 缺省关闭：不写库、旧行为逐字不变
# ══════════════════════════════════════════════════════════════════════════


def test_flag_off_keeps_legacy_desktop_paths_without_db_writes(
        env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "0")
    content = "flag 关闭的桌面回复"

    first = asyncio.run(rbt._push_direct_response(
        channel="desktop", agent_hash=AGENT, content=content,
        session_id=SESSION,
    ))
    second = asyncio.run(rbt._push_direct_response(
        channel="desktop", agent_hash=AGENT, content=content,
        session_id=SESSION,
    ))
    assert first is True and second is True
    assert env.events() == ["chat_reply", "chat_event"] * 2, (
        "flag 关闭时逐字保持旧的「每次都推送」路径")
    assert env.count() == 0, "flag 关闭时不得写 reply_deliveries"

    tools = _make_tools(monkeypatch)
    rbt.merge_draft(AGENT, content="flag 关闭的桌面 flush")
    out = asyncio.run(tools.reply_buffer_flush(
        channel="desktop", user_id=7, session_id=SESSION))
    assert "推送" in out, out
    assert env.count() == 0, "flag 关闭时 flush 不得写 reply_deliveries"


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 账本不可用：退化直接推送（推送是主目的，不能被账本卡死）
# ══════════════════════════════════════════════════════════════════════════


def test_ledger_unavailable_still_pushes_desktop(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    with env.engine.begin() as conn:
        conn.execute(text("DROP TABLE reply_deliveries"))

    direct = asyncio.run(rbt._push_direct_response(
        channel="desktop", agent_hash=AGENT, content="账本坏了也要推",
        session_id=SESSION,
    ))
    assert direct is True, "缺表时仍必须直接推送"
    assert env.events() == ["chat_reply", "chat_event"]

    tools = _make_tools(monkeypatch)
    rbt.merge_draft(AGENT, content="账本坏了 flush 也要推")
    out = asyncio.run(tools.reply_buffer_flush(
        channel="desktop", user_id=7, session_id=SESSION))
    assert "推送" in out, out
    assert env.events() == ["chat_reply", "chat_event"] * 2, (
        "缺表时 flush 仍必须直接推送一次、且只推一次")
