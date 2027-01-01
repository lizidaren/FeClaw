"""GenUI 交互卡片（Phase 1 核心）：校验 / fallback / render_ui / 提交端点 / 历史注入 / 前端静态。"""
from __future__ import annotations

import datetime
import json
import os
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import ChatHistory, ConversationSession
from services.agent_init_service import AgentInitService
from services.chat_service import ChatService
from services.genui_service import fallback_text, validate_spec
from services.tool_registry import TOOL_REGISTRY, is_tool_classified
from services.tools import AgentToolsService

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _valid_spec() -> dict:
    return {
        "v": 1,
        "blocks": [{
            "type": "card",
            "title": "中国高考 · 第 3 题",
            "children": [
                {"type": "text", "text": "下列关于中国高考的说法，正确的是？"},
                {
                    "type": "choice",
                    "id": "pick",
                    "options": [
                        {"value": "A", "label": "高考只考一次，不允许复读"},
                        {"value": "B", "label": "高考每年举行一次"},
                    ],
                    "answer": "B",
                    "explanation": "这是解析内容",
                    "submitLabel": "提交答案",
                    "verdicts": {"correct": "回答正确！", "wrong": "再想想～"},
                },
                {
                    "type": "button",
                    "id": "next",
                    "label": "继续下一题",
                    "action": {"kind": "send", "text": "继续中国高考问题"},
                    "when": "afterSubmit",
                },
            ],
        }],
    }


def _normalized_spec(ui_id: str = "u_1234abcd") -> dict:
    ok, errors, norm = validate_spec(_valid_spec())
    assert ok, errors
    norm["id"] = ui_id
    norm["fallback"] = fallback_text(norm)
    return norm


# ──────────────────────────────────────────────────────────────
# 1. validate_spec
# ──────────────────────────────────────────────────────────────

class TestValidateSpec:
    def test_valid_spec_passes(self):
        ok, errors, norm = validate_spec(_valid_spec())
        assert ok is True and errors == []
        root = norm["blocks"][0]
        assert root["type"] == "card"
        choice = root["children"][1]
        assert choice["answer"] == "B"
        assert choice["submitLabel"] == "提交答案"

    def test_unknown_type_rejected(self):
        spec = _valid_spec()
        spec["blocks"][0]["children"].append({"type": "foo"})
        ok, errors, norm = validate_spec(spec)
        assert ok is False and norm is None
        assert any("未知组件类型 foo" in e for e in errors), errors

    def test_missing_answer_rejected(self):
        spec = _valid_spec()
        del spec["blocks"][0]["children"][1]["answer"]
        ok, errors, _ = validate_spec(spec)
        assert ok is False
        assert any("answer" in e and "必填" in e for e in errors), errors

    def test_answer_not_in_options_rejected(self):
        spec = _valid_spec()
        spec["blocks"][0]["children"][1]["answer"] = "Z"
        ok, errors, _ = validate_spec(spec)
        assert ok is False
        assert any("answer 必须是 options 里的 value" in e for e in errors), errors

    def test_oversize_rejected(self):
        spec = _valid_spec()
        spec["blocks"][0]["children"].append({"type": "text", "text": "x" * 9000})
        ok, errors, _ = validate_spec(spec)
        assert ok is False
        assert any("8KB" in e for e in errors), errors

    def test_too_many_nodes_rejected(self):
        spec = _valid_spec()
        card = spec["blocks"][0]
        for _ in range(61):
            card["children"].append({"type": "divider"})
        ok, errors, _ = validate_spec(spec)
        assert ok is False
        assert any("60" in e for e in errors), errors

    def test_invalid_image_url_rejected(self):
        spec = _valid_spec()
        spec["blocks"][0]["children"].append(
            {"type": "image", "url": "javascript:alert(1)", "alt": "x"})
        ok, errors, _ = validate_spec(spec)
        assert ok is False
        assert any("url" in e for e in errors), errors

    def test_invalid_option_count_and_duplicate_id(self):
        spec = _valid_spec()
        choice = spec["blocks"][0]["children"][1]
        choice["options"] = [{"value": "A", "label": "only one"}]
        spec["blocks"][0]["children"].append({
            "type": "button", "id": "pick", "label": "dup",
            "action": {"kind": "send", "text": "go"},
        })
        ok, errors, _ = validate_spec(spec)
        assert ok is False
        assert any("2-10" in e for e in errors), errors
        assert any("重复" in e for e in errors), errors

    def test_root_must_be_single_card(self):
        spec = _valid_spec()
        spec["blocks"].append({"type": "text", "text": "extra"})
        ok, errors, _ = validate_spec(spec)
        assert ok is False
        assert any("card" in e for e in errors), errors

    def test_table_and_chart_validation(self):
        spec = _valid_spec()
        spec["blocks"][0]["children"].append({
            "type": "table", "headers": ["a", "b"], "rows": [["1"]],
        })
        spec["blocks"][0]["children"].append({
            "type": "chart", "kind": "bar", "labels": ["x", "y"],
            "series": [{"name": "s", "values": [1, 2, 3]}],
        })
        ok, errors, _ = validate_spec(spec)
        assert ok is False
        assert any("列数" in e for e in errors), errors
        assert any("长度必须等于 labels" in e for e in errors), errors


