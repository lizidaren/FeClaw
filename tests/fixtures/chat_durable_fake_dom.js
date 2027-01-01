/* 假 DOM harness：直接执行 templates/agent_chat.html 的内联聊天脚本，
 * 验证 sendMessage() 发给 /api/chat/stream 的请求体确实带 client_request_id，
 * 并验证「网络失败重试 / 刷新恢复」复用同一个 ID。
 *
 * 无 jsdom / 无网络：DOM、fetch、sessionStorage 都是本地桩。
 * 输出一行 JSON；失败时 process.exit(1)。
 */
'use strict';

const fs = require('fs');
const vm = require('vm');

const tplPath = process.env.TEMPLATE;
const modulePath = process.env.DURABLE_JS;
const scenario = process.env.SCENARIO || 'success';

const html = fs.readFileSync(tplPath, 'utf8');
const blockRe = /<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g;
let js = null;
let m;
while ((m = blockRe.exec(html))) {
    if (m[1].indexOf('async function sendMessage()') >= 0) { js = m[1]; break; }
}
if (!js) throw new Error('inline chat script not found');
js = js.replace(/\{\{\s*agent_hash\s*\}\}/g, 'testagent');
js = js.replace(/\{\{[\s\S]*?\}\}/g, 'null');
js = js.replace(/\{[\s\S]*?%\}/g, '');

function hasClass(el, cls) {
    return String(el.className || '').split(/\s+/).indexOf(cls) >= 0;
}

function findClass(root, cls) {
    for (const child of (root.children || [])) {
        if (hasClass(child, cls)) return child;
        const nested = findClass(child, cls);
        if (nested) return nested;
    }
    return null;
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
            for (const root of [byId.messagesContainer, document.body]) {
                const i = (root.children || []).indexOf(el);
                if (i >= 0) { root.children.splice(i, 1); return; }
            }
        },
        removeChild(c) { const i = el.children.indexOf(c); if (i >= 0) el.children.splice(i, 1); },
        addEventListener(t, fn) { (el._listeners[t] = el._listeners[t] || []).push(fn); },
        setAttribute(k, v) { el._attrs[k] = v; },
        getAttribute(k) { return Object.prototype.hasOwnProperty.call(el._attrs, k) ? el._attrs[k] : null; },
        focus() {},
        scrollIntoView() {},
        closest() { return null; },
        querySelector(sel) {
            if (sel && sel.charAt(0) === '.') return findClass(el, sel.slice(1));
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
        set(v) {
            el._html = String(v);
            // 真实浏览器里 innerHTML 赋值后 textContent 是去掉标签的文本：
            // 「重新生成」按正文回查原始 ID 依赖这个语义。
            el._text = String(v).replace(/<[^>]*>/g, '');
            if (v === '') { el.children.length = 0; el._text = ''; }
        }
    });
    return el;
}

const byId = {};
const document = {
    getElementById(id) { if (!byId[id]) byId[id] = makeEl('div'); return byId[id]; },
    createElement(tag) { return makeEl(tag); },
    querySelector() { return null; },
    querySelectorAll(sel) {
        // 只实现模板用到的子集：`.cls` / `.cls.cls` / `.cls:not(.other)`
        // 以及 `#messagesContainer .message.user`（不是通用选择器引擎）
        const raw = String(sel || '').trim();
        const descendant = /^#([A-Za-z0-9_-]+)\s+(.+)$/.exec(raw);
        const root = descendant ? document.getElementById(descendant[1])
            : document.getElementById('messagesContainer');
        const rest = descendant ? descendant[2] : raw;
        const m = /^((?:\.[A-Za-z0-9_-]+)+)(?::not\(\.([A-Za-z0-9_-]+)\))?$/.exec(rest);
        if (!m) return [];
        const classes = m[1].slice(1).split('.');
        const out = [];
        (function walk(el) {
            for (const child of (el.children || [])) {
                const hit = classes.every(function (c) { return hasClass(child, c); });
                if (hit && !(m[2] && hasClass(child, m[2]))) out.push(child);
                walk(child);
            }
        })(root);
        return out;
    },
    addEventListener() {},
    body: makeEl('body')
};

