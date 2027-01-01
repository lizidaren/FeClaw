"""
LLM服务封装
支持智谱AI等大模型提供商
"""

import json
import logging
import time
import httpx
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Callable, Optional, Dict, Any, List
from config import settings
from services.arrears_guard import (
    DashScopeArrearsError,
    is_arrears_active,
    mark_from_http_error,
)
from services.model_registry import resolve
from models.database import LLMStat, SessionLocal
from services import llm_diag
# T07 / R6：模型调用是 RunBudget 的记账点。reserve-before-call / settle-after-call
# 只在这里做一次，executor / 记忆提炼 / 画像 / 子助手共用同一本账，不各记一套。
from services.execution_policy import (
    BudgetExceeded,
    ModelUsage,
    RunBudgetLedger,
    Reservation,
    current_budget_ledger,
)

import asyncio

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════════════
# S-1：LLM 请求整体超时 + 应用层并发闸
#
# 为什么必须有：httpcore 的 HTTP/2 ``_max_streams_semaphore.acquire()``
# （httpcore/_async/http2.py）**不在任何 httpx timeout 内**。连接池的 pool=10s
# 只包 ``wait_for_connection()``，信号量容量等于服务端 ``MAX_CONCURRENT_STREAMS``
# （实测 100）。100 条流被「开了不结束」的请求占满后，第 101 个请求会永久卡住：
# 没有 socket、没有 read timeout、事件循环完全空闲、线程全 S —— 与卡死现场一致。
#
# 应用层兜底两层：
#   1) 整体墙钟 + 空闲上限（``_aiter_with_deadline`` / ``_connect``），把「永久」
#      降级为有界失败；
#   2) 自建并发信号量（``_LLMConcurrencyGate``，容量默认 20 < 100），让应用层
#      永远够不到 httpcore 的 100 条流上限。
# ══════════════════════════════════════════════════════════════════════════


class LLMRequestTimeout(Exception):
    """LLM 请求超时（连接建立 / 整体墙钟）。

    **不继承** ``TimeoutError``：R6 的 deadline 路径用 ``except TimeoutError``
    识别「run 截止」，把本异常混进去会把「上游卡死」误报成「预算到点」。
    """

    error_code = "llm_request_timeout"

    def __init__(self, message: str, *, error_code: Optional[str] = None,
                 timeout: Optional[float] = None):
        super().__init__(message)
        if error_code:
            self.error_code = error_code
        self.timeout = timeout


class LLMStreamTimeout(LLMRequestTimeout):
    """流式 LLM 请求超时（连接建立 / 整体墙钟 / 中途无数据）。"""

    error_code = "llm_stream_timeout"


class LLMConcurrencyLimited(Exception):
    """应用层并发闸已满，排队超过上限仍未拿到槽位（快速失败，不无限等待）。"""

    error_code = "llm_concurrency_limited"

    def __init__(self, message: str, *, limit: Optional[int] = None,
                 waited: Optional[float] = None):
        super().__init__(message)
        self.limit = limit
        self.waited = waited


def _float_setting(name: str, default: float) -> float:
    try:
        return float(getattr(settings, name, default))
    except (TypeError, ValueError):
        return float(default)


def _llm_request_timeout() -> Optional[float]:
    """整体墙钟上限（秒）；None = 不设上限。"""
    value = _float_setting("LLM_REQUEST_TIMEOUT", 300.0)
    return value if value > 0 else None


def _llm_stream_idle_timeout() -> Optional[float]:
    """流式相邻数据块之间的最大静默（秒）；None = 不设上限。"""
    value = _float_setting("LLM_STREAM_IDLE_TIMEOUT", 120.0)
    return value if value > 0 else None


def _llm_max_concurrent() -> int:
    try:
        return int(getattr(settings, "LLM_MAX_CONCURRENT_REQUESTS", 20))
    except (TypeError, ValueError):
        return 20


def _llm_concurrency_wait() -> Optional[float]:
    """等待槽位的上限（秒）；None = 不设上限（无限排队）。"""
    value = _float_setting("LLM_CONCURRENCY_WAIT_TIMEOUT", 30.0)
    return value if value >= 0 else None


def _llm_deadline() -> Optional[float]:
    """本次请求的单调时钟截止点（None = 不设上限）。"""
    timeout = _llm_request_timeout()
    return None if timeout is None else time.monotonic() + timeout


def _llm_remaining(deadline: Optional[float]) -> Optional[float]:
    if deadline is None:
        return None
    return max(0.0, deadline - time.monotonic())


def _llm_next_timeout(deadline: Optional[float],
                      idle_timeout: Optional[float]) -> Optional[float]:
    """下一次等待允许的最长时间 = min(整体剩余, 空闲上限)。"""
    candidates: List[float] = []
    if deadline is not None:
        candidates.append(max(0.0, deadline - time.monotonic()))
    if idle_timeout is not None:
        candidates.append(float(idle_timeout))
    return min(candidates) if candidates else None


def _describe_llm_timeout() -> str:
    parts: List[str] = []
    request_timeout = _llm_request_timeout()
    if request_timeout is not None:
        parts.append(f"整体上限 {request_timeout:g}s")
    idle_timeout = _llm_stream_idle_timeout()
    if idle_timeout is not None:
        parts.append(f"空闲上限 {idle_timeout:g}s")
    return "、".join(parts) if parts else "未配置上限"


def _llm_stream_connect_timeout() -> Optional[float]:
    """``client.send()``（等响应头 / 等 HTTP/2 流槽位）的短超时（秒）。

    为什么单独一层：空闲上限 120s 是给「长回答块间静默」留的，用它来发现
    半死连接太慢 —— 一次事故 = 2×120s 不可用。这里用更短的 send 超时
    （默认 30s，实测正常 TTFT 3–5s）先暴露半死连接，再靠重建 client 恢复。

    <=0 = 关闭短超时（回落到 ``min(整体剩余, 空闲上限)``）。
    """
    value = _float_setting("LLM_STREAM_CONNECT_TIMEOUT", 30.0)
    return value if value > 0 else None


def _llm_client_rebuild_threshold() -> int:
    """连续多少次「连接层」失败后强制重建共享 client（<=0 = 不重建）。"""
    try:
        return int(getattr(settings, "LLM_CLIENT_REBUILD_AFTER_TIMEOUTS", 1))
    except (TypeError, ValueError):
        return 1


def _llm_header_retry_enabled() -> bool:
    """F1：send 阶段「等不到响应头」超时后，是否换新 client 在同一请求内重试一次。

    默认开启（<=0 / false 关闭）。**只对 send 阶段生效**：一旦已经有 token 进来，
    中途空闲超时再重试会造成重复输出，永不重试。
    """
    try:
        return int(getattr(settings, "LLM_STREAM_HEADER_RETRY", 1)) > 0
    except (TypeError, ValueError):
        return True


def _llm_header_retry_min_remaining() -> float:
    """重试前至少要剩下的整体预算（秒）；不够就不重试，避免把失败拖成两倍。"""
    return _float_setting("LLM_STREAM_HEADER_RETRY_MIN_REMAINING", 1.0)


def _client_closed(client) -> bool:
    """client 是否已关闭（对测试替身/哨兵对象安全：只认字面 True）。"""
    try:
        return getattr(client, "is_closed", False) is True
    except Exception:  # noqa: BLE001 - 惰性属性异常按「未关闭」处理
        return False


def _is_connection_failure(exc: BaseException) -> bool:
    """是否属于「连接层」失败（该丢弃共享 client，而不是只报错）。

    覆盖：本模块的超时（``llm_stream_timeout`` / ``llm_request_timeout``）、
    ``httpx.TransportError``（含 ``ReadTimeout`` / ``ConnectError`` /
    ``RemoteProtocolError`` 等半死连接的典型异常）、以及原生连接错误。
    HTTP 状态错误（``HTTPStatusError``）不在内：服务端已给出响应，连接是活的。
    """
    return isinstance(exc, (LLMRequestTimeout, httpx.TransportError, ConnectionError))


