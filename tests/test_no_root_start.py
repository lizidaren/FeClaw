"""root 启动禁令 + bwrap 显式 --unshare-user 的回归测试（2026-12-06 红队修复）。

背景：bwrap 以 root 运行时不自动 unshare-user，沙箱内会成为宿主 root +
全部 capability（实测 CapEff=000001ffffffffff，可 mount、可 setrlimit 解除
全部资源限制）。修法两层：
1. sandbox_manager 显式加 --unshare-user（与运行身份无关）；
2. main.create_app 默认拒绝 root 启动（FECLAW_ALLOW_ROOT=1 才放行）。
"""
import inspect
import os

import pytest

from main import _assert_not_root


def test_non_root_is_allowed(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    _assert_not_root()  # 不抛


def test_root_is_rejected(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.delenv("FECLAW_ALLOW_ROOT", raising=False)
    with pytest.raises(RuntimeError, match="不允许以 root 启动"):
        _assert_not_root()


def test_root_allowed_with_explicit_env(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setenv("FECLAW_ALLOW_ROOT", "1")
    _assert_not_root()  # 显式逃生阀，不抛


def test_create_app_calls_the_guard():
    """create_app 必须调用守卫（防止以后被误删）。"""
    import main

    src = inspect.getsource(main.create_app)
    assert "_assert_not_root()" in src


def test_bwrap_command_has_explicit_unshare_user():
    """bwrap 命令必须显式 --unshare-user，不能依赖『非 root 时 bwrap 自动做』。"""
    from services.sandbox_manager import SandboxManager

    src = inspect.getsource(SandboxManager._build_bwrap_base_opts)
    assert '"--unshare-user"' in src
