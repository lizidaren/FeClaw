"""COS 直连（预签名 URL）回归：下载 302 + 上传 finalize + 图片 VFS 路径复用。

覆盖：
1. ``GET /api/file/raw``：COS 类后端返回 302 到预签名 GET 且不调用
   ``get_file_content``；local 后端保持 200 原字节；主动 MIME 仍强制下载；
   未登录 401；签名失败/返回原 URL 时回退流式返回。
2. ``POST /api/file/finalize-upload``：存在性校验 + 路径守卫 + 鉴权。
3. ``_download_and_save_image_to_vfs``：传入 ``workspace/images/...`` VFS 路径
   时直接读回字节，不重传、不去重；含 ``..`` 拒绝。
4. ``templates/agent_chat.html`` 静态契约：直传流程与回退路径存在。
"""

from __future__ import annotations

import asyncio
import os

import pytest
from fastapi.testclient import TestClient

from config import settings
from main import app

import routers.feclaw_domain as domain
from services import web_channel_service as wcs

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def _open_registration(monkeypatch):
    monkeypatch.setattr(settings, "OAUTH_ENABLED", False)
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "open")
    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "")
    # 本地 .env 可能配置了生产域名（cookie domain 跨域，TestClient 无法回传）
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")


@pytest.fixture(autouse=True)
def _reset_limiters():
    from services import rate_limiter as rl

    for limiter in (rl.login_limiter, rl.login_ip_limiter, rl.register_limiter):
        limiter.clear()
    yield


