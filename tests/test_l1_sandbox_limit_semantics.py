"""
L-1 沙箱并发上限的「拒绝语义」契约测试（先红）。

真机实测缺陷（notes/refactor/verify/e2e/crash-recheck/REPORT.md）：
- `/api/sandbox/execute` 在 running=5 时直接拒绝（不排队），却返回 **HTTP 200**
  + `{"stdout":"","stderr":"Error: 沙箱并发已达上限 (5)…","exit_code":1}`；
  客户端无法用状态码区分「代码执行失败」与「平台限流，可重试」。
- chat 层更严重：6 条并发消息里 1 条工具被限流，但 **6 条 agent_runs 全是
  `outcome=succeeded`** —— 因为工具输出被 bash 工具层包装成
  `"[stderr] Error: 沙箱并发已达上限…"`（不以 `Error:` 开头），
  `ToolOutcome.from_legacy` 判成 ok，终态自然也不会反映。

本文件锁定两条契约：

1. 并发拒绝必须是 **429 + Retry-After**，且 body 里有机器可读的
   `error_code="sandbox_concurrency_limit"`；同时保留旧的
   `stdout/stderr/exit_code/sandbox_id` 字段（向后兼容）。
2. 工具因**并发/限流**失败时，run 终态不得再是 `succeeded`：
   终止 DONE 带 `outcome="partial"` + `error_code` + `tool_errors[]`；
   普通（非限流）工具失败仍是 `succeeded`（模型答完），只多一个 `tool_errors`
   明细，不改变既有语义。
"""

import asyncio
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import services.agent_executor as ae
import services.chat_service as cs
from models.chat import ChatContext, ChatEventType
from models.chat_input import ChatInput
from services.agent_executor import AgentExecutor
from services.chat_service import ChatService
from services.sandbox.concurrency import ExecResult
from services.tools.base import Step

pytestmark = pytest.mark.unit


LIMIT_STDERR = "Error: 沙箱并发已达上限 (5)，请稍后重试"


# ────────────────────────────────────────────────────────────────────
# 1. sandbox_manager：拒绝结果必须带机器可读 error_code
# ────────────────────────────────────────────────────────────────────

def _make_manager():
    """构造只够走「并发拒绝」早退路径的 SandboxManager（不触 bwrap / VFS）。"""
    from services.sandbox_manager import SandboxManager

    vfs = MagicMock()
    vfs.agent_id = "abcd"
    return SandboxManager(vfs=vfs, user_id="1")


class TestSandboxManagerConcurrencyReject:
    def test_exec_code_marks_error_code_when_limit_reached(self):
        """并发已满 → exec_code 的返回值必须能区分「限流拒绝」。"""
        manager = _make_manager()
        with patch("services.sandbox_manager._global_concurrency_limiter") as lim:
            lim.acquire.return_value = False
            lim.max_concurrent = 5
            result = manager.exec_code("print(1)")

        assert result.exit_code == 1, "拒绝仍是失败退出码（向后兼容）"
        assert getattr(result, "error_code", "") == "sandbox_concurrency_limit", (
            "并发拒绝必须带 error_code=sandbox_concurrency_limit，"
            "否则上层只能靠 stderr 文本猜"
        )
        assert "沙箱并发已达上限" in result.stderr

    def test_exec_bash_via_sandbox_marks_same_error_code(self):
        """bash 路径的并发拒绝与 python 路径同一口径。"""
        manager = _make_manager()
        with patch("services.sandbox_manager._global_concurrency_limiter") as lim:
            lim.acquire.return_value = False
            lim.max_concurrent = 5
            result = manager._exec_bash_via_sandbox("echo hi")

        assert result.exit_code == 1
        assert getattr(result, "error_code", "") == "sandbox_concurrency_limit"


# ────────────────────────────────────────────────────────────────────
# 2. /api/sandbox/execute：429 + Retry-After + error_code
# ────────────────────────────────────────────────────────────────────

def _limit_result() -> ExecResult:
    """走真实 exec_code 的并发拒绝路径产出结果（不耦合实现里的私有类名）。"""
    manager = _make_manager()
    with patch("services.sandbox_manager._global_concurrency_limiter") as lim:
        lim.acquire.return_value = False
        lim.max_concurrent = 5
        return manager.exec_code("print(1)")


