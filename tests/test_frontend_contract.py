"""前端契约回归：S1（认证单一化）+ S5（真相与错误）+ S0（静态检查脚本）。

这一层全部是**静态/纯函数**断言，不起服务、不连库、不发网络请求：

1. S1：页面不再用 ``localStorage.feclaw_jwt`` 做登录判据，也不再手拼 Bearer；
   请求只靠 HttpOnly cookie，401 统一交给 ``Auth.fetch``。
2. S5：页面把「查不出来」显示成「—／加载失败」，保存成功后复位 dirty，
   搜索失败/空结果不再伪装成「✅ 搜索完成 (1条结果)」。
3. S0：``scripts/check_frontend_contract.py`` 的扫描逻辑本身有正/反例测试，
   并断言「已清理的页面」不再出现在残留清单里（脚本不是空跑）。

S8 之后 A 类（localStorage JWT 门禁）与 B 类（手拼 Bearer）已全仓库清零；
C 类（未加载安全渲染边界的裸插值）仍有已知残留，因此脚本的 ``--strict``
此时仍应报失败（见 ``test_strict_mode_fails_while_leftovers_exist``）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# S1 负责清理的页面（写范围：这 4 个模板 + routers/agent_config_ui.py 内联页）
S1_TEMPLATES = [
    "templates/agent_chat.html",
    "templates/agent_files.html",
    "templates/agent_settings_main.html",
    "templates/dashboard.html",
]


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _load_checker():
    path = os.path.join(ROOT, "scripts", "check_frontend_contract.py")
    spec = importlib.util.spec_from_file_location("feclaw_check_frontend_contract", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


# ======================================================================
# S1 —— 认证单一化（删判据、删手拼头，保留合法 Bearer 分支）
# ======================================================================

class TestS1AuthSingleSource:
    def test_s1_templates_do_not_read_localstorage_jwt(self):
        for rel in S1_TEMPLATES:
            text = _read(rel)
            assert "localStorage.getItem('feclaw_jwt')" not in text, rel
            assert 'localStorage.getItem("feclaw_jwt")' not in text, rel
            assert "localStorage.removeItem('feclaw_jwt')" not in text, rel

    def test_s1_templates_have_no_per_page_401_handling(self):
        """401 统一由 Auth.fetch 处理，页面不该各写一套跳转。"""
        for rel in S1_TEMPLATES:
            text = _read(rel)
            assert not re.search(r"status\s*===?\s*401", text), rel

    def test_s1_templates_send_no_authorization_header(self):
        for rel in S1_TEMPLATES:
            text = _read(rel)
            assert "Authorization" not in text, rel
            assert not re.search(r"Bearer\s*[\$\+'\"]", text), rel

    def test_s1_templates_keep_the_single_session_probe(self):
        for rel in S1_TEMPLATES:
            text = _read(rel)
            assert "Auth.checkAuthBeforeRender" in text, rel

    def test_dashboard_has_no_local_login_prompt_on_create(self):
        """创建 Agent 的「请先登录」判据随死键一起删除（401 由 Auth.fetch 兜）。"""
        text = _read("templates/dashboard.html")
        assert "请先登录" not in text
        assert "if (!token)" not in text

    def test_console_inline_pages_load_auth_js_and_use_cookie_session(self):
        text = _read("routers/agent_config_ui.py")
        # 三个内联页都要加载 auth.js（此前只加载 token-sync.js，没有统一探测）
        assert text.count('/static/js/auth.js') == 3
        assert "localStorage.getItem('feclaw_jwt')" not in text
        assert "localStorage.removeItem('feclaw_jwt')" not in text
        assert text.count("Auth.checkAuthBeforeRender(") == 3
        assert not re.search(r"Bearer\s*\$\{", text)

    def test_mobile_bearer_path_is_preserved(self):
        """不要为了去 localStorage 顺手删掉仍需要 Bearer 的合法分支。"""
        auth_js = _read("static/js/auth.js")
        assert "setMobileToken" in auth_js
        assert "getMobileToken" in auth_js
        # 浏览器页面（chat）只在**显式移动端 token** 存在时才把 token 放进 WS query
        chat = _read("templates/agent_chat.html")
        assert "Auth.getMobileToken" in chat
        assert "wsParams.set('token'" in chat


# ======================================================================
# S5 —— 真相与错误（前端半边）
# ======================================================================

class TestS5FrontendTruth:
    def test_admin_stats_cards_show_dash_instead_of_zero(self):
        text = _read("templates/admin_settings.html")
        assert "count_errors" in text
        assert "加载失败" in text
        # 失败态文案：数值位置显示「—」
        assert "'—'" in text
        # 不再把 null/undefined 直接 String() 成 "null"/"undefined"
        assert "value: d.user_count" not in text

    def test_llm_status_does_not_claim_probe_success(self):
        text = _read("templates/admin_settings.html")
        assert "key_configured" in text
        assert "probe_ok" in text
        assert "未探测" in text
        # 旧实现：字符串 'ok' 就算成功（`const ok = st === 'ok'`）+ 绿色 OK 文案
        assert "const ok = st === 'ok'" not in text
        assert "'OK'" not in text

    def test_search_failure_is_not_rendered_as_success(self):
        text = _read("templates/agent_configure.html")
        assert "data.ok === false" in text
        assert "0 条结果" in text
        # 失败必须走 catch 的 ❌ 分支，而不是继续拼 "✅ 搜索完成"
        assert "searchBubble.textContent = '❌ 搜索失败'" in text

    def test_file_save_resets_dirty_state(self):
        text = _read("templates/agent_files.html")
        assert "function markFileSaved(" in text
        # 保存成功路径必须复位 dirty，并清掉崩溃恢复草稿
        assert "markFileSaved(editingFile);" in text
        assert text.count("markFileSaved(editingFile);") == 2  # config 分支 + 普通分支
        assert "return true;" in text
        # saveAndClose 依据真实结果决定关闭还是重试
        assert "if (!ok)" in text


# ======================================================================
# S0 —— 静态检查脚本（扫描逻辑正/反例 + 端到端报告）
# ======================================================================

class TestS0FrontendContractScript:
    def test_scanner_flags_localstorage_gate(self):
        mod = _load_checker()
        assert mod.scan_a("const jwt = localStorage.getItem('feclaw_jwt');")
        # 注释里提到这个反例不算残留（否则文档没法写）
        assert mod.scan_a("// 旧代码：if (!localStorage.getItem('feclaw_jwt')) 跳登录") == []
        assert mod.scan_a(
            " * fetch(url, {Authorization: 'Bearer ' + localStorage.getItem('feclaw_jwt')})"
        ) == []

    def test_scanner_flags_handmade_bearer_but_allows_explicit_credentials(self):
        mod = _load_checker()
        assert mod.scan_b("headers: { 'Authorization': `Bearer ${token}` }")
        assert mod.scan_b("headers: { 'Authorization': 'Bearer ' + jwt }")
        # 出站第三方调用 / 显式移动端 token 是合法 Bearer
        assert mod.scan_b('headers={"Authorization": f"Bearer {api_key}"}') == []
        assert mod.scan_b("options.headers.set('Authorization', `Bearer ${mobileToken}`);") == []

    def test_scanner_flags_raw_interpolation_only_without_safe_boundary(self):
        mod = _load_checker()
        raw = "<html><body><script>el.innerHTML = `<b>${user.name}</b>`;</script></body></html>"
        assert mod.scan_c(raw)
        # 已加载安全渲染边界 ⇒ 不告警
        safe = "<script src=\"/static/js/safe-render.js\"></script>" + raw
        assert mod.scan_c(safe) == []
        # 已转义的插值 ⇒ 不告警
        escaped = "<html><body><script>el.innerHTML = `<b>${escapeHtml(name)}</b>`;</script></body></html>"
        assert mod.scan_c(escaped) == []

    def test_script_reports_only_known_remaining_positions(self):
        script = os.path.join(ROOT, "scripts", "check_frontend_contract.py")
        proc = subprocess.run(
            [sys.executable, script, "--format", "json"],
            capture_output=True, text=True, encoding="utf-8", cwd=ROOT,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        findings = data["findings"]
        files_a = {f["file"] for f in findings["A"]}
        files_b = {f["file"] for f in findings["B"]}

        # 本阶段已清理的页面不能再出现（否则 S1 没做完）
        for rel in S1_TEMPLATES:
            assert rel not in files_a, f"{rel} 仍有 localStorage JWT 门禁"
            assert rel not in files_b, f"{rel} 仍手拼 Bearer"
        assert "routers/agent_config_ui.py" not in files_a
        assert "routers/agent_config_ui.py" not in files_b

        # S8：A/B 两类已全仓库清零（死键判据 + 依赖它的手拼 Bearer 全部删除）
        assert findings["A"] == [], findings["A"]
        assert findings["B"] == [], findings["B"]
        # C 类仍有已知残留 ⇒ 脚本确实读到了文件，而不是空跑
        assert findings["C"], "C 类残留为空 ⇒ 脚本可能空跑"
        assert any(item["file"].endswith(".html") for item in findings["C"])
        # 清单里每条都带可定位信息
        for key in ("A", "B", "C"):
            for item in findings[key]:
                assert item["file"].endswith((".html", ".js", ".py"))
                assert isinstance(item["line"], int) and item["line"] >= 1

    def test_strict_mode_fails_while_leftovers_exist(self):
        script = os.path.join(ROOT, "scripts", "check_frontend_contract.py")
        proc = subprocess.run(
            [sys.executable, script, "--strict"],
            capture_output=True, text=True, encoding="utf-8", cwd=ROOT,
        )
        # C 类仍有已知残留（渲染边界是后续阶段的事）⇒ --strict 必须报失败
        assert proc.returncode == 1
        assert "合计: A=" in proc.stdout
