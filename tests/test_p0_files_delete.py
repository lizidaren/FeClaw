"""P0 回归锁定：agent_files.html 删除请求必须带 agent_hash。

实测（2026-12-06，单站点模式 ``/agent/{hash}/files``，Host 无子域）：

    DELETE /api/file?path=...                    → 400 {"detail":"Invalid agent hash from domain"}
    DELETE /api/file?path=...&agent_hash=<hash>  → 200 {"status":"deleted"}

根因：前端 ``deleteFileByApi()`` 的删除请求此前不带 ``agent_hash``；
``get_authorized_agent_hash`` 只从 query 或子域名解析 hash，单站点模式下 query
缺参 ⇒ 删除 100% 失败。后端校验逻辑本身是正确的，不能为了让前端少传参数而放宽。

本文件锁两件事：

1. 后端行为不变：带 hash 删除成功，不带 hash 仍是 400（不用前端 bug 反推后端语义）；
2. 前端删除请求 URL 必须拼上 ``agent_hash``（静态断言，防止回退）。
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
TEMPLATE_REL = "templates/agent_files.html"


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _function_body(source: str, signature: str) -> str:
    """从模板内联 JS 里截出一个顶层函数（脚本顶层缩进固定 8 空格）。"""
    start = source.index(signature)
    end = source.index("\n        }\n", start) + len("\n        }")
    return source[start:end]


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


def _local_backend(tmp_path):
    """真实 LocalStorage（临时目录，不碰仓库内 ./feclaw-storage）。"""
    from services.local_storage import LocalStorage

    return LocalStorage(
        root_dir=str(tmp_path / "p0-storage"),
        public_root=str(tmp_path / "p0-public"),
    )


# ======================================================================
# 1. 后端行为（与前端 bug 无关的既有契约）
# ======================================================================

class TestDeleteEndpointContract:
    def test_delete_with_agent_hash_200_without_is_400(self, real_db, client, tmp_path, monkeypatch):
        """带 hash ⇒ 200 且文件真的没了；不带 hash ⇒ 400（校验不放宽）。"""
        _register_and_login(client, "p0del0")
        agent = _create_agent(client, "p0-delete-agent")
        store = _local_backend(tmp_path)
        key = f"feclaw/agents/{agent['hash']}/workspace/gone.txt"
        store.put_object(key, b"bye")
        monkeypatch.setattr(domain, "s", lambda *args, **kwargs: store)

        # 旧前端行为：不带 agent_hash。子域名解析不出 hash ⇒ 400，删除不可能成功。
        r0 = client.delete("/api/file", params={"path": "workspace/gone.txt"})
        assert r0.status_code == 400, r0.text
        assert "agent hash" in r0.json()["detail"].lower()

        # 正确请求：带 agent_hash ⇒ 200 {"status":"deleted"}
        r1 = client.delete(
            "/api/file",
            params={"path": "workspace/gone.txt", "agent_hash": agent["hash"]},
        )
        assert r1.status_code == 200, r1.text
        assert r1.json() == {"status": "deleted", "path": "workspace/gone.txt"}

        # 幂等性判据：再删一次 ⇒ 404（文件确实已被删掉，不是假 200）
        r2 = client.delete(
            "/api/file",
            params={"path": "workspace/gone.txt", "agent_hash": agent["hash"]},
        )
        assert r2.status_code == 404, r2.text


# ======================================================================
# 2. 前端：DELETE /api/file 的 URL 必须带 agent_hash
# ======================================================================

class TestDeleteRequestCarriesAgentHash:
    def test_delete_url_includes_agent_hash(self):
        """``deleteFileByApi`` 必须把 agent_hash 拼进同一个 fetch URL。

        静态断言，防止回退成 ``fetch('/api/file?path=' + encodeURIComponent(path))``。
        """
        body = _function_body(_read(TEMPLATE_REL), "async function deleteFileByApi(")

        # fetch('/api/file?path=' + encodeURIComponent(path) + <hashParam> ...)
        m = re.search(
            r"fetch\(\s*['\"]/api/file\?path=['\"]\s*\+\s*encodeURIComponent\(path\)"
            r"\s*\+\s*([A-Za-z_$][\w$]*)",
            body,
        )
        assert m, "DELETE 请求 URL 仍然只有 path（缺 agent_hash）：\n" + body
        hash_var = re.escape(m.group(1))

        # 被拼接的变量必须真的由 agentHash 构造，而不是空串/未定义
        assert re.search(
            r"%s\s*=\s*agentHash\s*\?" % hash_var, body
        ), "拼进 URL 的 %r 不是由 agentHash 构造的：\n%s" % (m.group(1), body)
        assert "encodeURIComponent(agentHash)" in body

        # 仍然是 DELETE（不能为了绕开 400 改成 GET/POST）
        assert re.search(r"method\s*:\s*['\"]DELETE['\"]", body)
