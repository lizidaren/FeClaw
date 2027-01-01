"""多附件（一条消息多图 + 多文件）契约测试。

覆盖：
1. ChatRequest 接受 images / files；legacy 字段仍可用；两者混用合并去重；
   超 8 个 → 400；images > 4 / files > 6 拒绝。
2. 归一化 helper 的顺序与去重。
3. ChatService._build_messages 多图 → 多模态 content（N 个 image_url block + 1 text）；
   单图 / 无图行为不变；_inject_corrections 不因多模态 list 崩/错注入。
4. 前端模板契约（多附件数组字段、multiple、不再有「一次只能附带一个文件」）。
5. WebChannelService 多图时 chat_attachments 构造（每张图一个 Attachment）。
"""

from __future__ import annotations

import asyncio
import base64
import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from services.attachment_limits import (
    MAX_ATTACHMENTS_TOTAL,
    MAX_FILES,
    MAX_IMAGES,
    AttachmentLimitError,
    normalize_attachments,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "templates", "agent_chat.html")


def _chat_request(**kw):
    from routers.feclaw_chat import ChatRequest

    base = dict(content="hi", channel="web", agent_hash="abcd")
    base.update(kw)
    return ChatRequest(**base)


# ======================================================================
# 1. ChatRequest + 归一化 / 400
# ======================================================================

class TestChatRequestAttachments:
    def test_accepts_images_and_files(self):
        from routers.feclaw_chat import FileAttachment

        req = _chat_request(
            images=["data:image/png;base64,AA", "workspace/images/b.png"],
            files=[FileAttachment(path="uploads/a.pdf", name="a.pdf"),
                   FileAttachment(path="uploads/b.txt")],
        )
        assert req.images == ["data:image/png;base64,AA", "workspace/images/b.png"]
        assert req.files[0].path == "uploads/a.pdf"
        assert req.files[0].name == "a.pdf"

    def test_legacy_fields_still_work(self):
        req = _chat_request(
            image_url="data:image/png;base64,LEGACY",
            file_path="uploads/old.zip",
            file_name="old.zip",
        )
        from routers.feclaw_chat import normalize_chat_request_attachments

        images, files = normalize_chat_request_attachments(req)
        assert images == ["data:image/png;base64,LEGACY"]
        assert files == [{"path": "uploads/old.zip", "name": "old.zip"}]

    def test_mixed_legacy_and_new_merged_and_deduped(self):
        from routers.feclaw_chat import FileAttachment, normalize_chat_request_attachments

        req = _chat_request(
            image_url="img-a",
            images=["img-a", "img-b", "img-b"],
            file_path="up/one.txt",
            file_name="one.txt",
            files=[
                FileAttachment(path="up/one.txt", name="重名.txt"),
                FileAttachment(path="up/two.md", name="two.md"),
                FileAttachment(path="up/two.md", name="dup.md"),
            ],
        )
        images, files = normalize_chat_request_attachments(req)
        assert images == ["img-a", "img-b"]
        assert files == [
            {"path": "up/one.txt", "name": "one.txt"},
            {"path": "up/two.md", "name": "two.md"},
        ]

    def test_over_total_limit_returns_400(self):
        from routers.feclaw_chat import FileAttachment, normalize_chat_request_attachments

        req = _chat_request(
            images=[f"img-{i}" for i in range(MAX_IMAGES)],
            files=[FileAttachment(path=f"f-{i}") for i in range(MAX_ATTACHMENTS_TOTAL - MAX_IMAGES + 1)],
        )
        assert len(req.images) + len(req.files) == MAX_ATTACHMENTS_TOTAL + 1
        with pytest.raises(HTTPException) as exc:
            normalize_chat_request_attachments(req)
        assert exc.value.status_code == 400
        assert "8" in exc.value.detail

    def test_too_many_images_rejected(self):
        from routers.feclaw_chat import normalize_chat_request_attachments

        req = _chat_request(images=[f"img-{i}" for i in range(MAX_IMAGES + 1)])
        with pytest.raises(HTTPException) as exc:
            normalize_chat_request_attachments(req)
        assert exc.value.status_code == 400
        assert "图片" in exc.value.detail

    def test_too_many_files_rejected(self):
        from routers.feclaw_chat import FileAttachment, normalize_chat_request_attachments

        req = _chat_request(files=[FileAttachment(path=f"f-{i}") for i in range(MAX_FILES + 1)])
        with pytest.raises(HTTPException) as exc:
            normalize_chat_request_attachments(req)
        assert exc.value.status_code == 400
        assert "文件" in exc.value.detail

    def test_helper_raises_limit_error_with_chinese_message(self):
        with pytest.raises(AttachmentLimitError) as exc:
            normalize_attachments(images=[f"i{i}" for i in range(MAX_IMAGES + 1)])
        assert "图片" in str(exc.value)
        with pytest.raises(AttachmentLimitError) as exc2:
            normalize_attachments(images=[f"i{i}" for i in range(MAX_IMAGES)],
                                  files=[f"p{i}" for i in range(MAX_FILES)])
        assert "8" in str(exc2.value)


