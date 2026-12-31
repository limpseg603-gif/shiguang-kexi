/* ═══════════════════════════════════════
 * login.js —— 登录页接线（纯 vanilla）
 * ═══════════════════════════════════════
 *
 * 凭据由智能体转交课表系统的 Django authenticate() 判定；
 * 本页只负责采集、显示可读错误、以及登录成功后跳回原目标页。
 */

(function () {
  'use strict';

  var form = document.getElementById('login-form');
  if (!form) return;

  var userInput = document.getElementById('login-username');
  var passInput = document.getElementById('login-password');
  var submitBtn = document.getElementById('login-submit');
  var errorBox = document.getElementById('login-error');
  var hintBox = document.getElementById('login-hint');

  /* 落点：?next=... 必须是站内相对路径（与服务端的 _safe_next 同一条口径） */
  function readNext() {
    var raw = new URLSearchParams(window.location.search).get('next') || '';
    if (raw.charAt(0) !== '/' || raw.indexOf('//') === 0 || raw.indexOf('\\') >= 0) {
      return '/console';
    }
    return raw;
  }

  function showError(text) {
    if (!errorBox) return;
    errorBox.textContent = text || '';
    errorBox.hidden = !text;
  }

  /* 从上游带过来的原因（例如免密跳转时课表服务不可达），只展示一次 */
  (function showUpstreamReason() {
    var err = new URLSearchParams(window.location.search).get('err') || '';
    if (err && hintBox) {
      hintBox.textContent = err;
      hintBox.hidden = false;
    }
  })();

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    showError('');

    var username = (userInput.value || '').trim();
    var password = passInput.value || '';
    if (!username || !password) {
      showError('请填写用户名与密码');
      return;
    }

    submitBtn.disabled = true;
    submitBtn.textContent = '正在验证…';

    fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: username, password: password, next: readNext() }),
    })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && d.ok) {
          window.location.href = d.redirect || readNext();
          return;
        }
        showError((d && d.detail) || '登录失败，请稍后重试');
        submitBtn.disabled = false;
        submitBtn.textContent = '登录';
        passInput.value = '';
        passInput.focus();
      })
      .catch(function (e) {
        showError('无法连接到智能体服务：' + e.message);
        submitBtn.disabled = false;
        submitBtn.textContent = '登录';
      });
  });

  if (userInput) userInput.focus();
})();
