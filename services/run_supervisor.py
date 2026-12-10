r"""R5c — 单进程 RunSupervisor：执行归属从 SSE 生成器迁移到独立 task。

为什么要有它
------------
R5b 之后 ``accept_chat_request`` 已经能「先幂等预订、再返回响应」，但**执行权仍在
SSE 生成器里**（``WebChannelService.chat_stream`` 一边做下载/OCR/模型/工具，一边
yield 事件）。这让三件事不可能成立：

* 客户端断开 ⇒ 生成器被关闭 ⇒ 执行被取消（断连被当成取消）；
* 重连无法恢复：没有独立的执行者可以继续跑；
* run 账本没人 ``claim`` / ``finish`` —— ``client_request_id`` 会留下永远 queued 的
  孤儿 run（方案 §A.10 的硬约束）。

本模块把**执行权**收进 ``RunSupervisor``：accept 成功（run 已 commit）后由调用方
``start(run_id, factory=...)``；supervisor 先 ``claim_run``（lease/fencing/
expected_version），成功后才在**独立 asyncio task** 里驱动真正的工作流。SSE 只是
``subscribe(run_id)`` 的订阅者：断开 = 退订，不触碰 run task。

设计红线
--------
* **per-app，不用模块级全局**：实例挂在 ``Runtime.config["run_supervisor"]``
  （``attach_supervisor`` / ``get_supervisor``），路由从 ``app_runtime.get_runtime()``
  取；两个 app 同进程各有自己的 supervisor。
* **唯一真相是 DB 里的 agent_runs 行**：claim/finish 都走 ``ExecutionStore`` 的
  条件 UPDATE；本模块不维护第二套持久 run 状态。
* **不伪装终态**：只有生成器真的发出终止 ``done`` 才按其 outcome 写账本；崩溃、
  取消、关闭、缺失终止 DONE 一律 ``unknown``（``unknown`` 不自动重放）。
* **事件总线只做 in-process pub/sub**：不持久化逐 token 事件；首版恢复用
  ``run 状态 + 消息快照``（方案 §5.4 / §6 R5 #7），不承诺逐 token 重放。
* 缺省关闭：``FECLAW_RUNNER`` 未开启时路由完全不进入本模块，旧路径逐字不变。

R5d 补充（进程崩溃后的 running 孤儿）
-------------------------------------
* **心跳续租**：每个 run task 旁边跟一个续租 task，每 ``lease/3`` 秒把
  ``lease_until`` 推到未来，且**不推进 version**。没有它，启动回收/周期 reaper
  会把还活着的 run 收成 ``unknown``（误杀）。
* **启动回收**：新 supervisor 启动时扫 ``running`` 且 lease/心跳过期（或 owner 进程
  已确认不存在）的行 → ``unknown`` + ``finished_at`` + 释放 lease。**绝不伪装
  succeeded/failed/partial**（``unknown`` 不自动重放）。
* **周期 reaper**：``reaper_loop`` 低频扫同一批行；阈值 ``RUN_HEARTBEAT_STALE_SEC``
  默认 ``lease * 1.5``，间隔 ``RUN_REAPER_INTERVAL_SEC`` 默认 60s。回收只写
  ``unknown`` 终态（与 ``ExecutionStore.reclaim_orphaned_runs`` 同一条件 UPDATE）。
* **无进展回收（S-2）**：心跳只能证明进程活着，证明不了执行有进展。进程内卡死
  （例如等上游 HTTP/2 流槽位）时 lease 会一直新鲜，心跳 + ``exclude_owner`` 让
  reaper 永远不动手（实测 8 条 run 卡死 6–8 分钟、``finished_at=NULL``、
  ``lease_until`` 持续前进、reaper 零动作）。因此每条 session 记录
  ``last_progress_at``（收到任何 SSE 事件/工具 keepalive 时刷新），reaper 对
  「仍是 running 且超过 ``RUN_STALL_STALE_SEC``（默认 300s）没有进展」的**自己的**
  run 也回收为 ``unknown`` + ``stalled_no_progress``，并取消卡死的 task。
  非 running 状态（waiting_approval / cancel_requested）不按此判据处置，只重置
  时钟，避免误杀等待审批的 run。
* 本 supervisor 其他 owner 的 run 仍按 lease/进程存活回收（``exclude_owner``
  只排除自己的 owner，不排除自己的**无进展** run）。
* 不新增 HTTP 路由：回收是启动钩子 + 后台任务，不是取消/管理端点。

未验证层：MySQL 行锁/真并发、真实多 worker、真实 LLM 计费、Linux 沙箱 —— 本模块
只给「SQLite 条件 UPDATE + 单进程 asyncio」层证据，不宣称已验证。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, AsyncIterator, Callable, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

#: Runtime.config 里挂 supervisor 的键（runtime.config 是既有可变 dict 字段，
#: 不新增 Runtime 字段、不改 ContextVar/委托/中间件）。
SUPERVISOR_CONFIG_KEY = "run_supervisor"

#: 显式开关。缺省关闭 = 生产行为逐字不变。
RUNNER_FLAG_ENV = "FECLAW_RUNNER"

#: R5d：判定「running 但心跳已过期」的阈值（秒）。未配置 ⇒ ``lease * 1.5``
#: （默认略大于 lease：既不会误杀刚 claim 的活 run，也不会让孤儿多活太久）。
RUN_HEARTBEAT_STALE_ENV = "RUN_HEARTBEAT_STALE_SEC"

#: R5d：心跳续租间隔（秒）。未配置 ⇒ ``lease / 3``（一个 lease 窗口里至少续 3 次）。
RUN_HEARTBEAT_INTERVAL_ENV = "RUN_HEARTBEAT_INTERVAL_SEC"

#: R5d：周期回收任务的间隔（秒）。默认 60s 的低频任务（只扫 running 的过期行）。
RUN_REAPER_INTERVAL_ENV = "RUN_REAPER_INTERVAL_SEC"

#: S-2：无进展回收阈值（秒）。running 但超过该时长没有任何执行进展 ⇒ unknown。
RUN_STALL_STALE_ENV = "RUN_STALL_STALE_SEC"

_FLAG_TRUE = frozenset({"1", "true", "on", "yes", "enable", "enabled"})
_FLAG_FALSE = frozenset({"0", "false", "off", "no", "disable", "disabled"})

TERMINAL_OUTCOMES = frozenset({"succeeded", "failed", "cancelled", "partial", "unknown"})

#: R8b：``cancel_requested`` 只允许结清成这两个终态（规格 C3：取消请求 ≠ 已停止）。
_CANCEL_CLOSE_OUTCOMES = frozenset({"cancelled", "unknown"})

#: 已结束 run 的会话在进程内保留的上限（供重连/快照读取；超出按 FIFO 淘汰）。
_MAX_RETAINED_FINISHED = 256


# ══════════════════════════════════════════════════════════════════════════
# flag / 依赖解析
# ══════════════════════════════════════════════════════════════════════════


def runner_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """是否启用单进程 Runner（**缺省 False**）。

    优先级：环境变量 ``FECLAW_RUNNER`` 显式值 > ``settings.FECLAW_RUNNER`` 默认值。
    与 ``message_store_enabled`` / ``approval_gate_enabled`` 同一套 flag 纪律：
    缺省关闭，不靠手工改生产环境上线（§A.7 / §A.10）。
    """
    env = os.environ if environ is None else environ
    raw = (env.get(RUNNER_FLAG_ENV) or "").strip().lower()
    if raw in _FLAG_TRUE:
        return True
    if raw in _FLAG_FALSE:
        return False
    try:
        from config import settings

        return bool(getattr(settings, "FECLAW_RUNNER", False))
    except Exception:  # pragma: no cover - config 不可用时保守关闭
        return False


def _default_session_factory():
    """按 §A.7 用**模块级 ``SessionLocal`` 的当前绑定**开会话。

    绝不直接取 ``runtime.db.session_factory``：这样 ``tests/conftest.py::real_db``
    对模块级名字的 patch 仍然生效（与 ``routers.feclaw_chat._execution_store`` 同规则）。
    """
    from models import database as _database

    return _database.SessionLocal()


def _default_owner_id() -> str:
    """本进程执行者的 lease owner 标识（同一进程内唯一；多 worker 会不同）。"""
    return f"runner:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


# ══════════════════════════════════════════════════════════════════════════
# R5d：配置解析 / 进程存活判定（回收「owner 进程已不存在」的 running 行）
# ══════════════════════════════════════════════════════════════════════════

_OWNER_ID_RE = re.compile(
    r"^runner:(?P<host>[^:]+):(?P<pid>\d+):(?P<token>[^:]+)$"
)


def _config_float(name: str) -> Optional[float]:
    """读一个数值配置：环境变量同名优先，其次 ``settings``；缺失/非法返回 None。"""
    raw = (os.environ.get(name) or "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            logger.warning("[RunSupervisor] 忽略非法数值环境变量 %s=%r", name, raw)
    try:
        from config import settings

        value = getattr(settings, name, None)
    except Exception:  # pragma: no cover - config 不可用时按缺省
        return None
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pid_alive(pid: int) -> Optional[bool]:
    """进程是否仍存在（``None`` = 无法判定，调用方一律按「活着」保守处理）。

    只在「owner 的 hostname 与本进程相同」时才被调用（跨机器无法判定，交给 lease）。
    Windows 用 ``OpenProcess(SYNCHRONIZE) + WaitForSingleObject(0)`` 判断退出信号；
    绝不 ``os.kill(pid, 0)`` —— Windows 上那会真的调 ``TerminateProcess``。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = [
                ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32,
            ]
            kernel32.WaitForSingleObject.restype = ctypes.c_uint32
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.CloseHandle.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            SYNCHRONIZE = 0x00100000
            WAIT_OBJECT_0 = 0x00000000
            WAIT_TIMEOUT = 0x00000102
            ERROR_ACCESS_DENIED = 5
            ERROR_INVALID_PARAMETER = 87   # 无此 pid（进程已完全退出）
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not handle:
                error = ctypes.get_last_error()
                if error == ERROR_ACCESS_DENIED:
                    return True     # 存在但无权限（保守：当作活着）
                if error == ERROR_INVALID_PARAMETER:
                    return False    # 没有这个 pid ⇒ 进程已退出
                return None         # 其它错误按无法判定
            try:
                waited = kernel32.WaitForSingleObject(handle, 0)
            finally:
                kernel32.CloseHandle(handle)
            if waited == WAIT_OBJECT_0:
                return False   # 已退出（句柄有信号）
            if waited == WAIT_TIMEOUT:
                return True    # 仍存活
            return None
        except Exception:  # noqa: BLE001 - 判定失败不猜
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True            # 存在但无权限
    except OSError:
        return None
    return True


