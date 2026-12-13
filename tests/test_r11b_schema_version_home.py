"""R11b c2 — ``SCHEMA_VERSION`` 下移到 models 层（models 不再依赖 services）。

R11a 门禁的最后一条违规：``models/database.py:75`` 在 ``init_db()`` 内
``from services.schema_version import SCHEMA_VERSION``（models → services）。
修复方式：常量搬到 ``models/schema_version.py``（零业务 import、不 import
sqlalchemy），``services/schema_version.py`` 反向再导出保持所有既有调用方
``from services.schema_version import SCHEMA_VERSION`` 不变。

**不递增版本号**：既有 CLI 测试把 ``current_version: 1`` 写死，本次只搬常量。
``/ready``、``init_db()`` baseline 的回归由 ``test_schema_migrations`` /
``test_health_checks`` 覆盖；本文件只锁定「常量在哪一层 + 值不变 + 不反向依赖」。
"""

import ast
from pathlib import Path
import sys


def _imported_modules(path) -> list:
    """AST 层列出模块的 import 目标（不受 docstring/注释里的字眼影响）。"""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    return names


def test_schema_version_constant_lives_in_models_layer():
    from models.schema_version import SCHEMA_VERSION

    assert isinstance(SCHEMA_VERSION, int)
    assert SCHEMA_VERSION == 1, "只搬常量，不递增 schema 版本号"


def test_services_module_reexports_the_models_constant():
    """既有调用方（``from services.schema_version import SCHEMA_VERSION``）不变。"""
    from models.schema_version import SCHEMA_VERSION as models_value
    from services.schema_version import SCHEMA_VERSION as services_value

    assert services_value is models_value


def test_constant_module_is_importable_without_services():
    """子进程隔离：单独 import 常量即可用，且不会把 services 迁移实现拉进来。"""
    import subprocess

    code = (
        "import sys;"
        "from models.schema_version import SCHEMA_VERSION;"
        "assert SCHEMA_VERSION == 1;"
        "assert 'services.schema_version' not in sys.modules;"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parents[1]),
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_models_database_has_no_services_import():
    import models.database as database

    source = Path(database.__file__).read_text(encoding="utf-8")
    assert "services.schema_version" not in source

    offenders = [
        line
        for line in source.splitlines()
        if line.strip().startswith(("from services", "import services"))
    ]
    assert offenders == [], offenders


def test_constant_module_has_no_business_imports():
    """常量模块只允许 ``__future__``：不 import sqlalchemy / services / config。

    说明：``models/__init__.py`` 本来就会再导出 ORM（会拉 sqlalchemy），所以这里
    断言的是**常量模块自身**的 import 表，而不是整个 package 的传递依赖。
    """
    import models.schema_version as module

    assert _imported_modules(module.__file__) == ["__future__"]
