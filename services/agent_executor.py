"""
Agent 执行层
提供 LLM 交互、工具调用循环、上下文管理等核心执行逻辑
"""

import json
import base64
import time
import logging
import asyncio
import contextlib
import contextvars
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import List, Dict, Optional, Any, AsyncGenerator

from config import settings
from models.database import SessionLocal, AgentProfile
from services.llm_service import (
    LLMConcurrencyLimited,
    LLMRequestTimeout,
    llm_service,
)
from services.smart_router import SmartRouter, RouteDecision
from services.agent_tools_service import AgentToolsService, Step
from services.message_compactor import MessageCompactor
# T03a：工具名归一化（历史别名 → 标准名）。registry 是唯一权威，
# 必须在 blocked_tools 比较与 enabled/disabled 过滤之前调用，否则禁用标准名
# 仍可借旧别名调用（或反过来说，旧配置启用旧名却拿不到 schema）。
from services.tool_registry import normalize_tool_name
from services.knowledge_vocab import build_knowledge_hint

# T04：唯一执行授权入口。调用于 execute_tool 内、任何 special-case/方法查找之前。
from services.execution_policy import (
    AuthorizationDecision,
    BudgetExceeded,
    ExecutionContext,
    ModelUsage,
    authorize_tool,
    bind_budget_ledger,
    budget_error_code,
)

logger = logging.getLogger(__name__)

# P1.1: 上下文压缩阈值从 config.py 读取（原硬编码 110000）
CONTEXT_LIMIT = settings.CONTEXT_LIMIT_TOKENS


# === T05：运行终态与预算（先于幂等）===================================
# 移到模块级以便在目标契约测试中注入；默认值与基线完全一致，正常路径行为不变。
MAX_TOOL_ROUNDS = 25
# 工具循环整体时限（秒）。基线是 120s 硬顶，比 900s 的 run 预算先到：预算内
# 本来能跑完的多步工具任务会在 2 分钟被误判超时（partial/tool_loop_timeout）。
# 现与 RunBudget 的时间预算同层（settings.TOOL_LOOP_TIMEOUT，缺省 900 = 与
# RUN_BUDGET_MAX_SECONDS 对齐），并可用同名环境变量覆盖；真实生效值再与本次
# run 的时间预算/剩余时间取更小者（_resolve_tool_loop_timeout），不会更宽。
TOOL_LOOP_TIMEOUT = float(getattr(settings, "TOOL_LOOP_TIMEOUT", 900.0))
# 累计工具调用防御性上限。远高于任何正常轮次（25 轮 × 常规并行工具数），
# 正常输入不会触发，只在异常循环时给出真实终态；整体超时通常也会先行触发。
# 注意：这是 T05 的「终态守护」，不是 T07 的完整 RunBudget（token/成本/时间
# reserve-before-call / settle-after-call），后者仍留给独立切片。
TOOL_CALL_BUDGET = 1000


@dataclass
class ToolOutcome:
    """T05：工具执行的内部结果类型，保留旧字符串工具返回的适配。

    字段：status/value/error_code/retryable/effect_state/log_ref。
    status ∈ {"ok", "failed", "unknown"}。
    终态判定走此结构化结果，不再仅靠 `result.startswith("Error:")`。
    """
    status: str
    value: Any
    error_code: Optional[str] = None
    retryable: bool = False
    effect_state: str = "none"  # "none" | "applied" | "unknown"
    log_ref: Optional[str] = None

    @classmethod
    def from_legacy(cls, value, *, error_code=None, retryable=None,
                    effect_state="none", log_ref=None) -> "ToolOutcome":
        """把旧返回值（字符串/异常/字典/已是 ToolOutcome）统一适配为 ToolOutcome。

        显式结构化结果优先使用，不靠字符串前缀重新判定；旧 "Error:" 字符串
        仍兼容为 failed，但只是众多判定入口之一，不是「全部状态」的唯一来源。
        """
        if isinstance(value, ToolOutcome):
            return value
        status = "ok"
        code = error_code
        if isinstance(value, BaseException):
            status = "failed"
            code = code or "tool_exception"
            value = str(value)
        elif isinstance(value, dict):
            _s = str(value.get("status", "")).lower()
            if _s in ("failed", "error", "partial"):
                status = "failed"
                code = code or str(value.get("error_code") or "tool_error")
            elif _s == "unknown":
                status = "unknown"
                code = code or str(value.get("error_code") or "tool_unknown")
            value = value.get("value", value)
        elif isinstance(value, str):
            head = value[:80].lstrip()
            low = value.lower()
            # L-1：沙箱并发拒绝的原始文本是 "Error: 沙箱并发已达上限 (5)…"，
            # 但 bash 工具层会把 stderr 包成 "[stderr] …\n[退出码: 1]" —— 前缀
            # 不再是 "Error:"，旧的「只看前 80 字符前缀」会把它判成 ok，
            # 于是工具明明被限流、整轮 run 却记成 succeeded（真机 6/6 全成功）。
            # 文本命中即判限流失败，并给机器可读的 error_code。
            _sandbox_limit = (
                "沙箱并发已达上限" in value
                or "sandbox concurrency limit" in low
            )
            if head.startswith("Error:") or head.startswith("Error："):
                status = "failed"
                if _sandbox_limit:
                    code = code or "sandbox_concurrency_limit"
                elif "超时" in low or "timeout" in low:
                    code = code or "tool_timeout"
                elif ("禁用" in value or "被拒绝" in value
                      or "无法确认执行身份" in value or "denied" in low):
                    code = code or "tool_denied"
                else:
                    code = code or "tool_error"
            elif _sandbox_limit:
                status = "failed"
                code = code or "sandbox_concurrency_limit"
        if retryable is None:
            retryable = status == "failed" and code != "tool_denied"
        return cls(status=status, value=value, error_code=code,
                   retryable=bool(retryable), effect_state=effect_state,
                   log_ref=log_ref)

    def as_metadata(self) -> Dict:
        return {
            "outcome_status": self.status,
            "error_code": self.error_code,
            "retryable": self.retryable,
            "effect_state": self.effect_state,
            "log_ref": self.log_ref,
        }


def _make_terminal_step(outcome: str, error_code: str, content: str,
                        *, retryable: bool = True) -> Step:
    """非成功终止统一用新 step_type="terminal"，metadata 携带显式终态。"""
    return Step(
        step_type="terminal",
        content=content,
        metadata={
            "outcome": outcome,
            "error_code": error_code,
            "retryable": retryable,
            "terminal": True,
            "effect_state": "none",
        },
    )


def _make_error_step(content: str, *, error_code: str,
                     retryable: bool = True) -> Step:
    """模型/状态错误保留旧 step_type="error"，但显式化终态 metadata。"""
    return Step(
        step_type="error",
        content=content,
        metadata={
            "outcome": "failed",
            "error_code": error_code,
            "retryable": retryable,
            "terminal": True,
        },
    )


def _resolve_tool_loop_timeout(ledger=None) -> Optional[float]:
    """工具循环整体时限（秒）：与 run 预算同层，且不超过本次 run 的时间预算。

    * 以模块常量 ``TOOL_LOOP_TIMEOUT`` 为准（缺省 900 = 与
      ``RUN_BUDGET_MAX_SECONDS`` 对齐；环境变量 ``TOOL_LOOP_TIMEOUT`` 可覆盖，
      目标契约测试也可直接 monkeypatch）；
    * 有 RunBudget 账本时，再与账本的时间预算（``budget.max_seconds``）和
      本次 run 剩余时间取更小者，保证工具循环不会比 run 的 deadline 活得更久；
    * 返回 ``None`` 表示不限（仅显式注入 None 时）。
    """
    limit = TOOL_LOOP_TIMEOUT
    if limit is None:
        return None
    try:
        limit = float(limit)
    except (TypeError, ValueError):
        logger.warning(
            "[AgentExecutor] TOOL_LOOP_TIMEOUT 非法(%r)，回落到 run 预算 900s", limit)
        limit = 900.0
    # 显式注入 <=0：保留「立即到点」的测试/熔断语义。
    if limit <= 0:
        return limit
    if ledger is not None:
        try:
            budget_seconds = getattr(getattr(ledger, "budget", None),
                                     "max_seconds", None)
        except Exception:  # noqa: BLE001 - 账本异常不改变工具循环语义
            budget_seconds = None
        try:
            remaining = (
                ledger.seconds_remaining()
                if hasattr(ledger, "seconds_remaining") else None
            )
        except Exception:  # noqa: BLE001
            remaining = None
        for value in (budget_seconds, remaining):
            if value is None:
                continue
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            if value > 0:
                limit = min(limit, value)
    return limit


# === E-1：工具完成态回写（ToolInvocation）==============================
#
# 真机缺陷：``_record_tool_dispatch`` 在 dispatch 前只写一行
# ``status="dispatched"``，``started_at`` / ``finished_at`` / ``effect_state``
# 全为 NULL，且全仓没有任何完成态更新 —— 工具耗时/成败/副作用无法对账，
# 运维看不到「哪个工具慢 / 失败多」。
#
# 这里在工具真正执行完之后（成功/失败/超时/预算中止）回写**同一行**：
# ``started_at`` / ``finished_at`` / ``status`` / ``error_code`` /
# ``effect_state``。``duration_ms`` 由 ``finished_at - started_at`` 精确导出，
# **不新增列**：expand-only 迁移不会给已存在的表补列，加列会让现存部署
# （MySQL 已有 ``tool_invocations``）在回写时 Unknown column 而静默降级。
_TIMEOUT_ERROR_CODES = frozenset(
    {"tool_timeout", "deadline_exceeded", "tool_loop_timeout"}
)
# 完成态回写只是记账：失败必须静默降级，绝不能拖住/打断对话。线程池 + 上限
# 保证同步 DB/网络往返不阻塞事件循环。
INVOCATION_COMPLETION_TIMEOUT_SECONDS = 3.0


