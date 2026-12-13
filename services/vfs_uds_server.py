"""同进程 VFS API Unix Domain Socket listener。

背景（真实 Ubuntu 20.04 复现）
--------------------------------
沙箱内 Python 的 ``open('/workspace/...')`` 由 ``services/sandbox/base.py`` 的
VFSBootstrap 劫持后，通过 httpx 调用 ``http://127.0.0.1:<PORT>``（TCP）。但：

1. 沙箱内 seccomp BPF 的 ``socket(2)`` 规则只放行 ``AF_UNIX``，
   ``AF_INET`` / ``AF_INET6`` 一律 EPERM（见 ``base.py`` 的 G3 注释）；
2. 即便放行，沙箱 netns 里的 ``127.0.0.1`` 也没有服务（服务在宿主 netns）。

``base.py`` 的 seccomp 注释已写明「只放行 AF_UNIX（VFS 回环 API 用）」——
设计意图就是 UDS，只是传输层写成了 TCP。本模块补上同进程 UDS listener：

* 复用**同一个** FastAPI app（不注册任何新路由、不改路由指纹），因此
  ``/api/sandbox/vfs/*`` 的 token 鉴权与业务逻辑完全复用；
* 监听路径默认 ``settings.VFS_UDS_PATH``（``/run/feclaw/vfs.sock``）；
* 目录不可创建 / 无写权限时退到 ``/tmp/feclaw-vfs.sock``（Windows 退化到
  ``tempfile.gettempdir()``，Windows 上 asyncio 不支持 UDS，listener 会
  启动失败并降级为「VFS 通道不可用」，不阻塞主服务）；
* socket 创建后 ``chmod 0666``：沙箱内 uid 是 user namespace 内的 0，映射到
  宿主非 root（helper 在 exec bwrap 前已 setuid 到服务账号），也就是 socket
  文件的 owner。因此实际用 ``0660``：owner（服务账号）可读写，group 留给
  运维显式授权，其它宿主本地用户被拒。原先设想的 0666 是不必要的攻击面。

* UDS 只暴露 ``/api/sandbox/vfs/*``，并在 ASGI 层强制要求
  ``agent_hash`` + ``token``（缺 = 400，token 与 agent_hash 不匹配 = 403），
  之后仍走端点自己的 ``validate_sandbox_token``。没有「本地 socket 就免鉴权」
  的旁路，也没有缺省 agent / user_workspaces 回落。

实现选择：uvicorn 第二 listener（``uvicorn.Config(app, uds=...)`` + ``Server``
+ ``asyncio.create_task(server.serve())``）。uvicorn 0.54 的 ``Server.serve()``
会在 ``capture_signals()`` 里替换 SIGINT/SIGTERM —— 那会抢走**主** uvicorn
server 的信号处理，所以这里把实例上的 ``capture_signals`` 覆盖为空上下文。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import socket
import stat
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Optional

import uvicorn

from config import settings

logger = logging.getLogger(__name__)

# 默认回退路径（/run/feclaw 不可写时）
DEFAULT_FALLBACK_PATH = "/tmp/feclaw-vfs.sock"

# 沙箱进程 outer uid == 服务账号（helper 先 setuid 再 exec bwrap）== socket
# owner，所以 owner rw 足够；group 留给运维显式授权；其它本地用户被拒。
SOCKET_MODE = 0o660

# UDS 只允许访问 VFS 端点（避免成为整个 FastAPI app 的本地后门）
UDS_ALLOWED_PREFIX = "/api/sandbox/vfs/"

# listener 启动等待上限（秒）：bind 是本地操作，5s 足够；失败不阻塞主服务
START_TIMEOUT = 5.0
# 关闭时等待在途连接收尾的上限（秒）
STOP_TIMEOUT = 5.0


class _TokenBucketLimiter:
    """进程内按 key 的令牌桶（单事件循环内足够；加锁防御线程误用）。

    bucket 数量有界并在超限时整体清空：限速是安全属性，不追求 LRU 命中率，
    不能让伪造 token 把内存撑爆。
    """

    def __init__(self, rate: int, burst: Optional[int] = None,
                 max_buckets: int = 4096) -> None:
        self.rate = max(1, int(rate))
        self.burst = max(1, int(burst if burst is not None else rate))
        self.max_buckets = max(1, int(max_buckets))
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, float]:
        """返回 (allowed, retry_after_seconds)。"""
        now = time.monotonic()
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                if len(self._buckets) >= self.max_buckets:
                    self._buckets.clear()
                tokens, last = float(self.burst), now
            else:
                tokens, last = entry
                tokens = min(float(self.burst), tokens + (now - last) * self.rate)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                return True, 0.0
            self._buckets[key] = (tokens, now)
            return False, (1.0 - tokens) / self.rate


_limiters: Optional[tuple[_TokenBucketLimiter, _TokenBucketLimiter]] = None


def _get_limiters() -> tuple[_TokenBucketLimiter, _TokenBucketLimiter]:
    """(全进程总闸, 每 token 限速)。首次调用时按 settings 创建。"""
    global _limiters
    if _limiters is None:
        _limiters = (
            _TokenBucketLimiter(
                getattr(settings, "VFS_UDS_GLOBAL_RATE_LIMIT", 1000),
                max_buckets=8,
            ),
            _TokenBucketLimiter(
                getattr(settings, "VFS_UDS_RATE_LIMIT", 200),
                max_buckets=4096,
            ),
        )
    return _limiters


def _max_body_bytes() -> int:
    """UDS PUT 请求体上限。

    合法大文件场景：``_VFSFileIO.close()`` 把整个文件 base64 后一次性 PUT，
    100MB 文件 ≈ 134MB body。因此默认必须跟随 ``SANDBOX_MAX_FILE_SIZE``
    （×1.4 覆盖 base64 膨胀），不能拍一个固定 1MB。
    """
    explicit = int(getattr(settings, "VFS_UDS_MAX_BODY_BYTES", 0) or 0)
    if explicit > 0:
        return explicit
    return int(getattr(settings, "SANDBOX_MAX_FILE_SIZE", 100 * 1024 * 1024) * 1.4)


# 大 body（100MB 文件 ≈134MB）在服务端解析时内存占用可达数百 MB；连接数
# 上限 64 不足以约束聚合内存，额外限制「同时进行的大上传」数量。
LARGE_BODY_THRESHOLD = 8 * 1024 * 1024
_large_uploads_inflight = 0
_large_uploads_lock = threading.Lock()


def _try_reserve_large_upload() -> bool:
    global _large_uploads_inflight
    limit = max(1, int(getattr(settings, "VFS_UDS_MAX_LARGE_UPLOADS", 2)))
    with _large_uploads_lock:
        if _large_uploads_inflight >= limit:
            return False
        _large_uploads_inflight += 1
        return True


def _release_large_upload() -> None:
    global _large_uploads_inflight
    with _large_uploads_lock:
        if _large_uploads_inflight > 0:
            _large_uploads_inflight -= 1


class VfsUdsAuthGate:
    """UDS 专属 ASGI 前门：只放行 VFS 端点，并强制 agent_hash + token。

    现有 ``/api/sandbox/vfs/*`` 在 ``_get_manager_from_request`` 里已经校验
    token，但失败时返回 HTTP 200 + 业务错误 JSON。UDS 是跨 namespace 的
    高权限入口，这里把它收紧成明确的 400/403，并且：

    * 缺 ``agent_hash`` ⇒ 400（绝不落到 ``register_sandbox_token`` 的
      ``"default"`` 分支 / user_workspaces 默认 VFS）；
    * token 与 agent_hash 不匹配 ⇒ 403（token 绑定关系由同一个
      ``validate_sandbox_token`` 判定）；
    * 非 VFS 路径 ⇒ 404（UDS 不暴露 app 的其它路由）。
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope.get("type") != "http":
            return

        path = scope.get("path", "") or ""
        if not path.startswith(UDS_ALLOWED_PREFIX):
            await self._reject(send, 404, "not found")
            return

        raw_query = scope.get("query_string", b"") or b""
        try:
            query = urllib.parse.parse_qs(
                raw_query.decode("latin-1"), keep_blank_values=True
            )
        except Exception:  # noqa: BLE001 - 非法 query 一律当缺参
            query = {}
        agent_hash = (query.get("agent_hash") or [""])[0].strip()
        token = (query.get("token") or [""])[0].strip()
        if not agent_hash or not token:
            await self._reject(send, 400, "missing agent_hash or token")
            return

        content_length = _declared_content_length(scope)
        headers = scope.get("headers") or []
        # 拒绝 chunked：否则可以绕过 Content-Length 上限把无界 body 塞进内存。
        # bootstrap 的 json= / 流式 PUT 都会显式带 Content-Length。
        if any(k.lower() == b"transfer-encoding" for k, _v in headers):
            await self._reject(send, 400, "Transfer-Encoding not allowed")
            return
        method = (scope.get("method") or "").upper()
        if content_length is None and method in ("POST", "PUT", "PATCH"):
            await self._reject(send, 411, "Content-Length required")
            return

        # 请求体上限：只看 Content-Length，超限 413 且不调用 app（不读 body）。
        max_body = _max_body_bytes()
        if content_length is not None:
            if content_length < 0:
                await self._reject(send, 400, "invalid Content-Length")
                return
            if content_length > max_body:
                await self._reject(send, 413, "request body too large")
                return

        # 全进程总闸先拦（无效 token 洪泛也要耗速率）；再按 token 限速。
        global_limiter, token_limiter = _get_limiters()
        allowed, retry_after = global_limiter.check("__global__")
        if not allowed:
            await self._reject(
                send, 429, "VFS UDS rate limit exceeded", retry_after=retry_after
            )
            return
        allowed, retry_after = token_limiter.check(token)
        if not allowed:
            await self._reject(
                send, 429, "VFS UDS rate limit exceeded", retry_after=retry_after
            )
            return

        # 复用现网同一份 token 校验（token 与 agent_hash 绑定）
        from services.sandbox.concurrency import validate_sandbox_token

        if not validate_sandbox_token(agent_hash, token):
            await self._reject(send, 403, "invalid sandbox token for agent_hash")
            return

        is_large = (
            content_length is not None and content_length > LARGE_BODY_THRESHOLD
        )
        if is_large:
            if not _try_reserve_large_upload():
                await self._reject(
                    send, 429, "too many concurrent large uploads",
                    retry_after=1.0,
                )
                return
            try:
                await self.app(scope, receive, send)
            finally:
                _release_large_upload()
            return
        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send, status: int, detail: str,
                      retry_after: float = 0.0) -> None:
        body = json.dumps({"error": detail}).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
        if retry_after > 0:
            headers.append(
                (
                    b"retry-after",
                    str(max(1, int(math.ceil(retry_after)))).encode("ascii"),
                )
            )
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": headers,
            }
        )
        await send({"type": "http.response.body", "body": body})


def _declared_content_length(scope) -> Optional[int]:
    for key, value in scope.get("headers") or []:
        if key.lower() == b"content-length":
            try:
                return int(value)
            except (TypeError, ValueError):
                return -1
    return None


class VfsUdsServer:
    """同进程 uvicorn UDS listener 的生命周期封装（幂等 start/stop）。"""

    def __init__(self, app: Any, path: str) -> None:
        # 只包 UDS listener，主 app 的 routes / middleware / 指纹完全不变。
        self.app = VfsUdsAuthGate(app)
        self.path = path
        self.available = False
        self._server: Optional[uvicorn.Server] = None
        self._task: Optional[asyncio.Task] = None
        self._sock: Optional[socket.socket] = None
        self._created_socket = False

    async def start(self) -> bool:
        """启动 listener；失败返回 False（记 warning），绝不向调用方抛异常。"""
        if self.available:
            return True
        if not self.path:
            return False

        parent = os.path.dirname(self.path) or "."
        try:
            os.makedirs(parent, exist_ok=True, mode=0o755)
        except OSError as exc:
            logger.warning("[VFS-UDS] 无法创建目录 %s: %s", parent, exc)
            return False
        if not hasattr(socket, "AF_UNIX"):
            logger.warning("[VFS-UDS] 平台不支持 AF_UNIX，VFS 通道不可用")
            return False

        # 上次崩溃可能遗留 socket 文件：只有确认是 socket 才清理；普通文件
        # 绝不覆盖（否则可能误删运维放在该路径的真实文件）。
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            st = None
        if st is not None:
            if not stat.S_ISSOCK(st.st_mode):
                logger.warning(
                    "[VFS-UDS] %s 已存在且不是 socket，拒绝覆盖（VFS 通道不可用）",
                    self.path,
                )
                return False
            try:
                os.unlink(self.path)
            except OSError as exc:
                logger.warning("[VFS-UDS] 无法清理遗留 socket %s: %s", self.path, exc)
                return False

        # 自己 bind socket 而不是用 uvicorn 的 uds=：
        #   * uvicorn 0.54 的 uds 分支会把新建 socket chmod 成 0666（硬编码）；
        #   * 这里 bind 后、listen 前就 chmod 0660，此时 connect 只会被拒，
        #     不存在「已监听但权限还是 0666」的窗口。
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(self.path)
            os.chmod(self.path, SOCKET_MODE)
            sock.setblocking(False)
        except OSError as exc:
            logger.warning("[VFS-UDS] bind %s 失败: %s", self.path, exc)
            with contextlib.suppress(OSError):
                sock.close()
            with contextlib.suppress(OSError):
                os.unlink(self.path)
            return False
        self._sock = sock

        try:
            # lifespan="off"：业务初始化已经由主 server 的 lifespan 完成，
            # 第二 listener 只复用 app，不能重跑 init_db / FUSE / 微信等启动逻辑。
            config = uvicorn.Config(
                self.app,
                lifespan="off",
                log_level="warning",
                access_log=False,
                # 连接上限：超过后 uvicorn 直接 503，避免 fd/内存被打爆。
                limit_concurrency=max(
                    1, int(getattr(settings, "VFS_UDS_MAX_CONNECTIONS", 64))
                ),
            )
            server = uvicorn.Server(config)
            # uvicorn 0.54 的 serve() 会 with capture_signals()；实例属性覆盖为
            # 空上下文，避免第二个 server 抢走进程的 SIGINT/SIGTERM。
            server.capture_signals = lambda: contextlib.nullcontext()  # type: ignore[method-assign]
            self._server = server
            self._task = asyncio.create_task(
                server.serve(sockets=[sock]), name="vfs-uds-server"
            )
        except Exception as exc:  # noqa: BLE001 - 失败只降级，不阻塞主服务
            logger.warning("[VFS-UDS] listener 初始化失败: %s", exc)
            self._server = None
            self._task = None
            with contextlib.suppress(OSError):
                sock.close()
            with contextlib.suppress(OSError):
                os.unlink(self.path)
            self._sock = None
            return False

        await self._wait_started(server)
        if not server.started:
            exc: Optional[BaseException] = None
            if self._task.done():
                with contextlib.suppress(asyncio.CancelledError):
                    exc = self._task.exception()
            logger.warning(
                "[VFS-UDS] listener 启动失败（VFS 通道不可用）: %s",
                exc or "timeout",
            )
            await self._shutdown(server, timeout=1.0)
            return False

        self._created_socket = True
        self.available = True
        logger.info(
            "[VFS-UDS] listening at %s (mode 0660; 沙箱 outer uid == 服务账号)",
            self.path,
        )
        return True

    async def _wait_started(self, server: uvicorn.Server) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + START_TIMEOUT
        while loop.time() < deadline:
            if server.started:
                return
            task = self._task
            if task is not None and task.done():
                return
            await asyncio.sleep(0.01)

    async def _shutdown(self, server: uvicorn.Server, timeout: float) -> None:
        server.should_exit = True
        task = self._task
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=timeout)
            except asyncio.TimeoutError:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[VFS-UDS] listener 退出异常: %s", exc)
            except BaseException as exc:  # noqa: BLE001 - 第二 listener 绝不影响主服务
                logger.warning("[VFS-UDS] listener 退出异常(BaseException): %s", exc)
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
        self._task = None
        self._server = None
        self._sock = None

    async def stop(self) -> None:
        """停止 listener 并清理 socket 文件（幂等）。"""
        server = self._server
        if server is None:
            if self._created_socket:
                self._remove_socket()
            self.available = False
            return
        try:
            await self._shutdown(server, timeout=STOP_TIMEOUT)
        finally:
            self.available = False
            if self._created_socket:
                self._remove_socket()

    def _remove_socket(self) -> None:
        if not self.path or not os.path.exists(self.path):
            self._created_socket = False
            return
        try:
            if stat.S_ISSOCK(os.stat(self.path).st_mode):
                os.unlink(self.path)
        except OSError as exc:
            logger.warning("[VFS-UDS] 删除 socket %s 失败: %s", self.path, exc)
        finally:
            self._created_socket = False


def _fallback_path() -> str:
    """平台相关的回退路径。"""
    if os.name == "nt":
        # Windows 上 asyncio 不支持 AF_UNIX；这里只保证 resolve 不产生副作用，
        # 真正的 listener 启动会失败并降级（不影响主服务）。
        return os.path.join(tempfile.gettempdir(), "feclaw-vfs.sock")
    return DEFAULT_FALLBACK_PATH


def resolve_uds_path(preferred: Optional[str] = None) -> str:
    """解析可用 UDS 路径。

    * ``preferred`` 为空 ⇒ 返回空串（UDS 显式禁用，bootstrap 保留 legacy TCP）。
    * 目录不存在 ⇒ 尝试 ``makedirs``；失败或无写权限 ⇒ 回退
      ``/tmp/feclaw-vfs.sock``。
    * Windows 上的 POSIX 绝对路径（``/run/...``）直接回退，避免意外在当前
      盘符根目录创建 ``\\run\\feclaw``。
    """
    preferred = (preferred or "").strip()
    if not preferred:
        return ""
    if os.name == "nt" and preferred.startswith("/"):
        return _fallback_path()

    parent = os.path.dirname(preferred) or "."
    try:
        os.makedirs(parent, exist_ok=True, mode=0o755)
    except OSError as exc:
        logger.warning(
            "[VFS-UDS] 目录 %s 不可用（%s），回退到 %s",
            parent,
            exc,
            _fallback_path(),
        )
        return _fallback_path()
    if not os.access(parent, os.W_OK | os.X_OK):
        logger.warning(
            "[VFS-UDS] 目录 %s 无写权限，回退到 %s", parent, _fallback_path()
        )
        return _fallback_path()
    return preferred


_server: Optional[VfsUdsServer] = None


def get_active_uds_path() -> str:
    """返回**当前真实可用**的 UDS 路径；未监听 / 文件消失时返回空串。

    sandbox_manager 用它决定是否给 bwrap 加 ``--bind``（socket 不存在时绝不加）。
    """
    server = _server
    if server is not None and server.available and os.path.exists(server.path):
        return server.path
    return ""


def get_sandbox_uds_path() -> str:
    """返回应注入沙箱 bootstrap 的 UDS 路径。

    与 :func:`get_active_uds_path` 的差别：listener 启动失败时仍返回**配置的
    候选路径**，让 bootstrap 报出明确的「UDS socket 缺失」OSError，而不是静默
    退回必然被 seccomp 拒绝的 TCP。
    """
    active = get_active_uds_path()
    if active:
        return active
    return resolve_uds_path(getattr(settings, "VFS_UDS_PATH", ""))


async def start_vfs_uds(app: Any, path: Optional[str] = None) -> Optional[VfsUdsServer]:
    """启动同进程 UDS listener；失败返回 None（调用方无需 try/except）。"""
    global _server
    if _server is not None and _server.available:
        return _server

    preferred = getattr(settings, "VFS_UDS_PATH", "") if path is None else path
    resolved = resolve_uds_path(preferred)
    if not resolved:
        logger.info("[VFS-UDS] VFS_UDS_PATH 为空，UDS 通道禁用（保留 legacy TCP 回退）")
        return None

    server = VfsUdsServer(app, resolved)
    if not await server.start():
        return None
    _server = server
    return server


async def stop_vfs_uds() -> None:
    """停止 UDS listener（幂等；未启动时为空操作）。"""
    global _server
    server = _server
    _server = None
    if server is not None:
        await server.stop()
