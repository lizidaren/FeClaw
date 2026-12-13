"""P0-2 回归：图片发送假成功（图片从未进模型，done 仍 succeeded）。

根因：`_download_and_save_image_to_vfs` 图片落盘硬用 COS-only 的
`StorageService()`，COS 未配置直接 raise；异常被 catch 成 None，只把
「【图片上传失败】」文本拼进用户输入，模型从未看到图片，而终止 DONE 仍是
`succeeded` / `history_persisted=true`。

测试断言：
① COS 不可用时按既有 `create_file_storage()` 工厂回退 LocalStorage，图片真正落盘；
② 图片落 VFS 后，vision 模型请求必须携带 image block（不是「上传失败」文本）；
③ **强制失败时**终止 DONE 必须是 `outcome=failed` +
   `error_code=image_upload_failed` + `history_persisted=false`，且不写用户消息、
   不进模型（修复前会带着失败文本调模型并报 succeeded）。

真实浏览器 / 真实 LLM 视觉未验（见交接「未验证项」）。
"""

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from config import settings
from models.chat import ChatEvent, ChatEventType
from models.orm import Base, ConversationSession, load_all_models
from services import web_channel_service as wcs
from services.web_channel_service import WebChannelService

pytestmark = pytest.mark.unit

_SID = "sess-p0-image"
_UID = 7
_AGENT = "abcd"

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_IMAGE_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_1PX).decode("ascii")


# ─────────────────────────────────────────────────────────────────────────────
# 夹具：独立临时 SQLite（自建，不复用 tests/conftest.py::real_db）
# ─────────────────────────────────────────────────────────────────────────────

class _Env:
    def __init__(self, engine, SessionFactory):
        self.engine = engine
        self.SessionFactory = SessionFactory

    def authority_messages(self):
        with self.SessionFactory() as s:
            raw = s.execute(
                text("SELECT messages FROM conversation_sessions WHERE session_id=:sid"),
                {"sid": _SID},
            ).scalar()
        return json.loads(raw or "[]")


@pytest.fixture()
def env(tmp_path):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'p0-image.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionFactory() as s:
        s.add(ConversationSession(
            session_id=_SID, user_id=_UID, agent_hash=_AGENT,
            messages="[]", topic="[web]", message_count=0,
        ))
        s.commit()
    e = _Env(engine, SessionFactory)
    try:
        yield e
    finally:
        e.engine.dispose()


def _make_service(db):
    """真实 ``WebChannelService``（``__new__`` 跳过 ownership / flag 解析）。"""
    svc = WebChannelService.__new__(WebChannelService)
    svc.db = db
    svc.user_id = _UID
    svc.channel = "web"
    svc._agent_hash = _AGENT
    svc._agent = SimpleNamespace(hash=_AGENT, user_id=_UID, agent_mode="classic")
    svc._message_store_enabled = False
    svc._message_store_active = False
    svc._message_store = None
    svc._is_im_agent = lambda: False
    return svc


def _configure_local_storage(tmp_path, monkeypatch):
    """COS 未配置 + STORAGE_MODE=auto ⇒ 既有工厂必须回退 LocalStorage。"""
    monkeypatch.setattr(settings, "STORAGE_MODE", "auto")
    monkeypatch.setattr(settings, "TENCENT_COS_SECRET_ID", "")
    monkeypatch.setattr(settings, "TENCENT_COS_SECRET_KEY", "")
    monkeypatch.setattr(settings, "TENCENT_COS_BUCKET", "")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setattr(settings, "PUBLIC_STORAGE_ROOT", str(tmp_path / "public"))


# ─────────────────────────────────────────────────────────────────────────────
# SSE 解析 / 驱动
# ─────────────────────────────────────────────────────────────────────────────

def _parse_sse(chunks):
    out = []
    for chunk in chunks:
        etype, data = None, None
        for line in chunk.strip().split("\n"):
            if line.startswith("event: "):
                etype = line[7:]
            elif line.startswith("data: ") and data is None:
                data = json.loads(line[6:])
        if etype is not None and data is not None:
            out.append((etype, data))
    return out


def _events(parsed, name):
    return [d for (t, d) in parsed if t == name]


def async_drain(service, user_input, **kwargs):
    """驱动真实 chat_stream，返回解析后的 (event_type, data) 列表。"""
    async def _run():
        chunks = []
        async for chunk in service.chat_stream(user_input, **kwargs):
            chunks.append(chunk)
        return chunks

    return _parse_sse(asyncio.run(_run()))


# ─────────────────────────────────────────────────────────────────────────────
# ① LocalStorage 回退：真正落盘
# ─────────────────────────────────────────────────────────────────────────────

