"""
学生认证自动重试（Part 1）。

``retry_due(limit=10)`` 找出 ``pending`` 且 ``next_retry_at <= now`` 的记录重新调
``verify()``：

* 成功 → 升级 ``users``（student_verified / student_no / verified_at / source），
  本次记录 ``verified``；
* 失败/超时 → ``attempts += 1``，指数退避 1m / 5m / 30m / 2h / 6h，最多 5 次重试
  （含首次共 6 次尝试），第 5 次重试失败置 ``rejected``、``last_error='upstream_error'``；
* 同一用户只处理最新一条 pending。

由 ``main.lifespan`` 用 ``runtime.tasks.spawn`` 每 5 分钟跑一次（仅 normal 模式）。
"""

import logging
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError

from models.database import SessionLocal, User
from models.student_verification import StudentVerification
from services.student_verify_client import verify

logger = logging.getLogger(__name__)

# 最多 5 次重试（含首次共 6 次尝试）。第 5 次重试失败 → rejected。
MAX_RETRIES = 5
MAX_ATTEMPTS = MAX_RETRIES + 1  # 6
# 指数退避：1m, 5m, 30m, 2h, 6h。首次 POST 超时已由路由层设 +1m（即 [0]=1m）；
# 重试服务用 [1..4]（5m/30m/2h/6h），第 5 次重试失败直接置 rejected、不再排下一次。
BACKOFF_MINUTES = [1, 5, 30, 120, 360]


def _latest_due(db, now: datetime, limit: int):
    """每个用户只取最新一条 due 的 pending；总共最多 limit 条。"""
    rows = (
        db.query(StudentVerification)
        .filter(
            StudentVerification.status == "pending",
            StudentVerification.next_retry_at.isnot(None),
            StudentVerification.next_retry_at <= now,
        )
        .order_by(StudentVerification.id.desc())
        .all()
    )
    seen = set()
    picked = []
    for row in rows:
        if row.user_id in seen:
            continue
        seen.add(row.user_id)
        picked.append(row)
        if len(picked) >= limit:
            break
    return picked


def _mark_student_no_taken(db, sv_id: int) -> None:
    """把单条 pending 记录置为 ``rejected``（学号已被别的账号抢先认证）。

    调用前必须已经 ``db.rollback()``：回滚会撤销本条的 user/记录写入，这里在新
    事务里只更新审计字段，并在失败时自行再回滚，绝不让当前条拖垮整批。
    """
    try:
        sv = (
            db.query(StudentVerification)
            .filter(StudentVerification.id == sv_id)
            .first()
        )
        if sv is None:
            return
        sv.status = "rejected"
        sv.last_error = "student_no_taken"
        sv.next_retry_at = None
        sv.attempts = int(sv.attempts or 0) + 1
        db.commit()
    except Exception as e:  # noqa: BLE001 - 标记失败也只影响当前条
        db.rollback()
        logger.error(
            "[StudentVerifyRetry] mark rejected failed for sv=%s: %s",
            sv_id,
            type(e).__name__,
        )


async def retry_due(limit: int = 10) -> int:
    """处理一批到期的 pending 认证记录，返回处理的条数。

    每条记录使用独立的提交/回滚边界：单条遇到 ``IntegrityError``（学号被别的
    账号抢先认证）置 ``rejected``，其他异常仅回滚当前条，后续记录继续处理。
    """
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        due = _latest_due(db, now, limit)
        for sv in due:
            sv_id = sv.id
            try:
                result = await verify(sv.real_name, sv.student_no)
                sv.attempts = int(sv.attempts or 0) + 1
                now2 = datetime.utcnow()

                if result.ok is True:
                    user = db.query(User).filter(User.id == sv.user_id).first()
                    if user is not None:
                        user.student_verified = True
                        user.student_no = sv.student_no
                        user.student_verified_at = now2
                        user.verification_source = "api"
                    sv.status = "verified"
                    sv.verified_at = now2
                    sv.next_retry_at = None
                    sv.last_error = None
                elif sv.attempts >= MAX_ATTEMPTS:
                    sv.status = "rejected"
                    sv.last_error = "upstream_error"
                    sv.next_retry_at = None
                else:
                    sv.next_retry_at = now2 + timedelta(
                        minutes=BACKOFF_MINUTES[sv.attempts - 1]
                    )
                    sv.last_error = result.code
                db.commit()
            except IntegrityError:
                # 并发：别的账号已把同一学号写入 users.student_no。回滚本条，
                # 置 rejected，然后继续下一条（不中断整批）。
                db.rollback()
                _mark_student_no_taken(db, sv_id)
            except Exception as e:  # noqa: BLE001 - 单条异常只影响当前条
                db.rollback()
                logger.error(
                    "[StudentVerifyRetry] sv=%s failed: %s", sv_id, type(e).__name__
                )
        return len(due)
    except Exception as e:  # noqa: BLE001 - 取批次失败不阻塞主循环
        db.rollback()
        logger.error("[StudentVerifyRetry] retry_due error: %s", type(e).__name__)
        return 0
    finally:
        db.close()
