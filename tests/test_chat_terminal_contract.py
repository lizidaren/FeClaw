"""
T05 目标契约测试：运行终态与持久化真相先于幂等（R3 前半切片）。

本文件先于生产修复编写，用来证明当前实现是「红」的：

    1. AgentExecutor 的模型抛错、整体超时、轮次/预算耗尽、连续失败目前
       大多被压成普通 final（或干脆没有终态），失败被显示成正常完成。
    2. ChatService._stream_ai_response 没有真正处理 error step，
       chat() 在错误后仍照常 _save_conversation 并宣布成功 DONE。
    3. _save_conversation 吞掉 DB 异常后返回 None，调用方拿不到
       history_persisted=false。

设计约束（与方案 §5.2 / 规格 T05 一致）：
    - 只测 shared executor + ChatService 边界；不连真实模型/DB/VFS/网络。
    - 用 fake provider / 录制事件 / monkeypatch 驱动真实业务方法
      （chat_with_tools / _stream_ai_response / chat / _save_conversation），
      不 mock 被测对象本身、不 xfail、不删断言。
    - 前端、web_channel_service、MessageStore、幂等、AgentRun 均不在此切片，
      因此不在此断言 SSE/WS 或前端行为。

兼容基线（`SETUP_COMPLETE=true` + 合成 JWT_SECRET，本机无 MySQL）：
    - tests/test_chat_service.py 整组 22 个用例为既有环境性失败（构造
      ChatService 触发真实 MySQL 连接）。本文件用 __new__ 显式注入状态，
      绕开该既有依赖，保证契约用例自身稳定可重复。
"""

import asyncio
import time
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.agent_executor import AgentExecutor
import services.agent_executor as ae
from services.chat_service import ChatService
import services.chat_service as cs
from models.chat import ChatContext, ChatEventType
from models.chat_input import ChatInput
from services.tools.base import Step
from config import settings

pytestmark = pytest.mark.unit


# ─────────────────────────────────────────────
# Helpers：构造不触达真实 DB / 模型 / VFS 的被测对象
# ─────────────────────────────────────────────

def _make_executor() -> AgentExecutor:
    """纯内存 AgentExecutor：mock tools / profile，不触发任何 DB 连接。"""
    tools = MagicMock()
    tools._truncate_tool_result = AsyncMock(
        side_effect=lambda result, tool_name, tool_args, call_id=None: result
    )
    executor = AgentExecutor(agent_hash="abcd", tools=tools)
    profile = MagicMock()
    profile.status = "ready"
    profile.sr_enabled = False
    profile.name = "T"
    profile.description = ""
    executor._agent_profile = profile
    executor._refresh_agent_profile = MagicMock()
    return executor


def _make_chat_service() -> ChatService:
    """用 __new__ 显式注入状态构造 ChatService，绕开 __init__ 的真实 DB 连接。

    被测方法 chat() / _stream_ai_response() / _save_conversation() 全部是
    真实实现；这里只是不跑会拉起 AgentToolsService/VirtualFileSystem 的构造器。
    """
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
    return svc


def _steps(*steps):
    """把一组 Step 包装成 fake executor 的 chat_with_tools(messages=...)。"""
    async def _gen(messages):
        for s in steps:
            yield s
    return _gen


def _llm_ok(text="hello", tool_calls=None):
    async def _stream(*args, **kwargs):
        yield {"type": "token", "content": text}
        yield {"type": "done", "content": text, "tool_calls": tool_calls}
    return _stream


def _llm_raises(exc):
    async def _stream(*args, **kwargs):
        raise exc
        yield  # pragma: no cover - 使其成为 async generator
    return _stream


def _llm_always_tools(n=1):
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


