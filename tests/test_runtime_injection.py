"""
R1b-B2 — Runtime 注入接缝契约测试（tests/test_runtime_injection.py）

证据分层（与主仓 venv / SQLite 临时库一致；不连真实 MySQL/Redis/COS/DNS/FUSE，
不启动真实 lifespan，不使用 conftest.py::real_db 的 sys.modules 扫描夹具）：

Commit 1（Runtime + 委托 shim + create_app 接线 + kaoxiang 路径合并）：
  * Runtime 8 字段含 3 条显式路径；frozen；生产默认回落等价旧全局。
  * create_test_runtime 造两个独立临时 DB + 三条临时路径。
  * 同进程两个 app 注入两个 runtime → 请求分别写各自的 DB（经 SessionLocal 委托）。
  * 迟到模块（模块级绑定 SessionLocal）首次 import 后写库不回连真实 MySQL；
    负对照：绕过 shim 直接用 _default_db.session_factory() 被门禁捕获；无上下文
    时委托回落生产默认同样被门禁捕获。
  * 路由指纹 normal 287 / cold 17（S7 GET /api/ui/dashboard + S4
    GET/PUT /api/ui/settings/agent，均只挂 normal）；
    T-1 删掉两个重复死端点 `/api/workspace/totp/{generate,verify}` ⇒ 288 → 286。
    user_middleware==3；
    纯 ASGI context middleware 不在 routes 里；TOOL_REGISTRY==65。
  * TaskSupervisor.spawn 自动 copy_context（子任务继承 Runtime），可枚举，
    shutdown cancel+await。
  * search_public() 用 rt.kaoxiang_db_path；真实 data/kaoxiang.db 前后不变。
  * _ready_engine() 走当前 Runtime；冷启动 runtime 允许 db=None。

Commit 2 在文件末尾追加：file_lock_db_path / vector_root 两条路径隔离 + config
默认值（见文件后半段）。

运行（主仓 venv，cwd=worktree）：
  pytest tests/test_runtime_injection.py -q
"""

import asyncio
import dataclasses
import importlib
import os
import sys

import pytest

# R1a 冻结基线（eb6ebd7 / wave1.md 实测），逐字节对照，防止 B2 改路由顺序。
# S7 有意新增 GET /api/ui/dashboard ⇒ normal 285 → 286；
# S4 有意新增 GET/PUT /api/ui/settings/agent ⇒ normal 286 → 288；
# T-1 删除重复且已坏的 `/api/workspace/totp/{generate,verify}` ⇒ normal 288 → 286；
# FIX-B 有意新增 GET /api/totp/me（Agent 作用域 TOTP 会话的页面探测，routers/totp.py）
# ⇒ normal 286 → 287；
# 学生认证（Part 1）有意新增 POST /api/student-verification + GET
# /api/student-verification/status ⇒ normal 287 → 289；
# 学生认证/注册/协议/Agent 分享等页面（24 条新路由）⇒ normal 289 → 313；
# cold 仍 17、指纹不变。这里固定的是**精确新值**，不是「任意数量都通过」。
_NORMAL_ROUTE_COUNT = 313
_COLD_ROUTE_COUNT = 17
_NORMAL_FINGERPRINT = "296cd44803db89eae5aaa63269666d239b76231ea1580d98c50581ebe10af8ac"
_COLD_FINGERPRINT = "52d8bbb7ae0d0d02e9b2bcbe63229ffca47c06436046e243747b4a1a9b185c7f"
_EXPECTED_TOOL_COUNT = 62

# 纯构造参数：测试 app 的 lifespan 完全空转，不进入真实启动路径。
_BASELINE = dict(
    expose_docs=False,
    desktop_enabled=False,
    start_background_tasks=False,
)


# ══════════════════════════════════════════════════════════════════════════
# Commit 1 — Runtime / 委托 shim / create_app 接线 / kaoxiang 路径合并
# ══════════════════════════════════════════════════════════════════════════

