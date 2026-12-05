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
from typing import Any, Callable, Mapping, Optional

from sqlalchemy import update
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


__all__ = [
    "ACCEPTED", "QUEUED", "RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED",
    "SUCCEEDED", "FAILED", "CANCELLED", "PARTIAL", "UNKNOWN",
    "RUNNING_STATES", "TERMINAL_OUTCOMES", "ALL_STATE_WORDS", "is_terminal",
    "RunView", "AcceptResult", "ClaimResult", "FinishResult", "InvocationRecord",
    "ExecutionStoreError", "RequestConflict", "RunNotFound", "StaleVersion",
    "InvalidTransition", "LeaseInvalid", "TerminalAlreadySet", "DuplicateInvocation",
    "ExecutionStore",
]
