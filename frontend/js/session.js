/* ═══════════════════════════════════════
 * session.js —— 导航栏的登录态（各页共用，纯 vanilla）
 * ═══════════════════════════════════════
 *
 * 页面只需放一个占位元素：
 *     <span class="nav-session" data-nav-session></span>
 * 本脚本会填入「登录」或「昵称 · 退出」。
 *
 * 约定：
 *   · 取不到登录态时**静默留空** —— 导航不该因为一次取数失败就显示报错
 *   · 用户名/昵称一律用 textContent 写入，不拼 HTML（避免把后端数据当标记解析）
 *   · 零 emoji；样式类名与 LumiClay 的 btn/chip 体系保持一致
 */

(function () {
  'use strict';

  var slots = document.querySelectorAll('[data-nav-session]');
  if (!slots.length) return;

  function render(state) {
    Array.prototype.forEach.call(slots, function (slot) {
      while (slot.firstChild) slot.removeChild(slot.firstChild);

      if (state && state.logged_in) {
        var name = document.createElement('span');
        name.className = 'nav-session-name';
        name.textContent = state.nickname || state.username || '';
        name.title = state.username || '';

        var out = document.createElement('button');
        out.type = 'button';
        out.className = 'nav-session-logout';
        out.textContent = '退出';
        out.addEventListener('click', function () {
          out.disabled = true;
          fetch('/api/auth/logout', { method: 'POST' })
            .then(function () { window.location.reload(); })
            .catch(function () { out.disabled = false; });
        });

        slot.appendChild(name);
        slot.appendChild(out);
      } else {
        var link = document.createElement('a');
        link.className = 'nav-session-login';
        link.href = '/login';
        link.textContent = '登录';
        slot.appendChild(link);
      }
    });
  }

  fetch('/api/auth/me')
    .then(function (r) { return r.json(); })
    .then(render)
    .catch(function () { render(null); });
})();
