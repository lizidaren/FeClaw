# -*- coding: utf-8 -*-
"""顺序 chat 浸泡探针：复现「第 N 次 chat 卡死」并抓进程内计数。

它做四件事（全部只读，除发 chat 本身）：

1. 注册一个**独立账号**（+ 一个 classic agent），避免污染既有会话；
2. 顺序发 N 条 chat（默认 12–20 条），**每条请求前后**各取一次
   ``GET /health`` 的 ``llm`` 段（在飞流数 / send 等待数 / h2 流槽 / Recv-Q）；
3. chat 进行中每 2s 采样一次 ``/health``，形成「流内时间序列」；
4. 一旦某条 chat 静默超过 ``--stall-after`` 秒（默认 45s），立即：
   - 再次取 ``/health``；
   - 对 uvicorn 主进程发 ``SIGUSR1``（需要实例带 ``scripts/diag/sitecustomize.py``
     启动，会把 asyncio 任务栈 + ``services.llm_diag.snapshot()`` 写进
     ``$FECLAW_DIAG_DUMP``）；
   - 记录 ``ss -tnp`` 里属于该进程的每条 TCP 连接（含 Recv-Q/状态）。

用法（WSL 内）::

    /opt/feclaw-venv/bin/python scripts/diag/llm_stream_soak.py soak 16 \
        --base http://127.0.0.1:8088 \
        --out /mnt/c/.../notes/refactor/verify/stream-slots/raw/soak-01.jsonl \
        --dump-log /tmp/dl8088.log

输出：JSONL，一行一个 chat（``{"i":..., "health_before":..., "samples":[...],
"health_after":..., "stall": {...}}``）；stall 现场的 /health 与 ss 原文
另存为 ``<out>.stall-<i>.txt``。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import signal
import string
import subprocess
import sys
import threading
import time
from pathlib import Path

import requests

DEFAULT_BASE = os.environ.get("FECLAW_E2E_BASE_URL", "http://127.0.0.1:8088").rstrip("/")

# 默认真实对话脚本：短答 → 长答 → 工具调用 → 指代追问（让历史与后台记忆
# 提取都真正跑起来，而不是每次都是一条独立短消息）。
DEFAULT_TURNS = [
    "只回复两个字：PONG",
    "用 400 字左右介绍一下 HTTP/2 多路复用，直接给正文，不要列提纲。",
    "请用 file_write 工具把「备忘：周会改到周四」写进 /workspace/agent/memo.md，完成后告诉我。",
    "我刚才让你写进文件的那句话是什么？",
    "再说一遍上一条消息的主要内容（不要用工具）。",
    "用 300 字总结我们前面聊过的内容。",
]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def rand(n=6):
    return "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(n))


def find_pid(port):
    """按 cmdline 找 ``uvicorn main:app --port <port>`` 的 pid。"""
    for p in os.listdir("/proc"):
        if not p.isdigit():
            continue
        try:
            cmd = open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if "uvicorn" in cmd and "main:app" in cmd and f"--port {port}" in cmd:
            return int(p)
    return None


def health(base, timeout=3):
    t0 = time.time()
    try:
        r = requests.get(base + "/health", timeout=timeout)
        body = r.json()
        return {"ms": round((time.time() - t0) * 1000, 1), "status": r.status_code,
                "llm": body.get("llm")}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}",
                "ms": round((time.time() - t0) * 1000, 1)}


def ss_snapshot(pid):
    try:
        out = subprocess.run(["ss", "-tnp"], capture_output=True, text=True, timeout=5).stdout
    except Exception as exc:  # noqa: BLE001
        return f"<ss failed: {exc}>"
    keep = []
    for line in out.splitlines():
        if f"pid={pid}" in line or "Local" in line:
            keep.append(line)
    return "\n".join(keep)


class Api:
    def __init__(self, base):
        self.base = base
        self.s = requests.Session()
        self.s.headers.update({
            "Origin": base, "Referer": base + "/login", "Content-Type": "application/json",
        })

    def post(self, path, **kw):
        kw.setdefault("timeout", 120)
        return self.s.post(self.base + path, **kw)


def make_user(base, tag):
    api = Api(base)
    user = f"soak_{tag}_{rand()}"
    r = api.post("/api/user/register", json={"username": user, "password": "pw123456"})
    if r.status_code not in (200, 201):
        raise RuntimeError(f"register {r.status_code}: {r.text[:200]}")
    r = api.post("/api/user/login", json={"username": user, "password": "pw123456"})
    if r.status_code != 200:
        raise RuntimeError(f"login {r.status_code}: {r.text[:200]}")
    api.s.headers["X-CSRF-Token"] = r.json().get("csrf_token") or ""
    r = api.post("/api/console/agents", json={"name": "SOAK-" + tag, "agent_mode": "classic"})
    if r.status_code != 200:
        raise RuntimeError(f"create_agent {r.status_code}: {r.text[:300]}")
    h = r.json()["agent"]["hash"]
    t0 = time.time()
    r = api.post(f"/api/console/agents/by-hash/{h}/initialize", json={}, timeout=300)
    log(f"  agent init {tag} hash={h} status={r.status_code} in {time.time()-t0:.1f}s")
    return api, user, h


def chat_tracked(api, agent_hash, text, *, i, stall_after, dump_log, pid, base,
                 session_id=None, channel="web", dump_slow=0.0):
    """发一条 chat，边读 SSE 边采样 /health；静默过久则抓现场。"""
    body = {"content": text, "channel": channel, "agent_hash": agent_hash,
            "client_request_id": f"soak-{int(time.time()*1000)}-{rand(3)}"}
    if session_id:
        body["session_id"] = session_id
    rec = {"i": i, "text": text, "t0": time.time(), "events": [],
           "samples": [], "stall": None}
    done = threading.Event()
    state = {"terminal": None, "error": None, "ttft": None, "silence_since": time.time(),
             "last_event_at": time.time(), "n_token": 0}

    def reader():
        try:
            t_start = time.time()
            r = api.post("/api/chat/stream", json=body, stream=True, timeout=(15, 300))
            rec["http"] = r.status_code
            if r.status_code != 200:
                state["error"] = f"http_{r.status_code}: {r.text[:300]}"
                return
            cur = None
            for line in r.iter_lines(decode_unicode=False):
                now = time.time()
                if line is None:
                    continue
                sl = line.decode("utf-8", errors="replace")
                if sl.startswith("event:"):
                    cur = sl.split(":", 1)[1].strip()
                    state["last_event_at"] = now
                    if cur == "token":
                        state["n_token"] += 1
                        if state["ttft"] is None:
                            state["ttft"] = round(now - t_start, 2)
                    elif cur not in ("token",):
                        rec["events"].append([round(now - t_start, 2), cur, ""])
                    if cur in ("done", "error", "terminal", "failed"):
                        state["terminal"] = cur
                elif sl.startswith("data:"):
                    data = sl[5:].strip()
                    if cur in ("done", "error", "terminal", "failed"):
                        state["terminal_data"] = data[:600]
                    elif cur == "token" and len(data) <= 300:
                        pass
        except Exception as exc:  # noqa: BLE001
            state["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            done.set()

    th = threading.Thread(target=reader, daemon=True)
    th.start()

    stalled = False
    slow_dumped = False
    t0 = time.time()
    while not done.is_set():
        time.sleep(1.0)
        now = time.time()
        if int(now - t0) % 3 == 0:
            rec["samples"].append({"t": round(now - t0, 1), "health": health(base)})
        idle = now - state["last_event_at"]
        if (dump_slow and not slow_dumped and state["terminal"] is None
                and idle >= dump_slow):
            slow_dumped = True
            rec.setdefault("slow_dumps", []).append({
                "at_s": round(now - t0, 1), "idle_s": round(idle, 1),
                "health": health(base),
            })
            log(f"  .. slow i={i} idle={idle:.0f}s — SIGUSR1 pid={pid} (no stall yet)")
            if pid:
                try:
                    os.kill(pid, signal.SIGUSR1)
                except Exception:  # noqa: BLE001
                    pass
        if not stalled and idle >= stall_after and state["terminal"] is None:
            stalled = True
            rec["stall"] = {
                "at_s": round(now - t0, 1),
                "idle_s": round(idle, 1),
                "pid": pid,
                "health": health(base),
                "ss": ss_snapshot(pid) if pid else "<no pid>",
            }
            log(f"  !! stall i={i} idle={idle:.0f}s — SIGUSR1 pid={pid}")
            if pid:
                try:
                    os.kill(pid, signal.SIGUSR1)
                except Exception as exc:  # noqa: BLE001
                    rec["stall"]["signal_error"] = repr(exc)
            if dump_log:
                try:
                    rec["stall"]["dump_tail"] = Path(dump_log).read_text(
                        encoding="utf-8", errors="replace")[-20000:]
                except Exception as exc:  # noqa: BLE001
                    rec["stall"]["dump_error"] = repr(exc)
        if now - t0 > 330 and not done.is_set():
            rec["hard_timeout"] = True
            break
    th.join(timeout=5)

    rec["ttft"] = state["ttft"]
    rec["n_token"] = state["n_token"]
    rec["terminal"] = state["terminal"]
    rec["terminal_data"] = state.get("terminal_data")
    rec["error"] = state["error"]
    rec["total"] = round(time.time() - t0, 2)
    return rec


def cmd_soak(args):
    base = args.base
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    pid = args.pid or find_pid(args.port)
    log(f"base={base} pid={pid} dump_log={args.dump_log}")
    api, user, h = make_user(base, args.tag)
    session_id = None
    if args.session:
        r = api.post("/api/chat/sessions", json={"agent_hash": h})
        if r.status_code == 200:
            session_id = r.json().get("session_id")
        else:
            log(f"  create_session failed {r.status_code}: {r.text[:200]}")
    log(f"  user={user} agent={h} session={session_id}")
    # POST /api/chat/sessions 建的会话 topic 前缀是 [mobile]；stream 端按
    # channel 校验会话归属，所以带上同一个 channel 才不会 404 Session not found。
    channel = "mobile" if session_id else "web"
    prompts = [p for p in (args.prompts or "").split("|") if p] or DEFAULT_TURNS
    recs = []
    with out.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"_meta": {"base": base, "pid": pid, "user": user,
                                       "agent": h, "session": session_id,
                                       "started": time.strftime("%F %T"),
                                       "n": args.n}}, ensure_ascii=False) + "\n")
        for i in range(1, args.n + 1):
            hb = health(base)
            t0 = time.time()
            text = args.text or prompts[(i - 1) % len(prompts)]
            rec = chat_tracked(api, h, text, i=i, stall_after=args.stall_after,
                               dump_log=args.dump_log, pid=pid, base=base,
                               session_id=session_id, channel=channel,
                               dump_slow=args.dump_slow)
            rec["health_before"] = hb
            rec["health_after"] = health(base)
            rec["wall"] = round(time.time() - t0, 2)
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            recs.append(rec)
            log(f"chat #{i}: ttft={rec['ttft']} total={rec['total']} "
                f"tokens={rec['n_token']} terminal={rec['terminal']} "
                f"err={rec['error']} stall={'YES' if rec['stall'] else 'no'}")
            if rec["stall"]:
                _write_stall(out, i, rec)
                if not args.keep_going:
                    log("stall captured; stopping (use --keep-going to continue)")
                    break
            time.sleep(args.gap)
    log(f"done; wrote {out}")


def _write_stall(out: Path, i: int, rec):
    p = Path(str(out) + f".stall-{i}.txt")
    with p.open("a", encoding="utf-8") as fh:
        fh.write(f"=== Chat #{i} stall at {time.strftime('%F %T')} ===\n")
        fh.write(json.dumps(rec["stall"], ensure_ascii=False, indent=2) + "\n")
        for s in rec["samples"][-4:]:
            fh.write(f"\n--- sample t={s['t']} ---\n")
            fh.write(json.dumps(s["health"], ensure_ascii=False, indent=2) + "\n")
    log(f"  stall evidence: {p}")


def cmd_health(args):
    print(json.dumps(health(args.base, timeout=10), ensure_ascii=False, indent=2))


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("soak")
    s.add_argument("n", type=int)
    s.add_argument("--base", default=DEFAULT_BASE)
    s.add_argument("--port", type=int, default=8088)
    s.add_argument("--pid", type=int, default=0)
    s.add_argument("--out", required=True)
    s.add_argument("--dump-log", default="/tmp/dl8088.log")
    s.add_argument("--tag", default="s1")
    s.add_argument("--gap", type=float, default=0.5)
    s.add_argument("--stall-after", type=float, default=45.0)
    s.add_argument("--dump-slow", type=float, default=0.0,
                   help="无 SSE 事件超过 N 秒就 SIGUSR1 抓一次栈（0=关）")
    s.add_argument("--text", default="", help="固定文案；空=按内置多轮脚本轮换")
    s.add_argument("--prompts", default="", help="用 | 分隔的轮换文案")
    s.add_argument("--session", action="store_true",
                   help="先建会话，所有轮次落在同一 session（触发后台记忆/画像提取）")
    s.add_argument("--keep-going", action="store_true")
    s.set_defaults(fn=cmd_soak)
    h = sub.add_parser("health")
    h.add_argument("--base", default=DEFAULT_BASE)
    h.set_defaults(fn=cmd_health)
    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
