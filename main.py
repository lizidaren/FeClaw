"""
FeClaw 智能体网关平台
FastAPI 应用入口
"""

import asyncio
import logging
import os

import app_runtime

# ── 进程级补丁（logging / COS / SQL 日志过滤器 / DNS）─────────────────────
# R1a：这些副作用属于「进程」，不属于「某个 app」。全部收进幂等函数并加 once
# 守卫，使 create_app() 可以被任意次调用而不重复安装（尤其 COS StreamBody.read
# 的类方法包装绝不能叠加）。app 级任务（cleanup/scheduler/FUSE/微信）仍由
# lifespan 持有，构造 app 不会启动。
class SQLFilter(logging.Filter):
    """仅过滤 SQL 语句的 DEBUG 日志，保留 WARNING/ERROR。"""
    def filter(self, record) -> bool:
        if record.levelno <= logging.DEBUG:
            return False
        return True


_PROCESS_PATCHES_INSTALLED = False
# DNS 全局 fallback 是进程级 socket.getaddrinfo 补丁；多 app 同进程启动 lifespan
# 时只装一次（R1a）。见 lifespan 内的 _install_dns_fallback_once 守卫。
_DNS_FALLBACK_INSTALLED = False


def install_process_patches() -> bool:
    """安装进程级补丁一次（幂等）。返回本次是否真的安装。

    - ``logging.basicConfig(force=True)``：进程根日志配置。
    - COS SDK ``StreamBody.read()`` 补丁：类方法替换，绝不能重复包装。
    - SQLAlchemy DEBUG 日志过滤器。

    模块导入时调用一次；``create_app()`` 也会调用（幂等 no-op）。
    """
    global _PROCESS_PATCHES_INSTALLED
    if _PROCESS_PATCHES_INSTALLED:
        return False
    _PROCESS_PATCHES_INSTALLED = True
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s: %(message)s",
        force=True,
    )
    try:
        from services.cos_patch import apply_cos_patch
        apply_cos_patch()
    except ImportError:
        pass  # COS SDK 补丁可选，无 COS 时跳过
    sql_filter = SQLFilter()
    for _name in (
        'sqlalchemy', 'sqlalchemy.engine.Engine', 'sqlalchemy.pool',
        'sqlalchemy.dialects', 'sqlalchemy.orm',
    ):
        logging.getLogger(_name).addFilter(sql_filter)
    return True


logger = logging.getLogger(__name__)

# 模块导入时安装一次（与旧行为一致：日志/COS/SQL 过滤器在 import 期生效）。
install_process_patches()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware


class NoCacheMiddleware(BaseHTTPMiddleware):
    """防止 CDN 缓存 API 响应"""
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/") or request.url.path == "/files" or request.url.path == "/files/":
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, proxy-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from contextlib import asynccontextmanager
import uvicorn
from config import settings
from models.database import init_db, SessionLocal, User, engine
from utils.auth import generate_salt, hash_password
from routers import static_site, static_site_public, workspace, wechat, oauth, console, health, vfs_image_dedup, sandbox, share, share_reference, vfs_view, apps_gateway, fehub, dashboard
from routers.feclaw_domain import router as feclaw_domain_router
from routers.agent_ui import router as agent_ui_router
from routers.feclaw_chat import router as feclaw_chat_router
from routers.agent_config_ui import router as agent_config_ui_router
from routers.agent_config import router as agent_config_router
from routers.agent_config_chat import router as agent_config_chat_router
from routers.user import router as user_router
from routers.student_verification import router as student_verification_router  # 学生认证（Part 1）
from routers.onboarding import router as onboarding_router  # 入门引导（Part 1.7 数据出境页）
from routers.admin import router as admin_router
from routers.admin_panel import router as admin_panel_router
from routers.group import router as group_router
from routers.approval import router as approval_router  # P4: 审批 API
from routers.organization import router as organization_router  # P4: 组织 API
from routers.wechat import ensure_message_handler
from services.agent_init_service import ensure_default_agent_5178
from routers.client_ws import router as client_ws_router
from routers.well_known import router as well_known_router
from routers.upload import router as upload_router
from routers.upload_general import router as upload_general_router
from routers.desktop_api import router as desktop_api_router
from routers.zentrim import router as zentrim_router
from routers.metrics_internal import router as metrics_internal_router
from routers.setup import router as setup_router
from routers.ui import router as ui_router  # S7：/api/ui/* 聚合端点（仅 normal 模式）
from routers.ui_settings import router as ui_settings_router  # S4：/api/ui/settings/agent 批量配置
# FIX-B：Agent 作用域 TOTP 会话的页面探测（GET /api/totp/me）。只挂在 normal 路由表，
# 与 `/api/totp/{verify,generate}` 同属子域登录链路；不改 `get_current_user` 语义。
from routers.totp import router as totp_router


