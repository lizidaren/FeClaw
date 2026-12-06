r"""R5d —— 进程崩溃后 running run 的孤儿回收（P0：重启一次全部在途长任务变幽灵）。

P0 症状（已验证）
----------------
进程 A claim 出一行 ``running`` 后崩溃 / 被 kill -9：DB 里那一行永远停在 ``running``，
``lease_until`` 早已过期，但没有任何人回收它：

* ``RunSupervisor`` 启动时只认自己的 owner，别人的 ``running`` 一概不碰；
* ``ExecutionStore`` 没有 ``running`` 的超时回收；
* ``subscribe`` 对孤儿只回 ``run_not_running``（读起来像「没在跑」，但账本说 running）。

本文件锁定 R5d 的契约：

* **启动回收**：新 supervisor 启动时把「``state=running`` 且 lease/心跳已过期」或
  「owner 进程已不存在」的行收成 ``unknown``（**绝不**伪装 ``succeeded``），写终态
  （``finished_at``）并释放 lease；仍活着（lease 有效 + owner 进程在）的 run 一律不碰。
* **周期 reaper**：``reaper_loop`` / ``start_reaper`` 低频扫同一批行（阈值可配）。
* **心跳续租**：Runner 每 ``lease/3`` 秒续 ``lease_until``，且**不推进 version**
  （续租不是状态转移，不会让 finish / 审批的 ``expected_version`` 失效）；因此启动
  回收不会误杀还活着的 run。
* 只给 SQLite 条件 UPDATE + 单进程 asyncio 证据；**多 worker 回收竞争、真实 kill -9
  时序、MySQL 行锁属未验证层**，本文件不宣称已验。

先红证据：本文件在实现前 ERROR/FAIL（``RunSupervisor.reclaim_orphans_on_startup`` /
``ExecutionStore.reclaim_orphaned_runs`` / ``renew_lease`` / ``reaper_loop`` 不存在）。
"""

import asyncio
import json
import os
import socket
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
from services import execution_store as es  # noqa: E402
from services.execution_store import ExecutionStore  # noqa: E402

pytestmark = pytest.mark.unit


# ══════════════════════════════════════════════════════════════════════════
# 夹具：临时 SQLite + 模块级 SessionLocal 指向它（§A.7 的「当前绑定」规则）
# ══════════════════════════════════════════════════════════════════════════


class _Env:
    def __init__(self, engine, SessionFactory):
        self.engine = engine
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
        """直接改 lease_until，用于模拟「另一个 worker 的 lease 仍有效 / 已过期」。"""
        session = self.SessionFactory()
        try:
            run = session.query(AgentRun).filter(
                AgentRun.run_id == run_id).one()
            run.lease_until = lease_until
            session.commit()
        finally:
            session.close()

    def accept(self, *, client_request_id="req-r5d-1"):
        return self.store.accept_run(
            user_id="42",
            agent_hash="abcd1234",
            channel="web",
            client_request_id=client_request_id,
            request_payload={"message": "hi"},
            session_id="s-r5d",
        )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r5d_reclaim.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    import models.database as models_db

    monkeypatch.setattr(models_db, "SessionLocal", SessionFactory)
    try:
        yield _Env(engine, SessionFactory)
    finally:
        engine.dispose()


# ── helpers ───────────────────────────────────────────────────────────────


def _owner(pid, token="abcd1234"):
    """与 ``run_supervisor._default_owner_id`` 同形的 owner（可判定进程存活）。"""
    return f"runner:{socket.gethostname()}:{pid}:{token}"


def _sse(event, payload):
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _supervisor(env, *, owner=None, **kwargs):
    from services.run_supervisor import RunSupervisor

    kwargs.setdefault("store", env.store)
    kwargs.setdefault("session_factory", env.SessionFactory)
    kwargs.setdefault("owner", owner or _owner(os.getpid(), "live"))
    return RunSupervisor(**kwargs)


def _claim(env, *, client_request_id="req-r5d-1", owner="worker-a",
           lease_seconds=60.0):
    """accept → claim，返回 (run_id, claim 后的 version)。"""
    accepted = env.accept(client_request_id=client_request_id)
    claimed = env.store.claim_run(
        run_id=accepted.run_id, expected_version=1, owner=owner,
        lease_seconds=lease_seconds,
    )
    return accepted.run_id, claimed.version


