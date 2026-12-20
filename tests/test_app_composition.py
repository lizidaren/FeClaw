"""
R1a — 应用组装工厂契约测试（tests/test_app_composition.py）

所有用例都只做「纯构造」：直接读 app.routes / app.state / user_middleware，
或使用 start_background_tasks=False 的空转 lifespan。不进入真实 lifespan、
不连 MySQL/Redis/COS/DNS/FUSE，也不使用 tests/conftest.py::real_db 的
sys.modules 扫描夹具（R1b 明确禁止新测试复用该方式）。

eb6ebd7 基线（lead 实测 + 本分支复现）：
    normal: 285 routes, sha256 4a52316fd4e8a272b3f3e97ce918b6b7b04a5ce6e8bb2447f12d7cc915d1ded4
    cold:    17 routes, sha256 52d8bbb7ae0d0d02e9b2bcbe63229ffca47c06436046e243747b4a1a9b185c7f

S7 有意新增（不是漂移）：`GET /api/ui/dashboard`（S7 §5.1 聚合端点）只挂
normal 路由表 ⇒ 285 → 286；S4 有意新增 `GET/PUT /api/ui/settings/agent`
（S4 §5.1 批量配置端点，逐项结果 + revision）⇒ 286 → 288；T-1 删除两个重复死端点
`/api/workspace/totp/{generate,verify}` ⇒ 288 → 286；FIX-B 有意新增
`GET /api/totp/me`（Agent 作用域 TOTP 会话的页面探测，见 routers/totp.py）
⇒ 286 → 287：
  normal: 287 routes, sha256 ecb3d4ed56241b4689ec882bf4d97b7ecb90d498c73464d7c7c94ba7f2974884
  cold:    17 routes, sha256 52d8bbb7ae0d0d02e9b2bcbe63229ffca47c06436046e243747b4a1a9b185c7f（不变）
这里固定的是**精确新值**：今后再新增/调整路由仍需同样显式评审并更新常量。
路由指纹序列化（冻结）：
    json.dumps([{"path": r.path, "methods": sorted(r.methods or [])}
                for r in app.routes], sort_keys=True) 的 SHA256
"""
import asyncio
import logging

import pytest
from fastapi import FastAPI

import main

# S7 有意新增 GET /api/ui/dashboard ⇒ 285 → 286；
# S4 有意新增 GET/PUT /api/ui/settings/agent ⇒ 286 → 288（cold 仍 17，指纹不变）。
# T-1 删除重复且已坏的 `/api/workspace/totp/{generate,verify}` ⇒ 288 → 286
#（POST 405 由静态站 catch-all 给出，不是 404；见 tests/test_totp_cleanup.py）。
# FIX-B 有意新增 GET /api/totp/me（Agent 作用域 TOTP 会话的页面探测端点，
# 见 routers/totp.py：`/api/oauth/me` 只认 typ=session，子域 TOTP 会话必然 401）
# ⇒ normal 286 → 287；cold 仍 17（新 router 只挂 normal 表，指纹不变）。
# 学生认证（Part 1）有意新增 POST /api/student-verification + GET
# /api/student-verification/status ⇒ normal 287 → 289；
# 学生认证/注册/协议/Agent 分享等页面（register、verify-student、legal/*、
# onboarding/*、agent/{hash}/advanced|chats|shares|wechat|info 等 24 条）
# ⇒ normal 289 → 313；cold 仍 17。
_NORMAL_ROUTE_COUNT = 313
_COLD_ROUTE_COUNT = 17
_NORMAL_FINGERPRINT = "296cd44803db89eae5aaa63269666d239b76231ea1580d98c50581ebe10af8ac"
_COLD_FINGERPRINT = "52d8bbb7ae0d0d02e9b2bcbe63229ffca47c06436046e243747b4a1a9b185c7f"

# 让路由表完全由代码 + 显式参数决定，不受偶然 .env / 环境变量影响。
# start_background_tasks=False → 测试 app 的 lifespan 完全空转。
_BASELINE = dict(
    expose_docs=False,
    desktop_enabled=False,
    start_background_tasks=False,
)


def _make(mode, **overrides):
    kw = dict(_BASELINE)
    kw.update(overrides)
    return main.create_app(mode=mode, **kw)


def _route_table(app):
    return [
        {"path": r.path,
         "methods": sorted(r.methods) if getattr(r, "methods", None) else []}
        for r in app.routes
    ]


# ── 默认入口 / 显式 mode ──────────────────────────────────────────────────

def test_default_main_app_is_module_level_fastapi():
    """main:app 仍是模块级 FastAPI 实例（旧入口不变）。"""
    assert isinstance(main.app, FastAPI)
    # 生产默认仍启用真实 lifespan（start_background_tasks=True）。
    assert main.app.state.start_background_tasks is True


def test_default_app_mode_follows_settings():
    """mode=None 时由 settings.SETUP_COMPLETE 决定（保留生产默认）。"""
    from config import settings
    expected = "normal" if bool(settings.SETUP_COMPLETE) else "cold"
    assert main.app.state.app_mode == expected


def test_unknown_mode_fails_loudly():
    """失败要明确：未知 mode 抛 ValueError，不静默按默认处理。"""
    with pytest.raises(ValueError):
        main.create_app(mode="bogus")


# ── 同进程构造 cold + 两个 normal app（核心验收）────────────────────────────

