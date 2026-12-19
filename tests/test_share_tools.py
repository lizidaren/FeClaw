"""分享链接管理工具：list_share_links / revoke_share_link / 默认开启 / 描述约束。"""
from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace

import pytest

from config import settings
from models.database import AgentProfile, ShareMapping, User
from services.agent_init_service import AgentInitService
from services.tool_registry import TOOL_REGISTRY, tool_metadata, CAP_SHARE_READ, CAP_SHARE_MANAGE
from services.tools import AgentToolsService
from utils.auth import hash_password


@pytest.fixture(autouse=True)
def _share_settings(monkeypatch):
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")
    monkeypatch.setattr(settings, "FECLAW_SUBDOMAIN_ENABLED", False)


@pytest.fixture
def env(isolated_runtime):
    db = isolated_runtime.db.session_factory()
    try:
        now = datetime.datetime.utcnow()
        user = User(
            username="sharetool_" + uuid.uuid4().hex[:8],
            password_hash=hash_password("pw123456"),
            salt=None,
            is_admin=False,
        )
        db.add(user)
        db.commit()
        db.refresh(user)

        a1 = AgentProfile(
            user_id=user.id, hash="st" + uuid.uuid4().hex[:6].replace("0", "a"),
            totp_secret="SECRET1", name="A1", status="initialized", configured_at=now,
        )
        a2 = AgentProfile(
            user_id=user.id, hash="st" + uuid.uuid4().hex[:6].replace("0", "b"),
            totp_secret="SECRET2", name="A2", status="initialized", configured_at=now,
        )
        db.add_all([a1, a2])
        db.commit()
        db.refresh(a1)
        db.refresh(a2)

        m1 = ShareMapping(
            user_id=str(user.id), agent_hash=a1.hash,
            vfs_path="/workspace/output/notes.md",
            share_hash=uuid.uuid4().hex[:16], slug="share-tool-slug",
            mode="share", created_at=now, expires_at=now + datetime.timedelta(hours=24),
        )
        m2 = ShareMapping(
            user_id=str(user.id), agent_hash=a2.hash,
            vfs_path="/workspace/output/other.md",
            share_hash=uuid.uuid4().hex[:16], slug="other-tool-slug",
            mode="share", created_at=now, expires_at=now + datetime.timedelta(hours=24),
        )
        db.add_all([m1, m2])
        db.commit()
        db.refresh(m1)
        db.refresh(m2)
        return SimpleNamespace(
            db=db, user_id=str(user.id),
            hash1=a1.hash, hash2=a2.hash, share1_id=m1.id, share2_id=m2.id,
        )
    finally:
        db.close()


def test_new_agent_defaults_include_share_manage_tools():
    assert "list_share_links" in AgentInitService.AVAILABLE_TOOLS
    assert "revoke_share_link" in AgentInitService.AVAILABLE_TOOLS
    assert "list_share_links" in AgentInitService.DEFAULT_ENABLED_TOOLS
    assert "revoke_share_link" in AgentInitService.DEFAULT_ENABLED_TOOLS
    assert "list_share_links" in TOOL_REGISTRY
    assert "revoke_share_link" in TOOL_REGISTRY


def test_share_manage_tool_metadata():
    meta_r = tool_metadata("list_share_links")
    assert CAP_SHARE_READ in meta_r.required_capabilities
    meta_w = tool_metadata("revoke_share_link")
    assert CAP_SHARE_MANAGE in meta_w.required_capabilities
    desc = TOOL_REGISTRY["create_share_link"]["description"]
    assert "不需要重新生成" in desc


def test_list_share_links_only_own_agent(env):
    svc1 = AgentToolsService(env.hash1)
    out = svc1.list_share_links()
    assert f"#{env.share1_id}" in out
    assert "/workspace/output/notes.md" in out
    assert "share-tool-slug" in out
    assert f"#{env.share2_id}" not in out
    assert "/workspace/output/other.md" not in out

    out2 = AgentToolsService(env.hash2).list_share_links()
    assert f"#{env.share2_id}" in out2
    assert f"#{env.share1_id}" not in out2


def test_list_share_links_empty_message(env):
    # 把 share1 撤销后，active 列表应为空
    AgentToolsService(env.hash1).revoke_share_link(env.share1_id)
    out = AgentToolsService(env.hash1).list_share_links()
    assert "当前没有分享链接" in out


def test_revoke_share_link_own_and_idempotent(env):
    svc = AgentToolsService(env.hash1)
    out = svc.revoke_share_link(env.share1_id)
    assert f"#{env.share1_id}" in out and "已撤销分享链接" in out

    db = env.db
    row = db.query(ShareMapping).filter(ShareMapping.id == env.share1_id).first()
    assert row is not None and row.revoked_at is not None  # 软删除保留行

    out2 = svc.revoke_share_link(env.share1_id)
    assert "已撤销分享链接" in out2


def test_revoke_share_link_cannot_touch_other_agent(env):
    out = AgentToolsService(env.hash1).revoke_share_link(env.share2_id)
    assert out.startswith("Error:")

    db = env.db
    row = db.query(ShareMapping).filter(ShareMapping.id == env.share2_id).first()
    assert row is not None and row.revoked_at is None
