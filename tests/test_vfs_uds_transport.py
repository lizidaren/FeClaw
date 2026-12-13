"""VFS 传输层：UDS 替代 TCP（seccomp 只放行 AF_UNIX）的回归测试。

覆盖：
1. 生成的 VFSBootstrap 在 UDS 路径存在时用 ``httpx.HTTPTransport(uds=...)``；
2. UDS 缺失时抛明确的 OSError（而不是裸 traceback / 静默 TCP 回退）；
3. 未配置 UDS 时保留 legacy TCP（旧部署）；
4. bwrap 只在 socket 真实存在时 ``--bind <path> <path>``；
5. UDS ASGI 前门：缺 agent_hash=400、token 不匹配=403、非 VFS 路径=404、
   每 token 限速=429、超限 body=413；
6. token 校验进程内缓存（1000 次调用只查一次 DB）。
"""

import ast
import asyncio
import base64
import json
import os
import types
from unittest.mock import MagicMock, patch

import pytest

from config import settings
from services.sandbox.base import VFSBootstrap


# ======================================================================
# VFSBootstrap 生成代码的单元测试（AST 抽取 _vfs_api_call，不 monkey-patch
# 整个进程的 builtins/os）
# ======================================================================

class _FakeResponse:
    status_code = 200

    def json(self):
        return {"ok": True}


class _FakeHTTPTransport:
    def __init__(self, uds=None, **kwargs):
        self.uds = uds
        self.kwargs = kwargs


class _FakeClient:
    instances = []

    def __init__(self, transport=None, base_url=None, timeout=None):
        self.transport = transport
        self.base_url = base_url
        self.timeout = timeout
        self.calls = []
        _FakeClient.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, timeout=None):
        self.calls.append(("GET", url))
        return _FakeResponse()

    def request(self, method, url, json=None, timeout=None):
        self.calls.append((method, url))
        return _FakeResponse()


class _FakeRequestError(Exception):
    pass


def _fake_httpx():
    module = types.SimpleNamespace(
        HTTPTransport=_FakeHTTPTransport,
        Client=_FakeClient,
        RequestError=_FakeRequestError,
    )
    module.Client.instances = []
    return module


def _extract_vfs_functions(uds_path: str, names):
    """从 VFSBootstrap.build() 的真实输出里抽取指定函数。"""
    code = VFSBootstrap.build(
        user_id="u1",
        agent_hash="aaaa1111",
        sandbox_token="tok-123",
        vfs_uds_path=uds_path,
    )
    tree = ast.parse(code)
    fns = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    fake_httpx = _fake_httpx()
    namespace = {
        "httpx": fake_httpx,
        "_HTTPX_AVAILABLE": True,
        "_VFS_UDS_PATH": uds_path,
        "_VFS_API_BASE": "http://localhost",
        "_VFS_TCP_BASE": "http://127.0.0.1:8080",
        "_AGENT_HASH": "aaaa1111",
        "_SANDBOX_TOKEN": "tok-123",
        "_real_os_path_exists": os.path.exists,
        "os": os,
        "json": json,
        "base64": base64,
    }
    exec(
        compile(
            ast.Module(body=fns, type_ignores=[]),
            "<vfs-bootstrap>",
            "exec",
        ),
        namespace,
    )
    return namespace, fake_httpx


def _extract_vfs_api_call(uds_path: str):
    namespace, fake_httpx = _extract_vfs_functions(
        uds_path, {"_vfs_query_path", "_vfs_api_call"}
    )
    return namespace["_vfs_api_call"], fake_httpx


