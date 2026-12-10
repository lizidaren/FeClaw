r"""R4 持久执行账本验收（SQLite 可验证部分）。

对应委派验收清单：
  ① 两个并发相同 ID 只有一个 run 且 commit 前模型调用次数为 0
  ② queued→running 只有一个 claim、stale version 被拒
  ③ 两个 worker 完成写只有一个生效、终态幂等
  ④ by-request 查询命中且 scope 严格
  ⑤ 新表由 load_all_models(strict=True) / init_db() 建出且 Base.metadata 现有 24 表逐表不变
  ⑥ migration --plan 不写库、--apply 仅加目标结构
  ⑦ 负对照（绕过 claim 直接写终态必须被拒；破坏唯一键必须变红）
额外：C3 状态词汇、AgentRun 不含第三份正文、ToolInvocation 不按参数 hash 去重、
      unknown 不自动重放 / 终态不回退、同 ID 异 payload 冲突。

真实 MySQL 行锁/CAS（`SELECT ... FOR UPDATE` / 真并发唯一约束）属 ``-m mysql`` 层，
本文件用 SQLite + 真线程 + 条件 UPDATE(rowcount) + 数据库唯一约束给出「单写者」证据，
**不宣称**已覆盖 MySQL 行锁。生产迁移未跑、流量未接。
"""

import os
import subprocess
import sys
import threading
import uuid

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, event, inspect, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from models.orm import Base, load_all_models  # noqa: E402
from models.agent_execution import AgentRun, ToolInvocation  # noqa: E402
from services import execution_store as es  # noqa: E402

# orm.py 里 24 个主 Base ORM 类对应的表名（冻结基线，用于「逐表不变」对账）。
_ORM_24_TABLES = (
    "users", "user_links", "user_workspace", "wechat_binding", "wechat_messages",
    "uploaded_files", "file_permissions", "agent_config", "agent_usage_log",
    "conversation_sessions", "scheduled_tasks", "user_points", "llm_stats",
    "share_mappings", "share_references", "static_sites", "static_site_usage",
    "static_site_visit_logs", "chat_history", "vocabulary_words", "system_config",
    "sandbox_tokens", "agent_templates", "schema_version",
)


# ── 测试夹具（自带 SQLite，不复用 conftest.real_db / 不 patch sys.modules）──────