def _register_and_login(client: TestClient, username: str) -> None:
    r = client.post("/api/user/register", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    r = client.post("/api/user/login", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    csrf = (r.json() or {}).get("csrf_token") or client.cookies.get("feclaw_csrf")
    if csrf:
        client.headers["X-CSRF-Token"] = csrf


def _create_agent(client: TestClient, name: str) -> dict:
    r = client.post("/api/console/agents", json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["agent"]


def _local_backend(tmp_path):
    from services.local_storage import LocalStorage

    return LocalStorage(
        root_dir=str(tmp_path / "cos-direct-storage"),
        public_root=str(tmp_path / "cos-direct-public"),
    )


class _FakeCosStorage:
    """伪 COS 后端：具备预签名能力；get_file_content 计数以断言未被调用。"""

    def __init__(self, *, sign_fails_to_public=False):
        self.get_file_content_calls = 0
        self.sign_calls = []
        self.sign_fails_to_public = sign_fails_to_public
        self.objects = {}

    def get_object_public_url(self, key: str) -> str:
        return f"https://fake-bucket.cos.example.com/{key}"

    def generate_presigned_get_url(self, url: str, expired: int = 86400, params=None) -> str:
        self.sign_calls.append((url, expired, dict(params or {})))
        if self.sign_fails_to_public:
            return url
        from urllib.parse import urlencode
        extra = ("&" + urlencode(params)) if params else ""
        return url + f"?q-signature=fake&expired={expired}" + extra

    def get_file_content(self, key: str):
        self.get_file_content_calls += 1
        return self.objects.get(key, b"cos-bytes")

    def file_exists(self, key: str):
        return {"exists": True} if key in self.objects else None


def _use_backend(monkeypatch, store) -> None:
    monkeypatch.setattr(domain, "s", lambda *args, **kwargs: store)


# ======================================================================
# 1. GET /api/file/raw
# ======================================================================

class TestRawFileCosDirect:
    def test_cos_backend_redirects_to_presigned_get(self, real_db, client, monkeypatch):
        _register_and_login(client, "cosraw0")
        agent = _create_agent(client, "cos-raw-agent")
        store = _FakeCosStorage()
        _use_backend(monkeypatch, store)

        resp = client.get(
            "/api/file/raw",
            params={"path": "workspace/photo.png", "agent_hash": agent["hash"]},
            follow_redirects=False,
        )
        assert resp.status_code == 302, resp.text
        loc = resp.headers["location"]
        assert "q-signature=fake" in loc
        assert f"feclaw/agents/{agent['hash']}/workspace/photo.png" in loc
        assert store.get_file_content_calls == 0, "COS 直连不得调用 get_file_content"
        assert store.sign_calls and store.sign_calls[0][1] == 3600

    def test_local_backend_still_streams_bytes(self, real_db, client, tmp_path, monkeypatch):
        _register_and_login(client, "cosraw1")
        agent = _create_agent(client, "cos-raw-local")
        store = _local_backend(tmp_path)
        store.put_object(f"feclaw/agents/{agent['hash']}/workspace/note.txt", b"local-bytes")
        _use_backend(monkeypatch, store)

        resp = client.get(
            "/api/file/raw",
            params={"path": "workspace/note.txt", "agent_hash": agent["hash"]},
            follow_redirects=False,
        )
        assert resp.status_code == 200, resp.text
        assert resp.content == b"local-bytes"

    def test_active_mime_redirects_with_forced_download_params_on_cos(self, real_db, client, monkeypatch):
        """主动内容也直连：attachment + octet-stream 签进预签名 URL 的 response-* 参数。"""
        _register_and_login(client, "cosraw2")
        agent = _create_agent(client, "cos-raw-html")
        store = _FakeCosStorage()
        _use_backend(monkeypatch, store)

        resp = client.get(
            "/api/file/raw",
            params={"path": "workspace/evil.html", "agent_hash": agent["hash"]},
            follow_redirects=False,
        )
        assert resp.status_code == 302, resp.text
        loc = resp.headers.get("location", "")
        assert "response-content-disposition=" in loc
        assert "attachment" in loc
        assert "response-content-type=application%2Foctet-stream" in loc
        assert store.get_file_content_calls == 0
        assert store.sign_calls and store.sign_calls[0][2].get("response-content-type") == "application/octet-stream"

    def test_active_mime_without_params_support_streams_attachment(self, real_db, client, monkeypatch):
        """预签名实现不支持 params 时主动内容必须退回流式 attachment，不能裸 302。"""
        _register_and_login(client, "cosraw2b")
        agent = _create_agent(client, "cos-raw-html-old")

        class _OldCos(_FakeCosStorage):
            def generate_presigned_get_url(self, url: str, expired: int = 86400) -> str:
                return url + "?q-signature=fake"

        store = _OldCos()
        _use_backend(monkeypatch, store)

        resp = client.get(
            "/api/file/raw",
            params={"path": "workspace/evil.html", "agent_hash": agent["hash"]},
            follow_redirects=False,
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("content-type", "").startswith("application/octet-stream")
        assert resp.headers.get("content-disposition", "").startswith("attachment")
        assert resp.headers.get("x-content-type-options") == "nosniff"

    def test_signed_url_failure_falls_back_to_stream(self, real_db, client, monkeypatch):
        _register_and_login(client, "cosraw3")
        agent = _create_agent(client, "cos-raw-fallback")
        store = _FakeCosStorage(sign_fails_to_public=True)
        _use_backend(monkeypatch, store)

        resp = client.get(
            "/api/file/raw",
            params={"path": "workspace/photo.png", "agent_hash": agent["hash"]},
            follow_redirects=False,
        )
        # 签名失败返回原 public_url ⇒ 不能当作签名 URL 302，回退流式返回
        assert resp.status_code == 200, resp.text
        assert resp.content == b"cos-bytes"
        assert store.get_file_content_calls == 1

    def test_raw_anonymous_is_401(self):
        anon = TestClient(app)
        resp = anon.get(
            "/api/file/raw",
            params={"path": "workspace/note.txt", "agent_hash": "abcd"},
            follow_redirects=False,
        )
        assert resp.status_code == 401


# ======================================================================
# 2. POST /api/file/finalize-upload
# ======================================================================

class TestFinalizeUpload:
    def test_finalize_existing_object_succeeds(self, real_db, client, tmp_path, monkeypatch):
        _register_and_login(client, "cosfin0")
        agent = _create_agent(client, "cos-fin-agent")
        store = _local_backend(tmp_path)
        full = f"feclaw/agents/{agent['hash']}/uploads/data.bin"
        store.put_object(full, b"payload")
        _use_backend(monkeypatch, store)

        resp = client.post(
            "/api/file/finalize-upload",
            json={"path": "uploads/data.bin"},
            params={"agent_hash": agent["hash"]},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["status"] == "success"
        assert data["path"] == "uploads/data.bin"

    def test_finalize_missing_object_is_404(self, real_db, client, tmp_path, monkeypatch):
        _register_and_login(client, "cosfin1")
        agent = _create_agent(client, "cos-fin-missing")
        _use_backend(monkeypatch, _local_backend(tmp_path))

        resp = client.post(
            "/api/file/finalize-upload",
            json={"path": "uploads/nope.bin"},
            params={"agent_hash": agent["hash"]},
        )
        assert resp.status_code == 404, resp.text

    @pytest.mark.parametrize(
        "bad_path,expected",
        [
            ("../escape.bin", 400),
            ("/abs/path.bin", 400),
            ("public/shared.bin", 403),
            ("config/note.bin", 403),
        ],
    )
    def test_finalize_rejects_unsafe_paths(
        self, real_db, client, tmp_path, monkeypatch, bad_path, expected
    ):
        _register_and_login(client, "cosfin2")
        agent = _create_agent(client, "cos-fin-guard")
        _use_backend(monkeypatch, _local_backend(tmp_path))

        resp = client.post(
            "/api/file/finalize-upload",
            json={"path": bad_path},
            params={"agent_hash": agent["hash"]},
        )
        assert resp.status_code == expected, resp.text

    def test_finalize_forbids_extra_fields(self, real_db, client, tmp_path, monkeypatch):
        _register_and_login(client, "cosfin3")
        agent = _create_agent(client, "cos-fin-extra")
        _use_backend(monkeypatch, _local_backend(tmp_path))

        resp = client.post(
            "/api/file/finalize-upload",
            json={"path": "uploads/a.bin", "extra": "x"},
            params={"agent_hash": agent["hash"]},
        )
        assert resp.status_code == 422, resp.text

    def test_finalize_anonymous_is_401(self):
        anon = TestClient(app)
        resp = anon.post("/api/file/finalize-upload", json={"path": "uploads/a.bin"})
        assert resp.status_code in (401, 403), resp.text


# ======================================================================
# 3. _download_and_save_image_to_vfs：VFS 路径直读
# ======================================================================

class TestImageVfsPathReuse:
    def _setup_local(self, tmp_path, monkeypatch):
        from services.local_storage import LocalStorage

        monkeypatch.setattr(settings, "LOCAL_STORAGE_ROOT", str(tmp_path / "img-storage"))
        monkeypatch.setattr(settings, "PUBLIC_STORAGE_ROOT", str(tmp_path / "img-public"))
        return LocalStorage(
            root_dir=str(tmp_path / "img-storage"),
            public_root=str(tmp_path / "img-public"),
        )

    @pytest.mark.parametrize("prefix", ["", "/"])
    def test_vfs_image_path_reads_bytes_without_reupload(
        self, tmp_path, monkeypatch, prefix
    ):
        store = self._setup_local(tmp_path, monkeypatch)
        payload = b"\x89PNG\r\n\x1a\n-direct"
        vfs_rel = "workspace/images/web_123_abcd.png"
        key = f"feclaw/agents/abcd/{vfs_rel}"
        store.put_object(key, payload)

        upload_calls = []
        orig_upload = store.upload_file

        def _spy_upload(*args, **kwargs):
            upload_calls.append((args, kwargs))
            return orig_upload(*args, **kwargs)

        monkeypatch.setattr(store, "upload_file", _spy_upload)
        monkeypatch.setattr(wcs, "_create_image_storage", lambda: store)

        class _BoomDedup:
            def __init__(self, *a, **k):
                raise AssertionError("VFS 路径直读不应做去重")

        monkeypatch.setattr(wcs, "VFSImageDeduplicationService", _BoomDedup)

        vfs_path, image_bytes = asyncio.run(
            wcs._download_and_save_image_to_vfs(
                prefix + vfs_rel, 7, agent_hash="abcd"
            )
        )
        assert vfs_path == "/" + vfs_rel
        assert image_bytes == payload
        assert upload_calls == []

    def test_vfs_image_path_with_traversal_is_rejected(self, tmp_path, monkeypatch):
        self._setup_local(tmp_path, monkeypatch)
        calls = []

        def _boom_storage():
            calls.append("storage")
            raise AssertionError("含 .. 的路径不应读取存储")

        monkeypatch.setattr(wcs, "_create_image_storage", _boom_storage)

        vfs_path, image_bytes = asyncio.run(
            wcs._download_and_save_image_to_vfs(
                "workspace/images/../secret.png", 7, agent_hash="abcd"
            )
        )
        assert vfs_path is None and image_bytes is None
        assert calls == []

    def test_vfs_image_path_missing_object_returns_none(self, tmp_path, monkeypatch):
        store = self._setup_local(tmp_path, monkeypatch)
        monkeypatch.setattr(wcs, "_create_image_storage", lambda: store)

        vfs_path, image_bytes = asyncio.run(
            wcs._download_and_save_image_to_vfs(
                "workspace/images/web_nope.png", 7, agent_hash="abcd"
            )
        )
        assert vfs_path is None and image_bytes is None


# ======================================================================
# 4. 前端模板静态契约
# ======================================================================

class TestChatPageCosDirectFrontend:
    def test_chat_page_has_direct_upload_flow(self):
        text = _read("templates/agent_chat.html")
        assert "/api/file/signed-url" in text
        assert "/api/file/finalize-upload" in text
        assert "/api/file/upload?path=" in text  # 回退路径仍在
        assert "function uploadFileToVFS" in text
        assert "function uploadFileToVFSMultipart" in text

    def test_chat_page_image_path_state_and_precedence(self):
        text = _read("templates/agent_chat.html")
        assert "let selectedImagePath" in text
        assert "let imageUploadPromise" in text
        assert "workspace/images/web_" in text
        assert "function uploadImageToVFS" in text
        # 发送时优先 VFS 路径
        assert "selectedImagePath || selectedImageBase64" in text
        # 发送前 await 上传
        assert "await imageUploadPromise" in text
        # 清除时重置路径与 Promise
        assert "selectedImagePath = null" in text
        assert "imageUploadPromise = null" in text
