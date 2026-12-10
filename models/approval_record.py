"""R7 / T08 审批持久化 ORM：``ApprovalRecord``（替代内存 ``_requests`` 成为权威）。

规格 T08 / §6.1 ApprovalRecord、方案 §5.7 第 5 条 / §6 R7：

* **一次审批是一次确定的操作，不是万能授权**：记录绑定 requester、动作、资源、
  参数指纹（``payload_digest``）、内容 checksum、审批者范围、过期时间与版本；
  授权不能复用到另一个路径或另一份内容。
* **不存敏感正文**：被审批执行的文件正文 / edit 的 old/new 文本只以
  ``payload_digest`` 落库；表里没有 ``arguments`` / ``content`` / ``raw_args``
  这类正文列。``intent`` 是审批卡上已经展示给人的短描述（最小 metadata），
  不是被执行的正文。
* **状态机**（规格 C3 / T08）：``pending`` → ``granted|denied|expired|cancelled``；
  ``granted`` 只能被消费一次（``consumed_at`` 条件 UPDATE，见
  ``services.approval_service``）。``conflict`` 是既有的「执行失败/内容变化」终态，
  为兼容现有调用方保留，永远不可再执行。
* **ID 用 uuid4**，唯一性交给数据库主键；不手算时间戳；时间统一按 UTC 落库
  （规格 C6），对外 DTO 仍保留既有的 epoch 秒字段。

本模块**纯注册、零副作用**：只 import ``models.orm`` 与 SQLAlchemy / 标准库，
不读 config、不建 engine、不连库 —— 以满足 ``tests/test_orm_purity.py`` 的
隔离子进程契约。既有 ORM 类一字不改；本表由 ``load_all_models(strict=True)``
注册、``init_db()`` 的 ``create_all`` 在全新库建出，既有库走
``scripts/migrate_learning_runtime.py --apply`` 的 r7 expand 步骤（只建缺失表）。
"""

from datetime import datetime, timezone

from sqlalchemy import (
    Column,
    DateTime,
    Index,
    Integer,
    String,
)

from models.orm import Base


def _utcnow() -> datetime:
    """UTC naive datetime（与既有 DateTime 列一致；对外仍用 epoch 秒）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ApprovalRecord(Base):
    """一次审批请求的持久记录（最小 metadata，不存敏感正文）。"""

    __tablename__ = "approval_records"
    __table_args__ = (
        Index("idx_approval_records_run", "run_id"),
        Index("idx_approval_records_state", "state"),
        Index("idx_approval_records_requester", "requested_by"),
        Index("idx_approval_records_target_state", "approver_target", "state"),
    )

    # ── 身份 ──
    approval_id = Column(String(64), primary_key=True)          # uuid4().hex；唯一
    run_id = Column(String(36), nullable=True)                  # 逻辑引用 AgentRun.run_id
    invocation_id = Column(String(36), nullable=True)           # 逻辑引用 ToolInvocation
    logical_call_id = Column(String(128), nullable=True)        # 一次稳定工具调用
    tool_name = Column(String(64), nullable=True)               # 被审批的工具名
    risk = Column(String(16), nullable=False, default="medium")  # 调用方分类（low/medium/high）

    # ── 请求者 / 审批者范围 ──
    requested_by = Column(String(64), nullable=False)           # 申请者（agent_hash）
    requested_at = Column(DateTime, nullable=False, default=_utcnow)
    approver_target = Column(String(128), nullable=False)       # 'group:{id}' | 'user:{id}'

    # ── 动作 / 资源 / 内容绑定（授权不复用到另一路径或另一内容）──
    action = Column(String(32), nullable=False)                 # file_write | edit
    resource_ref = Column(String(512), nullable=True)           # VFS 路径（非正文）
    resource_scope = Column(String(32), nullable=True)          # .share | .ref | .attach
    checksum_at_request = Column(String(64), nullable=True)     # 申请时目标文件 sha256
    payload_digest = Column(String(64), nullable=False)         # 参数指纹 sha256，不含原文
    intent = Column(String(512), nullable=True)                 # 审批卡短描述（最小 metadata）

    # ── 状态机 ──
    state = Column(String(24), nullable=False, default="pending")
    decided_by = Column(String(64), nullable=True)
    decided_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime, nullable=True)               # granted 只能消费一次
    reason = Column(String(255), nullable=True)                 # deny/cancel/expire 原因
    error = Column(String(255), nullable=True)                  # 执行失败原因（不存正文）
    version = Column(Integer, nullable=False, default=1)        # 每次状态变更 +1（CAS 证据）


__all__ = ["ApprovalRecord"]