def migrate_wechat_binding_supersede() -> list:
    """兼容入口：去重逻辑已迁到 `services/wechat_binding_repair.py`（T20a）。

    正常启动**不再调用**本函数；显式迁移请用：
        python scripts/migrate_learning_runtime.py --wechat-supersede --plan
        python scripts/migrate_learning_runtime.py --wechat-supersede --apply

    Returns: 被取代的 [(id, user_id, agent_hash), ...]
    """
    from services.wechat_binding_repair import supersede_duplicate_bindings

    db = SessionLocal()
    try:
        return supersede_duplicate_bindings(db, dry_run=False)
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    # R1a：测试 app（start_background_tasks=False）默认完全禁用真实后台任务 /
    # 进程服务：lifespan 只做空转 yield，不碰 DB / DNS / FUSE / 微信 / 定时任务。
    if not getattr(app.state, "start_background_tasks", True):
        yield
        return

    # B2：本次 lifespan 归属的 runtime（create_app 写入 app.state）。正常启动的
    # init_db / schema 检查 / 模板 seed / 两个 cleanup 协程都走它；进程级单例
    # （wechat / Coprocessor / FUSE / DNS / 全局 close）语义保持不变（交给 B4）。
    runtime = getattr(app.state, "runtime", None)
    if runtime is None:
        runtime = app_runtime.get_runtime()

    # B4：wechat_service 等进程级单例不再在此 import 全局，改由下面的
    # register_process_singletons(runtime) 登记进本 app 的 runtime.singletons，
    # 启停只经该注册表（关闭一个 app 不触碰同进程另一个 app）。

    # 启动时
    logger.info("Starting FeClaw Gateway...")

    # R1a：cold/normal 由 create_app 写入的 app.state.app_mode 决定；直接调用
    # lifespan 的旧路径（无 state）回退到 settings.SETUP_COMPLETE，保证默认
    # ``app = create_app()`` 与旧全局行为一致。
    app_mode = getattr(app.state, "app_mode", None) or (
        "cold" if not bool(settings.SETUP_COMPLETE) else "normal"
    )
    if app_mode == "cold":
        # 冷启动：确保 SETUP_TOKEN 已生成（首次启动时）
        if not (settings.SETUP_TOKEN or "").strip():
            from services.setup_service import generate_setup_token, update_env
            _token = generate_setup_token()
            update_env({"SETUP_TOKEN": _token})
            # 重新加载 settings 让其读到刚写入的 token
            try:
                object.__setattr__(settings, "SETUP_TOKEN", _token)
            except Exception:
                pass
            # 也写一份给前端 banner（仅终端展示一次）
            _host = settings.HOST if settings.HOST not in ("0.0.0.0",) else "localhost"
            _url = f"http://{_host}:{settings.PORT}/setup?token={_token}"
            print(
                "\n"
                "  ╔══════════════════════════════════════════════════════════════╗\n"
                "  ║                                                              ║\n"
                "  ║   FeClaw 冷启动 — 首次运行，请完成配置向导                       ║\n"
                "  ║                                                              ║\n"
                f"  ║   配置地址: {_url:<49s}║\n"
                "  ║                                                              ║\n"
                "  ║   ⚠️  该 URL 含 setup token，配置完成后请勿分享                 ║\n"
                "  ║   ⚠️  配置完成后需重启后端服务（uvicorn / systemctl）            ║\n"
                "  ╚══════════════════════════════════════════════════════════════╝\n"
            )
            logger.warning(
                f"[Setup] 冷启动 token 已生成（{len(_token)} 字符）"
            )
        else:
            logger.info("[Setup] 冷启动模式：使用已有 SETUP_TOKEN")

        # 冷启动：跳到 yield（只挂载 setup 路由 + 首页，不跑数据库初始化）
        try:
            yield
        finally:
            logger.info("Shutting down FeClaw Gateway (cold-start mode)...")
        return

    # ───────────────────────────────────────────────────────────
    # 正常启动：SETUP_COMPLETE=true —— 跑全部初始化
    # ───────────────────────────────────────────────────────────
    if not settings.JWT_SECRET:
        logger.critical("JWT_SECRET 未配置！请在 .env 中设置 JWT_SECRET")
        raise RuntimeError("JWT_SECRET is required but not set")

    # B4：把进程级单例登记进「本 app」的 runtime.singletons，并组装 app 级
    # close 归属；启停都只作用于这个 registry（关闭一个 app 不触碰另一个 app）。
    # 真实单例仍是进程全局对象，每-app 独立实例留 R7/R8/R10（权威替换）。
    # 注：测试 app 的 lifespan 在上面已空转 return，不会走到这里，注册表保持
    # 为空、不连真实服务；两个 cleanup 协程仍由 B2 走 runtime.tasks（不重复）。
    app_runtime.register_process_singletons(runtime)

    # T20a：启动期不再检测配置后自动创建/重置 admin，也不再打印口令。
    # 首次部署用 scripts/bootstrap_admin.py --create（显式、只打印一次）。
    logger.info("[Setup] 启动期不创建/重置管理员；如需引导请运行 "
                "scripts/bootstrap_admin.py --create")

    # 初始化数据库：init_db 只建缺失的表（新部署），**不**升级既有表；
    # 所有模型注册由 models.database.load_all_models() 统一负责。
    runtime.db.init_db()
    logger.info("Database initialized")

    # T20a：只读版本提示 —— 启动期不修库；版本不符时 /ready 返回 503，
    # 由运维显式跑迁移（--plan 预览 / --apply 执行）。
    try:
        from services.schema_version import SCHEMA_VERSION, current_version
        _schema_ver = current_version(runtime.db.engine)
        if _schema_ver is None or int(_schema_ver) < int(SCHEMA_VERSION):
            logger.warning(
                "[Schema] 数据库 schema 版本=%s，期望=%s；请运行 "
                "`python scripts/migrate_learning_runtime.py --plan` 预览后 --apply",
                _schema_ver, SCHEMA_VERSION,
            )
        else:
            logger.info("[Schema] version=%s", _schema_ver)
    except Exception as _e:  # 缺表/连不上时不阻塞启动，交给 /ready
        logger.warning("[Schema] 版本检查失败（不阻塞启动）: %s", _e)

    # WSL DNS 预热 + 全局 fallback：进程级补丁，幂等且只装一次（R1a），
    # 避免多 app 同进程启动 lifespan 时重复叠加 socket.getaddrinfo 包装。
    global _DNS_FALLBACK_INSTALLED
    if not _DNS_FALLBACK_INSTALLED:
        from utils.dns_fallback import pre_resolve, install_global_fallback
        pre_resolve("api.deepseek.com", "open.bigmodel.cn", "ark.cn-beijing.volces.com",
                    "dashscope.aliyuncs.com", "ilinkai.weixin.qq.com",
                    "cn.bing.com", "api.moonshot.cn",
                    "firstentrance-gz01-1257148458.cos.ap-guangzhou.myqcloud.com",
                    "cos.ap-guangzhou.myqcloud.com",
                    "sts.tencentcloudapi.com",
                    "firstentrance-gzvec-1257148458.vectors.ap-guangzhou.coslake.com")
        install_global_fallback()
        _DNS_FALLBACK_INSTALLED = True
        logger.info("DNS cache warmed + global fallback installed")

    # T20a：启动期不再做 ALTER/MODIFY/数据回填。
    # 旧库升级必须显式执行：
    #     python scripts/migrate_learning_runtime.py --plan    # 只读预览
    #     python scripts/migrate_learning_runtime.py --apply   # 执行 expand
    # T20a：微信多绑定去重不在启动期执行（数据回填属显式迁移）：
    #   python scripts/migrate_learning_runtime.py --wechat-supersede --plan
    #   python scripts/migrate_learning_runtime.py --wechat-supersede --apply

    # T20a：管理员账号**不在启动期**创建或重置（旧实现会在配置不完整时
    # 自动生成口令、重置既有密码并打印到终端/日志）。首次部署请显式执行：
    #     python scripts/bootstrap_admin.py --create
    # 既有口令重置必须人工确认：
    #     python scripts/bootstrap_admin.py --reset --confirm-reset
    logger.info(
        "[Setup] 启动期不创建/重置管理员账号；如需要请运行 "
        "scripts/bootstrap_admin.py --create（或 --reset --confirm-reset）"
    )

    # 创建默认 Agent 5178（如果不存在）
    try:
        agent_5178 = ensure_default_agent_5178()
        if agent_5178:
            logger.info(f"Agent 5178 ready: hash={agent_5178.hash}, status={agent_5178.status}")
        else:
            logger.info("Agent 5178 creation skipped")
    except Exception as e:
        logger.error(f"Failed to create Agent 5178: {e}")

    # 种子内置模板
    try:
        from services.template_manager import TemplateManager
        seed_db = runtime.db.session_factory()
        try:
            seeded = TemplateManager.seed_builtin_templates(seed_db)
            if seeded:
                logger.info(f"Seeded {seeded} built-in agent templates")
        finally:
            seed_db.close()
    except Exception as e:
        logger.warning(f"Template seeding failed (table may not exist yet): {e}")

    # Agent V2: 启动所有 IM Agent 的协处理器（cron / file_watch）
    # B4：从本 app 的 runtime.singletons 取协处理器类句柄（启停归属收编），
    # 不直接 import 模块级全局；未登记（如注入隔离 runtime）则本 app 不启动。
    try:
        coprocessor = runtime.singletons.get(
            app_runtime.SingletonKey.COPROCESSOR.value
        )
        if coprocessor is None:
            logger.info("[Coprocessor] 本 app 未登记 CoprocessorService，跳过 restart_all")
        else:
            started = await coprocessor.restart_all()
            logger.info(f"[Coprocessor] lifespan 启动了 {started} 个 IM Agent 协处理器")
    except Exception as e:
        logger.warning(f"[Coprocessor] restart_all 启动失败: {e}")

    # 设置消息处理器并恢复微信 polling
    try:
        await ensure_message_handler()
        logger.info("WeChat message handler setup and polling restored")
    except Exception as e:
        logger.error(f"Failed to setup WeChat message handler: {e}")

    # 启动 sandbox 功能
    if settings.SANDBOX_MAX_CONCURRENT > 0:
        logger.info("Sandbox enabled (via HTTP 127.0.0.1:PORT)")

    # 启动 FUSE 守护进程
    fuse_mounted = False
    if settings.FUSE_ENABLED:
        # T19：FUSE 的 import 本身也可能因缺 trio/pyfuse3 失败，
        # 必须和挂载逻辑一起放在 guard 里，否则 FUSE_AUTO_FALLBACK 救不了启动。
        try:
            from services.vfs_fuse_daemon import check_fuse_available
            _fuse_import_error = None
        except Exception as _fuse_exc:  # noqa: BLE001
            check_fuse_available = None
            _fuse_import_error = _fuse_exc
        if _fuse_import_error is not None:
            if settings.FUSE_AUTO_FALLBACK:
                logger.warning("FUSE 依赖不可用（%s），回退到仿真模式", _fuse_import_error)
            else:
                logger.error("FUSE 依赖不可用：%s", _fuse_import_error)
                raise RuntimeError("FUSE is required but dependency import failed")
        elif check_fuse_available():
            try:
                from services.vfs_fuse_daemon import start_fuse_background, unmount_fuse
                from services.virtual_filesystem import VirtualFileSystem
                from services.file_storage import create_file_storage

                storage = create_file_storage(mode=settings.STORAGE_MODE)
                vfs = VirtualFileSystem(storage=storage)
                fuse_thread = start_fuse_background(
                    vfs, settings.FUSE_MOUNT_DIR, settings.FUSE_CACHE_TTL,
                    cos_prefix="feclaw/"
                )
                fuse_mounted = True
                logger.info(f"FUSE daemon started: {settings.FUSE_MOUNT_DIR}")

                # Start FUSE health watchdog (Level 2 auto-recovery)
                import threading
                from services.vfs_fuse_daemon import fuse_health_watchdog
                watchdog_thread = threading.Thread(
                    target=fuse_health_watchdog,
                    args=(settings.FUSE_MOUNT_DIR, vfs, settings.FUSE_CACHE_TTL),
                    daemon=True,
                    name="fuse-watchdog",
                )
                watchdog_thread.start()
                logger.info("FUSE health watchdog started")
            except Exception as e:
                logger.warning(f"FUSE daemon failed to start: {e}")
        elif settings.FUSE_AUTO_FALLBACK:
            logger.warning("FUSE 不可用，回退到仿真模式")
        else:
            logger.error("FUSE 不可用，请检查环境（/dev/fuse, fusermount3, pyfuse3）")
            raise RuntimeError("FUSE is required but not available")

    # VFS UDS listener：同进程 Unix Domain Socket，供沙箱内 VFSBootstrap 调用
    # /api/sandbox/vfs/*。沙箱 seccomp 只放行 AF_UNIX，且沙箱 netns 里没有宿主
    # 端口，所以 UDS 是唯一可用通道。启动失败只记 warning，不阻塞主服务。
    try:
        from services.vfs_uds_server import start_vfs_uds

        _vfs_uds = await start_vfs_uds(app)
        if _vfs_uds is None:
            logger.warning(
                "[VFS-UDS] VFS 通道不可用（沙箱内 /workspace 读写需要 FUSE 或可用 UDS）"
            )
    except Exception as _uds_exc:  # noqa: BLE001 - 不阻塞主服务启动
        logger.warning("[VFS-UDS] listener 启动异常（VFS 通道不可用）: %s", _uds_exc)

    # 启动定期清理任务
    import asyncio
    from services.share_service import cleanup_expired_references
    from services.tool_log_service import cleanup_tool_logs

    async def periodic_share_ref_cleanup():
        while True:
            await asyncio.sleep(3600)  # 每小时
            try:
                db = runtime.db.session_factory()
                try:
                    deleted = cleanup_expired_references(db)
                    if deleted:
                        logger.info(f"Cleaned up {deleted} expired share references")
                finally:
                    db.close()
            except Exception as e:
                logger.warning(f"Periodic share reference cleanup failed: {e}")

    async def periodic_tool_log_cleanup():
        while True:
            try:
                result = await asyncio.to_thread(cleanup_tool_logs)
                if result["deleted"] or result["failed"]:
                    logger.info(
                        "Tool log cleanup: deleted=%s failed=%s cutoff=%s",
                        result["deleted"],
                        result["failed"],
                        result["cutoff_date"],
                    )
            except Exception as e:
                logger.warning(f"Periodic tool log cleanup failed: {e}")
            await asyncio.sleep(86400)  # 每天

    # 学生认证自动重试（Part 1）：每 5 分钟跑一次，找 pending 且到期的记录重试。
    # 只在 normal 模式启动（本协程定义在 start_background_tasks 守卫之后，测试 app 不进入）。
    async def periodic_student_verification_retry():
        while True:
            await asyncio.sleep(300)  # 每 5 分钟
            try:
                from services.student_verification_retry import retry_due
                processed = await retry_due(limit=10)
                if processed:
                    logger.info("[StudentVerify] retried %s due verification(s)", processed)
            except Exception as e:
                logger.warning(f"Periodic student verification retry failed: {type(e).__name__}")

    # B2：纳入本 app 的 TaskSupervisor（create_task 自动 copy_context，shutdown
    # 时统一 cancel+await），关闭一个 app 不影响另一个 app 的任务。
    # AGSX 远程沙箱 sweeper：空闲 running → pause；有后台进程 → 保持 running；
    # paused 超保留期 → kill。仅 SANDBOX_BACKEND == "agsx" 时启动。
    async def periodic_agsx_sandbox_sweep():
        interval = max(1, int(getattr(settings, "AGSX_SWEEP_INTERVAL_SECONDS", 60) or 60))
        while True:
            await asyncio.sleep(interval)
            try:
                from services.agsx_sandbox import get_agsx_service
                result = await asyncio.to_thread(get_agsx_service().sweep)
                if result.get("paused") or result.get("killed") or result.get("errors"):
                    logger.info("[AGSX] sweep: %s", result)
            except Exception as e:
                logger.warning(f"[AGSX] periodic sweep failed: {type(e).__name__}")

    runtime.tasks.spawn(periodic_share_ref_cleanup())
    runtime.tasks.spawn(periodic_tool_log_cleanup())
    if getattr(settings, "STUDENT_VERIFICATION_ENABLED", False):
        runtime.tasks.spawn(periodic_student_verification_retry())
    if getattr(settings, "SANDBOX_BACKEND", "bwrap") == "agsx":
        runtime.tasks.spawn(periodic_agsx_sandbox_sweep())

    # R5c：单进程 Runner（缺省关闭）。开启后，accept 出的持久 run 由**本 app 的**
    # RunSupervisor claim，并在独立 asyncio task 里执行；SSE/WS 只订阅事件
    # （客户端断开只退订，不取消 run）。supervisor 挂在 runtime.config 里（per-app，
    # 不新增 Runtime 字段、不改 ContextVar/委托/中间件）。
    try:
        from services.run_supervisor import (
            attach_supervisor,
            runner_enabled,
            start_reaper,
        )

        if runner_enabled():
            supervisor = attach_supervisor(runtime)
            logger.info(
                "[Runner] 单进程 RunSupervisor 已启用 owner=%s",
                supervisor.owner_id,
            )
            # R5d：先回收上一个进程崩溃/kill -9 留下的 running 孤儿（→ unknown，
            # 不伪装 succeeded），再起低频 reaper。只写终态 + 释放 lease，不新增
            # 路由；阈值/间隔见 RUN_HEARTBEAT_STALE_SEC / RUN_REAPER_INTERVAL_SEC。
            try:
                report = supervisor.reclaim_orphans_on_startup()
                if getattr(report, "run_ids", ()):
                    logger.warning(
                        "[Runner] 启动回收 %d 个孤儿 running run → unknown：%s",
                        len(report.run_ids), list(report.run_ids)[:10],
                    )
                if start_reaper(runtime) is not None:
                    logger.info(
                        "[Runner] 孤儿回收 reaper 已启动 interval=%ss stale=%ss",
                        supervisor.reap_interval,
                        supervisor.heartbeat_stale_seconds,
                    )
            except Exception as _reclaim_exc:  # noqa: BLE001 - 回收失败不阻塞启动
                logger.warning(
                    "[Runner] 孤儿回收初始化失败（不阻塞启动）: %s", _reclaim_exc
                )
        else:
            logger.info(
                "[Runner] FECLAW_RUNNER 未启用；执行仍走旧 SSE 生成器路径"
            )
    except Exception as _runner_exc:  # flag 开启但初始化失败时明确记录（请求将 503）
        logger.error("[Runner] supervisor 初始化失败: %s", _runner_exc)

    try:
        yield
    finally:
        # 先停 VFS UDS listener（停止接受新连接 + 删除 socket 文件），再收尾
        # 其余后台任务。关闭失败不影响其它资源清理。
        try:
            from services.vfs_uds_server import stop_vfs_uds

            await stop_vfs_uds()
        except Exception as _uds_exc:  # noqa: BLE001
            logger.warning("[VFS-UDS] listener 关闭失败: %s", _uds_exc)

        # R5c：先取消/结清本 app 的 run task（未确认完成一律 unknown），
        # 再关闭其余后台任务；顺序保证 run task 不会在 supervisor 之外被先杀掉。
        try:
            from services.run_supervisor import shutdown_supervisor

            if await shutdown_supervisor(runtime):
                logger.info("[Runner] run supervisor shut down")
        except Exception as _runner_exc:
            logger.error("[Runner] shutdown 失败: %s", _runner_exc)

        # B2：cancel + await 本 app 监管的全部后台任务（两个 cleanup 协程），
        # 替代上面两个裸任务的手工取消；关闭一个 app 不影响另一个 app 的任务。
        await runtime.tasks.shutdown()

        # 关闭时（无论启动是否成功，已挂载的资源都尝试清理）
        logger.info("Shutting down FeClaw Gateway...")

        # B4：进程级单例「关闭归属」收编 —— 协处理器 / 微信 polling+session /
        # LLM HTTP client / rerank client / redis 的 close 全部改为从
        # app.state.runtime.singletons 取本 app 登记的 close callable，逐资源
        # 独立 try/except + await。不再直接 import 模块级全局 close；关闭一个
        # app 只作用于它自己的注册表，不触碰同进程另一个 app（fake 记录器已在
        # tests/test_runtime_singletons.py 验证）。真实单例仍是进程全局对象，
        # 每-app 独立实例留 R7/R8/R10（权威替换，B4 只登记不替换）。
        closed = await app_runtime.close_runtime_singletons(runtime, logger=logger)
        logger.info("[B4] app-owned singletons closed: %s", closed)

        # 卸载 FUSE（本地 fuse_mounted 标志，非进程级单例；保持原语义）
        if fuse_mounted:
            try:
                from services.vfs_fuse_daemon import unmount_fuse
                unmount_fuse(settings.FUSE_MOUNT_DIR)
                logger.info("FUSE daemon stopped")
            except Exception as e:
                logger.error(f"Failed to unmount FUSE at {settings.FUSE_MOUNT_DIR}: {e}")


