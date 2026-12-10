r"""R10b commit1 —— 微信发送接投递账本（稳定 delivery_key，pending → 发送 → 终态）。

需求（方案 §6 R10b / §5.7 / R9 交接 §10.1）
------------------------------------------
1. 微信发送是**外部副作用**：DB 事务覆盖不了发送本身，所以不能照搬 R10a 的群聊
   单事务。正确形态是在发送边界传一个**稳定** ``delivery_key``，保持
   「``pending`` → 发送 → ``delivered`` / ``failed``」。
2. 现有调用方必须显式接线：
   * ``reply_buffer`` 的 ``_push_direct_response``（wechat 分支）；
   * ``scheduler_service`` 的 ``_do_send``。
   两者此前都没传 ``delivery_key``，因此微信级账本对真实流量不生效。
3. key 必须来自**稳定来源**（task_id / session_id / buffer 版本），不得随机生成：
   同一条逻辑投递在重试/重启后得到同一个 key，第二次被唯一索引抑制、不重复发送。
4. 发送失败先落 ``failed`` 再上抛（``_do_send`` 自己吞异常，但不影响 failed 已落）；
   ``failed`` 可以重试，``delivered`` 不得再发。
5. 账本不可用（缺表 / 库挂）**仍退化直接发送**：外部发送是主目的，不能被账本卡死。
6. flag 缺省关闭（复用 ``FECLAW_REPLY_DELIVERY``）；关闭时不写库、旧行为逐字不变。

边界（明确未验证，不得当成已完成）
--------------------------------
* 真实微信 SDK / 真实 openid / 真实幂等窗口未验证：测试只把「外部发送」替换成
  探针函数（``_send_single_message``），账本与状态机走真实 SQLite。
* MySQL 唯一约束/行锁/多 worker 未验证。
* **不 mock 被测对象**（``_do_send`` / ``_push_direct_response`` / 账本 / 状态机）；
  只替换外部传输与 DB 会话工厂。
"""

import asyncio
import os
import sys
from datetime import datetime
from types import SimpleNamespace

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
WX_TASK = "wx-openid-task"
WX_FLUSH = "wx-openid-flush"
WX_PUSH = "wx-openid-push"


# ══════════════════════════════════════════════════════════════════════════
# 夹具：临时 SQLite + 模块级 SessionLocal 指向它（§A.7：不制造两库分裂）
# ══════════════════════════════════════════════════════════════════════════


class _WechatProbe:
    """外部发送探针：只替换微信 SDK，不碰账本 / 状态机 / ``send_message``。"""

    def __init__(self):
        self.sent = []
        self.behavior = "ok"  # ok | false | raise
        self.binding = SimpleNamespace(ilink_user_id=WX_TASK)

    def get_binding_by_user(self, user_id, agent_hash=None):
        return self.binding

    async def send_single(self, to_user_id, text, context_token=None,
                          base_info=None, agent_hash=None):
        self.sent.append({"to": to_user_id, "text": text,
                          "agent_hash": agent_hash})
        if self.behavior == "raise":
            raise RuntimeError("wechat transport exploded")
        if self.behavior == "false":
            return False
        return True


class _Env:
    def __init__(self, engine, SessionFactory, probe):
        self.engine = engine
        self.SessionFactory = SessionFactory
        self.wechat = probe

    def rows(self):
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(text(
                "SELECT * FROM reply_deliveries ORDER BY created_at, idempotency_key"
            )).mappings()]

    def count(self):
        return len(self.rows())

    def make_task(self, *, content="喝水", task_type="reminder",
                  user_id="1", status="pending"):
        from models.database import ScheduledTask

        db = self.SessionFactory()
        try:
            task = ScheduledTask(
                user_id=user_id,
                agent_hash=AGENT,
                task_type=task_type,
                content=content,
                scheduled_at=datetime(2026, 12, 6, 12, 0, 0),
                status=status,
                pre_status="pending",
            )
            db.add(task)
            db.commit()
            db.refresh(task)
            return task.id
        finally:
            db.close()

    def task_status(self, task_id):
        from models.database import ScheduledTask

        db = self.SessionFactory()
        try:
            task = db.query(ScheduledTask).filter(
                ScheduledTask.id == task_id).one()
            return task.status
        finally:
            db.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r10b_wechat.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False,
                                  bind=engine)

    import models.database as models_db

    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)

    from services import scheduler_service as sched
    from services import wechat_service as wxs_mod
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setattr(sched, "SessionLocal", SessionFactory)
    monkeypatch.setattr(rbt, "SessionLocal", SessionFactory)

    probe = _WechatProbe()
    svc = wxs_mod.wechat_service
    monkeypatch.setattr(svc, "_send_single_message", probe.send_single)
    monkeypatch.setattr(svc, "get_binding_by_user", probe.get_binding_by_user)

    e = _Env(engine, SessionFactory, probe)
    try:
        yield e
    finally:
        engine.dispose()


