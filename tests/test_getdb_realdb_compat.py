"""
B2 回归兼容层：``models.database.get_db()`` 与 ``tests/conftest.py::real_db`` 共存。

背景（主 agent 对照实验结案）：
  * B2 之前 ``a06c025``：1765 passed / 0 failed（默认层）。
  * B2+B3 ``9d1f85a``：1751 passed / 54 failed，54 条全部由 B2 引入
    （ONLY_AFTER_B2=54 / ONLY_BEFORE_B2=0 / COMMON=0）。
  * 根因：B2 把 ``get_db()`` 写成 ``yield from _resolve_db().get_db()``，它直接取
    ``Runtime.db.session_factory``，**绕过** ``real_db`` 对模块级 ``SessionLocal``
    的 ``patch.object`` 扫描 —— fixture 往 in-memory SQLite 写用户，请求经
    ``Depends(get_db)`` 落到 app runtime 的（文件）库，两库分裂。

修复后 ``get_db()`` 改走「模块级 ``SessionLocal`` 名字的当前绑定」：
  * ``real_db`` patch 了 ``models.database.SessionLocal`` → 测试工厂 → in-memory（同库）；
  * 未 patch、有显式 runtime → ``SessionLocal()`` 薄委托仍解析 ``runtime.db``（B2 不退化）；
  * 未 patch、无 runtime → 薄委托回落 ``_default_db``（生产/CLI 等价）。

本文件的三个角色：
  1. ``test_get_db_shares_real_db_inmemory_db`` —— 看门用例（修后绿 / 改回旧实现即变红）；
  2. ``test_explicit_runtime_still_isolates`` —— 证明显式 runtime 路径不退化；
  3. ``test_negative_control_legacy_get_db_reintroduces_split`` —— 单变量负对照：只把
     ``get_db`` 换回 B2 初版实现，证明「两库分裂」会重现、看门断言必然变红；
  4. ``test_no_explicit_runtime_falls_back_to_default_db`` —— 无 runtime 时回落等价性。
"""

import contextvars

import pytest

from models.database import User
from utils.auth import hash_password


