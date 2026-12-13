"""R9 / T09 外部投递账本：``ReplyDelivery``。

为什么需要它（R8b 交接 §9.5）
-----------------------------
``interrupt_records``（R8b）只解决「同一个 IRQ 通知不要重复唤醒本进程」，
它**不是** delivery 存储：通知被消费之后既不记录「这条回复到底有没有真的发到
微信/群/桌面」，也没有稳定的幂等键可用。于是外部 push（微信、群、cron 定时、
Web/Desktop WS）在下面三种窗口里都是不可对账的：

* 发送前崩溃  → 不知道这条回复是否存在过；
* 发送后崩溃  → 不知道是否已经发出，重启后可能重发；
* 上游超时    → 把「不确定」当成「失败」盲重发，或当成「成功」丢消息。

本表把**一次外部投递**落成 DB 行：先 ``pending``，发送后落终态。

字段与红线
----------
* ``idempotency_key``（唯一）：稳定幂等键，由调用方按语义派生
  （见 ``services.reply_delivery.derive_delivery_key``）。同 key 第二次入队
  **不新建记录、不重复发送**；同 key 异 payload 直接拒绝（``DeliveryConflict``）。
* ``payload_digest``：正文 + 附件的规范化 SHA-256。**不存正文**。
* ``payload_meta``：白名单最小 metadata（channel/group_id/user_id/session_id/
  msg_id/task_id/cron_id/occurrence_at/irq_type/content_len/attachment_count）。
  ``content`` / ``text`` / ``trigger_content`` 一类正文字段一律丢弃。
* ``state``：``pending``（已入队、未发送）→ ``delivered`` | ``failed`` |
  ``unknown``。``failed`` 可重试；``unknown`` 表示外部结果不确定，**不盲发**。
* ``attempt``：发送尝试序号（入队 1；失败后指向下一次尝试）。
* ``run_id``：逻辑引用 ``agent_runs.run_id``，不是 FK（与 AgentRun 的红线一致：
  账本之间用逻辑引用，不复制正文、不制造跨表级联删除）。

本模块**纯注册、零副作用**：只 import ``models.orm`` 与 SQLAlchemy / 标准库，
不读 config、不建 engine、不连库（满足 ``tests/test_orm_purity.py`` 的隔离子进程
契约）。既有 ORM 类一字不改；本表由 ``load_all_models(strict=True)`` 注册，
``init_db()`` 的 ``create_all`` 在全新库建出，既有库由
``scripts/migrate_learning_runtime.py --apply`` 的 r9 expand 步骤补齐。
"""

from datetime import datetime

from sqlalchemy import (
    Column,
    DateTime,
    Index,
    Integer,
    JSON,
    String,
)

from models.orm import Base

# 状态域（服务层与测试共用；顺序固定，避免「多一个未登记状态」静默通过）。
DELIVERY_STATES = ("pending", "delivered", "failed", "unknown")
# 允许自动重试的状态：pending（崩溃窗口）与 failed（明确失败）。
RETRYABLE_STATES = ("pending", "failed")
# 终态：delivered 不可再发；unknown 不盲发（需人工/对账决定）。
TERMINAL_STATES = ("delivered", "unknown")


def _utcnow():
    return datetime.utcnow()


class ReplyDelivery(Base):
    """一条外部投递记录（幂等键 + 状态机 + digest，不存正文）。"""

    __tablename__ = "reply_deliveries"
    __table_args__ = (
        # 稳定幂等键：唯一索引是「同 key 只发一次」的最后一道闸（并发也靠它）。
        Index("uq_reply_deliveries_idempotency_key", "idempotency_key", unique=True),
        Index("idx_reply_deliveries_run", "run_id"),
        Index("idx_reply_deliveries_state", "state"),
        Index("idx_reply_deliveries_channel_state", "channel", "state"),
    )

    delivery_id = Column(String(36), primary_key=True)            # uuid4
    run_id = Column(String(36), nullable=True)                    # 逻辑引用 AgentRun
    channel = Column(String(32), nullable=False)                  # group|wechat|web|desktop|cron|...
    target_ref = Column(String(255), nullable=False)              # 目标引用（群 id / openid / 用户 id），非正文
    payload_digest = Column(String(64), nullable=False)           # sha256(content+attachments)
    idempotency_key = Column(String(255), nullable=False)         # 稳定幂等键（唯一索引见上）

    state = Column(String(16), nullable=False, default="pending")
    attempt = Column(Integer, nullable=False, default=1)
    error_code = Column(String(64), nullable=True)
    payload_meta = Column(JSON, nullable=True)                    # 白名单 metadata，非正文

    created_at = Column(DateTime, default=_utcnow, nullable=False)
    delivered_at = Column(DateTime, nullable=True)


__all__ = [
    "ReplyDelivery",
    "DELIVERY_STATES",
    "RETRYABLE_STATES",
    "TERMINAL_STATES",
]
