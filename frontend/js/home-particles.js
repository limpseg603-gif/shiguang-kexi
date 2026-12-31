/* ═══════════════════════════════════════════════════════════════════
   拾光 · 课隙 —— 首页 hero 粒子动画（v3 星空之夜 · 整体重写）
   ───────────────────────────────────────────────────────────────────
   涵尊 2026-10-02 的需求定稿：
     ① 粒子从页面四周汇聚到首页文字下方，形成不断纠缠环绕的球体
     ② 球体带星云质感；缠绕缓慢、过渡丝滑
     ③ 爆炸前有一段脉冲（缩 → 胀 → 缩）
     ④ 爆炸后形成「拾光 · 课隙」字样；中间的点特殊化处理
     ⑤ 成字后字周雾化；极细小粒子持续逃散，象征时间流逝
     ⑥ 粒子颜色：黑/白/蓝为主 + 金光质感为辅（星空色）
     ⑦ 下滑页面时字炸开、粒子径向**飞出页面**；回顶再从页面四周聚回成字
     ⑧ 鼠标划过时吸引周围一部分粒子跟随 2~3 秒，随后四散；
        鼠标移动后再吸引其他粒子

   架构要点（与 v1/v2 的本质差异）：
   · 双调色板 —— 每个粒子同时持有「夜空色」与「纸面色」两套贴图。
     白色粒子在纸面上不可见，所以滚动散场时逐粒子交叉淡变到纸面色相
     （银灰/灰蓝/藏青/暗金）。这是"白粒子也能落到纸面"的唯一解法。
   · 球体是真 3D —— 单位球内取点 + 差速自转（内快外慢 = 纠缠环绕）
     + 透视投影（近大远小）。平面圆盘怎么转都看不出在转（圆对称），
     这是 v2 踩过的坑。
   · 字由「文字点阵采样」生成 —— 离屏 canvas 画字读 alpha。
     ⚠️ 两个实测踩过的坑都留了防护：
       1. 采样坐标必须取整 —— 浮点索引越界时 data[...] 返回 undefined，
          而 undefined <= 128 恒为 false → 整片被判有墨、字变矩形
       2. 采样前必须显式 load 字体 —— 否则取到 fallback 字形

   性能：全部 drawImage 贴图（非 arc）；持留/自由态 30fps，运动态 60fps；
   页面不可见时停 rAF。prefers-reduced-motion → 静态终态，不播动画。
   ═══════════════════════════════════════════════════════════════════ */
