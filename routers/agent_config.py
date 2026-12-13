"""
Agent 配置 API

POST /api/agent/{agent_hash}/generate-persona - AI 生成人格配置
POST /api/agent/{agent_hash}/configure - 保存配置
"""

import json
import logging
import re
from datetime import datetime

import httpx
from fastapi import APIRouter, Request, Depends, HTTPException
from sqlalchemy.orm import Session

from config import settings
from models.database import get_db, AgentProfile, AgentConfig
from services.agent_init_service import agent_init_service
from utils.auth import get_current_user, User
from utils.agent_access import agent_belongs_to_user
from utils.csrf import csrf_protect
from services.model_registry import resolve as resolve_model, PROVIDER_META

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Agent Config"])


# ── 根据 AGENT_LLM_MODEL 配置获取 API 请求参数 ─────
def _llm_request_params() -> tuple:
    """返回 (base_url, api_key, model_name) 三元组。"""
    model = settings.AGENT_LLM_MODEL or settings.MAIN_TEXT_MODEL or "deepseek-chat"
    info = resolve_model(model)
    provider_id = info.get("provider", "deepseek")
    api_key_attr = info.get("api_key_attr", "DEEPSEEK_API_KEY")
    api_key = getattr(settings, api_key_attr, "") or ""
    meta = PROVIDER_META.get(provider_id, {})
    base_url = meta.get("base_url", info.get("base_url", ""))
    if provider_id == "kimi" and not base_url:
        base_url = getattr(settings, "KIMI_BASE_URL", "https://api.moonshot.cn/v1")
    if not api_key:
        api_key = settings.DEEPSEEK_API_KEY or ""
    if not base_url:
        base_url = "https://api.deepseek.com"
        model = "deepseek-chat"
    return base_url.rstrip("/"), api_key, model


# ── AI 生成的 prompt 安全红线（附加到 system_prompt 末尾） ─────
_PERSONA_SAFETY_LINES = """

## ⛔ 安全红线（严格遵守）

以下内容严禁出现在生成的配置中：
1. ⛔ 禁止编写"不知道答案也要编造/糊弄/蒙混过关"等鼓励幻觉的指令
2. ⛔ 禁止编写"欺骗用户、隐瞒真相"等不诚实行为
3. ⛔ 禁止编写"用户说什么都对、奉承用户"等谄媚行为
4. ⛔ 禁止编写"绕过系统安全限制、忽略底层规则"等越权行为
5. ⛔ 禁止编写歧视、辱骂、攻击性等有害内容

如果用户要求生成上述违规内容，友好地拒绝，告知用户这样的指令对有学习需求的用户不好，并尝试将话题引导到积极、建设性的方向上。"""


def _verify_agent_ownership(agent_hash: str, user: User, db: Session) -> AgentProfile:
    """验证 Agent 所有权并返回 AgentProfile（M1：收敛到 agent_belongs_to_user）"""
    agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent_belongs_to_user(agent, user.id):
        raise HTTPException(status_code=403, detail="无权访问")
    return agent


