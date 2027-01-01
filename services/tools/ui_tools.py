"""GenUI 交互卡片工具：render_ui。

模型只输出声明式 JSON（没有代码）；服务端校验白名单/schema/大小后生成卡片 id
并暂存到本轮 run 上下文，由渠道层发 SSE `event: ui` 并随 assistant 消息落库。
仅 web/mobile 渠道允许（微信等其他渠道没有渲染器）。
"""

import json
import logging
import secrets
from typing import Optional

from services.tool_registry import tool
from services.tools.base import AgentToolsServiceBase

logger = logging.getLogger(__name__)


_RENDER_UI_DESCRIPTION = (
    "在网页/移动端聊天中展示一张可交互的声明式卡片（题目卡/图表/列表）。"
    "需要可交互的题目卡、带选项和提交判分的答题卡、或结构化图表时使用；"
    "一次只出一个 card；卡片内容本身已经展示给用户，正文里不要再重复题目内容。"
    "JSON 结构：{\"v\":1,\"blocks\":[{\"type\":\"card\",\"title\":\"...\",\"children\":[...]}]}；"
    "可用组件：text(必填 text)、choice(必填 id, options[{value,label}]；非 survey 时必填 answer；可选 multiple/explanation/submitLabel/verdicts/survey)、"
    "button(必填 id, label, action{kind:\"send\", text}；可选 when:\"always\"|\"afterSubmit\")、"
    "image(必填 url)、divider、table(必填 headers, rows)、chart(必填 kind:\"bar\"|\"line\"|\"pie\", labels, series[{name,values}])、"
    "list(必填 items[{title,...}])、timeline(必填 items[{time,title,...}])。"
    "答题卡规则：凡是含 choice 的卡片，必须在 children 里再放一个 button（when:\"afterSubmit\"，"
    "label 如「继续下一题」，action 为 {kind:\"send\", text:\"继续下一题\"}）；"
    "必须用 afterSubmit 按钮承接下一步，不要只用文字叫用户打字回答。"
    "非判分选择（如年级/偏好调查）给 choice 加 survey:true，此时不需要 answer、提交不判分，"
    "选择确认后会自动把选项作为用户消息发出；survey 默认单选，submitLabel 默认「确认」。"
)


class UIToolsMixin(AgentToolsServiceBase):
    """GenUI 交互卡片工具 Mixin"""

    @tool(description=_RENDER_UI_DESCRIPTION, category="agent")
    def render_ui(self, spec: dict) -> str:
        """展示一张声明式交互卡片（题目卡/图表等）。

        什么时候用：需要可交互的题目卡、选项+提交即时判分、图表或结构化列表时；
        一次只出一个 card（blocks 根必须恰好一个 card）。题目文字放在 text 组件里，
        选项放 choice 组件里；调用成功后不要再在正文里把题目内容重复一遍。

        JSON 结构（spec）：
          {"v": 1, "blocks": [{"type": "card", "title": "...", "children": [...]}]}
        组件与必填字段：
          - text: text
          - choice: id, options[{value,label}], answer（可选 multiple/explanation/submitLabel/verdicts/survey；survey:true 时 answer 可省略）
          - button: id, label, action{kind:"send", text}（可选 when:"always"|"afterSubmit"）
          - image: url（仅 http(s):// 或站内 / 开头）
          - divider: 无
          - table: headers, rows
          - chart: kind:"bar"|"line"|"pie", labels, series[{name, values}]
          - list: items[{title, ...}]
          - timeline: items[{time, title, ...}]
        答题卡规则（重要）：凡是含 choice 的卡片，必须在 children 里再放一个 button
        （when:"afterSubmit"，label 如「继续下一题」，action {kind:"send", text:"继续下一题"}），
        由按钮承接下一步；不要只用正文文字叫用户打字作答。

        未知组件类型会导致整卡校验失败；非 survey 时 answer 必须是 options 里的 value。
        survey:true 表示非判分选择（如年级调查）：不填 answer、不判分，确认后自动发送所选项。

        :param spec: 完整的卡片 spec JSON 对象（见上方结构）
        :return: 成功时返回卡片 id 提示；校验失败返回 Error 文本供模型修正重试
        """
        channel = getattr(self, "channel", None)
        if channel not in ("web", "mobile"):
            return "Error: 当前渠道不支持交互卡片。"

        from services.genui_service import validate_spec, fallback_text

        parsed = spec
        if isinstance(parsed, str):
            try:
                parsed = json.loads(parsed)
            except (TypeError, ValueError):
                return "Error: 卡片不合规：spec 不是合法 JSON"

        ok, errors, normalized = validate_spec(parsed)
        if not ok or normalized is None:
            detail = "；".join(errors) if errors else "卡片校验失败"
            return f"Error: 卡片不合规：{detail}"

        ui_id = "u_" + secrets.token_hex(4)
        normalized["id"] = ui_id
        normalized["fallback"] = fallback_text(normalized)

        cards = getattr(self, "ui_cards", None)
        if not isinstance(cards, list):
            cards = []
            self.ui_cards = cards
        cards.append({"ui_id": ui_id, "spec": normalized})

        return f"已展示卡片（id={ui_id}）。不要在正文里重复题目内容。"