# 创建应用
# T18a/F8：Swagger / ReDoc / OpenAPI 默认不暴露（生产会泄露全部路由与 schema）；
# 只有 DEBUG 或显式 FECLAW_EXPOSE_DOCS=1 时才挂载，供本地调试使用。
def _docs_enabled() -> bool:
    """是否暴露 /docs、/redoc、/openapi.json（T18a/F8）。

    默认关闭；`FECLAW_EXPOSE_DOCS=true` 或 `DEBUG=true` 时打开。
    走 config（pydantic-settings）而不是直接读 os.environ，保证配置单一权威、
    `.env` 与测试都能覆盖。
    """
    return bool(getattr(settings, "FECLAW_EXPOSE_DOCS", False)) or bool(
        getattr(settings, "DEBUG", False)
    )


# T18a/F7：统一安全响应头（对所有响应生效，包括 4xx/5xx 与静态页）。
# 说明：CSP 先上 Report-Only —— 现有模板大量内联脚本/样式，直接强制会打挂页面；
# 这里只收集违规报告，不改变现有行为。
# R1a：改为模块级普通函数，由 create_app() 用 application.middleware("http")
# 注册到每个 app；不再绑死在模块级全局 app 上。
async def _security_headers(request, call_next):
    # 独立分享域：只开放分享页面与其静态资源，其余端点一律 404（不暴露主站）
    _origin_host = ""
    try:
        from services import share_service as _share_svc
        _origin_host = _share_svc.share_origin_host()
    except Exception:
        _origin_host = ""
    if _origin_host:
        _req_host = (request.headers.get("host") or "").split(":")[0].strip().lower()
        if _req_host == _origin_host:
            try:
                from services import share_service as _share_svc
                _allowed = _share_svc.is_share_origin_path_allowed(request.url.path)
            except Exception:
                _allowed = False
            if not _allowed:
                return JSONResponse({"detail": "Not Found"}, status_code=404)
    response = await call_next(request)
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    headers.setdefault(
        "Permissions-Policy",
        "geolocation=(), microphone=(), camera=(), payment=()",
    )
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").lower()
    if proto == "https":
        headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains",
        )
    headers.setdefault(
        "Content-Security-Policy-Report-Only",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https:; "
        "style-src 'self' 'unsafe-inline' https:; "
        "img-src 'self' data: blob: https:; "
        "font-src 'self' data: https:; "
        "connect-src 'self' https: wss:; "
        "frame-ancestors 'self'; base-uri 'self'; form-action 'self'",
    )
    return response