# ======================================================================
# 2. 归一化 helper 顺序与去重
# ======================================================================

class TestNormalizeHelper:
    def test_legacy_first_then_new_preserve_order_and_dedupe(self):
        images, files = normalize_attachments(
            image_url="first.png",
            images=["second.png", "first.png", "third.png", "second.png"],
            file_path="/up/a.pdf",
            file_name="orig.pdf",
            files=[
                {"path": "/up/a.pdf", "name": "ignored.pdf"},
                {"path": "/up/b.pdf", "name": None},
                "/up/c.pdf",
            ],
        )
        assert images == ["first.png", "second.png", "third.png"]
        assert files == [
            {"path": "/up/a.pdf", "name": "orig.pdf"},
            {"path": "/up/b.pdf", "name": "b.pdf"},
            {"path": "/up/c.pdf", "name": "c.pdf"},
        ]

    def test_empty_items_are_skipped(self):
        images, files = normalize_attachments(
            image_url="", images=["", "  ", "ok.png"], file_path="", files=[{"path": ""}],
        )
        assert images == ["ok.png"]
        assert files == []

    def test_total_limit_takes_priority_over_category_limits(self):
        # 5 张图 + 4 个文件 = 9（图片先超 4，但总数超限优先报总数文案）
        with pytest.raises(AttachmentLimitError) as exc:
            normalize_attachments(
                images=[f"i{i}" for i in range(5)],
                files=[{"path": f"f{i}"} for i in range(4)],
            )
        assert "8" in str(exc.value)
        assert "最多附带 8 个附件" in str(exc.value)


# ======================================================================
# 3. ChatService._build_messages 多图
# ======================================================================

def _make_chat_service():
    from services.chat_service import ChatService

    svc = object.__new__(ChatService)
    svc.agent_hash = "test"
    svc._pending_correction = None

    class _Ctx:
        history = []

    svc.context = _Ctx()
    return svc


