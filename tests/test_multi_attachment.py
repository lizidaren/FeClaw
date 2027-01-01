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
            file_path="workspace/uploads/one.txt",
            file_name="one.txt",
            files=[
                FileAttachment(path="workspace/uploads/one.txt", name="重名.txt"),
                FileAttachment(path="workspace/uploads/two.md", name="two.md"),
                FileAttachment(path="workspace/uploads/two.md", name="dup.md"),
            ],
        )
        images, files = normalize_chat_request_attachments(req)
        assert images == ["img-a", "img-b"]
        assert files == [
            {"path": "workspace/uploads/one.txt", "name": "one.txt"},
            {"path": "workspace/uploads/two.md", "name": "two.md"},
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
            file_path="/workspace/uploads/a.pdf",
            file_name="orig.pdf",
            files=[
                {"path": "/workspace/uploads/a.pdf", "name": "ignored.pdf"},
                {"path": "/workspace/uploads/b.pdf", "name": None},
                "/workspace/uploads/c.pdf",
            ],
        )
        assert images == ["first.png", "second.png", "third.png"]
        assert files == [
            {"path": "/workspace/uploads/a.pdf", "name": "orig.pdf"},
            {"path": "/workspace/uploads/b.pdf", "name": "b.pdf"},
            {"path": "/workspace/uploads/c.pdf", "name": "c.pdf"},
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
        # durable 模块对新形状 turn 输出 images/files；旧形状 turn 才回落旧字段
        module = open(os.path.join(ROOT, "static", "js", "chat-durable-run.js"), encoding="utf-8").read()
        assert "payload.images = _normalizeTurnImages(turn)" in module
        assert "payload.files = _normalizeTurnFiles(turn)" in module
        assert "hasMultiShape" in module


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


# ======================================================================
# 6. B6：文件路径校验与文件名清洗
# ======================================================================

class TestAttachmentPathValidation:
    @pytest.mark.parametrize("bad", [
        "workspace/../otherhash/workspace/secret.md",
        "workspace\\uploads\\a.pdf",
        "workspace/uploads/a\nb.md",
        "workspace/uploads/a\x00b.md",
        "/etc/passwd",
        "up/a.pdf",
        "../workspace/uploads/x.md",
        "workspace/./a.md",
    ])
    def test_bad_paths_rejected(self, bad):
        with pytest.raises(AttachmentLimitError):
            normalize_attachments(files=[{"path": bad, "name": "x"}])

    @pytest.mark.parametrize("good", [
        "workspace/uploads/a.pdf",
        "/workspace/uploads/a.pdf",
        "uploads/legacy.zip",
        "workspace/images/a.png",
    ])
    def test_good_paths_accepted(self, good):
        images, files = normalize_attachments(files=[{"path": good}])
        assert files[0]["path"] == good

    def test_name_is_basename_and_control_chars_stripped(self):
        _, files = normalize_attachments(files=[
            {"path": "workspace/uploads/a.txt", "name": "../evil/new\nline\x00.txt"},
            {"path": "workspace/uploads/b.pdf", "name": "dir\\sub\\b.pdf"},
            {"path": "workspace/uploads/c.md", "name": "\n\t"},
        ])
        assert files[0]["name"] == "newline.txt"
        assert files[1]["name"] == "b.pdf"
        assert files[2]["name"] == "c.md"


# ======================================================================
# 7. B8：上限边界 / 指纹
# ======================================================================

class TestAttachmentLimitsBoundary:
    def test_exact_limits_pass(self):
        images, files = normalize_attachments(
            images=[f"img-{i}" for i in range(MAX_IMAGES)],
            files=[{"path": f"workspace/uploads/f-{i}.txt"} for i in range(4)],
        )
        assert len(images) == MAX_IMAGES and len(files) == 4
        assert len(images) + len(files) == MAX_ATTACHMENTS_TOTAL
        images2, files2 = normalize_attachments(
            files=[{"path": f"workspace/uploads/f-{i}.txt"} for i in range(MAX_FILES)],
        )
        assert len(images2) == 0 and len(files2) == MAX_FILES

    def test_one_over_limits_rejected(self):
        with pytest.raises(AttachmentLimitError):
            normalize_attachments(images=[f"img-{i}" for i in range(MAX_IMAGES + 1)])
        with pytest.raises(AttachmentLimitError):
            normalize_attachments(
                files=[{"path": f"workspace/uploads/f-{i}.txt"} for i in range(MAX_FILES + 1)],
            )
        with pytest.raises(AttachmentLimitError):
            normalize_attachments(
                images=[f"img-{i}" for i in range(MAX_IMAGES)],
                files=[{"path": f"workspace/uploads/f-{i}.txt"} for i in range(5)],
            )


class TestRequestFingerprintAttachments:
    def test_no_attachments_payload_shape_unchanged(self):
        from routers.feclaw_chat import request_fingerprint_payload

        req = _chat_request(content="hi")
        payload = request_fingerprint_payload(req)
        assert "images_sha256" not in payload
        assert "files" not in payload
        assert payload["image_sha256"] is None

    def test_same_id_different_attachments_fingerprint_differs(self):
        from routers.feclaw_chat import FileAttachment, request_fingerprint_payload

        a = request_fingerprint_payload(_chat_request(
            content="hi",
            files=[FileAttachment(path="workspace/uploads/a.md", name="a.md")],
        ))
        b = request_fingerprint_payload(_chat_request(
            content="hi",
            files=[FileAttachment(path="workspace/uploads/b.md", name="b.md")],
        ))
        assert a["files"] != b["files"]
        assert "images_sha256" not in a
        c = request_fingerprint_payload(_chat_request(
            content="hi",
            files=[FileAttachment(path="workspace/uploads/a.md", name="a.md")],
        ))
        assert a == c


class TestImDurableAttachmentsDigest:
    def _service(self):
        from services.web_channel_service import WebChannelService

        svc = WebChannelService.__new__(WebChannelService)
        svc.user_id = 1
        svc._agent_hash = "abcd"
        svc._agent = SimpleNamespace(hash="abcd", agent_mode="classic")
        svc.channel = "web"
        return svc

    def test_digest_only_appended_when_attachments_present(self, monkeypatch):
        monkeypatch.setenv("FECLAW_IM_DURABLE_ACCEPT", "1")
        captured = []

        class _FakeStore:
            def __init__(self, *a, **kw):
                pass

            def accept_run(self, **kw):
                captured.append(kw["request_payload"])
                return SimpleNamespace(
                    run_id=f"run-{len(captured)}", created=True, state="queued",
                    client_request_id=kw["client_request_id"],
                )

        monkeypatch.setattr("services.execution_store.ExecutionStore", _FakeStore)
        svc = self._service()

        svc._im_durable_accept(
            channel="web", session_id="s1", client_request_id="cid-0",
            user_input="hi",
        )
        assert "attachments_digest" not in captured[0], "无附件时旧 payload 形状不变"

        svc._im_durable_accept(
            channel="web", session_id="s1", client_request_id="cid-1",
            user_input="hi",
            files=[{"path": "workspace/uploads/a.md", "name": "a.md"}],
        )
        svc._im_durable_accept(
            channel="web", session_id="s1", client_request_id="cid-2",
            user_input="hi",
            files=[{"path": "workspace/uploads/b.md", "name": "b.md"}],
        )
        assert "attachments_digest" in captured[1]
        assert captured[1]["attachments_digest"] != captured[2]["attachments_digest"]


# ======================================================================
# 8. B7：JS 旧形状 turn → 旧 payload 形状；begin() 新旧入参兼容
# ======================================================================

def _run_node(script: str):
    import subprocess

    return subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "DURABLE_JS": os.path.join(ROOT, "static", "js", "chat-durable-run.js")},
    )


