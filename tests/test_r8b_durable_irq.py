r"""R8b commit2 —— IRQ 通知去重持久化（``interrupt_records``）。

需求（R8a / R5c 交接 + 方案 R8 第 1 条）
--------------------------------------
1. 审批/中断通知**先落 durable 记录再投递**；同一 ``(run_id, approval_id, outcome)``
   的第二次通知不得重复投递（重启、重试、双 worker 都算）。
2. 进程崩溃后能从表里列出「未消费」的通知（``consumed_at IS NULL``），供继续投递/对账。
3. 只在显式 flag（``FECLAW_DURABLE_IRQ``）下启用；缺省**不改变**现有通知路径
   （不写库、不加延迟），flag 关闭时 dispatch 逐字不变。
4. 记录只存最小 metadata：**绝不**落消息正文 / 触发文本（``trigger_content``）。

本文件只给 SQLite 条件/唯一键 + 单进程证据；MySQL 唯一约束/真并发、真实多 worker
属未验证层，不宣称已验。
"""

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
from models.approval_record import ApprovalRecord  # noqa: E402
from models.interrupt_record import InterruptRecord  # noqa: E402
from services import schema_version as sv  # noqa: E402
from services.interrupt_controller import (  # noqa: E402
    DURABLE_IRQ_FLAG_ENV,
    DurableInterruptLog,
    Interrupt,
    InterruptController,
    InterruptType,
    Priority,
    WorkSessionManager,
    durable_irq_enabled,
)

pytestmark = pytest.mark.unit

APPROVAL_IRQ = "irq.permission.file_write.granted"


# ══════════════════════════════════════════════════════════════════════════
# 夹具：临时 SQLite + 模块级 SessionLocal 指向它（§A.7）
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r8b_irq.sqlite'}",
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
            self.store = DurableInterruptLog(SessionFactory)

        def count(self, table="interrupt_records"):
            with engine.connect() as conn:
                return conn.execute(
                    text(f"SELECT COUNT(*) FROM {table}")).scalar()

    try:
        yield _Env()
    finally:
        engine.dispose()


@pytest.fixture()
def clean_sessions():
    """测试结束后清掉本文件创建的 WorkSession，避免全局单例跨用例泄漏。"""
    created = []
    yield created
    manager = WorkSessionManager.instance()
    for agent_hash in created:
        manager.close(agent_hash)


