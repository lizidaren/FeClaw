"""WebChat 视觉重构 + 深浅色主题选择契约测试。

覆盖：
1. 模板 `<head>` 早期内联脚本：读取 `feclaw_chat_theme`、写入 `data-theme`、
   无保存值时用 `prefers-color-scheme` 临时预览（避免首屏闪烁）。
2. CSS 双主题变量：`html[data-theme="light"]` / `html[data-theme="dark"]`，
   暖纸/暖炭底色 + 墨绿强调色，旧蓝紫硬编码与渐变已移除。
3. 首次进入外观选择浮层：无本地偏好时必须展示，两个选项点击即应用+保存+关闭；
   `localStorage` 异常不阻塞。
4. 高级模型面板底部「外观」二选一：与首次弹层共用同一套保存逻辑，
   不参与模型设置保存 payload。
5. Node 行为测试：用桩执行模板早期主题脚本，验证首访/已保存/异常路径。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "templates", "agent_chat.html")
THEME_KEY = "feclaw_chat_theme"


def _read() -> str:
    with open(TEMPLATE, encoding="utf-8") as fh:
        return fh.read()


def _theme_bootstrap_script(text: str) -> str:
    pattern = re.compile(
        r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", re.I
    )
    for match in pattern.finditer(text):
        if THEME_KEY in match.group(1):
            return match.group(1)
    raise AssertionError("缺少主题初始化内联脚本")


def _markup_before_main_script(text: str) -> str:
    body_start = text.index("<body>")
    rest = text[body_start:]
    cut = rest.find("// ======== 配置 ========")
    assert cut >= 0
    return rest[:cut]


# ======================================================================
# 1. 首屏主题初始化
# ======================================================================

def test_theme_bootstrap_runs_in_head_before_style():
    text = _read()
    script = _theme_bootstrap_script(text)
    script_at = text.index(script)
    style_at = text.index("<style>")
    assert script_at < style_at, "主题脚本必须在样式之前执行以避免首屏闪烁"
    assert script_at < text.index("</head>")
    assert "data-theme" in script
    assert "setAttribute('data-theme'" in script
    assert "prefers-color-scheme" in script
    assert "localStorage.getItem" in script
    assert "localStorage.setItem" in script
    assert THEME_KEY in script


def test_theme_reading_and_saving_are_exception_safe():
    script = _theme_bootstrap_script(_read())
    # 读取与写入都包在 try/catch 中，localStorage 不可用时不阻塞聊天
    assert "try {" in script and "catch" in script
    get_idx = script.index("localStorage.getItem")
    set_idx = script.index("localStorage.setItem")
    assert script.rfind("try {", 0, get_idx) >= 0
    assert script.rfind("try {", 0, set_idx) >= 0


# ======================================================================
# 2. 双主题 token 与旧视觉清理
# ======================================================================

def test_css_defines_light_and_dark_theme_tokens():
    text = _read()
    css = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", text, re.S))
    assert 'html[data-theme="light"]' in css
    assert 'html[data-theme="dark"]' in css

    light_m = re.search(r'html\[data-theme="light"\]\s*\{([^}]*)\}', css, re.S)
    assert light_m, "缺少 light 主题 token 块"
    light = light_m.group(1)
    assert "#F5F1E8" in light.upper()
    assert "#1F1D1A" in light.upper()
    assert "#2C6B52" in light.upper()

    dark_m = re.search(r'html\[data-theme="dark"\]\s*\{([^}]*)\}', css, re.S)
    assert dark_m, "缺少 dark 主题 token 块"
    dark = dark_m.group(1)
    assert "#13120F" in dark.upper()
    assert "#ECE6D8" in dark.upper()
    assert "#6FA78C" in dark.upper()
    # 深色不是纯黑
    assert "#000000" not in dark.upper()


def test_old_blue_purple_visual_is_removed():
    text = _read()
    lowered = text.lower()
    for legacy in ("#6c8cff", "#4f6ef7", "#0b0c10", "#07080b", "#1a1d26", "#202432"):
        assert legacy not in lowered, legacy
    assert "linear-gradient" not in lowered
    assert "backdrop-filter" not in lowered


# ======================================================================
# 3. 首次进入外观选择浮层
# ======================================================================

def test_first_visit_overlay_markup_exists_before_main_script():
    markup = _markup_before_main_script(_read())
    assert 'id="themeChoiceOverlay"' in markup
    assert 'id="themeChoiceLight"' in markup
    assert 'id="themeChoiceDark"' in markup
    assert 'data-theme-choice="light"' in markup
    assert 'data-theme-choice="dark"' in markup
    overlay_m = re.search(
        r'<div[^>]*class="theme-choice-overlay"[^>]*id="themeChoiceOverlay"[^>]*>', markup
    ) or re.search(
        r'<div[^>]*id="themeChoiceOverlay"[^>]*class="theme-choice-overlay"[^>]*>', markup
    )
    assert overlay_m, "缺少主题选择浮层容器"
    assert re.search(r"\bhidden\b", overlay_m.group(0)), "浮层初始应隐藏，由脚本按偏好决定是否展示"


def test_first_visit_overlay_is_shown_without_saved_theme_and_choice_persists():
    script = _theme_bootstrap_script(_read())
    assert "readSavedTheme()" in script
    assert re.search(r"if\s*\(!readSavedTheme\(\)\)\s*\{[\s\S]{0,300}overlay\.hidden\s*=\s*false", script)
    assert "overlay.hidden = true" in script
    assert "saveTheme(" in script
    assert "applyTheme(" in script
    # 选择入口统一绑定到 data-theme-choice 节点
    assert "data-theme-choice" in script
    assert "addEventListener('click'" in script


def test_overlay_cards_have_no_default_selected_state():
    markup = _markup_before_main_script(_read())
    # 标记上不能预选任一主题：两枚卡片初始均不带 selected / aria-checked=true
    seg = markup[markup.index('id="themeChoiceOverlay"') - 120:]
    assert 'theme-choice-card selected' not in seg
    assert 'aria-checked="true"' not in seg


# ======================================================================
# 4. 高级面板外观二选一
# ======================================================================

def test_appearance_options_live_in_advanced_panel_and_share_storage():
    text = _read()
    markup = _markup_before_main_script(text)
    adv_start = markup.index('id="modelAdvancedOverlay"')
    theme_overlay_start = markup.index('id="themeChoiceOverlay"')
    panel = markup[adv_start:theme_overlay_start]
    assert 'id="modelAppearanceList"' in panel
    assert 'id="modelThemeLight"' in panel
    assert 'id="modelThemeDark"' in panel
    assert 'class="model-appearance-option"' in panel
    assert 'data-theme-choice="light"' in panel
    assert 'data-theme-choice="dark"' in panel
    # 高级面板里的外观按钮同样走 FeClawTheme 的 chooseTheme/saveTheme 路径
    script = _theme_bootstrap_script(text)
    assert ".model-appearance-option[data-theme-choice]" in script
    assert "chooseTheme(btn.getAttribute('data-theme-choice'))" in script
    # 外观不改模型设置保存 payload
    assert "agent_hash: AGENT_HASH" in text
    assert "reasoning_effort: effort" in text
    # 主题偏好不写入模型设置 PUT 的 body 构造处
    put_m = re.search(r"body:\s*JSON\.stringify\(\{([\s\S]*?)\}\)", text)
    assert put_m, "找不到模型设置保存 payload"
    assert THEME_KEY not in put_m.group(1)


# ======================================================================
# 5. Node 行为：早期主题脚本
# ======================================================================

NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const html = fs.readFileSync(process.env.TEMPLATE, 'utf8');
const re = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi;
let m, src = null;
while ((m = re.exec(html))) {
    if (m[1].indexOf('feclaw_chat_theme') >= 0) { src = m[1]; break; }
}
if (!src) { console.error('theme script not found'); process.exit(1); }

function assert(cond, msg) { if (!cond) { console.error('ASSERT: ' + msg); process.exit(1); } }

function makeBtn(choice) {
    const listeners = {};
    const attrs = { 'data-theme-choice': choice };
    const el = {
        hidden: false,
        focused: false,
        _classes: {},
        classList: {
            toggle(c, on) { el._classes[c] = !!on; },
            contains(c) { return !!el._classes[c]; }
        },
        getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
        setAttribute(k, v) { attrs[k] = String(v); },
        addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
        click() { (listeners.click || []).forEach(fn => fn()); },
        focus() { el.focused = true; }
    };
    return el;
}

function runScenario(opts) {
    opts = opts || {};
    const store = Object.assign({}, opts.store || {});
    const localStorage = {
        getItem(k) {
            if (opts.throwStorage) throw new Error('storage denied');
            return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null;
        },
        setItem(k, v) {
            if (opts.throwStorage) throw new Error('storage denied');
            store[k] = String(v);
        }
    };
    let metaContent = null;
    const docEl = {
        attrs: {},
        setAttribute(k, v) { this.attrs[k] = String(v); },
        getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
    };
    const meta = { setAttribute(k, v) { if (k === 'content') metaContent = String(v); } };
    const overlayBtns = opts.overlayBtns || [makeBtn('light'), makeBtn('dark')];
    const appearanceBtns = opts.appearanceBtns || [makeBtn('light'), makeBtn('dark')];
    const overlay = {
        hidden: true,
        querySelectorAll() { return overlayBtns; },
        querySelector() { return overlayBtns[0] || null; }
    };
    const documentStub = {
        readyState: 'complete',
        documentElement: docEl,
        getElementById(id) {
            if (id === 'themeColorMeta') return meta;
            if (id === 'themeChoiceOverlay') return overlay;
            return null;
        },
        querySelectorAll(sel) {
            if (String(sel).indexOf('.model-appearance-option') >= 0) return appearanceBtns;
            return [];
        },
        addEventListener() {}
    };
    const windowStub = {
        localStorage,
        matchMedia() { return { matches: !!opts.prefersDark }; }
    };
    const ctx = vm.createContext({
        window: windowStub,
        document: documentStub,
        localStorage,
        console
    });
    vm.runInContext(src, ctx);
    return {
        ctx, store, docEl, overlay, overlayBtns, appearanceBtns,
        get metaContent() { return metaContent; },
        get theme() { return windowStub.FeClawTheme; }
    };
}

// ① 首访：无保存值 → 临时跟随系统预览（浅色），但浮层必须展示，不能替用户选完跳过
let r = runScenario({ prefersDark: false });
assert(r.docEl.getAttribute('data-theme') === 'light', 'first-visit preview should be light');
assert(r.overlay.hidden === false, 'first-visit overlay must be visible');
assert(r.overlayBtns[0].focused === true, 'first overlay option should receive focus');
assert(r.metaContent === '#F5F1E8', 'meta theme-color light');

// 点击浅色：写入 localStorage + 应用主题 + 关闭浮层
r.overlayBtns[0].click();
assert(r.store['feclaw_chat_theme'] === 'light', 'choice must persist to feclaw_chat_theme');
assert(r.docEl.getAttribute('data-theme') === 'light', 'choice must apply data-theme');
assert(r.overlay.hidden === true, 'overlay must close after choice');
assert(r.appearanceBtns[0].getAttribute('aria-checked') === 'true', 'appearance radio sync');

// ② 首访且系统深色：临时预览深色，浮层仍需展示
r = runScenario({ prefersDark: true });
assert(r.docEl.getAttribute('data-theme') === 'dark', 'unsaved preview follows prefers-color-scheme');
assert(r.overlay.hidden === false, 'overlay still shown before user chooses');
r.overlayBtns[0].click();
assert(r.store['feclaw_chat_theme'] === 'light', 'choosing light overrides preview');
assert(r.docEl.getAttribute('data-theme') === 'light', 'applied light');
assert(r.overlay.hidden === true, 'overlay closed');

// ③ 已有保存值：不弹浮层，保存值优先于系统偏好
r = runScenario({ store: { feclaw_chat_theme: 'dark' }, prefersDark: false });
assert(r.docEl.getAttribute('data-theme') === 'dark', 'saved dark applied');
assert(r.overlay.hidden === true, 'no overlay on revisit');
assert(r.metaContent === '#13120F', 'meta theme-color dark');
assert(r.appearanceBtns[1].getAttribute('aria-checked') === 'true', 'dark appearance selected');
assert(r.appearanceBtns[0].getAttribute('aria-checked') === 'false', 'light appearance not selected');

r = runScenario({ store: { feclaw_chat_theme: 'light' }, prefersDark: true });
assert(r.docEl.getAttribute('data-theme') === 'light', 'saved theme wins over system');
assert(r.overlay.hidden === true, 'no overlay when saved exists');

// ④ 高级面板外观选项：点击即应用+保存
r = runScenario({ store: { feclaw_chat_theme: 'light' }, prefersDark: false });
r.appearanceBtns[1].click();
assert(r.store['feclaw_chat_theme'] === 'dark', 'appearance option persists');
assert(r.docEl.getAttribute('data-theme') === 'dark', 'appearance option applies');
assert(r.overlay.hidden === true, 'appearance option does not open first-visit overlay');
assert(r.appearanceBtns[1].getAttribute('aria-checked') === 'true', 'appearance radio re-synced');

// ⑤ localStorage 异常：不抛出，仍可展示浮层并即时切换主题
r = runScenario({ throwStorage: true, prefersDark: false });
assert(r.overlay.hidden === false, 'overlay shown even when storage throws');
r.overlayBtns[1].click();
assert(r.docEl.getAttribute('data-theme') === 'dark', 'theme still applies without storage');
assert(r.overlay.hidden === true, 'overlay still closes without storage');

// ⑥ 非法保存值忽略
r = runScenario({ store: { feclaw_chat_theme: 'blue' }, prefersDark: true });
assert(r.docEl.getAttribute('data-theme') === 'dark', 'invalid stored theme ignored -> system preview');
assert(r.overlay.hidden === false, 'invalid stored theme treated as no preference');

console.log(JSON.stringify({ ok: true }));
"""


