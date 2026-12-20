"""DashScope 欠费全局短路（60s）单元测试。"""

import asyncio
import types

import httpx
import pytest

from services import arrears_guard
from services.arrears_guard import (
    ARREARS_TTL_SECONDS,
    DashScopeArrearsError,
    is_arrears_active,
    is_arrears_response,
    mark_arrears,
    mark_from_http_error,
    remaining_seconds,
    reset_arrears_guard,
)

ARREARS_BODY = (
    '{"error":{"message":"Access denied, please make sure your account '
    'is in good standing...","type":"Arrearage","code":"Arrearage"}}'
)


@pytest.fixture(autouse=True)
def _reset_guard(monkeypatch):
    # 默认禁用 Redis，避免本机 .env 里的真实 Redis 干扰进程内状态测试
    monkeypatch.setattr(arrears_guard.settings, "REDIS_ENABLED", False)
    arrears_guard._set_redis_for_tests(None)
    reset_arrears_guard()
    yield
    reset_arrears_guard()
    arrears_guard._set_redis_for_tests(None)


class _FakeRedis:
    """记录调用的假 Redis 客户端。"""

    def __init__(self, *, value=None, ttl_value=42, fail_on=None):
        self.value = value
        self.ttl_value = ttl_value
        self.fail_on = set(fail_on or ())
        self.setex_calls = []
        self.delete_calls = []

    def _maybe_fail(self, op):
        if op in self.fail_on:
            raise ConnectionError(f"redis {op} failed")

    def setex(self, key, ttl, value):
        self._maybe_fail("setex")
        self.setex_calls.append((key, ttl, value))
        self.value = value
        return True

    def get(self, key):
        self._maybe_fail("get")
        return self.value

    def ttl(self, key):
        self._maybe_fail("ttl")
        return self.ttl_value

    def delete(self, key):
        self._maybe_fail("delete")
        self.delete_calls.append(key)
        self.value = None
        return 1


def _make_http_error(status_code: int, body: str) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://dashscope.aliyuncs.com/x")
    resp = httpx.Response(status_code, text=body, request=req)
    return httpx.HTTPStatusError("boom", request=req, response=resp)


class _FakeAsyncClient:
    """记录调用次数的假 httpx.AsyncClient。"""

    calls = 0
    response_factory = staticmethod(lambda: None)

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, *args, **kwargs):
        type(self).calls += 1
        return type(self).response_factory()


# ── 1. 全局状态 TTL ──────────────────────────────────────────────


def test_mark_and_expire_after_ttl(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        arrears_guard, "time", types.SimpleNamespace(monotonic=lambda: clock["now"])
    )

    assert is_arrears_active() is False
    mark_arrears("test")
    assert is_arrears_active() is True
    assert 0 < remaining_seconds() <= ARREARS_TTL_SECONDS

    clock["now"] += ARREARS_TTL_SECONDS + 1
    assert is_arrears_active() is False
    assert remaining_seconds() == 0.0


# ── 2. 欠费响应识别 ──────────────────────────────────────────────


def test_is_arrears_response():
    assert is_arrears_response(400, ARREARS_BODY) is True
    assert is_arrears_response(400, '{"error":"invalid param"}') is False
    assert is_arrears_response(400, 'message: overdue-payment') is True
    assert is_arrears_response(402, "anything") is True
    assert is_arrears_response(400, None) is False


def test_mark_from_http_error_ignores_other_exceptions():
    assert mark_from_http_error(ValueError("nope")) is False
    assert is_arrears_active() is False

    assert mark_from_http_error(_make_http_error(400, ARREARS_BODY)) is True
    assert is_arrears_active() is True


# ── 3/4. Embedding API 不重试 + 短路 ─────────────────────────────


def _make_vector_service():
    from services.vector_search_service import VectorSearchService

    svc = object.__new__(VectorSearchService)
    svc.agent_hash = None
    svc.storage = None
    svc.last_embed_error = None
    svc.last_search_error = None
    return svc


def _patch_embedding_env(monkeypatch, vs):
    monkeypatch.setattr(
        vs, "_reg_resolve",
        lambda model: {"provider": "qwen", "api_key_attr": "QWEN_API_KEY"},
    )
    monkeypatch.setattr(vs.settings, "MAIN_EMBEDDING_MODEL", "text-embedding-v4", raising=False)
    monkeypatch.setattr(vs.settings, "QWEN_API_KEY", "sk-test-not-real", raising=False)


