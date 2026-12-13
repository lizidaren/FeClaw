r"""R8b commit3 —— IM 渠道的 durable 接受 + 回链 IRQ「先持久化再唤醒」。

需求（方案 R8 第 1 条 / 交接点）
--------------------------------
* IM 分支（当前 ``use_message_store=False``）在 dispatch 之前先 ``accept_run``：
  先有持久 run，再写消息/投递 IRQ；同 ``client_request_id`` 幂等（第二次不重复
  写用户消息、不重复投递）；同 ID 异 payload 在流内以 error + 终止 DONE 结束。
* ``reply_buffer_tools`` 的群内回链派发改为「先写持久化通知，再唤醒本进程」：
  同 (群, 内容摘要, 目标 Agent) 的重复回链只唤醒一次。
* 缺省（flag 关闭 / 无 client_request_id）**逐字走旧路径**：不建 run、不写通知。

边界（明确未做，不得当成已完成）
-------------------------------
* 启用 IM durable accept 前必须由 R9 提供 run 的 claim/finish（WorkLoop 或 Runner）；
  本 commit 只做「接受 + 去重 + 投递」，不伪造执行者、不写终态，否则 run 会停在
  queued。路由把 ``request.client_request_id`` 传下来也属于 R9（routers/ 禁改）。
* 只给 SQLite 唯一键 + 单进程证据；MySQL/真并发/真实微信·群·IM 属未验证层。
"""

import asyncio
import json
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
from models.agent_profile import AgentProfile  # noqa: E402
from models.group import GroupMember  # noqa: E402
from services.interrupt_controller import (  # noqa: E402
    DURABLE_IRQ_FLAG_ENV,
    DurableInterruptLog,
    InterruptController,
    WorkSessionManager,
)
from services.web_channel_service import (  # noqa: E402
    IM_DURABLE_ACCEPT_ENV,
    ImAcceptConflict,
    WebChannelService,
    im_durable_accept_enabled,
)

pytestmark = pytest.mark.unit

SENDER = "im000001"
TARGET = "im000002"
GROUP_ID = "g-r8b"


# ══════════════════════════════════════════════════════════════════════════
# 夹具：临时 SQLite + 模块级 SessionLocal 指向它（§A.7）+ 两个 IM Agent
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r8b_im.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    import models.database as models_db

    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)

    db = SessionFactory()
    try:
        for agent_hash in (SENDER, TARGET):
            db.add(AgentProfile(
                user_id=7, hash=agent_hash, totp_secret="SECRET",
                name=f"agent-{agent_hash}", agent_mode="im", status="initialized",
            ))
        db.add(GroupMember(group_id=GROUP_ID, agent_hash=SENDER))
        db.add(GroupMember(group_id=GROUP_ID, agent_hash=TARGET))
        db.commit()
    finally:
        db.close()

    class _Env:
        def __init__(self):
            self.engine = engine
            self.SessionFactory = SessionFactory
            self.log = DurableInterruptLog(SessionFactory)

        def count(self, table):
            with engine.connect() as conn:
                return conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()

        def session_messages(self):
            with engine.connect() as conn:
                raw = conn.execute(text(
                    "SELECT messages FROM conversation_sessions LIMIT 1")).scalar()
            return json.loads(raw or "[]")

    e = _Env()
    try:
        yield e
    finally:
        WorkSessionManager.instance().close(SENDER)
        WorkSessionManager.instance().close(TARGET)
        engine.dispose()


def _controller(env, *, with_ws_for=None):
    """新建 controller（不碰单例），可选预建 WorkSession 避免 create_task。"""
    controller = InterruptController(durable_log=DurableInterruptLog(env.SessionFactory))
    if with_ws_for:
        controller._ws_manager.get_or_create(with_ws_for)
    return controller


def _svc(env, agent_hash=SENDER):
    return WebChannelService(
        env.SessionFactory(), user_id=7, agent_hash=agent_hash, channel="group",
    )


async def _collect(agen):
    return [chunk async for chunk in agen]


