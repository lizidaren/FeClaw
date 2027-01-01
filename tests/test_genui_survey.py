"""GenUI survey（非判分单选）契约测试。

覆盖：
1. validate_spec：survey choice 无 answer 通过、默认 submitLabel「确认」、survey 类型校验；
2. fallback_text：survey 选项 value==label 不重复；
3. _apply_ui_to_content / _ui_picked_is_correct：survey 不输出回答正确/错误；
4. submit_ui_choice：survey 提交返回 correct=None 且幂等；
5. ensure_welcome_session：learning 模板欢迎消息带 ui + message_id，ChatHistory.meta 落 ui；
   非 learning 模板不带；
6. genui.js（Node 行为 + 静态契约）：survey 锁定/隐藏提交/不判分/自动发一次 label、重载不重发。
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import AgentProfile, ChatHistory, ConversationSession, User
from services.chat_service import ChatService
from services.genui_service import fallback_text, validate_spec
from services.template_manager import TemplateManager

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEARNING_TEMPLATE_ID = "internal::learning"


def _survey_spec(*, submit_label: str = "确认", multiple: bool = False) -> dict:
    choice = {
        "type": "choice",
        "id": "grade",
        "survey": True,
        "options": [
            {"value": "高一", "label": "高一"},
            {"value": "高二", "label": "高二"},
            {"value": "高三", "label": "高三"},
            {"value": "其他 / 等下再说", "label": "其他 / 等下再说"},
        ],
    }
    if submit_label is not None:
        choice["submitLabel"] = submit_label
    if multiple:
        choice["multiple"] = True
    return {
        "v": 1,
        "blocks": [{
            "type": "card",
            "title": "你现在几年级？",
            "children": [choice],
        }],
    }


def _normalized_survey(ui_id: str = "u_survey01") -> dict:
    ok, errors, norm = validate_spec(_survey_spec())
    assert ok, errors
    norm["id"] = ui_id
    norm["fallback"] = fallback_text(norm)
    return norm


# ──────────────────────────────────────────────────────────────
# 1. validate_spec
# ──────────────────────────────────────────────────────────────

class TestSurveyValidation:
    def test_survey_without_answer_passes(self):
        ok, errors, norm = validate_spec(_survey_spec())
        assert ok is True and errors == []
        choice = norm["blocks"][0]["children"][0]
        assert choice["survey"] is True
        assert "answer" not in choice
        assert choice["submitLabel"] == "确认"
        assert len(choice["options"]) == 4

    def test_survey_default_submit_label(self):
        spec = _survey_spec(submit_label=None)
        ok, errors, norm = validate_spec(spec)
        assert ok is True and errors == []
        assert norm["blocks"][0]["children"][0]["submitLabel"] == "确认"

    def test_survey_answer_is_ignored(self):
        spec = _survey_spec()
        spec["blocks"][0]["children"][0]["answer"] = "高一"
        ok, errors, norm = validate_spec(spec)
        assert ok is True and errors == []
        assert "answer" not in norm["blocks"][0]["children"][0]

    def test_survey_must_be_bool(self):
        spec = _survey_spec()
        spec["blocks"][0]["children"][0]["survey"] = "yes"
        ok, errors, norm = validate_spec(spec)
        assert ok is False and norm is None
        assert any("survey 必须是布尔值" in e for e in errors), errors

    def test_survey_allows_multiple(self):
        ok, errors, norm = validate_spec(_survey_spec(multiple=True))
        assert ok is True and errors == []
        choice = norm["blocks"][0]["children"][0]
        assert choice["multiple"] is True
        assert "answer" not in choice

    def test_non_survey_still_requires_answer_and_default_label(self):
        spec = _survey_spec()
        choice = spec["blocks"][0]["children"][0]
        choice.pop("survey")
        choice.pop("submitLabel")
        ok, errors, _ = validate_spec(spec)
        assert ok is False
        assert any("answer" in e and "必填" in e for e in errors), errors

        choice["answer"] = "高二"
        ok, errors, norm = validate_spec(spec)
        assert ok is True and errors == []
        c = norm["blocks"][0]["children"][0]
        assert c["answer"] == "高二"
        assert c["submitLabel"] == "提交答案"
        assert "survey" not in c


def test_survey_fallback_does_not_duplicate_value_label():
    spec = _normalized_survey()
    fb = fallback_text(spec)
    assert "你现在几年级？" in fb
    assert "高一. 高一" not in fb
    assert "其他 / 等下再说. 其他 / 等下再说" not in fb
    assert fb.count("高一") == 1
    assert "高二" in fb and "高三" in fb
    # 非 survey 仍保留「value. label」格式
    answer_spec = {
        "v": 1,
        "blocks": [{
            "type": "card",
            "title": "题",
            "children": [{
                "type": "choice",
                "id": "pick",
                "options": [{"value": "A", "label": "甲"}, {"value": "B", "label": "乙"}],
                "answer": "A",
            }],
        }],
    }
    ok, errors, norm = validate_spec(answer_spec)
    assert ok, errors
    assert "A. 甲" in fallback_text(norm)


# ──────────────────────────────────────────────────────────────
# 2. ChatService 历史摘要
# ──────────────────────────────────────────────────────────────

def _make_chat_service_min():
    return ChatService.__new__(ChatService)


class TestSurveyChatService:
    @pytest.mark.parametrize("picked", ["高二", ["高二"], {"grade": "高二"}])
    def test_apply_ui_survey_no_verdict(self, picked):
        spec = _normalized_survey()
        svc = _make_chat_service_min()
        reminder = svc._ui_reminder_message(
            spec,
            {"picked": picked, "submitted": True, "correct": None, "at": "x"},
        )
        assert reminder["role"] == "system"
        out = reminder["content"]
        assert spec["fallback"] in out
        assert "用户选择：高二" in out
        assert "正确" not in out
        assert "错误" not in out

    def test_apply_ui_survey_uses_label(self):
        spec = _survey_spec()
        spec["blocks"][0]["children"][0]["options"] = [
            {"value": "g2", "label": "高二"},
            {"value": "g3", "label": "高三"},
        ]
        ok, errors, norm = validate_spec(spec)
        assert ok, errors
        norm["id"] = "u_x"
        norm["fallback"] = fallback_text(norm)
        svc = _make_chat_service_min()
        reminder = svc._ui_reminder_message(
            norm, {"picked": "g2", "submitted": True, "correct": None},
        )
        out = reminder["content"]
        assert "用户选择：高二" in out
        assert "正确" not in out and "错误" not in out

    def test_ui_picked_is_correct_survey_returns_none(self):
        spec = _normalized_survey()
        block = spec["blocks"][0]["children"][0]
        svc = _make_chat_service_min()
        assert svc._ui_picked_is_correct(block, "高二", {"correct": True}) is None

    def test_non_survey_unchanged(self):
        spec = {
            "v": 1,
            "blocks": [{
                "type": "card",
                "title": "题",
                "children": [{
                    "type": "choice",
                    "id": "pick",
                    "options": [{"value": "A", "label": "甲"}, {"value": "B", "label": "乙"}],
                    "answer": "B",
                }],
            }],
        }
        ok, errors, norm = validate_spec(spec)
        assert ok, errors
        norm["id"] = "u_ans"
        norm["fallback"] = fallback_text(norm)
        svc = _make_chat_service_min()
        reminder = svc._ui_reminder_message(
            norm, {"picked": "B", "submitted": True, "correct": True},
        )
        assert "用户选择：B（回答正确）" in reminder["content"]


# ──────────────────────────────────────────────────────────────
# 3. 端点：POST .../ui（survey）
# ──────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _reg_settings(monkeypatch):
    from services import rate_limiter as rl

    for limiter in (
        rl.login_limiter, rl.login_ip_limiter, rl.register_limiter,
        rl.password_change_limiter, rl.totp_verify_limiter, rl.share_unlock_limiter,
    ):
        limiter.clear()
    monkeypatch.setattr(settings, "OAUTH_ENABLED", False)
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "open")
    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "")
    monkeypatch.setattr(settings, "REGISTRATION_DEFAULT_TIER", "free")
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", False)
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")


@pytest.fixture
def page(isolated_runtime):
    app = main.create_app(
        mode="normal", expose_docs=False, desktop_enabled=False,
        start_background_tasks=False, runtime=isolated_runtime,
    )
    return SimpleNamespace(client=TestClient(app), session=isolated_runtime.db.session_factory)


def _register_login(page, prefix="survey"):
    username = prefix + "_" + uuid.uuid4().hex[:8]
    r = page.client.post("/api/user/register", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    user_id = r.json()["user_id"]
    r = page.client.post("/api/user/login", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    csrf = (r.json() or {}).get("csrf_token") or page.client.cookies.get("feclaw_csrf")
    if csrf:
        page.client.headers["X-CSRF-Token"] = csrf
    return user_id, username


def _create_agent(page, name="survey-agent", template_id=None):
    payload = {"name": name}
    if template_id:
        payload["template_id"] = template_id
    r = page.client.post("/api/console/agents", json=payload)
    assert r.status_code == 200, r.text
    return r.json()["agent"]


def _setup_session_with_spec(page, *, user_id=None, agent_hash=None, spec=None):
    if user_id is None:
        user_id, _ = _register_login(page)
    if agent_hash is None:
        agent_hash = _create_agent(page)["hash"]
    sid = "sess_" + uuid.uuid4().hex[:16]
    mid = str(uuid.uuid4())
    now = datetime.datetime.utcnow().isoformat()
    spec = spec or _normalized_survey("u_" + uuid.uuid4().hex[:8])
    messages = [
        {"role": "user", "content": "你好", "timestamp": now, "message_id": str(uuid.uuid4())},
        {"role": "assistant", "content": "", "timestamp": now, "message_id": mid, "ui": spec},
    ]
    db = page.session()
    try:
        db.add(ConversationSession(
            session_id=sid,
            user_id=int(user_id),
            agent_hash=agent_hash,
            channel=None,
            topic="[web] GenUI survey 测试",
            messages=json.dumps(messages, ensure_ascii=False),
            message_count=2,
        ))
        db.add(ChatHistory(
            user_id=int(user_id),
            agent_hash=agent_hash,
            role="assistant",
            content="",
            channel="web",
            session_id=sid,
            meta={"ui": spec, "message_id": mid},
        ))
        db.commit()
    finally:
        db.close()
    return SimpleNamespace(session_id=sid, message_id=mid, spec=spec, user_id=user_id,
                           agent_hash=agent_hash)


def test_submit_survey_returns_correct_none_and_idempotent(page):
    env = _setup_session_with_spec(page)
    url = f"/api/chat/sessions/{env.session_id}/messages/{env.message_id}/ui"

    r1 = page.client.post(url, json={"choice": "高二"})
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    assert body1["ok"] is True
    st = body1["state"]
    assert st["picked"] == "高二"
    assert st["submitted"] is True
    assert st["correct"] is None
    assert st["at"]

    # 幂等：重复提交返回原状态
    r2 = page.client.post(url, json={"choice": "高三"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["state"] == st

    # GET /messages 恢复 ui + ui_state
    r3 = page.client.get(f"/api/chat/sessions/{env.session_id}/messages")
    assert r3.status_code == 200, r3.text
    am = [m for m in r3.json()["messages"] if m["role"] == "assistant"][0]
    assert am["message_id"] == env.message_id
    assert am["ui_state"] == st

    db = page.session()
    try:
        sess = db.query(ConversationSession).filter_by(session_id=env.session_id).first()
        stored = json.loads(sess.messages)
        am_row = [m for m in stored if m.get("role") == "assistant"][0]
        assert am_row.get("ui_state") == st
        ch = db.query(ChatHistory).filter_by(session_id=env.session_id).first()
        assert ch.meta.get("ui_state") == st
    finally:
        db.close()


def test_submit_survey_invalid_choice_400(page):
    env = _setup_session_with_spec(page)
    url = f"/api/chat/sessions/{env.session_id}/messages/{env.message_id}/ui"

    r = page.client.post(url, json={"choice": "大一"})
    assert r.status_code == 400, r.text
    # 单选 survey 传多个值 → 400
    r2 = page.client.post(url, json={"choice": ["高一", "高二"]})
    assert r2.status_code == 400, r2.text

    r3 = page.client.get(f"/api/chat/sessions/{env.session_id}/messages")
    am = [m for m in r3.json()["messages"] if m["role"] == "assistant"][0]
    assert am["ui_state"] is None


def test_submit_survey_multiple_allows_list(page):
    spec = _survey_spec(multiple=True)
    ok, errors, norm = validate_spec(spec)
    assert ok, errors
    norm["id"] = "u_multi"
    norm["fallback"] = fallback_text(norm)
    env = _setup_session_with_spec(page, spec=norm)
    url = f"/api/chat/sessions/{env.session_id}/messages/{env.message_id}/ui"

    r = page.client.post(url, json={"choice": ["高一", "高三"]})
    assert r.status_code == 200, r.text
    st = r.json()["state"]
    assert st["picked"] == ["高一", "高三"]
    assert st["submitted"] is True
    assert st["correct"] is None


# ──────────────────────────────────────────────────────────────
# 4. ensure_welcome_session
# ──────────────────────────────────────────────────────────────

def _seed_templates(page):
    db = page.session()
    try:
        TemplateManager.seed_builtin_templates(db)
    finally:
        db.close()


def _fake_initialize(calls=None):
    def _fn(db_, agent_, persona, tools_config, agent_config, template_id):
        if calls is not None:
            calls.append(template_id)
        agent_.status = "initialized"
        agent_.initialized_at = datetime.datetime.utcnow()
        if template_id:
            agent_.template_id = template_id
            tpl = TemplateManager.get_template(db_, template_id)
            if tpl:
                agent_.template_version = tpl.version
        db_.commit()
        return {"status": "success"}
    return _fn


def _query_welcome_rows(page, agent_hash):
    db = page.session()
    try:
        sessions = (
            db.query(ConversationSession)
            .filter(ConversationSession.agent_hash == agent_hash)
            .all()
        )
        history = (
            db.query(ChatHistory)
            .filter(ChatHistory.agent_hash == agent_hash)
            .order_by(ChatHistory.id)
            .all()
        )
        return sessions, history
    finally:
        db.close()


def test_learning_welcome_has_survey_ui_and_meta(page, monkeypatch):
    from routers import console

    _seed_templates(page)
    monkeypatch.setattr(console.agent_init_service, "initialize_agent", _fake_initialize())
    user_id, username = _register_login(page, prefix="wgrade")
    agent = _create_agent(page, name="学习向导", template_id=LEARNING_TEMPLATE_ID)

    resp = page.client.post(
        f"/api/console/agents/{agent['id']}/initialize",
        json={"template_id": LEARNING_TEMPLATE_ID, "mark_configured": True},
    )
    assert resp.status_code == 200, resp.text

    sessions, history = _query_welcome_rows(page, agent["hash"])
    assert len(sessions) == 1 and len(history) == 1
    session = sessions[0]
    messages = json.loads(session.messages)
    assert len(messages) == 1
    msg = messages[0]
    assert msg["role"] == "assistant"
    assert username in msg["content"]
    assert "😜" in msg["content"]
    assert isinstance(msg.get("message_id"), str) and msg["message_id"]
    ui = msg.get("ui")
    assert isinstance(ui, dict)
    assert ui["id"].startswith("u_") and len(ui["id"]) == 10
    assert "你现在几年级？" in ui["fallback"]

    ok, errors, _ = validate_spec(ui)
    assert ok, errors
    choice = ui["blocks"][0]["children"][0]
    assert choice["type"] == "choice"
    assert choice["id"] == "grade"
    assert choice["survey"] is True
    assert "answer" not in choice
    assert choice["submitLabel"] == "确认"
    values = [o["value"] for o in choice["options"]]
    assert values == ["高一", "高二", "高三", "其他 / 等下再说"]

    # ChatHistory.meta 带 ui + message_id（前端恢复 + POST 定位）
    meta = history[0].meta
    assert isinstance(meta, dict)
    assert meta["message_id"] == msg["message_id"]
    assert meta["ui"]["id"] == ui["id"]
    assert history[0].content == msg["content"]

    # 幂等：再次 initialize 不补写/不新增
    resp2 = page.client.post(
        f"/api/console/agents/{agent['id']}/initialize",
        json={"template_id": LEARNING_TEMPLATE_ID, "mark_configured": True},
    )
    assert resp2.status_code == 200, resp2.text
    sessions2, history2 = _query_welcome_rows(page, agent["hash"])
    assert len(sessions2) == 1 and len(history2) == 1
    assert json.loads(sessions2[0].messages)[0]["ui"]["id"] == ui["id"]

    # 欢迎会话可用 /messages 恢复 ui，并可提交 survey 选择
    r_msgs = page.client.get(f"/api/chat/sessions/{session.session_id}/messages")
    assert r_msgs.status_code == 200, r_msgs.text
    am = r_msgs.json()["messages"][0]
    assert am["message_id"] == msg["message_id"]
    assert am["ui"]["id"] == ui["id"]
    r_submit = page.client.post(
        f"/api/chat/sessions/{session.session_id}/messages/{msg['message_id']}/ui",
        json={"choice": "高二"},
    )
    assert r_submit.status_code == 200, r_submit.text
    st = r_submit.json()["state"]
    assert st["picked"] == "高二"
    assert st["submitted"] is True
    assert st["correct"] is None


def test_non_learning_welcome_has_no_ui(page):
    from services.agent_welcome import ensure_welcome_session

    user_id, _ = _register_login(page, prefix="wnosurvey")
    agent = _create_agent(page, name="自定义助手")

    db = page.session()
    try:
        user = db.query(User).filter_by(id=int(user_id)).first()
        agent_row = db.query(AgentProfile).filter_by(hash=agent["hash"]).first()
        assert user is not None and agent_row is not None
        assert ensure_welcome_session(db, user=user, agent=agent_row) is True

        sessions = db.query(ConversationSession).filter_by(agent_hash=agent["hash"]).all()
        history = db.query(ChatHistory).filter_by(agent_hash=agent["hash"]).all()
        assert len(sessions) == 1 and len(history) == 1
        msg = json.loads(sessions[0].messages)[0]
        assert msg["role"] == "assistant"
        assert "ui" not in msg
        assert "message_id" not in msg
        assert history[0].meta is None
    finally:
        db.close()


# ──────────────────────────────────────────────────────────────
# 5. genui.js：静态契约 + Node 行为
# ──────────────────────────────────────────────────────────────

def test_genui_js_survey_static_contract():
    with open(os.path.join(ROOT, "static", "js", "genui.js"), encoding="utf-8") as fh:
        js = fh.read()
    assert "block.survey" in js
    assert "isSurvey" in js
    assert "optionLabel" in js
    assert "handlers.onSend" in js
    assert "innerHTML" not in js


NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.env.GENUI_JS, 'utf8');

function assert(cond, msg) { if (!cond) { console.error('ASSERT: ' + msg); process.exit(1); } }

class FakeEl {
    constructor(tag) {
        this.tagName = String(tag || '').toUpperCase();
        this.children = [];
        this.attributes = {};
        this.listeners = {};
        this.hidden = false;
        this.disabled = false;
        this.type = '';
        this.textContent = '';
        this.className = '';
        this.parentNode = null;
        const classes = {};
        this._classes = classes;
        this.classList = {
            add(...cs) { cs.forEach(c => { classes[c] = true; }); },
            remove(...cs) { cs.forEach(c => { delete classes[c]; }); },
            toggle(c, on) {
                if (on === undefined) on = !classes[c];
                if (on) classes[c] = true; else delete classes[c];
                return !!on;
            },
            contains(c) { return !!classes[c]; }
        };
    }
    get firstChild() { return this.children.length ? this.children[0] : null; }
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
    removeChild(child) {
        const i = this.children.indexOf(child);
        if (i >= 0) this.children.splice(i, 1);
        child.parentNode = null;
        return child;
    }
    setAttribute(k, v) { this.attributes[k] = String(v); }
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; }
    addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); }
    click() { (this.listeners.click || []).slice().forEach(fn => fn()); }
}

const documentStub = {
    createElement(tag) { return new FakeEl(tag); },
    createElementNS(ns, tag) { return new FakeEl(tag); }
};

const ctx = { document: documentStub, console };
ctx.window = ctx;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(src, ctx);
const GenUI = ctx.FeClawGenUI;
assert(GenUI && typeof GenUI.render === 'function', 'FeClawGenUI exposed');

function hasClass(node, cls) {
    if (!node) return false;
    if (String(node.className || '').split(/\s+/).indexOf(cls) >= 0) return true;
    return !!(node.classList && node.classList.contains(cls));
}
function findAll(root, cls, out) {
    out = out || [];
    if (hasClass(root, cls)) out.push(root);
    ((root && root.children) || []).forEach(c => findAll(c, cls, out));
    return out;
}
function collectText(node, acc) {
    acc = acc || '';
    if (typeof node.textContent === 'string' && node.textContent) acc += node.textContent + ' ';
    ((node && node.children) || []).forEach(c => { acc = collectText(c, acc); });
    return acc;
}

const surveySpec = {
    v: 1, id: 'u_test01',
    blocks: [{ type: 'card', title: '你现在几年级？', children: [{
        type: 'choice', id: 'grade', survey: true,
        options: [
            { value: '高一', label: '高一' },
            { value: '高二', label: '高二' },
            { value: '高三', label: '高三' },
            { value: '其他 / 等下再说', label: '其他 / 等下再说' }
        ],
        submitLabel: '确认'
    }]}]
};

// ① survey：选中 → 确认 → 锁定 + 隐藏提交 + 不判分 + onSubmit/onSend 各一次（双点不重发）
let submits = [], sends = [];
const container = new FakeEl('div');
GenUI.render(container, surveySpec, null, {
    onSubmit(choice, blockId) {
        submits.push([choice, blockId]);
        return Promise.reject(new Error('server down'));
    },
    onSend(text) { sends.push(text); }
});
const options = findAll(container, 'genui-option');
assert(options.length === 4, 'survey has 4 options');
const group = findAll(container, 'genui-options')[0];
assert(group.getAttribute('role') === 'radiogroup', 'survey group role radiogroup');
const submit = findAll(container, 'genui-submit')[0];
assert(submit && submit.textContent === '确认', 'survey submit label');
const opt2 = options.filter(o => o.getAttribute('data-value') === '高二')[0];
assert(opt2.getAttribute('role') === 'radio', 'survey option role radio');
opt2.click();
assert(opt2.getAttribute('aria-checked') === 'true', 'option selected before submit');
submit.click();
submit.click(); // 防双击
assert(submits.length === 1, 'onSubmit called once');
assert(submits[0][0] === '高二' && submits[0][1] === 'grade', 'onSubmit picked/block id');
assert(sends.length === 1 && sends[0] === '高二', 'onSend label once even if onSubmit rejects');
assert(submit.hidden === true && submit.disabled === true, 'submit hidden after survey submit');
assert(opt2.classList.contains('selected') && opt2.disabled === true, 'picked locked');
options.forEach(o => {
    assert(o.disabled === true, 'all options locked');
    assert(!o.classList.contains('correct') && !o.classList.contains('wrong')
        && !o.classList.contains('correct-answer'), 'no verdict classes on survey');
});
assert(options[0].getAttribute('aria-checked') === 'false', 'unpicked unchecked');
const verdict = findAll(container, 'genui-verdict')[0];
assert(verdict.hidden === true && verdict.textContent === '', 'survey verdict hidden/empty');
const allText = collectText(container);
assert(allText.indexOf('回答正确') < 0 && allText.indexOf('回答错误') < 0, 'survey no correct/wrong text');

// ② 重载已提交态：锁定选中、不自动发消息
let sends2 = [], submits2 = [];
const c2 = new FakeEl('div');
GenUI.render(c2, surveySpec, { submitted: true, picked: '高三', correct: null }, {
    onSubmit(c) { submits2.push(c); return null; },
    onSend(t) { sends2.push(t); }
});
const opts2 = findAll(c2, 'genui-option');
const submit2 = findAll(c2, 'genui-submit')[0];
assert(submit2.hidden === true, 'replay submit hidden');
assert(submits2.length === 0 && sends2.length === 0, 'replay does not auto submit/send');
const o3 = opts2.filter(o => o.getAttribute('data-value') === '高三')[0];
assert(o3.disabled === true && o3.classList.contains('selected')
    && o3.getAttribute('aria-checked') === 'true', 'replay locked selected');
opts2.forEach(o => {
    assert(!o.classList.contains('correct') && !o.classList.contains('wrong'), 'replay no verdict');
});
o3.click();
assert(o3.getAttribute('aria-checked') === 'true', 'locked option cannot change');

// ③ 非 survey 答题卡行为不变：判分、verdict 文案、不自动发送
const answerSpec = {
    v: 1, id: 'u_test02',
    blocks: [{ type: 'card', title: '题', children: [{
        type: 'choice', id: 'pick',
        options: [{ value: 'A', label: '甲' }, { value: 'B', label: '乙' }],
        answer: 'B', submitLabel: '提交答案'
    }]}]
};
let sends3 = [], submits3 = [];
const c3 = new FakeEl('div');
GenUI.render(c3, answerSpec, null, {
    onSubmit(c) { submits3.push(c); return null; },
    onSend(t) { sends3.push(t); }
});
const opts3 = findAll(c3, 'genui-option');
const sub3 = findAll(c3, 'genui-submit')[0];
assert(sub3.textContent === '提交答案', 'answer card submit label unchanged');
opts3[0].click();
sub3.click();
const verdict3 = findAll(c3, 'genui-verdict')[0];
assert(verdict3.hidden === false && verdict3.textContent === '回答错误', 'answer card verdict');
assert(opts3[0].classList.contains('wrong'), 'answer card wrong class');
assert(opts3[1].classList.contains('correct-answer'), 'answer card correct-answer class');
assert(sends3.length === 0, 'answer card does not auto send');
assert(submits3.length === 1 && submits3[0] === 'A', 'answer card onSubmit');

console.log(JSON.stringify({ ok: true }));
"""


def test_genui_js_survey_behavior_in_node(tmp_path):
    if not shutil.which("node"):
        pytest.skip("需要 node")
    script = tmp_path / "genui_survey_harness.js"
    script.write_text(NODE_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        ["node", str(script)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "GENUI_JS": os.path.join(ROOT, "static", "js", "genui.js")},
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert '"ok":true' in proc.stdout