class _AdvancingClock:
    """替换 agent_executor 命名空间里的 time：让「3 分钟」不必真等 3 分钟。

    只替换被测模块内的 time 名字，不污染全局 time.time（asyncio/日志仍走真时钟）。
    """

    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _slow_multi_step_llm(clock, *, rounds_with_tools=3, seconds_per_round=60.0,
                         final_text="final answer"):
    """每轮模型调用推进假时钟；前 N 轮要工具，最后一轮给最终回答。"""
    calls = {"n": 0}

    async def _stream(*args, **kwargs):
        clock.advance(seconds_per_round)
        calls["n"] += 1
        if calls["n"] <= rounds_with_tools:
            yield {
                "type": "done",
                "content": "",
                "tool_calls": [{
                    "id": f"c{calls['n']}",
                    "type": "function",
                    "function": {"name": "web_search", "arguments": "{}"},
                }],
            }
            return
        yield {"type": "token", "content": final_text}
        yield {"type": "done", "content": final_text, "tool_calls": None}

    return _stream


async def _collect_steps(executor, stream_func, *, tool_result=None):
    """同步驱动真实 AgentExecutor.chat_with_tools，收集全部 Step。"""
    steps = []
    with ExitStack() as stack:
        mock_llm = stack.enter_context(patch("services.agent_executor.llm_service"))
        mock_llm.estimate_tokens = MagicMock(return_value=500)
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
        if tool_result is not None:
            stack.enter_context(patch.object(executor, "execute_tool",
                                             new=AsyncMock(return_value=tool_result)))
        async for step in executor.chat_with_tools([{"role": "user", "content": "hi"}]):
            steps.append(step)
    return steps


async def _run_chat(svc, steps_factory, *, save=None):
    """驱动真实 chat()：fake executor + 外部协作 stub，收集全部 ChatEvent。"""
    events = []
    with ExitStack() as stack:
        stack.enter_context(patch("services.chat_service.track_start", return_value="req-1"))
        stack.enter_context(patch("services.chat_service.track_end"))
        MockPS = stack.enter_context(patch("services.chat_service.PointService"))
        MockPS.try_deduct.return_value = True
        stack.enter_context(patch.object(
            svc, "build_system_prompt", new=AsyncMock(return_value="system prompt")))
        stack.enter_context(patch.object(
            svc, "_maybe_extract_session_memory", new=AsyncMock(return_value=None)))
        stack.enter_context(patch.object(
            svc, "_maybe_extract_user_profile", new=AsyncMock(return_value=None)))
        stack.enter_context(patch.object(svc.executor, "chat_with_tools", new=steps_factory))
        if save is not None:
            stack.enter_context(patch.object(svc, "_save_conversation", new=save))
        async for evt in svc.chat(input=ChatInput(text="hello")):
            events.append(evt)
    return events


def _term_step(step_type, *, outcome="failed", error_code="llm_error", content="boom"):
    return Step(step_type=step_type, content=content, metadata={
        "outcome": outcome, "error_code": error_code,
        "retryable": True, "terminal": True,
    })


# ─────────────────────────────────────────────
# A. AgentExecutor 终态契约（先红）
# ─────────────────────────────────────────────

