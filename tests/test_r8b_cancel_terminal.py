r"""R8b commit1 —— ``cancel_requested`` 的显式终态 + waiting 的 lease 过期接管。

背景（R8a / R5c 交接的两处欠账）
--------------------------------
1. ``request_cancel_run`` 只记录「取消请求」，不写终态；``finish_run`` 的前置仍是
   ``state=running``，因此 run 取消后会**永远停在** ``cancel_requested``。
   R5c 的 supervisor 遇到 ``state != running`` 直接跳过（诚实，但账没结清）。
2. R8a 进入 ``waiting_approval`` 时释放 DB lease，跨 owner 接管没有显式入口；
   既不能放宽 ``resume_waiting_approval`` 的 owner 条件，又不能让等待中的 run 在
   原 worker 崩溃后卡死。

本文件锁定 commit1 的契约：

* ``finish_cancel_run``：**只**允许 ``cancel_requested → cancelled | unknown``；
  条件 UPDATE（state + expected_version）+ version 单调；重复结清（同 outcome）幂等
  （``applied=False``、不改 version）；不同 outcome ⇒ ``TerminalAlreadySet``；
  非 ``cancel_requested``（running/queued/终态）一律拒绝。
* ``reclaim_waiting_approval``：**只**在 lease 过期（``lease_until`` 为空或早于
  调用方给的 cutoff）时接管 ``waiting_approval``，并把 ``fencing_version`` +1、
  owner 换成新 worker、version +1；lease 未过期 ⇒ ``LeaseInvalid``，不接管、不改行。
  ``resume_waiting_approval`` 的 owner 条件**逐字不变**（本文件用负面断言锁定）。
* supervisor 在确认执行停止后调用 ``finish_cancel_run``：取消请求被外部写入的 run
  由 Runner 结清为 cancelled / unknown，**绝不**伪装 succeeded。

只给 SQLite 条件 UPDATE + 单进程 asyncio 证据；MySQL 行锁 / 真并发 / 多 worker
属未验证层，本文件不宣称已验。
"""

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from models.orm import Base, load_all_models  # noqa: E402
from models.agent_execution import AgentRun  # noqa: E402
from services import execution_store as es  # noqa: E402

pytestmark = pytest.mark.unit


# ══════════════════════════════════════════════════════════════════════════
# 夹具：临时 SQLite + 模块级 SessionLocal 指向它（§A.7 的当前绑定规则）
# ══════════════════════════════════════════════════════════════════════════


class _Env:
    def __init__(self, engine, SessionFactory):
        self.engine = engine
        self.SessionFactory = SessionFactory
        self.store = es.ExecutionStore(SessionFactory)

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


@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r8b_cancel.sqlite'}",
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


def _claim(env, *, client_request_id="req-r8b-1", owner="worker-a"):
    """accept → claim，返回 (run_id, claim 后的 version)。"""
    accepted = env.store.accept_run(
        user_id="42",
        agent_hash="abcd1234",
        channel="web",
        client_request_id=client_request_id,
        request_payload={"message": "hi"},
        session_id="s-r8b",
    )
    claimed = env.store.claim_run(
        run_id=accepted.run_id, expected_version=1, owner=owner,
        lease_seconds=60.0,
    )
    return accepted.run_id, claimed.version


def _cancel_requested(env, *, owner="worker-a"):
    """accept → claim → request_cancel，返回 (run_id, cancel_requested 后的 version)。"""
    run_id, version = _claim(env, owner=owner)
    cancelled = env.store.request_cancel_run(
        run_id=run_id, expected_version=version, owner=owner, reason="user_cancel",
    )
    assert cancelled.applied is True
    return run_id, env.row(run_id)["version"]


# ══════════════════════════════════════════════════════════════════════════
# ① cancel_requested → cancelled：显式结清
# ══════════════════════════════════════════════════════════════════════════


