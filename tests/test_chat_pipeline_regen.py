"""U-4 pipeline 残留 + N-5「重新生成」重复入库（SSE 路径）。

E2E recheck（8088 @ f1ee613，真实 Edge）实测的两个前端问题：

* **U-4**：回复完成、显示「✓ 已保存」后，聊天区仍留 2 条 ``.pipeline-step``
  （``🤔 正在准备...`` + ``💬 准备生成回答...``），刷新才消失。聊天已切到 SSE，
  而「首 token 删最后一步」只写在 WS 分支里，SSE 渲染器只增不减、done 不清理。
* **N-5**：点「重新生成」把上一条 user 文本塞回输入框重新走 ``sendMessage()``，
  每次生成新的 ``client_request_id``；后端只按该 ID 幂等（没有 regenerate
  语义），于是同一句 user 又被写进 DB 一次（界面 2 个相同 user 气泡）。

修复（只改前端，不动 routers/services）：

* SSE 终态（done / error / 断流 / 用户停止）清理所有**未完成**的 pipeline 步骤；
  首个 token 到来时先让出「准备生成回答」这一步（与 WS 分支同语义）。已 done
  的搜索步骤是有效产物（带结果弹窗），保留。
* 「重新生成」新 client_request_id + regenerate=true 发起真实新一轮（不新增
  user 气泡）；点击时不预先移除旧 assistant 气泡，成功后才替换，失败保留旧答案；
  最后一条是 user（无 assistant 回复）时给出「重新生成回答」可恢复入口。

测试全部是 node 假 DOM（无 jsdom / 无网络 / 不连库）。**真实浏览器未验证**。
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
FAKE_DOM = os.path.join(ROOT, "tests", "fixtures", "chat_durable_fake_dom.js")

needs_node = pytest.mark.skipif(not shutil.which("node"), reason="需要 node")


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _function_block(text: str, signature: str) -> str:
    """截取顶层函数（缩进 8 空格，闭合行为 `        }`）。"""
    start = text.index(signature)
    tail = text[start:]
    end = tail.index("\n        }\n") + len("\n        }\n")
    return tail[:end]


def _run_harness(scenario: str) -> dict:
    full_env = dict(os.environ)
    for key in ("SCENARIO", "TEMPLATE", "DURABLE_JS"):
        full_env.pop(key, None)
    full_env.update({
        "TEMPLATE": os.path.join(ROOT, TEMPLATE),
        "DURABLE_JS": os.path.join(ROOT, DURABLE_JS),
        "SCENARIO": scenario,
    })
    proc = subprocess.run(
        ["node", FAKE_DOM], cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", env=full_env,
    )
    assert proc.returncode == 0, "harness 失败：\n" + (proc.stderr or proc.stdout)
    lines = [line for line in proc.stdout.splitlines() if line.startswith("{")]
    assert lines, "harness 没有输出 JSON：\n" + proc.stdout
    return json.loads(lines[-1])


# ======================================================================
# U-4：终态不留未完成的 pipeline 步骤
# ======================================================================

@needs_node
class TestU4PipelineResidue:
    def test_pipeline_steps_are_gone_when_saved_status_appears(self):
        out = _run_harness("pipeline")
        assert out["ok"] is True, out
        # 先红：修复前这里会剩 ['🤔 正在准备...', '💬 准备生成回答...'] 两条
        assert out["pipelineStepsAtDone"] == [], out["pipelineStepsAtDone"]
        # 同一时刻「✓ 已保存」必须已经渲染（不是把状态条一起清掉）
        assert out["deliveryStatus"].startswith("\u2713 已保存"), out["deliveryStatus"]

    def test_sse_terminal_path_clears_pending_steps(self):
        text = _read(TEMPLATE)
        stream = _function_block(text, "async function streamChatTurn(turn, aiMessageEl)")
        # 首个 token 与 WS 分支同语义：先让出「准备生成回答」这一步
        assert "_dropLastPendingPipelineStep()" in stream
        # 终态（done / error / 断流 / 停止）统一清理未完成步骤
        assert "_clearPendingPipelineSteps()" in stream
        # 清理只针对未完成的步骤：done 的搜索结果步骤要保留
        assert ".pipeline-step:not(.done)" in text
        assert "function _clearPendingPipelineSteps()" in text
        assert "function _dropLastPendingPipelineStep()" in text


# ======================================================================
# 重新生成：新 client_request_id + regenerate=true（真实新一轮，不写新 user）
# ======================================================================

@needs_node
class TestN5Regenerate:
    def test_regenerate_uses_new_client_request_id_with_regenerate_flag(self):
        out = _run_harness("regenerate")
        assert out["ok"] is True, out
        assert out["regenerateRequests"] == 1, out
        body = out["regenerateBody"]
        assert body is not None, out
        # 新 ID 发起真实新一轮（不再复用旧 ID 重连旧 run）
        assert body["client_request_id"] != out["firstId"], out
        assert body["regenerate"] is True, out
        for field in ("content", "channel", "agent_hash"):
            assert body.get(field) == out["firstBody"].get(field), (field, out)
        assert body.get("session_id") == "sess-1", out

    def test_regenerate_does_not_add_a_second_user_bubble(self):
        out = _run_harness("regenerate")
        assert out["userBubblesBefore"] == 1, out
        # 先红：修复前这里会变成 2（sendMessage 又追加了一个 user 气泡）
        assert out["userBubblesAfter"] == 1, out

    def test_regenerate_keeps_old_bubble_while_streaming_then_replaces(self):
        out = _run_harness("regenerate")
        # 点击 regenerate 期间：旧气泡仍保留，新气泡追加流式渲染（不预先移除）
        obs = out["regenObservation"]
        assert obs is not None, out
        assert obs["assistantCount"] == out["assistantBubblesBefore"] + 1, out
        assert any("\u4f60\u597d" in h for h in obs["assistantHtml"]), out
        # 成功后：旧的 assistant 气泡被移除，只留新生成的一个
        assert out["assistantBubblesAfter"] == out["assistantBubblesBefore"], out
        assert "\u91cd\u65b0\u751f\u6210" in out["lastAssistantHtml"], out
        assert "\u4f60\u597d" not in out["lastAssistantHtml"], out
        assert out["deliveryStatus"].startswith("\u2713 已保存"), out["deliveryStatus"]
        # 重新生成这一轮也不能留 pipeline 残留
        assert out["pipelineStepsAfter"] == 0, out

    def test_regenerate_is_not_a_new_send(self):
        text = _read(TEMPLATE)
        block = _function_block(text, "async function regenerateLast()")
        # 绝不能再把正文塞回输入框重发
        assert "sendMessage()" not in block
        assert "inputField').value = text" not in block
        # 新 ID + regenerate=true 入口
        assert "DURABLE_RUN.begin({" in block
        assert "regenerate: true" in block
        # 点击时**不预先移除**旧 assistant 气泡；先记录、成功后才替换
        assert "_removeTurnTailAfterUser(" not in block
        assert "_assistantElsAfterUser(" in block
        assert "oldAssistantEls" in block
        # 不再复用旧 ID
        assert "DURABLE_RUN.reuse(" not in text
        # 轮次只在发送处生成一次 ID（普通发送），重新生成用另一处 begin
        send = _function_block(text, "async function sendMessage()")
        assert send.count("DURABLE_RUN.begin({") == 1

    def test_regenerate_payload_builder_attaches_regenerate_flag(self):
        module = _read(DURABLE_JS)
        assert "if (opts.regenerate === true) turn.regenerate = true;" in module
        assert "payload.regenerate = true;" in module

    def test_regenerate_works_for_history_without_origin_id(self):
        out = _run_harness("regenerate-unknown")
        assert out["ok"] is True, out
        # 新语义按会话最后一条 user 消息重跑，不再依赖原始请求 ID
        assert out["regenerateRequests"] == 1, out
        assert out["regenerateBody"]["regenerate"] is True, out
        assert out["regenerateBody"]["content"] == "\u5386\u53f2\u6d88\u606f", out
        assert out["assistantBubblesAfter"] == 1, out
        assert out["userBubblesAfter"] == 1, out


# ======================================================================
# 重新生成失败防丢 + 最后一条是 user 时的可恢复入口
# ======================================================================

@needs_node
class TestRegenerateRobustness:
    def test_failed_regenerate_keeps_old_answer_and_removes_failed_bubble(self):
        out = _run_harness("regenerate-fail")
        assert out["ok"] is True, out
        # 点击期间旧气泡仍在（旧 + 新流式气泡）
        obs = out["regenObservation"]
        assert obs is not None, out
        assert obs["assistantCount"] == out["assistantBubblesBefore"] + 1, out
        # 失败后：新的失败气泡被移除，旧答案保留
        assert out["assistantBubblesAfter"] == out["assistantBubblesBefore"], out
        assert "\u4f60\u597d" in out["lastAssistantHtml"], out
        assert "\u534a\u622a" not in out["lastAssistantHtml"], out
        # 明确提示 + 可再次点重新生成
        assert any("\u91cd\u65b0\u751f\u6210\u5931\u8d25" in t for t in out["errorTexts"]), out
        assert out["regenerateRequests"] == 1, out
        assert out["regenerateRequestsAfterRetry"] == 2, out
        assert out["assistantBubblesAfterRetry"] == out["assistantBubblesBefore"], out

    def test_trailing_user_shows_recoverable_regenerate_affordance(self):
        out = _run_harness("trailing-user")
        assert out["ok"] is True, out
        # 最后一条是 user（无 assistant 回复）→ 出现「重新生成回答」按钮
        assert out["affordanceCount"] == 1, out
        # 幂等：重复调用不重复添加
        assert out["affordanceCountAfterRepeat"] == 1, out
        assert out["affordanceText"] == "\u91cd\u65b0\u751f\u6210\u56de\u7b54", out
        # 点击后调用 regenerateLast 发起新一轮并成功替换
        assert out["clickHandler"] is True, out
        assert out["regenerateRequests"] == 1, out
        assert out["userBubblesAfter"] == 1, out
        assert out["assistantBubblesAfter"] == 1, out
        assert "\u91cd\u65b0\u751f\u6210" in out["lastAssistantHtml"], out
        # 已有正常 assistant 回复时不再出现 user 侧入口（不重复两个入口）
        assert out["affordanceCountAfterSuccess"] == 0, out
        assert out["affordanceCountWithAssistant"] == 0, out

    def test_trailing_user_failed_regenerate_restores_affordance(self):
        out = _run_harness("trailing-user-fail")
        assert out["ok"] is True, out
        # 失败后新的失败气泡被移除，最后仍是 user → 入口恢复
        assert out["assistantBubblesAfter"] == 0, out
        assert out["userBubblesAfter"] == 1, out
        assert out["affordanceCountAfterFail"] == 1, out
        assert out["affordanceText"] == "\u91cd\u65b0\u751f\u6210\u56de\u7b54", out
        assert any("\u91cd\u65b0\u751f\u6210\u5931\u8d25" in t for t in out["errorTexts"]), out
        # 用户可再次点击重新生成
        assert out["regenerateRequests"] == 1, out
        assert out["regenerateRequestsAfterRetry"] == 2, out

    def test_affordance_wired_into_lifecycle_points(self):
        text = _read(TEMPLATE)
        assert "function _ensureLastUserRegenerateAffordance(" in text
        render = _function_block(text, "function renderMessages(messages, fallbackTimestamp)")
        assert "_ensureLastUserRegenerateAffordance(" in render
        stream = _function_block(text, "async function streamChatTurn(turn, aiMessageEl)")
        assert "_ensureLastUserRegenerateAffordance(" in stream
        regen = _function_block(text, "async function regenerateLast()")
        assert "_ensureLastUserRegenerateAffordance(" in regen
        send = _function_block(text, "async function sendMessage()")
        assert "_ensureLastUserRegenerateAffordance(" in send


# ======================================================================
# 客户端模块：复用 ID / 本机索引
# ======================================================================

MODULE_PROBE = r"""
const m = require(process.env.DURABLE_JS);
function assert(c, msg) { if (!c) { console.error('ASSERT: ' + msg); process.exit(1); } }
const store = {};
const storage = {
    getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem(k, v) { store[k] = String(v); },
    removeItem(k) { delete store[k]; }
};
const id = 'web-ab12cd34-abc123-deadbeef';
const turn = m.begin({ agentHash: 'ab12cd34', sessionId: 'sess-1', content: '你好', transport: 'sse', regenerate: true });
assert(m.ID_RE.test(turn.client_request_id), 'begin must generate a valid id');
assert(turn.client_request_id !== id, 'begin must not reuse the old id');
assert(turn.regenerate === true, 'begin must record regenerate');
const payload = m.buildRequestPayload(turn, 'ab12cd34');
assert(payload.client_request_id === turn.client_request_id, 'payload keeps new id');
assert(payload.regenerate === true, 'payload must carry regenerate flag');
const plain = m.begin({ agentHash: 'ab12cd34', sessionId: 'sess-1', content: '你好', transport: 'sse' });
const plainPayload = m.buildRequestPayload(plain, 'ab12cd34');
assert(plainPayload.regenerate === undefined, 'plain turn payload shape unchanged');
assert(plain.regenerate === undefined, 'plain turn must not be marked regenerate');
try { m.buildRequestPayload({ client_request_id: 'bad id!' }, 'a'); assert(false, 'bad id must throw'); }
catch (e) { assert(/client_request_id/.test(String(e.message)), 'throw message'); }
assert(m.rememberTurnId('ab12cd34', 'sess-1', '你好', id, storage) === true, 'remember');
assert(m.findTurnId('ab12cd34', 'sess-1', '你好', storage) === id, 'find by session+content');
assert(m.findTurnId('ab12cd34', 'sess-2', '你好', storage) === null, 'other session must not match');
assert(m.findTurnId('ab12cd34', 'sess-1', '别的', storage) === null, 'other content must not match');
console.log(JSON.stringify({ ok: true, turnKey: m.TURN_INDEX_KEY }));
"""


@needs_node
class TestRegenerateModule:
    def test_reuse_and_turn_index_contract(self):
        env = dict(os.environ)
        env["DURABLE_JS"] = os.path.join(ROOT, DURABLE_JS)
        proc = subprocess.run(
            ["node", "-e", MODULE_PROBE], cwd=ROOT, capture_output=True,
            text=True, encoding="utf-8", env=env,
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["ok"] is True, out
