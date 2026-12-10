"""FIX-B 回归测试：Agent 作用域 TOTP 会话的**页面探测**端点（`GET /api/totp/me`）。

真机/测试实证（修复前）：
  * 生产子域 `*.feclaw.lizidaren.cn` 的 TOTP 登录只下发
    `feclaw_jwt_totp_<agent_hash>`（T-2），令牌 `typ=totp`（FIX-A，Agent 作用域）；
  * 子域页面能访问 `/api/agent/info`、`/api/chat/sessions`（200），
    但 `GET /api/oauth/me`（`routers/oauth.py`，`Depends(get_current_user)`）只认
    `typ=session` ⇒ **401**；
  * `static/js/auth.js` 的 `SESSION_PROBE_ENDPOINT = '/api/oauth/me'` 是页面级
    「是否登录」的**唯一**探测点（`Auth.checkAuthBeforeRender()`）⇒ 子域页面被判
    未登录 → SSO 中继回根域 `/login`，子域链接实际不可用。

修复原则（**不放宽 FIX-A 的隔离**）：
  * `utils/auth_dependencies.get_current_user` 语义一字不改：`typ=totp` 访问全局
    端点仍然 401/403。本文件**断言 `/api/oauth/me` 的 401 是设计意图**；
  * 新增 `GET /api/totp/me` 只回答「这是不是一个合法的 Agent 作用域 TOTP 会话」，
    返回受限信息 `{status, scope:"agent", agent_hash, user_id}`，**绝不**返回
    username / is_admin / 其它 agent；
  * 无令牌 / 签名坏 / 过期 / 已登出吊销（jwt_version 不符）/ typ=agent|refresh /
    agent 不存在或不属于该 user / 与子域 host 的 agent_hash 不一致 ⇒ 401；
  * session 令牌访问同一端点返回 `scope:"session"`（受限信息同口径），
    便于一个探测点回答两种作用域；前端仍**不**把 totp 令牌当全站 session。

先红证据（实现前运行本文件）：
  * `test_totp_token_is_401_on_oauth_me_but_200_on_probe` → `/api/totp/me` 路由
    尚不存在，静态站 catch-all（`GET /{file_path:path}`）返回 404/HTML，断言失败；
  * `test_probe_without_token_is_401` → 同样不是 401（404）。
"""
from __future__ import annotations

import re
from pathlib import Path

import jwt as pyjwt
import pyotp
from fastapi.testclient import TestClient

import main
from config import settings
from models.agent_profile import AgentProfile
from models.database import User
from services.rate_limiter import totp_verify_limiter
from services.totp_service import TOTPService
from utils.auth import bump_user_jwt_version, create_jwt_token, hash_password

AGENT_HASH = "7a2b"
OTHER_AGENT_HASH = "b9cd"
SUBDOMAIN_HOST = f"{AGENT_HASH}.feclaw.local"
OTHER_SUBDOMAIN_HOST = f"{OTHER_AGENT_HASH}.feclaw.local"
# https：`/api/totp/verify` 在 HTTPS 上下发 Secure cookie，用 https base_url 让
# TestClient 的 cookie jar 真的存下并回传（与 tests/test_totp_cleanup.py 同口径）。
BASE_URL = "https://testserver"
REPO_ROOT = Path(__file__).resolve().parents[1]

_BASELINE = dict(
    expose_docs=False,
    desktop_enabled=False,
    start_background_tasks=False,
)


# ── 工具 ─────────────────────────────────────────────────────────────────

def _client(runtime):
    return TestClient(
        main.create_app(mode="normal", runtime=runtime, **_BASELINE),
        base_url=BASE_URL,
        raise_server_exceptions=False,
    )


def _seed_owner_and_agent(session_factory, *, agent_hash=AGENT_HASH, username="totp-probe"):
    """建 user + 属主 agent，返回 (user_id, totp_secret)。"""
    db = session_factory()
    try:
        user = User(username=username, password_hash=hash_password("pw"), salt=None,
                    is_admin=True)
        db.add(user)
        db.commit()
        agent = AgentProfile(
            user_id=user.id,
            hash=agent_hash,
            totp_secret=pyotp.random_base32(),
            name="totp-probe",
            status="pending",
        )
        db.add(agent)
        db.commit()
        return user.id, agent.totp_secret
    finally:
        db.close()


def _totp_login(client, secret, *, agent_hash=AGENT_HASH, host=SUBDOMAIN_HOST):
    """走真实端点登录：签发 typ=totp 并下发 per-agent HttpOnly cookie。"""
    totp_verify_limiter._buckets.clear()
    return client.post(
        "/api/totp/verify",
        json={"agent_hash": agent_hash, "code": TOTPService.generate_code(secret)},
        headers={"Host": host},
    )


def _forge_totp(agent_hash: str, user_id: int, *, exp_delta_minutes: int = 60,
                typ: str = "totp", jwt_version=None) -> str:
    """用真实 JWT_SECRET 签一个可指定 exp/typ 的令牌（只用于负例）。"""
    from datetime import datetime, timedelta

    payload = {
        "user_id": user_id,
        "agent_hash": agent_hash,
        "auth_method": "totp" if typ == "totp" else "local",
        "typ": typ,
        "iat": datetime.utcnow(),
        "exp": datetime.utcnow() + timedelta(minutes=exp_delta_minutes),
    }
    if jwt_version is not None:
        payload["jwt_version"] = jwt_version
    return pyjwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


