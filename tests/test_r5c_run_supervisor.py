r"""R5c commit1 契约测试：单进程 Runner（执行归属迁移 + SSE 只订阅）。

这一刀要证明的是「执行归属」已经不在 SSE 生成器里：

  A. Supervisor 认领：``claim_run`` 成功后才在**独立 asyncio task** 里驱动执行；
     真实 outcome / error_code / history_persisted 写回账本；崩溃、取消、缺失终止
     DONE 一律 ``unknown``，绝不伪装 ``succeeded``；``shutdown`` 取消并结清。
  B. 路由形为：accept 成功后 HTTP 立即返回，执行在独立 task；客户端断开只退订、
     **不取消 run task**，run 仍继续到终态；重复请求不再执行第二次；flag 关闭时
     旧路径逐字不变（SSE 生成器仍驱动执行）。
  C. 失败契约：同一 run 第二个执行者 claim 必败、不会双跑。

先红证据：本文件在实现前应 ERROR/FAIL（``services.run_supervisor`` 不存在 /
路由行为仍是「驱动执行 + 订阅」二合一）。

夹具自带临时 SQLite（``load_all_models(strict=True)`` + ``create_all`` +
``apply_r4_expand``），并把模块级 ``models.database.SessionLocal`` 指向它 —— 按
§A.7 的规则取**当前绑定**，既不打真库也不制造两库分裂。MySQL 行锁/真并发属
``-m mysql`` 层，本文件只给 SQLite 证据，**不宣称 MySQL 已验**。
"""

import asyncio
import json
import os
import sys

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from models.orm import Base, load_all_models  # noqa: E402
from services import schema_version as sv  # noqa: E402
from services.execution_store import ExecutionStore  # noqa: E402


# ── 夹具：临时 SQLite + 模块级 SessionLocal 指向它（§A.7）──────────────────


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'runner.sqlite'}",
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


def _accept_run(env, *, client_request_id="req-runner-1", session_id="sess-1"):
    store = ExecutionStore(lambda: env.SessionFactory())
    return store.accept_run(
        user_id=7,
        agent_hash="abcd",
        channel="web",
        client_request_id=client_request_id,
        request_payload={"v": 1, "content": "hello"},
        session_id=session_id,
    )


def _row(env, run_id):
    with env.SessionFactory() as s:
        return s.execute(
            text(
                "SELECT state, outcome, error_code, history_persisted, version, "
                "lease_owner, finished_at FROM agent_runs WHERE run_id = :r"
            ),
            {"r": run_id},
        ).fetchone()


def _sse(event, payload):
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _supervisor(**kwargs):
    from services.run_supervisor import RunSupervisor

    return RunSupervisor(**kwargs)


# ══════════════════════════════════════════════════════════════════════════
# A. Supervisor 单元契约
# ══════════════════════════════════════════════════════════════════════════


def test_start_claims_run_and_executes_in_independent_task(env):
    """claim 成功 + 独立 task 执行 + 真实终态写回（含 history_persisted）。"""

    async def _scenario():
        accepted = _accept_run(env)
        assert _row(env, accepted.run_id).state == "queued"
        sup = _supervisor()
        gate = asyncio.Event()
        seen_task = {}

        async def _factory():
            seen_task["task"] = asyncio.current_task()
            yield _sse("accepted", {"run_id": accepted.run_id, "state": "queued"})
            yield _sse("token", {"content": "he"})
            await gate.wait()
            yield _sse("done", {
                "run_id": accepted.run_id,
                "outcome": "succeeded",
                "history_persisted": True,
                "usage": {"input_tokens": 1, "output_tokens": 2},
            })

        try:
            started = sup.start(accepted.run_id, factory=_factory, expected_version=1)
            assert started.started is True, started
            await asyncio.sleep(0)
            # 执行发生在另一个 task，不是调用者
            assert seen_task["task"] is not asyncio.current_task()
            assert sup.is_running(accepted.run_id)
            # claim 已生效：running + lease_owner 是本 supervisor
            row = _row(env, accepted.run_id)
            assert row.state == "running"
            assert row.lease_owner == sup.owner_id
            assert sup.session_version(accepted.run_id) == 2

            gate.set()
            final = await sup.wait(accepted.run_id, timeout=5)
            assert final is not None
            assert final["outcome"] == "succeeded"
            row = _row(env, accepted.run_id)
            assert row.state == "succeeded"
            assert row.outcome == "succeeded"
            assert row.history_persisted == 1
            assert row.lease_owner is None      # 终态释放 lease
            assert row.finished_at is not None
        finally:
            await sup.shutdown()

    asyncio.run(_scenario())


