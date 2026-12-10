"""
R1b-B4 — 进程级单例登记 / 关闭归属 / 群聊双路径状态收口 契约测试。

证据分层（主仓 venv + SQLite 临时库；不连真实 MySQL/Redis/WeChat/COS/FUSE，
不启动真实 lifespan、不跑迁移、不使用 conftest.py::real_db 的 sys.modules 扫描）：

① 两个 create_test_runtime 的 singletons 注册表互不共享（dict 独立、注入不串）。
② 关闭一个 app 的 app 级资源不影响另一个（fake/monkeypatch 的 close 记录器，
   全程不真连服务；并证明空注册表无任何全局回退）。
③ 群聊单例路径：reply_buffer_tools._send_to_group 与 routers/group.py 的
   on_message 解析到同一个对象，用 _running_tasks 状态可见性证明（现有
   test_group_service.py 全用新实例、test_group_router.py patch 类，单例路径零覆盖）。
④ 负对照：把 reply_buffer_tools.py :188 改回每请求新实例，③ 必须变红
   —— 由交付方在独立一轮临时回退 + 恢复并附原始 pytest 输出（见交付说明）。
另含登记清单/枚举完整性、resolver 回退缓存、main.lifespan 关闭归属静态契约。

运行（主仓 venv，cwd=worktree）：
  pytest tests/test_runtime_singletons.py -q
"""

import asyncio

import app_runtime
from app_runtime import ResourceKey, SingletonKey


# ─────────────────────────────────────────────────────────────────────────
# ① 两个 create_test_runtime 的 singletons 互不共享
# ─────────────────────────────────────────────────────────────────────────
def test_two_test_runtimes_singleton_registries_are_independent(tmp_path):
    rt_a = app_runtime.create_test_runtime(tmp_path / "a")
    rt_b = app_runtime.create_test_runtime(tmp_path / "b")

    # 容器本身独立（B2 default_factory=dict，B4 不复用同一 dict，也不改字段）。
    assert rt_a.singletons is not rt_b.singletons
    assert isinstance(rt_a.singletons, dict) and isinstance(rt_b.singletons, dict)

    # 往 A 注入登记项，绝不串到 B。
    marker = object()
    rt_a.singletons["__b4_probe_key__"] = marker
    assert "__b4_probe_key__" not in rt_b.singletons
    assert rt_b.singletons.get("__b4_probe_key__") is None

    # 两个 runtime 各自集中登记后仍是两个独立 dict：值可指向同一进程单例（登记
    # 语义，非每-app 实例），但注册表边界分明，A 的隔离标记不会出现在 B。
    app_runtime.register_process_singletons(rt_a)
    app_runtime.register_process_singletons(rt_b)
    assert rt_a.singletons is not rt_b.singletons
    assert rt_a.singletons["__b4_probe_key__"] is marker
    assert "__b4_probe_key__" not in rt_b.singletons

    # 目录项都登记了；GROUP_DISPATCH 在两份注册表里指向同一模块级单例。
    assert SingletonKey.GROUP_DISPATCH.value in rt_a.singletons
    assert SingletonKey.GROUP_DISPATCH.value in rt_b.singletons
    assert (rt_a.singletons[SingletonKey.GROUP_DISPATCH.value]
            is rt_b.singletons[SingletonKey.GROUP_DISPATCH.value])
    # 关闭归属键也各自就位（值是本 app 的 close callable，容器独立）。
    for rk in app_runtime.CLOSE_ORDER:
        assert rk.value in rt_a.singletons and rk.value in rt_b.singletons
        assert callable(rt_a.singletons[rk.value])
        assert callable(rt_b.singletons[rk.value])


# ─────────────────────────────────────────────────────────────────────────
# ② 关闭一个 app 的 app 级资源不影响另一个（fake close 记录器，不连真实服务）
# ─────────────────────────────────────────────────────────────────────────
def _recorder(log, label):
    """返回一个零参 async close 记录器（fake），绝不触碰真实服务。"""
    async def _close():
        log.append(label)
    return _close


