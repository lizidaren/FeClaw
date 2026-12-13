"""Agent 作用域 TOTP 会话探测（FIX-B）——`GET /api/totp/me`

问题（真机/测试实证）：
  生产子域 `*.feclaw.lizidaren.cn` 的 TOTP 登录只下发
  `feclaw_jwt_totp_<agent_hash>`（T-2），令牌是 `typ=totp` 的 **Agent 作用域**
  受限凭证（FIX-A 有意设计）。它能访问 `/api/agent/info`、`/api/chat/sessions`
  （实测 200），但页面级探测 `GET /api/oauth/me` 走 `Depends(get_current_user)`
  （只认 `typ=session`）⇒ 401，前端 `auth.js` 因此把子域页面判成未登录并跳回
  根域 `/login`（SSO 中继），子域链接实际不可用。

本端点只回答一个问题：**这个请求是不是一个合法的 Agent 作用域 TOTP 会话？**
它**不**放宽 FIX-A 的隔离（`utils/auth_dependencies.get_current_user` 语义一字
未改：`typ=totp` 访问全局端点仍然 401/403），也**不**把 TOTP 令牌变成全站会话：

  - 只返回受限信息 `{status, scope:"agent", agent_hash, user_id}`；
    **绝不**返回 username / is_admin / 其它 agent；
  - 校验三件事：签名 + exp（`decode_jwt_token`）、登出吊销
    （`jwt_version`，`is_token_revoked`）、以及令牌的 `agent_hash` 必须对应一个
    **真实存在且属于该 user_id** 的 Agent（删号后的旧 cookie 不再续命）；
  - 子域请求（Host 里能解出 agent hash）时，令牌 `agent_hash` 必须与 host 一致
    —— 与 `routers/feclaw_domain.get_user_from_jwt` 的页面绑定规则同一口径；
  - 无令牌 / 签名坏 / 过期 / 已吊销 / `typ=agent|refresh` / 归属不符 ⇒ **401**。

session 令牌访问本端点返回 `scope:"session"`（同样只有 user_id，不含
username/is_admin）：这样前端「先 session、再 Agent 作用域」的回退链可以在同一
个受限信息口径下工作，且 /api/oauth/me 的正式用户信息（含 is_admin）仍只由
`get_current_user` 提供，不因本端点而扩大。
"""

from __future__ import annotations

import logging
from typing import Optional, Tuple

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from models.agent_profile import AgentProfile
from models.database import User, get_db
from utils.agent_access import extract_hash_from_host, get_request_domain
from utils.auth import (
    TOKEN_TYPE_SESSION,
    TOKEN_TYPE_TOTP,
    decode_jwt_token,
    is_token_revoked,
    token_type,
    user_id_from_payload,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["totp"])

# 与 `routers/feclaw_domain.py` 写侧、`utils.csrf._TOTP_COOKIE_PREFIX` 同名同前缀。
TOTP_COOKIE_PREFIX = "feclaw_jwt_totp_"


def _unauthorized(detail: str) -> JSONResponse:
    """401（同 /api/oauth/me 的失败形态：调用方只据此判定「没登录」）。"""
    return JSONResponse(status_code=401, content={"status": "error", "detail": detail})


def _verify_totp_scope(
    token: str,
    *,
    expected_agent_hash: Optional[str],
    db: Session,
) -> Optional[Tuple[str, int]]:
    """校验一个候选 token 是否为本请求可接受的 Agent 作用域 TOTP 令牌。

    返回 `(agent_hash, user_id)`；任一条不满足返回 None：
    签名/过期（`decode_jwt_token`）、`typ != totp`、登出吊销（`jwt_version`）、
    缺少 `agent_hash`/`user_id`、与子域 host 的 hash 不一致。
    """
    if not token:
        return None
    payload = decode_jwt_token(token)  # 签名 + exp（不含吊销）
    if payload is None:
        return None
    if token_type(payload) != TOKEN_TYPE_TOTP:
        return None
    if is_token_revoked(payload, db=db):
        return None
    agent_hash = payload.get("agent_hash")
    user_id = user_id_from_payload(payload)
    if not agent_hash or user_id is None:
        return None
    # 子域绑定：与页面路由 get_user_from_jwt 同口径（令牌只能用在它自己的子域）。
    if expected_agent_hash is not None and agent_hash != expected_agent_hash:
        return None
    return str(agent_hash), user_id


