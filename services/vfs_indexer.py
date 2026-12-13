"""
VFS Indexer - VFS 文件自动索引调度器

流程:
1. 读取文件内容（通过 VFS cat / COS 直接读取）
2. LLM 语义分块（失败时自动回退到段落分块）
3. 删除该文件的旧向量（文件更新/覆盖时）
4. 批量嵌入
5. 写入 COS 向量桶（index: idx-{agent_hash}-kb）

P0-1 修复要点：
* ``run()`` 不再经过同步的 ``LlmChunker.chunk()``（其内部 ``asyncio.run``
  会在已有事件循环时抛 ``RuntimeError``），改用 ``achunk()`` 直接 await。
* ``run()`` **返回结构化结果**（``ok`` / ``status`` / ``error``），不再吞掉
  异常后让调用方以为成功；最近一次结果同时写入进程内状态表，可用
  :func:`get_index_status` / :func:`wait_for_index` 查询（上传入口 / 测试用）。
* 提供 :func:`schedule_index`：在线程里 fire-and-forget 执行索引，并显式复制
  contextvars（Runtime），避免新线程丢向量目录 / 存储后端。

P0-2 / I-1 修复要点（索引线程事件循环隔离）：
* 每次 ``run()`` 使用**独占的 LLMService 实例**（:meth:`VfsIndexer._create_llm`），
  其 httpx client 只在**本线程的事件循环**里懒加载。绝不复用
  ``llm_service._http_client``（http2 连接池绑定主 loop，跨 loop 会报
  ``Event loop is closed`` 或永久挂起）。
* 无论成功/失败，``finally`` 里 ``aclose`` 该 client（:meth:`VfsIndexer._close_llm`），
  不让连接池泄漏到下一次索引。
* 语义分块的硬超时由 :meth:`LlmChunker.achunk` 负责（``SEMANTIC_CHUNK_TIMEOUT``），
  超时回退非语义分块，索引线程不会永久停在 ``running``。
"""

import asyncio
import contextvars
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, Optional

from services.llm_chunker import LlmChunker
from services.vector_search_service import (
    VectorSearchService,
)

logger = logging.getLogger(__name__)

# 可索引的纯文本扩展名（与 VirtualFileSystem._should_vectorize 保持一致）
INDEXABLE_TEXT_EXTS = (".md", ".txt")
# Agent 基础配置文件（人设/引导/画像），不是知识库 —— 与 VFS 侧黑名单一致
INDEX_BLACKLIST = {"soul.md", "identity.md", "user.md", "memory.md", "BOOTSTRAP.md"}

_STATUS_LOCK = threading.Lock()
_STATUS_MAX = 256
_LAST_RESULTS: "OrderedDict[tuple, Dict[str, Any]]" = OrderedDict()
_INDEX_THREADS: Dict[tuple, threading.Thread] = {}


def is_indexable_path(path: str) -> bool:
    """该 VFS 路径是否应在写入后触发向量索引。"""
    if not path:
        return False
    if os.path.basename(path) in INDEX_BLACKLIST:
        return False
    return path.lower().endswith(INDEXABLE_TEXT_EXTS)


def _status_key(agent_hash: str, file_path: str) -> tuple:
    return (agent_hash or "", file_path or "")


def _record_status(result: Dict[str, Any]) -> None:
    key = _status_key(result.get("agent_hash", ""), result.get("file_path", ""))
    with _STATUS_LOCK:
        _LAST_RESULTS[key] = dict(result, updated_at=time.time())
        _LAST_RESULTS.move_to_end(key)
        while len(_LAST_RESULTS) > _STATUS_MAX:
            _LAST_RESULTS.popitem(last=False)


def get_index_status(agent_hash: str, file_path: str) -> Optional[Dict[str, Any]]:
    """读取某个 (agent, file) 最近一次索引结果；从未索引过返回 None。"""
    with _STATUS_LOCK:
        result = _LAST_RESULTS.get(_status_key(agent_hash, file_path))
        return dict(result) if result else None


