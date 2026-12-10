r"""R7 / T08 commit2 契约测试：一次性消费、等待不占预留、取消失效、超时（先红）。

本文件先于实现编写，用来证明当前实现是「红」的：

1. `granted` 可以被消费两次（没有 ``consumed_at`` 原子 CAS）；
2. denied / expired / cancelled 之后没有「不得执行」的服务层证据；
3. run 取消后已 granted 未消费的审批仍可执行；
4. 审批等待期间没有任何「不占预留」的机制（也还没有等待本身）；
5. ``check_deadline`` 不会把等待中的审批标 ``expired``；
6. 拦截点不存在：无法在 ToolInvocation 写入之后、dispatch 之前按 flag 拦下工具。

设计约束：
    * **只在显式 flag 开启时生效**（``FECLAW_APPROVAL_GATE``），缺省关闭 = 旧行为；
      旧路径（无持久 run_id）不得伪造 ``waiting_approval``，直接 fail closed；
    * 等待期间不 reserve（R6 交接）；恢复执行时由现有预算块重新 consume_tool_call；
    * 夹具自带临时 SQLite，不复用 ``conftest.real_db``、不 patch ``sys.modules``；
    * MySQL 行锁 / 真并发、真实外部操作停止属未验证层，本文件不宣称已验证。
"""

import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from models.orm import Base, load_all_models  # noqa: E402
from services.approval_service import ApprovalService, ApprovalStatus  # noqa: E402
from services.execution_policy import RunBudget, RunBudgetLedger  # noqa: E402

pytestmark = pytest.mark.unit

# 门禁开关的稳定契约名（实现见 services.approval_service）。
# 用字面量而不是 import，保证本文件在实现缺失时仍能收集，从而给出逐条失败证据。
APPROVAL_GATE_ENV = "FECLAW_APPROVAL_GATE"

TARGET = "group:g1"
SHARED_PATH = "/mnt/group/g1/.share/plan.md"


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _Env:
    def __init__(self, engine, session_factory, clock):
        self.engine = engine
        self.session_factory = session_factory
        self.clock = clock

    def service(self, *, clock=None):
        svc = ApprovalService(
            session_factory=self.session_factory, clock=clock or self.clock)
        svc._write_approval_card_to_chat = lambda req: None  # noqa: SLF001
        svc.start_cleanup_loop = lambda: None  # 后台清理与本文件断言无关
        return svc

    def row(self, approval_id):
        with self.engine.connect() as conn:
            return conn.execute(
                text("SELECT * FROM approval_records WHERE approval_id = :i"),
                {"i": approval_id},
            ).mappings().one_or_none()

    def count(self, table):
        with self.engine.connect() as conn:
            return conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()


