/* 假 DOM harness（U-2 / U-13 / N-1）
 *
 * 直接执行 templates/agent_chat.html 的内联聊天脚本，用本地桩替代
 * DOM / fetch / sessionStorage / navigator.onLine / history / location。
 * 无 jsdom、无网络、无真实浏览器。
 *
 * 场景（SCENARIO）：
 *   format-date      —— U-2：无时区时间串必须按 UTC 解析（TZ=Asia/Shanghai 下断言）
 *   deeplink         —— U-13：?session= 初始化选中 / 切换写 URL / popstate 恢复
 *   deeplink-missing —— U-13：?session= 指向不存在的会话 ⇒ 回退最新 + 提示
 *   offline          —— N-1：断网两条入队（持久化）→ 恢复后按序各发一次
 *   offline-timeout  —— N-1：超过 30s 未发出 ⇒ 标记失败但保留内容可重试
 *   reload           —— N-1：刷新后从 sessionStorage 恢复队列并自动补发
 *
 * 输出一行 JSON；失败时 process.exit(1)。
 */
'use strict';

const fs = require('fs');
const vm = require('vm');

const tplPath = process.env.TEMPLATE;
const modulePath = process.env.DURABLE_JS;
const scenario = process.env.SCENARIO || 'format-date';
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
        hidden: false,
        scrollTop: 0,
        scrollHeight: 0,
        clientHeight: 0,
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
        focus() {},
        scrollIntoView() {},
        closest() { return null; },
        querySelector(sel) {
            if (sel && sel.charAt(0) === '.') {
                const found = collectClass(el, sel.slice(1), []);
                return found.length ? found[0] : null;
            }
            return null;
        },
        querySelectorAll() { return []; }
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
        set(v) { el._html = String(v); if (v === '') { el.children.length = 0; el._text = ''; } }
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
const historyCalls = [];

