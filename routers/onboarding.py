"""入门引导页面（Part 1.7 / 2B）。

* ``GET /onboarding/cross-border`` —— 数据出境单独同意页（登录后可见）。
* ``GET /verify-student``          —— 学生认证页（Part 2B，受
  ``STUDENT_VERIFICATION_ENABLED`` 控制）。

同意/拒绝的写入仍走既有 API ``POST /api/user/cross-border-consent``，
学生认证提交/状态查询走 ``/api/student-verification``；页面只负责展示与提交。
"""

import os
from typing import Optional
from urllib.parse import urlsplit

import jinja2
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt

from models.database import User, AgentProfile, get_db
from config import settings
from utils.auth import get_current_user_optional
from services.web_model_settings import format_overseas_model_names
from sqlalchemy.orm import Session

router = APIRouter(tags=["Onboarding"])

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LEGAL_DOCS_DIR = os.path.join(_PROJECT_ROOT, "docs", "legal")

# 安全 Markdown 渲染：禁用 raw HTML（html_block/html_inline），避免注入。
_md = MarkdownIt("commonmark", {"html": False}).disable(["html_block", "html_inline"])

# 与 feclaw_domain 同一份模板目录与缓存设置（cache_size=0 防多线程缓存损坏）
templates_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(templates_dir),
    cache_size=0,
    autoescape=jinja2.select_autoescape(),
)
templates = Jinja2Templates(env=_env)


def _require_legal_onboarding_enabled() -> None:
    """LEGAL_ONBOARDING_ENABLED=False 时，协议/出境同意页面一律 404。"""
    if not getattr(settings, "LEGAL_ONBOARDING_ENABLED", False):
        raise HTTPException(status_code=404, detail="Not Found")


def _render_legal_page(
    request: Request, filename: str, title: str, *, embed: bool = False, back_url: str = "/"
):
    """读取 docs/legal/<filename>，替换运营者占位符并安全渲染为 HTML。"""
    path = os.path.join(_LEGAL_DOCS_DIR, filename)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Not Found")
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read()

    operator_name = str(getattr(settings, "OPERATOR_NAME", "") or "").strip()
    contact_email = str(getattr(settings, "OPERATOR_CONTACT_EMAIL", "") or "").strip()
    if not contact_email:
        contact_email = "未配置"
    raw = raw.replace("{{ operator_name }}", operator_name)
    raw = raw.replace("{{ contact_email }}", contact_email)
    content_html = _md.render(raw)

    resp = templates.TemplateResponse(
        request,
        "legal_page.html",
        {
            "request": request,
            "title": title,
            "content_html": content_html,
            "back_url": back_url,
            "embed": embed,
        },
    )
    return resp


def _safe_back_url(from_: str) -> str:
    """只接受站内相对路径，避免开放重定向。"""
    raw = (from_ or "").strip()
    if raw.startswith("/") and not raw.startswith("//"):
        return raw
    return "/"


def _safe_next_url(raw: Optional[str]) -> Optional[str]:
    """校验 consent 后的回跳地址：仅接受站内相对路径，非法返回 None。

    允许保留 query string / fragment（如 ``/chat/8d85?foo=1``）。
    """
    if not raw:
        return None
    value = raw.strip()
    if not value or len(value) > 512:
        return None
    if not value.startswith("/") or value.startswith("//"):
        return None
    if "\\" in value:
        return None
    # 拒绝控制字符（含 CR/LF/TAB），避免 header/JS 注入
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return None
    return value


@router.get("/legal/terms", response_class=HTMLResponse)
async def legal_terms_page(
    request: Request,
    embed: bool = Query(False),
    from_: str = Query("", alias="from"),
    _legal: None = Depends(_require_legal_onboarding_enabled),
):
    """用户协议页。"""
    return _render_legal_page(
        request, "terms-2026-12-13.md", "用户协议",
        embed=embed, back_url=_safe_back_url(from_),
    )


@router.get("/legal/privacy", response_class=HTMLResponse)
async def legal_privacy_page(
    request: Request,
    embed: bool = Query(False),
    from_: str = Query("", alias="from"),
    _legal: None = Depends(_require_legal_onboarding_enabled),
):
    """隐私政策页。"""
    return _render_legal_page(
        request, "privacy-2026-12-13.md", "隐私政策",
        embed=embed, back_url=_safe_back_url(from_),
    )


