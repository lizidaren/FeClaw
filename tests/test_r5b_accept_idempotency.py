r"""R5b commit2 契约测试：accept_run 幂等预订先于下载/OCR/模型（先红后绿）。

对应 T06 / §5.3 / §6 R5 #3：
  ① 同 ID 同 payload → 返回**已有 run**，且第二次请求**不建会话、不下载/OCR、不调模型**；
  ② 并发同 ID → 只保留 1 个 run（唯一键 + 冲突回读）；
  ③ 同 ID 异 payload → **流前** 409（``HTTPException``），不是 200 后的流错误；
  ④ 旧客户端无 ``client_request_id`` → 保持兼容（本文件验证指纹/入口 helper 的语义）；
  ⑤ 请求指纹**不含 session_id**（C4：客户端首次建会话后重试仍要命中），data URL 只留 hash。

夹具自带临时 SQLite（``load_all_models(strict=True)`` + ``create_all`` + ``apply_r4_expand``），
并把模块级 ``models.database.SessionLocal`` 指向它 —— ``_execution_store()`` 按 §A.7 规则
取**当前绑定**，所以既不打真库也不制造两库分裂。
MySQL 真并发唯一约束属 ``-m mysql`` 层，本文件只给 SQLite 证据，**不宣称 MySQL 已验**。
"""

import asyncio
import json
import os
import sys
import threading

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from models.orm import Base, load_all_models  # noqa: E402
from services import schema_version as sv  # noqa: E402


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'accept.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
    sv.apply_r4_expand(engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    import models.database as models_db
    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)

    class _Env:
        pass

    e = _Env()
    e.engine = engine
    e.SessionFactory = SessionFactory
    try:
        yield e
    finally:
        engine.dispose()


def _request(content="hello", *, session_id=None, client_request_id="req-1",
             image_url=None, agent_hash="abcd", channel="web"):
    from routers.feclaw_chat import ChatRequest

    return ChatRequest(
        content=content, channel=channel, agent_hash=agent_hash,
        session_id=session_id, client_request_id=client_request_id,
        image_url=image_url,
    )


def _run_rows(env):
    with env.SessionFactory() as s:
        return s.execute(text(
            "SELECT run_id, session_id, client_request_id, request_hash "
            "FROM agent_runs ORDER BY created_at ASC"
        )).fetchall()


def _accept(request, *, user_id=7, agent_hash="abcd", resolver=None):
    from routers.feclaw_chat import accept_chat_request

    calls = {"resolve": 0}

    def _default_resolver():
        calls["resolve"] += 1
        return "sess-r5b-accept"

    return accept_chat_request(
        user_id=user_id, agent_hash=agent_hash, channel=request.channel,
        client_request_id=request.client_request_id,
        request=request,
        resolve_session=(resolver or _default_resolver),
    ), calls


# ── ① 新建 / 幂等命中 ────────────────────────────────────────────────────

def test_first_accept_creates_run_bound_to_session(env):
    run, calls = _accept(_request())
    assert run["deduplicated"] is False
    assert run["state"] == "queued"
    assert run["session_id"] == "sess-r5b-accept"
    assert calls["resolve"] == 1

    rows = _run_rows(env)
    assert len(rows) == 1
    assert rows[0].session_id == "sess-r5b-accept"
    assert rows[0].client_request_id == "req-1"
    assert rows[0].request_hash


def test_same_id_same_payload_returns_existing_run_without_side_effects(env):
    first, calls_first = _accept(_request())
    second, calls_second = _accept(_request())

    assert second["deduplicated"] is True
    assert second["run_id"] == first["run_id"]
    # 幂等命中：**没有**再建会话（也没有任何下载/OCR/模型的机会）
    assert calls_first["resolve"] == 1
    assert calls_second["resolve"] == 0
    assert len(_run_rows(env)) == 1


def test_retry_without_known_session_id_still_hits_same_run(env):
    """C4：指纹不含 session_id —— 首次建会话后客户端不知道 session_id 也能命中。"""
    first, _ = _accept(_request(session_id=None))
    second, calls = _accept(_request(session_id=None))
    assert second["run_id"] == first["run_id"]
    assert second["deduplicated"] is True
    assert calls["resolve"] == 0
    assert len(_run_rows(env)) == 1


# ── ③ 同 ID 异 payload → 流前 409 ────────────────────────────────────────

def test_same_id_different_payload_raises_409_before_stream(env):
    _accept(_request("hello"))
    with pytest.raises(HTTPException) as exc:
        _accept(_request("different"))
    assert exc.value.status_code == 409
    assert len(_run_rows(env)) == 1          # 没有建第二个 run


def test_same_id_different_image_raises_409(env):
    _accept(_request("hello", image_url="data:image/png;base64,AAAA"))
    with pytest.raises(HTTPException) as exc:
        _accept(_request("hello", image_url="data:image/png;base64,BBBB"))
    assert exc.value.status_code == 409


# ── ② 并发同 ID 只 1 个 run ─────────────────────────────────────────────

