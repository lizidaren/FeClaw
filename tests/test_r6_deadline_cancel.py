"""R6 / T07 commit2 目标契约测试：截止时间与取消（先于实现编写）。

覆盖：
1. 根任务 deadline 覆盖模型调用与工具执行；到点产出明确终态（不是普通 final）。
2. deadline 传给 child 时只能更早，不能延长父 deadline。
3. 取消请求 ≠ 已停止：`cancel_requested` 不是终态；不可确认停止的 child 必须标 unknown。
4. 取消父任务后，受管理进程被确认终止、无残留写文件；不可确认的进程只能标 unknown。
5. 消费者断开（生成器 close）会请求取消并等待清理，但仍区分 cancelled / unknown。

约束：不连真实模型/DB/网络；时间用可注入 FakeClock；受管理进程用本机 python 子进程
（Windows 可验证 terminate/kill 行为）。Linux 前台 bwrap 执行路径不可取消，属未验证层。
"""

import asyncio
import os
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.execution_policy import (
    BudgetExceeded,
    PolicyError,
    RunBudget,
    RunBudgetLedger,
)

pytestmark = pytest.mark.unit


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _ledger(*, budget=None, clock=None, deadline=None, output_reserve_tokens=8):
    return RunBudgetLedger(
        budget=budget if budget is not None else RunBudget(),
        run_id="run-r6",
        deadline=deadline,
        clock=clock or FakeClock(),
        output_reserve_tokens=output_reserve_tokens,
        label="test",
    )


def _make_executor(ledger):
    from services.agent_executor import AgentExecutor
    from services.execution_context import build_context

    tools = MagicMock()
    tools._truncate_tool_result = AsyncMock(
        side_effect=lambda result, tool_name, tool_args, call_id=None: result)
    ctx = build_context(
        "42", "abcd", "web", policy_mode="full",
        budget=ledger.budget, budget_ledger=ledger, deadline=ledger.deadline,
    )
    executor = AgentExecutor(agent_hash="abcd", tools=tools, execution_context=ctx)
    profile = MagicMock()
    profile.status = "ready"
    profile.sr_enabled = False
    profile.name = "T"
    profile.description = ""
    executor._agent_profile = profile
    executor._refresh_agent_profile = MagicMock()
    return executor


async def _collect_steps(executor, stream_func, *, estimate=10):
    steps = []
    with ExitStack() as stack:
        mock_llm = stack.enter_context(patch("services.agent_executor.llm_service"))
        mock_llm.estimate_tokens = MagicMock(return_value=estimate)
        mock_llm.chat_with_tools_stream = stream_func
        stack.enter_context(patch.object(executor, "_get_tool_definitions", return_value=[]))
        MockSR = stack.enter_context(patch("services.agent_executor.SmartRouter"))
        MockSR.return_value.route = AsyncMock(return_value=MagicMock(
            direct_reply=None, buffer_msg=None, thinking=False,
            prefetch=[], inject_rules=[],
        ))
        MockVS = stack.enter_context(patch("services.vector_search_service.VectorSearchService"))
        MockVS.return_value.search_public_with_quality = AsyncMock(return_value=[])
        IC = stack.enter_context(patch("services.interrupt_controller.InterruptController"))
        IC.instance.return_value.consume_pending_messages = MagicMock(return_value=[])
        stack.enter_context(patch.object(executor, "_validate_path_with_hint", return_value=None))
        stack.enter_context(patch("models.database.SessionLocal", return_value=MagicMock()))
        async for step in executor.chat_with_tools([{"role": "user", "content": "hi"}]):
            steps.append(step)
    return steps


def _llm_ok(text="hello"):
    async def _stream(*args, **kwargs):
        yield {"type": "token", "content": text}
        yield {"type": "done", "content": text, "tool_calls": None}
    return _stream


def _terminals(steps):
    return [s for s in steps if s.step_type in ("terminal", "error")]


# ─────────────────────────────────────────────
# A. deadline
# ─────────────────────────────────────────────

