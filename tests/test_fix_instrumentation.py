"""两个真机实测缺陷的先红/后绿回归（E-1 / E-9）。

E-1（P2）``tool_invocations`` 只写 ``dispatched``、永不回写：
    真机 longtask 5/5、memory 24/24 行的 ``started_at`` / ``finished_at`` /
    ``effect_state`` 全 NULL，工具耗时/成败/副作用无法对账。本文件驱动一次真实的
    工具循环（Runner 路径：``persist_invocations=True``），执行一个工具后要求同一行
    具备 ``started_at`` / ``finished_at`` / ``status``（以及可对账的 ``effect_state``）。

E-9（P2）新用户第一次工具调用必失败：
    新账号第一次调用工具报 ``Permission denied: '/tmp/vfs-cache/<uid>/'``，重试即好。
    根因方向是 ``/tmp/vfs-cache/<uid>/`` 的创建/属主/权限（``services/sandbox_manager.py``
    的 ``DiskCache``）。本文件模拟「首次创建目录时目录已存在但属主/权限不对（创建竞态）」，
    要求首次构造不抛 ``PermissionError``，且缓存目录真实可读写。

约束：不碰既有测试断言、不 mock 掉被测行为（DB 写/目录收敛都是真实执行）。
"""

import json
import os
import shutil
import tempfile
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from models.agent_execution import ToolInvocation
from models.orm import Base, load_all_models
from services import schema_version as sv
from services.execution_policy import RunBudget, RunBudgetLedger
from services.execution_store import ExecutionStore

pytestmark = pytest.mark.unit


# ────────────────────────────────────────────────────────────────────
# 公共：独立临时 SQLite（与 §A.7 同构，不碰 conftest）
# ────────────────────────────────────────────────────────────────────

@pytest.fixture()
def env(tmp_path, monkeypatch):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'invocation.sqlite'}",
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


def _accept_run(env):
    store = ExecutionStore(lambda: env.SessionFactory())
    return store.accept_run(
        user_id=7,
        agent_hash="abcd",
        channel="web",
        client_request_id=f"req-{uuid.uuid4().hex[:8]}",
        request_payload={"v": 1, "content": "hello"},
        session_id="sess-e1",
    )


def _ledger(run_id):
    ledger = RunBudgetLedger(budget=RunBudget(), run_id=run_id)
    ledger.persist_invocations = True
    return ledger


# ────────────────────────────────────────────────────────────────────
# E-1：工具执行完成后回写同一行
# ────────────────────────────────────────────────────────────────────

def _make_executor(ledger):
    """最小可跑通工具循环的 AgentExecutor（不碰真实 LLM / VFS / 授权中心）。"""
    import services.agent_executor as ae

    executor = ae.AgentExecutor.__new__(ae.AgentExecutor)
    executor.agent_hash = "abcd"
    executor.tools = MagicMock()
    executor.tools._truncate_tool_result = AsyncMock(
        side_effect=lambda result, tool_name, tool_args, call_id=None: result
    )
    executor.tools.get_effective_config = MagicMock(return_value={})
    executor.tools.vfs = MagicMock()
    executor._agent_profile = MagicMock(
        status="ready", sr_enabled=False, name="T", description=""
    )
    executor._cached_persona = None
    executor._skip_compact = True
    executor._skip_smart_router = False
    executor._refresh_agent_profile = MagicMock()
    executor._get_tool_definitions = MagicMock(return_value=[])
    executor._execution_context = SimpleNamespace(
        channel="web", budget_ledger=ledger
    )
    executor._context_factory = None
    return executor


def _tool_call(call_id="call-e1", name="web_search", arguments=None):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments or {"query": "x"}),
        },
    }


def _run_tool_loop(monkeypatch, executor, *, tool_result=None, tool_impl=None):
    """真实走 chat_with_tools 的工具循环：第 1 轮返回一个 tool_call，第 2 轮收尾。"""
    import services.agent_executor as ae

    rounds = {"n": 0}

    async def fake_stream(**kwargs):
        rounds["n"] += 1
        if rounds["n"] == 1:
            yield {
                "type": "done",
                "content": "",
                "tool_calls": [_tool_call()],
            }
        else:
            yield {"type": "token", "content": "done"}
            yield {"type": "done", "content": "done", "tool_calls": None}

    monkeypatch.setattr(ae.llm_service, "chat_with_tools_stream", fake_stream)
    monkeypatch.setattr(ae.llm_service, "estimate_tokens", lambda *a, **k: 10)

    fake_vs = MagicMock()
    fake_vs.return_value.search_public_with_quality = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "services.vector_search_service.VectorSearchService", fake_vs
    )

    if tool_impl is not None:
        executor.execute_tool = tool_impl
    else:
        executor.execute_tool = AsyncMock(return_value=tool_result)

    async def _drive():
        steps = []
        async for step in executor.chat_with_tools(
            [{"role": "user", "content": "hello"}]
        ):
            steps.append(step)
        return steps

    import asyncio
    return asyncio.run(_drive())


