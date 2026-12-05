"""
Approval Service — Agent 文件修改审批（P3 / R7 T08）

设计哲学：Agent 是参谋不是操作员。
- 群共享文件（.share/ 活文档）需要人审批才能改
- 参考库（.ref/）和附件（.attach/）一律只读，Agent 申请也不批
- 审批即执行：审批通过后系统直接调用 file_write / edit 执行被请求的操作
- TOCTOU 防护：审批前记录目标文件 checksum，审批后重算对比

R7 / T08：**ApprovalRecord（DB）是审批权威**。
- 旧的进程内 ``_requests`` 字典降级为「短时 DTO 缓存 + 进程内 payload 暂存」，缓存
  失效/落后**不影响正确性**：所有决定都走 DB 条件 UPDATE（state/version CAS）。
- 敏感正文不落库：被审批执行的参数（content / old_string / new_string）只在当前
  进程内存中暂存（与原内存权威行为一致），DB 只保存 ``payload_digest`` 与最小
  metadata。**进程重启后 pending 记录仍可读/可拒绝，但不可再执行**——因为执行参数
  本就不该持久化；此时 grant 会 fail closed，而不是假装已写入。
- 状态机：``pending`` → ``granted|denied|expired|cancelled``；``granted`` 只能被
  消费一次（见 R7 commit2 的 ``consume``）。``conflict`` 是既有的「执行失败/内容
  变化」终态，为兼容现有调用方保留，永远不可再执行。

IRQ 命名规约（动态 action）：
  irq.permission.{action}.granted
  irq.permission.{action}.denied
  irq.permission.{action}.conflict
  irq.permission.{action}.expired

注意：本服务与 services.permission_service.PermissionService（基于 DB 的文件权限管理）
是不同概念 —— 那个管"Agent 能否读写某路径"，这个管"Agent 写共享文件需不需要人批"。
"""
import asyncio
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import update

logger = logging.getLogger(__name__)


# ========== IRQ 命名（动态 action） ==========

def permission_irq_type(action: str, outcome: str) -> str:
    """构造 IRQ 类型字符串。
    例：permission_irq_type('file_write', 'granted') → 'irq.permission.file_write.granted'
    """
    return f"irq.permission.{action}.{outcome}"


# ========== 审批动作枚举 ==========

class ApprovalAction(str, Enum):
    """P3 支持的审批动作（与现有工具名一致）"""
    FILE_WRITE = "file_write"
    EDIT = "edit"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    GRANTED = "granted"
    DENIED = "denied"
    CONFLICT = "conflict"  # TOCTOU: 文件被改了，或执行失败（兼容既有调用方）
    EXPIRED = "expired"
    CANCELLED = "cancelled"  # R7：run 取消后不得再执行已 grant 但未消费的审批


# 可被消费（= 真正执行）的唯一状态
CONSUMABLE_STATES = (ApprovalStatus.GRANTED,)
# 决策终态：不再接受任何 decision，也不可执行
TERMINAL_STATES = (
    ApprovalStatus.DENIED,
    ApprovalStatus.EXPIRED,
    ApprovalStatus.CANCELLED,
    ApprovalStatus.CONFLICT,
)
# 不可变状态（可安全缓存）：决策终态不会有后续变更；``granted`` 仍有 consumed_at
# 变更、``pending`` 仍有决策，二者**永远读 DB**。
_IMMUTABLE_STATE_VALUES = frozenset(s.value for s in TERMINAL_STATES)

_DEFAULT_TTL_SECONDS = 86400.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _epoch_to_dt(epoch: Optional[float]) -> Optional[datetime]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).replace(tzinfo=None)