@router.get("/register", response_class=HTMLResponse)
async def register_page(
    request: Request,
    invite: str = Query(""),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """本地账号注册页。已登录直接回首页。"""
    if user is not None:
        return RedirectResponse(url="/", status_code=302)

    legal_onboarding_enabled = bool(
        getattr(settings, "LEGAL_ONBOARDING_ENABLED", False)
    )
    invite_code = (invite or "").strip()
    resp = templates.TemplateResponse(
        request,
        "register.html",
        {
            "request": request,
            "legal_onboarding_enabled": legal_onboarding_enabled,
            "invite_from_url": bool(invite_code),
            "invite_code": invite_code,
        },
    )
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


def _consent_state(user: User) -> Optional[str]:
    """NULL → None（未选择）；True → accepted；False → declined。"""
    if user.cross_border_consent is None:
        return None
    return "accepted" if bool(user.cross_border_consent) else "declined"


@router.get("/onboarding/cross-border", response_class=HTMLResponse)
async def cross_border_page(
    request: Request,
    next_path: Optional[str] = Query(None, alias="next"),
    _legal: None = Depends(_require_legal_onboarding_enabled),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """数据出境同意页：未登录 302 到 /login。"""
    if user is None:
        return RedirectResponse(url="/login", status_code=302)

    next_url = _safe_next_url(next_path) or (
        "/verify-student"
        if getattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
        else (
            "/onboarding/create-agent"
            if getattr(settings, "AGENT_ONBOARDING_ENABLED", False)
            else "/"
        )
    )
    resp = templates.TemplateResponse(
        request,
        "cross_border_consent.html",
        {
            "request": request,
            "consent_state": _consent_state(user),
            "next_url": next_url,
            "overseas_models_text": format_overseas_model_names(),
        },
    )
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@router.get("/verify-student", response_class=HTMLResponse)
async def verify_student_page(
    request: Request,
    user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    """学生认证页：开关关闭 404；未登录 302 到 /login。"""
    if not getattr(settings, "STUDENT_VERIFICATION_ENABLED", False):
        raise HTTPException(status_code=404, detail="Not Found")
    if user is None:
        return RedirectResponse(url="/login", status_code=302)

    verified = bool(getattr(user, "student_verified", False))
    agent_onboarding_enabled = bool(
        getattr(settings, "AGENT_ONBOARDING_ENABLED", False)
    )
    has_agent = (
        db.query(AgentProfile).filter(AgentProfile.user_id == user.id).first()
        is not None
    )
    next_url = "/onboarding/create-agent" if agent_onboarding_enabled else "/"
    next_after_verified = (
        "/onboarding/create-agent"
        if agent_onboarding_enabled and not has_agent
        else None
    )
    resp = templates.TemplateResponse(
        request,
        "verify_student.html",
        {
            "request": request,
            "student_verified": verified,
            "student_no": (user.student_no if verified else "") or "",
            "general_daily_points": settings.GENERAL_DAILY_POINTS,
            "student_daily_points": settings.STUDENT_DAILY_POINTS,
            "next_url": next_url,
            "has_agent": has_agent,
            "next_after_verified": next_after_verified,
        },
    )
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


def _require_agent_onboarding_enabled() -> None:
    """AGENT_ONBOARDING_ENABLED=False 时，注册收尾创建页 404。"""
    if not getattr(settings, "AGENT_ONBOARDING_ENABLED", False):
        raise HTTPException(status_code=404, detail="Not Found")


@router.get("/onboarding/create-agent", response_class=HTMLResponse)
async def onboarding_create_agent_page(
    request: Request,
    _flag: None = Depends(_require_agent_onboarding_enabled),
    user: Optional[User] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    """注册收尾引导页：创建第一个智能体（学习向导 / 自定义）。

    开关关闭 404；未登录 302 /login；已有 ≥1 个 Agent 302 /。
    """
    if user is None:
        return RedirectResponse(url="/login", status_code=302)

    existing = (
        db.query(AgentProfile)
        .filter(AgentProfile.user_id == user.id)
        .first()
    )
    if existing is not None:
        return RedirectResponse(url="/", status_code=302)

    resp = templates.TemplateResponse(
        request,
        "onboarding_create_agent.html",
        {"request": request},
    )
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp
