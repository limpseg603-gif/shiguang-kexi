/* ═══════════════════════════════════════════════════════════════════
   拾光 · 课隙 —— 首页 hero 点阵衬层（纸面方格 · 光标隆起）
   ───────────────────────────────────────────────────────────────────
   来源：参考 reactbits「DotField」（Interactive dot grid with cursor
   bulge / glow / sparkle / wave）。React 版依赖 React + 内联 SVG glow，
   这里是**按同一技法原生重写**：纯 Canvas 2D、零依赖、零图片、无发光。

   定位（刻意克制，不与粒子层抢戏）：
     · 静息态 = 极淡墨点方格，读起来是「纸」的纹理，不是图案
     · 光标靠近 = 局部隆起（位移 + 提亮 + 极轻的金色偏色），像指尖压纸
     · 无 glow / 无 sparkle / 无 ripple —— 发光与闪烁会破坏水墨纸面气质

   与既有层的关系：
     · DOM 中排在 #hero-canvas **之前**、同为 z-index:0
       → 按绘制顺序落在粒子之下，粒子始终在上层
     · 滚动时显式淡出（自己管自己的可见性），避免压在后文卡片文字上

   性能：格子静态绘制一次；每帧只重绘「受影响窗口」（约 300 个点），
   非全屏重画。DPR 上限 1.5（与 home-particles.js 一致）。
   prefers-reduced-motion → 只画静态格子，不挂动画。页面不可见 → 停 rAF。
   ═══════════════════════════════════════════════════════════════════ */