def _dt_to_epoch(value: Optional[datetime]) -> Optional[float]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def payload_digest(arguments: Optional[Dict[str, Any]]) -> str:
    """参数指纹：规范化 JSON 的 sha256。绝不能把原文写进 DB。"""
    canonical = json.dumps(
        arguments if arguments is not None else {},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def derive_risk(action: str) -> str:
    """调用方未显式给出风险级别时的保守分类（不是授权依据）。"""
    if action == ApprovalAction.FILE_WRITE.value:
        return "medium"
    if action == ApprovalAction.EDIT.value:
        return "medium"
    return "high"


# ========== 数据模型（向后兼容的 DTO） ==========

@dataclass
class ApprovalRequest:
    """一次审批请求（对外 DTO；R7 起由 DB 记录投影而来）。

    ``arguments`` 是**进程内**执行参数，不落库：从 DB 重新加载的记录该字段为
    ``None``，表示「执行参数已不可用」（重启后不得假装能执行）。
    """
    id: str
    agent_hash: str                          # 申请者
    action: str                              # 'file_write' | 'edit'
    target: str                              # 审批卡发到哪里：'group:{id}' | 'user:{id}'
    intent: str                              # 人类可读的解释
    arguments: Optional[Dict[str, Any]] = None  # 待执行的参数（不落库）
    file_path: str = ""                      # 目标文件 VFS 路径（/mnt/group/1/.share/foo.md）
    file_cos_key: str = ""                   # COS key（feclaw/groups/1/.share/foo.md）
    file_scope: str = ""                     # '.share' | '.ref' | '.attach'
    checksum_at_request: str = ""            # 申请时的 sha256（hex）；空字符串表示文件不存在
    status: str = ApprovalStatus.PENDING
    created_at: float = 0.0
    expires_at: float = 0.0
    decided_at: Optional[float] = None
    decided_by: Optional[str] = None         # user_id 或 'auto'
    error: Optional[str] = None              # 执行失败原因

    def is_expired(self) -> bool:
        return time.time() > self.expires_at

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "agent_hash": self.agent_hash,
            "action": self.action,
            "target": self.target,
            "intent": self.intent,
            "arguments": self.arguments,
            "file_path": self.file_path,
            "file_cos_key": self.file_cos_key,
            "file_scope": self.file_scope,
            "checksum_at_request": self.checksum_at_request,
            "status": self.status,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "decided_at": self.decided_at,
            "decided_by": self.decided_by,
            "error": self.error,
        }


# ========== ApprovalService 单例 ==========

