"""
聊天业务服务 - 渠道无关的 AI 对话核心逻辑

职责：
- 构建系统提示词（从 VFS 读取 soul/identity/user/memory）
- 管理 AI 对话流程（流式响应、工具调用）
- 处理消息压缩和历史管理
- 会话管理（创建/恢复/保存）

使用方式：
    chat = ChatService(user_id="2", channel="wechat")
    async for event in chat.chat("你好"):
        if event.type == ChatEventType.TEXT:
            print(event.content)
        elif event.type == ChatEventType.DONE:
            print("对话结束")
"""

import asyncio
import json
import logging
import re
import sys
import threading
import time
import uuid
import warnings
from dataclasses import dataclass
from typing import AsyncGenerator, Optional, List, Dict, Any, Callable, Awaitable
from datetime import datetime
from contextlib import contextmanager

from models.chat import ChatEvent, ChatEventType, ChatContext
from models.chat_input import ChatInput, Attachment
from config import settings
from services.virtual_filesystem import VirtualFileSystem
from services.agent_tools_service import AgentToolsService, Step
from services.agent_executor import AgentExecutor
from services.point_service import PointService
from services.message_compactor import estimate_tokens
from services.workspace_service import get_agent_workspace_root
from services.active_tracker import track_start, track_end
from app_runtime import get_client_notifier
# T07 / R6：一次任务一本 RunBudget 账本，覆盖预处理/路由/模型重试/主循环/工具/
# child/后台记忆与画像/统计。没有账本时保持旧行为（绝不假装预算已生效）。
from services.execution_policy import (
    RunBudget,
    RunBudgetLedger,
    reset_current_budget_ledger,
    set_current_budget_ledger,
)
from models.database import SessionLocal, AgentProfile, ChatHistory
from services.message_store import (
    MessageRecord,
    MessageStore,
    MessageStoreConflictExhausted,
    RevisionConflict,
    message_store_enabled,
)

logger = logging.getLogger(__name__)


# === T05：运行终态与持久化真相（先于幂等）=============================
# 结果集合（与方案 §5.4 对齐）：失败类 outcome 不允许被 DONE 改成成功。
_TERMINAL_OUTCOMES = {"failed", "partial", "cancelled", "unknown"}


# === L-1：工具被平台限流时，run 不得再报 succeeded =====================
# 背景（真机 crash-recheck/U-5）：6 条并发消息里 1 条的工具被沙箱并发上限拒绝，
# 但 6 条 agent_runs 全是 succeeded。模型确实答完了（它转述了错误），所以不能
# 笼统判 failed（那还会连带丢掉历史持久化）；但「平台把这次工具调用降级了」必须
# 让调用方看得见。口径：
#   * 任一工具失败 → DONE.metadata.tool_errors[] 列出 {tool,error_code,retryable}；
#   * 其中属于「平台限流/资源不足」类 → DONE.outcome 由 succeeded 降为 partial，
#     并带 error_code/retryable（客户端据此提示「可重试」并区分于「答完」）；
#   * 普通工具失败（文件不存在等）不改变 succeeded，只多一条明细。
_LIMIT_TOOL_ERROR_CODES = frozenset({
    "sandbox_concurrency_limit",
    "rate_limited",
})


def build_run_budget_ledger(
    run_id: Optional[str] = None,
    *,
    deadline: Optional[float] = None,
    label: str = "chat",
) -> Optional[RunBudgetLedger]:
    """按 config 构造一次 run 的 ``RunBudgetLedger``（唯一口径）。

    R5c 的 Runner 与 ``ChatService._begin_run_budget`` 共用本函数，避免两套
    预算配置解析漂移；``RUN_BUDGET_ENABLED=false`` 时返回 None（旧行为，
    不假装预算已生效）。Runner 传入的账本由 supervisor 持有并负责
    ``ledger.close`` → ``finish_run``（顺序见 RunSupervisor._finalize）。
    """
    if not getattr(settings, "RUN_BUDGET_ENABLED", True):
        return None
    budget = RunBudget(
        max_tool_calls=getattr(settings, "RUN_BUDGET_MAX_TOOL_CALLS", None),
        max_input_tokens=getattr(settings, "RUN_BUDGET_MAX_INPUT_TOKENS", None),
        max_output_tokens=getattr(settings, "RUN_BUDGET_MAX_OUTPUT_TOKENS", None),
        max_child_runs=getattr(settings, "RUN_BUDGET_MAX_CHILD_RUNS", None),
        max_seconds=getattr(settings, "RUN_BUDGET_MAX_SECONDS", None),
        max_cost_cny=getattr(settings, "RUN_BUDGET_MAX_COST_CNY", None),
    )
    ledger = RunBudgetLedger(
        budget=budget,
        run_id=run_id,
        deadline=deadline,
        output_reserve_tokens=getattr(
            settings, "RUN_BUDGET_OUTPUT_RESERVE_TOKENS", 1024),
        label=label,
    )
    ledger.set_pricing(
        cny_per_1k_input=getattr(settings, "LLM_PRICE_CNY_PER_1K_INPUT", None),
        cny_per_1k_output=getattr(settings, "LLM_PRICE_CNY_PER_1K_OUTPUT", None),
    )
    return ledger


@dataclass
class PersistenceOutcome:
    """T05：_save_conversation 的明确持久化结果，不再吞异常返回 None。

    history_persisted 表示本渠道要求的权威消息/必要投影已落库；与 AI 回复
    本身的 outcome 相互独立（回复成功但持久化失败是合法组合）。
    """
    history_persisted: bool
    error_code: Optional[str] = None
    error_message: Optional[str] = None


def _stop_managed_processes_for_run(ledger) -> Optional[Dict[str, Any]]:
    """T07 取消清理：终止归属本 run 的受管理进程，返回 confirmed/unknown 证据。

    只有登记过的受管理进程（后台 Popen 等）能被确认停止；同步 subprocess.run
    线程不可取消，调用方必须把这种情况标 unknown，不得宣称 cancelled。
    """
    try:
        from services.sandbox_manager import terminate_managed_processes_for_run
        result = terminate_managed_processes_for_run(getattr(ledger, "run_id", None))
    except Exception as exc:  # noqa: BLE001 - 清理失败必须留痕，不能静默
        ledger.notes.append(f"managed_process_cleanup_error:{exc}")
        return None
    ledger.notes.append(
        "managed_process_cleanup:confirmed={0},unknown={1}".format(
            result.get("confirmed_count", 0), result.get("unknown_count", 0)))
    return result


def _terminal_outcome_from_step(step) -> Optional[Dict[str, Any]]:
    """识别 executor 产出的显式终态 Step，返回统一 outcome dict 或 None（正常步骤）。

    兼容三种来源（旧字段/类型不删，新信息只追加）：
    - step_type == "terminal"：新增终态（超时/轮次/预算耗尽）
    - step_type == "error"：模型/状态错误（保留旧类型，显式化 metadata）
    - step_type == "final" 且 metadata 带 terminal 标记：连续失败熔断
      （保留旧 final，兼容存量客户端与测试）
    """
    md = step.metadata or {}
    if step.step_type == "terminal":
        return {
            "outcome": md.get("outcome") or "failed",
            "error_code": md.get("error_code") or "executor_terminal",
            "retryable": bool(md.get("retryable", True)),
            "terminal": True,
        }
    if step.step_type == "error":
        return {
            "outcome": md.get("outcome") or "failed",
            "error_code": md.get("error_code") or "executor_error",
            "retryable": bool(md.get("retryable", True)),
            "terminal": True,
        }
    if (step.step_type == "final" and md.get("terminal")
            and md.get("outcome") in _TERMINAL_OUTCOMES):
        return {
            "outcome": md["outcome"],
            "error_code": md.get("error_code") or "executor_failure",
            "retryable": bool(md.get("retryable", True)),
            "terminal": True,
        }
    return None


# VFS 文件内容缓存 { path: (content, expiry_timestamp) }
# 避免每次对话都从 COS 重新读取静态文件。
# 注意：TTL 只是兜底；任何写入必须走 invalidate_vfs_cache() 立即失效，
# 否则「刚写进 memory.md，新会话却看不到」会一直复现（M-1）。
_VFS_FILE_CACHE: Dict[str, tuple] = {}  # key="{agent_hash}:{path}"
_VFS_CACHE_TTL = 60  # 缓存存活秒数（仅兜底，写入应立即失效）
_VFS_CACHE_LOCK = threading.Lock()


def _normalize_vfs_cache_path(path: str) -> str:
    """把缓存路径归一成不含前导 / 的形式，统一读写两侧的 key 形态。"""
    return (path or "").replace("\\", "/").strip().lstrip("/")


def _vfs_cache_key(agent_hash: str, path: str) -> str:
    return f"{agent_hash}:{_normalize_vfs_cache_path(path)}"


def invalidate_vfs_cache(agent_hash: Optional[str] = None, path: Optional[str] = None) -> int:
    """立即清除 system prompt 的 VFS 读缓存（写路径调用）。

    M-1 根因：``_VFS_FILE_CACHE`` 只在读路径填充、写路径从不失效，写入
    ``memory.md`` / ``user.md`` 后最长 60s 内新会话仍读到旧内容。本函数由
    ``VirtualFileSystem.echo``（file_write / 画像 / 会话笔记 / 管理 API 写）
    在落盘成功后调用，保证同一进程内下一次读立即拿到新值。

    Args:
        agent_hash: 目标 Agent；为 None 时只按 path 清理。
        path: VFS 路径（如 ``/workspace/agent/memory.md``）；为 None 时清理该
            Agent 的全部缓存。

    Returns:
        实际删除的缓存条数。
    """
    removed = 0
    with _VFS_CACHE_LOCK:
        if path is None:
            if agent_hash:
                prefix = f"{agent_hash}:"
                keys = [k for k in _VFS_FILE_CACHE if k.startswith(prefix)]
            else:
                keys = list(_VFS_FILE_CACHE)
        elif agent_hash:
            keys = [_vfs_cache_key(agent_hash, path)]
        else:
            normalized = _normalize_vfs_cache_path(path)
            keys = [k for k in _VFS_FILE_CACHE if k.split(":", 1)[-1] == normalized]
        for key in keys:
            if _VFS_FILE_CACHE.pop(key, None) is not None:
                removed += 1
    if removed:
        logger.debug(
            "[ChatService] VFS cache invalidated: agent=%s path=%s removed=%s",
            agent_hash, path, removed,
        )
    return removed


@contextmanager
def get_session():
    """SessionLocal 的上下文管理器"""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()

# Agent 初始化提示模板
AGENT_PENDING_PROMPT = """Agent 尚未初始化

此 Agent 正处于待初始化状态，需要完成初始化后才能正常使用。

请通过管理控制台完成 Agent 初始化配置。

初始化完成后，Agent 将能够：
- 读取人格设定（soul.md）
- 配置身份信息（identity.md）
- 存储用户偏好（user.md）
- 管理长期记忆（memory.md）

如果您是管理员，请尽快完成初始化配置。
"""

# 最大历史消息对数
MAX_HISTORY_MESSAGES = 20


def _has_meaningful_content(text: str) -> bool:
    """判断 memory.md 是否有实际内容，跳过纯标题/占位符的空模板。"""
    lines = [l.strip() for l in text.strip().split('\n') if l.strip()]
    if not lines:
        return False
    # 排除纯标题行
    content_lines = [l for l in lines if not l.startswith('#')]
    # 排除仅占位符行
    placeholders = {'暂无记录', '暂无信息', ''}
    content_lines = [l for l in content_lines if l not in placeholders]
    return len(content_lines) > 0


_MEMORY_PRIORITY_NOTE = """【记忆优先级】
长期记忆（/workspace/agent/memory.md）是权威来源；【用户信息】只是用户画像，非权威。
同一事实同时出现在两处时，一律以【长期记忆】为准；服务端已省略【用户信息】中与
长期记忆重复或冲突的条目。不要在两份来源之间自行挑选或猜测。"""


def _prompt_line_key(line: str) -> str:
    """提取一行事实的归一化键，用于跨文件去重。

    ``- 暗号：MEM-A111`` 与 ``- 暗号：MEM-B222`` 视为同一事实键 ``暗号``；
    没有冒号的行则退化为整行文本。标题行不参与去重（保留结构）。
    """
    text = (line or "").strip()
    if not text or text.startswith("#"):
        return ""
    text = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", text).strip()
    for sep in ("：", ":"):
        if sep in text:
            head, _, tail = text.partition(sep)
            head = head.strip()
            if 0 < len(head) <= 40 and tail.strip():
                return head.casefold()
    return text.casefold()


def _dedupe_user_profile(user_content: str, memory_content: str):
    """按「长期记忆优先」去重用户画像，返回 (去重后的画像, 被省略的行)。

    M-2：memory.md 与 user.md 同时含不同事实时，此前两份都注入、服务端不仲裁，
    模型有时答 memory、有时答 user。这里按事实键把画像里已被长期记忆覆盖的
    条目直接省略，再在 prompt 里显式声明优先级，消除模型的自由选择空间。
    """
    if not user_content:
        return user_content, []
    memory_keys = {
        _prompt_line_key(line)
        for line in (memory_content or "").splitlines()
    }
    memory_keys.discard("")
    if not memory_keys:
        return user_content, []

    kept, removed = [], []
    for line in user_content.splitlines():
        key = _prompt_line_key(line)
        if key and key in memory_keys:
            stripped = line.strip()
            if stripped:
                removed.append(stripped)
            continue
        kept.append(line)
    return "\n".join(kept).strip(), removed


def build_time_context_text() -> str:
    """本轮的时间读数（注入到 messages 里的一条 user 消息，不进 system prompt）。

    system prompt 保持静态以便命中前缀缓存；时间在每次准备本轮请求时现采。
    """
    import zoneinfo as _zi
    from datetime import datetime as _dt
    from utils.lunar_date import LunarDate as _LunarDate

    _tz = _zi.ZoneInfo("Asia/Shanghai")
    _now = _dt.now(_tz)
    _naive = _now.replace(tzinfo=None)
    _lc = _LunarDate.from_datetime(_naive)
    _wd = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][_now.weekday()]
    _cn = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
           "十一", "十二"]
    _lc_month = _cn[_lc.lunar_month]
    _lc_day = _lc.lunar_day
    if _lc_day <= 10:
        _lc_day_str = f"初{_cn[_lc_day]}"
    elif _lc_day < 20:
        _lc_day_str = f"十{_cn[_lc_day - 10]}"
    elif _lc_day == 20:
        _lc_day_str = "二十"
    else:
        _lc_day_str = f"廿{_cn[_lc_day - 20]}"
    return (
        f"【时间上下文】时间采样于本轮准备时：{_now.isoformat(timespec='seconds')}[Asia/Shanghai]\n"
        f"当前：{_now.year}-{_now.month:02d}-{_now.day:02d}"
        f"（{_wd}，农历{_lc_month}月{_lc_day_str}） "
        f"{_now.hour:02d}:{_now.minute:02d}；时区 Asia/Shanghai（北京时间）。"
    )


