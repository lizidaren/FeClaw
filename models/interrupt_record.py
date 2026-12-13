"""R8b / T09 中断（IRQ）持久化去重表：``InterruptRecord``。

为什么需要它（R8a / R5c 交接的欠账）
----------------------------------
审批结果、取消等通知目前只经进程内 ``InterruptController`` 排队；进程重启后既无法
知道「这条通知到底投递过没有」，也无法避免同一个审批结果被重复注入（grant 重试、
崩溃恢复、双 worker 都可能重复通知）。本表把**通知本身**落成 DB 行：

* 唯一键 ``(run_id, approval_id, outcome)``：同一次审批的同一个结果只有一条通知；
  另有一条由调用方按同一语义派生的 ``dedup_key`` 唯一索引，用于 ``run_id`` 为空
  （旧路径）时仍能去重。
* ``status``：``pending``（已持久化、尚未交给进程内队列）→ ``delivered``（已入队/
  已唤醒本进程）→ ``consumed``（已被 WorkLoop / TOCTOU 注入消费）。
  进程崩溃后 ``status in (pending, delivered)`` 且 ``consumed_at IS NULL`` 的行就是
  「未消费通知」，可用 :meth:`services.interrupt_controller.DurableInterruptLog.list_unconsumed`
  列出并继续投递 / 对账。
* ``attempt``：同一通知的重投次数（只增；用于观察，不参与去重键）。
* ``payload_meta``：**最小 metadata**（channel / group_id / action / cron_id 等），
  绝不落消息正文、触发文本、密钥或被执行的参数 —— 与 AgentRun 的红线一致。

本模块**纯注册、零副作用**：只 import ``models.orm`` 与 SQLAlchemy / 标准库，不读
config、不建 engine、不连库（满足 ``tests/test_orm_purity.py`` 的隔离子进程契约）。
既有 ORM 类一字不改；本表由 ``load_all_models(strict=True)`` 注册，
``init_db()`` 的 ``create_all`` 在全新库建出，既有库由
``scripts/migrate_learning_runtime.py --apply`` 的 r8 expand 步骤补齐。
"""

from datetime import datetime

from sqlalchemy import (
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


class InterruptRecord(Base):
    """一条持久化 IRQ 通知（去重键 + 投递/消费状态，不存正文）。"""

    __tablename__ = "interrupt_records"
    __table_args__ = (
        # 需求指定的去重键：同一 (run, 审批, 结果) 只有一条通知。
        # MySQL / SQLite 的唯一约束都允许多行 NULL，因此非审批 IRQ（run_id 为空）
        # 不会互相冲突；这些行由下面的 dedup_key 唯一索引负责去重。
        UniqueConstraint(
            "run_id", "approval_id", "outcome",
            name="uq_interrupt_record_approval_outcome",
        ),
        # 调用方按同一语义派生的稳定去重键（NOT NULL）：跨 NULL 语义兜底。
        Index("idx_interrupt_records_dedup_key", "dedup_key", unique=True),
        Index("idx_interrupt_records_agent_status", "agent_hash", "status"),
        Index("idx_interrupt_records_run", "run_id"),
        Index("idx_interrupt_records_status", "status"),
    )

    record_id = Column(String(36), primary_key=True)             # uuid4
    dedup_key = Column(String(255), nullable=False)              # 稳定去重键（唯一）
    run_id = Column(String(36), nullable=True)                   # 逻辑引用 AgentRun.run_id
    approval_id = Column(String(64), nullable=True)              # 逻辑引用 ApprovalRecord
    outcome = Column(String(32), nullable=True)                  # granted|denied|expired|cancelled|...
    irq_type = Column(String(128), nullable=False)               # irq.permission.* / irq_message / ...
    agent_hash = Column(String(64), nullable=False)
    source = Column(String(32), nullable=False, default="interrupt_controller")

    # pending → delivered → consumed；failed 只表示投递尝试失败（可重试）
    status = Column(String(24), nullable=False, default="pending")
    attempt = Column(Integer, nullable=False, default=1)
    payload_meta = Column(JSON, nullable=True)                   # 最小 metadata，非正文

    created_at = Column(DateTime, default=_utcnow, nullable=False)
    delivered_at = Column(DateTime, nullable=True)
    consumed_at = Column(DateTime, nullable=True)


__all__ = ["InterruptRecord"]
