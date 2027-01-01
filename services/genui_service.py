"""GenUI 交互卡片：声明式 spec 校验 + 纯文本降级生成。

铁律：只有 JSON 没有代码；只有一种 action（send 一条用户消息）；状态由服务端落库；
永远有纯文本降级。未知组件类型 = 整卡校验失败。
"""

from __future__ import annotations

import json
import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

SPEC_VERSION = 1
MAX_SPEC_BYTES = 8 * 1024
MAX_NODES = 60

MAX_SHORT = 120          # title / label / headers / 名称等短文本
MAX_TEXT = 4000          # text 组件正文
MAX_EXPLANATION = 2000   # choice.explanation
MAX_ACTION_TEXT = 200    # button.action.text
MAX_URL = 2000           # image.url
MAX_VERDICT = 500        # verdicts 文案
MAX_CELL = 500           # table 单元格

_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
_BLOCK_TYPES = {
    "card", "text", "choice", "button", "image", "divider",
    "table", "chart", "list", "timeline",
}


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _check_str(
    obj: Dict[str, Any],
    key: str,
    path: str,
    errors: List[str],
    *,
    required: bool = False,
    default: Optional[str] = None,
    max_len: int = MAX_SHORT,
    allow_empty: bool = False,
) -> Optional[str]:
    if key not in obj or obj.get(key) is None:
        if required:
            errors.append(f"{path}.{key} 必填")
            return None
        return default
    val = obj.get(key)
    if not isinstance(val, str):
        errors.append(f"{path}.{key} 必须是字符串")
        return None
    if not allow_empty and not val.strip():
        errors.append(f"{path}.{key} 不能为空")
        return None
    if len(val) > max_len:
        errors.append(f"{path}.{key} 超过 {max_len} 字上限")
        return None
    return val


def _check_url(value: Any, path: str, errors: List[str], *, required: bool = False) -> Optional[str]:
    if value is None:
        if required:
            errors.append(f"{path}.url 必填")
        return None
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{path}.url 必须是非空字符串")
        return None
    if len(value) > MAX_URL:
        errors.append(f"{path}.url 超过 {MAX_URL} 字上限")
        return None
    v = value.strip()
    if v.startswith(("http://", "https://")):
        return v
    if v.startswith("/") and not v.startswith("//"):
        return v
    errors.append(f"{path}.url 仅支持 http(s):// 或站内 / 开头")
    return None


def _record_id(obj: Dict[str, Any], path: str, errors: List[str], seen_ids: set) -> Optional[str]:
    val = obj.get("id")
    if val is None:
        errors.append(f"{path}.id 必填")
        return None
    if not isinstance(val, str) or not _ID_RE.match(val):
        errors.append(f"{path}.id 只能是 1-32 位字母数字下划线连字符")
        return None
    if val in seen_ids:
        errors.append(f"组件 id 重复：{val}")
        return None
    seen_ids.add(val)
    return val


def _validate_action(action: Any, path: str, errors: List[str]) -> Optional[Dict[str, Any]]:
    if not isinstance(action, dict):
        errors.append(f"{path}.action 必须是对象")
        return None
    kind = action.get("kind")
    if kind != "send":
        errors.append(f"{path}.action.kind 只允许 send")
        return None
    text = _check_str(action, "text", f"{path}.action", errors,
                      required=True, max_len=MAX_ACTION_TEXT)
    if text is None:
        return None
    return {"kind": "send", "text": text}


