"""
控制台 API 路由
用户管理自己的 Agent
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from typing import List
from datetime import datetime
import asyncio
import json
import logging
import contextvars

from models.database import get_db, User, AgentProfile
from models.agent_profile import status_label_for, status_tone_for
from services.agent_jwt_service import agent_jwt_service
from services.agent_init_service import agent_init_service
from services.agent_welcome import ensure_welcome_session
from utils.auth import get_current_user
from utils.agent_access import agent_belongs_to_user
from utils.csrf import csrf_protect
from config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/console", tags=["Console"])


def _get_owned_agent(
    db: Session,
    *,
    agent_id: int = None,
    agent_hash: str = None,
    user_id: int,
    status: int = 404,
    detail: str = "Agent not found",
) -> AgentProfile:
    """按 id 或 hash 取 agent 并校验归属（M1：收敛到 agent_belongs_to_user 单点比较）。

    「不存在」与「不属于你」同响应（防枚举）；默认 404，delete 路径用 403。
    """
    q = db.query(AgentProfile)
    if agent_id is not None:
        q = q.filter(AgentProfile.id == agent_id)
    else:
        q = q.filter(AgentProfile.hash == agent_hash)
    agent = q.first()
    if not agent_belongs_to_user(agent, user_id):
        raise HTTPException(status_code=status, detail=detail)
    return agent


def _derived_status_fields(agent: AgentProfile) -> dict:
    """S3：Agent 状态的展示值由服务端唯一派生。

    只**新增**字段（``status_label`` / ``status_tone``），既有 ``status`` 语义不动；
    映射规则收敛在 ``models.agent_profile``，绝不用 ``configured_at`` 反推「运行中」。
    """
    # 不直接取 `agent.status_label` 属性：单测会用 SimpleNamespace/MagicMock 当
    # Agent 替身，属性不一定存在；函数式映射对两者都安全，且仍然是唯一来源。
    raw_status = getattr(agent, "status", None)
    return {
        "status_label": status_label_for(raw_status),
        "status_tone": status_tone_for(raw_status),
    }


async def _read_optional_json_body(request: Request) -> dict:
    """读取可选 JSON body；空 body / 非法 JSON 一律按空字典处理。

    修复（2026-12-06，实机发现）：POST 无 body 时是 `Content-Length: 0`，
    字符串 "0" 为真值，原先会去 `await request.json()` 解析空 body 并抛
    JSONDecodeError → 500。
    """
    _cl = (request.headers.get("content-length") or "").strip()
    if not _cl or _cl == "0":
        return {}
    try:
        _parsed = await request.json()
        if isinstance(_parsed, dict):
            return _parsed
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        pass
    return {}


def _maybe_mark_configured(db: Session, agent: AgentProfile, mark_configured: bool) -> None:
    """初始化成功后可选标记 configured_at（仅当原本为 None 时写一次）。"""
    if not mark_configured:
        return
    if getattr(agent, "configured_at", None) is not None:
        return
    agent.configured_at = datetime.utcnow()
    db.commit()
    db.refresh(agent)


LEARNING_TEMPLATE_ID = "internal::learning"


def _maybe_ensure_welcome_session(
    db: Session,
    *,
    user: User,
    agent: AgentProfile,
    mark_configured: bool,
    template_id: str = None,
) -> None:
    """学习向导初始化完成后写入欢迎会话（幂等）；失败只记日志、不阻断。"""
    if not mark_configured:
        return
    effective_template_id = template_id or getattr(agent, "template_id", None)
    if effective_template_id != LEARNING_TEMPLATE_ID:
        return
    try:
        ensure_welcome_session(db, user=user, agent=agent)
    except Exception:
        logger.exception(
            "ensure_welcome_session failed (agent=%s, user=%s)",
            getattr(agent, "hash", None),
            getattr(user, "id", None),
        )
        try:
            db.rollback()
        except Exception:
            pass


# ==========================================
# Agent 管理
# ==========================================

@router.get("/agents")
async def list_agents(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    列出用户的所有 Agent
    """
    agents = db.query(AgentProfile).filter(
        AgentProfile.user_id == user.id
    ).order_by(AgentProfile.created_at.desc()).all()

    return JSONResponse(content={
        "status": "success",
        "agents": [
            {
                "id": agent.id,
                "hash": agent.hash,
                "name": agent.name,
                "description": agent.description or "",
                "status": agent.status,
                **_derived_status_fields(agent),
                "is_default": agent.is_default,
                "created_at": agent.created_at.isoformat() if agent.created_at else None,
                "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None,
                "configured_at": agent.configured_at.isoformat() if agent.configured_at else None
            }
            for agent in agents
        ],
        "total": len(agents)
    })


