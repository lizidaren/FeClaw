"""AGSX 远程沙箱主路径离线测试。

全部离线：monkeypatch 掉 e2b SDK（``services.agsx_sandbox._get_sandbox_cls``）
与 COS/VFS workspace 建目录，严禁真连 AGSX / COS / MySQL/Redis。
DB 走 ``isolated_runtime`` 的临时 SQLite。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import services.agsx_sandbox as agsx_mod
from config import settings
from models.agent_sandbox import AgentSandbox, SandboxEvent
from services.agsx_sandbox import (
    AgsxResult,
    AgsxSandboxService,
    compute_sandbox_metrics,
    reset_agsx_service,
)


# ── Fakes ────────────────────────────────────────────────────────────────

class FakeVFS:
    mkdir_calls = []
    ls_calls = []
    ls_result = "agent\n"

    def __init__(self, agent_hash=None, **kwargs):
        self.agent_hash = agent_hash
        self.kwargs = kwargs

    def mkdir(self, path, parents=False):
        FakeVFS.mkdir_calls.append((self.agent_hash, path, parents))
        return f"OK: 目录 {path}/ 已创建"

    def ls(self, path="", **kwargs):
        FakeVFS.ls_calls.append((self.agent_hash, path, kwargs.get("oneline")))
        return FakeVFS.ls_result


class FakeSDK:
    """可编程的 e2b Sandbox 假实现。"""

    def __init__(self):
        self.created = []
        self.connected = []
        self.killed = []
        self.paused = []
        self.timeouts = []
        self.run_calls = []
        self.processes = []
        self.counter = 0
        self.fail_create = False
        self.fail_connect = False
        self.fail_pause = False
        self.list_error = False
        self.fg_result = ("hello\n", "", 0)
        self.ls_output = "agent\n"
        self.ls_exit_code = 0
        outer = self

        class FakeCommands:
            def __init__(self, sandbox):
                self.sandbox = sandbox

            def run(self, cmd, cwd=None, timeout=None, background=False):
                outer.run_calls.append({
                    "cmd": cmd,
                    "cwd": cwd,
                    "timeout": timeout,
                    "background": background,
                    "sandbox_id": self.sandbox.sandbox_id,
                })
                if background:
                    return SimpleNamespace(pid=4321)
                if cmd == "ls -1 /workspace":
                    return SimpleNamespace(
                        stdout=outer.ls_output, stderr="",
                        exit_code=outer.ls_exit_code,
                    )
                out, err, rc = outer.fg_result
                return SimpleNamespace(stdout=out, stderr=err, exit_code=rc)

            def list(self):
                if outer.list_error:
                    raise RuntimeError("list failed")
                return list(outer.processes)

        class Sandbox:
            def __init__(self, sandbox_id):
                self.sandbox_id = sandbox_id
                self.commands = FakeCommands(self)

            def set_timeout(self, t):
                outer.timeouts.append((self.sandbox_id, t))

            def pause(self):
                if outer.fail_pause:
                    raise RuntimeError("pause failed")
                outer.paused.append(self.sandbox_id)

            @classmethod
            def create(cls, **kwargs):
                if outer.fail_create:
                    raise RuntimeError("create boom")
                outer.created.append(kwargs)
                outer.counter += 1
                return cls(f"sb-{outer.counter}")

            @classmethod
            def connect(cls, sandbox_id, **kwargs):
                outer.connected.append(sandbox_id)
                if outer.fail_connect:
                    raise RuntimeError("not found")
                return cls(sandbox_id)

            @classmethod
            def kill(cls, sandbox_id, **kwargs):
                outer.killed.append(sandbox_id)

        self.Sandbox = Sandbox


@pytest.fixture
def agsx_env(monkeypatch):
    monkeypatch.setattr(settings, "SANDBOX_BACKEND", "agsx")
    monkeypatch.setattr(settings, "AGSX_E2B_DOMAIN", "example.agsx.test")
    monkeypatch.setattr(settings, "AGSX_API_KEY", "test-key")
    monkeypatch.setattr(settings, "AGSX_TEMPLATE", "tpl-test")
    monkeypatch.setattr(settings, "AGSX_IDLE_PAUSE_SECONDS", 600)
    monkeypatch.setattr(settings, "AGSX_PAUSED_RETENTION_SECONDS", 21600)
    monkeypatch.setattr(settings, "AGSX_TIMEOUT_SECONDS", 86400)
    monkeypatch.setattr(settings, "AGSX_MAX_INSTANCES", 45)
    monkeypatch.setattr(settings, "AGSX_MAX_PAUSED", 16)
    monkeypatch.setattr(settings, "AGSX_SWEEP_INTERVAL_SECONDS", 60)
    reset_agsx_service()
    FakeVFS.mkdir_calls = []
    FakeVFS.ls_calls = []
    FakeVFS.ls_result = "agent\n"
    monkeypatch.setattr(
        "services.virtual_filesystem.VirtualFileSystem", FakeVFS
    )
    yield
    reset_agsx_service()


@pytest.fixture
def fake_sdk(monkeypatch):
    sdk = FakeSDK()
    monkeypatch.setattr(agsx_mod, "_get_sandbox_cls", lambda: sdk.Sandbox)
    return sdk


def _rows(rt):
    db = rt.db.session_factory()
    try:
        return db.query(AgentSandbox).all()
    finally:
        db.close()


def _events(rt):
    db = rt.db.session_factory()
    try:
        return db.query(SandboxEvent).order_by(SandboxEvent.id).all()
    finally:
        db.close()


def _add_row(rt, agent_hash="abcd1234", **kwargs):
    db = rt.db.session_factory()
    try:
        row = AgentSandbox(agent_hash=agent_hash, **kwargs)
        db.add(row)
        db.commit()
        return row
    finally:
        db.close()


def _bash_service():
    from services.tools.bash_tools import BashToolsMixin
    svc = object.__new__(BashToolsMixin)
    svc.agent_hash = "abcd1234"
    return svc


# ── 建沙箱 / 复用 / 恢复 ─────────────────────────────────────────────────

def test_create_mounts_lifecycle_and_workspace(isolated_runtime, agsx_env, fake_sdk):
    svc = AgsxSandboxService()
    result = svc.run("abcd1234", "echo hi")

    assert result is not None
    assert result.stdout == "hello\n"
    assert result.exit_code == 0
    assert result.sandbox_id == "sb-1"

    # Sandbox.create 参数：metadata 用复用键 agent_hash，不再传 x-mounts
    assert len(fake_sdk.created) == 1
    kw = fake_sdk.created[0]
    assert kw["template"] == "tpl-test"
    assert kw["timeout"] == 86400
    assert kw["metadata"]["agent_hash"] == "abcd1234"
    assert kw["metadata"]["feclaw_agent"] == "abcd1234"
    assert "x-mounts" not in kw["metadata"]
    assert kw["lifecycle"] == {
        "on_timeout": "pause",
        "auto_resume": True,
        "paused_retention": 21600,
    }
    # 不传 cpu_count / memory_mb（AGSX 忽略）
    assert "cpu_count" not in kw and "memory_mb" not in kw

    # 先确保 COS workspace 目录存在
    assert ("abcd1234", "/workspace", True) in FakeVFS.mkdir_calls

    # 金丝雀自检先于业务命令执行
    assert ("abcd1234", "/workspace", True) in FakeVFS.ls_calls
    guard_call = fake_sdk.run_calls[0]
    assert guard_call["cmd"] == "ls -1 /workspace"
    assert guard_call["cwd"] == "/"
    assert guard_call["timeout"] == 10

    # 前台执行套了 GNU timeout
    fg_calls = [c for c in fake_sdk.run_calls if c["cmd"].startswith("timeout ")]
    assert len(fg_calls) == 1
    cmd = fg_calls[0]["cmd"]
    assert cmd.startswith("timeout -k 2 30 /bin/bash -lc ")
    assert "echo hi" in cmd
    assert fg_calls[0]["cwd"] == "/workspace"
    assert fg_calls[0]["timeout"] == 35

    # DB 状态 + 续期 + 事件
    rows = _rows(isolated_runtime)
    assert len(rows) == 1
    assert rows[0].state == "running"
    assert rows[0].sandbox_id == "sb-1"
    assert fake_sdk.timeouts == [("sb-1", 86400)]
    events = _events(isolated_runtime)
    ev_names = [e.event for e in events]
    assert "create" in ev_names and "bash" in ev_names
    bash_ev = [e for e in events if e.event == "bash"][0]
    assert bash_ev.duration_ms is not None
    # 不存命令正文
    assert "echo hi" not in json.dumps(bash_ev.detail or {})


def test_running_reused_without_create_and_gap_recorded(isolated_runtime, agsx_env, fake_sdk):
    svc = AgsxSandboxService()
    assert svc.run("abcd1234", "echo one") is not None
    # 人为把 last_used_at 拨回 120s 前，模拟两次调用间隔
    db = isolated_runtime.db.session_factory()
    try:
        row = db.query(AgentSandbox).filter_by(agent_hash="abcd1234").first()
        row.last_used_at = datetime.utcnow() - timedelta(seconds=120)
        db.commit()
    finally:
        db.close()

    assert svc.run("abcd1234", "echo two") is not None

    assert len(fake_sdk.created) == 1  # 复用同一台沙箱
    assert fake_sdk.connected == ["sb-1"]
    bash_events = [e for e in _events(isolated_runtime) if e.event == "bash"]
    assert len(bash_events) == 2
    assert bash_events[0].gap_seconds is None
    assert bash_events[1].gap_seconds is not None
    assert bash_events[1].gap_seconds >= 119
    for ev in bash_events:
        assert "echo" not in json.dumps(ev.detail or {})


def test_paused_connect_resumes_running(isolated_runtime, agsx_env, fake_sdk):
    _add_row(
        isolated_runtime, sandbox_id="sb-old", state="paused",
        created_at=datetime.utcnow() - timedelta(hours=1),
        last_used_at=datetime.utcnow() - timedelta(minutes=30),
        paused_at=datetime.utcnow() - timedelta(minutes=30),
    )
    svc = AgsxSandboxService()
    result = svc.run("abcd1234", "echo again")

    assert result is not None
    assert fake_sdk.connected == ["sb-old"]
    assert fake_sdk.created == []  # 没有新建
    row = _rows(isolated_runtime)[0]
    assert row.state == "running"
    assert row.paused_at is None
    assert row.sandbox_id == "sb-old"
    names = [e.event for e in _events(isolated_runtime)]
    assert "resume" in names
    # paused 恢复后同样执行金丝雀自检
    assert any(
        c["cmd"] == "ls -1 /workspace" and c["sandbox_id"] == "sb-old"
        for c in fake_sdk.run_calls
    )


def test_workspace_mismatch_kills_and_falls_back(isolated_runtime, agsx_env, fake_sdk):
    fake_sdk.ls_output = "01de\n05d0\n06be\n"
    svc = AgsxSandboxService()
    result = svc.run("abcd1234", "echo hi")

    assert result is None
    assert fake_sdk.killed == ["sb-1"]
    row = _rows(isolated_runtime)[0]
    assert row.state == "dead"
    assert row.killed_at is not None
    assert row.meta.get("last_error") == "mount_guard"
    events = _events(isolated_runtime)
    names = [e.event for e in events]
    assert "mount_guard" in names
    assert "bash" not in names
    guard_ev = [e for e in events if e.event == "mount_guard"][0]
    assert guard_ev.detail["reason"] == "workspace_mismatch"
    assert guard_ev.detail["expected"] == ["agent"]
    assert guard_ev.detail["got"] == ["01de", "05d0", "06be"]


def test_resume_mount_mismatch_kills_and_falls_back(isolated_runtime, agsx_env, fake_sdk):
    _add_row(
        isolated_runtime, sandbox_id="sb-old", state="paused",
        created_at=datetime.utcnow() - timedelta(hours=1),
        last_used_at=datetime.utcnow() - timedelta(minutes=30),
        paused_at=datetime.utcnow() - timedelta(minutes=30),
    )
    fake_sdk.ls_output = "other-agent\n"
    svc = AgsxSandboxService()
    result = svc.run("abcd1234", "echo hi")

    assert result is None
    assert fake_sdk.killed == ["sb-old"]
    row = _rows(isolated_runtime)[0]
    assert row.state == "dead"
    assert row.meta.get("last_error") == "mount_guard"
    names = [e.event for e in _events(isolated_runtime)]
    assert "mount_guard" in names
    assert "bash" not in names


def test_mount_guard_fails_closed_on_vfs_error(isolated_runtime, agsx_env, fake_sdk):
    FakeVFS.ls_result = "Error: 路径不存在"
    svc = AgsxSandboxService()
    result = svc.run("abcd1234", "echo hi")

    assert result is None
    assert fake_sdk.killed == ["sb-1"]
    assert _rows(isolated_runtime)[0].state == "dead"
    guard_ev = [e for e in _events(isolated_runtime) if e.event == "mount_guard"][0]
    assert guard_ev.detail["reason"] == "vfs_ls_failed"


def test_mount_guard_fails_closed_on_ls_nonzero(isolated_runtime, agsx_env, fake_sdk):
    fake_sdk.ls_exit_code = 1
    svc = AgsxSandboxService()
    result = svc.run("abcd1234", "echo hi")

    assert result is None
    assert fake_sdk.killed == ["sb-1"]
    assert _rows(isolated_runtime)[0].state == "dead"
    guard_ev = [e for e in _events(isolated_runtime) if e.event == "mount_guard"][0]
    assert guard_ev.detail["reason"] == "sandbox_ls_failed"


def test_create_reuse_key_missing_metadata_falls_back(isolated_runtime, agsx_env, fake_sdk):
    def boom(**kwargs):
        # 复用键字段必须已传；模拟 AGSX 400 仍走 fallback
        assert kwargs["metadata"].get("agent_hash") == "abcd1234"
        raise RuntimeError(
            '[InvalidParameter] ReuseKey references missing metadata "agent_hash"'
        )

    fake_sdk.Sandbox.create = classmethod(boom)
    svc = AgsxSandboxService()
    result = svc.run("abcd1234", "echo hi")

    assert result is None
    fallback = [e for e in _events(isolated_runtime) if e.event == "fallback"]
    assert len(fallback) == 1
    assert fallback[0].detail.get("reason") == "create_failed"
    assert _rows(isolated_runtime)[0].state == "none"


def test_connect_failure_marks_dead_and_creates_new(isolated_runtime, agsx_env, fake_sdk):
    _add_row(
        isolated_runtime, sandbox_id="sb-gone", state="running",
        last_used_at=datetime.utcnow() - timedelta(minutes=5),
    )
    fake_sdk.fail_connect = True
    svc = AgsxSandboxService()
    result = svc.run("abcd1234", "echo hi")

    assert result is not None
    assert len(fake_sdk.created) == 1
    row = _rows(isolated_runtime)[0]
    assert row.sandbox_id == "sb-1"
    assert row.state == "running"


# ── 配额守卫 / 回退 ──────────────────────────────────────────────────────

def test_quota_guard_returns_none_and_records_event(isolated_runtime, agsx_env, fake_sdk):
    settings.AGSX_MAX_INSTANCES = 2
    _add_row(isolated_runtime, agent_hash="aaaa", sandbox_id="sb-a", state="running")
    _add_row(isolated_runtime, agent_hash="bbbb", sandbox_id="sb-b", state="paused")

    svc = AgsxSandboxService()
    result = svc.run("cccc", "echo hi")

    assert result is None
    assert fake_sdk.created == []
    assert fake_sdk.run_calls == []
    names = [e.event for e in _events(isolated_runtime)]
    assert "quota_guard" in names
    assert "bash" not in names


def test_create_exception_returns_none_and_records_fallback(isolated_runtime, agsx_env, fake_sdk):
    fake_sdk.fail_create = True
    svc = AgsxSandboxService()
    result = svc.run("abcd1234", "echo hi")

    assert result is None
    events = _events(isolated_runtime)
    fallback = [e for e in events if e.event == "fallback"]
    assert len(fallback) == 1
    assert fallback[0].detail.get("reason") == "create_failed"
    row = _rows(isolated_runtime)[0]
    assert row.state == "none"


def test_not_configured_returns_none(isolated_runtime, agsx_env, fake_sdk):
    settings.AGSX_TEMPLATE = ""
    svc = AgsxSandboxService()
    assert svc.run("abcd1234", "echo hi") is None
    assert fake_sdk.created == []


# ── sweeper ──────────────────────────────────────────────────────────────

def test_sweep_pauses_idle_running_without_processes(isolated_runtime, agsx_env, fake_sdk):
    _add_row(
        isolated_runtime, sandbox_id="sb-1", state="running",
        last_used_at=datetime.utcnow() - timedelta(minutes=11),
    )
    fake_sdk.processes = []
    svc = AgsxSandboxService()
    summary = svc.sweep()

    assert summary["paused"] == 1
    assert fake_sdk.paused == ["sb-1"]
    row = _rows(isolated_runtime)[0]
    assert row.state == "paused"
    assert row.paused_at is not None
    names = [e.event for e in _events(isolated_runtime)]
    assert "pause" in names


def test_sweep_keeps_running_when_background_process_exists(isolated_runtime, agsx_env, fake_sdk):
    old_ts = datetime.utcnow() - timedelta(minutes=11)
    _add_row(isolated_runtime, sandbox_id="sb-1", state="running", last_used_at=old_ts)
    fake_sdk.processes = [SimpleNamespace(pid=999, cmd="sleep")]
    svc = AgsxSandboxService()
    summary = svc.sweep()

    assert summary["kept_running"] == 1
    assert fake_sdk.paused == []
    assert fake_sdk.timeouts == [("sb-1", 86400)]
    row = _rows(isolated_runtime)[0]
    assert row.state == "running"
    # 不更新 last_used_at（避免空闲计时失真）
    assert row.last_used_at == old_ts


def test_sweep_kills_paused_past_retention(isolated_runtime, agsx_env, fake_sdk):
    _add_row(
        isolated_runtime, sandbox_id="sb-1", state="paused",
        paused_at=datetime.utcnow() - timedelta(hours=7),
        last_used_at=datetime.utcnow() - timedelta(hours=7),
    )
    svc = AgsxSandboxService()
    summary = svc.sweep()

    assert summary["killed"] == 1
    assert fake_sdk.killed == ["sb-1"]
    row = _rows(isolated_runtime)[0]
    assert row.state == "dead"
    assert row.killed_at is not None
    kill_ev = [e for e in _events(isolated_runtime) if e.event == "kill"][0]
    assert kill_ev.detail.get("reason") == "paused_retention"


def test_sweep_quota_paused_full_kills_instead_of_pause(isolated_runtime, agsx_env, fake_sdk):
    settings.AGSX_MAX_PAUSED = 1
    _add_row(
        isolated_runtime, agent_hash="aaaa", sandbox_id="sb-p", state="paused",
        paused_at=datetime.utcnow() - timedelta(minutes=5),
        last_used_at=datetime.utcnow() - timedelta(minutes=5),
    )
    _add_row(
        isolated_runtime, agent_hash="bbbb", sandbox_id="sb-r", state="running",
        last_used_at=datetime.utcnow() - timedelta(minutes=11),
    )
    fake_sdk.processes = []
    svc = AgsxSandboxService()
    summary = svc.sweep()

    assert summary["killed"] == 1
    assert summary["paused"] == 0
    assert fake_sdk.killed == ["sb-r"]
    events = _events(isolated_runtime)
    names = [e.event for e in events]
    assert "quota_guard" in names
    kill_ev = [e for e in events if e.event == "kill"][0]
    assert kill_ev.detail.get("reason") == "quota_guard"


def test_sweep_exception_does_not_crash(isolated_runtime, agsx_env, fake_sdk):
    _add_row(
        isolated_runtime, sandbox_id="sb-1", state="running",
        last_used_at=datetime.utcnow() - timedelta(minutes=11),
    )
    fake_sdk.list_error = True
    svc = AgsxSandboxService()
    summary = svc.sweep()

    assert summary["errors"] == 1
    assert summary["paused"] == 0
    assert _rows(isolated_runtime)[0].state == "running"


# ── 后台执行 ──────────────────────────────────────────────────────────────

def test_background_run_uses_background_and_returns_pid_log(isolated_runtime, agsx_env, fake_sdk):
    svc = AgsxSandboxService()
    result = svc.run("abcd1234", "sleep 60", background=True)

    assert result is not None
    assert result.pid == 4321
    assert result.log_path.startswith("/workspace/.bg/job-")
    assert result.log_path.endswith(".log")
    assert "pid=4321" in result.stdout
    assert result.log_path in result.stdout
    bg_calls = [c for c in fake_sdk.run_calls if c["background"]]
    assert len(bg_calls) == 1
    call = bg_calls[0]
    assert "mkdir -p /workspace/.bg" in call["cmd"]
    assert call["cmd"].rstrip().endswith(f"> {result.log_path} 2>&1")
    names = [e.event for e in _events(isolated_runtime)]
    assert "bash_bg" in names
    row = _rows(isolated_runtime)[0]
    assert row.meta.get("last_bg_pid") == 4321


# ── bash 工具接入 ─────────────────────────────────────────────────────────

def test_bash_tool_uses_agsx_and_formats_output(monkeypatch, agsx_env):
    fake_service = MagicMock()
    fake_service.run.return_value = AgsxResult(
        stdout="out", stderr="err", exit_code=1, sandbox_id="sb-1",
    )
    monkeypatch.setattr(agsx_mod, "get_agsx_service", lambda: fake_service)

    svc = _bash_service()
    out = asyncio.run(svc.bash("echo hi"))
    assert out == "out\n[stderr] err"
    args, kwargs = fake_service.run.call_args
    assert args[0] == "abcd1234"
    assert args[1] == "echo hi"
    assert kwargs["background"] is False


def test_bash_tool_timed_out_marker(monkeypatch, agsx_env):
    fake_service = MagicMock()
    fake_service.run.return_value = AgsxResult(
        stdout="", stderr="", exit_code=124, timed_out=True, sandbox_id="sb-1",
    )
    monkeypatch.setattr(agsx_mod, "get_agsx_service", lambda: fake_service)

    svc = _bash_service()
    out = asyncio.run(svc.bash("sleep 99"))
    assert "[执行超时]" in out


def test_bash_tool_falls_back_to_local_when_run_returns_none(monkeypatch, agsx_env):
    fake_service = MagicMock()
    fake_service.run.return_value = None
    monkeypatch.setattr(agsx_mod, "get_agsx_service", lambda: fake_service)
    monkeypatch.setattr(settings, "DESKTOP_ENABLED", False)
    monkeypatch.setattr(
        "services.vfs_fuse_daemon.check_fuse_available", lambda: False
    )

    svc = _bash_service()
    svc._vfs = MagicMock()
    svc._vfs.execute.return_value = "local-output"
    out = asyncio.run(svc.bash("echo hi"))
    assert out == "local-output"
    svc._vfs.execute.assert_called_once_with("echo hi")


def test_bash_tool_background_unavailable_returns_error(monkeypatch, agsx_env):
    fake_service = MagicMock()
    fake_service.run.return_value = None
    monkeypatch.setattr(agsx_mod, "get_agsx_service", lambda: fake_service)

    svc = _bash_service()
    out = asyncio.run(svc.bash("sleep 5", background=True))
    assert "后台执行只在 AGSX 沙箱可用" in out


def test_bash_tool_bwrap_backend_rejects_background(monkeypatch):
    monkeypatch.setattr(settings, "SANDBOX_BACKEND", "bwrap")
    svc = _bash_service()
    out = asyncio.run(svc.bash("sleep 5", background=True))
    assert "后台执行只在 AGSX 沙箱可用" in out


# ── 删除验证：4 个后台 Python 工具不再暴露 ────────────────────────────────

REMOVED_TOOLS = (
    "python_background",
    "python_task_list",
    "python_task_stop",
    "python_task_output",
)


def test_removed_background_python_tools_not_exposed():
    import services.tools  # noqa: F401  触发全部 @tool 注册
    from services.agent_init_service import AgentInitService
    from services.tool_registry import TOOL_REGISTRY, _DECLARED
    from services.tools.bash_tools import BashToolsMixin

    for name in REMOVED_TOOLS:
        assert name not in AgentInitService.AVAILABLE_TOOLS
        assert name not in AgentInitService.DEFAULT_ENABLED_TOOLS
        assert name not in TOOL_REGISTRY
        assert name not in _DECLARED
        assert not hasattr(BashToolsMixin, name)


def test_removed_tools_absent_from_ui_catalogs():
    import routers.agent_ui as agent_ui
    import routers.console as console
    from pathlib import Path

    groups = console.get_available_tools  # noqa: F841  (确保模块导入)
    catalog = asyncio.run(console.get_available_tools(user=object()))
    payload = json.loads(catalog.body)
    ids = {t["id"] for group in payload["tool_groups"] for t in group["tools"]}
    for name in REMOVED_TOOLS:
        assert name not in ids
        for _gid, _label, members in agent_ui._TOOL_GROUP_MEMBERS:
            assert name not in members

    cfg_src = (Path(__file__).resolve().parents[1] / "routers" / "agent_config_ui.py").read_text(
        encoding="utf-8"
    )
    for name in REMOVED_TOOLS:
        assert name not in cfg_src


def test_legacy_removed_tools_ignored_in_validation_and_load(monkeypatch):
    from services.agent_init_service import AgentInitService

    svc = AgentInitService()
    ok, err = svc.validate_tools_config({
        "enabled": ["bash", "python_background", "python_task_list"],
        "disabled": ["python_task_output"],
    })
    assert ok is True, err
    # 未知工具仍然拒绝
    ok2, err2 = svc.validate_tools_config({
        "enabled": ["bash", "nonexistent_tool"], "disabled": [],
    })
    assert ok2 is False and "Invalid tool" in err2

    monkeypatch.setattr(
        svc, "_read_config_db",
        lambda agent_hash, name, db=None: json.dumps({
            "enabled": ["bash", "python_background"],
            "disabled": ["python_task_stop"],
        }),
    )
    loaded = svc.load_agent_tools("abcd1234")
    assert loaded == {"enabled": ["bash"], "disabled": []}


# ── 指标 ─────────────────────────────────────────────────────────────────

def test_compute_sandbox_metrics(isolated_runtime):
    db = isolated_runtime.db.session_factory()
    try:
        db.add(AgentSandbox(agent_hash="a1", state="running"))
        db.add(AgentSandbox(agent_hash="a2", state="paused"))
        db.add(AgentSandbox(agent_hash="a3", state="dead"))
        now = datetime.utcnow()
        db.add_all([
            SandboxEvent(ts=now, agent_hash="a1", event="bash",
                         duration_ms=100, gap_seconds=5, detail={"backend": "agsx"}),
            SandboxEvent(ts=now, agent_hash="a2", event="bash",
                         duration_ms=300, gap_seconds=900, detail={"backend": "agsx"}),
            SandboxEvent(ts=now, agent_hash="a1", event="bash_bg",
                         duration_ms=10, detail={"pid": 1}),
            SandboxEvent(ts=now, agent_hash="a1", event="fallback",
                         detail={"reason": "create_failed"}),
            SandboxEvent(ts=now, agent_hash="a1", event="pause"),
            SandboxEvent(ts=now, agent_hash="a1", event="resume"),
            SandboxEvent(ts=now, agent_hash="a1", event="create"),
            SandboxEvent(ts=now, agent_hash="a1", event="kill"),
        ])
        db.commit()
        stats = compute_sandbox_metrics(db, days=14)
    finally:
        db.close()

    assert stats["current"] == {"running": 1, "paused": 1, "dead": 1}
    assert stats["days"] == 14
    day = stats["last_14_days"][0]
    assert day["bash"] == 2
    assert day["bash_bg"] == 1
    assert day["agents"] == 2
    assert day["fallback"] == 1
    assert day["pause"] == 1
    assert day["kill"] == 1
    assert day["resume"] == 1
    assert day["create"] == 1

    gaps = stats["gaps"]
    assert gaps["count"] == 2
    assert gaps["buckets"]["<10s"] == 1
    assert gaps["buckets"]["10-30m"] == 1
    assert gaps["p50"] is not None and gaps["p90"] is not None and gaps["p99"] is not None

    dur = stats["bash_duration_ms"]
    assert dur["count"] == 2
    assert dur["avg"] == 200.0
    assert dur["p95"] is not None
    # fallback / (bash 3 + fallback 1)
    assert stats["fallback_rate"] == 0.25


def test_metrics_internal_sandbox_payload(isolated_runtime):
    from routers.metrics_internal import _sandbox_metrics

    payload = _sandbox_metrics(days=14)
    assert "current" in payload
    assert "last_14_days" in payload
    assert "gaps" in payload
    assert "bash_duration_ms" in payload
    assert "fallback_rate" in payload