# ───────────────────────────────────────────────────────────
# 健康检查：/health = 轻量 liveness；/ready = 真实依赖 readiness（T02）
#
# 设计约束（规格 §5 T02 / §9 A22）：
#   • /health 保持轻量：不碰 DB/存储/模型，只证明事件循环还能响应。
#   • /ready 检查 DB 连接、目标 schema（版本 + 关键表）、存储配置可用；
#     失败一律 HTTP 503，成功 200 且 JSON status == "ready"（deploy.sh 精确判这个字段）。
#   • 只读：不做 DDL、不建表、不修数据、不重置 admin —— 这一点很重要，
#     因为 T20 会把这些启动期 ALTER/重置从 lifespan 拆走；/ready 不能反过来依赖它们。
#     因此这里用 SQLAlchemy inspector 读已有表/列，而不是假设某次 ALTER 已经跑过。
#   • 不泄露：响应只含 ok 布尔、后端名、异常**类名**；绝不回显 DSN/口令/堆栈。
# ───────────────────────────────────────────────────────────

from fastapi.responses import JSONResponse

# 关键表：缺任何一个 ⇒ 这个进程无法正确服务业务，ready 必须为 false。
READY_REQUIRED_TABLES = (
    "users",
    "agent_profiles",
    "agent_config",
    "chat_history",
    "conversation_sessions",
    "file_permissions",
    "scheduled_tasks",
)

# R5a / A.9.1：R4 执行账本的两张新表由 scripts/migrate_learning_runtime.py
# --apply 的 r4 expand 步骤建立（CREATE TABLE）。若生产库跑了旧迁移但没跑
# r4 expand，这两张表不存在时 /ready 仍会返回 ready，R5b 一旦接流量就会在运行时炸
# —— 这是接流量前的「静默失效」缺口。这里只补一个**轻量只读存在性检查**，
# 不改路由表/顺序/进程补丁/lifespan，也不改既有 DB / schema / 存储检查。
READY_EXECUTION_LEDGER_TABLES = ("agent_runs", "tool_invocations")
READY_R4_EXPAND_HINT = (
    "需执行 `scripts/migrate_learning_runtime.py --apply` 的 r4 expand 步骤"
)

# R8a：R7 的审批权威表 ``approval_records`` 由同一个显式迁移入口的 r7 expand
# 步骤建立（CREATE TABLE）。R7 已把 DB 记录立为审批权威，但 /ready 此前只检查
# R4 的两张账本表：生产库跑了旧迁移却没跑 r7 expand 时 /ready 仍返回 ready，
# R7 审批路径一接流量就会在运行时炸 —— 与 A.9.1 同类的静默失效缺口。
# 这里并列新增一项**轻量只读存在性检查**，不改既有 execution_ledger 的
# required_tables / 迁移指引，也不改路由表/顺序/进程补丁/lifespan。
READY_APPROVAL_TABLES = ("approval_records",)
READY_R7_EXPAND_HINT = (
    "需执行 `scripts/migrate_learning_runtime.py --apply` 的 r7 expand 步骤"
)

# R8b：IRQ 通知去重表 ``interrupt_records`` 由同一入口的 r8 expand 步骤建立
# （CREATE TABLE）。仅在显式 flag 下写通知；缺表时不能静默放行 —— 否则开启
# durable IRQ 的生产进程会在首次通知写库时炸。并列新增一项只读存在性检查，
# 不改既有 execution_ledger / approval_ledger 的 required_tables 与迁移指引。
READY_INTERRUPT_TABLES = ("interrupt_records",)
READY_R8_EXPAND_HINT = (
    "需执行 `scripts/migrate_learning_runtime.py --apply` 的 r8 expand 步骤"
)

