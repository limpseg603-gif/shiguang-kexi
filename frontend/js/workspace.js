/**
 * workspace.js —— 工作台四 tab 的状态与调用（Alpine 数据源）
 *
 * 与旧版内联 app() 的差异（均为缺陷修复，对照会话总结 011 的 B 表）：
 *   B4  节奏检查结果不再写进 biasResult —— 偏科/节奏两个独立状态槽，
 *       各自用匹配的字段渲染，消除「均分: undefined / 标准差: undefined」
 *   B5  偏科检测不再伪造 rank / total / homework_avg，只透传用户真正
 *       提供的字段（后端 SubjectScore 的这几个字段本就允许为空）
 *   B6  每个动作独立 try/catch，错误就地呈现在对应 tab，
 *       不再让一次失败把整页状态判成「离线」
 *   B13 RAG 检索恢复可用（torch 段错误已于 2026-07-29 根除）
 *   另：「我的学习」的知识点独立成字段，避免与学情分析的输入互相污染
 */
(function () {
  'use strict';

  var API = '/api';

  /** 统一 POST：把后端 detail 转成人可读的错误信息 */
  async function post(path, body) {
    var resp = await fetch(API + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    var data = null;
    try { data = await resp.json(); } catch (e) { /* 非 JSON 响应 */ }
    if (!resp.ok) {
      var detail = data && data.detail !== undefined ? data.detail : null;
      if (detail && typeof detail !== 'string') detail = JSON.stringify(detail);
      var err = new Error(detail || ('HTTP ' + resp.status));
      // 把响应体挂在错误上：调用方要用 friendly 字段（写给学生的原话），
      // 不该在界面上二次加工后端的措辞
      err.payload = data || {};
      err.status = resp.status;
      throw err;
    }
    return data || {};
  }

  /** 统一 GET：与 post 相同的错误处理口径 */
  async function getJson(path) {
    var resp = await fetch(API + path);
    var data = null;
    try { data = await resp.json(); } catch (e) { /* 非 JSON 响应 */ }
    if (!resp.ok) {
      var detail = data && data.detail !== undefined ? data.detail : null;
      if (detail && typeof detail !== 'string') detail = JSON.stringify(detail);
      throw new Error(detail || ('HTTP ' + resp.status));
    }
    return data || {};
  }

  /** 解析成绩输入：只接受用户真实提供的字段 */
  function parseScores(text) {
    var raw;
    try {
      raw = JSON.parse(text);
    } catch (e) {
      throw new Error('成绩不是合法 JSON：' + e.message);
    }
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      throw new Error('成绩应为 { 科目: 分数 } 形式的对象');
    }
    var scores = {};
    Object.keys(raw).forEach(function (name) {
      var v = raw[name];
      if (typeof v === 'number' && isFinite(v)) {
        scores[name] = { score: v };
      } else if (v && typeof v === 'object' && typeof v.score === 'number') {
        scores[name] = Object.assign({}, v);
      } else {
        throw new Error('科目「' + name + '」应为数字，或含 score 字段的对象');
      }
    });
    if (!Object.keys(scores).length) throw new Error('至少需要填写一个科目');
    return scores;
  }

  /**: 把后端的 ISO 时间压成「MM-DD HH:MM」。
   * 关联时间是**次要信息**（用户明确要求「不要喧宾夺主」），所以只在这一行小字里露一下，
   * 不另开字段、不加徽标。 */
  function fmtShortTime(iso) {
    if (!iso) return '';
    try {
      var d = new Date(iso);
      if (isNaN(d.getTime())) return String(iso);
      var p = function (n) { return (n < 10 ? '0' : '') + n; };
      return (d.getMonth() + 1) + '-' + p(d.getDate()) + ' '
             + p(d.getHours()) + ':' + p(d.getMinutes());
    } catch (e) {
      return String(iso);
    }
  }

  function workspaceApp() {
    return {
      tab: 'student',
      busy: false,

      //: 仅供模板调用（次要信息的时间格式化）
      fmtShortTime: fmtShortTime,

      //: generating —— 出题是 40–60s 的慢调用，需要**独立**标记让按钮显示「生成中…」。
      //: 不能借用全局 busy：那会让别的按钮文案一起被改（busy 是四个动作互斥共用的）。
      student: { question: '', topic: '', reply: '', replyTitle: '', reviews: [], err: '', generating: false },

      /* ── 追问对话（2026-09-28）───────────────────────────
         五个 tab 共用同一套组件、参数化角色：外观与交互完全一致，
         只有「对谁说话」不同（见 chatRoles）。

         历史**按 tab 隔离** —— 学情分析与知识库检索讨论的是不同对象，
         混在一起会让上下文互相污染。 */
      chat: {
        student:   { draft: '', busy: false, history: [], hint: '例如：我从哪一步开始想？' },
        analytics: { draft: '', busy: false, history: [], hint: '例如：偏科该怎么补？' },
        rag:       { draft: '', busy: false, history: [], hint: '例如：这段和课上内容的关系？' },
        align:     { draft: '', busy: false, history: [], hint: '例如：这门课为什么没匹配上？' },
        // applying/applyMsg/preview：「填入课表」是写操作 —— 先预览再确认，且可撤销
        plan:      { draft: '', busy: false, history: [], hint: '例如：周末要不要留空？',
                     applying: false, applyMsg: '', preview: null },
      },
      chatRoles: {
        student:   '苏格拉底式辅导',
        analytics: '学情解读',
        rag:       '知识库问答',
        align:     '课程对齐说明',
        plan:      '学习方案说明',
      },
      analytics: {
        scores: '{"数据结构": 92, "计算机组成": 58, "操作系统": 85, "计算机网络": 78}',
        bias: null,
        pace: null,
        err: '',
      },
      rag: { query: '', results: [], stats: {}, err: '', searched: false },
      align: {
        result: null,
        err: '',
        stage: '',
        //: 课表课程名 → true（「已确认」段的勾选态）
        checked: {},
        //: 学习通 course_id → 学生选中的课表课程名（「待确认」段的判断结果）
        choices: {},
        //: 已收集、等待二次确认的关联
        confirming: [],
        savedMsg: '',
        //: 已勾选、等待二次确认的一键建课清单
        createList: [],
        createMsg: '',
      },
      //: 学习方案（P4 · 亮点三：从目标到课表空闲格）
      plan: {
        goal: '',
        //: 显式选定的画像 id —— 从候选里点过之后才非空，避免「猜目标」
        goalId: '',
        goals: [],
        weeks: 8,
        hoursPerDay: 2,
        result: null,
        err: '',
        stage: '',
        matchNote: '',
        //: 「填入我的课表」的写操作状态。必须在初始状态里声明 ——
        //: Alpine 的响应式对**后加键**不敏感（本文件另一处注释也记着这条）。
        applying: false,
        applyMsg: '',
        preview: null,
      },
      //: 事前预警与掌握度回写（P4-6 · 亮点二）
      risk: {
        goal: '',
        weeks: 8,
        //: 每周可学小时（学生自填，速度的兜底来源 B）；留空则走行为/会话数据
        hoursPerWeek: null,
        result: null,
        err: '',
        showTrace: false,
        masteryMsg: '',
      },
      //: 学习计时与成绩录入（P4-6：时长由服务端计时，门槛由学习内容决定）
      track: {
        //: 知识点清单 —— 名称做输入提示、id 做实际提交（手打名称就会打错）
        points: [],
        nodeId: '',
        pending: null,
        guard: null,
        //: 本次打算学多久（分钟）。留空 = 不设目标，界面只显示已过多久、不画假的分母
        plannedMinutes: null,
        //: 学习产物 —— 服务端有内容门槛（少于 10 字不计入时长），必须由人写
        content: '',
        //: 前端只负责把「已经过了多久」画出来；**判定一律以服务端为准**
        elapsed: 0,
        timer: null,
        msg: '',
        level: '',
        result: null,
        err: '',
        //: 成绩录入
        label: '',
        source: 'practice',
        score: null,
        entryMsg: '',
        unmatched: [],
        changes: [],
      },
      //: 成绩录入的独立错误槽 —— 与学习计时共用一个会让同一条错误显示两遍
      entry: { err: '' },
      //: 学习推荐（P5 学习单元 + P6 学习方法；每条带三段式可溯源依据）
      rec: {
        goal: '',
        weeks: 8,
        // 与「学习方案」共用——跨 tab 跳转时会把两边的参数对齐，否则跳过去算的是另一份计划
        hoursPerDay: 2,
        result: null,
        err: '',
        //: 各单元「看依据」的展开状态（按单元索引）
        open: {},
      },

      /** Alpine 自动调用：把可选目标拉下来，省得用户先点一次才看到能选什么 */
      init() {
        this.loadPlanGoals();
        this.loadKnowledgePoints();
        this.refreshPending();
        this.loadRagStats();
      },

      /** 取一次向量库状态，把「嵌入方式」标签变成**事实**而不是写死的文案。
       *
       *  2026-11-09：这个 chip 原先写死「离线降级可用」。RAG 换成 bge-small-zh（ONNX）
       *  之后它仍然显示降级 —— 界面在撒谎，而且正是它让人半年没发现检索其实是词面匹配。
       *  取数失败就保持 '—'，**不猜**（猜出来的「语义」比不显示更糟）。
       */
      loadRagStats() {
        var self = this;
        return getJson('/system/stats').then(function (d) {
          var rag = (d && d.rag) || {};
          if (rag.embedding) {
            self.rag.stats = Object.assign({}, self.rag.stats, {
              total_documents: rag.total_documents,
              embedding: rag.embedding,
              dimension: rag.dimension,
              semantic: rag.semantic,
            });
          }
        }).catch(function () { /* 静默保持占位，不编造后端名 */ });
      },

      /** 统一执行壳：互斥 + 就地把错误落到指定区块 */
      async run(slot, fn) {
        if (this.busy) return;
        this.busy = true;
        this[slot].err = '';
        try {
          await fn();
        } catch (e) {
          this[slot].err = '调用失败：' + e.message;
        } finally {
          this.busy = false;
        }
      },

      /* ── 我的学习 ── */
      genPractice() {
        var self = this;
        return this.run('student', async function () {
          // 2026-10-12 修 D11：出题实测 40–62s（LLM 一次性生成 5 题的题面+解答+提示）。
          // 先给出**即时反馈**，否则这 40 秒里界面毫无变化，被用户当成「点死了」。
          // 注意：只说「递进提示」——界面按苏格拉底原则**不下发参考答案**
          // （后端 schema 里 answer 是 required，但 workspace 侧刻意不渲染它，
          //  与 demo_script 3.1「不直接给答案」一致）。2026-10-12 修正文案口径。
          //
          // ⚠️ 2026-10-12 统一粒度：结果字段契约 = 序号 / 难度 / 知识点 / 题面 / 递进提示，
          // 与控制台「执行看板」的 formatExerciseSet（execution-board.js）**逐字一致**。
          // 此前两处字段不同（控制台多排了知识点/解题思路/参考答案，工作台连知识点都没有），
          // 同一份数据两个界面给出不同粒度的结果 —— 现已收敛。
          var topic = self.student.topic || self.student.question || '数据结构';
          self.student.generating = true;
          self.student.replyTitle = '自测练习 · 生成中';
          self.student.reply = '正在按「' + topic + '」生成 5 道题（含递进提示），'
            + '通常需要 30–60 秒，请稍候 —— 这不是卡住。';
          var d;
          try {
            d = await post('/student/practice', { topic: topic, count: 5 });
          } finally {
            self.student.generating = false;
          }
          var list = d.exercises || [];
          self.student.replyTitle = '自测练习 · ' + list.length + ' 道';
          self.student.reply = list.length
            ? list.map(function (e, i) {
                var head = (i + 1) + '. [' + (e.difficulty || 'medium') + ']'
                  + (e.knowledge_point ? ' · 知识点：' + e.knowledge_point : '');
                var hints = (e.hints || []).map(function (h, k) { return '    提示' + (k + 1) + '：' + h; }).join('\n');
                return head + '\n' + (e.question || '') + (hints ? '\n' + hints : '');
              }).join('\n\n')
            : JSON.stringify(d, null, 2);
        });
      },

      studentTutor() {
        var self = this;
        return this.run('student', async function () {
          var d = await post('/student/tutor', {
            question: self.student.question,
            topic: self.student.topic,
          });
          self.student.replyTitle = '苏格拉底式辅导';
          self.student.reply = d.reply || JSON.stringify(d, null, 2);
        });
      },

      getLearningPath() {
        var self = this;
        return this.run('student', async function () {
          var d = await post('/student/learning-path', {
            student_id: 's1',
            mastery: {},
            course_week: 5,
          });
          self.student.replyTitle = '学习路径推荐';
          self.student.reply = d.summary || JSON.stringify(d, null, 2);
        });
      },

      getReviewsToday() {
        var self = this;
        return this.run('student', async function () {
          var d = await post('/student/reviews-today', {});
          self.student.reviews = d.reviews || [];
          if (!self.student.reviews.length) {
            self.student.replyTitle = '今日复习';
            self.student.reply = '今日没有到期的复习项。';
          }
        });
      },

      /* ── 学情分析 ── */
      biasCheck() {
        var self = this;
        return this.run('analytics', async function () {
          var scores = parseScores(self.analytics.scores);
          self.analytics.bias = await post('/analytics/bias-check', { scores: scores });
        });
      },

      paceCheck() {
        var self = this;
        return this.run('analytics', async function () {
          self.analytics.pace = await post('/analytics/pace', {
            schedule: [
              { week: 1, topic: '绪论', points: ['intro_ds'] },
              { week: 2, topic: '线性表', points: ['linear_list'] },
              { week: 3, topic: '栈与队列', points: ['stack'] },
              { week: 4, topic: '树与二叉树', points: ['tree'] },
              { week: 5, topic: '图', points: ['graph'] },
            ],
            course_week: 5,
            mastery: {},
            activity: { completed_assignments: 3, total_assignments: 5, avg_score: 78 },
          });
        });
      },

      /* ── 知识库检索 ── */
      ragSearch() {
        var self = this;
        return this.run('rag', async function () {
          var d = await post('/rag/search', { query: self.rag.query, top_k: 5 });
          self.rag.results = d.results || [];
          self.rag.stats = d.stats || {};
          self.rag.searched = true;
        });
      },

      /* ── 课程对齐（课表为主 · 学习通为辅） ──
       *
       * 这一段的产出**不是**「往课表塞课程」，而是「课表课程 ↔ 学习通课程」的关联：
       * 课表是学生自己的主体数据（含时间地点），学习通只负责确认「是不是同一门」，
       * 之后智能体才能按课程抓它的作业、再据此生成个性化学习方案。
       * 因此写入目标是 /api/courses/links（智能体侧关联表），而不是课表桥接的 import。
       */

      /** 跑对齐。force=true 时忽略缓存重新抓学习通（抓取会弹浏览器，30–60 秒） */
      runAlign(force) {
        var self = this;
        return this.run('align', async function () {
          self.align.savedMsg = '';
          self.align.confirming = [];
          self.align.stage = force
            ? '正在重新抓取学习通课程（会弹出浏览器窗口，约 30-60 秒），请勿关闭窗口…'
            : '正在读取课表并抓取学习通课程（首次抓取会弹出浏览器窗口，约 30-60 秒）…';
          try {
            var d = await post('/courses/align', { refresh: !!force });
            if (!d.ok) throw new Error(d.friendly || d.detail || d.error || '对齐失败');
            self.align.result = d;
            self.applyDefaultPicks(d);
          } catch (e) {
            // 学习通侧不可用（会话过期 / 未绑定账号）是**常见状态**，不是崩溃：
            // 用学生能看懂的口径说话，原始原因附在后面便于排查。
            // 曾经这里直接把 `ConnectorError: 课程列表 iframe 被重定向回登录页…`
            // 甩在界面上（2026-10-26 修）。
            var msg = String((e && e.message) || '');
            if (/不可用|未绑定|登录|503/.test(msg)) {
              self.align.err = '学习通当前不可用：' + msg
                + '（在「设置」里重新绑定学习通后，再点一次「开始对齐」）';
            } else {
              throw e;  // 其它错误仍交给 run() 的统一壳，口径保持一致
            }
          } finally {
            self.align.stage = '';
          }
        });
      },

      /** 默认勾选「已确认且尚未关联」的课程 —— 名称完全一致，风险最低 */
      applyDefaultPicks(d) {
        var checked = {};
        ((d && d.sections && d.sections.confirmed) || []).forEach(function (row) {
          if (!row.linked && row.matched_name) checked[row.matched_name] = true;
        });
        this.align.checked = checked;
        this.align.choices = {};
      },

      /** 「待确认」段的下拉选项：先排对齐算法给的候选，再补上课表里的其余课程 */
      fuzzyOptions(row) {
        var out = [];
        var seen = {};
        (row.candidates || []).forEach(function (c) {
          if (c.name && !seen[c.name]) {
            seen[c.name] = 1;
            out.push({
              name: c.name,
              hint: (typeof c.score === 'number') ? Math.round(c.score * 100) + '%' : '',
            });
          }
        });
        var all = (this.align.result && this.align.result.timetable_courses) || [];
        all.forEach(function (c) {
          if (c.course_name && !seen[c.course_name]) {
            seen[c.course_name] = 1;
            out.push({ name: c.course_name, hint: (c.slots || []).join(' / ') });
          }
        });
        return out;
      },

      /** 收集当前勾选/选择结果，转成待提交的关联记录 */
      collectLinks() {
        var self = this;
        var r = this.align.result;
        if (!r) return [];
        var out = [];
        ((r.sections && r.sections.confirmed) || []).forEach(function (row) {
          if (self.align.checked[row.matched_name] !== true) return;
          out.push({
            timetable_course_name: row.matched_name,
            chaoxing_course_id: row.course_id,
            chaoxing_clazz_id: row.clazz_id,
            chaoxing_name: row.name,
            teacher: row.teacher,
          });
        });
        ((r.sections && r.sections.fuzzy) || []).forEach(function (row) {
          var pick = self.align.choices[row.course_id];
          if (!pick) return;
          out.push({
            timetable_course_name: pick,
            chaoxing_course_id: row.course_id,
            chaoxing_clazz_id: row.clazz_id,
            chaoxing_name: row.name,
            teacher: row.teacher,
          });
        });
        return out;
      },

      pickedCount() {
        return this.collectLinks().length;
      },

      /** 第一步：收集勾选 → 进二次确认条（不直接写库） */
      prepareSave() {
        var links = this.collectLinks();
        this.align.savedMsg = '';
        if (!links.length) {
          this.align.confirming = [];
          this.align.err = '还没有选中任何课程：已确认段默认已勾选，待确认段请先选好对应的课表课程。';
          return;
        }
        this.align.err = '';
        this.align.confirming = links;
      },

      /** 第二步：学生点「确认建立」后才真正写库 */
      commitSave() {
        var self = this;
        var links = this.align.confirming;
        if (!links.length) return;
        return this.run('align', async function () {
          self.align.stage = '正在保存关联…';
          try {
            // 关联**按学期**存：带上本次对齐的基准学期，
            // 免得换学期后旧 courseid 被当成仍然有效（学习通每学期重新开课）
            var semester = (self.align.result && self.align.result.semester) || '';
            var d = await post('/courses/links',
              { confirmed: true, semester: semester, links: links });
            self.align.confirming = [];
            self.align.savedMsg = d.summary || ('已保存 ' + links.length + ' 条关联');
            // 回读一次刷新「已关联」标签（幂等：重复保存不会新增条目）
            var fresh = await post('/courses/align', {});
            if (fresh.ok) {
              self.align.result = fresh;
              self.applyDefaultPicks(fresh);
            }
          } finally {
            self.align.stage = '';
          }
        });
      },

      /* ── 一键建课（「不在课表」段的动作） ──
       *
       * 只在课表里建**空白课程卡**：有课程名与教师，**没有上课时间**。
       * 桥接侧 week_day 存 NULL、time_slot 存空串，课表页据此把它列进「待排课」。
       * 刻意不编一个占位时段 —— 那会让课表看起来已经安排好，
       * 而学生其实还没决定什么时候上，属于假信息。
       */

      isPickedForCreate(name) {
        return this.align.createList.some(function (c) { return c.course_name === name; });
      },

      pickCreate(row) {
        var name = row.name;
        if (this.isPickedForCreate(name)) {
          this.align.createList = this.align.createList.filter(function (c) {
            return c.course_name !== name;
          });
        } else {
          this.align.createList = this.align.createList.concat([
            { course_name: name, teacher: row.teacher || '' },
          ]);
        }
        this.align.createMsg = '';
      },

      commitCreate() {
        var self = this;
        var courses = this.align.createList;
        if (!courses.length) return;
        return this.run('align', async function () {
          self.align.stage = '正在课表里建课…';
          try {
            var semester = (self.align.result && self.align.result.semester) || '';
            var d = await post('/courses/create',
              { confirmed: true, semester: semester, courses: courses });
            if (!d.ok) throw new Error(d.friendly || d.detail || d.error || '建课失败');
            self.align.createList = [];
            self.align.createMsg = d.summary || ('已在课表建好 ' + courses.length + ' 门课程');
            // 课表课程变了 → 重跑对齐，让四段与候选选择器同步
            // （新建的课这时已经能被关联，学生可以接着点「建立关联」）
            var fresh = await post('/courses/align', {});
            if (fresh.ok) {
              self.align.result = fresh;
              self.applyDefaultPicks(fresh);
            }
          } finally {
            self.align.stage = '';
          }
        });
      },

      /* ── 学习方案（P4 · 亮点三） ── */

      dayLabel(n) {
        return ['周一', '周二', '周三', '周四', '周五', '周六', '周日'][n - 1] || ('第' + n + '天');
      },

      /** 把 `planned` 的任务摊成「周 → 时段」结构，供模板按周渲染。
       * 后端给的是一条条任务（含各自的 sessions），而学生看计划是按周看的 ——
       * 这层转换只做展示分组，不重算任何排程结论。 */
      planWeeks() {
        var r = this.plan.result;
        if (!r || !r.planned) return [];
        var byWeek = {};
        r.planned.forEach(function (t) {
          (t.sessions || []).forEach(function (s) {
            if (!byWeek[s.week]) byWeek[s.week] = [];
            byWeek[s.week].push({
              week_day: s.week_day,
              period: s.period,
              minutes: s.minutes,
              node_name: t.node_name,
              ability_name: (t.ability && t.ability.name) || '',
            });
          });
        });
        return Object.keys(byWeek).map(Number).sort(function (a, b) { return a - b; })
          .map(function (w) {
            var items = byWeek[w].sort(function (a, b) {
              return a.week_day - b.week_day || a.period - b.period;
            });
            var mins = items.reduce(function (sum, it) { return sum + it.minutes; }, 0);
            return {
              week: w,
              items: items,
              count: items.length,
              hours: Math.round(mins / 6) / 10,
            };
          });
      },

      /** 点候选目标 = 显式指定画像 id，之后不再走关键词匹配（不硬猜） */
      pickGoal(g) {
        this.plan.goalId = g.id;
        this.plan.goal = g.name;
        this.plan.matchNote = '';
      },

      /** 拉可选目标。拿不到不影响主流程（用户仍可直接输入目标文本） */
      async loadPlanGoals() {
        try {
          var resp = await fetch(API + '/student/study-plan/goals');
          var d = await resp.json();
          this.plan.goals = d.goals || [];
        } catch (e) {
          /* 静默：目标清单是便利项，不是必需项 */
        }
      },

      genStudyPlan() {
        var self = this;
        return this.run('plan', function () { return self._fetchPlan(); });
      },

      // ── 填入我的课表（写操作：先预览 → 学生确认 → 才写入；且可整批撤销）──

      _planPayload(extra) {
        var self = this;
        var body = {
          goal: self.plan.goal,
          goal_id: self.plan.goalId,
          weeks_remaining: self.plan.weeks || 8,
          hours_per_day: self.plan.hoursPerDay || 2,
          // 学期取方案里解析出来的那个（后端按 rank_semesters 自动选）。
          // 不传会让写入端点无从判断写给哪个学期 —— 真实点击路径曾恒定 400。
          semester: (self.plan.result && self.plan.result.semester) || '',
        };
        if (extra) Object.keys(extra).forEach(function (k) { body[k] = extra[k]; });
        return body;
      },

      /**
       * 「填入我的课表」不可用的原因（空串 = 可用）。
       *
       * 后端在方案不完整时会 409 拒绝写入 —— 刻意如此（不把半截计划写进真实课表）。
       * 但等学生点了才报错等于让人白点一次，所以这里提前把**为什么**和**怎么办**
       * 写在按钮旁，并把按钮置灰。
       */
      planBlockReason() {
        var r = this.plan.result;
        if (!r) return '先在上面生成一次方案';
        var status = r.status || '';
        if (status === 'need_goal') return '还没确定目标：先在目标里选一个，再生成方案';
        if (status === 'already_mastered') return '这些知识点你已经掌握了，没有要排进课表的时段';
        if (status === 'infeasible') {
          var deferred = (r.deferred || []).length;
          var partial = (r.planned || []).filter(function (t) { return t && t.partial; }).length;
          var why = [];
          if (deferred) why.push(deferred + ' 个知识点排不进去');
          if (partial) why.push(partial + ' 个只排了一部分');
          return '学时不够，方案不完整' + (why.length ? '（' + why.join('、') + '）' : '')
            + ' —— 多留几周或调大每天可学时长，再生成一次';
        }
        if (status !== 'ok') return '方案状态为 ' + (status || '未知') + '，暂时不能写入';
        if (!(r.planned && r.planned.length)) return '方案里还没有排定的学习时段';
        return '';
      },

      async applyPlanToTimetable() {
        var self = this;
        if (self.planBlockReason()) return;      // 置灰按钮的兜底（回车/脚本触发也拦住）
        self.plan.applying = true;
        self.plan.applyMsg = '';
        self.plan.preview = null;
        try {
          var d = await post('/student/study-plan/apply', self._planPayload());
          if (d && d.stage === 'preview' && d.confirm_required) {
            self.plan.preview = d;            // 先把要改的格子摊开给学生看
          } else {
            self.plan.applyMsg = (d && d.friendly) || '没有可写入的格子';
          }
        } catch (e) {
          // 早先这里只有 finally：409/400 会变成未捕获的 promise rejection，
          // 学生点了按钮**什么反应都没有**（2026-11-02 实测）。
          var d2 = (e && e.payload) || {};
          self.plan.applyMsg = d2.friendly || (e && e.message) || '写入失败';
        } finally {
          self.plan.applying = false;
        }
      },

      async confirmApplyPlan() {
        var self = this;
        self.plan.applying = true;
        try {
          var d = await post('/student/study-plan/apply', self._planPayload({ confirm: true }));
          self.plan.preview = null;
          self.plan.applyMsg = (d && d.friendly) || '已写入';
        } catch (e) {
          var d2 = (e && e.payload) || {};
          self.plan.applyMsg = d2.friendly || (e && e.message) || '写入失败';
        } finally {
          self.plan.applying = false;
        }
      },

      async undoPlanFromTimetable() {
        var self = this;
        self.plan.applying = true;
        try {
          var d = await post('/student/study-plan/undo', {
            goal: self.plan.goal,
            semester: (self.plan.result && self.plan.result.semester) || '',
          });
          self.plan.preview = null;
          self.plan.applyMsg = (d && d.friendly) || '已撤销';
        } catch (e) {
          var d2 = (e && e.payload) || {};
          self.plan.applyMsg = d2.friendly || (e && e.message) || '撤销失败';
        } finally {
          self.plan.applying = false;
        }
      },

      /**
       * 取方案的核心（不含 run 壳）—— 同上，跨 tab 跳转要复用它。
       * 参数一律从 `plan` 状态槽读，所以调用方只要先把参数摆好。
       */
      async _fetchPlan() {
        var self = this;
        self.plan.stage = '正在读课表并排程…';
        try {
          var d = await post('/student/study-plan', {
            goal: self.plan.goal,
            goal_id: self.plan.goalId,
            weeks_remaining: self.plan.weeks || 8,
            hours_per_day: self.plan.hoursPerDay || 2,
          });
          self.plan.result = d;
          self.plan.matchNote = (d.goal_match && d.goal_match.note) || '';
          // 目标没匹配上时，后端会把候选清单带回来 —— 直接铺在输入框下面
          if (d.status === 'need_goal' && d.goal_match && d.goal_match.candidates) {
            self.plan.goals = d.goal_match.candidates;
          }
          if (d.status === 'need_goal') self.plan.goalId = '';
        } finally {
          self.plan.stage = '';
        }
      },

      /**
       * 从推荐跳到学习方案：**必须带上同一个目标与参数**。
       * 否则跳过去看到的是另一份计划的排期 —— 「推荐页说第 3 周、方案页说第 5 周」
       * 这种矛盾里，有一半就是这么来的。
       *
       * 先切 tab 再加载：万一取数失败，学生已经在目标页面上，能看到那条错误；
       * 反过来（先加载后切）错误会落在看不见的地方。
       *
       * ⚠️ 2026-10-26：原来 ``tab = 'plan'`` —— 可工作台只有四个 tab
       * （我的学习 / 学情分析 / 知识库检索 / 课程对齐），「学习方案」是在
       * 「我的学习」里的一块面板。跳到一个不存在的 tab 会让整页空白，
       * 看起来像"点了没反应"。改为切到 student 再滚到方案区。
       */
      goPlanFromRec() {
        var self = this;
        self.tab = 'student';
        return this.run('plan', async function () {
          self.plan.goal = self.rec.goal;
          // 目标换了一个，之前选定的画像 id 不再适用，必须清掉
          self.plan.goalId = '';
          self.plan.weeks = self.rec.weeks || 8;
          self.plan.hoursPerDay = self.rec.hoursPerDay || 2;
          await self._fetchPlan();
          await self.$nextTick();
          var el = document.getElementById('s-plan');
          if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
        });
      },

      /** 从学习方案跳到推荐（先动哪一块），并滚到推荐区。 */
      goRecFromPlan() {
        var self = this;
        // 推荐面板同样挂在「我的学习」里（原写 analytics，会切到学情分析、
        // 把滚动目标留在另一个 tab 里，等于什么都没滚）
        self.tab = 'student';
        return this.run('rec', async function () {
          self.rec.goal = self.plan.goal;
          self.rec.weeks = self.plan.weeks || 8;
          self.rec.hoursPerDay = self.plan.hoursPerDay || 2;
          await self._fetchRec();
          // 跳过来若不滚动，学生看到的是页面顶部，会以为「什么都没发生」
          await self.$nextTick();
          var el = document.getElementById('a-rec');
          if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
        });
      },

      /* ── 事前预警与掌握度回写（P4-6 · 亮点二） ── */

      verdictLabel() {
        var v = this.risk.result && this.risk.result.verdict;
        var labels = {
          on_track: '来得及',
          tight: '偏紧',
          at_risk: '来不及',
          insufficient_data: '数据不足',
        };
        return labels[v] || (v || '');
      },

      runForecast() {
        var self = this;
        return this.run('risk', async function () {
          var body = {
            goal: self.risk.goal,
            weeks_remaining: self.risk.weeks || 8,
          };
          // 只在学生真的填了才传 —— 留空表示「用行为数据估速度」
          if (self.risk.hoursPerWeek) body.hours_per_week = self.risk.hoursPerWeek;
          self.risk.result = await post('/student/risk-forecast', body);
        });
      },

      applyReviewsToMastery() {
        var self = this;
        return this.run('risk', async function () {
          var d = await post('/student/mastery/apply-reviews', {});
          var count = d.mastery ? Object.keys(d.mastery).length : 0;
          self.risk.masteryMsg = (d.summary || '已回写')
            + '（当前掌握度覆盖 ' + count + ' 个知识点）';
        });
      },

      /* ── 学习计时与成绩录入（P4-6） ── */

      /** 知识点清单：名称做输入提示，id 做实际提交 —— 手打名称就会打错 */
      async loadKnowledgePoints() {
        try {
          var d = await getJson('/student/knowledge-points');
          this.track.points = d.nodes || [];
        } catch (e) {
          /* 静默：清单是便利项。没有它仍可直接填知识点 id，只是容易填错 */
        }
      },

      /** 名称 → id。填的就是 id 时原样返回（两种输入都接受） */
      nodeIdByName(name) {
        var hit = this.track.points.filter(function (n) { return n.name === name; })[0];
        return hit ? hit.id : '';
      },

      /** 刷新页面后恢复「进行中」的计时 —— 计时在服务端，不该因为刷新而丢 */
      async refreshPending() {
        try {
          var d = await getJson('/student/study-session/pending');
          this.track.pending = d.pending || null;
          this.track.guard = d.guard || null;
          if (this.track.pending) {
            this.track.nodeId = this.track.pending.node_id;
            this.startTicker();
          }
        } catch (e) {
          /* 静默：没有进行中的会话是正常状态 */
        }
      },

      startTicker() {
        var self = this;
        this.stopTicker();
        var tick = function () {
          if (!self.track.pending) { self.track.elapsed = 0; return; }
          var began = new Date(self.track.pending.started_at).getTime();
          self.track.elapsed = isNaN(began) ? 0 : Math.max(0, (Date.now() - began) / 60000);
        };
        tick();
        // 10 秒一跳：这是**展示**用的秒表，判定不看它，所以不需要更密的刷新
        this.track.timer = setInterval(tick, 10000);
      },

      stopTicker() {
        if (this.track.timer) { clearInterval(this.track.timer); this.track.timer = null; }
      },

      elapsedMinutes() {
        return Math.floor(this.track.elapsed || 0);
      },

      /** 进度只用于「看着有反馈」，到 100% 不等于算数 —— 算数由服务端判定 */
      trackPct() {
        var req = this.track.guard ? this.track.guard.required_minutes : 0;
        if (!req) return 0;
        return Math.min(100, Math.round((this.track.elapsed || 0) / req * 100));
      },

      startStudy() {
        var self = this;
        return this.run('track', async function () {
          self.track.msg = '';
          self.track.level = '';
          self.track.result = null;
          var nodeId = self.nodeIdByName(self.track.nodeId) || self.track.nodeId;
          var d = await post('/student/study-session/start', {
            node_id: nodeId,
            // undefined 会被 JSON.stringify 丢掉 —— 「没填目标」就该真的不传
            planned_minutes: self.track.plannedMinutes || undefined,
          });
          if (d.ok === false) {
            // 冲突 / 冷却：不是错误，是「现在还不能开始」—— 用自己的样式呈现
            self.track.level = d.conflict ? 'conflict' : 'cooldown';
            self.track.msg = d.message || '';
            self.track.pending = d.pending || self.track.pending;
            self.track.guard = d.guard || self.track.guard;
            if (self.track.pending) {
              self.track.nodeId = self.track.pending.node_id;
              self.startTicker();
            }
            return;
          }
          self.track.pending = d.pending;
          self.track.guard = d.guard;
          self.track.msg = d.message || '';
          self.startTicker();
        });
      },

      finishStudy() {
        var self = this;
        return this.run('track', async function () {
          self.track.msg = '';
          self.track.level = '';
          var nodeId = self.track.pending ? self.track.pending.node_id : self.track.nodeId;
          // 服务端要**学习产物**：没有它就不计入时长（门槛在服务端，这里只负责如实提交）
          var d = await post('/student/study-session/finish', {
            node_id: self.nodeIdByName(nodeId) || nodeId,
            content: self.track.content,
          });
          self.track.result = d;
          self.track.level = d.verdict ? d.verdict.level : '';
          self.track.msg = d.message || '';
          if (d.ok) {
            self.track.pending = null;
            self.track.guard = null;
            self.track.content = '';
            self.stopTicker();
            self.track.elapsed = 0;
          } else if (d.verdict && d.verdict.keep_pending) {
            // 没到门槛：会话保留，接着学 —— 秒表不停，笔记留着让人补
            self.startTicker();
          } else {
            self.track.pending = null;
            self.stopTicker();
          }
        });
      },

      cancelStudy() {
        var self = this;
        return this.run('track', async function () {
          var nodeId = self.track.pending ? self.track.pending.node_id : self.track.nodeId;
          // 服务端要收 session_id；界面只有知识点名，故按 node_id 让它自己找
          await post('/student/study-session/cancel', {
            node_id: self.nodeIdByName(nodeId) || nodeId,
          });
          self.track.pending = null;
          self.track.guard = null;
          self.track.result = null;
          self.track.level = '';
          self.track.msg = '已放弃这次计时（不计入学时）。';
          self.stopTicker();
          self.track.elapsed = 0;
        });
      },

      entryEvidence() {
        var self = this;
        return this.run('entry', async function () {
          self.track.entryMsg = '';
          self.track.unmatched = [];
          self.track.changes = [];
          var d = await post('/student/mastery/apply-evidence', {
            items: [{
              label: self.track.label,
              score: self.track.score,
              source: self.track.source,
            }],
          });
          self.track.entryMsg = d.summary || '已录入';
          self.track.unmatched = d.unmapped || [];
          self.track.changes = d.changes || [];
        });
      },

      /* ── 学习推荐（P5 + P6） ── */

      genRecommendations() {
        var self = this;
        return this.run('rec', function () { return self._fetchRec(); });
      },

      /**
       * 取推荐的核心（不含 run 壳）。
       *
       * 抽出来是因为跨 tab 跳转也要用它 —— 而 run 有 busy 互斥，
       * 在 run 里再调一次 run 会被静默拦掉（什么也不做，看起来像「点了没反应」）。
       */
      async _fetchRec() {
        var self = this;
        self.rec.open = {};
        // 不调大模型：纯本地计算（零额度、结果确定、可断言）
        self.rec.result = await post('/student/recommendations', {
          goal: self.rec.goal,
          weeks_remaining: self.rec.weeks || 8,
          hours_per_day: self.rec.hoursPerDay || 2,
        });
      },

      recToggle(i) {
        // 整体替换而非就地改键 —— Alpine 的响应式对「新增键」不敏感
        var next = Object.assign({}, this.rec.open);
        next[i] = !next[i];
        this.rec.open = next;
      },

      recCourses(unit) {
        if (!unit.courses_checked) return '课表未读';
        if (!unit.courses.length) return '课表里没有直接对应这一章的课';
        return '课表：' + unit.courses
          .map(function (c) { return '《' + c.course_name + '》'; })
          .join('、');
      },

      /* ── 追问对话（2026-09-28）───────────────────────────
         五个 tab 共用这一对方法，靠 tabKey 区分角色与历史。

         刻意**不套 run()**：run() 是全局 busy 互斥，套进去会让
         「一个 tab 正在对话时，其他 tab 全都点不动」——这是工作台
         一贯的坑（嵌套 run 被静默拦掉，表现为「点了没反应」）。
         所以这里自己管 busy，且只锁当前 tab。 */

      /** 取该 tab 当前结果的背景摘要。没有它，「为什么」这类追问无法被理解。 */
      chatContext(tabKey) {
        var d = this[tabKey];
        if (!d) return '';
        try {
          return JSON.stringify(d).slice(0, 2000);
        } catch (e) {
          return '';
        }
      },

      async sendChat(tabKey) {
        var st = this.chat[tabKey];
        var text = (st.draft || '').trim();
        if (!text || st.busy) return;
        st.busy = true;
        st.draft = '';
        st.history.push({ role: 'user', content: text });
        // Alpine 对「整体替换」最敏感；就地 push 有时不触发重渲染
        st.history = st.history.slice();
        try {
          var d = await post('/chat/ask', {
            role: tabKey,
            question: text,
            context: this.chatContext(tabKey),
            conversation_history: st.history.slice(0, -1),
          });
          st.history.push({ role: 'assistant', content: d.reply || '（没有回复内容）' });
        } catch (e) {
          st.history.push({ role: 'assistant', content: '（未成功）' + e.message });
          // 失败时把输入还回去 —— 否则用户打的一大段话被清空，只能重打，
          // 表现为「发了一次就再也发不出去了」（2026-09-28 反馈）
          st.draft = text;
        } finally {
          st.busy = false;
          st.history = st.history.slice();
        }
      },

      clearChat(tabKey) {
        this.chat[tabKey].history = [];
      },
    };
  }

  window.workspaceApp = workspaceApp;
})();
