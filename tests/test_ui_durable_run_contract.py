"""P0 契约：Web UI 的聊天轮次必须走持久 run（client_request_id）。

这一层测三件事，全部不起服务、不连库、不发网络：

1. 模板契约（静态）：发消息走 `POST /api/chat/stream`，请求体由「同一个 turn」
   构造（含 client_request_id）；每轮只在发送时生成一次 ID；重试/恢复复用；
   终态把 run_id / outcome / history_persisted 写进现有「✓ 已保存」状态位。
2. 客户端模块（node）：`static/js/chat-durable-run.js` 的 ID 格式、持久化、
   请求体构造、可恢复判定。
3. 假 DOM 行为（node）：真实执行 `templates/agent_chat.html` 的内联脚本，
   用桩 fetch 捕获 `/api/chat/stream` 的请求体，验证：
     - 请求体含 client_request_id；
     - 网络失败自动重试时复用同一个 ID；
     - 「刷新」后 recoverPendingTurn() 用同一个 ID 重放。

修复前的红：旧模板的 sendMessage 直接 `JSON.stringify({content, session_id, ...})`，
既没有 client_request_id，也没有 turn/重试/恢复逻辑，本文件 1、3 组必然失败。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = "templates/agent_chat.html"
DURABLE_JS = "static/js/chat-durable-run.js"
FAKE_DOM = os.path.join(ROOT, "tests", "fixtures", "chat_durable_fake_dom.js")


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _function_block(text: str, signature: str) -> str:
    """截取顶层函数（缩进 8 空格，闭合行为 `        }`）。"""
    start = text.index(signature)
    tail = text[start:]
    end = tail.index("\n        }\n") + len("\n        }\n")
    return tail[:end]


def _run_node(script: str, env: dict) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env.update(env)
    return subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=full_env,
    )


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="需要 node")


# ======================================================================
# 1. 模板契约（静态）
# ======================================================================

class TestChatTemplateContract:
    def test_template_loads_durable_run_client(self):
        text = _read(TEMPLATE)
        import re as _re
        assert _re.search(r'<script src="/static/js/chat-durable-run\.js(\?v=[^"]+)?"></script>', text)
        # 必须在内联聊天脚本之前加载（DURABLE_RUN 依赖它）
        assert text.index("chat-durable-run.js") < text.index("async function sendMessage()")

    def test_chat_stream_request_carries_client_request_id(self):
        text = _read(TEMPLATE)
        block = _function_block(text, "async function streamChatTurn(turn, aiMessageEl)")
        assert "fetch('/api/chat/stream'" in block, "必须走 POST /api/chat/stream"
        # 请求体来自同一个 turn（而不是每次现场拼一个新对象）
        assert "const payload = _turnPayload(turn);" in block
        assert "body: JSON.stringify(payload)" in block
        # _turnPayload → 模块的 buildRequestPayload（其返回值含 client_request_id）
        helper = _function_block(text, "function _turnPayload(turn)")
        assert "DURABLE_RUN.buildRequestPayload(turn, AGENT_HASH)" in helper
        module = _read(DURABLE_JS)
        assert "client_request_id: turn.client_request_id" in module

    def test_turn_id_generated_once_per_user_send(self):
        text = _read(TEMPLATE)
        send = _function_block(text, "async function sendMessage()")
        assert send.count("DURABLE_RUN.begin({") == 1, "每轮只在发送处生成一次 ID"
        assert "transport: 'sse'" in send
        # 重试函数里绝不能再 begin（否则同轮换 ID，幂等失效）
        stream = _function_block(text, "async function streamChatTurn(turn, aiMessageEl)")
        assert "DURABLE_RUN.begin(" not in stream

    def test_network_retry_reuses_same_turn(self):
        text = _read(TEMPLATE)
        stream = _function_block(text, "async function streamChatTurn(turn, aiMessageEl)")
        assert "for (let attempt = 1; attempt <= maxAttempts; attempt++)" in stream
        assert "_persistTurn(turn);" in stream
        # 只有拿到终止 DONE 才清理 pending；否则保留给刷新恢复
        assert "if (doneData) {\n                // 已到终态：不再需要恢复\n                _clearTurn(turn);" in stream

    def test_pending_turn_is_recovered_on_load(self):
        text = _read(TEMPLATE)
        # DOMContentLoaded 里先尝试恢复，恢复成功就不自动打开最近会话
        dom_ready = _function_block(text, "document.addEventListener('DOMContentLoaded', async () => {")
        assert "const recovered = await recoverPendingTurn();" in dom_ready
        assert "if (!recovered) loadSessions();" in dom_ready
        recover = _function_block(text, "async function recoverPendingTurn()")
        assert "DURABLE_RUN.load(AGENT_HASH)" in recover
        assert "DURABLE_RUN.isRecoverable(pending)" in recover
        assert "await streamChatTurn(pending, aiMessageEl)" in recover

    def test_status_slot_exposes_run_id_outcome_history_persisted(self):
        text = _read(TEMPLATE)
        status = _function_block(text, "function renderDeliveryStatus(el, data, streamIncomplete)")
        assert "d.run_id" in status
        assert "status.dataset.runId" in status
        assert "status.dataset.outcome" in status
        assert "status.dataset.historyPersisted" in status
        # 仍复用同一个「✓ 已保存」状态位（不新增视觉元素）
        assert "\\u2713 已保存" in status
        assert "run '" + " + runId.slice(0, 8)" in status

    def test_ws_payload_also_carries_client_request_id(self):
        text = _read(TEMPLATE)
        ws = _function_block(text, "async function sendMessageWS()")
        assert "client_request_id: wsTurn ? wsTurn.client_request_id : undefined" in ws
        assert "transport: 'ws'" in ws, "WS 轮次不能被恢复逻辑重放（当前 WS 端点不建 run）"

    def test_durable_chat_transport_is_sse(self):
        text = _read(TEMPLATE)
        assert "const USE_WEBSOCKET = false;" in text, (
            "持久 run 只存在于 /api/chat/stream 的 client_request_id 路径；"
            "WS 聊天端点当前不接 durable accept"
        )


# ======================================================================
# 2. 客户端模块（node，无 DOM）
# ======================================================================

MODULE_PROBE = r"""
const m = require(process.env.DURABLE_JS);
function assert(c, msg) { if (!c) { console.error('ASSERT: ' + msg); process.exit(1); } }

