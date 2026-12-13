r"""L-1 / L-2 回归：``DistributedFileLock`` 线程·fd 泄漏 + 事件循环上的同步 DB 写。

先红证据（修复前实测，2026-12-07，Windows / CPython 3.9.5）
-----------------------------------------------------------
1. **L-1**：``services/file_locker.py`` 每次 ``DistributedFileLock()`` 都
   ``sqlite3.connect`` 一次并 ``start()`` 一条 ``while True: sleep(10); DELETE;
   COMMIT`` 的 cleaner 守护线程（cleaner 自己又 ``_get_conn()`` 一次），实例既无
   ``close()`` 也无 ``__del__``；而全部 8 个调用点都是「每操作 new 一个局部变量」
   ⇒ **每个 VFS 操作 +1 线程 / +2 fd**。本文件 300 次操作：
   ``cleaner 线程 +300``、``fd +600``（线性增长）⇒ ①② 红。
   现场侧证据：``notes/refactor/verify/deadlock/REPORT.md`` §1.1（144→308 线程、
   99→444 fd，388 个是 ``feclaw_file_locks.db``；fd 软限 1024）。
2. **L-2**：``RunSupervisor._heartbeat_loop`` 在事件循环线程上同步调
   ``renew_lease``（同步 SQLAlchemy UPDATE）。假 DB 慢查询 0.3s 时事件循环心跳
   被阻塞 0.3s ⇒ ③ 红。

修复后：300 次操作线程/fd 零增长（每个 db_path 只有 1 条共享连接 + 1 条可停的
cleaner）；慢 ``renew_lease`` 在线程池里跑，loop 心跳最大间隔 ≈10ms。

**未验证**：真实长时间运行（>30 分钟）与真实 MySQL 锁；本文件只给 SQLite +
单进程 asyncio 证据。
"""

import asyncio
import os
import sys
import threading
import time

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:  # pragma: no cover - 测试收集期补路径
    sys.path.insert(0, _PROJECT_ROOT)

pytestmark = pytest.mark.unit

_CLEANER_TARGET = "_cleanup_loop"


# ══════════════════════════════════════════════════════════════════════════
# 观测工具（跨平台：Linux 用 /proc/self/fd，Windows 用 psutil 句柄数）
# ══════════════════════════════════════════════════════════════════════════


def _alive_cleaner_threads():
    """当前进程里还活着的 cleaner 线程（修复前/后同名 ``_cleanup_loop``）。"""
    out = []
    for thread in threading.enumerate():
        target = getattr(thread, "_target", None)
        if getattr(target, "__name__", "") == _CLEANER_TARGET:
            out.append(thread)
    return out


def _open_fd_count():
    """打开的文件描述符/句柄数；无法测量时返回 ``None``（跳过断言）。"""
    fd_dir = "/proc/self/fd"
    if os.path.isdir(fd_dir):
        return len(os.listdir(fd_dir))
    try:
        import psutil

        return psutil.Process().num_handles()
    except Exception:  # pragma: no cover - 无 psutil 的极简环境
        return None


# ══════════════════════════════════════════════════════════════════════════
# L-1 ① 锁层：300 次 acquire/release（与 8 个调用点同款「每操作 new 一个」）
# ══════════════════════════════════════════════════════════════════════════


def test_300_lock_cycles_do_not_leak_threads_or_fds(tmp_path):
    from services import file_locker

    db_path = os.fspath(tmp_path / "file_locks_leak.db")

    # 预热：该 db_path 的「常驻成本」（1 条共享连接 + 1 条 cleaner）不计入增长。
    warm = file_locker.DistributedFileLock(db_path=db_path)
    assert warm.acquire_write("u1", "/workspace/warm.txt", "sandbox-1", timeout=3.0)
    warm.release("u1", "/workspace/warm.txt", "sandbox-1")

    base_threads = threading.active_count()
    base_cleaners = len(_alive_cleaner_threads())
    base_fds = _open_fd_count()

    try:
        for i in range(300):
            locker = file_locker.DistributedFileLock(db_path=db_path)  # 调用点同款
            vpath = "/workspace/f{}.txt".format(i)
            assert locker.acquire_write("u1", vpath, "sandbox-1", timeout=3.0)
            locker.release("u1", vpath, "sandbox-1")
        delta_threads = threading.active_count() - base_threads
        delta_cleaners = len(_alive_cleaner_threads()) - base_cleaners
        delta_fds = None if base_fds is None else _open_fd_count() - base_fds
        # 共享内核：同一 db_path 只有 1 条连接 + 1 条 cleaner。
        stats = file_locker.core_stats()
        mine = [s for s in stats.values()
                if os.path.normcase(os.path.abspath(s["db_path"]))
                == os.path.normcase(os.path.abspath(db_path))]
    finally:
        file_locker.shutdown_all()

    assert delta_cleaners == 0, (
        "300 次操作后 cleaner 线程增长 {} 条（修复前线性 +300）".format(delta_cleaners)
    )
    assert delta_threads <= 2, (
        "300 次操作后线程增长 {} 条（修复前 +300）".format(delta_threads)
    )
    if delta_fds is not None:
        assert delta_fds <= 16, (
            "300 次操作后 fd/句柄增长 {}（修复前约 +600）".format(delta_fds)
        )
    assert len(mine) == 1, stats
    assert mine[0]["connections"] == 1, stats
    assert mine[0]["cleaner_alive"] is True, stats