def test_runtime_shape_and_production_default_fallback():
    """Runtime 有 8 字段（含 3 路径）、frozen；无 ContextVar 回落生产默认。"""
    import app_runtime
    import models.database as dbmod

    names = [f.name for f in dataclasses.fields(app_runtime.Runtime)]
    assert names == [
        "db", "kaoxiang", "tasks", "singletons", "config",
        "file_lock_db_path", "vector_root", "kaoxiang_db_path",
    ]

    rt = app_runtime.Runtime()
    assert rt.db is None and rt.kaoxiang is None          # 冷启动允许 db=None
    assert isinstance(rt.tasks, app_runtime.TaskSupervisor)
    with pytest.raises(dataclasses.FrozenInstanceError):
        rt.db = object()

    default = app_runtime.get_runtime()                   # 无 set_runtime → 默认
    assert default.db is dbmod._default_db
    assert default.db.engine is dbmod.engine
    assert default.kaoxiang.db_path == default.kaoxiang_db_path
    assert default.file_lock_db_path == app_runtime.default_lock_db_path()
    assert default.vector_root == app_runtime.default_vector_root()
    assert default.kaoxiang_db_path == app_runtime.default_kaoxiang_db_path()

    # 生产默认 SessionLocal 只建 Session（不连库），绑定到默认 engine。
    s = dbmod.SessionLocal()
    try:
        assert s.bind is dbmod.engine
    finally:
        s.close()
    # 委托是函数（callable），不是 import 期绑定的 sessionmaker 实例。
    assert isinstance(dbmod.SessionLocal, type(lambda: None))


def test_create_test_runtime_two_independent_dbs(tmp_path):
    """create_test_runtime 造两个独立临时 DB + 三条临时路径。"""
    import app_runtime

    rt = app_runtime.create_test_runtime(tmp_path / "rt")
    assert rt.db is not None and rt.kaoxiang is not None
    assert os.path.exists(rt.kaoxiang_db_path)            # 考向库已 init_db
    assert rt.kaoxiang.db_path == rt.kaoxiang_db_path     # 单一路径，不留两套
    for value in (rt.file_lock_db_path, rt.vector_root, rt.kaoxiang_db_path):
        assert os.fspath(tmp_path) in value
    assert rt.db.engine is not rt.kaoxiang.engine

    rt2 = app_runtime.create_test_runtime(tmp_path / "rt2")
    assert rt.db.engine is not rt2.db.engine
    assert rt.kaoxiang_db_path != rt2.kaoxiang_db_path


def test_two_apps_two_runtimes_isolated_db_writes(tmp_path):
    """同进程 create_app(runtime=A/B) → 请求分别写各自的临时 DB。"""
    import app_runtime
    import models.database as dbmod
    import main
    from fastapi.testclient import TestClient
    from models.orm import SystemConfig

    rt_a = app_runtime.create_test_runtime(tmp_path / "A")
    rt_b = app_runtime.create_test_runtime(tmp_path / "B")

    app_a = main.create_app(mode="cold", runtime=rt_a, **_BASELINE)
    app_b = main.create_app(mode="cold", runtime=rt_b, **_BASELINE)
    assert app_a.state.runtime is rt_a
    assert app_b.state.runtime is rt_b

    @app_a.post("/__write")
    async def _wa():
        db = dbmod.SessionLocal()
        try:
            db.add(SystemConfig(key="marker", value="A"))
            db.commit()
            return {"rows": db.query(SystemConfig).count()}
        finally:
            db.close()

    @app_b.post("/__write")
    async def _wb():
        db = dbmod.SessionLocal()
        try:
            db.add(SystemConfig(key="marker", value="B"))
            db.commit()
            return {"rows": db.query(SystemConfig).count()}
        finally:
            db.close()

    assert TestClient(app_a).post("/__write").json() == {"rows": 1}
    assert TestClient(app_b).post("/__write").json() == {"rows": 1}

    sa = rt_a.db.session_factory()
    sb = rt_b.db.session_factory()
    try:
        assert sa.query(SystemConfig).filter_by(value="A").count() == 1
        assert sa.query(SystemConfig).filter_by(value="B").count() == 0
        assert sb.query(SystemConfig).filter_by(value="B").count() == 1
        assert sb.query(SystemConfig).filter_by(value="A").count() == 0
    finally:
        sa.close()
        sb.close()