@pytest.fixture
def sandbox_client():
    """带依赖覆盖的 TestClient：跳过登录 / CSRF，只测 execute 的响应语义。"""
    from main import app
    from utils.auth import get_current_user
    from utils.csrf import csrf_protect

    user = MagicMock()
    user.id = 1
    user.username = "tester"
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[csrf_protect] = lambda: None
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(csrf_protect, None)


class TestSandboxExecuteEndpointSemantics:
    def test_concurrency_reject_returns_429_with_retry_after(self, sandbox_client):
        """running=5 时的拒绝 ⇒ 429（不是 200），并有 Retry-After 与 error_code。"""
        limit_result = _limit_result()
        manager = MagicMock()
        manager.exec_code.return_value = limit_result

        with ExitStack() as stack:
            stack.enter_context(patch(
                "routers.sandbox._get_sandbox_manager", return_value=manager))
            stack.enter_context(patch("routers.sandbox.require_agent_owner"))
            stack.enter_context(patch("routers.sandbox.SessionLocal"))
            resp = sandbox_client.post(
                "/api/sandbox/execute",
                json={
                    "code": "print(1)",
                    "agent_hash": "abcd",
                    "parallel": False,
                    "lock_behavior": "wait_3s",
                },
            )

        assert resp.status_code == 429, (
            f"并发拒绝必须用 HTTP 429/503 表达，实际 {resp.status_code}: {resp.text[:200]}"
        )
        assert resp.headers.get("Retry-After"), "429 必须带 Retry-After（秒）"
        assert int(resp.headers["Retry-After"]) >= 1
        body = resp.json()
        detail = body.get("detail")
        assert isinstance(detail, dict), body
        assert detail.get("error_code") == "sandbox_concurrency_limit"
        # 向后兼容：旧客户端读的字段仍在
        assert detail.get("exit_code") == 1
        assert detail.get("stdout") == ""
        assert "沙箱并发已达上限" in detail.get("stderr", "")
        assert detail.get("sandbox_id") == limit_result.sandbox_id
        assert detail.get("retry_after") == int(resp.headers["Retry-After"])

    def test_normal_result_still_returns_200(self, sandbox_client):
        """非限流的正常结果不得被误判成 429（回归守卫）。"""
        manager = MagicMock()
        manager.exec_code.return_value = ExecResult(
            stdout="ok\n", stderr="", exit_code=0, sandbox_id="abc123def456"
        )
        with ExitStack() as stack:
            stack.enter_context(patch(
                "routers.sandbox._get_sandbox_manager", return_value=manager))
            stack.enter_context(patch("routers.sandbox.require_agent_owner"))
            stack.enter_context(patch("routers.sandbox.SessionLocal"))
            resp = sandbox_client.post(
                "/api/sandbox/execute",
                json={"code": "print(1)", "agent_hash": "abcd",
                      "parallel": False, "lock_behavior": "wait_3s"},
            )
        assert resp.status_code == 200, resp.text[:200]
        assert resp.json()["exit_code"] == 0


# ────────────────────────────────────────────────────────────────────
# 3. ToolOutcome：bash 工具层的 "[stderr] Error: …" 必须被判为限流失败
# ────────────────────────────────────────────────────────────────────

class TestToolOutcomeLimitClassification:
    def test_stderr_wrapped_limit_message_is_failed_with_limit_code(self):
        """bash 工具把 stderr 包成 `[stderr] …`（不以 Error: 开头），仍须判失败。"""
        raw = f"[stderr] {LIMIT_STDERR}\n[退出码: 1]"
        outcome = ae.ToolOutcome.from_legacy(raw)

        assert outcome.status == "failed", (
            "并发拒绝被 bash 层包成 [stderr] 后曾被判成 ok —— 这是 run 假成功的原因"
        )
        assert outcome.error_code == "sandbox_concurrency_limit"
        assert outcome.retryable is True, "限流是可重试失败"

    def test_unrelated_error_string_not_tagged_as_limit(self):
        """普通错误文本不得被贴上限流码（避免把什么都当限流）。"""
        for raw in ("[stderr] Error: 文件不存在\n[退出码: 1]",
                    "Error: 文件不存在",
                    "[退出码: 1] 超时"):
            outcome = ae.ToolOutcome.from_legacy(raw)
            assert outcome.error_code != "sandbox_concurrency_limit", raw

    def test_normal_text_still_ok(self):
        assert ae.ToolOutcome.from_legacy("[stderr] 只是日志\n[退出码: 0]").status == "ok"