class TestDeadline:

    def test_ledger_deadline_is_enforced_with_injected_clock(self):
        clock = FakeClock(1000.0)
        ledger = _ledger(deadline=1005.0, clock=clock)
        clock.advance(6.0)
        with pytest.raises(BudgetExceeded) as exc:
            ledger.check_deadline()
        assert exc.value.dimension == "seconds"
        assert ledger.state == "exhausted"

    @pytest.mark.asyncio
    async def test_deadline_stops_before_model_call(self):
        clock = FakeClock(1000.0)
        ledger = _ledger(deadline=1000.5, clock=clock,
                         budget=RunBudget(max_input_tokens=100000, max_output_tokens=100000))
        clock.advance(1.0)  # 已过 deadline
        called = {"n": 0}

        async def _stream(*args, **kwargs):  # pragma: no cover
            called["n"] += 1
            yield {"type": "done", "content": "", "tool_calls": None}

        steps = await _collect_steps(_make_executor(ledger), _stream)
        assert called["n"] == 0, "deadline 到点不得再发起模型调用"
        term = _terminals(steps)[0]
        assert term.metadata.get("error_code") == "deadline_exceeded"
        assert term.metadata.get("outcome") in ("failed", "partial")
        assert term.metadata.get("terminal") is True

    @pytest.mark.asyncio
    async def test_inflight_model_call_is_cut_by_deadline_and_marked_unknown(self):
        clock = FakeClock(1000.0)
        ledger = _ledger(deadline=1000.05, clock=clock,
                         budget=RunBudget(max_input_tokens=100000, max_output_tokens=100000))

        async def _slow_stream(*args, **kwargs):
            await asyncio.sleep(5)
            yield {"type": "done", "content": "", "tool_calls": None}

        steps = await asyncio.wait_for(
            _collect_steps(_make_executor(ledger), _slow_stream), timeout=3.0)
        term = _terminals(steps)[0]
        assert term.metadata.get("error_code") == "deadline_exceeded"
        assert term.metadata.get("effect_state") == "unknown", (
            "在途模型调用被中止时上游是否计费无法确认，必须标 unknown")
        assert ledger.usage_unknown is True, "被中止的调用 usage 未知，不得当 0"

    def test_child_deadline_cannot_extend_parent(self):
        parent = _ledger(deadline=1005.0)
        with pytest.raises(PolicyError) as exc:
            parent.child(deadline=1005.5)
        assert exc.value.reason == "policy_escalation"

    def test_child_budget_seconds_never_exceed_parent_remaining(self):
        clock = FakeClock(1000.0)
        parent = _ledger(deadline=1005.0, clock=clock)
        clock.advance(4.0)
        budget = parent.child_remaining_budget(max_seconds=600)
        assert budget.max_seconds is not None and budget.max_seconds <= 1.0 + 1e-9

    def test_expired_deadline_blocks_new_calls_including_background_child(self):
        """deadline 覆盖后台记忆/提炼与 child：到点后不得再开始新的模型调用。"""
        clock = FakeClock(1000.0)
        parent = _ledger(deadline=1001.0, clock=clock)
        child = parent.child(label="background:session_memory", background=True)
        clock.advance(5.0)
        with pytest.raises(BudgetExceeded) as exc:
            child.reserve_model_call(input_tokens=10)
        assert exc.value.dimension == "seconds"


# ─────────────────────────────────────────────
# B. 取消请求 ≠ 已停止
# ─────────────────────────────────────────────

class TestCancelSemantics:

    def test_cancel_request_is_not_a_terminal_state(self):
        ledger = _ledger()
        ledger.request_cancel("user_cancel")
        assert ledger.compute_cancel_outcome() == "cancel_requested"
        assert ledger.state == "cancel_requested"

        assert ledger.mark_cancelled() == "cancelled"
        assert ledger.compute_cancel_outcome() == "cancelled"

    def test_unconfirmable_child_forces_unknown(self):
        parent = _ledger()
        child = parent.child()
        parent.request_cancel("parent_cancel")
        child.mark_cancel_unconfirmed("thread_not_stoppable")
        assert parent.compute_cancel_outcome() == "unknown"
        assert parent.mark_cancelled() == "unknown"
        assert parent.state == "unknown"

    @pytest.mark.asyncio
    async def test_executor_emits_explicit_cancel_terminal(self):
        ledger = _ledger(budget=RunBudget(max_input_tokens=100000, max_output_tokens=100000))
        ledger.request_cancel("runner_cancel")
        steps = await _collect_steps(_make_executor(ledger), _llm_ok())
        term = _terminals(steps)[0]
        assert term.metadata.get("error_code") == "cancel_requested"
        assert term.metadata.get("outcome") in ("cancelled", "unknown")
        assert term.metadata.get("terminal") is True


# ─────────────────────────────────────────────
# C. 受管理进程：取消后无残留；不可确认只能 unknown
# ─────────────────────────────────────────────