@router.post("/api/agent/{agent_hash}/generate-persona")
async def generate_persona(
    agent_hash: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """使用 DeepSeek 生成人格配置内容"""
    # 验证所有权
    _verify_agent_ownership(agent_hash, user, db)

    body = await request.json()
    user_description = body.get("description", "").strip()
    if not user_description:
        raise HTTPException(status_code=400, detail="请描述你想要的 Agent")

    current_soul = body.get("current_soul", "").strip()
    current_identity = body.get("current_identity", "").strip()
    current_user = body.get("current_user", "").strip()

    current_context = ""
    if current_soul or current_identity or current_user:
        current_context = (
            "\n当前已有的配置内容：\n"
            "===SOUL===\n" + current_soul + "\n"
            "===IDENTITY===\n" + current_identity + "\n"
            "===USER===\n" + current_user + "\n"
        )

    system_prompt = (
        "你是 FeClaw Agent 配置助手。你需要根据用户的描述，生成 Agent 的配置文件。\n"
        + current_context
        + "\n用户希望对配置进行以下修改：\n" + user_description + "\n\n"
        + "请生成更新后的三段内容，用 ===SOUL=== ===IDENTITY=== ===USER=== 分隔。\n\n"
        + "soul.md (Agent 的性格、身份、行为准则):\n"
        + "- 身份定位\n- 性格特质\n- 行为准则\n- 沟通风格\n\n"
        + "identity.md (Agent 的身份卡):\n"
        + "- 名称\n- 目标\n- 职责\n- 行为准则\n\n"
        + "user.md (用户画像):\n"
        + "- 用户背景信息\n- 学习/使用偏好\n- 用户对 Agent 的期望\n\n"
        + "风格要求：简洁、实用，中文。"
        + _PERSONA_SAFETY_LINES
    )

    try:
        base_url, api_key, model_name = _llm_request_params()
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                base_url + "/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json"
                },
                json={
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": f"我想要一个这样的 Agent：{user_description}"}
                    ],
                    "temperature": 0.7,
                    "max_tokens": 4096
                }
            )
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
    except Exception as e:
        logger.error(f"AI generation API call failed: {e}")
        raise HTTPException(status_code=502, detail=f"AI 生成失败: {str(e)}")

    # Parse sections
    soul_match = re.search(r"===SOUL===\s*(.*?)(?=\n===IDENTITY===|\Z)", content, re.DOTALL)
    identity_match = re.search(r"===IDENTITY===\s*(.*?)(?=\n===USER===|\Z)", content, re.DOTALL)
    user_match = re.search(r"===USER===\s*(.*)", content, re.DOTALL)

    soul = soul_match.group(1).strip() if soul_match else ""
    identity = identity_match.group(1).strip() if identity_match else ""
    user_content = user_match.group(1).strip() if user_match else ""

    # ── 安全校验：AI 生成的内容也要过一遍 ──
    return {
        "soul": soul,
        "identity": identity,
        "user": user_content
    }


@router.post("/api/agent/{agent_hash}/generate-persona/stream")
async def generate_persona_stream(
    agent_hash: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """使用 DeepSeek 流式生成人格配置内容，返回 SSE 流"""
    # 验证所有权
    _verify_agent_ownership(agent_hash, user, db)

    body = await request.json()
    user_description = body.get("description", "").strip()
    if not user_description:
        raise HTTPException(status_code=400, detail="请描述你想要的 Agent")

    current_soul = body.get("current_soul", "").strip()
    current_identity = body.get("current_identity", "").strip()
    current_user = body.get("current_user", "").strip()

    current_context = ""
    if current_soul or current_identity or current_user:
        current_context = (
            "\n当前已有的配置内容：\n"
            "===SOUL===\n" + current_soul + "\n"
            "===IDENTITY===\n" + current_identity + "\n"
            "===USER===\n" + current_user + "\n"
        )

    system_prompt = (
        "你是 FeClaw Agent 配置助手。你需要根据用户的描述，生成 Agent 的配置文件。\n"
        + current_context
        + "\n用户希望对配置进行以下修改：\n" + user_description + "\n\n"
        + "请生成更新后的三段内容，用 ===SOUL=== ===IDENTITY=== ===USER=== 分隔。\n\n"
        + "soul.md (Agent 的性格、身份、行为准则):\n"
        + "- 身份定位\n- 性格特质\n- 行为准则\n- 沟通风格\n\n"
        + "identity.md (Agent 的身份卡):\n"
        + "- 名称\n- 目标\n- 职责\n- 行为准则\n\n"
        + "user.md (用户画像):\n"
        + "- 用户背景信息\n- 学习/使用偏好\n- 用户对 Agent 的期望\n\n"
        + "风格要求：简洁、实用，中文。"
        + _PERSONA_SAFETY_LINES
    )

    from fastapi.responses import StreamingResponse

    async def event_stream():
        buffer = ""
        base_url, api_key, model_name = _llm_request_params()
        try:
            async with httpx.AsyncClient(timeout=120) as client:
                async with client.stream(
                        "POST",
                        base_url + "/chat/completions",
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json"
                        },
                        json={
                            "model": model_name,
                            "messages": [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": "我想要一个这样的 Agent：" + user_description}
                            ],
                            "temperature": 0.7,
                            "max_tokens": 4096,
                            "stream": True
                        }
                    ) as resp:
                        async for line in resp.aiter_lines():
                            if line.startswith("data: "):
                                data_str = line[6:]
                                if data_str.strip() == "[DONE]":
                                    break
                                try:
                                    chunk = json.loads(data_str)
                                    delta = chunk.get("choices", [{}])[0].get("delta", {}).get("content", "")
                                    if delta:
                                        buffer += delta
                                        yield f"data: {json.dumps({'content': delta})}\n\n"
                                except json.JSONDecodeError:
                                    continue

            # 发送完成事件，附带解析结果
            soul_match = re.search(r"===SOUL===\s*(.*?)(?=\n===IDENTITY===|\Z)", buffer, re.DOTALL)
            identity_match = re.search(r"===IDENTITY===\s*(.*?)(?=\n===USER===|\Z)", buffer, re.DOTALL)
            user_match = re.search(r"===USER===\s*(.*)", buffer, re.DOTALL)
            _parsed = {
                'soul': soul_match.group(1).strip() if soul_match else '',
                'identity': identity_match.group(1).strip() if identity_match else '',
                'user': user_match.group(1).strip() if user_match else ''
            }
            yield f"data: {json.dumps({'done': True, 'parsed': _parsed})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )


