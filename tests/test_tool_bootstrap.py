"""
R1a — 确定性 builtin 工具 bootstrap（tests/test_tool_bootstrap.py）

证明工具集合与「路由模式」「create_app 次数」「import 时机」解耦：
    • bootstrap_builtin_tools() 幂等，返回固定的排序工具名集合；
    • 构造 cold + 两个 normal app 不改变 TOOL_REGISTRY（eb6ebd7 基线 63 个）；
    • 重复 create_app 不重复注册工具（装饰器只执行一次）。

与 test_app_composition.py 一样：纯构造，不进入真实 lifespan、不连真实服务，
不使用 conftest.py::real_db 的 sys.modules 扫描夹具。

设计说明：本轮 R1a **保留 main.py 顶层的 eager import**（所有 router 在 import
期一次性加载），因此 services/__init__ → agent_tools_service → services.tools
的 @tool 装饰器在进程早期就把全部内置工具登记完毕。bootstrap_builtin_tools()
显式 import services.tools，使这个契约成为可见、可测试的确定性 shim，而不是
依赖偶然的 import 链；将来若改为延迟路由导入，这个 shim 就是需要加强的兼容点。
"""
import main
from services.tool_registry import TOOL_REGISTRY

EXPECTED_TOOL_COUNT = 58  # eb6ebd7 基线 63；2026-12-20 清理 4 个僵尸/冗余工具后 -4（另 +3 为新工具）；
# 2026-12-23 AGSX 沙箱主路径：删除 python_background/python_task_list/python_task_stop/python_task_output → -4

_BASELINE = dict(
    expose_docs=False,
    desktop_enabled=False,
    start_background_tasks=False,
)


def _names():
    return tuple(sorted(TOOL_REGISTRY))


def test_bootstrap_registers_full_builtin_set():
    names = main.bootstrap_builtin_tools()
    assert len(names) == EXPECTED_TOOL_COUNT
    assert names == _names()


def test_bootstrap_is_idempotent():
    first = main.bootstrap_builtin_tools()
    second = main.bootstrap_builtin_tools()
    assert first == second


def test_tool_set_independent_of_app_mode_and_app_count():
    """构造 cold + 两个 normal app 不改变工具集合（不随路由模式变化）。"""
    before = _names()
    main.create_app(mode="cold", **_BASELINE)
    main.create_app(mode="normal", **_BASELINE)
    main.create_app(mode="normal", **_BASELINE)
    assert _names() == before
    assert len(TOOL_REGISTRY) == EXPECTED_TOOL_COUNT


def test_no_duplicate_tool_registration_on_repeated_create_app():
    """重复 create_app 不因重新执行装饰器而重复注册工具。"""
    before = len(TOOL_REGISTRY)
    for _ in range(3):
        main.create_app(mode="normal", **_BASELINE)
    assert len(TOOL_REGISTRY) == before


def test_bootstrap_matches_registry_across_mode_switch():
    """bootstrap 返回值始终等于当前注册表排序快照，cold/normal 一致。"""
    main.create_app(mode="cold", **_BASELINE)
    assert main.bootstrap_builtin_tools() == _names()
    main.create_app(mode="normal", **_BASELINE)
    assert main.bootstrap_builtin_tools() == _names()
