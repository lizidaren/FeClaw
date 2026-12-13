"""
Agent ReplyBuffer 数据模型 - Agent V2

每个 Agent 拥有一个唯一的 ReplyBuffer 实例，用于暂存待发送的消息，
提供 TOCTOU 防护和多媒体附件一并发送的能力。

R9 / T09 边界（草稿 ≠ 投递）
---------------------------
* 本表自始至终是**可变草稿（mutable draft）**：``write`` / ``edit`` / ``stash`` /
  ``pop`` 都会改 ``content`` 并 bump ``version``，它**不是**投递记录，也不因一次
  投递成功而变成投递记录。
* 外部投递的权威记录是 ``reply_deliveries``（``ReplyDelivery``）：幂等键 +
  pending/delivered/failed/unknown + payload digest。``sender`` 只认投递表，
  不认 buffer。
* 因此「同一次投递的内容不可变」由 delivery 的 digest 保证；buffer 里继续编辑
  只会产生**下一次**投递的草稿，绝不会改写已投递那条的 payload。
* ``draft_origin``：草稿来源（``[{"run_id", "task_id"}, ...]``）。不同 run 的草稿
  默认不得互相覆盖，只有显式合并指令才允许追加，且两方来源都保留。
"""
from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, DateTime, JSON
from sqlalchemy.sql import func

from models.orm import Base


class AgentBuffer(Base):
    """
    Agent 回复缓冲区（每个 Agent 唯一一条记录）—— **可变草稿**，不是投递记录。

    用于：
    - 暂存 Agent 待发送的消息（含附件）
    - Flush 前进行 TOCTOU 检查（防止发出"过时"消息）
    - Stash/Pop：临时切换话题时的暂存与恢复
    - ``draft_origin``：记录这份草稿由哪些 run/task 写入（多来源合并时可追溯）
    """
    __tablename__ = "agent_buffers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_hash = Column(String(8), unique=True, nullable=False, index=True)  # 唯一 buffer
    content = Column(Text, default="")
    attachments = Column(JSON, default=list)
    version = Column(Integer, default=0)  # 单调递增，每次 write 自增
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())
    # stash 支持：临时切换话题
    stash_content = Column(Text, nullable=True)
    stash_attachments = Column(JSON, nullable=True)
    stash_version = Column(Integer, nullable=True)
    stashed_at = Column(DateTime, nullable=True)
    # R9：草稿来源（[{"run_id": ..., "task_id": ...}]）；可空、旧数据不回填。
    # 只记录来源标识，不复制消息正文（正文仍只有 content 一份）。
    # none_as_null=True：Python None 写成 SQL NULL（而不是 JSON 字符串 'null'），
    # 便于迁移/对账用裸 SQL 判断「这份草稿没有来源」。
    draft_origin = Column(JSON(none_as_null=True), nullable=True)

    def __repr__(self):
        return f"<AgentBuffer(agent_hash={self.agent_hash}, version={self.version}, has_content={bool(self.content)})>"