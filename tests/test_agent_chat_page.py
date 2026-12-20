"""聊天页（templates/agent_chat.html）视觉重写后的静态契约断言。"""
from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHAT = os.path.join(ROOT, "templates", "agent_chat.html")


def _read(path: str = CHAT) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _markup(text: str) -> str:
    start = text.index("<body>")
    rest = text[start:]
    cut = rest.find("<script")
    return rest if cut < 0 else rest[:cut]


def test_topbar_has_three_elements():
    markup = _markup(_read())
    assert 'href="/dashboard"' in markup
    assert "控制台" in markup
    assert 'id="agentTitle"' in markup
    assert 'href="/agent/{{ agent_hash }}/info"' in markup
    assert "⋯" in markup
    # 顶栏名称来自真实页面上下文（不是写死）
    assert "{{ agent_name" in markup
    assert "学习向导" not in markup


def test_no_persistent_sidebar_markup():
    markup = _markup(_read())
    assert 'class="sidebar"' not in markup
    assert 'id="sidebar"' not in markup
    assert "对话历史" not in markup


def test_mobile_and_message_layout_styles():
    text = _read()
    assert "100dvh" in text
    assert "safe-area-inset-bottom" in text
    assert "white-space: nowrap" in text  # 顶栏标题不折行
    assert ".message.user .bubble" in text
    # 用户气泡改为中性墨灰（去蓝底白字）
    assert "var(--user-bubble)" not in text
    m_user = re.search(r"\.message\.user \.bubble\s*\{([^}]*)\}", text, re.S)
    assert m_user and "var(--surface-2)" in m_user.group(1)
    assert ".message.assistant .bubble" in text
    # Agent 消息无气泡
    m = re.search(r"\.message\.assistant \.bubble\s*\{([^}]*)\}", text, re.S)
    assert m and "background: transparent" in m.group(1) and "border: 0" in m.group(1)


def test_message_time_and_date_divider_logic():
    text = _read()
    assert "function parseMessageTime" in text
    assert "function formatHHMM" in text
    assert "function formatDateDivider" in text
    assert "function localDateKey" in text
    assert "date-divider" in text
    assert "data-timestamp" in text
    assert "_ensureDateDivider" in text
    assert "getHours()" in text and "getMinutes()" in text


def test_chat_core_js_features_preserved():
    text = _read()
    for needle in (
        "POST /api/chat/stream",
        "fetch('/api/chat/stream'",
        "client_request_id",
        "DURABLE_RUN.begin(",
        "recoverPendingTurn",
        "function streamChatTurn",
        "ConnectionManager",
        "onTool",
        "onToolResult",
        "renderMarkdown",
        "katex.min.js",
        "handleImageSelect",
        "/api/file/upload",
        "showError",
        "new URLSearchParams",
        "function renderSessionList",
        "topic_display",
    ):
        assert needle in text, needle


def test_chat_composer_and_existing_ids():
    markup = _markup(_read())
    for elem_id in (
        "messagesContainer",
        "inputContainer",
        "inputField",
        "sendBtn",
        "imageInput",
        "imagePreviewArea",
        "jumpToBottomBtn",
        "wsStatusDot",
        "wsStatusTooltip",
        "agentTitle",
        "chatTitle",
    ):
        assert f'id="{elem_id}"' in markup, elem_id
    assert 'class="image-btn"' in markup
    assert "textarea" in markup


def test_forbidden_mock_and_copy():
    text = _read()
    assert "mock" not in text.lower()
    assert "学习助手" not in text