def _format_elapsed(delta) -> str:
    total = int(delta.total_seconds())
    if total < 0:
        total = 0
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {seconds}s"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _aggregate_tool_calls(structured_events: Optional[List[Dict[str, Any]]]):
    """把结构化事件聚合成权威消息里的 ``tool_calls``（R5b 新路径用）。

    形状必须与 classic Web 旧路径（``web_channel_service`` 依据 SSE 事件构造的
    ``tool_calls``）逐字段一致：``{id, name, args, status, result}``，id 用 R3b 已
    贯通的来源 logical call id，不再另造 UUID。工具结果按 id 精确回填；旧流无 id 时
    退回「最近一个未完成的同类调用」，与旧路径的匹配规则相同。
    """
    if not structured_events:
        return None
    calls: List[Dict[str, Any]] = []
    for ev in structured_events:
        role = ev.get("role")
        call_id = ev.get("tool_call_id") or ""
        if role == "assistant" and (ev.get("tool_name") or call_id):
            calls.append({
                "id": call_id or f"legacy-{len(calls)}",
                "name": ev.get("tool_name") or "",
                "args": ev.get("tool_args"),
                "status": "pending",
            })
        elif role == "tool" and (call_id or ev.get("tool_name")):
            matched = next((c for c in calls if call_id and c["id"] == call_id), None)
            if matched is None:
                matched = next(
                    (c for c in reversed(calls)
                     if c["status"] == "pending"
                     and (not ev.get("tool_name") or c["name"] == ev.get("tool_name"))),
                    None,
                )
            if matched is None:
                matched = {
                    "id": call_id or f"legacy-{len(calls)}",
                    "name": ev.get("tool_name") or "",
                    "args": None,
                    "status": "pending",
                }
                calls.append(matched)
            matched["result"] = ev.get("content") or ""
            matched["status"] = "done"
    return calls or None


# ── WebChat DSH 式有序时间线（blocks）──────────────────────────────────────
# 一条 assistant 消息的时间线块按到达顺序排列：
#   {"type": "thinking", "text": ...}
#   {"type": "tool_call", "id": ..., "name": ..., "args": {...}}
#   {"type": "tool_result", "id": ..., "name": ..., "content": "…≤2000 字符"}
#   {"type": "text", "text": ...}
# 仅用于 Web 历史展示（ConversationSession.messages[assistant].blocks），
# 不进 structured_events / ChatHistory 投影，也不影响 LLM 历史转换。
TIMELINE_TOOL_RESULT_MAX_CHARS = 2000


def _timeline_append_text(timeline: List[Dict[str, Any]], text: str) -> None:
    """连续 text 片段合并成一个 text 块（token 流式到达）。"""
    if not text:
        return
    text = str(text)
    if timeline and timeline[-1].get("type") == "text":
        timeline[-1]["text"] = str(timeline[-1].get("text") or "") + text
    else:
        timeline.append({"type": "text", "text": text})


def _timeline_append_thinking(timeline: List[Dict[str, Any]], text: str) -> None:
    """连续 reasoning 片段合并成一个 thinking 块。"""
    if not text:
        return
    text = str(text)
    if timeline and timeline[-1].get("type") == "thinking":
        timeline[-1]["text"] = str(timeline[-1].get("text") or "") + text
    else:
        timeline.append({"type": "thinking", "text": text})


def _timeline_append_tool_call(
    timeline: List[Dict[str, Any]],
    name: Optional[str],
    args: Any,
    call_id: Optional[str],
) -> None:
    if isinstance(args, dict):
        _args: Any = dict(args)
    elif args is None:
        _args = {}
    else:
        _args = str(args)
    timeline.append({
        "type": "tool_call",
        "id": call_id or "",
        "name": name or "",
        "args": _args,
    })


def _timeline_append_tool_result(
    timeline: List[Dict[str, Any]],
    name: Optional[str],
    content: Any,
    call_id: Optional[str],
) -> None:
    """追加 tool_result；按 id（缺失时按最近同名未完成调用）关联 tool_call。"""
    _id = call_id or ""
    _name = name or ""
    matched = None
    if _id:
        for blk in reversed(timeline):
            if blk.get("type") == "tool_call" and (blk.get("id") or "") == _id:
                matched = blk
                break
    if matched is None:
        for blk in reversed(timeline):
            if blk.get("type") != "tool_call":
                continue
            if _id and blk.get("id") and blk.get("id") != _id:
                continue
            if _name and blk.get("name") and blk.get("name") != _name:
                continue
            _mid = blk.get("id") or ""
            if _mid and any(
                b.get("type") == "tool_result" and (b.get("id") or "") == _mid
                for b in timeline
            ):
                continue
            matched = blk
            break
    if matched is not None:
        if not _id:
            _id = matched.get("id") or ""
        if not _name:
            _name = matched.get("name") or ""
    _content = "" if content is None else str(content)
    timeline.append({
        "type": "tool_result",
        "id": _id,
        "name": _name,
        "content": _content[:TIMELINE_TOOL_RESULT_MAX_CHARS],
    })


def _observe_timeline_event(timeline: List[Dict[str, Any]], event: Any) -> None:
    """把 ChatEvent 按到达顺序写入本轮时间线（仅 token/reasoning/tool_call/tool_result）。"""
    if not isinstance(timeline, list) or event is None:
        return
    etype = getattr(event, "type", None)
    _meta = getattr(event, "metadata", None) or {}
    _call_id = _meta.get("tool_call_id") or ""
    if etype == ChatEventType.TEXT:
        _timeline_append_text(timeline, getattr(event, "content", "") or "")
    elif etype == ChatEventType.REASONING:
        _timeline_append_thinking(timeline, getattr(event, "content", "") or "")
    elif etype == ChatEventType.TOOL_CALL:
        _timeline_append_tool_call(
            timeline,
            getattr(event, "tool_name", None),
            getattr(event, "tool_args", None),
            _call_id,
        )
    elif etype == ChatEventType.TOOL_RESULT:
        _result = getattr(event, "tool_result", None)
        if _result is None:
            _result = getattr(event, "content", "") or ""
        _timeline_append_tool_result(
            timeline,
            getattr(event, "tool_name", None),
            _result,
            _call_id,
        )


class NoReplyError(Exception):
    """群聊模式专用：Agent 决定本轮不回复（NO_REPLY）

    由 GroupDispatchService 捕获以跳过本轮。
    """
    def __init__(self, agent_hash: str, group_id: str):
        self.agent_hash = agent_hash
        self.group_id = group_id
        super().__init__(f"Agent {agent_hash} returned NO_REPLY in group {group_id}")


