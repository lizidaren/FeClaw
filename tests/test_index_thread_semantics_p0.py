"""P0 回归：索引线程事件循环隔离（I-1）/ 语义检索下限（I-2）/ 索引终态出口（I-3）。

先红证据（基线 9d65293，实测见 ``notes/refactor/verify/e2e/modules/knowledge/``）：

* **I-1** 索引线程里的 LLM 语义分块走 ``llm_service`` 单例 ``_http_client``
  （http2、懒加载绑定主事件循环）。``services/vfs_indexer.py::schedule_index``
  起新线程 + ``asyncio.run``，于是跨 loop 调用先报
  ``Event loop is closed``，重试偶发成功、偶发永久挂起（≥90s 不收敛）。
  ``LlmChunker.achunk`` 只有 ``try/except``，**挂起不抛异常，except 兜不住**，
  索引线程永久停在 ``running``。
  本文件用「永不返回的假 LLM」模拟挂起：基线无硬超时 → 外层 1s 守卫超时；
  修复后 0.05s 硬超时 → 回退到段落分块并正常返回。
* **I-1** 同时验证索引线程**自建 httpx client**：基线用 ``llm_service`` 单例
  （其 ``_http_client`` 绑定主 loop），修复后索引线程必须使用**独占的
  LLMService 实例**，client 在该线程自己的 loop 里创建、用完 ``aclose``，
  且绝不触碰主 loop 单例的 client。
* **I-2** ``search_public_with_quality`` 在 rerank 之后没有分数下限，实测完全
  不相关的查询仍返回 3 条（top 0.417）；``_search_vfs`` 在空结果时也没有
  「无相关结果」说明（与「不可用」不可区分）。
* **I-3** 上传/PUT 响应里的 ``index`` 只有 ``scheduled/running``；
  ``indexed/skipped/error`` 只在进程内 ``get_index_status``，HTTP 侧不可见。

全部使用假 LLM / 假 embedding / 临时 SQLite，不依赖真实 key 与网络。
"""

import asyncio
import contextvars
import json
import threading
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config import settings
import app_runtime
from services.vector_search_service import VECTOR_DIMENSION, VectorSearchService


@pytest.fixture(autouse=True)
def _current_event_loop_guard():
    """Py3.9：``asyncio.run`` 会关掉当前 loop，而 ``routers.client_ws`` 在
    import 时构造 ``asyncio.Lock()`` 需要 current loop。每个用例前补一个。"""
    policy = asyncio.get_event_loop_policy()
    try:
        policy.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    yield


def _fake_vec():
    return [0.1] * VECTOR_DIMENSION


@pytest.fixture()
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "VECTOR_STORAGE_BACKEND", "numpy")
    monkeypatch.setattr(settings, "QWEN_API_KEY", "")
    monkeypatch.delenv("QWEN_API_KEY", raising=False)
    rt = app_runtime.create_test_runtime(tmp_path / "rt")
    token = app_runtime.set_runtime(rt)
    try:
        yield rt
    finally:
        app_runtime.reset_runtime(token)


@pytest.fixture()
def local_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_MODE", "local")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setattr(settings, "PUBLIC_STORAGE_ROOT", str(tmp_path / "public"))
    from services.file_storage import create_file_storage

    return create_file_storage(mode="local"), tmp_path


@pytest.fixture()
def fake_embedding(monkeypatch):
    async def _embed(self, text):
        return _fake_vec()

    async def _embed_batch(self, texts):
        return [_fake_vec() for _ in texts]

    monkeypatch.setattr(VectorSearchService, "embed", _embed)
    monkeypatch.setattr(VectorSearchService, "embed_batch", _embed_batch)


class _FakeUpload:
    """只实现 upload 端点用到的异步 read(n)。"""

    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0

    async def read(self, n: int = -1):
        if self._pos >= len(self._data):
            return b""
        end = len(self._data) if n is None or n < 0 else self._pos + n
        chunk = self._data[self._pos:end]
        self._pos += len(chunk)
        return chunk


def _multiline(n: int = 8) -> str:
    return "\n".join(f"第{i}行 语义分块测试内容" for i in range(1, n + 1))


# ════════════════════════════════════════════════════════════════════════
# I-1：索引线程不挂、不跨 loop 复用单例 client
# ════════════════════════════════════════════════════════════════════════