def _invocation_row(env, run_id):
    with env.SessionFactory() as s:
        return (
            s.query(ToolInvocation)
            .filter(ToolInvocation.run_id == run_id)
            .order_by(ToolInvocation.created_at)
            .all()
        )


def test_tool_execution_writes_completion_fields(env, monkeypatch):
    """执行一个工具后，同一行必须有 started_at/finished_at/status（真机全 NULL）。"""
    accepted = _accept_run(env)
    ledger = _ledger(accepted.run_id)
    executor = _make_executor(ledger)

    _run_tool_loop(monkeypatch, executor, tool_result="search result ok")

    rows = _invocation_row(env, accepted.run_id)
    assert len(rows) == 1, "一次工具调用只应有一条 ToolInvocation"
    inv = rows[0]
    assert inv.logical_call_id == "call-e1"
    assert inv.tool_name == "web_search"
    # 真机缺陷：这三列全 NULL / status 永远 dispatched
    assert inv.started_at is not None, (
        "工具开始时间必须回写；真机 24/24 行 started_at 全 NULL"
    )
    assert inv.finished_at is not None, (
        "工具完成时间必须回写；真机 24/24 行 finished_at 全 NULL"
    )
    assert inv.finished_at >= inv.started_at
    assert inv.status == "ok", f"成功工具的 status 应为 ok，实际 {inv.status!r}"
    assert inv.error_code is None
    assert inv.effect_state is not None, (
        "effect_state 必须可对账（至少 none/applied/unknown），真机全 NULL"
    )
    # duration_ms 由 finished_at - started_at 精确导出（无新列，见修法说明）
    duration_ms = (inv.finished_at - inv.started_at).total_seconds() * 1000
    assert duration_ms >= 0
    assert isinstance(inv.started_at, datetime)


def test_failed_tool_writes_error_status(env, monkeypatch):
    """普通失败回写 status=error + error_code。"""
    accepted = _accept_run(env)
    executor = _make_executor(_ledger(accepted.run_id))

    _run_tool_loop(monkeypatch, executor, tool_result="Error: 文件不存在: /a.txt")

    [inv] = _invocation_row(env, accepted.run_id)
    assert inv.status == "error"
    assert inv.error_code
    assert inv.started_at is not None and inv.finished_at is not None


def test_timed_out_tool_writes_timeout_status(env, monkeypatch):
    """超时的工具必须能与普通失败区分（status=timeout）。"""
    accepted = _accept_run(env)
    executor = _make_executor(_ledger(accepted.run_id))

    _run_tool_loop(
        monkeypatch, executor, tool_result="Error: 工具 web_search 执行超时"
    )

    [inv] = _invocation_row(env, accepted.run_id)
    assert inv.status == "timeout", f"实际 {inv.status!r}"
    assert inv.error_code == "tool_timeout"
    assert inv.finished_at is not None


def test_legacy_path_without_runner_ledger_writes_nothing(env, monkeypatch):
    """非 Runner 路径（未开 persist_invocations）不写第二份账，也不报错。"""
    accepted = _accept_run(env)
    ledger = RunBudgetLedger(budget=RunBudget(), run_id=accepted.run_id)
    executor = _make_executor(ledger)

    _run_tool_loop(monkeypatch, executor, tool_result="ok")

    assert _invocation_row(env, accepted.run_id) == []


def test_deadline_during_tool_writes_timeout_completion(env, monkeypatch):
    """工具执行期间超过 deadline：行必须回写 timeout/unknown，不能停在 dispatched。"""
    import asyncio
    import time as _time

    accepted = _accept_run(env)
    ledger = RunBudgetLedger(
        budget=RunBudget(), run_id=accepted.run_id,
        deadline=_time.time() + 1.0,
    )
    ledger.persist_invocations = True
    executor = _make_executor(ledger)

    async def slow_tool(*args, **kwargs):
        await asyncio.sleep(10)
        return "never"

    _run_tool_loop(monkeypatch, executor, tool_impl=slow_tool)

    [inv] = _invocation_row(env, accepted.run_id)
    assert inv.status == "timeout", f"实际 {inv.status!r}"
    assert inv.error_code == "deadline_exceeded"
    assert inv.effect_state == "unknown", "被中止的工具不能宣称「没产生副作用」"
    assert inv.finished_at is not None


# ────────────────────────────────────────────────────────────────────
# E-9：新 uid 首次工具调用不因 /tmp/vfs-cache/<uid>/ 权限失败
# ────────────────────────────────────────────────────────────────────

def _norm(path):
    return str(path).replace("\\", "/").rstrip("/")


