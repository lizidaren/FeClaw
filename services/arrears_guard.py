"""
DashScope（阿里百炼）欠费全局短路。

欠费时所有请求都会返回 HTTP 400 / `Arrearage`。进程内共享一个 60s 的
欠费窗口：命中一次明确的欠费响应后，窗口内所有 DashScope 调用直接跳过
（不再发 HTTP / 不再重试），窗口过期后自动恢复探测。

状态优先写 Redis（多进程/多实例共享），Redis 不可用时退回进程内状态（fail-open）。
"""

import logging
import threading
import time
from typing import Optional, Union

from config import settings

logger = logging.getLogger(__name__)

ARREARS_TTL_SECONDS = 60.0
_ARREARS_KEY = "feclaw:arrears:dashscope"

# 明确的欠费特征（小写匹配）
_ARREARS_MARKERS = (
    "arrearage",
    "overdue-payment",
    "account is in good standing",
)

_lock = threading.Lock()
_deadline: float = 0.0
_reason: str = ""

# 惰性初始化的 Redis 客户端（settings.REDIS_ENABLED 为假时不创建）
_redis = None
_redis_error_logged = False


class DashScopeArrearsError(RuntimeError):
    """DashScope 账户欠费（60s 短路窗口内不再发请求）。"""


def _redis_enabled() -> bool:
    return bool(getattr(settings, "REDIS_ENABLED", False))


