"""
R3b / T05 目标契约测试：SSE 终止 DONE 透传 + 稳定工具调用 ID（R3 后半切片）。

本文件**先于生产修复编写**，用来证明当前实现是「红」的（R3a 已登记的两个
明确交接缺口）：

    1. web_channel_service.chat_stream 的 SSE 层遇 ChatEventType.ERROR 即
       `return`，ChatService 级的终止 DONE 与新增 metadata（outcome /
       error_code / retryable / history_persisted）到不了客户端；失败流
       直接断流、没有终端 done。
    2. web_channel_service 为每次工具调用另造 `uuid4()`，与 provider /
       executor 的 stable logical call id 无关；agent_executor 多工具时把
       多个调用合并成一个 Step 且 `tool_call_id=None`，无法对账。
    3. 前端 agent_chat.html 在 error 时 `aiMessageEl.remove()` 删掉已流出的
       部分回答；且没有「未完成 / 未保存」的最小终态呈现。

设计约束（与方案 §5.2 / §5.7 / 附录 A §A.7 一致）：
    - 只测 shared executor + classic Web SSE 适配层边界；不连真实模型/DB/
      网络/浏览器。用 fake ChatService 事件流 / fake llm_service / monkeypatch
      驱动**真实业务方法**（chat_stream / chat_with_tools），不 mock 被测对象
      本身、不 xfail、不删断言、不改其它测试现有断言。
    - 前端契约以「模板源码断言」形式覆盖（本轮不启动浏览器，真实渲染登记
      为 UNVERIFIED）；SSE 字段契约用解析真实 chat_stream 输出字符串覆盖。
    - 旧字段兼容：新增字段只追加、不删旧字段，旧客户端忽略未知字段不崩。

兼容基线（SETUP_COMPLETE=true + 合成 JWT_SECRET）：本机无 MySQL 的环境性失败
不属本切片；本文件用 __new__ 显式注入状态 / fake DB，绕开真实连接，用例稳定可重复。
"""

import asyncio
import json
import os
import re
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from models.chat import ChatEvent, ChatEventType
from services.agent_executor import AgentExecutor
import services.agent_executor as ae
from services.web_channel_service import WebChannelService
from services.tools.base import Step

pytestmark = pytest.mark.unit

_TEMPLATE = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "templates", "agent_chat.html")
)


# ─────────────────────────────────────────────
# Helpers：构造不触达真实 DB / 模型 / 网络的被测对象
# ─────────────────────────────────────────────

class _FakeAgent:
    hash = "abcd"
    agent_mode = "classic"


class _FakeSession:
    """classic Web ConversationSession 的最小内存替身（messages 是 JSON 字符串）。"""

    def __init__(self):
        self.session_id = "sess_web_test"
        self.topic = "[web]"
        self.messages = "[]"
        self.message_count = 0
        self.updated_at = None
        self.is_archived = False


class _FakeChatService:
    """替换 services.web_channel_service.ChatService，按脚本吐真实 ChatEvent。

    被测对象 chat_stream 完全真实；这里只是替换它的**协作方**（ChatService），
    注入 R3a chat() 会输出的那组事件（ERROR 后跟终止 DONE）。
    """

    def __init__(self, events, **_kwargs):
        self._events = events
        self.context = SimpleNamespace(history=[])
        self._history_loaded_from_session = False

    async def chat(self, input=None, **kwargs):
        for e in self._events:
            yield e


def _make_web_service():
    """用 __new__ 构造 WebChannelService，绕开真实 __init__ / ownership 查询。"""
    svc = WebChannelService.__new__(WebChannelService)
    svc.db = MagicMock()  # add_message 的 commit 是 no-op
    svc.user_id = 42
    svc.channel = "web"
    svc._agent_hash = "abcd"
    svc._agent = _FakeAgent()  # agent_hash 属性直接返回缓存，不查 DB
    return svc


