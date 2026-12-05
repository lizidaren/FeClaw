"""
R1b-B2 — Runtime 容器 / 注入接缝 / 纯 ASGI context middleware / 任务监管。

本模块只定义「基础设施」，不改动任何业务逻辑：

* ``Runtime``（frozen dataclass）：持有一个 app 的主库 ``Database``、独立考向库
  ``KaoXiangDatabase``、``TaskSupervisor``、``singletons``、``config`` 快照，
  以及三条**显式路径字段** ``file_lock_db_path`` / ``vector_root`` /
  ``kaoxiang_db_path``（v1.2 §A.1）。后三者不使用 SQLAlchemy，必须作为独立
  路径注入，绝不能塞进 ``SessionLocal`` 的 ContextVar 委托（会得到假隔离）。
* ``ContextVar[Runtime]`` + ``get_runtime()``：无值时回落 ``_default_runtime``
  （生产默认，等价旧全局）。``set_runtime()`` / ``reset_runtime()`` 为 token API。
* ``SessionLocal`` / ``get_db()`` / ``init_db()``（在 ``models.database``）在**调用时**
  通过 ``get_runtime()`` 解析当前 app 的 DB —— 这是「模块级绑定 + 函数内 import +
  迟到模块 + models.SessionLocal 再导出」全部在调用时解析的唯一最小机制。
* ``RuntimeContextMiddleware``：**纯 ASGI**（非 BaseHTTPMiddleware）。它在
  ``await self.app(scope, receive, send)`` 外 set/reset ContextVar，因此对下游
  BaseHTTPMiddleware 的 ``call_next`` 子 task（anyio start_soon 会 copy_context）
  可见。安装时不进入 ``user_middleware`` / ``routes``，R1a 的中间件计数与路由指纹
  逐字节不变。
* ``TaskSupervisor.spawn(coro)`` 用 ``asyncio.create_task``（自动 copy_context）登记，
  ``shutdown()`` cancel+await 全部；为 B3 的 ``copy_context`` 基础设施提供落点。

设计取舍：本模块**顶层不 import config / models.database / models.kaoxiang_models**，
全部用惰性 import（``from __future__ import annotations`` 让类型注解不求值）。
这样 ``import app_runtime`` 零副作用，也不会与 ``models.database``（顶层 import
本模块的 ``get_runtime``）形成环。
"""

from __future__ import annotations

import asyncio
import contextvars
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, Optional

# ── 类型注解（仅 TYPE_CHECKING，运行期不求值，避免顶层 import 副作用）────────
# Database / KaoXiangDatabase 只作为字符串注解使用；真实对象在下方惰性构造。

__all__ = [
    "Runtime",
    "TaskSupervisor",
    "RuntimeContextMiddleware",
    "get_runtime",
    "set_runtime",
    "reset_runtime",
    "copy_context",
    "create_default_runtime",
    "create_test_runtime",
    "default_lock_db_path",
    "default_vector_root",
    "default_kaoxiang_db_path",
]


# ══════════════════════════════════════════════════════════════════════════
# 默认路径（生产行为不变；config 字段就绪后由 create_default_runtime 优先读取）
# ══════════════════════════════════════════════════════════════════════════

_REPO_ROOT = os.path.dirname(os.path.abspath(__file__))


def default_lock_db_path() -> str:
    """与历史 ``file_locker.py`` 硬编码一致（Windows 实测落到 ``C:\\tmp\\...``）。"""
    return "/tmp/feclaw_file_locks.db"


def default_vector_root() -> str:
    """与历史 ``NumpyVecStorage.VECTOR_ROOT`` 用 __file__ 派生的结果一致。"""
    return os.path.join(_REPO_ROOT, "data", "vectors")


def default_kaoxiang_db_path() -> str:
    """与历史 ``kaoxiang_models._default_db_path()`` 一致。"""
    return os.path.join(_REPO_ROOT, "data", "kaoxiang.db")


# ══════════════════════════════════════════════════════════════════════════
# TaskSupervisor
# ══════════════════════════════════════════════════════════════════════════

