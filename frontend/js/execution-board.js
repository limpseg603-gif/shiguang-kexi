/**
 * execution-board.js —— 执行看板的渲染与事件装配（T3 契约）
 *
 * 2026-10-25 恢复说明：磁盘事故后本文件整体丢失（`frontend/js/` 里没有，页面也不再引用）。
 * 按 console.js 的既有调用契约重建：
 *
 *     var dash = initDashboard({ apiBase, boardEl, approvalEl, reportEl, onStatus });
 *     await dash.run('帮我出几道快速排序的练习题', 'student');
 *     var stream = createAgentStream(el, { apiBase });
 *     stream.demo('CS101');
 *
 * 设计约束（与全站一致）：
 *   · 零 emoji：步骤状态用 ○ ● ✓ ✕ 与语义色
 *   · 状态胶囊只增删修饰类，不覆写 className（踩过：覆写会冲掉基类样式）
 *   · 数据取不到就如实说，不拿 0 冒充（「—」= 没读到）
 *   · 优先走 WebSocket 流式（/ws/harness）；WS 不可用时回落同步 HTTP，
 *     两条路径渲染同一套 DOM —— 学生在哪条路径上都看得到同样的事实。
 */

(function () {
  'use strict';

  var GLYPH = { pending: '○', running: '●', ok: '✓', fail: '✕' };

  function el(tag, cls, text) {
    var d = document.createElement(tag);
    if (cls) d.className = cls;
    if (text !== undefined && text !== null) d.textContent = String(text);
    return d;
  }

  function clear(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function plain(v) {
    var fn = window.plainText || function (x) {
      return x === null || x === undefined ? '' : String(x);
    };
    return fn(v);
  }

  function chip(node, state, text) {
    if (!node) return;
    ['ok', 'warn', 'err', 'info'].forEach(function (c) { node.classList.remove('chip--' + c); });
    if (state) node.classList.add('chip--' + state);
    if (text !== undefined) node.textContent = text;
  }

  /* ═══ 步骤流 ═══ */

  function renderSteps(boardEl, steps) {
    if (!boardEl) return;
    clear(boardEl);
    if (!steps.length) {
      var empty = el('div', 'flow-item');
      empty.appendChild(el('span', 'flow-glyph', GLYPH.pending));
      empty.appendChild(el('span', 'flow-text', '计划里没有可执行步骤'));
      boardEl.appendChild(empty);
      return;
    }
    steps.forEach(function (s) {
      var row = el('div', 'flow-item');
      row.setAttribute('data-step', String(s.step_id));
      row.setAttribute('data-state', s.state || 'pending');
      row.appendChild(el('span', 'flow-glyph ' + 'is-' + (s.state || 'pending'), GLYPH[s.state] || GLYPH.pending));
      var text = el('span', 'flow-text');
      text.appendChild(el('span', 'flow-desc', plain(s.description || s.skill_id || '')));
      if (s.detail) text.appendChild(el('span', 'flow-detail faint', plain(s.detail)));
      row.appendChild(text);
      boardEl.appendChild(row);
    });
  }

  function markStep(boardEl, stepId, state, detail) {
    if (!boardEl) return;
    var row = boardEl.querySelector('[data-step="' + stepId + '"]');
    if (!row) return;
    row.setAttribute('data-state', state);
    var g = row.querySelector('.flow-glyph');
    if (g) {
      g.className = 'flow-glyph is-' + state;
      g.textContent = GLYPH[state] || GLYPH.pending;
    }
    if (detail) {
      var d = row.querySelector('.flow-detail');
      if (!d) {
        d = el('span', 'flow-detail faint');
        row.querySelector('.flow-text').appendChild(d);
      }
      d.textContent = plain(detail);
    }
  }

  /* ═══ 审批卡 ═══
   *
   * 2026-11-03 修三处（此前控制台的审批闭环**是断的**，且没人看得出来）：
   *   ① decide 传的是 'approve' / 'reject'，而接口只收 'approved' /
   *      'rejected' —— 两个按钮点了必定 422，审批永远过不去。
   *   ② 卡片正文读 `request.summary || request.reason`，可 ApprovalRequest
   *      根本没有这两个字段 —— 于是永远显示那句兜底的「这一步会改动数据」，
   *      学生看不出到底要改什么，审批被做成形式。真实字段是 `impact`
   *      （后端专门写的人话）与 `description`。
   *   ③ 拒绝时没有意见输入 → 后端记成「未提供理由」，重规划失去依据。
   */

  function renderApproval(approvalEl, request, apiBase, onDecided) {
    if (!approvalEl) return;
    clear(approvalEl);
    if (!request) {
      approvalEl.appendChild(el('div', 'small faint', '暂无待确认事项。'));
      return;
    }

    var card = el('div', 'notice notice--warn');
    card.appendChild(el('div', 'notice-title', '需要你确认'));

    /* 会改动什么 —— impact 优先；缺失就退回 description，都没有才用兜底句 */
    var what = request.impact || request.description || '这一步会改动数据，需要你确认后再执行。';
    card.appendChild(el('div', 'small pre-wrap', plain(what)));

    /* 执行什么 + 什么时候过期：审批要能核对，不能只有一句「要改数据」 */
    var meta = [];
    if (request.skill_id) meta.push(request.skill_id);
    if (request.step_id) meta.push('第 ' + request.step_id + ' 步');
    if (request.expires_at) meta.push('有效至 ' + String(request.expires_at).replace('T', ' ').slice(0, 16));
    if (meta.length) card.appendChild(el('div', 'tiny faint', plain(meta.join(' · '))));

    var fb = document.createElement('input');
    fb.type = 'text';
    fb.className = 'input tiny';
    fb.placeholder = '意见（可留空；拒绝时建议写清原因）';
    fb.style.marginTop = '.5rem';
    card.appendChild(fb);

    var row = el('div', 'row gap-sm');
    row.style.marginTop = '.5rem';

    function decide(decision) {
      row.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
      fb.disabled = true;
      var feedback = (fb.value || '').trim();
      fetch(apiBase + '/approval/' + encodeURIComponent(request.request_id) + '/decide', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // ⚠ 取值必须是 approved / rejected / modified —— 接口是枚举校验，
        // 写 'approve' 会 422（旧代码就是这么写的）
        body: JSON.stringify({ decision: decision, feedback: feedback || null }),
      })
        .then(function (r) { return r.json().then(function (b) { return { ok: r.ok, body: b }; }); })
        .then(function (res) {
          if (!res.ok) {
            // 422 的 detail 是数组，直接拼进去会显示 [object Object]
            var d = res.body && res.body.detail;
            var msg = typeof d === 'string' ? d
              : (Array.isArray(d) ? d.map(function (x) { return x.msg || x; }).join('；') : '审批提交失败');
            throw new Error(msg);
          }
          clear(approvalEl);
          approvalEl.appendChild(el('div', 'small faint',
            decision === 'rejected' ? '已拒绝，执行终止并已按意见重规划。' : '已通过，执行继续。'));
          if (onDecided) onDecided(res.body);
        })
        .catch(function (e) {
          clear(approvalEl);
          var errBox = el('div', 'notice notice--err small', plain(e.message));
          approvalEl.appendChild(errBox);
          // 失败后把卡片还回去，别让按钮变成永久灰
          approvalEl.appendChild(card);
          row.querySelectorAll('button').forEach(function (b) { b.disabled = false; });
          fb.disabled = false;
        });
    }

    var okBtn = el('button', 'btn btn-primary btn-sm', '通过');
    okBtn.type = 'button';
    okBtn.addEventListener('click', function () { decide('approved'); });
    var noBtn = el('button', 'btn btn-sm', '拒绝');
    noBtn.type = 'button';
    noBtn.addEventListener('click', function () { decide('rejected'); });
    row.appendChild(okBtn);
    row.appendChild(noBtn);
    card.appendChild(row);
    approvalEl.appendChild(card);
  }

  /* ═══ 报告 ═══ */

  function renderReport(reportEl, data) {
    if (!reportEl) return;
    clear(reportEl);
    if (!data) {
      reportEl.textContent = '还没有报告。执行一条指令后，这里会给出目标达成情况与警告。';
      return;
    }
    var lines = [];
    lines.push('状态：' + (data.status || '—'));
    if (typeof data.steps_completed === 'number') {
      lines.push('步骤：' + data.steps_completed + ' / ' + (data.steps_total || '—') + ' 完成');
    }
    if (data.goal_achieved === true) lines.push('目标达成：是');
    else if (data.goal_achieved === false) lines.push('目标达成：否');
    else if (data.goal_achieved === null) lines.push('目标达成：未经验证');
    if (data.summary) lines.push('摘要：' + plain(data.summary));
    (data.warnings || []).forEach(function (w) { lines.push('注意：' + plain(w)); });
    reportEl.textContent = lines.join('\n');
  }

  /* ═══ 主装配 ═══ */

  function initDashboard(opts) {
    var apiBase = (opts && opts.apiBase) || '/api';
    var boardEl = opts && opts.boardEl;
    var approvalEl = opts && opts.approvalEl;
    var reportEl = opts && opts.reportEl;
    var onStatus = (opts && opts.onStatus) || function () {};

    renderApproval(approvalEl, null, apiBase);
    renderReport(reportEl, null);

    function setStatus(state, text) {
      try { onStatus(state, text); } catch (e) { /* 回调失败不影响渲染 */ }
    }

    /* 报告状态 → 状态条（一处映射，HTTP 与 WS 两条路径共用）。
       needs_clarification 是「还没开始，等你补信息」，既不是完成也不是失败。 */
    function statusUi(status) {
      if (status === 'success') return ['ok', '已完成'];
      if (status === 'partial') return ['warn', '部分完成'];
      if (status === 'awaiting_approval') return ['warn', '等待确认'];
      if (status === 'needs_clarification') return ['warn', '需要补充信息'];
      if (status === 'failed') return ['err', '未完成'];
      return ['err', status || '结束'];
    }

    function planSteps(plan) {
      return (plan.steps || []).map(function (s) {
        return { step_id: s.step_id, description: s.description, skill_id: s.skill_id, state: 'pending' };
      });
    }

    /* ── 走 HTTP 同步执行（WS 不可用时的回落）── */
    async function runHttp(text, role) {
      setStatus('info', '正在执行…');
      try {
        var r = await fetch(apiBase + '/harness/execute', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ input: text, role: role || 'student' }),
        });
        var body = await r.json();
        if (!r.ok) throw new Error(body.detail || body.friendly || ('HTTP ' + r.status));

        var plan = body.plan || {};
        var steps = planSteps(plan);
        steps.forEach(function (s) { s.state = 'ok'; });
        renderSteps(boardEl, steps);

        if (body.status === 'awaiting_approval' && body.approval) {
          setStatus('warn', '等待确认');
          renderApproval(approvalEl, body.approval, apiBase, function (res) {
            var rep = res && (res.report || res);
            renderReport(reportEl, rep);
            setStatus('ok', '已完成');
          });
        } else {
          renderReport(reportEl, body);
          var ui = statusUi(body.status);
          setStatus(ui[0], ui[1]);
        }
        return body;
      } catch (e) {
        setStatus('err', '执行失败');
        if (reportEl) reportEl.textContent = '执行失败：' + plain(e.message);
        throw e;
      }
    }

    /* ── 走 WebSocket 流式（首选）── */
    function runWs(text, role) {
      if (typeof window.HarnessSocket !== 'function') return null;

      var socket = new window.HarnessSocket();
      var steps = [];
      var settledReport = null;

      setStatus('info', '正在连接…');

      socket.on('intent_parsed', function (evt) {
        var d = evt.data || evt || {};
        setStatus('info', '已理解：' + plain(d.goal || d.action_type || '指令'));
      });
      socket.on('plan_created', function (evt) {
        var plan = (evt.data || evt) || {};
        steps = planSteps(plan);
        renderSteps(boardEl, steps);
        setStatus('info', '计划 ' + (plan.steps || []).length + ' 步');
      });
      socket.on('step_started', function (evt) {
        var d = evt.data || evt || {};
        markStep(boardEl, d.step_id, 'running', '执行中…');
      });
      /* ⚠️ 2026-11-09：摘要**不在 `d.summary`**。
         服务端的 step_completed 帧形如
         `{"type":"step_completed","step_id":1,"result":{"status":"ok","skill":…}}`
         —— 没有 data 包装，摘要若存在也在 `result` 里。原来只读 `d.summary`，
         于是 `markStep(…, 'ok', '')` 的 detail 是空串、`if (detail)` 跳过写入，
         步骤行就**永远停在 step_started 写进去的「执行中…」**，只有前面的 ✓ 变了。
         这正是「看板跑完但看起来没跑完」的全部原因。
         现在按 result 的几个常见键兜一层，最后一定要给出非空文案 ——
         状态变了却留着上一状态的文字，比没有文字更误导。 */
      socket.on('step_completed', function (evt) {
        var d = evt.data || evt || {};
        var r = d.result || {};
        var detail = d.summary || r.summary || r.text || r.message || '完成';
        markStep(boardEl, d.step_id, 'ok', detail);
      });
      socket.on('step_failed', function (evt) {
        var d = evt.data || evt || {};
        var r = d.result || {};
        markStep(boardEl, d.step_id, 'fail',
          d.error || d.reason || r.error || r.message || '失败');
      });
      socket.on('approval_required', function (evt) {
        var d = evt.data || evt || {};
        setStatus('warn', '等待确认');
        renderApproval(approvalEl, d, apiBase, function (res) {
          var rep = res && (res.report || res);
          settledReport = rep;
          renderReport(reportEl, rep);
        });
      });
      socket.on('execution_completed', function (evt) {
        var d = evt.data || evt || {};
        settledReport = d;
        renderReport(reportEl, d);
        var ui = statusUi(d.status);
        setStatus(ui[0], ui[1]);
      });

      return socket.execute(text, { role: role || 'student' })
        .then(function (data) {
          if (data) { settledReport = data; renderReport(reportEl, data); }
          return settledReport;
        })
        .catch(function (err) {
          // WS 失败 → 回落 HTTP 再跑一次（失败原因如实写进报告，不静默）
          console.warn('[board] WS 执行失败，回落 HTTP：', err && err.message);
          return runHttp(text, role);
        });
    }

    return {
      run: function (text, role) {
        if (!text) return Promise.resolve(null);
        return runWs(text, role) || runHttp(text, role);
      },
      /* 供 console.js 在**页面加载时**渲染已有待办单：审批中心的卡片不该
         只在本页发起执行后才出现（刷新一下就没有按钮可点了）。 */
      showApproval: function (request, onDecided) {
        renderApproval(approvalEl, request, apiBase, onDecided);
      },
      /* 供 decide 之后把返回的执行报告显示出来（否则批准了却看不到结果） */
      showReport: function (report) {
        renderReport(reportEl, report);
      },
    };
  }

  /* ═══ 多 Agent 协商演示 ═══ */

  function createAgentStream(container, opts) {
    var apiBase = (opts && opts.apiBase) || '/api';

    function append(who, text, state) {
      if (!container) return;
      var row = el('div', 'msg');
      var head = el('div', 'msg-head');
      head.appendChild(el('span', 'chip tiny ' + (state ? 'chip--' + state : ''), who));
      row.appendChild(head);
      row.appendChild(el('div', 'small pre-wrap', plain(text)));
      container.appendChild(row);
      container.scrollTop = container.scrollHeight;
    }

    return {
      demo: async function (courseId) {
        if (container) clear(container);
        append('系统', '正在发起多 Agent 协商（课程 ' + (courseId || '—') + '）…', 'info');
        try {
          var r = await fetch(apiBase + '/agent-bus/demo-negotiation', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ course_id: courseId, clazz_id: null, cpi: null }),
          });
          var body = await r.json();
          if (!r.ok) throw new Error(body.detail || ('HTTP ' + r.status));
          (body.history || []).forEach(function (m) {
            append(m.sender || m.from || 'agent', m.content || m.text || '', 'ok');
          });
          var result = body.result || {};
          if (result.summary) append('结论', result.summary, 'warn');
          else append('结论', '协商完成，未给出摘要。', 'warn');
        } catch (e) {
          append('错误', e.message, 'err');
        }
      },
    };
  }

  window.initDashboard = initDashboard;
  window.createAgentStream = createAgentStream;
})();
