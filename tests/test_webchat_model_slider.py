"""WebChat 模型/思考强度滑块（agent 级 Web 设置）回归测试。

覆盖：
1. 模型目录 / 滑轨档位 / 出境同意状态
2. GET/PUT /api/chat/web-settings（归属、CSRF、consent 强制、落库与回读）
3. ChatRequest 新字段校验 / 幂等指纹 / runner 参数透传
4. AgentExecutor 优先级（显式 effort 不被 deep_thinking 覆盖、模型配置生效、
   非 web 渠道不受影响）
5. llm_service DeepSeek / CPA / OpenRouter reasoning payload
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import models.database as database
import routers.feclaw_chat as feclaw_chat
import services.agent_executor as agent_executor_module
from config import settings
from models.database import (
    AgentConfig,
    AgentProfile,
    Base,
    User,
    load_all_models,
)
from services.agent_executor import AgentExecutor
from services.execution_policy import ExecutionContext
from services.tools.base import AgentToolsServiceBase


USER_ID = 31
OTHER_USER_ID = 32
AGENT_HASH = "ab12"
OTHER_HASH = "cd34"
CSRF_TOKEN = "slider-csrf-token"


# ────────────────────────────────────────────────────────────────────
# 临时 SQLite + 最小 App
# ────────────────────────────────────────────────────────────────────

def _make_sessionmaker():
    load_all_models()
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        bind=engine,
        tables=[User.__table__, AgentProfile.__table__, AgentConfig.__table__],
    )
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        db.add(User(
            id=USER_ID,
            username="slider-owner",
            password_hash="$2b$fake-hash",
            is_admin=False,
            created_at=datetime(2026, 1, 1, 8, 0, 0),
        ))
        db.add(User(
            id=OTHER_USER_ID,
            username="slider-other",
            password_hash="$2b$fake-hash",
            is_admin=False,
            created_at=datetime(2026, 1, 1, 8, 0, 0),
        ))
        db.add(AgentProfile(
            id=1,
            user_id=USER_ID,
            hash=AGENT_HASH,
            totp_secret="JBSWY3DPEHPK3PXP",
            name="Slider Agent",
            status="initialized",
            sr_enabled=False,
            created_at=datetime(2026, 1, 2, 9, 0, 0),
        ))
        db.add(AgentProfile(
            id=2,
            user_id=OTHER_USER_ID,
            hash=OTHER_HASH,
            totp_secret="JBSWY3DPEHPK3PXP",
            name="Other Agent",
            status="initialized",
            sr_enabled=False,
            created_at=datetime(2026, 1, 2, 9, 0, 0),
        ))
        db.commit()
    finally:
        db.close()
    return engine, Session


def _patch_sessions(monkeypatch, Session) -> None:
    monkeypatch.setattr(database, "SessionLocal", Session)


def _client(Session) -> TestClient:
    api = FastAPI()
    api.include_router(feclaw_chat.router)

    def _get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    api.dependency_overrides[database.get_db] = _get_db
    api.dependency_overrides[feclaw_chat.get_agent_scoped_user_id] = lambda: USER_ID
    return TestClient(api)


def _browser(client: TestClient, *, csrf_token=CSRF_TOKEN) -> TestClient:
    client.cookies.set("feclaw_jwt", "synthetic-session")
    if csrf_token is not None:
        client.cookies.set("feclaw_csrf", csrf_token)
    return client


def _csrf_headers() -> dict:
    return {"X-CSRF-Token": CSRF_TOKEN}


def _put_headers() -> dict:
    return {"X-CSRF-Token": CSRF_TOKEN, "Content-Type": "application/json"}


def _seed_agent_config(Session, key: str, value: str, *,
                       agent_hash: str = AGENT_HASH, channel=None) -> None:
    db = Session()
    try:
        db.add(AgentConfig(
            key=key,
            value=value,
            agent_hash=agent_hash,
            channel=channel,
            updated_at=datetime(2026, 3, 1, 10, 0, 0),
        ))
        db.commit()
    finally:
        db.close()


def _seed_config_json(Session, obj: dict, *, agent_hash: str = AGENT_HASH) -> None:
    _seed_agent_config(
        Session,
        f"agents/{agent_hash}/config",
        json.dumps(obj, ensure_ascii=False),
        agent_hash=agent_hash,
    )


def _config_rows(Session):
    db = Session()
    try:
        return {
            (row.key, row.agent_hash): row.value
            for row in db.query(AgentConfig).all()
        }
    finally:
        db.close()


def _set_consent(Session, value, *, user_id: int = USER_ID) -> None:
    db = Session()
    try:
        user = db.query(User).filter(User.id == user_id).first()
        user.cross_border_consent = value
        if value is not None:
            user.cross_border_consent_version = "test"
            user.cross_border_consent_at = datetime(2026, 3, 1, 10, 0, 0)
        db.commit()
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _env_defaults(monkeypatch):
    monkeypatch.setattr(settings, "CSRF_ENABLED", True)
    monkeypatch.setattr(settings, "CSRF_REQUIRE_ORIGIN", False)
    monkeypatch.setattr(settings, "FECLAW_PUBLIC_URL", "")
    monkeypatch.setattr(settings, "MAIN_TEXT_MODEL", "deepseek-flash")
    monkeypatch.setattr(settings, "AGENT_LLM_REASONING_EFFORT", "off")
    monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)


# ────────────────────────────────────────────────────────────────────
# 1. 模型目录 / 滑轨档位
# ────────────────────────────────────────────────────────────────────

class TestSliderStopsAndCatalog:
    def test_slider_stops_with_consent(self):
        from services.web_model_settings import slider_stops

        stops = slider_stops(True)
        assert [(s["model"], s["effort"]) for s in stops] == [
            ("qwen/qwen4-35b-a3b", "off"),
            ("gpt-6-luna", "low"),
            ("deepseek-flash", "high"),
        ]
        assert stops[0]["model_label"] == "Qwen4-35b-a3b"
        assert stops[0]["effort_label"] == "无深度思考"
        assert stops[1]["model_label"] == "GPT 6 Luna"
        assert stops[2]["model_label"] == "DeepSeek V4.1 Flash"

    @pytest.mark.parametrize("consent", [False, None, 0, "unset"])
    def test_slider_stops_without_consent(self, consent):
        from services.web_model_settings import slider_stops

        stops = slider_stops(consent)
        assert [(s["model"], s["effort"]) for s in stops] == [
            ("deepseek-flash", "low"),
            ("deepseek-flash", "high"),
        ]
        assert [s["effort_label"] for s in stops] == ["low", "high"]

    def test_model_catalog_efforts_and_overseas(self):
        from services.web_model_settings import list_chat_models

        models = {m["id"]: m for m in list_chat_models()}

        # WebChat 选择器只开放产品白名单模型
        assert list(models) == [
            "qwen/qwen4-35b-a3b",
            "gpt-6-luna",
            "deepseek-flash",
        ]
        assert "gpt-5.6-terra" not in models

        # 非聊天 / 别名模型不在目录中
        for hidden in (
            "text-embedding-v4", "embedding-3", "qwen3-rerank",
            "fun-asr", "fun-asr-flash", "qwen3.5-ocr",
            "deepseek-v4-flash", "doubao-seed-2.0-lite",
            "doubao-seedream-5-0-260128",
        ):
            assert hidden not in models

        assert models["gpt-6-luna"]["overseas"] is True
        assert models["gpt-6-luna"]["efforts"] == ["low", "high", "max"]
        assert models["gpt-6-luna"]["default_effort"] == "low"
        # qwen4 支持 thinking，但默认关闭（滑块只给关闭档）
        assert models["qwen/qwen4-35b-a3b"]["overseas"] is True
        assert models["qwen/qwen4-35b-a3b"]["efforts"] == ["off", "low", "high", "max"]
        assert models["qwen/qwen4-35b-a3b"]["default_effort"] == "off"
        # 国内支持 thinking 模型
        assert models["deepseek-flash"]["overseas"] is False
        assert models["deepseek-flash"]["efforts"] == ["low", "high", "max"]

    def test_registry_capabilities(self):
        from services.model_registry import resolve

        assert resolve("gpt-5.6-terra")["supports_thinking"] is True
        assert resolve("gpt-6-luna")["supports_thinking"] is True
        assert resolve("qwen/qwen4-35b-a3b")["supports_thinking"] is True

    def test_default_effort_by_model(self):
        from services.web_model_settings import (
            DEFAULT_EFFORT_BY_MODEL,
            default_effort_for,
        )

        assert DEFAULT_EFFORT_BY_MODEL == {
            "qwen/qwen4-35b-a3b": "off",
            "gpt-6-luna": "low",
        }
        assert default_effort_for("gpt-6-luna") == "low"
        assert default_effort_for("deepseek-flash") == "high"
        assert default_effort_for("qwen/qwen4-35b-a3b") == "off"

    def test_resolve_default_effort_uses_new_table(self, monkeypatch):
        from services.web_model_settings import resolve_effective_settings

        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
        _set_consent(Session, True)
        _seed_config_json(Session, {"llm_model": "gpt-6-luna"})
        db = Session()
        try:
            resolved = resolve_effective_settings(
                db, AGENT_HASH, consent=True,
            )
        finally:
            db.close()
            engine.dispose()
        assert resolved == ("gpt-6-luna", "low")


# ────────────────────────────────────────────────────────────────────
# 2. GET / PUT /api/chat/web-settings
# ────────────────────────────────────────────────────────────────────

class TestWebSettingsApi:
    def test_get_default_unset_consent(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _browser(_client(Session))
            resp = client.get(f"/api/chat/web-settings?agent_hash={AGENT_HASH}")
            assert resp.status_code == 200, resp.text
            data = resp.json()
        finally:
            engine.dispose()

        assert data["ok"] is True
        assert data["agent_hash"] == AGENT_HASH
        assert data["cross_border_consent"] == "unset"
        assert data["can_cross_border"] is False
        assert data["model"] == "deepseek-flash"
        assert len(data["stops"]) == 2
        assert data["stops"][0]["model"] == "deepseek-flash"
        assert data["stops"][0]["effort"] == "low"
        assert data["matched_stop"] == 1  # default effort -> high（thinking 模型默认）
        assert any(m["id"] == "deepseek-flash" for m in data["models"])

    def test_get_consent_accepted_slider_has_three_stops(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
        _set_consent(Session, True)
        try:
            client = _browser(_client(Session))
            resp = client.get(f"/api/chat/web-settings?agent_hash={AGENT_HASH}")
            assert resp.status_code == 200, resp.text
            data = resp.json()
        finally:
            engine.dispose()

        assert data["cross_border_consent"] == "accepted"
        assert data["can_cross_border"] is True
        assert len(data["stops"]) == 3
        assert [s["model"] for s in data["stops"]] == [
            "qwen/qwen4-35b-a3b", "gpt-6-luna", "deepseek-flash",
        ]

    def test_legal_onboarding_disabled_treats_as_unset(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", False)
        _set_consent(Session, True)  # 即便库里是 accepted，开关关闭时保守按 unset
        try:
            client = _browser(_client(Session))
            resp = client.get(f"/api/chat/web-settings?agent_hash={AGENT_HASH}")
            assert resp.status_code == 200, resp.text
            data = resp.json()
        finally:
            engine.dispose()
        assert data["cross_border_consent"] == "unset"
        assert data["can_cross_border"] is False
        assert len(data["stops"]) == 2

    def test_put_saves_and_reloads(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_config_json(Session, {"llm_model": "deepseek-flash", "keep_me": 1})
        try:
            client = _browser(_client(Session))
            resp = client.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": AGENT_HASH,
                    "model": "deepseek-flash",
                    "reasoning_effort": "low",
                },
                headers=_put_headers(),
            )
            assert resp.status_code == 200, resp.text
            saved = resp.json()
            rows = _config_rows(Session)

            # 刷新后读回
            got = client.get(f"/api/chat/web-settings?agent_hash={AGENT_HASH}")
            assert got.status_code == 200
            reloaded = got.json()
        finally:
            engine.dispose()

        assert saved["model"] == "deepseek-flash"
        assert saved["reasoning_effort"] == "low"
        assert saved["matched_stop"] == 0
        assert reloaded["model"] == "deepseek-flash"
        assert reloaded["reasoning_effort"] == "low"
        assert reloaded["matched_stop"] == 0

        cfg = json.loads(rows[(f"agents/{AGENT_HASH}/config", AGENT_HASH)])
        assert cfg["llm_model"] == "deepseek-flash"
        assert cfg["keep_me"] == 1
        assert rows[("channels/web/reasoning_effort", AGENT_HASH)] == "low"
        # effort != "off" → 旧 deep_thinking 兼容键为 true
        assert rows[("channels/web/deep_thinking", AGENT_HASH)] == "true"

        # 无 thinking 模型 off：deep_thinking 同步 false
        engine2, Session2 = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session2)
        try:
            client2 = _browser(_client(Session2))
            resp2 = client2.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": AGENT_HASH,
                    "model": "glm-4.7",
                    "reasoning_effort": "off",
                },
                headers=_put_headers(),
            )
            assert resp2.status_code == 200, resp2.text
            rows2 = _config_rows(Session2)
        finally:
            engine2.dispose()
        assert rows2[("channels/web/reasoning_effort", AGENT_HASH)] == "off"
        assert rows2[("channels/web/deep_thinking", AGENT_HASH)] == "false"

    def test_put_creates_config_row_when_missing(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _browser(_client(Session))
            resp = client.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": AGENT_HASH,
                    "model": "deepseek-flash",
                    "reasoning_effort": "max",
                },
                headers=_put_headers(),
            )
            assert resp.status_code == 200, resp.text
            rows = _config_rows(Session)
        finally:
            engine.dispose()
        cfg = json.loads(rows[(f"agents/{AGENT_HASH}/config", AGENT_HASH)])
        assert cfg["llm_model"] == "deepseek-flash"

    def test_other_users_agent_is_forbidden(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _browser(_client(Session))
            get_resp = client.get(f"/api/chat/web-settings?agent_hash={OTHER_HASH}")
            put_resp = client.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": OTHER_HASH,
                    "model": "deepseek-flash",
                    "reasoning_effort": "low",
                },
                headers=_put_headers(),
            )
            missing = client.get("/api/chat/web-settings?agent_hash=ffff")
        finally:
            engine.dispose()
        assert get_resp.status_code == 403
        assert put_resp.status_code == 403
        assert missing.status_code == 404

    def test_put_overseas_without_consent_is_rejected(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _browser(_client(Session))
            resp = client.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": AGENT_HASH,
                    "model": "gpt-6-luna",
                    "reasoning_effort": "max",
                },
                headers=_put_headers(),
            )
            rows = _config_rows(Session)
        finally:
            engine.dispose()
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"]["error_code"] == "cross_border_consent_required"
        assert rows == {}

    def test_put_overseas_with_consent_succeeds(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
        _set_consent(Session, True)
        try:
            client = _browser(_client(Session))
            resp = client.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": AGENT_HASH,
                    "model": "gpt-6-luna",
                    "reasoning_effort": "max",
                },
                headers=_put_headers(),
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
        finally:
            engine.dispose()
        assert data["model"] == "gpt-6-luna"
        assert data["reasoning_effort"] == "max"
        # luna 默认档位已改为 high（max 不再是滑轨档位）
        assert data["matched_stop"] is None
        assert data["can_cross_border"] is True

    def test_put_rejects_invalid_model_and_unsupported_effort(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _browser(_client(Session))
            bad_model = client.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": AGENT_HASH,
                    "model": "not-a-model",
                    "reasoning_effort": "low",
                },
                headers=_put_headers(),
            )
            bad_effort = client.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": AGENT_HASH,
                    "model": "deepseek-flash",
                    "reasoning_effort": "off",
                },
                headers=_put_headers(),
            )
            bad_qwen_effort = client.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": AGENT_HASH,
                    "model": "glm-4.7",
                    "reasoning_effort": "high",
                },
                headers=_put_headers(),
            )
            bad_enum = client.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": AGENT_HASH,
                    "model": "deepseek-flash",
                    "reasoning_effort": "ultra",
                },
                headers=_put_headers(),
            )
        finally:
            engine.dispose()
        assert bad_model.status_code == 422
        assert bad_effort.status_code == 422
        assert bad_qwen_effort.status_code == 422
        assert bad_enum.status_code == 422

    def test_put_requires_csrf_token(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            client = _browser(_client(Session), csrf_token=None)
            resp = client.put(
                "/api/chat/web-settings",
                json={
                    "agent_hash": AGENT_HASH,
                    "model": "deepseek-flash",
                    "reasoning_effort": "low",
                },
                headers={"Content-Type": "application/json"},
            )
            rows = _config_rows(Session)
        finally:
            engine.dispose()
        assert resp.status_code == 403
        assert resp.json()["detail"]["status"] == "csrf_failed"
        assert rows == {}

    def test_legacy_deep_thinking_true_maps_to_high(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_agent_config(
            Session, "channels/web/deep_thinking", "true",
            agent_hash=AGENT_HASH, channel="web",
        )
        try:
            client = _browser(_client(Session))
            data = client.get(
                f"/api/chat/web-settings?agent_hash={AGENT_HASH}"
            ).json()
        finally:
            engine.dispose()
        assert data["model"] == "deepseek-flash"
        assert data["reasoning_effort"] == "high"
        assert data["matched_stop"] == 1

    def test_legacy_overseas_config_without_consent_falls_back(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_config_json(Session, {"llm_model": "gpt-6-luna"})
        _seed_agent_config(
            Session, "channels/web/reasoning_effort", "max",
            agent_hash=AGENT_HASH, channel="web",
        )
        try:
            client = _browser(_client(Session))
            unconsented = client.get(
                f"/api/chat/web-settings?agent_hash={AGENT_HASH}"
            ).json()

            monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
            _set_consent(Session, True)
            consented = client.get(
                f"/api/chat/web-settings?agent_hash={AGENT_HASH}"
            ).json()
        finally:
            engine.dispose()
        assert unconsented["model"] == "deepseek-flash"
        assert unconsented["reasoning_effort"] == "low"
        assert unconsented["matched_stop"] == 0
        assert consented["model"] == "gpt-6-luna"
        assert consented["reasoning_effort"] == "max"

    def test_unknown_model_falls_back_to_main_model(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_config_json(Session, {"llm_model": "deepseek-chat"})
        try:
            client = _browser(_client(Session))
            data = client.get(
                f"/api/chat/web-settings?agent_hash={AGENT_HASH}"
            ).json()
        finally:
            engine.dispose()
        assert data["model"] == "deepseek-flash"

    def test_alias_is_resolved(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_config_json(Session, {"llm_model": "deepseek-v4-flash"})
        try:
            client = _browser(_client(Session))
            data = client.get(
                f"/api/chat/web-settings?agent_hash={AGENT_HASH}"
            ).json()
        finally:
            engine.dispose()
        assert data["model"] == "deepseek-flash"


# ────────────────────────────────────────────────────────────────────
# 3. ChatRequest / 指纹 / 运行时透传
# ────────────────────────────────────────────────────────────────────

class TestChatRequestAndRuntimePlumbing:
    def test_chat_request_new_fields_and_alias_resolution(self):
        req = feclaw_chat.ChatRequest(
            content="hi", channel="web", agent_hash=AGENT_HASH,
            model="deepseek-v4-flash", reasoning_effort="LOW",
        )
        assert req.model == "deepseek-flash"
        assert req.reasoning_effort == "low"

    def test_chat_request_rejects_bad_values(self):
        with pytest.raises(ValidationError):
            feclaw_chat.ChatRequest(
                content="hi", channel="web", agent_hash=AGENT_HASH,
                model="no-such-model",
            )
        with pytest.raises(ValidationError):
            feclaw_chat.ChatRequest(
                content="hi", channel="web", agent_hash=AGENT_HASH,
                reasoning_effort="ultra",
            )

    def test_fingerprint_includes_model_and_effort(self):
        def make(model=None, effort=None):
            return feclaw_chat.ChatRequest(
                content="hi", channel="web", agent_hash=AGENT_HASH,
                client_request_id="req-1",
                model=model, reasoning_effort=effort,
            )

        base = feclaw_chat.request_fingerprint_payload(make())
        assert feclaw_chat.request_fingerprint_payload(make("deepseek-flash", "low")) != base
        assert (
            feclaw_chat.request_fingerprint_payload(make("deepseek-flash", "low"))
            != feclaw_chat.request_fingerprint_payload(make("deepseek-flash", "high"))
        )
        assert feclaw_chat.request_fingerprint_payload(make())["model"] is None
        assert feclaw_chat.request_fingerprint_payload(make())["reasoning_effort"] is None

    def test_explicit_overseas_request_rejected_without_consent(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        db = Session()
        try:
            with pytest.raises(HTTPException) as exc:
                feclaw_chat._resolve_request_web_settings(
                    db,
                    user_id=USER_ID,
                    agent_hash=AGENT_HASH,
                    channel="web",
                    model="gpt-6-luna",
                    reasoning_effort="max",
                )
        finally:
            db.close()
            engine.dispose()
        assert exc.value.status_code == 400
        assert exc.value.detail["error_code"] == "cross_border_consent_required"

    def test_explicit_override_resolved_for_web(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        monkeypatch.setattr(settings, "LEGAL_ONBOARDING_ENABLED", True)
        _set_consent(Session, True)
        db = Session()
        try:
            model, effort = feclaw_chat._resolve_request_web_settings(
                db,
                user_id=USER_ID,
                agent_hash=AGENT_HASH,
                channel="web",
                model="gpt-6-luna",
                reasoning_effort="max",
            )
        finally:
            db.close()
            engine.dispose()
        assert (model, effort) == ("gpt-6-luna", "max")

    def test_non_web_without_explicit_returns_none(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        db = Session()
        try:
            result = feclaw_chat._resolve_request_web_settings(
                db,
                user_id=USER_ID,
                agent_hash=AGENT_HASH,
                channel="mobile",
                model=None,
                reasoning_effort=None,
            )
        finally:
            db.close()
            engine.dispose()
        assert result == (None, None)

    def test_runner_factory_passes_model_and_effort(self, monkeypatch):
        captured = {}

        class _FakeService:
            def __init__(self, db, user_id, agent_hash=None, channel="web", message_store=None):
                pass

            def chat_stream(self, content, **kwargs):
                captured.update(kwargs)
                captured["content"] = content

                async def _gen():
                    yield "event: done\ndata: {}\n\n"

                return _gen()

        dummy_db = SimpleNamespace(close=lambda: None)
        monkeypatch.setattr(database, "SessionLocal", lambda: dummy_db)
        monkeypatch.setattr(feclaw_chat, "WebChannelService", _FakeService)

        factory = feclaw_chat._build_runner_factory(
            user_id=USER_ID,
            agent_hash=AGENT_HASH,
            channel="web",
            content="hello",
            session_id="sess-1",
            image_url=None,
            file_path=None,
            file_name=None,
            message_store_flag=None,
            accepted={"run_id": "run-1"},
            model="gpt-6-luna",
            reasoning_effort="max",
        )

        async def _run():
            return [chunk async for chunk in factory()]

        chunks = asyncio.run(_run())
        assert chunks
        assert captured["model"] == "gpt-6-luna"
        assert captured["reasoning_effort"] == "max"

    def test_stream_route_rejects_overseas_without_consent_before_stream(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)

        class _FakeService:
            def __init__(self, db, user_id, channel="web", message_store=None, **kwargs):
                pass

            async def resolve_agent(self, query_agent_hash=None, body_agent_hash=None, channel=None):
                return SimpleNamespace(hash=AGENT_HASH, agent_mode="classic")

        monkeypatch.setattr(feclaw_chat, "WebChannelService", _FakeService)
        monkeypatch.setattr(feclaw_chat, "require_totp_scope", lambda *a, **kw: None)
        from services.point_service import PointService

        monkeypatch.setattr(PointService, "check_quota", staticmethod(lambda user_id: True))
        req = feclaw_chat.ChatRequest(
            content="hi", channel="web", agent_hash=AGENT_HASH,
            model="gpt-6-luna", reasoning_effort="max",
        )
        db = Session()
        try:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(feclaw_chat.chat_stream(
                    req,
                    SimpleNamespace(headers={}),
                    user_id=USER_ID,
                    _csrf=None,
                    db=db,
                    agent_hash=None,
                ))
        finally:
            db.close()
            engine.dispose()
        assert exc.value.status_code == 400
        assert exc.value.detail["error_code"] == "cross_border_consent_required"

    def test_reconnect_factory_receives_model_and_effort(self, monkeypatch):
        captured = {}

        def _fake_build(**kwargs):
            captured.update(kwargs)
            return lambda: None

        class _FakeSupervisor:
            def last_seq(self, run_id):
                return 0

            def start(self, run_id, factory=None, expected_version=1, ledger=None):
                return SimpleNamespace(started=False, version=1)

            def has_run(self, run_id):
                return False

        monkeypatch.setattr(feclaw_chat, "_build_runner_factory", _fake_build)
        monkeypatch.setattr(feclaw_chat, "_new_run_ledger", lambda run_id: None)

        class _FakeDb:
            def query(self, *a, **kw):
                raise RuntimeError("no snapshot in this test")

        req = feclaw_chat.ChatRequest(
            content="hello", channel="web", agent_hash=AGENT_HASH,
            client_request_id="req-reconnect",
            model="deepseek-flash", reasoning_effort="low",
        )
        feclaw_chat._runner_reconnect_response(
            accepted_run={
                "run_id": "run-1", "state": "queued", "session_id": "sess-1",
                "version": 1, "client_request_id": "req-reconnect",
            },
            supervisor=_FakeSupervisor(),
            db=_FakeDb(),
            user_id=USER_ID,
            target_hash=AGENT_HASH,
            request=req,
            message_store_flag=None,
            model="deepseek-flash",
            reasoning_effort="low",
        )
        assert captured["model"] == "deepseek-flash"
        assert captured["reasoning_effort"] == "low"


# ────────────────────────────────────────────────────────────────────
# 4. AgentExecutor 优先级
# ────────────────────────────────────────────────────────────────────

class _FakeVectorSearch:
    def __init__(self, **_kwargs):
        pass

    async def search_public_with_quality(self, *_args, **_kwargs):
        return []


def _executor(channel: str = "web", agent_hash: str = AGENT_HASH) -> AgentExecutor:
    tools = AgentToolsServiceBase.__new__(AgentToolsServiceBase)
    tools.agent_hash = agent_hash
    context = ExecutionContext(
        user_id=str(USER_ID),
        agent_hash=agent_hash,
        channel=channel,
    )
    return AgentExecutor(agent_hash, tools, execution_context=context)


async def _fake_stream(**kwargs):
    yield {"type": "token", "content": "hi"}
    yield {"type": "done", "content": "hi", "tool_calls": None}


def _drive_chat_with_tools(monkeypatch, executor, **call_kwargs):
    captured = {}

    async def _capture_stream(**kwargs):
        captured.update(kwargs)
        async for event in _fake_stream(**kwargs):
            yield event

    executor._agent_profile = SimpleNamespace(
        status="ready", sr_enabled=False, name="A", description="",
    )
    executor._refresh_agent_profile = lambda: None
    executor._skip_smart_router = True
    monkeypatch.setattr(executor, "_get_tool_definitions", lambda: [])
    monkeypatch.setattr(
        agent_executor_module.llm_service, "estimate_tokens", lambda messages: 10
    )
    monkeypatch.setattr(
        agent_executor_module.llm_service, "chat_with_tools_stream", _capture_stream
    )
    monkeypatch.setattr(
        "services.vector_search_service.VectorSearchService", _FakeVectorSearch
    )

    async def _run():
        steps = []
        async for step in executor.chat_with_tools(
            [{"role": "user", "content": "hello"}], **call_kwargs
        ):
            steps.append(step)
        return steps

    steps = asyncio.run(_run())
    assert steps
    assert "reasoning_effort" in captured
    return captured


class TestExecutorSettingsPriority:
    def test_explicit_effort_not_overridden_by_deep_thinking(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_agent_config(
            Session, "channels/web/deep_thinking", "true",
            agent_hash=AGENT_HASH, channel="web",
        )
        try:
            captured = _drive_chat_with_tools(
                monkeypatch, _executor("web"), reasoning_effort="max",
            )
        finally:
            engine.dispose()
        assert captured["reasoning_effort"] == "max"

    def test_agent_model_config_effective_on_web(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_config_json(Session, {"llm_model": "gpt-6-luna"})
        _seed_agent_config(
            Session, "channels/web/reasoning_effort", "max",
            agent_hash=AGENT_HASH, channel="web",
        )
        try:
            captured = _drive_chat_with_tools(monkeypatch, _executor("web"))
        finally:
            engine.dispose()
        assert captured["model"] == "gpt-6-luna"
        assert captured["provider"] == "cpa"
        assert captured["reasoning_effort"] == "max"

    def test_unknown_configured_model_falls_back(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_config_json(Session, {"llm_model": "deepseek-chat"})
        try:
            captured = _drive_chat_with_tools(monkeypatch, _executor("web"))
        finally:
            engine.dispose()
        assert captured["model"] == "deepseek-flash"

    def test_non_web_channel_not_affected_by_web_settings(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        _seed_config_json(Session, {"llm_model": "gpt-6-luna"})
        _seed_agent_config(
            Session, "channels/web/reasoning_effort", "max",
            agent_hash=AGENT_HASH, channel="web",
        )
        try:
            captured = _drive_chat_with_tools(monkeypatch, _executor("wechat"))
        finally:
            engine.dispose()
        assert captured["model"] == "deepseek-flash"
        assert captured["reasoning_effort"] == "off"

    def test_non_web_explicit_override_still_honored(self, monkeypatch):
        engine, Session = _make_sessionmaker()
        _patch_sessions(monkeypatch, Session)
        try:
            captured = _drive_chat_with_tools(
                monkeypatch, _executor("wechat"),
                model="deepseek-flash", reasoning_effort="low",
            )
        finally:
            engine.dispose()
        assert captured["model"] == "deepseek-flash"
        assert captured["reasoning_effort"] == "low"


# ────────────────────────────────────────────────────────────────────
# 5. llm_service reasoning payload
# ────────────────────────────────────────────────────────────────────

class _FakeStreamResp:
    status_code = 200
    is_closed = False

    def raise_for_status(self):
        pass

    async def aiter_bytes(self):
        yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        pass


class _CapturingClient:
    def __init__(self):
        self.payload = None

    def build_request(self, method, url, headers=None, json=None):
        self.payload = json
        return SimpleNamespace(method=method, url=url)

    async def send(self, request, stream=True):
        return _FakeStreamResp()


def _capture_llm_payload(monkeypatch, *, provider, model, reasoning_effort):
    import services.llm_service as llm_module
    from services.llm_service import LLMService

    service = LLMService()
    fake_client = _CapturingClient()
    monkeypatch.setattr(service, "_ensure_http_client",
                        lambda: _async_value(fake_client))
    monkeypatch.setattr(llm_module, "_resolve_provider",
                        lambda name: ("test-key", "https://api.test.com"))
    monkeypatch.setattr(service, "_spawn_stat", lambda *a, **k: None)
    monkeypatch.setattr(settings, "MAIN_TEXT_MODEL", model)

    async def _run():
        events = []
        async for event in service.chat_with_tools_stream(
            messages=[{"role": "user", "content": "hi"}],
            provider=provider,
            model=model,
            reasoning_effort=reasoning_effort,
        ):
            events.append(event)
        return events

    asyncio.run(_run())
    assert fake_client.payload is not None
    return fake_client.payload


async def _async_value(value):
    return value


class TestLlmReasoningPayload:
    def test_deepseek_low_enables_thinking_with_effort(self, monkeypatch):
        payload = _capture_llm_payload(
            monkeypatch, provider="deepseek", model="deepseek-flash",
            reasoning_effort="low",
        )
        assert payload["thinking"] == {"type": "enabled"}
        assert payload["reasoning_effort"] == "low"

    @pytest.mark.parametrize("effort", ["high", "max"])
    def test_deepseek_high_max_enable_thinking_with_effort(self, monkeypatch, effort):
        payload = _capture_llm_payload(
            monkeypatch, provider="deepseek", model="deepseek-flash",
            reasoning_effort=effort,
        )
        assert payload["thinking"] == {"type": "enabled"}
        assert payload["reasoning_effort"] == effort

    def test_deepseek_off_disables_thinking(self, monkeypatch):
        payload = _capture_llm_payload(
            monkeypatch, provider="deepseek", model="deepseek-flash",
            reasoning_effort="off",
        )
        assert payload["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in payload

    def test_cpa_passes_reasoning_effort(self, monkeypatch):
        payload = _capture_llm_payload(
            monkeypatch, provider="cpa", model="gpt-6-luna",
            reasoning_effort="max",
        )
        assert payload["reasoning_effort"] == "max"
        assert "thinking" not in payload

    def test_cpa_provider_registered_when_api_key_present(self, monkeypatch):
        from services.llm_service import CPAProvider, LLMService

        monkeypatch.setattr(settings, "CPA_API_KEY", "test-cpa-key")
        svc = LLMService()
        assert isinstance(svc.providers.get("cpa"), CPAProvider)
        assert svc.providers["cpa"].base_url == "http://127.0.0.1:6002/v1"

    def test_cpa_provider_not_registered_without_api_key(self, monkeypatch):
        from services.llm_service import LLMService

        monkeypatch.setattr(settings, "CPA_API_KEY", "")
        svc = LLMService()
        assert "cpa" not in svc.providers

    def test_openrouter_off_still_disabled(self, monkeypatch):
        payload = _capture_llm_payload(
            monkeypatch, provider="openrouter", model="qwen/qwen4-35b-a3b",
            reasoning_effort="off",
        )
        assert payload["reasoning"] == {"enabled": False}

    def test_openrouter_qwen_thinking_enabled(self, monkeypatch):
        payload = _capture_llm_payload(
            monkeypatch, provider="openrouter", model="qwen/qwen4-35b-a3b",
            reasoning_effort="high",
        )
        assert payload["reasoning"] == {"enabled": True}
        assert payload["reasoning_effort"] == "high"


# ────────────────────────────────────────────────────────────────────
# 6. 前端静态契约（零构建 / 滑块控件 / durable run payload）
# ────────────────────────────────────────────────────────────────────

class TestFrontendSliderContract:
    ROOT = __import__("os").path.dirname(__import__("os").path.dirname(__file__))

    def _template(self) -> str:
        import os
        with open(os.path.join(self.ROOT, "templates", "agent_chat.html"), encoding="utf-8") as fh:
            return fh.read()

    def test_template_has_slider_pill_card_and_advanced_panel(self):
        html = self._template()
        for needle in (
            'id="modelBar"', 'id="modelPill"', 'id="modelPillText"',
            'id="modelSliderCard"', 'id="modelSliderTrack"',
            'id="modelSliderThumb"', 'id="modelSliderDots"',
            'id="modelAdvancedBtn"', 'id="modelAdvancedOverlay"',
            'id="modelConsentBanner"', 'id="modelListDomestic"',
            'id="modelListOverseas"', 'id="modelEffortList"',
            'id="modelConsentLink"', 'href="/onboarding/cross-border"',
            "location.pathname+location.search", "encodeURIComponent",
            "/api/chat/web-settings",
            "initWebModelSettings",
            "_modelTurnFields",
        ):
            assert needle in html, needle
        # 滑轨视觉不用 emoji 装饰（仅胶囊文案保留 ⚡）
        assert html.count("⚡") == 1

    def test_durable_run_payload_carries_model_and_effort(self):
        import os
        import shutil
        import subprocess

        if not shutil.which("node"):
            pytest.skip("需要 node")
        script = r"""
