"""S8/c1 回归：清掉 ``localStorage.getItem('feclaw_jwt')`` 死门禁（A 类）。

背景（``notes/refactor/FRONTEND-CONTRACT.md`` §3.1 / §4.1 / §6-S8）：

- T18a 之后浏览器会话**只**在 HttpOnly cookie（``feclaw_jwt``）里，
  ``localStorage.feclaw_jwt`` 全仓库**没有任何写入方**；
- 页面拿这个死键当登录判据 ⇒ cookie 有效的用户被误判「未登录」；
- 拿它手拼 ``Authorization: Bearer <死值>`` 更糟：服务端 Bearer 优先于 cookie，
  于是 ``Bearer null`` / ``Bearer `` 会**盖掉**有效 cookie，请求必然 401。

这一层全是**静态**断言（不连库、不起服务、不发网络请求）：

1. S8 写范围内的 5 个文件不再出现对该键的读取；
2. ``scripts/check_frontend_contract.py`` 的 A 类（残留门禁）与 B 类（手拼 Bearer）
   在全仓库归零 —— 这两类的 22 个位置全部由本阶段清理；
3. 删除后各页的请求「只靠 cookie」：不再有手拼认证头，也没有残留的死判据分支。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# S8/c1 写范围（A 类 12 处全部落在这 5 个文件里）
S8_C1_FILES = [
    "routers/dashboard.py",
    "static/js/setup.js",
    "templates/admin_settings.html",
    "templates/agent_configure.html",
    "templates/settings.html",
]


_COMMENT_LINE = re.compile(r"^\s*(?://|/\*|\*|<!--|-->)")


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _code(rel_path: str) -> str:
    """去掉整行注释后的文本。

    删除点允许用注释写明「旧代码读的是哪个死键」，注释不是残留；
    但代码里不能再出现这些判据。
    """
    return "\n".join(
        line for line in _read(rel_path).splitlines() if not _COMMENT_LINE.match(line)
    )


def _checker_json() -> dict:
    script = os.path.join(ROOT, "scripts", "check_frontend_contract.py")
    proc = subprocess.run(
        [sys.executable, script, "--format", "json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# ======================================================================
# 1. 写范围内不再读死键
# ======================================================================

class TestNoLocalStorageJwtRead:
    def test_target_files_do_not_read_the_dead_key(self):
        for rel in S8_C1_FILES:
            text = _read(rel)
            assert "localStorage.getItem('feclaw_jwt')" not in text, rel
            assert 'localStorage.getItem("feclaw_jwt")' not in text, rel

    def test_target_files_do_not_remove_the_dead_key(self):
        """清理动作用 removeItem 也就没有必要了（该键不存在）。"""
        for rel in S8_C1_FILES:
            text = _read(rel)
            assert "localStorage.removeItem('feclaw_jwt')" not in text, rel


# ======================================================================
# 2. 静态检查脚本：A 类 / B 类归零
# ======================================================================

class TestContractCountersAreZero:
    def test_class_a_localstorage_gate_is_empty(self):
        findings = _checker_json()["findings"]
        assert findings["A"] == [], findings["A"]

    def test_class_b_handmade_bearer_is_empty(self):
        """B 类 10 处全部是「用同一个死键拼 Bearer」，与 A 类同源同点。"""
        findings = _checker_json()["findings"]
        assert findings["B"] == [], findings["B"]


# ======================================================================
# 3. 删完判据后，页面只靠 cookie（不留死分支/死头）
# ======================================================================

class TestDashboardGroupUsesCookieOnly:
    def test_group_page_has_no_token_gate(self):
        text = _code("routers/dashboard.py")
        assert "localStorage" not in text
        assert "getJwt" not in text
        assert "Authorization" not in text
        # 旧实现：读不到 token 就整页渲染「🔑 未登录」+ 调试信息，cookie 有效也进不去
        assert "debugInfo" not in text
        assert "请先登录。如果有登录信息" not in text

    def test_group_page_keeps_server_401_branch(self):
        """未登录仍要能看出来 —— 交给服务端 401，不靠前端自己判 token。"""
        text = _read("routers/dashboard.py")
        assert "resp.status === 401" in text
        assert "认证过期" in text


class TestSetupWizardUsesCookieOnly:
    def test_no_getjwt_helper_and_no_bearer_header(self):
        text = _read("static/js/setup.js")
        assert "function getJwt" not in text
        assert "'Authorization'" not in text
        assert "Bearer " not in text
        # 冷启动 token 仍走 query（服务端 Query(alias="token")），不在本轮删除
        assert "IS_COLD_START" in text
        assert "X-Setup-Token" in text

    def test_summary_view_does_not_build_bearer(self):
        text = _read("static/js/setup.js")
        assert "fetch('/setup/api/summary')" in text


class TestAdminSettingsUsesCookieOnly:
    def test_api_helper_sends_no_authorization(self):
        text = _code("templates/admin_settings.html")
        assert "function getJwt" not in text
        assert "Authorization" not in text
        assert "Bearer" not in text


class TestAgentConfigureUsesCookieOnly:
    def test_all_five_fetches_use_cookie(self):
        text = _code("templates/agent_configure.html")
        assert "Authorization" not in text
        assert "Bearer" not in text
        # 编辑器草稿仍用 localStorage（S4 范围，不动），所以只禁止该键
        assert "feclaw_jwt" not in text


class TestSettingsPageUsesCookieOnly:
    def test_change_password_has_no_bearer(self):
        text = _code("templates/settings.html")
        assert "Authorization" not in text
        assert "Bearer" not in text
        assert "/api/user/change-password" in text

    def test_platform_hint_is_removed_with_the_dead_key(self):
        """Platform 提示只由死键驱动（恒不显示），随死代码一起删除。"""
        text = _code("templates/settings.html")
        assert "platform-hint" not in text
        assert "auth_method" not in text
