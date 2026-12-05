"""
FeClaw 数据库模型定义（R1b-B1：再导出 + 默认生产适配器）
使用 SQLAlchemy ORM，仅支持 MySQL

本模块现在只承担两件事：
1. 把纯注册层 ``models.orm`` 的 ``Base`` / 全部 ORM 类 / ``load_all_models``
   **再导出**，保证 40+ 个 ``from models.database import X`` 与 ``models/__init__.py``
   全部不改仍工作；
2. 保留模块级 ``engine`` / ``SessionLocal`` / ``init_db()`` / ``get_db()`` 的
   **现有生产默认行为完全不变**（顶层 create_engine 仍在此，B2 才改为委托
   ContextVar runtime）。

ORM 类定义（表名/列名/类型/约束/FK/relationship 一字不改）已搬到 ``models/orm.py``；
本文件不再重复定义任何模型类。
"""

import logging
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

logger = logging.getLogger(__name__)

from config import settings, DATABASE_URL

# 创建 MySQL 引擎（生产默认适配：B1 保留顶层构造，B2 才改为委托）
engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,  # MySQL 连接池健康检查
    pool_recycle=3600,   # MySQL 连接回收时间
    echo=settings.DEBUG,
)

# 创建会话工厂（生产默认适配：B1 保留，B2 才改为委托 ContextVar runtime）
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# ── 从纯注册层再导出全部符号（40+ 调用方与 models/__init__.py 不改仍工作）──
from models.orm import (  # noqa: E402,F401
    Base,
    User,
    UserLink,
    UserWorkspace,
    WeChatBinding,
    WeChatMessage,
    UploadedFile,
    FilePermission,
    AgentConfig,
    AgentUsageLog,
    ConversationSession,
    ScheduledTask,
    UserPoints,
    LLMStat,
    ShareMapping,
    ShareReference,
    StaticSite,
    StaticSiteUsage,
    StaticSiteVisitLog,
    ChatHistory,
    VocabularyWord,
    SystemConfig,
    SandboxToken,
    AgentTemplate,
    SchemaVersion,
    cleanup_expired_share_mappings,
    load_all_models,
    load_all_modules,
    REQUIRED_MODEL_MODULES,
    SIDE_EFFECT_MODULES,
    PURE_DATACLASS_MODULES,
)

# 导入 AgentProfile（历史上在本模块底部再导出；它注册到同一个 Base）
from models.agent_profile import AgentProfile  # noqa: E402,F401


def init_db() -> None:
    """初始化数据库（只建缺失的表，**不**升级既有表）。

    T20a：
    * 新部署：`create_all` 建出全部表（含 `schema_version`）。
    * 既有库：`create_all` 只补缺失的表，不会给老表加列 —— 升级必须跑
      `scripts/migrate_learning_runtime.py --apply`（`--plan` 只读预览）。
    """
    from sqlalchemy import inspect as _inspect

    load_all_models()

    fresh = False
    try:
        fresh = "users" not in _inspect(engine).get_table_names()
    except Exception:  # pragma: no cover - 连不上库时让 create_all 自己报错
        fresh = False

    Base.metadata.create_all(bind=engine)
    logger.info("Database tables created")

    # 全新库：表结构由当前模型直接建出，登记一版 baseline，/ready 才不会误报
    # “版本缺失”。既有库绝不在这里补版本 —— 那等于用启动过程冒充迁移。
    if fresh:
        try:
            from services.schema_version import SCHEMA_VERSION

            with SessionLocal() as _db:
                exists = _db.query(SchemaVersion).first()
                if exists is None:
                    _db.add(SchemaVersion(version=SCHEMA_VERSION, step_name="baseline",
                                          note="fresh install created from models"))
                    _db.commit()
                    logger.info("Schema baseline version %s recorded", SCHEMA_VERSION)
        except Exception as _e:  # pragma: no cover - 版本登记失败不阻塞启动
            logger.warning("Schema baseline recording failed: %s", _e)


# 获取数据库会话
def get_db():
    """获取数据库会话"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