class TestBootstrapUsesUds:
    def test_existing_socket_uses_uds_transport(self, tmp_path):
        sock = tmp_path / "vfs.sock"
        sock.write_bytes(b"")  # 只需 exists；fake httpx 不会真的 connect
        call, fake = _extract_vfs_api_call(str(sock))

        assert call("GET", "/api/sandbox/vfs/stat?path=/workspace/a.md") == {"ok": True}

        client = fake.Client.instances[-1]
        assert isinstance(client.transport, _FakeHTTPTransport)
        assert client.transport.uds == str(sock)
        assert client.base_url == "http://localhost"
        method, url = client.calls[-1]
        assert method == "GET"
        assert url.startswith("/api/sandbox/vfs/stat?path=/workspace/a.md&")
        assert "agent_hash=aaaa1111" in url
        assert "token=tok-123" in url

    def test_missing_socket_raises_explicit_oserror(self, tmp_path):
        missing = tmp_path / "missing.sock"
        call, fake = _extract_vfs_api_call(str(missing))
        with pytest.raises(OSError, match="UDS socket 缺失"):
            call("GET", "/api/sandbox/vfs/stat?path=/workspace/a.md")
        assert fake.Client.instances == []

    def test_legacy_tcp_when_uds_not_configured(self):
        call, fake = _extract_vfs_api_call("")
        assert call("GET", "/api/sandbox/vfs/stat?path=/workspace/a.md") == {"ok": True}
        client = fake.Client.instances[-1]
        assert client.transport is None
        method, url = client.calls[-1]
        assert url.startswith("http://127.0.0.1:8080/api/sandbox/vfs/stat?")

    def test_large_upload_streams_base64_with_explicit_content_length(self, tmp_path):
        sock = tmp_path / "vfs.sock"
        sock.write_bytes(b"")
        namespace, fake = _extract_vfs_functions(
            str(sock), {"_vfs_query_path", "_vfs_api_call", "_vfs_put_file"}
        )
        payload = b"z" * (5 * 1024 * 1024 + 7)
        captured = {}

        class _StreamingClient(_FakeClient):
            def request(self, method, url, json=None, content=None,
                        headers=None, timeout=None):
                captured["headers"] = headers
                captured["body"] = b"".join(content)
                captured["method"] = method
                return _FakeResponse()

        fake.Client = _StreamingClient
        assert namespace["_vfs_put_file"]("/workspace/big.bin", payload) == {"ok": True}
        body = captured["body"]
        parsed = json.loads(body.decode("utf-8"))
        assert base64.b64decode(parsed["content"]) == payload
        assert int(captured["headers"]["Content-Length"]) == len(body)
        assert captured["method"] == "PUT"

    def test_request_error_becomes_oserror(self, tmp_path):
        sock = tmp_path / "vfs.sock"
        sock.write_bytes(b"")
        call, fake = _extract_vfs_api_call(str(sock))

        class _FailingClient(_FakeClient):
            def get(self, url, timeout=None):
                raise _FakeRequestError("boom")

        fake.Client = _FailingClient
        with pytest.raises(OSError, match="VFS API unavailable"):
            call("GET", "/api/sandbox/vfs/stat?path=/workspace/a.md")


# ======================================================================
# bwrap：socket 必须存在才 bind，且只 bind 该文件
# ======================================================================

class TestBwrapUdsBind:
    def _opts(self, uds_path):
        from services.sandbox_manager import SandboxManager

        mgr = object.__new__(SandboxManager)
        mgr._is_fuse_ready = MagicMock(return_value=False)
        with patch("services.sandbox_manager._check_fuse_cached", return_value=False), \
             patch("services.vfs_uds_server.get_active_uds_path",
                   return_value=uds_path):
            return mgr._build_bwrap_base_opts("/tmp/sandbox_x.py")

    def test_binds_socket_file_when_present(self, tmp_path):
        sock = tmp_path / "vfs.sock"
        sock.write_bytes(b"")
        opts = self._opts(str(sock))
        idx = opts.index("--bind")
        assert opts[idx:idx + 3] == ["--bind", str(sock), str(sock)]
        # 不允许把父目录整目录 bind 进沙箱
        assert str(tmp_path) not in opts

    def test_does_not_bind_when_missing(self, tmp_path):
        missing = tmp_path / "missing.sock"
        opts = self._opts(str(missing))
        assert str(missing) not in opts


# ======================================================================
# UDS ASGI 前门鉴权 / 限速 / body 上限
# ======================================================================