# ── 先红 → 转绿：核心验收 ────────────────────────────────────────────────

def test_totp_token_is_401_on_oauth_me_but_200_on_probe(isolated_runtime, app_db):
    """TOTP 令牌下 `/api/oauth/me` **按设计** 401，但新探测端点 200 且 scope=agent。"""
    user_id, secret = _seed_owner_and_agent(app_db)
    client = _client(isolated_runtime)

    login = _totp_login(client, secret)
    assert login.status_code == 200, login.text[:300]

    # ① 设计意图：oauth/me 只认 typ=session ⇒ TOTP 会话仍 401（不放宽全局权限）
    me = client.get("/api/oauth/me", headers={"Host": SUBDOMAIN_HOST})
    assert me.status_code == 401, (
        f"/api/oauth/me 必须继续拒绝 typ=totp（FIX-A 隔离）；实际 {me.status_code}: "
        f"{me.text[:200]}"
    )

    # ② 页面探测端点：识别「合法的 Agent 作用域 TOTP 会话」
    probe = client.get("/api/totp/me", headers={"Host": SUBDOMAIN_HOST})
    assert probe.status_code == 200, (
        f"子域 TOTP 页面探测必须 200；实际 {probe.status_code}: {probe.text[:300]}"
    )
    body = probe.json()
    # 逐字段相等 ⇒ 顺带证明**没有** username / is_admin / 其它 agent 泄漏
    assert body == {
        "status": "success",
        "scope": "agent",
        "agent_hash": AGENT_HASH,
        "user_id": user_id,
    }, body


def test_probe_without_token_is_401(isolated_runtime, app_db):
    """无令牌 ⇒ 401（不是 200/重定向），响应体也不含任何身份字段。"""
    _seed_owner_and_agent(app_db)
    client = _client(isolated_runtime)

    probe = client.get("/api/totp/me", headers={"Host": SUBDOMAIN_HOST})
    assert probe.status_code == 401, (
        f"没有 TOTP/session 令牌时必须 401；实际 {probe.status_code}: {probe.text[:200]}"
    )
    body = probe.json()
    for leak in ("username", "is_admin", "agent_hash", "user_id"):
        assert leak not in body, f"401 响应体不得包含 {leak}: {body}"


# ── session 作用域：同一端点回答 scope=session（不含 username/is_admin）────

def test_session_token_gets_scope_session_without_admin_fields(isolated_runtime, app_db):
    """session 用户访问探测端点：200 + scope=session，**不**返回 is_admin/username。

    选择「200 + scope=session」而非 401：该端点因此可以被前端当作统一探测点
    （401 回退链里同时覆盖两种作用域），且泄露面与 `/api/oauth/me` 相比更小
    —— 只给 user_id，`is_admin` 仍只由 `get_current_user` 的正式端点提供。
    """
    user_id, _ = _seed_owner_and_agent(app_db)
    token = create_jwt_token({"sub": str(user_id)})
    client = _client(isolated_runtime)

    probe = client.get(
        "/api/totp/me",
        headers={"Authorization": f"Bearer {token}", "Host": SUBDOMAIN_HOST},
    )
    assert probe.status_code == 200, probe.text[:300]
    assert probe.json() == {
        "status": "success",
        "scope": "session",
        "agent_hash": None,
        "user_id": user_id,
    }


# ── 负例：签名/过期/吊销/类型/归属/子域绑定 ───────────────────────────────

def test_probe_rejects_bad_signature_expired_and_revoked(isolated_runtime, app_db):
    """坏签名 / exp 过期 / 登出吊销（jwt_version 不符）一律 401。"""
    user_id, secret = _seed_owner_and_agent(app_db)
    client = _client(isolated_runtime)

    # 坏签名：把最后一段改掉（保留三段结构）
    good = _forge_totp(AGENT_HASH, user_id)
    head, body, sig = good.split(".")
    tampered = ".".join([head, body, sig[:-2] + ("AA" if sig[-2:] != "AA" else "BB")])
    assert client.get(
        "/api/totp/me",
        headers={"Authorization": f"Bearer {tampered}", "Host": SUBDOMAIN_HOST},
    ).status_code == 401

    # 过期
    expired = _forge_totp(AGENT_HASH, user_id, exp_delta_minutes=-1)
    assert client.get(
        "/api/totp/me",
        headers={"Authorization": f"Bearer {expired}", "Host": SUBDOMAIN_HOST},
    ).status_code == 401

    # 登出吊销：jwt_version +1 ⇒ 旧令牌失效
    login = _totp_login(client, secret)
    assert login.status_code == 200, login.text[:300]
    assert client.get("/api/totp/me", headers={"Host": SUBDOMAIN_HOST}).status_code == 200
    assert bump_user_jwt_version(user_id) is True
    revoked = client.get("/api/totp/me", headers={"Host": SUBDOMAIN_HOST})
    assert revoked.status_code == 401, (
        f"登出后旧 TOTP 会话必须失效；实际 {revoked.status_code}: {revoked.text[:200]}"
    )


