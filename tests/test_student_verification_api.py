"""
学生认证 Part 1 —— 认证 API 集成测试（假核验，不接真实接口）。

覆盖：未登录 401、未同意 400、长度/字符校验、限速 5 次/天、重复学号 409 且不泄露
姓名、成功升级、拒绝、超时 202+pending、已认证 409、状态接口只回本人。

实现：``isolated_runtime``（per-test 临时 SQLite）+ ``create_app(runtime=...)`` +
认证依赖 override（复用 request 会话里的真实 User，保证端点对 user 的变更能落库）。
"""

import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import main
from config import settings
from models.database import User, get_db
from utils.auth import get_current_user


def _seed_user(session_factory, *, student_verified=False, student_no=None):
    db = session_factory()
    try:
        user = User(
            username="sv_" + uuid.uuid4().hex[:10],
            password_hash="x",
            is_admin=False,
            student_verified=student_verified,
            student_no=student_no,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id
    finally:
        db.close()


@pytest.fixture
def api(isolated_runtime):
    uid = _seed_user(isolated_runtime.db.session_factory)

    app = main.create_app(
        mode="normal",
        expose_docs=False,
        desktop_enabled=False,
        start_background_tasks=False,
        runtime=isolated_runtime,
    )

    def _current_user(db: Session = Depends(get_db)):
        return db.query(User).filter(User.id == uid).first()

    app.dependency_overrides[get_current_user] = _current_user

    client = TestClient(app)
    return SimpleNamespace(
        client=client,
        uid=uid,
        session=isolated_runtime.db.session_factory,
    )


@pytest.fixture(autouse=True)
def _reset_verify_settings(monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFY_FAKE", "")
    monkeypatch.setattr(settings, "STUDENT_VERIFY_URL", "")
    yield


def _post(api, **body):
    payload = {"real_name": "张三", "student_no": "20240001", "privacy_consent": True}
    payload.update(body)
    return api.client.post("/api/student-verification", json=payload)


def test_anonymous_is_401(isolated_runtime):
    _seed_user(isolated_runtime.db.session_factory)
    app = main.create_app(
        mode="normal", expose_docs=False, desktop_enabled=False,
        start_background_tasks=False, runtime=isolated_runtime,
    )
    resp = TestClient(app).post(
        "/api/student-verification",
        json={"real_name": "张三", "student_no": "20240001", "privacy_consent": True},
    )
    assert resp.status_code == 401, resp.text


def test_privacy_consent_required(api):
    resp = _post(api, privacy_consent=False)
    assert resp.status_code == 400, resp.text


def test_name_length_and_charset(api):
    assert _post(api, real_name="张").status_code == 400
    assert _post(api, real_name="张3").status_code == 400  # 数字不在姓名白名单
    assert _post(api, real_name="张三").status_code in (200, 422, 202)


def test_student_no_length_and_charset(api):
    assert _post(api, student_no="123").status_code == 400
    assert _post(api, student_no="2024-001").status_code == 400  # 非字母数字
    assert _post(api, student_no="20240001").status_code in (200, 422, 202)


def test_rate_limited_5_per_day(api, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFY_FAKE", "reject")
    monkeypatch.setattr("routers.student_verification.MAX_ATTEMPTS_PER_DAY", 5)

    for _ in range(5):
        resp = _post(api)
        assert resp.status_code == 422, resp.text

    resp = _post(api)
    assert resp.status_code == 429, resp.text
    body = resp.json()
    assert body["detail"]["error_code"] == "rate_limited"
    assert body["detail"]["retry_after"] > 0
    assert "Retry-After" in resp.headers


def test_duplicate_student_no_does_not_leak_name(api):
    other_uid = _seed_user(
        api.session, student_verified=True, student_no="20240001",
    )
    # 给另一个账号起一个能识别的姓名，用于断言「不泄露」
    db = api.session()
    try:
        db.query(User).filter(User.id == other_uid).update({"username": "SECRET-OWNER-NAME"})
        db.commit()
    finally:
        db.close()

    resp = _post(api, real_name="李四", student_no="20240001")
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["detail"]["status"] == "student_no_taken"
    assert body["detail"]["message"] == "该学号已被使用，如有疑问请联系管理员"
    # 绝不泄露占用该学号的账号的任何信息
    assert "SECRET-OWNER-NAME" not in resp.text
    assert "李四" not in body["detail"]["message"]


def test_success_upgrades_user(api, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFY_FAKE", "accept")

    resp = _post(api)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "verified"}

    db = api.session()
    try:
        user = db.query(User).filter(User.id == api.uid).first()
        assert user.student_verified is True
        assert user.student_no == "20240001"
        assert user.verification_source == "api"
        assert user.student_verified_at is not None
    finally:
        db.close()


def test_reject_returns_422(api, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFY_FAKE", "reject")

    resp = _post(api)
    assert resp.status_code == 422, resp.text
    assert resp.json()["status"] == "rejected"
    assert resp.json()["message"] == "姓名或学号校验失败"


def test_timeout_returns_202_and_pending(api, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFY_FAKE", "timeout")

    resp = _post(api)
    assert resp.status_code == 202, resp.text
    assert resp.json()["status"] == "pending"

    from models.student_verification import StudentVerification

    db = api.session()
    try:
        sv = db.query(StudentVerification).filter(
            StudentVerification.user_id == api.uid
        ).first()
        assert sv.status == "pending"
        assert sv.next_retry_at is not None
    finally:
        db.close()


def test_already_verified_returns_409(api):
    db = api.session()
    try:
        db.query(User).filter(User.id == api.uid).update({"student_verified": True})
        db.commit()
    finally:
        db.close()

    resp = _post(api)
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["status"] == "already_verified"


def test_status_endpoint_only_echoes_own_student_no(api, monkeypatch):
    # 未认证：student_no 为 null
    resp = api.client.get("/api/student-verification/status")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["verified"] is False
    assert body["student_no"] is None

    # 认证成功后：回显本人学号
    monkeypatch.setattr(settings, "STUDENT_VERIFY_FAKE", "accept")
    assert _post(api).status_code == 200

    resp = api.client.get("/api/student-verification/status")
    body = resp.json()
    assert body["verified"] is True
    assert body["student_no"] == "20240001"
