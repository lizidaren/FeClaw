"""P0 回归锁定：agent_files.html 的两条「静默数据损坏」路径（E2E-6 实测）。

D-1：PDF 被当文本预览 → 不改内容点「保存」就损坏文件
------------------------------------------------------
``getFileCategory()`` 不认识 PDF，默认落 ``'text'``；``openTextFile()`` 用
``response.text()`` 把 ``/api/file/raw`` 的原始字节按 UTF-8 解码成含 U+FFFD 的
乱码串塞进编辑器；保存时又按 UTF-8 重新编码 PUT 回 ``/api/file`` —— 实测
632B → 640B、sha 改变。后端其实早已在 ``GET /api/file`` 里返回 ``binary=true``，
前端根本没看。

D-2：``config/`` 预览 400 后「保存」把配置清空
----------------------------------------------
单站点模式（``/agent/{hash}/files``，Host 无子域）下 ``fetchVFSFile()`` 漏传
``agent_hash`` ⇒ ``GET /api/file`` 400「Invalid agent hash from domain」⇒ 配置
弹窗空白，但「保存」仍可点 ⇒ 一键把 ``config/deep_thinking`` 从 ``False`` 清成 ``""``。

本文件锁四层：

1. 分类：PDF / Office / 压缩包等必须是 ``binary``（只读预览，绝不进文本编辑器）；
2. 预览：二进制 / 非法 UTF-8 内容不渲染为文本（编辑器里不得出现 U+FFFD）；
3. 保存：二进制保存被拒、加载失败（空白）保存被拒、且**字节 sha 不变**；
4. config：``fetchVFSFile`` 必须带 ``agent_hash``；预览成功才允许保存；往返不改值。

前端行为用 node 假 DOM 真跑模板里的函数（不是断言源码字符串），基线会红。
真实浏览器（Playwright/Edge）本轮未跑，报告里明确标 UNVERIFIED。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from config import settings
from main import app

import routers.feclaw_domain as domain

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE_REL = "templates/agent_files.html"

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE, reason="需要 node 执行 DOM 级行为测试")


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _slice(source: str, start: str, end: str) -> str:
    i = source.index(start)
    j = source.index(end, i)
    assert j > i
    return source[i:j]


# ======================================================================
# 模板内联 JS → 可在 node 里真跑的 function factory
# ======================================================================

_FACTORY_HEAD = r"""
module.exports = function (deps) {
  const document = deps.document;
  const fetch = deps.fetch;
  const alert = deps.alert;
  const localStorage = deps.localStorage;
  const TextDecoder = deps.TextDecoder;
  const escapeAttr = deps.escapeAttr;
  var agentHash = deps.agentHash;
  var STORAGE_CAPABILITIES = deps.capabilities;
  var dirtyFile = false, lsTimer = null, LS_PREFIX = 'fclw_', editingFile = null, editor = null;
  var pendingDraftPath = null;
  var currentMode = 'edit', currentFileType = 'text', currentPath = '';
  var __editorCalls = deps.editorCalls;
  var __alerts = deps.alerts;
  var __closed = 0, __loads = 0, __markSaved = [];
"""

_FACTORY_TAIL = r"""
  // --- 测试替身：只替换与本次回归无关的副作用（CodeMirror / 收尾刷新）---
  function initEditor(content, mode) {
    __editorCalls.push({ content: content == null ? null : String(content), mode: mode || null });
    editor = {
      getValue: function () { return content == null ? '' : String(content); },
      setValue: function (v) { content = v; },
      setOption: function () {},
      refresh: function () {},
      getTextArea: function () { return document.getElementById('editorContainer'); },
      toTextArea: function () {}
    };
  }
  function closeModal() { __closed += 1; }
  function closeModalDirect() { __closed += 1; }
  function loadFiles() { __loads += 1; }
  function markFileSaved(p) { __markSaved.push(p); dirtyFile = false; }
  function checkUnsavedDraft() { return Promise.resolve(false); }

  return {
    openFile: openFile,
    openTextFile: openTextFile,
    openConfigFile: openConfigFile,
    saveFile: saveFile,
    getFileCategory: getFileCategory,
    setEditingFile: function (p) { editingFile = p; },
    state: function () {
      return {
        editingFile: editingFile,
        currentFileType: currentFileType,
        dirtyFile: dirtyFile,
        btnSaveDisabled: !!(deps.elements['btnSave'] && deps.elements['btnSave'].disabled),
        editorCalls: __editorCalls,
        alerts: __alerts,
        closed: __closed,
        loads: __loads,
        markSaved: __markSaved,
        saveBlockReason: (typeof saveBlockReason === 'undefined' ? null : saveBlockReason)
      };
    }
  };
};
"""


def _factory_source() -> str:
    tpl = _read(TEMPLATE_REL)
    vfs = _slice(tpl, "// --- VFS API ---", "async function uploadBinaryFile(")
    files = _slice(tpl, "// --- 文件类型检测 ---", "// --- 新建文件 ---")
    return _FACTORY_HEAD + "\n/* ==== VFS helpers ==== */\n" + vfs \
        + "\n/* ==== classify / preview / save ==== */\n" + files + _FACTORY_TAIL


_NODE_HARNESS = r"""
'use strict';
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const factory = require(path.join(__dirname, 'factory.js'));

