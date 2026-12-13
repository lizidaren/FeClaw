"""
学生认证 Part 1 —— 显式迁移（scripts/migrate_student_verification.py）。

覆盖：``--plan`` 只读、``--apply`` 幂等（SQLite）；真实 MySQL 标记 ``-m mysql``
（缺 TEST_DATABASE_URL 时 skip，不拿 SQLite 冒充）。
"""

import importlib.util
import os
import sys

import pytest
from sqlalchemy import create_engine

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_SCRIPT = os.path.join(_ROOT, "scripts", "migrate_student_verification.py")


def _load_module():
    spec = importlib.util.spec_from_file_location("migrate_student_verification", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def _mod():
    return _load_module()


@pytest.fixture
def sqlite_engine(tmp_path):
    from sqlalchemy import text

    engine = create_engine(f"sqlite:///{tmp_path / 'sv_migrate.sqlite'}")
    # 模拟既有旧库：只建一张「没有学生认证新列」的基础 users 表。
    # （不能用当前 ORM 建 users —— 当前模型已含新列，会让迁移步骤「假 present」。）
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY, "
            "username VARCHAR(64) NOT NULL, "
            "password_hash VARCHAR(128) NOT NULL)"
        ))
    yield engine
    engine.dispose()


def _states(rows):
    return {row["name"]: row["state"] for row in rows}


def test_plan_is_read_only(_mod, sqlite_engine):
    from sqlalchemy import inspect

    rows = _mod.plan(sqlite_engine)
    # 全新库：3 表 pending、9 列 pending、唯一索引 pending
    states = _states(rows)
    assert states["create_table.invite_codes"] == "pending"
    assert states["add_column.users.student_verified"] == "pending"
    assert states["add_column.users.agreement_version"] == "pending"
    assert states["add_column.users.agreement_accepted_at"] == "pending"
    assert states["add_column.users.cross_border_consent"] == "pending"
    assert states["add_column.users.cross_border_consent_version"] == "pending"
    assert states["add_column.users.cross_border_consent_at"] == "pending"
    assert states["add_index.uq_users_student_no"] == "pending"
    # 账号级 privacy_consent_at 已从 users 迁移清单移除（逐次认证同意留在
    # student_verifications 表，不迁移 users 列）
    assert "add_column.users.privacy_consent_at" not in states

    # 只读：plan 之后没有任何表/列被创建
    insp = inspect(sqlite_engine)
    assert "invite_codes" not in insp.get_table_names()


def test_apply_is_idempotent(_mod, sqlite_engine):
    from sqlalchemy import inspect

    first = _mod.apply(sqlite_engine)
    assert set(first["tables_created"]) == {
        "invite_codes", "student_verifications", "student_verification_attempts",
    }
    assert "users.student_verified" in first["columns_added"]
    assert "users.student_no" in first["columns_added"]
    assert "users.agreement_version" in first["columns_added"]
    assert "users.agreement_accepted_at" in first["columns_added"]
    assert "users.cross_border_consent" in first["columns_added"]
    assert "users.cross_border_consent_version" in first["columns_added"]
    assert "users.cross_border_consent_at" in first["columns_added"]
    assert "users.privacy_consent_at" not in first["columns_added"]
    assert "uq_users_student_no" in first["indexes_created"]

    # 第二次 apply：不再有任何变更（幂等）
    second = _mod.apply(sqlite_engine)
    assert second["tables_created"] == []
    assert second["columns_added"] == []
    assert second["indexes_created"] == []

    # plan 全 present
    states = _states(_mod.plan(sqlite_engine))
    assert all(s == "present" for s in states.values()), states

    # 唯一索引确实落地
    insp = inspect(sqlite_engine)
    uniques = [tuple(i.get("column_names") or ()) for i in insp.get_indexes("users")
               if i.get("unique")]
    assert ("student_no",) in uniques


@pytest.mark.mysql
def test_apply_idempotent_on_mysql(_mod, mysql_engine):
    """真实 MySQL 上建表/加列/唯一索引幂等（仅 -m mysql 时运行）。"""
    first = _mod.apply(mysql_engine)
    second = _mod.apply(mysql_engine)
    assert second["tables_created"] == []
    assert second["columns_added"] == []
    assert second["indexes_created"] == []
    states = _states(_mod.plan(mysql_engine))
    assert all(s == "present" for s in states.values()), states