class TestExecutorTerminalContract:
    """模型错误 / 超时 / 轮次预算耗尽 必须产出明确 failed/partial。"""

    @pytest.mark.asyncio
    async def test_model_error_step_is_explicit_failed(self):
        """模型抛错 → error step 必须显式带 outcome=failed / error_code / terminal。"""
        steps = await _collect_steps(_make_executor(),
                                     _llm_raises(RuntimeError("API connection refused")))
        errors = [s for s in steps if s.step_type == "error"]
        assert errors, "模型抛错应产出 error step"
        md = errors[0].metadata or {}
        assert md.get("outcome") == "failed", "error step 必须显式标注 failed"
        assert md.get("error_code"), "error step 必须带可识别 error_code"
        assert md.get("terminal") is True, "error step 必须是终态"
        assert not any(s.step_type == "final" for s in steps), "模型错误不得被压成正常 final"

    @pytest.mark.asyncio
    async def test_overall_timeout_is_terminal_partial_not_final(self, monkeypatch):
        """整体超时 → terminal(partial)，不得是普通 final。"""
        monkeypatch.setattr(ae, "TOOL_LOOP_TIMEOUT", -1, raising=False)
        steps = await _collect_steps(_make_executor(), _llm_ok())
        terminals = [s for s in steps if s.step_type == "terminal"]
        assert terminals, "整体超时应产出显式 terminal step，而非普通 final"
        md = terminals[0].metadata or {}
        assert md.get("outcome") in ("failed", "partial")
        assert md.get("error_code")
        assert md.get("terminal") is True
        assert not any(s.step_type == "final" for s in steps), "超时不得是普通 final"

    @pytest.mark.asyncio
    async def test_3min_multi_step_tool_run_is_not_cut_by_tool_loop_timeout(
            self, monkeypatch):
        """P0：工具循环时限必须与 run 预算对齐，不再是 120s 硬顶。

        4 轮工具任务，每轮推进 60s：第 3 轮开始时累计已过 180s（>120 且 <900）。
        基线会在这一轮以 partial/tool_loop_timeout 截断；与
        RUN_BUDGET_MAX_SECONDS（900s）对齐后应正常完成。用注入假时钟推进，
        不真实等待 3 分钟；模型是 fake，executor 是真实实现。
        """
        from services.execution_policy import RunBudget, RunBudgetLedger
        from services.execution_context import build_context

        clock = _AdvancingClock()
        monkeypatch.setattr(ae, "time", clock)

        now = time.time()
        ledger = RunBudgetLedger(
            budget=RunBudget(max_seconds=900.0),
            run_id="run-toolloop",
            deadline=now + 900.0,
            output_reserve_tokens=8,
            label="toolloop",
        )
        ctx = build_context(
            "42", "abcd", "web", policy_mode="full",
            budget=ledger.budget, budget_ledger=ledger, deadline=ledger.deadline,
        )
        executor = _make_executor()
        executor.set_execution_context(ctx)

        steps = await _collect_steps(
            executor, _slow_multi_step_llm(clock), tool_result="ok result")

        terminals = [s for s in steps if s.step_type in ("terminal", "error")]
        assert not terminals, (
            "3 分钟的多步工具 run 在 900s run 预算内不得被工具循环超时截断，"
            f"实际终态={[(s.step_type, (s.metadata or {}).get('error_code')) for s in terminals]}"
        )
        text = "".join(s.content for s in steps if s.step_type == "token")
        assert "final answer" in text, "预算内应正常完成并输出最终内容"
        assert sum(1 for s in steps if s.step_type == "tool_result") == 3, (
            "3 轮工具都应真正执行完，不得提前退出")

        resolve = getattr(ae, "_resolve_tool_loop_timeout", None)
        assert resolve is not None, "缺少工具循环时限解析入口"
        assert ae.TOOL_LOOP_TIMEOUT == pytest.approx(900.0), (
            "工具循环时限缺省值必须与 run 预算（900s）对齐，不得留 120s 硬编码")
        effective = resolve(ledger)
        assert effective is not None and effective <= 900.0, (
            "工具循环时限不得超过 run 时间预算")
        assert effective > 890.0, (
            "默认工具循环时限应与 900s run 预算同量级，不能退回 120s")
        tighter = RunBudgetLedger(
            budget=RunBudget(max_seconds=300.0), run_id="run-smaller",
            deadline=now + 300.0, output_reserve_tokens=8, label="tighter",
        )
        assert resolve(tighter) <= 300.0, "工具循环时限不得超过 run 时间预算"

    @pytest.mark.asyncio
    async def test_round_exhaustion_is_terminal_partial_not_final(self, monkeypatch):
        """轮次（预算）耗尽 → terminal(partial)，不得是普通 final。"""
        monkeypatch.setattr(ae, "MAX_TOOL_ROUNDS", 1, raising=False)
        steps = await _collect_steps(
            _make_executor(), _llm_always_tools(n=1), tool_result="ok result")
        terminals = [s for s in steps if s.step_type == "terminal"]
        assert terminals, "轮次耗尽应产出显式 terminal step"
        md = terminals[0].metadata or {}
        assert md.get("outcome") in ("failed", "partial")
        assert md.get("error_code")
        assert not any(s.step_type == "final" for s in steps), "轮次耗尽不得是普通 final"

    @pytest.mark.asyncio
    async def test_tool_call_budget_exhaustion_is_terminal_partial(self, monkeypatch):
        """累计工具调用预算耗尽 → terminal(partial)，不得静默当成功。"""
        monkeypatch.setattr(ae, "TOOL_CALL_BUDGET", 1, raising=False)
        monkeypatch.setattr(ae, "MAX_TOOL_ROUNDS", 3, raising=False)
        steps = await _collect_steps(
            _make_executor(), _llm_always_tools(n=2), tool_result="ok result")
        terminals = [s for s in steps if s.step_type == "terminal"]
        assert terminals, "预算耗时应产出显式 terminal step"
        md = terminals[0].metadata or {}
        assert md.get("outcome") in ("failed", "partial")
        assert md.get("error_code")
        assert not any(s.step_type == "final" for s in steps), "预算耗尽不得是普通 final"

    @pytest.mark.asyncio
    async def test_tool_exception_produces_explicit_outcome(self, monkeypatch):
        """工具异常 → tool_result step 携带明确 outcome，不再仅靠 result.startswith。"""
        monkeypatch.setattr(ae, "MAX_TOOL_ROUNDS", 3, raising=False)
        steps = await _collect_steps(
            _make_executor(), _llm_always_tools(n=1),
            tool_result="Error: 工具 web_search 执行失败: boom")
        results = [s for s in steps if s.step_type == "tool_result"]
        assert results, "应有 tool_result step"
        md = results[0].metadata or {}
        assert md.get("outcome_status") == "failed", "工具异常必须显式 outcome=failed"
        assert md.get("error_code"), "必须带可识别 error_code"


