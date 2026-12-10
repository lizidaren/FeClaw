r"""R5a / A.9.1 —— ``/ready`` 的 R4 执行账本表存在性门禁（只读，不触碰真实生产库）。

背景
----
R4 是 expand-only、不接流量的一刀：两张新表 ``agent_runs`` / ``tool_invocations``
由 ``scripts/migrate_learning_runtime.py --apply`` 的 r4 expand 步骤显式建立。R4
刻意没改 ``main.py`` 的 ``/ready``（怕破坏 ``test_health_checks`` fixture 与路由指纹），
于是「生产库跑了旧迁移但没跑 r4 expand」时 ``/ready`` 仍返回 ready —— R5b 一接流量
才会在运行时炸，这是接流量前的**静默失效**缺口。

本文件验证 commit1 补上的那个**轻量只读存在性检查**：

* 两张表齐 ⇒ 200 / ``status == "ready"``，且既有 database/schema/storage 检查结构不变
  （只多一项 ``execution_ledger``，正常路径不出现迁移指引）；
* 缺任一张 ⇒ 503 / ``status == "unhealthy"``，JSON 明确写
  「需执行 `scripts/migrate_learning_runtime.py --apply` 的 r4 expand 步骤」，
  ``missing_tables`` 点名缺的表；
* 响应不泄漏凭证 / DSN / 异常文本 / 堆栈（只回异常**类名**）。

全部用临时 SQLite 文件 + 被 patch 的 ``_ready_engine`` / ``_check_storage``，
不进入 lifespan、不跑启动期 DDL、不连生产库。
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

R4_TABLES = ("agent_runs", "tool_invocations")


def _build_engine(tmp_path, drop=()):
    """建一个「已跑过 r4 expand」的临时 SQLite：40 张表（含两张 R4 账本表）。

    用生产语义 ``load_all_models(strict=True)`` + ``create_all`` 保证两张 R4 表都在
    ``Base.metadata``；再按 ``drop`` DROP 掉其中一张，模拟「没跑 r4 expand」的旧库。
    只读检查用的是 inspector 读表名，所以 DROP 的物理表就是检查对象。
    """
    load_all_models(strict=True)
    db_file = tmp_path / "ready.sqlite"
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=engine)
    if drop:
        with engine.begin() as conn:
            for table in drop:
                conn.execute(text(f"DROP TABLE {table}"))
    return engine


def _ready_http(engine):
    """用 TestClient 请求 /ready；不进入 lifespan，因此不会跑启动期 DDL/admin 重置。

    与 tests/test_health_checks.py 的 ``_ready_http`` 同构：替换 ``_ready_engine``
    指向临时库、把 ``_check_storage`` 补丁为可用（不依赖真实磁盘/COS 配置）。
    """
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


def test_ready_when_both_ledger_tables_present(tmp_path):
    """表齐 ⇒ ready；正常路径结构不变（只是多一项 execution_ledger 检查）。"""
    engine = _build_engine(tmp_path, drop=())
    try:
        response = _ready_http(engine)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "ready"

        checks = payload["checks"]
        # 既有三项检查仍旧在、仍旧 ok（结构/顺序语义不变）
        assert checks["database"]["ok"] is True
        assert checks["schema"]["ok"] is True
        assert checks["storage"]["ok"] is True
        # 新增的第四项检查：表齐 ⇒ ok
        assert checks["execution_ledger"]["ok"] is True
        assert checks["execution_ledger"]["missing_tables"] == []
        # 健康路径：新增检查本身不携带迁移指引（hint 只在失败形态出现）。
        # 注意：既有 schema 的 version_note 本就含 migrate 脚本名（"unrecorded" 说明），
        # 那是旧结构、不是本检查输出，所以只对 execution_ledger 的 hint 作精确断言。
        assert "hint" not in checks["execution_ledger"]
        assert "r4 expand" not in response.text
    finally:
        engine.dispose()


@pytest.mark.parametrize("missing", ["agent_runs", "tool_invocations"])
def test_ready_503_when_one_ledger_table_missing(tmp_path, missing):
    """缺任一张 ⇒ 503，JSON 明确写迁移指引、点名缺表，且不泄漏凭证/异常细节。"""
    engine = _build_engine(tmp_path, drop=(missing,))
    try:
        response = _ready_http(engine)
        assert response.status_code == 503, response.text
        payload = response.json()
        assert payload["status"] == "unhealthy"

        ledger = payload["checks"]["execution_ledger"]
        assert ledger["ok"] is False
        assert missing in ledger["missing_tables"]
        assert ledger["required_tables"] == list(R4_TABLES)

        # 明确写「需执行 scripts/migrate_learning_runtime.py --apply 的 r4 expand 步骤」
        body = response.text
        assert "scripts/migrate_learning_runtime.py --apply" in body
        assert "r4 expand" in body
        assert "需执行" in body

        # 不泄漏凭证 / DSN / 异常文本 / 堆栈
        for secret_hint in ("password", "mysql+pymysql", "sqlite:/", "Traceback",
                            "SELECT 1", "conn.execute"):
            assert secret_hint not in body, f"/ready 泄露了内部信息: {secret_hint}"

        # 其余检查仍各自成立（证明是「新增这一项」把 ready 挡成 503，不是别的回归）
        assert payload["checks"]["database"]["ok"] is True
        assert payload["checks"]["schema"]["ok"] is True
        assert payload["checks"]["storage"]["ok"] is True
    finally:
        engine.dispose()