def test_concurrent_same_id_keeps_single_run(env):
    barrier = threading.Barrier(2)
    results, errors = [], []

    def _worker():
        try:
            barrier.wait(timeout=10)
            run, _ = _accept(_request())
            results.append(run)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)

    assert not errors, errors
    assert len(_run_rows(env)) == 1, _run_rows(env)
    assert len(results) == 2
    assert results[0]["run_id"] == results[1]["run_id"]
    # 恰好一个真正创建，另一个是幂等命中
    assert sorted(r["deduplicated"] for r in results) == [False, True]


# ── ④/⑤ 指纹语义（旧客户端兼容 + 不含 session_id + data URL 只留 hash）────

def test_fingerprint_excludes_session_id_and_hashes_data_url():
    from routers.feclaw_chat import request_fingerprint_payload

    a = request_fingerprint_payload(_request(session_id=None))
    b = request_fingerprint_payload(_request(session_id="sess-known"))
    assert a == b, "session_id 不得进入重试身份键（C4）"

    payload = request_fingerprint_payload(
        _request(image_url="data:image/png;base64,SECRETBYTES")
    )
    dumped = json.dumps(payload, sort_keys=True)
    assert "SECRETBYTES" not in dumped and "data:" not in dumped
    assert len(payload["image_sha256"]) == 64

    # 内容/渠道/agent 变了就必须换指纹（否则同 ID 异 payload 会被误判成幂等）
    assert request_fingerprint_payload(_request("x")) != request_fingerprint_payload(_request("y"))
    assert (request_fingerprint_payload(_request(channel="web"))
            != request_fingerprint_payload(_request(channel="mobile")))


def test_no_client_request_id_yields_no_identity_key():
    from routers.feclaw_chat import request_fingerprint_payload

    req = _request(client_request_id=None)
    assert req.client_request_id is None
    # 旧客户端仍可构造请求；入口只在有 ID 时做接受预订（无自动去重保障）。
    assert request_fingerprint_payload(req)["content"] == "hello"


# ── 幂等命中的 SSE：只报告状态，不产出 token ─────────────────────────────

def test_idempotent_hit_stream_reports_state_without_tokens():
    from routers.feclaw_chat import idempotent_hit_stream

    run = {"run_id": "run-1", "session_id": "sess-1", "state": "running",
           "outcome": None, "history_persisted": None, "deduplicated": True}

    async def _collect():
        return "".join([c async for c in idempotent_hit_stream(run)])

    sse = asyncio.run(_collect())
    assert "event: accepted" in sse
    assert sse.count("event: done") == 1
    assert "event: token" not in sse
    done = json.loads([l for l in sse.splitlines() if l.startswith("data: ")][-1][6:])
    assert done["deduplicated"] is True
    assert done["run_id"] == "run-1"
    assert done["outcome"] == "running"


# ── 路由级：接受解析出的会话必须被流复用；异 payload 在返回响应前 409 ──────

def _drive_route(env, monkeypatch, req_model):
    """直接调用路由协程（依赖以参数传入），替换协作方 WebChannelService。"""
    from types import SimpleNamespace

    import routers.feclaw_chat as mod

    captured = []

    class _FakeAgent:
        hash = "abcd"
        agent_mode = "classic"

    class _FakeWebService:
        def __init__(self, db, user_id, agent_hash=None, channel="web", message_store=None):
            self.db, self.user_id = db, user_id
            self._agent_hash, self.channel = agent_hash, channel
            self._created = 0

        async def resolve_agent(self, query_agent_hash=None, body_agent_hash=None, channel=None):
            return _FakeAgent()

        def get_or_create_session(self, session_id=None, channel=None):
            self._created += 1
            return SimpleNamespace(session_id=session_id or "sess-created-by-accept")

        def chat_stream(self, user_input, **kwargs):
            captured.append({"user_input": user_input, **kwargs})

            async def _gen():
                if False:  # pragma: no cover
                    yield ""

            return _gen()

    monkeypatch.setattr(mod, "WebChannelService", _FakeWebService)
    monkeypatch.setattr(mod, "require_totp_scope", lambda *a, **kw: None)

    db = env.SessionFactory()
    try:
        response = asyncio.run(mod.chat_stream(
            req_model, SimpleNamespace(headers={}),
            user_id=7, _csrf=None, db=db, agent_hash=None,
        ))
    finally:
        db.close()
    return response, captured


def test_route_reuses_accepted_session_and_passes_run_id(env, monkeypatch):
    req = _request(session_id=None)
    response, captured = _drive_route(env, monkeypatch, req)

    assert len(captured) == 1
    assert captured[0]["session_id"] == "sess-created-by-accept"   # 复用接受事务里的会话
    assert captured[0]["accepted"]["run_id"]
    assert captured[0]["accepted"]["deduplicated"] is False
    assert response is not None

    # 第二次同 ID 同 payload：幂等命中 → 不再进入 chat_stream（0 次模型/下载）
    response2, captured2 = _drive_route(env, monkeypatch, _request(session_id=None))
    assert captured2 == []
    assert response2 is not None
    assert len(_run_rows(env)) == 1


def test_route_same_id_different_payload_409_before_response(env, monkeypatch):
    _drive_route(env, monkeypatch, _request("hello"))
    with pytest.raises(HTTPException) as exc:
        _drive_route(env, monkeypatch, _request("changed"))
    assert exc.value.status_code == 409
    assert len(_run_rows(env)) == 1