# ══════════════════════════════════════════════════════════════════════════
# L-1 ① VFS 层：300 次真实 ``read_file``（7 个调用点里的第一处）
# ══════════════════════════════════════════════════════════════════════════


def test_300_vfs_reads_do_not_leak_threads_or_fds(tmp_path):
    from unittest.mock import MagicMock

    import app_runtime
    from services import file_locker
    from services.virtual_filesystem import VirtualFileSystem

    runtime = app_runtime.create_test_runtime(tmp_path / "rt")
    storage = MagicMock()
    storage.get_file_content.return_value = b"hello"
    vfs = VirtualFileSystem(user_id="u1", storage=storage)

    token = app_runtime.set_runtime(runtime)
    try:
        assert vfs.read_file("/Workspace/warm.txt") == "hello"      # 预热
        base_threads = threading.active_count()
        base_fds = _open_fd_count()
        for i in range(300):
            assert vfs.read_file("/Workspace/f{}.txt".format(i)) == "hello"
        delta_threads = threading.active_count() - base_threads
        delta_fds = None if base_fds is None else _open_fd_count() - base_fds
    finally:
        app_runtime.reset_runtime(token)
        file_locker.shutdown_all()

    assert delta_threads <= 2, (
        "300 次 VFS 读后线程增长 {} 条（修复前 +300）".format(delta_threads)
    )
    if delta_fds is not None:
        assert delta_fds <= 16, (
            "300 次 VFS 读后 fd/句柄增长 {}（修复前约 +600）".format(delta_fds)
        )


# ══════════════════════════════════════════════════════════════════════════
# L-1 ③ cleaner 线程必须可停（stop()/close() + Event，不是 while True 永远跑）
# ══════════════════════════════════════════════════════════════════════════


def test_cleaner_thread_is_stoppable_and_close_releases_it(tmp_path):
    from services import file_locker

    db_path = os.fspath(tmp_path / "stoppable.db")
    before = len(_alive_cleaner_threads())

    lock = file_locker.DistributedFileLock(db_path=db_path)
    assert lock.acquire_read("u1", "/workspace/a.txt", "sandbox-1", timeout=3.0)
    assert len(_alive_cleaner_threads()) == before + 1, "构造即应起 1 条 cleaner"

    lock.close()

    deadline = time.time() + 2.0
    while time.time() < deadline and len(_alive_cleaner_threads()) != before:
        time.sleep(0.02)
    assert len(_alive_cleaner_threads()) == before, "close() 后 cleaner 线程必须退出"


# ══════════════════════════════════════════════════════════════════════════
# L-1 语义不变：共享连接不得改变「读共享 / 写排他」的判定
# ══════════════════════════════════════════════════════════════════════════


def test_lock_semantics_unchanged_after_sharing_connection(tmp_path):
    from services.file_locker import DistributedFileLock

    db_path = os.fspath(tmp_path / "semantics.db")
    path = "/workspace/shared.txt"

    a = DistributedFileLock(db_path=db_path)
    b = DistributedFileLock(db_path=db_path)

    # 读锁共享
    assert a.acquire_read("u1", path, "owner-a", timeout=3.0)
    assert b.acquire_read("u1", path, "owner-b", timeout=3.0)
    # 有读锁时不能写
    assert b.acquire_write("u1", path, "owner-b", timeout=3.0) is False
    a.release("u1", path, "owner-a")
    b.release("u1", path, "owner-b")

    # 写锁排他
    assert a.acquire_write("u1", path, "owner-a", timeout=3.0)
    assert b.acquire_read("u1", path, "owner-b", timeout=3.0) is False
    assert b.acquire_write("u1", path, "owner-b", timeout=3.0) is False
    a.release("u1", path, "owner-a")
    assert b.acquire_write("u1", path, "owner-b", timeout=3.0)


# ══════════════════════════════════════════════════════════════════════════
# L-2 ② renew_lease 不得阻塞事件循环（假 DB 慢查询 0.3s）
# ══════════════════════════════════════════════════════════════════════════