# R10a：R9 的外部投递账本表 ``reply_deliveries`` 由同一入口的 r9 expand 步骤
# 建立（CREATE TABLE）。``FECLAW_REPLY_DELIVERY`` 开启后，发送边界先写 pending
# 再发送；缺表时账本不可用会**退化到「直接发送」**（``dispatch_once`` 的降级
# 路径），等于静默关掉幂等。这里并列新增一项只读存在性检查，缺表 ⇒ 503 +
# r9 expand 指引；不改既有 execution_ledger / approval_ledger / interrupt_ledger
# 的 required_tables 与迁移指引，也不改路由表/顺序/进程补丁/lifespan。
READY_REPLY_DELIVERY_TABLES = ("reply_deliveries",)
READY_R9_EXPAND_HINT = (
    "需执行 `scripts/migrate_learning_runtime.py --apply` 的 r9 expand 步骤"
)

# schema_version 由 T20（独立版本迁移）落地。T20a 后这里读 services.schema_version
# 的 SCHEMA_VERSION / CRITICAL_COLUMNS 作单一权威；表尚未落地时仍是**可选**检查：
# /ready 会如实报告 version_state="absent"，结构（关键表/关键列）仍然判定。
READY_SCHEMA_VERSION_TABLE = "schema_version"
READY_MIN_SCHEMA_VERSION = 1

# /ready 总预算：DB 不可达时不能把探活请求挂死，也不能让 load balancer 误判为健康。
READY_TIMEOUT_SECONDS = 5.0


def _schema_meta_module():
    """T20a 的 schema 元数据模块（SCHEMA_VERSION / CRITICAL_COLUMNS / 版本读取）。"""
    try:
        import importlib
        return importlib.import_module("services.schema_version")
    except Exception:  # noqa: BLE001 —— 模块缺失也不该让 /ready 500
        return None


def _ready_engine():
    """返回要检查的数据库引擎（B2：按当前 Runtime 解析，测试可替换）。

    /ready 经 ``asyncio.to_thread(collect_readiness)`` 在线程内调用；to_thread
    自动 copy_context，因此 ``get_runtime()`` 解析到该请求所属 app 的 runtime，
    等价于 ``request.app.state.runtime.db.engine``。冷启动 runtime 的 db=None
    时回落模块级默认 engine（与旧行为一致）。
    """
    rt = app_runtime.get_runtime()
    if rt.db is not None:
        return rt.db.engine
    from models.database import engine as _default_engine
    return _default_engine


def _check_database(engine) -> dict:
    """DB 连接检查：只发 SELECT 1，异常只回类名。"""
    from sqlalchemy import text as _sql_text
    try:
        with engine.connect() as conn:
            conn.execute(_sql_text("SELECT 1"))
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001 —— 只报告类型，不回显异常文本
        return {"ok": False, "error": type(exc).__name__}


def _raw_schema_versions(engine) -> list:
    """兜底读取 schema_version 记录（T20a 模块不可用时的最小实现）。"""
    from sqlalchemy import text as _sql_text
    with engine.connect() as conn:
        rows = conn.execute(_sql_text(
            f"SELECT version FROM {READY_SCHEMA_VERSION_TABLE}"
        )).fetchall()
    return [{"version": r[0]} for r in rows]


def _check_schema(engine) -> dict:
    """目标 schema 检查：关键表 + 关键列（T20a 单一权威）+ 已记录的版本下限。

    判定规则（诚实分层，避免“结构坏了却只看版本号”）：
      • 关键表缺失            ⇒ 不 ready（核心功能直接不可用）
      • 关键列缺失            ⇒ 不 ready（相关接口必 500，等 migrate --apply）
      • schema_version 表缺失 ⇒ 可选（T20 尚未落地）：报告 absent，不据此失败
      • 表存在但无记录        ⇒ 报告 unrecorded：版本门禁尚未建立，结构检查仍生效
      • 记录版本 < 目标版本   ⇒ 不 ready（要求 operator 显式 migration）
    """
    from sqlalchemy import inspect as _sa_inspect

    sv = _schema_meta_module()
    target = int(getattr(sv, "SCHEMA_VERSION", READY_MIN_SCHEMA_VERSION)) if sv else READY_MIN_SCHEMA_VERSION
    report: dict = {"ok": False, "target_version": target}
    try:
        insp = _sa_inspect(engine)
        tables = set(insp.get_table_names())
    except Exception as exc:  # noqa: BLE001
        report.update({"error": type(exc).__name__, "version_state": "unknown"})
        return report

    missing = [t for t in READY_REQUIRED_TABLES if t not in tables]
    report.update({
        "required_tables": list(READY_REQUIRED_TABLES),
        "missing_tables": missing,
    })
    ok = not missing

    # 关键列：T20a CRITICAL_COLUMNS 是唯一清单，缺列=相关接口 500。
    critical = dict(getattr(sv, "CRITICAL_COLUMNS", {}) or {}) if sv else {}
    missing_columns: dict = {}
    for table, columns in critical.items():
        if table not in tables:
            missing_columns[table] = list(columns)
            continue
        try:
            have = {c["name"] for c in insp.get_columns(table)}
        except Exception:  # noqa: BLE001
            missing_columns[table] = list(columns)
            continue
        missing_for_table = [c for c in columns if c not in have]
        if missing_for_table:
            missing_columns[table] = missing_for_table
    report["critical_columns_missing"] = missing_columns
    if missing_columns:
        ok = False

    if READY_SCHEMA_VERSION_TABLE not in tables:
        report.update({
            "version_state": "absent",
            "version": None,
            "version_note": (
                "schema_version 表尚未落地（T20 迁移未执行）：本次按结构（关键表/关键列）判定；"
                "落地后此处会比较已记录版本与目标版本"
            ),
        })
        report["ok"] = ok
        return report

    try:
        if sv is not None and hasattr(sv, "schema_version_rows"):
            rows = sv.schema_version_rows(engine)
        else:
            rows = _raw_schema_versions(engine)
        versions = [int(r["version"]) for r in rows if r.get("version") is not None]
        current = max(versions) if versions else None
    except Exception as exc:  # noqa: BLE001
        report.update({"version_state": "unreadable", "error": type(exc).__name__})
        report["ok"] = False
        return report

    if current is None:
        report.update({
            "version_state": "unrecorded",
            "version": None,
            "version_note": (
                "schema_version 表存在但没有任何迁移记录；结构检查仍生效，"
                "版本门禁需 `scripts/migrate_learning_runtime.py --apply` 记录后启用"
            ),
        })
    else:
        report.update({"version_state": "present", "version": current})
        if current < target:
            ok = False
    report["ok"] = ok
    return report


def _check_execution_ledger(engine) -> dict:
    """R5a / A.9.1：R4 执行账本表存在性的轻量只读检查。

    只用 SQLAlchemy inspector 读表名；缺任一张 ⇒ 不 ready（503），并在 JSON 里给出
    明确迁移指引。绝不建表/修库，异常只回**类名**，不回显 DSN/口令/堆栈/异常文本。
    与 B2 的 ``runtime.db.engine`` 语义一致：engine 由 ``collect_readiness`` 解析后传入。
    """
    return _check_optional_tables(
        engine, READY_EXECUTION_LEDGER_TABLES, READY_R4_EXPAND_HINT,
    )


