"""S8/c2 回归：死静态资源 + 会话列表的「前缀当正文 / 裸插值」。

背景（``notes/refactor/FRONTEND-CONTRACT.md`` §3.9 / §3.16 / §3.22 / §6-S8）：

1. ``static/cos-js-sdk-v5.min.js``（160KB）自 S6 删掉前端 COS 直传/STS 探测后
   已无任何模板/脚本引用（S6 交接确认），属于死静态资源；
2. ``templates/agent_settings_main.html`` 的会话列表仍在用
   ``const topic = s.topic || '[web]'`` 把**渠道前缀当正文**，并且拼进 ``innerHTML``
   时**未转义**；S6 已在 ``/api/chat/sessions`` 返回 ``channel`` / ``topic_display``。

这一层全是静态断言（不连库、不起服务、不发网络请求）。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS_PAGE = "templates/agent_settings_main.html"
COS_SDK = "static/cos-js-sdk-v5.min.js"
_COMMENT_LINE = re.compile(r"^\s*(?://|/\*|\*|<!--|-->)")


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _code(rel_path: str) -> str:
    """去掉整行注释后的文本（注释里写明旧写法不算残留）。"""
    return "\n".join(
        line for line in _read(rel_path).splitlines() if not _COMMENT_LINE.match(line)
    )


# ======================================================================
# 1. 死静态资源：COS JS SDK 无消费者
# ======================================================================

class TestCosJsSdkRemoved:
    def test_file_is_gone(self):
        assert not os.path.exists(os.path.join(ROOT, COS_SDK)), (
            "static/cos-js-sdk-v5.min.js 已无引用，应删除"
        )

    def test_no_reference_left_in_frontend(self):
        """前端承载方（模板 / 独立脚本 / 路由内联页）不再引用该文件。

        只扫这三个目录：测试与 docs 里提到文件名属于「记录」，不是消费者。
        """
        proc = subprocess.run(
            ["git", "grep", "-n", "--", "cos-js-sdk-v5.min.js", "--", "templates", "static", "routers"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=ROOT,
        )
        # git grep 无命中 ⇒ 退出码 1；有命中 ⇒ 0
        assert proc.returncode == 1, proc.stdout


# ======================================================================
# 2. 会话列表：渲染服务端 topic_display，且不再裸插值
# ======================================================================

class TestSessionsRenderTopicDisplay:
    def test_uses_server_derived_topic_display(self):
        text = _code(SETTINGS_PAGE)
        assert "topic_display" in text
        # 旧写法：把 [web] 前缀当正文，且没有前缀时兜底成 '[web]'
        assert "s.topic || '[web]'" not in text
        assert "|| '[web]'" not in text

    def test_topic_is_written_through_text_content(self):
        """话题/正文改由 textContent 写入（不再把字符串拼进 innerHTML）。"""
        text = _code(SETTINGS_PAGE)
        assert "topicEl.textContent = " in text
        # 旧写法：'<div class="topic">' + topic  —— 未转义拼接
        assert not re.search(r"'<div class=\"topic\">'\s*\+", text)

    def test_session_id_is_not_interpolated_into_inline_handler(self):
        """归档按钮从 onclick 字符串拼接改为 addEventListener（避免属性注入）。"""
        text = _code(SETTINGS_PAGE)
        assert "onclick=\"archiveSession(" not in text
        assert "archiveSession(s.session_id)" in text

    def test_keeps_existing_markup_classes(self):
        """结构/样式类名不变（不改视觉）。"""
        text = _read(SETTINGS_PAGE)
        for cls in ("session-item", "info", "topic", "meta", "btn btn-danger btn-sm"):
            assert cls in text, cls
