"""
学生身份核验客户端（学生认证 Part 1：**不接真实食堂/希悦接口**）。

核验只通过本模块抽象：
* ``settings.STUDENT_VERIFY_FAKE`` 为 ``accept|reject|timeout`` → 返回对应假结果
  （测试/开发用）。
* ``settings.STUDENT_VERIFY_URL`` 为空 → ``not_configured``（ok=None）。
* 否则 POST ``{name, student_no, request_id, ts, nonce}``，带 ``X-Sign`` =
  HMAC-SHA256(secret, body+ts+nonce)，超时 10s，解析 ``{ok, code}``。

**绝不打印姓名/学号**；异常只记类名/状态码。
"""

import hashlib
import hmac
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Optional

import httpx

from config import settings

logger = logging.getLogger(__name__)


@dataclass
class VerifyResult:
    ok: Optional[bool]   # True / False / None（不确定/超时）
    code: str            # verified / not_found / upstream_error / not_configured / fake_*


def _coerce_ok(value) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes"):
            return True
        if v in ("false", "0", "no"):
            return False
    return None


async def verify(name: str, student_no: str) -> VerifyResult:
    """核验一次；绝不抛异常（所有失败收敛为 ``upstream_error``，ok=None）。"""
    fake = str(getattr(settings, "STUDENT_VERIFY_FAKE", "") or "").strip().lower()
    if fake == "accept":
        return VerifyResult(True, "fake_accept")
    if fake == "reject":
        return VerifyResult(False, "fake_reject")
    if fake == "timeout":
        return VerifyResult(None, "fake_timeout")

    url = str(getattr(settings, "STUDENT_VERIFY_URL", "") or "").strip()
    if not url:
        return VerifyResult(None, "not_configured")

    secret = str(getattr(settings, "STUDENT_VERIFY_HMAC_SECRET", "") or "")
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    request_id = uuid.uuid4().hex
    body = json.dumps(
        {"name": name, "student_no": student_no, "request_id": request_id,
         "ts": ts, "nonce": nonce},
        ensure_ascii=False,
    )
    sign = hmac.new(
        secret.encode("utf-8"), (body + ts + nonce).encode("utf-8"), hashlib.sha256
    ).hexdigest()

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                url,
                content=body,
                headers={"Content-Type": "application/json", "X-Sign": sign},
            )
        # 状态码非 2xx 按上游错误处理（只记状态码，不记姓名/学号）
        if resp.status_code >= 400:
            logger.warning("[StudentVerify] upstream status=%s", resp.status_code)
            return VerifyResult(None, "upstream_error")
        data = resp.json() or {}
        code = str(data.get("code") or "upstream_error")
        return VerifyResult(_coerce_ok(data.get("ok")), code)
    except Exception as exc:  # noqa: BLE001 - 只记异常类名，绝不记姓名/学号/正文
        logger.warning("[StudentVerify] verify failed: %s", type(exc).__name__)
        return VerifyResult(None, "upstream_error")
