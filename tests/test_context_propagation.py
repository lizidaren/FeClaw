"""
B3 (R1b): 后台线程 contextvars 传播契约测试。

背景
----
B2 将把 ``models.database.SessionLocal`` 改成「调用时」读 ``ContextVar[Runtime]``
的薄委托。裸 ``loop.run_in_executor(None, func)`` / ``threading.Thread`` /
子线程 ``asyncio.run()`` / ``ThreadPoolExecutor.submit`` 都**不会**复制
contextvars，线程内的 ``SessionLocal()`` 会回落默认生产 runtime → 真 MySQL。
B3 在这些线程体上显式 ``contextvars.copy_context().run(...)`` 把调用方 context
带进去；``asyncio.to_thread`` 已经自动复制，按档案 §4 一律不动。

本测试的纪律
------------
* **独立 ContextVar 探针**：只用自己的 ``PROBE``，完全不依赖 B2 尚未合入的
  ``get_runtime()`` / ``app_runtime.py`` / ``TaskSupervisor``。
* 每个改动点：monkeypatch 掉线程体函数（用探针替换，不连 DB），在调用方
  ``PROBE.set(token)``，驱动**真实生产函数**，让**真实线程/执行器**跑线程体，
  断言线程体内 ``PROBE.get() == token``。
* 负对照：裸线程（无 copy_context）必须读到默认值 ``__DEFAULT__``，证明探针
  有牙齿而不是空洞（见 mechanism_* 测试）；另在交付时手动移除某处包装跑一次
  定向用例证明其变红。
* 不改任何现有断言、不 xfail、不 mock 掉被测对象（只替换线程体/重依赖）。

覆盖优先级（档案 §4 / 附录 A.2）：1 console、2 agent_executor、
3 reply_buffer_tools、4 wechat_channel_service、6 sandbox_manager、
7 virtual_filesystem、9 ai_tools 七类为动态探针；5/8/10/11-13 由源码登记
断言 + mechanism 机制证明覆盖（未声称动态驱动过活跃流量）。
"""

import asyncio
import builtins
import contextvars
import inspect
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


# 独立探针：与 B2 的 Runtime ContextVar 毫无关系
PROBE = contextvars.ContextVar("b3_ctx_probe", default="__DEFAULT__")
DEFAULT = "__DEFAULT__"


class _Recorder:
    """线程体探针：记录它在自己所处 context 里读到的 PROBE 值。"""

    def __init__(self):
        self.seen = []
        self.done = threading.Event()

    def record(self):
        self.seen.append(PROBE.get())
        self.done.set()


@pytest.fixture
def probe():
    """在调用方 context 设置一个唯一 token，返回 (recorder, token)。"""
    token = "TOKEN-" + uuid.uuid4().hex
    rec = _Recorder()
    tok = PROBE.set(token)
    try:
        yield rec, token
    finally:
        PROBE.reset(tok)


class _NullWriter:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def write(self, s):
        return len(s)

    def flush(self):
        return None


@pytest.fixture
def fake_tmp_open(monkeypatch):
    """拦截生产函数里对 /tmp 调试/脚本文件的写入，避免测试副作用。

    只针对已知的两个路径，其他 open 一律委托给真实 open。
    """
    real_open = builtins.open
    markers = ("sandbox_bg_", "spawn_subagent_debug")

    def fake_open(file, mode="r", *args, **kwargs):
        f = str(file).replace("\\", "/")
        if ("w" in mode or "a" in mode) and any(m in f for m in markers):
            return _NullWriter()
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    return fake_open


# ===========================================================================
# 机制层：证明 copy_context().run 在真实线程里确实传播，且探针能区分「有/无」
# 包装（负对照：故意不包装时读到 DEFAULT）。这是探针「有牙齿」的机器证据。
# ===========================================================================

def test_mechanism_thread_positive_and_negative(probe):
    rec, token = probe

    def body():
        rec.record()

    # 正对照：ctx.run 包装 → 读到调用方 token
    ctx = contextvars.copy_context()
    t = threading.Thread(target=ctx.run, args=(body,))
    t.start()
    t.join(2)
    assert rec.seen == [token]

    # 负对照：裸 Thread（无 copy_context）→ 读到默认值，探针不是空洞
    raw = _Recorder()
    t2 = threading.Thread(target=lambda: raw.seen.append(PROBE.get()))
    t2.start()
    t2.join(2)
    assert raw.seen == [DEFAULT]