def _err(md=None, msg="boom"):
    md = md or {}
    merged = {"outcome": "failed", "error_code": "llm_error",
              "retryable": True, "terminal": True}
    merged.update(md)
    return ChatEvent(type=ChatEventType.ERROR, error_message=msg, metadata=merged)


def _done(outcome="failed", history_persisted=False, **extra):
    md = {"channel": "web", "outcome": outcome,
          "history_persisted": history_persisted}
    md.update(extra)
    return ChatEvent(type=ChatEventType.DONE, content="partial", metadata=md)


def _text(content):
    return ChatEvent(type=ChatEventType.TEXT, content=content)


def _tool_call(name, call_id, args=None):
    return ChatEvent(
        type=ChatEventType.TOOL_CALL, tool_name=name,
        tool_args=args if args is not None else {"query": "x"},
        content="🔧 " + name,
        metadata={"tool_call_id": call_id},
    )


def _tool_result(name, call_id, result):
    return ChatEvent(
        type=ChatEventType.TOOL_RESULT, tool_name=name,
        tool_result=result, content="✅ " + result,
        metadata={"tool_call_id": call_id},
    )


async def _collect_sse(events):
    """驱动真实 chat_stream，收集并解析其产出的 SSE 字符串。"""
    svc = _make_web_service()
    session = _FakeSession()
    chunks = []
    with ExitStack() as stack:
        stack.enter_context(patch(
            "services.web_channel_service.ChatService",
            new=lambda **kw: _FakeChatService(events)))
        stack.enter_context(patch.object(
            svc, "get_or_create_session", return_value=session))
        stack.enter_context(patch.object(svc, "_is_im_agent", return_value=False))
        async for s in svc.chat_stream("hello", channel="web"):
            chunks.append(s)
    return _parse_sse(chunks)


def _parse_sse(chunks):
    """把 'event: X\\ndata: {...}\\n\\n' 解析为 [(event_type, data_dict), ...]。

    SSE 注释（: flush / : keepalive）没有 event/data 行，自动跳过。
    """
    out = []
    for chunk in chunks:
        etype, data = None, None
        for line in chunk.strip().split("\n"):
            if line.startswith("event: "):
                etype = line[7:]
            elif line.startswith("data: ") and data is None:
                data = json.loads(line[6:])
        if etype is not None and data is not None:
            out.append((etype, data))
    return out


def _dones(parsed):
    return [d for (t, d) in parsed if t == "done"]


def _errors(parsed):
    return [d for (t, d) in parsed if t == "error"]


def _pipeline_with_ids(parsed):
    return [d for (t, d) in parsed
            if t == "pipeline" and "tool_call_id" in d]


# ─────────────────────────────────────────────
# A. SSE 终止 DONE 透传（先红）
# ─────────────────────────────────────────────