def test_first_call_survives_permission_denied_on_fresh_uid(monkeypatch):
    """首次创建 /tmp/vfs-cache/<uid>/ 抛 PermissionError 时不得让首调失败。

    模拟真机根因方向：目录已被别的属主建好（或创建竞态），
    ``os.makedirs(..., exist_ok=True)`` 之后仍无权写入 → 首次工具调用 500。
    """
    from services import sandbox_manager as sm

    uid = f"e9-{uuid.uuid4().hex[:8]}"
    target = f"/tmp/vfs-cache/{uid}/"
    real_makedirs = os.makedirs
    state = {"raised": 0}

    def flaky_makedirs(path, mode=0o777, exist_ok=False):
        if _norm(path) == _norm(target) and state["raised"] == 0:
            state["raised"] += 1
            raise PermissionError(13, "Permission denied", target)
        return real_makedirs(path, mode, exist_ok=exist_ok)

    monkeypatch.setattr(sm.os, "makedirs", flaky_makedirs)

    manager = sm.SandboxManager(vfs=MagicMock(), user_id=uid)
    cache_root = manager.disk_cache.root
    try:
        assert state["raised"] == 1, "必须真的走到被拒绝的首次创建分支"
        # 首次访问不抛还不够，缓存必须真实可读写（降级目录或修复后的原目录）
        assert os.path.isdir(cache_root), cache_root
        manager.disk_cache.put("k", b"v")
        assert manager.disk_cache.get("k") == b"v"
    finally:
        if _norm(cache_root) != _norm(target):
            shutil.rmtree(cache_root, ignore_errors=True)
        shutil.rmtree(f"/tmp/vfs-cache/{uid}", ignore_errors=True)


def test_existing_but_unwritable_dir_falls_back(monkeypatch):
    """目录已存在但当前账号写不进去（属主/权限不对）时，首次访问仍不能失败。"""
    from services import sandbox_manager as sm

    uid = f"e9-{uuid.uuid4().hex[:8]}"
    target = f"/tmp/vfs-cache/{uid}/"
    os.makedirs(target, exist_ok=True)
    real_mkstemp = tempfile.mkstemp

    def deny_probe(*args, **kwargs):
        if _norm(kwargs.get("dir", "")) == _norm(target):
            raise PermissionError(13, "Permission denied", target)
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(sm.tempfile, "mkstemp", deny_probe)
    try:
        manager = sm.SandboxManager(vfs=MagicMock(), user_id=uid)
        cache_root = manager.disk_cache.root
        try:
            assert _norm(cache_root) != _norm(target), (
                "写不进去的目录必须降级，不能把 PermissionError 留给首次工具调用"
            )
            manager.disk_cache.put("k", b"v")
            assert manager.disk_cache.get("k") == b"v"
        finally:
            shutil.rmtree(cache_root, ignore_errors=True)
    finally:
        shutil.rmtree(target, ignore_errors=True)


def test_existing_dir_is_reused_and_writable():
    """目录已存在且属主正确时复用原路径（不无故降级），且缓存真实可读写。"""
    from services import sandbox_manager as sm

    uid = f"e9-{uuid.uuid4().hex[:8]}"
    target = f"/tmp/vfs-cache/{uid}/"
    os.makedirs(target, exist_ok=True)
    try:
        manager = sm.SandboxManager(vfs=MagicMock(), user_id=uid)
        assert _norm(manager.disk_cache.root) == _norm(target), (
            "属主正确时应复用原目录，而不是降级"
        )
        manager.disk_cache.put("k", b"v")
        assert manager.disk_cache.get("k") == b"v"
    finally:
        shutil.rmtree(target, ignore_errors=True)


@pytest.mark.skipif(os.name == "nt", reason="Windows 不按 POSIX 位限制目录写入")
def test_existing_dir_permissions_are_repaired():
    """已存在但组/其他可写的目录，构造后应收敛到 0700（属主正确时可直接修）。"""
    from services import sandbox_manager as sm

    uid = f"e9-{uuid.uuid4().hex[:8]}"
    target = f"/tmp/vfs-cache/{uid}/"
    os.makedirs(target, exist_ok=True)
    try:
        os.chmod(target, 0o777)
        manager = sm.SandboxManager(vfs=MagicMock(), user_id=uid)
        try:
            assert _norm(manager.disk_cache.root) == _norm(target), (
                "属主正确时应复用原目录，而不是降级"
            )
            mode = os.stat(target).st_mode & 0o777
            assert mode == 0o700, f"目录权限应收敛到 0700，实际 {oct(mode)}"
        finally:
            root = manager.disk_cache.root
    finally:
        shutil.rmtree(target, ignore_errors=True)
        if "root" in locals() and _norm(root) != _norm(target):
            shutil.rmtree(root, ignore_errors=True)
