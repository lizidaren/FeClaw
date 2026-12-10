"""
Interrupt Controller & WorkSession Manager - Agent V2

将 Agent 从「一问一答」升级为「自驱自主」的关键基础设施。

包含：
- InterruptType: 中断类型常量
- Interrupt: 中断消息
- WorkSession: 一次工作会话（WORKING 状态）
- WorkSessionManager: 全局会话管理
- InterruptController: 中断分发器（共享服务）
- CoprocessorService: per IM Agent 的协处理器（定时任务/文件监控）

设计原则：
- 单进程模式：直接函数调用 / 内存队列
- 多 Worker 模式（未来）：通过 Redis PubSub 推送（已留 hook）
- WorkSession 是运行时对象，不持久化（Worker 挂掉 → WorkSession 消失 → Agent 回 DORMANT）
- Coprocessor 是 per-Agent 独立 task，与 WorkSession 解耦，Agent 删除时销毁
"""
import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from app_runtime import get_client_notifier

logger = logging.getLogger(__name__)


# ============== Durable IRQ（R8b：通知去重持久化） ==============
#
# 设计边界（规格 R8 / T09、§5.6）：
# * 审批结果等通知先落 ``interrupt_records``（pending）再投递；重复通知按唯一键
#   ``(run_id, approval_id, outcome)``（以及派生的 ``dedup_key``）去重，第二次不再
#   入队/唤醒进程 —— 重启、重试、双 worker 都不会把同一个审批结果注入两次。
# * **只在显式 flag 下启用**：``FECLAW_DURABLE_IRQ`` 缺省关闭时 dispatch 逐字不变
#   （不写库、不加延迟），生产行为与 R8a 一致。
# * 记录只存最小 metadata（channel / group_id / action / cron_id 等），**绝不**存
#   消息正文、触发文本或密钥；正文由 MessageStore / Buffer 的唯一写入边界负责。
# * 库不可用时**退化**为进程内通知并记 warning：宁可重复一次通知，也不丢通知；
#   因此 durable IRQ 不宣称 at-most-once 的强保证（未验证项：真实库故障/多 worker）。

DURABLE_IRQ_FLAG_ENV = "FECLAW_DURABLE_IRQ"

_DURABLE_FLAG_TRUE = frozenset({"1", "true", "on", "yes", "enable", "enabled"})
_DURABLE_FLAG_FALSE = frozenset({"0", "false", "off", "no", "disable", "disabled"})

#: 允许写进 ``payload_meta`` 的键（最小 metadata；正文/触发文本/凭证一律不落库）。
_META_ALLOWED_KEYS = (
    "channel", "group_id", "action", "cron_id", "irq_round", "watch",
)

#: dispatch 的“重复通知”哨兵（与 None=未启用/记录失败 区分）。
_DUPLICATE_NOTIFICATION = object()
#: 通知在上游（如 reply_buffer 的「先写持久化通知，再唤醒」）已经落库，
#: dispatch 只需投递并标记 delivered，不重复写记录。
_EXTERNAL_RECORD = object()


def durable_irq_enabled(environ: Optional[Dict[str, str]] = None) -> bool:
    """是否启用 durable IRQ 去重（**缺省 False**：不改变现有通知路径）。

    优先级：环境变量 ``FECLAW_DURABLE_IRQ`` 显式值 > ``settings.FECLAW_DURABLE_IRQ``。
    """
    import os

    env = os.environ if environ is None else environ
    raw = (env.get(DURABLE_IRQ_FLAG_ENV) or "").strip().lower()
    if raw in _DURABLE_FLAG_TRUE:
        return True
    if raw in _DURABLE_FLAG_FALSE:
        return False
    try:
        from config import settings

        return bool(getattr(settings, "FECLAW_DURABLE_IRQ", False))
    except Exception:  # pragma: no cover - config 不可用时保守关闭
        return False


@dataclass(frozen=True)
class InterruptRecordResult:
    """一次 durable 通知记录的结果。``created=False`` 表示命中唯一键（重复通知）。"""

    record_id: str
    created: bool
    status: str
    dedup_key: str
    attempt: int = 1


def derive_interrupt_dedup_key(
    *,
    irq_type: str,
    agent_hash: str,
    run_id: Optional[str] = None,
    approval_id: Optional[str] = None,
    outcome: Optional[str] = None,
    dedup_key: Optional[str] = None,
) -> str:
    """派生稳定去重键（显式给出优先；审批通知用 ``(run, approval, outcome)``）。"""
    if dedup_key:
        return str(dedup_key)[:255]
    if approval_id and outcome:
        return f"approval:{run_id or '-'}:{approval_id}:{outcome}"[:255]
    if run_id:
        return (
            f"irq:{irq_type}:{run_id}:{approval_id or '-'}:{outcome or '-'}"
        )[:255]
    # 没有稳定身份（消息/定时等）：不去重，每次一条（不影响去重语义）
    return f"irq:{irq_type}:{agent_hash}:{uuid.uuid4().hex}"[:255]


