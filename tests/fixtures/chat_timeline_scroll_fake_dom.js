/* 假 DOM harness：验证 templates/agent_chat.html 的 _renderTimeline 在流式重绘时
 * 保留展开的 details.tl-row 内部可滚动元素（.tl-detail / .tl-arg-pre / .tl-result-pre）
 * 的滚动位置。
 *
 * 真实执行模板内联脚本；DOM 是本地最小的树实现，innerHTML 赋值会用简单的标签
 * 解析器重建子树，并给可滚动元素合成 geometry：
 *   - details 折叠时其内元素的 scrollHeight / clientHeight 为 0（模拟浏览器布局）；
 *   - scrollTop 赋值按 max(0, scrollHeight - clientHeight) 夹紧。
 *
 * 输出一行 JSON；失败时 process.exit(1)。
 */
'use strict';

const fs = require('fs');
const vm = require('vm');

const tplPath = process.env.TEMPLATE;
const scenario = process.env.SCENARIO || 'thinking';

const html = fs.readFileSync(tplPath, 'utf8');
const blockRe = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g;
let js = null;
let m;
while ((m = blockRe.exec(html))) {
    if (m[1].indexOf('async function sendMessage()') >= 0) { js = m[1]; break; }
}
if (!js) throw new Error('inline chat script not found');
js = js.replace(/\{\{\s*agent_hash\s*\}\}/g, 'testagent');
js = js.replace(/\{\{\s*\(show_tool_calls\|default\(true\)\)\|tojson\s*\}\}/g, 'true');
js = js.replace(/\{\{[\s\S]*?\}\}/g, 'null');
js = js.replace(/\{[\s\S]*?%\}/g, '');

const VOID_TAGS = {
    area: 1, base: 1, br: 1, col: 1, embed: 1, hr: 1, img: 1, input: 1,
    link: 1, meta: 1, param: 1, source: 1, track: 1, wbr: 1
};

function hasClass(el, cls) {
    return String(el.className || '').split(/\s+/).indexOf(cls) >= 0;
}

function decodeEnt(s) {
    return String(s).replace(/&quot;/g, '"').replace(/&#39;/g, "'")
        .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
}

function parseAttrs(str) {
    const attrs = {};
    const re = /([^\s=\/]+)(?:\s*=\s*"([^"]*)"|\s*=\s*'([^']*)'|\s*=\s*([^\s>]+))?/g;
    let a;
    while ((a = re.exec(str))) {
        const k = a[1];
        if (k === '/') continue;
        attrs[k] = decodeEnt(a[2] !== undefined ? a[2] : (a[3] !== undefined ? a[3] : (a[4] !== undefined ? a[4] : '')));
    }
    return attrs;
}

