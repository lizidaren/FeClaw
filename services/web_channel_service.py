"""
Web 渠道服务 - ChatService 的 Web 适配层

职责：
- 会话管理（数据库 CRUD）
- 将 ChatService 事件流转换为 SSE 格式
- 图片处理（保存到 VFS，通知 Agent）
- 不重复实现聊天逻辑，调用统一的 ChatService
"""
import asyncio
import hashlib
import json
import base64
import time
import logging
import os
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple, Union
from sqlalchemy.orm import Session

import httpx

from models.database import ConversationSession
from models.chat import ChatEventType
from config import settings
from services.chat_service import ChatService
from models.chat_input import ChatInput, Attachment
from services.storage_service import StorageService
from services.vfs_image_dedup import VFSImageDeduplicationService
from services.message_store import (
    MessageRecord,
    MessageStore,
    MessageStoreConflictExhausted,
    message_store_enabled,
)
from utils.url_validation import validate_public_http_url

# 渠道定义
CHANNEL_WECHAT = "wechat"
CHANNEL_WEB = "web"
# 移动端渠道：与 Web 共享同一份会话存储，但 topic 前缀独立
# （隔离：mobile 和 web 的会话不会互相出现在对方的列表里）
CHANNEL_MOBILE = "mobile"

# R3b / T05：失败类 outcome（与方案 §5.4 对齐）。ERROR 之后的终止 DONE
# 不得把已知失败翻成 succeeded；前端据此显示「未完成 / 保留部分内容」。
_FAILED_OUTCOMES = {"failed", "partial", "cancelled", "unknown"}

logger = logging.getLogger(__name__)


def is_web_show_tool_calls_enabled(agent_hash: Optional[str]) -> bool:
    """读 channels/web/show_tool_calls（effective config，含默认 True）。

    读失败 → False + log warning（fail-closed，不能因配置读取失败阻断对话）。
    """
    if not agent_hash:
        return False
    try:
        from services.agent_tools_service import AgentToolsService
        service = AgentToolsService(agent_hash)
        cfg = service.get_effective_config("web")
        return bool(cfg.get("show_tool_calls"))
    except Exception as e:
        logger.warning(
            "[WebChannel] 读取 show_tool_calls 配置失败，按关闭处理 "
            f"(agent={agent_hash}): {e}"
        )
        return False


# ── P0-1：同会话串行化（进程内）───────────────────────────────────────────
#
# 根因：``chat_stream`` 先把 ``session.messages`` 快照成模型上下文、再写本轮
# user 消息，且没有 per-session 串行化。同会话并发时，后到者会快照到对方刚写入
# 的 user，模型收到两条连续 user 后按前一条作答；随后两个 assistant 互相覆盖，
# 后到者的回答永久丢失（HTTP 200、done succeeded/history_persisted=true）。
#
# 修复必须在服务端做：按 ``session_id`` 的进程内 ``asyncio.Lock`` 把「快照历史 →
# 写本轮 user → 模型 → 写 assistant → 终止 DONE」整轮串行化。锁按 event loop
# 隔离（``asyncio.Lock`` 绑定 loop；测试会为每个 ``asyncio.run`` 新建 loop，复用
# 别的 loop 的锁会 RuntimeError），且无人使用时从登记表移除，避免无限增长。
# 多进程 / 多 worker 仍不共享这把锁（见交接「未验证项」）。

class _SessionTurnLocks:
    """按 ``session_id`` 的进程内串行化锁登记表（event-loop 感知）。"""

    def __init__(self) -> None:
        self._entries: Dict[str, Dict[str, Any]] = {}
        self._guard = threading.Lock()

    def _join(self, session_id: str, loop) -> Dict[str, Any]:
        with self._guard:
            entry = self._entries.get(session_id)
            if entry is None or entry["loop"] is not loop:
                # 换 loop（测试 / 多线程各自的 loop）时换一把新锁，绝不复用旧 loop 的锁。
                entry = {"loop": loop, "lock": asyncio.Lock(), "waiters": 0}
                self._entries[session_id] = entry
            entry["waiters"] += 1
            return entry

    def _leave(self, session_id: str, entry: Dict[str, Any]) -> None:
        with self._guard:
            entry["waiters"] -= 1
            if entry["waiters"] <= 0 and self._entries.get(session_id) is entry:
                self._entries.pop(session_id, None)

    @asynccontextmanager
    async def hold(self, session_id: str):
        loop = asyncio.get_running_loop()
        entry = self._join(session_id, loop)
        try:
            async with entry["lock"]:
                yield
        finally:
            self._leave(session_id, entry)

    def active_sessions(self) -> int:
        with self._guard:
            return len(self._entries)


_SESSION_TURN_LOCKS = _SessionTurnLocks()


def compose_history_persisted(
    *,
    known_failure: Optional[Dict[str, Any]],
    done_meta: Optional[Dict[str, Any]],
    user_persisted: Optional[bool],
) -> bool:
    """合成终止 DONE 的 ``history_persisted``（跨事件边界覆盖 ChatService 的 DONE）。

    * 已知失败（failed/partial/cancelled/unknown）一律 False —— 不得宣称已保存。
    * 旧路径（``user_persisted is None``）沿用 R3b 语义：只信 DONE 的 metadata。
    * 新路径（MessageStore）：本请求的**权威消息 + 必要投影**要全部达契约才 True，
      即「用户消息批」与「assistant 批」都 ``history_persisted=True``。
    """
    if known_failure is not None:
        return False
    from_done = bool((done_meta or {}).get("history_persisted", False))
    if user_persisted is None:
        return from_done
    return bool(user_persisted) and from_done


# ── R5c：per-run 事件总线的唯一订阅入口（SSE/WS 只订阅，不驱动执行）──────────
#
# 总线实现只有一份：``services.run_supervisor.RunEventBus``（进程内 asyncio
# pub/sub）。本函数是 Web 渠道侧的公开 seam：
#   * 只从当前 app 的 RunSupervisor 订阅 ``run_id`` 的事件；
#   * 客户端断开 = 关闭这个 async generator = 退订；它**没有** cancel run 的路径，
#     所以断连不会杀掉独立执行 task（执行归属见 RunSupervisor）。
#   * supervisor 未接线（flag 关闭 / 非 runner 路径）时明确返回不可用，绝不伪装执行。
def subscribe_run_events(run_id: str):
    """返回订阅 ``run_id`` 事件的 async iterator（SSE 事件字符串）。"""
    from services.run_supervisor import get_supervisor, sse_event

    supervisor = get_supervisor()
    if supervisor is None:
        async def _unavailable():
            yield sse_event("done", {
                "run_id": run_id,
                "outcome": "unknown",
                "error_code": "runner_unavailable",
                "history_persisted": None,
                "usage": {},
                "missing": True,
            })

        return _unavailable()
    return supervisor.subscribe(run_id)


# ── R8b：IM 分支的 durable 接受（显式 flag，缺省关闭）───────────────────────
#
# 规格 R8 第 1 条：「dispatch 前先 durable accept，IRQ 来源和去重键持久化」。
# IM 渠道当前的 `use_message_store=False` 分支只写会话消息 + 投递进程内 IRQ，
# 没有 run 记录，客户端重试也无从幂等。这里把 **IM 入口**接到
# ``ExecutionStore.accept_run``：
#   * 只在显式 flag + 调用方给出稳定 ``client_request_id`` 时启用；缺省关闭时
#     逐字走旧路径（不建 run、不改变 SSR/IRQ 行为）。
#   * 接受在 ``add_message`` / IRQ dispatch **之前**（先 durable 再副作用）。
#   * 同 ``client_request_id`` 同 payload ⇒ 命中已有 run（``created=False``）：
#     不重复写用户消息、不重复投递 IRQ（幂等）；同 ID 异 payload ⇒ 流内 error+DONE。
#   * 启用前必须由 R9 提供 run 的 claim/finish（WorkLoop 或 Runner）；否则 run 会停在
#     queued —— 这是刻意不做的边界，本模块不伪造执行者。
IM_DURABLE_ACCEPT_ENV = "FECLAW_IM_DURABLE_ACCEPT"


def im_durable_accept_enabled(environ: Optional[Dict[str, str]] = None) -> bool:
    """IM durable 接受是否启用（**缺省 False**）。环境变量同名优先于 settings。"""
    import os

    env = os.environ if environ is None else environ
    raw = (env.get(IM_DURABLE_ACCEPT_ENV) or "").strip().lower()
    if raw in ("1", "true", "on", "yes", "enable", "enabled"):
        return True
    if raw in ("0", "false", "off", "no", "disable", "disabled"):
        return False
    try:
        return bool(getattr(settings, "FECLAW_IM_DURABLE_ACCEPT", False))
    except Exception:  # pragma: no cover - config 不可用时保守关闭
        return False


def _ledger_session_factory():
    """按 §A.7 取**模块级 SessionLocal 的当前绑定**（不复用请求 session）。"""
    from models import database as _database

    return _database.SessionLocal()


class ImAcceptConflict(RuntimeError):
    """IM durable 接受命中「同 client_request_id、不同 payload」。"""


class AgentNotSpecifiedError(ValueError):
    """请求没有显式指定 Agent。"""


class AgentOwnershipError(PermissionError):
    """请求的 Agent 不属于当前用户（不存在时也使用此错误，避免信息泄露）。"""


class SessionNotFoundError(LookupError):
    """会话不存在，或会话的 Agent / channel 与当前请求不匹配。"""


def _create_attachment_storage():
    """附件（图片 / 文档）读写的 storage 后端。

    按 ``settings.STORAGE_MODE`` 走既有 ``create_file_storage()`` 工厂：``auto``
    在 COS 未配置时回退 LocalStorage。若配置模式本身不可用（如强制 cos 但缺
    bucket / 密钥），同样回退 LocalStorage —— 附件是用户本轮的核心输入，宁可
    落本地也不能静默变成「上传失败」。两个后端都不可用时抛出，由调用方转成
    明确失败，绝不报 succeeded。

    P0-4：文档自动解析原先硬用 COS-only 的 ``StorageService()``，本地部署下
    ``.md/.pdf`` 附件必然读不到内容、被误送进 OCR 分支；改为与图片同源的工厂。
    """
    from services.file_storage import create_file_storage

    mode = str(getattr(settings, "STORAGE_MODE", "auto") or "auto").strip().lower()
    try:
        return create_file_storage(mode=mode)
    except Exception as exc:  # noqa: BLE001 - 配置不可用不得让图片静默丢失
        logger.warning(
            "[FeClaw] image storage mode %r unavailable (%s); falling back to LocalStorage",
            mode, exc,
        )
    return create_file_storage(mode="local")