def _check_optional_tables(engine, required_tables, hint: str) -> dict:
    """只读表存在性检查（R5a 账本 / R8a 审批表共用）。

    * 只用 inspector 读表名，不建表、不修库、不写数据；
    * 缺任一张 ⇒ ``ok=False`` 并带上该迁移步骤的 ``hint``；
    * inspector 失败只回异常**类名**，绝不回显 DSN/口令/堆栈/异常文本。

    保持既有 ``execution_ledger`` 报告的字段形状（``ok`` / ``required_tables`` /
    ``missing_tables`` / 失败时 ``hint``），语义逐字不变。
    """
    from sqlalchemy import inspect as _sa_inspect

    report: dict = {
        "ok": False,
        "required_tables": list(required_tables),
    }
    try:
        insp = _sa_inspect(engine)
        tables = set(insp.get_table_names())
    except Exception as exc:  # noqa: BLE001 —— 只回类名，不回显异常文本/凭证
        report["error"] = type(exc).__name__
        report["hint"] = hint
        return report
    missing = [t for t in required_tables if t not in tables]
    report["missing_tables"] = missing
    if missing:
        report["hint"] = hint
        return report
    report["ok"] = True
    return report


def _check_approval_ledger(engine) -> dict:
    """R8a：R7 审批权威表 ``approval_records`` 的轻量只读存在性检查。

    与 ``_check_execution_ledger`` 并列、同样只在 DB 可达时执行；缺表 ⇒ 503，
    ``hint`` 明确写 r7 expand 步骤。绝不建表/修库，异常只回类名。
    """
    return _check_optional_tables(
        engine, READY_APPROVAL_TABLES, READY_R7_EXPAND_HINT,
    )


def _check_interrupt_ledger(engine) -> dict:
    """R8b：IRQ 通知去重表 ``interrupt_records`` 的轻量只读存在性检查。

    与 ``_check_execution_ledger`` / ``_check_approval_ledger`` 并列、同样只在 DB
    可达时执行；缺表 ⇒ 503，``hint`` 明确写 r8 expand 步骤。绝不建表/修库。
    """
    return _check_optional_tables(
        engine, READY_INTERRUPT_TABLES, READY_R8_EXPAND_HINT,
    )


def _check_reply_delivery_ledger(engine) -> dict:
    """R10a：R9 外部投递账本表 ``reply_deliveries`` 的轻量只读存在性检查。

    与既有三个账本检查并列、同样只在 DB 可达时执行；缺表 ⇒ 503，``hint`` 明确
    写 r9 expand 步骤（否则 ``FECLAW_REPLY_DELIVERY`` 开启后账本不可用会退化到
    直接发送，幂等被静默关闭）。只用 inspector 读表名，绝不建表/修库，异常只回
    **类名**，不回显 DSN/口令/堆栈/异常文本。
    """
    return _check_optional_tables(
        engine, READY_REPLY_DELIVERY_TABLES, READY_R9_EXPAND_HINT,
    )


def _storage_backend_name() -> str:
    mode = str(getattr(settings, "STORAGE_MODE", "auto") or "auto").lower()
    if mode in ("local", "cos"):
        return mode
    cos_configured = all([
        getattr(settings, "TENCENT_COS_SECRET_ID", None),
        getattr(settings, "TENCENT_COS_SECRET_KEY", None),
        getattr(settings, "TENCENT_COS_BUCKET", None),
    ])
    return "cos" if cos_configured else "local"


def _check_storage() -> dict:
    """存储可用性：local 检查目录可写；cos 检查必要配置存在。

    两种都**不创建目录、不写对象、不发网络请求**（/ready 会被高频探活，
    不做计费/有副作用的调用）；返回值只含后端名与布尔。
    """
    backend = _storage_backend_name()
    if backend == "local":
        root = os.path.abspath(str(getattr(settings, "LOCAL_STORAGE_ROOT", "./feclaw-storage")))
        exists = os.path.isdir(root)
        writable = os.access(root, os.W_OK) if exists else os.access(
            os.path.dirname(root) or ".", os.W_OK
        )
        return {
            "ok": bool(writable),
            "backend": "local",
            "root_present": bool(exists),
            "writable": bool(writable),
            # 明确声明 /ready 没有制造副作用
            "created": False,
        }

    config_present = {
        "TENCENT_COS_SECRET_ID": bool(getattr(settings, "TENCENT_COS_SECRET_ID", None)),
        "TENCENT_COS_SECRET_KEY": bool(getattr(settings, "TENCENT_COS_SECRET_KEY", None)),
        "TENCENT_COS_BUCKET": bool(getattr(settings, "TENCENT_COS_BUCKET", None)),
    }
    return {
        "ok": all(config_present.values()),
        "backend": "cos",
        "config_present": config_present,
        "network_probe": "skipped",
        "note": "只验证配置存在；存储连通性由独立低频巡检观察，避免每次探活都发远端请求",
    }


def collect_readiness() -> dict:
    """汇总 readiness 检查（纯只读，可在任何进程内调用/测试）。"""
    engine = _ready_engine()
    checks = {
        "database": _check_database(engine),
    }
    # DB 不通时 schema 检查必然失败，分开报告以便定位（但同样只回类名）
    checks["schema"] = _check_schema(engine) if checks["database"]["ok"] else {
        "ok": False, "version_state": "unknown", "skipped": True,
        "reason": "database-unavailable",
    }
    # R5a / A.9.1：R4 账本表存在性（同样只在 DB 可达时检查；失败只回类名/迁移指引）
    checks["execution_ledger"] = _check_execution_ledger(engine) if checks["database"]["ok"] else {
        "ok": False, "skipped": True, "reason": "database-unavailable",
    }
    # R8a：R7 审批权威表存在性（并列一项；缺表 ⇒ 503 + r7 expand 指引）
    checks["approval_ledger"] = _check_approval_ledger(engine) if checks["database"]["ok"] else {
        "ok": False, "skipped": True, "reason": "database-unavailable",
    }
    # R8b：IRQ 通知去重表存在性（并列一项；缺表 ⇒ 503 + r8 expand 指引）
    checks["interrupt_ledger"] = _check_interrupt_ledger(engine) if checks["database"]["ok"] else {
        "ok": False, "skipped": True, "reason": "database-unavailable",
    }
    # R10a：R9 外部投递账本表存在性（并列一项；缺表 ⇒ 503 + r9 expand 指引）
    checks["reply_delivery_ledger"] = _check_reply_delivery_ledger(engine) if checks["database"]["ok"] else {
        "ok": False, "skipped": True, "reason": "database-unavailable",
    }
    checks["storage"] = _check_storage()
    return checks


def _ready_payload(checks: dict) -> dict:
    ok = all(bool(c.get("ok")) for c in checks.values())
    payload = {"status": "ready" if ok else "unhealthy", "checks": checks}
    if not bool(getattr(settings, "SETUP_COMPLETE", False)):
        # 诊断提示：冷启动进程本来就不该 ready（DB/schema/存储检查也会失败）。
        # 只加字段帮助运维区分「没配置」与「配置了但依赖坏了」，不改变门禁语义。
        payload["setup_state"] = "cold-start"
    return payload


# ══════════════════════════════════════════════════════════════════════════
# R1a：应用组装工厂
#
# 设计要点（全部副作用按「进程级」与「app 级」分类）：
#   • FastAPI 实例、CORS/NoCache/安全响应头中间件、静态目录、/health /ready、
#     路由挂载顺序、catch-all 位置、lifespan 都由本次工厂调用显式组装，不再
#     由 import 时机或偶然环境变量决定。
#   • 进程级补丁（logging force / COS / DNS / SQL 过滤器）在
#     install_process_patches() 与 lifespan 的 DNS once 守卫里幂等且只装一次；
#     create_app() 任意次调用都不会重复安装、不会叠加 COS 包装。
#   • app 级后台任务（cleanup/scheduler/FUSE/微信/coprocessor）只由 lifespan
#     持有，构造 app 不会启动；测试 app 传 start_background_tasks=False 可让
#     lifespan 完全空转（不连 DB / DNS / FUSE / 真实服务）。
#   • builtin 工具由 bootstrap_builtin_tools() 确定性注册，与路由模式/import
#     时机解耦，避免工具集合随 cold/normal 变化。
#   • 默认入口 ``app = create_app()``（mode=None → settings.SETUP_COMPLETE），
#     与旧模块级全局 app 行为一致；``main:app`` 继续可用。
# ══════════════════════════════════════════════════════════════════════════