// ① ID 格式 / 唯一性
const ids = new Set();
for (let i = 0; i < 500; i++) {
    const id = m.newClientRequestId('ab12cd34ef', 1700000000000 + i);
    assert(/^[A-Za-z0-9_.:-]{1,64}$/.test(id), 'bad id: ' + id);
    assert(id.length <= 64, 'too long: ' + id);
    ids.add(id);
}
assert(ids.size === 500, 'ids must be unique');

// ② begin → buildRequestPayload：同一 turn 永远同一 ID
const turn = m.begin({ agentHash: 'ab12cd34', sessionId: null, content: '你好', transport: 'sse' }, 1700000000000);
const p1 = m.buildRequestPayload(turn, 'ab12cd34');
const p2 = m.buildRequestPayload(turn, 'ab12cd34');
assert(p1.client_request_id === turn.client_request_id, 'payload must carry turn id');
assert(p1.client_request_id === p2.client_request_id, 'same turn must reuse id');
assert(p1.channel === 'web', 'channel must be web');
assert(p1.agent_hash === 'ab12cd34', 'agent hash');
assert(p1.content === '你好', 'content');
assert(/^[A-Za-z0-9_.:-]{1,64}$/.test(p1.client_request_id), 'id regex');

// ③ 持久化：save → load 仍是同一 ID；clear 后为空
const store = {};
const storage = {
    getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v) { store[k] = String(v); },
    removeItem(k) { delete store[k]; }
};
assert(m.save(turn, storage) === true, 'save');
const loaded = m.load('ab12cd34', storage);
assert(loaded && loaded.client_request_id === turn.client_request_id, 'load must keep id');
assert(m.isRecoverable(loaded, 1700000000000 + 1000) === true, 'fresh sse turn is recoverable');
assert(m.isRecoverable(loaded, 1700000000000 + m.MAX_AGE_MS + 1) === false, 'stale turn not recoverable');
m.clear('ab12cd34', storage);
assert(m.load('ab12cd34', storage) === null, 'clear');