def _create_image_storage():
    """图片落盘用的 storage 后端（历史名，等价于附件工厂）。"""
    return _create_attachment_storage()


async def _download_and_save_image_to_vfs(image_url: str, user_id: int, agent_hash: str = None) -> Tuple[Optional[str], Optional[bytes]]:
    """
    保存图片到 Agent VFS 工作区（与微信端共用相同逻辑）

    Args:
        image_url: 图片 URL 或 data:image/...;base64,... URI
        user_id: 用户 ID（用于去重回退）
        agent_hash: Agent hash（用于确定存储路径）

    Returns:
        VFS 文件路径，失败返回 None
    """
    if not image_url:
        return None, None

    try:
        # 前端预签名 PUT 直传：image_url 本身已是 VFS 里的 workspace/images/ 路径。
        # 不重新保存、不做去重 —— 对象已在存储中，只读回字节供视觉/描述使用。
        _vfs_raw = str(image_url).strip()
        _vfs_rel = _vfs_raw.lstrip('/')
        if _vfs_rel.startswith('workspace/images/'):
            if '..' in _vfs_rel:
                logger.warning(f"[FeClaw] Reject VFS image path with traversal: {image_url!r}")
                return None, None
            vfs_path = '/' + _vfs_rel
            storage = _create_image_storage()
            if agent_hash:
                abs_key = f"feclaw/agents/{agent_hash}/{vfs_path.lstrip('/')}"
            else:
                abs_key = f"feclaw/user_workspaces/{user_id}/{vfs_path.lstrip('/')}"
            image_bytes = storage.get_file_content(abs_key)
            if image_bytes is None:
                logger.warning(f"[FeClaw] Direct-uploaded image not found in VFS: {vfs_path}")
                return None, None
            logger.info(f"[FeClaw] Reusing direct-uploaded VFS image: {vfs_path}")
            return vfs_path, image_bytes

        # 处理 data URI 或直接 URL
        if image_url.startswith('data:'):
            # data:image/png;base64,... 格式
            header, data = image_url.split(',', 1)
            image_bytes = base64.b64decode(data)
        else:
            # 下载 URL（Q19/C8：SSRF 防护 —— 禁私网/回环/云元数据）
            if not validate_public_http_url(image_url):
                logger.warning(f"[FeClaw] SSRF blocked: {image_url!r}")
                return None, None
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
                response = await client.get(image_url)
                response.raise_for_status()
                image_bytes = response.content

        # P0-2：图片后端必须走既有 storage 工厂（按 STORAGE_MODE，COS 不可用时
        # auto 回退 LocalStorage），不得硬用 COS-only 的 ``StorageService()``；
        # 去重清单与图片本体使用同一个后端。
        storage = _create_image_storage()

        # 🔄 图片去重检查
        dedup = VFSImageDeduplicationService(
            user_id=str(user_id), agent_hash=agent_hash, storage_service=storage,
        )
        existing_path = dedup.find_duplicate(image_bytes)
        if existing_path:
            # 图片已存在，直接复用
            logger.info(f"[FeClaw] Image deduplicated: reusing {existing_path}")
            return existing_path, image_bytes

        # 生成文件名
        timestamp = int(time.time() * 1000)
        filename = f"temp_{timestamp}.png"
        vfs_path = f"/workspace/images/{filename}"

        # 写入文件
        if agent_hash:
            abs_key = f"feclaw/agents/{agent_hash}/workspace/images/{filename}"
        else:
            abs_key = f"feclaw/user_workspaces/{user_id}/workspace/images/{filename}"
        storage.upload_file(
            file_bytes=image_bytes,
            key=abs_key
        )

        # 注册图片到去重清单
        dedup.register_image(vfs_path, image_bytes)

        logger.info(f"[FeClaw] Saved image to VFS: {vfs_path}")
        return vfs_path, image_bytes

    except Exception as e:
        logger.warning(f"[FeClaw] Failed to save image to VFS: {e}")
        return None, None