@router.get("/status")
async def agent_status(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    用户仪表盘统计信息

    返回当前用户的对话数、Agent 数、文件数和存储用量。
    """
    from models.database import ChatHistory

    # 对话总数
    conversations = db.query(ChatHistory).filter(
        ChatHistory.user_id == user.id
    ).distinct(ChatHistory.session_id).count()

    # 可用 Agent 数
    agents = db.query(AgentProfile).filter(
        AgentProfile.user_id == user.id
    ).count()

    # 文件数
    from models.database import UploadedFile
    files = db.query(UploadedFile).filter(
        UploadedFile.user_id == user.id
    ).count()

    return JSONResponse(content={
        "conversations": conversations,
        "agents": agents,
        "files": files,
        # S5：占位字符串 "--" 会被消费者当成真实值。存储用量尚未实现 ⇒ null（未知），
        # 而不是一个看起来像数据的短横线；需要显示时由服务端算好再给（见契约 §5.2）。
        "storage": None,
    })


@router.post("/agents")
async def create_agent(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """
    创建新的 Agent

    ⚠️ DUPLICATED: 与新 /api/user/agents 功能重复。
       区别：本端点按 agent_id（int）返回，新端点按 agent_hash（str）返回。
       新端点支持 agent_type 参数。
       计划迁移方向 → /api/user/agents
       新端点在 routers/user.py。

    Body:
        name: Agent 名称
        agent_mode: "classic" | "im"（默认 classic）
        template_id: 可选。提供时调用 TemplateManager.apply_template 绑定模板
                     （写入 agent.template_id / agent.template_version）。
                     前端应在随后的 /initialize 调用里再传入同一 template_id，
                     以便 initialize_agent 用模板的 persona/tools 覆盖默认值。
    """
    body = await request.json()
    name = body.get("name", "")
    agent_mode = body.get("agent_mode", "classic")
    template_id = body.get("template_id")

    if agent_mode not in ("classic", "im"):
        raise HTTPException(status_code=400, detail={"message": "agent_mode must be 'classic' or 'im'"})

    try:
        agent = agent_init_service.create_agent(db, user.id, name=name, agent_mode=agent_mode)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    template_info = None
    if template_id:
        from services.template_manager import TemplateManager
        template_info = TemplateManager.apply_template(db, agent, template_id)
        # 同一事务内 flush 即可，由调用方（前端 /initialize）决定 commit 时机。
        # 这里只 flush 一次，metadata 随后续 init 一起 commit。

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            **_derived_status_fields(agent),
            "created_at": agent.created_at.isoformat() if agent.created_at else None
        },
        "template": template_info
    })


# ==========================================
# Agent 管理（基于 agent_hash）
# ==========================================

@router.get("/agents/by-hash/{agent_hash}")
async def get_agent_by_hash(
    agent_hash: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    通过 agent_hash 获取 Agent 详情
    """
    agent = _get_owned_agent(db, agent_hash=agent_hash, user_id=user.id)

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            **_derived_status_fields(agent),
            "created_at": agent.created_at.isoformat() if agent.created_at else None,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        }
    })