const store = {};
const fakeStorage = {
    getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v) { store[k] = String(v); },
    removeItem(k) { delete store[k]; }
};
global.sessionStorage = fakeStorage;

const durable = require(modulePath);

const streamRequests = [];
const regenObservations = [];
function sseResponse(events) {
    const text = events.map(function (e) {
        return 'event: ' + e.type + '\ndata: ' + JSON.stringify(e.data) + '\n\n';
    }).join('');
    const bytes = new TextEncoder().encode(text);
    let sent = false;
    return {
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
    };
}

function okJson(obj) {
    return Promise.resolve({ ok: true, status: 200, json: function () { return Promise.resolve(obj); } });
}

function fakeFetch(url, init) {
    if (String(url).indexOf('/api/chat/sessions') === 0) return okJson([]);
    if (String(url) === '/api/chat/stream') {
        const body = JSON.parse(init.body);
        streamRequests.push({ url: url, body: body, headers: init.headers });
        if (scenario === 'retry' && streamRequests.length === 1) {
            return Promise.reject(new TypeError('Failed to fetch'));
        }
        if (scenario === 'recovery' || scenario === 'unfinished') {
            return Promise.reject(new TypeError('Failed to fetch'));
        }
        // U-4：真实服务端首轮会先发「🤔 正在准备...」「💬 准备生成回答...」两条
        // pipeline 事件，随后才是 token / done（E2E 实测的残留现场）。
        if (scenario === 'pipeline') {
            return Promise.resolve(sseResponse([
                { type: 'accepted', data: { run_id: 'run-pipe1234', session_id: 'sess-1', state: 'running', client_request_id: body.client_request_id } },
                { type: 'pipeline', data: { content: '🤔 正在准备...' } },
                { type: 'pipeline', data: { content: '💬 准备生成回答...' } },
                { type: 'token', data: { content: '收到' } },
                { type: 'done', data: { session_id: 'sess-1', run_id: 'run-pipe1234', outcome: 'succeeded', history_persisted: true, usage: {} } }
            ]));
        }
        // 真正的「重新生成」：带 regenerate=true 的新一轮请求由服务端重新调用
        // 模型（新 run），流式返回新的回答（不再是旧 run 的终态快照）。
        if (body.regenerate === true) {
            // 记录点击 regenerate 时（新气泡已 append、旧气泡尚未移除）的 DOM 状态
            const _allMsgs = collectClass(byId.messagesContainer, 'message', []);
            regenObservations.push({
                assistantCount: _allMsgs.filter(function (el) { return hasClass(el, 'assistant'); }).length,
                assistantHtml: _allMsgs.filter(function (el) { return hasClass(el, 'assistant'); })
                    .map(function (el) { return String(el.innerHTML || ''); })
            });
            if (scenario === 'regenerate-fail' || scenario === 'trailing-user-fail') {
                return Promise.resolve(sseResponse([
                    { type: 'accepted', data: { run_id: 'run-regenfail', session_id: 'sess-1', state: 'running', client_request_id: body.client_request_id } },
                    { type: 'token', data: { content: '半截' } },
                    { type: 'error', data: { code: 'LLM_ERROR', message: '模型调用失败', outcome: 'failed', error_code: 'llm_error', retryable: true, history_persisted: false } },
                    { type: 'done', data: { session_id: 'sess-1', run_id: 'run-regenfail', outcome: 'failed', error_code: 'llm_error', retryable: true, history_persisted: false, usage: {} } }
                ]));
            }
            return Promise.resolve(sseResponse([
                { type: 'accepted', data: { run_id: 'run-regen9876', session_id: 'sess-1', state: 'running', client_request_id: body.client_request_id } },
                { type: 'token', data: { content: '重新' } },
                { type: 'token', data: { content: '生成' } },
                { type: 'done', data: { session_id: 'sess-1', run_id: 'run-regen9876', outcome: 'succeeded', history_persisted: true, usage: {} } }
            ]));
        }
        // 首次发送（regenerate 场景的普通轮）
        if (scenario === 'regenerate' && streamRequests.length === 1) {
            return Promise.resolve(sseResponse([
                { type: 'accepted', data: { run_id: 'run-abc12345', session_id: 'sess-1', state: 'running', client_request_id: body.client_request_id } },
                { type: 'token', data: { content: '你' } },
                { type: 'token', data: { content: '好' } },
                { type: 'done', data: { session_id: 'sess-1', run_id: 'run-abc12345', outcome: 'succeeded', history_persisted: true, usage: {} } }
            ]));
        }
        return Promise.resolve(sseResponse([
            { type: 'accepted', data: { run_id: 'run-abc12345', session_id: 'sess-1', state: 'running', client_request_id: body.client_request_id } },
            { type: 'pipeline', data: { content: '🔍 正在网络搜索: 测试查询...' } },
            { type: 'search_progress', data: { query: '测试查询', content: '片段一' } },
            { type: 'search_progress', data: { query: '测试查询', content: '片段二' } },
            { type: 'pipeline', data: { content: '✅ 搜索完成 (2条结果)', query: '测试查询', result_preview: '命中内容', done: true } },
            { type: 'token', data: { content: '你' } },
            { type: 'token', data: { content: '好' } },
            { type: 'done', data: { session_id: 'sess-1', run_id: 'run-abc12345', outcome: 'succeeded', history_persisted: true, usage: {} } }
        ]));
    }
    return Promise.reject(new Error('unexpected fetch: ' + url));
}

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
    location: { protocol: 'http:', host: 'agent.example' },
    innerWidth: 1280,
    navigator: { clipboard: null },
    sessionStorage: fakeStorage,
    fetch: fakeFetch,
    confirm: function () { return true; },
    alert: function () {},
    WebSocket: function () { throw new Error('WebSocket must not be used on the durable SSE path'); }
};
ctx.window = ctx;
ctx.globalThis = ctx;
ctx.self = ctx;
ctx.addEventListener = function () {};
ctx.removeEventListener = function () {};
ctx.window.ChatDurableRun = durable;
ctx.ChatDurableRun = durable;
vm.createContext(ctx);
vm.runInContext(js, ctx, { filename: 'agent_chat_inline.js' });