def test_finish_cancel_writes_cancelled_terminal(env):
    run_id, version = _cancel_requested(env)
    row = env.row(run_id)
    assert row["state"] == "cancel_requested"
    assert row["outcome"] is None

    result = env.store.finish_cancel_run(
        run_id=run_id, outcome=es.CANCELLED, error_code="cancel_requested",
        owner="worker-a", expected_version=version,
    )
    assert result.applied is True
    assert result.idempotent is False
    assert result.state == "cancelled"
    assert result.outcome == "cancelled"
    assert result.version == version + 1, "version 单调 +1"

    row = env.row(run_id)
    assert row["state"] == "cancelled"
    assert row["outcome"] == "cancelled"
    assert row["error_code"] == "cancel_requested"
    assert row["version"] == version + 1
    assert row["finished_at"] is not None
    assert row["lease_owner"] is None and row["lease_until"] is None

    # 结清后不会被任何取消/恢复路径改写回运行态
    again = env.store.request_cancel_run(run_id=run_id)
    assert again.applied is False
    assert env.row(run_id)["state"] == "cancelled"


def test_finish_cancel_unknown_is_also_allowed(env):
    """无法确认停止 ⇒ unknown（不假装 cancelled）。"""
    run_id, version = _cancel_requested(env)
    result = env.store.finish_cancel_run(
        run_id=run_id, outcome=es.UNKNOWN, error_code="cancelled_after_effect",
        owner="worker-a", expected_version=version,
    )
    assert result.applied is True
    row = env.row(run_id)
    assert row["state"] == "unknown"
    assert row["outcome"] == "unknown"
    assert row["error_code"] == "cancelled_after_effect"


# ══════════════════════════════════════════════════════════════════════════
# ② 重复结清幂等 / 不同 outcome 拒绝
# ══════════════════════════════════════════════════════════════════════════


def test_finish_cancel_is_idempotent_for_same_outcome(env):
    run_id, version = _cancel_requested(env)
    first = env.store.finish_cancel_run(
        run_id=run_id, outcome=es.CANCELLED, owner="worker-a",
        expected_version=version,
    )
    assert first.applied is True

    again = env.store.finish_cancel_run(
        run_id=run_id, outcome=es.CANCELLED, owner="worker-a",
        expected_version=version,          # 过期版本也必须按幂等命中处理
    )
    assert again.applied is False
    assert again.idempotent is True
    assert again.version == first.version, "幂等重放不改 version"
    assert env.row(run_id)["version"] == first.version

    # 不同 outcome 覆盖 ⇒ TerminalAlreadySet，绝不改已落库终态
    with pytest.raises(es.TerminalAlreadySet):
        env.store.finish_cancel_run(
            run_id=run_id, outcome=es.UNKNOWN, owner="worker-a",
            expected_version=first.version,
        )
    assert env.row(run_id)["state"] == "cancelled"


def test_finish_cancel_rejects_non_cancel_requested_state(env):
    """running / queued / 其它终态都不得走 finish_cancel_run（前置严格）。"""
    run_id, version = _claim(env, client_request_id="req-r8b-running")
    with pytest.raises(es.InvalidTransition):
        env.store.finish_cancel_run(
            run_id=run_id, outcome=es.CANCELLED, owner="worker-a",
            expected_version=version,
        )
    row = env.row(run_id)
    assert row["state"] == "running", "被拒的结清不得改 state"
    assert row["version"] == version, "被拒的结清不得改 version"

    queued = env.store.accept_run(
        user_id="42", agent_hash="abcd1234", channel="web",
        client_request_id="req-r8b-queued", request_payload={"m": 2},
    )
    with pytest.raises(es.InvalidTransition):
        env.store.finish_cancel_run(
            run_id=queued.run_id, outcome=es.CANCELLED, owner="worker-a",
            expected_version=1,
        )
    assert env.row(queued.run_id)["state"] == "queued"

    # finished_run 的终态也不接受 cancel 结清（不覆盖已完成的结果）
    finished = env.store.finish_run(
        run_id=run_id, expected_version=version, owner="worker-a",
        outcome=es.SUCCEEDED,
    )
    assert finished.applied is True
    with pytest.raises(es.TerminalAlreadySet):
        env.store.finish_cancel_run(
            run_id=run_id, outcome=es.CANCELLED, owner="worker-a",
            expected_version=finished.version,
        )
    assert env.row(run_id)["state"] == "succeeded"


def test_finish_cancel_rejects_illegal_outcome(env):
    run_id, version = _cancel_requested(env)
    for outcome in (es.SUCCEEDED, es.FAILED, es.PARTIAL, "bogus"):
        with pytest.raises(es.ExecutionStoreError):
            env.store.finish_cancel_run(
                run_id=run_id, outcome=outcome, owner="worker-a",
                expected_version=version,
            )
    row = env.row(run_id)
    assert row["state"] == "cancel_requested", "非法 outcome 不得改行"
    assert row["version"] == version