async def _aiter_with_deadline(
    source,
    *,
    deadline: Optional[float],
    idle_timeout: Optional[float],
    label: str,
    timeout_error=LLMStreamTimeout,
):
    """给异步迭代器逐步加超时（整体 deadline + 相邻数据块空闲上限）。

    用 ``asyncio.wait_for`` 包每一次 ``__anext__``：httpcore 在 HTTP/2
    ``_max_streams_semaphore`` 上的等待、上游半开流上的 read、以及任何
    「事件循环空闲但 await 不返回」的挂起，都会在这里变成有界失败。
    """
    iterator = source.__aiter__()
    try:
        while True:
            timeout = _llm_next_timeout(deadline, idle_timeout)
            try:
                item = await asyncio.wait_for(iterator.__anext__(), timeout)
            except StopAsyncIteration:
                return
            except asyncio.TimeoutError:
                logger.warning(
                    "[LLM] %s 超时（%s）：上游无数据/连接槽位等不到，已中止",
                    label, _describe_llm_timeout(),
                )
                raise timeout_error(
                    f"LLM {label} 超时（{_describe_llm_timeout()}）："
                    "上游无数据/连接槽位等不到，已中止以避免永久挂起",
                    timeout=timeout,
                ) from None
            yield item
    finally:
        aclose = getattr(iterator, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001 - 关闭失败不覆盖真实错误
                logger.debug("[LLM] iterator aclose failed", exc_info=True)


class _LLMConcurrencyGate:
    """应用层并发闸（每个事件循环一个信号量）。

    * 容量 ``LLM_MAX_CONCURRENT_REQUESTS``（默认 20），必须 < httpcore 的
      ``MAX_CONCURRENT_STREAMS``（100）—— 否则又会把第 101 个请求送到那个
      **没有超时**的信号量上；
    * 等待 ``LLM_CONCURRENCY_WAIT_TIMEOUT`` 秒仍拿不到槽位 ⇒ 明确抛
      ``LLMConcurrencyLimited``（``error_code=llm_concurrency_limited``），
      不无限排队；
    * 槽位在流式消费全程持有（一条流在 httpcore 里就是一个 stream），
      生成器结束/报错/被关闭时释放。
    """

    def __init__(self) -> None:
        self._loop = None
        self._sem: Optional[asyncio.Semaphore] = None
        self._capacity: Optional[int] = None

    def _semaphore(self) -> Optional[asyncio.Semaphore]:
        capacity = _llm_max_concurrent()
        if capacity <= 0:
            return None
        loop = asyncio.get_running_loop()
        # 每个事件循环独立一个信号量：测试/多 loop 场景不会串用已关闭 loop 的锁。
        if self._sem is None or self._loop is not loop or self._capacity != capacity:
            self._loop = loop
            self._capacity = capacity
            self._sem = asyncio.Semaphore(capacity)
        return self._sem

    @asynccontextmanager
    async def slot(self, label: str = "llm"):
        sem = self._semaphore()
        if sem is None:
            yield
            return
        wait = _llm_concurrency_wait()
        acquired = False
        try:
            if wait is None:
                await sem.acquire()
            else:
                try:
                    await asyncio.wait_for(sem.acquire(), wait)
                except asyncio.TimeoutError:
                    capacity = _llm_max_concurrent()
                    logger.warning(
                        "[LLM] 并发闸已满（%s capacity=%s，等待 %.1fs）",
                        label, capacity, wait,
                    )
                    raise LLMConcurrencyLimited(
                        f"LLM 并发已达上限（{capacity}），等待 {wait:g}s 仍无空闲槽位；"
                        "请稍后重试",
                        limit=capacity, waited=wait,
                    ) from None
            acquired = True
            yield
        finally:
            if acquired:
                sem.release()


async def _parse_sse_events(response):
    """字节级 SSE 解析器，SSE 事件到达时立即 yield data 字段内容。

    相比 aiter_lines() 的行级缓冲，字节级解析能在每个事件到达时立即处理，
    避免多个事件合并输出，实现真正的逐 token 流式效果。
    """
    buffer = b""
    async for chunk in response.aiter_bytes():
        buffer += chunk
        while True:
            double_newline = buffer.find(b"\n\n")
            if double_newline == -1:
                break
            event_bytes = buffer[:double_newline]
            buffer = buffer[double_newline + 2:]
            event_text = event_bytes.decode("utf-8", errors="replace")
            for line in event_text.split("\n"):
                stripped = line.strip()
                if stripped.startswith("data: "):
                    yield stripped[6:]


def _extract_balanced_json(text: str) -> Optional[str]:
    """
    从文本中提取 JSON 对象（使用平衡花括号算法）。
    忽略 LaTeX 公式中的嵌套花括号。
    """
    start = text.find("{")
    if start == -1:
        return None

    depth = 0
    i = start
    in_latex = False
    latex_commands = {
        "frac", "sqrt", "binom", "left", "right", "mathbf", "mathit", "mathrm",
        "text", "mathbb", "hat", "vec", "dot", "bar", "underline", "overline",
        "overbrace", "underbrace", "overset", "underset", "substack", "begin", "end",
        "sum", "int", "lim", "min", "max", "sin", "cos", "tan", "log", "ln"
    }

    while i < len(text):
        ch = text[i]

        # 检测 LaTeX 命令
        if ch == "\\" and i + 1 < len(text):
            rest = text[i+1:].lstrip()
            cmd_match = __import__("re").match(r"([a-zA-Z]+)", rest)
            if cmd_match:
                cmd = cmd_match.group(1)
                if cmd in latex_commands:
                    in_latex = True
                    i += 1 + cmd_match.end()
                    continue

        if in_latex:
            if ch == "}":
                # 可能是 LaTeX 参数闭合
                if i + 1 < len(text) and text[i+1] in ("{", " ", ",", ")", "$", "\n"):
                    in_latex = False
            if ch == " " or ch == "\n":
                in_latex = False
            i += 1
            continue

        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i+1]
        i += 1
    return None


class LLMProvider(ABC):
    """LLM提供商抽象基类"""

    # P0.5: last_usage 标记为 deprecated —— 实例属性在并发请求下不安全（共享 provider 实例）
    # 调用方应通过 usage_holder 参数接收 per-call usage；旧代码仍可读，但**有竞态风险**。
    last_usage: Optional[Dict] = None

    @abstractmethod
    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        usage_holder: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> AsyncGenerator[str, None]:
        """LLM 调用。

        Args:
            usage_holder: P0.5 新增 —— 单元素 list，provider 在收到 usage 时 append 进去。
                          wrapper 每次调用传入新的 list，避免跨请求/跨实例污染。
                          为 None 时退化为旧行为（仅写 self.last_usage）。
        """
        pass


class DeepSeekProvider(LLMProvider):
    """DeepSeek提供商"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://api.deepseek.com"

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        usage_holder: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> AsyncGenerator[str, None]:
        """调用DeepSeek API"""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or settings.MAIN_TEXT_MODEL,
            "messages": messages,
            "stream": stream,
        }

        if response_format:
            payload["response_format"] = response_format

        if max_tokens:
            payload["max_tokens"] = max_tokens

        # DeepSeek 的深度思考参数
        if reasoning_effort and not disable_thinking:
            payload["thinking"] = {"type": "enabled"}
        elif disable_thinking:
            payload["thinking"] = {"type": "disabled"}

        async with httpx.AsyncClient(timeout=300.0) as client:
            if stream:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data == "[DONE]":
                                break
                            try:
                                parsed = json.loads(data)
                                if "usage" in parsed:
                                    usage = parsed["usage"]
                                    if usage_holder is not None:
                                        usage_holder[0] = usage
                                    self.last_usage = usage
                                choices = parsed.get("choices")
                                if choices:
                                    content = choices[0].get("delta", {}).get("content", "")
                                    if content:
                                        yield content
                            except json.JSONDecodeError:
                                continue
            else:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                )
                response.raise_for_status()
                result = response.json()
                usage = result.get("usage")
                if usage_holder is not None:
                    usage_holder[0] = usage
                self.last_usage = usage
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                yield content


class DoubaoProvider(LLMProvider):
    """豆包提供商"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://ark.cn-beijing.volces.com/api/v3"

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        usage_holder: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> AsyncGenerator[str, None]:
        """调用豆包API"""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or "doubao-seed-2-0-lite-260215",
            "messages": messages,
            "stream": stream,
        }

        if response_format:
            payload["response_format"] = response_format

        if max_tokens:
            payload["max_tokens"] = max_tokens

        # 豆包的深度思考参数 reasoning_effort
        if reasoning_effort and not disable_thinking:
            payload["reasoning_effort"] = reasoning_effort

        async with httpx.AsyncClient(timeout=300.0) as client:
            if stream:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data == "[DONE]":
                                break
                            try:
                                parsed = json.loads(data)
                                if "usage" in parsed:
                                    usage = parsed["usage"]
                                    if usage_holder is not None:
                                        usage_holder[0] = usage
                                    self.last_usage = usage
                                choices = parsed.get("choices")
                                if choices:
                                    # 豆包的推理过程在 reasoning_content 字段中
                                    reasoning_content = choices[0].get("delta", {}).get("reasoning_content", "")
                                    content = choices[0].get("delta", {}).get("content", "")
                                    # 优先输出推理过程，然后再输出内容
                                    if reasoning_content:
                                        yield reasoning_content
                                    if content:
                                        yield content
                            except json.JSONDecodeError:
                                continue
            else:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                )
                response.raise_for_status()
                result = response.json()
                usage = result.get("usage")
                if usage_holder is not None:
                    usage_holder[0] = usage
                self.last_usage = usage
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                yield content


class ZhipuAIProvider(LLMProvider):
    """智谱AI提供商"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://open.bigmodel.cn/api/paas/v4"

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        usage_holder: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> AsyncGenerator[str, None]:
        """调用智谱AI API"""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or settings.MAIN_TEXT_MODEL,
            "messages": messages,
            "stream": stream,
        }

        if max_tokens:
            payload["max_tokens"] = max_tokens

        if response_format:
            payload["response_format"] = response_format

        # 智谱AI的深度思考参数
        if disable_thinking:
            payload["thinking"] = {"type": "disabled"}
        elif reasoning_effort:
            # 智谱AI使用 thinking 参数，格式为 {"type": "enabled"}
            payload["thinking"] = {"type": "enabled"}

        async with httpx.AsyncClient(timeout=300.0) as client:
            if stream:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data == "[DONE]":
                                break
                            try:
                                parsed = json.loads(data)
                                if "usage" in parsed:
                                    usage = parsed["usage"]
                                    if usage_holder is not None:
                                        usage_holder[0] = usage
                                    self.last_usage = usage
                                choices = parsed.get("choices")
                                if choices:
                                    content = choices[0].get("delta", {}).get("content", "")
                                    if content:
                                        yield content
                            except json.JSONDecodeError:
                                continue
            else:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                )
                response.raise_for_status()
                result = response.json()
                usage = result.get("usage")
                if usage_holder is not None:
                    usage_holder[0] = usage
                self.last_usage = usage
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                yield content


class KimiProvider(LLMProvider):
    """Kimi (Moonshot) AI 大模型提供商"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = settings.KIMI_BASE_URL

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        usage_holder: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> AsyncGenerator[str, None]:
        """调用 Kimi API (OpenAI 兼容接口)"""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or settings.KIMI_MODEL,
            "messages": messages,
            "stream": stream,
        }

        if max_tokens:
            payload["max_tokens"] = max_tokens

        if response_format:
            payload["response_format"] = response_format

        async with httpx.AsyncClient(timeout=300.0) as client:
            if stream:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data == "[DONE]":
                                break
                            try:
                                parsed = json.loads(data)
                                if "usage" in parsed:
                                    usage = parsed["usage"]
                                    if usage_holder is not None:
                                        usage_holder[0] = usage
                                    self.last_usage = usage
                                choices = parsed.get("choices")
                                if choices:
                                    content = choices[0].get("delta", {}).get("content", "")
                                    if content:
                                        yield content
                            except json.JSONDecodeError:
                                continue
            else:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                )
                response.raise_for_status()
                result = response.json()
                usage = result.get("usage")
                if usage_holder is not None:
                    usage_holder[0] = usage
                self.last_usage = usage
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                yield content


