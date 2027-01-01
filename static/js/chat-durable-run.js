/**
 * 持久 run 客户端（P0：Web UI 不再在断线时丢掉这一轮）
 *
 * 背景：`POST /api/chat/stream` 只有带上稳定的 `client_request_id` 才会走
 * R5b 幂等接受 / R5c Runner。旧前端不带该字段 ⇒ 每次发消息都是「旧生成器
 * 路径」，SSE 一断就取消，重试会重复执行。
 *
 * 本文件只做三件与 DOM 无关的事（可在 node 里直接单测）：
 *   1. 生成每轮唯一的 `client_request_id`（合法字符 `[A-Za-z0-9_.:-]`，≤64）；
 *   2. 把「这一轮」持久化到 sessionStorage（刷新后仍在，按 agent 隔离）；
 *   3. 由同一个 turn 构造请求体 —— **重试/重连必须复用它，绝不换 ID**。
 *
 * 设计约束：
 *   - 不依赖框架、不读写 DOM、不发请求；
 *   - storage 可注入（node 测试用内存实现）；
 *   - 读取时用后端同款正则再校验一次，坏数据直接丢弃而不是把 422 送给服务端。
 */
(function (root, factory) {
    'use strict';
    var api = factory();
    if (typeof module === 'object' && module.exports) module.exports = api;
    if (root) root.ChatDurableRun = api;
})(typeof window !== 'undefined' ? window : null, function () {
    'use strict';

    // 与 routers/feclaw_chat.py::_CLIENT_REQUEST_ID_RE 保持一致
    var ID_RE = /^[A-Za-z0-9_.:-]{1,64}$/;
    var STORAGE_KEY = 'feclaw_pending_turn_v1';
    // 超过 30 分钟的待恢复轮次不再自动重放（避免刷新很久后重放旧消息）
    var MAX_AGE_MS = 30 * 60 * 1000;
    // 未完成回答的本地草稿上限（约 100K 字符，远离 sessionStorage 配额）
    var MAX_PARTIAL_CHARS = 100000;

    function _now(now) {
        return (typeof now === 'number') ? now : Date.now();
    }

    function _defaultStorage() {
        try {
            if (typeof sessionStorage !== 'undefined') return sessionStorage;
        } catch (e) { /* 隐私模式 / 禁用 storage */ }
        return null;
    }

    /** RFC4122 v4（crypto 不可用时退回 Math.random，仍满足唯一性需求）。 */
    function newUuid() {
        try {
            if (typeof crypto !== 'undefined' && crypto) {
                if (typeof crypto.randomUUID === 'function') return crypto.randomUUID();
                if (typeof crypto.getRandomValues === 'function') {
                    var bytes = new Uint8Array(16);
                    crypto.getRandomValues(bytes);
                    bytes[6] = (bytes[6] & 0x0f) | 0x40;
                    bytes[8] = (bytes[8] & 0x3f) | 0x80;
                    var hex = [];
                    for (var i = 0; i < 16; i++) {
                        hex.push((bytes[i] + 0x100).toString(16).slice(1));
                    }
                    return hex.slice(0, 4).join('') + '-' + hex.slice(4, 6).join('') +
                        '-' + hex.slice(6, 8).join('') + '-' +
                        hex.slice(8, 10).join('') + '-' + hex.slice(10, 16).join('');
                }
            }
        } catch (e) { /* 落到下面 */ }
        return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
            var r = Math.floor(Math.random() * 16);
            var v = (c === 'x') ? r : ((r & 0x3) | 0x8);
            return v.toString(16);
        });
    }

    /**
     * 每轮唯一 ID：`web-<agent8>-<base36 时间>-<uuid>`（通常 58 字符，≤64）。
     * agent 前缀只用于人眼排障，幂等键仍是整串。
     */
    function newClientRequestId(agentHash, now) {
        var hash = String(agentHash || 'agent').toLowerCase()
            .replace(/[^a-z0-9]/g, '').slice(0, 8) || 'agent';
        var ts = _now(now).toString(36);
        var id = 'web-' + hash + '-' + ts + '-' + newUuid();
        if (id.length > 64) id = id.slice(0, 64);
        return id;
    }

    function storageKey(agentHash) {
        return STORAGE_KEY + ':' + String(agentHash || '');
    }

    function _basename(path) {
        var s = String(path || '');
        var i = Math.max(s.lastIndexOf('/'), s.lastIndexOf('\\'));
        return i >= 0 ? s.slice(i + 1) : s;
    }

    /** 归一化多附件字段（同时兼容旧 turn 里的单槽 image_url/file_path）。 */
    function _normalizeTurnImages(turn) {
        var out = [];
        if (turn && Array.isArray(turn.images)) {
            turn.images.forEach(function (u) {
                if (typeof u === 'string' && u) out.push(u);
            });
        } else if (turn && turn.image_url) {
            out.push(String(turn.image_url));
        }
        return out;
    }

    function _normalizeTurnFiles(turn) {
        var out = [];
        if (turn && Array.isArray(turn.files)) {
            turn.files.forEach(function (f) {
                if (typeof f === 'string' && f) {
                    out.push({ path: f, name: _basename(f) });
                } else if (f && typeof f === 'object' && f.path) {
                    out.push({
                        path: String(f.path),
                        name: f.name ? String(f.name) : _basename(f.path)
                    });
                }
            });
        } else if (turn && turn.file_path) {
            out.push({
                path: String(turn.file_path),
                name: turn.file_name ? String(turn.file_name) : _basename(turn.file_path)
            });
        }
        return out;
    }

    /** 开一轮新的「意图」：ID 只在这里生成一次。 */
    function begin(opts, now) {
        opts = opts || {};
        var at = _now(now);
        var images = Array.isArray(opts.images)
            ? opts.images.filter(function (u) { return typeof u === 'string' && u; })
            : (opts.imageUrl ? [opts.imageUrl] : []);
        var files = _normalizeTurnFiles({
            files: opts.files,
            file_path: !Array.isArray(opts.files) ? opts.filePath : null,
            file_name: opts.fileName || null
        });
        var turn = {
            v: 1,
            client_request_id: newClientRequestId(opts.agentHash, at),
            agent_hash: String(opts.agentHash || ''),
            session_id: opts.sessionId || null,
            content: String(opts.content || ''),
            images: images,
            files: files,
            // 'sse' 才有持久 run；'ws' 的 run 由后端决定（当前 WS 端点未接 accept）
            transport: opts.transport || 'sse',
            run_id: null,
            partial: '',
            attempts: 0,
            created_at: at
        };
        // WebChat 模型/思考强度快照（本轮原子生效；重试/恢复复用同一值）
        if (opts.model) turn.model = String(opts.model);
        var effort = opts.reasoningEffort || opts.reasoning_effort;
        if (effort) turn.reasoning_effort = String(effort);
        // 「重新生成」轮：新 client_request_id + regenerate=true（后端复用会话里
        // 最后一条 user 消息，删除其后旧 assistant 并重新调用模型）。
        if (opts.regenerate === true) turn.regenerate = true;
        return turn;
    }

    /** 同一 turn → 同一请求体（字段与 ChatRequest 对齐，extra="forbid"）。 */
    function buildRequestPayload(turn, agentHash) {
        if (!turn || !ID_RE.test(String(turn.client_request_id || ''))) {
            throw new Error('client_request_id 缺失或格式非法');
        }
        var payload = {
            content: turn.content || '',
            session_id: turn.session_id || null,
            channel: 'web',
            agent_hash: agentHash || turn.agent_hash || '',
            client_request_id: turn.client_request_id
        };
        // 旧形状 turn（部署前留在 storage 里的 pending turn，没有 images/files 属性）
        // 继续按旧单槽字段发，保证重放时后端指纹一致（幂等重连而不是 409）。
        var hasMultiShape = ('images' in turn) || ('files' in turn);
        if (hasMultiShape) {
            payload.images = _normalizeTurnImages(turn);
            payload.files = _normalizeTurnFiles(turn);
        } else {
            payload.image_url = turn.image_url || null;
            payload.file_path = turn.file_path || null;
            payload.file_name = turn.file_name || null;
        }
        // 仅在显式设置过时附加（旧客户端/旧 turn 的请求体形状不变）
        if (typeof turn.model === 'string' && turn.model) {
            payload.model = turn.model;
        }
        if (typeof turn.reasoning_effort === 'string' && turn.reasoning_effort) {
            payload.reasoning_effort = turn.reasoning_effort;
        }
        // 对齐 ChatRequest.regenerate（仅重新生成轮附加；普通轮 payload 形状不变）
        if (turn.regenerate === true) {
            payload.regenerate = true;
        }
        return payload;
    }

    function save(turn, storage) {
        var s = storage || _defaultStorage();
        if (!s || !turn || !ID_RE.test(String(turn.client_request_id || ''))) return false;
        try {
            var copy = {};
            for (var k in turn) {
                if (Object.prototype.hasOwnProperty.call(turn, k)) copy[k] = turn[k];
            }
            if (typeof copy.partial === 'string' && copy.partial.length > MAX_PARTIAL_CHARS) {
                copy.partial = copy.partial.slice(-MAX_PARTIAL_CHARS);
            }
            s.setItem(storageKey(turn.agent_hash), JSON.stringify(copy));
            return true;
        } catch (e) {
            // 配额/序列化失败不能让发送流程失败：本轮只是失去刷新恢复能力
            return false;
        }
    }

    function load(agentHash, storage) {
        var s = storage || _defaultStorage();
        if (!s) return null;
        try {
            var raw = s.getItem(storageKey(agentHash));
            if (!raw) return null;
            var turn = JSON.parse(raw);
            if (!turn || !ID_RE.test(String(turn.client_request_id || ''))) return null;
            return turn;
        } catch (e) {
            return null;
        }
    }

    function clear(agentHash, storage) {
        var s = storage || _defaultStorage();
        if (!s) return false;
        try {
            s.removeItem(storageKey(agentHash));
            return true;
        } catch (e) {
            return false;
        }
    }

    function isFresh(turn, now) {
        if (!turn) return false;
        var created = (typeof turn.created_at === 'number') ? turn.created_at : 0;
        if (created <= 0) return false;
        var age = _now(now) - created;
        return age >= 0 && age <= MAX_AGE_MS;
    }

    /** 只有 SSE 轮次能在刷新后安全重放（WS 端点当前不建 run，重放会双跑）。 */
    function isRecoverable(turn, now) {
        return !!turn &&
            turn.transport === 'sse' &&
            ID_RE.test(String(turn.client_request_id || '')) &&
            isFresh(turn, now);
    }

    function updatePartial(turn, text) {
        if (!turn) return turn;
        turn.partial = String(text == null ? '' : text).slice(-MAX_PARTIAL_CHARS);
        return turn;
    }

    // ── 「重新生成」支持 ──────────────────────────────────────────────
    // 后端已有真正的 regenerate 语义：新 client_request_id + regenerate=true，
    // 复用会话最后一条 user 消息、删除其后旧 assistant 并重新调用模型。
    // 这里保留本机轮次索引（会话 + 正文指纹 → 原 ID）供 UI 恢复/展示用途。
    var TURN_INDEX_KEY = 'feclaw_turn_index_v1';
    var MAX_INDEXED_TURNS = 40;

    /** FNV-1a 32bit：只存正文指纹（不把用户正文写进存储）。 */
    function hashText(text) {
        var s = String(text == null ? '' : text);
        var h = 0x811c9dc5;
        for (var i = 0; i < s.length; i++) {
            h ^= s.charCodeAt(i);
            h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) >>> 0;
        }
        return (h >>> 0).toString(36);
    }

    function turnIndexKey(agentHash) {
        return TURN_INDEX_KEY + ':' + String(agentHash || '');
    }

    function _readTurnIndex(agentHash, storage) {
        var s = storage || _defaultStorage();
        if (!s) return [];
        try {
            var raw = s.getItem(turnIndexKey(agentHash));
            if (!raw) return [];
            var parsed = JSON.parse(raw);
            return Array.isArray(parsed) ? parsed : [];
        } catch (e) {
            return [];
        }
    }

    /**
     * 记下「本机发出过的一轮」：会话 + 正文指纹 → client_request_id。
     * 不存正文、不存附件；仅用于本机轮次/意图回溯。
     */
    function rememberTurnId(agentHash, sessionId, content, clientRequestId, storage) {
        var id = String(clientRequestId || '');
        if (!ID_RE.test(id)) return false;
        var s = storage || _defaultStorage();
        if (!s) return false;
        try {
            var kept = _readTurnIndex(agentHash, s).filter(function (it) {
                return it && it.id !== id;
            });
            kept.push({
                sid: sessionId || null,
                h: hashText(content),
                id: id,
                at: Date.now()
            });
            if (kept.length > MAX_INDEXED_TURNS) kept = kept.slice(kept.length - MAX_INDEXED_TURNS);
            s.setItem(turnIndexKey(agentHash), JSON.stringify(kept));
            return true;
        } catch (e) {
            return false;   // 配额/隐私模式：只是失去本机轮次索引，不影响发送
        }
    }

    /** 同会话 + 同正文 → 原客户端的 client_request_id（找不到返回 null）。 */
    function findTurnId(agentHash, sessionId, content, storage) {
        var h = hashText(content);
        var arr = _readTurnIndex(agentHash, storage);
        for (var i = arr.length - 1; i >= 0; i--) {
            var it = arr[i];
            if (!it || it.h !== h) continue;
            if ((it.sid || null) !== (sessionId || null)) continue;
            if (!ID_RE.test(String(it.id || ''))) continue;
            return it.id;
        }
        return null;
    }

    /**
     * 用**已有的** client_request_id 构造一轮（幂等重放）。
     * 注意：当前「重新生成」不再走这里——后端已有 regenerate 语义，
     * 重新生成必须用 begin({regenerate:true}) 生成新 ID。
     */
    function reuse(clientRequestId, opts, now) {
        opts = opts || {};
        var id = String(clientRequestId || '');
        if (!ID_RE.test(id)) throw new Error('client_request_id 缺失或格式非法');
        var turn = begin(opts, now);
        turn.client_request_id = id;
        turn.regenerate = true;
        return turn;
    }

    return {
        STORAGE_KEY: STORAGE_KEY,
        MAX_AGE_MS: MAX_AGE_MS,
        MAX_PARTIAL_CHARS: MAX_PARTIAL_CHARS,
        TURN_INDEX_KEY: TURN_INDEX_KEY,
        MAX_INDEXED_TURNS: MAX_INDEXED_TURNS,
        ID_RE: ID_RE,
        newUuid: newUuid,
        newClientRequestId: newClientRequestId,
        storageKey: storageKey,
        begin: begin,
        buildRequestPayload: buildRequestPayload,
        save: save,
        load: load,
        clear: clear,
        isFresh: isFresh,
        isRecoverable: isRecoverable,
        updatePartial: updatePartial,
        hashText: hashText,
        rememberTurnId: rememberTurnId,
        findTurnId: findTurnId,
        reuse: reuse
    };
});