const cfg = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const alerts = [];
const editorCalls = [];
const elements = {};
const widgetHtml = {};

// 真实页面里存在的元素 id（getElementById 对不存在的 id 返回 null ——
// 这条必须复刻：基线 config 预览失败时页面上根本没有 configBoolToggle）
const PRESENT_IDS = [
  'agentHash', 'fileList', 'editModal', 'editFileName', 'editorContainer',
  'imagePreview', 'imagePreviewImg', 'markdownPreview', 'mediaPreview',
  'unsupportedPreview', 'configEditor', 'configKeyDisplay', 'configDesc',
  'configTypeWidget', 'configValueEdit', 'configMeta', 'modalActions', 'btnSave',
  'modeToggleBtn', 'editorPaneHeader', 'btnNewFile', 'btnNewDir', 'btnUpload',
  'readonlyBadge', 'configInfoBadge', 'breadcrumb', 'dotMenuPanel',
  'dotMenuFileName', 'dotMenuMeta', 'dotMenuDownload', 'dotMenuDelete',
  'uploadProgress', 'fileUploadInput', 'newFileOverlay', 'newFileNameInput',
  'newFileDialogTitle', 'btnNewFileConfirm', 'draftOverlay', 'draftOverlayMsg',
  'unsavedOverlay'
];

function makeElement(id) {
  return {
    id: id,
    value: '',
    checked: false,
    textContent: '',
    title: '',
    disabled: false,
    type: '',
    style: {},
    _html: '',
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); }
    },
    appendChild() {},
    addEventListener() {},
    getBoundingClientRect() { return { right: 0, bottom: 0, top: 0 }; }
  };
}

function unescapeAttr(s) {
  return String(s)
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&');
}

// 复刻浏览器：configTypeWidget.innerHTML = '<input id="configBoolToggle" checked ...>'
// 之后 document.getElementById('configBoolToggle') 必须拿得到那个控件。
function installWidget(el) {
  Object.defineProperty(el, 'innerHTML', {
    configurable: true,
    get() { return el._html; },
    set(v) {
      el._html = String(v == null ? '' : v);
      if (el._html.indexOf('configBoolToggle') !== -1) {
        elements['configBoolToggle'] = {
          id: 'configBoolToggle',
          type: 'checkbox',
          checked: /<input[^>]*\bchecked\b/.test(el._html)
        };
      } else {
        delete elements['configBoolToggle'];
      }
      if (el._html.indexOf('configNumberInput') !== -1) {
        const m = /value="([^"]*)"/.exec(el._html);
        elements['configNumberInput'] = {
          id: 'configNumberInput',
          type: 'number',
          value: m ? unescapeAttr(m[1]) : ''
        };
      } else {
        delete elements['configNumberInput'];
      }
      widgetHtml[el.id] = el._html;
    }
  });
}

const widgetEl = makeElement('configTypeWidget');
elements['configTypeWidget'] = widgetEl;
installWidget(widgetEl);
PRESENT_IDS.forEach((id) => {
  if (!elements[id]) elements[id] = makeElement(id);
});

function getElementById(id) {
  return Object.prototype.hasOwnProperty.call(elements, id) ? elements[id] : null;
}

