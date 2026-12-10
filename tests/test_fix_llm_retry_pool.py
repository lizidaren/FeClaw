r"""F1/F2/F3 —— LLM「响应头超时重试 + 前后台 client 分离 + 后台跨 await 持池」修复。

证据（``notes/refactor/verify/stream-slots/REPORT.md``）
========================================================
* §4.1：120s ``llm_stream_timeout`` 的唯一形态是「请求已发出、上游 120s 没回
  响应头」；L-3 的 30s send 短超时 + 重建把不可用窗口压到 1×30s，但**超时后
  没有在同一次请求内换连接重试**（§4.1 第 4 条、§5 F1）；
* §2.3(c)：40 连发里 7 条精确 30.0s、14 次 ``QueuePool limit of size 5
  overflow 10 reached, connection timed out, timeout 30.00``、7 个 run
  ``runner_crashed``；后台记忆/画像/反思在 30s 级 LLM 调用期间占着 DB 连接；
* §2.3(d)：后台 ``session_memory`` 与前台**共用同一个** ``http2=True`` client。

本文件锁定三个契约（都在 ``services/``）：
--------------------------------------------------------------------------
F1（``llm_service.py``）
  ``LLMStreamTimeout`` 且**尚未产出任何 token**（send 阶段、由
  ``LLM_STREAM_CONNECT_TIMEOUT`` 判定）时：丢弃半死 client → 用**新 client**
  在同一请求内重试**一次**；仍失败才抛
  ``error_code=llm_upstream_header_timeout``（与 ``llm_stream_timeout`` 区分）。
  一旦有 token（响应头已到、流中途静默）**永不重试**（会重复输出）。
  重试只允许一次，``llm_diag`` 的 ``rebuilds`` 只 +1。

F2（``llm_service.py``）
  后台非流式调用（session_memory / user_profile / reflection）走
  ``background=True`` ⇒ 独立 ``http2=False`` client；前台超时丢弃**不波及**后台，
  后台重建也不影响前台。

F3（``models/database.py`` + 后台任务）
  DB 池 ``pool_size`` 5→10、``max_overflow`` 10→20、``pool_timeout`` 30s→10s；
  后台任务**不得跨 await 持有（已开事务的）Session**（摘要写入先 commit 再向量化）。

先红证据（基线 ``eb5d059``，未修复）
-----------------------------------
* F1：首连无响应头（假 transport 挂起）⇒ 直接 ``LLMStreamTimeout``，
  ``hang.sends == 1``、无 ``header_timeout_retries`` 计数；
* F2：后台 ``chat_with_tools`` 与前台流拿到**同一个** ``http2=True`` client；
* F3：``create_database`` 出的 QueuePool 是 SQLAlchemy 默认
  ``pool_size=5 / max_overflow=10 / pool_timeout=30s``（实测 10+8 并发不够用，
  排队上限直接表现为「精确 30.0s」）；本文件从真 engine 读这三个数。
  另一条实测（重要）：Session 的**读事务**才钉住连接 —— ``SELECT`` 之后不
  commit/close 就一直占着；``commit()`` 之后连接已归还，所以后台摘要任务在
  ``await index_text()`` 期间**并没有**实际持连接（本文件用 QueuePool(1)
  实测确认，见 F3 ② 的 docstring）。

未验证层（诚实标注）
-------------------
* 真实上游「120s 无响应头」需要真实 LLM 故障注入，本文件全部用假 transport；
* 真实 MySQL 的 QueuePool 行为（本文件用文件 SQLite + 真实 QueuePool）；
* 真实并发后台任务（本文件单事件循环、单任务）。
"""

import asyncio
import logging
import time

import pytest

pytestmark = pytest.mark.unit

httpx = pytest.importorskip("httpx")

from services import llm_diag  # noqa: E402


# ══════════════════════════════════════════════════════════════════════════
# 假 transport
# ══════════════════════════════════════════════════════════════════════════


class _HangingTransport(httpx.AsyncBaseTransport):
    """``client.send()`` 永不返回：请求已发出、上游不回响应头。"""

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


class _JSONTransport(httpx.AsyncBaseTransport):
    """非流式响应（``chat_with_tools`` 用 ``client.post`` 读整包 JSON）。"""

    def __init__(self, content: str = "bg"):
        self.sends = 0
        self.content = content

    async def handle_async_request(self, request):
        self.sends += 1
        return httpx.Response(
            200,
            request=request,
            json={
                "choices": [{"message": {"content": self.content,
                                         "tool_calls": None}}],
                "usage": {"total_tokens": 5},
            },
        )