def _sanitize_meta(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """只保留允许的最小 metadata 键（正文/触发文本/凭证一律丢弃）。"""
    if not payload:
        return None
    meta = {}
    for key in _META_ALLOWED_KEYS:
        value = payload.get(key)
        if value is None or isinstance(value, (dict, list)):
            continue
        meta[key] = value
    return meta or None


class DurableInterruptLog:
    """``interrupt_records`` 的持久化读写（每方法自开/自关 session，无进程内缓存）。

    会话工厂按 §A.7 规则取**模块级 ``SessionLocal`` 的当前绑定**，这样
    ``tests/conftest.py::real_db`` 的 patch 仍然生效，也不会制造两库分裂。
    """

    def __init__(self, session_factory: Optional[Callable[[], Any]] = None):
        self._session_factory = session_factory

    def _factory(self) -> Callable[[], Any]:
        if self._session_factory is not None:
            return self._session_factory
        from models.database import SessionLocal
        return SessionLocal

    @staticmethod
    def _model():
        from models.interrupt_record import InterruptRecord
        return InterruptRecord

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.utcnow()

    # ── 写 ──────────────────────────────────────────────────────────────

    def record_pending(
        self,
        *,
        irq_type: str,
        agent_hash: str,
        run_id: Optional[str] = None,
        approval_id: Optional[str] = None,
        outcome: Optional[str] = None,
        dedup_key: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        source: str = "interrupt_controller",
        attempt: int = 1,
    ) -> InterruptRecordResult:
        """落一条 ``pending`` 通知；命中唯一键时返回已有行（``created=False``）。

        幂等语义：同一 ``(run_id, approval_id, outcome)``（或同一 ``dedup_key``）的
        第二次调用不会新增行，也不会覆盖已有状态（已 delivered/consumed 的行保持）。
        """
        key = derive_interrupt_dedup_key(
            irq_type=irq_type, agent_hash=agent_hash, run_id=run_id,
            approval_id=approval_id, outcome=outcome, dedup_key=dedup_key,
        )
        record_id = str(uuid.uuid4())
        now = self._utcnow()
        model = self._model()

        session = self._factory()()
        try:
            session.add(model(
                record_id=record_id,
                dedup_key=key,
                run_id=run_id,
                approval_id=approval_id,
                outcome=outcome,
                irq_type=str(irq_type),
                agent_hash=str(agent_hash),
                source=str(source or "interrupt_controller")[:32],
                status="pending",
                attempt=int(attempt),
                payload_meta=_sanitize_meta(payload),
                created_at=now,
                delivered_at=None,
                consumed_at=None,
            ))
            from sqlalchemy.exc import IntegrityError as _IntegrityError

            try:
                session.commit()
            except _IntegrityError:
                session.rollback()
                existing = self._find_duplicate(session, key, run_id, approval_id, outcome)
                if existing is None:
                    raise
                return InterruptRecordResult(
                    record_id=existing.record_id,
                    created=False,
                    status=existing.status,
                    dedup_key=existing.dedup_key,
                    attempt=int(existing.attempt or 1),
                )
            return InterruptRecordResult(
                record_id=record_id, created=True, status="pending",
                dedup_key=key, attempt=int(attempt),
            )
        finally:
            session.close()

    def _find_duplicate(self, session, key, run_id, approval_id, outcome):
        model = self._model()
        row = session.query(model).filter(model.dedup_key == key).one_or_none()
        if row is not None:
            return row
        if run_id and approval_id and outcome:
            return (
                session.query(model)
                .filter(
                    model.run_id == run_id,
                    model.approval_id == approval_id,
                    model.outcome == outcome,
                )
                .one_or_none()
            )
        return None

    def mark_delivered(self, record_id: Optional[str], *,
                       attempt: Optional[int] = None) -> bool:
        """标记已交给进程内队列/唤醒（已 consumed 的行不回退）。"""
        return self._update_status(record_id, "delivered", attempt=attempt)

    def mark_consumed(self, record_id: Optional[str]) -> bool:
        """标记已被 WorkLoop / TOCTOU 注入消费。"""
        return self._update_status(record_id, "consumed")

    def mark_failed(self, record_id: Optional[str]) -> bool:
        """标记一次投递失败（可重投；consumed 的行不回退）。"""
        return self._update_status(record_id, "failed")

    def _update_status(self, record_id, status, *, attempt=None) -> bool:
        if not record_id:
            return False
        from sqlalchemy import update as _sa_update
        from sqlalchemy.exc import OperationalError as _OperationalError

        model = self._model()
        now = self._utcnow()
        values: Dict[str, Any] = {"status": status}
        if status == "delivered":
            values["delivered_at"] = now
        if status == "consumed":
            values["consumed_at"] = now
        if attempt is not None:
            values["attempt"] = int(attempt)
        session = self._factory()()
        try:
            try:
                res = session.execute(
                    _sa_update(model)
                    .where(
                        model.record_id == record_id,
                        model.status != "consumed",
                    )
                    .values(**values)
                )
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

    # ── 读（崩溃恢复：列出未消费通知）────────────────────────────────────

    def list_unconsumed(
        self,
        *,
        agent_hash: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """列出 ``consumed_at IS NULL`` 的通知（含 pending / delivered / failed）。"""
        model = self._model()
        session = self._factory()()
        try:
            query = session.query(model).filter(model.consumed_at.is_(None))
            if agent_hash:
                query = query.filter(model.agent_hash == str(agent_hash))
            rows = (
                query.order_by(model.created_at.asc())
                .limit(max(1, int(limit)))
                .all()
            )
            return [self._to_dict(row) for row in rows]
        finally:
            session.close()

    def get(self, record_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not record_id:
            return None
        model = self._model()
        session = self._factory()()
        try:
            row = session.query(model).filter(
                model.record_id == record_id).one_or_none()
            return self._to_dict(row) if row is not None else None
        finally:
            session.close()

    def approval_run_id(self, approval_id: Optional[str]) -> Optional[str]:
        """从 ``approval_records`` 只读解析 run_id（审批结论通知的去重键需要）。"""
        if not approval_id:
            return None
        try:
            from models.approval_record import ApprovalRecord
        except Exception:  # pragma: no cover - 审批表不可用时不去重 run 维度
            return None
        session = self._factory()()
        try:
            row = session.query(ApprovalRecord).filter(
                ApprovalRecord.approval_id == str(approval_id)).one_or_none()
            return getattr(row, "run_id", None) if row is not None else None
        except Exception:  # 表缺失/库不可用：返回 None，退回 (approval, outcome) 去重
            return None
        finally:
            session.close()

    @staticmethod
    def _to_dict(row) -> Dict[str, Any]:
        return {
            "record_id": row.record_id,
            "dedup_key": row.dedup_key,
            "run_id": row.run_id,
            "approval_id": row.approval_id,
            "outcome": row.outcome,
            "irq_type": row.irq_type,
            "agent_hash": row.agent_hash,
            "source": row.source,
            "status": row.status,
            "attempt": int(row.attempt or 1),
            "payload_meta": row.payload_meta,
            "created_at": row.created_at,
            "delivered_at": row.delivered_at,
            "consumed_at": row.consumed_at,
        }


# ============== Interrupt Type 常量 ==============

class InterruptType:
    """中断类型常量（IRQ 向量表）"""
    MESSAGE = "irq_message"               # 群/单聊新消息
    CRON = "irq_cron"                     # 协处理器定时器到期
    WEBHOOK = "irq_webhook"               # 外部 HTTP 回调
    FILE_CHANGE = "irq_file_change"       # VFS 文件变化
    SEMANTIC_ALERT = "irq_semantic_alert" # 兴趣话题监测
    BG_TASK_DONE = "irq_bg_task_done"     # 后台任务完成
    WATCHDOG = "irq_watchdog"             # 系统监控


class Priority:
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


# ============== WorkSession 子状态 ==============

class WorkSessionState:
    """WorkSession 工作循环的子状态（设计稿 §3.1）"""
    IDLE = "idle"               # 刚创建，未开始处理
    PROCESSING = "processing"   # 正在调 LLM API
    TOOL_CALL = "tool_call"     # LLM 返回 tool_call，执行中
    INTERRUPTED = "interrupted" # 有新的中断注入
    FLUSHING = "flushing"       # Agent 调了 flush()
    WATCHDOG = "watchdog"       # LLM 断了，正在分析


# ============== Interrupt 数据类 ==============

@dataclass
class Interrupt:
    """中断消息"""
    irq_type: str
    agent_hash: str
    priority: str = Priority.MEDIUM
    payload: Dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=datetime.utcnow)
    # R8b：durable IRQ 开启时指向 interrupt_records.record_id（消费时据此落 consumed）。
    # 缺省 None ⇒ 未启用 durable 或记录失败，旧路径逐字不变。
    record_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "irq_type": self.irq_type,
            "agent_hash": self.agent_hash,
            "priority": self.priority,
            "payload": self.payload,
            "created_at": self.created_at.isoformat(),
            "record_id": self.record_id,
        }


# ============== WorkSession ==============

@dataclass
class WorkSession:
    """一次工作会话（Agent WORKING 状态的表现）"""
    id: str
    agent_hash: str
    channel: Optional[str] = None      # 触发渠道
    group_id: Optional[str] = None
    started_at: datetime = field(default_factory=datetime.utcnow)
    last_activity: datetime = field(default_factory=datetime.utcnow)
    interrupted_count: int = 0
    interrupt_queue: List[Interrupt] = field(default_factory=list)
    state: str = WorkSessionState.IDLE
    running: bool = False              # 工作循环是否运行中
    interrupts_popped: int = 0         # 已消费的中断数，用于区分冷启动 vs 事件循环
    # Gen 2 IM Agent 灰度流：(session_id → 累积 draft 文本)，在 reply_buffer_flush 推 confirm 时清空
    draft_buffers: Dict[str, str] = field(default_factory=dict)

    def is_expired(self, max_hours: float = 12.0) -> bool:
        return (datetime.utcnow() - self.started_at) > timedelta(hours=max_hours)


class WorkSessionManager:
    """WorkSession 全局管理器（进程内单例）"""
    _instance: Optional["WorkSessionManager"] = None

    def __init__(self):
        self._sessions: Dict[str, WorkSession] = {}  # agent_hash → WorkSession

    @classmethod
    def instance(cls) -> "WorkSessionManager":
        if cls._instance is None:
            cls._instance = WorkSessionManager()
        return cls._instance

    def get_or_create(self, agent_hash: str, channel: Optional[str] = None,
                      group_id: Optional[str] = None) -> WorkSession:
        if agent_hash not in self._sessions:
            self._sessions[agent_hash] = WorkSession(
                id=uuid.uuid4().hex[:8],
                agent_hash=agent_hash,
                channel=channel,
                group_id=group_id,
            )
            logger.info(f"[WorkSession] 创建: id={self._sessions[agent_hash].id} agent={agent_hash}")
        else:
            self._sessions[agent_hash].last_activity = datetime.utcnow()
        return self._sessions[agent_hash]

    def get(self, agent_hash: str) -> Optional[WorkSession]:
        return self._sessions.get(agent_hash)

    def close(self, agent_hash: str) -> None:
        if agent_hash in self._sessions:
            ws = self._sessions.pop(agent_hash)
            logger.info(f"[WorkSession] 关闭: id={ws.id} agent={agent_hash}")

    def is_working(self, agent_hash: str) -> bool:
        return agent_hash in self._sessions

    def all_sessions(self) -> List[WorkSession]:
        return list(self._sessions.values())

    def close_expired(self, max_hours: float = 12.0) -> int:
        """清理过期 WorkSession，返回清理数量"""
        expired = [h for h, ws in self._sessions.items() if ws.is_expired(max_hours)]
        for h in expired:
            self.close(h)
        if expired:
            logger.info(f"[WorkSession] 清理过期会话 {len(expired)} 个")
        return len(expired)


# ============== InterruptController ==============

class InterruptController:
    """中断分发器（共享服务，进程内单例）

    单 Worker 模式：直接创建 WorkSession 或入队。
    多 Worker 模式（未来）：通过 Redis PubSub 推送。

    R8b：显式 flag（``FECLAW_DURABLE_IRQ``）开启时，``dispatch`` 先落
    ``interrupt_records``（pending）再入队/唤醒；同一去重键的重复通知直接丢弃。
    flag 关闭（缺省）时本类行为与 R8a 逐字一致。
    """
    _instance: Optional["InterruptController"] = None

    def __init__(self, durable_log: Optional["DurableInterruptLog"] = None):
        self._ws_manager = WorkSessionManager.instance()
        self._on_dispatch_hooks: List[Callable[[Interrupt], None]] = []
        # 可为测试/调用方显式注入；缺省按 flag 惰性构造（不读库、不建表）。
        self._durable_log = durable_log

    @classmethod
    def instance(cls) -> "InterruptController":
        if cls._instance is None:
            cls._instance = InterruptController()
        return cls._instance

    def add_hook(self, hook: Callable[[Interrupt], None]) -> None:
        """注册 dispatch 时的回调（用于日志/监控）。"""
        self._on_dispatch_hooks.append(hook)

    # ── R8b：durable 记录（缺省不启用）──────────────────────────────────

    def _get_durable_log(self) -> Optional["DurableInterruptLog"]:
        if not durable_irq_enabled():
            return None
        if self._durable_log is None:
            try:
                self._durable_log = DurableInterruptLog()
            except Exception as exc:  # noqa: BLE001 - 记录层不可用不阻断通知
                logger.warning(f"[Interrupt] durable log 不可用，退化进程内通知: {exc}")
                return None
        return self._durable_log

    def _pre_record(self, interrupt: Interrupt):
        """投递前落 durable 记录；返回记录结果 / 重复哨兵 / None(未启用)。

        去重键 ``(run_id, approval_id, outcome)``：审批结论通知从
        ``approval_records.run_id`` 只读补齐 run 维度；旧路径没有 run 时退化为
        ``(approval_id, outcome)`` 的派生键，仍然去重。
        """
        # 上游已持久化（``interrupt.record_id`` 已设置）：不重复写记录，只投递。
        if getattr(interrupt, "record_id", None):
            return _EXTERNAL_RECORD
        log = self._get_durable_log()
        if log is None:
            return None
        payload = interrupt.payload or {}
        try:
            approval_id = payload.get("request_id") or payload.get("approval_id")
            outcome = payload.get("outcome")
            run_id = payload.get("run_id")
            if approval_id and not run_id:
                run_id = log.approval_run_id(approval_id)
            result = log.record_pending(
                irq_type=interrupt.irq_type,
                agent_hash=interrupt.agent_hash,
                run_id=run_id,
                approval_id=approval_id,
                outcome=outcome,
                dedup_key=payload.get("dedup_key"),
                payload=payload,
                source=payload.get("source") or "interrupt_controller",
            )
            if not result.created:
                logger.info(
                    "[Interrupt] 重复通知已抑制 agent=%s type=%s key=%s status=%s",
                    interrupt.agent_hash, interrupt.irq_type,
                    result.dedup_key, result.status,
                )
                return _DUPLICATE_NOTIFICATION
            interrupt.record_id = result.record_id
            return result
        except Exception as exc:  # noqa: BLE001 - 记录失败不丢通知（退化进程内）
            logger.warning(
                f"[Interrupt] durable 记录失败，退化进程内通知 agent="
                f"{interrupt.agent_hash} type={interrupt.irq_type}: {exc}"
            )
            return None

    def _post_deliver(self, record, interrupt: Optional[Interrupt] = None) -> None:
        if record is None or record is _DUPLICATE_NOTIFICATION:
            return
        record_id = getattr(record, "record_id", None)
        if record is _EXTERNAL_RECORD:
            # 上游（reply_buffer 等）已写持久化通知：record_id 在 interrupt 上。
            record_id = getattr(interrupt, "record_id", None)
        if not record_id:
            return
        log = self._durable_log
        if log is None:
            try:
                log = DurableInterruptLog()
                self._durable_log = log
            except Exception:  # pragma: no cover - 记录层不可用
                return
        try:
            log.mark_delivered(record_id)
        except Exception as exc:  # noqa: BLE001 - 状态回写失败不影响已投递事实
            logger.warning(f"[Interrupt] mark_delivered 失败: {exc}")

    def _mark_consumed(self, interrupts: List[Interrupt]) -> None:
        log = self._durable_log
        if log is None:
            return
        for interrupt in interrupts:
            record_id = getattr(interrupt, "record_id", None)
            if not record_id:
                continue
            try:
                log.mark_consumed(record_id)
            except Exception as exc:  # noqa: BLE001 - 消费标记失败不影响处理
                logger.warning(
                    f"[Interrupt] mark_consumed 失败 record={record_id}: {exc}")

    def dispatch(self, interrupt: Interrupt) -> None:
        """分发一个中断。

        - Agent 正在 WORKING → 追加到 interrupt_queue
        - Agent DORMANT → 创建 WorkSession，并自动启动 _work_loop 处理中断

        R8b：durable IRQ 开启时，先落 pending 记录；重复通知（同一去重键）直接返回，
        绝不第二次入队/唤醒。记录失败只退化记 warning，不阻断通知。
        """
        record = self._pre_record(interrupt)
        if record is _DUPLICATE_NOTIFICATION:
            return
        ws = self._ws_manager.get(interrupt.agent_hash)
        if ws:
            ws.interrupt_queue.append(interrupt)
            ws.interrupted_count += 1
            logger.info(
                f"[Interrupt] 入队 agent={interrupt.agent_hash} "
                f"type={interrupt.irq_type} queue_len={len(ws.interrupt_queue)}"
            )
            self._post_deliver(record, interrupt)
        else:
            ws = self._ws_manager.get_or_create(
                interrupt.agent_hash,
                channel=interrupt.payload.get("channel"),
                group_id=interrupt.payload.get("group_id"),
            )
            ws.interrupt_queue.append(interrupt)
            ws.running = True
            logger.info(
                f"[Interrupt] 创建 WorkSession agent={interrupt.agent_hash} "
                f"type={interrupt.irq_type}"
            )
            # 自动启动工作循环（关键：否则 WorkSession 永远不处理中断）
            asyncio.create_task(self._work_loop(ws))
            self._post_deliver(record, interrupt)
            # 触发 hook（扩展用）
            for hook in self._on_dispatch_hooks:
                try:
                    hook(interrupt)
                except Exception as e:
                    logger.warning(f"[Interrupt] hook failed: {e}")

    def consume_pending(self, agent_hash: str) -> List[Interrupt]:
        """消费掉 agent 所有 pending 中断，返回消费列表。"""
        ws = self._ws_manager.get(agent_hash)
        if not ws:
            return []
        consumed = ws.interrupt_queue
        ws.interrupt_queue = []
        if consumed:
            logger.info(f"[Interrupt] 消费 {len(consumed)} 条中断 agent={agent_hash}")
            self._mark_consumed(consumed)
        return consumed

    def consume_pending_messages(self, agent_hash: str) -> List[Interrupt]:
        """只消费 MESSAGE 类型的 pending 中断（供 TOCTOU 注入用）。

        保留 CRON / FILE_CHANGE 等其他类型给 work_loop 正常处理，
        避免 MESSAGE 中断被 work_loop 二次消费而产生重复回复。
        """
        ws = self._ws_manager.get(agent_hash)
        if not ws:
            return []
        consumed = [i for i in ws.interrupt_queue if i.irq_type == InterruptType.MESSAGE]
        if consumed:
            ws.interrupt_queue = [
                i for i in ws.interrupt_queue if i.irq_type != InterruptType.MESSAGE
            ]
            logger.info(
                f"[Interrupt] TOCTOU 消费 {len(consumed)} 条 MESSAGE 中断 agent={agent_hash}"
            )
            self._mark_consumed(consumed)
        return consumed

    def close_session(self, agent_hash: str) -> None:
        self._ws_manager.close(agent_hash)

    async def _work_loop(self, ws: WorkSession) -> None:
        """按设计走状态机：消费 interrupt_queue，管理 WorkSession 子状态。"""
        try:
            while ws.running and not ws.is_expired():
                if not ws.interrupt_queue:
                    ws.state = WorkSessionState.IDLE
                    await asyncio.sleep(1)
                    continue

                interrupt = ws.interrupt_queue.pop(0)
                ws.interrupts_popped += 1
                self._mark_consumed([interrupt])
                ws.state = WorkSessionState.PROCESSING
                await self._handle_interrupt(ws, interrupt)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"[WorkLoop] agent={ws.agent_hash} error: {e}")
        finally:
            ws.running = False
            ws.state = WorkSessionState.IDLE
            self._ws_manager.close(ws.agent_hash)

    async def _handle_interrupt(self, ws: WorkSession, interrupt: Interrupt) -> None:
        """处理一个中断——所有渠道（group/web/wechat/desktop）走同一套 buffer 路径。

        IM Agent 设计原则（统一）：
        - Agent 的直接输出是「私有的」思考过程，不会自动发给用户
        - 若要回复，必须依次调用 reply_buffer_write + reply_buffer_flush 工具
        - flush 时按 channel 参数路由到目标：
            * "group"   → 写 GroupMessage + 触发群内其他 IM Agent 回链
            * "web"     → 推 WebSocket 给前端
            * "wechat"  → 微信 API 推送
            * "desktop" → 推 WebSocket (chat_reply 事件)
        - ChatService 加载 ChatHistory 时按 channel 过滤（不同渠道互不混淆）

        「私聊也走 buffer」的理由：
        1. Agent 在私聊和群聊中的行为一致（避免两套心智模型）
        2. 统一 prompt 模板，上下文不混乱
        3. 用户的心智模型：IM Agent = 真实人类（思考 → 写 → 发）
        """
        from services.chat_service import ChatService, ChatInput
        logger.info(
            f"[WorkLoop] agent={ws.agent_hash} state={ws.state} "
            f"type={interrupt.irq_type}"
        )
        payload = interrupt.payload or {}
        channel = payload.get("channel", "group")
        group_id = payload.get("group_id")
        user_id = payload.get("user_id")
        to_user_id = payload.get("to_user_id")           # wechat only
        msg_id = payload.get("msg_id")                   # for tracking
        session_id = payload.get("session_id")           # web SSE correlation
        trigger_content = payload.get("trigger_content", "")
        trigger_sender = payload.get("trigger_sender", "")

        # 获取 Agent 自己的身份信息：soul.md 第一行（去除 # / 标题符号）
        # Bug fix：原代码读 persona config（默认 "# FeClaw 助手"），与 soul.md 矛盾
        agent_identity = ""
        try:
            from models.agent_profile import AgentProfile as _AP
            from models.database import SessionLocal as _SL
            _adb = _SL()
            _ap = _adb.query(_AP).filter(_AP.hash == ws.agent_hash).first()
            _ap_name = _ap.name if _ap and _ap.name else ""
            _adb.close()
            # 从 VFS 读 soul.md（与 chat_service.build_system_prompt 同源）
            _soul_first = ""
            try:
                from services.virtual_filesystem import VirtualFileSystem
                _vfs = VirtualFileSystem(agent_hash=ws.agent_hash)
                _raw = _vfs.cat("/workspace/agent/soul.md")
                if _raw and not _raw.startswith("Error"):
                    # 跳过空行/标题前缀，提取首条非空内容
                    for _ln in _raw.splitlines():
                        _ln = _ln.strip()
                        if not _ln:
                            continue
                        # 去掉 # 标题符号
                        _ln = _ln.lstrip("#").strip()
                        if _ln:
                            _soul_first = _ln[:80]
                            break
            except Exception:
                pass
            if _soul_first:
                agent_identity = f"（你是 {_ap_name or '?'}，人格：{_soul_first}）"
            elif _ap_name:
                agent_identity = f"（你是 {_ap_name}）"
        except Exception:
            pass

        # ====== 构造统一 prompt（不分私聊/群聊） ======
        if trigger_content:
            header = ("📩 你收到了来自 " + str(trigger_sender) + " 的消息")
            if agent_identity:
                header += " " + agent_identity
            header += "：\n" + trigger_content + "\n\n"
            prompt = header
            prompt += "📌 你输出的任何文字都只是思考过程，不会发给任何人。\n"
            prompt += "如果你要让对方看到你的回复，**必须**依次调用这两个工具：\n"
            prompt += "  1. reply_buffer_write(content=\"你的回复\") — 写入要发的消息\n"

            # 按渠道给具体的 flush 调用示例
            flush_parts = [f'channel="{channel}"']
            if channel == "group":
                if group_id:
                    flush_parts.append(f'group_id="{group_id}"')
            elif channel == "wechat":
                if to_user_id:
                    flush_parts.append(f'to_user_id="{to_user_id}"')
            elif channel == "web":
                if user_id is not None:
                    flush_parts.append(f'user_id={user_id!r}')
                if session_id:
                    flush_parts.append(f'session_id="{session_id}"')
            elif channel == "mobile":
                if user_id is not None:
                    flush_parts.append(f'user_id={user_id!r}')
                if session_id:
                    flush_parts.append(f'session_id="{session_id}"')
                if msg_id is not None:
                    flush_parts.append(f'msg_id="{msg_id}"')
            elif channel == "desktop":
                if user_id is not None:
                    flush_parts.append(f'user_id={user_id!r}')
                if msg_id:
                    flush_parts.append(f'msg_id="{msg_id}"')
            flush_call = ", ".join(flush_parts)
            destination = {
                "group": "群",
                "web": "Web 私聊用户",
                "wechat": "微信用户",
                "desktop": "Desktop 用户",
            }.get(channel, "对方")
            prompt += f"  2. reply_buffer_flush({flush_call}) — 推送到{destination}\n"

            prompt += "⚠️ 不调工具，没人看得到。\n\n"
            prompt += "你还可以选择：\n"
            # 从 AgentConfig 读 enabled 工具列表（最多展示 3 个），避免列出被禁用的工具
            _tool_examples = ["file_read", "file_write", "file_list"]
            try:
                from models.database import SessionLocal as _SL2, AgentConfig as _AC2
                _adb2 = _SL2()
                _tc = _adb2.query(_AC2).filter(
                    _AC2.agent_hash == ws.agent_hash,
                    _AC2.key == f"agents/{ws.agent_hash}/tools"
                ).first()
                _adb2.close()
                if _tc and _tc.value:
                    import json as _json
                    _tv = _json.loads(_tc.value)
                    _enabled = _tv.get("enabled") or []
                    if _enabled:
                        _tool_examples = _enabled[:3]
            except Exception:
                pass
            prompt += f"- 调用其他工具处理任务（如 {', '.join(_tool_examples)} 等）\n"
            prompt += "- 输出 **DORMANT** 关闭会话进入休眠（下次有新消息会唤醒你）"
        else:
            prompt = (
                f"[系统触发] 收到 {interrupt.irq_type} 中断\n\n"
                "📌 重要规则：你的直接输出是私有的（思考过程），不会被发给任何渠道。"
                "要发送消息，必须使用 reply_buffer_write + reply_buffer_flush 工具。"
            )

        try:
            ws.state = WorkSessionState.PROCESSING
            # ChatService 加载 channel 特定的 ChatHistory（每渠道独立的对话）
            # Fix: IRQ 路径必须把 group_id 透传给 ChatService，
            # 否则 AgentToolsService 会走「个人模式」分支，
            # 与群聊的 /mnt/group/{gid}/ 路径解析及 group 双写逻辑不一致。
            cs = ChatService(
                agent_hash=ws.agent_hash,
                channel=channel,
                group_id=group_id,
            )
            full = ""
            # Gen 2 IM Agent 灰度字流：web 渠道时把 LLM 中间 token + tool_call_arg 实时推 WS（draft）。
            # Classic Agent / group / wechat / desktop 渠道不受影响（仅 web 走 draft 通道）。
            notifier = None
            if channel in ("web", "mobile"):
                # R11b：经通知端口推送；端口未注册时与旧 try/except 同语义
                # —— 只是跳过 draft 推送，不阻塞本轮 IRQ。
                notifier = get_client_notifier()
                if notifier is None:
                    logger.warning(
                        "[WorkLoop] WS 通知端口未注册，draft 推送已跳过"
                    )

            async def _push_draft(
                draft_user_id: Optional[int],
                draft_session_id: Optional[str],
                payload: Dict[str, Any],
            ) -> None:
                """只把 draft 推给触发本轮 IRQ 的用户和会话。"""
                if (
                    not notifier
                    or draft_user_id is None
                    or not draft_session_id
                ):
                    return
                try:
                    await notifier.send_to(
                        draft_user_id,
                        draft_session_id,
                        payload,
                    )
                except Exception as _e:
                    logger.debug(f"[WorkLoop] draft push failed: {_e}")

            async for event in cs.chat(input=ChatInput(text=prompt, skip_history=False)):
                t = str(event.type)
                if t == "ChatEventType.TEXT":
                    if hasattr(event, "content") and event.content:
                        _chunk = str(event.content)
                        full += _chunk
                        if channel in ("web", "mobile") and session_id:
                            ws.draft_buffers[session_id] = (
                                ws.draft_buffers.get(session_id, "") + _chunk
                            )
                            await _push_draft(user_id, session_id, {
                                "type": "draft",
                                "event": "draft",
                                "channel": channel,
                                "agent_hash": ws.agent_hash,
                                "session_id": session_id,
                                "user_id": user_id,
                                "content": _chunk,
                            })
                elif t == "ChatEventType.TOOL_CALL_ARG":
                    # 工具参数也以 draft 形式推（前端可显示小灰字「调用 X… 参数：…」）
                    if channel in ("web", "mobile") and session_id:
                        _arg = getattr(event, "content", "") or ""
                        _tn = getattr(event, "tool_name", "") or ""
                        if _arg:
                            ws.draft_buffers[session_id] = (
                                ws.draft_buffers.get(session_id, "") + _arg
                            )
                            await _push_draft(user_id, session_id, {
                                "type": "draft",
                                "event": "draft",
                                "channel": channel,
                                "agent_hash": ws.agent_hash,
                                "session_id": session_id,
                                "user_id": user_id,
                                "content": _arg,
                                "tool_name": _tn,
                            })
                elif t == "ChatEventType.DONE":
                    break

            full = (full or "").strip()
            # 任何渠道：不再"直接输出即回复"；只有在调用 flush 工具后才推送。
            # full 收集到的只是 LLM 流式文本（含工具调用），真正发送在 reply_buffer_flush 内完成。
            ws.state = WorkSessionState.FLUSHING if full and full.strip() not in ("NO_REPLY", "SILENT", "DORMANT") else WorkSessionState.IDLE
            if full and full.strip() in ("NO_REPLY", "SILENT"):
                logger.info(f"[WorkLoop] agent={ws.agent_hash} {full.strip()}, no flush")
            elif full and full.strip() == "DORMANT":
                logger.info(f"[WorkLoop] agent={ws.agent_hash} DORMANT, closing session")
                self._ws_manager.close(ws.agent_hash)
                ws.running = False
                return  # 跳过 finally 的 state 设置，WS 已销毁
            logger.info(
                f"[WorkLoop] agent={ws.agent_hash} channel={channel} "
                f"response_len={len(full)} type={interrupt.irq_type}"
            )
        except Exception as e:
            logger.warning(f"[_handle_interrupt] agent={ws.agent_hash} channel={channel} error: {e}")
        finally:
            ws.state = WorkSessionState.IDLE if not ws.interrupt_queue else WorkSessionState.PROCESSING


