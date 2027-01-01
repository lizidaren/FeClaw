"""回归：AGSX 命令非零退出（e2b CommandExitException）应作为正常结果返回，不能当沙箱故障回退本地。"""

from services.agsx_sandbox import AgsxSandboxService


class _ExitExc(Exception):
    def __init__(self, exit_code, stdout="", stderr=""):
        super().__init__(f"Command exited with code {exit_code}")
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class _Commands:
    def __init__(self, exc):
        self.exc = exc

    def run(self, *a, **k):
        raise self.exc


class _SB:
    def __init__(self, exc):
        self.commands = _Commands(exc)


def test_nonzero_exit_returns_result_not_exception():
    svc = AgsxSandboxService()
    sb = _SB(_ExitExc(1, stdout="no match\n", stderr="grep: nope"))
    res = svc._run_foreground(sb, "grep nope", timeout=5, cwd="/workspace")
    assert res.exit_code == 1
    assert res.stdout == "no match\n"
    assert res.stderr == "grep: nope"
    assert res.timed_out is False


def test_timeout_exit_124_marked_timed_out():
    svc = AgsxSandboxService()
    sb = _SB(_ExitExc(124, stdout="", stderr=""))
    res = svc._run_foreground(sb, "sleep 999", timeout=5, cwd="/workspace")
    assert res.exit_code == 124
    assert res.timed_out is True


def test_unrelated_exception_still_raises():
    svc = AgsxSandboxService()
    sb = _SB(RuntimeError("network down"))
    try:
        svc._run_foreground(sb, "ls", timeout=5, cwd="/workspace")
    except RuntimeError as e:
        assert "network down" in str(e)
    else:
        raise AssertionError("unrelated exception should propagate (caller handles fallback)")
