"""
邀请码服务（学生认证 Part 1）。

``validate_and_consume(code) -> (ok, reason)``：
* 表 ``invite_codes`` 存在且命中该 code → 走表逻辑（active / 过期 / 次数上限），
  原子 ``UPDATE ... SET used_count = used_count + 1 WHERE ...``，并发安全、不超卖。
* 表不存在 / 表里没有该 code → 兼容旧配置：与 ``settings.REGISTRATION_INVITE_CODE``
  常量时间比较，相等仍放行（避免破坏现有部署）。
"""

import hmac
import logging
from datetime import datetime

from sqlalchemy import text

from config import settings
from models.database import SessionLocal
from models.student_verification import InviteCode

logger = logging.getLogger(__name__)


def _env_code_ok(code: str) -> bool:
    """常量时间比较邀请码与 ``REGISTRATION_INVITE_CODE``（旧配置兼容）。"""
    expected = str(getattr(settings, "REGISTRATION_INVITE_CODE", "") or "")
    if not expected or not code:
        return False
    try:
        return hmac.compare_digest(expected.encode("utf-8"), code.encode("utf-8"))
    except Exception:  # pragma: no cover
        return False


def validate_and_consume(code: str):
    """校验并消费一个邀请码，返回 ``(ok: bool, reason: str)``。

    ``reason`` 取值：``ok`` / ``invalid`` / ``disabled`` / ``expired`` /
    ``exhausted`` / ``legacy_env``。调用方只需关心 ``ok``，失败统一按
    ``invalid_invite_code`` 处理。
    """
    code = (code or "").strip()
    if not code:
        return False, "invalid"

    db = SessionLocal()
    try:
        # 表路径：优先表（命中即按表规则裁决 + 原子扣减）
        try:
            row = db.query(InviteCode).filter(InviteCode.code == code).first()
        except Exception:
            # 表不存在（旧库未迁移 / 测试 in-memory 无该表）→ 回落旧配置
            db.rollback()
            return (_env_code_ok(code), "legacy_env" if _env_code_ok(code) else "invalid")

        if row is not None:
            now = datetime.utcnow()
            result = db.execute(
                text(
                    """
                    UPDATE invite_codes
                    SET used_count = used_count + 1, updated_at = :now
                    WHERE code = :code
                        AND is_active = 1
                        AND used_count < max_uses
                        AND (expires_at IS NULL OR expires_at > :now)
                    """
                ),
                {"code": code, "now": now},
            )
            db.commit()
            if result.rowcount > 0:
                return True, "ok"

            # 原子 UPDATE 未命中：重新读一遍判定具体原因（不泄露码是否存在）
            fresh = db.query(InviteCode).filter(InviteCode.code == code).first()
            if fresh is None:
                return False, "invalid"
            if not bool(fresh.is_active):
                return False, "disabled"
            if fresh.expires_at is not None and fresh.expires_at <= now:
                return False, "expired"
            if int(fresh.used_count or 0) >= int(fresh.max_uses or 0):
                return False, "exhausted"
            return False, "invalid"

        # 表里没有该 code → 回落旧配置（仅当环境变量配了且相等才放行）
        ok = _env_code_ok(code)
        return (ok, "legacy_env" if ok else "invalid")
    except Exception as e:  # pragma: no cover - 异常按无效处理，绝不静默放行
        db.rollback()
        logger.error("[InviteCode] validate_and_consume error: %s", type(e).__name__)
        return False, "invalid"
    finally:
        db.close()
