r"""R9 commit1 —— ``ReplyDelivery`` 不可变投递 + 稳定幂等键。

需求（方案 §5.7 / §R9 / T09，R8b 交接 §9.5）
--------------------------------------------
1. ``interrupt_records`` 只做 IRQ 去重，**不是** delivery 存储：外部 push（微信/
   群/定时/Web/Desktop）必须有独立的 delivery 记录与稳定幂等键。
2. **发送前先落 ``pending``，发送后落终态**（``delivered`` / ``failed`` /
   ``unknown``）；重复 ``idempotency_key`` 抑制，不重复发送。
3. 崩溃窗口（已入队、未发送）可由 ``list_pending()`` 列出，供对账/重试。
4. ``failed`` 可重试；``unknown`` 不盲发（外部不确定时不重发）。
5. 表里只存 ``payload_digest`` + 白名单 ``payload_meta``，**绝不落消息正文**。
6. 只在显式 flag（``FECLAW_REPLY_DELIVERY``）下启用；缺省**不改变**现有发送路径
   （不写库、不加一次 DB 往返）。

边界（明确未验证，不得当成已完成）
---------------------------------
* 只有 SQLite 唯一键 + 单进程顺序证据；MySQL 唯一约束/行锁/真并发、
  真实微信·群·邮件、真实 cron 触发属未验证层。
* 本文件不 mock 被测对象（store / 状态机）；只把「外部发送」替换成探针函数，
  并把探针内部回查数据库当作顺序证据。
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
from models.reply_delivery import (  # noqa: E402
    DELIVERY_STATES,
    ReplyDelivery,
)
from services import schema_version as sv  # noqa: E402
from services.reply_delivery import (  # noqa: E402
    DELIVERY_FLAG_ENV,
    DeliveryConflict,
    ReplyDeliveryStore,
    canonical_payload_digest,
    derive_delivery_key,
    dispatch_once,
    reply_delivery_enabled,
)

pytestmark = pytest.mark.unit

CHANNEL = "wechat"
TARGET = "wx-openid-001"
GROUP = "group:g-r9"


# ══════════════════════════════════════════════════════════════════════════
# 夹具：临时 SQLite + 模块级 SessionLocal 指向它（§A.7：不制造两库分裂）
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r9_delivery.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    import models.database as models_db

    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)

    class _Env:
        def __init__(self):
            self.engine = engine
            self.SessionFactory = SessionFactory
            self.store = ReplyDeliveryStore(SessionFactory)

        def count(self):
            with engine.connect() as conn:
                return conn.execute(
                    text("SELECT COUNT(*) FROM reply_deliveries")).scalar()

        def raw_row(self, delivery_id):
            with engine.connect() as conn:
                return conn.execute(
                    text("SELECT * FROM reply_deliveries WHERE delivery_id = :d"),
                    {"d": delivery_id},
                ).mappings().fetchone()

        def all(self):
            with engine.connect() as conn:
                return [dict(r) for r in conn.execute(
                    text("SELECT * FROM reply_deliveries ORDER BY created_at")).mappings()]

    e = _Env()
    try:
        yield e
    finally:
        engine.dispose()


def _digest(text_value: str = "你好，这是回复正文") -> str:
    return canonical_payload_digest(text_value)


# ══════════════════════════════════════════════════════════════════════════
# ① 同一 idempotency_key 第二次不重复入队、不重复发送
# ══════════════════════════════════════════════════════════════════════════


def test_second_enqueue_with_same_key_is_suppressed(env):
    digest = _digest()
    key = derive_delivery_key(
        channel=CHANNEL, target_ref=TARGET, payload_digest=digest, run_id="run-1")

    first = env.store.enqueue(
        channel=CHANNEL, target_ref=TARGET, payload_digest=digest,
        idempotency_key=key, run_id="run-1",
    )
    second = env.store.enqueue(
        channel=CHANNEL, target_ref=TARGET, payload_digest=digest,
        idempotency_key=key, run_id="run-1",
    )

    assert first.created is True
    assert second.created is False, "同 key 第二次不得新建记录"
    assert second.delivery_id == first.delivery_id
    assert env.count() == 1, "同 key 只能有一行"
    # 未交付的 pending 记录允许（且需要）由调用方继续尝试发送
    assert first.should_send is True
    assert second.should_send is True


def test_duplicate_key_after_delivery_is_never_resent(env):
    digest = _digest()
    key = derive_delivery_key(channel="group", target_ref=GROUP,
                              payload_digest=digest, run_id="run-2")
    first = env.store.enqueue(
        channel="group", target_ref=GROUP, payload_digest=digest,
        idempotency_key=key, run_id="run-2",
    )
    assert env.store.mark_delivered(first.delivery_id) is True

    # 「重启」= 全新 store 实例，进程内无任何缓存
    restarted = ReplyDeliveryStore(env.SessionFactory)
    again = restarted.enqueue(
        channel="group", target_ref=GROUP, payload_digest=digest,
        idempotency_key=key, run_id="run-2",
    )
    assert again.created is False
    assert again.state == "delivered"
    assert again.should_send is False, "已投递的 key 不得再发送一次"
    assert env.count() == 1


# ══════════════════════════════════════════════════════════════════════════
# ② 发送前先落 pending，发送后落终态（顺序证据，不 mock 被测对象）
# ══════════════════════════════════════════════════════════════════════════


def test_pending_is_persisted_before_send_and_delivered_after(env, monkeypatch):
    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    assert reply_delivery_enabled() is True
    observed = {}

    async def _probe_sender():
        """在「真正发送」的那一刻回查 DB：必须是 pending、且没有 delivered_at。"""
        rows = env.all()
        observed["count_at_send"] = len(rows)
        observed["state_at_send"] = rows[0]["state"] if rows else None
        observed["delivered_at_at_send"] = rows[0]["delivered_at"] if rows else "?"
        return True

    result = asyncio.run(dispatch_once(
        channel=CHANNEL, target_ref=TARGET, content="你好，这是回复正文",
        idempotency_key="reply:test:pending-before-send", run_id="run-3",
        sender=_probe_sender, store=env.store, enabled=True,
    ))

    assert observed == {
        "count_at_send": 1,
        "state_at_send": "pending",
        "delivered_at_at_send": None,
    }, "发送前必须已经落 pending，且不得提前标 delivered"
    assert result["sent"] is True
    assert result["state"] == "delivered"
    row = env.raw_row(result["delivery_id"])
    assert row["state"] == "delivered"
    assert row["delivered_at"] is not None
    assert row["error_code"] is None


# ══════════════════════════════════════════════════════════════════════════
# ③ 发送失败落 failed 可重试
# ══════════════════════════════════════════════════════════════════════════


def test_send_failure_marks_failed_and_is_retryable(env):
    digest = _digest("会失败的一次发送")
    key = derive_delivery_key(channel=CHANNEL, target_ref=TARGET,
                              payload_digest=digest, run_id="run-4")

    async def _boom():
        raise RuntimeError("wechat upstream timeout")

    with pytest.raises(RuntimeError):
        asyncio.run(dispatch_once(
            channel=CHANNEL, target_ref=TARGET, content="会失败的一次发送",
            idempotency_key=key, run_id="run-4",
            sender=_boom, store=env.store, enabled=True,
        ))

    rows = env.all()
    assert len(rows) == 1
    failed = rows[0]
    assert failed["state"] == "failed"
    assert failed["error_code"], "失败必须留下可分类的 error_code"
    assert failed["delivered_at"] is None
    assert failed["attempt"] == 2, "失败后 attempt 指向下一次尝试"

    pending = env.store.list_pending()
    assert [r["delivery_id"] for r in pending] == [failed["delivery_id"]], \
        "failed 必须可被重试清单列出"

    # 重试：同 key 不新建行，允许再次发送并落 delivered
    async def _ok():
        return True

    retried = asyncio.run(dispatch_once(
        channel=CHANNEL, target_ref=TARGET, content="会失败的一次发送",
        idempotency_key=key, run_id="run-4",
        sender=_ok, store=env.store, enabled=True,
    ))
    assert retried["created"] is False
    assert retried["sent"] is True
    assert retried["state"] == "delivered"
    assert env.count() == 1


def test_unknown_result_is_not_retried_blindly(env):
    digest = _digest("不确定是否送达")
    key = derive_delivery_key(channel=CHANNEL, target_ref=TARGET,
                              payload_digest=digest, run_id="run-5")
    row = env.store.enqueue(channel=CHANNEL, target_ref=TARGET, payload_digest=digest,
                            idempotency_key=key, run_id="run-5")
    assert env.store.mark_unknown(row.delivery_id, error_code="upstream_no_ack") is True

    again = env.store.enqueue(channel=CHANNEL, target_ref=TARGET, payload_digest=digest,
                              idempotency_key=key, run_id="run-5")
    assert again.state == "unknown"
    assert again.should_send is False, "外部不确定不得盲发"
    assert all(r["state"] != "unknown" for r in env.store.list_pending()), \
        "unknown 不进自动重试清单"


# ══════════════════════════════════════════════════════════════════════════
# ④ 崩溃窗口：enqueue 之后、发送之前进程死掉 → 重启能列出未投递
# ══════════════════════════════════════════════════════════════════════════


def test_crash_after_enqueue_leaves_listable_pending(env):
    digest = _digest("崩溃窗口里的消息")
    key = derive_delivery_key(channel="desktop", target_ref="desktop:u7",
                              payload_digest=digest, run_id="run-6")
    env.store.enqueue(channel="desktop", target_ref="desktop:u7",
                      payload_digest=digest, idempotency_key=key, run_id="run-6")
    # 进程在这里崩溃：没有 mark_delivered / mark_failed

    restarted = ReplyDeliveryStore(env.SessionFactory)
    pending = restarted.list_pending(channel="desktop")
    assert len(pending) == 1
    assert pending[0]["idempotency_key"] == key
    assert pending[0]["run_id"] == "run-6"
    assert pending[0]["state"] == "pending"
    assert pending[0]["delivered_at"] is None
    assert pending[0]["attempt"] == 1


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 同 key 异 payload 拒绝（payload 不可变性的最低要求）
# ══════════════════════════════════════════════════════════════════════════


def test_same_key_with_different_payload_digest_is_rejected(env):
    key = "reply:conflict:1"
    first = env.store.enqueue(channel=CHANNEL, target_ref=TARGET,
                              payload_digest=_digest("原始内容"),
                              idempotency_key=key, run_id="run-7")
    with pytest.raises(DeliveryConflict) as excinfo:
        env.store.enqueue(channel=CHANNEL, target_ref=TARGET,
                          payload_digest=_digest("被改过的内容"),
                          idempotency_key=key, run_id="run-7")
    assert excinfo.value.delivery_id == first.delivery_id
    assert env.count() == 1, "冲突不得写第二行，也不得覆盖已有 digest"
    assert env.raw_row(first.delivery_id)["payload_digest"] == _digest("原始内容")


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 只存 digest + 白名单 metadata，绝不落正文
# ══════════════════════════════════════════════════════════════════════════


def test_payload_meta_whitelist_never_stores_body(env):
    body = "这是一段绝不该落 delivery 表的消息正文"
    row = env.store.enqueue(
        channel="group", target_ref=GROUP, payload_digest=_digest(body),
        idempotency_key="reply:meta:1", run_id="run-8",
        payload_meta={
            "group_id": "g-r9",
            "channel": "group",
            "content": body,
            "text": body,
            "trigger_content": body,
            "attachments": [{"path": "/workspace/x.md"}],
        },
    )
    raw = env.raw_row(row.delivery_id)
    dumped = json.dumps({k: str(v) for k, v in dict(raw).items()}, ensure_ascii=False)
    assert body not in dumped, "delivery 表不得存消息正文"
    stored = json.loads(raw["payload_meta"])
    assert stored == {"group_id": "g-r9", "channel": "group"}, \
        f"只允许白名单 metadata，实际: {stored}"
    assert raw["payload_digest"] == _digest(body)
    assert len(raw["payload_digest"]) == 64


def test_delivery_id_is_unique_and_state_domain_is_fixed(env):
    assert DELIVERY_STATES == ("pending", "delivered", "failed", "unknown")
    ids = set()
    for i in range(3):
        row = env.store.enqueue(channel="web", target_ref="web:u1",
                                payload_digest=_digest(f"内容 {i}"),
                                idempotency_key=f"reply:uniq:{i}")
        ids.add(row.delivery_id)
    assert len(ids) == 3
    assert {r["state"] for r in env.all()} == {"pending"}


# ══════════════════════════════════════════════════════════════════════════
# ⑦ flag 缺省关闭：不写库、发送路径行为不变
# ══════════════════════════════════════════════════════════════════════════


def test_flag_off_keeps_legacy_send_without_db_writes(env, monkeypatch):
    monkeypatch.setenv(DELIVERY_FLAG_ENV, "0")
    assert reply_delivery_enabled() is False
    calls = []

    async def _sender():
        calls.append(1)
        return True

    result = asyncio.run(dispatch_once(
        channel=CHANNEL, target_ref=TARGET, content="flag 关闭时的发送",
        idempotency_key="reply:flag-off:1", sender=_sender,
        store=env.store, enabled=None,
    ))
    assert result["sent"] is True
    assert result["enabled"] is False
    assert result["delivery_id"] is None
    assert calls == [1]
    assert env.count() == 0, "flag 关闭时不得写 reply_deliveries"


# ══════════════════════════════════════════════════════════════════════════
# ⑧ 显式迁移：--plan 只读、--apply 只建缺失表；SCHEMA_VERSION 不动
# ══════════════════════════════════════════════════════════════════════════


def test_r9_expand_plan_read_only_and_apply_creates_table(tmp_path):
    load_all_models(strict=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'r9_migrate.sqlite'}")
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE reply_deliveries"))
    try:
        plan = {row["name"]: row for row in sv.r9_expand_plan(engine)}
        assert plan["create_table.reply_deliveries"]["state"] == "pending"
        # --plan 只读：不建表
        with engine.connect() as conn:
            names = {r[0] for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'"))}
        assert "reply_deliveries" not in names

        result = sv.apply_r9_expand(engine)
        assert result["tables_created"] == ["reply_deliveries"]
        assert {r["state"] for r in sv.r9_expand_plan(engine)} == {"present"}
        # 幂等：重复 apply 不再建表
        assert sv.apply_r9_expand(engine)["tables_created"] == []
        # SCHEMA_VERSION / SCHEMA_STEPS 语义不变（新表走独立 expand）
        assert sv.SCHEMA_VERSION == 1
        assert {s.kind for s in sv.SCHEMA_STEPS} <= {
            "add_column", "add_index", "modify_column", "set_default"}
    finally:
        engine.dispose()


def test_model_registered_in_strict_metadata(env):
    load_all_models(strict=True)
    assert "reply_deliveries" in Base.metadata.tables
    cols = {c.name for c in ReplyDelivery.__table__.columns}
    for required in (
        "delivery_id", "run_id", "channel", "target_ref", "payload_digest",
        "idempotency_key", "state", "attempt", "created_at", "delivered_at",
        "error_code", "payload_meta",
    ):
        assert required in cols, required


# ══════════════════════════════════════════════════════════════════════════
# ⑨ 接线证据 A：reply_buffer_flush 的发送边界（不 mock 账本 / 状态机）
#    只替换「群消息写入」这个外部传输，账本与状态机走真实 DB。
# ══════════════════════════════════════════════════════════════════════════


def _make_flush_tools(monkeypatch, env, *, sender):
    """构造可直接调用 reply_buffer_flush 的实例，并把外部传输替换为探针。"""
    from services.tools import reply_buffer_tools as rbt

    # 模块级 SessionLocal -> 本测试的临时 SQLite（与 §A.7 同一手法）
    monkeypatch.setattr(rbt, "SessionLocal", env.SessionFactory)
    calls = []
    dispatched = []

    async def _fake_send_to_group(group_id, sender_hash, content, attachments=None):
        calls.append({"group_id": group_id, "sender_hash": sender_hash,
                      "content": content})
        return sender()

    monkeypatch.setattr(rbt, "_send_to_group", _fake_send_to_group)
    monkeypatch.setattr(rbt, "_trigger_re_dispatch",
                        lambda agent, gid, content: dispatched.append((agent, gid)))

    class _Tools(rbt.ReplyBufferToolsMixin):
        def __init__(self):
            self.agent_hash = "ag123456"

    return _Tools(), calls, dispatched


def test_flush_marks_group_delivery_and_does_not_resend_after_success(
        env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    tools, calls, dispatched = _make_flush_tools(
        monkeypatch, env, sender=lambda: "msg-r9-1")

    rbt.merge_draft(tools.agent_hash, content="群里的回复")
    first = asyncio.run(tools.reply_buffer_flush(channel="group", group_id="g-r9"))
    assert first.startswith("✅ 消息已发送到 群 #g-r9"), first
    assert len(calls) == 1
    rows = env.all()
    assert len(rows) == 1
    assert rows[0]["state"] == "delivered"
    assert rows[0]["channel"] == "group"
    assert rows[0]["target_ref"] == "group:g-r9"
    assert rows[0]["payload_digest"] == _digest("群里的回复")
    assert rows[0]["delivered_at"] is not None
    assert dispatched == [(tools.agent_hash, "g-r9")], "成功一次只触发一次回链"

    # 模拟「同一草稿再 flush 一次」（重试窗口）：恢复同 version 的 buffer 内容
    db = env.SessionFactory()
    try:
        row = db.query(rbt.AgentBuffer).filter(
            rbt.AgentBuffer.agent_hash == tools.agent_hash).one()
        row.content = "群里的回复"
        row.attachments = []
        db.commit()
    finally:
        db.close()

    again = asyncio.run(tools.reply_buffer_flush(channel="group", group_id="g-r9"))
    assert "此前已投递" in again, again
    assert len(calls) == 1, "同一 delivery 不得再发送一次"
    assert dispatched == [(tools.agent_hash, "g-r9")], "重复 flush 不再回链"
    assert env.count() == 1


def test_flush_keeps_buffer_and_allows_retry_after_transport_error(
        env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    ok_state = {"ok": False}

    def _sender():
        if not ok_state["ok"]:
            raise RuntimeError("group dispatch exploded")
        return "msg-r9-2"

    tools, calls, _ = _make_flush_tools(monkeypatch, env, sender=_sender)
    rbt.merge_draft(tools.agent_hash, content="会失败的群回复")

    failed = asyncio.run(tools.reply_buffer_flush(channel="group", group_id="g-r9"))
    assert failed.startswith("Error: 发送失败"), failed
    rows = env.all()
    assert [r["state"] for r in rows] == ["failed"]
    assert rows[0]["attempt"] == 2
    # buffer 未被清空：允许同一草稿重试
    buffered = rbt._get_buffer(tools.agent_hash)
    assert buffered is not None and buffered.content == "会失败的群回复"
    assert env.store.list_pending()[0]["state"] == "failed"

    ok_state["ok"] = True
    retried = asyncio.run(tools.reply_buffer_flush(channel="group", group_id="g-r9"))
    assert retried.startswith("✅ 消息已发送到 群 #g-r9"), retried
    assert len(calls) == 2
    assert env.count() == 1, "重试复用同一 delivery 行（同幂等键）"
    assert env.all()[0]["state"] == "delivered"


def test_flush_flag_off_writes_no_delivery(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setenv(DELIVERY_FLAG_ENV, "0")
    tools, calls, _ = _make_flush_tools(
        monkeypatch, env, sender=lambda: "msg-r9-3")
    rbt.merge_draft(tools.agent_hash, content="flag 关闭的群回复")
    out = asyncio.run(tools.reply_buffer_flush(channel="group", group_id="g-r9"))
    assert out.startswith("✅ 消息已发送到 群 #g-r9"), out
    assert len(calls) == 1
    assert env.count() == 0, "flag 关闭时 flush 不得写 reply_deliveries"


# ══════════════════════════════════════════════════════════════════════════
# ⑩ 接线证据 B：wechat_service 在发送前落 pending（delivery_key 通道）
# ══════════════════════════════════════════════════════════════════════════


def _patch_wechat_sender(monkeypatch, results):
    """把微信 SDK 调用替换为可编排的探针；不碰账本/状态机。"""
    from services import wechat_service as wxs_mod

    svc = wxs_mod.wechat_service
    sent = []

    async def _fake_single(to_user_id, text, context_token=None, base_info=None,
                           agent_hash=None):
        sent.append({"to": to_user_id, "text": text})
        return results.pop(0) if results else True

    monkeypatch.setattr(svc, "_send_single_message", _fake_single)
    return svc, sent


def test_wechat_send_message_persists_pending_then_delivered(env, monkeypatch):
    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    svc, sent = _patch_wechat_sender(monkeypatch, [])

    ok = asyncio.run(svc.send_message(
        to_user_id="wx-openid-001", text="微信回复正文",
        agent_hash="ag123456", delivery_key="wechat:test:1",
    ))
    assert ok is True
    assert sent == [{"to": "wx-openid-001", "text": "微信回复正文"}]
    rows = env.all()
    assert len(rows) == 1
    assert rows[0]["channel"] == "wechat"
    assert rows[0]["target_ref"] == "wechat:wx-openid-001"
    assert rows[0]["state"] == "delivered"
    assert rows[0]["payload_digest"] == _digest("微信回复正文")

    # 同一 delivery_key 再来一次：抑制，不再调用微信
    again = asyncio.run(svc.send_message(
        to_user_id="wx-openid-001", text="微信回复正文",
        agent_hash="ag123456", delivery_key="wechat:test:1",
    ))
    assert again is True
    assert len(sent) == 1, "同幂等键不得重复调用微信发送"
    assert env.count() == 1


def test_wechat_send_message_failure_is_recorded_as_failed(env, monkeypatch):
    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    svc, sent = _patch_wechat_sender(monkeypatch, [False])
    ok = asyncio.run(svc.send_message(
        to_user_id="wx-openid-002", text="发不出去的微信回复",
        agent_hash="ag123456", delivery_key="wechat:test:2",
    ))
    assert ok is False
    rows = env.all()
    assert [r["state"] for r in rows] == ["failed"]
    assert rows[0]["error_code"] == "wechat_send_false"
    assert [r["delivery_id"] for r in env.store.list_pending()] == [rows[0]["delivery_id"]]


def test_wechat_send_message_without_key_keeps_legacy_path(env, monkeypatch):
    monkeypatch.setenv(DELIVERY_FLAG_ENV, "1")
    svc, sent = _patch_wechat_sender(monkeypatch, [])
    ok = asyncio.run(svc.send_message(
        to_user_id="wx-openid-003", text="没有投递键的旧调用",
        agent_hash="ag123456",
    ))
    assert ok is True
    assert len(sent) == 1
    assert env.count() == 0, "未提供 delivery_key 的旧调用方不写投递账本"