def test_mechanism_run_in_executor_positive_and_negative(probe):
    rec, token = probe

    def body(*args):
        rec.record()
        return "ok"

    async def drive():
        loop = asyncio.get_event_loop()
        ctx = contextvars.copy_context()
        r = await loop.run_in_executor(None, ctx.run, body, 1)
        assert r == "ok"

        raw = _Recorder()
        await loop.run_in_executor(None, lambda: raw.seen.append(PROBE.get()))
        return raw

    raw = asyncio.run(drive())
    assert rec.seen == [token]
    assert raw.seen == [DEFAULT]


def test_mechanism_threadpool_submit_positive_and_negative(probe):
    rec, token = probe

    def body():
        rec.record()
        return "ok"

    ctx = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=1) as ex:
        assert ex.submit(ctx.run, body).result(timeout=5) == "ok"
        raw = _Recorder()
        ex.submit(lambda: raw.seen.append(PROBE.get())).result(timeout=5)
    assert rec.seen == [token]
    assert raw.seen == [DEFAULT]


# ===========================================================================
# 优先级 1：routers/console.py —— 活跃 HTTP，写 AgentConfig
# ===========================================================================

def _console_fake_request():
    class Headers(dict):
        def get(self, k, default=None):
            return None  # content-length 缺失 → body = {}，不触发 request.json()

    return SimpleNamespace(headers=Headers())


def _console_fake_agent():
    return SimpleNamespace(
        id=1, hash="h", name="n", status="created", initialized_at=None
    )


def _install_console_stubs(monkeypatch, rec):
    from routers import console

    monkeypatch.setattr(
        console, "_get_owned_agent", lambda db, **kw: _console_fake_agent()
    )

    def init_probe(*args, **kwargs):
        rec.record()
        return {"ok": True}

    monkeypatch.setattr(console.agent_init_service, "initialize_agent", init_probe)
    return console


def test_console_initialize_by_hash(probe, monkeypatch):
    rec, token = probe
    console = _install_console_stubs(monkeypatch, rec)
    asyncio.run(
        console.initialize_agent_by_hash(
            "h", _console_fake_request(), db=object(), user=SimpleNamespace(id=1)
        )
    )
    assert rec.done.wait(5)
    assert rec.seen == [token]


def test_console_initialize_by_id(probe, monkeypatch):
    rec, token = probe
    console = _install_console_stubs(monkeypatch, rec)
    asyncio.run(
        console.initialize_agent(
            1, _console_fake_request(), db=object(), user=SimpleNamespace(id=1)
        )
    )
    assert rec.done.wait(5)
    assert rec.seen == [token]


# ===========================================================================
# 优先级 2：services/agent_executor.py —— 通用工具主路径
# ===========================================================================

def test_agent_executor_execute_tool(probe, monkeypatch):
    rec, token = probe
    import services.agent_executor as ae
    import services.tool_registry as tr

    def tool_probe(**kwargs):
        rec.record()
        return "ok"

    class FakeTools:
        probe_tool = staticmethod(tool_probe)

        async def _truncate_tool_result(self, **kwargs):
            return kwargs["result"]

    ex = ae.AgentExecutor.__new__(ae.AgentExecutor)
    ex.tools = FakeTools()
    ex.agent_hash = "h"
    ex.blocked_tools = set()
    ex._execution_context = None
    monkeypatch.setattr(ex, "_authorization_context", lambda: None)  # 跳过授权分支
    monkeypatch.setattr(ae, "normalize_tool_name", lambda n: n)
    monkeypatch.setattr(tr, "get_tool", lambda name: {"param_names": []})

    result = asyncio.run(ex.execute_tool("probe_tool", {}))
    assert result == "ok"
    assert rec.done.wait(5)
    assert rec.seen == [token]


# ===========================================================================
# 优先级 3：services/tools/reply_buffer_tools.py —— 子线程 asyncio.run 派发 IRQ
# ===========================================================================

