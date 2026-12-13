/* 假 DOM harness（U-16 / U-7 / U-13 / N-1 的边界补测）
 *
 * 与 tests/fixtures/chat_ux_fake_dom.js 同源，但独立演进：本文件只服务
 * tests/test_focus_input_regressions.py，不改变既有 harness 的行为。
 *
 * 真实执行 templates/agent_chat.html 的内联脚本，用桩替代
 * DOM / fetch / sessionStorage / navigator.onLine / history / location。
 * 重点补上既有 harness 缺的三块能力：
 *   1. 真实的 focus / activeElement / contains（弹窗焦点圈定）；
 *   2. document 级 keydown 分发 + 浏览器默认 Tab 聚焦推进（未 preventDefault
 *      时焦点会跑到弹窗外，用于证明「Tab 逃逸」）；
 *   3. pushState/popstate 历史栈（U-13 后退必须回到上一个会话）。
 *
 * 场景（SCENARIO）：
 *   search-tab     —— U-16：搜索弹窗内 Tab/Shift+Tab 不逃逸 + 关闭恢复焦点
 *   empty-input    —— U-7：空输入按钮置灰 / 明确提示；输入后恢复可发送
 *   deeplink-push  —— U-13：切换会话 pushState 产生历史项；后退恢复上一个会话
 *   resend-flush   —— N-1：离线补发成功后输入框清空，再点发送不重复入库
 *
 * 输出一行 JSON；失败时 process.exit(1)。
 */
'use strict';

const fs = require('fs');
const vm = require('vm');

const tplPath = process.env.TEMPLATE;
const modulePath = process.env.DURABLE_JS;
const scenario = process.env.SCENARIO || 'search-tab';
const AGENT_HASH = 'testagent';
const OUTBOX_KEY = 'feclaw_offline_outbox_v1:' + AGENT_HASH;

const html = fs.readFileSync(tplPath, 'utf8');
const blockRe = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g;
let js = null;
let m;
while ((m = blockRe.exec(html))) {
    if (m[1].indexOf('async function sendMessage()') >= 0) { js = m[1]; break; }
}
if (!js) throw new Error('inline chat script not found');
js = js.replace(/\{\{\s*agent_hash\s*\}\}/g, AGENT_HASH);
js = js.replace(/\{\{[\s\S]*?\}\}/g, 'null');
js = js.replace(/\{[\s\S]*?%\}/g, '');

// ── 极简 DOM 桩 ────────────────────────────────────────────────────────────
function hasClass(el, cls) {
    return String(el.className || '').split(/\s+/).indexOf(cls) >= 0;
}

const registry = [];
let activeElement = null;

function containsNode(root, node) {
    if (!root || !node) return false;
    if (root === node) return true;
    for (const child of (root.children || [])) {
        if (containsNode(child, node)) return true;
    }
    return false;
}

function isTabFocusable(el) {
    const tag = el.tagName;
    if (tag === 'BUTTON' || tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') {
        return !el.disabled;
    }
    if (tag === 'A' && el.getAttribute('href') !== null) return true;
    const ti = el.getAttribute('tabindex');
    return ti !== null && ti !== '-1';
}

function collectClass(root, cls, out) {
    out = out || [];
    for (const child of (root.children || [])) {
        if (hasClass(child, cls)) out.push(child);
        collectClass(child, cls, out);
    }
    return out;
}

