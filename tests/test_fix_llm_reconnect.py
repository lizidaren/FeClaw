r"""L-3 —— LLM 超时/连接异常后丢弃并重建共享 httpx client（半死连接不复活）。

缺陷（真机实测，见 ``notes/refactor/verify/e2e/modules/memory/REPORT.md``
与 ``notes/refactor/verify/deadlock/REPORT.md``）
-----------------------------------------------------------------
* 每 **4–5 条顺序对话**必现卡死：``Done`` 前 120s 无 token，
  ``llm_stream_timeout``；卡住时上游 socket **Recv-Q 恒定不读**、Send-Q=0、
  线程数稳定、``llm_stats`` 最大 id 冻结 ⇒ 卡点在 ``client.send()``，不是读路径；
* 6 并发 6/6 全过、两家 ``MAX_CONCURRENT_STREAMS`` 都 = 128 ⇒ 不是并发耗尽；
* **超时后连接没被丢弃**：卡死后下一条也 120s 失败，再下一条才恢复
  （每次事故 ≈ 2×120s）。根因在应用侧共享 httpx client（``http2=True``、
  连接复用）：一条半死连接被下一条请求复用。

本文件锁定修复后的契约（都在 ``services/llm_service.py``）
--------------------------------------------------------
1. **超时/连接异常后丢弃共享 client**：``LLMStreamTimeout``（含
   ``llm_stream_timeout``）、``httpx.TransportError`` / ``RemoteProtocolError`` /
   ``ReadTimeout`` 之后 ``await client.aclose()`` 且 ``_http_client = None``，
   下一条请求必须拿到**新** client 并成功；
2. **短连接超时**：``LLM_STREAM_CONNECT_TIMEOUT``（默认 30s，< 流空闲 120s）
   只包 ``client.send()``，让半死连接更快暴露；
3. **连续失败阈值**：``LLM_CLIENT_REBUILD_AFTER_TIMEOUTS``（默认 1 = 每次立即
   重建；N>1 = 连续 N 次才重建），成功后清零；
4. **可观测**：重建时 ``[LLM] client rebuilt after timeout ...`` 日志 +
   ``service.client_rebuild_count`` 计数；
5. **不误伤**：单次成功请求不关闭/不重建共享 client；``close_http_client()``
   关闭后置空且幂等（关闭路径不能只 aclose 而把已关闭句柄留着）。

先红证据（基线 ``b4b4dd4``，未修复）：第二条请求复用同一条半死 client，
再次 ``llm_stream_timeout``；``close_http_client()`` 后 ``_http_client`` 仍是
已关闭对象；无 ``LLM_STREAM_CONNECT_TIMEOUT`` / ``client_rebuild_count``。

未验证层：真实「第 5 条卡死」复现（需真 LLM + 顺序对话）、真实 http2 半开连接、
uvloop 下的取消行为 —— 本文件只用**假 transport / 假 client**。
"""

import asyncio
import logging

import pytest

pytestmark = pytest.mark.unit

httpx = pytest.importorskip("httpx")


# ══════════════════════════════════════════════════════════════════════════
# 假 transport：半死连接（send 永不返回）/ 正常 SSE / 传输层报错
# ══════════════════════════════════════════════════════════════════════════


class _HangingTransport(httpx.AsyncBaseTransport):
    """``client.send()`` 永不返回：模拟已建立但半死的 h2 连接 / 等响应头。

    真机上「Recv-Q 恒定不读、Send-Q=0、llm_stats 冻结」的形态就是
    send 阶段拿不到响应头，且没有任何 httpx timeout 能兜住。
    """

    def __init__(self):
        self.sends = 0

    async def handle_async_request(self, request):
        self.sends += 1
        await asyncio.Event().wait()  # 无 timeout，直到外层 wait_for 取消
        raise AssertionError("unreachable")  # pragma: no cover


class _SSEStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        return None


class _SSETransport(httpx.AsyncBaseTransport):
    """一条正常结束的流（一个 token + usage + [DONE]）。"""

    def __init__(self, content: str = "ok"):
        self.sends = 0
        self.content = content

    async def handle_async_request(self, request):
        self.sends += 1
        return httpx.Response(
            200,
            request=request,
            stream=_SSEStream([
                ('data: {"choices":[{"delta":{"content":"%s"}}]}\n\n'
                 % self.content).encode("utf-8"),
                b'data: {"choices":[],"usage":{"total_tokens":3}}\n\n',
                b"data: [DONE]\n\n",
            ]),
        )