def test_second_executor_cannot_claim_same_run(env):
    """同一 run 的第二个执行者 claim 必败 → 不双跑（单写者门禁）。"""

    async def _scenario():
        accepted = _accept_run(env)
        sup = _supervisor()
        other = _supervisor()
        gate = asyncio.Event()
        executed = {"count": 0}

        async def _factory():
            executed["count"] += 1
            await gate.wait()
            yield _sse("done", {"outcome": "succeeded", "history_persisted": True})

        try:
            first = sup.start(accepted.run_id, factory=_factory, expected_version=1)
            assert first.started is True
            # 另一个执行者（另一个 supervisor / 另一个 owner）claim 同一 run
            second = other.start(accepted.run_id, factory=_factory, expected_version=1)
            assert second.started is False
            assert second.reason in {"already_running", "stale_version", "invalid_transition"}
            await asyncio.sleep(0)
            assert executed["count"] == 1
        finally:
            gate.set()
            await other.shutdown()
            await sup.shutdown()

    asyncio.run(_scenario())


def test_crash_without_terminal_done_is_unknown_not_success(env):
    """执行器崩溃且没有终止 DONE → unknown，不伪装 succeeded。"""

    async def _scenario():
        accepted = _accept_run(env)
        sup = _supervisor()

        async def _factory():
            yield _sse("token", {"content": "partial"})
            raise RuntimeError("boom")

        try:
            assert sup.start(accepted.run_id, factory=_factory, expected_version=1).started
            final = await sup.wait(accepted.run_id, timeout=5)
            assert final["outcome"] == "unknown"
            row = _row(env, accepted.run_id)
            assert row.outcome == "unknown"
            assert row.state == "unknown"
            assert row.error_code == "runner_crashed"
        finally:
            await sup.shutdown()

    asyncio.run(_scenario())


def test_missing_terminal_done_is_unknown(env):
    """生成器正常结束但没有 done → unknown（不得把“没有终态”当成功）。"""

    async def _scenario():
        accepted = _accept_run(env)
        sup = _supervisor()

        async def _factory():
            yield _sse("token", {"content": "only-token"})

        try:
            assert sup.start(accepted.run_id, factory=_factory, expected_version=1).started
            final = await sup.wait(accepted.run_id, timeout=5)
            assert final["outcome"] == "unknown"
            row = _row(env, accepted.run_id)
            assert row.outcome == "unknown"
            assert row.error_code == "missing_terminal_done"
        finally:
            await sup.shutdown()

    asyncio.run(_scenario())


def test_done_outcome_failed_is_persisted_not_upgraded(env):
    """done 携带 failed/provider_unavailable → 账本写 failed，不翻成 succeeded。"""

    async def _scenario():
        accepted = _accept_run(env)
        sup = _supervisor()

        async def _factory():
            yield _sse("error", {"code": "LLM_ERROR", "error_code": "provider_unavailable"})
            yield _sse("done", {
                "outcome": "failed",
                "error_code": "provider_unavailable",
                "history_persisted": False,
            })

        try:
            assert sup.start(accepted.run_id, factory=_factory, expected_version=1).started
            final = await sup.wait(accepted.run_id, timeout=5)
            assert final["outcome"] == "failed"
            row = _row(env, accepted.run_id)
            assert row.outcome == "failed"
            assert row.error_code == "provider_unavailable"
            assert row.history_persisted == 0
        finally:
            await sup.shutdown()

    asyncio.run(_scenario())


def test_shutdown_cancels_inflight_run_as_unknown(env):
    """shutdown 取消在途 task 并结清 unknown（崩溃/关闭不伪造成功）。"""

    async def _scenario():
        accepted = _accept_run(env)
        sup = _supervisor()

        async def _factory():
            yield _sse("token", {"content": "x"})
            await asyncio.Event().wait()  # 永不完成

        assert sup.start(accepted.run_id, factory=_factory, expected_version=1).started
        await asyncio.sleep(0)
        await sup.shutdown()

        row = _row(env, accepted.run_id)
        assert row.state == "unknown"
        assert row.outcome == "unknown"
        assert row.error_code == "supervisor_shutdown"
        assert sup.is_running(accepted.run_id) is False

    asyncio.run(_scenario())


def test_subscribe_replays_events_and_ends_after_terminal(env):
    """订阅者拿到全部事件（含 accepted/done），run 结束后流自然结束。"""

    async def _scenario():
        accepted = _accept_run(env)
        sup = _supervisor()

        async def _factory():
            yield _sse("accepted", {"run_id": accepted.run_id})
            yield _sse("token", {"content": "a"})
            yield _sse("token", {"content": "b"})
            yield _sse("done", {"outcome": "succeeded", "history_persisted": True})

        try:
            assert sup.start(accepted.run_id, factory=_factory, expected_version=1).started
            await sup.wait(accepted.run_id, timeout=5)
            chunks = [c async for c in sup.subscribe(accepted.run_id)]
            events = [line for ch in chunks for line in ch.splitlines()
                      if line.startswith("event: ")]
            assert events[0] == "event: accepted"
            assert events[-1] == "event: done"
            assert sum(1 for e in events if e == "event: done") == 1
        finally:
            await sup.shutdown()

    asyncio.run(_scenario())