def _new_engine(path):
    return create_engine(
        f"sqlite:///{path}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )


def _init_all(engine):
    """全新库：按生产语义 load_all_models(strict=True) + create_all，并置 WAL 便于真并发读。"""
    load_all_models(strict=True)
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


class _Env:
    def __init__(self, engine, SessionFactory, store):
        self.engine = engine
        self.SessionFactory = SessionFactory
        self.store = store


@pytest.fixture()
def env(tmp_path):
    engine = _new_engine(tmp_path / "exec.sqlite")
    SessionFactory = _init_all(engine)
    store = es.ExecutionStore(SessionFactory)
    try:
        yield _Env(engine, SessionFactory, store)
    finally:
        engine.dispose()


def _count_runs(env):
    with env.SessionFactory() as s:
        return s.query(AgentRun).count()


def _row(env, run_id):
    with env.SessionFactory() as s:
        run = s.query(AgentRun).filter(AgentRun.run_id == run_id).one_or_none()
        if run is None:
            return None
        return {c.name: getattr(run, c.name) for c in AgentRun.__table__.columns}


def _snapshot_tables(engine):
    insp = inspect(engine)
    return {t: [c["name"] for c in insp.get_columns(t)]
            for t in insp.get_table_names()}


def _parallel(fa, fb):
    """两个真线程同起（Barrier），各自函数自行捕获领域异常作为结果返回。"""
    barrier = threading.Barrier(2)
    out, errs = [], []

    def wrap(fn):
        try:
            barrier.wait(timeout=10)
            out.append(fn())
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    t1 = threading.Thread(target=wrap, args=(fa,))
    t2 = threading.Thread(target=wrap, args=(fb,))
    t1.start()
    t2.start()
    t1.join(15)
    t2.join(15)
    assert not t1.is_alive() and not t2.is_alive(), "并发线程超时"
    assert not errs, f"并发线程出现未预期异常: {errs}"
    return out


class _Spy:
    """模型/副作用网关 spy：accept_run 事务内绝不能调用它。"""

    def __init__(self):
        self.calls = []

    def invoke(self, *args, **kwargs):
        self.calls.append((args, kwargs))


# ── ① 两个并发相同 ID 只有一个 run 且 commit 前模型调用次数为 0 ─────────────

def test_concurrent_accept_only_one_run_and_no_model_in_accept_txn(env):
    spy = _Spy()
    committed = []
    visibility = []

    def on_committed(result):
        # on_committed 是「commit 之后」的调度 seam：此时用全新 session 应能查到已提交的 run
        committed.append(result)
        with env.SessionFactory() as check:
            visibility.append(
                check.query(AgentRun).filter(AgentRun.run_id == result.run_id).first() is not None
            )

    def accept():
        return env.store.accept_run(
            user_id="u1", agent_hash="abcd", channel="web",
            client_request_id="req-1", request_payload={"q": "hello"},
            model_gateway=spy, on_committed=on_committed,
        )

    results = _parallel(accept, accept)

    assert _count_runs(env) == 1                       # 并发相同 ID 只有一个 run
    assert len(results) == 2
    assert {r.run_id for r in results} == {results[0].run_id}   # 两个请求都解析到同一 run
    assert sum(1 for r in results if r.created) == 1   # 恰好一个真正新建
    # §5.3 #3/#6：接受事务内零模型调用（commit 前模型调用次数为 0）
    assert len(spy.calls) == 0
    # 只有赢家在 commit 之后调度一次（重复请求不重跑）
    assert len(committed) == 1
    assert visibility == [True]                        # 调度发生在 commit 之后（run 已可见）


def test_accept_same_payload_idempotent_different_payload_conflict(env):
    """C4：同 ID 同 payload 幂等命中；同 ID 异 payload 抛冲突（流前 409 的领域信号）。"""
    a = env.store.accept_run(
        user_id="u1", agent_hash="abcd", channel="web",
        client_request_id="req-k", request_payload={"q": "v1"},
    )
    b = env.store.accept_run(
        user_id="u1", agent_hash="abcd", channel="web",
        client_request_id="req-k", request_payload={"q": "v1"},
    )
    assert a.created is True and b.created is False
    assert a.run_id == b.run_id
    assert _count_runs(env) == 1

    with pytest.raises(es.RequestConflict):
        env.store.accept_run(
            user_id="u1", agent_hash="abcd", channel="web",
            client_request_id="req-k", request_payload={"q": "v2"},
        )
    assert _count_runs(env) == 1

    # NULL client_request_id 的内部 run 不去重（MySQL/SQLite 唯一键 NULL 规则）
    n1 = env.store.accept_run(user_id="u1", agent_hash="abcd", channel="web",
                              client_request_id=None)
    n2 = env.store.accept_run(user_id="u1", agent_hash="abcd", channel="web",
                              client_request_id=None)
    assert n1.run_id != n2.run_id and n1.created and n2.created


# ── ② queued→running 只有一个 claim、stale version 被拒 ────────────────────

def test_single_claim_and_stale_version_rejected(env):
    r = env.store.accept_run(user_id="u1", agent_hash="abcd", channel="web",
                             client_request_id="req-claim")

    def claim(owner):
        try:
            return ("ok", env.store.claim_run(
                run_id=r.run_id, expected_version=1, owner=owner,
                lease_seconds=60, fencing_version=7,
            ))
        except es.ExecutionStoreError as exc:
            return ("rejected", type(exc).__name__)

    out = _parallel(lambda: claim("w1"), lambda: claim("w2"))
    assert sum(1 for o in out if o[0] == "ok") == 1        # 只有一个 claim 成功
    assert sum(1 for o in out if o[0] == "rejected") == 1  # 另一个被拒

    row = _row(env, r.run_id)
    assert row["state"] == "running" and row["version"] == 2
    assert row["lease_owner"] in ("w1", "w2")
    assert row["fencing_version"] == 7 and row["lease_until"] is not None

    # stale version 被拒
    with pytest.raises((es.StaleVersion, es.InvalidTransition)):
        env.store.claim_run(run_id=r.run_id, expected_version=1, owner="w3")
    # version 正确但 state 已是 running（非 queued）→ 仍拒绝，不重复 claim
    with pytest.raises((es.StaleVersion, es.InvalidTransition)):
        env.store.claim_run(run_id=r.run_id, expected_version=2, owner="w3")


# ── ③ 两个 worker 完成写只有一个生效、终态幂等 ─────────────────────────────

def test_two_workers_finish_only_one_effect_and_idempotent(env):
    r = env.store.accept_run(user_id="u1", agent_hash="abcd", channel="web",
                             client_request_id="req-fin")
    env.store.claim_run(run_id=r.run_id, expected_version=1, owner="w1")

    def finish():
        try:
            return env.store.finish_run(
                run_id=r.run_id, expected_version=2, owner="w1",
                outcome="succeeded", history_persisted=True, result_ref="ref://result/1",
            )
        except es.ExecutionStoreError as exc:
            return ("rejected", type(exc).__name__)

    out = _parallel(finish, finish)
    applied = [x for x in out if isinstance(x, es.FinishResult) and x.applied]
    idem = [x for x in out if isinstance(x, es.FinishResult) and x.idempotent]
    assert len(applied) == 1     # 只有一个写者真正生效
    assert len(idem) == 1        # 另一个命中终态幂等，不二次执行

    row = _row(env, r.run_id)
    assert row["state"] == "succeeded" and row["outcome"] == "succeeded"
    assert row["version"] == 3   # version 只递增一次（2→3），不是 4
    assert row["history_persisted"] is True
    assert row["result_ref"] == "ref://result/1"

    # 重放仍幂等、version 不变
    rep = env.store.finish_run(run_id=r.run_id, expected_version=3, owner="w1",
                               outcome="succeeded")
    assert rep.idempotent and not rep.applied
    assert _row(env, r.run_id)["version"] == 3

    # 终态不回退为 running
    with pytest.raises(es.InvalidTransition):
        env.store.claim_run(run_id=r.run_id, expected_version=3, owner="w9")
    # 不同终态覆盖被拒
    with pytest.raises(es.TerminalAlreadySet):
        env.store.finish_run(run_id=r.run_id, expected_version=3, owner="w1",
                             outcome="failed")


# ── ④ by-request 查询命中且 scope 严格 ─────────────────────────────────────

def test_get_by_request_scope_strict(env):
    r = env.store.accept_run(
        user_id="u1", agent_hash="abcd", channel="web",
        client_request_id="req-scope", session_id="sess-1",
        request_payload={"q": "x"},
    )
    hit = env.store.get_by_request(
        user_id="u1", agent_hash="abcd", channel="web", client_request_id="req-scope",
    )
    assert hit is not None
    assert hit.run_id == r.run_id
    assert hit.session_id == "sess-1"
    assert isinstance(hit, es.RunView)   # 只读快照，不是跨 session 的 ORM 对象

    # 四元组任一不符 → None（scope 严格）
    for kwargs in (
        {"user_id": "u2"}, {"agent_hash": "zzzz"},
        {"channel": "mobile"}, {"client_request_id": "req-other"},
    ):
        base = dict(user_id="u1", agent_hash="abcd", channel="web",
                    client_request_id="req-scope")
        base.update(kwargs)
        assert env.store.get_by_request(**base) is None, kwargs

    # 旧会话/无 client ID 明确不可用，不伪造
    assert env.store.get_by_request(
        user_id="u1", agent_hash="abcd", channel="web", client_request_id=None,
    ) is None


# ── ⑤ 注册 / 全新库建表 / 24 表逐表不变 ────────────────────────────────────

def _signature(table_names):
    return {
        t: sorted(
            (c.name, str(c.type), bool(c.nullable), bool(c.primary_key))
            for c in Base.metadata.tables[t].columns
        )
        for t in table_names
    }


def test_load_all_models_registers_new_tables_and_24_baseline_unchanged(tmp_path):
    before = _signature(_ORM_24_TABLES)

    load_all_models(strict=True)   # B1 strict 语义不破
    assert "agent_runs" in Base.metadata.tables
    assert "tool_invocations" in Base.metadata.tables
    assert "agent_execution" in __import__("models.orm", fromlist=["EXECUTION_LEDGER_MODULES"]).EXECUTION_LEDGER_MODULES
    # 现有 24 表逐表不变（列/类型/nullable/主键）
    assert _signature(_ORM_24_TABLES) == before

    # fresh install init_db() 能建出两张新表
    from models.database import create_database
    db = create_database(f"sqlite:///{tmp_path / 'fresh.sqlite'}", echo=False)
    db.init_db()
    try:
        tables = set(inspect(db.engine).get_table_names())
        assert {"agent_runs", "tool_invocations"} <= tables
        assert set(_ORM_24_TABLES) <= tables
    finally:
        db.engine.dispose()


# ── ⑥ migration --plan 不写库、--apply 仅加目标结构 ─────────────────────────

def _run_cli(*args, db_file):
    url = f"sqlite:///{db_file}"
    return subprocess.run(
        [sys.executable,
         os.path.join(_PROJECT_ROOT, "scripts", "migrate_learning_runtime.py"),
         *args, "--database-url", url],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=_PROJECT_ROOT, timeout=120,
    )


def test_migration_plan_read_only_apply_adds_only_target(tmp_path):
    db_file = tmp_path / "migrate.sqlite"
    url = f"sqlite:///{db_file}"

    # 全新库（init_db 建出全部含新表），再 DROP 两张新表模拟 pre-R4 旧库
    from models.database import create_database
    fresh = create_database(url, echo=False)
    fresh.init_db()
    fresh.engine.dispose()

    eng = create_engine(url)
    with eng.begin() as conn:
        conn.execute(text("DROP TABLE tool_invocations"))
        conn.execute(text("DROP TABLE agent_runs"))
    before = _snapshot_tables(eng)
    sv_before_rows = None
    with eng.connect() as conn:
        sv_before_rows = conn.execute(text("SELECT COUNT(*) FROM schema_version")).scalar()
    eng.dispose()
    assert "agent_runs" not in before and "tool_invocations" not in before

    # --plan：只读，不写库
    plan = _run_cli("--plan", db_file=db_file)
    assert plan.returncode == 0, plan.stdout + plan.stderr
    assert "agent_runs" in plan.stdout and "tool_invocations" in plan.stdout
    eng2 = create_engine(url)
    after_plan = _snapshot_tables(eng2)
    assert "agent_runs" not in after_plan and "tool_invocations" not in after_plan  # 没建表
    with eng2.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM schema_version")).scalar() == sv_before_rows
    eng2.dispose()

    # --apply：仅加目标结构
    applied = _run_cli("--apply", db_file=db_file)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "current_version: 1" in applied.stdout   # 版本号不伪造递增
    eng3 = create_engine(url)
    after_apply = _snapshot_tables(eng3)
    assert "agent_runs" in after_apply and "tool_invocations" in after_apply
    # 既有表未删、原有列仍在（subset：允许 commit2 追加可空列）；没有 DROP/改旧结构
    for t, cols in before.items():
        assert t in after_apply, f"旧表被删: {t}"
        assert set(cols) <= set(after_apply[t]), f"旧表列被改/删: {t}"
    # 新表列契约
    assert {"run_id", "user_id", "agent_hash", "channel", "client_request_id",
            "request_hash", "state", "outcome", "version", "lease_owner"} <= set(after_apply["agent_runs"])
    assert {"invocation_id", "run_id", "logical_call_id", "attempt",
            "tool_name", "arguments_hash"} <= set(after_apply["tool_invocations"])
    eng3.dispose()


# ── ⑦ 负对照：绕过 claim 直接写终态被拒 / 破坏唯一键变红 ───────────────────

def test_negative_bypass_claim_and_unique_key_violations(env):
    r = env.store.accept_run(user_id="u1", agent_hash="abcd", channel="web",
                             client_request_id="req-neg")

    # 绕过 claim 直接写终态 → 被拒（state=queued、无 lease）
    with pytest.raises((es.InvalidTransition, es.StaleVersion, es.LeaseInvalid)):
        env.store.finish_run(run_id=r.run_id, expected_version=1, owner="w1",
                             outcome="succeeded")
    assert _row(env, r.run_id)["state"] == "queued"   # 没被偷偷写成终态

    # 破坏 AgentRun root 唯一键：绕过 store 直接插两行相同 (user,agent,channel,req)
    def _insert_run(client_request_id, run_id):
        s = env.SessionFactory()
        try:
            s.add(AgentRun(run_id=run_id, user_id="u9", agent_hash="abcd",
                           channel="web", client_request_id=client_request_id,
                           state="queued", version=1, fencing_version=0,
                           usage_unknown=False, request_hash="h"))
            s.commit()
        finally:
            s.close()

    _insert_run("dup", str(uuid.uuid4()))
    s = env.SessionFactory()
    try:
        s.add(AgentRun(run_id=str(uuid.uuid4()), user_id="u9", agent_hash="abcd",
                       channel="web", client_request_id="dup", state="queued",
                       version=1, fencing_version=0, usage_unknown=False,
                       request_hash="h"))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()
    finally:
        s.close()

    # 破坏 ToolInvocation 唯一键 (run_id, logical_call_id, attempt)
    s = env.SessionFactory()
    try:
        s.add(ToolInvocation(invocation_id=str(uuid.uuid4()), run_id=r.run_id,
                             logical_call_id="call-x", attempt=1, tool_name="file_read"))
        s.commit()
    finally:
        s.close()
    s = env.SessionFactory()
    try:
        s.add(ToolInvocation(invocation_id=str(uuid.uuid4()), run_id=r.run_id,
                             logical_call_id="call-x", attempt=1, tool_name="file_read"))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()
    finally:
        s.close()


# ── 补充：C3 词汇 / 不复制正文 / 不按参数 hash 去重 / unknown 不重放 ─────────

def test_c3_state_vocabulary_and_no_third_message_body():
    assert es.ALL_STATE_WORDS == frozenset({
        "accepted", "queued", "running", "waiting_approval", "cancel_requested",
        "succeeded", "failed", "cancelled", "partial", "unknown",
    })
    assert es.RUNNING_STATES == frozenset({
        "queued", "running", "waiting_approval", "cancel_requested",
    })
    assert es.TERMINAL_OUTCOMES == frozenset({
        "succeeded", "failed", "cancelled", "partial", "unknown",
    })
    # AgentRun/ToolInvocation 不得有任何消息正文 / 原始参数 / 输出列（第三份正文硬禁）
    body_like = {
        "content", "messages", "message", "text", "body", "prompt",
        "raw_args", "arguments", "raw_output", "output", "tokens",
    }
    for model in (AgentRun, ToolInvocation):
        cols = {c.name for c in model.__table__.columns}
        assert not (cols & body_like), f"{model.__name__} 含正文列: {cols & body_like}"


def test_record_invocation_uses_stable_call_id_not_arguments_hash(env):
    r = env.store.accept_run(user_id="u1", agent_hash="abcd", channel="web",
                             client_request_id="req-inv")
    inv1 = env.store.record_invocation(
        run_id=r.run_id, logical_call_id="call-A", attempt=1,
        tool_name="file_read", arguments_hash="H",
    )
    # 相同参数 hash、不同稳定调用 id → 合法重复读写，不去重
    inv2 = env.store.record_invocation(
        run_id=r.run_id, logical_call_id="call-B", attempt=1,
        tool_name="file_read", arguments_hash="H",
    )
    assert inv1.invocation_id != inv2.invocation_id
    # 相同三元组 → DuplicateInvocation（破坏唯一键）
    with pytest.raises(es.DuplicateInvocation):
        env.store.record_invocation(
            run_id=r.run_id, logical_call_id="call-A", attempt=1,
            tool_name="file_read", arguments_hash="H",
        )
    with env.SessionFactory() as s:
        assert s.query(ToolInvocation).count() == 2


def test_unknown_terminal_not_replayed_and_not_reverted(env):
    r = env.store.accept_run(user_id="u1", agent_hash="abcd", channel="web",
                             client_request_id="req-unknown")
    env.store.claim_run(run_id=r.run_id, expected_version=1, owner="w1")
    fin = env.store.finish_run(
        run_id=r.run_id, expected_version=2, owner="w1",
        outcome="unknown", usage_unknown=True, history_persisted=False,
    )
    assert fin.applied is True
    row = _row(env, r.run_id)
    assert row["state"] == "unknown" and row["outcome"] == "unknown"
    assert row["usage_unknown"] is True and row["history_persisted"] is False
    # unknown 不自动重放：终态不可再被 claim 成 running
    with pytest.raises(es.InvalidTransition):
        env.store.claim_run(run_id=r.run_id, expected_version=3, owner="w2")
    # 重复相同终态 → 幂等
    rep = env.store.finish_run(run_id=r.run_id, expected_version=3, owner="w1",
                               outcome="unknown")
    assert rep.idempotent and not rep.applied
    assert _row(env, r.run_id)["version"] == 3


# ── commit2 / A.8：ConversationSession revision（可空列）+ message_id（JSON 约定）──

def test_r4_commit2_conversation_session_revision_expand(tmp_path):
    """A.8：revision 可空列由显式 --apply 加入；message_id 在 messages JSON 内，
    不改表结构（不会出现 message_id 列）；--plan 只读；旧行不伪造、不批量改写。"""
    from services import schema_version as sv
    from models.orm import ConversationSession

    db_file = tmp_path / "r4_c2.sqlite"
    url = f"sqlite:///{db_file}"

    # commit2 的 expand 清单：revision 是可空列（DEFAULT 0）；message_id 是 JSON 约定
    assert ("conversation_sessions", "revision") in [
        (t, c) for (t, c, _type) in sv.R4_SESSION_COLUMNS
    ]
    assert "message_id" in sv.R4_SESSION_JSON_FIELDS
    revision_ddl = next(
        r["ddl"] for r in sv.r4_expand_plan(create_engine(url))
        if r["column"] == "revision"
    )
    assert "DEFAULT 0" in revision_ddl and "ADD COLUMN" in revision_ddl

    # 全新库：init_db 用 create_all 建出**不含** revision 的 conversation_sessions，
    # 结构由显式迁移补（ORM 映射顺延 R5，24 个 ORM 类一字不改）。
    from models.database import create_database
    fresh = create_database(url, echo=False)
    fresh.init_db()
    e0 = create_engine(url)
    cols0 = [c["name"] for c in inspect(e0).get_columns("conversation_sessions")]
    assert "revision" not in cols0 and "message_id" not in cols0
    # 放一条旧行，验证 --apply 后不被改写/删除
    Session0 = sessionmaker(bind=e0)
    with Session0() as s:
        s.add(ConversationSession(session_id="legacy-1", user_id=1,
                                  agent_hash="abcd", messages="[]"))
        s.commit()
    e0.dispose()

    # --plan 只读：不写库、不加列
    plan = _run_cli("--plan", db_file=db_file)
    assert plan.returncode == 0, plan.stdout + plan.stderr
    assert "revision" in plan.stdout
    e1 = create_engine(url)
    cols1 = [c["name"] for c in inspect(e1).get_columns("conversation_sessions")]
    assert "revision" not in cols1            # --plan 没写库
    e1.dispose()

    # --apply 仅加目标结构
    applied = _run_cli("--apply", db_file=db_file)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    e2 = create_engine(url)
    cols2 = [c["name"] for c in inspect(e2).get_columns("conversation_sessions")]
    assert "revision" in cols2                 # 可空列已加入
    assert "message_id" not in cols2           # message_id 仍在 JSON，未改表结构
    assert set(cols0) <= set(cols2)            # 旧列不变（expand-only）
    Session2 = sessionmaker(bind=e2)
    with Session2() as s:
        rows = s.query(ConversationSession).all()
        assert len(rows) == 1 and rows[0].messages == "[]"   # 旧行没被伪造/改写/删除
    e2.dispose()