@pytest.fixture()
def env(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'approval_once.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    load_all_models(strict=True)
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    try:
        yield _Env(engine, SessionFactory, FakeClock())
    finally:
        engine.dispose()


def _ledger(clock, *, deadline=None, run_id="run-r7"):
    return RunBudgetLedger(
        RunBudget(), run_id=run_id, deadline=deadline, clock=clock,
        output_reserve_tokens=8, label="test",
    )


async def _create(svc, *, run_id="run-r7", expires_in=None):
    return await svc.create_request(
        agent_hash="abcd1234", action="file_write", target=TARGET,
        intent="改活动方案", arguments={"path": SHARED_PATH, "content": "x"},
        file_path=SHARED_PATH, file_cos_key="k", file_scope=".share",
        checksum_at_request="", run_id=run_id, expires_in=expires_in,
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


async def _grant_first(svc, *, timeout=5.0):
    pending = await _wait_pending(svc, timeout=timeout)
    await svc.grant(pending.id, decided_by="user:1")
    return pending.id


# ── ① grant 只能被消费一次 ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_grant_consumes_only_once_across_instances(env):
    svc = env.service()
    req = await _create(svc)
    await svc.grant(req.id, decided_by="user:1")
    first = svc.consume(req.id)
    assert first.status == ApprovalStatus.GRANTED
    row = env.row(req.id)
    assert row["consumed_at"] is not None
    consumed_at = row["consumed_at"]

    other = env.service()
    with pytest.raises(ValueError):
        other.consume(req.id)
    assert env.row(req.id)["consumed_at"] == consumed_at, "重复消费不得改写 consumed_at"
    assert env.row(req.id)["version"] == row["version"], "失败的重复消费不得改版本"


@pytest.mark.asyncio
async def test_pending_or_denied_cannot_be_consumed(env):
    svc = env.service()
    req = await _create(svc)
    with pytest.raises(ValueError):
        svc.consume(req.id)          # pending 不可消费
    assert env.row(req.id)["consumed_at"] is None

    await svc.deny(req.id, decided_by="user:1")
    with pytest.raises(ValueError):
        svc.consume(req.id)          # denied 不可消费
    assert env.row(req.id)["state"] == "denied"


# ── ② 取消：granted 未消费必须作废；已消费不可撤销 ─────────────────────────

@pytest.mark.asyncio
async def test_cancel_for_run_invalidates_granted_unconsumed(env):
    executed = []

    def _executor(req):  # pragma: no cover - 只用于证明「不会执行」
        executed.append(req.id)
        return "OK: wrote"

    svc = env.service()
    req = await _create(svc)
    await svc.grant(req.id, decided_by="user:1")     # granted，但尚未 consume

    other = env.service()
    cancelled = other.cancel_for_run("run-r7", reason="user_cancelled")
    assert [r.id for r in cancelled] == [req.id]
    assert env.row(req.id)["state"] == "cancelled"

    with pytest.raises(ValueError):
        other.consume(req.id)
    assert executed == [], "取消后不得执行已 grant 未消费的审批"


@pytest.mark.asyncio
async def test_cancel_for_run_does_not_revoke_already_consumed(env):
    svc = env.service()
    req = await _create(svc)
    await svc.grant(req.id, decided_by="user:1")
    svc.consume(req.id)

    cancelled = svc.cancel_for_run("run-r7")
    assert cancelled == [], "已消费的审批不能假装被撤销（副作用可能已发生）"
    assert env.row(req.id)["state"] == "granted"


@pytest.mark.asyncio
async def test_run_cancel_marks_cancelled_and_unconfirmed_is_unknown(
        env, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    # 可确认取消 → cancelled
    ledger = _ledger(env.clock)
    svc = env.service()
    task = asyncio.create_task(svc.guard_tool_dispatch(
        tool_name="file_write",
        arguments={"path": SHARED_PATH, "content": "x"},
        agent_hash="abcd1234", run_id="run-r7", logical_call_id="call-1",
        ledger=ledger, poll_interval=0.01,
    ))
    pending = await _wait_pending(svc)
    ledger.request_cancel("user_cancel")
    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is False
    assert decision.outcome == "cancelled"
    assert env.row(pending.id)["state"] == "cancelled"

    # 不可确认停止 → unknown（不宣称已停止，也不执行）
    ledger2 = _ledger(env.clock)
    svc2 = env.service()
    task2 = asyncio.create_task(svc2.guard_tool_dispatch(
        tool_name="file_write",
        arguments={"path": SHARED_PATH, "content": "y"},
        agent_hash="abcd1234", run_id="run-r7-b", logical_call_id="call-2",
        ledger=ledger2, poll_interval=0.01,
    ))
    pending2 = await _wait_pending(svc2)
    ledger2.request_cancel("user_cancel")
    ledger2.mark_cancel_unconfirmed("thread_not_stoppable")
    decision2 = await asyncio.wait_for(task2, timeout=3.0)
    assert decision2.allowed is False
    assert decision2.outcome == "unknown"
    assert env.row(pending2.id)["state"] == "cancelled"


# ── ③ 等待不占预留；grant 后才消费工具次数 ────────────────────────────────

@pytest.mark.asyncio
async def test_waiting_does_not_reserve_budget(env, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    ledger = _ledger(env.clock, deadline=env.clock() + 60)
    svc = env.service()
    task = asyncio.create_task(svc.guard_tool_dispatch(
        tool_name="file_write",
        arguments={"path": SHARED_PATH, "content": "x"},
        agent_hash="abcd1234", run_id="run-r7", logical_call_id="call-1",
        ledger=ledger, poll_interval=0.01,
    ))
    pending = await _wait_pending(svc)
    # 等待审批期间：不占 token/cost 预留，也不扣工具次数
    assert sum(float(v) for v in ledger.reserved.values()) == 0
    assert ledger.spent["tool_calls"] == 0
    assert ledger.spent["input_tokens"] == 0

    await svc.deny(pending.id, decided_by="user:1")
    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is False and decision.outcome == "denied"
    assert sum(float(v) for v in ledger.reserved.values()) == 0
    assert ledger.spent["tool_calls"] == 0


@pytest.mark.asyncio
async def test_waiting_deadline_expires_pending_and_never_executes(
        env, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    ledger = _ledger(env.clock, deadline=env.clock() + 1.0)
    svc = env.service()
    task = asyncio.create_task(svc.guard_tool_dispatch(
        tool_name="file_write",
        arguments={"path": SHARED_PATH, "content": "x"},
        agent_hash="abcd1234", run_id="run-r7", logical_call_id="call-1",
        ledger=ledger, poll_interval=0.01,
    ))
    pending = await _wait_pending(svc)
    env.clock.advance(2.0)          # 越过 run deadline
    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is False
    assert decision.outcome == "expired"
    row = env.row(pending.id)
    assert row["state"] == "expired"
    assert row["reason"] == "deadline_exceeded"
    with pytest.raises(ValueError):
        svc.consume(pending.id)


# ── ④ 拦截点：ToolInvocation 先写、grant 后才放行、flag 缺省不变 ──────────

@pytest.mark.asyncio
async def test_gate_fail_closed_without_run_id_and_no_fake_waiting(env):
    svc = env.service()
    decision = await svc.guard_tool_dispatch(
        tool_name="file_write",
        arguments={"path": SHARED_PATH, "content": "x"},
        agent_hash="abcd1234", run_id=None, logical_call_id="call-1",
    )
    # 默认关闭 → not_required；本用例显式开启后再验证 fail closed
    assert decision.allowed is True and decision.outcome == "not_required"


@pytest.mark.asyncio
async def test_gate_ignores_non_shared_resources(env, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    svc = env.service()
    for path in ("/workspace/agent/user.md", "/mnt/group/g1/.ref/readonly.md",
                 "/mnt/group/g1/.attach/a.png"):
        decision = await svc.guard_tool_dispatch(
            tool_name="file_write",
            arguments={"path": path, "content": "x"},
            agent_hash="abcd1234", run_id="run-r7", logical_call_id="call-1",
        )
        assert decision.allowed is True
        assert decision.outcome == "not_required"
    assert env.count("approval_records") == 0


@pytest.mark.asyncio
async def test_gate_unbound_run_fails_closed_without_record(env, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    svc = env.service()
    decision = await svc.guard_tool_dispatch(
        tool_name="file_write",
        arguments={"path": SHARED_PATH, "content": "x"},
        agent_hash="abcd1234", run_id=None, logical_call_id="call-1",
    )
    assert decision.allowed is False
    assert decision.outcome == "approval_unbound"
    assert env.count("approval_records") == 0, "旧路径不得伪造 waiting_approval"


@pytest.mark.asyncio
async def test_tool_invocation_written_before_approval_decision(env, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    ledger = _ledger(env.clock, deadline=env.clock() + 30)
    svc = env.service()
    task = asyncio.create_task(svc.guard_tool_dispatch(
        tool_name="file_write",
        arguments={"path": SHARED_PATH, "content": "x"},
        agent_hash="abcd1234", run_id="run-r7", logical_call_id="call-xyz",
        ledger=ledger, poll_interval=0.01,
    ))
    pending = await _wait_pending(svc)
    with env.engine.connect() as conn:
        inv = conn.execute(
            text("SELECT * FROM tool_invocations WHERE run_id = :r"),
            {"r": "run-r7"},
        ).mappings().one()
    assert inv["logical_call_id"] == "call-xyz"
    assert inv["tool_name"] == "file_write"
    assert inv["status"] == "approval_pending"
    assert env.row(pending.id)["invocation_id"] == inv["invocation_id"]

    await svc.grant(pending.id, decided_by="user:1")
    decision = await asyncio.wait_for(task, timeout=3.0)
    assert decision.allowed is True and decision.outcome == "granted"
    assert env.row(pending.id)["consumed_at"] is not None


# ── ⑤ AgentExecutor 拦截点（flag 缺省关闭 = 旧行为）───────────────────────

def _make_executor(ledger):
    from services.agent_executor import AgentExecutor
    from services.execution_context import build_context

    tools = MagicMock()
    tools._truncate_tool_result = AsyncMock(
        side_effect=lambda result, tool_name, tool_args, call_id=None: result)
    ctx = build_context(
        "42", "abcd1234", "web", policy_mode="full",
        budget=ledger.budget, budget_ledger=ledger, deadline=ledger.deadline,
    )
    executor = AgentExecutor(agent_hash="abcd1234", tools=tools,
                             execution_context=ctx)
    profile = MagicMock()
    profile.status = "ready"
    profile.sr_enabled = False
    profile.name = "T"
    profile.description = ""
    executor._agent_profile = profile
    executor._refresh_agent_profile = MagicMock()
    executor.execute_tool = AsyncMock(return_value="OK: wrote")
    return executor


def _tool_stream(path=SHARED_PATH):
    """第一轮返回一次 file_write 工具调用，第二轮正常结束。"""
    calls = {"n": 0}

    async def _stream(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            yield {
                "type": "done",
                "content": "",
                "tool_calls": [{
                    "id": "call-exec-1",
                    "function": {
                        "name": "file_write",
                        "arguments": json.dumps({"path": path, "content": "x"}),
                    },
                }],
            }
        else:
            yield {"type": "token", "content": "done"}
            yield {"type": "done", "content": "done", "tool_calls": None}
    return _stream


async def _collect(executor, stream_func):
    steps = []
    with patch("services.agent_executor.llm_service") as mock_llm:
        mock_llm.estimate_tokens = MagicMock(return_value=10)
        mock_llm.chat_with_tools_stream = stream_func
        with patch.object(executor, "_get_tool_definitions", return_value=[]):
            with patch("services.agent_executor.SmartRouter") as MockSR:
                MockSR.return_value.route = AsyncMock(return_value=MagicMock(
                    direct_reply=None, buffer_msg=None, thinking=False,
                    prefetch=[], inject_rules=[],
                ))
                with patch("services.vector_search_service.VectorSearchService") as MockVS:
                    MockVS.return_value.search_public_with_quality = AsyncMock(return_value=[])
                    with patch("services.interrupt_controller.InterruptController") as IC:
                        IC.instance.return_value.consume_pending_messages = MagicMock(return_value=[])
                        async for step in executor.chat_with_tools(
                                [{"role": "user", "content": "hi"}]):
                            steps.append(step)
    return steps


@pytest.fixture()
def inject_service(env, monkeypatch):
    svc = env.service()
    monkeypatch.setattr(ApprovalService, "_instance", svc)
    return svc


@pytest.mark.asyncio
async def test_executor_gate_off_keeps_old_behavior(inject_service, env, monkeypatch):
    monkeypatch.delenv(APPROVAL_GATE_ENV, raising=False)
    ledger = _ledger(env.clock)
    executor = _make_executor(ledger)
    await _collect(executor, _tool_stream())
    executor.execute_tool.assert_called_once()
    assert env.count("approval_records") == 0, "flag 关闭时不得写审批记录（旧行为不变）"


@pytest.mark.asyncio
async def test_executor_gate_on_waits_for_grant_then_dispatches(
        inject_service, env, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    ledger = _ledger(env.clock)
    executor = _make_executor(ledger)

    granter = asyncio.create_task(_grant_first(inject_service))
    await _collect(executor, _tool_stream())
    approval_id = await asyncio.wait_for(granter, timeout=5.0)

    executor.execute_tool.assert_called_once()
    row = env.row(approval_id)
    assert row["state"] == "granted"
    assert row["consumed_at"] is not None, "放行前必须 CAS 消费，只能执行一次"


@pytest.mark.asyncio
async def test_executor_gate_on_denied_does_not_dispatch(
        inject_service, env, monkeypatch):
    monkeypatch.setenv(APPROVAL_GATE_ENV, "1")
    ledger = _ledger(env.clock)
    executor = _make_executor(ledger)

    async def _deny_first():
        pending = await _wait_pending(inject_service)
        await inject_service.deny(pending.id, decided_by="user:1", reason="不要改")
        return pending.id

    denier = asyncio.create_task(_deny_first())
    await _collect(executor, _tool_stream())
    approval_id = await asyncio.wait_for(denier, timeout=5.0)

    executor.execute_tool.assert_not_called()
    assert env.row(approval_id)["state"] == "denied"
    assert env.row(approval_id)["consumed_at"] is None