class MimoProvider(LLMProvider):
    """MiMo (小米) 大模型提供商 — OpenAI 兼容接口"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://api.xiaomimimo.com/v1"

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        usage_holder: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> AsyncGenerator[str, None]:
        """调用 MiMo API (OpenAI 兼容)"""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or "mimo-v2.5-pro",
            "messages": messages,
            "stream": stream,
        }

        if response_format:
            payload["response_format"] = response_format
        if max_tokens:
            payload["max_tokens"] = max_tokens

        async with httpx.AsyncClient(timeout=300.0) as client:
            if stream:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data == "[DONE]":
                                break
                            try:
                                parsed = json.loads(data)
                                if "usage" in parsed:
                                    usage = parsed["usage"]
                                    if usage_holder is not None:
                                        usage_holder[0] = usage
                                    self.last_usage = usage
                                choices = parsed.get("choices")
                                if choices:
                                    content = choices[0].get("delta", {}).get("content", "")
                                    if content:
                                        yield content
                            except json.JSONDecodeError:
                                continue
            else:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                )
                response.raise_for_status()
                result = response.json()
                usage = result.get("usage")
                if usage_holder is not None:
                    usage_holder[0] = usage
                self.last_usage = usage
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                yield content


class QwenProvider(LLMProvider):
    """Qwen (通义千问) 大模型提供商"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        usage_holder: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> AsyncGenerator[str, None]:
        """调用 Qwen API (OpenAI 兼容接口)"""

        if is_arrears_active():
            raise DashScopeArrearsError("DashScope 账户欠费（60s 内跳过请求）")

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or "qwen3.6-flash",
            "messages": messages,
            "stream": stream,
        }

        if max_tokens:
            payload["max_tokens"] = max_tokens
        if response_format:
            payload["response_format"] = response_format
        if disable_thinking:
            payload["thinking"] = {"type": "disabled"}

        _debug_messages = [
            {"role": m["role"], "content": m["content"][:200] + "..." if len(m["content"]) > 200 else m["content"]}
            for m in messages
        ]
        logger.info(f"[LLM_REQUEST] provider=qwen model={payload['model']} messages={_debug_messages}")

        async with httpx.AsyncClient(timeout=300.0) as client:
            if stream:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data == "[DONE]":
                                break
                            try:
                                parsed = json.loads(data)
                                if "usage" in parsed:
                                    usage = parsed["usage"]
                                    if usage_holder is not None:
                                        usage_holder[0] = usage
                                    self.last_usage = usage
                                choices = parsed.get("choices", [])
                                if not choices:
                                    continue
                                content = choices[0].get("delta", {}).get("content", "")
                                if content:
                                    yield content
                            except json.JSONDecodeError:
                                continue
            else:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                )
                response.raise_for_status()
                result = response.json()
                usage = result.get("usage")
                if usage_holder is not None:
                    usage_holder[0] = usage
                self.last_usage = usage
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                yield content


class OpenRouterProvider(LLMProvider):
    """OpenRouter (OpenAI 兼容) 大模型提供商"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://openrouter.ai/api/v1"

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        usage_holder: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> AsyncGenerator[str, None]:
        """调用 OpenRouter API (OpenAI 兼容接口)"""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://feclaw.lizidaren.cn",
            "X-Title": "FeClaw",
        }
        payload = {
            "model": model or "qwen/qwen4-35b-a3b",
            "messages": messages,
            "stream": stream,
        }
        if max_tokens:
            payload["max_tokens"] = max_tokens
        if response_format:
            payload["response_format"] = response_format
        if reasoning_effort in ("low", "high", "max") and not disable_thinking:
            payload["reasoning"] = {"enabled": True}
            payload["reasoning_effort"] = reasoning_effort
        else:
            payload["reasoning"] = {"enabled": False}
        _prov = resolve(payload["model"]).get("openrouter_provider")
        if _prov:
            payload["provider"] = {"only": [_prov], "allow_fallbacks": False}

        async with httpx.AsyncClient(timeout=300.0) as client:
            if stream:
                async with client.stream("POST", f"{self.base_url}/chat/completions", headers=headers, json=payload) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data == "[DONE]":
                                break
                            try:
                                parsed = json.loads(data)
                                if "usage" in parsed:
                                    usage = parsed["usage"]
                                    if usage_holder is not None:
                                        usage_holder[0] = usage
                                    self.last_usage = usage
                                choices = parsed.get("choices", [])
                                if not choices:
                                    continue
                                content = choices[0].get("delta", {}).get("content", "")
                                if content:
                                    yield content
                            except json.JSONDecodeError:
                                continue
            else:
                response = await client.post(f"{self.base_url}/chat/completions", headers=headers, json=payload)
                response.raise_for_status()
                result = response.json()
                if result.get("error"):
                    raise RuntimeError(f"OpenRouter error: {result['error']}")
                usage = result.get("usage")
                if usage_holder is not None:
                    usage_holder[0] = usage
                self.last_usage = usage
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                yield content


class CPAProvider(LLMProvider):
    """CLIProxyAPI (OpenAI 兼容，经 frp 到本机 CPA)"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "http://127.0.0.1:6002/v1"

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        usage_holder: Optional[List[Optional[Dict[str, Any]]]] = None,
    ) -> AsyncGenerator[str, None]:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        payload = {"model": model or "gpt-6-luna", "messages": messages, "stream": stream}
        if max_tokens:
            payload["max_tokens"] = max_tokens
        if response_format:
            payload["response_format"] = response_format
        if reasoning_effort in ("low", "high", "max"):
            payload["reasoning_effort"] = reasoning_effort
        async with httpx.AsyncClient(timeout=300.0) as client:
            if stream:
                async with client.stream("POST", f"{self.base_url}/chat/completions", headers=headers, json=payload) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        data = line[6:]
                        if data == "[DONE]":
                            break
                        try:
                            parsed = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if "usage" in parsed:
                            usage = parsed["usage"]
                            if usage_holder is not None:
                                usage_holder[0] = usage
                            self.last_usage = usage
                        choices = parsed.get("choices", [])
                        if not choices:
                            continue
                        content = choices[0].get("delta", {}).get("content", "") or ""
                        if content:
                            yield content
            else:
                response = await client.post(f"{self.base_url}/chat/completions", headers=headers, json=payload)
                response.raise_for_status()
                result = response.json()
                if result.get("error"):
                    raise RuntimeError(f"CPA error: {result['error']}")
                usage = result.get("usage")
                if usage_holder is not None:
                    usage_holder[0] = usage
                self.last_usage = usage
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
                yield content


def _resolve_provider(provider_name: str) -> tuple:
    """
    共享的 provider 解析函数，用于 chat_with_tools 和 chat_with_tools_stream。

    Returns:
        (api_key, base_url) 或 raises ValueError
    """
    from services.model_registry import resolve_provider

    meta = resolve_provider(provider_name)
    if not meta:
        raise ValueError(f"Unknown provider for tools: {provider_name}")

    api_key = getattr(settings, meta["api_key_attr"], None)
    base_url = meta["base_url"]
    if base_url is None:
        base_url = settings.KIMI_BASE_URL

    if not api_key:
        raise ValueError(f"API key not configured for provider: {provider_name}")

    return api_key, base_url


