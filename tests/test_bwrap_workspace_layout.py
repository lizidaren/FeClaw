"""bwrap 沙箱 /workspace 挂载布局回归测试。

修复前：sandbox 专属 FUSE 根（内含 workspace/ agent/ config/ public/）被直接
--bind 到 /workspace，导致沙箱里 /workspace/workspace 双层嵌套。
修复后：/workspace 必须绑定到 FUSE 里的 workspace 子目录，与 VFS /workspace
（= COS feclaw/agents/<hash>/workspace）语义一致。
"""

import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from config import settings


def _make_mgr(agent_hash="abcd1234", user_id="user-1", fuse_mount_dir=None):
    from services.sandbox_manager import SandboxManager

    mgr = object.__new__(SandboxManager)
    mgr.agent_hash = agent_hash
    mgr.user_id = user_id
    if fuse_mount_dir is not None:
        mgr._fuse_mount_dir = fuse_mount_dir
    return mgr


class TestGetFuseBindSource:
    def test_sandbox_fuse_agent_returns_workspace_subdir(self):
        mgr = _make_mgr(fuse_mount_dir="/tmp/feclaw-sandbox-abc")
        assert mgr._get_fuse_bind_source() == "/tmp/feclaw-sandbox-abc/workspace"

    def test_global_fuse_agent_returns_agents_workspace(self):
        mgr = _make_mgr()
        assert (
            mgr._get_fuse_bind_source()
            == f"{settings.FUSE_MOUNT_DIR}/agents/abcd1234/workspace"
        )

    def test_sandbox_fuse_user_workspaces(self):
        mgr = _make_mgr(agent_hash="", fuse_mount_dir="/tmp/feclaw-sandbox-abc")
        assert (
            mgr._get_fuse_bind_source()
            == "/tmp/feclaw-sandbox-abc/user_workspaces/user-1/workspace"
        )

    def test_global_fuse_user_workspaces_sanitizes_uid(self):
        mgr = _make_mgr(agent_hash="", user_id="u/../x y")
        assert (
            mgr._get_fuse_bind_source()
            == f"{settings.FUSE_MOUNT_DIR}/user_workspaces/u____x_y/workspace"
        )

    def test_invalid_agent_hash_never_returns_fuse_root(self):
        mgr = _make_mgr(agent_hash="BAD/HASH")
        src = mgr._get_fuse_bind_source()
        assert src != settings.FUSE_MOUNT_DIR
        assert src != "/tmp/x"
        assert src == ""


class TestIsFuseReady:
    def test_ready_when_root_has_workspace(self, tmp_path):
        (tmp_path / "workspace").mkdir()
        mgr = _make_mgr(fuse_mount_dir=str(tmp_path))
        with patch.object(settings, "FUSE_ENABLED", True), \
             patch("services.sandbox_manager._check_fuse_cached", return_value=True):
            assert mgr._is_fuse_ready() is True

    def test_ready_when_root_has_config(self, tmp_path):
        (tmp_path / "config").mkdir()
        mgr = _make_mgr(fuse_mount_dir=str(tmp_path))
        with patch.object(settings, "FUSE_ENABLED", True), \
             patch("services.sandbox_manager._check_fuse_cached", return_value=True):
            assert mgr._is_fuse_ready() is True

    def test_not_ready_when_root_missing(self, tmp_path):
        missing = tmp_path / "nope"
        mgr = _make_mgr(fuse_mount_dir=str(missing))
        with patch.object(settings, "FUSE_ENABLED", True), \
             patch("services.sandbox_manager._check_fuse_cached", return_value=True):
            assert mgr._is_fuse_ready() is False

    def test_not_ready_when_root_empty(self, tmp_path):
        mgr = _make_mgr(fuse_mount_dir=str(tmp_path))
        with patch.object(settings, "FUSE_ENABLED", True), \
             patch("services.sandbox_manager._check_fuse_cached", return_value=True):
            assert mgr._is_fuse_ready() is False


class TestBwrapBaseOptsWorkspaceBind:
    def test_binds_workspace_subdir_not_fuse_root(self, tmp_path):
        root = tmp_path / "feclaw-sandbox-abc"
        (root / "workspace").mkdir(parents=True)
        (root / "config").mkdir()
        mgr = _make_mgr(fuse_mount_dir=str(root))

        with patch.object(settings, "FUSE_ENABLED", True), \
             patch("services.sandbox_manager._check_fuse_cached", return_value=True):
            opts = mgr._build_bwrap_base_opts("/tmp/sandbox_x.py")

        pairs = [
            (opts[i], opts[i + 1], opts[i + 2])
            for i in range(len(opts) - 2)
            if opts[i] == "--bind"
        ]
        assert ("--bind", str(root / "workspace"), "/workspace") in pairs
        # 绝不能把 FUSE 根直接绑到 /workspace
        assert ("--bind", str(root), "/workspace") not in pairs

    def test_falls_back_to_uds_when_workspace_dir_missing(self, tmp_path):
        root = tmp_path / "feclaw-sandbox-empty"
        (root / "config").mkdir(parents=True)  # 根就绪，但没有 workspace 子目录
        mgr = _make_mgr(fuse_mount_dir=str(root))
        sock = tmp_path / "vfs.sock"
        sock.write_bytes(b"")

        with patch.object(settings, "FUSE_ENABLED", True), \
             patch("services.sandbox_manager._check_fuse_cached", return_value=True), \
             patch("services.vfs_uds_server.get_active_uds_path",
                   return_value=str(sock)), \
             patch("services.sandbox_manager.time.sleep"):
            opts = mgr._build_bwrap_base_opts("/tmp/sandbox_x.py")

        assert "/workspace" not in opts


class TestExecBashInSandboxCwd:
    def test_passes_workspace_cwd(self):
        from services.tools.bash_tools import BashToolsMixin

        svc = object.__new__(BashToolsMixin)
        svc._sandbox = MagicMock()
        svc._sandbox.exec_command.return_value = SimpleNamespace(
            stdout="ok", stderr="", timed_out=False
        )

        out = svc._exec_bash_in_sandbox("pwd")
        assert out == "ok"

        args, kwargs = svc._sandbox.exec_command.call_args
        assert kwargs.get("cwd") == "/workspace"
        assert args[0].startswith("/bin/bash -c ")
