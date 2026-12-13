"""P0-2 / P0-3 / P0-4 + /api/user/search 失败语义的回归测试。

覆盖：
1. 上传 `.md` 后触发 VFS 索引，假 embedding 下 `entries.json` 非空（P0-2）；
2. `PUT /api/file` 同样触发索引（P0-2）；
3. `knowledge_search` / `knowledge_get` 进入允许工具名、默认工具与 UI 工具组（P0-3）；
4. 无 embedding 时 `knowledge_search` 明确报「语义检索未配置」而不是空结果（P0-3 执行侧）；
5. `/api/user/search` 在 embedding 不可用时返回 `status:"unconfigured"` + message，
   不再 `ok + []`（额外项）；
6. `STORAGE_MODE=local` 时 `.md` 附件能正常解析出文本（P0-4）。

全部不依赖真实 key / 网络；embedding 用固定向量替身。
"""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import settings
import app_runtime
from services.vector_search_service import VECTOR_DIMENSION, VectorSearchService


def _fake_vec():
    return [0.1] * VECTOR_DIMENSION


@pytest.fixture()
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "VECTOR_STORAGE_BACKEND", "numpy")
    monkeypatch.setattr(settings, "QWEN_API_KEY", "")
    monkeypatch.delenv("QWEN_API_KEY", raising=False)
    rt = app_runtime.create_test_runtime(tmp_path / "rt")
    token = app_runtime.set_runtime(rt)
    try:
        yield rt
    finally:
        app_runtime.reset_runtime(token)


@pytest.fixture()
def local_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_MODE", "local")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setattr(settings, "PUBLIC_STORAGE_ROOT", str(tmp_path / "public"))
    from services.file_storage import create_file_storage

    return create_file_storage(mode="local"), tmp_path


@pytest.fixture()
def fake_embedding(monkeypatch):
    async def _embed(self, text):
        return _fake_vec()

    async def _embed_batch(self, texts):
        return [_fake_vec() for _ in texts]

    monkeypatch.setattr(VectorSearchService, "embed", _embed)
    monkeypatch.setattr(VectorSearchService, "embed_batch", _embed_batch)


class _FakeUpload:
    """只实现 upload 端点用到的异步 read(n)。"""

    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0

    async def read(self, n: int = -1):
        if self._pos >= len(self._data):
            return b""
        end = len(self._data) if n is None or n < 0 else self._pos + n
        chunk = self._data[self._pos:end]
        self._pos += len(chunk)
        return chunk


