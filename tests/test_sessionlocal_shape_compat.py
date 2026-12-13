"""
B2 第二类回归（``SessionLocal`` 形状）的兼容层与负对照 —— 与 get_db 两库分裂
``tests/test_getdb_realdb_compat.py`` 分开，两个独立根因各自一套证据。

根因：pre-B2 的 ``SessionLocal`` 是 ``sessionmaker`` **实例**（不是 function
descriptor）；B2 把它换成 0 参数 ``def SessionLocal():``。既有 unittest 经典写法
（``test_static_site.py::TestStaticSiteIntegration.setUpClass``）把 callable 存成
类属性：

    cls.SessionLocal = SessionLocal
    ...
    self.SessionLocal()   # 函数是 descriptor → 绑定成 bound method → 传入 self

于是抛 ``TypeError: SessionLocal() takes 0 positional arguments but 1 was given``，
完整默认层里 ``test_static_site.py`` 6 例失败。pre-B2 的 sessionmaker 实例不是
descriptor，不会绑定，所以 a06c025 基线里这 6 例是过的。此根因与 ``real_db`` /
``get_db`` 完全无关（这些 unittest 用例不用 real_db，全走模块级委托，库是一致的）。

修法：``SessionLocal`` **保留为普通函数**（B2 契约
``tests/test_runtime_injection.py:87`` 断言 ``isinstance(..., FunctionType)``），
仅改为 ``def SessionLocal(*_args, **_kwargs)`` 容忍绑定注入的多余 ``self``。
委托语义逐字不变：忽略所有入参，调用时解析 runtime 返回新 Session。

本文件三个角色：
  1. ``test_sessionlocal_tolerates_class_attribute_binding`` —— 看门用例（修后绿 /
     把源码改回 0 参数 def 函数即变红）；
  2. ``test_sessionlocal_remains_plain_function`` —— B2 形状契约不退化；
  3. ``test_negative_control_revert_to_zero_arg_def_goes_red`` —— 单变量负对照：
     仅把 ``SessionLocal`` 换回 0 参数 def 形状，类属性调用必须抛 TypeError，
     证明修复有牙齿、6 例失败的形状根因可复现。
"""

import types

import pytest


def _class_attr_call(sessionlocal):
    """复刻 test_static_site.py 的形状：把 callable 存为类属性，经实例调用。

    ``self.SessionLocal()`` 对 0 参数 def 函数会绑定成 bound method 并传入 self。
    """
    cls = type("ShapeProbe", (), {"SessionLocal": sessionlocal})
    return cls().SessionLocal()


# ── 1. 看门用例：类属性绑定不再抛 TypeError ──────────────────────────────────
def test_sessionlocal_tolerates_class_attribute_binding():
    """修后：``self.SessionLocal()`` 经 bound method 注入的 self 被容忍，返回 Session，
    且与直接 ``SessionLocal()`` 解析到同一个库。若把源码改回 0 参数 def 函数，
    本用例立即变红（TypeError）—— 即 test_static_site.py 6 例的失败形状。
    """
    from models import database as dbmod

    via_instance = _class_attr_call(dbmod.SessionLocal)  # 修后不抛 TypeError
    direct = dbmod.SessionLocal()
    try:
        # 两个合法形状解析到同一个库（不写死 _default_db，避免受环境/残留 runtime 影响）
        assert via_instance.get_bind() is not None
        assert via_instance.get_bind() is direct.get_bind()
    finally:
        via_instance.close()
        direct.close()


# ── 2. B2 形状契约不退化 ─────────────────────────────────────────────────────
def test_sessionlocal_remains_plain_function():
    """仍是货真价实的普通函数（不是 callable-object / partial / sessionmaker
    实例），与 tests/test_runtime_injection.py:87 的 B2 断言同款，且仍是规范委托。
    """
    from models import database as dbmod

    assert isinstance(dbmod.SessionLocal, type(lambda: None))
    assert isinstance(dbmod.SessionLocal, types.FunctionType)
    assert dbmod.SessionLocal is dbmod._SESSIONLOCAL_DELEGATE


# ── 3. fail-loud 闸：带参数形状必须响亮报错，合法形状正常返回 Session ──────────
def test_fail_loud_gate_rejects_extra_args():
    """``SessionLocal(bind=...)`` / ``SessionLocal(a, b)`` / 位置参数+kwarg 一律
    ``TypeError``（绝不静默吞参数连错库）；``SessionLocal()`` 与单位置参数
    （模拟 unittest descriptor 注入的 self）正常返回绑定到同一库的 Session。
    """
    from models import database as dbmod

    # 非法形状：响亮报错
    with pytest.raises(TypeError):
        dbmod.SessionLocal(bind="sqlite:///somewhere_else.db")
    with pytest.raises(TypeError):
        dbmod.SessionLocal("a", "b")
    with pytest.raises(TypeError):
        dbmod.SessionLocal(object(), unexpected_kw=1)

    # 合法形状：0 参（生产/CLI/get_db）与 1 个位置参数（descriptor 注入的 self）
    s0 = dbmod.SessionLocal()
    s1 = dbmod.SessionLocal(object())
    try:
        assert s0.get_bind() is not None
        assert s1.get_bind() is s0.get_bind()
    finally:
        s0.close()
        s1.close()


# ── 4. 负对照：改回 0 参数 def 形状必须变红 ───────────────────────────────────
def test_negative_control_revert_to_zero_arg_def_goes_red(monkeypatch):
    """单变量负对照：只把 ``models.database.SessionLocal`` 换回 B2 初版的
    0 参数 def 函数（委托逻辑完全相同，唯独不容忍多余 self），其余一切不变。
    类属性 bound-method 调用必须抛 TypeError —— 证明 6 例失败的形状根因，
    也证明 ``test_sessionlocal_tolerates_class_attribute_binding`` 有牙齿。
    """
    from models import database as dbmod

    def legacy_zero_arg():
        return dbmod._resolve_db().session_factory()

    monkeypatch.setattr(dbmod, "SessionLocal", legacy_zero_arg)
    with pytest.raises(TypeError, match="positional arguments"):
        _class_attr_call(dbmod.SessionLocal)