def test_cancel_is_not_reported_as_succeeded(env):
    """取消 → cancelled 或 unknown；绝不伪装 succeeded。"""

    async def _scenario():
        accepted = _accept_run(env)
        sup = _supervisor()

        async def _factory():
            yield _sse("token", {"content": "x"})
            await asyncio.Event().wait()

        assert sup.start(accepted.run_id, factory=_factory, expected_version=1).started
        await asyncio.sleep(0)
        assert await sup.cancel(accepted.run_id, reason="test_cancel") is True
        final = await sup.wait(accepted.run_id, timeout=5)
        assert final["outcome"] in {"cancelled", "unknown"}
        row = _row(env, accepted.run_id)
        assert row.outcome in {"cancelled", "unknown"}
        assert row.state != "succeeded"
        await sup.shutdown()

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# B. 路由形为：HTTP 立即返回 / 断开不取消 / 重复不执行 / flag 关闭旧路径
# ══════════════════════════════════════════════════════════════════════════


def _seed_session(env, *, session_id="sess-1", user_id=7, agent_hash="abcd",
                  messages=None):
    """写入一条已持久化的会话（重连快照的权威来源）。"""
    from models.orm import ConversationSession

    payload = json.dumps(messages or [], ensure_ascii=False)
    with env.SessionFactory() as s:
        session = ConversationSession(
            session_id=session_id,
            user_id=user_id,
            agent_hash=agent_hash,
            topic="[web]",
            messages=payload,
            message_count=len(messages or []),
        )
        s.add(session)
        s.commit()
    return session_id


class _FakeAgent:
    hash = "abcd"
    agent_mode = "classic"


class _FakeExecController:
    """路由测试的协作方（WebChannelService 替身），不是被测对象。"""

    executed = 0
    completed = 0
    instances = []
    last_kwargs = None

    def __init__(self):
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.first_chunk = _sse("accepted", {"state": "queued"})

    async def resolve_agent(self, query_agent_hash=None, body_agent_hash=None, channel=None):
        return _FakeAgent()

    def get_or_create_session(self, session_id=None, channel=None):
        from types import SimpleNamespace

        return SimpleNamespace(session_id=session_id or "sess-runner-route")

    def chat_stream(self, user_input, **kwargs):
        controller = self
        type(controller).last_kwargs = dict(kwargs)

        async def _gen():
            type(controller).executed += 1
            controller.started.set()
            from services.run_supervisor import sse_event

            yield controller.first_chunk
            yield sse_event("token", {"content": "hel"})
            await controller.gate.wait()
            type(controller).completed += 1
            yield sse_event("done", {
                "session_id": kwargs.get("session_id"),
                "outcome": "succeeded",
                "history_persisted": True,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            })

        return _gen()


def _make_fake_service_class(controller):
    class _FakeWebService:
        def __init__(self, db, user_id, agent_hash=None, channel="web", message_store=None):
            self.db, self.user_id = db, user_id
            self._agent_hash, self.channel = agent_hash, channel
            type(controller).instances.append(self)

        async def resolve_agent(self, query_agent_hash=None, body_agent_hash=None, channel=None):
            return await controller.resolve_agent(query_agent_hash, body_agent_hash, channel)

        def get_or_create_session(self, session_id=None, channel=None):
            return controller.get_or_create_session(session_id, channel)

        def chat_stream(self, user_input, **kwargs):
            return controller.chat_stream(user_input, **kwargs)

    return _FakeWebService


def _chat_request(content="hello", *, client_request_id="req-route-1", session_id=None):
    from routers.feclaw_chat import ChatRequest

    return ChatRequest(
        content=content,
        channel="web",
        agent_hash="abcd",
        session_id=session_id,
        client_request_id=client_request_id,
    )


def _install_runtime_with_supervisor(sup):
    import app_runtime

    runtime = app_runtime.Runtime(config={"run_supervisor": sup})
    return app_runtime.set_runtime(runtime), app_runtime


def _drive_route_sync(env, req, monkeypatch, controller):
    """在单个事件循环里跑完整场景：路由协程 + 订阅消费。"""
    import routers.feclaw_chat as mod

    class _FakeWebService(_make_fake_service_class(controller)):
        pass

    monkeypatch.setattr(mod, "WebChannelService", _FakeWebService)
    monkeypatch.setattr(mod, "require_totp_scope", lambda *a, **kw: None)

    async def _drive():
        from types import SimpleNamespace

        sup = _supervisor()
        token, app_runtime = _install_runtime_with_supervisor(sup)
        db = env.SessionFactory()
        try:
            response = await mod.chat_stream(
                req,
                SimpleNamespace(headers={}),
                user_id=7,
                _csrf=None,
                db=db,
                agent_hash=None,
            )
            return response, sup
        finally:
            db.close()
            app_runtime.reset_runtime(token)

    return _drive


