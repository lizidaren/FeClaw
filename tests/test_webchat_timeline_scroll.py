"""WebChat 流式重绘保留时间线内部滚动位置（thinking / tool 详情）。

修复前：``_renderTimeline`` 每次都 ``bubble.innerHTML = html`` 整体重绘，
用户展开「深度思考」后向下滚动，每来一个新进度就会被重绘并滚回顶部。

测试全部是 node 假 DOM（无 jsdom / 无网络 / 不连库）：
真实执行 templates/agent_chat.html 的内联脚本，用最小 DOM 树 + 合成 geometry
验证重绘前后 ``.tl-thinking-detail`` 的 scrollTop 被保留 / 贴底跟随。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = "templates/agent_chat.html"
FAKE_DOM = os.path.join(ROOT, "tests", "fixtures", "chat_timeline_scroll_fake_dom.js")

needs_node = pytest.mark.skipif(not shutil.which("node"), reason="需要 node")


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _run_harness(scenario: str) -> dict:
    full_env = dict(os.environ)
    for key in ("SCENARIO", "TEMPLATE"):
        full_env.pop(key, None)
    full_env.update({
        "TEMPLATE": os.path.join(ROOT, TEMPLATE),
        "SCENARIO": scenario,
    })
    proc = subprocess.run(
        ["node", FAKE_DOM], cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", env=full_env,
    )
    assert proc.returncode == 0, "harness 失败：\n" + (proc.stderr or proc.stdout)
    lines = [line for line in proc.stdout.splitlines() if line.startswith("{")]
    assert lines, "harness 没有输出 JSON：\n" + proc.stdout
    return json.loads(lines[-1])


class TestTimelineScrollPreservation:
    def test_template_restores_scroll_after_open_state(self):
        text = _read(TEMPLATE)
        start = text.index("function _renderTimeline(el)")
        block = text[start:text.index("\n        }\n", start) + len("\n        }\n")]
        assert ".tl-detail, .tl-arg-pre, .tl-result-pre" in block
        # 恢复滚动位置必须在恢复 open 之后
        assert block.index(".open = true") < block.index("_ne.scrollTop")
        assert "atBottom" in block

    @needs_node
    def test_thinking_detail_scroll_preserved_and_bottom_followed(self):
        out = _run_harness("thinking")
        assert out["ok"] is True, out
        # 不在底部：scrollTop 原样保留（多次重绘仍是 120）
        assert out["detachedScrollTopAfter"] == 120, out
        assert out["detachedScrollTopAfter2"] == 120, out
        # 原本在底部：重绘后继续贴底（跟随新内容增长）
        assert out["atBottomScrollTopAfter"] >= out["atBottomMax"] - 8, out
        assert out["atBottomScrollTopAfter"] > 395, out
        # tool_call 展开的 .tl-arg-pre 也保留位置
        assert out["toolArgScrollTopAfter"] == 60, out