(function () {
  'use strict';

  var canvas = document.getElementById('hero-canvas');
  if (!canvas) return;
  var ctx = canvas.getContext('2d');
  var reduced = window.matchMedia
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* ── 配置（每键只许出现一次 —— 对象字面量重复键会静默覆盖，踩过三次）── */
  var CFG = {
    text: '拾光 · 课隙',
    noiseScale: 0.020,          // 密度噪声尺度（越大 → 斑块越细碎；太细会打散笔画）
    jitterPx: 0.7,              // 边缘点抖动（内核点会自动收到 0.45 倍，见 sampleText）
    sampleStep: 1.7,            // 采样步长 px（2026-10-02 涵尊要「粒子更多」定 1.7）
                                // ⚠️ 这个值直接决定**每帧 drawImage 次数**，是最大的
                                //    性能杠杆：实测（软件光栅）8000 点≈16.4ms、
                                //    10700 点≈19.4ms —— 近似线性。笔画是否"发虚"
                                //    已改由 minTextR（尺寸下限）+ 内核判定保证，
                                //    所以**不必靠加密采样**来补，回到 1.7 守住绘制预算。
    maxParticles: 22000,

    // 自动时间线（ms）—— 2026-10-03 三轮提速：涵尊「成球到出字间隔太久」，
    // 全程由 6.76s 压到 **3.89s**（汇聚 0.74 + 球 0.95 + 脉冲 1.00 + 爆 0.50 + 成字 0.70）。
    // 「成球 → 出字」= 3.15s，两个口径都落在涵尊要的 3~4s 区间。
    // ⚠️ 缩短时长时注意：各相位末段的缓动分母是 (时长 - staggerMs)，
    //    staggerMs 必须同步收，否则末批粒子只剩很短时间却要走完全程 → 冲刺感。
    convergeMs: 740,            // 四周汇聚 → 球
    sphereMs: 950,              // 星云球展示（缠绕环绕）
    pulseMs: 1000,              // 爆炸前脉冲：持续收缩打拍 → 挤成小球
    explodeMs: 500,             // 砰
    formMs: 700,                // 归拢成字
    scatterMs: 850,             // 滚动时字炸开、飞出页面
    reformMs: 1100,             // 回顶时重组
    staggerMs: 190,             // 逐粒子启动延迟上限（= makeParticle.stagger）

    // 球体
    sphereR: 0.34,              // × min(W, stageH)
    spinRevPerS: 0.06,          // 基础自转（圈/秒）≈ 16.7s/圈 —— 缓慢
    spinDiff: 0.55,             // 差速幅度：内核比外缘快（纠缠感来源）
    tilt: 0.46,                 // 倾角（弧度）—— 给一点才看得出立体
    depth: 0.42,                // 透视强度（近大远小）
    wobbleAmp: 0.05,            // 粒子径向抖动幅度（缠绕细节）
    // ── 立体感：统一个光源（涵尊 2026-10-02「要有立体感」）──
    // 球体是均匀填充时没有明暗，看起来只是"一坨点"；给它一个方向光后，
    // 亮面（点更大更实）与暗面（点更小更淡）自然拉开，才成为"一颗球"。
    light: [-0.42, -0.55, 0.72],   // 光来自左上前方（每次加载随机重掷）
    coreBias: 0.6,                 // 半径分布偏向：小=向核心聚，大=向壳层散
    flatY: 1,                      // y 轴压扁系数（ring 形状用）
    clumpCount: 5,              // 星云云絮核数
    hazeCount: 130,             // 球内雾翳粒子（大而淡 → 星云质感）

    // 脉冲关键帧 [t, scale]（正弦插值 → 丝滑）
    // 脉冲幅度渐强（涵尊 2026-10-02：「脉冲很小儿科，应该先小幅度再大幅度」）
    // 2026-10-02 三改（涵尊：「爆炸前的缩小幅度要大一点，最好挤成一个小球，
    // 渐变进展也要有幅度变化，不能很违和」）：
    //   基线**持续收缩**到 1-0.55=45%（半径 45% ≈ 体积 9%，即"一个小球"），
    //   再叠一层幅度渐强的打拍；两条曲线都是平滑函数，所以不顿挫。
    pulseBeats: 3,              // 打几拍
    pulseShrink: 0.55,          // 基线收缩幅度（挤成小球的关键）
    pulseAmp0: 0.02,            // 第一拍幅度（几乎只是轻颤）
    pulseAmp1: 0.13,            // 末拍幅度（明显吞吐）
    pulseSqueeze: 0.06,         // 临爆前再紧一记
    pulseWobble: 1.8,           // 收缩时缠绕加剧倍数（能量积累感）

    // 文字
    breatheMs: 7000,            // 呼吸周期
    breatheAmp: 0.06,           // 粒子半径呼吸幅度
    dotGoldRing: 8,             // 「·」的金粒轨道环粒子数（特殊化处理）

    // 雾化 + 逃逸微粒（成字后）
    // ⚠️ 涵尊定：**粒子本身不带任何附加效果**（无光晕、无星芒贴图、无雾团贴图），
    //    所有视觉层次都必须由"更多不同的小粒子"堆出来。所以"雾"不是一张大
    //    贴图，而是 1100 颗微尘粒子；"星芒"不是十字贴图，而是十字排布的点阵。
    dustCount: 1400,            // 微尘粒子数（星云霾 → 成字后转为绕字薄雾）
    dustAlpha: 0.17,            // 单颗微尘的透明度（小点要淡，密而不浓）
    sparkRatio: 0.05,           // 挂「十字点阵星芒」的粒子比例
    escapeCount: 340,           // 逃逸微粒池（象征时间流逝）
    escapeLife: [2600, 5200],   // 单颗寿命区间 ms

    // 散场（滚动后）
    jitter: 0.14,               // 布朗游动强度
    damp: 0.985,                // 速度阻尼
    vMax: 34,                   // 自由运动速度上限 px/s（细腻 = 慢）

    // 鼠标捕获（仅散场后）
    mouseR: 190,                // 捕获半径
    mouseSpeedMin: 30,          // 鼠标速度低于此不捕获（px/s）
    captureRatio: 0.26,         // 范围内被捕获的比例（一部分，不是全部）
    captureDur: [2000, 3000],   // 跟随时长区间 ms（涵尊定 2~3 秒）
    captureCooldown: 1400,      // 释放后多久才可再被捕获
    orbitR: [22, 66],           // 跟随时绕光标的小轨道半径
    carryVel: 0.55,             // 继承鼠标速度的比例

    rMin: 0.5, rMax: 0.95,      // 粒子半径 —— 涵尊要「又小又细腻」：由 0.7~1.5 收到这里
    // ── 多粒径（涵尊 2026-10-02 定）──
    // 三个粒径档：大点当「星」（硬金属高光）、中点当「砂」、小点当「尘」。
    // 所有视觉层次都由此产生，**不用任何贴图效果**。
    tierBigRatio: 0.04,         // 「星」比例（大点 · 硬金属高光）
    tierMidRatio: 0.50,         // 「砂」比例（主体，字靠它读得清）
    sizeBig:  [1.9, 2.9],       // 半径区间（px）
    sizeMid:  [0.9, 1.4],
    sizeFine: [0.5, 0.82],      // 「尘」：比砂小一档，不是小到看不见
    fpsSlow: 30,                // 持留/自由态帧率

    scrollOut: 0.52,            // 滚过「落位区文档位置 + 其高度×该值」→ 散场
    scrollBack: 40,             // 回到距顶该值内 → 重组
    fadeMs: 450,                // 画布淡出时长 —— 必须与 CSS #hero-canvas 的
                                // transition: opacity .45s 一致，否则硬切
  };

  /* ═══ 每次加载都不同（涵尊 2026-10-02 定）═══
     用带种子的伪随机重掷"结构性参数"：团数 / 光源方位 / 自转方向与速度 /
     球体形状 / 密度偏向 / 金色比例。粒子位置本就是真随机，所以合成结果是
     **每次打开首页都不一样**；种子会打到控制台与 __heroDebug，便于复现。
     ⚠️ 只变"风格参数"，不变契约（粒子形态、颜色族、动画相位一律不变）。 */
  var SEED = Math.floor(Math.random() * 1e9);
  var STYLE = '';

  function mulberry32(a) {
    return function () {
      a |= 0; a = a + 0x6D2B79F5 | 0;
      var t = Math.imul(a ^ a >>> 15, 1 | a);
      t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t;
      return ((t ^ t >>> 14) >>> 0) / 4294967296;
    };
  }

  function vary() {
    var r = mulberry32(SEED);
    // ⚠️ 涵尊 2026-10-02：「随机的样式就保持在这个大小左右，不要太小或者太大」。
    // 原来随机到「壳层 / 扁环」会明显变形（扁环那张被 y 压扁成透镜状，已否）。
    // 现在随机**只动不影响尺寸与轮廓的维度**：团数、倾角、自转、光源方位、
    // 疏密偏向（幅度很小）、金色比例。尺寸另有一道归一化兜底（见 buildParticles）。
    var styles = ['core', 'even', 'dense'];
    STYLE = styles[Math.floor(r() * 3) % 3];

    CFG.clumpCount = 4 + Math.floor(r() * 4);          // 4~7 团
    CFG.tilt = 0.20 + r() * 0.52;                      // 倾角
    var rev = 0.042 + r() * 0.038;
    CFG.spinRevPerS = (r() < 0.45 ? -1 : 1) * rev;     // 自转方向随机
    CFG.sphereR = 0.285 + r() * 0.02;  // 基准半径（已收窄到 ±3.5%）
    // 疏密偏向只在 0.78~1.05 内浮动：都还是"实心球"，只是里外密度略不同
    CFG.coreBias = STYLE === 'core' ? 0.78 + r() * 0.08
      : STYLE === 'dense' ? 0.95 + r() * 0.10 : 0.86 + r() * 0.06;
    CFG.flatY = 1;                     // 不再压扁 —— 形状恒为圆球

    // 光源方位随机（立体感的明暗方向每次不同）
    var az = r() * Math.PI * 2;
    CFG.light = [Math.cos(az) * 0.55, -0.40 - r() * 0.40, Math.sin(az) * 0.55];
    LIGHT = (function (v) {
      var n = Math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]) || 1;
      return [v[0] / n, v[1] / n, v[2] / n];
    })(CFG.light);

    // 金色比例轻微浮动（始终只是点缀）
    TONE_WEIGHTS[4][1] = 0.025 + r() * 0.030;
    TONE_WEIGHTS[5][1] = 0.010 + r() * 0.018;

    if (window.console && console.log) {
      console.log('[hero] seed=' + SEED + ' style=' + STYLE +
        ' clumps=' + CFG.clumpCount + ' rev=' + CFG.spinRevPerS.toFixed(3) +
        ' tilt=' + CFG.tilt.toFixed(2) + ' R=' + CFG.sphereR.toFixed(3));
    }
  }

  /* ── 调色板（水墨 · 白金）──
     涵尊 2026-10-02 定：**不用蓝色系，回到项目主题** ——
     白金（亮金 / 暗金）+ 水墨（墨 / 淡墨 / 灰墨 / 银灰）。
     "宇宙星尘"的层次由**粒径 + 明度**撑起；少量亮金大点做"硬金属高光"。

     ⚠️ P11（2026-10-12）：墨金主色改为**运行时读 CSS 变量**（见 css/lumiclay.css
     的 :root），不再硬编码 RGB —— 否则改主色时图表不联动。字面值仅作
     fallback（变量取不到时用现值，绝不变成错误颜色）。
     映射：ink→--ink、gold→--accent-deep、goldLt→--accent；
     ink2/slate/silver 无对应 token（属图表专属中间灰阶），保持字面值。 */
  var TONES = ['ink', 'ink2', 'slate', 'silver', 'gold', 'goldLt'];

  /* 解析 CSS 颜色为 [r,g,b]；支持 #rgb / #rrggbb / rgb() / rgba()。
     解析失败返回 null（调用方回退到字面值）。 */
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

  /* 读 :root 上的自定义属性并解析为 [r,g,b]；拿不到就用 fallback。 */
  function cssRgb(name, fallback) {
    try {
      var v = getComputedStyle(document.documentElement).getPropertyValue(name);
      return parseRgb(v) || fallback;
    } catch (e) {
      return fallback;
    }
  }

  var PALETTE = {
    ink:    cssRgb('--ink',         [27, 19, 60]),    // 墨（主体 · 硬、实）
    ink2:   [74, 68, 99],                             // 淡墨（无 token）
    slate:  [124, 119, 145],                          // 灰墨（无 token）
    silver: [186, 184, 194],                          // 银灰（水墨里的"白"，冷中性，不发紫）
    gold:   cssRgb('--accent-deep', [168, 134, 42]),  // 暗金（纸面可读）
    goldLt: cssRgb('--accent',      [216, 180, 74]),  // 亮金（只给大粒径当高光 —— 硬金属感来源）
  };
  // 金色**只是点缀**（涵尊反馈：占比太大就俗）—— 金 + 亮金合计仅 6%
  // ⚠️ 2026-10-03 为「粒子字要读得清」重配：银灰 (186,184,194) 在纸面
  //    #FDFCF9 上对比度仅约 1.7:1 —— 14% 的银灰等于给笔画**预埋 14% 的洞**，
  //    叠加噪声空洞后就读成「缺笔画」。压到 9%，差额让给墨/淡墨，字立刻变实。
  var TONE_WEIGHTS = [['ink', 0.38], ['ink2', 0.29], ['slate', 0.18],
                      ['silver', 0.09], ['gold', 0.04], ['goldLt', 0.02]];

  function pickTone() {
    var r = Math.random(), acc = 0;
    for (var i = 0; i < TONE_WEIGHTS.length; i++) {
      acc += TONE_WEIGHTS[i][1];
      if (r < acc) return TONE_WEIGHTS[i][0];
    }
    return 'ink2';
  }

  /* ── 工具 ── */
  function rnd(a, b) { return a + Math.random() * (b - a); }
  function clamp01(v) { return v < 0 ? 0 : (v > 1 ? 1 : v); }

  /* ── 值噪声（破"整齐"的核心工具）──
     「太整齐」的根子：文字是按 1.8px 规则网格采出来的（像印刷网屏），
     球体是均匀填充。用一层平滑噪声去调制**密度与粒径**，立刻就有疏密
     与"手作感"；噪声种子随每次加载变化（见 vary）。 */
  function hash2(x, y) {
    var h = Math.sin(x * 127.1 + y * 311.7 + SEED * 0.0013) * 43758.5453;
    return h - Math.floor(h);
  }
  function noise2(x, y) {
    var xi = Math.floor(x), yi = Math.floor(y);
    var xf = x - xi, yf = y - yi;
    var u = xf * xf * (3 - 2 * xf), v = yf * yf * (3 - 2 * yf);
    var a = hash2(xi, yi), b = hash2(xi + 1, yi);
    var c = hash2(xi, yi + 1), d = hash2(xi + 1, yi + 1);
    return (a * (1 - u) + b * u) * (1 - v) + (c * (1 - u) + d * u) * v;
  }
  function easeOutQuart(t) { return 1 - Math.pow(1 - t, 4); }
  function easeOutCubic(t) { return 1 - Math.pow(1 - t, 3); }
  function easeInOutCubic(t) {
    return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
  }
  function easeInOutSine(t) { return -(Math.cos(Math.PI * t) - 1) / 2; }

  /* ── 贴图 ──
     hard=true（主粒子）：**粒粒分明的实心点** —— 72% 半径内满 alpha，
     边缘只留一级抗锯齿。
     ⚠️ 这里踩过两次：光晕（渐隐）在密集区会互相叠成"蓝汤"、糊成一片
     （涵尊连报两轮「糊」）。科技感**不能靠光晕**——靠色相（电光蓝/青）、
     星芒、结构（轨道环）。点必须实。
     hard=false（雾翳/光晕贴图）：保留纯柔边，那是雾的本职。 */
  /* ── 点阵图集（高清 · 零模糊）──
     ⚠️ 涵尊 2026-10-02：「粒子的质感太圆、太糊，能不能用高清粒子，不要做模糊处理」。
     根因：原来用**径向渐变贴图 + 小数尺寸缩放**，每个点都被双线性插值糊了一圈。
     改法（业界通用做法）：
       ① 按**整数设备像素尺寸**逐个预渲染硬边点（1..34px 各一张）；
       ② 绘制时 1:1 贴图（不缩放 → 不插值）；
       ③ 关闭 imageSmoothingEnabled；
       ④ 位置对齐到整数设备像素。
     ≤3px 用实心方块（像素级星点，最锐），更大用硬边圆（≤8px 无抗锯齿）。
     ⚠️ 2026-10-03：图集下限由 2px 放宽到 **1px**。原下限配合
        `if (devSize < 2) continue` 在 DPR=1 的屏幕上会静默丢掉约 1/4 粒子
        （见 render 内注释），1px 星尘必须能画出来。 */
  var MAXDEV = 34;

  function makeHardDot(devSize, rgb) {
    var c = document.createElement('canvas');
    c.width = c.height = devSize;
    var g = c.getContext('2d');
    if (devSize <= 3) {                       // 像素级实心方块
      g.fillStyle = 'rgb(' + rgb + ')';
      g.fillRect(0, 0, devSize, devSize);
      return c;
    }
    var r = devSize / 2;
    g.fillStyle = 'rgb(' + rgb + ')';
    g.beginPath();
    g.arc(r, r, r - (devSize > 8 ? 0.5 : 0.0), 0, Math.PI * 2);
    g.fill();
    if (devSize <= 8) {
      // 小尺寸像素化：alpha 二值化 → 边缘不带任何羽化（"高清"的关键）
      var img = g.getImageData(0, 0, devSize, devSize);
      var d = img.data;
      for (var i = 3; i < d.length; i += 4) d[i] = d[i] > 127 ? 255 : 0;
      g.putImageData(img, 0, 0);
    }
    return c;
  }

  var ATLAS = {};
  function buildAtlas() {
    for (var ti = 0; ti < TONES.length; ti++) {
      var t = TONES[ti], arr = [];
      for (var sz = 1; sz <= MAXDEV; sz++) arr[sz] = makeHardDot(sz, PALETTE[t]);
      ATLAS[t] = arr;
    }
  }

  /* ── 状态 ── */
  var W = 0, H = 0, dpr = 1;
  var particles = [];           // 主粒子（text / wisp / dot / ring）
  var escapees = [];            // 逃逸微粒池（仅成字后存活）
  var textSamples = [];         // 文字采样点（供逃逸微粒取用）
  var dotCx = 0, dotCy = 0;     // 「·」的中心（视口坐标）
  var ctrX = 0, ctrY = 0;       // 球心 / 文字中心（视口坐标）
  var stageDocTop = 0, stageH = 0;
  var baseR = 0;                // 球体半径 px

  var phase = 'idle';           // idle|converge|sphere|pulse|explode|form|hold|scatter|free|reform
  var phaseT0 = 0;
  var everFormed = false;       // 字是否成形过（决定回顶时是重组还是继续自动线）

  var mouse = { x: -9999, y: -9999, vx: 0, vy: 0, px: -9999, py: -9999, at: 0 };

  var stageEl = document.getElementById('hero-stage');

  /* ═══ 字形级遮罩（涵尊 2026-10-02：「只在文字字体处做分层」）═══
     用 Range.getClientRects() 取**每一行文字的紧致矩形**（不是容器框），
     粒子落进去才淡出。于是：卡片内部、行间、标题周围粒子照常穿行并与
     文字相融，只有笔画本身不会被盖住 —— 这是"相融"与"挡住"的分界。
     分桶（按 y 每 36px）避免逐粒子遍历全部矩形。 */
  var TEXT_SEL = ['.nav-brand', '.top-nav a', '.top-nav-actions', '.hero-words',
                  '.hero-cta .cta-lead', '.section-head', '.value-card',
                  '.capsule-item', '.cta-band h2', '.foot span'];
  var maskRects = [], maskBuckets = [];
  var MASK_BAND = 36, MASK_PAD = 1;
  /* ⚠️ 2026-11-04 第五版：MASK_SOFT 7 → 15。
     原来的 7px 羽化在 1:1 下刚好够用，但在**缩放 / DPR 变化**后矩形会错位
     几像素，边缘就成了一条直的切口 —— 视觉上正是「一块没渲染的缺口」
     （涵尊：「就是一个缺口样子，没有渲染的样子」「有两个」）。
     羽化拉到 15px 后，即使错位 5px 也只有一段柔和过渡，读不出直边。 */
  var MASK_SOFT = 15;

  function collectTextRects() {
    maskRects.length = 0;
    for (var i = 0; i < TEXT_SEL.length; i++) {
      var els = document.querySelectorAll(TEXT_SEL[i]);
      for (var j = 0; j < els.length; j++) {
        // ⚠️ 只对**真的看得见**的文字做遮罩。之前不判可见性：只要节点在
        //    DOM 里就采集矩形 —— 一个 opacity:0 的文本块会在粒子场里
        //    挖出一块看不见字的空白矩形（读作「没渲染的缺口」）。
        var cs = window.getComputedStyle(els[j]);
        if (cs.visibility === 'hidden' || parseFloat(cs.opacity) < 0.5) continue;
        var walker = document.createTreeWalker(els[j], NodeFilter.SHOW_TEXT, null);
        var node;
        while ((node = walker.nextNode())) {
          if (!node.nodeValue || !node.nodeValue.trim()) continue;
          var range = document.createRange();
          range.selectNodeContents(node);
          var rects = range.getClientRects();
          for (var k = 0; k < rects.length; k++) {
            var r = rects[k];
            if (r.width < 2 || r.height < 2) continue;
            if (r.bottom < -20 || r.top > H + 20) continue;
            // 容器级巨型矩形（几乎满屏宽且很高）不是「一行字」，是布局盒。
            // 采到它就会在粒子场里挖掉一大块 —— 直接丢弃。
            if (r.width > W * 0.95 && r.height > 120) continue;
            maskRects.push(r.left - MASK_PAD, r.top - MASK_PAD,
                           r.right + MASK_PAD, r.bottom + MASK_PAD);
          }
        }
      }
    }
    maskBuckets.length = 0;
    for (var q = 0; q < maskRects.length; q += 4) {
      var b0 = Math.max(0, Math.floor(maskRects[q + 1] / MASK_BAND));
      var b1 = Math.floor(maskRects[q + 3] / MASK_BAND);
      for (var b = b0; b <= b1 && b < 400; b++) {
        if (!maskBuckets[b]) maskBuckets[b] = [];
        maskBuckets[b].push(q);
      }
    }
  }

  // 1 = 可见；0 = 落在笔画上（淡出）；中间为渐隐带
  function maskAt(x, y) {
    var arr = maskBuckets[Math.floor(y / MASK_BAND)];
    if (!arr) return 1;
    var m = 1;
    for (var i = 0; i < arr.length; i++) {
      var o = arr[i];
      var x0 = maskRects[o], y0 = maskRects[o + 1];
      var x1 = maskRects[o + 2], y1 = maskRects[o + 3];
      if (x < x0 - MASK_SOFT || x > x1 + MASK_SOFT
          || y < y0 - MASK_SOFT || y > y1 + MASK_SOFT) continue;
      var f;
      if (x > x0 && x < x1 && y > y0 && y < y1) f = 0;
      else {
        var dx = Math.max(x0 - x, x - x1, 0);
        var dy = Math.max(y0 - y, y - y1, 0);
        f = Math.sqrt(dx * dx + dy * dy) / MASK_SOFT;
      }
      if (f < m) m = f;
    }
    return m;
  }

  /* ⚠️ 曾用过「容器级矩形 + 整块底色遮挡」：会在粒子场里挖出大片空白
     （涵尊：「那一块方形地方，违和感太明显」/「粒子跟文字相融，更自然」）。
     容器级是补丁，字形级才是根治。 */

  /* ═══ 文字采样（含两个实测 bug 的防护）═══ */
  function sampleText(fontSize) {
    var off = document.createElement('canvas');
    var octx = off.getContext('2d');
    var font = '400 ' + fontSize + 'px "Instrument Serif","Noto Serif SC",serif';
    octx.font = font;
    var metrics = octx.measureText(CFG.text);
    var w = Math.ceil(metrics.width) + Math.ceil(fontSize * 0.4);
    var h = Math.ceil(fontSize * 1.5);
    off.width = w; off.height = h;
    octx.font = font;
    octx.textAlign = 'center';
    octx.textBaseline = 'middle';
    octx.fillStyle = '#000';
    octx.fillText(CFG.text, w / 2, h / 2);

    var data = octx.getImageData(0, 0, w, h).data;
    var pts = [];
    var step = CFG.sampleStep;

    // ⚠️ 越界读必须返回 0（"无墨"）：data[...] 越界是 undefined，而
    //    `undefined <= 128` 恒为 false → 会被当成"有墨"，字糊成矩形（v2 的根因）。
    function inkAt(x, y) {
      if (x < 0 || y < 0 || x >= w || y >= h) return 0;
      return data[((y | 0) * w + (x | 0)) * 4 + 3];
    }
    // 笔画"内核"判定半径：上下左右各隔该距离仍是墨 → 判定为笔画内部。
    // 1.6 步长下取 3px（≈2 个采样间距），对应笔画宽度 ≥7px 的段一定有内核。
    var coreR = Math.max(2, Math.round(step * 1.9));

    // 「·」的精确位置（不能用 w/2 近似 —— 各字宽度不等，会落到「课」上）
    var totalW = metrics.width;
    var prefixW = octx.measureText('拾光 ').width;
    var dotW = octx.measureText('·').width;
    var dotLocalCx = w / 2 - totalW / 2 + prefixW + dotW / 2;

    for (var y = 0; y < h; y += step) {
      var py = y | 0;   // ⚠️ 必须取整：浮点索引越界 → undefined <= 128 恒 false
      for (var x = 0; x < w; x += step) {
        var px = x | 0; //    → 整片被判"有墨"，字糊成矩形（v2 踩过的根因）
        if (inkAt(px, py) <= 128) continue;
        // 跳过「·」字形区 —— 它采样出来是小方块，改由下方程序化生成星核
        if (Math.abs(x - dotLocalCx) < dotW * 0.8) continue;
        var nz = noise2(px * CFG.noiseScale + SEED * 0.0007, py * CFG.noiseScale);

        // ── 内核 / 边缘 双层（2026-10-03）──
        // 只做"概率丢弃"仍不够：边缘点被丢得多、抖得大，放大看轮廓像被啃过，
        // 读成"半坏的网点"而不是"墨线"。所以按**是否笔画内部**分两层：
        //   内核：100% 保留 + 抖动收到 0.45 倍 + 点略大 → 笔画一定有连续脊线
        //         （这是"笔画不可能再缺一半"的第二道保险，第一道是概率化丢弃）
        //   边缘：按噪声概率保留（下限 0.55）+ 全抖动 + 点更小 → 墨渗毛边
        // ⚠️ 只作用于**文字采样**。球体阶段不经过这里，仍保持"粒粒分明"。
        var core = inkAt(px - coreR, py) > 128 && inkAt(px + coreR, py) > 128
                && inkAt(px, py - coreR) > 128 && inkAt(px, py + coreR) > 128;
        var jit, k;
        if (core) {
          jit = CFG.jitterPx * 0.45;
          k = 1.00 + nz * 0.22;
        } else {
          jit = CFG.jitterPx;
          k = 0.70 + nz * 0.32;
          if (Math.random() > 0.55 + 0.45 * nz) continue;
        }
        pts.push({
          x: x + rnd(-jit, jit),
          y: y + rnd(-jit, jit),
          k: k,
        });
      }
    }
    return { points: pts, w: w, h: h, fontSize: fontSize, dotLocalCx: dotLocalCx };
  }

  /* ═══ 布局与粒子构建 ═══ */
  function layout() {
    // DPR 上限 1.5（原 2）—— 1440×950 在 DPR2 下有 550 万像素要每帧清+画，
    // 高分辨率屏上这是帧率杀手；1.5 能把填充成本砍掉约 44%，肉眼几乎无差
    dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    W = window.innerWidth;
    H = window.innerHeight;
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    canvas.style.width = W + 'px';
    canvas.style.height = H + 'px';
    // 身份变换：后续**一律按设备像素作图**（位置取整 + 1:1 贴图 = 零模糊）
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.imageSmoothingEnabled = false;
    buildAtlas();

    var rect = stageEl.getBoundingClientRect();
    stageH = rect.height;
    stageDocTop = rect.top + window.scrollY;
    ctrX = rect.left + rect.width / 2;
    ctrY = rect.top + rect.height / 2;
    baseR = Math.min(W, stageH) * CFG.sphereR;

    buildParticles();
    /* 字形矩形有三个会过期的时间点，都要重采：字体换入（行宽变）、
       窗口尺寸变化、图片/字体的延迟布局。只靠 scroll 触发不够 ——
       首屏不动鼠标就不会重采，过期矩形会在粒子场里留下直的切边。 */
    [60, 420, 1200, 2600].forEach(function (ms) {
      setTimeout(collectTextRects, ms);
    });
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(function () { collectTextRects(); });
    }
  }

  function buildParticles() {
    particles = [];
    textSamples = [];

    // 字号：涵尊反馈「字体太小」—— 上限由 120 提到 165，宽度预算放到 90%
    var fontSize = Math.round(Math.min(W * 0.125, stageH * 0.55, 176));
    var sampled = sampleText(fontSize);
    var scale = Math.min(1, (W * 0.93) / sampled.w, (stageH * 0.72) / sampled.h);

    // ⚠️ 居中要用**墨迹包围盒**，不能用字体度量框：字形上下留白不对称
    //    （实测度量居中会偏十几像素，涵尊反馈「字体也要上下水平居中」）。
    //    这里按采样点的实际范围算中心，再把它平移到 (ctrX, ctrY)——
    //    全过程无随机，任何一次加载都落在同一位置。
    var rawPts = sampled.points;
    var minX = 1e9, maxX = -1e9, minY = 1e9, maxY = -1e9;
    for (var q = 0; q < rawPts.length; q++) {
      var rp = rawPts[q];
      if (rp.x < minX) minX = rp.x;
      if (rp.x > maxX) maxX = rp.x;
      if (rp.y < minY) minY = rp.y;
      if (rp.y > maxY) maxY = rp.y;
    }
    if (minX > maxX) { minX = 0; maxX = sampled.w; minY = 0; maxY = sampled.h; }
    var inkCx = (minX + maxX) / 2, inkCy = (minY + maxY) / 2;
    // 雾翳椭圆的基准尺寸（沿用墨迹尺寸；改居中时曾漏掉这两行 → drawW is not defined）
    var drawW = (maxX - minX) * scale, drawH = (maxY - minY) * scale;
    var ox = ctrX - inkCx * scale;          // 墨迹中心 → ctrX（水平居中）
    var oy = ctrY - inkCy * scale;          // 墨迹中心 → ctrY（垂直居中）
    dotCx = ox + sampled.dotLocalCx * scale;
    dotCy = ctrY;

    var pts = sampled.points;
    if (pts.length > CFG.maxParticles) {
      var keep = CFG.maxParticles / pts.length;
      pts = pts.filter(function () { return Math.random() < keep; });
    }
    pts.forEach(function (q) {
      textSamples.push({ x: ox + q.x * scale, y: oy + q.y * scale, k: q.k || 1 });
    });

    // 文字粒子的**最小可绘尺寸**：devSize = round(r·2·dpr) 必须 ≥ 2。
    // ⚠️ 否则在 DPR=1 屏上，「尘」档（占 46%）会退化成 1px 灰点 ——
    //    笔画读成"沙"、并让人误判成"缺笔画"（这是环境差异的第二个来源）。
    //    下限随 dpr 反比走 → 1440 屏与 Retina 屏的文字重量一致。
    //    只作用于 role='text'：球体/雾翳/逃逸微粒仍保留各自的细尘层次。
    var minTextR = 0.78 / dpr;

    var i, p;
    // 云絮：每团带**不同权重与尺度** —— 权重大的团吸附更多粒子、
    // 尺度大的团更弥散。均匀的球看起来"规整"（涵尊反馈），要靠这个破掉。
    var clumps = [];
    var wAcc = 0;
    for (i = 0; i < CFG.clumpCount; i++) {
      var a = rnd(0, Math.PI * 2), z = rnd(-0.75, 0.75), rr = Math.sqrt(1 - z * z);
      var w = rnd(0.55, 1.9);              // 团权重：差距拉大 → 疏密不均
      wAcc += w;
      clumps.push({
        x: rr * Math.cos(a), y: z, z: rr * Math.sin(a),
        w: w, wEnd: wAcc,
        spread: rnd(0.30, 0.72),           // 团尺度：0.3 紧实 / 0.72 弥散
      });
    }

    // ── 文字粒子（主cast）──
    for (i = 0; i < textSamples.length; i++) {
      p = makeParticle('text', pickTone());
      p.tx = textSamples[i].x; p.ty = textSamples[i].y;
      p.r *= textSamples[i].k;          // 粒径随密度噪声变化（疏处小、密处大）
      if (p.r < minTextR) p.r = minTextR;   // 见上方 minTextR：文字粒子不出现 1px 灰点
      assignSphereSlot(p, clumps, false);
      particles.push(p);
    }

    // ── 雾翳粒子（星云质感 → 成字后转为绕字薄雾）──
    // 色调只用冰蓝/银灰：雾要"薄"，深色调在纸面上会积成灰云（实测踩过）
    for (i = 0; i < CFG.dustCount; i++) {
      var dg = Math.random();
      p = makeParticle('wisp', dg < 0.4 ? 'ink2' : (dg < 0.78 ? 'slate' : 'silver'));
      p.r = rnd(0.45, 0.9);
      p.aMul = rnd(0.45, 0.8);
      assignSphereSlot(p, clumps, true);
      // 雾化锚点：绕文字区域的椭圆轨道
      p.fogOrbitR = rnd(0.55, 1.25) * drawW * 0.5;
      p.fogOrbitY = rnd(0.35, 0.9) * drawH;
      p.fogAng = rnd(0, Math.PI * 2);
      p.fogSpin = rnd(0.05, 0.16) * (Math.random() < 0.5 ? 1 : -1); // rad/s
      particles.push(p);
    }

    // ── 「·」：**完全由球体里的粒子组成**（涵尊：「字体角落的点也要从粒子球来」）──
    //    它和马/砂/尘 都是同一批粒子，只是目标点落在「·」位置：
    //    球体阶段它们在球里、爆炸时一起飞出去、成形时一起落成这个点。
    //    构成：密实金色核（读成一个"点"）+ 一圈淡金粒子晕（粒子的层次，不用贴图光晕）
    var dotR = fontSize * scale * 0.055;
    for (i = 0; i < 90; i++) {                     // 核：密实
      p = makeParticle('dot', Math.random() < 0.35 ? 'goldLt' : 'gold');
      var da = rnd(0, Math.PI * 2);
      var dr = Math.sqrt(Math.random()) * dotR;
      p.tx = dotCx + Math.cos(da) * dr;
      p.ty = dotCy + Math.sin(da) * dr * 0.92;
      p.r = rnd(1.0, 1.7);
      assignSphereSlot(p, clumps, false);
      particles.push(p);
    }
    for (i = 0; i < 26; i++) {                     // 晕：一圈更小更淡的金粒
      p = makeParticle('dot', 'gold');
      var ha = rnd(0, Math.PI * 2);
      var hr = dotR * rnd(1.25, 2.05);
      p.tx = dotCx + Math.cos(ha) * hr;
      p.ty = dotCy + Math.sin(ha) * hr * 0.92;
      p.r = rnd(0.55, 0.95);
      p.aMul = rnd(0.45, 0.75);
      assignSphereSlot(p, clumps, false);
      particles.push(p);
    }

    normalizeBall();
  }

  /* 尺寸归一化：把球的**表观半径**锁在同一档。
     取非微尘粒子半径的 90 分位作为"球的有效半径"，整颗按 1/p90 缩放 ——
     于是无论这次随机到哪种疏密分布，球看上去都一样大
     （涵尊：「随机的样式就保持在这个大小左右，不要太小或者太大」）。 */
  function normalizeBall() {
    var rs = [], i;
    for (i = 0; i < particles.length; i++) {
      if (particles[i].role !== 'wisp') rs.push(particles[i].sRad);
    }
    if (!rs.length) return;
    rs.sort(function (a, b) { return a - b; });
    var p90 = rs[Math.min(rs.length - 1, Math.floor(rs.length * 0.9))] || 1;
    var k = 1 / p90;
    for (i = 0; i < particles.length; i++) {
      var q = particles[i];
      q.sx *= k; q.sy *= k; q.sz *= k; q.sRad *= k;
    }
  }

  function makeParticle(role, tone) {
    var p = {
      role: role, tone: tone,
      // 3D 球槽（球坐标由 assignSphereSlot 填）
      sx: 0, sy: 0, sz: 0, sRad: 0, spinB: 0,
      tx: 0, ty: 0,                     // 文字目标
      x: 0, y: 0, vx: 0, vy: 0,
      ex: 0, ey: 0,                     // 爆炸/散场终点
      mx: 0, my: 0,                     // 弹道控制点（二次贝塞尔 → 弧线，不是直线）
      spd: 1, d2: 0,                    // 本粒子自己的时长倍率与延迟
      fromX: 0, fromY: 0,               // 相位起点
      r: 0, tier: 0,         // 粒径档位与半径（由 tierSize 填）
      lum: 1,                // 法线光照明暗（仅球体阶段有意义）
      aMul: 1,               // 单粒子透明度倍率（「尘」更淡）
      phase: rnd(0, Math.PI * 2),
      wobW: rnd(0.4, 1.1),              // 径向抖动频率
      stagger: rnd(0, CFG.staggerMs),
      depth: 1,
      // 鼠标捕获状态
      cap: false, capT0: 0, capDur: 0, capCoolUntil: 0,
      capOrbitR: 0, capOrbitA: 0, capOrbitW: 0,
      // 雾翳字段（role=wisp）
      fogOrbitR: 0, fogOrbitY: 0, fogAng: 0, fogSpin: 0, fogSize: 20,
      ringAng: 0, ringR: 0,
    };
    tierSize(p);      // ⚠️ 必须在 return 之前 —— 之前写在 return 之后成了
    return p;         //    不可达代码，粒子半径恒为 0、字整个画不出来（实测踩过）
  }

  /* 多粒径指派：大 / 中 / 小 三档。
     「硬金属」的观感来自**大点必须是亮色**（亮金或银灰的实心点），
     灰墨大点只会显脏。所以大档会顺带换色。 */
  function tierSize(p) {
    var roll = Math.random();
    if (roll < CFG.tierBigRatio) {
      p.tier = 2;
      p.r = rnd(CFG.sizeBig[0], CFG.sizeBig[1]);
      if (p.role === 'text') {
        var g = Math.random();
        p.tone = g < 0.16 ? 'goldLt' : (g < 0.38 ? 'gold' : 'silver');
      }
    } else if (roll < CFG.tierBigRatio + CFG.tierMidRatio) {
      p.tier = 1;
      p.r = rnd(CFG.sizeMid[0], CFG.sizeMid[1]);
    } else {
      p.tier = 0;
      p.r = rnd(CFG.sizeFine[0], CFG.sizeFine[1]);
      p.aMul = rnd(0.72, 0.95);         // 「尘」略淡（0.5 会淡到近乎不可见）
    }
  }

  // 球槽：云絮核**靠近球心**（模长 ~0.45）+ 较大散布 —— 各云絮相互交叠，
  // 合成一个球、内部有云状纹理。若云絮核放在单位球面上（模长 1），
  // 会裂成几团分离的棉球（第一版实测就是这样，不像一个球体）。
  function assignSphereSlot(p, clumps, isHaze) {
    // 按权重挑云絮（不是均匀随机）—— 权重大的团粒子更多
    var total = clumps[clumps.length - 1].wEnd, pick = Math.random() * total, c = clumps[0];
    for (var ci = 0; ci < clumps.length; ci++) {
      if (pick <= clumps[ci].wEnd) { c = clumps[ci]; break; }
    }
    var spread = isHaze ? 0.62 : c.spread;
    var gx = c.x * 0.45 + rnd(-spread, spread);
    var gy = c.y * 0.45 + rnd(-spread, spread) * 0.85;
    var gz = c.z * 0.45 + rnd(-spread, spread);
    var len = Math.sqrt(gx * gx + gy * gy + gz * gz) || 1;
    // 半径：云絮偏于中外层；雾翳更弥散
    var rr;
    if (isHaze) rr = rnd(0.35, 1.22);
    else if (Math.random() < 0.12) rr = rnd(1.04, 1.20);   // 外围散丝（破轮廓）
    // 幂次由 coreBias 控制：小 → 更多粒子压向核心；大 → 更多留在壳层
    else rr = 0.18 + 0.82 * Math.pow(Math.random(), CFG.coreBias);
    // 半径再乘一层噪声 → 球体表面出现疏密团块，而不是均匀的球壳
    var bnz = noise2((gx / len) * 3.2, (gy / len) * 3.2);
    rr *= 0.88 + 0.22 * bnz;
    p.sx = (gx / len) * rr;
    p.sy = (gy / len) * rr * CFG.flatY;   // 扁环形状：压 y
    p.sz = (gz / len) * rr;
    p.sRad = rr;
    // 差速自转量化为桶号（查表用）：rr 越小越靠内核 → 桶号越小 → 转得越快
    p.spinB = Math.round((1 - Math.min(rr, 1)) * (ROT_BUCKETS - 1));
  }

  /* ═══ 球体投影（自转 + 抖动 + 透视）═══
     ⚠️ 性能：逐粒子调 Math.cos/sin 是汇聚与球体期掉帧的主因
     （7000 粒子 × 每帧 4~6 次三角 ≈ 3 万次/帧）。改法是把两类三角函数
     预先算成查表：
       ① 倾角 cos/sin —— 常量，启动时算一次
       ② 自转角 cos/sin —— 按「差速桶」每帧算 8 组（内快外慢量化为 8 档，
          视觉无差），粒子只查表做乘法
     */
  var TILT_COS = Math.cos(CFG.tilt), TILT_SIN = Math.sin(CFG.tilt);
  // 光源单位向量（立体感用）—— 每次加载由 vary() 重掷方位
  var LIGHT = (function () {
    var v = CFG.light, n = Math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]) || 1;
    return [v[0] / n, v[1] / n, v[2] / n];
  })();
  var ROT_BUCKETS = 8;
  var rotCos = new Float32Array(ROT_BUCKETS);
  var rotSin = new Float32Array(ROT_BUCKETS);

  function updateRotTable(tSec) {
    var base = tSec * CFG.spinRevPerS * Math.PI * 2;
    for (var b = 0; b < ROT_BUCKETS; b++) {
      // b=0 → 内核（最快），b=ROT_BUCKETS-1 → 外缘（最慢）
      var f = 1 + CFG.spinDiff * (1 - b / (ROT_BUCKETS - 1));
      var ang = base * f;
      rotCos[b] = Math.cos(ang);
      rotSin[b] = Math.sin(ang);
    }
  }

  function spherePos(p, radiusScale, wobbleOn, tSec, wobScale) {
    var c = rotCos[p.spinB], s = rotSin[p.spinB];
    var wob = wobbleOn
      ? 1 + CFG.wobbleAmp * (wobScale || 1) * Math.sin(tSec * p.wobW * 2 + p.phase)
      : 1;
    var R = baseR * radiusScale * wob;
    var x1 = p.sx * c + p.sz * s;
    var z1 = -p.sx * s + p.sz * c;
    var y1 = p.sy;
    // 绕 X 轴倾斜（常量查表）
    var y2 = y1 * TILT_COS - z1 * TILT_SIN;
    var z2 = y1 * TILT_SIN + z1 * TILT_COS;
    var persp = 1 / (1 + z2 * CFG.depth);
    p.depth = persp;
    // 法线 = 旋转后的单位方向（长度 = sRad）。与光源点乘 → 明暗。
    var inv = 1 / (p.sRad || 1);
    var ndl = (x1 * LIGHT[0] + y1 * LIGHT[1] + z2 * LIGHT[2]) * inv;
    p.lum = 0.28 + 0.72 * (ndl > 0 ? ndl : 0);
    return { x: ctrX + x1 * R * persp, y: ctrY + y2 * R * persp };
  }

  /* ═══ 相位工具 ═══ */
  function setPhase(name, now) {
    phase = name;
    phaseT0 = now;
    var i, p;
    for (i = 0; i < particles.length; i++) {
      p = particles[i];
      p.fromX = p.x; p.fromY = p.y;
      // 爆炸目标点在**进入相位时**一次性算好 —— 不能在渲染循环里用
      // 「p.ex 是否已赋值」来判断：ex 初值为 0，`!p.ex && p.ex !== 0`
      // 恒为 false，目标点永远不会被赋值，粒子会全部飞向 (0,0)
      // 左上角（v3 实测的真 bug）。
      // 距离下限 0.35、上限 1.15 × 视口长边的一半 —— 保证**炸满全屏**
      // （涵尊反馈「爆炸不是全屏」：旧值上限只到 0.42×长边，够不到边缘）。
      if (name === 'explode') {
        // ⚠️ 涵尊 2026-10-02 二次反馈：炸开时出现**环状薄壳**（中间空一圈）。
        // 根因有二：① 每颗粒子有自己的时长(spd)与延迟(d2) → 分层成壳；
        //           ② 距离用幂律 far³ → 绝大多数粒子距离相近 → 形成薄环。
        // 改法：**统一节奏**（一起出发、一起到位）+ **距离铺满全范围**
        // （幂次 0.55 → 近处也有大量粒子，壳自然消解）。
        var dx = p.x - ctrX, dy = p.y - ctrY;
        var outAng = Math.atan2(dy, dx);
        var ang = outAng + rnd(-1.4, 1.4);
        if (Math.random() < 0.25) ang = rnd(0, Math.PI * 2);     // 一部分完全随机
        var far = Math.random();
        var dist = Math.max(W, H) * (0.05 + 0.72 * Math.pow(far, 0.55));
        p.ex = p.x + Math.cos(ang) * dist;
        p.ey = p.y + Math.sin(ang) * dist;
        // 弧线弹道：轻微偏折即可（幅度太大反而不平滑）
        var mAng = ang + rnd(-0.35, 0.35);
        var mR = dist * rnd(0.15, 0.40);
        p.mx = p.x + Math.cos(mAng) * mR;
        p.my = p.y + Math.sin(mAng) * mR;
        p.spd = 1;                        // 统一时长 → 一起到位
        p.d2 = 0;                         // 无启动延迟 → 不分层
      }
    }
  }
  function phaseT(now) { return now - phaseT0; }

  /* 脉冲幅度曲线：**幅度随进度渐强**（不是等幅跳动）。
     前段只有 3.5% 的轻颤，后段涨到 16% 的吞吐，最后再额外紧一口 → 爆炸。
     用幂函数调制幅度 + 正弦打拍，所以每一拍都是丝滑的。 */
  function pulseScale(u) {
    u = clamp01(u);
    // ① 基线：平滑地持续收缩 → 最后挤成一个小球（半径约 45%）
    var base = 1 - CFG.pulseShrink * easeInOutSine(u);
    // ② 叠加：幅度渐强的打拍（前段几乎察觉不到，后段吞吐明显）
    var amp = CFG.pulseAmp0 + (CFG.pulseAmp1 - CFG.pulseAmp0) * Math.pow(u, 1.6);
    var beat = 1 - amp * Math.sin(u * CFG.pulseBeats * Math.PI * 2);
    // ③ 临爆前再紧一记（幂次平滑，不顿挫）
    return base * beat * (1 - CFG.pulseSqueeze * Math.pow(u, 4));
  }

  /* ═══ 散场与重组（滚动驱动）═══ */
  function startScatter(now) {
    var i, p;
    var margin = Math.max(W, H) * 0.14;   // 终点越过视口边界多少
    for (i = 0; i < particles.length; i++) {
      p = particles[i];
      // ⚠️ 涵尊 2026-10-03：「往下滑时粒子应当**直接炸开飞出页面**」。
      //    旧实现把落点撒在 [0,W]×[0,H]（**视口内**），读作"炸满屏幕然后淡出"。
      //    改为**径向外抛**：方向 =「粒子相对文字中心」的方位 + 抖动，
      //    距离 = 这条射线离开「视口+margin」所需长度 × 1.0~1.42
      //    → 无论方向如何，**一定飞到页面外**（否则水平方向的粒子够不到边）。
      var ang = Math.atan2(p.y - ctrY, p.x - ctrX) + rnd(-0.72, 0.72);
      if (Math.random() < 0.24) ang = rnd(0, Math.PI * 2);   // 少数全向飞散
      var ca = Math.cos(ang), sa = Math.sin(ang);
      // 射线 (ctr + t·dir) 离开视口所需的最小 t（分轴求交再取小）
      var tx = ca > 1e-6 ? (W + margin - ctrX) / ca
             : ca < -1e-6 ? (-margin - ctrX) / ca : 1e9;
      var ty = sa > 1e-6 ? (H + margin - ctrY) / sa
             : sa < -1e-6 ? (-margin - ctrY) / sa : 1e9;
      var dist = Math.min(tx, ty) * rnd(1.0, 1.42);
      p.ex = ctrX + ca * dist;
      p.ey = ctrY + sa * dist;
      // 弧线：控制点在中点的基础上沿**垂直方向**偏移 → 外抛弧（不是直线）
      var perp = rnd(-0.14, 0.14) * dist;
      p.mx = (p.x + p.ex) * 0.5 - sa * perp;
      p.my = (p.y + p.ey) * 0.5 + ca * perp;
      p.spd = 1;              // 统一节奏（要一起到位）
      p.d2 = 0;
      p.vx = 0; p.vy = 0;
      p.cap = false;
    }
    setPhase('scatter', now);
  }

  /* 回到顶部 → 重现：粒子**从页面四周重新出现**，直接聚成文字。
     ⚠️ 必须先 seedFromEdges() 把位置重置到四周环形云上。否则 fromX/fromY
     仍是散场时留在屏幕各处的坐标，reform 就变成「从散落处飞回来」——
     涵尊 2026-10-03 明确不要这种冗余动画。
     seedFromEdges 内部会 updateRotTable(0)，球体自转表也一并归零。 */
  function startReform(now) {
    seedFromEdges();
    setPhase('reform', now);
    escapees.length = 0;   // 逃逸微粒在重组后重新生成
    setCanvasOpacity(1, false);   // 画布先显形，粒子再从四周聚成文字
  }

  /* ═══ 画布显隐（散场后收干净 / 回顶重现）═══
     涵尊 2026-10-03：下滑时粒子**径向飞出页面**（见 startScatter），
     所以散场结束时视口内本已无粒子；这里负责把画布不透明度收干净并
     停掉 rAF，免得不可见还在空转。淡出动画交给 CSS 的过渡（见
     lumiclay.css #hero-canvas），这里只设值。 */
  var fadeTimer = null;

  function canvasOpacity() {
    var v = parseFloat(canvas.style.opacity);
    return isNaN(v) ? 1 : v;
  }
  function setCanvasOpacity(v, stopAfter) {
    canvas.style.opacity = v;
    if (fadeTimer) { clearTimeout(fadeTimer); fadeTimer = null; }
    if (v > 0) {
      startLoop();
    } else if (stopAfter) {
      // 等过渡走完再停帧，否则会在「还看得见」的时候把画面冻住
      fadeTimer = setTimeout(stopLoop, CFG.fadeMs + 60);
    }
  }

  /* ═══ 逃逸微粒（象征时间流逝：从字缘持续逸出、上升、消散）═══ */
  function spawnEscapee() {
    if (!textSamples.length) return null;
    var s = textSamples[(Math.random() * textSamples.length) | 0];
    return {
      x: s.x + rnd(-1, 1), y: s.y + rnd(-1, 1),
      vx: rnd(-6, 6), vy: rnd(-22, -8),    // 上升为主
      drift: rnd(0.6, 1.6),                 // 正弦漂移频率
      life: 0, maxLife: rnd(CFG.escapeLife[0], CFG.escapeLife[1]),
      r: rnd(0.35, 0.8),
      tone: Math.random() < 0.15 ? 'gold' : (Math.random() < 0.5 ? 'slate' : 'silver'),
      seed: rnd(0, Math.PI * 2),
    };
  }

  function updateEscapees(dt, tSec) {
    var want = (phase === 'hold') ? CFG.escapeCount : 0;
    while (escapees.length < want) escapees.push(spawnEscapee());
    for (var i = escapees.length - 1; i >= 0; i--) {
      var e = escapees[i];
      if (!e) { escapees.splice(i, 1); continue; }
      e.life += dt;
      e.x += (e.vx + Math.sin(tSec * e.drift + e.seed) * 7) * dt / 1000;
      e.y += e.vy * dt / 1000;
      if (e.life >= e.maxLife) {
        if (phase === 'hold') escapees[i] = spawnEscapee();
        else escapees.splice(i, 1);
      }
    }
  }

  /* ═══ 鼠标捕获（散场后的跟随 → 释放 → 四散）═══ */
  function updateMouse() {
    var nowMs = performance.now();
    var dtm = Math.max(1, nowMs - mouse.at);
    // 速度做 EMA 平滑，避免一帧的尖峰把粒子甩飞
    var ivx = (mouse.x - mouse.px) / dtm * 1000;
    var ivy = (mouse.y - mouse.py) / dtm * 1000;
    mouse.vx = mouse.vx * 0.7 + ivx * 0.3;
    mouse.vy = mouse.vy * 0.7 + ivy * 0.3;
    mouse.px = mouse.x; mouse.py = mouse.y; mouse.at = nowMs;
  }

  function updateFree(p, dt, nowMs, tSec) {
    var dts = dt / 1000, i;
    if (phase === 'scatter') {
      // 起飞要「炸」：easeOutCubic → 初速最大、随后滑行出画。
      // （easeInOutSine 是匀入匀出，读作"缓缓推开"，不符合"炸开飞出"的语义）
      var u = easeOutCubic(clamp01(phaseT(nowMs) / CFG.scatterMs));
      var iu = 1 - u;
      p.x = iu * iu * p.fromX + 2 * u * iu * p.mx + u * u * p.ex;
      p.y = iu * iu * p.fromY + 2 * u * iu * p.my + u * u * p.ey;
      return;
    }

    // ── 捕获中：跟随鼠标 2~3 秒（绕光标小轨道 + 继承光标速度）──
    if (p.cap) {
      p.capOrbitA += p.capOrbitW * dts;
      var gx = mouse.x + Math.cos(p.capOrbitA) * p.capOrbitR;
      var gy = mouse.y + Math.sin(p.capOrbitA) * p.capOrbitR * 0.8;
      var k = Math.min(1, 6.5 * dts);           // 弹簧系数（跟手但不瞬移）
      p.x += (gx - p.x) * k + mouse.vx * CFG.carryVel * dts;
      p.y += (gy - p.y) * k + mouse.vy * CFG.carryVel * dts;
      if (nowMs - p.capT0 >= p.capDur) {
        // 释放：给一个很轻的离心力，随后回到自由布朗运动
        var dx = p.x - mouse.x, dy = p.y - mouse.y;
        var d = Math.sqrt(dx * dx + dy * dy) || 1;
        p.vx = (dx / d) * rnd(14, 30) + mouse.vx * 0.12;
        p.vy = (dy / d) * rnd(14, 30) + mouse.vy * 0.12;
        p.cap = false;
        p.capCoolUntil = nowMs + CFG.captureCooldown;
      }
      return;
    }

    // ── 新捕获：鼠标移动中，附近一部分粒子被吸引 ──
    var mSpeed = Math.sqrt(mouse.vx * mouse.vx + mouse.vy * mouse.vy);
    if (mSpeed > CFG.mouseSpeedMin && nowMs >= p.capCoolUntil) {
      var mdx = p.x - mouse.x, mdy = p.y - mouse.y;
      if (mdx * mdx + mdy * mdy < CFG.mouseR * CFG.mouseR
          && Math.random() < CFG.captureRatio * dts * 8) {
        p.cap = true;
        p.capT0 = nowMs;
        p.capDur = rnd(CFG.captureDur[0], CFG.captureDur[1]);
        p.capOrbitR = rnd(CFG.orbitR[0], CFG.orbitR[1]);
        p.capOrbitA = Math.atan2(mdy, mdx);
        p.capOrbitW = rnd(1.2, 2.6) * (Math.random() < 0.5 ? 1 : -1);
        return;
      }
    }

    // ── 自由布朗运动（细腻 = 慢 + 阻尼 + 弱扰动）──
    p.vx = p.vx * CFG.damp + rnd(-1, 1) * CFG.jitter * (dt / 16.7) * 10;
    p.vy = p.vy * CFG.damp + rnd(-1, 1) * CFG.jitter * (dt / 16.7) * 10;
    var sp2 = p.vx * p.vx + p.vy * p.vy;
    if (sp2 > CFG.vMax * CFG.vMax) {
      var sc = CFG.vMax / Math.sqrt(sp2);
      p.vx *= sc; p.vy *= sc;
    }
    p.x += p.vx * dts;
    p.y += p.vy * dts;
    // 边缘环绕（比反弹更柔，粒子不会"撞墙感"）
    var m = 24;
    if (p.x < -m) p.x = W + m; else if (p.x > W + m) p.x = -m;
    if (p.y < -m) p.y = H + m; else if (p.y > H + m) p.y = -m;
  }

  /* ═══ 主渲染 ═══ */
  function render(now) {
    var t = phaseT(now);
    var tSec = now / 1000;
    var dt = Math.min(50, now - (render._last || now));
    render._last = now;

    ctx.clearRect(0, 0, canvas.width, canvas.height);

    updateRotTable(tSec);                 // 每帧算 8 组自转角（供查表）
    updateEscapees(dt, tSec);
    if (phase === 'free' || phase === 'scatter') updateMouse();


    // 相位推进
    if (phase === 'converge' && t >= CFG.convergeMs) setPhase('sphere', now);
    else if (phase === 'sphere' && t >= CFG.sphereMs) setPhase('pulse', now);
    else if (phase === 'pulse' && t >= CFG.pulseMs) setPhase('explode', now);
    else if (phase === 'explode' && t >= CFG.explodeMs) setPhase('form', now);
    else if (phase === 'form' && t >= CFG.formMs) {
      setPhase('hold', now);
      everFormed = true;
    } else if (phase === 'scatter' && t >= CFG.scatterMs) {
      // 炸开已到位（粒子此刻已全部飞出视口）。若人已回到顶部 → 直接重组：
      // 否则会落进 free，而回顶时**没有新的 scroll 事件**来唤醒它，画面会一直空着
      // （这是引入淡出后最容易踩的坑）。
      if ((window.scrollY || 0) < CFG.scrollBack) {
        startReform(now);
      } else {
        setPhase('free', now);
        setCanvasOpacity(0, true);   // 画布收干净并停帧（粒子已在视口外）
      }
    }
    else if (phase === 'reform' && t >= CFG.reformMs) setPhase('hold', now);

    var i, p, r, alpha;

    for (i = 0; i < particles.length; i++) {
      p = particles[i];
      var localT = Math.max(0, t - p.stagger);

      switch (phase) {
        case 'converge': {
          // 汇聚期**关掉逐粒子抖动**（wobble）—— 这是初段卡顿的直接来源
          // （每粒子每帧一次 sin）；飞行中本来也看不清那点抖动。
          var u0 = easeInOutSine(clamp01(localT / (CFG.convergeMs - CFG.staggerMs)));
          var sp0 = spherePos(p, 1, false, tSec);
          p.x = p.fromX + (sp0.x - p.fromX) * u0;
          p.y = p.fromY + (sp0.y - p.fromY) * u0;
          break;
        }
        case 'sphere': {
          var sp1 = spherePos(p, 1, true, tSec);
          p.x = sp1.x; p.y = sp1.y;
          break;
        }
        case 'pulse': {
          // 收缩过程中缠绕加剧 → 能量在积累（幅度随进度增长，不突兀）
          var pu = clamp01(t / CFG.pulseMs);
          var sp2 = spherePos(p, pulseScale(pu), true, tSec,
            1 + CFG.pulseWobble * pu);
          p.x = sp2.x; p.y = sp2.y;
          break;
        }
        case 'explode': {
          // 二次贝塞尔（起 → 控制点 → 终点）保持弧线；缓动改 **easeInOutSine**：
          // 起落都平顺（easeOutQuart 那种"猛地一冲再急停"就是之前的不平滑来源）。
          var u3 = easeInOutSine(clamp01(t / CFG.explodeMs));
          var iu3 = 1 - u3;
          p.x = iu3 * iu3 * p.fromX + 2 * u3 * iu3 * p.mx + u3 * u3 * p.ex;
          p.y = iu3 * iu3 * p.fromY + 2 * u3 * iu3 * p.my + u3 * u3 * p.ey;
          break;
        }
        case 'form': {
          var u4 = easeInOutCubic(clamp01(localT / (CFG.formMs - CFG.staggerMs)));
          var tgt = holdTarget(p, tSec);
          p.x = p.fromX + (tgt.x - p.fromX) * u4;
          p.y = p.fromY + (tgt.y - p.fromY) * u4;
          break;
        }
        case 'hold': {
          var ht = holdTarget(p, tSec);
          p.x = ht.x; p.y = ht.y;
          break;
        }
        case 'reform': {
          var u6 = easeInOutCubic(clamp01(localT / (CFG.reformMs - CFG.staggerMs)));
          var rt = holdTarget(p, tSec);
          p.x = p.fromX + (rt.x - p.fromX) * u6;
          p.y = p.fromY + (rt.y - p.fromY) * u6;
          break;
        }
        case 'scatter':
        case 'free':
          updateFree(p, dt, now, tSec);
          break;
      }

      /* ── 绘制 ── */
      var inSphere = (phase === 'converge' || phase === 'sphere' || phase === 'pulse');
      // 立体光照：近大远小（depth）+ 面朝光源更亮更实（lum）
      var sizeK = 1, alphaK = 1;
      if (inSphere) {
        var tt = clamp01((p.depth - 0.70) / 1.02);
        sizeK = 0.55 + 0.95 * tt;
        alphaK = 0.28 + 0.72 * p.lum;
      }

      // 呼吸（成字后）
      var breath = 1;
      if (phase === 'hold' || phase === 'reform' || phase === 'form') {
        breath = 1 + CFG.breatheAmp * Math.sin(tSec * 2 * Math.PI / (CFG.breatheMs / 1000) + p.phase);
      }


      var freeMode = (phase === 'scatter' || phase === 'free');
      if (p.role === 'wisp' && !inSphere && phase !== 'explode') {
        // 微尘：绕字薄雾 / 自由漂尘 —— 本身就是小点，不用贴图雾团
        r = p.r;
        alpha = CFG.dustAlpha * p.aMul * breath * (freeMode ? 0.7 : 1);
      } else {
        // 球体阶段略微放大，让"星／砂／尘"三档在球里都看得见
        r = p.r * sizeK * breath;
        // 实心点配高 alpha 才「粒粒分明」；大档更实，尘更淡
        var baseA = p.role === 'wisp' ? 0.5 : (p.tier === 2 ? 1 : 0.92);
        alpha = baseA * alphaK * p.aMul;
      }

      // 文字避让：落在正文/标题矩形内的粒子淡出（读写障碍的解法）

      // ── 视口外剔除（2026-10-03 性能优化）──
      // 汇聚起点是一张半径 ~0.46·对角线 的圆盘、爆炸终点在视口外，
      // 这两段有 1/3 以上的粒子根本不在屏幕上；对它们调 drawImage 是纯浪费。
      // 注意：这是**跳过不可见的绘制**，不是降级渲染 —— 画面完全等价。
      if (p.x < -8 || p.x > W + 8 || p.y < -8 || p.y > H + 8) continue;

      // 绘制尺寸 = 半径 ×2.6（贴图实心核占 72% → 实际点径 ≈ 半径×1.9）。
      // 「粒粒分明」的物理前提是**点径 < 点间距**，所以大档半径上限压到 3.1px。
      alpha *= maskAt(p.x, p.y);          // 字形级遮罩：粒子与文字相融
      if (alpha < 0.02) continue;         // 已经看不见的，不必画

      var devSize = Math.round(r * 2 * dpr);
      // ⚠️ 原来是 `if (devSize < 2) continue;` —— 在 **DPR=1 的屏幕**上它会把
      //    半径 <0.75 的粒子**静默丢弃**（约占全部粒子的 1/4，且几乎全集中在
      //    「尘」档）→ 笔画整片变虚；而 DPR≥1.5 的机器上却完全正常。
      //    这正是涵尊「有概率缺笔画」在**环境间**的差异来源，也踩了项目
      //    「禁止静默降级 / 丢弃」的红线。改为**保底 1 设备像素**：
      //    图集已预渲染到 1px，最细的点就是一粒 1px 星尘，绝不再丢。
      if (devSize < 1) devSize = 1;
      if (devSize > MAXDEV) devSize = MAXDEV;
      var ddx = Math.round(p.x * dpr - devSize * 0.5);
      var ddy = Math.round(p.y * dpr - devSize * 0.5);
      ctx.globalAlpha = Math.min(1, alpha);
      ctx.drawImage(ATLAS[p.tone][devSize], ddx, ddy);
    }

    // 逃逸微粒（最上层，细如尘埃）
    for (i = 0; i < escapees.length; i++) {
      var e2 = escapees[i];
      if (!e2) continue;
      var lifeU = e2.life / e2.maxLife;
      var ea = 0.55 * Math.sin(Math.PI * clamp01(lifeU));   // 淡入淡出
      var es = Math.max(1, Math.round(e2.r * 2 * dpr));
      ea *= maskAt(e2.x, e2.y);
      ctx.globalAlpha = ea;
      ctx.drawImage(ATLAS[e2.tone][es],
        Math.round(e2.x * dpr - es * 0.5), Math.round(e2.y * dpr - es * 0.5));
    }

    ctx.globalAlpha = 1;
  }

  // 成字后的持留位置：文字粒子→字 + 呼吸；雾翳→绕字椭圆缓漂；金环→绕「·」转
  function holdTarget(p, tSec) {
    if (p.role === 'wisp') {
      p.fogAng += p.fogSpin * 0.016;
      return {
        x: ctrX + Math.cos(p.fogAng) * p.fogOrbitR,
        y: ctrY + Math.sin(p.fogAng) * p.fogOrbitY,
      };
    }
    if (p.role === 'ring') {
      var a = p.ringAng + tSec * 0.5;   // 金粒环缓转
      return { x: dotCx + Math.cos(a) * p.ringR, y: dotCy + Math.sin(a) * p.ringR * 0.9 };
    }
    return { x: p.tx, y: p.ty };
  }

  /* ═══ 主循环（相位自适应帧率 + 不可见暂停）═══ */
  var rafId = null, lastFrame = 0;
  function frame(now) {
    var slow = (phase === 'hold' || phase === 'free');
    if (slow && now - lastFrame < 1000 / CFG.fpsSlow) {
      rafId = requestAnimationFrame(frame);
      return;
    }
    lastFrame = now;
    render(now);
    rafId = requestAnimationFrame(frame);
  }
  function startLoop() {
    if (rafId === null) rafId = requestAnimationFrame(frame);
  }
  function stopLoop() {
    if (rafId !== null) { cancelAnimationFrame(rafId); rafId = null; }
  }
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) stopLoop();
    else {
      render._last = performance.now();
      if (canvasOpacity() > 0) startLoop();   // 已淡出的层不必再空转
    }
  });

  /* ═══ 滚动驱动：散场 / 重组 ═══ */
  function scrollOutLine() {
    // 滑过落位区约一半才散场（阈值过小会让"随便滑一下"就炸掉，反而像 bug）
    return stageDocTop + stageH * CFG.scrollOut;
  }
  function onScroll() {
    if (reduced) return;
    // 字形矩形随滚动位移 —— 限频重建（getClientRects 不宜每帧调）
    var nowMs = performance.now();
    if (nowMs - (onScroll._lastRects || 0) > 150) {
      onScroll._lastRects = nowMs;
      requestAnimationFrame(collectTextRects);
    }
    var sy = window.scrollY;
    var inNight = (phase === 'converge' || phase === 'sphere' || phase === 'pulse'
      || phase === 'explode' || phase === 'form' || phase === 'hold'
      // reform 也算：二次聚合到一半就往下滚，不接管就会在视口外把字拼完，
      // 回来时又是一片空场（要等一次新的 scroll 才唤醒）。
      || phase === 'reform');
    if (inNight && sy > scrollOutLine()) {
      startScatter(performance.now());
    } else if (phase === 'free' && sy < CFG.scrollBack) {
      // ⚠️ 不能加 everFormed 之类的门槛：字若在成形前就被划过，
      //    之后回到顶部也必须能重组 —— 否则粒子永远散着、字再也出不来
      //    （涵尊报「字体无法形成」的根因之一）。
      startReform(performance.now());
    }
  }
  window.addEventListener('scroll', onScroll, { passive: true });

  window.addEventListener('mousemove', function (e) {
    mouse.x = e.clientX; mouse.y = e.clientY;
  }, { passive: true });

  /* ═══ 位置重播 ═══
     ⚠️ resize 会重建粒子（layout → buildParticles），新粒子坐标全是 (0,0)；
     若不重播位置，所有粒子会挤在左上角（涵尊报「字出不来」的成因之一）。 */
  function seedFromEdges() {
    // ⚠️ 原来按「最近边」把粒子撒在视口四边 → 初期粒子场是**方的一块**
    //    （左一条、右一条、下一条，涵尊反馈"那一块方形地方，违和感太明显"）。
    //    改为撒在**以球心为圆心的圆形云层**上：粒子从四周环形收拢进来，
    //    初期就是一个圆，与球体/文字的圆形语言一致。
    updateRotTable(0);
    // 铺成**实心圆盘**（不是薄圆环）：半径用 sqrt 分布 → 面积均匀，
    // 初期看到的是一整片圆云，随后整体向心收拢。
    var maxR = Math.sqrt(W * W + H * H) * 0.5 * 0.92;
    for (var i = 0; i < particles.length; i++) {
      var p = particles[i];
      var sp = spherePos(p, 1, false, 0);
      var ang = Math.atan2(sp.y - ctrY, sp.x - ctrX) + rnd(-0.65, 0.65);
      var rad = maxR * (0.18 + 0.82 * Math.sqrt(Math.random()));
      p.x = ctrX + Math.cos(ang) * rad;
      p.y = ctrY + Math.sin(ang) * rad;
      p.fromX = p.x; p.fromY = p.y;
    }
  }

  function reseed() {
    var i, p;
    if (phase === 'converge' || phase === 'sphere' || phase === 'pulse') {
      seedFromEdges();
      return;
    }
    for (i = 0; i < particles.length; i++) {
      p = particles[i];
      p.x = rnd(0, W); p.y = rnd(0, H);
      p.vx = rnd(-8, 8); p.vy = rnd(-8, 8);
      p.ex = rnd(W * 0.03, W * 0.97); p.ey = rnd(H * 0.03, H * 0.97);
      p.fromX = p.x; p.fromY = p.y;
      p.cap = false;
    }
  }

  var resizeTimer = null;
  window.addEventListener('resize', function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      var keepPhase = phase, keepT0 = phaseT0;
      layout();
      phase = keepPhase; phaseT0 = keepT0;
      reseed();
    }, 220);
  });

  /* ═══ 启动（先显式加载字体再采样 —— v2 的教训）═══ */
  function start() {
    vary();          // 每次加载重掷风格参数（必须在 layout 之前）
    layout();
    if (reduced) {
      // 静态终态：夜空上直接画出粒子字 + 雾化，不播动画
      phase = 'hold';
      phaseT0 = performance.now();
      render(performance.now());
      return;
    }
    // 出生点：页面四边之外（按目标方位选最近边，宽高归一化）
    seedFromEdges();
    setPhase('converge', performance.now());
    startLoop();
  }

  var fontStr = '400 96px "Instrument Serif"';
  var fontStr2 = '400 96px "Noto Serif SC"';
  var fontReady = (document.fonts && document.fonts.load)
    ? Promise.all([
        document.fonts.load(fontStr),
        document.fonts.load(fontStr2),
      ]).then(function () { return document.fonts.ready; })
    : Promise.resolve();
  // 字体加载最多等 2.5s —— 超时也启动（fallback 字形胜过白屏）
  Promise.race([
    fontReady,
    new Promise(function (res) { setTimeout(res, 2500); }),
  ]).then(start).catch(start);

  /* ═══ 常驻诊断口（只读）═══
     涵尊多轮反馈「现象与我实测不符」—— 多半是他页面挂着旧版 JS 或
     环境差异。有了这个口，排查时让他在控制台敲 __heroDebug 即可，
     不用互相猜。 */
  window.__heroDebug = {
    version: "v4.6",
    get phase() { return phase; },
    get particles() { return particles.length; },
    get escapees() { return escapees.length; },
    get scrollY() { return window.scrollY; },
    get outLine() { return scrollOutLine(); },
    get stageDocTop() { return stageDocTop; },
    get reduced() { return reduced; },
    get canvasOpacity() { return canvasOpacity(); },
    // 分档统计（排查"字看不见"用）：各 role/tier 的数量与粒径范围
    get stats() {
      var byRole = {}, byTier = {}, tminX = 1e9, tmaxX = -1e9, tminY = 1e9, tmaxY = -1e9;
      var alphaZero = 0, i, q;
      for (i = 0; i < particles.length; i++) {
        q = particles[i];
        byRole[q.role] = (byRole[q.role] || 0) + 1;
        byTier['t' + q.tier] = (byTier['t' + q.tier] || 0) + 1;
        if (q.role === 'text') {
          if (q.x < tminX) tminX = q.x; if (q.x > tmaxX) tmaxX = q.x;
          if (q.y < tminY) tminY = q.y; if (q.y > tmaxY) tmaxY = q.y;
        }
      }
      return {
        byRole: byRole, byTier: byTier,
        textBox: [Math.round(tminX), Math.round(tminY), Math.round(tmaxX), Math.round(tmaxY)],
        textR: [Math.round(particles.filter(function (z) { return z.role === 'text'; })
          .reduce(function (m, z) { return Math.min(m, z.r); }, 99) * 100) / 100,
          Math.round(particles.filter(function (z) { return z.role === 'text'; })
          .reduce(function (m, z) { return Math.max(m, z.r); }, 0) * 100) / 100],
      };
    },
    // 粒子铺展度：返回包围盒与「落在视口内」的比例 —— 用于验收「爆炸铺满全屏」
    get spread() {
      var minX = 1e9, maxX = -1e9, minY = 1e9, maxY = -1e9, inView = 0;
      for (var i = 0; i < particles.length; i++) {
        var q = particles[i];
        if (q.x < minX) minX = q.x;
        if (q.x > maxX) maxX = q.x;
        if (q.y < minY) minY = q.y;
        if (q.y > maxY) maxY = q.y;
        if (q.x >= 0 && q.x <= W && q.y >= 0 && q.y <= H) inView++;
      }
      return {
        w: Math.round(maxX - minX), h: Math.round(maxY - minY),
        x0: Math.round(minX), y0: Math.round(minY),
        vw: W, vh: H,
        inViewPct: Math.round(inView / particles.length * 100),
      };
    },
  };
})();
