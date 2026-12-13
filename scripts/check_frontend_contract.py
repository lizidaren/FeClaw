#!/usr/bin/env python3
"""FeClaw 前端数据契约静态检查（S0 基线固化）

只依赖 Python 标准库，**不 import 应用**（不连 DB、不读 config、不触发 main.py 副作用），
所以可以在任何环境（含无 venv 的 CI 前置步骤）直接跑。

它把 ``notes/refactor/FRONTEND-CONTRACT.md`` §3 的「值不可靠」清单变成可执行的残留检查：

  [A] localStorage JWT 门禁 —— ``localStorage.getItem('feclaw_jwt')``
      T18a 起浏览器会话只在 HttpOnly cookie 里，这个键**没有任何写入方**；
      拿它当登录判据会把 cookie-only 用户误踢回 /login。（§3.1）
  [B] 手拼 Bearer —— ``Bearer ${...}`` / ``'Bearer ' + ...``
      前端自己拼认证头，取到的是已死的 localStorage 值 ⇒ ``Bearer null``
      会盖掉有效 cookie（服务端 Bearer 优先）。（§4.1）
      出站调用第三方 API 的 ``Bearer ${api_key}`` 不算，已按表达式白名单跳过。
  [C] 未加载安全渲染边界的原始插值 —— 文件里没有 safe-render / DOMPurify，
      却把 ``${...}`` 拼进 ``innerHTML``（且不是 escapeHtml 之类的包装）。（§3.22）

设计取舍：**允许残留**。S1 只清理门禁页，S3/S6/S8 才逐步清零；本脚本先做到
「跑一次就能看见全部剩余位置」，因此默认退出码 0，只有 ``--strict`` 才在
有发现时返回 1（给后续阶段的 CI 门禁用）。

用法::

    python scripts/check_frontend_contract.py              # 报告（退出码 0）
    python scripts/check_frontend_contract.py --strict     # 有发现 ⇒ 退出码 1
    python scripts/check_frontend_contract.py --format json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

ROOT = Path(__file__).resolve().parents[1]

# ── 扫描范围 ────────────────────────────────────────────────────────────────
TEMPLATE_DIR = ROOT / "templates"
ROUTER_DIR = ROOT / "routers"
STATIC_JS_DIR = ROOT / "static" / "js"

# [A] 只匹配真正的调用，不匹配注释里提到的键名
RE_LOCALSTORAGE_JWT = re.compile(
    r"""localStorage\s*\.\s*getItem\s*\(\s*['"]feclaw_jwt['"]\s*\)"""
)

# [B] Bearer 拼接：模板字面量或字符串相加
RE_BEARER_CONCAT = re.compile(r"""Bearer\s*(?:\$\{[^}]*\}|['"]\s*\+)""")

# [B] 白名单：显式凭据（出站第三方调用 / Auth.setMobileToken 的合法 Bearer 分支）
BEARER_ALLOW = re.compile(
    r"""api_key|API_KEY|apiKey|access_token|accessToken|mobileToken|process\.env""",
    re.IGNORECASE,
)

# 安全渲染边界：文件里出现任一标记即视为「已加载统一边界」，[C] 不再告警
SAFE_RENDER_MARKERS = (
    "FeClawSafeRender",
    "safe-render.js",
    "DOMPurify",
    "renderMarkdownSafe",
)

# [C] 已转义的插值表达式（这些不算裸插值）
ESCAPED_EXPR = re.compile(
    r"""escapeHtml|escapeAttr|escapeJsStr|escape_text|renderMarkdownSafe|sanitize""",
    re.IGNORECASE,
)

RE_INNER_HTML = re.compile(r"""innerHTML\s*\+?=\s*""")
RE_INTERP = re.compile(r"\$\{([^{}]*)\}")

MAX_LOOKAHEAD = 600  # innerHTML 赋值后向后看多少个字符找插值

# 注释行不参与判定（否则「文档里写了这个反例」也会被算成残留）
_COMMENT_PREFIXES = ("//", "*", "/*", "*/", "#", "<!--", "-->")


def _iter_scan_files() -> Iterable[Path]:
    """按稳定顺序产出要扫描的文件。"""
    if TEMPLATE_DIR.is_dir():
        for p in sorted(TEMPLATE_DIR.rglob("*.html")):
            yield p
    # router 里的内联页面同样承载前端契约（约 2300 行内联 JS）
    if ROUTER_DIR.is_dir():
        for p in sorted(ROUTER_DIR.glob("*.py")):
            yield p
    if STATIC_JS_DIR.is_dir():
        for p in sorted(STATIC_JS_DIR.glob("*.js")):
            yield p


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _rel(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:  # pragma: no cover - 只在本仓库内扫描
        return str(path)


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _snippet(line: str, limit: int = 160) -> str:
    s = " ".join(line.strip().split())
    return s[:limit]


def _is_comment_line(line: str) -> bool:
    s = line.strip()
    return bool(s) and s.startswith(_COMMENT_PREFIXES)


def scan_a(text: str) -> List[Tuple[int, str]]:
    """[A] localStorage.feclaw_jwt 读取点。"""
    out: List[Tuple[int, str]] = []
    lines = text.splitlines()
    for m in RE_LOCALSTORAGE_JWT.finditer(text):
        line_no = _line_of(text, m.start())
        line = lines[line_no - 1] if line_no - 1 < len(lines) else ""
        if _is_comment_line(line):
            continue
        out.append((line_no, _snippet(line)))
    return out


def scan_b(text: str) -> List[Tuple[int, str]]:
    """[B] 手拼 Bearer（跳过显式凭据白名单）。"""
    out: List[Tuple[int, str]] = []
    lines = text.splitlines()
    for m in RE_BEARER_CONCAT.finditer(text):
        expr = m.group(0)
        # 同一行内联的上下文也参与白名单判定（例如 f"Bearer {api_key}"）
        line_no = _line_of(text, m.start())
        line = lines[line_no - 1] if line_no - 1 < len(lines) else ""
        if _is_comment_line(line):
            continue
        if BEARER_ALLOW.search(expr) or BEARER_ALLOW.search(line):
            continue
        out.append((line_no, _snippet(line)))
    return out


def _is_page_like(text: str) -> bool:
    """只对「会产出前端」的文件做 [C] 检查。"""
    return "<html" in text or "innerHTML" in text


def scan_c(text: str) -> List[Tuple[int, str]]:
    """[C] 未加载安全渲染边界、且把 ${...} 裸拼进 innerHTML 的位置。"""
    if any(marker in text for marker in SAFE_RENDER_MARKERS):
        return []
    if not _is_page_like(text):
        return []

    found: Dict[int, List[str]] = {}
    lines = text.splitlines()
    for m in RE_INNER_HTML.finditer(text):
        head_line = _line_of(text, m.start())
        if head_line - 1 < len(lines) and _is_comment_line(lines[head_line - 1]):
            continue
        window = text[m.end(): m.end() + MAX_LOOKAHEAD]
        base_line = _line_of(text, m.end())
        for im in RE_INTERP.finditer(window):
            expr = im.group(1).strip()
            if not expr or ESCAPED_EXPR.search(expr):
                continue
            line_no = base_line + window.count("\n", 0, im.start())
            found.setdefault(line_no, [])
            label = "${" + expr.strip() + "}"
            if label not in found[line_no]:
                found[line_no].append(label)
    return [(ln, ", ".join(found[ln])) for ln in sorted(found)]


def collect() -> Dict[str, List[dict]]:
    findings: Dict[str, List[dict]] = {"A": [], "B": [], "C": []}
    for path in _iter_scan_files():
        text = _read(path)
        if not text:
            continue
        rel = _rel(path)
        for line_no, snippet in scan_a(text):
            findings["A"].append({"file": rel, "line": line_no, "text": snippet})
        for line_no, snippet in scan_b(text):
            findings["B"].append({"file": rel, "line": line_no, "text": snippet})
        for line_no, snippet in scan_c(text):
            findings["C"].append({"file": rel, "line": line_no, "text": snippet})
    return findings


TITLES = {
    "A": "[A] localStorage JWT 门禁（应只靠 cookie 会话；§3.1）",
    "B": "[B] 手拼 Bearer 认证头（应交给 Auth.fetch；§4.1）",
    "C": "[C] 未加载安全渲染边界的原始插值（§3.22）",
}


def _group_by_file(items: List[dict]) -> List[Tuple[str, List[dict]]]:
    grouped: Dict[str, List[dict]] = {}
    for it in items:
        grouped.setdefault(it["file"], []).append(it)
    return [(f, grouped[f]) for f in sorted(grouped)]


def report_text(findings: Dict[str, List[dict]]) -> str:
    lines: List[str] = []
    lines.append("FeClaw 前端契约静态检查（S0）")
    lines.append(f"仓库根目录: {ROOT}")
    lines.append("")
    for key in ("A", "B", "C"):
        items = findings[key]
        lines.append(f"{TITLES[key]}: {len(items)} 处")
        for rel, group in _group_by_file(items):
            for it in group:
                lines.append(f"  {rel}:{it['line']}  {it['text']}")
        if not items:
            lines.append("  (无)")
        lines.append("")
    lines.append(
        "合计: A={} B={} C={}".format(
            len(findings["A"]), len(findings["B"]), len(findings["C"])
        )
    )
    lines.append(
        "说明: 本脚本默认允许残留（S1 只清理登录门禁页）；S3/S6/S8 逐项清零后"
        "可用 --strict 把它当 CI 门禁。"
    )
    return "\n".join(lines)


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="FeClaw 前端数据契约静态检查（stdlib-only，不 import 应用）"
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="有任何发现时退出码 1（默认 0：只报告，允许残留）",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="输出格式（默认 text）",
    )
    args = parser.parse_args(argv)

    try:  # Windows 控制台默认编码可能不是 UTF-8
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover
        pass

    findings = collect()
    total = sum(len(v) for v in findings.values())

    if args.format == "json":
        print(json.dumps({"root": str(ROOT), "findings": findings, "total": total},
                         ensure_ascii=False, indent=2))
    else:
        print(report_text(findings))

    if args.strict and total:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
