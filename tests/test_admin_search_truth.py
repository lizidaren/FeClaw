"""S5 接口语义回归：失败必须可表达（不把「查不出来」当 0、不把失败当成功）。

覆盖三条契约（对应 ``notes/refactor/FRONTEND-CONTRACT.md`` §3.5 / §3.6 / §3.19）：

1. ``GET /admin/stats``：计数查询失败 ⇒ ``None`` + ``count_errors[<字段>]``，
   不再返回 0；``llm_status`` 拆成 ``key_configured`` / ``probe_ok``。
2. ``GET /api/agent/{hash}/search``：空结果 / 失败不再伪造一条结果 ——
   空结果 ``ok:true + results:[]``，失败 ``502 + ok:false``。
3. ``GET /api/console/status``：``storage`` 是 ``null``（未实现），不是 ``"--"`` 占位。

分层（R1b-B5）：用 ``isolated_runtime`` / ``app_db`` 显式分层，**不**用已弃用的
``real_db``，不 patch ``sys.modules``。失败注入是**真实的**（DROP 掉
``agent_usage_log`` 表），不是 mock 被测对象造绿。
"""

import pytest
from fastapi.testclient import TestClient

from main import create_app

# 测试 app：空转 lifespan、不挂后台任务、不暴露 docs（与 test_explicit_layers 一致）
_BASELINE = dict(
    expose_docs=False,
    desktop_enabled=False,
    start_background_tasks=False,
)

_PASSWORD = "pw123456"


@pytest.fixture(autouse=True)
def _reset_limiters():
    from services import rate_limiter as rl

    for limiter in (rl.login_limiter, rl.login_ip_limiter, rl.register_limiter):
        limiter.clear()
    yield


def _make_app(runtime):
    return create_app(mode="normal", runtime=runtime, **_BASELINE)


