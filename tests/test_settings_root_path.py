"""C-1 回归：``/agent/<hash>/settings`` 在根路径下必须 200 并渲染配置控件。

真实浏览器 E2E（2026-12-06）：
    ``GET /agent/<hash>/settings`` → **200 空 body**（``html_len=39``、控件 0）。

两处结构性根因（本文件各锁一条）：

1. ``routers/feclaw_domain.py::agent_settings`` 末尾直接
   ``return _redirect_to_subdomain(...)``；没有 ``FECLAW_PUBLIC_URL`` 时该函数返回
   ``None``，FastAPI 于是给出 200 空响应。``agent_chat`` / ``agent_files`` 都有
   ``if sub: return sub`` 的回退分支，settings 漏了。
2. ``templates/agent_settings_main.html`` 里
   ``agentHash = Auth.parseAgentHash(location.host)`` 只认 Host；根路径
   ``/agent/<hash>/settings`` 下 host 不含 hash ⇒ 页面即使渲染也拿不到 agentHash，
   后续 ``/api/ui/settings/agent?agent_hash=null`` 取不到数据。

本文件锁定：

* 根路径 200，且服务端渲染出的 HTML 含配置控件（不是空壳 / ``None``）；
* 渲染结果里带有 ``location.pathname`` 的 ``/agent/<hash>/...`` 回退；
* 配置了 ``FECLAW_PUBLIC_URL`` 时，子域 Host 仍 302 到
  ``https://<hash>.<domain>/settings``（既有行为不变）。

浏览器真实渲染仍未验证：这里只做服务端渲染 + 静态模板断言，不证明 JS 在
浏览器里的执行结果（留 UNVERIFIED）。
"""

from __future__ import annotations

import os

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

import routers.feclaw_domain as feclaw_domain
from config import settings

pytestmark = pytest.mark.unit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT_HASH = "abcd"
USER_ID = "31"


def _client(monkeypatch) -> TestClient:
    """只挂 settings 页面路由的最小 app；认证 / 归属 / 配置态用替身。"""

    async def _fake_user(_request):
        return USER_ID

    monkeypatch.setattr(feclaw_domain, "get_user_for_page", _fake_user)
    monkeypatch.setattr(
        feclaw_domain,
        "_verify_agent_ownership",
        lambda agent_hash, user_id: agent_hash == AGENT_HASH and user_id == USER_ID,
    )
    monkeypatch.setattr(
        feclaw_domain,
        "_check_agent_configured",
        lambda agent_hash: agent_hash == AGENT_HASH,
    )

    api = FastAPI()
    api.add_api_route(
        "/agent/{agent_hash}/settings",
        feclaw_domain.agent_settings,
        methods=["GET"],
        response_class=HTMLResponse,
    )
    return TestClient(api)


class TestRootPathSettings:
    def test_root_path_renders_config_controls(self, monkeypatch):
        """无 FECLAW_PUBLIC_URL：根路径必须渲染设置页，而不是 200 空 body。"""
        monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")
        resp = _client(monkeypatch).get(
            f"/agent/{AGENT_HASH}/settings", follow_redirects=False
        )

        assert resp.status_code == 200
        body = resp.text
        # 空响应（None / 空串）在真实浏览器里就是白屏：先钉死“有实质内容”。
        assert len(body) > 1000, f"settings 页面疑似空 body: {body!r}"
        assert 'id="web_streaming"' in body
        assert 'id="web_show_tool_calls"' in body
        assert 'id="web_deep_thinking"' in body
        assert 'id="wechat_deep_thinking"' in body
        assert 'id="sr_enabled"' in body
        # 根路径下 host 没有 hash，页面必须自带 pathname 回退。
        assert "location.pathname" in body

    def test_subdomain_host_still_redirects_when_public_url_configured(self, monkeypatch):
        """配了 FECLAW_PUBLIC_URL：子域 Host 行为保持不变（302 到子域 URL）。"""
        monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "feclaw.test")
        resp = _client(monkeypatch).get(
            f"/agent/{AGENT_HASH}/settings",
            headers={"host": f"{AGENT_HASH}.feclaw.test"},
            follow_redirects=False,
        )

        assert resp.status_code == 302
        assert resp.headers["location"] == f"https://{AGENT_HASH}.feclaw.test/settings"


class TestTemplatePathFallback:
    """模板必须把「Host 解析」与「pathname 回退」接起来（4–8 位 hex 同口径）。"""

    @staticmethod
    def _template_text() -> str:
        path = os.path.join(ROOT, "templates", "agent_settings_main.html")
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_agent_hash_falls_back_to_pathname(self):
        text = self._template_text()
        assert "Auth.parseAgentHash(host)" in text, "Host 解析口径被改掉了"
        assert "window.location.pathname" in text, "缺少根路径 /agent/<hash>/... 回退"
        assert r"/^\/agent\/([a-f0-9]{4,8})(?:\/|$)/i" in text, (
            "pathname 回退正则必须与 Host 解析同口径（4–8 位 hex）"
        )
