r"""S-1 —— LLM 请求整体超时 + 应用层并发闸（上游无超时挂起的兜底）。

缺陷（见 ``notes/refactor/verify/deadlock/REPORT.md`` §5.4）
--------------------------------------------------------
httpcore 的 HTTP/2 ``_max_streams_semaphore.acquire()`` **不在任何 httpx timeout
内**：连接池的 ``pool=10s`` 只包 ``wait_for_connection()``。服务端
``MAX_CONCURRENT_STREAMS=100`` 一旦被「开了不结束」的流占满，第 101 个请求就
**永久卡住**：没有 socket、没有 read timeout、事件循环完全空闲、线程全 S。

本文件锁定两条应用层兜底（都在 ``services/llm_service.py``）：

1. **整体墙钟 + 空闲上限**：连接建立（``client.send``，信号量就在里面）与流式
   消费都包了 ``asyncio.wait_for``，超时抛 ``llm_stream_timeout``；
2. **应用层并发闸**：自建信号量（默认 20 < 100），排队超过
   ``LLM_CONCURRENCY_WAIT_TIMEOUT`` ⇒ ``llm_concurrency_limited``，绝不无限排队。

先红证据（基线 ``524ac0f``）
---------------------------
* 100 条未完成流占满后，第 101 个请求在本文件的 5s 外层 ``wait_for`` 里超时
  （``asyncio.TimeoutError``）—— 即真实产品里就是永久挂起；
* 基线没有 ``LLMStreamTimeout`` / ``LLMConcurrencyLimited`` / 并发闸。

未验证层：真实 100 条流占满（需压测真实 DeepSeek 连接）、uvloop 下的取消行为。
"""

import asyncio
import time

import pytest

pytestmark = pytest.mark.unit

httpx = pytest.importorskip("httpx")


# ══════════════════════════════════════════════════════════════════════════
# 假 httpcore/httpx transport：用「永不结束的流」占满 HTTP/2 流槽位
# ══════════════════════════════════════════════════════════════════════════


class _HangingStream(httpx.AsyncByteStream):
    """已建立但永不返回数据的响应体（一条「开了不结束」的 h2 流）。"""

    async def __aiter__(self):
        await asyncio.Event().wait()
        yield b""  # pragma: no cover - 永远不会到达

    async def aclose(self) -> None:
        return None


class _CapacityTransport(httpx.AsyncBaseTransport):
    """模拟 httpcore 的 ``_max_streams_semaphore``：容量满后**永久等待**。

    关键：等待处没有任何 timeout —— 与 httpcore 的 ``semaphore.acquire()`` 同形。
    """

    def __init__(self, capacity: int = 100):
        self.capacity = capacity
        self.in_flight = 0
        self.blocked = 0

    async def handle_async_request(self, request):
        if self.in_flight >= self.capacity:
            self.blocked += 1
            await asyncio.Event().wait()  # 无 timeout：第 101 个请求永久挂起
        self.in_flight += 1
        return httpx.Response(200, stream=_HangingStream())


class _RelayStream(httpx.AsyncByteStream):
    """先发一条 token，然后等 ``release``；放行后发 ``[DONE]``。

    用于并发闸测试：第一条流在「占用槽位」期间不结束。
    """

    def __init__(self, release: asyncio.Event):
        self.release = release

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
        await self.release.wait()
        yield b"data: [DONE]\n\n"

    async def aclose(self) -> None:
        return None


class _IdleAfterFirstChunkStream(httpx.AsyncByteStream):
    """发一条 token 后永久静默：验证「中途无数据」也会被有界中止。"""

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
        await asyncio.Event().wait()
        yield b""  # pragma: no cover

    async def aclose(self) -> None:
        return None


def _patch_provider(monkeypatch):
    """不依赖真实 API key：把 provider 解析固定到测试地址。"""
    from services import llm_service as mod

    monkeypatch.setattr(
        mod, "_resolve_provider",
        lambda name: ("test-key", "https://llm.invalid/v1"),
    )


def _service_with_client(monkeypatch, client):
    from services import llm_service as mod

    service = mod.LLMService()

    async def _client():
        return client

    monkeypatch.setattr(service, "_ensure_http_client", _client)
    return service


def _consume(agen):
    async def _run():
        events = []
        async for event in agen:
            events.append(event)
        return events

    return _run()


# ══════════════════════════════════════════════════════════════════════════
# ① 100 条流占满后，第 101 个请求必须「有界失败」而不是永久挂起
# ══════════════════════════════════════════════════════════════════════════