def test_close_one_app_resources_does_not_touch_other(tmp_path):
    rt_a = app_runtime.create_test_runtime(tmp_path / "a")
    rt_b = app_runtime.create_test_runtime(tmp_path / "b")

    log_a, log_b = [], []
    # 两个 app 各注入一整套 fake close 记录器，覆盖全部 CLOSE_ORDER 键。
    for rk in app_runtime.CLOSE_ORDER:
        rt_a.singletons[rk.value] = _recorder(log_a, "A:" + rk.value)
        rt_b.singletons[rk.value] = _recorder(log_b, "B:" + rk.value)
    # 目录键也放隔离标记（非 close 键、非 callable），close 不应误碰它们。
    rt_a.singletons[SingletonKey.LLM_SERVICE.value] = object()
    rt_b.singletons[SingletonKey.LLM_SERVICE.value] = object()

    results_a = asyncio.run(app_runtime.close_runtime_singletons(rt_a))
    # 关闭 A 只触发 A 的记录器，顺序与 CLOSE_ORDER 一致。
    assert log_a == ["A:" + rk.value for rk in app_runtime.CLOSE_ORDER]
    assert all(status == "closed" for _, status in results_a)
    assert len(results_a) == len(app_runtime.CLOSE_ORDER)
    # B 的资源分毫未动 —— 关闭归属隔离的核心证据。
    assert log_b == []

    # 再关闭 B，A 的记录器不会重复被触发（注册表之间无共享状态）。
    results_b = asyncio.run(app_runtime.close_runtime_singletons(rt_b))
    assert log_b == ["B:" + rk.value for rk in app_runtime.CLOSE_ORDER]
    assert all(status == "closed" for _, status in results_b)
    assert len(log_a) == len(app_runtime.CLOSE_ORDER)   # 关 B 没再碰 A


def test_close_empty_registry_has_no_global_fallback(tmp_path):
    """空注册表（测试 app）关闭时全部 skipped：无任何模块级全局回退、
    不真连服务 —— B2 两个 cleanup 协程之外的 app 级资源不会误关。"""
    rt = app_runtime.create_test_runtime(tmp_path / "empty")
    assert rt.singletons == {}
    results = asyncio.run(app_runtime.close_runtime_singletons(rt))
    assert len(results) == len(app_runtime.CLOSE_ORDER)
    assert all(status == "skipped" for _, status in results)


# ─────────────────────────────────────────────────────────────────────────
# ③ 群聊双路径状态收口：_send_to_group 与 routers/group.py 同一单例
# ─────────────────────────────────────────────────────────────────────────
def test_group_dispatch_dual_path_resolves_same_singleton(tmp_path, monkeypatch):
    import routers.group as rg
    import services.group_service as gs
    from services.tools import reply_buffer_tools as rbt

    singleton = gs.group_dispatch_service
    # router 路径（routers/group.py:420 用的 on_message）就是模块级单例。
    assert rg.group_dispatch_service is singleton

    # 状态可见性探针：往单例的 _running_tasks（活跃去重/级联状态）注入标记。
    marker = object()
    singleton._running_tasks["__b4_probe__"] = marker

    captured = {}

    async def fake_on_message(self, **kwargs):
        # 记录「on_message 实际作用在哪个实例上」，避免真连 DB。
        captured["self"] = self
        captured["same_running_tasks"] = self._running_tasks is singleton._running_tasks
        captured["marker_visible"] = self._running_tasks.get("__b4_probe__") is marker
        return "b4-msg-id"

    monkeypatch.setattr(gs.GroupDispatchService, "on_message", fake_on_message)

    rt = app_runtime.create_test_runtime(tmp_path / "g")
    app_runtime.register_process_singletons(rt)     # B4 把单例登记进本 app 注册表
    assert rt.singletons[SingletonKey.GROUP_DISPATCH.value] is singleton

    async def _flush():
        tok = app_runtime.set_runtime(rt)
        try:
            return await rbt._send_to_group("g1", "agent-1", "hello")
        finally:
            app_runtime.reset_runtime(tok)

    try:
        msg_id = asyncio.run(_flush())
    finally:
        singleton._running_tasks.pop("__b4_probe__", None)

    # flush(agent→群) 路径解析到的必须是那个唯一单例，而非每请求新实例。
    assert msg_id == "b4-msg-id"
    assert captured["self"] is singleton
    # 两路径共享同一套 _running_tasks / _round_active 状态字典 → 去重/级联守卫
    # 与 finally 不再在两路径间失效。
    assert captured["same_running_tasks"] is True
    assert captured["marker_visible"] is True

    # resolver 的回退路径（注册表为空时惰性 import）同样返回同一单例。
    assert app_runtime.resolve_group_dispatch_service() is singleton