# ══════════════════════════════════════════════════════════════════════════
# ① IM 接受：先落 run、再写消息/投递；同 client_request_id 幂等
# ══════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_im_durable_accept_dedups_same_client_request_id(env, monkeypatch):
    monkeypatch.setenv(IM_DURABLE_ACCEPT_ENV, "1")
    controller = _controller(env, with_ws_for=SENDER)
    monkeypatch.setattr(InterruptController, "_instance", controller)
    svc = _svc(env)

    first = await _collect(svc._im_chat_stream(
        "你好", "group", client_request_id="im-req-1"))
    assert env.count("agent_runs") == 1, "dispatch 前必须先有持久 run"
    assert env.count("tool_invocations") == 0
    assert len(controller._ws_manager.get(SENDER).interrupt_queue) == 1
    assert env.count("interrupt_records") == 0, "durable IRQ flag 关闭时不写通知表"

    with env.engine.connect() as conn:
        run_id = conn.execute(text("SELECT run_id FROM agent_runs")).scalar()
        state = conn.execute(text("SELECT state FROM agent_runs")).scalar()
    assert state == "queued"
    assert run_id in first[0], "queued SSE 必须告诉客户端 run_id（可重试查询）"
    assert len(env.session_messages()) == 1, "只写一条用户消息"

    irq = controller._ws_manager.get(SENDER).interrupt_queue[0]
    assert irq.payload.get("run_id") == run_id, "IRQ 来源 = durable 接受的 run"

    # 同 ID 同 payload：不重复建 run、不重复写消息、不重复投递
    second = await _collect(svc._im_chat_stream(
        "你好", "group", client_request_id="im-req-1"))
    assert env.count("agent_runs") == 1
    assert len(env.session_messages()) == 1
    assert len(controller._ws_manager.get(SENDER).interrupt_queue) == 1
    assert "deduplicated" in second[0] and run_id in second[0]


@pytest.mark.asyncio
async def test_im_durable_accept_conflict_emits_error_then_done(env, monkeypatch):
    monkeypatch.setenv(IM_DURABLE_ACCEPT_ENV, "1")
    controller = _controller(env, with_ws_for=SENDER)
    monkeypatch.setattr(InterruptController, "_instance", controller)
    svc = _svc(env)

    await _collect(svc._im_chat_stream("第一版", "group",
                                       client_request_id="im-req-2"))
    chunks = await _collect(svc._im_chat_stream(
        "第二版", "group", client_request_id="im-req-2"))

    assert len(env.session_messages()) == 1, "冲突请求不得写第二条用户消息"
    assert len(controller._ws_manager.get(SENDER).interrupt_queue) == 1
    text_all = "".join(chunks)
    assert "event: error" in text_all and "REQUEST_CONFLICT" in text_all
    assert text_all.count("event: done") == 1, "恰好一个终止 DONE"
    assert "client_request_id_conflict" in text_all


@pytest.mark.asyncio
async def test_im_path_without_flag_or_id_keeps_old_behavior(env, monkeypatch):
    # flag 关闭：即使给了 client_request_id 也不建 run
    monkeypatch.setenv(IM_DURABLE_ACCEPT_ENV, "0")
    assert im_durable_accept_enabled() is False
    controller = _controller(env, with_ws_for=SENDER)
    monkeypatch.setattr(InterruptController, "_instance", controller)
    svc = _svc(env)

    await _collect(svc._im_chat_stream("hi", "group",
                                       client_request_id="im-req-3"))
    assert env.count("agent_runs") == 0
    assert len(controller._ws_manager.get(SENDER).interrupt_queue) == 1

    # flag 打开但没有 client_request_id：不建 run（仍走旧路径）
    monkeypatch.setenv(IM_DURABLE_ACCEPT_ENV, "1")
    svc2 = _svc(env)
    await _collect(svc2._im_chat_stream("hi again", "group"))
    assert env.count("agent_runs") == 0
    assert len(controller._ws_manager.get(SENDER).interrupt_queue) == 2