def test_achunk_hard_timeout_falls_back_instead_of_hanging(monkeypatch):
    """LLM 分块永久挂起时，achunk 必须有硬超时并回退到非语义分块。

    基线：achunk 只 await 假 LLM（永不返回），外层 1s 守卫抛 TimeoutError。
    修复后：SEMANTIC_CHUNK_TIMEOUT（0.05s）到点，回退 MarkdownChunker 返回块。
    """
    from services.llm_chunker import LlmChunker

    async def _hang(**kwargs):
        await asyncio.Event().wait()  # 永不返回：模拟 httpcore 连接池挂起

    chunker = LlmChunker()
    chunker._llm = type(
        "HangLLM", (), {"chat_with_tools": staticmethod(_hang)}
    )()

    # 基线 Settings 还没有这个字段；直接写 __dict__ 避免 pydantic 的
    # delattr 校验在 teardown 里报 AttributeError。
    monkeypatch.setitem(settings.__dict__, "SEMANTIC_CHUNK_TIMEOUT", 0.05)

    async def _call():
        return await asyncio.wait_for(
            chunker.achunk(_multiline(8), "kb/x.md", "abcd"), timeout=1.0
        )

    chunks = asyncio.run(_call())
    assert chunks, "超时后必须回退到非语义分块，而不是挂起/返回空"
    assert any("第1行" in c.content for c in chunks), "回退块必须包含原文"


def test_indexer_thread_uses_dedicated_llm_client(runtime, fake_embedding, monkeypatch):
    """索引线程必须用独占 LLM 实例，其 client 在本线程 loop 创建并 aclose。"""
    from services import llm_service as llm_mod
    from services.vfs_indexer import VfsIndexer

    captured = {}
    created = []

    async def _fake_chat(self, messages=None, **kwargs):
        captured["llm"] = self
        captured["loop"] = asyncio.get_running_loop()
        # 真实实现里 client 就是在这一步懒加载的：必须由本线程的 loop 创建。
        captured["client"] = await self._ensure_http_client()
        return {
            "content": '[{"start_line": 1, "end_line": 6, "topic": "主题"}]',
            "tool_calls": None,
        }

    async def _dedicated_client(self):
        assert self is not llm_mod.llm_service, (
            "索引线程复用了主 loop 的 LLM 单例（其 http2 client 绑定主 loop）"
        )
        if getattr(self, "_http_client", None) is None:
            self._http_client = httpx.AsyncClient()
            created.append(self._http_client)
        return self._http_client

    monkeypatch.setattr(llm_mod.LLMService, "chat_with_tools", _fake_chat)
    monkeypatch.setattr(llm_mod.LLMService, "_ensure_http_client", _dedicated_client)
    # 主 loop 单例：故意放一个「已绑定其它 loop」的哨兵对象
    sentinel = object()
    monkeypatch.setattr(llm_mod.llm_service, "_http_client", sentinel, raising=False)

    try:
        main_loop = asyncio.get_event_loop_policy().get_event_loop()
    except RuntimeError:
        main_loop = None

    indexer = VfsIndexer("abcd", "kb/client.md")

    async def _fake_read():
        return _multiline(6)

    indexer._read_file = _fake_read

    box = {}

    def _target():
        try:
            box["result"] = asyncio.run(indexer.run())
        except BaseException as exc:  # noqa: BLE001 - 断言线程内不抛
            box["error"] = exc

    ctx = contextvars.copy_context()
    thread = threading.Thread(target=ctx.run, args=(_target,))
    thread.start()
    thread.join(30)
    assert not thread.is_alive(), "索引线程仍未结束（挂起）"
    assert "error" not in box, f"索引线程抛异常: {box.get('error')!r}"
    assert box["result"]["ok"] is True, box["result"]

    client = captured.get("client")
    assert client is not None, "索引线程没有走到懒加载 client 的路径"
    assert client is not sentinel, "复用主 loop 单例 client 会导致跨 loop 挂起"
    assert captured.get("llm") is not llm_mod.llm_service, (
        "索引线程必须用独占 LLMService，不能复用主 loop 单例"
    )
    assert created == [client], "client 必须是本线程新建的那一个"
    assert client.is_closed is True, "索引线程自建 client 用完必须 aclose"
    assert llm_mod.llm_service._http_client is sentinel, (
        "索引线程动了主 loop 单例的 client"
    )
    if main_loop is not None:
        assert captured["loop"] is not main_loop, (
            "client 必须在索引线程自己的事件循环里创建/使用"
        )


# ════════════════════════════════════════════════════════════════════════
# I-2：检索分数下限（rerank 后）+ 空结果明确语义
# ════════════════════════════════════════════════════════════════════════

def _patch_low_level_search(monkeypatch, rerank_score: float):
    async def _embed(self, text):
        return _fake_vec()

    async def _route(self, query):
        return ([], True)

    async def _query(self, vec, index, top_k, filter=None, timeout=15.0):
        return [
            {
                "key": f"vfs::kb/x.md::{index}",
                "score": 0.30,
                "metadata": {"text": "量子色动力学的渐近自由"},
            }
        ]

    async def _rerank(self, query, documents, top_n=5):
        return [{**d, "rerank_score": rerank_score} for d in documents[:top_n]]

    monkeypatch.setattr(VectorSearchService, "embed", _embed)
    monkeypatch.setattr(VectorSearchService, "_route_subjects", _route)
    monkeypatch.setattr(VectorSearchService, "_query_index", _query)
    from services.rerank_service import RerankService

    monkeypatch.setattr(RerankService, "rerank", _rerank)


