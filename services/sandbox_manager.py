"""
SandboxManager - 带 bubblewrap 支持的安全沙箱执行环境
如果 bwrap 未安装，自动回退到普通 subprocess

Phase 1: VFS monkey-patch 注入（不走 FUSE）
Phase 2: FUSE 挂载（未来）
"""

import os
import re
import uuid
import time
import shutil
import base64
import signal
import logging
import threading
import subprocess
import contextvars
import tempfile
from typing import Dict, List, Set

from config import settings

from .sandbox.concurrency import (
    SandboxConfig,
    ExecResult,
    BackgroundTask,
    _global_concurrency_limiter,
    register_sandbox_token,
    unregister_sandbox_token,
    validate_sandbox_token,
)
from .sandbox.base import (
    _SECCOMP_BPF,
    SECCOMP_SETUP_CODE_SHORT,
    VFSBootstrap,
    _check_fuse_cached,
)
from .network_isolation import NetworkIsolationManager

# Q21/M13：沙箱单流输出上限（结果边界截断；完整流式封顶见报告残余项）
_MAX_OUTPUT_CHARS = 1_000_000


class _ConcurrencyLimitExceeded(ExecResult):
    """并发槽位已满的拒绝结果（L-1）。

    继承 :class:`ExecResult` 保持**向后兼容**：`stdout/stderr/exit_code/sandbox_id`
    一个都不变（旧客户端、旧调用点、旧断言照旧）。新增的只有机器可读的
    ``error_code`` —— 此前唯一的信号是中文 stderr 文本，于是
    `/api/sandbox/execute` 把「平台限流、可重试」当成 HTTP 200 + exit_code=1
    的「代码执行失败」返回，chat 层也因此把整个 run 记成 succeeded。

    三个并发拒绝点（``exec_code`` / ``_exec_bash_via_sandbox`` /
    ``start_background_task``）统一用它，避免同一语义三种写法。
    """

    error_code = "sandbox_concurrency_limit"

# T03a：`signal.SIGSYS` 只在 Linux 存在。Windows 上访问它会 AttributeError ——
# 而这行在 `_make_result()` 的错误报告路径里，等于「沙箱刚被杀，汇报结果时自己
# 又崩一次」，上层只能看到 500 而不是真实原因。用常量兜住平台差异（31 是 Linux
# 上 SIGSYS 的编号；非 Linux 不会真的收到该信号，只是保证汇报路径不炸）。
_SIGSYS_NO = getattr(signal, "SIGSYS", 31)
# H5 fail-closed：网络隔离不可用时的统一拒绝文案（三条执行路径共用）。
# 文案必须与实现一致 —— 这里是「拒绝执行」，绝不谎称「已隔离」。
_NETNS_UNAVAILABLE_MSG = (
    "Error: 沙箱网络隔离不可用（feclaw-sandbox netns 或 setuid helper 缺失）；"
    "为安全起见已拒绝执行。请联系管理员初始化沙箱网络命名空间后重试。"
)
# H6/N11：bwrap 进程自身（沙箱 PID namespace 的 PID 1）只继承最小环境，
# 防止 /proc/1/environ 泄露 JWT_SECRET / DATABASE_URL / API Key。
# Q25 补线：setuid helper 从**自己的环境**读 FECLAW_RLIMIT_MEM_MB（helper.c 默认 128MB）。
# subprocess 用这个 env 替换整个环境 ⇒ 不显式带过去，settings 里配的 512 永远不生效。
_BWRAP_MIN_ENV = {
    "PATH": "/usr/bin:/bin",
    "FECLAW_RLIMIT_MEM_MB": str(getattr(settings, "FECLAW_RLIMIT_MEM_MB", 512)),
}
from .tool_log_service import is_tool_log_cos_key

logger = logging.getLogger(__name__)


def _vfs_uds_bind_opts() -> List[str]:
    """UDS 模式下把 VFS socket bind 进沙箱（socket 必须真实存在才加）。

    seccomp 只放行 AF_UNIX，且沙箱 netns 里没有宿主端口 —— 沙箱内的
    VFSBootstrap 只能走同进程 UDS listener。FUSE 分支不受影响。
    """
    try:
        from services.vfs_uds_server import get_active_uds_path

        path = get_active_uds_path()
    except Exception:  # noqa: BLE001 - UDS 模块异常不能拖垮 bwrap 构建
        return []
    if path and os.path.exists(path):
        return ["--bind", path, path]
    return []


def _vfs_uds_path_for_bootstrap() -> str:
    """注入 bootstrap 的 UDS 路径；listener 不可用时返回配置候选路径，
    让沙箱内报出明确的「UDS socket 缺失」错误（而不是静默退回 TCP）。"""
    try:
        from services.vfs_uds_server import get_sandbox_uds_path

        return get_sandbox_uds_path()
    except Exception:  # noqa: BLE001
        return ""


def _restrict_script_permissions(path: str) -> None:
    """注入脚本含 sandbox token，尽量收紧为 0600；失败只告警（平台/测试桩）。"""
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        logger.warning("[Sandbox] chmod 0600 %s 失败: %s", path, exc)


# ============================================================================
# E-9：每个用户的 VFS 磁盘缓存目录必须「首次就能用」
# ============================================================================
#
# 真机：新账号第一次调用工具报 ``Permission denied: '/tmp/vfs-cache/<uid>/'``，
# 重试即好。根因方向是目录「已存在但属主/权限不对」（上一次部署用另一个账号创建 /
# 创建竞态 / umask 收紧）：``DiskCache.__init__`` 的
# ``os.makedirs(path, exist_ok=True)`` 只保证存在、不修复属主权限，等真正写缓存才炸。
# 这里在建目录后显式收敛属主/权限，用 probe 文件**真实验证**可写；修不好（无权限改
# 别人的目录）就退到 ``tempfile.mkdtemp`` 语义的独立目录，保证首次调用不失败。
_VFS_CACHE_PARENT = "/tmp/vfs-cache"
_VFS_CACHE_DIR_MODE = 0o700
_vfs_cache_lock = threading.Lock()
_vfs_cache_overrides: Dict[str, str] = {}


def _safe_path_component(value) -> str:
    """把 user_id 收敛成安全的单段目录名（不允许分隔符 / 空值）。"""
    text = re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))
    return (text or "user")[:64]


def _dir_writable(path: str) -> bool:
    """真实写一个 probe 文件验证目录可写（比 os.access 可靠，Windows 也适用）。"""
    try:
        fd, probe = tempfile.mkstemp(prefix=".feclaw-writable-", dir=path)
    except OSError:
        return False
    try:
        os.close(fd)
        os.unlink(probe)
    except OSError:
        return False
    return True


def _repair_cache_dir(path: str) -> None:
    """把已存在但属主/权限不对的目录收敛到「服务账号 0700」（best-effort）。

    非 root 改不了别人的目录时这里会静默失败；真正的可用性由 probe 判定，
    修不好由 :func:`_ensure_user_cache_root` 走降级目录。
    """
    try:
        if not os.path.isdir(path):
            return
        st = os.stat(path)
    except OSError:
        return
    # 属主不是当前服务账号时，只有 root 能 chown 回来；失败继续试 chmod。
    if hasattr(os, "chown") and hasattr(os, "geteuid") and hasattr(os, "getegid"):
        try:
            if st.st_uid != os.geteuid():
                os.chown(path, os.geteuid(), os.getegid())
        except OSError:
            pass
    try:
        os.chmod(path, _VFS_CACHE_DIR_MODE)
    except OSError:
        pass


