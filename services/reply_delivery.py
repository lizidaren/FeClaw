"""R9 / T09 外部投递服务：``ReplyDelivery`` 的幂等入队与状态机。

职责
----
* :class:`ReplyDeliveryStore` —— ``reply_deliveries`` 的唯一读写入口：
  ``enqueue`` 幂等入队、``mark_delivered/failed/unknown`` 落终态、
  ``list_pending`` 列出未投递（崩溃恢复/对账）。
* :func:`dispatch_once` —— 发送边界的薄封装：**先落 ``pending``，再发送，
  发送后落终态**。flag 关闭时逐字走旧路径（不写库）。
* :func:`derive_delivery_key` / :func:`canonical_payload_digest` —— 稳定幂等键与
  正文 digest 的规范化派生。正文**不落库**，只落 digest + 白名单 metadata。

不可变边界（R9 第 3 条）
-----------------------
同 ``idempotency_key`` 只允许一个 payload digest。第二次入队：

* digest 相同 ⇒ 返回已有行（``created=False``），由 ``should_send`` 决定是否
  仍需发送（``pending``/``failed`` 需要，``delivered``/``unknown`` 不需要）；
* digest 不同 ⇒ 抛 :class:`DeliveryConflict`，**不**覆盖已有 digest。
  已 ``delivered`` 的行因此无法被改 payload（commit2 的草稿/投递边界依赖它）。

并发与方言
---------
唯一性靠数据库唯一索引 + IntegrityError 回读，单进程内同时用「先查后插」减少
冲突。只给 SQLite 条件 UPDATE + 唯一索引证据；MySQL 行锁/真并发属未验证层。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional

from models.reply_delivery import (
    DELIVERY_STATES,
    RETRYABLE_STATES,
    TERMINAL_STATES,
)

logger = logging.getLogger(__name__)

# ── flag ────────────────────────────────────────────────────────────────────
# 缺省关闭：不写库、不加一次 DB 往返，现有发送路径逐字不变。
DELIVERY_FLAG_ENV = "FECLAW_REPLY_DELIVERY"
# R9 commit3：cron occurrence 去重（缺省关闭 = 现有 cron 行为逐字不变）。
CRON_OCCURRENCE_FLAG_ENV = "FECLAW_CRON_OCCURRENCE_DEDUP"
# 错过窗口的宽限秒数：超过它的 occurrence 直接丢弃，不补发（明确 misfire 规则）。
DEFAULT_MISFIRE_GRACE_SECONDS = 300

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}

# 允许落库的最小 metadata 键（白名单写在代码里，不靠调用方自律）。
_META_ALLOWED_KEYS = (
    "channel", "group_id", "agent_hash", "user_id", "session_id", "msg_id",
    "task_id", "cron_id", "occurrence_at", "irq_type", "source", "ledger",
    "content_len", "attachment_count", "attempt", "job_type", "target_kind",
)


def reply_delivery_enabled(environ: Optional[Dict[str, str]] = None) -> bool:
    """是否启用 ReplyDelivery 账本（**缺省 False**）。

    优先级：环境变量 ``FECLAW_REPLY_DELIVERY`` 显式值 >
    ``settings.FECLAW_REPLY_DELIVERY``。config 不可用时保守关闭。
    """
    return _flag_enabled(DELIVERY_FLAG_ENV, "FECLAW_REPLY_DELIVERY", environ)


def cron_occurrence_dedup_enabled(environ: Optional[Dict[str, str]] = None) -> bool:
    """是否启用 cron occurrence 去重（**缺省 False** = 现有 cron 行为不变）。

    优先级：环境变量 ``FECLAW_CRON_OCCURRENCE_DEDUP`` 显式值 >
    ``settings.FECLAW_CRON_OCCURRENCE_DEDUP``。
    """
    return _flag_enabled(CRON_OCCURRENCE_FLAG_ENV, "FECLAW_CRON_OCCURRENCE_DEDUP",
                         environ)


def _flag_enabled(env_name: str, settings_name: str,
                  environ: Optional[Dict[str, str]] = None) -> bool:
    import os

    env = os.environ if environ is None else environ
    raw = (env.get(env_name) or "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    try:
        from config import settings

        return bool(getattr(settings, settings_name, False))
    except Exception:  # pragma: no cover - config 不可用时保守关闭
        return False


# ── digest / key 派生 ───────────────────────────────────────────────────────

def canonical_payload_digest(content: Any = None,
                             attachments: Optional[Iterable[Any]] = None) -> str:
    """正文 + 附件的规范化 SHA-256（hex，64 字符）。

    规范化 = ``json.dumps(..., ensure_ascii=False, sort_keys=True,
    separators=(",", ":"))``。同一 (content, attachments) 在任何进程/任何时间都
    得到同一 digest；digest 是判断「payload 有没有被改过」的唯一依据。
    """
    try:
        atts = list(attachments or [])
    except TypeError:
        atts = []
    payload = {"content": "" if content is None else str(content), "attachments": atts}
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def derive_delivery_key(*, channel: str, target_ref: str, payload_digest: str,
                        run_id: Optional[str] = None,
                        source_ref: Optional[str] = None) -> str:
    """派生稳定幂等键：``reply:{channel}:{target}:{run|source}:{digest[:16]}``。

    「稳定」= 与本次发送的时间/进程无关：同一次逻辑投递（同一 run、同一目标、
    同一 payload）在任何重试/重启里都得到同一个 key，因此第二次入队会被唯一键
    抑制，而不是重发一条。
    """
    origin = str(run_id or source_ref or "-")
    key = "reply:{channel}:{target}:{origin}:{digest}".format(
        channel=str(channel or "-"),
        target=str(target_ref or "-"),
        origin=origin,
        digest=str(payload_digest or "")[:16],
    )
    return key[:255]


def _sanitize_meta(meta: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """只保留白名单里的标量 metadata（正文/附件/凭证一律丢弃）。"""
    if not meta:
        return None
    clean: Dict[str, Any] = {}
    for key in _META_ALLOWED_KEYS:
        value = meta.get(key)
        if value is None or isinstance(value, (dict, list, tuple, set, bytes)):
            continue
        if isinstance(value, datetime):
            value = value.isoformat()
        clean[key] = value
    return clean or None


# ── 结果与错误 ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class DeliveryResult:
    """一次 ``enqueue`` 的结果。

    ``created=False`` 表示命中幂等键（同 key 已存在），此时 ``delivery_id`` 指向
    已有行、``state`` 是它的当前状态。``should_send`` 明确回答「本次是否还要真的
    发送一次」：只有新记录、或既有记录处于可重试状态（pending/failed）才为 True。
    """

    delivery_id: Optional[str]
    created: bool
    state: Optional[str]
    idempotency_key: str
    payload_digest: str
    attempt: int = 1
    error_code: Optional[str] = None

    @property
    def should_send(self) -> bool:
        if not self.delivery_id:
            return False
        return bool(self.created or (self.state in RETRYABLE_STATES))

    @property
    def deduplicated(self) -> bool:
        return not self.created


class DeliveryConflict(Exception):
    """同一个幂等键对应了不同的 payload digest（payload 不可变边界被触碰）。"""

    def __init__(self, delivery_id: Optional[str], idempotency_key: str,
                 existing_digest: str, incoming_digest: str,
                 existing_state: Optional[str] = None) -> None:
        self.delivery_id = delivery_id
        self.idempotency_key = idempotency_key
        self.existing_digest = existing_digest
        self.incoming_digest = incoming_digest
        self.existing_state = existing_state
        super().__init__(
            "delivery payload conflict: key={key} existing={old}({state}) "
            "incoming={new}".format(
                key=idempotency_key, old=str(existing_digest)[:16],
                state=existing_state, new=str(incoming_digest)[:16],
            )
        )


class DeliveryStateError(Exception):
    """非法的状态迁移（例如把 delivered 改回 failed）。"""


# ── store ───────────────────────────────────────────────────────────────────

class ReplyDeliveryStore:
    """``reply_deliveries`` 的持久化读写（每方法自开/自关 session，无进程内缓存）。

    会话工厂按 §A.7 规则取**模块级 ``SessionLocal`` 的当前绑定**（调用时 import），
    这样 ``tests/conftest.py::real_db`` 的 patch 仍生效，也不会制造两库分裂。
    """

    def __init__(self, session_factory: Optional[Callable[[], Any]] = None):
        self._session_factory = session_factory

    # -- 基础设施 ---------------------------------------------------------
    def _factory(self) -> Callable[[], Any]:
        if self._session_factory is not None:
            return self._session_factory
        from models.database import SessionLocal

        return SessionLocal

    @staticmethod
    def _model():
        from models.reply_delivery import ReplyDelivery

        return ReplyDelivery

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.utcnow()

    # -- 写 ---------------------------------------------------------------
    def enqueue(self, *, channel: str, target_ref: str, payload_digest: str,
                idempotency_key: Optional[str] = None,
                run_id: Optional[str] = None,
                payload_meta: Optional[Dict[str, Any]] = None,
                attempt: int = 1) -> DeliveryResult:
        """幂等入队：落一条 ``pending`` 投递（同 key 不新建、异 payload 拒绝）。"""
        channel = (channel or "").strip()
        target_ref = (target_ref or "").strip()
        digest = (payload_digest or "").strip()
        if not channel:
            raise ValueError("channel 不能为空")
        if not target_ref:
            raise ValueError("target_ref 不能为空")
        if not digest:
            raise ValueError("payload_digest 不能为空")
        key = (idempotency_key or derive_delivery_key(
            channel=channel, target_ref=target_ref, payload_digest=digest,
            run_id=run_id)).strip()[:255]

        model = self._model()
        delivery_id = str(uuid.uuid4())
        now = self._utcnow()
        session = self._factory()()
        try:
            existing = self._find_row(session, key)
            if existing is not None:
                return self._dedup(existing, digest)

            session.add(model(
                delivery_id=delivery_id,
                run_id=run_id,
                channel=channel[:32],
                target_ref=target_ref[:255],
                payload_digest=digest[:64],
                idempotency_key=key,
                state="pending",
                attempt=max(1, int(attempt)),
                error_code=None,
                payload_meta=_sanitize_meta(payload_meta),
                created_at=now,
                delivered_at=None,
            ))
            from sqlalchemy.exc import IntegrityError as _IntegrityError

            try:
                session.commit()
            except _IntegrityError:
                # 并发下另一个 writer 抢先插入同一 key：回滚后按同 key 语义处理。
                session.rollback()
                existing = self._find_row(session, key)
                if existing is None:
                    raise
                return self._dedup(existing, digest)
            return DeliveryResult(
                delivery_id=delivery_id, created=True, state="pending",
                idempotency_key=key, payload_digest=digest[:64],
                attempt=max(1, int(attempt)),
            )
        finally:
            session.close()

    def _find_row(self, session, key: str):
        model = self._model()
        return (
            session.query(model)
            .filter(model.idempotency_key == key)
            .one_or_none()
        )

    def _dedup(self, existing, incoming_digest: str) -> DeliveryResult:
        if existing.payload_digest != incoming_digest[:64]:
            raise DeliveryConflict(
                delivery_id=existing.delivery_id,
                idempotency_key=existing.idempotency_key,
                existing_digest=existing.payload_digest,
                incoming_digest=incoming_digest,
                existing_state=existing.state,
            )
        return DeliveryResult(
            delivery_id=existing.delivery_id, created=False,
            state=existing.state, idempotency_key=existing.idempotency_key,
            payload_digest=existing.payload_digest,
            attempt=int(existing.attempt or 1),
            error_code=existing.error_code,
        )

    # -- 调用方事务内写（R10a：群聊单事务）--------------------------------
    def enqueue_in_session(self, session, *, channel: str, target_ref: str,
                           payload_digest: str,
                           idempotency_key: Optional[str] = None,
                           run_id: Optional[str] = None,
                           payload_meta: Optional[Dict[str, Any]] = None,
                           attempt: int = 1) -> DeliveryResult:
        """在**调用方事务**内幂等入队 pending（不 commit / 不 close）。

        语义与 :meth:`enqueue` 完全一致：同 key 同 digest 幂等返回已有行
        （``created=False``）、同 key 异 digest 抛 :class:`DeliveryConflict`、
        新 key 插入 ``pending``。区别只在**事务归属**：本方法使用调用方传入的
        ``session`` 且只 ``flush()``，提交/回滚由调用方负责。R10a 的群聊发送靠它
        把「delivery pending → 本地可见消息 → 消费草稿 → delivered」合并进同一
        事务，任一步失败整笔回滚。

        并发插入同一 key 时 ``flush()`` 会抛 ``IntegrityError``；此时事务已不可
        继续，调用方必须 rollback（不在事务中途「回读再决定」，半提交没有意义）。
        """
        channel = (channel or "").strip()
        target_ref = (target_ref or "").strip()
        digest = (payload_digest or "").strip()
        if not channel:
            raise ValueError("channel 不能为空")
        if not target_ref:
            raise ValueError("target_ref 不能为空")
        if not digest:
            raise ValueError("payload_digest 不能为空")
        key = (idempotency_key or derive_delivery_key(
            channel=channel, target_ref=target_ref, payload_digest=digest,
            run_id=run_id)).strip()[:255]

        model = self._model()
        existing = self._find_row(session, key)
        if existing is not None:
            return self._dedup(existing, digest)

        delivery_id = str(uuid.uuid4())
        session.add(model(
            delivery_id=delivery_id,
            run_id=run_id,
            channel=channel[:32],
            target_ref=target_ref[:255],
            payload_digest=digest[:64],
            idempotency_key=key,
            state="pending",
            attempt=max(1, int(attempt)),
            error_code=None,
            payload_meta=_sanitize_meta(payload_meta),
            created_at=self._utcnow(),
            delivered_at=None,
        ))
        session.flush()
        return DeliveryResult(
            delivery_id=delivery_id, created=True, state="pending",
            idempotency_key=key, payload_digest=digest[:64],
            attempt=max(1, int(attempt)),
        )

    def mark_delivered(self, delivery_id: Optional[str], *,
                       attempt: Optional[int] = None) -> bool:
        """落 ``delivered``（只有 pending/failed 可迁入；终态不回退）。"""
        values: Dict[str, Any] = {"state": "delivered", "delivered_at": self._utcnow(),
                                  "error_code": None}
        if attempt is not None:
            values["attempt"] = int(attempt)
        return self._transition(delivery_id, values)

    def mark_delivered_in_session(self, session, delivery_id: Optional[str], *,
                                  attempt: Optional[int] = None) -> bool:
        """在**调用方事务**内落 ``delivered``（不 commit）。

        与 :meth:`mark_delivered` 同一条件（只有 ``pending``/``failed`` 可迁入）
        与同一组值；返回是否命中一行。调用方必须把 ``False`` 当作失败并回滚，
        否则会出现「本地消息已写、投递状态没落」的半条。
        """
        if not delivery_id:
            return False
        from sqlalchemy import update as _sa_update

        model = self._model()
        values: Dict[str, Any] = {
            "state": "delivered",
            "delivered_at": self._utcnow(),
            "error_code": None,
        }
        if attempt is not None:
            values["attempt"] = int(attempt)
        res = session.execute(
            _sa_update(model)
            .where(
                model.delivery_id == delivery_id,
                model.state.in_(list(RETRYABLE_STATES)),
            )
            .values(**values)
        )
        return res.rowcount == 1

    def mark_failed(self, delivery_id: Optional[str], *,
                    error_code: Optional[str] = None,
                    attempt: Optional[int] = None) -> bool:
        """落 ``failed``（可重试）；``attempt`` 缺省时指向下一次尝试。"""
        model = self._model()
        values: Dict[str, Any] = {
            "state": "failed",
            "error_code": (str(error_code)[:64] if error_code else "send_failed"),
        }
        # attempt 只在失败时自增（下一次尝试序号），保持单调；由 SQL 表达式完成，
        # 避免「先读后写」在并发下互相覆盖。
        values["attempt"] = int(attempt) if attempt is not None else (model.attempt + 1)
        return self._transition(delivery_id, values)

    def mark_unknown(self, delivery_id: Optional[str], *,
                     error_code: Optional[str] = None) -> bool:
        """落 ``unknown``（外部结果不确定：**不盲发**，需人工/对账决定）。"""
        values: Dict[str, Any] = {
            "state": "unknown",
            "error_code": (str(error_code)[:64] if error_code else "unknown_outcome"),
        }
        return self._transition(delivery_id, values)

    def _transition(self, delivery_id: Optional[str], values: Dict[str, Any]) -> bool:
        if not delivery_id:
            return False
        from sqlalchemy import update as _sa_update
        from sqlalchemy.exc import OperationalError as _OperationalError

        model = self._model()
        session = self._factory()()
        try:
            try:
                stmt = (
                    _sa_update(model)
                    .where(
                        model.delivery_id == delivery_id,
                        model.state.in_(list(RETRYABLE_STATES)),
                    )
                    .values(**values)
                )
                res = session.execute(stmt)
                rowcount = res.rowcount
            except _OperationalError:
                session.rollback()
                return False
            if rowcount == 1:
                session.commit()
                return True
            session.rollback()
            return False
        finally:
            session.close()

    # -- 读 ---------------------------------------------------------------
    def list_pending(self, *, channel: Optional[str] = None, limit: int = 100,
                     include_failed: bool = True) -> List[Dict[str, Any]]:
        """列出未投递的 delivery（``pending`` + 可选 ``failed``），按入队顺序。"""
        model = self._model()
        states = list(RETRYABLE_STATES) if include_failed else ["pending"]
        session = self._factory()()
        try:
            query = session.query(model).filter(model.state.in_(states))
            if channel:
                query = query.filter(model.channel == str(channel))
            rows = (
                query.order_by(model.created_at.asc())
                .limit(max(1, int(limit)))
                .all()
            )
            return [self._to_dict(row) for row in rows]
        finally:
            session.close()

    def get(self, delivery_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not delivery_id:
            return None
        model = self._model()
        session = self._factory()()
        try:
            row = session.query(model).filter(
                model.delivery_id == delivery_id).one_or_none()
            return self._to_dict(row) if row is not None else None
        finally:
            session.close()

    def find(self, idempotency_key: Optional[str]) -> Optional[Dict[str, Any]]:
        if not idempotency_key:
            return None
        model = self._model()
        session = self._factory()()
        try:
            row = self._find_row(session, str(idempotency_key)[:255])
            return self._to_dict(row) if row is not None else None
        finally:
            session.close()

    # -- 不可变边界 -------------------------------------------------------
    def assert_payload_unchanged(self, delivery_id: Optional[str],
                                 payload_digest: str) -> bool:
        """校验 payload 是否仍与记录一致：**已投递**后内容不可变。

        语义（R9 草稿/投递边界）：

        * ``delivered``（已投递）且 digest 不同 ⇒ 抛 :class:`DeliveryConflict`：
          已经发出去的内容不允许再被改写；
        * 未投递（pending/failed/unknown）且 digest 不同 ⇒ 返回 ``False``：
          草稿阶段允许发现内容变化，由调用方决定是新建投递（新 key）还是拒绝；
        * digest 相同 ⇒ ``True``；记录不存在 ⇒ ``False``。
        """
        row = self.get(delivery_id)
        if row is None:
            return False
        incoming = (payload_digest or "").strip()[:64]
        if row["payload_digest"] == incoming:
            return True
        if row["state"] == "delivered":
            raise DeliveryConflict(
                delivery_id=row["delivery_id"],
                idempotency_key=row["idempotency_key"],
                existing_digest=row["payload_digest"],
                incoming_digest=incoming,
                existing_state=row["state"],
            )
        return False

    def count(self, *, channel: Optional[str] = None) -> int:
        model = self._model()
        session = self._factory()()
        try:
            query = session.query(model)
            if channel:
                query = query.filter(model.channel == str(channel))
            return int(query.count())
        finally:
            session.close()

    @staticmethod
    def _to_dict(row) -> Dict[str, Any]:
        return {
            "delivery_id": row.delivery_id,
            "run_id": row.run_id,
            "channel": row.channel,
            "target_ref": row.target_ref,
            "payload_digest": row.payload_digest,
            "idempotency_key": row.idempotency_key,
            "state": row.state,
            "attempt": int(row.attempt or 1),
            "error_code": row.error_code,
            "payload_meta": row.payload_meta,
            "created_at": row.created_at,
            "delivered_at": row.delivered_at,
        }


# ── 发送边界 ────────────────────────────────────────────────────────────────

async def dispatch_once(
    *,
    channel: str,
    target_ref: str,
    sender: Callable[[], Any],
    content: Any = None,
    attachments: Optional[Iterable[Any]] = None,
    payload_digest: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    run_id: Optional[str] = None,
    source_ref: Optional[str] = None,
    payload_meta: Optional[Dict[str, Any]] = None,
    store: Optional[ReplyDeliveryStore] = None,
    enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    """**先落 pending → 发送 → 落终态** 的单次投递。

    参数
    ----
    sender: 无参可等待函数（``async def`` / 返回 awaitable）。返回 False 视为
        本次未送达（落 ``failed``，可重试）；抛异常时先落 ``failed`` 再向上抛，
        保证「发送失败」不会只存在于日志里。
    enabled: ``None`` ⇒ 读 ``FECLAW_REPLY_DELIVERY`` flag；关闭时直接发送、
        **不写库**（现有路径逐字不变）。

    返回 ``dict``：``{enabled, delivery_id, created, deduplicated, sent, state,
    idempotency_key, error_code}``。
    """
    digest = payload_digest or canonical_payload_digest(content, attachments)
    key = idempotency_key or derive_delivery_key(
        channel=channel, target_ref=target_ref, payload_digest=digest,
        run_id=run_id, source_ref=source_ref,
    )
    is_enabled = reply_delivery_enabled() if enabled is None else bool(enabled)

    if not is_enabled:
        ok = await sender()
        return {
            "enabled": False,
            "delivery_id": None,
            "created": None,
            "deduplicated": False,
            "sent": bool(ok),
            "state": None,
            "idempotency_key": key,
            "error_code": None,
        }

    ledger = store or ReplyDeliveryStore()
    try:
        result = ledger.enqueue(
            channel=channel, target_ref=target_ref, payload_digest=digest,
            idempotency_key=key, run_id=run_id, payload_meta=payload_meta,
        )
    except DeliveryConflict:
        raise
    except Exception as exc:  # noqa: BLE001 - 账本不可用不阻塞发送
        # 缺表 / 库不可用：退回旧路径直接发送，并让调用方看到 enabled=False。
        logger.warning(
            "[ReplyDelivery] 投递账本不可用，退化直接发送 channel=%s key=%s: %s",
            channel, key, exc,
        )
        ok = await sender()
        return {
            "enabled": False,
            "delivery_id": None,
            "created": None,
            "deduplicated": False,
            "sent": bool(ok),
            "state": None,
            "idempotency_key": key,
            "error_code": "ledger_unavailable",
        }
    if not result.should_send:
        return {
            "enabled": True,
            "delivery_id": result.delivery_id,
            "created": result.created,
            "deduplicated": True,
            "sent": False,
            "state": result.state,
            "idempotency_key": result.idempotency_key,
            "error_code": result.error_code,
        }

    try:
        ok = await sender()
    except Exception as exc:  # noqa: BLE001 - 先落 failed 再抛给调用方
        _safe_mark(ledger.mark_failed, result.delivery_id,
                   error_code=type(exc).__name__)
        raise

    if not ok:
        _safe_mark(ledger.mark_failed, result.delivery_id,
                   error_code="transport_rejected")
        return {
            "enabled": True,
            "delivery_id": result.delivery_id,
            "created": result.created,
            "deduplicated": False,
            "sent": False,
            "state": "failed",
            "idempotency_key": result.idempotency_key,
            "error_code": "transport_rejected",
        }

    _safe_mark(ledger.mark_delivered, result.delivery_id)
    return {
        "enabled": True,
        "delivery_id": result.delivery_id,
        "created": result.created,
        "deduplicated": False,
        "sent": True,
        "state": "delivered",
        "idempotency_key": result.idempotency_key,
        "error_code": None,
    }


def _safe_mark(method: Callable[..., Any], delivery_id: Optional[str], **kwargs) -> None:
    """落终态失败只记 warning：账本写入不能把「已经发出去的消息」变成异常。"""
    try:
        method(delivery_id, **kwargs)
    except Exception as exc:  # pragma: no cover - 账本不可用时的降级路径
        logger.warning(
            "[ReplyDelivery] 终态写入失败 delivery=%s: %s", delivery_id, exc)


# ── cron occurrence 账本（R9 commit3）──────────────────────────────────────
#
# 定时任务的一次触发 = 一个 ``(task_id, occurrence_at)``。去重直接复用
# ``reply_deliveries.idempotency_key``（不新建表）：同一 occurrence 只有一条
# 投递记录，``delivered`` 才算真的投过，``pending`` 是「已 claim、未确认送达」
# 的崩溃窗口。
#
# **没有接进 scheduler**：``services/scheduler_service.py`` 不在 R9 的写入范围，
# 且 APScheduler 当前从未 start（cron 根本不会触发）。这里只交账本 API，接通
# 时机属 R10（恢复 scheduler 时在 job 提交入口调用 ``claim``）。

def _normalize_occurrence(occurrence_at: datetime) -> datetime:
    """归一化 occurrence：UTC、naive、秒精度（微秒不参与去重键）。"""
    if not isinstance(occurrence_at, datetime):
        raise TypeError("occurrence_at 必须是 datetime")
    if occurrence_at.tzinfo is not None:
        from datetime import timezone

        occurrence_at = occurrence_at.astimezone(timezone.utc).replace(tzinfo=None)
    return occurrence_at.replace(microsecond=0)


def derive_cron_occurrence_key(task_id: Any, occurrence_at: datetime) -> str:
    """派生 occurrence 幂等键：``cron:{task_id}:{occurrence_iso}``。

    同一 (task, occurrence) 在任何进程/任何重试里都得到同一 key；不同 task 或
    不同 occurrence 是不同 key。秒精度：调度器给的微秒抖动不会造成重复触发。
    """
    occurrence = _normalize_occurrence(occurrence_at)
    return "cron:{task}:{iso}".format(
        task=task_id, iso=occurrence.strftime("%Y-%m-%dT%H:%M:%S"))[:255]


def select_fireable_occurrences(occurrences: Iterable[datetime], *,
                                now: Optional[datetime] = None,
                                grace_seconds: int = DEFAULT_MISFIRE_GRACE_SECONDS
                                ) -> List[datetime]:
    """misfire 规则：只返回**最近一个仍在宽限内**的 occurrence。

    * 未来 occurrence 不触发（``occurrence > now`` 丢弃）；
    * 过期超过 ``grace_seconds`` 的 occurrence 丢弃（**不批量补发**）；
    * 多条都在宽限内时只取最近一条（一次恢复只补一条，不制造积压）。

    返回 0 或 1 个元素。
    """
    reference = _normalize_occurrence(now or datetime.utcnow())
    grace = max(0, int(grace_seconds))
    fresh: List[datetime] = []
    for value in occurrences or []:
        occurrence = _normalize_occurrence(value)
        if occurrence > reference:
            continue
        if (reference - occurrence).total_seconds() > grace:
            continue
        fresh.append(occurrence)
    if not fresh:
        return []
    return [max(fresh)]


class CronOccurrenceLedger:
    """cron occurrence 去重账本（``reply_deliveries`` 上的派生视图）。

    ``claim`` 的返回语义与 ``ReplyDeliveryStore.enqueue`` 一致：
    ``created=True`` 表示本次是第一个 claim（应当执行/投递）；``created=False``
    且 ``should_send=False`` 表示该 occurrence 已经触发过（不得再投一次）；
    ``should_send=True``（pending/failed）表示上次停在崩溃窗口或明确失败，
    允许重试。

    flag（``FECLAW_CRON_OCCURRENCE_DEDUP``）关闭时 ``claim`` 返回 ``None``，
    调用方必须继续走旧的「直接执行」路径 —— 现有 cron 行为逐字不变。
    """

    def __init__(self, store: Optional[ReplyDeliveryStore] = None,
                 enabled: Optional[bool] = None,
                 grace_seconds: int = DEFAULT_MISFIRE_GRACE_SECONDS):
        self._store = store
        self._enabled = enabled
        self.grace_seconds = int(grace_seconds)

    def _is_enabled(self) -> bool:
        return (cron_occurrence_dedup_enabled()
                if self._enabled is None else bool(self._enabled))

    def _ledger(self) -> ReplyDeliveryStore:
        return self._store or ReplyDeliveryStore()

    def claim(self, *, task_id: Any, occurrence_at: datetime,
              channel: str = "cron", target_ref: Optional[str] = None,
              payload_digest: Optional[str] = None,
              payload_meta: Optional[Dict[str, Any]] = None,
              run_id: Optional[str] = None) -> Optional[DeliveryResult]:
        """幂等 claim 一个 occurrence；flag 关闭返回 ``None``。"""
        if not self._is_enabled():
            return None
        occurrence = _normalize_occurrence(occurrence_at)
        key = derive_cron_occurrence_key(task_id, occurrence)
        # cron 的 payload 是「生成之后才有」的：digest 取 occurrence 身份，
        # 不假装知道正文；正文永远不进这张表。
        digest = payload_digest or canonical_payload_digest(
            "occurrence:{task}:{iso}".format(
                task=task_id, iso=occurrence.isoformat()), None)
        meta = dict(payload_meta or {})
        meta.setdefault("task_id", task_id)
        meta.setdefault("channel", channel)
        meta.setdefault("occurrence_at", occurrence.isoformat())
        return self._ledger().enqueue(
            channel=channel,
            target_ref=target_ref or f"task:{task_id}",
            payload_digest=digest,
            idempotency_key=key,
            run_id=run_id,
            payload_meta=meta,
        )

    def has_fired(self, task_id: Any, occurrence_at: datetime) -> bool:
        """该 occurrence 是否已有记录（pending/delivered/failed 都算「已 claim」）。"""
        key = derive_cron_occurrence_key(task_id, occurrence_at)
        return self._ledger().find(key) is not None

    def fireable_now(self, occurrences: Iterable[datetime], *,
                     now: Optional[datetime] = None) -> List[datetime]:
        """便捷入口：按本账本的宽限规则筛出应当触发的 occurrence。"""
        return select_fireable_occurrences(
            occurrences, now=now, grace_seconds=self.grace_seconds)


__all__ = [
    "CRON_OCCURRENCE_FLAG_ENV",
    "DEFAULT_MISFIRE_GRACE_SECONDS",
    "DELIVERY_FLAG_ENV",
    "DELIVERY_STATES",
    "RETRYABLE_STATES",
    "TERMINAL_STATES",
    "CronOccurrenceLedger",
    "DeliveryConflict",
    "DeliveryResult",
    "DeliveryStateError",
    "ReplyDeliveryStore",
    "canonical_payload_digest",
    "cron_occurrence_dedup_enabled",
    "derive_cron_occurrence_key",
    "derive_delivery_key",
    "dispatch_once",
    "reply_delivery_enabled",
    "select_fireable_occurrences",
]
