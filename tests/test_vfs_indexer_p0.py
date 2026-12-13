"""P0-1 / 链路验证：VfsIndexer 嵌套 asyncio.run 修复 + 失败可见。

先红证据（基线 f509c2f）：
* ``LlmChunker.chunk()`` 在已有事件循环里调用 ``asyncio.run`` →
  ``RuntimeError: asyncio.run() cannot be called from a running event loop``；
* ``VfsIndexer.run()`` 吞掉异常、返回 None，调用方无法知道索引失败。

本文件用**假 embedding**（固定 1024 维向量，monkeypatch ``embed`` /
``embed_batch``）验证索引结构与检索链路，不依赖任何真实 key / 网络。
"""

import asyncio
import contextvars
import json
import os
import threading

import pytest

from config import settings
import app_runtime
from services.vector_search_service import VECTOR_DIMENSION, VectorSearchService


def _fake_vec(text=None):
    # 固定向量：所有文本同向，cosine=1，足够验证「写入 → 查得到」。
    return [0.1] * VECTOR_DIMENSION


@pytest.fixture()
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "VECTOR_STORAGE_BACKEND", "numpy")
    rt = app_runtime.create_test_runtime(tmp_path / "rt")
    token = app_runtime.set_runtime(rt)
    try:
        yield rt
    finally:
        app_runtime.reset_runtime(token)


@pytest.fixture()
def fake_embedding(monkeypatch):
    async def _embed(self, text):
        return _fake_vec(text)

    async def _embed_batch(self, texts):
        return [_fake_vec(t) for t in texts]

    monkeypatch.setattr(VectorSearchService, "embed", _embed)
    monkeypatch.setattr(VectorSearchService, "embed_batch", _embed_batch)


def _run_in_thread_with_context(fn):
    """模拟生产路径：调用方已持有 contextvars，线程内 asyncio.run。"""
    box = {}

    def _target():
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 - 断言线程内不抛
            box["error"] = exc

    ctx = contextvars.copy_context()
    thread = threading.Thread(target=ctx.run, args=(_target,))
    thread.start()
    thread.join()
    return box


def test_chunk_inside_running_loop_does_not_raise():
    """P0-1 根因：已有事件循环时 chunk() 不能再嵌套 asyncio.run。"""
    from services.llm_chunker import LlmChunker

    async def _inside_loop():
        chunker = LlmChunker()
        # <=3 行 → 不调用 LLM，直接返回全文块（测试无需网络）
        return chunker.chunk("第一行\n第二行", "/workspace/kb/durian.md", "abcd")

    chunks = asyncio.run(_inside_loop())
    assert len(chunks) == 1
    assert "第一行" in chunks[0].content


def test_indexer_thread_with_running_loop_indexes_with_fake_embedding(
    runtime, fake_embedding
):
    """生产路径（线程 + asyncio.run）不再抛错，且假 embedding 下 entries.json 非空。"""
    from services.vfs_indexer import VfsIndexer

    indexer = VfsIndexer("abcd", "/workspace/kb/durian.md")

    async def _fake_read():
        return "# 榴莲\nMANGOSTEEN-42\n第二行内容"

    indexer._read_file = _fake_read

    box = _run_in_thread_with_context(lambda: asyncio.run(indexer.run()))
    assert "error" not in box, f"索引线程仍抛异常: {box.get('error')!r}"

    result = box["result"]
    assert result["ok"] is True, result
    assert result["status"] == "indexed", result
    assert result["indexed"] >= 1, result

    entries_path = os.path.join(
        runtime.vector_root, "idx-abcd-kb", "entries.json"
    )
    assert os.path.isfile(entries_path), "索引目录没有 entries.json"
    entries = json.load(open(entries_path, "r", encoding="utf-8"))
    assert entries, "entries.json 为空（索引没有真正写入）"
    assert any("MANGOSTEEN-42" in (e.get("metadata", {}).get("text") or "") for e in entries)

    # 检索链路：同一向量空间下必须能命中刚写入的块
    hits = asyncio.run(
        VectorSearchService(agent_hash="abcd").search(
            "MANGOSTEEN-42", index="idx-abcd-kb", top_k=3
        )
    )
    assert hits, "写入索引后检索不到（链路断开）"
    assert "durian.md" in hits[0]["key"]


def test_indexer_failure_is_visible_not_silent(runtime, monkeypatch):
    """无 embedding 配置时 run() 必须返回 ok:false + 明确状态，并写入状态表。"""
    from services.vfs_indexer import VfsIndexer, get_index_status

    monkeypatch.setattr(settings, "QWEN_API_KEY", "")
    monkeypatch.delenv("QWEN_API_KEY", raising=False)

    indexer = VfsIndexer("abcd", "/workspace/kb/note.md")

    async def _fake_read():
        return "第一行\n第二行"

    indexer._read_file = _fake_read

    result = asyncio.run(indexer.run())

    assert result["ok"] is False, result
    assert result["status"] == "unconfigured", result
    assert "not configured" in result["error"], result

    status = get_index_status("abcd", "/workspace/kb/note.md")
    assert status is not None
    assert status["ok"] is False
    assert status["status"] == "unconfigured"
    assert "not configured" in status["error"]