def _validate_choice(obj: Dict[str, Any], path: str, errors: List[str], seen_ids: set) -> Optional[Dict[str, Any]]:
    cid = _record_id(obj, path, errors, seen_ids)
    options = obj.get("options")
    norm_options: List[Dict[str, str]] = []
    values: List[str] = []
    if not isinstance(options, list) or not (2 <= len(options) <= 10):
        errors.append(f"{path}.options 必须包含 2-10 个选项")
    else:
        for i, opt in enumerate(options):
            op = f"{path}.options[{i}]"
            if not isinstance(opt, dict):
                errors.append(f"{op} 必须是对象")
                continue
            value = _check_str(opt, "value", op, errors, required=True, max_len=MAX_SHORT)
            label = _check_str(opt, "label", op, errors, required=True, max_len=MAX_SHORT)
            if value is None or label is None:
                continue
            if value in values:
                errors.append(f"{op}.value 重复：{value}")
                continue
            values.append(value)
            norm_options.append({"value": value, "label": label})

    multiple_raw = obj.get("multiple", False)
    multiple = False
    if not isinstance(multiple_raw, bool):
        errors.append(f"{path}.multiple 必须是布尔值")
    else:
        multiple = multiple_raw

    survey_raw = obj.get("survey", False)
    survey = False
    if not isinstance(survey_raw, bool):
        errors.append(f"{path}.survey 必须是布尔值")
    else:
        survey = survey_raw

    norm_answer: Any = None
    # survey 卡片是非判分单选：不要求/不输出 answer
    if not survey:
        answer = obj.get("answer")
        if answer is None:
            errors.append(f"{path}.answer 必填")
        elif isinstance(answer, str):
            if values and answer not in values:
                errors.append(f"{path}.answer 必须是 options 里的 value")
            else:
                norm_answer = [answer] if multiple else answer
        elif isinstance(answer, list):
            if not multiple:
                errors.append(f"{path}.answer 非 multiple 时必须是单个 value")
            elif not answer:
                errors.append(f"{path}.answer 不能为空数组")
            else:
                bad = False
                for a in answer:
                    if not isinstance(a, str) or (values and a not in values):
                        errors.append(f"{path}.answer 必须是 options 里的 value")
                        bad = True
                        break
                if not bad:
                    norm_answer = list(answer)
        else:
            errors.append(f"{path}.answer 必须是选项 value 或 value 数组")

    explanation = _check_str(obj, "explanation", path, errors,
                             max_len=MAX_EXPLANATION, allow_empty=True)
    default_submit_label = "确认" if survey else "提交答案"
    submit_label = _check_str(obj, "submitLabel", path, errors,
                              default=default_submit_label, max_len=MAX_SHORT)
    verdicts: Optional[Dict[str, str]] = None
    if obj.get("verdicts") is not None:
        raw_v = obj.get("verdicts")
        if not isinstance(raw_v, dict):
            errors.append(f"{path}.verdicts 必须是对象")
        else:
            verdicts = {}
            for k in ("correct", "wrong"):
                if k in raw_v and raw_v[k] is not None:
                    v = _check_str(raw_v, k, f"{path}.verdicts", errors,
                                   max_len=MAX_VERDICT, allow_empty=True)
                    if v is not None:
                        verdicts[k] = v

    if cid is None or not norm_options:
        return None
    if not survey and norm_answer is None:
        return None
    out: Dict[str, Any] = {
        "type": "choice",
        "id": cid,
        "options": norm_options,
    }
    if survey:
        out["survey"] = True
    else:
        out["answer"] = norm_answer
    out["submitLabel"] = submit_label or default_submit_label
    if multiple:
        out["multiple"] = True
    if explanation is not None:
        out["explanation"] = explanation
    if verdicts:
        out["verdicts"] = verdicts
    return out


def _validate_button(obj: Dict[str, Any], path: str, errors: List[str], seen_ids: set) -> Optional[Dict[str, Any]]:
    bid = _record_id(obj, path, errors, seen_ids)
    label = _check_str(obj, "label", path, errors, required=True, max_len=MAX_SHORT)
    action = _validate_action(obj.get("action"), path, errors)
    when = obj.get("when", "always")
    if when not in ("always", "afterSubmit"):
        errors.append(f"{path}.when 只允许 always 或 afterSubmit")
        when = "always"
    style = obj.get("style", "secondary")
    if style not in ("primary", "secondary"):
        errors.append(f"{path}.style 只允许 primary 或 secondary")
        style = "secondary"
    if bid is None or label is None or action is None:
        return None
    return {
        "type": "button",
        "id": bid,
        "label": label,
        "action": action,
        "when": when,
        "style": style,
    }


