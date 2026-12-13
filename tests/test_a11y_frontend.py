"""E2E-8 可访问性回归（静态契约 + ASGI 内容协商）。

覆盖 ``notes/refactor/verify/e2e/8/REPORT.md`` 的 P1/P2 项，每个问题一条用例
（先红后绿；断言写在「修好之后必须成立」的形态上）：

1. P1-1  404/403 不再是裸 JSON：根路径/未知 agent 页的 HTML 请求走品牌错误页，
         API 请求仍 JSON（G1）。
2. P1-2  文件页弹窗（新建/未保存/草稿/编辑器）Tab 圈定在当前弹窗内（H1/D10）。
3. P1-3  会话项可聚焦（role=button + tabindex=0 + Enter/Space）；删除按钮
         聚焦时可见（C3/C4/C5）。
4. P1-4  移动端 off-canvas 侧栏关闭时 ``inert`` + ``aria-hidden="true"``（D5）。
5. P2-1  Esc 关闭移动端侧栏（D3）。
6. P2-2  触控目标 ≥44×44（D6）。
7. P2-3  输入框字号 ≥16px（iOS 聚焦不放大，D7）。
8. P2-4  聊天页有应用内导航，返回指向 ``/agent/<hash>`` 而非营销页 ``/``（A5）。
9. P2-5  文件列表项可聚焦（H3）。
10. P2-6 标题层级 H1 在 H2 之前；补 main/nav landmark（C8）。
11. P2-7 会话标题兜底：topic_display 为空时用消息摘要，不再一律「对话」。
12. P0-1 390px 下 ``.mobile-menu-btn`` 可见（CSS 级联顺序，D1/D11）。

**未验证**：真实读屏器（NVDA/VoiceOver）与真实移动设备（iOS/Android 软键盘、
触摸滚动）——本文件只有静态契约与 ASGI 内容协商，不做浏览器实测。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CHAT_TPL = os.path.join(ROOT, "templates", "agent_chat.html")
FILES_TPL = os.path.join(ROOT, "templates", "agent_files.html")
DASHBOARD_TPL = os.path.join(ROOT, "templates", "dashboard.html")

_BASELINE = dict(expose_docs=False, desktop_enabled=False, start_background_tasks=False)
_PASSWORD = "pw123456"


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _css(text: str) -> str:
    """模板内联 CSS（去注释，便于按选择器取声明块）。"""
    blocks = re.findall(r"<style[^>]*>(.*?)</style>", text, re.S)
    css = "\n".join(blocks)
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _rule_body(css: str, selector: str) -> str:
    """取选择器声明块（匹配 ``selector { ... }``，允许行内空白）。"""
    pattern = re.escape(selector) + r"\s*\{([^}]*)\}"
    match = re.search(pattern, css)
    assert match, f"找不到 CSS 规则 {selector!r}"
    return match.group(1)


def _body_markup(text: str) -> str:
    """``<body>`` 之后、首个内联 <script> 之前的静态标记（不含 JS 字符串）。"""
    start = text.index("<body>")
    rest = text[start:]
    cut = rest.find("<script")
    return rest if cut < 0 else rest[:cut]


# ======================================================================
# P1-1：404 / 403 品牌错误页（内容协商）
# ======================================================================

@pytest.fixture(autouse=True)
def _reset_limiters():
    from services import rate_limiter as rl

    for limiter in (rl.login_limiter, rl.login_ip_limiter, rl.register_limiter):
        limiter.clear()
    yield


@pytest.fixture
def page_client(isolated_runtime, app_db):
    """登录用户 + normal 模式 app（空转 lifespan，不挂后台任务）。"""
    from main import create_app
    from models.database import User
    from utils.auth import hash_password

    db = app_db()
    try:
        user = User(
            username="a11y_user",
            password_hash=hash_password(_PASSWORD),
            salt=None,
        )
        db.add(user)
        db.commit()
    finally:
        db.close()

    app = create_app(mode="normal", runtime=isolated_runtime, **_BASELINE)
    client = TestClient(app)
    resp = client.post("/api/user/login", json={"username": "a11y_user", "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return client


class TestErrorPagesAreBrandHtml:
    """P1-1（G1）：页面导航 404/403 = 品牌 HTML；API 仍 JSON。"""

    def test_unknown_root_path_is_brand_html_404(self, page_client):
        resp = page_client.get(
            "/no-such-page-xyz",
            headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
        )
        assert resp.status_code == 404
        assert "text/html" in resp.headers["content-type"]
        assert "页面未找到" in resp.text
        # 不再把内部路由细节暴露给普通用户
        assert "Not a static site domain" not in resp.text

    def test_unknown_agent_subpage_is_brand_html_404(self, page_client):
        resp = page_client.get(
            "/agent/abcdef12/no-such-subpage",
            headers={"Accept": "text/html"},
        )
        assert resp.status_code == 404
        assert "text/html" in resp.headers["content-type"]

    def test_unknown_agent_page_is_brand_html_403(self, page_client):
        resp = page_client.get("/agent/deadbeef/chat", headers={"Accept": "text/html"})
        assert resp.status_code == 403
        assert "text/html" in resp.headers["content-type"]
        assert "403" in resp.text

    def test_api_requests_keep_json_404(self, page_client):
        resp = page_client.get("/no-such-page-xyz", headers={"Accept": "application/json"})
        assert resp.status_code == 404
        assert "application/json" in resp.headers["content-type"]
        assert resp.json()["detail"]


# ======================================================================
# P0-1 / P2-2 / P2-3：移动端菜单、触控尺寸、输入框字号
# ======================================================================

class TestChatMobileLayout:
    def test_mobile_menu_rule_wins_cascade_at_390px(self):
        """基础 ``display:none`` 必须在 @media 的 ``display:flex`` 之前 —— 否则
        同优先级下后者被覆盖，390px 下按钮永远不可见（E2E-8 D1/D11）。"""
        css = _css(_read(CHAT_TPL))
        rules = list(re.finditer(r"\.mobile-menu-btn\s*\{([^}]*)\}", css))
        assert len(rules) >= 2, "应有基础规则 + 媒体查询内规则"
        base, media = rules[0], rules[-1]
        assert "display: none" in base.group(1)
        assert "display: flex" in media.group(1)
        assert base.start() < media.start(), "基础规则必须写在媒体查询之前"

    def test_touch_targets_are_at_least_44px(self):
        css = _css(_read(CHAT_TPL))
        for selector in (".new-chat-btn", ".image-btn", ".mobile-menu-btn"):
            body = _rule_body(css, selector)
            width = int(re.search(r"width:\s*(\d+)px", body).group(1))
            height = int(re.search(r"height:\s*(\d+)px", body).group(1))
            assert width >= 44 and height >= 44, f"{selector} 触控目标 {width}x{height} < 44"

    def test_input_font_size_avoids_ios_zoom(self):
        css = _css(_read(CHAT_TPL))
        font = re.search(r"font-size:\s*([\d.]+)px", _rule_body(css, ".input-field")).group(1)
        assert float(font) >= 16, f"输入框字号 {font}px < 16px，iOS 聚焦会放大页面"

    def test_escape_closes_mobile_sidebar(self):
        text = _read(CHAT_TPL)
        assert re.search(r"e\.key !== 'Escape'[\s\S]{0,400}closeSidebar\(\)", text), \
            "缺少 Esc 关闭侧栏的键盘路径"


# ======================================================================
# P1-4：off-canvas 侧栏关闭态 inert + aria-hidden
# ======================================================================

class TestSidebarAccessibilityTree:
    def test_closed_sidebar_is_inert_and_aria_hidden(self):
        text = _read(CHAT_TPL)
        assert "_syncSidebarA11y" in text
        assert "setAttribute('inert'" in text
        assert "setAttribute('aria-hidden', 'true')" in text
        # 打开/桌面端要恢复可访问性
        assert "removeAttribute('inert')" in text
        assert "removeAttribute('aria-hidden')" in text
        # 首屏就要同步，否则加载瞬间仍可 Tab 进屏幕外按钮
        assert re.search(r"DOMContentLoaded[\s\S]{0,300}_syncSidebarA11y\(\)", text)


# ======================================================================
# P1-3 / P2-7：会话项可聚焦 + 删除按钮可见 + 标题兜底
# ======================================================================

class TestSessionListA11y:
    def test_session_item_is_focusable_and_keyboard_activatable(self):
        text = _read(CHAT_TPL)
        assert 'role="button" tabindex="0"' in text
        assert "handleSessionItemKeydown" in text
        assert "event.key === 'Enter'" in text
        # Space 激活（含旧浏览器别名）
        assert "event.key === ' '" in text

    def test_delete_button_focus_makes_it_visible(self):
        css = _css(_read(CHAT_TPL))
        block = _rule_body(css, ".session-item .delete-btn")
        assert "opacity: 0" in block
        assert re.search(
            r"\.session-item \.delete-btn:focus(-visible)?[\s\S]{0,120}opacity:\s*1", css
        ), "删除按钮聚焦时仍透明（焦点不可见）"

    def test_session_title_falls_back_to_message_summary(self):
        text = _read(CHAT_TPL)
        assert "function sessionDisplayTitle(" in text
        assert "session.last_message" in text
        assert "sessionDisplayTitle(session, messages)" in text
        # 不再出现「topic_display 为空 → 一律显示对话」的旧写法
        assert "session.topic_display || '对话'" not in text


# ======================================================================
# P2-4 / P2-6：应用内导航 + 标题层级 + landmark
# ======================================================================

class TestChatPageStructure:
    def test_single_link_no_longer_points_to_marketing_home(self):
        markup = _body_markup(_read(CHAT_TPL))
        assert 'href="/agent/{{ agent_hash }}"' in markup
        assert 'href="/agent/{{ agent_hash }}/files"' in markup
        assert "返回主页" not in markup

    def test_h1_precedes_h2_and_landmarks_exist(self):
        markup = _body_markup(_read(CHAT_TPL))
        assert "<main" in markup, "缺少 main landmark"
        assert "<nav" in markup, "缺少 nav landmark"
        h1 = markup.find("<h1")
        h2 = markup.find("<h2")
        assert h1 >= 0 and h2 >= 0
        assert h1 < h2, "H2 出现在页面唯一 H1 之前（标题层级倒置）"


# ======================================================================
# P1-2：文件页弹窗焦点圈定
# ======================================================================

_TRAP_RE = re.compile(r"// A11Y-DIALOG-TRAP-BEGIN\n(.*?)// A11Y-DIALOG-TRAP-END", re.S)


def _dialog_trap_js() -> str:
    match = _TRAP_RE.search(_read(FILES_TPL))
    assert match, "缺少 A11Y-DIALOG-TRAP 区块（弹窗焦点圈定实现）"
    return match.group(1)


class TestFilesDialogFocusTrap:
    def test_tab_trap_wraps_inside_dialog(self, tmp_path):
        """Tab 到底部回到第一个、Shift+Tab 到顶部回到最后一个；焦点在弹窗
        之外时拉回第一个（H1：此前 Tab 2 次即逃到 BODY）。"""
        if not shutil.which("node"):
            pytest.skip("需要 node 才能执行弹窗焦点圈定逻辑")

        harness = _dialog_trap_js() + r"""