def _stale_running(env, *, owner="worker-a", client_request_id="req-orphan",
                   expired_seconds=120):
    """模拟「进程 A 写了 running 后消失」：lease 早已过期，没人再碰这一行。"""
    run_id, _version = _claim(
        env, client_request_id=client_request_id, owner=owner)
    env.set_lease(run_id, datetime.utcnow() - timedelta(seconds=expired_seconds))
    return run_id


# ══════════════════════════════════════════════════════════════════════════
# ① Store 层：running 的孤儿回收（新增函数，可被测试直接调用）
# ══════════════════════════════════════════════════════════════════════════


def test_reclaim_expired_lease_running_row_becomes_unknown(env):
    """lease 过期 + 无人认领 ⇒ 写 unknown 终态（不是 succeeded），并释放 lease。"""
    run_id = _stale_running(env, owner="worker-a")
    before = env.row(run_id)
    assert before["state"] == "running"

    report = env.store.reclaim_orphaned_runs(stale_before=datetime.utcnow())

    assert report.run_ids == (run_id,)
    row = env.row(run_id)
    assert row["state"] == "unknown"
    assert row["outcome"] == "unknown"
    assert row["error_code"] == "orphaned_lease_expired"
    assert row["finished_at"] is not None
    assert row["lease_owner"] is None
    assert row["lease_until"] is None
    assert row["version"] == before["version"] + 1, "回收是一次状态转移，version 单调 +1"
    assert row["outcome"] != "succeeded", "崩溃的 run 绝不伪装成功"

    # 幂等：同一批再扫一次不会二次改行（终态已不在 running 候选集里）
    again = env.store.reclaim_orphaned_runs(stale_before=datetime.utcnow())
    assert again.run_ids == ()
    assert env.row(run_id)["version"] == row["version"]


def test_reclaim_keeps_live_lease_untouched(env):
    """负对照：lease 仍有效 ⇒ 不回收、不改行（活着的 run 不能被误杀）。"""
    run_id, version = _claim(env, owner="worker-a", lease_seconds=600.0)

    report = env.store.reclaim_orphaned_runs(stale_before=datetime.utcnow())

    assert report.run_ids == ()
    row = env.row(run_id)
    assert row["state"] == "running"
    assert row["version"] == version
    assert row["lease_owner"] == "worker-a"
    assert row["lease_until"] is not None


def test_reclaim_skips_excluded_owner(env):
    """本进程自己的 owner 即使 lease 过期也不在回收范围内（exclude_owner）。"""
    run_id = _stale_running(env, owner="worker-self")

    report = env.store.reclaim_orphaned_runs(
        stale_before=datetime.utcnow(), exclude_owner="worker-self")

    assert report.run_ids == ()
    assert env.row(run_id)["state"] == "running"


def test_reclaim_does_not_touch_waiting_or_cancel_requested(env):
    """回收只针对 ``running``：waiting_approval / cancel_requested 各有显式结清路径。"""
    waiting_id, version = _claim(env, client_request_id="req-waiting")
    env.store.enter_waiting_approval(
        run_id=waiting_id, expected_version=version, owner="worker-a")

    cancel_id, version = _claim(env, client_request_id="req-cancel")
    env.store.request_cancel_run(
        run_id=cancel_id, expected_version=version, owner="worker-a",
        reason="user_cancel")

    report = env.store.reclaim_orphaned_runs(stale_before=datetime.utcnow())

    assert report.run_ids == ()
    assert env.row(waiting_id)["state"] == "waiting_approval"
    assert env.row(cancel_id)["state"] == "cancel_requested"


def test_reclaim_unparsable_owner_falls_back_to_lease(env):
    """旧格式 owner（无法判定进程）只看 lease 过期，不猜、不抢。"""
    run_id = _stale_running(env, owner="worker-a")

    report = env.store.reclaim_orphaned_runs(
        stale_before=datetime.utcnow(),
        owner_is_alive=lambda _owner: None,  # 无法判定
    )

    assert report.run_ids == (run_id,)
    assert env.row(run_id)["state"] == "unknown"