# ─────────────────────────────────────────────
# B. ToolOutcome 内部结果类型 / 旧字符串适配（先红）
# ─────────────────────────────────────────────

class TestToolOutcomeContract:

    def test_tool_outcome_type_and_legacy_adaptation(self):
        """ToolOutcome 字段齐全；旧字符串兼容；不能仅靠 startswith 决定状态。"""
        ToolOutcome = getattr(ae, "ToolOutcome", None)
        assert ToolOutcome is not None, "T05 缺少内部 ToolOutcome 结果类型"

        ok = ToolOutcome.from_legacy("all good")
        assert ok.status == "ok"
        assert ok.value == "all good"
        assert ok.error_code is None
        for f in ("status", "value", "error_code", "retryable",
                  "effect_state", "log_ref"):
            assert hasattr(ok, f), f"ToolOutcome 缺少字段 {f}"

        err = ToolOutcome.from_legacy("Error: 工具 web_search 执行超时")
        assert err.status == "failed", "旧 Error: 字符串必须兼容为 failed"
        assert err.error_code
        assert err.retryable is True

        # 显式结构化失败（value 不含 Error: 前缀）也必须判为 failed
        rich = ToolOutcome(status="failed", value="boom-without-prefix",
                           error_code="tool_exception", retryable=True)
        assert ToolOutcome.from_legacy(rich).status == "failed"
        assert ToolOutcome.from_legacy(
            {"status": "failed", "error_code": "x"}).status == "failed"

        # 正常内容里含 "Error" 字样不得误判为失败
        assert ToolOutcome.from_legacy("the Error code is 200 OK").status == "ok"


# ─────────────────────────────────────────────
# C. ChatService._stream_ai_response 错误穿透（先红）
# ─────────────────────────────────────────────