(function () {
  'use strict';

  var canvas = document.getElementById('hero-dots');
  if (!canvas) return;
  var ctx = canvas.getContext('2d');
  var reduced = window.matchMedia
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* ── 配置（每键只许出现一次 —— 对象字面量重复键会静默覆盖）── */
  var CFG = {
    spacing: 26,          // 点距 px（14 太密会变成噪点，26 才像纸纹）
    // ⚠️ 第十五版：1.15 → **1.0**、0.09 → **0.07**。两个一起降，原因是一条**几何**缺陷：
    //    点距 26px 时，同一行的点连起来会读成「一条比纸暗 1.3~1.5 阶的横线」——
    //    不是接缝，是等距排列本身。人眼对周期性横向结构极敏感，于是一整页出现
    //    26px 一档的淡条纹（涵尊报的「首屏 y≈208 有一条极淡横向接缝」就是 8×26 那一行）。
    //    实测：把 2·r·α 从 0.207 降到 0.14，行内凹 ≤0.7 阶，落在纸纹自身起伏（std 6+）之下，
    //    格子退回「若有若无」，只剩光标隆起那一点互动。
    dotR: 1.0,            // 静息半径 px（≥1.4 会显脏）
    baseAlpha: 0.07,
    // ⚠️ 第十五版新增：**纵向抖动 ±3px**。等距排列的同一行点会连成一条比纸暗 0.9~1.5 阶的横线，
    //    人眼对周期性横向结构极敏感 —— 一整页就成了 26px 一档的淡条纹，读作「接缝」
    //    （涵尊报的「首屏 y≈208 有一条极淡横向接缝」正是 8×26 那一行）。
    //    只降透明度是「把它藏到阈值下」，抖动是「让它不再成行」：行覆盖率峰值
    //    从 1.01/255 摊到 0.2 左右，26px 周期消失，纸面读起来是细颗粒而不是格线。
    //    横向保持等距（列还在，只是行被打散），所以仍是「方格纸」的语汇。
    jitterY: 3.0,
    bulgeR: 210,          // 光标影响半径 px
    bulgeMax: 8,          // 最大位移 px（>12 显得像被吹开，不是压纸）
    hotAlpha: 0.30,       // 光标中心处不透明度
    goldMix: 0.55,        // 最近一圈偏向暗金的比例（上限，不是恒值）
    lerp: 0.14,           // 光标跟随阻尼
    fps: 45,              // 帧率上限（格子位移很轻，不需要 60）
    fadeFrom: 0.10,       // 滚动淡出起点（× 视口高）
    fadeTo: 0.72,         // 滚动淡出终点（× 视口高）
  };

  /* ── 主色（P11，2026-10-12）：改为**运行时读 CSS 变量**，不再硬编码 RGB ──
     否则改主色时本层不联动。字面值仅作 fallback（变量取不到时用现值，
     绝不变成错误颜色）。映射：INK→--ink、GOLD→--accent-deep
     （压暗金在纸面可读；亮金在纸面太飘，故不用）。 */
  function parseRgb(s) {
    if (!s) return null;
    s = String(s).trim();
    if (s.charAt(0) === '#') {
      var h = s.slice(1);
      if (h.length === 3) {
        return [parseInt(h[0] + h[0], 16), parseInt(h[1] + h[1], 16),
                parseInt(h[2] + h[2], 16)];
      }
      if (h.length === 6) {
        return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16),
                parseInt(h.slice(4, 6), 16)];
      }
      return null;
    }
    var m = s.match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)/i);
    if (m) return [Math.round(+m[1]), Math.round(+m[2]), Math.round(+m[3])];
    return null;
  }

  function cssRgb(name, fallback) {
    try {
      var v = getComputedStyle(document.documentElement).getPropertyValue(name);
      return parseRgb(v) || fallback;
    } catch (e) {
      return fallback;
    }
  }

  var INK = cssRgb('--ink', [27, 19, 60]);
  var GOLD = cssRgb('--accent-deep', [168, 134, 42]);

  var W = 0, H = 0, dpr = 1;
  var cols = 0, rows = 0, x0 = 0, y0 = 0;   // 方格几何
  var mouse = { x: -1e4, y: -1e4 };         // 目标位置
  var cur = { x: -1e4, y: -1e4 };           // 阻尼后的位置
  var win = null, prevWin = null;           // 受影响窗口（当前 / 上一帧）
  var rafId = null, lastDraw = 0;
  var visible = true, started = false;

  /* ------------------------------------------------------------ 几何 */

  function layout() {
    dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    W = window.innerWidth;
    H = window.innerHeight;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    canvas.style.width = W + 'px';
    canvas.style.height = H + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    // 方格整体居中：留出左右/上下对称的半格余量，避免右侧或底部出现窄边
    cols = Math.ceil(W / CFG.spacing);
    rows = Math.ceil(H / CFG.spacing);
    x0 = (W - (cols - 1) * CFG.spacing) / 2;
    y0 = (H - (rows - 1) * CFG.spacing) / 2;

    prevWin = null;
    win = null;
    drawStatic();
  }

  function dotColor(alpha, gold) {
    var r = Math.round(INK[0] + (GOLD[0] - INK[0]) * gold);
    var g = Math.round(INK[1] + (GOLD[1] - INK[1]) * gold);
    var b = Math.round(INK[2] + (GOLD[2] - INK[2]) * gold);
    return 'rgba(' + r + ',' + g + ',' + b + ',' + alpha.toFixed(3) + ')';
  }

  /** 每个点的纵向抖动（确定性）—— 见 CFG.jitterY 的说明。
      同一 (列, 行) 必须永远得到同一个值：局部重绘（drawWindow）会按索引重算位置，
      若每次随机，光标扫过时点会自己跳。 */
  function jitterOf(ci, ri) {
    var h = (ci * 374761393 + ri * 668265263) | 0;
    h = ((h ^ (h >>> 13)) * 1274126177) | 0;
    h = h ^ (h >>> 16);
    var t = ((h >>> 0) % 2000) / 1000 - 1;      // [-1, 1)
    return t * CFG.jitterY;
  }

  /** 在 [cMin,cMax]×[rMin,rMax] 索引窗口内画静息点 */
  function drawBaseIn(cMin, cMax, rMin, rMax) {
    ctx.fillStyle = dotColor(CFG.baseAlpha, 0);
    var r = CFG.dotR;
    for (var ci = cMin; ci <= cMax; ci++) {
      var bx = x0 + ci * CFG.spacing;
      for (var ri = rMin; ri <= rMax; ri++) {
        ctx.beginPath();
        ctx.arc(bx, y0 + ri * CFG.spacing + jitterOf(ci, ri), r, 0, 6.283185307179586);
        ctx.fill();
      }
    }
  }

  function drawStatic() {
    ctx.clearRect(0, 0, W, H);
    drawBaseIn(0, cols - 1, 0, rows - 1);
  }

  /** 由圆心算受影响窗口（含外扩一圈，保证位移后的点也被覆盖） */
  function windowAt(cx, cy) {
    var pad = CFG.bulgeR + CFG.bulgeMax + CFG.spacing;
    var cMin = Math.max(0, Math.floor((cx - pad - x0) / CFG.spacing) - 1);
    var cMax = Math.min(cols - 1, Math.ceil((cx + pad - x0) / CFG.spacing) + 1);
    var rMin = Math.max(0, Math.floor((cy - pad - y0) / CFG.spacing) - 1);
    var rMax = Math.min(rows - 1, Math.ceil((cy + pad - y0) / CFG.spacing) + 1);
    if (cMax < cMin || rMax < rMin) return null;
    return { cMin: cMin, cMax: cMax, rMin: rMin, rMax: rMax };
  }

  /** 局部重绘：清掉并集窗口 → 铺回静息点 → 叠光标偏移点 */
  function drawWindow(w) {
    if (!w) return;
    var px = x0 + w.cMin * CFG.spacing - CFG.spacing;
    var py = y0 + w.rMin * CFG.spacing - CFG.spacing;
    var pw = (w.cMax - w.cMin + 2) * CFG.spacing;
    var ph = (w.rMax - w.rMin + 2) * CFG.spacing;
    ctx.clearRect(px, py, pw, ph);

    // 1) 静息层（含窗口内所有点，含位移后的空位也要补回来）
    drawBaseIn(w.cMin, w.cMax, w.rMin, w.rMax);

    // 2) 隆起层
    var R = CFG.bulgeR;
    var cx = cur.x, cy = cur.y;
    var near = (cx > -1e3);
    for (var ci = w.cMin; ci <= w.cMax; ci++) {
      var bx = x0 + ci * CFG.spacing;
      for (var ri = w.rMin; ri <= w.rMax; ri++) {
        var by = y0 + ri * CFG.spacing + jitterOf(ci, ri);
        if (!near) continue;
        var dx = bx - cx, dy = by - cy;
        var d2 = dx * dx + dy * dy;
        if (d2 > R * R) continue;
        var d = Math.sqrt(d2) || 0.0001;
        var t = 1 - d / R;
        t = t * t;                            // 缓出：边缘过渡更柔
        var push = CFG.bulgeMax * t;
        var a = CFG.baseAlpha + (CFG.hotAlpha - CFG.baseAlpha) * t;
        var gold = t > 0.55 ? ((t - 0.55) / 0.45) * CFG.goldMix : 0;
        ctx.fillStyle = dotColor(a, gold);
        ctx.beginPath();
        ctx.arc(bx + (dx / d) * push, by + (dy / d) * push,
          CFG.dotR * (1 + 0.85 * t), 0, 6.283185307179586);
        ctx.fill();
      }
    }
  }

  /* ------------------------------------------------------------ 循环 */

  function frame(now) {
    rafId = requestAnimationFrame(frame);
    if (!visible || opacity() <= 0.001) return;
    if (now - lastDraw < 1000 / CFG.fps) return;
    lastDraw = now;

    if (reduced) return;

    // 阻尼跟随光标
    cur.x += (mouse.x - cur.x) * CFG.lerp;
    cur.y += (mouse.y - cur.y) * CFG.lerp;

    var w = windowAt(cur.x, cur.y);
    var union = unionWin(w, prevWin);
    if (!union) return;
    drawWindow(union);
    prevWin = w;
  }

  function unionWin(a, b) {
    if (!a) return b;
    if (!b) return a;
    return {
      cMin: Math.min(a.cMin, b.cMin), cMax: Math.max(a.cMax, b.cMax),
      rMin: Math.min(a.rMin, b.rMin), rMax: Math.max(a.rMax, b.rMax),
    };
  }

  function startLoop() {
    if (rafId === null) { lastDraw = 0; rafId = requestAnimationFrame(frame); }
  }
  function stopLoop() {
    if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null; }
  }

  /* ------------------------------------------------------------ 可见性 */

  function opacity() {
    var f0 = CFG.fadeFrom * H, f1 = CFG.fadeTo * H;
    var sy = window.scrollY || 0;
    if (sy <= f0) return 1;
    if (sy >= f1) return 0;
    return 1 - (sy - f0) / (f1 - f0);
  }

  function applyOpacity() {
    var o = opacity();
    canvas.style.opacity = o.toFixed(3);
    if (o <= 0.001) { stopLoop(); visible = false; }
    else if (!visible || rafId === null) { visible = true; if (!reduced) startLoop(); }
  }

  /* ------------------------------------------------------------ 事件 */

  var resizeTimer = null;
  window.addEventListener('resize', function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () { layout(); applyOpacity(); }, 180);
  });

  window.addEventListener('scroll', applyOpacity, { passive: true });

  if (!reduced) {
    window.addEventListener('mousemove', function (e) {
      mouse.x = e.clientX;
      mouse.y = e.clientY;
      var o = opacity();
      canvas.style.opacity = o.toFixed(3);
      visible = o > 0.001;
      if (visible) startLoop();
    }, { passive: true });

    // 光标离开视口 → 隆起回弹（把目标推到极远处，阻尼自然收平）
    document.addEventListener('mouseleave', function () {
      mouse.x = -1e4; mouse.y = -1e4;
    });

    document.addEventListener('visibilitychange', function () {
      if (document.hidden) stopLoop();
      else if (visible) startLoop();
    });
  }

  /* ------------------------------------------------------------ 启动 */

  function start() {
    layout();
    applyOpacity();
    if (!reduced && visible) startLoop();
    started = true;
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }

  // 与 home-particles.js 的 __heroDebug 同风格：便于控制台核查
  window.__heroDots = {
    get spacing() { return CFG.spacing; },
    get bounds() { return { cols: cols, rows: rows, W: W, H: H, dpr: dpr }; },
    get opacity() { return opacity(); },
    get reduced() { return reduced; },
    get started() { return started; },
    get running() { return rafId !== null; },
    redraw: drawStatic,
  };
})();