# ── 辅助 ────────────────────────────────────────────────────────────────────
def _seed_user(real_db, username):
    """用 fixture 工厂往 in-memory 库写入一个用户，返回其 id。"""
    db = real_db()
    try:
        user = User(
            username=username,
            password_hash=hash_password("pw123456"),
            salt=None,
            is_admin=False,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id
    finally:
        db.close()


def _guard_same_db(real_db, dbmod, username):
    """看门逻辑：写入 ``real_db``，经 ``get_db()`` 读取；同库则可见。

    与 ``test_get_db_shares_real_db_inmemory_db`` 共用，负对照也在 legacy ``get_db``
    下调用它 —— 那里期望它抛 AssertionError（即「变红」）。把查询期的连接异常
    （例如 revert 后连不上 ``_default_db`` 的 MySQL）也归一成 AssertionError，
    使看门与后端无关。
    """
    _seed_user(real_db, username)
    gen = dbmod.get_db()
    session = next(gen)
    try:
        try:
            found = session.query(User).filter(User.username == username).first()
        except Exception as exc:  # noqa: BLE001 —— 连接失败等价于「不同库」
            raise AssertionError(
                f"get_db() 与 real_db 分裂（查询失败）：{type(exc).__name__}: {exc}"
            )
    finally:
        gen.close()  # 触发 yield 依赖的 finally: db.close()
    assert found is not None, "get_db() 与 real_db 不是同一个库（DB 分裂）"
    return found


# ── 1. 看门用例：real_db patch 后 get_db() 与 fixture 同库 ───────────────────
def test_get_db_shares_real_db_inmemory_db(real_db):
    """修后：``real_db`` 把 ``models.database.SessionLocal`` 换成 in-memory 测试工厂，
    ``get_db()`` 必须跟着这个名字走 —— fixture 写入的行，经 ``get_db()`` 可见。

    这是「负对照」的看门本体：若把源码改回 ``yield from _resolve_db().get_db()``，
    本用例立即变红（``found is None`` 或连不上库）。
    """
    from models import database as dbmod

    # 机制自证：模块级名字确实被 real_db 替换为 fixture 工厂（同一对象）。
    assert dbmod.SessionLocal is real_db, (
        "real_db 未替换 models.database.SessionLocal —— 修复前提不成立"
    )

    found = _guard_same_db(real_db, dbmod, "compat_same_db")
    assert found.username == "compat_same_db"

    # 引擎身份（不执行 SQL）：get_db() 的会话与 fixture 同引擎。
    fixture_session = real_db()
    gen = dbmod.get_db()
    get_db_session = next(gen)
    try:
        assert get_db_session.get_bind() is fixture_session.get_bind()
    finally:
        gen.close()
        fixture_session.close()


# ── 2. 显式 runtime 不退化（B2 隔离语义）─────────────────────────────────────
def test_explicit_runtime_still_isolates(tmp_path):
    """未 patch、注入显式 ``create_test_runtime`` 时，``get_db()`` 仍解析
    ``runtime.db``（独立临时 SQLite），既不回落默认库、也不误用别的库。
    """
    import app_runtime
    from models import database as dbmod

    # 前提：SessionLocal 未被 real_db 替换（仍是规范薄委托）。
    assert dbmod.SessionLocal is dbmod._SESSIONLOCAL_DELEGATE, (
        "模块级 SessionLocal 仍处于被 patch 状态 —— 用例前提不成立"
    )

    rt = app_runtime.create_test_runtime(tmp_path / "rt")
    token = app_runtime.set_runtime(rt)
    try:
        # 经 get_db() 写入
        gen = dbmod.get_db()
        session = next(gen)
        try:
            session.add(
                User(
                    username="rt_probe",
                    password_hash=hash_password("pw123456"),
                    salt=None,
                    is_admin=False,
                )
            )
            session.commit()
        finally:
            gen.close()

        # 经 runtime.db 自己的工厂读回 ⇒ 同一隔离库
        check = rt.db.session_factory()
        try:
            found = check.query(User).filter(User.username == "rt_probe").first()
            assert found is not None, "get_db() 未走显式 runtime.db"
            assert check.get_bind() is rt.db.engine
        finally:
            check.close()

        # get_db() 会话本身绑定 runtime.db 引擎（引擎身份直证）
        gen2 = dbmod.get_db()
        s2 = next(gen2)
        try:
            assert s2.get_bind() is rt.db.engine
        finally:
            gen2.close()
    finally:
        app_runtime.reset_runtime(token)


# ── 3. 负对照：把 get_db 改回旧实现时必然变红 ────────────────────────────────
def test_negative_control_legacy_get_db_reintroduces_split(real_db, monkeypatch):
    """单变量负对照：只把 ``models.database.get_db`` 换回 B2 初版实现
    ``yield from _resolve_db().get_db()``，其余一切不变（``real_db`` 仍 patch 着
    ``SessionLocal``、runtime 未显式设置）。证明：

      (1) legacy 会话连的是 ``runtime/_default_db`` 的引擎，而非 ``real_db`` 的
          in-memory 引擎 —— 两库分裂（引擎身份比较，不执行 SQL，后端无关）；
      (2) 看门断言在 legacy 下必然抛 AssertionError —— 这正是 54 个失败的根因。

    因此一旦有人把源码改回旧实现，``test_get_db_shares_real_db_inmemory_db``
    会立刻变红，回归无法静默通过。
    """
    from models import database as dbmod

    def legacy_get_db():
        # 精确复刻 B2 初版 get_db（9d1f85a）：绕过模块级 SessionLocal 名字。
        yield from dbmod._resolve_db().get_db()

    monkeypatch.setattr(dbmod, "get_db", legacy_get_db)

    # (1) 引擎层分裂：legacy 连 _default_db.engine，与 fixture in-memory 不同。
    fixture_session = real_db()
    gen = dbmod.get_db()  # = legacy_get_db
    legacy_session = next(gen)
    try:
        fixture_bind = fixture_session.get_bind()
        legacy_bind = legacy_session.get_bind()
    finally:
        gen.close()
        fixture_session.close()
    assert legacy_bind is not fixture_bind, (
        "legacy get_db 竟与 real_db 同引擎 —— 负对照失效，根因判断需重审"
    )

    # (2) 看门逻辑在 legacy 下必须变红（用不同用户名避免与 (1) 互相影响）。
    with pytest.raises(AssertionError):
        _guard_same_db(real_db, dbmod, "compat_negctl")


# ── 4. 无显式 runtime 时回落 _default_db（生产/CLI 等价）─────────────────────
def test_no_explicit_runtime_falls_back_to_default_db():
    """未 patch、无 runtime：``SessionLocal()`` 薄委托回落 ``_default_db``。

    用全新空 ``contextvars.Context()`` 强制 ContextVar 未设置，隔离其它用例可能
    残留的 runtime，确定性地验证回落语义。
    """
    from models import database as dbmod

    assert dbmod.SessionLocal is dbmod._SESSIONLOCAL_DELEGATE

    def _probe():
        gen = dbmod.get_db()
        s = next(gen)
        try:
            return s.get_bind()
        finally:
            gen.close()

    bind = contextvars.Context().run(_probe)
    assert bind is dbmod._default_db.engine