class WebChannelService:
    """Web / Mobile 渠道服务 - ChatService 的 HTTP/SSE 适配层。"""

    def __init__(
        self,
        db: Session,
        user_id: int,
        agent_hash: Optional[str] = None,
        channel: str = CHANNEL_WEB,
        message_store: Any = None,
    ):
        self.db = db
        self.user_id = user_id
        self._agent_hash = agent_hash.strip() if agent_hash else None
        self.channel = channel
        self._agent = None

        # R5b：按请求/channel 二选一（flag 缺省关闭 → 生产默认行为逐字不变）。
        # ``message_store`` 是**按请求**的覆盖值（路由从请求头透传）；None 时读环境默认。
        self._message_store_enabled = message_store_enabled(
            channel=channel, request_flag=message_store,
        )
        self._message_store = MessageStore() if self._message_store_enabled else None
        self._message_store_active = self._message_store_enabled

    def _get_owned_agent(self):
        """解析并缓存当前用户拥有的 Agent；绝不回退到默认 Agent。"""
        if not self._agent_hash:
            raise AgentNotSpecifiedError("agent_hash required")
        if self._agent is None:
            from models.database import AgentProfile
            from utils.agent_access import agent_belongs_to_user

            agent = self.db.query(AgentProfile).filter(
                AgentProfile.hash == self._agent_hash,
            ).first()
            if not agent_belongs_to_user(agent, self.user_id):
                raise AgentOwnershipError("agent not owned by user")
            self._agent = agent
        return self._agent

    async def resolve_agent(
        self,
        query_agent_hash: Optional[str] = None,
        body_agent_hash: Optional[str] = None,
        channel: Optional[str] = None,
    ):
        """按 body > query 的优先级解析 Agent，并校验归属。"""
        selected_hash = (body_agent_hash or query_agent_hash or "").strip()
        if not selected_hash:
            raise AgentNotSpecifiedError("agent_hash required")
        self._agent_hash = selected_hash
        self._agent = None
        if channel:
            self.channel = channel
        return self._get_owned_agent()

    @property
    def agent_hash(self) -> str:
        """返回已通过 ownership 校验的 Agent hash。"""
        return self._get_owned_agent().hash
    
    async def chat_stream(
        self,
        user_input: str,
        session_id: Optional[str] = None,
        image_url: Optional[str] = None,
        file_path: Optional[str] = None,
        file_name: Optional[str] = None,
        channel: Optional[str] = None,
        accepted: Optional[Dict[str, Any]] = None,
        budget_ledger: Any = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        regenerate: bool = False,
        images: Optional[List[str]] = None,
        files: Optional[List[Dict[str, str]]] = None,
    ) -> AsyncGenerator[str, None]:
        """流式聊天的 public 入口；同会话串行化后委派给 ``_chat_stream_turn``。

        P0-1：同一 ``session_id`` 的整轮处理在本进程内串行化 —— 快照历史 →
        写本轮 user → 模型 → 写 assistant → 终止 DONE 全部在同一把 per-session
        锁内完成。后到请求会等前一轮结束，随后重读权威历史再开始，不会把对方的
        user 当成自己的上下文（串答 / 后到者回答丢失）。

        参数语义见 ``_chat_stream_turn``。``model`` / ``reasoning_effort`` 为
        本轮显式覆盖（WebChat 模型滑块），缺省时运行时按渠道配置解析。
        """
        effective_channel = channel or self.channel
        if not effective_channel:
            raise ValueError("channel required")

        kwargs = dict(
            session_id=session_id,
            image_url=image_url,
            file_path=file_path,
            file_name=file_name,
            channel=effective_channel,
            accepted=accepted,
            budget_ledger=budget_ledger,
            model=model,
            reasoning_effort=reasoning_effort,
            regenerate=regenerate,
            images=images,
            files=files,
        )

        _lock_key = (session_id or "").strip()
        if not _lock_key:
            # 新会话：服务端刚生成唯一 id，本进程内不存在同会话并发者。
            async for chunk in self._chat_stream_turn(user_input, **kwargs):
                yield chunk
            return

        # P0-1：同会话整轮串行化（进程内）。客户端断开 / 取消同样走 finally 释放。
        async with _SESSION_TURN_LOCKS.hold(_lock_key):
            async for chunk in self._chat_stream_turn(user_input, **kwargs):
                yield chunk

    async def _chat_stream_turn(
        self,
        user_input: str,
        session_id: Optional[str] = None,
        image_url: Optional[str] = None,
        file_path: Optional[str] = None,
        file_name: Optional[str] = None,
        channel: Optional[str] = None,
        accepted: Optional[Dict[str, Any]] = None,
        budget_ledger: Any = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        regenerate: bool = False,
        images: Optional[List[str]] = None,
        files: Optional[List[Dict[str, str]]] = None,
    ) -> AsyncGenerator[str, None]:
        """流式聊天 - 调用统一的 ChatService（``chat_stream`` 的处理体）。

        调用方 ``chat_stream`` 已按 session_id 串行化；参数语义见其 docstring。

        Args:
            user_input: 用户输入
            session_id: 会话 ID（可选）
            image_url: 图片 URL（可选，支持 base64 data URL；旧单槽兼容）
            file_path: 文件 VFS 路径（可选，前端上传后；旧单槽兼容）
            file_name: 原始文件名（可选；旧单槽兼容）
            images: 多图片列表（可选；与 image_url 统一合并去重）
            files: 多文件列表（可选；每项 {"path", "name"}，与 file_path 统一合并去重）
            channel: 请求渠道（web / mobile）；必须与已有会话的 topic 前缀一致

        Yields:
            SSE 格式的字符串: "event: token\ndata: {...}\n\n"
        """
        effective_channel = channel or self.channel
        if not effective_channel:
            raise ValueError("channel required")
        self.channel = effective_channel

        # Web 显示工具调用开关：开 → 额外发 event: tool / tool_result；
        # 关 → 行为与旧版一致（仅 pipeline）。读失败按关闭处理，不阻断对话。
        _show_tools = is_web_show_tool_calls_enabled(self._agent_hash)

        # R5b/T06：接受事务已在路由返回响应前 commit；这里只把 accepted/run_id
        # 作为**新增事件**透传给 SSE（旧客户端忽略未知事件不崩）。
        _run_id = (accepted or {}).get("run_id")
        if accepted:
            _accepted_payload = {
                "run_id": _run_id,
                "session_id": accepted.get("session_id"),
                "state": accepted.get("state"),
                "client_request_id": accepted.get("client_request_id"),
            }
            yield f"event: accepted\ndata: {json.dumps(_accepted_payload, ensure_ascii=False)}\n\n"

        # 获取或创建会话；已有 session 必须同时匹配 user / agent / channel。
        session = self.get_or_create_session(session_id, channel=effective_channel)

        # P0-1：拿到本会话的串行化锁后，权威 messages 必须重新读一次。
        # 路由/前置校验可能已把这一行读进本请求的 identity map，SQLAlchemy 会直接
        # 返回同一实例、不重读已加载的 messages 列 —— 不 refresh 就仍会用「等锁
        # 之前」的陈旧历史快照，串答依旧发生。
        self._refresh_session_snapshot(session)

        # 附件归一化：旧单槽字段与新多附件列表统一合并 / 去重 / 校验。
        # 直接调用本方法（非 router 入口）时超限/非法路径不能半路抛 500：
        # 转成 error + 恰好一个 failed DONE。
        from services.attachment_limits import AttachmentLimitError, normalize_attachments
        try:
            _norm_images, _norm_files = normalize_attachments(
                image_url=image_url,
                images=images,
                file_path=file_path,
                file_name=file_name,
                files=files,
            )
        except AttachmentLimitError as exc:
            _att_err = {
                "code": "ATTACHMENT_INVALID",
                "message": str(exc),
                "error_code": "attachment_invalid",
                "retryable": False,
            }
            _att_done = {
                "session_id": session.session_id,
                "usage": {"input_tokens": 0, "output_tokens": 0},
                "outcome": "failed",
                "error_code": "attachment_invalid",
                "retryable": False,
                "history_persisted": False,
            }
            if _run_id:
                _att_done["run_id"] = _run_id
            yield f"event: error\ndata: {json.dumps(_att_err, ensure_ascii=False)}\n\n"
            yield f"event: done\ndata: {json.dumps(_att_done, ensure_ascii=False)}\n\n"
            return

        # ── 重新生成（regenerate）───────────────────────────────────────
        # 语义：复用会话里最后一条 user 消息（不新增 user），删除其后所有旧的
        # assistant / tool 消息（持久化），再把「最后一条 user 之前」的历史送给
        # ChatService（当前 user 文本由 ChatInput 传入，避免重复）。只支持 classic
        # 私聊 + web/mobile，且 message_store 新路径不兼容（拒绝而不是静默重复写）。
        _regen_history_end: Optional[int] = None
        if regenerate:
            def _regen_error_sse(code: str, message: str):
                err = {
                    "code": code,
                    "message": message,
                    "error_code": code.lower(),
                    "retryable": False,
                }
                done = {
                    "session_id": session.session_id,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                    "outcome": "failed",
                    "error_code": code.lower(),
                    "retryable": False,
                    "history_persisted": False,
                }
                if _run_id:
                    done["run_id"] = _run_id
                return (
                    f"event: error\ndata: {json.dumps(err, ensure_ascii=False)}\n\n"
                    f"event: done\ndata: {json.dumps(done, ensure_ascii=False)}\n\n"
                )

            if getattr(self, "_message_store_active", False):
                yield _regen_error_sse(
                    "REGENERATE_UNSUPPORTED",
                    "重新生成暂不支持 message store 新路径（请关闭 message store 重试）",
                )
                return
            if self._is_im_agent():
                yield _regen_error_sse(
                    "REGENERATE_UNSUPPORTED",
                    "重新生成仅支持 classic 私聊",
                )
                return
            _regen_messages = self._parse_messages(session.messages)
            _regen_last_user_idx = None
            for _idx in range(len(_regen_messages) - 1, -1, -1):
                _m = _regen_messages[_idx]
                if isinstance(_m, dict) and _m.get("role") == "user":
                    _regen_last_user_idx = _idx
                    break
            if _regen_last_user_idx is None:
                yield _regen_error_sse(
                    "REGENERATE_NO_USER_MESSAGE",
                    "重新生成失败：会话里找不到可复用的用户消息",
                )
                return
            _last_user_msg = _regen_messages[_regen_last_user_idx]
            if (str(_last_user_msg.get("content") or "").strip()
                    != str(user_input or "").strip()):
                yield _regen_error_sse(
                    "REGENERATE_CONTENT_MISMATCH",
                    "重新生成失败：内容与会话最后一条用户消息不一致",
                )
                return
            # 防丢：开始 regenerate 时**不删**会话里最后一条 user 之后的旧消息
            # （旧 assistant 保持 DB 原样），只在**本轮成功**后保存新 assistant
            # 时才裁掉旧部分；生成失败/取消/中断则旧答案原封不动。
            # 送给 ChatService 的 history 只保留「最后一条 user 之前」的消息
            _regen_history_end = _regen_last_user_idx

        # 图片处理（与微信端相同的逻辑）
        # 多图：逐张落 VFS + vision 直通/预描述，提示词前缀每张各自一块
        actual_user_input = user_input
        _image_results: List[Dict[str, Any]] = []  # {source, vfs_path, data_url}
        if _norm_images:
            # 按本轮「有效模型」判断（model 由 router 解析为 effective_model），
            # 不能用 MAIN_TEXT_MODEL 默认值：否则滑块切到多模态模型也会被误判走预识别。
            _vision_ok = False
            try:
                from services.model_registry import model_supports_vision, main_model_supports_vision
                _vision_ok = model_supports_vision(model) if model else main_model_supports_vision()
            except Exception as e:
                logger.warning(f"[FeClaw] model vision check failed, fallback to pre-description: {e}")

            _image_prefixes: List[str] = []
            for _img_source in _norm_images:
                # 下载图片并保存到用户VFS工作区
                vfs_path, image_bytes = await _download_and_save_image_to_vfs(
                    _img_source, self.user_id, agent_hash=self.agent_hash,
                )
                if not vfs_path:
                    # P0-2：图片是本轮请求的**核心输入**。落盘最终失败时绝不能带着
                    # 「【图片上传失败】」文本去调模型、再把终止 DONE 报成 succeeded。
                    # 这里直接以 error + 恰好一个 failed DONE 终止：不写用户消息、
                    # 不进模型，history_persisted=false（没有把半截内容说成已保存）。
                    logger.warning("[FeClaw] Failed to save image to VFS (hard failure)")
                    _img_err = {
                        "code": "IMAGE_UPLOAD_FAILED",
                        "message": "图片保存失败，本次请求未发送给模型，可重试。",
                        "error_code": "image_upload_failed",
                        "retryable": True,
                    }
                    yield (
                        "event: error\ndata: "
                        + json.dumps(_img_err, ensure_ascii=False)
                        + "\n\n"
                    )
                    yield (
                        "event: done\ndata: "
                        + json.dumps({
                            "session_id": session.session_id,
                            "usage": {"input_tokens": 0, "output_tokens": 0},
                            "outcome": "failed",
                            "error_code": "image_upload_failed",
                            "retryable": True,
                            "history_persisted": False,
                        }, ensure_ascii=False)
                        + "\n\n"
                    )
                    return

                # 图片直通（Q16）：主模型 supports_vision ⇒ 图片作为 image block 直接发主模型，
                # 不再预识别转文字；仅当模型不支持 vision 时才回退到旧的预描述。
                _image_data_url = None
                image_desc = None
                if _vision_ok and image_bytes:
                    # 直接把图片字节转 data URL，作为 image block 发主模型
                    try:
                        from services.image_describer import _detect_image_format
                        _mime = f"image/{_detect_image_format(image_bytes)}"
                        _image_data_url = f"data:{_mime};base64,{base64.b64encode(image_bytes).decode('utf-8')}"
                        logger.info(f"[FeClaw] Image passthrough (vision model): {vfs_path} → image block ({_mime}, {len(image_bytes)} bytes), skipping pre-description")
                    except Exception as e:
                        logger.warning(f"[FeClaw] build image data URL failed, fallback to pre-description: {e}")
                        _image_data_url = None

                if not _image_data_url:
                    # 回退：主模型不支持 vision（或 data URL 构建失败）⇒ 旧的预描述
                    try:
                        # 根据 sr_enabled 决定预识别模式
                        from models.database import AgentProfile
                        _ap = self.db.query(AgentProfile).filter(
                            AgentProfile.hash == self.agent_hash
                        ).first()
                        _use_4d = _ap and not _ap.sr_enabled

                        if image_bytes:
                            if _use_4d:
                                from services.image_describer import describe_image_4d
                                image_desc = await describe_image_4d(image_bytes, timeout=15.0)
                            else:
                                from services.image_describer import describe_image_3d
                                image_desc = await describe_image_3d(image_bytes, timeout=15.0)
                    except Exception as e:
                        logger.warning(f"[FeClaw] Pre-LLM image description failed: {e}")

                # 构建提示词（直通时不含「图片概述」，模型直接看图）
                prefix_parts = [
                    "\n【用户上传图片】",
                    f"图片路径: {vfs_path}",
                    "⚠️ 后续任何工具调用中如需引用此图片，必须使用上述「图片路径」的值，不得使用其他路径或自己构造路径（如 current_image.png 等）。",
                ]
                if image_desc:
                    prefix_parts.append(f"图片概述: {image_desc}")
                    prefix_parts.append("")
                    prefix_parts.append("（以上为预识别描述，供参考。）")

                # 发送预识别结果为主管 SSE 事件（可点击展开）
                if image_desc:
                    _pipeline_data = json.dumps({
                        "content": "📷 图片预识别完成",
                        "result_preview": image_desc[:2000],
                        "done": True,
                        "tool": "image_describer",
                        "query": "图片分析"
                    }, ensure_ascii=False)
                    yield f"event: pipeline\ndata: {_pipeline_data}\n\n"

                _image_prefixes.append("\n".join(prefix_parts))
                _image_results.append({
                    "source": _img_source,
                    "vfs_path": vfs_path,
                    "data_url": _image_data_url,
                })
                logger.info(f"[FeClaw] Image saved to VFS: {vfs_path}" + (f", described ({len(image_desc)} chars)" if image_desc else ""))

            if _image_prefixes:
                _joined_prefix = "\n".join(_image_prefixes)
                if actual_user_input:
                    actual_user_input = _joined_prefix + "\n\n" + actual_user_input
                else:
                    actual_user_input = _joined_prefix
        
        # 文件/压缩包处理：前端已上传到 VFS，注入路径信息
        # 多文件：每个文件各自一块前缀（互不覆盖），每个文件都记一条日志。
        _index_tasks: List[Any] = []  # 持有后台索引任务引用（防 GC 提前回收）
        if _norm_files:
            file_prefix_blocks: List[str] = []
            for _file_item in _norm_files:
                _fpath = _file_item["path"]
                _fname = _file_item.get("name") or _fpath.replace("\\", "/").rsplit("/", 1)[-1]
                logger.info(f"[FeClaw] Processing attachment file: {_fpath} ({_fname})")
                import os as _os
                if _fpath.lower().endswith('.zip'):
                    # ── Zip 解包 ──
                    zip_prefix = f"\n【用户上传压缩包{('（' + _fname + '）') if _fname else ''}】\n"
                    try:
                        import zipfile, tempfile, os as zip_os
                        from services.storage_service import StorageService

                        # 从 VFS 下载 zip
                        agent_hash = self.agent_hash
                        abs_key = f"feclaw/agents/{agent_hash}/{_fpath.lstrip('/')}"
                        storage = StorageService()
                        zip_bytes = storage.get_file_content(abs_key)

                        if zip_bytes:
                            # 解压到临时目录
                            zip_tmp = tempfile.mktemp(suffix='.zip')
                            with open(zip_tmp, 'wb') as f:
                                f.write(zip_bytes)

                            extract_dir = tempfile.mkdtemp()
                            zip_name_no_ext = _os.path.splitext(_os.path.basename(_fpath))[0]
                            extracted_files = []

                            with zipfile.ZipFile(zip_tmp, 'r') as zf:
                                for info in zf.infolist():
                                    # 安全校验：防 zip bomb / 路径穿越
                                    if info.file_size > 50 * 1024 * 1024:
                                        continue  # 单文件 > 50MB 跳过
                                    if info.is_dir():
                                        continue
                                    # 防止路径穿越
                                    safe_path = _os.path.normpath(info.filename)
                                    if safe_path.startswith('..') or _os.path.isabs(safe_path):
                                        continue

                                    # 读取到临时文件
                                    data = zf.read(info.filename)
                                    # 上传到 VFS: workspace/uploads/{zipname}/{original_path}（必须在 /workspace 下，AGSX 沙箱只挂载 /workspace）
                                    vfs_target = f"workspace/uploads/{zip_name_no_ext}/{safe_path}"
                                    vfs_key = f"feclaw/agents/{agent_hash}/{vfs_target}"
                                    storage.upload_file(data, vfs_key)
                                    extracted_files.append({
                                        "name": safe_path,
                                        "size": info.file_size,
                                        "vfs_path": vfs_target
                                    })

                            # 清理临时文件
                            zip_os.unlink(zip_tmp)
                            zip_os.rmdir(extract_dir)

                            # 构建文件列表上下文
                            file_lines = [f"解压到目录: /workspace/uploads/{zip_name_no_ext}/", "包含以下文件:"]
                            for ef in sorted(extracted_files, key=lambda x: x['name']):
                                sz = ef['size']
                                sz_str = f"{sz/1024:.0f} KB" if sz < 1024*1024 else f"{sz/1024/1024:.1f} MB"
                                file_lines.append(f"  📄 /{ef['vfs_path']}  ({sz_str})")
                            file_lines.append("提示：Agent 可使用 VFS 或 parse_file 工具处理各文件。")

                            zip_prefix = "\n".join([zip_prefix] + file_lines) + "\n"

                            file_prefix_blocks.append(zip_prefix)
                            logger.info(f"[FeClaw] Zip extracted: {_fname or _fpath} -> {len(extracted_files)} files")
                        else:
                            # 下载失败
                            fallback = f"\n【注意】压缩包{_fname or _fpath}下载失败，请尝试重新上传。\n"
                            file_prefix_blocks.append(fallback)
                    except Exception as e:
                        logger.warning(f"[FeClaw] Zip extraction failed: {e}")
                        err_msg = f"\n【注意】压缩包{_fname or _fpath}解压失败，可直接使用原始文件路径。\n"
                        file_prefix_blocks.append(err_msg)
                else:
                    # 非 zip 文件：自动提取文档内容（类似图片预识别）
                    file_suffix = f"（{_fname}）" if _fname else ""
                    _abs_file_path = _fpath if str(_fpath).startswith('/') else '/' + str(_fpath).lstrip('/')
                    file_prefix_parts = [
                        f"\n【用户上传文件{file_suffix}】",
                        f"文件路径: {_abs_file_path}",
                    ]

                    # 自动提取文档内容
                    parsed_content = None
                    # 注意：这里必须是**后缀**（".md"），不是整条路径 —— 旧实现把
                    # 整个 _fpath 当 suffix 传给 tempfile.mktemp()，会拼出
                    # <tmp>/workspace/uploads/note.md 这种不存在的目录（P0-4 实测）。
                    _ext = os.path.splitext(_fpath or "")[1].lower()
                    _doc_exts = {".pdf", ".docx", ".pptx", ".xlsx", ".txt", ".md", ".json", ".csv", ".yaml", ".xml"}
                    abs_key = None
                    _storage = None
                    if any(_ext.endswith(e) for e in _doc_exts):
                        try:
                            import tempfile
                            from services.tools.universal_parser import _extract_text
                            agent_hash = self.agent_hash
                            abs_key = f"feclaw/agents/{agent_hash}/{_fpath.lstrip('/')}"
                            # P0-4：按 STORAGE_MODE 选后端（本地部署直接读本地文本），
                            # 不再硬用 COS-only 的 StorageService()。
                            _storage = _create_attachment_storage()
                            _data = _storage.get_file_content(abs_key)
                            if _data:
                                _tmp = tempfile.mktemp(suffix=_ext)
                                with open(_tmp, "wb") as f:
                                    f.write(_data)
                                parsed_content = _extract_text(_tmp, max_chars=5000)
                                import os as _os2
                                _os2.unlink(_tmp)
                                # 乱码太多 → 快速提取不可用
                                if parsed_content and parsed_content.count("\ufffd") > max(len(parsed_content) * 0.10, 50):
                                    parsed_content = None
                        except Exception as e:
                            logger.warning(f"[FeClaw] Auto-parse failed for {_fpath}: {e}")

                    if parsed_content:
                        file_prefix_parts.append(f"文档内容:\n{parsed_content[:4000]}")
                        file_prefix_parts.append("（以上为自动提取的文档内容，Agent 无需再尝试读取文件，可直接基于以上内容回答。如需完整内容或进一步分析，可使用 parse_file 工具。）")
                        _pipe_data_0 = json.dumps({
                            "content": "📄 文档自动解析完成",
                            "result_preview": parsed_content[:2000],
                            "done": True,
                            "tool": "document_extractor",
                            "query": "文档分析"
                        }, ensure_ascii=False)
                        yield f"event: pipeline\ndata: {_pipe_data_0}\n\n"

                        # 后台异步：VFS 向量索引（fire-and-forget）
                        try:
                            from services.vfs_indexer import VfsIndexer
                            _index_tasks.append(asyncio.create_task(
                                VfsIndexer(
                                    agent_hash=self.agent_hash,
                                    file_path=_fpath,
                                ).run()
                            ))
                        except Exception as _idx_e:
                            logger.warning(f"[FeClaw] 后台索引失败: {_idx_e}")
                    else:
                        # 乱码/扫描 PDF → 自动 VLM OCR（后台处理）
                        file_prefix_parts.append("（正在对文档进行 OCR 识别...）")
                        _pipe_data_1 = json.dumps({
                            "content": "🔍 正在 OCR 识别文档...",
                            "done": False,
                            "tool": "document_extractor",
                        }, ensure_ascii=False)
                        yield f"event: pipeline\ndata: {_pipe_data_1}\n\n"

                        try:
                            from services.tools.universal_parser import _vlm_chat
                            import fitz as _fitz
                            if _storage is None:
                                _storage = _create_attachment_storage()
                            _data = _storage.get_file_content(abs_key) if abs_key else None
                            if _data:
                                import tempfile as _tf
                                _tmp = _tf.mktemp(suffix=_ext)
                                with open(_tmp, "wb") as _fp:
                                    _fp.write(_data)
                                _imgs = []
                                with _fitz.open(_tmp) as _doc:
                                    for _i in range(min(len(_doc), 15)):
                                        _pix = _doc[_i].get_pixmap(dpi=200)
                                        _p = _tf.mktemp(suffix=".png")
                                        _pix.save(_p)
                                        _imgs.append(_p)
                                if _imgs:
                                    _vlm_text = await _vlm_chat(
                                        _imgs,
                                        "识别全部内容，保留题号、题干、数学公式($...$)、表格数据。",
                                        settings.QWEN_API_KEY
                                    )
                                    import os as _os4
                                    for _p in _imgs:
                                        try: _os4.unlink(_p)
                                        except: pass
                                    try: _os4.unlink(_tmp)
                                    except: pass

                                    if _vlm_text and len(_vlm_text) > 100:
                                        file_prefix_parts = [
                                            f"\n【用户上传文件{file_suffix}】",
                                            f"文件路径: {_abs_file_path}",
                                            f"【文档 OCR 识别结果】\n{_vlm_text[:6000]}",
                                            "（以上为自动识别结果）",
                                        ]
                                        _pipe_data_2 = json.dumps({
                                            "content": "📄 文档 OCR 识别完成",
                                            "result_preview": _vlm_text[:2000],
                                            "done": True,
                                        }, ensure_ascii=False)
                                        yield f"event: pipeline\ndata: {_pipe_data_2}\n\n"
                                    else:
                                        _pipe_data_3 = json.dumps({
                                            "content": "❌ OCR 识别失败",
                                            "done": True,
                                        }, ensure_ascii=False)
                                        yield f"event: pipeline\ndata: {_pipe_data_3}\n\n"
                        except Exception as e:
                            logger.warning(f"[FeClaw] VLM OCR failed: {e}")
                            _pipe_data_4 = json.dumps({
                                "content": "❌ OCR 处理异常",
                                "done": True,
                            }, ensure_ascii=False)
                            yield f"event: pipeline\ndata: {_pipe_data_4}\n\n"
                        _pipe_data_5 = json.dumps({
                            "content": "📄 文档需专用工具解析",
                            "done": True,
                            "tool": "document_extractor",
                            "query": "文档分析"
                        }, ensure_ascii=False)
                        yield f"event: pipeline\ndata: {_pipe_data_5}\n\n"

                    file_prefix = "\n".join(file_prefix_parts) + "\n"
                    file_prefix_blocks.append(file_prefix)
                    logger.info(f"[FeClaw] File attached: {_fpath}" + (f" (parsed {len(parsed_content)} chars)" if parsed_content else ""))
            if file_prefix_blocks:
                _joined_files_prefix = "\n".join(file_prefix_blocks)
                if actual_user_input:
                    actual_user_input = _joined_files_prefix + "\n" + actual_user_input
                else:
                    actual_user_input = _joined_files_prefix
        # 在持久化本轮用户消息之前截取历史，避免 ChatService 再次收到当前输入。
        session_messages = self._parse_messages(session.messages)
        if _regen_history_end is not None:
            # 重新生成：当前 user 文本由 ChatInput 传入，history 不含最后一条 user
            session_messages = session_messages[:_regen_history_end]
        persisted_images = (
            [{"url": (_r.get("vfs_path") or _r.get("source"))} for _r in _image_results]
            if _image_results
            else None
        )
        persisted_files = (
            [{"path": _f["path"], "name": _f.get("name")} for _f in _norm_files]
            if _norm_files
            else None
        )

        # ── IM Agent 路由：直接走 IRQ → WorkLoop（异步处理）──
        # IM Agent 收到消息后应自主决策（不再一问一答），所以 web/mobile 私聊也走 IRQ。
        if self._is_im_agent():
            # R8b：先把「一次用户意图」durable 接受（存在 run 才 dispatch）；缺省
            # 关闭（无 client_request_id / flag 关闭）⇒ 旧路径逐字不变。
            try:
                _im_run = self._im_durable_accept(
                    channel=effective_channel,
                    session_id=session.session_id,
                    client_request_id=(accepted or {}).get("client_request_id"),
                    user_input=user_input,
                    image_url=image_url,
                    file_path=file_path,
                    file_name=file_name,
                    images=_norm_images,
                    files=_norm_files,
                )
            except ImAcceptConflict:
                yield self._im_conflict_sse(session)
                return
            if _im_run is not None and not _im_run["created"]:
                # 幂等命中：不重复写用户消息、不重复投递 IRQ。
                yield self._build_queued_sse(
                    actual_user_input, session, effective_channel,
                    run_id=_im_run["run_id"], deduplicated=True,
                    client_request_id=_im_run["client_request_id"],
                )
                return
            self.add_message(
                session,
                "user",
                user_input,
                images=persisted_images,
                files=persisted_files,
                # R5 范围明确排除 IM：即使 flag 开启也保持旧路径（只写权威，
                # 投影由 WorkLoop/IM 渠道自己的契约负责，R8 再迁移）。
                use_message_store=False,
            )
            yield self._build_queued_sse(
                actual_user_input, session, effective_channel,
                run_id=(_im_run or {}).get("run_id"),
                client_request_id=(_im_run or {}).get("client_request_id"),
            )
            return

        # R5b：附件在**写用户消息之前**构建（新路径要把它作为用户消息的必要投影字段，
        # 与 ChatService 旧路径稍后写入的 ``ChatHistory.attachments`` 逐字段一致）。
        # 多图：每张图片各一个 Attachment（各自带自己的 image_data_url）。
        chat_attachments = []
        for _r in _image_results:
            if _r.get("vfs_path"):
                chat_attachments.append(Attachment(
                    type="image",
                    url=_r["vfs_path"],
                    image_data_url=_r.get("data_url"),
                ))

        # R5b：同一请求只走一条路（flag 二选一）—— 开启时把**请求 session** 注入
        # ChatService，由它用同一个 MessageStore 写 assistant 批的权威 + 投影，
        # 不再自建 ``get_session()`` 造成「同一请求两个事务各写一半」。
        _ms_active = getattr(self, "_message_store_active", False)

        # 把**已解析**的 flag 原样下传（不让 ChatService 再读环境变量，避免两边
        # 解析出不同结论而变成「web 走旧路径 + ChatService 走新路径」的双写）。
        _ms_enabled = bool(getattr(self, "_message_store_enabled", False))

        # 调用统一的 ChatService，并把请求 channel/session 原样透传。
        chat_service = ChatService(
            agent_hash=self.agent_hash,
            channel=effective_channel,
            session_id=session.session_id,
            message_store=_ms_enabled,
            message_store_session=(self.db if _ms_active else None),
            model=model,
            reasoning_effort=reasoning_effort,
        )

        # R5c / R6 接线：Runner 注入的 RunBudgetLedger 由 supervisor 持有并在结束时
        # 先 close 再 finish_run；ChatService 复用**同一本账**（不重复分配预算），
        # 这样模型/工具/child/后台任务的花费都归到本次 run。
        if budget_ledger is not None:
            chat_service._run_budget_ledger = budget_ledger
            chat_service.run_id = (accepted or {}).get("run_id")

        # regenerate：user 消息已存在于会话，ChatHistory 投影不再写第二行 user。
        if regenerate:
            chat_service.skip_user_history_projection = True

        # 从 ConversationSession 加载“本轮之前”的历史消息并注入 ChatContext。
        if session_messages:
            _hist = []
            for m in session_messages:
                if m.get("role") not in {"user", "assistant", "tool"}:
                    continue
                _item = {"role": m.get("role", "user"), "content": m.get("content", "")}
                if m.get("ui") is not None:
                    _item["ui"] = m.get("ui")
                if m.get("ui_state") is not None:
                    _item["ui_state"] = m.get("ui_state")
                _hist.append(_item)
            chat_service.context.history = _hist
            logger.info(f"[FeClaw] Loaded {len(session_messages)} messages from session {session.session_id}")
        # ConversationSession 已提供当前会话历史，禁止 ChatService 再加载跨会话历史。
        chat_service._history_loaded_from_session = True
        logger.info(f"[FeClaw] history_loaded_from_session=True (session={session.session_id}, messages={len(session_messages)})")

        # 历史装载完成后才持久化当前用户消息，确保模型只接收一次本轮输入。
        # 新路径返回 AppendResult（权威 + 投影的真实结果），旧路径返回 None。
        # regenerate：user 消息已在会话里（前面已校验并保留），不新增。
        if regenerate:
            user_result = None
        else:
            try:
                user_result = self.add_message(
                    session,
                    "user",
                    user_input,
                    images=persisted_images,
                    files=persisted_files,
                    projection_attachments=(chat_attachments if _ms_active else None),
                )
            except MessageStoreConflictExhausted:
                # 409 领域信号：用户消息没有写入（整笔回滚），**不进模型**，
                # 但仍按 T05 契约给出「一个 error + 恰好一个终止 DONE」，
                # 绝不静默继续到下载/OCR/模型。
                _conflict_payload = {
                    "code": "REVISION_CONFLICT",
                    "message": "会话正在被并发写入，本次请求未保存，可重试。",
                    "error_code": "revision_conflict",
                    "retryable": True,
                }
                yield f"event: error\ndata: {json.dumps(_conflict_payload, ensure_ascii=False)}\n\n"
                yield (
                    "event: done\ndata: "
                    + json.dumps({
                        "session_id": session.session_id,
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                        "outcome": "failed",
                        "error_code": "revision_conflict",
                        "retryable": True,
                        "history_persisted": False,
                    }, ensure_ascii=False)
                    + "\n\n"
                )
                return

        full_response = ""
        usage = {"input_tokens": 0, "output_tokens": 0}
        tool_calls: List[Dict[str, Any]] = []
        ui_cards: List[Dict[str, Any]] = []

        # R3b / T05：SSE 终止 DONE 透传与稳定工具调用 ID。
        #   - 每次流最多一个终止 DONE：由本函数**统一在流结束后发一次**，
        #     ChatService 的 DONE 只贡献 metadata/usage，不在这里直接 return。
        #   - 遇 ERROR 不再 return：记录首个已知失败，继续消费到终止 DONE，
        #     已流出的 token 全部保留（partial 不被删除）。
        #   - ERROR 后的 DONE 不得把已知失败翻成 succeeded。
        known_failure: Optional[Dict[str, Any]] = None   # 首个失败 ERROR 的终态
        final_done_meta: Optional[Dict[str, Any]] = None  # 第一个 DONE 的 metadata
        saw_done = False

        async for event in chat_service.chat(input=ChatInput(text=actual_user_input, attachments=chat_attachments)):
            _evt_meta = event.metadata or {}
            if event.type == ChatEventType.TEXT:
                # 真正的流式：直接输出每个 token
                full_response += event.content
                yield f"event: token\ndata: {json.dumps({'content': event.content}, ensure_ascii=False)}\n\n"

            elif event.type == ChatEventType.PRE_TOOL:
                # 工具调用前的思考（可选显示）
                yield f"event: thinking\ndata: {json.dumps({'content': event.content}, ensure_ascii=False)}\n\n"

            elif event.type == ChatEventType.TOOL_CALL:
                # R3b / T05：直接使用 provider/executor 的 stable logical call id
                # （ChatService 经 metadata 透传），Web 不再另造 uuid4。
                # 旧事件流无来源 id 时用一个确定性 legacy id 兜底，保证
                # tool_call ↔ tool_result 仍能关联，且不引入随机 UUID。
                _source_id = _evt_meta.get("tool_call_id") or ""
                tool_call_id = _source_id or f"legacy-{len(tool_calls)}"
                tool_call = {
                    "id": tool_call_id,
                    "name": event.tool_name or "",
                    "args": event.tool_args if event.tool_args is not None else event.content,
                    "status": "pending",
                }
                tool_calls.append(tool_call)
                _pipe_data_6 = json.dumps({
                    'content': event.content,
                    'tool_name': event.tool_name,
                    'tool_args': event.tool_args,
                    'tool_call_id': tool_call_id,
                }, ensure_ascii=False)
                yield f"event: pipeline\ndata: {_pipe_data_6}\n\n"
                if _show_tools:
                    _tool_evt = json.dumps({
                        "tool_name": event.tool_name,
                        "tool_call_id": tool_call_id,
                        "content": event.content or "",
                    }, ensure_ascii=False)
                    yield f"event: tool\ndata: {_tool_evt}\n\n"
                # 工具调用后可能长时间无数据（工具执行中），加填充强制 CDN flush 已输出的内容
                yield f": flush {' ' * 2048}\n\n"

            elif event.type == ChatEventType.TOOL_RESULT:
                # 优先用来源 id 精确关联到对应 tool_call；旧事件流再退回
                # 「最近一个同名且未完成」的匹配。绝不另造随机 UUID。
                _source_id = _evt_meta.get("tool_call_id") or ""
                matched_call = None
                if _source_id:
                    matched_call = next(
                        (call for call in tool_calls if call["id"] == _source_id),
                        None,
                    )
                if matched_call is None:
                    matched_call = next(
                        (
                            call for call in reversed(tool_calls)
                            if call["status"] == "pending"
                            and (not event.tool_name or call["name"] == event.tool_name)
                        ),
                        None,
                    )
                if matched_call is None:
                    matched_call = {
                        "id": _source_id or f"legacy-{len(tool_calls)}",
                        "name": event.tool_name or "",
                        "args": None,
                        "status": "pending",
                    }
                    tool_calls.append(matched_call)
                matched_call["result"] = event.tool_result or event.content
                matched_call["status"] = "done"
                _pipe_data_7 = json.dumps({
                    'content': event.tool_result or event.content,
                    'tool_name': event.tool_name,
                    'tool_call_id': matched_call['id'],
                }, ensure_ascii=False)
                yield f"event: pipeline\ndata: {_pipe_data_7}\n\n"
                if _show_tools:
                    _tool_result_evt = json.dumps({
                        "tool_name": event.tool_name,
                        "tool_call_id": matched_call["id"],
                        "content": matched_call["result"] or "",
                    }, ensure_ascii=False)
                    yield f"event: tool_result\ndata: {_tool_result_evt}\n\n"
                # GenUI：render_ui 成功返回时把卡片通过独立的 ui 事件发给前端
                _ui_evt = _evt_meta.get("ui")
                if isinstance(_ui_evt, dict) and isinstance(_ui_evt.get("spec"), dict):
                    ui_cards.append(_ui_evt)
                    yield f"event: ui\ndata: {json.dumps(_ui_evt, ensure_ascii=False)}\n\n"

            elif event.type == ChatEventType.DONE:
                # ChatService 级终止 DONE：只记录，不在此 return/发事件。
                # 后续重复的 DONE 一律吸收，保证「每次流最多一个终止 DONE」。
                if not saw_done:
                    saw_done = True
                    final_done_meta = dict(_evt_meta)
                    usage = {
                        "input_tokens": _evt_meta.get("input_tokens", 0),
                        "output_tokens": _evt_meta.get("output_tokens", 0),
                    }

            elif event.type == ChatEventType.KEEPALIVE:
                # 心跳注释（加填充字节强制触发 CDN flush）
                yield ": keepalive " + ("x" * 1024) + "\n\n"

            elif event.type == ChatEventType.PIPELINE:
                # 流水线状态更新
                payload = {'content': event.content}
                if _evt_meta:
                    payload['result_preview'] = _evt_meta.get('result_preview', '')
                    payload['query'] = _evt_meta.get('query', '')
                    payload['tool'] = _evt_meta.get('tool', '')
                    payload['done'] = _evt_meta.get('done', False)
                    payload['error'] = _evt_meta.get('error', False)
                yield f"event: pipeline\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

            elif event.type == ChatEventType.SEARCH_PROGRESS:
                # 搜索结果的流式内容
                payload = {'content': event.content}
                if _evt_meta:
                    payload['query'] = _evt_meta.get('query', '')
                    payload['tool'] = _evt_meta.get('tool', '')
                yield f"event: search_progress\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

            elif event.type == ChatEventType.REASONING:
                # 深度思考推理过程
                yield f"event: reasoning\ndata: {json.dumps({'content': event.content}, ensure_ascii=False)}\n\n"

            elif event.type == ChatEventType.ERROR:
                # R3b / T05：ERROR 不再是流的终点。透传新字段（旧字段
                # code/message 保留，旧客户端忽略未知字段不崩），记录首个
                # 已知失败，然后继续消费到终止 DONE。
                err_payload = {"code": "LLM_ERROR", "message": event.error_message}
                for _k in ("outcome", "error_code", "retryable", "history_persisted"):
                    if _k in _evt_meta:
                        err_payload[_k] = _evt_meta[_k]
                yield f"event: error\ndata: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
                if known_failure is None and _evt_meta.get("outcome") in _FAILED_OUTCOMES:
                    known_failure = {
                        "outcome": _evt_meta["outcome"],
                        "error_code": _evt_meta.get("error_code"),
                        "retryable": bool(_evt_meta.get("retryable", True)),
                    }

        # 统一的唯一终止 DONE：新增字段只追加，不删旧字段（session_id/usage）。
        # 即便 ChatService 因早期失败（如配额耗尽）未发 DONE，也在这里补一个，
        # 保证客户端总能收到恰好一个终止 DONE，不会断流。
        dm = final_done_meta or {}
        final_outcome = (known_failure["outcome"] if known_failure
                         else dm.get("outcome", "succeeded"))

        # regenerate 的保存策略（防丢 / 可恢复）：
        #   * 成功（known_failure 为 None 且最终 outcome == succeeded）：先把
        #     session.messages 里最后一条 user 之后的旧消息裁掉（旧 assistant 被
        #     新回答替换），再按普通路径追加新 assistant。
        #   * 失败/取消/中断：**不动旧消息**，也**不追加**这次失败的 assistant
        #     （避免半截重复）；DONE 的 history_persisted=false，outcome 保持失败语义。
        _regen_active = _regen_history_end is not None
        _regen_succeeded = (
            _regen_active
            and known_failure is None
            and final_outcome == "succeeded"
        )

        # 保存 AI 回复及结构化工具调用，供 session detail 完整恢复。
        # 失败/部分完成时不删除已聚合的 full_response（保留部分回答）。
        #
        # R5b：新路径下 assistant 批的**权威 + 投影**已由 ChatService 用同一个
        # MessageStore / 请求 session 写过（见 chat_service._save_conversation），
        # 这里**绝不再写一次**（否则就是双写、并在权威里留下重复 assistant）。
        if not _ms_active:
            _skip_assistant_save = _regen_active and not _regen_succeeded
            if _regen_succeeded:
                # 本轮成功才裁掉「最后一条 user 之后」的旧消息（旧 assistant 被替换）。
                _cur_msgs = self._parse_messages(session.messages)
                _trim_idx = None
                for _i in range(len(_cur_msgs) - 1, -1, -1):
                    _m = _cur_msgs[_i]
                    if isinstance(_m, dict) and _m.get("role") == "user":
                        _trim_idx = _i
                        break
                if _trim_idx is not None and _trim_idx + 1 != len(_cur_msgs):
                    _trimmed = _cur_msgs[: _trim_idx + 1]
                    session.messages = json.dumps(_trimmed, ensure_ascii=False)
                    session.message_count = len(_trimmed)
                    session.updated_at = datetime.utcnow()
                    self.db.commit()
            if not _skip_assistant_save:
                # WebChat 时间线块（ChatService 本轮按到达顺序收集）；无则保持旧形状
                _blocks = getattr(chat_service, "last_assistant_blocks", None)
                if ui_cards:
                    self.add_message(
                        session,
                        "assistant",
                        full_response,
                        tool_calls=tool_calls or None,
                        ui=ui_cards[-1].get("spec"),
                        message_id=getattr(chat_service, "last_assistant_message_id", None),
                        blocks=_blocks,
                    )
                else:
                    self.add_message(
                        session,
                        "assistant",
                        full_response,
                        tool_calls=tool_calls or None,
                        blocks=_blocks,
                    )

        _history_persisted = compose_history_persisted(
            known_failure=known_failure,
            done_meta=dm,
            user_persisted=(getattr(user_result, "history_persisted", None)
                            if _ms_active else None),
        )
        if _regen_active and not _regen_succeeded:
            _history_persisted = False
        done_payload: Dict[str, Any] = {
            "session_id": session.session_id,
            "usage": usage,
            "outcome": final_outcome,
            # 已知失败时绝不宣称已保存；否则按真实持久化结果合成：
            # 新路径要求「用户消息批」与「assistant 批」都达契约（覆盖 DONE 边界）。
            "history_persisted": _history_persisted,
        }
        _error_code = (known_failure or {}).get("error_code") or dm.get("error_code")
        if _error_code is not None:
            done_payload["error_code"] = _error_code
        if _run_id:
            # R5b：终止 DONE 追加 run_id（新增字段，旧客户端忽略不崩）。
            done_payload["run_id"] = _run_id
        if known_failure is not None:
            done_payload["retryable"] = known_failure.get("retryable", True)
        elif "retryable" in dm:
            done_payload["retryable"] = dm["retryable"]
        yield f"event: done\ndata: {json.dumps(done_payload, ensure_ascii=False)}\n\n"

    def get_or_create_session(
        self,
        session_id: Optional[str] = None,
        channel: Optional[str] = None,
    ) -> ConversationSession:
        """获取或创建会话，并严格校验 user / agent / channel 绑定。"""
        effective_channel = channel or self.channel
        expected_topic_prefix = f"[{effective_channel}]"

        if session_id:
            session = self.db.query(ConversationSession).filter(
                ConversationSession.session_id == session_id,
                ConversationSession.user_id == self.user_id,
            ).first()

            if (
                session is None
                or session.agent_hash != self.agent_hash
                or not (session.topic or "").startswith(expected_topic_prefix)
            ):
                raise SessionNotFoundError("Session not found")
            return session

        # 创建新会话
        new_session_id = f"sess_{uuid.uuid4().hex[:16]}"
        now = datetime.utcnow()

        session = ConversationSession(
            session_id=new_session_id,
            agent_hash=self.agent_hash,
            user_id=self.user_id,
            messages="[]",
            created_at=now,
            updated_at=now,
            message_count=0,
        )

        # classic 会话不写 channel 列（该列受 IM Agent 唯一约束），渠道存在 topic 前缀。
        session.topic = expected_topic_prefix

        self.db.add(session)
        self.db.commit()
        self.db.refresh(session)

        return session

    def _refresh_session_snapshot(self, session) -> None:
        """（P0-1）进入会话锁后重读权威行，避免用「等锁之前」的陈旧 messages。

        单会话串行化只保证「不会同时有第二个写者」，不保证本请求 ORM identity
        map 里的 ``messages`` 是最新值（路由的 session 校验会先读一次）。刷新失败
        时退化为现有快照，不阻断本轮（真正的写库仍以 ``add_message`` 为准）。
        """
        refresh = getattr(self.db, "refresh", None)
        if refresh is None:
            return
        try:
            refresh(session)
        except Exception as exc:  # noqa: BLE001 - 刷新失败不阻断本轮
            logger.warning(
                "[FeClaw] refresh session before snapshot failed (session=%s): %s",
                getattr(session, "session_id", None), exc,
            )
    
    def _parse_messages(self, messages_json: str) -> list:
        """安全解析消息 JSON"""
        try:
            return json.loads(messages_json)
        except json.JSONDecodeError:
            logger.warning(f"[FeClaw] Failed to parse messages JSON")
            return []

    def get_session_list(self, limit: int = 20, agent_hash: Optional[str] = None) -> list:
        """获取会话列表，可选按 agent_hash 筛选"""
        q = self.db.query(ConversationSession).filter(
            ConversationSession.user_id == self.user_id,
            ConversationSession.is_archived == False
        ).filter(
            ConversationSession.topic.like(f"[{CHANNEL_WEB}]%")
        )
        if agent_hash:
            q = q.filter(ConversationSession.agent_hash == agent_hash)
        sessions = q.order_by(
            ConversationSession.updated_at.desc()
        ).limit(limit).all()

        result = []
        for session in sessions:
            messages = self._parse_messages(session.messages)
            first_user_msg = ""
            for msg in messages:
                if msg.get("role") == "user":
                    first_user_msg = msg.get("content", "")[:50]
                    break
            
            result.append({
                "session_id": session.session_id,
                "message_count": session.message_count,
                "created_at": session.created_at.strftime("%Y-%m-%d %H:%M") if session.created_at else "",
                "updated_at": session.updated_at.strftime("%Y-%m-%d %H:%M") if session.updated_at else "",
                "first_message": first_user_msg
            })
        
        return result
    
    def get_session(self, session_id: str) -> Optional[dict]:
        """获取会话详情"""
        session = self.db.query(ConversationSession).filter(
            ConversationSession.session_id == session_id,
            ConversationSession.user_id == self.user_id
        ).first()
        
        if not session:
            return None

        messages = self._parse_messages(session.messages)

        return {
            "session_id": session.session_id,
            "messages": messages,
            "message_count": session.message_count,
            "created_at": session.created_at.strftime("%Y-%m-%d %H:%M") if session.created_at else "",
            "updated_at": session.updated_at.strftime("%Y-%m-%d %H:%M") if session.updated_at else ""
        }
    
    def archive_session(self, session_id: str) -> bool:
        """归档会话"""
        session = self.db.query(ConversationSession).filter(
            ConversationSession.session_id == session_id,
            ConversationSession.user_id == self.user_id
        ).first()
        
        if not session:
            return False
        
        session.is_archived = True
        self.db.commit()
        return True
    
    def add_message(
        self,
        session: ConversationSession,
        message_or_role: Union[Dict[str, Any], str],
        content: Optional[str] = None,
        *,
        timestamp: Optional[str] = None,
        images: Optional[List[Dict[str, Any]]] = None,
        files: Optional[List[Dict[str, Any]]] = None,
        tool_calls: Optional[List[Dict[str, Any]]] = None,
        projection_attachments: Optional[List[Any]] = None,
        projection_meta: Optional[Dict[str, Any]] = None,
        use_message_store: Optional[bool] = None,
        ui: Optional[Dict[str, Any]] = None,
        message_id: Optional[str] = None,
        blocks: Optional[List[Any]] = None,
    ) -> Any:
        """添加消息，并完整保留附件与工具调用等结构化字段。

        返回：旧路径返回 ``None``（逐字保持既有行为，调用方无需改）；新路径
        （``_message_store_active``）返回 :class:`services.message_store.AppendResult`，
        其中 ``history_persisted`` 是权威 + 必要投影的真实持久化结果。

        两条路径**同一请求只能走一条**（flag 二选一），绝不双写：

        * 旧路径：只把消息追加进 ``ConversationSession.messages``（权威），投影仍由
          ``ChatService._save_conversation`` 用自己的 session 写（R5b 之前的行为）。
        * 新路径：同一个请求 ``self.db`` 事务内写权威 + 必要投影（``ChatHistory``），
          用 ``revision`` CAS 防丢；冲突抛 ``MessageStoreConflictExhausted``（路由可 409）。
        """
        if isinstance(message_or_role, dict):
            source = message_or_role
            message: Dict[str, Any] = {
                "role": source.get("role", "user"),
                "content": source.get("content", ""),
                "timestamp": source.get("timestamp") or datetime.utcnow().isoformat(),
            }
            for key in ("images", "files", "tool_calls", "ui", "blocks"):
                if source.get(key) is not None:
                    message[key] = source[key]
            if source.get("message_id"):
                message["message_id"] = source["message_id"]
        else:
            message = {
                "role": message_or_role,
                "content": content or "",
                "timestamp": timestamp or datetime.utcnow().isoformat(),
            }
            if images is not None:
                message["images"] = images
            if files is not None:
                message["files"] = files
            if tool_calls is not None:
                message["tool_calls"] = tool_calls
            if ui is not None:
                message["ui"] = ui
            if message_id is not None:
                message["message_id"] = message_id
            if blocks:
                message["blocks"] = list(blocks)

        _active = (getattr(self, "_message_store_active", False)
                   if use_message_store is None else bool(use_message_store))
        if _active:
            record = MessageRecord(
                role=message["role"],
                content=message["content"],
                timestamp=message.get("timestamp"),
                images=message.get("images"),
                files=message.get("files"),
                tool_calls=message.get("tool_calls"),
                blocks=message.get("blocks"),
                ui=message.get("ui"),
                message_id=message.get("message_id"),
                meta=projection_meta,
                attachments=projection_attachments,
            )
            return self._message_store.append_with_retry(
                session=self.db,
                session_id=session.session_id,
                records=[record],
                # classic 会话的 channel 列刻意留空（渠道在 topic 前缀），
                # 投影渠道必须用请求渠道，否则历史行会从 web 静默变成 NULL。
                channel=self.channel,
                max_attempts=5,
            )

        # P0：``messages`` 列在 MySQL 上是 MEDIUMTEXT（16MB），不再受旧 TEXT 64KB
        # 上限约束（超过即 1406 整笔回滚）。这里仍是**整段 JSON 全量重写**，写放大
        # 约 O(n²)；按消息分表 / 按 seq 追加是后续独立迁移（见 message_store 模块注释）。
        messages = self._parse_messages(session.messages)
        messages.append(message)
        session.messages = json.dumps(messages, ensure_ascii=False)
        session.message_count = len(messages)
        session.updated_at = datetime.utcnow()
        self.db.commit()
        return None

    # ========== IM Agent IRQ 路由 ==========

    def _is_im_agent(self) -> bool:
        """检查当前 Agent 是否为 IM 模式（agent_mode='im'）。"""
        from models.database import AgentProfile
        agent = self.db.query(AgentProfile).filter(
            AgentProfile.hash == self.agent_hash
        ).first()
        return bool(agent and getattr(agent, "agent_mode", "classic") == "im")

    def _build_queued_sse(self, user_input: str, session, channel: str, *,
                          run_id: Optional[str] = None,
                          deduplicated: bool = False,
                          client_request_id: Optional[str] = None) -> str:
        """构造 IM Agent 占位 SSE 事件并投递 IRQ。

        - 前端 SSE 流立刻以 queued 事件结束
        - WorkLoop 异步处理 IRQ，处理完后通过 WebSocket push 回前端
        - R8b：``deduplicated=True`` 表示同 client_request_id 的重复请求命中已有
          run —— **不再写用户消息、不再投递 IRQ**，只把 run_id 告诉客户端。
        """
        payload = {
            "status": "queued",
            "agent_hash": self.agent_hash,
            "channel": channel,
            "session_id": session.session_id,
            "message": "IM Agent 收到消息，将在 WorkLoop 中异步处理。回复将通过 WebSocket 推送。",
        }
        if run_id:
            payload["run_id"] = run_id
        if client_request_id:
            payload["client_request_id"] = client_request_id
        if deduplicated:
            payload["deduplicated"] = True
            return f"event: queued\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

        from services.interrupt_controller import (
            InterruptController,
            Interrupt,
            InterruptType,
            Priority,
        )

        irq_payload = {
            "channel": channel,
            "user_id": self.user_id,
            "agent_hash": self.agent_hash,
            "session_id": session.session_id,
            "msg_id": None,
            "trigger_content": user_input[:1000],
            "trigger_sender": "用户",
        }
        if run_id:
            # R8b：durable 接受的 run 绑定到 IRQ 来源（供 Runner/WorkLoop claim 与
            # interrupt_records 的 run 维度去重）；旧路径（无 run）不新增字段。
            irq_payload["run_id"] = run_id
        ic = InterruptController.instance()
        ic.dispatch(Interrupt(
            irq_type=InterruptType.MESSAGE,
            agent_hash=self.agent_hash,
            priority=Priority.HIGH,
            payload=irq_payload,
        ))
        logger.info(
            f"[WebChannel] IM Agent IRQ 投递 agent={self.agent_hash} "
            f"user={self.user_id} session={session.session_id} run={run_id}"
        )
        return f"event: queued\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _im_durable_accept(self, *, channel: str, session_id: Optional[str],
                           client_request_id: Optional[str], user_input: str,
                           image_url: Optional[str] = None,
                           file_path: Optional[str] = None,
                           file_name: Optional[str] = None,
                           images: Optional[List[str]] = None,
                           files: Optional[List[Dict[str, str]]] = None
                           ) -> Optional[Dict[str, Any]]:
        """IM 分支的 durable 接受（先落 run，再 add_message / dispatch）。

        返回 ``{"run_id", "created", "state", "client_request_id"}``；未启用
        （flag 关闭 / 没有 client_request_id）返回 ``None`` ⇒ 旧路径逐字不变。
        同 ID 异 payload 抛 :class:`ImAcceptConflict`（由调用方在流内转成
        error + 终止 DONE，绝不进模型/IRQ）。接受失败（库不可用）返回 None 并记
        error：宁可退化旧路径也不丢用户消息（去重能力随之降级，见未验证项）。
        """
        if not client_request_id or not im_durable_accept_enabled():
            return None
        request_id = str(client_request_id).strip()
        if not request_id:
            return None
        from services.attachment_limits import normalize_attachments
        _ni, _nf = normalize_attachments(
            image_url=image_url, images=images,
            file_path=file_path, file_name=file_name, files=files,
        )
        # 全部附件纳入摘要：同 client_request_id 只有附件集合也相同才算幂等命中
        # （原图 data URL 只存 sha256，不落原串；文件存 path/name）。
        request_payload = {
            "channel": channel,
            "content": user_input,
            "file": file_path,
            "image_digest": (
                hashlib.sha256(str(image_url).encode("utf-8")).hexdigest()
                if image_url else None
            ),
        }
        # 仅在存在附件时追加指纹字段：无附件的旧 durable 请求 payload 形状不变，
        # 部署前已 accepted 的同 ID 重试仍幂等命中的是同一指纹（不误判 409）。
        if _ni or _nf:
            _images_digest = [
                hashlib.sha256(str(item).encode("utf-8")).hexdigest()
                for item in _ni
            ]
            _files_sig = [
                {"path": item["path"], "name": item.get("name")} for item in _nf
            ]
            request_payload["attachments_digest"] = hashlib.sha256(
                json.dumps(
                    {"images": _images_digest, "files": _files_sig},
                    ensure_ascii=False, sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
        from services.execution_store import ExecutionStore, RequestConflict

        try:
            store = ExecutionStore(_ledger_session_factory)
            accepted = store.accept_run(
                user_id=self.user_id,
                agent_hash=self.agent_hash,
                channel=channel,
                client_request_id=request_id,
                request_payload=request_payload,
                session_id=session_id,
            )
        except RequestConflict as exc:
            raise ImAcceptConflict(
                f"client_request_id={request_id} 已用于不同 payload") from exc
        except Exception as exc:  # noqa: BLE001 - 接受失败不丢用户消息
            logger.error(
                "[WebChannel:IM] durable accept 失败，退化旧路径（不丢消息）: %s", exc,
                exc_info=True,
            )
            return None
        logger.info(
            "[WebChannel:IM] durable accept agent=%s channel=%s run=%s created=%s",
            self.agent_hash, channel, accepted.run_id, accepted.created,
        )
        return {
            "run_id": accepted.run_id,
            "created": bool(accepted.created),
            "state": accepted.state,
            "client_request_id": accepted.client_request_id,
        }

    def _im_conflict_sse(self, session) -> str:
        """同 client_request_id 异 payload：流内 error + 恰好一个终止 DONE。"""
        payload = {
            "code": "REQUEST_CONFLICT",
            "message": "client_request_id 已用于不同内容的请求，本次未执行。",
            "error_code": "client_request_id_conflict",
            "retryable": False,
        }
        done = {
            "session_id": getattr(session, "session_id", None),
            "usage": {"input_tokens": 0, "output_tokens": 0},
            "outcome": "failed",
            "error_code": "client_request_id_conflict",
            "retryable": False,
            "history_persisted": False,
        }
        return (
            f"event: error\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            f"event: done\ndata: {json.dumps(done, ensure_ascii=False)}\n\n"
        )

    # ========== Gen 2 (IM Agent) Channel-Driven Stream ==========

    def get_or_create_im_session(self, channel: str) -> ConversationSession:
        """按 (agent_hash, channel) 获取或创建会话（Gen 2 IM Agent 用）。

        与经典路径 (`get_or_create_session`) 不同：
        - Gen 2 不允许客户端指定 session_id — 由服务端基于渠道组合 key 推断
        - 同一 IM Agent 的同一渠道在唯一约束下只能有一个会话
        """
        import uuid

        existing = (
            self.db.query(ConversationSession)
            .filter(
                ConversationSession.agent_hash == self.agent_hash,
                ConversationSession.channel == channel,
                ConversationSession.user_id == self.user_id,
            )
            .first()
        )
        if existing:
            return existing

        new_session_id = f"sess_{uuid.uuid4().hex[:16]}"
        now = datetime.utcnow()
        session = ConversationSession(
            session_id=new_session_id,
            agent_hash=self.agent_hash,
            user_id=self.user_id,
            channel=channel,
            messages="[]",
            created_at=now,
            updated_at=now,
            message_count=0,
        )
        # topic 渠道前缀保留（与 web/mobile 一致）
        session.topic = f"[{channel}]"
        try:
            self.db.add(session)
            self.db.commit()
            self.db.refresh(session)
        except Exception as e:
            # 唯一约束触发（race）：回滚后用直查返回已有会话
            self.db.rollback()
            logger.warning(
                f"[WebChannel] IM session race on (agent_hash={self.agent_hash}, channel={channel}): {e}"
            )
            existing = (
                self.db.query(ConversationSession)
                .filter(
                    ConversationSession.agent_hash == self.agent_hash,
                    ConversationSession.channel == channel,
                    ConversationSession.user_id == self.user_id,
                )
                .first()
            )
            if existing:
                return existing
            raise
        return session

    async def _im_chat_stream(
        self,
        user_input: str,
        channel: str,
        image_url: Optional[str] = None,
        file_path: Optional[str] = None,
        file_name: Optional[str] = None,
        client_request_id: Optional[str] = None,
        images: Optional[List[str]] = None,
        files: Optional[List[Dict[str, str]]] = None,
    ) -> AsyncGenerator[str, None]:
        """
        Gen 2 (IM Agent) Channel-Driven 流式聊天

        与经典路径的关键差异：
        - **忽略客户端传入的 session_id** — 服务端按 (agent_hash, channel) 自动组合会话
        - 消息直接 dispatch 给协处理器（IM Agent 自驱，不再一问一答）
        - CoprocessorService 跑在常驻协程中，IRQ 经 WorkSession 异步处理后通过 WS push 回复

        Channel 校验在路由层 (`routers/feclaw_chat.py`) 已完成。
        """
        from services.interrupt_controller import (
            InterruptController,
            Interrupt,
            InterruptType,
            Priority,
        )

        # 1. 按 (agent_hash, channel) 取/建会话
        session = self.get_or_create_im_session(channel)

        # 2. R8b：durable 接受（先落 run 再下载/写消息/投递）。缺省（flag 关闭或
        #    没有 client_request_id）返回 None ⇒ 旧路径逐字不变。
        #    启用前必须由 R9 提供 run 的 claim/finish；否则 run 会停在 queued。
        from services.attachment_limits import AttachmentLimitError, normalize_attachments
        try:
            _norm_images, _norm_files = normalize_attachments(
                image_url=image_url, images=images,
                file_path=file_path, file_name=file_name, files=files,
            )
        except AttachmentLimitError as exc:
            _im_att_err = {
                "code": "ATTACHMENT_INVALID",
                "message": str(exc),
                "error_code": "attachment_invalid",
                "retryable": False,
            }
            _im_att_done = {
                "session_id": session.session_id,
                "usage": {"input_tokens": 0, "output_tokens": 0},
                "outcome": "failed",
                "error_code": "attachment_invalid",
                "retryable": False,
                "history_persisted": False,
            }
            yield f"event: error\ndata: {json.dumps(_im_att_err, ensure_ascii=False)}\n\n"
            yield f"event: done\ndata: {json.dumps(_im_att_done, ensure_ascii=False)}\n\n"
            return
        try:
            im_run = self._im_durable_accept(
                channel=channel,
                session_id=session.session_id,
                client_request_id=client_request_id,
                user_input=user_input,
                image_url=image_url,
                file_path=file_path,
                file_name=file_name,
                images=_norm_images,
                files=_norm_files,
            )
        except ImAcceptConflict:
            yield self._im_conflict_sse(session)
            return
        if im_run is not None and not im_run["created"]:
            # 幂等命中：不重复写用户消息、不重复投递 IRQ。
            queued = {
                "status": "queued",
                "agent_hash": self.agent_hash,
                "channel": channel,
                "session_id": session.session_id,
                "run_id": im_run["run_id"],
                "client_request_id": im_run["client_request_id"],
                "deduplicated": True,
                "message": "该请求已接受并投递，本次不重复执行。",
            }
            yield f"event: queued\ndata: {json.dumps(queued, ensure_ascii=False)}\n\n"
            yield (
                "event: done\ndata: "
                + json.dumps({"session_id": session.session_id, "usage": {},
                              "run_id": im_run["run_id"],
                              "deduplicated": True}, ensure_ascii=False)
                + "\n\n"
            )
            return

        # 3. 图片/文件预处理（与经典路径同源，未来可下沉复用）。
        #    放在 durable 接受之后：接受失败/冲突时不做下载与 VFS 写入。
        actual_user_input = user_input
        _im_prefixes: List[str] = []
        _im_image_slots: List[Dict[str, Any]] = []
        for _img_source in _norm_images:
            vfs_path, _ = await _download_and_save_image_to_vfs(
                _img_source, self.user_id, agent_hash=self.agent_hash
            )
            _im_image_slots.append({"url": vfs_path or _img_source})
            if vfs_path:
                prefix = (
                    "\n【用户上传图片】\n"
                    f"图片路径: {vfs_path}\n"
                    "⚠️ 后续工具调用引用此图片必须使用以上路径值。"
                )
                _im_prefixes.append(prefix)
            else:
                _im_prefixes.append("【图片上传失败】")
        if _im_prefixes:
            _joined = "\n".join(_im_prefixes)
            actual_user_input = f"{_joined}\n\n{user_input}" if user_input else _joined

        # 4. 记录用户消息到会话，保留附件结构化元数据。
        self.add_message(
            session,
            "user",
            user_input,
            images=(_im_image_slots or None),
            files=(
                [{"path": _f["path"], "name": _f.get("name")} for _f in _norm_files]
                if _norm_files
                else None
            ),
        )

        # 5. 投递 IRQ → Coprocessor WorkLoop（不调用 ChatService 直接 chat）
        irq_payload = {
            "channel": channel,
            "user_id": self.user_id,
            "agent_hash": self.agent_hash,
            "session_id": session.session_id,
            "msg_id": None,
            "trigger_content": actual_user_input[:1000],
            "trigger_sender": "用户",
        }
        if im_run is not None:
            irq_payload["run_id"] = im_run["run_id"]
        ic = InterruptController.instance()
        ic.dispatch(Interrupt(
            irq_type=InterruptType.MESSAGE,
            agent_hash=self.agent_hash,
            priority=Priority.HIGH,
            payload=irq_payload,
        ))
        logger.info(
            f"[WebChannel:IM] IRQ dispatched agent={self.agent_hash} "
            f"channel={channel} user={self.user_id} session={session.session_id} "
            f"run={(im_run or {}).get('run_id')}"
        )

        # 6. SSE 流：返回 queued 占位 + done 终止
        queued_payload = {
            "status": "queued",
            "agent_hash": self.agent_hash,
            "channel": channel,
            "session_id": session.session_id,
            "message": "IM Agent 收到消息，将在 WorkLoop 中异步处理。回复将通过 WebSocket 推送。",
        }
        if im_run is not None:
            queued_payload["run_id"] = im_run["run_id"]
            queued_payload["client_request_id"] = im_run["client_request_id"]
        yield f"event: queued\ndata: {json.dumps(queued_payload, ensure_ascii=False)}\n\n"
        done_payload = {"session_id": session.session_id, "usage": {}}
        if im_run is not None:
            done_payload["run_id"] = im_run["run_id"]
        yield f"event: done\ndata: {json.dumps(done_payload, ensure_ascii=False)}\n\n"
