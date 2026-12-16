"""法律页面（Part 2A）—— /legal/terms、/legal/privacy 路由与渲染测试。"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
from config import settings


@pytest.fixture
def page(isolated_runtime):
    app = main.create_app(
        mode="normal",
        expose_docs=False,
        desktop_enabled=False,
        start_background_tasks=False,
        runtime=isolated_runtime,
    )
    return SimpleNamespace(client=TestClient(app))


@pytest.fixture(autouse=True)
def _legal_settings(monkeypatch):
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
    monkeypatch.setattr(settings, "OPERATOR_NAME", "测试运营方")
    monkeypatch.setattr(settings, "OPERATOR_CONTACT_EMAIL", "ops@example.com")
    yield


def test_terms_404_when_flag_off(page, monkeypatch):
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)
    resp = page.client.get("/legal/terms")
    assert resp.status_code == 404, resp.text


def test_privacy_404_when_flag_off(page, monkeypatch):
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)
    resp = page.client.get("/legal/privacy")
    assert resp.status_code == 404, resp.text


def test_terms_renders_operator_and_email(page):
    resp = page.client.get("/legal/terms")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "用户协议" in html
    assert "测试运营方" in html
    assert "ops@example.com" in html
    assert "{{ operator_name }}" not in html
    assert "{{ contact_email }}" not in html


def test_privacy_renders_operator_and_email(page):
    resp = page.client.get("/legal/privacy")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert "隐私政策" in html
    assert "测试运营方" in html
    assert "ops@example.com" in html
    assert "{{ operator_name }}" not in html
    assert "{{ contact_email }}" not in html


def test_empty_contact_email_renders_unconfigured(page, monkeypatch):
    monkeypatch.setattr(settings, "OPERATOR_CONTACT_EMAIL", "")
    resp = page.client.get("/legal/terms")
    assert resp.status_code == 200, resp.text
    assert "未配置" in resp.text


def test_raw_html_in_operator_name_is_escaped(page, monkeypatch):
    monkeypatch.setattr(settings, "OPERATOR_NAME", "<script>alert(1)</script>")
    resp = page.client.get("/legal/terms")
    assert resp.status_code == 200, resp.text
    assert "<script>alert(1)</script>" not in resp.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in resp.text
