/* home-motion.js · LumiClay 第十版
   ---------------------------------------------------------------
   动效层。GSAP 3.15.1 自托管在 js/vendor/gsap.min.js（零 CDN、离线可跑）。

   为什么单独一个文件而不是塞进 home.js：
   home.js 是**无依赖兜底**（IntersectionObserver + CSS transition）。
   本文件只在 window.gsap 存在时才接管，两套机制各自完整 ——
   GSAP 加载失败 = 退回 home.js，内容照样出现，不会白屏。

   三条硬规则：
   ① 只动 transform / opacity。动 layout 属性会在低端机上掉帧。
   ② prefers-reduced-motion: reduce → 一行动画都不跑，直接交给 CSS 兜底。
   ③ 初始态由 CSS 的 `.reveal{opacity:0}` 负责，本文件只负责**让它出来**；
      不额外加 opacity:0 的 class，避免 JS 挂掉时内容永久隐身。
   --------------------------------------------------------------- */
(function () {
  "use strict";

  var reduce = window.matchMedia
    && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function init() {
    var gsap = window.gsap;
    if (!gsap || reduce) {
      // 不接管：home.js 的 IO + CSS transition 已经把内容带出来了
      return;
    }

    document.documentElement.classList.add("has-gsap");

    var EASE = "power2.out";

    /* ── ① 首屏：唯一一次「编排」的入场 ────────────────────────
       标题、导语、按钮依次上来，间隔 90ms。
       不是「每个区块都淡入淡出」那种满屏动效 —— 全页只这一处编排。 */
    var hero = document.querySelector(".hero");
    if (hero) {
      var heroBits = [".hero-words", ".hero-lead", ".hero-cta"]
        .map(function (s) { return hero.querySelector(s); })
        .filter(Boolean);

      if (heroBits.length) {
        gsap.set(heroBits, { opacity: 0, y: 22 });
        gsap.to(heroBits, {
          opacity: 1,
          y: 0,
          duration: 0.85,
          ease: EASE,
          stagger: 0.09,
          delay: 0.1,
          // 动画结束后清掉 will-change，避免整页长期占一层合成
          onComplete: function () {
            heroBits.forEach(function (el) { el.style.willChange = "auto"; });
          }
        });
      }
    }

    /* ── ② 每个区块：分部件错峰进场 ────────────────────────────
       标题 → 说明 → 内容项，间隔 70ms，上移 20px。
       一个区块触发一次，之后 unobserve，不随滚动反复播。 */
    var sections = [].slice.call(document.querySelectorAll(".section"));

    sections.forEach(function (sec) {
      var parts = [].slice.call(sec.querySelectorAll(".reveal"));
      if (!parts.length) return;

      // 先把 CSS 的初始态锁成内联值，交给 GSAP 独占这个属性
      gsap.set(parts, { opacity: 0, y: 20 });

      var io = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (!entry.isIntersecting) return;
          io.unobserve(entry.target);
          gsap.to(parts, {
            opacity: 1,
            y: 0,
            duration: 0.7,
            ease: EASE,
            stagger: 0.07
          });
        });
      }, { threshold: 0.1, rootMargin: "0px 0px -6% 0px" });

      io.observe(sec);
    });

    /* ── ③ 安全网 ──────────────────────────────────────────────
       同 home.js 的理由：IO 回调是异步的，瞬间滚动 / 截图工具 /
       低帧率机器可能晚一帧，画面停在「一片空白」。
       这里补一次，只对此刻真在视口里的元素。 */
    setTimeout(function () {
      [].slice.call(document.querySelectorAll(".reveal")).forEach(function (el) {
        if (gsap.getProperty(el, "opacity") > 0.5) return;
        var r = el.getBoundingClientRect();
        if (r.bottom > 0 && r.top < window.innerHeight) {
          gsap.to(el, { opacity: 1, y: 0, duration: 0.5, ease: EASE });
        }
      });
    }, 1500);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
