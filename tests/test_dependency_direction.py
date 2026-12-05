"""Tests for the R11a dependency-direction gate.

Every test builds its own miniature repository under ``tmp_path`` (or checks the
real checkout read-only) and runs ``scripts/check_dependency_direction.py`` as a
subprocess.  The checker is standard-library only and never imports the
application, so these tests need no database, model or network.

The current repository is deliberately **not** asserted to be clean: R11a only
produces the violation list, the fixes belong to R11b/R11c.  What is asserted is
that the reported violation count equals the emitted finding list, so the gate
cannot hide debt behind a summary number.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
import sysconfig
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECKER = REPO_ROOT / "scripts" / "check_dependency_direction.py"

ALL_RULES = {
    "services-no-routers",
    "services-no-templates",
    "services-no-main",
    "models-no-services",
    "models-no-routers",
    "models-no-main",
    "utils-no-services",
    "utils-no-routers",
    "utils-no-main",
    "app-runtime-top-level-business",
}


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    return path


def _make_tree(root: Path) -> Path:
    for package in ("services", "models", "utils", "routers", "templates"):
        (root / package).mkdir(parents=True, exist_ok=True)
    for package in ("services", "models", "utils", "routers"):
        _write(root, f"{package}/__init__.py", "")
    return root


def _run(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CHECKER), "--root", str(root), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


def _run_json(root: Path, *args: str) -> tuple[subprocess.CompletedProcess, dict]:
    completed = _run(root, "--json", *args)
    assert completed.stdout.strip(), completed.stderr
    return completed, json.loads(completed.stdout)


def _findings_by_rule(payload: dict) -> dict:
    grouped: dict = {}
    for finding in payload["findings"]:
        grouped.setdefault(finding["rule"], []).append(finding)
    return grouped


def _make_positive_sample(tmp_path: Path) -> Path:
    """A miniature repository containing at least one violation per rule."""
    root = _make_tree(tmp_path / "positive")

    _write(
        root,
        "services/imports_routers.py",
        """
        from routers.client_ws import manager
        import routers.feclaw_domain
        """,
    )
    _write(
        root,
        "services/lazy_routers.py",
        """
        def push(payload):
            from routers.client_ws import send_to_client

            return send_to_client(payload)
        """,
    )
    _write(root, "services/imports_templates.py", "from templates import base\n")
    _write(root, "services/imports_main.py", "from main import app\n")

    _write(
        root,
        "models/imports_services.py",
        "from services.chat_service import ChatService\n",
    )
    _write(root, "models/imports_routers.py", "import routers.client_ws\n")
    _write(root, "models/imports_main.py", "import main\n")

    _write(
        root,
        "utils/imports_services.py",
        "from services import tool_registry\n",
    )
    _write(root, "utils/imports_routers.py", "from routers import client_ws\n")
    _write(root, "utils/imports_main.py", "from main import app\n")

    _write(
        root,
        "app_runtime.py",
        """
        from models import database


        def build_runtime():
            # Allowed for this rule only: the import is lazy.
            from services.chat_service import ChatService

            return ChatService, database
        """,
    )
    return root


def _make_clean_sample(tmp_path: Path) -> Path:
    """A miniature repository with only the legal dependency directions."""
    root = _make_tree(tmp_path / "clean")

    _write(
        root,
        "services/uses_lower_layers.py",
        """
        from models import orm
        from utils import auth
        from config import settings
        """,
    )
    _write(root, "services/tools/__init__.py", "")
    _write(
        root,
        "services/tools/relative.py",
        """
        from .. import models
        from . import sibling
        """,
    )
    _write(root, "services/tools/sibling.py", "VALUE = 1\n")
    _write(root, "models/uses_utils.py", "import utils.auth\n")
    _write(
        root,
        "routers/uses_services.py",
        "from services.chat_service import ChatService\n",
    )
    _write(
        root,
        "app_runtime.py",
        """
        def build_runtime():
            from services.chat_service import ChatService
            from models import database

            return ChatService, database
        """,
    )
    return root


def test_repository_report_is_self_consistent():
    """Current repo: strict count equals the emitted list (never hardcode 0)."""
    completed, payload = _run_json(REPO_ROOT, "--strict")

    assert payload["schema"] == "feclaw-dependency-direction/1"
    assert payload["violations"] == len(payload["findings"])
    assert payload["violations"] == sum(payload["by_file"].values())
    assert payload["files"] == len(payload["by_file"])
    assert completed.returncode == (1 if payload["violations"] else 0)
    assert payload["ok"] is (payload["violations"] == 0)
    assert set(payload["rules"]) == ALL_RULES
    for finding in payload["findings"]:
        assert (REPO_ROOT / finding["path"]).is_file()
        assert finding["line"] > 0
        assert finding["rule"] in ALL_RULES
        assert finding["severity"] == "error"
        assert finding["judged"] is True

    # The gate can be wired in before the debt is paid down: default exit is 0.
    default_run, default_payload = _run_json(REPO_ROOT)
    assert default_run.returncode == 0
    assert default_payload["violations"] == payload["violations"]


def test_services_layer_has_no_router_dependency_after_r11b_c1():
    """R11b c1：``services → routers`` 的 10 条反向依赖必须全部消失。

    与上一个用例的分工：上一个只证明「计数 = 清单长度」，不把当前债伪装成 0；
    本用例证明通知端口落地后 services 层不再持有任何 routers 反向 import。
    回退任一端口化改动（例如把 ``get_client_notifier()`` 换回
    ``from routers.client_ws import manager``）都会以具体 ``path:line`` 失败。
    """
    completed, payload = _run_json(REPO_ROOT, "--strict")

    services_findings = [
        finding
        for finding in payload["findings"]
        if finding["path"].startswith("services/")
    ]
    assert services_findings == [], [
        f"{finding['path']}:{finding['line']} -> {finding['target']}"
        for finding in services_findings
    ]
    # 端口化覆盖的 6 个文件逐个断言，避免「总数对但漏了某个文件」。
    for relative in (
        "services/chat_service.py",
        "services/desktop_relay.py",
        "services/group_service.py",
        "services/interrupt_controller.py",
        "services/moments_service.py",
        "services/tools/reply_buffer_tools.py",
    ):
        assert relative not in payload["by_file"], relative
    assert completed.returncode == (1 if payload["violations"] else 0)


def test_repository_reaches_zero_violations_after_r11b():
    """R11b 收口（c1 端口 + c2 常量下移）后：依赖方向必须真正归零。

    与 ``test_repository_report_is_self_consistent`` 的分工：那个只证明
    「计数 = 清单长度」，不把当前债伪装成 0；本用例证明 11 条反向依赖已全部
    拆除（strict exit 0）。任一反向 import 回归都会以具体 ``path:line target``
    失败，而不是只看到数字变大。
    """
    completed, payload = _run_json(REPO_ROOT, "--strict")

    assert payload["violations"] == 0, [
        f"{finding['path']}:{finding['line']} -> {finding['target']}"
        for finding in payload["findings"]
    ]
    assert payload["by_file"] == {}
    assert payload["files"] == 0
    assert completed.returncode == 0
    assert payload["ok"] is True


def test_every_rule_is_reported_on_the_positive_sample(tmp_path):
    root = _make_positive_sample(tmp_path)

    completed, payload = _run_json(root, "--strict")

    assert completed.returncode == 1
    assert payload["violations"] == 12
    by_rule = _findings_by_rule(payload)
    assert set(by_rule) == ALL_RULES
    assert len(by_rule["services-no-routers"]) == 3  # 2 module + 1 lazy

    lazy = [
        finding
        for finding in by_rule["services-no-routers"]
        if finding["path"] == "services/lazy_routers.py"
    ]
    assert lazy and lazy[0]["scope"] == "function"

    app_runtime = by_rule["app-runtime-top-level-business"]
    assert len(app_runtime) == 1
    assert app_runtime[0]["path"] == "app_runtime.py"
    assert app_runtime[0]["target"] == "models"
    assert app_runtime[0]["scope"] == "module"

    for finding in payload["findings"]:
        assert finding["line"] > 0
        assert finding["statement"]
        assert finding["hint"]


def test_clean_sample_passes_strict_mode(tmp_path):
    root = _make_clean_sample(tmp_path)

    completed, payload = _run_json(root, "--strict")

    assert completed.returncode == 0
    assert payload["ok"] is True
    assert payload["violations"] == 0
    assert payload["files"] == 0
    assert payload["findings"] == []
    assert payload["warning_count"] == 0


def test_non_strict_mode_reports_but_does_not_fail(tmp_path):
    root = _make_positive_sample(tmp_path)

    completed = _run(root)

    assert completed.returncode == 0
    assert "VIOLATIONS (non-strict" in completed.stdout
    assert "result: FAIL" not in completed.stdout

    strict = _run(root, "--strict")
    assert strict.returncode == 1
    assert "result: FAIL (strict)" in strict.stdout


def test_text_report_is_grouped_by_file_with_line_and_rule(tmp_path):
    root = _make_tree(tmp_path / "text")
    _write(root, "services/a.py", "from routers.x import y\nimport main\n")
    _write(root, "models/a.py", "from services.b import c\n")

    completed = _run(root)

    assert completed.returncode == 0
    assert "services/a.py (2 violation(s))" in completed.stdout
    assert "models/a.py (1 violation(s))" in completed.stdout
    assert "services/a.py:1:1:" in completed.stdout
    assert "services/a.py:2:1:" in completed.stdout
    assert "[services-no-routers]" in completed.stdout
    assert "[services-no-main]" in completed.stdout
    assert "[models-no-services]" in completed.stdout
    assert "dependency-direction: 3 violation(s) in 2 file(s), 0 warning(s)" in completed.stdout


def test_literal_dynamic_imports_are_reported_but_not_judged(tmp_path):
    root = _make_tree(tmp_path / "dynamic")
    _write(
        root,
        "services/dynamic.py",
        """
        import importlib


        def push():
            importlib.import_module("routers.client_ws")
            __import__("routers.other")
            importlib.import_module(f"routers.{name}")
        """,
    )
    _write(root, "services/bad_relative.py", "from ...routers import x\n")

    completed, payload = _run_json(root, "--strict")

    # Warnings only: --strict must stay green while they remain visible.
    assert completed.returncode == 0
    assert payload["violations"] == 0
    assert payload["findings"] == []
    assert payload["warning_count"] == 3
    assert {warning["rule"] for warning in payload["warnings"]} == {
        "services-no-routers",
        "unresolved-relative-import",
    }
    assert all(warning["judged"] is False for warning in payload["warnings"])
    assert all(warning["severity"] == "warning" for warning in payload["warnings"])
    dynamic_targets = {
        warning["target"]
        for warning in payload["warnings"]
        if warning["rule"] == "services-no-routers"
    }
    assert dynamic_targets == {"routers.client_ws", "routers.other"}

    text_run = _run(root)
    assert "warnings (reported, not judged" in text_run.stdout


def test_invalid_root_is_a_usage_error(tmp_path):
    completed = _run(tmp_path / "does-not-exist", "--json")

    assert completed.returncode == 2
    assert "cannot resolve --root" in completed.stderr


def test_checker_is_stdlib_only_and_never_imports_the_application():
    source = CHECKER.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(CHECKER))

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "the checker must not use relative imports"
            if node.module:
                imported_roots.add(node.module.split(".")[0])

    assert imported_roots, "expected the checker to import its stdlib dependencies"
    first_party = {
        "services",
        "models",
        "utils",
        "routers",
        "templates",
        "config",
        "main",
        "app_runtime",
    }
    assert imported_roots.isdisjoint(first_party)

    stdlib_dir = Path(sysconfig.get_paths()["stdlib"]).resolve()
    for name in sorted(imported_roots):
        if name == "__future__":
            continue
        spec = importlib.util.find_spec(name)
        assert spec is not None, name
        origin = spec.origin or ""
        if origin in {"built-in", "frozen"}:
            continue
        assert Path(origin).resolve().is_relative_to(stdlib_dir), (name, origin)

    # Self-check on the real repository: the checker file itself is never a
    # violation (it is under scripts/, outside every layered package).
    _, payload = _run_json(REPO_ROOT)
    assert all(
        finding["path"] != "scripts/check_dependency_direction.py"
        for finding in payload["findings"]
    )