class TestSSETerminalDoneContract:

    @pytest.mark.asyncio
    async def test_model_failure_reaches_client_as_single_failed_done(self):
        """模型失败 → 客户端仍收到恰好一个终止 DONE，且 outcome != succeeded。

        基线：ERROR 即 return，客户端 0 个 done（断流）。目标：1 个 failed done。
        """
        parsed = await _collect_sse([
            _text("partial answer"),
            _err(),
            _done("failed", False, error_code="llm_error", retryable=True),
        ])
        dones = _dones(parsed)
        assert len(dones) == 1, "失败流必须恰好有一个终止 DONE（不得断流、不得重复）"
        assert dones[0].get("outcome") not in (None, "succeeded"), \
            "终止 DONE 的 outcome 必须真实表达失败，不能是 succeeded/缺失"
        assert dones[0].get("history_persisted") is False
        # 保留部分回答：已流出的 token 不被删掉
        tokens = [d.get("content") for (t, d) in parsed if t == "token"]
        assert "partial answer" in tokens, "失败/部分完成时不得删除已流出的 token"
        assert _errors(parsed), "ERROR 事件仍须透传给客户端"

    @pytest.mark.asyncio
    async def test_no_second_terminal_done_after_error(self):
        """ERROR 后即便出现第二个（成功样）DONE，也只能有一个终止 done。"""
        parsed = await _collect_sse([
            _text("A"),
            _err(),
            _done("failed", False, error_code="llm_error", retryable=True),
            _done("succeeded", True),  # 迟到的第二个 DONE：不得产生第二个终端 done
        ])
        dones = _dones(parsed)
        assert len(dones) == 1, "每次流最多一个终止 DONE"
        assert dones[0].get("outcome") == "failed", "迟到 DONE 不得把已知失败改成成功"
        assert dones[0].get("history_persisted") is False

    @pytest.mark.asyncio
    async def test_error_then_done_never_flips_known_failure(self):
        """防御性：已知 ERROR 后，即便 DONE 声称 succeeded，终端 done 仍为失败。"""
        parsed = await _collect_sse([
            _text("A"),
            _err({"outcome": "partial", "error_code": "tool_loop_timeout"}),
            _done("succeeded", True),  # 与本流已知失败矛盾
        ])
        dones = _dones(parsed)
        assert len(dones) == 1
        assert dones[0].get("outcome") in ("failed", "partial"), \
            "ERROR 后的 DONE 不得改变已知失败"
        assert dones[0].get("history_persisted") is False

    @pytest.mark.asyncio
    async def test_new_fields_passthrough_on_error_and_done(self):
        """outcome / error_code / retryable / history_persisted 透传到 SSE 事件。"""
        parsed = await _collect_sse([
            _text("A"),
            _err({"error_code": "provider_unavailable", "retryable": False}),
            _done("failed", False, error_code="provider_unavailable",
                  retryable=False),
        ])
        err = _errors(parsed)[0]
        # 旧字段不删
        assert err.get("code") == "LLM_ERROR"
        assert err.get("message")
        # 新字段追加
        assert err.get("outcome") == "failed"
        assert err.get("error_code") == "provider_unavailable"
        assert err.get("retryable") is False

        done = _dones(parsed)[0]
        assert done.get("outcome") == "failed"
        assert done.get("history_persisted") is False
        assert done.get("error_code") == "provider_unavailable"
        assert done.get("retryable") is False

    @pytest.mark.asyncio
    async def test_history_persisted_false_is_exposed_on_done(self):
        """history_persisted=false 到达客户端 → 前端才有依据不显示「已保存」。

        （前端渲染的源码契约见 TestFrontendDeliveryStatusContract；浏览器真实
        渲染本轮 UNVERIFIED。）
        """
        parsed = await _collect_sse([
            _text("A"),
            _err(),
            _done("failed", False),
        ])
        dones = _dones(parsed)
        assert len(dones) == 1
        assert "history_persisted" in dones[0], "done 事件必须携带 history_persisted"
        assert dones[0]["history_persisted"] is False

    @pytest.mark.asyncio
    async def test_normal_path_done_keeps_legacy_fields_and_adds_new(self):
        """正常路径 characterization：旧字段 session_id/usage 保留，新字段只追加。"""
        parsed = await _collect_sse([
            _text("hello"),
            _done("succeeded", True, input_tokens=3, output_tokens=7),
        ])
        dones = _dones(parsed)
        assert len(dones) == 1
        d = dones[0]
        # 旧字段（旧客户端依赖）仍在
        assert "session_id" in d
        assert "usage" in d
        # 新增字段（旧客户端忽略不崩）
        assert d.get("outcome") == "succeeded"
        assert d.get("history_persisted") is True


# ─────────────────────────────────────────────
# B. 稳定工具调用 ID（先红）
# ─────────────────────────────────────────────

