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
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Mapping, Optional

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

# ── R7 commit2：dispatch 前的审批门禁（显式开关，**缺省关闭 = 旧行为不变**）──
APPROVAL_GATE_ENV = "FECLAW_APPROVAL_GATE"
APPROVAL_GATE_TOOLS_ENV = "FECLAW_APPROVAL_GATE_TOOLS"
DEFAULT_GATED_TOOLS: tuple = ("file_write", "edit")


def approval_gate_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """审批门禁是否开启。缺省关闭：生产旧路径行为逐字不变。"""
    env = os.environ if environ is None else environ
    raw = (env.get(APPROVAL_GATE_ENV) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def gated_tool_names(environ: Optional[Mapping[str, str]] = None) -> frozenset:
    """需要审批的工具集合（默认 file_write / edit；资源仍须是群 .share 路径）。"""
    env = os.environ if environ is None else environ
    raw = env.get(APPROVAL_GATE_TOOLS_ENV)
    if raw is None or not raw.strip():
        return frozenset(DEFAULT_GATED_TOOLS)
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def approval_target_for_path(path: Optional[str]) -> Optional[str]:
    """从群共享路径推导审批者范围：/mnt/group/{gid}/.share/... → 'group:{gid}'。"""
    if not is_group_shared_path(path or ""):
        return None
    parts = (path or "").strip("/").split("/")
    # parts = ["mnt", "group", "{gid}", ".share", ...]
    if len(parts) < 4 or not parts[2]:
        return None
    return f"group:{parts[2]}"


def _gate_outcome_message(status: str) -> str:
    """把终态映射成给模型/用户看的短句（不回显参数、不暴露内部细节）。"""
    return {
        ApprovalStatus.DENIED.value: "用户拒绝了本次操作，文件未修改。",
        ApprovalStatus.EXPIRED.value: "审批已过期（未获批准），操作未执行。",
        ApprovalStatus.CANCELLED.value: "审批已取消，操作未执行。",
        ApprovalStatus.CONFLICT.value: "审批处于冲突状态（内容已变化或执行失败），不可执行。",
    }.get(status, f"审批状态 {status}，操作未执行。")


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


@dataclass
class DispatchDecision:
    """一次 dispatch 前审批门禁的结论（R7 commit2）。

    ``outcome``：not_required | granted | denied | expired | cancelled | unknown |
    approval_unbound | invocation_unrecorded | gate_error
    """

    allowed: bool
    outcome: str
    message: str = ""
    request_id: Optional[str] = None
    request: Optional[ApprovalRequest] = None


@dataclass(frozen=True)
class _RunWait:
    """R8a：等待审批期间 run 的期望状态（单写者恢复凭据，不落库）。

    ``version`` 是 ``enter_waiting_approval`` 成功后的 run version
    （= 进入前的 expected_version + 1）。恢复/取消都用它做条件 UPDATE，
    保证重复恢复只生效一次。
    """

    run_id: str
    version: int
    owner: str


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
                 cache_ttl: float = 5.0,
                 execution_store: Optional[Any] = None):
        self._session_factory = session_factory
        self._clock = clock or time.time
        self.cache_ttl = max(0.0, float(cache_ttl))
        # R8a：ExecutionStore 由调用方显式注入（Duck-typed；本模块不 import 它，
        # 避免依赖环，也保证缺省 None 时现有执行路径逐字不变 —— 不虚构 waiting）。
        self._execution_store = execution_store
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

    # ---------- ExecutionStore 衔接（R8a：仅显式注入时启用） ----------

    @staticmethod
    def _store_module():
        """按需取 ``services.execution_store``（只用于识别取消优先异常；无硬 import）。"""
        try:
            from services import execution_store as _es
            return _es
        except Exception:  # pragma: no cover - 模块不可用时保持旧路径
            return None

    def _waiting_transition_enabled(self, run_id, run_expected_version,
                                    run_owner) -> bool:
        """是否把 run 真正置 waiting_approval（三者齐备 + 显式注入 store）。

        缺省（未注入 store / 无 run_id / 无期望 version 或 owner）一律返回 False：
        旧路径不写 waiting，也不凭空虚构等待。
        """
        return (
            self._execution_store is not None
            and bool(run_id)
            and run_expected_version is not None
            and bool(run_owner)
        )

    def _resume_run_after_wait(self, waiting: Optional[_RunWait]) -> None:
        """审批决定后把 run 从 waiting_approval 恢复为 running（同一 owner 续期）。"""
        if waiting is None:
            return
        self._execution_store.resume_waiting_approval(
            run_id=waiting.run_id,
            expected_version=waiting.version,
            owner=waiting.owner,
        )

    def _cancel_run_for_wait(self, waiting: Optional[_RunWait], *,
                             reason: str) -> None:
        """run 取消请求：置 cancel_requested（不写终态，cancelled/unknown 由 Runner 结清）。"""
        if waiting is None:
            return
        try:
            self._execution_store.request_cancel_run(
                run_id=waiting.run_id,
                expected_version=waiting.version,
                owner=waiting.owner,
                reason=reason,
            )
        except Exception as exc:  # 取消失败不遮挡审批作废，但要留痕
            logger.warning(
                "[ApprovalService] request_cancel_run failed run=%s: %s",
                waiting.run_id, exc,
            )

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

    def _cas(self, approval_id: str, *, from_states, values: Dict[str, Any],
             require_unconsumed: bool = False) -> bool:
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
            if require_unconsumed:
                stmt = stmt.where(model.consumed_at.is_(None))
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
        run_expected_version: Optional[int] = None,
        run_owner: Optional[str] = None,
    ) -> ApprovalRequest:
        """创建一条审批请求（DB 权威；写失败 fail closed，不回退内存权威）。

        流程：
        1. 写 ApprovalRecord（只存 payload_digest / 最小 metadata）
        2. R8a：显式注入 ExecutionStore 且给出 ``run_expected_version`` /
           ``run_owner`` 时，把 run 从 ``running`` 置 ``waiting_approval``
           （条件 UPDATE + version/lease_owner 校验）；转换失败则作废本次审批并
           向上抛（fail closed，不假装在等）。缺省不改变现有执行路径。
        3. 进程内暂存执行参数（不落库）
        4. **写一条审批卡到聊天流**（不是 IRQ —— IRQ 是 Agent 内部机制，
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

        # R8a：审批已持久化，再把 run 置 waiting_approval。等待期间不产生模型/工具
        # 调用、不占预算预留；恢复由等待方（guard_tool_dispatch）在决定后显式续期。
        if self._waiting_transition_enabled(run_id, run_expected_version, run_owner):
            try:
                self._execution_store.enter_waiting_approval(
                    run_id=run_id,
                    expected_version=int(run_expected_version),
                    owner=str(run_owner),
                )
            except Exception:
                logger.error(
                    "[ApprovalService] create_request run waiting transition FAILED "
                    "(fail closed): run=%s approval=%s",
                    run_id, req.id, exc_info=True,
                )
                try:
                    self.cancel(req.id, reason="run_transition_failed")
                except Exception:  # noqa: BLE001 - 清理失败不掩盖原始错误
                    logger.warning(
                        "[ApprovalService] cleanup approval %s failed", req.id,
                        exc_info=True,
                    )
                raise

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

    # ---------- 一次性消费 / 取消 / 期限（R7 commit2） ----------

    def consume(self, request_id: str) -> ApprovalRequest:
        """把 granted 审批**唯一一次**消费掉（``consumed_at`` 原子 CAS）。

        第二次调用、或状态不是 granted（denied/expired/cancelled/conflict/pending）
        一律失败。这是「approval 不是万能授权」的最后一环：谁先消费谁执行，另一个
        执行者必须失败，不能各写一次。
        """
        req = self._load_required(request_id)
        if req.status != ApprovalStatus.GRANTED.value:
            raise ValueError(
                f"request {request_id} status={req.status}, cannot consume"
            )
        if not self._claim_consumption(request_id):
            raise ValueError(
                f"request {request_id} 已被消费（grant 只能生效一次）"
            )
        self._forget(request_id)
        return self._load_request(request_id) or req

    def expire_pending(self, request_id: str, *,
                       reason: str = "expired") -> Optional[ApprovalRequest]:
        """把仍是 pending 的记录 CAS 成 expired（期限到点 / deadline / 等待超时）。"""
        req = self._load_request(request_id)
        if req is None or req.status != ApprovalStatus.PENDING.value:
            return None
        changed = self._cas(
            request_id,
            from_states=(ApprovalStatus.PENDING.value,),
            values={
                "state": ApprovalStatus.EXPIRED.value,
                "decided_at": _epoch_to_dt(self._now()),
                "reason": str(reason)[:255],
            },
        )
        self._forget(request_id)
        if not changed:
            return None
        current = self._load_request(request_id) or req
        self._notify_agent(current, "expired")
        return current

    def cancel(self, request_id: str, *,
               reason: str = "cancelled") -> Optional[ApprovalRequest]:
        """取消一条未消费的审批（pending 或 granted-unconsumed）。

        - ``granted`` 且**已消费**：不能取消（副作用可能已发生），抛 ValueError，
          由调用方按 unknown 处理，绝不假装撤销。
        - 已 denied/expired/cancelled/conflict：抛 ValueError（终态不可再变）。
        """
        req = self._load_required(request_id)
        if req.status == ApprovalStatus.PENDING.value:
            states = (ApprovalStatus.PENDING.value,)
            require_unconsumed = False
        elif req.status == ApprovalStatus.GRANTED.value:
            states = (ApprovalStatus.GRANTED.value,)
            require_unconsumed = True
        else:
            raise ValueError(
                f"request {request_id} status={req.status}, cannot cancel"
            )
        changed = self._cas(
            request_id,
            from_states=states,
            require_unconsumed=require_unconsumed,
            values={
                "state": ApprovalStatus.CANCELLED.value,
                "decided_at": _epoch_to_dt(self._now()),
                "reason": str(reason)[:255],
            },
        )
        if not changed:
            current = self._load_request(request_id)
            status = getattr(current, "status", "unknown") if current else "unknown"
            raise ValueError(
                f"request {request_id} status={status}, cannot cancel"
            )
        self._forget(request_id)
        current = self._load_request(request_id) or req
        logger.info(
            "[ApprovalService] cancelled id=%s reason=%s", request_id, reason)
        return current

    def cancel_for_run(self, run_id: str, *,
                       reason: str = "run_cancelled") -> List[ApprovalRequest]:
        """run 取消时作废它尚未消费的审批（pending + granted-unconsumed）。

        已消费的 granted 记录不能被撤销（外部副作用可能已发生）；它们不会出现在
        返回值里，调用方应把对应运行标 unknown，而不是宣称已停止。
        """
        if not run_id:
            return []
        model = self._model()
        session = self._factory()()
        try:
            rows = (
                session.query(model)
                .filter(
                    model.run_id == run_id,
                    model.state.in_(
                        (ApprovalStatus.PENDING.value,
                         ApprovalStatus.GRANTED.value)
                    ),
                )
                .all()
            )
            candidates = [self._to_request(r) for r in rows]
        finally:
            session.close()

        cancelled: List[ApprovalRequest] = []
        for req in candidates:
            try:
                updated = self.cancel(req.id, reason=reason)
            except (KeyError, ValueError) as exc:
                logger.info(
                    "[ApprovalService] cancel_for_run skip id=%s: %s", req.id, exc)
                continue
            if updated is not None:
                cancelled.append(updated)
        return cancelled

    # ---------- dispatch 前审批门禁（默认关闭） ----------

    def _record_dispatch_invocation(self, *, run_id: str,
                                    logical_call_id: Optional[str],
                                    tool_name: str,
                                    arguments: Dict[str, Any]) -> Optional[str]:
        """ToolInvocation 必须在审批等待**之前**落库（R5c / R7 交接的拦截位置）。

        返回 invocation_id；同一 (run, logical_call_id, attempt) 已存在时返回 None
        （幂等重放，不重复写）。硬失败向上抛，由门禁 fail closed。
        """
        from services.execution_store import DuplicateInvocation, ExecutionStore

        store = ExecutionStore(self._factory())
        try:
            rec = store.record_invocation(
                run_id=run_id,
                logical_call_id=logical_call_id or f"approval:{uuid.uuid4().hex}",
                attempt=1,
                tool_name=tool_name,
                arguments_hash=payload_digest(arguments),
                status="approval_pending",
            )
            return rec.invocation_id
        except DuplicateInvocation:
            return None

    async def guard_tool_dispatch(
        self,
        *,
        tool_name: str,
        arguments: Optional[Mapping[str, Any]],
        agent_hash: str,
        run_id: Optional[str],
        logical_call_id: Optional[str] = None,
        ledger: Any = None,
        expires_in: Optional[float] = None,
        poll_interval: float = 0.05,
        max_wait: Optional[float] = None,
        run_expected_version: Optional[int] = None,
        run_owner: Optional[str] = None,
    ) -> DispatchDecision:
        """dispatch 前的审批门禁：只在显式开关开启时生效，缺省直接放行（旧行为）。

        只在「被门禁工具 + 群 .share 路径」时要求审批；等待期间**不 reserve 任何
        预算**（R6 交接：恢复执行时按剩余预算重新 reserve），并在每个轮询点检查：

        * ``ledger.check_deadline()`` 到点 → 审批 ``expired``（reason=deadline_exceeded）
        * ``ledger.cancel_requested`` → 审批作废；不可确认停止时 outcome=unknown
        * pending 过期（``expires_at``）→ ``expired``
        * 决定为 ``granted`` → 先 CAS 消费（唯一一次）再放行，重复消费必败

        旧路径（无 ``run_id``）不伪造 ``waiting_approval``：直接 fail closed。

        R8a：只有**显式注入 ExecutionStore** 且调用方给出 ``run_expected_version``
        / ``run_owner`` 时，才把 run 真正置 ``waiting_approval``，并在
        grant/deny/expire/cancel 之后恢复或终止（缺省不改变现有执行路径）。
        ``run_expected_version`` 是进入等待前的 run version（claim 后的版本）。
        """
        if not approval_gate_enabled():
            return DispatchDecision(True, "not_required")
        if tool_name not in gated_tool_names():
            return DispatchDecision(True, "not_required")

        args: Dict[str, Any] = dict(arguments) if isinstance(arguments, Mapping) else {}
        path = str(args.get("path") or "")
        if (not is_group_shared_path(path)
                or get_group_shared_scope(path) != ".share"):
            return DispatchDecision(True, "not_required")

        target = approval_target_for_path(path)
        if not target:
            return DispatchDecision(
                False, "approval_unbound",
                "无法从资源确定审批者范围，操作未执行。",
            )
        if not run_id:
            return DispatchDecision(
                False, "approval_unbound",
                "审批门禁需要持久 run_id；旧路径不得伪造 waiting_approval，"
                "本次操作未执行。",
            )

        try:
            invocation_id = self._record_dispatch_invocation(
                run_id=run_id,
                logical_call_id=logical_call_id,
                tool_name=tool_name,
                arguments=args,
            )
        except Exception as exc:  # 副作用 ledger 写不进去 → 不执行
            logger.error(
                "[ApprovalService] ToolInvocation write failed, gate fail-closed: %s",
                exc,
            )
            return DispatchDecision(
                False, "invocation_unrecorded",
                "无法登记本次工具调用的副作用账本，操作未执行。",
            )

        req = await self.create_request(
            agent_hash=agent_hash,
            action=tool_name,
            target=target,
            intent=f"{tool_name} {path}"[:512],
            arguments=args,
            file_path=path,
            file_cos_key="",
            file_scope=".share",
            checksum_at_request="",
            run_id=run_id,
            invocation_id=invocation_id,
            logical_call_id=logical_call_id,
            tool_name=tool_name,
            expires_in=expires_in,
            run_expected_version=run_expected_version,
            run_owner=run_owner,
        )
        # create_request 成功进入 waiting_approval 后，run version = 进入前 + 1；
        # 这是后续 resume/request_cancel 的条件 UPDATE 凭据（重复恢复只生效一次）。
        waiting: Optional[_RunWait] = None
        if self._waiting_transition_enabled(run_id, run_expected_version, run_owner):
            waiting = _RunWait(
                run_id=str(run_id),
                version=int(run_expected_version) + 1,
                owner=str(run_owner),
            )
        logger.info(
            "[ApprovalService] waiting_approval request=%s run=%s tool=%s",
            req.id, run_id, tool_name,
        )

        started = time.monotonic()
        while True:
            current = self._load_request(req.id)
            if current is None:
                return DispatchDecision(
                    False, "unknown", "审批记录不可读，操作未执行。", req.id)

            if current.status == ApprovalStatus.GRANTED.value:
                es_mod = self._store_module() if waiting is not None else None
                try:
                    self._resume_run_after_wait(waiting)
                except Exception as exc:  # noqa: BLE001 - 恢复失败必须 fail closed
                    if es_mod is not None and isinstance(
                            exc, es_mod.CancelPrecedesResume):
                        # 取消优先：run 已 cancel_requested，不得消费/执行已通过的审批
                        try:
                            self.cancel(req.id, reason="run_cancelled")
                        except ValueError:
                            pass
                        unknown = bool(
                            getattr(ledger, "cancellation_unknown", False))
                        if unknown:
                            return DispatchDecision(
                                False, "unknown",
                                "运行已取消但外部操作是否停止无法确认；本次未执行。",
                                req.id)
                        return DispatchDecision(
                            False, "cancelled",
                            "运行已取消，审批作废，操作未执行。", req.id)
                    logger.error(
                        "[ApprovalService] resume after grant failed run=%s: %s",
                        run_id, exc, exc_info=True,
                    )
                    return DispatchDecision(
                        False, "unknown",
                        "审批已通过但运行状态无法恢复，本次未执行。", req.id)
                try:
                    self.consume(req.id)
                except ValueError as exc:
                    # 另一个执行者（例如既有 grant_and_execute 通道）已经消费过：
                    # 本次绝不重复执行。
                    return DispatchDecision(
                        False, "unknown",
                        f"审批已被其他执行者消费，本次未重复执行: {exc}", req.id)
                return DispatchDecision(True, "granted", "", req.id, current)

            if current.status in (
                ApprovalStatus.DENIED.value,
                ApprovalStatus.EXPIRED.value,
                ApprovalStatus.CANCELLED.value,
                ApprovalStatus.CONFLICT.value,
            ):
                if waiting is not None:
                    try:
                        self._resume_run_after_wait(waiting)
                    except Exception as exc:  # noqa: BLE001 - 决定已定，恢复失败只留痕
                        es_mod = self._store_module()
                        if es_mod is None or not isinstance(
                                exc, es_mod.CancelPrecedesResume):
                            logger.warning(
                                "[ApprovalService] resume after %s failed run=%s: %s",
                                current.status, run_id, exc,
                            )
                return DispatchDecision(
                    False, current.status,
                    _gate_outcome_message(current.status), req.id, current,
                )

            # pending：取消优先于等待恢复与其它等待超时
            if ledger is not None and getattr(ledger, "cancel_requested", False):
                unknown = bool(getattr(ledger, "cancellation_unknown", False))
                self._cancel_run_for_wait(waiting, reason="run_cancelled")
                try:
                    self.cancel(req.id, reason="run_cancelled")
                except ValueError:
                    pass
                if unknown:
                    return DispatchDecision(
                        False, "unknown",
                        "运行已取消但外部操作是否停止无法确认；本次未执行。",
                        req.id)
                return DispatchDecision(
                    False, "cancelled", "运行已取消，审批作废，操作未执行。",
                    req.id)
            # pending：过期检查（服务时钟，测试可注入）；下一轮读到 expired 再恢复 run
            if current.expires_at and current.expires_at < self._now():
                self.expire_pending(req.id, reason="expired")
                continue
            # deadline：审批等待同样受本次 run 的截止时间约束
            if ledger is not None:
                try:
                    ledger.check_deadline()
                except Exception as exc:
                    from services.execution_policy import BudgetExceeded
                    if not isinstance(exc, BudgetExceeded):
                        raise
                    self.expire_pending(req.id, reason="deadline_exceeded")
                    continue
            if max_wait is not None and (time.monotonic() - started) >= max_wait:
                self.expire_pending(req.id, reason="wait_timeout")
                continue
            await asyncio.sleep(max(0.0, float(poll_interval)))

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
    "DispatchDecision",
    "approval_gate_enabled",
    "gated_tool_names",
    "approval_target_for_path",
    "CONSUMABLE_STATES",
    "TERMINAL_STATES",
    "payload_digest",
    "derive_risk",
    "parse_group_target",
    "parse_user_target",
    "is_group_shared_path",
    "get_group_shared_scope",
]
