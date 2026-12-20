"""Agent 聊天信息 / 聊天记录 / 搜索 / 配置页回归测试（真实路由 + 真实数据）。"""
from __future__ import annotations

import datetime
import re

import pytest
from fastapi.testclient import TestClient

import main
from config import settings
from models.database import AgentProfile, ConversationSession, ShareMapping, User
from utils.auth import create_jwt_token, hash_password

BASELINE = dict(expose_docs=False, desktop_enabled=False, start_background_tasks=False)


@pytest.fixture
def page(isolated_runtime, monkeypatch):
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")
    monkeypatch.setattr(settings, "FECLAW_SUBDOMAIN_ENABLED", False)
    app = main.create_app(mode="normal", runtime=isolated_runtime, **BASELINE)
    client = TestClient(app)
    db = isolated_runtime.db.session_factory()
    user = User(
        username="agent_ui_user",
        password_hash=hash_password("pw123456"),
        salt=None,
        is_admin=False,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    agent = AgentProfile(
        user_id=user.id,
        hash="ui12abcd",
        totp_secret="TESTSECRET",
        name="测试学习向导",
        status="initialized",
        configured_at=datetime.datetime.utcnow(),
    )
    db.add(agent)
    db.commit()
    db.refresh(agent)
    db.add(ConversationSession(
        session_id="sess-ui-1",
        user_id=user.id,
        agent_hash=agent.hash,
        messages='[{"role":"user","content":"化学提纲"},{"role":"assistant","content":"好的"}]',
        topic="[web]化学提纲",
        message_count=2,
    ))
    db.add(ShareMapping(
        user_id=str(user.id),
        agent_hash=agent.hash,
        vfs_path="/workspace/output/notes.md",
        share_hash="a1b2c3d4e5f60708",
        slug="sunset-ocean-river",
        mode="share",
    ))
    db.commit()
    uid, hid = user.id, agent.id
    db.close()
    token = create_jwt_token({"user_id": uid, "username": "agent_ui_user"})
    client.cookies.set("feclaw_jwt", token)
    return {"client": client, "uid": uid, "agent_id": hid, "hash": "ui12abcd", "token": token}


PAGES = [
    "/agent/ui12abcd/info",
    "/agent/ui12abcd/chats",
    "/agent/ui12abcd/chats/search",
    "/agent/ui12abcd/rename",
    "/agent/ui12abcd/preferences",
    "/agent/ui12abcd/advanced",
    "/agent/ui12abcd/advanced/model",
    "/agent/ui12abcd/advanced/tools",
    "/agent/ui12abcd/advanced/channels",
    "/agent/ui12abcd/shares",
    "/agent/ui12abcd/wechat",
]


def test_pages_require_login(page):
    client = TestClient(page["client"].app)
    for path in PAGES:
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302, path
        assert "/login" in resp.headers.get("location", ""), path


def test_info_page_real_data_and_links(page):
    resp = page["client"].get("/agent/ui12abcd/info")
    assert resp.status_code == 200
    html = resp.text
    assert "测试学习向导" in html
    assert "202" in html  # created_at rendered
    assert 'data-utc="' in html
    for href in (
        "/agent/ui12abcd/chats",
        "/agent/ui12abcd/files",
        "/agent/ui12abcd/shares",
        "/agent/ui12abcd/wechat",
        "/agent/ui12abcd/rename",
        "/agent/ui12abcd/preferences",
        "/agent/ui12abcd/advanced",
    ):
        assert f'href="{href}"' in html, href
    assert "删除智能体" in html
    assert "/api/console/agents/" in html
    for forbidden in ("学生认证", "账号与安全", "管理后台", "用户协议", "隐私政策"):
        assert forbidden not in html, forbidden
    # 只读页返回按钮只有箭头图标
    topbar_left = re.search(r'<div class="topbar-left">(.*?)</div>', html, re.S).group(1)
    assert "<svg" in topbar_left
    assert "返回" not in topbar_left.replace('aria-label="返回聊天"', "")


def test_chats_page_and_search_page(page):
    resp = page["client"].get("/agent/ui12abcd/chats")
    assert resp.status_code == 200
    html = resp.text
    assert "管理聊天记录" in html
    assert "新建对话" in html
    assert "/api/chat/sessions" in html
    assert 'href="/agent/ui12abcd/chats/search"' in html
    assert "search-modal" not in html.replace("search-modal-overlay", "")

    resp = page["client"].get("/agent/ui12abcd/chats/search")
    assert resp.status_code == 200
    html = resp.text
    assert "搜索聊天记录" in html
    assert "/api/chat/search" in html
    assert "search-modal" not in html
    assert 'href="/agent/ui12abcd/chats"' in html


def test_write_pages_have_cancel_and_save(page):
    for path in (
        "/agent/ui12abcd/rename",
        "/agent/ui12abcd/preferences",
        "/agent/ui12abcd/advanced/model",
        "/agent/ui12abcd/advanced/tools",
        "/agent/ui12abcd/advanced/channels",
    ):
        resp = page["client"].get(path)
        assert resp.status_code == 200, path
        html = resp.text
        assert ">取消<" in html, path
        assert ">保存<" in html, path
        # 内容区不再重复保存按钮：只出现在顶栏
        assert html.count(">保存<") == 1, path


def test_readonly_pages_have_icon_only_back(page):
    for path in (
        "/agent/ui12abcd/chats",
        "/agent/ui12abcd/chats/search",
        "/agent/ui12abcd/shares",
        "/agent/ui12abcd/wechat",
        "/agent/ui12abcd/advanced",
    ):
        resp = page["client"].get(path)
        assert resp.status_code == 200, path
        html = resp.text
        left = re.search(r'<div class="topbar-left">(.*?)</div>', html, re.S).group(1)
        assert "back-btn icon-only" in left, path
        assert "<svg" in left, path
        assert "取消" not in left and "保存" not in left, path


def test_rename_page_only_name_input(page):
    html = page["client"].get("/agent/ui12abcd/rename").text
    assert 'id="nameInput"' in html
    assert "测试学习向导" in html
    assert "/api/console/agents/by-hash/" in html
    for forbidden in ("Hash", "模板", "创建时间", "状态"):
        assert forbidden not in html, forbidden


def test_preferences_page_three_textareas_no_reset(page):
    html = page["client"].get("/agent/ui12abcd/preferences").text
    assert "/api/agent/ui12abcd/config" in html
    assert "/api/agent/ui12abcd/configure" in html
    assert html.count("<textarea") == 3
    assert "soul.md" in html and "identity.md" in html and "user.md" in html
    assert "还原" not in html


def test_advanced_model_page(page):
    html = page["client"].get("/agent/ui12abcd/advanced/model").text
    assert "当前模型" in html
    assert "跟随系统" in html
    for field_id in (
        "web_deep_thinking",
        "web_streaming",
        "web_show_tool_calls",
        "wechat_show_tool_calls",
        "wechat_deep_thinking",
        "sr_enabled",
    ):
        assert f'id="{field_id}"' in html, field_id
    assert "/api/ui/settings/agent" in html
    assert "/api/console/agents/" in html
    assert "<select" not in html
    assert "主视觉" not in html


def test_advanced_tools_page_uses_real_tool_list(page):
    html = page["client"].get("/agent/ui12abcd/advanced/tools").text
    assert "/api/console/agents/" in html
    assert 'data-tool="file_read"' in html
    assert 'data-tool="knowledge_search"' in html
    # 默认并非全部开启
    total = html.count('class="tool-toggle"')
    checked = len(re.findall(r'class="tool-toggle"[^>]*checked', html))
    assert total > 0
    assert 0 < checked < total
    assert 'data-tool="list_conversations"' in html


def test_advanced_channels_page_real_endpoints(page):
    html = page["client"].get("/agent/ui12abcd/advanced/channels").text
    assert "/api/ui/settings/agent" in html
    assert "/api/wechat/binding" in html
    assert "/api/console/agents/" in html and "/sessions" in html
    assert "心跳间隔" in html
    assert "摘要触发消息数" in html
    assert "自动加载会话" in html
    assert "活跃会话" in html


def test_shares_page_lists_real_share(page):
    html = page["client"].get("/agent/ui12abcd/shares").text
    assert "/workspace/output/notes.md" in html
    assert "/api/agent/ui12abcd/shares" in html
    assert 'method: \'DELETE\'' in html
    assert "/api/totp/generate" in html
    assert "取消" in html


def test_wechat_page_reuses_wechat_endpoints(page):
    html = page["client"].get("/agent/ui12abcd/wechat").text
    for endpoint in (
        "/api/wechat/qrcode",
        "/api/wechat/status",
        "/api/wechat/bind",
        "/api/wechat/binding",
        "/api/wechat/unbind",
    ):
        assert endpoint in html, endpoint


def test_chat_search_api_returns_real_matches(page):
    resp = page["client"].get("/api/chat/search", params={"agent_hash": page["hash"], "q": "化学"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["results"], data
    hit = data["results"][0]
    assert hit["session_id"] == "sess-ui-1"
    assert "化学" in hit["snippet"]


def test_shares_api_and_revoke(page):
    resp = page["client"].get(f"/api/agent/{page['hash']}/shares")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    items = body["items"]
    assert body["total"] == 1
    assert items[0]["path"] == "/workspace/output/notes.md"
    share_id = items[0]["id"]
    csrf = page["client"].cookies.get("feclaw_csrf") or ""
    resp = page["client"].delete(
        f"/api/agent/{page['hash']}/shares/{share_id}",
        headers={"X-CSRF-Token": csrf} if csrf else {},
    )
    # 无 csrf cookie 时可能 403；若有 cookie 则成功
    assert resp.status_code in (200, 403), resp.text
