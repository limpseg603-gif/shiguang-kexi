/**
 * HarnessSocket —— Harness 执行的 WebSocket 客户端（T3 契约 v2 加固）
 *
 * 事件契约（任务书 T3 六类 + step_failed）：
 *   intent_parsed / plan_created / step_started / step_completed /
 *   step_failed / approval_required / execution_completed
 *
 * 审批衔接（T2 锁定）：
 *   WS 收到 approval_required → 渲染审批卡片 → 用户点击 通过/拒绝
 *   → POST /api/approval/{request_id}/decide（同步恢复执行）
 *   → 响应内 report 即最终执行报告 → 渲染收尾
 *
 * v2 变更（缺陷修复，对照会话总结 011 的 B 表）：
 *   B8  execute() 的 Promise **一定结算** —— onerror / onclose 都会结算，
 *       并加 settled 守卫防止重复结算。旧版 onclose 只把 _ws 置空，
 *       后端中途断开时 Promise 永不 settle，界面永久停在「连接中…」。
 *       onclose 附带 close code/reason，错误信息可定位。
 *   B11 移除已死的 createHarnessBoard —— 看板渲染职责由执行看板页承担，
 *       本文件只负责连接与事件分发。
 *
 * 依赖：无。全局导出 window.HarnessSocket。
 *
 * ⚠️ 2026-10-25 恢复说明：磁盘事故后本文件为「语句级交错」残片（注释与代码互相穿插），
 * 无法机械还原，按上述契约与残片语义重建。默认角色刻意取 student ——
 * 本产品是纯学生端，旧版写 'teacher' 会让漏传 role 的调用方以教师身份执行整条链路。
 */

(function () {
  'use strict';

  var EVENT_TYPES = [
    'intent_parsed',
    'plan_created',
    'step_started',
    'step_completed',
    'step_failed',
    'approval_required',
    'execution_completed',
  ];

  function HarnessSocket(wsUrl) {
    this.wsUrl = wsUrl || HarnessSocket.defaultUrl();
    this._ws = null;
    // 无原型对象：事件名不会撞到 toString / constructor 等内置键
    this._handlers = Object.create(null);
  }

  HarnessSocket.defaultUrl = function () {
    var proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
    return proto + location.host + '/ws/harness';
  };

  /** 订阅事件；type 传 '*' 订阅全部。返回取消订阅函数。 */
  HarnessSocket.prototype.on = function (type, fn) {
    if (!this._handlers[type]) this._handlers[type] = new Set();
    this._handlers[type].add(fn);
    var self = this;
    return function off() {
      if (self._handlers[type]) self._handlers[type].delete(fn);
    };
  };

  HarnessSocket.prototype._emit = function (evt) {
    var direct = this._handlers[evt.type];
    if (direct) direct.forEach(function (fn) { fn(evt); });
    var all = this._handlers['*'];
    if (all) all.forEach(function (fn) { fn(evt); });
  };

  /**
   * 发起一次执行。
   *
   * @returns {Promise<object>} execution_completed 时 resolve(evt.data)；
   *   服务端 error 事件、连接失败、连接中途关闭都会 reject(Error)。
   *   无论走哪条路径，Promise 必定结算（B8）。
   */
  HarnessSocket.prototype.execute = function (input, options) {
    var self = this;
    var opts = options || {};
    var role = opts.role || 'student';

    return new Promise(function (resolve, reject) {
      var settled = false;
      function done(fn, arg) {
        if (settled) return;
        settled = true;
        fn(arg);
      }

      var ws;
      try {
        ws = new WebSocket(self.wsUrl);
      } catch (e) {
        reject(new Error('无法建立 WebSocket：' + e.message));
        return;
      }
      self._ws = ws;

      ws.onopen = function () {
        ws.send(JSON.stringify({ input: input, role: role }));
      };

      ws.onmessage = function (msg) {
        var evt;
        try {
          evt = JSON.parse(msg.data);
        } catch (e) {
          return;  // 非法帧忽略，不打断事件流
        }
        if (!evt || !evt.type) return;

        self._emit(evt);

        if (evt.type === 'execution_completed') done(resolve, evt.data);
        if (evt.type === 'error') done(reject, new Error(evt.error || '服务端返回未知错误'));
      };

      ws.onerror = function () {
        done(reject, new Error('WebSocket 连接失败'));
      };

      ws.onclose = function (e) {
        self._ws = null;
        // 正常收尾时 execution_completed 已 resolve，此处 done 是空操作；
        // 只有在未拿到终态就断开时才真正结算，避免界面悬停在「连接中…」
        var why = e && (e.reason || (e.code ? 'code ' + e.code : ''));
        done(reject, new Error('连接已关闭' + (why ? '（' + why + '）' : '') + '，未收到执行结果'));
      };
    });
  };

  /** 主动断开（页面卸载 / 用户取消时调用）。 */
  HarnessSocket.prototype.close = function () {
    if (this._ws) {
      try { this._ws.close(); } catch (e) { /* 已关闭 */ }
      this._ws = null;
    }
  };

  HarnessSocket.EVENT_TYPES = EVENT_TYPES;

  // 全局导出（无构建工具，直接 script 标签引入）
  window.HarnessSocket = HarnessSocket;
})();