def test_heartbeat_renew_lease_does_not_block_event_loop():
    from services.run_supervisor import RunSupervisor, _RunSession

    class _SlowStore:
        """最坏情况：同步 SQL 慢查询 0.3s（busy timeout / 锁等待的下限近似）。"""

        def __init__(self):
            self.calls = 0

        def renew_lease(self, **kwargs):
            self.calls += 1
            time.sleep(0.3)
            return True

    store = _SlowStore()
    supervisor = RunSupervisor(
        store=store,
        session_factory=lambda: None,
        owner="runner:pytest:1:t",
        lease_seconds=0.6,
        heartbeat_interval=0.02,
    )
    session = _RunSession(
        run_id="run-hb-1", owner="runner:pytest:1:t", claim=None, bus=None,
    )

    async def _scenario():
        max_gap = [0.0]
        stop = asyncio.Event()

        async def _ticker():
            last = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                max_gap[0] = max(max_gap[0], now - last)
                last = now

        ticker = asyncio.create_task(_ticker())
        heartbeat = asyncio.create_task(supervisor._heartbeat_loop(session))
        try:
            await asyncio.sleep(0.9)          # 覆盖 ≥3 次慢续租
            assert store.calls >= 2, "心跳应至少续租两次"
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            stop.set()
            await ticker
        return max_gap[0]

    max_gap = asyncio.run(_scenario())
    assert max_gap < 0.15, (
        "事件循环被同步 renew_lease 阻塞了 {:.3f}s（修复前 ≈0.300s）".format(max_gap)
    )


# ══════════════════════════════════════════════════════════════════════════
# L-2 ③ agent_cleanup：不再在 loop 上自建第二条连接做强写；异步入口下线程
# ══════════════════════════════════════════════════════════════════════════


class _FakeQuery:
    def __init__(self, deleted):
        self._deleted = deleted

    def filter(self, *args, **kwargs):
        return self

    def delete(self, *args, **kwargs):
        return self._deleted


class _FakeSavepoint:
    """``Session.begin_nested()`` 的替身：记录 commit/rollback。"""

    def __init__(self):
        self.committed = 0
        self.rolled_back = 0

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1


class _FakeSession:
    def __init__(self, deleted=3):
        self._deleted = deleted
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.savepoints = []

    def query(self, model):
        return _FakeQuery(self._deleted)

    def begin_nested(self):
        savepoint = _FakeSavepoint()
        self.savepoints.append(savepoint)
        return savepoint

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def test_cleanup_local_files_reuses_caller_session(monkeypatch):
    """给了 db 就不许再自建 SessionLocal（旧实现每次 DELETE 多开一条连接 ⇒
    与调用方事务互锁、在 loop 上 await busy timeout 5s）。"""
    import services.agent_cleanup_service as acs

    def _explode():  # 自建连接一律炸掉
        raise AssertionError("_cleanup_local_files 不得在已有 db 时新建 SessionLocal()")

    monkeypatch.setattr(acs, "SessionLocal", _explode)

    db = _FakeSession(deleted=3)
    svc = acs.AgentCleanupService()
    result = svc._cleanup_local_files("agent-hash-1", db=db)

    assert result["errors"] == []
    assert db.commits == 0, "不得替调用方提交事务（提交权在路由边界）"
    assert len(db.savepoints) == 1 and db.savepoints[0].committed == 1
    assert db.closed is False, "不得关闭调用方的会话"
    assert result["deleted_files"] == ["agent_config:agent-hash-1"]


def test_cleanup_local_files_standalone_path_still_works(monkeypatch):
    """无调用方会话时仍能独立工作（后台/脚本调用），且自己负责 close。"""
    import services.agent_cleanup_service as acs

    sessions = []

    def _factory():
        session = _FakeSession(deleted=1)
        sessions.append(session)
        return session

    monkeypatch.setattr(acs, "SessionLocal", _factory)
    result = acs.AgentCleanupService()._cleanup_local_files("agent-hash-2")
    assert result["errors"] == []
    assert len(sessions) == 1 and sessions[0].closed is True


def test_cleanup_agent_async_runs_the_blocking_work_in_a_worker_thread(monkeypatch):
    """``cleanup_agent_async`` 把整段同步清理放进线程池 ⇒ 不占事件循环线程。"""
    import services.agent_cleanup_service as acs

    seen = {}
    svc = acs.AgentCleanupService()

    def _fake_cleanup(db, agent, delete_chat=False):
        seen["thread"] = threading.current_thread()
        return {"database_records": {}}

    monkeypatch.setattr(svc, "cleanup_agent", _fake_cleanup)

    loop_thread = threading.current_thread()
    result = asyncio.run(svc.cleanup_agent_async(db=None, agent=object()))
    assert result == {"database_records": {}}
    assert seen["thread"] is not loop_thread, "同步清理仍在事件循环线程上执行"