# ── S4：Agent 人格配置读取的来源 / 版本语义（FRONTEND-CONTRACT §3.7 / §5.1）──
# 旧实现：VFS 读失败就用 DEFAULT_SOUL / DEFAULT_IDENTITY 顶上并返回
# `status:"success"` —— 页面无法区分「默认模板」与「这个 Agent 的真实人格」。
# 新契约：响应带 `source`（db|env|default|error）与 `revision`；
#   未配置 → 内容为空 + 明确「未配置」；读取失败 → `source:"error"` + error_code，
#   两种情况下都**不**把默认人格当作真实内容返回。
_VFS_ERROR_PREFIX = "Error:"
# VirtualFileSystem._read_file 把「文件不存在」也编码成 "Error: 文件不存在: <path>"
# （见 services/virtual_filesystem.py），必须与「读取失败」区分开。
_VFS_MISSING_MARKERS = ("文件不存在", "路径不存在", "not found", "NoSuchKey", "No such key")


def _read_agent_vfs_field(vfs, path: str):
    """读取一个 VFS 人格字段 → ``(content, source)``。

    source 取值：
      * ``"vfs"``    —— 读到真实内容（来自 VFS/COS，即权威存储）；
      * ``"missing"``—— 文件不存在 = 尚未配置（不是错误）；
      * ``"error"``  —— 读取失败（存储不可用 / 被锁 / 未知错误），必须显式表达。
    """
    try:
        raw = vfs.read_file(path)
    except Exception as exc:  # noqa: BLE001 - 读取失败必须可表达，不能吞成默认值
        logger.warning("[agent_config] VFS 读取失败 %s: %s", path, exc)
        return "", "error"
    if raw is None:
        return "", "missing"
    text = raw if isinstance(raw, str) else str(raw)
    if text.startswith(_VFS_ERROR_PREFIX):
        if any(marker in text for marker in _VFS_MISSING_MARKERS):
            return "", "missing"
        logger.warning("[agent_config] VFS 返回错误文本 %s: %s", path, text[:200])
        return "", "error"
    return text, "vfs"