class ApprovalService:
    """审批服务（DB 权威 + 短时缓存）。

    Args:
        session_factory: 返回 SQLAlchemy Session 的零参可调用。缺省时按 A.7 规则
            **在调用时**取 ``models.database.SessionLocal`` 的当前绑定（这样
            ``real_db``/B2 委托/生产默认库都能解析到正确工厂，不在 import 期绑定）。
        clock: 可注入的 epoch 秒时钟（测试用；缺省 ``time.time``）。
        cache_ttl: DTO 读取缓存的秒数。缓存只服务读取提速，绝不作为写入依据。
    """

    _instance: Optional["ApprovalService"] = None

    def __init__(self, session_factory: Optional[Callable[[], Any]] = None,
                 clock: Optional[Callable[[], float]] = None,
                 cache_ttl: float = 5.0):
        self._session_factory = session_factory
        self._clock = clock or time.time
        self.cache_ttl = max(0.0, float(cache_ttl))
        # 兼容 app_runtime 的登记说明：_instance / _requests / _cleanup_task 仍在，
        # 但 _requests 已**不是**权威，只是 DTO 缓存 + 进程内 payload 暂存。
        self._requests: Dict[str, ApprovalRequest] = {}
        self._cache_at: Dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._cleanup_task: Optional[asyncio.Task] = None

    @classmethod
    def instance(cls) -> "ApprovalService":
        if cls._instance is None:
            cls._instance = ApprovalService()
        return cls._instance

    # ---------- 基础设施 ----------

    def _factory(self) -> Callable[[], Any]:
        if self._session_factory is not None:
            return self._session_factory
        # A.7：通过模块级名字的**当前绑定**取工厂，尊重 real_db patch / B2 委托。
        from models.database import SessionLocal
        return SessionLocal

    def _now(self) -> float:
        return float(self._clock())

    def _model(self):
        from models.approval_record import ApprovalRecord
        return ApprovalRecord

    # ---------- 行 ↔ DTO ----------

    def _to_request(self, row) -> ApprovalRequest:
        return ApprovalRequest(
            id=row.approval_id,
            agent_hash=row.requested_by,
            action=row.action,
            target=row.approver_target,
            intent=row.intent or "",
            arguments=None,
            file_path=row.resource_ref or "",
            file_cos_key="",              # 不落库；仅当前进程内的审批卡使用
            file_scope=row.resource_scope or "",
            checksum_at_request=row.checksum_at_request or "",
            status=row.state,             # 纯字符串状态值（与 ApprovalStatus 逐值可比）
            created_at=_dt_to_epoch(row.requested_at) or 0.0,
            expires_at=_dt_to_epoch(row.expires_at) or 0.0,
            decided_at=_dt_to_epoch(row.decided_at),
            decided_by=row.decided_by,
            error=row.error,
        )

    def _cached(self, approval_id: str) -> Optional[ApprovalRequest]:
        """只对**不可变终态**做短时读取缓存；pending/granted 永远回 DB 读。"""
        cached = self._requests.get(approval_id)
        if cached is None:
            return None
        if cached.status not in _IMMUTABLE_STATE_VALUES:
            return None
        at = self._cache_at.get(approval_id)
        if at is None or (self._now() - at) > self.cache_ttl:
            return None
        return cached

    def _forget(self, approval_id: str) -> None:
        self._requests.pop(approval_id, None)
        self._cache_at.pop(approval_id, None)

    def _fetch(self, approval_id: str) -> Optional[ApprovalRequest]:
        """从 DB 读一次并投影成 DTO（会话在投影完成后再关闭）。"""
        if not approval_id:
            return None
        model = self._model()
        session = self._factory()()
        try:
            row = session.query(model).filter(
                model.approval_id == approval_id
            ).one_or_none()
            if row is None:
                return None
            return self._to_request(row)
        finally:
            session.close()

    def _load_request(self, approval_id: str) -> Optional[ApprovalRequest]:
        """从 DB 读；合并本进程暂存的执行参数（不改变 DB 权威状态）。"""
        req = self._fetch(approval_id)
        if req is None:
            return None
        cached = self._requests.get(approval_id)
        if cached is not None and cached.arguments is not None:
            req.arguments = cached.arguments
        self._requests[approval_id] = req
        self._cache_at[approval_id] = self._now()
        return req

    def _load_required(self, approval_id: str) -> ApprovalRequest:
        req = self._load_request(approval_id)
        if req is None:
            raise KeyError(f"request {approval_id} not found")
        return req

    # ---------- CAS（唯一决策入口） ----------

    def _cas(self, approval_id: str, *, from_states, values: Dict[str, Any]) -> bool:
        """条件 UPDATE：只有当前 state ∈ from_states 才写入，并 version+1。

        返回 True = 本次调用赢得决策（单写者证据）；False = 状态已被别人改过。
        MySQL 行锁/真并发属未验证层；这里只用条件 UPDATE(rowcount) 给出证据。
        """
        model = self._model()
        session = self._factory()()
        try:
            stmt = (
                update(model)
                .where(model.approval_id == approval_id)
                .where(model.state.in_(tuple(from_states)))
                .values(version=model.version + 1, **values)
            )
            result = session.execute(stmt)
            session.commit()
            return bool(result.rowcount)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _try_expire(self, req: ApprovalRequest, *, now: Optional[float] = None,
                    reason: str = "expired") -> bool:
        """把仍然 pending 且已过期的记录 CAS 成 expired；返回是否本次改为 expired。"""
        now = self._now() if now is None else float(now)
        if req.status != ApprovalStatus.PENDING:
            return False
        if req.expires_at > now:
            return False
        changed = self._cas(
            req.id,
            from_states=(ApprovalStatus.PENDING.value,),
            values={
                "state": ApprovalStatus.EXPIRED.value,
                "decided_at": _utcnow(),
                "reason": reason,
            },
        )
        self._forget(req.id)
        return changed

    def invalidate(self, approval_id: str) -> None:
        """显式丢弃读取缓存（测试/运维对账用；不影响 DB 权威）。"""
        self._forget(approval_id)

    # ---------- 清理循环 ----------

    def start_cleanup_loop(self) -> None:
        """启动后台清理过期请求的循环。幂等。"""
        if self._cleanup_task is None or self._cleanup_task.done():
            try:
                self._cleanup_task = asyncio.create_task(self._cleanup_loop())
                logger.info("[ApprovalService] cleanup loop started")
            except RuntimeError as e:
                # 没有运行中的事件循环（导入阶段）——延后到第一次 create 时启动
                logger.debug(f"[ApprovalService] start_cleanup_loop deferred: {e}")

    async def _cleanup_loop(self) -> None:
        """每小时清理一次过期请求（清理的是 DB pending 行）。"""
        try:
            while True:
                await asyncio.sleep(3600)
                try:
                    expired = await self.expire_due()
                    if expired:
                        logger.info(f"[ApprovalService] cleanup expired={len(expired)}")
                except Exception as e:
                    logger.warning(f"[ApprovalService] cleanup error: {e}")
        except asyncio.CancelledError:
            logger.info("[ApprovalService] cleanup loop cancelled")

    # ========== CRUD ==========

    async def create_request(
        self,
        agent_hash: str,
        action: str,
        target: str,
        intent: str,
        arguments: Dict[str, Any],
        file_path: str,
        file_cos_key: str,
        file_scope: str,
        checksum_at_request: str,
        *,
        run_id: Optional[str] = None,
        invocation_id: Optional[str] = None,
        logical_call_id: Optional[str] = None,
        tool_name: Optional[str] = None,
        risk: Optional[str] = None,
        expires_in: Optional[float] = None,
    ) -> ApprovalRequest:
        """创建一条审批请求（DB 权威；写失败 fail closed，不回退内存权威）。

        流程：
        1. 写 ApprovalRecord（只存 payload_digest / 最小 metadata）
        2. 进程内暂存执行参数（不落库）
        3. **写一条审批卡到聊天流**（不是 IRQ —— IRQ 是 Agent 内部机制，
           人看不到；审批卡要给用户看 → 走 GroupMessage / ChatHistory）
        """
        model = self._model()
        now = self._now()
        ttl = _DEFAULT_TTL_SECONDS if expires_in is None else float(expires_in)
        digest = payload_digest(arguments)
        row = model(
            approval_id=uuid.uuid4().hex,
            run_id=run_id,
            invocation_id=invocation_id,
            logical_call_id=logical_call_id,
            tool_name=tool_name or action,
            risk=risk or derive_risk(action),
            requested_by=agent_hash,
            requested_at=_epoch_to_dt(now),
            approver_target=target,
            action=action,
            resource_ref=file_path,
            resource_scope=file_scope,
            checksum_at_request=checksum_at_request or "",
            payload_digest=digest,
            intent=(intent or "")[:512],
            state=ApprovalStatus.PENDING.value,
            expires_at=_epoch_to_dt(now + ttl),
            version=1,
        )
        session = self._factory()()
        try:
            session.add(row)
            session.commit()
            session.refresh(row)          # 取回列默认值（requested_at / expires_at 等）
            req = self._to_request(row)
        except Exception:
            session.rollback()
            logger.error(
                "[ApprovalService] create_request persistence FAILED (fail closed): "
                "agent=%s action=%s path=%s",
                agent_hash, action, file_path, exc_info=True,
            )
            raise
        finally:
            session.close()

        req.arguments = dict(arguments or {})
        self._requests[req.id] = req
        self._cache_at[req.id] = now
        logger.info(
            f"[ApprovalService] created id={req.id} agent={agent_hash} "
            f"action={action} path={file_path} scope={file_scope} run={run_id}"
        )

        # 第一次 create 时确保清理循环已启动
        self.start_cleanup_loop()

        # 写审批卡到聊天流（给人看）
        self._write_approval_card_to_chat(req)

        return req

    def get(self, request_id: str) -> Optional[ApprovalRequest]:
        """读审批请求。缓存命中只做短时提速；DB 才是权威。"""
        cached = self._cached(request_id)
        if cached is not None:
            return cached
        try:
            return self._load_request(request_id)
        except Exception as exc:  # DB 读失败：退回只读缓存，绝不据此写入
            stale = self._requests.get(request_id)
            if stale is not None:
                logger.warning(
                    "[ApprovalService] get(%s) DB read failed, serving cached DTO "
                    "read-only: %s", request_id, exc,
                )
                return stale
            raise

    def list_by_agent(self, agent_hash: str) -> List[ApprovalRequest]:
        model = self._model()
        session = self._factory()()
        try:
            rows = (
                session.query(model)
                .filter(model.requested_by == agent_hash)
                .order_by(model.requested_at.asc())
                .all()
            )
            return [self._to_request(r) for r in rows]
        finally:
            session.close()

    def list_by_target(self, target: str) -> List[ApprovalRequest]:
        """列出发往某个 target 的所有 pending 请求。"""
        model = self._model()
        session = self._factory()()
        try:
            rows = (
                session.query(model)
                .filter(
                    model.approver_target == target,
                    model.state == ApprovalStatus.PENDING.value,
                )
                .order_by(model.requested_at.asc())
                .all()
            )
            return [self._to_request(r) for r in rows]
        finally:
            session.close()

    def pending_for_run(self, run_id: str) -> List[ApprovalRequest]:
        """列出某次 run 尚未决定的审批（R7 commit2 的取消/恢复入口）。"""
        model = self._model()
        session = self._factory()()
        try:
            rows = (
                session.query(model)
                .filter(
                    model.run_id == run_id,
                    model.state == ApprovalStatus.PENDING.value,
                )
                .order_by(model.requested_at.asc())
                .all()
            )
            return [self._to_request(r) for r in rows]
        finally:
            session.close()

    # ---------- 决策 ----------

    async def grant(
        self,
        request_id: str,
        decided_by: str,
        executor: Optional[Callable[[ApprovalRequest], str]] = None,
    ) -> ApprovalRequest:
        """审批通过（pending→granted，只生效一次）。

        Args:
            request_id: 请求 ID
            decided_by: 谁批的（user_id 字符串）
            executor: 可选回调，用于实际执行 file_write/edit。
                     返回 'OK: ...' 或 'Error: ...'。
                     若不传，仅更新状态（外部用 _execute_request 自行执行）。

        重启语义：执行参数不落库，DB 重载的 DTO ``arguments is None``。此时若调用方
        要求执行（executor 非空），本次 grant **拒绝**（保持 pending），不假装已写入。
        """
        req = self._load_required(request_id)
        if req.status != ApprovalStatus.PENDING:
            raise ValueError(f"request {request_id} status={req.status}, cannot grant")
        if req.expires_at and req.expires_at < self._now():
            self._try_expire(req)
            raise ValueError(f"request {request_id} expired")
        if executor is not None and req.arguments is None:
            raise ValueError(
                f"request {request_id} 执行参数未持久化（敏感正文不落库）；"
                f"进程重启后不能执行，请重新发起审批"
            )

        now = self._now()
        claimed = self._cas(
            request_id,
            from_states=(ApprovalStatus.PENDING.value,),
            values={
                "state": ApprovalStatus.GRANTED.value,
                "decided_by": decided_by,
                "decided_at": _epoch_to_dt(now),
                "reason": None,
                "error": None,
            },
        )
        if not claimed:
            # 另一个决策者/清理器已先改状态：本次不产生任何效果
            current = self._load_request(request_id)
            status = getattr(current, "status", "unknown") if current else "unknown"
            raise ValueError(f"request {request_id} status={status}, cannot grant")

        outcome = "granted"
        if executor is not None:
            if not self._claim_consumption(request_id, now=now):
                raise ValueError(
                    f"request {request_id} 已被消费（grant 只能生效一次）"
                )
            try:
                result = executor(req)
            except Exception as e:  # 执行异常：可能已有外部副作用 → conflict，不重放
                result = f"Error: execute exception: {e}"
            if isinstance(result, str) and result.startswith("Error:"):
                self._cas(
                    request_id,
                    from_states=(ApprovalStatus.GRANTED.value,),
                    values={
                        "state": ApprovalStatus.CONFLICT.value,
                        "error": str(result)[:255],
                    },
                )
                outcome = "conflict"
            self._forget(request_id)
        else:
            # 决策本身已生效，保留进程内 payload 供“决定后执行”的旧调用方使用；
            # 但状态已 granted，无法再次 grant。
            pass

        current = self._load_request(request_id) or req
        logger.info(
            f"[ApprovalService] grant id={request_id} by={decided_by} "
            f"status={current.status}"
        )
        # Phase 4：通知 Agent —— 走 IRQ
        self._notify_agent(current, outcome)
        return current

    def _claim_consumption(self, request_id: str, *, now: Optional[float] = None) -> bool:
        """granted → 已消费（``consumed_at`` 原子 CAS）。第二次必败。"""
        model = self._model()
        now = self._now() if now is None else float(now)
        session = self._factory()()
        try:
            stmt = (
                update(model)
                .where(model.approval_id == request_id)
                .where(model.state == ApprovalStatus.GRANTED.value)
                .where(model.consumed_at.is_(None))
                .values(consumed_at=_epoch_to_dt(now), version=model.version + 1)
            )
            result = session.execute(stmt)
            session.commit()
            return bool(result.rowcount)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    async def deny(
        self,
        request_id: str,
        decided_by: str,
        reason: Optional[str] = None,
    ) -> ApprovalRequest:
        """审批拒绝（pending→denied，只生效一次）。"""
        req = self._load_required(request_id)
        if req.status != ApprovalStatus.PENDING:
            raise ValueError(f"request {request_id} status={req.status}, cannot deny")

        now = self._now()
        changed = self._cas(
            request_id,
            from_states=(ApprovalStatus.PENDING.value,),
            values={
                "state": ApprovalStatus.DENIED.value,
                "decided_by": decided_by,
                "decided_at": _epoch_to_dt(now),
                "reason": (reason or "")[:255] or None,
            },
        )
        if not changed:
            current = self._load_request(request_id)
            status = getattr(current, "status", "unknown") if current else "unknown"
            raise ValueError(f"request {request_id} status={status}, cannot deny")

        self._forget(request_id)
        current = self._load_request(request_id) or req
        current.error = reason
        logger.info(
            f"[ApprovalService] deny id={request_id} by={decided_by} "
            f"reason={reason!r}"
        )
        # Phase 4：通知 Agent
        self._notify_agent(current, "denied")
        return current

    async def expire_due(self, now: Optional[float] = None) -> List[ApprovalRequest]:
        """把所有过期的 pending 请求 CAS 成 EXPIRED，返回真正被改的列表。"""
        now = self._now() if now is None else float(now)
        model = self._model()
        session = self._factory()()
        try:
            rows = (
                session.query(model)
                .filter(
                    model.state == ApprovalStatus.PENDING.value,
                    model.expires_at < _epoch_to_dt(now),
                )
                .all()
            )
            candidates = [self._to_request(r) for r in rows]
        finally:
            session.close()

        expired: List[ApprovalRequest] = []
        now_dt = _epoch_to_dt(now)
        for req in candidates:
            changed = self._cas(
                req.id,
                from_states=(ApprovalStatus.PENDING.value,),
                values={
                    "state": ApprovalStatus.EXPIRED.value,
                    "decided_at": now_dt,
                    "reason": "expired",
                },
            )
            if changed:
                self._forget(req.id)
                expired.append(req)
        # Phase 4：通知所有刚到期的 Agent
        for r in expired:
            self._notify_agent(r, "expired")
        return expired

    @staticmethod
    def recompute_checksum(content: Optional[bytes]) -> str:
        """重算目标文件的 sha256。content=None 表示文件不存在。"""
        if content is None:
            return ""
        return hashlib.sha256(content).hexdigest()

    # ========== 聊天流审批卡（Phase 4）==========

    def _write_approval_card_to_chat(self, req: ApprovalRequest) -> Optional[str]:
        """把审批卡写到聊天流。

        - target='group:{id}'  → 写 GroupMessage (message_type=approval_card)
        - target='user:{id}'   → 写 ChatHistory (tool_name='approval_card')

        Returns:
            写入的消息 ID；None 表示没有可写的目标。
        """
        from models.database import SessionLocal

        card_payload = {
            "type": "approval_card",
            "request_id": req.id,
            "action": req.action,
            "intent": req.intent,
            "agent_hash": req.agent_hash,
            "file_path": req.file_path,
            "checksum": req.checksum_at_request,
            "status": "pending",
            "created_at": req.created_at,
            "expires_at": req.expires_at,
        }

        db = SessionLocal()
        try:
            if req.target.startswith("group:"):
                gid = parse_group_target(req.target)
                if gid is None:
                    logger.warning(
                        f"[ApprovalService] invalid group target: {req.target!r}"
                    )
                    return None
                from models.group import GroupMessage
                msg_id = uuid.uuid4().hex
                msg = GroupMessage(
                    id=msg_id,
                    group_id=gid,
                    sender_type="system",
                    sender_hash=req.agent_hash,
                    content=json.dumps(card_payload, ensure_ascii=False),
                    message_type="approval_card",
                    attachments=None,
                    mentions=[],
                    round=0,
                    created_at=datetime.utcnow(),
                )
                db.add(msg)
                db.commit()
                logger.info(
                    f"[ApprovalService] wrote approval_card GroupMessage "
                    f"msg_id={msg_id} group={gid} request_id={req.id}"
                )
                return msg_id
            elif req.target.startswith("user:"):
                uid = parse_user_target(req.target)
                if uid is None:
                    logger.warning(
                        f"[ApprovalService] invalid user target: {req.target!r}"
                    )
                    return None
                from models.database import ChatHistory
                chat = ChatHistory(
                    user_id=uid,
                    agent_hash=req.agent_hash,
                    role="assistant",  # 系统卡片用 assistant 角色（用户能识别为系统消息）
                    content=json.dumps(card_payload, ensure_ascii=False),
                    tool_name="approval_card",
                    channel="permission",
                    session_id=f"approval_{req.id}",
                    attachments=None,
                    meta={"approval_request_id": req.id},
                    created_at=datetime.utcnow(),
                )
                db.add(chat)
                db.commit()
                logger.info(
                    f"[ApprovalService] wrote approval_card ChatHistory "
                    f"chat_id={chat.id} user={uid} request_id={req.id}"
                )
                return str(chat.id)
            else:
                logger.warning(
                    f"[ApprovalService] unknown target prefix: {req.target!r}"
                )
                return None
        except Exception as e:
            logger.error(
                f"[ApprovalService] failed to write approval card: {e}",
                exc_info=True,
            )
            try:
                db.rollback()
            except Exception:
                pass
            return None
        finally:
            db.close()

    def _notify_agent(self, req: ApprovalRequest, outcome: str) -> None:
        """审批结果通知 Agent —— 走 IRQ（这是 Agent 内部机制）。

        outcome ∈ {granted, denied, conflict, expired}
        """
        try:
            from services.interrupt_controller import (
                InterruptController,
                Interrupt,
                Priority,
            )
            irq_type = permission_irq_type(req.action, outcome)
            InterruptController.instance().dispatch(Interrupt(
                irq_type=irq_type,
                agent_hash=req.agent_hash,
                priority=Priority.MEDIUM,
                payload={
                    "request_id": req.id,
                    "action": req.action,
                    "file_path": req.file_path,
                    "outcome": outcome,
                    "decided_by": req.decided_by,
                    "error": req.error,
                    "channel": "group" if req.target.startswith("group:") else "user",
                    "group_id": parse_group_target(req.target),
                },
            ))
            logger.info(
                f"[ApprovalService] notified agent {req.agent_hash} "
                f"via IRQ {irq_type} for request_id={req.id}"
            )
        except Exception as e:
            logger.warning(f"[ApprovalService] notify_agent failed: {e}")


