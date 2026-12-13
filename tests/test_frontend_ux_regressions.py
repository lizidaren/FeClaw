"""前端体验回归（U-2 / U-13 / U-14 / N-1）。

四个真实浏览器（E2E-1/3/4/8）实测出来的体验问题，每个都先红后绿：

1. **U-2 时区差 8 小时**：API 返回的是**无时区的 UTC** 串
   （``"2026-12-06T04:32:25"``，``datetime.utcnow().isoformat()``），
   前端 ``new Date(str)`` 按本地时区解析 ⇒ 东八区新建会话立刻显示「8 小时前」。
   修复只在**显示层**：无时区串补 ``Z`` 再解析，并加测试固定串 → 预期本地时间。
2. **U-13 `?session=` 深链接被忽略**：旧 ``loadSessions`` 只认 ``sessions[0]``，
   ``loadSession`` 不写 history，全文件不读 ``location.search``。
3. **U-14 移动端历史入口消失**：媒体查询里的 ``display:flex`` 写在基础规则
   ``display:none`` **之前**，同特异性被后者覆盖。
4. **N-1 断网静默排队**：发送时断网没有任何文字提示，待发消息只在内存单槽
   ``_pendingSend``（后者覆盖前者，刷新即丢）。改为持久化多槽队列 + 30s 超时。

测试分两层（都不起服务、不连库、不发真实网络）：

- **node 假 DOM harness**（``tests/fixtures/chat_ux_fake_dom.js``）：真实执行
  ``templates/agent_chat.html`` 的内联脚本，用桩替代 DOM/fetch/history/
  sessionStorage/navigator.onLine；
- **真实浏览器**（Playwright + 本机 Edge/Chromium，缺失则 skip）：390 宽度下
  取 ``getComputedStyle`` 验证移动端按钮可见；
- 另有一条纯静态 CSS 级联求值作为不依赖浏览器的兜底（同样的先红后绿）。

更真实的验证边界：**真实手机设备**与**真实断网**未验证，本轮用假 DOM/桩断网。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = "templates/agent_chat.html"
SETTINGS_TEMPLATE = "templates/agent_settings_main.html"
DURABLE_JS = "static/js/chat-durable-run.js"
FAKE_DOM = os.path.join(ROOT, "tests", "fixtures", "chat_ux_fake_dom.js")
OUTBOX_KEY = "feclaw_offline_outbox_v1:testagent"

needs_node = pytest.mark.skipif(not shutil.which("node"), reason="需要 node")


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


# ======================================================================
# 0. harness 驱动
# ======================================================================

def _run_harness(scenario: str, **env) -> dict:
    full_env = dict(os.environ)
    # 清掉可能从外部继承的场景变量，避免串场
    for key in ("LOCATION_SEARCH", "PRELOAD_OUTBOX", "OFFLINE", "STREAM_FAIL", "SCENARIO"):
        full_env.pop(key, None)
    full_env.update({
        "TEMPLATE": os.path.join(ROOT, TEMPLATE),
        "DURABLE_JS": os.path.join(ROOT, DURABLE_JS),
        "SCENARIO": scenario,
        # 固定东八区：无时区串若按本地解析，正好差 8 小时（U-2 的现场条件）
        "TZ": "Asia/Shanghai",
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


# ======================================================================
# U-2 —— 无时区 UTC 串必须按 UTC 解析（只在显示层修）
# ======================================================================

@needs_node
class TestU2ServerTimeZone:
    def test_naive_utc_timestamp_is_parsed_as_utc(self):
        out = _run_harness("format-date")
        # 「无时区 = UTC」：补 Z 后必须与原串时钟读数一致
        assert out["parseIso"] == "2026-01-01T16:30:00.000Z"
        assert out["parseSpace"] == "2026-01-01T16:30:00.000Z"
        assert out["parseDateOnly"] == "2026-12-05T16:00:00.000Z"  # 纯日期按本地日历日
        # 已带时区的串不能被动过（不能把 +08:00 再当 UTC 偏移一次）
        assert out["parseZ"] == "2026-01-01T16:30:00.000Z"
        assert out["parseOffset"] == "2026-01-01T16:30:00.000Z"
        # 非法输入返回 null，不当成 1970 或 NaN 渲染
        assert out["badInput"] == "null"

    def test_just_created_session_shows_just_now_not_8_hours_ago(self):
        out = _run_harness("format-date")
        # 服务端「现在」的 UTC 无时区串：正确解析 ⇒ 刚刚；按本地解析 ⇒ 8 小时前
        assert out["justNow"] == "刚刚", out
        # 固定串 → 预期本地日期（UTC 16:30 在东八区是次日 00:30）
        assert out["localDay"] == "2026/1/2", out

    def test_settings_page_session_list_uses_utc_parser(self):
        text = _read(SETTINGS_TEMPLATE)
        assert "function parseServerTime(" in text
        # 旧实现：new Date(s.created_at) 把无时区 UTC 当本地时间
        assert "new Date(s.created_at)" not in text
        assert "parseServerTime(s.created_at)" in text


# ======================================================================
# U-13 —— ?session= 深链接：初始化选中 / 切换写 URL / 后退恢复
# ======================================================================

@needs_node
class TestU13SessionDeepLink:
    def test_deep_link_session_is_opened_on_init(self):
        out = _run_harness("deeplink", LOCATION_SEARCH="?session=sess-2")
        # 不能只认 sessions[0]（sess-1），必须打开 URL 指定的 sess-2
        assert out["initFetched"] == ["sess-2"], out
        assert out["initTitle"] == "会话二", out
        assert out["initErrors"] == []

    def test_switching_session_writes_url_and_popstate_restores(self):
        out = _run_harness("deeplink", LOCATION_SEARCH="?session=sess-2")
        assert "session=sess-1" in out["afterSwitchSearch"], out
        assert out["afterSwitchTitle"] == "会话一"
        # 后退/前进：popstate 按地址栏恢复（sess-2）
        assert out["afterPopStateFetched"][-1] == "sess-2", out
        assert out["afterPopStateTitle"] == "会话二"
        # 切换只用 replaceState（不把每次点击都塞进历史栈）
        assert any("session=sess-1" in url for url in out["historyCalls"]), out

    def test_unknown_session_falls_back_to_latest_with_notice(self):
        out = _run_harness("deeplink-missing", LOCATION_SEARCH="?session=ghost")
        assert out["initFetched"] == ["sess-1"], out
        assert any("未找到会话" in msg for msg in out["initErrors"]), out

    def test_template_reads_location_search_and_handles_popstate(self):
        text = _read(TEMPLATE)
        assert "function sessionIdFromUrl(" in text
        assert "location.search" in text
        assert "history.replaceState" in text
        assert "onWindowEvent('popstate'" in text
        # 首屏 loadSessions 会读 ?session=（而不是无条件 sessions[0]）
        assert "deepLinkPending" in text
        assert "wanted = sessionIdFromUrl()" in text


# ======================================================================
# U-14 —— 移动端「历史会话」入口可见（沿用既有视觉，只修可见性）
# ======================================================================

_STYLE_RE = re.compile(r"<style[^>]*>([\s\S]*?)</style>")
_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_MEDIA_MAX_RE = re.compile(r"max-width\s*:\s*(\d+)px")


def _styles(rel_path: str) -> str:
    return "\n".join(_STYLE_RE.findall(_read(rel_path)))


def _parse_css_rules(text: str, media=None):
    """把 CSS 拆成 (media_max_width, selector, declarations)，保持源码顺序。"""
    rules = []
    i = 0
    while i < len(text):
        brace = text.find("{", i)
        if brace < 0:
            break
        header = text[i:brace].strip()
        depth = 1
        j = brace + 1
        while j < len(text) and depth:
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
            j += 1
        body = text[brace + 1:j - 1]
        if header.startswith("@media"):
            m = _MEDIA_MAX_RE.search(header)
            rules.extend(_parse_css_rules(body, int(m.group(1)) if m else media))
        elif header.startswith("@"):
            pass  # @keyframes 等与选择器无关
        else:
            rules.append((media, header, body))
        i = j
    return rules


def _effective_display(css: str, selector: str, width: int):
    """按级联（源码顺序 + 同特异性后者胜出 + 媒体条件）求 display。"""
    display = None
    for media, sel, body in _parse_css_rules(_COMMENT_RE.sub("", css)):
        if media is not None and width > media:
            continue
        if sel != selector:
            continue
        m = re.search(r"(?:^|;)\s*display\s*:\s*([^;]+)", body)
        if m:
            display = m.group(1).strip()
    return display


class TestU14MobileMenuButton:
    def test_mobile_menu_button_is_visible_at_390px_by_cascade(self):
        """纯静态兜底：390 宽度下的有效 display 必须是 flex（基线是 none）。"""
        css = _styles(TEMPLATE)
        assert _effective_display(css, ".mobile-menu-btn", 390) == "flex"
        # 桌面端仍隐藏（不能为了修移动端把按钮挂到桌面上）
        assert _effective_display(css, ".mobile-menu-btn", 1024) == "none"

    def test_mobile_menu_button_computed_display_at_390px_in_browser(self):
        """真实浏览器：390 宽度下 getComputedStyle 必须是 flex。"""
        playwright = pytest.importorskip("playwright.sync_api")
        html = (
            "<!doctype html><html><head><meta charset='utf-8'><style>"
            + _styles(TEMPLATE)
            + "</style></head><body>"
            + "<button class='mobile-menu-btn' aria-label='打开历史会话'>☰</button>"
            + "</body></html>"
        )
        with playwright.sync_playwright() as p:
            browser = None
            for kwargs in ({"channel": "msedge"}, {"channel": "chrome"}, {}):
                try:
                    browser = p.chromium.launch(headless=True, **kwargs)
                    break
                except Exception:  # noqa: BLE001 - 没有可用浏览器就跳过
                    browser = None
            if browser is None:
                pytest.skip("本机没有可用的 Chromium/Edge，跳过真实浏览器断言")
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.set_content(html)
                display = page.evaluate(
                    "getComputedStyle(document.querySelector('.mobile-menu-btn')).display"
                )
                assert display == "flex", "390 宽度下历史入口必须可见，实际: %r" % display
                page.set_viewport_size({"width": 1024, "height": 800})
                desktop = page.evaluate(
                    "getComputedStyle(document.querySelector('.mobile-menu-btn')).display"
                )
                assert desktop == "none", "桌面端仍应隐藏，实际: %r" % desktop
            finally:
                browser.close()


# ======================================================================
# N-1 —— 断网：明确提示 + 持久化多槽队列 + 恢复后按序补发 + 超时
# ======================================================================

def _queued_turn(content: str, *, client_request_id: str, **extra) -> dict:
    turn = {
        "v": 1,
        "client_request_id": client_request_id,
        "agent_hash": "testagent",
        "session_id": None,
        "content": content,
        "image_url": None,
        "file_path": None,
        "file_name": None,
        "transport": "sse",
        "run_id": None,
        "partial": "",
        "attempts": 0,
        "created_at": 1700000000000,
    }
    turn.update(extra)
    return turn


@needs_node
class TestN1OfflineQueue:
    def test_offline_send_warns_user_and_keeps_input(self):
        out = _run_harness("offline", OFFLINE="1")
        # 断网时不能发请求，也不能静默吞掉这条消息
        assert out["requestsAfterFirst"] == 0
        assert "网络已断开，消息待发送" in out["noticeAfterFirst"], out
        assert out["inputAfterFirst"] == "离线一", "断网必须保留输入内容"
        assert out["outboxAfterFirst"] == ["离线一"], "消息必须进入持久化队列"

    def test_two_offline_messages_queue_then_send_once_in_order(self):
        out = _run_harness("offline", OFFLINE="1")
        # 发 A → 断网 → 发 B：两条都在队列里（单槽会被覆盖成永久幽灵）
        assert out["outboxAfterSecond"] == ["离线一", "离线二"], out
        # 同内容重复点发送不重复入队（输入框被保留，连点不该变两条）
        assert out["outboxAfterRepeat"] == 2
        # 恢复后按序各发一次，不丢不重
        assert out["flushedBodies"] == ["离线一", "离线二"], out
        assert len(set(out["flushedIds"])) == 2, out
        assert out["outboxAfterFlush"] == []
        assert out["noticeAfterFlush"] == ""
        # 再次触发 online 不重复补发
        assert out["requestsAfterSecondOnline"] == 2

    def test_queued_message_survives_reload_and_is_resent(self):
        seeded = [
            _queued_turn("刷新前一", client_request_id="web-testagen-reload-0001",
                         queued_at=1700000000000),
            _queued_turn("刷新前二", client_request_id="web-testagen-reload-0002",
                         queued_at=1700000000001),
        ]
        out = _run_harness("reload", PRELOAD_OUTBOX=json.dumps(seeded, ensure_ascii=False))
        assert out["seeded"] == ["刷新前一", "刷新前二"]
        # 刷新后队列从 sessionStorage 恢复 ⇒ 补发各一次，顺序不变
        assert out["sent"] == ["刷新前一", "刷新前二"], out
        assert len(set(out["ids"])) == 2, out
        assert out["outboxLeft"] == []

    def test_unsent_message_times_out_but_content_is_kept(self):
        # 已经「首次尝试」31s 仍发不出去 ⇒ 标记失败，但内容保留、可重试
        seeded = [
            _queued_turn(
                "超时消息",
                client_request_id="web-testagen-timeout-0001",
                queued_at=1700000000000,
                first_attempt_at=1700000031000,
                failed=False,
            )
        ]
        out = _run_harness(
            "offline-timeout",
            PRELOAD_OUTBOX=json.dumps(seeded, ensure_ascii=False),
        )
        assert out["streamRequests"] == 0, "超时项不应再发请求"
        assert len(out["outbox"]) == 1 and out["outbox"][0]["failed"] is True, out
        assert out["outbox"][0]["content"] == "超时消息"
        assert "超时" in out["notice"], out
        assert out["input"] == "超时消息", "超时后内容必须保留（回填输入框可重试）"

    def test_websocket_pending_send_is_a_multi_slot_queue(self):
        text = _read(TEMPLATE)
        # 单槽赋值（后者覆盖前者）必须彻底删除
        assert "_pendingSend = data" not in text
        assert "_pendingSend = null" not in text
        # 多槽队列 + 按序补发 + 超时兜底
        assert "_pendingQueue" in text
        assert "_flushPending()" in text
        assert "_enqueuePending(" in text
        assert "PENDING_TIMEOUT_MS: 30000" in text
        # SSE 断网路径：显式提示 + 持久化队列
        assert "function isOnline()" in text
        assert "function queueOfflineTurn(" in text
        assert "function flushOfflineOutbox(" in text
        assert "网络已断开，消息待发送" in text
        assert "feclaw_offline_outbox_v1:" in text