class TaskSupervisor:
    """登记并监管本 app 的后台协程任务。

    ``spawn`` 用 ``asyncio.create_task``（CPython 会自动 ``copy_context()``），
    因此任务内 ``get_runtime()`` 继承创建它的请求/启动上下文，不回落生产 runtime。
    这是给 B3 的 copy_context 基础设施落点：fire-and-forget 协程走这里；裸
    ``loop.run_in_executor`` / ``threading.Thread`` / 子线程 ``asyncio.run`` 仍在
    缝外，需 B3 逐点 ``copy_context().run(...)``（见交付说明）。
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)  # 自动 copy_context
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def shutdown(self) -> None:
        """cancel + await 全部已登记任务（幂等）。"""
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def __iter__(self) -> Iterator[asyncio.Task]:
        return iter(list(self._tasks))

    def __len__(self) -> int:
        return len(self._tasks)


# ══════════════════════════════════════════════════════════════════════════
# Runtime
# ══════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Runtime:
    """一个 app 实例的全部运行期依赖（不可变容器）。

    * ``db`` / ``kaoxiang`` 允许为 ``None``：冷启动 app 的 setup_service 自建
      engine，主库可 lazy 未初始化（R1a 衔接契约）。
    * ``kaoxiang_db_path`` 必须与 ``kaoxiang.db_path`` 一致（``__post_init__``
      断言），确保 ORM 与 ``vector_search_service`` 的直接 sqlite3 共用同一路径，
      不留下两套路径（v1.2 §A.1 / 符号核查 §5）。
    """

    db: Optional[Any] = None
    kaoxiang: Optional[Any] = None
    tasks: TaskSupervisor = field(default_factory=TaskSupervisor)
    singletons: Dict[str, Any] = field(default_factory=dict)
    config: Dict[str, Any] = field(default_factory=dict)
    file_lock_db_path: str = ""
    vector_root: str = ""
    kaoxiang_db_path: str = ""

    def __post_init__(self) -> None:
        if self.kaoxiang is not None:
            kx_path = getattr(self.kaoxiang, "db_path", None)
            if kx_path is not None and kx_path != self.kaoxiang_db_path:
                raise ValueError(
                    "Runtime.kaoxiang_db_path 与 kaoxiang.db_path 必须一致："
                    f"{self.kaoxiang_db_path!r} != {kx_path!r}"
                )


# ══════════════════════════════════════════════════════════════════════════
# ContextVar 接缝
# ══════════════════════════════════════════════════════════════════════════

_runtime_var: "contextvars.ContextVar[Runtime]" = contextvars.ContextVar(
    "feclaw_runtime"
)

# 生产默认 runtime（无值时回落），惰性构造一次，等价旧全局 engine / 路径。
_default_runtime: Optional[Runtime] = None


def get_runtime() -> Runtime:
    """返回当前上下文的 Runtime；无值回落生产默认。

    这是 ``models.database.SessionLocal`` 薄委托在**调用时**解析的目标。
    """
    try:
        return _runtime_var.get()
    except LookupError:
        return _get_default_runtime()


def set_runtime(runtime: Runtime):
    """设置当前上下文 Runtime，返回可传给 :func:`reset_runtime` 的 token。"""
    return _runtime_var.set(runtime)


def reset_runtime(token) -> None:
    """用 :func:`set_runtime` 的 token 还原上一个 Runtime。"""
    _runtime_var.reset(token)


def copy_context():
    """返回当前 contextvars 上下文快照，供 B3 在线程边界显式传播 Runtime。

    B3 用法（裸 ``run_in_executor(None, fn)`` / ``threading.Thread`` / 子线程
    ``asyncio.run`` 等缝外路径）：在事件循环协程内取 ``ctx = copy_context()``，
    在线程体内用 ``ctx.run(fn, *args)`` 调用；则线程内 ``get_runtime()`` 会解析
    到与发起方相同的 Runtime。``asyncio.to_thread`` 已内置此复制，无需处理。
    """
    return contextvars.copy_context()


def _get_default_runtime() -> Runtime:
    global _default_runtime
    if _default_runtime is None:
        _default_runtime = create_default_runtime()
    return _default_runtime


# ══════════════════════════════════════════════════════════════════════════
# 纯 ASGI context middleware
# ══════════════════════════════════════════════════════════════════════════

class RuntimeContextMiddleware:
    """纯 ASGI 中间件（不是 BaseHTTPMiddleware）：在请求/WS/lifespan task 内
    set/reset Runtime ContextVar。

    * 在 ``await self.app(scope, receive, send)`` **外** set，故对下游
      BaseHTTPMiddleware 的 ``call_next`` 子 task（anyio start_soon 会
      copy_context）可见；若用 BaseHTTPMiddleware 实现会丢 context。
    * 安装方式见 ``main.create_app``：包装 ``build_middleware_stack()`` 的返回值，
      作为最外层，**不进入** ``user_middleware`` / ``routes``。
    * 每个 scope 独立 set/reset（token API），不泄漏到并发请求。
    """

    def __init__(self, app, runtime: Runtime):
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope, receive, send):
        token = set_runtime(self.runtime)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_runtime(token)


# ══════════════════════════════════════════════════════════════════════════
# 构造入口
# ══════════════════════════════════════════════════════════════════════════

def _config_snapshot(paths: Dict[str, str]) -> Dict[str, Any]:
    """config 快照：只记录非敏感的路径/模式值，绝不复制密钥或 DSN。"""
    from config import settings

    return {
        "setup_complete": bool(getattr(settings, "SETUP_COMPLETE", False)),
        "debug": bool(getattr(settings, "DEBUG", False)),
        "storage_mode": str(getattr(settings, "STORAGE_MODE", "auto")),
        "vector_storage_backend": str(
            getattr(settings, "VECTOR_STORAGE_BACKEND", "numpy")
        ),
        **paths,
    }


def _resolve_default_paths() -> Dict[str, str]:
    """从 config 读三条路径；config 字段尚未落地时回退到历史硬编码默认值。

    用 ``getattr(..., None)`` 让本模块在 commit 1（config 尚未补字段）与 commit 2
    （字段就绪）都能工作，且默认值保持现状、生产行为不变。
    """
    from config import settings

    lock = getattr(settings, "FECLAW_FILE_LOCK_DB", None)
    vector = getattr(settings, "VECTOR_ROOT", None)
    kaoxiang = getattr(settings, "FECLAW_KAOXIANG_DB", None)
    return {
        "file_lock_db_path": lock if lock is not None else default_lock_db_path(),
        "vector_root": vector if vector is not None else default_vector_root(),
        "kaoxiang_db_path": (
            kaoxiang if kaoxiang is not None else default_kaoxiang_db_path()
        ),
    }


def create_default_runtime() -> Runtime:
    """构造生产默认 runtime：复用 ``models.database._default_db``（不重复建
    MySQL engine），考向库用同一 ``kaoxiang_db_path``，三条路径取 config/默认值。
    """
    from models import database as _db
    from models import kaoxiang_models as _kx

    paths = _resolve_default_paths()
    kaoxiang = _kx.create_kaoxiang_database(paths["kaoxiang_db_path"])
    return Runtime(
        db=_db._default_db,
        kaoxiang=kaoxiang,
        tasks=TaskSupervisor(),
        singletons={},
        config=_config_snapshot(paths),
        file_lock_db_path=paths["file_lock_db_path"],
        vector_root=paths["vector_root"],
        kaoxiang_db_path=paths["kaoxiang_db_path"],
    )


def create_test_runtime(tmp_path) -> Runtime:
    """构造测试 runtime：两个独立临时 SQLite（主库 + 考向库） + 三条临时路径。

    供 ``create_app(runtime=rt_A)`` / ``create_app(runtime=rt_B)`` 注入，验证
    DB / 路径隔离。两个 DB 在返回时已 ``init_db()`` 建好表，可直接写入。
    """
    from models.database import create_database
    from models.kaoxiang_models import create_kaoxiang_database

    root = os.fspath(tmp_path)
    os.makedirs(root, exist_ok=True)

    main_path = os.path.join(root, "main.sqlite")
    db = create_database(
        "sqlite:///" + main_path,
        echo=False,
        connect_args={"check_same_thread": False},
    )
    db.init_db()

    kaoxiang_path = os.path.join(root, "kaoxiang.db")
    kaoxiang = create_kaoxiang_database(kaoxiang_path)
    kaoxiang.init_db()

    lock_path = os.path.join(root, "feclaw_file_locks.db")
    vector_root = os.path.join(root, "vectors")
    paths = {
        "file_lock_db_path": lock_path,
        "vector_root": vector_root,
        "kaoxiang_db_path": kaoxiang_path,
    }
    return Runtime(
        db=db,
        kaoxiang=kaoxiang,
        tasks=TaskSupervisor(),
        singletons={},
        config={"test": True, **paths},
        file_lock_db_path=lock_path,
        vector_root=vector_root,
        kaoxiang_db_path=kaoxiang_path,
    )
