"""
积分服务 - 用户每日配额管理

提供每日积分自动初始化、重置和原子扣减功能。
每次对话消耗 1 积分，次日自动重置。

学生认证（Part 1）分档：每日上限由 ``users.student_verified`` 决定：
已认证学生 → ``settings.STUDENT_DAILY_POINTS``，普通用户 → ``settings.GENERAL_DAILY_POINTS``。
不再用全局 ``DAILY_FREE_POINTS`` 覆盖每个人的 ``daily_points``；
``daily_points`` 只在跨日重置时按**当前档位**写入。
"""

import logging
from datetime import date, datetime

from sqlalchemy import text
from models.database import SessionLocal, UserPoints, User
from config import settings

logger = logging.getLogger(__name__)


def _tier_limit(db, user_id) -> int:
    """按用户当前 ``student_verified`` 返回当日上限。

    STUDENT_VERIFICATION_ENABLED=False（开源默认）时回到旧行为：所有用户
    同一额度 ``settings.DAILY_FREE_POINTS``，不再按认证状态分档。
    用户不存在 / user_id 非法一律按普通用户处理（fail-safe，绝不误给高额度）。
    """
    if not getattr(settings, "STUDENT_VERIFICATION_ENABLED", False):
        return int(settings.DAILY_FREE_POINTS)
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return int(settings.GENERAL_DAILY_POINTS)
    user = db.query(User).filter(User.id == uid).first()
    if user is not None and bool(getattr(user, "student_verified", False)):
        return int(settings.STUDENT_DAILY_POINTS)
    return int(settings.GENERAL_DAILY_POINTS)


class PointService:
    """用户积分配额服务"""

    @staticmethod
    def _user_points_id(user_id) -> str:
        """``user_points.user_id`` 是 String(32)，统一转 str 存储/查询。"""
        return str(user_id)

    @staticmethod
    def try_deduct(user_id: str) -> bool:
        """原子扣减，返回是否扣减成功。

        自动初始化新用户、重置每日配额、并原子扣减。每日上限由
        ``users.student_verified`` 决定（认证后下一次调用即生效）。
        """
        db = SessionLocal()
        try:
            today = date.today()
            limit = _tier_limit(db, user_id)
            uid = PointService._user_points_id(user_id)

            # 先尝试原子 UPDATE（已存在用户 + 跨日重置），消除 SELECT-then-INSERT 竞态。
            # ``daily_points`` 只在跨日重置时写当前档位；同日不再覆盖（认证当天已用
            # 次数超过新额度时按「已用 > 上限」处理，不允许负剩余）。
            result = db.execute(
                text(
                    """
                    UPDATE user_points
                    SET
                        used_today = CASE
                            WHEN last_reset IS NULL OR last_reset < :today THEN 1
                            ELSE used_today + 1
                        END,
                        last_reset = CASE
                            WHEN last_reset IS NULL OR last_reset < :today THEN :today
                            ELSE last_reset
                        END,
                        daily_points = CASE
                            WHEN last_reset IS NULL OR last_reset < :today THEN :limit
                            ELSE daily_points
                        END
                    WHERE user_id = :uid
                        AND (
                            (last_reset IS NULL OR last_reset < :today)
                            OR used_today < :limit
                        )
                    """
                ),
                {
                    "uid": uid,
                    "today": today,
                    "limit": limit,
                },
            )
            db.commit()

            if result.rowcount > 0:
                return True

            # UPDATE 未命中：可能是新用户或已用完配额。确认是否存在记录
            points = db.query(UserPoints).filter(UserPoints.user_id == uid).first()

            if points is None:
                # 新用户：尝试 INSERT（唯一约束下并发安全）
                from sqlalchemy.exc import IntegrityError
                points = UserPoints(
                    user_id=uid,
                    daily_points=limit,
                    used_today=1,
                    last_reset=today,
                )
                db.add(points)
                try:
                    db.commit()
                    return True
                except IntegrityError:
                    db.rollback()
                    # 并发INSERT已存在，重试UPDATE
                    return PointService.try_deduct(user_id)

            # 已有记录但 UPDATE 没命中 => 配额用完
            return False
        except Exception as e:
            db.rollback()
            logger.error(f"[PointService] try_deduct error for user {user_id}: {e}")
            return False
        finally:
            db.close()

    @staticmethod
    def check_quota(user_id) -> bool:
        """只读预检：是否仍有当日剩余额度（**不扣减、不写库**）。

        供 API 在进入昂贵路径前快速判断；跨日自动视为「有额度」。
        """
        db = SessionLocal()
        try:
            today = date.today()
            limit = _tier_limit(db, user_id)
            uid = PointService._user_points_id(user_id)
            points = db.query(UserPoints).filter(UserPoints.user_id == uid).first()
            if points is None:
                return True  # 新用户：尚无任何使用
            if points.last_reset is None or points.last_reset < today:
                return True  # 跨日：今日尚未使用
            return int(points.used_today or 0) < limit
        except Exception as e:
            logger.error(f"[PointService] check_quota error for user {user_id}: {e}")
            return True  # 预检失败不阻塞（真实扣减仍在 try_deduct 处兜底）
        finally:
            db.close()