class _BrokenTransport(httpx.AsyncBaseTransport):
    """传输层直接报错（对端关闭 h2 连接）。"""

    def __init__(self):
        self.sends = 0

    async def handle_async_request(self, request):
        self.sends += 1
        raise httpx.RemoteProtocolError("peer closed connection")


class _IdleAfterTokenTransport(httpx.AsyncBaseTransport):
    """先给一个 token，然后永久静默（响应头早到了，流中途半死）。"""

    def __init__(self):
        self.sends = 0

    async def handle_async_request(self, request):
        self.sends += 1
        class _IdleStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
                await asyncio.Event().wait()  # 中途半死：不再有数据

            async def aclose(self) -> None:
                return None

        return httpx.Response(
            200,
            request=request,
            stream=_IdleStream(),
        )


# ══════════════════════════════════════════════════════════════════════════
# 夹具：只换 client 工厂，不动 provider / DB
# ══════════════════════════════════════════════════════════════════════════


def _patch_provider(monkeypatch):
    from services import llm_service as mod

    monkeypatch.setattr(
        mod, "_resolve_provider",
        lambda name: ("test-key", "https://llm.invalid/v1"),
    )


def _patch_client_factory(monkeypatch, transports):
    """按顺序给每个新建的 ``httpx.AsyncClient`` 配一个假 transport。

    返回 ``created``：每次 ``_ensure_http_client()`` 真正新建 client 都会 append，
    所以「第二条请求有没有换新 client」可以直接用对象身份判定。
    """
    from services import llm_service as mod

    real_cls = httpx.AsyncClient
    created = []
    queue = list(transports)

    def _factory(*args, **kwargs):
        transport = queue.pop(0) if queue else transports[-1]
        kwargs["transport"] = transport
        client = real_cls(*args, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(mod.httpx, "AsyncClient", _factory)
    return created


def _new_svc(monkeypatch):
    from services import llm_service as mod

    svc = mod.LLMService()
    # 统计写库与本缺陷无关：不发后台 task，避免测试依赖 DB fixture。
    svc._spawn_stat = lambda *args, **kwargs: None  # noqa: SLF001 - 测试替身
    return svc


def _stream(svc):
    return svc.chat_with_tools_stream(
        messages=[{"role": "user", "content": "hi"}],
        provider="deepseek",
        model="deepseek-chat",
    )


async def _drive(agen):
    events = []
    async for event in agen:
        events.append(event)
    return events


async def _close_all(created):
    for client in created:
        try:
            if not client.is_closed:
                await client.aclose()
        except Exception:  # noqa: BLE001 - 收尾
            pass


def _slow_settings(monkeypatch, *, idle=0.3, request=5.0, concurrency=0):
    from services import llm_service as mod

    monkeypatch.setattr(mod.settings, "LLM_REQUEST_TIMEOUT", request)
    monkeypatch.setattr(mod.settings, "LLM_STREAM_IDLE_TIMEOUT", idle)
    monkeypatch.setattr(mod.settings, "LLM_MAX_CONCURRENT_REQUESTS", concurrency)


# ══════════════════════════════════════════════════════════════════════════
# ① 先红主用例：第一条 send 半死 → 丢弃 + 第二条用新 client 成功
# ══════════════════════════════════════════════════════════════════════════


def test_stale_client_discarded_and_next_request_rebuilds(monkeypatch, caplog):
    from services.llm_service import LLMStreamTimeout

    caplog.set_level(logging.WARNING, logger="services.llm_service")
    _patch_provider(monkeypatch)
    _slow_settings(monkeypatch, idle=0.3)

    hang = _HangingTransport()
    ok = _SSETransport("ok")
    created = _patch_client_factory(monkeypatch, [hang, ok])

    async def _scenario():
        svc = _new_svc(monkeypatch)
        try:
            # 第一条：send 永不返回 ⇒ 有界 llm_stream_timeout
            with pytest.raises(LLMStreamTimeout) as excinfo:
                await asyncio.wait_for(_drive(_stream(svc)), timeout=3.0)
            assert excinfo.value.error_code == "llm_stream_timeout"

            # 修复契约：旧 client 被真的关闭 + 句柄置空
            assert len(created) == 1, "第一条请求应当只建了一个 client"
            stale = created[0]
            assert stale.is_closed is True, "超时后必须 aclose 旧共享 client"
            assert svc._http_client is None, "旧句柄必须置空，不能留着复用"
            assert svc.client_rebuild_count == 1

            # 第二条：必须换新 client，并且真的成功（基线会复用半死 client 再超时）
            events = await asyncio.wait_for(_drive(_stream(svc)), timeout=3.0)
            done = [e for e in events if e["type"] == "done"]
            assert done and done[0]["content"] == "ok"
            assert len(created) == 2, "第二条请求必须新建 client"
            assert created[1] is not stale
            assert created[1] is svc._http_client, "新 client 必须回填为共享句柄"
            assert hang.sends == 1, "半死 client 不应再被复用"
            assert ok.sends == 1
        finally:
            await _close_all(created)

    asyncio.run(_scenario())
    assert "client rebuilt after timeout" in caplog.text, (
        "重建必须打可检索日志（[LLM] client rebuilt after timeout ...）"
    )


# ══════════════════════════════════════════════════════════════════════════
# ② 短连接超时：send 阶段用 LLM_STREAM_CONNECT_TIMEOUT，而不是等满 120s 空闲上限
# ══════════════════════════════════════════════════════════════════════════


def test_connect_short_timeout_caps_send_below_idle_timeout(monkeypatch):
    from services import llm_service as mod
    from services.llm_service import LLMStreamTimeout

    _patch_provider(monkeypatch)
    _slow_settings(monkeypatch, idle=30.0, request=60.0)
    monkeypatch.setattr(mod.settings, "LLM_STREAM_CONNECT_TIMEOUT", 0.25)

    hang = _HangingTransport()
    created = _patch_client_factory(monkeypatch, [hang])

    async def _scenario():
        svc = _new_svc(monkeypatch)
        try:
            started = asyncio.get_event_loop().time()
            with pytest.raises(LLMStreamTimeout):
                await asyncio.wait_for(_drive(_stream(svc)), timeout=4.0)
            elapsed = asyncio.get_event_loop().time() - started
            # 空闲上限 30s / 整体 60s，只有短连接超时能在 0.25s 处兜住
            assert 0.2 <= elapsed < 2.0, (
                f"send 阶段应按短超时 0.25s 失败，实际 {elapsed:.2f}s"
            )
            assert svc.client_rebuild_count == 1
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# ③ 连续失败阈值：N>1 时第一次不重建、连续第 N 次才重建
# ══════════════════════════════════════════════════════════════════════════


def test_rebuild_threshold_counts_consecutive_timeouts(monkeypatch):
    from services import llm_service as mod
    from services.llm_service import LLMStreamTimeout

    _patch_provider(monkeypatch)
    _slow_settings(monkeypatch, idle=0.2)
    monkeypatch.setattr(mod.settings, "LLM_CLIENT_REBUILD_AFTER_TIMEOUTS", 2)

    hang = _HangingTransport()
    ok = _SSETransport("after-two")
    created = _patch_client_factory(monkeypatch, [hang, ok])

    async def _scenario():
        svc = _new_svc(monkeypatch)
        try:
            with pytest.raises(LLMStreamTimeout):
                await asyncio.wait_for(_drive(_stream(svc)), timeout=3.0)
            first = created[0]
            assert first.is_closed is False, "阈值未到，不应提前关闭 client"
            assert svc._http_client is first
            assert svc.client_rebuild_count == 0

            with pytest.raises(LLMStreamTimeout):
                await asyncio.wait_for(_drive(_stream(svc)), timeout=3.0)
            assert first.is_closed is True, "连续第 2 次超时必须重建"
            assert svc._http_client is None
            assert svc.client_rebuild_count == 1

            events = await asyncio.wait_for(_drive(_stream(svc)), timeout=3.0)
            done = [e for e in events if e["type"] == "done"]
            assert done and done[0]["content"] == "after-two"
            assert created[1] is svc._http_client
            assert svc._client_failure_streak == 0, "成功一次必须清零连续计数"
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# ④ 传输层错误（RemoteProtocolError）同样丢弃 + 重建
# ══════════════════════════════════════════════════════════════════════════


def test_transport_error_discards_client_then_rebuilds(monkeypatch):
    from services import llm_service as mod
    from unittest.mock import AsyncMock

    _patch_provider(monkeypatch)
    _slow_settings(monkeypatch, idle=5.0)
    # 隔离 fallback：本用例只验证「主提供商连接层失败 → 丢弃 + 重建」，
    # 不让默认 fallback 再发 3 次把 send 次数翻倍。
    monkeypatch.setattr(mod.settings, "FALLBACK_LLM_PROVIDER", "")
    # 重试退避不拖慢测试（与 test_r6_run_budget 同一手法）
    monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())

    broken = _BrokenTransport()
    ok = _SSETransport("fresh")
    created = _patch_client_factory(monkeypatch, [broken, ok])

    async def _scenario():
        svc = _new_svc(monkeypatch)
        try:
            with pytest.raises(httpx.TransportError):
                await asyncio.wait_for(_drive(_stream(svc)), timeout=5.0)
            assert broken.sends == 3, "_retry_call 应重试 3 次后才判定失败"
            assert created[0].is_closed is True
            assert svc.client_rebuild_count == 1
            assert svc._http_client is None

            events = await asyncio.wait_for(_drive(_stream(svc)), timeout=3.0)
            done = [e for e in events if e["type"] == "done"]
            assert done and done[0]["content"] == "fresh"
            assert created[1] is svc._http_client
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 流中途静默（响应头已到）也要丢弃半死连接
# ══════════════════════════════════════════════════════════════════════════