# ──────────────────────────────────────────────────────────────
# 2. fallback_text
# ──────────────────────────────────────────────────────────────

def test_fallback_text_contains_stem_and_options_not_answer():
    spec = _normalized_spec()
    fb = fallback_text(spec)
    assert "中国高考 · 第 3 题" in fb
    assert "下列关于中国高考的说法，正确的是？" in fb
    assert "A. 高考只考一次，不允许复读" in fb
    assert "B. 高考每年举行一次" in fb
    assert "答案" not in fb
    assert "这是解析内容" not in fb


# ──────────────────────────────────────────────────────────────
# 3. render_ui 工具
# ──────────────────────────────────────────────────────────────

def _make_tools(channel="web"):
    svc = AgentToolsService.__new__(AgentToolsService)
    svc.agent_hash = "abcd"
    svc.channel = channel
    svc.ui_cards = []
    return svc


def test_render_ui_registered():
    assert "render_ui" in AgentInitService.AVAILABLE_TOOLS
    assert "render_ui" in AgentInitService.DEFAULT_ENABLED_TOOLS
    assert "render_ui" in TOOL_REGISTRY
    assert is_tool_classified("render_ui")


def test_render_ui_channel_restriction():
    spec = _valid_spec()
    for channel in (None, "wechat", "feishu", "group"):
        svc = _make_tools(channel=channel)
        out = svc.render_ui(spec)
        assert out.startswith("Error:"), out
        assert "渠道" in out
        assert svc.ui_cards == []


def test_render_ui_invalid_spec_returns_error():
    svc = _make_tools("web")
    bad = _valid_spec()
    del bad["blocks"][0]["children"][1]["answer"]
    out = svc.render_ui(bad)
    assert out.startswith("Error: 卡片不合规："), out
    assert "answer" in out
    assert svc.ui_cards == []


def test_render_ui_success_stashes_card_and_ignores_model_id():
    svc = _make_tools("web")
    spec = _valid_spec()
    spec["id"] = "model_supplied_id"
    out = svc.render_ui(spec)
    assert out.startswith("已展示卡片（id=u_"), out
    assert len(svc.ui_cards) == 1
    card = svc.ui_cards[0]
    assert card["ui_id"].startswith("u_") and len(card["ui_id"]) == 10
    assert card["spec"]["id"] == card["ui_id"]
    assert card["spec"]["id"] != "model_supplied_id"
    assert "【题目卡】" in card["spec"]["fallback"]


def test_render_ui_allows_mobile_and_json_string():
    svc = _make_tools("mobile")
    out = svc.render_ui(json.dumps(_valid_spec(), ensure_ascii=False))
    assert out.startswith("已展示卡片（id=u_"), out


# ──────────────────────────────────────────────────────────────
# 4. _convert_history_record 历史注入
# ──────────────────────────────────────────────────────────────

def _make_chat_service_min():
    svc = ChatService.__new__(ChatService)
    return svc


