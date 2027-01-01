"""R6 / T07 commit1 目标契约测试：RunBudget 贯穿整次任务（先于实现编写）。

本文件先于实现编写，用来证明当前实现是「红」的：

1. `RunBudget` 只是静态上限，没有 reserve-before-call / settle-after-call：
   模型调用的真实 token 从未结算，超预算不会产出明确终态。
2. 供应商返回未知 usage 时，现状按 0 处理（`tokens_used = ... if usage else 0`），
   预算被静默放过。
3. 工具次数预算只有 `TOOL_CALL_BUDGET` 常量，ChatService 不能按次任务收紧。
4. 子助手 `spawn_subagent` 新建的上下文不带 budget/deadline，等于无限预算；
   child 不能放大父预算这条约束没有运行时校验。
5. 会话记忆 / 用户画像 / LLM 统计是 `asyncio.create_task(...)` 裸任务，
   没有来源 run 归属，也不能被父预算限制。

设计约束（与方案 §5.5 / §6 R6 / 规格 T07 一致）：
    - 只测 shared ledger + executor + ChatService/llm 边界；不连真实模型/DB/VFS/网络。
    - 用 fake clock / fake provider / monkeypatch 驱动真实业务方法，不 mock 被测对象本身。
    - 三类预算不混用：这里只测 RunBudget；RetryPolicy 次数只作为 unknown 记账证据，
      群轮次完全不参与。
"""

import asyncio
import time
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.execution_policy import (
    BudgetExceeded,
    ModelUsage,
    PolicyError,
    RunBudget,
    RunBudgetLedger,
    current_budget_ledger,
    bind_budget_ledger,
)

pytestmark = pytest.mark.unit


# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

