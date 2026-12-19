"""学习向导欢迎消息入库（assistant-only，不伪造用户消息）。

Agent 初始化完成后，为新用户在该 Agent 下写入一条仅含 assistant 欢迎语的
``ConversationSession``，并同步一条 ``ChatHistory`` 投影，让首次进入对话页
就能看到欢迎语。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from models.database import ChatHistory, ConversationSession
from services.template_manager import TemplateManager

logger = logging.getLogger(__name__)

DEFAULT_WELCOME = "你好，我是你的AI学习向导，有什么可以帮你？"


def _resolve_welcome_text(db: Session, user, agent) -> str:
    """从 Agent 模板 definition 取 welcome，替换 {username}；缺失则用默认短欢迎。"""
    template_id = getattr(agent, "template_id", None)
    definition = TemplateManager.get_definition(db, template_id) if template_id else None
    raw = definition.get("welcome") if isinstance(definition, dict) else None
    if not raw:
        raw = DEFAULT_WELCOME
    username = getattr(user, "username", "") or ""
    return str(raw).replace("{username}", username)


def ensure_welcome_session(db: Session, *, user, agent) -> bool:
    """确保该用户在该 Agent 下有一条欢迎会话。

    幂等：若该 ``agent_hash`` 下该用户已有任何 ``ConversationSession``，
    什么都不做并返回 False；否则写入 1 条 assistant-only 会话 + ChatHistory
    投影并返回 True。
    """
    existing = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.agent_hash == agent.hash,
            ConversationSession.user_id == user.id,
        )
        .first()
    )
    if existing is not None:
        return False

    welcome_text = _resolve_welcome_text(db, user, agent)
    now = datetime.utcnow()
    session_id = f"sess_{uuid.uuid4().hex[:16]}"
    messages = [
        {
            "role": "assistant",
            "content": welcome_text,
            "timestamp": now.isoformat(),
        }
    ]

    session = ConversationSession(
        session_id=session_id,
        user_id=user.id,
        agent_hash=agent.hash,
        channel=None,
        topic="[web]",
        messages=json.dumps(messages, ensure_ascii=False),
        message_count=1,
        token_count=0,
        is_archived=False,
        created_at=now,
        updated_at=now,
    )
    db.add(session)

    history = ChatHistory(
        user_id=user.id,
        agent_hash=agent.hash,
        role="assistant",
        content=welcome_text,
        channel="web",
        session_id=session_id,
        created_at=now,
    )
    db.add(history)

    db.commit()
    return True