const querySelectorElements = {};
const documentStub = {
  getElementById: getElementById,
  querySelector(sel) {
    if (!querySelectorElements[sel]) querySelectorElements[sel] = makeElement('__qs__' + sel);
    return querySelectorElements[sel];
  },
  querySelectorAll() { return []; },
  addEventListener() {},
  createElement(tag) { return makeElement('__new__' + tag); },
  createTextNode(t) { return { nodeValue: t }; },
  body: makeElement('body')
};

const localStorageStub = {
  _d: {},
  getItem(k) { return Object.prototype.hasOwnProperty.call(this._d, k) ? this._d[k] : null; },
  setItem(k, v) { this._d[k] = String(v); },
  removeItem(k) { delete this._d[k]; }
};

const payload = cfg.payloadPath ? fs.readFileSync(cfg.payloadPath) : null;
const expectedSha = payload ? crypto.createHash('sha256').update(payload).digest('hex') : null;

const store = {
  sha: expectedSha,
  size: payload ? payload.length : null,
  value: cfg.initialValue === undefined ? null : cfg.initialValue,
  writes: []
};

const requests = [];

function makeRes(opts) {
  const status = opts.status === undefined ? 200 : opts.status;
  const buf = opts.bytes !== undefined ? opts.bytes : Buffer.from(opts.text || '', 'utf8');
  return {
    ok: status >= 200 && status < 300,
    status: status,
    text: async function () { return buf.toString('utf8'); },
    arrayBuffer: async function () {
      const ab = new ArrayBuffer(buf.length);
      new Uint8Array(ab).set(buf);
      return ab;
    },
    json: async function () {
      if (opts.json !== undefined) return opts.json;
      return JSON.parse(buf.toString('utf8'));
    }
  };
}

async function fetchMock(url, opts) {
  const method = (opts && opts.method) || 'GET';
  const u = String(url);
  requests.push({
    url: u,
    method: method,
    body: opts && opts.body !== undefined ? String(opts.body) : null
  });
  const parsed = new URL(u, 'http://single-site.local');
  const p = parsed.pathname;
  const q = parsed.searchParams;

  if (cfg.scenario === 'pdf' || cfg.scenario === 'pdf_forced' || cfg.scenario === 'text') {
    if (method === 'GET' && p === '/api/file/raw') {
      return makeRes({ status: 200, bytes: payload });
    }
    if (method === 'PUT' && p === '/api/file') {
      const body = JSON.parse(opts.body);
      const written = Buffer.from(String(body.content == null ? '' : body.content), 'utf8');
      store.sha = crypto.createHash('sha256').update(written).digest('hex');
      store.size = written.length;
      store.writes.push(written.length);
      return makeRes({ status: 200, json: { status: 'success', size: written.length } });
    }
  }

  if (cfg.scenario === 'config' || cfg.scenario === 'config500' || cfg.scenario === 'config_toggle') {
    if (method === 'GET' && p === '/api/file') {
      if (!q.get('agent_hash')) {
        // 单站点模式：Host 无子域 ⇒ 后端解析不出 hash，正是 E2E-6 的 400
        return makeRes({ status: 400, json: { detail: 'Invalid agent hash from domain' } });
      }
      if (cfg.scenario === 'config500') {
        return makeRes({ status: 500, json: { detail: 'boom' } });
      }
      return makeRes({
        status: 200,
        json: {
          path: q.get('path'),
          content: store.value,
          size: Buffer.byteLength(store.value, 'utf8'),
          binary: false
        }
      });
    }
    if (method === 'PUT' && p === '/api/file') {
      const body = JSON.parse(opts.body);
      store.value = String(body.content == null ? '' : body.content);
      store.writes.push(store.value);
      return makeRes({ status: 200, json: { status: 'success' } });
    }
  }

  throw new Error('unexpected request: ' + method + ' ' + u);
}

const api = factory({
  document: documentStub,
  fetch: fetchMock,
  alert: function (m) { alerts.push(String(m)); },
  localStorage: localStorageStub,
  TextDecoder: TextDecoder,
  escapeAttr: function (s) {
    return String(s).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  },
  agentHash: 'abcd1234',
  capabilities: { direct_upload: false, signed_url: false, server_proxy: true },
  editorCalls: editorCalls,
  alerts: alerts,
  elements: elements
});

