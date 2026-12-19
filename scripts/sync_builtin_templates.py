#!/usr/bin/env python3
"""内置 Agent 模板同步脚本（幂等）。

把 ``services.template_manager.BUILTIN_TEMPLATES`` 中的 ``internal::*`` 模板
同步到数据库：

* ``--plan``   只读预览（默认），不改库；
* ``--apply``  执行更新/插入（幂等，可重复执行）。

只更新内置模板（``internal::*``），不动自定义模板；已有行只更新
``name/description/definition/version`` 四个字段（definition 包含
persona / welcome / starter_prompts）。缺失的内置模板按 seed 规则插入。
``seed_builtin_templates`` 只在空表时运行，生产已有 ``internal::learning``
行时用本脚本升级。

用法：
    python scripts/sync_builtin_templates.py --plan
    python scripts/sync_builtin_templates.py --apply
    python scripts/sync_builtin_templates.py --apply --database-url sqlite:///./tmp.db
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def _builtin_entries():
    from services.template_manager import BUILTIN_TEMPLATES, builtin_template_definition

    entries = []
    for tpl in BUILTIN_TEMPLATES:
        entries.append({
            "id": tpl["id"],
            "name": tpl["name"],
            "description": tpl["description"],
            "definition": builtin_template_definition(tpl),
            "version": tpl.get("version", "1.0.0"),
            "icon": tpl.get("icon", ""),
            "category": tpl.get("category", "general"),
            "sort_order": tpl.get("sort_order", 0),
            "tags": list(tpl.get("tags") or []),
        })
    return entries


def _changed_fields(row, entry) -> list:
    """返回现有行相对 BUILTIN_TEMPLATES 需要更新的字段名。"""
    changed = []
    if (row.name or "") != entry["name"]:
        changed.append("name")
    if (row.description or "") != entry["description"]:
        changed.append("description")
    if (row.definition or {}) != entry["definition"]:
        changed.append("definition")
    if (row.version or "") != entry["version"]:
        changed.append("version")
    return changed


def sync(db, *, apply: bool = False) -> dict:
    """同步 BUILTIN_TEMPLATES 到 db。apply=False 时不写库（只读预览）。

    返回 {"updated": [...], "inserted": [...], "unchanged": [...]}。
    每个条目：{"id", "fields": [...]}（inserted 的 fields 为 ["all"]）。
    """
    from models.database import AgentTemplate

    entries = _builtin_entries()
    result = {"updated": [], "inserted": [], "unchanged": []}
    now = datetime.utcnow()

    for entry in entries:
        row = db.query(AgentTemplate).filter(AgentTemplate.id == entry["id"]).first()
        if row is None:
            result["inserted"].append({"id": entry["id"], "fields": ["all"]})
            if apply:
                db.add(AgentTemplate(
                    id=entry["id"],
                    name=entry["name"],
                    description=entry["description"],
                    definition=entry["definition"],
                    is_builtin=True,
                    sort_order=entry["sort_order"],
                    category=entry["category"],
                    tags=entry["tags"],
                    language="zh-CN",
                    icon=entry["icon"],
                    compliance_status="passed",
                    compliance_category="education",
                    version=entry["version"],
                    created_at=now,
                    updated_at=now,
                ))
            continue

        # 只同步内置模板（internal::*）；自定义模板一律不碰。
        if not str(entry["id"]).startswith("internal::"):
            continue

        fields = _changed_fields(row, entry)
        if not fields:
            result["unchanged"].append({"id": entry["id"], "fields": []})
            continue
        result["updated"].append({"id": entry["id"], "fields": fields})
        if apply:
            row.name = entry["name"]
            row.description = entry["description"]
            row.definition = entry["definition"]
            row.version = entry["version"]
            row.updated_at = now

    if apply:
        db.commit()
    return result


def _print_result(result: dict, *, apply: bool) -> None:
    verb = "updated" if apply else "would update"
    if result["updated"]:
        for item in result["updated"]:
            print(f"{verb}: {item['id']} ({', '.join(item['fields'])})")
    else:
        print(f"{verb}: -")
    if result["inserted"]:
        for item in result["inserted"]:
            print(f"{'inserted' if apply else 'would insert'}: {item['id']}")
    else:
        print(f"{'inserted' if apply else 'would insert'}: -")
    print(f"unchanged: {len(result['unchanged'])}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="同步内置 Agent 模板（幂等）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="只读预览（默认）")
    mode.add_argument("--apply", action="store_true", help="执行更新/插入（幂等）")
    parser.add_argument("--database-url", default="",
                        help="覆盖 DATABASE_URL（默认用 config 里的库）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = parser.parse_args(argv)

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    if args.database_url:
        engine = create_engine(args.database_url, pool_pre_ping=True)
        from models.database import AgentTemplate
        AgentTemplate.__table__.create(bind=engine, checkfirst=True)
        session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    else:
        from models.database import SessionLocal
        session_factory = SessionLocal

    db = session_factory()
    try:
        result = sync(db, apply=bool(args.apply))
    finally:
        db.close()

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        _print_result(result, apply=bool(args.apply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