def test_route_returns_immediately_and_execution_is_independent(env, monkeypatch):
    """accept 后 HTTP 立即返回；执行在独立 task，不在响应生成器里同步发生。"""

    monkeypatch.setenv("FECLAW_RUNNER", "1")
    _reset_controller()
    controller = _FakeExecController()

    async def _scenario():
        response, sup = await _drive_route_sync(env, _chat_request(), monkeypatch, controller)()
        from fastapi.responses import StreamingResponse

        assert isinstance(response, StreamingResponse)
        # 返回时还没有任何执行：执行尚未被调度（或刚调度，未进入生成器）
        assert controller.executed == 0
        assert sup.running_count == 1
        await asyncio.wait_for(controller.started.wait(), timeout=5)
        # 执行确实发生在另一个 task
        run_id = next(iter(sup.run_ids))
        task = sup.task_of(run_id)
        assert task is not None and task is not asyncio.current_task()

        # 订阅能拿到事件；放开闸门后 run 走到终态
        iterator = response.body_iterator
        first = await asyncio.wait_for(iterator.__anext__(), timeout=5)
        assert first.startswith("event: ") or first.startswith(":")
        controller.gate.set()
        final = await sup.wait(run_id, timeout=5)
        assert final["outcome"] == "succeeded"
        assert controller.completed == 1
        assert _row(env, run_id).state == "succeeded"
        await iterator.aclose()
        await sup.shutdown()

    asyncio.run(_scenario())


def test_client_disconnect_does_not_cancel_run(env, monkeypatch):
    """客户端断开只退订：run task 继续到终态，不被取消、不误报 succeeded。"""

    monkeypatch.setenv("FECLAW_RUNNER", "1")
    _reset_controller()
    controller = _FakeExecController()

    async def _scenario():
        response, sup = await _drive_route_sync(env, _chat_request(), monkeypatch, controller)()
        await asyncio.wait_for(controller.started.wait(), timeout=5)
        run_id = next(iter(sup.run_ids))
        iterator = response.body_iterator
        await asyncio.wait_for(iterator.__anext__(), timeout=5)
        # 模拟客户端断开：关闭订阅端，run task 不在其中
        await iterator.aclose()
        assert sup.is_running(run_id) is True

        controller.gate.set()
        final = await sup.wait(run_id, timeout=5)
        assert final["outcome"] == "succeeded"
        assert controller.completed == 1
        row = _row(env, run_id)
        assert row.state == "succeeded"
        await sup.shutdown()

    asyncio.run(_scenario())


def test_duplicate_request_does_not_execute_second_time(env, monkeypatch):
    """同 ID 同 payload 重复请求：命中已有 run，不执行第二次。"""

    monkeypatch.setenv("FECLAW_RUNNER", "1")
    _reset_controller()
    controller = _FakeExecController()

    async def _scenario():
        response1, sup = await _drive_route_sync(env, _chat_request(), monkeypatch, controller)()
        await asyncio.wait_for(controller.started.wait(), timeout=5)
        run_id = next(iter(sup.run_ids))
        controller.gate.set()
        await sup.wait(run_id, timeout=5)
        await response1.body_iterator.aclose()

        response2, sup2 = await _drive_route_sync(env, _chat_request(), monkeypatch, controller)()
        chunks = [chunk async for chunk in response2.body_iterator]
        assert controller.executed == 1          # 没有第二次执行
        blob = "".join(chunks)
        assert '"deduplicated": true' in blob
        assert len(_run_rows(env)) == 1
        await sup.shutdown()

    asyncio.run(_scenario())


def test_runner_flag_off_keeps_old_generator_path(env, monkeypatch):
    """flag 关闭时旧路径不变：不 claim run，执行仍由 SSE 生成器驱动。"""

    from config import settings as _settings

    monkeypatch.delenv("FECLAW_RUNNER", raising=False)
    monkeypatch.setattr(_settings, "FECLAW_RUNNER", False)
    _reset_controller()
    controller = _FakeExecController()

    async def _scenario():
        response, sup = await _drive_route_sync(env, _chat_request(), monkeypatch, controller)()
        assert sup.running_count == 0
        # 旧路径：生成器尚未启动则无执行
        assert controller.executed == 0
        iterator = response.body_iterator
        first = await asyncio.wait_for(iterator.__anext__(), timeout=5)
        assert first.startswith("event: ")
        assert controller.executed == 1
        controller.gate.set()
        await iterator.aclose()
        await sup.shutdown()

    asyncio.run(_scenario())


def _run_rows(env):
    with env.SessionFactory() as s:
        return s.execute(text("SELECT run_id FROM agent_runs")).fetchall()


def _reset_controller():
    _FakeExecController.executed = 0
    _FakeExecController.completed = 0
    _FakeExecController.instances = []
    _FakeExecController.last_kwargs = None