class TestBuildMessagesMultiImage:
    def test_multi_images_produce_n_image_blocks_plus_one_text(self):
        svc = _make_chat_service()
        urls = ["data:image/png;base64,AA", "data:image/png;base64,BB", "https://x/y.png"]
        messages = svc._build_messages("sys", "三张图", image_urls=urls)
        last = messages[-1]
        assert last["role"] == "user"
        assert isinstance(last["content"], list)
        assert last["content"][0] == {"type": "text", "text": "三张图"}
        img_blocks = [b for b in last["content"] if b.get("type") == "image_url"]
        assert len(img_blocks) == 3
        assert [b["image_url"]["url"] for b in img_blocks] == urls
        assert len(last["content"]) == 4

    def test_single_image_legacy_argument_still_works(self):
        svc = _make_chat_service()
        messages = svc._build_messages("sys", "一张图", "data:image/png;base64,AA")
        last = messages[-1]
        assert [b.get("type") for b in last["content"]] == ["text", "image_url"]
        assert last["content"][1]["image_url"]["url"] == "data:image/png;base64,AA"

    def test_no_image_stays_plain_string(self):
        svc = _make_chat_service()
        messages = svc._build_messages("sys", "普通文本")
        assert messages[-1] == {"role": "user", "content": "普通文本"}
        svc2 = _make_chat_service()
        messages2 = svc2._build_messages("sys", "普通文本", image_urls=[])
        assert messages2[-1] == {"role": "user", "content": "普通文本"}

    def test_inject_corrections_handles_multimodal_without_touching_older_user(self):
        svc = _make_chat_service()
        svc._pending_correction = {"topic": "几何题", "short_desc": "用勾股定理", "consumed": False}
        messages = [
            {"role": "user", "content": "之前的几何题问题"},
            {"role": "assistant", "content": "答"},
            {"role": "user", "content": [
                {"type": "text", "text": "这张几何题图怎么解"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
            ]},
        ]
        out = svc._inject_corrections(messages)
        assert out[0]["content"] == "之前的几何题问题", "不能改到更早的历史 user 消息"
        text_block = out[2]["content"][0]
        assert "内部提醒" in text_block["text"]
        assert out[2]["content"][1]["type"] == "image_url"
        assert svc._pending_correction["consumed"] is True


# ======================================================================
# 4. 前端模板契约
# ======================================================================

class TestTemplateMultiAttachmentContract:
    def _text(self):
        with open(TEMPLATE, encoding="utf-8") as fh:
            return fh.read()

    def test_template_has_multi_attachment_arrays_and_multiple_input(self):
        text = self._text()
        assert "pendingAttachments" in text
        assert "images:" in text and "files:" in text
        assert "function buildChatPayload(content)" in text
        assert "function waitForPendingUploads()" in text
        assert "multiple" in text
        assert 'id="imageInput"' in text

    def test_single_file_only_hint_is_gone(self):
        text = self._text()
        assert "一次只能附带一个文件" not in text

    def test_send_paths_use_new_fields_not_legacy_single_fields(self):
        text = self._text()
        # frontend 请求体（WS / durable）不再拼旧单槽字段
        assert "image_url: imageData" not in text
        assert "file_path: fileDataPath" not in text
        # durable 模块构造请求体也不再输出 image_url/file_path/file_name
        module = open(os.path.join(ROOT, "static", "js", "chat-durable-run.js"), encoding="utf-8").read()
        assert "image_url: turn.image_url" not in module
        assert "images: _normalizeTurnImages(turn)" in module
        assert "files: _normalizeTurnFiles(turn)" in module


# ======================================================================
# 5. WebChannelService 多图 chat_attachments 构造
# ======================================================================

def test_web_channel_builds_multiple_chat_attachments(monkeypatch):
    from services.web_channel_service import WebChannelService
    from services import web_channel_service as wcs

    async def _fake_download(image_url, user_id, agent_hash=None):
        if "one" in image_url:
            return "/workspace/images/one.png", b"ONE"
        return "/workspace/images/two.png", b"TWO"

    monkeypatch.setattr(wcs, "_download_and_save_image_to_vfs", _fake_download)
    monkeypatch.setattr(
        "services.model_registry.main_model_supports_vision", lambda: True
    )
    monkeypatch.setattr(
        "services.image_describer._detect_image_format", lambda _b: "png"
    )

    captured = {}

    class _FakeChat:
        def __init__(self, **kw):
            self.context = SimpleNamespace(history=[])
            self._history_loaded_from_session = False

        async def chat(self, input=None, **kw):
            captured["attachments"] = [
                (a.type, a.url, a.image_data_url) for a in (input.attachments or [])
            ]
            if False:
                yield None

    monkeypatch.setattr(wcs, "ChatService", _FakeChat)

    svc = WebChannelService.__new__(WebChannelService)
    svc.user_id = 1
    svc._agent_hash = "abcd"
    svc._agent = SimpleNamespace(hash="abcd", agent_mode="classic")
    svc.channel = "web"
    svc._message_store_enabled = False
    svc._message_store_active = False

    class _Session:
        messages = "[]"
        session_id = "s1"

    svc.get_or_create_session = lambda *a, **k: _Session()
    svc._refresh_session_snapshot = lambda *a, **k: None
    svc._is_im_agent = lambda: False
    persisted = {}

    def _add_message(session, role, content, **kw):
        persisted.setdefault(role, []).append(kw)

    svc.add_message = _add_message
    svc._parse_messages = lambda *a, **k: []

    async def _drive():
        out = []
        async for ev in svc.chat_stream(
            user_input="看图", channel="web",
            images=["data:image/png;base64,one", "data:image/png;base64,two"],
            files=[{"path": "uploads/a.md", "name": "a.md"},
                   {"path": "uploads/b.md", "name": "b.md"}],
        ):
            out.append(ev)
        return out

    asyncio.run(_drive())
    attachments = captured.get("attachments") or []
    assert len(attachments) == 2
    assert [a[1] for a in attachments] == ["/workspace/images/one.png", "/workspace/images/two.png"]
    assert all(a[2] and a[2].startswith("data:image/png;base64,") for a in attachments)
    assert attachments[0][2] != attachments[1][2], "每张图各自一份 data URL"
    user_persisted = (persisted.get("user") or [{}])[0]
    assert user_persisted.get("images") == [
        {"url": "/workspace/images/one.png"},
        {"url": "/workspace/images/two.png"},
    ]
    assert user_persisted.get("files") == [
        {"path": "uploads/a.md", "name": "a.md"},
        {"path": "uploads/b.md", "name": "b.md"},
    ]
