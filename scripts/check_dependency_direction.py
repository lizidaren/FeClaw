#!/usr/bin/env python3
"""Dependency-direction gate for FeClaw (R11a).

This is a static, offline gate.  It never imports the application: every
Python file is parsed with :mod:`ast`, so no model client, database, storage,
network or scheduler is started.  Standard library only.

Checked rules
-------------
1. ``services-no-routers`` / ``services-no-templates`` / ``services-no-main``
   -- application services are the layer *below* transport.  They must not
   import ``routers/`` (the reverse edge ``services -> routers`` is exactly the
   dependency this gate exists to stop), the Jinja templates package, or the
   ``main`` entrypoint.
2. ``models-no-services`` / ``models-no-routers`` / ``models-no-main``
   -- the data layer must not depend on application services, transport or
   the entrypoint.
3. ``utils-no-services`` / ``utils-no-routers`` / ``utils-no-main``
   -- low-level helpers must not depend on application services, transport or
   the entrypoint.
4. ``app-runtime-top-level-business`` -- ``app_runtime.py`` must not import
   first-party business modules (``services`` / ``models`` / ``utils`` /
   ``routers`` / ``main``) at import time.  The import must live inside the
   function that uses it (the existing lazy pattern) or be injected through
   ``Runtime``.  Function/class-method imports are allowed for this rule only.

Import forms
------------
* ``import x.y`` and ``from x import y`` are both inspected.
* Relative imports (``from . import x`` / ``from ..pkg import y``) are resolved
  against the importing file's package before the rule is applied.
* ``importlib.import_module("x.y")`` and ``__import__("x.y")`` with a *literal*
  string are reported as warnings (``judged: false``): R11a requires them to be
  visible, but they never fail ``--strict``.  Dynamic targets computed at
  runtime (f-strings, variables) cannot be resolved statically and are not
  analysed; see ``notes/refactor/DEPENDENCY-DIRECTION.md`` for the limitation.

Output
------
``path:line:column: severity: message [rule]`` grouped by file, with the
violation count per file.  ``--json`` emits the same data plus ``by_file`` and
the rule catalogue.  ``--strict`` exits 1 when at least one violation exists;
without ``--strict`` the exit status is always 0 so the gate can be wired into
CI before the existing debt is paid down.  Invalid invocation exits 2.

Known limits (deliberate, documented rather than silently guessed):

* computed dynamic imports (``import_module(f"{prefix}.x")``) are not resolved;
* ``exec("import routers")`` and ``sys.path`` tricks are not analysed;
* an import is judged by its first-party top-level package only; re-export
  chains and runtime behaviour are out of scope for a static gate.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_ROOT = Path(__file__).resolve().parents[1]

# Packages whose files are parsed.  ``routers`` is intentionally not scanned:
# the legal direction is routers -> services, and every current rule is about
# *services / models / utils / app_runtime* importing upward.
SCANNED_PACKAGES: Tuple[str, ...] = ("services", "models", "utils")
APP_RUNTIME_REL = "app_runtime.py"
APP_RUNTIME_KEY = "app_runtime.py"

BUSINESS_ROOTS: Tuple[str, ...] = ("services", "routers", "models", "utils", "main")

EXCLUDED_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "_archive",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)


@dataclass(frozen=True)
class Rule:
    """One forbidden (importer, target) direction."""

    name: str
    importer: str
    forbidden: Tuple[str, ...]
    scope: str  # "any" (all imports) or "module" (import-time only)
    reason: str
    hint: str


RULES: Tuple[Rule, ...] = (
    Rule(
        name="services-no-routers",
        importer="services",
        forbidden=("routers",),
        scope="any",
        reason="services must not depend on routers (reverse transport dependency)",
        hint=(
            "inject a notification port from the router layer (callback / runtime "
            "event bus); never import routers.client_ws from services"
        ),
    ),
    Rule(
        name="services-no-templates",
        importer="services",
        forbidden=("templates",),
        scope="any",
        reason="services must not depend on presentation templates",
        hint="move rendering or template lookup to the router/channel layer",
    ),
    Rule(
        name="services-no-main",
        importer="services",
        forbidden=("main",),
        scope="any",
        reason="services must not depend on the application entrypoint main",
        hint="pass configuration/runtime explicitly; never import main",
    ),
    Rule(
        name="models-no-services",
        importer="models",
        forbidden=("services",),
        scope="any",
        reason="models must not depend on services",
        hint="move shared constants down to models/config, or accept them as parameters",
    ),
    Rule(
        name="models-no-routers",
        importer="models",
        forbidden=("routers",),
        scope="any",
        reason="models must not depend on routers",
        hint="the data layer must stay transport-agnostic",
    ),
    Rule(
        name="models-no-main",
        importer="models",
        forbidden=("main",),
        scope="any",
        reason="models must not depend on the application entrypoint main",
        hint="pass configuration explicitly; never import main",
    ),
    Rule(
        name="utils-no-services",
        importer="utils",
        forbidden=("services",),
        scope="any",
        reason="utils must not depend on services",
        hint="keep helpers below the application layer; invert the dependency",
    ),
    Rule(
        name="utils-no-routers",
        importer="utils",
        forbidden=("routers",),
        scope="any",
        reason="utils must not depend on routers",
        hint="keep helpers transport-agnostic; inject the caller's behaviour",
    ),
    Rule(
        name="utils-no-main",
        importer="utils",
        forbidden=("main",),
        scope="any",
        reason="utils must not depend on the application entrypoint main",
        hint="pass configuration explicitly; never import main",
    ),
    Rule(
        name="app-runtime-top-level-business",
        importer=APP_RUNTIME_KEY,
        forbidden=BUSINESS_ROOTS,
        scope="module",
        reason="app_runtime must not import business modules at import time",
        hint=(
            "move the import inside the function that uses it (existing lazy "
            "pattern), or pass the dependency through Runtime"
        ),
    ),
)

_RULES_BY_IMPORTER: Dict[str, Tuple[Rule, ...]] = {
    key: tuple(rule for rule in RULES if rule.importer == key)
    for key in {rule.importer for rule in RULES}
}


@dataclass(frozen=True)
class Finding:
    """One reported import edge (violation or warning)."""

    path: str
    line: int
    column: int
    rule: str
    severity: str
    scope: str
    form: str
    target: str
    message: str
    hint: str
    statement: str
    judged: bool = True

    def as_json(self) -> Dict[str, object]:
        return {
            "path": self.path,
            "line": self.line,
            "column": self.column,
            "rule": self.rule,
            "severity": self.severity,
            "scope": self.scope,
            "form": self.form,
            "target": self.target,
            "message": self.message,
            "hint": self.hint,
            "statement": self.statement,
            "judged": self.judged,
        }


@dataclass(frozen=True)
class ImportUse:
    """A resolved import occurrence discovered in one AST."""

    node: ast.AST
    targets: Tuple[str, ...]
    form: str
    scope: str
    dynamic: bool = False


def _package_parts(root: Path, path: Path) -> Tuple[str, ...]:
    """Return the Python package parts of *path* (``__package__`` equivalent)."""

    rel = path.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    # Both ``services/tools/foo.py`` and ``services/tools/__init__.py`` have
    # package parts ``('services', 'tools')``; ``app_runtime.py`` has ``()``.
    return tuple(parts[:-1])


class _ImportVisitor(ast.NodeVisitor):
    """Collect resolved import targets, tracking whether we are in a function."""

    def __init__(self, package_parts: Sequence[str]) -> None:
        self.package_parts = tuple(package_parts)
        self.uses: List[ImportUse] = []
        self.unresolved: List[Tuple[ast.AST, str, str]] = []
        self._function_depth = 0

    # -- scope tracking ---------------------------------------------------
    def _scope(self) -> str:
        return "function" if self._function_depth else "module"

    def _visit_function(self, node: ast.AST) -> None:
        # Decorators, defaults and annotations are evaluated while the module is
        # imported, so they stay at the current scope.  Only the body is
        # "inside a function" for import-scope purposes.
        for decorator in getattr(node, "decorator_list", ()):
            self.visit(decorator)
        arguments = getattr(node, "args", None)
        if arguments is not None:
            self.visit(arguments)
        returns = getattr(node, "returns", None)
        if returns is not None:
            self.visit(returns)
        self._function_depth += 1
        for statement in getattr(node, "body", ()):
            self.visit(statement)
        self._function_depth -= 1

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:  # noqa: N802
        self._visit_function(node)

    # -- static imports ---------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:  # noqa: N802
        scope = self._scope()
        targets = tuple(alias.name for alias in node.names)
        self.uses.append(ImportUse(node, targets, "import", scope))
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # noqa: N802
        scope = self._scope()
        if node.level:
            depth = node.level - 1
            if depth >= len(self.package_parts):
                # ``from ... import x`` above the top-level package.  Python
                # itself raises at import time; report it, do not judge it.
                raw = "." * node.level + (node.module or "")
                self.unresolved.append((node, raw, scope))
                return
            prefix = self.package_parts[: len(self.package_parts) - depth]
            if node.module:
                target = ".".join(prefix + tuple(node.module.split(".")))
                self.uses.append(ImportUse(node, (target,), "from-import", scope))
            else:
                targets = []
                for alias in node.names:
                    if alias.name == "*":
                        targets.append(".".join(prefix))
                    else:
                        targets.append(".".join(prefix + (alias.name,)))
                if targets:
                    self.uses.append(
                        ImportUse(node, tuple(targets), "from-import", scope)
                    )
        elif node.module:
            self.uses.append(
                ImportUse(node, (node.module,), "from-import", scope)
            )
        self.generic_visit(node)

    # -- dynamic imports with literal targets ----------------------------
    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        resolved = _dynamic_import_call(node)
        if resolved is not None:
            target, form = resolved
            self.uses.append(
                ImportUse(node, (target,), form, self._scope(), dynamic=True)
            )
        self.generic_visit(node)


def _is_importlib_reference(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "importlib"


def _dynamic_import_call(node: ast.Call) -> Optional[Tuple[str, str]]:
    """Return ``(target, form)`` for literal ``import_module``/``__import__``."""

    func = node.func
    form: Optional[str] = None
    if isinstance(func, ast.Name) and func.id == "__import__":
        form = "__import__"
    elif isinstance(func, ast.Name) and func.id == "import_module":
        form = "importlib.import_module"
    elif (
        isinstance(func, ast.Attribute)
        and func.attr == "import_module"
        and _is_importlib_reference(func.value)
    ):
        form = "importlib.import_module"
    if form is None:
        return None

    arg: Optional[ast.AST] = node.args[0] if node.args else None
    if arg is None:
        for keyword in node.keywords:
            if keyword.arg in {"name", "module"}:
                arg = keyword.value
                break
    if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
        return None
    target = arg.value.strip()
    if not target or target.startswith("."):
        return None
    return target, form


class DependencyChecker:
    """Parse the repository and collect dependency-direction findings."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.findings: List[Finding] = []
        self.warnings: List[Finding] = []

    # -- discovery --------------------------------------------------------
    def _iter_files(self) -> Iterable[Tuple[Path, str]]:
        for package in SCANNED_PACKAGES:
            base = self.root / package
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                rel_parts = path.relative_to(self.root).parts
                if any(part in EXCLUDED_DIR_NAMES for part in rel_parts):
                    continue
                yield path, package
        app_runtime = self.root / APP_RUNTIME_REL
        if app_runtime.is_file():
            yield app_runtime, APP_RUNTIME_KEY

    # -- checking ---------------------------------------------------------
    def run(self) -> Tuple[List[Finding], List[Finding]]:
        for path, importer_key in self._iter_files():
            self._check_file(path, importer_key)
        self.findings.sort(key=lambda item: (item.path, item.line, item.column))
        self.warnings.sort(key=lambda item: (item.path, item.line, item.column))
        return self.findings, self.warnings

    def _check_file(self, path: Path, importer_key: str) -> None:
        rel = path.relative_to(self.root).as_posix()
        try:
            source = path.read_text(encoding="utf-8-sig")
        except OSError as exc:  # pragma: no cover - readable checkout
            self.warnings.append(
                Finding(
                    path=rel,
                    line=0,
                    column=0,
                    rule="unreadable-file",
                    severity="warning",
                    scope="module",
                    form="file",
                    target=rel,
                    message=f"cannot read file: {exc}",
                    hint="fix file permissions; this file was not checked",
                    statement="",
                    judged=False,
                )
            )
            return
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError as exc:
            self.findings.append(
                Finding(
                    path=rel,
                    line=exc.lineno or 0,
                    column=exc.offset or 0,
                    rule="python-syntax",
                    severity="error",
                    scope="module",
                    form="file",
                    target=rel,
                    message=f"cannot parse file: {exc.msg}",
                    hint="fix the syntax error; this file's imports were not checked",
                    statement="",
                )
            )
            return

        visitor = _ImportVisitor(_package_parts(self.root, path))
        visitor.visit(tree)

        for use in visitor.uses:
            self._judge(rel, source, importer_key, use)
        for node, target, scope in visitor.unresolved:
            self.warnings.append(
                Finding(
                    path=rel,
                    line=getattr(node, "lineno", 0),
                    column=getattr(node, "col_offset", 0) + 1,
                    rule="unresolved-relative-import",
                    severity="warning",
                    scope=scope,
                    form="relative",
                    target=target,
                    message=f"relative import {target!r} goes above the top-level package",
                    hint="cannot judge this import; Python would fail at import time",
                    statement=_snippet(source, node),
                    judged=False,
                )
            )

    def _judge(
        self,
        rel: str,
        source: str,
        importer_key: str,
        use: ImportUse,
    ) -> None:
        rules = _RULES_BY_IMPORTER.get(importer_key, ())
        for target in use.targets:
            head = target.split(".")[0]
            for rule in rules:
                if head not in rule.forbidden:
                    continue
                if rule.scope == "module" and use.scope != "module":
                    continue
                message = f"{rule.reason}; found {target} ({use.scope} scope)"
                finding = Finding(
                    path=rel,
                    line=getattr(use.node, "lineno", 0),
                    column=getattr(use.node, "col_offset", 0) + 1,
                    rule=rule.name,
                    severity="warning" if use.dynamic else "error",
                    scope=use.scope,
                    form=use.form,
                    target=target,
                    message=message,
                    hint=rule.hint,
                    statement=_snippet(source, use.node),
                    judged=not use.dynamic,
                )
                if use.dynamic:
                    self.warnings.append(finding)
                else:
                    self.findings.append(finding)
                break


def _snippet(source: str, node: ast.AST) -> str:
    segment = ast.get_source_segment(source, node)
    if not segment:
        return ""
    compact = " ".join(segment.split())
    if len(compact) > 160:
        compact = compact[:157] + "..."
    return compact


def _render_text(
    findings: Sequence[Finding],
    warnings: Sequence[Finding],
    strict: bool,
) -> str:
    lines: List[str] = []
    grouped: Dict[str, List[Finding]] = {}
    for finding in findings:
        grouped.setdefault(finding.path, []).append(finding)

    for path in sorted(grouped):
        lines.append(f"{path} ({len(grouped[path])} violation(s))")
        for finding in grouped[path]:
            lines.append(
                f"  {finding.path}:{finding.line}:{finding.column}: "
                f"{finding.severity}: {finding.message} [{finding.rule}]"
            )
            if finding.statement:
                lines.append(f"      code: {finding.statement}")
            lines.append(f"      hint: {finding.hint}")

    if warnings:
        lines.append("")
        lines.append("warnings (reported, not judged; they never fail --strict):")
        for warning in warnings:
            lines.append(
                f"  {warning.path}:{warning.line}:{warning.column}: "
                f"warning: {warning.message} [{warning.rule}]"
            )

    files = len(grouped)
    lines.append("")
    lines.append(
        f"dependency-direction: {len(findings)} violation(s) in {files} file(s), "
        f"{len(warnings)} warning(s)"
    )
    for path in sorted(grouped):
        lines.append(f"  {path}: {len(grouped[path])}")
    if strict:
        lines.append("result: FAIL (strict)" if findings else "result: PASS (strict)")
    elif findings:
        lines.append(
            "result: VIOLATIONS (non-strict, exit 0; use --strict to gate CI)"
        )
    else:
        lines.append("result: PASS")
    return "\n".join(lines)


