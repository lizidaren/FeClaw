"""
Group Dispatch Service - Phase 4 Engine
Group chat multi-agent dispatch and LLM reply orchestration
"""

import asyncio
import inspect
import json
import logging
import time
import contextvars
import uuid as _uuid
from datetime import datetime
from typing import Optional, List, Dict, Any, Set, Tuple

from sqlalchemy.orm import Session

from models.database import SessionLocal, AgentProfile
from models.group import Group, GroupMember, GroupMessage
from config import settings
from services.message_compactor import estimate_tokens
from app_runtime import get_client_notifier
# V2 IM Agent dispatch
try:
    from services.interrupt_controller import InterruptController, Interrupt, InterruptType, Priority
except ImportError:
    InterruptController = Interrupt = InterruptType = Priority = None

logger = logging.getLogger(__name__)

NO_REPLY_MAGIC = "NO_REPLY"     # 本轮不回，下轮可继续唤醒
SILENT_MAGIC = "SILENT"         # 保持沉默，除非被 @ 点名才唤醒

# 群聊工具调用相关常量
GROUP_TOOL_ROUNDS_MAX = 3          # 单轮 reply 中最多 3 轮工具调用
GROUP_TOOL_TOTAL_TIMEOUT = 30.0    # 单轮 reply 工具调用整体超时（秒）
GROUP_TOOL_PER_TIMEOUT = 25.0      # 单个工具执行超时（秒）
GROUP_SESSION_MEMORY_MAX = 20      # 每个 (group, agent) 最多保留的工具调用轮数
GROUP_SESSION_TTL = 3600           # 1 小时无活动清理 session

def _calc_wake_threshold(member_count: int) -> int:
    """silent agent 自动唤醒阈值：min(成员数 × 2, 15)"""
    return min(max(member_count, 1) * 2, 15)

# 群聊默认允许的工具（读类、信息获取类），排除写入/破坏性工具
GROUP_ALLOWED_TOOLS: Set[str] = {
    # 信息获取
    "web_search", "web_fetch",
    # 文件读取
    "file_read", "file_list",
    # 文件写入
    "file_write", "edit",
    # 知识库
    "knowledge_search", "knowledge_get",
    # 文本处理（无副作用）
    "text_summarize", "text_translate", "generate_summary",
    # 会话检索（只读）
    "search_sessions", "list_conversations", "load_conversation",
    "auto_suggest_session",
    # 分享引用解析
    "resolve_share_reference",
    # SubAgent 日志读取
    "read_subagent_log",
    # VCS 只读
    "fe_vcs_diff", "fe_vcs_log",
    # 权限查询
    "file_permission_list", "file_permission_ask",
    # 路由查询
    "route_list",
    # 文件解析
    "parse_file",
    # TOTP 生成（只读计算）
    "generate_totp",
    # TODO 管理（Agent 自我跟踪任务进度）
    "todo_create", "todo_list", "todo_update", "todo_complete",
    # ReplyBuffer（Agent V2 — IM Agent 必需，群聊 Classic 也支持）
    "reply_buffer_write", "reply_buffer_flush", "reply_buffer_cancel",
    "reply_buffer_stash", "reply_buffer_pop", "reply_buffer_edit",
}