class TestStreamAiResponseTerminalContract:

    @pytest.mark.parametrize("step", [
        _term_step("error"),
        _term_step("terminal", outcome="partial", error_code="tool_loop_timeout"),
        _term_step("final", outcome="failed", error_code="tool_consecutive_failures",
                   content="工具连续失败 5 次"),
    ])
    @pytest.mark.asyncio
    async def test_terminal_steps_become_error_events(self, step):
        """error / terminal / 失败 final 必须向上传递为 ERROR（含 outcome），不能当普通文本。"""
        svc = _make_chat_service()
        with patch.object(svc.executor, "chat_with_tools", new=_steps(step)):
            events = []
            async for e in svc._stream_ai_response([{"role": "user", "content": "hi"}]):
                events.append(e)
        errors = [e for e in events if e.type == ChatEventType.ERROR]
        assert len(errors) == 1, "终态 step 应恰好产生一个 ERROR 事件"
        assert errors[0].metadata.get("terminal") is True
        assert errors[0].metadata.get("outcome") in ("failed", "partial")
        assert errors[0].metadata.get("error_code")
        # 失败内容不得被当成正常 TEXT 输出
        assert not any(e.type == ChatEventType.TEXT and (e.content or "").strip()
                       for e in events), "终态失败内容不得作为正常 token 文本"


# ─────────────────────────────────────────────
# D. chat() 终态 DONE / 持久化真相（先红）
# ─────────────────────────────────────────────

class TestChatTerminalDoneContract:

    @pytest.mark.asyncio
    async def test_normal_path_keeps_token_order_and_single_success_done(self):
        """正常路径兼容：token/tool 顺序与持久化次数不变，DONE 为成功且 history_persisted=true。

        变化只应发生在错误/超时/保存失败路径；本用例是正常路径的 characterization 守卫。
        """
        svc = _make_chat_service()
        steps = _steps(
            Step(step_type="token", content="A"),
            Step(step_type="token", content="B"),
            Step(step_type="tool_call", content="call", tool_name="web_search",
                 tool_args={"query": "x"}, tool_call_id="c1"),
            Step(step_type="tool_result", content="done", tool_name="web_search",
                 tool_result="result", tool_call_id="c1"),
        )
        save = MagicMock(return_value=None)
        events = await _run_chat(svc, steps, save=save)

        texts = [e.content for e in events if e.type == ChatEventType.TEXT]
        assert texts == ["A", "B"], "正常路径 token 顺序不变"
        assert save.call_count == 1, "正常路径仍只保存一次"
        assert not any(e.type == ChatEventType.ERROR for e in events), "正常路径不应有 ERROR"
        dones = [e for e in events if e.type == ChatEventType.DONE]
        assert len(dones) == 1
        assert dones[0].metadata.get("outcome") == "succeeded"
        assert dones[0].metadata.get("history_persisted") is True

    @pytest.mark.asyncio
    async def test_known_error_emits_single_failed_done_and_skips_normal_save(self):
        """已知失败：无「成功」DONE，最多一个终止 DONE，且 metadata 带 outcome/history_persisted。"""
        svc = _make_chat_service()
        steps = _steps(
            Step(step_type="token", content="partial answer"),
            _term_step("error", content="LLM API 调用失败: boom"),
        )
        save = MagicMock(return_value=None)
        events = await _run_chat(svc, steps, save=save)

        dones = [e for e in events if e.type == ChatEventType.DONE]
        assert len(dones) == 1, "每次流最多一个终止 DONE"
        done = dones[0]
        assert done.metadata.get("outcome") == "failed", "DONE 不得把已知错误改成成功"
        assert done.metadata.get("history_persisted") is False, "失败流未持久化"
        assert not any(
            e.type == ChatEventType.DONE and e.metadata.get("outcome") == "succeeded"
            for e in events), "不得出现成功 DONE"
        assert any(e.type == ChatEventType.ERROR for e in events), "ERROR 事件必须穿透"
        save.assert_not_called(), "已知失败不应走正常 _save_conversation"

    @pytest.mark.asyncio
    async def test_db_failure_marks_history_not_persisted_on_done(self):
        """_save_conversation DB 失败 → DONE.metadata.history_persisted=false。"""
        svc = _make_chat_service()
        steps = _steps(Step(step_type="token", content="answer"))
        with patch("services.chat_service.get_session") as mock_gs:
            sess = MagicMock()
            sess.commit.side_effect = RuntimeError("db down")
            mock_gs.return_value.__enter__.return_value = sess
            events = await _run_chat(svc, steps)  # _save_conversation 真实执行
        dones = [e for e in events if e.type == ChatEventType.DONE]
        assert len(dones) == 1
        assert dones[0].metadata.get("history_persisted") is False
        # AI 回复本身成功，仅持久化失败：outcome 与 history_persisted 相互独立
        assert dones[0].metadata.get("outcome") == "succeeded"

    @pytest.mark.asyncio
    async def test_at_most_one_terminal_done_after_error_even_if_stream_continues(self):
        """ERROR 后即便 executor 继续吐 token/final，也只能有一个 failed 终止 DONE。"""
        svc = _make_chat_service()
        steps = _steps(
            Step(step_type="token", content="A"),
            _term_step("error", content="boom"),
            Step(step_type="token", content="B"),
            Step(step_type="final", content="looks done"),  # 迟到的「成功样」final
        )
        events = await _run_chat(svc, steps, save=MagicMock(return_value=None))
        dones = [e for e in events if e.type == ChatEventType.DONE]
        assert len(dones) == 1, "每次流最多一个终止 DONE"
        assert dones[0].metadata.get("outcome") == "failed", "迟到 final 不得把错误改成成功"
        assert dones[0].metadata.get("history_persisted") is False


