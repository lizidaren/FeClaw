"""R1c 静态契约：CI 工作流与测试分层配置。

本文件只读取仓库文件并用标准库（ast / re / pathlib）做断言，
不 import 应用、不连 MySQL/Redis/浏览器、不启动服务，可离线运行。

它把下面两条容易静默回归的约束固化成可执行门禁，并各带一个负对照：
  1. tests/conftest.py 的真实 MySQL 连接只认 TEST_DATABASE_URL，
     绝不回退 DATABASE_URL；
  2. .github/workflows/ci.yml 的 MySQL job 对 pytest 5 号退出码
     （未收集到 -m mysql 用例）不得放行（禁止状态捕获/零退出码改写）。
另检查 CI 分层与既有有价值门禁未被拆掉。
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFTEST = ROOT / "tests" / "conftest.py"
CI = ROOT / ".github" / "workflows" / "ci.yml"

# 这些写法都会把 pytest 的非零退出码（尤其是 5）吞成成功或绕过失败。
_FORBIDDEN_CI = ("exit 0", "set +e", "|| true", "continue-on-error")


def conftest_has_database_url_fallback(source: str) -> bool:
    """conftest 中是否出现把 DATABASE_URL 当作精确字符串键的用法。

    只要源码里出现值为 "DATABASE_URL" 的字符串常量（例如
    os.environ.get("DATABASE_URL") 或 ("TEST_DATABASE_URL", "DATABASE_URL")），
    即视为存在回退风险。文档字符串/注释里包含该词但值不等于它，不会误报。
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == "DATABASE_URL":
            return True
    return False


def conftest_uses_test_database_url(source: str) -> bool:
    """是否显式以 TEST_DATABASE_URL 作为测试连接来源。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == "TEST_DATABASE_URL":
            return True
    return False


def ci_has_exit5_bypass(text: str) -> bool:
    """CI 文本里是否存在吞掉 pytest 退出码的包装（去掉注释后检查）。"""
    for raw in text.splitlines():
        line = raw.split("#", 1)[0]
        for pattern in _FORBIDDEN_CI:
            if pattern in line:
                return True
    return False


def _read(path: Path) -> str:
    assert path.is_file(), f"缺少必须随仓库提交的文件：{path.relative_to(ROOT)}"
    return path.read_text(encoding="utf-8")


# ── 1. conftest：真实 MySQL 只认 TEST_DATABASE_URL ────────────────────────

def test_conftest_mysql_only_test_database_url():
    source = _read(CONFTEST)
    assert conftest_uses_test_database_url(source), (
        "conftest 必须显式读取 TEST_DATABASE_URL 作为唯一测试连接来源"
    )
    assert not conftest_has_database_url_fallback(source), (
        "conftest 不得回退到 DATABASE_URL（真实 MySQL 集成只使用测试专用库）"
    )


def test_conftest_reports_unverified_on_missing_mysql():
    source = _read(CONFTEST)
    assert "UNVERIFIED" in source and "未验证" in source, (
        "缺真实 MySQL 时必须明确报告 UNVERIFIED / 未验证"
    )
    # mysql_engine 必须通过 pytest.skip 显式跳过，而不是伪造通过。
    tree = ast.parse(source)
    engine = next(
        (n for n in ast.walk(tree)
         if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "mysql_engine"),
        None,
    )
    assert engine is not None, "缺少 mysql_engine fixture"
    seg = ast.get_source_segment(source, engine) or ""
    assert "pytest.skip" in seg, "mysql_engine 缺服务时必须 pytest.skip"


def test_conftest_contract_has_negative_control():
    """负对照：把 DATABASE_URL 回退注入 _mysql_url，门禁必须变红。"""
    clean = _read(CONFTEST)
    old = '    value = (os.environ.get("TEST_DATABASE_URL") or "").strip()'
    new = '    value = (os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or "").strip()'
    assert old in clean, "负对照锚点需与 conftest 保持同步"
    broken = clean.replace(old, new, 1)
    assert broken != clean
    assert not conftest_has_database_url_fallback(clean)
    assert conftest_has_database_url_fallback(broken), (
        "注入 DATABASE_URL 回退后，门禁必须能识别并变红"
    )


# ── 2. CI：MySQL job 的 exit 5 不得放行 ──────────────────────────────────

def test_ci_mysql_exit5_is_not_swallowed():
    text = _read(CI)
    assert not ci_has_exit5_bypass(text), (
        "MySQL/测试 job 不得用状态捕获或零退出码改写放行 pytest 5 号退出码"
    )
    # mysql 层必须是直接运行、只跑 -m mysql；未收集到用例(5)会自然失败。
    assert re.search(r"run: python -m pytest tests -m mysql", text), (
        "mysql-contracts 必须直接运行 pytest -m mysql（无包装）"
    )


def test_ci_contract_has_negative_control():
    """负对照：注入退出码放行写法，门禁必须变红。"""
    clean = _read(CI)
    old = "python -m pytest tests -m mysql -ra -q"
    assert old in clean, "负对照锚点需与 ci.yml 保持同步"
    broken = clean.replace(old, old + " || true", 1)
    assert broken != clean
    assert not ci_has_exit5_bypass(clean)
    assert ci_has_exit5_bypass(broken), (
        "注入退出码放行包装后，门禁必须能识别并变红"
    )


# ── 3. CI：分层清晰、保留既有有价值门禁 ──────────────────────────────────

def test_ci_layers_are_explicit_and_separate():
    text = _read(CI)
    # 三个独立 job 键。
    for key in ("contracts:", "tests:", "mysql-contracts:"):
        assert re.search(r"^  " + re.escape(key) + r"\s*$", text, re.M), (
            f"缺少独立 job：{key}"
        )
    # 默认层明确排除外部层标记；MySQL 层单独跑 -m mysql。二者不等价。
    assert '-m "not mysql and not browser and not network and not sandbox"' in text, (
        "默认 unit/component 层必须显式排除 mysql/browser/network/sandbox"
    )
    assert "python -m pytest tests -m mysql" in text
    assert "TEST_DATABASE_URL:" in text, "MySQL 层必须提供 TEST_DATABASE_URL"


def test_ci_keeps_existing_valuable_gates():
    text = _read(CI)
    required = [
        "python scripts/check_contracts.py",                # 静态契约门禁
        "from models.database import init_db; init_db()",   # 新部署建表
        "python scripts/migrate_learning_runtime.py --apply",  # MySQL 迁移
        "requirements.lock",                               # 唯一锁定依赖
        'python-version: "3.12"',                          # Python 3.12
        "mysql:8.4",                                       # 真 MySQL 服务
        "-ra",                                             # 打印外部层 skip 理由
    ]
    for needle in required:
        assert needle in text, f"CI 丢失既有有价值门禁：{needle}"