def wait_for_index(
    agent_hash: str, file_path: str, timeout: float = 10.0
) -> Optional[Dict[str, Any]]:
    """等待后台索引结束并返回最终结果（超时返回当前状态，可能仍是 running）。"""
    key = _status_key(agent_hash, file_path)
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        with _STATUS_LOCK:
            thread = _INDEX_THREADS.get(key)
            result = _LAST_RESULTS.get(key)
            snapshot = dict(result) if result else None
        if thread is not None and not thread.is_alive():
            with _STATUS_LOCK:
                result = _LAST_RESULTS.get(key)
                _INDEX_THREADS.pop(key, None)
                return dict(result) if result else snapshot
        if snapshot is not None and snapshot.get("status") != "running":
            return snapshot
        if time.monotonic() >= deadline:
            return snapshot
        time.sleep(0.02)


def schedule_index(agent_hash: str, file_path: str) -> Dict[str, Any]:
    """后台线程执行一次索引（fire-and-forget），返回调度状态。

    复制调用方 contextvars：索引器内的 Runtime 解析（向量目录 / 存储后端）
    必须与发起请求一致。
    """
    key = _status_key(agent_hash, file_path)
    running = {
        "ok": False,
        "agent_hash": agent_hash or "",
        "file_path": file_path or "",
        "status": "running",
        "chunks": 0,
        "indexed": 0,
        "index": "",
        "error": "",
    }
    with _STATUS_LOCK:
        _LAST_RESULTS[key] = dict(running, updated_at=time.time())
        _LAST_RESULTS.move_to_end(key)
        while len(_LAST_RESULTS) > _STATUS_MAX:
            _LAST_RESULTS.popitem(last=False)

    ctx = contextvars.copy_context()

    def _target():
        try:
            asyncio.run(VfsIndexer(agent_hash=agent_hash, file_path=file_path).run())
        except BaseException as exc:  # noqa: BLE001 - run() 必须不静默
            logger.error(
                "[VFS Index] 后台索引线程异常: %s - %s", file_path, exc, exc_info=True
            )
            result = dict(running)
            result.update(
                status="error", ok=False, error=f"后台索引线程异常: {exc}"
            )
            _record_status(result)

    thread = threading.Thread(target=ctx.run, args=(_target,), daemon=True)
    with _STATUS_LOCK:
        _INDEX_THREADS[key] = thread
    thread.start()
    return {"scheduled": True, "status": "running", "file_path": file_path}


