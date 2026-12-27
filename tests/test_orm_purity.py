"""
R1b-B1 — 模型注册层（models.orm）纯注册 / 零副作用契约测试。

证据分层：
  * 隔离子进程（全新解释器，结果写入临时文件，不用管道）验证 import 期零副作用：
    不读 config、不建默认 engine、不加载 models.database、不创建 data/kaoxiang.db；
    同时核对 ``Base.metadata.tables`` 表集合与 12f36c5 基线一致。
  * 进程内验证：单一共享 Base、database 再导出全等、strict 必需模型缺失即抛
    （负对照）、strict=False 兼容入口、考向库惰性化与可配置。
  * 逐表结构（列/类型/FK/约束/索引）另在本 PR 的独立复跑里用 SHA-256 对照
    基线 ``git show 12f36c5:models/database.py``（见交付说明）。
"""

import ast
import importlib
import json
import os
import subprocess
import sys

import pytest

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# 12f36c5 主 Base 在 load_all_models() 后的表集合（38 张），冻结为契约。
# R4 expand-only 账本新增 2 张（agent_runs / tool_invocations）→ 40 张；
# R7 审批持久化新增 1 张（approval_records）→ 41 张；
# R8b IRQ 去重新增 1 张（interrupt_records）→ 42 张。此处只更新冻结基线数据，
# 断言语句（set(...) == _BASELINE_TABLES）逐字不变。
# R9 外部投递账本新增 1 张（reply_deliveries）→ 43 张。此处只更新冻结基线数据，
# 断言语句（set(...) == _BASELINE_TABLES）逐字不变。
# 学生认证（Part 1）新增 3 张（invite_codes / student_verifications /
# student_verification_attempts）→ 46 张。同样只更新冻结基线数据，断言逐字不变。
# R10 AGSX 远程沙箱新增 2 张（agent_sandboxes / sandbox_events）→ 48 张。
# 只更新冻结基线数据，断言语句逐字不变。
_BASELINE_TABLES = frozenset({
    "agent_buffers", "agent_config", "agent_profiles", "agent_runs", "agent_sandboxes",
    "agent_templates", "agent_usage_log", "app_data", "approval_records", "chat_history",
    "conversation_sessions",
    "fe_publishes", "file_permissions", "group_members", "group_messages",
    "group_moments", "groups", "interrupt_records", "invite_codes", "llm_stats",
    "organizations", "sandbox_tokens",
    "reply_deliveries", "sandbox_events", "scheduled_tasks", "schema_version", "share_mappings", "share_references",
    "static_site_usage", "static_site_visit_logs", "static_sites",
    "student_verification_attempts", "student_verifications",
    "system_config", "uploaded_files", "user_links", "user_points",
    "tool_invocations", "user_workspace", "users", "vocabulary_words", "wechat_binding",
    "wechat_messages", "zentrim_blocks", "zentrim_entries", "zentrim_references",
    "zentrim_timeline_entries", "zentrim_timelines",
})

# 从 database.py 原样搬入 orm.py 的 24 个主 Base ORM 类。
_ORM_CLASS_NAMES = (
    "User", "UserLink", "UserWorkspace", "WeChatBinding", "WeChatMessage",
    "UploadedFile", "FilePermission", "AgentConfig", "AgentUsageLog",
    "ConversationSession", "ScheduledTask", "UserPoints", "LLMStat",
    "ShareMapping", "ShareReference", "StaticSite", "StaticSiteUsage",
    "StaticSiteVisitLog", "ChatHistory", "VocabularyWord", "SystemConfig",
    "SandboxToken", "AgentTemplate", "SchemaVersion",
)