class _IdleAfterTokenTransport(httpx.AsyncBaseTransport):
    """先给一个 token，然后永久静默（响应头早到了，流中途半死）。"""

    def __init__(self):
        self.sends = 0

    async def handle_async_request(self, request):
        self.sends += 1

        class _IdleStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
                await asyncio.Event().wait()

            async def aclose(self) -> None:
                return None

        return httpx.Response(200, request=request, stream=_IdleStream())


# ══════════════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _clean_diag():
    llm_diag.reset_for_tests()
    yield
    llm_diag.reset_for_tests()


def _patch_provider(monkeypatch):
    from services import llm_service as mod

    monkeypatch.setattr(
        mod, "_resolve_provider",
        lambda name: ("test-key", "https://llm.invalid/v1"),
    )
    # 隔离 fallback：本组用例只验证主提供商的同一请求内重试。
    monkeypatch.setattr(mod.settings, "FALLBACK_LLM_PROVIDER", "")


def _patch_client_factory(monkeypatch, transports):
    """按顺序给每个新建的 ``httpx.AsyncClient`` 配假 transport。

    返回 ``created``：元素是 ``(client, http2)``，可区分前台/后台两个池。
    """
    from services import llm_service as mod

    real_cls = httpx.AsyncClient
    created = []
    queue = list(transports)

    def _factory(*args, **kwargs):
        transport = queue.pop(0) if queue else transports[-1]
        kwargs["transport"] = transport
        client = real_cls(*args, **kwargs)
        created.append((client, kwargs.get("http2", False)))
        return client

    monkeypatch.setattr(mod.httpx, "AsyncClient", _factory)
    return created


def _new_svc():
    from services import llm_service as mod

    svc = mod.LLMService()
    # 统计写库与缺陷无关：不发后台 task，避免测试依赖 DB fixture。
    svc._spawn_stat = lambda *args, **kwargs: None  # noqa: SLF001 - 测试替身
    return svc


def _settings(monkeypatch, *, idle=30.0, request=10.0, connect=0.2,
              concurrency=0, retry=1):
    from services import llm_service as mod

    monkeypatch.setattr(mod.settings, "LLM_REQUEST_TIMEOUT", request)
    monkeypatch.setattr(mod.settings, "LLM_STREAM_IDLE_TIMEOUT", idle)
    monkeypatch.setattr(mod.settings, "LLM_STREAM_CONNECT_TIMEOUT", connect)
    monkeypatch.setattr(mod.settings, "LLM_MAX_CONCURRENT_REQUESTS", concurrency)
    try:
        # 基线（未修复）没有这个开关：属性不存在时保持默认行为，
        # 让「先红」失败在**行为**上（没有重试），而不是失败在 setattr。
        monkeypatch.setattr(mod.settings, "LLM_STREAM_HEADER_RETRY", retry)
    except (AttributeError, ValueError):
        pass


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
    for client, _http2 in created:
        try:
            if not client.is_closed:
                await client.aclose()
        except Exception:  # noqa: BLE001 - 收尾
            pass


# ══════════════════════════════════════════════════════════════════════════
# F1 ① 首连无响应头 → 换新 client 重试一次 → 成功，rebuilds +1
# ══════════════════════════════════════════════════════════════════════════


def test_header_timeout_retried_once_with_new_client(monkeypatch, caplog):
    from services.llm_service import LLMStreamTimeout

    caplog.set_level(logging.WARNING, logger="services.llm_service")
    _patch_provider(monkeypatch)
    _settings(monkeypatch, idle=30.0, request=10.0, connect=0.2)

    hang = _HangingTransport()
    ok = _SSETransport("retry-ok")
    created = _patch_client_factory(monkeypatch, [hang, ok])

    async def _scenario():
        svc = _new_svc()
        try:
            events = await asyncio.wait_for(_drive(_stream(svc)), timeout=5.0)
            done = [e for e in events if e["type"] == "done"]
            assert done and done[0]["content"] == "retry-ok", (
                "重试必须用新 client 拿到响应头并正常收流"
            )

            # 旧 client 被丢弃一次、新 client 被真的用了
            assert hang.sends == 1, "半死连接只应发一次请求（不重复复用）"
            assert ok.sends == 1, "重试必须真的发出去"
            assert len(created) == 2, "重试必须新建 client，而不是复用旧的"
            assert created[0][0].is_closed is True
            assert created[1][0] is svc._http_client, "新 client 回填为共享句柄"

            # 可观测：只重建一次、只重试一次
            assert svc.client_rebuild_count == 1
            counters = llm_diag.counters()
            assert counters["rebuilds"] == 1
            assert counters["header_timeout_retries"] == 1
            assert counters["upstream_header_timeouts"] == 0
            assert ("LLMStreamTimeout" not in caplog.text)
        finally:
            await _close_all(created)

    asyncio.run(_scenario())
    assert "重试一次" in caplog.text, (
        "重试必须打可检索日志（[LLM] 上游无响应头 ... 重试一次）"
    )