// ④ WS 轮次不可恢复（重放会双跑）
const wsTurn = m.begin({ agentHash: 'ab12cd34', content: 'x', transport: 'ws' }, 1700000000000);
assert(m.isRecoverable(wsTurn, 1700000000000) === false, 'ws turn must not be replayed');

// ⑤ 非法 ID 直接拒绝，不把 422 送给服务端
assert(m.load('ab12cd34', { getItem() { return '{"client_request_id":"bad id!"}'; } }) === null, 'bad id rejected');
try { m.buildRequestPayload({ client_request_id: 'bad id' }, 'a'); assert(false, 'should throw'); }
catch (e) { assert(/client_request_id/.test(String(e.message)), 'throw message'); }

// ⑥ 草稿截断
const t2 = m.begin({ agentHash: 'a', content: 'x' });
m.updatePartial(t2, 'x'.repeat(m.MAX_PARTIAL_CHARS + 50));
assert(t2.partial.length === m.MAX_PARTIAL_CHARS, 'partial cap');

console.log(JSON.stringify({ ok: true, sampleId: p1.client_request_id, keys: Object.keys(p1).sort() }));
"""


@needs_node
class TestDurableRunModule:
    def _probe(self):
        proc = _run_node(MODULE_PROBE, {"DURABLE_JS": os.path.join(ROOT, DURABLE_JS)})
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_module_contract(self):
        out = self._probe()
        assert out["ok"] is True
        assert "client_request_id" in out["keys"]

    def test_module_syntax(self):
        proc = subprocess.run(
            ["node", "--check", os.path.join(ROOT, DURABLE_JS)],
            capture_output=True, text=True, encoding="utf-8",
        )
        assert proc.returncode == 0, proc.stderr


# ======================================================================
# 3. 假 DOM 行为（node）：真实执行模板内联 JS，捕获请求体
# ======================================================================

@needs_node
@pytest.mark.parametrize("scenario", ["success", "retry", "recovery"])
def test_send_message_request_body_via_fake_dom(scenario):
    assert os.path.isfile(FAKE_DOM), "假 DOM harness 缺失"
    proc = subprocess.run(
        ["node", FAKE_DOM],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={
            **os.environ,
            "TEMPLATE": os.path.join(ROOT, TEMPLATE),
            "DURABLE_JS": os.path.join(ROOT, DURABLE_JS),
            "SCENARIO": scenario,
        },
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads([line for line in proc.stdout.splitlines() if line.startswith("{")][-1])
    assert out["ok"] is True, out

    id_re = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
    sent_id = out.get("client_request_id") or out.get("sentId")
    assert sent_id, out
    assert id_re.match(sent_id), out

    if scenario == "retry":
        assert len(out["retryIds"]) == 2
        assert out["retryIds"][0] == out["retryIds"][1], "重试必须复用同一 client_request_id"
    elif scenario == "recovery":
        assert out["sentId"] == out["recoveredId"], "刷新恢复必须复用同一 client_request_id"
        assert out["pendingAttempts"] == 3
    else:
        assert out["statusText"].startswith("\u2713 已保存")
        assert "run-abc1" in out["statusText"]
        assert out["statusDataset"] == {
            "runId": "run-abc12345",
            "outcome": "succeeded",
            "historyPersisted": "true",
        }
        # ChatRequest extra="forbid"：请求体只能有这 8 个字段
        assert out["bodyKeys"] == [
            "agent_hash", "channel", "client_request_id", "content",
            "file_name", "file_path", "image_url", "session_id",
        ]
