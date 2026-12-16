"""学生认证页面（Part 2B）—— GET /verify-student 路由与 HTML 测试。

覆盖：开关关闭 404、未登录 302 /login、未认证用户渲染表单与配额对比、
已认证用户显示已完成与学号（只显示本人）。
"""

import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import User
from utils.auth import create_jwt_token

PAGE_PATH = "/verify-student"

INTRO_COPY = (
    "如果您是深圳中学（高中部）学生，完成认证可提升内测用量限额，"
    "并且忘记密码可更快找回。"
)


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
def _verify_page_settings(monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)
    yield


def _seed_user(session_factory, *, student_verified=False, student_no=None):
    db = session_factory()
    try:
        username = "vspage_" + uuid.uuid4().hex[:10]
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


def _login(page, user_id, username):
    token = create_jwt_token({"user_id": user_id, "username": username})
    page.client.cookies.set("feclaw_jwt", token)


def test_page_404_when_flag_off(page, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH, follow_redirects=False)
    assert resp.status_code == 404, resp.text


def test_page_404_anonymous_when_flag_off(page, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)

    resp = page.client.get(PAGE_PATH, follow_redirects=False)
    assert resp.status_code == 404, resp.text


def test_anonymous_redirects_to_login(page):
    resp = page.client.get(PAGE_PATH, follow_redirects=False)
    assert resp.status_code == 302, resp.text
    assert resp.headers["location"] == "/login"


def test_unverified_user_renders_form_and_quota(page, monkeypatch):
    monkeypatch.setattr(settings, "GENERAL_DAILY_POINTS", 77)
    monkeypatch.setattr(settings, "STUDENT_DAILY_POINTS", 888)
    user_id, username = _seed_user(page.session)
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH)
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert INTRO_COPY in html
    assert 'name="real_name"' in html
    assert 'name="student_no"' in html
    assert "我授权 FeClaw 收集并核验我的姓名和学号" in html
    assert "提交认证" in html
    assert "跳过" in html
    assert "每天 77 次" in html
    assert "每天 888 次" in html
    assert "/static/js/token-sync.js" in html
    # 普通用户（未认证）身份高亮
    assert "quota-badge" in html


def test_verified_user_shows_completed_without_student_no(page):
    user_id, username = _seed_user(
        page.session, student_verified=True, student_no="20240099"
    )
    _login(page, user_id, username)

    resp = page.client.get(PAGE_PATH)
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "已完成" in html
    assert "20240099" not in html
    assert "返回首页" in html
