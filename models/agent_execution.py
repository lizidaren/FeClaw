"""R4 持久执行账本 ORM（expand-only，不接流量）。

规格 §6.1 / 方案 §6 R4。两张**新增**表登记到 ``models.orm`` 的同一个主 ``Base``，
由 ``load_all_models(strict=True)`` 注册、``init_db()`` 的 ``create_all`` 在全新库建出；
既有库由 ``scripts/migrate_learning_runtime.py --apply`` 的 expand 步骤补齐。

设计红线
--------
* **AgentRun 只保存运行元数据与 source/result/asset 引用，绝不复制消息正文**
  （规格 §4.1 / 方案 §10：第三份正文是硬禁）。表里没有 ``content`` / ``messages`` /
  ``text`` / ``raw_args`` / ``raw_output`` 之类的正文列；``request_hash`` 只是请求指纹，
  ``attachment_refs`` / ``source_message_ref`` / ``result_ref`` 只是最小授权引用。
* **ToolInvocation 是副作用 ledger，不是 tool log**：``logical_call_id`` 来自一次稳定
  调用，不拿相同 ``arguments_hash`` 无限去重（用户可能合法重复读写）；敏感内容只存
  最小 metadata（hash / 引用 / 状态码），不存原始参数或输出正文。
* ID 用 ``uuid4()`` 安全生成，不手算时间戳；唯一约束交给数据库，不在进程内维护第二套真相。
* 状态词汇与规格 C3 一致；终态按 ``expected_version`` / ``lease_owner`` 由
  ``services.execution_store.ExecutionStore`` 做幂等单写者门禁。

本模块**纯注册、零副作用**：只 import ``models.orm`` 与 SQLAlchemy / 标准库，不读
config、不建 engine、不连库 —— 以满足 ``tests/test_orm_purity.py`` 的隔离子进程契约。
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    JSON,
    String,
    UniqueConstraint,
)

from models.orm import Base


def _utcnow():
    return datetime.utcnow()


class AgentRun(Base):
    """一次用户意图的持久运行账本（只存元数据与引用，不存消息正文）。"""

    __tablename__ = "agent_runs"
    __table_args__ = (
        # root request 唯一键：MySQL NULL 规则允许 client_request_id IS NULL 的内部 run
        # 多条共存；child 不复用 root 的 client_request_id（由其置 NULL/新 ID）。
        UniqueConstraint(
            "user_id", "agent_hash", "channel", "client_request_id",
            name="uq_agent_run_root_request",
        ),
        Index("idx_agent_runs_scope", "user_id", "agent_hash", "channel"),
        Index("idx_agent_runs_state", "state"),
        Index("idx_agent_runs_session", "session_id"),
        Index("idx_agent_runs_parent", "parent_run_id"),
    )

    # ── 身份与范围（鉴权后由服务端给出，不接受模型输入）──
    run_id = Column(String(36), primary_key=True)                 # uuid4
    user_id = Column(String(64), nullable=False, index=True)     # 服务端解析的账号 id（字符串形式）
    agent_hash = Column(String(8), nullable=False)
    channel = Column(String(32), nullable=False)
    session_id = Column(String(64), nullable=True)               # 会话绑定（R5 的 MessageStore 解析/建立）
    parent_run_id = Column(String(36), nullable=True)
    source_task_id = Column(String(64), nullable=True)

    # ── 幂等 / 请求指纹（C4）──
    client_request_id = Column(String(64), nullable=True)
    request_hash = Column(String(64), nullable=True)             # 规范化请求描述符的 sha256，不存原 payload
    source_message_ref = Column(String(255), nullable=True)     # 最小授权引用，非正文
    attachment_refs = Column(JSON, nullable=True)               # 最小引用清单（asset_id/hash），非原图/密钥

    # ── 状态与终态（C3 / §5.4）──
    state = Column(String(24), nullable=False, default="queued")  # queued|running|waiting_approval|cancel_requested|终态
    outcome = Column(String(24), nullable=True)                   # succeeded|failed|cancelled|partial|unknown
    error_code = Column(String(64), nullable=True)
    history_persisted = Column(Boolean, nullable=True, default=None)  # 独立于 outcome/state；None=尚未确定

    # ── 时间戳 ──
    created_at = Column(DateTime, default=_utcnow)
    accepted_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    # ── 单 claim / 终态单写者的 lease / fencing（§5.4 / §6.1）──
    lease_owner = Column(String(64), nullable=True)
    lease_until = Column(DateTime, nullable=True)
    fencing_version = Column(Integer, nullable=False, default=0)
    version = Column(Integer, nullable=False, default=1)          # expected_version CAS 用

    # ── 预算 / 用量摘要（T07 预留）──
    budget_limit = Column(JSON, nullable=True)
    budget_reserved = Column(JSON, nullable=True)
    budget_used = Column(JSON, nullable=True)
    usage_unknown = Column(Boolean, nullable=False, default=False)
    result_ref = Column(String(255), nullable=True)               # 结果引用，非正文


class ToolInvocation(Base):
    """一次稳定工具调用的副作用 ledger（最小 metadata，不存正文）。"""

    __tablename__ = "tool_invocations"
    __table_args__ = (
        # 同一 (run, 稳定逻辑调用, 尝试) 只能有一条；不按 arguments_hash 去重。
        UniqueConstraint(
            "run_id", "logical_call_id", "attempt",
            name="uq_tool_invocation_call_attempt",
        ),
        Index("idx_tool_invocations_run", "run_id"),
        Index("idx_tool_invocations_tool", "tool_name"),
    )

    invocation_id = Column(String(36), primary_key=True)          # uuid4
    run_id = Column(String(36), nullable=False, index=True)       # 逻辑引用 AgentRun.run_id
    logical_call_id = Column(String(128), nullable=False)         # 一次稳定调用（dispatch 前的来源 ID）
    attempt = Column(Integer, nullable=False, default=1)
    tool_name = Column(String(64), nullable=False)
    arguments_hash = Column(String(64), nullable=True)           # 参数指纹，不存原始 kwargs
    effects = Column(JSON, nullable=True)                        # 最小效果声明清单
    resource_ref = Column(String(255), nullable=True)            # 最小授权引用

    status = Column(String(24), nullable=False, default="recorded")
    effect_state = Column(String(24), nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    result_ref = Column(String(255), nullable=True)              # 结果引用，非输出正文
    error_code = Column(String(64), nullable=True)
    provider_request_id = Column(String(128), nullable=True)
    idempotency_key = Column(String(128), nullable=True)
    created_at = Column(DateTime, default=_utcnow)


__all__ = ["AgentRun", "ToolInvocation"]
