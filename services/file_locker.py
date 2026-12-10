"""
基于 SQLite 的分布式文件读写锁
- 读锁共享，写锁排他
- 跨进程/跨渠道生效
- 30 秒自动过期，每 10 秒清理

L-1（P0 线程/fd 泄漏）修复：按 ``db_path`` 的进程级共享内核
============================================================
旧实现每次 ``DistributedFileLock()`` 都 ``sqlite3.connect`` 一次、并 ``start()``
一条 ``while True: time.sleep(10); DELETE; COMMIT`` 的 cleaner 守护线程；实例既
没有 ``close()`` 也没有 ``__del__``，而全部 8 个调用点（VFS 的读/写/touch/mkdir/
rm/mv/cp + sandbox_manager 的类级单例）都是「每操作 new 一个局部变量」：
cleaner 线程自己又 ``_get_conn()`` 一次 ⇒ **每个实例 1 线程 + 2 fd，永不释放**。
现场实测（``notes/refactor/verify/deadlock/REPORT.md`` §1.1）：5 分钟内线程
144→308、fd 99→444（其中 388 个是 ``feclaw_file_locks.db``），fd 软限 1024
⇒ 约 300 次 VFS 操作后必然 ``EMFILE``（整机级故障）。

修复方案（选「进程级单例内核」而不是「8 个调用点全改 ``with``」）：

* 每个 ``db_path`` 只有**一份** ``_LockerCore``：**一条**共享 sqlite 连接
  （由一把 ``RLock`` 串行化）+ **一条** cleaner 线程，全进程常驻；
* 实例退化为句柄：构造/丢弃不再连数据库、不再起线程 ⇒ 线程/fd 与操作次数
  **解耦**（300 次操作后线程/fd 恒定），且 8 个调用点一行不用改、锁语义不变；
* 不选「调用点全改 ``with``」的理由：那只是把「泄漏」换成「每次 open/close
  一条连接 + 线程反复创建销毁」的抖动，且 ``tests/test_runtime_injection.py``
  有一条冻结的静态断言要求 8 个调用点保持 ``DistributedFileLock()`` 无参形态；
* cleaner 从 ``while True: sleep()`` 改成 ``Event.wait(interval)``，``stop()`` /
  ``close()`` 能立即唤醒退出；``close()`` 后任何操作会按需重开（幂等、可恢复）。

跨进程语义不变：锁仍然落在同一个 SQLite 文件的同一张 ``file_locks`` 表里，
主键 ``(user_id, file_path, owner)``、过期时间与清理周期都不变。
"""

import atexit
import logging
import os
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# 清理周期（秒）：与历史行为一致（30 秒过期、每 10 秒清一次）。
_CLEANUP_INTERVAL_SECONDS = 10.0

_CREATE_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS file_locks (
        user_id TEXT NOT NULL,
        file_path TEXT NOT NULL,
        lock_type TEXT NOT NULL,  -- 'R' or 'W'
        owner TEXT NOT NULL,       -- 锁持有者（沙箱ID）
        acquired_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        PRIMARY KEY (user_id, file_path, owner)
    )
