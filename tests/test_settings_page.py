"""设置页（Part 2B）—— 学生认证入口卡片测试。"""

import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import User
from models.student_verification import StudentVerification
from utils.auth import create_jwt_token

SETTINGS_PATH = "/settings"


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
def _settings_page_flags(monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)
    yield


def _seed_user(session_factory, *, student_verified=False, student_no=None):
    db = session_factory()
    try:
        username = "setpage_" + uuid.uuid4().hex[:10]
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


def _seed_pending(session_factory, user_id):
    db = session_factory()
    try:
        sv = StudentVerification(
            user_id=user_id,
            real_name="张三",
            student_no="20240001",
            status="pending",
            source="api",
            attempts=1,
        )
        db.add(sv)
        db.commit()
    finally:
        db.close()


def _login(page, user_id, username):
    token = create_jwt_token({"user_id": user_id, "username": username})
    page.client.cookies.set("feclaw_jwt", token)


def test_settings_shows_verify_link_when_enabled_unverified(page):
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(SETTINGS_PATH)
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "student-verification-card" in html
    assert 'href="/verify-student"' in html
    assert "未认证" in html


def test_settings_shows_verified_status(page):
    user_id, username = _seed_user(
        page.session, student_verified=True, student_no="20240077"
    )
    _login(page, user_id, username)

    resp = page.client.get(SETTINGS_PATH)
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "已认证" in html
    assert "20240077" in html
    assert 'href="/verify-student"' not in html


def test_settings_shows_pending_retry_status(page):
    user_id, username = _seed_user(page.session)
    _seed_pending(page.session, user_id)
    _login(page, user_id, username)

    resp = page.client.get(SETTINGS_PATH)
    assert resp.status_code == 200, resp.text
    assert "核验中，稍后自动重试" in resp.text


def test_settings_hides_student_card_when_flag_off(page, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(SETTINGS_PATH)
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "student-verification-card" not in html
    assert 'href="/verify-student"' not in html
