"""注册页（Part 2A）—— GET /register 页面与注册跳转链测试。"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import User
from utils.auth import create_jwt_token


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
def _register_settings(monkeypatch):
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
    yield


def _register(page, **body):
    return page.client.post("/api/user/register", json=body)


# ======================================================================
# GET /register
# ======================================================================

def test_register_page_200(page):
    resp = page.client.get("/register")
    assert resp.status_code == 200, resp.text
    assert "注册" in resp.text
    assert "id=\"usernameInput\"" in resp.text
    assert "id=\"passwordInput\"" in resp.text
    assert "id=\"emailInput\"" in resp.text


def test_register_page_invite_from_url_is_hidden(page):
    resp = page.client.get("/register?invite=ABC")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'type="hidden"' in html
    assert 'id="inviteCodeInput"' in html
    assert 'value="ABC"' in html


def test_register_page_without_invite_shows_input(page):
    resp = page.client.get("/register")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'type="hidden"' not in html
    assert 'id="inviteCodeInput"' in html
    assert 'type="text"' in html


def test_register_page_shows_legal_checkboxes_when_flag_on(page, monkeypatch):
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
    resp = page.client.get("/register")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "我已年满 14 周岁" in html
    assert "我已阅读并同意" in html
    assert 'href="/legal/terms"' in html
    assert 'href="/legal/privacy"' in html
    assert "《用户协议》" in html
    assert "《隐私政策》" in html


def test_register_page_hides_legal_checkboxes_when_flag_off(page):
    resp = page.client.get("/register")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "我已年满 14 周岁" not in html
    assert "我已阅读并同意" not in html


def test_register_page_redirects_when_logged_in(page):
    db = page.session()
    try:
        user = User(username="loggedin", password_hash="x", salt=None, is_admin=False)
        db.add(user)
        db.commit()
        db.refresh(user)
        uid = user.id
    finally:
        db.close()
    token = create_jwt_token({"user_id": uid, "username": "loggedin"})
    page.client.cookies.set("feclaw_jwt", token)

    resp = page.client.get("/register", follow_redirects=False)
    assert resp.status_code == 302, resp.text
    assert resp.headers["location"] == "/"


# ======================================================================
# 注册接口：年龄校验
# ======================================================================

def test_register_age_required_when_legal_flag_on(page, monkeypatch):
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
    resp = _register(
        page,
        username="agecheck",
        password="pw123456",
        agreement_accepted=True,
    )
    assert resp.status_code == 400, resp.text
    assert resp.json() == {
        "status": "error",
        "error": "age_required",
        "message": "请确认你已年满 14 周岁",
    }


def test_register_with_age_succeeds_when_legal_flag_on(page, monkeypatch):
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
    resp = _register(
        page,
        username="ageok",
        password="pw123456",
        agreement_accepted=True,
        age_14_confirmed=True,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "success"


def test_register_age_not_required_when_legal_flag_off(page):
    resp = _register(page, username="agenotneed", password="pw123456")
    assert resp.status_code == 200, resp.text


# ======================================================================
# 跳转链
# ======================================================================

@pytest.mark.parametrize(
    "legal,student,expected",
    [
        (True, True, "/onboarding/cross-border"),
        (True, False, "/onboarding/cross-border"),
        (False, True, "/verify-student"),
        (False, False, "/"),
    ],
)
def test_registration_redirect_chain(page, monkeypatch, legal, student, expected):
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", legal)
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", student)
    body = {
        "username": "redirect_" + str(int(legal)) + str(int(student)),
        "password": "pw123456",
    }
    if legal:
        body["agreement_accepted"] = True
        body["age_14_confirmed"] = True
    resp = _register(page, **body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["redirect"] == expected


# ======================================================================
# 登录页文案
# ======================================================================

def test_login_page_links_to_register_when_open(page):
    resp = page.client.get("/login")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'href="/register"' in html
    assert "lizidaren@firstentrance.net" not in html
    assert "账号由管理员开通" not in html


def test_login_page_closed_shows_admin_contact(page, monkeypatch):
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "closed")
    monkeypatch.setattr(settings, "OPERATOR_CONTACT_EMAIL", "admin@example.com")
    resp = page.client.get("/login")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "账号由管理员开通" in html
    assert "admin@example.com" in html


def test_login_page_closed_without_email_shows_generic_admin(page, monkeypatch):
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "closed")
    monkeypatch.setattr(settings, "OPERATOR_CONTACT_EMAIL", "")
    resp = page.client.get("/login")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "账号由管理员开通" in html
    assert "mailto:" not in html