class ChatService:
    """聊天业务服务 - 渠道无关"""

    def __init__(
        self,
        agent_hash: str,
        channel: str = "api",
        session_id: Optional[str] = None,
        session_reset_at: Optional[datetime] = None,
        pre_process_hook: Optional[Callable[[str, Dict, str], Awaitable[Optional[str]]]] = None,
        group_id: Optional[str] = None,
        message_store: Any = None,
        message_store_session: Any = None,
        message_store_session_factory: Optional[Callable[[], Any]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
    ):
        """
        初始化聊天服务

        Args:
            agent_hash: Agent hash（必需）
            channel: 渠道标识（wechat, api, web 等）
            session_id: 会话 ID（wechat_main / web_sess_abc）
            session_reset_at: 会话切割时间（WeChat 新会话用）
            pre_process_hook: 前置钩子 async (channel, meta, text) -> str|None
                              None=继续, ""=静默终止, "文本"=回复并跳过LLM
            group_id: 群组 ID（V2 群聊模式；设置后从 GroupMessage 拉上下文，回复双写）
            message_store: R5b 按请求/channel flag。None=读环境默认（缺省关闭，
                          生产行为不变）；True/False=本次请求显式二选一。
            message_store_session: **请求 session**（由 web 传入）。R5b 新路径在同一
                          事务内写权威 + 投影，不再自建 ``get_session()``。
            message_store_session_factory: 没有请求 session 时的工厂（Runner/内部调用）。
        """
        self.agent_hash = agent_hash
        self.channel = channel
        self.session_id = session_id
        self.session_reset_at = session_reset_at
        self.pre_process_hook = pre_process_hook
        self.group_id = group_id
        # WebChat 模型滑块：本轮显式覆盖（None = 运行时按渠道配置解析）
        self._model_override = model
        self._reasoning_effort_override = reasoning_effort
        self._agent_status = None
        self._user_id = None

        # R5b：单写入边界（flag 二选一；缺省关闭 → 生产默认走旧路径，逐字不变）。
        # 只有在「enabled 且确实拿到请求 session/工厂」时才启用新路径，避免出现
        # 「打开了 flag 却没注入 session」时静默退回旧的跨 session 双写。
        self._message_store_enabled = message_store_enabled(
            channel=channel, request_flag=message_store,
        )
        self._message_store_session = message_store_session
        self._message_store_session_factory = message_store_session_factory
        self._message_store_active = bool(
            self._message_store_enabled
            and (message_store_session is not None
                 or message_store_session_factory is not None)
        )
        self._message_store = MessageStore() if self._message_store_active else None
        if self._message_store_enabled and not self._message_store_active:
            logger.warning(
                "[ChatService] message_store 已开启但未注入 session/factory；"
                "本实例保持旧持久化路径（绝不双写）"
            )

        # 内部组件（group_id 注入到 tools 以支持 /mnt/group/ 路径解析）
        if group_id:
            self.tools = AgentToolsService(agent_hash=agent_hash, group_id=group_id)
        else:
            self.tools = AgentToolsService(agent_hash=agent_hash)
        # GenUI：render_ui 只在 web/mobile 渠道允许；渠道由服务端构造时注入
        try:
            self.tools.channel = channel
        except Exception:
            pass

        # T04：执行授权上下文由本渠道构造（身份/渠道是服务端事实，模型无法影响）。
        # 惰性求值：user_id 是懒加载属性，构造 ChatService 时不应额外打 DB。
        # T07：同一 run 的预算/截止时间随上下文进入 executor，模型/工具/child/
        # 后台任务共用一本账。
        def _execution_context():
            from services.execution_context import build_context
            _ledger = getattr(self, "_run_budget_ledger", None)
            return build_context(
                self.user_id,
                self.agent_hash,
                self.channel or "api",
                session_id=self.session_id,
                deadline=(_ledger.deadline if _ledger is not None else None),
                budget=(_ledger.budget if _ledger is not None else None),
                budget_ledger=_ledger,
            )

        self.executor = AgentExecutor(agent_hash, self.tools,
                                      context_factory=_execution_context)
        self.workspace_root = get_agent_workspace_root(agent_hash)

        self.vfs = VirtualFileSystem(agent_hash=agent_hash)
        self.context = ChatContext(user_id=self.user_id, channel=channel)
        self._history_loaded_from_session = False  # 由 WebChannelService 设置
        # 「重新生成」轮：user 消息已存在于会话（不新增），ChatHistory 投影也不再
        # 写第二行 user（只写本轮 assistant 结果）。普通发送路径保持 False。
        self.skip_user_history_projection = False

        # Session Memory 提取状态追踪
        self._session_memory_lock = asyncio.Lock()
        self._session_memory_initialized: bool = False
        self._session_memory_last_extract_idx: int = 0
        self._session_memory_tool_calls_since: int = 0

        # Reflection 事实核查状态
        self._pending_correction = None  # {short_desc, topic, msg_count, consumed}

        # User Profile 提取状态追踪
        self._user_profile_lock = asyncio.Lock()
        self._user_profile_initialized: bool = False
        self._user_profile_last_extract_idx: int = 0
        self._user_profile_last_extract_time: float = 0
        self._user_profile_tool_calls_since: int = 0

        # T07：本实例最近一次 run 的预算账本（Runner 接入后由 accept_run 的
        # budget_limit 解析结果注入；当前由 chat() 按 config 构造）。
        self._run_budget_ledger: Optional[RunBudgetLedger] = None

    @property
    def is_group_mode(self) -> bool:
        """是否群聊模式（V2）"""
        return bool(self.group_id)

    def _check_agent_status(self) -> str:
        """检查 Agent 状态（懒加载）"""
        if self._agent_status is None:
            with get_session() as db:
                agent = db.query(AgentProfile).filter(AgentProfile.hash == self.agent_hash).first()
                if agent:
                    self._agent_status = agent.status
                else:
                    self._agent_status = "unknown"
        return self._agent_status

    @property
    def user_id(self) -> str:
        """获取所属用户 ID（懒加载）"""
        if self._user_id is None:
            with get_session() as db:
                agent = db.query(AgentProfile).filter(AgentProfile.hash == self.agent_hash).first()
                if agent:
                    self._user_id = str(agent.user_id)
                else:
                    raise ValueError(f"Agent {self.agent_hash} not found")
        return self._user_id

    # -- T07：运行预算 / 截止时间 ------------------------------------------

    def _begin_run_budget(self) -> Optional[RunBudgetLedger]:
        """为本次 chat 运行分配 RunBudget 与 deadline。

        * 已有未结清的账本（Runner 注入 / 测试注入）直接复用，不重复分配；
        * `RUN_BUDGET_ENABLED=false` 时返回 None（旧行为，预算不生效）；
        * 三类预算不混用：这里只建 RunBudget（模型/tool/token/时间/成本），
          群发言轮次与检索重试次数不从这里取。
        """
        existing = getattr(self, "_run_budget_ledger", None)
        if existing is not None and not existing.closed:
            return existing
        # R5c：与 Runner 共用同一构造口径，避免两套预算解析漂移。
        ledger = build_run_budget_ledger(
            getattr(self, "run_id", None),
            deadline=getattr(self, "_run_deadline", None),
            label="chat",
        )
        if ledger is None:
            return None
        self._run_budget_ledger = ledger
        logger.debug(
            "[ChatService] run budget started hash=%s budget=%s deadline=%s",
            self.agent_hash, ledger.budget, ledger.deadline,
        )
        return ledger

    def _spawn_background(self, ledger: Optional[RunBudgetLedger], awaitable, label: str):
        """后台协程必须有来源 run 归属；没有账本时保持旧行为（create_task）。"""
        if ledger is not None and not ledger.closed:
            try:
                return ledger.spawn_background(awaitable, label=label)
            except Exception as exc:  # noqa: BLE001 - 归属失败不得吞掉后台任务
                logger.warning(
                    "[ChatService] background task ownership failed hash=%s label=%s: %s",
                    self.agent_hash, label, exc,
                )
        return asyncio.create_task(awaitable)

    async def chat(
        self,
        user_input: str = None,
        image_url: Optional[str] = None,
        skip_history: bool = False,
        input: Optional[ChatInput] = None,
    ) -> AsyncGenerator[ChatEvent, None]:
        """
        核心 AI 对话方法

        新签名（推荐）：
            chat(input=ChatInput(text=..., attachments=..., meta=...))
        旧签名（兼容，发出 deprecation warning）：
            chat(user_input, image_url, skip_history)

        Yields:
            ChatEvent: 对话事件流
        """
        # 构建 ChatInput（兼容旧签名）
        if input is not None:
            actual = input
        else:
            warnings.warn(
                "ChatService.chat(user_input, image_url, skip_history) is deprecated. "
                "Use chat(input=ChatInput(...)) instead.",
                DeprecationWarning, stacklevel=2
            )
            attachments = []
            if image_url:
                attachments.append(Attachment(type="image", url=image_url))
            actual = ChatInput(
                text=user_input or "",
                attachments=attachments,
                meta={}
            )

        # 图片直通（Q16）：从 attachments 提取主模型可直接消费的图片 URL（多图）。
        # 优先 image_data_url（data:image/...;base64,...，主模型 supports_vision 时由调用方注入），
        # 其次 url 本身是 data:/http(s) 时直接复用；VFS 路径模型取不到，不在此处下发。
        _model_image_urls: List[str] = []
        if image_url:  # 兼容旧签名 chat(user_input, image_url, ...)
            _model_image_urls.append(image_url)
        for _att in (actual.attachments or []):
            if getattr(_att, "type", None) != "image":
                continue
            _du = getattr(_att, "image_data_url", None)
            _u = getattr(_att, "url", None)
            if _du:
                _model_image_urls.append(_du)
            elif _u and str(_u).startswith(("data:", "http://", "https://")):
                _model_image_urls.append(str(_u))
        _deduped_image_urls: List[str] = []
        _seen_image_urls = set()
        for _url in _model_image_urls:
            if _url not in _seen_image_urls:
                _seen_image_urls.add(_url)
                _deduped_image_urls.append(_url)
        _model_image_urls = _deduped_image_urls

        # GenUI：每轮清空卡片上下文；预生成 assistant message_id 供 SSE 与落库对齐
        self._turn_ui_cards = []
        self._ui_cards_seen = 0
        self._turn_message_id = str(uuid.uuid4())
        self.last_assistant_message_id = None
        self.last_assistant_blocks = None
        try:
            if isinstance(getattr(self.tools, "ui_cards", None), list):
                self.tools.ui_cards = []
        except Exception:
            pass

        # T07：接受后立刻为整次任务分配预算与截止时间；contextvar 让后台任务/
        # 子助手/工具都归到同一本账（不是无归属免费任务）。
        _ledger = self._begin_run_budget()
        _cv_token = set_current_budget_ledger(_ledger) if _ledger is not None else None
        _run_outcome: Optional[str] = None

        _req_id = None
        try:
            _chat_t0 = time.time()
            _req_id = track_start(self.agent_hash, self.channel)
            logger.warning(f"[TIMING] chat() start, agent={self.agent_hash}, channel={self.channel}, user_input_len={len(actual.text) if actual.text else 0}")

            # ① 前置钩子
            if self.pre_process_hook:
                result = await self.pre_process_hook(self.channel, actual.meta, actual.text)
                if result is not None:
                    if result == "":
                        return  # 静默终止
                    _run_outcome = "succeeded"
                    yield ChatEvent(
                        type=ChatEventType.TEXT,
                        content=result
                    )
                    yield ChatEvent(
                        type=ChatEventType.DONE,
                        content=result,
                        metadata={"channel": self.channel,
                                  "outcome": "succeeded",
                                  "history_persisted": False}
                    )
                    return

            # ② 检查 Agent 状态
            agent_status = self._check_agent_status()

            # 立即给前端反馈，避免等待 VFS 读取
            yield ChatEvent(type=ChatEventType.PIPELINE, content="🤔 正在准备...")

            if agent_status == "pending":
                # 修正（2026-12-06，实机发现）：原先把「Agent 未初始化」写成
                # outcome=succeeded，前端显示「已完成」、run 账本也记成功；实际是
                # 前置条件不满足、没有回答用户请求。改为 failed + 明确 error_code，
                # 与「失败不假成功」的 T05 契约一致（R3b 的 _FAILED_OUTCOMES 会透传）。
                _run_outcome = "failed"
                yield ChatEvent(
                    type=ChatEventType.TEXT,
                    content=AGENT_PENDING_PROMPT
                )
                yield ChatEvent(
                    type=ChatEventType.DONE,
                    content=AGENT_PENDING_PROMPT,
                    metadata={"channel": self.channel, "agent_status": "pending",
                              "outcome": "failed", "error_code": "agent_not_initialized",
                              "retryable": False, "history_persisted": False}
                )
                return

            # ③ 检查每日配额
            if not PointService.try_deduct(self.user_id):
                _run_outcome = "failed"
                yield ChatEvent(
                    type=ChatEventType.ERROR,
                    error_message="今日对话次数已达上限",
                    metadata={"outcome": "failed", "error_code": "quota_exceeded",
                              "retryable": False, "terminal": True}
                )
                return

            # ④ 构建系统提示词
            _t_build_sp = time.time()
            system_prompt = await self.build_system_prompt()
            logger.warning(f"[TIMING] build_system_prompt: {time.time()-_t_build_sp:.1f}s")

            # ⑤ 加载历史消息
            _t_load_hist = time.time()
            if not skip_history and not self._history_loaded_from_session:
                await self._load_history()
                logger.warning(f"[TIMING] load_history: {time.time()-_t_load_hist:.1f}s, history_len={len(self.context.history)}")
                yield ChatEvent(
                    type=ChatEventType.HISTORY_LOADED,
                    metadata={"count": len(self.context.history)}
                )

            # ⑥ 自动解析引用令牌 [reference:xxx]
            _resolved = await self._resolve_references(actual.text)
            if _resolved != actual.text:
                actual.text = _resolved

            # ⑦ 构建消息列表
            messages = self._build_messages(
                system_prompt, actual.text, image_urls=_model_image_urls,
            )

            # ⑧ 调用 AI 进行对话
            _t_ai = time.time()
            full_response = ""
            # 结构化事件列表（用于 ChatHistory 持久化，区分纯文本 vs 工具调用 vs 工具结果）
            # 每项: {"role": "assistant"|"tool", "content": str, "tool_call_id"?, "tool_name"?, "tool_args"?}
            structured_events: List[Dict[str, Any]] = []
            # T05：记录本流已知终态（首个 failed/partial/cancelled/unknown 生效）。
            terminal_outcome: Optional[Dict[str, Any]] = None
            # L-1：记录本轮失败的工具（含沙箱并发限流），终止 DONE 必须如实反映。
            tool_errors: List[Dict[str, Any]] = []
            # WebChat 有序时间线（仅出参，不塞进 structured_events / ChatHistory）
            timeline: List[Dict[str, Any]] = []
            async for event in self._stream_ai_response(
                    messages, structured_events, tool_errors):
                _observe_timeline_event(timeline, event)
                if event.type == ChatEventType.TEXT:
                    full_response += event.content
                _evt_meta = event.metadata or {}
                if (event.type == ChatEventType.ERROR
                        and _evt_meta.get("terminal")
                        and _evt_meta.get("outcome") in _TERMINAL_OUTCOMES
                        and terminal_outcome is None):
                    terminal_outcome = {
                        "outcome": _evt_meta["outcome"],
                        "error_code": _evt_meta.get("error_code"),
                        "retryable": bool(_evt_meta.get("retryable", True)),
                    }
                yield event
            logger.warning(f"[TIMING] AI response: {time.time()-_t_ai:.1f}s, response_len={len(full_response)}")
            self.last_assistant_blocks = timeline or None

            # ⑧ 保存对话历史
            _t_save = time.time()
            _failed = terminal_outcome is not None
            if _failed:
                # T05：已知失败/部分完成不走正常保存，避免把失败结果写成一次成功对话。
                # 前端此前已收到的部分 token 仍保留在 full_response 里（不删除气泡）。
                history_persisted = False
                _save_error_code = terminal_outcome.get("error_code")
            else:
                _turn_cards = getattr(self, "_turn_ui_cards", None)
                _ui_spec = (_turn_cards[-1].get("spec")
                            if isinstance(_turn_cards, list) and _turn_cards else None)
                if _ui_spec is not None:
                    persistence = self._save_conversation(
                        actual.text, full_response,
                        structured_events=structured_events,
                        meta=actual.meta if actual.meta else None,
                        attachments=actual.attachments if actual.attachments else None,
                        ui=_ui_spec,
                        blocks=timeline,
                    )
                else:
                    persistence = self._save_conversation(
                        actual.text, full_response,
                        structured_events=structured_events,
                        meta=actual.meta if actual.meta else None,
                        attachments=actual.attachments if actual.attachments else None,
                        blocks=timeline,
                    )
                if isinstance(persistence, PersistenceOutcome):
                    history_persisted = bool(persistence.history_persisted)
                    _save_error_code = persistence.error_code
                else:
                    # 兼容旧返回/测试桩：未给出明确结果时按旧行为视为已保存成功。
                    history_persisted = True
                    _save_error_code = None
            logger.warning(f"[TIMING] save_conversation: {time.time()-_t_save:.1f}s")

            # ⑨ 会话记忆后台提取（非阻塞）
            # IM Agent 关闭 session memory（会自我强化："辩论已结束"写入后又读到）
            is_im_agent = (
                self.channel == "group" and not self.group_id
            )
            # T05：失败流不安排无归属的后台任务；正常流行为不变。
            if not _failed and not is_im_agent and settings.SESSION_MEMORY_ENABLED:
                # T07：后台记忆必须是“有来源 run 的任务”，不允许免费隐形。
                self._spawn_background(
                    _ledger, self._maybe_extract_session_memory(), "session_memory")

            # ⑩ 用户画像后台提取（非阻塞）
            if not _failed and getattr(settings, 'USER_PROFILE_ENABLED', True):
                self._spawn_background(
                    _ledger, self._maybe_extract_user_profile(), "user_profile")

            # ⑪ 发送完成事件
            # T05：每次流最多一个终止 DONE；metadata 带 outcome 与 history_persisted，
            #    且绝不把已知错误改成成功。
            _done_meta = {
                "channel": self.channel,
                "outcome": terminal_outcome["outcome"] if _failed else "succeeded",
                "history_persisted": history_persisted,
            }
            if _failed:
                _done_meta["error_code"] = terminal_outcome.get("error_code")
                _done_meta["retryable"] = terminal_outcome.get("retryable", True)
                _done_meta["terminal"] = True
            elif not history_persisted:
                _done_meta["history_write_error"] = _save_error_code or "history_write_failed"
            # L-1：工具侧失败必须可见。属于「平台限流」的还要把 run 终态从
            # succeeded 降为 partial（真机缺陷：6 条并发里 1 条工具被限流，
            # 6 条 run 全记 succeeded，调用方无法区分「答完」与「工具被限流」）。
            if tool_errors:
                _done_meta["tool_errors"] = []
                for _err in tool_errors:
                    # 同一工具在同一轮可能失败多次：去重保序，避免 DONE 体积膨胀
                    if _err in _done_meta["tool_errors"]:
                        continue
                    _done_meta["tool_errors"].append(_err)
            _limit_errors = [e for e in tool_errors
                             if e.get("error_code") in _LIMIT_TOOL_ERROR_CODES]
            if _limit_errors and not _failed:
                _done_meta["outcome"] = "partial"
                _done_meta["error_code"] = _limit_errors[0].get("error_code")
                _done_meta["retryable"] = True
                _done_meta["tool_degraded"] = True
            _run_outcome = _done_meta["outcome"]
            if _ledger is not None:
                # T07：DONE 携带本次 run 的预算快照（追加字段，旧客户端忽略即可）。
                _done_meta["budget"] = _ledger.close(
                    outcome=_done_meta["outcome"],
                    error_code=_done_meta.get("error_code"),
                )
            yield ChatEvent(
                type=ChatEventType.DONE,
                content=full_response,
                metadata=_done_meta
            )

        except Exception as e:
            _run_outcome = "failed"
            track_end(_req_id)
            logger.error(f"[ChatService] chat error: {e}", exc_info=True)
            yield ChatEvent(
                type=ChatEventType.ERROR,
                error_message=str(e),
                metadata={"outcome": "failed", "error_code": "chat_exception",
                          "retryable": True, "terminal": True}
            )
        finally:
            if _ledger is not None:
                # T07：消费者断开/任务被取消 ≠ 已停止。先请求取消，再尽力终止
                # 受管理进程；确认不了的一律标 unknown，绝不宣称 cancelled。
                _exc_type = sys.exc_info()[0]
                _consumer_closed = _exc_type is not None and issubclass(
                    _exc_type, (GeneratorExit, asyncio.CancelledError))
                if _consumer_closed and not _ledger.closed:
                    _ledger.request_cancel("consumer_closed")
                    _cleanup = _stop_managed_processes_for_run(_ledger)
                    if _cleanup is not None and _cleanup.get("unknown_count"):
                        _ledger.mark_cancel_unconfirmed(
                            "managed_process_not_confirmed_stopped")
                    _ledger.close(outcome=_ledger.mark_cancelled())
                elif not _ledger.closed:
                    # 没有走到终止 DONE（异常/静默终止）时不得假装成功。
                    _ledger.close(outcome=_run_outcome or "unknown")
                elif _consumer_closed:
                    # DONE 之后才断开：已经结清，只记录事实，不改终态。
                    _ledger.notes.append("consumer_closed_after_done")
            if _cv_token is not None:
                reset_current_budget_ledger(_cv_token)
            track_end(_req_id)

    async def chat_to_completion(
        self,
        user_input: str = "",
        input: Optional[ChatInput] = None,
        no_reply_check: bool = True,
    ) -> str:
        """
        V2 群聊模式专用：消费 chat() 事件流，返回最终纯文本。

        - 在 group_mode 下：检测 NO_REPLY → raise NoReplyError
        - 否则返回完整回复文本（含 SILENT 由调用方自行判断）
        - 群聊模式下 user_input 通常是触发本轮的"最新消息"；如果不传，
          ChatService 会自己从 GroupMessage 拉历史。
        """
        from models.chat_input import Attachment as _A
        if input is None and user_input:
            input = ChatInput(text=user_input, attachments=[], meta={"group_id": self.group_id} if self.group_id else {})
        elif input is None and not user_input:
            # 群聊模式：可能从历史自动取最近一条作为触发输入
            latest = self._get_latest_group_message()
            if latest:
                input = ChatInput(text=latest, attachments=[], meta={"group_id": self.group_id})

        full_text = ""
        error_msg = None
        try:
            async for event in self.chat(input=input):
                if event.type == ChatEventType.TEXT:
                    full_text += event.content or ""
                elif event.type == ChatEventType.ERROR:
                    error_msg = event.error_message
                elif event.type == ChatEventType.DONE:
                    # DONE 事件携带完整文本
                    if event.content:
                        full_text = event.content
        except NoReplyError:
            raise
        except Exception as e:
            logger.warning(f"[ChatService] chat_to_completion error: {e}", exc_info=True)
            return ""

        if error_msg:
            logger.warning(f"[ChatService] chat_to_completion got ERROR event: {error_msg}")
            return ""

        full_text = (full_text or "").strip()

        # 群聊模式：检测 NO_REPLY
        if no_reply_check and self.is_group_mode:
            from services.group_service import NO_REPLY_MAGIC
            if full_text == NO_REPLY_MAGIC:
                raise NoReplyError(self.agent_hash, self.group_id or "")

        return full_text

    def _get_latest_group_message(self) -> str:
        """V2 群聊：取最新一条非本 Agent 的群消息作为本轮触发输入"""
        try:
            from models.group import GroupMessage
            with get_session() as db:
                msg = (
                    db.query(GroupMessage)
                    .filter(GroupMessage.group_id == self.group_id)
                    .order_by(GroupMessage.created_at.desc())
                    .first()
                )
                if msg:
                    return msg.content or ""
        except Exception as e:
            logger.debug(f"[ChatService] _get_latest_group_message failed: {e}")
        return ""
    async def build_system_prompt(self) -> str:
        """构建系统提示词，优先使用 AgentProfile.system_prompt，否则从 VFS 读取"""

        # 时间不进 system prompt（保持静态以命中前缀缓存），改为在本轮 messages 中注入

        # 1. 优先检查 AgentProfile 中的自定义 system_prompt
        with get_session() as db:
            profile = db.query(AgentProfile).filter(
                AgentProfile.hash == self.agent_hash
            ).first()
            if profile and profile.system_prompt:
                # V2 群聊模式：追加渠道上下文说明
                if self.is_group_mode:
                    return (
                        profile.system_prompt
                        + "\n\n【当前渠道】群组聊天模式（group_id=" + (self.group_id or "") + "）。"
                        "所有传入消息都来自群聊上下文（用户和其他 Agent），请以群聊身份回复。"
                    )
                return profile.system_prompt

        # 2. 回退到 VFS 读取 - 所有文件并行读取
        parts: List[str] = []

        all_paths = [
            "/workspace/agent/soul.md",
            "/workspace/agent/identity.md",
            "/workspace/agent/user.md",
            "/workspace/agent/memory.md",
            "/public/feclaw/index.md",
            "/public/feclaw/principles.md",
            "/public/feclaw/session_management.md",
            "/public/feclaw/image_processing.md",
            "/public/feclaw/skills/INDEX.md",
            "/workspace/agent/skills/INDEX.md",
        ]
        files = await self._read_vfs_files_async(*all_paths)

        soul_content = files.get("/workspace/agent/soul.md")
        identity_content = files.get("/workspace/agent/identity.md")
        user_content = files.get("/workspace/agent/user.md")
        memory_content = files.get("/workspace/agent/memory.md")
        platform_info = files.get("/public/feclaw/index.md")
        principles_content = files.get("/public/feclaw/principles.md")
        session_mgmt = files.get("/public/feclaw/session_management.md")
        image_processing = files.get("/public/feclaw/image_processing.md")
        skills_index = files.get("/public/feclaw/skills/INDEX.md")
        local_skills = files.get("/workspace/agent/skills/INDEX.md")

        # 读取人格设定
        if soul_content:
            parts.append(f"【人格设定】\n{soul_content}")

        # 读取身份配置
        if identity_content:
            parts.append(f"【身份配置】\n{identity_content}")

        # 用户画像（M-2）：不再先于长期记忆注入。若 memory.md 有实质内容，
        # 先按事实键去掉画像里被长期记忆覆盖的条目，稍后在【长期记忆】之后
        # 统一注入，并显式声明「长期记忆优先」。
        effective_user_content = user_content
        if (user_content and memory_content
                and _has_meaningful_content(memory_content)):
            effective_user_content, _profile_omitted = _dedupe_user_profile(
                user_content, memory_content
            )
            if _profile_omitted:
                logger.info(
                    "[ChatService] user.md 中 %d 条事实已由 memory.md 覆盖并省略",
                    len(_profile_omitted),
                )

        # 读取长期记忆（跳过纯标题的空模板）
        if memory_content and _has_meaningful_content(memory_content):
            parts.append(f"【长期记忆】\n{memory_content}")
            # 追加写入指南
            parts.append("""【长期记忆 - 写入指南】
使用 file_write 工具写入 /workspace/agent/memory.md 来维护以下类型的信息：

### 应该保存
- **用户偏好**：称呼、语气偏好、使用习惯
- **重要决策**：选择方案和理由、拒绝的方案
- **修正反馈**：用户纠正你做法的情况（"不是这样"、"别用X"）
- **完成确认**：用户明确认可的策略或方案
- **任务状态**：正在进行中的任务和进展

### 格式建议
使用 markdown 标题分类，按时间顺序追加，不要删除旧内容。

### 不要保存
- 代码或文件路径（从文件系统可读）
- Git 历史（git 命令可查）
- 临时对话状态（会过时）
- 当前消息的逐字记录（对话历史里已有）
""")
        else:
            parts.append("""【长期记忆】
你有长期记忆能力。当你发现需要记住以下类型的信息时，请使用 file_write 工具写入 /workspace/agent/memory.md：
- 用户偏好、重要决策、修正反馈、任务状态
保持简洁，按标题分类，不要保存代码路径或临时对话状态。
""")

        # M-2：memory.md 与 user.md 同时有实质内容时，显式声明长期记忆优先；
        # 画像里的冲突/重复条目已在上面按事实键省略，模型不需要也不应该在
        # 两份来源之间「碰运气」。
        if (memory_content and _has_meaningful_content(memory_content)
                and effective_user_content
                and _has_meaningful_content(effective_user_content)):
            parts.append(_MEMORY_PRIORITY_NOTE)

        # 用户画像：排在【长期记忆】之后注入（非权威来源）。
        if (effective_user_content or "").strip():
            parts.append(f"【用户信息】\n{effective_user_content}")

            # 检查并注入画像摘要
            try:
                from services.user_profile_service import UserProfileService
                if UserProfileService.has_learning_profile(effective_user_content):
                    injection = UserProfileService.build_injection(effective_user_content)
                    if injection:
                        parts.append(injection)
            except Exception as e:
                logger.debug(f"[ChatService] User profile injection skipped: {e}")

        # 会话笔记（自动记录，按需读取）
        session_note_path = "/workspace/agent/session_memory.md"
        # IM Agent 的 session memory 会自我强化（"辩论已结束"写入后又读到），暂时注释
        is_im_agent = (
            self.channel == "group" and not self.group_id
        )
        if not is_im_agent and (self._session_memory_initialized or settings.SESSION_MEMORY_ENABLED):
            parts.append(f"【会话笔记】\n当前会话有自动记录的笔记文件，包含近期重要信息。如需了解会话上下文，请使用 file_read 读取 `{session_note_path}`。")

        # 平台信息
        if platform_info:
            parts.append(f"【平台信息】\n{platform_info}")

        # 工具调用原则（从公共空间读取）
        if principles_content:
            parts.append(f"【重要：工具调用原则】\n{principles_content}")
        else:
            parts.append("""【重要：工具调用原则】
🚨 **必须真实进行 tool call，而不是宣称调用了工具但实际没有。**
1️⃣ **工具结果 > 你的训练记忆**。搜索结果是实时信息，必须基于回答。
2️⃣ 历史中的 [⚠️] 标记可能已过时，重新调用确认。
3️⃣ 如果回复里出现了"我让子Agent干某某事"、"读取文件最新内容"、"保存到错题本"之类的话，但没有对应工具调用，那就是在编造，绝不允许！""")

        # 会话管理提示
        if session_mgmt:
            parts.append(f"【会话管理】\n{session_mgmt}")
        else:
            parts.append("""【会话管理】
你可以使用以下工具管理对话会话：
- list_conversations: 列出用户的所有已保存会话
- load_conversation: 加载指定的历史会话继续对话
- search_sessions: 根据关键词搜索相关会话
当用户想要回顾之前的讨论或切换到其他话题时，主动使用这些工具帮助管理会话。""")

        # 图片处理提示
        if image_processing:
            parts.append(f"【图片处理】\n{image_processing}")
        else:
            parts.append("""【图片处理】
规则1️⃣：**用户没文字、只发图 → 不要分析，只回复"收到图片"等待指示。**
规则2️⃣：**默认 spawn_subagent 用轻量模型（qwen3.6-35b-a3b）。doubao 系列太慢，除非确认极难任务否则禁用。**
规则3️⃣：**预识别提供 {场景/文字/风格/意图} 供参考，但你仍须遵循规则1。**

注意：微信默认图片先发文字后到，所以看到无文字图片时极大概率是用户还在编辑文字。""")

        # 微信渠道 - 长内容输出规则
        if self.channel == "wechat":
            parts.append("""【微信消息 - 长内容输出规则】
微信对复杂的格式（如LaTeX公式${...}$、表格、大段代码、结构化数据）支持不佳。
当涉及以下场景时，默认先将内容写入 VFS MD 文件，用 create_share_link 生成分享链接发送给用户，同时附简短摘要：
- 收集或展示题目列表、练习题答案详解
- 大段公式推导、多行计算过程
- 表格数据、代码片段
- 任何超过 200 字的格式化内容

除非用户明确指定了输出形式（如"直接发"、"计算器"等），否则默认走文件分享路径。""")

        # Skills 系统（按需加载）
        if skills_index:
            parts.append(f"【技能系统】\n{skills_index}")

        # Agent 本地技能（自动从对话中积累）
        if local_skills and len(local_skills) > 50:
            parts.append(f"【个人技能】\n{local_skills}")

        # 说明：此处原有一段每轮系统提示都会执行的 `vs.search("", top_k=3)`
        # （试图用空查询拿“最近索引内容”并拼成【知识库参考】）。`search()` 会先调用
        # `embed(query)`，空查询既产生一次无意义的 embedding 网络调用（每轮都白调、
        # 离线时还可能拖慢系统提示构建），返回的相似度分数对空查询也没有意义。
        # 在 VectorSearchService 提供不依赖 embedding 的“最近索引”能力之前直接移除，
        # 保证每轮系统提示构建不产生任何 embedding 调用。知识库工具
        # （knowledge_search / knowledge_get）仍负责按需检索。

        # 平台能力提示
        parts.append(
            "【平台能力】\n"
            "Markdown 分享链接支持渲染 Mermaid 图表。"
            "当你需要展示思维导图、流程图、时序图、类图等时，"
            "可用 ```mermaid 代码块语法编写，分享后自动渲染为矢量图。"
        )

        return "\n\n".join(parts)
    
    def _read_vfs_file(self, path: str) -> Optional[str]:
        """从 VFS 读取文件内容"""
        try:
            content = self.vfs.cat(path)
            if content and not content.startswith('Error'):
                return content.strip()
        except Exception as e:
            logger.debug(f"[ChatService] VFS read error for {path}: {e}")
        return None

    async def _read_vfs_files_async(self, *paths: str) -> Dict[str, Optional[str]]:
        """并行读取多个 VFS 文件（带 TTL 缓存，key 含 agent_hash 防跨 Agent 泄露）。

        写入路径（``VirtualFileSystem.echo``）会立即调用 ``invalidate_vfs_cache``，
        因此 TTL 只兜底静态内容，不会让刚写好的 memory.md 在新会话里陈旧 60s。
        """
        now = time.time()

        # 先检查缓存（带 agent_hash 前缀，防止不同 Agent 读到对方的文件）
        result = {}
        uncached = []
        for p in paths:
            cache_key = _vfs_cache_key(self.agent_hash, p)
            with _VFS_CACHE_LOCK:
                cached = _VFS_FILE_CACHE.get(cache_key)
                if cached and cached[1] > now:
                    result[p] = cached[0]
                    continue
            uncached.append(p)

        if not uncached:
            return result

        # 只拉取缓存失效的文件
        # 使用统一的 FileStorage 抽象（COS 或 LocalStorage），避免 COS SDK 握手开销
        # 与 httpx 网络下载。key 始终是 _resolve_path 返回的 COS key（如
        # "feclaw/agents/{hash}/..."），FileStorage 内部按存储后端解析到正确路径。
        from services.file_storage import create_file_storage
        storage = create_file_storage()

        async def _read_one(path):
            try:
                cos_key, err = self.vfs._resolve_path(path)
                if err or not cos_key:
                    return (path, None)

                # get_file_content 是同步 IO，放到 executor 避免阻塞事件循环
                loop = asyncio.get_event_loop()
                raw = await loop.run_in_executor(None, storage.get_file_content, cos_key)
                if raw:
                    content = raw.decode("utf-8", errors="ignore").strip()
                    if content:
                        cache_key = _vfs_cache_key(self.agent_hash, path)
                        with _VFS_CACHE_LOCK:
                            _VFS_FILE_CACHE[cache_key] = (content, now + _VFS_CACHE_TTL)
                        return (path, content)
            except Exception as e:
                logger.debug(f"[ChatService] VFS read error for {path}: {e}")
            return (path, None)

        fresh = await asyncio.gather(*[_read_one(p) for p in uncached])
        for path, content in fresh:
            result[path] = content
        return result
    
    async def _load_history(self):
        """从 ChatHistory 表加载对话历史，注入到 ChatContext

        WeChat 渠道过渡期：ChatHistory 为空时 fallback 到 WeChatMessage。
        V2 群聊模式：从 GroupMessage 拉群聊上下文（所有消息标 role=user）。
        """
        try:
            # V2 群聊模式：从 GroupMessage 加载群聊上下文
            if self.is_group_mode:
                await self._load_history_from_group_messages()
                return

            # F3：DB 会话只做「短用」——查完就关，**不在 with 里 await**。
            # 原实现把 WeChat 回退读取（`await`）放在 `with get_session()` 内，
            # 等待期间一直占着连接池的一条连接；后台/并发一多就会排队到
            # pool_timeout（实测 30s），表现为「发出去 30s 没 token」。
            history: Optional[List[Dict[str, Any]]] = None
            with get_session() as db:
                query = db.query(ChatHistory).filter(
                    ChatHistory.user_id == int(self.user_id),
                    ChatHistory.agent_hash == self.agent_hash,
                    ChatHistory.channel == self.channel,
                )
                if self.session_id:
                    query = query.filter(ChatHistory.session_id == self.session_id)
                if self.session_reset_at:
                    query = query.filter(ChatHistory.created_at > self.session_reset_at)

                records = query.order_by(ChatHistory.created_at.asc()).limit(200).all()
                if records:
                    history = []
                    for r in records:
                        # 加载 tool 字段（仅在新版（带 tool_call_id 等）记录时使用）
                        if getattr(r, "tool_call_id", None) or getattr(r, "tool_name", None):
                            rec = {
                                "role": r.role,
                                "content": r.content or "",
                                "tool_call_id": r.tool_call_id,
                                "tool_name": r.tool_name,
                                "tool_args": r.tool_args,
                            }
                        else:
                            rec = {
                                "role": r.role,
                                "content": r.content or "",
                            }
                        _created_at = getattr(r, "created_at", None)
                        if _created_at is not None:
                            try:
                                from datetime import timezone as _tzutc
                                if _created_at.tzinfo is None:
                                    _created_at = _created_at.replace(tzinfo=_tzutc.utc)
                                rec["created_at"] = _created_at.isoformat()
                            except Exception:
                                pass
                        _meta = getattr(r, "meta", None)
                        if isinstance(_meta, dict):
                            if isinstance(_meta.get("ui"), dict):
                                rec["ui"] = _meta["ui"]
                            if isinstance(_meta.get("ui_state"), dict):
                                rec["ui_state"] = _meta["ui_state"]
                        history.append(rec)
            if history is not None:
                self.context.history = history
            elif self.channel == "wechat":
                # 过渡期 fallback：ChatHistory 尚无数据，从 WeChatMessage 读取。
                # 用**新的短会话**，与上面的查询会话完全分开；本函数是纯同步
                # DB 读取（没有 await），所以不会跨 await 持连接。
                with get_session() as db:
                    self._load_history_from_wechat_messages(db)
        except Exception as e:
            logger.debug(f"[ChatService] Failed to load history: {e}")

    async def _load_history_from_group_messages(self):
        """V2 群聊模式：从 GroupMessage 加载群聊上下文

        规则：所有群聊消息（用户/Agent）都标 role=user，让模型把它们视为「环境输入」。
        自己在本群之前的回复通过 session_memory 注入 system prompt。
        """
        try:
            from models.group import GroupMessage
            with get_session() as db:
                records = (
                    db.query(GroupMessage)
                    .filter(GroupMessage.group_id == self.group_id)
                    .order_by(GroupMessage.created_at.asc())
                    .limit(200)
                    .all()
                )
                if not records:
                    self.context.history = []
                    return

                # 加载 sender name 用于消息前缀
                from models.database import AgentProfile as _AP
                sender_hashes = {m.sender_hash for m in records if m.sender_hash}
                agent_rows = db.query(_AP.hash, _AP.name).filter(_AP.hash.in_(sender_hashes)).all() if sender_hashes else []
                hash_to_name = {h: n for h, n in agent_rows if n}

                history = []
                for m in records:
                    content = m.content or ""
                    # 加 sender 前缀便于 Agent 区分
                    if m.sender_type == "user":
                        prefix = "[用户]"
                    elif m.sender_type == "agent":
                        sname = hash_to_name.get(m.sender_hash, m.sender_hash or "?")
                        prefix = f"[Agent {sname}]"
                    else:
                        prefix = f"[{m.sender_type}]"
                    history.append({
                        "role": "user",
                        "content": f"{prefix} {content}".strip(),
                        "_sender_type": m.sender_type,
                        "_sender_hash": m.sender_hash,
                    })
                self.context.history = history
                logger.info(
                    f"[ChatService] Loaded {len(history)} group messages for group={self.group_id}"
                )
        except Exception as e:
            logger.warning(f"[ChatService] Failed to load group history: {e}")
            self.context.history = []

    def _load_history_from_wechat_messages(self, db):
        """WeChat 渠道过渡期 fallback：从 WeChatMessage 读取历史并转换为 ChatHistory 格式。

        F3：保持**同步**（内部没有 await）。调用方在短会话内同步调用，
        不需要为「await 一下其实不挂起」的写法埋单。
        """
        from models.database import WeChatBinding, WeChatMessage
        import re as _re

        binding = db.query(WeChatBinding).filter(
            WeChatBinding.user_id == int(self.user_id),
            WeChatBinding.agent_hash == self.agent_hash,
        ).first()

        if not binding:
            return

        query = db.query(WeChatMessage).filter(
            WeChatMessage.binding_id == binding.id,
            WeChatMessage.agent_hash == binding.agent_hash,
        )
        if self.session_reset_at:
            query = query.filter(WeChatMessage.created_at > self.session_reset_at)

        db_messages = query.order_by(WeChatMessage.created_at.asc()).limit(50).all()

        history = []
        for msg in db_messages:
            if not msg.content or msg.content.startswith("{"):
                continue
            if msg.direction == "received":
                history.append({"role": "user", "content": msg.content})
            elif msg.direction == "sent":
                if msg.content.startswith("[工具调用]") or msg.content.startswith("{"):
                    continue
                content = msg.content
                content = _re.sub(r'</?invoke[^>]*>|</?parameter[^>]*>|🔧\s*执行工具:\s*[\w_]+', '', content).strip()
                history.append({"role": "assistant", "content": content})

        if history:
            self.context.history = history
            logger.info(f"[ChatService] Loaded {len(history)} messages from WeChatMessage fallback")
    
    def _inject_corrections(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """注入未消费的 pending_correction 到最新 user prompt 末尾"""
        if not self._pending_correction or self._pending_correction.get("consumed"):
            return messages

        corr = self._pending_correction
        msgs = list(messages)
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("role") == "user":
                ct = corr.get("topic", "").lower()
                ui = msgs[i].get("content", "")
                is_multimodal = isinstance(ui, list)
                if isinstance(ui, str):
                    ui_lower = ui.lower()
                elif is_multimodal:
                    # 多模态 content：[{type:text,text:...}, {type:image_url,...}, ...]
                    # 只基于 text block 匹配与追加，不把图片块当字符串，也不越过往期
                    # user 消息注入（原实现 else: continue 会改到更早的历史消息）。
                    text_blocks = [
                        b for b in ui
                        if isinstance(b, dict) and b.get("type") == "text"
                    ]
                    ui_lower = " ".join(
                        str(b.get("text", "")) for b in text_blocks
                    ).lower()
                else:
                    continue
                # 空文本守卫：纯图片（无 text block）不能被 `ui_lower in ct` 恒真命中
                if not ui_lower:
                    continue
                # 短 topic 守卫：topic 太短不匹配，避免 "力" 匹配 "努力了"
                if len(ct) <= 2:
                    break
                if ct in ui_lower or ui_lower in ct:
                    reminder = f"\n\n[内部提醒] {corr['short_desc']}"
                    if isinstance(ui, str):
                        msgs[i]["content"] = ui + reminder
                    else:
                        new_blocks = [dict(b) if isinstance(b, dict) else b for b in ui]
                        for b in new_blocks:
                            if isinstance(b, dict) and b.get("type") == "text":
                                b["text"] = str(b.get("text", "")) + reminder
                                break
                        else:
                            new_blocks.insert(0, {"type": "text", "text": reminder.lstrip("\n")})
                        msgs[i]["content"] = new_blocks
                    corr["consumed"] = True
                    logger.info(
                        "[ChatService] Injected pending_correction: topic=%s",
                        corr.get("topic")
                    )
                break
        return msgs

    async def _resolve_references(self, text: str) -> str:
        """自动解析消息中的 [reference:xxx] 引用令牌，替换为实际内容

        边界（T17a）：引用必须仍挂在**存活的**父分享下，且父分享若设了密码
        必须已通过密码校验。父分享过期/撤销/需要密码/路径非法时一律跳过注入
        （fail closed）—— 旧实现直接按 ref_hash 读 ShareReference，会把已撤销
        分享里的内容继续注入模型上下文。
        """
        import re as _re
        refs = _re.findall(r'\[reference:([a-zA-Z0-9]+)\]', text)
        if not refs:
            return text

        try:
            from services.share_service import (
                ShareBoundaryError,
                load_authorized_reference,
            )
        except Exception as e:  # pragma: no cover - 依赖缺失时不影响主对话
            logger.warning(f"[ChatService] Reference resolution unavailable: {e}")
            return text

        try:
            with get_session() as db:
                for ref_hash in set(refs):
                    try:
                        ref = load_authorized_reference(db, ref_hash)
                    except ShareBoundaryError as boundary_err:
                        logger.info(
                            "[ChatService] Reference skipped: ref=%s reason=%s",
                            ref_hash, boundary_err.reason,
                        )
                        continue
                    selected = (ref.get("selected_text") or "").strip()[:2000]
                    if not selected:
                        continue
                    insert = f"\n\n> 📖 引用内容：{selected}"
                    before = (ref.get("context_before") or "")[-150:]
                    after = (ref.get("context_after") or "")[:150]
                    if before or after:
                        ctx = f"...{before}" if before else ""
                        ctx += selected
                        if after:
                            ctx += f"{after}..."
                        insert += f"\n> 📖 上下文（供参考）：{ctx}"
                    text = text + insert
        except Exception as e:
            logger.warning(f"[ChatService] Reference resolution failed: {e}")
        return text

    def _build_messages(
        self,
        system_prompt: str,
        user_input: str,
        image_url: Optional[str] = None,
        image_urls: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """构建消息列表

        历史消息转换规则：
        - role="user" → {"role": "user", "content": ...}
        - role="assistant" + tool_name + tool_call_id → assistant 消息携带 tool_calls（OpenAI 格式）
        - role="assistant"（无工具字段）→ {"role": "assistant", "content": ...}
        - role="tool" → {"role": "tool", "tool_call_id": ..., "name": ..., "content": ...}
        - 旧数据兼容：role="assistant" 且 content 含 "\\n[调用工具: ...]" / "\\n[结果: ...]" 标记时，
          按行解析并拆分为若干条 LLM 消息（一条 assistant + tool_call、若干条 tool）。
        """
        messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]

        # 添加历史消息（按规则转换）
        for h in self.context.history:
            converted = self._convert_history_record(h)
            if converted is None:
                continue
            if isinstance(converted, list):
                messages.extend(converted)
            else:
                messages.append(converted)

        # 本轮时间上下文：历史之后、当前用户消息之前（保持最后一条是真实用户输入）
        _time_text = build_time_context_text()
        try:
            _prev = self.context.history[-1] if self.context.history else None
            _prev_at = _prev.get("created_at") if isinstance(_prev, dict) else None
            if _prev_at is not None:
                import zoneinfo as _zi
                if isinstance(_prev_at, str):
                    _prev_dt = datetime.fromisoformat(_prev_at)
                else:
                    _prev_dt = _prev_at
                _tz = _zi.ZoneInfo("Asia/Shanghai")
                if _prev_dt.tzinfo is None:
                    from datetime import timezone as _tzutc
                    _prev_dt = _prev_dt.replace(tzinfo=_tzutc.utc)
                _time_text += (
                    "\n距上一条消息："
                    + _format_elapsed(datetime.now(_tz) - _prev_dt)
                )
        except Exception:
            pass
        messages.append({"role": "user", "content": _time_text})

        # 添加当前用户消息（多图：每张图一个 image_url block，顺序与请求一致）
        _all_image_urls: List[str] = []
        if image_url:
            _all_image_urls.append(image_url)
        if image_urls:
            _all_image_urls.extend([u for u in image_urls if u])
        if _all_image_urls:
            content_blocks: List[Dict[str, Any]] = [
                {"type": "text", "text": user_input}
            ]
            for _url in _all_image_urls:
                content_blocks.append({
                    "type": "image_url",
                    "image_url": {"url": _url},
                })
            messages.append({
                "role": "user",
                "content": content_blocks,
            })
        else:
            messages.append({"role": "user", "content": user_input})

        messages = self._inject_corrections(messages)
        # 调试：记录完整 LLM 请求体
        _debug = []
        for msg in messages:
            role = msg.get("role", "?")
            content = msg.get("content", "")
            if isinstance(content, str):
                _debug.append(f"[{role}] {content[:500]}")
            elif isinstance(content, list):
                texts = [c.get("text","")[:200] for c in content if isinstance(c, dict)]
                _debug.append(f"[{role}] multimodal: {' | '.join(texts)[:500]}")
        logger.info(f"[LLM_FULL_REQUEST] agent={self.agent_hash} messages={json.dumps(_debug, ensure_ascii=False)[:3000]}")
        return messages

    @staticmethod
    def _ui_choice_blocks(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
        blocks = spec.get("blocks") if isinstance(spec, dict) else None
        out: List[Dict[str, Any]] = []

        def _walk(nodes):
            if not isinstance(nodes, list):
                return
            for n in nodes:
                if not isinstance(n, dict):
                    continue
                if n.get("type") == "choice":
                    out.append(n)
                if isinstance(n.get("children"), list):
                    _walk(n["children"])

        _walk(blocks if isinstance(blocks, list) else [])
        return out

    @staticmethod
    def _ui_fmt_picked(picked: Any) -> str:
        if isinstance(picked, list):
            return ", ".join(str(p) for p in picked)
        return str(picked)

    @staticmethod
    def _ui_option_labels(block: Dict[str, Any], picked: Any) -> str:
        """把选项 value 映射为 label（survey 历史摘要用；找不到时退回 value）。"""
        picks = picked if isinstance(picked, list) else [picked]
        by_val: Dict[str, str] = {}
        opts = block.get("options") if isinstance(block, dict) else None
        if isinstance(opts, list):
            for o in opts:
                if isinstance(o, dict) and o.get("value") is not None:
                    label = o.get("label")
                    by_val[str(o.get("value"))] = str(
                        label if label is not None and label != "" else o.get("value")
                    )
        out: List[str] = []
        for p in picks:
            if p is None:
                continue
            out.append(by_val.get(str(p), str(p)))
        return ", ".join(out)

    @staticmethod
    def _ui_picked_is_correct(block: Dict[str, Any], picked: Any, ui_state: Any) -> Optional[bool]:
        if isinstance(block, dict) and block.get("survey") is True:
            return None
        answer = block.get("answer") if isinstance(block, dict) else None
        if answer is not None:
            picks = picked if isinstance(picked, list) else ([] if picked is None else [picked])
            ans = answer if isinstance(answer, list) else [answer]
            if block.get("multiple") or isinstance(answer, list):
                return {str(x) for x in picks} == {str(x) for x in ans}
            return bool(picks) and str(picks[0]) == str(ans[0])
        return bool(isinstance(ui_state, dict) and ui_state.get("correct"))

    def _ui_reminder_message(
        self, ui: Dict[str, Any], ui_state: Any
    ) -> Optional[Dict[str, Any]]:
        """把卡片 fallback 文本与用户作答状态包装成独立的 system reminder 消息。

        卡片不写进 assistant 历史正文：正文保持模型原样输出，卡片状态只作为
        一条 system 消息注入，避免模型在后续回复里模仿输出卡片文本。
        """
        if not isinstance(ui, dict):
            return None

        fallback = ui.get("fallback")
        if not fallback:
            try:
                from services.genui_service import fallback_text
                fallback = fallback_text(ui)
            except Exception:
                fallback = ""

        status_lines: List[str] = []
        if isinstance(ui_state, dict) and ui_state.get("submitted"):
            picked = ui_state.get("picked", ui_state.get("choice"))
            choices = self._ui_choice_blocks(ui)
            if isinstance(picked, dict) and choices:
                for cb in choices:
                    bid = cb.get("id")
                    if bid not in picked:
                        continue
                    pv = picked[bid]
                    if cb.get("survey") is True:
                        status_lines.append(
                            f"用户选择：{self._ui_option_labels(cb, pv)}"
                        )
                        continue
                    corr = self._ui_picked_is_correct(cb, pv, ui_state)
                    status_lines.append(
                        f"用户选择：{self._ui_fmt_picked(pv)}"
                        f"（{'回答正确' if corr else '回答错误'}）"
                    )
            else:
                cb = choices[0] if choices else {}
                if len(choices) > 1 and isinstance(picked, (str, list)):
                    pvals = picked if isinstance(picked, list) else [picked]
                    for c in choices:
                        vals = {str(o.get("value")) for o in (c.get("options") or [])
                                if isinstance(o, dict)}
                        if all(str(v) in vals for v in pvals):
                            cb = c
                            break
                if isinstance(cb, dict) and cb.get("survey") is True:
                    status_lines.append(
                        f"用户选择：{self._ui_option_labels(cb, picked)}"
                    )
                else:
                    corr = self._ui_picked_is_correct(cb, picked, ui_state)
                    status_lines.append(
                        f"用户选择：{self._ui_fmt_picked(picked)}"
                        f"（{'回答正确' if corr else '回答错误'}）"
                    )
        if not status_lines:
            status_lines.append("用户尚未作答")

        header = (
            "（系统提醒：这张交互卡片已在界面上展示给用户，本条消息只是历史中的"
            "卡片内容与作答状态记录。不要向用户输出【题目卡】/【卡片状态】这类"
            "纯文本；卡片只能通过 render_ui 工具展示。）"
        )
        parts: List[str] = [header]
        if fallback:
            parts.append(str(fallback))
        parts.extend(status_lines)
        return {"role": "system", "content": "\n".join(parts)}

    def _convert_history_record(self, h: Dict[str, Any]):
        """把 ChatHistory 一行转换为 LLM 输入消息（可能返回 1 条或多条 LLM 消息，或 None 跳过）。

        支持：
        1. 新格式：role + (tool_call_id/tool_name/tool_args) 直接转换
        2. 旧格式：role="assistant" 且 content 含 "[调用工具: ...]" / "[结果: ...]" 标记
        """
        role = h.get("role", "")
        content = h.get("content", "") or ""

        if role == "user":
            return {"role": "user", "content": content}

        if role == "tool":
            return {
                "role": "tool",
                "tool_call_id": h.get("tool_call_id") or "",
                "name": h.get("tool_name") or "",
                "content": content,
            }

        if role == "assistant":
            # GenUI：历史记录可能直接带 ui/ui_state，或放在 meta 里
            _ui = h.get("ui")
            _ui_state = h.get("ui_state")
            _h_meta = h.get("meta")
            if _ui is None and isinstance(_h_meta, dict):
                _ui = _h_meta.get("ui")
                if _ui_state is None:
                    _ui_state = _h_meta.get("ui_state")
            # 新格式：携带 tool_call 元数据 → 转为 tool_call 消息
            tool_call_id = h.get("tool_call_id")
            tool_name = h.get("tool_name")
            tool_args = h.get("tool_args")
            if tool_call_id or (tool_name and tool_args is not None):
                if isinstance(tool_args, dict):
                    args_obj = tool_args
                else:
                    try:
                        args_obj = json.loads(tool_args) if tool_args else {}
                    except (json.JSONDecodeError, TypeError):
                        args_obj = {}
                msg: Dict[str, Any] = {
                    "role": "assistant",
                    "content": content or "",
                    "tool_calls": [{
                        "id": tool_call_id or f"call_{int(time.time()*1000)}",
                        "type": "function",
                        "function": {
                            "name": tool_name or "",
                            "arguments": json.dumps(args_obj, ensure_ascii=False),
                        },
                    }],
                }
                return msg

            # 旧格式：content 中含 [调用工具: ...] / [结果: ...] 标记，解析拆分
            if "[调用工具:" in content or "[结果:" in content:
                return self._parse_legacy_assistant_content(content)

            # 普通 assistant 文本：正文原样返回，卡片状态作为独立 system reminder
            if isinstance(_ui, dict):
                reminder = self._ui_reminder_message(_ui, _ui_state)
                if reminder is not None:
                    return [{"role": "assistant", "content": content}, reminder]
            return {"role": "assistant", "content": content}

        # 未知 role：跳过
        return None

    def _parse_legacy_assistant_content(self, content: str):
        """解析旧格式的 assistant content（含 [调用工具: ...] / [结果: ...] 标记）

        拆分为若干条 LLM 消息（可能为空数组）。
        """
        import re as _re
        out: List[Dict[str, Any]] = []
        # 标记模式：
        #   [调用工具: name({"k": "v"})]
        #   [结果: <text>]
        _call_pat = _re.compile(r'\[调用工具:\s*([\w_]+)\((.*?)\)\]', _re.DOTALL)
        _result_pat = _re.compile(r'\[结果:\s*(.*?)\]', _re.DOTALL)
        _marker_pat = _re.compile(r'\[调用工具:.*?\]|\[结果:.*?\]', _re.DOTALL)

        # 逐段切分：纯文本 / 工具调用 / 工具结果
        cursor = 0
        current_text_parts: List[str] = []
        for m in _marker_pat.finditer(content):
            # 段间纯文本先 flush
            between = content[cursor:m.start()]
            current_text_parts.append(between)
            text_so_far = "".join(current_text_parts).strip()
            chunk = m.group(0)
            if chunk.startswith("[调用工具:"):
                cm = _call_pat.match(chunk)
                if cm:
                    fn = cm.group(1)
                    args_str = cm.group(2).strip()
                    try:
                        args_obj = json.loads(args_str) if args_str else {}
                    except json.JSONDecodeError:
                        args_obj = {"_raw": args_str}
                    # 累积的纯文本先 flush 为一条 assistant 消息
                    if text_so_far:
                        out.append({"role": "assistant", "content": text_so_far})
                        current_text_parts = []
                    out.append({
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": f"legacy_{m.start()}",
                            "type": "function",
                            "function": {
                                "name": fn,
                                "arguments": json.dumps(args_obj, ensure_ascii=False),
                            },
                        }],
                    })
                cursor = m.end()
            elif chunk.startswith("[结果:"):
                rm = _result_pat.match(chunk)
                if rm:
                    result_text = rm.group(1).strip()
                    # 工具调用前 flush 过的 assistant 文本不再重复；这里直接续上一条 assistant + tool_call
                    # 因为旧格式是 assistant-text + tool_call + tool_result 的顺序；
                    # 如果最后一条是 assistant tool_call 消息，就用它的 tool_call_id 关联
                    tcid = f"legacy_{m.start()}"
                    if (out and out[-1].get("role") == "assistant"
                            and out[-1].get("tool_calls")):
                        tcid = out[-1]["tool_calls"][0]["id"]
                    out.append({
                        "role": "tool",
                        "tool_call_id": tcid,
                        "name": (out[-1]["tool_calls"][0]["function"]["name"]
                                 if (out and out[-1].get("tool_calls")) else ""),
                        "content": result_text,
                    })
                cursor = m.end()
        # 收尾
        tail = content[cursor:]
        if tail.strip():
            current_text_parts.append(tail)
        if current_text_parts:
            tail_text = "".join(current_text_parts).strip()
            if tail_text:
                out.append({"role": "assistant", "content": tail_text})

        if not out:
            # 没有匹配到任何标记，整段当作 assistant 文本
            return {"role": "assistant", "content": content}
        return out
    
    async def _stream_ai_response(
        self,
        messages: List[Dict[str, Any]],
        structured_events: Optional[List[Dict[str, Any]]] = None,
        tool_errors: Optional[List[Dict[str, Any]]] = None,
    ) -> AsyncGenerator[ChatEvent, None]:
        """流式调用 AI 并处理工具调用

        Args:
            messages: LLM 输入消息列表
            structured_events: 输出参数，按出现顺序记录本轮 AI 输出的结构化事件
                - {role: "assistant", content: str} — 流式文本片段
                - {role: "assistant", content: "", tool_name, tool_args, tool_call_id} — 工具调用
                - {role: "tool", content: str, tool_call_id, tool_name} — 工具结果
                ChatHistory 持久化会按这些事件逐行入库，避免把工具调用/结果混入 assistant 文本。
            tool_errors: 输出参数，收集本轮「失败的」工具结果（L-1）。
                每项 {tool, error_code, retryable}；不改变 tool_result 事件本身，
                供 chat() 在终止 DONE 里如实反映「工具被限流/失败」。
        """
        try:
            # 使用 AgentExecutor 进行对话（支持工具调用）
            response_text = ""
            # 本地缓冲：当遇到工具调用/结果时，把已累积的纯文本 flush 成一行 assistant 记录
            _pending_text_buf: List[str] = []
            if structured_events is None:
                structured_events = []

            def _flush_text_buf():
                """把累积的纯文本片段 flush 成一条 assistant 记录"""
                if _pending_text_buf:
                    txt = "".join(_pending_text_buf)
                    _pending_text_buf.clear()
                    if txt:
                        structured_events.append({
                            "role": "assistant",
                            "content": txt,
                        })

            _executor_kwargs = {}
            if getattr(self, "_model_override", None) is not None:
                _executor_kwargs["model"] = self._model_override
            if getattr(self, "_reasoning_effort_override", None) is not None:
                _executor_kwargs["reasoning_effort"] = self._reasoning_effort_override
            async for step in self.executor.chat_with_tools(
                messages=messages, **_executor_kwargs
            ):
                if step.step_type == "token":
                    # 流式输出文本片段（真正的流式）
                    response_text += step.content
                    _pending_text_buf.append(step.content)
                    yield ChatEvent(
                        type=ChatEventType.TEXT,
                        content=step.content
                    )
                elif step.step_type == "pre_tool":
                    # 工具调用前的思考（仅前端展示，不入库）
                    yield ChatEvent(
                        type=ChatEventType.PRE_TOOL,
                        content=step.content or ""
                    )
                elif step.step_type == "tool_call_arg":
                    # 工具调用参数流（Gen 2 IM Agent 灰度字用）
                    yield ChatEvent(
                        type=ChatEventType.TOOL_CALL_ARG,
                        content=step.content or "",
                        tool_name=step.tool_name or "",
                    )
                elif step.step_type == "tool_call":
                    # 工具调用：先把已累积的纯文本 flush，再追加 tool_call 记录
                    self._session_memory_tool_calls_since += 1
                    _flush_text_buf()
                    _tc_args = step.tool_args if isinstance(step.tool_args, dict) else {}
                    structured_events.append({
                        "role": "assistant",
                        "content": "",
                        "tool_name": step.tool_name,
                        "tool_args": _tc_args,
                        "tool_call_id": step.tool_call_id or "",
                    })
                    # R3b / T05：把 provider/executor 的 stable logical call id
                    # 透传到渠道事件（models/chat.py 的 ChatEvent 无该字段且本轮
                    # 禁止改 models/，故走已有 metadata dict，旧客户端忽略即可）。
                    # 只追加不删旧字段，不覆盖 Step 上的 ToolOutcome metadata。
                    yield ChatEvent(
                        type=ChatEventType.TOOL_CALL,
                        tool_name=step.tool_name,
                        tool_args=step.tool_args,
                        content=step.content or "",
                        metadata={"tool_call_id": step.tool_call_id or ""},
                    )
                elif step.step_type == "tool_result":
                    # 工具结果：追加 role=tool 记录（不混入 response_text 展示给用户）
                    structured_events.append({
                        "role": "tool",
                        "content": step.tool_result or "",
                        "tool_name": step.tool_name,
                        "tool_call_id": step.tool_call_id or "",
                    })
                    # L-1：记录失败工具（含被平台限流的），供终止 DONE 反映真实终态。
                    # 只读取 executor 已给出的结构化 ToolOutcome，不重新靠字符串猜。
                    _md = step.metadata or {}
                    if (tool_errors is not None
                            and _md.get("outcome_status") in ("failed", "unknown")):
                        tool_errors.append({
                            "tool": step.tool_name or "",
                            "error_code": _md.get("error_code") or "tool_error",
                            "retryable": bool(_md.get("retryable", True)),
                        })
                    # GenUI：render_ui 成功时把卡片 spec 透传给渠道层（SSE event: ui）
                    _tool_meta = {
                        "tool_call_id": step.tool_call_id or "",
                        "outcome_status": _md.get("outcome_status"),
                        "error_code": _md.get("error_code"),
                        "retryable": _md.get("retryable"),
                    }
                    _res_text = step.tool_result or ""
                    if (step.tool_name == "render_ui"
                            and _res_text
                            and not _res_text.startswith("Error")):
                        _cards = getattr(self.tools, "ui_cards", None)
                        if isinstance(_cards, list):
                            _seen = getattr(self, "_ui_cards_seen", 0)
                            if _seen < len(_cards):
                                _card = _cards[_seen]
                                self._ui_cards_seen = _seen + 1
                                _turn_cards = getattr(self, "_turn_ui_cards", None)
                                if not isinstance(_turn_cards, list):
                                    _turn_cards = []
                                    self._turn_ui_cards = _turn_cards
                                _turn_cards.append(_card)
                                if isinstance(_card, dict) and isinstance(_card.get("spec"), dict):
                                    # GenUI 内联锚点：卡片应插在「此刻已流出的文本」之后。
                                    # 计数口径为 Unicode 码点（Python len(str)）。
                                    # 同一 dict 对象同时被 _tool_meta["ui"]["spec"] 与
                                    # _turn_cards[-1]["spec"] 引用，一处赋值全部生效。
                                    _card["spec"]["after_chars"] = len(response_text)
                                    _tool_meta["ui"] = {
                                        "ui_id": _card.get("ui_id"),
                                        "spec": _card.get("spec"),
                                    }
                    # R3b / T05：tool_result 同样带上来源 logical call id，
                    # 供 Web / SSE 精确对账到对应 tool_call，不另造 UUID。
                    yield ChatEvent(
                        type=ChatEventType.TOOL_RESULT,
                        tool_name=step.tool_name,
                        tool_result=step.tool_result,
                        content=step.content or "",
                        # L-1：把工具终态透传给渠道层（只追加字段，旧客户端忽略）。
                        metadata=_tool_meta,
                    )
                elif step.step_type in ("error", "terminal", "final"):
                    # T05：真正处理 error / terminal step 并向上传递；
                    # 也不再把「带失败终态的 final」当成正常文本。
                    _term = _terminal_outcome_from_step(step)
                    if _term is not None:
                        yield ChatEvent(
                            type=ChatEventType.ERROR,
                            error_message=step.content or "",
                            metadata=_term,
                        )
                    elif (step.step_type == "final"
                          and step.content and step.content.strip()):
                        # 正常成功 final（如 SmartRouter direct_reply）：保持旧行为
                        response_text += step.content
                        _pending_text_buf.append(step.content)
                        yield ChatEvent(
                            type=ChatEventType.TEXT,
                            content=step.content
                        )
                elif step.step_type == "keepalive":
                    # 工具执行心跳，透传给前端
                    yield ChatEvent(
                        type=ChatEventType.KEEPALIVE,
                        content=step.content or ""
                    )
                elif step.step_type == "pipeline":
                    # 流水线状态更新（SmartRouter/预取等）
                    yield ChatEvent(
                        type=ChatEventType.PIPELINE,
                        content=step.content,
                        metadata=step.metadata
                    )
                elif step.step_type == "search_progress":
                    # 搜索结果的流式内容
                    yield ChatEvent(
                        type=ChatEventType.SEARCH_PROGRESS,
                        content=step.content,
                        metadata=step.metadata
                    )
                elif step.step_type == "reasoning":
                    # 深度思考推理过程
                    yield ChatEvent(
                        type=ChatEventType.REASONING,
                        content=step.content
                    )

            # 收尾：把最后未 flush 的纯文本追加为一行 assistant 记录
            _flush_text_buf()

            # 注意：DONE 事件由 chat() 方法统一发送，避免重复

        except Exception as e:
            logger.error(f"[ChatService] AI response error: {e}", exc_info=True)
            yield ChatEvent(
                type=ChatEventType.ERROR,
                error_message=str(e),
                metadata={"outcome": "failed", "error_code": "stream_exception",
                          "retryable": True, "terminal": True}
            )
    
    @staticmethod
    def _ui_target_event_index(events: Optional[List[Dict[str, Any]]]) -> int:
        """GenUI：选择最后一条 assistant 结构化事件承载 ui meta（无则最后一条）。"""
        if not events:
            return -1
        last_asst = -1
        for i, ev in enumerate(events):
            if ev.get("role") == "assistant":
                last_asst = i
        return last_asst if last_asst >= 0 else len(events) - 1

    def _save_conversation(self, user_input: str, response: str,
                           structured_events: Optional[List[Dict[str, Any]]] = None,
                           meta: Optional[Dict] = None,
                           attachments: Optional[List] = None,
                           ui: Optional[Dict[str, Any]] = None,
                           blocks: Optional[List[Dict[str, Any]]] = None) -> PersistenceOutcome:
        """保存对话记录到内存和数据库（V2：群聊模式双写到 GroupMessage + ChatHistory）

        Args:
            user_input: 用户输入文本
            response: 拼装后的 assistant 纯文本（用于群聊展示 & 兼容老代码）
            structured_events: AI 本轮的结构化事件列表，每条对应一行 ChatHistory：
                - {"role": "assistant", "content": "..."} — 纯文本片段
                - {"role": "assistant", "content": "", "tool_name", "tool_args", "tool_call_id"} — 工具调用
                - {"role": "tool", "content": "...", "tool_call_id", "tool_name"} — 工具结果
                若为空，回退到旧逻辑（单条 assistant + 混入工具标记的文本）。

        Returns:
            T05：返回 PersistenceOutcome(history_persisted, error_code, error_message)。
            DB 异常不再被吞成 None；调用方据此在 DONE.metadata 里给出真实
            history_persisted=false。正常路径的写入行数/顺序完全不变。
        """

        _ui_payload = ui if isinstance(ui, dict) else None
        _ui_msg_id = None
        _ui_assistant_meta = None
        if _ui_payload is not None:
            _ui_msg_id = getattr(self, "_turn_message_id", None) or str(uuid.uuid4())
            self.last_assistant_message_id = _ui_msg_id
            _ui_assistant_meta = dict(meta or {})
            _ui_assistant_meta["ui"] = _ui_payload
            _ui_assistant_meta["message_id"] = _ui_msg_id

        # 保存到内存：把 user 消息和 structured_events 全部按顺序追加
        self.context.history.append({"role": "user", "content": user_input})
        if structured_events:
            for ev in structured_events:
                self.context.history.append(dict(ev))
        else:
            # 兼容旧调用：回退到单条 assistant + response 文本
            self.context.history.append({"role": "assistant", "content": response})

        # 限制历史长度
        if len(self.context.history) > 200 * 2:
            self.context.history = self.context.history[-200 * 2:]

        # 自动触发消息压缩（token估算超过阈值时）
        total_est = sum(
            estimate_tokens(msg.get("content", ""))
            for msg in self.context.history
        )

        if total_est > settings.COMPACTION_MAX_TOKENS:
            from services.message_compactor import MessageCompactor
            compactor = MessageCompactor(max_tokens=settings.COMPACTION_MAX_TOKENS)
            self.context.history = compactor.l2_shear(self.context.history)
            self.context.history = compactor.l3_micro_compact(self.context.history)
            total_est = sum(
                estimate_tokens(msg.get("content", ""))
                for msg in self.context.history
            )
            if total_est > settings.COMPACTION_MAX_TOKENS:
                self.context.history = compactor.l4_context_crash(self.context.history)

        # wechat_msg_id 从 meta JSON 派生
        _wx_msg_id = None
        if meta and "wechat_metadata" in meta:
            _wx_msg_id = meta["wechat_metadata"].get("msg_id")

        # 序列化 attachments（image_data_url 仅进模型、不入库，避免把 base64 大字段写进 ChatHistory）
        _attachments_json = None
        if attachments:
            _attachments_json = [
                a.dict(exclude={"image_data_url"}) if hasattr(a, 'dict') else a
                for a in attachments
            ]

        # V2 群聊模式：双写 GroupMessage + ChatHistory
        if self.is_group_mode:
            _group_ok = self._save_conversation_group_mode(
                user_input, response, structured_events,
                meta, attachments, _attachments_json
            )
            return PersistenceOutcome(
                history_persisted=bool(_group_ok),
                error_code=None if _group_ok else "history_write_failed",
                error_message=None if _group_ok else "群聊模式双写失败",
            )

        # R5b：classic Web 新路径 —— 同一请求 session 内、经唯一 MessageStore 边界写
        # assistant 批的「权威聚合一条 + 逐事件必要投影」，不再自建 get_session()。
        # 群聊已在上面返回（R5 范围明确排除群），故此处只会是单聊。
        if getattr(self, "_message_store_active", False):
            return self._save_conversation_message_store(
                user_input, response, structured_events, meta, ui=_ui_payload,
                blocks=blocks,
            )

        # 单聊模式：保存到数据库（ChatHistory 表）
        try:
            with get_session() as db:
                user_msg = ChatHistory(
                    user_id=int(self.user_id),
                    agent_hash=self.agent_hash,
                    role="user",
                    content=user_input,
                    channel=self.channel,
                    session_id=self.session_id,
                    meta=meta,
                    attachments=_attachments_json,
                    wechat_msg_id=_wx_msg_id,
                )
                if not getattr(self, "skip_user_history_projection", False):
                    db.add(user_msg)

                if structured_events:
                    # 多行写入：每条结构化事件对应一行 ChatHistory
                    _ui_target = (self._ui_target_event_index(structured_events)
                                  if _ui_assistant_meta is not None else -1)
                    for _i, ev in enumerate(structured_events):
                        _role = ev.get("role", "assistant")
                        _ev_meta = _ui_assistant_meta if _i == _ui_target else meta
                        db.add(ChatHistory(
                            user_id=int(self.user_id),
                            agent_hash=self.agent_hash,
                            role=_role,
                            content=ev.get("content", "") or "",
                            tool_call_id=ev.get("tool_call_id") or None,
                            tool_name=ev.get("tool_name") or None,
                            tool_args=ev.get("tool_args") or None,
                            channel=self.channel,
                            session_id=self.session_id,
                            meta=_ev_meta,
                        ))
                else:
                    # 兼容旧调用：单条 assistant 行（含工具标记的文本）
                    db.add(ChatHistory(
                        user_id=int(self.user_id),
                        agent_hash=self.agent_hash,
                        role="assistant",
                        content=response,
                        channel=self.channel,
                        session_id=self.session_id,
                        meta=(_ui_assistant_meta if _ui_assistant_meta is not None else meta),
                    ))

                db.commit()
                logger.debug(
                    f"[ChatService] Saved conversation: user_id={self.user_id}, "
                    f"agent_hash={self.agent_hash}, "
                    f"structured_events={len(structured_events) if structured_events else 0}"
                )
            return PersistenceOutcome(history_persisted=True)
        except Exception as e:
            # T05：不再吞异常返回 None；返回明确未持久化结果。
            logger.warning(f"[ChatService] Failed to save conversation to database: {e}")
            return PersistenceOutcome(
                history_persisted=False,
                error_code="history_write_failed",
                error_message=str(e),
            )

    def _save_conversation_message_store(
        self,
        user_input: str,
        response: str,
        structured_events: Optional[List[Dict[str, Any]]],
        meta: Optional[Dict],
        ui: Optional[Dict[str, Any]] = None,
        blocks: Optional[List[Dict[str, Any]]] = None,
    ) -> PersistenceOutcome:
        """R5b：assistant 批经唯一 MessageStore 边界落库（请求 session、单一事务）。

        * **权威**（``ConversationSession.messages``）：仍是**聚合一条** assistant 消息
          （content=本轮完整回复，tool_calls 由结构化事件聚合），形状与旧路径一致。
        * **必要投影**（``ChatHistory``）：逐结构化事件一行（assistant 文本 / 工具调用 /
          工具结果），字段语义与旧 ``_save_conversation`` 完全一致；用户行由 web 在
          流开始前写，**这里不再写第二行**（否则就是双写）。
        * 失败不伪装成功：CAS 耗尽→``revision_conflict``；投影/提交失败→
          ``history_write_failed``，两者都 ``history_persisted=False`` 且整笔回滚。
        """
        _ui_payload = ui if isinstance(ui, dict) else None
        if _ui_payload is not None:
            assistant_message_id = (getattr(self, "_turn_message_id", None)
                                    or str(uuid.uuid4()))
            self.last_assistant_message_id = assistant_message_id
        else:
            assistant_message_id = str(uuid.uuid4())
        _ui_assistant_meta = None
        if _ui_payload is not None:
            _ui_assistant_meta = dict(meta or {})
            _ui_assistant_meta["ui"] = _ui_payload
            _ui_assistant_meta["message_id"] = assistant_message_id
        authority = [
            MessageRecord(
                role="assistant",
                content=response or "",
                tool_calls=_aggregate_tool_calls(structured_events),
                message_id=assistant_message_id,   # 稳定 id，冲突重试复用同一 ID
                ui=_ui_payload,
                # WebChat 有序时间线（无 blocks 的旧消息不写该字段）
                blocks=list(blocks) if blocks else None,
            )
        ]
        _events = list(structured_events or [])
        _ui_target = (self._ui_target_event_index(_events)
                      if _ui_assistant_meta is not None else -1)
        projections = [
            MessageRecord(
                role=ev.get("role", "assistant"),
                content=ev.get("content", "") or "",
                tool_call_id=ev.get("tool_call_id") or None,
                tool_name=ev.get("tool_name") or None,
                tool_args=ev.get("tool_args") or None,
                meta=(_ui_assistant_meta if i == _ui_target else meta),
            )
            for i, ev in enumerate(_events)
        ]
        if not projections:
            # 兼容旧调用：无结构化事件时，投影为「单条 assistant 行」（含工具标记文本）。
            # 附件在旧路径挂在 user 行上（由 web 写），assistant 行不带附件 —— 保持一致。
            projections = [
                MessageRecord(
                    role="assistant",
                    content=response or "",
                    meta=(_ui_assistant_meta if _ui_assistant_meta is not None else meta),
                )
            ]

        try:
            result = self._message_store.append_with_retry(
                self._message_store_session_factory,
                session=self._message_store_session,
                session_id=self.session_id,
                authority=authority,
                projections=projections,
                # 投影渠道用本渠道（classic 会话 channel 列为空，渠道在 topic 前缀）。
                channel=self.channel,
                max_attempts=int(getattr(self, "_message_store_max_attempts", 5)),
            )
        except (RevisionConflict, MessageStoreConflictExhausted) as exc:
            # 409 领域信号：不静默覆盖，也不宣称已保存。
            logger.warning(f"[ChatService] 会话追加 revision 冲突（未保存）: {type(exc).__name__}")
            return PersistenceOutcome(
                history_persisted=False,
                error_code="revision_conflict",
                error_message=type(exc).__name__,
            )
        except Exception as exc:  # noqa: BLE001 —— 不吞成成功（含 MessageStoreError）
            logger.warning(
                f"[ChatService] MessageStore 写入失败（history_persisted=false）: "
                f"{type(exc).__name__}"
            )
            return PersistenceOutcome(
                history_persisted=False,
                error_code="history_write_failed",
                error_message=type(exc).__name__,   # 只回类名，不回显异常文本 / 凭证
            )

        logger.debug(
            f"[ChatService] MessageStore saved: user_id={self.user_id}, "
            f"agent_hash={self.agent_hash}, projections={len(projections)}, "
            f"attempts={result.attempts}"
        )
        return PersistenceOutcome(
            history_persisted=bool(result.history_persisted),
            error_code=result.error_code,
            error_message=result.error_message,
        )

    def _save_conversation_group_mode(
        self,
        user_input: str,
        response: str,
        structured_events: Optional[List[Dict[str, Any]]] = None,
        meta: Optional[Dict] = None,
        attachments: Optional[List] = None,
        _attachments_json: Optional[List] = None,
    ) -> bool:
        """V2 群聊模式双写：GroupMessage（群可见）+ ChatHistory（个人历史）

        注意：
        - 工具调用结果只写 ChatHistory（个人历史），不写 GroupMessage
        - Agent 的回复写 GroupMessage 让所有群成员可见

        Returns:
            T05：返回 True 仅当双写 commit 成功；异常时返回 False，
            由 _save_conversation 转成 history_persisted=false。
        """
        import uuid as _uuid
        try:
            from models.group import GroupMessage
            with get_session() as db:
                # 1. Agent 回复写入 GroupMessage（群可见）
                # 注意：user_input 是触发本轮的最新消息——GroupMessage 已由 GroupDispatch 写入，
                # 这里只追加 Agent 的回复。
                if response:
                    reply_mentions = []
                    try:
                        import re as _re
                        at_names = _re.findall(r'@(\S+)', response)
                        if at_names:
                            # 查群成员名→hash 映射
                            from models.group import GroupMember as _GM
                            from models.database import AgentProfile as _AP
                            members = db.query(_GM).filter(
                                _GM.group_id == self.group_id,
                                _GM.agent_hash != '',
                            ).all()
                            agent_hashes = [m.agent_hash for m in members]
                            agent_rows = db.query(_AP.hash, _AP.name).filter(
                                _AP.hash.in_(agent_hashes)
                            ).all() if agent_hashes else []
                            name_to_hash = {n: h for h, n in agent_rows if n}
                            for n in at_names:
                                h = name_to_hash.get(n)
                                if h and h not in reply_mentions and h != self.agent_hash:
                                    reply_mentions.append(h)
                    except Exception:
                        pass

                    agent_msg = GroupMessage(
                        id=str(_uuid.uuid4()),
                        group_id=self.group_id,
                        sender_type="agent",
                        sender_hash=self.agent_hash,
                        content=response,
                        message_type="text",
                        attachments=None,
                        mentions=reply_mentions,
                        round=0,
                        created_at=datetime.utcnow(),
                    )
                    db.add(agent_msg)

                # 2. 工具调用结果/上下文写入 ChatHistory（个人历史）
                # user 消息（触发本轮的输入）
                user_msg = ChatHistory(
                    user_id=int(self.user_id),
                    agent_hash=self.agent_hash,
                    role="user",
                    content=user_input,
                    channel=self.channel,
                    session_id=self.session_id,
                    meta={**(meta or {}), "group_id": self.group_id},
                    attachments=_attachments_json,
                )
                db.add(user_msg)

                # 3. assistant / tool 消息：按结构化事件逐行写入
                if structured_events:
                    for ev in structured_events:
                        _role = ev.get("role", "assistant")
                        db.add(ChatHistory(
                            user_id=int(self.user_id),
                            agent_hash=self.agent_hash,
                            role=_role,
                            content=ev.get("content", "") or "",
                            tool_call_id=ev.get("tool_call_id") or None,
                            tool_name=ev.get("tool_name") or None,
                            tool_args=ev.get("tool_args") or None,
                            channel=self.channel,
                            session_id=self.session_id,
                            meta={**(meta or {}), "group_id": self.group_id},
                        ))
                else:
                    # 兼容旧调用：单条 assistant 行
                    db.add(ChatHistory(
                        user_id=int(self.user_id),
                        agent_hash=self.agent_hash,
                        role="assistant",
                        content=response,
                        channel=self.channel,
                        session_id=self.session_id,
                        meta={**(meta or {}), "group_id": self.group_id},
                    ))

                db.commit()
                logger.debug(
                    f"[ChatService] Group-mode dual-write: group={self.group_id} "
                    f"agent={self.agent_hash} response_len={len(response)} "
                    f"structured_events={len(structured_events) if structured_events else 0}"
                )

                # 4. WS push 通知（fire-and-forget）
                if response:
                    try:
                        import asyncio as _aio
                        # R11b：只依赖通知端口；端口未注册时安全降级（不推送）。
                        notifier = get_client_notifier()
                        if notifier is None:
                            logger.warning(
                                "[ChatService] WS 通知端口未注册，跳过群消息推送 "
                                f"group={self.group_id}"
                            )
                        else:
                            push_payload = {
                                "type": "group_message",
                                "group_id": self.group_id,
                                "sender_type": "agent",
                                "sender_hash": self.agent_hash,
                                "content": response,
                                "timestamp": int(__import__('time').time()),
                            }
                            # 在事件循环中调度
                            try:
                                loop = _aio.get_event_loop()
                                loop.create_task(notifier.send(push_payload))
                            except Exception:
                                pass
                    except Exception:
                        pass
            return True
        except Exception as e:
            logger.warning(f"[ChatService] Group-mode save failed: {e}", exc_info=True)
            return False

    async def _maybe_extract_session_memory(self):
        """后置钩子：会话记忆提取（非阻塞，后台执行）"""
        async with self._session_memory_lock:
            try:
                from services.session_memory_service import SessionMemoryService

                svc = SessionMemoryService(agent_hash=self.agent_hash)

                # 检查是否已初始化
                if not self._session_memory_initialized:
                    self._session_memory_initialized = svc.is_memory_initialized()

                # 阈值判断
                decision = svc.should_extract(
                    messages=self.context.history,
                    is_initialized=self._session_memory_initialized,
                    last_extract_msg_index=self._session_memory_last_extract_idx,
                    tool_calls_since=self._session_memory_tool_calls_since,
                )

                if not decision["should_extract"]:
                    logger.debug(
                        "[ChatService] Session memory extraction skipped: %s",
                        decision["reason"]
                    )
                    return

                logger.info(
                    "[ChatService] Triggering session memory extraction: %s",
                    decision["reason"]
                )

                # 执行提取
                success = await svc.extract(self.context.history)

                if success:
                    self._session_memory_initialized = True
                    self._session_memory_last_extract_idx = len(self.context.history)
                    self._session_memory_tool_calls_since = 0
                    # 触发蒸馏检查
                    await svc.maybe_distill_to_longterm(self.context.history)
                    # 触发 Reflection 事实核查
                    asyncio.create_task(self._run_reflection(self.context.history))
                    logger.info("[ChatService] Session memory extraction completed successfully")
                else:
                    self._session_memory_tool_calls_since = 0
                    logger.warning("[ChatService] Session memory extraction failed")

            except Exception as e:
                self._session_memory_tool_calls_since = 0
                logger.error("[ChatService] Session memory extraction error: %s", e, exc_info=True)

    async def _run_reflection(self, messages):
        """在 Session Memory 提取成功后，异步触发 Reflection 事实核查"""
        try:
            from services.reflection_service import ReflectionService

            previous_correction = (
                self._pending_correction["short_desc"]
                if self._pending_correction else None
            )
            result = await ReflectionService.check_session_memory(messages, previous_correction)

            current_count = len(messages)

            # 覆盖策略：只有新结果消息更多才覆盖旧的 pending
            if self._pending_correction and current_count <= self._pending_correction.get("msg_count", 0):
                logger.debug(
                    "[ChatService] Reflection result discarded: "
                    "current msg_count=%d <= pending msg_count=%d",
                    current_count, self._pending_correction["msg_count"]
                )
                return

            logger.info(
                "[ChatService] Reflection result: %s",
                json.dumps({k: v for k, v in result.items() if k != "detail"}, ensure_ascii=False)
            )

            if result.get("has_errors"):
                self._pending_correction = {
                    "short_desc": result["short_desc"],
                    "topic": result["topic"],
                    "msg_count": current_count,
                    "consumed": False,
                }
                logger.info(
                    "[ChatService] Reflection found error: topic=%s, short_desc=%s",
                    result.get("topic"), result.get("short_desc")
                )
            else:
                if self._pending_correction:
                    logger.info(
                        "[ChatService] Reflection cleared previous pending_correction (topic=%s)",
                        self._pending_correction.get("topic")
                    )
                self._pending_correction = None

        except Exception as e:
            logger.error("[ChatService] Reflection error: %s", e, exc_info=True)

    async def _maybe_extract_user_profile(self):
        """后置钩子：用户画像提取（非阻塞，后台执行）"""
        async with self._user_profile_lock:
            try:
                from services.user_profile_service import UserProfileService

                svc = UserProfileService(agent_hash=self.agent_hash)

                # 检查是否已初始化
                if not self._user_profile_initialized:
                    self._user_profile_initialized = svc.is_profile_initialized()

                # 阈值判断
                decision = UserProfileService.should_extract(
                    messages=self.context.history,
                    is_initialized=self._user_profile_initialized,
                    last_extract_msg_index=self._user_profile_last_extract_idx,
                    last_extract_time=self._user_profile_last_extract_time,
                    tool_calls_since=self._user_profile_tool_calls_since,
                )

                if not decision["should_extract"]:
                    reason = decision.get("reason", "")
                    if "消息不足" in reason:
                        logger.debug(
                            "[ChatService] User profile extraction skipped: %s",
                            reason
                        )
                    else:
                        logger.info(
                            "[ChatService] User profile extraction skipped: %s",
                            reason
                        )
                    return

                logger.info(
                    "[ChatService] Triggering user profile extraction: %s",
                    decision["reason"]
                )

                # 执行提取
                success = await svc.extract(self.context.history)

                if success:
                    self._user_profile_initialized = True
                    self._user_profile_last_extract_idx = len(self.context.history)
                    self._user_profile_last_extract_time = time.time()
                    self._user_profile_tool_calls_since = 0
                    logger.info("[ChatService] User profile extraction completed successfully")
                else:
                    self._user_profile_tool_calls_since = 0
                    logger.info("[ChatService] User profile extraction finished (no changes or LLM decided no update needed)")

            except Exception as e:
                self._user_profile_tool_calls_since = 0
                logger.error("[ChatService] User profile extraction error: %s", e, exc_info=True)

    # ========== 会话消息分页 API（P1-C-4 私聊消息分页） ==========
    #
    # 历史：`load_recent_history`（原 cap 200，按时间升序拉所有历史）是早期
    # 给 AI context 用的内部分页接口，对外暴露的 `GET /api/chat/sessions/{id}`
    # 端点则是一次性 JSON 反序列化所有 messages。
    #
    # 问题（fix P1-C-4）：
    # - 会话长达数千条时，一次性返 JSON 体积大，移动端 hydrate 慢、内存压力高
    # - 前端应改为"按需 cursor 分页"——首屏拉最新 N 条 + 滚动到底再拉更早
    # - 这里新增 `get_messages_paginated`，前端新增 GET 端点；
    #   `load_recent_history`（若未来再有人用）保持原行为，仅加 deprecation 注释。
    #
    # 语义（与 routers/group.py:317-333 对齐）：
    # - `before` 缺：返最新 `limit` 条（newest-first 后转 oldest-first 返回）
    # - `before` 给：返 `timestamp < before` 中最新 `limit` 条
    # - 始终按时序正序（oldest → newest）返回，方便前端 prepend

    @staticmethod
    def get_messages_paginated(
        session_id: str,
        user_id: int,
        before: Optional[datetime] = None,
        limit: int = 30,
    ) -> List[Dict[str, Any]]:
        """Cursor 分页拉取私聊会话消息。

        Args:
            session_id: 会话 ID
            user_id: 当前用户 ID（鉴权 + 防越权）
            before: 仅返此时间戳之前的消息（ISO 8601 或 datetime）。
                    缺省/None 表示从最新向前取。
            limit: 上限，默认 30，硬上限 200（与群聊保持一致）。

        Returns:
            消息 dict 列表（oldest → newest），每条含
            `role/content/timestamp` + 可选 `images/files/tool_calls`。
            会话不存在或不属于当前用户时返回空列表（不抛错，由 router 决定 404）。

        实现要点：
        - 数据源：ConversationSession.messages (TEXT/JSON)
        - 时间戳字段：消息自身 `timestamp` 字段（ISO 8601 字符串）。
          老消息可能没有 `timestamp`（fallback：视为会话 updated_at）。
        - 不修改数据库，纯读。
        """
        # 1) 防御性 limit 截断 —— 与 group.py Query 行为一致（上限 200）
        try:
            safe_limit = int(limit) if limit is not None else 30
        except (TypeError, ValueError):
            safe_limit = 30
        if safe_limit < 1:
            safe_limit = 1
        if safe_limit > 200:
            safe_limit = 200

        # 2) 解析 before —— 支持 datetime / 数字时间戳 / ISO 字符串
        before_dt: Optional[datetime] = None
        if before is not None:
            if isinstance(before, datetime):
                before_dt = before
            elif isinstance(before, (int, float)):
                before_dt = datetime.utcfromtimestamp(float(before))
            elif isinstance(before, str) and before.strip():
                try:
                    # ISO 8601 字符串（带/不带 Z 都尝试）
                    s = before.strip()
                    if s.endswith("Z"):
                        s = s[:-1] + "+00:00"
                    before_dt = datetime.fromisoformat(s)
                    # 统一按 UTC-naive 比较（DB 存的是 naive）
                    if before_dt.tzinfo is not None:
                        before_dt = before_dt.replace(tzinfo=None)
                except (TypeError, ValueError):
                    before_dt = None

        with get_session() as db:
            from models.database import ConversationSession

            session = (
                db.query(ConversationSession)
                .filter(
                    ConversationSession.session_id == session_id,
                    ConversationSession.user_id == int(user_id),
                )
                .first()
            )
            if not session:
                return []

            # 3) 解析 messages JSON
            try:
                parsed = json.loads(session.messages or "[]")
            except (TypeError, json.JSONDecodeError):
                parsed = []
            if not isinstance(parsed, list):
                parsed = []

            # 4) 过滤 + 排序
            # 每条消息保留原始结构；过滤时按 timestamp 决定是否在 before 之前
            def _ts_of(msg: Dict[str, Any]) -> Optional[datetime]:
                ts = msg.get("timestamp")
                if not ts:
                    return None
                if isinstance(ts, datetime):
                    return ts.replace(tzinfo=None) if ts.tzinfo else ts
                if isinstance(ts, (int, float)):
                    return datetime.utcfromtimestamp(float(ts))
                if isinstance(ts, str) and ts.strip():
                    s = ts.strip()
                    try:
                        if s.endswith("Z"):
                            s = s[:-1] + "+00:00"
                        d = datetime.fromisoformat(s)
                        return d.replace(tzinfo=None) if d.tzinfo else d
                    except (TypeError, ValueError):
                        return None
                return None

            if before_dt is not None:
                # 仅保留 timestamp < before_dt 的消息
                filtered: List[Dict[str, Any]] = []
                for m in parsed:
                    if not isinstance(m, dict):
                        continue
                    mt = _ts_of(m)
                    if mt is None:
                        # 无时间戳：保守起见排除，避免把更老的消息算入"before now"
                        continue
                    if mt < before_dt:
                        filtered.append(m)
            else:
                filtered = [m for m in parsed if isinstance(m, dict)]

            # 5) 按时间升序排，截前 limit —— 然后只取最后 limit 条（newest）
            def _sort_key(m: Dict[str, Any]):
                t = _ts_of(m)
                # 无时间戳排到最前（老数据兜底）
                return (t is None, t or datetime.min)

            filtered.sort(key=_sort_key)
            page = filtered[-safe_limit:]

            # 6) 时序正序（oldest → newest）返回
            return page

    @staticmethod
    def get_recent_history(
        session_id: str,
        user_id: int,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """Legacy: 一次性返最近 `limit` 条（按时间升序），仍按原 cap=200 默认。

        Deprecated: P1-C-4 起前端应改用 cursor 端点（`get_messages_paginated`）
        按需拉取；此方法保留以兼容直接调用方，返回值会通过新端点的"全量"
        分支兼容旧 detail 接口。
        """
        # 保留旧 cap=200 默认值（与原 _load_history:705 一致）
        try:
            safe_limit = int(limit) if limit is not None else 200
        except (TypeError, ValueError):
            safe_limit = 200
        if safe_limit < 1:
            safe_limit = 1
        if safe_limit > 2000:
            safe_limit = 2000
        return ChatService.get_messages_paginated(
            session_id=session_id,
            user_id=user_id,
            before=None,
            limit=safe_limit,
        )