# ══════════════════════════════════════════════════════════════════════════
# ③ reclaim：只在 lease 过期时接管，bump fencing_version
# ══════════════════════════════════════════════════════════════════════════


def test_reclaim_requires_expired_lease(env):
    run_id, version = _claim(env, client_request_id="req-r8b-reclaim-live")
    entered = env.store.enter_waiting_approval(
        run_id=run_id, expected_version=version, owner="worker-a")
    waiting_version = entered.version
    now = datetime.utcnow()

    # 模拟「上一个 worker 的 lease 仍然有效」：未过期 ⇒ 拒绝接管，不改任何字段
    env.set_lease(run_id, now + timedelta(seconds=60))
    with pytest.raises(es.LeaseInvalid):
        env.store.reclaim_waiting_approval(
            run_id=run_id, lease_expired_before=now, new_owner="worker-b",
        )
    row = env.row(run_id)
    assert row["state"] == "waiting_approval"
    assert row["version"] == waiting_version
    assert row["lease_owner"] == "worker-a"
    assert row["fencing_version"] == 1

    # lease 已过期 ⇒ 允许接管
    env.set_lease(run_id, now - timedelta(seconds=120))
    reclaimed = env.store.reclaim_waiting_approval(
        run_id=run_id, lease_expired_before=now, new_owner="worker-b",
    )
    assert reclaimed.applied is True
    assert reclaimed.state == es.RUNNING
    assert reclaimed.version == waiting_version + 1
    assert reclaimed.lease_owner == "worker-b"
    assert reclaimed.lease_until is not None

    row = env.row(run_id)
    assert row["state"] == "running"
    assert row["lease_owner"] == "worker-b"
    assert row["version"] == waiting_version + 1, "version 单调 +1"


def test_reclaim_without_live_lease_is_allowed_and_bumps_fencing(env):
    """R8a 进入 waiting 时释放 lease（lease_until=NULL）⇒ 无有效 lease 可接管。"""
    run_id, version = _claim(env, client_request_id="req-r8b-reclaim-null")
    entered = env.store.enter_waiting_approval(
        run_id=run_id, expected_version=version, owner="worker-a")
    assert env.row(run_id)["lease_until"] is None
    assert env.row(run_id)["fencing_version"] == 1

    reclaimed = env.store.reclaim_waiting_approval(
        run_id=run_id, lease_expired_before=datetime.utcnow(),
        new_owner="worker-b",
    )
    assert reclaimed.applied is True
    row = env.row(run_id)
    assert row["fencing_version"] == 2, "接管必须 bump fencing_version（旧 owner 写入失效）"
    assert row["lease_owner"] == "worker-b"

    # 旧 owner 的 resume 被拒（owner/version 条件没有因为 reclaim 被放宽）：
    # 旧版本 ⇒ StaleVersion；拿当前版本但 owner 不符 ⇒ LeaseInvalid。
    with pytest.raises(es.StaleVersion):
        env.store.resume_waiting_approval(
            run_id=run_id, expected_version=entered.version, owner="worker-a")
    with pytest.raises(es.LeaseInvalid):
        env.store.resume_waiting_approval(
            run_id=run_id, expected_version=row["version"], owner="worker-a")

    # 新 owner 可以正常结清终态（单写者交接完成）
    finished = env.store.finish_run(
        run_id=run_id, expected_version=row["version"], owner="worker-b",
        outcome=es.SUCCEEDED,
    )
    assert finished.applied is True
    assert env.row(run_id)["state"] == "succeeded"


def test_reclaim_rejects_non_waiting_states(env):
    # running（非 waiting）⇒ 拒绝
    run_id, version = _claim(env, client_request_id="req-r8b-reclaim-running")
    with pytest.raises(es.InvalidTransition):
        env.store.reclaim_waiting_approval(
            run_id=run_id, lease_expired_before=datetime.utcnow(),
            new_owner="worker-b",
        )
    assert env.row(run_id)["state"] == "running"
    assert env.row(run_id)["version"] == version

    # cancel_requested 优先：不得被接管回 running
    cancel_id, cancel_version = _cancel_requested(
        env, owner="worker-a")
    with pytest.raises(es.InvalidTransition):
        env.store.reclaim_waiting_approval(
            run_id=cancel_id, lease_expired_before=datetime.utcnow(),
            new_owner="worker-b",
        )
    row = env.row(cancel_id)
    assert row["state"] == "cancel_requested"
    assert row["version"] == cancel_version
    assert row["lease_owner"] == "worker-a", "被拒的接管不得换 owner"

    # 终态 ⇒ 拒绝
    finished = env.store.finish_cancel_run(
        run_id=cancel_id, outcome=es.CANCELLED, owner="worker-a",
        expected_version=cancel_version,
    )
    with pytest.raises(es.InvalidTransition):
        env.store.reclaim_waiting_approval(
            run_id=cancel_id, lease_expired_before=datetime.utcnow(),
            new_owner="worker-c",
        )
    assert env.row(cancel_id)["version"] == finished.version


