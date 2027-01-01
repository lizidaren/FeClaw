"""学习向导欢迎消息入库（assistant-only，不伪造用户消息）。

Agent 初始化完成后，为新用户在该 Agent 下写入一条仅含 assistant 欢迎语的
``ConversationSession``，并同步一条 ``ChatHistory`` 投影，让首次进入对话页
就能看到欢迎语。
"""

from __future__ import annotations

import json
import logging
import secrets
import uuid
from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from models.database import ChatHistory, ConversationSession
from services.template_manager import TemplateManager

logger = logging.getLogger(__name__)

DEFAULT_WELCOME = "你好，我是你的AI学习向导，有什么可以帮你？"

LEARNING_TEMPLATE_ID = "internal::learning"

# 学习向导欢迎消息上的年级选择卡（survey：非判分单选）
WELCOME_GRADE_SURVEY_SPEC: Dict[str, Any] = {
    "v": 1,
    "blocks": [{
        "type": "card",
        "title": "你现在几年级？",
        "children": [{
            "type": "choice",
            "id": "grade",
            "survey": True,
            "options": [
                {"value": "高一", "label": "高一"},
                {"value": "高二", "label": "高二"},
                {"value": "高三", "label": "高三"},
                {"value": "其他 / 等下再说", "label": "其他 / 等下再说"},
            ],
            "submitLabel": "确认",
        }],
    }],
}


def _resolve_welcome_text(db: Session, user, agent) -> str:
    """从 Agent 模板 definition 取 welcome，替换 {username}；缺失则用默认短欢迎。"""
    template_id = getattr(agent, "template_id", None)
    definition = TemplateManager.get_definition(db, template_id) if template_id else None
    raw = definition.get("welcome") if isinstance(definition, dict) else None
    if not raw:
        raw = DEFAULT_WELCOME
    username = getattr(user, "username", "") or ""
    return str(raw).replace("{username}", username)


def _build_welcome_ui(agent) -> Optional[Dict[str, Any]]:
    """仅 internal::learning 模板：生成合法的 GenUI 年级选择卡 spec。"""
    if getattr(agent, "template_id", None) != LEARNING_TEMPLATE_ID:
        return None
    from services.genui_service import fallback_text, validate_spec

    ok, errors, normalized = validate_spec(WELCOME_GRADE_SURVEY_SPEC)
    if not ok or normalized is None:
        logger.warning("[agent_welcome] 欢迎卡片 spec 不合法: %s", errors)
        return None
    ui_id = "u_" + secrets.token_hex(4)
    normalized["id"] = ui_id
    normalized["fallback"] = fallback_text(normalized)
    return normalized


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
    welcome_ui = _build_welcome_ui(agent)
    message_id: Optional[str] = None
    welcome_msg: Dict[str, Any] = {
        "role": "assistant",
        "content": welcome_text,
        "timestamp": now.isoformat(),
    }
    if welcome_ui is not None:
        message_id = f"welcome_{session_id}"
        welcome_msg["message_id"] = message_id
        welcome_msg["ui"] = welcome_ui
    messages = [welcome_msg]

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

    history_kwargs: Dict[str, Any] = dict(
        user_id=user.id,
        agent_hash=agent.hash,
        role="assistant",
        content=welcome_text,
        channel="web",
        session_id=session_id,
        created_at=now,
    )
    if welcome_ui is not None:
        history_kwargs["meta"] = {"message_id": message_id, "ui": welcome_ui}
    history = ChatHistory(**history_kwargs)
    db.add(history)

    db.commit()
    return True