def _agent_scope_is_alive(db: Session, agent_hash: str, user_id: int) -> bool:
    """Agent 仍存在且仍属于该 user（删号/转移后旧 cookie 不得继续渲染页面）。"""
    agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
    if agent is None:
        return False
    return str(agent.user_id) == str(user_id)


def _session_scope(token: str, db: Session) -> Optional[int]:
    """普通会话令牌（`typ=session`）→ user_id；失败 None。"""
    if not token:
        return None
    payload = decode_jwt_token(token)
    if payload is None:
        return None
    if token_type(payload) != TOKEN_TYPE_SESSION:
        return None
    if is_token_revoked(payload, db=db):
        return None
    user_id = user_id_from_payload(payload)
    if user_id is None:
        return None
    if db.query(User).filter(User.id == user_id).first() is None:
        return None
    return user_id


def _maybe_issue_csrf(response, request: Request) -> None:
    """补发可读 CSRF cookie（与 `/api/oauth/me` 同一行为）。

    子域 TOTP 页面此前没有 CSRF cookie，而 `utils.csrf.requires_csrf_token`
    对「带 TOTP cookie 的非安全方法」要求双提交 —— 不补发的话页面虽然能渲染，
    所有写操作都会 403。失败不影响探测结果。
    """
    try:
        from utils.csrf import csrf_cookie_name, generate_csrf_token, set_csrf_cookie

        if not request.cookies.get(csrf_cookie_name()):
            set_csrf_cookie(response, generate_csrf_token(), request)
    except Exception:  # pragma: no cover - 补发失败不影响探测
        logger.debug("[totp.me] CSRF cookie 补发失败", exc_info=True)


@router.get("/api/totp/me")
async def totp_me(request: Request, db: Session = Depends(get_db)):
    """Agent 作用域 TOTP 会话探测（受限信息；401 当无令牌/无效）。

    取凭据顺序（都要求 `typ=totp`）：
      1. `Authorization: Bearer`（显式凭据，非浏览器场景）；
      2. 子域 Host 对应的 `feclaw_jwt_totp_<hash>` cookie；
      3. Host 里解不出 hash 时（单主机部署，如 `/agent/<hash>/settings` 的
         「验证码测试」）逐个前缀扫描 per-agent cookie —— 只证明「持有者确实拿到
         过某个 Agent 的 TOTP」，返回的也仅是该 cookie 自己的作用域；数据面仍由
         FIX-A 的 agent_hash 作用域校验把关，这里不授予任何额外权限。
    都不是合法 TOTP 时，再回落判定普通 session（`typ=session`）⇒ `scope:"session"`。
    """
    auth_header = request.headers.get("Authorization", "")
    bearer = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""

    host_hash = extract_hash_from_host(get_request_domain(request))

    # 候选 (token, 该候选被要求绑定的 agent_hash)
    candidates = []
    if bearer:
        candidates.append((bearer, host_hash))
    if host_hash:
        cookie = request.cookies.get(f"{TOTP_COOKIE_PREFIX}{host_hash}")
        if cookie:
            candidates.append((cookie, host_hash))
    else:
        # 单主机部署：Host 无 agent hash，只能按前缀扫描（确定性顺序，便于复现）
        for name in sorted(request.cookies.keys()):
            if not name.startswith(TOTP_COOKIE_PREFIX):
                continue
            value = request.cookies.get(name)
            if value:
                candidates.append((value, None))

    for token, expected in candidates:
        scope = _verify_totp_scope(token, expected_agent_hash=expected, db=db)
        if scope is None:
            continue
        agent_hash, user_id = scope
        if not _agent_scope_is_alive(db, agent_hash, user_id):
            continue
        response = JSONResponse(
            content={
                "status": "success",
                "scope": "agent",
                "agent_hash": agent_hash,
                "user_id": user_id,
            }
        )
        _maybe_issue_csrf(response, request)
        return response

    # 无合法 TOTP 令牌 → 同一探测点回答普通会话（不含 is_admin/username）
    session_user_id = _session_scope(bearer or request.cookies.get("feclaw_jwt", ""), db)
    if session_user_id is not None:
        response = JSONResponse(
            content={
                "status": "success",
                "scope": "session",
                "agent_hash": None,
                "user_id": session_user_id,
            }
        )
        _maybe_issue_csrf(response, request)
        return response

    return _unauthorized("not_authenticated")


__all__ = ["router"]
