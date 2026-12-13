"""FeClaw LLM 流卡死诊断钩子（PYTHONPATH 注入，不改业务代码）。

CPython 启动时自动导入本模块（只要所在目录在 ``PYTHONPATH`` 里）。
只注册信号处理，不改变任何业务行为：

    kill -USR1 <uvicorn pid>

会把下面三样东西一次性写进 ``$FECLAW_DIAG_DUMP``（默认 /tmp/dl8088.log）：

1. 所有 OS 线程的 faulthandler 栈（看主线程是不是真在跑事件循环）；
2. 所有 asyncio task 的 coroutine 栈（**关键**：卡在
   ``_max_streams_semaphore.acquire`` / ``anyio.Lock`` / ``getaddrinfo`` /
   ``read`` 一眼就能看出来）；
3. ``services.llm_diag.snapshot()``：在飞流数、send 等待数、每个共享
   client 的连接池、HTTP/2 流槽余量、socket 的 TCP 状态与 Recv-Q。

注意：信号处理在 CPython 主线程的两个字节码之间执行；若主线程正阻塞在
C 扩展里（如 sqlite），会推迟到返回字节码时才执行 —— 这本身也是一条线索。
"""

import asyncio
import faulthandler
import json
import os
import signal
import sys
import threading
import time

_DUMP_PATH = os.environ.get("FECLAW_DIAG_DUMP", "/tmp/dl8088.log")


def _write(text: str) -> None:
    try:
        with open(_DUMP_PATH, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
            fh.flush()
    except Exception:
        try:
            sys.stderr.write(text)
            sys.stderr.flush()
        except Exception:
            pass


def _dump(signum, frame):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    _write(
        "\n########## DIAG signal=%s at %s pid=%s thread=%s ##########\n"
        % (signum, stamp, os.getpid(), threading.current_thread().name)
    )
    try:
        with open(_DUMP_PATH, "a", encoding="utf-8", errors="replace") as fh:
            faulthandler.dump_traceback(file=fh, all_threads=True)
    except Exception:
        pass

    loop = None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        pass
    _write("########## ASYNCIO TASKS (loop=%r) ##########\n" % (loop,))
    if loop is not None:
        try:
            tasks = asyncio.all_tasks(loop)
        except Exception:
            tasks = []
        _write("########## %d task(s) ##########\n" % len(tasks))
        for idx, task in enumerate(tasks):
            try:
                head = (
                    "\n--- task[%d] name=%s state=%s done=%s cancelled=%s\n"
                    "    coro=%r\n"
                    % (idx, task.get_name(), getattr(task, "_state", "?"),
                       task.done(), task.cancelled(), task.get_coro())
                )
                _write(head)
                frames = task.get_stack(limit=40)
                for fr in frames:
                    code = fr.f_code
                    _write(
                        "      File \"%s\", line %s, in %s\n"
                        % (code.co_filename, fr.f_lineno, code.co_name)
                    )
                # 非当前协程的 await 链（task.get_stack 在挂起时可能为空）
                coro = task.get_coro()
                seen = 0
                while coro is not None and seen < 40:
                    cr = getattr(coro, "cr_frame", None)
                    if cr is None:
                        break
                    _write(
                        "      [chain] File \"%s\", line %s, in %s\n"
                        % (cr.f_code.co_filename, cr.f_lineno, cr.f_code.co_name)
                    )
                    coro = getattr(coro, "cr_await", None)
                    seen += 1
            except Exception as exc:  # 诊断代码绝不打断业务
                _write("    <dump failed: %r>\n" % (exc,))

    # 进程内 LLM 流/连接池快照（只读）
    try:
        from services import llm_diag  # noqa: WPS433 - 延迟导入，避免启动期副作用
        snap = llm_diag.snapshot(include_clients=True, include_sockets=True)
        _write("########## LLM DIAG SNAPSHOT ##########\n")
        _write(json.dumps(snap, ensure_ascii=False, indent=2, default=str) + "\n")
    except Exception as exc:
        _write("########## LLM DIAG SNAPSHOT unavailable: %r ##########\n" % (exc,))
    _write("########## END DIAG ##########\n")


try:
    signal.signal(signal.SIGUSR1, _dump)
    signal.signal(signal.SIGUSR2, _dump)
except Exception:
    pass

try:
    faulthandler.enable()
except Exception:
    pass