function applyUrl(url) {
    if (!url) return;
    const mm = /^([^?#]*)(\?[^#]*)?(#.*)?$/.exec(String(url));
    if (!mm) return;
    locationObj.pathname = mm[1] || locationObj.pathname;
    locationObj.search = mm[2] || '';
    locationObj.hash = mm[3] || '';
}

const historyStub = {
    replaceState(state, title, url) {
        historyCalls.push({ state: state, title: title, url: url });
        applyUrl(url);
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
    addEventListener(t, fn) { (documentListeners[t] = documentListeners[t] || []).push(fn); },
    body: makeEl('body')
};

// ── storage（可预置，用于「刷新后恢复」）──────────────────────────────────────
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
        if (process.env.STREAM_FAIL === '1') {
            return Promise.reject(new TypeError('Failed to fetch'));
        }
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

// 可选：初始化时地址栏带 ?session=
if (process.env.LOCATION_SEARCH) locationObj.search = process.env.LOCATION_SEARCH;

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

function noticeText() {
    const el = byId.offlineNotice;
    return el ? String(el.textContent || '') : '';
}

function errorTexts() {
    return collectClass(byId.messagesContainer, 'error-message', []).map(function (el) {
        return String(el.textContent || '');
    });
}

(async function main() {
    const result = { scenario: scenario, ok: false };

    if (scenario === 'format-date') {
        // 服务端语义：无时区的 UTC。TZ=Asia/Shanghai（父测试设置）下必须解析成 UTC。
        const nowUtcNaive = new Date(Date.now()).toISOString().slice(0, 19);
        result.parseIso = ctx.parseServerTime('2026-01-01T16:30:00').toISOString();
        result.parseSpace = ctx.parseServerTime('2026-01-01 16:30:00').toISOString();
        result.parseZ = ctx.parseServerTime('2026-01-01T16:30:00Z').toISOString();
        result.parseOffset = ctx.parseServerTime('2026-01-02T00:30:00+08:00').toISOString();
        result.parseDateOnly = ctx.parseServerTime('2026-12-06').toISOString();
        result.justNow = ctx.formatDate(nowUtcNaive);
        result.localDay = ctx.formatDate('2026-01-01T16:30:00');
        result.localDayNaiveEq = ctx.formatDate('2026-01-01T16:30:00Z');
        result.badInput = String(ctx.parseServerTime('not-a-date'));
        assert(result.parseIso === '2026-01-01T16:30:00.000Z', 'naive UTC must parse as UTC: ' + result.parseIso);
        assert(result.parseSpace === '2026-01-01T16:30:00.000Z', 'space-separated must parse as UTC: ' + result.parseSpace);
        assert(result.parseZ === '2026-01-01T16:30:00.000Z', 'explicit Z must be respected');
        assert(result.parseOffset === '2026-01-01T16:30:00.000Z', 'offset must be respected');
        assert(result.justNow === '刚刚', 'a just-created session must show 刚刚, got: ' + result.justNow);
        assert(result.localDay === '2026/1/2', 'UTC 16:30 must show next local day in +08:00: ' + result.localDay);
        assert(result.badInput === 'null', 'invalid input must yield null: ' + result.badInput);
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    if (scenario === 'deeplink' || scenario === 'deeplink-missing') {
        assert(process.env.LOCATION_SEARCH, 'LOCATION_SEARCH is required');
        await bootDomContentLoaded();
        if (scenario === 'deeplink') {
            await waitFor(function () { return sessionDetailFetches.length > 0; }, 4000, 'deep link load');
        } else {
            await waitFor(function () { return sessionDetailFetches.length > 0; }, 4000, 'fallback load');
        }
        result.initSearch = locationObj.search;
        result.initHistory = historyCalls.map(function (c) { return c.url; });
        result.initTitle = String((byId.chatTitle || {}).textContent || '');
        result.initFetched = sessionDetailFetches.slice();
        result.initErrors = errorTexts();

        if (scenario === 'deeplink-missing') {
            assert(sessionDetailFetches.indexOf('sess-1') >= 0,
                'missing ?session= must fall back to the latest session: ' + JSON.stringify(sessionDetailFetches));
            assert(errorTexts().some(function (t) { return t.indexOf('未找到会话') >= 0; }),
                'missing ?session= must warn the user: ' + JSON.stringify(errorTexts()));
            result.ok = true;
            console.log(JSON.stringify(result));
            return;
        }

        // 初始化必须选中 URL 指定的会话（不是 sessions[0]）
        assert(sessionDetailFetches.indexOf('sess-2') >= 0,
            'deep link session must be opened: ' + JSON.stringify(sessionDetailFetches));
        assert(result.initTitle === '会话二', 'deep link must set the title: ' + result.initTitle);

        // 切换会话：URL 必须跟着变（replaceState，不新增历史项）
        await ctx.loadSession('sess-1');
        result.afterSwitchSearch = locationObj.search;
        result.afterSwitchTitle = String((byId.chatTitle || {}).textContent || '');
        result.historyCalls = historyCalls.map(function (c) { return c.url; });
        assert(locationObj.search.indexOf('session=sess-1') >= 0,
            'switching session must update the URL: ' + locationObj.search);

        // 后退/前进：popstate 必须按 URL 恢复会话
        const before = sessionDetailFetches.length;
        locationObj.search = '?session=sess-2';
        await fireWindow('popstate', { type: 'popstate' });
        await waitFor(function () { return sessionDetailFetches.length > before; }, 4000, 'popstate load');
        await waitFor(function () {
            return String((byId.chatTitle || {}).textContent || '') === '会话二';
        }, 4000, 'popstate render');
        result.afterPopStateFetched = sessionDetailFetches.slice();
        result.afterPopStateTitle = String((byId.chatTitle || {}).textContent || '');
        assert(sessionDetailFetches[sessionDetailFetches.length - 1] === 'sess-2',
            'popstate must restore the session from the URL: ' + JSON.stringify(sessionDetailFetches));
        assert(result.afterPopStateTitle === '会话二', 'popstate must render the restored session');
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    if (scenario === 'offline') {
        const input = documentStub.getElementById('inputField');

        // ① 断网发第一条：明确提示 + 入队 + 保留输入
        ctx.navigator.onLine = false;
        input.value = '离线一';
        await ctx.sendMessage();
        result.requestsAfterFirst = streamRequests.length;
        result.noticeAfterFirst = noticeText();
        result.inputAfterFirst = String(input.value || '');
        result.outboxAfterFirst = outboxPayload().map(function (t) { return t.content; });
        assert(streamRequests.length === 0, 'offline send must not fire a request');
        assert(result.noticeAfterFirst.indexOf('网络已断开，消息待发送') >= 0,
            'offline send must warn the user: ' + result.noticeAfterFirst);
        assert(result.inputAfterFirst === '离线一', 'offline send must keep the input: ' + result.inputAfterFirst);

        // ② 断网发第二条：队列必须是多槽（不能覆盖第一条）
        input.value = '离线二';
        await ctx.sendMessage();
        result.outboxAfterSecond = outboxPayload().map(function (t) { return t.content; });
        assert(result.outboxAfterSecond.length === 2,
            'offline queue must keep both messages: ' + JSON.stringify(result.outboxAfterSecond));
        assert(result.outboxAfterSecond[0] === '离线一' && result.outboxAfterSecond[1] === '离线二',
            'offline queue must keep the send order: ' + JSON.stringify(result.outboxAfterSecond));

        // ③ 同一内容重复点发送不重复入队（输入框被保留 ⇒ 连点不该变两条）
        await ctx.sendMessage();
        result.outboxAfterRepeat = outboxPayload().length;
        assert(result.outboxAfterRepeat === 2, 'duplicate content must not be queued twice');

        // ④ 恢复联网：按序各补发一次
        ctx.navigator.onLine = true;
        await fireWindow('online', { type: 'online' });
        await waitFor(function () { return streamRequests.length >= 2; }, 6000, 'offline flush');
        await sleep(150);
        result.flushedBodies = streamRequests.map(function (r) { return r.body.content; });
        result.flushedIds = streamRequests.map(function (r) { return r.body.client_request_id; });
        result.outboxAfterFlush = outboxPayload();
        result.noticeAfterFlush = noticeText();
        assert(streamRequests.length === 2,
            'each queued message must be sent exactly once: ' + JSON.stringify(result.flushedBodies));
        assert(result.flushedBodies[0] === '离线一' && result.flushedBodies[1] === '离线二',
            'queued messages must be sent in order: ' + JSON.stringify(result.flushedBodies));
        assert(result.flushedIds[0] !== result.flushedIds[1], 'each queued message needs its own client_request_id');
        assert(result.outboxAfterFlush.length === 0, 'queue must be empty after a successful flush');
        assert(result.noticeAfterFlush === '', 'offline notice must disappear after the queue drains');

        // ⑤ 再次触发 online 不重复补发（不重）
        await fireWindow('online', { type: 'online' });
        await sleep(200);
        result.requestsAfterSecondOnline = streamRequests.length;
        assert(streamRequests.length === 2, 'flushing twice must not resend anything');
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    if (scenario === 'offline-timeout') {
        // 队列里的消息已经「首次尝试」超过 30s 仍发不出去 ⇒ 标记失败 + 保留内容
        assert(process.env.PRELOAD_OUTBOX, 'PRELOAD_OUTBOX is required');
        await bootDomContentLoaded();
        await sleep(400);
        result.streamRequests = streamRequests.length;
        result.notice = noticeText();
        result.input = String((byId.inputField || {}).value || '');
        result.outbox = outboxPayload();
        assert(streamRequests.length === 0, 'a timed-out item must not be sent');
        assert(result.outbox.length === 1 && result.outbox[0].failed === true,
            'timed-out item must be marked failed but kept: ' + JSON.stringify(result.outbox));
        assert(result.outbox[0].content === '超时消息', 'timed-out item must keep its content');
        assert(result.notice.indexOf('超时') >= 0, 'notice must mention the timeout: ' + result.notice);
        assert(result.input === '超时消息', 'timed-out content must be restorable: ' + result.input);
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    if (scenario === 'reload') {
        // 刷新：内存丢了，sessionStorage 还在 ⇒ 初始化时应恢复并自动补发
        assert(process.env.PRELOAD_OUTBOX, 'PRELOAD_OUTBOX is required');
        await bootDomContentLoaded();
        await waitFor(function () { return streamRequests.length >= 2; }, 6000, 'reload flush');
        await sleep(150);
        result.seeded = JSON.parse(process.env.PRELOAD_OUTBOX).map(function (t) { return t.content; });
        result.sent = streamRequests.map(function (r) { return r.body.content; });
        result.ids = streamRequests.map(function (r) { return r.body.client_request_id; });
        result.outboxLeft = outboxPayload();
        assert(result.sent.length === 2, 'both restored messages must be sent: ' + JSON.stringify(result.sent));
        assert(result.sent[0] === result.seeded[0] && result.sent[1] === result.seeded[1],
            'restored messages must keep their order');
        assert(result.ids[0] !== result.ids[1], 'restored messages keep distinct ids');
        assert(result.outboxLeft.length === 0, 'restored queue must drain');
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    throw new Error('unknown scenario: ' + scenario);
})().catch(function (err) {
    console.error(JSON.stringify({ scenario: scenario, ok: false, error: String(err && err.stack || err) }));
    process.exit(1);
});