def test_reply_buffer_re_dispatch(probe, monkeypatch):
    rec, token = probe
    import services.tools.reply_buffer_tools as rbt

    async def dispatch_probe(*a, **k):
        rec.record()

    monkeypatch.setattr(rbt, "_do_re_dispatch", dispatch_probe)
    # 确定性进入「无运行中事件循环」的 Thread 分支
    monkeypatch.setattr(
        asyncio, "get_running_loop",
        lambda: (_ for _ in ()).throw(RuntimeError("no running loop")),
    )

    rbt._trigger_re_dispatch("a", "g", "c")
    assert rec.done.wait(5)
    assert rec.seen == [token]


# ===========================================================================
# 优先级 4：services/wechat_channel_service.py —— LLMStat 写
# ===========================================================================

def test_wechat_channel_summarize(probe, monkeypatch):
    rec, token = probe
    import services.wechat_channel_service as wcs

    async def chat_probe(*a, **k):
        rec.record()
        return "摘要"

    monkeypatch.setattr(wcs.llm_service, "chat", chat_probe)
    result = wcs._summarize_messages([{"role": "user", "content": "hello"}])
    assert rec.done.wait(5)
    assert rec.seen == [token]
    assert "摘要" in result


# ===========================================================================
# 优先级 6：services/sandbox_manager.py —— DELETE SandboxToken
# ===========================================================================

def test_sandbox_manager_reaper(probe, monkeypatch, fake_tmp_open):
    rec, token = probe
    import services.sandbox_manager as sm

    m = MagicMock()
    m._bwrap_available = True
    m._is_fuse_ready.return_value = True
    m._ensure_sandbox_fuse.return_value = None
    m._build_bwrap_command.return_value = ["fake"]
    m._background_tasks = {}
    m.agent_hash = "h"
    m.user_id = "u"
    m._reap_background = lambda tid, proc: rec.record()

    monkeypatch.setattr(sm._global_concurrency_limiter, "acquire", lambda tid: True)
    monkeypatch.setattr(sm._global_concurrency_limiter, "release", lambda tid: None)
    monkeypatch.setattr(
        sm.NetworkIsolationManager, "get_netns_prefix", lambda: "netns"
    )
    monkeypatch.setattr(sm, "register_sandbox_token", lambda x: "tok")
    monkeypatch.setattr(sm, "unregister_sandbox_token", lambda x: None)
    monkeypatch.setattr(sm, "SECCOMP_SETUP_CODE_SHORT", "")
    monkeypatch.setattr(
        sm, "BackgroundTask",
        lambda **kw: SimpleNamespace(**kw, output_buffer=[]),
    )

    class FakeProcess:
        stdout = []
        stderr = []

        def wait(self, *a, **k):
            return 0

    monkeypatch.setattr(sm.subprocess, "Popen", lambda *a, **k: FakeProcess())
    monkeypatch.setattr(sm.os, "makedirs", lambda *a, **k: None)

    sm.SandboxManager.start_background(m, "print(1)", name="bg")
    assert rec.done.wait(5)
    assert rec.seen == [token]


# ===========================================================================
# 优先级 7：services/virtual_filesystem.py —— asyncio.run(VfsIndexer.run())
# ===========================================================================

def _install_vfs_stubs(monkeypatch, rec):
    import services.virtual_filesystem as vfs
    import services.vfs_indexer as vi
    import services.file_locker as fl

    class FakeIndexer:
        def __init__(self, **kw):
            pass

        async def run(self):
            rec.record()

    class FakeLocker:
        def acquire_write(self, *a, **k):
            return True

        def release(self, *a, **k):
            return None

    monkeypatch.setattr(vi, "VfsIndexer", FakeIndexer)
    monkeypatch.setattr(vfs, "is_tool_log_cos_key", lambda k: False)
    monkeypatch.setattr(fl, "DistributedFileLock", lambda: FakeLocker())

    m = MagicMock()
    m._validate_filename.return_value = None
    m._resolve_path.return_value = ("agents/x/f.txt", None)
    m._is_public_path.return_value = False
    m._is_group_shared_path.return_value = False
    m._should_vectorize.return_value = True
    m.storage.get_file_content.return_value = None
    m.storage.put_object.return_value = None
    m.versioning.auto_snapshot.return_value = None
    m.versioning.register_version.return_value = None
    m._parse_dir_contents.return_value = []
    m.user_id = "u"
    m.agent_id = "a"
    return vfs, m


def test_virtual_filesystem_echo(probe, monkeypatch):
    rec, token = probe
    vfs, m = _install_vfs_stubs(monkeypatch, rec)
    vfs.VirtualFileSystem.echo(m, "hello", "f.txt", append=False)
    assert rec.done.wait(5)
    assert rec.seen == [token]


