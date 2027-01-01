"""AGSX 远程沙箱服务（E2B 协议兼容）—— 每个 agent 一台持久「临时服务器」。

设计要点
--------
* **主路径**：``SANDBOX_BACKEND == "agsx"`` 时 bash 工具优先走这里；任何失败
  （未配置 / 配额守卫 / create / connect / 执行异常）都返回 ``None``，由调用方
  回退到本机 bwrap 路径。异常绝不冒泡炸掉 bash。
* **每 agent 一台**：跨 turn / 跨会话复用，状态记在 ``agent_sandboxes``；
  ``/workspace`` 由 AGSX 存储模板 ``feclaw-agent-workspace`` 按复用键
  ``metadata.agent_hash`` 挂载 COS ``agents/<hash>/workspace``（不再传
  ``x-mounts``），其余路径是沙箱草稿纸。
* **挂载金丝雀自检（威胁模型）**：``x-mounts 漏传 → 挂到整棵 feclaw/agents →
  跨 agent 读写；本检查在首次执行前拦下``。create 成功以及 paused 恢复后，
  对比 VFS ``/workspace`` 顶层条目与沙箱 ``ls -1 /workspace``，不等即 kill、
  标 dead 并回退 bwrap。
* **空闲策略**：无后台进程空闲 ``AGSX_IDLE_PAUSE_SECONDS`` → ``pause``；
  有后台进程 → 保持 running（不 pause，因为 pause 会冻结后台进程）；
  paused 超过 ``AGSX_PAUSED_RETENTION_SECONDS`` → ``kill``。sweeper 是主逻辑，
  create 时带 ``lifecycle.on_timeout=pause`` 作为 AGSX 侧兜底。
* **e2b SDK lazy import**：没装 ``e2b-code-interpreter`` 也能启动服务；此时
  ``is_enabled()`` 仍可能为 True，但首次 ``_get_sandbox_cls()`` 失败会按异常处理
  返回 ``None``（回退 bwrap）。
* **计数组件**：事件写入 ``sandbox_events``，只存元数据（状态迁移 / 耗时 / gap /
  小 detail），**绝不写命令正文或输出**。
"""

from __future__ import annotations

import logging
import math
import os
import shlex
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from config import settings
from models.agent_sandbox import AgentSandbox, SandboxEvent
from models.database import SessionLocal

logger = logging.getLogger(__name__)

# 与 models.agent_sandbox 对齐（服务层内部使用）。
_ACTIVE_STATES = ("running", "paused")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass
class AgsxResult:
    """一次 AGSX 执行结果（与 bwrap 路径的格式约定对齐）。"""

    stdout: str = ""
    stderr: str = ""
    exit_code: Optional[int] = 0
    timed_out: bool = False
    sandbox_id: str = ""
    pid: Optional[int] = None
    log_path: Optional[str] = None


def _get_sandbox_cls():
    """延迟加载 e2b SDK 的 ``Sandbox`` 类；未安装时抛 ImportError。"""
    # SDK 在创建/连接时读环境变量；从 settings 注入（不写死、不落库）。
    if getattr(settings, "AGSX_E2B_DOMAIN", ""):
        os.environ["E2B_DOMAIN"] = settings.AGSX_E2B_DOMAIN
    if getattr(settings, "AGSX_API_KEY", ""):
        os.environ["E2B_API_KEY"] = settings.AGSX_API_KEY
    from e2b_code_interpreter import Sandbox
    return Sandbox