def _run_isolated(script: str):
    """在全新解释器里跑 script，结果写入临时 JSON 文件后返回 (returncode, dict)。

    不使用 capture_output / 管道（Windows 沙箱禁止命名管道），子进程把结果
    写文件，stdout/stderr 继承由 pytest 捕获，便于失败时排错。
    """
    import tempfile

    fd, path = tempfile.mkstemp(prefix="feclaw_orm_purity_", suffix=".json")
    os.close(fd)
    wrapped = script.replace("__RESULT_PATH__", repr(path))
    env = dict(os.environ)
    env["PYTHONPATH"] = _PROJECT_ROOT
    for _k in ("DATABASE_URL", "SETUP_COMPLETE", "JWT_SECRET"):
        env.pop(_k, None)
    proc = subprocess.run(
        [sys.executable, "-c", wrapped],
        cwd=_PROJECT_ROOT,
        env=env,
    )
    data = None
    try:
        with open(path, "r", encoding="utf-8") as _f:
            data = json.load(_f)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return proc.returncode, data


# ── 隔离子进程：import 期零副作用 + 基线表集合 ──────────────────────────

def test_orm_and_group_import_are_side_effect_free():
    script = r'''
import json, os, sys
result = {}
default_db = os.path.join(os.getcwd(), "data", "kaoxiang.db")
result["kaoxiang_db_before"] = os.path.exists(default_db)

import models.orm as orm
import models.group as group
import models.kaoxiang_models as kx

result["config_loaded"] = "config" in sys.modules
result["models_database_loaded"] = "models.database" in sys.modules
result["orm_has_engine"] = hasattr(orm, "engine")
result["orm_has_sessionlocal"] = hasattr(orm, "SessionLocal")
result["group_base_is_orm_base"] = group.Base is orm.Base
import models
result["from_models_base_is_orm_base"] = models.Base is orm.Base
result["kx_has_engine"] = hasattr(kx, "engine")
result["kx_has_sessionlocal"] = hasattr(kx, "SessionLocal")
result["kx_has_db_path"] = hasattr(kx, "DB_PATH")

# 严格注册后主 Base 表集合与 12f36c5 基线一致
orm.load_all_models()
result["tables"] = sorted(orm.Base.metadata.tables)
result["groups_fk_targets"] = sorted(
    fk.target_fullname for fk in orm.Base.metadata.tables["groups"].foreign_keys
)
result["kaoxiang_db_after"] = os.path.exists(default_db)

with open(__RESULT_PATH__, "w", encoding="utf-8") as f:
    json.dump(result, f)
'''
    rc, data = _run_isolated(script)
    assert rc == 0, f"isolated purity subprocess failed (rc={rc})"
    assert data is not None, "isolated subprocess wrote no result"

    # 不读 config、不加载生产默认 adapter、不建默认 engine
    assert data["config_loaded"] is False
    assert data["models_database_loaded"] is False
    assert data["orm_has_engine"] is False
    assert data["orm_has_sessionlocal"] is False
    # 考向库惰性化：import 不再产生 engine / SessionLocal / 顶层 DB_PATH
    assert data["kx_has_engine"] is False
    assert data["kx_has_sessionlocal"] is False
    assert data["kx_has_db_path"] is False
    # import 期未创建 data/kaoxiang.db
    assert data["kaoxiang_db_before"] is False
    assert data["kaoxiang_db_after"] is False

    # 单一共享 Base / from models import Base 零副作用可达
    assert data["group_base_is_orm_base"] is True
    assert data["from_models_base_is_orm_base"] is True

    # Base.metadata.tables 集合与基线逐表一致
    assert set(data["tables"]) == _BASELINE_TABLES
    # group 的 ForeignKey("organizations.id") 要求严格 import organization
    assert "organizations.id" in data["groups_fk_targets"]


# ── orm.py 静态纯度：无 config / create_engine / sessionmaker / 文件系统读取 ──

def test_orm_module_source_is_pure_registration():
    path = os.path.join(_PROJECT_ROOT, "models", "orm.py")
    with open(path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=path)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module == "config" or node.module == "os"):
            pytest.fail(f"models/orm.py 不得 import {node.module}")
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in ("config", "os"), \
                    f"models/orm.py 不得 import {alias.name}"
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
            assert name not in ("create_engine", "sessionmaker"), \
                f"models/orm.py 不得调用 {name}"