class VfsIndexer:
    """VFS 文件自动索引调度器"""

    def __init__(self, agent_hash: str, file_path: str):
        self.agent_hash = agent_hash
        self.file_path = file_path
        # I-1：LLM 实例与 chunker 在 run() 内按「每次索引」创建，保证其
        # httpx client 只在执行索引的那个事件循环里创建并被关闭。
        self._llm = None
        self._chunker = None
        self._vector_service = VectorSearchService(agent_hash=agent_hash)

    async def run(self) -> Dict[str, Any]:
        """执行索引流程，返回结构化结果（不向调用方抛异常）。

        返回字段：``ok`` / ``status`` / ``error`` / ``chunks`` / ``indexed`` /
        ``index`` / ``agent_hash`` / ``file_path``。
        ``status`` ∈ ``indexed``（成功写入）/ ``skipped``（空文件或不可读）/
        ``unconfigured``（embedding 未配置）/ ``error``（其它失败）。
        """
        result: Dict[str, Any] = {
            "ok": False,
            "agent_hash": self.agent_hash or "",
            "file_path": self.file_path or "",
            "status": "error",
            "chunks": 0,
            "indexed": 0,
            "index": self._get_index_name(),
            "error": "",
        }

        try:
            # 0. 独占 LLM + 分块器（见类文档 I-1）
            self._llm = self._create_llm()
            self._chunker = LlmChunker(llm=self._llm)

            # 1. 读取文件内容
            content = await self._read_file()
            if not content:
                result.update(status="skipped", error="文件为空或无法读取")
                logger.warning(
                    "[VFS Index] 跳过（%s）: %s", result["error"], self.file_path
                )
                return result

            # 2. LLM 语义分块（async 入口，避免嵌套 asyncio.run）
            chunks = await self._chunker.achunk(
                content, self.file_path, self.agent_hash
            )
            if not chunks:
                result.update(status="skipped", error="无有效分块")
                logger.warning(
                    "[VFS Index] 跳过（%s）: %s", result["error"], self.file_path
                )
                return result
            result["chunks"] = len(chunks)

            # 3. 删除该文件的旧向量（先清理再写入）
            await self._delete_file_vectors()

            # 4. 批量嵌入
            texts = [c.content for c in chunks]
            vectors = await self._vector_service.embed_batch(texts)

            valid_pairs = [
                (c, v) for c, v in zip(chunks, vectors) if v
            ]
            if not valid_pairs:
                reason = (
                    getattr(self._vector_service, "last_embed_error", None)
                    or "embedding 返回空向量"
                )
                result.update(
                    status=_classify_embedding_failure(reason),
                    error=f"embedding 不可用: {reason}",
                )
                logger.error(
                    "[VFS Index] 索引失败（embedding 不可用）: %s - %s",
                    self.file_path,
                    reason,
                )
                return result

            # 5. 写入索引
            index_name = result["index"]
            items = []
            for chunk, vec in valid_pairs:
                items.append({
                    "key": f"vfs::{self.file_path}::{chunk.chunk_id}",
                    "text": chunk.content,
                    "metadata": {
                        "source": "vfs_index",
                        "file_path": self.file_path,
                        "chunk_id": chunk.chunk_id,
                        "headings": json.dumps(chunk.headings, ensure_ascii=False),
                        "text": chunk.content[:500],  # 搜索展示用
                    },
                })

            await self._vector_service.index_batch(items, index_name)
            result.update(
                ok=True,
                status="indexed",
                indexed=len(items),
                error="",
            )
            logger.info(
                "[VFS Index] 已索引 %d 块: %s -> %s",
                len(items),
                self.file_path,
                index_name,
            )
            return result

        except Exception as e:
            result.update(status="error", error=f"{type(e).__name__}: {e}")
            logger.error(
                "[VFS Index] 索引失败: %s - %s", self.file_path, e, exc_info=True
            )
            return result
        finally:
            await self._close_llm()
            _record_status(result)

    def _create_llm(self):
        """创建索引线程**独占**的 LLMService 实例（不返回单例）。

        先 import 再构造：``services.llm_service`` 会拉起模型/预算等较重的
        依赖，只在真正索引时才需要。
        """
        from services.llm_service import LLMService
        return LLMService()

    async def _close_llm(self) -> None:
        """关闭本次索引自建的 httpx client（失败只记日志，不影响终态）。"""
        llm = self._llm
        if llm is None:
            return
        try:
            await llm.close_http_client()
        except Exception as exc:  # noqa: BLE001 - 关闭失败不能掩盖索引结果
            logger.warning(
                "[VFS Index] 关闭索引线程 http client 失败: %s - %s",
                self.file_path, exc,
            )

    async def _read_file(self) -> Optional[str]:
        """读取文件内容"""
        try:
            from services.virtual_filesystem import VirtualFileSystem
            vfs = VirtualFileSystem(agent_hash=self.agent_hash)
            content = vfs.cat(self.file_path)
            if content and not content.startswith("Error"):
                return content
            return None
        except Exception as e:
            logger.debug(f"[VFS Index] read_file failed: {e}")
            return None

    async def _delete_file_vectors(self):
        """删除该文件的所有现有向量索引"""
        try:
            index_name = self._get_index_name()
            key_prefix = f"vfs::{self.file_path}::"

            keys = await asyncio.to_thread(
                self._vector_service.list_keys_by_prefix, index_name, key_prefix
            )

            if keys:
                await self._vector_service.delete(keys, index_name)
                logger.info(
                    f"[VFS Index] Deleted {len(keys)} old vectors for {self.file_path}"
                )
        except Exception as e:
            logger.warning(
                f"[VFS Index] Failed to delete old vectors for {self.file_path}: {e}"
            )

    def _get_index_name(self) -> str:
        """获取索引名称"""
        return self._vector_service._get_index_name("kb")


def _classify_embedding_failure(reason: str) -> str:
    """把 embedding 失败原因归为 unconfigured / error（供 HTTP 与状态表使用）。"""
    text = (reason or "").lower()
    if "not configured" in text or "未配置" in text:
        return "unconfigured"
    return "error"
