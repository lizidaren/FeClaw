"""
L-2 429 必须带 `Retry-After`（先红）。

真机实测缺陷（notes/refactor/verify/e2e/crash-recheck/REPORT.md）：
注册 / 登录限流确实返回 429，但**没有任何 `Retry-After`** —— 客户端只能盲猜
何时重试，无法做退避；对注册这种「一次性、窗口 60s」的资源控制尤其明显。

本文件锁定：
1. 限流器能给出「窗口还剩多少秒」（memory 后端；Redis 后端同接口）。
2. 统一的 `_enforce_rate_limit`（注册 / 登录 / 改密 / 支付等共用）在 429 上
   带 `Retry-After`，值来自窗口剩余时间而不是硬编码。
3. 真实端点（/api/user/login、/api/user/register）的 429 响应确实带该头。
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from config import settings
from main import app
from services.rate_limiter import RateLimiterGuard, SlidingWindowLimiter
from routers.user import _enforce_rate_limit

pytestmark = pytest.mark.unit


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_limiters():
    """每个用例前清空进程内限流桶（单例，否则用例互相污染）。"""
    from services import rate_limiter as rl

    for limiter in (
        rl.login_limiter, rl.login_ip_limiter, rl.register_limiter,
        rl.password_change_limiter, rl.totp_verify_limiter, rl.share_unlock_limiter,
    ):
        limiter.clear()
    yield


# ────────────────────────────────────────────────────────────────────
# 1. 限流器：窗口剩余时间
# ────────────────────────────────────────────────────────────────────

class TestRetryAfterFromLimiter:
    def test_memory_limiter_exposes_remaining_window(self):
        lim = SlidingWindowLimiter(max_attempts=2, window_seconds=60)
        key = "ip:1.2.3.4"

        assert lim.is_limited(key) is False
        assert lim.is_limited(key) is False
        assert lim.is_limited(key) is True

        remain = lim.retry_after_seconds(key)
        assert isinstance(remain, int)
        assert 1 <= remain <= 60, f"剩余窗口应在 (0, 60]，实际 {remain}"

    def test_guard_exposes_remaining_window(self):
        guard = RateLimiterGuard("l2guard", max_attempts=1, window_seconds=45)
        key = "ip:5.6.7.8"
        assert guard.is_limited(key) is False
        assert guard.is_limited(key) is True

        remain = guard.retry_after_seconds(key)
        assert 1 <= remain <= 45

    def test_unknown_key_falls_back_to_full_window(self):
        lim = SlidingWindowLimiter(max_attempts=1, window_seconds=30)
        # 未被记录过的 key：保守给整个窗口，绝不返回 0/负数
        remain = lim.retry_after_seconds("ip:never-seen")
        assert 1 <= remain <= 30


# ────────────────────────────────────────────────────────────────────
# 2. 统一入口：429 + Retry-After
# ────────────────────────────────────────────────────────────────────

class TestEnforceRateLimitHeader:
    @pytest.mark.asyncio
    async def test_limited_raises_429_with_retry_after_header(self):
        guard = MagicMock()
        guard.ais_limited = AsyncMockLimited()
        guard.retry_after_seconds = MagicMock(return_value=37)

        with pytest.raises(HTTPException) as ei:
            await _enforce_rate_limit(guard, "ip:9.9.9.9", "太频繁")

        exc = ei.value
        assert exc.status_code == 429
        headers = exc.headers or {}
        assert headers.get("Retry-After") == "37", (
            f"429 必须带 Retry-After（窗口剩余秒数），实际 headers={headers}"
        )
        assert exc.detail.get("error_code") == "rate_limited"
        assert exc.detail.get("retry_after") == 37

    @pytest.mark.asyncio
    async def test_not_limited_passes_through(self):
        guard = MagicMock()
        guard.ais_limited = AsyncMockNotLimited()
        await _enforce_rate_limit(guard, "ip:9.9.9.9", "太频繁")  # 不抛

    @pytest.mark.asyncio
    async def test_fail_closed_backend_still_503(self):
        """后端不可用时仍是 503，不能被 Retry-After 改动带偏。"""
        from services.rate_limiter import RateLimitUnavailable

        guard = MagicMock()
        guard.ais_limited = AsyncMockRaises(RateLimitUnavailable("down"))
        with pytest.raises(HTTPException) as ei:
            await _enforce_rate_limit(guard, "ip:9.9.9.9", "太频繁")
        assert ei.value.status_code == 503


class AsyncMockLimited:
    async def __call__(self, key):
        return True


class AsyncMockNotLimited:
    async def __call__(self, key):
        return False


class AsyncMockRaises:
    def __init__(self, exc):
        self.exc = exc

    async def __call__(self, key):
        raise self.exc


# ────────────────────────────────────────────────────────────────────
# 3. 真实端点：login / register 的 429 带头
# ────────────────────────────────────────────────────────────────────

class TestAuthEndpointsRetryAfter:
    def test_login_429_has_retry_after(self, real_db, client, monkeypatch):
        monkeypatch.setattr(settings, "RATE_LIMIT_LOGIN_ATTEMPTS", 3)
        monkeypatch.setattr(settings, "RATE_LIMIT_LOGIN_WINDOW", 60)

        from services.rate_limiter import login_limiter

        key = "testclient:l2user"
        for _ in range(3):
            assert login_limiter.is_limited(key) is False

        resp = client.post(
            "/api/user/login",
            json={"username": "l2user", "password": "pw123456"},
        )
        assert resp.status_code == 429, resp.text[:300]
        retry_after = resp.headers.get("Retry-After")
        assert retry_after, f"登录 429 缺 Retry-After: {dict(resp.headers)}"
        assert 1 <= int(retry_after) <= 60

    def test_register_429_has_retry_after(self, real_db, client, monkeypatch):
        monkeypatch.setattr(settings, "RATE_LIMIT_REGISTER_ATTEMPTS", 2)
        monkeypatch.setattr(settings, "RATE_LIMIT_REGISTER_WINDOW", 60)
        monkeypatch.setattr(settings, "REGISTRATION_MODE", "open")
        monkeypatch.setattr(settings, "OAUTH_ENABLED", False)

        from services.rate_limiter import register_limiter

        key = "ip:testclient"
        for _ in range(2):
            assert register_limiter.is_limited(key) is False

        resp = client.post(
            "/api/user/register",
            json={"username": "l2newbie", "password": "pw123456"},
        )
        assert resp.status_code == 429, resp.text[:300]
        retry_after = resp.headers.get("Retry-After")
        assert retry_after, f"注册 429 缺 Retry-After: {dict(resp.headers)}"
        assert 1 <= int(retry_after) <= 60
