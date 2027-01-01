"""
FeClaw 流式聊天路由

POST /api/chat/stream - 流式聊天 (SSE)
WS /api/chat/ws - 流式聊天 (WebSocket)
GET /api/chat/sessions - 获取会话列表
GET /api/chat/sessions/{session_id} - 获取会话详情
DELETE /api/chat/sessions/{session_id} - 删除会话
"""
import json
import asyncio
import logging
import hashlib
import re
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer
from typing import Any, Dict, Optional, List, Union
from datetime import datetime

from sqlalchemy.orm import Session
from models.database import SessionLocal, get_db
from config import settings
from routers.feclaw_domain import extract_hash_from_host
from services.web_channel_service import (
    AgentNotSpecifiedError,
    AgentOwnershipError,
    SessionNotFoundError,
    WebChannelService,
    subscribe_run_events,
)
from utils.agent_access import (
    get_agent_scoped_user_id,
    require_totp_scope,
    extract_agent_token,
    totp_scoped_agent_hash,
    resolve_user_id_from_token,
    agent_belongs_to_user,
)
from utils.csrf import csrf_protect, check_ws_origin


router = APIRouter(tags=["FeClaw Chat"])


# ========== 请求模型 ==========

# /api/chat/stream 允许的渠道白名单（Gen 2 channel-driven 路由）
# - 所有 classic / IM 路径都要求显式 `channel`，`wechat` 由 routers/wechat.py 接管，与 SSE 路由隔离
ALLOWED_STREAM_CHANNELS = {"web", "mobile"}

# R5b/T06：client_request_id 是**客户端可重试的稳定意图 ID**（最长 64，无空白）。
_CLIENT_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


class FileAttachment(BaseModel):
    """多附件请求里的单个文件（VFS 路径 + 原始文件名）。"""

    model_config = ConfigDict(extra="forbid")

    path: str
    name: Optional[str] = None


class ChatRequest(BaseModel):
    """聊天请求"""

    model_config = ConfigDict(extra="forbid")

    content: str
    session_id: Optional[str] = None
    image_url: Optional[str] = None  # 图片 URL（支持 base64 data URL）
    file_path: Optional[str] = None  # 文件 VFS 路径（前端上传后）
    file_name: Optional[str] = None  # 原始文件名
    # 多附件（新前端使用；旧单槽字段保留兼容）。每项与 image_url 支持形式一致。
    images: Optional[List[str]] = None
    files: Optional[List[FileAttachment]] = None
    group_id: Optional[str] = None  # 群聊 ID（P0-2 fix：非空时走群聊逻辑）
    channel: str = Field(..., min_length=1)  # 白名单 {web, mobile}
    agent_hash: str = Field(..., min_length=1)  # body 优先于同名 query 参数
    # R5b/T06：可选幂等键。缺省=None **完整保留旧客户端行为**（无自动重试去重保障）。
    client_request_id: Optional[str] = Field(default=None, max_length=64)
    # WebChat 模型/思考强度滑块：本轮显式覆盖（不传则用 agent 级 Web 设置）
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None  # off | low | high | max
    # 「重新生成」：复用会话里最后一条 user 消息，删除其后旧的 assistant 消息，
    # 用新 run 重新调用模型（仅 classic 私聊 + web/mobile）。缺省 False 保持旧行为。
    regenerate: bool = False

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value):
        if value is None:
            return None
        from services.web_model_settings import canonical_model
        canon = canonical_model(value)
        if canon is None:
            raise ValueError(f"未知或不支持的模型: {value}")
        return canon

    @field_validator("reasoning_effort")
    @classmethod
    def _validate_reasoning_effort(cls, value):
        if value is None:
            return None
        text = str(value).strip().lower()
        if text not in ("off", "low", "high", "max"):
            raise ValueError(f"非法思考强度: {value}")
        return text


class WebSettingsUpdateRequest(BaseModel):
    """PUT /api/chat/web-settings 请求体。"""

    model_config = ConfigDict(extra="forbid")

    agent_hash: str = Field(..., min_length=1)
    model: str = Field(..., min_length=1)
    reasoning_effort: str = Field(..., min_length=1)


def normalize_chat_request_attachments(request: "ChatRequest"):
    """把 ChatRequest 的旧单槽 / 新列表附件归一化为 ``(images, files)``。

    超限转成 400（JSON detail 为中文可读文案）。所有入口共用同一函数。
    """
    from services.attachment_limits import AttachmentLimitError, normalize_attachments

    try:
        return normalize_attachments(
            image_url=request.image_url,
            images=request.images,
            file_path=request.file_path,
            file_name=request.file_name,
            files=request.files,
        )
    except AttachmentLimitError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class SessionResponse(BaseModel):
    """会话响应"""
    session_id: str
    message_count: int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    topic: Optional[str] = None
    # S6（§3.16 / §5.2）：渠道与正文由服务端拆好，前端不再把 `[web]/[mobile]` 当前正文。
    channel: Optional[str] = None
    topic_display: Optional[str] = None
    last_message: Optional[str] = None
    agent_id: Optional[str] = None
    agent_name: Optional[str] = None
    type: str = "private"
    group_name: Optional[str] = None
    agent_hash: Optional[str] = None
    agent_mode: Optional[str] = None


class CreateSessionRequest(BaseModel):
    """创建会话请求（Mobile 一对一场景：创建 Agent 后立即创建 Session）"""
    agent_hash: str
    # 可选：会话主题。Mobile 端通常不传，前端按空 topic 显示占位文案。
    topic: Optional[str] = None
    # 可选渠道：默认 mobile（兼容既有 Mobile 调用方）；Web 新建对话传 "web"，
    # 否则后续 /api/chat/stream(channel=web) 会因 topic 前缀不匹配拒绝该会话。
    channel: Optional[str] = None


class CreateSessionResponse(BaseModel):
    """创建会话响应"""
    session_id: str
    topic: Optional[str] = None
    created_at: Optional[datetime] = None
    agent_hash: str


class MessageResponse(BaseModel):
    """消息响应"""
    role: str
    content: str
    timestamp: Optional[str] = None
    images: Optional[List[Dict[str, Any]]] = None
    files: Optional[List[Dict[str, Any]]] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    # WebChat 有序时间线块（旧消息无该字段 → null；前端按缺失走 legacy 渲染）
    blocks: Optional[List[Dict[str, Any]]] = None
    message_id: Optional[str] = None
    ui: Optional[Dict[str, Any]] = None
    ui_state: Optional[Dict[str, Any]] = None

    @model_serializer(mode="wrap")
    def _omit_empty_blocks(self, handler):
        """老消息（无 blocks）序列化形状不变：不额外输出 blocks: null。"""
        data = handler(self)
        if isinstance(data, dict) and data.get("blocks") is None:
            data.pop("blocks", None)
        return data


class UISubmitRequest(BaseModel):
    """GenUI 卡片提交请求"""
    model_config = ConfigDict(extra="forbid")
    choice: Union[str, List[str]]


class SessionDetailResponse(BaseModel):
    """会话详情响应"""
    session_id: str
    message_count: int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    topic: Optional[str] = None
    # S6（§3.16 / §5.2）：同列表项，渠道与正文由服务端派生。
    channel: Optional[str] = None
    topic_display: Optional[str] = None
    agent_id: Optional[str] = None
    agent_name: Optional[str] = None
    type: str = "private"
    group_name: Optional[str] = None
    agent_hash: Optional[str] = None
    agent_mode: Optional[str] = None
    messages: List[MessageResponse] = Field(default_factory=list)