def _invocation_completion_fields(outcome: "ToolOutcome"):
    """把 ToolOutcome 映射成 ledger 的 ``(status, error_code, effect_state)``。

    status ∈ ``{"ok", "error", "timeout"}``（模型列宽 24）；成功不写 error_code；
    effect_state 至少落 ``none``/``applied``/``unknown``，避免真机那种整列 NULL
    无法对账的状态。
    """
    effect_state = outcome.effect_state or "none"
    if outcome.status == "ok":
        return "ok", None, effect_state
    code = outcome.error_code
    value = outcome.value if isinstance(outcome.value, str) else ""
    timed_out = (
        code in _TIMEOUT_ERROR_CODES
        or (bool(code) and "timeout" in str(code))
        or "超时" in value
        or "timeout" in value.lower()
    )
    if timed_out:
        return "timeout", code or "tool_timeout", effect_state
    return "error", code or "tool_error", effect_state


def _write_invocation_completion(*, run_id, logical_call_id, attempt, tool_name,
                                 started_at, finished_at, status,
                                 error_code, effect_state) -> bool:
    """把完成态写回 dispatch 时那行 ToolInvocation；找不到行（旧路径）返回 False。"""
    from models import database as _database
    from models.agent_execution import ToolInvocation

    session = _database.SessionLocal()
    try:
        row = (
            session.query(ToolInvocation)
            .filter(
                ToolInvocation.run_id == str(run_id),
                ToolInvocation.logical_call_id == str(logical_call_id),
                ToolInvocation.attempt == int(attempt),
            )
            .one_or_none()
        )
        if row is None:
            return False
        row.started_at = started_at or finished_at
        row.finished_at = finished_at
        row.status = status
        if error_code is not None:
            row.error_code = error_code
        if effect_state is not None:
            row.effect_state = effect_state
        session.commit()
        return True
    finally:
        session.close()


# === Subagent 权限体系 ===

class SubagentPermission(str, Enum):
    """Subagent 权限等级"""
    READONLY = "readonly"   # 默认：搜索/读取/总结
    STANDARD = "standard"   # 可读写文件
    FULL     = "full"       # 可执行命令、递归

SUBAGENT_PERMISSION_SETS = {
    SubagentPermission.READONLY: {
        "blocked": [
            "spawn_subagent", "end_conversation", "create_cron_job",
            "schedule_reminder", "file_write", "file_delete",
            "file_append", "edit", "bash",
        ]
    },
    SubagentPermission.STANDARD: {
        "blocked": [
            "spawn_subagent", "end_conversation", "create_cron_job",
            "schedule_reminder", "bash",
        ]
    },
    SubagentPermission.FULL: {
        "blocked": ["spawn_subagent", "end_conversation"],
    },
}

# 向后兼容：保留旧名作为 READONLY 的别名
SUBAGENT_BLOCKED_TOOLS = SUBAGENT_PERMISSION_SETS[SubagentPermission.READONLY]["blocked"]