# ══════════════════════════════════════════════════════════════════════════
# C. commit2：断连恢复（复用 chat 端点 + client_request_id，不新增路由）
# ══════════════════════════════════════════════════════════════════════════


def _accept_via_route(env, req, *, session_id="sess-1"):
    from routers.feclaw_chat import accept_chat_request

    return accept_chat_request(
        user_id=7,
        agent_hash="abcd",
        channel=req.channel,
        client_request_id=req.client_request_id,
        request=req,
        resolve_session=lambda: session_id,
    )


def _route_caller(env, monkeypatch, controller):
    """返回 ``async call(req, supervisor) -> StreamingResponse``（共享 supervisor）。"""
    import routers.feclaw_chat as mod

    class _FakeWebService(_make_fake_service_class(controller)):
        pass

    monkeypatch.setattr(mod, "WebChannelService", _FakeWebService)
    monkeypatch.setattr(mod, "require_totp_scope", lambda *a, **kw: None)

    async def _call(req, supervisor):
        from types import SimpleNamespace

        token, app_runtime = _install_runtime_with_supervisor(supervisor)
        db = env.SessionFactory()
        try:
            return await mod.chat_stream(
                req,
                SimpleNamespace(headers={}),
                user_id=7,
                _csrf=None,
                db=db,
                agent_hash=None,
            )
        finally:
            db.close()
            app_runtime.reset_runtime(token)

    return _call


def _read_sse_event(chunk):
    event = None
    data = None
    for line in chunk.splitlines():
        if line.startswith("event: "):
            event = line[7:].strip()
        elif line.startswith("data: "):
            data = json.loads(line[6:])
    return event, data


def test_reconnect_running_returns_snapshot_then_follows(env, monkeypatch):
    """断开后重连：拿到 run 状态 + 已持久化消息快照，并继续收到后续事件。"""

    monkeypatch.setenv("FECLAW_RUNNER", "1")
    _reset_controller()
    controller = _FakeExecController()
    _seed_session(env, messages=[
        {"role": "user", "content": "old-question", "message_id": "m1"},
        {"role": "assistant", "content": "old-answer", "message_id": "m2"},
    ])

    async def _scenario():
        req = _chat_request(client_request_id="req-resume-1")
        accepted = _accept_via_route(env, req)
        sup = _supervisor()
        executed = {"n": 0}

        async def _factory():
            executed["n"] += 1
            controller.started.set()
            yield _sse("accepted", {"run_id": accepted["run_id"]})
            yield _sse("token", {"content": "new-token"})
            await controller.gate.wait()
            # 重连之后才产生的新事件（首版不重放断线前的逐 token 事件）
            yield _sse("token", {"content": "after-resume"})
            yield _sse("done", {
                "run_id": accepted["run_id"],
                "outcome": "succeeded",
                "history_persisted": True,
            })

        assert sup.start(accepted["run_id"], factory=_factory, expected_version=1).started
        await asyncio.wait_for(controller.started.wait(), timeout=5)

        # 第一个订阅者读到一半就断开（模拟断线）
        first = sup.subscribe(accepted["run_id"])
        await first.__anext__()
        await first.aclose()
        assert sup.is_running(accepted["run_id"]) is True

        # 重连：复用同一 chat 端点 + 同一 client_request_id，不新增路由
        call = _route_caller(env, monkeypatch, controller)
        response = await call(req, sup)
        iterator = response.body_iterator
        first_event = await asyncio.wait_for(iterator.__anext__(), timeout=5)
        event_name, payload = _read_sse_event(first_event)
        assert event_name == "run_state"
        assert payload["run_id"] == accepted["run_id"]
        assert payload["state"] == "running"
        assert payload["snapshot"]["messages"][0]["content"] == "old-question"
        assert payload["snapshot"]["message_count"] == 2

        controller.gate.set()
        rest = [chunk async for chunk in iterator]
        blob = "".join(rest)
        assert "event: token" in blob
        assert "after-resume" in blob
        assert '"outcome": "succeeded"' in blob
        assert executed["n"] == 1          # 重连没有第二次执行
        assert _row(env, accepted["run_id"]).state == "succeeded"
        await sup.shutdown()

    asyncio.run(_scenario())