def _ensure_user_cache_root(user_id) -> str:
    """返回一个**首次访问就能写**的 per-user VFS 缓存目录（E-9）。

    语义：优先稳定路径 ``/tmp/vfs-cache/<uid>/``（创建后修复属主/权限并 probe
    可写）；该路径修不好时退到 ``tempfile.mkdtemp`` 独立目录，同进程内按 uid
    复用，避免每次首调都换目录。返回的路径保证存在且当前账号可写。
    """
    key = str(user_id)
    with _vfs_cache_lock:
        cached = _vfs_cache_overrides.get(key)
    if cached and _dir_writable(cached):
        return cached

    primary = f"{_VFS_CACHE_PARENT}/{key}/"
    try:
        os.makedirs(primary, mode=_VFS_CACHE_DIR_MODE, exist_ok=True)
        _repair_cache_dir(primary)
        if _dir_writable(primary):
            return primary
        logger.warning(
            "[Sandbox] VFS 缓存目录不可写（属主/权限不匹配），降级到临时目录: %s",
            primary,
        )
    except OSError as exc:
        logger.warning(
            "[Sandbox] VFS 缓存目录创建失败 uid=%s: %s；降级到临时目录",
            key, exc,
        )

    fallback = tempfile.mkdtemp(prefix=f"vfs-cache-{_safe_path_component(key)}-")
    _repair_cache_dir(fallback)
    with _vfs_cache_lock:
        _vfs_cache_overrides[key] = fallback
    return fallback


# ============================================================================
# T07 / R6：受管理进程登记（取消后必须能证明“没有残留写进程”）
# ============================================================================
#
# 只用于**能确认停止**的进程（后台 python 任务等 Popen 句柄）。同步
# `subprocess.run`（前台沙箱执行）不可取消：它在线程里阻塞，取消线程 ≠ 停止进程，
# 这种路径**不登记**，调用方只能标 unknown，不得宣称 cancelled。
#
# 归属：进程登记时默认取当前 run 账本的 run_id（contextvar），保证取消父 run 时
# 能找到它；没有 run 上下文时 run_id=None，只能由显式 task_id 停止。