def test_virtual_filesystem_cp(probe, monkeypatch):
    rec, token = probe
    vfs, m = _install_vfs_stubs(monkeypatch, rec)
    m.storage.get_file_content.return_value = b"data"  # 源文件存在
    # 同步上下文（无运行 loop）→ 走 :1857 的 Thread 分支
    vfs.VirtualFileSystem.cp(m, "f.txt", "g.txt", recursive=False)
    assert rec.done.wait(5)
    assert rec.seen == [token]


# ===========================================================================
# 优先级 9：services/tools/ai_tools.py —— ThreadPoolExecutor.submit → AgentExecutor
# ===========================================================================

def test_ai_tools_spawn_subagent(probe, monkeypatch, fake_tmp_open):
    rec, token = probe
    import services.tools.ai_tools as ait
    import services.agent_executor as ae
    import services.tools as stools

    class FakeExecutor:
        def __init__(self, *a, **k):
            pass

        async def chat_with_tools(self, **k):
            rec.record()
            yield SimpleNamespace(step_type="token", content="ok")

    monkeypatch.setattr(ae, "AgentExecutor", FakeExecutor)
    monkeypatch.setattr(stools, "AgentToolsService", lambda *a, **k: object())
    monkeypatch.setattr(ait.os.path, "exists", lambda p: False)

    m = MagicMock()
    m.agent_hash = "h"
    m.user_id = "u"

    result = ait.AIToolsMixin.spawn_subagent(
        m, model="qwen", reasoning_effort=None, task="do it",
        max_retries=0, timeout_seconds=1, summarize_output=False,
        include_stats=False,
    )
    assert result == "ok"
    assert rec.done.wait(5)
    assert rec.seen == [token]


# ===========================================================================
# 优先级 10（补充动态）：services/message_compactor.py —— submit(asyncio.run, ...)
# ===========================================================================

def test_message_compactor_summarize_group(probe, monkeypatch):
    rec, token = probe
    import services.message_compactor as mc

    async def summarize_probe(self, group):
        rec.record()
        return {"summary": "s"}

    monkeypatch.setattr(
        mc.MessageCompactor, "_summarize_group_async", summarize_probe
    )
    compactor = mc.MessageCompactor.__new__(mc.MessageCompactor)

    async def drive():
        # 必须在有运行中 loop 的上下文调用，才会走 ThreadPoolExecutor 分支
        return compactor._summarize_group_sync([{"role": "user", "content": "x"}])

    result = asyncio.run(drive())
    assert result == {"summary": "s"}
    assert rec.done.wait(5)
    assert rec.seen == [token]


# ===========================================================================
# 源码登记：对每个改动点确认它确实使用了 contextvars.copy_context() 包装。
# 动态探针覆盖 1/2/3/4/6/7/9/10；其余（5 wechat_service、8 vfs_fuse_daemon、
# 11-13 死路径）以源码登记 + 上面的 mechanism 机制证明覆盖。
# 若某处包装被移除，本断言变红（负对照的一环）。
# ===========================================================================

_CHANGED_FILES = [
    "routers/console.py",
    "services/agent_executor.py",
    "services/tools/reply_buffer_tools.py",
    "services/wechat_channel_service.py",
    "services/wechat_service.py",
    "services/sandbox_manager.py",
    "services/virtual_filesystem.py",
    "services/vfs_fuse_daemon.py",
    "services/tools/ai_tools.py",
    "services/tools/session_tools.py",
    "services/message_compactor.py",
    "services/schtasks_service.py",
    "services/group_service.py",
]

_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("relpath", _CHANGED_FILES)
def test_changed_site_uses_copy_context(relpath):
    source = (_ROOT / relpath).read_text(encoding="utf-8")
    assert "import contextvars" in source, f"{relpath} 缺少 contextvars 导入"
    assert "contextvars.copy_context()" in source, (
        f"{relpath} 未发现 copy_context 包装（B3 修复被移除？）"
    )


def test_scheduler_dead_paths_are_registered():
    source = (_ROOT / "services/scheduler_service.py").read_text(encoding="utf-8")
    assert "B3 登记 / 预留" in source
    assert "恢复时激活" in source
    assert "copy_context().run(_execute_scheduled_task" in source