# ── 单一 Base 与默认生产适配器再导出等价 ────────────────────────────────

def test_single_shared_base_and_database_reexports():
    import models.orm as orm
    import models.database as db
    import models.group as group

    assert db.Base is orm.Base
    assert group.Base is orm.Base
    for name in _ORM_CLASS_NAMES:
        assert getattr(db, name) is getattr(orm, name), name
    # load_all_models 是 orm 严格实现的再导出（同对象）
    assert db.load_all_models is orm.load_all_models
    # 生产默认适配仍完整保留（B1 不改行为）
    for name in ("engine", "SessionLocal", "get_db", "init_db", "Base", "AgentProfile"):
        assert hasattr(db, name), name
    assert callable(db.get_db) and callable(db.init_db)

    # REQUIRED 主 Base 模块集合 + kaoxiang 独立登记 + 纯 dataclass 分类
    assert set(orm.REQUIRED_MODEL_MODULES) == {
        "agent_profile", "agent_buffer", "fehub", "group", "organization", "zentrim",
    }
    assert tuple(orm.SIDE_EFFECT_MODULES) == ("kaoxiang_models",)
    assert set(orm.PURE_DATACLASS_MODULES) == {"chat", "chat_input"}
    # chat / chat_input / kaoxiang 均不在主 Base 注册元组
    assert not (set(orm.SIDE_EFFECT_MODULES) | set(orm.PURE_DATACLASS_MODULES)) & set(
        orm.REQUIRED_MODEL_MODULES
    )


# ── 负对照：必需模型 import 失败，strict=True 必须抛、strict=False 兼容不抛 ──

def test_strict_raises_when_required_module_missing(monkeypatch):
    import models.orm as orm

    real_import = importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name == "models.group":
            raise ImportError("simulated missing models.group for negative control")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", fake_import)

    # 正对照：strict=True（默认）对必需模块缺失即抛，绝不静默吞
    with pytest.raises(ImportError):
        orm.load_all_models(strict=True)
    with pytest.raises(ImportError):
        orm.load_all_modules(strict=True)

    # strict=False 仅作兼容入口：复刻旧「静默跳过」语义，不抛
    orm.load_all_models(strict=False)


# ── 考向库：惰性、可配置、默认适配包装仍在 ──────────────────────────────

def test_kaoxiang_database_is_lazy_and_configurable(tmp_path):
    import models.kaoxiang_models as kx

    assert not hasattr(kx, "engine")
    assert not hasattr(kx, "SessionLocal")
    assert not hasattr(kx, "DB_PATH")
    assert hasattr(kx, "KaoXiangBase") and hasattr(kx, "KaoxiangKaodian")
    assert hasattr(kx, "KaoXiangDatabase") and hasattr(kx, "create_kaoxiang_database")
    assert callable(kx.get_kaoxiang_session) and callable(kx.init_kaoxiang_db)
    assert kx.KaoxiangKaodian.__tablename__ == "kaoxiang_kaodian"

    custom = tmp_path / "custom_kaoxiang.db"
    kdb = kx.create_kaoxiang_database(str(custom))
    assert isinstance(kdb, kx.KaoXiangDatabase)
    assert kdb.db_path == str(custom)
    # 构造本身不建文件（engine 惰性）；显式 init_db() 才落库
    assert not custom.exists()
    kdb.init_db()
    assert custom.exists()
    s = kdb.get_session()
    try:
        assert s.query(kx.KaoxiangKaodian).count() == 0
    finally:
        s.close()


def test_kaoxiang_default_wrappers_present_for_import_script():
    # scripts/import_qiyixian_kaoxiang.py:10 的导入必须不改即工作
    from models.kaoxiang_models import (
        init_kaoxiang_db, get_kaoxiang_session, KaoxiangKaodian,
    )
    assert callable(init_kaoxiang_db)
    assert callable(get_kaoxiang_session)
    assert KaoxiangKaodian.__tablename__ == "kaoxiang_kaodian"