def test_cold_and_two_normal_apps_in_one_process():
    cold = _make("cold")
    n1 = _make("normal")
    n2 = _make("normal")

    assert cold is not n1 and n1 is not n2
    assert (cold.state.app_mode, n1.state.app_mode, n2.state.app_mode) == (
        "cold", "normal", "normal")
    # app 级资源（routes / state / middleware）互不共享，也不叠加。
    assert cold.routes is not n1.routes and n1.routes is not n2.routes
    assert cold.state is not n1.state and n1.state is not n2.state
    assert len(n1.user_middleware) == len(n2.user_middleware) == 3


def test_app_level_state_is_independent():
    """修改/关闭一个 app 的 app 级状态不影响另一个。"""
    n1 = _make("normal")
    n2 = _make("normal")
    n1.state.probe_marker = "only-n1"
    assert not hasattr(n2.state, "probe_marker")
    assert n1.state.probe_marker == "only-n1"


# ── 路由指纹（顺序契约）────────────────────────────────────────────────────

def test_route_fingerprint_matches_eb6ebd7_baseline():
    """兼容证据：有序路由指纹与重构前基线逐字节一致。

    这是 eb6ebd7 的冻结快照；若将来「合法」新增/调整路由导致顺序变化，
    需单独评审并更新这两个常量，而不是让顺序悄悄漂移。
    """
    normal = _make("normal")
    cold = _make("cold")
    assert len(normal.routes) == _NORMAL_ROUTE_COUNT
    assert len(cold.routes) == _COLD_ROUTE_COUNT
    assert main.route_fingerprint(normal) == _NORMAL_FINGERPRINT
    assert main.route_fingerprint(cold) == _COLD_FINGERPRINT
    assert main.route_fingerprint(normal) != main.route_fingerprint(cold)


def test_two_normal_apps_have_identical_route_order():
    """确定性：重复构造 normal app 不因 create_app 叠加/改动路由。"""
    n1 = _make("normal")
    n2 = _make("normal")
    assert _route_table(n1) == _route_table(n2)
    assert main.route_fingerprint(n1) == main.route_fingerprint(n2)


def test_normal_router_plan_order_contract():
    """稳定路由表：apps_gateway 在前、feclaw_domain 紧随、catch-all 最后。"""
    names = [n for n, _ in main._normal_router_plan(desktop_enabled=False)]
    assert names[0] == "apps_gateway"
    assert names.index("apps_gateway") < names.index("feclaw_domain")
    assert names[-1] == "static_site_public"


def test_apps_gateway_first_and_catchall_last_at_app_level():
    """关键相对顺序：apps_gateway 路由在前，catch-all 之后无 /api/ 路由。"""
    paths = [r.path for r in _make("normal").routes]
    assert paths[3] == "/api/apps/register"       # 第一个挂载的 router
    catchall = max(i for i, p in enumerate(paths) if p == "/{file_path:path}")
    assert catchall >= len(paths) - 2
    assert not any(p.startswith("/api/") for p in paths[catchall:])


def test_fingerprint_detects_reorder_negative_control():
    """负对照：故意交换两条路由后指纹必须变化（证明门禁有牙齿）。"""
    app = _make("normal")
    before = main.route_fingerprint(app)
    app.routes[3], app.routes[4] = app.routes[4], app.routes[3]
    assert main.route_fingerprint(app) != before


# ── 工厂参数生效（正对照）──────────────────────────────────────────────────

def test_expose_docs_param_adds_docs_routes():
    paths = {r.path for r in _make("normal", expose_docs=True).routes}
    assert {"/docs", "/redoc", "/openapi.json"} <= paths


def test_desktop_enabled_param_changes_route_table():
    base = _make("normal")
    with_ws = _make("normal", desktop_enabled=True)
    assert len(with_ws.routes) == len(base.routes) + 1


# ── 进程级补丁：幂等且只一次 ─────────────────────────────────────────────

def test_process_patches_installed_at_most_once(monkeypatch):
    """logging/COS 全局补丁幂等；多次 create_app 不叠加 COS 包装。"""
    cos_calls = []
    log_calls = []
    monkeypatch.setattr("services.cos_patch.apply_cos_patch",
                        lambda: cos_calls.append(1))
    monkeypatch.setattr(logging, "basicConfig",
                        lambda *a, **k: log_calls.append(1))
    # 强制让安装路径真正执行一次（否则导入时已置 True，只看得到 no-op）。
    monkeypatch.setattr(main, "_PROCESS_PATCHES_INSTALLED", False)
    _make("cold")
    _make("normal")
    _make("normal")
    assert cos_calls == [1]
    assert log_calls == [1]


def test_create_app_does_not_reinstall_patches_in_normal_operation(monkeypatch):
    """正常情况（标志已 True）下，构造 app 完全不触发补丁安装。"""
    assert main._PROCESS_PATCHES_INSTALLED is True
    cos_calls = []
    monkeypatch.setattr("services.cos_patch.apply_cos_patch",
                        lambda: cos_calls.append(1))
    _make("normal")
    _make("normal")
    assert cos_calls == []


# ── 测试 app 的 lifespan 不启动真实后台任务 ───────────────────────────────

def test_test_app_lifespan_is_noop():
    """start_background_tasks=False 的 app，lifespan 空转、不连真实服务。

    若守卫失效误跑生产分支，会撞上 JWT_SECRET 校验/init_db 而报错或挂起，
    因此「瞬间返回 ok」本身即是「未启动真实服务」的证据。
    """
    app = _make("normal")
    assert app.state.start_background_tasks is False

    async def _enter():
        async with app.router.lifespan_context(app):
            return "ok"

    assert asyncio.run(_enter()) == "ok"