def _validate_table(obj: Dict[str, Any], path: str, errors: List[str]) -> Optional[Dict[str, Any]]:
    headers = obj.get("headers")
    norm_headers: List[str] = []
    if not isinstance(headers, list) or not headers:
        errors.append(f"{path}.headers 必须是非空字符串数组")
    elif len(headers) > 8:
        errors.append(f"{path}.headers 最多 8 列")
    else:
        for i, h in enumerate(headers):
            if not isinstance(h, str) or len(h) > MAX_SHORT:
                errors.append(f"{path}.headers[{i}] 必须是不超过 {MAX_SHORT} 字的字符串")
            else:
                norm_headers.append(h)

    rows = obj.get("rows")
    norm_rows: List[List[str]] = []
    if not isinstance(rows, list):
        errors.append(f"{path}.rows 必须是数组")
    elif len(rows) > 30:
        errors.append(f"{path}.rows 最多 30 行")
    else:
        for ri, row in enumerate(rows):
            if not isinstance(row, list):
                errors.append(f"{path}.rows[{ri}] 必须是数组")
                continue
            if norm_headers and len(row) != len(norm_headers):
                errors.append(f"{path}.rows[{ri}] 列数与 headers 不一致")
                continue
            bad = False
            for ci, cell in enumerate(row):
                if not isinstance(cell, str):
                    errors.append(f"{path}.rows[{ri}][{ci}] 必须是字符串")
                    bad = True
                    break
                if len(cell) > MAX_CELL:
                    errors.append(f"{path}.rows[{ri}][{ci}] 超过 {MAX_CELL} 字上限")
                    bad = True
                    break
            if not bad:
                norm_rows.append(list(row))
    caption = _check_str(obj, "caption", path, errors, max_len=MAX_SHORT, allow_empty=True)
    if not norm_headers or (rows is not None and not isinstance(rows, list)):
        return None
    out: Dict[str, Any] = {"type": "table", "headers": norm_headers, "rows": norm_rows}
    if caption is not None:
        out["caption"] = caption
    return out


def _validate_chart(obj: Dict[str, Any], path: str, errors: List[str]) -> Optional[Dict[str, Any]]:
    kind = obj.get("kind")
    if kind not in ("bar", "line", "pie"):
        errors.append(f"{path}.kind 只允许 bar / line / pie")
        kind = None
    title = _check_str(obj, "title", path, errors, max_len=MAX_SHORT, allow_empty=True)

    labels = obj.get("labels")
    norm_labels: List[str] = []
    if not isinstance(labels, list) or not labels:
        errors.append(f"{path}.labels 必须是非空字符串数组")
    elif len(labels) > 60:
        errors.append(f"{path}.labels 最多 60 个")
    else:
        for i, lb in enumerate(labels):
            if not isinstance(lb, str) or len(lb) > MAX_SHORT:
                errors.append(f"{path}.labels[{i}] 必须是不超过 {MAX_SHORT} 字的字符串")
            else:
                norm_labels.append(lb)

    series = obj.get("series")
    norm_series: List[Dict[str, Any]] = []
    if not isinstance(series, list) or not series:
        errors.append(f"{path}.series 必须是非空数组")
    elif len(series) > 4:
        errors.append(f"{path}.series 最多 4 组")
    else:
        for si, s in enumerate(series):
            sp = f"{path}.series[{si}]"
            if not isinstance(s, dict):
                errors.append(f"{sp} 必须是对象")
                continue
            name = _check_str(s, "name", sp, errors, required=True, max_len=MAX_SHORT)
            values = s.get("values")
            if not isinstance(values, list):
                errors.append(f"{sp}.values 必须是数字数组")
                continue
            if norm_labels and len(values) != len(norm_labels):
                errors.append(f"{sp}.values 长度必须等于 labels 长度")
                continue
            if not all(_is_number(v) for v in values):
                errors.append(f"{sp}.values 只能包含数字")
                continue
            if name is None:
                continue
            norm_series.append({"name": name, "values": [float(v) if isinstance(v, float) else v for v in values]})

    if kind == "pie" and len(norm_series) > 1:
        # v1 约定 pie 只用 series[0]：丢弃多余 series（不报错）
        norm_series = norm_series[:1]

    if kind is None or not norm_labels or not norm_series:
        return None
    out: Dict[str, Any] = {"type": "chart", "kind": kind, "labels": norm_labels, "series": norm_series}
    if title is not None:
        out["title"] = title
    return out


def _validate_list(obj: Dict[str, Any], path: str, errors: List[str]) -> Optional[Dict[str, Any]]:
    items = obj.get("items")
    if not isinstance(items, list):
        errors.append(f"{path}.items 必须是数组")
        return None
    if len(items) > 20:
        errors.append(f"{path}.items 最多 20 项")
        return None
    norm_items: List[Dict[str, Any]] = []
    for i, it in enumerate(items):
        ip = f"{path}.items[{i}]"
        if not isinstance(it, dict):
            errors.append(f"{ip} 必须是对象")
            continue
        title = _check_str(it, "title", ip, errors, required=True, max_len=MAX_SHORT)
        subtitle = _check_str(it, "subtitle", ip, errors, max_len=500, allow_empty=True)
        badge = _check_str(it, "badge", ip, errors, max_len=MAX_SHORT, allow_empty=True)
        image = _check_url(it.get("image"), ip, errors, required=False) if it.get("image") is not None else None
        action = None
        if it.get("action") is not None:
            action = _validate_action(it.get("action"), ip, errors)
        if title is None:
            continue
        out: Dict[str, Any] = {"title": title}
        if subtitle is not None:
            out["subtitle"] = subtitle
        if badge is not None:
            out["badge"] = badge
        if image is not None:
            out["image"] = image
        if action is not None:
            out["action"] = action
        norm_items.append(out)
    return {"type": "list", "items": norm_items}


