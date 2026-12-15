"""
学生认证 Part 1 —— 配额分档（PointService）回归。

覆盖：
* 学生 → STUDENT_DAILY_POINTS、普通 → GENERAL_DAILY_POINTS；
* 跨日重置 used_today 并按当前档位写 daily_points；
* 认证成功后下一次 try_deduct/check_quota 立即读新档位；
* 超额时 check_quota 返回 False（只读、不扣）。
"""

import uuid

import pytest

from config import settings
from services.point_service import PointService


def _seed_user(isolated_runtime, *, student_verified=False):
    from models.database import User

    db = isolated_runtime.db.session_factory()
    try:
        user = User(
            username="pt_" + uuid.uuid4().hex[:10],
            password_hash="x",
            student_verified=student_verified,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id
    finally:
        db.close()


def _points_row(isolated_runtime, user_id):
    from models.database import UserPoints

    db = isolated_runtime.db.session_factory()
    try:
        return db.query(UserPoints).filter(UserPoints.user_id == str(user_id)).first()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _small_limits(monkeypatch):
    """用可控的小额上限，避免用真实 100/1000 逐条扣。"""
    monkeypatch.setattr(settings, "STUDENT_DAILY_POINTS", 50)
    monkeypatch.setattr(settings, "GENERAL_DAILY_POINTS", 3)
    # 既有分档用例测的是「开关打开」时的部署行为
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", True)


def test_student_and_general_get_distinct_limits(isolated_runtime):
    student_uid = _seed_user(isolated_runtime, student_verified=True)
    general_uid = _seed_user(isolated_runtime, student_verified=False)

    assert PointService.try_deduct(student_uid) is True
    assert PointService.try_deduct(general_uid) is True

    student_row = _points_row(isolated_runtime, student_uid)
    general_row = _points_row(isolated_runtime, general_uid)
    assert student_row.daily_points == settings.STUDENT_DAILY_POINTS
    assert general_row.daily_points == settings.GENERAL_DAILY_POINTS


def test_cross_day_reset_and_retier(isolated_runtime):
    from datetime import date, timedelta

    from models.database import UserPoints

    uid = _seed_user(isolated_runtime, student_verified=False)
    assert PointService.try_deduct(uid) is True

    db = isolated_runtime.db.session_factory()
    try:
        row = db.query(UserPoints).filter(UserPoints.user_id == str(uid)).first()
        row.last_reset = date.today() - timedelta(days=1)
        row.used_today = 99
        db.commit()
    finally:
        db.close()

    # 跨日：used_today 重置为 1，daily_points 按当前档位（普通）重写
    assert PointService.try_deduct(uid) is True
    row = _points_row(isolated_runtime, uid)
    assert row.used_today == 1
    assert row.daily_points == settings.GENERAL_DAILY_POINTS


def test_verify_upgrades_limit_immediately(isolated_runtime):
    from models.database import User

    uid = _seed_user(isolated_runtime, student_verified=False)
    # 普通档位用完（GENERAL=3）
    assert PointService.try_deduct(uid) is True
    assert PointService.try_deduct(uid) is True
    assert PointService.try_deduct(uid) is True
    assert PointService.check_quota(uid) is False

    # 认证成功：下一次就读到学生档位（已用 3 < 50）
    db = isolated_runtime.db.session_factory()
    try:
        user = db.query(User).filter(User.id == uid).first()
        user.student_verified = True
        db.commit()
    finally:
        db.close()

    assert PointService.check_quota(uid) is True
    assert PointService.try_deduct(uid) is True


def test_check_quota_is_readonly_and_false_when_exhausted(isolated_runtime):
    from models.database import UserPoints

    uid = _seed_user(isolated_runtime, student_verified=False)
    assert PointService.try_deduct(uid) is True
    assert PointService.try_deduct(uid) is True
    assert PointService.try_deduct(uid) is True

    before = _points_row(isolated_runtime, uid).used_today
    assert PointService.check_quota(uid) is False
    # 只读：used_today 不变
    assert _points_row(isolated_runtime, uid).used_today == before


def test_new_user_check_quota_true(isolated_runtime):
    uid = _seed_user(isolated_runtime, student_verified=False)
    assert PointService.check_quota(uid) is True


def test_flag_off_uses_daily_free_points_for_everyone(
    isolated_runtime, monkeypatch
):
    """STUDENT_VERIFICATION_ENABLED=False（默认）：所有用户同一额度
    DAILY_FREE_POINTS，不再按 student_verified 分档。"""
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    assert settings.DAILY_FREE_POINTS == 1000

    student_uid = _seed_user(isolated_runtime, student_verified=True)
    general_uid = _seed_user(isolated_runtime, student_verified=False)

    assert PointService.try_deduct(student_uid) is True
    assert PointService.try_deduct(general_uid) is True

    expected = settings.DAILY_FREE_POINTS
    assert expected != settings.GENERAL_DAILY_POINTS
    assert _points_row(isolated_runtime, student_uid).daily_points == expected
    assert _points_row(isolated_runtime, general_uid).daily_points == expected


def test_flag_off_quota_check_uses_daily_free_points(isolated_runtime, monkeypatch):
    monkeypatch.setattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    monkeypatch.setattr(settings, "DAILY_FREE_POINTS", 2)

    uid = _seed_user(isolated_runtime, student_verified=False)
    assert PointService.check_quota(uid) is True
    assert PointService.try_deduct(uid) is True
    assert PointService.try_deduct(uid) is True
    assert PointService.check_quota(uid) is False