def test_reranked_low_relevance_is_dropped(runtime, monkeypatch):
    """完全不相关查询（rerank 0.417）必须被阈值过滤为空，而不是返回弱相关结果。"""
    _patch_low_level_search(monkeypatch, rerank_score=0.417)
    svc = VectorSearchService(agent_hash="abcd")

    docs = asyncio.run(
        svc.search_public_with_quality("量子色动力学的渐近自由与夸克禁闭", top_k=3,
                                       agent_hash="abcd")
    )
    assert docs == [], f"低相关结果必须被下限过滤，实际返回: {docs}"


def test_reranked_high_relevance_is_kept(runtime, monkeypatch):
    """相关查询（rerank 0.746）不受下限影响，rerank 仍然保留。"""
    _patch_low_level_search(monkeypatch, rerank_score=0.746)
    svc = VectorSearchService(agent_hash="abcd")

    docs = asyncio.run(
        svc.search_public_with_quality("山竹的储存温度和湿度", top_k=3,
                                       agent_hash="abcd")
    )
    assert len(docs) == 3, docs
    assert all(d.get("rerank_score") == 0.746 for d in docs), docs


def test_search_all_reports_explicit_no_result_message(runtime, tmp_path, monkeypatch):
    """/api/user/search 的 vfs 源在「低于阈值」时必须说「无相关结果」。"""
    from models.orm import Base, load_all_models
    from models.agent_profile import AgentProfile
    from routers.user import search_all

    async def _empty(self, *args, **kwargs):
        return []

    monkeypatch.setattr(
        VectorSearchService, "search_public_with_quality", _empty
    )
    monkeypatch.setattr(
        VectorSearchService, "embedding_unavailable_status", lambda self: None
    )

    load_all_models(strict=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'search2.sqlite'}")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        db.add(AgentProfile(
            user_id=1, hash="abcd", totp_secret="SECRET", name="KB",
            status="initialized",
        ))
        db.commit()

        resp = asyncio.run(
            search_all(q="量子色动力学的渐近自由", sources="vfs", limit=5,
                       user_id=1, db=db)
        )
        payload = json.loads(resp.body)
    finally:
        db.close()
        engine.dispose()

    vfs = payload["results"]["vfs"]
    assert vfs["status"] == "ok", payload
    assert vfs["items"] == [], payload
    assert "无相关结果" in (vfs.get("message") or ""), payload


# ════════════════════════════════════════════════════════════════════════
# I-3：上传/PUT 的 index 字段带最终状态（indexed/skipped/error + reason）
# ════════════════════════════════════════════════════════════════════════

def _upload(path: str, data: bytes):
    from routers import feclaw_domain

    import services.file_storage as fs_mod
    storage = fs_mod.create_file_storage(mode="local")
    with patch.object(feclaw_domain, "s", lambda: storage):
        return asyncio.run(
            feclaw_domain.upload_file_vfs(
                path=path,
                request=None,
                file=_FakeUpload(data),
                agent_hash="abcd",
                _csrf=None,
            )
        )


def test_upload_index_response_carries_final_status(
    runtime, local_storage, fake_embedding
):
    from routers import feclaw_domain

    resp = _upload("kb/mango.md", "榴莲笔记\nMANGOSTEEN-42\n第二行内容".encode("utf-8"))
    index = resp.get("index")
    assert index, resp
    assert index["status"] == "indexed", index
    assert index["ok"] is True, index
    assert index["indexed"] >= 1, index
    assert "reason" in index, index
    assert index.get("index_status_url"), index

    # 查询接口复用现有 GET /api/file：返回同一终态（不改路由表）
    import services.file_storage as fs_mod

    storage = fs_mod.create_file_storage(mode="local")
    with patch.object(feclaw_domain, "s", lambda: storage):
        got = asyncio.run(
            feclaw_domain.get_file(path="kb/mango.md", request=None, agent_hash="abcd")
        )
    assert got.index is not None, "GET /api/file 未返回索引终态"
    assert got.index["status"] == "indexed", got.index


def test_upload_empty_md_reports_skipped_with_reason(
    runtime, local_storage, fake_embedding
):
    resp = _upload("kb/empty.md", b"")
    index = resp.get("index")
    assert index, resp
    assert index["status"] == "skipped", index
    assert index.get("reason"), index


def test_upload_index_error_reports_reason(runtime, local_storage, monkeypatch):
    async def _boom(self, texts):
        raise RuntimeError("embedding provider down")

    monkeypatch.setattr(VectorSearchService, "embed_batch", _boom)

    resp = _upload("kb/broken.md", "第一行\n第二行\n第三行内容".encode("utf-8"))
    index = resp.get("index")
    assert index, resp
    assert index["status"] == "error", index
    assert "embedding provider down" in (index.get("reason") or ""), index
