#!/usr/bin/env python3
"""学生认证（Part 1）显式 schema 迁移入口。

用法：

    python scripts/migrate_student_verification.py --plan       # 只读预览
    python scripts/migrate_student_verification.py --apply      # 幂等执行（缺什么补什么）
    python scripts/migrate_student_verification.py --plan --database-url sqlite:///./tmp.db

只做 expand：建 3 张新表（invite_codes / student_verifications /
student_verification_attempts）+ 给 ``users`` 补 9 列 + 唯一索引（student_no）。
**不 DROP、不回填、不改旧列**。MySQL / SQLite 均可；缺表/缺列才动。

账号级协议字段 ``agreement_version`` / ``agreement_accepted_at`` 在此一并补齐；
数据出境单独同意 ``cross_border_consent`` / ``_version`` / ``_at`` 亦在此补齐
（Part 1.6；NULL=未询问，只记录同意，不做模型路由）。
旧库若残留 ``users.privacy_consent_at`` 不主动 DROP（开发库手工处理即可），
逐次认证同意仍在 ``student_verifications.privacy_consent_at``。

生产执行方式：先 ``--plan`` 预览，确认后 ``--apply``；再跑一次 ``--plan`` 应全部
``present``（幂等）。MySQL 的 DDL 可能隐式提交，中断后重跑本命令即可续跑。
"""

from __future__ import annotations

import argparse
import os
import sys

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def _q(name: str) -> str:
    """标识符引用（反引号在 MySQL 与 SQLite 上都被接受）。"""
    return "`" + str(name).replace("`", "``") + "`"


# 学生认证新增表（表名与 models/student_verification.py 一一对应）。
TABLES = ("invite_codes", "student_verifications", "student_verification_attempts")

# users 新增列：(列名, 类型)。只加列，不 DROP、不回填。
USERS_COLUMNS = (
    ("student_verified", "BOOLEAN NOT NULL DEFAULT 0"),
    ("student_verified_at", "DATETIME NULL"),
    ("student_no", "VARCHAR(32) NULL"),
    ("verification_source", "VARCHAR(16) NULL"),
    # 账号级协议同意（Part 1.5）：版本号 + 同意时间。
    ("agreement_version", "VARCHAR(32) NULL"),
    ("agreement_accepted_at", "DATETIME NULL"),
    # 数据出境单独同意（Part 1.6）：NULL=未询问；1=同意；0=拒绝。
    ("cross_border_consent", "BOOLEAN NULL"),
    ("cross_border_consent_version", "VARCHAR(32) NULL"),
    ("cross_border_consent_at", "DATETIME NULL"),
)

# users.student_no 唯一索引（一个学号只能绑一个账号；NULL 不参与唯一性）。
UNIQUE_INDEX = ("uq_users_student_no", "users", ("student_no",))


def _engine_from_args(args):
    from sqlalchemy import create_engine

    if args.database_url:
        return create_engine(args.database_url, pool_pre_ping=True)
    from models.database import engine
    return engine


def _table_columns(engine, table):
    from sqlalchemy import inspect as _inspect

    inspector = _inspect(engine)
    if table not in inspector.get_table_names():
        return None
    return [c["name"] for c in inspector.get_columns(table)]


def _has_equivalent_unique_index(engine, table, columns):
    from sqlalchemy import inspect as _inspect

    inspector = _inspect(engine)
    if table not in inspector.get_table_names():
        return False
    wanted = tuple(columns)
    for idx in inspector.get_indexes(table):
        if tuple(idx.get("column_names") or ()) == wanted and bool(idx.get("unique")):
            return True
    for uc in inspector.get_unique_constraints(table):
        if tuple(uc.get("column_names") or ()) == wanted:
            return True
    return False