def test_image_saved_via_storage_factory_falls_back_to_local(tmp_path, monkeypatch):
    """COS 未配置 ⇒ 既有工厂回退 LocalStorage，图片必须真正落盘（修复前返回 None）。"""
    _configure_local_storage(tmp_path, monkeypatch)

    vfs_path, image_bytes = asyncio.run(
        wcs._download_and_save_image_to_vfs(_IMAGE_DATA_URL, _UID, agent_hash=_AGENT)
    )

    assert vfs_path, "COS 不可用必须回退 LocalStorage 落盘，不能返回 None"
    assert vfs_path.startswith("/workspace/images/")
    assert image_bytes == PNG_1PX

    on_disk = (
        tmp_path / "storage" / "feclaw" / "agents" / _AGENT
        / vfs_path.lstrip("/")
    )
    assert on_disk.is_file(), f"图片未真正写入 LocalStorage: {on_disk}"
    assert on_disk.read_bytes() == PNG_1PX


# ─────────────────────────────────────────────────────────────────────────────
# ② 图片进模型：vision 请求必须带 image block
# ─────────────────────────────────────────────────────────────────────────────

def test_chat_stream_puts_image_block_into_model_request(env, tmp_path, monkeypatch):
    """图片落 VFS 后，vision 模型请求必须携带 image block（不是「上传失败」文本）。"""
    _configure_local_storage(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "services.model_registry.main_model_supports_vision", lambda: True
    )

    captured = {}

    class _ImageProbeModel:
        def __init__(self, **_kwargs):
            self.context = SimpleNamespace(history=[])
            self._history_loaded_from_session = False
            self.run_id = None

        async def chat(self, input=None, **_kwargs):
            captured["attachments"] = [
                (a.type, a.url, getattr(a, "image_data_url", None))
                for a in (input.attachments or [])
            ]
            captured["text"] = input.text
            yield ChatEvent(type=ChatEventType.TEXT, content="IMG_OK")
            yield ChatEvent(
                type=ChatEventType.DONE, content="IMG_OK",
                metadata={"channel": "web", "outcome": "succeeded",
                          "history_persisted": True},
            )

    with env.SessionFactory() as db:
        svc = _make_service(db)
        with patch.object(wcs, "ChatService", _ImageProbeModel):
            parsed = async_drain(
                svc, "这张图是什么", session_id=_SID, channel="web",
                image_url=_IMAGE_DATA_URL,
            )

    attachments = captured.get("attachments") or []
    assert attachments, "图片已成为本轮附件，必须进入模型请求"
    a_type, a_url, a_data_url = attachments[0]
    assert a_type == "image"
    assert a_url.startswith("/workspace/images/")
    assert a_data_url and a_data_url.startswith("data:image/png;base64,"), (
        "vision 模型请求必须携带图片 image block，实际="
        f"{a_data_url!r}"
    )
    assert "【图片上传失败】" not in (captured.get("text") or "")

    on_disk = (
        tmp_path / "storage" / "feclaw" / "agents" / _AGENT / a_url.lstrip("/")
    )
    assert on_disk.is_file(), "图片必须真正落盘（VFS）"

    dones = _events(parsed, "done")
    assert len(dones) == 1 and dones[0]["outcome"] == "succeeded"

    messages = env.authority_messages()
    user_msgs = [m for m in messages if m["role"] == "user"]
    assert user_msgs and user_msgs[0]["images"][0]["url"] == a_url


# ─────────────────────────────────────────────────────────────────────────────
# ③ 最终失败：failed DONE + 不写用户消息 + 不进模型
# ─────────────────────────────────────────────────────────────────────────────

def test_image_upload_failure_terminates_with_failed_done(env, monkeypatch):
    """图片最终失败 ⇒ done 必须 failed + image_upload_failed + history_persisted=false。"""
    async def _always_fail(image_url, user_id, agent_hash=None):
        return None, None

    monkeypatch.setattr(wcs, "_download_and_save_image_to_vfs", _always_fail)

    model_calls = []

    class _ModelProbe:
        def __init__(self, **_kwargs):
            model_calls.append("constructed")
            self.context = SimpleNamespace(history=[])

        async def chat(self, input=None, **_kwargs):
            model_calls.append("chat")
            yield ChatEvent(type=ChatEventType.TEXT, content="fallback")

    with env.SessionFactory() as db:
        svc = _make_service(db)
        with patch.object(wcs, "ChatService", _ModelProbe):
            parsed = async_drain(
                svc, "看图", session_id=_SID, channel="web",
                image_url=_IMAGE_DATA_URL,
            )

    assert "chat" not in model_calls, "图片失败后不得带着失败文本假装成功去调模型"
    assert _events(parsed, "token") == []

    errors = _events(parsed, "error")
    assert errors, "图片失败必须显式告诉客户端"
    assert errors[0].get("error_code") == "image_upload_failed"

    dones = _events(parsed, "done")
    assert len(dones) == 1, "每次流恰好一个终止 DONE"
    done = dones[0]
    assert done["outcome"] == "failed", "图片失败不得报 succeeded"
    assert done["error_code"] == "image_upload_failed"
    assert done["history_persisted"] is False
    assert env.authority_messages() == [], "失败请求不得写入半截用户消息"
