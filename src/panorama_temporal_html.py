# -*- coding: utf-8 -*-
"""多幕全景图 HTML：单文件、零外链、原生 JS。

为什么不用 D3
------------
开发手册的模板 `<script src="https://cdn.jsdelivr.net/npm/d3@7.9.0">`，
但本仓 tests/test_panorama.py 断言 `https://` 出现次数必须等于 SVG 命名空间
那一处——引 CDN 就红。断网、内网、以后 CDN 挂掉也都还是死的。
所以三种布局（聚落 / 泳道 / 圆环）自己算，力气花在「坐标一次算死」上。

坐标锚定
--------
按 `模式 + 是否只看核心圈` 缓存一套坐标，切幕、开「仅本幕在场」都不重算。
人物原地变色或变空心环，不跨屏乱跳——这是手册第 1 节的硬要求，也是
力导向图最容易翻车的地方。
"""

TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ · 人物全景与主角晋升图</title>
<style>
  /* 令牌与 前端展示/assets/tokens.css 同源；这里只能内联，页面必须零外链 */
  __FONT_FACES__
  :root {
    color-scheme: dark;
    --bg-page: #080b12;
    --bg-deep: #060910;
    --halo: #080b12;
    --pill-bg: #0d111b;
    --surface-bright: rgba(255, 255, 255, 0.07);
    --surface-dim: rgba(255, 255, 255, 0.05);
    --surface-3: rgba(255, 255, 255, 0.13);
    --on-surface: rgba(255, 255, 255, 0.93);
    --on-surface-variant: rgba(255, 255, 255, 0.60);
    --stroke-default: rgba(255, 255, 255, 0.12);
    --outline: rgba(255, 255, 255, 0.45);
    --accent-container: rgba(212, 180, 131, 0.16);
    --gold: #d4b483;
    --gold-light: #f3dfc1;
    --blue: #5E9EFF;
    --amber: #fbbf24;
    --purple: #a78bfa;
    --border-gold: rgba(212, 180, 131, 0.18);
    --border-gold-strong: rgba(212, 180, 131, 0.55);
    --shadow-card: 0 14px 34px -10px rgba(0, 0, 0, 0.78), inset 0 1px 0 rgba(255, 255, 255, 0.18);
    --error: #f87171;
    --rel-clan: #f3dfc1;
    --rel-ally: #5E9EFF;
    --rel-love: #f472b6;
    --rel-rival: #f87171;
    --palette-0: #d4b483; --palette-1: #5E9EFF; --palette-2: #f472b6;
    --palette-3: #4fd1c5; --palette-4: #a78bfa; --palette-5: #fbbf24;
    --palette-6: #94a3b8; --palette-7: #f87171;
    --font-serif: "Noto Serif CJK SC", "Source Han Serif SC", "Songti SC", "STSong", "SimSun", serif;
    --font-sans: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans SC", system-ui, sans-serif;
    --font-mono: "Cascadia Mono", Consolas, "SF Mono", Menlo, monospace;
  }
  *, *::before, *::after { box-sizing: border-box; }
  body {
    margin: 0; padding: 24px 20px 32px;
    background:
      radial-gradient(1100px 520px at 50% -12%, rgba(212, 180, 131, 0.10), transparent 62%),
      var(--bg-page);
    color: var(--on-surface);
    font-family: var(--font-sans); font-size: 15px; line-height: 1.6;
    -webkit-font-smoothing: antialiased; min-height: 100vh;
  }
  .app-shell { max-width: 1440px; margin: 0 auto; display: flex; flex-direction: column; gap: 12px; }
  .header-row { display: flex; flex-wrap: wrap; align-items: flex-end; justify-content: space-between; gap: 8px; }
  .overline {
    font-size: 10px; letter-spacing: 0.2em; text-transform: uppercase;
    color: var(--gold); margin-bottom: 6px;
  }
  .book-title { font-family: var(--font-serif); font-size: 26px; font-weight: 700; letter-spacing: 0.08em; margin: 0; }
  .book-sub { font-size: 12px; color: var(--on-surface-variant); }
  .toolbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; }
  .seg-group { display: inline-flex; background: var(--surface-dim); padding: 3px; border-radius: 999px; gap: 2px; flex-wrap: wrap; border: 1px solid var(--stroke-default); }
  .seg-btn {
    border: none; background: transparent; color: var(--on-surface-variant);
    padding: 6px 13px; border-radius: 999px; font-size: 12px; cursor: pointer;
    white-space: nowrap; transition: background .15s, color .15s;
  }
  .seg-btn:hover { color: var(--on-surface); }
  .seg-btn.is-active { background: var(--surface-3); color: var(--on-surface); font-weight: 500; }
  .right-tools { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .chip-btn {
    border: 1px solid var(--stroke-default); background: var(--surface-bright);
    color: rgba(255, 255, 255, 0.85); padding: 5px 12px; border-radius: 999px;
    font-size: 12px; cursor: pointer; white-space: nowrap; transition: background .15s, border-color .15s;
  }
  .chip-btn:hover { background: var(--surface-3); }
  .chip-btn.is-active { background: var(--accent-container); border-color: var(--border-gold-strong); color: var(--gold-light); font-weight: 500; }
  .chip-btn:disabled { opacity: .4; cursor: not-allowed; }
  .search-input {
    border: 1px solid var(--stroke-default); background: var(--surface-bright);
    color: var(--on-surface); padding: 5px 12px; border-radius: 999px;
    font-size: 12px; width: 152px; outline: none;
  }
  .search-input::placeholder { color: rgba(255, 255, 255, 0.38); }
  .search-wrap { position: relative; display: inline-block; }
  .search-menu {
    position: absolute; top: calc(100% + 6px); left: 0; min-width: 250px;
    max-height: 264px; overflow: auto; padding: 4px; z-index: 40;
    background: var(--pill-bg); border: 1px solid var(--border-gold);
    border-radius: 12px; box-shadow: var(--shadow-card);
  }
  .search-menu[hidden] { display: none; }
  .search-item {
    display: flex; justify-content: space-between; align-items: baseline; gap: 12px;
    padding: 7px 10px; border-radius: 8px; font-size: 13px; cursor: pointer;
  }
  .search-item.is-active, .search-item:hover { background: var(--surface-3); }
  .search-item small { color: var(--on-surface-variant); font-size: 11.5px; }
  .legend-bar {
    display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px 16px;
    font-size: 12px; color: var(--on-surface-variant); padding: 0 4px;
  }
  .leg-group { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }
  .leg-group > span[data-kind], #faction-legend > span { cursor: pointer; }
  .leg-group > span.is-off { opacity: .35; text-decoration: line-through; }
  .swatch-dot { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 5px; vertical-align: middle; }
  .swatch-ring { display: inline-block; width: 10px; height: 10px; border-radius: 50%; border: 1.8px solid var(--outline); margin-right: 5px; vertical-align: middle; }
  .swatch-ring.is-dashed { border-style: dashed; }
  .swatch-line { display: inline-block; width: 16px; height: 2.2px; margin-right: 5px; vertical-align: middle; }
  .work-area { display: flex; align-items: flex-start; gap: 12px; }
  .stage-col { flex: 1 1 auto; min-width: 0; width: 100%; display: flex; flex-direction: column; }
  .stage-card {
    background: var(--surface-bright); border: 1px solid var(--border-gold);
    border-radius: 14px; padding: 10px; box-shadow: var(--shadow-card);
  }
  .stage-svg { display: block; width: 100%; height: auto; user-select: none; cursor: grab; }
  .isolated-strip { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 10px; padding: 9px 12px; background: var(--surface-bright); border: 1px solid var(--border-gold); border-radius: 12px; font-size: 12px; }
  .isolated-strip[hidden] { display: none; }
  .isolated-title { color: var(--on-surface-variant); }
  .isolated-chip { border: 1px solid var(--stroke-default); background: transparent; color: var(--on-surface); padding: 3px 10px; border-radius: 999px; font-size: 12px; cursor: pointer; }
  .isolated-chip:hover { background: var(--surface-3); }
  .detail-card {
    flex: 0 0 320px; position: sticky; top: 12px; max-height: calc(100vh - 24px); overflow: auto;
    background: var(--surface-bright); border: 1px solid var(--border-gold); border-radius: 14px;
    padding: 16px 18px; display: flex; flex-direction: column; gap: 8px; min-height: 120px;
    box-shadow: var(--shadow-card);
  }
  @media (max-width: 1180px) {
    .work-area { flex-direction: column; }
    .detail-card { flex: 1 1 auto; width: 100%; position: static; max-height: none; }
  }
  .detail-top { display: flex; flex-direction: column; align-items: flex-start; gap: 4px; }
  .detail-name { font-family: var(--font-serif); font-size: 17px; font-weight: 700; letter-spacing: 0.04em; color: var(--gold-light); }
  .detail-meta { font-size: 12px; color: var(--on-surface-variant); }
  .detail-bio { font-size: 13px; color: rgba(255, 255, 255, 0.88); line-height: 1.7; }
  .detail-evidence { display: none; margin-top: 4px; padding-left: 9px; border-left: 2px solid var(--gold); font-size: 12px; line-height: 1.65; color: var(--on-surface-variant); }
  .rel-tags { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 4px; }
  .rel-pill { font-size: 12px; padding: 3px 10px; border-radius: 999px; background: rgba(255, 255, 255, 0.08); border: 1px solid var(--stroke-default); color: var(--on-surface); white-space: nowrap; }
  .rel-pill.is-flipped { background: var(--accent-container); border-color: var(--border-gold-strong); color: var(--gold-light); font-weight: 500; }
  .notice {
    margin: 0; padding: 8px 12px; border-left: 2px solid var(--gold);
    background: rgba(212, 180, 131, 0.08); border-radius: 8px;
    font-size: 12px; color: var(--gold-light);
  }
  .empty { padding: 28px; text-align: center; color: var(--on-surface-variant); font-size: 13px; }
</style>
</head>
<body>
<div class="app-shell">
  <div class="header-row">
    <div>
      <div class="overline">CHARACTER CODEX · 人物全景图谱</div>
      <h1 class="book-title" id="ui-book-title">人物关系与主角晋升全景图</h1>
    </div>
    <span class="book-sub" id="ui-summary">群像关系网 + 主角晋升线 · 切幕不重排坐标</span>
  </div>

  <div class="toolbar">
    <div class="seg-group" id="stage-tabs" role="group" aria-label="剧情阶段切换"></div>
    <div class="right-tools">
      <div class="seg-group" role="group" aria-label="视图模式切换">
        <button type="button" class="seg-btn is-active" data-mode="cluster">阵营聚落</button>
        <button type="button" class="seg-btn" data-mode="tier">层级泳道</button>
        <button type="button" class="seg-btn" data-mode="radial">圆环弦图</button>
        <button type="button" class="seg-btn" data-mode="journey" id="btn-mode-journey">主角晋升路</button>
      </div>
      <span id="graph-tools" style="display:inline-flex;flex-wrap:wrap;gap:8px;align-items:center">
        <button type="button" id="btn-core" class="chip-btn">仅看核心圈</button>
        <button type="button" id="btn-active-only" class="chip-btn" title="适合无限流或快穿：只画本幕还在场的人">仅本幕在场</button>
        <button type="button" id="btn-labels" class="chip-btn is-active" title="切换：关键标签 / 全部标签 / 关闭">标签：关键</button>
        <span class="search-wrap">
          <input type="search" id="in-search" class="search-input" placeholder="搜全名/短名/外号..." autocomplete="off">
          <div class="search-menu" id="search-menu" hidden></div>
        </span>
        <button type="button" id="btn-reset" class="chip-btn" style="display:none">返回全览</button>
      </span>
      <span id="journey-tools" style="display:none;gap:8px;align-items:center">
        <button type="button" id="btn-j-prev" class="chip-btn">上一站</button>
        <button type="button" id="btn-j-next" class="chip-btn">下一站</button>
      </span>
    </div>
  </div>

  <div class="legend-bar" id="bar-graph-legend">
    <div class="leg-group" id="faction-legend"></div>
    <div class="leg-group">
      <span><span class="swatch-dot" style="background:var(--gold)"></span>实心＝在场</span>
      <span><span class="swatch-ring"></span>空心＝已退场</span>
      <span><span class="swatch-ring is-dashed"></span>虚线空心＝未登场</span>
      <span data-kind="clan"><span class="swatch-line" style="background:var(--rel-clan)"></span>亲缘宗族</span>
      <span data-kind="ally"><span class="swatch-line" style="background:var(--rel-ally)"></span>同盟师友</span>
      <span data-kind="love"><span class="swatch-line" style="background:var(--rel-love)"></span>婚恋</span>
      <span data-kind="rival"><span class="swatch-line" style="background:var(--rel-rival)"></span>敌对反目</span>
      <span style="opacity:.7">点图例可筛选</span>
      <span style="opacity:.7">滚轮缩放 · 拖拽平移 · 双击复位</span>
    </div>
  </div>

  <div class="legend-bar" id="bar-journey-legend" style="display:none">
    <div class="leg-group">
      <span><span class="swatch-dot" style="background:var(--palette-0)"></span>纵轴＝主角职级/地位/境界，凹陷处就是贬职、背锅或蛰伏低谷</span>
      <span>点站点切站 · 点两侧人物卡片跳回关系网看他的全书关系</span>
    </div>
  </div>

  <div class="work-area">
    <div class="stage-col">
      <div class="stage-card">
        <svg id="graph-svg" class="stage-svg" viewBox="0 0 1200 720" aria-label="人物关系全景图画布"></svg>
      </div>
      <div class="isolated-strip" id="isolated-strip" hidden>
        <span class="isolated-title">未连线人物（本幕没有可显示的关系）：</span>
        <span class="isolated-list" id="isolated-list"></span>
      </div>
    </div>
    <aside class="detail-card" aria-live="polite">
      <div class="detail-top">
        <span class="detail-name" id="det-name">全览模式</span>
        <span class="detail-meta" id="det-meta"></span>
      </div>
      <div class="detail-bio" id="det-bio"></div>
      <div class="detail-evidence" id="det-evidence"></div>
      <div class="rel-tags" id="det-rels"></div>
    </aside>
  </div>
</div>

<script id="panorama-data" type="application/json">__DATA__</script>
<script>
(function () {
  "use strict";
  var NS = "http://www.w3.org/2000/svg";
  var W = 1200, H = 720;
  var view = { x: 0, y: 0, w: W, h: H };

  function cssVar(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name);
    return (v && v.trim()) || fallback;
  }

  var DATA;
  try {
    DATA = JSON.parse(document.getElementById("panorama-data").textContent);
  } catch (e) {
    document.getElementById("graph-svg").outerHTML =
      '<div class="empty">这份 HTML 没有注入数据。用 python src/panorama_temporal.py --demo 生成一个示例，或对一本书跑完整流程。</div>';
    return;
  }

  var STAGES = (DATA.stage_names || []).length ? DATA.stage_names : ["前期", "中期", "后期"];
  var TIERS = (DATA.tier_names || []).length >= 3 ? DATA.tier_names
    : ["前辈与上位势力层", "中坚掌权与次核心层", "核心主角与同辈交锋层"];
  var NODES = DATA.nodes || [];
  var LINKS = DATA.links || [];
  var JOURNEY = DATA.protagonist_journey || [];
  var PROTAGONIST = DATA.protagonist_name || (NODES[0] ? NODES[0].short_name : "主角");
  var protagonistIds = {};
  NODES.forEach(function (n) {
    var hay = [n.id, n.short_name || ""].concat(n.aliases || []);
    if (hay.indexOf(PROTAGONIST) >= 0) protagonistIds[n.id] = 1;
  });

  document.getElementById("ui-book-title").textContent = (DATA.book_title || "人物") + " · 人物关系与主角晋升全景图";
  document.title = (DATA.book_title || "人物") + " · 人物全景与主角晋升图";

  var factions = [];
  NODES.forEach(function (n) {
    var f = n.faction || "其他";
    if (factions.indexOf(f) < 0) factions.push(f);
  });
  var fIdx = {};
  factions.forEach(function (f, i) { fIdx[f] = i; });
  function fColor(f) { return cssVar("--palette-" + (fIdx[f || "其他"] % 8), "#d4b483"); }
  function kindColor(k) {
    if (k === "love") return cssVar("--rel-love", "#f472b6");
    if (k === "rival") return cssVar("--rel-rival", "#f87171");
    if (k === "ally") return cssVar("--rel-ally", "#5E9EFF");
    return cssVar("--rel-clan", "#f3dfc1");
  }
  function nodeRadius(w) { return Math.round(7 + Math.log((w || 5) + 1) * 6); }

  // 关系文字：模型偶尔把幕名写进 label，这种当成噪声，退回关系类型
  function labelText(link) {
    var s = (link && link.label ? link.label : "").trim();
    if (s && STAGES.indexOf(s) < 0) return s;
    return { clan: "亲缘", ally: "同盟", love: "婚恋", rival: "敌对" }[link.kind] || "";
  }

  // 全书总览取每条关系最后一次有效阶段；单幕只取该幕
  function phaseAt(link) {
    if (currentStage >= 0) return (link.phases || [])[currentStage] || null;
    var arr = link.phases || [], ph = null;
    for (var i = 0; i < arr.length; i++) {
      if (arr[i] && arr[i].kind && arr[i].kind !== "none") ph = arr[i];
    }
    return ph;
  }
  function mk(tag, attrs) {
    var e = document.createElementNS(NS, tag);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    return e;
  }

  var byGlobalId = {};
  NODES.forEach(function (n) { byGlobalId[n.id] = n; });

  var leg = document.getElementById("faction-legend");
  factions.forEach(function (f) {
    var item = document.createElement("span");
    var dot = document.createElement("span");
    dot.className = "swatch-dot";
    dot.style.background = "var(--palette-" + (fIdx[f] % 8) + ")";
    item.appendChild(dot);
    item.appendChild(document.createTextNode(f));
    item.title = "点击隐藏/显示「" + f + "」";
    item.addEventListener("click", function () {
      hiddenFactions[f] = !hiddenFactions[f];
      item.classList.toggle("is-off", !!hiddenFactions[f]);
      render();
    });
    leg.appendChild(item);
  });

  // ---------- 坐标：一次算死，按 模式+子集 缓存 ----------
  var posCache = {};

  function anchorsMap() {
    var out = {}, nf = factions.length, cx = W / 2, cy = H / 2;
    factions.forEach(function (f, i) {
      if (nf === 1) out[f] = { x: cx, y: cy };
      else if (nf === 2) out[f] = { x: cx + (i ? 1 : -1) * W * 0.22, y: cy };
      else {
        var th = (i / nf) * Math.PI * 2 - Math.PI / 2;
        out[f] = { x: cx + Math.cos(th) * W * 0.31, y: cy + Math.sin(th) * H * 0.24 };
      }
    });
    return out;
  }

  function fitToBox(arr, padX, padY) {
    if (!arr.length) return;
    var xs = [], ys = [];
    arr.forEach(function (p) { xs.push(p.x); ys.push(p.y); });
    var x0 = Math.min.apply(null, xs), x1 = Math.max.apply(null, xs);
    var y0 = Math.min.apply(null, ys), y1 = Math.max.apply(null, ys);
    var bw = Math.max(x1 - x0, 1), bh = Math.max(y1 - y0, 1);
    var s = Math.min((W - padX * 2) / bw, (H - padY * 2) / bh);
    // 人越多越允许铺满画布；人少时别放大到失真
    s = Math.min(s, Math.min(2.6, 1.2 + arr.length * 0.06));
    var ox = (W - bw * s) / 2, oy = (H - bh * s) / 2;
    arr.forEach(function (p) {
      p.x = (p.x - x0) * s + ox;
      p.y = (p.y - y0) * s + oy;
    });
  }

  // 先按阵营摆成小团，再只做「防重叠 + 远边收拢」的松弛。
  // 不用全局斥力：8 个人时斥力会把节点全推到画布边上，团也散了。
  function layoutCluster(arr, links) {
    var cx = W / 2, cy = H / 2, anchors = anchorsMap();
    var groups = {};
    arr.forEach(function (p) {
      var f = p.faction || "其他";
      (groups[f] = groups[f] || []).push(p);
    });
    Object.keys(groups).forEach(function (f) {
      var list = groups[f].slice().sort(function (a, b) { return b.weight - a.weight; });
      var a = anchors[f] || { x: cx, y: cy };
      list.forEach(function (p, i) {
        var ring = i === 0 ? 0 : 52 + 20 * Math.sqrt(i);
        var ang = i * 2.399963229728653;
        p.x = a.x + Math.cos(ang) * ring;
        p.y = a.y + Math.sin(ang) * ring;
      });
    });

    var idx = {};
    arr.forEach(function (p, i) { idx[p.id] = i; });
    var edges = [];
    links.forEach(function (e) {
      var a = idx[e.source], b = idx[e.target];
      if (a !== undefined && b !== undefined && a !== b) edges.push([a, b]);
    });

    for (var it = 0; it < 160; it++) {
      for (var i = 0; i < arr.length; i++) {
        for (var j = i + 1; j < arr.length; j++) {
          var ax = arr[i].x - arr[j].x, ay = arr[i].y - arr[j].y;
          var d = Math.hypot(ax, ay) || 0.01;
          var min = arr[i].r + arr[j].r + 44;
          if (d < min) {
            var push = (min - d) * 0.5;
            ax /= d; ay /= d;
            arr[i].x += ax * push; arr[i].y += ay * push;
            arr[j].x -= ax * push; arr[j].y -= ay * push;
          }
        }
      }
      edges.forEach(function (e) {
        var a = arr[e[0]], b = arr[e[1]];
        var ax = b.x - a.x, ay = b.y - a.y;
        var d = Math.hypot(ax, ay) || 0.01;
        if (d > 150) {
          var pull = (d - 150) * 0.02;
          a.x += (ax / d) * pull; a.y += (ay / d) * pull;
          b.x -= (ax / d) * pull; b.y -= (ay / d) * pull;
        }
      });
      arr.forEach(function (p) {
        var an = anchors[p.faction] || { x: cx, y: cy };
        p.x += (an.x - p.x) * 0.02;
        p.y += (an.y - p.y) * 0.02;
      });
    }
    fitToBox(arr, 80, 64);
  }

  function layoutTier(arr) {
    var ys = [110, 355, 600];
    for (var t = 0; t < 3; t++) {
      var row = arr.filter(function (p) { return p.tier === t; })
        .sort(function (a, b) {
          return (fIdx[a.faction] - fIdx[b.faction]) || (b.weight - a.weight);
        });
      var pad = 86, span = W - pad * 2;
      row.forEach(function (p, i) {
        p.x = row.length === 1 ? W / 2 : pad + (i / (row.length - 1)) * span;
        p.y = ys[t] + ((row.length > 9 && i % 2) ? 20 : 0);
      });
    }
  }

  function layoutRadial(arr) {
    var cx = W / 2, cy = H / 2, R = Math.min(W, H) * 0.37;
    var sorted = arr.slice().sort(function (a, b) {
      return (fIdx[a.faction] - fIdx[b.faction]) || (b.weight - a.weight);
    });
    sorted.forEach(function (p, i) {
      var ang = (i / sorted.length) * Math.PI * 2 - Math.PI / 2;
      p.x = cx + Math.cos(ang) * R;
      p.y = cy + Math.sin(ang) * R;
      p.angle = ang;
    });
  }

  function getPositions(mode, subsetKey, nodes, links) {
    var ck = mode + "|" + subsetKey;
    if (posCache[ck]) return posCache[ck];
    var arr = nodes.map(function (n) {
      return {
        id: n.id, faction: n.faction || "其他", tier: n.tier,
        weight: n.weight, r: nodeRadius(n.weight), x: 0, y: 0, angle: 0
      };
    });
    if (mode === "radial") layoutRadial(arr);
    else if (mode === "tier") layoutTier(arr);
    else layoutCluster(arr, links);
    var map = {};
    arr.forEach(function (p) { map[p.id] = p; });
    posCache[ck] = map;
    return map;
  }

  // ---------- 状态 ----------
  var currentStage = -1;   // -1 = 全书总览：所有幕出现过的关系并集
  // 支持 #tier / #radial 直接打开某一视图，发给同事时用得上
  var hashMode = (location.hash || "").replace("#", "");
  var currentMode = ["cluster", "tier", "radial", "journey"].indexOf(hashMode) >= 0
    ? hashMode : "cluster";
  var currentJourneyIdx = Math.max(0, JOURNEY.length - 1);
  var coreOnly = NODES.length > 26;
  var activeOnly = STAGES.length >= 4 && NODES.length > 20;
  var selectedId = null;
  var labelMode = "key";   // key=只标关键关系；all=全部；off=关闭
  var LABEL_MODES = ["key", "all", "off"];
  var LABEL_TEXT = { key: "标签：关键", all: "标签：全部", off: "标签：关闭" };
  var hiddenFactions = {};
  var hiddenKinds = {};

  var sortedWeights = NODES.slice().sort(function (a, b) { return b.weight - a.weight; });
  var coreSet = {};
  sortedWeights.slice(0, Math.min(16, NODES.length)).forEach(function (n) { coreSet[n.id] = 1; });

  var stageTabs = document.getElementById("stage-tabs");
  function addStageTab(label, idx) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "seg-btn" + (idx === currentStage ? " is-active" : "");
    btn.dataset.idx = String(idx);
    btn.textContent = label;
    btn.addEventListener("click", function () {
      if (idx < 0 && currentMode === "journey") {
        currentMode = "cluster";
        document.querySelectorAll("[data-mode]").forEach(function (b) {
          b.classList.toggle("is-active", b.dataset.mode === "cluster");
        });
      }
      currentStage = idx;
      if (currentMode === "journey" && JOURNEY.length) {
        for (var j = 0; j < JOURNEY.length; j++) {
          if (JOURNEY[j].stage_idx === idx) { currentJourneyIdx = j; break; }
        }
      }
      syncStageTabs();
      render();
    });
    stageTabs.appendChild(btn);
  }
  addStageTab("全书", -1);
  STAGES.forEach(function (name, idx) { addStageTab(name, idx); });

  var btnCore = document.getElementById("btn-core");
  var btnActive = document.getElementById("btn-active-only");
  var btnLabels = document.getElementById("btn-labels");
  var btnReset = document.getElementById("btn-reset");
  var searchIn = document.getElementById("in-search");
  var graphTools = document.getElementById("graph-tools");
  var journeyTools = document.getElementById("journey-tools");
  var barGraphLegend = document.getElementById("bar-graph-legend");
  var barJourneyLegend = document.getElementById("bar-journey-legend");
  var btnJPrev = document.getElementById("btn-j-prev");
  var btnJNext = document.getElementById("btn-j-next");
  var btnJMode = document.getElementById("btn-mode-journey");
  if (!JOURNEY.length) btnJMode.style.display = "none";
  var svg = document.getElementById("graph-svg");
  applyView();
  var detName = document.getElementById("det-name");
  var detMeta = document.getElementById("det-meta");
  var detBio = document.getElementById("det-bio");
  var detEvidence = document.getElementById("det-evidence");
  var detRels = document.getElementById("det-rels");
  var searchMenu = document.getElementById("search-menu");
  var isolatedStrip = document.getElementById("isolated-strip");
  var isolatedList = document.getElementById("isolated-list");

  // ---------- 缩放 / 平移 ----------
  function applyView() {
    svg.setAttribute("viewBox", view.x + " " + view.y + " " + view.w + " " + view.h);
  }
  // 字号按缩放反算，放大画布时文字在屏幕上保持原大小
  function zoomScale() { return view.w / W; }
  function resetView() {
    view.x = 0; view.y = 0; view.w = W; view.h = H;
    applyView();
  }
  function clampView() {
    view.x = Math.max(0, Math.min(W - view.w, view.x));
    view.y = Math.max(0, Math.min(H - view.h, view.y));
  }
  function svgPoint(ev) {
    var pt = svg.createSVGPoint();
    pt.x = ev.clientX; pt.y = ev.clientY;
    var m = svg.getScreenCTM();
    return m ? pt.matrixTransform(m.inverse()) : { x: ev.clientX, y: ev.clientY };
  }
  var panStart = null, panMoved = false;
  svg.addEventListener("wheel", function (ev) {
    ev.preventDefault();
    var p = svgPoint(ev);
    var factor = ev.deltaY < 0 ? 1.15 : 1 / 1.15;
    var nw = Math.max(260, Math.min(W, view.w / factor));
    var k = nw / view.w;
    view.x = p.x - (p.x - view.x) * k;
    view.y = p.y - (p.y - view.y) * k;
    view.w = nw;
    view.h = nw * H / W;
    clampView();
    applyView();
    clearTimeout(zoomTimer);
    zoomTimer = setTimeout(function () { render(); }, 140);
  }, { passive: false });
  var zoomTimer = null;
  svg.addEventListener("mousedown", function (ev) {
    if (ev.button !== 0) return;
    panStart = { x: ev.clientX, y: ev.clientY, vx: view.x, vy: view.y };
    panMoved = false;
  });
  window.addEventListener("mousemove", function (ev) {
    if (!panStart) return;
    var dx = ev.clientX - panStart.x, dy = ev.clientY - panStart.y;
    if (!panMoved && Math.hypot(dx, dy) < 3) return;
    var rect = svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    panMoved = true;
    view.x = panStart.vx - dx * (view.w / rect.width);
    view.y = panStart.vy - dy * (view.h / rect.height);
    clampView();
    applyView();
    svg.style.cursor = "grabbing";
  });
  window.addEventListener("mouseup", function () {
    panStart = null;
    svg.style.cursor = "grab";
  });
  svg.addEventListener("dblclick", resetView);
  btnCore.classList.toggle("is-active", coreOnly);
  btnActive.classList.toggle("is-active", activeOnly);
  btnLabels.classList.toggle("is-active", labelMode !== "off");
  btnLabels.textContent = LABEL_TEXT[labelMode];
  Array.prototype.forEach.call(document.querySelectorAll("[data-kind]"), function (el) {
    el.title = "点击只看/取消「" + el.textContent.trim() + "」";
    el.addEventListener("click", function () {
      hiddenKinds[el.dataset.kind] = !hiddenKinds[el.dataset.kind];
      el.classList.toggle("is-off", !!hiddenKinds[el.dataset.kind]);
      render();
    });
  });

  // ---------- 画 ----------
  function syncStageTabs() {
    Array.prototype.forEach.call(stageTabs.children, function (b) {
      b.classList.toggle("is-active", Number(b.dataset.idx) === currentStage);
    });
  }

  // 「赵总监（部门总）」→ 先去掉括号里的身份，再按全名/短名/别名反查节点
  function findNodeByActor(name) {
    var base = String(name || "").replace(/[（(].*?[）)]/g, "").trim();
    if (!base) return null;
    for (var i = 0; i < NODES.length; i++) {
      var n = NODES[i];
      var hay = [n.id, n.short_name || ""].concat(n.aliases || []);
      for (var j = 0; j < hay.length; j++) {
        var h = hay[j] || "";
        if (h && (h === base || h.indexOf(base) >= 0 || base.indexOf(h) >= 0)) return n;
      }
    }
    return null;
  }

  function jumpToNode(n) {
    currentMode = "cluster";
    document.querySelectorAll("[data-mode]").forEach(function (b) {
      b.classList.toggle("is-active", b.dataset.mode === "cluster");
    });
    coreOnly = false;
    btnCore.classList.remove("is-active");
    activeOnly = false;
    btnActive.classList.remove("is-active");
    selectedId = n.id;
    render();
  }

  function renderJourney() {
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    isolatedStrip.hidden = true;
    if (!JOURNEY.length) {
      var em = mk("text", { x: W / 2, y: H / 2, "text-anchor": "middle",
                            "font-size": "14px",
                            fill: cssVar("--on-surface-variant", "#5f6368") });
      em.textContent = "这份数据没有主角晋升路（模型没给出 protagonist_journey）";
      svg.appendChild(em);
      return;
    }

    var step = JOURNEY[currentJourneyIdx];
    if (typeof step.stage_idx === "number" && step.stage_idx >= 0
        && step.stage_idx < STAGES.length) {
      currentStage = step.stage_idx;
      syncStageTabs();
    }
    btnJPrev.disabled = currentJourneyIdx === 0;
    btnJNext.disabled = currentJourneyIdx === JOURNEY.length - 1;

    var cPrimary = cssVar("--palette-0", "#d4b483");
    var cAlly = cssVar("--rel-ally", "#5E9EFF");
    var cRival = cssVar("--rel-rival", "#f87171");
    var cText = cssVar("--on-surface", "#ffffff");
    var cMuted = cssVar("--on-surface-variant", "rgba(255,255,255,0.6)");
    var cStroke = cssVar("--stroke-default", "rgba(255,255,255,0.12)");
    var cOutline = cssVar("--outline", "rgba(255,255,255,0.45)");
    var cDim = cssVar("--surface-dim", "rgba(255,255,255,0.05)");
    var cAccent = cssVar("--accent-container", "rgba(212,180,131,0.16)");
    var cHalo = cssVar("--halo", "#080b12");

    var M = JOURNEY.length, padX = 88, spanW = W - padX * 2;
    var pts = JOURNEY.map(function (st, i) {
      return {
        x: M === 1 ? W / 2 : padX + (i / (M - 1)) * spanW,
        y: 274 - (((st.level || 5) - 1) / 9) * 124,
        data: st, idx: i
      };
    });

    var head = mk("text", { x: 32, y: 28, "font-size": "12.5px", fill: cMuted });
    head.textContent = "纵向：" + PROTAGONIST + " 的晋升与沉浮轨迹（点圆点切站）";
    svg.appendChild(head);

    [150, 212, 274].forEach(function (gy) {
      svg.appendChild(mk("line", {
        x1: 32, y1: gy, x2: W - 32, y2: gy, fill: "none",
        stroke: cStroke, "stroke-dasharray": "2 6"
      }));
    });

    svg.appendChild(mk("polyline", {
      points: pts.map(function (p) { return p.x + "," + p.y; }).join(" "),
      fill: "none", stroke: cOutline, "stroke-width": 2,
      "stroke-dasharray": "5 5", "stroke-opacity": 0.48
    }));
    if (currentJourneyIdx > 0) {
      svg.appendChild(mk("polyline", {
        points: pts.slice(0, currentJourneyIdx + 1)
          .map(function (p) { return p.x + "," + p.y; }).join(" "),
        fill: "none", stroke: cPrimary, "stroke-width": 3.2,
        "stroke-linecap": "round", "stroke-linejoin": "round"
      }));
    }

    pts.forEach(function (p) {
      var isCur = p.idx === currentJourneyIdx;
      var g = mk("g", { style: "cursor:pointer" });
      g.addEventListener("click", function () { currentJourneyIdx = p.idx; render(); });
      if (isCur) {
        g.appendChild(mk("circle", {
          cx: p.x, cy: p.y, r: 17, fill: "none",
          stroke: cPrimary, "stroke-width": 2.2
        }));
      }
      g.appendChild(mk("circle", {
        cx: p.x, cy: p.y, r: isCur ? 10 : 7.5,
        fill: p.idx <= currentJourneyIdx ? cPrimary : cDim,
        stroke: cPrimary, "stroke-width": 2.2
      }));
      var no = mk("text", { x: p.x, y: p.y - 18, "text-anchor": "middle",
                            "font-size": "11.5px", fill: cMuted });
      no.textContent = "第" + (p.idx + 1) + "站";
      g.appendChild(no);
      var rk = mk("text", {
        x: p.x, y: p.y + 26, "text-anchor": "middle", "font-size": "13px",
        fill: isCur ? cText : cMuted, "paint-order": "stroke",
        stroke: cHalo, "stroke-width": "3px", "stroke-linejoin": "round"
      });
      rk.textContent = p.data.rank_short;
      g.appendChild(rk);
      svg.appendChild(g);
    });

    svg.appendChild(mk("line", {
      x1: 28, y1: 326, x2: W - 28, y2: 326, fill: "none",
      stroke: cStroke, "stroke-dasharray": "4 6"
    }));
    var sub = mk("text", { x: 32, y: 350, "font-size": "12.5px", fill: cMuted });
    sub.textContent = "横向：本站身边利益对局（点两侧卡片跳回关系网看他的全书关系）";
    svg.appendChild(sub);

    var cx = 345, cy = 438, cw = 230, ch = 84;
    svg.appendChild(mk("rect", {
      x: cx, y: cy, width: cw, height: ch, rx: 42,
      fill: cAccent, stroke: cPrimary, "stroke-width": 1.8
    }));
    var pn = mk("text", { x: cx + cw / 2, y: cy + 33, "text-anchor": "middle",
                          "font-size": "15px", fill: cText });
    pn.textContent = "主角 · " + PROTAGONIST;
    svg.appendChild(pn);
    var pf = mk("text", { x: cx + cw / 2, y: cy + 57, "text-anchor": "middle",
                          "font-size": "12.5px", fill: cMuted });
    pf.textContent = step.rank_full || step.rank_short || "";
    svg.appendChild(pf);

    function sideActors(list, isLeft) {
      if (!list || !list.length) return;
      var cardW = 236, cardH = 58, gapY = 16;
      var totalH = list.length * cardH + (list.length - 1) * gapY;
      var startTop = 482 - totalH / 2;
      var cardX = isLeft ? 42 : W - 42 - cardW;
      list.forEach(function (act, idx) {
        var cardY = startTop + idx * (cardH + gapY);
        var sx = isLeft ? cardX + cardW : cx + cw;
        var sy = isLeft ? cardY + cardH / 2 : cy + ch / 2;
        var tx = isLeft ? cx : cardX;
        var ty = isLeft ? cy + ch / 2 : cardY + cardH / 2;
        var strokeCol = isLeft ? cAlly : (act.out ? cOutline : cRival);
        svg.appendChild(mk("path", {
          d: "M " + sx + " " + sy + " Q " + ((sx + tx) / 2) + " " + ((sy + ty) / 2)
             + " " + tx + " " + ty,
          fill: "none", stroke: strokeCol,
          "stroke-width": act.flipped ? 2.6 : 2,
          "stroke-dasharray": isLeft ? "" : "5 4"
        }));

        var matched = findNodeByActor(act.name);
        var ag = mk("g", { style: "cursor:" + (matched ? "pointer" : "default") });
        if (matched) {
          ag.addEventListener("click", function (ev) {
            ev.stopPropagation();
            jumpToNode(matched);
          });
        }
        ag.appendChild(mk("rect", {
          x: cardX, y: cardY, width: cardW, height: cardH, rx: 29,
          fill: act.flipped ? cAccent : cDim, stroke: strokeCol,
          "stroke-width": 1.4, "stroke-dasharray": act.out ? "3 3" : ""
        }));
        var nm = mk("text", {
          x: cardX + cardW / 2, y: cardY + 24, "text-anchor": "middle",
          "font-size": "13px", fill: cText, "paint-order": "stroke",
          stroke: cHalo, "stroke-width": "3px", "stroke-linejoin": "round"
        });
        nm.textContent = (act.flipped ? "变·" : "") + act.name;
        ag.appendChild(nm);
        var nt = mk("text", {
          x: cardX + cardW / 2, y: cardY + 43, "text-anchor": "middle",
          "font-size": "12px", fill: cMuted
        });
        nt.textContent = act.note || "";
        ag.appendChild(nt);
        svg.appendChild(ag);
      });
    }
    sideActors(step.allies, true);
    sideActors(step.rivals, false);

    detName.textContent = "第 " + (currentJourneyIdx + 1) + "/" + M + " 站："
      + (step.event_title || step.rank_short);
    detMeta.textContent = [STAGES[currentStage],
                           "头衔：" + (step.rank_full || step.rank_short),
                           "权势 " + step.level + "/10"].filter(Boolean).join(" · ");
    detBio.textContent = step.plot_summary || "";
    var pills = [];
    (step.allies || []).forEach(function (a) {
      var sp = document.createElement("span");
      sp.className = a.flipped ? "rel-pill is-flipped" : "rel-pill";
      sp.textContent = "助力｜" + a.name + "：" + a.note;
      pills.push(sp);
    });
    (step.rivals || []).forEach(function (r) {
      var sp = document.createElement("span");
      sp.className = r.flipped ? "rel-pill is-flipped" : "rel-pill";
      sp.textContent = "对手｜" + r.name + "：" + r.note;
      pills.push(sp);
    });
    while (detRels.firstChild) detRels.removeChild(detRels.firstChild);
    pills.forEach(function (p) { detRels.appendChild(p); });
  }

  function render() {
    var isJourney = currentMode === "journey";
    graphTools.style.display = isJourney ? "none" : "inline-flex";
    journeyTools.style.display = isJourney ? "inline-flex" : "none";
    barGraphLegend.style.display = isJourney ? "none" : "flex";
    barJourneyLegend.style.display = isJourney ? "flex" : "none";
    if (isJourney) { renderJourney(); return; }

    btnActive.disabled = currentStage < 0;
    btnActive.title = currentStage < 0
      ? "全书总览下不适用，切到具体某一幕再用"
      : "适合无限流或快穿：只画本幕还在场的人";

    var base = NODES.filter(function (n) {
      return (!coreOnly || coreSet[n.id]) && !hiddenFactions[n.faction || "其他"];
    });
    var baseIds = {};
    base.forEach(function (n) { baseIds[n.id] = 1; });
    var baseLinks = LINKS.filter(function (l) {
      return baseIds[l.source] && baseIds[l.target];
    });

    var pos = getPositions(
      currentMode, coreOnly ? "core" : "full", base,
      baseLinks.map(function (l) { return { source: l.source, target: l.target }; })
    );

    var nodes = base.map(function (n) {
      var p = pos[n.id];
      var state;
      if (currentStage < 0) {
        // 全书：活到最后算在场，中途退场画空心
        state = n.dead_at < STAGES.length ? "dead" : "alive";
      } else {
        state = currentStage < n.start ? "unborn"
          : (currentStage >= n.dead_at ? "dead" : "alive");
      }
      return {
        id: n.id, short_name: n.short_name, aliases: n.aliases || [],
        faction: n.faction || "其他", tier: n.tier, weight: n.weight,
        role: n.role || "", stage_bio: n.stage_bio || [],
        x: p.x, y: p.y, angle: p.angle, state: state
      };
    });

    if (activeOnly && currentStage >= 0) {
      nodes = nodes.filter(function (n) { return n.state === "alive"; });
    }
    var visible = {};
    nodes.forEach(function (n) { visible[n.id] = 1; });
    if (selectedId && !visible[selectedId]) selectedId = null;

    var byId = {};
    nodes.forEach(function (n) { byId[n.id] = n; });

    var stageLinks = [];
    baseLinks.forEach(function (l) {
      if (!visible[l.source] || !visible[l.target]) return;
      var ph = phaseAt(l);
      if (!ph || ph.kind === "none") return;
      stageLinks.push({
        source: byId[l.source], target: byId[l.target],
        label: ph.label || "", kind: ph.kind, flipped: !!ph.flipped, phases: l.phases
      });
    });
    stageLinks = stageLinks.filter(function (l) { return !hiddenKinds[l.kind]; });

    // 本幕没有任何可显示关系的人收进底部人物条，不散在画布四周
    var degree = {};
    stageLinks.forEach(function (l) { degree[l.source.id] = 1; degree[l.target.id] = 1; });
    var isolated = nodes.filter(function (n) { return !degree[n.id]; });
    var drawn = nodes.filter(function (n) { return !!degree[n.id]; });

    var zs = zoomScale();
    var nodeFont = 16 * zs;
    var labelBoxes = [];
    drawn.forEach(function (n, ni) {
      var r = nodeRadius(n.weight);
      var lx = n.x, ly = n.y + r + 18 * zs + (ni % 2 ? 13 * zs : 0);
      if (currentMode === "radial") {
        var cos = Math.cos(n.angle), sin = Math.sin(n.angle);
        lx = n.x + cos * (r + 12 * zs);
        ly = n.y + sin * (r + 12 * zs) + 4 * zs;
      }
      var name = (n.short_name || n.id)
        + (n.state === "dead" ? "（故）" : (n.state === "unborn" ? "（未出）" : ""));
      var half = name.length * nodeFont * 0.9 + 4;
      labelBoxes.push({ x1: lx - half, x2: lx + half, y1: ly - nodeFont, y2: ly + nodeFont * 0.35 });
    });

    // 关键标签：主角相关 + 反转 + 两端权重和最高的约三成
    var keyLinks = {};
    if (labelMode !== "all" && stageLinks.length) {
      var ranked = stageLinks.map(function (l, i) {
        return { i: i, w: (l.source.weight || 0) + (l.target.weight || 0) };
      }).sort(function (a, b) { return b.w - a.w; });
      var topN = Math.max(10, Math.ceil(stageLinks.length * 0.3));
      ranked.slice(0, topN).forEach(function (o) { keyLinks[o.i] = 1; });
    }

    var neighbors = {};
    if (selectedId) {
      neighbors[selectedId] = 1;
      stageLinks.forEach(function (l) {
        if (l.source.id === selectedId) neighbors[l.target.id] = 1;
        if (l.target.id === selectedId) neighbors[l.source.id] = 1;
      });
    }
    // 选中孤点时没有邻居可聚焦，不做全场压暗
    var selHasEdges = false;
    if (selectedId) {
      selHasEdges = stageLinks.some(function (l) {
        return l.source.id === selectedId || l.target.id === selectedId;
      });
    }

    while (svg.firstChild) svg.removeChild(svg.firstChild);
    var bg = mk("rect", { x: 0, y: 0, width: W, height: H, fill: "transparent" });
    bg.addEventListener("click", function () {
      if (panMoved) { panMoved = false; return; }
      selectedId = null;
      render();
    });
    svg.appendChild(bg);

    if (currentMode === "tier") {
      var guideYs = [110, 355, 600];
      for (var gi = 0; gi < 3; gi++) {
        svg.appendChild(mk("line", {
          x1: 28, y1: guideYs[gi], x2: W - 28, y2: guideYs[gi],
          stroke: cssVar("--stroke-default", "#dcdad8"),
          "stroke-width": 1, "stroke-dasharray": "4 6", fill: "none"
        }));
        var gt = mk("text", {
          x: 32, y: guideYs[gi] - 34, "font-size": "14px",
          fill: cssVar("--on-surface-variant", "#5f6368")
        });
        gt.textContent = TIERS[gi] || "";
        svg.appendChild(gt);
      }
    }

    var linkLayer = mk("g", {});
    var mids = [];
    var labelSpecs = [];
    stageLinks.forEach(function (l, li) {
      var s = l.source, t = l.target;
      var cx, cy;
      if (currentMode === "radial") { cx = W / 2; cy = H / 2; }
      else {
        var mx = (s.x + t.x) / 2, my = (s.y + t.y) / 2;
        var ddx = t.x - s.x, ddy = t.y - s.y;
        var len = Math.hypot(ddx, ddy) || 1;
        var off = (currentMode === "tier" && s.tier === t.tier) ? -34 : 16;
        cx = mx - (ddy / len) * off;
        cy = my + (ddx / len) * off;
      }
      var isFocus = !selectedId || s.id === selectedId || t.id === selectedId;
      var path = mk("path", {
        d: "M " + s.x + " " + s.y + " Q " + cx + " " + cy + " " + t.x + " " + t.y,
        fill: "none",
        stroke: kindColor(l.kind),
        "stroke-width": selHasEdges && isFocus ? (l.flipped ? 3 : 2.3) : (l.flipped ? 2.1 : 1.4),
        "stroke-opacity": selHasEdges ? (isFocus ? 0.95 : 0.2) : (l.flipped ? 0.85 : 0.5),
        "stroke-dasharray": l.kind === "rival" ? "5 4" : ""
      });
      linkLayer.appendChild(path);
      mids.push({
        l: l,
        x: 0.25 * s.x + 0.5 * cx + 0.25 * t.x,
        y: 0.25 * s.y + 0.5 * cy + 0.25 * t.y,
        cx: cx, cy: cy
      });
      // 关系文字标在线上：默认只标关键关系，选中人物时补全其相邻关系。
      // 依次尝试 0.34 / 0.66 / 0.5 三个位置，避开已有人名和已放标签
      var focusEdge = !!selectedId && (s.id === selectedId || t.id === selectedId);
      var wantLabel = labelMode === "all" || (labelMode === "key" &&
        (keyLinks[li] || l.flipped || focusEdge ||
         protagonistIds[s.id] || protagonistIds[t.id]));
      var txt = labelText(l);
      // 选中人物时，相邻关系改用白底胶囊统一展示，避免和静态标签重复
      var skipForPill = !!selectedId && selHasEdges && focusEdge;
      if (wantLabel && txt && !skipForPill) {
        if (l.flipped) txt = "变·" + txt;
        if (Math.hypot(t.x - s.x, t.y - s.y) >= txt.length * nodeFont + 12) {
          var tries = labelSpecs.length % 2 ? [0.66, 0.34, 0.5] : [0.34, 0.66, 0.5];
          for (var ti = 0; ti < tries.length; ti++) {
            var tq = tries[ti];
            var lx = (1 - tq) * (1 - tq) * s.x + 2 * (1 - tq) * tq * cx + tq * tq * t.x;
            var ly = (1 - tq) * (1 - tq) * s.y + 2 * (1 - tq) * tq * cy + tq * tq * t.y;
            var half = txt.length * nodeFont * 0.9 + 4;
            var box = { x1: lx - half, x2: lx + half, y1: ly - nodeFont * 0.9, y2: ly + nodeFont * 0.35 };
            var hit = false;
            for (var bi = 0; bi < labelBoxes.length; bi++) {
              var ob = labelBoxes[bi];
              if (box.x1 < ob.x2 && box.x2 > ob.x1 && box.y1 < ob.y2 && box.y2 > ob.y1) {
                hit = true; break;
              }
            }
            if (!hit || labelMode === "all") {
              labelBoxes.push(box);
              labelSpecs.push({ x: lx, y: ly, txt: txt, focus: isFocus });
              break;
            }
          }
        }
      }
    });
    svg.appendChild(linkLayer);

    if (labelSpecs.length) {
      var labelLayer = mk("g", {});
      var labelFill = cssVar("--on-surface-variant", "#5f6368");
      var labelHalo = cssVar("--halo", "#080b12");
      labelSpecs.forEach(function (sp) {
        var tx = mk("text", {
          x: sp.x, y: sp.y - 2.5 * zs, "text-anchor": "middle", "font-size": (14.5 * zs).toFixed(2),
          fill: labelFill, "fill-opacity": selHasEdges && !sp.focus ? 0.2 : 0.92,
          "paint-order": "stroke", stroke: labelHalo, "stroke-width": (3.5 * zs).toFixed(2),
          "stroke-linejoin": "round"
        });
        tx.textContent = sp.txt;
        labelLayer.appendChild(tx);
      });
      svg.appendChild(labelLayer);
    }

    var nodeLayer = mk("g", {});
    drawn.forEach(function (n, ni) {
      var r = nodeRadius(n.weight);
      var isSel = selectedId === n.id;
      var op = n.state === "unborn" ? 0.3 : (n.state === "dead" ? 0.55 : 1);
      if (selHasEdges && !neighbors[n.id]) op = Math.min(op, 0.3);

      var g = mk("g", { style: "cursor:pointer" });
      g.setAttribute("opacity", isSel ? 1 : op);
      g.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (panMoved) return;
        selectedId = selectedId === n.id ? null : n.id;
        render();
      });

      if (isSel) {
        g.appendChild(mk("circle", {
          cx: n.x, cy: n.y, r: r + 6, fill: "none",
          stroke: fColor(n.faction), "stroke-width": 2.2
        }));
      }
      if (n.state === "alive") {
        g.appendChild(mk("circle", { cx: n.x, cy: n.y, r: r, fill: fColor(n.faction) }));
      } else {
        g.appendChild(mk("circle", {
          cx: n.x, cy: n.y, r: r, fill: "none",
          stroke: fColor(n.faction), "stroke-width": 2.2,
          "stroke-dasharray": n.state === "unborn" ? "3 3" : ""
        }));
      }

      var lx = n.x, ly = n.y + r + 18 * zs + (ni % 2 ? 13 * zs : 0), anchor = "middle";
      if (currentMode === "radial") {
        var cos = Math.cos(n.angle), sin = Math.sin(n.angle);
        lx = n.x + cos * (r + 12 * zs);
        ly = n.y + sin * (r + 12 * zs) + 4 * zs;
        anchor = cos > 0.22 ? "start" : (cos < -0.22 ? "end" : "middle");
      }
      var txt = mk("text", {
        x: lx, y: ly, "text-anchor": anchor, "font-size": (16 * zs).toFixed(2),
        style: "font-family: var(--font-serif)",
        fill: cssVar("--on-surface", "#ffffff"),
        "paint-order": "stroke",
        stroke: cssVar("--halo", "#080b12"), "stroke-width": (3 * zs).toFixed(2),
        "stroke-linejoin": "round"
      });
      var suffix = n.state === "dead" ? "（故）" : (n.state === "unborn" ? "（未出）" : "");
      txt.textContent = (n.short_name || n.id) + suffix;
      var tip = mk("title", {});
      tip.textContent = n.id + (n.role ? " · " + n.role : "")
        + " · " + (n.state === "dead" ? "已退场" : (n.state === "unborn" ? "未登场" : "在场"));
      g.appendChild(tip);
      g.appendChild(txt);
      nodeLayer.appendChild(g);
    });
    svg.appendChild(nodeLayer);

    if (selectedId) {
      var pillLayer = mk("g", {});
      mids.filter(function (m) {
        return m.l.source.id === selectedId || m.l.target.id === selectedId;
      }).forEach(function (m, pi) {
        var txt = labelText(m.l);
        if (m.l.flipped) txt = "变·" + txt;
        var w = Math.max(72, txt.length * 15 + 20) * zs;
        var h = 26 * zs;
        // 沿连线错开摆放，避免多条关系胶囊全堆在选中节点旁边
        var fromSelected = m.l.source.id === selectedId;
        var tq = 0.5 + (pi % 3) * 0.13;
        if (!fromSelected) tq = 1 - tq;
        var omt = 1 - tq;
        var px0 = omt * omt * m.l.source.x + 2 * omt * tq * m.cx + tq * tq * m.l.target.x;
        var py0 = omt * omt * m.l.source.y + 2 * omt * tq * m.cy + tq * tq * m.l.target.y;
        var px = Math.max(8 * zs, Math.min(W - w - 8 * zs, px0 - w / 2));
        var py = Math.max(6 * zs, Math.min(H - h - 6 * zs, py0 - h / 2));
        pillLayer.appendChild(mk("rect", {
          x: px, y: py, width: w, height: h, rx: 13 * zs,
          fill: m.l.flipped ? cssVar("--accent-container", "rgba(212,180,131,0.16)")
                             : cssVar("--pill-bg", "#0d111b"),
          stroke: m.l.flipped ? cssVar("--border-gold-strong", "rgba(212,180,131,0.55)")
                             : cssVar("--stroke-default", "rgba(255,255,255,0.12)"),
          "stroke-width": 0.8
        }));
        var pt = mk("text", {
          x: px + w / 2, y: py + 17.5 * zs, "text-anchor": "middle",
          "font-size": (14 * zs).toFixed(2), fill: cssVar("--on-surface", "#ffffff")
        });
        pt.textContent = txt;
        pillLayer.appendChild(pt);
      });
      svg.appendChild(pillLayer);
    }

    renderIsolated(isolated);
    updateDetail(drawn, stageLinks, byId, isolated);
  }

  function renderIsolated(list) {
    while (isolatedList.firstChild) isolatedList.removeChild(isolatedList.firstChild);
    isolatedStrip.hidden = !list.length;
    if (!list.length) return;
    list.forEach(function (n) {
      var chip = document.createElement("button");
      chip.type = "button";
      chip.className = "isolated-chip";
      chip.textContent = (n.short_name || n.id) + (n.state === "unborn" ? "（未出）" : "");
      chip.title = n.id + "：本幕没有可显示的关系";
      chip.addEventListener("click", function () {
        selectedId = n.id;
        render();
      });
      isolatedList.appendChild(chip);
    });
  }

  function updateDetail(nodes, stageLinks, byId, isolated) {
    var anyFilter = false;
    for (var fk in hiddenFactions) { if (hiddenFactions[fk]) anyFilter = true; }
    for (var kk in hiddenKinds) { if (hiddenKinds[kk]) anyFilter = true; }
    var stageLabel = currentStage < 0 ? "全书" : STAGES[currentStage];
    if (!selectedId) {
      btnReset.style.display = anyFilter ? "inline-flex" : "none";
      var flips = stageLinks.filter(function (l) { return l.flipped; }).length;
      var isoN = isolated ? isolated.length : 0;
      detName.textContent = stageLabel + "（画布 " + nodes.length + " 人"
        + (isoN ? " · 未连线 " + isoN + " 人" : "")
        + " · 关系 " + stageLinks.length + " 条 · 反转 " + flips + " 处）";
      detMeta.textContent = "分层参照：" + TIERS.join(" / ");
      detBio.textContent = currentStage < 0
        ? "全书总览：关系取每条线最后一次有效阶段；点角色看完整姓名、外号与各幕处境。"
        : "画布只画短标签；点任意角色看完整姓名、外号与该幕处境。切幕不重排坐标。";
      while (detRels.firstChild) detRels.removeChild(detRels.firstChild);
      return;
    }
    btnReset.style.display = "inline-flex";
    var node = byId[selectedId];
    var extras = [];
    if (node.short_name && node.short_name !== node.id) extras.push("简称：" + node.short_name);
    if (node.aliases.length) extras.push("别名：" + node.aliases.join("、"));
    var note = extras.length ? "（" + extras.join(" ｜ ") + "）" : "";

    detName.textContent = node.id + note + " · " + stageLabel;
    detMeta.textContent = [node.faction, TIERS[node.tier] || "", node.role].filter(Boolean).join(" · ");
    var bio = "";
    if (currentStage < 0) {
      (node.stage_bio || []).forEach(function (b) {
        if (b && b !== "暂无本幕记录") bio = b;
      });
    } else {
      bio = (node.stage_bio && node.stage_bio[currentStage]) || "";
    }
    detBio.textContent = bio || (currentStage < 0 ? "暂无记录" : "暂无本幕记录");
    detEvidence.textContent = "";
    detEvidence.style.display = "none";

    var pills = [];
    var evidence = [];
    linksOf(node.id).forEach(function (raw) {
      var ph = phaseAt(raw);
      if (!ph || ph.kind === "none") return;
      var ev = ph.evidence || ph.quote || ph.source_quote || "";
      if (ev) evidence.push(ev);
      if (hiddenKinds[ph.kind]) return;
      var otherId = raw.source === node.id ? raw.target : raw.source;
      var other = byGlobalId[otherId];
      var disp = other ? (other.short_name || other.id) : otherId;
      var prev = currentStage > 0 ? (raw.phases || [])[currentStage - 1] : null;
      var span = document.createElement("span");
      span.className = ph.flipped ? "rel-pill is-flipped" : "rel-pill";
      var prevTxt = prev && prev.kind !== "none" ? labelText(prev) : "";
      var mkTxt = (prevTxt && ph.flipped)
        ? disp + "：" + prevTxt + " → " + labelText(ph)
        : disp + "：" + labelText(ph);
      span.textContent = mkTxt;
      if (ev) { span.title = "原文依据：" + ev; }
      pills.push(span);
    });
    if (evidence.length) {
      detEvidence.textContent = "原文依据：" + evidence.slice(0, 3).join("；");
      detEvidence.style.display = "block";
    } else {
      detEvidence.textContent = "";
      detEvidence.style.display = "none";
    }
    while (detRels.firstChild) detRels.removeChild(detRels.firstChild);
    pills.forEach(function (p) { detRels.appendChild(p); });
  }

  function linksOf(id) {
    return LINKS.filter(function (l) { return l.source === id || l.target === id; });
  }

  // ---------- 交互 ----------
  document.querySelectorAll("[data-mode]").forEach(function (btn) {
    btn.classList.toggle("is-active", btn.dataset.mode === currentMode);
    btn.addEventListener("click", function () {
      document.querySelectorAll("[data-mode]").forEach(function (b) {
        b.classList.remove("is-active");
      });
      btn.classList.add("is-active");
      currentMode = btn.dataset.mode;
      if (currentMode === "journey") resetView();
      render();
    });
  });

  btnCore.addEventListener("click", function () {
    coreOnly = !coreOnly;
    btnCore.classList.toggle("is-active", coreOnly);
    render();
  });

  btnActive.addEventListener("click", function () {
    activeOnly = !activeOnly;
    btnActive.classList.toggle("is-active", activeOnly);
    render();
  });

  btnLabels.addEventListener("click", function () {
    labelMode = LABEL_MODES[(LABEL_MODES.indexOf(labelMode) + 1) % LABEL_MODES.length];
    btnLabels.classList.toggle("is-active", labelMode !== "off");
    btnLabels.textContent = LABEL_TEXT[labelMode];
    render();
  });

  btnReset.addEventListener("click", function () {
    selectedId = null;
    searchIn.value = "";
    searchCache = [];
    hideSearchMenu();
    hiddenFactions = {};
    hiddenKinds = {};
    Array.prototype.forEach.call(document.querySelectorAll(".leg-group .is-off"), function (el) {
      el.classList.remove("is-off");
    });
    render();
  });

  btnJPrev.addEventListener("click", function () {
    if (currentJourneyIdx > 0) { currentJourneyIdx--; render(); }
  });

  btnJNext.addEventListener("click", function () {
    if (currentJourneyIdx < JOURNEY.length - 1) { currentJourneyIdx++; render(); }
  });

  function setMode(mode) {
    currentMode = mode;
    if (mode === "journey") resetView();
    document.querySelectorAll("[data-mode]").forEach(function (b) {
      b.classList.toggle("is-active", b.dataset.mode === mode);
    });
  }

  var searchCache = [], searchActive = 0;

  function hideSearchMenu() { searchMenu.hidden = true; }

  function searchHits(q) {
    var query = q.toLowerCase();
    var hits = [];
    NODES.forEach(function (n) {
      var name = [n.id, n.short_name || ""].concat(n.aliases || []).join(" ").toLowerCase();
      var meta = ((n.faction || "") + " " + (n.role || "")).toLowerCase();
      var idx = name.indexOf(query);
      if (idx >= 0) hits.push({ n: n, score: idx === 0 ? 0 : 1 });
      else if (meta.indexOf(query) >= 0) hits.push({ n: n, score: 2 });
    });
    hits.sort(function (a, b) { return a.score - b.score; });
    return hits.slice(0, 8).map(function (h) { return h.n; });
  }

  function renderSearchMenu(hits) {
    while (searchMenu.firstChild) searchMenu.removeChild(searchMenu.firstChild);
    if (!hits.length) { hideSearchMenu(); return; }
    hits.forEach(function (n, i) {
      var item = document.createElement("div");
      item.className = "search-item" + (i === searchActive ? " is-active" : "");
      var name = document.createElement("span");
      name.textContent = n.id + (n.short_name && n.short_name !== n.id ? "（" + n.short_name + "）" : "");
      var meta = document.createElement("small");
      meta.textContent = [n.faction || "", n.role || ""].filter(Boolean).join(" · ");
      item.appendChild(name);
      item.appendChild(meta);
      item.addEventListener("mousedown", function (ev) {
        ev.preventDefault();
        chooseSearch(i);
      });
      searchMenu.appendChild(item);
    });
    searchMenu.hidden = false;
  }

  function chooseSearch(i) {
    var n = searchCache[i];
    if (!n) return;
    if (currentMode === "journey") setMode("cluster");
    if (coreOnly && !coreSet[n.id]) {
      coreOnly = false;
      btnCore.classList.remove("is-active");
    }
    if (activeOnly && currentStage >= 0) {
      var st = currentStage < n.start ? "unborn"
        : (currentStage >= n.dead_at ? "dead" : "alive");
      if (st !== "alive") {
        activeOnly = false;
        btnActive.classList.remove("is-active");
      }
    }
    selectedId = n.id;
    hideSearchMenu();
    render();
  }

  searchIn.addEventListener("input", function () {
    var q = searchIn.value.trim();
    searchCache = q ? searchHits(q) : [];
    searchActive = 0;
    renderSearchMenu(searchCache);
  });

  searchIn.addEventListener("keydown", function (ev) {
    if (!searchCache.length) return;
    if (ev.key === "ArrowDown") {
      ev.preventDefault();
      searchActive = (searchActive + 1) % searchCache.length;
      renderSearchMenu(searchCache);
    } else if (ev.key === "ArrowUp") {
      ev.preventDefault();
      searchActive = (searchActive - 1 + searchCache.length) % searchCache.length;
      renderSearchMenu(searchCache);
    } else if (ev.key === "Enter") {
      ev.preventDefault();
      chooseSearch(searchActive);
    } else if (ev.key === "Escape") {
      hideSearchMenu();
    }
  });

  searchIn.addEventListener("blur", function () {
    setTimeout(hideSearchMenu, 120);
  });

  render();
})();
</script>
</body>
</html>
"""


_FONT_CACHE = {}


def _font_faces():
    """把思源宋体子集内联进页面：单文件零外链，字体才能和 前端展示 对齐。"""
    import base64
    from pathlib import Path
    base = Path(__file__).resolve().parent.parent / "前端展示" / "assets" / "vendor" / "fonts"
    faces = []
    for weight, name in ((400, "NotoSerifSC-subset-regular.woff2"),
                         (700, "NotoSerifSC-subset-bold.woff2")):
        path = base / name
        if not path.exists():
            continue
        if name not in _FONT_CACHE:
            _FONT_CACHE[name] = base64.b64encode(path.read_bytes()).decode("ascii")
        faces.append(
            '@font-face { font-family: "Noto Serif CJK SC"; '
            'src: url(data:font/woff2;base64,%s) format("woff2"); '
            'font-weight: %d; font-style: normal; font-display: swap; }'
            % (_FONT_CACHE[name], weight))
    return "\n  ".join(faces)


def render_temporal_html(graph, title="", status_message=""):
    """把数据塞进模板。标题要转义——书名是模型给的，能拿它注入 <script>。"""
    import html as _html
    import json
    payload = {
        "book_title": graph.get("book_title") or "",
        "protagonist_name": graph.get("protagonist_name") or "",
        "stage_names": graph.get("stage_names") or [],
        "tier_names": graph.get("tier_names") or [],
        "nodes": graph.get("nodes") or [],
        "links": graph.get("links") or [],
        "protagonist_journey": graph.get("protagonist_journey") or [],
    }
    # </script> 会提前关掉数据块；JSON 里所有 </ 都拆开
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return (TEMPLATE
            .replace("__FONT_FACES__", _font_faces())
            .replace("__TITLE__", _html.escape(title or payload["book_title"] or "人物"))
            .replace('<div class="app-shell">', '<div class="app-shell">'
                     + ('<p class="notice" role="status">' + _html.escape(status_message) + '</p>'
                        if status_message else ''), 1)
            .replace("__DATA__", blob))