class TestUdsAuthGate:
    def _run(self, path, query, headers=(), validate=True, method="GET"):
        import services.vfs_uds_server as v

        delivered = []

        async def app(scope, receive, send):
            delivered.append(scope)

        async def run():
            sent = []

            async def send(message):
                sent.append(message)

            scope = {
                "type": "http",
                "method": method,
                "path": path,
                "query_string": query.encode("ascii"),
                "headers": list(headers),
            }
            with patch(
                "services.sandbox.concurrency.validate_sandbox_token",
                return_value=validate,
            ):
                await v.VfsUdsAuthGate(app)(scope, None, send)
            return sent

        return asyncio.run(run()), delivered

    @staticmethod
    def _status(sent):
        return sent[0]["status"]

    def test_missing_agent_hash_is_400(self):
        sent, delivered = self._run(
            "/api/sandbox/vfs/file", "token=tok", validate=True
        )
        assert self._status(sent) == 400
        assert delivered == []

    def test_missing_token_is_400(self):
        sent, delivered = self._run(
            "/api/sandbox/vfs/file", "agent_hash=aaaa1111", validate=True
        )
        assert self._status(sent) == 400
        assert delivered == []

    def test_token_agent_mismatch_is_403(self):
        sent, delivered = self._run(
            "/api/sandbox/vfs/file",
            "agent_hash=bbbb2222&token=tok-from-a",
            validate=False,
        )
        assert self._status(sent) == 403
        assert delivered == []

    def test_valid_token_is_forwarded(self):
        sent, delivered = self._run(
            "/api/sandbox/vfs/file",
            "agent_hash=aaaa1111&token=tok",
            validate=True,
        )
        assert sent == []
        assert len(delivered) == 1

    def test_non_vfs_path_is_404(self):
        sent, delivered = self._run("/api/users/me", "agent_hash=a&token=t")
        assert self._status(sent) == 404
        assert delivered == []

    def test_oversized_declared_body_is_413(self, monkeypatch):
        monkeypatch.setattr(settings, "VFS_UDS_MAX_BODY_BYTES", 1024)
        sent, delivered = self._run(
            "/api/sandbox/vfs/file",
            "agent_hash=aaaa1111&token=tok",
            headers=[(b"content-length", b"2048")],
            validate=True,
        )
        assert self._status(sent) == 413
        assert delivered == []

    def test_chunked_body_is_rejected(self):
        sent, delivered = self._run(
            "/api/sandbox/vfs/file",
            "agent_hash=aaaa1111&token=tok",
            headers=[(b"transfer-encoding", b"chunked")],
            method="PUT",
        )
        assert self._status(sent) == 400
        assert delivered == []

    def test_write_without_content_length_is_411(self):
        sent, delivered = self._run(
            "/api/sandbox/vfs/file",
            "agent_hash=aaaa1111&token=tok",
            method="PUT",
            validate=True,
        )
        assert self._status(sent) == 411
        assert delivered == []

    def test_large_upload_concurrency_is_bounded(self):
        import services.vfs_uds_server as v

        old = v._large_uploads_inflight
        v._large_uploads_inflight = 2  # 默认上限 2
        try:
            sent, delivered = self._run(
                "/api/sandbox/vfs/file",
                "agent_hash=aaaa1111&token=tok",
                headers=[(b"content-length", str(9 * 1024 * 1024).encode())],
                method="PUT",
                validate=True,
            )
        finally:
            v._large_uploads_inflight = old
        assert self._status(sent) == 429
        assert delivered == []

    def test_large_upload_slot_is_released(self):
        import services.vfs_uds_server as v

        old = v._large_uploads_inflight
        v._large_uploads_inflight = 0
        try:
            sent, delivered = self._run(
                "/api/sandbox/vfs/file",
                "agent_hash=aaaa1111&token=tok",
                headers=[(b"content-length", str(9 * 1024 * 1024).encode())],
                method="PUT",
                validate=True,
            )
            assert sent == [] and len(delivered) == 1
            assert v._large_uploads_inflight == 0
        finally:
            v._large_uploads_inflight = old

    def test_per_token_rate_limit_returns_429_with_retry_after(self):
        import services.vfs_uds_server as v

        old = v._limiters
        v._limiters = (
            v._TokenBucketLimiter(1000, burst=1000),
            v._TokenBucketLimiter(1, burst=1),
        )
        try:
            sent1, delivered1 = self._run(
                "/api/sandbox/vfs/file",
                "agent_hash=aaaa1111&token=tok",
                validate=True,
            )
            sent2, delivered2 = self._run(
                "/api/sandbox/vfs/file",
                "agent_hash=aaaa1111&token=tok",
                validate=True,
            )
        finally:
            v._limiters = old

        assert sent1 == [] and len(delivered1) == 1
        assert self._status(sent2) == 429
        assert delivered2 == []
        assert any(k.lower() == b"retry-after" for k, _ in sent2[0]["headers"])


# ======================================================================
# token 校验缓存：重复校验不重复查 DB
# ======================================================================

class TestTokenValidationCache:
    def test_repeated_validation_hits_db_once(self, monkeypatch):
        from services.sandbox import concurrency as c

        queries = []

        class _Query:
            def filter(self, *args, **kwargs):
                return self

            def first(self):
                queries.append(True)
                return object()

        class _Session:
            def query(self, *args, **kwargs):
                return _Query()

            def close(self):
                pass

        monkeypatch.setattr(c, "SessionLocal", lambda: _Session())
        c.invalidate_sandbox_token_cache()
        try:
            assert c.validate_sandbox_token("aaaa1111", "tok-x") is True
            assert c.validate_sandbox_token("aaaa1111", "tok-x") is True
            assert c.validate_sandbox_token("aaaa1111", "tok-x") is True
            assert len(queries) == 1

            c.invalidate_sandbox_token_cache("tok-x")
            assert c.validate_sandbox_token("aaaa1111", "tok-x") is True
            assert len(queries) == 2
        finally:
            c.invalidate_sandbox_token_cache()


# ======================================================================
# resolve_uds_path 回退
# ======================================================================

class TestResolveUdsPath:
    def test_unusable_parent_falls_back(self, tmp_path):
        import services.vfs_uds_server as v

        blocker = tmp_path / "not_a_dir"
        blocker.write_text("x", encoding="utf-8")
        resolved = v.resolve_uds_path(str(blocker / "vfs.sock"))
        assert resolved != str(blocker / "vfs.sock")
        assert resolved.endswith("feclaw-vfs.sock")

    def test_empty_means_disabled(self):
        import services.vfs_uds_server as v

        assert v.resolve_uds_path("") == ""


class TestUdsBodyLimit:
    def test_auto_limit_covers_base64_expanded_max_file(self):
        """默认 body 上限必须覆盖 100MB 文件的 base64 膨胀（≈134MB）。"""
        import services.vfs_uds_server as v

        assert v._max_body_bytes() > settings.SANDBOX_MAX_FILE_SIZE
        assert v._max_body_bytes() >= int(settings.SANDBOX_MAX_FILE_SIZE * 1.4)

    def test_explicit_limit_wins(self, monkeypatch):
        import services.vfs_uds_server as v

        monkeypatch.setattr(settings, "VFS_UDS_MAX_BODY_BYTES", 2048)
        assert v._max_body_bytes() == 2048