def _validate_timeline(obj: Dict[str, Any], path: str, errors: List[str]) -> Optional[Dict[str, Any]]:
    items = obj.get("items")
    if not isinstance(items, list):
        errors.append(f"{path}.items 必须是数组")
        return None
    if len(items) > 30:
        errors.append(f"{path}.items 最多 30 项")
        return None
    norm_items: List[Dict[str, Any]] = []
    for i, it in enumerate(items):
        ip = f"{path}.items[{i}]"
        if not isinstance(it, dict):
            errors.append(f"{ip} 必须是对象")
            continue
        t = _check_str(it, "time", ip, errors, required=True, max_len=MAX_SHORT)
        title = _check_str(it, "title", ip, errors, required=True, max_len=MAX_SHORT)
        desc = _check_str(it, "desc", ip, errors, max_len=1000, allow_empty=True)
        if t is None or title is None:
            continue
        out: Dict[str, Any] = {"time": t, "title": title}
        if desc is not None:
            out["desc"] = desc
        norm_items.append(out)
    return {"type": "timeline", "items": norm_items}


def _validate_node(
    node: Any,
    path: str,
    errors: List[str],
    seen_ids: set,
    counter: List[int],
    *,
    is_root: bool = False,
) -> Optional[Dict[str, Any]]:
    if not isinstance(node, dict):
        errors.append(f"{path} 必须是对象")
        return None
    counter[0] += 1
    btype = node.get("type")
    if not isinstance(btype, str):
        errors.append(f"{path}.type 必填")
        return None
    if btype not in _BLOCK_TYPES:
        errors.append(f"未知组件类型 {btype}")
        return None
    if btype == "card" and not is_root:
        errors.append(f"{path}: card 只能作为根节点")
        return None

    if btype == "card":
        title = _check_str(node, "title", path, errors, max_len=MAX_SHORT, allow_empty=True)
        children = node.get("children")
        norm_children: List[Dict[str, Any]] = []
        if not isinstance(children, list) or not children:
            errors.append(f"{path}.children 必须是非空数组")
        else:
            for i, child in enumerate(children):
                c = _validate_node(child, f"{path}.children[{i}]", errors, seen_ids, counter)
                if c is not None:
                    norm_children.append(c)
        out: Dict[str, Any] = {"type": "card", "children": norm_children}
        if title is not None:
            out["title"] = title
        return out

    if btype == "text":
        text = _check_str(node, "text", path, errors, required=True, max_len=MAX_TEXT)
        if text is None:
            return None
        return {"type": "text", "text": text}

    if btype == "choice":
        return _validate_choice(node, path, errors, seen_ids)

    if btype == "button":
        return _validate_button(node, path, errors, seen_ids)

    if btype == "image":
        url = _check_url(node.get("url"), path, errors, required=True)
        alt = _check_str(node, "alt", path, errors, max_len=500, allow_empty=True)
        if url is None:
            return None
        out = {"type": "image", "url": url}
        if alt is not None:
            out["alt"] = alt
        return out

    if btype == "divider":
        return {"type": "divider"}

    if btype == "table":
        return _validate_table(node, path, errors)

    if btype == "chart":
        return _validate_chart(node, path, errors)

    if btype == "list":
        return _validate_list(node, path, errors)

    if btype == "timeline":
        return _validate_timeline(node, path, errors)

    errors.append(f"未知组件类型 {btype}")
    return None