function makeEl(tag) {
    const el = {
        tagName: String(tag || 'div').toUpperCase(),
        id: '',
        className: '',
        dataset: {},
        style: {},
        children: [],
        _text: '',
        _html: '',
        _attrs: {},
        _listeners: {},
        value: '',
        disabled: false,
        hidden: false,
        scrollTop: 0,
        scrollHeight: 0,
        clientHeight: 0,
        offsetParent: {},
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
        appendChild(c) { el.children.push(c); return c; },
        insertBefore(c, ref) {
            const i = el.children.indexOf(ref);
            if (i >= 0) el.children.splice(i, 0, c); else el.children.push(c);
            return c;
        },
        remove() {
            for (const root of [documentStub.body].concat(Object.keys(byId).map(k => byId[k]))) {
                const i = (root.children || []).indexOf(el);
                if (i >= 0) { root.children.splice(i, 1); return; }
            }
        },
        removeChild(c) { const i = el.children.indexOf(c); if (i >= 0) el.children.splice(i, 1); },
        addEventListener(t, fn) { (el._listeners[t] = el._listeners[t] || []).push(fn); },
        setAttribute(k, v) { el._attrs[k] = v; },
        removeAttribute(k) { delete el._attrs[k]; },
        getAttribute(k) { return Object.prototype.hasOwnProperty.call(el._attrs, k) ? el._attrs[k] : null; },
        getClientRects() { return [{}]; },
        contains(node) { return containsNode(el, node); },
        focus() { activeElement = el; },
        blur() { if (activeElement === el) activeElement = null; },
        scrollIntoView() {},
        closest() { return null; },
        querySelector(sel) {
            const s = String(sel || '');
            if (s.charAt(0) === '.') {
                const cls = s.slice(1).split(/[\s.]+/)[0];
                const found = collectClass(el, cls, []);
                return found.length ? found[0] : null;
            }
            return null;
        },
        querySelectorAll(sel) {
            const s = String(sel || '');
            const all = [];
            (function walk(node) {
                for (const child of (node.children || [])) {
                    all.push(child);
                    walk(child);
                }
            })(el);
            if (s.charAt(0) === '.') {
                const mm = /^\.([A-Za-z0-9_-]+)(?::not\(\.([A-Za-z0-9_-]+)\))?$/.exec(s);
                if (mm) {
                    return all.filter(c => hasClass(c, mm[1]) && !(mm[2] && hasClass(c, mm[2])));
                }
            }
            // _a11yFocusables 的复合选择器：直接按可聚焦性筛选
            if (s.indexOf('button') >= 0 || s.indexOf('[tabindex') >= 0) {
                return all.filter(isTabFocusable);
            }
            return [];
        }
    };
    Object.defineProperty(el, 'textContent', {
        get() { return el._text; },
        set(v) { el._text = String(v); }
    });
    Object.defineProperty(el, 'innerText', {
        get() { return el._text; },
        set(v) { el._text = String(v); }
    });
    Object.defineProperty(el, 'innerHTML', {
        get() { return el._html || el._text; },
        set(v) {
            el._html = String(v);
            if (v === '') { el.children.length = 0; el._text = ''; return; }
            // 搜索弹窗模板（overlay.innerHTML）需要真实子节点，才能验证 Tab 圈定
            if (el._html.indexOf('search-modal') >= 0) {
                el.children.length = 0;
                const modal = makeEl('div');
                modal.className = 'search-modal';
                modal.setAttribute('role', 'dialog');
                const header = makeEl('div');
                header.className = 'search-modal-header';
                const close = makeEl('button');
                close.className = 'close-btn';
                close.setAttribute('aria-label', '关闭');
                header.appendChild(close);
                modal.appendChild(header);
                el.appendChild(modal);
            }
        }
    });
    registry.push(el);
    return el;
}

const byId = {};
const documentListeners = {};
const windowListeners = {};
const locationObj = {
    protocol: 'http:',
    host: 'agent.example',
    pathname: '/chat/testagent',
    search: '',
    hash: ''
};
if (process.env.LOCATION_SEARCH) locationObj.search = process.env.LOCATION_SEARCH;

function currentUrl() {
    return String(locationObj.pathname || '') + String(locationObj.search || '')
        + String(locationObj.hash || '');
}

