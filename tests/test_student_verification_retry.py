"""学生认证自动重试 —— 逐条事务隔离测试。

覆盖：

* 第一条 ``pending`` 在 commit 时撞 ``users.student_no`` 唯一索引 → 该条置
  ``rejected`` / ``last_error='student_no_taken'`` / ``next_retry_at=NULL``，
  第二条仍能成功；
* 单条出现其他异常只回滚当前条，不影响后续记录；
* 返回处理条数逻辑不变（``len(due)``）。

实现：``isolated_runtime``（per-test 临时 SQLite）+ 直接 ``await retry_due()``，
``retry_due`` 模块内 ``SessionLocal`` 经 ContextVar 委托解析到该 runtime。
"""

import uuid
from datetime import datetime, timedelta

import pytest

from models.database import User
from models.student_verification import StudentVerification
from services.student_verify_client import VerifyResult
import services.student_verification_retry as retry_mod


def _seed_user(session_factory, *, student_no=None, student_verified=False):
    db = session_factory()
    try:
        user = User(
            username="svr_" + uuid.uuid4().hex[:10],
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


def _seed_pending(session_factory, user_id, student_no, *, attempts=1):
    db = session_factory()
    try:
        now = datetime.utcnow()
        sv = StudentVerification(
            user_id=user_id,
            real_name="张三",
            student_no=student_no,
            status="pending",
            source="api",
            attempts=attempts,
            next_retry_at=now - timedelta(minutes=5),
            created_at=now,
            updated_at=now,
        )
        db.add(sv)
        db.commit()
        db.refresh(sv)
        return sv.id
    finally:
        db.close()


@pytest.mark.asyncio
async def test_integrity_error_rejects_only_that_row(isolated_runtime, monkeypatch):
    """第一条学号冲突置 rejected，第二条不受影响仍成功。"""
    factory = isolated_runtime.db.session_factory

    # 已有账号占用了 20240001。
    _seed_user(factory, student_no="20240001", student_verified=True)
    ok_uid = _seed_user(factory)
    conflict_uid = _seed_user(factory)

    # 先插入成功项（id 较小），再插入冲突项（id 较大）。_latest_due 按 id 倒序，
    # 因此第一条处理的是冲突项 —— 用来证明它不会阻断后面的成功项。
    ok_sv_id = _seed_pending(factory, ok_uid, "20240002")
    conflict_sv_id = _seed_pending(factory, conflict_uid, "20240001")

    async def _accept(name, student_no):
        return VerifyResult(True, "fake_accept")

    monkeypatch.setattr(retry_mod, "verify", _accept)

    processed = await retry_mod.retry_due(limit=10)
    assert processed == 2

    db = factory()
    try:
        conflict_sv = (
            db.query(StudentVerification)
            .filter(StudentVerification.id == conflict_sv_id)
            .one()
        )
        assert conflict_sv.status == "rejected"
        assert conflict_sv.last_error == "student_no_taken"
        assert conflict_sv.next_retry_at is None

        conflict_user = db.query(User).filter(User.id == conflict_uid).one()
        assert conflict_user.student_verified is False
        assert conflict_user.student_no is None

        ok_sv = (
            db.query(StudentVerification)
            .filter(StudentVerification.id == ok_sv_id)
            .one()
        )
        assert ok_sv.status == "verified"

        ok_user = db.query(User).filter(User.id == ok_uid).one()
        assert ok_user.student_verified is True
        assert ok_user.student_no == "20240002"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_other_exception_does_not_block_next_row(isolated_runtime, monkeypatch):
    """第一条 verify 抛异常只回滚当前条，第二条照常成功。"""
    factory = isolated_runtime.db.session_factory
    ok_uid = _seed_user(factory)
    boom_uid = _seed_user(factory)

    ok_sv_id = _seed_pending(factory, ok_uid, "20240003")
    boom_sv_id = _seed_pending(factory, boom_uid, "20240004")

    async def _flaky(name, student_no):
        if student_no == "20240004":  # 先处理（id 较大）
            raise RuntimeError("boom")
        return VerifyResult(True, "fake_accept")

    monkeypatch.setattr(retry_mod, "verify", _flaky)

    processed = await retry_mod.retry_due(limit=10)
    assert processed == 2

    db = factory()
    try:
        boom_sv = (
            db.query(StudentVerification)
            .filter(StudentVerification.id == boom_sv_id)
            .one()
        )
        # 异常条回滚后保持 pending，等下一轮重试；不会被误置 rejected。
        assert boom_sv.status == "pending"
        assert boom_sv.last_error != "student_no_taken"
        assert db.query(User).filter(User.id == boom_uid).one().student_verified is False

        ok_sv = (
            db.query(StudentVerification)
            .filter(StudentVerification.id == ok_sv_id)
            .one()
        )
        assert ok_sv.status == "verified"
        assert db.query(User).filter(User.id == ok_uid).one().student_no == "20240003"
    finally:
        db.close()