"""


def _normalize_db_path(db_path: Any) -> str:
    """注册表键：同一物理库的不同写法（相对/绝对、大小写）必须命中同一内核。

    ``:memory:`` / ``file:...`` 这类非路径 DSN 原样返回（不能 ``abspath``）。
    """
    raw = os.fspath(db_path)
    if raw == ":memory:" or raw.startswith("file:"):
        return raw
    return os.path.normcase(os.path.abspath(raw))


class _LockerCore:
    """一个 ``db_path`` 的进程级共享内核：一条连接 + 一条可停的 cleaner 线程。

    生命周期：首次被 ``DistributedFileLock`` 引用时 ``open()``（建表 + 起
    cleaner）；``close()`` 停线程、关连接、从注册表摘除；之后再被引用则重新
    ``open()``（幂等）。所有对 ``_conn`` / ``_cleaner`` 的读写都在 ``self._lock``
    内进行，共享连接上的每条 SQL 也在这把锁内执行。
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._cleaner: Optional[Tuple[threading.Thread, threading.Event]] = None

    # ── 连接/线程的生命周期（调用方必须持有 self._lock）─────────────────

    def _open_locked(self) -> None:
        if self._conn is None:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            try:
                conn.execute(_CREATE_TABLE_SQL)
                conn.commit()
            except BaseException:
                conn.close()
                raise
            self._conn = conn
        if self._cleaner is None or not self._cleaner[0].is_alive():
            # 每次起的 cleaner 带自己的 Event：旧线程被 stop() 唤醒后不会再被
            # 「新线程把同一个 Event clear 掉」而复活。
            stop_event = threading.Event()
            thread = threading.Thread(
                target=self._cleanup_loop,
                args=(stop_event,),
                name="feclaw-file-lock-cleaner",
                daemon=True,
            )
            self._cleaner = (thread, stop_event)
            thread.start()

    def open(self) -> None:
        with self._lock:
            self._open_locked()

    def stop(self) -> None:
        """停掉 cleaner 线程（连接保留，后续操作照常）。"""
        with self._lock:
            cleaner = self._cleaner
            self._cleaner = None
        if cleaner is not None:
            thread, stop_event = cleaner
            stop_event.set()
            if thread is not threading.current_thread():
                thread.join(timeout=5.0)
            if thread.is_alive():  # pragma: no cover - 极端：一次清理卡在锁上
                logger.warning("[file_locker] cleaner 线程 5s 内未退出（继续后台收尾）")

    def close(self) -> None:
        """停 cleaner + 关共享连接 + 从注册表摘除；之后再被引用会重开。"""
        self.stop()
        with self._lock:
            conn, self._conn = self._conn, None
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # pragma: no cover - 关闭失败不影响重开
                    logger.debug("[file_locker] 关闭 sqlite 连接失败", exc_info=True)
        _unregister_core(self)

    # ── 共享连接上的串行执行 ────────────────────────────────────────────

    def run(self, op: Callable[[sqlite3.Connection], Any]) -> Any:
        with self._lock:
            self._open_locked()
            return op(self._conn)  # type: ignore[arg-type]

    # ── 只读诊断（测试/巡检用）──────────────────────────────────────────

    @property
    def connections(self) -> int:
        with self._lock:
            return 1 if self._conn is not None else 0

    @property
    def cleaner_alive(self) -> bool:
        with self._lock:
            return bool(self._cleaner is not None and self._cleaner[0].is_alive())

    # ── 过期清理 ────────────────────────────────────────────────────────

    def _delete_expired(self, conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM file_locks WHERE expires_at < ?", (time.time(),))
        conn.commit()

    def _cleanup_loop(self, stop_event: threading.Event) -> None:
        """定期清理（每 10 秒）；``stop_event`` 一置位立刻退出。"""
        while not stop_event.wait(_CLEANUP_INTERVAL_SECONDS):
            with self._lock:
                conn = self._conn
                if conn is None:      # 正在 close()：本线程交回控制权
                    return
                try:
                    self._delete_expired(conn)
                except Exception:  # noqa: BLE001 - 清理失败不能拖垮进程
                    logger.debug("[file_locker] 过期锁清理失败", exc_info=True)


# ── 进程级注册表（每 db_path 一份内核）──────────────────────────────────

_cores: Dict[str, _LockerCore] = {}
_cores_lock = threading.Lock()


def _get_core(db_path: Any) -> _LockerCore:
    key = _normalize_db_path(db_path)
    with _cores_lock:
        core = _cores.get(key)
        if core is None:
            core = _LockerCore(os.fspath(db_path))
            _cores[key] = core
        return core


def _unregister_core(core: _LockerCore) -> None:
    key = _normalize_db_path(core.db_path)
    with _cores_lock:
        if _cores.get(key) is core:
            _cores.pop(key, None)


def core_stats() -> Dict[str, Dict[str, Any]]:
    """诊断快照：``{注册表键: {"db_path", "connections", "cleaner_alive"}}``。

    给测试/巡检确认「同一 db_path 只有 1 条连接 + 1 条 cleaner」，非业务 API。
    """
    with _cores_lock:
        cores = list(_cores.items())
    return {
        key: {
            "db_path": core.db_path,
            "connections": core.connections,
            "cleaner_alive": core.cleaner_alive,
        }
        for key, core in cores
    }


def shutdown_all() -> None:
    """关闭全部共享内核（停 cleaner + 关连接）。测试清理与 atexit 用。"""
    with _cores_lock:
        cores = list(_cores.values())
        _cores.clear()
    for core in cores:
        try:
            core.close()
        except Exception:  # pragma: no cover - 关停失败不阻塞进程退出
            logger.debug("[file_locker] shutdown_all 关闭失败", exc_info=True)


def _shutdown_at_exit() -> None:  # pragma: no cover - 解释器退出路径
    try:
        shutdown_all()
    except Exception:
        pass


atexit.register(_shutdown_at_exit)


class DistributedFileLock:
    """
    分布式文件锁管理器

    使用 SQLite 作为锁存储（简单、可靠、跨进程）
    - 所有 FeClaw 进程共享同一个锁数据库
    - 同一用户的所有沙箱实例都受约束
    - 锁键: user_id + file_path

    L-1 之后它是**共享内核的句柄**：``DistributedFileLock()`` 不再自建连接/线程，
    只是引用该 ``db_path`` 的 ``_LockerCore``（进程内唯一）。
    """

    def __init__(self, db_path: str = None):
        # B2：显式路径注入（v1.2 §A.1）。8 个调用点全部无参，默认解析到当前
        # Runtime 的 file_lock_db_path；生产无 ContextVar 时回落生产默认路径，
        # 与历史硬编码 /tmp/feclaw_file_locks.db 等价。裸 sqlite3，不用
        # SessionLocal 委托（硬套会得到「看起来接了、其实仍写真实路径」的假隔离）。
        if db_path is None:
            from app_runtime import get_runtime
            db_path = get_runtime().file_lock_db_path
        self._db_path = db_path
        self._core = _get_core(db_path)
        # 建表 + 懒启动 cleaner（幂等）：构造后库文件必须已存在（历史行为）。
        self._core.open()

    # ── 句柄生命周期（L-1）──────────────────────────────────────────────

    @property
    def db_path(self) -> str:
        return self._db_path

    def stop_cleaner(self) -> None:
        """停掉共享内核的 cleaner 线程（连接保留；下一次操作会按需重启）。"""
        self._core.stop()

    def close(self) -> None:
        """释放**该 db_path 的进程级内核**（停 cleaner + 关共享连接）。

        不是「关掉本句柄」：内核是进程级共享的，``close()`` 之后任何
        ``DistributedFileLock`` 的读写都会自动重开（为此幂等、可恢复）。
        常规请求路径不需要调用；测试/巡检/进程退出用它回收线程与 fd。
        """
        self._core.close()

    def __enter__(self) -> "DistributedFileLock":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ── 连接（兼容旧内部名字；调用方必须持有内核锁）────────────────────

    def _get_conn(self) -> sqlite3.Connection:
        """获取共享连接（内部/兼容入口；外部不得在不持锁的情况下直接使用）。"""
        self._core.open()
        conn = self._core._conn  # noqa: SLF001 - 同一模块内的兼容访问
        if conn is None:  # pragma: no cover - open() 之后不应为 None
            raise RuntimeError("file_locker: 共享连接打开失败")
        return conn

    # ── 锁操作（全部在内核锁内串行执行）────────────────────────────────

    def acquire_read(self, user_id: str, file_path: str,
                     owner: str, timeout: float = 30.0) -> bool:
        """
        获取读锁

        条件：没有其他写锁（可以同时有多个读锁）
        """
        def _op(conn: sqlite3.Connection) -> bool:
            self._core._delete_expired(conn)  # noqa: SLF001 - 同模块
            now = time.time()
            expires = now + timeout

            cursor = conn.execute("""
                SELECT COUNT(*) FROM file_locks
                WHERE user_id = ? AND file_path = ?
                  AND lock_type = 'W' AND expires_at > ?
            """, (user_id, file_path, now))

            if cursor.fetchone()[0] > 0:
                return False  # 有写锁，不能读

            conn.execute("""
                INSERT OR REPLACE INTO file_locks
                (user_id, file_path, lock_type, owner, acquired_at, expires_at)
                VALUES (?, ?, 'R', ?, ?, ?)
            """, (user_id, file_path, owner, now, expires))
            conn.commit()
            return True

        return self._core.run(_op)

    def acquire_write(self, user_id: str, file_path: str,
                      owner: str, timeout: float = 30.0) -> bool:
        """
        获取写锁（排他）

        条件：没有其他任何锁（读或写）
        """
        def _op(conn: sqlite3.Connection) -> bool:
            self._core._delete_expired(conn)  # noqa: SLF001 - 同模块
            now = time.time()
            expires = now + timeout

            cursor = conn.execute("""
                SELECT COUNT(*) FROM file_locks
                WHERE user_id = ? AND file_path = ?
                  AND owner != ? AND expires_at > ?
            """, (user_id, file_path, owner, now))

            if cursor.fetchone()[0] > 0:
                return False  # 有其他锁，不能写

            conn.execute("""
                INSERT OR REPLACE INTO file_locks
                (user_id, file_path, lock_type, owner, acquired_at, expires_at)
                VALUES (?, ?, 'W', ?, ?, ?)
            """, (user_id, file_path, owner, now, expires))
            conn.commit()
            return True

        return self._core.run(_op)

    def release(self, user_id: str, file_path: str, owner: str):
        """释放锁"""
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("""
                DELETE FROM file_locks
                WHERE user_id = ? AND file_path = ? AND owner = ?
            """, (user_id, file_path, owner))
            conn.commit()

        self._core.run(_op)

    def release_all(self, owner: str):
        """释放某个 owner 的所有锁"""
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM file_locks WHERE owner = ?", (owner,))
            conn.commit()

        self._core.run(_op)

    def _cleanup_expired(self):
        """清理过期锁"""
        self._core.run(self._core._delete_expired)  # noqa: SLF001 - 同模块

    def cleanup(self):
        """公共清理方法"""
        self._cleanup_expired()