class LLMService:
    """LLM服务管理器"""

    def __init__(self):
        self.providers: Dict[str, LLMProvider] = {}
        # 共享 httpx 客户端（连接池复用，避免每次请求新建 TCP 连接）
        self._http_client: Optional[httpx.AsyncClient] = None
        # F2：后台非流式调用（记忆/画像/反思等）专用 client。
        # 为什么要分开：后台一次调用可以跑 30s+，与前台流共用同一个
        # ``http2=True`` 连接池时，前台的 ``discard`` 会波及后台在途请求，
        # 后台的长连接也会占前台池；两条流量互不相干，就该各用各的池。
        # ``http2=False``：后台是「一问一答」的非流式请求，不需要多路复用，
        # 换来的是更简单的连接占用与失败语义（一条请求一条连接）。
        self._bg_http_client: Optional[httpx.AsyncClient] = None
        # L-3：client 生命周期可观测性 / 重建计数（超时后丢弃半死连接）
        self._client_create_count = 0
        self._client_rebuild_count = 0
        self._client_failure_streak = 0
        # F2：后台 client 独立计数（前台/后台的失败与重建不互相污染）
        self._bg_client_create_count = 0
        self._bg_client_rebuild_count = 0
        self._bg_client_failure_streak = 0
        self._client_lock: Optional[asyncio.Lock] = None
        self._client_lock_loop = None
        # S-1：应用层并发闸（容量 < httpcore MAX_CONCURRENT_STREAMS=100）
        self._gate = _LLMConcurrencyGate()
        # DeepSeek-Flash：MiniMax M Plan 主 + 官方 API 兜底；按会话粘住首次成功 provider
        self._deepseek_flash_sticky: Dict[str, str] = {}

        # 初始化提供商
        if settings.ZHIPU_API_KEY:
            self.providers["zhipuai"] = ZhipuAIProvider(settings.ZHIPU_API_KEY)
        if settings.DEEPSEEK_API_KEY:
            self.providers["deepseek"] = DeepSeekProvider(settings.DEEPSEEK_API_KEY)
        if settings.DOUBAO_API_KEY:
            self.providers["doubao"] = DoubaoProvider(settings.DOUBAO_API_KEY)
        if settings.KIMI_API_KEY:
            self.providers["kimi"] = KimiProvider(settings.KIMI_API_KEY)
        if settings.MIMO_API_KEY:
            self.providers["mimo"] = MimoProvider(settings.MIMO_API_KEY)
        if settings.QWEN_API_KEY:
            self.providers["qwen"] = QwenProvider(settings.QWEN_API_KEY)
        if settings.OPENROUTER_API_KEY:
            self.providers["openrouter"] = OpenRouterProvider(settings.OPENROUTER_API_KEY)
        if getattr(settings, "CPA_API_KEY", ""):
            self.providers["cpa"] = CPAProvider(settings.CPA_API_KEY)

    @property
    def client_rebuild_count(self) -> int:
        """累计重建共享 client 的次数（可观测：日志外再给一个稳定读数）。"""
        return self._client_rebuild_count

    @property
    def client_create_count(self) -> int:
        return self._client_create_count

    @property
    def background_client_rebuild_count(self) -> int:
        """F2：后台非流式 client 的累计重建次数（与前台 ``client_rebuild_count`` 分开）。"""
        return self._bg_client_rebuild_count

    @property
    def background_client_create_count(self) -> int:
        return self._bg_client_create_count

    def _client_lifecycle_lock(self) -> asyncio.Lock:
        """每个事件循环一把生命周期锁（测试/多 loop 场景不串用已关闭 loop 的锁）。"""
        loop = asyncio.get_running_loop()
        if self._client_lock is None or self._client_lock_loop is not loop:
            self._client_lock = asyncio.Lock()
            self._client_lock_loop = loop
        return self._client_lock

    def _build_http_client(self, *, http2: bool) -> httpx.AsyncClient:
        """构造一个 httpx client（前台 h2 / 后台 h1 只差 ``http2``）。"""
        limits = httpx.Limits(
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=30.0
        )
        timeout = httpx.Timeout(
            connect=10.0,
            read=300.0,
            write=30.0,
            pool=10.0
        )
        return httpx.AsyncClient(
            timeout=timeout,
            limits=limits,
            http2=http2
        )

    async def _ensure_http_client(self) -> httpx.AsyncClient:
        """确保共享 httpx 客户端已初始化（懒加载，连接池复用）。

        生命周期：超时/传输异常后由 ``_discard_http_client`` 关闭并置空，
        下一次进来的请求在这里新建 —— 绝不复用一条已知半死的连接。
        """
        client = self._http_client
        if client is not None and not _client_closed(client):
            return client
        async with self._client_lifecycle_lock():
            client = self._http_client
            if client is not None and not _client_closed(client):
                return client
            client = self._build_http_client(http2=True)
            self._http_client = client
            self._client_create_count += 1
            # 标签里带实例 id：索引线程的独占 LLMService 也创建 client，
            # 只靠计数会重名（都叫 shared#1），分不清是谁的池。
            llm_diag.register_client(
                client, "shared#%s@%x" % (self._client_create_count, id(self) & 0xFFFF))
            logger.info(
                "[LLM] http client created #%s (http2=True, max_connections=20)",
                self._client_create_count,
            )
            llm_diag.log_state("client_created", client)
            return client

    async def _ensure_background_http_client(self) -> httpx.AsyncClient:
        """F2：后台非流式调用专用 client（``http2=False``，独立连接池）。

        与前台 client 完全解耦：
        * 前台超时 ``discard`` 只会关闭前台池，后台在途请求不受影响；
        * 后台 30s 级长调用不占前台 h2 流槽，也不参与前台的「连续失败重建」；
        * 反过来后台自己的半死连接也只由 ``_discard_http_client(background=True)``
          处理，不会让前台因为后台的失败而重建。
        """
        client = self._bg_http_client
        if client is not None and not _client_closed(client):
            return client
        async with self._client_lifecycle_lock():
            client = self._bg_http_client
            if client is not None and not _client_closed(client):
                return client
            client = self._build_http_client(http2=False)
            self._bg_http_client = client
            self._bg_client_create_count += 1
            llm_diag.register_client(
                client,
                "background#%s@%x" % (self._bg_client_create_count, id(self) & 0xFFFF))
            logger.info(
                "[LLM] background http client created #%s (http2=False)",
                self._bg_client_create_count,
            )
            llm_diag.log_state("background_client_created", client)
            return client

    def _note_client_healthy(self, *, background: bool = False) -> None:
        """一次成功请求证明连接是活的：清零对应池的「连续失败」计数。"""
        if background:
            if self._bg_client_failure_streak:
                self._bg_client_failure_streak = 0
            return
        if self._client_failure_streak:
            self._client_failure_streak = 0

    async def _discard_http_client(self, client, *, reason: str,
                                   background: bool = False) -> bool:
        """超时/连接异常后丢弃共享 client：``aclose()`` + 置空，下次请求重建。

        只处理**本实例创建的当前共享 client**：调用方传入的外部 client
        （测试替身 / 索引线程独占实例）不归这里管，避免误关别人的连接。

        ``background=True`` 时只处理 F2 的后台 client，与前台池互不波及。

        返回 True 表示本次真的关闭并置空（= 计一次重建）。

        权衡：关闭共享 client 会波及同一 client 上的在途流，让它们以传输错误
        快速失败（而不是继续挂在半死连接上等满超时）。这是有意的取舍 ——
        一次卡死的代价是 2×120s，而被波及的流本来也大概率已卡住。
        """
        if client is None:
            return False
        threshold = _llm_client_rebuild_threshold()
        async with self._client_lifecycle_lock():
            current = self._bg_http_client if background else self._http_client
            if current is None or client is not current:
                # 外部 client / 已经被别的协程丢弃过：不重复关闭。
                return False
            if background:
                self._bg_client_failure_streak += 1
                streak = self._bg_client_failure_streak
            else:
                self._client_failure_streak += 1
                streak = self._client_failure_streak
            pool_name = "后台" if background else "共享"
            if threshold <= 0:
                logger.warning(
                    "[LLM] 连接异常（连续 %s 次，LLM_CLIENT_REBUILD_AFTER_TIMEOUTS<=0）："
                    "只做有界失败、不重建%s client reason=%s",
                    streak, pool_name, reason,
                )
                return False
            if streak < threshold:
                logger.warning(
                    "[LLM] 连接异常（连续 %s/%s 次，未达重建阈值）：暂时复用现有%s client reason=%s",
                    streak, threshold, pool_name, reason,
                )
                return False
            if background:
                self._bg_http_client = None
                self._bg_client_rebuild_count += 1
                rebuild_count = self._bg_client_rebuild_count
                self._bg_client_failure_streak = 0
            else:
                self._http_client = None
                self._client_rebuild_count += 1
                rebuild_count = self._client_rebuild_count
                self._client_failure_streak = 0
        llm_diag.note_rebuild()
        logger.warning(
            "[LLM] client rebuilt after timeout: 丢弃%s httpx client 并置空，"
            "下次请求重建 (rebuild=%s, reason=%s, 阈值=%s)",
            pool_name, rebuild_count, reason, threshold,
        )
        llm_diag.log_state(
            "client_discarded", client, level=logging.WARNING,
            detail={"reason": reason, "rebuild": rebuild_count,
                    "background": background,
                    "client": llm_diag.describe_client(client)},
        )
        llm_diag.unregister_client(client)
        try:
            await client.aclose()
        except Exception as exc:  # noqa: BLE001 - 关闭失败不影响重建
            logger.warning(
                "[LLM] 关闭旧 http client 失败（连接可能已半死）: %s", exc)
        return True

    async def close_http_client(self):
        """关闭共享 + 后台 HTTP 客户端（服务关闭时调用；也用于主动丢弃）。

        L-3：关闭后必须**置空**，否则下一次请求会拿到已关闭的池
        （或误以为连接仍可用）。幂等：重复调用不抛。
        F2：前台/后台两个 client 一起收口，避免关掉一个另一个继续活着。
        """
        async with self._client_lifecycle_lock():
            client = self._http_client
            bg_client = self._bg_http_client
            self._http_client = None
            self._bg_http_client = None
            self._client_failure_streak = 0
            self._bg_client_failure_streak = 0
        for _client, _name in ((client, "close_http_client"),
                               (bg_client, "close background_http_client")):
            if _client is None or _client_closed(_client):
                continue
            llm_diag.unregister_client(_client)
            try:
                await _client.aclose()
            except Exception as exc:  # noqa: BLE001 - 关闭失败只记日志
                logger.warning("[LLM] %s 失败: %s", _name, exc)

    async def _retry_call(self, coro_factory, max_retries: int = 3, base_delay: float = 1.0,
                          on_attempt_failed=None):
        """指数退避重试 LLM API 调用

        Args:
            coro_factory: 返回 awaitable 的工厂函数，每次调用创建新的请求
            max_retries: 最大重试次数
            base_delay: 基础延迟秒数，指数增长
            on_attempt_failed: 每次失败尝试的回调（T07：重试的 usage 无法确认，
                必须记账，不能当免费请求）
        """
        last_error = None
        for attempt in range(max_retries):
            try:
                return await coro_factory()
            except DashScopeArrearsError:
                # 欠费是明确判定：不重试、不 sleep，交给上层（可 fallback）。
                raise
            except LLMRequestTimeout:
                # 超时是「上游卡死/整体到点」的明确判定，重试只会把等待乘以 3。
                raise
            except httpx.TimeoutException as e:
                last_error = e
                logger.warning(f"[LLM] Timeout (attempt {attempt + 1}/{max_retries}): {e}")
            except httpx.HTTPStatusError as e:
                mark_from_http_error(e)
                status = e.response.status_code
                if status in (429, 502, 503, 504):
                    last_error = e
                    logger.warning(f"[LLM] HTTP {status} (attempt {attempt + 1}/{max_retries})")
                else:
                    if on_attempt_failed is not None:
                        try:
                            on_attempt_failed(e)
                        except Exception:
                            pass
                    raise  # 非暂时性错误（401/402/403/5xx等），不重试
            except Exception as e:
                # 网络错误（连接重置等）重试
                last_error = e
                logger.warning(f"[LLM] Network error (attempt {attempt + 1}/{max_retries}): {e}")

            if on_attempt_failed is not None:
                try:
                    on_attempt_failed(last_error)
                except Exception:
                    pass
            if attempt < max_retries - 1:
                delay = base_delay * (2 ** attempt)
                await asyncio.sleep(delay)
        raise last_error

    def get_provider(self, provider_name: str) -> LLMProvider:
        """获取提供商"""
        provider = self.providers.get(provider_name)
        if not provider:
            raise ValueError(f"Unknown LLM provider: {provider_name}")
        return provider
    
    async def chat(
        self,
        messages: List[Dict[str, str]],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        request_type: str = "chat",
        budget_ledger: Optional[RunBudgetLedger] = None,
    ) -> AsyncGenerator[str, None]:
        """调用LLM聊天"""

        provider_name = provider or settings.DEFAULT_LLM_PROVIDER
        provider_instance = self.get_provider(provider_name)
        actual_model = model or settings.MAIN_TEXT_MODEL

        # T07：调用前预留（若当前 run 有账本）。预算不足直接抛预算异常，
        # 由调用方产出明确终态，绝不静默用“不限额”继续。
        ledger = budget_ledger if budget_ledger is not None else current_budget_ledger()
        reservation: Optional[Reservation] = None
        if ledger is not None:
            reservation = ledger.reserve_model_call(
                input_tokens=self.estimate_tokens(messages), label="llm_chat",
            )

        # P0.5: per-call usage 接收器（单元素 list）—— 解决 last_usage 跨实例竞态
        # 每个 chat 调用独立持有，互不污染；provider 在收到 usage 时 append 进来
        usage_holder: List[Optional[Dict[str, Any]]] = [None]

        try:
            # S-1：并发闸 + 整体墙钟上限。非流式调用只有在 provider 产出时才
            # 有进展，因此只设整体上限（idle=None），避免误杀慢但正常的后台调用。
            async with self._gate.slot("chat"):
                # provider 级调用各自新建 httpx client（无法跨请求复用），
                # 这里只统计进程级在飞流数，client 维度由 llm_diag 另行记录。
                llm_diag.stream_started()
                try:
                    async for chunk in _aiter_with_deadline(
                        provider_instance.chat(
                            messages=messages,
                            stream=stream,
                            response_format=response_format,
                            model=model,
                            reasoning_effort=reasoning_effort,
                            max_tokens=max_tokens,
                            disable_thinking=disable_thinking,
                            usage_holder=usage_holder,
                        ),
                        deadline=_llm_deadline(),
                        idle_timeout=None,
                        label="chat",
                        timeout_error=LLMRequestTimeout,
                    ):
                        yield chunk
                finally:
                    llm_diag.stream_finished()
        finally:
            if reservation is not None:
                reservation.settle(usage_holder[0])
            # P0.5: 从 per-call holder 读取 usage，避免读取 provider_instance.last_usage
            # （后者会被其他并发请求覆盖，导致 token 统计错乱）
            usage = usage_holder[0]
            tokens_used = usage.get("total_tokens", 0) if usage else 0
            self._spawn_stat(provider_name, actual_model, request_type, tokens_used, ledger)
    
    async def chat_json(
        self,
        messages: List[Dict[str, str]],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        disable_thinking: bool = False,
        request_type: str = "chat"
    ) -> Dict[str, Any]:
        """调用LLM并解析JSON响应"""
        
        full_response = ""
        async for chunk in self.chat(
            messages=messages,
            provider=provider,
            model=model,
            stream=False,
            response_format={"type": "json_object"},
            disable_thinking=disable_thinking,
            request_type=request_type
        ):
            full_response += chunk

        # 清理 markdown 代码块标记
        import re
        cleaned = re.sub(r"^```(?:json)?\s*", "", full_response, flags=re.MULTILINE)
        cleaned = re.sub(r"\s*```$", "", cleaned, flags=re.MULTILINE)

        try:
            return json.loads(cleaned.strip())
        except json.JSONDecodeError:
            # 尝试用平衡花括号算法提取 JSON
            json_candidate = _extract_balanced_json(cleaned)
            if json_candidate:
                return json.loads(json_candidate)
            # 最后尝试：直接strip后解析
            cleaned = full_response.strip()
            try:
                return json.loads(cleaned)
            except json.JSONDecodeError:
                raise ValueError(f"LLM 返回了无效的 JSON 响应: {cleaned[:200]}")
    
    async def chat_with_tools(
        self,
        messages: List[Dict[str, str]],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        request_type: str = "agent_tool",
        tool_filter: Optional[Callable[[str, dict], bool]] = None,
        max_filter_retries: int = 3,
        budget_ledger: Optional[RunBudgetLedger] = None,
        background: bool = False,
    ) -> Dict[str, Any]:
        """调用LLM支持工具调用（function calling），返回包含tool_calls的响应（非流式）

        Args:
            tool_filter: 可选回调 (func_name, args) -> bool，返回 False 时拒绝该工具调用，
                         让 LLM 看到错误后修正（重试最多 max_filter_retries 轮）
            max_filter_retries: tool_filter 拒绝后的最大重试轮数
            background: F2 —— True 表示这是后台非流式调用（记忆/画像/反思等），
                         走独立 ``http2=False`` 的 client，不与前台流共享连接池。
        """

        actual_model = model or settings.MAIN_TEXT_MODEL
        provider_name = provider or resolve(actual_model)["provider"]
        api_key, base_url = _resolve_provider(provider_name)

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or settings.MAIN_TEXT_MODEL,
            "messages": messages,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
        if provider_name == "openrouter":
            payload["reasoning"] = {"enabled": False}
            _or_prov = resolve(actual_model).get("openrouter_provider")
            if _or_prov:
                payload["provider"] = {"only": [_or_prov], "allow_fallbacks": False}

        # L-3：client 通过可变引用持有 —— 超时/传输异常后 _discard 会关闭并置空
        # 共享 client，重试/fallback 必须换新 client，不能拿关闭的池再发。
        # F2：后台非流式调用用独立 client（http2=False），前台流用共享 h2 池。
        async def _client_for_call() -> httpx.AsyncClient:
            if background:
                return await self._ensure_background_http_client()
            return await self._ensure_http_client()

        client_ref: List[httpx.AsyncClient] = [await _client_for_call()]

        # T07：非流式模型调用同样 reserve-before-call / settle-after-call。
        ledger = budget_ledger if budget_ledger is not None else current_budget_ledger()
        reservation: Optional[Reservation] = None
        if ledger is not None:
            reservation = ledger.reserve_model_call(
                input_tokens=self.estimate_tokens(messages), label="llm_tools",
            )
        retry_charge = getattr(settings, "RUN_BUDGET_UNKNOWN_RETRY_TOKENS", 1024)

        def _on_attempt_failed(exc):
            if reservation is not None:
                reservation.charge_retry_unknown(
                    reason=f"provider_retry:{type(exc).__name__}",
                    input_tokens=max(reservation.input_tokens, retry_charge),
                )

        async def _call():
            if provider_name == "qwen" and is_arrears_active():
                raise DashScopeArrearsError("DashScope 账户欠费（60s 内跳过请求）")
            client = client_ref[0]
            if client is None or _client_closed(client):
                client = await _client_for_call()
                client_ref[0] = client
            # 诊断：F2 之后前台/后台是两个池，但各自的「send 在飞 / 连接池状态」
            # 都要能看到，否则后台任务会变成盲区（client 标签区分 background#N）。
            llm_diag.send_started(client)
            t_send = time.monotonic()
            try:
                response = await client.post(
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json=payload
                )
            finally:
                dt = time.monotonic() - t_send
                llm_diag.send_finished(client)
                llm_diag.log_state(
                    "nostream_send_finish", client,
                    level=logging.WARNING if dt >= 5.0 else logging.DEBUG,
                    detail={"ms": round(dt * 1000, 1), "background": background,
                            "pool": "background" if background else "shared"},
                )
            response.raise_for_status()
            return response.json()

        # S-1：非流式请求同样有整体墙钟上限；并发闸按「一次重试调用」持有，
        # 释放后再进入 tool_filter 重试轮，不会把等待时间叠成 N 倍。
        deadline = _llm_deadline()

        async def _bounded_call():
            async with self._gate.slot("chat_with_tools"):
                # 剩余时间在拿到槽位之后再算：排队时间也计入整体墙钟。
                remaining = _llm_remaining(deadline)
                if remaining is not None and remaining <= 0:
                    raise LLMRequestTimeout(
                        f"LLM 非流式请求超时（整体上限 {_llm_request_timeout():g}s）",
                        timeout=0.0,
                    )
                try:
                    return await asyncio.wait_for(
                        self._retry_call(
                            _call, on_attempt_failed=_on_attempt_failed),
                        remaining,
                    )
                except asyncio.TimeoutError:
                    raise LLMRequestTimeout(
                        f"LLM 非流式请求超时（{_describe_llm_timeout()}）",
                        timeout=remaining,
                    ) from None

        try:
            # 尝试主提供商，失败时 fallback 到备用提供商
            try:
                result = await _bounded_call()
            except LLMRequestTimeout:
                raise
            except Exception as primary_err:
                fallback_prov = getattr(settings, "FALLBACK_LLM_PROVIDER", "")
                if not fallback_prov or fallback_prov == provider_name:
                    raise primary_err

                fallback_model = getattr(settings, "FALLBACK_LLM_MODEL", "glm-4.7")
                logger.warning(
                    "LLM fallback: %s/%s failed (%s), switching to %s/%s",
                    provider_name, payload.get("model", "?"), primary_err,
                    fallback_prov, fallback_model
                )
                provider_name = fallback_prov
                payload["model"] = fallback_model
                api_key, base_url = _resolve_provider(provider_name)
                headers = {
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json"
                }
                result = await _bounded_call()
        except BaseException as exc:
            # L-3：超时/传输异常说明共享 client 里可能有半死连接 —— 丢弃重建，
            # 下一条请求不再复用它。HTTP 状态错误（4xx/5xx）不丢弃。
            if _is_connection_failure(exc):
                await self._discard_http_client(
                    client_ref[0], reason=f"chat_with_tools:{type(exc).__name__}",
                    background=background)
            if reservation is not None:
                reservation.settle(None)
            raise

        message = result.get("choices", [{}])[0].get("message", {})
        content = message.get("content", "") or ""
        tool_calls = message.get("tool_calls", None)

        # ── tool_filter 拒绝重试循环 ──────────────────────
        if tool_filter and tool_calls:
            for _ in range(max_filter_retries):
                # 检查所有 tool_calls 是否通过 filter
                all_allowed = True
                for tc in tool_calls:
                    func_name = tc.get("function", {}).get("name", "")
                    try:
                        args = json.loads(tc.get("function", {}).get("arguments", "{}"))
                    except json.JSONDecodeError:
                        args = {}
                    if not tool_filter(func_name, args):
                        all_allowed = False
                        break

                if all_allowed:
                    break  # 全部通过，无需重试

                # 把拒绝结果告诉 LLM，让它修正
                messages.append({
                    "role": "assistant",
                    "content": content,
                    "tool_calls": tool_calls,
                })
                for tc in tool_calls:
                    func_name = tc.get("function", {}).get("name", "")
                    try:
                        args = json.loads(tc.get("function", {}).get("arguments", "{}"))
                    except json.JSONDecodeError:
                        args = {}
                    if not tool_filter(func_name, args):
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "content": (
                                f"Error: 不允许调用 {func_name}。"
                                f"请使用允许的路径（/workspace/agent/ 下的文件）。"
                            ),
                        })
                    else:
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "content": "(允许，待执行)",
                        })

                # 让 LLM 重新生成
                result = await self._retry_call(_call)
                message = result.get("choices", [{}])[0].get("message", {})
                content = message.get("content", "") or ""
                tool_calls = message.get("tool_calls", None)
                if not tool_calls:
                    break
        # ── 拒绝重试循环结束 ──────────────────────────────

        # 记录统计（异步，不阻塞主流程）
        actual_model = payload.get("model", model or settings.MAIN_TEXT_MODEL)
        usage = result.get("usage", {}) or {}
        tokens_used = usage.get("total_tokens", 0)
        if reservation is not None:
            reservation.settle(ModelUsage.from_provider_usage(usage))
        self._spawn_stat(provider_name, actual_model, request_type, tokens_used, ledger)

        return {
            "content": content,
            "tool_calls": tool_calls,
            "usage": usage,
        }
    
    def _deepseek_flash_provider_chain(self, provider: Optional[str], model: Optional[str], session_id: Optional[str]) -> Optional[List[str]]:
        """DeepSeek-Flash 的会话粘性路由：M Plan 优先，官方 API 仅兜底。

        没有 session_id 或未配置 M Plan key 时返回 None（保持原有行为）。
        """
        if not session_id:
            return None
        if provider not in (None, "deepseek"):
            return None
        model_name = model or getattr(settings, "MAIN_TEXT_MODEL", "")
        if "flash" not in str(model_name).lower():
            return None
        info = resolve(model_name) or {}
        if info.get("provider") != "deepseek":
            return None
        if not str(getattr(settings, "MINIMAX_PLAN_API_KEY", "") or "").strip():
            return None
        sticky = self._deepseek_flash_sticky.get(session_id)
        if sticky == "deepseek":
            # 本会话曾回退到官方：保持粘性，官方失败再尝试 M Plan
            return ["deepseek", "minimax_plan"]
        # 默认 M Plan（高权重主通道），失败再官方兜底
        return ["minimax_plan", "deepseek"]

    async def chat_with_tools_stream(
        self,
        messages: List[Dict[str, str]],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        request_type: str = "agent_tool_stream",
        reasoning_effort: Optional[str] = None,
        budget_ledger: Optional[RunBudgetLedger] = None,
        budget_reservation: Optional[Reservation] = None,
        session_id: Optional[str] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """流式模型调用（T07：reserve-before-call / settle-after-call）。

        * `budget_reservation`：调用方（AgentExecutor）已经预留时传入，避免重复预留；
          结算仍在这里做（幂等），executor 也会用自己的 usage 视图再 settle 一次。
        * 未传 `budget_ledger` 时使用当前 run 的账本（记忆/画像等后台调用同样被覆盖）。
        """
        ledger = budget_ledger if budget_ledger is not None else current_budget_ledger()
        reservation = budget_reservation
        if reservation is None and ledger is not None:
            reservation = ledger.reserve_model_call(
                input_tokens=self.estimate_tokens(messages), label="llm_stream",
            )
        usage = None
        chain = self._deepseek_flash_provider_chain(provider, model, session_id)
        if chain is None:
            chain = [provider]
        last_exc = None
        try:
            for _idx, _provider in enumerate(chain):
                _emitted = False
                try:
                    # S-1：并发槽位在**整条流**期间持有（一条 LLM 流就是一个 httpcore
                    # HTTP/2 stream）；生成器结束/报错/被 aclose 时释放。
                    async with self._gate.slot("chat_with_tools_stream"):
                        async for event in self._chat_with_tools_stream_impl(
                            messages=messages,
                            provider=_provider,
                            model=model,
                            tools=tools,
                            request_type=request_type,
                            reasoning_effort=reasoning_effort,
                            budget_reservation=reservation,
                            allow_internal_fallback=(chain is None or len(chain) <= 1),
                        ):
                            if event.get("type") == "done":
                                usage = event.get("usage")
                            _emitted = True
                            yield event
                    if session_id and len(chain) > 1 and _provider:
                        # 会话粘性：记住本会话实际使用的 provider
                        self._deepseek_flash_sticky[session_id] = _provider
                        if len(self._deepseek_flash_sticky) > 2048:
                            self._deepseek_flash_sticky.pop(next(iter(self._deepseek_flash_sticky)))
                    return
                except Exception as exc:
                    if _idx < len(chain) - 1 and not _emitted:
                        last_exc = exc
                        logger.warning(
                            f"[LLM] provider={_provider} failed before stream (session={session_id}): "
                            f"{type(exc).__name__}: {exc}; falling back to {chain[_idx + 1]}"
                        )
                        continue
                    raise
            if last_exc is not None:
                raise last_exc
        finally:
            if reservation is not None:
                reservation.settle(usage)

    async def _chat_with_tools_stream_impl(
        self,
        messages: List[Dict[str, str]],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        request_type: str = "agent_tool_stream",
        reasoning_effort: Optional[str] = None,
        budget_reservation: Optional[Reservation] = None,
        allow_internal_fallback: bool = True,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        流式调用LLM支持工具调用（使用共享 httpx 客户端，连接池复用）

        Yields:
            {"type": "token", "content": "..."} - 文本片段
            {"type": "done", "content": "...", "tool_calls": [...]} - 流结束，包含完整信息
        """

        actual_model = model or settings.MAIN_TEXT_MODEL
        provider_name = provider or resolve(actual_model)["provider"]
        api_key, base_url = _resolve_provider(provider_name)

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or settings.MAIN_TEXT_MODEL,
            "messages": messages,
            "stream": True,  # 流式模式
        }

        if tools:
            payload["tools"] = tools

        # DeepSeek 深度思考控制（V4.1 Flash 支持 low/high/max 三档）
        if provider_name in ("deepseek", "minimax_plan"):
            if reasoning_effort in ("low", "high", "max"):
                payload["thinking"] = {"type": "enabled"}
                payload["reasoning_effort"] = reasoning_effort
            elif reasoning_effort == "off":
                payload["thinking"] = {"type": "disabled"}

        # CPA（OpenAI 兼容）：GPT 5.6 Terra / GPT 6 Luna 的思考强度
        if provider_name == "cpa":
            if reasoning_effort in ("low", "high", "max"):
                payload["reasoning_effort"] = reasoning_effort

        # OpenRouter 推理控制（qwen 系默认可能开思考；off 时显式关掉，省 TTFT）
        if provider_name == "openrouter":
            if reasoning_effort in ("low", "high", "max"):
                payload["reasoning"] = {"enabled": True}
                payload["reasoning_effort"] = reasoning_effort
            else:
                payload["reasoning"] = {"enabled": False}
            _or_prov = resolve(actual_model).get("openrouter_provider")
            if _or_prov:
                payload["provider"] = {"only": [_or_prov], "allow_fallbacks": False}

        full_content = ""
        full_reasoning = ""
        tool_calls_data = None
        usage_data = None

        # S-1：整体墙钟从「开始发请求」起算（连接建立 + 流式消费全程）。
        deadline = _llm_deadline()
        idle_timeout = _llm_stream_idle_timeout()

        # L-3：client 通过可变引用持有。超时/传输异常后 ``_discard_http_client``
        # 会关闭并置空共享 client，重试/fallback 必须换新 client —— 不能拿
        # 一条已知半死的连接（Recv-Q 恒定不读）继续发请求。
        client_ref: List[httpx.AsyncClient] = [await self._ensure_http_client()]

        # F1：一次「上游没回响应头」重试的记账（只允许一次，避免放大）。
        #   header_retry_used       —— 本请求是否已经重试过（幂等保护）；
        #   header_retry_exhausted  —— 重试后仍未拿到响应头（收口时不再重复重建）。
        header_retry_used: List[bool] = [False]
        header_retry_exhausted: List[bool] = [False]

        def _send_budget():
            """本次 send 允许的最长等待 + 是否由「send 短超时」决定。

            只有 ``LLM_STREAM_CONNECT_TIMEOUT``（专门的「等响应头」预算）成为
            决定性约束时，超时才能被判定为「请求已发出、上游没回响应头」——
            这也是 F1 唯一允许重试的形态。若整体/空闲上限更小，说明是调用方
            自己把预算收窄了，重试只会超出预算，不做。
            """
            timeout = _llm_next_timeout(deadline, idle_timeout)
            connect_cap = _llm_stream_connect_timeout()
            capped = connect_cap is not None and (
                timeout is None or connect_cap < timeout)
            if capped:
                timeout = connect_cap
            return timeout, capped

        async def _send_once(client, timeout, capped):
            """发一次流式请求并等响应头；超时抛 ``LLMStreamTimeout``。"""
            request = client.build_request(
                "POST",
                f"{base_url}/chat/completions",
                headers=headers,
                json=payload
            )
            if timeout is None:  # 显式关闭上限：保留旧行为
                llm_diag.send_started(client)
                llm_diag.log_state("send_start", client)
                t_send = time.monotonic()
                try:
                    return await client.send(request, stream=True)
                finally:
                    llm_diag.send_finished(client)
                    llm_diag.log_state(
                        "send_finish", client, level=logging.DEBUG,
                        detail={"ms": round((time.monotonic() - t_send) * 1000, 1)},
                    )
            llm_diag.send_started(client)
            llm_diag.log_state("send_start", client)
            t_send = time.monotonic()
            try:
                return await asyncio.wait_for(
                    client.send(request, stream=True), timeout)
            except asyncio.TimeoutError:
                llm_diag.send_timed_out(client)
                # 卡死现场取证：send 等不到响应头时，把 client 的池/h2 流槽/
                # socket TCP 状态与 Recv-Q 一次性写进日志（只读、低频）。
                llm_diag.log_state(
                    "send_timeout", client, level=logging.WARNING,
                    detail={
                        "timeout_s": timeout,
                        "idle_s": idle_timeout,
                        "client": llm_diag.describe_client(client),
                    },
                )
                logger.warning(
                    "[LLM] 流式连接 %.1fs 内未建立（%s%s）：疑似上游无响应/"
                    "HTTP/2 max_streams 流槽位等不到",
                    timeout, _describe_llm_timeout(),
                    "，send 短超时" if capped else "",
                )
                raise LLMStreamTimeout(
                    f"LLM 流式连接在 {timeout:g}s 内未建立（{_describe_llm_timeout()}"
                    f"{'，send 短超时' if capped else ''}）："
                    "上游无响应 / HTTP/2 流槽位等不到",
                    timeout=timeout,
                ) from None
            finally:
                llm_diag.send_finished(client)
                llm_diag.log_state(
                    "send_finish", client, level=logging.DEBUG,
                    detail={"ms": round((time.monotonic() - t_send) * 1000, 1)},
                )

        async def _connect():
            """建立流式连接（可重试，带整体墙钟上限 + send 短超时）。

            关键点：httpcore 的 ``_max_streams_semaphore.acquire()`` 在
            ``client.send()`` 内部且**不受任何 httpx timeout 约束**。这里用
            ``wait_for`` 包住 send，把「等 HTTP/2 流槽位」的永久挂起变成
            ``llm_stream_timeout`` 有界失败。

            另外用 ``LLM_STREAM_CONNECT_TIMEOUT``（默认 30s）给 send 单独设
            更短的超时：真机上「4–5 条对话后卡死」要等满空闲上限 120s 才暴露，
            一次事故 ≈ 2×120s；30s 能更早发现半死连接并触发重建。

            F1（本函数的核心）：根因结论是「请求已发出、上游 120s 没回响应头」，
            而这几乎必然是一次性的僵尸连接/网络抖动。因此在 **send 阶段、
            由 send 短超时判定、且尚未产出任何 token** 时，丢弃旧 client 后用
            **新 client 在同一请求内重试一次**；仍拿不到响应头才升级为
            ``error_code=llm_upstream_header_timeout``（与 ``llm_stream_timeout``
            区分：前者是「重试后仍无响应头」）。重试只允许一次。

            边界：一旦有 token 产出（响应头已到、流中途静默），走的是
            ``_aiter_with_deadline`` 的空闲超时路径，**永不重试**（会重复输出）。
            """
            client = client_ref[0]
            if provider_name == "qwen" and is_arrears_active():
                raise DashScopeArrearsError("DashScope 账户欠费（60s 内跳过请求）")
            if client is None or _client_closed(client):
                # 上一次尝试已经把共享 client 丢弃（超时/传输异常）：
                # 重试或 fallback 换新 client，绝不复用关闭的池。
                client = await self._ensure_http_client()
                client_ref[0] = client
            timeout, capped = _send_budget()
            if timeout is not None and timeout <= 0:
                raise LLMStreamTimeout(
                    f"LLM 流式请求超时（{_describe_llm_timeout()}）：已无剩余时间",
                    timeout=0.0,
                )
            try:
                return await _send_once(client, timeout, capped)
            except LLMStreamTimeout:
                if not _should_retry_header_timeout(
                        capped=capped, already_retried=header_retry_used[0],
                        deadline=deadline):
                    raise
                # 先丢弃旧 client（= 计一次重建）；只有真的丢成功才重试 ——
                # 阈值 N>1 或外部 client 视为「不换连接」，重试同一 client 没有意义。
                dropped = await self._discard_http_client(
                    client, reason="upstream_header_timeout")
                if not dropped:
                    raise
                header_retry_used[0] = True
                llm_diag.note_header_timeout_retry()
                retry_client = await self._ensure_http_client()
                client_ref[0] = retry_client
                retry_timeout, retry_capped = _send_budget()
                logger.warning(
                    "[LLM] 上游无响应头（send 短超时 %ss）：已丢弃半死 client，"
                    "用新 client 在同一请求内重试一次（剩余预算 %ss）",
                    timeout,
                    -1 if retry_timeout is None else retry_timeout,
                )
                llm_diag.log_state(
                    "header_timeout_retry", retry_client, level=logging.WARNING,
                    detail={"first_timeout_s": timeout,
                            "retry_timeout_s": retry_timeout,
                            "retried": True},
                )
                if retry_timeout is not None and retry_timeout <= 0:
                    header_retry_exhausted[0] = True
                    llm_diag.note_upstream_header_timeout()
                    raise LLMStreamTimeout(
                        f"LLM 流式连接未建立（{_describe_llm_timeout()}）："
                        "重试前已无剩余时间，上游无响应头",
                        error_code="llm_upstream_header_timeout",
                        timeout=0.0,
                    ) from None
                try:
                    return await _send_once(
                        retry_client, retry_timeout, retry_capped)
                except LLMStreamTimeout:
                    header_retry_exhausted[0] = True
                    llm_diag.note_upstream_header_timeout()
                    logger.warning(
                        "[LLM] 新 client 重试后仍无响应头（%.1fs）："
                        "判定 error_code=llm_upstream_header_timeout（重试仅一次，不再放大）",
                        retry_timeout if retry_timeout is not None else -1.0,
                    )
                    raise LLMStreamTimeout(
                        f"LLM 流式连接在 {retry_timeout:g}s 内仍未建立"
                        "（丢弃半死 client 并重试一次后仍无响应头）："
                        "上游无响应 / 连接已失效",
                        error_code="llm_upstream_header_timeout",
                        timeout=retry_timeout,
                    ) from None

        def _should_retry_header_timeout(*, capped, already_retried,
                                         deadline) -> bool:
            """F1 重试判据：send 短超时判定 + 未重试过 + 开关打开 + 预算够。"""
            if already_retried or not capped or not _llm_header_retry_enabled():
                return False
            remaining = _llm_remaining(deadline)
            if remaining is None:
                return True
            return remaining > _llm_header_retry_min_remaining()

        # T07：重试的供应商请求 usage 无法确认，计入当前 run 账本（不当 0）。
        _retry_charge = getattr(settings, "RUN_BUDGET_UNKNOWN_RETRY_TOKENS", 1024)

        def _on_attempt_failed(exc):
            if budget_reservation is not None:
                budget_reservation.charge_retry_unknown(
                    reason=f"provider_retry:{type(exc).__name__}",
                    input_tokens=max(budget_reservation.input_tokens, _retry_charge),
                )

        # 诊断：从「准备发请求」到「响应彻底关闭」之间，这条上游流都算在飞
        # （包含等响应头 —— 卡死现场往往就发生在这一段）。
        llm_diag.stream_started(client_ref[0])
        llm_diag.log_state("stream_start", client_ref[0])
        t_stream = time.monotonic()

        # 尝试主提供商，失败时 fallback 到备用提供商
        try:
            response = await self._retry_call(_connect, on_attempt_failed=_on_attempt_failed)
        except LLMRequestTimeout as exc:
            # 超时是明确判定：不再尝试备用提供商（剩余时间只会更少），
            # 但共享 client 里的半死连接必须先丢弃。
            #
            # F1：重试已经走过一次「丢弃 → 换新 client」；重试本身也失败时
            # **不再丢弃第二个 client**（新 client 的连接已随 wait_for 取消被
            # httpcore 终止，留着它下一次请求会正常新建连接）。否则一次事故会
            # 被记成两次重建，把「重建次数」这个读数污染成失败次数。
            llm_diag.stream_finished(client_ref[0], error=True)
            llm_diag.log_state(
                "stream_failed", client_ref[0], level=logging.WARNING,
                detail={"error": getattr(exc, "error_code", "llm_request_timeout"),
                        "client": llm_diag.describe_client(client_ref[0])},
            )
            if not header_retry_exhausted[0]:
                await self._discard_http_client(
                    client_ref[0],
                    reason=(
                        f"connect_timeout:"
                        f"{getattr(exc, 'error_code', 'llm_request_timeout')}"),
                )
            raise
        except Exception as primary_err:
            if _is_connection_failure(primary_err):
                # RemoteProtocolError / ReadTimeout 等：连接层失败，丢弃重建。
                await self._discard_http_client(
                    client_ref[0],
                    reason=f"connect:{type(primary_err).__name__}",
                )
            fallback_prov = (
                getattr(settings, "FALLBACK_LLM_PROVIDER", "")
                if allow_internal_fallback else ""
            )
            if not fallback_prov or fallback_prov == provider_name:
                llm_diag.stream_finished(client_ref[0], error=True)
                llm_diag.log_state(
                    "stream_failed", client_ref[0], level=logging.WARNING,
                    detail={"error": f"connect:{type(primary_err).__name__}",
                            "client": llm_diag.describe_client(client_ref[0])},
                )
                raise primary_err

            fallback_model = getattr(settings, "FALLBACK_LLM_MODEL", "glm-4.7")
            logger.warning(
                "LLM fallback: %s/%s failed (%s), switching to %s/%s",
                provider_name, payload.get("model", "?"), primary_err,
                fallback_prov, fallback_model
            )
            provider_name = fallback_prov
            payload["model"] = fallback_model
            payload.pop("thinking", None)  # DeepSeek 特定参数，fallback 时移除
            payload.pop("reasoning_effort", None)  # DeepSeek/CPA 特定参数，fallback 时移除
            api_key, base_url = _resolve_provider(provider_name)
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json"
            }
            try:
                response = await self._retry_call(
                    _connect, on_attempt_failed=_on_attempt_failed)
            except BaseException:
                llm_diag.stream_finished(client_ref[0], error=True)
                raise
        except BaseException:
            # 生成器在「等响应头」期间被外部关闭（SSE 客户端断开 / run 被取消）：
            # GeneratorExit / CancelledError 不是 Exception，必须单独收口，
            # 否则 inflight 计数会随中断单调增长（把观测器本身变成泄漏源）。
            llm_diag.stream_finished(client_ref[0], error=True)
            raise

        # 拿到响应头 = 连接是活的（HTTP 状态错误不归这里判）。
        self._note_client_healthy()

        # 流式消费阶段的连接层失败同样要丢弃共享 client：真机卡死时响应头
        # 可能已经回来（socket Recv-Q 有未读字节），但流再也不推进 ——
        # 这种半死连接如果留着，下一条请求会继续踩同一个坑。
        fatal_reason: Optional[str] = None
        stream_ok = False
        ended_by = "unknown"
        try:
            response.raise_for_status()

            async for data in _aiter_with_deadline(
                _parse_sse_events(response),
                deadline=deadline,
                idle_timeout=idle_timeout,
                label="stream",
            ):
                if data == "[DONE]":
                    # 注意：这里 break 后 ``response.aclose()`` 只释放信号量，
                    # httpcore 不会补发 RST_STREAM —— 服务端那条流可能仍是
                    # 半开。``ended_by`` 就是为了量出「有多少条流是这样结束的」。
                    ended_by = "done_marker"
                    break

                try:
                    parsed = json.loads(data)
                    if "usage" in parsed:
                        usage_data = parsed["usage"]
                    choices = parsed.get("choices", [])
                    if not choices:
                        continue  # 某些模型的中间 chunk choices 为空，跳过
                    choice = choices[0]

                    # 处理增量内容
                    delta = choice.get("delta", {})
                    content_chunk = delta.get("content", "")

                    if content_chunk:
                        # 过滤 XML 工具调用标签和 "🔧 执行工具:" 文本
                        import re as _ft
                        if _ft.search(r'</?invoke[^>]*>|</?parameter[^>]*>|🔧\s*执行工具:', content_chunk):
                            full_content += content_chunk  # 累积到 full_content 但不发送给用户
                        else:
                            full_content += content_chunk
                            yield {"type": "token", "content": content_chunk}

                    # 深度思考过程（deepseek 用 reasoning_content；OpenRouter 用 reasoning）
                    reasoning_chunk = delta.get("reasoning_content", "") or delta.get("reasoning", "") or ""
                    if reasoning_chunk:
                        full_reasoning += reasoning_chunk
                        yield {"type": "reasoning", "content": reasoning_chunk}

                    # 处理 tool_calls（在流的最后部分）
                    delta_tool_calls = delta.get("tool_calls", None)
                    if delta_tool_calls:
                        # 累积 tool_calls 信息
                        if tool_calls_data is None:
                            tool_calls_data = []

                        for tc in delta_tool_calls:
                            idx = tc.get("index", 0)
                            # 找到或创建对应的 tool_call
                            while len(tool_calls_data) <= idx:
                                tool_calls_data.append({
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""}
                                })

                            # 更新信息
                            if tc.get("id"):
                                tool_calls_data[idx]["id"] = tc["id"]
                            if tc.get("function", {}).get("name"):
                                tool_calls_data[idx]["function"]["name"] = tc["function"]["name"]
                            arg_chunk = tc.get("function", {}).get("arguments", "")
                            if arg_chunk:
                                tool_calls_data[idx]["function"]["arguments"] += arg_chunk
                                # 推 tool_call_arg 流（Gen 2 IM Agent 灰度字用）
                                yield {
                                    "type": "tool_call_arg",
                                    "tool_index": idx,
                                    "content": arg_chunk,
                                    "tool_name": tool_calls_data[idx]["function"]["name"] or "",
                                }

                except json.JSONDecodeError:
                    continue
            stream_ok = True
            if ended_by == "unknown":
                ended_by = "eof"
        except LLMRequestTimeout as stream_exc:
            fatal_reason = (
                f"stream_timeout:"
                f"{getattr(stream_exc, 'error_code', 'llm_stream_timeout')}")
            ended_by = "timeout"
            raise
        except httpx.TransportError as stream_exc:
            fatal_reason = f"stream_transport:{type(stream_exc).__name__}"
            ended_by = f"transport:{type(stream_exc).__name__}"
            raise
        finally:
            try:
                await response.aclose()
            except Exception:  # noqa: BLE001 - 收尾失败不覆盖真实错误
                logger.debug("[LLM] response.aclose failed", exc_info=True)
            llm_diag.stream_finished(
                client_ref[0], error=fatal_reason is not None)
            llm_diag.note_stream_end(ended_by)
            llm_diag.log_state(
                "stream_finish", client_ref[0],
                level=logging.WARNING if fatal_reason else logging.DEBUG,
                detail={"error": fatal_reason, "ended_by": ended_by,
                        "ms": round((time.monotonic() - t_stream) * 1000, 1)},
            )
            if fatal_reason is not None:
                await self._discard_http_client(
                    client_ref[0], reason=fatal_reason)
            elif stream_ok:
                # 完整消费完一条流 = 连接健康。
                self._note_client_healthy()
        
        # 清理 full_content 中残留的 XML 工具调用标签
        import re as _re
        full_content = _re.sub(r'</?invoke[^>]*>|</?parameter[^>]*>', '', full_content).strip()
        
        # 如果模型在文本中写了 "🔧 执行工具: xxx" 但实际未触发 tool_call，自动识别并创建工具调用
        if tool_calls_data is None:
            _fake_tool_pattern = _re.compile(r'🔧\s*执行工具:\s*([\w_]+)')
            _fake_match = _fake_tool_pattern.search(full_content)
            if _fake_match:
                _tool_name = _fake_match.group(1)
                # 如果是已知工具，创建 tool_call
                from services.tool_registry import get_tool
                if get_tool(_tool_name) is not None:
                    tool_calls_data = [{
                        "id": f"call_{int(time.monotonic()*1000)}",
                        "type": "function",
                        "function": {
                            "name": _tool_name,
                            "arguments": "{}"
                        }
                    }]
                # 从文本中去掉这一行
                full_content = _fake_tool_pattern.sub('', full_content).strip()
        
        # 从文本中去掉 "🔧 执行工具: xxx" 模式（防止模型模仿格式输出）
        _tool_pattern_all = _re.compile(r'🔧\s*执行工具:\s*[\w_]+')
        full_content = _tool_pattern_all.sub('', full_content).strip()
        
        # 流结束，返回完整信息
        # 如果 DeepSeek 使用了 XML 格式的工具调用 (<invoke name="xxx">),
        # 但 JSON 解析未识别到 tool_calls，则从文本中提取
        if tool_calls_data is None:
            _invoke_pattern = _re.compile(r'<invoke\s+name="([^"]+)"\s*>')
            _match = _invoke_pattern.search(full_content)
            if _match:
                _tool_name = _match.group(1)
                # 提取参数（如果有）
                _params = {}
                _param_pattern = _re.compile(r'<parameter\s+name="([^"]+)">([^<]*)</parameter>')
                for _pm in _param_pattern.finditer(full_content):
                    _params[_pm.group(1)] = _pm.group(2)
                # 构建标准 tool_call 格式
                if not _params:
                    _params = {"query": full_content.split('>')[0].split('"')[1] if '"' in full_content.split('>')[0] else ""}
                tool_calls_data = [{
                    "id": f"call_{int(time.monotonic()*1000)}",
                    "type": "function",
                    "function": {
                        "name": _tool_name,
                        "arguments": json.dumps(_params, ensure_ascii=False)
                    }
                }]
        # 记录统计（异步，不阻塞主流程）
        tokens_used = usage_data.get("total_tokens", 0) if usage_data else 0
        self._spawn_stat(provider_name, payload.get("model", ""), request_type,
                         tokens_used, current_budget_ledger())

        yield {
            "type": "done",
            "content": full_content,
            "reasoning_content": full_reasoning,
            "tool_calls": tool_calls_data,
            # T07：usage 随 done 事件透传（追加字段，旧调用方忽略即可）。
            "usage": usage_data,
            "usage_known": usage_data is not None,
        }
    
    @staticmethod
    def estimate_tokens(text) -> int:
        """预估 token 数量（中英文混合场景）。

        中文每个字符约 1.5 tokens，英文约 4 chars/token。
        接受 str 或 List[Dict]，后者会先序列化为 JSON 再估算。
        """
        from services.message_compactor import estimate_tokens as _est
        return _est(text)
    
    async def _record_stat(self, provider: str, model: str, request_type: str, tokens_used: int = 0):
        """记录LLM调用统计"""
        db = SessionLocal()
        try:
            stat = LLMStat(
                provider=provider,
                model=model,
                request_type=request_type,
                tokens_used=tokens_used
            )
            db.add(stat)
            db.commit()
        except Exception as e:
            logger.error(f"Failed to record LLM stat: {e}")
        finally:
            db.close()

    def _spawn_stat(self, provider: str, model: str, request_type: str,
                    tokens_used: int = 0, ledger: Optional[RunBudgetLedger] = None) -> None:
        """记录统计（非阻塞），并把任务登记到来源 run。

        T07：统计不是“无归属免费任务”。有 run 账本时登记 label 与 owner_run_id，
        便于对账；没有 run 上下文时保持旧行为（不可能凭空造一个 run）。
        """
        try:
            task = asyncio.create_task(
                self._record_stat(provider, model, request_type, tokens_used)
            )
        except RuntimeError as exc:  # 无运行中的事件循环（同步关闭阶段）
            logger.debug("[LLM] stat task skipped (no running loop): %s", exc)
            return
        if ledger is not None:
            ledger.track_task(task, "llm_stat")

# 全局LLM服务实例
llm_service = LLMService()