# ══════════════════════════════════════════════════════════════════════════
# F1 ② 重试后仍无响应头 → error_code=llm_upstream_header_timeout
# ══════════════════════════════════════════════════════════════════════════


def test_header_timeout_after_retry_reports_upstream_header_timeout(monkeypatch):
    from services.llm_service import LLMStreamTimeout

    _patch_provider(monkeypatch)
    _settings(monkeypatch, idle=30.0, request=10.0, connect=0.2)

    first = _HangingTransport()
    second = _HangingTransport()
    created = _patch_client_factory(monkeypatch, [first, second])

    async def _scenario():
        svc = _new_svc()
        try:
            with pytest.raises(LLMStreamTimeout) as excinfo:
                await asyncio.wait_for(_drive(_stream(svc)), timeout=5.0)
            assert excinfo.value.error_code == "llm_upstream_header_timeout", (
                "重试后仍无响应头必须升级为可区分的 error_code"
            )
            assert first.sends == 1 and second.sends == 1, "重试只允许一次"
            # 只重建一次：第一次失败丢旧 client；新 client 的连接已随取消终止，
            # 不再记第二次重建（否则「重建次数」会被失败次数污染）。
            assert svc.client_rebuild_count == 1
            counters = llm_diag.counters()
            assert counters["header_timeout_retries"] == 1
            assert counters["upstream_header_timeouts"] == 1
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# F1 ③ 已有 token 后超时 **不重试**（避免重复输出）
# ══════════════════════════════════════════════════════════════════════════


def test_no_retry_after_first_token(monkeypatch):
    from services.llm_service import LLMStreamTimeout

    _patch_provider(monkeypatch)
    # 连接建立预算宽松（5s）、空闲预算紧（0.2s）：证明重试只看 send 阶段。
    _settings(monkeypatch, idle=0.2, request=10.0, connect=5.0)

    idle = _IdleAfterTokenTransport()
    created = _patch_client_factory(monkeypatch, [idle])

    async def _scenario():
        svc = _new_svc()
        try:
            received = []

            async def _collect():
                async for event in _stream(svc):
                    received.append(event)
                return received

            with pytest.raises(LLMStreamTimeout) as excinfo:
                await asyncio.wait_for(_collect(), timeout=5.0)
            assert excinfo.value.error_code == "llm_stream_timeout", (
                "有 token 后的空闲超时保留原语义，不升级为 header_timeout"
            )
            assert idle.sends == 1, "已有 token 后绝不允许重试（会重复输出）"
            assert llm_diag.counters()["header_timeout_retries"] == 0
            assert any(e["type"] == "token" for e in received), "token 已产出"
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# F1 ④ 空闲/整体预算更紧时不重试（不把超时放大成 N 倍）
# ══════════════════════════════════════════════════════════════════════════


def test_no_retry_when_idle_budget_binds(monkeypatch):
    from services.llm_service import LLMStreamTimeout

    _patch_provider(monkeypatch)
    _settings(monkeypatch, idle=0.2, request=10.0, connect=30.0)

    hang = _HangingTransport()
    created = _patch_client_factory(monkeypatch, [hang])

    async def _scenario():
        svc = _new_svc()
        try:
            started = time.monotonic()
            with pytest.raises(LLMStreamTimeout) as excinfo:
                await asyncio.wait_for(_drive(_stream(svc)), timeout=5.0)
            elapsed = time.monotonic() - started
            assert excinfo.value.error_code == "llm_stream_timeout"
            assert hang.sends == 1
            assert elapsed < 2.0, f"只有一次 0.2s 超时，实际 {elapsed:.2f}s"
            assert svc.client_rebuild_count == 1
            assert llm_diag.counters()["header_timeout_retries"] == 0
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# F1 ⑤ 开关关闭 ⇒ 回到「直接失败」（可运维降级）
# ══════════════════════════════════════════════════════════════════════════


