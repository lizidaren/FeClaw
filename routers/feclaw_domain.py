"""
FeClaw 域名专用路由

用于 *.feclaw.chat 域名的简化路由：
- / → 主页
- /login → 登录页面
- /initialize → 重定向到 /login（向后兼容）
- /files → 文件管理器
- /chat → 聊天界面
- /dashboard → 控制台
- /settings → 设置页面
- /api/xxx → API 接口

所有路由都是简化路径，不带 /api/feclaw 前缀。
"""

import logging
from typing import Optional
from datetime import datetime, timedelta, timezone
from config import settings
from services.web_model_settings import format_overseas_model_names
from fastapi import APIRouter, Request, Depends, HTTPException, Query, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func
import os
import base64

logger = logging.getLogger(__name__)

from services.totp_service import TOTPService
from models.database import SessionLocal, ConversationSession, User, get_db
import jwt as pyjwt
from models.agent_profile import AgentProfile
from models.database import WeChatBinding
from utils.auth import (
    get_current_user,
    get_admin_user,
    decode_jwt_token,
    bump_user_jwt_version,
    user_id_from_payload,
    is_token_revoked,
)
from utils.auth_cookies import clear_auth_cookies, clear_session_cookies
from utils.csrf import csrf_protect
from models.database import User as DbUser
from utils.qr import generate_qr_data_url
from services.file_storage import create_file_storage as s
# Q12: agent 访问控制单点判定（归属校验 / 域名 hash 解析）—— 唯一实现，勿在别处复制
from utils.agent_access import (
    extract_hash_from_host,
    get_request_domain as _get_domain,
    user_owns_agent,
    agent_belongs_to_user,
    get_authorized_agent_hash,
    extract_agent_token,
    totp_scoped_agent_hash,
)

router = APIRouter(tags=["FeClaw 域名路由"])

# 配置 Jinja2Templates（cache_size=0 防止多线程缓存损坏）
templates_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
import jinja2
_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(templates_dir),
    cache_size=0,
    autoescape=jinja2.select_autoescape(),
)
templates = Jinja2Templates(env=_env)


# ==================== 辅助函数 ====================
#
# `extract_hash_from_host` / `_get_domain` 已收敛到 `utils/agent_access.py`
# （Q12 单点判定），此处仅 re-export —— 其它模块（feclaw_chat / wechat /
# static_site_public / apps_gateway）仍按旧路径 `from routers.feclaw_domain import ...`
# 导入，保持向后兼容。


def _subdomain_login_redirect(
    request: Request, next_path: Optional[str] = None
) -> RedirectResponse:
    """页面未登录：子域名统一回根域名的用户密码登录页，避免落到子域名 TOTP 登录页。"""
    root = getattr(settings, "FECLAW_PUBLIC_URL", "") or ""
    host = _get_domain(request) or ""
    if root and host and host != root and host.endswith("." + root) and next_path:
        return RedirectResponse(
            url=f"https://{root}/login?redirect_to={next_path}",
            status_code=302,
        )
    if next_path:
        return RedirectResponse(url=f"/login?redirect_to={next_path}", status_code=302)
    return RedirectResponse(url="/login", status_code=302)


def wants_html(request: Request) -> bool:
    """请求是否来自页面导航（Accept 含 text/html）。

    P1-1（E2E-8 G1）：页面路由的 403/404 此前由 FastAPI 默认渲染成裸 JSON
    ``{"detail": "..."}``，普通用户看到的是机器文档。这里做内容协商：
    浏览器导航 → 品牌错误页；API / fetch（``Accept: */*`` 或 json）→ 仍 JSON。
    """
    accept = (request.headers.get("accept") or "").lower()
    return "text/html" in accept


def brand_error_page(status_code: int, message: str = "", heading: str = "") -> HTMLResponse:
    """渲染 FeClaw 品牌错误页（复用 static_site_public 的 404 模板）。

    ``static_site_public`` 在模块级 import 本模块，所以这里必须**延迟导入**
    以避免循环依赖；请求期两模块均已加载，代价可忽略。
    """
    from routers.static_site_public import render_feclaw_error

    return HTMLResponse(
        content=render_feclaw_error(
            status_code,
            heading=heading or str(status_code),
            message=message,
        ),
        status_code=status_code,
    )


def _forbidden_page(request: Request, message: str = "无权访问该页面") -> HTMLResponse:
    """页面路由的所有权校验失败 → 品牌 403 页（而不是裸 JSON）。

    仅对浏览器导航（``Accept: text/html``）生效；API/fetch 请求保持原有
    ``HTTPException(403, "无权访问")`` JSON 契约不变。
    """
    if not wants_html(request):
        raise HTTPException(status_code=403, detail="无权访问")
    return brand_error_page(403, message=message, heading="403")


def _cst_text(value):
    """存储层 UTC datetime → 北京时间显示文本（YYYY-MM-DD HH:MM）。"""
    if not value:
        return None
    moment = value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(_CST).strftime("%Y-%m-%d %H:%M")


def get_agent_info(agent_hash: str) -> Optional[dict]:
    """获取 Agent 信息"""
    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if not agent:
            return None

        channels = []
        wechat_binding = db.query(WeChatBinding).filter(WeChatBinding.agent_hash == agent.hash).first()
        if wechat_binding:
            channels.append({
                "type": "wechat",
                "name": "微信",
                "status": "已绑定" if wechat_binding.ilink_token else "待绑定"
            })

        return {
            "hash": agent.hash,
            "name": agent.name or f"Agent {agent.hash}",
            "user_id": agent.user_id,
            "status": agent.status,
            "created_at": _cst_text(agent.created_at) or "未知",
            "initialized_at": _cst_text(agent.initialized_at),
            "channels": channels,
            "totp_secret": agent.totp_secret
        }
    finally:
        db.close()


def _get_token_from_request(request: Request) -> Optional[str]:
    """从请求中提取 JWT token（优先 Authorization header，其次 cookie）"""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:]

    # 1. 主 cookie：feclaw_jwt（Platform / 本地登录）
    token = request.cookies.get("feclaw_jwt")
    if token:
        return token

    # 2. 子域名上尝试 Agent 专属 TOTP cookie
    host = _get_domain(request)
    agent_hash = extract_hash_from_host(host)
    if agent_hash:
        totp_token = request.cookies.get(f"feclaw_jwt_totp_{agent_hash}")
        if totp_token:
            return totp_token

    return request.cookies.get("platform_session")


async def get_user_from_jwt(request: Request) -> str:
    """从 JWT 获取用户 ID（支持 Authorization header 和 cookie）"""
    token = _get_token_from_request(request)
    if not token:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")

    result = TOTPService.verify_jwt(token)
    if not result:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    # TOTP JWT 带 agent_hash，只能在对应子域名下使用
    if result.get("agent_hash"):
        host = _get_domain(request)
        sub_hash = extract_hash_from_host(host)
        if result["agent_hash"] != sub_hash:
            raise HTTPException(status_code=401, detail="Token scoped to agent subdomain only")

    # Q28/F2 + F3：统一解析成真正的 FeClaw 本地 user_id（登出吊销 + 跨系统 UserLink 映射）。
    # Platform 格式 token 解析不到 ⇒ 拒绝；FeClaw 本地 token 已吊销 ⇒ 拒绝。
    user_id = _resolve_local_user_id(token)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Invalid, revoked or unmapped token")

    return user_id


def _resolve_local_user_id(token: str) -> Optional[int]:
    """把请求里的 token 解析成真正的 FeClaw 本地 user_id（Q28/F2+F3 单点判定）。

    FIX-A（Q28 §6.3）：本函数收敛为对 `utils.auth_dependencies.resolve_local_user_id`
    的薄包装 —— API 路径（auth_dependencies）与页面路径（此处）共用同一份
    UserLink 解析 + 登出吊销逻辑，杜绝「API 路径不做 UserLink 解析」的同源错位。
    """
    from utils.auth_dependencies import resolve_local_user_id
    return resolve_local_user_id(token)


async def get_user_for_page(request: Request) -> Optional[str]:
    """页面路由认证：从 JWT 获取用户 ID，失败返回 None（由路由决定重定向）"""
    try:
        return await get_user_from_jwt(request)
    except Exception:
        return None


# ==================== 认证选项端点 ====================

@router.post("/api/auth/logout")
async def logout_api(request: Request, _csrf: None = Depends(csrf_protect)):
    """退出登录：服务端吊销 + 清除全部认证 cookie。

    Q1 修复的两个缺陷：
      1. **假退出** —— 现在把该用户的 `jwt_version` +1，此前签发的所有 local JWT
         立刻失效（校验见 utils.auth.is_token_revoked）；
      2. **cookie 删不掉** —— 清除逻辑统一走 utils.auth_cookies.clear_auth_cookies，
         带上前缀 domain（与 routers/oauth.py 写入时同一个推导函数），
         名字也对齐为 feclaw_jwt / feclaw_id_token / platform_token（不再是 id_token）。

    token 已过期也照样清 cookie；吊销是尽力而为（解不出 user_id 则跳过）。
    """
    revoked = False
    token = _get_token_from_request(request)
    if token:
        payload = decode_jwt_token(token)
        if payload is None:
            # 已过期/签名异常仍尝试解出 user_id，保证「过期后点退出」也能吊销
            try:
                payload = pyjwt.decode(
                    token, settings.JWT_SECRET,
                    algorithms=[settings.JWT_ALGORITHM],
                    options={"verify_exp": False},
                )
            except Exception:
                payload = None
        if payload:
            revoked = bump_user_jwt_version(user_id_from_payload(payload))

    resp = JSONResponse(content={"status": "ok", "message": "已退出登录", "revoked": revoked})
    # T18a：登出必须清干净全部会话 cookie（含 CSRF 与 TOTP 的 per-agent cookie），
    # 否则登出后旧 CSRF token 还能配新会话、旧 TOTP cookie 仍可复用。
    clear_session_cookies(resp, request=request)
    return resp