function applyUrl(url) {
    if (!url) return;
    const mm = /^([^?#]*)(\?[^#]*)?(#.*)?$/.exec(String(url));
    if (!mm) return;
    locationObj.pathname = mm[1] || locationObj.pathname;
    locationObj.search = mm[2] || '';
    locationObj.hash = mm[3] || '';
}

const historyCalls = [];
const historyStack = [currentUrl()];
let historyIndex = 0;
const historyStub = {
    get length() { return historyStack.length; },
    pushState(state, title, url) {
        historyCalls.push({ kind: 'push', state: state, title: title, url: url });
        applyUrl(url);
        historyStack.splice(historyIndex + 1);
        historyStack.push(currentUrl());
        historyIndex = historyStack.length - 1;
    },
    replaceState(state, title, url) {
        historyCalls.push({ kind: 'replace', state: state, title: title, url: url });
        applyUrl(url);
        historyStack[historyIndex] = currentUrl();
    }
};

function queryAll(sel) {
    const mm = /^\.([A-Za-z0-9_-]+)(?::not\(\.([A-Za-z0-9_-]+)\))?$/.exec(String(sel || ''));
    if (!mm) return [];
    const out = [];
    const seen = new Set();
    function walk(el) {
        if (!el || seen.has(el)) return;
        seen.add(el);
        if (hasClass(el, mm[1]) && !(mm[2] && hasClass(el, mm[2]))) out.push(el);
        for (const child of (el.children || [])) walk(child);
    }
    registry.forEach(walk);
    return out;
}

const documentStub = {
    getElementById(id) {
        if (!byId[id]) { byId[id] = makeEl('div'); byId[id].id = id; }
        return byId[id];
    },
    createElement(tag) { return makeEl(tag); },
    querySelector() { return null; },
    querySelectorAll(sel) { return queryAll(sel); },
    contains(node) { return containsNode(documentStub.body, node); },
    addEventListener(t, fn) { (documentListeners[t] = documentListeners[t] || []).push(fn); },
    body: makeEl('body')
};
Object.defineProperty(documentStub, 'activeElement', {
    get() { return activeElement; }
});

function findById(id) {
    let hit = null;
    (function walk(node) {
        if (hit) return;
        if (node.id === id) { hit = node; return; }
        for (const child of (node.children || [])) walk(child);
    })(documentStub.body);
    return hit;
}

function documentFocusables() {
    const all = [];
    (function walk(node) {
        for (const child of (node.children || [])) {
            all.push(child);
            walk(child);
        }
    })(documentStub.body);
    return all.filter(isTabFocusable);
}

// 浏览器默认 Tab 行为：keydown 未被 preventDefault 时焦点推进到下一个可聚焦元素
function defaultTabFocus(ev) {
    const list = documentFocusables();
    if (!list.length) return;
    let i = list.indexOf(activeElement);
    if (i < 0) i = ev.shiftKey ? 0 : -1;
    const next = ev.shiftKey
        ? (i - 1 + list.length) % list.length
        : (i + 1) % list.length;
    list[next].focus();
}

function fireKeydown(key, shiftKey) {
    const ev = {
        key: key,
        shiftKey: !!shiftKey,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; }
    };
    for (const fn of (documentListeners['keydown'] || [])) fn(ev);
    if (!ev.defaultPrevented) defaultTabFocus(ev);
    return ev;
}

// ── storage ────────────────────────────────────────────────────────────────
const store = Object.create(null);
if (process.env.PRELOAD_OUTBOX) store[OUTBOX_KEY] = process.env.PRELOAD_OUTBOX;
const fakeStorage = {
    getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v) { store[k] = String(v); },
    removeItem(k) { delete store[k]; }
};

// ── fetch 桩 ────────────────────────────────────────────────────────────────
const SESSIONS = [
    { session_id: 'sess-1', topic_display: '会话一', updated_at: '2026-12-06T04:32:25', last_message: '一' },
    { session_id: 'sess-2', topic_display: '会话二', updated_at: '2026-12-05T04:32:25', last_message: '二' }
];

const streamRequests = [];
const sessionDetailFetches = [];
let runSeq = 0;

function okJson(obj) {
    return Promise.resolve({ ok: true, status: 200, json: function () { return Promise.resolve(obj); } });
}

function sseResponse(body) {
    runSeq += 1;
    const runId = 'run-' + String(runSeq).padStart(3, '0');
    const events = [
        { type: 'accepted', data: { run_id: runId, session_id: 'sess-1', state: 'running', client_request_id: body.client_request_id } },
        { type: 'token', data: { content: '收到' } },
        { type: 'done', data: { session_id: 'sess-1', run_id: runId, outcome: 'succeeded', history_persisted: true, usage: {} } }
    ];
    const text = events.map(function (e) {
        return 'event: ' + e.type + '\ndata: ' + JSON.stringify(e.data) + '\n\n';
    }).join('');
    const bytes = new TextEncoder().encode(text);
    let sent = false;
    return Promise.resolve({
        ok: true,
        status: 200,
        body: {
            getReader() {
                return {
                    read() {
                        if (sent) return Promise.resolve({ done: true });
                        sent = true;
                        return Promise.resolve({ done: false, value: bytes });
                    }
                };
            }
        }
    });
}

function fakeFetch(url, init) {
    const u = String(url);
    if (u.indexOf('/api/chat/sessions?agent_hash=') === 0) return okJson(SESSIONS);
    if (u.indexOf('/api/chat/sessions/') === 0) {
        const id = decodeURIComponent(u.slice('/api/chat/sessions/'.length).split('?')[0]);
        sessionDetailFetches.push(id);
        const hit = SESSIONS.filter(function (s) { return s.session_id === id; })[0];
        if (!hit) {
            return Promise.resolve({
                ok: false, status: 404,
                text: function () { return Promise.resolve('not found'); },
                json: function () { return Promise.resolve({}); }
            });
        }
        return okJson({ session_id: hit.session_id, topic_display: hit.topic_display, messages: [] });
    }
    if (u === '/api/chat/stream') {
        const body = JSON.parse(init.body);
        streamRequests.push({ url: u, body: body });
        return sseResponse(body);
    }
    return Promise.reject(new Error('unexpected fetch: ' + u));
}

// ── 运行内联脚本 ────────────────────────────────────────────────────────────
const durable = require(modulePath);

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
    URLSearchParams: URLSearchParams,
    crypto: (typeof globalThis.crypto !== 'undefined') ? globalThis.crypto : require('crypto').webcrypto,
    document: documentStub,
    location: locationObj,
    history: historyStub,
    innerWidth: 390,
    navigator: { clipboard: null, onLine: process.env.OFFLINE !== '1' },
    sessionStorage: fakeStorage,
    fetch: fakeFetch,
    confirm: function () { return true; },
    alert: function () {},
    addEventListener(t, fn) { (windowListeners[t] = windowListeners[t] || []).push(fn); },
    WebSocket: function () { throw new Error('WebSocket must not be used on the durable SSE path'); }
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.self = ctx;
ctx.window.ChatDurableRun = durable;
ctx.ChatDurableRun = durable;

vm.createContext(ctx);
vm.runInContext(js, ctx, { filename: 'agent_chat_inline.js' });

function assert(cond, msg) {
    if (!cond) throw new Error(msg);
}

function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

async function waitFor(predicate, timeoutMs, label) {
    const limit = Date.now() + (timeoutMs || 4000);
    while (Date.now() < limit) {
        if (predicate()) return true;
        await sleep(25);
    }
    throw new Error('waitFor timeout: ' + (label || 'condition'));
}

async function fireWindow(type, ev) {
    for (const fn of (windowListeners[type] || [])) {
        const r = fn(ev || { type: type });
        if (r && typeof r.then === 'function') await r;
    }
}

async function bootDomContentLoaded() {
    for (const fn of (documentListeners['DOMContentLoaded'] || [])) {
        const r = fn({ type: 'DOMContentLoaded' });
        if (r && typeof r.then === 'function') await r;
    }
}

function outboxPayload() {
    const raw = fakeStorage.getItem(OUTBOX_KEY);
    if (!raw) return [];
    try { return JSON.parse(raw); } catch (e) { return []; }
}

function userRowCount() {
    return collectClass(byId.messagesContainer || documentStub.body, 'message', [])
        .filter(function (el) { return hasClass(el, 'user'); }).length;
}

function fireInput(el) {
    const list = (el && el._listeners && el._listeners['input']) || [];
    for (const fn of list) fn.call(el, { type: 'input' });
}

async function goBack() {
    if (historyIndex <= 0) return false;
    historyIndex -= 1;
    applyUrl(historyStack[historyIndex]);
    await fireWindow('popstate', { type: 'popstate' });
    return true;
}

(async function main() {
    const result = { scenario: scenario, ok: false };

    if (scenario === 'search-tab') {
        // 页面背景元素：弹窗外确实存在可聚焦控件（Tab 逃逸会落到这里）
        const opener = makeEl('button');
        opener.className = 'outside-opener';
        documentStub.body.appendChild(opener);
        const navLink = makeEl('button');
        navLink.className = 'nav-link';
        documentStub.body.appendChild(navLink);
        opener.focus();

        ctx._openSearchModal('q');
        const overlays = collectClass(documentStub.body, 'search-modal-overlay', []);
        const overlay = overlays.length ? overlays[overlays.length - 1] : null;
        assert(overlay, 'search modal must be created');
        const close = overlay.querySelector('.close-btn');
        result.activeAfterOpen = (documentStub.activeElement === close) ? 'close' : 'other';

        const e1 = fireKeydown('Tab', false);
        result.tabPrevented = e1.defaultPrevented;
        result.stayInside = !!overlay.contains(documentStub.activeElement);
        result.activeAfterTab = overlay.contains(documentStub.activeElement) ? 'inside' : 'outside';

        const e2 = fireKeydown('Tab', true);
        result.shiftTabPrevented = e2.defaultPrevented;
        result.stayInsideShift = !!overlay.contains(documentStub.activeElement);

        ctx._closeSearchModal();
        result.focusRestored = (documentStub.activeElement === opener);

        assert(result.stayInside, 'Tab must stay inside the search modal, got: ' + result.activeAfterTab);
        assert(result.tabPrevented, 'Tab at the last focusable must be prevented');
        assert(result.stayInsideShift, 'Shift+Tab must stay inside the search modal');
        assert(result.focusRestored, 'closing the search modal must restore the opener focus');
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    if (scenario === 'empty-input') {
        const input = documentStub.getElementById('inputField');
        const sendBtn = documentStub.getElementById('sendBtn');
        // 脚本初始化已执行：新实现应在空输入时把按钮置灰
        result.initialDisabled = sendBtn.disabled === true;

        await ctx.sendMessage();  // 键盘/程序化路径：必须给明确提示
        const hint = findById('composerHint');
        result.hint = hint ? String(hint.textContent || '') : '';
        assert(result.initialDisabled || result.hint.indexOf('请输入内容') >= 0,
            'empty input must disable the button or show a hint');

        input.value = '你好';
        fireInput(input);
        result.enabledAfterTyping = sendBtn.disabled === false;
        ctx.handleSendClick();
        await waitFor(function () { return streamRequests.length === 1; }, 4000, 'send after typing');
        await waitFor(function () {
            return input.value === '' && sendBtn.disabled === true;
        }, 4000, 'input cleared + button disabled after send');
        result.sentContent = streamRequests[0].body.content;
        result.disabledAfterSend = sendBtn.disabled === true;

        assert(result.enabledAfterTyping, 'non-empty input must re-enable the send button');
        assert(result.sentContent === '你好', 'non-empty message must be sent: ' + result.sentContent);
        assert(result.disabledAfterSend, 'button must go back to disabled after the input is cleared');
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    if (scenario === 'deeplink-push') {
        assert(process.env.LOCATION_SEARCH, 'LOCATION_SEARCH is required');
        await bootDomContentLoaded();
        await waitFor(function () { return sessionDetailFetches.length > 0; }, 4000, 'deep link');
        await waitFor(function () {
            return String((byId.chatTitle || {}).textContent || '') === '会话一';
        }, 4000, 'init render');

        const lengthBefore = historyStub.length;
        // 同一会话内刷新/重复点击当前会话：replace，不新增历史项
        const sameBefore = sessionDetailFetches.filter(function (x) { return x === 'sess-1'; }).length;
        ctx.loadSessionAndClose('sess-1');
        await waitFor(function () {
            return sessionDetailFetches.filter(function (x) { return x === 'sess-1'; }).length > sameBefore;
        }, 4000, 'same session refresh');
        result.lengthAfterSameSession = historyStub.length;

        ctx.loadSessionAndClose('sess-2');
        await waitFor(function () { return sessionDetailFetches.indexOf('sess-2') >= 0; }, 4000, 'switch 2');
        await waitFor(function () {
            return String((byId.chatTitle || {}).textContent || '') === '会话二';
        }, 4000, 'switch 2 render');
        ctx.loadSessionAndClose('sess-1');
        await waitFor(function () {
            return String((byId.chatTitle || {}).textContent || '') === '会话一';
        }, 4000, 'switch 1 render');

        result.lengthBefore = lengthBefore;
        result.lengthAfter = historyStub.length;
        result.pushUrls = historyCalls.filter(function (c) { return c.kind === 'push'; })
            .map(function (c) { return c.url; });
        assert(result.lengthAfterSameSession === result.lengthBefore,
            'refreshing the current session must use replaceState: '
            + result.lengthBefore + ' -> ' + result.lengthAfterSameSession);
        assert(result.lengthAfter === result.lengthBefore + 2,
            'each user switch must push one history entry: ' + result.lengthBefore + ' -> ' + result.lengthAfter);
        assert(result.pushUrls.some(function (u) { return String(u).indexOf('session=sess-2') >= 0; }),
            'pushState must record the switched session: ' + JSON.stringify(result.pushUrls));

        await goBack();
        await waitFor(function () {
            return sessionDetailFetches[sessionDetailFetches.length - 1] === 'sess-2';
        }, 4000, 'back to sess-2');
        await waitFor(function () {
            return String((byId.chatTitle || {}).textContent || '') === '会话二';
        }, 4000, 'back render sess-2');
        result.backTitle = String((byId.chatTitle || {}).textContent || '');

        await goBack();
        await waitFor(function () {
            return sessionDetailFetches[sessionDetailFetches.length - 1] === 'sess-1';
        }, 4000, 'back to sess-1');
        await waitFor(function () {
            return String((byId.chatTitle || {}).textContent || '') === '会话一';
        }, 4000, 'back render sess-1');
        result.backTitle2 = String((byId.chatTitle || {}).textContent || '');

        assert(result.backTitle === '会话二', 'back must restore the previous session: ' + result.backTitle);
        assert(result.backTitle2 === '会话一', 'second back must restore the first session: ' + result.backTitle2);
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    if (scenario === 'resend-flush') {
        const input = documentStub.getElementById('inputField');

        // 断网发送：入队 + 输入框保留（既有设计：用户看得见还没发出去）
        ctx.navigator.onLine = false;
        input.value = '补发我';
        await ctx.sendMessage();
        assert(streamRequests.length === 0, 'offline send must not fire a request');
        assert(outboxPayload().length === 1, 'offline send must queue the message');

        // 恢复联网：补发成功
        ctx.navigator.onLine = true;
        await fireWindow('online', { type: 'online' });
        await waitFor(function () { return streamRequests.length === 1; }, 6000, 'flush');
        await sleep(300);
        result.inputAfterFlush = String(input.value || '');
        result.outboxAfterFlush = outboxPayload().length;
        assert(result.inputAfterFlush === '',
            'input must be cleared after the queued message is sent, got: ' + result.inputAfterFlush);
        assert(result.outboxAfterFlush === 0, 'queue must drain after a successful resend');

        // 再点发送：空输入不得产生第二条 user 行 / 第二次请求
        ctx.handleSendClick();
        await sleep(400);
        result.requestsAfterSecondClick = streamRequests.length;
        result.userRows = userRowCount();
        assert(result.requestsAfterSecondClick === 1,
            'clicking send again must not resend the already-persisted message: ' + result.requestsAfterSecondClick);
        assert(result.userRows === 1, 'user message row must not be duplicated: ' + result.userRows);

        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    throw new Error('unknown scenario: ' + scenario);
})().catch(function (err) {
    console.error(JSON.stringify({ scenario: scenario, ok: false, error: String(err && err.stack || err) }));
    process.exit(1);
});