def test_header_retry_can_be_disabled(monkeypatch):
    from services.llm_service import LLMStreamTimeout

    _patch_provider(monkeypatch)
    _settings(monkeypatch, idle=30.0, request=10.0, connect=0.2, retry=0)

    hang = _HangingTransport()
    created = _patch_client_factory(monkeypatch, [hang])

    async def _scenario():
        svc = _new_svc()
        try:
            with pytest.raises(LLMStreamTimeout) as excinfo:
                await asyncio.wait_for(_drive(_stream(svc)), timeout=5.0)
            assert excinfo.value.error_code == "llm_stream_timeout"
            assert hang.sends == 1
            assert len(created) == 1
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# F2 ① 后台非流式走独立 http2=False client；前台流走共享 h2 client
# ══════════════════════════════════════════════════════════════════════════


def test_background_uses_separate_http2_false_client(monkeypatch):
    _patch_provider(monkeypatch)
    _settings(monkeypatch, idle=5.0, request=10.0, connect=5.0)

    # 创建顺序 = 调用顺序：后台 non-stream client 先建，前台流 client 后建。
    js = _JSONTransport("bg")
    sse = _SSETransport("fg")
    created = _patch_client_factory(monkeypatch, [js, sse])

    async def _scenario():
        svc = _new_svc()
        try:
            result = await svc.chat_with_tools(
                messages=[{"role": "user", "content": "hi"}],
                provider="deepseek",
                model="deepseek-chat",
                background=True,
            )
            assert result["content"] == "bg"
            assert svc.background_client_create_count == 1
            assert svc._bg_http_client is not None
            bg_client = svc._bg_http_client
            assert bg_client is not svc._http_client

            # 前台流仍然用共享 h2 client（懒创建）
            fg_client = await svc._ensure_http_client()
            assert fg_client is not bg_client

            flags = {id(c): h2 for c, h2 in created}
            assert flags[id(bg_client)] is False, "后台必须是 http2=False"
            assert flags[id(fg_client)] is True, "前台必须保持 http2=True"
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# F2 ② 前台超时丢弃不波及后台 client（反之亦然）
# ══════════════════════════════════════════════════════════════════════════


def test_foreground_discard_does_not_close_background_client(monkeypatch):
    _patch_provider(monkeypatch)
    _settings(monkeypatch, idle=5.0, request=10.0, connect=5.0)

    js = _JSONTransport("bg")
    created = _patch_client_factory(monkeypatch, [js])

    async def _scenario():
        svc = _new_svc()
        try:
            await svc.chat_with_tools(
                messages=[{"role": "user", "content": "hi"}],
                provider="deepseek",
                model="deepseek-chat",
                background=True,
            )
            bg_client = svc._bg_http_client
            fg_client = await svc._ensure_http_client()
            assert bg_client is not fg_client

            dropped = await svc._discard_http_client(
                fg_client, reason="unit-test")
            assert dropped is True
            assert fg_client.is_closed is True
            assert bg_client.is_closed is False, "前台 discard 不能波及后台池"
            assert svc._bg_http_client is bg_client
            assert svc.background_client_rebuild_count == 0
            assert svc.client_rebuild_count == 1
        finally:
            await _close_all(created)

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# F3 ① pool 参数：容量 5→10 / overflow 10→20 / 排队 30s→10s（真 engine 读数）
# ══════════════════════════════════════════════════════════════════════════


