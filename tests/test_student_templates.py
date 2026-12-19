"""学习向导内置模板（Part 3A/3B）测试。

覆盖：
1. BUILTIN_TEMPLATES 中 internal::learning 的 persona / welcome / starter_prompts / version；
2. seed_builtin_templates 写入 definition（含 welcome / starter_prompts）与 version；
3. scripts/sync_builtin_templates.py --plan 只读、--apply 更新旧 definition、幂等；
4. 只更新内置模板，不动自定义模板。
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys

import pytest

from services.template_manager import (
    BUILTIN_TEMPLATES,
    TemplateManager,
    builtin_template_definition,
)

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_SCRIPT = os.path.join(_ROOT, "scripts", "sync_builtin_templates.py")


def _load_sync_module():
    spec = importlib.util.spec_from_file_location("sync_builtin_templates", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _learning_entry():
    return next(t for t in BUILTIN_TEMPLATES if t["id"] == "internal::learning")


# ======================================================================
# 1. 内置模板内容
# ======================================================================

def test_learning_template_metadata_and_persona():
    entry = _learning_entry()
    assert entry["name"] == "学习向导"
    assert entry["description"] == "看题、理思路、整理知识"
    assert entry["version"] == "1.2.0"

    persona = entry["persona"]
    for phrase in (
        "# 学习向导",
        "你是一位学习向导。",
        "## A. 分析题目 / 材料",
        "## B. 整理知识模块",
        "knowledge_search",
        "knowledge_get",
        "web_search",
        "create_share_link",
        "静默内化",
        "/workspace/agent/memory.md",
    ):
        assert phrase in persona, phrase
    assert "学习助手" not in persona

    assert "welcome" in entry
    welcome = entry["welcome"]
    assert "{username}" in welcome
    assert "😜" in welcome
    assert welcome == (
        "Hello~{username}！ 我是你的AI学习向导，能帮你解题、管理错题、整理知识点，当然也不只是这些事！\n"
        "\n"
        "举个例子，你可以让我帮你整理高中化学必修一的提纲，要不试试？很乐意帮到你！😜"
    )
    assert entry["starter_prompts"] == [
        "帮我整理高中化学必修一的提纲",
        "分析这道题",
        "把这个知识点讲透",
        "帮我读懂这份材料",
    ]


def test_builtin_template_definition_includes_welcome_and_starter_prompts():
    entry = _learning_entry()
    definition = builtin_template_definition(entry)
    assert definition["persona"] == entry["persona"]
    assert definition["welcome"] == entry["welcome"]
    assert definition["starter_prompts"] == entry["starter_prompts"]


def test_seed_builtin_templates_writes_definition_and_version(isolated_runtime):
    db = isolated_runtime.db.session_factory()
    try:
        count = TemplateManager.seed_builtin_templates(db)
        assert count == len(BUILTIN_TEMPLATES)
        row = TemplateManager.get_template(db, "internal::learning")
        assert row is not None
        assert row.version == "1.2.0"
        assert row.definition["welcome"] == _learning_entry()["welcome"]
        assert row.definition["starter_prompts"] == _learning_entry()["starter_prompts"]
        assert "静默内化" in row.definition["persona"]
    finally:
        db.close()


# ======================================================================
# 2. sync_builtin_templates 脚本
# ======================================================================

def _seed_old_learning(db):
    """写入一条旧的 internal::learning 记录（旧 definition/version）。"""
    from models.database import AgentTemplate

    row = AgentTemplate(
        id="internal::learning",
        name="学习助手",
        description="旧描述",
        definition={"persona": "# 旧版 persona"},
        is_builtin=True,
        sort_order=2,
        category="learning",
        tags=[],
        language="zh-CN",
        icon="📚",
        compliance_status="passed",
        compliance_category="education",
        version="1.0.0",
    )
    db.add(row)
    db.commit()


def test_sync_plan_is_read_only(isolated_runtime):
    mod = _load_sync_module()
    db = isolated_runtime.db.session_factory()
    try:
        _seed_old_learning(db)
        result = mod.sync(db, apply=False)
        ids = {item["id"] for item in result["updated"]}
        assert "internal::learning" in ids
        learning = next(i for i in result["updated"] if i["id"] == "internal::learning")
        assert "definition" in learning["fields"]
        assert "version" in learning["fields"]
        # 缺失的内置模板会出现在 inserted（plan 不写库）
        assert "internal::default" in {i["id"] for i in result["inserted"]}

        row = TemplateManager.get_template(db, "internal::learning")
        assert row.version == "1.0.0"
        assert row.definition == {"persona": "# 旧版 persona"}
        # plan 不插入其他模板
        assert TemplateManager.get_template(db, "internal::default") is None
    finally:
        db.close()


def test_sync_apply_updates_old_definition_and_is_idempotent(isolated_runtime):
    mod = _load_sync_module()
    db = isolated_runtime.db.session_factory()
    try:
        _seed_old_learning(db)

        first = mod.sync(db, apply=True)
        assert "internal::learning" in {i["id"] for i in first["updated"]}
        # 其余内置模板缺失，会被插入
        assert "internal::default" in {i["id"] for i in first["inserted"]}

        row = TemplateManager.get_template(db, "internal::learning")
        assert row.name == "学习向导"
        assert row.description == "看题、理思路、整理知识"
        assert row.version == "1.2.0"
        assert row.definition["persona"] == _learning_entry()["persona"]
        assert row.definition["welcome"] == _learning_entry()["welcome"]
        assert row.definition["starter_prompts"] == _learning_entry()["starter_prompts"]

        second = mod.sync(db, apply=True)
        assert second["updated"] == []
        assert second["inserted"] == []
        assert len(second["unchanged"]) == len(BUILTIN_TEMPLATES)

        # 再跑一次 --plan 也不应报告任何待变更项
        plan = mod.sync(db, apply=False)
        assert plan["updated"] == []
        assert plan["inserted"] == []
    finally:
        db.close()


def test_sync_does_not_touch_custom_templates(isolated_runtime):
    mod = _load_sync_module()
    from models.database import AgentTemplate

    db = isolated_runtime.db.session_factory()
    try:
        custom = AgentTemplate(
            id="community::my-template",
            name="我的模板",
            description="自定义",
            definition={"persona": "custom persona"},
            is_builtin=False,
            sort_order=99,
            category="general",
            tags=[],
            language="zh-CN",
            icon="✨",
            compliance_status="passed",
            compliance_category="general",
            version="0.1.0",
        )
        db.add(custom)
        db.commit()

        mod.sync(db, apply=True)

        row = TemplateManager.get_template(db, "community::my-template")
        assert row is not None
        assert row.name == "我的模板"
        assert row.description == "自定义"
        assert row.definition == {"persona": "custom persona"}
        assert row.version == "0.1.0"
    finally:
        db.close()


def test_sync_cli_plan_and_apply_idempotent(tmp_path, capsys):
    mod = _load_sync_module()
    db_path = tmp_path / "templates.db"
    url = f"sqlite:///{db_path}"

    # 先建表并写入旧行
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from models.database import AgentTemplate

    engine = create_engine(url)
    AgentTemplate.__table__.create(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    db.add(AgentTemplate(
        id="internal::learning",
        name="学习助手",
        description="旧描述",
        definition={"persona": "old"},
        is_builtin=True,
        sort_order=2,
        category="learning",
        tags=[],
        language="zh-CN",
        icon="📚",
        compliance_status="passed",
        compliance_category="education",
        version="1.0.0",
    ))
    db.commit()
    db.close()

    assert mod.main(["--plan", "--database-url", url]) == 0
    plan_out = capsys.readouterr().out
    assert "would update: internal::learning" in plan_out

    # plan 不落库
    db = Session()
    assert db.query(AgentTemplate).filter(AgentTemplate.id == "internal::learning").first().version == "1.0.0"
    db.close()

    assert mod.main(["--apply", "--database-url", url]) == 0
    apply_out = capsys.readouterr().out
    assert "updated: internal::learning" in apply_out

    db = Session()
    row = db.query(AgentTemplate).filter(AgentTemplate.id == "internal::learning").first()
    assert row.version == "1.2.0"
    assert row.definition["welcome"] == _learning_entry()["welcome"]
    db.close()

    # 再 apply 一次：无 updated/inserted
    assert mod.main(["--apply", "--database-url", url]) == 0
    again_out = capsys.readouterr().out
    assert "updated: -" in again_out
    assert "inserted: -" in again_out