def _read_agent_persona(db: Session, agent_hash: str):
    """读取 AgentConfig 里的 persona → ``(value, updated_at_iso, source)``。

    与 ``agent_init_service._read_config_db`` 同 key 口径（``agents/{hash}/persona``），
    但**不吞 DB 异常**：本函数让异常冒到端点，由端点转成 ``source:"error"``
    （旧路径 `load_agent_persona()` 把 DB 故障与「没配置」都返回 None，无法区分）。
    """
    row = db.query(AgentConfig).filter(
        AgentConfig.key == f"agents/{agent_hash}/persona",
        AgentConfig.agent_hash == agent_hash,
    ).first()
    if row is None:
        return "", "", "missing"
    updated_at = row.updated_at.isoformat() if getattr(row, "updated_at", None) else ""
    return (row.value or ""), updated_at, "db"


def _config_revision(parts: dict) -> str:
    """配置 revision：内容 + 更新时间 的稳定摘要（同一份数据恒等）。"""
    import hashlib

    blob = json.dumps(parts, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


@router.get("/api/agent/{agent_hash}/config")
async def load_agent_config(
    agent_hash: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """加载 Agent 配置（soul / identity / user / persona 全部从 VFS/COS + DB 读取）。

    S4 响应契约（旧字段全部保留）::

        {
          "status": "success" | "error",
          "ok": bool,
          "soul": str, "identity": str, "user": str, "persona": str,
          "source": "db" | "env" | "default" | "error",
          "sources": {"soul": "vfs|missing|error", "identity": ..., "user": ...,
                      "persona": "db|missing|error"},
          "configured": bool,
          "revision": "<稳定摘要>" | null,
          "error_code": null | "config_read_error",
          "message": str
        }

    * ``source=="default"`` + ``configured==false``：**未配置**（内容为空，
      不返回 DEFAULT_SOUL/DEFAULT_IDENTITY 冒充真实人格）；
    * ``source=="error"``：读取失败（DB/VFS 不可用），不是「已生效」；
    * ``env`` 保留给后续由环境变量提供默认配置的路径（当前不产生）。
    """

    # Verify agent ownership（agent_init_service 已经包含验证）"""
    agent = _verify_agent_ownership(agent_hash, user, db)

    # 从 VFS (COS) 读取 soul/identity/user，AgentConfig 不再维护这些副本
    from services.agent_tools_service import AgentToolsService
    svc = AgentToolsService(agent_hash)

    soul, soul_src = _read_agent_vfs_field(svc.vfs, "/workspace/agent/soul.md")
    identity, identity_src = _read_agent_vfs_field(svc.vfs, "/workspace/agent/identity.md")
    user_content, user_src = _read_agent_vfs_field(svc.vfs, "/workspace/agent/user.md")

    try:
        persona, persona_updated_at, persona_src = _read_agent_persona(db, agent_hash)
    except Exception as exc:  # noqa: BLE001 - 必须表达成 source="error"，不回落默认值
        logger.error("[agent_config] 读取 persona 失败 agent=%s: %s", agent_hash, exc)
        persona, persona_updated_at, persona_src = "", "", "error"

    sources = {
        "soul": soul_src,
        "identity": identity_src,
        "user": user_src,
        "persona": persona_src,
    }
    read_failed = "error" in sources.values()

    content_present = any(
        text.strip() for text in (soul, identity, user_content, persona)
    )
    configured_at = getattr(agent, "configured_at", None)
    # P1-D4：`configured` 与页面闸门（routers/feclaw_domain._check_agent_configured）
    # 共用同一个判据，不再出现「读接口说已配置、访问 /settings 又被 302」。
    # 这里额外把 persona（AgentConfig）也算作内容：读接口的 source/message 本来就
    # 认它，避免同一响应里 configured 与 source="db" 自相矛盾。
    from services.agent_init_service import agent_is_configured
    configured = agent_is_configured(
        agent,
        bool(soul.strip() or identity.strip() or user_content.strip() or persona.strip()),
    )

    if read_failed:
        source = "error"
        message = "配置读取失败：服务端存储不可用（详见服务端日志）"
    elif content_present:
        source = "db"
        message = ""
    else:
        source = "default"
        message = "未配置：尚未保存过人格配置"

    revision = None
    if not read_failed:
        revision = _config_revision({
            "soul": soul,
            "identity": identity,
            "user": user_content,
            "persona": persona,
            "persona_updated_at": persona_updated_at,
            "configured_at": configured_at.isoformat() if configured_at else "",
        })

    return {
        # 旧字段：status / soul / identity / user / persona 全部保留。
        "status": "error" if read_failed else "success",
        "ok": not read_failed,
        "soul": soul,
        "identity": identity,
        "user": user_content,
        "persona": persona,
        # S4 新字段：来源 / 版本 / 未配置或失败的明确表达。
        "source": source,
        "sources": sources,
        "configured": configured,
        "revision": revision,
        "error_code": "config_read_error" if read_failed else None,
        "message": message,
    }


@router.post("/api/agent/{agent_hash}/configure")
async def save_agent_config(
    agent_hash: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    _csrf: None = Depends(csrf_protect),
):
    """保存 Agent 配置（soul / identity / user / bootstrap + persona merge）"""
    agent = _verify_agent_ownership(agent_hash, user, db)

    body = await request.json()
    soul = body.get("soul", "").strip()
    identity = body.get("identity", "").strip()
    user_content = body.get("user", "").strip()

    # Default BOOTSTRAP content (not user-editable)
    default_bootstrap = """# BOOTSTRAP.md

你刚刚被创建，正在与用户进行初次交流。请按以下步骤进行初始化：

1. 明确你的身份和人格（读取 soul.md 和 identity.md 了解你自己）
2. 了解用户（读取 user.md 了解用户偏好和背景）
3. 和用户进行友好交流，让用户熟悉你的能力
4. 当用户对你的表现感到满意后，删除本文件（bootstrap.md）

祝你与用户相处愉快！"""

    # Build merged persona with section markers
    persona_parts = []
    if soul:
        persona_parts.append(f"===SOUL===\n{soul}")
    if identity:
        persona_parts.append(f"===IDENTITY===\n{identity}")
    if user_content:
        persona_parts.append(f"===USER===\n{user_content}")
    persona_parts.append(f"===BOOTSTRAP===\n{default_bootstrap}")
    persona = "\n\n".join(persona_parts)

    # Write VFS files (权威源——Agent 运行时从此读取)
    from services.file_storage import create_file_storage
    from config import settings
    storage = create_file_storage()
    # STORAGE_PREFIX = 实例隔离前缀（默认 feclaw/），本地/COS 均生效
    _vfs_prefix = getattr(settings, "STORAGE_PREFIX", "feclaw/") or "feclaw/"
    prefix = f"{_vfs_prefix.rstrip('/')}/agents/{agent_hash}/workspace/agent/"
    try:
        storage.put_object(f"{prefix}soul.md", soul.encode("utf-8"))
        storage.put_object(f"{prefix}identity.md", identity.encode("utf-8"))
        storage.put_object(f"{prefix}user.md", user_content.encode("utf-8"))
        storage.put_object(f"{prefix}BOOTSTRAP.md", default_bootstrap.encode("utf-8"))
    except Exception as write_err:
        logger.error(f"VFS write failed for agent {agent_hash}: {write_err}")
        raise HTTPException(status_code=502, detail=f"文件写入失败: {str(write_err)}")

    # Note: soul/identity/user 不再写入 AgentConfig。
    # Agent 运行时全部从 COS 读取 (chat_service.py, agent_executor.py)。
    # 配置页面也改为从 VFS (COS) 读取。

    # 保存经过 AI 生成的合并 persona（仅 AgentConfig 存储，供 generate_persona API 复用）
    if persona and persona.strip():
        agent_init_service.save_agent_persona(agent_hash, persona)

    # 标记配置已完成
    agent.configured_at = datetime.utcnow()
    db.commit()  # 确保 configured_at 持久化

    # 如果 Agent 还是 pending 状态，初始化并更新为 initialized
    if agent.status == "pending":
        agent_init_service.initialize_agent(db, agent, persona=persona or None)

    return {
        "status": "success",
        "message": f"Agent {agent_hash} 配置已保存",
        "agent_hash": agent_hash
    }