def _entries(runtime) -> list:
    path = os.path.join(runtime.vector_root, "idx-abcd-kb", "entries.json")
    if not os.path.isfile(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


# ────────────────────────────────────────────────────────────────────────
# P0-2：上传 / 写入触发索引
# ────────────────────────────────────────────────────────────────────────

def test_upload_md_triggers_index_and_entries_is_non_empty(
    runtime, local_storage, fake_embedding
):
    from routers import feclaw_domain

    storage, tmp_path = local_storage
    content = "榴莲笔记\nMANGOSTEEN-42\n第二行内容"

    with patch.object(feclaw_domain, "s", lambda: storage):
        resp = asyncio.run(
            feclaw_domain.upload_file_vfs(
                path="kb/mango.md",
                request=None,
                file=_FakeUpload(content.encode("utf-8")),
                agent_hash="abcd",
                _csrf=None,
            )
        )

    assert resp["status"] == "success", resp
    assert resp.get("index", {}).get("scheduled") is True, resp

    from services.vfs_indexer import wait_for_index

    status = wait_for_index("abcd", "kb/mango.md", timeout=10.0)
    assert status is not None, "上传后没有索引状态"
    assert status["ok"] is True, status
    assert status["status"] == "indexed", status

    entries = _entries(runtime)
    assert entries, "上传后索引 entries.json 仍为空"
    assert any(
        "MANGOSTEEN-42" in (e.get("metadata", {}).get("text") or "")
        for e in entries
    ), entries

    on_disk = tmp_path / "storage" / "feclaw" / "agents" / "abcd" / "kb" / "mango.md"
    assert on_disk.is_file(), "上传文件没有真正落盘"


def test_put_file_md_triggers_index(runtime, local_storage, fake_embedding):
    from routers import feclaw_domain

    storage, _ = local_storage

    with patch.object(feclaw_domain, "s", lambda: storage):
        resp = asyncio.run(
            feclaw_domain.update_file(
                path="kb/note.md",
                body=feclaw_domain.FileUpdateRequest(
                    content="PUT 写入\nDURIAN-99\n第三行"
                ),
                req=None,
                agent_hash="abcd",
                _csrf=None,
            )
        )

    assert resp["status"] == "success", resp
    assert resp.get("index", {}).get("scheduled") is True, resp

    from services.vfs_indexer import wait_for_index

    status = wait_for_index("abcd", "kb/note.md", timeout=10.0)
    assert status is not None and status["ok"] is True, status
    assert _entries(runtime), "PUT 写入后 entries.json 仍为空"


def test_non_text_upload_does_not_schedule_index(runtime, local_storage):
    from routers import feclaw_domain

    storage, _ = local_storage
    with patch.object(feclaw_domain, "s", lambda: storage):
        resp = asyncio.run(
            feclaw_domain.upload_file_vfs(
                path="images/a.png",
                request=None,
                file=_FakeUpload(b"\x89PNG\r\n"),
                agent_hash="abcd",
                _csrf=None,
            )
        )
    assert resp["status"] == "success"
    assert "index" not in resp, "非文本文件不应触发向量索引"


# ────────────────────────────────────────────────────────────────────────
# P0-3：工具注册 / UI 工具组 / 执行侧明确报错
# ────────────────────────────────────────────────────────────────────────

def test_knowledge_tools_are_accepted_and_listed():
    from services.agent_init_service import AgentInitService
    from services.tool_registry import TOOL_REGISTRY

    svc = AgentInitService()
    ok, err = svc.validate_tools_config(
        {"enabled": ["knowledge_search", "knowledge_get"], "disabled": []}
    )
    assert ok is True, err

    assert "knowledge_search" in AgentInitService.AVAILABLE_TOOLS
    assert "knowledge_get" in AgentInitService.AVAILABLE_TOOLS
    assert "knowledge_search" in AgentInitService.DEFAULT_ENABLED_TOOLS
    assert "knowledge_get" in AgentInitService.DEFAULT_ENABLED_TOOLS
    # 工具本身在注册表里（执行侧 getattr 能命中，不是白名单空名）
    assert "knowledge_search" in TOOL_REGISTRY
    assert "knowledge_get" in TOOL_REGISTRY


def test_agent_config_ui_tool_groups_include_knowledge():
    from routers import agent_config_ui

    html = asyncio.run(agent_config_ui._render_agent_config_page(None, 1))
    assert "knowledge_search" in html
    assert "knowledge_get" in html
    assert "知识库" in html


def test_knowledge_search_reports_unconfigured_instead_of_empty(runtime, monkeypatch):
    """执行侧：没有 embedding key 时必须明确报「语义检索未配置」。"""
    from services.tools.knowledge_tools import KnowledgeToolsMixin

    class _Tools(KnowledgeToolsMixin):
        pass

    stub = object.__new__(_Tools)
    stub.agent_hash = "abcd"

    result = asyncio.run(
        stub.knowledge_search("氧化还原反应", source="agent")
    )
    assert "语义检索未配置" in result or "语义检索不可用" in result, result
    assert "未找到匹配结果" not in result, result


def test_knowledge_search_runs_with_fake_embedding(runtime, fake_embedding):
    """执行侧：有（假）embedding 时工具真的能检索到 Agent 私有知识库。"""
    from services.tools.knowledge_tools import KnowledgeToolsMixin
    from services.vector_search_service import VectorSearchService

    vs = VectorSearchService(agent_hash="abcd")
    asyncio.run(
        vs.index_batch(
            [{
                "key": "vfs::/kb/durian.md::c1",
                "text": "MANGOSTEEN-42 是榴莲编号",
                "metadata": {
                    "text": "MANGOSTEEN-42 是榴莲编号",
                    "file_path": "/kb/durian.md",
                },
            }],
            "idx-abcd-kb",
        )
    )

    class _Tools(KnowledgeToolsMixin):
        pass

    stub = object.__new__(_Tools)
    stub.agent_hash = "abcd"

    result = asyncio.run(
        stub.knowledge_search("MANGOSTEEN-42", source="agent")
    )
    text = str(result)
    assert "MANGOSTEEN-42" in text, text
    assert "1 条结果" in text or "条结果" in text, text


# ────────────────────────────────────────────────────────────────────────
# 额外：/api/user/search 不能把「不可用」伪装成「0 条结果」
# ────────────────────────────────────────────────────────────────────────

def test_user_search_reports_unconfigured_status(runtime, tmp_path, monkeypatch):
    from models.orm import Base, load_all_models
    from models.agent_profile import AgentProfile
    from routers.user import search_all

    load_all_models(strict=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'search.sqlite'}")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        db.add(AgentProfile(
            user_id=1, hash="abcd", totp_secret="SECRET", name="KB",
            status="initialized",
        ))
        db.commit()

        resp = asyncio.run(
            search_all(q="氧化还原", sources="vfs", limit=5, user_id=1, db=db)
        )
        payload = json.loads(resp.body)
    finally:
        db.close()
        engine.dispose()

    vfs = payload["results"]["vfs"]
    assert vfs["status"] == "unconfigured", payload
    assert vfs.get("message"), payload
    assert vfs["items"] == []