@router.get("/api/auth/options")
async def auth_options(host: str = Query(None), request: Request = None):
    """
    返回当前域名的登录选项。
    子域名在 SSO 失败时可调用此端点获取可用的认证方式。

    Query params:
        host: 完整 hostname

    Returns:
        {
            "is_subdomain": bool,
            "agent_hash": str or null,
            "auth_methods": ["totp", "platform_login"],
            "platform_login_url": "...",
            "oauth_login_url": "..."
        }
    """
    feclaw_domain = settings.FECLAW_PUBLIC_URL
    if not host and request:
        host = _get_domain(request)

    # 未配置 FECLAW_PUBLIC_URL 时默认非子域名
    if not feclaw_domain:
        is_subdomain = False
    else:
        is_subdomain = bool(host and host.endswith(f".{feclaw_domain}") and host != feclaw_domain)
    agent_hash = extract_hash_from_host(host) if host else None

    # 检查当前是否有有效的 token
    # Q28/F2 + F3：session 有效 = 类型合法 且 未吊销 且（若为 Platform token）UserLink 映射成功。
    has_session = False
    if request:
        token = _get_token_from_request(request)
        if token:
            result = TOTPService.verify_jwt(token)
            has_session = result is not None and _resolve_local_user_id(token) is not None

    return {
        "host": host,
        "is_subdomain": is_subdomain,
        "agent_hash": agent_hash,
        "has_session": has_session,
        "auth_methods": ["totp", "platform_login"] if is_subdomain else ["platform_login"],
        "platform_login_url": f"https://{feclaw_domain}/login",
        "oauth_login_url": "/api/oauth/login",
        "feclaw_domain": feclaw_domain,
    }


# ==================== SSO 同步端点 ====================

def _safe_sync_hostname(host: str) -> Optional[str]:
    """Q19/C7：把 query 的 `host` 解析成 hostname 并做后缀白名单校验。

    - 未配置 FECLAW_PUBLIC_URL → 一律返回 None（不信任任何外部 host，只做同源跳转）
    - 用 `urlparse(...).hostname` 精确比较，堵住原 `host.endswith(".feclaw.chat")`
      被 `attacker.com/.feclaw.chat` 绕过的整串匹配漏洞。

    返回 None 表示不信任（fallback 到同源路径，绝不放行外部 host）。
    """
    from urllib.parse import urlparse
    feclaw_domain = settings.FECLAW_PUBLIC_URL
    if not feclaw_domain or not host:
        return None
    try:
        h = urlparse(f"//{host}").hostname
    except Exception:
        return None
    if not h or h == feclaw_domain:
        return None
    if h.endswith(f".{feclaw_domain}"):
        return h
    return None


@router.get("/api/auth/sync")
async def auth_sync(
    request: Request,
    redirect: str = Query("/dashboard"),
    host: str = Query(None)
):
    """
    SSO 同步端点：子域名调用此端点。
    检查根域名 cookie，如果有效则重定向回子域名并携带 token。

    Q19/C7：修复开放重定向 + JWT 进 URL 两个缺陷：
      - `host` 只允许白名单子域名（urlparse hostname + 后缀精确匹配）；
      - `redirect` 只允许以 `/` 开头且不以 `//` 开头；
      - token 改走 URL fragment（`#token=`），不再进入 query（Referer/日志不外泄）。

    Query params:
        redirect: 验证成功后重定向到的路径（如 /agent/5178 或 /dashboard）
        host: 原始请求的完整 hostname

    流程：
    1. 检查 request 的 cookie 中是否有 feclaw_jwt
    2. 如果有 && jwt 有效 → 302 到 {host}{redirect}#token=xxx
    3. 如果没有/无效 → 302 到 /login（根域名登录页，登录后会重定向回来）
    """
    token = _get_token_from_request(request)
    if token:
        from services.oauth_service import oauth_service
        from utils.auth import is_token_revoked
        result = oauth_service.verify_local_jwt(token)
        if not result:
            # 可能是 Platform 格式的 JWT（sub 是 int），尝试转换。
            # ⚠️ 必须先过吊销检查：否则拿一个已登出的旧 token 走这条 fallback
            #    会被重新签发成新 token，直接绕过 Q1 的登出吊销。
            try:
                raw = pyjwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM], options={"verify_sub": False})
                if "sub" in raw and not is_token_revoked(raw):
                    # 重新签发为 FeClaw 兼容格式
                    result = {"sub": str(raw["sub"]), "user_id": raw["sub"]}
                    token = oauth_service.create_local_jwt(result)
            except Exception:
                result = None

        if result:
            safe_hostname = _safe_sync_hostname(host)
            safe_redirect = redirect if (
                redirect and redirect.startswith("/") and not redirect.startswith("//")
            ) else "/dashboard"
            if safe_hostname:
                redirect_url = f"https://{safe_hostname}{safe_redirect}"
            else:
                # 没有可信子域名信息 → 同源路径跳转（绝不跳外部 host）
                redirect_url = safe_redirect
            return RedirectResponse(url=f"{redirect_url}#token={token}", status_code=302)

    # Cookie 无效或不存在，重定向到根域名登录页
    return RedirectResponse(url=f"/login?redirect_to={redirect}", status_code=302)


# ==================== API 路由 ====================

class TOTPVerifyRequest(BaseModel):
    agent_hash: str
    code: str


class TOTPVerifyResponse(BaseModel):
    token: str
    agent_hash: str
    user_id: int
    expires_at: str


class AgentInfoResponse(BaseModel):
    hash: str
    name: str
    user_id: int
    status: str
    created_at: str
    initialized_at: Optional[str]
    channels: list
    totp_secret: Optional[str] = None
    totp_qr_data_url: str = ""


class FileInfo(BaseModel):
    name: str
    path: str
    size: int
    type: str
    updated_at: str
    # S6（§5.2）：展示值由服务端算，前端不再 formatSize / formatTime。
    size_text: str = ""
    created_at_text: str = ""
    # 存储层只暴露单一 mtime（COS LastModified / os.stat().st_mtime），
    # 故 created_at_text 与 updated_at_text 同源；两个名字分别对齐「条目时间
    # 字段叫 updated_at」与 §5.2 的 created_at_text 契约。
    updated_at_text: str = ""


class FileListResponse(BaseModel):
    path: str
    files: list
    # S6（§3.14）：后端身份与能力由服务端声明，前端不再用 STS 是否 200 猜。
    storage_backend: str = ""
    capabilities: dict = Field(default_factory=dict)


# ── S6（§3.14 / §5.2）：文件列表展示值的唯一权威来源 ────────────────────────
# 固定 +08:00 而不用 zoneinfo：生产 Linux 有 tzdata，Windows/精简镜像没有；
# 中国无夏令时，固定偏移与 Asia/Shanghai 等价且不引入运行时依赖。
_CST = timezone(timedelta(hours=8))


