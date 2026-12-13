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


async def retry_due(limit: int = 10) -> int:
    """处理一批到期的 pending 认证记录，返回处理的条数。"""
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        due = _latest_due(db, now, limit)
        for sv in due:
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
        return len(due)
    except Exception as e:  # noqa: BLE001 - 重试失败不阻塞主循环
        db.rollback()
        logger.error("[StudentVerifyRetry] retry_due error: %s", type(e).__name__)
        return 0
    finally:
        db.close()
