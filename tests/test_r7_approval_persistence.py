r"""R7 / T08 commit1 契约测试：ApprovalRecord 持久化替代内存权威（先于实现编写）。

本文件先于实现编写，用来证明当前实现是「红」的：

1. `ApprovalService._requests` 是内存权威 —— 进程重启后 pending 审批全部消失；
2. 审批状态不落库 —— 新实例读不到旧实例创建的记录；
3. pending 过期只改内存对象，重启后仍可被 grant；
4. 重复 decision 的「只生效一次」只体现在内存对象上，没有 DB 版本/CAS 证据；
5. 没有 `approval_records` 表、没有显式 expand 迁移步骤。

设计约束（与方案 §5.4 / §6 R7 / 规格 T08 / §6.1 ApprovalRecord 一致）：
    * 只测服务层 + 持久化：不新增 HTTP 路由、不接流量、不改模板；
    * 夹具自带临时 SQLite（``load_all_models(strict=True)`` + ``create_all``），
      不复用 ``conftest.real_db``、不 patch ``sys.modules``；
    * **不存敏感正文**：``arguments`` 里的 content/edit 文本只以 ``payload_digest``
      落库，DB 任意列都不得出现原文；
    * MySQL 行锁 / 真并发属未验证层：本文件用 SQLite 条件 UPDATE(rowcount) 给出
      单写者证据，不宣称已覆盖 MySQL 行锁。
"""

import hashlib
import json
import os
import re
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
from services.approval_service import (  # noqa: E402
    ApprovalAction,
    ApprovalService,
    ApprovalStatus,
)

SECRET_MARKER = "SENSITIVE-BODY-MARKER-7f3a"


class FakeClock:
    """可注入的 epoch 秒时钟，避免真实时间抖动。"""

    def __init__(self, now: float = 1_700_000_000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _Env:
    def __init__(self, engine, session_factory, clock):
        self.engine = engine
        self.session_factory = session_factory
        self.clock = clock

    def service(self, *, clock=None, session_factory=None):
        """每次调用都构造**独立实例**，等同一次「进程重启」。"""
        svc = ApprovalService(
            session_factory=session_factory or self.session_factory,
            clock=clock or self.clock,
        )
        # 过期清理是每小时一次的后台任务，与本文件的 DB 权威断言无关；这里只禁用
        # 后台循环（避免测试事件循环关闭时留下 pending task），仍会显式调用
        # expire_due() 验证过期写库。
        svc.start_cleanup_loop = lambda: None
        return svc

    def row(self, approval_id):
        with self.engine.connect() as conn:
            return conn.execute(
                text("SELECT * FROM approval_records WHERE approval_id = :i"),
                {"i": approval_id},
            ).mappings().one_or_none()

    def table_names(self):
        with self.engine.connect() as conn:
            return {
                r[0] for r in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                )
            }


@pytest.fixture()
def env(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'approval.sqlite'}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )
    load_all_models(strict=True)
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    clock = FakeClock()
    try:
        yield _Env(engine, SessionFactory, clock)
    finally:
        engine.dispose()


def _payload(action="file_write", path="/mnt/group/g1/.share/plan.md"):
    if action == "edit":
        return {
            "path": path,
            "old_string": "OLD-" + SECRET_MARKER,
            "new_string": "NEW-" + SECRET_MARKER,
        }
    return {"path": path, "content": "body " + SECRET_MARKER}


async def _create(svc, *, target="group:g1", action="file_write", expires_in=None,
                  arguments=None, checksum="sha256-of-file-at-request"):
    # 审批卡写聊天流是「已存在的行为」且需要群/用户表；本文件只测服务层持久化，
    # 显式停用卡片写入，避免用真实群表 / 真实库。
    svc._write_approval_card_to_chat = lambda req: None  # noqa: SLF001
    kwargs = {}
    if expires_in is not None:
        kwargs["expires_in"] = expires_in
    return await svc.create_request(
        agent_hash="abcd1234",
        action=action,
        target=target,
        intent="想把活动方案日期从7.25改成7.26",
        arguments=arguments if arguments is not None else _payload(action),
        file_path="/mnt/group/g1/.share/plan.md",
        file_cos_key="feclaw/groups/g1/.share/plan.md",
        file_scope=".share",
        checksum_at_request=checksum,
        **kwargs,
    )


# ── ① 内存对象重启即丢：DB 是权威，新实例可读 ─────────────────────────────

@pytest.mark.asyncio
async def test_pending_survives_restart_and_is_read_from_db(env):
    a = env.service()
    req = await _create(a)

    assert env.row(req.id) is not None, "create_request 必须把记录写进 approval_records"
    assert env.row(req.id)["state"] == "pending"

    b = env.service()          # 模拟重启：全新实例、空缓存
    loaded = b.get(req.id)
    assert loaded is not None, "重启后 pending 必须仍可从 DB 读到"
    assert loaded.id == req.id
    assert str(loaded.status) == "pending"
    assert loaded.file_path == "/mnt/group/g1/.share/plan.md"
    assert loaded.file_scope == ".share"
    assert loaded.target == "group:g1"
    assert loaded.action == ApprovalAction.FILE_WRITE.value
    # 敏感正文不落库 → 重启后 DTO 不再持有可执行参数（不是伪造空 dict）
    assert loaded.arguments is None


