"""回归：bash 复合命令里的 python3 -c / python3 -m 不能掉进 VFS 分支返回「(无 Python 命令)」。"""

import asyncio

from services.tools.bash_tools import BashToolsMixin


def _tool_with_fake_python(result="RUNNING_PYTHON"):
    tool = object.__new__(BashToolsMixin)
    seen = {}

    class _VFS:
        def execute(self, cmd):
            seen.setdefault("vfs", []).append(cmd)
            return ""

    tool._vfs = _VFS()

    async def _fake_exec_python(command):
        seen.setdefault("python", []).append(command)
        return result

    tool._exec_python = _fake_exec_python
    return tool, seen


def test_compound_python_c_routed_to_python():
    tool, seen = _tool_with_fake_python()
    out = asyncio.run(tool._exec_python_compound("cd /workspace && python3 -c 'print(1)'"))
    assert out == "RUNNING_PYTHON"
    assert seen["python"] == ["python3 -c 'print(1)'"]
    assert seen["vfs"] == ["cd /workspace"]


def test_compound_python_m_routed_to_python():
    tool, seen = _tool_with_fake_python()
    out = asyncio.run(tool._exec_python_compound("python3 -m pip list && echo done"))
    assert out == "RUNNING_PYTHON"
    assert seen["python"] == ["python3 -m pip list"]


def test_compound_without_python_still_reports_missing():
    tool, seen = _tool_with_fake_python()
    out = asyncio.run(tool._exec_python_compound("cd /workspace && ls"))
    assert out == "(无 Python 命令)"
    assert "python" not in seen
