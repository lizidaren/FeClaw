"""Schema 版本的**唯一常量**（R11b c2：常量下移到 models 层）。

为什么在这里
------------
``models/database.py::init_db()`` 在全新库登记 baseline 时需要当前 schema 版本。
数据层不应 import ``services.schema_version`` —— 那是迁移**实现**（模块级 import
sqlalchemy），会形成 ``models → services`` 的反向边（R11a 门禁
``models-no-services``）。常量本身零依赖，放在 models 层后方向合法：
``services → models`` 允许，``models → services`` 消失。

约束
----
* **不递增版本号**：新增结构走 ``SCHEMA_STEPS`` 之外的显式 expand 迁移
  （R4/R7/R8/R9 先例），既有 CLI 断言把 ``current_version: 1`` 写死。
* 本模块**只**放常量：不 import sqlalchemy / services / config，保证
  ``models.database`` 在任何早期导入顺序下都能安全使用。
* ``services/schema_version.py`` 从本模块再导出 ``SCHEMA_VERSION``，旧调用方
  （``from services.schema_version import SCHEMA_VERSION``）无需改动。
"""

from __future__ import annotations

__all__ = ["SCHEMA_VERSION"]

# 当前代码期望的 schema 版本；迁移脚本每加一批 expand 步骤才 +1（本次只搬位置）。
SCHEMA_VERSION = 1