# ─────────────────────────────────────────────
# E. _save_conversation 明确持久化结果（先红）
# ─────────────────────────────────────────────

class TestSaveConversationOutcomeContract:

    def test_save_conversation_returns_persisted_on_success(self):
        """DB 成功 → 返回 history_persisted=True 的明确结果，而非 None。"""
        svc = _make_chat_service()
        with patch("services.chat_service.get_session") as mock_gs:
            sess = MagicMock()
            mock_gs.return_value.__enter__.return_value = sess
            result = svc._save_conversation("user", "assistant")
        assert result is not None, "_save_conversation 不得返回 None（吞异常）"
        assert result.history_persisted is True

    def test_save_conversation_returns_not_persisted_on_db_failure(self):
        """DB 失败 → 返回 history_persisted=False 的明确结果，不吞异常。"""
        svc = _make_chat_service()
        with patch("services.chat_service.get_session") as mock_gs:
            sess = MagicMock()
            sess.commit.side_effect = RuntimeError("db down")
            mock_gs.return_value.__enter__.return_value = sess
            result = svc._save_conversation("user", "assistant")
        assert result is not None
        assert result.history_persisted is False
        assert result.error_code, "失败必须带可识别 error_code"


# ─────────────────────────────────────────────
# F. 旧客户端兼容：新增终态信息不破坏 ChatEvent 序列化
# ─────────────────────────────────────────────

class TestBackwardCompatibility:

    @pytest.mark.asyncio
    async def test_terminal_done_keeps_legacy_fields_and_serializes(self):
        """DONE 仍带 type/content 与 channel，新字段只追加、不删旧字段，to_dict 不崩。"""
        svc = _make_chat_service()
        steps = _steps(
            Step(step_type="token", content="partial"),
            _term_step("error", content="boom"),
        )
        events = await _run_chat(svc, steps, save=MagicMock(return_value=None))
        dones = [e for e in events if e.type == ChatEventType.DONE]
        assert len(dones) == 1
        d = dones[0].to_dict()
        assert d["type"] == "done"
        assert d.get("content") == "partial"  # 部分回答保留
        assert d["metadata"].get("channel") == "api"  # 旧字段仍在
        assert "outcome" in d["metadata"] and "history_persisted" in d["metadata"]