def _seed_admin(session_factory):
    from models.database import User
    from utils.auth import hash_password

    db = session_factory()
    try:
        user = User(
            username="admin_truth",
            password_hash=hash_password(_PASSWORD),
            salt=None,
            is_admin=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id
    finally:
        db.close()


def _login(client: TestClient) -> None:
    resp = client.post(
        "/api/user/login", json={"username": "admin_truth", "password": _PASSWORD}
    )
    assert resp.status_code == 200, resp.text


# ======================================================================
# 1. /admin/stats —— 失败不再返回 0；llm_status 拆成两件事
# ======================================================================

class TestAdminStatsTruth:
    def test_counts_are_real_ints_and_llm_status_is_split(self, isolated_runtime, app_db):
        _seed_admin(app_db)
        app = _make_app(isolated_runtime)
        client = TestClient(app)
        _login(client)

        resp = client.get("/admin/stats")
        assert resp.status_code == 200, resp.text
        data = resp.json()

        # 正常的库里：计数是真实整数，且没有任何错误登记
        for field in ("user_count", "agent_count", "chat_count", "session_count"):
            assert isinstance(data[field], int), (field, data[field])
        assert data["user_count"] == 1
        assert data["count_errors"] == {}

        # llm_status 不再是「key 非空 ⇒ ok」的字符串
        assert isinstance(data["llm_status"], dict)
        assert data["llm_status"], "provider 列表不应为空"
        for provider_id, st in data["llm_status"].items():
            assert isinstance(st, dict), (provider_id, st)
            assert isinstance(st["key_configured"], bool)
            # 统计接口**不做**网络探活 ⇒ probe_ok 必须是 None（未探测），不能假装成功
            assert st["probe_ok"] is None, (provider_id, st)
            assert st["probe_state"] == "not_probed"
            assert st["probe_endpoint"].endswith("/" + provider_id)

    def test_count_failure_returns_none_with_error_not_zero(self, isolated_runtime, app_db):
        """真实注入：删掉 agent_usage_log 表（旧库没建过这张表就是这样）。"""
        _seed_admin(app_db)
        runtime = isolated_runtime
        with runtime.db.engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE agent_usage_log")

        app = _make_app(runtime)
        client = TestClient(app)
        _login(client)

        resp = client.get("/admin/stats")
        assert resp.status_code == 200, resp.text
        data = resp.json()

        # 查不到 ≠ 0 次调用
        assert data["model_calls_today"] is None
        assert data["model_calls_total"] is None
        assert "model_calls_today" in data["count_errors"]
        assert "model_calls_total" in data["count_errors"]

        # 其它指标不受连坐：用户数是真实的
        assert data["user_count"] == 1
        assert "user_count" not in data["count_errors"]


# ======================================================================
# 2. 搜索代理 —— 空结果 / 失败不得伪造成一条结果
# ======================================================================

class TestSearchTruth:
    def _client_with_user(self, runtime, session_factory):
        _seed_admin(session_factory)
        app = _make_app(runtime)
        client = TestClient(app)
        _login(client)
        return client

    def _patch_search(self, monkeypatch, behaviour):
        from services.search_service import SearchService

        async def _fake(self, query, on_progress=None):  # noqa: ANN001
            if isinstance(behaviour, Exception):
                raise behaviour
            return behaviour

        monkeypatch.setattr(SearchService, "search_qwen", _fake)
        return SearchService

    def test_success_returns_single_summary_result(self, isolated_runtime, app_db, monkeypatch):
        client = self._client_with_user(isolated_runtime, app_db)
        self._patch_search(monkeypatch, "🔍 搜索「x」(Qwen)\n\n核心事实：A 与 B 一致。")

        resp = client.get("/api/agent/deadbeef/search", params={"q": "x"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["count"] == 1
        assert len(data["results"]) == 1
        assert "核心事实" in data["results"][0]["snippet"]

    def test_empty_result_is_empty_not_fabricated(self, isolated_runtime, app_db, monkeypatch):
        client = self._client_with_user(isolated_runtime, app_db)
        self._patch_search(monkeypatch, "(搜索结果为空)")

        resp = client.get("/api/agent/deadbeef/search", params={"q": "no-such-thing"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["results"] == [], "空结果不得伪造一条『搜索结果』"
        assert data["count"] == 0
        assert data["code"] == "search_empty"
        assert "no-such-thing" not in str(data["results"])

    def test_provider_error_is_failure_not_a_result(self, isolated_runtime, app_db, monkeypatch):
        client = self._client_with_user(isolated_runtime, app_db)
        self._patch_search(monkeypatch, "Error: Qwen联网搜索失败: timeout")

        resp = client.get("/api/agent/deadbeef/search", params={"q": "x"})
        assert resp.status_code == 502, resp.text
        data = resp.json()
        assert data["ok"] is False
        assert data["code"] == "search_failed"
        assert data["results"] == []
        assert data["retryable"] is True
        # 旧实现会返回 200 + {"title":"搜索出错"} —— 那正是「失败伪装成功」
        assert "搜索结果" not in str(data["results"])

    def test_exception_is_failure_not_a_result(self, isolated_runtime, app_db, monkeypatch):
        client = self._client_with_user(isolated_runtime, app_db)
        self._patch_search(monkeypatch, RuntimeError("boom"))

        resp = client.get("/api/agent/deadbeef/search", params={"q": "x"})
        assert resp.status_code == 502, resp.text
        data = resp.json()
        assert data["ok"] is False
        assert data["results"] == []


# ======================================================================
# 3. /api/console/status —— 占位符 "--" 不再是「值」
# ======================================================================

def test_console_status_storage_is_null_not_placeholder(isolated_runtime, app_db):
    _seed_admin(app_db)
    app = _make_app(isolated_runtime)
    client = TestClient(app)
    _login(client)

    resp = client.get("/api/console/status")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["storage"] is None
    assert data["storage"] != "--"
    assert isinstance(data["conversations"], int)
