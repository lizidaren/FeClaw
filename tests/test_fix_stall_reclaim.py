r"""S-2 —— 无进展回收：心跳活着但执行卡死的 run 也必须被 reaper 收掉。

缺陷（见 ``notes/refactor/verify/deadlock/REPORT.md`` §4）
--------------------------------------------------------
旧 reaper 的判据是 **lease/心跳**（``stale_before`` 对比 ``lease_until``）并且
``exclude_owner=self._owner``：自己的 run 永远不在回收范围，心跳 task 每
``lease/3`` 秒续租只证明「进程活着」。实测 8 条 run 卡死 6–8 分钟、
``finished_at=NULL``、``lease_until`` 一直前进、reaper 零动作。

修复（S-2）
-----------
* 每条 session 记录 ``last_progress_at``：收到任何 SSE 事件（含工具执行期间
  每 0.5s 的 keepalive）即刷新；
* reaper 对「仍 ``running`` 且超过 ``RUN_STALL_STALE_SEC``（默认 300s）没有进展」
  的**自己的** run 也回收为 ``unknown`` + ``stalled_no_progress``，并补终止事件、
  关闭事件总线、取消卡死的 task；
* waiting_approval / cancel_requested 不走这条判据（只重置本地时钟），避免误杀
  等待审批的 run。

先红证据（基线 ``524ac0f``）：本文件引用 ``RunSupervisor(stall_seconds=...)`` /
``sup.stall_seconds`` / ``ExecutionStore.reclaim_stalled_run``，基线不存在；
且基线里卡死 run 在超过阈值后仍是 ``running``。

只给 SQLite 条件 UPDATE + 单进程 asyncio 证据；真实长时间卡死复现、多 worker
竞争属未验证层。
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from models.orm import Base, load_all_models  # noqa: E402
from models.agent_execution import AgentRun  # noqa: E402
from services.execution_store import ExecutionStore  # noqa: E402

pytestmark = pytest.mark.unit


# ══════════════════════════════════════════════════════════════════════════
# 夹具：临时 SQLite + 模块级 SessionLocal（与 R5d 同一「当前绑定」规则）
# ══════════════════════════════════════════════════════════════════════════


class _FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _Env:
    def __init__(self, SessionFactory):
        self.SessionFactory = SessionFactory
        self.store = ExecutionStore(SessionFactory)

    def row(self, run_id):
        session = self.SessionFactory()
        try:
            run = session.query(AgentRun).filter(
                AgentRun.run_id == run_id).one_or_none()
            if run is None:
                return None
            return {c.name: getattr(run, c.name) for c in AgentRun.__table__.columns}
        finally:
            session.close()

    def set_lease(self, run_id, lease_until):
        session = self.SessionFactory()
        try:
            run = session.query(AgentRun).filter(
                AgentRun.run_id == run_id).one()
            run.lease_until = lease_until
            session.commit()
        finally:
            session.close()

    def accept(self, *, client_request_id="req-stall-1"):
        return self.store.accept_run(
            user_id="42",
            agent_hash="abcd1234",
            channel="web",
            client_request_id=client_request_id,
            request_payload={"message": "hi"},
            session_id="s-stall",
        )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'stall_reclaim.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    import models.database as models_db

    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)
    try:
        yield _Env(SessionFactory)
    finally:
        engine.dispose()


def _sse(event, payload):
    return f"event: {event}\ndata: {payload}\n\n"


def _done(run_id, outcome="succeeded"):
    return (
        f'event: done\ndata: {{"run_id": "{run_id}", "outcome": "{outcome}",'
        ' "history_persisted": true}\n\n'
    )


def _supervisor(env, *, owner="runner:test-host:1:stall", clock=None,
                stall_seconds=5.0, **kwargs):
    from services.run_supervisor import RunSupervisor

    kwargs.setdefault("store", env.store)
    kwargs.setdefault("session_factory", env.SessionFactory)
    kwargs.setdefault("owner", owner)
    kwargs.setdefault("clock", clock or _FakeClock())
    kwargs.setdefault("stall_seconds", stall_seconds)
    return RunSupervisor(**kwargs)


# ══════════════════════════════════════════════════════════════════════════
# ① Store 层：无条件 UPDATE 只收「本 owner 的 running」，写 unknown 终态
# ══════════════════════════════════════════════════════════════════════════


def test_store_reclaim_stalled_run_marks_unknown_with_error_code(env):
    accepted = env.accept()
    claimed = env.store.claim_run(
        run_id=accepted.run_id, expected_version=1, owner="worker-a",
        lease_seconds=600.0,
    )
    before = env.row(accepted.run_id)
    assert before["state"] == "running"

    # 负对照：owner 不符不抢
    assert env.store.reclaim_stalled_run(
        run_id=accepted.run_id, owner="worker-b") is False
    assert env.row(accepted.run_id)["state"] == "running"

    assert env.store.reclaim_stalled_run(
        run_id=accepted.run_id, owner="worker-a") is True

    row = env.row(accepted.run_id)
    assert row["state"] == "unknown"
    assert row["outcome"] == "unknown"
    assert row["error_code"] == "stalled_no_progress"
    assert row["finished_at"] is not None
    assert row["lease_owner"] is None
    assert row["lease_until"] is None
    assert row["version"] == before["version"] + 1
    assert row["outcome"] != "succeeded", "卡死的 run 绝不伪装成功"

    # 幂等：已是终态不再命中
    assert env.store.reclaim_stalled_run(
        run_id=accepted.run_id, owner="worker-a") is False
    assert env.row(accepted.run_id)["version"] == row["version"]

    # 旧 owner 事后不能把 unknown 改回 succeeded
    from services import execution_store as es

    with pytest.raises(es.TerminalAlreadySet):
        env.store.finish_run(
            run_id=accepted.run_id, expected_version=row["version"],
            owner="worker-a", outcome="succeeded", history_persisted=True,
        )


def test_store_reclaim_stalled_run_skips_waiting_approval(env):
    accepted = env.accept(client_request_id="req-stall-waiting")
    claimed = env.store.claim_run(
        run_id=accepted.run_id, expected_version=1, owner="worker-a",
        lease_seconds=600.0,
    )
    env.store.enter_waiting_approval(
        run_id=accepted.run_id, expected_version=claimed.version, owner="worker-a")

    assert env.store.reclaim_stalled_run(
        run_id=accepted.run_id, owner="worker-a") is False
    row = env.row(accepted.run_id)
    assert row["state"] == "waiting_approval"
    assert row["error_code"] is None


# ══════════════════════════════════════════════════════════════════════════
# ② Supervisor 层：自己的卡死 run 在阈值后被回收（先红的核心断言）
# ══════════════════════════════════════════════════════════════════════════


def test_reaper_reclaims_own_stalled_run_after_threshold(env):
    accepted = env.accept(client_request_id="req-stall-own")

    async def _scenario():
        clock = _FakeClock()
        gate = asyncio.Event()
        published = []

        async def _factory():
            yield _sse("token", '{"content": "a"}')
            await gate.wait()          # 执行卡死：永不产生新事件
            yield _done(accepted.run_id)

        sup = _supervisor(env, clock=clock, stall_seconds=5.0)
        assert sup.start(accepted.run_id, factory=_factory).started is True
        await asyncio.sleep(0.05)      # 让 claim + 第一条事件落地

        subscriber = asyncio.create_task(_drain(sup, accepted.run_id, published))
        await asyncio.sleep(0)

        # 还没到阈值：不回收
        clock.advance(4.0)
        assert sup.reclaim_orphans().run_ids == ()
        assert env.row(accepted.run_id)["state"] == "running"

        # 越过阈值：回收为 unknown/stalled_no_progress
        clock.advance(2.0)
        report = sup.reclaim_orphans()
        assert accepted.run_id in report.run_ids

        row = env.row(accepted.run_id)
        assert row["state"] == "unknown"
        assert row["outcome"] == "unknown"
        assert row["error_code"] == "stalled_no_progress"
        assert row["finished_at"] is not None
        assert row["lease_owner"] is None
        assert row["version"] >= 2

        # 事件总线关闭 + 订阅者拿到明确的终止事件
        await asyncio.wait_for(subscriber, timeout=2.0)
        assert any("stalled_no_progress" in event for event in published)
        assert sup.is_running(accepted.run_id) is False

        # 卡死的执行 task 必须被停止（否则仍占着一条上游流）
        await asyncio.sleep(0)
        task = sup.task_of(accepted.run_id)
        assert task is not None and task.done()

        gate.set()

    asyncio.run(_scenario())


async def _drain(sup, run_id, sink):
    async for chunk in sup.subscribe(run_id):
        sink.append(chunk)


def test_reaper_does_not_kill_an_active_run(env):
    """正对照：持续产出事件的 run 超过阈值也不被回收（不能误杀慢 run）。"""
    accepted = env.accept(client_request_id="req-stall-active")

    async def _scenario():
        clock = _FakeClock()
        finished = asyncio.Event()

        async def _factory():
            # 每次事件都把时钟推进 1s；阈值 5s，但「相邻事件」永远只差 1s。
            for _ in range(30):
                clock.advance(1.0)
                yield _sse("keepalive", '{"content": "..."}')
                await asyncio.sleep(0.01)
            yield _done(accepted.run_id)
            finished.set()

        sup = _supervisor(env, clock=clock, stall_seconds=5.0)
        assert sup.start(accepted.run_id, factory=_factory).started is True

        for _ in range(5):
            await asyncio.sleep(0.02)
            assert sup.reclaim_orphans().run_ids == ()

        await asyncio.wait_for(finished.wait(), timeout=5.0)
        final = await sup.wait(accepted.run_id, timeout=5.0)
        assert final is not None and final["outcome"] == "succeeded"
        row = env.row(accepted.run_id)
        assert row["state"] == "succeeded"

    asyncio.run(_scenario())


def test_reaper_skips_waiting_approval_run(env):
    """等待审批的 run 不是「卡死」：超过阈值也不回收，恢复后正常完成。"""
    accepted = env.accept(client_request_id="req-stall-approval")

    async def _scenario():
        clock = _FakeClock()
        gate = asyncio.Event()

        async def _factory():
            yield _sse("token", '{"content": "a"}')
            await gate.wait()
            yield _done(accepted.run_id)

        sup = _supervisor(env, clock=clock, stall_seconds=5.0)
        assert sup.start(accepted.run_id, factory=_factory).started is True
        await asyncio.sleep(0.05)
        env.store.enter_waiting_approval(
            run_id=accepted.run_id,
            expected_version=sup.session_version(accepted.run_id),
            owner=sup.owner_id,
        )

        clock.advance(60.0)
        assert sup.reclaim_orphans().run_ids == ()
        assert env.row(accepted.run_id)["state"] == "waiting_approval"

        # 恢复后再越过阈值：这次确实是 running 且无进展 ⇒ 回收
        version = env.row(accepted.run_id)["version"]
        env.store.resume_waiting_approval(
            run_id=accepted.run_id, expected_version=version,
            owner=sup.owner_id,
        )
        clock.advance(6.0)
        assert sup.reclaim_orphans().run_ids == (accepted.run_id,)
        assert env.row(accepted.run_id)["error_code"] == "stalled_no_progress"

        gate.set()

    asyncio.run(_scenario())


def test_default_stall_threshold_is_positive_and_configurable(env):
    sup = _supervisor(env, stall_seconds=None)
    assert sup.stall_seconds > 0
    from config import settings

    assert sup.stall_seconds == float(settings.RUN_STALL_STALE_SEC)

    disabled = _supervisor(env, stall_seconds=0.0)
    assert disabled.stall_seconds == 0.0