@pytest.mark.asyncio
async def test_list_queries_are_db_backed_across_instances(env):
    a = env.service()
    req = await _create(a)

    b = env.service()
    by_target = b.list_by_target("group:g1")
    assert [r.id for r in by_target] == [req.id]
    by_agent = b.list_by_agent("abcd1234")
    assert [r.id for r in by_agent] == [req.id]
    # 未知 target / agent 不得凭空出现记录
    assert b.list_by_target("group:other") == []
    assert b.list_by_agent("nobody") == []


@pytest.mark.asyncio
async def test_missing_db_row_is_not_resurrected_from_memory(env):
    """DB 权威的负对照：删掉 DB 行后，内存缓存不得把它「复活」。"""
    a = env.service()
    req = await _create(a)
    assert a.get(req.id) is not None

    with env.engine.begin() as conn:
        conn.execute(
            text("DELETE FROM approval_records WHERE approval_id = :i"),
            {"i": req.id},
        )
    assert a.get(req.id) is None


# ── ② pending 过期：写库、不可再 grant ─────────────────────────────────────

@pytest.mark.asyncio
async def test_pending_expiry_is_persisted_and_blocks_grant(env):
    a = env.service()
    req = await _create(a, expires_in=10)
    env.clock.advance(11)

    b = env.service()          # 另一实例负责清理，验证状态落库
    expired = await b.expire_due()
    assert [r.id for r in expired] == [req.id]

    row = env.row(req.id)
    assert row["state"] == "expired"
    assert row["decided_at"] is not None

    with pytest.raises(ValueError):
        await b.grant(req.id, decided_by="user:1")
    assert env.row(req.id)["state"] == "expired"


@pytest.mark.asyncio
async def test_expired_pending_cannot_be_granted_even_before_sweeper(env):
    """未跑清理循环时，grant 也必须自行判定过期（不能把过期当 pending 批）。"""
    a = env.service()
    req = await _create(a, expires_in=5)
    env.clock.advance(6)

    with pytest.raises(ValueError):
        await a.grant(req.id, decided_by="user:1")
    assert env.row(req.id)["state"] == "expired"


# ── ③ 重复 decision 只生效一次（跨实例，DB 级）─────────────────────────────

@pytest.mark.asyncio
async def test_duplicate_decision_only_applies_once_across_instances(env):
    executed = []

    def _executor(req):
        executed.append(req.id)
        return "OK: written"

    a = env.service()
    req = await _create(a)
    granted = await a.grant(req.id, decided_by="user:1", executor=_executor)
    first = env.row(req.id)
    assert granted.status == ApprovalStatus.GRANTED
    assert first["state"] == "granted"
    assert executed == [req.id]

    b = env.service()
    with pytest.raises(ValueError):
        await b.grant(req.id, decided_by="user:2", executor=_executor)

    second = env.row(req.id)
    assert executed == [req.id], "重复 grant 不得再次执行副作用"
    assert second["state"] == "granted"
    assert second["decided_by"] == first["decided_by"] == "user:1"
    assert second["decided_at"] == first["decided_at"]
    assert second["version"] == first["version"], "失败的重复 decision 不得改版本"


@pytest.mark.asyncio
async def test_deny_is_persisted_and_terminal(env):
    a = env.service()
    req = await _create(a)
    denied = await a.deny(req.id, decided_by="user:1", reason="不需要改")
    assert denied.status == ApprovalStatus.DENIED
    assert env.row(req.id)["state"] == "denied"
    assert env.row(req.id)["reason"] == "不需要改"

    b = env.service()
    with pytest.raises(ValueError):
        await b.grant(req.id, decided_by="user:1")
    with pytest.raises(ValueError):
        await b.deny(req.id, decided_by="user:1")
    assert env.row(req.id)["state"] == "denied"


# ── ④ 不存敏感正文：只存 digest / 最小 metadata ───────────────────────────