function assert(cond, msg) {
    if (!cond) throw new Error(msg);
}

(async function main() {
    const result = { scenario: scenario, ok: false, requests: streamRequests.length };
    if (scenario === 'recovery') {
        byId.inputField.value = '恢复我';
        await ctx.sendMessage();
        const pendingRaw = store['feclaw_pending_turn_v1:testagent'];
        assert(pendingRaw, 'pending turn should survive a failed stream');
        const pending = JSON.parse(pendingRaw);
        assert(streamRequests.length === 3, 'expected 3 attempts, got ' + streamRequests.length);
        const ids = streamRequests.map(r => r.body.client_request_id);
        assert(ids.every(id => id === ids[0]), 'retries must reuse one client_request_id: ' + ids.join(','));
        assert(pending.client_request_id === ids[0], 'persisted id must equal sent id');

        // 模拟刷新：内存 DOM 丢弃，sessionStorage 保留 → recoverPendingTurn 重放同一 ID
        const firstId = ids[0];
        streamRequests.length = 0;
        const recovered = await ctx.recoverPendingTurn();
        assert(recovered === true, 'recoverPendingTurn should pick up the pending turn');
        assert(streamRequests.length >= 1, 'recovery must replay the turn');
        assert(streamRequests[0].body.client_request_id === firstId,
            'recovery must reuse the same client_request_id');
        result.sentId = firstId;
        result.recoveredId = streamRequests[0].body.client_request_id;
        result.pendingAttempts = pending.attempts;
        result.requests = streamRequests.length;
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    // U-4：终态（done）时必须清掉所有未完成的流水线步骤
    if (scenario === 'pipeline') {
        byId.inputField.value = '你好';
        await ctx.sendMessage();
        const steps = collectClass(byId.messagesContainer, 'pipeline-step', []);
        const statuses = collectClass(byId.messagesContainer, 'delivery-status', []);
        result.pipelineStepsAtDone = steps.map(function (s) { return String(s.textContent || ''); });
        result.deliveryStatus = statuses.length ? String(statuses[0].textContent || '') : '';
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    // N-5：点一次「重新生成」必须复用原 client_request_id，且不新增 user 气泡
    if (scenario === 'regenerate') {
        byId.inputField.value = '你好';
        await ctx.sendMessage();
        function messageEls() { return collectClass(byId.messagesContainer, 'message', []); }
        function roleEls(role) {
            return messageEls().filter(function (el) { return hasClass(el, role); });
        }
        result.firstId = streamRequests[0].body.client_request_id;
        result.firstBody = streamRequests[0].body;
        result.userBubblesBefore = roleEls('user').length;
        result.assistantBubblesBefore = roleEls('assistant').length;
        const requestsBefore = streamRequests.length;
        await ctx.regenerateLast();
        result.regenerateRequests = streamRequests.length - requestsBefore;
        result.regenerateBody = streamRequests.length > requestsBefore
            ? streamRequests[streamRequests.length - 1].body : null;
        result.userBubblesAfter = roleEls('user').length;
        result.assistantBubblesAfter = roleEls('assistant').length;
        const assistants = roleEls('assistant');
        result.lastAssistantHtml = assistants.length
            ? String(assistants[assistants.length - 1].innerHTML || '') : '';
        result.regenObservation = regenObservations.length ? regenObservations[0] : null;
        result.pipelineStepsAfter = collectClass(byId.messagesContainer, 'pipeline-step', []).length;
        const statuses = collectClass(byId.messagesContainer, 'delivery-status', []);
        result.deliveryStatus = statuses.length ? String(statuses[0].textContent || '') : '';
        result.pendingTurn = store['feclaw_pending_turn_v1:testagent'] || null;
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    // 重新生成失败：旧答案保留、新的失败气泡移除、showError 提示、可再次重试
    if (scenario === 'regenerate-fail') {
        byId.inputField.value = '你好';
        await ctx.sendMessage();
        function messageEls() { return collectClass(byId.messagesContainer, 'message', []); }
        function roleEls(role) {
            return messageEls().filter(function (el) { return hasClass(el, role); });
        }
        result.assistantBubblesBefore = roleEls('assistant').length;
        result.userBubblesBefore = roleEls('user').length;
        const oldAssistant = roleEls('assistant')[0];
        result.oldAssistantHtmlBefore = oldAssistant ? String(oldAssistant.innerHTML || '') : '';
        const requestsBefore = streamRequests.length;
        await ctx.regenerateLast();
        result.regenerateRequests = streamRequests.length - requestsBefore;
        result.regenObservation = regenObservations.length ? regenObservations[0] : null;
        result.assistantBubblesAfter = roleEls('assistant').length;
        result.userBubblesAfter = roleEls('user').length;
        const assistants = roleEls('assistant');
        result.lastAssistantHtml = assistants.length
            ? String(assistants[assistants.length - 1].innerHTML || '') : '';
        result.errorTexts = collectClass(byId.messagesContainer, 'error-message', []).map(function (el) {
            return String(el.textContent || '');
        });
        // 失败后用户仍可再点一次重新生成
        await ctx.regenerateLast();
        result.regenerateRequestsAfterRetry = streamRequests.length - requestsBefore;
        result.assistantBubblesAfterRetry = roleEls('assistant').length;
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    // 最后一条是 user（无 assistant 回复）：出现「重新生成回答」入口，点击可恢复生成
    if (scenario === 'trailing-user') {
        const container = byId.messagesContainer;
        const userEl = document.createElement('div');
        userEl.className = 'message user';
        userEl.dataset.content = '历史消息';
        userEl.textContent = '历史消息';
        container.appendChild(userEl);
        ctx._ensureLastUserRegenerateAffordance(container);
        function affordanceBtns() {
            return collectClass(container, 'msg-action-btn', []).filter(function (b) {
                return /重新生成回答/.test(String(b.textContent || ''));
            });
        }
        result.affordanceCount = affordanceBtns().length;
        // 幂等：重复调用不重复添加
        ctx._ensureLastUserRegenerateAffordance(container);
        result.affordanceCountAfterRepeat = affordanceBtns().length;
        result.affordanceText = affordanceBtns().length ? String(affordanceBtns()[0].textContent || '') : '';
        // 点击入口 → 调用 regenerateLast 发起真实新一轮
        const btn = affordanceBtns()[0];
        const requestsBefore = streamRequests.length;
        result.clickHandler = !!(btn && btn._listeners && btn._listeners.click && btn._listeners.click[0]);
        if (btn) await btn._listeners.click[0]();
        result.regenerateRequests = streamRequests.length - requestsBefore;
        result.userBubblesAfter = collectClass(container, 'message', []).filter(function (el) {
            return hasClass(el, 'user');
        }).length;
        const assistants = collectClass(container, 'message', []).filter(function (el) {
            return hasClass(el, 'assistant');
        });
        result.assistantBubblesAfter = assistants.length;
        result.lastAssistantHtml = assistants.length
            ? String(assistants[assistants.length - 1].innerHTML || '') : '';
        result.affordanceCountAfterSuccess = affordanceBtns().length;
        // 已有 assistant 回复时不再出现 user 侧入口
        ctx._ensureLastUserRegenerateAffordance(container);
        result.affordanceCountWithAssistant = affordanceBtns().length;
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    // 最后一条是 user，点重新生成但失败：新失败气泡移除、user 侧入口恢复、可再次点击
    if (scenario === 'trailing-user-fail') {
        const container = byId.messagesContainer;
        const userEl = document.createElement('div');
        userEl.className = 'message user';
        userEl.dataset.content = '历史消息';
        userEl.textContent = '历史消息';
        container.appendChild(userEl);
        function affordanceBtns() {
            return collectClass(container, 'msg-action-btn', []).filter(function (b) {
                return /重新生成回答/.test(String(b.textContent || ''));
            });
        }
        const requestsBefore = streamRequests.length;
        await ctx.regenerateLast();
        result.regenerateRequests = streamRequests.length - requestsBefore;
        result.regenObservation = regenObservations.length ? regenObservations[0] : null;
        result.assistantBubblesAfter = collectClass(container, 'message', []).filter(function (el) {
            return hasClass(el, 'assistant');
        }).length;
        result.userBubblesAfter = collectClass(container, 'message', []).filter(function (el) {
            return hasClass(el, 'user');
        }).length;
        result.affordanceCountAfterFail = affordanceBtns().length;
        result.affordanceText = affordanceBtns().length ? String(affordanceBtns()[0].textContent || '') : '';
        result.errorTexts = collectClass(container, 'error-message', []).map(function (el) {
            return String(el.textContent || '');
        });
        // 失败后入口可再次点击重试
        const btn = affordanceBtns()[0];
        if (btn) await btn._listeners.click[0]();
        result.regenerateRequestsAfterRetry = streamRequests.length - requestsBefore;
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    // N-5 反向：历史消息没有原始意图 ID（别人发的 / 本机索引已清）时，
    // 必须「明确拒绝」而不是换新 ID 重发（那会把同一句 user 再写一遍）
    if (scenario === 'regenerate-unknown') {
        const container = byId.messagesContainer;
        const userEl = document.createElement('div');
        userEl.className = 'message user';
        userEl.textContent = '历史消息';
        container.appendChild(userEl);
        const asstEl = document.createElement('div');
        asstEl.className = 'message assistant';
        asstEl.textContent = '历史回答';
        container.appendChild(asstEl);
        const requestsBefore = streamRequests.length;
        await ctx.regenerateLast();
        result.regenerateRequests = streamRequests.length - requestsBefore;
        result.regenerateBody = streamRequests.length > requestsBefore
            ? streamRequests[streamRequests.length - 1].body : null;
        function messageEls() { return collectClass(container, 'message', []); }
        result.userBubblesAfter = messageEls().filter(function (el) { return hasClass(el, 'user'); }).length;
        result.assistantBubblesAfter = messageEls().filter(function (el) { return hasClass(el, 'assistant'); }).length;
        result.errorTexts = collectClass(container, 'error-message', []).map(function (el) {
            return String(el.textContent || '');
        });
        result.ok = true;
        console.log(JSON.stringify(result));
        return;
    }

    byId.inputField.value = '你好';
    await ctx.sendMessage();

    const bodies = streamRequests.map(r => r.body);
    assert(bodies.length >= 1, 'no request captured');
    const body = bodies[0];
    assert(typeof body.client_request_id === 'string' && body.client_request_id.length > 0,
        'POST /api/chat/stream body must carry client_request_id');
    assert(/^[A-Za-z0-9_.:-]{1,64}$/.test(body.client_request_id),
        'client_request_id must satisfy backend regex: ' + body.client_request_id);
    assert(body.channel === 'web' && body.agent_hash === 'testagent', 'channel/agent_hash mismatch');
    result.client_request_id = body.client_request_id;
    result.bodyKeys = Object.keys(body).sort();

    if (scenario === 'retry') {
        assert(bodies.length === 2, 'expected 2 attempts after one network failure, got ' + bodies.length);
        assert(bodies[0].client_request_id === bodies[1].client_request_id,
            'retry must reuse the same client_request_id');
        assert(JSON.parse(store['feclaw_pending_turn_v1:testagent'] || '{}').client_request_id === undefined,
            'pending turn must be cleared after terminal DONE');
        result.retryIds = bodies.map(b => b.client_request_id);
    } else {
        const statuses = collectClass(byId.messagesContainer, 'delivery-status', []);
        assert(statuses.length === 1, 'expected one delivery status, got ' + statuses.length);
        const st = statuses[0];
        assert(/✓ 已保存/.test(st.textContent), 'status must say 已保存: ' + st.textContent);
        assert(st.dataset.runId === 'run-abc12345', 'status must expose run_id');
        assert(st.dataset.outcome === 'succeeded', 'status must expose outcome');
        assert(st.dataset.historyPersisted === 'true', 'status must expose history_persisted');
        assert(st.textContent.indexOf('run-abc1') >= 0, 'status text must show run id');
        assert(!store['feclaw_pending_turn_v1:testagent'], 'pending turn must be cleared after DONE');
        // 流水线/搜索进度仍要渲染（换传输不能丢掉既有呈现）：开始→完成合并为一个 step
        const steps = collectClass(byId.messagesContainer, 'pipeline-step', []);
        assert(steps.length === 1, 'pipeline start/done must merge into one step, got ' + steps.length);
        assert(steps[0].classList.contains('done'), 'final pipeline step must be done');
        assert(steps[0].dataset.query === '测试查询', 'search step must keep query');
        assert(/^搜索完成/.test(String(steps[0].textContent || '').trim()), 'search step text: ' + steps[0].textContent);
        result.pipelineSteps = steps.map(s => ({ text: s.textContent, query: s.dataset.query, done: s.classList.contains('done') }));
        result.statusText = st.textContent;
        result.statusDataset = { runId: st.dataset.runId, outcome: st.dataset.outcome, historyPersisted: st.dataset.historyPersisted };
    }
    result.requests = streamRequests.length;
    result.ok = true;
    console.log(JSON.stringify(result));
})().catch(function (err) {
    console.error(JSON.stringify({ scenario: scenario, ok: false, error: String(err && err.stack || err) }));
    process.exit(1);
});