def test_convert_history_record_submitted_correct():
    spec = _normalized_spec()
    svc = _make_chat_service_min()
    out = svc._convert_history_record({
        "role": "assistant",
        "content": "",
        "ui": spec,
        "ui_state": {"picked": "B", "submitted": True, "correct": True, "at": "2026-12-20T00:00:00"},
    })
    assert out[0]["role"] == "assistant"
    assert out[0]["content"] == ""
    reminder = out[1]
    assert reminder["role"] == "system"
    assert "用户选择：B（回答正确）" in reminder["content"]
    assert "下列关于中国高考的说法" in reminder["content"]
    assert "【题目卡】" not in out[0]["content"]


def test_convert_history_record_submitted_wrong():
    spec = _normalized_spec()
    svc = _make_chat_service_min()
    out = svc._convert_history_record({
        "role": "assistant",
        "content": "已出题",
        "ui": spec,
        "ui_state": {"picked": "A", "submitted": True, "correct": False, "at": "x"},
    })
    assert out[0]["content"] == "已出题"
    assert out[1]["role"] == "system"
    assert "用户选择：A（回答错误）" in out[1]["content"]


def test_convert_history_record_unsubmitted_and_meta_nested():
    spec = _normalized_spec()
    svc = _make_chat_service_min()
    out = svc._convert_history_record({
        "role": "assistant",
        "content": "",
        "meta": {"ui": spec, "ui_state": None},
    })
    assert out[1]["role"] == "system"
    assert "用户尚未作答" in out[1]["content"]
    # 原消息不被改写：正文原样返回
    out2 = svc._convert_history_record({
        "role": "assistant",
        "content": spec["fallback"],
        "ui": spec,
        "ui_state": {"picked": "B", "submitted": True, "correct": True},
    })
    assert out2[0]["content"] == spec["fallback"]
    assert out2[0]["content"].count("【题目卡】") == 1
    assert "用户选择：B（回答正确）" in out2[1]["content"]


def test_convert_history_record_no_ui_unchanged():
    svc = _make_chat_service_min()
    out = svc._convert_history_record({"role": "assistant", "content": "普通回答"})
    assert out == {"role": "assistant", "content": "普通回答"}


# ──────────────────────────────────────────────────────────────
# 5. 端点：POST .../messages/{mid}/ui + GET /messages
# ──────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _reg_settings(monkeypatch):
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "open")
    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "")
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


