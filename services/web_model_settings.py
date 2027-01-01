"""WebChat 模型 / 思考强度设置（agent 级 Web 设置）。

集中放置：
- 可聊天模型目录（从 ``MODEL_REGISTRY`` 过滤非聊天模型 / 别名）
- 滑轨档位（按数据出境同意状态区分）
- 有效设置解析（配置默认值 + 请求级覆盖 + 强制数据出境同意）
- 设置读写（``agents/<hash>/config.llm_model`` + ``channels/web/reasoning_effort``
  + 兼容 ``channels/web/deep_thinking``）
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from config import settings
from services.model_registry import MODEL_REGISTRY

logger = logging.getLogger(__name__)

VALID_EFFORTS = ("off", "low", "high", "max")
THINKING_EFFORTS = ("low", "high", "max")
CROSS_BORDER_REQUIRED_CODE = "cross_border_consent_required"

OVERSEAS_PROVIDERS = frozenset({"openrouter", "cpa"})

# WebChat 模型选择器只开放产品选定的这几个模型（不等于 MODEL_REGISTRY 全量）
WEB_CHAT_MODEL_IDS = (
    "qwen/qwen4-35b-a3b",
    "gpt-6-luna",
    "deepseek-flash",
)
WEB_CHAT_MODEL_SET = frozenset(WEB_CHAT_MODEL_IDS)

EFFORT_LABELS = {
    "off": "无深度思考",
    "low": "low",
    "high": "high",
    "max": "max",
}

MODEL_LABELS = {
    "qwen/qwen4-35b-a3b": "Qwen4-35b-a3b",
    "gpt-6-luna": "GPT 6 Luna",
    "deepseek-flash": "DeepSeek V4.1 Flash",
}

# 非聊天模型（embedding / rerank / asr / tts 等）
_NON_CHAT_MODELS = {
    "text-embedding-v4",
    "embedding-3",
    "qwen3-rerank",
    "doubao-seedream-5-0-260128",
}
_NON_CHAT_PREFIXES = ("fun-asr", "cosyvoice", "minimax")


class WebModelSettingsError(ValueError):
    """设置解析 / 校验错误的基类。"""

    error_code = "invalid_web_model_settings"
    status_code = 400


class InvalidModelError(WebModelSettingsError):
    error_code = "invalid_model"
    status_code = 422


class InvalidEffortError(WebModelSettingsError):
    error_code = "invalid_reasoning_effort"
    status_code = 422


class CrossBorderConsentRequiredError(WebModelSettingsError):
    error_code = CROSS_BORDER_REQUIRED_CODE
    status_code = 400


def _is_chat_model_entry(model_id: str, info: Dict[str, Any]) -> bool:
    if not isinstance(info, dict):
        return False
    if info.get("_alias_of"):
        return False
    if info.get("is_ocr"):
        return False
    if info.get("supports_asr"):
        return False
    if info.get("rerank_url"):
        return False
    if model_id in _NON_CHAT_MODELS:
        return False
    if model_id.startswith(_NON_CHAT_PREFIXES):
        return False
    return True


def canonical_model(model_id: Any) -> Optional[str]:
    """把模型名归一为 registry 中的主键；不存在 / 非聊天模型返回 None。"""
    if not isinstance(model_id, str):
        return None
    name = model_id.strip()
    if not name:
        return None
    info = MODEL_REGISTRY.get(name)
    if not isinstance(info, dict):
        return None
    seen = set()
    while info.get("_alias_of") and name not in seen:
        seen.add(name)
        name = info["_alias_of"]
        info = MODEL_REGISTRY.get(name)
        if not isinstance(info, dict):
            return None
    if not _is_chat_model_entry(name, info):
        return None
    return name


def is_overseas_model(model_id: str) -> bool:
    name = canonical_model(model_id) or model_id
    info = MODEL_REGISTRY.get(name) or {}
    return info.get("provider") in OVERSEAS_PROVIDERS


def model_display_name(model_id: str) -> str:
    name = canonical_model(model_id) or model_id
    return MODEL_LABELS.get(name, name)


def model_efforts(model_id: str) -> List[str]:
    name = canonical_model(model_id) or model_id
    if name in MODEL_EFFORTS_OVERRIDE:
        return list(MODEL_EFFORTS_OVERRIDE[name])
    info = MODEL_REGISTRY.get(name) or {}
    if bool(info.get("supports_thinking")):
        return list(THINKING_EFFORTS)
    return ["off"]


DEFAULT_EFFORT_BY_MODEL = {
    "qwen/qwen4-35b-a3b": "off",
    "gpt-6-luna": "low",
}

# 个别模型需要比通用档位更多选择（qwen4 默认关，但允许高级设置开思考）
MODEL_EFFORTS_OVERRIDE = {
    "qwen/qwen4-35b-a3b": ("off", "low", "high", "max"),
}


def default_effort_for(model_id: str) -> str:
    name = canonical_model(model_id) or model_id
    info = MODEL_REGISTRY.get(name) or {}
    if not bool(info.get("supports_thinking")):
        return "off"
    return DEFAULT_EFFORT_BY_MODEL.get(name, "high")


def list_chat_models() -> List[Dict[str, Any]]:
    """返回 WebChat 模型选择器目录（仅产品白名单模型）。"""
    out: List[Dict[str, Any]] = []
    for model_id in WEB_CHAT_MODEL_IDS:
        info = MODEL_REGISTRY.get(model_id) or {}
        if not _is_chat_model_entry(model_id, info):
            continue
        provider = info.get("provider", "")
        out.append({
            "id": model_id,
            "label": MODEL_LABELS.get(model_id, model_id),
            "provider": provider,
            "overseas": provider in OVERSEAS_PROVIDERS,
            "efforts": model_efforts(model_id),
            "default_effort": default_effort_for(model_id),
        })
    return out


def format_overseas_model_names() -> str:
    """当前配置中需要出境的模型显示名（按 WEB_CHAT_MODEL_IDS 动态生成）。"""
    labels = [
        item["label"]
        for item in list_chat_models()
        if item.get("overseas")
    ]
    if not labels:
        return ""
    if len(labels) == 1:
        return labels[0]
    return "、".join(labels[:-1]) + " 和 " + labels[-1]


def slider_stops(consent: bool) -> List[Dict[str, str]]:
    """返回滑轨档位（consent 必须为 True 才开放海外模型）。"""
    if consent is True:
        raw = [
            ("qwen/qwen4-35b-a3b", "off"),
            ("gpt-6-luna", "low"),
            ("deepseek-flash", "high"),
        ]
    else:
        raw = [
            ("deepseek-flash", "low"),
            ("deepseek-flash", "high"),
        ]
    return [
        {
            "model": model,
            "effort": effort,
            "model_label": model_display_name(model),
            "effort_label": EFFORT_LABELS.get(effort, effort),
        }
        for model, effort in raw
    ]


def match_stop_index(stops: List[Dict[str, Any]], model: str, effort: str) -> Optional[int]:
    for idx, stop in enumerate(stops or []):
        if stop.get("model") == model and stop.get("effort") == effort:
            return idx
    return None


# ────────────────────────────────────────────────────────────────────
# 数据出境同意
# ────────────────────────────────────────────────────────────────────

def get_consent_state(db, user_id) -> Tuple[str, bool]:
    """返回 ``(state, can_cross_border)``。

    ``state`` ∈ {"unset","accepted","declined"}；
    ``LEGAL_ONBOARDING_ENABLED=False`` 时保守按 ``unset`` 处理（不开放海外模型）。
    """
    if not getattr(settings, "LEGAL_ONBOARDING_ENABLED", False):
        return "unset", False
    from models.database import User

    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return "unset", False
    try:
        user = db.query(User).filter(User.id == uid).first()
    except Exception:  # noqa: BLE001
        user = None
    if user is None or getattr(user, "cross_border_consent", None) is None:
        return "unset", False
    if bool(user.cross_border_consent):
        return "accepted", True
    return "declined", False


# ────────────────────────────────────────────────────────────────────
# 读取配置默认值
# ────────────────────────────────────────────────────────────────────

def _read_agent_config_json(db, agent_hash: str) -> Dict[str, Any]:
    from models.database import AgentConfig

    if db is None or not agent_hash:
        return {}
    try:
        row = db.query(AgentConfig).filter(
            AgentConfig.key == f"agents/{agent_hash}/config",
            AgentConfig.agent_hash == agent_hash,
        ).first()
    except Exception:  # noqa: BLE001
        return {}
    if row is None or not getattr(row, "value", None):
        return {}
    try:
        parsed = json.loads(row.value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def read_configured_model(db, agent_hash: str) -> str:
    """``agents/<hash>/config.llm_model``（归一别名）→ 不可用则 MAIN_TEXT_MODEL。"""
    raw = _read_agent_config_json(db, agent_hash).get("llm_model")
    canon = canonical_model(raw)
    if canon:
        return canon
    main = canonical_model(getattr(settings, "MAIN_TEXT_MODEL", None))
    return main or "deepseek-flash"


def configured_model_for_agent(agent_hash: str) -> str:
    """给运行时（AgentExecutor）用：自己开 SessionLocal，任何失败都兜底主模型。"""
    try:
        from models.database import SessionLocal

        db = SessionLocal()
        try:
            return read_configured_model(db, agent_hash)
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[web_model_settings] 读取 llm_model 失败 hash=%s: %s",
            agent_hash, exc,
        )
        main = canonical_model(getattr(settings, "MAIN_TEXT_MODEL", None))
        return main or "deepseek-flash"


def _read_channel_setting(db, agent_hash: str, key: str) -> Optional[str]:
    from models.database import AgentConfig

    if db is None or not agent_hash:
        return None
    try:
        row = db.query(AgentConfig).filter(
            AgentConfig.key == f"channels/web/{key}",
            AgentConfig.agent_hash == agent_hash,
        ).first()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    return row.value


def _parse_legacy_bool(raw: Any) -> Optional[bool]:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if text in ("true", "1", "yes"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return None


def read_configured_effort(db, agent_hash: str) -> str:
    raw = _read_channel_setting(db, agent_hash, "reasoning_effort")
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in VALID_EFFORTS:
            return text
    legacy = _parse_legacy_bool(_read_channel_setting(db, agent_hash, "deep_thinking"))
    if legacy is not None:
        return "high" if legacy else "off"
    default = str(getattr(settings, "AGENT_LLM_REASONING_EFFORT", "off") or "off")
    default = default.strip().lower()
    return default if default in VALID_EFFORTS else "off"


def read_configured_settings(db, agent_hash: str, consent: bool) -> Tuple[str, str]:
    """读取配置默认的 ``(model, effort)``，含出境回退与模型能力兜底。"""
    model = read_configured_model(db, agent_hash)
    effort = read_configured_effort(db, agent_hash)

    # 强制数据出境：未同意且配置为海外模型 → 回退 deepseek-flash + low
    if not consent and is_overseas_model(model):
        return "deepseek-flash", "low"

    if effort not in model_efforts(model):
        effort = default_effort_for(model)
    return model, effort


def resolve_effective_settings(
    db,
    agent_hash: str,
    *,
    consent: bool,
    model: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> Tuple[str, str]:
    """解析本次请求的最终 ``(model, effort)``。

    - 请求参数优先于配置（消息级覆盖，不落库）
    - 显式海外模型且未同意 → :class:`CrossBorderConsentRequiredError`
    - 非法模型 / 不支持该模型的强度 → 校验异常
    """
    config_model, config_effort = read_configured_settings(db, agent_hash, consent)

    explicit_model = None
    if model is not None:
        if not isinstance(model, str) or not model.strip():
            raise InvalidModelError("model 不能为空")
        explicit_model = model.strip()

    explicit_effort = None
    if reasoning_effort is not None:
        if not isinstance(reasoning_effort, str) or not reasoning_effort.strip():
            raise InvalidEffortError("reasoning_effort 不能为空")
        explicit_effort = reasoning_effort.strip().lower()

    if explicit_model is not None:
        canon = canonical_model(explicit_model)
        if canon is None:
            raise InvalidModelError(f"未知或不支持的模型: {explicit_model}")
        if not consent and is_overseas_model(canon):
            raise CrossBorderConsentRequiredError(
                "尚未同意数据出境，海外模型不可用"
            )
        final_model = canon
    else:
        final_model = config_model

    efforts = model_efforts(final_model)
    if explicit_effort is not None:
        if explicit_effort not in VALID_EFFORTS:
            raise InvalidEffortError(f"非法思考强度: {explicit_effort}")
        if explicit_effort not in efforts:
            raise InvalidEffortError(
                f"模型 {final_model} 不支持思考强度 {explicit_effort}"
            )
        final_effort = explicit_effort
    else:
        final_effort = (
            config_effort if config_effort in efforts else default_effort_for(final_model)
        )
    return final_model, final_effort


# ────────────────────────────────────────────────────────────────────
# 读写 API 载荷
# ────────────────────────────────────────────────────────────────────

def build_web_settings_payload(db, agent_hash: str, user_id) -> Dict[str, Any]:
    state, can_cross_border = get_consent_state(db, user_id)
    model, effort = resolve_effective_settings(
        db, agent_hash, consent=can_cross_border,
    )
    stops = slider_stops(can_cross_border)
    return {
        "ok": True,
        "agent_hash": agent_hash,
        "model": model,
        "reasoning_effort": effort,
        "cross_border_consent": state,
        "can_cross_border": can_cross_border,
        "stops": stops,
        "models": list_chat_models(),
        "matched_stop": match_stop_index(stops, model, effort),
    }


def save_web_settings(db, agent_hash: str, model: str, reasoning_effort: str) -> None:
    """落库：config.llm_model + channels/web/reasoning_effort + deep_thinking 兼容。"""
    from models.database import AgentConfig

    now = datetime.utcnow()
    config_key = f"agents/{agent_hash}/config"
    effort_key = "channels/web/reasoning_effort"
    deep_key = "channels/web/deep_thinking"

    rows = {
        row.key: row
        for row in db.query(AgentConfig).filter(
            AgentConfig.agent_hash == agent_hash,
            AgentConfig.key.in_([config_key, effort_key, deep_key]),
        ).all()
    }

    # 1. agents/<hash>/config.llm_model（保留其余键）
    cfg_row = rows.get(config_key)
    config_obj: Dict[str, Any] = {}
    if cfg_row is not None and cfg_row.value:
        try:
            parsed = json.loads(cfg_row.value)
            if isinstance(parsed, dict):
                config_obj = parsed
        except (TypeError, ValueError):
            config_obj = {}
    config_obj["llm_model"] = model
    config_value = json.dumps(config_obj, ensure_ascii=False)
    if cfg_row is not None:
        cfg_row.value = config_value
        cfg_row.updated_at = now
    else:
        db.add(AgentConfig(
            key=config_key,
            value=config_value,
            agent_hash=agent_hash,
            updated_at=now,
        ))

    # 2. channels/web/reasoning_effort + deep_thinking 兼容
    for key, value in (
        (effort_key, reasoning_effort),
        (deep_key, "true" if reasoning_effort != "off" else "false"),
    ):
        row = rows.get(key)
        if row is not None:
            row.value = value
            row.channel = "web"
            row.updated_at = now
        else:
            db.add(AgentConfig(
                key=key,
                value=value,
                agent_hash=agent_hash,
                channel="web",
                updated_at=now,
            ))
    db.commit()