class FakeClock:
    """可注入的 epoch 秒时钟，避免 sleep/真实时间抖动。"""

    def __init__(self, now: float = 1000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _ledger(budget: RunBudget = None, *, clock=None, deadline=None,
            output_reserve_tokens=64, run_id="run-r6") -> RunBudgetLedger:
    return RunBudgetLedger(
        budget=budget if budget is not None else RunBudget(),
        run_id=run_id,
        deadline=deadline,
        clock=clock or FakeClock(),
        output_reserve_tokens=output_reserve_tokens,
        label="test",
    )


def _make_executor(ledger=None):
    """纯内存 AgentExecutor：mock tools / profile，不触发任何 DB 连接。"""
    from services.agent_executor import AgentExecutor

    tools = MagicMock()
    tools._truncate_tool_result = AsyncMock(
        side_effect=lambda result, tool_name, tool_args, call_id=None: result
    )
    ctx = None
    if ledger is not None:
        from services.execution_context import build_context
        ctx = build_context(
            "42", "abcd", "web", policy_mode="full",
            budget=ledger.budget, budget_ledger=ledger,
            deadline=ledger.deadline,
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


async def _collect_steps(executor, stream_func, *, tool_result="ok", estimate=100,
                         free_tools=False):
    """驱动真实 AgentExecutor.chat_with_tools，收集全部 Step。"""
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
        if not free_tools:
            stack.enter_context(patch.object(
                executor, "execute_tool", new=AsyncMock(return_value=tool_result)))
        async for step in executor.chat_with_tools([{"role": "user", "content": "hi"}]):
            steps.append(step)
    return steps


def _llm_ok(text="hello", *, usage=None):
    async def _stream(*args, **kwargs):
        yield {"type": "token", "content": text}
        done = {"type": "done", "content": text, "tool_calls": None}
        if usage is not None:
            done["usage"] = usage
        yield done
    return _stream


def _llm_tools(n=1):
    async def _stream(*args, **kwargs):
        yield {
            "type": "done",
            "content": "",
            "tool_calls": [
                {"id": f"c{i}", "type": "function",
                 "function": {"name": "web_search", "arguments": "{}"}}
                for i in range(n)
            ],
        }
    return _stream


def _terminals(steps):
    return [s for s in steps if s.step_type in ("terminal", "error")]


def _error_code(steps):
    terms = _terminals(steps)
    assert terms, "超预算必须产出明确终态 step，而不是静默继续"
    return (terms[0].metadata or {}).get("error_code")


# ─────────────────────────────────────────────
# A. Ledger 记账语义（reserve-before-call / settle-after-call）
# ─────────────────────────────────────────────

class TestReserveSettle:

    def test_reserve_then_settle_charges_actual_and_releases_rest(self):
        ledger = _ledger(RunBudget(max_input_tokens=1000, max_output_tokens=500))
        res = ledger.reserve_model_call(input_tokens=100, output_tokens=64)

        # 调用进行中：预留占用预算（未 settle 前不能再按同一额度放行）
        assert ledger.effective_remaining("input_tokens") == 900
        assert ledger.effective_remaining("output_tokens") == 436

        res.settle(ModelUsage(prompt_tokens=40, completion_tokens=10))

        assert ledger.spent["input_tokens"] == 40
        assert ledger.spent["output_tokens"] == 10
        assert ledger.reserved["input_tokens"] == 0
        assert ledger.reserved["output_tokens"] == 0
        assert ledger.usage_unknown is False
        assert ledger.effective_remaining("input_tokens") == 960

    def test_unknown_usage_does_not_count_as_zero(self):
        """供应商没给 usage：保留保守预留并标 usage_unknown，绝不当 0。"""
        ledger = _ledger(RunBudget(max_input_tokens=1000, max_output_tokens=500))
        res = ledger.reserve_model_call(input_tokens=100, output_tokens=64)
        outcome = res.settle(None)

        assert outcome == "unknown"
        assert ledger.spent["input_tokens"] == 100, "未知 usage 必须按保守预留计入消耗"
        assert ledger.spent["output_tokens"] == 64
        assert ledger.usage_unknown is True
        assert ledger.unknown_usage_calls == 1
        assert ledger.effective_remaining("input_tokens") == 900

    def test_settle_is_idempotent(self):
        """executor 与 llm_service 都会 settle 同一次调用；只能记一次账。"""
        ledger = _ledger(RunBudget(max_input_tokens=1000))
        res = ledger.reserve_model_call(input_tokens=100, output_tokens=64)
        res.settle(ModelUsage(prompt_tokens=40, completion_tokens=10))
        res.settle(ModelUsage(prompt_tokens=40, completion_tokens=10))
        res.settle(None)
        assert ledger.spent["input_tokens"] == 40
        assert ledger.spent["output_tokens"] == 10
        assert ledger.unknown_usage_calls == 0

    def test_total_only_usage_is_treated_as_unknown_split(self):
        ledger = _ledger(RunBudget(max_input_tokens=1000, max_output_tokens=500))
        res = ledger.reserve_model_call(input_tokens=100, output_tokens=64)
        assert res.settle({"total_tokens": 80}) == "unknown"
        assert ledger.spent["input_tokens"] == 100
        assert ledger.usage_unknown is True

    def test_token_budget_is_enforced_before_the_call(self):
        ledger = _ledger(RunBudget(max_input_tokens=50, max_output_tokens=10))
        with pytest.raises(BudgetExceeded) as exc:
            ledger.reserve_model_call(input_tokens=100)
        assert exc.value.dimension == "input_tokens"
        assert ledger.state == "exhausted"
        assert ledger.exhausted_dimension == "input_tokens"

    def test_tool_call_budget_is_enforced(self):
        ledger = _ledger(RunBudget(max_tool_calls=1))
        ledger.consume_tool_call()
        with pytest.raises(BudgetExceeded) as exc:
            ledger.consume_tool_call()
        assert exc.value.dimension == "tool_calls"
        assert ledger.spent["tool_calls"] == 1

    def test_cost_budget_uses_configured_price_not_hardcoded(self):
        ledger = _ledger(RunBudget(max_cost_cny=0.5))
        res = ledger.reserve_model_call(input_tokens=1000, output_tokens=1000)
        # 未配置价格 → cost 无法确定，不能用 0 假装已计量
        res.settle({"prompt_tokens": 1000, "completion_tokens": 1000})
        assert ledger.spent["cost_cny"] == 0.0
        assert ledger.cost_priced is False

    def test_snapshot_is_json_safe_and_exposes_unknown(self):
        ledger = _ledger(RunBudget(max_input_tokens=100))
        res = ledger.reserve_model_call(input_tokens=40)
        res.settle(None)
        snap = ledger.snapshot()
        assert snap["run_id"] == "run-r6"
        assert snap["usage_unknown"] is True
        assert snap["spent"]["input_tokens"] == 40
        assert isinstance(snap["budget"], dict)


# ─────────────────────────────────────────────
# B. child 只能缩小父预算（不能放大）
# ─────────────────────────────────────────────

class TestChildBudget:

    def test_child_cannot_widen_parent_budget(self):
        parent = _ledger(RunBudget(max_tool_calls=3, max_child_runs=1))
        with pytest.raises(PolicyError) as exc:
            parent.child(budget=RunBudget(max_tool_calls=99, max_child_runs=1))
        assert exc.value.reason == "policy_escalation"

    def test_child_cannot_drop_parent_limit_to_unlimited(self):
        parent = _ledger(RunBudget(max_tool_calls=3))
        with pytest.raises(PolicyError):
            parent.child(budget=RunBudget(max_tool_calls=None))

    def test_child_narrowing_is_allowed_and_spend_counts_against_parent(self):
        parent = _ledger(RunBudget(max_tool_calls=10, max_input_tokens=1000))
        child = parent.child(budget=parent.child_remaining_budget(max_tool_calls=2))
        assert child.budget.is_within(parent.budget)
        child.consume_tool_call()
        assert child.spent["tool_calls"] == 1
        assert parent.spent["tool_calls"] == 1, "child 的花费必须计入父预算"

    def test_child_reservation_respects_parent_remaining(self):
        parent = _ledger(RunBudget(max_input_tokens=100))
        child = parent.child(budget=parent.child_remaining_budget())
        parent.reserve_model_call(input_tokens=90)
        with pytest.raises(BudgetExceeded):
            child.reserve_model_call(input_tokens=20)

    def test_child_runs_are_capped(self):
        parent = _ledger(RunBudget(max_child_runs=1))
        parent.reserve_child_run()
        with pytest.raises(BudgetExceeded) as exc:
            parent.reserve_child_run()
        assert exc.value.dimension == "child_runs"


# ─────────────────────────────────────────────
# C. Executor 接入：超预算必须产出明确 partial/failed 终态
# ─────────────────────────────────────────────

class TestExecutorBudget:

    @pytest.mark.asyncio
    async def test_token_budget_stops_before_any_model_call(self):
        ledger = _ledger(RunBudget(max_input_tokens=10, max_output_tokens=10))
        called = {"n": 0}

        async def _stream(*args, **kwargs):  # pragma: no cover - 不应被调用
            called["n"] += 1
            yield {"type": "done", "content": "", "tool_calls": None}

        steps = await _collect_steps(_make_executor(ledger), _stream, estimate=5000)
        assert called["n"] == 0, "超预算时不得再发起模型调用"
        assert _error_code(steps) == "token_budget_exhausted"
        term = _terminals(steps)[0]
        assert term.metadata.get("outcome") in ("failed", "partial")
        assert term.metadata.get("terminal") is True

    @pytest.mark.asyncio
    async def test_known_usage_settles_actual_tokens(self):
        ledger = _ledger(RunBudget(max_input_tokens=1000, max_output_tokens=1000))
        steps = await _collect_steps(
            _make_executor(ledger),
            _llm_ok("hi", usage={"prompt_tokens": 30, "completion_tokens": 7}),
            estimate=100,
        )
        assert not _terminals(steps), "正常路径不应产生终态错误"
        assert ledger.spent["input_tokens"] == 30
        assert ledger.spent["output_tokens"] == 7
        assert ledger.usage_unknown is False

    @pytest.mark.asyncio
    async def test_unknown_usage_keeps_conservative_reservation(self):
        ledger = _ledger(
            RunBudget(max_input_tokens=1000, max_output_tokens=1000),
            output_reserve_tokens=64,
        )
        steps = await _collect_steps(
            _make_executor(ledger), _llm_ok("hi", usage=None), estimate=100,
        )
        assert not _terminals(steps)
        assert ledger.spent["input_tokens"] == 100, "未知 usage 不得当 0"
        assert ledger.spent["output_tokens"] == 64
        assert ledger.usage_unknown is True
        assert ledger.unknown_usage_calls == 1

    @pytest.mark.asyncio
    async def test_tool_call_budget_is_enforced_by_ledger(self):
        ledger = _ledger(RunBudget(max_tool_calls=1, max_input_tokens=100000,
                                   max_output_tokens=100000), output_reserve_tokens=8)
        steps = await _collect_steps(
            _make_executor(ledger), _llm_tools(n=2), estimate=10,
        )
        assert _error_code(steps) == "tool_calls_exhausted"
        assert ledger.spent["tool_calls"] <= 1

    @pytest.mark.asyncio
    async def test_partial_outcome_when_text_already_streamed(self):
        """已输出部分回答后超预算 → partial（而不是 failed 或假装成功）。"""
        ledger = _ledger(RunBudget(max_tool_calls=1, max_input_tokens=100000,
                                   max_output_tokens=100000), output_reserve_tokens=8)

        async def _stream(*args, **kwargs):
            yield {"type": "token", "content": "部分回答"}
            yield {
                "type": "done", "content": "部分回答",
                "tool_calls": [
                    {"id": f"c{i}", "type": "function",
                     "function": {"name": "web_search", "arguments": "{}"}}
                    for i in range(2)
                ],
            }

        steps = await _collect_steps(_make_executor(ledger), _stream, estimate=10)
        term = _terminals(steps)[0]
        assert term.metadata.get("outcome") == "partial"


# ─────────────────────────────────────────────
# D. 供应商重试不得是「免费」的
# ─────────────────────────────────────────────

class _FakeResponse:
    def __init__(self, chunks):
        self._chunks = chunks

    def raise_for_status(self):
        return None

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        return None


class _FakeHttpClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.send_calls = 0

    def build_request(self, *args, **kwargs):
        return object()

    async def send(self, request, stream=True):
        idx = self.send_calls
        self.send_calls += 1
        item = self.responses[idx]
        if isinstance(item, Exception):
            raise item
        return item


class TestProviderRetryAccounting:

    @pytest.mark.asyncio
    async def test_failed_provider_attempts_are_charged_as_unknown(self):
        from services.llm_service import LLMService
        import httpx

        svc = LLMService()
        fake = _FakeHttpClient([
            httpx.TimeoutException("boom"),
            httpx.TimeoutException("boom"),
            _FakeResponse([
                b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
                b'data: {"usage":{"prompt_tokens":11,"completion_tokens":3}}\n\n',
                b"data: [DONE]\n\n",
            ]),
        ])
        svc._ensure_http_client = AsyncMock(return_value=fake)

        ledger = _ledger(RunBudget(max_input_tokens=100000, max_output_tokens=100000),
                         output_reserve_tokens=64)
        events = []
        from config import settings
        with patch("services.llm_service.asyncio.sleep", new=AsyncMock()), \
                patch.object(settings, "DEEPSEEK_API_KEY", "r6-test-key"):
            async for event in svc.chat_with_tools_stream(
                messages=[{"role": "user", "content": "hi" * 10}],
                provider="deepseek",
                model="deepseek-chat",
                tools=None,
                budget_ledger=ledger,
            ):
                events.append(event)

        assert fake.send_calls == 3
        done = [e for e in events if e["type"] == "done"]
        assert done and done[0].get("usage") is not None
        assert done[0].get("usage_known") is True
        # 成功一次的真实 usage + 两次失败重试的未知保守记账
        assert ledger.spent["input_tokens"] > 11
        assert ledger.retry_unknown_calls == 2
        assert ledger.usage_unknown is True


# ─────────────────────────────────────────────
# E. 后台任务必须挂在来源 run 上
# ─────────────────────────────────────────────

class TestBackgroundOwnership:

    def test_snapshot_tracks_background_tasks_with_owner_run(self):
        ledger = _ledger()
        ledger.background_tasks.append({"label": "session_memory", "owner_run_id": "run-r6"})
        snap = ledger.snapshot()
        assert snap["background_tasks"][0]["owner_run_id"] == "run-r6"

    @pytest.mark.asyncio
    async def test_chat_background_tasks_are_owned_and_budget_bound(self):
        """ChatService 的记忆/画像后台任务必须挂在本次 run 的 ledger 上。"""
        from services.chat_service import ChatService
        from models.chat import ChatContext
        from models.chat_input import ChatInput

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
        svc._run_budget_ledger = _ledger()

        async def _steps(messages):
            yield __import__("services.tools.base", fromlist=["Step"]).Step(
                step_type="token", content="answer")

        mem = AsyncMock(return_value=None)
        prof = AsyncMock(return_value=None)

        with ExitStack() as stack:
            stack.enter_context(patch("services.chat_service.track_start", return_value="req-1"))
            stack.enter_context(patch("services.chat_service.track_end"))
            MockPS = stack.enter_context(patch("services.chat_service.PointService"))
            MockPS.try_deduct.return_value = True
            stack.enter_context(patch.object(
                svc, "build_system_prompt", new=AsyncMock(return_value="system")))
            stack.enter_context(patch.object(svc, "_maybe_extract_session_memory", new=mem))
            stack.enter_context(patch.object(svc, "_maybe_extract_user_profile", new=prof))
            stack.enter_context(patch.object(svc.executor, "chat_with_tools", new=_steps))
            stack.enter_context(patch.object(svc, "_save_conversation", new=MagicMock(return_value=None)))
            events = []
            async for evt in svc.chat(input=ChatInput(text="hello")):
                events.append(evt)

        await asyncio.sleep(0)
        labels = [t.get("label") for t in svc._run_budget_ledger.background_tasks]
        assert "session_memory" in labels, "会话记忆后台任务必须有 run 归属"
        assert "user_profile" in labels, "用户画像后台任务必须有 run 归属"
        dones = [e for e in events if e.type.value == "done"]
        assert dones, "正常路径仍需发出终止 DONE"
        assert dones[0].metadata.get("budget", {}).get("run_id") == "run-r6"


def test_spawn_subagent_child_label_uses_initialized_call_id():
    """回归：child ledger 的 label 不能引用尚未赋值的 call_id（会抛 UnboundLocalError）。"""
    from services.execution_policy import set_current_budget_ledger, reset_current_budget_ledger
    from services.tools.ai_tools import AIToolsMixin

    ledger = _ledger()
    seen = {}

    def _child(**kwargs):
        seen["label"] = kwargs.get("label")
        raise RuntimeError("stop-after-label")

    ledger.child = _child  # type: ignore[method-assign]
    tool = object.__new__(AIToolsMixin)
    tool.agent_hash = "abcd"
    token = set_current_budget_ledger(ledger)
    try:
        result = tool.spawn_subagent(model="auto", reasoning_effort=None, task="x")
    finally:
        reset_current_budget_ledger(token)

    assert "call_id" not in result
    assert "stop-after-label" in result
    assert seen["label"].startswith("subagent:") and seen["label"].endswith("_abcd")
