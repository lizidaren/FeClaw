r"""R8a —— ``/ready`` 审批表门禁 + ``waiting_approval`` 的 run 状态持久化。

本文件按「先红后绿」编写，分两批：

commit1（``/ready`` 审批表检查）
--------------------------------
R7 把 ``approval_records`` 建成 DB 权威（``apply_r7_expand``），但 ``/ready`` 仍只
检查 R4 的两张账本表：生产库若跑了旧迁移却没跑 r7 expand，``/ready`` 仍返回 ready，
R7 的审批路径一旦接流量就会在运行时炸 —— 与 A.9.1 同类的静默失效缺口。

* 三张表（``agent_runs`` / ``tool_invocations`` / ``approval_records``）齐 ⇒
  200 / ``status == "ready"``，正常路径只多一项 ``approval_ledger`` 检查、不带迁移
  指引，且既有 ``execution_ledger`` 的 ``required_tables``（R4 两张）保持不变；
* 缺 ``approval_records`` ⇒ 503，JSON 明确写「需执行
  `scripts/migrate_learning_runtime.py --apply` 的 r7 expand 步骤」，``missing_tables``
  点名缺的表；
* 缺 ``agent_runs`` ⇒ 仍 503（证明不是把 R4 检查替换掉）；
* 响应不泄漏凭证 / DSN / 异常文本 / 堆栈（只回异常**类名**）。

全部使用临时 SQLite + 被 patch 的 ``_ready_engine`` / ``_check_storage``，不进入
lifespan、不跑启动期 DDL、不连生产库。
"""

import os
import sys

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, text  # noqa: E402
from models.orm import Base, load_all_models  # noqa: E402

pytestmark = pytest.mark.unit

R4_TABLES = ("agent_runs", "tool_invocations")
R7_TABLES = ("approval_records",)


def _build_engine(tmp_path, drop=()):
    """建一个「已跑过 r4/r7 expand」的临时 SQLite（全部模型表），再按需 DROP。"""
    load_all_models(strict=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'r8a_ready.sqlite'}")
    Base.metadata.create_all(bind=engine)
    if drop:
        with engine.begin() as conn:
            for table in drop:
                conn.execute(text(f"DROP TABLE {table}"))
    return engine


def _ready_http(engine):
    """用 TestClient 请求 /ready；不进入 lifespan，因此不会跑启动期 DDL/admin 重置。"""
    import main
    from fastapi.testclient import TestClient

    original_engine = main._ready_engine
    original_storage = main._check_storage
    main._ready_engine = lambda: engine
    main._check_storage = lambda: {"ok": True, "backend": "test"}
    try:
        return TestClient(main.app, raise_server_exceptions=False).get("/ready")
    finally:
        main._ready_engine = original_engine
        main._check_storage = original_storage


def _assert_no_secret_leak(body: str):
    for secret_hint in ("password", "mysql+pymysql", "sqlite:/", "Traceback",
                        "SELECT 1", "conn.execute"):
        assert secret_hint not in body, f"/ready 泄露了内部信息: {secret_hint}"


# ── ① 三张表齐 ⇒ ready（结构只多一项 approval_ledger）─────────────────────

def test_ready_when_all_ledger_and_approval_tables_present(tmp_path):
    engine = _build_engine(tmp_path, drop=())
    try:
        response = _ready_http(engine)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "ready"

        checks = payload["checks"]
        # 既有四项检查仍在、仍 ok
        assert checks["database"]["ok"] is True
        assert checks["schema"]["ok"] is True
        assert checks["storage"]["ok"] is True
        # R4 账本检查语义不变：required_tables 仍是那两张
        assert checks["execution_ledger"]["ok"] is True
        assert checks["execution_ledger"]["required_tables"] == list(R4_TABLES)
        assert checks["execution_ledger"]["missing_tables"] == []
        # 新增的审批表检查：表齐 ⇒ ok、无迁移指引
        assert checks["approval_ledger"]["ok"] is True
        assert checks["approval_ledger"]["required_tables"] == list(R7_TABLES)
        assert checks["approval_ledger"]["missing_tables"] == []
        assert "hint" not in checks["approval_ledger"]
        assert "r7 expand" not in response.text
        _assert_no_secret_leak(response.text)
    finally:
        engine.dispose()


# ── ② 缺 approval_records ⇒ 503 + r7 expand 指引 ──────────────────────────

def test_ready_503_when_approval_records_missing(tmp_path):
    engine = _build_engine(tmp_path, drop=("approval_records",))
    try:
        response = _ready_http(engine)
        assert response.status_code == 503, response.text
        payload = response.json()
        assert payload["status"] == "unhealthy"

        approval = payload["checks"]["approval_ledger"]
        assert approval["ok"] is False
        assert approval["missing_tables"] == ["approval_records"]
        assert approval["required_tables"] == list(R7_TABLES)
        assert approval["hint"] == (
            "需执行 `scripts/migrate_learning_runtime.py --apply` 的 r7 expand 步骤"
        )

        body = response.text
        assert "scripts/migrate_learning_runtime.py --apply" in body
        assert "r7 expand" in body
        assert "需执行" in body
        _assert_no_secret_leak(body)

        # 其余检查仍各自成立：是新增这一项把 ready 挡成 503，不是别的回归
        assert payload["checks"]["database"]["ok"] is True
        assert payload["checks"]["schema"]["ok"] is True
        assert payload["checks"]["storage"]["ok"] is True
        assert payload["checks"]["execution_ledger"]["ok"] is True
    finally:
        engine.dispose()


# ── ③ 缺 agent_runs 仍 503（R4 检查没有被替换掉）──────────────────────────

def test_ready_503_when_agent_runs_missing_even_if_approval_present(tmp_path):
    engine = _build_engine(tmp_path, drop=("agent_runs",))
    try:
        response = _ready_http(engine)
        assert response.status_code == 503, response.text
        payload = response.json()
        ledger = payload["checks"]["execution_ledger"]
        assert ledger["ok"] is False
        assert "agent_runs" in ledger["missing_tables"]
        assert "r4 expand" in ledger["hint"]
        # 审批表在，所以这一项不该误红
        assert payload["checks"]["approval_ledger"]["ok"] is True
        _assert_no_secret_leak(response.text)
    finally:
        engine.dispose()


# ── ④ DB 不可达 ⇒ 两项账本检查都 skipped（不误报成“表缺失”）────────────────

def test_ready_skips_ledger_checks_when_database_unreachable():
    import tempfile

    from sqlalchemy import create_engine as _create_engine

    bad_engine = _create_engine(
        f"sqlite:///{tempfile.mkdtemp(prefix='r8a-bad-')}/missing_dir/db.sqlite3"
    )
    response = _ready_http(bad_engine)
    assert response.status_code == 503, response.text
    payload = response.json()
    assert payload["checks"]["execution_ledger"]["skipped"] is True
    assert payload["checks"]["approval_ledger"]["skipped"] is True
    _assert_no_secret_leak(response.text)
