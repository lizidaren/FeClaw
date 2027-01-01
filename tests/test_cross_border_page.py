"""数据出境同意页面（Part 1.7）—— 路由与 HTML 集成测试。

覆盖：

1. 未登录 GET ``/onboarding/cross-border`` → 302 ``/login``；
2. 已登录 GET → 200，包含标题、三段正文、两个按钮；
3. 已同意用户 GET → 页面显示「已同意」；
4. 已拒绝用户 GET → 页面显示「已拒绝」。

不测浏览器内 JS 行为（fetch/跳转），只测路由与渲染；同意写入的 API
行为已有 ``tests/test_cross_border_consent.py`` 覆盖。

实现：``isolated_runtime``（per-test 临时 SQLite）+ ``create_app(runtime=...)``，
通过真实 ``feclaw_jwt`` cookie 走页面鉴权依赖，不 override 认证依赖。
"""

import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import User
from utils.auth import create_jwt_token

PAGE_PATH = "/onboarding/cross-border"

LEAD_TEXT = "部分模型算力服务位于境外（Qwen4-35b-a3b 和 GPT 6 Luna），如欲使用，你需要同意数据出境。"
DETAIL_1 = (
    "这些模型由海外服务商提供推理服务（例如 OpenRouter）。使用这些模型时，你发送的消息，"
    "以及被选为对话上下文的工作区信息，会被传输到境外处理。"
)
DETAIL_2 = (
    "我们不会发送你的账号、密码或学生认证信息（姓名、学号），除非你在对话中主动提及。"
)
DETAIL_3 = (
    "你可以拒绝。拒绝不影响基础功能，只是不使用海外模型；之后也可以在设置里修改。"
)

@pytest.fixture(autouse=True)
def _legal_onboarding_enabled(monkeypatch):
    """既有页面用例测的是「开关打开」时的部署行为。"""
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
    yield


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


def _seed_user(session_factory, *, cross_border_consent=None):
    db = session_factory()
    try:
        username = "cbpage_" + uuid.uuid4().hex[:10]
        user = User(
            username=username,
            password_hash="x",
            salt=None,
            is_admin=False,
            cross_border_consent=cross_border_consent,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id, username
    finally:
        db.close()


def _login(page, user_id, username):
    token = create_jwt_token({"user_id": user_id, "username": username})
    page.client.cookies.set("feclaw_jwt", token)


def test_anonymous_redirects_to_login(page):
    resp = page.client.get(PAGE_PATH, follow_redirects=False)
    assert resp.status_code == 302, resp.text
    assert resp.headers["location"] == "/login"


def test_next_url_defaults_to_home(page, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH)
    assert resp.status_code == 200, resp.text
    assert 'window.location.href = "/"' in resp.text


def test_next_url_points_to_verify_student_when_enabled(page, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH)
    assert resp.status_code == 200, resp.text
    assert 'window.location.href = "/verify-student"' in resp.text


def test_next_url_uses_valid_relative_path(page, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH, params={"next": "/chat/8d85?foo=1"})
    assert resp.status_code == 200, resp.text
    assert 'window.location.href = "/chat/8d85?foo=1"' in resp.text


@pytest.mark.parametrize(
    "bad_next",
    [
        "https://evil.com",
        "//evil.com",
        "/\\evil.com",
        "http://evil.com/x",
    ],
)
def test_next_url_rejects_unsafe_values(page, monkeypatch, bad_next):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH, params={"next": bad_next})
    assert resp.status_code == 200, resp.text
    assert 'window.location.href = "/verify-student"' in resp.text
    assert "evil.com" not in resp.text


def test_next_url_empty_falls_back_to_default(page, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH, params={"next": ""})
    assert resp.status_code == 200, resp.text
    assert 'window.location.href = "/verify-student"' in resp.text


def test_logged_in_renders_consent_page(page):
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH)
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "关于数据出境" in html
    assert LEAD_TEXT in html
    assert DETAIL_1 in html
    assert DETAIL_2 in html
    assert DETAIL_3 in html
    assert "同意并继续" in html
    assert "暂不同意，继续" in html
    assert "/static/js/token-sync.js" in html


def test_accepted_user_shows_current_choice(page):
    user_id, username = _seed_user(page.session, cross_border_consent=True)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH)
    assert resp.status_code == 200, resp.text
    assert "当前选择：已同意" in resp.text


def test_declined_user_shows_current_choice(page):
    user_id, username = _seed_user(page.session, cross_border_consent=False)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH)
    assert resp.status_code == 200, resp.text
    assert "当前选择：已拒绝" in resp.text


def test_page_404_when_legal_flag_off(page, monkeypatch):
    """LEGAL_ONBOARDING_ENABLED=False（默认）：页面 404。"""
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH)
    assert resp.status_code == 404, resp.text


def test_page_404_anonymous_when_legal_flag_off(page, monkeypatch):
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)

    resp = page.client.get(PAGE_PATH, follow_redirects=False)
    assert resp.status_code == 404, resp.text