def _digest(text_value: str) -> str:
    return canonical_payload_digest(text_value, None)


# ══════════════════════════════════════════════════════════════════════════
# ① scheduler `_do_send`：稳定 task 键 + 同键不重复发送
# ══════════════════════════════════════════════════════════════════════════


def test_do_send_uses_stable_task_key_and_sends_only_once(env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    task_id = env.make_task(content="喝水")

    sched._do_send(task_id)
    assert len(env.wechat.sent) == 1, "第一次必须真的发送"
    rows = env.rows()
    assert len(rows) == 1
    row = rows[0]
    sent_text = env.wechat.sent[0]["text"]
    assert sent_text == "⏰ 喝水"

    expected_key = derive_delivery_key(
        channel="wechat",
        target_ref=f"wechat:{WX_TASK}",
        payload_digest=_digest(sent_text),
        source_ref=f"task:{task_id}",
    )
    assert row["idempotency_key"] == expected_key, (
        "key 必须由稳定的 task 来源派生，不能是随机 uuid")
    assert row["state"] == "delivered" and row["delivered_at"] is not None
    assert env.task_status(task_id) == "done"

    # 同一 task 再来一次（重试 / 重放窗口）：微信级账本抑制，不再调用 SDK
    sched._do_send(task_id)
    assert len(env.wechat.sent) == 1, "同 delivery key 第二次不得重复发送"
    assert env.count() == 1, "重试复用同一 delivery 行"


def test_do_send_failure_lands_failed_not_delivered_and_can_retry(
        env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    task_id = env.make_task(content="吃早饭")
    env.wechat.behavior = "raise"

    sched._do_send(task_id)
    assert len(env.wechat.sent) == 1
    rows = env.rows()
    assert [r["state"] for r in rows] == ["failed"]
    assert rows[0]["delivered_at"] is None, "失败不得标记 delivered"
    assert rows[0]["error_code"] == "RuntimeError"
    assert env.task_status(task_id) == "pending", "失败不标任务完成，允许重试"

    # 重试：同一 key 命中 failed ⇒ should_send=True，允许再发一次
    env.wechat.behavior = "ok"
    sched._do_send(task_id)
    assert len(env.wechat.sent) == 2
    rows = env.rows()
    assert len(rows) == 1, "重试复用同一 delivery 行"
    assert rows[0]["state"] == "delivered"
    assert env.task_status(task_id) == "done"


def test_do_send_without_wechat_binding_keeps_legacy_and_writes_no_delivery(
        env, monkeypatch):
    from services import scheduler_service as sched

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    task_id = env.make_task(content="没有绑定")
    env.wechat.binding = None

    sched._do_send(task_id)
    assert env.wechat.sent == [], "无绑定时不会调用微信发送"
    assert env.count() == 0, "没有外部发送就不该写投递账本"
    assert env.task_status(task_id) == "done", "旧路径：无绑定仍标记完成"


# ══════════════════════════════════════════════════════════════════════════
# ② reply_buffer wechat：flush 与发送边界共享同一稳定键（不双记）
# ══════════════════════════════════════════════════════════════════════════


def _buffer_row(env, agent_hash):
    from models.agent_buffer import AgentBuffer

    db = env.SessionFactory()
    try:
        return db.query(AgentBuffer).filter(
            AgentBuffer.agent_hash == agent_hash).one()
    finally:
        db.close()


def _restore_buffer(env, agent_hash, content):
    """恢复同一草稿内容且不 bump version（模拟同一次投递的重试窗口）。"""
    from models.agent_buffer import AgentBuffer

    db = env.SessionFactory()
    try:
        row = db.query(AgentBuffer).filter(
            AgentBuffer.agent_hash == agent_hash).one()
        row.content = content
        row.attachments = []
        db.commit()
        return row.version
    finally:
        db.close()


def test_flush_wechat_single_delivery_row_and_stable_key(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")

    class _Tools(rbt.ReplyBufferToolsMixin):
        def __init__(self):
            self.agent_hash = AGENT

    tools = _Tools()
    content = "微信 flush 回复"
    rbt.merge_draft(AGENT, content=content)
    version = _buffer_row(env, AGENT).version

    out = asyncio.run(tools.reply_buffer_flush(
        channel="wechat", to_user_id=WX_FLUSH))
    assert "推送" in out, out
    assert len(env.wechat.sent) == 1
    assert env.wechat.sent[0]["to"] == WX_FLUSH
    assert env.wechat.sent[0]["text"] == content

    rows = env.rows()
    assert len(rows) == 1, (
        "flush 边界与微信发送边界必须共享同一幂等键，否则一条消息两条账")
    row = rows[0]
    assert row["channel"] == "wechat"
    assert row["target_ref"] == f"wechat:{WX_FLUSH}"
    assert row["state"] == "delivered" and row["delivered_at"] is not None
    expected_key = derive_delivery_key(
        channel="wechat",
        target_ref=f"wechat:{WX_FLUSH}",
        payload_digest=_digest(content),
        source_ref=f"buf:{AGENT}:v{version}",
    )
    assert row["idempotency_key"] == expected_key, (
        "flush 的微信 key 必须来自 buffer 版本而不是随机值")

    # 同一草稿（同 version、同内容）再次 flush：幂等命中，不再发送、不新增行
    _restore_buffer(env, AGENT, content)
    again = asyncio.run(tools.reply_buffer_flush(
        channel="wechat", to_user_id=WX_FLUSH))
    assert "此前已投递" in again, again
    assert len(env.wechat.sent) == 1
    assert env.count() == 1


def test_push_direct_response_wechat_derives_stable_key_from_session(
        env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    content = "私聊冒号回复"

    first = asyncio.run(rbt._push_direct_response(
        channel="wechat", agent_hash=AGENT, content=content,
        to_user_id=WX_PUSH, session_id="sess-9",
    ))
    second = asyncio.run(rbt._push_direct_response(
        channel="wechat", agent_hash=AGENT, content=content,
        to_user_id=WX_PUSH, session_id="sess-9",
    ))
    assert first is True and second is True
    assert len(env.wechat.sent) == 1, "同 key 第二次不得重复发送"
    rows = env.rows()
    assert len(rows) == 1
    expected_key = derive_delivery_key(
        channel="wechat",
        target_ref=f"wechat:{WX_PUSH}",
        payload_digest=_digest(content),
        source_ref="session:sess-9",
    )
    assert rows[0]["idempotency_key"] == expected_key
    assert rows[0]["state"] == "delivered"


def test_push_direct_response_wechat_failure_is_failed_not_delivered(
        env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    env.wechat.behavior = "raise"

    ok = asyncio.run(rbt._push_direct_response(
        channel="wechat", agent_hash=AGENT, content="发不出去的私聊",
        to_user_id=WX_PUSH, session_id="sess-fail",
    ))
    assert ok is False, "推送失败返回 False（绝不把异常抛给 LLM）"
    rows = env.rows()
    assert [r["state"] for r in rows] == ["failed"]
    assert rows[0]["delivered_at"] is None
    assert rows[0]["error_code"] == "RuntimeError"


# ══════════════════════════════════════════════════════════════════════════
# ③ flag 缺省关闭：不写库、旧行为逐字不变
# ══════════════════════════════════════════════════════════════════════════


def test_flag_off_keeps_legacy_wechat_paths_without_db_writes(
        env, monkeypatch):
    from services import scheduler_service as sched
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "0")
    task_id = env.make_task(content="flag 关闭")

    sched._do_send(task_id)
    assert len(env.wechat.sent) == 1
    assert env.count() == 0, "flag 关闭时 _do_send 不得写 reply_deliveries"
    assert env.task_status(task_id) == "done"

    class _Tools(rbt.ReplyBufferToolsMixin):
        def __init__(self):
            self.agent_hash = AGENT

    tools = _Tools()
    rbt.merge_draft(AGENT, content="flag 关闭的 flush")
    out = asyncio.run(tools.reply_buffer_flush(
        channel="wechat", to_user_id=WX_FLUSH))
    assert "推送" in out, out
    assert len(env.wechat.sent) == 2
    assert env.count() == 0, "flag 关闭时 flush 不得写 reply_deliveries"


# ══════════════════════════════════════════════════════════════════════════
# ④ 账本不可用：退化直接发送（外部发送是主目的，不能被账本卡死）
# ══════════════════════════════════════════════════════════════════════════


def test_ledger_unavailable_still_sends_directly(env, monkeypatch):
    from services import scheduler_service as sched
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    with env.engine.begin() as conn:
        conn.execute(text("DROP TABLE reply_deliveries"))

    task_id = env.make_task(content="账本坏了也要发")
    sched._do_send(task_id)
    assert len(env.wechat.sent) == 1, "缺表时仍必须直接发送"
    assert env.task_status(task_id) == "done"

    class _Tools(rbt.ReplyBufferToolsMixin):
        def __init__(self):
            self.agent_hash = AGENT

    tools = _Tools()
    rbt.merge_draft(AGENT, content="账本坏了 flush 也要发")
    out = asyncio.run(tools.reply_buffer_flush(
        channel="wechat", to_user_id=WX_FLUSH))
    assert "推送" in out, out
    assert len(env.wechat.sent) == 2, "缺表时 flush 仍必须直接发送一次"