def test_mid_stream_idle_timeout_discards_client(monkeypatch):
    from services import llm_service as mod
    from services.llm_service import LLMStreamTimeout

    _patch_provider(monkeypatch)
    _slow_settings(monkeypatch, idle=0.2)
    monkeypatch.setattr(mod.settings, "LLM_STREAM_CONNECT_TIMEOUT", 5.0)

    idle = _IdleAfterTokenTransport()
    created = _patch_client_factory(monkeypatch, [idle])

    async def _scenario():
        svc = _new_svc(monkeypatch)
        try:
            with pytest.raises(LLMStreamTimeout):
                await asyncio.wait_for(_drive(_stream(svc)), timeout=3.0)
            assert idle.sends == 1
            assert created[0].is_closed is True
            assert svc._http_client is None
            assert svc.client_rebuild_count == 1
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 负对照：成功请求不得关闭 / 重建共享 client（否则等于禁用连接池）
# ══════════════════════════════════════════════════════════════════════════


def test_successful_request_keeps_shared_client(monkeypatch):
    _patch_provider(monkeypatch)
    _slow_settings(monkeypatch, idle=5.0)

    ok = _SSETransport("keep")
    created = _patch_client_factory(monkeypatch, [ok])

    async def _scenario():
        svc = _new_svc(monkeypatch)
        try:
            events = await asyncio.wait_for(_drive(_stream(svc)), timeout=3.0)
            done = [e for e in events if e["type"] == "done"]
            assert done and done[0]["content"] == "keep"
            assert len(created) == 1
            assert created[0].is_closed is False
            assert svc._http_client is created[0]
            assert svc.client_rebuild_count == 0
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# ⑦ close_http_client()：必须关闭 + 置空 + 幂等（关闭路径不能留已关闭句柄）
# ══════════════════════════════════════════════════════════════════════════


def test_close_http_client_closes_and_clears_handle_idempotently(monkeypatch):
    from services import llm_service as mod

    client = httpx.AsyncClient(transport=_SSETransport())

    async def _scenario():
        svc = mod.LLMService()
        svc._http_client = client

        await svc.close_http_client()
        assert client.is_closed is True, "close_http_client 必须真的 aclose"
        assert svc._http_client is None, "关闭后必须置空（不能留已关闭句柄）"

        await svc.close_http_client()  # 幂等：第二次不抛、不改状态
        assert svc._http_client is None

    asyncio.run(_scenario())
