"""Agent 聊天页配套页面（信息 / 聊天记录 / 搜索 / 配置 / 分享 / 微信）。

页面路由只挂在 normal 模式，全部要求登录并校验 Agent 归属；未登录 302 ``/login``。
数据全部来自现有数据库 / 现有 API，不使用任何 mock 数据。
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import jinja2
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from models.database import (
    AgentConfig,
    AgentProfile,
    ConversationSession,
    SessionLocal,
    ShareMapping,
    User,
    WeChatBinding,
    get_db,
)
from routers.feclaw_domain import (
    _forbidden_page,
    _verify_agent_ownership,
    get_user_for_page,
)
from services.agent_init_service import AgentInitService, agent_init_service
from utils.agent_access import (
    agent_belongs_to_user,
    extract_agent_token,
    get_agent_scoped_user_id,
    require_totp_scope,
    totp_scoped_agent_hash,
)
from utils.auth import get_current_user
from utils.csrf import csrf_protect

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Agent UI"])

_templates_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(_templates_dir),
    cache_size=0,
    autoescape=jinja2.select_autoescape(),
)
templates = Jinja2Templates(env=_env)

_TOPIC_PREFIX_RE = re.compile(r"^\[(web|mobile)\]\s*", re.IGNORECASE)


# ────────────────────────────────────────────────────────────────────
# 小工具
# ────────────────────────────────────────────────────────────────────

def _utc_iso_z(value: Optional[datetime]) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc_text(value: Optional[datetime]) -> str:
    if value is None:
        return ""
    return value.strftime("%Y-%m-%d %H:%M UTC")


def _topic_display(topic: Optional[str]) -> str:
    raw = topic or ""
    return _TOPIC_PREFIX_RE.sub("", raw).strip()


def _agent_snapshot(db: Session, agent: AgentProfile, user_id) -> Dict[str, Any]:
    name = (agent.name or "").strip() or f"Agent {agent.hash}"
    binding = (
        db.query(WeChatBinding)
        .filter(
            WeChatBinding.agent_hash == agent.hash,
            WeChatBinding.user_id == int(user_id),
            WeChatBinding.status == "active",
        )
        .first()
    )
    return {
        "id": agent.id,
        "hash": agent.hash,
        "name": name,
        "avatar_char": name[:1].upper() if name else "A",
        "status": agent.status,
        "created_at_iso": _utc_iso_z(getattr(agent, "created_at", None)),
        "created_at_text": _utc_text(getattr(agent, "created_at", None)),
        "wechat_bound": binding is not None,
        "totp_configured": bool(getattr(agent, "totp_secret", None)),
    }


async def _page_agent(request: Request, agent_hash: str) -> Tuple[Optional[Dict[str, Any]], Optional[Any]]:
    """页面鉴权 + 归属校验；返回 (agent_snapshot, error_response)。"""
    user_id = await get_user_for_page(request)
    if not user_id:
        return None, RedirectResponse(
            url=f"/login?redirect_to={request.url.path}", status_code=302
        )
    if not _verify_agent_ownership(agent_hash, user_id):
        return None, _forbidden_page(request)
    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if not agent:
            return None, _forbidden_page(request)
        snapshot = _agent_snapshot(db, agent, user_id)
        return snapshot, None
    finally:
        db.close()


def _render(request: Request, template: str, agent: Dict[str, Any], **extra):
    context = {
        "request": request,
        "agent": agent,
        "agent_hash": agent["hash"],
        "agent_id": agent["id"],
        "agent_name": agent["name"],
    }
    context.update(extra)
    return templates.TemplateResponse(request, template, context)


def _current_model(db: Session, agent_hash: str) -> str:
    row = (
        db.query(AgentConfig)
        .filter(
            AgentConfig.key == f"agents/{agent_hash}/config",
            AgentConfig.agent_hash == agent_hash,
        )
        .first()
    )
    if row and row.value:
        try:
            parsed = json.loads(row.value)
            model = str(parsed.get("llm_model") or "").strip()
            if model:
                return model
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    return "跟随系统"


_TOOL_GROUP_MEMBERS: List[Tuple[str, str, Tuple[str, ...]]] = [
    ("file", "文件操作", ("file_read", "file_write", "file_list", "file_delete", "edit")),
    ("execution", "代码执行", ("bash", "python_background", "python_task_list", "python_task_output", "python_task_stop")),
    ("search", "搜索与网络", ("web_search", "knowledge_search", "knowledge_get")),
    ("session", "会话管理", (
        "create_cron_job", "schedule_reminder", "list_reminders", "cancel_reminder",
        "end_conversation", "list_conversations", "load_conversation",
        "generate_summary", "search_sessions", "auto_suggest_session",
    )),
    ("subagent", "子Agent", ("spawn_subagent", "list_subagent_roles")),
    ("utility", "实用工具", (
        "create_share_link", "generate_totp", "render_ui", "text_summarize", "text_translate",
        "image_generate", "html_render",
    )),
]


def _tool_states(agent_hash: str) -> Tuple[List[Dict[str, Any]], int]:
    available = list(AgentInitService.AVAILABLE_TOOLS)
    cfg = agent_init_service.load_agent_tools(agent_hash)
    if isinstance(cfg, dict):
        enabled = set(cfg.get("enabled") or [])
        disabled = set(cfg.get("disabled") or [])
        checked = enabled - disabled
    else:
        checked = set(AgentInitService.DEFAULT_ENABLED_TOOLS)

    grouped: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for gid, label, members in _TOOL_GROUP_MEMBERS:
        grouped[gid] = {"id": gid, "label": label, "tools": []}
        order.append(gid)
    leftovers = {"id": "other", "label": "其他", "tools": []}
    placed = set()
    for gid, _label, members in _TOOL_GROUP_MEMBERS:
        for name in members:
            if name not in available or name in placed:
                continue
            placed.add(name)
            grouped[gid]["tools"].append({"id": name, "checked": name in checked})
    for name in available:
        if name not in placed:
            leftovers["tools"].append({"id": name, "checked": name in checked})
    groups = [grouped[gid] for gid in order if grouped[gid]["tools"]]
    if leftovers["tools"]:
        groups.append(leftovers)
    return groups, len(checked & set(available))


def _share_url(request: Request, agent_hash: str, slug: Optional[str], share_hash: str) -> str:
    if not slug:
        return ""
    from config import settings

    domain = (getattr(settings, "FECLAW_PUBLIC_URL", "") or "").strip()
    if domain:
        return f"https://{agent_hash}.{domain}/s/{slug}"
    base = str(request.base_url).rstrip("/")
    return f"{base}/s/{slug}"


def _share_snapshot(db: Session, request: Request, agent_hash: str) -> List[Dict[str, Any]]:
    rows = (
        db.query(ShareMapping)
        .filter(ShareMapping.agent_hash == agent_hash, ShareMapping.revoked_at.is_(None))
        .order_by(ShareMapping.created_at.desc())
        .all()
    )
    now = datetime.utcnow()
    out: List[Dict[str, Any]] = []
    for row in rows:
        expires_at = row.expires_at
        expired = bool(expires_at is not None and expires_at < now)
        out.append({
            "id": row.id,
            "share_hash": row.share_hash,
            "slug": row.slug or "",
            "vfs_path": row.vfs_path,
            "url": _share_url(request, agent_hash, row.slug, row.share_hash),
            "expired": expired,
            "expires_at_iso": _utc_iso_z(expires_at),
            "expires_at_text": _utc_text(expires_at),
            "created_at_iso": _utc_iso_z(row.created_at),
        })
    return out


# ────────────────────────────────────────────────────────────────────
# 页面路由
# ────────────────────────────────────────────────────────────────────

@router.get("/agent/{agent_hash}/info", response_class=HTMLResponse)
async def agent_info_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    return _render(request, "agent_info.html", agent)


@router.get("/agent/{agent_hash}/chats", response_class=HTMLResponse)
async def agent_chats_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    return _render(request, "agent_chats.html", agent)


@router.get("/agent/{agent_hash}/chats/search", response_class=HTMLResponse)
async def agent_chats_search_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    return _render(request, "agent_chat_search.html", agent)


@router.get("/agent/{agent_hash}/rename", response_class=HTMLResponse)
async def agent_rename_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    return _render(request, "agent_rename.html", agent)


@router.get("/agent/{agent_hash}/preferences", response_class=HTMLResponse)
async def agent_preferences_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    return _render(request, "agent_preferences.html", agent)


@router.get("/agent/{agent_hash}/advanced", response_class=HTMLResponse)
async def agent_advanced_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    db = SessionLocal()
    try:
        model_name = _current_model(db, agent_hash)
        _groups, enabled_count = _tool_states(agent_hash)
        shares = _share_snapshot(db, request, agent_hash)
    finally:
        db.close()
    return _render(
        request,
        "agent_advanced.html",
        agent,
        model_name=model_name,
        tools_enabled_count=enabled_count,
        shares_count=len(shares),
    )


@router.get("/agent/{agent_hash}/advanced/model", response_class=HTMLResponse)
async def agent_advanced_model_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    db = SessionLocal()
    try:
        model_name = _current_model(db, agent_hash)
    finally:
        db.close()
    return _render(request, "agent_advanced_model.html", agent, model_name=model_name)


@router.get("/agent/{agent_hash}/advanced/tools", response_class=HTMLResponse)
async def agent_advanced_tools_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    groups, enabled_count = _tool_states(agent_hash)
    return _render(
        request,
        "agent_advanced_tools.html",
        agent,
        tool_groups=groups,
        tools_enabled_count=enabled_count,
    )


@router.get("/agent/{agent_hash}/advanced/channels", response_class=HTMLResponse)
async def agent_advanced_channels_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    db = SessionLocal()
    try:
        shares = _share_snapshot(db, request, agent_hash)
        # 活跃会话按当前登录用户统计（与 /api/console/agents/{id}/sessions 同源）
        user_id = await get_user_for_page(request)
        session_q = db.query(ConversationSession).filter(
            ConversationSession.agent_hash == agent_hash,
            ConversationSession.is_archived == False,  # noqa: E712
        )
        if user_id is not None:
            session_q = session_q.filter(ConversationSession.user_id == int(user_id))
        session_count = session_q.count()
    finally:
        db.close()
    return _render(
        request,
        "agent_advanced_channels.html",
        agent,
        shares=shares,
        shares_count=len(shares),
        active_session_count=session_count,
    )


@router.get("/agent/{agent_hash}/shares", response_class=HTMLResponse)
async def agent_shares_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    db = SessionLocal()
    try:
        shares = _share_snapshot(db, request, agent_hash)
    finally:
        db.close()
    return _render(request, "agent_shares.html", agent, shares=shares)


@router.get("/agent/{agent_hash}/wechat", response_class=HTMLResponse)
async def agent_wechat_page(agent_hash: str, request: Request):
    agent, error = await _page_agent(request, agent_hash)
    if error:
        return error
    return _render(request, "agent_wechat.html", agent)


# ────────────────────────────────────────────────────────────────────
# 配套 API（真实数据；不伪造）
# ────────────────────────────────────────────────────────────────────

def _owned_agent_api(db: Session, user: User, agent_hash: str) -> AgentProfile:
    agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
    if not agent or not agent_belongs_to_user(agent, user.id):
        raise HTTPException(status_code=403, detail="无权访问该 Agent")
    return agent


def _parse_messages(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, list):
        return [m for m in raw if isinstance(m, dict)]
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return [m for m in parsed if isinstance(m, dict)] if isinstance(parsed, list) else []


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    try:
        return json.dumps(content, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(content)


def _make_snippet(text: str, query: str, radius: int = 42) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        return ""
    lowered = clean.lower()
    idx = lowered.find(query.lower())
    if idx < 0:
        return clean[: radius * 2] + ("…" if len(clean) > radius * 2 else "")
    start = max(0, idx - radius)
    end = min(len(clean), idx + len(query) + radius)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return prefix + clean[start:end] + suffix


@router.get("/api/chat/search")
async def search_chat_history_api(
    request: Request,
    agent_hash: str = Query(..., description="Agent hash"),
    q: str = Query("", description="搜索关键词"),
    limit: int = Query(30, ge=1, le=100),
    user_id: int = Depends(get_agent_scoped_user_id),
    db: Session = Depends(get_db),
):
    """按关键词搜索当前 Agent 的会话与消息（真实 ConversationSession 数据）。"""
    query_text = (q or "").strip()
    agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
    if not agent or not agent_belongs_to_user(agent, user_id):
        raise HTTPException(status_code=403, detail="无权访问该 Agent")
    require_totp_scope(request, agent_hash)
    _ = totp_scoped_agent_hash(extract_agent_token(request))

    if not query_text:
        return JSONResponse(content={"status": "success", "query": "", "results": []})

    pattern = f"%{query_text}%"
    rows = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.user_id == int(user_id),
            ConversationSession.agent_hash == agent_hash,
            ConversationSession.is_archived == False,  # noqa: E712
        )
        .filter(
            (ConversationSession.topic.ilike(pattern))
            | (ConversationSession.messages.ilike(pattern))
            | (ConversationSession.summary.ilike(pattern))
        )
        .order_by(ConversationSession.updated_at.desc())
        .limit(120)
        .all()
    )

    results: List[Dict[str, Any]] = []
    for row in rows:
        messages = _parse_messages(row.messages)
        title = _topic_display(row.topic)
        if not title:
            for msg in messages:
                if msg.get("role") == "user" and _content_text(msg.get("content")).strip():
                    title = _content_text(msg.get("content")).strip()[:30]
                    break
        if not title:
            title = "新对话"

        matched_messages = []
        for msg in messages:
            text = _content_text(msg.get("content"))
            if query_text.lower() in text.lower():
                matched_messages.append((msg, text))
        if not matched_messages and query_text.lower() in title.lower():
            fallback_ts = _utc_iso_z(getattr(row, "updated_at", None))
            results.append({
                "session_id": row.session_id,
                "title": title,
                "snippet": _make_snippet(title, query_text),
                "role": "",
                "timestamp": fallback_ts,
                "message_count": row.message_count or len(messages),
            })
        else:
            for msg, text in matched_messages:
                ts = msg.get("timestamp")
                if isinstance(ts, (int, float)):
                    try:
                        ts = datetime.utcfromtimestamp(float(ts)).isoformat() + "Z"
                    except (ValueError, OSError):
                        ts = None
                if not ts:
                    ts = _utc_iso_z(getattr(row, "updated_at", None))
                results.append({
                    "session_id": row.session_id,
                    "title": title,
                    "snippet": _make_snippet(text, query_text),
                    "role": msg.get("role", ""),
                    "timestamp": ts,
                    "message_count": row.message_count or len(messages),
                })
                if len(results) >= limit:
                    break
        if len(results) >= limit:
            break

    return JSONResponse(content={
        "status": "success",
        "query": query_text,
        "results": results[:limit],
    })
