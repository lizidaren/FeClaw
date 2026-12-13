r"""R10a commit1 —— ``/ready`` 增加 ``reply_deliveries`` 投递账本检查。

背景（R9 交接「未验证/欠账」第 5 条）
------------------------------------
``FECLAW_REPLY_DELIVERY`` 开启后，发送边界会先写 ``reply_deliveries`` 再发送；
若生产库只跑了旧迁移、没跑 r9 expand，投递账本不可用会**退化到直接发送**
（``dispatch_once`` 的降级路径），等于静默关掉幂等。R9 的 ``main.py`` 不在写入
范围，所以 ``/ready`` 仍报 ready。本文件锁定 R10a 的修复：

1. 全部账本表齐（database / schema / execution_ledger / approval_ledger /
   interrupt_ledger / reply_delivery_ledger / storage）⇒ 200 ready；
2. 缺 ``reply_deliveries`` ⇒ 503 + 精确的 r9 expand 指引，其余检查项不受影响；
3. DB 不可达 ⇒ 该项与既有 ledger 检查一致地 ``skipped``（不伪装成缺表）；
4. 只读：只发 inspector 读表名，不建表/不写库；不回显 DSN/凭证/堆栈。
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

R9_HINT = "需执行 `scripts/migrate_learning_runtime.py --apply` 的 r9 expand 步骤"

# 既有六项 + 本 commit 新增的 reply_delivery_ledger。
EXPECTED_CHECKS = (
    "database",
    "schema",
    "execution_ledger",
    "approval_ledger",
    "interrupt_ledger",
    "reply_delivery_ledger",
    "storage",
)


def _build_db(tmp_path, name):
    load_all_models(strict=True)
    engine = create_engine(
        f"sqlite:///{tmp_path / name}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return engine


def _ready_http(engine):
    """直接请求 /ready（不进 lifespan，因此不会跑启动期 DDL/admin 重置）。"""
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


def test_ready_ok_when_all_ledgers_present(tmp_path):
    engine = _build_db(tmp_path, "r10a_ready_ok.sqlite")
    try:
        response = _ready_http(engine)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "ready"

        checks = payload["checks"]
        assert set(checks) == set(EXPECTED_CHECKS), checks.keys()
        for name in EXPECTED_CHECKS:
            assert checks[name]["ok"] is True, (name, checks[name])

        ledger = checks["reply_delivery_ledger"]
        assert ledger["required_tables"] == ["reply_deliveries"]
        assert ledger["missing_tables"] == []
        assert "hint" not in ledger
        assert "r9 expand" not in response.text
    finally:
        engine.dispose()


def test_ready_503_when_reply_deliveries_missing(tmp_path):
    engine = _build_db(tmp_path, "r10a_ready_missing.sqlite")
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE reply_deliveries"))
    try:
        response = _ready_http(engine)
        assert response.status_code == 503, response.text
        payload = response.json()
        assert payload["status"] == "unhealthy"

        ledger = payload["checks"]["reply_delivery_ledger"]
        assert ledger["ok"] is False
        assert ledger["required_tables"] == ["reply_deliveries"]
        assert ledger["missing_tables"] == ["reply_deliveries"]
        assert ledger["hint"] == R9_HINT
        assert "r9 expand" in response.text

        # 其余检查项不受影响：缺投递表不污染 database/schema/其它账本/storage 的判定
        for name in ("database", "schema", "execution_ledger",
                     "approval_ledger", "interrupt_ledger", "storage"):
            assert payload["checks"][name]["ok"] is True, (name, payload["checks"][name])

        # 只读检查：缺表时也不会被 /ready 建回来
        with engine.connect() as conn:
            names = {r[0] for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'"))}
        assert "reply_deliveries" not in names, "/ready 不得建表"
    finally:
        engine.dispose()


def test_reply_delivery_ledger_skipped_when_database_unreachable(tmp_path):
    bad_engine = create_engine(
        f"sqlite:///{tmp_path / 'missing_dir' / 'db.sqlite3'}"
    )
    try:
        response = _ready_http(bad_engine)
        assert response.status_code == 503, response.text
        payload = response.json()
        assert payload["checks"]["database"]["ok"] is False
        # 与既有 execution_ledger / approval_ledger / interrupt_ledger 完全一致：
        # DB 不通就不单独判缺表，而是明确 skipped。
        expected = {"ok": False, "skipped": True, "reason": "database-unavailable"}
        assert payload["checks"]["reply_delivery_ledger"] == expected

        # 不泄露 DSN / 凭证 / 堆栈
        body = response.text.lower()
        for secret_hint in ("password", "mysql+pymysql", "sqlite:/"):
            assert secret_hint not in body, f"/ready 泄露了内部信息: {secret_hint}"
        error = payload["checks"]["database"]["error"]
        assert isinstance(error, str) and error and "sqlite" not in error.lower()
    finally:
        bad_engine.dispose()