def _register_login(page):
    username = "genui_" + uuid.uuid4().hex[:8]
    r = page.client.post("/api/user/register", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    user_id = r.json()["user_id"]
    r = page.client.post("/api/user/login", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    csrf = (r.json() or {}).get("csrf_token") or page.client.cookies.get("feclaw_csrf")
    if csrf:
        page.client.headers["X-CSRF-Token"] = csrf
    return user_id


def _create_agent(page, name="genui-agent"):
    r = page.client.post("/api/console/agents", json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["agent"]


def _setup_session_with_card(page, *, user_id=None, agent_hash=None, with_ui=True):
    if user_id is None:
        user_id = _register_login(page)
    if agent_hash is None:
        agent_hash = _create_agent(page)["hash"]
    sid = "sess_" + uuid.uuid4().hex[:16]
    mid = str(uuid.uuid4())
    now = datetime.datetime.utcnow().isoformat()
    spec = _normalized_spec("u_" + uuid.uuid4().hex[:8])
    assistant_msg = {"role": "assistant", "content": "", "timestamp": now, "message_id": mid}
    if with_ui:
        assistant_msg["ui"] = spec
    messages = [
        {"role": "user", "content": "出题", "timestamp": now, "message_id": str(uuid.uuid4())},
        assistant_msg,
    ]
    db = page.session()
    try:
        db.add(ConversationSession(
            session_id=sid,
            user_id=int(user_id),
            agent_hash=agent_hash,
            channel=None,
            topic="[web] GenUI 测试",
            messages=json.dumps(messages, ensure_ascii=False),
            message_count=2,
        ))
        if with_ui:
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


def test_submit_first_correct_then_idempotent(page):
    user_id = _register_login(page)
    agent = _create_agent(page)
    env = _setup_session_with_card(page, user_id=user_id, agent_hash=agent["hash"])
    url = f"/api/chat/sessions/{env.session_id}/messages/{env.message_id}/ui"

    r1 = page.client.post(url, json={"choice": "B"})
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    assert body1["ok"] is True
    st = body1["state"]
    assert st["picked"] == "B"
    assert st["submitted"] is True
    assert st["correct"] is True
    assert st["at"]

    # 重复提交（甚至换 choice）幂等返回原状态、不改写
    r2 = page.client.post(url, json={"choice": "A"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["state"] == st

    # /messages 返回 ui + ui_state + 稳定 message_id
    r3 = page.client.get(f"/api/chat/sessions/{env.session_id}/messages")
    assert r3.status_code == 200, r3.text
    msgs = r3.json()["messages"]
    assert len(msgs) == 2
    am = [m for m in msgs if m["role"] == "assistant"][0]
    assert am["message_id"] == env.message_id
    assert am["ui"]["id"] == env.spec["id"]
    assert am["ui_state"] == st

    # 两条存储路径都落到 ui_state
    db = page.session()
    try:
        sess = db.query(ConversationSession).filter_by(session_id=env.session_id).first()
        stored = json.loads(sess.messages)
        am_row = [m for m in stored if m.get("role") == "assistant"][0]
        assert am_row.get("ui_state") == st
        ch = db.query(ChatHistory).filter_by(session_id=env.session_id).first()
        assert ch.meta.get("ui_state") == st
        assert ch.meta.get("ui", {}).get("id") == env.spec["id"]
    finally:
        db.close()


def test_submit_wrong_returns_correct_false(page):
    user_id = _register_login(page)
    agent = _create_agent(page)
    env = _setup_session_with_card(page, user_id=user_id, agent_hash=agent["hash"])
    url = f"/api/chat/sessions/{env.session_id}/messages/{env.message_id}/ui"
    r = page.client.post(url, json={"choice": "A"})
    assert r.status_code == 200, r.text
    st = r.json()["state"]
    assert st["picked"] == "A" and st["submitted"] is True and st["correct"] is False

    r2 = page.client.get(f"/api/chat/sessions/{env.session_id}/messages")
    am = [m for m in r2.json()["messages"] if m["role"] == "assistant"][0]
    assert am["ui_state"]["submitted"] is True
    assert am["ui_state"]["correct"] is False


def test_submit_invalid_choice_400(page):
    user_id = _register_login(page)
    agent = _create_agent(page)
    env = _setup_session_with_card(page, user_id=user_id, agent_hash=agent["hash"])
    url = f"/api/chat/sessions/{env.session_id}/messages/{env.message_id}/ui"
    r = page.client.post(url, json={"choice": "Z"})
    assert r.status_code == 400, r.text
    # 未提交前 /messages 返回 ui_state=null
    r2 = page.client.get(f"/api/chat/sessions/{env.session_id}/messages")
    am = [m for m in r2.json()["messages"] if m["role"] == "assistant"][0]
    assert am["ui_state"] is None


def test_submit_no_ui_404(page):
    user_id = _register_login(page)
    agent = _create_agent(page)
    env = _setup_session_with_card(page, user_id=user_id, agent_hash=agent["hash"], with_ui=False)
    url = f"/api/chat/sessions/{env.session_id}/messages/{env.message_id}/ui"
    r = page.client.post(url, json={"choice": "B"})
    assert r.status_code == 404, r.text


def test_submit_cross_session_and_other_user_404(page):
    user_id = _register_login(page)
    agent = _create_agent(page)
    env = _setup_session_with_card(page, user_id=user_id, agent_hash=agent["hash"])
    other = _setup_session_with_card(page, user_id=user_id, agent_hash=agent["hash"])

    # 用另一会话的 sid 提交本会话的 message_id → 404
    r = page.client.post(
        f"/api/chat/sessions/{other.session_id}/messages/{env.message_id}/ui",
        json={"choice": "B"},
    )
    assert r.status_code == 404, r.text

    # 他人的会话 → 404
    foreign = _setup_session_with_card(page, user_id=int(user_id) + 9999, agent_hash=agent["hash"])
    r2 = page.client.post(
        f"/api/chat/sessions/{foreign.session_id}/messages/{foreign.message_id}/ui",
        json={"choice": "B"},
    )
    assert r2.status_code == 404, r2.text


# ──────────────────────────────────────────────────────────────
# 6. 前端静态契约
# ──────────────────────────────────────────────────────────────

def test_frontend_assets_wired():
    with open(os.path.join(ROOT, "templates", "agent_chat.html"), encoding="utf-8") as fh:
        html = fh.read()
    assert "/static/css/genui.css" in html
    assert "/static/js/genui.js" in html
    assert "eventType === 'ui'" in html
    assert "_renderGenUIInMount" in html


def test_genui_js_no_innerhtml_and_svg_dom():
    with open(os.path.join(ROOT, "static", "js", "genui.js"), encoding="utf-8") as fh:
        js = fh.read()
    assert "innerHTML" not in js
    assert "createElementNS" in js
    assert "textContent" in js
    assert "FeClawGenUI" in js
    assert "radiogroup" in js
    assert "aria-checked" in js


def test_genui_css_and_assets_exist():
    css_path = os.path.join(ROOT, "static", "css", "genui.css")
    assert os.path.isfile(css_path)
    with open(css_path, encoding="utf-8") as fh:
        css = fh.read()
    assert "min-height: 44px" in css
    assert ".bubble > .genui-mount" in css


# ──────────────────────────────────────────────────────────────
# 7. 卡片按顺序内联：after_chars 锚点
# ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_render_ui_records_after_chars_at_stream_position():
    """text → render_ui tool_result → text：after_chars 记录工具调用前已流出文本长度。"""
    from models.chat import ChatEventType
    from services.tools.base import Step

    spec = _normalized_spec("u_12345678")
    card = {"ui_id": "u_12345678", "spec": spec}
    svc = ChatService.__new__(ChatService)
    svc.agent_hash = "abcd"
    svc.channel = "api"
    svc.tools = SimpleNamespace(ui_cards=[card])
    svc.executor = SimpleNamespace()

    async def fake_chat(messages=None):
        yield Step(step_type="token", content="先讲两句\U0001f642")
        yield Step(
            step_type="tool_result",
            content="",
            tool_name="render_ui",
            tool_result="已展示卡片（id=u_12345678）。",
        )
        yield Step(step_type="token", content="后面的补充说明")

    svc.executor.chat_with_tools = fake_chat
    events = []
    async for evt in svc._stream_ai_response([{"role": "user", "content": "出题"}]):
        events.append(evt)

    before = "先讲两句\U0001f642"
    assert len(before) == 5  # Unicode 码点口径（emoji 算 1）
    # 同一 spec dict 对象：card / _turn_ui_cards / SSE metadata 全部带上 after_chars
    assert spec["after_chars"] == len(before)
    assert card["spec"] is spec
    assert svc._turn_ui_cards[-1]["spec"] is spec
    assert svc._turn_ui_cards[-1]["spec"]["after_chars"] == len(before)
    ui_results = [e for e in events
                  if e.type == ChatEventType.TOOL_RESULT
                  and (e.metadata or {}).get("ui")]
    assert len(ui_results) == 1
    ui_spec = ui_results[0].metadata["ui"]["spec"]
    assert ui_spec is spec
    assert ui_spec["after_chars"] == len(before)


def test_frontend_genui_inline_anchor_wiring():
    with open(os.path.join(ROOT, "templates", "agent_chat.html"), encoding="utf-8") as fh:
        html = fh.read()
    assert "function _splitByCodePoints" in html
    assert "Array.from(String(str || ''))" in html
    assert "after_chars" in html
    assert "function _renderAssistantBody" in html
    assert "el._genui" in html
    assert ("_attachGenUI(aiMessageEl, data.ui_id || data.spec.id || '', "
            "data.spec, null, fullContent)") in html
    # 不再无条件 appendChild 到 bubble-wrap 末尾
    assert "wrap.appendChild(mount)" not in html
    # 历史回放按 after_chars 内联切分
    assert "genui-after" in html
    assert "_splitByCodePoints(content, ui.after_chars)" in html