# ────────────────────────────────────────────────────────────────────
# 4. chat() 终态：工具限流 ⇒ partial + tool_errors
# ────────────────────────────────────────────────────────────────────

def _make_chat_service() -> ChatService:
    """与 tests/test_chat_terminal_contract.py 同构：__new__ 注入，不碰真实 DB。"""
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
    async def _gen(messages):
        for s in steps:
            yield s
    return _gen


async def _run_chat(svc, steps_factory):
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
        stack.enter_context(patch.object(svc, "_save_conversation", new=MagicMock(return_value=None)))
        stack.enter_context(patch.object(svc.executor, "chat_with_tools", new=steps_factory))
        async for evt in svc.chat(input=ChatInput(text="hello")):
            events.append(evt)
    return events


def _tool_result_step(tool_result: str, *, name="sandbox_exec") -> Step:
    """模拟 executor 产出的 tool_result step（metadata 走 ToolOutcome 适配）。"""
    outcome = ae.ToolOutcome.from_legacy(tool_result, log_ref="c1")
    return Step(
        step_type="tool_result",
        content=tool_result,
        tool_name=name,
        tool_result=tool_result,
        tool_call_id="c1",
        metadata=outcome.as_metadata(),
    )


class TestChatTerminalReflectsToolLimit:
    @pytest.mark.asyncio
    async def test_rate_limited_tool_makes_done_partial_with_tool_errors(self):
        """工具被并发限流：模型答完也不能报 succeeded（DONE 必须可区分）。"""
        svc = _make_chat_service()
        steps = _steps(
            Step(step_type="token", content="沙箱忙，稍后再试。"),
            _tool_result_step(f"[stderr] {LIMIT_STDERR}\n[退出码: 1]"),
        )
        events = await _run_chat(svc, steps)

        dones = [e for e in events if e.type == ChatEventType.DONE]
        assert len(dones) == 1, "每次流恰好一个终止 DONE"
        meta = dones[0].metadata or {}

        assert meta.get("outcome") == "partial", (
            "工具被限流时 run 终态不得是 succeeded（真机：6/6 全 succeeded）"
        )
        assert meta.get("error_code") == "sandbox_concurrency_limit"
        assert meta.get("retryable") is True
        tool_errors = meta.get("tool_errors")
        assert isinstance(tool_errors, list) and tool_errors, (
            "DONE 必须带 tool_errors[]，客户端才能区分「答完」与「工具被限流」"
        )
        assert tool_errors[0].get("tool") == "sandbox_exec"
        assert tool_errors[0].get("error_code") == "sandbox_concurrency_limit"
        # 会话仍然保存（用户确实拿到了回答），不因 partial 丢历史
        assert meta.get("history_persisted") is True

    @pytest.mark.asyncio
    async def test_non_limit_tool_failure_keeps_succeeded_with_detail(self):
        """普通工具失败（如文件不存在）不改变 succeeded 语义，只追加明细。"""
        svc = _make_chat_service()
        steps = _steps(
            Step(step_type="token", content="没找到那个文件。"),
            _tool_result_step("Error: 文件不存在: /a.txt"),
        )
        events = await _run_chat(svc, steps)

        dones = [e for e in events if e.type == ChatEventType.DONE]
        meta = dones[0].metadata or {}
        assert meta.get("outcome") == "succeeded", "非限流工具失败仍按「模型答完」计"
        assert meta.get("history_persisted") is True
        assert meta.get("tool_errors"), "但仍应给出工具失败明细，便于审计"
        assert meta["tool_errors"][0]["error_code"] != "sandbox_concurrency_limit"

    @pytest.mark.asyncio
    async def test_all_tools_ok_has_no_tool_errors(self):
        """全成功时不得凭空造 tool_errors（回归守卫）。"""
        svc = _make_chat_service()
        steps = _steps(
            Step(step_type="token", content="done"),
            _tool_result_step("ok result", name="web_search"),
        )
        events = await _run_chat(svc, steps)
        meta = [e for e in events if e.type == ChatEventType.DONE][0].metadata or {}
        assert meta.get("outcome") == "succeeded"
        assert not meta.get("tool_errors")