def plan(engine) -> list:
    """只读预览：每张新表 / 每个新列 / 唯一索引的当前状态与将执行的 DDL。"""
    rows = []
    for table in TABLES:
        present = _table_columns(engine, table) is not None
        rows.append({
            "name": f"create_table.{table}",
            "table": table,
            "column": "",
            "state": "present" if present else "pending",
            "ddl": f"CREATE TABLE {_q(table)} (...)  -- from models.student_verification",
        })
    cols = _table_columns(engine, "users")
    for column, type_sql in USERS_COLUMNS:
        if cols is None:
            state = "missing_table"
        elif column in cols:
            state = "present"
        else:
            state = "pending"
        rows.append({
            "name": f"add_column.users.{column}",
            "table": "users",
            "column": column,
            "state": state,
            "ddl": f"ALTER TABLE {_q('users')} ADD COLUMN {_q(column)} {type_sql}",
        })
    index_name, table, index_cols = UNIQUE_INDEX
    if cols is None:
        state = "missing_table"
    elif "student_no" not in cols:
        state = "pending"  # 列还没建，索引依赖该列
    elif _has_equivalent_unique_index(engine, table, index_cols):
        state = "present"
    else:
        state = "pending"
    rows.append({
        "name": f"add_index.{index_name}",
        "table": table,
        "column": index_cols[0],
        "state": state,
        "ddl": f"CREATE UNIQUE INDEX {_q(index_name)} ON {_q(table)} ({_q(index_cols[0])})",
    })
    return rows


def apply(engine) -> dict:
    """幂等执行：只创建缺失表 / 补缺失列 / 补唯一索引。"""
    from sqlalchemy import text

    from models.database import load_all_models
    from models.orm import Base

    result = {"tables_created": [], "columns_added": [], "indexes_created": []}

    missing_tables = [t for t in TABLES if _table_columns(engine, t) is None]
    if missing_tables:
        load_all_models(strict=True)
        for table in missing_tables:
            Base.metadata.tables[table].create(bind=engine, checkfirst=True)
            result["tables_created"].append(table)

    cols = _table_columns(engine, "users")
    if cols is not None:
        for column, type_sql in USERS_COLUMNS:
            if column not in cols:
                with engine.begin() as conn:
                    conn.execute(text(
                        f"ALTER TABLE {_q('users')} ADD COLUMN {_q(column)} {type_sql}"
                    ))
                result["columns_added"].append(f"users.{column}")
                cols.append(column)

    index_name, table, index_cols = UNIQUE_INDEX
    cols = _table_columns(engine, table)
    if cols is not None and index_cols[0] in cols and not _has_equivalent_unique_index(engine, table, index_cols):
        with engine.begin() as conn:
            conn.execute(text(
                f"CREATE UNIQUE INDEX {_q(index_name)} ON {_q(table)} ({_q(index_cols[0])})"
            ))
        result["indexes_created"].append(index_name)

    return result


def _print_plan(rows) -> None:
    width = max((len(r["name"]) for r in rows), default=10)
    print(f"{'step'.ljust(width)}  {'state':<14} table.column")
    print("-" * (width + 32 + 24))
    for row in rows:
        target = f"{row['table']}.{row['column']}" if row["column"] else row["table"]
        print(f"{row['name'].ljust(width)}  {row['state']:<14} {target}")
        if row["state"] == "pending" and row["ddl"]:
            print(f"{'':<{width}}  {'':<14}   {row['ddl']}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="学生认证 schema 迁移（Part 1）：只读 --plan / 显式 --apply")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="只读预览（默认）")
    mode.add_argument("--apply", action="store_true", help="执行 pending 步骤（幂等）")
    parser.add_argument("--database-url", default="",
                        help="覆盖 DATABASE_URL（默认用 config 里的库）")
    args = parser.parse_args(argv)

    try:
        engine = _engine_from_args(args)
    except Exception as exc:  # pragma: no cover
        print(f"ERROR: 无法创建数据库引擎: {exc}", file=sys.stderr)
        return 1

    rows = plan(engine)
    counts: dict = {}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1

    if not args.apply:
        _print_plan(rows)
        print(f"\nsummary: {counts}")
        return 0

    result = apply(engine)
    after = plan(engine)
    after_counts: dict = {}
    for row in after:
        after_counts[row["state"]] = after_counts.get(row["state"], 0) + 1
    print(f"tables_created: {result['tables_created'] or '-'}")
    print(f"columns_added: {result['columns_added'] or '-'}")
    print(f"indexes_created: {result['indexes_created'] or '-'}")
    print(f"summary: {after_counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
