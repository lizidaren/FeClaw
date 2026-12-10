"""S6 commit1：文件列表契约由服务端派生，前端只渲染。

背景（``notes/refactor/FRONTEND-CONTRACT.md`` §3.14 / §5.2 / §6-S6）：

* ``agent_files.html`` 过去用「``/api/file/sts-credential`` 是否 200」猜存储后端，
  401/403/500/网络抖动一律落到 ``local``，页面随即按本地路径读写 —— 真实后端
  可能是 COS，或两边都不通；
* 文件大小/时间在浏览器里各格式化一次（``formatSize`` / ``formatTime``），
  同一份数据在不同页面口径不同。

本文件锁定两件事：

1. ``GET /api/files`` **新增** ``storage_backend`` / ``capabilities``（响应级）
   与 ``size_text`` / ``created_at_text``（条目级），旧字段 ``size`` /
   ``updated_at`` 一律保留；``storage_backend`` 必须与**实际承接该请求的
  存储实例**一致（local / cos 两态各测一次）。
2. 前端模板不再探测 STS、不再本地格式化大小/时间，改为消费上述字段。

``/api/file/raw`` 的鉴权另有锁定：该端点由 ``get_authorized_agent_hash`` 统一
把关，浏览器侧只靠 HttpOnly cookie（``feclaw_jwt``），**不需要**额外请求头。
"""

from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient

from config import settings
from main import app

import routers.feclaw_domain as domain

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


# ======================================================================
# 存储后端替身：真实 LocalStorage / 真实 CosStorage（列表方法封网）
# ======================================================================

def _local_backend(tmp_path):
    """真实本地后端（临时目录，不碰仓库内 ./feclaw-storage）。"""
    from services.local_storage import LocalStorage

    return LocalStorage(
        root_dir=str(tmp_path / "s6-storage"),
        public_root=str(tmp_path / "s6-public"),
    )


def _cos_backend(monkeypatch):
    """真实 CosStorage 实例（伪造配置），但把 list_objects 封成空列表 —— 不发网络。

    契约测试只关心「后端身份 + 能力」，不验证 COS 读写（真实 COS 未验证，
    报告里明确列为未验证项）。
    """
    from services.storage_service import CosStorage

    monkeypatch.setattr(settings, "TENCENT_COS_SECRET_ID", "AKIDs6contract")
    monkeypatch.setattr(settings, "TENCENT_COS_SECRET_KEY", "s6-contract-secret")
    monkeypatch.setattr(settings, "TENCENT_COS_BUCKET", "s6-contract-1250000000")
    store = CosStorage()
    store.list_objects = lambda prefix, max_keys=1000: []  # type: ignore[method-assign]
    return store


def _use_backend(monkeypatch, store) -> None:
    """替换 ``routers.feclaw_domain.s`` 工厂：让端点拿到指定后端实例。"""
    monkeypatch.setattr(domain, "s", lambda *args, **kwargs: store)


# ======================================================================
# 1. /api/files：storage_backend / capabilities / size_text / created_at_text
# ======================================================================