(async () => {
  try {
    if (cfg.scenario !== 'categories') {
      if (cfg.scenario === 'pdf_forced') {
        api.setEditingFile(cfg.path);
        await api.openTextFile(cfg.rawUrl, cfg.path);
      } else {
        await api.openFile(cfg.path);
      }
    }
    let saved = null;
    if (cfg.save) {
      if (cfg.scenario === 'config_toggle' && elements['configBoolToggle']) {
        elements['configBoolToggle'].checked = true;
      }
      saved = await api.saveFile();
    }
    const st = api.state();
    st.saved = saved;
    st.requests = requests;
    st.store = store;
    st.expectedSha = expectedSha;
    st.categories = cfg.paths
      ? cfg.paths.map((p) => [p, api.getFileCategory(p)])
      : null;
    st.widgetHtml = widgetHtml;
    console.log(JSON.stringify(st));
  } catch (e) {
    console.log(JSON.stringify({ harnessError: String((e && e.stack) || e) }));
    process.exit(3);
  }
})();
"""


def _run_frontend(tmp_path, **cfg) -> dict:
    (tmp_path / "factory.js").write_text(_factory_source(), encoding="utf-8")
    (tmp_path / "harness.js").write_text(_NODE_HARNESS, encoding="utf-8")
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(tmp_path / "harness.js"), str(cfg_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, "node 失败：\nSTDOUT:\n%s\nSTDERR:\n%s" % (proc.stdout, proc.stderr)
    out = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1]
    data = json.loads(out)
    assert "harnessError" not in data, data["harnessError"]
    return data


def _payload_path(tmp_path, data: bytes):
    p = tmp_path / "payload.bin"
    p.write_bytes(data)
    return str(p)


def _pdf_payload() -> bytes:
    """632 字节的 PDF 样例：非 ASCII 0x80–0xFF 字节保证「按 UTF-8 解码」必然损坏。"""
    head = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Type /Catalog >>\nendobj\nstream\n"
    body = head + bytes(range(0x80, 0x100)) + b"\nendstream\n"
    assert len(body) <= 632
    return body + b" " * (632 - len(body))


PDF = _pdf_payload()


# ======================================================================
# fixture / helpers（与既有 P0 文件测试同口径）
# ======================================================================

@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def _open_registration(monkeypatch):
    monkeypatch.setattr(settings, "OAUTH_ENABLED", False)
    monkeypatch.setattr(settings, "REGISTRATION_MODE", "open")
    monkeypatch.setattr(settings, "REGISTRATION_INVITE_CODE", "")


@pytest.fixture(autouse=True)
def _reset_limiters():
    from services import rate_limiter as rl

    for limiter in (rl.login_limiter, rl.login_ip_limiter, rl.register_limiter):
        limiter.clear()
    yield


def _register_and_login(client: TestClient, username: str) -> None:
    r = client.post("/api/user/register", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    r = client.post("/api/user/login", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    csrf = (r.json() or {}).get("csrf_token") or client.cookies.get("feclaw_csrf")
    if csrf:
        client.headers["X-CSRF-Token"] = csrf


def _create_agent(client: TestClient, name: str) -> dict:
    r = client.post("/api/console/agents", json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["agent"]


def _local_backend(tmp_path):
    from services.local_storage import LocalStorage

    return LocalStorage(
        root_dir=str(tmp_path / "p0-bin-storage"),
        public_root=str(tmp_path / "p0-bin-public"),
    )


def _seed_config(real_db, agent_hash: str, key: str, value: str) -> None:
    from models.database import AgentConfig

    db = real_db()
    try:
        db.add(AgentConfig(
            key=f"agents/{agent_hash}/{key}",
            value=value,
            agent_hash=agent_hash,
            permission="readwrite",
        ))
        db.commit()
    finally:
        db.close()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ======================================================================
# 1. 分类：PDF / Office / 压缩包必须是 binary（不落 text）
# ======================================================================

@needs_node
class TestBinaryClassification:
    def test_pdf_and_other_binaries_are_not_text(self, tmp_path):
        """``getFileCategory()`` 必须把 PDF / Office / 压缩包判成 binary。

        基线：``getFileCategory('report.pdf') == 'text'`` ⇒ 走文本预览 + 文本保存。
        """
        paths = [
            "workspace/report.pdf",
            "workspace/paper.PDF",
            "workspace/spec.docx",
            "workspace/sheet.xlsx",
            "workspace/deck.pptx",
            "workspace/bundle.zip",
            "workspace/photo.png",
            "workspace/notes.md",
            "workspace/run.txt",
            "workspace/deep_thinking",
        ]
        out = _run_frontend(tmp_path, scenario="categories", paths=paths)
        got = dict(out["categories"])

        assert got["workspace/report.pdf"] == "binary"
        assert got["workspace/paper.PDF"] == "binary", "扩展名大小写不敏感"
        assert got["workspace/spec.docx"] == "binary"
        assert got["workspace/sheet.xlsx"] == "binary"
        assert got["workspace/deck.pptx"] == "binary"
        assert got["workspace/bundle.zip"] == "binary"
        # 既有分类不能回归
        assert got["workspace/photo.png"] == "image"
        assert got["workspace/notes.md"] == "markdown"
        assert got["workspace/run.txt"] == "text"
        assert got["workspace/deep_thinking"] == "text"


# ======================================================================
# 2. 预览：PDF 绝不渲染为文本（编辑器里不得出现 U+FFFD）
# ======================================================================

@needs_node
class TestBinaryPreviewIsNotText:
    def test_pdf_preview_does_not_render_utf8_replacement_chars(self, tmp_path):
        """PDF 只读预览，编辑器根本不该被初始化成乱码文本。

        基线：``response.text()`` 把 PDF 字节解码成含 U+FFFD 的串塞进 CodeMirror。
        """
        out = _run_frontend(
            tmp_path,
            scenario="pdf",
            path="workspace/report.pdf",
            payloadPath=_payload_path(tmp_path, PDF),
            save=False,
        )
        assert out["currentFileType"] == "binary"
        for call in out["editorCalls"]:
            assert call["content"] is None or "\ufffd" not in call["content"], (
                "PDF 内容被解码成含 U+FFFD 的乱码进了编辑器：%r" % (call["content"][:80],)
            )
        assert out["editorCalls"] == [], "二进制文件不应初始化文本编辑器"

    def test_invalid_utf8_text_file_is_not_rendered_as_text(self, tmp_path):
        """无二进制扩展名但字节不是合法 UTF-8（如 GBK）⇒ 一律只读，不回写。"""
        gbk = "中文内容".encode("gbk") * 8
        out = _run_frontend(
            tmp_path,
            scenario="text",
            path="workspace/legacy.txt",
            payloadPath=_payload_path(tmp_path, gbk),
            save=False,
        )
        for call in out["editorCalls"]:
            assert call["content"] is None or "\ufffd" not in call["content"], (
                "非 UTF-8 文本被解码成乱码进了编辑器：%r" % (call["content"][:80],)
            )


# ======================================================================
# 3. 保存：PDF 保存被拒 / 误入编辑器也拒绝 / 字节 sha 不变
# ======================================================================

@needs_node
class TestBinarySaveIsRefused:
    def test_pdf_resave_does_not_change_bytes(self, tmp_path):
        """打开 PDF → 直接点保存 ⇒ 必须被拒，且服务端字节一个都不变。

        基线（E2E-6）：632B → 640B、sha 改变 —— 这就是静默数据损坏。
        """
        out = _run_frontend(
            tmp_path,
            scenario="pdf",
            path="workspace/report.pdf",
            payloadPath=_payload_path(tmp_path, PDF),
            save=True,
        )
        assert out["saved"] is False, "PDF 文本保存必须被拒绝"
        assert out["store"]["writes"] == [], "PDF 不应发出任何文本 PUT"
        assert out["store"]["size"] == len(PDF), (
            "PDF 字节数被改变：%s → %s" % (len(PDF), out["store"]["size"])
        )
        assert out["store"]["sha"] == _sha256(PDF), "PDF 内容 sha 改变（静默损坏）"

    def test_binary_forced_into_text_editor_still_refuses_to_save(self, tmp_path):
        """即使绕过分类把 PDF 塞进文本编辑器，``saveFile()`` 也必须拒绝写回。"""
        raw_url = "/api/file/raw?path=" + "workspace%2Freport.pdf" + "&agent_hash=abcd1234"
        out = _run_frontend(
            tmp_path,
            scenario="pdf_forced",
            path="workspace/report.pdf",
            rawUrl=raw_url,
            payloadPath=_payload_path(tmp_path, PDF),
            save=True,
        )
        assert out["saved"] is False
        assert out["store"]["writes"] == []
        assert out["store"]["sha"] == _sha256(PDF)

    def test_plain_utf8_text_still_saves_roundtrip(self, tmp_path):
        """正对照：普通 UTF-8 文本「不改内容点保存」仍必须成功且字节不变。

        否则守卫就是把正常保存也一起挡了（假绿）。
        """
        text = "hello 世界\nline2\n"
        out = _run_frontend(
            tmp_path,
            scenario="text",
            path="workspace/note.txt",
            payloadPath=_payload_path(tmp_path, text.encode("utf-8")),
            save=True,
        )
        assert out["currentFileType"] == "text"
        assert out["saved"] is True, "普通文本保存被误拦：%r" % (out["alerts"],)
        assert out["store"]["writes"] == [len(text.encode("utf-8"))]
        assert out["store"]["sha"] == _sha256(text.encode("utf-8"))
        assert out["editorCalls"][0]["content"] == text


# ======================================================================
# 4. config：fetchVFSFile 带 agent_hash / 失败禁用保存 / 往返不改值
# ======================================================================

class TestFetchVFSFileCarriesAgentHash:
    def test_fetch_vfs_file_url_includes_agent_hash(self):
        """静态断言：``fetchVFSFile`` 的 URL 必须拼上由 agentHash 构造的 query。

        与删除修复（test_p0_files_delete.py）同一模式；漏传即单站点模式 400。
        """
        src = _read(TEMPLATE_REL)
        start = src.index("async function fetchVFSFile(")
        end = src.index("\n        }\n", start) + len("\n        }")
        body = src[start:end]

        assert "agent_hash" in body, "fetchVFSFile 仍不带 agent_hash：\n" + body
        m = re.search(r"fetch\(\s*['\"]/api/file\?path=['\"]\s*\+\s*encodeURIComponent\(path\)\s*\+\s*([A-Za-z_$][\w$]*)", body)
        assert m, "fetchVFSFile 的 URL 仍然只有 path：\n" + body
        hash_var = re.escape(m.group(1))
        assert re.search(r"%s\s*=\s*agentHash\s*\?" % hash_var, body), (
            "拼进 URL 的 %r 不是由 agentHash 构造的：\n%s" % (m.group(1), body)
        )
        assert "encodeURIComponent(agentHash)" in body


@needs_node
class TestConfigPreviewGuard:
    def test_config_preview_success_loads_value_and_enables_save(self, tmp_path):
        """带 agent_hash ⇒ 200；值加载成功后才允许保存（预览不是空白）。"""
        out = _run_frontend(
            tmp_path,
            scenario="config",
            path="config/deep_thinking",
            initialValue="False",
            save=False,
        )
        assert out["alerts"] == [], "预览不应失败：%r" % (out["alerts"],)
        gets = [r for r in out["requests"] if r["method"] == "GET"]
        assert gets, "没有发出预览请求"
        assert "agent_hash=abcd1234" in gets[0]["url"], gets[0]["url"]
        assert out["btnSaveDisabled"] is False, "加载成功后保存必须可用"

    def test_config_preview_failure_disables_save_and_keeps_value(self, tmp_path):
        """预览失败（500）⇒ 空白内容不可保存；一键保存不得把值清空。

        基线（E2E-6）：400 → 空白弹窗 → 点保存 → ``False`` 被写成 ``""``。
        """
        out = _run_frontend(
            tmp_path,
            scenario="config500",
            path="config/deep_thinking",
            initialValue="False",
            save=True,
        )
        assert out["btnSaveDisabled"] is True, "预览失败后「保存」必须禁用"
        assert out["saved"] is False, "预览失败时保存必须被拒"
        assert out["store"]["writes"] == [], "预览失败时不得发出 PUT"
        assert out["store"]["value"] == "False", (
            "配置值被清空/改写：%r" % (out["store"]["value"],)
        )
        assert any("加载配置失败" in a or "已阻止保存" in a for a in out["alerts"])

    def test_config_roundtrip_save_keeps_original_value(self, tmp_path):
        """打开就保存（未改动）⇒ 原样回写 ``False``，不做 bool 归一化。"""
        out = _run_frontend(
            tmp_path,
            scenario="config",
            path="config/deep_thinking",
            initialValue="False",
            save=True,
        )
        assert out["saved"] is True, "配置保存应成功：%r" % (out["alerts"],)
        puts = [r for r in out["requests"] if r["method"] == "PUT"]
        assert len(puts) == 1, puts
        assert json.loads(puts[0]["body"])["content"] == "False"
        assert out["store"]["value"] == "False"

    def test_config_toggle_change_is_persisted(self, tmp_path):
        """正对照：真的把开关打开 ⇒ 写入 true（守卫不能把正常修改也挡住）。"""
        out = _run_frontend(
            tmp_path,
            scenario="config_toggle",
            path="config/deep_thinking",
            initialValue="False",
            save=True,
        )
        assert out["saved"] is True, "配置保存应成功：%r" % (out["alerts"],)
        assert out["store"]["value"] == "true"


# ======================================================================
# 5. 后端契约（后端逻辑不变，锁定根因与 API 层往返）
# ======================================================================

class TestBackendConfigContract:
    def test_config_preview_without_agent_hash_is_400(self, real_db, client, tmp_path, monkeypatch):
        """单站点模式必须靠 query 的 agent_hash：漏传即 400（前端 bug 的根因）。"""
        _register_and_login(client, "p0cfg0")
        agent = _create_agent(client, "p0-config-agent")
        _seed_config(real_db, agent["hash"], "deep_thinking", "False")
        monkeypatch.setattr(domain, "s", lambda *args, **kwargs: _local_backend(tmp_path))

        r0 = client.get("/api/file", params={"path": "config/deep_thinking"})
        assert r0.status_code == 400, r0.text
        assert "agent hash" in r0.json()["detail"].lower()

        r1 = client.get("/api/file", params={"path": "config/deep_thinking", "agent_hash": agent["hash"]})
        assert r1.status_code == 200, r1.text
        assert r1.json()["content"] == "False"
        assert r1.json()["binary"] is False

    def test_config_put_roundtrip_keeps_value(self, real_db, client, tmp_path, monkeypatch):
        """GET 到的值原样 PUT 回去 ⇒ 再 GET 仍是原值（API 层往返不改值）。"""
        _register_and_login(client, "p0cfg1")
        agent = _create_agent(client, "p0-config-agent2")
        _seed_config(real_db, agent["hash"], "deep_thinking", "False")
        monkeypatch.setattr(domain, "s", lambda *args, **kwargs: _local_backend(tmp_path))

        before = client.get("/api/file", params={"path": "config/deep_thinking", "agent_hash": agent["hash"]})
        assert before.status_code == 200, before.text
        value = before.json()["content"]

        put = client.put(
            "/api/file",
            params={"path": "config/deep_thinking", "agent_hash": agent["hash"]},
            json={"content": value},
        )
        assert put.status_code == 200, put.text

        after = client.get("/api/file", params={"path": "config/deep_thinking", "agent_hash": agent["hash"]})
        assert after.status_code == 200, after.text
        assert after.json()["content"] == value == "False"


class TestBackendPdfContract:
    def test_get_file_reports_pdf_as_binary_base64(self, real_db, client, tmp_path, monkeypatch):
        """后端早已返回 ``binary=true`` + base64 —— 前端此前完全没看这个字段。"""
        _register_and_login(client, "p0pdf0")
        agent = _create_agent(client, "p0-pdf-agent")
        store = _local_backend(tmp_path)
        store.put_object(f"feclaw/agents/{agent['hash']}/workspace/report.pdf", PDF)
        monkeypatch.setattr(domain, "s", lambda *args, **kwargs: store)

        r = client.get("/api/file", params={"path": "workspace/report.pdf", "agent_hash": agent["hash"]})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["binary"] is True
        assert data["size"] == len(PDF)
        assert _sha256(base64.b64decode(data["content"])) == _sha256(PDF)
