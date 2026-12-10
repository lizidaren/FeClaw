"""
R1b-B5 — 新测试显式分层 / real_db 退出路径（tests/test_explicit_layers.py）。

证据分层（主仓 venv + SQLite 临时库；不连真实 MySQL/Redis/COS/DNS/FUSE，
不启动真实 lifespan、不跑迁移、不复用 conftest.py::real_db 的 sys.modules 扫描）：

  ① 新测试不依赖 real_db、不 patch sys.modules：
     - request.fixturenames 里没有 real_db / mock_db；
     - 模块级 models.database.SessionLocal 仍是规范薄委托 _SESSIONLOCAL_DELEGATE
       （real_db 的 sys.modules 扫描一旦发生就会把它换掉）；
     - 会话来源由 ContextVar 委托在调用时解析，SessionLocal() 绑定的是
       isolated_runtime.db.engine，而非 _default_db.engine。
  ② isolated_runtime 下「请求写」进临时库：create_app(runtime=rt) 的 ASGI
     请求经 SessionLocal() 写入，行落在 rt.db（临时库），生产默认库不受影响。
  ③ isolated_runtime 下「后台写」进临时库：copy_context().run 的跨上下文写 与
     rt.tasks.spawn 的后台协程（asyncio.create_task 自动 copy_context）都经
     SessionLocal() 写入同一临时库，不回落生产默认。
  ④ 两个独立 runtime 互不共享：fixture 的 isolated_runtime 与另一个显式
     create_test_runtime 构造的 runtime，engine 不同、各自写入互相不可见
     （沿用 B4 test_runtime_singletons.py 的显式分层写法）。
  ⑤ app_db 与 runtime.db 同一 engine：app_db 就是 rt.db.session_factory，
     app_db() 的 bind 即 rt.db.engine。
  ⑥ 静态自证：本文件所有 test_* 不请求 real_db / mock_db，全文不做
     sys.modules 替换/赋值或任何 mock/patch 调用（不 mock 被测对象造绿）。

运行（主仓 venv，cwd=worktree）：
  pytest tests/test_explicit_layers.py -q
"""

import asyncio
import ast
from pathlib import Path

import app_runtime
import models.database as _dbmod

from models.orm import SystemConfig

# 收集期快照：证明后续没有任何用例 patch 掉模块级 SessionLocal（real_db 的
# sys.modules 扫描会把这个名字替换为它自己的 session_factory）。
_DELEGATE_AT_COLLECTION = _dbmod.SessionLocal

# 与 B2 test_runtime_injection.py 完全一致的纯构造参数：测试 app 的 lifespan
# 空转，不进入真实启动路径、不挂真实后台任务、不暴露 docs。
_BASELINE = dict(
    expose_docs=False,
    desktop_enabled=False,
    start_background_tasks=False,
)


# ─────────────────────────────────────────────────────────────────────────────
# ① 新测试不依赖 real_db、不 patch sys.modules（行为直证）
# ─────────────────────────────────────────────────────────────────────────────
def test_explicit_layer_does_not_use_real_db_or_patch_sys_modules(
    request, isolated_runtime, app_db
):
    # (a) 本用例声明（含传递依赖）的 fixture 里没有 real_db / mock_db。
    assert "real_db" not in request.fixturenames
    assert "mock_db" not in request.fixturenames

    # (b) 模块级 SessionLocal 仍是规范薄委托：real_db 的 sys.modules 扫描一旦
    #     运行，必然把这个名字替换成它自己的 session_factory。
    assert _dbmod.SessionLocal is _DELEGATE_AT_COLLECTION
    assert _dbmod.SessionLocal is _dbmod._SESSIONLOCAL_DELEGATE

    # (c) 会话来源走 ContextVar 委托：当前上下文就是 isolated_runtime。
    assert app_runtime.get_runtime() is isolated_runtime
    s = _dbmod.SessionLocal()
    try:
        assert s.get_bind() is isolated_runtime.db.engine
        assert s.get_bind() is not _dbmod._default_db.engine
    finally:
        s.close()

    # (d) app_db 就是本 runtime 的工厂（⑤ 再证其 engine 同一性）。
    assert app_db is isolated_runtime.db.session_factory


# ─────────────────────────────────────────────────────────────────────────────
# ② 请求写进临时库（真实 ASGI 请求，经 SessionLocal() 委托）
# ─────────────────────────────────────────────────────────────────────────────
def test_isolated_runtime_request_write_lands_in_temp_db(isolated_runtime, app_db):
    import main
    from fastapi.testclient import TestClient

    rt = isolated_runtime
    app = main.create_app(mode="cold", runtime=rt, **_BASELINE)
    assert app.state.runtime is rt

    @app.post("/__explicit_req")
    async def _req():
        db = _dbmod.SessionLocal()
        try:
            db.add(SystemConfig(key="req", value="REQ"))
            db.commit()
            return {"rows": db.query(SystemConfig).count()}
        finally:
            db.close()

    resp = TestClient(app).post("/__explicit_req")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"rows": 1}

    # 行落在临时库（app_db = rt.db.session_factory），不是生产默认库。
    s = app_db()
    try:
        assert s.get_bind() is rt.db.engine
        assert s.get_bind() is not _dbmod._default_db.engine
        assert s.query(SystemConfig).filter_by(value="REQ").count() == 1
    finally:
        s.close()


