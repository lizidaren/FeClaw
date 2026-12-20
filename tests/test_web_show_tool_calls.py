"""Web「显示工具调用」开关（channels/web/show_tool_calls）消费方回归。

开关 ON：
* SSE 在原有 event: pipeline 之外额外发 event: tool / event: tool_result
  （带 tool_call_id / tool_name），且 pipeline 事件保持原样（contract 兼容）；
* 前端模板 SHOW_TOOL_CALLS 为真时渲染 .tool-call / .tool-result，
  历史消息 _messageHtml 也渲染 msg.tool_calls（并 escapeHtml 防 XSS）。
开关 OFF：不新增任何 SSE 事件，前端不渲染（行为与旧版一致）。
"""

import asyncio
import json
import os
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from models.chat import ChatEvent, ChatEventType
from services.web_channel_service import (
    WebChannelService,
    is_web_show_tool_calls_enabled,
)

pytestmark = pytest.mark.unit

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TEMPLATE = os.path.join(_ROOT, "templates", "agent_chat.html")


class _FakeAgent:
    hash = "abcd"
    agent_mode = "classic"


class _FakeSession:
    def __init__(self):
        self.session_id = "sess_web_tool_test"
        self.topic = "[web]"
        self.messages = "[]"
        self.message_count = 0
        self.updated_at = None
        self.is_archived = False


class _FakeChatService:
    def __init__(self, events, **_kwargs):
        self._events = events
        self.context = SimpleNamespace(history=[])
        self._history_loaded_from_session = False

    async def chat(self, input=None, **kwargs):
        for e in self._events:
            yield e


def _make_web_service():
    svc = WebChannelService.__new__(WebChannelService)
    svc.db = MagicMock()
    svc.user_id = 42
    svc.channel = "web"
    svc._agent_hash = "abcd"
    svc._agent = _FakeAgent()
    return svc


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


def _done(outcome="succeeded", history_persisted=True):
    return ChatEvent(
        type=ChatEventType.DONE,
        content="",
        metadata={
            "channel": "web", "outcome": outcome,
            "history_persisted": history_persisted,
        },
    )


async def _collect(events, show_tools: bool):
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
        stack.enter_context(patch(
            "services.web_channel_service.is_web_show_tool_calls_enabled",
            return_value=show_tools))
        async for s in svc.chat_stream("hello", channel="web"):
            chunks.append(s)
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


@pytest.fixture(scope="module")
def tool_events():
    return [
        _tool_call("web_search", "call-1", {"query": "feclaw"}),
        _tool_result("web_search", "call-1", "搜索结果 A"),
        _done(),
    ]


class TestHelper:
    def test_empty_agent_hash_is_false(self):
        assert is_web_show_tool_calls_enabled(None) is False
        assert is_web_show_tool_calls_enabled("") is False

    def test_reads_effective_config_value(self):
        svc = MagicMock()
        svc.get_effective_config.return_value = {"show_tool_calls": True}
        with patch("services.agent_tools_service.AgentToolsService",
                   return_value=svc) as cls:
            assert is_web_show_tool_calls_enabled("abcd") is True
            cls.assert_called_once_with("abcd")
            svc.get_effective_config.assert_called_once_with("web")

    def test_read_failure_returns_false(self):
        svc = MagicMock()
        svc.get_effective_config.side_effect = RuntimeError("db down")
        with patch("services.agent_tools_service.AgentToolsService",
                   return_value=svc):
            assert is_web_show_tool_calls_enabled("abcd") is False


class TestSSEEvents:
    def test_show_tools_on_emits_tool_and_tool_result(self, tool_events):
        parsed = asyncio.run(_collect(tool_events, show_tools=True))
        tools = [d for (t, d) in parsed if t == "tool"]
        results = [d for (t, d) in parsed if t == "tool_result"]
        assert len(tools) == 1
        assert tools[0]["tool_name"] == "web_search"
        assert tools[0]["tool_call_id"] == "call-1"
        assert "content" in tools[0]
        assert len(results) == 1
        assert results[0]["tool_name"] == "web_search"
        assert results[0]["tool_call_id"] == "call-1"
        assert results[0]["content"] == "搜索结果 A"

    def test_show_tools_off_emits_no_tool_events(self, tool_events):
        parsed = asyncio.run(_collect(tool_events, show_tools=False))
        assert [d for (t, d) in parsed if t == "tool"] == []
        assert [d for (t, d) in parsed if t == "tool_result"] == []

    def test_pipeline_events_still_emitted_when_on(self, tool_events):
        parsed = asyncio.run(_collect(tool_events, show_tools=True))
        with_ids = [d for (t, d) in parsed
                    if t == "pipeline" and "tool_call_id" in d]
        assert len(with_ids) == 2
        assert with_ids[0]["tool_call_id"] == "call-1"
        assert with_ids[0]["tool_name"] == "web_search"
        assert with_ids[1]["tool_call_id"] == "call-1"
        assert with_ids[1]["content"] == "搜索结果 A"

    def test_pipeline_events_still_emitted_when_off(self, tool_events):
        parsed = asyncio.run(_collect(tool_events, show_tools=False))
        with_ids = [d for (t, d) in parsed
                    if t == "pipeline" and "tool_call_id" in d]
        assert len(with_ids) == 2


class TestTemplateContract:
    @staticmethod
    def _html():
        with open(_TEMPLATE, encoding="utf-8") as fh:
            return fh.read()

    def test_template_has_show_tool_calls_flag(self):
        html = self._html()
        assert "const SHOW_TOOL_CALLS" in html
        assert "show_tool_calls" in html

    def test_streaming_branches_are_gated(self):
        html = self._html()
        tool_idx = html.index("if (eventType === 'tool')")
        result_idx = html.index("if (eventType === 'tool_result')")
        pipeline_idx = html.index("if (eventType === 'pipeline')")
        assert "SHOW_TOOL_CALLS" in html[tool_idx:pipeline_idx]
        assert "SHOW_TOOL_CALLS" in html[result_idx:pipeline_idx]
        # pipeline branch 跳过带 tool_call_id 的事件（避免重复）
        pipe_slice = html[pipeline_idx:html.index("if (eventType === 'search_progress')")]
        assert "data.tool_call_id && SHOW_TOOL_CALLS" in pipe_slice

    def test_ws_branches_are_gated(self):
        html = self._html()
        on_tool = html.index("ConnectionManager.onTool = (msg) => {")
        assert "SHOW_TOOL_CALLS" in html[on_tool:on_tool + 200]
        on_result = html.index("ConnectionManager.onToolResult = (msg) => {")
        assert "SHOW_TOOL_CALLS" in html[on_result:on_result + 200]

    def test_message_html_renders_tool_calls_with_escape(self):
        html = self._html()
        start = html.index("function _messageHtml")
        end = html.index("function _renderGenUIInMount")
        body = html[start:end]
        assert "SHOW_TOOL_CALLS" in body
        assert "msg.tool_calls" in body
        assert "escapeHtml" in body
        assert "tool-call" in body
        assert "tool-result" in body