def test_late_module_and_gate_negative_controls(tmp_path):
    """迟到模块不回连真实 MySQL；两个负对照证明门禁有牙齿。"""
    import app_runtime
    import models.database as dbmod
    import main
    from fastapi.testclient import TestClient
    from models.orm import SystemConfig

    rt = app_runtime.create_test_runtime(tmp_path / "gate")

    # 迟到模块：模块级绑定 SessionLocal（delegate），首次 import 发生在请求内。
    mod_dir = tmp_path / "late_pkg"
    mod_dir.mkdir()
    mod_name = "late_probe_service"
    (mod_dir / (mod_name + ".py")).write_text(
        "from models.database import SessionLocal as _SL\n"
        "from models.orm import SystemConfig as _SC\n"
        "def write(k, v):\n"
        "    db = _SL()\n"
        "    try:\n"
        "        db.add(_SC(key=k, value=v)); db.commit()\n"
        "        return db.query(_SC).count()\n"
        "    finally:\n"
        "        db.close()\n",
        encoding="utf-8",
    )
    sys.path.insert(0, os.fspath(mod_dir))
    sys.modules.pop(mod_name, None)

    app = main.create_app(mode="cold", runtime=rt, **_BASELINE)

    @app.post("/__late")
    async def _late():
        mod = importlib.import_module(mod_name)           # 首次 import（迟到）
        return {"rows": mod.write("marker", "LATE")}

    # 门禁：直接调用生产默认库的 session_factory 一律抛（捕获任何回落）。
    real_sf = dbmod._default_db.session_factory

    def _gate(*a, **k):
        raise RuntimeError("GATE: production default DB session created")

    object.__setattr__(dbmod._default_db, "session_factory", _gate)
    try:
        resp = TestClient(app).post("/__late")
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"rows": 1}

        # 迟到模块的写入进了临时 DB，门禁未被触发。
        s = rt.db.session_factory()
        try:
            assert s.query(SystemConfig).filter_by(value="LATE").count() == 1
        finally:
            s.close()
        late_mod = sys.modules[mod_name]
        assert late_mod._SL is dbmod.SessionLocal        # 绑定的是 delegate

        # 负对照 1：绕过 shim 直接用 _default_db.session_factory() → 门禁捕获。
        with pytest.raises(RuntimeError, match="GATE"):
            dbmod._default_db.session_factory()
        # 负对照 2：无 runtime 上下文时委托回落生产默认 → 同样被门禁捕获。
        with pytest.raises(RuntimeError, match="GATE"):
            dbmod.SessionLocal()
    finally:
        object.__setattr__(dbmod._default_db, "session_factory", real_sf)
        sys.modules.pop(mod_name, None)
        if os.fspath(mod_dir) in sys.path:
            sys.path.remove(os.fspath(mod_dir))


def test_route_fingerprint_middleware_and_tools_unchanged():
    """R1a 指纹/中间件计数/工具集合逐字节不变；context middleware 不在 routes。"""
    import app_runtime
    import main
    from services.tool_registry import TOOL_REGISTRY

    normal = main.create_app(mode="normal", **_BASELINE)
    cold = main.create_app(mode="cold", **_BASELINE)
    assert len(normal.routes) == _NORMAL_ROUTE_COUNT
    assert len(cold.routes) == _COLD_ROUTE_COUNT
    assert main.route_fingerprint(normal) == _NORMAL_FINGERPRINT
    assert main.route_fingerprint(cold) == _COLD_FINGERPRINT
    assert len(TOOL_REGISTRY) == _EXPECTED_TOOL_COUNT

    # 纯 ASGI middleware 不进入 user_middleware（R1a 固定为 3）/ routes。
    assert len(normal.user_middleware) == 3
    assert isinstance(normal.middleware_stack, app_runtime.RuntimeContextMiddleware)
    assert normal.middleware_stack.runtime is normal.state.runtime
    assert not any(getattr(r, "path", "").startswith("/__runtime")
                   for r in normal.routes)


def test_task_supervisor_copy_context_enumerable_and_shutdown():
    """spawn 自动 copy_context（子任务继承 Runtime），可枚举，shutdown 清空。"""
    import app_runtime

    rt = app_runtime.Runtime()
    sup = rt.tasks
    seen = {}

    async def _run():
        tok = app_runtime.set_runtime(rt)
        try:
            async def _child():
                await asyncio.sleep(0)
                seen["inherited"] = app_runtime.get_runtime() is rt

            async def _forever():
                await asyncio.sleep(3600)

            t_child = sup.spawn(_child())
            t_forever = sup.spawn(_forever())
            assert len(list(sup)) == 2
            assert t_child in list(sup) and t_forever in list(sup)
            await asyncio.sleep(0.01)
            assert seen.get("inherited") is True          # create_task copy_context
            await sup.shutdown()
            assert len(list(sup)) == 0
            assert t_forever.done() or t_forever.cancelled()
        finally:
            app_runtime.reset_runtime(tok)

    asyncio.run(_run())