def test_reclaim_dead_owner_can_be_reaped_before_lease_expiry(env):
    """owner 进程已不存在 ⇒ lease 未过期也可回收（进程崩溃后不必再等一个 lease）。"""
    run_id, _version = _claim(
        env, owner=_owner(424242, "crashed"), lease_seconds=600.0)

    report = env.store.reclaim_orphaned_runs(
        stale_before=datetime.utcnow(),
        owner_is_alive=lambda _owner: False,
    )

    assert report.run_ids == (run_id,)
    row = env.row(run_id)
    assert row["state"] == "unknown"
    assert row["error_code"] == "owner_process_gone"
    assert row["finished_at"] is not None


# ══════════════════════════════════════════════════════════════════════════
# ② Store 层：心跳续租（不推进 version）
# ══════════════════════════════════════════════════════════════════════════


def test_renew_lease_extends_window_without_version_bump(env):
    """续租只延长 lease_until：version 不变（否则 finish/审批的 CAS 会被心跳打飞）。"""
    run_id, version = _claim(env, owner="worker-a", lease_seconds=1.0)
    env.set_lease(run_id, datetime.utcnow() - timedelta(seconds=5))
    assert env.row(run_id)["lease_until"] < datetime.utcnow()

    renewed = env.store.renew_lease(
        run_id=run_id, owner="worker-a", lease_seconds=60.0)

    assert renewed is True
    row = env.row(run_id)
    assert row["state"] == "running"
    assert row["version"] == version, "续租不是状态转移"
    assert row["lease_until"] > datetime.utcnow()
    assert row["lease_owner"] == "worker-a"

    # 续租后回收不会再把这条活着的 run 收掉
    assert env.store.reclaim_orphaned_runs(
        stale_before=datetime.utcnow()).run_ids == ()
    # 正常终态仍可写（version 未被续租改动）
    finished = env.store.finish_run(
        run_id=run_id, expected_version=version, owner="worker-a",
        outcome="succeeded", history_persisted=True,
    )
    assert finished.applied is True


def test_renew_lease_rejects_foreign_owner_and_non_running(env):
    """续租是持有者行为：owner 不符 / 已终态一律 False，且不改行。"""
    run_id, version = _claim(env, owner="worker-a", lease_seconds=60.0)

    assert env.store.renew_lease(
        run_id=run_id, owner="worker-b", lease_seconds=60.0) is False
    assert env.row(run_id)["version"] == version

    env.store.finish_run(
        run_id=run_id, expected_version=version, owner="worker-a",
        outcome="succeeded", history_persisted=True,
    )
    finished_row = env.row(run_id)
    assert env.store.renew_lease(
        run_id=run_id, owner="worker-a", lease_seconds=60.0) is False
    assert env.row(run_id)["state"] == finished_row["state"]
    assert env.row(run_id)["version"] == finished_row["version"]


# ══════════════════════════════════════════════════════════════════════════
# ③ Supervisor 层：启动回收（进程 B 启动后收掉进程 A 的幽灵）
# ══════════════════════════════════════════════════════════════════════════


def test_startup_reclaim_turns_orphan_running_into_unknown(env):
    """进程 A 写 running 后消失 → 进程 B 启动时收成 unknown（先红的核心断言）。"""
    run_id = _stale_running(env, owner=_owner(424242, "dead"))

    sup_b = _supervisor(env, owner=_owner(os.getpid(), "process-b"))
    report = sup_b.reclaim_orphans_on_startup()

    assert run_id in report.run_ids
    row = env.row(run_id)
    assert row["state"] == "unknown"
    assert row["outcome"] == "unknown"
    assert row["finished_at"] is not None, "回收必须写终态时间"
    assert row["lease_owner"] is None
    assert row["lease_until"] is None

    # 旧 owner 事后写终态不会把 unknown 伪装成 succeeded
    with pytest.raises(es.TerminalAlreadySet):
        env.store.finish_run(
            run_id=run_id, expected_version=row["version"], owner=_owner(424242, "dead"),
            outcome="succeeded", history_persisted=True,
        )