const m = require(process.env.DURABLE_JS);
function assert(c, msg) { if (!c) { console.error(msg); process.exit(1); } }
const legacy = m.begin({agentHash: 'ab12', content: 'hi', transport: 'sse'}, 1700000000000);
const lp = m.buildRequestPayload(legacy, 'ab12');
assert(!('model' in lp) && !('reasoning_effort' in lp), 'legacy payload should stay 8 keys');
const t = m.begin({agentHash: 'ab12', content: 'hi', transport: 'sse', model: 'gpt-6-luna', reasoningEffort: 'max'}, 1700000000000);
const p = m.buildRequestPayload(t, 'ab12');
assert(p.model === 'gpt-6-luna', 'model');
assert(p.reasoning_effort === 'max', 'effort');
const store = {};
const storage = {getItem(k){return store[k] || null;}, setItem(k,v){store[k]=String(v);}, removeItem(k){delete store[k];}};
assert(m.save(t, storage) === true, 'save');
const loaded = m.load('ab12', storage);
const lp2 = m.buildRequestPayload(loaded, 'ab12');
assert(lp2.model === 'gpt-6-luna' && lp2.reasoning_effort === 'max', 'persisted fields');
console.log(JSON.stringify({ok: true}));
"""
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=self.ROOT,
            capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "DURABLE_JS": os.path.join(self.ROOT, "static", "js", "chat-durable-run.js")},
        )
        assert proc.returncode == 0, proc.stderr
        assert '"ok":true' in proc.stdout

    def test_thinking_block_uses_latest_line_preview_and_markdown(self):
        html = self._template()
        assert "function _tlLatestLinePreview(text, maxLen)" in html
        assert "tl-thinking-detail" in html
        assert "renderMarkdown(text)" in html
        start = html.index("function _tlThinkingHtml(b)")
        end = html.index("function _tlTextBlockHtml(b)", start)
        body = html[start:end]
        assert "_tlLatestLinePreview(text, 160)" in body
        assert "escapeHtml(_tlTruncatePreview(text, 160))" not in body
        assert "tl-detail tl-thinking-detail" in body
        assert "renderMarkdown(text)" in body
        assert "escapeHtml(text)" not in body

    def test_latest_line_preview_helper_node(self):
        import os
        import shutil
        import subprocess

        if not shutil.which("node"):
            pytest.skip("需要 node")
        html = self._template()
        start = html.index("function _tlLatestLinePreview(text, maxLen)")
        end = html.index("function _normalizeBlocks(raw)", start)
        fn_src = html[start:end]
        script = fn_src + r"""