class TestFileListContractAPI:
    def test_local_backend_is_reported_with_capabilities(self, real_db, client, tmp_path, monkeypatch):
        """本地后端：storage_backend=local，能力里没有直传/签名，但可服务端代理。"""
        _register_and_login(client, "s6local0")
        agent = _create_agent(client, "s6-local-agent")
        store = _local_backend(tmp_path)
        store.put_object(f"feclaw/agents/{agent['hash']}/workspace/note.txt", b"hello")
        _use_backend(monkeypatch, store)

        resp = client.get(
            "/api/files", params={"path": "workspace", "agent_hash": agent["hash"]}
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()

        assert data["storage_backend"] == "local"
        caps = data["capabilities"]
        assert caps["direct_upload"] is False
        assert caps["signed_url"] is False
        assert caps["server_proxy"] is True

        item = next(f for f in data["files"] if f["name"] == "note.txt")
        # 旧字段一律保留（不删旧契约）
        assert item["size"] == 5
        assert item["updated_at"]
        # 新增：服务端格式化
        assert item["size_text"] == "5 B"
        assert "+08:00" in item["created_at_text"]
        assert item["created_at_text"].endswith(")")

    def test_cos_backend_is_reported_with_capabilities(self, real_db, client, monkeypatch):
        """COS 后端：storage_backend=cos，能力里直传/签名都为真。"""
        _register_and_login(client, "s6cos0")
        agent = _create_agent(client, "s6-cos-agent")
        store = _cos_backend(monkeypatch)
        _use_backend(monkeypatch, store)

        resp = client.get("/api/files", params={"agent_hash": agent["hash"]})
        assert resp.status_code == 200, resp.text
        data = resp.json()

        assert data["storage_backend"] == "cos"
        assert data["capabilities"] == {
            "direct_upload": True,
            "signed_url": True,
            "server_proxy": True,
        }

    def test_size_text_matches_server_side_units(self, real_db, client, tmp_path, monkeypatch):
        """条目级 ``size_text``：B / KB / MB 三档都由服务端算好。"""
        _register_and_login(client, "s6size0")
        agent = _create_agent(client, "s6-size-agent")
        store = _local_backend(tmp_path)
        base = f"feclaw/agents/{agent['hash']}/workspace"
        store.put_object(f"{base}/tiny.bin", b"x" * 5)
        store.put_object(f"{base}/kilo.bin", b"x" * 1536)
        store.put_object(f"{base}/mega.bin", b"x" * (2 * 1024 * 1024))
        _use_backend(monkeypatch, store)

        resp = client.get(
            "/api/files", params={"path": "workspace", "agent_hash": agent["hash"]}
        )
        assert resp.status_code == 200, resp.text
        by_name = {f["name"]: f for f in resp.json()["files"]}
        assert by_name["tiny.bin"]["size_text"] == "5 B"
        assert by_name["kilo.bin"]["size_text"] == "1.5 KB"
        assert by_name["mega.bin"]["size_text"] == "2 MB"

    def test_config_virtual_dir_also_carries_contract(self, real_db, client, tmp_path, monkeypatch):
        """``config/`` 虚拟目录这条返回分支同样带响应级契约字段。"""
        _register_and_login(client, "s6cfg0")
        agent = _create_agent(client, "s6-config-agent")
        _use_backend(monkeypatch, _local_backend(tmp_path))

        resp = client.get(
            "/api/files", params={"path": "config", "agent_hash": agent["hash"]}
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["storage_backend"] == "local"
        assert data["capabilities"]["server_proxy"] is True


# ======================================================================
# 2. /api/file/raw：统一认证 = HttpOnly cookie（不加多余头）
# ======================================================================

class TestRawFileAuth:
    def test_raw_is_served_with_cookie_session_only(self, real_db, client, tmp_path, monkeypatch):
        """登录后只靠 cookie 就能取原始字节 —— 浏览器 ``fetch`` 不用带任何头。"""
        _register_and_login(client, "s6raw0")
        agent = _create_agent(client, "s6-raw-agent")
        store = _local_backend(tmp_path)
        store.put_object(f"feclaw/agents/{agent['hash']}/workspace/note.txt", b"hello-raw")
        _use_backend(monkeypatch, store)

        # 刻意不带 Authorization / 任何自定义头，只靠 client 的 cookie jar
        resp = client.get(
            "/api/file/raw",
            params={"path": "workspace/note.txt", "agent_hash": agent["hash"]},
        )
        assert resp.status_code == 200, resp.text
        assert resp.content == b"hello-raw"

    def test_raw_rejects_anonymous(self):
        """无 cookie 且无 Bearer ⇒ 401（认证仍由 get_authorized_agent_hash 单点把关）。"""
        anon = TestClient(app)
        resp = anon.get(
            "/api/file/raw", params={"path": "workspace/note.txt", "agent_hash": "abcd"}
        )
        assert resp.status_code == 401


# ======================================================================
# 3. 前端：删除 STS 探测 / 本地格式化，消费服务端字段
# ======================================================================

class TestFilePageContractFrontend:
    def test_page_no_longer_probes_sts_to_guess_backend(self):
        text = _read("templates/agent_files.html")
        # §3.14 的探测点：/api/file/sts-credential 是否 200 + 非 200 一律回落 local
        assert "sts-credential" not in text
        assert "isCosReady" not in text
        assert "cosClient" not in text

    def test_page_reads_server_backend_and_capabilities(self):
        text = _read("templates/agent_files.html")
        assert "storage_backend" in text
        assert "capabilities" in text
        # 两个能力必须真的参与分派（不是只声明）
        assert "signed_url" in text

    def test_page_renders_server_formatted_size_and_time(self):
        text = _read("templates/agent_files.html")
        assert "size_text" in text
        assert "created_at_text" in text
        # 本地格式化函数必须删除
        assert "function formatSize(" not in text
        assert "function formatTime(" not in text
        assert "Math.log(bytes)" not in text
        assert not re.search(r"new Date\(isoStr\)", text)
        # 旧字段不再用于展示（保留在 API 里即可）
        assert "formatSize(f.size)" not in text
        assert "formatTime(fileInfo.updated_at)" not in text