def test_101st_request_times_out_instead_of_hanging_forever(monkeypatch):
    from services.llm_service import LLMStreamTimeout

    _patch_provider(monkeypatch)
    # 关闭应用层并发闸，单独验证「整体超时」这一层兜底。
    from services import llm_service as mod

    monkeypatch.setattr(mod.settings, "LLM_MAX_CONCURRENT_REQUESTS", 0)
    monkeypatch.setattr(mod.settings, "LLM_REQUEST_TIMEOUT", 0.4)
    monkeypatch.setattr(mod.settings, "LLM_STREAM_IDLE_TIMEOUT", 0.4)

    async def _scenario():
        transport = _CapacityTransport(capacity=100)
        client = httpx.AsyncClient(transport=transport)
        try:
            # 占满 100 条「未完成流」：每条都建立了响应但 body 永不结束。
            request = client.build_request(
                "POST", "https://llm.invalid/v1/chat/completions", json={"x": 1})
            held = [await client.send(request, stream=True) for _ in range(100)]
            assert transport.in_flight == 100

            service = _service_with_client(monkeypatch, client)
            agen = service.chat_with_tools_stream(
                messages=[{"role": "user", "content": "hi"}],
                provider="deepseek",
                model="deepseek-chat",
            )
            started = time.monotonic()

            async def _expect_timeout():
                with pytest.raises(LLMStreamTimeout) as excinfo:
                    async for _event in agen:  # noqa: F841
                        pass
                return excinfo

            # 外层再包一层 5s 上限：基线（无任何超时）会在这里失败，而不是挂死测试。
            excinfo = await asyncio.wait_for(_expect_timeout(), timeout=5.0)
            elapsed = time.monotonic() - started

            assert excinfo.value.error_code == "llm_stream_timeout"
            assert elapsed < 3.0, f"第 101 个请求应在有界时间内失败，实际 {elapsed:.1f}s"
            assert transport.blocked >= 1, "第 101 个请求必须真的在等流槽位"

            # 收尾：关闭 100 条悬挂流（不影响断言）。
            for response in held:
                await response.aclose()
        finally:
            await client.aclose()

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# ② 流式消费中途静默 ⇒ 空闲上限兜底（不是只有「连接建不起来」才超时）
# ══════════════════════════════════════════════════════════════════════════


def test_idle_stream_is_aborted_by_idle_timeout(monkeypatch):
    from services.llm_service import LLMStreamTimeout
    from services import llm_service as mod

    _patch_provider(monkeypatch)
    monkeypatch.setattr(mod.settings, "LLM_MAX_CONCURRENT_REQUESTS", 0)
    monkeypatch.setattr(mod.settings, "LLM_REQUEST_TIMEOUT", 10.0)
    monkeypatch.setattr(mod.settings, "LLM_STREAM_IDLE_TIMEOUT", 0.3)

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return httpx.Response(200, stream=_IdleAfterFirstChunkStream())

    async def _scenario():
        client = httpx.AsyncClient(transport=_Transport())
        try:
            service = _service_with_client(monkeypatch, client)
            agen = service.chat_with_tools_stream(
                messages=[{"role": "user", "content": "hi"}],
                provider="deepseek",
                model="deepseek-chat",
            )
            started = time.monotonic()

            async def _run():
                received = []
                async for event in agen:
                    received.append(event)
                return received

            with pytest.raises(LLMStreamTimeout) as excinfo:
                await asyncio.wait_for(_run(), timeout=5.0)
            elapsed = time.monotonic() - started
            assert excinfo.value.error_code == "llm_stream_timeout"
            assert 0.25 <= elapsed < 3.0, f"应按空闲上限 0.3s 中止，实际 {elapsed:.2f}s"
        finally:
            await client.aclose()

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# ③ 应用层并发闸：超限快速失败 + 流结束后释放槽位
# ══════════════════════════════════════════════════════════════════════════


