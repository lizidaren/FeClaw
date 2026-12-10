r"""R9 commit2 —— AgentBuffer 草稿边界 vs ReplyDelivery 不可变投递。

需求（方案 §5.7 / §R9 第 2 条、T09）
-----------------------------------
1. ``AgentBuffer`` 是**可变草稿**（未投递）：可以写、覆盖、stash/pop、编辑；
   它不是投递记录，也不因投递而变成投递记录。
2. 一旦 ``ReplyDelivery.state == "delivered"``，该 payload **不可再变**：
   同幂等键异 digest 一律拒绝（``DeliveryConflict``），draft 的继续编辑只能是
   下一次投递的新 draft，不能改写已投递的那一条。
3. 草稿要保留来源 run/task；**不同 run 的草稿不得互相覆盖**，除非调用方显式
   给出合并指令（``merge=True``）。合并用 ``expected_version`` 条件更新，避免
   「先读后写」在并发下丢掉一方来源。
4. 只在显式 flag（``FECLAW_REPLY_DELIVERY`` / 真实 run 上下文）下才有来源与
   投递记录；无 run 上下文的旧路径行为不变（覆盖式写入、不写投递表）。

边界（明确未验证）
-----------------
* 只有 SQLite 条件 UPDATE + 唯一索引 + 单进程顺序证据；MySQL 行锁/真并发、
  多 worker 同时合并未验证。
* 本地可见消息（GroupMessage）+ delivery + 消费 buffer 的**同事务**尚未实现：
  需要 ``GroupDispatchService.on_message`` 接受外部 session（属 R10a 群迁移）。
  当前顺序是 pending → 本地消息 → delivered，崩溃窗口由 ``list_pending()`` 发现。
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
from models.agent_buffer import AgentBuffer  # noqa: E402
from services import schema_version as sv  # noqa: E402
from services.reply_delivery import (  # noqa: E402
    DeliveryConflict,
    ReplyDeliveryStore,
    canonical_payload_digest,
)

pytestmark = pytest.mark.unit


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r9_boundary.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    import models.database as models_db

    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)

    # reply_buffer_tools 在 import 时绑定了模块级 SessionLocal（与 §A.7 的 real_db
    # 同一手法：把该绑定也指向本测试的临时 SQLite，避免读写分裂到两个库）。
    from services.tools import reply_buffer_tools as _rbt

    monkeypatch.setattr(_rbt, "SessionLocal", SessionFactory)

    class _Env:
        def __init__(self):
            self.engine = engine
            self.SessionFactory = SessionFactory
            self.store = ReplyDeliveryStore(SessionFactory)

        def delivery_count(self):
            with engine.connect() as conn:
                return conn.execute(
                    text("SELECT COUNT(*) FROM reply_deliveries")).scalar()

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


def _digest(value: str) -> str:
    return canonical_payload_digest(value)


# ══════════════════════════════════════════════════════════════════════════
# ① 已投递的 delivery payload 不可再变（digest 校验，冲突即拒绝）
# ══════════════════════════════════════════════════════════════════════════


def test_delivered_payload_is_immutable_but_pending_payload_is_not(env):
    key = "reply:boundary:1"
    good = _digest("已经发出去的回复")
    bad = _digest("被偷偷改过的回复")
    row = env.store.enqueue(channel="wechat", target_ref="wechat:u1",
                            payload_digest=good, idempotency_key=key,
                            run_id="run-1")

    # 未投递（pending）：草稿阶段允许发现 digest 变化，返回 False 而不是抛错
    assert env.store.assert_payload_unchanged(row.delivery_id, good) is True
    assert env.store.assert_payload_unchanged(row.delivery_id, bad) is False

    assert env.store.mark_delivered(row.delivery_id) is True

    # 已投递：payload 不可变 —— 任何异 digest 都必须拒绝
    with pytest.raises(DeliveryConflict) as excinfo:
        env.store.assert_payload_unchanged(row.delivery_id, bad)
    assert excinfo.value.existing_state == "delivered"
    assert excinfo.value.existing_digest == good
    with pytest.raises(DeliveryConflict):
        env.store.enqueue(channel="wechat", target_ref="wechat:u1",
                          payload_digest=bad, idempotency_key=key, run_id="run-1")

    stored = env.store.get(row.delivery_id)
    assert stored["payload_digest"] == good, "已投递 digest 不得被覆盖"
    assert stored["state"] == "delivered"
    assert env.delivery_count() == 1


def test_draft_edits_after_delivery_create_new_draft_not_new_payload(env, monkeypatch):
    """投递之后继续编辑草稿：draft 变了，但已投递的那条 delivery 不变。"""
    from services.tools import reply_buffer_tools as rbt

    async def _fake_group(group_id, sender_hash, content, attachments=None):
        return "msg-1"

    monkeypatch.setattr(rbt, "SessionLocal", env.SessionFactory)
    monkeypatch.setattr(rbt, "_send_to_group", _fake_group)
    monkeypatch.setattr(rbt, "_trigger_re_dispatch", lambda *a, **k: None)

    rbt.merge_draft("ag000001", content="第一版草稿")
    first = env.store.enqueue(
        channel="group", target_ref="group:g1",
        payload_digest=_digest("第一版草稿"),
        idempotency_key="reply:boundary:draft-v1", run_id="run-1",
    )
    env.store.mark_delivered(first.delivery_id)

    # 投递后继续编辑草稿（可变草稿 -> 新 draft / 新投递）
    rbt.merge_draft("ag000001", content="投递之后又改的草稿")
    row = env.buffer_row("ag000001")
    assert row["content"] == "投递之后又改的草稿"
    assert row["version"] == 2, "草稿每次 write 都 bump version"
    assert env.store.get(first.delivery_id)["payload_digest"] == _digest("第一版草稿")
    assert env.store.get(first.delivery_id)["state"] == "delivered"
    assert env.delivery_count() == 1


# ══════════════════════════════════════════════════════════════════════════
# ② 草稿保留来源 run/task；不同 run 不覆盖，除非显式合并
# ══════════════════════════════════════════════════════════════════════════


def test_draft_origin_is_recorded_and_preserved_on_merge(env):
    from services.tools import reply_buffer_tools as rbt

    merged = rbt.merge_draft(
        "ag000002", content="run-1 的草稿", run_id="run-1", task_id="task-a",
        expected_version=None, merge=False,
    )
    assert merged.version == 1
    assert [o["run_id"] for o in merged.origins] == ["run-1"]

    # 不同 run 直接写：拒绝（不得互相覆盖）
    with pytest.raises(rbt.DraftOwnershipError):
        rbt.merge_draft(
            "ag000002", content="run-2 的草稿", run_id="run-2",
            expected_version=1, merge=False,
        )
    assert env.buffer_row("ag000002")["content"] == "run-1 的草稿"
    assert env.buffer_row("ag000002")["version"] == 1

    # 显式合并指令：允许，且两方来源都保留
    merged2 = rbt.merge_draft(
        "ag000002", content=" + run-2 的补充", run_id="run-2", task_id="task-b",
        expected_version=1, merge=True, mode="append",
    )
    assert merged2.version == 2
    assert merged2.origins == [
        {"run_id": "run-1", "task_id": "task-a"},
        {"run_id": "run-2", "task_id": "task-b"},
    ], "合并不得丢掉来源"
    row = env.buffer_row("ag000002")
    assert row["content"] == "run-1 的草稿 + run-2 的补充"
    assert row["version"] == 2
    # 草稿是草稿：不产生任何 delivery 行
    assert env.delivery_count() == 0


def test_concurrent_merge_with_stale_version_is_rejected(env):
    from services.tools import reply_buffer_tools as rbt

    rbt.merge_draft("ag000003", content="base", run_id="run-1", merge=False)
    # 两个并发写者都拿着 version=1：第一个成功
    first = rbt.merge_draft(
        "ag000003", content=" A", run_id="run-1", expected_version=1,
        merge=True, mode="append",
    )
    assert first.version == 2

    # 第二个（stale version）必须失败，而不是把 A 覆盖掉
    with pytest.raises(rbt.DraftVersionConflict) as excinfo:
        rbt.merge_draft(
            "ag000003", content=" B", run_id="run-2", expected_version=1,
            merge=True, mode="append",
        )
    assert excinfo.value.expected == 1
    assert excinfo.value.actual == 2
    row = env.buffer_row("ag000003")
    assert row["content"] == "base A", "stale 写者不得丢别人的内容"
    assert row["version"] == 2

    # 重新读取版本后重试：两方内容与来源都在
    retried = rbt.merge_draft(
        "ag000003", content=" B", run_id="run-2", expected_version=2,
        merge=True, mode="append",
    )
    assert retried.version == 3
    assert retried.origins == [
        {"run_id": "run-1", "task_id": None},
        {"run_id": "run-2", "task_id": None},
    ]
    assert env.buffer_row("ag000003")["content"] == "base A B"


def test_reply_buffer_write_refuses_other_run_without_merge_flag(env, monkeypatch):
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setattr(rbt, "SessionLocal", env.SessionFactory)
    monkeypatch.setattr(rbt, "_current_run_id", lambda: "run-1")

    class _Tools(rbt.ReplyBufferToolsMixin):
        def __init__(self):
            self.agent_hash = "ag000004"

    tools = _Tools()
    asyncio.run(tools.reply_buffer_write(content="run-1 写的草稿"))
    row = env.buffer_row("ag000004")
    assert row["content"] == "run-1 写的草稿"
    assert row["version"] == 1

    # 另一个 run 写同一 buffer：默认拒绝，草稿保持原样
    monkeypatch.setattr(rbt, "_current_run_id", lambda: "run-2")
    refused = asyncio.run(tools.reply_buffer_write(content="run-2 想覆盖"))
    assert "另一个运行" in refused or "merge" in refused.lower(), refused
    assert env.buffer_row("ag000004")["content"] == "run-1 写的草稿"
    assert env.buffer_row("ag000004")["version"] == 1

    # 显式合并指令：允许，且来源都记下来
    merged = asyncio.run(tools.reply_buffer_write(
        content=" + run-2 的补充", merge_from_other_run=True))
    assert merged.startswith("✅ Buffer 已写入"), merged
    row = env.buffer_row("ag000004")
    assert row["content"] == "run-1 写的草稿 + run-2 的补充"
    assert row["version"] == 2


def test_write_without_run_context_keeps_legacy_overwrite(env, monkeypatch):
    """无 run 上下文（旧路径）：仍然覆盖式写入，不写来源、不写投递表。"""
    from services.tools import reply_buffer_tools as rbt

    monkeypatch.setattr(rbt, "SessionLocal", env.SessionFactory)
    monkeypatch.setattr(rbt, "_current_run_id", lambda: None)

    class _Tools(rbt.ReplyBufferToolsMixin):
        def __init__(self):
            self.agent_hash = "ag000005"

    tools = _Tools()
    assert asyncio.run(tools.reply_buffer_write(content="第一版")).startswith("✅")
    second = asyncio.run(tools.reply_buffer_write(content="第二版"))
    assert "覆盖" in second
    row = env.buffer_row("ag000005")
    assert row["content"] == "第二版", "旧路径仍是覆盖式写入"
    assert row["version"] == 2
    assert row["draft_origin"] in (None, ""), "无 run 上下文不伪造来源"
    assert env.delivery_count() == 0


# ══════════════════════════════════════════════════════════════════════════
# ③ 显式迁移：agent_buffers.draft_origin 是可空 expand 列（不动旧数据）
# ══════════════════════════════════════════════════════════════════════════


def test_r9_expand_adds_nullable_draft_origin_column(tmp_path):
    load_all_models(strict=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'r9_buffer_migrate.sqlite'}")
    # 模拟「旧库」：agent_buffers 没有 draft_origin 列
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE agent_buffers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_hash VARCHAR(8) NOT NULL UNIQUE,
                content TEXT,
                attachments JSON,
                version INTEGER,
                created_at DATETIME,
                updated_at DATETIME,
                stash_content TEXT,
                stash_attachments JSON,
                stash_version INTEGER,
                stashed_at DATETIME
            )
        """))
        conn.execute(text(
            "INSERT INTO agent_buffers (agent_hash, content, version) "
            "VALUES ('legacy01', '旧草稿', 7)"))
    try:
        rows = {r["name"]: r for r in sv.r9_expand_plan(engine)}
        col_step = rows["add_column.agent_buffers.draft_origin"]
        assert col_step["state"] == "pending"
        assert col_step["kind"] == "add_column"
        assert "ALTER TABLE" in col_step["ddl"]

        result = sv.apply_r9_expand(engine)
        assert "agent_buffers.draft_origin" in result["columns_added"]
        assert "reply_deliveries" in result["tables_created"]

        rows_after = {r["name"]: r["state"] for r in sv.r9_expand_plan(engine)}
        assert rows_after["add_column.agent_buffers.draft_origin"] == "present"
        # expand-only：旧行与其 version 一字未改
        with engine.connect() as conn:
            stored = conn.execute(text(
                "SELECT content, version, draft_origin FROM agent_buffers "
                "WHERE agent_hash = 'legacy01'")).fetchone()
        assert stored[0] == "旧草稿"
        assert stored[1] == 7
        assert stored[2] is None, "旧数据不回填"
        # 幂等
        assert sv.apply_r9_expand(engine)["columns_added"] == []
    finally:
        engine.dispose()


def test_agent_buffer_model_declares_draft_semantics(env):
    assert "draft_origin" in {c.name for c in AgentBuffer.__table__.columns}
    doc = (AgentBuffer.__doc__ or "").lower()
    assert "草稿" in (AgentBuffer.__doc__ or "")
    assert "draft" in doc
    # 草稿表本身不含任何投递状态列（delivery 是另一张表）
    assert "state" not in {c.name for c in AgentBuffer.__table__.columns}
    assert "idempotency_key" not in {c.name for c in AgentBuffer.__table__.columns}