def _format_size_text(size) -> str:
    """与旧前端 ``formatSize`` 同口径：0 → ``-``，其余 1 位小数的 B/KB/MB/GB。"""
    try:
        value = int(size or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return "-"
    for unit, factor in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if value >= factor:
            text = f"{value / factor:.1f}".rstrip("0").rstrip(".")
            return f"{text} {unit}"
    return f"{value} B"


def _format_display_time(raw, backend: str = "cos") -> str:
    """把存储层时间戳格式化为「本地时间 (UTC+08:00)」；无法解析时原样返回。

    含时区是契约的一部分（§5.2）：同一时刻在服务端只产出一个可显示文本，
    浏览器不再各自 ``new Date(...)`` 成本地时区字符串。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        # 2026-12-06：LocalStorage 已改为返回真实 UTC（`datetime.fromtimestamp(ts, tz=utc)`，
        # 见 services/local_storage.py），与 COS 的 ISO8601+Z 口径一致；
        # 原先按「本地墙钟」特判 local 的分支已无必要，且会造成两个后端不一致。
        # 统一按 UTC 解析再转 +08:00。
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        moment = datetime.fromisoformat(iso)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(_CST).strftime("%Y-%m-%d %H:%M:%S") + " (UTC+08:00)"
    except (TypeError, ValueError):
        return text


def _make_file_info(*, name: str, path: str, size, type: str, updated_at: str,
                    backend: str = "cos") -> FileInfo:
    """构造条目：旧字段逐字保留，另附服务端格式化文本。"""
    when = _format_display_time(updated_at, backend=backend)
    return FileInfo(
        name=name,
        path=path,
        size=size,
        type=type,
        updated_at=updated_at,
        size_text=_format_size_text(size),
        created_at_text=when,
        updated_at_text=when,
    )


def _storage_backend_name(storage) -> str:
    """后端身份取**实际承接本次请求的实例**，不是 settings.STORAGE_MODE 的推测。"""
    from services.local_storage import LocalStorage

    return "local" if isinstance(storage, LocalStorage) else "cos"


def _storage_capabilities(storage) -> dict:
    """能力开关按实例真实支持的方法声明（本地后端没有 STS / 预签名 URL）。"""
    return {
        "direct_upload": hasattr(storage, "generate_sts_credential"),
        "signed_url": hasattr(storage, "generate_presigned_put_url"),
        "server_proxy": hasattr(storage, "get_file_content"),
    }


class TOTPGenerateResponse(BaseModel):
    agent_hash: str
    expires_in: int
    login_url: str
    qr_data_url: str = ""


# Q19/C2: /api/totp/verify 限流（IP + agent_hash 双维度，防 6 位码在线爆破）
# FIX-A：限流下沉到 services/rate_limiter.py 单点（SlidingWindowLimiter），
# 所有调用方自动继承同一桶（T-1 已删除孪生端点 /api/workspace/totp/verify）。
# 下列 `_totp_verify_*` 别名仅为向后兼容（tests/test_q19_security.py 直接 import）。
from services.rate_limiter import totp_verify_limiter as _totp_verify_limiter

_totp_verify_attempts = _totp_verify_limiter._buckets
_TOTP_VERIFY_MAX = _totp_verify_limiter.max_attempts      # 每窗口最多尝试次数
_TOTP_VERIFY_WINDOW = _totp_verify_limiter.window_seconds  # 窗口 5 分钟


def _totp_verify_rate_limited(key: str) -> bool:
    return _totp_verify_limiter.is_limited(key)


@router.post("/api/totp/verify", response_model=TOTPVerifyResponse)
async def verify_totp(request: TOTPVerifyRequest, req: Request):
    """验证 TOTP 并签发 JWT（Q19/C2：加 IP+agent_hash 限流）

    Q20/H10：TOTP 登录成功后由服务端下发 HttpOnly 会话 cookie（此前靠前端
    `document.cookie` 写同名 cookie，令 HttpOnly 失效）。前端仍从响应体拿 token
    存 localStorage 用于 Authorization 头。

    T-2：cookie **名字必须与读侧对称** —— 读侧（`_get_token_from_request` /
    `utils.agent_access.extract_agent_token`）在子域下优先取
    `feclaw_jwt_totp_<host 中的 agent_hash>`。此前这里写的是 host-only
    `feclaw_jwt`：生产子域部署下它不覆盖主域，但单主机部署（本机/主域
    `/agent/<hash>/settings` 的「验证码测试」）会把全站会话 cookie 改写成
    Agent 作用域的 totp 令牌（e2e-5 实测）。因此只写 per-agent cookie：
    子域访问继续可用，且不再污染 `feclaw_jwt` 全局会话。
    """
    client_ip = req.client.host if req.client else "unknown"
    _totp_key = f"{client_ip}:{request.agent_hash}"
    if _totp_verify_rate_limited(_totp_key):
        # L-2：429 必须带 Retry-After（窗口剩余秒数），客户端才能正确退避。
        _retry_after = max(1, int(_totp_verify_limiter.retry_after_seconds(_totp_key)))
        raise HTTPException(
            status_code=429,
            detail="尝试次数过多，请稍后再试",
            headers={"Retry-After": str(_retry_after)},
        )
    result = TOTPService.verify_agent_totp(request.agent_hash, request.code)
    if not result:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=401, detail="Invalid or expired TOTP code")

    # 与 /api/user/login 相同的 secure 自动探测（FIX-F G7：HTTPS 请求永远 secure，
    # COOKIE_SECURE=false 只对非 HTTPS 生效，避免把生产 HTTPS 会话降级为明文传输）。
    _is_https = (
        str(req.url.scheme) == "https"
        or req.headers.get("x-forwarded-proto", "").lower() == "https"
    )
    _cookie_secure = getattr(settings, "COOKIE_SECURE", None)
    if _cookie_secure is not None:
        _is_secure = bool(_cookie_secure) or _is_https
    else:
        _is_secure = _is_https
    resp = JSONResponse(content=TOTPVerifyResponse(**result).model_dump())
    resp.set_cookie(
        key=f"feclaw_jwt_totp_{request.agent_hash}",
        value=result["token"],
        httponly=True,
        secure=_is_secure,
        max_age=86400 * 30,
        samesite="lax",
        path="/",
    )
    return resp


@router.post("/api/totp/generate", response_model=TOTPGenerateResponse)
async def generate_totp(
    request: TOTPVerifyRequest,
    user=Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """生成 Agent 的 TOTP 二维码 + 登录链接（Q19/C2：不再返回验证码）。

    Q19/C2 修复：
      1. 归属校验 —— 只有 agent owner 才能拿二维码/URI（否则 403）；
      2. 响应移除 `code` —— 验证码只能由 owner 从 authenticator 读取；
      3. 登录链接不再把 6 位码拼进 URL（?totp=）。
    """
    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == request.agent_hash).first()
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")
        if not agent_belongs_to_user(agent, user.id):
            raise HTTPException(status_code=403, detail="无权访问该 Agent")
        totp_secret = agent.totp_secret
    finally:
        db.close()

    from utils.qr import generate_qr_data_url
    totp_uri = f"otpauth://totp/FeClaw:{request.agent_hash}?secret={totp_secret}&issuer=FeClaw"
    login_url = (
        f"https://{request.agent_hash}.{settings.FECLAW_PUBLIC_URL}/login"
        if settings.FECLAW_SUBDOMAIN_ENABLED else "/login"
    )
    return TOTPGenerateResponse(
        agent_hash=request.agent_hash,
        expires_in=TOTPService.VALID_WINDOWS * TOTPService.INTERVAL,
        login_url=login_url,
        qr_data_url=generate_qr_data_url(totp_uri),
    )


@router.get("/api/agent/info", response_model=AgentInfoResponse)
async def get_agent_info_api(request: Request, agent_hash: str = Depends(get_authorized_agent_hash)):
    """获取 Agent 信息（JWT 鉴权）。

    FIX-A：改用 `get_authorized_agent_hash`（统一 403 单点）——
      - agent 不存在 与 不属于本人 ⇒ 同一 403，消除 404-vs-403 存在性 oracle；
      - session（owner）或 totp（仅限该 agent）都能访问自己那个 Agent 的公开信息；
      - totp 持有人**不**返回 totp_secret / 二维码（防越权续签验证码）。
    """
    info = get_agent_info(agent_hash)
    if not info:
        # get_authorized_agent_hash 已保证存在，此处防御性兜底（与「不存在」同 403）
        raise HTTPException(status_code=403, detail="无权访问该 Agent")

    # 只有 session（owner 级）才返回 TOTP secret / 二维码；totp 持有人拿不到
    token = extract_agent_token(request)
    if totp_scoped_agent_hash(token) is not None:
        info["totp_secret"] = None
    elif info.get("totp_secret"):
        from utils.qr import generate_qr_data_url
        totp_uri = f"otpauth://totp/FeClaw:{agent_hash}?secret={info['totp_secret']}&issuer=FeClaw"
        info["totp_qr_data_url"] = generate_qr_data_url(totp_uri)

    return AgentInfoResponse(**info)


def _vfs_path(agent_hash: str, path: str) -> str:
    """VFS 路径 → COS key（处理 /public/ 映射到公共空间）"""
    if path == "public" or path.startswith("public/"):
        return f"feclaw/public/{path[7:] if path.startswith('public/') else ''}"
    return f"feclaw/agents/{agent_hash}/{path}"


def _is_public_path(path: str) -> bool:
    """路径是否指向 /public 共享空间（与 VFS 侧 `_is_public_path` 同一语义，path 级）。"""
    return path == "public" or path.startswith("public/")


def _vfs_index_status_url(path: str) -> str:
    """索引终态的查询路径（复用现有 GET /api/file，不新增路由）。"""
    from urllib.parse import quote as _quote

    return f"/api/file?path={_quote(path or '', safe='')}"


async def _schedule_vfs_index(agent_hash: str, path: str) -> Optional[dict]:
    """写入可索引文本后触发后台向量索引（P0-2），并回传可观测的终态（I-3）。

    上传/写入接口原先直接 ``upload_file()`` / ``put_object()``，从不经过
    VfsIndexer，导致「文件能读回、但永远搜不到」。这里复用 VFS 侧同一套
    可索引判定，后台线程执行；失败不阻断写入。

    I-3：原先响应里只有 ``index.scheduled=true``，``indexed/skipped/error``
    只存在于进程内状态表，HTTP 侧不可见。现在：

    * 后台索引在 ``INDEX_SYNC_WAIT_SECONDS`` 预算内结束 ⇒ 直接返回
      ``status/ok/indexed/chunks/reason``（同步可得）；
    * 仍在跑 ⇒ ``status="running"`` + ``index_status_url``（现成的
      ``GET /api/file``，其响应带同一份索引终态），调用方可轮询。

    非可索引路径（图片/二进制/Agent 配置文件）返回 ``None``，不产生 index 字段。
    """
    import asyncio

    from services.vfs_indexer import (
        is_indexable_path,
        schedule_index,
        wait_for_index,
    )

    if not is_indexable_path(path):
        return None
    try:
        scheduled = schedule_index(agent_hash, path)
    except Exception as exc:  # noqa: BLE001 - 索引失败不能把写入变成 500
        logger.error(
            "[File] 触发向量索引失败 agent=%s path=%s: %s",
            agent_hash, path, exc, exc_info=True,
        )
        return {"scheduled": False, "status": "error", "error": str(exc)}

    try:
        budget = float(getattr(settings, "INDEX_SYNC_WAIT_SECONDS", 1.5))
    except (TypeError, ValueError):
        budget = 1.5

    final = None
    if budget > 0:
        # 轮询 wait_for_index 会 sleep：放线程里，别堵事件循环。
        final = await asyncio.to_thread(
            wait_for_index, agent_hash, path, budget
        )

    terminal = bool(final) and final.get("status") != "running"
    status = (final or {}).get("status") or "running"
    payload = {
        "scheduled": bool((scheduled or {}).get("scheduled", True)),
        "status": status,
        "ok": bool((final or {}).get("ok", False)) if terminal else False,
        "file_path": path,
        "index_status_url": _vfs_index_status_url(path),
    }
    if terminal:
        indexed = int(final.get("indexed") or 0)
        payload["chunks"] = int(final.get("chunks") or 0)
        payload["indexed"] = indexed
        reason = final.get("error") or ""
        if not reason and status == "indexed":
            reason = f"已建立向量索引（{indexed} 个分块）"
        payload["reason"] = reason
    else:
        payload["reason"] = "索引仍在后台执行，可轮询 index_status_url 查询终态"
    return payload


def _assert_writable_vfs_path(agent_hash: str, path: str) -> str:
    """FIX-B/N20：写型路径守卫 —— 所有能产生**写入**（PUT/DELETE/upload/签名 URL）的入口共用。

    拒绝：
      - 路径穿越（绝对路径 / `..`）→ 400
      - /public 共享空间（跨租户）→ 403
      - /config 只读目录（DB 承载，非 COS）→ 403
    并断言最终 COS key 落在**本人 agent 前缀**内，防任何路径映射逃逸。

    返回：校验通过的 COS key。
    """
    import os as _os
    if _os.path.isabs(path) or ".." in path:
        raise HTTPException(status_code=400, detail="Invalid path")
    if _is_public_path(path):
        raise HTTPException(status_code=403, detail="公共空间为只读，不允许写入")
    if path == "config" or path.startswith("config/"):
        raise HTTPException(status_code=403, detail="配置目录为只读，不允许写入")
    full_path = _vfs_path(agent_hash, path)
    if not full_path.startswith(f"feclaw/agents/{agent_hash}/"):
        raise HTTPException(status_code=403, detail="无权访问该路径")
    return full_path


def _list_config_keys(agent_hash: str) -> list:
    """列出 Agent 的配置 key（排除 permission=none）"""
    try:
        from models.database import AgentConfig, SessionLocal
        from sqlalchemy import or_
        db = SessionLocal()
        try:
            q = db.query(AgentConfig).filter(
                AgentConfig.permission != "none"
            ).filter(or_(
                AgentConfig.agent_hash == agent_hash,
                AgentConfig.agent_hash == None,
            ))
            keys = set()
            for c in q.all():
                k = c.key
                if k.startswith(f"agents/{agent_hash}/"):
                    k = k[len(f"agents/{agent_hash}/"):]
                keys.add(k)
            return sorted(keys)
        finally:
            db.close()
    except Exception as e:
        logger.error(f"[VFS] _list_config_keys error: {e}")
        return []


def _read_config_value(agent_hash: str, vpath: str) -> Optional[str]:
    """从数据库读取 Agent 配置值"""
    config_key = vpath
    if vpath.startswith("config/"):
        config_key = vpath[7:]
    # 尝试两种 DB key格式：
    # 1. agents/{hash}/{key}（新格式）
    # 2. {key}（旧格式/全局配置）
    candidates = [config_key, f"agents/{agent_hash}/{config_key}"] if "/" not in config_key else [config_key]
    try:
        from models.database import AgentConfig, SessionLocal
        from sqlalchemy import or_
        db = SessionLocal()
        try:
            for db_key in candidates:
                q = db.query(AgentConfig).filter(
                    AgentConfig.key == db_key,
                    AgentConfig.permission != "none"
                ).filter(or_(
                    AgentConfig.agent_hash == agent_hash,
                    AgentConfig.agent_hash == None,
                ))
                config = q.first()
                if config:
                    return config.value
            return None
        finally:
            db.close()
    except Exception as e:
        logger.error(f"[VFS] _read_config_value error: {e}")
        return None


@router.get("/api/files", response_model=FileListResponse)
async def list_files(request: Request, path: str = "", agent_hash: str = Depends(get_authorized_agent_hash)):
    """列出 VFS 文件（Q12：归属校验由 get_authorized_agent_hash 统一把关）"""
    # Q19/H14：拒绝绝对路径与 `..`（此前 list_files 缺这个校验，LocalStorage 下
    # `path=..` 会折叠出 agent 前缀、遍历其它租户的对象键名）
    import os as _os
    if _os.path.isabs(path) or ".." in path:
        raise HTTPException(status_code=400, detail="Invalid path")

    # S6：后端身份 / 能力 / 展示文本全部由服务端派生（前端只渲染）。
    storage = s()
    _backend = _storage_backend_name(storage)
    _capabilities = _storage_capabilities(storage)

    def _payload(listed_path: str, items: list) -> FileListResponse:
        return FileListResponse(
            path=listed_path,
            files=items,
            storage_backend=_backend,
            capabilities=_capabilities,
        )

    def _info(**kwargs) -> FileInfo:
        return _make_file_info(backend=_backend, **kwargs)

    # VFS 路径映射
    cos_prefix_base = f"feclaw/agents/{agent_hash}"
    public_prefix_base = "feclaw/public"

    # 根目录：合并 agent + public
    if not path:
        files = []

        # 1. Agent 目录下的子目录
        agent_prefix = f"{cos_prefix_base}/"
        objects = storage.list_objects(prefix=agent_prefix, max_keys=1000) or []
        seen = set()
        for obj in objects:
            key = obj.get('Key', '')
            rel = key[len(agent_prefix):]
            if not rel:
                continue
            if rel == '.directory' or rel.startswith('.'):
                continue
            if '/' in rel:
                d = rel.split('/')[0]
                if d and d not in seen and not d.startswith('.'):
                    seen.add(d)
                    files.append(_info(name=d, path=d, size=0, type="dir", updated_at=""))
            else:
                if rel not in seen and not rel.startswith('.'):
                    seen.add(rel)
                    files.append(_info(name=rel, path=rel, size=obj.get('Size', 0), type="file",
                        updated_at=obj.get('LastModified', '').split('.')[0] if obj.get('LastModified') else ""))

        # 2. 检查 /public/ 是否存在（全局公共空间）
        public_objects = storage.list_objects(prefix=f"{public_prefix_base}/", max_keys=1) or []
        if public_objects and 'public' not in seen:
            files.append(_info(name="public", path="public", size=0, type="dir", updated_at=""))

        # 3. 检查 /config/ 虚拟配置目录是否存在
        config_keys = _list_config_keys(agent_hash)
        if config_keys and 'config' not in seen:
            files.append(_info(name="config", path="config", size=0, type="dir", updated_at=""))

        files.sort(key=lambda x: (0 if x.type == "dir" else 1, x.name))
        return _payload("", files)

    # 非根目录：config 虚拟配置目录
    if path == "config" or path.startswith("config/"):
        keys = _list_config_keys(agent_hash)
        if not keys:
            return _payload(path, [])
        subpath = path[7:] if path.startswith("config/") else ""  # "agent/BOOTSTRAP.md"
        subprefix = f"{subpath}/" if subpath else ""
        cfiles = []
        seen = set()
        for k in keys:
            if subprefix and not k.startswith(subprefix):
                continue
            rel = k[len(subprefix):] if subprefix else k
            if not rel:
                continue
            # 有子路径的显示为目录
            if '/' in rel:
                d = rel.split('/')[0]
                if d and d not in seen:
                    seen.add(d)
                    cfiles.append(_info(name=d, path=f"config/{subpath}/{d}".replace("//", "/").strip("/"),
                        size=0, type="dir", updated_at=""))
            else:
                if rel not in seen:
                    seen.add(rel)
                    cfiles.append(_info(name=rel, path=f"config/{subpath}/{rel}".replace("//", "/").strip("/"),
                        size=0, type="file", updated_at=""))
        return _payload(path, cfiles)

    # 非根目录：public / agent
    is_public = path == "public" or path.startswith("public/")
    if is_public:
        subpath = path[7:] if path.startswith("public/") else ""
        prefix = f"{public_prefix_base}/{subpath}".rstrip("/") + "/"
    else:
        prefix = f"{cos_prefix_base}/{path}".rstrip("/") + "/"

    objects = storage.list_objects(prefix=prefix, max_keys=1000) or []
    files = []
    seen_names = set()

    for obj in objects:
        key = obj.get('Key', '')
        rel_path = key[len(prefix):]
        if not rel_path:
            continue
        rel_name = rel_path.rstrip('/')
        if rel_name == '.directory' or rel_name.startswith('.'):
            continue

        if '/' in rel_path:
            dir_name = rel_path.split('/')[0]
            if dir_name and dir_name not in seen_names and not dir_name.startswith('.'):
                seen_names.add(dir_name)
                files.append(_info(name=dir_name, path=f"{path}/{dir_name}".strip("/"),
                    size=0, type="dir", updated_at=""))
        else:
            if rel_path not in seen_names and not rel_path.startswith('.'):
                seen_names.add(rel_path)
                files.append(_info(name=rel_path, path=f"{path}/{rel_path}".strip("/"),
                    size=obj.get('Size', 0), type="file",
                    updated_at=obj.get('LastModified', '').split('.')[0] if obj.get('LastModified') else ""))

    return _payload(path, files)


# ==================== 文件操作 API ====================

from pydantic import BaseModel as PydanticModel


class FileContentResponse(PydanticModel):
    path: str
    content: str
    size: int
    binary: bool = False
    # I-3：索引终态的查询出口（原实现只有写入响应里的 scheduled=true）
    index: Optional[dict] = None


class FileUpdateRequest(PydanticModel):
    content: str


@router.get("/api/file", response_model=FileContentResponse)
async def get_file(path: str, request: Request, agent_hash: str = Depends(get_authorized_agent_hash)):
    """获取文件内容（Q12：归属校验由 get_authorized_agent_hash 统一把关）"""
    # Validate path (prevent path traversal)
    import os as _os
    if _os.path.isabs(path) or ".." in path:
        raise HTTPException(status_code=400, detail="Invalid path")

    # 处理 /config/ 虚拟配置目录
    if path == "config" or path.startswith("config/"):
        val = _read_config_value(agent_hash, path)
        if val is None:
            raise HTTPException(status_code=404, detail="Config not found")
        return FileContentResponse(path=path, content=val, size=len(val), binary=False)

    # 构建完整路径（agent 工作区路径）
    full_path = _vfs_path(agent_hash, path)

    # 读取文件内容
    content = s().get_file_content(full_path)
    if content is None:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=404, detail="File not found")

    # I-3：把同一份索引终态暴露给 GET /api/file（异步索引的唯一查询出口）
    index_status = None
    try:
        from services.vfs_indexer import get_index_status, is_indexable_path

        if is_indexable_path(path):
            index_status = get_index_status(agent_hash, path)
    except Exception:  # noqa: BLE001 - 索引状态查询失败不能影响读文件
        logger.debug("[File] 读取索引状态失败 agent=%s path=%s", agent_hash, path)

    # 检测是否为二进制文件
    import mimetypes
    mime_type, _ = mimetypes.guess_type(path)
    is_binary = mime_type and not mime_type.startswith("text/")

    if is_binary:
        # 二进制文件 → base64 编码返回
        encoded = base64.b64encode(content).decode('ascii')
        return FileContentResponse(
            path=path,
            content=encoded,
            size=len(content),
            binary=True,
            index=index_status,
        )

    return FileContentResponse(
        path=path,
        content=content.decode('utf-8') if isinstance(content, bytes) else content,
        size=len(content),
        index=index_status,
    )


@router.put("/api/file")
async def update_file(
    path: str,
    body: FileUpdateRequest,
    req: Request,
    agent_hash: str = Depends(get_authorized_agent_hash),
    _csrf: None = Depends(csrf_protect),
) -> dict:
    """更新文件内容（Q12：归属校验由 get_authorized_agent_hash 统一把关）"""
    # Validate path (prevent path traversal)
    import os as _os
    if _os.path.isabs(path) or ".." in path:
        raise HTTPException(status_code=400, detail="Invalid path")
    if _is_public_path(path):
        raise HTTPException(status_code=403, detail="公共空间为只读，不允许修改")

    # 处理 /config/ 虚拟配置目录写入
    if path == "config" or path.startswith("config/"):
        config_key = path[7:] if path.startswith("config/") else ""
        candidates = [config_key, f"agents/{agent_hash}/{config_key}"] if "/" not in config_key else [config_key]
        from models.database import AgentConfig, SessionLocal
        from sqlalchemy import or_
        db = SessionLocal()
        try:
            existing = None
            for db_key in candidates:
                q = db.query(AgentConfig).filter(
                    AgentConfig.key == db_key,
                    AgentConfig.permission != "none"
                ).filter(or_(
                    AgentConfig.agent_hash == agent_hash,
                    AgentConfig.agent_hash == None,
                ))
                existing = q.first()
                if existing:
                    break

            if not existing:
                raise HTTPException(status_code=400, detail=f"配置项 '{config_key}' 不存在，config 目录只支持修改已有配置项")

            existing.value = body.content
            existing.updated_at = __import__("datetime").datetime.utcnow()
            db.commit()

            # 同步 sr_enabled 到 AgentProfile.sr_enabled
            if config_key == "sr_enabled" and "/" not in config_key.rstrip("/"):
                from models.database import AgentProfile
                ap = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
                if ap:
                    val = body.content.lower() in ("true", "1", "yes")
                    if ap.sr_enabled != val:
                        ap.sr_enabled = val
                        db.commit()

            return {"status": "success", "path": path, "size": len(body.content)}
        except HTTPException:
            raise  # 400/404 等直接透传
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"写入配置失败: {e}")
        finally:
            db.close()

    # 构建完整路径（agent 工作区路径）
    full_path = _vfs_path(agent_hash, path)

    # 写入文件
    content_bytes = body.content.encode('utf-8')
    s().put_object(full_path, content_bytes)

    result = {"status": "success", "path": path, "size": len(content_bytes)}
    index_info = await _schedule_vfs_index(agent_hash, path)
    if index_info:
        result["index"] = index_info
    return result


@router.delete("/api/file")
async def delete_file(
    path: str,
    request: Request,
    agent_hash: str = Depends(get_authorized_agent_hash),
    _csrf: None = Depends(csrf_protect),
) -> dict:
    """删除文件（Q12：归属校验由 get_authorized_agent_hash 统一把关）"""
    # Validate path (prevent path traversal)
    import os as _os
    if _os.path.isabs(path) or ".." in path:
        raise HTTPException(status_code=400, detail="Invalid path")
    if _is_public_path(path):
        raise HTTPException(status_code=403, detail="公共空间为只读，不允许删除")
    if path == "config" or path.startswith("config/"):
        raise HTTPException(status_code=403, detail="配置目录为只读，不允许删除")
    # 构建完整路径
    full_path = _vfs_path(agent_hash, path)

    # 删除文件
    success = s().delete_file(full_path)
    if not success:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=404, detail="File not found")

    return {"status": "deleted", "path": path}


# ==================== 本地存储友好的 raw 文件流 ====================

from fastapi.responses import Response as FastAPIResponse


@router.get("/api/file/raw")
async def get_file_raw(
    path: str,
    request: Request,
    agent_hash: str = Depends(get_authorized_agent_hash),
):
    """直接流式返回文件原始字节（用于本地存储模式下的图片/视频/音频预览）。

    行为：
    - config/ 虚拟目录：返回 JSON 文本（与 /api/file?path=config/... 一致）
    - 其他路径：返回原始字节，带上 Content-Type

    Q12：归属校验由 get_authorized_agent_hash 统一把关。
    """
    import os as _os
    if _os.path.isabs(path) or ".." in path:
        raise HTTPException(status_code=400, detail="Invalid path")

    # config/ 走 DB
    if path == "config" or path.startswith("config/"):
        val = _read_config_value(agent_hash, path)
        if val is None:
            raise HTTPException(status_code=404, detail="Config not found")
        return FastAPIResponse(
            content=val.encode("utf-8"),
            media_type="text/plain; charset=utf-8",
        )

    full_path = _vfs_path(agent_hash, path)
    import mimetypes
    from urllib.parse import quote as _quote
    mime_type, _ = mimetypes.guess_type(path)
    _fname = os.path.basename(path)

    # Q21/M5：用户内容若以 text/html / image/svg+xml 在平台源内联渲染，即构成
    # 存储型 XSS（上传 .html/.svg 后用此接口在源上执行）。这里对主动内容强制
    # 下载（attachment + 降级 octet-stream），并统一加 nosniff 防 MIME 嗅探。
    _ACTIVE_MIMES = {"text/html", "image/svg+xml", "application/xhtml+xml",
                     "text/xml", "application/xml"}
    is_active_mime = (mime_type or "") in _ACTIVE_MIMES

    storage = s()
    # 浏览器 ↔ COS 直连：后端支持预签名时，302 到预签名 GET，不再把整份文件
    # 经后端中转（LocalStorage 无预签名能力 ⇒ 逐字走原流式返回）。
    #
    # 主动内容（html/svg/xml）不再单独中转：把 response-content-disposition=
    # attachment 与 response-content-type=application/octet-stream 签进预签名 URL
    # （response-* 参数会被 COS 写进响应头），效果同原字节分支的强制下载；
    # 若存储后端的预签名实现不支持 params，则退回原流式返回（绝不裸 302 内联）。
    if hasattr(storage, "generate_presigned_get_url") and hasattr(storage, "get_object_public_url"):
        sign_params = None
        can_presign = True
        if is_active_mime:
            try:
                import inspect as _inspect
                _params = _inspect.signature(storage.generate_presigned_get_url).parameters
            except (TypeError, ValueError):
                _params = {}
            if "params" in _params:
                sign_params = {
                    "response-content-disposition":
                        f"attachment; filename*=UTF-8''{_quote(_fname)}",
                    "response-content-type": "application/octet-stream",
                }
            else:
                # 不支持 response-* 参数的后端：主动内容绝不能裸 302 内联
                can_presign = False
        if can_presign:
            try:
                public_url = storage.get_object_public_url(full_path)
                if public_url:
                    signed_url = (
                        storage.generate_presigned_get_url(public_url, expired=3600,
                                                           params=sign_params)
                        if sign_params else
                        storage.generate_presigned_get_url(public_url, expired=3600)
                    )
                else:
                    signed_url = ""
            except Exception as exc:  # noqa: BLE001 - 签名失败必须回退流式返回，不 500
                logger.warning("[File] 预签名 GET 生成失败 path=%s: %s", path, exc)
                signed_url = ""
            # CosStorage 生成失败时返回原 public_url 兜底：与 public_url 相同说明
            # 并未真正签名，不能当作直连地址 302。
            if signed_url and signed_url != public_url:
                return RedirectResponse(
                    url=signed_url,
                    status_code=302,
                    headers={"Cache-Control": "private, max-age=300"},
                )

    content = storage.get_file_content(full_path)
    if content is None:
        raise HTTPException(status_code=404, detail="File not found")

    if is_active_mime:
        return FastAPIResponse(
            content=content,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{_quote(_fname)}",
                "X-Content-Type-Options": "nosniff",
            },
        )
    return FastAPIResponse(
        content=content,
        media_type=mime_type or "application/octet-stream",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"inline; filename*=UTF-8''{_quote(_fname)}",
        },
    )


# ==================== 签名 URL API ====================

class SignedUrlRequest(PydanticModel):
    path: str
    operation: str = "upload"  # "upload" | "download"
    expires: int = 3600  # 有效期（秒）

class SignedUrlResponse(PydanticModel):
    url: str
    path: str
    expires_at: str
    method: str  # "PUT" | "GET"

@router.post("/api/file/signed-url", response_model=SignedUrlResponse)
async def get_signed_url(
    body: SignedUrlRequest,
    req: Request,
    agent_hash: str = Depends(get_authorized_agent_hash),
    _csrf: None = Depends(csrf_protect),
):
    """
    生成签名 URL（前端直接操作 COS）

    Q12：agent hash 由 `get_authorized_agent_hash` 解析并校验归属后返回，
    签名 URL 只可能签发到**当前用户自己的** agent 前缀。

    Args:
        body: {path, operation, expires}
        req: FastAPI Request

    Returns:
        {url, path, expires_at, method}
    """
    # 安全检查：FIX-B/N20 —— 与 PUT/DELETE/upload 同一守卫：拒绝 /public 共享空间、
    # /config 只读目录，并断言最终 key 落在本人 agent 前缀内（此前只查 `..`，漏了
    # `public/…` → `feclaw/public/…` 的映射，可向共享空间签发写入型预签名 PUT）。
    full_path = _assert_writable_vfs_path(agent_hash, body.path)

    if body.operation == "upload":
        # 上传签名 URL（PUT）
        signed_url = s().generate_presigned_put_url(full_path, body.expires)
        method = "PUT"
    elif body.operation == "download":
        # 先检查文件是否存在
        if not s().file_exists(full_path):
            raise HTTPException(status_code=404, detail="文件不存在")
        # 下载签名 URL（GET）
        public_url = s().get_object_public_url(full_path)
        signed_url = s().generate_presigned_get_url(
            public_url,
            body.expires
        )
        method = "GET"
    else:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=400, detail="Invalid operation, must be 'upload' or 'download'")

    if not signed_url:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=500, detail="Failed to generate signed URL")

    # 计算过期时间
    from datetime import datetime, timedelta
    expires_at = (datetime.utcnow() + timedelta(seconds=body.expires)).strftime("%Y-%m-%dT%H:%M:%SZ")

    return SignedUrlResponse(
        url=signed_url,
        path=body.path,
        expires_at=expires_at,
        method=method
    )


class StsCredentialResponse(PydanticModel):
    credentials: dict
    bucket: str
    region: str
    prefix: str
    base_url: str

@router.get("/api/file/sts-credential", response_model=StsCredentialResponse)
async def get_sts_credential(request: Request, agent_hash: str = Depends(get_authorized_agent_hash), user: User = Depends(get_current_user)):
    """
    获取 STS 临时凭证（前端直接操作 COS）

    Q12：agent hash 由 `get_authorized_agent_hash` 解析并校验归属后返回，
    临时凭证只可能授权**当前用户自己的** agent 前缀。

    返回临时 SecretId、SecretKey、SessionToken
    前端可使用这些凭证直接操作 COS SDK
    """
    storage = s()
    # Q3：本地存储后端没有 STS 概念，直接对 LocalStorage 调 generate_sts_credential
    # 会抛 AttributeError → 裸 500（Q9 §5.4 traceback）。这里显式区分“该后端不支持”，
    # 返回 501（Not Implemented）；前端 initBackend() 只认 200+credentials，
    # 任何非 200 都会正确回退到本地模式。
    if not hasattr(storage, "generate_sts_credential"):
        raise HTTPException(
            status_code=501,
            detail="STS 临时凭证仅在 COS 存储模式下可用（当前为本地存储）",
        )

    # 使用 agent 工作区路径前缀
    agent_prefix = f"feclaw/agents/{agent_hash}/"
    result = storage.generate_sts_credential(str(user.id), prefix=agent_prefix)
    if not result:
        raise HTTPException(status_code=500, detail="Failed to generate STS credential")

    return StsCredentialResponse(**result)


# ==================== 页面路由（使用新 UI 模板）==================

# 主页 - 介绍页（新液态玻璃风格）
@router.get("/", response_class=HTMLResponse)
async def home(request: Request):
    """主页 - 根据域名返回不同页面"""
    host = _get_domain(request)
    logger.info(f"Home page request: host={host}")
    logger.debug(f"[DOMAIN_DEBUG] X-Forwarded-Host={request.headers.get('X-Forwarded-Host', 'N/A')}")

    # 判断是否为 Agent 子域名（如 5178.feclaw.chat）
    agent_hash = extract_hash_from_host(host)

    if agent_hash:
        # Agent 子域名：鉴权后返回 Agent 控制台
        user_id = await get_user_for_page(request)
        if not user_id:
            return _subdomain_login_redirect(request, f"/agent/{agent_hash}")
        # Q20/H2：子域名页面只验登录不验归属 —— 必须校验该子域对应的 agent 属于当前用户
        if not _verify_agent_ownership(agent_hash, user_id):
            return _forbidden_page(request)
        return templates.TemplateResponse(request, "agent_dashboard.html", {"request": request, "agent_hash": agent_hash, "feclaw_domain": settings.FECLAW_PUBLIC_URL})
    else:
        # 检查是否为无效子域名（非 4–8 位 hex 的子域名）→ 302 回主域名
        feclaw_domain = settings.FECLAW_PUBLIC_URL
        if feclaw_domain and host and host.endswith(f".{feclaw_domain}") and host != feclaw_domain:
            logger.info(f"Invalid subdomain detected: {host}, redirecting to {feclaw_domain}")
            return RedirectResponse(url=f"https://{feclaw_domain}", status_code=302)
        # 主域名：返回介绍页（带登录状态）
        user_id = await get_user_for_page(request)
        is_logged_in = user_id is not None
        return templates.TemplateResponse(request, "index.html", {"request": request, "is_logged_in": is_logged_in})


# 内联 SVG favicon：避免浏览器默认探测 /favicon.ico 404（纯装饰，无 HTML 引用）
_FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    b'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    b'<stop offset="0" stop-color="#667eea"/><stop offset="1" stop-color="#764ba2"/>'
    b'</linearGradient></defs>'
    b'<rect width="32" height="32" rx="7" fill="url(#g)"/>'
    b'<text x="16" y="22" font-family="Arial,sans-serif" font-size="18" font-weight="bold" fill="#fff" text-anchor="middle">F</text>'
    b'</svg>'
)


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """返回 favicon（Q5：消除 /favicon.ico 404）"""
    return FastAPIResponse(content=_FAVICON_SVG, media_type="image/svg+xml")


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """登录页面"""
    host = _get_domain(request)
    agent_hash = extract_hash_from_host(host)
    is_subdomain = bool(agent_hash)
    from services.oauth_service import oauth_service
    oauth_configured = oauth_service._oauth_configured
    oauth_enabled = oauth_configured and settings.OAUTH_ENABLED
    resp = templates.TemplateResponse(request, "login.html", {
        "request": request,
        "is_subdomain": is_subdomain,
        "agent_hash": agent_hash,
        "oauth_configured": oauth_configured,
        "oauth_enabled": oauth_enabled,
        "oauth_login_url": "/api/oauth/login",
        "oauth_provider_name": settings.OAUTH_PROVIDER_NAME,
        "oauth_register_url": settings.OAUTH_PROVIDER_URL + "/register",
        "totp_strict_ownership": settings.TOTP_STRICT_OWNERSHIP,
        "registration_mode": str(
            getattr(settings, "REGISTRATION_MODE", "invite") or "invite"
        ).strip().lower(),
        "operator_contact_email": str(
            getattr(settings, "OPERATOR_CONTACT_EMAIL", "") or ""
        ).strip(),
        "invite_code": (request.query_params.get("invite") or "").strip(),
    })
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@router.get("/initialize", response_class=HTMLResponse)
async def initialize_page(request: Request):
    """初始化页面（新 UI）"""
    return templates.TemplateResponse(request, "initialize.html", {"request": request})


@router.get("/setup", response_class=HTMLResponse)
@router.get("/setup/", response_class=HTMLResponse)
async def setup_page(
    request: Request,
    reset: str = Query("", alias="reset"),
    _admin: User = Depends(get_admin_user),
):
    """配置向导 / 已完成时的只读摘要页面（Q21/M2：正常模式要求管理员）。

    冷启动：setup_router 的路由生效（此路由在 cold-start 时不会注册）。
    正常启动：复用 setup_router 的渲染逻辑：
      - 已完成 → 渲染只读 summary
      - 未完成 / ?reset=1 → 渲染向导
    原实现匿名可看 summary（含管理员邮箱）并可用 ?reset=1 打开完整向导 ——
    现在统一要求 admin JWT（fail-closed）。
    """
    from sqlalchemy.orm import Session as _Session
    from models.database import get_db as _get_db
    db: _Session = next(_get_db())
    try:
        from routers.setup import _render_setup_view
        return _render_setup_view(request=request, db=db, token="", reset=reset)
    finally:
        db.close()


@router.get("/dashboard", response_class=HTMLResponse)
@router.get("/dashboard/", response_class=HTMLResponse)
async def dashboard_page(request: Request, agent: Optional[int] = Query(None)):
    """控制台页面（新 UI，需登录）"""
    # 兼容旧格式 /dashboard?agent=N → 302 到 /agent/{hash}
    if agent is not None:
        db = SessionLocal()
        try:
            agent_profile = db.query(AgentProfile).filter(AgentProfile.id == agent).first()
            if agent_profile:
                domain = settings.FECLAW_PUBLIC_URL
            if domain and settings.FECLAW_SUBDOMAIN_ENABLED:
                return RedirectResponse(url=f"https://{agent_profile.hash}.{domain}", status_code=302)
            return RedirectResponse(url=f"/agent/{agent_profile.hash}", status_code=302)
        finally:
            db.close()
    user_id = await get_user_for_page(request)
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    host = _get_domain(request)
    agent_hash = extract_hash_from_host(host)
    # 解析 is_admin（用于在导航栏显示「管理后台」入口）
    is_admin = False
    try:
        # get_current_user 用 Depends(get_db)，手动调用需要解析 db
        from utils.auth_dependencies import _extract_global_jwt, _decode_or_none, _user_id_from_payload
        from models.database import User, get_db as _get_db_factory
        token = _extract_global_jwt(request)
        payload = _decode_or_none(token) if token else None
        uid = _user_id_from_payload(payload) if payload else None
        if uid:
            db = next(_get_db_factory())
            try:
                u = db.query(User).filter(User.id == uid).first()
                is_admin = bool(u and getattr(u, "is_admin", False))
            finally:
                db.close()
    except Exception:
        is_admin = False
    if agent_hash:
        # Q20/H2：子域名页面只验登录不验归属 —— 必须校验该子域对应的 agent 属于当前用户
        if not _verify_agent_ownership(agent_hash, user_id):
            return _forbidden_page(request)
        return templates.TemplateResponse(
            request, "agent_dashboard.html",
            {"request": request, "agent_hash": agent_hash, "is_admin": is_admin, "feclaw_domain": settings.FECLAW_PUBLIC_URL},
        )
    return templates.TemplateResponse(
        request, "dashboard.html",
        {"request": request, "agent_hash": agent_hash, "is_admin": is_admin},
    )


@router.get("/files", response_class=HTMLResponse)
@router.get("/files/", response_class=HTMLResponse)
async def files_page(request: Request, path: str = ""):
    """文件管理页面 - 已迁移到 Agent 控制台"""
    from fastapi.responses import RedirectResponse, HTMLResponse
    from fastapi import Response as FastAPIResponse
    host = _get_domain(request)
    agent_hash = extract_hash_from_host(host)
    if agent_hash:
        user_id = await get_user_for_page(request)
        if not user_id:
            return _subdomain_login_redirect(request, f"/agent/{agent_hash}/files")
        # Q20/H2：子域名页面只验登录不验归属 —— 必须校验该子域对应的 agent 属于当前用户
        if not _verify_agent_ownership(agent_hash, user_id):
            return _forbidden_page(request)
        rendered = templates.TemplateResponse(request, "agent_files.html", {
            "request": request,
            "agent_hash": agent_hash,
        })
        # CDN 不要缓存动态页面
        rendered.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, proxy-revalidate, max-age=0"
        rendered.headers["Pragma"] = "no-cache"
        rendered.headers["Expires"] = "0"
        return rendered
    return RedirectResponse(url="/dashboard", status_code=302)


@router.get("/chat", response_class=HTMLResponse)
@router.get("/chat/", response_class=HTMLResponse)
async def chat_page(request: Request, agent: Optional[int] = Query(None)):
    """聊天页面 - 已迁移到 Agent 控制台"""
    from fastapi.responses import RedirectResponse
    # 兼容旧格式 /chat?agent=N → 302 到 /agent/{hash}/chat
    if agent is not None:
        db = SessionLocal()
        try:
            agent_profile = db.query(AgentProfile).filter(AgentProfile.id == agent).first()
            if agent_profile:
                return RedirectResponse(url=f"/agent/{agent_profile.hash}/chat", status_code=302)
        finally:
            db.close()
    host = _get_domain(request)
    agent_hash = extract_hash_from_host(host)
    if agent_hash:
        user_id = await get_user_for_page(request)
        if not user_id:
            return _subdomain_login_redirect(request, f"/agent/{agent_hash}/chat")
        # Q20/H2：子域名页面只验登录不验归属 —— 必须校验该子域对应的 agent 属于当前用户
        if not _verify_agent_ownership(agent_hash, user_id):
            return _forbidden_page(request)
        from services.web_channel_service import is_web_show_tool_calls_enabled
        return templates.TemplateResponse(request, "agent_chat.html", {
            "request": request,
            "agent_hash": agent_hash,
            "agent_name": _agent_page_name(agent_hash),
            "show_tool_calls": is_web_show_tool_calls_enabled(agent_hash),
            "feclaw_domain": settings.FECLAW_PUBLIC_URL,
        })
    return RedirectResponse(url="/dashboard", status_code=302)


@router.get("/settings", response_class=HTMLResponse)
@router.get("/settings/", response_class=HTMLResponse)
async def settings_page(request: Request):
    """设置页面（新 UI，需登录）"""
    host = _get_domain(request)
    agent_hash = extract_hash_from_host(host)
    user_id = await get_user_for_page(request)
    if not user_id:
        next_path = f"/agent/{agent_hash}/settings" if agent_hash else None
        return _subdomain_login_redirect(request, next_path)

    # 解析 is_admin（用于在导航栏显示「管理后台」入口）
    # Q20/H2 附带修复：原 `get_current_user_id(request)` 漏 await（协程恒为真），
    # 这里直接用上面已解析出的 user_id 查库。
    is_admin = False
    student_verification_enabled = bool(
        getattr(settings, "STUDENT_VERIFICATION_ENABLED", False)
    )
    cross_border_enabled = bool(
        getattr(settings, "LEGAL_ONBOARDING_ENABLED", False)
    )
    cross_border_consent_status = "unset"
    student_verified = False
    student_no = None
    student_verification_status = None
    try:
        from models.database import SessionLocal, User
        db = SessionLocal()
        try:
            u = db.query(User).filter(User.id == int(user_id)).first()
            is_admin = bool(u and getattr(u, "is_admin", False))
            if u is not None and cross_border_enabled:
                cb = getattr(u, "cross_border_consent", None)
                cross_border_consent_status = (
                    "unset" if cb is None else ("accepted" if bool(cb) else "declined")
                )
            if u is not None and student_verification_enabled:
                student_verified = bool(getattr(u, "student_verified", False))
                student_no = (
                    getattr(u, "student_no", None) if student_verified else None
                )
                from models.student_verification import StudentVerification
                sv = (
                    db.query(StudentVerification)
                    .filter(StudentVerification.user_id == int(user_id))
                    .order_by(StudentVerification.id.desc())
                    .first()
                )
                student_verification_status = sv.status if sv is not None else None
        finally:
            db.close()
    except Exception:
        student_verification_status = None

    if agent_hash:
        # Q20/H2：子域名页面只验登录不验归属 —— 必须校验该子域对应的 agent 属于当前用户
        if not _verify_agent_ownership(agent_hash, user_id):
            return _forbidden_page(request)
        return templates.TemplateResponse(request, "agent_settings_main.html", {"request": request, "agent_hash": agent_hash, "is_admin": is_admin, "feclaw_domain": settings.FECLAW_PUBLIC_URL})
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "request": request,
            "is_admin": is_admin,
            "student_verification_enabled": student_verification_enabled,
            "student_verified": student_verified,
            "student_no": student_no,
            "student_verification_status": student_verification_status,
            "cross_border_enabled": cross_border_enabled,
            "cross_border_consent_status": cross_border_consent_status,
            "overseas_models_text": format_overseas_model_names() if cross_border_enabled else "",
        },
    )


@router.get("/configure", response_class=HTMLResponse)
@router.get("/configure/", response_class=HTMLResponse)
async def configure_page(request: Request):
    """Agent 配置页面（子域名 {hash}.feclaw.chat/configure）

    Q5 补齐：此前 {hash}/configure 404（而 {hash}/settings 正常）。
    hash 从子域名解析，逻辑与 /agent/{agent_hash}/configure 对齐。
    """
    user_id = await get_user_for_page(request)
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    host = _get_domain(request)
    agent_hash = extract_hash_from_host(host)
    if not agent_hash:
        # 根域名没有独立的 /configure 页面，回控制台
        return RedirectResponse(url="/dashboard", status_code=302)
    if not _verify_agent_ownership(agent_hash, user_id):
        return _forbidden_page(request)
    # 有域名用子域名，无域名 fallback 到当前请求 host（与 /agent/{hash}/configure 一致）
    if settings.FECLAW_PUBLIC_URL and settings.FECLAW_SUBDOMAIN_ENABLED:
        agent_base_url = f"https://{agent_hash}.{settings.FECLAW_PUBLIC_URL}"
    else:
        request_host = request.headers.get("host", "localhost:8080")
        agent_base_url = f"http://{request_host}/agent/{agent_hash}"
    return templates.TemplateResponse(request, "agent_configure.html", {
        "request": request,
        "agent_hash": agent_hash,
        "feclaw_domain": settings.FECLAW_PUBLIC_URL,
        "subdomain_enabled": settings.FECLAW_SUBDOMAIN_ENABLED,
        "agent_base_url": agent_base_url,
    })


# ==================== Agent 路径 fallback 路由 ====================

def _verify_agent_ownership(agent_hash: str, user_id: str) -> bool:
    """验证 Agent 所有权（页面路由用）。

    Q12：委托给 `utils.agent_access.user_owns_agent` —— 单点判定的唯一实现，
    本函数只是保留旧签名给页面路由调用，不再自己写查询。
    """
    db = SessionLocal()
    try:
        return user_owns_agent(db, agent_hash, user_id)
    finally:
        db.close()


def _check_agent_configured(agent_hash: str) -> bool:
    """检查 Agent 是否已完成配置（P0-D4：与 GET /api/agent/{h}/config 同一判据）。

    旧实现只认 `agent.configured_at`，而读接口 `GET /api/agent/{h}/config` 认
    「VFS/DB 里有内容」⇒ 两套语义。结果是：配置页刚保存（或 Agent 已被
    `/api/agent/initialize` 初始化过、人格文件已在 VFS 里），读接口说
    `configured=true`，但页面闸门仍 302 回 /configure，用户被困在配置页。

    判据统一收敛到 `services.agent_init_service.agent_is_configured`：
    `configured_at` 快路径优先（零 I/O），未命中才探测「有没有内容」——VFS 的
    soul/identity/user 至少一个非空，或 AgentConfig 里的 persona 非空（与读接口
    `content_present` 完全同口径），仅存量 `configured_at IS NULL` 的 Agent 走这条
    慢路径。
    """
    from models.database import SessionLocal, AgentProfile
    from services.agent_init_service import agent_init_service, agent_is_configured

    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if agent is None:
            return False
        if agent_is_configured(agent):
            return True
        persona = agent_init_service._read_config_db(agent_hash, "persona", db=db) or ""
        if persona.strip():
            return True
        return agent_is_configured(agent, agent_init_service.has_persona_content(agent))
    finally:
        db.close()


def _agent_page_name(agent_hash: str) -> str:
    """页面标题用的 Agent 显示名（真实数据；不存在时回退 hash）。"""
    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if not agent:
            return f"Agent {agent_hash}"
        return (agent.name or "").strip() or f"Agent {agent.hash}"
    finally:
        db.close()


def _redirect_to_subdomain(agent_hash: str, path: str = "", query: str = "") -> RedirectResponse:
    """将根域名 agent 路径重定向到子域名

    有 FECLAW_PUBLIC_URL 配置时用子域名，否则返回 None（由调用方决定渲染逻辑）。
    query 透传原请求的查询串（如 ?session=<id>），不丢深链接。
    """
    domain = settings.FECLAW_PUBLIC_URL
    if domain:
        url = f"https://{agent_hash}.{domain}{path}"
        query = (query or "").lstrip("?")
        if query:
            url += "?" + query
        return RedirectResponse(url=url, status_code=302)
    return None  # 无域名时由调用方在根域名下渲染


@router.get("/agent/{agent_hash}", response_class=HTMLResponse)
async def agent_dashboard(agent_hash: str, request: Request):
    """Agent 控制台"""
    user_id = await get_user_for_page(request)
    if not user_id:
        return RedirectResponse(url=f"/login?redirect_to=/agent/{agent_hash}", status_code=302)
    if not _verify_agent_ownership(agent_hash, user_id):
        return _forbidden_page(request)
    if not _check_agent_configured(agent_hash):
        return RedirectResponse(url=f"/agent/{agent_hash}/configure?reason=unconfigured", status_code=302)
    # 有子域名则重定向，无则渲染主域名下的 Agent 页面
    sub = _redirect_to_subdomain(agent_hash)
    if sub:
        return sub
    return templates.TemplateResponse(request, "agent_dashboard.html", {"request": request, "agent_hash": agent_hash, "feclaw_domain": settings.FECLAW_PUBLIC_URL})


@router.get("/agent/{agent_hash}/chat", response_class=HTMLResponse)
async def agent_chat(agent_hash: str, request: Request):
    """Agent 聊天"""
    user_id = await get_user_for_page(request)
    if not user_id:
        return RedirectResponse(url=f"/login?redirect_to=/agent/{agent_hash}/chat", status_code=302)
    if not _verify_agent_ownership(agent_hash, user_id):
        return _forbidden_page(request)
    if not _check_agent_configured(agent_hash):
        return RedirectResponse(url=f"/agent/{agent_hash}/configure?reason=unconfigured", status_code=302)
    sub = _redirect_to_subdomain(agent_hash, "/chat", str(getattr(request.url, "query", "") or ""))
    if sub:
        return sub
    from services.web_channel_service import is_web_show_tool_calls_enabled
    return templates.TemplateResponse(request, "agent_chat.html", {
        "request": request,
        "agent_hash": agent_hash,
        "agent_name": _agent_page_name(agent_hash),
        "show_tool_calls": is_web_show_tool_calls_enabled(agent_hash),
        "feclaw_domain": settings.FECLAW_PUBLIC_URL,
    })


@router.get("/agent/{agent_hash}/files", response_class=HTMLResponse)
async def agent_files(agent_hash: str, request: Request):
    """Agent 文件管理"""
    user_id = await get_user_for_page(request)
    if not user_id:
        return RedirectResponse(url=f"/login?redirect_to=/agent/{agent_hash}/files", status_code=302)
    if not _verify_agent_ownership(agent_hash, user_id):
        return _forbidden_page(request)
    if not _check_agent_configured(agent_hash):
        return RedirectResponse(url=f"/agent/{agent_hash}/configure?reason=unconfigured", status_code=302)
    sub = _redirect_to_subdomain(agent_hash, "/files")
    if sub:
        return sub
    return templates.TemplateResponse(request, "agent_files.html", {"request": request, "agent_hash": agent_hash})


@router.get("/agent/{agent_hash}/settings", response_class=HTMLResponse)
async def agent_settings(agent_hash: str, request: Request):
    """Agent 设置页（有 FECLAW_PUBLIC_URL 时跳子域，否则根路径直接渲染）。

    C-1：这里原先直接 ``return _redirect_to_subdomain(...)``，没有域名时该函数
    返回 ``None``，FastAPI 于是给出 **200 空 body**（真实浏览器白屏）。
    与 ``agent_chat`` / ``agent_files`` 保持一致：只在拿到重定向时才返回，
    否则在根路径下渲染同一份模板。
    """
    user_id = await get_user_for_page(request)
    if not user_id:
        return _subdomain_login_redirect(request, f"/agent/{agent_hash}/settings")
    if not _verify_agent_ownership(agent_hash, user_id):
        return _forbidden_page(request)
    if not _check_agent_configured(agent_hash):
        return RedirectResponse(url=f"/agent/{agent_hash}/configure?reason=unconfigured", status_code=302)
    sub = _redirect_to_subdomain(agent_hash, "/settings")
    if sub:
        return sub
    return templates.TemplateResponse(
        request,
        "agent_settings_main.html",
        {"request": request, "agent_hash": agent_hash, "feclaw_domain": settings.FECLAW_PUBLIC_URL},
    )


@router.get("/agent/{agent_hash}/configure", response_class=HTMLResponse)
async def agent_configure(agent_hash: str, request: Request):
    """Agent 配置页面（新建后配置人格与指令）"""
    user_id = await get_user_for_page(request)
    if not user_id:
        return RedirectResponse(url=f"/login?redirect_to=/agent/{agent_hash}/configure", status_code=302)
    if not _verify_agent_ownership(agent_hash, user_id):
        return _forbidden_page(request)
    from urllib.parse import urlparse
    # 有域名用子域名，无域名 fallback 到当前请求 host
    if settings.FECLAW_PUBLIC_URL and settings.FECLAW_SUBDOMAIN_ENABLED:
        agent_base_url = f"https://{agent_hash}.{settings.FECLAW_PUBLIC_URL}"
    else:
        # 从请求中提取 host（兼容 IP:port 和域名）
        host = request.headers.get("host", "localhost:8080")
        agent_base_url = f"http://{host}/agent/{agent_hash}"
    return templates.TemplateResponse(request, "agent_configure.html", {
        "request": request,
        "agent_hash": agent_hash,
        "feclaw_domain": settings.FECLAW_PUBLIC_URL,
        "subdomain_enabled": settings.FECLAW_SUBDOMAIN_ENABLED,
        "agent_base_url": agent_base_url,
    })


# ==================== Agent 初始化 API ====================

class InitializeRequest(BaseModel):
    persona: str
    name: Optional[str] = ""
    description: Optional[str] = ""


@router.get("/api/agent/status")
async def get_agent_status_api(request: Request, user: User = Depends(get_current_user)) -> dict:
    """获取 Agent 状态（JWT 鉴权）"""
    agent_hash = extract_hash_from_host(_get_domain(request))
    if not agent_hash:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=400, detail="Invalid agent hash")

    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")

        if not agent_belongs_to_user(agent, user.id):
            raise HTTPException(status_code=403, detail="无权访问")

        from services.agent_init_service import agent_init_service
        status = agent_init_service.get_agent_status(agent)

        # 统计用户维度的数据
        agent_count = db.query(func.count(AgentProfile.id)).filter(
            AgentProfile.user_id == agent.user_id
        ).scalar() or 0

        session_count = db.query(func.count(ConversationSession.id)).filter(
            ConversationSession.user_id == agent.user_id,
            ConversationSession.is_archived == False
        ).scalar() or 0

        total_tokens = db.query(func.sum(ConversationSession.token_count)).filter(
            ConversationSession.user_id == agent.user_id
        ).scalar() or 0

        return {
            "agent_hash": agent_hash,
            "name": agent.name,
            "description": agent.description,
            "status": agent.status,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None,
            "profile_files": status.get("profile_files", {}),
            "vfs_directories": status.get("vfs_directories", []),
            "conversations": session_count,
            "tokens": f"{total_tokens:,}",
            "agents": agent_count,
            "storage": "N/A",
        }
    finally:
        db.close()


@router.post("/api/agent/initialize")
async def initialize_agent_api(
    request: Request,
    body: InitializeRequest,
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
) -> dict:
    """初始化 Agent（JWT 鉴权）"""
    agent_hash = extract_hash_from_host(_get_domain(request))
    if not agent_hash:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=400, detail="Invalid agent hash")

    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")

        if not agent_belongs_to_user(agent, user.id):
            raise HTTPException(status_code=403, detail="无权访问")

        if agent.status == "initialized":
            # Q25: 已初始化的 Agent 也允许改名/改描述
            # （原来直接 400 ⇒ 设置页「保存」对已初始化 Agent 永远失败）
            changed = False
            if body.name and body.name != agent.name:
                agent.name = body.name
                changed = True
            if body.description and body.description != agent.description:
                agent.description = body.description
                changed = True
            if changed:
                db.commit()
            return {"status": "success", "message": f"Agent {agent_hash} updated",
                    "result": {"updated": changed}}

        from services.agent_init_service import agent_init_service

        # T03a：重命名不再走 initialize（避免用“初始化”顺手改显示名/人格）。
        # 只允许在此写描述这类初始化资料；显示名请用
        # `PATCH /api/user/agents/{hash}/settings {"alias": ...}`。
        if body.description:
            agent.description = body.description

        # 初始化 Agent（创建 persona、tools.json、config.json、VFS 目录）
        result = agent_init_service.initialize_agent(
            db=db,
            agent=agent,
            persona=body.persona
        )

        return {
            "status": "success",
            "message": f"Agent {agent_hash} initialized successfully",
            "result": result
        }
    finally:
        db.close()


# ==================== 配置管理 API ====================

def _settings_revision(global_cfg, web_cfg, wechat_cfg, sr_enabled) -> str:
    """S4：全局/渠道配置 + sr_enabled 的稳定 revision（乐观并发用）。"""
    import hashlib
    import json as _json

    parts = {
        "global": getattr(global_cfg, "revision", ""),
        "web": getattr(web_cfg, "revision", ""),
        "wechat": getattr(wechat_cfg, "revision", ""),
        "sr_enabled": bool(sr_enabled),
    }
    blob = _json.dumps(parts, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


@router.get("/api/settings")
async def get_settings_api(request: Request, user: User = Depends(get_current_user)) -> dict:
    """获取所有配置（JWT 鉴权）。

    S4 契约（FRONTEND-CONTRACT §3.7 / §5.1）：旧字段 ``global/web/wechat/sr_enabled``
    全部保留；新增 ``ok`` / ``source`` / ``revision``。读取失败时**不再**返回一份
    「带默认值的假配置」：``ok:false`` + ``source:"error"`` + ``error_code``，
    ``global/web/wechat`` 为 ``null``（不知道 ≠ 默认值）。
    """
    agent_hash = extract_hash_from_host(_get_domain(request))
    if not agent_hash:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=400, detail="Invalid agent hash")

    # 验证用户所有权
    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")
        if not agent_belongs_to_user(agent, user.id):
            raise HTTPException(status_code=403, detail="无权访问")
        _sr_enabled = agent.sr_enabled
    finally:
        db.close()

    from services.agent_tools_service import AgentToolsService
    service = AgentToolsService(agent_hash)

    try:
        # 获取全局配置
        global_config = service.get_effective_config()

        # 获取 Web 渠道配置
        web_config = service.get_effective_config("web")

        # 获取微信渠道配置
        wechat_config = service.get_effective_config("wechat")
    except Exception as exc:
        # get_effective_config 失败时抛 ConfigReadError（不再回落默认值）；
        # 这里必须把它表达出来，而不是 200 + 一份看似正常的默认配置。
        # 响应体只给固定文案（异常原文可能含 DSN / 口令，只进服务端日志）。
        logger.error("[settings] 读取配置失败 agent=%s: %s", agent_hash, exc)
        return {
            "global": None,
            "web": None,
            "wechat": None,
            "sr_enabled": _sr_enabled,
            "ok": False,
            "source": "error",
            "revision": None,
            "error_code": getattr(exc, "error_code", "config_read_error"),
            "message": "配置读取失败：服务端存储不可用（详见服务端日志）",
        }

    source = "default" if all(
        getattr(cfg, "source", "default") == "default"
        for cfg in (global_config, web_config, wechat_config)
    ) else "db"

    return {
        "global": dict(global_config),
        "web": dict(web_config),
        "wechat": dict(wechat_config),
        "sr_enabled": _sr_enabled,
        "ok": True,
        "source": source,
        "revision": _settings_revision(
            global_config, web_config, wechat_config, _sr_enabled
        ),
        "error_code": None,
        "message": "",
    }



class SettingsUpdateRequest(BaseModel):
    key: str
    value: str
    channel: Optional[str] = None  # None 表示全局配置


@router.put("/api/settings")
async def update_settings_api(
    request: Request,
    body: SettingsUpdateRequest,
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
) -> dict:
    """更新配置（JWT 鉴权）"""
    agent_hash = extract_hash_from_host(_get_domain(request))
    if not agent_hash:
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=400, detail="Invalid agent hash")

    # 验证用户所有权
    db = SessionLocal()
    try:
        agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")
        if not agent_belongs_to_user(agent, user.id):
            raise HTTPException(status_code=403, detail="无权访问")

        # sr_enabled 是 AgentProfile 字段，直接更新
        if body.key == "sr_enabled":
            val = (body.value or "").lower() in ("true", "1", "yes")
            agent.sr_enabled = val
            # 同步到 AgentConfig（VFS 配置编辑器也读这个）
            from models.database import AgentConfig
            existing = db.query(AgentConfig).filter(
                AgentConfig.key == f"agents/{agent_hash}/sr_enabled",
                AgentConfig.permission != "none"
            ).first()
            if existing:
                existing.value = body.value
                existing.updated_at = __import__("datetime").datetime.utcnow()
            db.commit()
            return {"status": "success", "message": f"sr_enabled set to {val}"}
    finally:
        db.close()

    from services.agent_tools_service import AgentToolsService
    service = AgentToolsService(agent_hash)

    result = service.set_config(body.key, body.value, body.channel)

    if result.startswith("Error"):
        pass  # HTTPException already imported at module level
        raise HTTPException(status_code=400, detail=result)

    return {"status": "success", "message": result}


@router.get("/filemanager", include_in_schema=False)
@router.get("/filemanager/", include_in_schema=False)
async def filemanager_page(request: Request):
    """Serve filemanager SPA for agent VFS"""
    import os as _os
    html_path = _os.path.join(_os.path.dirname(__file__), "..", "app", "public", "filemanager", "index.html")
    with open(html_path, encoding="utf-8") as f:
        return HTMLResponse(content=f.read())


@router.post("/api/file/upload")
async def upload_file_vfs(
    path: str,
    request: Request,
    file: UploadFile = File(...),
    agent_hash: str = Depends(get_authorized_agent_hash),
    _csrf: None = Depends(csrf_protect),
):
    """Upload file to agent VFS（Q12：归属校验由 get_authorized_agent_hash 统一把关）"""
    import os as _os
    if _os.path.isabs(path) or ".." in path:
        raise HTTPException(status_code=400, detail="Invalid path")
    if _is_public_path(path):
        raise HTTPException(status_code=403, detail="公共空间为只读，不允许上传")
    if path == "config" or path.startswith("config/"):
        raise HTTPException(status_code=403, detail="配置目录为只读，不允许上传")
    # Q21/M6：原实现 `await file.read()` 无尺寸上限 —— 多 GB multipart 可撑爆单
    # worker 内存。改为分块读取 + 上限校验（默认 MAX_UPLOAD_SIZE=50MB）。
    max_size = int(getattr(settings, "MAX_UPLOAD_SIZE", 50 * 1024 * 1024))
    chunks = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_size:
            raise HTTPException(status_code=413, detail=f"文件超过大小限制（{max_size} 字节）")
        chunks.append(chunk)
    content = b"".join(chunks)
    full_path = _vfs_path(agent_hash, path)
    s().upload_file(content, full_path)
    result = {"status": "success", "path": path, "size": len(content)}
    index_info = await _schedule_vfs_index(agent_hash, path)
    if index_info:
        result["index"] = index_info
    return result


class FinalizeUploadRequest(PydanticModel):
    model_config = ConfigDict(extra="forbid")

    path: str


@router.post("/api/file/finalize-upload")
async def finalize_upload(
    body: FinalizeUploadRequest,
    request: Request,
    agent_hash: str = Depends(get_authorized_agent_hash),
    _csrf: None = Depends(csrf_protect),
):
    """直传 COS 完成后的收尾端点：确认对象已落盘并触发向量索引。

    前端用 ``/api/file/signed-url`` 拿预签名 PUT 直传 COS 后调用本接口；
    本接口不重新上传、不改内容，只做路径校验 + 存在性检查 + 索引。
    """
    if not body.path or body.path.endswith("/"):
        raise HTTPException(status_code=400, detail="Invalid path")
    full_path = _assert_writable_vfs_path(agent_hash, body.path)
    if not s().file_exists(full_path):
        raise HTTPException(status_code=404, detail="File not found")
    result = {"status": "success", "path": body.path}
    index_info = await _schedule_vfs_index(agent_hash, body.path)
    if index_info:
        result["index"] = index_info
    return result