def test_create_database_applies_pool_limits():
    """``create_database`` 产出的 QueuePool 必须真的按 F3 参数构造。

    先红（基线）：SQLAlchemy 默认 pool_size=5 / max_overflow=10 /
    pool_timeout=30 —— 实测后台 10 条（记忆/画像/反思/统计）+ 前台 8 条
    并发就够不到 15，于是 ``QueuePool limit of size 5 overflow 10 reached,
    connection timed out, timeout 30.00``，用户看到精确 30.0s 的空等。

    这里**不连库**（``create_engine`` 是惰性的），直接读 pool 的真实属性：
      * 容量 ``size + max_overflow`` 必须装得下实测峰值 18（10 后台 + 8 前台）；
      * 排队上限必须 10s（止血：宁可早失败可重试，也不空等 30s）。
    """
    from models import database as dbmod

    kw = dbmod._pool_kwargs("mysql+pymysql://root:@localhost:3306/FeClaw")
    assert kw == {"pool_size": 10, "max_overflow": 20, "pool_timeout": 10.0}, (
        "F3：容量 5→10 / overflow 10→20 / 排队 30s→10s"
    )
    # SQLite 用 StaticPool / SingletonThreadPool，传这些参数会 TypeError
    assert dbmod._pool_kwargs("sqlite:///:memory:") == {}
    assert dbmod._pool_kwargs("sqlite:///C:/tmp/x.db") == {}

    db = dbmod.create_database("mysql+pymysql://root:@localhost:3306/FeClaw")
    try:
        pool = db.engine.pool
        assert pool.size() == 10, f"pool_size 必须 10，实际 {pool.size()}"
        assert pool._max_overflow == 20, (
            f"max_overflow 必须 20，实际 {pool._max_overflow}"
        )
        assert pool.size() + pool._max_overflow >= 18, (
            "容量必须装得下实测峰值 18（10 后台 + 8 前台）"
        )
        assert pool._timeout == 10.0, (
            f"pool_timeout 必须 10s（不再是 30s），实际 {pool._timeout}"
        )
    finally:
        db.engine.dispose()


# ══════════════════════════════════════════════════════════════════════════
# F3 ② 后台任务不得跨 await 持 Session（真实 QueuePool，pool_size=1）
# ══════════════════════════════════════════════════════════════════════════