def _controller(env, *, flag=True, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setenv(DURABLE_IRQ_FLAG_ENV, "1" if flag else "0")
    controller = InterruptController(durable_log=env.store)
    return controller


def _approval_irq(agent_hash, approval_id, outcome, *, run_id=None, **payload):
    body = {"request_id": approval_id, "outcome": outcome, "action": "file_write"}
    if run_id is not None:
        body["run_id"] = run_id
    body.update(payload)
    return Interrupt(
        irq_type=f"irq.permission.file_write.{outcome}",
        agent_hash=agent_hash,
        priority=Priority.MEDIUM,
        payload=body,
    )


def _insert_approval(env, *, approval_id, agent_hash, run_id):
    from datetime import datetime, timedelta

    session = env.SessionFactory()
    try:
        session.add(ApprovalRecord(
            approval_id=approval_id,
            run_id=run_id,
            requested_by=agent_hash,
            approver_target="group:g1",
            action="file_write",
            payload_digest="0" * 64,
            expires_at=datetime.utcnow() + timedelta(hours=1),
            state="pending",
        ))
        session.commit()
    finally:
        session.close()


# ══════════════════════════════════════════════════════════════════════════
# ① 同一 (run_id, approval_id, outcome) 第二次不重复投递
# ══════════════════════════════════════════════════════════════════════════


def test_duplicate_approval_notification_is_delivered_once(env, clean_sessions,
                                                           monkeypatch):
    controller = _controller(env, monkeypatch=monkeypatch)
    ws = controller._ws_manager.get_or_create("agent-dup")
    clean_sessions.append("agent-dup")

    first = _approval_irq("agent-dup", "ap-1", "granted", run_id="run-1")
    second = _approval_irq("agent-dup", "ap-1", "granted", run_id="run-1")
    controller.dispatch(first)
    controller.dispatch(second)

    assert len(ws.interrupt_queue) == 1, "同一通知不得第二次入队"
    assert env.count() == 1, "同一 (run, approval, outcome) 只允许一条记录"

    log = DurableInterruptLog(env.SessionFactory)
    rows = log.list_unconsumed(agent_hash="agent-dup")
    assert len(rows) == 1
    assert rows[0]["run_id"] == "run-1"
    assert rows[0]["approval_id"] == "ap-1"
    assert rows[0]["outcome"] == "granted"
    assert rows[0]["status"] == "delivered"
    assert rows[0]["delivered_at"] is not None


def test_run_id_resolved_from_approval_record_for_dedup(env, clean_sessions,
                                                        monkeypatch):
    """旧通知路径的 payload 没有 run_id：从 approval_records 只读补齐去重键。"""
    controller = _controller(env, monkeypatch=monkeypatch)
    ws = controller._ws_manager.get_or_create("agent-resolve")
    clean_sessions.append("agent-resolve")
    _insert_approval(env, approval_id="ap-2", agent_hash="agent-resolve",
                     run_id="run-2")

    # 两次都不带 run_id（与 ApprovalService._notify_agent 的现状一致）
    controller.dispatch(_approval_irq("agent-resolve", "ap-2", "granted"))
    controller.dispatch(_approval_irq("agent-resolve", "ap-2", "granted"))

    assert len(ws.interrupt_queue) == 1
    rows = DurableInterruptLog(env.SessionFactory).list_unconsumed()
    assert len(rows) == 1
    assert rows[0]["run_id"] == "run-2", "run 维度来自 ApprovalRecord，不是编造"
    assert rows[0]["dedup_key"] == "approval:run-2:ap-2:granted"


def test_consumed_notification_is_never_redelivered(env, clean_sessions,
                                                    monkeypatch):
    """崩溃/重试场景：已消费的通知再次到达也不得重复投递。"""
    controller = _controller(env, monkeypatch=monkeypatch)
    ws = controller._ws_manager.get_or_create("agent-consumed")
    clean_sessions.append("agent-consumed")

    controller.dispatch(_approval_irq("agent-consumed", "ap-3", "denied",
                                      run_id="run-3"))
    consumed = controller.consume_pending("agent-consumed")
    assert len(consumed) == 1
    records = DurableInterruptLog(env.SessionFactory).list_unconsumed()
    assert records == [], "消费后不再是未消费通知"

    controller.dispatch(_approval_irq("agent-consumed", "ap-3", "denied",
                                      run_id="run-3"))
    assert ws.interrupt_queue == [], "已消费的通知不得再次入队"
    assert env.count() == 1


# ══════════════════════════════════════════════════════════════════════════
# ② 先落 durable 记录、后投递（顺序证据）
# ══════════════════════════════════════════════════════════════════════════


def test_record_is_persisted_before_in_process_delivery(env, clean_sessions,
                                                        monkeypatch):
    controller = _controller(env, monkeypatch=monkeypatch)
    manager = controller._ws_manager
    ws = manager.get_or_create("agent-order")
    clean_sessions.append("agent-order")
    observed = {}

    class _Probe:
        """在「进程内投递」发生的那一刻回查 DB，证明记录已先落库。"""

        def get(self, agent_hash):
            with env.engine.connect() as conn:
                row = conn.execute(
                    text("SELECT status, delivered_at FROM interrupt_records "
                         "WHERE agent_hash = :a"),
                    {"a": agent_hash},
                ).fetchone()
            observed["status"] = row[0] if row else None
            observed["delivered_at"] = row[1] if row else None
            return ws

        def get_or_create(self, *args, **kwargs):  # pragma: no cover - 走 get 分支
            raise AssertionError("不应创建新 WorkSession")

    controller._ws_manager = _Probe()
    controller.dispatch(_approval_irq("agent-order", "ap-4", "expired",
                                      run_id="run-4"))

    assert observed["status"] == "pending", "投递前记录必须已在库里（pending）"
    assert observed["delivered_at"] is None, "投递前不得标记 delivered"
    row = DurableInterruptLog(env.SessionFactory).list_unconsumed()[0]
    assert row["status"] == "delivered"


# ══════════════════════════════════════════════════════════════════════════
# ③ 崩溃恢复：未消费记录可被列出；消费后不再列出
# ══════════════════════════════════════════════════════════════════════════


def test_unconsumed_records_survive_restart(env):
    first = env.store.record_pending(
        irq_type=APPROVAL_IRQ, agent_hash="agent-crash", run_id="run-9",
        approval_id="ap-9", outcome="granted",
    )
    second = env.store.record_pending(
        irq_type=APPROVAL_IRQ, agent_hash="agent-crash", run_id="run-10",
        approval_id="ap-10", outcome="denied",
    )
    assert first.created is True and second.created is True
    env.store.mark_delivered(first.record_id)
    env.store.mark_consumed(second.record_id)

    # 「重启」= 全新 store 实例（进程内无任何缓存）
    restarted = DurableInterruptLog(env.SessionFactory)
    rows = restarted.list_unconsumed(agent_hash="agent-crash")
    assert [r["record_id"] for r in rows] == [first.record_id]
    assert rows[0]["status"] == "delivered"
    assert rows[0]["consumed_at"] is None

    # 重投后消费：从「未消费」集合中消失
    restarted.mark_consumed(first.record_id)
    assert restarted.list_unconsumed(agent_hash="agent-crash") == []
    row = restarted.get(first.record_id)
    assert row["status"] == "consumed" and row["consumed_at"] is not None


def test_dedup_hit_reports_existing_record(env):
    first = env.store.record_pending(
        irq_type=APPROVAL_IRQ, agent_hash="a1", run_id="run-11",
        approval_id="ap-11", outcome="granted",
    )
    again = env.store.record_pending(
        irq_type=APPROVAL_IRQ, agent_hash="a1", run_id="run-11",
        approval_id="ap-11", outcome="granted",
    )
    assert first.created is True and again.created is False
    assert again.record_id == first.record_id
    # 不同 outcome 是另一条通知（不是重复）
    other = env.store.record_pending(
        irq_type=APPROVAL_IRQ, agent_hash="a1", run_id="run-11",
        approval_id="ap-11", outcome="denied",
    )
    assert other.created is True
    assert env.count() == 2


# ══════════════════════════════════════════════════════════════════════════
# ④ flag 缺省关闭：不写库、dispatch 行为逐字不变
# ══════════════════════════════════════════════════════════════════════════


def test_flag_off_keeps_in_process_path_without_db_writes(env, clean_sessions,
                                                          monkeypatch):
    monkeypatch.setenv(DURABLE_IRQ_FLAG_ENV, "0")
    assert durable_irq_enabled() is False
    controller = InterruptController(durable_log=env.store)
    ws = controller._ws_manager.get_or_create("agent-off")
    clean_sessions.append("agent-off")

    controller.dispatch(_approval_irq("agent-off", "ap-off", "granted",
                                      run_id="run-off"))
    controller.dispatch(_approval_irq("agent-off", "ap-off", "granted",
                                      run_id="run-off"))

    assert len(ws.interrupt_queue) == 2, "flag 关闭时不去重（旧行为逐字不变）"
    assert env.count() == 0, "flag 关闭时不得写 interrupt_records"


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 记录只存最小 metadata（不落消息正文）
# ══════════════════════════════════════════════════════════════════════════


def test_payload_meta_never_stores_message_body(env, clean_sessions, monkeypatch):
    controller = _controller(env, monkeypatch=monkeypatch)
    ws = controller._ws_manager.get_or_create("agent-body")
    clean_sessions.append("agent-body")

    controller.dispatch(Interrupt(
        irq_type=InterruptType.MESSAGE,
        agent_hash="agent-body",
        priority=Priority.HIGH,
        payload={
            "channel": "group",
            "group_id": "g-1",
            "trigger_content": "这是一段绝不该落库的消息正文",
            "trigger_sender": "用户",
        },
    ))
    assert len(ws.interrupt_queue) == 1

    row = DurableInterruptLog(env.SessionFactory).list_unconsumed()[0]
    assert row["payload_meta"] == {"channel": "group", "group_id": "g-1"}
    dumped = json.dumps(row, ensure_ascii=False, default=str)
    assert "绝不该落库" not in dumped
    assert "trigger_content" not in dumped


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 与 ApprovalService 通知路径的接线（真实 _notify_agent，不 mock 被测对象）
# ══════════════════════════════════════════════════════════════════════════


def test_approval_service_notification_path_uses_durable_dedup(
        env, clean_sessions, monkeypatch):
    monkeypatch.setenv(DURABLE_IRQ_FLAG_ENV, "1")
    controller = InterruptController(durable_log=env.store)
    ws = controller._ws_manager.get_or_create("agent-svc")
    clean_sessions.append("agent-svc")

    _insert_approval(env, approval_id="ap-svc", agent_hash="agent-svc",
                     run_id="run-svc")
    # _notify_agent 走 InterruptController.instance()：把单例指向本测试的实例
    monkeypatch.setattr(InterruptController, "_instance", controller)

    from services.approval_service import ApprovalService

    svc = ApprovalService(session_factory=env.SessionFactory)
    req = svc._load_required("ap-svc")

    svc._notify_agent(req, "granted")
    svc._notify_agent(req, "granted")      # 重试/重复通知

    assert len(ws.interrupt_queue) == 1, "同一审批结果只投递一次"
    rows = DurableInterruptLog(env.SessionFactory).list_unconsumed(
        agent_hash="agent-svc")
    assert len(rows) == 1
    assert rows[0]["run_id"] == "run-svc"
    assert rows[0]["approval_id"] == "ap-svc"
    assert rows[0]["outcome"] == "granted"
    assert rows[0]["status"] == "delivered"


# ══════════════════════════════════════════════════════════════════════════
# ⑦ expand 迁移：--plan 只读、--apply 只建缺失表
# ══════════════════════════════════════════════════════════════════════════


def test_r8_expand_plan_read_only_and_apply_creates_table(tmp_path):
    load_all_models(strict=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'r8b_migrate.sqlite'}")
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE interrupt_records"))
    try:
        plan = {row["name"]: row["state"] for row in sv.r8_expand_plan(engine)}
        assert plan == {"create_table.interrupt_records": "pending"}
        # --plan 只读：不建表
        with engine.connect() as conn:
            names = {r[0] for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'"))}
        assert "interrupt_records" not in names

        result = sv.apply_r8_expand(engine)
        assert result["tables_created"] == ["interrupt_records"]
        assert {row["state"] for row in sv.r8_expand_plan(engine)} == {"present"}
        # 幂等：重复 apply 不再建表
        assert sv.apply_r8_expand(engine)["tables_created"] == []
    finally:
        engine.dispose()


# ══════════════════════════════════════════════════════════════════════════
# ⑧ /ready：缺 interrupt_records ⇒ 503 + r8 expand 指引（与 r4/r7 并列）
# ══════════════════════════════════════════════════════════════════════════


def _ready_http(engine):
    import main
    from fastapi.testclient import TestClient

    original_engine = main._ready_engine
    original_storage = main._check_storage
    main._ready_engine = lambda: engine
    main._check_storage = lambda: {"ok": True, "backend": "test"}
    try:
        return TestClient(main.app, raise_server_exceptions=False).get("/ready")
    finally:
        main._ready_engine = original_engine
        main._check_storage = original_storage


def test_ready_ok_when_interrupt_ledger_present(tmp_path):
    load_all_models(strict=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'r8b_ready_ok.sqlite'}")
    Base.metadata.create_all(bind=engine)
    try:
        response = _ready_http(engine)
        assert response.status_code == 200, response.text
        checks = response.json()["checks"]
        assert checks["interrupt_ledger"]["ok"] is True
        assert checks["interrupt_ledger"]["required_tables"] == ["interrupt_records"]
        assert checks["interrupt_ledger"]["missing_tables"] == []
        assert "hint" not in checks["interrupt_ledger"]
        # 既有两项检查语义不变
        assert checks["execution_ledger"]["ok"] is True
        assert checks["approval_ledger"]["ok"] is True
        assert "r8 expand" not in response.text
    finally:
        engine.dispose()


def test_ready_503_when_interrupt_ledger_missing(tmp_path):
    load_all_models(strict=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'r8b_ready_missing.sqlite'}")
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE interrupt_records"))
    try:
        response = _ready_http(engine)
        assert response.status_code == 503, response.text
        payload = response.json()
        assert payload["status"] == "unhealthy"
        ledger = payload["checks"]["interrupt_ledger"]
        assert ledger["ok"] is False
        assert ledger["missing_tables"] == ["interrupt_records"]
        assert ledger["hint"] == (
            "需执行 `scripts/migrate_learning_runtime.py --apply` 的 r8 expand 步骤"
        )
        assert "r8 expand" in response.text
        # 其余检查仍各自成立
        assert payload["checks"]["database"]["ok"] is True
        assert payload["checks"]["schema"]["ok"] is True
        assert payload["checks"]["storage"]["ok"] is True
        assert payload["checks"]["execution_ledger"]["ok"] is True
        assert payload["checks"]["approval_ledger"]["ok"] is True
    finally:
        engine.dispose()