def test_probe_rejects_non_totp_token_types(isolated_runtime, app_db):
    """`typ=agent` / `typ=refresh` 令牌不得被当成页面会话。"""
    user_id, _ = _seed_owner_and_agent(app_db)
    client = _client(isolated_runtime)

    for typ in ("agent", "refresh"):
        token = _forge_totp(AGENT_HASH, user_id, typ=typ)
        resp = client.get(
            "/api/totp/me",
            headers={"Authorization": f"Bearer {token}", "Host": SUBDOMAIN_HOST},
        )
        assert resp.status_code == 401, f"typ={typ} 必须 401，实际 {resp.status_code}"


def test_probe_rejects_unknown_or_foreign_agent(isolated_runtime, app_db):
    """令牌签名有效但 agent 不存在 / 不属于该 user ⇒ 401（不给失效作用域续命）。"""
    user_id, secret = _seed_owner_and_agent(app_db)
    client = _client(isolated_runtime)

    # 不存在的 agent（有效签名）；不带子域 host，直接走「agent 必须存在」这一支
    ghost = _forge_totp("9999", user_id)
    assert client.get(
        "/api/totp/me",
        headers={"Authorization": f"Bearer {ghost}"},
    ).status_code == 401

    # 真实 agent 但 user_id 是别人的（伪造场景）
    other_user_id = user_id + 1
    foreign = _forge_totp(AGENT_HASH, other_user_id)
    assert client.get(
        "/api/totp/me",
        headers={"Authorization": f"Bearer {foreign}", "Host": SUBDOMAIN_HOST},
    ).status_code == 401


def test_probe_binds_totp_scope_to_subdomain_agent(isolated_runtime, app_db):
    """子域 host 的 hash 与令牌 `agent_hash` 不一致 ⇒ 401（与 FIX-A 同一绑定规则）。"""
    user_id, _ = _seed_owner_and_agent(app_db)
    token = _forge_totp(AGENT_HASH, user_id)
    client = _client(isolated_runtime)

    same = client.get(
        "/api/totp/me",
        headers={"Authorization": f"Bearer {token}", "Host": SUBDOMAIN_HOST},
    )
    assert same.status_code == 200, same.text[:200]

    other = client.get(
        "/api/totp/me",
        headers={"Authorization": f"Bearer {token}", "Host": OTHER_SUBDOMAIN_HOST},
    )
    assert other.status_code == 401, (
        f"agent {AGENT_HASH} 的令牌不得在 {OTHER_SUBDOMAIN_HOST} 上被当成会话；"
        f"实际 {other.status_code}"
    )


# ── 路由注册 / 前端回退（静态契约）────────────────────────────────────────

def _walk_routes(routes):
    for route in routes:
        nested = getattr(route, "original_router", None)
        if nested is not None:
            yield from _walk_routes(nested.routes)
            continue
        if hasattr(route, "routes"):
            yield from _walk_routes(route.routes)
            continue
        yield route


def test_probe_route_registered_in_normal_plan(isolated_runtime):
    """新端点挂在 normal 路由表（且只挂 GET，`/api/oauth/me` 仍在）。"""
    app = main.create_app(mode="normal", runtime=isolated_runtime, **_BASELINE)
    table = [
        (getattr(r, "path", ""), {m.upper() for m in (getattr(r, "methods", None) or set())})
        for r in _walk_routes(app.routes)
    ]
    assert ("/api/totp/me", {"GET"}) in table
    assert ("/api/oauth/me", {"GET"}) in table


def test_auth_js_falls_back_to_agent_scope_probe():
    """auth.js：session 探测非 ok 时才回退探测新端点，且**不**把它当全站 session。"""
    text = (REPO_ROOT / "static" / "js" / "auth.js").read_text(encoding="utf-8")

    assert "AGENT_PROBE_ENDPOINT: '/api/totp/me'" in text, "缺少 Agent 作用域探测端点常量"
    assert "_hasAgentScopeSession" in text, "缺少 Agent 作用域探测实现"

    fallback = re.search(r"_hasAgentScopeSession\(\)\s*\{(.*?)\n  \},", text, re.S)
    assert fallback, "找不到 _hasAgentScopeSession 实现"
    body = fallback.group(1)
    # 只认受限作用域标记，不落任何用户资料（no username/is_admin/setUser）
    assert "scope" in body
    assert "is_admin" not in body
    assert "setUser" not in body

    probe_fn = re.search(r"async _hasCookieSession\(\)\s*\{(.*?)\n  \},", text, re.S)
    assert probe_fn, "找不到 _hasCookieSession 实现"
    probe_body = probe_fn.group(1)
    assert "_hasAgentScopeSession" in probe_body, "session 探测后必须回退到 Agent 作用域探测"
    # 回退必须发生在 session 探测「非 ok」之后（顺序敏感：先 session，后 agent）
    assert probe_body.index("SESSION_PROBE_ENDPOINT") < probe_body.index("_hasAgentScopeSession()")