def _queuepool_factory(tmp_path, *, pool_timeout: float = 2.0):
    """一个 pool_size=1 的真实 QueuePool（文件 SQLite）：第二条会话必须等第一条。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import QueuePool

    from models.database import Base
    # 确保全部模型注册到 Base（否则 create_all 会因缺表报
    # NoReferencedTableError；与 tests/conftest.py::real_db 同一手法）。
    from models.orm import load_all_models

    load_all_models()

    url = "sqlite:///" + str(tmp_path / "pool.db").replace("\\", "/")
    engine = create_engine(
        url,
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=pool_timeout,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, factory


def test_background_summary_releases_session_before_vector_await(
        monkeypatch, tmp_path):
    """后台摘要任务：写完摘要先关 Session，再做 embedding 向量化。

    **实测说明（先红证据的诚实修正）**：基线用同一个 QueuePool(1) 复现时，
    ``db.commit()`` 已经把连接归还给池，所以 ``await index_text()`` 期间第二个
    DB 使用者并不会被阻塞 —— 这个任务**不是** soak-06 那次池耗尽的现场。
    真正钉住连接的是「SELECT 之后不 commit/close 的读事务」（见
    ``test_queuepool_blocks_when_read_txn_is_held_open`` 的机制证明）。

    本用例因此是**回归守卫**：以后谁把「未提交的写/读事务」或「会话作用域」
    扩到 embedding await 上，这里会立刻红（pool_timeout=2s 内拿不到连接）。
    修复后：dbs 在向量化前已关闭，第二条会话立即拿到连接。
    """
    from models import database as dbmod
    from services.tools.session_tools import SessionToolsMixin

    engine, factory = _queuepool_factory(tmp_path, pool_timeout=2.0)
    monkeypatch.setattr(dbmod, "SessionLocal", factory)

    from models.database import ConversationSession

    seed = factory()
    try:
        seed.add(ConversationSession(
            session_id="sess-1", user_id=1, agent_hash="abcd1234",
            messages="[]",
        ))
        seed.commit()
    finally:
        seed.close()

    probe = {"ok": None, "waited": None, "error": None}
    vectorized = {"called": False, "text": None}

    class _FakeVectorSearch:
        def __init__(self, agent_hash=None):
            self.agent_hash = agent_hash

        async def index_text(self, *, key, text, index, metadata):
            vectorized["called"] = True
            vectorized["text"] = text
            started = time.monotonic()
            second = factory()  # 模拟「同一时刻另一个 DB 使用者」
            try:
                second.execute(__import__("sqlalchemy").text("SELECT 1"))
                probe["ok"] = True
            except Exception as exc:  # noqa: BLE001 - 记录失败原因
                probe["ok"] = False
                probe["error"] = repr(exc)
            finally:
                probe["waited"] = time.monotonic() - started
                second.close()

    import services.vector_search_service as vss
    monkeypatch.setattr(vss, "VectorSearchService", _FakeVectorSearch)

    class _Stub:
        agent_hash = "abcd1234"

        async def _generate_summary_sync(self, messages_json):  # pragma: no cover
            raise AssertionError("应走 run_in_executor 里的同步实现")

    stub = _Stub()
    stub._generate_summary_sync = lambda messages_json: "摘要内容"  # noqa: SLF001

    async def _scenario():
        await SessionToolsMixin._generate_summary_async(stub, "sess-1", "[]")

    try:
        asyncio.run(_scenario())
    finally:
        engine.dispose()

    assert vectorized["called"] is True
    assert vectorized["text"] == "摘要内容"
    assert probe["ok"] is True, (
        f"向量化期间第二条 DB 会话必须能拿到连接，实际等了 "
        f"{probe['waited']}s 后失败：{probe['error']}"
    )
    assert probe["waited"] is not None and probe["waited"] < 1.0, (
        f"修复后第二条会话不应排队（pool_timeout=2s），实际 {probe['waited']:.2f}s"
    )

    check = factory()
    try:
        row = check.query(ConversationSession).filter(
            ConversationSession.session_id == "sess-1").first()
        assert row is not None and row.summary == "摘要内容"
    finally:
        check.close()


# ══════════════════════════════════════════════════════════════════════════
# F3 ③ 机制证明：Session 的「未结束读事务」才钉住连接（生产 30s 卡顿的形态）
# ══════════════════════════════════════════════════════════════════════════


def test_queuepool_blocks_when_read_txn_is_held_open(tmp_path):
    """机制证明（不是修 bug，是钉住判据）：SELECT 不 commit ⇒ 连接被钉住。

    这条解释了为什么 soak-06 会看到「精确 30.0s」：任何在**读事务未结束**时
    跨 await 的代码路径，都会让后来者排队到 ``pool_timeout``。生产上 30s，
    本用例 1s。因此 F3 的池参数（10/20/10）既是容量也是「排队上限」止血。
    """
    import time as _time

    from sqlalchemy import text

    engine, factory = _queuepool_factory(tmp_path, pool_timeout=1.0)
    holder = factory()
    try:
        holder.execute(text("SELECT 1"))  # 读事务打开 ⇒ 连接不归还
        started = _time.monotonic()
        second = factory()
        try:
            with pytest.raises(Exception) as excinfo:
                second.execute(text("SELECT 1"))
            waited = _time.monotonic() - started
            assert waited >= 0.9, (
                f"应当排队到 pool_timeout(1s) 才失败，实际 {waited:.2f}s"
            )
            assert "QueuePool" in type(excinfo.value).__name__ or "Timeout" in (
                type(excinfo.value).__name__), type(excinfo.value).__name__
        finally:
            second.close()
    finally:
        holder.close()
        engine.dispose()


# ══════════════════════════════════════════════════════════════════════════
# F3 ④ 不变式守卫：后台记忆提取在 LLM 调用期间不占 DB 连接
# ══════════════════════════════════════════════════════════════════════════


def test_session_memory_extract_never_holds_db_during_llm(monkeypatch, tmp_path):
    """后台记忆提取调用 LLM 时，另一条 DB 会话必须能立刻拿到连接。

    修复前该路径本身已不持会话（基线已成立），本用例作为**回归守卫**：
    以后谁在 LLM await 里加了 Session，这里会直接红。
    """
    from models import database as dbmod
    from services.session_memory_service import SessionMemoryService

    engine, factory = _queuepool_factory(tmp_path, pool_timeout=2.0)
    monkeypatch.setattr(dbmod, "SessionLocal", factory)

    probe = {"ok": None, "waited": None, "error": None}

    async def _fake_chat_with_tools(**kwargs):
        started = time.monotonic()
        second = factory()
        try:
            second.execute(__import__("sqlalchemy").text("SELECT 1"))
            probe["ok"] = True
        except Exception as exc:  # noqa: BLE001
            probe["ok"] = False
            probe["error"] = repr(exc)
        finally:
            probe["waited"] = time.monotonic() - started
            second.close()
        return {"content": "no-op", "tool_calls": None, "usage": {}}

    import services.llm_service as llm_mod
    monkeypatch.setattr(llm_mod.llm_service, "chat_with_tools", _fake_chat_with_tools)

    svc = SessionMemoryService(agent_hash="abcd1234")
    try:
        asyncio.run(svc.extract([{"role": "user", "content": "hi"}]))
    finally:
        engine.dispose()

    assert probe["ok"] is True, (
        f"记忆提取调 LLM 时第二条 DB 会话必须能拿到连接：{probe['error']}"
    )
    assert probe["waited"] is not None and probe["waited"] < 1.0