def test_reconnect_terminal_returns_snapshot_without_rerun(env, monkeypatch):
    """已终态的 run：重连直接给终态 + 快照，不重新执行。"""

    monkeypatch.setenv("FECLAW_RUNNER", "1")
    _reset_controller()
    controller = _FakeExecController()
    _seed_session(env, messages=[{"role": "user", "content": "q"}])

    async def _scenario():
        req = _chat_request(client_request_id="req-resume-2")
        accepted = _accept_via_route(env, req)
        sup = _supervisor()
        executed = {"n": 0}

        async def _factory():
            executed["n"] += 1
            controller.started.set()
            yield _sse("done", {"outcome": "failed", "error_code": "provider_unavailable",
                                "history_persisted": False})

        assert sup.start(accepted["run_id"], factory=_factory, expected_version=1).started
        await sup.wait(accepted["run_id"], timeout=5)
        row_before = _row(env, accepted["run_id"])

        call = _route_caller(env, monkeypatch, controller)
        response = await call(req, sup)
        chunks = [chunk async for chunk in response.body_iterator]
        events = [_read_sse_event(c) for c in chunks]
        assert events[0][0] == "run_state"
        assert events[0][1]["state"] == "failed"
        assert events[-1][0] == "done"
        assert events[-1][1]["outcome"] == "failed"
        assert events[-1][1]["error_code"] == "provider_unavailable"
        row_after = _row(env, accepted["run_id"])
        assert row_after.version == row_before.version      # 没有新 claim/新终态写
        assert executed["n"] == 1                            # 没有重新执行
        await sup.shutdown()

    asyncio.run(_scenario())


def test_concurrent_reconnect_claims_run_only_once(env, monkeypatch):
    """并发重连（queued run）：只有一个执行者 claim 成功，另一个只订阅。"""

    monkeypatch.setenv("FECLAW_RUNNER", "1")
    _reset_controller()
    controller = _FakeExecController()
    _seed_session(env, messages=[])

    async def _scenario():
        req = _chat_request(client_request_id="req-resume-3")
        accepted = _accept_via_route(env, req)
        sup = _supervisor()
        executed = {"n": 0}

        async def _factory():
            executed["n"] += 1
            controller.started.set()
            yield _sse("token", {"content": "x"})
            await controller.gate.wait()
            yield _sse("done", {"outcome": "succeeded", "history_persisted": True})

        # 前置：让 run task 用真实 WebChannelService 替身跑，因此先手工把 factory
        # 记到 supervisor 之外不可行 —— 这里直接测「start 只成功一次」+ 路由并发。
        # 两个并发 start：只有一个成功。
        results = [sup.start(accepted["run_id"], factory=_factory, expected_version=1)
                   for _ in range(2)]
        assert sum(1 for r in results if r.started) == 1
        assert sum(1 for r in results if not r.started) == 1
        await asyncio.wait_for(controller.started.wait(), timeout=5)
        controller.gate.set()
        await sup.wait(accepted["run_id"], timeout=5)

        # 再并发重连两次：都命中 dedup，均不执行第二次
        call = _route_caller(env, monkeypatch, controller)
        r1, r2 = await asyncio.gather(call(req, sup), call(req, sup))
        for response in (r1, r2):
            chunks = [chunk async for chunk in response.body_iterator]
            assert chunks
        assert executed["n"] == 1
        await sup.shutdown()

    asyncio.run(_scenario())


def test_running_run_without_local_owner_is_conflict_not_second_executor(env, monkeypatch):
    """run 已在别处 running：重连明确 409，绝不启动第二个执行者。"""

    monkeypatch.setenv("FECLAW_RUNNER", "1")
    _reset_controller()
    controller = _FakeExecController()
    _seed_session(env, messages=[])

    async def _scenario():
        from fastapi import HTTPException

        req = _chat_request(client_request_id="req-resume-4")
        accepted = _accept_via_route(env, req)
        run_id = accepted["run_id"]
        with env.SessionFactory() as s:
            s.execute(
                text("UPDATE agent_runs SET state='running', version=2, "
                     "lease_owner='other-worker' WHERE run_id=:r"),
                {"r": run_id},
            )
            s.commit()

        sup = _supervisor()          # 本进程没有该 run 的执行者
        call = _route_caller(env, monkeypatch, controller)
        with pytest.raises(HTTPException) as exc:
            await call(req, sup)
        assert exc.value.status_code == 409
        assert sup.running_count == 0     # 没有启动第二个执行者
        assert controller.executed == 0
        await sup.shutdown()

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# D. commit3：预算 / 审批 / ToolInvocation 接线
# ══════════════════════════════════════════════════════════════════════════


def _ledger(**budget_kwargs):
    from services.execution_policy import RunBudget, RunBudgetLedger

    return RunBudgetLedger(budget=RunBudget(**budget_kwargs), run_id=None)


def _budget_row(env, run_id):
    with env.SessionFactory() as s:
        return s.execute(
            text("SELECT outcome, budget_used, usage_unknown FROM agent_runs "
                 "WHERE run_id = :r"),
            {"r": run_id},
        ).fetchone()


def _json_column(value):
    if isinstance(value, str):
        return json.loads(value)
    return value


def test_supervisor_binds_claim_owner_and_version_to_ledger(env):
    """claim 后的 owner/version 绑到账本，供审批门禁使用（R8a 交接）。"""

    async def _scenario():
        accepted = _accept_run(env)
        ledger = _ledger()
        sup = _supervisor()
        gate = asyncio.Event()

        async def _factory():
            await gate.wait()
            yield _sse("done", {"outcome": "succeeded", "history_persisted": True})

        try:
            assert sup.start(accepted.run_id, factory=_factory, expected_version=1,
                             ledger=ledger).started
            assert ledger.run_id == accepted.run_id
            assert ledger.run_owner == sup.owner_id
            assert ledger.run_expected_version == 2       # claim 后 version
            assert ledger.run_version_provider() == 2     # running + 本 owner
            assert ledger.persist_invocations is True     # Runner 才开 dispatch 账
        finally:
            gate.set()
            await sup.shutdown()

    asyncio.run(_scenario())