_COLD_START_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>FeClaw · 冷启动</title>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    background: #050510;
    color: #e0e0e0;
    display: flex;
    align-items: center;
    justify-content: center;
    min-height: 100vh;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
    text-align: center;
    padding: 24px;
  }
  .container { max-width: 480px; }
  h1 {
    font-size: 3em;
    font-weight: 700;
    background: linear-gradient(135deg, #667eea, #764ba2);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
    background-clip: text;
    margin-bottom: 16px;
    letter-spacing: -0.02em;
  }
  p { color: #888; line-height: 1.7; margin-bottom: 12px; }
  .hint { color: #666; font-size: 0.9em; margin-top: 24px; }
  code {
    background: rgba(255,255,255,0.08);
    padding: 2px 8px;
    border-radius: 4px;
    color: #ccc;
    font-size: 0.9em;
  }
</style>
</head>
<body>
  <div class="container">
    <h1>FeClaw</h1>
    <p>首次启动，请完成配置</p>
    <p class="hint">管理地址（含 token）已打印到启动终端：<br>
       <code>http://&lt;host&gt;:&lt;port&gt;/setup?token=&lt;...&gt;</code></p>
    <p class="hint">配置完成后需重启后端服务。</p>
  </div>
</body>
</html>"""


def _resolve_app_mode(mode):
    """解析 app mode：显式 'cold'/'normal' 优先；None 回退 settings。

    失败要明确：未知 mode 直接 ValueError，不静默按某种默认处理。
    """
    if mode is None:
        return "cold" if not bool(settings.SETUP_COMPLETE) else "normal"
    if mode in ("cold", "normal"):
        return mode
    raise ValueError(f"unknown app mode {mode!r}: expected 'cold' or 'normal'")


def route_fingerprint(app: FastAPI) -> str:
    """有序路由指纹（path + 排序后的 methods）的 SHA256。

    序列化与 eb6ebd7 基线一致：
        json.dumps([{"path": r.path, "methods": sorted(r.methods or [])}
                    for r in app.routes], sort_keys=True)
    对任何顺序变化（含 apps_gateway、catch-all 位置）都会变，用于防止路由
    注册顺序回归。它不是断言产品行为，只冻结「顺序」这一契约。
    """
    import hashlib
    import json
    routes = [
        {"path": _r.path,
         "methods": sorted(_r.methods) if getattr(_r, "methods", None) else []}
        for _r in app.routes
    ]
    blob = json.dumps(routes, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def bootstrap_builtin_tools():
    """确定性注册全部 builtin 工具（幂等），返回排序后的工具名元组。

    `services/__init__` → `agent_tools_service` → `services.tools` 的 @tool
    装饰器会在首次 import 时把内置工具登记进 TOOL_REGISTRY；Python 模块缓存
    使重复调用成为 no-op，因此工具集合与路由模式、create_app 次数都无关，
    不会出现重复注册或数量漂移（基线 63 个）。
    """
    import services.tools  # noqa: F401  （副作用：注册全部 builtin 工具）
    import services.agent_tools_service  # noqa: F401
    from services.tool_registry import TOOL_REGISTRY
    return tuple(sorted(TOOL_REGISTRY))


def _normal_router_plan(desktop_enabled: bool):
    """正常模式的稳定路由表：(名字, router) 有序列表。

    顺序即契约：apps_gateway 必须在 feclaw_domain 之前；static_site_public
    的 catch-all 必须是最后一个（否则会吞掉后续 API 路由）。desktop WS 由
    显式构造参数 desktop_enabled 决定，不读取偶然环境。
    """
    plan = [
        ("apps_gateway", apps_gateway.router),  # 必须在 feclaw_domain 之前
        ("fehub", fehub.router),
        ("feclaw_domain", feclaw_domain_router),
        ("agent_ui", agent_ui_router),  # 聊天页 info/chats/配置页（normal only）
        # FIX-B：Agent 作用域 TOTP 会话探测（紧邻 feclaw_domain 的 /api/totp/*，
        # 必须早于 static_site_public 的 catch-all；只增加一条 GET，不改既有顺序）。
        ("totp", totp_router),
        ("desktop_api", desktop_api_router),
        ("feclaw_chat", feclaw_chat_router),
        ("workspace", workspace.router),
        ("wechat", wechat.router),
        ("console", console.router),
        ("user", user_router),
        ("student_verification", student_verification_router),  # 学生认证（Part 1）
        ("onboarding", onboarding_router),  # 入门引导页面（Part 1.7）
        ("group", group_router),
        ("approval", approval_router),
        ("organization", organization_router),
        ("admin", admin_router),
        ("admin_panel", admin_panel_router),
        ("setup", setup_router),
        ("agent_config_ui", agent_config_ui_router),
        ("dashboard", dashboard.router),
        ("agent_config", agent_config_router),
        ("agent_config_chat", agent_config_chat_router),
        ("static_site", static_site.router),
        ("health", health.router),  # 必须在 static_site_public 之前
        ("vfs_image_dedup", vfs_image_dedup.router),
        ("sandbox", sandbox.router),
        ("share", share.router),
        ("share_reference", share_reference.router),
        ("vfs_view", vfs_view.router),
        ("oauth", oauth.router),
    ]
    if desktop_enabled:
        plan.append(("client_ws", client_ws_router))
    plan.extend([
        ("metrics_internal", metrics_internal_router),
        ("zentrim", zentrim_router),
        ("upload_general", upload_general_router),
        ("upload", upload_router),
        ("ui", ui_router),  # S7：/api/ui/* 聚合端点（只追加，既有路径/顺序不动）
        # S4：GET/PUT /api/ui/settings/agent（批量配置 + 逐项结果 + revision 冲突检测）
        ("ui_settings", ui_settings_router),
        ("static_site_public", static_site_public.router),  # catch-all，必须最后
    ])
    return plan


def _assert_not_root() -> None:
    """禁止以 root 启动（2026-12-06 红队修复）。

    沙箱依赖 user namespace：bwrap 以 root 运行时**不会**自动 unshare-user，
    沙箱内会成为宿主 root + 全部 capability（实测 ``CapEff=000001ffffffffff``，
    可 mount、可 ``setrlimit`` 解除全部资源限制）。``sandbox_manager`` 已显式
    加 ``--unshare-user`` 作为根修；这里再做一层纵深防御，默认拒绝 root 启动。

    容器等受控场景可设 ``FECLAW_ALLOW_ROOT=1`` 显式放行（仍会走 --unshare-user）。
    """
    if not hasattr(os, "geteuid"):  # Windows 没有 setuid 语义
        return
    if os.geteuid() != 0:
        return
    if os.environ.get("FECLAW_ALLOW_ROOT", "").strip().lower() in {"1", "true", "yes"}:
        logger.warning(
            "[security] 以 root 启动（FECLAW_ALLOW_ROOT=1）：沙箱已显式 --unshare-user，"
            "但请确认这是受控容器环境"
        )
        return
    raise RuntimeError(
        "FeClaw 不允许以 root 启动：沙箱依赖 user namespace，root 启动会让沙箱内"
        "成为宿主 root（可 mount、可解除全部 rlimit）。请用非特权用户运行"
        "（systemd: User=lch）；确需容器内 root 时设 FECLAW_ALLOW_ROOT=1。"
    )


def create_app(
    mode=None,
    *,
    expose_docs=None,
    cors_origins=None,
    static_dir=None,
    desktop_enabled=None,
    start_background_tasks=True,
    runtime=None,
):
    """构造并返回一个新的 FastAPI 应用（R1a 应用组装工厂）。

    参数（均显式、可由测试覆盖；None 表示沿用生产默认）：
        mode: 'cold' | 'normal' | None（None → settings.SETUP_COMPLETE）。
        expose_docs: 是否挂载 /docs /redoc /openapi.json。
        cors_origins: CORS allow_origins 列表。
        static_dir: 静态文件目录。
        desktop_enabled: 是否挂载 client_ws（影响路由表）。
        start_background_tasks: False → lifespan 完全空转（测试 app），不启动
            真实 DB/DNS/FUSE/微信/后台任务。默认 True 保留生产行为。
        runtime: 显式注入的 ``app_runtime.Runtime``；None 构造生产默认 runtime
            （只消费、不重放进程级补丁，不重复建 MySQL engine）。

    每次调用都返回全新实例：routes / user_middleware / state / lifespan_context
    互相独立，关闭一个 app 的 app 级资源不影响另一个。
    """
    # 2026-12-06 红队：默认拒绝 root 启动（沙箱必须走 user namespace）。
    _assert_not_root()
    # 进程级补丁：幂等 no-op（导入时已装一次），绝不随 create_app 叠加。
    install_process_patches()
    # 确定性工具 bootstrap：与路由模式解耦，重复调用 no-op。
    bootstrap_builtin_tools()

    # B2：显式 runtime 注入；None 构造生产默认（复用模块级 _default_db，不重放
    # 进程级补丁，也不重复建 MySQL engine）。
    if runtime is None:
        runtime = app_runtime.create_default_runtime()

    app_mode = _resolve_app_mode(mode)

    if expose_docs is None:
        expose_docs = _docs_enabled()
    if cors_origins is None:
        cors_origins = []
        if settings.FECLAW_PUBLIC_URL:
            cors_origins = [
                f"https://{settings.FECLAW_PUBLIC_URL}",
                f"http://{settings.FECLAW_PUBLIC_URL}",
            ]
    if static_dir is None:
        static_dir = os.path.join(os.path.dirname(__file__), "static")
    if desktop_enabled is None:
        desktop_enabled = bool(settings.DESKTOP_ENABLED)

    application = FastAPI(
        title="FeClaw Gateway",
        description="FeClaw 智能体网关平台",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if expose_docs else None,
        redoc_url="/redoc" if expose_docs else None,
        openapi_url="/openapi.json" if expose_docs else None,
    )

    # 每个 app 独占的 app 级状态（进程级补丁不放在这里）。
    application.state.app_mode = app_mode
    application.state.start_background_tasks = bool(start_background_tasks)
    application.state.desktop_enabled = bool(desktop_enabled)
    application.state.expose_docs = bool(expose_docs)
    application.state.runtime = runtime

    # ── 中间件（顺序即契约：CORS → NoCache → 安全响应头）──
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Type", "Content-Length", "Content-Encoding"],
    )
    application.add_middleware(NoCacheMiddleware)
    application.middleware("http")(_security_headers)

    # ── /health /ready（顺序在静态挂载与路由之前）──
    @application.get("/health")
    async def health_check() -> dict:
        """轻量 liveness：不碰 DB / 存储 / 模型，只说明进程还能响应。

        LLM 诊断（只读；仅计数 / 流槽 / TCP 队列，不含上游地址与密钥）：
        ``curl -s /health | jq .llm`` 能看到在飞流数、send 等待数、共享
        client 的 HTTP/2 流槽余量与 socket 的 TCP 状态 —— 排查「第 N 次
        chat 卡死」不必再靠复现。
        """
        payload = {"status": "healthy"}
        try:
            from services import llm_diag
            payload["llm"] = llm_diag.health_view()
        except Exception:  # noqa: BLE001 - 探活绝不因诊断失败而 500
            payload["llm"] = {"error": "unavailable"}
        return payload
    @application.get("/ready")
    async def readiness_check() -> JSONResponse:
        """/ready：真实依赖就绪检查（DB 连接 + 目标 schema + 存储配置）。

        失败返回 503，成功 200 且 body.status == "ready"。
        """
        try:
            checks = await asyncio.wait_for(
                asyncio.to_thread(collect_readiness), READY_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            payload = {
                "status": "unhealthy",
                "checks": {"readiness": {"ok": False, "error": "timeout",
                                         "budget_seconds": READY_TIMEOUT_SECONDS}},
            }
            return JSONResponse(payload, status_code=503,
                                headers={"Cache-Control": "no-store"})
        except Exception as exc:  # noqa: BLE001 —— 不把内部异常文本回给探活方
            payload = {
                "status": "unhealthy",
                "checks": {"readiness": {"ok": False, "error": type(exc).__name__}},
            }
            return JSONResponse(payload, status_code=503,
                                headers={"Cache-Control": "no-store"})

        payload = _ready_payload(checks)
        status_code = 200 if payload["status"] == "ready" else 503
        return JSONResponse(payload, status_code=status_code,
                            headers={"Cache-Control": "no-store"})

    # ── 静态文件服务（必须在 static_site_public.router 之前）──
    application.mount(
        "/static",
        StaticFiles(directory=static_dir),
        name="static",
    )

    # ── 路由挂载：cold / normal 两种显式稳定路由表 ──
    if app_mode == "cold":
        @application.get("/", response_class=HTMLResponse)
        async def _cold_start_home():
            """冷启动首页：只显示欢迎信息和设置入口。

            实际配置入口 URL 已在启动时打印到终端（含 SETUP_TOKEN）。
            """
            return HTMLResponse(_COLD_START_HTML)

        application.include_router(setup_router)
        logger.info("Cold-start mode: only /setup* + / are mounted")
    else:
        for _name, _router in _normal_router_plan(desktop_enabled):
            application.include_router(_router)
        if desktop_enabled:
            logger.info("Client WS relay enabled (desktop + mobile)")
        logger.info("Upload session router registered")

    # ── 纯 ASGI Runtime context middleware（B2）──
    # 注册顺序固定：三条 R1a 中间件（CORS / NoCache / security headers）已按既有
    # 顺序注册完，这里把 context middleware 作为**最外层**包装
    # build_middleware_stack() 的返回值。它不进入 user_middleware / routes，故
    # R1a 的 user_middleware==3 与 normal 285 / cold 17 路由指纹逐字节不变。
    _mw_count = len(application.user_middleware)
    _inner_stack = application.build_middleware_stack()
    application.middleware_stack = app_runtime.RuntimeContextMiddleware(
        _inner_stack, runtime=runtime
    )
    assert len(application.user_middleware) == _mw_count
    assert isinstance(application.middleware_stack, app_runtime.RuntimeContextMiddleware)
    assert application.middleware_stack.runtime is runtime

    return application


# 默认生产入口：与旧模块级全局 app 行为一致；main:app 继续可用。
app = create_app()


# 注释掉：/ 路由由 feclaw_domain.py 处理，根据域名返回不同页面
# @app.get("/")
# async def root():
#     """根路径"""
#     return {
#         "name": "FeClaw Gateway",
#         "version": "1.0.0",
#         "status": "running"
#     }


if __name__ == "__main__":
    import sys as _sys

    # CLI: --reset-admin —— 兼容入口；T20a 起必须显式确认，避免误触发口令重置
    if "--reset-admin" in _sys.argv:
        _idx = _sys.argv.index("--reset-admin")
        _sys.argv.pop(_idx)
        if "--confirm-reset-admin" not in _sys.argv:
            print(
                "ERROR: --reset-admin 现在必须显式确认。请改用：\n"
                "  python scripts/bootstrap_admin.py --reset --confirm-reset\n"
                "（该命令会生成新口令并只打印一次；确认已获授权后再执行）"
            )
            sys.exit(2)
        _sys.argv.pop(_sys.argv.index("--confirm-reset-admin"))
        # 冷启动时数据库尚未初始化，无法重置 admin
        if not bool(settings.SETUP_COMPLETE):
            print(
                "ERROR: --reset-admin 不可用 —— 当前为冷启动模式，"
                "请先通过 /setup 完成首次配置。"
            )
            sys.exit(1)
        # 需要等 lifespan 跑完才能访问 DB；直接在此处提前连接 SessionLocal
        from services.setup_service import (
            create_or_reset_admin,
            generate_admin_password,
            print_admin_banner,
        )
        _pwd = generate_admin_password(16)
        _db = SessionLocal()
        try:
            create_or_reset_admin(_db, _pwd)
        finally:
            _db.close()
        _host = settings.HOST if settings.HOST not in ("0.0.0.0",) else "localhost"
        print_admin_banner(_pwd, host=_host, port=settings.PORT)

    uvicorn.run(
        "main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.DEBUG
    )