class TestManagedProcesses:

    def _spawn_writer(self, path: str, delay: float = 1.5):
        code = (
            "import time, pathlib, sys\n"
            f"time.sleep({delay})\n"
            f"pathlib.Path({path!r}).write_text('residual-write', encoding='utf-8')\n"
        )
        return subprocess.Popen([sys.executable, "-c", code])

    def test_cancel_terminates_managed_process_and_leaves_no_residual_write(self):
        from services.sandbox_manager import (
            managed_process_snapshot,
            register_managed_process,
            terminate_managed_processes_for_run,
        )

        tmpdir = tempfile.mkdtemp(prefix="r6-managed-")
        marker = os.path.join(tmpdir, "residual.txt")
        process = self._spawn_writer(marker, delay=1.5)
        register_managed_process(process, run_id="run-cancel", label="test-writer")
        try:
            assert any(e["run_id"] == "run-cancel" for e in managed_process_snapshot())
            result = terminate_managed_processes_for_run("run-cancel", timeout=3.0)
            assert result["outcome"] == "cancelled"
            assert result["confirmed_count"] == 1
            assert result["unknown_count"] == 0
            deadline = time.time() + 3.0
            while process.poll() is None and time.time() < deadline:
                time.sleep(0.05)
            assert process.poll() is not None, "受管理进程必须确实终止"
            # 再等超过原写入延迟，确认没有残留写
            time.sleep(1.8)
            assert not os.path.exists(marker), "取消后不得出现残留写文件"
            assert not [e for e in managed_process_snapshot()
                        if e["run_id"] == "run-cancel"], "登记表必须清空"
        finally:
            if process.poll() is None:
                process.kill()

    def test_unconfirmable_process_is_unknown_not_cancelled(self):
        from services.sandbox_manager import (
            ManagedProcessRegistry,
        )

        class _StuckProcess:
            def poll(self):
                return None

            def terminate(self):
                raise OSError("cannot terminate")

            def kill(self):
                raise OSError("cannot kill")

            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("stuck", timeout or 0)

        registry = ManagedProcessRegistry()
        handle = registry.register(_StuckProcess(), run_id="run-stuck", label="stuck")
        result = registry.terminate_for_run("run-stuck", timeout=0.1)
        assert result["outcome"] == "unknown"
        assert result["unknown_count"] == 1
        assert result["confirmed_count"] == 0
        assert handle in result["unknown"]
        registry.unregister(handle)


# ─────────────────────────────────────────────
# D. 消费者断开：请求取消 + 等待清理，区分 cancelled / unknown
# ─────────────────────────────────────────────

class TestChatConsumerDisconnect:

    @pytest.mark.asyncio
    async def test_generator_close_requests_cancel_and_reports_cancelled(self):
        from services.chat_service import ChatService
        from models.chat import ChatContext
        from models.chat_input import ChatInput
        from services.tools.base import Step

        svc = ChatService.__new__(ChatService)
        svc.agent_hash = "abcd"
        svc.channel = "api"
        svc.session_id = None
        svc.session_reset_at = None
        svc.pre_process_hook = None
        svc.group_id = None
        svc._agent_status = "initialized"
        svc._user_id = "42"
        svc.tools = MagicMock()
        svc.executor = MagicMock()
        svc.workspace_root = "/tmp/workspace"
        svc.vfs = MagicMock()
        svc.context = ChatContext(user_id="42", channel="api")
        svc._history_loaded_from_session = True
        svc._session_memory_lock = MagicMock()
        svc._session_memory_initialized = False
        svc._session_memory_last_extract_idx = 0
        svc._session_memory_tool_calls_since = 0
        svc._pending_correction = None
        svc._user_profile_lock = MagicMock()
        svc._user_profile_initialized = False
        svc._user_profile_last_extract_idx = 0
        svc._user_profile_last_extract_time = 0.0
        svc._user_profile_tool_calls_since = 0
        ledger = _ledger()
        svc._run_budget_ledger = ledger

        async def _steps(messages):
            yield Step(step_type="token", content="partial")
            await asyncio.sleep(5)  # 消费者在第一个 token 后断开

        with ExitStack() as stack:
            stack.enter_context(patch("services.chat_service.track_start", return_value="req-1"))
            stack.enter_context(patch("services.chat_service.track_end"))
            MockPS = stack.enter_context(patch("services.chat_service.PointService"))
            MockPS.try_deduct.return_value = True
            stack.enter_context(patch.object(
                svc, "build_system_prompt", new=AsyncMock(return_value="system")))
            stack.enter_context(patch.object(svc.executor, "chat_with_tools", new=_steps))
            agen = svc.chat(input=ChatInput(text="hello"))
            first = await agen.__anext__()
            assert first.type.value in ("pipeline", "text")
            # 继续消费到 token 后断开
            while first.type.value != "text":
                first = await agen.__anext__()
            await agen.aclose()

        assert ledger.cancel_requested is True, "消费者断开必须请求取消"
        assert ledger.outcome == "cancelled"
        assert ledger.compute_cancel_outcome() == "cancelled"
        assert any("managed_process_cleanup" in n for n in ledger.notes)