function assert(c, msg) { if (!c) { console.error(msg); process.exit(1); } }
assert(_tlLatestLinePreview('第一行\n第二行\n') === '第二行', 'last non-empty line');
assert(_tlLatestLinePreview('第一行\r\n第二行\r\n\r\n  ') === '第二行', 'crlf + blanks');
assert(_tlLatestLinePreview('') === '', 'empty');
assert(_tlLatestLinePreview('\n \n') === '', 'only blanks');
assert(_tlLatestLinePreview('line  two  spaces') === 'line  two  spaces', 'keep spaces');
const long = 'x'.repeat(200);
assert(_tlLatestLinePreview(long) === 'x'.repeat(160) + '…', 'truncate 160');
assert(_tlLatestLinePreview(long, 10) === 'x'.repeat(10) + '…', 'custom maxLen');
assert(_tlLatestLinePreview('a\n' + 'x'.repeat(11), 10) === 'x'.repeat(10) + '…', 'latest line truncated');
assert(_tlLatestLinePreview('**我在显微镜下寻找计数网格**') === '我在显微镜下寻找计数网格', 'strip bold');
assert(_tlLatestLinePreview('- `code` 和 [链接](http://x)') === 'code 和 链接', 'strip markdown markers');
console.log(JSON.stringify({ok: true}));
"""
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=self.ROOT,
            capture_output=True, text=True, encoding="utf-8",
        )
        assert proc.returncode == 0, proc.stderr
        assert '"ok":true' in proc.stdout
