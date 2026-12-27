"""Part 3A —— 注册收尾引导页 + 创建二选一 + initialize mark_configured。

覆盖：
1. `/onboarding/create-agent`：flag 关闭 404 / 未登录 302 /login / 已有 Agent 302 / /
   页面渲染两个选项与文案；
2. `/api/console/agents/{id|by-hash}/initialize` 的 `mark_configured`：
   初始化成功 / already_initialized 补写 configured_at；不传保持原样；
3. 跳转链：注册 redirect、出境页 next_url、/verify-student 的跳过与认证后目标；
4. 创建弹窗/页面静态断言学习向导路径目标 URL 语义，以及模板 + initialize 流程 API 测试。
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import AgentProfile, User
from utils.auth import create_jwt_token

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_CREATE_PAGE = "/onboarding/create-agent"


# ======================================================================
# Fixtures
# ======================================================================

@pytest.fixture
def page(isolated_runtime):
    app = main.create_app(
        mode="normal",
        expose_docs=False,
        desktop_enabled=False,
        start_background_tasks=False,
        runtime=isolated_runtime,
    )
    return SimpleNamespace(
        client=TestClient(app),
        session=isolated_runtime.db.session_factory,
    )


@pytest.fixture(autouse=True)
def _base_settings(monkeypatch):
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
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", False)
    yield


def _seed_user(session_factory, *, student_verified=False, student_no=None):
    db = session_factory()
    try:
        username = "onb_" + uuid.uuid4().hex[:10]
        user = User(
            username=username,
            password_hash="x",
            salt=None,
            is_admin=False,
            student_verified=student_verified,
            student_no=student_no,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id, username
    finally:
        db.close()


def _seed_agent(session_factory, user_id, *, status="pending", configured_at=None, name="测试助手"):
    db = session_factory()
    try:
        agent = AgentProfile(
            user_id=user_id,
            hash=uuid.uuid4().hex[:8],
            totp_secret="JBSWY3DPEHPK3PXP",
            name=name,
            status=status,
            configured_at=configured_at,
            created_at=datetime.utcnow(),
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)
        return agent.id, agent.hash
    finally:
        db.close()


def _login(page, user_id, username):
    token = create_jwt_token({"user_id": user_id, "username": username})
    page.client.cookies.set("feclaw_jwt", token)


def _register_and_login(page, monkeypatch, prefix="flow"):
    """通过真实注册/登录接口拿 cookie + CSRF header，用于 API 流程测试。"""
    username = prefix + "_" + uuid.uuid4().hex[:8]
    reg = page.client.post("/api/user/register", json={
        "username": username, "password": "pw123456",
    })
    assert reg.status_code == 200, reg.text
    resp = page.client.post("/api/user/login", json={
        "username": username, "password": "pw123456",
    })
    assert resp.status_code == 200, resp.text
    csrf = (resp.json() or {}).get("csrf_token") or page.client.cookies.get("feclaw_csrf")
    if csrf:
        page.client.headers["X-CSRF-Token"] = csrf
    return reg.json()["user_id"], username


# ======================================================================
# 1. /onboarding/create-agent 页面
# ======================================================================

def test_create_page_404_when_flag_off(page):
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)
    resp = page.client.get(_CREATE_PAGE, follow_redirects=False)
    assert resp.status_code == 404, resp.text


def test_create_page_404_anonymous_when_flag_off(page):
    resp = page.client.get(_CREATE_PAGE, follow_redirects=False)
    assert resp.status_code == 404, resp.text


def test_create_page_anonymous_redirects_to_login(page, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", True)
    resp = page.client.get(_CREATE_PAGE, follow_redirects=False)
    assert resp.status_code == 302, resp.text
    assert resp.headers["location"] == "/login"


def test_create_page_redirects_home_when_user_has_agent(page, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", True)
    user_id, username = _seed_user(page.session)
    _seed_agent(page.session, user_id)
    _login(page, user_id, username)

    resp = page.client.get(_CREATE_PAGE, follow_redirects=False)
    assert resp.status_code == 302, resp.text
    assert resp.headers["location"] == "/"


def test_create_page_renders_cards_and_copy(page, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", True)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(_CREATE_PAGE)
    assert resp.status_code == 200, resp.text
    html = resp.text
    for text in (
        "注册完成",
        "要不要先创建一个智能体？",
        "学习向导",
        "推荐",
        "帮你分析题目、整理知识，直接开始对话",
        "自定义",
        "自己配置人格与指令",
        "创建并开始对话",
        "创建并进入配置",
        "暂时不创建，先去控制台",
        'href="/dashboard"',
        "/static/js/token-sync.js",
        "internal::learning",
        "mark_configured",
        "/chat?agent=",
        "/configure",
        "我的助手",
    ):
        assert text in html, text
    assert "学习助手" not in html


# ======================================================================
# 2. initialize mark_configured
# ======================================================================

def _fake_initialize(agent, db, calls=None):
    def _fn(db_, agent_, persona, tools_config, agent_config, template_id):
        if calls is not None:
            calls.append(template_id)
        agent_.status = "initialized"
        agent_.initialized_at = datetime.utcnow()
        db_.commit()
        return {"status": "success"}
    return _fn


def _get_agent_row(page, agent_id):
    db = page.session()
    try:
        return db.query(AgentProfile).filter(AgentProfile.id == agent_id).first()
    finally:
        db.close()


def test_initialize_mark_configured_true_sets_configured_at(page, monkeypatch):
    from routers import console

    monkeypatch.setattr(console.agent_init_service, "initialize_agent", _fake_initialize(None, None))
    _register_and_login(page, monkeypatch)

    created = page.client.post("/api/console/agents", json={"name": "我的助手"})
    assert created.status_code == 200, created.text
    agent_id = created.json()["agent"]["id"]

    resp = page.client.post(
        f"/api/console/agents/{agent_id}/initialize",
        json={"mark_configured": True},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "success"
    assert _get_agent_row(page, agent_id).configured_at is not None


def test_initialize_without_mark_configured_leaves_configured_at_none(page, monkeypatch):
    from routers import console

    monkeypatch.setattr(console.agent_init_service, "initialize_agent", _fake_initialize(None, None))
    _register_and_login(page, monkeypatch)

    created = page.client.post("/api/console/agents", json={"name": "我的助手"})
    agent_id = created.json()["agent"]["id"]

    resp = page.client.post(f"/api/console/agents/{agent_id}/initialize", json={})
    assert resp.status_code == 200, resp.text
    assert _get_agent_row(page, agent_id).configured_at is None

    # 空 body 也不报错、不写 configured_at
    created2 = page.client.post("/api/console/agents", json={"name": "我的助手2"})
    agent_id2 = created2.json()["agent"]["id"]
    resp2 = page.client.post(f"/api/console/agents/{agent_id2}/initialize")
    assert resp2.status_code == 200, resp2.text
    assert _get_agent_row(page, agent_id2).configured_at is None


def test_already_initialized_by_id_can_backfill_configured_at(page):
    user_id, username = _seed_user(page.session)
    agent_id, _ = _seed_agent(page.session, user_id, status="initialized", configured_at=None)
    _login(page, user_id, username)
    token = page.client.cookies.get("feclaw_csrf")
    page.client.cookies.set("feclaw_csrf", "test-csrf")
    page.client.headers["X-CSRF-Token"] = "test-csrf"

    resp = page.client.post(
        f"/api/console/agents/{agent_id}/initialize",
        json={"mark_configured": True},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "already_initialized"
    assert _get_agent_row(page, agent_id).configured_at is not None


def test_already_initialized_by_hash_without_flag_keeps_none(page):
    user_id, username = _seed_user(page.session)
    agent_id, agent_hash = _seed_agent(page.session, user_id, status="initialized", configured_at=None)
    _login(page, user_id, username)
    page.client.cookies.set("feclaw_csrf", "test-csrf")
    page.client.headers["X-CSRF-Token"] = "test-csrf"

    resp = page.client.post(f"/api/console/agents/by-hash/{agent_hash}/initialize", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "already_initialized"
    assert _get_agent_row(page, agent_id).configured_at is None

    # 再传 mark_configured=true → 补写
    resp2 = page.client.post(
        f"/api/console/agents/by-hash/{agent_hash}/initialize",
        json={"mark_configured": True},
    )
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["status"] == "already_initialized"
    assert _get_agent_row(page, agent_id).configured_at is not None


def test_learning_template_flow_sets_template_and_configured_at(page, monkeypatch):
    """学习向导路径：create(template_id) → initialize(template_id + mark_configured) → /chat?agent=id。"""
    from routers import console
    from services.template_manager import TemplateManager

    db = page.session()
    try:
        TemplateManager.seed_builtin_templates(db)
    finally:
        db.close()

    calls = []
    def _fn(db_, agent_, persona, tools_config, agent_config, template_id):
        calls.append(template_id)
        agent_.status = "initialized"
        agent_.initialized_at = datetime.utcnow()
        if template_id:
            agent_.template_id = template_id
            tpl = TemplateManager.get_template(db_, template_id)
            if tpl:
                agent_.template_version = tpl.version
        db_.commit()
        return {"status": "success"}

    monkeypatch.setattr(console.agent_init_service, "initialize_agent", _fn)
    _register_and_login(page, monkeypatch)

    created = page.client.post(
        "/api/console/agents",
        json={"name": "学习向导", "template_id": "internal::learning"},
    )
    assert created.status_code == 200, created.text
    agent = created.json()["agent"]

    resp = page.client.post(
        f"/api/console/agents/{agent['id']}/initialize",
        json={"template_id": "internal::learning", "mark_configured": True},
    )
    assert resp.status_code == 200, resp.text
    assert calls == ["internal::learning"]

    row = _get_agent_row(page, agent["id"])
    assert row.template_id == "internal::learning"
    assert row.template_version == "1.2.0"
    assert row.configured_at is not None

    # 页面跳转目标 /chat?agent={id} 会 302 到 /agent/{hash}/chat
    chat = page.client.get(f"/chat?agent={agent['id']}", follow_redirects=False)
    assert chat.status_code == 302
    assert chat.headers["location"] == f"/agent/{agent['hash']}/chat"


# ======================================================================
# 3. 跳转链
# ======================================================================

@pytest.mark.parametrize("legal,student,onboarding,expected", [
    (True, True, True, "/onboarding/cross-border"),
    (True, False, False, "/onboarding/cross-border"),
    (False, True, True, "/verify-student"),
    (False, True, False, "/verify-student"),
    (False, False, True, "/onboarding/create-agent"),
    (False, False, False, "/"),
])
def test_register_redirect_chain(page, monkeypatch, legal, student, onboarding, expected):
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", legal)
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", student)
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", onboarding)

    body = {"username": "chain_" + uuid.uuid4().hex[:8], "password": "pw123456"}
    if legal:
        body["agreement_accepted"] = True
        body["age_14_confirmed"] = True
    resp = page.client.post("/api/user/register", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["redirect"] == expected


@pytest.mark.parametrize("student,onboarding,expected", [
    (True, True, "/verify-student"),
    (True, False, "/verify-student"),
    (False, True, "/onboarding/create-agent"),
    (False, False, "/"),
])
def test_cross_border_next_url_chain(page, monkeypatch, student, onboarding, expected):
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", student)
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", onboarding)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get("/onboarding/cross-border")
    assert resp.status_code == 200, resp.text
    assert f'window.location.href = "{expected}"' in resp.text


def test_verify_student_page_next_url_and_after_verified(page, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", True)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get("/verify-student")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'var NEXT_URL = "/onboarding/create-agent";' in html
    assert 'var NEXT_AFTER_VERIFIED = "/onboarding/create-agent";' in html
    assert "window.location.href = NEXT_URL;" in html


def test_verify_student_page_with_existing_agent_keeps_reload(page, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", True)
    user_id, username = _seed_user(page.session)
    _seed_agent(page.session, user_id)
    _login(page, user_id, username)

    resp = page.client.get("/verify-student")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'var NEXT_URL = "/onboarding/create-agent";' in html
    assert 'var NEXT_AFTER_VERIFIED = null;' in html


def test_verify_student_page_flag_off_next_url_home(page, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_ONBOARDING_ENABLED", False)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get("/verify-student")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'var NEXT_URL = "/";' in html
    assert 'var NEXT_AFTER_VERIFIED = null;' in html


# ======================================================================
# 4. 创建弹窗 / 页面静态断言
# ======================================================================

def test_dashboard_create_modal_two_choice_static():
    path = os.path.join(_ROOT, "templates", "dashboard.html")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()

    for phrase in (
        "学习向导",
        "推荐",
        "帮你分析题目、整理知识，直接开始对话",
        "自定义",
        "自己配置人格与指令",
        "创建并开始对话",
        "创建并进入配置",
        "internal::learning",
        "mark_configured: true",
        "/chat?agent=${agent.id}",
        "/agent/${agent.hash}/configure",
        "我的助手",
        "默认“学习向导”",
        "默认“我的助手”",
    ):
        assert phrase in text, phrase
    assert "学习助手" not in text

    # 旧模板网格保留但隐藏，且不再调用模板列表加载
    assert 'id="templateGrid"' in text
    assert 'style="display:none;"' in text
    assert "loadTemplateList(false);" not in text


def test_onboarding_page_js_flow_static():
    path = os.path.join(_ROOT, "templates", "onboarding_create_agent.html")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()

    assert "internal::learning" in text
    assert "mark_configured: true" in text
    assert "'/chat?agent=' + agent.id" in text
    assert "'/agent/' + agent.hash + '/configure'" in text
    assert "template_id: LEARNING_TEMPLATE_ID" in text
    assert "mark_configured" in text
    assert "token-sync.js" in text