class AgsxSandboxService:
    """AGSX 沙箱单例服务（线程安全）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._agent_locks: Dict[str, threading.Lock] = {}

    # ── 配置 / 状态 ─────────────────────────────────────────────────────

    def backend_is_agsx(self) -> bool:
        return str(getattr(settings, "SANDBOX_BACKEND", "bwrap") or "bwrap") == "agsx"

    def is_configured(self) -> bool:
        return bool(
            getattr(settings, "AGSX_E2B_DOMAIN", "")
            and getattr(settings, "AGSX_API_KEY", "")
            and getattr(settings, "AGSX_TEMPLATE", "")
        )

    def is_enabled(self) -> bool:
        return self.backend_is_agsx() and self.is_configured()

    def _agent_lock(self, agent_hash: str) -> threading.Lock:
        with self._lock:
            lock = self._agent_locks.get(agent_hash)
            if lock is None:
                lock = threading.Lock()
                self._agent_locks[agent_hash] = lock
            return lock

    # ── 事件 / 状态辅助 ────────────────────────────────────────────────

    @staticmethod
    def _add_event(
        db,
        *,
        event: str,
        agent_hash: Optional[str] = None,
        state_before: Optional[str] = None,
        state_after: Optional[str] = None,
        duration_ms: Optional[int] = None,
        gap_seconds: Optional[int] = None,
        detail: Optional[dict] = None,
    ) -> None:
        try:
            db.add(SandboxEvent(
                ts=_utcnow(),
                agent_hash=agent_hash,
                event=event,
                state_before=state_before,
                state_after=state_after,
                duration_ms=duration_ms,
                gap_seconds=gap_seconds,
                detail=detail or {},
            ))
            db.commit()
        except Exception as exc:  # 记账失败不能影响主流程
            logger.warning("[AGSX] record event %s failed: %s", event, type(exc).__name__)
            try:
                db.rollback()
            except Exception:
                pass

    @classmethod
    def _record_event(cls, agent_hash: Optional[str], event: str, **kwargs) -> None:
        db = SessionLocal()
        try:
            cls._add_event(db, event=event, agent_hash=agent_hash, **kwargs)
        finally:
            db.close()

    @staticmethod
    def _state_counts(db) -> Dict[str, int]:
        from sqlalchemy import func
        counts = {"running": 0, "paused": 0, "dead": 0}
        rows = db.query(
            AgentSandbox.state, func.count(AgentSandbox.agent_hash)
        ).group_by(AgentSandbox.state).all()
        for state, cnt in rows:
            if state in counts:
                counts[state] = int(cnt or 0)
        return counts

    @staticmethod
    def _cas_state(agent_hash: str, expected_state: str, **fields) -> bool:
        """简单 CAS：仅当当前 state == expected 时更新。"""
        db = SessionLocal()
        try:
            n = db.query(AgentSandbox).filter(
                AgentSandbox.agent_hash == agent_hash,
                AgentSandbox.state == expected_state,
            ).update(fields, synchronize_session=False)
            db.commit()
            return n > 0
        except Exception as exc:
            logger.warning("[AGSX] cas %s failed: %s", agent_hash, type(exc).__name__)
            try:
                db.rollback()
            except Exception:
                pass
            return False
        finally:
            db.close()

    # ── 沙箱创建 / 恢复 ────────────────────────────────────────────────

    def _ensure_workspace_dir(self, agent_hash: str) -> None:
        """确保 COS 上 ``{STORAGE_PREFIX}agents/<hash>/workspace/`` 存在。

        存储模板不会自动建目录（自动创建仍在规划中），目录需先在 COS 存在。
        """
        try:
            from services.virtual_filesystem import VirtualFileSystem
            vfs = VirtualFileSystem(agent_hash=agent_hash)
            result = vfs.mkdir("/workspace", parents=True)
            if isinstance(result, str) and result.startswith("Error:"):
                logger.warning("[AGSX] mkdir /workspace via VFS returned: %s", result)
        except Exception as exc:
            logger.warning("[AGSX] ensure workspace dir failed for %s: %s", agent_hash, exc)
            # 兜底：直接写一个 marker object，保证目录前缀在 COS 存在。
            try:
                from services.file_storage import create_file_storage
                storage = create_file_storage(mode=getattr(settings, "STORAGE_MODE", "auto"))
                prefix = getattr(settings, "STORAGE_PREFIX", "feclaw/") or "feclaw/"
                storage.put_object(
                    f"{prefix}agents/{agent_hash}/workspace/.keep", b""
                )
            except Exception as exc2:
                logger.warning("[AGSX] workspace marker fallback failed for %s: %s",
                               agent_hash, exc2)

    def _verify_workspace_mount(self, sb, agent_hash: str) -> bool:
        """金丝雀自检：确认沙箱 ``/workspace`` 只挂到该 agent 的 VFS 目录。

        威胁模型：``x-mounts`` 漏传 / 模板配置被改 → 沙箱挂到整棵
        ``feclaw/agents`` → 跨 agent 读写；本检查在首次执行前拦下。

        对比两边顶层非隐藏条目（顺序无关）：
        * 服务端预期：``VirtualFileSystem(agent_hash).ls("/workspace", oneline=True)``
        * 沙箱实际：``ls -1 /workspace``（不带 ``-A``，同样忽略隐藏条目）

        不一致或任一步出错 → kill 沙箱、DB 标 dead、记 ``mount_guard`` 事件，
        返回 ``False``（调用方照旧回退 bwrap）。异常不冒泡。
        """
        expected: set = set()
        got: set = set()
        reason: Optional[str] = None
        try:
            from services.virtual_filesystem import VirtualFileSystem
            vfs = VirtualFileSystem(agent_hash=agent_hash)
            expected_raw = vfs.ls("/workspace", oneline=True)
            if not isinstance(expected_raw, str) or expected_raw.startswith("Error:"):
                reason = "vfs_ls_failed"
            else:
                expected = {
                    line.strip() for line in expected_raw.splitlines() if line.strip()
                }
                res = sb.commands.run("ls -1 /workspace", cwd="/", timeout=10)
                if getattr(res, "exit_code", 1) != 0:
                    reason = "sandbox_ls_failed"
                else:
                    got = {
                        line.strip()
                        for line in (getattr(res, "stdout", "") or "").splitlines()
                        if line.strip()
                    }
                    if expected != got:
                        reason = "workspace_mismatch"
        except Exception as exc:
            logger.warning("[AGSX] mount guard verify failed for %s: %s", agent_hash, exc)
            reason = "verify_error"

        if reason is None:
            return True

        self._fail_mount_guard(
            sb, agent_hash, reason=reason, expected=expected, got=got,
        )
        return False

    def _fail_mount_guard(
        self,
        sb,
        agent_hash: str,
        *,
        reason: str,
        expected: set,
        got: set,
    ) -> None:
        """挂载自检失败清理：kill 沙箱、标 dead、记 mount_guard 事件。"""
        sandbox_id = getattr(sb, "sandbox_id", None)
        if sandbox_id:
            try:
                Sandbox = _get_sandbox_cls()
                Sandbox.kill(sandbox_id)
            except Exception as exc:
                logger.warning("[AGSX] mount_guard kill %s failed: %s", sandbox_id, exc)

        detail = {
            "reason": reason,
            "expected": sorted(expected)[:20],
            "got": sorted(got)[:20],
        }
        db = SessionLocal()
        try:
            try:
                row = db.query(AgentSandbox).filter_by(agent_hash=agent_hash).first()
                if row is not None:
                    row.state = "dead"
                    row.killed_at = _utcnow()
                    row.meta = {**(row.meta or {}), "last_error": "mount_guard"}
                    db.commit()
            except Exception as exc:
                logger.warning("[AGSX] mount_guard mark dead failed for %s: %s",
                               agent_hash, type(exc).__name__)
                try:
                    db.rollback()
                except Exception:
                    pass
            self._add_event(
                db, event="mount_guard", agent_hash=agent_hash,
                state_before="running", state_after="dead", detail=detail,
            )
        finally:
            db.close()

    def _ensure_sandbox(self, agent_hash: str) -> Optional[Tuple[Any, Optional[datetime]]]:
        """get-or-create：返回 (sandbox, prev_last_used_at) 或 None（回退 bwrap）。

        调用方必须持有该 agent 的锁。
        """
        db = SessionLocal()
        try:
            row = db.query(AgentSandbox).filter_by(agent_hash=agent_hash).first()
            prev_last_used = None
            if row is not None and row.state in _ACTIVE_STATES and row.sandbox_id:
                prev_last_used = row.last_used_at
                prev_state = row.state
                try:
                    Sandbox = _get_sandbox_cls()
                    sb = Sandbox.connect(row.sandbox_id)
                    if prev_state == "paused":
                        row.state = "running"
                        row.paused_at = None
                        row.meta = {**(row.meta or {}), "last_error": None}
                        db.commit()
                        self._add_event(
                            db, event="resume", agent_hash=agent_hash,
                            state_before=prev_state, state_after="running",
                            detail={"sandbox_id": row.sandbox_id},
                        )
                        # paused 恢复后复验挂载（失败 → mount_guard 清理并回退 bwrap）
                        if not self._verify_workspace_mount(sb, agent_hash):
                            return None
                    return sb, prev_last_used
                except Exception as exc:
                    logger.warning("[AGSX] connect %s failed for %s: %s",
                                   row.sandbox_id, agent_hash, exc)
                    row.state = "dead"
                    row.killed_at = _utcnow()
                    row.meta = {**(row.meta or {}), "last_error": f"connect_failed:{type(exc).__name__}"}
                    db.commit()
                    self._add_event(
                        db, event="kill", agent_hash=agent_hash,
                        state_before=prev_state, state_after="dead",
                        detail={"reason": "connect_failed"},
                    )
                    prev_last_used = None
                    # 继续走创建路径

            # 配额守卫：running + paused 即将超限 → 回退 bwrap
            counts = self._state_counts(db)
            threshold = int(getattr(settings, "AGSX_MAX_INSTANCES", 45) or 45)
            if counts["running"] + counts["paused"] >= threshold:
                self._add_event(
                    db, event="quota_guard", agent_hash=agent_hash,
                    state_before=row.state if row else "none",
                    detail={
                        "running": counts["running"],
                        "paused": counts["paused"],
                        "threshold": threshold,
                        "action": "fallback_bwrap",
                    },
                )
                return None

            # 标记 creating
            now = _utcnow()
            if row is None:
                row = AgentSandbox(
                    agent_hash=agent_hash, state="creating", created_at=now,
                )
                db.add(row)
            else:
                row.state = "creating"
                row.sandbox_id = None
            db.commit()

            # 1) 确保 COS workspace 目录存在
            self._ensure_workspace_dir(agent_hash)

            # 2) 组装 metadata / lifecycle
            #    挂载由 AGSX 存储模板按复用键 metadata.agent_hash 派生
            #    （feclaw/agents/${reuse_key}/workspace）；不再传 x-mounts。
            #    缺少 agent_hash 时 AGSX 直接 400（fail-closed）。
            metadata = {
                "agent_hash": agent_hash,
                "feclaw_agent": agent_hash,
            }
            lifecycle = {
                "on_timeout": "pause",
                "auto_resume": True,
                "paused_retention": int(getattr(settings, "AGSX_PAUSED_RETENTION_SECONDS", 21600)),
            }

            # 3) 创建沙箱（cpu_count / memory_mb 在 AGSX 会被忽略，不传）
            t0 = time.monotonic()
            try:
                Sandbox = _get_sandbox_cls()
                sb = Sandbox.create(
                    template=settings.AGSX_TEMPLATE,
                    timeout=int(getattr(settings, "AGSX_TIMEOUT_SECONDS", 86400)),
                    metadata=metadata,
                    lifecycle=lifecycle,
                )
            except Exception as exc:
                logger.warning("[AGSX] create failed for %s: %s", agent_hash, exc)
                row.state = "none"
                row.meta = {**(row.meta or {}), "last_error": f"create_failed:{type(exc).__name__}"}
                db.commit()
                self._add_event(
                    db, event="fallback", agent_hash=agent_hash,
                    state_before="creating", state_after="none",
                    detail={"reason": "create_failed", "error": type(exc).__name__},
                )
                return None

            now = _utcnow()
            row.sandbox_id = getattr(sb, "sandbox_id", None)
            row.state = "running"
            row.template = settings.AGSX_TEMPLATE
            row.created_at = row.created_at or now
            row.last_used_at = now
            row.paused_at = None
            row.killed_at = None
            row.meta = {"last_error": None}
            db.commit()
            self._add_event(
                db, event="create", agent_hash=agent_hash,
                state_before="creating", state_after="running",
                duration_ms=int((time.monotonic() - t0) * 1000),
                detail={"sandbox_id": row.sandbox_id},
            )
            # 首次执行前金丝雀自检；失败时 helper 已 kill + 标 dead
            if not self._verify_workspace_mount(sb, agent_hash):
                return None
            return sb, None
        except Exception as exc:
            logger.warning("[AGSX] ensure sandbox failed for %s: %s", agent_hash, exc)
            try:
                db.rollback()
            except Exception:
                pass
            self._add_event(
                db, event="fallback", agent_hash=agent_hash,
                detail={"reason": "ensure_error", "error": type(exc).__name__},
            )
            return None
        finally:
            db.close()

    # ── 执行 ───────────────────────────────────────────────────────────

    def run(
        self,
        agent_hash: str,
        command: str,
        *,
        timeout: int = 30,
        background: bool = False,
        cwd: str = "/workspace",
    ) -> Optional[AgsxResult]:
        """在 AGSX 沙箱执行命令；返回 None 表示应回退本机 bwrap。"""
        if not self.backend_is_agsx():
            return None
        if not self.is_configured():
            self._record_event(
                agent_hash, "fallback",
                detail={"reason": "not_configured", "backend": "agsx"},
            )
            return None

        start_wall = _utcnow()
        t0 = time.monotonic()
        lock = self._agent_lock(agent_hash)
        with lock:
            ensured = self._ensure_sandbox(agent_hash)
            if ensured is None:
                return None
            sb, prev_last_used = ensured
            sandbox_id = getattr(sb, "sandbox_id", None) or ""

            try:
                if background:
                    result = self._run_background(sb, command, timeout=timeout, cwd=cwd)
                    event_name = "bash_bg"
                else:
                    result = self._run_foreground(sb, command, timeout=timeout, cwd=cwd)
                    event_name = "bash"
            except Exception as exc:
                logger.warning("[AGSX] exec failed for %s: %s", agent_hash, exc)
                self._record_event(
                    agent_hash, "fallback",
                    state_before="running",
                    detail={"reason": "exec_failed", "error": type(exc).__name__, "backend": "agsx"},
                )
                self._update_meta(agent_hash, {"last_error": f"exec_failed:{type(exc).__name__}"})
                return None

            # 续期 timeout（失败不影响结果）
            try:
                sb.set_timeout(int(getattr(settings, "AGSX_TIMEOUT_SECONDS", 86400)))
            except Exception as exc:
                logger.warning("[AGSX] set_timeout failed for %s: %s", agent_hash, exc)

            duration_ms = int((time.monotonic() - t0) * 1000)
            gap_seconds = None
            if prev_last_used is not None:
                gap_seconds = max(0, int((start_wall - prev_last_used).total_seconds()))

            detail: Dict[str, Any] = {
                "backend": "agsx",
                "exit_code": result.exit_code,
                "timed_out": bool(result.timed_out),
            }
            if result.pid is not None:
                detail["pid"] = result.pid
            if result.log_path:
                detail["log_path"] = result.log_path

            db = SessionLocal()
            try:
                row = db.query(AgentSandbox).filter_by(agent_hash=agent_hash).first()
                now = _utcnow()
                if row is not None:
                    row.last_used_at = now
                    if result.pid is not None:
                        row.meta = {**(row.meta or {}), "last_bg_pid": result.pid}
                db.commit()
            except Exception as exc:
                logger.warning("[AGSX] update last_used failed for %s: %s", agent_hash, exc)
                try:
                    db.rollback()
                except Exception:
                    pass
            finally:
                db.close()

            self._record_event(
                agent_hash, event_name,
                state_before="running",
                state_after="running",
                duration_ms=duration_ms,
                gap_seconds=gap_seconds,
                detail=detail,
            )
            result.sandbox_id = result.sandbox_id or sandbox_id
            return result

    def _update_meta(self, agent_hash: str, meta_patch: Dict[str, Any]) -> None:
        db = SessionLocal()
        try:
            row = db.query(AgentSandbox).filter_by(agent_hash=agent_hash).first()
            if row is not None:
                row.meta = {**(row.meta or {}), **meta_patch}
                db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()

    def _run_foreground(self, sb, command: str, *, timeout: int, cwd: str) -> AgsxResult:
        timeout = int(timeout) if timeout else 30
        # SDK timeout 只是流超时，不保证杀进程；套 GNU timeout 保证超时可控。
        wrapped = f"timeout -k 2 {timeout} /bin/bash -lc {shlex.quote(command)}"
        try:
            res = sb.commands.run(wrapped, cwd=cwd, timeout=timeout + 5)
        except Exception as exc:
            # e2b SDK 对非零退出抛 CommandExitException（带 stdout/stderr/exit_code）。
            # 这是「命令跑了但退出码非 0」，不是沙箱故障 —— 必须原样返回结果，
            # 不能让它冒泡成 exec_failed 去回退本机重跑（会重复副作用）。
            if hasattr(exc, "exit_code"):
                exit_code = getattr(exc, "exit_code", None)
                stdout = getattr(exc, "stdout", "") or ""
                stderr = getattr(exc, "stderr", "") or ""
                if exit_code is None:
                    exit_code = 1
                return AgsxResult(
                    stdout=stdout,
                    stderr=stderr,
                    exit_code=int(exit_code),
                    timed_out=int(exit_code) in (124, 137),
                )
            raise
        exit_code = getattr(res, "exit_code", 0)
        stdout = getattr(res, "stdout", "") or ""
        stderr = getattr(res, "stderr", "") or ""
        timed_out = exit_code in (124, 137)
        return AgsxResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            timed_out=timed_out,
        )

    def _run_background(self, sb, command: str, *, timeout: int, cwd: str) -> AgsxResult:
        log_path = f"/workspace/.bg/job-{uuid.uuid4().hex[:8]}.log"
        bg_cmd = (
            f"mkdir -p /workspace/.bg; {{ {command}; }} > {log_path} 2>&1"
        )
        handle = sb.commands.run(bg_cmd, background=True, cwd=cwd)
        pid = getattr(handle, "pid", None)
        msg = (
            f"OK: 已后台启动（pid={pid}），日志：{log_path}\n"
            f"用 `tail -n 50 {log_path}` 或 file_read 查看输出。"
        )
        return AgsxResult(
            stdout=msg,
            stderr="",
            exit_code=0,
            timed_out=False,
            pid=pid,
            log_path=log_path,
        )

    # ── 释放 / 状态 / sweeper ──────────────────────────────────────────

    def release(self, agent_hash: str, reason: str = "release") -> bool:
        """kill 该 agent 的沙箱（agent 删除等场景可选调用）。"""
        db = SessionLocal()
        try:
            row = db.query(AgentSandbox).filter_by(agent_hash=agent_hash).first()
            if row is None or not row.sandbox_id:
                return False
            sandbox_id = row.sandbox_id
            prev_state = row.state
        finally:
            db.close()

        try:
            Sandbox = _get_sandbox_cls()
            Sandbox.kill(sandbox_id)
        except Exception as exc:
            logger.warning("[AGSX] release kill %s failed: %s", sandbox_id, exc)
            return False

        self._cas_state(
            agent_hash, prev_state,
            state="dead", killed_at=_utcnow(),
        )
        self._record_event(
            agent_hash, "kill",
            state_before=prev_state, state_after="dead",
            detail={"reason": reason},
        )
        return True

    def status(self, agent_hash: str) -> Dict[str, Any]:
        db = SessionLocal()
        try:
            row = db.query(AgentSandbox).filter_by(agent_hash=agent_hash).first()
            if row is None:
                return {"agent_hash": agent_hash, "state": "none", "sandbox_id": None}
            return {
                "agent_hash": row.agent_hash,
                "state": row.state,
                "sandbox_id": row.sandbox_id,
                "template": row.template,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
                "paused_at": row.paused_at.isoformat() if row.paused_at else None,
                "killed_at": row.killed_at.isoformat() if row.killed_at else None,
                "meta": row.meta or {},
            }
        finally:
            db.close()

    def sweep(self) -> Dict[str, int]:
        """周期性清理：空闲 running → pause；有后台进程 → 保持；paused 超期 → kill。"""
        summary = {
            "checked": 0, "paused": 0, "killed": 0,
            "kept_running": 0, "skipped": 0, "errors": 0,
        }
        if not self.is_enabled():
            return summary

        try:
            Sandbox = _get_sandbox_cls()
        except Exception as exc:
            logger.warning("[AGSX] sweep: SDK unavailable: %s", exc)
            summary["errors"] += 1
            return summary

        now = _utcnow()
        idle_seconds = int(getattr(settings, "AGSX_IDLE_PAUSE_SECONDS", 600) or 600)
        retention = int(getattr(settings, "AGSX_PAUSED_RETENTION_SECONDS", 21600) or 21600)
        max_paused = int(getattr(settings, "AGSX_MAX_PAUSED", 16) or 16)
        timeout_seconds = int(getattr(settings, "AGSX_TIMEOUT_SECONDS", 86400) or 86400)

        db = SessionLocal()
        try:
            rows = db.query(AgentSandbox).filter(
                AgentSandbox.state.in_(_ACTIVE_STATES)
            ).all()
            snapshot = [
                (r.agent_hash, r.state, r.sandbox_id, r.last_used_at, r.paused_at)
                for r in rows
            ]
        except Exception as exc:
            logger.warning("[AGSX] sweep query failed: %s", exc)
            summary["errors"] += 1
            return summary
        finally:
            db.close()

        paused_count = sum(1 for r in snapshot if r[1] == "paused")

        for agent_hash, state, sandbox_id, last_used_at, paused_at in snapshot:
            summary["checked"] += 1
            try:
                if not sandbox_id:
                    continue
                if state == "running":
                    if last_used_at is None:
                        continue
                    if (now - last_used_at).total_seconds() < idle_seconds:
                        summary["skipped"] += 1
                        continue
                    sb = Sandbox.connect(sandbox_id)
                    procs = sb.commands.list() or []
                    if procs:
                        # 有后台进程 → 不 pause（pause 会冻结后台进程），只续期
                        try:
                            sb.set_timeout(timeout_seconds)
                        except Exception as exc:
                            logger.warning("[AGSX] sweep set_timeout %s failed: %s",
                                           agent_hash, exc)
                        summary["kept_running"] += 1
                        continue

                    if paused_count >= max_paused:
                        Sandbox.kill(sandbox_id)
                        self._cas_state(agent_hash, "running",
                                        state="dead", killed_at=now)
                        self._record_event(
                            agent_hash, "quota_guard",
                            state_before="running", state_after="dead",
                            detail={"paused": paused_count, "max_paused": max_paused,
                                    "action": "kill_instead_of_pause"},
                        )
                        self._record_event(
                            agent_hash, "kill",
                            state_before="running", state_after="dead",
                            detail={"reason": "quota_guard"},
                        )
                        summary["killed"] += 1
                    else:
                        t0 = time.monotonic()
                        sb.pause()
                        duration_ms = int((time.monotonic() - t0) * 1000)
                        self._cas_state(agent_hash, "running",
                                        state="paused", paused_at=now)
                        self._record_event(
                            agent_hash, "pause",
                            state_before="running", state_after="paused",
                            duration_ms=duration_ms,
                        )
                        paused_count += 1
                        summary["paused"] += 1

                elif state == "paused":
                    ref = paused_at or last_used_at
                    if ref is None:
                        continue
                    if (now - ref).total_seconds() <= retention:
                        summary["skipped"] += 1
                        continue
                    Sandbox.kill(sandbox_id)
                    self._cas_state(agent_hash, "paused",
                                    state="dead", killed_at=now)
                    self._record_event(
                        agent_hash, "kill",
                        state_before="paused", state_after="dead",
                        detail={"reason": "paused_retention"},
                    )
                    paused_count = max(0, paused_count - 1)
                    summary["killed"] += 1
            except Exception as exc:
                summary["errors"] += 1
                logger.warning("[AGSX] sweep %s failed: %s", agent_hash, exc)
        return summary


# ── 单例 ──────────────────────────────────────────────────────────────

_service: Optional[AgsxSandboxService] = None
_service_lock = threading.Lock()


def get_agsx_service() -> AgsxSandboxService:
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = AgsxSandboxService()
    return _service


def reset_agsx_service() -> None:
    """测试辅助：清空单例。"""
    global _service
    with _service_lock:
        _service = None


# ── 观测指标（SQL 聚合；只读元数据）────────────────────────────────────

_GAP_BUCKETS = (
    ("<10s", 0, 10),
    ("10-60s", 10, 60),
    ("1-5m", 60, 300),
    ("5-10m", 300, 600),
    ("10-30m", 600, 1800),
    ("30m-2h", 1800, 7200),
    ("2-6h", 7200, 21600),
    (">6h", 21600, None),
)


def _percentile(sorted_vals: List[int], p: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * p / 100.0
    f = int(math.floor(k))
    c = int(math.ceil(k))
    if f == c:
        return float(sorted_vals[f])
    return float(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f))


def compute_sandbox_metrics(db, days: int = 14) -> Dict[str, Any]:
    """汇总沙箱观测数据（current / 每日事件 / gap 分桶 / 耗时 / fallback 率）。"""
    days = max(1, int(days or 14))
    cutoff = _utcnow() - timedelta(days=days)

    current = {"running": 0, "paused": 0, "dead": 0}
    from sqlalchemy import func
    state_rows = db.query(
        AgentSandbox.state, func.count(AgentSandbox.agent_hash)
    ).group_by(AgentSandbox.state).all()
    for st, cnt in state_rows:
        if st in current:
            current[st] = int(cnt or 0)

    ev_rows = db.query(
        SandboxEvent.ts,
        SandboxEvent.agent_hash,
        SandboxEvent.event,
        SandboxEvent.duration_ms,
        SandboxEvent.gap_seconds,
    ).filter(SandboxEvent.ts >= cutoff).all()

    by_day = defaultdict(lambda: {
        "bash": 0, "bash_bg": 0, "agents": set(),
        "fallback": 0, "pause": 0, "kill": 0,
        "resume": 0, "create": 0, "quota_guard": 0,
    })
    gaps: List[int] = []
    durations: List[int] = []
    total_bash = 0
    total_fallback = 0

    for ts, agent_hash, event, duration_ms, gap_seconds in ev_rows:
        day = ts.date().isoformat() if ts else None
        bucket = by_day[day]
        if event in ("bash", "bash_bg"):
            bucket[event] += 1
            if agent_hash:
                bucket["agents"].add(agent_hash)
            total_bash += 1
            if event == "bash":
                if gap_seconds is not None:
                    gaps.append(int(gap_seconds))
                if duration_ms is not None:
                    durations.append(int(duration_ms))
        elif event in ("fallback", "pause", "kill", "resume", "create", "quota_guard"):
            bucket[event] += 1
            if event == "fallback":
                total_fallback += 1

    last_days = []
    for day in sorted(d for d in by_day if d is not None):
        b = by_day[day]
        last_days.append({
            "day": day,
            "bash": b["bash"],
            "bash_bg": b["bash_bg"],
            "agents": len(b["agents"]),
            "fallback": b["fallback"],
            "pause": b["pause"],
            "kill": b["kill"],
            "resume": b["resume"],
            "create": b["create"],
            "quota_guard": b["quota_guard"],
        })

    gap_buckets = {name: 0 for name, _, _ in _GAP_BUCKETS}
    for g in gaps:
        for name, lo, hi in _GAP_BUCKETS:
            if g >= lo and (hi is None or g < hi):
                gap_buckets[name] += 1
                break
    gaps_sorted = sorted(gaps)

    durations_sorted = sorted(durations)
    dur_avg = round(sum(durations) / len(durations), 1) if durations else None
    dur_p95 = _percentile(durations_sorted, 95)

    denom = total_bash + total_fallback
    fallback_rate = round(total_fallback / denom, 4) if denom else 0.0

    return {
        "current": current,
        "days": days,
        "last_14_days": last_days,
        "gaps": {
            "buckets": gap_buckets,
            "count": len(gaps),
            "p50": _percentile(gaps_sorted, 50),
            "p90": _percentile(gaps_sorted, 90),
            "p99": _percentile(gaps_sorted, 99),
        },
        "bash_duration_ms": {
            "count": len(durations),
            "avg": dur_avg,
            "p95": dur_p95,
        },
        "fallback_rate": fallback_rate,
    }