def owner_process_alive(owner: Optional[str]) -> Optional[bool]:
    """owner 进程是否仍存在；``None`` = 无法判定（旧格式 owner / 跨机器）。

    只认 ``runner:<host>:<pid>:<token>`` 形状（``_default_owner_id``）：host 不同 ⇒
    跨机器，本进程没有可靠依据，返回 ``None``（回收只按 lease 过期判定）；本进程
    pid ⇒ 必然活着；其余 pid 交给 :func:`_pid_alive`。
    """
    if not owner:
        return None
    match = _OWNER_ID_RE.match(str(owner).strip())
    if match is None:
        return None
    try:
        host_matches = (
            match.group("host").strip().lower()
            == socket.gethostname().strip().lower()
        )
    except Exception:  # pragma: no cover - gethostname 不可用时按无法判定
        return None
    if not host_matches:
        return None
    try:
        pid = int(match.group("pid"))
    except ValueError:  # pragma: no cover - 正则已限定数字
        return None
    if pid == os.getpid():
        return True
    return _pid_alive(pid)


# ══════════════════════════════════════════════════════════════════════════
# per-run 事件总线（in-process pub/sub，SSE 只订阅）
# ══════════════════════════════════════════════════════════════════════════


class RunEventBus:
    """一次 run 的事件总线：发布端（run task）与订阅端（SSE/WS）解耦。

    * 事件是已经序列化好的 SSE 字符串（与旧生成器逐字兼容，不新增/改名事件）；
    * ``publish`` / ``close`` 是**同步**的：取消/异常路径上也能可靠落事件，不会再
      因为「取消态里 await」而丢终止事件；
    * 订阅端从 ``after_seq`` 之后开始回放，``close`` 后把已发布事件发完即结束；
    * 客户端断开只是停止消费（退订），**不取消** run task —— 本类没有 cancel 入口。
    """

    def __init__(self, run_id: str):
        self.run_id = run_id
        self._events: List[str] = []
        self._closed = False
        self._wakeup = asyncio.Event()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def last_seq(self) -> int:
        """已发布事件的单调序号（1-based；0 = 还没有事件）。"""
        return len(self._events)

    @property
    def events(self) -> List[str]:
        return list(self._events)

    def publish(self, chunk: str) -> bool:
        """追加一条事件并唤醒订阅者（run 结束后拒绝新事件）。"""
        if self._closed or not chunk:
            return False
        self._events.append(chunk)
        self._wakeup.set()
        return True

    def close(self) -> None:
        self._closed = True
        self._wakeup.set()

    async def subscribe(self, after_seq: int = 0) -> AsyncIterator[Tuple[int, str]]:
        """从 ``after_seq`` 之后回放并持续产出 ``(seq, chunk)``，close 且排空后结束。"""
        index = max(0, min(int(after_seq or 0), len(self._events)))
        while True:
            if index < len(self._events):
                chunk = self._events[index]
                index += 1
                yield index, chunk
                continue
            if self._closed:
                return
            # 单事件循环内 clear 与 wait 之间没有 await ⇒ 不会丢唤醒。
            self._wakeup.clear()
            if index < len(self._events) or self._closed:
                continue
            await self._wakeup.wait()