def test_resolve_group_dispatch_fallback_caches_module_singleton():
    """注册表为空（冷启动 / 未登记 runtime）时 resolver 惰性解析并缓存同一单例。"""
    import services.group_service as gs

    rt = app_runtime.Runtime()                       # 冷启动允许 db=None，singletons 空
    assert rt.singletons == {}
    tok = app_runtime.set_runtime(rt)
    try:
        svc = app_runtime.resolve_group_dispatch_service()
    finally:
        app_runtime.reset_runtime(tok)
    assert svc is gs.group_dispatch_service
    assert rt.singletons[SingletonKey.GROUP_DISPATCH.value] is svc


# ─────────────────────────────────────────────────────────────────────────
# 登记清单 / 枚举 / 关闭顺序 / 启停归属静态契约
# ─────────────────────────────────────────────────────────────────────────
def test_catalog_is_complete_and_honest():
    # 13 个登记键全部有说明，不遗漏、不过度。
    assert set(app_runtime.PROCESS_SINGLETONS) == set(SingletonKey)
    # 两个 _scheduler 是孤儿（APScheduler 未启用），如实标注。
    assert app_runtime.PROCESS_SINGLETONS[SingletonKey.SCHEDULER_SERVICE].status == "orphan"
    assert app_runtime.PROCESS_SINGLETONS[SingletonKey.AGENT_TIMER].status == "orphan"
    # GROUP_DISPATCH 是 registered 且 note 明确双路径收口（活跃状态 + 同一对象）。
    gd = app_runtime.PROCESS_SINGLETONS[SingletonKey.GROUP_DISPATCH]
    assert gd.status == "registered"
    assert "_running_tasks" in gd.note and "同一对象" in gd.note
    # 关闭顺序覆盖全部 6 个 ResourceKey，无重复。
    assert set(app_runtime.CLOSE_ORDER) == set(ResourceKey)
    assert len(app_runtime.CLOSE_ORDER) == len(set(app_runtime.CLOSE_ORDER))
    # 诚实登记「未登记 / 每-app 独立实例留后续」，不假装完成。
    assert any("每-app 独立实例" in item for item, _ in app_runtime.NOT_REGISTERED_NOTES)


def test_main_lifespan_close_goes_through_runtime_registry():
    """main.lifespan 的关闭归属静态契约：启停经本 app 注册表，不再直接
    import 模块级全局 close（R1a 路由表/指纹/进程补丁 once 守卫不在本断言范围）。"""
    import inspect
    import main

    src = inspect.getsource(main.lifespan)
    assert "register_process_singletons(runtime)" in src
    assert "close_runtime_singletons(runtime" in src
    assert "app_runtime.SingletonKey.COPROCESSOR.value" in src
    # 旧的「from services.X import 全局」close 全部退场。
    for stale in (
        "from services.wechat_service import wechat_service",
        "from services.llm_service import llm_service",
        "from services.rerank_service import close_rerank_client",
        "from services.redis_client import disconnect",
        "await wechat_service.close_session()",
    ):
        assert stale not in src
    # B2 的两条 cleanup 协程仍走 runtime.tasks（不得被覆盖）。
    assert "runtime.tasks.spawn(periodic_share_ref_cleanup())" in src
    assert "runtime.tasks.spawn(periodic_tool_log_cleanup())" in src
    assert "await runtime.tasks.shutdown()" in src
