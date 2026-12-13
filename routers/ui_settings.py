"""S4 §5.1：``/api/ui/settings/agent`` —— 批量读写 Agent 设置。

背景（``notes/refactor/FRONTEND-CONTRACT.md`` §3.4 / §3.8 / §5.1 / §6-S4）：

* 设置页过去一次保存发 **10 次**逐键 ``PUT /api/settings``，其中
  ``{key:'streaming', value:'false', channel:'wechat'}`` 是前端写死的常量
  （会把用户配置悄悄改错）；任何一项失败只提示「部分配置保存失败」，
  既定位不到键，也没有事务语义。
* 本模块提供契约端点：

  ``GET  /api/ui/settings/agent?agent_hash=...``
      一次返回所有可编辑字段：``{key, channel, label, type, value, default,
      source:"db|default"}`` + ``revision`` + ``channel_groups``。
      读取失败 → HTTP 200 + ``ok:false`` + ``source:"error"`` + ``fields:null``
      （**不**交出一份带默认值的假配置）。

  ``PUT  /api/ui/settings/agent``
      一次提交多键：``{agent_hash, base_revision,
      updates:[{key, value, channel}]}``，返回逐项结果
      ``{ok, saved:[{key,channel,value}], failed:[{key,channel,code,error}],
      revision, conflict}``。
      * 校验失败（未知键 / 非法渠道 / 非法值）逐项报告，不影响其它键；
      * 通过校验的键在**一次事务**里写入（提交失败 → 全部 ``code:"db_error"``）；
      * ``base_revision`` 必填；与服务端当前 revision 不一致 → **409 +
        ``conflict:true``**，不静默覆盖；缺少 → 400 ``revision_required``。
      * **CSRF**：写端点与其它写接口同一依赖 ``utils.csrf.csrf_protect``
        （Origin 校验 + cookie 会话下的双提交 token）。此前该端点只挂
        ``get_current_user``，浏览器会话可被跨站 PUT 直接改配置且返回
        ``ok:true`` —— 属 P0，已修。GET 是安全方法，不要求 token。

设计边界：
* 只读写「设置页真正拥有」的键（白名单），不提供通用配置写入；
* ``sr_enabled`` 落在 ``agent_profiles``（旧 PUT 的特殊分支），同事务提交；
* 读写复用 ``AgentToolsService.get_effective_config()``（S4 commit1 已带
  ``source`` / ``sources`` / ``revision``，DB 故障会抛 ``ConfigReadError``）；
* 不新增前端框架、不改 CSS/布局；错误文案由页面既有 toast 呈现。

已知边界（不宣称已解决）：revision 冲突检测是**乐观检查**——「读 revision →
校验 → 写 → commit」之间没有行锁/串行化事务，两个客户端恰好同时提交时仍可能
后写覆盖（MySQL REPEATABLE READ 下也不会自动 abort）。要彻底消除需要条件 UPDATE
或 SELECT ... FOR UPDATE，超出本次「配置契约」的写入范围。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from models.database import AgentConfig, AgentProfile, User, get_db
from services.tools.base import DEFAULT_CONFIG
from utils.agent_access import (
    agent_belongs_to_user,
    extract_hash_from_host,
    get_request_domain,
)
from utils.auth import get_current_user
from utils.csrf import csrf_protect

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ui/settings", tags=["UI Settings"])

SR_ENABLED_KEY = "sr_enabled"
ALLOWED_CHANNELS: Tuple[Optional[str], ...] = (None, "web", "wechat")
MAX_UPDATES_PER_REQUEST = 50

# 设置页可编辑字段（白名单）。顺序即页面分组顺序：
# (key, channel, label, type) —— type: "int" | "bool"
FIELD_SPECS: Sequence[Tuple[str, Optional[str], str, str]] = (
    ("heartbeat.interval", None, "心跳间隔（秒）", "int"),
    ("session.auto_load", None, "自动加载会话", "bool"),
    ("session.summary_trigger_count", None, "摘要触发条数", "int"),
    ("streaming", "web", "Web 流式输出", "bool"),
    ("show_tool_calls", "web", "Web 显示工具调用", "bool"),
    ("deep_thinking", "web", "Web 深度思考", "bool"),
    ("streaming", "wechat", "微信流式输出", "bool"),
    ("show_tool_calls", "wechat", "微信显示工具调用", "bool"),
    ("deep_thinking", "wechat", "微信深度思考", "bool"),
    (SR_ENABLED_KEY, None, "Smart Router", "bool"),
)

CHANNEL_GROUPS: Sequence[Dict[str, Any]] = (
    {"channel": None, "label": "全局"},
    {"channel": "web", "label": "Web"},
    {"channel": "wechat", "label": "微信"},
)

_BOOL_TRUE = ("true", "1", "yes", "on")
_BOOL_FALSE = ("false", "0", "no", "off")


# ────────────────────────────────────────────────────────────────────
# 小工具
# ────────────────────────────────────────────────────────────────────

def _iso(value: Optional[datetime]) -> str:
    return value.isoformat() if value else ""


_SPECS_BY_KEY_CHANNEL = {
    (key, channel): (label, kind)
    for (key, channel, label, kind) in FIELD_SPECS
}


def _parse_bool(raw: Any) -> Optional[bool]:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in _BOOL_TRUE:
            return True
        if text in _BOOL_FALSE:
            return False
    return None


def _parse_int(raw: Any) -> Optional[int]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw.strip())
        except (TypeError, ValueError):
            return None
    return None


def _parse_field_value(kind: str, raw: Any):
    """返回 ``(value, error)``；``error`` 非空表示该项校验失败。"""
    if kind == "bool":
        parsed = _parse_bool(raw)
        if parsed is None:
            return None, f"需要布尔值（true/false），收到 {raw!r}"
        return parsed, None
    if kind == "int":
        parsed = _parse_int(raw)
        if parsed is None:
            return None, f"需要整数，收到 {raw!r}"
        if parsed < 0:
            return None, "需要非负整数"
        return parsed, None
    return raw, None


def _to_storage(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _revision(fields: Sequence[Dict[str, Any]]) -> str:
    """配置 revision：只覆盖本端点拥有的字段（值 + 来源），稳定、可比较。"""
    blob = json.dumps(
        [
            {
                "key": field["key"],
                "channel": field["channel"],
                "value": field["value"],
                "source": field["source"],
            }
            for field in fields
        ],
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ────────────────────────────────────────────────────────────────────
# 鉴权 / 读取
# ────────────────────────────────────────────────────────────────────

def _authorize_agent(request: Request, explicit_hash: str, db: Session, user: User):
    """显式 agent_hash 优先，缺省从 Host 子域解析；统一走归属判定。"""
    agent_hash = (explicit_hash or "").strip()
    if not agent_hash:
        agent_hash = extract_hash_from_host(get_request_domain(request)) or ""
    if not agent_hash:
        raise HTTPException(status_code=400, detail="Invalid agent hash")
    agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent_belongs_to_user(agent, user.id):
        raise HTTPException(status_code=403, detail="无权访问")
    return agent_hash, agent


def _read_configs(agent_hash: str):
    """读三份有效配置（全局 / web / wechat）。

    失败（``ConfigReadError``）向上抛，由调用方转成 ``ok:false + source:"error"``。
    """
    from services.agent_tools_service import AgentToolsService

    service = AgentToolsService(agent_hash)
    return (
        service.get_effective_config(),
        service.get_effective_config("web"),
        service.get_effective_config("wechat"),
    )


def _value_of(cfg, key: str, default):
    """有效配置里的值 + 来源；缺键即默认值（source=default）。"""
    if key in cfg:
        return cfg[key], getattr(cfg, "sources", {}).get(key, "db")
    return default, "default"


def _build_fields(agent: AgentProfile, global_cfg, web_cfg, wechat_cfg) -> List[Dict[str, Any]]:
    fields: List[Dict[str, Any]] = []
    for key, channel, label, kind in FIELD_SPECS:
        if key == SR_ENABLED_KEY:
            # sr_enabled 的真实来源是 agent_profiles 行（旧 PUT 的特殊分支）。
            value, source = bool(agent.sr_enabled), "db"
        else:
            cfg = global_cfg if channel is None else (web_cfg if channel == "web" else wechat_cfg)
            value, source = _value_of(cfg, key, DEFAULT_CONFIG.get(key))
        fields.append({
            "key": key,
            "channel": channel,
            "label": label,
            "type": kind,
            "value": value,
            "default": False if key == SR_ENABLED_KEY else DEFAULT_CONFIG.get(key),
            "source": source,
        })
    return fields


def _read_snapshot(agent: AgentProfile):
    """返回 ``(fields, revision, source)``；读取失败让异常冒到端点。"""
    global_cfg, web_cfg, wechat_cfg = _read_configs(agent.hash)
    fields = _build_fields(agent, global_cfg, web_cfg, wechat_cfg)
    # 聚合 source 只描述 **AgentConfig 里的配置项**；sr_enabled 永远来自
    # agent_profiles 行（它的字段级 source 仍是 "db"，但不影响「配置有没有配过」）。
    source = "db" if any(
        f["source"] == "db" for f in fields if f["key"] != SR_ENABLED_KEY
    ) else "default"
    return fields, _revision(fields), source


def _read_failure_payload(exc: BaseException) -> Dict[str, Any]:
    """读取失败统一形状（HTTP 200 + ok:false；错误原文只进日志）。"""
    logger.error("[ui.settings] 读取配置失败: %s", exc)
    return {
        "ok": False,
        "agent_hash": None,
        "revision": None,
        "source": "error",
        "fields": None,
        "channel_groups": list(CHANNEL_GROUPS),
        "error_code": getattr(exc, "error_code", "config_read_error"),
        # 固定文案：异常原文可能含 DSN/口令，只进服务端日志。
        "message": "配置读取失败：服务端存储不可用（详见服务端日志）",
    }


# ────────────────────────────────────────────────────────────────────
# GET：字段 + 来源 + revision
# ────────────────────────────────────────────────────────────────────

@router.get("/agent")
async def get_agent_settings(
    request: Request,
    agent_hash: str = Query("", description="Agent hash（缺省从 Host 子域解析）"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """一次返回设置页全部字段（含来源与版本）。旧 ``/api/settings`` 保留不动。"""
    agent_hash, agent = _authorize_agent(request, agent_hash, db, user)
    try:
        fields, revision, source = _read_snapshot(agent)
    except Exception as exc:  # noqa: BLE001 - 失败必须可表达，不能回落默认值
        payload = _read_failure_payload(exc)
        payload["agent_hash"] = agent_hash
        return _json(200, payload)

    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "agent_hash": agent_hash,
            "revision": revision,
            "source": source,
            "fields": fields,
            "channel_groups": list(CHANNEL_GROUPS),
            "error_code": None,
            "message": "",
        },
        headers={"Cache-Control": "no-store"},
    )


# ────────────────────────────────────────────────────────────────────
# PUT：批量保存 + 逐项结果 + revision 冲突
# ────────────────────────────────────────────────────────────────────

class SettingsUpdateItem(BaseModel):
    key: str
    value: Any = None
    channel: Optional[str] = None


class SettingsBatchRequest(BaseModel):
    agent_hash: Optional[str] = None
    updates: List[SettingsUpdateItem] = Field(default_factory=list)
    base_revision: Optional[str] = None


def _item(key: str, channel: Optional[str], **extra) -> Dict[str, Any]:
    payload = {"key": key, "channel": channel}
    payload.update(extra)
    return payload


def _json(status_code: int, body: Dict[str, Any]) -> JSONResponse:
    return JSONResponse(
        status_code=status_code, content=body, headers={"Cache-Control": "no-store"}
    )


def _validate_updates(updates: Sequence[SettingsUpdateItem]):
    """返回 ``(accepted, failed)``；accepted 项已带解析后的类型值。"""
    accepted: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for item in updates:
        channel = item.channel or None
        if channel not in ALLOWED_CHANNELS:
            failed.append(_item(item.key, item.channel, code="invalid_channel",
                                error=f"未知渠道: {item.channel!r}"))
            continue
        spec = _SPECS_BY_KEY_CHANNEL.get((item.key, channel))
        if spec is None:
            failed.append(_item(item.key, channel, code="unknown_key",
                                error=f"未知配置键/渠道组合: {item.key!r} / {channel!r}"))
            continue
        _label, kind = spec
        value, error = _parse_field_value(kind, item.value)
        if error:
            failed.append(_item(item.key, channel, code="invalid_value", error=error))
            continue
        accepted.append(_item(item.key, channel, value=value, _kind=kind))
    return accepted, failed


def _apply_update(db: Session, agent: AgentProfile, entry: Dict[str, Any]) -> None:
    """把一项写入（不自 commit）：镜像 ``AgentToolsService.set_config`` 的键口径。"""
    key = entry["key"]
    channel = entry["channel"]
    value = entry["value"]

    if key == SR_ENABLED_KEY:
        agent.sr_enabled = bool(value)
        # 旧 PUT 的行为：若 VFS 配置编辑器写过同名行，同步一份值（不新建）。
        existing = db.query(AgentConfig).filter(
            AgentConfig.key == f"agents/{agent.hash}/{SR_ENABLED_KEY}",
            AgentConfig.permission != "none",
        ).first()
        if existing:
            existing.value = _to_storage(value)
            existing.updated_at = datetime.utcnow()
        return

    config_key = (
        f"channels/{channel}/{key}" if channel else f"agents/{agent.hash}/{key}"
    )
    row = db.query(AgentConfig).filter(
        AgentConfig.key == config_key,
        AgentConfig.agent_hash == agent.hash,
    ).first()
    if row:
        row.value = _to_storage(value)
        row.updated_at = datetime.utcnow()
    else:
        db.add(AgentConfig(
            key=config_key,
            value=_to_storage(value),
            agent_hash=agent.hash,
            channel=channel,
            updated_at=datetime.utcnow(),
        ))


@router.put("/agent")
async def update_agent_settings(
    request: Request,
    body: SettingsBatchRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    # 认证在前、CSRF 在后：匿名请求仍应是 401（保持既有路由审计口径），
    # 已登录的跨站 / 缺 token 写请求才是 403。
    _csrf: None = Depends(csrf_protect),
):
    """一次提交多键：逐项结果 + 单事务写入 + revision 冲突检测。"""
    agent_hash, agent = _authorize_agent(request, body.agent_hash or "", db, user)

    if not body.base_revision:
        return _json(400, {
            "ok": False,
            "agent_hash": agent_hash,
            "revision": None,
            "conflict": False,
            "saved": [],
            "failed": [],
            "code": "revision_required",
            "error_code": "revision_required",
            "message": "缺少 base_revision：请先加载配置再保存",
        })
    if not body.updates:
        return _json(400, {
            "ok": False,
            "agent_hash": agent_hash,
            "revision": None,
            "conflict": False,
            "saved": [],
            "failed": [],
            "code": "no_updates",
            "error_code": "no_updates",
            "message": "没有要保存的配置项",
        })
    if len(body.updates) > MAX_UPDATES_PER_REQUEST:
        return _json(400, {
            "ok": False,
            "agent_hash": agent_hash,
            "revision": None,
            "conflict": False,
            "saved": [],
            "failed": [],
            "code": "too_many_updates",
            "error_code": "too_many_updates",
            "message": f"一次最多提交 {MAX_UPDATES_PER_REQUEST} 项",
        })

    try:
        _fields, current_revision, _source = _read_snapshot(agent)
    except Exception as exc:  # noqa: BLE001
        payload = _read_failure_payload(exc)
        payload.update({"agent_hash": agent_hash, "conflict": False,
                        "saved": [], "failed": []})
        return _json(200, payload)

    if body.base_revision != current_revision:
        return _json(409, {
            "ok": False,
            "agent_hash": agent_hash,
            "revision": current_revision,
            "conflict": True,
            "saved": [],
            "failed": [],
            "code": "revision_conflict",
            "error_code": "revision_conflict",
            "message": "配置已被其他会话修改（revision 不匹配），本次未保存任何项",
        })

    accepted, failed = _validate_updates(body.updates)

    if accepted:
        try:
            for entry in accepted:
                _apply_update(db, agent, entry)
            db.commit()
        except Exception as exc:  # noqa: BLE001 - 提交失败整批回滚，逐项报告
            logger.error("[ui.settings] 保存配置失败 agent=%s: %s", agent_hash, exc)
            try:
                db.rollback()
            except Exception:  # pragma: no cover
                pass
            # 通过校验的键全部记 db_error：不谎报成功，也不泄露 DSN。
            failed = [
                _item(entry["key"], entry["channel"], code="db_error",
                      error="保存失败：数据库不可用（本批未写入）")
                for entry in accepted
            ] + failed
            return _json(200, {
                "ok": False,
                "agent_hash": agent_hash,
                "revision": None,
                "conflict": False,
                "saved": [],
                "failed": failed,
                "code": "db_error",
                "error_code": "db_error",
                "message": "保存失败：数据库不可用（本批未写入）",
            })

    # 重新读一次：返回的 revision 必须是「保存后服务端真实状态」的摘要。
    try:
        _fields_after, new_revision, _source_after = _read_snapshot(agent)
    except Exception as exc:  # noqa: BLE001 - 写入已提交，但读不回来必须明说
        logger.error("[ui.settings] 保存后重读配置失败 agent=%s: %s", agent_hash, exc)
        return _json(200, {
            "ok": False,
            "agent_hash": agent_hash,
            "revision": None,
            "conflict": False,
            "saved": [
                _item(e["key"], e["channel"], value=e["value"]) for e in accepted
            ],
            "failed": failed,
            "code": "config_read_error",
            "error_code": "config_read_error",
            "message": "配置已写入，但重读失败（请刷新页面确认）",
        })

    return _json(200, {
        "ok": not failed,
        "agent_hash": agent_hash,
        "revision": new_revision,
        "conflict": False,
        "saved": [
            _item(entry["key"], entry["channel"], value=entry["value"])
            for entry in accepted
        ],
        "failed": failed,
        "code": None if not failed else "partial_failure",
        "error_code": None,
        "message": "" if not failed else f"{len(failed)} 项未保存",
    })