def test_finish_run_persists_budget_snapshot_and_partial_outcome(env):
    """预算耗尽 → 终态 partial，且 finish_run 记录预算快照（不是只写在内存）。"""

    async def _scenario():
        accepted = _accept_run(env)
        ledger = _ledger(max_tool_calls=1)
        sup = _supervisor()

        async def _factory():
            ledger.consume_tool_call()
            yield _sse("done", {
                "outcome": "partial",
                "error_code": "tool_calls_exhausted",
                "history_persisted": False,
                "budget": ledger.snapshot(),
            })

        try:
            assert sup.start(accepted.run_id, factory=_factory, expected_version=1,
                             ledger=ledger).started
            final = await sup.wait(accepted.run_id, timeout=5)
            assert final["outcome"] == "partial"
            assert ledger.closed is True
            row = _budget_row(env, accepted.run_id)
            assert row.outcome == "partial"
            budget_used = _json_column(row.budget_used)
            assert budget_used is not None
            assert budget_used["spent"]["tool_calls"] == 1
            assert budget_used["run_id"] == accepted.run_id
        finally:
            await sup.shutdown()

    asyncio.run(_scenario())


def test_ledger_is_closed_before_finish_run(env):
    """顺序契约：先 ledger.close(outcome,error) 再 finish_run（R6 交接）。"""

    async def _scenario():
        accepted = _accept_run(env)
        ledger = _ledger()
        sup = _supervisor()
        seen = {}
        original = sup._store.finish_run

        def _spy(**kwargs):
            seen["ledger_closed"] = ledger.closed
            seen["outcome"] = ledger.outcome
            seen["budget_used"] = kwargs.get("budget_used")
            return original(**kwargs)

        sup._store.finish_run = _spy

        async def _factory():
            yield _sse("done", {"outcome": "succeeded", "history_persisted": True})

        try:
            assert sup.start(accepted.run_id, factory=_factory, expected_version=1,
                             ledger=ledger).started
            await sup.wait(accepted.run_id, timeout=5)
            assert seen["ledger_closed"] is True
            assert seen["outcome"] == "succeeded"
            assert seen["budget_used"] is not None
        finally:
            await sup.shutdown()

    asyncio.run(_scenario())


def test_cancel_without_effect_is_cancelled(env):
    """无副作用时取消 → cancelled（不是 succeeded）。"""

    async def _scenario():
        accepted = _accept_run(env)
        ledger = _ledger()
        sup = _supervisor()

        async def _factory():
            await asyncio.Event().wait()
            yield ""  # pragma: no cover

        assert sup.start(accepted.run_id, factory=_factory, expected_version=1,
                         ledger=ledger).started
        await asyncio.sleep(0)
        assert await sup.cancel(accepted.run_id, reason="user_cancel") is True
        final = await sup.wait(accepted.run_id, timeout=5)
        assert final["outcome"] == "cancelled"
        assert final["error_code"] == "cancel_requested"
        row = _row(env, accepted.run_id)
        assert row.state == "cancelled"
        assert ledger.cancel_reason == "user_cancel"
        await sup.shutdown()

    asyncio.run(_scenario())


def test_cancel_after_effect_is_unknown(env):
    """已有工具副作用后取消 → unknown（取消 ≠ 已停止，不假装 cancelled）。"""

    async def _scenario():
        accepted = _accept_run(env)
        ledger = _ledger()
        ledger.consume_tool_call()
        sup = _supervisor()

        async def _factory():
            await asyncio.Event().wait()
            yield ""  # pragma: no cover

        assert sup.start(accepted.run_id, factory=_factory, expected_version=1,
                         ledger=ledger).started
        await asyncio.sleep(0)
        assert await sup.cancel(accepted.run_id, reason="user_cancel") is True
        final = await sup.wait(accepted.run_id, timeout=5)
        assert final["outcome"] == "unknown"
        assert final["error_code"] == "cancelled_after_effect"
        assert _row(env, accepted.run_id).outcome == "unknown"
        await sup.shutdown()

    asyncio.run(_scenario())