# ============== Coprocessor Service ==============

class CoprocessorService:
    """per IM Agent 的协处理器（独立 asyncio.Task）

    职责：
    - 定时器（Cron）轮询
    - 文件变化监测
    - 兴趣话题监测（留 hook，P3 实现）
    - Webhook 接收（留 hook，P3 实现）

    生命周期：
    - Agent 创建（agent_mode=im）→ start(agent_hash)
    - Agent 删除 → stop(agent_hash)
    - 服务器重启 → restart_all() 从 DB 加载所有 IM Agent 配置并启动
    """
    _agents: Dict[str, asyncio.Task] = {}  # agent_hash → asyncio.Task

    @classmethod
    async def start(cls, agent_hash: str) -> None:
        """启动单个 IM Agent 的协处理器（幂等）。"""
        if agent_hash in cls._agents:
            return
        task = asyncio.create_task(cls._coprocessor_loop(agent_hash))
        cls._agents[agent_hash] = task
        logger.info(f"[Coprocessor] 启动 agent={agent_hash}")

    @classmethod
    async def stop(cls, agent_hash: str) -> None:
        """停止协处理器（清理任务并从映射中移除）。"""
        task = cls._agents.pop(agent_hash, None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning(f"[Coprocessor] stop error: {e}")
        logger.info(f"[Coprocessor] 停止 agent={agent_hash}")

    @classmethod
    def is_running(cls, agent_hash: str) -> bool:
        return agent_hash in cls._agents

    @classmethod
    async def restart_all(cls) -> int:
        """服务器重启时调用：从 DB 加载所有 agent_mode='im' 的 Agent 并启动协处理器。"""
        # 延迟导入避免循环依赖
        from models.database import SessionLocal
        from models.agent_profile import AgentProfile

        db = SessionLocal()
        try:
            im_agents = (
                db.query(AgentProfile)
                .filter(AgentProfile.agent_mode == "im")
                .all()
            )
            for agent in im_agents:
                await cls.start(agent.hash)
            logger.info(f"[Coprocessor] restart_all 启动了 {len(im_agents)} 个 IM Agent")
            return len(im_agents)
        except Exception as e:
            logger.error(f"[Coprocessor] restart_all 失败: {e}")
            return 0
        finally:
            db.close()

    @classmethod
    async def _coprocessor_loop(cls, agent_hash: str) -> None:
        """单 Agent 协处理器主循环。"""
        try:
            while True:
                try:
                    configs = await cls._load_config(agent_hash)

                    # 1. 执行到期 cron
                    for cron in configs.get("crons", []):
                        if cls._is_due(cron):
                            await cls._execute_cron(agent_hash, cron)

                    # 2. 文件变化监测
                    for watch in configs.get("file_watches", []):
                        if await cls._check_file_change(agent_hash, watch):
                            InterruptController.instance().dispatch(Interrupt(
                                irq_type=InterruptType.FILE_CHANGE,
                                agent_hash=agent_hash,
                                priority=Priority.LOW,
                                payload={"watch": watch},
                            ))

                except Exception as inner_e:
                    logger.warning(f"[Coprocessor] agent={agent_hash} 循环内错误: {inner_e}")

                # 3. 休眠 10s（每 10s 一轮）
                await asyncio.sleep(10)
        except asyncio.CancelledError:
            logger.info(f"[Coprocessor] 协处理器被取消 agent={agent_hash}")
            raise
        except Exception as e:
            logger.error(f"[Coprocessor] agent={agent_hash} 主循环异常退出: {e}")

    @classmethod
    async def _load_config(cls, agent_hash: str) -> Dict[str, Any]:
        """从 agent_config 表加载 coprocessor_config.json 内容。

        存储 key 约定：`agents/{hash}/system/coprocessor_config.json`
        """
        from models.database import AgentConfig, SessionLocal

        config_key = f"agents/{agent_hash}/system/coprocessor_config.json"
        db = SessionLocal()
        try:
            cfg = (
                db.query(AgentConfig)
                .filter(AgentConfig.key == config_key)
                .first()
            )
            if not cfg or not cfg.value:
                return {"crons": [], "file_watches": []}
            try:
                return json.loads(cfg.value)
            except json.JSONDecodeError:
                logger.warning(f"[Coprocessor] {config_key} 不是合法 JSON，重置为空")
                return {"crons": [], "file_watches": []}
        finally:
            db.close()

    @classmethod
    def _save_config(cls, agent_hash: str, config: Dict[str, Any]) -> None:
        """写回 agent_config 表。"""
        from models.database import AgentConfig, SessionLocal

        config_key = f"agents/{agent_hash}/system/coprocessor_config.json"
        db = SessionLocal()
        try:
            cfg = (
                db.query(AgentConfig)
                .filter(AgentConfig.key == config_key)
                .first()
            )
            if cfg:
                cfg.value = json.dumps(config, ensure_ascii=False)
                cfg.updated_at = datetime.utcnow()
            else:
                cfg = AgentConfig(
                    key=config_key,
                    value=json.dumps(config, ensure_ascii=False),
                    agent_hash=agent_hash,
                    description="Coprocessor configuration (cron/file_watches/topic_watches)",
                )
                db.add(cfg)
            db.commit()
        except Exception as e:
            logger.error(f"[Coprocessor] save_config 失败: {e}")
        finally:
            db.close()

    @classmethod
    def _is_due(cls, cron: Dict[str, Any]) -> bool:
        """简单判断 cron 是否到期（基于 last_run_at + interval_sec）。"""
        interval = cron.get("interval_sec", 0)
        if interval <= 0:
            return False
        last_run_str = cron.get("last_run_at")
        if not last_run_str:
            return True
        try:
            last_run = datetime.fromisoformat(last_run_str)
        except ValueError:
            return True
        return (datetime.utcnow() - last_run).total_seconds() >= interval

    @classmethod
    async def _execute_cron(cls, agent_hash: str, cron: Dict[str, Any]) -> None:
        """执行一个到期 cron：分发 IRQ_CRON 给 Agent。"""
        logger.info(f"[Coprocessor] cron 到期 agent={agent_hash} cron={cron.get('id')}")
        # 读完整配置（异步，避免阻塞事件循环）
        configs = await cls._load_config(agent_hash)
        crons = configs.get("crons", [])

        # 更新该 cron 的 last_run_at
        for c in crons:
            if c.get("id") == cron.get("id"):
                c["last_run_at"] = datetime.utcnow().isoformat()

        # 写回完整配置（保留 file_watches/topic_watches）
        configs["crons"] = crons
        await asyncio.to_thread(cls._save_config, agent_hash, configs)

        # 分发中断
        InterruptController.instance().dispatch(Interrupt(
            irq_type=InterruptType.CRON,
            agent_hash=agent_hash,
            priority=Priority.MEDIUM,
            payload={"cron_id": cron.get("id"), "task_desc": cron.get("task_desc", "")},
        ))

    @classmethod
    async def _check_file_change(cls, agent_hash: str, watch: Dict[str, Any]) -> bool:
        """检查文件是否发生变化（基于 mtime）。

        Returns:
            True 表示发生变化，应触发 IRQ_FILE_CHANGE
        """
        try:
            from services.storage_service import StorageService
            path = watch.get("path", "")
            if not path:
                return False
            storage = StorageService()
            # 简单实现：对比 VFS 中上次记录的 mtime
            last_mtime_str = watch.get("last_mtime")
            current = storage.get_file_meta(path)
            current_mtime = current.get("last_modified") if current else None
            if current_mtime and current_mtime != last_mtime_str:
                watch["last_mtime"] = current_mtime
                cls._save_config(agent_hash, {"file_watches": cls._load_config(agent_hash).get("file_watches", [])})
                return True
        except Exception as e:
            logger.debug(f"[Coprocessor] file_watch check 失败: {e}")
        return False

    # ========== 公开 API：coprocessor 配置 CRUD ==========

    @classmethod
    def add_cron(cls, agent_hash: str, schedule: str, task_desc: str,
                 created_by: str = "agent") -> Dict[str, Any]:
        """添加定时任务（被 coprocessor_add_cron 工具调用）。"""
        config = cls._load_config_sync(agent_hash)
        cron = {
            "id": uuid.uuid4().hex[:8],
            "schedule": schedule,       # 用户输入的 cron 表达式（保留供 UI 显示）
            "interval_sec": cls._parse_schedule_to_interval(schedule),
            "task_desc": task_desc,
            "created_by": created_by,    # "agent" | "user"
            "created_at": datetime.utcnow().isoformat(),
        }
        config.setdefault("crons", []).append(cron)
        cls._save_config(agent_hash, config)
        return cron

    @classmethod
    def remove_cron(cls, agent_hash: str, cron_id: str) -> bool:
        """删除定时任务。"""
        config = cls._load_config_sync(agent_hash)
        before = len(config.get("crons", []))
        config["crons"] = [c for c in config.get("crons", []) if c.get("id") != cron_id]
        if len(config["crons"]) < before:
            cls._save_config(agent_hash, config)
            return True
        return False

    @classmethod
    def list_crons(cls, agent_hash: str) -> List[Dict[str, Any]]:
        config = cls._load_config_sync(agent_hash)
        return config.get("crons", [])

    @classmethod
    def add_file_watch(cls, agent_hash: str, path: str, pattern: Optional[str] = None) -> Dict[str, Any]:
        config = cls._load_config_sync(agent_hash)
        watch = {
            "id": uuid.uuid4().hex[:8],
            "path": path,
            "pattern": pattern,
            "created_at": datetime.utcnow().isoformat(),
        }
        config.setdefault("file_watches", []).append(watch)
        cls._save_config(agent_hash, config)
        return watch

    @classmethod
    def list_file_watches(cls, agent_hash: str) -> List[Dict[str, Any]]:
        config = cls._load_config_sync(agent_hash)
        return config.get("file_watches", [])

    @classmethod
    def list_all(cls, agent_hash: str) -> Dict[str, Any]:
        """列出所有协处理器配置。"""
        return cls._load_config_sync(agent_hash)

    @classmethod
    def _load_config_sync(cls, agent_hash: str) -> Dict[str, Any]:
        """同步版本的 _load_config（供 CRUD 工具调用）。"""
        from models.database import AgentConfig, SessionLocal

        config_key = f"agents/{agent_hash}/system/coprocessor_config.json"
        db = SessionLocal()
        try:
            cfg = (
                db.query(AgentConfig)
                .filter(AgentConfig.key == config_key)
                .first()
            )
            if not cfg or not cfg.value:
                return {"crons": [], "file_watches": []}
            try:
                return json.loads(cfg.value)
            except json.JSONDecodeError:
                return {"crons": [], "file_watches": []}
        finally:
            db.close()

    @staticmethod
    def _parse_schedule_to_interval(schedule: str) -> int:
        """解析 schedule 字符串为 interval_sec。

        支持的语法：
        - "@every 30s" / "@every 5m" / "@every 1h"
        - 简单 cron 字符串："*/10 * * * *" → 600 秒（粗略估算）

        Returns:
            间隔秒数（>0），解析失败返回 60。
        """
        s = (schedule or "").strip()
        if not s:
            return 60
        if s.startswith("@every"):
            parts = s.split()
            if len(parts) >= 2:
                unit = parts[1][-1] if len(parts[1]) > 0 else "s"
                try:
                    n = int(parts[1][:-1])
                except ValueError:
                    return 60
                if unit == "s":
                    return max(1, n)
                if unit == "m":
                    return max(1, n * 60)
                if unit == "h":
                    return max(1, n * 3600)
        # 简单 cron 解析：返回默认 60s（复杂 cron 解析由 P3 引入 croniter 实现）
        return 60


# ============== 模块级单例访问 ==============

def get_work_session_manager() -> WorkSessionManager:
    return WorkSessionManager.instance()


def get_interrupt_controller() -> InterruptController:
    return InterruptController.instance()


__all__ = [
    "InterruptType",
    "Priority",
    "WorkSessionState",
    "Interrupt",
    "WorkSession",
    "WorkSessionManager",
    "InterruptController",
    "CoprocessorService",
    "DURABLE_IRQ_FLAG_ENV",
    "durable_irq_enabled",
    "DurableInterruptLog",
    "InterruptRecordResult",
    "derive_interrupt_dedup_key",
    "get_work_session_manager",
    "get_interrupt_controller",
]