def validate_spec(spec: Any) -> Tuple[bool, List[str], Optional[Dict[str, Any]]]:
    """校验并规范化 spec v1。

    Returns:
        (ok, errors, normalized)。失败时 errors 为中文短句列表、normalized 为 None。
    """
    errors: List[str] = []
    if not isinstance(spec, dict):
        return False, ["spec 必须是 JSON 对象"], None

    try:
        raw = json.dumps(spec, ensure_ascii=False)
    except (TypeError, ValueError):
        return False, ["spec 无法序列化为 JSON"], None
    if len(raw.encode("utf-8")) > MAX_SPEC_BYTES:
        return False, ["卡片 JSON 超过 8KB 上限"], None

    v = spec.get("v", SPEC_VERSION)
    if v != SPEC_VERSION:
        errors.append("不支持的 spec 版本（v 必须为 1）")

    blocks = spec.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        errors.append("blocks 必须是非空数组")
        return False, errors, None
    if len(blocks) != 1:
        errors.append("blocks 根必须恰好一个 card")
        return False, errors, None

    root = blocks[0]
    if not isinstance(root, dict):
        errors.append("blocks[0] 必须是对象")
        return False, errors, None
    if root.get("type") != "card":
        errors.append("根节点必须是 card 组件")
        return False, errors, None

    # 未知字段丢弃（仅 warning，不报错）
    unknown_top = set(spec.keys()) - {"v", "id", "blocks", "fallback"}
    if unknown_top:
        logger.warning("[GenUI] 丢弃未知顶层字段: %s", sorted(unknown_top))

    seen_ids: set = set()
    counter = [0]
    norm_root = _validate_node(root, "blocks[0]", errors, seen_ids, counter, is_root=True)
    if counter[0] > MAX_NODES:
        errors.append(f"组件节点总数超过 {MAX_NODES}")

    if errors or norm_root is None:
        return False, errors or ["卡片校验失败"], None

    normalized: Dict[str, Any] = {
        "v": SPEC_VERSION,
        "blocks": [norm_root],
    }
    # id / fallback 由服务端生成，模型给的一律忽略
    return True, [], normalized


def _append_fallback_block(block: Dict[str, Any], lines: List[str]) -> None:
    btype = block.get("type")
    if btype == "text":
        txt = block.get("text") or ""
        if txt:
            lines.append(txt)
    elif btype == "choice":
        is_survey = block.get("survey") is True
        for opt in block.get("options") or []:
            if not isinstance(opt, dict):
                continue
            value = str(opt.get("value") or "")
            label = str(opt.get("label") or "")
            if is_survey:
                # survey：value 与 label 相同时不重复显示（避免「高一. 高一」）
                if value and label and value != label:
                    lines.append(f"{value}. {label}")
                else:
                    lines.append(value or label)
            elif value and label:
                lines.append(f"{value}. {label}")
            else:
                lines.append(value or label)
    elif btype == "table":
        cap = block.get("caption")
        if cap:
            lines.append(str(cap))
        headers = block.get("headers") or []
        if headers:
            lines.append(" | ".join(str(h) for h in headers))
        for row in block.get("rows") or []:
            if isinstance(row, list):
                lines.append(" | ".join(str(c) for c in row))
    elif btype == "chart":
        title = block.get("title")
        if title:
            lines.append(str(title))
        labels = block.get("labels") or []
        for s in block.get("series") or []:
            if not isinstance(s, dict):
                continue
            name = s.get("name") or ""
            vals = s.get("values") or []
            pairs = []
            for i, v in enumerate(vals):
                lb = labels[i] if i < len(labels) else str(i + 1)
                pairs.append(f"{lb}={v}")
            if name or pairs:
                lines.append(f"{name}: " + "，".join(pairs) if name else "，".join(pairs))
    elif btype == "list":
        for it in block.get("items") or []:
            if not isinstance(it, dict):
                continue
            title = str(it.get("title") or "")
            subtitle = str(it.get("subtitle") or "")
            badge = str(it.get("badge") or "")
            line = f"- {title}"
            if badge:
                line += f" [{badge}]"
            if subtitle:
                line += f"：{subtitle}"
            lines.append(line)
    elif btype == "timeline":
        for it in block.get("items") or []:
            if not isinstance(it, dict):
                continue
            time_txt = str(it.get("time") or "")
            title = str(it.get("title") or "")
            desc = str(it.get("desc") or "")
            line = f"{time_txt} {title}".strip()
            if desc:
                line += f" - {desc}"
            lines.append(line)
    elif btype == "image":
        alt = block.get("alt")
        lines.append(f"[图片] {alt}" if alt else "[图片]")


def fallback_text(spec: Any) -> str:
    """从 spec 生成纯文本降级文本（题干/选项/表格等；不写答案）。"""
    if not isinstance(spec, dict):
        return ""
    blocks = spec.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        return ""
    root = blocks[0]
    if not isinstance(root, dict):
        return ""
    title = root.get("title")
    lines: List[str] = [f"【题目卡】{title}" if title else "【题目卡】"]
    for child in root.get("children") or []:
        if isinstance(child, dict):
            _append_fallback_block(child, lines)
    return "\n".join(lines).strip()


__all__ = ["validate_spec", "fallback_text", "SPEC_VERSION", "MAX_SPEC_BYTES", "MAX_NODES"]
