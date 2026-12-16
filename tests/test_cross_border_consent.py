"""
数据出境单独同意（Part 1.6）—— 字段/API/注册跳转。

覆盖：

1. 新用户注册后 ``redirect == "/onboarding/cross-border"``；
2. 未登录 GET/POST → 401；
3. POST ``accepted=true`` → accepted，版本/时间写入；
4. POST ``accepted=false`` → declined，账号仍可继续使用；
5. 再次 POST 可覆盖；
6. 迁移 plan/apply 幂等（见 tests/test_student_verification_migration.py）。

只记录同意，不做海外模型路由 —— 本文件不涉及任何模型调用。
"""

import pytest
from fastapi.testclient import TestClient

from config import settings
from main import app


# ======================================================================
# 基础设施
# ======================================================================

@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_limiters():
    """每个用例前清空限流桶（进程内单例，避免用例间互相污染）。"""
    from services import rate_limiter as rl

    for limiter in (rl.login_limiter, rl.login_ip_limiter, rl.register_limiter):
        limiter.clear()
    yield


@pytest.fixture(autouse=True)
def _registration_settings(monkeypatch):
    """注册走 open 模式，避免开发机 .env 影响用例。"""
    monkeypatch.setattr(settings, "OAUTH_ENABLED", False)
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "open")
    monkeypatch.setattr(settings, "REGISTRATION_DEFAULT_TIER", "free")
    # 既有出境同意用例测的是「开关打开」时的部署行为
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
    yield


def _seed_user(real_db, name="cb_user", password="pw123456"):
    from models.database import User
    from utils.auth import hash_password

    db = real_db()
    try:
        user = User(
            username=name,
            password_hash=hash_password(password),
            salt=None,
            is_admin=False,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id
    finally:
        db.close()


def _login_headers(client, name="cb_user", password="pw123456"):
    """登录后改用 Bearer（不依赖 CSRF cookie，聚焦同意端点本身）。"""
    resp = client.post("/api/user/login", json={"username": name, "password": password})
    assert resp.status_code == 200, resp.text
    token = resp.json()["token"]
    client.cookies.clear()
    return {"Authorization": f"Bearer {token}"}


def _post_consent(client, headers, accepted):
    return client.post(
        "/api/user/cross-border-consent",
        json={"accepted": accepted},
        headers=headers,
    )


def _user_row(real_db, uid):
    from models.database import User

    db = real_db()
    try:
        return db.query(User).filter(User.id == uid).first()
    finally:
        db.close()


# ======================================================================
# 1. 注册跳转
# ======================================================================

def test_registration_redirects_to_cross_border(real_db, client):
    resp = client.post(
        "/api/user/register",
        json={
            "username": "cb_newbie",
            "password": "pw123456",
            "agreement_accepted": True,
            "age_14_confirmed": True,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["redirect"] == "/onboarding/cross-border"


# ======================================================================
# 2. 未登录
# ======================================================================

def test_anonymous_get_is_401(client):
    resp = client.get("/api/user/cross-border-consent")
    assert resp.status_code == 401, resp.text


def test_anonymous_post_is_401(client):
    resp = client.post("/api/user/cross-border-consent", json={"accepted": True})
    assert resp.status_code == 401, resp.text


# ======================================================================
# 3./4./5. 状态读写
# ======================================================================

def test_unset_before_asked(real_db, client):
    _seed_user(real_db)
    headers = _login_headers(client)

    resp = client.get("/api/user/cross-border-consent", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "status": "unset",
        "version": None,
        "accepted_at": None,
    }


def test_accept_writes_version_and_time(real_db, client):
    uid = _seed_user(real_db)
    headers = _login_headers(client)

    resp = _post_consent(client, headers, True)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "accepted"
    assert body["version"] == settings.CROSS_BORDER_CONSENT_VERSION
    assert body["accepted_at"]

    user = _user_row(real_db, uid)
    assert user.cross_border_consent is True
    assert user.cross_border_consent_version == settings.CROSS_BORDER_CONSENT_VERSION
    assert user.cross_border_consent_at is not None

    # GET 回读一致
    got = client.get("/api/user/cross-border-consent", headers=headers)
    assert got.status_code == 200, got.text
    assert got.json()["status"] == "accepted"


def test_decline_keeps_account_usable(real_db, client):
    uid = _seed_user(real_db)
    headers = _login_headers(client)

    resp = _post_consent(client, headers, False)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "declined"

    user = _user_row(real_db, uid)
    assert user.cross_border_consent is False
    assert user.cross_border_consent_version == settings.CROSS_BORDER_CONSENT_VERSION

    # 拒绝不影响使用：同一会话仍能访问其它需登录端点
    me = client.get("/api/user/permissions", headers=headers)
    assert me.status_code == 200, me.text


def test_repost_overrides_previous_choice(real_db, client):
    uid = _seed_user(real_db)
    headers = _login_headers(client)

    first = _post_consent(client, headers, True)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "accepted"
    first_at = first.json()["accepted_at"]

    second = _post_consent(client, headers, False)
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "declined"
    assert second.json()["version"] == settings.CROSS_BORDER_CONSENT_VERSION
    assert second.json()["accepted_at"] >= first_at

    user = _user_row(real_db, uid)
    assert user.cross_border_consent is False


# ======================================================================
# 6. LEGAL_ONBOARDING_ENABLED=False（默认关闭）
# ======================================================================

def test_consent_endpoints_404_when_legal_flag_off(real_db, client, monkeypatch):
    _seed_user(real_db)
    headers = _login_headers(client)
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)

    got = client.get("/api/user/cross-border-consent", headers=headers)
    assert got.status_code == 404, got.text

    posted = _post_consent(client, headers, True)
    assert posted.status_code == 404, posted.text


def test_consent_endpoints_404_anonymous_when_legal_flag_off(client, monkeypatch):
    """开关关闭时，未登录也先得到 404（而不是 401）。"""
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)

    got = client.get("/api/user/cross-border-consent")
    assert got.status_code == 404, got.text

    posted = client.post(
        "/api/user/cross-border-consent", json={"accepted": True}
    )
    assert posted.status_code == 404, posted.text
