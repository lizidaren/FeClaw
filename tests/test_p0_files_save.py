"""P0 回归锁定：agent_files.html「保存」后必须恢复弹窗按钮。

实测（2026-12-06）：任何一次成功「保存」后 ``.unsaved-actions`` 的 5 个按钮全部
``disabled=true``，再编辑触发未保存弹窗时「保存/不保存/取消」真鼠标点击无反应，
文案停在「保存中…」，只能刷新页面。

根因：``saveAndClose()`` 只 disable 不恢复（只有 ``if (!ok)`` 失败分支复位）；
且全局选择器把草稿恢复框（继续编辑/放弃草稿）的按钮一起 disable，并把文档序
第一个 ``.btn-save-close``（草稿框「继续编辑」）当成保存按钮改文案。

本文件锁两件事：

1. 复位逻辑必须挂在 ``finally``（成功路径也走）；
2. DOM 级行为：成功/失败两条路径跑完，按钮 ``disabled`` 全部恢复、文案复位。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE_REL = "templates/agent_files.html"


def _read(rel_path: str) -> str:
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fh:
        return fh.read()


def _function_body(source: str, signature: str) -> str:
    """从模板内联 JS 里截出一个顶层函数（脚本顶层缩进固定 8 空格）。"""
    start = source.index(signature)
    end = source.index("\n        }\n", start) + len("\n        }")
    return source[start:end]


# ======================================================================
# 3. 保存后按钮状态：成功/失败都必须恢复 disabled=false、文案复位
# ======================================================================

class TestSaveAndCloseButtonState:
    def test_save_and_close_restores_buttons_in_finally(self):
        """静态断言：复位逻辑必须挂在 finally（成功路径也要走）。

        此前只有 ``if (!ok)`` 分支复位，成功保存后 5 个按钮永久 disabled，
        再编辑触发弹窗时「保存/不保存/取消」全部点不动，只能刷新页面。
        """
        body = _function_body(_read(TEMPLATE_REL), "function saveAndClose(")
        assert ".finally(" in body, "saveAndClose 没有 finally 兜底，成功路径会漏掉复位：\n" + body
        assert "disabled = false" in body
        assert "保存中…" in body
        assert re.search(r"textContent\s*=\s*['\"]保存['\"]", body)

    @pytest.mark.skipif(not shutil.which("node"), reason="需要 node 执行 DOM 级行为测试")
    def test_save_and_close_reenables_buttons_after_success_and_failure(self, tmp_path):
        """DOM 级行为测试：用假 DOM 真跑 ``saveAndClose``，按真实文档序建模。

        真实页面里 ``.unsaved-actions`` 属于两个弹窗（草稿框 2 个 + 未保存框 3 个）：
        ``document.querySelectorAll('.unsaved-actions button')`` 返回 5 个，
        ``document.querySelector('.unsaved-actions .btn-save-close')`` 命中的是
        **草稿框**的「继续编辑」（文档序第一个），不是「保存」。
        """
        fn_source = _function_body(_read(TEMPLATE_REL), "function saveAndClose(")
        fn_path = tmp_path / "save_and_close.js"
        fn_path.write_text(fn_source, encoding="utf-8")
        harness = tmp_path / "harness.js"
        harness.write_text(_HARNESS_JS, encoding="utf-8")

        proc = subprocess.run(
            [shutil.which("node"), str(harness), str(fn_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.returncode == 0, (
            "saveAndClose 行为不符：\nSTDOUT:\n%s\nSTDERR:\n%s"
            % (proc.stdout, proc.stderr)
        )
        assert "OK" in proc.stdout


_HARNESS_JS = r"""
'use strict';
const fs = require('fs');

const src = fs.readFileSync(process.argv[2], 'utf8');

// 真实 DOM 顺序：草稿确认框在前，未保存确认框在后。
const draftSave = { disabled: false, textContent: '继续编辑' };
const draftDiscard = { disabled: false, textContent: '放弃草稿' };
const saveBtn = { disabled: false, textContent: '保存' };
const discardBtn = { disabled: false, textContent: '不保存' };
const cancelBtn = { disabled: false, textContent: '取消' };
const allButtons = [draftSave, draftDiscard, saveBtn, discardBtn, cancelBtn];
const unsavedButtons = [saveBtn, discardBtn, cancelBtn];

const overlay = { classList: { active: true, remove() { this.active = false; } } };
const dialogP = { textContent: '' };

const document = {
  querySelectorAll(sel) {
    if (sel === '.unsaved-actions button') return allButtons;
    if (sel === '#unsavedOverlay .unsaved-actions button') return unsavedButtons;
    throw new Error('unexpected querySelectorAll: ' + sel);
  },
  querySelector(sel) {
    // 全局选择器按文档序命中草稿框第一个 .btn-save-close —— 复刻真实浏览器行为。
    if (sel === '.unsaved-actions .btn-save-close') return draftSave;
    if (sel === '#unsavedOverlay .unsaved-actions .btn-save-close') return saveBtn;
    if (sel === '.unsaved-dialog p') return dialogP;
    if (sel === '#unsavedOverlay .unsaved-dialog p') return dialogP;
    return null;
  },
  getElementById(id) {
    if (id === 'unsavedOverlay') return overlay;
    return null;
  },
};

let outcome = 'ok';
let closed = false;
const saveFile = () => Promise.resolve(outcome === 'ok');
const closeModalDirect = () => { closed = true; };

const factory = new Function(
  'document', 'saveFile', 'closeModalDirect',
  src + '\n;return saveAndClose;'
);
const saveAndClose = factory(document, saveFile, closeModalDirect);

const problems = [];
const expect = (cond, msg) => { if (!cond) problems.push(msg); };

(async () => {
  // 1) 成功路径：弹窗关闭，按钮必须全部恢复可点，文案复位
  saveAndClose();
  await new Promise((r) => setTimeout(r, 20));
  expect(closed === true, '成功保存应关闭编辑器');
  expect(overlay.classList.active === false, '成功保存应关闭未保存弹窗');
  allButtons.forEach((b, i) =>
    expect(b.disabled === false, '成功保存后第 ' + i + ' 个按钮仍 disabled'));
  expect(saveBtn.textContent === '保存',
    '成功保存后保存按钮文案未复位：' + saveBtn.textContent);

  // 2) 失败路径：留在弹窗可重试，按钮同样必须恢复
  outcome = 'fail';
  overlay.classList.active = true;
  closed = false;
  saveAndClose();
  await new Promise((r) => setTimeout(r, 20));
  allButtons.forEach((b, i) =>
    expect(b.disabled === false, '失败保存后第 ' + i + ' 个按钮仍 disabled'));
  expect(saveBtn.textContent === '保存',
    '失败保存后保存按钮文案未复位：' + saveBtn.textContent);
  expect(overlay.classList.active === true, '失败保存应留在弹窗内重试');
  expect(closed === false, '失败保存不应关闭编辑器');
  expect(dialogP.textContent.indexOf('保存失败') !== -1,
    '失败提示未写入：' + dialogP.textContent);

  if (problems.length) {
    console.error(problems.join('\n'));
    process.exit(1);
  }
  console.log('OK');
})();
"""