function mk(i) {
    var o = {
        i: i, focused: false,
        getClientRects: function () { return [1]; },
        offsetParent: {},
        focus: function () { o.focused = true; active = o; }
    };
    return o;
}
var list = [mk(0), mk(1), mk(2)];
var active = list[1];
var dialog = {
    querySelectorAll: function () { return list; },
    contains: function (el) { return list.indexOf(el) >= 0; }
};
function keyEvent(shift) {
    return { shiftKey: shift, prevented: false, preventDefault: function () { this.prevented = true; } };
}
/* Tab 在最后一个 → 第一个 */
active = list[2];
var e1 = keyEvent(false);
_a11yTrapTab(e1, dialog, active);
if (!(list[0].focused && e1.prevented)) { console.error('wrap-forward failed'); process.exit(1); }
/* Shift+Tab 在第一个 → 最后一个 */
list.forEach(function (x) { x.focused = false; });
active = list[0];
var e2 = keyEvent(true);
_a11yTrapTab(e2, dialog, active);
if (!(list[2].focused && e2.prevented)) { console.error('wrap-backward failed'); process.exit(1); }
/* 焦点不在弹窗内 → 拉回第一个 */
list.forEach(function (x) { x.focused = false; });
var e3 = keyEvent(false);
_a11yTrapTab(e3, dialog, null);
if (!(list[0].focused && e3.prevented)) { console.error('outside-recall failed'); process.exit(1); }
console.log('TRAP_OK');
"""
        tmp = tmp_path / "dialog_trap.js"
        tmp.write_text(harness, encoding="utf-8")
        proc = subprocess.run(
            ["node", str(tmp)], capture_output=True, text=True, encoding="utf-8"
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert "TRAP_OK" in proc.stdout

    def test_tab_handler_targets_active_dialog(self):
        text = _read(FILES_TPL)
        assert "_a11yTopActiveDialog" in text
        assert "if (e.key !== 'Tab') return;" in text
        # 覆盖全部四类弹窗（编辑器 / 新建 / 草稿恢复 / 未保存确认）
        for dialog_id in ("editModal", "newFileOverlay", "draftOverlay", "unsavedOverlay"):
            assert f"'{dialog_id}'" in text, dialog_id


# ======================================================================
# P2-5：文件列表项可聚焦
# ======================================================================

class TestFileListAccessibility:
    def test_file_rows_are_focusable(self):
        text = _read(FILES_TPL)
        assert text.count('role="button" tabindex="0"') >= 2, \
            "目录项与文件项都应 role=button + tabindex=0"
        assert "handleFileItemKeydown" in text
        assert re.search(r"event\.key === 'Enter'[\s\S]{0,300}navigate\(", text)

    def test_files_page_has_main_landmark(self):
        text = _read(FILES_TPL)
        assert "<main" in text
        assert "<header" in text