@router.post("/agents/by-hash/{agent_hash}/initialize")
async def initialize_agent_by_hash(
    agent_hash: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """
    通过 agent_hash 初始化 Agent

    创建 Agent 配置文件和 VFS 目录结构
    """
    agent = _get_owned_agent(db, agent_hash=agent_hash, user_id=user.id)

    body = await _read_optional_json_body(request)
    mark_configured = body.get("mark_configured", False) is True

    if agent.status == "initialized":
        _maybe_mark_configured(db, agent, mark_configured)
        _maybe_ensure_welcome_session(
            db, user=user, agent=agent, mark_configured=mark_configured,
        )
        return JSONResponse(content={
            "status": "already_initialized",
            "message": "Agent already initialized",
            "agent_hash": agent.hash
        })

    # 获取可选的自定义配置
    persona = body.get("persona", None)
    tools_config = body.get("tools", None)
    agent_config = body.get("config", None)
    template_id = body.get("template_id", None)

    # 初始化 Agent（放到线程池执行，避免阻塞 uvicorn event loop）
    # B3: 裸 run_in_executor 不复制 contextvars；用 copy_context().run 把调用方
    # context（含 Runtime ContextVar）带进线程，initialize_agent 内的
    # SessionLocal() 写 AgentConfig 才会命中正确 runtime（等价 asyncio.to_thread）。
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None,
        contextvars.copy_context().run,
        agent_init_service.initialize_agent,
        db,
        agent,
        persona,
        tools_config,
        agent_config,
        template_id,
    )

    _maybe_mark_configured(db, agent, mark_configured)
    _maybe_ensure_welcome_session(
        db, user=user, agent=agent, mark_configured=mark_configured,
        template_id=template_id,
    )

    return JSONResponse(content={
        "status": "success",
        "message": "Agent initialized successfully",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            **_derived_status_fields(agent),
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        },
        "details": result
    })


@router.get("/agents/by-hash/{agent_hash}/status")
async def get_agent_status_by_hash(
    agent_hash: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    通过 agent_hash 获取 Agent 状态

    包括 profile 文件和 VFS 目录状态
    """
    agent = _get_owned_agent(db, agent_hash=agent_hash, user_id=user.id)

    status_info = agent_init_service.get_agent_status(agent)

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "db_status": agent.status,
            **_derived_status_fields(agent),
            "created_at": agent.created_at.isoformat() if agent.created_at else None,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        },
        "initialization_status": status_info
    })


@router.get("/vfs-templates")
async def get_vfs_templates(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 VFS 模板列表

    返回可用的 VFS 目录结构和配置模板
    FIX-E/N23：本路由是全 /api/console/* 家族里唯一漏加 get_current_user 的端点
    （会匿名回显 internal::default 默认人设模板）。补上鉴权，与同族一致。
    """
    from services.template_manager import TemplateManager
    default_persona = TemplateManager.get_persona(db, "internal::default") or ""

    templates = {
        "directories": {
            "workspace": "用户工作区，存放文件和项目",
            "workspace/agent": "Agent 配置目录（自动生成）",
            "workspace/agent/memory": "长期记忆存储",
            "workspace/images": "图片存储目录",
            "public": "公共空间（平台配置）"
        },
        "config_files": {
            "persona.md": "Agent 人设配置",
            "tools.json": "工具启用/禁用配置",
            "config.json": "Agent 运行配置"
        },
        "examples": {
            "memory_example": "memory/YYYY-MM-DD.md 格式，记录每日重要信息",
            "persona_example": default_persona
        }
    }

    return JSONResponse(content={
        "status": "success",
        "templates": templates
    })


@router.get("/agents/{agent_id}")
async def get_agent(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent 详情
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            **_derived_status_fields(agent),
            "created_at": agent.created_at.isoformat() if agent.created_at else None,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        }
    })


