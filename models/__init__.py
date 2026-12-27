# FeClaw Backend Models
"""R1b-B1：模型包只做「纯注册层再导出」。

Base / 全部 ORM 类改从 ``models.orm`` 再导出（零副作用，不读 config、不建 engine）；
运行期适配器 ``SessionLocal / engine / get_db / init_db`` 仍由 ``models.database``
提供，仅通过 PEP 562 ``__getattr__`` 惰性转发 —— 这样 ``import models`` /
``from models import Base`` 不会触发生产默认 engine 与 config 读取，
而显式访问 ``from models import SessionLocal`` 等旧写法依旧可用。
"""

# Core ORM models（纯注册层，零副作用）
from models.orm import (  # noqa: F401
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

# AgentProfile 定义在独立模块（仍注册到同一个 Base），历史上由 database 再导出。
from models.agent_profile import AgentProfile  # noqa: F401

# Zentrim（格物所）models
from models.zentrim import (  # noqa: F401
    ZentrimEntry,
    ZentrimTimeline,
    ZentrimTimelineEntry,
    ZentrimReference,
)

# AGSX 远程沙箱模型（注册到同一个 Base）
from models.agent_sandbox import (  # noqa: F401
    AgentSandbox,
    SandboxEvent,
)

# 运行期适配器名字：只留给 models.database，惰性转发（B1 不让 import models 读 config）。
_LAZY_RUNTIME_NAMES = frozenset({"SessionLocal", "engine", "get_db", "init_db"})


def __getattr__(name):
    if name in _LAZY_RUNTIME_NAMES:
        import importlib
        return getattr(importlib.import_module("models.database"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