# ========== 工具函数 ==========

def parse_group_target(target: str) -> Optional[str]:
    """从 'group:{uuid}' 解析出 uuid（group_id）。Q18：群 id 为 UUID 字符串。"""
    if not target or not target.startswith("group:"):
        return None
    gid = target.split(":", 1)[1] if ":" in target else ""
    return gid if gid else None


def parse_user_target(target: str) -> Optional[int]:
    """从 'user:123' 解析出 123（user_id）。"""
    if not target or not target.startswith("user:"):
        return None
    try:
        return int(target.split(":", 1)[1])
    except (ValueError, IndexError):
        return None


def is_group_shared_path(file_path: str) -> bool:
    """判断 VFS 路径是否落在群共享空间。"""
    return bool(file_path) and file_path.startswith("/mnt/group/")


def get_group_shared_scope(file_path: str) -> Optional[str]:
    """从 /mnt/group/{id}/{scope}/... 提取 scope（.share/.ref/.attach）。
    不在三层空间内 → 返回 None。
    """
    if not is_group_shared_path(file_path):
        return None
    parts = file_path.strip("/").split("/")
    # parts = ["mnt", "group", "{id}", "{scope}", ...]
    if len(parts) < 4:
        return None
    return parts[3]


# ========== 模块导出 ==========

__all__ = [
    "permission_irq_type",
    "ApprovalAction",
    "ApprovalStatus",
    "ApprovalRequest",
    "ApprovalService",
    "CONSUMABLE_STATES",
    "TERMINAL_STATES",
    "payload_digest",
    "derive_risk",
    "parse_group_target",
    "parse_user_target",
    "is_group_shared_path",
    "get_group_shared_scope",
]