def _get_redis():
    """惰性初始化 Redis 客户端；失败返回 None（不抛）。"""
    global _redis
    if _redis is not None:
        return _redis
    try:
        import redis as _redis_mod

        _redis = _redis_mod.Redis(
            host=settings.REDIS_HOST,
            port=settings.REDIS_PORT,
            username=settings.REDIS_USERNAME or None,
            password=settings.REDIS_PASSWORD or None,
            db=settings.REDIS_DB,
            decode_responses=True,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[ArrearsGuard] Redis init failed: %s", e)
        return None
    return _redis


def _set_redis_for_tests(client) -> None:
    """注入/清空 Redis 客户端（仅测试用）。"""
    global _redis, _redis_error_logged
    _redis = client
    _redis_error_logged = False


def _warn_redis_error_once(op: str, exc: Exception) -> None:
    global _redis_error_logged
    with _lock:
        if _redis_error_logged:
            return
        _redis_error_logged = True
    logger.warning("[ArrearsGuard] Redis %s failed: %s", op, exc)


def _clear_redis_error_flag() -> None:
    global _redis_error_logged
    if _redis_error_logged:
        with _lock:
            _redis_error_logged = False


def is_arrears_active() -> bool:
    """当前是否处于欠费短路窗口内。"""
    global _deadline
    now = time.monotonic()
    with _lock:
        if _deadline > now:
            return True
    if not _redis_enabled():
        return False
    r = _get_redis()
    if r is None:
        return False
    try:
        value = r.get(_ARREARS_KEY)
        if not value:
            _clear_redis_error_flag()
            return False
        ttl = r.ttl(_ARREARS_KEY)
        try:
            ttl_seconds = float(ttl)
        except (TypeError, ValueError):
            ttl_seconds = 0.0
        if ttl_seconds <= 0:
            ttl_seconds = ARREARS_TTL_SECONDS
        with _lock:
            _deadline = max(_deadline, now + ttl_seconds)
        _clear_redis_error_flag()
        return True
    except Exception as e:  # noqa: BLE001 - fail-open
        _warn_redis_error_once("get", e)
        return False


def remaining_seconds() -> float:
    """欠费短路窗口剩余秒数（0.0 表示未激活）。"""
    with _lock:
        remaining = _deadline - time.monotonic()
    return remaining if remaining > 0 else 0.0


def mark_arrears(reason: str = "") -> None:
    """标记欠费：从现在起 60s 内跳过同类请求（重复调用会刷新 deadline）。"""
    global _deadline, _reason
    now = time.monotonic()
    with _lock:
        _deadline = now + ARREARS_TTL_SECONDS
        _reason = (reason or "")[:200]
    logger.warning(
        "DashScope 账户欠费，%ss 内跳过所有 DashScope 请求%s",
        int(ARREARS_TTL_SECONDS),
        f"（{_reason}）" if _reason else "",
    )
    if not _redis_enabled():
        return
    r = _get_redis()
    if r is None:
        return
    try:
        r.setex(_ARREARS_KEY, int(ARREARS_TTL_SECONDS), _reason)
        _clear_redis_error_flag()
    except Exception as e:  # noqa: BLE001
        _warn_redis_error_once("setex", e)


def reset_arrears_guard() -> None:
    """清空欠费状态（仅给测试用）。"""
    global _deadline, _reason
    with _lock:
        _deadline = 0.0
        _reason = ""
    _clear_redis_error_flag()
    if not _redis_enabled():
        return
    r = _get_redis()
    if r is None:
        return
    try:
        r.delete(_ARREARS_KEY)
    except Exception as e:  # noqa: BLE001
        logger.warning("[ArrearsGuard] Redis delete failed: %s", e)


def _body_text(body: Union[str, bytes, dict, None]) -> str:
    if body is None:
        return ""
    if isinstance(body, dict):
        return str(body)
    if isinstance(body, (bytes, bytearray)):
        try:
            return body.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return str(body)
    return str(body)


def is_arrears_response(status_code: int, body: Union[str, bytes, dict, None]) -> bool:
    """判断是否「明确的欠费」响应。

    - status_code == 402
    - 或 body 文本里含 Arrearage / overdue-payment / account is in good standing
    """
    if status_code == 402:
        return True
    text = _body_text(body).lower()
    if not text:
        return False
    return any(marker in text for marker in _ARREARS_MARKERS)


def mark_if_arrears(status_code: int, body: Union[str, bytes, dict, None]) -> bool:
    """命中欠费则 mark 并返回 True。"""
    if is_arrears_response(status_code, body):
        mark_arrears(f"HTTP {status_code}: {_body_text(body)[:160]}")
        return True
    return False


def _read_response_text(response) -> str:
    """尽量同步取出 response 的 body 文本；任何失败返回空串。"""
    if response is None:
        return ""
    try:
        text = response.text
        if text:
            return text
    except Exception:  # noqa: BLE001 - 流式响应未读 body 时 .text 会抛
        pass
    # 兼容 response 还没读 body 的情况（sync .read()）
    try:
        read = getattr(response, "read", None)
        if callable(read):
            result = read()
            if isinstance(result, (bytes, bytearray)):
                return result.decode("utf-8", errors="replace")
            if isinstance(result, str) and result:
                return result
            try:
                text = response.text
                if text:
                    return text
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    # 兜底：内部已缓存的 _content
    try:
        content = getattr(response, "_content", None)
        if isinstance(content, (bytes, bytearray)) and content:
            return content.decode("utf-8", errors="replace")
        if isinstance(content, str) and content:
            return content
    except Exception:  # noqa: BLE001
        pass
    return ""


def mark_from_http_error(exc) -> bool:
    """从 httpx.HTTPStatusError 判断并 mark。

    非 httpx 异常、或读不到 body（且非 402）→ 返回 False，不抛异常。
    """
    try:
        import httpx

        if not isinstance(exc, httpx.HTTPStatusError):
            return False
    except Exception:  # noqa: BLE001
        return False
    try:
        response = getattr(exc, "response", None)
        if response is None:
            return False
        status_code = int(getattr(response, "status_code", 0) or 0)
        if status_code == 402:
            mark_arrears(f"HTTP {status_code}")
            return True
        body = _read_response_text(response)
        return mark_if_arrears(status_code, body)
    except Exception:  # noqa: BLE001 - 判定失败不能让调用方崩
        return False