def test_embedding_arrears_no_retry(monkeypatch):
    from services import vector_search_service as vs

    _patch_embedding_env(monkeypatch, vs)
    resp = httpx.Response(
        400, text=ARREARS_BODY,
        request=httpx.Request("POST", vs.EMBEDDING_API_URL_QWEN),
    )
    _FakeAsyncClient.calls = 0
    _FakeAsyncClient.response_factory = staticmethod(lambda: resp)
    monkeypatch.setattr(vs.httpx, "AsyncClient", _FakeAsyncClient)

    async def _no_sleep(_delay):
        raise AssertionError("arrears 分支不应 sleep/重试")

    monkeypatch.setattr(vs.asyncio, "sleep", _no_sleep)

    svc = _make_vector_service()
    result = asyncio.run(svc._call_embedding_api(["hello"]))

    assert result is None
    assert _FakeAsyncClient.calls == 1
    assert is_arrears_active() is True
    assert svc.last_embed_error and "欠费" in svc.last_embed_error


def test_embedding_skips_http_when_guard_active(monkeypatch):
    from services import vector_search_service as vs

    _patch_embedding_env(monkeypatch, vs)
    _FakeAsyncClient.calls = 0
    _FakeAsyncClient.response_factory = staticmethod(
        lambda: (_ for _ in ()).throw(AssertionError("guard 激活时不应发 HTTP"))
    )
    monkeypatch.setattr(vs.httpx, "AsyncClient", _FakeAsyncClient)
    mark_arrears("test")

    svc = _make_vector_service()
    result = asyncio.run(svc._call_embedding_api(["hello"]))

    assert result is None
    assert _FakeAsyncClient.calls == 0
    assert "欠费" in svc.last_embed_error


# ── 5. Rerank guard 激活直接 fallback ────────────────────────────


def test_rerank_falls_back_when_guard_active(monkeypatch):
    from services.rerank_service import RerankService

    monkeypatch.setattr(
        "services.rerank_service.settings.QWEN_API_KEY", "sk-test-not-real",
        raising=False,
    )
    mark_arrears("test")

    class _Client:
        async def post(self, *a, **kw):
            raise AssertionError("guard 激活时不应调用 _client.post")

    svc = object.__new__(RerankService)
    svc._client = _Client()

    docs = [
        {"text": "low", "score": 0.2},
        {"text": "high", "score": 0.9},
    ]
    result = asyncio.run(svc.rerank("q", docs, top_n=2))
    assert [d["text"] for d in result] == ["high", "low"]
    assert result[0]["rerank_score"] == 0.9


# ── 额外：QwenProvider 开头短路 ──────────────────────────────────


def test_qwen_provider_raises_when_guard_active():
    from services.llm_service import QwenProvider

    mark_arrears("test")
    provider = QwenProvider("sk-test-not-real")

    async def _consume():
        async for _ in provider.chat(messages=[{"role": "user", "content": "hi"}]):
            pass

    with pytest.raises(DashScopeArrearsError):
        asyncio.run(_consume())


# ── 6. Redis 存储 + 进程内兜底 ────────────────────────────────────


def _enable_redis(monkeypatch, fake):
    monkeypatch.setattr(arrears_guard.settings, "REDIS_ENABLED", True)
    arrears_guard._set_redis_for_tests(fake)


def test_mark_arrears_writes_redis_setex(monkeypatch):
    fake = _FakeRedis()
    _enable_redis(monkeypatch, fake)

    mark_arrears("account Arrearage boom")

    assert fake.setex_calls == [
        ("feclaw:arrears:dashscope", 60, "account Arrearage boom")
    ]


def test_mark_arrears_truncates_reason_to_200(monkeypatch):
    fake = _FakeRedis()
    _enable_redis(monkeypatch, fake)

    mark_arrears("x" * 500)

    assert len(fake.setex_calls[0][2]) == 200


def test_is_arrears_active_reads_redis_and_syncs_local_deadline(monkeypatch):
    fake = _FakeRedis(value="Arrearage", ttl_value=42)
    _enable_redis(monkeypatch, fake)
    assert remaining_seconds() == 0.0

    assert is_arrears_active() is True
    assert 0 < remaining_seconds() <= 42


def test_is_arrears_active_redis_ttl_fallback_when_non_positive(monkeypatch):
    fake = _FakeRedis(value="Arrearage", ttl_value=-1)
    _enable_redis(monkeypatch, fake)

    assert is_arrears_active() is True
    assert 0 < remaining_seconds() <= ARREARS_TTL_SECONDS


def test_is_arrears_active_fail_open_on_redis_error(monkeypatch):
    fake = _FakeRedis(fail_on={"get"})
    _enable_redis(monkeypatch, fake)

    assert is_arrears_active() is False  # 不崩，fail-open


def test_mark_arrears_does_not_raise_on_redis_error(monkeypatch):
    fake = _FakeRedis(fail_on={"setex"})
    _enable_redis(monkeypatch, fake)

    mark_arrears("boom")  # 不抛异常

    assert is_arrears_active() is True  # 进程内兜底仍生效


def test_reset_clears_redis_key(monkeypatch):
    fake = _FakeRedis(value="Arrearage")
    _enable_redis(monkeypatch, fake)

    reset_arrears_guard()

    assert fake.delete_calls == ["feclaw:arrears:dashscope"]
    assert is_arrears_active() is False