def test_startup_reclaim_leaves_live_run_alone(env):
    """负对照：lease 有效 + owner 进程就是本进程 ⇒ 启动回收不碰，run 照常完成。"""
    run_id, version = _claim(
        env, owner=_owner(os.getpid(), "process-a"), lease_seconds=600.0)

    sup_b = _supervisor(env, owner=_owner(os.getpid(), "process-b"))
    report = sup_b.reclaim_orphans_on_startup()

    assert report.run_ids == ()
    row = env.row(run_id)
    assert row["state"] == "running"
    assert row["lease_owner"] == _owner(os.getpid(), "process-a")

    finished = env.store.finish_run(
        run_id=run_id, expected_version=version,
        owner=_owner(os.getpid(), "process-a"),
        outcome="succeeded", history_persisted=True,
    )
    assert finished.applied is True


def test_startup_reclaim_reaps_dead_owner_process_with_fresh_lease(env, monkeypatch):
    """owner 进程已不存在 ⇒ 即使 lease 还没过期也立即回收（重启不再等一个 lease）。"""
    import services.run_supervisor as rs

    dead_pid = 424242
    monkeypatch.setattr(
        rs, "_pid_alive",
        lambda pid: False if int(pid) == dead_pid else True,
    )
    run_id, _version = _claim(
        env, owner=_owner(dead_pid, "crashed"), lease_seconds=600.0)

    sup_b = _supervisor(env, owner=_owner(os.getpid(), "process-b"),
                        heartbeat_stale_seconds=3600.0)
    report = sup_b.reclaim_orphans_on_startup()

    assert run_id in report.run_ids
    row = env.row(run_id)
    assert row["state"] == "unknown"
    assert row["error_code"] == "owner_process_gone"
    assert row["finished_at"] is not None


def test_startup_reclaim_is_safe_without_agent_runs_table(env):
    """缺表（未跑 r4 expand）时启动回收不抛错、不阻塞启动。"""
    from sqlalchemy import text

    with env.engine.begin() as conn:
        conn.execute(text("DROP TABLE agent_runs"))

    sup_b = _supervisor(env, owner=_owner(os.getpid(), "process-b"))
    report = sup_b.reclaim_orphans_on_startup()

    assert report.run_ids == ()


# ══════════════════════════════════════════════════════════════════════════
# ④ 心跳：活着的 run 不会被回收误杀
# ══════════════════════════════════════════════════════════════════════════


def test_heartbeat_renews_lease_while_run_is_running(env):
    """执行中每 tick 续租：lease 单调前移、version 不动、回收不命中。"""
    accepted = env.accept(client_request_id="req-heartbeat")

    async def _scenario():
        gate = asyncio.Event()

        async def _factory():
            yield _sse("start", {"run_id": accepted.run_id})
            await gate.wait()
            yield _sse("done", {
                "run_id": accepted.run_id, "outcome": "succeeded",
                "history_persisted": True,
            })

        sup = _supervisor(
            env,
            owner=_owner(os.getpid(), "hb-runner"),
            lease_seconds=0.3,
            heartbeat_interval=0.05,
            heartbeat_stale_seconds=0.2,
        )
        started = sup.start(accepted.run_id, factory=_factory)
        assert started.started is True

        await asyncio.sleep(0.12)
        first = env.row(accepted.run_id)
        assert first["state"] == "running"
        first_lease = first["lease_until"]
        version = first["version"]

        await asyncio.sleep(0.15)   # 越过 lease(0.3) 的一半以上，且已有多次续租
        mid = env.row(accepted.run_id)
        assert mid["version"] == version, "续租不得推进 version"
        assert mid["lease_until"] > first_lease, "心跳必须把 lease 单调续到未来"

        # 心跳活着 ⇒ 即便阈值只有 0.2s，回收也收不到它
        assert sup.reclaim_orphans().run_ids == ()
        assert env.row(accepted.run_id)["state"] == "running"

        gate.set()
        final = await sup.wait(accepted.run_id, timeout=5)
        assert final is not None and final["outcome"] == "succeeded"
        row = env.row(accepted.run_id)
        assert row["state"] == "succeeded"
        assert row["finished_at"] is not None

    asyncio.run(_scenario())


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 周期 reaper（lifespan 低频任务）
# ══════════════════════════════════════════════════════════════════════════