def test_concurrency_gate_fails_fast_then_releases_slot(monkeypatch):
    from services.llm_service import LLMConcurrencyLimited
    from services import llm_service as mod

    _patch_provider(monkeypatch)
    monkeypatch.setattr(mod.settings, "LLM_MAX_CONCURRENT_REQUESTS", 1)
    monkeypatch.setattr(mod.settings, "LLM_CONCURRENCY_WAIT_TIMEOUT", 0.2)
    monkeypatch.setattr(mod.settings, "LLM_REQUEST_TIMEOUT", 10.0)
    monkeypatch.setattr(mod.settings, "LLM_STREAM_IDLE_TIMEOUT", 10.0)

    async def _scenario():
        release = asyncio.Event()

        class _Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                return httpx.Response(200, stream=_RelayStream(release))

        client = httpx.AsyncClient(transport=_Transport())
        try:
            service = _service_with_client(monkeypatch, client)

            def _new_stream():
                return service.chat_with_tools_stream(
                    messages=[{"role": "user", "content": "hi"}],
                    provider="deepseek",
                    model="deepseek-chat",
                )

            first = _new_stream()
            first_event = await asyncio.wait_for(first.__anext__(), timeout=3.0)
            assert first_event["type"] == "token", "第一条流已占住槽位"

            second = _new_stream()
            started = time.monotonic()
            with pytest.raises(LLMConcurrencyLimited) as excinfo:
                await asyncio.wait_for(second.__anext__(), timeout=3.0)
            waited = time.monotonic() - started
            assert excinfo.value.error_code == "llm_concurrency_limited"
            assert excinfo.value.limit == 1
            assert 0.15 <= waited < 2.0, f"应在排队上限后快速失败，实际 {waited:.2f}s"
            await second.aclose()

            # 放行第一条流并消费完 ⇒ 槽位释放
            release.set()
            rest = []
            async for event in first:
                rest.append(event)
            assert [e["type"] for e in rest][-1] == "done"

            # 第三条流应能立即拿到槽位
            third = _new_stream()
            event = await asyncio.wait_for(third.__anext__(), timeout=3.0)
            assert event["type"] == "token"
            release.set()
            async for _event in third:
                pass
        finally:
            await client.aclose()

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# ④ 错误码必须可观测：AgentExecutor 不能把它吞成通用 llm_error
# ══════════════════════════════════════════════════════════════════════════


def _make_executor():
    from unittest.mock import AsyncMock, MagicMock

    from services.agent_executor import AgentExecutor
    from services.execution_context import build_context

    tools = MagicMock()
    tools._truncate_tool_result = AsyncMock(
        side_effect=lambda result, tool_name, tool_args, call_id=None: result)
    ctx = build_context("42", "abcd", "web", policy_mode="full")
    executor = AgentExecutor(agent_hash="abcd", tools=tools, execution_context=ctx)
    profile = MagicMock()
    profile.status = "ready"
    profile.sr_enabled = False
    profile.name = "T"
    profile.description = ""
    executor._agent_profile = profile
    executor._refresh_agent_profile = MagicMock()
    return executor


def _collect_with_stream(stream_func):
    import contextlib

    from unittest.mock import AsyncMock, MagicMock, patch

    executor = _make_executor()
    steps = []
    with contextlib.ExitStack() as stack:
        mock_llm = stack.enter_context(patch("services.agent_executor.llm_service"))
        mock_llm.estimate_tokens = MagicMock(return_value=10)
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

        async def _drive():
            async for step in executor.chat_with_tools(
                [{"role": "user", "content": "hi"}]
            ):
                steps.append(step)

        asyncio.run(_drive())
    return steps


def test_executor_maps_stream_timeout_to_observable_error_code():
    from services.llm_service import LLMStreamTimeout

    def _timeout_stream(*args, **kwargs):
        async def _gen():
            raise LLMStreamTimeout("上游无数据", timeout=0.4)
            yield {}  # pragma: no cover - 让函数成为 async generator

        return _gen()

    steps = _collect_with_stream(_timeout_stream)
    terminal = [s for s in steps if s.step_type in ("terminal", "error")]
    assert terminal, "超时必须产出显式终态步骤"
    codes = {s.metadata.get("error_code") for s in terminal if s.metadata}
    assert "llm_stream_timeout" in codes, f"错误码必须可观测，实际 {codes}"


def test_executor_maps_concurrency_limit_to_observable_error_code():
    from services.llm_service import LLMConcurrencyLimited

    def _limited_stream(*args, **kwargs):
        async def _gen():
            raise LLMConcurrencyLimited("闸满", limit=20, waited=30.0)
            yield {}  # pragma: no cover

        return _gen()

    steps = _collect_with_stream(_limited_stream)
    terminal = [s for s in steps if s.step_type in ("terminal", "error")]
    assert terminal
    codes = {s.metadata.get("error_code") for s in terminal if s.metadata}
    assert "llm_concurrency_limited" in codes, f"错误码必须可观测，实际 {codes}"
