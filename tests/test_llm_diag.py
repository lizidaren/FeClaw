"""``services.llm_diag`` 的单元测试：计数器语义 + 只读快照的健壮性。

这组测试的价值不是「覆盖率」，而是钉住两条约束：
1. 热路径计数 **只加不骗**（send/stream 成对、峰值单调、异常也不泄漏）；
2. 快照面对**任意残缺对象**（测试替身、已关闭 client、没有 httpcore 内部）
   都不能抛异常 —— 它会在卡死现场被调用，不能反过来把业务搞崩。
"""

import logging
import weakref

import pytest

from services import llm_diag


class _FakePool:
    def __init__(self):
        self._connections = []


class _FakeTransport:
    def __init__(self):
        self._pool = _FakePool()


class _FakeClient:
    """最小 httpx.AsyncClient 替身：可弱引用、能挂 _transport。"""

    def __init__(self, label="fake"):
        self._transport = _FakeTransport()
        self.is_closed = False
        self._label = label


@pytest.fixture(autouse=True)
def _clean():
    llm_diag.reset_for_tests()
    yield
    llm_diag.reset_for_tests()


def test_send_and_stream_counters_are_symmetric():
    c = _FakeClient()
    llm_diag.register_client(c, "test")

    llm_diag.send_started(c)
    llm_diag.stream_started(c)
    snap = llm_diag.counters()
    assert snap["send_waiting"] == 1
    assert snap["inflight"] == 1
    assert snap["peak_send_waiting"] == 1

    llm_diag.send_finished(c)
    llm_diag.stream_finished(c)
    snap = llm_diag.counters()
    assert snap["send_waiting"] == 0
    assert snap["inflight"] == 0
    # 峰值保留（用于回答「最多同时几条流」）
    assert snap["peak_send_waiting"] == 1
    assert snap["sends_total"] == 1
    assert snap["streams_total"] == 1

    detail = llm_diag.describe_client(c)
    assert detail["active_sends"] == 0
    assert detail["sends"] == 1
    assert detail["last_send_ms"] is not None


def test_counters_never_go_negative():
    # 防御：重复 finished / 未 start 就 finish 不能把计数打成负数
    llm_diag.send_finished()
    llm_diag.stream_finished()
    llm_diag.send_finished()
    snap = llm_diag.counters()
    assert snap["send_waiting"] == 0
    assert snap["inflight"] == 0


def test_stream_error_counted_separately():
    llm_diag.stream_started()
    llm_diag.stream_finished(error=True)
    assert llm_diag.counters()["stream_errors"] == 1
    assert llm_diag.counters()["inflight"] == 0


def test_stream_end_kinds_are_counted():
    # 「怎么结束的」是判断 h2 流是否被主动 break（服务端半开）的证据
    llm_diag.note_stream_end("done_marker")
    llm_diag.note_stream_end("eof")
    llm_diag.note_stream_end("timeout")
    llm_diag.note_stream_end("transport:ReadTimeout")
    c = llm_diag.counters()
    assert c["streams_done_marker"] == 1
    assert c["streams_eof"] == 1
    assert c["streams_abnormal"] == 2


def test_runtime_detail_is_cheap_and_never_raises():
    d = llm_diag.runtime_detail()
    assert isinstance(d, dict)
    # Linux 下能从 /proc 读到线程数（至少 1 = 当前线程）；非 Linux 允许缺省。
    if "threads_total" in d:
        assert d["threads_total"] >= 1


def test_rebuild_counted():
    assert llm_diag.note_rebuild() == 1
    assert llm_diag.note_rebuild() == 2
    assert llm_diag.counters()["rebuilds"] == 2


def test_register_uses_weakref_so_clients_do_not_leak():
    c = _FakeClient()
    llm_diag.register_client(c, "weak")
    assert "weak" in [d["label"] for d in
                      [llm_diag.describe_client(c)]]
    ref = weakref.ref(c)
    del c
    # 没有其他强引用时，登记不会把 client 钉在内存里
    assert ref() is None


def test_snapshot_survives_broken_client():
    class Broken:
        def __init__(self):
            self.is_closed = False

        @property
        def _transport(self):  # noqa: D401 - deliberately explodes
            raise RuntimeError("boom")

    b = Broken()
    try:
        llm_diag.register_client(b, "broken")
    except TypeError:
        pytest.skip("Broken 不可弱引用")

    snap = llm_diag.snapshot(include_clients=True, include_sockets=False)
    assert snap["counters"]["inflight"] == 0
    # 不抛异常即可；坏 client 允许没有 pool 字段
    assert isinstance(snap["clients"], list)


def test_snapshot_redacts_origin_in_health_view():
    c = _FakeClient()
    llm_diag.register_client(c, "shared#1")
    view = llm_diag.health_view()
    assert view["counters"]["inflight"] == 0
    blob = repr(view)
    assert "https://" not in blob  # 公开探活不暴露上游地址


def test_log_state_emits_greppable_line(caplog):
    caplog.set_level(logging.INFO, logger="services.llm_diag")
    llm_diag.send_started()
    llm_diag.log_state("send_start")
    assert any("[LLM] streams inflight=0 send_waiting=1" in r.message
               for r in caplog.records)
