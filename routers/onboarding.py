"""入门引导页面（Part 1.7）。

* ``GET /onboarding/cross-border`` —— 数据出境单独同意页（登录后可见）。

本模块**只**实现这一个页面；学生认证页（Part 2）与设置页聚合不在范围内。
同意/拒绝的写入仍走既有 API ``POST /api/user/cross-border-consent``，
页面只负责展示当前状态与提交选择。
"""

import os
from typing import Optional

import jinja2
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from models.database import User
from config import settings
from utils.auth import get_current_user_optional

router = APIRouter(tags=["Onboarding"])

# 与 feclaw_domain 同一份模板目录与缓存设置（cache_size=0 防多线程缓存损坏）
templates_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(templates_dir),
    cache_size=0,
    autoescape=jinja2.select_autoescape(),
)
templates = Jinja2Templates(env=_env)


def _consent_state(user: User) -> Optional[str]:
    """NULL → None（未选择）；True → accepted；False → declined。"""
    if user.cross_border_consent is None:
        return None
    return "accepted" if bool(user.cross_border_consent) else "declined"


# TODO(legal): 后续 /legal/* 页面（用户协议/隐私政策条款页）同样受
# settings.LEGAL_ONBOARDING_ENABLED 控制；开关关闭时返回 404。
def _require_legal_onboarding_enabled() -> None:
    """LEGAL_ONBOARDING_ENABLED=False 时，协议/出境同意页面一律 404。"""
    if not getattr(settings, "LEGAL_ONBOARDING_ENABLED", False):
        raise HTTPException(status_code=404, detail="Not Found")


@router.get("/onboarding/cross-border", response_class=HTMLResponse)
async def cross_border_page(
    request: Request,
    _legal: None = Depends(_require_legal_onboarding_enabled),
    user: Optional[User] = Depends(get_current_user_optional),
):
    """数据出境同意页：未登录 302 到 /login。"""
    if user is None:
        return RedirectResponse(url="/login", status_code=302)

    resp = templates.TemplateResponse(
        request,
        "cross_border_consent.html",
        {
            "request": request,
            "consent_state": _consent_state(user),
        },
    )
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp
