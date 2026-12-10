r"""R10a commit2 —— 群聊发送单事务（pending → GroupMessage → 消费 buffer → delivered）。

背景（R9 交接「未验证/欠账」第 3 条）
------------------------------------
R9 的群聊发送仍是三个事务：``reply_deliveries`` pending（dispatch_once）→
``group_service.on_message`` 写 ``GroupMessage``（自己 commit）→ delivered。
崩溃窗口只能靠 ``list_pending()`` 事后发现，无法宣称「同事务」。本文件锁定
R10a 的合并：

1. ``GroupDispatchService.on_message`` 接受**外部 session**：只 add + flush，
   不 commit/不 close/不在事务内分发成员（调用方提交后再分发）。
2. flag（``FECLAW_GROUP_SEND_SINGLE_TX`` + ``FECLAW_REPLY_DELIVERY``，缺省关闭）
   开启时，flush 的 group 分支把「delivery pending → GroupMessage → 条件消费
   buffer → delivered」放进**同一事务**；任一步失败整笔回滚，不留半条。
3. ``run_id`` 取自 R6 的 ``current_budget_ledger().run_id``（不新建第二套上下文），
   写进 delivery 的 ``run_id`` 与幂等键；无 run 上下文时保持旧行为。
4. 默认（flag 关闭）逐字走旧路径：``_dispatch_flush`` + 各自事务。

未验证层（不得当成已验证）
--------------------------
* MySQL 行锁/真并发、多 worker 同时 flush、真实群聊/微信发送未跑；
* 本文件的并发证据只有 SQLite 条件 UPDATE + 单进程顺序。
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

from models.agent_buffer import AgentBuffer  # noqa: E402
from models.orm import Base, load_all_models  # noqa: E402

pytestmark = pytest.mark.unit


# ══════════════════════════════════════════════════════════════════════════
# 环境：独立临时 SQLite；把三层 SessionLocal 绑定都指向它（§A.7 同一手法）
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r10a_group.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    import models.database as models_db

    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)

    from services import group_service as gs
    from services.tools import reply_buffer_tools as rbt

    # 这两个模块在 import 时绑定了模块级 SessionLocal；与 §A.7 的 real_db
    # 同一手法，把当前绑定也指向本测试的临时库，避免读写分裂。
    monkeypatch.setattr(gs, "SessionLocal", SessionFactory)
    monkeypatch.setattr(rbt, "SessionLocal", SessionFactory)

    # 显式开启两个 flag（缺省关闭 = 旧行为；本文件只测开启后的单事务路径）
    monkeypatch.setenv("FECLAW_REPLY_DELIVERY", "1")
    monkeypatch.setenv("FECLAW_GROUP_SEND_SINGLE_TX", "1")

    # flush 成功后会异步回链；测试里不投递 IRQ（否则会在测试结束后才跑）
    monkeypatch.setattr(rbt, "_trigger_re_dispatch", lambda *a, **k: None)

    class _Env:
        def __init__(self):
            self.engine = engine
            self.SessionFactory = SessionFactory

        def scalar(self, sql, params=None):
            with engine.connect() as conn:
                return conn.execute(text(sql), params or {}).scalar()

        def group_message_count(self):
            return self.scalar("SELECT COUNT(*) FROM group_messages")

        def delivery_rows(self):
            with engine.connect() as conn:
                return conn.execute(
                    text("SELECT * FROM reply_deliveries ORDER BY created_at")
                ).mappings().all()

        def buffer_row(self, agent_hash):
            with engine.connect() as conn:
                return conn.execute(
                    text("SELECT * FROM agent_buffers WHERE agent_hash = :a"),
                    {"a": agent_hash},
                ).mappings().fetchone()

    e = _Env()
    try:
        yield e
    finally:
        engine.dispose()


def _seed_buffer(rbt, agent_hash: str, content: str = "群里要说的话") -> int:
    row = rbt.merge_draft(agent_hash, content=content)
    return int(row.version)


# ══════════════════════════════════════════════════════════════════════════
# ① on_message 接受外部 session：不 commit、不 close、不自行分发
# ══════════════════════════════════════════════════════════════════════════


def test_on_message_with_external_session_defers_commit(env):
    from services.group_service import GroupDispatchService

    svc = GroupDispatchService()
    db = env.SessionFactory()
    try:
        msg_id = asyncio.run(svc.on_message(
            group_id="g-ext",
            sender_type="agent",
            sender_hash="ag000001",
            content="同事务消息",
            session=db,
            run_id="run-ext",
            dispatch=False,
        ))
        assert msg_id
        # 尚未 commit：另一个连接看不到这条 GroupMessage
        assert env.group_message_count() == 0

        db.rollback()
        assert env.group_message_count() == 0, "外部 session 回滚后不得留下消息"

        # 同一个外部 session 正常提交后才可见
        asyncio.run(svc.on_message(
            group_id="g-ext",
            sender_type="agent",
            sender_hash="ag000001",
            content="同事务消息",
            session=db,
            dispatch=False,
        ))
        db.commit()
        assert env.group_message_count() == 1
    finally:
        db.close()


# ══════════════════════════════════════════════════════════════════════════
# ② 成功：一条 GroupMessage + 一条 delivered；草稿被消费；run_id 落地
# ══════════════════════════════════════════════════════════════════════════


def test_group_single_tx_success_writes_one_message_and_one_delivered(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    version = _seed_buffer(rbt, "ag000101", "单事务成功")

    delivery = asyncio.run(rbt._flush_group_single_transaction(
        agent_hash="ag000101",
        group_id="g-ok",
        content="单事务成功",
        attachments=[],
        buffer_version=version,
        run_id="run-ok",
        source_ref=f"buf:ag000101:v{version}",
        payload_meta={"group_id": "g-ok", "agent_hash": "ag000101"},
    ))

    assert delivery["enabled"] is True
    assert delivery["sent"] is True
    assert delivery["state"] == "delivered"
    assert delivery["msg_id"]

    assert env.group_message_count() == 1
    rows = env.delivery_rows()
    assert len(rows) == 1
    assert rows[0]["state"] == "delivered"
    assert rows[0]["run_id"] == "run-ok"
    assert rows[0]["channel"] == "group"
    assert rows[0]["target_ref"] == "group:g-ok"
    assert "run-ok" in rows[0]["idempotency_key"]

    # 草稿被消费（内容清空、行保留），版本不变（与 _clear_buffer 语义一致）
    row = env.buffer_row("ag000101")
    assert row["content"] == ""
    assert row["version"] == version


# ══════════════════════════════════════════════════════════════════════════
# ③ 失败：整笔回滚 —— GroupMessage 与 delivery 都不留
# ══════════════════════════════════════════════════════════════════════════


def test_group_single_tx_rolls_back_message_and_delivery_on_failure(env):
    from services.tools import reply_buffer_tools as rbt

    _seed_buffer(rbt, "ag000102", "草稿不能被并发清掉")

    # 模拟 flush 期间另一个写者推进了草稿版本：条件消费命中 0 行 ⇒ 整笔回滚
    with pytest.raises(rbt.BufferVersionChanged):
        asyncio.run(rbt._flush_group_single_transaction(
            agent_hash="ag000102",
            group_id="g-rollback",
            content="草稿不能被并发清掉",
            attachments=[],
            buffer_version=999,
            run_id="run-rollback",
            source_ref="buf:ag000102:v999",
            payload_meta={"group_id": "g-rollback"},
        ))

    assert env.group_message_count() == 0, "回滚后不得留下 GroupMessage"
    assert env.delivery_rows() == [], "回滚后不得留下 pending/delivered 记录"
    row = env.buffer_row("ag000102")
    assert row["content"] == "草稿不能被并发清掉", "回滚后草稿内容不变"
    assert row["version"] == 1


def test_group_single_tx_rolls_back_when_delivery_finalize_fails(env, monkeypatch):
    from services.reply_delivery import ReplyDeliveryStore
    from services.tools import reply_buffer_tools as rbt

    _seed_buffer(rbt, "ag000103", "终态写入失败")

    def _boom(self, session, delivery_id, **_kwargs):
        raise RuntimeError("delivered write failed")

    monkeypatch.setattr(ReplyDeliveryStore, "mark_delivered_in_session", _boom)

    with pytest.raises(RuntimeError):
        asyncio.run(rbt._flush_group_single_transaction(
            agent_hash="ag000103",
            group_id="g-rollback-2",
            content="终态写入失败",
            attachments=[],
            buffer_version=1,
            run_id="run-rollback-2",
            source_ref="buf:ag000103:v1",
        ))

    assert env.group_message_count() == 0
    assert env.delivery_rows() == []
    assert env.buffer_row("ag000103")["content"] == "终态写入失败"


# ══════════════════════════════════════════════════════════════════════════
# ④ 同 buffer 重放不重复发（幂等键命中）
# ══════════════════════════════════════════════════════════════════════════


def test_group_single_tx_replay_same_buffer_does_not_send_twice(env):
    from services.tools import reply_buffer_tools as rbt

    version = _seed_buffer(rbt, "ag000104", "只发一次")
    kwargs = dict(
        agent_hash="ag000104",
        group_id="g-replay",
        content="只发一次",
        attachments=[],
        buffer_version=version,
        run_id="run-replay",
        source_ref=f"buf:ag000104:v{version}",
        payload_meta={"group_id": "g-replay"},
    )
    first = asyncio.run(rbt._flush_group_single_transaction(**kwargs))
    second = asyncio.run(rbt._flush_group_single_transaction(**kwargs))

    assert first["sent"] is True and first["deduplicated"] is False
    assert second["sent"] is False and second["deduplicated"] is True
    assert env.group_message_count() == 1, "重放不得再写一条 GroupMessage"
    rows = env.delivery_rows()
    assert len(rows) == 1
    assert rows[0]["state"] == "delivered"


# ══════════════════════════════════════════════════════════════════════════
# ⑤ run_id 来源：R6 的 current_budget_ledger().run_id（不是第二套上下文）
# ══════════════════════════════════════════════════════════════════════════


def test_flush_takes_run_id_from_r6_budget_ledger_contextvar(env, monkeypatch):
    from services.execution_policy import (
        RunBudgetLedger,
        reset_current_budget_ledger,
        set_current_budget_ledger,
    )
    from services.tools import reply_buffer_tools as rbt

    _seed_buffer(rbt, "ag000105", "带 run 上下文")

    class _Tools(rbt.ReplyBufferToolsMixin):
        def __init__(self):
            self.agent_hash = "ag000105"

    tools = _Tools()
    ledger = RunBudgetLedger(run_id="run-r10a")
    token = set_current_budget_ledger(ledger)
    try:
        assert rbt._current_run_id() == "run-r10a"
        answer = asyncio.run(tools.reply_buffer_flush(channel="group", group_id="g-run"))
    finally:
        reset_current_budget_ledger(token)

    assert answer.startswith("✅"), answer
    rows = env.delivery_rows()
    assert len(rows) == 1
    assert rows[0]["run_id"] == "run-r10a"
    # 幂等键的 origin 段使用 run_id（无 run 时才回落到 source_ref）
    assert ":run-r10a:" in rows[0]["idempotency_key"]


def test_single_tx_without_run_context_keeps_source_ref_origin(env):
    from services.tools import reply_buffer_tools as rbt

    version = _seed_buffer(rbt, "ag000106", "无 run 上下文")
    assert rbt._current_run_id() is None
    delivery = asyncio.run(rbt._flush_group_single_transaction(
        agent_hash="ag000106",
        group_id="g-norun",
        content="无 run 上下文",
        attachments=[],
        buffer_version=version,
        run_id=None,
        source_ref=f"buf:ag000106:v{version}",
    ))
    assert delivery["sent"] is True

    rows = env.delivery_rows()
    assert len(rows) == 1
    assert rows[0]["run_id"] is None
    assert f":buf:ag000106:v{version}:" in rows[0]["idempotency_key"]


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 成员分发在提交之后（LLM/IRQ 不占写事务）；且解析到 B4 的同一单例
# ══════════════════════════════════════════════════════════════════════════


def test_member_dispatch_happens_after_commit_on_runtime_singleton(env, monkeypatch):
    import app_runtime
    from services import group_service as gs
    from services.tools import reply_buffer_tools as rbt

    singleton = app_runtime.resolve_group_dispatch_service()
    assert singleton is gs.group_dispatch_service, "B4：必须解析到同一个模块级单例"

    _seed_buffer(rbt, "ag000107", "提交后再分发")
    seen = {}

    original = gs.group_dispatch_service._dispatch_after_message

    async def _spy(group_id, sender_hash):
        # 分发发生时消息必须已经 commit 可见（同一连接看不到未提交数据）
        seen["group_id"] = group_id
        seen["sender_hash"] = sender_hash
        seen["visible_at_dispatch"] = env.group_message_count()
        return await original(group_id, sender_hash)

    monkeypatch.setattr(gs.group_dispatch_service, "_dispatch_after_message", _spy)

    asyncio.run(rbt._flush_group_single_transaction(
        agent_hash="ag000107",
        group_id="g-after-commit",
        content="提交后再分发",
        attachments=[],
        buffer_version=1,
        run_id=None,
        source_ref="buf:ag000107:v1",
    ))

    assert seen["group_id"] == "g-after-commit"
    assert seen["sender_hash"] == "ag000107"
    assert seen["visible_at_dispatch"] == 1, "成员分发必须在 commit 之后"


# ══════════════════════════════════════════════════════════════════════════
# ⑦ flag 缺省关闭 = 旧路径逐字不变
# ══════════════════════════════════════════════════════════════════════════


def test_single_tx_flag_truth_table(monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.delenv("FECLAW_GROUP_SEND_SINGLE_TX", raising=False)
    monkeypatch.delenv("FECLAW_REPLY_DELIVERY", raising=False)
    assert rbt.group_send_single_tx_enabled({}) is False
    assert rbt._group_single_tx_enabled() is False

    monkeypatch.setenv("FECLAW_GROUP_SEND_SINGLE_TX", "1")
    monkeypatch.delenv("FECLAW_REPLY_DELIVERY", raising=False)
    assert rbt.group_send_single_tx_enabled() is True
    # 单事务模式是投递账本的更强模式：两者同时开启才生效
    assert rbt._group_single_tx_enabled() is False

    monkeypatch.setenv("FECLAW_REPLY_DELIVERY", "1")
    assert rbt._group_single_tx_enabled() is True


def test_flag_off_keeps_legacy_dispatch_path(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.delenv("FECLAW_GROUP_SEND_SINGLE_TX", raising=False)
    monkeypatch.setenv("FECLAW_REPLY_DELIVERY", "1")

    _seed_buffer(rbt, "ag000108", "旧路径")
    calls = {"dispatch": 0}

    async def _fake_dispatch_flush(**_kwargs):
        calls["dispatch"] += 1
        return {"enabled": True, "delivery_id": "d-legacy", "sent": True,
                "deduplicated": False}

    monkeypatch.setattr(rbt, "_flush_group_single_transaction", _fake_dispatch_flush)
    monkeypatch.setattr(rbt, "_dispatch_flush", _fake_dispatch_flush)

    class _Tools(rbt.ReplyBufferToolsMixin):
        def __init__(self):
            self.agent_hash = "ag000108"

    answer = asyncio.run(_Tools().reply_buffer_flush(channel="group", group_id="g-legacy"))
    assert answer.startswith("✅"), answer
    assert calls["dispatch"] == 1, "flag 关闭时必须走旧 _dispatch_flush 路径"
    # 旧路径自己维护事务；本测试不主张新表的行数，只锁定入口选择。
