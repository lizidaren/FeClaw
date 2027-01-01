/*!
 * FeClawGenUI v1.0 — 声明式交互卡片渲染器（零框架、零构建、无新依赖）
 *
 * 铁律：只有 JSON 没有代码；DOM 只用 createElement / textContent 构造；
 * 只有 text 组件走 FeClawSafeRender.renderInto（内部已消毒）；本文件不直接写入 HTML 字符串。
 * 渲染异常 / spec 不认识 → 在容器内显示 spec.fallback 纯文本（不白屏）。
 */
(function (global) {
    'use strict';

    var SVG_NS = 'http://www.w3.org/2000/svg';
    var SERIES_COLORS = ['#6c8cff', '#34d399', '#fbbf24', '#f87171'];

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function svgEl(tag, attrs) {
        var node = document.createElementNS(SVG_NS, tag);
        if (attrs) {
            Object.keys(attrs).forEach(function (k) {
                node.setAttribute(k, String(attrs[k]));
            });
        }
        return node;
    }

    function clearNode(node) {
        if (!node) return;
        while (node.firstChild) node.removeChild(node.firstChild);
    }

    function showFallback(container, spec) {
        if (!container) return;
        clearNode(container);
        var box = el('div', 'genui-fallback');
        box.textContent = (spec && typeof spec.fallback === 'string' && spec.fallback)
            ? spec.fallback : '（卡片无法显示）';
        container.appendChild(box);
    }

    function validImageUrl(url) {
        var u = String(url || '').trim();
        if (/^https?:\/\//i.test(u)) return u;
        if (u.charAt(0) === '/' && u.charAt(1) !== '/') return u;
        return '';
    }

    function answerList(block) {
        var a = block && block.answer;
        if (Array.isArray(a)) return a.map(String);
        if (a === undefined || a === null) return [];
        return [String(a)];
    }

    function sameSet(a, b) {
        if (a.length !== b.length) return false;
        var counts = {};
        a.forEach(function (x) { counts[x] = (counts[x] || 0) + 1; });
        for (var i = 0; i < b.length; i++) {
            if (!counts[b[i]]) return false;
            counts[b[i]] -= 1;
        }
        return true;
    }

    function checkCorrect(block, picked) {
        var ans = answerList(block);
        if (block && block.multiple) {
            var picks = Array.isArray(picked) ? picked.map(String)
                : (picked === undefined || picked === null ? [] : [String(picked)]);
            return sameSet(ans, picks);
        }
        var p = Array.isArray(picked) ? picked[0] : picked;
        return ans.length > 0 && String(p) === ans[0];
    }

    function pickedList(picked) {
        if (picked === undefined || picked === null) return [];
        if (Array.isArray(picked)) return picked.map(String);
        return [String(picked)];
    }

    function optionLabel(block, value) {
        var opts = (block && block.options) || [];
        for (var i = 0; i < opts.length; i++) {
            var opt = opts[i];
            if (opt && typeof opt === 'object' && String(opt.value) === String(value)) {
                return String(opt.label !== undefined && opt.label !== null ? opt.label : opt.value);
            }
        }
        return String(value);
    }

    // ── text ────────────────────────────────────────────────
    function renderTextBlock(block) {
        var box = el('div', 'genui-text');
        var text = String(block.text || '');
        var sr = global.FeClawSafeRender;
        if (sr && typeof sr.renderInto === 'function') {
            try {
                sr.renderInto(box, text, { breaks: true, math: true });
            } catch (e) {
                box.textContent = text;
            }
        } else {
            box.textContent = text;
        }
        return box;
    }

    // ── choice ──────────────────────────────────────────────
    function renderChoice(block, state, handlers, ctx) {
        var wrap = el('div', 'genui-choice');
        if (block.id) wrap.setAttribute('data-choice-id', String(block.id));
        var multiple = block.multiple === true;
        var isSurvey = block.survey === true;
        var submitted = !!(state && state.submitted);
        var currentPicked = submitted ? pickedList(state.picked) : [];
        var locked = submitted;

        var group = el('div', 'genui-options');
        group.setAttribute('role', multiple ? 'group' : 'radiogroup');
        group.setAttribute('aria-label', block.submitLabel || '选项');

        var buttonEls = [];
        var verdictEl = el('div', 'genui-verdict');
        verdictEl.hidden = true;
        var expEl = el('div', 'genui-explanation');
        expEl.hidden = true;
        if (block.explanation) expEl.textContent = String(block.explanation);

        var submitBtn = el('button', 'genui-submit', block.submitLabel || '提交答案');
        submitBtn.type = 'button';

        function syncButtons() {
            buttonEls.forEach(function (btn) {
                var val = btn.getAttribute('data-value');
                var on = currentPicked.indexOf(val) >= 0;
                btn.setAttribute('aria-checked', on ? 'true' : 'false');
                if (on) btn.classList.add('selected');
                else btn.classList.remove('selected');
            });
            submitBtn.disabled = locked || currentPicked.length === 0;
        }

        function applyLocked(picked, correct) {
            locked = true;
            if (isSurvey) {
                // survey：非判分单选 —— 锁定选中态，不显示对错/解析
                buttonEls.forEach(function (btn) {
                    var val = btn.getAttribute('data-value');
                    var on = picked.indexOf(val) >= 0;
                    btn.disabled = true;
                    btn.setAttribute('aria-checked', on ? 'true' : 'false');
                    btn.classList.toggle('selected', on);
                    btn.classList.remove('correct', 'wrong', 'correct-answer');
                });
                submitBtn.disabled = true;
                submitBtn.hidden = true;
                verdictEl.hidden = true;
                expEl.hidden = true;
                ctx.markSubmitted();
                return;
            }
            var ans = answerList(block);
            buttonEls.forEach(function (btn) {
                var val = btn.getAttribute('data-value');
                var on = picked.indexOf(val) >= 0;
                btn.disabled = true;
                btn.setAttribute('aria-checked', on ? 'true' : 'false');
                btn.classList.toggle('selected', on);
                if (on) btn.classList.add(correct ? 'correct' : 'wrong');
                else if (ans.indexOf(val) >= 0) btn.classList.add('correct-answer');
            });
            submitBtn.disabled = true;
            submitBtn.hidden = true;
            verdictEl.hidden = false;
            verdictEl.classList.add(correct ? 'correct' : 'wrong');
            var verdicts = (block.verdicts && typeof block.verdicts === 'object') ? block.verdicts : {};
            verdictEl.textContent = correct
                ? String(verdicts.correct || '回答正确')
                : String(verdicts.wrong || '回答错误');
            if (block.explanation) {
                expEl.hidden = false;
            }
            ctx.markSubmitted();
        }

        (block.options || []).forEach(function (opt) {
            if (!opt || typeof opt !== 'object') return;
            var value = String(opt.value);
            var btn = el('button', 'genui-option');
            btn.type = 'button';
            btn.setAttribute('data-value', value);
            btn.setAttribute('role', multiple ? 'checkbox' : 'radio');
            btn.setAttribute('aria-checked', 'false');
            var labelText = (opt.label === undefined || opt.label === null)
                ? '' : String(opt.label);
            // value 与 label 相同（survey 选项常见）时只显示一次，避免「高一 高一」
            if (value && value !== labelText) {
                btn.appendChild(el('span', 'genui-option-value', value));
            }
            if (labelText) {
                btn.appendChild(el('span', 'genui-option-label', labelText));
            }
            btn.addEventListener('click', function () {
                if (locked) return;
                if (multiple) {
                    var idx = currentPicked.indexOf(value);
                    if (idx >= 0) currentPicked.splice(idx, 1);
                    else currentPicked.push(value);
                } else {
                    currentPicked = [value];
                }
                syncButtons();
            });
            buttonEls.push(btn);
            group.appendChild(btn);
        });

        submitBtn.addEventListener('click', function () {
            if (locked || currentPicked.length === 0) return;
            var picked = multiple ? currentPicked.slice() : currentPicked[0];
            var localPicked = currentPicked.slice();
            if (isSurvey) {
                // survey：锁定并防双击；先走既有 onSubmit 落库，再自动把选项作为用户消息发出一次
                applyLocked(localPicked, false);
                var surveyRet;
                try {
                    surveyRet = (handlers && typeof handlers.onSubmit === 'function')
                        ? handlers.onSubmit(picked, block.id) : null;
                } catch (e) {
                    surveyRet = null;
                }
                if (surveyRet && typeof surveyRet.then === 'function') {
                    // 落库失败不阻塞发消息，也不产生未处理 rejection
                    surveyRet.then(function () {}, function () {});
                }
                if (handlers && typeof handlers.onSend === 'function') {
                    var sendText = multiple
                        ? localPicked.map(function (v) { return optionLabel(block, v); }).join('、')
                        : optionLabel(block, localPicked[0]);
                    try {
                        handlers.onSend(sendText);
                    } catch (e2) {
                        if (global.console && console.error) console.error('[GenUI] onSend failed:', e2);
                    }
                }
                return;
            }
            var localCorrect = checkCorrect(block, picked);
            applyLocked(localPicked, localCorrect);
            if (handlers && typeof handlers.onSubmit === 'function') {
                var ret;
                try {
                    ret = handlers.onSubmit(picked, block.id);
                } catch (e) {
                    ret = null;
                }
                if (ret && typeof ret.then === 'function') {
                    ret.then(function (serverState) {
                        if (!serverState || !serverState.submitted) return;
                        var svPicked = pickedList(serverState.picked);
                        var svCorrect = !!serverState.correct;
                        if (svCorrect !== localCorrect || !sameSet(svPicked, localPicked)) {
                            ctx.rerender(serverState);
                        }
                    }).catch(function () { /* 落库失败：保留本地锁定态 */ });
                }
            }
        });

        wrap.appendChild(group);
        wrap.appendChild(submitBtn);
        wrap.appendChild(verdictEl);
        wrap.appendChild(expEl);

        if (submitted) {
            applyLocked(currentPicked, isSurvey ? false : !!state.correct);
            // 历史恢复：已提交但后面没有 assistant 回复时，允许重新发送这次选择
            if (handlers && handlers.allowRetry && isSurvey && currentPicked.length > 0
                    && typeof handlers.onSend === 'function') {
                var retryBtn = el('button', 'genui-submit', '重新发送');
                retryBtn.type = 'button';
                retryBtn.addEventListener('click', function () {
                    if (retryBtn.disabled) return;
                    retryBtn.disabled = true;
                    var retryPicked = multiple ? currentPicked.slice() : [currentPicked[0]];
                    var retryText = multiple
                        ? retryPicked.map(function (v) { return optionLabel(block, v); }).join('、')
                        : optionLabel(block, retryPicked[0]);
                    try { handlers.onSend(retryText); }
                    catch (e) { if (global.console && console.error) console.error('[GenUI] retry send failed:', e); }
                });
                wrap.appendChild(retryBtn);
            }
        } else {
            syncButtons();
        }
        return wrap;
    }

    // ── button ──────────────────────────────────────────────
    function makeSendButton(label, action, handlers, extraClass) {
        var btn = el('button', 'genui-btn ' + (extraClass || ''), label);
        btn.type = 'button';
        btn.addEventListener('click', function () {
            if (btn.disabled) return;
            btn.disabled = true;
            if (action && action.kind === 'send'
                    && handlers && typeof handlers.onSend === 'function') {
                try {
                    handlers.onSend(String(action.text || ''));
                } catch (e) {
                    console.error('[GenUI] onSend failed:', e);
                }
            }
        });
        return btn;
    }

    function renderButton(block, handlers, ctx) {
        var style = block.style === 'primary' ? 'genui-btn-primary' : 'genui-btn-secondary';
        var btn = makeSendButton(block.label || '', block.action || {}, handlers, style);
        if (block.id) btn.setAttribute('data-button-id', String(block.id));
        if ((block.when || 'always') === 'afterSubmit') {
            btn.hidden = true;
            btn.classList.add('genui-after-submit');
            ctx.afterSubmit.push(btn);
        }
        return btn;
    }

    // ── image / divider ────────────────────────────────────
    function renderImage(block) {
        var wrap = el('div', 'genui-image');
        var url = validImageUrl(block.url);
        if (!url) {
            wrap.textContent = block.alt ? String(block.alt) : '[图片]';
            return wrap;
        }
        var img = document.createElement('img');
        img.src = url;
        img.alt = String(block.alt || '');
        img.loading = 'lazy';
        wrap.appendChild(img);
        return wrap;
    }

    function renderDivider() {
        var hr = document.createElement('hr');
        hr.className = 'genui-divider';
        return hr;
    }

    // ── table ───────────────────────────────────────────────
    function renderTable(block) {
        var wrap = el('div', 'genui-table-wrap');
        var table = document.createElement('table');
        table.className = 'genui-table';
        if (block.caption) {
            var cap = document.createElement('caption');
            cap.textContent = String(block.caption);
            table.appendChild(cap);
        }
        var thead = document.createElement('thead');
        var headRow = document.createElement('tr');
        (block.headers || []).forEach(function (h) {
            var th = document.createElement('th');
            th.textContent = String(h);
            headRow.appendChild(th);
        });
        thead.appendChild(headRow);
        table.appendChild(thead);
        var tbody = document.createElement('tbody');
        (block.rows || []).forEach(function (row) {
            var tr = document.createElement('tr');
            (row || []).forEach(function (cell) {
                var td = document.createElement('td');
                td.textContent = String(cell);
                tr.appendChild(td);
            });
            tbody.appendChild(tr);
        });
        table.appendChild(tbody);
        wrap.appendChild(table);
        return wrap;
    }

    // ── chart (inline SVG) ──────────────────────────────────
    function renderChart(block) {
        var wrap = el('div', 'genui-chart');
        if (block.title) {
            wrap.appendChild(el('div', 'genui-chart-title', block.title));
        }
        var svg = svgEl('svg', {
            viewBox: '0 0 480 260', 'class': 'genui-svg',
            role: 'img', 'aria-label': String(block.title || '图表'),
            preserveAspectRatio: 'xMidYMid meet'
        });
        var labels = block.labels || [];
        var series = block.series || [];
        if (block.kind === 'pie') {
            drawPie(svg, labels, series[0] ? series[0].values : []);
        } else if (block.kind === 'bar') {
            drawBar(svg, labels, series);
        } else if (block.kind === 'line') {
            drawLine(svg, labels, series);
        } else {
            throw new Error('unknown chart kind: ' + block.kind);
        }
        wrap.appendChild(svg);
        return wrap;
    }

    function chartBounds() {
        return { left: 44, right: 468, top: 26, bottom: 216 };
    }

    function drawXLabels(svg, labels, b) {
        var n = labels.length || 1;
        var step = (b.right - b.left) / n;
        var maxShow = 12;
        labels.forEach(function (lb, i) {
            if (labels.length > maxShow && i % Math.ceil(labels.length / maxShow) !== 0) return;
            var x = b.left + step * (i + 0.5);
            var t = svgEl('text', {
                x: x, y: b.bottom + 18, 'text-anchor': 'middle',
                'font-size': 10, 'class': 'genui-axis-label'
            });
            t.textContent = String(lb);
            svg.appendChild(t);
        });
    }

    function drawBar(svg, labels, series) {
        var b = chartBounds();
        var n = labels.length || 1;
        var maxVal = 0;
        series.forEach(function (s) {
            (s.values || []).forEach(function (v) { if (Number(v) > maxVal) maxVal = Number(v); });
        });
        if (maxVal <= 0) maxVal = 1;
        var plotH = b.bottom - b.top;
        var groupW = (b.right - b.left) / n;
        var sCount = Math.max(series.length, 1);
        var barW = Math.max(2, (groupW * 0.78) / sCount);
        series.forEach(function (s, si) {
            var color = SERIES_COLORS[si % SERIES_COLORS.length];
            (s.values || []).forEach(function (val, i) {
                var v = Math.max(0, Number(val) || 0);
                var h = (v / maxVal) * plotH;
                var x = b.left + groupW * i + groupW * 0.11 + si * barW;
                var y = b.bottom - h;
                var rect = svgEl('rect', {
                    x: x, y: y, width: Math.max(1, barW - 1), height: h,
                    rx: 2, fill: color
                });
                svg.appendChild(rect);
            });
        });
        svg.appendChild(svgEl('line', {
            x1: b.left, y1: b.bottom, x2: b.right, y2: b.bottom,
            stroke: 'currentColor', 'stroke-opacity': 0.25
        }));
        drawXLabels(svg, labels, b);
    }

    function drawLine(svg, labels, series) {
        var b = chartBounds();
        var n = labels.length || 1;
        var maxVal = 0;
        series.forEach(function (s) {
            (s.values || []).forEach(function (v) { if (Number(v) > maxVal) maxVal = Number(v); });
        });
        if (maxVal <= 0) maxVal = 1;
        var plotH = b.bottom - b.top;
        var plotW = b.right - b.left;
        series.forEach(function (s, si) {
            var color = SERIES_COLORS[si % SERIES_COLORS.length];
            var pts = [];
            (s.values || []).forEach(function (val, i) {
                var x = b.left + (n === 1 ? plotW / 2 : plotW * i / (n - 1));
                var y = b.bottom - (Math.max(0, Number(val) || 0) / maxVal) * plotH;
                pts.push([x, y]);
            });
            if (pts.length) {
                svg.appendChild(svgEl('polyline', {
                    points: pts.map(function (p) { return p[0].toFixed(1) + ',' + p[1].toFixed(1); }).join(' '),
                    fill: 'none', stroke: color, 'stroke-width': 2
                }));
                pts.forEach(function (p) {
                    svg.appendChild(svgEl('circle', {
                        cx: p[0].toFixed(1), cy: p[1].toFixed(1), r: 3, fill: color
                    }));
                });
            }
        });
        svg.appendChild(svgEl('line', {
            x1: b.left, y1: b.bottom, x2: b.right, y2: b.bottom,
            stroke: 'currentColor', 'stroke-opacity': 0.25
        }));
        drawXLabels(svg, labels, b);
    }

    function drawPie(svg, labels, values) {
        var vals = (values || []).map(function (v) { return Math.max(0, Number(v) || 0); });
        var total = vals.reduce(function (a, b) { return a + b; }, 0);
        var cx = 140, cy = 130, r = 82;
        var start = -Math.PI / 2;
        if (total <= 0) {
            svg.appendChild(svgEl('circle', { cx: cx, cy: cy, r: r, fill: '#333a4d' }));
            return;
        }
        vals.forEach(function (v, i) {
            var frac = v / total;
            var color = SERIES_COLORS[i % SERIES_COLORS.length];
            if (frac >= 0.9999) {
                svg.appendChild(svgEl('circle', { cx: cx, cy: cy, r: r, fill: color }));
            } else if (frac > 0) {
                var end = start + frac * Math.PI * 2;
                var x1 = cx + r * Math.cos(start), y1 = cy + r * Math.sin(start);
                var x2 = cx + r * Math.cos(end), y2 = cy + r * Math.sin(end);
                var large = frac > 0.5 ? 1 : 0;
                var d = 'M ' + cx + ' ' + cy
                    + ' L ' + x1.toFixed(2) + ' ' + y1.toFixed(2)
                    + ' A ' + r + ' ' + r + ' 0 ' + large + ' 1 '
                    + x2.toFixed(2) + ' ' + y2.toFixed(2) + ' Z';
                svg.appendChild(svgEl('path', { d: d, fill: color }));
            }
            start += frac * Math.PI * 2;
            // legend
            var ly = 60 + i * 22;
            svg.appendChild(svgEl('rect', {
                x: 262, y: ly - 10, width: 12, height: 12, rx: 2, fill: color
            }));
            var t = svgEl('text', {
                x: 280, y: ly, 'font-size': 12, 'class': 'genui-axis-label'
            });
            var lbl = labels[i] !== undefined ? labels[i] : String(i + 1);
            t.textContent = String(lbl) + '：' + String(v);
            svg.appendChild(t);
        });
    }

    // ── list / timeline ────────────────────────────────────
    function renderList(block, handlers) {
        var ul = el('ul', 'genui-list');
        (block.items || []).forEach(function (item) {
            if (!item || typeof item !== 'object') return;
            var li = el('li', 'genui-list-item');
            if (item.image) {
                var url = validImageUrl(item.image);
                if (url) {
                    var img = document.createElement('img');
                    img.src = url;
                    img.alt = '';
                    img.loading = 'lazy';
                    img.className = 'genui-list-img';
                    li.appendChild(img);
                }
            }
            var body = el('div', 'genui-list-body');
            var head = el('div', 'genui-list-title-row');
            head.appendChild(el('span', 'genui-list-title', item.title || ''));
            if (item.badge) head.appendChild(el('span', 'genui-badge', item.badge));
            body.appendChild(head);
            if (item.subtitle) body.appendChild(el('div', 'genui-list-subtitle', item.subtitle));
            if (item.action && item.action.kind === 'send') {
                var btn = makeSendButton('发送', item.action, handlers, 'genui-btn-secondary genui-btn-sm');
                body.appendChild(btn);
            }
            li.appendChild(body);
            ul.appendChild(li);
        });
        return ul;
    }

    function renderTimeline(block) {
        var ul = el('ul', 'genui-timeline');
        (block.items || []).forEach(function (item) {
            if (!item || typeof item !== 'object') return;
            var li = el('li', 'genui-timeline-item');
            li.appendChild(el('div', 'genui-timeline-time', item.time || ''));
            var body = el('div', 'genui-timeline-body');
            body.appendChild(el('div', 'genui-timeline-title', item.title || ''));
            if (item.desc) body.appendChild(el('div', 'genui-timeline-desc', item.desc));
            li.appendChild(body);
            ul.appendChild(li);
        });
        return ul;
    }

    function renderBlock(block, state, handlers, ctx) {
        if (!block || typeof block !== 'object') throw new Error('invalid block');
        switch (block.type) {
            case 'text':
                return renderTextBlock(block);
            case 'choice':
                return renderChoice(block, state, handlers, ctx);
            case 'button':
                return renderButton(block, handlers, ctx);
            case 'image':
                return renderImage(block);
            case 'divider':
                return renderDivider();
            case 'table':
                return renderTable(block);
            case 'chart':
                return renderChart(block);
            case 'list':
                return renderList(block, handlers);
            case 'timeline':
                return renderTimeline(block);
            default:
                throw new Error('unknown block type: ' + block.type);
        }
    }

    function render(container, spec, state, handlers) {
        if (!container) return;
        try {
            if (!spec || typeof spec !== 'object' || !Array.isArray(spec.blocks)) {
                throw new Error('invalid spec');
            }
            var root = null;
            for (var i = 0; i < spec.blocks.length; i++) {
                var b = spec.blocks[i];
                if (b && b.type === 'card') { root = b; break; }
            }
            if (!root) throw new Error('missing card root');
            if (!Array.isArray(root.children) || root.children.length === 0) {
                throw new Error('empty card children');
            }

            clearNode(container);
            var card = el('div', 'genui-card');
            if (spec.id) card.setAttribute('data-ui-id', String(spec.id));
            if (root.title) card.appendChild(el('div', 'genui-card-title', root.title));

            var afterSubmit = [];
            var ctx = {
                afterSubmit: afterSubmit,
                rerender: function (nextState) {
                    render(container, spec, nextState, handlers);
                },
                markSubmitted: function () {
                    afterSubmit.forEach(function (node) {
                        node.hidden = false;
                        node.classList.add('genui-visible');
                    });
                }
            };
            if (state && state.submitted) {
                // 历史回放：直接渲染已锁态，afterSubmit 按钮可见
                var wasSubmitted = true;
                root.children.forEach(function (child) {
                    card.appendChild(renderBlock(child, state, handlers, ctx));
                });
                if (wasSubmitted) ctx.markSubmitted();
            } else {
                root.children.forEach(function (child) {
                    card.appendChild(renderBlock(child, state, handlers, ctx));
                });
            }
            container.appendChild(card);
        } catch (e) {
            if (global.console && console.error) console.error('[GenUI] render failed:', e);
            showFallback(container, spec);
        }
    }

    global.FeClawGenUI = {
        version: '1.0.0',
        render: render
    };
    if (typeof module === 'object' && module && module.exports) {
        module.exports = global.FeClawGenUI;
    }
})(typeof window !== 'undefined' ? window : this);