class AgentExecutor:
    """Agent 执行器：处理 LLM 对话、工具调用循环、上下文管理"""

    def __init__(self, agent_hash: str, tools: AgentToolsService, blocked_tools: Optional[List[str]] = None,
                 execution_context: Optional[ExecutionContext] = None,
                 context_factory=None):
        """
        Args:
            agent_hash: Agent 的 4 位 hash
            tools: AgentToolsService 实例
            blocked_tools: 禁用的工具名称列表（用于 subagent 安全限制）
            execution_context: T04 执行上下文（不可变身份/权限）。None 时由
                `context_factory` 惰性构造；两者都为 None 时保持旧行为（测试/脚本）
            context_factory: 零参可调用，返回 ExecutionContext；惰性求值，避免
                构造 executor 时提前打 DB
        """
        self.agent_hash = agent_hash
        self.tools = tools
        # T03a：blocked 集合也归一化 —— 这样「禁掉标准名」= 「禁掉旧别名」，
        # 不会因调用方传哪一个名字而绕过。
        self.blocked_tools = {normalize_tool_name(n) for n in (blocked_tools or [])}
        self._execution_context: Optional[ExecutionContext] = execution_context
        self._context_factory = context_factory
        self._user_id = None
        self._agent_profile = None
        self._skip_compact = False  # 防止 pre_compact 递归调用 compact
        self._skip_smart_router = False  # 递归调用时跳过 SR 阶段
        self._typing_callback = None  # Set by caller for typing refresh
        self._cached_persona = None  # soul.md 缓存，减少 VFS I/O

    # T04：执行授权上下文（唯一判定入口是 services.execution_policy.authorize_tool）
    def set_execution_context(self, context: Optional[ExecutionContext]) -> None:
        """由渠道层（ChatService / 群聊 / 子助手）在每次 run 前注入。"""
        self._execution_context = context

    def _authorization_context(self) -> Optional[ExecutionContext]:
        """返回执行上下文；配置了工厂但构造失败时向上抛（调用方 fail closed）。

        只有「既没显式上下文、也没工厂」的纯测试/脚本场景才返回 None（保持旧行为）。
        """
        if self._execution_context is None and self._context_factory is not None:
            self._execution_context = self._context_factory()
        return self._execution_context

    def _budget_ledger(self):
        """T07：取本次运行共享的 RunBudget 账本（没有就返回 None，绝不造免费账本）。

        预算账本来自执行上下文（ChatService → build_context）；上下文构造失败时
        保持旧行为（工具授权仍会在 `execute_tool` 里 fail closed），但不会假装
        “预算已生效”——账本缺失时本方法如实返回 None。
        """
        try:
            context = self._authorization_context()
        except Exception as exc:  # noqa: BLE001 - 授权入口会单独 fail closed
            logger.error(
                "[AgentExecutor] budget context unavailable hash=%s: %s",
                self.agent_hash, exc,
            )
            return None
        if context is None:
            return None
        return getattr(context, "budget_ledger", None)

    @staticmethod
    def _budget_terminal(ledger, dimension: str, *, emitted: bool,
                         detail: str = ""):
        """超预算统一终态：已输出部分内容 → partial，否则 failed。"""
        outcome = "partial" if emitted else "failed"
        code = budget_error_code(dimension)
        message = detail or (
            f"运行预算已耗尽（{dimension}），本次任务未能完成，请简化请求后重试。"
        )
        step = _make_terminal_step(outcome, code, message)
        step.metadata["budget"] = {
            "dimension": dimension,
            "spent": dict(getattr(ledger, "spent", {}) or {}),
            "usage_unknown": bool(getattr(ledger, "usage_unknown", False)),
            "run_id": getattr(ledger, "run_id", None),
        }
        return step

    @staticmethod
    def _tool_loop_terminal(*, elapsed: float, limit: Optional[float],
                            round_num: int, tool_calls: int,
                            emitted: bool) -> Step:
        """工具循环到点终态：如实 partial/failed，已产生内容保留，绝不伪装 succeeded。"""
        produced = bool(emitted or tool_calls)
        step = _make_terminal_step(
            "partial" if produced else "failed",
            "tool_loop_timeout",
            "抱歉，本次运行的工具有效时间已达上限，已保留已产生的部分内容；"
            "请简化请求后重试。",
        )
        step.metadata["tool_loop"] = {
            "elapsed_seconds": round(float(elapsed), 3),
            "limit_seconds": None if limit is None else round(float(limit), 3),
            "round": int(round_num),
            "tool_calls": int(tool_calls),
            "partial_content_retained": produced,
        }
        return step

    async def _approval_gate(self, tool_name: str, arguments, call_id: str,
                             ledger):
        """R7 / T08：dispatch 前的审批门禁（显式 flag，缺省关闭）。

        返回 ``DispatchDecision``；门禁未开启时返回 ``None`` —— 调用方据此保持
        旧行为逐字不变（不建审批记录、不等待、不写 waiting_approval）。

        拦截位置在 ToolInvocation 写入之后、dispatch 之前：门禁自己先把本次调用
        登记进副作用 ledger，再决定是否需要人审批；等待审批**不占**本次运行的
        token/工具次数预留（R6 交接），放行后仍由下面的预算块统一扣费。
        """
        try:
            from services.approval_service import (
                ApprovalService,
                DispatchDecision,
                approval_gate_enabled,
            )
        except Exception:  # pragma: no cover - 模块不可用时保持旧路径
            logger.debug("[AgentExecutor] approval gate unavailable", exc_info=True)
            return None
        if not approval_gate_enabled():
            return None
        # R5c commit3：把 claim 后的 run owner / 当前 version 交给门禁；R8a 只有在
        # 二者齐备且显式注入 ExecutionStore 时才真正写 waiting_approval。
        run_owner = getattr(ledger, "run_owner", None) if ledger is not None else None
        provider = (
            getattr(ledger, "run_version_provider", None)
            if ledger is not None else None
        )
        run_expected_version = (
            getattr(ledger, "run_expected_version", None)
            if ledger is not None else None
        )
        if callable(provider):
            try:
                current = provider()
                if current is not None:
                    run_expected_version = int(current)
            except Exception:  # noqa: BLE001 - 回读失败沿用账本上的版本
                logger.debug(
                    "[AgentExecutor] run version provider failed", exc_info=True,
                )
        try:
            decision = await ApprovalService.instance().guard_tool_dispatch(
                tool_name=tool_name,
                arguments=arguments,
                agent_hash=self.agent_hash,
                run_id=getattr(ledger, "run_id", None),
                logical_call_id=call_id or None,
                ledger=ledger,
                run_expected_version=run_expected_version,
                run_owner=run_owner,
            )
            # 审批等待/恢复会让 run version 前进；更新账本供下一次 dispatch 使用。
            if callable(provider):
                try:
                    current = provider()
                    if current is not None:
                        ledger.run_expected_version = int(current)
                except Exception:  # noqa: BLE001
                    pass
            return decision
        except Exception as exc:  # fail closed：门禁自身出错不得放行副作用
            logger.error(
                "[AgentExecutor] approval gate error (fail closed) hash=%s "
                "tool=%s: %s", self.agent_hash, tool_name, exc, exc_info=True,
            )
            return DispatchDecision(
                False, "gate_error",
                "审批门禁执行失败，本次操作未执行。",
            )

    async def _record_tool_dispatch(self, *, tool_name: str, arguments, call_id: str,
                                    ledger):
        """R5c / T05：Runner 路径在**真正 dispatch 前**写 ToolInvocation。

        * 返回 ``None`` = 可以 dispatch；返回错误文本 = 写入失败，本次不执行
          （fail closed：没有副作用账本的调用不放行）。
        * 旧路径（``ledger.run_id`` 为空）逐字不变，不写第二份账。
        * ``logical_call_id`` 复用 R3b 已贯通的 provider/executor 来源 id；同一
          ``(run, call_id, attempt)`` 已存在时视为幂等重放，不重复写也不阻断。
        """
        # 只有 Runner 显式打开的账本才写 dispatch 副作用账：其它路径即使带 run_id
        # 也保持旧行为（不新增 DB 写），避免把非 Runner 路径变成隐式写者。
        run_id = getattr(ledger, "run_id", None) if ledger is not None else None
        if not run_id or not bool(getattr(ledger, "persist_invocations", False)):
            return None
        try:
            from models import database as _database
            from services.approval_service import payload_digest
            from services.execution_store import DuplicateInvocation, ExecutionStore

            store = ExecutionStore(lambda: _database.SessionLocal())
            try:
                store.record_invocation(
                    run_id=run_id,
                    logical_call_id=call_id or f"tool:{uuid.uuid4().hex}",
                    attempt=1,
                    tool_name=tool_name,
                    arguments_hash=(
                        payload_digest(arguments)
                        if isinstance(arguments, dict) else None
                    ),
                    status="dispatched",
                )
            except DuplicateInvocation:
                return None
        except Exception as exc:  # noqa: BLE001 - 记账失败不得静默放行副作用
            logger.error(
                "[AgentExecutor] ToolInvocation write failed, dispatch blocked "
                "hash=%s tool=%s run=%s: %s",
                self.agent_hash, tool_name, run_id, exc,
            )
            return "Error: 无法登记本次工具调用的副作用账本，本次操作未执行。"
        return None

    async def _finish_tool_invocation(self, *, ledger, logical_call_id: str,
                                      tool_name: str, started_at: datetime,
                                      outcome: "ToolOutcome") -> bool:
        """E-1：工具执行完成后回写同一行 ToolInvocation（不阻塞、失败静默降级）。

        * 只对 Runner 路径（``persist_invocations=True``）写，旧路径零新增 DB 写；
        * 记账失败只告警，不抛、不阻断对话、不改变工具结果语义；
        * 同步 DB 往返丢到线程池并设上限，避免阻塞事件循环。
        """
        run_id = getattr(ledger, "run_id", None) if ledger is not None else None
        if not run_id or not bool(getattr(ledger, "persist_invocations", False)):
            return False
        finished_at = datetime.utcnow()
        status, error_code, effect_state = _invocation_completion_fields(outcome)
        duration_ms = max(0, int((finished_at - started_at).total_seconds() * 1000))
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    _write_invocation_completion,
                    run_id=run_id,
                    logical_call_id=logical_call_id,
                    attempt=1,
                    tool_name=tool_name,
                    started_at=started_at,
                    finished_at=finished_at,
                    status=status,
                    error_code=error_code,
                    effect_state=effect_state,
                ),
                timeout=INVOCATION_COMPLETION_TIMEOUT_SECONDS,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 记账失败不得影响主链路
            logger.warning(
                "[AgentExecutor] ToolInvocation completion write failed "
                "(ignored) hash=%s tool=%s run=%s call=%s: %s",
                self.agent_hash, tool_name, run_id, logical_call_id, exc,
            )
            return False
        logger.info(
            "[AgentExecutor] ToolInvocation completed run=%s call=%s tool=%s "
            "status=%s error_code=%s duration_ms=%s",
            run_id, logical_call_id, tool_name, status, error_code, duration_ms,
        )
        return True

    @staticmethod
    def _denial_message(decision: AuthorizationDecision) -> str:
        """把稳定 reason 映射成给用户看的短句（不回显参数，不暴露内部细节）。"""
        from services.execution_context import denial_message
        return denial_message(decision)

    @property
    def user_id(self) -> str:
        """获取所属用户 ID（懒加载）"""
        if self._user_id is None:
            db = SessionLocal()
            try:
                agent = db.query(AgentProfile).filter(AgentProfile.hash == self.agent_hash).first()
                if agent:
                    self._user_id = str(agent.user_id)
                    self._agent_profile = agent
                else:
                    raise ValueError(f"Agent {self.agent_hash} not found")
            finally:
                db.close()
        return self._user_id

    @property
    def agent_profile(self) -> AgentProfile:
        """获取 AgentProfile（懒加载）"""
        if self._agent_profile is None:
            db = SessionLocal()
            try:
                self._agent_profile = db.query(AgentProfile).filter(AgentProfile.hash == self.agent_hash).first()
                if not self._agent_profile:
                    raise ValueError(f"Agent {self.agent_hash} not found")
            finally:
                db.close()
        return self._agent_profile

    def _refresh_agent_profile(self):
        """从 DB 重新加载 AgentProfile（用于获取最新设置，如 sr_enabled）"""
        db = SessionLocal()
        try:
            profile = db.query(AgentProfile).filter(AgentProfile.hash == self.agent_hash).first()
            if profile:
                self._agent_profile = profile
        finally:
            db.close()
        self._cached_persona = None  # 重置缓存，下次读取 soul.md 时重新加载

    def _read_vfs_file(self, path: str) -> Optional[str]:
        """读取 VFS 文件（压缩为纯文本）"""
        try:
            content = self.tools.vfs.cat(path)
            if content and not content.startswith('Error'):
                return content.strip()
        except Exception as e:
            logger.warning(f"[AgentExecutor] VFS read error for {path}: {e}")
        return None

    def _extract_known_image_paths(self, messages: List[Dict]) -> List[str]:
        """从消息历史中提取所有已知的图片 VFS 路径

        识别模式：
        - 「图片路径: /workspace/images/xxx.png」
        - 图片路径: /workspace/images/xxx.png
        - 已保存到"/workspace/images/xxx.png"
        - 已保存到VFS路径"/workspace/images/xxx.png"
        """
        import re
        paths = []
        seen = set()
        patterns = [
            r'图片路径[：:]\s*(/workspace/images/\S+?\.(?:png|jpg|jpeg|gif|webp|bmp))',
            r'已保存到"?(/workspace/images/\S+?\.(?:png|jpg|jpeg|gif|webp|bmp))"?',
            r'已保存到VFS路径"?(/workspace/images/\S+?\.(?:png|jpg|jpeg|gif|webp|bmp))"?',
        ]
        for msg in reversed(messages):
            content = msg.get("content", "")
            if not isinstance(content, str):
                continue
            for pat in patterns:
                for m in re.finditer(pat, content):
                    p = m.group(1)
                    if p not in seen:
                        seen.add(p)
                        paths.append(p)
        return paths

    def _validate_path_with_hint(
        self, tool_name: str, args: Dict, messages: List[Dict]
    ) -> Optional[str]:
        """校验工具调用中的路径参数，返回提示信息

        如果路径不在已知的图片路径列表中，但存在已知路径，
        返回提示告知模型应使用哪个路径。
        """
        # 只对涉及文件路径的工具进行校验
        path_keys = []
        if tool_name in ("file_read", "file_list", "file_write", "file_append", "file_delete", "edit"):
            path_keys = ["path", "dir"]
        elif tool_name in ("spawn_subagent",):
            path_keys = ["image_path"]

        if not path_keys:
            return None

        known_paths = self._extract_known_image_paths(messages)
        if not known_paths:
            return None

        # 检查工具调用中的路径参数是否在已知列表中
        for key in path_keys:
            arg_path = args.get(key)
            if not arg_path or not isinstance(arg_path, str):
                continue
            if not arg_path.startswith("/workspace"):
                continue
            if arg_path not in known_paths:
                known_list = "\n".join(f"  - {p}" for p in known_paths)
                return (
                    f"\n\n⚠️ 路径校验提示：你使用的路径 \"{arg_path}\" 不在当前会话的已知图片路径中。\n"
                    f"当前会话的图片路径：\n{known_list}\n"
                    f"请使用上述已知路径重新调用工具。不要自己构造或猜测路径。"
                )

        return None

    # ========== 运行时配置读取 ==========

    def _runtime_channel(self) -> Optional[str]:
        """本次运行的渠道（来自服务端 ExecutionContext）；缺失时返回 None。

        渠道决定 ``channels/<channel>/<key>`` 命名空间。上下文构造失败不向对话
        循环抛错：退回「只看 Agent / 全局命名空间」的旧行为。
        """
        try:
            context = self._authorization_context()
        except Exception:  # noqa: BLE001 - 授权入口会 fail closed，这里只读配置
            return None
        channel = getattr(context, "channel", None) if context is not None else None
        if isinstance(channel, str) and channel.strip():
            return channel.strip()
        return None

    def _resolve_deep_thinking(self) -> bool:
        """读取 ``deep_thinking`` 的运行时有效值（C-2）。

        命名空间以**实际写入路径**为准：设置页把 Web / 微信开关写在
        ``channels/<channel>/deep_thinking``（``routers/ui_settings.py::_apply_update``
        与 ``AgentToolsService.set_config(channel=...)`` 同口径），而旧运行时只查
        ``agents/<agent_hash>/deep_thinking``，且用大小写敏感的 ``== 'True'`` ——
        设置页写的是小写 ``true``，于是「保存成功但不生效」。

        现在统一走 ``get_effective_config(channel)``：``channels/<channel>/`` 最后
        应用并覆盖 ``agents/<agent_hash>/`` / ``global/``；布尔解析也由
        ``_parse_config_value`` 统一（大小写不敏感，``true/1/yes`` 为真）。
        读取失败按未开启处理，不阻塞对话。
        """
        try:
            config = self.tools.get_effective_config(self._runtime_channel())
        except Exception as exc:  # noqa: BLE001 - 配置读取失败不应中断对话
            logger.warning(
                "[AgentExecutor] deep_thinking 读取失败 hash=%s: %s",
                self.agent_hash, exc,
            )
            return False
        # 非 mapping 的替身（测试里的 MagicMock 等）不得被当成「已开启」。
        if not isinstance(config, dict):
            return False
        return config.get("deep_thinking") is True

    def _resolve_web_reasoning_effort(self) -> str:
        """Web 渠道的思考强度配置优先级：reasoning_effort > deep_thinking > 全局默认。

        仅在 ``_runtime_channel() == "web"`` 时调用；其他渠道保持原行为。
        """
        config = None
        try:
            config = self.tools.get_effective_config(self._runtime_channel())
        except Exception as exc:  # noqa: BLE001 - 配置读取失败不应中断对话
            logger.warning(
                "[AgentExecutor] web reasoning_effort 读取失败 hash=%s: %s",
                self.agent_hash, exc,
            )
        if isinstance(config, dict):
            sources = getattr(config, "sources", None)
            if not isinstance(sources, dict):
                sources = {}

            def _from_db(key: str) -> bool:
                # 无 sources 元信息（mock dict）时按「值存在」处理；有元信息时只认 db 行。
                if key not in config:
                    return False
                if not sources:
                    return True
                return sources.get(key) == "db"

            raw_effort = config.get("reasoning_effort")
            if _from_db("reasoning_effort") and isinstance(raw_effort, str):
                effort = raw_effort.strip().lower()
                if effort in ("off", "low", "high", "max"):
                    return effort

            if _from_db("deep_thinking"):
                raw_dt = config.get("deep_thinking")
                if isinstance(raw_dt, bool):
                    return "high" if raw_dt else "off"
                parsed = str(raw_dt).strip().lower()
                if parsed in ("true", "1", "yes"):
                    return "high"
                if parsed in ("false", "0", "no", "off"):
                    return "off"

        default = str(getattr(settings, "AGENT_LLM_REASONING_EFFORT", "off") or "off")
        default = default.strip().lower()
        return default if default in ("off", "low", "high", "max") else "off"

    def _resolve_runtime_model(self, explicit_model: Optional[str]) -> str:
        """模型优先级：显式 passed model > agent config.llm_model（web） > MAIN_TEXT_MODEL。

        非 web 渠道不读新的 agent 级 Web 模型配置，保持原有行为。
        """
        if isinstance(explicit_model, str) and explicit_model.strip():
            return explicit_model.strip()
        if self._runtime_channel() == "web":
            try:
                from services.web_model_settings import configured_model_for_agent
                return configured_model_for_agent(self.agent_hash)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[AgentExecutor] llm_model 读取失败 hash=%s: %s",
                    self.agent_hash, exc,
                )
        return settings.MAIN_TEXT_MODEL

    async def chat_with_tools(
        self,
        messages: List[Dict],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
    ) -> AsyncGenerator[Step, None]:
        """带工具调用的对话（流式），使用 function calling，逐token yield

        Args:
            messages: 对话消息列表
            provider: LLM 提供商（默认从最终模型的 registry 解析）
            model: 模型名称（默认：web 读 agent config.llm_model，其余 MAIN_TEXT_MODEL）
            reasoning_effort: 深度思考强度（显式传参优先级最高）
        """
        _t0 = time.time()
        actual_model = self._resolve_runtime_model(model)
        logger.warning(f"[TIMING] chat_with_tools start, agent={self.agent_hash}, model={actual_model}")

        from services.model_registry import resolve as _exec_resolve
        actual_provider = provider or _exec_resolve(actual_model)["provider"]

        explicit_effort = (
            reasoning_effort.strip().lower()
            if isinstance(reasoning_effort, str) and reasoning_effort.strip()
            else None
        )
        if explicit_effort in ("off", "low", "high", "max"):
            # 显式 passed reasoning_effort 优先级最高（不被 deep_thinking 覆盖）。
            actual_reasoning = explicit_effort
        elif self._runtime_channel() == "web":
            actual_reasoning = self._resolve_web_reasoning_effort()
        else:
            actual_reasoning = settings.AGENT_LLM_REASONING_EFFORT
            # C-2：非 web 渠道保持原有 deep_thinking 覆盖行为。
            if self._resolve_deep_thinking():
                actual_reasoning = 'high'
                logger.info(f"[AgentExecutor] deep_thinking=True for {self.agent_hash}")

        # 0. 检查 Agent 状态
        if self.agent_profile.status == "pending":
            yield _make_error_step(
                f"Agent #{self.agent_hash} 尚未初始化，请先通过控制台初始化",
                error_code="agent_pending", retryable=False,
            )
            return
        if self.agent_profile.status == "suspended":
            yield _make_error_step(
                f"Agent #{self.agent_hash} 已被暂停",
                error_code="agent_suspended", retryable=False,
            )
            return

        # T07：本次运行共享的预算账本（由 ChatService 在 run 开始时构造并经
        # ExecutionContext 传入）。没有账本时保持旧行为；有账本时每一次模型调用、
        # 工具调用、child 都记在同一本账上。
        _ledger = self._budget_ledger()
        _emitted_text = False

        # 1. 检查是否需要压缩（跳过内部调用，防止递归）
        total_tokens = self._estimate_tokens(messages)
        if total_tokens > CONTEXT_LIMIT and not self._skip_compact:
            messages = await self._compact_context(messages)

        # 2. SmartRouter 阶段（仅在首次调用且 sr_enabled 时执行）
        decision = RouteDecision()
        last_text = messages[-1]["content"] if messages else ""
        # 知识预检：只用内存词表匹配，不发起向量检索，避免把「正在准备」拖慢 3 秒
        knowledge_hint = build_knowledge_hint(last_text) if isinstance(last_text, str) else None

        # 每次 SR 检查前从 DB 刷新 profile，确保使用最新的 sr_enabled 设置
        self._refresh_agent_profile()
        if not self._skip_smart_router and self.agent_profile.sr_enabled:
            yield Step(step_type="pipeline", content="🤔 SmartRouter 正在分析...")
            # 提取 image_info（由上游注入的图片预识别描述）
            image_info = None
            for msg in reversed(messages):
                c = msg.get("content", "")
                if isinstance(c, str) and "_image_description" in c:
                    image_info = {"has_image": True, "description": c}
                    break

            # 收集人设信息供 SR direct_reply 参考
            _persona_parts = []
            try:
                p = self.agent_profile
                if p.name:
                    _persona_parts.append(f"名称：{p.name}")
                if p.description:
                    _persona_parts.append(f"简介：{p.description}")
                # 读取灵魂设定（带缓存，减少 VFS I/O）
                if self._cached_persona is None:
                    self._cached_persona = self._read_vfs_file("/workspace/agent/soul.md")
                _soul = self._cached_persona
                if _soul:
                    _persona_parts.append(f"人格：{_soul[:500]}")
            except Exception as e:
                logger.debug(f"[AgentExecutor] Failed to read soul.md for persona: {e}")
            _persona = "\n".join(_persona_parts) if _persona_parts else None

            try:
                router = SmartRouter()
                _sr_t0 = time.time()
                decision = await router.route(last_text, context=messages[-20:],
                                              image_info=image_info, persona=_persona)
                logger.info(f"[PERF] SmartRouter: {time.time()-_sr_t0:.1f}s → thinking={decision.thinking} prefetch={len(decision.prefetch or [])}")
            except Exception as e:
                logger.warning(f"[AgentExecutor] SmartRouter failed: {e}")
                decision = RouteDecision()
            # 知识预取已改为词表提示；不再让 SR 在预取阶段触发向量搜索
            if decision.prefetch:
                decision.prefetch = [
                    c for c in decision.prefetch
                    if c.get("tool") != "knowledge_search"
                ]
            yield Step(step_type="pipeline", content="✅ SmartRouter 分析完成")

            # 展示 SmartRouter 决策结果
            if decision.direct_reply:
                yield Step(step_type="pipeline", content="📋 决策: 直接回复（无需联网搜索）")
            else:
                _labels = []
                for _cmd in (decision.prefetch or []):
                    _t = {"web_search": "🔍网络搜索", "knowledge_search": "📚知识库", "file_read": "📄文件读取"}.get(_cmd.get("tool", ""), _cmd.get("tool", ""))
                    _q = _cmd.get("query", "")[:30]
                    _labels.append(f"{_t}({_q})")
                yield Step(step_type="pipeline", content=f"📋 决策: 搜索后回答 [{' | '.join(_labels)}]")
            if decision.thinking:
                yield Step(step_type="pipeline", content="🧠 深度思考已开启")

        logger.warning(f"[TIMING] SmartRouter phase done: {time.time()-_t0:.1f}s, direct_reply={decision.direct_reply is not None}, thinking={decision.thinking}, prefetch={len(decision.prefetch or [])}")

        # 2a. L0 直接回复（不走主模型）
        if decision.direct_reply:
            logger.warning(f"[AgentExecutor] SR direct_reply used: {decision.direct_reply[:100]}...")
            yield Step(step_type="final", content=decision.direct_reply)
            return

        # 2a2. 缓冲消息（由 SR 实时生成）
        if decision.buffer_msg:
            yield Step(step_type="thinking", content=decision.buffer_msg)
        elif decision.thinking or decision.prefetch:
            # 容错：SR 没生成缓冲消息时的后备
            yield Step(step_type="thinking", content="让我想想...🤔")

        # Schedule typing indicator refresh after SR buffer (1s delay)
        if decision.buffer_msg and hasattr(self, '_typing_callback') and self._typing_callback:
            async def _delayed_typing():
                await asyncio.sleep(1.0)
                try:
                    await self._typing_callback()
                except Exception:
                    pass
            asyncio.create_task(_delayed_typing())

        # 复制消息列表，避免修改原始消息
        working_messages = messages.copy()
        tool_definitions = self._get_tool_definitions()

        # 熔断器：同一工具连续错误/循环检测
        consecutive_errors = 0
        last_tool_name = ""  # 上次使用工具名，用于跨工具熔断重置
        same_tool_count: Dict[str, int] = {}

        # 2b. 预取工具执行（流式进度推送）
        prefetch_results = []
        if decision.prefetch:
            # 每项预取前发送流水线状态
            for cmd in decision.prefetch:
                tool_name = cmd.get("tool", "")
                query = cmd.get("query", "")
                label = {"web_search": "网络搜索", "knowledge_search": "知识库", "file_read": "文件读取"}.get(tool_name, tool_name)
                yield Step(step_type="pipeline", content=f"🔍 正在{label}: {query[:40]}...")

            # 共享进度队列，流式推送搜索结果片段到前端
            progress_queue: asyncio.Queue = asyncio.Queue()

            async def _run_one_with_progress(cmd: dict) -> Optional[str]:
                tool_name = cmd.get("tool", "")
                query = cmd.get("query", "")
                args = cmd.get("args", {})
                if tool_name in ("web_search", "file_read", "file_list", "knowledge_search") and query:
                    try:
                        extra_args = {k: v for k, v in cmd.items() if k not in ("tool", "query")}

                        # 每个搜索有独立的 buffer，由 query 标识区分
                        async def on_progress(chunk: str):
                            await progress_queue.put((tool_name, query, chunk))

                        result = await self.execute_tool(
                            tool_name, {"query": query, **args, **extra_args},
                            on_progress=on_progress
                        )
                        logger.info(f"[AgentExecutor] Prefetch {tool_name}({query[:50]}) OK ({len(result)} chars)")
                        return result
                    except Exception as e:
                        logger.warning(f"[AgentExecutor] Prefetch {tool_name} failed: {e}")
                elif tool_name:
                    logger.warning(f"[AgentExecutor] Prefetch unknown tool: {tool_name}")
                return None

            prefetch_tasks = [asyncio.create_task(_run_one_with_progress(cmd)) for cmd in decision.prefetch]

            # 直接流式，无缓冲：每来一个 chunk 立即推送
            _sent_progress = False
            try:
                while not all(t.done() for t in prefetch_tasks):
                    try:
                        item = await asyncio.wait_for(progress_queue.get(), timeout=0.3)
                        if item is None:
                            continue
                        tn, q, chunk = item
                        if chunk.strip():
                            yield Step(step_type="search_progress", content=chunk.strip(),
                                       metadata={"query": q, "tool": tn})
                            _sent_progress = True
                    except asyncio.TimeoutError:
                        continue
            except asyncio.CancelledError:
                for t in prefetch_tasks:
                    if not t.done():
                        t.cancel()
                raise

            # 收集所有结果
            _done = [t.result() for t in prefetch_tasks]
            prefetch_results = [r for r in _done if r is not None]

            # 展示每项预取结果摘要（含内容预览，供前端弹窗查看）
            for _i, (_cmd, _res) in enumerate(zip(decision.prefetch, _done)):
                _tn = _cmd.get("tool", "")
                _q = _cmd.get("query", "")[:30]
                if _res and not _res.startswith("Error"):
                    _len = len(_res)
                    label = {"web_search": "网络搜索", "knowledge_search": "知识库", "file_read": "文件读取"}.get(_tn, _tn)
                    _preview = _res[:500] if _res else ""
                    yield Step(step_type="pipeline", content=f"✅ {label}「{_q}」完成 ({_len} 字符)",
                               metadata={"result_preview": _preview, "query": _q, "tool": _tn, "done": True})
                else:
                    yield Step(step_type="pipeline", content=f"⚠️ {_tn}「{_q}」未返回有效结果",
                               metadata={"result_preview": _res[:500] if _res else "", "query": _q, "tool": _tn, "error": True})
            yield Step(step_type="pipeline", content="✅ 预取完成")

        # 2c. 注入规则（追加到 system 消息，确保主模型在 prompt 层面接收）
        if decision.inject_rules:
            rules_text = "\n".join(f"- {r}" for r in decision.inject_rules)
            _rule_block = f"\n\n【人设注入】\n{rules_text}"
            _found_system = False
            for _i, _msg in enumerate(working_messages):
                if _msg.get("role") == "system":
                    _msg["content"] = _msg["content"] + _rule_block
                    _found_system = True
                    break
            if not _found_system:
                working_messages.insert(0, {"role": "system", "content": _rule_block.strip()})

        # 2d. 注入预取数据（标记为低优先级参考信息，避免误导主模型）
        if prefetch_results:
            working_messages.append({
                "role": "user",
                "content": "[系统预取数据-仅供参考]\n⚠️ 以下为预取数据，仅供参考。如果与用户消息中的实际路径/内容不一致，以用户消息为准。\n" + "\n---\n".join(prefetch_results[:3]) + "\n[/系统预取数据]"
            })

        # 2d2. 知识词表预检：只注入学科提示，不等待向量搜索
        if knowledge_hint:
            for _i in range(len(working_messages) - 1, -1, -1):
                if working_messages[_i]["role"] == "user":
                    _user_msg = working_messages[_i].copy()
                    if isinstance(_user_msg.get("content"), str):
                        _user_msg["content"] = _user_msg["content"] + f"\n\n{knowledge_hint}"
                        working_messages[_i] = _user_msg
                    break

        # 2e. 控制 thinking 强度
        if decision.thinking:
            actual_reasoning = "high"
            logger.info("[AgentExecutor] SmartRouter: thinking=high (SR override)")
            # DeepSeek V4 Flash 不支持 thinking 参数，切换到 deepseek-reasoner
            if actual_provider == "deepseek":
                actual_model = "deepseek-reasoner"
                actual_provider = _exec_resolve("deepseek-reasoner")["provider"]
                logger.info("[AgentExecutor] Switched to deepseek-reasoner for thinking")

        _loop_start = time.time()
        _total_tool_calls = 0
        # P0：工具循环时限与 run 预算对齐（缺省 900s，不再是 120s 硬顶），
        # 且不会超过本次 run 的时间预算/剩余时间。
        _tool_loop_limit = _resolve_tool_loop_timeout(_ledger)
        _tool_loop_deadline = (
            _loop_start + _tool_loop_limit
            if _tool_loop_limit is not None else None
        )
        yield Step(step_type="pipeline", content="💬 准备生成回答...")
        for round_num in range(MAX_TOOL_ROUNDS):
            # T07：每轮（每次模型调用前）重新检查 deadline / 上下文累计大小 /
            # 剩余预算。不能只在第一轮压缩，也不能超预算静默继续。
            if _ledger is not None:
                try:
                    # T07：取消请求在轮次边界生效。请求 ≠ 已停止：只有账本确认
                    # 所有可管理 child 都停止时才输出 cancelled，否则 unknown。
                    if _ledger.compute_cancel_outcome() is not None:
                        _cancel_outcome = _ledger.mark_cancelled()
                        yield _make_terminal_step(
                            _cancel_outcome, "cancel_requested",
                            "任务已收到取消请求并停止执行。",
                        )
                        return
                    _ledger.check_deadline()
                    total_tokens = self._estimate_tokens(working_messages)
                    if total_tokens > CONTEXT_LIMIT and not self._skip_compact:
                        working_messages = await self._compact_context(working_messages)
                        total_tokens = self._estimate_tokens(working_messages)
                    _in_remaining = _ledger.effective_remaining("input_tokens")
                    if _in_remaining is not None and total_tokens > _in_remaining:
                        yield self._budget_terminal(
                            _ledger, "input_tokens", emitted=_emitted_text,
                            detail=(
                                f"上下文约 {total_tokens} tokens，超过剩余输入预算 "
                                f"{int(_in_remaining)}；本次任务未能完成。"
                            ),
                        )
                        return
                except BudgetExceeded as _be:
                    logger.warning(
                        "[AgentExecutor] budget exhausted hash=%s dim=%s",
                        self.agent_hash, _be.dimension,
                    )
                    yield self._budget_terminal(
                        _ledger, _be.dimension, emitted=_emitted_text,
                        detail=str(_be),
                    )
                    return

            # P0：工具循环整体时限。放在 run 的 cancel/deadline 检查之后：
            # 真有 run deadline 时由 deadline_exceeded 表达（更准确）；这里是
            # 无账本或显式配置更紧时的兜底，到点如实返回 tool_loop_timeout，
            # 已产生的文本/工具结果按 partial 保留，绝不伪装完成。
            if _tool_loop_deadline is not None and time.time() > _tool_loop_deadline:
                _elapsed = time.time() - _loop_start
                logger.warning(
                    "[AgentExecutor] tool loop timeout hash=%s elapsed=%.1fs "
                    "limit=%.1fs round=%s tool_calls=%s",
                    self.agent_hash, _elapsed, _tool_loop_limit,
                    round_num, _total_tool_calls,
                )
                yield self._tool_loop_terminal(
                    elapsed=_elapsed,
                    limit=_tool_loop_limit,
                    round_num=round_num,
                    tool_calls=_total_tool_calls,
                    emitted=_emitted_text,
                )
                return

            # 如果是第二轮及以后（即工具执行后），先输出分隔空行
            if round_num > 0:
                yield Step(step_type="token", content="\n\n")

            # 使用流式调用 LLM
            tool_calls = None
            full_content = ""
            _llm_start = time.time()
            # T07：reserve-before-call。预算不足直接终态，不发起供应商请求。
            _reservation = None
            if _ledger is not None:
                try:
                    _reservation = _ledger.reserve_model_call(
                        input_tokens=self._estimate_tokens(working_messages),
                        label=f"agent_round:{round_num}",
                    )
                except BudgetExceeded as _be:
                    yield self._budget_terminal(
                        _ledger, _be.dimension, emitted=_emitted_text,
                        detail=str(_be),
                    )
                    return
            _usage_seen = None

            # T07：在途模型调用也受 deadline 约束（不是只在轮次边界检查）。
            # `asyncio.timeout` 取消的是 HTTP 流读取协程；上游是否已计费无法确认，
            # 因此终态 metadata 标 effect_state=unknown，不宣称“已停止/未计费”。
            _inflight_remaining = _ledger.seconds_remaining() if _ledger is not None else None
            _timeout_cm = (
                asyncio.timeout(_inflight_remaining)
                if _inflight_remaining is not None else contextlib.nullcontext()
            )
            try:
                async with _timeout_cm:
                    async for event in llm_service.chat_with_tools_stream(
                        messages=working_messages,
                        provider=actual_provider,
                        model=actual_model,
                        tools=tool_definitions,
                        reasoning_effort=actual_reasoning,
                        budget_ledger=_ledger,
                        budget_reservation=_reservation,
                        session_id=getattr(self._authorization_context(), "session_id", None),
                    ):
                        if event["type"] == "token":
                            # 流式输出文本片段
                            full_content += event["content"]
                            _emitted_text = True
                            yield Step(step_type="token", content=event["content"])

                        elif event["type"] == "reasoning":
                            # 深度思考推理过程
                            yield Step(step_type="reasoning", content=event["content"])

                        elif event["type"] == "tool_call_arg":
                            # 工具调用参数流（Gen 2 IM Agent 灰度字用）
                            yield Step(
                                step_type="tool_call_arg",
                                content=event.get("content", ""),
                                tool_name=event.get("tool_name") or "",
                            )

                        elif event["type"] == "done":
                            # 流结束，获取完整信息
                            tool_calls = event.get("tool_calls")
                            full_content = event.get("content", full_content)
                            _usage_seen = event.get("usage")
            except TimeoutError:
                # 到点：明确 deadline 终态；在途请求可能已产生上游副作用。
                if _ledger is not None:
                    _ledger.mark_exhausted("seconds")
                _deadline_step = self._budget_terminal(
                    _ledger, "seconds", emitted=_emitted_text,
                    detail="运行已超过截止时间（deadline），在途模型调用被中止；"
                           "上游是否已计费无法确认。",
                )
                _deadline_step.metadata["effect_state"] = "unknown"
                yield _deadline_step
                return
            except LLMRequestTimeout as e:
                # S-1：LLM 请求整体/连接超时（含 httpcore HTTP/2 流槽位等不到）。
                # 与 R6 的 run deadline 区分：这是「上游卡死」，不是「预算到点」，
                # 错误码必须可观测（llm_stream_timeout / llm_request_timeout）。
                logger.error(
                    "[AgentExecutor] LLM 请求超时 hash=%s code=%s: %s",
                    self.agent_hash, getattr(e, "error_code", "llm_request_timeout"), e,
                )
                yield _make_error_step(
                    f"LLM 请求超时（{getattr(e, 'error_code', 'llm_request_timeout')}）: {e}",
                    error_code=getattr(e, "error_code", "llm_request_timeout"),
                    retryable=True,
                )
                return
            except LLMConcurrencyLimited as e:
                # S-1：应用层并发闸满（容量 < 100，永不把请求送到无超时的
                # httpcore 信号量上）。快速失败，让调用方/用户看到明确错误码。
                logger.warning(
                    "[AgentExecutor] LLM 并发受限 hash=%s: %s", self.agent_hash, e,
                )
                yield _make_error_step(
                    f"LLM 并发已达上限（{getattr(e, 'error_code', 'llm_concurrency_limited')}）: {e}",
                    error_code=getattr(e, "error_code", "llm_concurrency_limited"),
                    retryable=True,
                )
                return
            except BudgetExceeded as _be:
                # 预留/结算阶段的预算异常：明确终态，不吞成 llm_error。
                logger.warning(
                    "[AgentExecutor] budget exhausted during model call hash=%s dim=%s",
                    self.agent_hash, _be.dimension,
                )
                yield self._budget_terminal(
                    _ledger, _be.dimension, emitted=_emitted_text,
                    detail=str(_be),
                )
                return
            except Exception as e:
                logger.error(f"[AgentExecutor] LLM API 调用失败: {e}", exc_info=True)
                yield _make_error_step(
                    f"LLM API 调用失败: {e}", error_code="llm_error", retryable=True
                )
                return
            finally:
                # T07：settle-after-call。llm_service 已结算时这里幂等空操作；
                # 流被中断/没有 done 事件时按未知 usage 保留保守预留（不当 0）。
                if _reservation is not None:
                    _reservation.settle(
                        ModelUsage.from_provider_usage(_usage_seen)
                        if _usage_seen is not None else None
                    )

            logger.info(f"[PERF] LLM call round {round_num}: {time.time()-_llm_start:.1f}s, tool_calls={len(tool_calls) if tool_calls else 0}")

            if not tool_calls:
                # 没有工具调用，流式输出已完成，返回
                return

            # T05 预算终态：累计工具调用达到防御性上限 → 明确 partial，不再普通 final。
            # 放在真正 dispatch 工具之前，避免预算耗尽后仍产生副作用。
            _total_tool_calls += len(tool_calls)
            if _total_tool_calls > TOOL_CALL_BUDGET:
                yield _make_terminal_step(
                    "partial", "tool_call_budget_exhausted",
                    "抱歉，工具调用预算已耗尽，请简化请求后重试。",
                )
                return

            # 有工具调用，执行工具
            # 先添加 assistant 消息（带 tool_calls 和 reasoning_content）
            assistant_msg = {
                "role": "assistant",
                "content": full_content if full_content else None,
                "tool_calls": tool_calls
            }
            # DeepSeek 要求：如果 response 包含 reasoning_content，后续请求必须传回
            reasoning_content = event.get("reasoning_content", "")
            if reasoning_content:
                assistant_msg["reasoning_content"] = reasoning_content
            working_messages.append(assistant_msg)

            # 预先解析 tool_call 参数（用于日志/前端展示）
            # Fix: 原代码硬编码 tool_args={}，导致前端工具面板永远看不到参数
            _parsed_args_list = []
            for _tc in tool_calls:
                try:
                    _parsed_args_list.append(json.loads(_tc["function"]["arguments"]))
                except (json.JSONDecodeError, TypeError):
                    _parsed_args_list.append({})

            # 发送工具调用步骤（R3b / T05）：每个 provider/executor 的 stable
            # logical call id 各自产生一个 tool_call Step，不再把多个调用合并成
            # 一个 Step 且 tool_call_id=None。这样 tool_call ↔ tool_result 以及
            # 后续 ToolInvocation 都能用来源 id 贯穿对账，Web 也不必另造 UUID。
            # 单工具时字段形状与旧实现一致（content/tool_name/tool_args/id 不变）。
            for _idx, _tc in enumerate(tool_calls):
                _fn = _tc["function"]["name"]
                _tc_args = (
                    _parsed_args_list[_idx]
                    if _idx < len(_parsed_args_list) else {}
                )
                _source_id = _tc.get("id", "") or ""
                yield Step(
                    step_type="tool_call",
                    content=f"🔧 执行工具: {_fn}",
                    tool_name=_fn,
                    tool_args=_tc_args,
                    tool_call_id=_source_id,
                )

            # 执行每个工具调用，添加工具结果
            # file_read 读取图片的哨兵会在这里收集，待本轮全部 tool 消息
            # append 完成后再统一注入 user 图片消息（保持消息顺序合法）。
            _pending_image_messages = []
            for tc in tool_calls:
                func_name = tc["function"]["name"]
                args_str = tc["function"]["arguments"]
                try:
                    args = json.loads(args_str)
                except json.JSONDecodeError as e:
                    error_msg = f"Error: tool_calls 参数 JSON 解析失败: {e}。原始参数: {args_str[:500]}"
                    logger.error(f"[AgentExecutor] {error_msg}")
                    error_msg = await self.tools._truncate_tool_result(
                        result=error_msg,
                        tool_name=func_name,
                        tool_args={},
                        call_id=tc.get("id", ""),
                    )
                    working_messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": func_name,
                        "content": error_msg
                    })
                    continue

                # E-1：dispatch 行与完成态回写必须指向同一个稳定 call id。
                # provider/executor 给了 id 就复用；没给时本进程只生成一次
                # （而不是 dispatch 与 completion 各生成一个，永远对不上）。
                _logical_call_id = tc.get("id", "") or f"tool:{uuid.uuid4().hex}"

                # R7 / T08：审批拦截点 —— ToolInvocation 写入之后、真正 dispatch 之前。
                # 只在显式 flag（FECLAW_APPROVAL_GATE）开启时生效；缺省关闭时
                # _approval_gate 返回 None，旧行为（不建记录、不等待、不占预留）逐字不变。
                _approval = await self._approval_gate(
                    func_name, args, _logical_call_id, _ledger)
                if _approval is not None and not _approval.allowed:
                    logger.warning(
                        "[AgentExecutor] approval gate blocked hash=%s tool=%s "
                        "outcome=%s request=%s",
                        self.agent_hash, func_name, _approval.outcome,
                        _approval.request_id,
                    )
                    _gate_msg = f"Error: {_approval.message}"
                    _gate_msg = await self.tools._truncate_tool_result(
                        result=_gate_msg,
                        tool_name=func_name,
                        tool_args={},
                        call_id=tc.get("id", ""),
                    )
                    working_messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": func_name,
                        "content": _gate_msg,
                    })
                    continue

                # 执行工具（带超时控制 + 流式进度 + 心跳保活）
                # T07：工具次数预算在真正 dispatch 之前扣，超预算不再产生副作用。
                if _ledger is not None:
                    try:
                        _ledger.check_deadline()
                        _ledger.consume_tool_call()
                    except BudgetExceeded as _be:
                        logger.warning(
                            "[AgentExecutor] budget exhausted before tool hash=%s tool=%s dim=%s",
                            self.agent_hash, func_name, _be.dimension,
                        )
                        yield self._budget_terminal(
                            _ledger, _be.dimension, emitted=_emitted_text,
                            detail=str(_be),
                        )
                        return

                # R5c / T05：真正 dispatch 前写 ToolInvocation（Runner 路径）。
                # 审批门禁（若开启）已先写过 approval_pending；同一调用重复登记按
                # 幂等处理。写入失败 => fail closed，不产生未记账的副作用。
                _dispatch_started_at = datetime.utcnow()
                _record_error = await self._record_tool_dispatch(
                    tool_name=func_name,
                    arguments=args,
                    call_id=_logical_call_id,
                    ledger=_ledger,
                )
                if _record_error:
                    _record_msg = await self.tools._truncate_tool_result(
                        result=_record_error,
                        tool_name=func_name,
                        tool_args={},
                        call_id=tc.get("id", ""),
                    )
                    working_messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": func_name,
                        "content": _record_msg,
                    })
                    continue

                # 创建工具级进度队列（用于 web_search 等支持流式的工具）
                _tool_progress_queue = asyncio.Queue()

                async def _on_tool_progress(chunk):
                    await _tool_progress_queue.put(chunk)

                tool_task = asyncio.create_task(
                    self.execute_tool(
                        func_name,
                        args,
                        call_id=tc.get("id", ""),
                        on_progress=_on_tool_progress if func_name == "web_search" else None,
                    )
                )
                tool_result = None
                try:
                    while True:
                        # T07：工具执行期间同样受 deadline 约束。取消 tool_task 只对
                        # 协程有效；同步工具在线程池里可能继续跑，因此标 effect_state
                        # unknown（不可确认停止），不宣称“已安全停止”。
                        if _ledger is not None:
                            try:
                                _ledger.check_deadline()
                            except BudgetExceeded:
                                tool_task.cancel()
                                if _ledger is not None:
                                    _ledger.mark_exhausted("seconds")
                                    _ledger.notes.append("deadline_during_tool")
                                # E-1：工具已被 dispatch，必须在终态前回写同一行，
                                # 否则「跑到一半被 deadline 中止」永远停在 dispatched。
                                await self._finish_tool_invocation(
                                    ledger=_ledger,
                                    logical_call_id=_logical_call_id,
                                    tool_name=func_name,
                                    started_at=_dispatch_started_at,
                                    outcome=ToolOutcome(
                                        status="failed",
                                        value=None,
                                        error_code="deadline_exceeded",
                                        retryable=False,
                                        effect_state="unknown",
                                    ),
                                )
                                _deadline_step = self._budget_terminal(
                                    _ledger, "seconds", emitted=_emitted_text,
                                    detail=(f"工具 {func_name} 执行期间超过 deadline，"
                                            f"已中止；该工具是否能确认停止未知。"),
                                )
                                _deadline_step.metadata["effect_state"] = "unknown"
                                yield _deadline_step
                                return
                        # 先非阻塞读取流式进度
                        try:
                            chunk = _tool_progress_queue.get_nowait()
                            if chunk.strip():
                                _q = args.get("query", "")[:30]
                                yield Step(step_type="search_progress", content=chunk.strip(),
                                           metadata={"query": _q, "tool": func_name})
                        except asyncio.QueueEmpty:
                            pass
                        # 检查工具是否完成（0.5s 超时，更快响应流式进度）
                        done, _ = await asyncio.wait([tool_task], timeout=0.5)
                        if tool_task in done:
                            tool_result = tool_task.result()
                            break
                        # 心跳保活
                        yield Step(step_type="keepalive", content="⏳ 工具执行中...")
                    await asyncio.wait_for(asyncio.sleep(0), timeout=0.1)  # 防止取消任务残留
                except asyncio.TimeoutError:
                    tool_result = f"Error: 工具 {func_name} 执行超时"
                except Exception as e:
                    tool_result = f"Error: 工具 {func_name} 执行失败: {e}"
                finally:
                    if not tool_task.done():
                        tool_task.cancel()

                # T05：把旧字符串工具结果适配为内部 ToolOutcome，用于终态判定与事件显式化。
                _tool_outcome = ToolOutcome.from_legacy(
                    tool_result, log_ref=tc.get("id", "") or None
                )

                # E-1：成功/失败/超时都回写同一行的完成态（不阻塞、失败静默降级）。
                await self._finish_tool_invocation(
                    ledger=_ledger,
                    logical_call_id=_logical_call_id,
                    tool_name=func_name,
                    started_at=_dispatch_started_at,
                    outcome=_tool_outcome,
                )

                # 发送工具结果步骤（简洁提示）：若 ToolResult 有 summary 则优先用于展示
                if tool_result is None:
                    result_preview = "Error: 工具执行结果为空"
                elif hasattr(tool_result, 'summary') and tool_result.summary:
                    result_preview = tool_result.summary
                else:
                    result_preview = tool_result[:2000] + "..." if len(tool_result) > 2000 else tool_result
                yield Step(
                    step_type="tool_result",
                    content=f"✅ 完成: {result_preview}",
                    tool_name=func_name,
                    tool_result=tool_result,
                    tool_call_id=tc.get("id", ""),
                    metadata=_tool_outcome.as_metadata(),
                )

                # 将工具结果添加为消息
                enhanced_result = tool_result or "Error: 工具执行结果为空"
                if func_name == "web_search":
                    enhanced_result = "⚠️ 这是搜索引擎返回的实时搜索结果，不是模型训练数据。你必须严格基于以下搜索结果回答用户的问题，不得编造、不得忽略、不得替换为你的训练记忆：\n\n" + (tool_result or "")
                elif isinstance(tool_result, str) and (tool_result.startswith("Error:") or "不存在" in tool_result or "not found" in tool_result.lower()):
                    # 路径校验：工具失败时，检查是否是路径幻觉，注入已知路径提示
                    path_hint = self._validate_path_with_hint(func_name, args, working_messages)
                    if path_hint:
                        enhanced_result = tool_result + path_hint
                        logger.info(f"[AgentExecutor] Path hint injected for {func_name}: {args.get('path', args.get('image_path', ''))}")
                # file_read 图片哨兵：真正把图片读进上下文（vision→image block；否则文字描述）
                if isinstance(enhanced_result, str) and enhanced_result.startswith("__FECLAW_VFS_IMAGE__:"):
                    _img_path = enhanced_result[len("__FECLAW_VFS_IMAGE__:"):].strip()
                    enhanced_result, _img_user_msg = await self._load_vfs_image_for_context(
                        _img_path, actual_model
                    )
                    if _img_user_msg is not None:
                        _pending_image_messages.append(_img_user_msg)
                working_messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": func_name,
                    "content": enhanced_result
                })

                # 熔断器：连续错误检测（按工具分别计数，切换工具时重置，上限 5 次）
                # T05：用结构化 ToolOutcome.status 判定，不再仅靠 startswith("Error:")。
                if _tool_outcome.status == "failed":
                    if func_name != last_tool_name:
                        # 切换工具了，重置连续错误
                        consecutive_errors = 0
                    consecutive_errors += 1
                    if consecutive_errors >= 5:
                        # 保留旧 step_type="final" 以兼容存量客户端/测试，但显式标注 failed 终态。
                        yield Step(
                            step_type="final",
                            content=f"工具 {func_name} 连续失败 5 次，已停止执行",
                            metadata={
                                "outcome": "failed",
                                "error_code": "tool_consecutive_failures",
                                "retryable": True,
                                "terminal": True,
                            },
                        )
                        return
                else:
                    consecutive_errors = 0
                last_tool_name = func_name

                # 不再限制同一工具调用次数——Agent 需要时可自由重复调用
                same_tool_count[func_name] = same_tool_count.get(func_name, 0) + 1

            # === Fix #2: TOCTOU 中断注入 ===
            # 工具执行期间可能收到新的 MESSAGE 中断。在把工具结果送回 LLM
            # 之前把这些新消息注入到最后一条 tool 结果里，让 Agent 当轮就能
            # 感知，而不必等 work_loop 再起一轮（避免双倍消息）。只消费 MESSAGE
            # 类型，CRON/FILE_CHANGE 仍留给 work_loop 处理。
            try:
                from services.interrupt_controller import InterruptController
                _ic = InterruptController.instance()
                _pending = _ic.consume_pending_messages(self.agent_hash)
                if _pending and working_messages:
                    _inject_parts = []
                    for _p in _pending:
                        _ts = _p.payload.get("trigger_sender", _p.irq_type)
                        _tc = _p.payload.get("trigger_content", "")
                        _inject_parts.append(
                            f"[系统通知] 处理过程中收到了来自 {_ts} 的新消息：{_tc[:200]}"
                        )
                    _inject_msg = "\n\n".join(_inject_parts)
                    _last_content = working_messages[-1].get("content")
                    if isinstance(_last_content, list):
                        _last_content.append({"type": "text", "text": _inject_msg})
                    else:
                        working_messages[-1]["content"] = (
                            (_last_content or "") + "\n\n" + _inject_msg
                        )
                    logger.info(
                        f"[AgentExecutor] TOCTOU 注入 {len(_pending)} 条新消息 "
                        f"agent={self.agent_hash}"
                    )
            except Exception as _inject_e:
                logger.warning(f"[AgentExecutor] TOCTOU 注入失败: {_inject_e}")

            # file_read 图片：本轮 tool 消息全部 append 完毕后，按顺序追加 user 图片消息
            for _img_user_msg in _pending_image_messages:
                working_messages.append(_img_user_msg)

        # 超过最大轮次（预算耗尽）→ 明确 partial 终态，不再普通 final
        yield _make_terminal_step(
            "partial", "max_tool_rounds",
            "抱歉，工具调用次数过多，请简化请求。",
        )

    async def _load_vfs_image_for_context(self, path: str, actual_model: str):
        """处理 file_read 图片哨兵：读取 bytes 并放入模型上下文。

        Returns:
            (tool_message_content, pending_user_message_or_None)
            - vision 模型：tool 消息为友好文字，另返回一条待注入的 user image 消息
            - 非 vision 模型：tool 消息为图片文字描述，不注入图片
            - 读取失败：tool 消息为 Error
        """
        # 1. 解析存储 key 并读取 bytes
        try:
            cos_key, err = self.tools._resolve_path(path)
            if err or not cos_key:
                raise RuntimeError(err or "无法解析存储路径")
            image_bytes = await self.tools.storage.get_file_content_async(cos_key)
            if not image_bytes:
                raise RuntimeError("文件不存在或内容为空")
        except Exception as e:
            logger.warning(f"[AgentExecutor] VFS 图片读取失败 {path}: {e}")
            return f"Error: 无法读取图片 {path}: {e}", None

        # 2. 按本轮有效模型判断是否支持视觉
        try:
            from services.model_registry import model_supports_vision
            _vision_ok = model_supports_vision(actual_model)
        except Exception as e:
            logger.warning(f"[AgentExecutor] model_supports_vision 失败: {e}")
            _vision_ok = False

        if _vision_ok:
            try:
                from services.image_describer import _detect_image_format
                _mime = f"image/{_detect_image_format(image_bytes)}"
                _data_url = (
                    f"data:{_mime};base64,"
                    f"{base64.b64encode(image_bytes).decode('utf-8')}"
                )
            except Exception as e:
                logger.warning(f"[AgentExecutor] 构建图片 data URL 失败 {path}: {e}")
                return f"Error: 无法读取图片 {path}: {e}", None
            tool_content = f"（图片已加载到上下文：{path}）"
            user_msg = {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": f"图片 {path} 已通过 file_read 读取，请查看这张图片：",
                    },
                    {"type": "image_url", "image_url": {"url": _data_url}},
                ],
            }
            return tool_content, user_msg

        # 3. 非 vision 模型：回退到文字描述（3D → 4D）
        _desc = None
        try:
            from services.image_describer import describe_image_3d, describe_image_4d
            try:
                _desc = await describe_image_3d(image_bytes, timeout=20.0)
            except Exception as e:
                logger.warning(f"[AgentExecutor] describe_image_3d 失败 {path}: {e}")
                _desc = None
            if not _desc:
                try:
                    _desc = await describe_image_4d(image_bytes, timeout=20.0)
                except Exception as e:
                    logger.warning(f"[AgentExecutor] describe_image_4d 失败 {path}: {e}")
                    _desc = None
        except Exception as e:
            logger.warning(f"[AgentExecutor] 图片描述模块不可用: {e}")
            _desc = None
        if not _desc:
            return f"Error: 无法读取图片 {path}: 无法生成图片文字描述", None
        return f"（图片文字描述 {path}）\n{_desc}", None

    async def execute_tool(
        self,
        tool_name: str,
        arguments: Dict,
        *,
        call_id: str = None,
        on_progress=None,
    ) -> str:
        """执行工具调用，并统一持久化完整结果。"""
        from services.tool_registry import get_tool

        # T03a：先把别名归一化为标准名。必须在 blocked_tools 检查之前，
        # 否则「禁用 create_cron_job」可以通过调用旧名 schedule_reminder 绕过。
        tool_name = normalize_tool_name(tool_name)

        async def finalize(value, tool_args=None) -> str:
            result_str = value if isinstance(value, str) else json.dumps(value)
            return await self.tools._truncate_tool_result(
                result=result_str,
                tool_name=tool_name,
                tool_args=tool_args or {},
                call_id=call_id,
            )

        # T04：唯一执行授权入口。必须在 blocked_tools、special-case、方法查找之前，
        # 否则「禁用/未授权」会被特殊分支或旧配置绕过。
        try:
            _auth_ctx = self._authorization_context()
        except Exception as exc:  # 身份无法证明 → fail closed
            logger.error(
                "[AgentExecutor] execution context unavailable hash=%s: %s",
                self.agent_hash, exc,
            )
            return await finalize("Error: 无法确认执行身份，工具调用被拒绝")
        if _auth_ctx is not None:
            _decision = authorize_tool(_auth_ctx, tool_name, arguments)
            if not _decision.allowed:
                logger.warning(
                    "[AgentExecutor] tool denied hash=%s tool=%s reason=%s",
                    self.agent_hash, tool_name, _decision.reason,
                )
                return await finalize(f"Error: {self._denial_message(_decision)}")
        _tool_ledger = getattr(_auth_ctx, "budget_ledger", None) if _auth_ctx is not None else None

        # 检查禁用工具
        if tool_name in self.blocked_tools:
            return await finalize(f"Error: 工具 {tool_name} 已被禁用")

        tool_entry = get_tool(tool_name)
        if not tool_entry:
            return await finalize(f"Error: 未知工具 {tool_name}")

        method = getattr(self.tools, tool_name, None)
        if not method:
            return await finalize(f"Error: 工具 {tool_name} 在 AgentToolsService 上不可用")

        valid_args = {}
        try:
            # 过滤参数：只传 tool_entry 中声明的参数
            import inspect
            for key in tool_entry["param_names"]:
                if key in arguments:
                    valid_args[key] = arguments[key]

            # 注入 on_progress 回调（仅当工具方法接受该参数时）
            if on_progress is not None:
                sig = inspect.signature(method)
                if "on_progress" in sig.parameters:
                    valid_args["on_progress"] = on_progress

            # 异步工具直接 await，同步工具在线程池执行（避免阻塞事件循环）
            loop = asyncio.get_event_loop()
            # T07：把当前 run 的预算账本放进 contextvar，child（spawn_subagent）
            # 与后台任务据此继承/收紧父预算；B3 的 copy_context 包装原样保留。
            with bind_budget_ledger(_tool_ledger):
                if inspect.iscoroutinefunction(method):
                    result = await method(**valid_args)
                else:
                    # B3: 在【调用方】捕获 context，带进线程池。同步 builtin 工具
                    # 普遍 SessionLocal()，裸 run_in_executor 会回落默认 runtime。
                    _ctx = contextvars.copy_context()
                    result = await loop.run_in_executor(None, lambda: _ctx.run(method, **valid_args))

            # 处理返回的 coroutine（如 spawn_subagent 的 ThreadPoolExecutor 封装）
            if inspect.iscoroutine(result):
                result = await result

            return await finalize(result, valid_args)
        except Exception as e:
            return await finalize(f"Error: {e}", valid_args)

    def _estimate_tokens(self, messages: List[Dict]) -> int:
        """估算消息的 token 数"""
        return llm_service.estimate_tokens(messages)

    async def _compact_context(self, messages: List[Dict]) -> List[Dict]:
        """压缩上下文：使用 MessageCompactor 保留最近 N 轮 + 历史摘要"""
        if not messages:
            return messages

        compactor = MessageCompactor(max_recent=20, compression_ratio=0.3)
        compressed = await compactor.compact(messages, agent=self)

        return compressed

    def _get_enabled_tools(self) -> Optional[set]:
        """从 AgentConfig 读取启用的工具列表。

        语义（T04）：
        * 无配置行 → `None`（兼容旧部署：不过滤，沿用默认工具集）
        * 显式 `enabled: []` → 空集（没有任何工具），不是“全工具”
        * 解析失败/结构坏 → **空集 + 告警**（fail closed），绝不回退成“全工具”
        """
        import json
        from models.database import SessionLocal, AgentConfig
        db = SessionLocal()
        try:
            row = db.query(AgentConfig).filter(
                AgentConfig.agent_hash == self.agent_hash,
                AgentConfig.key == f"agents/{self.agent_hash}/tools"
            ).first()
            if row:
                val = json.loads(row.value)
                if not isinstance(val, dict):
                    logger.warning(
                        "[AgentExecutor] tools 配置不是 object（%s），按“无工具”处理",
                        type(val).__name__,
                    )
                    return set()
                enabled = val.get("enabled", [])
                if not isinstance(enabled, list):
                    logger.warning(
                        "[AgentExecutor] tools.enabled 不是 list（%s），按“无工具”处理",
                        type(enabled).__name__,
                    )
                    return set()
                # T03a：配置里的名字也要归一化，否则旧配置（写的是历史别名）
                # 会匹配不到标准名 schema，工具静默消失。
                return {normalize_tool_name(str(n)) for n in enabled}
            return None
        except Exception as e:
            logger.warning(
                "[AgentExecutor] _get_enabled_tools failed for %s: %s —— 按“无工具”处理（fail closed）",
                self.agent_hash, e,
            )
            return set()
        finally:
            db.close()

    def _get_tool_definitions(self) -> List[Dict]:
        """返回工具定义列表（从 TOOL_REGISTRY 自动生成），排除禁用的工具"""
        from services.tool_registry import get_tool_schemas
        schemas = get_tool_schemas()

        # AgentConfig 中配置的启用工具列表（None 表示不过滤）
        enabled_tools = self._get_enabled_tools()
        if enabled_tools is not None:
            schemas = [
                s for s in schemas
                if s["function"]["name"] in enabled_tools
            ]

        # 已有的 blocked_tools 过滤（用于 subagent 安全限制）
        if self.blocked_tools:
            schemas = [
                s for s in schemas
                if s["function"]["name"] not in self.blocked_tools
            ]
        return schemas

    @staticmethod
    def _smart_crop(text: str, max_head: int = 400, max_tail: int = 300) -> str:
        """智能头尾裁剪：短文本全文保留，长文本取头+尾"""
        if len(text) <= 600:
            return text
        # 尽量在换行处断开
        head_end = text.rfind("\n", 0, max_head)
        if head_end < max_head // 2:
            head_end = max_head
        tail_start = text.find("\n", len(text) - max_tail)
        if tail_start == -1 or tail_start > len(text) - max_tail // 2:
            tail_start = len(text) - max_tail
        return (
            f"{text[:head_end]}\n"
            f"……（中间省略，可使用 knowledge_get 工具查看全文）……\n"
            f"{text[tail_start:]}"
        )

    @staticmethod
    def _build_knowledge_injection(vec_results: list) -> str:
        """构建向量搜索结果的注入文本

        按来源分组（公共知识库 / 私有知识库 / 对话记忆），
        对每条结果应用智能裁剪，并附上 key 供工具调用。
        """
        # 按来源分组
        # search_public_with_quality 返回的 source 值:
        # "textbook", "gaokao", "math_trends", "knowledge_base", "conversation_memory"
        # 教材/高考/考向数据归入公共知识库
        PUBLIC_SOURCES = {"textbook", "gaokao", "math_trends", "public_knowledge"}

        sections = {
            "public_knowledge": [],
            "knowledge_base": [],
            "conversation_memory": [],
        }
        for r in vec_results[:5]:
            score = r.get("score", 0)
            if score <= 0.3:
                continue
            source = r.get("source", "knowledge_base")
            key = r.get("key", "")
            text = r.get("metadata", {}).get("text", "")
            if not text:
                continue
            section_key = "public_knowledge" if source in PUBLIC_SOURCES else source
            if section_key in sections:
                sections[section_key].append((key, score, text))

        # 来源→库映射（对应 knowledge_get 的 source 参数值）
        source_to_lib = {
            "public_knowledge": "public",
            "knowledge_base": "agent",
            "conversation_memory": "agent",
        }

        # 构建注入文本
        section_labels = [
            ("public_knowledge", "📖 公共知识库"),
            ("knowledge_base", "📚 私有知识库"),
            ("conversation_memory", "【相关历史会话】"),
        ]
        inject_parts = []
        for key_name, label in section_labels:
            items = sections[key_name]
            if not items:
                continue
            lib = source_to_lib.get(key_name, "public")
            lines = [f"{label}"]
            for key, score, text in items:
                cropped = AgentExecutor._smart_crop(text)
                lines.append(f"  key: {key} | 相似度: {score:.2f} | source: {lib}")
                lines.append(f"  {cropped}")
            inject_parts.append("\n".join(lines))

        return "\n\n".join(inject_parts)