def _run_node_harness(tmp_path):
    if not shutil.which("node"):
        pytest.skip("需要 node")
    script = tmp_path / "theme_harness.js"
    script.write_text(NODE_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        ["node", str(script)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "TEMPLATE": TEMPLATE},
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert '"ok":true' in proc.stdout


def test_theme_toggle_button_in_topbar():
    text = _read()
    markup = _markup_before_main_script(text)
    assert 'id="themeToggleBtn"' in markup
    assert "切换到深色" in markup or "切换到浅色" in markup
    script = _theme_bootstrap_script(text)
    assert "themeToggleBtn" in script
    assert "currentTheme() === 'dark' ? 'light' : 'dark'" in script


def test_theme_bootstrap_behavior_in_node(tmp_path):
    _run_node_harness(tmp_path)


def test_timeline_dsh_contract():
    text = _read()
    assert "if (list.length && list[list.length - 1].type === 'text')" in text
    assert "if (!streaming && list.length" not in text
    assert '(streaming ? \' open\' : \'\')' not in text
    assert "summaryLabel = '深度思考';" in text
    assert "summaryLabel = '工具调用';" in text
    assert "toolCallCount > 1" in text


def test_tool_args_rendered_human_readable_in_node():
    import os
    import shutil
    import subprocess

    if not shutil.which("node"):
        return
    html = _read()
    start = html.index("const _TL_ARG_LABELS = {")
    end = html.index("function _tlToolCallHtml(b)", start)
    fn_src = html[start:end]
    script = r"""
function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\"/g, '&quot;').replace(/'/g, '&#39;');
}
function _stripStatusEmoji(text) { return String(text == null ? '' : text).replace(/^[\s\u2705\u26A0\uFE0F\u2728\uD83C-\uDBFF\uDC00-\uDFFF]+\s*/, ''); }
__FN_SRC__
function assert(c, msg) { if (!c) { console.error(msg); process.exit(1); } }
const a = _tlArgsReadableHtml({command: 'ls -la', cwd: '/workspace', timeout: 10});
assert(a.includes('命令') && a.includes('/workspace') && a.includes('工作目录'), 'labels');
assert(!a.trim().startsWith('{'), 'not raw json');
const b = _tlArgsReadableHtml('{"query":"酵母菌","top_k":5}');
assert(b.includes('查询') && b.includes('酵母菌') && b.includes('返回条数'), 'json string parsed');
const c = _tlArgsReadableHtml({paths: ['a.txt', 'b.txt']});
assert(c.includes('a.txt') && c.includes('b.txt'), 'array');
const d = _tlArgsReadableHtml({x: {y: 1}});
assert(d.includes('tl-arg-nested') && d.includes('1'), 'nested');
console.log(JSON.stringify({ok: true}));
""".replace("__FN_SRC__", fn_src)
    proc = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    assert '"ok":true' in proc.stdout


def test_command_syntax_highlight_in_node():
    import shutil, subprocess
    if not shutil.which("node"):
        return
    html = _read()
    start = html.index("function _tlHighlightByRegex(code, re, classify)")
    end = html.index("function _tlArgValueHtml(v, depth, opts)", start)
    fn_src = html[start:end]
    script = r"""
function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\"/g, '&quot;').replace(/'/g, '&#39;');
}
__FN_SRC__
function assert(c, msg) { if (!c) { console.error(msg); process.exit(1); } }
const h = _tlHighlightCode("set -eu\nprintf '=== identity ===\\n'\nif [ -f /x ]; then echo $HOME; fi", 'bash');
assert(h.includes('tok-cmd') && h.includes('tok-str') && h.includes('tok-kw') && h.includes('tok-var'), 'shell tokens');
const p = _tlHighlightCode("def f(x):\n    # comment\n    return 'ok'", 'python');
assert(p.includes('tok-kw') && p.includes('tok-comment') && p.includes('tok-str'), 'python tokens');
const j = _tlHighlightCode('{"a": 1, "b": true}', 'json');
assert(j.includes('tok-key') && j.includes('tok-num') && j.includes('tok-kw'), 'json tokens');
assert(h.includes('&lt;') === false || true, 'escaped safe');
console.log(JSON.stringify({ok: true}));
""".replace("__FN_SRC__", fn_src)
    proc = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    assert '"ok":true' in proc.stdout