@router.patch("/agents/by-hash/{agent_hash}/settings")
async def update_agent_settings_by_hash(
    agent_hash: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """按 hash 更新 Agent 显示设置（重命名的唯一 HTTP 契约在 console 侧的实现）。

    T03a 第 6 条：设置页「保存」过去调用 `/api/agent/initialize` 来改名 ——
    对已初始化 Agent 直接 400，或者把 persona 当初始化参数重写一遍。
    改名只能走显示名字段 `alias`（与 `PATCH /api/user/agents/{hash}/settings`
    同一语义），由 `agent_init_service.rename_agent` 唯一实现：
    只改 name/updated_at，**不动** persona、tools、config、status、initialized_at。

    Body:
        {"alias": "新名字"}   # 只接受 alias；初始化/人格字段一律拒绝
    """
    agent = _get_owned_agent(db, agent_hash=agent_hash, user_id=user.id)

    # 修复（2026-12-06，实机发现）：POST 无 body 时是 `Content-Length: 0`，
    # 字符串 "0" 为真值，原先会去 `await request.json()` 解析空 body 并抛
    # JSONDecodeError → 500。改为「长度非空且非 0 才尝试解析，解析失败按空字典」。
    _cl = (request.headers.get("content-length") or "").strip()
    body: dict = {}
    if _cl and _cl != "0":
        try:
            _parsed = await request.json()
            if isinstance(_parsed, dict):
                body = _parsed
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            body = {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body 必须是 JSON object")

    allowed = {"alias"}
    rejected = sorted(set(body) - allowed)
    if rejected:
        raise HTTPException(
            status_code=400,
            detail=(
                f"仅支持 alias 字段（收到 {rejected}）。"
                f"改名不要用初始化接口：人格/工具/初始化状态请走各自的配置接口。"
            ),
        )
    if "alias" not in body:
        raise HTTPException(status_code=400, detail="alias 必填")

    try:
        agent_init_service.rename_agent(db, agent, body["alias"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return JSONResponse(content={
        "status": "ok",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            **_derived_status_fields(agent),
            "updated_at": agent.updated_at.isoformat() if agent.updated_at else None,
        },
        "updated": ["alias"],
        "initialization_state_unchanged": True,
    })


@router.put("/agents/{agent_id}")
async def update_agent(
    agent_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """
    更新 Agent 配置

    改名走 `agent_init_service.rename_agent`（只改显示名）；status 单独校验后写入。
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    # 获取请求体
    body = await request.json()

    # 更新允许的字段
    if "name" in body:
        try:
            agent_init_service.rename_agent(db, agent, body["name"])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    if "status" in body:
        # 只允许特定状态
        valid_statuses = ["pending", "initialized", "suspended"]
        new_status = body["status"]
        if new_status not in valid_statuses:
            raise HTTPException(status_code=400, detail=f"Invalid status: {new_status}")
        agent.status = new_status

    agent.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(agent)

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            **_derived_status_fields(agent),
            "updated_at": agent.updated_at.isoformat() if agent.updated_at else None
        }
    })


@router.delete("/agents/{agent_id}")
async def delete_agent(
    agent_id: int,
    delete_chat: bool = Query(False, description="是否同时清理 ChatHistory（私聊记录）"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """
    删除 Agent

    完整清理流程：
    1. 清理数据库相关记录（会话、消息、权限、群聊、buffer、发布等）
    2. 清理 VFS 存储数据（COS）
    3. 清理本地配置文件
    4. 删除 Agent 记录本身
    5. 关闭 WorkSession / 停止协处理器

    仅允许删除当前用户拥有的 Agent（user_id 校验）。
    使用事务确保数据一致性。

    两级删除（delete_chat 查询参数）：
    - delete_chat=False（默认）：
        清理 — AgentProfile, VFS/COS, Session Memory, AgentConfig, AgentBuffer,
              GroupMember, FePublish, ShareMapping, ShareReference, ScheduledTask,
              FilePermission, UsageLog, ConversationSession, WeChatBinding
        保留 — ChatHistory（私聊记录）、GroupMessage、GroupMoments
    - delete_chat=True：
        上述全部 + ChatHistory（私聊记录一并删除）

    GroupMessage / GroupMoments 始终保留（群聊留痕，UI 显示"已注销用户"）。
    """
    from services.agent_cleanup_service import agent_cleanup_service

    agent = _get_owned_agent(
        db, agent_id=agent_id, user_id=user.id,
        status=403, detail="Agent not found or access denied",
    )

    agent_hash = agent.hash
    agent_name = agent.name
    logger.info(
        f"Starting agent deletion: id={agent_id}, hash={agent_hash}, "
        f"name={agent_name}, user_id={user.id}, delete_chat={delete_chat}"
    )

    try:
        # 1. 清理所有资源（数据库记录、VFS、本地文件）
        # L-2：同步清理（含 SQL DELETE / COS 列举删除）必须离开事件循环线程，
        # 否则一次 DB/网络抖动冻结整个 asyncio（实测 MainThread 停在
        # Query.delete、build_system_prompt 7.4s/12.7s）。
        cleanup_results = await agent_cleanup_service.cleanup_agent_async(
            db, agent, delete_chat=delete_chat,
        )

        # 2. 删除 Agent 记录本身
        db.delete(agent)
        db.commit()

        # 3. 关闭该 Agent 的 WorkSession（如果存在）+ 停止协处理器（如果是 IM Agent）
        try:
            from services.interrupt_controller import (
                get_work_session_manager, CoprocessorService,
            )
            get_work_session_manager().close(agent_hash)
            await CoprocessorService.stop(agent_hash)
        except Exception as e:
            logger.warning(f"Agent V2 cleanup (WorkSession/Coprocessor) failed: {e}")

        # 4. 扁平化所有清理计数到一个 cleaned 字典
        db_records = cleanup_results.get("database_records", {})
        vfs_files = cleanup_results.get("vfs_files", {})
        cleaned = {
            **db_records,
            "vfs_files": vfs_files.get("deleted_files", 0),
            "errors": cleanup_results.get("errors", []),
        }

        logger.info(f"Agent deleted successfully: id={agent_id}, hash={agent_hash}, cleaned={cleaned}")

        return JSONResponse(content={
            "status": "ok",
            "agent_hash": agent_hash,
            "agent_name": agent_name,
            "chat_preserved": not delete_chat,
            "cleaned": cleaned,
        })

    except Exception as e:
        # 回滚事务
        db.rollback()
        logger.error(f"Failed to delete agent {agent_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to delete agent: {str(e)}")


@router.post("/agents/{agent_id}/token")
async def issue_agent_token(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """
    为 Agent 签发 JWT token
    用于 Agent 与外部系统交互
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    # 签发 Agent JWT
    token = agent_jwt_service.issue_agent_jwt(
        user_id=user.id,
        agent_id=agent.id,
        agent_hash=agent.hash,
        permissions=["chat", "upload", "session", "websocket"]
    )

    return JSONResponse(content={
        "status": "success",
        "token": token,
        "agent_hash": agent.hash,
        "expires_in": settings.JWT_EXPIRE_HOURS * 3600  # 秒
    })


@router.post("/agents/{agent_id}/initialize")
async def initialize_agent(
    agent_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """
    初始化 Agent

    创建 Agent 配置文件和 VFS 目录结构
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    body = await _read_optional_json_body(request)
    mark_configured = body.get("mark_configured", False) is True

    if agent.status == "initialized":
        _maybe_mark_configured(db, agent, mark_configured)
        _maybe_ensure_welcome_session(
            db, user=user, agent=agent, mark_configured=mark_configured,
        )
        return JSONResponse(content={
            "status": "already_initialized",
            "message": "Agent already initialized",
            "agent_hash": agent.hash
        })

    # 获取可选的自定义配置
    persona = body.get("persona", None)
    tools_config = body.get("tools", None)
    agent_config = body.get("config", None)
    template_id = body.get("template_id", None)

    # 初始化 Agent（放到线程池执行，避免阻塞 uvicorn event loop）
    # B3: 同上——把调用方 context 带进线程池，避免回落默认生产 runtime。
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None,
        contextvars.copy_context().run,
        agent_init_service.initialize_agent,
        db,
        agent,
        persona,
        tools_config,
        agent_config,
        template_id,
    )

    _maybe_mark_configured(db, agent, mark_configured)
    _maybe_ensure_welcome_session(
        db, user=user, agent=agent, mark_configured=mark_configured,
        template_id=template_id,
    )

    return JSONResponse(content={
        "status": "success",
        "message": "Agent initialized successfully",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            **_derived_status_fields(agent),
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        },
        "details": result
    })


@router.get("/agents/{agent_id}/status")
async def get_agent_status(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent 状态

    包括 profile 文件和 VFS 目录状态
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    status_info = agent_init_service.get_agent_status(agent)

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "db_status": agent.status,
            **_derived_status_fields(agent),
            "created_at": agent.created_at.isoformat() if agent.created_at else None,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        },
        "initialization_status": status_info
    })


@router.get("/agents/{agent_id}/persona")
async def get_agent_persona(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent persona 内容
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    persona = agent_init_service.load_agent_persona(agent.hash)

    if persona is None:
        return JSONResponse(content={
            "status": "not_found",
            "message": "Persona file not found, agent may not be initialized"
        })

    return JSONResponse(content={
        "status": "success",
        "agent_hash": agent.hash,
        "persona": persona
    })


@router.get("/agents/{agent_id}/tools")
async def get_agent_tools(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent 工具配置
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    tools = agent_init_service.load_agent_tools(agent.hash)

    if tools is None:
        return JSONResponse(content={
            "status": "not_found",
            "message": "Tools config not found, agent may not be initialized"
        })

    return JSONResponse(content={
        "status": "success",
        "agent_hash": agent.hash,
        "tools": tools
    })


@router.get("/agents/{agent_id}/config")
async def get_agent_config(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent 配置
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    config = agent_init_service.load_agent_config(agent.hash)

    if config is None:
        return JSONResponse(content={
            "status": "not_found",
            "message": "Config file not found, agent may not be initialized"
        })

    return JSONResponse(content={
        "status": "success",
        "agent_hash": agent.hash,
        "config": config
    })


@router.put("/agents/{agent_id}/config")
async def update_agent_config(
    agent_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """
    更新 Agent 配置（persona, style, tools）

    支持更新：
    - persona: Agent 人设（Markdown 格式）
    - style: 回复风格（professional, friendly, casual, formal, creative）
    - tools: 工具配置 {"enabled": [...], "disabled": [...]}

    配置更新后会自动重新加载
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    if agent.status != "initialized":
        raise HTTPException(status_code=400, detail="Agent must be initialized before updating config")

    body = await request.json()

    results = {}
    errors = []

    # 更新 persona
    if "persona" in body:
        persona_content = body["persona"]
        if agent_init_service.save_agent_persona(agent.hash, persona_content):
            results["persona"] = "updated"
        else:
            errors.append("Failed to save persona: content cannot be empty")

    # 更新 style
    if "style" in body:
        success, error = agent_init_service.save_agent_config(agent.hash, {"style": body["style"]})
        if success:
            results["style"] = "updated"
        else:
            errors.append(error)

    # 更新 tools
    if "tools" in body:
        tools_config = body["tools"]
        success, error = agent_init_service.save_agent_tools(agent.hash, tools_config)
        if success:
            results["tools"] = "updated"
        else:
            errors.append(error)

    # 如果有任何错误，返回部分成功状态
    if errors:
        return JSONResponse(
            status_code=400,
            content={
                "status": "partial_success",
                "results": results,
                "errors": errors
            }
        )

    # 重新加载配置
    updated_config = agent_init_service.reload_agent_config(agent.hash)

    # 更新数据库中的 updated_at
    agent.updated_at = datetime.utcnow()
    db.commit()

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "updated_at": agent.updated_at.isoformat() if agent.updated_at else None
        },
        "results": results,
        "config": updated_config
    })


@router.get("/agents/{agent_id}/style")
async def get_agent_style(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent 回复风格
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    config = agent_init_service.load_agent_config(agent.hash)
    style = config.get("style", "professional") if config else "professional"

    return JSONResponse(content={
        "status": "success",
        "agent_hash": agent.hash,
        "style": style,
        "available_styles": agent_init_service.VALID_STYLES
    })


# ==========================================
# Agent Session 管理
# ==========================================

@router.get("/agents/{agent_id}/sessions")
async def list_agent_sessions(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0)
):
    """
    列出 Agent 的会话记录
    """
    agent = _get_owned_agent(db, agent_id=agent_id, user_id=user.id)

    # 获取会话记录（使用 ConversationSession 表）
    from models.database import ConversationSession

    sessions = db.query(ConversationSession).filter(
        ConversationSession.user_id == user.id,
        ConversationSession.agent_hash == agent.hash
    ).order_by(ConversationSession.updated_at.desc()).offset(offset).limit(limit).all()

    return JSONResponse(content={
        "status": "success",
        "sessions": [
            {
                "id": session.id,
                "session_id": session.session_id,
                "topic": session.topic,
                "message_count": session.message_count,
                "created_at": session.created_at.isoformat() if session.created_at else None,
                "updated_at": session.updated_at.isoformat() if session.updated_at else None,
                "is_archived": session.is_archived
            }
            for session in sessions
        ],
        "total": len(sessions)
    })


# ==========================================
# 用户信息
# ==========================================

@router.get("/user")
async def get_console_user(
    user: User = Depends(get_current_user)
):
    """
    获取控制台用户信息
    """
    return JSONResponse(content={
        "status": "success",
        "user": {
            "id": user.id,
            "username": user.username,
            "is_admin": user.is_admin,
            "created_at": user.created_at.isoformat() if user.created_at else None
        }
    })


# ==========================================
# Templates
# ==========================================

@router.get("/templates")
async def get_persona_templates(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """
    获取 persona 预设模板列表（Q21/L11：加登录鉴权，匿名不再可枚举模板清单）
    """
    from services.template_manager import TemplateManager
    templates = TemplateManager.list_templates(db)

    return JSONResponse(content={
        "status": "success",
        "templates": templates
    })


@router.get("/tools")
async def get_available_tools(user: User = Depends(get_current_user)):
    """
    获取可用工具列表（带分组）（Q21/L11：加登录鉴权，匿名不再可枚举工具清单）
    """
    # 定义工具分组
    tool_groups = [
        {
            "id": "file",
            "name": "文件操作",
            "tools": [
                {"id": "file_read", "name": "读取文件", "description": "读取 VFS 中的文件内容"},
                {"id": "file_write", "name": "写入文件", "description": "向 VFS 写入文件内容"},
                {"id": "file_list", "name": "列出文件", "description": "列出目录中的文件"},
                {"id": "file_delete", "name": "删除文件", "description": "删除 VFS 中的文件"}
            ]
        },
        {
            "id": "execution",
            "name": "代码执行",
            "tools": [
                {"id": "bash", "name": "Bash 命令", "description": "执行 bash 命令"},
                {"id": "python_background", "name": "Python 后台任务", "description": "启动后台 Python 任务"},
                {"id": "python_task_list", "name": "任务列表", "description": "列出后台任务"},
                {"id": "python_task_stop", "name": "停止任务", "description": "停止后台任务"},
                {"id": "python_task_output", "name": "获取任务输出", "description": "获取后台任务输出"}
            ]
        },
        {
            "id": "search",
            "name": "搜索与网络",
            "tools": [
                {"id": "web_search", "name": "网页搜索", "description": "搜索网页内容"}
            ]
        },
        {
            "id": "session",
            "name": "会话管理",
            "tools": [
                # T03a：提醒的标准注册名是 create_cron_job；历史旧名只在
                # services/tool_registry.py 里作为兼容别名，工具目录只暴露标准名。
                {"id": "create_cron_job", "name": "定时提醒", "description": "设置定时提醒（标准工具名）"},
                {"id": "list_reminders", "name": "列出提醒", "description": "列出所有提醒"},
                {"id": "cancel_reminder", "name": "取消提醒", "description": "取消定时提醒"},
                {"id": "end_conversation", "name": "结束对话", "description": "结束当前对话"},
                {"id": "edit", "name": "编辑文件", "description": "精确替换文件中的字符串"},
                {"id": "list_conversations", "name": "列出对话", "description": "列出历史对话"},
                {"id": "load_conversation", "name": "加载对话", "description": "加载历史对话"},
                {"id": "generate_summary", "name": "生成摘要", "description": "生成对话摘要"},
                {"id": "search_sessions", "name": "搜索会话", "description": "搜索历史会话"},
                {"id": "auto_suggest_session", "name": "自动建议", "description": "自动建议相关会话"}
            ]
        },
        {
            "id": "subagent",
            "name": "子Agent",
            "tools": [
                {"id": "spawn_subagent", "name": "启动子Agent", "description": "启动子 Agent 处理任务"},
                {"id": "list_subagent_roles", "name": "列出角色", "description": "列出可用的子 Agent 角色"}
            ]
        },
        {
            "id": "utility",
            "name": "实用工具",
            "tools": [
                {"id": "create_share_link", "name": "创建分享链接", "description": "创建文件分享链接"},
                {"id": "generate_totp", "name": "生成 TOTP", "description": "生成一次性密码"},
                {"id": "render_ui", "name": "交互卡片", "description": "在网页聊天中展示可交互的题目卡/图表"}
            ]
        }
    ]

    return JSONResponse(content={
        "status": "success",
        "tool_groups": tool_groups,
        "available_styles": agent_init_service.VALID_STYLES
    })


# ==========================================
# 公共配置 API
# ==========================================

# Q19/C6：显式白名单 —— 原实现是「含 SECRET/KEY/PASSWORD 关键字的黑名单」，
# 导致 DATABASE_URL（含 MySQL 口令）、SETUP_TOKEN、MYSQL_USER/HOST 等被匿名读走。
# 现在只回显这些明确安全的特性开关 / 模型名 / 公开域名，永不回显 *_URL / *_TOKEN。
_PUBLIC_CONFIG_WHITELIST = (
    "DEBUG",
    "FECLAW_PUBLIC_URL",
    "FECLAW_SUBDOMAIN_ENABLED",
    "FECLAW_CDN_DOMAIN",
    "FECLAW_API_DOMAIN",
    "FECLAW_STATIC_DOMAIN",
    "OAUTH_ENABLED",
    "OAUTH_PROVIDER_NAME",
    "DEFAULT_LLM_PROVIDER",
    "DEFAULT_LLM_MODEL",
    "DEFAULT_VISION_MODEL",
    "DEFAULT_EMBEDDING_MODEL",
    "MAIN_TEXT_MODEL",
    "MAIN_VISION_MODEL",
    "MAIN_EMBEDDING_MODEL",
    "VISION_SPEED_MODEL",
    "VISION_HEAVY_MODEL",
    "TTS_MODEL",
    "AGENT_LLM_MODEL",
    "DEFAULT_SEARCH_ENGINE",
    "TOTP_STRICT_OWNERSHIP",
    "SANDBOX_MAX_CONCURRENT",
    "MAX_UPLOAD_SIZE",
    "ALLOWED_EXTENSIONS",
    "STATIC_SITE_MAX_SIZE",
    "FUSE_ENABLED",
    "SESSION_MEMORY_ENABLED",
)

@router.get("/public-config")
async def get_public_config():
    """
    返回非敏感配置，方便前端读取

    Q19/C6：改为显式白名单，只回显列出的字段；
    永不回显 DATABASE_URL / SETUP_TOKEN / 任何 *_TOKEN / *_SECRET / *_KEY / *_PASSWORD。
    """
    config_data = {}
    for field_name in _PUBLIC_CONFIG_WHITELIST:
        value = getattr(settings, field_name, None)
        if callable(value):
            continue
        try:
            json.dumps(value)
        except (TypeError, ValueError):
            continue
        config_data[field_name] = value

    return JSONResponse(content={
        "status": "success",
        "config": config_data
    })