def test_search_public_uses_runtime_kaoxiang_path(tmp_path, monkeypatch):
    """search_public 用 rt.kaoxiang_db_path；真实 data/kaoxiang.db 前后不变。"""
    import app_runtime
    import services.vector_search_service as vss
    import services.rerank_service as rs
    from models.kaoxiang_models import KaoxiangKaodian

    rt = app_runtime.create_test_runtime(tmp_path / "kx")
    # 用 Runtime 自带的 KaoXiangDatabase 写一行（ORM 路径 == kaoxiang_db_path）。
    s = rt.kaoxiang.get_session()
    try:
        s.add(KaoxiangKaodian(
            kaodian="集合的基本运算", exam_trend="交集与并集",
            exam_examples='["真题1"]', exam_frequency="8考",
            core_competency="数学运算", topic_full="专题一 集合",
        ))
        s.commit()
    finally:
        s.close()

    # 真实（历史硬编码）data/kaoxiang.db 的前态。
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(vss.__file__)))
    real_kx = os.path.join(repo_root, "data", "kaoxiang.db")
    existed_before = os.path.exists(real_kx)
    mtime_before = os.path.getmtime(real_kx) if existed_before else None

    # 屏蔽与本断言无关的重路径（embedding / 向量后端 / rerank）。
    async def _no_hits(self, query, index=None, top_k=5):
        return []

    class _FakeRerank:
        async def rerank(self, query, docs, top_n=5):
            return docs

    monkeypatch.setattr(vss.VectorSearchService, "search", _no_hits)
    monkeypatch.setattr(vss.VectorSearchService, "_create_storage",
                        lambda self: object())
    monkeypatch.setattr(rs, "RerankService", _FakeRerank)

    async def _run():
        tok = app_runtime.set_runtime(rt)
        try:
            return await vss.VectorSearchService().search_public("集合", top_k=5)
        finally:
            app_runtime.reset_runtime(tok)

    docs = asyncio.run(_run())
    assert any(
        d.get("source") == "kaoxiang_sqlite"
        and str(d.get("key", "")).startswith("kaoxiang-sqlite-")
        for d in docs
    ), docs

    # 真实 data/kaoxiang.db 前后都不存在 / mtime 不变。
    assert os.path.exists(real_kx) == existed_before
    if existed_before:
        assert os.path.getmtime(real_kx) == mtime_before


def test_ready_engine_and_cold_runtime_db_none(tmp_path):
    """_ready_engine 走当前 Runtime；冷启动 runtime 允许 db=None。"""
    import app_runtime
    import models.database as dbmod
    import main

    rt = app_runtime.create_test_runtime(tmp_path / "ready")
    tok = app_runtime.set_runtime(rt)
    try:
        assert main._ready_engine() is rt.db.engine
    finally:
        app_runtime.reset_runtime(tok)
    # 无上下文回落模块级默认 engine（生产等价）。
    assert main._ready_engine() is dbmod.engine

    cold = app_runtime.Runtime()                          # db=None / kaoxiang=None
    assert cold.db is None
    app = main.create_app(mode="cold", runtime=cold, **_BASELINE)
    assert app.state.runtime is cold
    # db=None 时委托回落模块级默认（不抛、不连库）。
    tok = app_runtime.set_runtime(cold)
    try:
        s = dbmod.SessionLocal()
        try:
            assert s.bind is dbmod._default_db.engine
        finally:
            s.close()
    finally:
        app_runtime.reset_runtime(tok)


# ══════════════════════════════════════════════════════════════════════════
# Commit 2 — file_lock_db_path / vector_root 两条路径 + config
# ══════════════════════════════════════════════════════════════════════════

def test_config_path_defaults_and_default_runtime():
    """config 三条路径默认值保持现状；create_default_runtime 读取 config。"""
    import os
    import config as config_mod
    import app_runtime
    from config import settings

    repo_root = os.path.dirname(os.path.abspath(config_mod.__file__))
    assert settings.FECLAW_FILE_LOCK_DB == "/tmp/feclaw_file_locks.db"
    assert settings.VECTOR_ROOT == os.path.join(repo_root, "data", "vectors")
    assert settings.FECLAW_KAOXIANG_DB == os.path.join(repo_root, "data", "kaoxiang.db")

    default = app_runtime.create_default_runtime()
    assert default.file_lock_db_path == settings.FECLAW_FILE_LOCK_DB
    assert default.vector_root == settings.VECTOR_ROOT
    assert default.kaoxiang_db_path == settings.FECLAW_KAOXIANG_DB
    assert default.kaoxiang.db_path == default.kaoxiang_db_path