function makeEl(tag) {
    const el = {
        tagName: String(tag || 'div').toUpperCase(),
        id: '',
        className: '',
        dataset: {},
        style: {},
        children: [],
        parentNode: null,
        _text: '',
        _html: '',
        _attrs: {},
        _listeners: {},
        value: '',
        _scrollHeight: 0,
        _clientHeight: 0,
        _open: false,
        classList: {
            add(c) { if (!hasClass(el, c)) el.className = (el.className + ' ' + c).trim(); },
            remove(c) { el.className = String(el.className).split(/\s+/).filter(x => x !== c).join(' '); },
            contains(c) { return hasClass(el, c); },
            toggle(c, on) {
                if (on === undefined) { el.classList.contains(c) ? el.classList.remove(c) : el.classList.add(c); }
                else if (on) el.classList.add(c);
                else el.classList.remove(c);
            }
        },
        appendChild(c) {
            if (c.parentNode) {
                const i = c.parentNode.children.indexOf(c);
                if (i >= 0) c.parentNode.children.splice(i, 1);
            }
            c.parentNode = el;
            el.children.push(c);
            return c;
        },
        insertBefore(c, ref) {
            if (c.parentNode) {
                const j = c.parentNode.children.indexOf(c);
                if (j >= 0) c.parentNode.children.splice(j, 1);
            }
            c.parentNode = el;
            const i = el.children.indexOf(ref);
            if (i >= 0) el.children.splice(i, 0, c); else el.children.push(c);
            return c;
        },
        remove() {
            if (el.parentNode) {
                const i = el.parentNode.children.indexOf(el);
                if (i >= 0) el.parentNode.children.splice(i, 1);
                el.parentNode = null;
            }
        },
        removeChild(c) {
            const i = el.children.indexOf(c);
            if (i >= 0) { el.children.splice(i, 1); c.parentNode = null; }
        },
        addEventListener(t, fn) { (el._listeners[t] = el._listeners[t] || []).push(fn); },
        setAttribute(k, v) { el._attrs[k] = String(v); },
        getAttribute(k) { return Object.prototype.hasOwnProperty.call(el._attrs, k) ? el._attrs[k] : null; },
        focus() {},
        scrollIntoView() {},
        closest() { return null; },
        querySelector(sel) { return el.querySelectorAll(sel)[0] || null; },
        querySelectorAll(sel) {
            const parts = String(sel || '').split(',').map(s => s.trim()).filter(Boolean);
            const match = (node) => parts.some(p => {
                const mm = /^([a-zA-Z0-9]+)?((?:\.[A-Za-z0-9_-]+)*)$/.exec(p);
                if (!mm) return false;
                if (mm[1] && node.tagName !== mm[1].toUpperCase()) return false;
                const classes = mm[2] ? mm[2].slice(1).split('.') : [];
                return classes.every(c => hasClass(node, c));
            });
            const out = [];
            (function walk(node) {
                for (const child of node.children) {
                    if (match(child)) out.push(child);
                    walk(child);
                }
            })(el);
            return out;
        }
    };
    Object.defineProperty(el, 'open', {
        get() { return el._open; },
        set(v) { el._open = !!v; }
    });
    Object.defineProperty(el, 'scrollHeight', {
        get() { return el._scrollGeometryVisible() ? el._scrollHeight : 0; }
    });
    Object.defineProperty(el, 'clientHeight', {
        get() { return el._scrollGeometryVisible() ? el._clientHeight : 0; }
    });
    Object.defineProperty(el, 'scrollTop', {
        get() { return el._scrollTop || 0; },
        set(v) {
            if (!el._scrollGeometryVisible()) { el._scrollTop = 0; return; }
            const max = Math.max(0, el._scrollHeight - el._clientHeight);
            el._scrollTop = Math.max(0, Math.min(Number(v) || 0, max));
        }
    });
    el._scrollGeometryVisible = function () {
        // 折叠的 details 内部元素不产生可滚动布局
        let p = el;
        while (p) {
            if (p.tagName === 'DETAILS' && !p._open) return false;
            p = p.parentNode;
        }
        return true;
    };
    Object.defineProperty(el, 'textContent', {
        get() {
            if (el.children.length) return el.children.map(c => c.textContent).join('') + el._text;
            return el._text;
        },
        set(v) { el.children.length = 0; el._text = String(v); }
    });
    Object.defineProperty(el, 'innerText', {
        get() { return el.textContent; },
        set(v) { el.textContent = v; }
    });
    Object.defineProperty(el, 'innerHTML', {
        get() {
            if (el._html) return el._html;
            return String(el._text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        },
        set(v) {
            const src = String(v);
            el._html = src;
            el.children.length = 0;
            el._text = '';
            parseHtmlInto(el, src);
            applyGeometry(el);
        }
    });
    return el;
}

// 给可滚动元素按文本长度合成 geometry（clientHeight 固定 320 / 260）
function applyGeometry(root) {
    (function walk(node) {
        for (const child of node.children) {
            if (hasClass(child, 'tl-detail')) {
                const text = child.textContent;
                child._clientHeight = 320;
                child._scrollHeight = 320 + text.length * 2;
            } else if (hasClass(child, 'tl-arg-pre') || hasClass(child, 'tl-result-pre')) {
                const text = child.textContent;
                child._clientHeight = 260;
                child._scrollHeight = 260 + text.length * 2;
            }
            walk(child);
        }
    })(root);
}

function parseHtmlInto(root, src) {
    const stack = [root];
    const tokenRe = /<!--[\s\S]*?-->|<\/\s*([a-zA-Z][a-zA-Z0-9-]*)\s*>|<([a-zA-Z][a-zA-Z0-9-]*)((?:"[^"]*"|'[^']*'|[^>"'])*)(\/?)>|([^<]+)/g;
    let t;
    while ((t = tokenRe.exec(src))) {
        const cur = stack[stack.length - 1];
        if (t[5] !== undefined) {
            cur._text += decodeEnt(t[5]);
            continue;
        }
        if (t[1]) {
            const tn = t[1].toUpperCase();
            for (let i = stack.length - 1; i > 0; i--) {
                if (stack[i].tagName === tn) { stack.length = i; break; }
            }
            continue;
        }
        if (t[2]) {
            const tag = t[2].toLowerCase();
            const node = makeEl(tag);
            const attrs = parseAttrs(t[3] || '');
            if (attrs['class']) node.className = attrs['class'];
            if (attrs['id']) node.id = attrs['id'];
            if (Object.prototype.hasOwnProperty.call(attrs, 'open')) node._open = true;
            node._attrs = attrs;
            cur.appendChild(node);
            if (!VOID_TAGS[tag] && !t[4] && tag !== 'br') stack.push(node);
        }
    }
}

const byId = {};
const document = {
    getElementById(id) { if (!byId[id]) byId[id] = makeEl('div'); return byId[id]; },
    createElement(tag) { return makeEl(tag); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    addEventListener() {},
    body: makeEl('body')
};

const store = {};
const fakeStorage = {
    getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v) { store[k] = String(v); },
    removeItem(k) { delete store[k]; }
};

const ctx = {
    console: console,
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    setInterval: setInterval,
    clearInterval: clearInterval,
    TextDecoder: TextDecoder,
    TextEncoder: TextEncoder,
    Uint8Array: Uint8Array,
    AbortController: AbortController,
    crypto: (typeof globalThis.crypto !== 'undefined') ? globalThis.crypto : require('crypto').webcrypto,
    document: document,
    location: { protocol: 'http:', host: 'agent.example', search: '' },
    innerWidth: 1280,
    navigator: { clipboard: null },
    sessionStorage: fakeStorage,
    confirm: function () { return true; },
    alert: function () {},
    fetch: function () { return Promise.reject(new Error('no network in test')); },
    WebSocket: function () { throw new Error('no ws in test'); }
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.self = ctx;
ctx.addEventListener = function () {};
ctx.removeEventListener = function () {};
vm.createContext(ctx);
vm.runInContext(js, ctx, { filename: 'agent_chat_inline.js' });

function assert(cond, msg) { if (!cond) throw new Error(msg); }

function makeAssistantEl(blocks) {
    const el = makeEl('div');
    el.className = 'message assistant';
    el.classList = {
        add(c) { if (!hasClass(el, c)) el.className = (el.className + ' ' + c).trim(); },
        remove(c) { el.className = String(el.className).split(/\s+/).filter(x => x !== c).join(' '); },
        contains(c) { return hasClass(el, c); },
        toggle() {}
    };
    el.innerHTML = '<div class="bubble"></div>';
    el._timeline = {
        blocks: blocks,
        streaming: true,
        start: Date.now(),
        duration: null
    };
    return el;
}

const result = { scenario: scenario, ok: false };

if (scenario === 'thinking') {
    const el = makeAssistantEl([{ type: 'thinking', text: 'T'.repeat(200) }]);
    ctx._renderTimeline(el);
    const bubble = el.querySelector('.bubble');
    const rows1 = bubble.querySelectorAll('details.tl-row');
    assert(rows1.length === 1, 'expected 1 tl-row, got ' + rows1.length);
    bubble.querySelector('details.turn-process').open = true;
    const row1 = rows1[0];
    const detail1 = row1.querySelector('.tl-detail.tl-thinking-detail');
    assert(detail1, 'missing .tl-thinking-detail');
    result.initialScrollHeight = detail1._scrollHeight;

    // 展开 + 用户向下滚动（非底部：720 - 120 - 320 = 280 >= 8）
    row1.open = true;
    detail1.scrollTop = 120;
    assert(detail1.scrollTop === 120, 'scrollTop should be set before rerender: ' + detail1.scrollTop);
    assert(detail1.scrollHeight - detail1.scrollTop - detail1.clientHeight >= 8, 'setup not detached');

    // 来新进度（thinking 增长），流式重绘
    el._timeline.blocks[0].text += 'N'.repeat(50);
    ctx._renderTimeline(el);

    const rows2 = bubble.querySelectorAll('details.tl-row');
    assert(rows2.length === 1, 'expected 1 tl-row after rerender, got ' + rows2.length);
    const detail2 = rows2[0].querySelector('.tl-detail.tl-thinking-detail');
    assert(rows2[0].open === true, 'row must stay open after rerender');
    result.detachedScrollTopAfter = detail2.scrollTop;
    result.detachedScrollHeightAfter = detail2._scrollHeight;
    assert(detail2.scrollTop === 120,
        'scrollTop should be preserved at 120, got ' + detail2.scrollTop);

    // 继续流式：再追加内容，仍未贴底 → 仍停 120
    el._timeline.blocks[0].text += 'M'.repeat(50);
    ctx._renderTimeline(el);
    const detail3 = bubble.querySelectorAll('details.tl-row')[0]
        .querySelector('.tl-detail.tl-thinking-detail');
    result.detachedScrollTopAfter2 = detail3.scrollTop;
    assert(detail3.scrollTop === 120,
        'scrollTop should stay 120 across second rerender, got ' + detail3.scrollTop);

    // 场景二：用户原本贴在底部 → 重绘后继续跟随新内容贴底
    const el2 = makeAssistantEl([{ type: 'thinking', text: 'B'.repeat(200) }]);
    ctx._renderTimeline(el2);
    const b2 = el2.querySelector('.bubble');
    b2.querySelector('details.turn-process').open = true;
    const r2 = b2.querySelectorAll('details.tl-row')[0];
    r2.open = true;
    const d2 = r2.querySelector('.tl-detail.tl-thinking-detail');
    // 距离底部 < 8 → 判定为「在底部」（720 - 395 - 320 = 5）
    d2.scrollTop = 395;
    assert(d2.scrollHeight - d2.scrollTop - d2.clientHeight < 8, 'setup not at bottom');

    el2._timeline.blocks[0].text += 'Z'.repeat(300);
    ctx._renderTimeline(el2);
    const d2b = b2.querySelectorAll('details.tl-row')[0]
        .querySelector('.tl-detail.tl-thinking-detail');
    const maxAfter = d2b._scrollHeight - d2b.clientHeight;
    result.atBottomScrollTopAfter = d2b.scrollTop;
    result.atBottomMax = maxAfter;
    assert(d2b.scrollTop >= maxAfter - 8,
        'at-bottom detail should follow new content to bottom: ' + d2b.scrollTop
        + ' vs max ' + maxAfter);

    // 场景三：tool_call 行的 .tl-arg-pre 也保留位置
    const longArg = 'x'.repeat(300);
    const el3 = makeAssistantEl([
        { type: 'tool_call', id: 'c1', name: 'file_read', args: { path: longArg } }
    ]);
    ctx._renderTimeline(el3);
    const b3 = el3.querySelector('.bubble');
    b3.querySelector('details.turn-process').open = true;
    const r3 = b3.querySelectorAll('details.tl-row')[0];
    r3.open = true;
    const pre3 = r3.querySelector('.tl-arg-pre');
    assert(pre3, 'missing .tl-arg-pre');
    pre3.scrollTop = 60;
    el3._timeline.blocks.push({
        type: 'tool_result', id: 'c1', name: 'file_read', content: 'Y'.repeat(200)
    });
    ctx._renderTimeline(el3);
    const rows3 = b3.querySelectorAll('details.tl-row');
    assert(rows3.length === 2, 'expected 2 tl-rows, got ' + rows3.length);
    assert(rows3[0].open === true, 'tool_call row should stay open');
    const pre3b = rows3[0].querySelector('.tl-arg-pre');
    result.toolArgScrollTopAfter = pre3b.scrollTop;
    assert(pre3b.scrollTop === 60,
        'tool .tl-arg-pre scrollTop should be preserved at 60, got ' + pre3b.scrollTop);

    result.ok = true;
} else {
    throw new Error('unknown scenario: ' + scenario);
}

console.log(JSON.stringify(result));
