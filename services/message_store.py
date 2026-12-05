r"""R5a MessageStore —— 消息持久化的**单写入边界**（逻辑模块，不接生产调用方）。

对应方案 §5.1（消息正文、投影与来源引用）、§6 R3 #3/#4、附录 A.8 / A.9，规格 C3。
本轮 R5a **只建立可独立验证的边界**：``services/message_store.py`` 只由
``tests/test_message_store.py`` 调用；旧双写（web ``add_message`` / chat_service
``_save_conversation``）一行不改、原样保留。接线、按请求 flag 二选一、``accept_run``
幂等预订、首个 Runner、ToolInvocation dispatch 全部留给 R5b。

设计红线
--------
* **不新增第二套消息存储、不建平行表**：只写既有 ``ConversationSession``（权威消息，
  ``messages`` JSON）与 ``ChatHistory``（必要投影）。两者在**调用方传入的同一个 DB
  session / 同一事务**内写入，正面解决 A.8 的「三个写者各用不同 session」。
* **不写第三份正文**：绝不把任何消息正文写进 ``AgentRun``（那是运行元数据账本，
  A.9 明确无正文列）；本模块不 import ``models.agent_execution``、不引用 ``AgentRun``。
* **稳定 message_id**：新消息生成安全 ``uuid4()`` 放进 ``messages`` JSON；
  **不改表结构**（无 ``message_id`` 列，无 DDL）。旧消息没有 ID 就原样保留为 legacy，
  绝不按内容伪造或批量回填。调用方也可传入**稳定** ``message_id``（R5b 幂等接缝），
  以便冲突重试时复用同一 ID。
* **CAS 追加**：会话追加用 ``expected_revision`` 条件 UPDATE
  （``WHERE COALESCE(revision,0) = expected_revision`` + ``revision = revision+1``）。
  不同 message_id 的并发追加靠「409 信号 → 重读 revision → 重试」不丢消息；
  冲突返回明确 :class:`RevisionConflict`（409 领域信号），**不静默覆盖**。
* **history_persisted 是契约结果，不是日志成功**：只有「权威消息条件 UPDATE 命中
  + 必要投影 flush + 同一事务 commit」全部达成才为 True；投影写失败即 False 且整笔
  回滚，不把某一条日志写成功当成功。
* **无外部副作用**：不调用模型、不下载、不产生任何外部 push / 积分 / VFS 写入。
* ``revision`` 是 ``apply_r4_expand`` 用 ``ALTER TABLE ADD COLUMN`` 加的物理可空列，
  ORM 类刻意**未映射**（A.9 决策 4，顺延）。因此本模块用 ``text()`` 原始条件 UPDATE
  直接引用物理列名做 CAS —— 这使 CAS **不依赖 commit3 的 ORM 映射**，
  也避免与 ``tests/test_execution_store.py`` 冻结的
  ``assert "revision" not in cols0`` 冲突。

MySQL 行锁 / 真并发唯一约束属 ``-m mysql`` 层，本模块/本轮只给 SQLite 条件 UPDATE
证据，**不宣称 MySQL 已验**。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import text as _sql_text
from sqlalchemy.exc import OperationalError

from models.orm import ChatHistory, ConversationSession

# 物理表名取自 ORM 类，避免散落的字符串字面量。
_SESSION_TABLE = ConversationSession.__tablename__   # "conversation_sessions"
_HISTORY_TABLE = ChatHistory.__tablename__           # "chat_history"


# ── 领域信号（机器可读；R5b 路由可把 RevisionConflict 映射成 HTTP 409）────────

class MessageStoreError(Exception):
    """MessageStore 基础异常。"""


class RevisionConflict(MessageStoreError):
    """``expected_revision`` 与当前 revision 不符（CAS 拒绝）—— 409 领域信号。

    表示本次追加**没有**写任何权威消息或投影行（事务已回滚），调用方应重读
    ``current_revision`` 后携带（稳定的）message_id 重试，绝不静默覆盖并发写者。
    """


class DuplicateMessageId(MessageStoreError):
    """调用方提供的稳定 message_id 已在该会话的 messages JSON 里（拒绝重复追加）。"""


class MessageStoreConflictExhausted(MessageStoreError):
    """CAS 重试次数耗尽仍冲突（真并发持续争用）。"""


# ── 输入 / 结果（只读快照 / 命令结果，不是第二套进程内真相）──────────────────

@dataclass(frozen=True)
class MessageRecord:
    """一条待追加消息：权威 JSON 内容 + 必要投影字段（按 ``_save_conversation`` 字段语义）。

    * 权威 ``ConversationSession.messages`` JSON：``role/content/timestamp`` +
      ``images/files/tool_calls``（与 web ``add_message`` 形状一致）+ ``message_id``。
    * 必要投影 ``ChatHistory`` 一行：``role/content/tool_call_id/tool_name/tool_args/
      meta/attachments/wechat_msg_id`` + ``channel/session_id/user_id/agent_hash``
      （后四者由目标 ConversationSession 行给出，作为单一来源，不接受调用方另传）。
    """

    role: str
    content: str
    # 权威 JSON 里的结构化字段（进 ConversationSession.messages）
    timestamp: Optional[str] = None
    images: Optional[List[Any]] = None
    files: Optional[List[Any]] = None
    tool_calls: Optional[List[Any]] = None
    # 调用方可传入稳定 message_id（R5b 幂等接缝）；None 表示本边界生成安全 uuid4
    message_id: Optional[str] = None
    # ChatHistory 必要投影字段
    tool_call_id: Optional[str] = None
    tool_name: Optional[str] = None
    tool_args: Optional[Mapping[str, Any]] = None
    meta: Optional[Mapping[str, Any]] = None
    attachments: Optional[List[Any]] = None
    wechat_msg_id: Optional[str] = None


@dataclass(frozen=True)
class AppendResult:
    """一次追加的结果快照。

    ``history_persisted``：权威 + 必要投影都达契约（同一事务 commit 成功）才 True。
    ``attempts``：``append_with_retry`` 记录的实际尝试次数（>1 表示发生过 CAS 冲突重试）。
    """

    session_id: str
    message_ids: Tuple[str, ...]
    new_revision: int
    history_persisted: bool
    attempts: int = 1
    error_code: Optional[str] = None
    error_message: Optional[str] = None   # 只回异常类名，不回显异常文本 / 凭证


class MessageStore:
    """消息持久化单写入边界。构造不持有任何连接 / 进程内状态。

    每个写方法接收**调用方传入的同一个 SQLAlchemy Session**，在该 session 的同一事务内
    写 ``ConversationSession`` + ``ChatHistory``：成功 ``commit()``、失败 ``rollback()``。
    返回 :class:`AppendResult`，其中 ``history_persisted`` 是真实持久化结果。
    R5a 不接流量；R5b 把本边界注入 web/chat 两写者并用按请求 flag 二选一。
    """

    # ── 只读辅助（不写库；revision/messages 走物理列名，不依赖 ORM 映射）────────

    def current_revision(self, session, *, session_id: str) -> int:
        row = session.execute(
            _sql_text(
                f"SELECT COALESCE(revision, 0) FROM {_SESSION_TABLE} "
                "WHERE session_id = :sid"
            ),
            {"sid": session_id},
        ).fetchone()
        if row is None:
            raise MessageStoreError(f"会话不存在: {session_id}")
        return int(row[0])

    def read_messages(self, session, *, session_id: str) -> list:
        row = session.execute(
            _sql_text(f"SELECT messages FROM {_SESSION_TABLE} WHERE session_id = :sid"),
            {"sid": session_id},
        ).fetchone()
        if row is None:
            raise MessageStoreError(f"会话不存在: {session_id}")
        try:
            parsed = json.loads(row[0] or "[]")
        except (ValueError, TypeError):
            return []
        return parsed if isinstance(parsed, list) else []

    # ── ① 单写入边界：同一 session / 同一事务写权威 + 投影 ────────────────────

    def append_messages(
        self,
        session,
        *,
        session_id: str,
        records: Sequence[MessageRecord],
        expected_revision: int,
    ) -> AppendResult:
        """在一个事务里原子地追加权威消息 + 必要投影（乐观锁 / CAS）。

        顺序：读当前权威快照与 scope → 生成 message_id → **条件 UPDATE**（CAS）→
        投影 flush → 同一事务 commit。冲突抛 :class:`RevisionConflict`（409，不覆盖）；
        投影/提交失败返回 ``history_persisted=False`` 且整笔回滚。
        """
        records = list(records)
        if not records:
            raise MessageStoreError("records 不能为空（至少追加一条消息）")

        # ① 读当前权威快照（单条只读 SELECT）。旧消息无 message_id 原样保留为 legacy。
        row = session.execute(
            _sql_text(
                f"SELECT messages, COALESCE(revision, 0), user_id, agent_hash, channel "
                f"FROM {_SESSION_TABLE} WHERE session_id = :sid"
            ),
            {"sid": session_id},
        ).fetchone()
        if row is None:
            raise MessageStoreError(f"会话不存在: {session_id}")
        raw_messages, _rev_now, user_id, agent_hash, channel = row
        try:
            messages = json.loads(raw_messages or "[]")
        except (ValueError, TypeError):
            messages = []
        if not isinstance(messages, list):
            messages = []
        existing_ids = {
            m.get("message_id") for m in messages
            if isinstance(m, dict) and m.get("message_id")
        }

        now = datetime.utcnow()
        now_iso = now.isoformat()
        new_messages: List[dict] = []
        projection_rows: List[ChatHistory] = []
        message_ids: List[str] = []
        for rec in records:
            # 稳定 message_id：调用方给了就用（幂等接缝），否则本边界生成安全 uuid4。
            mid = rec.message_id or str(uuid.uuid4())
            if not isinstance(mid, str) or not mid:
                raise MessageStoreError("message_id 必须是非空字符串")
            if mid in existing_ids or mid in message_ids:
                raise DuplicateMessageId(f"message_id 已存在于该会话: {mid}")
            message_ids.append(mid)

            msg: dict = {
                "role": rec.role,
                "content": rec.content,
                "timestamp": rec.timestamp or now_iso,
            }
            for key in ("images", "files", "tool_calls"):
                val = getattr(rec, key)
                if val is not None:
                    msg[key] = list(val)
            msg["message_id"] = mid            # 逻辑约定：进 messages JSON，不改表结构
            new_messages.append(msg)

            # 必要投影（按 _save_conversation 字段语义，一条消息一行）
            meta = dict(rec.meta) if rec.meta else {}
            wx = rec.wechat_msg_id
            if wx is None and isinstance(meta.get("wechat_metadata"), dict):
                wx = meta["wechat_metadata"].get("msg_id")
            meta.setdefault("message_id", mid)  # 来源可追溯：投影能反查权威 message_id
            projection_rows.append(ChatHistory(
                user_id=int(user_id),
                agent_hash=agent_hash,
                role=rec.role,
                content=rec.content or "",
                tool_call_id=rec.tool_call_id or None,
                tool_name=rec.tool_name or None,
                tool_args=dict(rec.tool_args) if rec.tool_args else None,
                channel=channel,
                session_id=session_id,
                meta=meta,
                attachments=list(rec.attachments) if rec.attachments else None,
                wechat_msg_id=wx,
            ))

        combined = messages + new_messages
        new_json = json.dumps(combined, ensure_ascii=False)
        new_revision = int(expected_revision) + 1

        # ② 条件 UPDATE（乐观锁 / CAS）：只有 revision == expected_revision 才追加。
        #    COALESCE 兼容「revision 可空列旧行为 NULL」；revision+1 给后续写者新基线。
        try:
            res = session.execute(
                _sql_text(
                    f"UPDATE {_SESSION_TABLE} "
                    "SET messages = :messages, message_count = :count, updated_at = :now, "
                    "    revision = COALESCE(revision, 0) + 1 "
                    "WHERE session_id = :sid AND COALESCE(revision, 0) = :expected"
                ),
                {
                    "messages": new_json, "count": len(combined), "now": now,
                    "sid": session_id, "expected": int(expected_revision),
                },
            )
            rowcount = res.rowcount
        except OperationalError as exc:
            session.rollback()
            # SQLite 真并发写锁竞争：按 CAS 冲突处理（重读 revision 后重试）。
            # 结构性错误（如缺列 —— /ready 已挡）不当冲突，原样抛。
            _msg = str(exc).lower()
            if "locked" in _msg or "busy" in _msg or "snapshot" in _msg:
                raise RevisionConflict(
                    "会话追加遇 SQLite 写锁竞争，按 expected_revision 冲突处理（重试）"
                )
            raise

        if rowcount != 1:
            # 409 领域信号：不静默覆盖。本次追加尚未写任何投影行，rollback 不留痕。
            session.rollback()
            raise RevisionConflict(
                f"expected_revision={expected_revision} 与当前 revision 不符（CAS 拒绝覆盖）"
            )

        # ③ 必要投影写入（同一 session / 同一事务）；flush + commit 让失败在本边界暴露。
        try:
            for proj in projection_rows:
                session.add(proj)
            session.flush()
            session.commit()   # 权威 + 必要投影都达契约，才真正持久化
        except Exception as exc:  # noqa: BLE001 —— 投影/提交失败不伪装成成功
            # 整笔回滚：权威条件 UPDATE + 投影都不落库（不把某一条日志写成功当成功）。
            session.rollback()
            return AppendResult(
                session_id=session_id,
                message_ids=tuple(message_ids),
                new_revision=int(expected_revision),
                history_persisted=False,
                error_code="history_write_failed",
                error_message=type(exc).__name__,   # 只回类名，不回显异常文本 / 凭证
            )

        return AppendResult(
            session_id=session_id,
            message_ids=tuple(message_ids),
            new_revision=new_revision,
            history_persisted=True,
        )

    # ── ② 并发生产者便利方法：409 → 重读 revision → 携带稳定 ID 重试 ───────────

    def append_with_retry(
        self,
        session_factory: Callable[[], Any],
        *,
        session_id: str,
        records: Sequence[MessageRecord],
        max_attempts: int = 20,
    ) -> AppendResult:
        """不同 message_id 并发追加「不丢消息」的编排（单次边界 + 显式重试）。

        每次尝试用**独立 session**（提交/回滚互不影响，契合真线程）：先读当前 revision，
        再调 :class:`append_messages`；遇 :class:`RevisionConflict`（409）重读 revision
        重试。因为冲突尝试已整笔回滚，重试是「首次成功持久化」，不会重复追加。
        ``records`` 应携带**稳定** ``message_id``（R5b 幂等），重试复用同一 ID。
        """
        if not callable(session_factory):
            raise MessageStoreError("session_factory 必须是可调用的 Session 工厂")
        last_conflict: Optional[RevisionConflict] = None
        for attempt in range(1, int(max_attempts) + 1):
            session = session_factory()
            try:
                rev = self.current_revision(session, session_id=session_id)
                result = self.append_messages(
                    session, session_id=session_id, records=records,
                    expected_revision=rev,
                )
                return result if attempt == 1 else replace(result, attempts=attempt)
            except RevisionConflict as exc:
                last_conflict = exc
                continue
            finally:
                session.close()
        raise MessageStoreConflictExhausted(
            f"CAS 重试 {max_attempts} 次仍冲突（不同 message_id 并发追加）：{last_conflict}"
        )


__all__ = [
    "MessageStore", "MessageRecord", "AppendResult",
    "MessageStoreError", "RevisionConflict", "DuplicateMessageId",
    "MessageStoreConflictExhausted",
]
