"""
学生认证 Part 1 —— 邀请码服务（validate_and_consume）回归。

覆盖：次数上限、过期、禁用、并发不超卖、旧环境变量兼容（表缺失 / 表未命中回落）。
"""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest

from config import settings
from services.invite_code_service import validate_and_consume


def _seed_code(isolated_runtime, code, *, max_uses=1, expires_at=None, is_active=True):
    from models.student_verification import InviteCode

    db = isolated_runtime.db.session_factory()
    try:
        row = InviteCode(
            code=code, max_uses=max_uses, used_count=0,
            expires_at=expires_at, is_active=is_active,
            created_at=datetime.utcnow(), updated_at=datetime.utcnow(),
        )
        db.add(row)
        db.commit()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _no_env_code(monkeypatch):
    """隔离环境变量邀请码，避免开发机 .env 影响。"""
    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "")
    yield


def test_consumes_up_to_max_uses(isolated_runtime):
    _seed_code(isolated_runtime, "MAX2", max_uses=2)

    assert validate_and_consume("MAX2")[0] is True
    assert validate_and_consume("MAX2")[0] is True
    ok, reason = validate_and_consume("MAX2")
    assert ok is False
    assert reason == "exhausted"


def test_expired_code_rejected(isolated_runtime):
    _seed_code(isolated_runtime, "OLD", expires_at=datetime.utcnow() - timedelta(days=1))

    ok, reason = validate_and_consume("OLD")
    assert ok is False
    assert reason == "expired"


def test_disabled_code_rejected(isolated_runtime):
    _seed_code(isolated_runtime, "OFF", is_active=False)

    ok, reason = validate_and_consume("OFF")
    assert ok is False
    assert reason == "disabled"


def test_unknown_code_rejected(isolated_runtime):
    ok, reason = validate_and_consume("NOPE")
    assert ok is False
    assert reason == "invalid"


def test_concurrent_consumption_does_not_oversell(isolated_runtime):
    import app_runtime

    _seed_code(isolated_runtime, "CONC", max_uses=3)

    # 线程不继承主线程的 ContextVar：在每个 worker 内显式 set_runtime 传播
    # isolated_runtime，否则线程内 get_runtime() 会回落生产默认库。
    rt = app_runtime.get_runtime()

    def _worker(_i):
        token = app_runtime.set_runtime(rt)
        try:
            return validate_and_consume("CONC")
        finally:
            app_runtime.reset_runtime(token)

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(_worker, range(12)))

    successes = [ok for ok, _reason in results if ok]
    assert len(successes) == 3


def test_legacy_env_fallback_when_code_not_in_table(isolated_runtime, monkeypatch):
    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "LEGACY-CODE")
    # 表存在但无该码 → 回落旧环境变量
    ok, reason = validate_and_consume("LEGACY-CODE")
    assert ok is True
    assert reason == "legacy_env"


def test_legacy_env_fallback_when_table_missing(isolated_runtime, monkeypatch):
    from models.student_verification import InviteCode

    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "LEGACY-CODE")
    InviteCode.__table__.drop(bind=isolated_runtime.db.engine, checkfirst=True)

    ok, reason = validate_and_consume("LEGACY-CODE")
    assert ok is True
    assert reason == "legacy_env"


def test_table_takes_priority_over_env(isolated_runtime, monkeypatch):
    # 同一码在表里已耗尽，且环境变量也配了相同值 → 表优先，不放行
    _seed_code(isolated_runtime, "DUP", max_uses=1)
    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "DUP")

    assert validate_and_consume("DUP")[0] is True  # 消耗表里唯一一次
    ok, reason = validate_and_consume("DUP")
    assert ok is False
    assert reason == "exhausted"
