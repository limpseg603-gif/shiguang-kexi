/* home.js · LumiClay v3
   纯前端动效 — Hero 入场级联 + 滚动揭示 */
(function () {
  "use strict";

  function init() {
    /* Hero 级联入场 */
    requestAnimationFrame(function () {
      document.body.classList.add("loaded");
    });

    /* 滚动揭示 IntersectionObserver */
    var items = document.querySelectorAll(".reveal");
    if (!("IntersectionObserver" in window)) {
      items.forEach(function (el) { el.classList.add("in-view"); });
    } else {
      var io = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            entry.target.classList.add("in-view");
            io.unobserve(entry.target);
          }
        });
      }, { threshold: 0.12, rootMargin: "0px 0px -6% 0px" });
      items.forEach(function (el) { io.observe(el); });

      /* 安全网：IO 的回调是异步的，瞬间滚动（锚点跳转、截图工具、
         低帧率机器）时回调可能晚于一帧 —— 那一刻内容停在 opacity:0，
         读起来就是「这段没渲染」。1200ms / 3000ms 各补一次：
         只对**此刻真的在视口里**的元素补 in-view，不影响滚动揭示的节奏。 */
      [1200, 3000].forEach(function (ms) {
        setTimeout(function () {
          items.forEach(function (el) {
            if (el.classList.contains("in-view")) return;
            var r = el.getBoundingClientRect();
            if (r.bottom > 0 && r.top < window.innerHeight) el.classList.add("in-view");
          });
        }, ms);
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