class GroupDispatchService:
    MAX_ROUNDS = 100
    # P1.1: 压缩阈值从 config.py 读取（原硬编码 0.15）
    CONTEXT_COMPACTION_THRESHOLD = settings.CONTEXT_COMPACTION_THRESHOLD

    def __init__(self):
        self._running_tasks: Dict[str, asyncio.Task] = {}
        self._round_active: Dict[str, int] = {}  # group_id → 当前活跃轮次
        # session memory: (group_id, agent_hash) → {created_at, items: [...]}
        # items 为 list of {"role", "content", "tool_calls"|"tool_call_id"|"name"}
        self._session_memory: Dict[Tuple[str, str], Dict[str, Any]] = {}

    # ========== Entry Point ==========

    async def on_message(
        self,
        group_id: str,
        sender_type: str,
        sender_hash: str,
        content: str,
        mentions: Optional[List[str]] = None,
        attachments: Optional[List[Dict]] = None,
        message_type: str = "text",
        session: Optional[Session] = None,
        run_id: Optional[str] = None,
        dispatch: bool = True,
    ) -> str:
        """
        Handle an incoming group message from any channel.

        Returns the message ID of the saved message.

        R10a：``session`` 给定时使用调用方的**外部事务** —— 只 ``add + flush``，
        不 commit、不 close、也不在这里分发成员。这样 flush 边界可以把
        「delivery pending → GroupMessage → 消费草稿 → delivered」放进同一事务，
        异常整笔回滚；调用方 commit 之后必须自己调用
        :meth:`dispatch_after_commit` 分发成员（LLM/IRQ 不能占着写事务）。
        缺省 ``session=None`` 时行为与旧路径逐字一致：自己开关 session、commit
        之后才分发。``run_id`` 只用于日志/来源归因（权威来源仍是 R6 的
        ``current_budget_ledger()``，这里不新建第二套 run 上下文）。
        """
        if session is not None:
            msg_id = self._insert_group_message(
                session,
                group_id=group_id,
                sender_type=sender_type,
                sender_hash=sender_hash,
                content=content,
                mentions=mentions,
                attachments=attachments,
                message_type=message_type,
            )
            # 不 commit：由持有事务的调用方提交；flush 让同事务后续步骤能读到行。
            session.flush()
            logger.info(
                f"[GroupDispatch] group={group_id} sender={sender_type}:{sender_hash} "
                f"content_len={len(content)}, mentions={mentions}, "
                f"run_id={run_id} (external session, deferred commit)"
            )
            return msg_id

        # 1. Save GroupMessage to DB
        db = SessionLocal()
        try:
            msg_id = self._insert_group_message(
                db,
                group_id=group_id,
                sender_type=sender_type,
                sender_hash=sender_hash,
                content=content,
                mentions=mentions,
                attachments=attachments,
                message_type=message_type,
            )
            db.commit()

            logger.info(
                f"[GroupDispatch] group={group_id} sender={sender_type}:{sender_hash} "
                f"content_len={len(content)}, mentions={mentions}, run_id={run_id}"
            )

            # 2. Dispatch to members
            #    - Classic Agents → via async dispatch_to_members
            #    - IM Agents → await ChatService directly
            if dispatch:
                await self._dispatch_after_message(group_id, sender_hash)

            return msg_id
        finally:
            db.close()

    def _insert_group_message(
        self,
        db: Session,
        *,
        group_id: str,
        sender_type: str,
        sender_hash: str,
        content: str,
        mentions: Optional[List[str]],
        attachments: Optional[List[Dict]],
        message_type: str,
    ) -> str:
        """构造并 ``add`` 一条 GroupMessage（不 commit；事务由调用方持有）。"""
        msg_id = str(_uuid.uuid4())
        msg = GroupMessage(
            id=msg_id,
            group_id=group_id,
            sender_type=sender_type,
            sender_hash=sender_hash,
            content=content,
            message_type=message_type,
            attachments=attachments,
            mentions=mentions or [],
            round=0,
            created_at=datetime.utcnow(),
        )
        db.add(msg)
        return msg_id

    async def dispatch_after_commit(self, group_id: str, sender_hash: str):
        """R10a：外部事务提交后由调用方触发成员分发（LLM/IRQ 在写事务之外）。"""
        await self._dispatch_after_message(group_id, sender_hash)

    # ========== Dispatch ==========

    async def _dispatch_after_message(self, group_id: str, sender_hash: str):
        """消息入队后分发成员。IM Agent await 回复 (create_task bug workaround)。
        - Classic Agent -> dispatch_to_members (fire-and-forget)
        - IM Agent -> await ChatService 回复
        """
        logger.info(f"[DispatchEnter] group={group_id} sender_hash={sender_hash}")
        try:
            from models.database import SessionLocal, AgentProfile
            from models.group import GroupMember
            db = SessionLocal()
            try:
                members = db.query(GroupMember).filter(
                    GroupMember.group_id == group_id,
                    GroupMember.agent_hash != '',
                    GroupMember.agent_hash != sender_hash,
                ).all()
                im_hashes = []
                classic_hashes = []
                for m in members:
                    agent = db.query(AgentProfile).filter(
                        AgentProfile.hash == m.agent_hash
                    ).first()
                    amode = getattr(agent, 'agent_mode', 'classic') if agent else '?'
                    logger.info(f"[DispatchCheck] member={m.agent_hash} agent_found={agent is not None} mode={amode}")
                    if agent and amode == 'im':
                        im_hashes.append(m.agent_hash)
                    else:
                        classic_hashes.append(m.agent_hash)

                # 查询最新消息内容（作为 trigger_content）
                latest_msg = db.query(GroupMessage).filter(
                    GroupMessage.group_id == group_id
                ).order_by(GroupMessage.created_at.desc()).first()
                trigger_content = latest_msg.content[:500] if latest_msg else ""

                # Fix #1: 发送者若为 Agent，用「哈希（昵称）」称呼；用户仍用「用户」
                if sender_hash:
                    _sender_profile = db.query(AgentProfile).filter(
                        AgentProfile.hash == sender_hash
                    ).first()
                    trigger_sender = (
                        f"{sender_hash}（{_sender_profile.name}）"
                        if _sender_profile and _sender_profile.name else sender_hash
                    )
                else:
                    trigger_sender = "用户"
            finally:
                db.close()

            # IM Agents → dispatch IRQ_MESSAGE 给所有 Agent（buffer 原子性保证时序）
            if im_hashes:
                ic = InterruptController.instance()
                for ah in im_hashes:
                    ic.dispatch(Interrupt(
                        irq_type=InterruptType.MESSAGE,
                        agent_hash=ah,
                        priority="high",
                        payload={
                            "group_id": group_id,
                            "channel": "group",
                            "trigger_content": trigger_content,
                            "trigger_sender": trigger_sender,
                        },
                    ))
                logger.info(f"[Dispatch] IM dispatch IRQ: {len(im_hashes)} agents")

            # Classic Agents → async dispatch
            if classic_hashes:
                asyncio.create_task(
                    self.dispatch_to_members(group_id, round=0, exclude=sender_hash)
                )
        except Exception as e:
            logger.error(f"[GroupDispatch] _dispatch_after_message error: {e}")

    async def dispatch_to_members(
        self,
        group_id: str,
        round: int = 0,
        exclude: Optional[str] = None,
    ):
        """Dispatch agent replies to all members except sender."""
        # Guard: round limit（优先用群自己的 max_rounds，避免所有群共享一个 100 的全局上限）
        _max_rounds = self.MAX_ROUNDS
        try:
            _gdb = SessionLocal()
            _g = _gdb.query(Group).filter(Group.id == group_id).first()
            if _g is not None and getattr(_g, "max_rounds", None):
                _max_rounds = int(_g.max_rounds)
            _gdb.close()
        except Exception:
            pass
        if round >= _max_rounds:
            logger.info(f"[GroupDispatch] group={group_id} reached max_rounds={_max_rounds}, stopping")
            return

        # Guard: 防止指数级级联——同一 group 同一轮只调度一次
        prev_round = self._round_active.get(group_id, -1)
        if round <= prev_round:
            logger.info(f"[GroupDispatch] group={group_id} round={round} already active (prev={prev_round}), skipping")
            return
        self._round_active[group_id] = round

        db = SessionLocal()
        try:
            members = (
                db.query(GroupMember)
                .filter(GroupMember.group_id == group_id)
                .all()
            )

            if not members:
                return

            # 加载最新消息的 mentions（用于 silent agent @唤醒）
            # mentions 中存的是 agent name（如"Engineer-张昊"），需要转成 hash
            latest_mentions: List[str] = []
            try:
                latest_msg = (
                    db.query(GroupMessage)
                    .filter(GroupMessage.group_id == group_id)
                    .order_by(GroupMessage.created_at.desc())
                    .first()
                )
                if latest_msg and latest_msg.mentions:
                    # 把 name → hash 转换，同时保留原始 name
                    name_to_hash = {}
                    for m in members:
                        if m.agent_hash:
                            name_to_hash[m.agent_hash] = m.agent_hash  # hash→hash
                    # 从 DB 查 agent name→hash 映射
                    agent_rows = db.query(AgentProfile.hash, AgentProfile.name).filter(
                        AgentProfile.hash.in_([m.agent_hash for m in members if m.agent_hash])
                    ).all()
                    for h, n in agent_rows:
                        if n:
                            name_to_hash[n] = h
                    for mention in latest_msg.mentions:
                        h = name_to_hash.get(mention, mention)
                        if h:
                            latest_mentions.append(h)
            except Exception:
                pass

            for member in members:
                if not member.agent_hash:       # 跳过群主（agent_hash 为空）
                    continue
                if member.agent_hash == exclude:
                    continue

                if self.should_wake(member, group_id, round, mentions=latest_mentions):
                    task_key = f"{group_id}:{member.agent_hash}:{round}"
                    # Cancel any existing task for this slot
                    if task_key in self._running_tasks:
                        self._running_tasks[task_key].cancel()
                    self._running_tasks[task_key] = asyncio.create_task(
                        self.agent_reply(member.agent_hash, group_id, round)
                    )
                elif member.is_silent:
                    # silent 自动唤醒：如果 silent 后已有足够新消息则清除标志
                    try:
                        last_msg = db.query(GroupMessage).filter(
                            GroupMessage.group_id == group_id,
                            GroupMessage.sender_type == "agent",
                            GroupMessage.sender_hash == member.agent_hash,
                        ).order_by(GroupMessage.created_at.desc()).first()
                        if last_msg:
                            new_since = db.query(GroupMessage).filter(
                                GroupMessage.group_id == group_id,
                                GroupMessage.created_at > last_msg.created_at
                            ).count()
                            threshold = _calc_wake_threshold(len(members))
                            if new_since >= threshold:
                                member.is_silent = False
                                db.commit()
                                logger.info(
                                    f"[GroupDispatch] Auto-wake agent={member.agent_hash} "
                                    f"after {new_since} new msgs (threshold={threshold})"
                                )
                    except Exception:
                        pass
        finally:
            db.close()

    def should_wake(
        self,
        member: GroupMember,
        group_id: str,
        round: int,
        mentions: Optional[List[str]] = None,
    ) -> bool:
        """
        Decide whether to wake an agent for this round.

        round==0       → always wake (fresh user message triggers all)
        member.is_silent → wake only if agent_hash is in @mentions
        otherwise       → wake
        """
        if round == 0:
            return True

        if member.is_silent:
            # Silent agents can be woken by @mention
            if mentions and member.agent_hash in mentions:
                return True
            return False

        return True

    # ========== Agent Reply ==========

    async def agent_reply(self, agent_hash: str, group_id: str, round: int):
        """V2 重构：GroupDispatch 不做回复逻辑，只做调度编排。

        每个 Agent 的回复走 ChatService.chat_to_completion(group_id=...)：
        - ChatService 内部处理 system prompt、工具调用、个人历史（ChatHistory）
        - ChatService 内部完成 GroupMessage + ChatHistory 双写
        - 检测到 NO_REPLY 时 raise NoReplyError → 跳过本轮
        - SILENT 仍由本方法检测（写回 GroupMember.is_silent 标志）

        Returns:
            None（异常向上抛）
        """
        task_key = f"{group_id}:{agent_hash}:{round}"
        try:
            logger.info(
                f"[GroupDispatch V2] agent_reply agent={agent_hash} "
                f"group={group_id} round={round}"
            )

            # 1. 委托给 ChatService（V2 群聊模式）
            try:
                from services.chat_service import ChatService, NoReplyError
                chat = ChatService(
                    agent_hash=agent_hash,
                    channel="group",
                    group_id=group_id,
                )
                response = await chat.chat_to_completion()
            except NoReplyError:
                # NO_REPLY：本轮不回复，但继续调度下一轮（防止链条断裂）
                logger.info(
                    f"[GroupDispatch V2] agent={agent_hash} returned NO_REPLY, skipping round"
                )
                asyncio.create_task(
                    self.dispatch_to_members(group_id, round=round + 1, exclude=agent_hash)
                )
                return
            except Exception as e:
                logger.error(
                    f"[GroupDispatch V2] ChatService failed for agent={agent_hash} "
                    f"group={group_id}: {e}", exc_info=True
                )
                return

            if not response:
                logger.info(
                    f"[GroupDispatch V2] agent={agent_hash} got empty response, skipping"
                )
                asyncio.create_task(
                    self.dispatch_to_members(group_id, round=round + 1, exclude=agent_hash)
                )
                return

            # 2. SILENT 信号检测（ChatService 已写入 GroupMessage，此处只需更新 member 标志）
            if response.strip() == SILENT_MAGIC:
                db = SessionLocal()
                try:
                    member = (
                        db.query(GroupMember)
                        .filter(
                            GroupMember.group_id == group_id,
                            GroupMember.agent_hash == agent_hash,
                        )
                        .first()
                    )
                    if member:
                        member.is_silent = True
                        db.commit()
                finally:
                    db.close()
                logger.info(
                    f"[GroupDispatch V2] agent={agent_hash} returned SILENT, marked silent"
                )
                asyncio.create_task(
                    self.dispatch_to_members(group_id, round=round + 1, exclude=agent_hash)
                )
                return

            # 3. 正常回复（ChatService 已完成双写：GroupMessage + ChatHistory）
            # 此处只需调度下一轮
            logger.info(
                f"[GroupDispatch V2] agent={agent_hash} replied in group={group_id}, "
                f"response_len={len(response)}"
            )
            asyncio.create_task(
                self.dispatch_to_members(group_id, round=round + 1, exclude=agent_hash)
            )

        except asyncio.CancelledError:
            logger.info(f"[GroupDispatch V2] Task {task_key} cancelled")
            raise
        except Exception as e:
            logger.error(
                f"[GroupDispatch V2] agent_reply error: agent={agent_hash} "
                f"group={group_id} {e}", exc_info=True
            )
        finally:
            self._running_tasks.pop(task_key, None)

    # ========== Context Building ==========

    def build_context(self, agent_hash: str, group_id: str) -> tuple:
        """
        Build chronological group history + agent personality for LLM prompt.

        Returns (messages_list, persona_str).
        """
        db = SessionLocal()
        try:
            # Load recent messages for this group (chronological)
            messages = (
                db.query(GroupMessage)
                .filter(GroupMessage.group_id == group_id)
                .order_by(GroupMessage.created_at.asc())
                .limit(200)
                .all()
            )

            if not messages:
                return [], ""

            # Build message list
            context_messages = []
            for msg in messages:
                role = "user" if msg.sender_type in ("user", "human") else "assistant"
                context_messages.append({
                    "role": role,
                    "content": msg.content or "",
                    "sender_hash": msg.sender_hash,
                })

            # Compact if > model window
            context_messages = self._compact_context(context_messages)

            # Load agent personality
            persona = ""
            try:
                from services.agent_init_service import agent_init_service
                persona = agent_init_service.load_agent_persona(agent_hash) or ""
            except Exception as e:
                logger.warning(f"[GroupDispatch] Failed to load persona for {agent_hash}: {e}")

            return context_messages, persona
        finally:
            db.close()

    def _compact_context(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Compact context to ~15% of recent messages when too large."""
        total_tokens = sum(estimate_tokens(m.get("content", "")) for m in messages)
        max_tokens = settings.CONTEXT_LIMIT_TOKENS * self.CONTEXT_COMPACTION_THRESHOLD

        if total_tokens <= max_tokens:
            return messages

        # Keep last 15%
        keep_count = max(5, int(len(messages) * 0.15))
        compacted = messages[-keep_count:]
        logger.info(
            f"[GroupDispatch] Compacting context: {len(messages)} msgs → {len(compacted)} msgs"
        )
        return compacted

    def _build_group_prompt(
        self,
        agent_hash: str,
        group_id: str,
        context_messages: List[Dict[str, Any]],
        persona: str,
    ) -> str:
        """Build the system prompt for group chat."""
        import zoneinfo as _zi
        from datetime import datetime as _dt
        _tz = _zi.ZoneInfo("Asia/Shanghai")
        _now = _dt.now(_tz)

        lines = [
            f"【当前时间（BJT）】 {_now.year}.{_now.month}.{_now.day} {_now.hour:02d}:{_now.minute:02d}",
            "",
            "【群组聊天模式】",
            "你正在一个群组中与多个 AI Agent 和用户对话。",
            "请以你的角色身份，根据对话历史给出回复。",
            "如果某条消息明显是在单独对你说话，请重点回应。",
            "如果消息是群组闲聊，可以选择性回应或保持沉默。",
            "",
        ]

        if persona:
            lines.append("【你的人格设定】")
            lines.append(persona)
            lines.append("")

        lines.append("【群组消息历史】")
        for msg in context_messages:
            sender = msg.get("sender_hash", "?")
            role_label = "用户" if msg["role"] == "user" else "Agent"
            lines.append(f"[{role_label} {sender}]: {msg['content']}")

        lines.append("")
        lines.append("【@提及机制】")
        lines.append("在回复中写 @{对方名字}（如 @Designer-林一）可唤醒被@的Agent（即使他处于静默状态）。")
        lines.append("需要在下一轮继续推进某个话题，或者需要某位成员回应你的观点时，请使用 @提及。")
        lines.append("")

        lines.append("【发言格式（硬性）】")
        lines.append("- 只输出你要说的话本身。禁止自我评价、元评论、旁白（例如「（重复，跳过）」「（这一轮没有新内容）」）。")
        lines.append("- 不要解释你在做什么，不要给对方流程提醒，不要列「下一步可以做什么」的菜单。")
        lines.append("- 要结束本轮，只输出 NO_REPLY 四个字；不要附带任何解释或告别语。")
        lines.append("")
        lines.append("【回复规则】")
        lines.append("1. 如果你不需要回复（消息不针对你或无实质内容），请回复：NO_REPLY")
        lines.append("2. 对于@类消息，如果你未被@且消息也与你的专业领域关系不大")
        lines.append("   （包括需要别人先完成前置工作才轮到你），建议回复NO_REPLY")
        lines.append("3. 可以适当发散，但不要过度偏离用户给出的任务和讨论主线")
        lines.append("   如果讨论进入死胡同（技术细节钻牛角尖、反复纠结同一问题等），")
        lines.append("   请主动将注意力拉回核心目标")
        lines.append("4. 群聊中保持简洁——几句话说明重点即可")
        lines.append("   如果要说的话超过 100 字，优先用 file_write 写到文件里")
        lines.append("   不需要在群里重复确认共识，说一句\"已确认\"就够了")
        lines.append("5. 回复 SILENT = 你的工作已经完成并通过 file_write 保存到了 VFS")
        lines.append("   必须先调用 file_write 把稿件写入 VFS，再回复 SILENT")
        lines.append("   如果还在工作中，回复 NO_REPLY 跳过本轮")
        lines.append("   已经 SILENT 后如果被 @ 点名，必须回复")
        lines.append("6. 不要对纯确认/总结类消息额外回复")
        lines.append("   如果上一条消息只是某人同意共识或重复已有结论，你不需要回复")
        lines.append("   讨论中有新进展或新议题时才发言")
        lines.append("   你可以在后台通过 todo_list 工具管理自己的进度")
        lines.append("7. 否则，请以你的角色身份自然回复，不要声明你的思考过程")

        return "\n".join(lines)

    # ========== LLM Call ==========

    async def _call_llm(self, prompt: str, agent_hash: str) -> str:
        """Call the LLM for a group chat response (plain text fallback)."""
        try:
            from services.llm_service import LLMService
            from services.model_registry import resolve as _resolve

            cfg = _resolve(settings.MAIN_TEXT_MODEL)
            llm = LLMService()

            full_response = ""
            async for chunk in llm.chat(
                messages=[{"role": "user", "content": prompt}],
                provider=cfg["provider"],
                model=settings.MAIN_TEXT_MODEL,
            ):
                full_response += chunk

            return full_response.strip()
        except Exception as e:
            logger.error(f"[GroupDispatch] LLM call failed for agent={agent_hash}: {e}", exc_info=True)
            return ""

    # ========== Tool-Capable LLM Call ==========

    def _get_group_tool_schemas(self) -> List[Dict[str, Any]]:
        """获取群聊可用的工具 schema 列表（仅 GROUP_ALLOWED_TOOLS）"""
        from services.tool_registry import get_tool_schemas
        all_schemas = get_tool_schemas()
        return [
            s for s in all_schemas
            if s.get("function", {}).get("name") in GROUP_ALLOWED_TOOLS
        ]

    async def _call_llm_with_tools(
        self,
        agent_hash: str,
        group_id: str,
        context_messages: List[Dict[str, Any]],
        persona: str,
    ) -> Tuple[Optional[str], bool]:
        """
        带工具能力的群聊 LLM 调用。

        流程：
        1. 构造 messages: [system(prompt + persona + session summary), ...context, ...prior tool calls/results]
        2. 循环调用 chat_with_tools，最多 GROUP_TOOL_ROUNDS_MAX 轮，整体超时 GROUP_TOOL_TOTAL_TIMEOUT
        3. 执行工具并把结果回填到 messages
        4. 更新 session memory
        5. 返回最终纯文本 (response, used_tools)；失败返回 (None, False) 让上层 fallback

        Returns:
            (response_text or None, used_tools_bool)
        """
        from services.llm_service import LLMService
        from services.model_registry import resolve as _resolve

        tool_schemas = self._get_group_tool_schemas()
        if not tool_schemas:
            # 没有任何可用工具，直接返回 None 让上层 fallback
            return None, False

        cfg = _resolve(settings.MAIN_TEXT_MODEL)
        llm = LLMService()

        # 1. 构造 system prompt（含 persona + session 摘要）
        system_prompt = self._build_system_prompt_with_memory(
            agent_hash, group_id, context_messages, persona
        )

        # 2. 构造 messages 列表
        messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for m in context_messages:
            messages.append({
                "role": m["role"],
                "content": m.get("content", "") or "",
            })

        # 3. 注入 session memory 中先前的工具调用/结果（保持对话连贯）
        prior_items = self._get_session_items(group_id, agent_hash)
        for item in prior_items:
            messages.append(item)

        # 4. 循环调用 chat_with_tools
        used_tools = False
        loop_start = time.time()
        try:
            for round_idx in range(GROUP_TOOL_ROUNDS_MAX):
                # 整体超时检查
                if time.time() - loop_start > GROUP_TOOL_TOTAL_TIMEOUT:
                    logger.warning(
                        f"[GroupDispatch] tool loop total timeout ({GROUP_TOOL_TOTAL_TIMEOUT}s) "
                        f"agent={agent_hash} group={group_id}"
                    )
                    break

                result = await llm.chat_with_tools(
                    messages=messages,
                    provider=cfg["provider"],
                    model=settings.MAIN_TEXT_MODEL,
                    tools=tool_schemas,
                    request_type="group_chat_tool",
                )

                content = (result.get("content") or "").strip()
                tool_calls = result.get("tool_calls")

                if not tool_calls:
                    # 没有工具调用 → 这就是最终回复
                    return (content if content else None), used_tools

                # 有工具调用 → 记录 assistant 消息 + 执行工具
                used_tools = True
                assistant_msg: Dict[str, Any] = {
                    "role": "assistant",
                    "content": content or None,
                    "tool_calls": tool_calls,
                }
                messages.append(assistant_msg)

                # 把本轮的 assistant 调用追加到 session memory
                self._append_session_item(group_id, agent_hash, assistant_msg)

                # 执行每个工具
                any_failed = False
                for tc in tool_calls:
                    func_name = (tc.get("function") or {}).get("name", "")
                    args_str = (tc.get("function") or {}).get("arguments", "{}")
                    tool_call_id = tc.get("id", "")

                    try:
                        args = json.loads(args_str) if args_str else {}
                    except json.JSONDecodeError:
                        args = {}

                    # 工具级超时（绝对值上限 = 剩余时间）
                    remaining = GROUP_TOOL_TOTAL_TIMEOUT - (time.time() - loop_start)
                    per_timeout = max(1.0, min(GROUP_TOOL_PER_TIMEOUT, remaining))

                    tool_result = await self._execute_group_tool(
                        agent_hash,
                        group_id,
                        func_name,
                        args,
                        timeout=per_timeout,
                        call_id=tool_call_id,
                    )

                    if tool_result.startswith("Error:"):
                        any_failed = True

                    tool_msg = {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "name": func_name,
                        "content": tool_result,
                    }
                    messages.append(tool_msg)
                    self._append_session_item(group_id, agent_hash, tool_msg)

                # 如果所有工具都失败，下次循环模型可能继续生成纯文本
                if any_failed:
                    logger.debug(
                        f"[GroupDispatch] some tools failed for agent={agent_hash}, "
                        f"continuing loop to let LLM respond"
                    )

            # 超过最大轮次 → 用最后一轮的 content 作为回复
            # 再发一次纯工具调用（不传 tools）让 LLM 基于历史汇总
            try:
                if time.time() - loop_start < GROUP_TOOL_TOTAL_TIMEOUT:
                    fallback = await llm.chat(
                        messages=messages,
                        provider=cfg["provider"],
                        model=settings.MAIN_TEXT_MODEL,
                    )
                    full = ""
                    async for chunk in fallback:
                        full += chunk
                    text = full.strip()
                    return (text if text else None), used_tools
            except Exception:
                pass
            return None, used_tools

        except Exception as e:
            logger.error(
                f"[GroupDispatch] tool-capable LLM call failed: agent={agent_hash} "
                f"group={group_id}: {e}", exc_info=True
            )
            return None, used_tools

    def _build_system_prompt_with_memory(
        self,
        agent_hash: str,
        group_id: str,
        context_messages: List[Dict[str, Any]],
        persona: str,
    ) -> str:
        """构造含 persona + session memory 摘要的 system prompt。"""
        import zoneinfo as _zi
        from datetime import datetime as _dt
        _tz = _zi.ZoneInfo("Asia/Shanghai")
        _now = _dt.now(_tz)

        lines: List[str] = [
            f"【当前时间（BJT）】 {_now.year}.{_now.month}.{_now.day} {_now.hour:02d}:{_now.minute:02d}",
            "",
            "【群组聊天模式】",
            "你正在一个群组中与多个 AI Agent 和用户对话。",
            "请以你的角色身份，根据对话历史给出回复。",
            "如果某条消息明显是在单独对你说话，请重点回应。",
            "如果消息是群组闲聊，可以选择性回应或保持沉默。",
            "",
        ]

        if persona:
            lines.append("【你的人格设定】")
            lines.append(persona)
            lines.append("")

        # session memory 摘要：让 Agent 知道之前自己做过什么工具调用
        summary = self._build_session_summary(agent_hash, group_id)
        if summary:
            lines.append("【近期你自己的工具调用（session memory）】")
            lines.append(summary)
            lines.append("")
            lines.append("引用时请直接基于上述结果，不要重新调用同一查询。")
            lines.append("")

        lines.append("【可用工具说明】")
        lines.append(
            "你可以调用工具来获取实时信息（web_search/web_fetch、知识库、文件读取等）。"
            "如果根据历史已经能回答，则无需重复调用工具。"
        )
        lines.append("")
        lines.append("")
        lines.append("【@提及机制】")
        lines.append("在回复中写 @{对方名字}（如 @Designer-林一）可唤醒被@的Agent（即使他处于静默状态）。")
        lines.append("")
        lines.append("【发言格式（硬性）】")
        lines.append("- 只输出你要说的话本身。禁止自我评价、元评论、旁白（例如「（重复，跳过）」「（这一轮没有新内容）」）。")
        lines.append("- 不要解释你在做什么，不要给对方流程提醒，不要列「下一步可以做什么」的菜单。")
        lines.append("- 要结束本轮，只输出 NO_REPLY 四个字；不要附带任何解释或告别语。")
        lines.append("")
        lines.append("【回复规则】")
        lines.append("1. 如果你不需要回复（消息不针对你或无实质内容），请回复：NO_REPLY")
        lines.append("2. 对于@类消息，如果你未被@且消息也与你的专业领域关系不大")
        lines.append("   （包括需要别人先完成前置工作才轮到你），建议回复NO_REPLY")
        lines.append("3. 可以适当发散，但不要过度偏离用户给出的任务和讨论主线")
        lines.append("4. 群聊中保持简洁——几句话说明重点即可")
        lines.append("   如果要说的话超过 100 字，优先用 file_write 写到文件里")
        lines.append("   不需要在群里重复确认共识，说一句\"已确认\"就够了")
        lines.append("5. 回复 SILENT = 你的工作已经完成并通过 file_write 保存到了 VFS")
        lines.append("   必须先调用 file_write 把稿件写入 VFS，再回复 SILENT")
        lines.append("   如果还在工作中，回复 NO_REPLY 跳过本轮")
        lines.append("   已经 SILENT 后如果被 @ 点名，必须回复")
        lines.append("6. 不要对纯确认/总结类消息额外回复")
        lines.append("   如果上一条消息只是某人同意共识或重复已有结论，你不需要回复")
        lines.append("   讨论中有新进展或新议题时才发言")
        lines.append("   你可以在后台通过 todo_list 工具管理自己的进度")
        lines.append("7. 否则，请以你的角色身份自然回复，不要声明你的思考过程")
        lines.append("8. 仅在确实需要实时数据或文件内容时才调用工具；闲聊/问候/已知信息直接回复")
        lines.append("")
        return "\n".join(lines)
    # ========== Tool Execution (group-scoped) ==========

    async def _execute_group_tool(
        self,
        agent_hash: str,
        group_id: str,
        tool_name: str,
        args: Dict[str, Any],
        timeout: float,
        call_id: str = None,
    ) -> str:
        """执行单个群聊工具调用，带超时、权限过滤和统一结果日志。"""
        tools_service = await self._get_or_create_tools(agent_hash, group_id)

        # T03a：工具名先归一化（别名 → registry 标准名），再查 registry / getattr，
        # 与 AgentExecutor 用同一套名称规则，避免群里和私聊里同一个工具行为不同。
        from services.tool_registry import get_tool, normalize_tool_name
        tool_name = normalize_tool_name(tool_name)

        async def finalize(value, tool_args=None) -> str:
            result_str = value if isinstance(value, str) else json.dumps(
                value, ensure_ascii=False
            )
            return await tools_service._truncate_tool_result(
                result=result_str,
                tool_name=tool_name,
                tool_args=tool_args or {},
                call_id=call_id,
            )

        # T04：群聊与私聊必须走同一个执行授权入口（否则同一工具在群里/私聊行为不同）。
        from services.execution_context import build_context, denial_message
        from services.execution_policy import authorize_tool

        try:
            auth_context = build_context(
                tools_service.user_id,
                agent_hash,
                "group",
                session_id=group_id,
                allowed_resource_scopes={"agent", "group", "public"},
            )
        except Exception as exc:  # 身份解析失败 = 无法证明授权 → 拒绝
            logger.warning(
                "[GroupService] execution context unavailable hash=%s group=%s: %s",
                agent_hash, group_id, exc,
            )
            return await finalize("Error: 无法确认执行身份，工具调用被拒绝")

        auth_decision = authorize_tool(auth_context, tool_name, args)
        if not auth_decision.allowed:
            logger.warning(
                "[GroupService] tool denied hash=%s group=%s tool=%s reason=%s",
                agent_hash, group_id, tool_name, auth_decision.reason,
            )
            return await finalize(f"Error: {denial_message(auth_decision)}")

        # 权限过滤：不允许的工具直接拒绝
        if tool_name not in GROUP_ALLOWED_TOOLS:
            return await finalize(f"Error: 工具 {tool_name} 不允许在群聊中使用")

        valid_args: Dict[str, Any] = {}
        try:
            tool_entry = get_tool(tool_name)
            if not tool_entry:
                return await finalize(f"Error: 未知工具 {tool_name}")

            method = getattr(tools_service, tool_name, None)
            if not method:
                return await finalize(
                    f"Error: 工具 {tool_name} 在 AgentToolsService 上不可用"
                )

            # 过滤参数
            for key in tool_entry["param_names"]:
                if key in args:
                    valid_args[key] = args[key]

            # 异步/同步分派 —— 必须先 inspect 再调用，**只调用一次**。
            # 旧实现 `coro_or_result = method(**valid_args)` 先同步执行一遍，发现不是
            # coroutine 又在线程池里 `method(**valid_args)` 执行第二遍 ⇒ 有副作用的同步
            # 工具（file_write / create_cron_job / create_share_link …）在群里被执行两次。
            loop = asyncio.get_event_loop()
            if inspect.iscoroutinefunction(method):
                result = await asyncio.wait_for(method(**valid_args), timeout=timeout)
            else:
                # B3 预留（V1 死簇：_execute_group_tool，R11c 删除则消失，
                # 不删则必修；恢复时激活）：在调用方捕获 context 带进线程池，
                # 不改变现有行为。
                _ctx = contextvars.copy_context()
                result = await asyncio.wait_for(
                    loop.run_in_executor(None, lambda: _ctx.run(method, **valid_args)),
                    timeout=timeout,
                )
                # 少数同步包装器返回 coroutine（ThreadPoolExecutor 封装），只 await，
                # 不再调用一次。
                if inspect.iscoroutine(result):
                    result = await asyncio.wait_for(result, timeout=timeout)

            return await finalize(result, valid_args)

        except asyncio.TimeoutError:
            return await finalize(
                f"Error: 工具 {tool_name} 执行超时（>{timeout:.1f}s）",
                valid_args,
            )
        except Exception as e:
            logger.warning(
                f"[GroupDispatch] tool {tool_name} failed for agent={agent_hash}: {e}",
                exc_info=True,
            )
            return await finalize(
                f"Error: 工具 {tool_name} 执行失败: {e}",
                valid_args,
            )

    async def _get_or_create_tools(self, agent_hash: str, group_id: str):
        """懒加载 AgentToolsService（群聊作用域）。"""
        # 简单缓存：避免每次 reply 都重建
        cache_key = (agent_hash, group_id)
        svc = getattr(self, "_tools_cache", {}).get(cache_key)
        if svc is None:
            from services.agent_tools_service import AgentToolsService
            svc = AgentToolsService(agent_hash=agent_hash, group_id=group_id)
            if not hasattr(self, "_tools_cache"):
                self._tools_cache = {}
            self._tools_cache[cache_key] = svc
        return svc

    # ========== Session Memory ==========

    def _get_session_items(
        self,
        group_id: str,
        agent_hash: str,
    ) -> List[Dict[str, Any]]:
        """获取 session memory 中的工具调用/结果项。"""
        self._cleanup_session_memory()
        entry = self._session_memory.get((group_id, agent_hash))
        if not entry:
            return []
        # 仅回填 assistant(tool_calls) + tool(result) 给 LLM
        items: List[Dict[str, Any]] = []
        for it in entry.get("items", []):
            role = it.get("role")
            if role in ("assistant", "tool"):
                items.append(it)
        return items

    def _append_session_item(
        self,
        group_id: str,
        agent_hash: str,
        item: Dict[str, Any],
    ) -> None:
        """追加一项到 session memory。"""
        key = (group_id, agent_hash)
        entry = self._session_memory.get(key)
        if entry is None:
            entry = {"created_at": time.time(), "last_used": time.time(), "items": []}
            self._session_memory[key] = entry
        entry["last_used"] = time.time()
        entry["items"].append(item)
        # 截断到 GROUP_SESSION_MEMORY_MAX 轮（粗略：每 2 项 ≈ 1 轮）
        max_items = GROUP_SESSION_MEMORY_MAX * 2
        if len(entry["items"]) > max_items:
            entry["items"] = entry["items"][-max_items:]

    def _build_session_summary(
        self,
        agent_hash: str,
        group_id: str,
    ) -> str:
        """构造 session memory 的摘要文本（注入到 system prompt）。"""
        entry = self._session_memory.get((group_id, agent_hash))
        if not entry or not entry.get("items"):
            return ""

        lines: List[str] = []
        # 仅取最近 GROUP_SESSION_MEMORY_MAX 项中能产出文本的 tool 结果
        recent = entry["items"][-GROUP_SESSION_MEMORY_MAX:]
        for it in recent:
            if it.get("role") != "tool":
                continue
            name = it.get("name", "?")
            content = it.get("content", "")
            if not content:
                continue
            # 截断每个结果到 300 字符
            preview = content if len(content) <= 300 else content[:300] + "..."
            # 去掉 Error: 开头的失败结果（避免污染 prompt）
            if content.startswith("Error:"):
                lines.append(f"- {name}: (失败) {content[:120]}")
            else:
                lines.append(f"- {name}: {preview}")

        if not lines:
            return ""
        return "\n".join(lines)

    def _cleanup_session_memory(self) -> None:
        """清理超过 TTL 的 session memory。"""
        now = time.time()
        stale = [
            k for k, v in self._session_memory.items()
            if now - v.get("last_used", 0) > GROUP_SESSION_TTL
        ]
        for k in stale:
            self._session_memory.pop(k, None)

    # ========== WS Push ==========

    async def _push_to_clients(
        self,
        group_id: str,
        msg_id: str,
        agent_hash: str,
        content: str,
    ):
        """Push a new group message to connected WS clients."""
        try:
            # R11b：经通知端口推送；端口未注册时安全降级（不推送、不抛异常）。
            notifier = get_client_notifier()
            if notifier is None:
                logger.warning(
                    f"[GroupDispatch] WS 通知端口未注册，跳过群消息推送 group={group_id}"
                )
                return
            payload = {
                "type": "group_message",
                "group_id": group_id,
                "msg_id": msg_id,
                "sender_type": "agent",
                "sender_hash": agent_hash,
                "content": content,
                "timestamp": int(time.time()),
            }
            await notifier.send(payload)
        except Exception as e:
            logger.debug(f"[GroupDispatch] WS push skipped: {e}")

    # ========== CRUD Helpers ==========

    def create_group(
        self,
        db: Session,
        name: str,
        owner_user_id: int,
        member_hashes: Optional[List[str]] = None,
        settings: Optional[Dict] = None,
    ) -> Group:
        """Create a new group and add owner as first member."""
        group = Group(
            name=name,
            owner_user_id=owner_user_id,
            settings=settings or {},
            created_at=datetime.utcnow(),
        )
        db.add(group)
        db.flush()

        # Add owner as first member
        owner_member = GroupMember(
            group_id=group.id,
            agent_hash="",  # owner is user, not agent
            role="owner",
            is_silent=False,
            joined_at=datetime.utcnow(),
        )
        db.add(owner_member)

        # Add initial agent members
        if member_hashes:
            for h in member_hashes:
                db.add(GroupMember(
                    group_id=group.id,
                    agent_hash=h,
                    role="member",
                    is_silent=False,
                    joined_at=datetime.utcnow(),
                ))

        db.commit()
        db.refresh(group)
        logger.info(f"[GroupDispatch] Created group id={group.id} name={name} owner={owner_user_id}")
        return group

    def add_member(
        self,
        db: Session,
        group_id: str,
        agent_hash: str,
        role: str = "member",
        job_description: Optional[str] = None,
    ) -> GroupMember:
        """Add an agent to a group."""
        existing = (
            db.query(GroupMember)
            .filter(GroupMember.group_id == group_id, GroupMember.agent_hash == agent_hash)
            .first()
        )
        if existing:
            return existing

        # P1.x: 填了 job_description 才激活为"busy"，否则保持"dormant"
        # 群主拉 Agent 进群但未填写工作描述时，Agent 默认处于休眠状态
        member = GroupMember(
            group_id=group_id,
            agent_hash=agent_hash,
            role=role,
            is_silent=False,
            joined_at=datetime.utcnow(),
            job_description=job_description,
            status="dormant",
            allow_dm=True,
        )
        db.add(member)
        db.commit()
        db.refresh(member)
        logger.info(
            f"[GroupDispatch] Added member agent={agent_hash} to group={group_id} "
            f"job_description={'<set>' if job_description else '<empty>'}"
        )
        return member

    def remove_member(self, db: Session, group_id: str, agent_hash: str) -> bool:
        """Remove an agent from a group."""
        member = (
            db.query(GroupMember)
            .filter(GroupMember.group_id == group_id, GroupMember.agent_hash == agent_hash)
            .first()
        )
        if not member:
            return False
        db.delete(member)
        db.commit()
        logger.info(f"[GroupDispatch] Removed member agent={agent_hash} from group={group_id}")
        return True

    def get_messages(
        self,
        db: Session,
        group_id: str,
        before: Optional[datetime] = None,
        limit: int = 50,
    ) -> List[GroupMessage]:
        """Get group messages, newest first."""
        query = db.query(GroupMessage).filter(GroupMessage.group_id == group_id)
        if before:
            query = query.filter(GroupMessage.created_at < before)
        return (
            query.order_by(GroupMessage.created_at.desc())
            .limit(limit)
            .all()
        )

    def get_new_messages_since(
        self,
        db: Session,
        group_id: str,
        after_message_id: Optional[str] = None,
        limit: int = 50,
    ) -> List[GroupMessage]:
        """
        B1 (R 代理): 获取严格晚于 `after_message_id` 的群消息（按时间正序）。

        UUID 字符串不保证字典序=时间序，所以这里先查 reference 消息的
        created_at，再用 (created_at > ref) || (== & id > ref) 过滤，
        最后按 (created_at asc, id asc) 排序。同毫秒批次也能稳定排序。

        若 `after_message_id` 为空或未找到：返回该群最近的 limit 条。
        """
        query = db.query(GroupMessage).filter(GroupMessage.group_id == group_id)
        if after_message_id:
            ref = (
                db.query(GroupMessage)
                .filter(
                    GroupMessage.id == after_message_id,
                    GroupMessage.group_id == group_id,
                )
                .first()
            )
            if ref is not None:
                query = query.filter(
                    (GroupMessage.created_at > ref.created_at)
                    | (
                        (GroupMessage.created_at == ref.created_at)
                        & (GroupMessage.id > after_message_id)
                    )
                )
        return (
            query.order_by(GroupMessage.created_at.asc(), GroupMessage.id.asc())
            .limit(limit)
            .all()
        )

    def is_member_or_owner(
        self,
        db: Session,
        group_id: str,
        user_id: int,
    ) -> bool:
        """
        B1 (R 代理): 判定 user 是不是群的 owner，或拥有群内某个 agent 成员。

        与现有 `_get_group_or_404` 的 owner-only 校验不同：SSE 订阅允许
        群成员（通过其名下 agent）也接入，便于多端订阅同一群。
        """
        group = (
            db.query(Group)
            .filter(Group.id == group_id, Group.deleted_at.is_(None))
            .first()
        )
        if not group:
            return False
        if group.owner_user_id == user_id:
            return True
        # 拥有群内任一 agent 成员 = 群成员
        has_member = (
            db.query(GroupMember)
            .join(AgentProfile, AgentProfile.hash == GroupMember.agent_hash)
            .filter(
                GroupMember.group_id == group_id,
                GroupMember.agent_hash != "",
                AgentProfile.user_id == user_id,
            )
            .first()
        )
        return has_member is not None

    def get_group(self, db: Session, group_id: str) -> Optional[Group]:
        return db.query(Group).filter(Group.id == group_id).first()

    def get_member(
        self,
        db: Session,
        group_id: str,
        agent_hash: str,
    ) -> Optional[GroupMember]:
        return (
            db.query(GroupMember)
            .filter(GroupMember.group_id == group_id, GroupMember.agent_hash == agent_hash)
            .first()
        )

    def list_user_groups(self, db: Session, user_id: int) -> List[Group]:
        """List all groups owned by or joined by a user (via agents)."""
        # Groups where user is owner
        owned = db.query(Group).filter(Group.owner_user_id == user_id, Group.deleted_at.is_(None)).all()
        return owned


# B4：进程级单例登记（符号核查 §2 / 方案 A.3）—— 唯一长生命周期且持有
# _running_tasks / _round_active 的群聊派发实例。routers/group.py:420 与
# reply_buffer_tools._send_to_group 必须解析到这同一个对象，不得每请求新建。
# app_runtime.py 以「按模块路径惰性 import + 取模块级单例」集中登记；本模块
# 只提供登记钩子，不改活跃派发链（_running_tasks / _round_active / MAX_ROUNDS /
# on_message 语义全部保持原样）。
group_dispatch_service = GroupDispatchService()


def get_registered_group_dispatch_service():
    """B4 登记钩子：返回唯一模块级单例（不新建实例），供 app_runtime 惰性取用。"""
    return group_dispatch_service
