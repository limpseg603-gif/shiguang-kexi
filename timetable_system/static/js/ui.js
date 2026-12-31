/* =========================================================
   拾光课表 · 页面动效（原生 JS，零依赖、零外链）
   ---------------------------------------------------------
   只做三件 CSS 做不到的事：

   ① 同门课联动 —— 周视图里同一门课可能占 2-3 个格子（周一 1-2 节、
      周三 5-6 节）。悬停其中一格时，其余几格同步抬升，回答
      「这门课还在哪天上」。CSS 的兄弟选择器跨不了表格结构，只能靠 JS。
   ② 数字计数 —— 统计卡从 0 数到目标值。页面上「课程总数 22」这种数字
      一进来就跳出来，读不出"量感"；数上去才感觉得到规模。
   ③ 减少无谓计算 —— 全部用事件委托 + requestAnimationFrame，
      不逐个元素绑监听；页面重排时不会累积闭包。

   约定：
   · 系统开启「减弱动态效果」时，②直接跳到终值、①不加速位移（只加类，CSS 已静止）。
   · 任何一步失败都静默降级为静态页面 —— 动效是增强，不是功能。
   ========================================================= */

(function () {
  "use strict";

  var reduceMotion = window.matchMedia
    ? window.matchMedia("(prefers-reduced-motion: reduce)").matches
    : false;

  /* ── ① 同门课联动 ──
     事件委托到 document：课表行由服务端渲染、无需等待 DOMContentLoaded 绑定，
     将来 AJAX 换周次也不用重新挂。 */
  function bindPeerHover() {
    var active = [];

    function clear() {
      for (var i = 0; i < active.length; i++) {
        active[i].classList.remove("is-peer");
      }
      active = [];
    }

    document.addEventListener("mouseover", function (e) {
      var card = e.target.closest && e.target.closest(".schedule-course[data-course-name]");
      if (!card) return;
      clear();
      var name = card.getAttribute("data-course-name");
      if (!name) return;
      var peers = document.querySelectorAll(
        '.schedule-course[data-course-name="' + CSS.escape(name) + '"]'
      );
      for (var i = 0; i < peers.length; i++) {
        if (peers[i] !== card) {
          peers[i].classList.add("is-peer");
          active.push(peers[i]);
        }
      }
    });

    document.addEventListener("mouseout", function (e) {
      var card = e.target.closest && e.target.closest(".schedule-course");
      if (!card) return;
      // 移到卡片内部子元素时不算离开
      if (card.contains(e.relatedTarget)) return;
      clear();
    });
  }

  /* ── ② 数字计数 ──
     只在首屏可见时跑一次（IntersectionObserver），
     用户滚动到才动 —— 一开始就在屏幕外的数字不必空转 rAF。 */
  function countUp(el) {
    var target = parseInt(el.getAttribute("data-count"), 10);
    if (isNaN(target)) return;
    if (reduceMotion || target === 0) {
      el.textContent = String(target);
      return;
    }
    var start = null;
    var dur = 520;
    function step(ts) {
      if (start === null) start = ts;
      var p = Math.min(1, (ts - start) / dur);
      // easeOutCubic：起步快、收尾稳，像数字"落定"
      var eased = 1 - Math.pow(1 - p, 3);
      el.textContent = String(Math.round(target * eased));
      if (p < 1) requestAnimationFrame(step);
    }
    requestAnimationFrame(step);
  }

  function bindCounters() {
    var nodes = document.querySelectorAll("[data-count]");
    if (!nodes.length) return;
    if (!("IntersectionObserver" in window)) {
      for (var i = 0; i < nodes.length; i++) countUp(nodes[i]);
      return;
    }
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        countUp(entry.target);
        io.unobserve(entry.target);
      });
    }, { threshold: 0.4 });
    for (var j = 0; j < nodes.length; j++) io.observe(nodes[j]);
  }

  function boot() {
    try { bindPeerHover(); } catch (err) { /* 动效失败不影响页面 */ }
    try { bindCounters(); } catch (err) { /* 同上 */ }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
