"""
L-3 bcrypt 同步阻塞事件循环（先红）。

真机实测（notes/refactor/verify/e2e/crash-recheck/REPORT.md，U-4 实测 A）：
620 个**合法**注册耗时 126.5s（≈4.9 次/秒，每条 ≈204ms），注册被完全串行化 ——
因为 `bcrypt.hashpw/checkpw`（cost=12，~200ms）直接在事件循环线程里跑。
后果：任何 60s 滑窗内最多约 300 次注册，配置的
`RATE_LIMIT_REGISTER_ATTEMPTS=500` **永远打不到**，限流阈值形同虚设。

本文件锁定：
1. `utils.auth` 提供 async 版哈希/校验入口，且**真的**在线程池里跑（不在循环线程）。
2. 并发注册的哈希**可以重叠**（max in-flight >= 2），即不再被串行化。
3. 哈希期间事件循环仍可调度其它协程（不是把阻塞搬到别处）。
4. 真实 `register_user` 端点：两个并发注册的 bcrypt 窗口重叠、都成功建号。

注意：这里用可注入的假 hashpw（sleep 造窗口），不依赖机器核数/CPU 频率；
真实 bcrypt cost 与真实吞吐留给报告里的实测数据，不在单测里跑 620 次。
"""

import asyncio
import json
import threading
import time
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

import utils.auth as auth_utils
import routers.user as user_router

pytestmark = pytest.mark.unit


FAKE_HASH = "$2b$12$" + "x" * 53


@pytest.fixture(autouse=True)
def _restore_bcrypt():
    """兜底：任何用例结束后都把 `utils.auth._bcrypt` 还原成真实模块。

    假 bcrypt 一旦泄漏，后续用例的密码校验会「永远通过」（checkpw 恒真），
    症状是别的测试莫名 200 —— 这里显式保证进程状态干净。
    """
    original = auth_utils._bcrypt
    yield
    if auth_utils._bcrypt is not original:
        auth_utils._bcrypt = original


class _HashWindow:
    """可观测的假 bcrypt：记录并发窗口与执行线程。"""

    def __init__(self, delay: float = 0.15):
        self.delay = delay
        self.inflight = 0
        self.max_inflight = 0
        self.thread_names = []
        self._lock = threading.Lock()

    def gensalt(self, rounds=12):
        return b"$2b$12$fake-salt"

    def hashpw(self, password, salt):
        with self._lock:
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
            self.thread_names.append(threading.current_thread().name)
        try:
            time.sleep(self.delay)
            return FAKE_HASH.encode()
        finally:
            with self._lock:
                self.inflight -= 1

    def checkpw(self, password, hashed):
        return self.hashpw(password, b"salt") is not None


# ────────────────────────────────────────────────────────────────────
# 1. async 入口存在，且真的在循环外的线程里执行
# ────────────────────────────────────────────────────────────────────

class TestAsyncPasswordPrimitives:
    @pytest.mark.asyncio
    async def test_async_entrypoints_exist(self):
        assert hasattr(auth_utils, "hash_password_async"), (
            "缺少 hash_password_async：bcrypt 仍会在事件循环线程里同步跑"
        )
        assert hasattr(auth_utils, "verify_password_async")

    @pytest.mark.asyncio
    async def test_hash_runs_off_the_event_loop_thread(self):
        window = _HashWindow(delay=0.01)
        loop_thread = threading.current_thread().name

        with patch.object(auth_utils, "_bcrypt", window):
            hashed = await auth_utils.hash_password_async("pw123456")

        assert hashed == FAKE_HASH
        assert window.thread_names, "假 hashpw 没有被调用"
        assert all(name != loop_thread for name in window.thread_names), (
            "bcrypt 必须在线程池里执行；在当前事件循环线程里跑就会阻塞所有请求"
        )

    @pytest.mark.asyncio
    async def test_verify_runs_off_the_event_loop_thread(self):
        window = _HashWindow(delay=0.01)
        loop_thread = threading.current_thread().name
        with patch.object(auth_utils, "_bcrypt", window):
            ok = await auth_utils.verify_password_async("pw123456", FAKE_HASH)
        assert ok is True
        assert all(name != loop_thread for name in window.thread_names)


# ────────────────────────────────────────────────────────────────────
# 2. 并发哈希不再串行
# ────────────────────────────────────────────────────────────────────