# ══════════════════════════════════════════════════════════════════════════
# ② chat_stream 的 IM 分支（use_message_store=False）同样先接受再 dispatch
# ══════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_chat_stream_im_branch_accepts_before_dispatch(env, monkeypatch):
    monkeypatch.setenv(IM_DURABLE_ACCEPT_ENV, "1")
    controller = _controller(env, with_ws_for=SENDER)
    monkeypatch.setattr(InterruptController, "_instance", controller)
    svc = _svc(env)

    chunks = await _collect(svc.chat_stream(
        "hello", channel="group",
        accepted={"client_request_id": "im-req-4", "run_id": None,
                  "state": "queued", "session_id": None},
    ))
    assert env.count("agent_runs") == 1
    with env.engine.connect() as conn:
        run_id = conn.execute(text("SELECT run_id FROM agent_runs")).scalar()
    assert any(run_id in chunk for chunk in chunks)
    queue = controller._ws_manager.get(SENDER).interrupt_queue
    assert len(queue) == 1 and queue[0].payload.get("run_id") == run_id


# ══════════════════════════════════════════════════════════════════════════
# ③ reply_buffer 回链：先写持久化通知，再唤醒本进程；重复回链只唤醒一次
# ══════════════════════════════════════════════════════════════════════════


class _ProbeController:
    """只观测 dispatch 时刻的 DB 状态（不真正入队），用于证明写入先于唤醒。"""

    def __init__(self, log):
        self.log = log
        self.seen = []

    def dispatch(self, interrupt):
        row = self.log.get(getattr(interrupt, "record_id", None))
        self.seen.append({
            "record_id": getattr(interrupt, "record_id", None),
            "status": row["status"] if row else None,
            "agent": interrupt.agent_hash,
        })


@pytest.mark.asyncio
async def test_re_dispatch_persists_before_waking_process(env, monkeypatch):
    monkeypatch.setenv(DURABLE_IRQ_FLAG_ENV, "1")
    from services.tools.reply_buffer_tools import _do_re_dispatch

    probe = _ProbeController(env.log)
    monkeypatch.setattr(InterruptController, "_instance", probe)

    await _do_re_dispatch(SENDER, GROUP_ID, "同一段回链内容")

    assert len(probe.seen) == 1, "回链应唤醒目标 IM Agent 一次"
    assert probe.seen[0]["agent"] == TARGET
    assert probe.seen[0]["record_id"], "唤醒前必须已有持久化通知"
    assert probe.seen[0]["status"] == "pending", (
        "dispatch（唤醒本进程）发生时记录必须已落库且仍是 pending")
    assert env.count("interrupt_records") == 1
    row = env.log.list_unconsumed(agent_hash=TARGET)[0]
    assert row["source"] == "reply_buffer"
    assert row["dedup_key"].startswith("redispatch:")


@pytest.mark.asyncio
async def test_re_dispatch_duplicate_content_wakes_only_once(env, monkeypatch):
    monkeypatch.setenv(DURABLE_IRQ_FLAG_ENV, "1")
    controller = _controller(env, with_ws_for=TARGET)
    monkeypatch.setattr(InterruptController, "_instance", controller)
    from services.tools.reply_buffer_tools import _do_re_dispatch

    await _do_re_dispatch(SENDER, GROUP_ID, "重复的回链内容")
    await _do_re_dispatch(SENDER, GROUP_ID, "重复的回链内容")

    queue = controller._ws_manager.get(TARGET).interrupt_queue
    assert len(queue) == 1, "同一 (群, 内容, 目标) 的重复回链只唤醒一次"
    assert env.count("interrupt_records") == 1
    row = DurableInterruptLog(env.SessionFactory).list_unconsumed(agent_hash=TARGET)[0]
    assert row["status"] == "delivered"
    assert row["run_id"] is None

    # 不同内容 ⇒ 另一条通知（不是重复）
    await _do_re_dispatch(SENDER, GROUP_ID, "换一段内容")
    assert len(controller._ws_manager.get(TARGET).interrupt_queue) == 2
    assert env.count("interrupt_records") == 2


@pytest.mark.asyncio
async def test_re_dispatch_flag_off_keeps_old_path(env, monkeypatch):
    monkeypatch.setenv(DURABLE_IRQ_FLAG_ENV, "0")
    controller = _controller(env, with_ws_for=TARGET)
    monkeypatch.setattr(InterruptController, "_instance", controller)
    from services.tools.reply_buffer_tools import _do_re_dispatch

    await _do_re_dispatch(SENDER, GROUP_ID, "旧路径内容")
    await _do_re_dispatch(SENDER, GROUP_ID, "旧路径内容")

    assert len(controller._ws_manager.get(TARGET).interrupt_queue) == 2
    assert env.count("interrupt_records") == 0
