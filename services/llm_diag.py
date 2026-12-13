"""LLM 上游流 / 连接池的可观测性（长期保留，非临时 print）。

背景
====
线上出现过「顺序发起 4–6 次 chat 后，某次上游流卡住，最终 ``llm_stream_timeout``」
的事故。既往排查只能用进程外的 ``ss`` / ``py-spy`` 猜测，无法在进程内回答下面
三个问题：

1. 进程里到底有几条 LLM 流在飞（含「等响应头」和「SSE 消费中」两种）；
2. 共享 ``httpx.AsyncClient`` 里那条 HTTP/2 连接还剩几个流槽
   （httpcore 的 ``_max_streams_semaphore``，容量 = 服务端
   ``MAX_CONCURRENT_STREAMS``，默认 100；**该信号量的等待不在任何 httpx
   timeout 内**）；
3. 卡住的那条流对应的 TCP socket 是什么状态（``ESTAB``? ``CLOSE_WAIT``?），
   ``Recv-Q`` 是否「有数据但没人读」。

本模块就是答案：进程内的轻量计数器 + 连接池快照。设计约束：

* **低开销**：热路径只有「一把 ``threading.Lock`` + 几个 int 自增」，不分配对象、
  不做 IO、不 await；日志按 ``logger.isEnabledFor()`` 短路。
* **不引新依赖**：只用标准库 + ``/proc``（Linux）。非 Linux 平台自动降级为
  「读不到就省略该字段」。
* **可跨线程 / 跨事件循环**：计数用纯 int + ``threading.Lock``，不绑定 loop；
  测试里一个进程多个 loop 也安全。
* **只读**：除计数器外不持有业务对象，不改变任何请求语义。

暴露方式
========
1. 结构化日志（grep 友好）::

       [LLM] streams inflight=1 send_waiting=0 streams_total=12 sends_total=15 ...

   以及卡住/超时时更详细的 ``detail={json}``。
2. 只读快照 ``snapshot()``：``/health`` 已附带精简版（见 ``main.py``），
   完整版由诊断入口（``scripts/diag/sitecustomize.py`` 的 SIGUSR1 处理器）
   写入日志。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import weakref
from typing import Any, Dict, List, Optional

logger = logging.getLogger("services.llm_diag")

# 单条日志里最多列出几个 client（防止 20 个 client 时日志爆掉）
_MAX_CLIENTS_IN_LOG = 4


class _Counters:
    """进程级计数器（一把线程锁，热路径里只做整数运算）。"""

    __slots__ = (
        "lock",
        "inflight_streams",
        "send_waiting",
        "streams_total",
        "sends_total",
        "send_timeouts",
        "stream_errors",
        "rebuilds",
        "peak_inflight",
        "peak_send_waiting",
        "streams_done_marker",
        "streams_eof",
        "streams_abnormal",
        # F1（响应头超时重试）：send 阶段「等不到响应头」——这是唯一值得
        # 「换一条新连接再试一次」的失败形态。两个计数分开记：
        #   * header_timeout_retries：真正发起了重试（每次事故最多 +1，不放大）；
        #   * upstream_header_timeouts：重试后仍然没有响应头（最终判定）。
        "header_timeout_retries",
        "upstream_header_timeouts",
    )

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.inflight_streams = 0
        self.send_waiting = 0
        self.streams_total = 0
        self.sends_total = 0
        self.send_timeouts = 0
        self.stream_errors = 0
        self.rebuilds = 0
        self.peak_inflight = 0
        self.peak_send_waiting = 0
        # 流「怎么结束的」：done_marker = 收到 [DONE] 主动 break（httpcore 不会
        # 补发 RST_STREAM，服务端那条流可能仍半开）；eof = 读到流结束；
        # abnormal = 超时/传输错误/其他。
        self.streams_done_marker = 0
        self.streams_eof = 0
        self.streams_abnormal = 0
        self.header_timeout_retries = 0
        self.upstream_header_timeouts = 0


_c = _Counters()


class _ClientEntry:
    """每个 ``httpx.AsyncClient`` 的轻量账本（弱引用持有，client 回收即消失）。"""

    __slots__ = (
        "label",
        "created_at",
        "sends",
        "active_sends",
        "streams",
        "active_streams",
        "last_send_started",
        "last_send_ms",
    )

    def __init__(self, label: str) -> None:
        self.label = label
        self.created_at = time.monotonic()
        self.sends = 0
        self.active_sends = 0
        self.streams = 0
        self.active_streams = 0
        self.last_send_started = 0.0
        self.last_send_ms: Optional[float] = None


# id(client) -> _ClientEntry 不足以做身份判定（id 会被复用），因此用弱键字典：
# client 被 GC 后条目自动消失，不会长期累积。
_clients: "weakref.WeakKeyDictionary[Any, _ClientEntry]" = weakref.WeakKeyDictionary()
_clients_lock = threading.Lock()


# ── 注册 / 生命周期 ────────────────────────────────────────────────────────

def register_client(client: Any, label: str) -> None:
    """登记一个 ``httpx.AsyncClient``（共享 client / provider 一次性 client）。"""
    if client is None:
        return
    try:
        with _clients_lock:
            _clients[client] = _ClientEntry(label)
    except TypeError:
        # 不可弱引用（测试替身）——不影响主流程，只是这个 client 不进快照。
        pass


def unregister_client(client: Any) -> None:
    if client is None:
        return
    try:
        with _clients_lock:
            _clients.pop(client, None)
    except TypeError:
        pass


def note_rebuild() -> int:
    """共享 client 被丢弃重建一次（与 ``LLMService.client_rebuild_count`` 同源）。"""
    with _c.lock:
        _c.rebuilds += 1
        return _c.rebuilds


def note_header_timeout_retry() -> int:
    """F1：一次「等不到响应头」的 send 超时触发了「换新 client 重试一次」。

    每次事故最多 +1（重试只允许一次，避免把等待放大成 N 倍）；它和
    ``rebuilds`` 一起用能区分「只是重建了 client」与「重建后又发了一次请求」。
    """
    with _c.lock:
        _c.header_timeout_retries += 1
        return _c.header_timeout_retries


def note_upstream_header_timeout() -> int:
    """F1：重试后仍然拿不到响应头 —— 最终判定为 ``llm_upstream_header_timeout``。"""
    with _c.lock:
        _c.upstream_header_timeouts += 1
        return _c.upstream_header_timeouts


# ── 热路径计数器 ───────────────────────────────────────────────────────────

def send_started(client: Any = None) -> None:
    """进入 ``client.send()/client.post()``（等连接 / 等响应头）之前调用。"""
    with _c.lock:
        _c.send_waiting += 1
        _c.sends_total += 1
        if _c.send_waiting > _c.peak_send_waiting:
            _c.peak_send_waiting = _c.send_waiting
        entry = _entry_of(client)
        if entry is not None:
            entry.sends += 1
            entry.active_sends += 1
            entry.last_send_started = time.monotonic()


def send_finished(client: Any = None) -> None:
    """``client.send()/client.post()`` 返回或抛异常（必须放 finally）。"""
    with _c.lock:
        if _c.send_waiting > 0:
            _c.send_waiting -= 1
        entry = _entry_of(client)
        if entry is not None:
            if entry.active_sends > 0:
                entry.active_sends -= 1
            started = entry.last_send_started
            if started:
                entry.last_send_ms = round((time.monotonic() - started) * 1000.0, 1)


def send_timed_out(client: Any = None) -> None:
    with _c.lock:
        _c.send_timeouts += 1


def stream_started(client: Any = None) -> None:
    """一条上游 LLM 流开始（从「准备发请求」到「响应彻底关闭/被丢弃」）。"""
    with _c.lock:
        _c.inflight_streams += 1
        _c.streams_total += 1
        if _c.inflight_streams > _c.peak_inflight:
            _c.peak_inflight = _c.inflight_streams
        entry = _entry_of(client)
        if entry is not None:
            entry.streams += 1
            entry.active_streams += 1


def stream_finished(client: Any = None, *, error: bool = False) -> None:
    with _c.lock:
        if _c.inflight_streams > 0:
            _c.inflight_streams -= 1
        if error:
            _c.stream_errors += 1
        entry = _entry_of(client)
        if entry is not None and entry.active_streams > 0:
            entry.active_streams -= 1


def note_stream_end(kind: str) -> None:
    """记录一条流的结束方式（``ended_by`` 的进程级计数版）。"""
    with _c.lock:
        if kind == "done_marker":
            _c.streams_done_marker += 1
        elif kind == "eof":
            _c.streams_eof += 1
        else:
            _c.streams_abnormal += 1


def _entry_of(client: Any) -> Optional[_ClientEntry]:
    if client is None:
        return None
    try:
        return _clients.get(client)
    except TypeError:
        return None


# ── 日志 ───────────────────────────────────────────────────────────────────

def counters() -> Dict[str, int]:
    with _c.lock:
        return {
            "inflight": _c.inflight_streams,
            "send_waiting": _c.send_waiting,
            "streams_total": _c.streams_total,
            "sends_total": _c.sends_total,
            "send_timeouts": _c.send_timeouts,
            "stream_errors": _c.stream_errors,
            "rebuilds": _c.rebuilds,
            "peak_inflight": _c.peak_inflight,
            "peak_send_waiting": _c.peak_send_waiting,
            "streams_done_marker": _c.streams_done_marker,
            "streams_eof": _c.streams_eof,
            "streams_abnormal": _c.streams_abnormal,
            "header_timeout_retries": _c.header_timeout_retries,
            "upstream_header_timeouts": _c.upstream_header_timeouts,
        }


def log_state(event: str, client: Any = None, *, level: int = logging.INFO,
              detail: Optional[Dict[str, Any]] = None) -> None:
    """打一条 ``[LLM] streams inflight=N send_waiting=M ...`` 结构化日志。

    热路径上先判 ``isEnabledFor``，未开启时零成本返回。
    """
    if not logger.isEnabledFor(level):
        return
    snap = counters()
    entry = _entry_of(client)
    label = entry.label if entry is not None else "-"
    msg = (
        "[LLM] streams inflight=%d send_waiting=%d event=%s client=%s "
        "streams_total=%d sends_total=%d rebuilds=%d peak_inflight=%d"
        % (
            snap["inflight"], snap["send_waiting"], event, label,
            snap["streams_total"], snap["sends_total"], snap["rebuilds"],
            snap["peak_inflight"],
        )
    )
    if detail:
        try:
            msg += " detail=" + json.dumps(detail, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001 - 诊断日志绝不因序列化失败而中断业务
            msg += " detail=<unserializable>"
    logger.log(level, msg)


# ── httpcore 内部快照 ──────────────────────────────────────────────────────

def _socket_of(connection: Any) -> Any:
    """从 httpcore 连接对象里挖出底层 socket（挖不到返回 None）。"""
    stream = getattr(connection, "_network_stream", None)
    fn = getattr(stream, "get_extra_info", None)
    if callable(fn):
        try:
            sock = fn("socket")
        except Exception:  # noqa: BLE001
            sock = None
        if sock is not None:
            return sock
    # 兜底：AsyncIOStream -> StreamReader/Writer -> transport socket
    try:
        inner = getattr(stream, "_stream", None)
        transport = getattr(inner, "_transport", None)
        if transport is not None:
            return transport.get_extra_info("socket")
    except Exception:  # noqa: BLE001
        pass
    return None


def _tcp_table() -> Dict[str, Dict[str, Any]]:
    """解析 ``/proc/net/tcp{,6}``：socket inode -> {state, rx_queue, tx_queue}。

    httpcore 只管「认为连接可用」；真正决定卡不卡的是内核 TCP 状态与
    ``Recv-Q``（有数据但没人读 = 应用层没人 recv）。这里把两者对上号。
    """
    table: Dict[str, Dict[str, Any]] = {}
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path, "r", encoding="ascii", errors="replace") as fh:
                next(fh, None)  # header
                for line in fh:
                    parts = line.split()
                    if len(parts) < 10:
                        continue
                    try:
                        # local_address 是 hex ip:port；tx_queue:rx_queue 是 hex
                        tx_rx = parts[4].split(":")
                        table[parts[9]] = {
                            "state": _TCP_STATES.get(parts[3], parts[3]),
                            "tx_queue": int(tx_rx[0], 16) if len(tx_rx) > 0 else None,
                            "rx_queue": int(tx_rx[1], 16) if len(tx_rx) > 1 else None,
                        }
                    except (ValueError, IndexError):
                        continue
        except (OSError, IOError):
            continue
    return table


# /proc/net/tcp 的 st 列（RFC 793 状态编码，十六进制）
_TCP_STATES = {
    "01": "ESTAB",
    "02": "SYN_SENT",
    "03": "SYN_RECV",
    "04": "FIN_WAIT1",
    "05": "FIN_WAIT2",
    "06": "TIME_WAIT",
    "07": "CLOSE",
    "08": "CLOSE_WAIT",
    "09": "LAST_ACK",
    "0A": "LISTEN",
    "0B": "CLOSING",
}


def _socket_info(sock: Any, tcp: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """socket 的 fd / inode / TCP 状态 + 队列（尽力而为，失败字段略）。"""
    info: Dict[str, Any] = {}
    try:
        fd = sock.fileno()
        info["fd"] = fd
        if fd < 0:
            return info
        try:
            info["inode"] = os.fstat(fd).st_ino
        except OSError:
            pass
        if tcp is None:
            tcp = _tcp_table()
        row = tcp.get(str(info.get("inode"))) if info.get("inode") else None
        if row:
            info.update(row)
    except Exception:  # noqa: BLE001 - 诊断信息缺失不影响主流程
        pass
    return info


def _semaphore_state(sem: Any):
    """读 httpcore 的 ``_max_streams_semaphore`` 余量与等待者数量。

    httpcore 1.0.x 把它包在自己的 ``AsyncSemaphore`` 里（``_bound`` +
    ``_anyio_semaphore``），anyio>=4.16 的 Semaphore 才有 ``value`` /
    ``statistics()``；旧版是 ``_value`` / ``_waiters``。两条路径都读。
    """
    target = sem
    inner = getattr(sem, "_anyio_semaphore", None)
    if inner is None:
        inner = getattr(sem, "_trio_semaphore", None)
    if inner is not None:
        target = inner
    value = getattr(target, "value", None)
    if value is None:
        value = getattr(target, "_value", None)
    waiters = None
    stats = getattr(target, "statistics", None)
    if callable(stats):
        try:
            waiters = getattr(stats(), "waiters", None)
        except Exception:  # noqa: BLE001
            waiters = None
    if waiters is None:
        try:
            waiters = len(getattr(target, "_waiters", ()) or ())
        except TypeError:
            waiters = None
    return value, waiters


def _h2_detail(conn: Any) -> Dict[str, Any]:
    """一条 httpcore 连接的 HTTP/2 流槽与连接状态。"""
    out: Dict[str, Any] = {}
    state = getattr(conn, "_state", None)
    if state is not None:
        out["state"] = getattr(state, "name", state)
    try:
        h2_state = conn._h2_state  # noqa: SLF001 - 只读诊断
        out["h2"] = getattr(getattr(h2_state, "state_machine", None), "state", None).name
        out["open_out"] = h2_state.open_outbound_streams
        out["open_in"] = h2_state.open_inbound_streams
        out["inbound_window"] = getattr(h2_state, "inbound_flow_control_window", None)
        out["outbound_window"] = getattr(h2_state, "outbound_flow_control_window", None)
        # 服务端声明的并发上限（httpcore 的 _max_streams 就是它的副本）
        try:
            remote = h2_state.remote_settings
            out["server_max_streams"] = remote.max_concurrent_streams
        except Exception:  # noqa: BLE001
            pass
        # 我们这侧仍「开着」的 stream id（泄漏判定：正常流结束后应为空）
        try:
            out["tracked_streams"] = sorted(getattr(conn, "_events", {}) or {})
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
    sem = getattr(conn, "_max_streams_semaphore", None)
    if sem is not None:
        try:
            value, waiters = _semaphore_state(sem)
            out["slots_available"] = value
            out["slot_waiters"] = waiters
        except Exception:  # noqa: BLE001
            pass
    out["max_streams"] = getattr(conn, "_max_streams", None)
    out["requests"] = getattr(conn, "_request_count", None)
    if getattr(conn, "_connection_terminated", None) is not None:
        out["terminated"] = True
    if getattr(conn, "_read_exception", None) is not None:
        out["read_exception"] = repr(getattr(conn, "_read_exception"))
    if getattr(conn, "_write_exception", None) is not None:
        out["write_exception"] = repr(getattr(conn, "_write_exception"))
    return out


def describe_client(client: Any, *, tcp: Optional[Dict[str, Dict[str, Any]]] = None,
                    include_sockets: bool = True) -> Dict[str, Any]:
    """一个 ``httpx.AsyncClient`` 的池 / h2 流槽 / socket 状态（只读）。"""
    entry = _entry_of(client)
    out: Dict[str, Any] = {
        "label": entry.label if entry is not None else "unregistered",
        "closed": bool(getattr(client, "is_closed", False)),
    }
    if entry is not None:
        out.update({
            "age_s": round(time.monotonic() - entry.created_at, 1),
            "sends": entry.sends,
            "active_sends": entry.active_sends,
            "streams": entry.streams,
            "active_streams": entry.active_streams,
            "last_send_ms": entry.last_send_ms,
        })
    try:
        pool = client._transport._pool  # noqa: SLF001
    except Exception:  # noqa: BLE001
        pool = None
    conns = list(getattr(pool, "_connections", ()) or ())
    out["pool_connections"] = len(conns)
    out["pool"] = []
    for conn in conns:
        row: Dict[str, Any] = {}
        origin = getattr(conn, "_origin", None)
        if origin is not None:
            try:
                row["origin"] = str(origin)
            except Exception:  # noqa: BLE001
                pass
        inner = getattr(conn, "_connection", None)
        if inner is not None:
            if hasattr(inner, "_h2_state"):
                row.update(_h2_detail(inner))
            else:
                # HTTP/1.1：没有流槽，只有「是否被占用」
                row["state"] = getattr(getattr(inner, "_state", None), "name",
                                       getattr(inner, "_state", None))
                row["requests"] = getattr(inner, "_request_count", None)
            if include_sockets:
                sock = _socket_of(inner)
                if sock is not None:
                    row["socket"] = _socket_info(sock, tcp)
        else:
            row["connection"] = "none(TCP not established)"
        out["pool"].append(row)
    return out


def snapshot(*, include_clients: bool = True, include_sockets: bool = True,
             max_clients: int = 8) -> Dict[str, Any]:
    """完整进程快照（给诊断入口 / SIGUSR1 用；不要在请求热路径里调用）。"""
    snap: Dict[str, Any] = {"counters": counters(), "ts": time.time(),
                            "runtime": runtime_detail()}
    if not include_clients:
        return snap
    tcp: Optional[Dict[str, Dict[str, Any]]] = _tcp_table() if include_sockets else None
    with _clients_lock:
        clients = list(_clients.items())
    rows: List[Dict[str, Any]] = []
    for client, _entry in clients[:max_clients]:
        try:
            rows.append(describe_client(client, tcp=tcp, include_sockets=include_sockets))
        except Exception as exc:  # noqa: BLE001 - 诊断失败不能影响业务
            rows.append({"error": repr(exc)})
    snap["clients"] = rows
    return snap


def runtime_detail() -> Dict[str, Any]:
    """线程 / 线程池 / anyio 限流器的即时读数。

    为什么放进快照：``client.send`` 里唯一**可能超出 httpx timeout** 的建连
    环节是 DNS（anyio 的 ``getaddrinfo`` 走线程池）；线程池被占满时
    ``connect`` 的 10s 预算会被拖长。卡死现场需要能一眼看出「线程/限流器满」。
    """
    out: Dict[str, Any] = {}
    try:
        # 优先用 Python 线程名（threading.enumerate）：CPython/WSL 下
        # /proc/<tid>/comm 对 Python 线程一律是 "python"，分不出谁是谁。
        import threading as _threading
        py_names: Dict[str, int] = {}
        for th in _threading.enumerate():
            key = (th.name or "?")[:32]
            py_names[key] = py_names.get(key, 0) + 1
        out["threads_total"] = sum(py_names.values())
        out["threads_by_name"] = dict(
            sorted(py_names.items(), key=lambda kv: -kv[1])[:12])
    except Exception:  # noqa: BLE001
        pass
    try:
        names: Dict[str, int] = {}
        base = "/proc/%d/task" % os.getpid()
        for tid in os.listdir(base):
            try:
                with open("%s/%s/comm" % (base, tid), "r", encoding="ascii",
                          errors="replace") as fh:
                    name = fh.read().strip()
            except OSError:
                continue
            # 去掉尾部编号（uvloop_3 / AnyIO worker thread 12）
            key = name.split("_")[0] if name.startswith("uvloop") else name
            key = key[:28]
            names[key] = names.get(key, 0) + 1
        out["os_thread_comm"] = dict(
            sorted(names.items(), key=lambda kv: -kv[1])[:12])
    except Exception:  # noqa: BLE001
        pass
    try:
        import anyio.to_thread  # 局部导入：仅诊断时用到
        limiter = anyio.to_thread.current_default_thread_limiter()
        st = limiter.statistics()
        out["anyio_thread_limiter"] = {
            "total_tokens": getattr(st, "total_tokens", None),
            "borrowed_tokens": getattr(st, "borrowed_tokens", None),
        }
    except Exception:  # noqa: BLE001
        pass
    try:
        import asyncio
        loop = asyncio.get_running_loop()
        ex = getattr(loop, "_default_executor", None)
        if ex is not None:
            out["asyncio_default_executor_threads"] = len(
                getattr(ex, "_threads", ()) or ())
    except Exception:  # noqa: BLE001
        pass
    # 日志通道自检：uvicorn 的 dictConfig 若 disable_existing_loggers=True，
    # 会在「模块导入期创建」的 logger（如本模块）上置 disabled=True，
    # 表现为「计数有值但日志一条没有」。把状态放进快照，免得下次再猜。
    try:
        import logging as _logging
        root = _logging.getLogger()
        out["logging"] = {
            "diag_logger_disabled": logger.disabled,
            "diag_logger_effective_level": logger.getEffectiveLevel(),
            "root_level": root.level,
            "root_handlers": len(root.handlers),
        }
    except Exception:  # noqa: BLE001
        pass
    return out


def health_view() -> Dict[str, Any]:
    """``/health`` 里附带的精简视图：只有计数 + 每个 client 的流槽，无地址。"""
    snap: Dict[str, Any] = {"counters": counters()}
    try:
        tcp = _tcp_table()
        with _clients_lock:
            clients = list(_clients.items())
        rows = []
        for client, _entry in clients[:_MAX_CLIENTS_IN_LOG]:
            d = describe_client(client, tcp=tcp, include_sockets=True)
            for row in d.get("pool", ()):
                row.pop("origin", None)  # 不在公开探活里暴露上游地址
            rows.append(d)
        snap["clients"] = rows
    except Exception:  # noqa: BLE001
        snap["clients"] = []
    return snap


def reset_for_tests() -> None:
    """测试用：清零计数（生产代码不调用）。"""
    with _c.lock:
        _c.inflight_streams = 0
        _c.send_waiting = 0
        _c.streams_total = 0
        _c.sends_total = 0
        _c.send_timeouts = 0
        _c.stream_errors = 0
        _c.rebuilds = 0
        _c.peak_inflight = 0
        _c.peak_send_waiting = 0
        _c.streams_done_marker = 0
        _c.streams_eof = 0
        _c.streams_abnormal = 0
        _c.header_timeout_retries = 0
        _c.upstream_header_timeouts = 0
    with _clients_lock:
        _clients.clear()