class ManagedProcessRegistry:
    """按 run_id 登记/终止受管理进程，终止结果区分 confirmed / unknown。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: Dict[str, dict] = {}

    def register(self, process, *, run_id=None, label: str = "") -> str:
        handle = uuid.uuid4().hex[:12]
        if run_id is None:
            try:
                from services.execution_policy import current_budget_ledger
                ledger = current_budget_ledger()
                run_id = ledger.run_id if ledger is not None else None
            except Exception:
                run_id = None
        entry = {
            "handle": handle,
            "process": process,
            "run_id": run_id,
            "label": label,
            "started_at": time.time(),
        }
        with self._lock:
            self._entries[handle] = entry
        try:
            setattr(process, "_feclaw_managed_handle", handle)
        except Exception:
            pass
        return handle

    def unregister(self, handle: str) -> bool:
        with self._lock:
            return self._entries.pop(handle, None) is not None

    def unregister_process(self, process) -> bool:
        with self._lock:
            for handle, entry in list(self._entries.items()):
                if entry["process"] is process:
                    self._entries.pop(handle, None)
                    return True
        return False

    def terminate_for_run(self, run_id, *, timeout: float = 5.0) -> dict:
        """终止归属 run_id 的受管理进程，逐个确认；确认不了就报 unknown。"""
        if run_id is None:
            return {
                "run_id": None, "confirmed": [], "unknown": [],
                "confirmed_count": 0, "unknown_count": 0,
                "outcome": "unknown", "reason": "missing_run_id",
            }
        with self._lock:
            entries = [e for e in self._entries.values() if e["run_id"] == run_id]
        confirmed, unknown = [], []
        for entry in entries:
            process = entry["process"]
            try:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        try:
                            process.wait(timeout=timeout)
                        except subprocess.TimeoutExpired:
                            unknown.append(entry["handle"])
                            continue
                confirmed.append(entry["handle"])
                self.unregister(entry["handle"])
            except Exception:
                # 终止失败：只有 poll() 明确非 None 才算确认停止
                try:
                    if process.poll() is not None:
                        confirmed.append(entry["handle"])
                        self.unregister(entry["handle"])
                    else:
                        unknown.append(entry["handle"])
                except Exception:
                    unknown.append(entry["handle"])
        return {
            "run_id": run_id,
            "confirmed": confirmed,
            "unknown": unknown,
            "confirmed_count": len(confirmed),
            "unknown_count": len(unknown),
            "outcome": "cancelled" if not unknown else "unknown",
        }

    def snapshot(self) -> List[dict]:
        with self._lock:
            return [
                {
                    "handle": entry["handle"],
                    "run_id": entry["run_id"],
                    "label": entry["label"],
                    "started_at": entry["started_at"],
                }
                for entry in self._entries.values()
            ]


_managed_processes = ManagedProcessRegistry()


def register_managed_process(process, *, run_id=None, label: str = "") -> str:
    return _managed_processes.register(process, run_id=run_id, label=label)


def unregister_managed_process(handle: str) -> bool:
    return _managed_processes.unregister(handle)


def terminate_managed_processes_for_run(run_id, *, timeout: float = 5.0) -> dict:
    """R6 取消清理入口：返回 confirmed/unknown，调用方据此决定 cancelled/unknown。"""
    return _managed_processes.terminate_for_run(run_id, timeout=timeout)


def managed_process_snapshot() -> List[dict]:
    return _managed_processes.snapshot()


# ============================================================================
# SandboxManager
# ============================================================================


class SandboxManager:
    """
    管理安全的沙箱 Python 执行

    流程:
    1. CodeFileAnalyzer.extract_file_refs(code) → 提取文件路径
    2. PrefetchEngine.prefetch_files(refs) → 并行预热缓存
    3. 构建注入代码（VFS monkey-patching bootstrap）
    4. 检查全局并发限制（最多 5 个）
    5. 如果 bwrap 已安装: 用 bwrap 执行（带 no-new-privs + 资源限制）
    6. 如果 bwrap 未安装: 回退到 subprocess.run（带 ulimit）
    7. 检查文件冲突锁
    8. 执行 + 返回结果
    """

    # 全局文件锁管理器（所有 SandboxManager 实例共享）
    _file_lock_manager = None

    def __init__(self, vfs, user_id: str):
        from services.cache_manager import MemoryCache, DiskCache, MetadataCache, WriteBuffer
        from services.file_locker import DistributedFileLock
        from services.code_analyzer import CodeFileAnalyzer, PrefetchEngine
        from services.rate_limiter import TokenBucket

        self.vfs = vfs
        self.user_id = str(user_id)
        self.agent_hash = getattr(vfs, 'agent_id', None)
        self.config = SandboxConfig()
        self._sandbox_dir = f"/tmp/sandbox/{user_id}"

        # 缓存层
        self.mem_cache = MemoryCache(max_size_mb=64)
        # E-9：首调即保证目录存在、属主/权限正确且真实可写；修不好则 mkdtemp 降级。
        self.disk_cache = DiskCache(
            path=_ensure_user_cache_root(self.user_id), max_size_mb=512
        )
        self.meta_cache = MetadataCache(ttl_seconds=60)

        # 速率限制器
        self.read_rate_limiter = TokenBucket(
            rate=settings.SANDBOX_READ_RATE_LIMIT,
            burst=settings.SANDBOX_READ_RATE_LIMIT * 5
        )
        self.write_rate_limiter = TokenBucket(
            rate=settings.SANDBOX_WRITE_RATE_LIMIT,
            burst=settings.SANDBOX_WRITE_RATE_LIMIT * 2
        )

        # 写入缓冲区
        self.write_buffer = WriteBuffer(self.vfs.storage, self.meta_cache)

        # 初始化全局文件锁管理器（懒加载，所有实例共享）
        if SandboxManager._file_lock_manager is None:
            SandboxManager._file_lock_manager = DistributedFileLock()

        # 代码分析器
        self.code_analyzer = CodeFileAnalyzer()

        # 预取引擎
        self.prefetcher = PrefetchEngine(
            self.mem_cache, self.disk_cache, self.meta_cache,
            self.vfs.storage, self.vfs
        )

        # 后台任务
        self._background_tasks: Dict[str, BackgroundTask] = {}

        # 检查 bwrap 是否可用
        self._bwrap_available = shutil.which("bwrap") is not None

        # seccomp BPF 文件（供 /seccomp-enforcer 在 bwrap 沙箱内读取）
        self._init_seccomp_bpf_file()

    # ========================================================================
    # 主执行接口
    # ========================================================================

    def exec_code(self, code: str, timeout: int = None,
                  parallel_sandbox: bool = False,
                  lock_behavior: str = "wait_3s",
                  cwd: str = None) -> ExecResult:
        """
        安全执行 Python 代码

        Args:
            code: Python 代码
            timeout: 超时秒数
            parallel_sandbox: 是否允许多个并行 sandbox
            lock_behavior: 文件锁行为 "eagain" | "wait_3s"

        Returns:
            ExecResult 对象
        """
        sandbox_id = uuid.uuid4().hex[:12]
        if timeout is None:
            timeout = self.config.execution_timeout

        # 1. 分析代码提取文件路径
        refs = self.code_analyzer.extract_file_refs(code)

        # 2. 并行预热缓存（最多等 5 秒）
        if refs:
            try:
                self.prefetcher.prefetch_files(refs)
            except Exception as e:
                logger.debug(f"[Sandbox] Prefetch skipped: {e}")

        # 3. 检查全局并发限制
        if not _global_concurrency_limiter.acquire(sandbox_id):
            # L-1：并发拒绝 ≠ 代码执行失败 —— 用带 error_code 的类型让路由能回 429。
            return _ConcurrencyLimitExceeded(
                stdout="",
                stderr=f"Error: 沙箱并发已达上限 ({_global_concurrency_limiter.max_concurrent})，请稍后重试",
                exit_code=1,
                sandbox_id=sandbox_id
            )

        sandbox_token = None
        try:
            # 4. 确保 sandbox 专属 FUSE 已启动（懒加载，FUSE_ENABLED 时）
            self._ensure_sandbox_fuse()

            # 标记 FUSE 活跃（防止被 cleanup 回收）
            if settings.FUSE_ENABLED and _check_fuse_cached() and hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
                from services.vfs_fuse_daemon import touch_sandbox_fuse
                touch_sandbox_fuse(self._fuse_mount_dir)

            # 5. 生成 sandbox token 并注册
            sandbox_token = register_sandbox_token(self.agent_hash or "")

            # 6. 构建 VFS bootstrap 注入代码（FUSE 已挂载且可用时跳过）
            #    注意：seccomp BPF 白名单在 Python bootstrap 内安装
            #    （bwrap 的 NO_NEW_PRIVS 与 unshare(CLONE_NEWUSER) 不兼容，
            #     seccomp 必须在 bwrap 完成 user ns 创建后安装）
            if self._is_fuse_ready():
                # FUSE 模式：沙箱直接通过 bind mount 看到 /workspace，无需 monkey-patch
                full_code = SECCOMP_SETUP_CODE_SHORT + "\n\n# === User Code ===\n" + code
            else:
                # 回退模式：注入 VFSBootstrap monkey-patch
                bootstrap = VFSBootstrap.build(
                    user_id=self.user_id,
                    agent_hash=self.agent_hash,
                    max_file_size=settings.SANDBOX_MAX_FILE_SIZE,
                    sandbox_token=sandbox_token,
                    vfs_uds_path=_vfs_uds_path_for_bootstrap(),
                )
                full_code = bootstrap + "\n\n" + SECCOMP_SETUP_CODE_SHORT + "\n\n# === User Code ===\n" + code

            # 6. 检查文件冲突锁
            locked_violations = self._check_file_locks(refs, sandbox_id, lock_behavior)
            if locked_violations:
                return ExecResult(
                    stdout="",
                    stderr=f"Error: 文件被锁定: {', '.join(locked_violations)}",
                    exit_code=1,
                    sandbox_id=sandbox_id
                )

            # 7. 执行
            result = self._execute_with_sandbox(full_code, timeout, sandbox_id, cwd)
            return result

        finally:
            # 释放文件锁
            if refs:
                self._release_file_locks(refs, sandbox_id)
            _global_concurrency_limiter.release(sandbox_id)
            if sandbox_token:
                unregister_sandbox_token(sandbox_token)

    def exec_command(self, command: str, timeout: int = None,
                     parallel_sandbox: bool = False,
                     lock_behavior: str = "wait_3s",
                     cwd: str = None) -> ExecResult:
        """
        支持 python3 -c, python3 script.py, /bin/bash -c 格式

        Args:
            command: 命令字符串
            timeout: 超时秒数

        Returns:
            ExecResult 对象
        """
        command = command.strip()

        if command.startswith("python3 -c ") or command.startswith("python -c "):
            # FUSE 模式：走 bash 脚本路径（干净，避免 regex 引号 bug）
            if settings.FUSE_ENABLED and self._is_fuse_ready():
                return self._exec_bash_via_sandbox(command, timeout, cwd)
            parts = command.split(" -c ", 1)
            if len(parts) == 2:
                code = parts[1].strip().strip("\"'")
                return self.exec_code(code, timeout, parallel_sandbox, lock_behavior, cwd)
            return ExecResult(
                stdout="",
                stderr="Error: Invalid command format",
                exit_code=1
            )

        elif command.startswith("python3 ") or command.startswith("python "):
            parts = command.split(None, 1)
            if len(parts) < 2:
                return ExecResult(stdout="", stderr="Error: No script specified", exit_code=1)

            script_arg = parts[1].strip()

            if script_arg.startswith("-m "):
                module_name = script_arg[3:].strip()
                code = f"import {module_name}"
                return self.exec_code(code, timeout, parallel_sandbox, lock_behavior, cwd)

            # 从 VFS 获取脚本内容
            script_path = script_arg.split()[0]
            try:
                cos_key, err = self.vfs._resolve_path(script_path)
                if err:
                    return ExecResult(stdout="", stderr=err, exit_code=1)
                content = self.vfs.storage.get_file_content(cos_key)
                if content is None:
                    return ExecResult(stdout="", stderr=f"Error: Script not found: {script_path}", exit_code=1)
                code = content.decode("utf-8", errors="replace")
                return self.exec_code(code, timeout, parallel_sandbox, lock_behavior, cwd)
            except Exception as e:
                return ExecResult(stdout="", stderr=f"Error reading script: {e}", exit_code=1)

        elif command.startswith("/bin/bash -c ") or command.startswith("bash -c "):
            # FUSE 模式：通过 bwrap 执行真实 bash 命令
            self._ensure_sandbox_fuse()
            import shlex
            bash_cmd = command.split(" -c ", 1)[1] if " -c " in command else ""
            # 用 shlex 正确解析引号包裹的命令
            try:
                tokens = shlex.split(command)
                # tokens = ['/bin/bash', '-c', 'actual command']
                if len(tokens) >= 3:
                    bash_cmd = tokens[2]
            except ValueError:
                # shlex 失败时的回退：strip 引号
                if bash_cmd.startswith("'") and bash_cmd.endswith("'"):
                    bash_cmd = bash_cmd[1:-1]
                elif bash_cmd.startswith('"') and bash_cmd.endswith('"'):
                    bash_cmd = bash_cmd[1:-1]
            return self._exec_bash_via_sandbox(bash_cmd, timeout, cwd)

        else:
            return ExecResult(
                stdout="",
                stderr="Error: Unsupported command format. Use python3 -c 'code', python3 script.py, or /bin/bash -c 'command'",
                exit_code=1
            )

    def _exec_bash_via_sandbox(self, bash_command: str, timeout: int = None,
                               cwd: str = None) -> ExecResult:
        """在 bwrap 沙箱中执行真实 bash 命令（FUSE 模式）"""
        sandbox_id = uuid.uuid4().hex[:12]
        if timeout is None:
            timeout = 30

        if not _global_concurrency_limiter.acquire(sandbox_id):
            return _ConcurrencyLimitExceeded(
                stdout="", stderr="Error: sandbox concurrency limit reached",
                exit_code=1, sandbox_id=sandbox_id
            )

        try:
            # 标记 FUSE 活跃（防止被 cleanup 回收）
            if settings.FUSE_ENABLED and _check_fuse_cached() and hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
                from services.vfs_fuse_daemon import touch_sandbox_fuse
                touch_sandbox_fuse(self._fuse_mount_dir)

            # H5 fail-closed：网络隔离不可用 ⇒ 拒绝执行（与 _execute_with_bwrap 同口径）
            if NetworkIsolationManager.get_netns_prefix() is None:
                return ExecResult(
                    stdout="", stderr=_NETNS_UNAVAILABLE_MSG,
                    exit_code=1, sandbox_id=sandbox_id
                )

            script_path = f"/tmp/sandbox_bash_{sandbox_id}.sh"
            os.makedirs(os.path.dirname(script_path), exist_ok=True)
            with open(script_path, "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\nset -e\n" + bash_command)
            os.chmod(script_path, 0o755)

            bwrap_cmd = self._build_bwrap_bash_command(script_path, timeout, cwd)

            result = subprocess.run(
                bwrap_cmd, capture_output=True, text=True, timeout=timeout,
                env=_BWRAP_MIN_ENV,
            )

            return self._make_result(
                stdout=result.stdout, stderr=result.stderr,
                returncode=result.returncode, sandbox_id=sandbox_id
            )
        except subprocess.TimeoutExpired:
            return ExecResult(
                stdout="", stderr="执行超时", exit_code=124,
                timed_out=True, sandbox_id=sandbox_id
            )
        except Exception as e:
            return ExecResult(
                stdout="", stderr=f"Error: {e}", exit_code=1,
                sandbox_id=sandbox_id
            )
        finally:
            _global_concurrency_limiter.release(sandbox_id)

    def _get_fuse_root_dir(self) -> str:
        """FUSE 挂载根目录（sandbox 专属优先，否则全局）"""
        if hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
            return self._fuse_mount_dir
        return settings.FUSE_MOUNT_DIR

    def _get_fuse_bind_source(self) -> str:
        """获取沙箱 /workspace 的 bind mount 源路径（即 VFS /workspace）

        VFS 根是 /（= COS feclaw/agents/<hash>/），/workspace 只是根下的普通
        一级目录。因此 bind 源必须是 FUSE 里的 workspace 子目录，而不是 FUSE
        根 —— 绑根会把 /workspace 变成 FUSE 根（里面再套一层 workspace/）。
        """
        # 优先使用 sandbox 专属 FUSE（其根下包含 workspace/ agent/ config/ public/）
        if hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
            if self.agent_hash:
                return os.path.join(self._fuse_mount_dir, "workspace")
            safe_uid = re.sub(r'[^a-zA-Z0-9\-_]', '_', str(self.user_id))
            return os.path.join(self._fuse_mount_dir, "user_workspaces", safe_uid, "workspace")
        # 回退：使用全局 FUSE（带了完整路径）
        if self.agent_hash:
            if not re.match(r'^[a-f0-9\-]+$', self.agent_hash):
                logger.error(f"Invalid agent_hash: {self.agent_hash}")
                # 无法给出安全的 workspace 路径：返回空串（绝不返回 FUSE 根，
                # 那会引入 workspace/workspace 双层嵌套），由调用方按不可用处理
                return ""
            return f"{settings.FUSE_MOUNT_DIR}/agents/{self.agent_hash}/workspace"
        else:
            safe_uid = re.sub(r'[^a-zA-Z0-9\-_]', '_', str(self.user_id))
            return f"{settings.FUSE_MOUNT_DIR}/user_workspaces/{safe_uid}/workspace"

    def _is_fuse_ready(self) -> bool:
        """检查 FUSE 是否实际已挂载且可用（检查 FUSE 根的关键子目录是否存在）"""
        if not settings.FUSE_ENABLED:
            return False
        if not _check_fuse_cached():
            return False
        try:
            root = self._get_fuse_root_dir()
            if os.path.isdir(root):
                items = os.listdir(root)
                if any(d in items for d in ("agents", "config", "public", "user_workspaces", "workspace")):
                    return True
        except Exception:
            pass
        return False

    def _ensure_sandbox_fuse(self):
        """为当前 sandbox 创建专属 FUSE 实例（懒加载）"""
        if not (settings.FUSE_ENABLED and _check_fuse_cached()):
            return
        if hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
            return
        sandbox_id = uuid.uuid4().hex[:8]
        self._fuse_mount_dir = f"/tmp/feclaw-sandbox-{sandbox_id}"
        os.makedirs(self._fuse_mount_dir, exist_ok=True)

        from services.vfs_fuse_daemon import start_fuse_background as _start_fuse
        self._fuse_thread = _start_fuse(
            self.vfs, self._fuse_mount_dir, 60,
            cos_prefix="feclaw/", agent_hash=self.agent_hash
        )
        for _ in range(20):
            if os.path.isdir(self._fuse_mount_dir):
                break
            time.sleep(0.05)
        else:
            logger.warning(f"FUSE mount directory {self._fuse_mount_dir} not ready after 1s")

        # 注册到全局注册表
        from services.vfs_fuse_daemon import register_sandbox_fuse
        register_sandbox_fuse(self._fuse_mount_dir, agent_hash=self.agent_hash)

        logger.info(f"Sandbox FUSE mounted at {self._fuse_mount_dir} "
                    f"(agent_hash={self.agent_hash})")

    def _cleanup_sandbox_fuse(self):
        """清理 sandbox 专属 FUSE"""
        if hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
            from services.vfs_fuse_daemon import unmount_fuse
            unmount_fuse(self._fuse_mount_dir)
            try:
                os.rmdir(self._fuse_mount_dir)
            except OSError:
                pass
            logger.info(f"Sandbox FUSE cleaned up: {self._fuse_mount_dir}")
            self._fuse_mount_dir = None

    def cleanup(self):
        """清理 sandbox 资源（FUSE unmount 等）"""
        self._cleanup_sandbox_fuse()

    def __del__(self):
        """安全网：确保 FUSE 被清理"""
        try:
            self._cleanup_sandbox_fuse()
        except Exception:
            pass

    def _build_bwrap_bash_command(self, script_path: str, timeout: int,
                                 cwd: str = None) -> List[str]:
        """构建用于执行 bash 脚本的 bubblewrap 命令（含 netns + seccomp enforcer）"""
        opts = self._build_bwrap_base_opts(script_path)
        if cwd:
            opts = opts + ["--chdir", cwd]

        # 入口：env -i（clearenv 白名单）→ /seccomp-enforcer → exec bash
        entry = ["/usr/bin/env", "-i", *self._build_sandbox_env(),
                 "/seccomp-enforcer", "/bin/bash", script_path]

        # H5：网络隔离可用时才拼 helper 前缀；否则返回空前缀（调用方在
        # _exec_bash_via_sandbox 已 fail-closed 拒绝，这里不会被执行）。
        _netns = NetworkIsolationManager.get_netns_prefix()
        if _netns is None:
            # FIX-E（复审残余）：把「调用方已 fail-closed」这一约定变成强制 ——
            # builder 自身在 netns 缺失时直接 raise，防第四个调用点静默退回宿主网络。
            raise RuntimeError(
                "Sandbox network isolation unavailable (netns/helper missing); refusing to build command"
            )
        return _netns + opts + entry

    # ========================================================================
    # 友好错误转译
    # ========================================================================

    def _make_result(self, stdout: str, stderr: str, returncode: int,
                     sandbox_id: str, timed_out: bool = False) -> ExecResult:
        """构建 ExecResult，含信号转译为友好中文提示

        Q21/M13：输出无上限会被 JSON 序列化塞进 LLM 上下文并撑爆内存 —— 这里在
        结果边界截断到 _MAX_OUTPUT_CHARS（单流 1MB）。注意这只封住了「结果进入
        上下文/序列化」这一层；「子进程向管道持续写入把父进程内存写爆」的完整
        流式封顶需要把 capture_output 改为临时文件 + 限量读取（见报告残余项）。
        """
        stdout = (stdout or "")[:_MAX_OUTPUT_CHARS]
        stderr = (stderr or "")[:_MAX_OUTPUT_CHARS]
        if returncode == 0:
            return ExecResult(
                stdout=stdout, stderr=stderr, exit_code=0,
                timed_out=timed_out, sandbox_id=sandbox_id
            )

        # 推断信号
        if returncode < 0:
            sig = -returncode
        elif returncode > 128:
            sig = returncode - 128
        else:
            # 正常非零退出
            return ExecResult(
                stdout=stdout, stderr=stderr, exit_code=returncode,
                timed_out=timed_out, sandbox_id=sandbox_id
            )

        if sig == _SIGSYS_NO:  # 31 — seccomp 拦截（Linux；常量见文件头 _SIGSYS_NO）
            friendly = (
                "Security sandbox blocked: code attempted a syscall outside the allowed set.\n"
                "Note: the sandbox isolates the filesystem namespace and enforces resource "
                "limits, but does not guarantee network isolation on this host.\n"
                "Please remove the offending operation and try again."
            )
            return ExecResult(
                stdout=stdout, stderr=friendly, exit_code=returncode,
                timed_out=False, sandbox_id=sandbox_id
            )

        if sig == signal.SIGKILL:  # 9 — OOM/超时强制杀死
            return ExecResult(
                stdout=stdout,
                stderr="Execution killed (memory limit exceeded or timeout)",
                exit_code=returncode, timed_out=True, sandbox_id=sandbox_id
            )

        if sig == signal.SIGXCPU:  # 24 — CPU 时间超限
            return ExecResult(
                stdout=stdout,
                stderr="Execution killed (CPU time limit exceeded)",
                exit_code=returncode, timed_out=True, sandbox_id=sandbox_id
            )

        if sig == signal.SIGSEGV:  # 11 — 段错误
            return ExecResult(
                stdout=stdout,
                stderr="Execution crashed (segmentation fault)\n"
                       "This may be caused by invalid memory access in native extensions.",
                exit_code=returncode, timed_out=False, sandbox_id=sandbox_id
            )

        # 其他信号
        return ExecResult(
            stdout=stdout,
            stderr=f"Execution terminated by signal {sig}",
            exit_code=returncode, timed_out=False, sandbox_id=sandbox_id
        )

    # ========================================================================
    # 执行引擎
    # ========================================================================

    def _execute_with_sandbox(self, code: str, timeout: int,
                              sandbox_id: str, cwd: str = None) -> ExecResult:
        """bwrap 沙箱执行（Q19/C1：fail-closed，绝不回退到无隔离 subprocess）。

        审计 C1：原实现会在 bwrap 内进程非 0 退出时，把**同一份代码**用
        `_execute_with_subprocess_safe`（无 namespace / 无 bind-mount 白名单，
        以服务账号看到整台主机）重跑一遍 —— 任何抛异常或非 0 退出的脚本都会
        自动触发，构成主机 RCE。修复后：非 0 就是非 0，如实返回；bwrap 不可用
        时直接拒绝执行。
        """
        if not self._bwrap_available:
            return ExecResult(
                stdout="",
                stderr=("Error: sandbox unavailable (bwrap not found on host); "
                        "execution refused for safety"),
                exit_code=1,
                sandbox_id=sandbox_id,
            )

        result = self._execute_with_bwrap(code, timeout, sandbox_id, cwd)
        if result.exit_code == 0:
            return result
        # bwrap 内进程非 0 退出 —— 只记录，**不重跑**（fail-closed）
        if "bwrap" in (result.stderr or "").lower():
            logger.warning(f"[Sandbox] bwrap failed (no fallback): {result.stderr[:200]}")
        return result

    def _execute_with_bwrap(self, code: str, timeout: int,
                            sandbox_id: str, cwd: str = None) -> ExecResult:
        """通过 bubblewrap 安全执行（H5 fail-closed：无网络隔离即拒绝）"""
        # H5：网络隔离（netns + helper）不可用 ⇒ 拒绝执行，绝不退回宿主网络
        if NetworkIsolationManager.get_netns_prefix() is None:
            return ExecResult(
                stdout="", stderr=_NETNS_UNAVAILABLE_MSG,
                exit_code=1, sandbox_id=sandbox_id
            )
        try:
            # 写入临时脚本
            script_path = f"/tmp/sandbox_exec_{sandbox_id}.py"
            os.makedirs(os.path.dirname(script_path), exist_ok=True)
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(code)
            # 注入脚本含 sandbox token（可调用 VFS API），不能给宿主其它用户读
            _restrict_script_permissions(script_path)

            # 构建 bwrap 命令
            bwrap_cmd = self._build_bwrap_command(script_path, timeout, cwd)

            # 执行（helper 负责 netns + rlimits，seccomp 由 Python bootstrap 安装）
            # H6/N11：bwrap 自身（PID 1）只继承最小环境，不透传服务端密钥
            result = subprocess.run(
                bwrap_cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=_BWRAP_MIN_ENV,
            )

            return self._make_result(
                stdout=result.stdout, stderr=result.stderr,
                returncode=result.returncode, sandbox_id=sandbox_id
            )

        except subprocess.TimeoutExpired:
            return ExecResult(
                stdout="", stderr="执行超时",
                exit_code=124, timed_out=True, sandbox_id=sandbox_id
            )
        except FileNotFoundError:
            return ExecResult(
                stdout="", stderr="Error: bwrap 执行失败",
                exit_code=1, sandbox_id=sandbox_id
            )

    # seccomp BPF 文件（供 bwrap 内的 /seccomp-enforcer 读取）
    BWRAP_BPF_PATH = "/tmp/seccomp_bpf.bin"
    SECCOMP_ENFORCER_PATH = "/usr/local/libexec/feclaw/seccomp-enforcer"

    def _init_seccomp_bpf_file(self):
        """确保 seccomp BPF 文件存在且与当前白名单一致（内容变了原子替换）。"""
        if not _SECCOMP_BPF:
            return
        try:
            with open(self.BWRAP_BPF_PATH, "rb") as f:
                if f.read() == _SECCOMP_BPF:
                    return
        except OSError:
            pass
        os.makedirs(os.path.dirname(self.BWRAP_BPF_PATH), exist_ok=True)
        tmp = f"{self.BWRAP_BPF_PATH}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(_SECCOMP_BPF)
        os.replace(tmp, self.BWRAP_BPF_PATH)

    # ========================================================================
    # bubblewrap 命令构建
    # ========================================================================

    def _build_bwrap_base_opts(self, script_path: str) -> List[str]:
        """构建 bwrap 公共挂载选项（两个沙箱执行路径共享）"""
        FECLAW_VENV = settings.FECLAW_VENV_PATH

        # Python stdlib 路径: 从 venv 解析
        _venv_python = os.path.join(FECLAW_VENV, "bin", "python3")
        if os.path.exists(_venv_python):
            real_python = os.path.realpath(_venv_python)
            _py_ver = os.path.basename(real_python).replace("python", "", 1)
            _py_lib = os.path.join(FECLAW_VENV, "lib", f"python{_py_ver}")
        else:
            # fallback: 系统 python
            python_bin = os.path.realpath(shutil.which("python3") or "/usr/local/bin/python3.12")
            real_python_dir = os.path.dirname(python_bin)
            _py_ver = os.path.basename(python_bin).replace("python", "", 1)
            _py_lib = os.path.join(os.path.dirname(real_python_dir), "lib", f"python{_py_ver}")

        # 收集需显式挂载的 Python 路径，覆盖符号链 + 二进制目录 + stdlib
        _py_mounts = set()
        if os.path.exists(FECLAW_VENV):
            _py_mounts.add(FECLAW_VENV)  # /home/ubuntu/FeClaw/venv → /venv
        else:
            # fallback: 老式路径绑定
            python_bin_fb = os.path.realpath(shutil.which("python3") or "/usr/local/bin/python3.12")
            real_python_dir_fb = os.path.dirname(python_bin_fb)
            _py_mounts.add(real_python_dir_fb)
            _py_mounts.add(_py_lib)
            _py_mounts.add(os.path.dirname(_py_lib))

        opts = [
            # 2026-12-06 红队：显式 unshare-user。bwrap 以非 root 运行时默认会建
            # userns，但以 root 运行时**不会**——那样沙箱内就是宿主 root + 全部
            # capability（实测 CapEff=000001ffffffffff，可 mount、可 setrlimit
            # 解除全部资源限制）。显式声明后与运行身份无关，始终进 userns。
            # 配套：main.py 默认拒绝 root 启动（FECLAW_ALLOW_ROOT=1 才放行）。
            "bwrap", "--unshare-user",
            "--unshare-pid", "--unshare-ipc", "--unshare-uts",
            "--unshare-cgroup", "--die-with-parent",
            # Q20/H6：清空继承自服务端的全部环境变量（含 JWT_SECRET / DB 口令 / API Key）。
            # 注意：--clearenv 需要 bwrap ≥0.5，本机 0.4.0 不支持 —— 改由
            # `_build_bwrap_command` 用 `env -i` 前缀实现等价 clearenv（见 _build_sandbox_env）。
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            # 系统二进制（标准路径，非递归 bind-mount 覆盖不到子挂载点如 /usr/local）
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/bin", "/bin",
            "--ro-bind", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64",
            # Python venv（覆盖系统 py3.8）
            *(["--ro-bind", FECLAW_VENV, "/venv"] if os.path.exists(FECLAW_VENV) else
              [mnt for p in _py_mounts if os.path.exists(p) for mnt in ("--ro-bind-try", p, p)]),
            # 符号链解析
            "--ro-bind-try", "/etc/alternatives", "/etc/alternatives",
            # 动态链接器
            "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
            # HTTPS 证书
            "--ro-bind-try", "/etc/ssl", "/etc/ssl",
            # 时区信息
            "--ro-bind-try", "/etc/localtime", "/etc/localtime",
            "--ro-bind-try", "/usr/share/zoneinfo", "/usr/share/zoneinfo",
        ]

        # /etc/resolv.conf 和 /etc/hosts — 若存在则绑定
        for etc_path in ["/etc/resolv.conf", "/etc/hosts"]:
            if os.path.exists(etc_path):
                opts += ["--ro-bind", etc_path, etc_path]

        # site-packages 绑定（非 venv 时走老路径，venv 时自动包含）
        if not os.path.exists(FECLAW_VENV):
            _site_pkgs = next(
                (p for p in __import__("sys").path if "site-packages" in p),
                os.path.join(_py_lib, "site-packages"),
            )
            for extra_path in [
                _site_pkgs,
                os.path.dirname(_site_pkgs),
                os.path.dirname(shutil.which("python3") or "/usr/local/bin/python3.12"),
            ]:
                if extra_path and os.path.exists(extra_path):
                    opts += ["--ro-bind-try", extra_path, extra_path]

        # 检查全局 FUSE 是否可用（独立于 per-agent workspace）
        _global_fuse_ok = settings.FUSE_ENABLED and _check_fuse_cached()

        if self._is_fuse_ready():
            self._ensure_sandbox_fuse()
            bind_src = self._get_fuse_bind_source()
            # bind 源是 FUSE 里的 workspace 子目录（不是 FUSE 根）；sandbox 专属
            # FUSE 刚启动时挂载可能尚未完成，短暂等待 workspace 条目出现
            for _ in range(10):
                if bind_src and os.path.isdir(bind_src):
                    break
                time.sleep(0.05)
            if bind_src and os.path.isdir(bind_src):
                opts += ["--bind", bind_src, "/workspace"]
                # FECLAW_USE_FUSE 改由 _build_sandbox_env() 统一注入（env -i 白名单）
            else:
                logger.warning(
                    f"[Sandbox] FUSE 工作区目录不可用（{bind_src!r}），回退 UDS 绑定"
                )
                opts += _vfs_uds_bind_opts()
        else:
            # 非 FUSE 模式：把同进程 VFS UDS listener 的 socket bind 进沙箱。
            # 沙箱内 seccomp 只放行 AF_UNIX；bootstrap 的 httpx 走 UDS。
            opts += _vfs_uds_bind_opts()

        # /public 只读挂载（独立于 workspace，只要全局 FUSE 存活即可）
        if _global_fuse_ok:
            public_src = f"{settings.FUSE_MOUNT_DIR}/public"
            if os.path.isdir(public_src):
                opts += ["--ro-bind", public_src, "/public"]

        # seccomp 强制执行器 + BPF 白名单（绑进沙箱，/seccomp-enforcer 读取）
        enforcer_path = self.SECCOMP_ENFORCER_PATH
        if os.path.exists(enforcer_path):
            opts += [
                "--ro-bind", enforcer_path, "/seccomp-enforcer",
                "--ro-bind", self.BWRAP_BPF_PATH, "/seccomp.bpf",
            ]

        # 环境变量不再由 --setenv 注入 —— 由 _build_bwrap_command 的 `env -i` 前缀统一处理
        opts += [
            "--bind", script_path, script_path,  # 覆写 --tmpfs /tmp
        ]

        return opts

    def _build_sandbox_env(self) -> List[str]:
        """构建沙箱环境变量白名单（`env -i KEY=VAL ...` 形式，等价于 clearenv）。

        Q20/H6：沙箱**绝不继承**服务端 os.environ —— 这里只注入运行必需的最小变量，
        JWT_SECRET / DATABASE_URL / 各家 API Key 等一律不透传。
        """
        host_path = os.environ.get("PATH", "/usr/bin:/bin")
        FECLAW_VENV = settings.FECLAW_VENV_PATH
        venv_path = "/venv/bin:" if os.path.exists(FECLAW_VENV) else ""
        envs = [
            f"PATH={venv_path}{host_path}",
            "HOME=/tmp",
            "PYTHONDONTWRITEBYTECODE=1",
            "PYTHONWARNINGS=ignore",
            "LANG=C.UTF-8",
            "LC_ALL=C.UTF-8",
            # Q25: BLAS 默认按 CPU 核数开线程，每线程都占地址空间；小任务单线程更快也更省
            "OPENBLAS_NUM_THREADS=1",
            "OMP_NUM_THREADS=1",
            "MKL_NUM_THREADS=1",
        ]
        if self._is_fuse_ready():
            envs.append("FECLAW_USE_FUSE=1")
        return envs

    def _build_bwrap_command(self, script_path: str, timeout: int,
                            cwd: str = None) -> List[str]:
        """构建 bubblewrap 隔离命令（含 netns 网络隔离 + seccomp enforcer）"""
        FECLAW_VENV = settings.FECLAW_VENV_PATH
        python_bin = "/venv/bin/python3" if os.path.exists(FECLAW_VENV) else \
            os.path.realpath(shutil.which("python3") or "/usr/local/bin/python3.12")
        opts = self._build_bwrap_base_opts(script_path)
        if cwd:
            # Q25: 让沙箱内工作目录 = 调用方 cwd（bash_tools 传 /workspace）
            opts = opts + ["--chdir", cwd]

        # 入口：env -i（clearenv 白名单）→ /seccomp-enforcer → exec python
        entry = ["/usr/bin/env", "-i", *self._build_sandbox_env(),
                 "/seccomp-enforcer", python_bin, script_path]

        # H5：网络隔离可用时才拼 helper 前缀；否则返回空前缀（调用方在
        # _execute_with_bwrap / start_background 已 fail-closed 拒绝）。
        _netns = NetworkIsolationManager.get_netns_prefix()
        if _netns is None:
            # FIX-E（复审残余）：把「调用方已 fail-closed」这一约定变成强制 ——
            # builder 自身在 netns 缺失时直接 raise，防第四个调用点静默退回宿主网络。
            raise RuntimeError(
                "Sandbox network isolation unavailable (netns/helper missing); refusing to build command"
            )
        return _netns + opts + entry

    # ========================================================================
    # 后台任务
    # ========================================================================

    def start_background(self, code: str, name: str = None,
                         port: int = None) -> str:
        """后台任务（长期运行，不受 12h 限制但受 max_concurrent 限制）

        Q20/H4：后台执行必须与前台同构 —— 走同一 bwrap 沙箱（fail-closed）。
        此前用 `subprocess.Popen(["python3", ...])` 完全绕过 bwrap，无 namespace /
        无 bind-mount 白名单，等于以服务账号裸跑主机。修复后：
          - bwrap 不可用 → 拒绝启动（返回错误串）；
          - 命令与前台 `_build_bwrap_command` 完全一致（env -i 白名单 + netns 前缀）。
        """
        task_id = uuid.uuid4().hex[:12]
        if not name:
            name = f"python_task_{task_id}"

        # 检查并发限制
        if not _global_concurrency_limiter.acquire(task_id):
            return f"Error: 沙箱并发已满"

        # Q20/H4 fail-closed：无 bwrap 时绝不回退到无隔离 subprocess
        if not self._bwrap_available:
            _global_concurrency_limiter.release(task_id)
            return "Error: 沙箱不可用（bwrap 未安装），后台任务拒绝执行"

        # H5 fail-closed：网络隔离（netns + helper）不可用 ⇒ 拒绝执行
        if NetworkIsolationManager.get_netns_prefix() is None:
            _global_concurrency_limiter.release(task_id)
            return _NETNS_UNAVAILABLE_MSG

        sandbox_token = None
        try:
            # 与前台 exec_code 同构：确保 FUSE、注册 token、构建注入代码
            self._ensure_sandbox_fuse()
            sandbox_token = register_sandbox_token(self.agent_hash or "")
            if self._is_fuse_ready():
                full_code = SECCOMP_SETUP_CODE_SHORT + "\n\n# === Background Task ===\n" + code
            else:
                bootstrap = VFSBootstrap.build(
                    user_id=self.user_id,
                    agent_hash=self.agent_hash,
                    max_file_size=settings.SANDBOX_MAX_FILE_SIZE,
                    sandbox_token=sandbox_token,
                    vfs_uds_path=_vfs_uds_path_for_bootstrap(),
                )
                full_code = bootstrap + "\n\n" + SECCOMP_SETUP_CODE_SHORT + "\n\n# === Background Task ===\n" + code

            script_path = f"/tmp/sandbox_bg_{task_id}.py"
            os.makedirs(os.path.dirname(script_path), exist_ok=True)
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(full_code)
            # 注入脚本含 sandbox token（可调用 VFS API），不能给宿主其它用户读
            _restrict_script_permissions(script_path)

            # Q20/H4：与前台同构 —— 走 bwrap（含 env -i 白名单 + netns 前缀）
            bwrap_cmd = self._build_bwrap_command(script_path, None)
            # H6/N11：bwrap 自身（PID 1）只继承最小环境，不透传服务端密钥
            process = subprocess.Popen(
                bwrap_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=_BWRAP_MIN_ENV,
            )

            task = BackgroundTask(id=task_id, name=name, process=process, port=port, sandbox_token=sandbox_token)
            # T07：登记受管理进程（归属当前 run），取消父任务时可确认终止。
            try:
                task._managed_handle = register_managed_process(
                    process, label=f"background:{task_id}")
            except Exception as _me:  # 登记失败不得阻断启动
                task._managed_handle = ""
                logger.warning("[Sandbox] managed process register failed: %s", _me)

            # 启动输出读取线程
            def _read_output(stream, buffer, prefix=""):
                try:
                    for line in stream:
                        buffer.append(f"{prefix}{line.rstrip()}")
                except Exception:
                    pass

            threading.Thread(
                target=_read_output, args=(process.stdout, task.output_buffer),
                daemon=True
            ).start()
            threading.Thread(
                target=_read_output, args=(process.stderr, task.output_buffer, "[stderr] "),
                daemon=True
            ).start()

            # Q21/M14：任务**自然结束**（进程退出）时释放并发槽 + 注销 token。
            # 原实现只在 stop_background 里释放 —— 任务自然结束后槽位永久泄漏，
            # 5 个槽位被耗尽即平台级 DoS。reaper 只在任务仍被追踪时动手。
            # B3: _reap_background → _release_background_slot → concurrency.py
            # DELETE SandboxToken（SessionLocal 写），需携带调用方 context。
            threading.Thread(
                target=contextvars.copy_context().run,
                args=(self._reap_background, task_id, process),
                daemon=True,
            ).start()

            self._background_tasks[task_id] = task
            logger.info(f"[Sandbox] Started background task {task_id}: {name}")
            return task_id
        except Exception as e:
            _global_concurrency_limiter.release(task_id)
            if sandbox_token:
                unregister_sandbox_token(sandbox_token)
            logger.error(f"[Sandbox] Failed to start background task {task_id}: {e}")
            return f"Error: 后台任务启动失败: {e}"

    def _reap_background(self, task_id: str, process) -> None:
        """后台任务自然退出时的清理（N10：与 stop_background 共用幂等释放）。"""
        try:
            process.wait()
        except Exception:
            pass
        t = self._background_tasks.get(task_id)
        if t is not None and t.process is process:
            t.status = "exited"
            _managed_processes.unregister_process(process)
            self._release_background_slot(task_id, t)
            logger.info(f"[Sandbox] Background task {task_id} exited, slot released")

    def _release_background_slot(self, task_id: str, task) -> None:
        """幂等释放后台任务槽位 + 注销 token（N10）。

        reaper 与 stop_background 并发时，两者都可能走到释放路径。旧的
        `already_exited = poll()` 快照 + 条件释放存在竞态：reaper 在 poll()
        之后、释放之前释放，会导致同一槽被 DECR 两次（Redis 计数漂移，
        acquire 可放行超过 SANDBOX_MAX_CONCURRENT）；反之 stop_background
        见 poll() 已退出而不释放、reaper 又因任务已 del 而跳过，则槽位永久
        泄漏。这里用 per-task 锁 + released 标志把释放收敛为「恰好一次」。
        """
        with task._release_lock:
            if task.released:
                return
            task.released = True
            token = task.sandbox_token
            task.sandbox_token = ""
        _global_concurrency_limiter.release(task_id)
        if token:
            unregister_sandbox_token(token)

    def stop_background(self, task_id: str) -> bool:
        """停止后台任务（N10：释放走幂等 _release_background_slot，绝不重复/泄漏）"""
        task = self._background_tasks.get(task_id)
        if not task:
            return False

        try:
            if task.process.poll() is None:
                task.process.terminate()
                try:
                    task.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    task.process.kill()
                    task.process.wait()

            del self._background_tasks[task_id]
            _managed_processes.unregister_process(task.process)
            self._release_background_slot(task_id, task)
            logger.info(f"[Sandbox] Stopped background task {task_id}")
            return True
        except Exception as e:
            logger.error(f"[Sandbox] Failed to stop task {task_id}: {e}")
            return False

    def list_background_tasks(self) -> List[dict]:
        """列出所有后台任务"""
        result = []
        for t in self._background_tasks.values():
            poll_result = t.process.poll()
            result.append({
                "task_id": t.id,
                "name": t.name,
                "running": poll_result is None,
                "exit_code": poll_result if poll_result is not None else None,
                "port": t.port,
            })
        return result

    def get_task_output(self, task_id: str, lines: int = 50) -> str:
        """获取后台任务输出"""
        task = self._background_tasks.get(task_id)
        if not task:
            return f"Error: Task {task_id} not found"
        buffer_lines = list(task.output_buffer)
        return "\n".join(buffer_lines[-lines:])

    # ========================================================================
    # 文件锁检查
    # ========================================================================

    def _check_file_locks(self, refs: Set[str], owner: str,
                          lock_behavior: str) -> List[str]:
        """检查文件冲突锁，返回被锁定的文件列表"""
        locked = []
        acquired = []  # 追踪已成功获取的锁，用于失败时回滚
        for ref in refs:
            success = self._file_lock_manager.acquire_write(
                self.user_id, ref, owner, timeout=30.0
            )
            if not success and lock_behavior == "wait_3s":
                # 等待最多 3 秒
                for _ in range(30):
                    time.sleep(0.1)
                    if self._file_lock_manager.acquire_write(
                        self.user_id, ref, owner, timeout=30.0
                    ):
                        success = True
                        break

            if success:
                acquired.append(ref)
            else:
                locked.append(ref)
                # 回滚所有已获取的锁
                for acq in acquired:
                    self._file_lock_manager.release(self.user_id, acq, owner)
                acquired.clear()  # 避免 _release_file_locks 重复释放
                return locked  # 提前返回，不继续拿了
        
        return []  # 全部成功，返回空列表

    def _release_file_locks(self, locked_refs: Set[str], owner: str):
        """释放之前获取的所有文件锁"""
        for ref in locked_refs:
            try:
                self._file_lock_manager.release(self.user_id, ref, owner)
            except Exception:
                pass

    # ========================================================================
    # VFS 内部 API 处理方法（供子进程 httpx 调用）
    # ========================================================================

    def handle_vfs_api(self, endpoint: str, params: dict = None,
                       data: dict = None) -> dict:
        """处理子进程通过 HTTP 发来的 VFS 操作请求"""
        if params is None:
            params = {}
        if data is None:
            data = {}

        # 解析路径
        path = params.get("path") or data.get("path", "")

        try:
            if endpoint == "/api/sandbox/vfs/file":
                return self._vfs_file_handler(path, params, data)
            elif endpoint == "/api/sandbox/vfs/listdir":
                return self._vfs_listdir_handler(path)
            elif endpoint == "/api/sandbox/vfs/stat":
                return self._vfs_stat_handler(path)
            elif endpoint == "/api/sandbox/vfs/mkdir":
                return self._vfs_mkdir_handler(path, data)
            elif endpoint == "/api/sandbox/vfs/dir":
                return self._vfs_dir_handler(path, params)
            elif endpoint == "/api/sandbox/vfs/rename":
                return self._vfs_rename_handler(data.get("src", ""), data.get("dst", ""))
            else:
                return {"error": f"Unknown endpoint: {endpoint}"}
        except Exception as e:
            return {"error": str(e)}

    def _vfs_file_handler(self, path: str, params: dict, data: dict) -> dict:
        """处理文件读写请求（内部 API）"""
        mode = data.get("mode", "read")
        cos_key, err = self.vfs._resolve_path(path)
        if err:
            return {"error": err}

        if mode == "upload" and "content" in data:
            if is_tool_log_cos_key(cos_key):
                return {"error": "/workspace/.logs/ is a read-only system directory"}
            # Q20/H20：内部 VFS 写接口必须与 virtual_filesystem 一样尊重 /public 只读
            if getattr(self.vfs, "_is_public_path", lambda _k: False)(cos_key):
                return {"error": "/public/ is a read-only directory"}
            content = base64.b64decode(data["content"])
            self.vfs.storage.put_object(cos_key, content)
            self.meta_cache.invalidate_dir(
                cos_key.rsplit("/", 1)[0] if "/" in cos_key else ""
            )
            return {"ok": True}

        # 读取
        # 检查缓存
        cache_key = cos_key
        cached = self.mem_cache.get(cache_key)
        if cached is not None:
            return {"exists": True, "content": base64.b64encode(cached).decode(), "cached": True}

        content = self.vfs.storage.get_file_content(cos_key)
        if content is not None:
            # 写入缓存
            self.mem_cache.put(cache_key, content)
            self.disk_cache.put(cache_key, content)
            return {"exists": True, "content": base64.b64encode(content).decode(), "cached": False}
        return {"exists": False}

    def _vfs_listdir_handler(self, path: str) -> dict:
        """处理目录列表请求"""
        # 检查元数据缓存
        cached = self.meta_cache.get_dir(path)
        if cached is not None:
            return {"entries": [e.name for e in cached if not e.is_hidden]}

        cos_prefix, err = self.vfs._resolve_to_dir_prefix(path)
        if err:
            return {"error": err}

        entries = self.vfs._parse_dir_contents(cos_prefix)
        self.meta_cache.set_dir(path, entries)
        return {"entries": [e.name for e in entries if not e.is_hidden]}

    def _vfs_stat_handler(self, path: str) -> dict:
        """处理 stat 请求"""
        cached = self.meta_cache.get_stat(path)
        if cached is not None:
            return cached

        cos_prefix = path.rstrip("/").rsplit("/", 1)[0] + "/" if "/" in path else self.vfs.base_path
        entries = self.vfs._parse_dir_contents(cos_prefix)
        name = path.rstrip("/").split("/")[-1]

        for e in entries:
            if e.name == name:
                result = {
                    "mode": 0o40755 if e.type == "directory" else 0o100644,
                    "inode": e.inode,
                    "nlink": e.nlink,
                    "size": e.size,
                    "mtime": e.mtime,
                    "is_dir": e.type == "directory",
                }
                self.meta_cache.set_stat(path, result)
                return result

        return {"error": "not found"}

    def _vfs_mkdir_handler(self, path: str, data: dict) -> dict:
        """处理 mkdir 请求"""
        parents = data.get("parents", False)
        cos_key, err = self.vfs._resolve_path(path)
        if err:
            return {"error": err}
        if is_tool_log_cos_key(cos_key):
            return {"error": "/workspace/.logs/ is a read-only system directory"}
        if getattr(self.vfs, "_is_public_path", lambda _k: False)(cos_key):
            return {"error": "/public/ is a read-only directory"}

        dir_key = cos_key.rstrip("/") + "/.directory"
        
        if parents:
            # 递归创建父目录
            parts = path.strip("/").split("/")
            for i in range(1, len(parts) + 1):
                partial = "/" + "/".join(parts[:i])
                partial_key, _ = self.vfs._resolve_path(partial)
                if partial_key:
                    partial_dir = partial_key.rstrip("/") + "/.directory"
                    try:
                        self.vfs.storage.put_object(partial_dir, b"")
                    except Exception:
                        pass
        else:
            self.vfs.storage.put_object(dir_key, b"")
            
        self.meta_cache.invalidate_dir(path.rsplit("/", 1)[0] if "/" in path else path)
        return {"ok": True}

    def _vfs_dir_handler(self, path: str, params: dict) -> dict:
        """处理目录删除请求"""
        recursive = params.get("recursive") == "true"
        cos_key, err = self.vfs._resolve_path(path)
        if err:
            return {"error": err}
        if is_tool_log_cos_key(cos_key):
            return {"error": "/workspace/.logs/ is a read-only system directory"}
        # Q20/H20：内部 VFS 删目录接口同样尊重 /public 只读
        if getattr(self.vfs, "_is_public_path", lambda _k: False)(cos_key):
            return {"error": "/public/ is a read-only directory"}

        if recursive:
            objects = self.vfs.storage.list_objects(cos_key.rstrip("/") + "/")
            if objects:
                for obj in objects:
                    self.vfs.storage.delete_file_by_key(obj["Key"])

        self.vfs.storage.delete_file_by_key(cos_key.rstrip("/") + "/.directory")
        self.meta_cache.invalidate_dir(path)
        return {"ok": True}

    def _vfs_rename_handler(self, src: str, dst: str) -> dict:
        """处理重命名请求"""
        src_key, err = self.vfs._resolve_path(src)
        if err:
            return {"error": err}
        dst_key, err = self.vfs._resolve_path(dst)
        if err:
            return {"error": err}
        if is_tool_log_cos_key(src_key) or is_tool_log_cos_key(dst_key):
            return {"error": "/workspace/.logs/ is a read-only system directory"}
        # Q20/H20：禁止把内容 rename 进 /public 只读空间
        if getattr(self.vfs, "_is_public_path", lambda _k: False)(dst_key):
            return {"error": "/public/ is a read-only directory"}
        # FIX-B/N3：src 侧同样校验 —— 否则 src=/public/x 会在 put 后
        # delete_file_by_key(src_key) 删掉共享公共文件（与 VFS mv() 两侧校验对齐）
        if getattr(self.vfs, "_is_public_path", lambda _k: False)(src_key):
            return {"error": "/public/ files cannot be moved"}

        content = self.vfs.storage.get_file_content(src_key)
        if content is not None:
            self.vfs.storage.put_object(dst_key, content)
            self.vfs.storage.delete_file_by_key(src_key)
            self.meta_cache.invalidate_all()
            return {"ok": True}
        return {"error": "source not found"}