# ─────────────────────────────────────────────────────────────────────────────
# ③ 后台写进临时库（copy_context 跨上下文 + TaskSupervisor.spawn 后台协程）
# ─────────────────────────────────────────────────────────────────────────────
def test_isolated_runtime_background_write_lands_in_temp_db(isolated_runtime, app_db):
    rt = isolated_runtime

    # (1) B3 显式传播：copy_context().run 的跨上下文（线程/裸协程边界）写。
    #     捕获当前上下文（含 fixture 设置的 rt），在捕获的上下文里执行写库。
    ctx = app_runtime.copy_context()

    def _background_write():
        # 显式证明：后台写解析到的就是本测试的 isolated_runtime，不是生产默认。
        assert app_runtime.get_runtime() is rt
        db = _dbmod.SessionLocal()
        try:
            assert db.get_bind() is rt.db.engine
            assert db.get_bind() is not _dbmod._default_db.engine
            db.add(SystemConfig(key="bg_ctx", value="BG_CTX"))
            db.commit()
        finally:
            db.close()

    ctx.run(_background_write)

    # (2) TaskSupervisor.spawn 的后台协程写（asyncio.create_task 自动 copy_context）。
    async def _bg():
        # 显式在协程内 set/reset，使 copy_context 继承无歧义（与 B4 写法一致）。
        tok = app_runtime.set_runtime(rt)
        try:
            async def _write():
                db = _dbmod.SessionLocal()
                try:
                    assert db.get_bind() is rt.db.engine
                    db.add(SystemConfig(key="bg_task", value="BG_TASK"))
                    db.commit()
                finally:
                    db.close()

            task = rt.tasks.spawn(_write())   # create_task 自动 copy_context
            await asyncio.gather(task)
        finally:
            app_runtime.reset_runtime(tok)

    asyncio.run(_bg())

    # 两处后台写都落在同一个临时库，且未混进生产默认库。
    s = app_db()
    try:
        assert s.get_bind() is rt.db.engine
        assert s.query(SystemConfig).filter_by(value="BG_CTX").count() == 1
        assert s.query(SystemConfig).filter_by(value="BG_TASK").count() == 1
    finally:
        s.close()


# ─────────────────────────────────────────────────────────────────────────────
# ④ + ⑤ 两个独立 runtime 互不共享 / app_db 与 runtime.db 同一 engine
# ─────────────────────────────────────────────────────────────────────────────
def test_two_isolated_runtimes_do_not_share_and_app_db_same_engine(
    isolated_runtime, app_db, tmp_path
):
    rt_a = isolated_runtime      # fixture 提供的 per-test runtime
    # 第二个独立 runtime：沿用 B4 test_runtime_singletons.py 的显式分层写法
    # （create_test_runtime + set_runtime/reset_runtime，不复用 real_db）。
    rt_b = app_runtime.create_test_runtime(tmp_path / "second")

    try:
        # 两个 runtime 的 engine / session_factory / 考向库路径都不同。
        assert rt_a.db.engine is not rt_b.db.engine
        assert rt_a.db.session_factory is not rt_b.db.session_factory
        assert rt_a.kaoxiang_db_path != rt_b.kaoxiang_db_path

        # ⑤ app_db 与 runtime.db 同一 engine（app_db 归属 rt_a）。
        s_a = app_db()
        try:
            assert app_db is rt_a.db.session_factory
            assert s_a.get_bind() is rt_a.db.engine
        finally:
            s_a.close()

        # 往 rt_a 写一行，只应在 rt_a 可见。
        s = app_db()
        try:
            s.add(SystemConfig(key="a", value="A"))
            s.commit()
        finally:
            s.close()

        # 绑定 rt_b 后再经 SessionLocal() 写一行，只应在 rt_b 可见。
        tok = app_runtime.set_runtime(rt_b)
        try:
            s = _dbmod.SessionLocal()
            try:
                assert s.get_bind() is rt_b.db.engine
                s.add(SystemConfig(key="b", value="B"))
                s.commit()
            finally:
                s.close()
        finally:
            app_runtime.reset_runtime(tok)

        # 互不共享：A 看不到 B 的行，B 看不到 A 的行。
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

        # 恢复后上下文仍是 fixture 的 rt_a（token 还原正确，ContextVar 不泄漏）。
        assert app_runtime.get_runtime() is rt_a
    finally:
        rt_b.db.engine.dispose()
        rt_b.kaoxiang.engine.dispose()


# ─────────────────────────────────────────────────────────────────────────────
# ⑥ 静态自证：本文件不依赖 real_db、不 patch sys.modules、不 mock 造绿
# ─────────────────────────────────────────────────────────────────────────────
def test_explicit_layers_module_static_audit():
    src = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)

    # (a) 没有任何 test_* 把 real_db / mock_db 作为 fixture 形参。
    legacy = {"real" + "_db", "mock" + "_db"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            params = {a.arg for a in node.args.args}
            assert params.isdisjoint(legacy), f"{node.name} 请求了 legacy 夹具"

    # (b) 全文无 patch.object / monkeypatch.setattr / setattr 等替换调用
    #     （不 mock 被测对象、不复用 real_db 的 sys.modules 扫描）。
    forbidden_calls = {"patch", "setattr", "delattr", "setitem"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
            assert name not in forbidden_calls, f"出现替换/打桩调用: {name}"

    # (c) 不存在把 sys.modules 作为赋值目标（real_db 扫描 / mock_db patch 的对象）。
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                seg = ast.get_source_segment(src, t) or ""
                assert ("sys" + ".modules") not in seg, "出现 sys.modules 赋值"
