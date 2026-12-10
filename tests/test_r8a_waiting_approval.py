r"""R8a —— ``/ready`` 审批表门禁 + ``waiting_approval`` 的 run 状态持久化。

本文件按「先红后绿」编写，分两批：

commit1（``/ready`` 审批表检查）
--------------------------------
R7 把 ``approval_records`` 建成 DB 权威（``apply_r7_expand``），但 ``/ready`` 仍只
检查 R4 的两张账本表：生产库若跑了旧迁移却没跑 r7 expand，``/ready`` 仍返回 ready，
R7 的审批路径一旦接流量就会在运行时炸 —— 与 A.9.1 同类的静默失效缺口。

* 三张表（``agent_runs`` / ``tool_invocations`` / ``approval_records``）齐 ⇒
  200 / ``status == "ready"``，正常路径只多一项 ``approval_ledger`` 检查、不带迁移
  指引，且既有 ``execution_ledger`` 的 ``required_tables``（R4 两张）保持不变；
* 缺 ``approval_records`` ⇒ 503，JSON 明确写「需执行
  `scripts/migrate_learning_runtime.py --apply` 的 r7 expand 步骤」，``missing_tables``
  点名缺的表；
* 缺 ``agent_runs`` ⇒ 仍 503（证明不是把 R4 检查替换掉）；
* 响应不泄漏凭证 / DSN / 异常文本 / 堆栈（只回异常**类名**）。

全部使用临时 SQLite + 被 patch 的 ``_ready_engine`` / ``_check_storage``，不进入
lifespan、不跑启动期 DDL、不连生产库。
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
from models.agent_execution import AgentRun  # noqa: E402
from services import execution_store as es  # noqa: E402
from services.approval_service import ApprovalService  # noqa: E402
from services.execution_policy import (  # noqa: E402
    BudgetExceeded,
    RunBudget,
    RunBudgetLedger,
)

pytestmark = pytest.mark.unit

R4_TABLES = ("agent_runs", "tool_invocations")
R7_TABLES = ("approval_records",)

APPROVAL_GATE_ENV = "FECLAW_APPROVAL_GATE"
TARGET = "group:g1"
SHARED_PATH = "/mnt/group/g1/.share/plan.md"


def _build_engine(tmp_path, drop=()):
    """建一个「已跑过 r4/r7 expand」的临时 SQLite（全部模型表），再按需 DROP。"""
    load_all_models(strict=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'r8a_ready.sqlite'}")
    Base.metadata.create_all(bind=engine)
    if drop:
        with engine.begin() as conn:
            for table in drop:
                conn.execute(text(f"DROP TABLE {table}"))
    return engine


def _ready_http(engine):
    """用 TestClient 请求 /ready；不进入 lifespan，因此不会跑启动期 DDL/admin 重置。"""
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


def _assert_no_secret_leak(body: str):
    for secret_hint in ("password", "mysql+pymysql", "sqlite:/", "Traceback",
                        "SELECT 1", "conn.execute"):
        assert secret_hint not in body, f"/ready 泄露了内部信息: {secret_hint}"


# ── ① 三张表齐 ⇒ ready（结构只多一项 approval_ledger）─────────────────────

def test_ready_when_all_ledger_and_approval_tables_present(tmp_path):
    engine = _build_engine(tmp_path, drop=())
    try:
        response = _ready_http(engine)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "ready"

        checks = payload["checks"]
        # 既有四项检查仍在、仍 ok
        assert checks["database"]["ok"] is True
        assert checks["schema"]["ok"] is True
        assert checks["storage"]["ok"] is True
        # R4 账本检查语义不变：required_tables 仍是那两张
        assert checks["execution_ledger"]["ok"] is True
        assert checks["execution_ledger"]["required_tables"] == list(R4_TABLES)
        assert checks["execution_ledger"]["missing_tables"] == []
        # 新增的审批表检查：表齐 ⇒ ok、无迁移指引
        assert checks["approval_ledger"]["ok"] is True
        assert checks["approval_ledger"]["required_tables"] == list(R7_TABLES)
        assert checks["approval_ledger"]["missing_tables"] == []
        assert "hint" not in checks["approval_ledger"]
        assert "r7 expand" not in response.text
        _assert_no_secret_leak(response.text)
    finally:
        engine.dispose()


# ── ② 缺 approval_records ⇒ 503 + r7 expand 指引 ──────────────────────────

def test_ready_503_when_approval_records_missing(tmp_path):
    engine = _build_engine(tmp_path, drop=("approval_records",))
    try:
        response = _ready_http(engine)
        assert response.status_code == 503, response.text
        payload = response.json()
        assert payload["status"] == "unhealthy"

        approval = payload["checks"]["approval_ledger"]
        assert approval["ok"] is False
        assert approval["missing_tables"] == ["approval_records"]
        assert approval["required_tables"] == list(R7_TABLES)
        assert approval["hint"] == (
            "需执行 `scripts/migrate_learning_runtime.py --apply` 的 r7 expand 步骤"
        )

        body = response.text
        assert "scripts/migrate_learning_runtime.py --apply" in body
        assert "r7 expand" in body
        assert "需执行" in body
        _assert_no_secret_leak(body)

        # 其余检查仍各自成立：是新增这一项把 ready 挡成 503，不是别的回归
        assert payload["checks"]["database"]["ok"] is True
        assert payload["checks"]["schema"]["ok"] is True
        assert payload["checks"]["storage"]["ok"] is True
        assert payload["checks"]["execution_ledger"]["ok"] is True
    finally:
        engine.dispose()


# ── ③ 缺 agent_runs 仍 503（R4 检查没有被替换掉）──────────────────────────

def test_ready_503_when_agent_runs_missing_even_if_approval_present(tmp_path):
    engine = _build_engine(tmp_path, drop=("agent_runs",))
    try:
        response = _ready_http(engine)
        assert response.status_code == 503, response.text
        payload = response.json()
        ledger = payload["checks"]["execution_ledger"]
        assert ledger["ok"] is False
        assert "agent_runs" in ledger["missing_tables"]
        assert "r4 expand" in ledger["hint"]
        # 审批表在，所以这一项不该误红
        assert payload["checks"]["approval_ledger"]["ok"] is True
        _assert_no_secret_leak(response.text)
    finally:
        engine.dispose()


# ── ④ DB 不可达 ⇒ 两项账本检查都 skipped（不误报成“表缺失”）────────────────

def test_ready_skips_ledger_checks_when_database_unreachable():
    import tempfile

    from sqlalchemy import create_engine as _create_engine

    bad_engine = _create_engine(
        f"sqlite:///{tempfile.mkdtemp(prefix='r8a-bad-')}/missing_dir/db.sqlite3"
    )
    response = _ready_http(bad_engine)
    assert response.status_code == 503, response.text
    payload = response.json()
    assert payload["checks"]["execution_ledger"]["skipped"] is True
    assert payload["checks"]["approval_ledger"]["skipped"] is True
    _assert_no_secret_leak(response.text)


# ═══════════════════ commit2：waiting_approval 的 run 状态持久化 ═══════════════════
#
# 设计约束（逐条对应委派要求）：
# * 只有显式注入 ``ExecutionStore`` **且**调用方给出 run version/owner 时才启用；
#   缺省不改变现有执行路径，也不凭空虚构 waiting（当前没有 Runner）。
# * ``running → waiting_approval`` 用条件 UPDATE + version/lease_owner 校验；
#   进入等待释放 DB lease（不占长事务/行锁），owner 保留为单写者身份。
# * 恢复是同一 owner 的显式续期：version 继续 +1（单调）、lease 续期；重复恢复
#   因 version 已前进而失败，只生效一次。
# * ``cancel_requested`` 优先于 waiting 恢复（专用异常），终态不可回到 waiting/running。
# * 等待期间不产生模型/工具调用、不占预算预留；恢复后由既有 dispatch 预算块按
#   剩余预算扣费（本文件用真实 RunBudgetLedger 验证）。
# * SQLite 条件 UPDATE 只是「单写者」证据；MySQL 行锁/真并发属未验证层。


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _WaitingEnv:
    def __init__(self, engine, SessionFactory, clock):
        self.engine = engine
        self.SessionFactory = SessionFactory
        self.clock = clock
        self.store = es.ExecutionStore(SessionFactory)

    def run_row(self, run_id):
        session = self.SessionFactory()
        try:
            run = session.query(AgentRun).filter(
                AgentRun.run_id == run_id).one_or_none()
            if run is None:
                return None
            return {c.name: getattr(run, c.name) for c in AgentRun.__table__.columns}
        finally:
            session.close()

    def approval_row(self, approval_id):
        with self.engine.connect() as conn:
            return conn.execute(
                text("SELECT * FROM approval_records WHERE approval_id = :i"),
                {"i": approval_id},
            ).mappings().one_or_none()

    def count(self, table):
        with self.engine.connect() as conn:
            return conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()

    def service(self, *, with_store=True):
        kwargs = {"session_factory": self.SessionFactory, "clock": self.clock}
        if with_store:
            kwargs["execution_store"] = es.ExecutionStore(self.SessionFactory)
        svc = ApprovalService(**kwargs)
        svc._write_approval_card_to_chat = lambda req: None  # noqa: SLF001
        svc.start_cleanup_loop = lambda: None  # 后台清理与本文件断言无关
        return svc


@pytest.fixture()
def wenv(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r8a_waiting.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    load_all_models(strict=True)
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(
        bind=engine, autocommit=False, autoflush=False)
    try:
        yield _WaitingEnv(engine, SessionFactory, FakeClock())
    finally:
        engine.dispose()


def _make_run(wenv, *, client_request_id="req-r8a-1", owner="worker-a"):
    """accept → claim，返回 (run_id, claim 后 version)。"""
    accepted = wenv.store.accept_run(
        user_id="42", agent_hash="abcd1234", channel="web",
        client_request_id=client_request_id,
        request_payload={"message": "hi"}, session_id="s-r8a",
    )
    claimed = wenv.store.claim_run(
        run_id=accepted.run_id, expected_version=1, owner=owner,
        lease_seconds=60.0,
    )
    return accepted.run_id, claimed.version


def _ledger(wenv, *, deadline=None, run_id="run-r8a", **budget):
    return RunBudgetLedger(
        RunBudget(**budget) if budget else RunBudget(),
        run_id=run_id,
        deadline=deadline if deadline is not None else wenv.clock() + 60,
        clock=wenv.clock,
        output_reserve_tokens=8,
        label="r8a",
    )


async def _wait_pending(svc, *, timeout=5.0, task=None):
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if task is not None and task.done():
            exc = task.exception()
            if exc is not None:
                raise AssertionError(f"门禁任务提前失败: {exc!r}") from exc
        rows = svc.list_by_target(TARGET)
        if rows:
            return rows[0]
        await asyncio.sleep(0.005)
    raise AssertionError("审批记录在超时内没有出现")


async def _start_gate(svc, wenv, run_id, version, *, ledger=None,
                      owner="worker-a", expires_in=None):
    return asyncio.create_task(svc.guard_tool_dispatch(
        tool_name="file_write",
        arguments={"path": SHARED_PATH, "content": "x"},
        agent_hash="abcd1234",
        run_id=run_id,
        logical_call_id="call-r8a-1",
        ledger=ledger if ledger is not None else _ledger(wenv),
        poll_interval=0.01,
        expires_in=expires_in,
        run_expected_version=version,
        run_owner=owner,
    ))


# ── ⑤ waiting 可持久化、跨实例可读、前置条件严格 ──────────────────────────

def test_waiting_state_persists_and_is_readable_across_instances(wenv):
    run_id, version = _make_run(wenv)
    result = wenv.store.enter_waiting_approval(
        run_id=run_id, expected_version=version, owner="worker-a")
    assert result.state == es.WAITING_APPROVAL
    assert result.version == version + 1

    row = wenv.run_row(run_id)
    assert row["state"] == "waiting_approval"
    assert row["version"] == version + 1
    assert row["lease_until"] is None, "等待期间不持有 DB lease"
    assert row["lease_owner"] == "worker-a", "owner 保留为单写者身份"

    # 另一个 ExecutionStore 实例（新 session）读到同一持久状态
    other = es.ExecutionStore(wenv.SessionFactory)
    view = other.get_by_request(
        user_id="42", agent_hash="abcd1234", channel="web",
        client_request_id="req-r8a-1",
    )
    assert view is not None
    assert view.state == "waiting_approval"
    assert view.version == version + 1

    # 负对照：owner 不符 / 版本过期 一律拒绝且不改版本
    with pytest.raises(es.LeaseInvalid):
        wenv.store.enter_waiting_approval(
            run_id=run_id, expected_version=version + 1, owner="worker-b")
    with pytest.raises(es.StaleVersion):
        wenv.store.enter_waiting_approval(
            run_id=run_id, expected_version=version, owner="worker-a")
    assert wenv.run_row(run_id)["version"] == version + 1

    # 未 claim 的 queued run 不能直接进入 waiting
    queued = wenv.store.accept_run(
        user_id="42", agent_hash="abcd1234", channel="web",
        client_request_id="req-r8a-queued", request_payload={"m": 2},
    )
    with pytest.raises(es.InvalidTransition):
        wenv.store.enter_waiting_approval(
            run_id=queued.run_id, expected_version=1, owner="worker-a")


def test_resume_renews_lease_and_version_is_monotonic(wenv):
    run_id, version = _make_run(wenv)
    entered = wenv.store.enter_waiting_approval(
        run_id=run_id, expected_version=version, owner="worker-a")
    waiting_version = entered.version

    resumed = wenv.store.resume_waiting_approval(
        run_id=run_id, expected_version=waiting_version, owner="worker-a")
    assert resumed.state == es.RUNNING
    assert resumed.version == waiting_version + 1
    assert resumed.lease_until is not None, "恢复时显式续期 lease"

    row = wenv.run_row(run_id)
    assert row["state"] == "running"
    assert row["version"] == waiting_version + 1
    assert row["version"] > waiting_version > version, "version 单调递增"

    # 重复恢复只生效一次：第二次因 version 前进被拒，不再改版本
    with pytest.raises(es.StaleVersion):
        wenv.store.resume_waiting_approval(
            run_id=run_id, expected_version=waiting_version, owner="worker-a")
    assert wenv.run_row(run_id)["version"] == waiting_version + 1

    # 终态：可正常 finish；终态不可回到 waiting / running
    finished = wenv.store.finish_run(
        run_id=run_id, expected_version=waiting_version + 1, owner="worker-a",
        outcome=es.SUCCEEDED,
    )
    assert finished.applied is True
    terminal_version = finished.version
    with pytest.raises(es.InvalidTransition):
        wenv.store.enter_waiting_approval(
            run_id=run_id, expected_version=terminal_version, owner="worker-a")
    with pytest.raises(es.InvalidTransition):
        wenv.store.resume_waiting_approval(
            run_id=run_id, expected_version=terminal_version, owner="worker-a")
    assert wenv.run_row(run_id)["state"] == "succeeded"


# ── ⑥ 取消优先于 waiting 恢复 ─────────────────────────────────────────────

def test_cancel_requested_precedes_waiting_resume(wenv):
    run_id, version = _make_run(wenv)
    entered = wenv.store.enter_waiting_approval(
        run_id=run_id, expected_version=version, owner="worker-a")
    waiting_version = entered.version

    cancelled = wenv.store.request_cancel_run(
        run_id=run_id, expected_version=waiting_version, owner="worker-a",
        reason="user_cancelled",
    )
    assert cancelled.applied is True
    assert cancelled.state == es.CANCEL_REQUESTED
    cancel_version = wenv.run_row(run_id)["version"]

    with pytest.raises(es.CancelPrecedesResume):
        wenv.store.resume_waiting_approval(
            run_id=run_id, expected_version=cancel_version, owner="worker-a")
    row = wenv.run_row(run_id)
    assert row["state"] == "cancel_requested"
    assert row["version"] == cancel_version, "被拒的恢复不得改版本"

    # 重复取消幂等：不再改 version，也不把 cancel_requested 改回去
    again = wenv.store.request_cancel_run(
        run_id=run_id, expected_version=cancel_version, owner="worker-a")
    assert again.applied is False
    assert wenv.run_row(run_id)["version"] == cancel_version

    # cancel_requested 同样不可回到 waiting
    with pytest.raises(es.InvalidTransition):
        wenv.store.enter_waiting_approval(
            run_id=run_id, expected_version=cancel_version, owner="worker-a")


# ── ⑦ 门禁接线：create → waiting、grant → running、等待不占预留 ─────────────

@pytest.mark.asyncio
async def test_gate_enters_waiting_then_grant_resumes_once(wenv, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    svc = wenv.service()
    ledger = _ledger(wenv)
    run_id, version = _make_run(wenv)

    task = await _start_gate(svc, wenv, run_id, version, ledger=ledger)
    pending = await _wait_pending(svc, task=task)

    row = wenv.run_row(run_id)
    assert row["state"] == "waiting_approval"
    assert row["version"] == version + 1
    # 等待期间：不产生模型/工具调用、不占 token/cost 预留、不扣工具次数
    assert wenv.count("tool_invocations") == 1, "只应有一条审批前登记的调用"
    assert sum(float(v) for v in ledger.reserved.values()) == 0
    assert ledger.spent["tool_calls"] == 0
    assert ledger.spent["input_tokens"] == 0

    await svc.grant(pending.id, decided_by="user:1")
    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is True
    assert decision.outcome == "granted"

    row = wenv.run_row(run_id)
    assert row["state"] == "running"
    assert row["version"] == version + 2, "恢复只 +1，且只会发生一次"
    assert row["lease_until"] is not None
    approval = wenv.approval_row(pending.id)
    assert approval["state"] == "granted"
    assert approval["consumed_at"] is not None

    # 重复恢复：不生效、不改版本
    with pytest.raises(es.StaleVersion):
        wenv.store.resume_waiting_approval(
            run_id=run_id, expected_version=version + 1, owner="worker-a")
    assert wenv.run_row(run_id)["version"] == version + 2

    # 审批消费仍然只有一次（R7 的 consume CAS 仍是唯一门）
    with pytest.raises(ValueError):
        svc.consume(pending.id)


@pytest.mark.asyncio
async def test_gate_denied_resumes_run_but_never_executes(wenv, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    svc = wenv.service()
    run_id, version = _make_run(wenv)

    task = await _start_gate(svc, wenv, run_id, version)
    pending = await _wait_pending(svc, task=task)
    await svc.deny(pending.id, decided_by="user:1", reason="不要改")

    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is False
    assert decision.outcome == "denied"
    row = wenv.run_row(run_id)
    assert row["state"] == "running", "拒绝一次工具审批不终止整个 run"
    assert row["version"] == version + 2
    assert wenv.approval_row(pending.id)["consumed_at"] is None


@pytest.mark.asyncio
async def test_gate_timeout_expires_approval_and_resumes_run(wenv, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    svc = wenv.service()
    run_id, version = _make_run(wenv)

    task = await _start_gate(svc, wenv, run_id, version, expires_in=5.0)
    pending = await _wait_pending(svc, task=task)
    wenv.clock.advance(10.0)          # 越过审批 expires_at

    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is False
    assert decision.outcome == "expired"
    approval = wenv.approval_row(pending.id)
    assert approval["state"] == "expired"
    assert approval["decided_at"] is not None
    # 审批过期只让本次工具不执行；run 恢复 running
    assert wenv.run_row(run_id)["state"] == "running"
    assert wenv.run_row(run_id)["version"] == version + 2


@pytest.mark.asyncio
async def test_gate_run_cancel_wins_over_pending_and_granted(wenv, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    svc = wenv.service()
    ledger = _ledger(wenv)
    run_id, version = _make_run(wenv)

    task = await _start_gate(svc, wenv, run_id, version, ledger=ledger)
    pending = await _wait_pending(svc, task=task)
    ledger.request_cancel()           # run 取消请求（内存账本）

    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is False
    assert decision.outcome == "cancelled"
    assert wenv.approval_row(pending.id)["state"] == "cancelled"
    row = wenv.run_row(run_id)
    assert row["state"] == "cancel_requested"
    with pytest.raises(es.CancelPrecedesResume):
        wenv.store.resume_waiting_approval(
            run_id=run_id, expected_version=row["version"], owner="worker-a")


@pytest.mark.asyncio
async def test_cancel_precedes_a_concurrent_grant(wenv, monkeypatch):
    """run 取消与 grant 竞争时：grant 不得被消费/执行。"""
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    svc = wenv.service()
    run_id, version = _make_run(wenv)

    task = await _start_gate(svc, wenv, run_id, version)
    pending = await _wait_pending(svc, task=task)
    wenv.store.request_cancel_run(
        run_id=run_id, expected_version=version + 1, owner="worker-a",
        reason="user_cancelled",
    )
    await svc.grant(pending.id, decided_by="user:1")   # 人已经点了通过

    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is False
    assert decision.outcome == "cancelled"
    approval = wenv.approval_row(pending.id)
    assert approval["state"] == "cancelled"
    assert approval["consumed_at"] is None, "取消优先：已 granted 的审批也不得被消费"
    assert wenv.run_row(run_id)["state"] == "cancel_requested"


@pytest.mark.asyncio
async def test_no_store_injection_keeps_old_path_without_fake_waiting(
        wenv, monkeypatch):
    """缺省不注入 store：即使调用方给了 version/owner，也不虚构 waiting。"""
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    svc = wenv.service(with_store=False)
    run_id, version = _make_run(wenv)

    task = await _start_gate(svc, wenv, run_id, version)
    pending = await _wait_pending(svc, task=task)
    row = wenv.run_row(run_id)
    assert row["state"] == "running", "未注入 store 时不得写 waiting_approval"
    assert row["version"] == version

    await svc.deny(pending.id, decided_by="user:1")
    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is False and decision.outcome == "denied"
    row = wenv.run_row(run_id)
    assert row["state"] == "running" and row["version"] == version


@pytest.mark.asyncio
async def test_resume_charges_from_remaining_budget_after_wait(
        wenv, monkeypatch):
    """等待期间不占预留；恢复放行后按剩余预算扣费（预算不足则拒绝）。"""
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    svc = wenv.service()
    ledger = _ledger(wenv, max_tool_calls=1)
    run_id, version = _make_run(wenv)

    task = await _start_gate(svc, wenv, run_id, version, ledger=ledger)
    pending = await _wait_pending(svc, task=task)
    assert ledger.effective_remaining("tool_calls") == 1
    assert sum(float(v) for v in ledger.reserved.values()) == 0

    await svc.grant(pending.id, decided_by="user:1")
    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is True

    # 放行后既有 dispatch 预算块按当前剩余预算扣 1 次；再扣即超预算
    ledger.consume_tool_call()
    assert ledger.spent["tool_calls"] == 1
    with pytest.raises(BudgetExceeded):
        ledger.consume_tool_call()