def test_paths_isolated_lock_and_vectors(tmp_path):
    """tmp_path 下出现 lock db 与 vectors；真实 C:\\tmp 锁库 / repo/data/vectors
    的 mtime 前后不变（v1.2 §A.1）。"""
    import os
    import app_runtime
    from config import settings
    from services.file_locker import DistributedFileLock
    from services.vector_search_service import NumpyVecStorage

    rt = app_runtime.create_test_runtime(tmp_path / "paths")

    # 真实路径（生产默认）的前态。Windows 上 /tmp/... → C:\tmp\...
    real_lock = os.path.abspath(settings.FECLAW_FILE_LOCK_DB)
    real_vectors = settings.VECTOR_ROOT
    lock_existed = os.path.exists(real_lock)
    lock_mtime = os.path.getmtime(real_lock) if lock_existed else None
    vec_existed = os.path.isdir(real_vectors)
    vec_mtime = os.path.getmtime(real_vectors) if vec_existed else None

    tok = app_runtime.set_runtime(rt)
    try:
        lock = DistributedFileLock()                       # 8 个调用点同款：无参
        assert lock._db_path == rt.file_lock_db_path
        storage = NumpyVecStorage()
        assert storage.vector_root == rt.vector_root
    finally:
        app_runtime.reset_runtime(tok)

    assert os.path.exists(rt.file_lock_db_path)            # tmp_path 下出现 lock db
    assert os.path.isdir(rt.vector_root)                   # tmp_path 下出现 vectors 目录
    # 真实路径未被触碰（不存在则仍不存在，存在则 mtime 不变）。
    assert os.path.exists(real_lock) == lock_existed
    if lock_existed:
        assert os.path.getmtime(real_lock) == lock_mtime
    assert os.path.isdir(real_vectors) == vec_existed
    if vec_existed:
        assert os.path.getmtime(real_vectors) == vec_mtime


def test_vector_search_service_construction_uses_runtime_vector_root(tmp_path, monkeypatch):
    """VectorSearchService() 在 numpy 后端下用 runtime.vector_root，不写真实目录。"""
    import os
    import app_runtime
    from config import settings
    import services.vector_search_service as vss

    monkeypatch.setattr(settings, "VECTOR_STORAGE_BACKEND", "numpy")
    rt = app_runtime.create_test_runtime(tmp_path / "vss")
    real_vectors = settings.VECTOR_ROOT
    vec_existed = os.path.isdir(real_vectors)
    vec_mtime = os.path.getmtime(real_vectors) if vec_existed else None

    tok = app_runtime.set_runtime(rt)
    try:
        svc = vss.VectorSearchService()
    finally:
        app_runtime.reset_runtime(tok)

    assert isinstance(svc.storage, vss.NumpyVecStorage)
    assert svc.storage.vector_root == rt.vector_root
    assert os.path.isdir(rt.vector_root)
    assert os.path.isdir(real_vectors) == vec_existed
    if vec_existed:
        assert os.path.getmtime(real_vectors) == vec_mtime


def test_file_locker_call_sites_are_all_no_arg():
    """8 个 DistributedFileLock 调用点全部无参 → 默认解析到 Runtime 即够，
    无需逐个改调用点（sandbox_manager 类级单例留 B4 登记）。"""
    import os
    import re

    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    files = [
        os.path.join(repo, "services", "sandbox_manager.py"),
        os.path.join(repo, "services", "virtual_filesystem.py"),
    ]
    pat = re.compile(r"DistributedFileLock\s*\(([^)]*)\)")
    calls = []
    for path in files:
        with open(path, "r", encoding="utf-8") as fh:
            for m in pat.finditer(fh.read()):
                calls.append((os.path.basename(path), m.group(1).strip()))
    assert len(calls) == 8, calls
    assert all(arg == "" for _, arg in calls), calls


def test_file_locker_explicit_path_override(tmp_path):
    """显式 db_path 仍优先（向后兼容），不读 Runtime 路径。"""
    import os
    import app_runtime
    from services.file_locker import DistributedFileLock

    custom = os.fspath(tmp_path / "explicit_locks.db")
    tok = app_runtime.set_runtime(
        app_runtime.Runtime(file_lock_db_path="SHOULD_NOT_BE_USED")
    )
    try:
        lock = DistributedFileLock(db_path=custom)
    finally:
        app_runtime.reset_runtime(tok)
    assert lock._db_path == custom
    assert os.path.exists(custom)
