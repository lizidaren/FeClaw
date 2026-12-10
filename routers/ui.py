"""S7 §5.1：``/api/ui/*`` 聚合端点（BFF 式只读组装，不新增业务写入路径）。

背景（``notes/refactor/FRONTEND-CONTRACT.md`` §5.1 / §5.4 / §6-S7）：

* 目标「换前端不动后端」：页面首屏只需要**一个**聚合端点，字段是「可显示值」
  的服务端唯一来源；
* 本文件目前只做 ``GET /api/ui/dashboard``：把 dashboard 首屏过去拼的
  ``/api/console/status`` + ``/api/oauth/me`` + ``/api/console/agents`` 合成一次
  返回，并复用其它阶段已经落地的派生语义：
    - KPI 计数沿用 S5 的 ``_safe_count`` 语义：**查不出来就 ``None`` + 原因**，
      绝不用 0 冒充「加载失败」；
    - Agent 状态文案沿用 S3 的 ``status_label_for`` / ``status_tone_for``
      （``models.agent_profile`` 是唯一映射点，不用 ``configured_at`` 反推）；
    - 会话渠道/话题沿用 S6 的 ``split_topic_channel``（``routers.feclaw_chat``
      是唯一拆分点，不在前端猜 ``[web]`` 前缀）。
* 鉴权复用既有 cookie 会话依赖（``get_current_user`` / ``get_current_token_payload``），
  与 ``/dashboard`` 页面一致；**不新增** Bearer / token 读取分支。
* 只读白名单字段：用户摘要只给 id / username / is_admin / auth_method，绝不返回
  ``password_hash``、``salt``、``totp_secret``、DSN 或任何存储凭证。
* 失败边界：单个数据块（KPI / agents / recent_sessions）失败时该块为 ``null``
  并把原因写进顶层 ``errors``，不把整页打成 500；只有数据库本身不可用
  （鉴权依赖查不到 User）才会 500。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from models.agent_profile import status_label_for, status_tone_for
from models.database import (
    AgentProfile,
    ChatHistory,
    ConversationSession,
    UploadedFile,
    User,
    get_db,
)
from utils.auth_dependencies import get_current_token_payload, get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ui", tags=["UI 聚合"])

# 最近会话摘要条数（只做首屏概览，不做分页；完整列表仍走 /api/chat/sessions）
RECENT_SESSIONS_LIMIT = 5

# KPI 卡片定义：id 与展示文案由服务端唯一给出，前端只渲染。
_KPI_CARDS: Sequence[tuple] = (
    ("conversations", "总对话"),
    ("agents", "Agent 数"),
    ("files", "文件数"),
)


# ── 错误文本脱敏 ────────────────────────────────────────────────────────────
# 失败原因要可诊断，但不能把 DSN / 口令带出到响应体（§5.2 "不把敏感凭证带出"）。
# 整条 DSN（含账号口令、主机、库名）一律替换成占位符，不做「只抹口令」的猜测。
_DSN_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s,;]+")
_SECRET_KV_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|dsn)\s*[=:]\s*[^\s,;]+"
)


def _public_error(exc: BaseException) -> str:
    """把异常压成一行可展示文本，并抹掉 DSN 里的凭据与 ``key=value`` 型秘密。"""
    text = " ".join(str(exc).split())
    text = _DSN_RE.sub("<dsn>", text)
    text = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}=***", text)
    return f"{type(exc).__name__}: {text[:200]}"


def _rollback_quietly(db: Session) -> None:
    """一次失败的语句会让 session 进入 failed 状态；回滚一次避免指标连坐。"""
    try:
        db.rollback()
    except Exception:  # pragma: no cover - 回滚失败不改变「该块失败」的结论
        pass


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


# ── KPI：S5 ``_safe_count`` 语义（失败 = None + error，不是 0）───────────────

def _safe_count(
    db: Session,
    column,
    field: str,
    errors: Dict[str, str],
    *,
    distinct: bool = False,
    filters: Sequence[Any] = (),
) -> Optional[int]:
    """返回真实计数；查询失败返回 ``None`` 并把原因写进 ``errors[field]``。

    0 是**真实的计数结果**（例如新用户确实还没有会话），不能拿它表示「查不出来」。
    与 ``routers/admin_panel.py::_safe_count`` 保持同一语义（本文件不 import 私有
    实现，避免聚合层反向依赖管理后台）。
    """
    try:
        expr = func.count(func.distinct(column)) if distinct else func.count(column)
        query = db.query(expr)
        for condition in filters:
            query = query.filter(condition)
        return int(query.scalar() or 0)
    except Exception as exc:  # noqa: BLE001 - 计数失败必须可表达
        errors[field] = _public_error(exc)
        logger.warning("[ui.dashboard] KPI %s 查询失败: %s", field, exc)
        _rollback_quietly(db)
        return None


def _build_kpi(db: Session, user_id: int) -> Dict[str, Any]:
    """KPI 块：``cards`` + 卡片级 ``errors``；单卡失败不影响其它卡。"""
    errors: Dict[str, str] = {}

    values = {
        # 「总对话」与 /api/console/status 同口径：按 session_id 去重，不是消息行数。
        "conversations": _safe_count(
            db,
            ChatHistory.session_id,
            "conversations",
            errors,
            distinct=True,
            filters=(ChatHistory.user_id == user_id,),
        ),
        "agents": _safe_count(
            db,
            AgentProfile.id,
            "agents",
            errors,
            filters=(AgentProfile.user_id == user_id,),
        ),
        "files": _safe_count(
            db,
            UploadedFile.id,
            "files",
            errors,
            filters=(UploadedFile.user_id == user_id,),
        ),
    }

    cards: List[Dict[str, Any]] = []
    for card_id, label in _KPI_CARDS:
        value = values.get(card_id)
        error = errors.get(card_id)
        cards.append({
            "id": card_id,
            "label": label,
            "value": value,
            # ok=False 时 value 必为 None：前端据此显示「—/加载失败」而不是绿色的 0。
            "ok": error is None,
            "error": error,
        })
    return {"cards": cards, "errors": errors}


# ── Agent 列表：S3 派生字段 + 服务端拼好的 URL ─────────────────────────────

def _load_agents(db: Session, user_id: int) -> List[Dict[str, Any]]:
    agents = (
        db.query(AgentProfile)
        .filter(AgentProfile.user_id == user_id)
        .order_by(AgentProfile.created_at.desc())
        .all()
    )
    payload: List[Dict[str, Any]] = []
    for agent in agents:
        raw_status = getattr(agent, "status", None)
        payload.append({
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "description": agent.description or "",
            "status": raw_status,
            # S3：文案/色调唯一来源；前端不再按 status 或 configured_at 推导。
            "status_label": status_label_for(raw_status),
            "status_tone": status_tone_for(raw_status),
            "is_default": bool(getattr(agent, "is_default", False)),
            "created_at": _iso(getattr(agent, "created_at", None)),
            "initialized_at": _iso(getattr(agent, "initialized_at", None)),
            "configured_at": _iso(getattr(agent, "configured_at", None)),
            # URL 也是展示值：由服务端给出，页面不再自己拼 /chat?agent=... 。
            "chat_url": f"/chat?agent={agent.id}",
            "settings_url": f"/agent/{agent.hash}/settings",
        })
    return payload


# ── 最近会话摘要：S6 channel / topic_display ───────────────────────────────

def _load_recent_sessions(
    db: Session, user_id: int, limit: int = RECENT_SESSIONS_LIMIT
) -> List[Dict[str, Any]]:
    # 延迟 import：单点复用 S6 的拆分函数，避免把 feclaw_chat 的完整依赖图
    # 引入本模块的导入期（也避免循环 import）。
    from routers.feclaw_chat import split_topic_channel

    sessions = (
        db.query(ConversationSession)
        .filter(ConversationSession.user_id == user_id)
        .order_by(ConversationSession.updated_at.desc())
        .limit(limit)
        .all()
    )

    hashes = [s.agent_hash for s in sessions if getattr(s, "agent_hash", None)]
    names: Dict[str, str] = {}
    if hashes:
        for agent in (
            db.query(AgentProfile)
            .filter(AgentProfile.hash.in_(sorted(set(hashes))))
            .all()
        ):
            names[agent.hash] = agent.name

    payload: List[Dict[str, Any]] = []
    for session in sessions:
        channel, topic_display = split_topic_channel(getattr(session, "topic", None))
        payload.append({
            "session_id": session.session_id,
            "agent_hash": getattr(session, "agent_hash", None),
            "agent_name": names.get(getattr(session, "agent_hash", None)),
            # S6：``channel`` 只来自 topic 前缀（IM 的 channel 列语义不动，suspended）。
            "channel": channel,
            "topic_display": topic_display,
            "message_count": int(getattr(session, "message_count", 0) or 0),
            "updated_at": _iso(getattr(session, "updated_at", None)),
        })
    return payload


# ── 用户摘要（只读白名单）─────────────────────────────────────────────────

def _user_summary(user: User, token_payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    payload = token_payload or {}
    # 本地口令登录签发的会话令牌没有 auth_method claim（create_jwt_token 只写
    # user_id/username）；OAuth / Platform 路径会写 platform。缺省即本地登录。
    auth_method = payload.get("auth_method") or "local"
    username = getattr(user, "username", None)
    return {
        "id": user.id,
        "username": username,
        # User 模型没有独立 display_name 列；同值别名，前端不必再自己兜底。
        "display_name": username,
        "is_admin": bool(getattr(user, "is_admin", False)),
        "auth_method": auth_method,
        "created_at": _iso(getattr(user, "created_at", None)),
    }


@router.get("/dashboard")
async def dashboard_bootstrap(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    token_payload: Dict[str, Any] = Depends(get_current_token_payload),
):
    """dashboard 首屏唯一数据源：用户摘要 + KPI + Agent 列表 + 最近会话。

    响应形状（稳定契约）::

        {
          "ok": bool,                 # 任一块失败 ⇒ false（HTTP 仍 200）
          "generated_at": iso,
          "user": {id, username, display_name, is_admin, auth_method, created_at},
          "kpi": {"cards": [{id,label,value,ok,error}], "errors": {...}} | null,
          "agents": [{id,hash,name,...,status_label,status_tone,chat_url,...}] | null,
          "recent_sessions": [{session_id,agent_hash,channel,topic_display,...}] | null,
          "errors": {"<块名>": "原因"}
        }

    块级失败返回 ``null`` + ``errors[<块名>]``；KPI 卡片级失败额外保留
    ``card.value = null`` / ``card.ok = false`` / ``card.error``。
    """
    block_errors: Dict[str, str] = {}

    kpi: Optional[Dict[str, Any]] = None
    try:
        kpi = _build_kpi(db, user.id)
        # 单卡失败保留「卡片 value=null + error」；**全部**卡片失败时整块收敛成
        # ``null + errors.kpi``，与「失败块返回 null + error」的契约一致。
        if kpi is not None and not any(card["ok"] for card in kpi["cards"]):
            details = "; ".join(
                f"{card_id}: {reason}" for card_id, reason in kpi["errors"].items()
            )
            block_errors["kpi"] = f"KPI 全部失败: {details}" if details else "KPI 全部失败"
            kpi = None
    except Exception as exc:  # noqa: BLE001 - 整块失败也不能 500
        block_errors["kpi"] = _public_error(exc)
        logger.warning("[ui.dashboard] KPI 块失败: %s", exc)
        _rollback_quietly(db)

    agents: Optional[List[Dict[str, Any]]] = None
    try:
        agents = _load_agents(db, user.id)
    except Exception as exc:  # noqa: BLE001
        block_errors["agents"] = _public_error(exc)
        logger.warning("[ui.dashboard] Agent 列表失败: %s", exc)
        _rollback_quietly(db)

    recent_sessions: Optional[List[Dict[str, Any]]] = None
    try:
        recent_sessions = _load_recent_sessions(db, user.id)
    except Exception as exc:  # noqa: BLE001
        block_errors["recent_sessions"] = _public_error(exc)
        logger.warning("[ui.dashboard] 最近会话失败: %s", exc)
        _rollback_quietly(db)

    cards_ok = kpi is not None and all(card["ok"] for card in kpi["cards"])

    body = {
        "ok": not block_errors and cards_ok,
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "user": _user_summary(user, token_payload),
        "kpi": kpi,
        "agents": agents,
        "recent_sessions": recent_sessions,
        "errors": block_errors,
    }
    return JSONResponse(
        content=body,
        headers={"Cache-Control": "no-store"},
    )
