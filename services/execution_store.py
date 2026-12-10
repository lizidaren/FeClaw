"""R4 持久执行账本服务（ExecutionStore）—— 纯 Python + 现有 SQLAlchemy 会话。

**不接流量**：本服务只由 ``tests/test_execution_store.py`` 与未来 R5 的内部适配调用；
R4 不在任何 router / channel / chat / executor 路径里写 run。旧生产路径一行不改。

设计红线
--------
* **不维护第二套进程内真相**：唯一真相是数据库里的 ``agent_runs`` / ``tool_invocations``
  行。对象方法按需开 ``Session``、条件 UPDATE / 唯一约束交给 DB、commit 后即返回；没有
  进程内 run 状态缓存、没有内存锁。
* **accept_run 不调用模型、不产生任何外部副作用**（规格 §5.3 #3/#6、C3）。它只做
  「鉴权后的 owner/agent/channel → 请求指纹 → 唯一键保留 run → session 绑定 → commit」。
  ``on_committed`` 是**提交后**的调度 seam（R5 在这里接 Runner），本方法内绝不触发。
* **单 claim / 终态单写者**：``claim_run`` / ``finish_run`` 用 ``expected_version`` +
  ``lease_owner`` + ``state`` 的条件 UPDATE（``rowcount`` 作单写者门禁），终态幂等、
  不回退为 running；真 MySQL 行锁/CAS 属 ``-m mysql`` 层，R4 不宣称已验。
* **logical_call_id 来自一次稳定调用**，不拿相同 ``arguments_hash`` 无限去重。
* 所有引用列只存最小授权引用 / hash / 状态码，绝不写消息正文、密钥或无限 kwargs。

状态词汇（规格 C3 / 方案 §5.4）
------------------------------
``accepted``（接受 ACK / 事件；持久化 run 的初始 state 为 ``queued``）、
运行态 ``queued | running | waiting_approval | cancel_requested``、
结果词汇 ``succeeded | failed | cancelled | partial | unknown``。
``history_persisted`` 独立；``unknown`` 不自动重放。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, List, Mapping, Optional, Tuple

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError, OperationalError

from models.agent_execution import AgentRun, ToolInvocation

# ── 状态词汇（与 C3 逐字一致）─────────────────────────────────────────────
ACCEPTED = "accepted"                 # 接受 ACK / 事件；持久 run 的初始 state 是 queued
QUEUED = "queued"
RUNNING = "running"
WAITING_APPROVAL = "waiting_approval"
CANCEL_REQUESTED = "cancel_requested"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
PARTIAL = "partial"
UNKNOWN = "unknown"

RUNNING_STATES = frozenset({QUEUED, RUNNING, WAITING_APPROVAL, CANCEL_REQUESTED})
TERMINAL_OUTCOMES = frozenset({SUCCEEDED, FAILED, CANCELLED, PARTIAL, UNKNOWN})
ALL_STATE_WORDS = frozenset({ACCEPTED} | RUNNING_STATES | TERMINAL_OUTCOMES)

#: ``cancel_requested`` 允许结清的两个终态（规格 C3：取消请求 ≠ 已停止）。
#: 只允许 cancelled（确认已停止）与 unknown（无法确认停止）；**不**允许 succeeded /
#: failed / partial —— 取消请求已写入后不得再宣称成功，也不得用「失败」掩盖取消。
CANCEL_TERMINAL_OUTCOMES = frozenset({CANCELLED, UNKNOWN})


def is_terminal(state: Optional[str]) -> bool:
    """终态判定：终态写者按 outcome 词作为 state，不回退为 running。"""
    return state in TERMINAL_OUTCOMES


def _utcnow() -> datetime:
    return datetime.utcnow()


def _fingerprint(payload: Optional[Mapping[str, Any]]) -> Optional[str]:
    """规范化请求描述符的 sha256 指纹（只存 hash，不存原 payload / 正文 / 密钥）。"""
    if payload is None:
        return None
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _as_text(value: Any, field: str) -> str:
    text = str(value).strip() if value is not None else ""
    if not text:
        raise ExecutionStoreError(f"{field} 不能为空（服务端解析的必填身份/范围）")
    return text


# ── 结果对象（只读快照 / 命令结果；不是第二套进程内真相）────────────────────

@dataclass(frozen=True)
class RunView:
    """一次查询得到的只读 run 快照（避免把 ORM 对象带出 session 生命周期）。"""
    run_id: str
    user_id: str
    agent_hash: str
    channel: str
    session_id: Optional[str]
    parent_run_id: Optional[str]
    client_request_id: Optional[str]
    request_hash: Optional[str]
    state: str
    outcome: Optional[str]
    error_code: Optional[str]
    history_persisted: Optional[bool]
    version: int
    fencing_version: int
    lease_owner: Optional[str]
    lease_until: Optional[datetime]
    usage_unknown: bool
    result_ref: Optional[str]


@dataclass(frozen=True)
class AcceptResult:
    run_id: str
    created: bool                 # True=本次新建；False=命中已有 root request（幂等）
    state: str
    request_hash: Optional[str]
    client_request_id: Optional[str]


@dataclass(frozen=True)
class ClaimResult:
    run_id: str
    state: str
    version: int
    lease_owner: str
    lease_until: datetime
    fencing_version: int


@dataclass(frozen=True)
class FinishResult:
    run_id: str
    state: str
    outcome: str
    version: int
    applied: bool                 # True=本次真正写入终态；False=幂等重放/重复写
    idempotent: bool


@dataclass(frozen=True)
class InvocationRecord:
    invocation_id: str
    run_id: str
    logical_call_id: str
    attempt: int
    tool_name: str
    arguments_hash: Optional[str]


@dataclass(frozen=True)
class TransitionResult:
    """一次 waiting_approval / cancel_requested 状态转移的结果。

    ``applied=True`` 表示本次条件 UPDATE 真正命中了 1 行（单写者证据）；
    ``applied=False`` 只出现在幂等场景（重复取消、或已到终态无需再取消）。

    ``fencing_version`` 只在 lease 过期接管（``reclaim_waiting_approval``）时被
    bump 并在结果里回传；其余转移保持默认 0（不改变既有结果的字段形状）。
    """
    run_id: str
    state: str
    version: int
    lease_owner: Optional[str]
    lease_until: Optional[datetime]
    applied: bool = True
    fencing_version: int = 0


@dataclass(frozen=True)
class ReclaimReport:
    """一次 running 孤儿回收扫描的结果（不是第二套进程内真相）。

    ``run_ids`` 是本次真正写成 ``unknown`` 终态（条件 UPDATE 命中 1 行）的 run；
    ``contended`` 是扫描到但条件 UPDATE 未命中的行数（被并发改过 / 已被别人回收）。
    两个字段都只是**本次扫描**的观察值，随时可从库里的行重建。
    """
    run_ids: Tuple[str, ...] = ()
    contended: int = 0


# ── 稳定异常（机器可读 reason，R5 路由可映射 409/409/…）────────────────────

class ExecutionStoreError(Exception):
    """ExecutionStore 基础异常。"""


class RequestConflict(ExecutionStoreError):
    """相同 client_request_id、不同 request_hash（C4：同 ID 异 payload → 409）。"""


class RunNotFound(ExecutionStoreError):
    """run_id 不存在。"""


class StaleVersion(ExecutionStoreError):
    """expected_version 与当前 version 不符（CAS 拒绝）。"""


class InvalidTransition(ExecutionStoreError):
    """state 不满足该操作的前置条件（如绕过 claim 直接写终态、终态回退）。"""


class LeaseInvalid(ExecutionStoreError):
    """owner / lease 与当前持有者不符。"""


class TerminalAlreadySet(ExecutionStoreError):
    """已处于终态且本次请求给出了不同的终态结果（拒绝覆盖）。"""


class DuplicateInvocation(ExecutionStoreError):
    """(run_id, logical_call_id, attempt) 已存在（稳定调用重复登记）。"""


class CancelPrecedesResume(InvalidTransition):
    """run 已处于 ``cancel_requested``：取消优先于 waiting 恢复，不得回到 running。"""


def _to_view(run: AgentRun) -> RunView:
    return RunView(
        run_id=run.run_id,
        user_id=run.user_id,
        agent_hash=run.agent_hash,
        channel=run.channel,
        session_id=run.session_id,
        parent_run_id=run.parent_run_id,
        client_request_id=run.client_request_id,
        request_hash=run.request_hash,
        state=run.state,
        outcome=run.outcome,
        error_code=run.error_code,
        history_persisted=run.history_persisted,
        version=run.version,
        fencing_version=run.fencing_version,
        lease_owner=run.lease_owner,
        lease_until=run.lease_until,
        usage_unknown=bool(run.usage_unknown),
        result_ref=run.result_ref,
    )


class ExecutionStore:
    """持久执行账本。构造时注入一个 ``session_factory`` 可调用对象（返回新 Session）。

    每个方法自开/自关会话、按需 commit；不缓存 run、不持有跨调用状态。生产接线在 R5。
    """

    def __init__(self, session_factory: Callable[[], Any]):
        if not callable(session_factory):
            raise ExecutionStoreError("session_factory 必须是可调用的 Session 工厂")
        self._session_factory = session_factory

    # ── ① 接受（原子事务；不调用模型、不产生外部副作用）────────────────────

    def accept_run(
        self,
        *,
        user_id: Any,
        agent_hash: Any,
        channel: str,
        client_request_id: Optional[str] = None,
        request_payload: Optional[Mapping[str, Any]] = None,
        session_id: Optional[str] = None,
        parent_run_id: Optional[str] = None,
        source_task_id: Optional[str] = None,
        source_message_ref: Optional[str] = None,
        attachment_refs: Optional[Any] = None,
        budget_limit: Optional[Mapping[str, Any]] = None,
        model_gateway: Optional[Any] = None,
        on_committed: Optional[Callable[[AcceptResult], None]] = None,
    ) -> AcceptResult:
        """原子接受事务。

        顺序：鉴权后的 owner/agent/channel → 请求指纹 → 唯一键保留 run → session 绑定
        → commit。**本方法内绝不调用模型、不下载/OCR、不写积分、不产生任何外部副作用**；
        ``on_committed`` 只在 commit 成功后、仅对新建的 run 调用一次（R5 的调度 seam）。

        ``model_gateway`` 只是让「接受事务内零模型调用」这条边界可被测试直接断言而
        注入的 seam：ExecutionStore **从不**调用它（R5 的 Runner 接在 ``on_committed``
        里，即 commit 之后）。它不参与事务、不产生任何副作用。
        重复 root request（相同 ``(user_id, agent_hash, channel, client_request_id)``）：
        同 payload 返回已有 run（``created=False``，不重复执行）；异 payload 抛
        :class:`RequestConflict`（流前 409 的领域信号）。client_request_id 为 None 的内部
        run 不做去重（MySQL/SQLite 唯一键 NULL 规则），明确无自动重试去重保障。
        """
        user_id = _as_text(user_id, "user_id")
        agent_hash = _as_text(agent_hash, "agent_hash")
        channel = _as_text(channel, "channel")
        request_hash = _fingerprint(request_payload)
        new_run_id = str(uuid.uuid4())
        now = _utcnow()

        session = self._session_factory()
        try:
            run = AgentRun(
                run_id=new_run_id,
                user_id=user_id,
                agent_hash=agent_hash,
                channel=channel,
                session_id=session_id,
                parent_run_id=parent_run_id,
                source_task_id=source_task_id,
                client_request_id=client_request_id,
                request_hash=request_hash,
                source_message_ref=source_message_ref,
                attachment_refs=attachment_refs,
                state=QUEUED,
                outcome=None,
                error_code=None,
                history_persisted=None,
                created_at=now,
                accepted_at=now,
                started_at=None,
                finished_at=None,
                lease_owner=None,
                lease_until=None,
                fencing_version=0,
                version=1,
                budget_limit=dict(budget_limit) if budget_limit is not None else None,
                budget_reserved=None,
                budget_used=None,
                usage_unknown=False,
                result_ref=None,
            )
            session.add(run)
            try:
                session.commit()
            except IntegrityError:
                # 唯一键冲突（root request 已被并发/先前的 accept 占用）→ 回读幂等结果
                session.rollback()
                existing = self._find_existing(
                    session, user_id, agent_hash, channel, client_request_id
                )
                if existing is None:
                    raise  # 不是 root request 去重冲突，交给上层
                return self._duplicate_result(existing, request_hash)
            except OperationalError:
                # SQLite 写锁竞争：回读；若赢家已提交则按幂等命中处理，否则原样抛出
                session.rollback()
                existing = self._find_existing(
                    session, user_id, agent_hash, channel, client_request_id
                )
                if existing is None:
                    raise
                return self._duplicate_result(existing, request_hash)

            result = AcceptResult(
                run_id=new_run_id, created=True, state=QUEUED,
                request_hash=request_hash, client_request_id=client_request_id,
            )
            # 唯一允许「安排执行」的位置：commit 之后；事务内没有任何模型/副作用调用。
            if on_committed is not None:
                on_committed(result)
            return result
        finally:
            session.close()

    @staticmethod
    def _find_existing(session, user_id, agent_hash, channel, client_request_id):
        if client_request_id is None:
            return None  # NULL ID 的内部 run 不去重
        return (
            session.query(AgentRun)
            .filter(
                AgentRun.user_id == user_id,
                AgentRun.agent_hash == agent_hash,
                AgentRun.channel == channel,
                AgentRun.client_request_id == client_request_id,
            )
            .one_or_none()
        )

    @staticmethod
    def _duplicate_result(existing: AgentRun, request_hash: Optional[str]) -> AcceptResult:
        if existing.request_hash != request_hash:
            raise RequestConflict(
                f"client_request_id 命中已有 run，但 request_hash 不同（同 ID 异 payload）："
                f"run_id={existing.run_id}"
            )
        return AcceptResult(
            run_id=existing.run_id, created=False, state=existing.state,
            request_hash=existing.request_hash,
            client_request_id=existing.client_request_id,
        )

    # ── ② 单 claim（queued → running）─────────────────────────────────────

    def claim_run(
        self,
        *,
        run_id: str,
        expected_version: int,
        owner: str,
        lease_seconds: float = 60.0,
        fencing_version: int = 1,
    ) -> ClaimResult:
        """queued→running 的单 claim：expected_version + state=queued 条件 UPDATE。

        只有命中 1 行的写者成功；其余（已被别的 worker 抢先 / stale version / 终态）
        一律拒绝，绝不把终态回退为 running。owner 写入 lease_owner，供 ``finish_run``
        校验「终态只能由持有有效 lease 的写者写」。
        """
        owner = _as_text(owner, "owner")
        now = _utcnow()
        lease_until = now + timedelta(seconds=float(lease_seconds))

        session = self._session_factory()
        try:
            try:
                res = session.execute(
                    update(AgentRun)
                    .where(
                        AgentRun.run_id == run_id,
                        AgentRun.state == QUEUED,
                        AgentRun.version == expected_version,
                    )
                    .values(
                        state=RUNNING,
                        version=AgentRun.version + 1,
                        lease_owner=owner,
                        lease_until=lease_until,
                        fencing_version=fencing_version,
                        started_at=now,
                    )
                )
                rowcount = res.rowcount
            except OperationalError:
                # SQLite/WAL 写锁竞争：当作「未命中」处理，回读当前状态再决定
                session.rollback()
                rowcount = 0
            if rowcount == 1:
                session.commit()
                return ClaimResult(
                    run_id=run_id, state=RUNNING, version=expected_version + 1,
                    lease_owner=owner, lease_until=lease_until,
                    fencing_version=fencing_version,
                )
            session.rollback()
            run = session.query(AgentRun).filter(AgentRun.run_id == run_id).one_or_none()
            if run is None:
                raise RunNotFound(f"run_id 不存在: {run_id}")
            if run.version != expected_version:
                raise StaleVersion(
                    f"claim 被拒：expected_version={expected_version} != 当前 {run.version}"
                )
            raise InvalidTransition(
                f"claim 被拒：需要 state=queued，当前 state={run.state}"
            )
        finally:
            session.close()

    # ── ③ 终态幂等写 ──────────────────────────────────────────────────────

    def finish_run(
        self,
        *,
        run_id: str,
        expected_version: int,
        owner: str,
        outcome: str,
        error_code: Optional[str] = None,
        result_ref: Optional[str] = None,
        history_persisted: Optional[bool] = None,
        usage_unknown: bool = False,
        budget_used: Optional[Mapping[str, Any]] = None,
    ) -> FinishResult:
        """终态幂等写：只有「state=running + version=expected_version + lease_owner=owner」
        的条件 UPDATE 生效一次。两个 worker 各写完成只有一个 applied=True；重复/重放
        （同 outcome）返回 idempotent=True 且不改 version；不同 outcome 或绕过 claim
        （state != running）一律拒绝；终态不回退为 running。
        """
        if outcome not in TERMINAL_OUTCOMES:
            raise ExecutionStoreError(f"非法 outcome: {outcome!r}")
        owner = _as_text(owner, "owner")
        now = _utcnow()

        values: dict = {
            "state": outcome,                 # 终态 state 用 outcome 词，不回退
            "outcome": outcome,
            "error_code": error_code,
            "result_ref": result_ref,
            "usage_unknown": bool(usage_unknown),
            "finished_at": now,
            "version": AgentRun.version + 1,
            "lease_owner": None,
            "lease_until": None,
        }
        if history_persisted is not None:
            values["history_persisted"] = bool(history_persisted)
        if budget_used is not None:
            values["budget_used"] = dict(budget_used)

        session = self._session_factory()
        try:
            try:
                res = session.execute(
                    update(AgentRun)
                    .where(
                        AgentRun.run_id == run_id,
                        AgentRun.state == RUNNING,
                        AgentRun.version == expected_version,
                        AgentRun.lease_owner == owner,
                    )
                    .values(**values)
                )
                rowcount = res.rowcount
            except OperationalError:
                # SQLite/WAL 写锁竞争：当作「未命中」处理，回读当前状态再决定
                session.rollback()
                rowcount = 0
            if rowcount == 1:
                session.commit()
                return FinishResult(
                    run_id=run_id, state=outcome, outcome=outcome,
                    version=expected_version + 1, applied=True, idempotent=False,
                )
            session.rollback()
            run = session.query(AgentRun).filter(AgentRun.run_id == run_id).one_or_none()
            if run is None:
                raise RunNotFound(f"run_id 不存在: {run_id}")

            if is_terminal(run.state):
                if run.outcome == outcome:
                    # 终态幂等重放：不重复写、不回退、不改 version
                    return FinishResult(
                        run_id=run_id, state=run.state, outcome=run.outcome,
                        version=run.version, applied=False, idempotent=True,
                    )
                raise TerminalAlreadySet(
                    f"终态已为 {run.outcome}，拒绝用不同的 {outcome} 覆盖"
                )

            # 未到终态但条件 UPDATE 未命中：stale version / owner 不符 / 未 claim
            if run.version != expected_version:
                raise StaleVersion(
                    f"finish 被拒：expected_version={expected_version} != 当前 {run.version}"
                )
            if run.lease_owner != owner:
                raise LeaseInvalid(
                    f"finish 被拒：lease_owner={run.lease_owner!r} != owner={owner!r}"
                )
            raise InvalidTransition(
                f"finish 被拒：需要 state=running（先 claim），当前 state={run.state}"
            )
        finally:
            session.close()

    # ── ④ by-request 查询（store 方法，不是 HTTP API；scope 严格）────────────

    def get_by_request(
        self,
        *,
        user_id: Any,
        agent_hash: Any,
        channel: str,
        client_request_id: Optional[str],
    ) -> Optional[RunView]:
        """按 ``(user_id, agent_hash, channel, client_request_id)`` 精确查询。

        这是 store 方法（R5 的 runner 用它做幂等检索，不是 HTTP 端点）。四个字段全部
        参与过滤，缺一/不符即返回 None；``client_request_id is None`` 时明确返回
        「不可用/不存在」（无自动重试去重保障，也不做跨 run 猜测）。旧会话没有 run
        时返回 None，不伪造。
        """
        if client_request_id is None:
            return None
        session = self._session_factory()
        try:
            run = (
                session.query(AgentRun)
                .filter(
                    AgentRun.user_id == str(user_id),
                    AgentRun.agent_hash == str(agent_hash),
                    AgentRun.channel == str(channel),
                    AgentRun.client_request_id == client_request_id,
                )
                .one_or_none()
            )
            return _to_view(run) if run is not None else None
        finally:
            session.close()

    # ── ⑤ 记录一次工具调用（副作用 ledger，最小 metadata）────────────────────

    def record_invocation(
        self,
        *,
        run_id: str,
        logical_call_id: str,
        attempt: int,
        tool_name: str,
        arguments_hash: Optional[str] = None,
        effects: Optional[Any] = None,
        resource_ref: Optional[str] = None,
        status: str = "recorded",
        effect_state: Optional[str] = None,
        result_ref: Optional[str] = None,
        error_code: Optional[str] = None,
        provider_request_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> InvocationRecord:
        """登记一次稳定工具调用。unique ``(run_id, logical_call_id, attempt)``。

        不按 arguments_hash 去重（用户可能合法重复读写）；敏感内容只存最小 metadata
        （hash / 引用 / 状态码），绝不写原始参数、输出或消息正文。重复三元组抛
        :class:`DuplicateInvocation`。
        """
        invocation_id = str(uuid.uuid4())
        session = self._session_factory()
        try:
            inv = ToolInvocation(
                invocation_id=invocation_id,
                run_id=_as_text(run_id, "run_id"),
                logical_call_id=_as_text(logical_call_id, "logical_call_id"),
                attempt=int(attempt),
                tool_name=_as_text(tool_name, "tool_name"),
                arguments_hash=arguments_hash,
                effects=effects,
                resource_ref=resource_ref,
                status=status,
                effect_state=effect_state,
                started_at=None,
                finished_at=None,
                result_ref=result_ref,
                error_code=error_code,
                provider_request_id=provider_request_id,
                idempotency_key=idempotency_key,
                created_at=_utcnow(),
            )
            session.add(inv)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                raise DuplicateInvocation(
                    f"(run_id, logical_call_id, attempt) 已存在: "
                    f"({run_id}, {logical_call_id}, {attempt})"
                )
            return InvocationRecord(
                invocation_id=invocation_id,
                run_id=run_id,
                logical_call_id=logical_call_id,
                attempt=int(attempt),
                tool_name=tool_name,
                arguments_hash=arguments_hash,
            )
        finally:
            session.close()


    # ── ⑥ waiting_approval 状态转移（R8a；不改既有方法语义）─────────────────
    #
    # 语义（规格 C3 / §5.4 / T08）：
    # * 只有已 claim 的 ``running`` run 能进入 ``waiting_approval``；进入后**不持有**
    #   DB lease（``lease_until=NULL``），因此等待人审批期间不占长事务/行锁，也不会
    #   因为等待超过 lease 而被“自动失败”。``lease_owner`` 保留为单写者身份。
    # * 恢复是同一 owner 的**显式续期**：``state=waiting_approval + version + owner``
    #   条件 UPDATE，写回 ``running``、version+1、``lease_until = now + lease_seconds``。
    #   R8a 不提供「换 owner 重新 claim waiting run」的路径：那需要 Runner/lease 接管
    #   语义（R8b 交接），此处明确不伪造。
    # * ``cancel_requested`` **优先**于 waiting 恢复：一旦 run 进入 cancel_requested，
    #   ``resume_waiting_approval`` 抛 :class:`CancelPrecedesResume`，绝不回到 running。
    # * 终态不可回到 waiting / running：条件 UPDATE 的 ``state=running`` / ``waiting_approval``
    #   前置与终态判定共同保证；版本号只增不减（每次成功转移 +1）。

    def enter_waiting_approval(
        self,
        *,
        run_id: str,
        expected_version: int,
        owner: str,
    ) -> TransitionResult:
        """``running → waiting_approval`` 的条件 UPDATE（version/lease_owner 校验）。

        进入等待即释放 DB lease（``lease_until=NULL``），``lease_owner`` 保留为
        后续恢复的单写者身份。重复进入 / 终态 / 已取消一律拒绝，绝不回退。
        """
        owner = _as_text(owner, "owner")
        session = self._session_factory()
        try:
            try:
                res = session.execute(
                    update(AgentRun)
                    .where(
                        AgentRun.run_id == run_id,
                        AgentRun.state == RUNNING,
                        AgentRun.version == expected_version,
                        AgentRun.lease_owner == owner,
                    )
                    .values(
                        state=WAITING_APPROVAL,
                        version=AgentRun.version + 1,
                        lease_until=None,
                    )
                )
                rowcount = res.rowcount
            except OperationalError:
                # SQLite/WAL 写锁竞争：按「未命中」处理，回读当前状态再判定
                session.rollback()
                rowcount = 0
            if rowcount == 1:
                session.commit()
                return TransitionResult(
                    run_id=run_id, state=WAITING_APPROVAL,
                    version=expected_version + 1, lease_owner=owner,
                    lease_until=None, applied=True,
                )
            session.rollback()
            run = session.query(AgentRun).filter(AgentRun.run_id == run_id).one_or_none()
            if run is None:
                raise RunNotFound(f"run_id 不存在: {run_id}")
            if is_terminal(run.state):
                raise InvalidTransition(
                    f"waiting 被拒：run 已是终态 {run.state}，终态不可回到 waiting_approval"
                )
            if run.state == CANCEL_REQUESTED:
                raise InvalidTransition(
                    "waiting 被拒：run 已是 cancel_requested，取消优先于 waiting"
                )
            if run.state == QUEUED:
                raise InvalidTransition(
                    "waiting 被拒：需要 state=running（先 claim），当前 state=queued"
                )
            if run.version != expected_version:
                raise StaleVersion(
                    f"waiting 被拒：expected_version={expected_version} != 当前 {run.version}"
                )
            if run.lease_owner != owner:
                raise LeaseInvalid(
                    f"waiting 被拒：lease_owner={run.lease_owner!r} != owner={owner!r}"
                )
            raise InvalidTransition(
                f"waiting 被拒：需要 state=running（先 claim），当前 state={run.state}"
            )
        finally:
            session.close()

    def resume_waiting_approval(
        self,
        *,
        run_id: str,
        expected_version: int,
        owner: str,
        lease_seconds: float = 60.0,
    ) -> TransitionResult:
        """``waiting_approval → running`` 的条件 UPDATE（同一 owner 显式续期）。

        恢复成功后 version 继续 +1（单调，不回退），并把 lease 续到
        ``now + lease_seconds``。重复恢复（同一 expected_version）只会成功一次：
        第二次因 version 已前进而抛 :class:`StaleVersion`，不会二次改版本。
        取消优先：run 已 cancel_requested 时抛 :class:`CancelPrecedesResume`；
        终态抛 :class:`InvalidTransition`（终态不可回到 running）。
        """
        owner = _as_text(owner, "owner")
        now = _utcnow()
        lease_until = now + timedelta(seconds=float(lease_seconds))
        session = self._session_factory()
        try:
            try:
                res = session.execute(
                    update(AgentRun)
                    .where(
                        AgentRun.run_id == run_id,
                        AgentRun.state == WAITING_APPROVAL,
                        AgentRun.version == expected_version,
                        AgentRun.lease_owner == owner,
                    )
                    .values(
                        state=RUNNING,
                        version=AgentRun.version + 1,
                        lease_until=lease_until,
                    )
                )
                rowcount = res.rowcount
            except OperationalError:
                session.rollback()
                rowcount = 0
            if rowcount == 1:
                session.commit()
                return TransitionResult(
                    run_id=run_id, state=RUNNING,
                    version=expected_version + 1, lease_owner=owner,
                    lease_until=lease_until, applied=True,
                )
            session.rollback()
            run = session.query(AgentRun).filter(AgentRun.run_id == run_id).one_or_none()
            if run is None:
                raise RunNotFound(f"run_id 不存在: {run_id}")
            # 取消优先：先判取消，再判 version/终态（取消可能同时改了 version）
            if run.state == CANCEL_REQUESTED:
                raise CancelPrecedesResume(
                    "恢复被拒：run 已是 cancel_requested，取消优先于 waiting 恢复"
                )
            if is_terminal(run.state):
                raise InvalidTransition(
                    f"恢复被拒：run 已是终态 {run.state}，终态不可回到 running"
                )
            if run.version != expected_version:
                raise StaleVersion(
                    f"恢复被拒：expected_version={expected_version} != 当前 {run.version}"
                )
            if run.lease_owner != owner:
                raise LeaseInvalid(
                    f"恢复被拒：lease_owner={run.lease_owner!r} != owner={owner!r}"
                )
            raise InvalidTransition(
                f"恢复被拒：需要 state=waiting_approval，当前 state={run.state}"
            )
        finally:
            session.close()

    def request_cancel_run(
        self,
        *,
        run_id: str,
        expected_version: Optional[int] = None,
        owner: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> TransitionResult:
        """把未终结的 run（queued/running/waiting_approval）置 ``cancel_requested``。

        取消请求**不等于**执行已停止（规格 C3）：这里只记录请求，不写终态；最终
        “cancelled vs unknown”由持有 lease 的 Runner 结清（R8b 交接）。重复取消幂等
        （``applied=False``、不再改 version）；已到终态同样返回 ``applied=False``，
        不把终态改回 cancel_requested。
        """
        conds = [
            AgentRun.run_id == run_id,
            AgentRun.state.in_((QUEUED, RUNNING, WAITING_APPROVAL)),
        ]
        if expected_version is not None:
            conds.append(AgentRun.version == expected_version)
        if owner is not None:
            conds.append(AgentRun.lease_owner == owner)
        session = self._session_factory()
        try:
            try:
                res = session.execute(
                    update(AgentRun).where(*conds).values(
                        state=CANCEL_REQUESTED,
                        version=AgentRun.version + 1,
                        lease_until=None,
                    )
                )
                rowcount = res.rowcount
            except OperationalError:
                session.rollback()
                rowcount = 0
            if rowcount == 1:
                session.commit()
                run = (
                    session.query(AgentRun)
                    .filter(AgentRun.run_id == run_id)
                    .one_or_none()
                )
                if run is None:  # 刚提交的行读不到 = 存储不一致，不返回伪造版本
                    raise RunNotFound(
                        f"run_id 在 cancel_requested 提交后不可读: {run_id}"
                    )
                return TransitionResult(
                    run_id=run_id, state=CANCEL_REQUESTED,
                    version=run.version,
                    lease_owner=run.lease_owner,
                    lease_until=run.lease_until,
                    applied=True,
                )
            session.rollback()
            run = session.query(AgentRun).filter(AgentRun.run_id == run_id).one_or_none()
            if run is None:
                raise RunNotFound(f"run_id 不存在: {run_id}")
            if run.state == CANCEL_REQUESTED:
                return TransitionResult(
                    run_id=run_id, state=CANCEL_REQUESTED, version=run.version,
                    lease_owner=run.lease_owner, lease_until=run.lease_until,
                    applied=False,
                )
            if is_terminal(run.state):
                # 已终态：不需要再取消，也不把终态改回 cancel_requested
                return TransitionResult(
                    run_id=run_id, state=run.state, version=run.version,
                    lease_owner=run.lease_owner, lease_until=run.lease_until,
                    applied=False,
                )
            if expected_version is not None and run.version != expected_version:
                raise StaleVersion(
                    f"取消被拒：expected_version={expected_version} != 当前 {run.version}"
                )
            if owner is not None and run.lease_owner != owner:
                raise LeaseInvalid(
                    f"取消被拒：lease_owner={run.lease_owner!r} != owner={owner!r}"
                )
            raise InvalidTransition(
                f"取消被拒：当前 state={run.state} 不可取消（reason={reason!r}）"
            )
        finally:
            session.close()


    # ── ⑦ cancel_requested 的显式终态（R8b commit1）──────────────────────────
    #
    # 为什么必须单独一个方法、而不放宽 ``finish_run``：
    # * ``finish_run`` 的前置是 ``state=running + lease_owner=owner``；取消请求写入后
    #   state 已是 ``cancel_requested`` 且 ``lease_until`` 被清空（不再有「有效
    #   lease 的持有者」），继续用 finish_run 就得放宽它的 owner/state 条件 —— 那会
    #   动到 R4/R5c/R8a 的既有断言与单写者语义。
    # * 取消的终态词汇只有 ``cancelled`` / ``unknown``（规格 C3）：确认已停止 ⇒
    #   cancelled；无法确认停止 ⇒ unknown（``unknown`` 不自动重放）。绝不宣称
    #   succeeded / failed / partial。
    # * 结清仍走**条件 UPDATE**（state + expected_version + 无有效 lease / 同 owner）
    #   并继续让 version 单调 +1；重复结清（同 outcome）幂等返回，不改 version。
    # * 取消请求释放了 lease（``lease_until=NULL``），因此**崩溃重启后的新进程**也能
    #   结清这条 run（这正是 R5c 交接里「停在 cancel_requested」的欠账）；若行上仍有
    #   一个未过期的 lease，则必须是该 lease 的 owner 才能结清。

    def finish_cancel_run(
        self,
        *,
        run_id: str,
        outcome: str,
        owner: str,
        expected_version: int,
        error_code: Optional[str] = None,
        history_persisted: Optional[bool] = None,
        usage_unknown: bool = False,
        budget_used: Optional[Mapping[str, Any]] = None,
    ) -> FinishResult:
        """``cancel_requested → cancelled | unknown`` 的显式终态写者。

        只有 ``state=cancel_requested`` 且 ``version=expected_version`` 的条件 UPDATE
        生效一次；同 outcome 的重复结清幂等（``applied=False, idempotent=True``），
        不同 outcome 抛 :class:`TerminalAlreadySet`。非 ``cancel_requested``
        （queued / running / 已终态）一律拒绝，绝不把运行中的 run 直接“结清成取消”。

        ``owner`` 是发起结清的 worker/调用方身份：取消请求清空 ``lease_until`` 后
        没有“有效 lease 持有者”，因此（a）行上无有效 lease ⇒ 任一持有正确
        ``expected_version`` 的调用方可结清（支持崩溃重启后收尾）；（b）行上仍有
        未过期 lease ⇒ 必须是该 lease 的 owner。
        """
        if outcome not in CANCEL_TERMINAL_OUTCOMES:
            raise ExecutionStoreError(
                f"finish_cancel_run 只接受 cancelled/unknown，收到 {outcome!r}"
                "（取消请求已写入后不得宣称成功/失败）"
            )
        owner = _as_text(owner, "owner")
        now = _utcnow()

        values: dict = {
            "state": outcome,
            "outcome": outcome,
            "error_code": error_code,
            "usage_unknown": bool(usage_unknown),
            "finished_at": now,
            "version": AgentRun.version + 1,
            # 终态释放 lease 身份（与 finish_run 一致）
            "lease_owner": None,
            "lease_until": None,
        }
        if history_persisted is not None:
            values["history_persisted"] = bool(history_persisted)
        if budget_used is not None:
            values["budget_used"] = dict(budget_used)

        session = self._session_factory()
        try:
            try:
                res = session.execute(
                    update(AgentRun)
                    .where(
                        AgentRun.run_id == run_id,
                        AgentRun.state == CANCEL_REQUESTED,
                        AgentRun.version == expected_version,
                        # 无有效 lease ⇒ 任何正确版本的调用方都可收尾（崩溃重启场景）；
                        # 仍有 lease_until 时要求是同一 owner（不抢活着的写者）。
                        or_(
                            AgentRun.lease_until.is_(None),
                            AgentRun.lease_owner == owner,
                        ),
                    )
                    .values(**values)
                )
                rowcount = res.rowcount
            except OperationalError:
                # SQLite/WAL 写锁竞争：按「未命中」处理，回读当前状态再判定
                session.rollback()
                rowcount = 0
            if rowcount == 1:
                session.commit()
                return FinishResult(
                    run_id=run_id, state=outcome, outcome=outcome,
                    version=expected_version + 1, applied=True, idempotent=False,
                )
            session.rollback()
            run = session.query(AgentRun).filter(AgentRun.run_id == run_id).one_or_none()
            if run is None:
                raise RunNotFound(f"run_id 不存在: {run_id}")

            if is_terminal(run.state):
                if run.outcome == outcome:
                    # 终态幂等重放：不重复写、不改 version、不回退
                    return FinishResult(
                        run_id=run_id, state=run.state, outcome=run.outcome,
                        version=run.version, applied=False, idempotent=True,
                    )
                raise TerminalAlreadySet(
                    f"终态已为 {run.outcome}，拒绝用 {outcome} 覆盖取消结清"
                )

            if run.state != CANCEL_REQUESTED:
                raise InvalidTransition(
                    "finish_cancel 被拒：需要 state=cancel_requested（先 "
                    f"request_cancel_run），当前 state={run.state}"
                )
            if run.version != expected_version:
                raise StaleVersion(
                    "finish_cancel 被拒："
                    f"expected_version={expected_version} != 当前 {run.version}"
                )
            raise LeaseInvalid(
                "finish_cancel 被拒：run 上仍有未过期 lease，"
                f"lease_owner={run.lease_owner!r} != owner={owner!r}"
            )
        finally:
            session.close()

    def reclaim_waiting_approval(
        self,
        *,
        run_id: str,
        lease_expired_before: datetime,
        new_owner: str,
        lease_seconds: float = 60.0,
    ) -> TransitionResult:
        """lease 过期后接管 ``waiting_approval`` 的 run（换 owner + bump fencing）。

        语义（R8a 交接第 3 条）：

        * **只在 lease 过期时接管**：``lease_until`` 为空（R8a 进入 waiting 时显式
          释放 lease）或早于 ``lease_expired_before``（调用方给的 cutoff）才允许；
          lease 仍有效 ⇒ :class:`LeaseInvalid`，不换 owner、不改 version。
        * 接管成功：``state → running``、``version + 1``（单调）、``lease_owner =
          new_owner``、显式续期 ``lease_until = now + lease_seconds``、并 **bump
          ``fencing_version``** —— 旧 owner 的后续写入因 fencing/owner 不符而失效。
        * **不放宽 ``resume_waiting_approval`` 的 owner 条件**：本方法不调用也不
          修改 resume；旧 owner 仍只能用 resume 做同 owner 续期，接管后它的 resume
          会被拒（LeaseInvalid 或 StaleVersion）。
        * ``cancel_requested`` 优先：已取消的 run 不得被接管回 running；终态同理。
        """
        if not isinstance(lease_expired_before, datetime):
            raise ExecutionStoreError(
                "reclaim_waiting_approval 需要 lease_expired_before（datetime cutoff）"
            )
        new_owner = _as_text(new_owner, "new_owner")
        now = _utcnow()
        lease_until = now + timedelta(seconds=float(lease_seconds))

        session = self._session_factory()
        try:
            try:
                res = session.execute(
                    update(AgentRun)
                    .where(
                        AgentRun.run_id == run_id,
                        AgentRun.state == WAITING_APPROVAL,
                        or_(
                            AgentRun.lease_until.is_(None),
                            AgentRun.lease_until < lease_expired_before,
                        ),
                    )
                    .values(
                        state=RUNNING,
                        version=AgentRun.version + 1,
                        lease_owner=new_owner,
                        lease_until=lease_until,
                        fencing_version=AgentRun.fencing_version + 1,
                    )
                )
                rowcount = res.rowcount
            except OperationalError:
                # SQLite/WAL 写锁竞争：按「未命中」处理，回读当前状态再判定
                session.rollback()
                rowcount = 0
            if rowcount == 1:
                session.commit()
                run = (
                    session.query(AgentRun)
                    .filter(AgentRun.run_id == run_id)
                    .one_or_none()
                )
                if run is None:  # 刚提交的行读不到 = 存储不一致，不返回伪造版本
                    raise RunNotFound(
                        f"run_id 在 reclaim 提交后不可读: {run_id}"
                    )
                return TransitionResult(
                    run_id=run_id, state=RUNNING,
                    version=int(run.version),
                    lease_owner=new_owner,
                    lease_until=run.lease_until,
                    applied=True,
                    fencing_version=int(run.fencing_version or 0),
                )
            session.rollback()
            run = session.query(AgentRun).filter(AgentRun.run_id == run_id).one_or_none()
            if run is None:
                raise RunNotFound(f"run_id 不存在: {run_id}")
            # 取消优先：已取消的 run 不得被接管回 running
            if run.state == CANCEL_REQUESTED:
                raise CancelPrecedesResume(
                    "接管被拒：run 已是 cancel_requested，取消优先于等待期接管"
                )
            if is_terminal(run.state):
                raise InvalidTransition(
                    f"接管被拒：run 已是终态 {run.state}，终态不可回到 running"
                )
            if run.state != WAITING_APPROVAL:
                raise InvalidTransition(
                    "接管被拒：需要 state=waiting_approval，"
                    f"当前 state={run.state}"
                )
            raise LeaseInvalid(
                "接管被拒：上一个 owner 的 lease 仍有效（未过期），"
                f"lease_owner={run.lease_owner!r} lease_until={run.lease_until!r}"
            )
        finally:
            session.close()


    # ── ⑧ running 孤儿回收 + 心跳续租（R5d；不改既有方法语义）────────────────
    #
    # 为什么必须单开两个方法、而不放宽 claim_run / finish_run：
    # * ``finish_run`` 的前置是 ``state=running + lease_owner=owner``；崩溃进程再也
    #   没有 owner 能写。若放宽它，就变成「谁都能把别人的 running 结清」——单写者
    #   语义当场失效。回收必须是一条**独立、显式、只写 unknown** 的路径。
    # * 回收的终态只能是 ``unknown``（C3：崩溃的 run 无法确认结果，不得伪装
    #   succeeded / failed / partial），且必须写 ``finished_at``、释放 lease；
    #   预算用量无法确认 ⇒ ``usage_unknown=True``（不把未知当 0）。
    # * ``renew_lease`` 只延长 ``lease_until``，**不动 version**：续租不是状态转移。
    #   若推进 version，finish / 审批 resume 的 ``expected_version`` 会被心跳打飞。
    # * 两个方法都不改既有方法的 SQL 与前置条件；旧路径（claim/finish/waiting/
    #   cancel）逐字不变。

    def renew_lease(
        self,
        *,
        run_id: str,
        owner: str,
        lease_seconds: float = 60.0,
    ) -> bool:
        """心跳续租：把 ``running`` 行的 ``lease_until`` 推到 ``now + lease_seconds``。

        只对「``state=running`` 且 ``lease_owner=owner``」的行生效；返回是否命中 1 行。
        **不推进 version**（避免终态 CAS / 审批 resume 的 expected_version 失效），
        也不改 state / outcome。owner 不符、run 已终态、行不存在一律返回 ``False``
        （心跳是持有者的后台行为，不抛异常、不刷错误）。
        """
        owner = _as_text(owner, "owner")
        now = _utcnow()
        lease_until = now + timedelta(seconds=float(lease_seconds))
        session = self._session_factory()
        try:
            try:
                res = session.execute(
                    update(AgentRun)
                    .where(
                        AgentRun.run_id == run_id,
                        AgentRun.state == RUNNING,
                        AgentRun.lease_owner == owner,
                    )
                    .values(lease_until=lease_until)
                )
                rowcount = res.rowcount
            except OperationalError:
                # SQLite/WAL 写锁竞争：本 tick 放弃续租，下一 tick 再来
                session.rollback()
                return False
            if rowcount == 1:
                session.commit()
                return True
            session.rollback()
            return False
        finally:
            session.close()

    def reclaim_orphaned_runs(
        self,
        *,
        stale_before: datetime,
        exclude_owner: Optional[str] = None,
        owner_is_alive: Optional[Callable[[Optional[str]], Optional[bool]]] = None,
    ) -> ReclaimReport:
        """回收「``state=running`` 但已无有效持有者」的孤儿行（**只写 unknown**）。

        判定（两者满足其一即回收，缺一不猜）：

        * ``lease_until`` 为空 / 早于 ``stale_before``（调用方给的「心跳过期」cutoff）；
        * ``owner_is_alive(lease_owner) is False``（owner 进程已确认不存在，可立即回收，
          不必等 lease 过期 —— 这正是「重启一次全部在途长任务变幽灵」的修复点）。

        ``owner_is_alive`` 返回 ``None`` 表示「无法判定」，按**活着**保守处理。
        ``exclude_owner``（本进程自己的 owner）一律跳过：周期 reaper 绝不回收自己
        正在执行的 run（那是 heartbeat 的职责）。

        回收走**条件 UPDATE**（``run_id + state=running + version + lease_owner``），
        命中 1 行才算回收，避免与 finish / 接管并发时写坏活着的 run。终态固定
        ``state=outcome=unknown``、``finished_at`` 有值、lease 清空、``version``
        单调 +1；``error_code`` 记录判定依据（``orphaned_lease_expired`` /
        ``owner_process_gone``）。**绝不**写 succeeded/failed/partial。
        """
        if not isinstance(stale_before, datetime):
            raise ExecutionStoreError(
                "reclaim_orphaned_runs 需要 stale_before（datetime cutoff）"
            )
        now = _utcnow()

        # 先快照候选（读完即放会话），再逐行条件 UPDATE：不持长事务、不占行锁。
        session = self._session_factory()
        try:
            rows = (
                session.query(AgentRun)
                .filter(AgentRun.state == RUNNING)
                .all()
            )
            candidates = [
                (row.run_id, int(row.version or 0), row.lease_owner, row.lease_until)
                for row in rows
            ]
        finally:
            session.close()

        reclaimed: List[str] = []
        contended = 0
        for run_id, version, lease_owner, lease_until in candidates:
            if exclude_owner is not None and lease_owner == exclude_owner:
                continue
            stale = lease_until is None or lease_until < stale_before
            if stale:
                error_code = "orphaned_lease_expired"
            else:
                alive: Optional[bool] = None
                if owner_is_alive is not None:
                    try:
                        alive = owner_is_alive(lease_owner)
                    except Exception:  # noqa: BLE001 - 判定失败按无法判定处理
                        alive = None
                if alive is not False:
                    continue  # lease 有效且持有者可能还活着：不碰
                error_code = "owner_process_gone"
            if self._reclaim_one(
                run_id=run_id,
                expected_version=version,
                lease_owner=lease_owner,
                error_code=error_code,
                now=now,
            ):
                reclaimed.append(run_id)
            else:
                contended += 1
        return ReclaimReport(run_ids=tuple(reclaimed), contended=contended)

    def reclaim_stalled_run(
        self,
        *,
        run_id: str,
        owner: str,
        error_code: str = "stalled_no_progress",
    ) -> bool:
        """按「执行无进展」回收**仍由本 owner 持有**的 ``running`` 行（S-2）。

        与 ``reclaim_orphaned_runs`` 的判据不同：后者的 ``stale_before`` 只看
        ``lease_until``（心跳），而心跳只能证明**进程活着**，证明不了执行有进展
        —— 进程内卡死（例如等上游 HTTP/2 流槽位）时 lease 会一直新鲜，孤儿回收
        永远不会命中。本方法由进程内 watchdog 在观察到「超过阈值没有任何事件」后
        调用，终态固定 ``unknown`` + ``stalled_no_progress``。

        仍走 ``run_id + state=running + version + lease_owner`` 条件 UPDATE
        （复用 ``_reclaim_one``）：与 finish / 审批 resume / 接管并发时，只命中
        1 行才算回收；owner 不符、已终态、行不存在一律返回 ``False``（不抢）。
        """
        run_id = _as_text(run_id, "run_id")
        owner = _as_text(owner, "owner")
        session = self._session_factory()
        try:
            row = (
                session.query(AgentRun)
                .filter(AgentRun.run_id == run_id)
                .one_or_none()
            )
            if row is None:
                return False
            version = int(row.version or 0)
            state = row.state
            lease_owner = row.lease_owner
        finally:
            session.close()
        if state != RUNNING or lease_owner != owner:
            return False
        return self._reclaim_one(
            run_id=run_id,
            expected_version=version,
            lease_owner=lease_owner,
            error_code=error_code,
            now=_utcnow(),
        )

    def _reclaim_one(
        self,
        *,
        run_id: str,
        expected_version: int,
        lease_owner: Optional[str],
        error_code: str,
        now: datetime,
    ) -> bool:
        """单行回收的条件 UPDATE（命中 1 行才写；未命中不抛错、不改行）。"""
        conds = [
            AgentRun.run_id == run_id,
            AgentRun.state == RUNNING,
            AgentRun.version == expected_version,
        ]
        if lease_owner is None:
            conds.append(AgentRun.lease_owner.is_(None))
        else:
            conds.append(AgentRun.lease_owner == lease_owner)
        session = self._session_factory()
        try:
            try:
                res = session.execute(
                    update(AgentRun)
                    .where(*conds)
                    .values(
                        state=UNKNOWN,
                        outcome=UNKNOWN,
                        error_code=error_code,
                        finished_at=now,
                        version=AgentRun.version + 1,
                        lease_owner=None,
                        lease_until=None,
                        # 崩溃的 run 无法确认是否产生过预算消耗：不把未知当 0。
                        usage_unknown=True,
                    )
                )
                rowcount = res.rowcount
            except OperationalError:
                session.rollback()
                return False
            if rowcount == 1:
                session.commit()
                return True
            session.rollback()
            return False
        finally:
            session.close()


__all__ = [
    "ACCEPTED", "QUEUED", "RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED",
    "SUCCEEDED", "FAILED", "CANCELLED", "PARTIAL", "UNKNOWN",
    "RUNNING_STATES", "TERMINAL_OUTCOMES", "ALL_STATE_WORDS",
    "CANCEL_TERMINAL_OUTCOMES", "is_terminal",
    "RunView", "AcceptResult", "ClaimResult", "FinishResult", "InvocationRecord",
    "TransitionResult", "ReclaimReport",
    "ExecutionStoreError", "RequestConflict", "RunNotFound", "StaleVersion",
    "InvalidTransition", "LeaseInvalid", "TerminalAlreadySet", "DuplicateInvocation",
    "CancelPrecedesResume",
    "ExecutionStore",
]
