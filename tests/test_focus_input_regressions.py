"""焦点 / 空输入 / 历史后退 / 补发清理的边界回归（U-16 / U-7 / U-13 / N-1）。

四个问题来自 E2E 复跑实测，每个一条独立断言（先红后绿）：

1. **U-16 聊天搜索弹窗焦点逃逸**：Tab 陷阱只写在 ``USE_WEBSOCKET`` 的死分支；
   当前 ``USE_WEBSOCKET=false``，SSE 版搜索弹窗只处理 Escape。打开后 Tab 会
   从关闭按钮跑到 BODY → 菜单 → 文件 → 控制台链接。
2. **U-7 空输入无反应**：空消息时发送按钮 ``disabled=false``，点击后 DOM 完全
   不变（0 消息 / 0 toast / 0 dialog）。空输入必须置灰或给明确提示。
3. **U-13 后退落 /dashboard**：切换会话用 ``replaceState`` 不产生历史项，浏览器
   后退直接离开聊天页。用户主动切换必须 ``pushState``，popstate 恢复会话。
4. **N-1 补发后输入框未清空**：离线排队消息补发成功后输入框仍保留原文，再点
   发送会把同一句重复入库（user 行 1→2）。

测试方式与既有前端回归一致：**node 假 DOM harness**（
``tests/fixtures/chat_fix_input_fake_dom.js``）真实执行
``templates/agent_chat.html`` 的内联脚本，用桩替代 DOM/fetch/history/
sessionStorage/navigator.onLine。不启动服务、不连库、不发真实网络。

**未验证**：真实浏览器（本文件只有假 DOM；Tab 的默认推进由 harness 模拟）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = "templates/agent_chat.html"
DURABLE_JS = "static/js/chat-durable-run.js"
FAKE_DOM = os.path.join(ROOT, "tests", "fixtures", "chat_fix_input_fake_dom.js")

needs_node = pytest.mark.skipif(not shutil.which("node"), reason="需要 node")


def _run_harness(scenario: str, **env) -> dict:
    full_env = dict(os.environ)
    for key in ("LOCATION_SEARCH", "PRELOAD_OUTBOX", "OFFLINE", "SCENARIO"):
        full_env.pop(key, None)
    full_env.update({
        "TEMPLATE": os.path.join(ROOT, TEMPLATE),
        "DURABLE_JS": os.path.join(ROOT, DURABLE_JS),
        "SCENARIO": scenario,
    })
    full_env.update({k: str(v) for k, v in env.items() if v is not None})
    proc = subprocess.run(
        ["node", FAKE_DOM],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=full_env,
    )
    assert proc.returncode == 0, "harness 失败：\n" + (proc.stderr or proc.stdout)
    lines = [line for line in proc.stdout.splitlines() if line.startswith("{")]
    assert lines, "harness 没有输出 JSON：\n" + proc.stdout
    return json.loads(lines[-1])


@needs_node
class TestU16SearchModalFocusTrap:
    def test_tab_stays_inside_search_modal_and_focus_is_restored(self):
        """U-16：SSE 搜索弹窗打开后 Tab/Shift+Tab 不逃逸，关闭恢复来源焦点。"""
        out = _run_harness("search-tab")
        assert out["stayInside"] is True, out
        assert out["tabPrevented"] is True, out
        assert out["stayInsideShift"] is True, out
        assert out["focusRestored"] is True, out


@needs_node
class TestU7EmptyInputFeedback:
    def test_empty_input_disables_button_or_shows_hint(self):
        """U-7：空输入不能静默——按钮置灰或明确提示；输入后恢复可发送。"""
        out = _run_harness("empty-input")
        assert out["initialDisabled"] or out["hint"].find("请输入内容") >= 0, out
        assert out["enabledAfterTyping"] is True, out
        assert out["sentContent"] == "你好", out
        assert out["disabledAfterSend"] is True, out


@needs_node
class TestU13BackRestoresSession:
    def test_user_switch_pushes_history_and_back_restores_previous_session(self):
        """U-13：主动切换会话要产生历史项；后退回到上一个会话而不是 /dashboard。"""
        out = _run_harness("deeplink-push", LOCATION_SEARCH="?session=sess-1")
        assert out["lengthAfterSameSession"] == out["lengthBefore"], out
        assert out["lengthAfter"] == out["lengthBefore"] + 2, out
        assert any("session=sess-2" in u for u in out["pushUrls"]), out
        assert out["backTitle"] == "会话二", out
        assert out["backTitle2"] == "会话一", out


@needs_node
class TestN1ResendClearsInput:
    def test_successful_resend_clears_input_and_does_not_duplicate(self):
        """N-1：补发成功后输入框清空；再点发送不产生重复请求 / 重复 user 行。"""
        out = _run_harness("resend-flush")
        assert out["inputAfterFlush"] == "", out
        assert out["outboxAfterFlush"] == 0, out
        assert out["requestsAfterSecondClick"] == 1, out
        assert out["userRows"] == 1, out