def test_js_legacy_turn_keeps_legacy_payload_shape():
    script = r"""
const assert = require('assert');
const R = require(process.env.DURABLE_JS);
// 旧形状 turn（部署前留在 storage 里，无 images/files 属性）
const oldTurn = {
  v: 1, client_request_id: 'web-abcd-1-2', agent_hash: 'abcd',
  session_id: 's1', content: 'hi',
  image_url: 'workspace/images/a.png',
  file_path: 'workspace/uploads/b.pdf', file_name: 'b.pdf',
  transport: 'sse', created_at: 1
};
const pOld = R.buildRequestPayload(oldTurn, 'abcd');
assert.strictEqual(pOld.image_url, 'workspace/images/a.png');
assert.strictEqual(pOld.file_path, 'workspace/uploads/b.pdf');
assert.strictEqual(pOld.file_name, 'b.pdf');
assert(!('images' in pOld) && !('files' in pOld));

// 新形状 turn（begin）→ 新字段
const t = R.begin({
  agentHash: 'abcd', content: 'hi',
  images: ['workspace/images/a.png'],
  files: [{ path: 'workspace/uploads/b.pdf', name: 'b.pdf' }],
  model: 'deepseek-flash', reasoningEffort: 'max', regenerate: true
}, 1000);
const pNew = R.buildRequestPayload(t, 'abcd');
assert.deepStrictEqual(pNew.images, ['workspace/images/a.png']);
assert.strictEqual(pNew.files[0].path, 'workspace/uploads/b.pdf');
assert(!('image_url' in pNew) && !('file_path' in pNew));
assert.strictEqual(pNew.model, 'deepseek-flash');
assert.strictEqual(pNew.reasoning_effort, 'max');
assert.strictEqual(pNew.regenerate, true);

// begin() 兼容旧单槽入参
const t2 = R.begin({
  agentHash: 'abcd', content: 'x',
  imageUrl: 'workspace/images/z.png',
  filePath: 'workspace/uploads/z.md', fileName: 'z.md'
}, 1001);
assert.deepStrictEqual(t2.images, ['workspace/images/z.png']);
assert.strictEqual(t2.files[0].path, 'workspace/uploads/z.md');
assert.strictEqual(t2.files[0].name, 'z.md');
console.log('OK');
"""
    res = _run_node(script)
    assert res.returncode == 0, res.stderr
    assert "OK" in res.stdout