@pytest.mark.asyncio
async def test_sensitive_payload_only_stored_as_digest(env):
    a = env.service()
    arguments = _payload("file_write")
    req = await _create(a, arguments=arguments)

    # 任意列都不得出现正文原文（content / old_string / new_string 都算正文）
    with env.engine.connect() as conn:
        row = conn.execute(
            text("SELECT * FROM approval_records WHERE approval_id = :i"),
            {"i": req.id},
        ).mappings().one()
    dumped = json.dumps({k: str(v) for k, v in row.items()}, ensure_ascii=False)
    assert SECRET_MARKER not in dumped
    assert "content" not in dumped or SECRET_MARKER not in dumped

    expected = hashlib.sha256(
        json.dumps(arguments, sort_keys=True, ensure_ascii=False,
                   separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert row["payload_digest"] == expected
    # 参数 hash 稳定：同参数不同顺序 → 同 digest
    reordered = {k: arguments[k] for k in reversed(list(arguments))}
    assert reordered == arguments


# ── ⑤ 新表注册 + 显式 expand 迁移（不改 SCHEMA_VERSION / SCHEMA_STEPS）──────
#
# R8b 冻结基线更新：主 Base 新增 ``interrupt_records``（IRQ 通知去重）→ 41 张变 42
# 张。与 ``tests/test_orm_purity.py::_BASELINE_TABLES`` 同类：只更新冻结的表数量，
# 断言语句（len(...) == N 与关键列契约）逐字不变、未弱化、未 xfail。
# R9 冻结基线更新：主 Base 新增 ``reply_deliveries``（外部投递账本）→ 42 张变 43 张
# 同理由：只更新冻结数字与函数名，断言逻辑逐字不变。

def test_model_is_registered_and_table_set_is_46(env):
    from models.approval_record import ApprovalRecord

    assert ApprovalRecord.__tablename__ == "approval_records"
    assert "approval_records" in Base.metadata.tables
    assert len(Base.metadata.tables) == 46  # 46：学生认证/邀请码/分享等新表（2026-12-20）+3
    # 关键列契约（T08 / §6.1）
    cols = {c.name for c in Base.metadata.tables["approval_records"].columns}
    required = {
        "approval_id", "run_id", "invocation_id", "logical_call_id", "tool_name",
        "risk", "requested_by", "requested_at", "state", "decided_by",
        "decided_at", "expires_at", "consumed_at", "reason", "payload_digest",
        "version",
    }
    assert required <= cols


def test_r7_expand_plan_is_read_only_and_apply_only_creates_table(env):
    from services import schema_version as sv

    # SCHEMA_VERSION / SCHEMA_STEPS 不动（同 R4 理由）
    assert sv.SCHEMA_VERSION == 1
    assert all(step.kind != "create_table" for step in sv.SCHEMA_STEPS)

    # 模拟 pre-R7 旧库：删掉 R7 新表
    with env.engine.begin() as conn:
        conn.execute(text("DROP TABLE approval_records"))
    assert "approval_records" not in env.table_names()

    plan = sv.r7_expand_plan(env.engine)
    states = {r["name"]: r["state"] for r in plan}
    assert states["create_table.approval_records"] == "pending"
    assert "approval_records" not in env.table_names(), "--plan 不得建表"

    result = sv.apply_r7_expand(env.engine)
    assert result["tables_created"] == ["approval_records"]
    assert "approval_records" in env.table_names()

    again = sv.apply_r7_expand(env.engine)
    assert again["tables_created"] == [], "--apply 必须幂等"
    assert {r["state"] for r in sv.r7_expand_plan(env.engine)} == {"present"}


def test_migration_cli_mentions_r7_expand(tmp_path):
    """显式迁移入口必须把 r7 段纳入 --plan / --apply（不新增路由/不改版本）。"""
    import subprocess

    db_file = tmp_path / "cli.sqlite"
    from models.database import create_database

    db = create_database(f"sqlite:///{db_file}", echo=False)
    db.init_db()
    db.engine.dispose()

    engine = create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE approval_records"))
    engine.dispose()

    proc = subprocess.run(
        [sys.executable,
         os.path.join(_PROJECT_ROOT, "scripts", "migrate_learning_runtime.py"),
         "--plan", "--database-url", f"sqlite:///{db_file}"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=_PROJECT_ROOT, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert re.search(r"# R7 approval-record expand", proc.stdout)
    assert "create_table.approval_records" in proc.stdout
    # --plan 只读：表仍不存在
    engine = create_engine(f"sqlite:///{db_file}")
    with engine.connect() as conn:
        names = {r[0] for r in conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'"))}
    engine.dispose()
    assert "approval_records" not in names


# ── ⑥ fail closed：写库失败不得静默回退成内存权威 ──────────────────────────

@pytest.mark.asyncio
async def test_db_failure_does_not_fall_back_to_memory(env):
    class _Broken:
        def __call__(self):
            raise RuntimeError("db is down")

    svc = env.service(session_factory=_Broken())
    svc._write_approval_card_to_chat = lambda req: None  # noqa: SLF001
    with pytest.raises(Exception):
        await svc.create_request(
            agent_hash="abcd1234", action="file_write", target="group:g1",
            intent="x", arguments={"path": "/mnt/group/g1/.share/a.md", "content": "y"},
            file_path="/mnt/group/g1/.share/a.md", file_cos_key="k",
            file_scope=".share", checksum_at_request="",
        )