# ══════════════════════════════════════════════════════════════════════════
# ④ supervisor：确认停止后结清 cancel_requested（不再停在取消请求态）
# ══════════════════════════════════════════════════════════════════════════


def _sse(event, payload):
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _supervisor(**kwargs):
    from services.run_supervisor import RunSupervisor

    return RunSupervisor(**kwargs)


def test_supervisor_closes_externally_cancelled_run(env):
    """外部写入 cancel_requested 后，Runner 停止 → cancelled，不再悬挂。"""

    async def _scenario():
        accepted = env.store.accept_run(
            user_id=7, agent_hash="abcd", channel="web",
            client_request_id="req-r8b-sup-1",
            request_payload={"content": "hi"}, session_id="sess-r8b",
        )
        sup = _supervisor()
        release = asyncio.Event()
        state = {}

        async def _factory():
            yield _sse("token", {"content": "he"})
            await release.wait()
            # 取消请求已由外部写入；生成器按取消语义收尾
            yield _sse("done", {
                "run_id": accepted.run_id,
                "outcome": "cancelled",
                "error_code": "cancel_requested",
                "history_persisted": False,
            })

        try:
            started = sup.start(accepted.run_id, factory=_factory, expected_version=1)
            assert started.started is True, started
            await asyncio.sleep(0)
            row = env.row(accepted.run_id)
            assert row["state"] == "running"

            # 外部（审批取消 / 用户取消）写 cancel_requested：只记请求，不写终态
            state["cancel"] = env.store.request_cancel_run(
                run_id=accepted.run_id, expected_version=row["version"], owner=sup.owner_id,
            )
            assert state["cancel"].applied is True
            assert env.row(accepted.run_id)["state"] == "cancel_requested"

            release.set()
            final = await sup.wait(accepted.run_id, timeout=5)
            assert final is not None

            row = env.row(accepted.run_id)
            assert row["state"] == "cancelled", (
                "Runner 确认停止后必须显式结清 cancel_requested，不能停在取消请求态")
            assert row["outcome"] == "cancelled"
            assert row["finished_at"] is not None
            assert row["lease_owner"] is None
        finally:
            await sup.shutdown()

    asyncio.run(_scenario())


def test_supervisor_never_reports_succeeded_for_cancel_requested_run(env):
    """取消请求已写入后，即便生成器发了 succeeded，账本也不得宣称成功。"""

    async def _scenario():
        accepted = env.store.accept_run(
            user_id=7, agent_hash="abcd", channel="web",
            client_request_id="req-r8b-sup-2",
            request_payload={"content": "hi"}, session_id="sess-r8b",
        )
        sup = _supervisor()
        release = asyncio.Event()

        async def _factory():
            await release.wait()
            yield _sse("done", {
                "run_id": accepted.run_id,
                "outcome": "succeeded",
                "history_persisted": True,
            })

        try:
            started = sup.start(accepted.run_id, factory=_factory, expected_version=1)
            assert started.started is True, started
            await asyncio.sleep(0)
            row = env.row(accepted.run_id)
            env.store.request_cancel_run(
                run_id=accepted.run_id, expected_version=row["version"], owner=sup.owner_id,
            )
            release.set()
            await sup.wait(accepted.run_id, timeout=5)

            row = env.row(accepted.run_id)
            assert row["state"] in {"cancelled", "unknown"}
            assert row["outcome"] != "succeeded", (
                "cancel_requested 的终态只能是 cancelled/unknown")
            assert row["state"] != "cancel_requested", "不得停在取消请求态"
        finally:
            await sup.shutdown()

    asyncio.run(_scenario())