# ────────────────────────────────────────────────────────────────────────
# P0-4：本地模式下 .md 附件自动解析
# ────────────────────────────────────────────────────────────────────────

def test_local_mode_markdown_attachment_is_parsed(tmp_path, monkeypatch):
    from models.chat import ChatEvent, ChatEventType
    from models.orm import Base, ConversationSession, load_all_models
    from services import web_channel_service as wcs
    from services.web_channel_service import WebChannelService

    sid, uid, agent = "sess-p0-doc", 7, "abcd"
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'doc.sqlite'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    with Session() as s:
        s.add(ConversationSession(
            session_id=sid, user_id=uid, agent_hash=agent,
            messages="[]", topic="[web]", message_count=0,
        ))
        s.commit()

    # 本地存储：文件放在 LocalStorage 根下，与 VFS 的 abs_key 对齐
    monkeypatch.setattr(settings, "STORAGE_MODE", "local")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setattr(settings, "PUBLIC_STORAGE_ROOT", str(tmp_path / "public"))
    target = (
        tmp_path / "storage" / "feclaw" / "agents" / agent
        / "workspace" / "uploads" / "note.md"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("本地附件正文\nMARKER-LOCAL-77\n第三行", encoding="utf-8")

    captured = {}

    class _ModelProbe:
        def __init__(self, **_kwargs):
            self.context = SimpleNamespace(history=[])

        async def chat(self, input=None, **_kwargs):
            captured["text"] = input.text
            yield ChatEvent(type=ChatEventType.TEXT, content="DOC_OK")
            yield ChatEvent(
                type=ChatEventType.DONE, content="DOC_OK",
                metadata={"channel": "web", "outcome": "succeeded",
                          "history_persisted": True},
            )

    svc = WebChannelService.__new__(WebChannelService)
    svc.db = Session()
    svc.user_id = uid
    svc.channel = "web"
    svc._agent_hash = agent
    svc._agent = SimpleNamespace(hash=agent, user_id=uid, agent_mode="classic")
    svc._message_store_enabled = False
    svc._message_store_active = False
    svc._message_store = None
    svc._is_im_agent = lambda: False

    async def _drain():
        chunks = []
        async for chunk in svc.chat_stream(
            "总结这个文档", session_id=sid, channel="web",
            file_path="/workspace/uploads/note.md", file_name="note.md",
        ):
            chunks.append(chunk)
        return chunks

    try:
        with patch.object(wcs, "ChatService", _ModelProbe):
            chunks = asyncio.run(_drain())
    finally:
        svc.db.close()
        engine.dispose()

    text = captured.get("text") or ""
    assert "MARKER-LOCAL-77" in text, f"本地 .md 附件未被解析: {text!r}"
    assert "文档内容" in text
    assert "OCR 处理异常" not in "\n".join(chunks)