# ======================================================================
# 9. 模板：workspace 路径 / 自动提示语隐藏 / 死代码清理
# ======================================================================

class TestTemplateMergeContract:
    def _text(self):
        with open(TEMPLATE, encoding="utf-8") as fh:
            return fh.read()

    def test_upload_paths_use_workspace_prefix(self):
        text = self._text()
        assert "candidate = 'workspace/uploads/' + base + '_' + rand + ext;" in text
        assert "const targetPath = path || ('workspace/uploads/' + file.name);" in text

    def test_auto_prompt_hiding_supports_multi_files(self):
        text = self._text()
        assert "function _autoFilePromptText(fileNames)" in text
        assert "function _isAutoFilePromptContent(content, fileNames)" in text
        assert "请查看并处理这些文件：" in text
        assert "请查看并处理这个文件：" in text

    def test_main_single_slot_dead_code_removed(self):
        text = self._text()
        assert "_applySelectedFile" not in text
        assert "clearSelectedImage" not in text
        assert 'id="imagePreview"' not in text
        assert 'id="filePreviewName"' not in text
        assert ".image-preview-wrapper" not in text


# ======================================================================
# 10. `_chat_stream_turn` 多文件前缀组装 + VfsIndexer 参数名（B5）
# ======================================================================

def test_web_channel_multi_file_prefix_assembly_and_indexer_kwarg(monkeypatch):
    from services.web_channel_service import WebChannelService
    from services import web_channel_service as wcs

    class _FakeStorage:
        def get_file_content(self, key):
            return ("# " + key.rsplit("/", 1)[-1]).encode("utf-8")

    monkeypatch.setattr(wcs, "_create_attachment_storage", lambda: _FakeStorage())
    monkeypatch.setattr(
        "services.tools.universal_parser._extract_text",
        lambda path, max_chars=5000: open(path, encoding="utf-8").read()[:max_chars],
    )
    monkeypatch.setattr(wcs, "is_web_show_tool_calls_enabled", lambda _h: False)

    indexer_kwargs = []

    class _FakeIndexer:
        def __init__(self, **kw):
            indexer_kwargs.append(kw)

        async def run(self):
            return None

    monkeypatch.setattr("services.vfs_indexer.VfsIndexer", _FakeIndexer)

    captured = {}

    class _FakeChat:
        def __init__(self, **kw):
            self.context = SimpleNamespace(history=[])
            self._history_loaded_from_session = False

        async def chat(self, input=None, **kw):
            captured["text"] = input.text
            await asyncio.sleep(0)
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
        persisted.setdefault(role, []).append({"content": content, **kw})

    svc.add_message = _add_message
    svc._parse_messages = lambda *a, **k: []

    async def _drive():
        out = []
        async for ev in svc.chat_stream(
            user_input="处理这两个文件", channel="web",
            files=[
                {"path": "workspace/uploads/a.md", "name": "a.md"},
                {"path": "workspace/uploads/b.md", "name": "b.md"},
            ],
        ):
            out.append(ev)
        return out

    asyncio.run(_drive())
    text = captured.get("text") or ""
    for name in ("a.md", "b.md"):
        assert f"【用户上传文件（{name}）】" in text
        assert f"文件路径: /workspace/uploads/{name}" in text
        assert f"文档内容:\n# {name}" in text
    assert sorted(kw.get("file_path") for kw in indexer_kwargs) == [
        "workspace/uploads/a.md", "workspace/uploads/b.md",
    ]
    assert all("_fpath" not in kw for kw in indexer_kwargs)
    user_msgs = persisted.get("user") or []
    assert user_msgs and len(user_msgs[0].get("files")) == 2
