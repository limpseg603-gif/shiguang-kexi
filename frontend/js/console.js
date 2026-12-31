/**
 * console.js —— 控制台页面接线（纯 vanilla，不依赖任何框架）
 *
 * 职责边界：
 *   · 拉取 KPI 数据并渲染（GET /api/system/stats）
 *   · 装配三区看板（execution-board.js 的 initDashboard / createAgentStream）
 *   · 把「执行状态」渲染策略交回页面（onStatus 回调），
 *     使渲染层不再直接改写页面元素的 className —— 这正是旧实现
 *     把 #dash-status 的 chip 类冲掉、导致状态胶囊退化成裸文本的根因。
 *
 * 无构建工具，defer 直接引入。
 */
(function () {
  'use strict';

  var API = '/api';

  function $(id) { return document.getElementById(id); }

  function setText(id, value) {
    var el = $(id);
    if (el) el.textContent = value;
  }

  /** 数值占位：缺失一律显示 —，避免把「未取到」伪装成 0 */
  function num(value, suffix) {
    if (value === null || value === undefined || Number.isNaN(value)) return '—';
    return String(value) + (suffix || '');
  }

  var CHIP_STATES = ['chip--ok', 'chip--warn', 'chip--err', 'chip--info'];

  /** 只增删修饰类，绝不动基类 —— 保证胶囊外形永远成立 */
  function chipState(el, state, text) {
    if (!el) return;
    CHIP_STATES.forEach(function (c) { el.classList.remove(c); });
    if (state && state !== 'idle') el.classList.add('chip--' + state);
    if (text !== undefined) el.textContent = text;
  }

  /* ═══ KPI 数据 ═══ */

  /* 状态行的归属权：'stats' = 尚未发起过执行，由连接状态占据；
     'exec' = 执行链路已接管一次，此后统计取数不得再改写。
     否则 /api/system/stats 的响应晚到时会把「执行中…」覆写成「系统就绪」
     —— 实测在演示走查中出现过这个竞态。 */
  var statusOwner = 'stats';

  /** 首屏占位：… 表示「正在取」，— 表示「确认取不到」，两者语义不同 */
  function pendingStats() {
    ['kpi-kg', 'kpi-rag', 'kpi-points', 'kpi-mastery', 'kpi-reviews']
      .forEach(function (id) { setText(id, '…'); });
  }

  function renderStats(d) {
    var kg = d.kg || {};
    var rag = d.rag || {};
    var mem = d.memory || {};

    setText('kpi-kg', kg.nodes === undefined ? '—' : kg.nodes + '/' + kg.edges);
    setText('kpi-rag', num(rag.total_documents));
    setText('kpi-points', num(mem.total_knowledge_points));
    setText('kpi-mastery',
      mem.mastery_rate === undefined ? '—' : (mem.mastery_rate * 100).toFixed(0) + '%');
    setText('kpi-reviews', num(mem.today_reviews));

    if (statusOwner === 'stats') {
      var errs = d.errors || [];
      chipState($('dash-status'),
        errs.length ? 'warn' : 'ok',
        errs.length ? '部分数据不可用' : '系统就绪');
    }
  }

  async function loadStats() {
    pendingStats();
    try {
      var r = await fetch(API + '/system/stats');
      if (!r.ok) throw new Error('HTTP ' + r.status);
      renderStats(await r.json());
    } catch (e) {
      // 取数失败：KPI 全部回落占位符，并如实标注后端未连接
      ['kpi-kg', 'kpi-rag', 'kpi-points', 'kpi-mastery', 'kpi-reviews']
        .forEach(function (id) { setText(id, '—'); });
      if (statusOwner === 'stats') chipState($('dash-status'), 'err', '后端未连接');
      console.warn('[console] 统计取数失败：', e.message);
    }
  }

  /* 状态短标签：看板标题旁只放一个词，完整句子留在页头的状态胶囊，
     避免同一句话在两处重复（旧版两处都写全句）。 */
  var SHORT_LABEL = {
    idle: '待执行',
    info: '执行中',
    ok: '已完成',
    warn: '待确认',
    err: '失败',
  };

  /* ═══ 我的课表入口 ═══
     课表页本身在拾光课表系统里（那边有 Django 会话与整套课表/笔记/聊天），
     控制台这张卡只显示「智能体读到的课表状态」并给出入口。 */

  function ttStat(label, value) {
    var cell = document.createElement('div');
    cell.className = 'tt-entry-stat';
    var val = document.createElement('div');
    val.className = 'tt-entry-val';
    val.textContent = value;
    var lab = document.createElement('div');
    lab.className = 'tt-entry-label';
    lab.textContent = label;
    cell.appendChild(val);
    cell.appendChild(lab);
    return cell;
  }

  function renderTimetableEntry(d) {
    var box = $('tt-entry-stats');
    var note = $('tt-entry-note');
    if (!box) return;
    while (box.firstChild) box.removeChild(box.firstChild);

    if (!d || !d.ok) {
      // 课表服务没起来时如实说明，而不是显示一堆 0（那会被误读成「课表是空的」）。
      // 2026-11-04 补：以前这里**只改 note、不清理 stats**，于是失败时卡里
      // 一直挂着 HTML 的初始占位「— 探测中」—— 读起来像"还在加载"，
      // 实际上已经失败了。这就是静默降级，必须清掉。
      while (box.firstChild) box.removeChild(box.firstChild);
      box.appendChild(ttStat('课表状态', '—'));
      if (note) note.textContent = (d && d.friendly) || '暂时读不到课表状态。';
      return;
    }

    box.appendChild(ttStat('学期', d.semester));
    box.appendChild(ttStat('上课时段', d.slot_count + ' 个'));
    box.appendChild(ttStat('已占用', d.occupied_slots + ' / ' + d.total_slots + ' 格'));
    box.appendChild(ttStat('含单双周', d.parity_slot_count + ' 个'));
    // 「已关联」= 课表课程 ↔ 学习通课程建立了几条关联（P10 补，涵尊 09-20 提出）。
    // ⚠️ 读不到时显示「—」而非「0」：0 是"确实一门都没连"，
    //    「—」是"没读到"，两者语义不同，不能混为一谈。
    box.appendChild(ttStat('已关联学习通',
      (typeof d.link_count === 'number') ? d.link_count + ' 门' : '—'));

    if (note) {
      note.textContent = d.is_current_semester
        ? '这就是当前学期的课表占用；空白格是学习计划可以排进去的时间。'
        : '当前显示 ' + d.semester + '（上学期）；本学期 ' + d.current_semester
          + ' 还没有导入课表。';
    }
  }

  async function loadTimetableEntry() {
    try {
      var r = await fetch(API + '/timetable/grid');
      renderTimetableEntry(await r.json());
    } catch (e) {
      renderTimetableEntry(null);
      console.warn('[console] 课表状态取数失败：', e.message);
    }
  }

  /* ═══ 页面装配 ═══ */

  function boot() {
    if (typeof initDashboard !== 'function') {
      console.warn('[console] execution-board.js 未加载，看板不可用');
      return;
    }

    var dash = initDashboard({
      apiBase: API,
      boardEl: $('exec-board'),
      approvalEl: $('approval-center'),
      reportEl: $('exec-report'),
      onStatus: function (text, state) {
        statusOwner = 'exec';   // 执行链路接管状态行，统计取数从此不再改写
        chipState($('dash-status'), state, text);
        chipState($('board-hint'), state, SHORT_LABEL[state] || '待执行');
      }
    });

    var stream = createAgentStream($('agent-stream'), { apiBase: API });

    var input = $('nl-input');
    var runBtn = $('nl-run');
    var busy = false;

    async function run(text) {
      if (busy || !text) return;
      busy = true;
      runBtn.disabled = true;
      try {
        await dash.run(text, 'student');
      } finally {
        busy = false;
        runBtn.disabled = false;
      }
    }

    runBtn.addEventListener('click', function () { run(input.value.trim()); });
    input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') run(input.value.trim());
    });

    document.querySelectorAll('[data-nl]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        input.value = btn.getAttribute('data-nl');
        run(input.value.trim());
      });
    });

    /* 协商演示：按钮 id 保持 agent-demo（旧版就是它），课程编号从旁边的输入框读。
       2026-11-04 改：此前课程号写死 'CS101'，而页面另有一段内联脚本用
       #nl-run-agent 又接了一遍同一个端点 —— 两套实现、两个 id、按钮点一次可能
       触发两次请求。现在只剩这一处，且 #agent-course 不存在时回落到 CS101。 */
    var demoBtn = $('agent-demo');
    if (demoBtn) {
      demoBtn.addEventListener('click', function () {
        var ci = $('agent-course');
        var cid = ((ci && ci.value) || '').trim() || 'CS101';
        stream.demo(cid);
      });
    }

    /* ═══ 审批中心：首屏就该有内容 ═══
     *
     * 2026-11-03 修：此前 `initDashboard` 一进来就调用 renderApproval(null)，
     * 面板固定显示「暂无待确认事项。」——**哪怕真的有 3 条待审批**，刷新一下
     * 也看不到任何按钮，只能重发指令再走一遍。现在页面加载即拉取。
     */
    var approvalEl = $('approval-center');

    function approvalNote(text, cls) {
      if (!approvalEl) return;
      approvalEl.innerHTML = '';
      var d = document.createElement('div');
      d.className = cls || 'small faint';
      d.textContent = text;
      approvalEl.appendChild(d);
    }

    async function loadApproval() {
      try {
        var r = await fetch(API + '/approval/pending', { headers: { Accept: 'application/json' } });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        var d = await r.json();
        var first = (d.requests || [])[0];
        if (first) {
          dash.showApproval(first, function (res) {
            dash.showReport(res && (res.report || res));
            chipState($('dash-status'), 'ok', '审批已处理');
            loadApproval();          // 还有下一条就继续显示
          });
          return;
        }
        if (d.expired_count > 0) {
          // 过期必须说出来，否则就是「点不了、也不知道为什么」
          approvalNote(d.hint || ('有 ' + d.expired_count + ' 条审批已过期'), 'small notice notice--warn');
          return;
        }
        approvalNote('暂无待确认事项。');
      } catch (e) {
        approvalNote('待审批清单读取失败：' + e.message, 'small notice notice--err');
      }
    }

    loadStats();
    loadTimetableEntry();
    loadApproval();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