def test_executor_approval_gate_receives_claim_version_and_owner(env, monkeypatch):
    """AgentExecutor 把账本上的 run owner/当前 version 传给审批门禁。"""
    import services.agent_executor as executor_mod
    import services.approval_service as approval_mod

    captured = {}

    class _StubService:
        async def guard_tool_dispatch(self, **kwargs):
            captured.update(kwargs)
            return approval_mod.DispatchDecision(True, "granted")

    monkeypatch.setattr(approval_mod, "approval_gate_enabled", lambda *a, **kw: True)
    monkeypatch.setattr(
        approval_mod.ApprovalService, "instance",
        classmethod(lambda cls: _StubService()),
    )

    ledger = _ledger()
    ledger.run_id = "run-approval"
    ledger.run_owner = "worker-a"
    ledger.run_expected_version = 2
    ledger.run_version_provider = lambda: 4

    executor = executor_mod.AgentExecutor.__new__(executor_mod.AgentExecutor)
    executor.agent_hash = "abcd"
    decision = asyncio.run(executor._approval_gate(
        "write_file", {"path": "/mnt/group/1/.share/x.md"}, "call-1", ledger,
    ))
    assert decision.allowed is True
    assert captured["run_expected_version"] == 4     # 用当前 version，不用 claim 时旧值
    assert captured["run_owner"] == "worker-a"
    assert captured["run_id"] == "run-approval"
    assert ledger.run_expected_version == 4          # 门禁后回写最新 version


def test_tool_invocation_written_before_dispatch(env):
    """Runner 路径在 dispatch 前写 ToolInvocation，logical_call_id 复用来源 id。"""

    async def _scenario():
        import services.agent_executor as executor_mod

        accepted = _accept_run(env)
        ledger = _ledger()
        ledger.run_id = accepted.run_id
        ledger.persist_invocations = True

        executor = executor_mod.AgentExecutor.__new__(executor_mod.AgentExecutor)
        executor.agent_hash = "abcd"
        error = await executor._record_tool_dispatch(
            tool_name="web_search", arguments={"q": "x"},
            call_id="provider-call-1", ledger=ledger,
        )
        assert error is None
        with env.SessionFactory() as s:
            rows = s.execute(text(
                "SELECT logical_call_id, tool_name, status, arguments_hash "
                "FROM tool_invocations WHERE run_id = :r"
            ), {"r": accepted.run_id}).fetchall()
        assert len(rows) == 1
        assert rows[0].logical_call_id == "provider-call-1"
        assert rows[0].tool_name == "web_search"
        assert rows[0].status == "dispatched"
        assert rows[0].arguments_hash

        # 同一 (run, call_id, attempt) 重复登记：幂等，不重复写也不阻断
        again = await executor._record_tool_dispatch(
            tool_name="web_search", arguments={"q": "x"},
            call_id="provider-call-1", ledger=ledger,
        )
        assert again is None
        with env.SessionFactory() as s:
            count = s.execute(text(
                "SELECT COUNT(*) FROM tool_invocations WHERE run_id = :r"
            ), {"r": accepted.run_id}).scalar()
        assert count == 1

        # 旧路径（无 run_id）不写账，也不阻断
        legacy = _ledger()
        assert await executor._record_tool_dispatch(
            tool_name="web_search", arguments={}, call_id="c2", ledger=legacy,
        ) is None

        # 有 run_id 但未显式开启（非 Runner 路径）也不写账，保持旧行为
        unmarked = _ledger()
        unmarked.run_id = accepted.run_id
        assert await executor._record_tool_dispatch(
            tool_name="web_search", arguments={}, call_id="c3", ledger=unmarked,
        ) is None
        with env.SessionFactory() as s:
            count = s.execute(text(
                "SELECT COUNT(*) FROM tool_invocations WHERE run_id = :r"
            ), {"r": accepted.run_id}).scalar()
        assert count == 1

    asyncio.run(_scenario())


def test_router_persists_budget_limit_and_injects_ledger(env, monkeypatch):
    """路由：accept 写入预算上限摘要，runner 拿到带 run_id 的 RunBudgetLedger。"""

    monkeypatch.setenv("FECLAW_RUNNER", "1")
    _reset_controller()
    controller = _FakeExecController()

    async def _scenario():
        response, sup = await _drive_route_sync(
            env, _chat_request(client_request_id="req-budget-1"), monkeypatch, controller,
        )()
        await asyncio.wait_for(controller.started.wait(), timeout=5)
        run_id = next(iter(sup.run_ids))

        ledger = _FakeExecController.last_kwargs.get("budget_ledger")
        assert ledger is not None
        assert ledger.run_id == run_id
        assert ledger.run_owner == sup.owner_id
        with env.SessionFactory() as s:
            limit = s.execute(text(
                "SELECT budget_limit FROM agent_runs WHERE run_id = :r"
            ), {"r": run_id}).scalar()
        limit = _json_column(limit)
        assert limit is not None
        assert "max_tool_calls" in limit
        assert "max_seconds" in limit

        controller.gate.set()
        await sup.wait(run_id, timeout=5)
        row = _budget_row(env, run_id)
        assert _json_column(row.budget_used) is not None   # 终态写回预算快照
        await response.body_iterator.aclose()
        await sup.shutdown()

    asyncio.run(_scenario())