def test_reaper_loop_reclaims_stale_foreign_run_periodically(env):
    """reaper_loop 低频扫 running：别人的过期行被收成 unknown。"""
    run_id = _stale_running(env, owner=_owner(424242, "gone"))

    async def _scenario():
        sup = _supervisor(
            env,
            owner=_owner(os.getpid(), "reaper-owner"),
            heartbeat_stale_seconds=0.0,
            reap_interval=0.02,
        )
        task = asyncio.create_task(sup.reaper_loop())
        try:
            for _ in range(100):
                await asyncio.sleep(0.02)
                if env.row(run_id)["state"] != "running":
                    break
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        row = env.row(run_id)
        assert row["state"] == "unknown"
        assert row["finished_at"] is not None
        assert row["error_code"] == "orphaned_lease_expired"

    asyncio.run(_scenario())


def test_reaper_loop_does_not_reap_own_running_run(env):
    """reaper 不回收本 supervisor 正在执行的 run（exclude_owner）。"""
    accepted = env.accept(client_request_id="req-reaper-own")

    async def _scenario():
        gate = asyncio.Event()

        async def _factory():
            yield _sse("start", {"run_id": accepted.run_id})
            await gate.wait()
            yield _sse("done", {
                "run_id": accepted.run_id, "outcome": "succeeded",
                "history_persisted": True,
            })

        sup = _supervisor(
            env,
            owner=_owner(os.getpid(), "reaper-self"),
            heartbeat_stale_seconds=0.0,
            reap_interval=0.02,
            # 故意让心跳很慢：回收是否误杀，取决于 exclude_owner 而不是心跳运气
            heartbeat_interval=30.0,
        )
        assert sup.start(accepted.run_id, factory=_factory).started is True
        await asyncio.sleep(0.15)

        assert env.row(accepted.run_id)["state"] == "running"
        assert sup.reclaim_orphans().run_ids == ()

        gate.set()
        final = await sup.wait(accepted.run_id, timeout=5)
        assert final is not None and final["outcome"] == "succeeded"

    asyncio.run(_scenario())


def test_start_reaper_spawns_on_runtime_tasks(env):
    """lifespan 接线：start_reaper 通过本 app 的 TaskSupervisor 起低频任务（无新路由）。"""
    from app_runtime import TaskSupervisor
    from services.run_supervisor import SUPERVISOR_CONFIG_KEY, start_reaper

    async def _scenario():
        sup = _supervisor(
            env,
            owner=_owner(os.getpid(), "reaper-wired"),
            heartbeat_stale_seconds=0.0,
            reap_interval=0.02,
        )
        runtime = SimpleNamespace(
            config={SUPERVISOR_CONFIG_KEY: sup},
            tasks=TaskSupervisor(),
        )
        task = start_reaper(runtime)
        assert task is not None and not task.done()
        await runtime.tasks.shutdown()   # 由本 app 的 TaskSupervisor 统一收尾

    asyncio.run(_scenario())


def test_default_stale_threshold_is_above_lease(env):
    """默认阈值必须略大于 lease（否则启动回收会误杀刚 claim 的活 run）。"""
    sup = _supervisor(env, owner=_owner(os.getpid(), "threshold"))
    assert sup.lease_seconds > 0
    assert sup.heartbeat_stale_seconds > sup.lease_seconds


# ══════════════════════════════════════════════════════════════════════════
# ⑥ owner 进程存活判定（「owner 进程已不存在」这条回收依据的真实性）
# ══════════════════════════════════════════════════════════════════════════


def test_owner_process_alive_distinguishes_live_and_gone_processes():
    """真实起/停一个子进程：活着 ⇒ True，已退出 ⇒ False，旧格式 owner ⇒ None（不猜）。"""
    import subprocess

    from services.run_supervisor import owner_process_alive

    host = socket.gethostname()
    assert owner_process_alive(_owner(os.getpid())) is True
    assert owner_process_alive("worker-a") is None, "旧格式 owner 无法判定，不得猜"
    assert owner_process_alive("runner:some-other-host:123:tok") is None, (
        "跨机器无法判定，交给 lease 过期"
    )

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(0.05)"])
    try:
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
    assert owner_process_alive(f"runner:{host}:{child.pid}:gone") is False