class TestStableToolCallIdContract:

    @pytest.mark.asyncio
    async def test_each_tool_event_uses_source_call_id_not_fabricated(self):
        """每个工具调用/结果事件使用 provider/executor 的来源 id，不再另造 uuid4。"""
        parsed = await _collect_sse([
            _tool_call("web_search", "call-A"),
            _tool_call("web_search", "call-B"),
            _tool_result("web_search", "call-A", "result-A"),
            _tool_result("web_search", "call-B", "result-B"),
            _done("succeeded", True),
        ])
        id_events = _pipeline_with_ids(parsed)
        ids = [d["tool_call_id"] for d in id_events]
        assert ids, "工具事件必须带 tool_call_id"
        # 来源 id 被直接使用（基线会另造随机 uuid，命中不了）
        assert set(ids) == {"call-A", "call-B"}, \
            f"SSE 工具事件必须使用来源 logical call id，实际={ids}"
        # 每个调用各自有 id（多工具不合并）。TOOL_CALL 的 pipeline 带
        # tool_args，TOOL_RESULT 的 pipeline 不带，据此区分调用/结果事件。
        call_ids = [d["tool_call_id"] for d in id_events if "tool_args" in d]
        assert len(call_ids) == 2 and call_ids[0] != call_ids[1], \
            "多工具时每个调用各自有稳定 id"

    @pytest.mark.asyncio
    async def test_tool_result_id_matches_its_call_id(self):
        """tool_result 的 id 必须与其 tool_call 的来源 id 一致（可贯穿对账）。"""
        parsed = await _collect_sse([
            _tool_call("web_search", "call-A"),
            _tool_call("web_search", "call-B"),
            _tool_result("web_search", "call-A", "result-A"),
            _tool_result("web_search", "call-B", "result-B"),
            _done("succeeded", True),
        ])
        id_events = _pipeline_with_ids(parsed)
        # 结果事件（带 content 前缀 ✅）按来源 id 精确关联
        by_id = {}
        for d in id_events:
            by_id.setdefault(d["tool_call_id"], []).append(d)
        assert set(by_id) == {"call-A", "call-B"}
        for cid, evs in by_id.items():
            assert len(evs) == 2, f"{cid} 的 call/result 未一一关联"


# ─────────────────────────────────────────────
# C. AgentExecutor 每个工具调用一个 Step + 稳定 id（先红）
# ─────────────────────────────────────────────

def _make_executor():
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


async def _collect_executor_steps(executor, tool_calls):
    """驱动真实 AgentExecutor.chat_with_tools，收集全部 Step（fake LLM/工具）。"""
    async def _llm(*args, **kwargs):
        yield {"type": "done", "content": "", "tool_calls": tool_calls}

    steps = []
    with ExitStack() as stack:
        mock_llm = stack.enter_context(patch("services.agent_executor.llm_service"))
        mock_llm.estimate_tokens = MagicMock(return_value=500)
        mock_llm.chat_with_tools_stream = _llm
        stack.enter_context(patch.object(
            executor, "_get_tool_definitions", return_value=[]))
        MockSR = stack.enter_context(patch("services.agent_executor.SmartRouter"))
        MockSR.return_value.route = AsyncMock(return_value=MagicMock(
            direct_reply=None, buffer_msg=None, thinking=False,
            prefetch=[], inject_rules=[],
        ))
        MockVS = stack.enter_context(
            patch("services.vector_search_service.VectorSearchService"))
        MockVS.return_value.search_public_with_quality = AsyncMock(return_value=[])
        IC = stack.enter_context(
            patch("services.interrupt_controller.InterruptController"))
        IC.instance.return_value.consume_pending_messages = MagicMock(return_value=[])
        stack.enter_context(patch.object(
            executor, "_validate_path_with_hint", return_value=None))
        stack.enter_context(patch(
            "models.database.SessionLocal", return_value=MagicMock()))
        stack.enter_context(patch.object(
            executor, "execute_tool",
            new=AsyncMock(return_value="ok result")))
        async for step in executor.chat_with_tools(
                [{"role": "user", "content": "hi"}]):
            steps.append(step)
    return steps