# ══════════════════════════════════════════════════════════════════════════
# SSE 解析 / 构造（只复用既有 event: name / data: json 形状）
# ══════════════════════════════════════════════════════════════════════════

_EVENT_LINE_RE = re.compile(r"^event:\s*(\S+)\s*$")
_DATA_LINE_RE = re.compile(r"^data:\s?(.*)$")


def sse_event(event: str, payload: Mapping[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def parse_sse_chunk(chunk: str) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """从一条 SSE chunk 提取 ``(event, data)``；注释/心跳行返回 ``(None, None)``。"""
    if not isinstance(chunk, str) or not chunk:
        return None, None
    name: Optional[str] = None
    data_lines: List[str] = []
    for line in chunk.splitlines():
        match = _EVENT_LINE_RE.match(line)
        if match:
            name = match.group(1)
            continue
        match = _DATA_LINE_RE.match(line)
        if match:
            data_lines.append(match.group(1))
    if not data_lines:
        return name, None
    try:
        payload = json.loads("\n".join(data_lines))
    except (TypeError, ValueError):
        return name, None
    return name, payload if isinstance(payload, dict) else None


# ══════════════════════════════════════════════════════════════════════════
# 结果对象
# ══════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class StartResult:
    run_id: str
    started: bool
    reason: Optional[str] = None
    state: Optional[str] = None


@dataclass
class _RunSession:
    run_id: str
    owner: str
    claim: Any
    bus: RunEventBus
    task: Optional[asyncio.Task] = None
    heartbeat_task: Optional[asyncio.Task] = None
    ledger: Any = None
    version: int = 0
    finished: bool = False
    finished_write: bool = False
    finish_result: Any = None
    final_event: Optional[Dict[str, Any]] = None
    cancel_reason: Optional[str] = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    #: S-2：最近一次执行进展（收到 SSE 事件/工具 keepalive）的时钟读数。
    last_progress_at: float = 0.0


class RunSupervisor:
    """per-app 的单进程执行器：claim → 独立 task 驱动 → 真实终态写回。"""

    def __init__(
        self,
        *,
        session_factory: Optional[Callable[[], Any]] = None,
        store: Any = None,
        owner: Optional[str] = None,
        spawn: Optional[Callable[[Any], asyncio.Task]] = None,
        lease_seconds: Optional[float] = None,
        clock: Optional[Callable[[], float]] = None,
        heartbeat_stale_seconds: Optional[float] = None,
        heartbeat_interval: Optional[float] = None,
        reap_interval: Optional[float] = None,
        stall_seconds: Optional[float] = None,
    ):
        if store is None:
            from services.execution_store import ExecutionStore

            factory = session_factory or _default_session_factory
            store = ExecutionStore(factory)
        self._store = store
        self._session_factory = session_factory or _default_session_factory
        self._owner = (owner or _default_owner_id()).strip()
        if not self._owner:
            raise ValueError("RunSupervisor.owner 不能为空（lease/fencing 需要单写者身份）")
        self._spawn = spawn
        if lease_seconds is None:
            try:
                from config import settings

                lease_seconds = float(
                    getattr(settings, "FECLAW_RUNNER_LEASE_SECONDS", 60.0)
                )
            except Exception:  # pragma: no cover
                lease_seconds = 60.0
        self._lease_seconds = float(lease_seconds)
        self._clock = clock or time.time

        # R5d：回收阈值 / 心跳间隔 / reaper 间隔（都可配；缺省由 lease 推导）。
        if heartbeat_stale_seconds is None:
            configured_stale = _config_float(RUN_HEARTBEAT_STALE_ENV)
            heartbeat_stale_seconds = (
                configured_stale
                if configured_stale is not None and configured_stale > 0
                else self._lease_seconds * 1.5
            )
        self._heartbeat_stale_seconds = max(0.0, float(heartbeat_stale_seconds))
        if heartbeat_interval is None:
            configured_interval = _config_float(RUN_HEARTBEAT_INTERVAL_ENV)
            heartbeat_interval = (
                configured_interval
                if configured_interval is not None and configured_interval > 0
                else self._lease_seconds / 3.0
            )
        self._heartbeat_interval = max(0.01, float(heartbeat_interval))
        if reap_interval is None:
            configured_reap = _config_float(RUN_REAPER_INTERVAL_ENV)
            reap_interval = (
                configured_reap
                if configured_reap is not None and configured_reap > 0
                else 60.0
            )
        self._reap_interval = max(0.01, float(reap_interval))
        # S-2：无进展阈值的解析顺序：显式参数 > 环境变量 > settings > 300s。
        if stall_seconds is None:
            configured_stall = _config_float(RUN_STALL_STALE_ENV)
            stall_seconds = (
                configured_stall if configured_stall is not None else 300.0
            )
        self._stall_seconds = max(0.0, float(stall_seconds))

        self._sessions: Dict[str, _RunSession] = {}
        self._finished_order: List[str] = []
        self._closing = False

    # ── 只读视图 ────────────────────────────────────────────────────────

    @property
    def owner_id(self) -> str:
        return self._owner

    @property
    def lease_seconds(self) -> float:
        return self._lease_seconds

    @property
    def heartbeat_stale_seconds(self) -> float:
        """判定「running 但心跳过期」的阈值（默认 ``lease * 1.5``）。"""
        return self._heartbeat_stale_seconds

    @property
    def heartbeat_interval(self) -> float:
        return self._heartbeat_interval

    @property
    def reap_interval(self) -> float:
        return self._reap_interval

    @property
    def stall_seconds(self) -> float:
        """判定「running 但执行无进展」的阈值（默认 300s；0 = 关闭）。"""
        return self._stall_seconds

    @property
    def run_ids(self) -> List[str]:
        return list(self._sessions)

    @property
    def running_count(self) -> int:
        return sum(1 for s in self._sessions.values() if not s.finished)

    def is_running(self, run_id: str) -> bool:
        session = self._sessions.get(run_id)
        return bool(session is not None and not session.finished)

    def has_run(self, run_id: str) -> bool:
        return run_id in self._sessions

    def task_of(self, run_id: str) -> Optional[asyncio.Task]:
        session = self._sessions.get(run_id)
        return session.task if session is not None else None

    def session_version(self, run_id: str) -> Optional[int]:
        session = self._sessions.get(run_id)
        return session.version if session is not None else None

    def last_seq(self, run_id: str) -> int:
        session = self._sessions.get(run_id)
        return session.bus.last_seq if session is not None else 0

    def final_event(self, run_id: str) -> Optional[Dict[str, Any]]:
        session = self._sessions.get(run_id)
        return dict(session.final_event) if session and session.final_event else None

    def finish_result(self, run_id: str) -> Any:
        session = self._sessions.get(run_id)
        return session.finish_result if session is not None else None

    # ── ① 认领 + 启动（不阻塞调用者的 HTTP 响应）────────────────────────

    def start(
        self,
        run_id: str,
        *,
        factory: Callable[[], Any],
        expected_version: int = 1,
        ledger: Any = None,
    ) -> StartResult:
        """claim 成功后把执行放进独立 asyncio task；claim 失败绝不双跑。

        ``factory`` 必须返回一个 async iterator（与旧 ``chat_stream`` 生成器同形），
        并**自己**打开/关闭它需要的 DB session —— 不得复用请求作用域 session
        （请求结束后它会被关掉，正是断连丢执行的根因之一）。
        """
        run_id = str(run_id or "").strip()
        if not run_id:
            return StartResult(run_id, False, "invalid_run_id")
        if self._closing:
            return StartResult(run_id, False, "supervisor_closed")
        if run_id in self._sessions:
            return StartResult(run_id, False, "already_running")

        try:
            claim = self._store.claim_run(
                run_id=run_id,
                expected_version=int(expected_version),
                owner=self._owner,
                lease_seconds=self._lease_seconds,
            )
        except Exception as exc:  # noqa: BLE001 - claim 失败是正常竞争结果
            reason = _claim_failure_reason(exc)
            logger.warning(
                "[RunSupervisor] claim 失败 run=%s owner=%s reason=%s: %s",
                run_id, self._owner, reason, exc,
            )
            return StartResult(run_id, False, reason)

        session = _RunSession(
            run_id=run_id,
            owner=self._owner,
            claim=claim,
            bus=RunEventBus(run_id),
            ledger=ledger,
            version=int(getattr(claim, "version", expected_version)),
        )
        # R5c commit3：把 claim 后的 owner/version 绑到本次运行的账本上，供
        # AgentExecutor 的审批门禁（R8a）作为 run_expected_version/run_owner 使用。
        self._bind_ledger(session)
        self._configure_approval_store()
        self._sessions[run_id] = session
        session.last_progress_at = self._clock()
        session.task = self._spawn_task(self._drive(session, factory))
        # R5d：claim 成功即开始续租 —— 否则 lease 一到期，别的进程的 reaper 会把
        # 这条**还活着**的 run 收成 unknown（启动回收误杀活 run 的根因）。
        session.heartbeat_task = self._start_heartbeat(session)
        logger.info(
            "[RunSupervisor] claimed run=%s owner=%s version=%s",
            run_id, self._owner, session.version,
        )
        return StartResult(run_id, True, None, getattr(claim, "state", "running"))

    # ── R5c commit3：预算 / 审批接线 ────────────────────────────────────

    def _bind_ledger(self, session: _RunSession) -> None:
        ledger = session.ledger
        if ledger is None:
            return
        try:
            if not getattr(ledger, "run_id", None):
                ledger.run_id = session.run_id
            ledger.run_owner = session.owner
            ledger.run_expected_version = int(session.version)
            # 显式开启「dispatch 前写 ToolInvocation」：只有 Runner 拥有的账本才写，
            # 其它路径（含既有测试/旧路径）不新增 DB 写者。
            ledger.persist_invocations = True
            # 审批等待会让 version 前进（enter +1 / resume +1）：门禁每次 dispatch
            # 前通过 provider 取**当前** owned version，避免用过期版本 CAS 失败。
            ledger.run_version_provider = lambda: self._owned_version(session.run_id)
        except Exception:  # noqa: BLE001 - 账本形状异常不应阻断执行
            logger.warning(
                "[RunSupervisor] bind ledger failed run=%s", session.run_id,
                exc_info=True,
            )

    def _configure_approval_store(self) -> None:
        """审批门禁开启时，把本 supervisor 的 ExecutionStore 交给 ApprovalService。

        R8a 的 waiting_approval 只在 ApprovalService **显式注入** store 时启用；
        未开启门禁时不触碰进程级单例（旧路径逐字不变）。
        """
        try:
            from services.approval_service import ApprovalService, approval_gate_enabled

            if not approval_gate_enabled():
                return
            service = ApprovalService.instance()
            if getattr(service, "_execution_store", None) is None:
                service._execution_store = self._store
                logger.info(
                    "[RunSupervisor] ApprovalService 已注入 ExecutionStore"
                    "（waiting_approval 由本 runner 的 claim 驱动）"
                )
        except Exception:  # noqa: BLE001 - 审批未启用/不可用时保持旧路径
            logger.debug(
                "[RunSupervisor] configure approval store skipped", exc_info=True,
            )

    # ── ①bis R5d：心跳续租（活着的 run 不能被别的进程回收误杀）──────────────

    def _start_heartbeat(self, session: _RunSession) -> Optional[asyncio.Task]:
        """为一次执行起续租 task；失败只记日志（不能让心跳拖垮执行启动）。"""
        try:
            return self._spawn_task(self._heartbeat_loop(session))
        except Exception:  # noqa: BLE001 - 无事件循环等异常时退化为「不续租」
            logger.warning(
                "[RunSupervisor] heartbeat 启动失败 run=%s（本次不续租）",
                session.run_id, exc_info=True,
            )
            return None

    async def _heartbeat_loop(self, session: _RunSession) -> None:
        """每 ``heartbeat_interval`` 秒续一次 lease，直到执行结束或失去持有权。

        * 续租**不推进 version**（见 ``ExecutionStore.renew_lease``）；
        * ``renew_lease`` 返回 False ⇒ 本 owner 已不再持有该 run（终态已写 / 被回收 /
          被接管），停止续租但**不取消执行**：执行结果仍由 ``_finalize`` 的 CAS 裁决；
        * 续租异常（DB 抖动）下一 tick 重试，不把一次抖动当失去持有权。

        L-2（P1）：``renew_lease`` 是同步 SQLAlchemy UPDATE（自带 session +
        commit，含 SQLite busy 等待最长 5s）。旧代码直接 ``await`` 在事件循环
        线程上跑它 ⇒ 一次 DB 抖动让整个 asyncio 世界冻结到 busy timeout，
        ``build_system_prompt`` 因此出现 7.4s/12.7s。这里改走
        ``asyncio.to_thread``：续租在线程池里执行，心跳 task 只 await 结果，
        事件循环继续跳。``renew_lease`` 每次调用自建并在 ``finally`` 里关掉
        session（不跨线程复用），所以放线程里是安全的。
        """
        interval = self._heartbeat_interval
        while True:
            await asyncio.sleep(interval)
            if session.finished or self._closing:
                return
            try:
                renewed = await asyncio.to_thread(
                    self._store.renew_lease,
                    run_id=session.run_id,
                    owner=session.owner,
                    lease_seconds=self._lease_seconds,
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 一次抖动不放弃续租
                logger.warning(
                    "[RunSupervisor] heartbeat 续租异常 run=%s（下一 tick 重试）",
                    session.run_id, exc_info=True,
                )
                continue
            if not renewed:
                logger.warning(
                    "[RunSupervisor] heartbeat 停止：run=%s 已不再由 owner=%s 持有"
                    "（终态已写 / 被回收 / 被接管）",
                    session.run_id, session.owner,
                )
                return

    @staticmethod
    def _cancel_heartbeat(session: _RunSession) -> None:
        task = session.heartbeat_task
        session.heartbeat_task = None
        if task is not None and not task.done():
            task.cancel()

    # ── ①ter R5d：running 孤儿回收（启动一次 + 周期低频）───────────────────

    def reclaim_orphans(self) -> Any:
        """扫一遍 ``running`` 的孤儿行并收成 ``unknown``（同步；store 方法直调）。

        两条独立判据：

        1. **心跳/进程判据**（R5d）：``stale_before = now - heartbeat_stale_seconds``；
           本 supervisor 自己的 owner 排除在外（活 run 由心跳负责），owner 进程已
           确认不存在的行可立即回收；
        2. **无进展判据**（S-2）：本 supervisor 自己的 session 里，``last_progress_at``
           超过 ``stall_seconds`` 仍未刷新 ⇒ 收成 ``unknown/stalled_no_progress``。
           心跳只能证明进程活着，进程内卡死时 lease 会一直新鲜，判据 1 永远不命中。

        返回合并后的报告（``run_ids`` 只含**确实写成 unknown** 的行）。
        """
        cutoff = datetime.utcnow() - timedelta(seconds=self._heartbeat_stale_seconds)
        report = self._store.reclaim_orphaned_runs(
            stale_before=cutoff,
            exclude_owner=self._owner,
            owner_is_alive=owner_process_alive,
        )
        stalled = self._reap_stalled_sessions()
        if not stalled:
            return report
        from services.execution_store import ReclaimReport

        return ReclaimReport(
            run_ids=tuple(list(getattr(report, "run_ids", ())) + list(stalled)),
            contended=int(getattr(report, "contended", 0) or 0),
        )

    def _reap_stalled_sessions(self) -> List[str]:
        """回收「仍由本 supervisor 持有、但执行已无进展」的 run（S-2）。

        * 只对 ``running`` 且 ``lease_owner == 本 owner`` 的行动手（条件 UPDATE
          在 store 里裁决）；waiting_approval / cancel_requested / 已终态一律
          不动，只把本地进度时钟重置，避免误杀等待审批的 run；
        * 回收成功后：补一条 ``unknown/stalled_no_progress`` 终止事件、关闭事件
          总线（订阅者不会永远等）、取消卡死的执行 task（否则「账本已收、task
          仍挂」仍占着一条 httpcore 流）、停止心跳。
        """
        threshold = self._stall_seconds
        if threshold <= 0:
            return []
        now = self._clock()
        reaped: List[str] = []
        for session in list(self._sessions.values()):
            if session.finished or session.task is None:
                continue
            last = float(session.last_progress_at or 0.0)
            if last <= 0 or (now - last) < threshold:
                continue
            try:
                ok = self._store.reclaim_stalled_run(
                    run_id=session.run_id,
                    owner=session.owner,
                    error_code="stalled_no_progress",
                )
            except Exception:  # noqa: BLE001 - 单行回收失败不阻塞其他 run
                logger.warning(
                    "[RunSupervisor] 无进展回收失败 run=%s（下一 tick 重试）",
                    session.run_id, exc_info=True,
                )
                continue
            if not ok:
                # 已不是本 owner 的 running（审批等待 / 外部取消 / 已终态 / 被接管）：
                # 不是「卡死」，重置本地时钟，交回各自的显式结清路径。
                session.last_progress_at = now
                continue
            stalled_for = now - last
            logger.error(
                "[RunSupervisor] 无进展回收 run=%s owner=%s: %gs 无任何事件"
                "（阈值 %gs）→ unknown/stalled_no_progress",
                session.run_id, session.owner, stalled_for, threshold,
            )
            reaped.append(session.run_id)
            # 同步补终止事件并关总线：订阅端（SSE）拿到明确 error_code 后结束。
            self._publish_terminal(
                session, "unknown", "stalled_no_progress",
                history_persisted=False, extra={"stalled": True},
            )
            session.bus.close()
            session.finished = True
            self._cancel_heartbeat(session)
            task = session.task
            if task is not None and not task.done():
                task.cancel()
        return reaped

    def reclaim_orphans_on_startup(self) -> Any:
        """启动回收：上一次进程崩溃/被 kill -9 留下的 ``running`` 行 → ``unknown``。

        绝不伪装 ``succeeded``；不阻塞启动（缺表 / DB 抖动只记日志，返回空报告）。
        """
        try:
            report = self.reclaim_orphans()
        except Exception:  # noqa: BLE001 - 回收失败不阻塞启动（交回周期 reaper）
            logger.warning(
                "[RunSupervisor] 启动回收跳过（不影响启动）", exc_info=True,
            )
            from services.execution_store import ReclaimReport

            return ReclaimReport()
        run_ids = getattr(report, "run_ids", ())
        if run_ids:
            logger.warning(
                "[RunSupervisor] 启动回收 %d 个孤儿 running run → unknown（不伪装成功）：%s",
                len(run_ids), list(run_ids)[:10],
            )
        return report

    async def reap_once(self) -> Any:
        """异步包装：跑一轮回收，异常只记日志（reaper 循环不因单次失败退出）。"""
        try:
            return self.reclaim_orphans()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("[RunSupervisor] reaper tick 失败（继续下一轮）", exc_info=True)
            return None

    async def reaper_loop(self, *, interval: Optional[float] = None) -> None:
        """低频回收循环（lifespan 持有；由本 app 的 TaskSupervisor 统一收尾）。"""
        tick = max(0.01, float(interval if interval is not None else self._reap_interval))
        logger.info(
            "[RunSupervisor] reaper 已启动 owner=%s interval=%ss stale=%ss",
            self._owner, tick, self._heartbeat_stale_seconds,
        )
        while not self._closing:
            await self.reap_once()
            await asyncio.sleep(tick)

    def _read_run_row(self, run_id: str) -> Optional[Dict[str, Any]]:
        """只读回读 run 的当前 version/state/owner（终态 CAS 需要最新 version）。"""
        try:
            from models.agent_execution import AgentRun

            db = self._session_factory()
            try:
                row = db.query(AgentRun).filter(AgentRun.run_id == run_id).first()
                if row is None:
                    return None
                return {
                    "version": int(row.version or 0),
                    "state": row.state,
                    "lease_owner": row.lease_owner,
                }
            finally:
                db.close()
        except Exception:  # noqa: BLE001 - 回读失败时退回本进程记录的版本
            logger.warning(
                "[RunSupervisor] read run row failed run=%s", run_id, exc_info=True,
            )
            return None

    def close_cancelled_run(
        self,
        run_id: str,
        *,
        outcome: str = "cancelled",
        error_code: Optional[str] = None,
    ) -> Any:
        """调用方在**确认停止**后结清外部写入的 ``cancel_requested``（R8b commit1）。

        适用于本进程没有该 run 的执行 task 的场景（例如 run 在 queued 状态被外部
        取消），也适用于进程重启后收尾。只对 ``state=cancel_requested`` 的行生效；
        其它状态返回 None（不伪造终态）。返回 ``ExecutionStore.finish_cancel_run``
        的结果，失败时记日志并返回 None（不把 run 改成别的状态）。
        """
        run_id = str(run_id or "").strip()
        if not run_id:
            return None
        row = self._read_run_row(run_id)
        if row is None or row["state"] != "cancel_requested":
            return None
        close_outcome, close_error = _cancel_close_outcome(outcome, error_code)
        try:
            return self._store.finish_cancel_run(
                run_id=run_id,
                outcome=close_outcome,
                error_code=close_error,
                owner=self._owner,
                expected_version=int(row["version"]),
            )
        except Exception:  # noqa: BLE001 - 结清失败保持原状，不伪造终态
            logger.warning(
                "[RunSupervisor] finish_cancel_run failed run=%s outcome=%s",
                run_id, close_outcome, exc_info=True,
            )
            return None

    def _owned_version(self, run_id: str) -> Optional[int]:
        """当前仍由本 owner 持有时返回最新 version，否则 None。"""
        row = self._read_run_row(run_id)
        if row is None or row["state"] != "running":
            return None
        if row["lease_owner"] != self._owner:
            return None
        return row["version"]

    def _spawn_task(self, coro) -> asyncio.Task:
        if self._spawn is not None:
            return self._spawn(coro)
        return asyncio.create_task(coro)  # 独立 task：请求 task 被取消不牵连它

    # ── ② 驱动执行 + 真实终态 ───────────────────────────────────────────

    async def _drive(
        self,
        session: _RunSession,
        factory: Callable[[], Any],
    ) -> None:
        done_payload: Optional[Dict[str, Any]] = None
        done_published = False
        outcome: Optional[str] = None
        error_code: Optional[str] = None
        history_persisted: Optional[bool] = None

        try:
            try:
                agen = factory()
                try:
                    async for chunk in agen:
                        # S-2：任何一条事件（token/tool_result/keepalive…）都算
                        # 执行有进展；工具执行期间 executor 每 0.5s 发 keepalive，
                        # 因此「没有进展」= 真的卡住，而不是「跑得慢」。
                        session.last_progress_at = self._clock()
                        name, payload = parse_sse_chunk(chunk)
                        if name == "done" and payload is not None:
                            done_payload = payload
                            done_published = True
                        session.bus.publish(chunk)
                finally:
                    aclose = getattr(agen, "aclose", None)
                    if aclose is not None:
                        try:
                            await aclose()
                        except Exception:  # noqa: BLE001 - 关闭错误不覆盖真实终态
                            logger.debug(
                                "[RunSupervisor] generator aclose failed run=%s",
                                session.run_id, exc_info=True,
                            )
            except asyncio.CancelledError:
                outcome, error_code = self._outcome_on_cancel(session)
                if not done_published:
                    self._publish_terminal(
                        session, outcome, error_code, history_persisted=False,
                        extra={"cancelled": True},
                    )
                raise
            except Exception as exc:  # noqa: BLE001 - 执行器崩溃不得伪装成功
                logger.error(
                    "[RunSupervisor] run crashed run=%s owner=%s: %s",
                    session.run_id, session.owner, exc, exc_info=True,
                )
                outcome, error_code = "unknown", "runner_crashed"
                if not done_published:
                    session.bus.publish(sse_event("error", {
                        "code": "RUNNER_CRASHED",
                        "message": "这次运行意外中断，未确认完成。",
                        "error_code": error_code,
                        "retryable": True,
                    }))
                    self._publish_terminal(
                        session, outcome, error_code, history_persisted=False,
                    )
            else:
                if done_payload is None:
                    # 生成器正常返回却没发终止 DONE：不能当成功（T05 / §5.4）。
                    outcome, error_code = "unknown", "missing_terminal_done"
                    self._publish_terminal(
                        session, outcome, error_code, history_persisted=None,
                    )
                else:
                    raised = done_payload.get("outcome")
                    if isinstance(raised, str) and raised in TERMINAL_OUTCOMES:
                        outcome = raised
                        error_code = _optional_str(done_payload.get("error_code"))
                        history_persisted = _optional_bool(
                            done_payload.get("history_persisted"))
                    else:
                        outcome, error_code = "unknown", "invalid_terminal_outcome"
                        self._publish_terminal(
                            session, outcome, error_code, history_persisted=None,
                        )
        finally:
            session.bus.close()
            session.finished = True
            if outcome is None:
                # 走到这里说明协程在极早期被取消（例如 create_task 后立即 cancel）：
                # 没有可信结果 ⇒ unknown。
                outcome, error_code = "unknown", "runner_aborted"
            self._finalize(
                session, outcome, error_code, history_persisted,
                snapshot=(done_payload or {}).get("budget"),
            )
            session.done.set()
            self._retain(session)

    def _publish_terminal(
        self,
        session: _RunSession,
        outcome: str,
        error_code: Optional[str],
        *,
        history_persisted: Optional[bool],
        extra: Optional[Mapping[str, Any]] = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "run_id": session.run_id,
            "outcome": outcome,
            "error_code": error_code,
            "history_persisted": history_persisted,
            "usage": {},
            "synthetic": True,
        }
        if extra:
            payload.update(dict(extra))
        # 终止事件只在这里补一次；生成器已发过 done 的路径不会走到本方法。
        session.bus.publish(sse_event("done", payload))

    def _outcome_on_cancel(self, session: _RunSession) -> Tuple[str, Optional[str]]:
        """取消 → cancelled/unknown。取消 ≠ 已停止：无账本或有过副作用时一律 unknown。"""
        ledger = session.ledger
        if session.cancel_reason is None:
            return "unknown", "supervisor_shutdown"
        if ledger is None:
            return "unknown", "cancelled_unconfirmed"
        try:
            spent = getattr(ledger, "spent", {}) or {}
            had_effect = any(float(v or 0) > 0 for v in spent.values())
            unknown_usage = bool(getattr(ledger, "usage_unknown", False))
        except Exception:  # pragma: no cover - 账本形状异常时不猜
            had_effect, unknown_usage = True, True
        if had_effect or unknown_usage:
            return "unknown", "cancelled_after_effect"
        return "cancelled", "cancel_requested"

    def _finalize(
        self,
        session: _RunSession,
        outcome: str,
        error_code: Optional[str],
        history_persisted: Optional[bool],
        *,
        snapshot: Any = None,
    ) -> None:
        """先结清预算账本，再写 run 终态（顺序与 R6 交接一致；失败不伪造）。"""
        # 无论终态是否写成功，都不再需要（也不允许）继续续租。
        self._cancel_heartbeat(session)
        if session.finished_write:
            return
        session.finished_write = True

        budget_snapshot: Optional[Dict[str, Any]] = None
        if isinstance(snapshot, dict):
            budget_snapshot = snapshot

        ledger = session.ledger
        if ledger is not None:
            try:
                closed = ledger.close(outcome=outcome, error_code=error_code)
                if isinstance(closed, dict):
                    budget_snapshot = closed
            except Exception:  # noqa: BLE001 - 账本关闭失败不阻止终态（但会记日志）
                logger.error(
                    "[RunSupervisor] ledger.close failed run=%s", session.run_id,
                    exc_info=True,
                )

        usage_unknown = bool(
            budget_snapshot.get("usage_unknown")
            if isinstance(budget_snapshot, dict) else False
        )
        session.final_event = {
            "run_id": session.run_id,
            "outcome": outcome,
            "error_code": error_code,
            "history_persisted": history_persisted,
        }
        # 终态 CAS 用**当前** owned version（审批等待/恢复会让 version 前进，
        # claim 时的版本可能已过期）；仍由 DB 条件 UPDATE 做单写者裁决。
        finish_version = int(session.version)
        can_finish = True
        row = self._read_run_row(session.run_id)
        cancelled_externally = bool(row is not None and row["state"] == "cancel_requested")
        if cancelled_externally:
            # R8b：取消请求已（由审批取消 / 用户取消 / 外部调用方）写入。执行结束时
            # 必须显式结清 —— 否则 run 会永远停在 cancel_requested（R5c 的欠账）。
            # 结清词汇只有 cancelled / unknown：生成器若报了 succeeded/failed，
            # 也不得据此宣称成功（取消请求已写入）。
            outcome, error_code = _cancel_close_outcome(outcome, error_code)
            session.final_event.update(outcome=outcome, error_code=error_code)
            finish_version = int(row["version"])
            session.version = finish_version
            logger.info(
                "[RunSupervisor] run=%s 已收到取消请求，按 %s/%s 显式结清",
                session.run_id, outcome, error_code,
            )
        elif row is not None and row["state"] == "running" and row["lease_owner"] == session.owner:
            finish_version = int(row["version"])
            session.version = finish_version
        elif row is not None and row["state"] != "running":
            can_finish = False
            logger.warning(
                "[RunSupervisor] finish skipped: run=%s 当前 state=%s（非 running，"
                "终态需由显式方法结清，不在此伪造）",
                session.run_id, row["state"],
            )
        if not can_finish:
            return
        try:
            if cancelled_externally:
                session.finish_result = self._store.finish_cancel_run(
                    run_id=session.run_id,
                    outcome=outcome,
                    error_code=error_code,
                    owner=session.owner,
                    expected_version=finish_version,
                    history_persisted=history_persisted,
                    usage_unknown=usage_unknown,
                    budget_used=budget_snapshot,
                )
            else:
                session.finish_result = self._store.finish_run(
                    run_id=session.run_id,
                    expected_version=finish_version,
                    owner=session.owner,
                    outcome=outcome,
                    error_code=error_code,
                    history_persisted=history_persisted,
                    usage_unknown=usage_unknown,
                    budget_used=budget_snapshot,
                )
            logger.info(
                "[RunSupervisor] finished run=%s outcome=%s error=%s applied=%s",
                session.run_id, outcome, error_code,
                getattr(session.finish_result, "applied", None),
            )
        except Exception:  # noqa: BLE001 - 写不回终态时保持 run 原状，不伪造
            logger.error(
                "[RunSupervisor] finish_run failed run=%s outcome=%s version=%s",
                session.run_id, outcome, session.version, exc_info=True,
            )

    # ── ③ 订阅（SSE/WS 唯一入口；断开只退订）────────────────────────────

    def subscribe(self, run_id: str, *, after_seq: int = 0) -> AsyncIterator[str]:
        """返回本次 run 的 SSE 事件流（先回放已发布事件，再跟随直到终态）。"""

        async def _gen() -> AsyncIterator[str]:
            session = self._sessions.get(run_id)
            if session is None:
                # 进程内已没有该 run 的执行者：只报不可用，绝不重新执行。
                yield sse_event("done", {
                    "run_id": run_id,
                    "outcome": "unknown",
                    "error_code": "run_not_running",
                    "history_persisted": None,
                    "usage": {},
                    "missing": True,
                })
                return
            async for _seq, chunk in session.bus.subscribe(after_seq=after_seq):
                yield chunk

        return _gen()

    # ── ④ 等待 / 取消 / 关闭 ────────────────────────────────────────────

    async def wait(
        self, run_id: str, timeout: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        session = self._sessions.get(run_id)
        if session is None:
            return None
        if timeout is None:
            await session.done.wait()
        else:
            await asyncio.wait_for(session.done.wait(), timeout=timeout)
        return dict(session.final_event) if session.final_event else None

    async def cancel(self, run_id: str, reason: str = "cancel_requested") -> bool:
        """取消执行 task 并等它结清；结果只会是 cancelled 或 unknown。"""
        session = self._sessions.get(run_id)
        if session is None:
            return False
        session.cancel_reason = reason or "cancel_requested"
        if session.ledger is not None:
            try:
                session.ledger.request_cancel(session.cancel_reason)
            except Exception:  # noqa: BLE001 - 账本拒绝取消时仍尝试停止 task
                logger.warning(
                    "[RunSupervisor] ledger.request_cancel failed run=%s",
                    run_id, exc_info=True,
                )
        if session.task is not None and not session.task.done():
            session.task.cancel()
            try:
                await asyncio.wait_for(session.done.wait(), timeout=self._lease_seconds)
            except asyncio.TimeoutError:  # pragma: no cover - 任务不响应取消
                logger.error(
                    "[RunSupervisor] cancel timeout run=%s（标 unknown，不宣称已停止）",
                    run_id,
                )
                self._finalize(session, "unknown", "cancel_timeout", None)
                session.bus.close()
                session.done.set()
                return False
        return True

    async def shutdown(self) -> None:
        """取消并等待全部 run task；未结清的 run 一律 unknown（lifespan 收尾）。"""
        self._closing = True
        sessions = list(self._sessions.values())
        if not sessions:
            return
        pending = [s.task for s in sessions if s.task is not None and not s.task.done()]
        heartbeats = [
            s.heartbeat_task for s in sessions
            if s.heartbeat_task is not None and not s.heartbeat_task.done()
        ]
        for task in pending + heartbeats:
            task.cancel()
        if pending or heartbeats:
            # 不无限等待：超时后仍按 unknown 结清（进程正在退出）。
            await asyncio.wait(
                pending + heartbeats, timeout=max(5.0, self._lease_seconds)
            )
        for session in sessions:
            self._cancel_heartbeat(session)
            if not session.finished_write:
                session.bus.close()
                self._finalize(session, "unknown", "supervisor_shutdown", None)
                session.finished = True
            session.done.set()
        self._sessions.clear()
        self._finished_order.clear()

    def _retain(self, session: _RunSession) -> None:
        self._finished_order.append(session.run_id)
        while len(self._finished_order) > _MAX_RETAINED_FINISHED:
            evicted = self._finished_order.pop(0)
            existing = self._sessions.get(evicted)
            if existing is not None and existing.finished:
                self._sessions.pop(evicted, None)


# ══════════════════════════════════════════════════════════════════════════
# Runtime 接线（per-app；路由从 get_runtime() 取）
# ══════════════════════════════════════════════════════════════════════════


def attach_supervisor(runtime: Any, supervisor: Optional[RunSupervisor] = None) -> RunSupervisor:
    """把 supervisor 挂到本次 app 的 Runtime（不新增 Runtime 字段/全局变量）。"""
    if runtime is None:
        raise ValueError("attach_supervisor 需要 Runtime")
    config = getattr(runtime, "config", None)
    if not isinstance(config, dict):
        raise TypeError("Runtime.config 必须是可写 dict")
    sup = supervisor
    if sup is None:
        tasks = getattr(runtime, "tasks", None)
        spawn = getattr(tasks, "spawn", None) if tasks is not None else None
        sup = RunSupervisor(spawn=spawn)
    config[SUPERVISOR_CONFIG_KEY] = sup
    return sup


def get_supervisor(runtime: Any = None) -> Optional[RunSupervisor]:
    """取当前 Runtime 的 supervisor；未接线/未启用时返回 None。"""
    if runtime is None:
        try:
            from app_runtime import get_runtime

            runtime = get_runtime()
        except Exception:  # pragma: no cover - 无 runtime 环境
            return None
    config = getattr(runtime, "config", None)
    if not isinstance(config, dict):
        return None
    return config.get(SUPERVISOR_CONFIG_KEY)


async def shutdown_supervisor(runtime: Any = None) -> bool:
    """lifespan 收尾：取消/结清本 app 的 run task（幂等）。"""
    supervisor = get_supervisor(runtime)
    if supervisor is None:
        return False
    await supervisor.shutdown()
    return True


def start_reaper(
    runtime: Any = None, *, interval: Optional[float] = None
) -> Optional[asyncio.Task]:
    """lifespan 启动低频回收任务（挂在本 app 的 TaskSupervisor 上，**不新增 HTTP 路由**）。

    未接线 supervisor（flag 关闭）时返回 ``None``：旧路径逐字不变。任务随
    ``runtime.tasks.shutdown()`` 统一 cancel + await，不需要额外关闭入口。
    """
    supervisor = get_supervisor(runtime)
    if supervisor is None:
        return None
    target = runtime
    if target is None:
        try:
            from app_runtime import get_runtime

            target = get_runtime()
        except Exception:  # pragma: no cover - 无 runtime 环境
            return None
    tasks = getattr(target, "tasks", None)
    spawn = getattr(tasks, "spawn", None)
    if spawn is None:  # pragma: no cover - 注入的 runtime 未带 TaskSupervisor
        return None
    return spawn(supervisor.reaper_loop(interval=interval))


# ══════════════════════════════════════════════════════════════════════════
# 小工具
# ══════════════════════════════════════════════════════════════════════════


def _claim_failure_reason(exc: Exception) -> str:
    name = type(exc).__name__
    return {
        "StaleVersion": "stale_version",
        "InvalidTransition": "invalid_transition",
        "RunNotFound": "run_not_found",
        "LeaseInvalid": "lease_invalid",
        "TerminalAlreadySet": "terminal_already_set",
    }.get(name, "claim_failed")


def _optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_bool(value: Any) -> Optional[bool]:
    if value is None:
        return None
    return bool(value)


def _cancel_close_outcome(
    outcome: str, error_code: Optional[str]
) -> Tuple[str, Optional[str]]:
    """把取消请求下的终态收敛到 cancelled / unknown（绝不宣称成功/失败）。"""
    if outcome in _CANCEL_CLOSE_OUTCOMES:
        return outcome, error_code
    return "unknown", error_code or "cancel_requested_before_terminal"


__all__ = [
    "SUPERVISOR_CONFIG_KEY",
    "RUNNER_FLAG_ENV",
    "RUN_HEARTBEAT_STALE_ENV",
    "RUN_HEARTBEAT_INTERVAL_ENV",
    "RUN_REAPER_INTERVAL_ENV",
    "RUN_STALL_STALE_ENV",
    "TERMINAL_OUTCOMES",
    "RunEventBus",
    "RunSupervisor",
    "StartResult",
    "owner_process_alive",
    "runner_enabled",
    "parse_sse_chunk",
    "sse_event",
    "attach_supervisor",
    "get_supervisor",
    "shutdown_supervisor",
    "start_reaper",
]