class TestHashConcurrency:
    @pytest.mark.asyncio
    async def test_concurrent_hashes_overlap(self):
        window = _HashWindow(delay=0.15)
        with patch.object(auth_utils, "_bcrypt", window):
            await asyncio.gather(*[
                auth_utils.hash_password_async(f"pw{i}") for i in range(4)
            ])

        assert window.max_inflight >= 2, (
            f"4 个并发哈希的 max in-flight={window.max_inflight}：仍被串行化"
            "（真机 620 注册 126.5s 的同一个病根）"
        )

    @pytest.mark.asyncio
    async def test_event_loop_stays_responsive_during_hash(self):
        """哈希进行中，循环必须还能调度别的协程（否则「搬进线程池」只是换个卡法）。"""
        window = _HashWindow(delay=0.30)
        tick_latency = {}

        async def ticker():
            t0 = time.perf_counter()
            await asyncio.sleep(0.05)
            tick_latency["value"] = time.perf_counter() - t0

        with patch.object(auth_utils, "_bcrypt", window):
            hash_task = asyncio.create_task(auth_utils.hash_password_async("pw"))
            await asyncio.sleep(0)  # 让 hash 任务先跑起来
            t0 = time.perf_counter()
            await asyncio.gather(hash_task, asyncio.create_task(ticker()))
            total = time.perf_counter() - t0

        assert tick_latency["value"] < 0.20, (
            f"0.05s 的协程被拖到 {tick_latency['value']:.3f}s —— 事件循环被 bcrypt 阻塞"
        )
        assert total >= 0.29, "哈希本身应真的耗时 0.30s（用例自检）"


# ────────────────────────────────────────────────────────────────────
# 3. 真实 register_user：两个并发注册的哈希窗口重叠
# ────────────────────────────────────────────────────────────────────

@pytest.fixture
def file_db(tmp_path):
    """独立文件 SQLite（不是 StaticPool）：并发请求各用各的连接。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from models.database import Base

    # 触发全部 model 注册（与 conftest.real_db 同一套 import）
    import models.database  # noqa: F401
    import models.agent_profile  # noqa: F401
    import models.agent_buffer  # noqa: F401
    import models.group  # noqa: F401
    import models.fehub  # noqa: F401
    import models.organization  # noqa: F401
    import models.zentrim  # noqa: F401
    import models.kaoxiang_models  # noqa: F401

    engine = create_engine(
        f"sqlite:///{(tmp_path / 'l3.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    yield sessionmaker(bind=engine, autoflush=False, autocommit=False)
    engine.dispose()


def _make_request(body: dict):
    """真实 Starlette Request（`await request.json()` / cookies / url 都可用）。"""
    from starlette.requests import Request

    payload = json.dumps(body).encode()
    state = {"sent": False}

    async def receive():
        if state["sent"]:
            return {"type": "http.disconnect"}
        state["sent"] = True
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/user/register",
        "raw_path": b"/api/user/register",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 45678),
        "server": ("testserver", 80),
    }
    return Request(scope, receive)


class TestRegisterEndpointConcurrency:
    @pytest.mark.asyncio
    async def test_two_concurrent_registers_do_not_serialize_bcrypt(
            self, file_db, monkeypatch):
        from config import settings

        monkeypatch.setattr(settings, "REGISTRATION_MODE", "open")
        monkeypatch.setattr(settings, "OAUTH_ENABLED", False)
        monkeypatch.setattr(settings, "REGISTRATION_DEFAULT_TIER", "free")
        monkeypatch.setattr(settings, "JWT_SECRET", "ci-only-test-secret")

        from services.rate_limiter import register_limiter
        register_limiter.clear()

        window = _HashWindow(delay=0.15)

        async def _register(username: str):
            db = file_db()
            try:
                return await user_router.register_user(
                    request=_make_request(
                        {"username": username, "password": "pw123456"}),
                    _csrf=None,
                    db=db,
                )
            finally:
                db.close()

        with ExitStack() as stack:
            # 注意：patch 必须在 gather 外层。放在两个并发协程里会互相嵌套
            # （A 进入→B 进入→A 退出把真实 bcrypt 写回→B 退出又把假的写回），
            # 结果假 bcrypt 泄漏到后续用例（曾把 test_auth_registration 判红）。
            stack.enter_context(patch.object(auth_utils, "_bcrypt", window))
            stack.enter_context(patch.object(
                user_router, "create_jwt_token", return_value="tok"))
            stack.enter_context(patch.object(
                user_router, "generate_csrf_token", return_value="csrf"))

            t0 = time.perf_counter()
            r1, r2 = await asyncio.gather(
                _register("l3alice"), _register("l3bob"))
            elapsed = time.perf_counter() - t0

        assert r1.status_code == 200, f"注册 A 失败: {r1.status_code}"
        assert r2.status_code == 200, f"注册 B 失败: {r2.status_code}"
        assert window.max_inflight >= 2, (
            f"两个并发注册的 max in-flight={window.max_inflight}：bcrypt 仍被串行化"
        )
        assert elapsed < 0.28, (
            f"两个 0.15s 哈希串行化了（elapsed={elapsed:.3f}s）："
            "事件循环被 bcrypt 阻塞"
        )