class TestExecutorToolCallIdContract:

    @pytest.mark.asyncio
    async def test_multi_tool_calls_each_have_distinct_source_id(self, monkeypatch):
        """多工具时不再合并成一个 Step 且 tool_call_id=None；每个调用各自有 id。"""
        # 只跑一轮：fake LLM 每轮都返回同一组工具调用，避免重复轮次放大计数。
        monkeypatch.setattr(ae, "MAX_TOOL_ROUNDS", 1, raising=False)
        executor = _make_executor()
        tool_calls = [
            {"id": "c0", "type": "function",
             "function": {"name": "web_search", "arguments": "{}"}},
            {"id": "c1", "type": "function",
             "function": {"name": "web_search", "arguments": "{}"}},
        ]
        steps = await _collect_executor_steps(executor, tool_calls)
        call_steps = [s for s in steps if s.step_type == "tool_call"]
        assert len(call_steps) == 2, \
            f"多工具应各自产生一个 tool_call Step，实际 {len(call_steps)} 个（基线合并为 1）"
        ids = [s.tool_call_id for s in call_steps]
        assert all(ids), f"每个 tool_call Step 必须有稳定来源 id，实际={ids}"
        assert set(ids) == {"c0", "c1"}, f"id 必须等于 provider/executor 来源 id，实际={ids}"
        assert ids[0] != ids[1], "不同调用 id 不得相同"

        result_steps = [s for s in steps if s.step_type == "tool_result"]
        result_ids = [s.tool_call_id for s in result_steps]
        assert set(result_ids) == {"c0", "c1"}, \
            f"tool_result 也必须各自带来源 id，实际={result_ids}"


# ─────────────────────────────────────────────
# D. 前端最小终态呈现（模板源码契约；浏览器真实渲染 UNVERIFIED）
# ─────────────────────────────────────────────

class TestFrontendDeliveryStatusContract:

    def test_saved_indicator_is_gated_on_history_persisted_true(self):
        """history_persisted=false 时前端不显示「已保存」；只在 === true 时显示。"""
        with open(_TEMPLATE, "r", encoding="utf-8") as f:
            html = f.read()
        assert "function renderDeliveryStatus" in html, \
            "缺少最小终态呈现 renderDeliveryStatus"
        m = re.search(
            r"function renderDeliveryStatus\([^)]*\)\s*\{(.*?)\n        \}",
            html, re.S)
        assert m, "无法定位 renderDeliveryStatus 函数体"
        body = m.group(1)
        assert "history_persisted" in body, "终态呈现必须读取 history_persisted"
        assert "未完成" in body, "必须有「未完成 / 保留部分内容」的最小呈现"
        assert "已保存" in body, "必须有「已保存」正向指示（用于门控断言）"
        # 「已保存」只能出现在 history_persisted === true 的分支里
        saved_guard = re.search(
            r"persisted === true[^\n]*\{\s*\n\s*status\.textContent = '[^']*已保存'",
            body)
        assert saved_guard, \
            "「已保存」必须由 history_persisted === true 门控，false 时不得出现"

    def test_error_handlers_preserve_partial_answer(self):
        """error 处理不得再删除 aiMessageEl（保留已流出的部分回答）。"""
        with open(_TEMPLATE, "r", encoding="utf-8") as f:
            html = f.read()
        # 基线 3 处 aiMessageEl.remove()：WS onError / SSE error / SSE catch。
        # 修复后两个 error 处理器不再删气泡（仅剩 catch 里对「无任何内容」的兜底）。
        assert html.count("aiMessageEl.remove()") <= 1, \
            "error 处理不得删除已流出的部分回答气泡"
        # 两个 error 处理块里都不得再出现 remove
        ws_err = re.search(
            r"ConnectionManager\.onError = \(msg\) => \{(.*?)\n            \};",
            html, re.S)
        sse_err = re.search(
            r"if \(eventType === 'error'\) \{(.*?)\n                            \}",
            html, re.S)
        assert ws_err, "未找到 WS onError 处理块"
        assert sse_err, "未找到 SSE error 处理块"
        assert "aiMessageEl.remove()" not in ws_err.group(1), \
            "WS error 处理不得删除部分回答气泡"
        assert "aiMessageEl.remove()" not in sse_err.group(1), \
            "SSE error 处理不得删除部分回答气泡"