def _message_content_as_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    try:
        return json.dumps(content, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(content)


def _parse_session_messages(session) -> List[Dict[str, Any]]:
    try:
        parsed = json.loads(session.messages or "[]")
        return parsed if isinstance(parsed, list) else []
    except (TypeError, json.JSONDecodeError):
        return []


def _derive_message_id(msg: Dict[str, Any]) -> str:
    """稳定 message_id：已有则用；旧消息无 id 时按内容派生确定性 id。"""
    mid = msg.get("message_id")
    if isinstance(mid, str) and mid:
        return mid
    raw = json.dumps(
        {k: msg.get(k) for k in ("role", "timestamp", "content")},
        ensure_ascii=False, sort_keys=True, default=str,
    )
    return "legacy_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _ui_states_from_chat_history(db: Session, session_id: str,
                                 agent_hash: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """从 ChatHistory.meta 收集已提交的 ui_state（按 message_id 索引）。"""
    from models.database import ChatHistory

    q = db.query(ChatHistory).filter(ChatHistory.session_id == session_id)
    if agent_hash:
        q = q.filter(ChatHistory.agent_hash == agent_hash)
    states: Dict[str, Dict[str, Any]] = {}
    for row in q.all():
        meta = row.meta if isinstance(row.meta, dict) else None
        if not meta:
            continue
        mid = meta.get("message_id")
        st = meta.get("ui_state")
        if isinstance(mid, str) and isinstance(st, dict) and st.get("submitted"):
            states[mid] = st
    return states


def _enrich_messages_with_ui(db: Session, messages: List[Dict[str, Any]],
                             session_id: str, agent_hash: Optional[str] = None
                             ) -> List[Dict[str, Any]]:
    """补充稳定 message_id；有 ui 的消息补 ui_state（已提交则状态，否则 null）。"""
    states = _ui_states_from_chat_history(db, session_id, agent_hash)
    out: List[Dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        item = dict(msg)
        mid = _derive_message_id(item)
        item["message_id"] = mid
        if item.get("ui"):
            st = states.get(mid) or item.get("ui_state")
            item["ui_state"] = st if isinstance(st, dict) and st.get("submitted") else None
        out.append(item)
    return out


def _iter_choice_blocks(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    blocks = spec.get("blocks") if isinstance(spec, dict) else None
    out: List[Dict[str, Any]] = []

    def _walk(nodes):
        if not isinstance(nodes, list):
            return
        for n in nodes:
            if not isinstance(n, dict):
                continue
            if n.get("type") == "choice":
                out.append(n)
            if isinstance(n.get("children"), list):
                _walk(n["children"])

    _walk(blocks if isinstance(blocks, list) else [])
    return out


# ── R5b/T06：接受幂等预订（必须先于下载 / OCR / VFS / 模型）───────────────

def _execution_store():
    """按 §A.7 规则用**模块级 ``SessionLocal`` 的当前绑定**构造 ExecutionStore。

    绝不直接取 ``runtime.db.session_factory``：这样 ``tests/conftest.py::real_db``
    对模块级名字的 patch 仍然生效（否则会出现两库分裂），无 runtime 时回落默认适配。
    """
    from models import database as _database
    from services.execution_store import ExecutionStore

    return ExecutionStore(lambda: _database.SessionLocal())


def request_fingerprint_payload(request: "ChatRequest") -> Dict[str, Any]:
    """请求的**稳定规范描述符**（交给 ExecutionStore 做 sha256 指纹）。

    刻意**不含** ``session_id``：C4 明确要求「重试检索身份键不包含客户端尚未获知的
    session_id」，否则首次建会话后重试就永远命不中。原图 data URL 只算 hash，不落原串。
    """
    def _digest(value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        return hashlib.sha256(str(value).encode("utf-8")).hexdigest()

    payload = {
        "v": 1,
        "agent_hash": request.agent_hash,
        "channel": request.channel,
        "group_id": request.group_id,
        "content": request.content,
        "image_sha256": _digest(request.image_url),
        "file_path": request.file_path,
        "file_name": request.file_name,
        "model": request.model,
        "reasoning_effort": request.reasoning_effort,
        "regenerate": bool(getattr(request, "regenerate", False)),
    }
    # 多附件幂等摘要：旧客户端（只用单槽字段）的 payload 形状逐字不变；
    # 新列表字段参与指纹（图片同样只存 sha256，不落 data URL 原串）。
    if request.images:
        payload["images_sha256"] = [
            _digest(str(item)) for item in request.images if item
        ]
    if request.files:
        payload["files"] = [
            {"path": item.path, "name": item.name}
            for item in request.files if getattr(item, "path", None)
        ]
    return payload


def _sse(event: str, payload: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def accept_chat_request(
    *,
    user_id: int,
    agent_hash: str,
    channel: str,
    client_request_id: str,
    request: "ChatRequest",
    resolve_session,
    budget_limit: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """接受事务：幂等预订先于任何下载 / OCR / VFS / 模型 / 积分。

    * 同 ID 同 payload → 返回已有 run（``deduplicated=True``），**不建会话、不下载、
      不调模型**。
    * 同 ID 异 payload → :class:`HTTPException` 409，**在返回 StreamingResponse 之前**。
    * 新建 → 先解析/创建会话并把它绑定到 run，然后原子保留 run（唯一键）。

    ``resolve_session`` 是「找/建会话」的注入点（返回 session_id）；它只做 DB 写入，
    不含任何外部副作用。本函数**不**调用 ChatService / 模型 / 下载。
    """
    from services.execution_store import RequestConflict
    from services.execution_store import _fingerprint as _payload_fingerprint

    payload = request_fingerprint_payload(request)
    store = _execution_store()

    # ① 只读预检：同 ID 已有 run 时绝不产生任何会话/下载/模型副作用。
    existing = store.get_by_request(
        user_id=user_id, agent_hash=agent_hash, channel=channel,
        client_request_id=client_request_id,
    )
    if existing is not None:
        if existing.request_hash != _payload_fingerprint(payload):
            raise HTTPException(
                status_code=409,
                detail="client_request_id 已用于不同 payload 的请求（同 ID 异 payload）",
            )
        return {
            "run_id": existing.run_id,
            "state": existing.state,
            # 重连/恢复用：claim 需要 expected_version（created 的 run 初始为 1）。
            "version": existing.version,
            "session_id": existing.session_id,
            "outcome": existing.outcome,
            "error_code": existing.error_code,
            "history_persisted": existing.history_persisted,
            "client_request_id": client_request_id,
            "deduplicated": True,
        }

    # ② 新建：先「找/建会话并绑定 run」，再原子保留 run（唯一键）→ commit。
    session_id = resolve_session()
    try:
        accepted = store.accept_run(
            user_id=user_id, agent_hash=agent_hash, channel=channel,
            client_request_id=client_request_id,
            request_payload=payload,
            session_id=session_id,
            budget_limit=budget_limit,
        )
    except RequestConflict as exc:
        raise HTTPException(
            status_code=409,
            detail="client_request_id 已用于不同 payload 的请求（同 ID 异 payload）",
        ) from exc

    return {
        "run_id": accepted.run_id,
        "state": accepted.state,
        "version": 1,          # accept_run 新建行的初始 version
        "session_id": session_id,
        "outcome": None,
        "error_code": None,
        "history_persisted": None,
        "client_request_id": client_request_id,
        # 并发下别人先建好：本次按幂等命中处理，不再执行第二次。
        "deduplicated": not accepted.created,
    }


def idempotent_hit_stream(run: Dict[str, Any]):
    """幂等命中的 SSE：只报告已有 run 状态，**不执行第二次模型/下载**。"""
    async def _gen():
        yield _sse("accepted", {
            "run_id": run.get("run_id"),
            "session_id": run.get("session_id"),
            "state": run.get("state"),
            "deduplicated": True,
        })
        yield _sse("done", {
            "run_id": run.get("run_id"),
            "session_id": run.get("session_id"),
            "state": run.get("state"),
            "outcome": run.get("outcome") or run.get("state"),
            "history_persisted": run.get("history_persisted"),
            "deduplicated": True,
            "usage": {},
        })

    return _gen()


# ── R5c：单进程 Runner 的路由 seam（flag 缺省关闭 → 下面的旧路径逐字不变）──

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _runner_enabled() -> bool:
    from services.run_supervisor import runner_enabled

    return runner_enabled()


def _get_run_supervisor():
    """从**本 app 的** Runtime 取 supervisor（per-app；无则 None）。"""
    from services.run_supervisor import get_supervisor

    return get_supervisor()


def _budget_limit_summary() -> Optional[Dict[str, Any]]:
    """接受事务里持久化的预算摘要（只存上限，不存花费/正文）。"""
    if not getattr(settings, "RUN_BUDGET_ENABLED", True):
        return None
    return {
        "max_tool_calls": getattr(settings, "RUN_BUDGET_MAX_TOOL_CALLS", None),
        "max_input_tokens": getattr(settings, "RUN_BUDGET_MAX_INPUT_TOKENS", None),
        "max_output_tokens": getattr(settings, "RUN_BUDGET_MAX_OUTPUT_TOKENS", None),
        "max_child_runs": getattr(settings, "RUN_BUDGET_MAX_CHILD_RUNS", None),
        "max_seconds": getattr(settings, "RUN_BUDGET_MAX_SECONDS", None),
        "max_cost_cny": getattr(settings, "RUN_BUDGET_MAX_COST_CNY", None),
    }


def _new_run_ledger(run_id: str):
    """Runner 的 RunBudgetLedger（与 ChatService._begin_run_budget 同一口径）。"""
    try:
        from services.chat_service import build_run_budget_ledger

        return build_run_budget_ledger(run_id, label="chat")
    except Exception:  # noqa: BLE001 - 预算构造失败不阻断执行（账本为 None 即旧行为）
        import logging

        logging.getLogger(__name__).error(
            "[Runner] build_run_budget_ledger failed run=%s", run_id, exc_info=True,
        )
        return None


def _build_runner_factory(
    *,
    user_id: int,
    agent_hash: str,
    channel: str,
    content: str,
    session_id: Optional[str],
    images: Optional[List[str]] = None,
    files: Optional[List[Dict[str, str]]] = None,
    message_store_flag: Optional[str],
    accepted: Dict[str, Any],
    budget_ledger: Any = None,
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    regenerate: bool = False,
    # 兼容旧调用方的单槽 kwargs（新调用用 images/files）
    image_url: Optional[str] = None,
    file_path: Optional[str] = None,
    file_name: Optional[str] = None,
):
    """构造 run task 的执行入口：**自己开会话**，绝不复用请求作用域 session。

    接受事务已把 run 绑定到 ``session_id``；这里只按同一 ``session_id`` 重新解析
    会话并驱动既有 ``WebChannelService.chat_stream``（不复制第二个执行循环）。
    下载/OCR/附件 staging 因此都归属 run，而不是藏在 HTTP 响应生成器里。
    """
    if image_url or file_path:
        from services.attachment_limits import normalize_attachments

        images, files = normalize_attachments(
            image_url=image_url, images=images,
            file_path=file_path, file_name=file_name, files=files,
        )

    def _factory():
        async def _gen():
            # §A.7：走模块级 ``SessionLocal`` 的当前绑定（real_db / runtime 委托都生效）。
            from models import database as _database

            db = _database.SessionLocal()
            try:
                service = WebChannelService(
                    db,
                    user_id=user_id,
                    agent_hash=agent_hash,
                    channel=channel,
                    message_store=message_store_flag,
                )
                async for chunk in service.chat_stream(
                    content,
                    session_id=session_id,
                    images=images,
                    files=files,
                    channel=channel,
                    accepted=accepted,
                    budget_ledger=budget_ledger,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    regenerate=regenerate,
                ):
                    yield chunk
            finally:
                db.close()

        return _gen()

    return _factory


# ── R5c commit2：断连恢复（复用本端点 + client_request_id，不新增路由）────────

_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "partial", "unknown"})
_SNAPSHOT_MAX_MESSAGES = 200
_SNAPSHOT_MAX_CONTENT = 8000


def _load_message_snapshot(
    db: Session, *, user_id: int, session_id: Optional[str]
) -> Dict[str, Any]:
    """读取**已持久化**消息快照（重连恢复的权威来源，不是本地 draft）。

    只取最近的文本快照：``role/content/timestamp/tool_calls/message_id``；附件
    仍由既有会话详情接口提供（这里不把 data URL 塞进 SSE 事件）。截断时显式
    标记 ``truncated``，不假装是完整历史。
    """
    if not session_id:
        return {"session_id": None, "messages": [], "message_count": 0,
                "truncated": False, "available": False}
    from models.database import ConversationSession

    try:
        session = db.query(ConversationSession).filter(
            ConversationSession.session_id == session_id,
            ConversationSession.user_id == int(user_id),
        ).first()
    except Exception:  # noqa: BLE001 - 快照失败不能把重连变成 500
        return {"session_id": session_id, "messages": [], "message_count": 0,
                "truncated": False, "available": False}
    if session is None:
        return {"session_id": session_id, "messages": [], "message_count": 0,
                "truncated": False, "available": False}

    messages = _parse_session_messages(session)
    total = len(messages)
    trimmed = (
        messages[-_SNAPSHOT_MAX_MESSAGES:]
        if total > _SNAPSHOT_MAX_MESSAGES else messages
    )
    projection: List[Dict[str, Any]] = []
    for msg in trimmed:
        if not isinstance(msg, dict):
            continue
        projection.append({
            "role": msg.get("role", "user"),
            "content": _message_content_as_text(msg.get("content"))[:_SNAPSHOT_MAX_CONTENT],
            "timestamp": msg.get("timestamp"),
            "tool_calls": msg.get("tool_calls"),
            "blocks": msg.get("blocks") if isinstance(msg.get("blocks"), list) else None,
            "message_id": msg.get("message_id"),
        })
    return {
        "session_id": session_id,
        "messages": projection,
        "message_count": int(session.message_count or total),
        "truncated": total > _SNAPSHOT_MAX_MESSAGES,
        "available": True,
    }


def _resume_run_stream(
    accepted_run: Dict[str, Any],
    snapshot: Dict[str, Any],
    supervisor,
    *,
    after_seq: int = 0,
):
    """重连的 SSE：先给 run 状态 + 消息快照，再跟随后续事件（不逐 token 重放）。

    已终态：直接发终态 DONE 并结束，**绝不重新执行**。
    本地仍有执行者：从当前事件末端继续订阅（不重放已看过的 token）。
    本地没有执行者且未终态：只报告状态，明确 ``run_not_running``，不双跑。
    """

    async def _gen():
        run_id = accepted_run.get("run_id")
        state = (accepted_run.get("state") or "").strip()
        outcome = (accepted_run.get("outcome") or "").strip()
        base = {
            "run_id": run_id,
            "session_id": accepted_run.get("session_id"),
            "state": state,
            "client_request_id": accepted_run.get("client_request_id"),
            "deduplicated": True,
            "resumed": True,
        }
        yield _sse("run_state", {**base, "snapshot": snapshot})

        if state in _TERMINAL_STATES:
            yield _sse("done", {
                **base,
                "outcome": outcome or state,
                "error_code": accepted_run.get("error_code"),
                "history_persisted": accepted_run.get("history_persisted"),
                "usage": {},
            })
            return

        if supervisor is not None and supervisor.has_run(run_id):
            # 只订阅后续事件：首版不承诺逐 token 重放（方案 §5.4 #3）。
            async for chunk in supervisor.subscribe(run_id, after_seq=after_seq):
                yield chunk
            return

        # 没有本地执行者且不是终态：明确报告，不重新执行也不挂着不结束。
        yield _sse("done", {
            **base,
            "outcome": "unknown",
            "error_code": (
                "cancel_requested" if state == "cancel_requested"
                else "run_not_running"
            ),
            "history_persisted": accepted_run.get("history_persisted"),
            "usage": {},
        })

    return _gen()


def _runner_reconnect_response(
    *,
    accepted_run: Dict[str, Any],
    supervisor,
    db: Session,
    user_id: int,
    target_hash: str,
    request: "ChatRequest",
    message_store_flag: Optional[str],
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    images: Optional[List[str]] = None,
    files: Optional[List[Dict[str, str]]] = None,
):
    """幂等命中（同 ID 重试/重连）的 runner 分支：不新增路由、不重复执行。"""
    run_id = accepted_run["run_id"]
    state = (accepted_run.get("state") or "").strip()
    snapshot = _load_message_snapshot(
        db, user_id=user_id, session_id=accepted_run.get("session_id"),
    )
    # 在**构造响应时**固定订阅起点：只投递这之后的新事件（不逐 token 重放）。
    # 若放进生成器里惰性计算，恢复期间新发布的事件会被一起跳过。
    after_seq = supervisor.last_seq(run_id) if supervisor is not None else 0

    # 进程重启留下的 queued run：没有执行者，可以安全 claim 一次（仍由 DB 单写者裁决）。
    if state == "queued" and supervisor is not None:
        budget_ledger = _new_run_ledger(run_id)
        factory = _build_runner_factory(
            user_id=user_id,
            agent_hash=target_hash,
            channel=request.channel,
            content=request.content,
            session_id=accepted_run.get("session_id"),
            images=images,
            files=files,
            message_store_flag=message_store_flag,
            accepted=accepted_run,
            budget_ledger=budget_ledger,
            model=model,
            reasoning_effort=reasoning_effort,
            regenerate=bool(getattr(request, "regenerate", False)),
        )
        started = supervisor.start(
            run_id,
            factory=factory,
            expected_version=int(accepted_run.get("version") or 1),
            ledger=budget_ledger,
        )
        if started.started:
            return StreamingResponse(
                subscribe_run_events(run_id), media_type="text/event-stream",
                headers=_SSE_HEADERS,
            )
        if budget_ledger is not None:
            try:
                budget_ledger.close(outcome="unknown", error_code="claim_conflict")
            except Exception:  # noqa: BLE001
                pass

    if supervisor is not None and supervisor.has_run(run_id):
        return StreamingResponse(
            _resume_run_stream(
                accepted_run, snapshot, supervisor, after_seq=after_seq,
            ),
            media_type="text/event-stream", headers=_SSE_HEADERS,
        )

    if state in {"running", "waiting_approval"}:
        # 别的执行者/进程持有 run：绝不启动第二个执行者。
        raise HTTPException(
            status_code=409,
            detail=(
                "该运行正在由其他执行者处理，本次重连不会重复执行；"
                "请稍后用同一 client_request_id 查询状态"
            ),
        )

    # 终态 / cancel_requested：只给状态与快照，绝不重新执行。
    return StreamingResponse(
        _resume_run_stream(accepted_run, snapshot, supervisor, after_seq=after_seq),
        media_type="text/event-stream", headers=_SSE_HEADERS,
    )


# S6（§3.16 / §5.2）：classic 会话把渠道标记写成 `topic` 前缀（`[web]` / `[mobile]`）。
# 前缀**不是**话题正文：展示值必须由服务端拆分，前端不再自己截/猜。
# 注意：只读 `topic`，不碰 `session.channel` 列（IM 专用），也不改 R5b 的
# accept / 幂等 / web_channel_service 的 `f"[{channel}]"` 写入契约。
_TOPIC_CHANNEL_PREFIX = re.compile(r"^\s*\[(web|mobile)\]\s*", re.IGNORECASE)


def split_topic_channel(topic: Optional[str]):
    """``topic`` → ``(channel, topic_display)``。

    - 有前缀：``channel`` 为 ``web`` / ``mobile``，``topic_display`` 为去掉前缀
      并 trim 后的正文；
    - 无前缀：``channel`` 为 ``None``，``topic_display`` 为原文（原样，不截断）。
    """
    raw = topic or ""
    match = _TOPIC_CHANNEL_PREFIX.match(raw)
    if match:
        return match.group(1).lower(), raw[match.end():].strip()
    return None, raw


def serialize_session(session, agent=None) -> SessionResponse:
    """序列化会话列表项，并携带 Agent 绑定元数据。"""
    messages = _parse_session_messages(session)
    last_message = ""
    if messages:
        last = messages[-1] if isinstance(messages[-1], dict) else {}
        last_message = _message_content_as_text(last.get("content"))[:50]
    agent_hash = session.agent_hash
    channel, topic_display = split_topic_channel(session.topic)
    return SessionResponse(
        session_id=session.session_id,
        message_count=session.message_count or 0,
        created_at=session.created_at,
        updated_at=session.updated_at,
        topic=session.topic or "[web]",
        channel=channel,
        topic_display=topic_display,
        last_message=last_message,
        agent_id=agent_hash,
        agent_name=(agent.name if agent else None),
        type="private",
        group_name=None,
        agent_hash=agent_hash,
        agent_mode=(getattr(agent, "agent_mode", None) if agent else None),
    )


def serialize_session_detail(session, agent=None) -> SessionDetailResponse:
    """序列化会话详情，保留附件和工具调用字段。"""
    messages = _parse_session_messages(session)
    agent_hash = session.agent_hash
    channel, topic_display = split_topic_channel(session.topic)
    return SessionDetailResponse(
        session_id=session.session_id,
        message_count=session.message_count or 0,
        created_at=session.created_at,
        updated_at=session.updated_at,
        topic=session.topic or "[web]",
        channel=channel,
        topic_display=topic_display,
        agent_id=agent_hash,
        agent_name=(agent.name if agent else None),
        type="private",
        group_name=None,
        agent_hash=agent_hash,
        agent_mode=(getattr(agent, "agent_mode", None) if agent else None),
        messages=[
            MessageResponse(
                role=msg.get("role", "user"),
                content=_message_content_as_text(msg.get("content")),
                timestamp=msg.get("timestamp"),
                images=msg.get("images"),
                files=msg.get("files"),
                tool_calls=msg.get("tool_calls"),
                blocks=(msg.get("blocks")
                        if isinstance(msg.get("blocks"), list) else None),
                message_id=_derive_message_id(msg),
                ui=msg.get("ui") if isinstance(msg.get("ui"), dict) else None,
                ui_state=(msg.get("ui_state")
                          if isinstance(msg.get("ui_state"), dict)
                          and msg.get("ui_state", {}).get("submitted") else None),
            )
            for msg in messages
            if isinstance(msg, dict)
        ],
    )


def _resolve_request_web_settings(
    db: Session,
    *,
    user_id: int,
    agent_hash: str,
    channel: str,
    model: Optional[str],
    reasoning_effort: Optional[str],
):
    """把请求级 model / reasoning_effort（或 web 渠道配置默认）解析为最终值。

    非 web 渠道且请求未显式携带时返回 ``(None, None)``，保持原有行为。
    校验失败抛 ``HTTPException``（携带机器可读 ``error_code``）。
    """
    from services.web_model_settings import (
        WebModelSettingsError,
        get_consent_state,
        resolve_effective_settings,
    )

    has_explicit = (model is not None) or (reasoning_effort is not None)
    if channel != "web" and not has_explicit:
        return None, None

    _state, consent = get_consent_state(db, user_id)
    try:
        resolved_model, resolved_effort = resolve_effective_settings(
            db,
            agent_hash,
            consent=consent,
            model=model,
            reasoning_effort=reasoning_effort,
        )
    except WebModelSettingsError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error_code": exc.error_code, "message": str(exc)},
        ) from exc
    return resolved_model, resolved_effort


def _authorize_web_settings_agent(
    request: Request, agent_hash: str, db: Session, user_id: int
) -> str:
    from models.database import AgentProfile

    target = (agent_hash or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="agent_hash is required")
    agent = db.query(AgentProfile).filter(AgentProfile.hash == target).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent_belongs_to_user(agent, user_id):
        raise HTTPException(status_code=403, detail="无权访问")
    require_totp_scope(request, target)
    return target


@router.get("/api/chat/web-settings")
async def get_web_settings(
    request: Request,
    agent_hash: str = Query(..., description="Agent hash"),
    user_id: int = Depends(get_agent_scoped_user_id),
    db: Session = Depends(get_db),
):
    """读取当前 agent 的 Web 模型/思考强度设置（登录 + 归属校验）。"""
    from services.web_model_settings import build_web_settings_payload

    target = _authorize_web_settings_agent(request, agent_hash, db, user_id)
    return build_web_settings_payload(db, target, user_id)


@router.put("/api/chat/web-settings")
async def put_web_settings(
    request: Request,
    body: WebSettingsUpdateRequest,
    user_id: int = Depends(get_agent_scoped_user_id),
    _csrf: None = Depends(csrf_protect),
    db: Session = Depends(get_db),
):
    """保存当前 agent 的 Web 模型/思考强度设置（登录 + 归属 + CSRF）。"""
    from services.web_model_settings import (
        CrossBorderConsentRequiredError,
        WebModelSettingsError,
        build_web_settings_payload,
        get_consent_state,
        resolve_effective_settings,
        save_web_settings,
    )

    target = _authorize_web_settings_agent(request, body.agent_hash, db, user_id)
    _state, consent = get_consent_state(db, user_id)
    try:
        model, effort = resolve_effective_settings(
            db,
            target,
            consent=consent,
            model=body.model,
            reasoning_effort=body.reasoning_effort,
        )
    except CrossBorderConsentRequiredError as exc:
        raise HTTPException(
            status_code=403,
            detail={"error_code": exc.error_code, "message": str(exc)},
        ) from exc
    except WebModelSettingsError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error_code": exc.error_code, "message": str(exc)},
        ) from exc

    try:
        save_web_settings(db, target, model, effort)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logging.getLogger(__name__).error(
            "[web-settings] 保存失败 agent=%s: %s", target, exc
        )
        raise HTTPException(status_code=500, detail="保存设置失败") from exc

    return build_web_settings_payload(db, target, user_id)


# ========== 路由 ==========

@router.post("/api/chat/stream")
async def chat_stream(
    request: ChatRequest,
    req: Request,
    user_id: int = Depends(get_agent_scoped_user_id),
    _csrf: None = Depends(csrf_protect),
    db: Session = Depends(get_db),
    agent_hash: Optional[str] = Query(None),
):
    """
    流式聊天 - 调用统一的 ChatService

    发送消息并返回 SSE 流式响应

    请求体:
    {
        "content": "你好",
        "session_id": "sess_xxx",  // 可选
        "image_url": "data:image/png;base64,..."  // 可选，支持 base64
    }

    P0-2 fix: 新增 `group_id` 字段。传 group_id 时走群聊流式逻辑（保存用户消息 + LLM 流式回复 + 保存 Agent 回复）；
    不传时仍走原私聊逻辑（完全不变）。

    T18a：加 `csrf_protect`（Origin + 双提交 token）。依赖顺序保证匿名仍是 401
    （`get_agent_scoped_user_id` 在前）；移动端/桌面端的显式 Bearer 请求自动
    跳过 token 校验，不受影响。

    SSE 事件:
    - event: token, data: {"content": "..."}
    - event: done, data: {"session_id": "...", "usage": {...}}
    - event: error, data: {"code": "...", "message": "..."}
    """
    import logging
    logger = logging.getLogger(__name__)

    # ===== 渠道与 Agent 绑定校验（classic / IM / group 共用） =====
    if request.channel not in ALLOWED_STREAM_CHANNELS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"channel '{request.channel}' not allowed at this endpoint. "
                f"Allowed: {sorted(ALLOWED_STREAM_CHANNELS)}"
            ),
        )

    # 所有入口统一走同一归一化（旧单槽 + 新列表合并、去重、上限校验 → 超限 400）。
    norm_images, norm_files = normalize_chat_request_attachments(request)

    # 学生认证（Part 1）：在返回 StreamingResponse 之前做一次只读配额预检，
    # 超额直接返回 429（不进入 SSE，也不改变 SSE 内部错误语义）。
    try:
        from services.point_service import PointService
        if not PointService.check_quota(user_id):
            if getattr(settings, "STUDENT_VERIFICATION_ENABLED", False):
                content = {
                    "status": "quota_exceeded",
                    "message": "今日对话次数已达上限，完成学生认证后可提升额度（/verify-student）",
                    "verification_url": "/verify-student",
                }
            else:
                content = {
                    "status": "quota_exceeded",
                    "message": "今日对话次数已达上限",
                }
            return JSONResponse(status_code=429, content=content)
    except Exception:  # noqa: BLE001 - 预检失败不阻塞，真实扣减仍在流内兜底
        pass

    # body 优先，query 仅作为兼容输入。WebChannelService 负责统一 ownership 校验，
    # 不再回退到用户默认 Agent。
    chat_service = WebChannelService(
        db,
        user_id=user_id,
        channel=request.channel,
        # R5b：按请求 flag（缺省读环境默认；两边都缺省时保持旧路径，行为不变）。
        # 只是可选请求头，不改请求体/路由/鉴权，也不改变缺省语义。
        message_store=req.headers.get("x-feclaw-message-store"),
    )
    try:
        target_agent = await chat_service.resolve_agent(
            query_agent_hash=agent_hash,
            body_agent_hash=request.agent_hash,
            channel=request.channel,
        )
    except AgentNotSpecifiedError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AgentOwnershipError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    target_hash = target_agent.hash

    # FIX-A：totp 令牌（Agent 作用域）只能聊它自己的那个 Agent，不能越界同用户的其他 Agent
    require_totp_scope(req, target_hash)

    # WebChat 模型滑块：解析有效设置（含数据出境强制校验）。非法/未同意在返回
    # StreamingResponse 之前直接 4xx，绝不发给上游。
    effective_model, effective_effort = _resolve_request_web_settings(
        db,
        user_id=user_id,
        agent_hash=target_hash,
        channel=request.channel,
        model=request.model,
        reasoning_effort=request.reasoning_effort,
    )

    # ===== 重新生成（regenerate）前置校验：全部在返回 StreamingResponse 之前 =====
    if request.regenerate:
        if request.group_id:
            raise HTTPException(
                status_code=400,
                detail="regenerate is not supported for group chat",
            )
        if getattr(target_agent, "agent_mode", "classic") == "im":
            raise HTTPException(
                status_code=400,
                detail="regenerate is only supported for classic private chat",
            )
        if not request.session_id:
            raise HTTPException(
                status_code=400,
                detail="regenerate requires session_id",
            )
        if getattr(chat_service, "_message_store_active", False):
            raise HTTPException(
                status_code=400,
                detail="regenerate is not supported when message store is enabled",
            )
        try:
            _regen_session = chat_service.get_or_create_session(
                request.session_id, channel=request.channel,
            )
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc
        _regen_messages = chat_service._parse_messages(_regen_session.messages)
        _last_user_content = None
        for _m in reversed(_regen_messages):
            if isinstance(_m, dict) and _m.get("role") == "user":
                _last_user_content = str(_m.get("content") or "")
                break
        if _last_user_content is None:
            raise HTTPException(
                status_code=400,
                detail="regenerate requires an existing user message in the session",
            )
        if _last_user_content.strip() != str(request.content or "").strip():
            raise HTTPException(
                status_code=400,
                detail="regenerate content does not match the last user message",
            )

    # ===== Gen 2 (IM Agent) 分支 =====
    if getattr(target_agent, "agent_mode", "classic") == "im":
        # Gen 2 不允许显式 session_id —— 服务端按 (agent_hash, channel) 自动组合
        if request.session_id:
            raise HTTPException(
                status_code=400,
                detail=(
                    "IM Agent (Gen 2) ignores client-provided session_id; "
                    "session is derived from (agent_hash, channel)."
                ),
            )
        return StreamingResponse(
            chat_service._im_chat_stream(
                user_input=request.content,
                channel=request.channel,
                image_url=request.image_url,
                file_path=request.file_path,
                file_name=request.file_name,
                images=norm_images,
                files=norm_files,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # P0-2: 群聊分支 —— 校验群存在/所有权、保存用户消息、流式生成、回复保存为群消息
    if request.group_id:
        return await _chat_stream_group(
            request=request,
            user_id=user_id,
            db=db,
            agent_hash=target_hash,
            logger=logger,
            images=norm_images,
            files=norm_files,
        )

    logger.info(f"[chat_stream] user_id={user_id}, content={request.content[:50]}..., image_url={request.image_url[:50] if request.image_url else None}...")

    # R5b/T06：接受幂等预订必须**先于**下载 / OCR / VFS / 模型，且同 ID 异 payload
    # 必须在返回 StreamingResponse 之前以 409 结束（不能变成 200 后的流错误）。
    accepted_run: Optional[Dict[str, Any]] = None
    # R5c：runner 开启时把本次 RunBudget 上限摘要写进接受事务（只存上限，不存花费）。
    # flag 关闭时不传，旧路径写入的 run 行逐字不变。
    budget_limit = _budget_limit_summary() if _runner_enabled() else None
    if request.client_request_id:
        if not _CLIENT_REQUEST_ID_RE.match(request.client_request_id):
            raise HTTPException(
                status_code=422,
                detail="client_request_id 格式非法（1-64 位字母/数字/._:-）",
            )

        def _resolve_session_id() -> str:
            return chat_service.get_or_create_session(
                request.session_id, channel=request.channel,
            ).session_id

        try:
            accepted_run = accept_chat_request(
                user_id=user_id,
                agent_hash=target_hash,
                channel=request.channel,
                client_request_id=request.client_request_id,
                request=request,
                resolve_session=_resolve_session_id,
                budget_limit=budget_limit,
            )
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc

        if accepted_run["deduplicated"]:
            # R5c：runner 开启时，幂等命中走「状态 + 消息快照 + 继续订阅」的恢复
            # 语义（终态不重跑、running 不双跑）；flag 关闭时保持 R5b 的旧形为。
            if _runner_enabled():
                supervisor = _get_run_supervisor()
                if supervisor is not None:
                    return _runner_reconnect_response(
                        accepted_run=accepted_run,
                        supervisor=supervisor,
                        db=db,
                        user_id=user_id,
                        target_hash=target_hash,
                        request=request,
                        message_store_flag=req.headers.get("x-feclaw-message-store"),
                        model=effective_model,
                        reasoning_effort=effective_effort,
                        images=norm_images,
                        files=norm_files,
                    )
            # 幂等命中：不建会话、不下载、不调模型，只报告已有 run 状态。
            return StreamingResponse(
                idempotent_hit_stream(accepted_run),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

    # 在 StreamingResponse 启动前校验 session 绑定，让 mismatch 返回明确 404，
    # 而不是先返回 200 再在生成器内部失败。（旧客户端无 client_request_id：保留此
    # 校验并保持原行为，**明确无自动重试去重保障**。）
    if request.session_id:
        try:
            chat_service.get_or_create_session(
                request.session_id,
                channel=request.channel,
            )
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc

    # 接受事务已解析/创建并绑定了会话：流里必须复用**同一个** session_id，
    # 否则 run 绑定 A 会话而消息写进 B 会话（首次请求 session_id=None 时必现）。
    effective_session_id = (
        accepted_run["session_id"] if accepted_run and accepted_run.get("session_id")
        else request.session_id
    )

    # ── R5c：runner flag 打开且本次已接受出持久 run → 执行权交给 supervisor ──
    # 只有 accept_chat_request 真正建了 run（client_request_id 路径）才有可 claim
    # 的 run；旧客户端无 ID 时继续走下面的旧路径（明确无自动重试去重保障）。
    if accepted_run is not None and _runner_enabled():
        supervisor = _get_run_supervisor()
        if supervisor is None:
            # 已接受但本进程没有执行者：明确失败，不留孤儿 run（§A.10 守卫）。
            raise HTTPException(
                status_code=503,
                detail="本次请求已接受但执行器未就绪；请稍后用同一 client_request_id 重试",
            )
        # R5c commit3：本次 run 的预算账本由 supervisor 持有；ChatService 复用
        # 同一本账（模型/工具/child/后台任务花费都归到本次 run）。
        budget_ledger = _new_run_ledger(accepted_run["run_id"])
        factory = _build_runner_factory(
            user_id=user_id,
            agent_hash=target_hash,
            channel=request.channel,
            content=request.content,
            session_id=effective_session_id,
            images=norm_images,
            files=norm_files,
            message_store_flag=req.headers.get("x-feclaw-message-store"),
            accepted=accepted_run,
            budget_ledger=budget_ledger,
            model=effective_model,
            reasoning_effort=effective_effort,
            regenerate=request.regenerate,
        )
        started = supervisor.start(
            accepted_run["run_id"], factory=factory, expected_version=1,
            ledger=budget_ledger,
        )
        if not started.started:
            # 已有执行者（并发/重放）：明确冲突，绝不双跑。
            if budget_ledger is not None:
                try:
                    budget_ledger.close(
                        outcome="unknown", error_code="claim_conflict")
                except Exception:  # noqa: BLE001
                    pass
            raise HTTPException(
                status_code=409,
                detail=(
                    "该请求的运行已被认领，未重复执行；可凭 client_request_id 查询状态"
                ),
            )
        # SSE 只订阅：断开=退订，不会取消上面的 run task。
        return StreamingResponse(
            subscribe_run_events(accepted_run["run_id"]),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    # 旧路径（runner 关闭 / 无 client_request_id）：逐字不变。
    return StreamingResponse(
        chat_service.chat_stream(
            request.content,
            session_id=effective_session_id,
            image_url=request.image_url,
            file_path=request.file_path,
            file_name=request.file_name,
            images=norm_images,
            files=norm_files,
            channel=request.channel,
            accepted=accepted_run,
            model=effective_model,
            reasoning_effort=effective_effort,
            regenerate=request.regenerate,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


async def _chat_stream_group(
    request: "ChatRequest",
    user_id: int,
    db: Session,
    agent_hash: Optional[str],
    logger: logging.Logger,
    images: Optional[List[str]] = None,
    files: Optional[List[Dict[str, str]]] = None,
):
    """
    P0-2: 群聊流式聊天

    - 校验群存在 & 当前用户是群主（owner）
    - 将用户消息保存为 GroupMessage（sender_type="user"）
    - 选取一个 agent（用户默认 agent / 第一个群成员）走私聊式 LLM 流式
    - 把 Agent 的完整回复保存为 GroupMessage（sender_type="agent"）
    - SSE 事件协议与私聊一致（token / thinking / tool / done / error）
    """
    from models.group import Group, GroupMember, GroupMessage
    import uuid as _uuid
    from datetime import datetime as _dt

    group_id = request.group_id
    if not request.content or not request.content.strip():
        raise HTTPException(status_code=400, detail="Message content cannot be empty")

    group = db.query(Group).filter(Group.id == group_id).first()
    if not group or group.deleted_at:
        raise HTTPException(status_code=404, detail="Group not found")
    if group.owner_user_id != user_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this group")

    # 1. 保存用户消息
    user_msg_id = str(_uuid.uuid4())
    user_msg = GroupMessage(
        id=user_msg_id,
        group_id=group_id,
        sender_type="user",
        sender_hash="",
        content=request.content,
        message_type="text",
        attachments=None,
        mentions=[],
        round=0,
        created_at=_dt.utcnow(),
    )
    db.add(user_msg)
    db.commit()
    logger.info(
        f"[chat_stream:group] user={user_id} group={group_id} user_msg={user_msg_id} "
        f"content_len={len(request.content)}"
    )

    # 2. 选 agent：query 上的 agent_hash > 用户默认 agent > 群第一个成员 agent
    selected_agent_hash = agent_hash
    if not selected_agent_hash:
        from models.database import AgentProfile
        default_agent = db.query(AgentProfile).filter(
            AgentProfile.user_id == user_id,
            AgentProfile.status == "initialized",
        ).order_by(AgentProfile.is_default.desc(), AgentProfile.updated_at.desc()).first()
        if default_agent:
            selected_agent_hash = default_agent.hash
    if not selected_agent_hash:
        first_member = db.query(GroupMember).filter(
            GroupMember.group_id == group_id,
            GroupMember.agent_hash != "",
        ).first()
        if first_member:
            selected_agent_hash = first_member.agent_hash
    if not selected_agent_hash:
        # 没有可用 agent —— 把"无 agent"标记保存为系统提示消息
        err_msg = "（群内暂无可用 Agent，无法生成回复）"
        bot_msg = GroupMessage(
            id=str(_uuid.uuid4()),
            group_id=group_id,
            sender_type="agent",
            sender_hash="",
            content=err_msg,
            message_type="text",
            attachments=None,
            mentions=[],
            round=0,
            created_at=_dt.utcnow(),
        )
        db.add(bot_msg)
        db.commit()

        async def _no_agent_gen():
            yield f"event: token\ndata: {json.dumps({'content': err_msg}, ensure_ascii=False)}\n\n"
            yield f"event: done\ndata: {json.dumps({'group_id': group_id, 'usage': {}}, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            _no_agent_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    chat_service = WebChannelService(
        db,
        user_id=user_id,
        agent_hash=selected_agent_hash,
        channel=request.channel,
    )

    # 3. 流式生成 + 收集完整回复
    full_response = ""

    async def _wrap_group_stream():
        nonlocal full_response
        try:
            async for sse_str in chat_service.chat_stream(
                request.content,
                session_id=request.session_id,
                image_url=request.image_url,
                file_path=request.file_path,
                file_name=request.file_name,
                images=images,
                files=files,
                channel=request.channel,
            ):
                # 抓 token 内容用于持久化（不动 SSE 原文）
                _evt, _data = _parse_sse(sse_str)
                if _evt == "token" and _data and isinstance(_data.get("content"), str):
                    full_response += _data["content"]
                yield sse_str
        finally:
            # 4. 把 Agent 回复保存为群消息（无论 stream 是否异常退出，能存多少存多少）
            try:
                _bot_msg = GroupMessage(
                    id=str(_uuid.uuid4()),
                    group_id=group_id,
                    sender_type="agent",
                    sender_hash=selected_agent_hash,
                    content=full_response,
                    message_type="text",
                    attachments=None,
                    mentions=[],
                    round=0,
                    created_at=_dt.utcnow(),
                )
                # 用独立 SessionLocal 避免外部 db 已被消费/关闭
                _save_db = SessionLocal()
                try:
                    _save_db.add(_bot_msg)
                    _save_db.commit()
                finally:
                    _save_db.close()
                logger.info(
                    f"[chat_stream:group] saved agent reply group={group_id} "
                    f"agent={selected_agent_hash} len={len(full_response)}"
                )
            except Exception as _save_err:
                logger.error(f"[chat_stream:group] failed to save agent reply: {_save_err}")

    return StreamingResponse(
        _wrap_group_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


def _parse_sse(sse_str: str):
    """解析 SSE 格式字符串，返回 (event_type, data_dict)"""
    lines = sse_str.strip().split("\n")
    event_type = None
    data = None
    for line in lines:
        if line.startswith("event: "):
            event_type = line[7:]
        elif line.startswith("data: "):
            try:
                data = json.loads(line[6:])
            except json.JSONDecodeError:
                data = {}
    return event_type, data


# ========== T18a：WS 认证与逐条消息复核 ==========

def _ws_extract_token(websocket: WebSocket, agent_hash: str, browser: bool):
    """从 WS 握手提取凭据，返回 `(token, source)`。

    顺序（T18a）：
      1. `Authorization: Bearer` —— 非浏览器客户端的显式凭据（浏览器 WS 无法设置）
      2. `feclaw_jwt` cookie      —— 浏览器会话（HttpOnly，JS 读不到但会自动携带）
      3. `feclaw_jwt_totp_{hash}` —— Agent 作用域 TOTP 会话
      4. `?token=` 仅当握手**不带 Origin**（= 非浏览器）时接受，且记录弃用告警。
         带 Origin 的浏览器握手一律忽略 query token：URL 里的 JWT 会进
         Referer / 访问日志 / 历史记录，spec T18 明确要求不使用。
    """
    auth_header = websocket.headers.get("authorization", "")
    if auth_header.startswith("Bearer ") and len(auth_header) > 7:
        return auth_header[7:].strip(), "bearer"

    try:
        cookies = websocket.cookies
    except Exception:  # pragma: no cover
        cookies = {}
    token = cookies.get("feclaw_jwt")
    if token:
        return token, "cookie"
    if agent_hash:
        totp_token = cookies.get(f"feclaw_jwt_totp_{agent_hash}")
        if totp_token:
            return totp_token, "cookie_totp"

    if not browser:
        query_token = (websocket.query_params.get("token") or "").strip()
        if query_token:
            logging.getLogger(__name__).warning(
                "[WS] DEPRECATED: 非浏览器客户端用 ?token= 认证；请改用 Authorization: Bearer"
                "（下一版本移除 query token 支持）"
            )
            return query_token, "query_deprecated"
    return None, "none"


def _ws_identity_still_valid(db: Session, token: str, agent_hash: str, expected_user_id: int):
    """连接建立后**每条消息**前的复核：吊销 / scope / 归属。

    返回 `(ok, error_code, message)`。任何一项不成立都要求断开 ——
    否则「登出后旧 WS 仍能继续对话」「TOTP 令牌越界」这类问题会一直存在。
    """
    try:
        # 清 identity map，确保读到的是库里的最新 jwt_version（吊销检查依赖它）
        db.expire_all()
    except Exception:  # pragma: no cover - 事务状态异常时仍继续复核
        pass

    user_id = resolve_user_id_from_token(token, db=db)
    if user_id is None:
        return False, "AUTH_ERROR", "会话已失效（已登出或过期），请重新登录"
    if int(user_id) != int(expected_user_id):
        return False, "AUTH_ERROR", "身份已变更，请重新登录"

    scope = totp_scoped_agent_hash(token)
    if scope is not None and scope != agent_hash:
        return False, "FORBIDDEN", "Token scoped to a different agent"

    from models.agent_profile import AgentProfile
    agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
    if agent is None:
        return False, "AGENT_NOT_FOUND", "Agent 不存在"
    if not agent_belongs_to_user(agent, expected_user_id):
        return False, "FORBIDDEN", "无权访问此 Agent"
    return True, "", ""


@router.websocket("/api/chat/ws")
async def chat_websocket(websocket: WebSocket):
    """
    WebSocket 流式聊天端点

    连接后发送 JSON:
      {"content": "你好", "session_id": "sess_xxx", "image_url": "data:image/..."}

    接收 JSON 事件:
      {"type": "token", "content": "..."}
      {"type": "thinking", "content": "..."}
      {"type": "tool", "content": "...", "tool_name": "..."}
      {"type": "tool_result", "content": "...", "tool_name": "..."}
      {"type": "done", "session_id": "...", "usage": {...}}
      {"type": "error", "code": "...", "message": "..."}

    认证方式（T18a）：
      1. **浏览器**：服务端 HttpOnly 会话 cookie（`feclaw_jwt` / `feclaw_jwt_totp_<hash>`）。
         浏览器无法给 WS handshake 加自定义头，cookie 是唯一可行的浏览器凭据。
      2. **非浏览器客户端**：显式 `Authorization: Bearer <token>`（推荐）。
      3. `?token=` 仅保留给**非浏览器**老客户端过渡（不带 Origin 的握手），
         带 Origin 的浏览器握手会忽略它并记录弃用告警 —— 下一版本移除。
    """
    logger = logging.getLogger(__name__)
    await websocket.accept()

    # 记录客户端信息（Q21/M4：脱敏 —— 原实现把完整 Headers/Query 以 WARNING 级别
    # 落日志，其中 Authorization Bearer / ?token=<JWT> 会被写进应用日志与代理访问
    # 日志，等于明文外泄令牌。现改为只打印来源地址 + 脱敏后的键名）。
    try:
        _hdr_keys = sorted({k.lower() for k in websocket.headers.keys()})
        _q_keys = sorted({k for k in websocket.query_params.keys() if k.lower() != "token"})
        logger.warning(f"[WS_DEBUG] New WS connection from {websocket.client.host}:{websocket.client.port}")
        logger.warning(f"[WS_DEBUG] Header keys (redacted): {_hdr_keys}")
        logger.warning(f"[WS_DEBUG] Query keys (token redacted): {_q_keys}")
    except Exception:
        pass

    # ── T18a：来源校验（Origin 允许列表）──────────────────────────────
    # 浏览器 WS 握手**一定**带 Origin；跨站页面能开 WS 但 Origin 是攻击者域。
    # Origin 校验不是认证替代（下面仍要验 token），但它是唯一能挡住
    # 「跨站 WS 劫持 + 浏览器自动携带 cookie」的防线。
    _ws_origin = websocket.headers.get("origin")
    _origin_ok, _origin_reason = check_ws_origin(
        _ws_origin,
        websocket.headers.get("host"),
        websocket.headers.get("x-forwarded-proto"),
        websocket.headers.get("x-forwarded-host"),
    )
    if not _origin_ok:
        logger.warning(
            "[WS] Origin rejected: reason=%s origin=%r host=%r",
            _origin_reason, (_ws_origin or "")[:200], (websocket.headers.get("host") or "")[:200],
        )
        await websocket.send_json({"type": "error", "code": "ORIGIN_REJECTED", "message": "请求来源不被允许"})
        await websocket.close(code=4003)
        return

    # 从 Host header 提取子域名 agent_hash（必须显式指定）
    host = websocket.headers.get("host", "")
    agent_hash = extract_hash_from_host(host) if host else None
    # 主域名 / 纯 IP 下从 query param 获取 agent_hash
    if not agent_hash:
        agent_hash = websocket.query_params.get("agent_hash") or None

    # 🔒 安全校验：验证 user 是否拥有该 agent（防止 subdomain 劫持）
    if not agent_hash:
        await websocket.send_json({"type": "error", "code": "AGENT_REQUIRED", "message": "必须通过 Agent 子域名访问 WebSocket"})
        await websocket.close(code=4004)
        return

    # ── T18a：token 来源（cookie 优先；Bearer 显式；query 仅非浏览器过渡）──
    token, token_source = _ws_extract_token(websocket, agent_hash, browser=bool(_ws_origin))
    if not token:
        await websocket.send_json({"type": "error", "code": "AUTH_ERROR", "message": "未提供认证令牌"})
        await websocket.close(code=4001)
        return

    db = SessionLocal()

    # FIX-F B1：与 HTTP 会话入口对齐的三重校验（此前只 decode + 判 user_id，导致
    # ① typ=agent 的 Agent JWT 被当会话令牌放行 ② TOTP 令牌能越界连到该用户任意
    # Agent ③ 登出后旧令牌可用到过期）。现复用 utils/agent_access 现成实现：
    # ① typ 判定（session/totp 放行，agent/refresh 拒绝）+ ② 登出吊销（jwt_version）。
    user_id: int = resolve_user_id_from_token(token, db=db)
    if user_id is None:
        db.close()
        await websocket.send_json({"type": "error", "code": "AUTH_ERROR", "message": "令牌无效或已过期"})
        await websocket.close(code=4001)
        return

    # ③ TOTP 令牌的 Agent 作用域：只授权某 Agent 的 totp 令牌不能连到其他 Agent。
    scope = totp_scoped_agent_hash(token)
    if scope is not None and scope != agent_hash:
        db.close()
        await websocket.send_json({"type": "error", "code": "FORBIDDEN", "message": "Token scoped to a different agent"})
        await websocket.close(code=4003)
        return

    from models.agent_profile import AgentProfile
    agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
    if not agent:
        db.close()
        await websocket.send_json({"type": "error", "code": "AGENT_NOT_FOUND", "message": "Agent 不存在"})
        await websocket.close(code=4004)
        return
    if not agent_belongs_to_user(agent, user_id):
        db.close()
        await websocket.send_json({"type": "error", "code": "FORBIDDEN", "message": "无权访问此 Agent"})
        await websocket.close(code=4003)
        return

    logger.info(
        "[WS] authenticated: user_id=%s agent=%s token_source=%s origin=%r",
        user_id, agent_hash, token_source, (_ws_origin or "")[:120],
    )

    async def heartbeat():
        """每 30 秒 ping 一次保持连接，首次立即发送"""
        try:
            await websocket.send_json({"type": "ping"})
        except Exception:
            return
        while True:
            try:
                await asyncio.sleep(30)
                logger.warning(f"[WS_DEBUG] Sending ping to user={user_id}")
                await websocket.send_json({"type": "ping"})
            except Exception as e:
                logger.warning(f"[WS_DEBUG] Heartbeat failed for user={user_id}: {e}")
                break

    heartbeat_task = asyncio.create_task(heartbeat())

    chat_service = WebChannelService(db, user_id=user_id, agent_hash=agent_hash)

    try:
        while True:
            # 接收消息
            try:
                logger.warning(f"[WS_DEBUG] Waiting for message from user={user_id}...")
                data = await websocket.receive_json()
                logger.warning(f"[WS_DEBUG] Received message from user={user_id}: keys={list(data.keys())}, content_len={len(data.get('content','') or '')}, session_id={data.get('session_id')}")
            except WebSocketDisconnect:
                logger.warning(f"[WS_DEBUG] user={user_id} disconnected (WebSocketDisconnect on receive)")
                break

            # T18a：每条消息前复核吊销 / scope / 归属（登出后立即断流）
            _ok, _err_code, _err_msg = _ws_identity_still_valid(db, token, agent_hash, user_id)
            if not _ok:
                logger.warning(
                    "[WS] identity recheck failed user_id=%s agent=%s code=%s",
                    user_id, agent_hash, _err_code,
                )
                try:
                    await websocket.send_json({"type": "error", "code": _err_code, "message": _err_msg})
                    await websocket.close(code=4001 if _err_code == "AUTH_ERROR" else 4003)
                except Exception:
                    pass
                break

            content = data.get("content", "")
            session_id = data.get("session_id")
            # [WS] 浏览器已不用 WS 聊天（Web 走 SSE 持久 run）；保持单附件旧行为，
            # 多附件字段只取第一张图片 / 第一个文件，不崩即可。
            _ws_images = data.get("images") if isinstance(data.get("images"), list) else None
            _ws_files = data.get("files") if isinstance(data.get("files"), list) else None
            image_url = data.get("image_url") or (_ws_images[0] if _ws_images else None)
            file_path = data.get("file_path")
            file_name = data.get("file_name")
            req_model = data.get("model")
            req_effort = data.get("reasoning_effort")
            if not file_path and _ws_files:
                _first_file = _ws_files[0]
                if isinstance(_first_file, dict):
                    file_path = _first_file.get("path")
                    file_name = file_name or _first_file.get("name")

            if not content and not image_url and not file_path:
                await websocket.send_json({"type": "error", "code": "EMPTY_INPUT", "message": "消息内容为空"})
                continue

            logger.info(f"[WS] user_id={user_id}, content={content[:50] if content else ''}..., image_url={'yes' if image_url else 'no'}, file={'yes' if file_path else 'no'}")

            # 路由层拦截：开启新会话（在已有对话中插入分割线 + 招呼）
            _new_session_cmds = {"开启新会话", "新对话", "新会话", "重新开始", "结束对话", "结束会话", "开启新对话"}
            if content in _new_session_cmds:
                # 发送分割线标记
                await websocket.send_json({"type": "divider", "content": "──── 新对话 ────"})
                # 读取 session memory 生成招呼
                # 读取 session memory，用 LLM 生成打招呼
                _greeting = ""
                _memory = ""
                try:
                    from services.virtual_filesystem import VirtualFileSystem
                    _vfs = VirtualFileSystem(agent_hash=chat_service.agent_hash)
                    _memory = await asyncio.to_thread(_vfs.cat, "/workspace/agent/session_memory.md")
                except Exception as _e:
                    logger.warning(f"[WS] session memory read error: {_e}")

                if _memory and not _memory.startswith("Error"):
                    try:
                        from services.llm_service import LLMService
                        from services.model_registry import resolve as _resolve
                        _cfg = _resolve(settings.MAIN_TEXT_MODEL)
                        _llm = LLMService()
                        async for chunk in _llm.chat(
                            messages=[{
                                "role": "system",
                                "content": "根据对话记忆生成一句自然的打招呼消息。"
                                           "用 2-4 句话表达还记得对方并邀请继续对话。"
                                           "不要用「欢迎回来」「我记得」「很开心见到你」等生硬的表述。"
                            }, {
                                "role": "user",
                                "content": f"对话记忆：\n{_memory.strip()}"
                            }],
                            provider=_cfg["provider"],
                            model=settings.MAIN_TEXT_MODEL,
                        ):
                            _greeting += chunk
                    except Exception as _e:
                        logger.warning(f"[WS] LLM greeting error: {_e}")
                else:
                    # 没有 session memory，尝试用 Agent 人格生成招呼
                    _greeting = ""
                    try:
                        _identity = await asyncio.to_thread(_vfs.cat, "/workspace/agent/identity.md")
                        _soul = await asyncio.to_thread(_vfs.cat, "/workspace/agent/soul.md")
                        _persona = ""
                        if _identity and not _identity.startswith("Error"):
                            _persona += f"身份配置：\n{_identity.strip()}\n\n"
                        if _soul and not _soul.startswith("Error"):
                            _persona += f"人格设定：\n{_soul.strip()}"
                        if _persona:
                            from services.llm_service import LLMService
                            from services.model_registry import resolve as _resolve
                            _cfg = _resolve(settings.MAIN_TEXT_MODEL)
                            _llm = LLMService()
                            async for chunk in _llm.chat(
                                messages=[{
                                    "role": "system",
                                    "content": "根据 AI 助手的身份和人格设定，生成一句自然的开场打招呼消息。"
                                               "用 1-2 句话表达热情和欢迎。"
                                               "语气要符合人格设定（活泼/元气/温柔等），不要用「你好呀」等太通用的开场。"
                                               "直接以助手的身份说话，不要提及「这是一个开场白」之类的元描述。"
                                }, {
                                    "role": "user",
                                    "content": f"这是 AI 助手的人格设定：\n\n{_persona}"
                                }],
                                provider=_cfg["provider"],
                                model=settings.MAIN_TEXT_MODEL,
                            ):
                                _greeting += chunk
                    except Exception as _e:
                        logger.warning(f"[WS] personality greeting error: {_e}")

                if not _greeting:
                    _greeting = "你好呀！有什么想聊的吗？"
                await websocket.send_json({"type": "token", "content": _greeting})
                await websocket.send_json({"type": "done", "session_id": session_id, "usage": {"input_tokens": 0, "output_tokens": 0}})
                continue

            ws_model = None
            ws_effort = None
            if req_model is not None or req_effort is not None:
                try:
                    ws_model, ws_effort = _resolve_request_web_settings(
                        db,
                        user_id=user_id,
                        agent_hash=agent_hash,
                        channel="web",
                        model=req_model,
                        reasoning_effort=req_effort,
                    )
                except HTTPException as exc:
                    detail = exc.detail if isinstance(exc.detail, dict) else {}
                    await websocket.send_json({
                        "type": "error",
                        "code": detail.get("error_code") or "INVALID_MODEL_SETTINGS",
                        "message": detail.get("message") or str(exc.detail),
                    })
                    continue

            try:
                async for sse_str in chat_service.chat_stream(
                    content, session_id, image_url, file_path, file_name,
                    model=ws_model, reasoning_effort=ws_effort,
                ):
                    event_type, event_data = _parse_sse(sse_str)
                    if event_type:
                        payload = {"type": event_type}
                        if event_data:
                            payload.update(event_data)
                        try:
                            await websocket.send_json(payload)
                        except Exception:
                            # 连接已断开
                            return
            except Exception as e:
                logger.error(f"[WS] chat_stream error: {e}")
                try:
                    await websocket.send_json({"type": "error", "code": "STREAM_ERROR", "message": str(e)})
                except Exception:
                    pass

    except WebSocketDisconnect:
        logger.warning(f"[WS_DEBUG] user={user_id} disconnected during processing (outer WebSocketDisconnect)")
    finally:
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass
        db.close()
        logger.warning(f"[WS_DEBUG] user={user_id} connection closed (finally)")


@router.post("/api/chat/sessions", response_model=CreateSessionResponse)
async def create_chat_session(
    request: CreateSessionRequest,
    req: Request,
    user_id: int = Depends(get_agent_scoped_user_id),
    db: Session = Depends(get_db),
    _csrf: None = Depends(csrf_protect),
) -> CreateSessionResponse:
    """
    创建一个新会话（Mobile 一对一场景）。

    - 校验 `agent_hash` 存在且属于当前用户
    - 创建一个 `ConversationSession`：`topic` 设为 `[mobile]`（保留渠道前缀），
      不带具体 topic 文本（Mobile 端在 topic 为空时显示"新创建的 AI 向导"占位）
    - 立即返回新会话 id，调用方可直接 navigate 到聊天页
    """
    from models.database import AgentProfile, ConversationSession
    from services.web_channel_service import CHANNEL_MOBILE
    import uuid as _uuid

    agent_hash = (request.agent_hash or "").strip()
    if not agent_hash:
        raise HTTPException(status_code=400, detail="agent_hash is required")

    # 校验 Agent 存在且属于当前用户（M1：收敛到 agent_belongs_to_user）
    agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent_belongs_to_user(agent, user_id):
        raise HTTPException(status_code=403, detail="Not authorized to access this agent")

    # FIX-A：totp 令牌（Agent 作用域）只能针对它自己的 Agent 建会话
    require_totp_scope(req, agent_hash)

    # 创建新会话（topic 保留渠道前缀，主题内容留空 → 客户端走占位文案）
    req_channel = (request.channel or CHANNEL_MOBILE).strip().lower()
    if req_channel not in ("web", "mobile"):
        raise HTTPException(status_code=400, detail="channel must be 'web' or 'mobile'")
    new_session_id = f"sess_{_uuid.uuid4().hex[:16]}"
    now = datetime.utcnow()
    session = ConversationSession(
        session_id=new_session_id,
        agent_hash=agent_hash,
        user_id=user_id,
        messages="[]",
        created_at=now,
        updated_at=now,
        message_count=0,
        token_count=0,
        is_archived=False,
    )
    # 渠道信息存在 topic 字段（与 Web/WeChat 一致）
    session.topic = f"[{req_channel}]" if not request.topic else f"[{req_channel}]{request.topic}"
    db.add(session)
    db.commit()
    db.refresh(session)

    return CreateSessionResponse(
        session_id=session.session_id,
        topic=session.topic,
        created_at=session.created_at,
        agent_hash=agent_hash,
    )


@router.get("/api/chat/sessions", response_model=List[SessionResponse])
async def get_sessions(
    req: Request,
    agent_hash: Optional[str] = Query(None, description="Agent hash，筛选特定 Agent 的会话"),
    before: Optional[datetime] = Query(None, description="updated_at 游标；返回此时间之前的会话"),
    user_id: int = Depends(get_agent_scoped_user_id),
    db: Session = Depends(get_db)
):
    """
    获取会话列表

    返回用户的 Web 端 + Mobile 端会话。渠道通过 topic 前缀区分（[web] / [mobile]），
    列表渲染时按 topic 携带的真实文案展示。
    可选 agent_hash 参数筛选特定 Agent 的会话。
    """
    from models.database import AgentProfile, ConversationSession
    from sqlalchemy import or_

    # FIX-A：totp 令牌（Agent 作用域）只能列它自己那个 Agent 的会话
    scope = totp_scoped_agent_hash(extract_agent_token(req))
    if scope is not None:
        if agent_hash and agent_hash != scope:
            raise HTTPException(status_code=403, detail="Token scoped to a different agent")
        agent_hash = scope

    # 一次性查回 [web] 和 [mobile] 渠道的会话（避免两次往返 + 各自 sort）
    q = db.query(ConversationSession).filter(
        ConversationSession.user_id == user_id,
        ConversationSession.is_archived == False  # noqa: E712
    ).filter(
        or_(
            ConversationSession.topic.like("[web]%"),
            ConversationSession.topic.like("[mobile]%"),
        )
    )
    if agent_hash:
        q = q.filter(ConversationSession.agent_hash == agent_hash)
    if before:
        q = q.filter(ConversationSession.updated_at < before)
    rows = q.order_by(
        ConversationSession.updated_at.desc()
    ).limit(50).all()

    agent_hashes = {row.agent_hash for row in rows if row.agent_hash}
    agents = (
        db.query(AgentProfile).filter(
            AgentProfile.hash.in_(agent_hashes),
            AgentProfile.user_id == user_id,
        ).all()
        if agent_hashes
        else []
    )
    agents_by_hash = {agent.hash: agent for agent in agents}
    return [serialize_session(row, agents_by_hash.get(row.agent_hash)) for row in rows]


@router.get("/api/chat/sessions/{session_id}", response_model=SessionDetailResponse)
async def get_session_detail(
    session_id: str,
    req: Request,
    user_id: int = Depends(get_agent_scoped_user_id),
    db: Session = Depends(get_db)
):
    """
    获取会话详情（包含消息历史）

    支持 Web 和 Mobile 两个渠道的会话。Mobile 渠道的会话不再走
    WebChannelService.get_session 那一套（被 topic 过滤掉了），这里直接查 ORM。

    P1-C-4：前端应改用 cursor 端点 `GET /api/chat/sessions/{id}/messages`
    按需拉取；本端点仍保留以兼容老客户端（一次性返全量历史）。
    """
    from models.database import AgentProfile, ConversationSession

    # 直接查 ORM（避免 web_channel_service 内部只查 [web] 渠道的过滤）
    s = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.session_id == session_id,
            ConversationSession.user_id == user_id,
        )
        .first()
    )
    if not s:
        raise HTTPException(status_code=404, detail="Session not found")

    # FIX-A：totp 令牌（Agent 作用域）只能读它自己那个 Agent 的会话
    require_totp_scope(req, s.agent_hash)

    agent = db.query(AgentProfile).filter(
        AgentProfile.hash == s.agent_hash,
        AgentProfile.user_id == user_id,
    ).first()
    return serialize_session_detail(s, agent)


# ==========================================
# 消息分页（P1-C-4 私聊消息分页 + 前端轻量化）
# ==========================================
#
# 行为与 routers/group.py:317-333 (GET /{group_id}/messages) 对齐：
# - before 缺：返最新 limit 条（newest-first 后转 oldest-first）
# - before 给：返 timestamp < before 的最新 limit 条
# - 时序正序（oldest → newest）返回，方便前端 prepend
# - 鉴权：会话语义上属于 user_id 拥有；不存在或越权返 404
# - 返 {messages: [...]} 形式，方便扩展 metadata 字段
#
# 路由注册位置：本端点放在 `/sessions/{id}/messages`，必须放在
# `/sessions/{id}` 之后，确保 FastAPI 路由匹配正确（否则会被 detail 端点吞掉）。
@router.get("/api/chat/sessions/{session_id}/messages")
async def get_session_messages(
    session_id: str,
    req: Request,
    before: Optional[str] = Query(
        None,
        description="ISO 8601 时间戳；仅返此时间之前的消息（缺省 = 最新）",
    ),
    limit: int = Query(30, ge=1, le=200, description="上限 200，默认 30"),
    user_id: int = Depends(get_agent_scoped_user_id),
    db: Session = Depends(get_db),
):
    """Cursor 分页拉取私聊会话消息。"""
    from services.chat_service import ChatService
    from models.database import ConversationSession

    # FIX-A：先取会话归属 + totp 作用域校验（totp 令牌只能读它自己那个 Agent 的会话）
    session = db.query(ConversationSession).filter(
        ConversationSession.session_id == session_id,
        ConversationSession.user_id == int(user_id),
    ).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    require_totp_scope(req, session.agent_hash)

    messages = ChatService.get_messages_paginated(
        session_id=session_id,
        user_id=int(user_id),
        before=before,
        limit=limit,
    )
    messages = _enrich_messages_with_ui(db, messages, session_id, session.agent_hash)
    return {"messages": messages}


@router.post("/api/chat/sessions/{session_id}/messages/{message_id}/ui")
async def submit_ui_choice(
    session_id: str,
    message_id: str,
    body: UISubmitRequest,
    req: Request,
    user_id: int = Depends(get_agent_scoped_user_id),
    _csrf: None = Depends(csrf_protect),
    db: Session = Depends(get_db),
):
    """提交 GenUI 交互卡片选择：首次落库并判分，已提交则幂等返回原状态（不可变）。"""
    from models.database import ChatHistory, ConversationSession

    try:
        session = db.query(ConversationSession).with_for_update().filter(
            ConversationSession.session_id == session_id,
            ConversationSession.user_id == int(user_id),
        ).first()
    except Exception:
        db.rollback()
        session = db.query(ConversationSession).filter(
            ConversationSession.session_id == session_id,
            ConversationSession.user_id == int(user_id),
        ).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    require_totp_scope(req, session.agent_hash)

    messages = _parse_session_messages(session)
    target_idx = -1
    target_msg = None
    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            continue
        if _derive_message_id(m) == message_id:
            target_idx = i
            target_msg = m
            break
    if target_msg is None:
        raise HTTPException(status_code=404, detail="Message not found")
    spec = target_msg.get("ui")
    if not isinstance(spec, dict):
        raise HTTPException(status_code=404, detail="UI card not found")

    # 重读 ChatHistory 投影里已落的状态（幂等：先写者赢，不改写）
    ch_rows = db.query(ChatHistory).filter(
        ChatHistory.session_id == session_id,
        ChatHistory.agent_hash == session.agent_hash,
    ).with_for_update().all()
    ch_row = None
    ch_state = None
    for row in ch_rows:
        meta = row.meta if isinstance(row.meta, dict) else None
        if not meta:
            continue
        if meta.get("message_id") == message_id and isinstance(meta.get("ui"), dict):
            ch_row = row
            st = meta.get("ui_state")
            if isinstance(st, dict) and st.get("submitted"):
                ch_state = st

    local_state = target_msg.get("ui_state")
    if isinstance(ch_state, dict) and ch_state.get("submitted"):
        return {"ok": True, "state": ch_state}
    if isinstance(local_state, dict) and local_state.get("submitted"):
        return {"ok": True, "state": local_state}

    # 校验 choice 属于某一 choice 块的 options
    choice = body.choice
    picked_values = [str(v) for v in choice] if isinstance(choice, list) else [choice]
    if not picked_values or any(not isinstance(v, str) or not v for v in picked_values):
        raise HTTPException(status_code=400, detail="choice 无效")
    matched_block = None
    for cb in _iter_choice_blocks(spec):
        opts = {str(o.get("value")) for o in (cb.get("options") or [])
                if isinstance(o, dict)}
        if all(v in opts for v in picked_values):
            matched_block = cb
            break
    if matched_block is None:
        raise HTTPException(status_code=400, detail="choice 不在 options 中")
    if not matched_block.get("multiple") and len(picked_values) > 1:
        raise HTTPException(status_code=400, detail="该题为单选，只能提交一个选项")

    if matched_block.get("survey") is True:
        # survey：非判分选择，不计算对错
        correct = None
    else:
        answer = matched_block.get("answer")
        if matched_block.get("multiple"):
            ans_set = {str(a) for a in (answer if isinstance(answer, list) else [answer])}
            correct = set(picked_values) == ans_set
        else:
            ans_val = answer[0] if isinstance(answer, list) and len(answer) == 1 else answer
            correct = picked_values[0] == str(ans_val)

    state = {
        "picked": choice,
        "submitted": True,
        "correct": None if correct is None else bool(correct),
        "at": datetime.utcnow().isoformat(),
    }

    new_msg = dict(target_msg)
    new_msg["ui_state"] = state
    messages[target_idx] = new_msg
    session.messages = json.dumps(messages, ensure_ascii=False)
    if ch_row is not None:
        new_meta = dict(ch_row.meta) if isinstance(ch_row.meta, dict) else {}
        new_meta["ui_state"] = state
        ch_row.meta = new_meta
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="保存卡片状态失败")
    return {"ok": True, "state": state}


@router.delete("/api/chat/sessions/{session_id}")
async def archive_session(
    session_id: str,
    req: Request,
    user_id: int = Depends(get_agent_scoped_user_id),
    db: Session = Depends(get_db),
    _csrf: None = Depends(csrf_protect),
) -> dict:
    """
    归档会话
    """
    from models.database import ConversationSession

    # FIX-A：先取会话归属 + totp 作用域校验（totp 令牌只能归档它自己那个 Agent 的会话）
    session = db.query(ConversationSession).filter(
        ConversationSession.session_id == session_id,
        ConversationSession.user_id == int(user_id),
    ).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    require_totp_scope(req, session.agent_hash)

    service = WebChannelService(db, user_id)
    success = service.archive_session(session_id)

    if not success:
        raise HTTPException(status_code=404, detail="Session not found")

    return {"status": "ok", "message": "Session archived"}