def _payload(
    root: Path,
    findings: Sequence[Finding],
    warnings: Sequence[Finding],
    strict: bool,
) -> Dict[str, object]:
    by_file: Dict[str, int] = {}
    for finding in findings:
        by_file[finding.path] = by_file.get(finding.path, 0) + 1
    return {
        "schema": "feclaw-dependency-direction/1",
        "root": str(root),
        "strict": bool(strict),
        "ok": not findings,
        "violations": len(findings),
        "files": len(by_file),
        "by_file": dict(sorted(by_file.items())),
        "rules": [rule.name for rule in RULES],
        "findings": [finding.as_json() for finding in findings],
        "warning_count": len(warnings),
        "warnings": [warning.as_json() for warning in warnings],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Static dependency-direction gate for FeClaw (R11a). "
            "The application is never imported."
        ),
    )
    parser.add_argument(
        "--root",
        default=str(DEFAULT_ROOT),
        help="repository root to check (default: the checkout containing this script)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 when at least one violation exists (default: exit 0)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON instead of the grouped text report",
    )
    args = parser.parse_args(argv)

    try:
        root = Path(args.root).resolve(strict=True)
    except OSError as exc:
        print(f"error: cannot resolve --root {args.root!r}: {exc}", file=sys.stderr)
        return 2
    if not root.is_dir():
        print(f"error: --root {str(root)!r} is not a directory", file=sys.stderr)
        return 2

    checker = DependencyChecker(root)
    findings, warnings = checker.run()

    if args.json:
        print(
            json.dumps(
                _payload(root, findings, warnings, args.strict),
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(_render_text(findings, warnings, args.strict))

    if args.strict and findings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
