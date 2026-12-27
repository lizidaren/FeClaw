"""AGSX 远程沙箱（expand-only）ORM：``AgentSandbox`` / ``SandboxEvent``。

每个 agent 一台持久「临时服务器」的本地账本：

* ``agent_sandboxes``：每 agent 一行。记录 AGSX sandbox_id、状态机
  （``none`` | ``creating`` | ``running`` | ``paused`` | ``dead``）与时间戳。
  ``meta`` 只存小元数据（``last_error`` / ``last_bg_pid`` 等），不存命令/输出。
* ``sandbox_events``：计数组件。只存事件元数据（``event`` / 状态迁移 /
  ``duration_ms`` / ``gap_seconds`` / 小 ``detail``），**绝不落命令正文或输出**。

本模块**纯注册、零副作用**：只 import ``models.orm`` 与 SQLAlchemy / 标准库，
不读 config、不建 engine、不连库（满足 ``tests/test_orm_purity.py`` 的隔离子进程
契约）。既有 ORM 类一字不改；本表由 ``load_all_models(strict=True)`` 注册，
``init_db()`` 的 ``create_all`` 在全新库建出，既有库由
``scripts/migrate_learning_runtime.py --apply`` 的 r10 expand 步骤补齐。

SQLite 兼容：``SandboxEvent.id`` 模型语义是 BigInteger 自增；MySQL 用 BIGINT，
SQLite 只有 ``INTEGER PRIMARY KEY`` 才是 rowid 自增别名，因此用 ``with_variant``
在 SQLite 上退化为 INTEGER（物理类型只影响测试/SQLite，不影响 MySQL）。
"""

from datetime import datetime

from sqlalchemy import BigInteger, Column, DateTime, Index, Integer, JSON, String

from models.orm import Base


def _utcnow():
    return datetime.utcnow()


_BIGINT_PK = BigInteger().with_variant(Integer, "sqlite")

# 状态域（服务层与测试共用；顺序固定）。
SANDBOX_STATES = ("none", "creating", "running", "paused", "dead")
# 事件域（计数组件/指标共用）。
SANDBOX_EVENTS = (
    "bash", "bash_bg", "create", "resume", "pause", "kill", "fallback", "quota_guard",
)


class AgentSandbox(Base):
    """每 agent 一行的 AGSX 沙箱状态账本。"""

    __tablename__ = "agent_sandboxes"
    __table_args__ = (
        Index("idx_agent_sandboxes_state", "state"),
    )

    agent_hash = Column(String(16), primary_key=True)
    sandbox_id = Column(String(64), nullable=True, index=True)
    state = Column(String(16), nullable=False, default="none")
    template = Column(String(64), nullable=True)
    created_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)
    paused_at = Column(DateTime, nullable=True)
    killed_at = Column(DateTime, nullable=True)
    meta = Column(JSON, nullable=True)  # 小：last_error / last_bg_pid 等


class SandboxEvent(Base):
    """沙箱事件计数表（只存元数据，不存命令文本/输出）。"""

    __tablename__ = "sandbox_events"
    __table_args__ = (
        Index("idx_sandbox_events_agent_ts", "agent_hash", "ts"),
    )

    id = Column(_BIGINT_PK, primary_key=True, autoincrement=True)
    ts = Column(DateTime, default=_utcnow, nullable=False, index=True)
    agent_hash = Column(String(16), nullable=True, index=True)
    event = Column(String(32), nullable=False, index=True)
    state_before = Column(String(16), nullable=True)
    state_after = Column(String(16), nullable=True)
    duration_ms = Column(Integer, nullable=True)
    gap_seconds = Column(Integer, nullable=True)  # 距该 agent 上次 bash 的秒数
    detail = Column(JSON, nullable=True)          # 小：{exit_code, timed_out, backend, reason, ...}


__all__ = [
    "AgentSandbox",
    "SandboxEvent",
    "SANDBOX_STATES",
    "SANDBOX_EVENTS",
]
