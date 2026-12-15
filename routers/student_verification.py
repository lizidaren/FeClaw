"""
学生认证 API（Part 1：不接真实食堂/希悦接口）。

* ``POST /api/student-verification``        —— 提交认证（登录 + CSRF）。
* ``GET  /api/student-verification/status`` —— 查询当前用户认证状态。

核验只通过 ``services.student_verify_client.verify`` 抽象（当前假实现）。
手动认证 / skip 端点**不实现**（页面 Part 2 再做；skip 属前端行为，后端可不提供）。
"""

import logging
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from config import settings
from models.database import SessionLocal, User, get_db
from models.student_verification import (
    StudentVerification,
    StudentVerificationAttempt,
)
from services.student_verify_client import verify
from utils.auth import get_current_user
from utils.csrf import csrf_protect

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/student-verification", tags=["Student Verification"])

# 姓名：中文 / 英文字母 / 空格 / 中点 · 点号 . 连字符 - 撇号 '；长度 2–64。
_NAME_RE = re.compile(r"^[一-鿿A-Za-z·\s.\-']{2,64}$")
# 学号：仅字母数字；长度 4–32。
_STUDENT_NO_RE = re.compile(r"^[A-Za-z0-9]{4,32}$")

# 限速：5 次 / 账号 / 天（按 student_verification_attempts 当日计数）。
MAX_ATTEMPTS_PER_DAY = 5

_STUDENT_NO_TAKEN_MESSAGE = "该学号已被使用，如有疑问请联系管理员"


class VerifyRequest(BaseModel):
    real_name: str
    student_no: str
    privacy_consent: bool = False


def _today_start(now: datetime) -> datetime:
    return datetime.combine(now.date(), datetime.min.time())


def _require_student_verification_enabled() -> None:
    """STUDENT_VERIFICATION_ENABLED=False 时，学生认证端点一律 404。"""
    if not getattr(settings, "STUDENT_VERIFICATION_ENABLED", False):
        raise HTTPException(status_code=404, detail="Not Found")


@router.post("")
async def create_student_verification(
    body: VerifyRequest,
    request: Request,
    _enabled: None = Depends(_require_student_verification_enabled),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    _csrf: None = Depends(csrf_protect),
):
    """提交一次学生认证（每次尝试落一行 + 一条限速计数）。

    校验顺序（按 spec）：隐私同意 → 长度/字符 → 限速 → 已认证 → 学号占用 →
    落库 → 调核验 → 分成功/拒绝/不确定返回。
    """
    # 1. 隐私同意
    if not body.privacy_consent:
        raise HTTPException(
            status_code=400,
            detail={"status": "error", "message": "请先勾选隐私同意"},
        )

    real_name = (body.real_name or "").strip()
    student_no = (body.student_no or "").strip()

    # 2. 长度/字符校验
    if not _NAME_RE.fullmatch(real_name):
        raise HTTPException(
            status_code=400,
            detail={"status": "error", "message": "姓名格式不正确（2-64 字符）"},
        )
    if not _STUDENT_NO_RE.fullmatch(student_no):
        raise HTTPException(
            status_code=400,
            detail={"status": "error", "message": "学号格式不正确（4-32 位字母数字）"},
        )

    now = datetime.utcnow()
    today_start = _today_start(now)

    # 3. 限速：5 次 / 账号 / 天
    count = (
        db.query(StudentVerificationAttempt)
        .filter(
            StudentVerificationAttempt.user_id == user.id,
            StudentVerificationAttempt.attempted_at >= today_start,
        )
        .count()
    )
    if count >= MAX_ATTEMPTS_PER_DAY:
        tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
        retry_after = max(1, int((tomorrow - now).total_seconds()))
        raise HTTPException(
            status_code=429,
            detail={
                "status": "error",
                "error_code": "rate_limited",
                "message": "今日认证尝试次数已达上限，请明天再试",
                "retry_after": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )

    # 4. 已认证
    if bool(user.student_verified):
        raise HTTPException(
            status_code=409,
            detail={"status": "already_verified", "message": "您已完成学生认证"},
        )

    # 5. 学号已被其他账号认证（固定消息，不泄露任何姓名/账号信息）
    taken = (
        db.query(User)
        .filter(User.student_no == student_no, User.id != user.id)
        .first()
    )
    if taken is not None:
        raise HTTPException(
            status_code=409,
            detail={"status": "student_no_taken", "message": _STUDENT_NO_TAKEN_MESSAGE},
        )

    # 6. 落一条 pending + 一条 attempt
    sv = StudentVerification(
        user_id=user.id,
        real_name=real_name,
        student_no=student_no,
        status="pending",
        source="api",
        attempts=1,
        privacy_consent_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(sv)
    attempt = StudentVerificationAttempt(user_id=user.id, attempted_at=now, result="pending")
    db.add(attempt)
    db.commit()

    # 7. 调核验（假实现）
    result = await verify(real_name, student_no)
    now2 = datetime.utcnow()

    if result.ok is True:
        user.student_verified = True
        user.student_no = student_no
        user.student_verified_at = now2
        user.verification_source = "api"
        sv.status = "verified"
        sv.verified_at = now2
        attempt.result = "verified"
        try:
            # 第 5 步 SELECT 与这里 commit 之间存在竞争窗口：另一个账号可能已抢先
            # 把同一学号写入 users.student_no，唯一索引在 commit 时抛 IntegrityError。
            db.commit()
        except IntegrityError:
            db.rollback()
            # 回滚后本次尝试不算成功：落一条 rejected 审计（消息与既有 409 相同，
            # 不泄露占用该学号账号的任何信息）。
            sv.status = "rejected"
            sv.last_error = "student_no_taken"
            attempt.result = "rejected"
            db.commit()
            raise HTTPException(
                status_code=409,
                detail={"status": "student_no_taken", "message": _STUDENT_NO_TAKEN_MESSAGE},
            )
        return {"status": "verified"}

    if result.ok is False:
        sv.status = "rejected"
        sv.last_error = result.code
        attempt.result = "rejected"
        db.commit()
        return JSONResponse(
            status_code=422,
            content={"status": "rejected", "message": "姓名或学号校验失败"},
        )

    # 超时/不确定：保持 pending，安排 1 分钟后自动重试
    sv.status = "pending"
    sv.last_error = result.code
    sv.next_retry_at = now2 + timedelta(minutes=1)
    attempt.result = "pending"
    db.commit()
    return JSONResponse(
        status_code=202,
        content={"status": "pending", "message": "校验服务暂不可用，稍后自动重试"},
    )


@router.get("/status")
async def get_student_verification_status(
    _enabled: None = Depends(_require_student_verification_enabled),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查询当前用户认证状态。

    学号只在已认证时回显给本人；未认证返回 null（不泄露用户曾尝试的学号）。
    """
    sv = (
        db.query(StudentVerification)
        .filter(StudentVerification.user_id == user.id)
        .order_by(StudentVerification.id.desc())
        .first()
    )
    verified = bool(user.student_verified)
    return {
        "verified": verified,
        "student_no": (user.student_no if verified else None),
        "status": (sv.status if sv else None),
        "last_error": (sv.last_error if sv else None),
        "next_retry_at": (
            sv.next_retry_at.isoformat() if sv and sv.next_retry_at else None
        ),
    }
