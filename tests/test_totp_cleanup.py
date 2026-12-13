"""T-1 / T-2 / T-3 回归测试：TOTP 去重与 cookie 读写对称。

背景（与本文件一一对应）：
  T-1  `routers/workspace.py` 的 `POST /api/workspace/totp/generate` 调用了不存在
       的 `totp_service.generate(...)`（只有 `generate_for_agent`）⇒ HTTP 500；
       `POST /api/workspace/totp/verify` 把 `user_id` 传给
       `verify_agent_totp(agent_hash, ...)`，语义错。二者与
       `routers/feclaw_domain.py` 的 `/api/totp/{generate,verify}` 重复 ⇒ 删除。
       删除后请求不再命中任何 POST 路由；因静态站 catch-all（`GET /{file_path:path}`）
       会给出 **405**（不是 404），这里按实测行为断言，并额外断言路由表里没有该 POST 路由。
  T-2  `/api/totp/verify` 此前写 host-only `feclaw_jwt`，读侧却优先读
       `feclaw_jwt_totp_<agent_hash>`。现在只写 per-agent cookie，并验证子域
       后续请求真的能凭该 cookie 通过（读写对称）。
  T-3  `templates/agent_settings_main.html` 的「分享此 Agent」不再隶属 TOTP section。

先红证据（修复前运行本文件）：
  * `test_workspace_totp_generate_endpoint_is_removed` → 500（不是 405）；
  * `test_totp_verify_sets_agent_scoped_cookie_and_grants_subdomain_access`
    → Set-Cookie 里是 `feclaw_jwt`，没有 `feclaw_jwt_totp_<hash>`。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import main
from models.agent_profile import AgentProfile
from models.database import User
from services.rate_limiter import totp_verify_limiter
from services.totp_service import TOTPService
from utils.auth import create_jwt_token, get_current_user, hash_password

AGENT_HASH = "7a2b"
SUBDOMAIN_HOST = f"{AGENT_HASH}.feclaw.local"
# https：TOTP verify 的 cookie 在 HTTPS 下带 Secure，用 https base_url 才能让
# TestClient 的 cookie jar 存下并回传，避免测试因 scheme 差异假阴性。
BASE_URL = "https://testserver"
REPO_ROOT = Path(__file__).resolve().parents[1]

# 测试 app：空转 lifespan、不挂后台任务、不暴露 docs（与 test_explicit_layers 一致）。
# 必须显式注入 runtime：RuntimeContextMiddleware 会在请求上下文里 set_runtime，
# 让路由里的模块级 SessionLocal 委托到临时 SQLite（ContextVar 不跨线程继承）。
_BASELINE = dict(
    expose_docs=False,
    desktop_enabled=False,
    start_background_tasks=False,
)


# ── 工具 ────────────────────────────────────────────────────────────────

def _walk_routes(routes):
    """展开 FastAPI include_router 的嵌套结构，产出全部 APIRoute。"""
    for route in routes:
        nested = getattr(route, "original_router", None)
        if nested is not None:
            yield from _walk_routes(nested.routes)
            continue
        if hasattr(route, "routes"):
            yield from _walk_routes(route.routes)
            continue
        yield route


def _route_methods(route) -> set:
    return {m.upper() for m in (getattr(route, "methods", None) or set())}


def _seed_owner_and_agent(session_factory):
    """建一个 user + 一个属主 agent，返回 (user_id, totp_secret)。"""
    import pyotp

    db = session_factory()
    try:
        user = User(username="totp-cleanup", password_hash=hash_password("pw"),
                    salt=None, is_admin=False)
        db.add(user)
        db.commit()
        agent = AgentProfile(
            user_id=user.id,
            hash=AGENT_HASH,
            totp_secret=pyotp.random_base32(),
            name="totp-cleanup",
            status="pending",
        )
        db.add(agent)
        db.commit()
        return user.id, agent.totp_secret
    finally:
        db.close()


def _make_app(runtime):
    return main.create_app(mode="normal", runtime=runtime, **_BASELINE)


# ── T-1：重复端点已删除；主端点仍可用 ───────────────────────────────────

def test_workspace_totp_generate_endpoint_is_removed(monkeypatch):
    """`POST /api/workspace/totp/generate` 必须不再存在（修复前 500）。"""
    monkeypatch.setitem(
        main.app.dependency_overrides,
        get_current_user,
        lambda: SimpleNamespace(id=1, username="dead-endpoint-probe", is_admin=False),
    )

    client = TestClient(main.app, base_url=BASE_URL, raise_server_exceptions=False)
    resp = client.post(
        "/api/workspace/totp/generate",
        json={"user_id": AGENT_HASH, "code": "000000"},
        # Bearer 显式凭据 ⇒ 跳过 CSRF 双提交；只为让请求走到旧端点本体。
        headers={"Authorization": "Bearer dead-endpoint-probe"},
    )

    # 实测：静态站 catch-all（GET /{file_path:path}）让未知 POST 返回 405，而不是 404。
    assert resp.status_code == 405, (
        f"修复前此处是 500（totp_service.generate 不存在）；端点删掉后应为 405，"
        f"实际 {resp.status_code}: {resp.text[:200]}"
    )

    # 路由表层面确证：没有该路径的 POST 路由（不靠状态码间接推断）。
    leftovers = [
        (r.path, sorted(_route_methods(r)))
        for r in _walk_routes(main.app.routes)
        if getattr(r, "path", "") in (
            "/api/workspace/totp/generate",
            "/api/workspace/totp/verify",
        )
    ]
    assert leftovers == [], f"重复的 workspace TOTP 端点仍在路由表: {leftovers}"


def test_totp_generate_endpoint_still_available(isolated_runtime, app_db):
    """删除重复端点后，feclaw_domain 的 `/api/totp/generate`（子域二维码/登录链接）仍可用。"""
    user_id, _ = _seed_owner_and_agent(app_db)
    token = create_jwt_token({"sub": str(user_id)})
    client = TestClient(_make_app(isolated_runtime), base_url=BASE_URL,
                        raise_server_exceptions=False)

    resp = client.post(
        "/api/totp/generate",
        json={"agent_hash": AGENT_HASH, "code": ""},
        headers={"Authorization": f"Bearer {token}", "Host": SUBDOMAIN_HOST},
    )
    assert resp.status_code == 200, resp.text[:300]
    body = resp.json()
    assert body["agent_hash"] == AGENT_HASH
    assert body["login_url"]
    assert body["qr_data_url"].startswith("data:image/")


# ── T-2：cookie 读写对称（子域访问保持可用）─────────────────────────────

def test_totp_verify_sets_agent_scoped_cookie_and_grants_subdomain_access(
    isolated_runtime, app_db
):
    """`/api/totp/verify` 只写 `feclaw_jwt_totp_<hash>`，且该 cookie 能过子域鉴权。"""
    _, secret = _seed_owner_and_agent(app_db)
    totp_verify_limiter._buckets.clear()
    client = TestClient(_make_app(isolated_runtime), base_url=BASE_URL,
                        raise_server_exceptions=False)

    code = TOTPService.generate_code(secret)
    resp = client.post(
        "/api/totp/verify",
        json={"agent_hash": AGENT_HASH, "code": code},
        headers={"Host": SUBDOMAIN_HOST},
    )
    assert resp.status_code == 200, resp.text[:300]

    set_cookies = resp.headers.get_list("set-cookie")
    cookie_names = [c.split("=", 1)[0].strip() for c in set_cookies]
    assert f"feclaw_jwt_totp_{AGENT_HASH}" in cookie_names, (
        f"必须写 per-agent TOTP cookie（与读侧对称）；实际 Set-Cookie 名: {cookie_names}"
    )
    # 不得再写 host-only `feclaw_jwt`：单主机部署下它会覆盖全站会话（e2e-5）。
    assert "feclaw_jwt" not in cookie_names, (
        f"`feclaw_jwt` 被 TOTP 登录覆盖会污染全局会话；实际 Set-Cookie 名: {cookie_names}"
    )

    # 子域后续请求：只凭浏览器自动携带的 per-agent cookie 必须通过读写两侧。
    info = client.get(
        f"/api/agent/info?agent_hash={AGENT_HASH}",
        headers={"Host": SUBDOMAIN_HOST},
    )
    assert info.status_code == 200, (
        f"子域访问在 cookie 改名后必须仍可用；实际 {info.status_code}: {info.text[:200]}"
    )
    body = info.json()
    assert body["hash"] == AGENT_HASH
    # totp 作用域令牌不得续签发 TOTP secret / 二维码（既有安全契约）。
    assert body["totp_secret"] is None


# ── T-2（前端侧）：login.html 不依赖某个具体 cookie 名 ──────────────────

def test_login_totp_flow_does_not_depend_on_feclaw_jwt_cookie():
    """login.html 的 `verifyTOTP()` 只用同源 fetch + 服务端 HttpOnly cookie；
    它不读 `feclaw_jwt`/`document.cookie`/localStorage，因此改写 per-agent
    cookie 名不会让子域登录流程失效（这是 T-2 选择「只写 per-agent cookie」
    而不是「同时写 path 限定的 feclaw_jwt」的依据）。"""
    html = (REPO_ROOT / "templates" / "login.html").read_text(encoding="utf-8")
    assert "/api/totp/verify" in html
    assert "feclaw_jwt" not in html
    assert "document.cookie" not in html


# ── T-3：settings 页「分享」不再隶属 TOTP section ────────────────────────

def test_settings_share_section_is_separate_from_totp():
    """分享链接独立成 section，且在 TOTP 之前；JS 仍保留可用的入口函数。"""
    html = (REPO_ROOT / "templates" / "agent_settings_main.html").read_text(encoding="utf-8")

    share_marker = '<div class="section" id="section-share">'
    totp_marker = '<div class="section" id="section-totp">'
    sessions_marker = '<div class="section" id="section-sessions">'

    assert share_marker in html, "缺少独立的「分享」section"
    assert html.index(share_marker) < html.index(totp_marker), "「分享」应排在 TOTP section 之前"

    share_html = html[html.index(share_marker):html.index(totp_marker)]
    totp_html = html[html.index(totp_marker):html.index(sessions_marker)]

    assert 'id="shareLinkInput"' in share_html
    assert 'onclick="generateShareLink()"' in share_html
    assert 'id="genShareBtn"' in share_html
    # TOTP section 里不能再出现分享链接的 DOM / 触发按钮。
    assert "shareLinkInput" not in totp_html
    assert "generateShareLink" not in totp_html
    assert "</div>" in totp_html  # 结构完整（粗糙但能抓「截断」）

    # 导航（桌面 sidebar + 移动 select）都要能到达「分享」。
    assert 'data-section="share"' in html
    assert '<option value="share">' in html

    # 功能不删：JS 入口仍在，且仍调用保留的 /api/totp/generate。
    assert "function generateShareLink()" in html
    assert "function copyShareLink()" in html
    assert "/api/totp/generate" in html
