/* ==========================================================================
   relations.js —— 书内 · 爽点人物关系图谱页（V2.6 升级版）
   --------------------------------------------------------------------------
   五大 SVG 布局视图：
   1. 爽点对局（thrill：主角/穿书第一视角黄金焦点 + 背德红颜/处刑苦主/辈分师门/同盟四战区）
   2. 阵营视图（cluster：聚落防重叠松弛）
   3. 泳道视图（tier：层级卡片节点 + cardEdge 收边连线）
   4. 弦图视图（radial：圆环贝塞尔弦）
   5. 晋升路视图（journey：纵向权势轨迹 + 横向助力/对手对局卡）
   核心升级：
   - 明暗双轨弧线（公开身份实线 + 地下背德隐情虚线伴随轨 + 双拼分裂胶囊）
   - 四维关系标签渲染（kin 亲缘 / social 社会 / bond 情感 / thrill 爽点与伦理张力）
   - 顶部爽点雷达一键聚光灯滤镜 + 多修罗场焦点卡片切换（带三角结界底纹高亮）
   - 穿书第一视角沙盘切换（以任意角色为中心重排人际利害盘）
   - 支持外号/称谓搜索、跨幕延续老边自动退隐、标签碰撞避让、原句预览与真实 chunk 跳转
   ========================================================================== */

import { store } from "../core/store.js";
import { api } from "../core/api-client.js";
import { router } from "../core/router.js";
import { slots } from "../core/slot-registry.js";
import { showToast } from "../components/toast.js";
import { ZH_CN, escapeHtml } from "../i18n/zh-CN.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const W = 920;
const H = 580;

let activeWorkId = null;
let viewMode = "thrill";
let userPickedView = false;
let currentAct = 0; /* 0 = 全书总览，1..N = 指定幕 */
let shuraOn = false;
let activeShuraIdx = 0;
let activeThrillKey = ""; /* "" = 全部，或 "__secret__" / "__flipped__" / 具体 thrill 标签 */
let povNodeId = null; /* 穿书第一视角角色 ID（默认空代表主角） */
let hideInherited = false;
let parallelDiffOn = false;
let groupByFaction = true;
let selectedNodeId = null;
let selectedEdgeId = null;
let searchKw = "";
let journeyIdx = 0;
let showCheckPanel = false;
let showPatchPanel = false;
let viewBox = { x: 0, y: 0, w: W, h: H };
let zoomPanAbort = null;

const TENSION_BADGE_MAP = {
  taboo: { text: "背德禁忌", desc: "亲缘长辈或师长权属与地下恋情多重叠加" },
  love_hate: { text: "爱恨火葬场", desc: "退婚/宿敌对立与悔恨情愫剧烈拉扯" },
  shura: { text: "夺爱修罗", desc: "截胡夺爱或多角争锋高压修罗场" },
};

const DIM_NAME_MAP = {
  kin: "亲缘",
  social: "社会",
  bond: "情感",
  thrill: "爽点",
};

function ensureWorkState(workId, rel) {
  if (activeWorkId !== workId) {
    activeWorkId = workId;
    currentAct = 0;
    activeShuraIdx = 0;
    activeThrillKey = "";
    povNodeId = null;
    selectedNodeId = null;
    selectedEdgeId = null;
    searchKw = "";
    journeyIdx = 0;
    showCheckPanel = false;
    showPatchPanel = false;
    viewBox = { x: 0, y: 0, w: W, h: H };
    if (!userPickedView) {
      viewMode = rel?.recommended_view || ((rel?.shura?.length || rel?.active_thrill_filters?.length) ? "thrill" : "cluster");
    }
    shuraOn = Boolean(rel?.shura?.length);
  }
}

function cssToken(name, fallback = "") {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}

function mkSvg(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null && v !== "") {
      el.setAttribute(k, String(v));
    }
  }
  return el;
}

function kindColor(kind) {
  const map = {
    kinship: cssToken("--rel-kinship"),
    clan: cssToken("--rel-clan"),
    ally: cssToken("--rel-ally"),
    alliance: cssToken("--rel-ally"),
    romance: cssToken("--rel-romance"),
    love: cssToken("--rel-love"),
    rival: cssToken("--rel-rival"),
    rivalry: cssToken("--rel-rival"),
    enemy: cssToken("--rel-rival"),
    mentor: cssToken("--rel-mentor"),
    master_disciple: cssToken("--rel-mentor"),
    hierarchy: cssToken("--rel-clan"),
    parallel: cssToken("--rel-parallel"),
  };
  return map[kind] || cssToken("--rel-ally");
}

function nodeRadius(weight, isFocal = false) {
  if (isFocal) return 26;
  return Math.round(10 + Math.log((weight || 6) + 1) * 6);
}

function phaseForAct(edge, actNo) {
  if (!edge.phases?.length) return null;
  if (actNo === 0) {
    const explicit = edge.phases.filter((p) => !p.inherited);
    return (explicit.length ? explicit[explicit.length - 1] : edge.phases[edge.phases.length - 1]);
  }
  return edge.phases.find((p) => p.act_no === actNo) || null;
}

function phaseHasSecret(ph) {
  if (!ph) return false;
  if (ph.secret_label && ph.secret_label.trim()) return true;
  if (ph.tension === "taboo") return true;
  return (ph.tags || []).some((t) => t && t.vis === "sec");
}

function edgeMatchesThrillFilter(edge, ph, filterKey) {
  if (!filterKey) return true;
  if (!ph) return false;
  if (filterKey === "__secret__") return phaseHasSecret(ph);
  if (filterKey === "__flipped__") return Boolean(ph.flipped) || (edge.phases || []).some((p) => p.flipped);
  return (ph.tags || []).some((t) => t && t.label === filterKey);
}

function deriveThrillFilters(rel) {
  if (Array.isArray(rel.active_thrill_filters) && rel.active_thrill_filters.length) {
    return rel.active_thrill_filters;
  }
  const counts = new Map();
  let secretCnt = 0;
  let flipCnt = 0;
  for (const e of rel.edges || []) {
    const ph = phaseForAct(e, currentAct);
    if (!ph) continue;
    if (phaseHasSecret(ph)) secretCnt += 1;
    if (ph.flipped) flipCnt += 1;
    for (const tg of ph.tags || []) {
      if (tg && tg.dim === "thrill" && tg.label) {
        counts.set(tg.label, (counts.get(tg.label) || 0) + 1);
      }
    }
  }
  const out = [];
  if (secretCnt > 0) out.push({ key: "__secret__", label: "明暗隐情", count: secretCnt, category: "taboo" });
  if (flipCnt > 0) out.push({ key: "__flipped__", label: "关系反转", count: flipCnt, category: "reversal" });
  Array.from(counts.entries())
    .sort((a, b) => b[1] - a[1])
    .slice(0, 8)
    .forEach(([lbl, cnt]) => out.push({ key: lbl, label: lbl, count: cnt, category: "thrill" }));
  return out;
}

function resolveFocalNodeId(rel, degree) {
  if (povNodeId && rel.nodes.some((n) => n.entity_id === povNodeId)) {
    return povNodeId;
  }
  const protagonist = rel.nodes.find((n) => n.role_tier === "protagonist");
  if (protagonist) return protagonist.entity_id;
  let center = "";
  for (const n of rel.nodes) {
    if ((degree.get(n.entity_id) || 0) > (degree.get(center) || 0)) center = n.entity_id;
  }
  return center;
}

function classifyArenaZone(edgeWithFocal) {
  const ph = edgeWithFocal?.activePhase;
  if (!ph) return "indirect";
  const tags = ph.tags || [];
  const tagText = tags.map((t) => t.label || "").join(" ");
  const isTaboo = ph.tension === "taboo" || phaseHasSecret(ph);
  const isLove = ["romance", "love"].includes(ph.kind) || /情人|恋人|暧昧|倒贴|火葬场|夺爱/.test(tagText + (ph.short_label || ""));
  const isHostile = ["rival", "rivalry", "enemy"].includes(ph.kind) || /苦主|处刑|仇敌|宿敌|破防/.test(tagText + (ph.short_label || ""));
  const isUpper = ["kinship", "clan", "master_disciple", "mentor", "hierarchy"].includes(ph.kind) || /师生|师徒|长辈|小姨|君臣/.test(tagText);

  if (isTaboo && (isLove || isUpper)) return "taboo_upper_right";
  if (isLove) return "romance_right";
  if (isHostile) return "rival_left";
  if (isUpper) return "hierarchy_top";
  return "ally_bottom";
}

function computePositions(mode, nodes, edges, factionIndex, focalId) {
  const arr = nodes.map((n) => ({
    ...n,
    r: nodeRadius(n.weight, n.entity_id === focalId),
    x: W / 2,
    y: H / 2,
    angle: 0,
    cardW: 0,
    cardH: 0,
    arenaZone: "",
  }));

  if (!arr.length) return { list: arr, byId: {}, tierYs: null, arenaZones: false };

  if (mode === "thrill") {
    const cx = W * 0.50;
    const cy = H * 0.52;
    const edgeWithFocalMap = {};
    edges.forEach((e) => {
      if (e.from === focalId) edgeWithFocalMap[e.to] = e;
      else if (e.to === focalId) edgeWithFocalMap[e.from] = e;
    });

    const buckets = {
      taboo_upper_right: [],
      romance_right: [],
      rival_left: [],
      hierarchy_top: [],
      ally_bottom: [],
      indirect: [],
    };

    arr.forEach((p) => {
      if (p.entity_id === focalId) {
        p.x = cx;
        p.y = cy;
        p.arenaZone = "center";
        return;
      }
      const zone = classifyArenaZone(edgeWithFocalMap[p.entity_id]);
      p.arenaZone = zone;
      buckets[zone].push(p);
    });

    const sortByTension = (list) =>
      list.sort((a, b) => {
        const ta = edgeWithFocalMap[a.entity_id]?.activePhase?.tension_score || 0;
        const tb = edgeWithFocalMap[b.entity_id]?.activePhase?.tension_score || 0;
        return tb - ta || (b.weight || 0) - (a.weight || 0);
      });

    buckets.indirect.forEach((p, i, group) => {
      const angle = (i + 0.5) * 2 * Math.PI / group.length;
      p.x = cx + (cx - 60) * Math.cos(angle);
      p.y = cy + (cy - 64) * Math.sin(angle);
    });

    /* 右上黄金背德交界位 + 右侧红颜弧 */
    const rightGroup = [...sortByTension(buckets.taboo_upper_right), ...sortByTension(buckets.romance_right)];
    rightGroup.forEach((p, idx) => {
      const n = rightGroup.length;
      const startA = -0.68;
      const endA = 0.68;
      const ang = n === 1 ? -0.18 : startA + (idx / (n - 1)) * (endA - startA);
      const ring = idx < 4 ? 236 : 316;
      p.x = cx + Math.cos(ang) * ring;
      p.y = cy + Math.sin(ang) * (ring * 0.78);
    });

    /* 左侧苦主与反派处刑弧 */
    const leftGroup = sortByTension(buckets.rival_left);
    leftGroup.forEach((p, idx) => {
      const n = leftGroup.length;
      const startA = Math.PI - 0.65;
      const endA = Math.PI + 0.65;
      const ang = n === 1 ? Math.PI : startA + (idx / (n - 1)) * (endA - startA);
      const ring = idx < 4 ? 240 : 318;
      p.x = cx + Math.cos(ang) * ring;
      p.y = cy + Math.sin(ang) * (ring * 0.78);
    });

    /* 上方长辈·师门·皇权压制横带 */
    const topGroup = sortByTension(buckets.hierarchy_top);
    topGroup.forEach((p, idx) => {
      const n = topGroup.length;
      const span = Math.min(420, Math.max(140, (n - 1) * 116));
      p.x = n === 1 ? cx : cx - span / 2 + (idx / (n - 1)) * span;
      p.y = 92 + (idx % 2) * 28;
    });

    /* 下方同盟·护道·外围横带 */
    const botGroup = sortByTension(buckets.ally_bottom);
    botGroup.forEach((p, idx) => {
      const n = botGroup.length;
      const span = Math.min(520, Math.max(160, (n - 1) * 108));
      p.x = n === 1 ? cx : cx - span / 2 + (idx / (n - 1)) * span;
      p.y = H - 84 - (idx % 2) * 32;
    });

    /* 轻量防重叠推挤，保护中心主角不偏移 */
    for (let it = 0; it < 40; it++) {
      for (let i = 0; i < arr.length; i++) {
        for (let j = i + 1; j < arr.length; j++) {
          let dx = arr[i].x - arr[j].x;
          let dy = arr[i].y - arr[j].y;
          const d = Math.hypot(dx, dy) || 0.01;
          const minD = arr[i].r + arr[j].r + 48;
          if (d < minD) {
            const push = (minD - d) * 0.5;
            dx /= d;
            dy /= d;
            if (arr[i].entity_id !== focalId) {
              arr[i].x += dx * push;
              arr[i].y += dy * push;
            }
            if (arr[j].entity_id !== focalId) {
              arr[j].x -= dx * push;
              arr[j].y -= dy * push;
            }
          }
        }
      }
      arr.forEach((p) => {
        p.x = Math.max(64, Math.min(W - 64, p.x));
        p.y = Math.max(60, Math.min(H - 56, p.y));
      });
    }
    const byId = Object.fromEntries(arr.map((p) => [p.entity_id, p]));
    return { list: arr, byId, tierYs: null, arenaZones: true };
  }

  if (mode === "radial") {
    const R = Math.min(W, H) * 0.36;
    const sorted = arr.slice().sort((a, b) => {
      const fa = factionIndex[a.faction] ?? 0;
      const fb = factionIndex[b.faction] ?? 0;
      return fa - fb || (b.weight || 0) - (a.weight || 0);
    });
    sorted.forEach((p, i) => {
      const ang = (i / sorted.length) * Math.PI * 2 - Math.PI / 2;
      p.x = W / 2 + Math.cos(ang) * R;
      p.y = H / 2 + Math.sin(ang) * R;
      p.angle = ang;
    });
  } else if (mode === "tier") {
    const used = [0, 1, 2].filter((t) => arr.some((p) => (p.tier ?? 1) === t));
    const ys = {};
    used.forEach((t, idx) => {
      ys[t] = used.length === 1 ? H / 2 : 104 + (idx / (used.length - 1)) * (H - 208);
    });
    for (const t of used) {
      const row = arr
        .filter((p) => (p.tier ?? 1) === t)
        .sort((a, b) => (factionIndex[a.faction] ?? 0) - (factionIndex[b.faction] ?? 0) || b.weight - a.weight);
      const pad = 96;
      const span = W - pad * 2;
      const cardW = Math.max(96, Math.min(156, Math.floor(span / Math.max(1, row.length)) - 16));
      row.forEach((p, i) => {
        p.x = row.length === 1 ? W / 2 : pad + (i / (row.length - 1)) * span;
        p.y = ys[t];
        p.cardW = cardW;
        p.cardH = 52;
      });
    }
    const byId = Object.fromEntries(arr.map((p) => [p.entity_id, p]));
    return { list: arr, byId, tierYs: ys, arenaZones: false };
  } else {
    const factions = Array.from(new Set(arr.map((p) => p.faction || "其他")));
    const anchors = {};
    factions.forEach((f, i) => {
      if (!groupByFaction || factions.length === 1) {
        anchors[f] = { x: W / 2, y: H / 2 };
      } else if (factions.length === 2) {
        anchors[f] = { x: W / 2 + (i ? 1 : -1) * W * 0.22, y: H / 2 };
      } else {
        const th = (i / factions.length) * Math.PI * 2 - Math.PI / 2;
        anchors[f] = { x: W / 2 + Math.cos(th) * W * 0.28, y: H / 2 + Math.sin(th) * H * 0.23 };
      }
    });

    const groups = {};
    arr.forEach((p) => {
      const f = p.faction || "其他";
      (groups[f] = groups[f] || []).push(p);
    });
    Object.keys(groups).forEach((f) => {
      const list = groups[f].sort((a, b) => b.weight - a.weight);
      const an = anchors[f];
      list.forEach((p, i) => {
        const ring = i === 0 ? 0 : 54 + 22 * Math.sqrt(i);
        const ang = i * 2.399963;
        p.x = an.x + Math.cos(ang) * ring;
        p.y = an.y + Math.sin(ang) * ring;
      });
    });

    const idxMap = Object.fromEntries(arr.map((p, i) => [p.entity_id, i]));
    for (let it = 0; it < 120; it++) {
      for (let i = 0; i < arr.length; i++) {
        for (let j = i + 1; j < arr.length; j++) {
          let dx = arr[i].x - arr[j].x;
          let dy = arr[i].y - arr[j].y;
          const d = Math.hypot(dx, dy) || 0.01;
          const minD = arr[i].r + arr[j].r + 56;
          if (d < minD) {
            const push = (minD - d) * 0.5;
            dx /= d;
            dy /= d;
            arr[i].x += dx * push;
            arr[i].y += dy * push;
            arr[j].x -= dx * push;
            arr[j].y -= dy * push;
          }
        }
      }
      edges.forEach((e) => {
        const ia = idxMap[e.from];
        const ib = idxMap[e.to];
        if (ia === undefined || ib === undefined) return;
        const a = arr[ia];
        const b = arr[ib];
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const d = Math.hypot(dx, dy) || 1;
        if (d > 176) {
          const pull = (d - 176) * 0.02;
          a.x += (dx / d) * pull;
          a.y += (dy / d) * pull;
          b.x -= (dx / d) * pull;
          b.y -= (dy / d) * pull;
        }
      });
      arr.forEach((p) => {
        const an = anchors[p.faction || "其他"];
        p.x += (an.x - p.x) * 0.025;
        p.y += (an.y - p.y) * 0.025;
      });
    }

    const xs = arr.map((p) => p.x);
    const ys = arr.map((p) => p.y);
    const x0 = Math.min(...xs), x1 = Math.max(...xs);
    const y0 = Math.min(...ys), y1 = Math.max(...ys);
    const bw = Math.max(1, x1 - x0), bh = Math.max(1, y1 - y0);
    const s = Math.min(1.5, Math.min((W - 168) / bw, (H - 136) / bh));
    const ox = (W - bw * s) / 2, oy = (H - bh * s) / 2;
    arr.forEach((p) => {
      p.x = (p.x - x0) * s + ox;
      p.y = (p.y - y0) * s + oy;
    });
  }

  const byId = Object.fromEntries(arr.map((p) => [p.entity_id, p]));
  return { list: arr, byId, tierYs: null, arenaZones: false };
}

function cardEdge(p, tx, ty) {
  if (!p.cardW) return { x: p.x, y: p.y };
  const dx = tx - p.x;
  const dy = ty - p.y;
  if (!dx && !dy) return { x: p.x, y: p.y };
  const k = Math.min(p.cardW / 2 / Math.abs(dx || 1e-6), p.cardH / 2 / Math.abs(dy || 1e-6));
  if (k >= 1) return { x: p.x, y: p.y };
  return { x: p.x + dx * k, y: p.y + dy * k };
}

function placeLabelBox(placed, cx, cy, boxW, boxH) {
  const offsets = [0, -20, 20, -38, 38, -56, 56];
  for (const dy of offsets) {
    const y = Math.max(22, Math.min(H - 22, cy + dy));
    const x = Math.max(boxW / 2 + 12, Math.min(W - boxW / 2 - 12, cx));
    const hit = placed.some(
      (b) => Math.abs(b.x - x) < (b.w + boxW) * 0.48 && Math.abs(b.y - y) < (b.h + boxH) * 0.56
    );
    if (!hit) {
      placed.push({ x, y, w: boxW, h: boxH });
      return { x, y };
    }
  }
  placed.push({ x: cx, y: cy, w: boxW, h: boxH });
  return { x: cx, y: cy };
}

export function renderRelationsPage(container, workId) {
  container.className = "page-shell is-book-page";
  const work = store.getWork(workId);
  const rel = store.state.relations[workId];

  if (!work || !rel || !rel.nodes?.length) {
    container.innerHTML = `
      <div class="reader-workspace">
        <div class="empty card" style="width: 100%;">
          <span class="empty-icon"><i data-lucide="git-fork" class="ico-24"></i></span>
          <h2 class="empty-title">${escapeHtml(ZH_CN.empty.noRelationsTitle)}</h2>
          <p class="empty-desc">${escapeHtml(ZH_CN.empty.noRelationsDesc)}</p>
          <button type="button" class="btn btn-primary" id="btnRunRelationsNow">去任务页跑关系图</button>
        </div>
      </div>
    `;
    container.querySelector("#btnRunRelationsNow")?.addEventListener("click", async () => {
      try {
        await api.enqueueTask({ work_id: workId, stage_key: "graph" });
        showToast("已排入多幕关系图抽取任务");
        router.go("#/tasks");
      } catch (err) {
        showToast(err.user_hint || err.message, { kind: "warn" });
      }
    });
    if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
    return;
  }

  ensureWorkState(workId, rel);
  if (activeShuraIdx >= (rel.shura || []).length) activeShuraIdx = 0;

  const hasParallelInSeries = Boolean(
    work.series_id &&
      store.state.series.find((s) => s.series_id === work.series_id)?.members.some((m) => m.continuity_lane === "parallel")
  );
  const unresolvedIssues = (rel.check?.issues || []).filter((i) => !i.fixed);
  const thrillFilters = deriveThrillFilters(rel);
  const shuraList = rel.shura || [];
  const povNode = povNodeId ? rel.nodes.find((n) => n.entity_id === povNodeId) : null;

  container.innerHTML = `
    <div class="rel-toolbar">
      <div class="rel-bar-row">
        <!-- 幕次切换 -->
        <div class="segmented" role="tablist" aria-label="幕次切换">
          <button type="button" class="seg-btn ${currentAct === 0 ? "is-active" : ""}" data-act-no="0">全书总览</button>
          ${(rel.acts || [])
            .map(
              (a) => `
            <button type="button" class="seg-btn ${currentAct === a.act_no ? "is-active" : ""}" data-act-no="${a.act_no}">
              ${escapeHtml(a.name)}
            </button>
          `
            )
            .join("")}
        </div>

        <!-- 五视图切换（新增首推“爽点对局”视图） -->
        <div class="segmented" role="tablist" aria-label="图谱布局五视图">
          <button type="button" class="seg-btn ${viewMode === "thrill" ? "is-active" : ""}" data-rel-view="thrill">爽点对局</button>
          <button type="button" class="seg-btn ${viewMode === "cluster" ? "is-active" : ""}" data-rel-view="cluster">阵营视图</button>
          <button type="button" class="seg-btn ${viewMode === "tier" ? "is-active" : ""}" data-rel-view="tier">泳道视图</button>
          <button type="button" class="seg-btn ${viewMode === "radial" ? "is-active" : ""}" data-rel-view="radial">弦图视图</button>
          <button type="button" class="seg-btn ${viewMode === "journey" ? "is-active" : ""}" data-rel-view="journey">晋升路视图</button>
        </div>
      </div>

      <div class="rel-bar-row">
        <div class="hero-badges-row">
          ${
            shuraList.length > 0
              ? `<button type="button" class="btn ${shuraOn ? "btn-secondary" : "btn-outline"} btn-sm" id="btnToggleShura">
                  <i data-lucide="flame" class="ico-12" style="color: var(--amber);"></i>
                  <span>修罗场焦点（${shuraList.length}）</span>
                </button>`
              : ""
          }
          ${
            currentAct > 0
              ? `<button type="button" class="btn ${hideInherited ? "btn-secondary" : "btn-outline"} btn-sm" id="btnToggleInherited" title="隐藏从前幕延续且未发生反转的旧关系">
                  <span>只看本幕新爆点</span>
                </button>`
              : ""
          }
          ${
            povNode
              ? `<button type="button" class="btn btn-secondary btn-sm" id="btnClearPov" title="恢复默认视角">
                  <span>穿书视角：${escapeHtml(povNode.name)} ×</span>
                </button>`
              : ""
          }
          ${
            hasParallelInSeries
              ? `<button type="button" class="btn ${parallelDiffOn ? "btn-secondary" : "btn-outline"} btn-sm" id="btnToggleParallel">
                  <i data-lucide="git-branch" class="ico-12" style="color: var(--emerald);"></i>
                  <span>同人平行差异</span>
                </button>`
              : ""
          }
          ${
            viewMode === "cluster"
              ? `<button type="button" class="btn ${groupByFaction ? "btn-secondary" : "btn-outline"} btn-sm" id="btnToggleFactionGroup">
                  按阵营分组
                </button>`
              : ""
          }
        </div>

        <div class="hero-badges-row">
          <a class="btn btn-outline btn-sm" href="/panorama/${encodeURIComponent(workId)}" target="_top" rel="noopener" title="打开独立人物全景 · 分幕动态回放页">
            全景视觉
          </a>
          <input class="input" id="relSearchIn" value="${escapeHtml(searchKw)}" placeholder="搜姓名 / 外号（如小姨）…" style="width: 176px; height: 28px;" />
          <button type="button" class="btn btn-outline btn-sm" id="btnToggleCheck">
            <span>一致性校验</span>
            ${unresolvedIssues.length ? `<span class="badge badge-amber mono">${unresolvedIssues.length}</span>` : `<span class="badge badge-gold">通过</span>`}
          </button>
          <button type="button" class="btn btn-outline btn-sm" id="btnTogglePatch">
            增量补查（<span class="mono">${(rel.candidates || []).length}</span>）
          </button>
          <button type="button" class="btn btn-primary btn-sm" id="btnRerunGraph">
            重跑关系图
          </button>
        </div>
      </div>

      ${
        thrillFilters.length > 0
          ? `<div class="rel-thrill-bar" role="toolbar" aria-label="爽点与伦理张力雷达">
              <span class="rel-thrill-label">爽点雷达：</span>
              <button type="button" class="thrill-pill ${activeThrillKey === "" ? "is-active" : ""}" data-thrill-key="">
                全部（${rel.edges.length}）
              </button>
              ${thrillFilters
                .map(
                  (tf) => `
                <button type="button" class="thrill-pill cat-${escapeHtml(tf.category || "thrill")} ${activeThrillKey === tf.key ? "is-active" : ""}" data-thrill-key="${escapeHtml(tf.key)}">
                  <span>${escapeHtml(tf.label)}</span>
                  <span class="mono dim">${tf.count}</span>
                </button>
              `
                )
                .join("")}
            </div>`
          : ""
      }
    </div>

    <div class="rel-layout">
      <!-- 左侧 SVG 交互画布 -->
      <div class="rel-canvas-card">
        ${
          shuraOn && shuraList.length > 0
            ? `<div class="rel-shura-strip">
                ${shuraList
                  .map(
                    (sh, idx) => `
                  <button type="button" class="rel-shura-card ${idx === activeShuraIdx ? "is-active" : ""}" data-shura-idx="${idx}">
                    <div class="section-head">
                      <span class="badge badge-amber">#${idx + 1} ${escapeHtml((sh.label || "修罗场").split("（")[0])}</span>
                      <span class="mono" style="font-size: var(--fs-xs); color: var(--gold-light);">张力 ${Math.round((sh.score || 0.85) * 100)} 分</span>
                    </div>
                    <div class="serif" style="font-size: var(--fs-xs); color: var(--text-main);">
                      ${escapeHtml(sh.one_line_hook || sh.label || "")}
                    </div>
                  </button>
                `
                  )
                  .join("")}
              </div>`
            : ""
        }

        <div class="rel-canvas-stage">
          <svg id="relGraphSvg" class="rel-svg" viewBox="${viewBox.x} ${viewBox.y} ${viewBox.w} ${viewBox.h}"></svg>
        </div>

        <div class="rel-legend-bar">
          <div class="hero-badges-row" style="gap: var(--sp-3);">
            <span><i class="legend-dot" style="background: var(--rel-kinship);"></i> 亲缘准姻亲</span>
            <span><i class="legend-dot" style="background: var(--rel-ally);"></i> 同盟权属</span>
            <span><i class="legend-dot" style="background: var(--rel-romance);"></i> 婚恋红颜</span>
            <span><i class="legend-dot" style="background: var(--rel-rival);"></i> 苦主宿敌</span>
            <span><i class="legend-dot" style="background: var(--amber);"></i> 双轨虚线=地下背德隐情</span>
            ${parallelDiffOn ? `<span><i class="legend-dot" style="background: var(--rel-parallel);"></i> 平行差异边</span>` : ""}
          </div>
          <div class="hero-badges-row">
            <span class="dim">滚轮缩放 · 拖拽平移 · 箭头指向被主导/关联目标</span>
            <button type="button" class="btn btn-plain btn-sm" id="btnResetSvgZoom">复位视角</button>
          </div>
        </div>

        <div class="isolated-strip hidden" id="relIsolatedStrip"></div>
      </div>

      <!-- 右侧详情、校验、补查与扩展插槽面板 -->
      <aside class="rel-inspector" id="relInspector"></aside>
    </div>
  `;

  const svg = container.querySelector("#relGraphSvg");
  drawGraphSvg(svg, rel, workId, container);
  renderInspector(container.querySelector("#relInspector"), rel, workId, container);
  wireSvgZoomPan(svg);

  /* 控制条事件 */
  container.querySelectorAll("[data-act-no]").forEach((btn) => {
    btn.addEventListener("click", () => {
      currentAct = Number(btn.dataset.actNo) || 0;
      renderRelationsPage(container, workId);
    });
  });

  container.querySelectorAll("[data-rel-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      viewMode = btn.dataset.relView;
      userPickedView = true;
      viewBox = { x: 0, y: 0, w: W, h: H };
      renderRelationsPage(container, workId);
    });
  });

  container.querySelectorAll("[data-thrill-key]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const k = btn.dataset.thrillKey || "";
      activeThrillKey = activeThrillKey === k ? "" : k;
      if (activeThrillKey) shuraOn = false;
      renderRelationsPage(container, workId);
    });
  });

  container.querySelectorAll("[data-shura-idx]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeShuraIdx = Number(btn.dataset.shuraIdx) || 0;
      shuraOn = true;
      activeThrillKey = "";
      selectedNodeId = null;
      selectedEdgeId = null;
      const picked = rel.shura?.[activeShuraIdx];
      if (picked?.act_no && currentAct !== 0 && currentAct !== picked.act_no) {
        currentAct = picked.act_no;
      }
      renderRelationsPage(container, workId);
    });
  });

  container.querySelector("#btnToggleShura")?.addEventListener("click", () => {
    shuraOn = !shuraOn;
    if (shuraOn) activeThrillKey = "";
    renderRelationsPage(container, workId);
  });

  container.querySelector("#btnToggleInherited")?.addEventListener("click", () => {
    hideInherited = !hideInherited;
    renderRelationsPage(container, workId);
  });

  container.querySelector("#btnClearPov")?.addEventListener("click", () => {
    povNodeId = null;
    renderRelationsPage(container, workId);
  });

  container.querySelector("#btnToggleParallel")?.addEventListener("click", () => {
    parallelDiffOn = !parallelDiffOn;
    renderRelationsPage(container, workId);
  });

  container.querySelector("#btnToggleFactionGroup")?.addEventListener("click", () => {
    groupByFaction = !groupByFaction;
    renderRelationsPage(container, workId);
  });

  container.querySelector("#relSearchIn")?.addEventListener("input", (ev) => {
    searchKw = ev.target.value.trim();
    if (searchKw) {
      const kwLower = searchKw.toLowerCase();
      const hit = rel.nodes.find(
        (n) =>
          n.name.toLowerCase().includes(kwLower) ||
          (n.aliases || []).some((al) => String(al).toLowerCase().includes(kwLower)) ||
          String(n.role || "").toLowerCase().includes(kwLower)
      );
      if (hit) {
        selectedNodeId = hit.entity_id;
        selectedEdgeId = null;
      }
    }
    drawGraphSvg(svg, rel, workId, container);
    renderInspector(container.querySelector("#relInspector"), rel, workId, container);
  });

  container.querySelector("#btnToggleCheck")?.addEventListener("click", () => {
    showCheckPanel = !showCheckPanel;
    showPatchPanel = false;
    renderInspector(container.querySelector("#relInspector"), rel, workId, container);
  });

  container.querySelector("#btnTogglePatch")?.addEventListener("click", () => {
    showPatchPanel = !showPatchPanel;
    showCheckPanel = false;
    renderInspector(container.querySelector("#relInspector"), rel, workId, container);
  });

  container.querySelector("#btnRerunGraph")?.addEventListener("click", async () => {
    try {
      await api.enqueueTask({ work_id: workId, stage_key: "graph" });
      showToast(`已将《${work.title}》多幕关系图排入重算队列（自动去重）`);
    } catch (err) {
      showToast(err.user_hint || err.message, { kind: "warn" });
    }
  });

  container.querySelector("#btnResetSvgZoom")?.addEventListener("click", () => {
    viewBox = { x: 0, y: 0, w: W, h: H };
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  });

  if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
}

function drawGraphSvg(svg, rel, workId, pageContainer) {
  try {
    renderGraphSvg(svg, rel, workId, pageContainer);
  } catch (error) {
    console.error("人物关系图绘制失败", error);
    const notice = mkSvg("text", { x: W / 2, y: H / 2, "text-anchor": "middle", fill: "currentColor" });
    notice.textContent = "关系图未能显示，请切换上方视图重试。";
    svg.replaceChildren(notice);
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  }
}

function renderGraphSvg(svg, rel, workId, pageContainer) {
  while (svg.firstChild) svg.removeChild(svg.firstChild);

  const isolatedStrip = pageContainer.querySelector("#relIsolatedStrip");
  if (isolatedStrip) isolatedStrip.classList.add("hidden");

  if (viewMode === "journey") {
    drawJourneySvg(svg, rel, workId, pageContainer);
    return;
  }

  const factions = Array.from(new Set(rel.nodes.map((n) => n.faction || "其他")));
  const factionIdx = Object.fromEntries(factions.map((f, i) => [f, i]));
  const fFill = (f) => cssToken(`--palette-${(factionIdx[f || "其他"] || 0) % 8}`);
  const fEdge = (f) => cssToken(`--palette-${(factionIdx[f || "其他"] || 0) % 8}-edge`);

  const activeEdges = [];
  for (const e of rel.edges || []) {
    const ph = phaseForAct(e, currentAct);
    if (!ph) continue;
    if (currentAct > 0 && hideInherited && ph.inherited && !ph.flipped) continue;
    activeEdges.push({ ...e, activePhase: ph });
  }
  if (parallelDiffOn && rel.parallel_diff_edges?.length) {
    for (const pe of rel.parallel_diff_edges) {
      activeEdges.push({
        ...pe,
        activePhase: { act_no: currentAct || 1, short_label: pe.short_label, kind: "parallel", direction: "mutual", tension_score: 0.3, quote_ids: [] },
      });
    }
  }

  const degree = new Map();
  activeEdges.forEach((e) => {
    degree.set(e.from, (degree.get(e.from) || 0) + 1);
    degree.set(e.to, (degree.get(e.to) || 0) + 1);
  });
  const focalId = resolveFocalNodeId(rel, degree);
  const visible = rel.nodes.filter((n) => degree.has(n.entity_id) || n.entity_id === focalId);
  const isolated = rel.nodes.filter((n) => !degree.has(n.entity_id) && n.entity_id !== focalId);
  const { list: drawn, byId, tierYs, arenaZones } = computePositions(viewMode, visible, activeEdges, factionIdx, focalId);

  if (isolated.length && isolatedStrip) {
    isolatedStrip.classList.remove("hidden");
    isolatedStrip.innerHTML =
      `<span class="dim">本幕暂未连线人物：</span>` +
      isolated
        .map((n) => `<button type="button" class="isolated-chip" data-iso-node="${escapeHtml(n.entity_id)}">${escapeHtml(n.name)}</button>`)
        .join("");
    isolatedStrip.querySelectorAll("[data-iso-node]").forEach((b) => {
      b.addEventListener("click", () => {
        selectedNodeId = b.dataset.isoNode;
        selectedEdgeId = null;
        drawGraphSvg(svg, rel, workId, pageContainer);
        renderInspector(pageContainer.querySelector("#relInspector"), rel, workId, pageContainer);
      });
    });
  }

  const bg = mkSvg("rect", { x: 0, y: 0, width: W, height: H, fill: "transparent" });
  bg.addEventListener("click", () => {
    selectedNodeId = null;
    selectedEdgeId = null;
    drawGraphSvg(svg, rel, workId, pageContainer);
    renderInspector(pageContainer.querySelector("#relInspector"), rel, workId, pageContainer);
  });
  svg.appendChild(bg);
  if (!drawn.length) {
    const message = mkSvg("text", { x: W / 2, y: H / 2, "text-anchor": "middle", fill: "currentColor" });
    message.textContent = "当前范围没有可显示的关系。点击下方姓名可查看人物资料。";
    svg.appendChild(message);
  }

  /* 爽点对局视图：绘制四大战区微光引导标 */
  if (arenaZones) {
    svg.appendChild(
      mkSvg("circle", {
        cx: W * 0.50,
        cy: H * 0.52,
        r: 220,
        fill: "none",
        stroke: cssToken("--border-gold"),
        "stroke-dasharray": "4 8",
        "stroke-opacity": 0.45,
      })
    );
    const zoneCaptions = [
      { x: 56, y: 42, text: "◀ 苦主破防 · 宿敌处刑区", anchor: "start", col: cssToken("--rel-rival") },
      { x: W - 56, y: 42, text: "红颜沦陷 · 背德隐情区 ▶", anchor: "end", col: cssToken("--rel-romance") },
      { x: W * 0.50, y: 34, text: "▲ 辈分师门 · 权柄压制带", anchor: "middle", col: cssToken("--gold") },
      { x: W * 0.50, y: H - 18, text: "▼ 同盟护道 · 利益棋子带", anchor: "middle", col: cssToken("--rel-ally") },
    ];
    zoneCaptions.forEach((z) => {
      const zt = mkSvg("text", {
        x: z.x,
        y: z.y,
        "text-anchor": z.anchor,
        "font-size": 12,
        fill: z.col,
        "fill-opacity": 0.72,
      });
      zt.textContent = z.text;
      svg.appendChild(zt);
    });
  }

  /* 泳道视图分层参考线 */
  if (viewMode === "tier" && tierYs) {
    Object.entries(tierYs).forEach(([tIdx, gy]) => {
      svg.appendChild(
        mkSvg("line", {
          x1: 32,
          y1: gy,
          x2: W - 32,
          y2: gy,
          stroke: cssToken("--stroke-default"),
          "stroke-dasharray": "4 6",
        })
      );
      const label = mkSvg("text", { x: 36, y: gy - 34, "font-size": 12, fill: cssToken("--text-sub") });
      label.textContent = (rel.tier_names || ["主角核心", "核心圈层", "外围关联"])[Number(tIdx)] || `层级 ${Number(tIdx) + 1}`;
      svg.appendChild(label);
    });
  }

  const activeShura = shuraOn && rel.shura?.[activeShuraIdx] ? rel.shura[activeShuraIdx] : null;
  const shuraEdgeSet = new Set(activeShura?.edges || []);
  const shuraMemberSet = new Set(activeShura?.members || []);

  const thrillMatchedEdges = new Set();
  const thrillMatchedNodes = new Set();
  if (activeThrillKey) {
    activeEdges.forEach((e) => {
      if (edgeMatchesThrillFilter(e, e.activePhase, activeThrillKey)) {
        thrillMatchedEdges.add(e.relation_id);
        thrillMatchedNodes.add(e.from);
        thrillMatchedNodes.add(e.to);
      }
    });
  }

  /* 修罗场激活时绘制半透明三角/多边形结界底纹，一眼锁定伦理/截胡三角闭环 */
  if (activeShura && (activeShura.members || []).length >= 3) {
    const polyPts = activeShura.members
      .map((mid) => byId[mid])
      .filter(Boolean)
      .map((p) => `${p.x},${p.y}`);
    if (polyPts.length >= 3) {
      svg.appendChild(
        mkSvg("polygon", {
          points: polyPts.join(" "),
          fill: cssToken("--amber"),
          "fill-opacity": 0.08,
          stroke: cssToken("--amber"),
          "stroke-width": 1.4,
          "stroke-dasharray": "6 6",
          "stroke-opacity": 0.55,
        })
      );
    }
  }

  /* 绘制关系边 + 明暗双轨伴随线 + 压制箭头 + 防重叠双拼胶囊 */
  const linkLayer = mkSvg("g");
  const pillLayer = mkSvg("g");
  const placedBoxes = [];

  drawn.forEach((n) => {
    const nw = viewMode === "tier" && n.cardW ? n.cardW + 12 : n.r * 2 + 24;
    const nh = viewMode === "tier" && n.cardH ? n.cardH + 12 : n.r * 2 + 32;
    placedBoxes.push({ x: n.x, y: n.y, w: nw, h: nh });
  });

  activeEdges.forEach((e) => {
    const s = byId[e.from];
    const t = byId[e.to];
    if (!s || !t) return;

    let sx = s.x, sy = s.y, tx = t.x, ty = t.y;
    if (viewMode === "tier" && s.cardW) {
      const es = cardEdge(s, t.x, t.y);
      const et = cardEdge(t, s.x, s.y);
      sx = es.x; sy = es.y; tx = et.x; ty = et.y;
    }

    const mx = (sx + tx) / 2, my = (sy + ty) / 2;
    const dx = tx - sx, dy = ty - sy;
    const len = Math.hypot(dx, dy) || 1;
    const nx = -dy / len, ny = dx / len;

    let cx, cy;
    if (viewMode === "radial") {
      cx = W / 2;
      cy = H / 2;
    } else {
      const off = viewMode === "tier" && s.tier === t.tier ? -40 : 22;
      cx = mx + nx * off;
      cy = my + ny * off;
    }

    const ph = e.activePhase;
    const hasSecret = phaseHasSecret(ph);
    const isInheritedQuiet = currentAct > 0 && ph.inherited && !ph.flipped && !hasSecret;
    const isSelEdge = selectedEdgeId === e.relation_id;
    const isNeighbor = !selectedNodeId || e.from === selectedNodeId || e.to === selectedNodeId;
    const inShura = shuraEdgeSet.has(e.relation_id);
    const inThrill = thrillMatchedEdges.has(e.relation_id);

    let opacity = 0.86;
    if (activeShura) {
      opacity = inShura ? 0.98 : 0.14;
    } else if (activeThrillKey) {
      opacity = inThrill ? 0.98 : 0.14;
    } else if (selectedEdgeId) {
      opacity = isSelEdge ? 1 : 0.22;
    } else if (selectedNodeId) {
      opacity = isNeighbor ? 0.92 : 0.16;
    } else if (isInheritedQuiet) {
      opacity = 0.24;
    }

    const isHighlighted = isSelEdge || inShura || inThrill;
    const strokeCol = inShura || ph.tension === "taboo" ? cssToken("--amber") : kindColor(ph.kind);

    const selectThisEdge = (ev) => {
      ev.stopPropagation();
      selectedEdgeId = e.relation_id;
      selectedNodeId = null;
      drawGraphSvg(svg, rel, workId, pageContainer);
      renderInspector(pageContainer.querySelector("#relInspector"), rel, workId, pageContainer);
    };

    const pathD = `M ${sx} ${sy} Q ${cx} ${cy} ${tx} ${ty}`;
    const path = mkSvg("path", {
      d: pathD,
      fill: "none",
      stroke: strokeCol,
      "stroke-width": isHighlighted ? 3.2 : ph.flipped || hasSecret ? 2.4 : 1.6,
      "stroke-opacity": opacity,
      "stroke-dasharray": ["rival", "rivalry", "enemy", "parallel"].includes(ph.kind) ? "5 4" : "",
      style: "cursor: pointer;",
    });
    path.addEventListener("click", selectThisEdge);
    linkLayer.appendChild(path);

    /* 明暗双轨伴随线：存在地下隐情/背德标签时额外绘制一条平行粉紫/琥珀虚线轨 */
    if (hasSecret) {
      const secCx = cx + nx * 12;
      const secCy = cy + ny * 12;
      const secCol = ph.tension === "taboo" ? cssToken("--rel-romance") : cssToken("--purple");
      const secPath = mkSvg("path", {
        d: `M ${sx} ${sy} Q ${secCx} ${secCy} ${tx} ${ty}`,
        fill: "none",
        stroke: secCol,
        "stroke-width": isHighlighted ? 2.4 : 1.8,
        "stroke-opacity": Math.min(1, opacity + 0.08),
        "stroke-dasharray": "4 4",
        style: "cursor: pointer;",
      });
      secPath.addEventListener("click", selectThisEdge);
      linkLayer.appendChild(secPath);
    }

    /* 有向箭头：优先按 dominant（谁拿捏谁）或 direction 指示势能流向 */
    const arrowDir =
      ph.dominant === "from"
        ? "forward"
        : ph.dominant === "to"
        ? "reverse"
        : ph.direction;
    if (arrowDir === "forward" || arrowDir === "reverse") {
      const toEnd = arrowDir === "forward";
      const px = toEnd ? tx : sx;
      const py = toEnd ? ty : sy;
      const ux = px - cx;
      const uy = py - cy;
      const ul = Math.hypot(ux, uy) || 1;
      const padDist = viewMode === "tier" ? 5 : (toEnd ? t.r : s.r) + 5;
      const ex = px - (ux / ul) * padDist;
      const ey = py - (uy / ul) * padDist;
      const ang = Math.atan2(uy, ux);
      const tipL = 9, tipW = 0.42;
      linkLayer.appendChild(
        mkSvg("path", {
          d: `M ${ex} ${ey} L ${ex - tipL * Math.cos(ang - tipW)} ${ey - tipL * Math.sin(ang - tipW)} L ${ex - tipL * Math.cos(ang + tipW)} ${ey - tipL * Math.sin(ang + tipW)} Z`,
          fill: strokeCol,
          "fill-opacity": opacity,
        })
      );
    }

    /* 线上爽点胶囊标签（延续未变化老关系在非选中态自动隐藏文字，告别毛线球） */
    const hideLabel =
      (isInheritedQuiet && !isSelEdge && !(selectedNodeId && isNeighbor)) ||
      (activeShura && !inShura && !isSelEdge) ||
      (activeThrillKey && !inThrill && !isSelEdge);

    if (!hideLabel) {
      const midX = 0.25 * sx + 0.5 * cx + 0.25 * tx;
      const midY = 0.25 * sy + 0.5 * cy + 0.25 * ty;

      let displayText = ph.short_label || "";
      if (hasSecret && ph.secret_label) {
        const pubPart = (ph.public_label || ph.short_label || "表层").slice(0, 6);
        const secPart = ph.secret_label.slice(0, 6);
        displayText = pubPart !== secPart ? `明:${pubPart}｜暗:${secPart}` : `暗:${secPart}`;
      } else if (ph.flipped && ph.prev_label && ph.prev_label !== ph.short_label) {
        displayText = `${ph.prev_label.slice(0, 5)}→${ph.short_label.slice(0, 6)} ⚡`;
      } else if (ph.flipped) {
        displayText = `反转·${ph.short_label}`;
      }

      const estW = Math.max(56, Math.min(220, displayText.length * 11 + 18));
      const boxH = 22;
      const pos = placeLabelBox(placedBoxes, midX, midY, estW, boxH);

      const pillG = mkSvg("g", { style: "cursor: pointer;" });
      pillG.addEventListener("click", selectThisEdge);

      pillG.appendChild(
        mkSvg("rect", {
          x: pos.x - estW / 2,
          y: pos.y - boxH / 2,
          width: estW,
          height: boxH,
          rx: 11,
          fill: cssToken("--pill-bg"),
          "fill-opacity": Math.min(0.94, opacity + 0.12),
          stroke: hasSecret || ph.flipped || isHighlighted ? strokeCol : cssToken("--border-subtle"),
          "stroke-width": hasSecret || isHighlighted ? 1.4 : 1,
          "stroke-opacity": opacity,
        })
      );

      const lbl = mkSvg("text", {
        x: pos.x,
        y: pos.y + 1,
        "text-anchor": "middle",
        "dominant-baseline": "middle",
        "font-size": 11,
        fill: hasSecret || isHighlighted || ph.flipped ? cssToken("--gold-light") : cssToken("--text-sub"),
        "fill-opacity": Math.min(1, opacity + 0.12),
      });
      lbl.textContent = displayText;
      pillG.appendChild(lbl);
      pillLayer.appendChild(pillG);
    }
  });
  svg.appendChild(linkLayer);
  svg.appendChild(pillLayer);

  /* 绘制人物节点 */
  const nodeLayer = mkSvg("g");
  drawn.forEach((n) => {
    const isSel = selectedNodeId === n.entity_id;
    const isFocal = n.entity_id === focalId;
    const inShura = shuraMemberSet.has(n.entity_id);
    const inThrill = thrillMatchedNodes.has(n.entity_id);
    const isDimmed =
      (activeShura && !inShura && !isSel) ||
      (activeThrillKey && !inThrill && !isSel);

    const g = mkSvg("g", {
      style: "cursor: pointer;",
      opacity: isDimmed ? "0.22" : "1",
    });
    g.addEventListener("click", (ev) => {
      ev.stopPropagation();
      selectedNodeId = selectedNodeId === n.entity_id ? null : n.entity_id;
      selectedEdgeId = null;
      drawGraphSvg(svg, rel, workId, pageContainer);
      renderInspector(pageContainer.querySelector("#relInspector"), rel, workId, pageContainer);
    });

    if (viewMode === "tier" && n.cardW) {
      const hw = n.cardW / 2, hh = n.cardH / 2;
      if (isSel || inShura || inThrill || isFocal) {
        g.appendChild(
          mkSvg("rect", {
            x: n.x - hw - 4,
            y: n.y - hh - 4,
            width: n.cardW + 8,
            height: n.cardH + 8,
            rx: 12,
            fill: "none",
            stroke: inShura || inThrill ? cssToken("--amber") : cssToken("--gold"),
            "stroke-width": 2,
          })
        );
      }
      g.appendChild(
        mkSvg("rect", {
          x: n.x - hw,
          y: n.y - hh,
          width: n.cardW,
          height: n.cardH,
          rx: 10,
          fill: fFill(n.faction),
          stroke: isFocal ? cssToken("--gold") : fEdge(n.faction),
          "stroke-width": isFocal ? 2.2 : 1.5,
        })
      );
      const t1 = mkSvg("text", {
        x: n.x,
        y: n.y - 7,
        "text-anchor": "middle",
        "dominant-baseline": "middle",
        "font-size": 14,
        fill: cssToken("--text-main"),
        style: "font-family: var(--font-content); font-weight: 700;",
      });
      t1.textContent = n.name;
      g.appendChild(t1);

      const t2 = mkSvg("text", {
        x: n.x,
        y: n.y + 12,
        "text-anchor": "middle",
        "dominant-baseline": "middle",
        "font-size": 11,
        fill: cssToken("--text-sub"),
      });
      t2.textContent = (n.status_badge || n.public_role || n.role || n.faction || "").slice(0, 11);
      g.appendChild(t2);
    } else {
      if (isSel || inShura || inThrill || isFocal) {
        g.appendChild(
          mkSvg("circle", {
            cx: n.x,
            cy: n.y,
            r: n.r + 7,
            fill: "none",
            stroke: inShura || inThrill ? cssToken("--amber") : cssToken("--gold"),
            "stroke-width": isFocal ? 2.5 : 2.2,
            "stroke-dasharray": n.arenaZone === "taboo_upper_right" ? "4 3" : "",
          })
        );
      }
      g.appendChild(
        mkSvg("circle", {
          cx: n.x,
          cy: n.y,
          r: n.r,
          fill: fFill(n.faction),
          stroke: isFocal ? cssToken("--gold-light") : fEdge(n.faction),
          "stroke-width": isFocal ? 2.4 : 1.8,
        })
      );

      if (isFocal) {
        const crown = mkSvg("text", {
          x: n.x,
          y: n.y + 1,
          "text-anchor": "middle",
          "dominant-baseline": "middle",
          "font-size": 11,
          fill: cssToken("--gold-light"),
        });
        crown.textContent = povNodeId ? "视角" : n.role_tier === "protagonist" ? "主角" : "关系中心";
        g.appendChild(crown);
      }

      let lx = n.x;
      let ly = n.y + n.r + 17;
      let anchor = "middle";
      if (viewMode === "radial") {
        const cos = Math.cos(n.angle), sin = Math.sin(n.angle);
        lx = n.x + cos * (n.r + 14);
        ly = n.y + sin * (n.r + 14) + 4;
        anchor = cos > 0.22 ? "start" : cos < -0.22 ? "end" : "middle";
      }
      const nm = mkSvg("text", {
        x: lx,
        y: ly,
        "text-anchor": anchor,
        "font-size": isFocal ? 16 : 14,
        fill: isFocal ? cssToken("--gold-light") : cssToken("--text-main"),
        "paint-order": "stroke",
        stroke: cssToken("--bg-deep"),
        "stroke-width": 3,
        style: "font-family: var(--font-content); font-weight: 700;",
      });
      nm.textContent = n.name;
      g.appendChild(nm);

      const subBadge = n.status_badge || (n.aliases?.length ? `（${n.aliases[0]}）` : "");
      if (subBadge && viewMode === "thrill") {
        const sb = mkSvg("text", {
          x: lx,
          y: ly + 15,
          "text-anchor": anchor,
          "font-size": 10,
          fill: cssToken("--text-sub"),
          "paint-order": "stroke",
          stroke: cssToken("--bg-deep"),
          "stroke-width": 3,
        });
        sb.textContent = subBadge.slice(0, 12);
        g.appendChild(sb);
      }
    }
    nodeLayer.appendChild(g);
  });
  svg.appendChild(nodeLayer);
}

/* 第 5 视图：主角晋升路 */
function drawJourneySvg(svg, rel, workId, pageContainer) {
  const hasProtagonist = rel.nodes.some((node) => node.role_tier === "protagonist");
  const journey = hasProtagonist ? rel.protagonist_journey || [] : [];
  if (!journey.length) {
    const t = mkSvg("text", { x: W / 2, y: H / 2, "text-anchor": "middle", "font-size": 15, fill: cssToken("--text-sub") });
    t.textContent = hasProtagonist ? "尚未生成主角的经历。" : "这本书尚未标明主角。";
    svg.appendChild(t);
    return;
  }
  if (journeyIdx >= journey.length) journeyIdx = 0;
  const step = journey[journeyIdx];

  const head = mkSvg("text", { x: 36, y: 36, "font-size": 13, fill: cssToken("--text-sub") });
  head.textContent = `纵向：${rel.protagonist || "主角"}的权势与境遇沉浮轨迹（点击节点切换站点）`;
  svg.appendChild(head);

  [120, 190, 260].forEach((gy) => {
    svg.appendChild(mkSvg("line", { x1: 36, y1: gy, x2: W - 36, y2: gy, stroke: cssToken("--stroke-default"), "stroke-dasharray": "3 6" }));
  });

  const padX = 100;
  const spanW = W - padX * 2;
  const pts = journey.map((st, idx) => ({
    x: journey.length === 1 ? W / 2 : padX + (idx / (journey.length - 1)) * spanW,
    y: 260 - (((st.level || 5) - 1) / 9) * 140,
    st,
    idx,
  }));

  svg.appendChild(
    mkSvg("polyline", {
      points: pts.map((p) => `${p.x},${p.y}`).join(" "),
      fill: "none",
      stroke: cssToken("--gold"),
      "stroke-width": 2.5,
    })
  );

  pts.forEach((p) => {
    const isCur = p.idx === journeyIdx;
    const g = mkSvg("g", { style: "cursor: pointer;" });
    g.addEventListener("click", () => {
      journeyIdx = p.idx;
      drawGraphSvg(svg, rel, workId, pageContainer);
      renderInspector(pageContainer.querySelector("#relInspector"), rel, workId, pageContainer);
    });
    if (isCur) {
      g.appendChild(mkSvg("circle", { cx: p.x, cy: p.y, r: 16, fill: "none", stroke: cssToken("--gold"), "stroke-width": 2 }));
    }
    g.appendChild(
      mkSvg("circle", {
        cx: p.x,
        cy: p.y,
        r: isCur ? 9 : 7,
        fill: isCur ? cssToken("--gold-light") : cssToken("--bg-modal"),
        stroke: cssToken("--gold"),
        "stroke-width": 2,
      })
    );
    const lbl = mkSvg("text", {
      x: p.x,
      y: p.y + 28,
      "text-anchor": "middle",
      "font-size": 14,
      fill: isCur ? cssToken("--gold-light") : cssToken("--text-sub"),
      style: "font-family: var(--font-content); font-weight: 700;",
    });
    lbl.textContent = `第 ${p.idx + 1} 站 · ${p.st.rank_short}`;
    g.appendChild(lbl);
    svg.appendChild(g);
  });

  const cx = 340, cy = 388, cw = 240, ch = 80;
  svg.appendChild(
    mkSvg("rect", {
      x: cx,
      y: cy,
      width: cw,
      height: ch,
      rx: 40,
      fill: cssToken("--accent-container"),
      stroke: cssToken("--gold"),
      "stroke-width": 1.8,
    })
  );
  const pName = mkSvg("text", {
    x: cx + cw / 2,
    y: cy + 32,
    "text-anchor": "middle",
    "font-size": 16,
    fill: cssToken("--text-main"),
    style: "font-family: var(--font-content); font-weight: 700;",
  });
  pName.textContent = `${rel.protagonist} · ${step.rank_short}`;
  svg.appendChild(pName);

  const pSub = mkSvg("text", { x: cx + cw / 2, y: cy + 54, "text-anchor": "middle", "font-size": 12, fill: cssToken("--text-sub") });
  pSub.textContent = step.event_title;
  svg.appendChild(pSub);

  const drawSide = (list, isLeft) => {
    (list || []).forEach((act, idx) => {
      const cardW = 244, cardH = 60;
      const cardX = isLeft ? 44 : W - 44 - cardW;
      const cardY = 360 + idx * 76;
      const sx = isLeft ? cardX + cardW : cx + cw;
      const sy = isLeft ? cardY + cardH / 2 : cy + ch / 2;
      const tx = isLeft ? cx : cardX;
      const ty = isLeft ? cy + ch / 2 : cardY + cardH / 2;
      const col = isLeft ? cssToken("--rel-ally") : cssToken("--rel-rival");

      svg.appendChild(
        mkSvg("path", {
          d: `M ${sx} ${sy} Q ${(sx + tx) / 2} ${(sy + ty) / 2} ${tx} ${ty}`,
          fill: "none",
          stroke: col,
          "stroke-width": 2,
          "stroke-dasharray": isLeft ? "" : "5 4",
        })
      );
      svg.appendChild(
        mkSvg("rect", {
          x: cardX,
          y: cardY,
          width: cardW,
          height: cardH,
          rx: 28,
          fill: cssToken("--surface-1"),
          stroke: col,
          "stroke-width": 1.4,
        })
      );
      const nt = mkSvg("text", {
        x: cardX + cardW / 2,
        y: cardY + 24,
        "text-anchor": "middle",
        "font-size": 14,
        fill: cssToken("--text-main"),
        style: "font-family: var(--font-content); font-weight: 700;",
      });
      nt.textContent = `${isLeft ? "羁绊 · " : "对手 · "}${act.name}`;
      svg.appendChild(nt);

      const desc = mkSvg("text", { x: cardX + cardW / 2, y: cardY + 44, "text-anchor": "middle", "font-size": 11, fill: cssToken("--text-sub") });
      desc.textContent = (act.note || "").slice(0, 18);
      svg.appendChild(desc);
    });
  };
  drawSide(step.allies, true);
  drawSide(step.rivals, false);
}

function renderTagChipsHtml(ph, nFromName, nToName) {
  const tags = (ph.tags || []).filter((t) => t && t.label);
  const tensionInfo = TENSION_BADGE_MAP[ph.tension];
  if (!tags.length && !tensionInfo) return "";

  const tensionChip = tensionInfo
    ? `<span class="rel-tag-chip dim-thrill" title="${escapeHtml(tensionInfo.desc)}">🔥 ${escapeHtml(tensionInfo.text)}</span>`
    : "";

  const chips = tags
    .map((tg) => {
      const dim = ["kin", "social", "bond", "thrill"].includes(tg.dim) ? tg.dim : "social";
      const dirArrow =
        tg.dir === "s2t"
          ? ` (${nFromName}→${nToName})`
          : tg.dir === "t2s"
          ? ` (${nToName}→${nFromName})`
          : "";
      const secMark = tg.vis === "sec" ? "·暗" : "";
      return `<span class="rel-tag-chip dim-${dim}" title="${escapeHtml(DIM_NAME_MAP[dim] || "维度")}${escapeHtml(dirArrow)}">${escapeHtml(tg.label)}${escapeHtml(secMark)}</span>`;
    })
    .join("");

  return `<div class="rel-tag-row">${tensionChip}${chips}</div>`;
}

function renderInspector(panel, rel, workId, pageContainer) {
  if (!panel) return;
  const quoteMetaMap = rel.quote_meta || {};

  if (showCheckPanel) {
    const issues = rel.check?.issues || [];
    const hasSafe = issues.some((i) => i.is_safe_fix && !i.fixed);
    panel.innerHTML = `
      <div class="section-head">
        <div>
          <span class="section-eyebrow">GRAPH CONSISTENCY CHECK</span>
          <h3 class="serif" style="font-size: var(--fs-h3);">一致性校验报告</h3>
        </div>
        <span class="badge badge-gold mono">引文覆盖 ${Math.round((rel.check?.evidence_coverage || 0.95) * 100)}%</span>
      </div>
      ${
        issues.length === 0
          ? `<p class="section-sub">全部关系边方向与对称性校验通过，无异常项。</p>`
          : issues
              .map(
                (iss) => `
            <div class="card-inset" style="border-left: 3px solid ${iss.fixed ? "var(--gold)" : iss.is_safe_fix ? "var(--amber)" : "var(--red)"};">
              <div class="hero-badges-row" style="margin-bottom: var(--sp-1);">
                <span class="badge ${iss.fixed ? "badge-gold" : iss.is_safe_fix ? "badge-amber" : ""}">
                  ${iss.fixed ? "已修复" : iss.is_safe_fix ? "可安全自动补齐" : "建议人工复核"}
                </span>
                <span class="mono dim">${escapeHtml(iss.code)}</span>
              </div>
              <p class="section-sub" style="color: var(--text-main);">${escapeHtml(iss.message)}</p>
            </div>
          `
              )
              .join("")
      }
      ${hasSafe ? `<button type="button" class="btn btn-secondary" id="btnApplySafeFixes">一键修掉安全项（可撤销）</button>` : ""}
    `;
    panel.querySelector("#btnApplySafeFixes")?.addEventListener("click", async () => {
      const res = await api.applySafeRelationFixes(workId);
      showToast(`已自动补齐 ${res.fixed} 项安全对称关系，操作记录可撤销`);
      renderRelationsPage(pageContainer, workId);
    });
    return;
  }

  if (showPatchPanel) {
    const cands = rel.candidates || [];
    panel.innerHTML = `
      <div>
        <span class="section-eyebrow">INCREMENTAL LINK PATCH</span>
        <h3 class="serif" style="font-size: var(--fs-h3);">增量补查候选人物对</h3>
        <p class="section-sub">以下核心人物在故事脉络中同框但尚无显式连线，勾选后只增量补边。</p>
      </div>
      ${
        cands.length === 0
          ? `<p class="section-sub">当前无遗漏同框候选对。</p>`
          : `
        <div style="display: flex; flex-direction: column; gap: var(--sp-2);">
          ${cands
            .map(
              (c) => `
            <label class="card-inset" style="cursor: pointer; display: flex; gap: var(--sp-2); align-items: flex-start;">
              <input type="checkbox" checked value="${escapeHtml(c.pair_id)}" data-patch-pair />
              <div>
                <strong class="serif">${escapeHtml(c.from_name)} ↔ ${escapeHtml(c.to_name)}</strong>
                <div class="dim mono" style="font-size: var(--fs-xs);">同框切片：第 ${c.chunks.map((x) => x + 1).join("、")} 片</div>
                <p class="section-sub">${escapeHtml(c.context)}</p>
              </div>
            </label>
          `
            )
            .join("")}
          <button type="button" class="btn btn-secondary" id="btnSubmitLinkPatch">提交增量补查任务</button>
        </div>
      `
      }
    `;
    panel.querySelector("#btnSubmitLinkPatch")?.addEventListener("click", async () => {
      const picked = panel.querySelectorAll("[data-patch-pair]:checked");
      if (!picked.length) return;
      await api.enqueueTask({ work_id: workId, stage_key: "graph" });
      showPatchPanel = false;
      showToast(`已提交 ${picked.length} 组人物对增量补查任务`);
      renderInspector(panel, rel, workId, pageContainer);
    });
    return;
  }

  /* 选中某条关系边：展示明暗双轨对照、四维标签、分幕反转与真实引文预览 */
  if (selectedEdgeId) {
    const edge = rel.edges.find((e) => e.relation_id === selectedEdgeId);
    if (edge) {
      const nFrom = rel.nodes.find((n) => n.entity_id === edge.from);
      const nTo = rel.nodes.find((n) => n.entity_id === edge.to);
      const fromName = nFrom?.name || "";
      const toName = nTo?.name || "";
      panel.innerHTML = `
        <div>
          <span class="section-eyebrow">SHUANGDIAN RELATION EVOLUTION</span>
          <h3 class="serif" style="font-size: var(--fs-h2);">${escapeHtml(fromName)} ↔ ${escapeHtml(toName)}</h3>
        </div>
        <div style="display: flex; flex-direction: column; gap: var(--sp-3);">
          ${edge.phases
            .filter((ph) => !ph.inherited || edge.phases.length === 1)
            .map((ph) => {
              const domText =
                ph.dominant === "from"
                  ? `${fromName} 主导/拿捏 ${toName}`
                  : ph.dominant === "to"
                  ? `${toName} 主导/拿捏 ${fromName}`
                  : ph.direction === "forward"
                  ? `${fromName} → ${toName}`
                  : ph.direction === "reverse"
                  ? `${toName} → ${fromName}`
                  : "双向拉扯";

              const hasDual = Boolean(ph.secret_label && ph.secret_label.trim());
              const dualHtml = hasDual
                ? `<div class="rel-dual-track-box">
                    <div class="rel-track-cell">
                      <div class="dim">台面公开身份</div>
                      <strong class="serif">${escapeHtml(ph.public_label || ph.short_label)}</strong>
                    </div>
                    <div class="rel-track-cell is-secret">
                      <div style="color: var(--amber);">私下暗线隐情</div>
                      <strong class="serif" style="color: var(--gold-light);">${escapeHtml(ph.secret_label)}</strong>
                    </div>
                  </div>`
                : "";

              const quotesHtml = (ph.quote_ids || [])
                .map((qid) => {
                  const qm = quoteMetaMap[qid];
                  const chunkNo = qm ? qm.chunk_idx : (edge.first_chunk_idx || 0);
                  const snippet = qm?.snippet || "";
                  return `
                    <div class="rel-quote-preview">
                      ${snippet ? `<div>“${escapeHtml(snippet)}”</div>` : ""}
                      <div class="section-head">
                        <span class="dim mono">第 ${chunkNo + 1} 片原句锚点</span>
                        <button type="button" class="quote-anchor" data-jump-read-quote="${escapeHtml(qid)}" data-jump-chunk="${chunkNo}">
                          跳至原文 ${escapeHtml(qid.slice(0, 10))}
                        </button>
                      </div>
                    </div>
                  `;
                })
                .join("");

              return `
                <div class="card-inset" style="${ph.tension === "taboo" ? "border-color: var(--amber);" : ""}">
                  <div class="section-head">
                    <span class="badge ${ph.flipped || hasDual ? "badge-amber" : "badge-gold"}">
                      第 ${ph.act_no} 幕 · ${escapeHtml(ph.flipped && ph.prev_label ? `${ph.prev_label} → ${ph.short_label} ⚡` : ph.short_label)}
                    </span>
                    <span class="mono dim" style="font-size: var(--fs-xs);">张力 ${Math.round((ph.tension_score || 0.5) * 100)} 分</span>
                  </div>
                  ${dualHtml}
                  ${renderTagChipsHtml(ph, fromName, toName)}
                  <div class="dim" style="font-size: var(--fs-xs); margin-top: var(--sp-2);">
                    势能主导：${escapeHtml(domText)}
                  </div>
                  ${quotesHtml}
                </div>
              `;
            })
            .join("")}
        </div>
        <button type="button" class="btn btn-secondary btn-sm" id="btnPatchThisEdge">请写作助手重核这条关系</button>
      `;
      panel.querySelectorAll("[data-jump-read-quote]").forEach((b) => {
        b.addEventListener("click", () => {
          const chunkIdx = Number(b.dataset.jumpChunk) || 0;
          router.go(`#/work/${encodeURIComponent(workId)}/read?chunk=${chunkIdx}&quote=${encodeURIComponent(b.dataset.jumpReadQuote)}`);
        });
      });
      panel.querySelector("#btnPatchThisEdge")?.addEventListener("click", async () => {
        await api.enqueueTask({ work_id: workId, stage_key: "graph" });
        showToast("已建立关系重核任务");
      });
      return;
    }
  }

  /* 选中某个人物节点：支持“穿书第一视角”沙盘切换 + 外号展示 + 四维关联边 */
  if (selectedNodeId) {
    const node = rel.nodes.find((n) => n.entity_id === selectedNodeId);
    if (node) {
      const myEdges = rel.edges.filter((e) => e.from === node.entity_id || e.to === node.entity_id);
      const isCurrentPov = povNodeId === node.entity_id;
      const aliasBadges = (node.aliases || [])
        .slice(0, 6)
        .map((al) => `<span class="rel-tag-chip dim-kin">${escapeHtml(al)}</span>`)
        .join("");

      panel.innerHTML = `
        <div>
          <span class="section-eyebrow">CHARACTER SHUANGDIAN DOSSIER</span>
          <div class="section-head">
            <h3 class="serif" style="font-size: var(--fs-h2);">${escapeHtml(node.name)}</h3>
            <span class="badge badge-gold">${escapeHtml(node.faction || "独立")}</span>
          </div>
          ${aliasBadges ? `<div class="rel-tag-row">${aliasBadges}</div>` : ""}
          <p class="section-sub" style="margin-top: var(--sp-2);">
            ${escapeHtml(node.public_role || node.role || "")} · 初登场第 ${(node.first_chunk_idx || 0) + 1} 片
          </p>
          ${
            node.secret_role
              ? `<div class="rel-track-cell is-secret" style="margin-top: var(--sp-2);">
                  <span style="color: var(--amber);">隐藏底牌 / 处境：</span>
                  <span style="color: var(--gold-light);">${escapeHtml(node.secret_role)}</span>
                </div>`
              : ""
          }
        </div>
        <div class="hero-badges-row">
          <button type="button" class="btn ${isCurrentPov ? "btn-primary" : "btn-secondary"} btn-sm" id="btnSetPovNode">
            <span>${isCurrentPov ? "退出 TA 的穿书视角" : "以 TA 穿书第一视角看利害"}</span>
          </button>
          <button type="button" class="btn btn-outline btn-sm" id="btnJumpPersonPage">
            <span>去人物页</span>
          </button>
        </div>
        <div style="display: flex; flex-direction: column; gap: var(--sp-2);">
          <strong style="font-size: var(--fs-xs); color: var(--gold);">人际爽点利害网（<span class="mono">${myEdges.length} 条</span>）</strong>
          ${myEdges
            .map((e) => {
              const otherId = e.from === node.entity_id ? e.to : e.from;
              const other = rel.nodes.find((n) => n.entity_id === otherId);
              const ph = phaseForAct(e, currentAct) || e.phases[e.phases.length - 1];
              const hasDual = Boolean(ph?.secret_label);
              return `
                <button type="button" class="card-inset" data-pick-edge="${escapeHtml(e.relation_id)}" style="text-align: left;">
                  <div class="section-head">
                    <strong class="serif">${escapeHtml(other?.name || "")}</strong>
                    <span class="badge ${hasDual || ph?.tension === "taboo" ? "badge-amber" : ""}">
                      ${escapeHtml(hasDual ? `明:${ph.public_label || ph.short_label}｜暗:${ph.secret_label}` : ph?.short_label || "")}
                    </span>
                  </div>
                  ${ph ? renderTagChipsHtml(ph, rel.nodes.find((x) => x.entity_id === e.from)?.name || "", rel.nodes.find((x) => x.entity_id === e.to)?.name || "") : ""}
                </button>
              `;
            })
            .join("")}
        </div>
      `;
      panel.querySelector("#btnSetPovNode")?.addEventListener("click", () => {
        povNodeId = isCurrentPov ? null : node.entity_id;
        viewMode = "thrill";
        renderRelationsPage(pageContainer, workId);
      });
      panel.querySelector("#btnJumpPersonPage")?.addEventListener("click", () => {
        router.go(`#/work/${encodeURIComponent(workId)}/persons?entity=${encodeURIComponent(node.entity_id)}`);
      });
      panel.querySelectorAll("[data-pick-edge]").forEach((b) => {
        b.addEventListener("click", () => {
          selectedEdgeId = b.dataset.pickEdge;
          selectedNodeId = null;
          drawGraphSvg(pageContainer.querySelector("#relGraphSvg"), rel, workId, pageContainer);
          renderInspector(panel, rel, workId, pageContainer);
        });
      });
      if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
      return;
    }
  }

  /* 默认全局爽点总览 + 所有修罗场清单卡片 */
  const shuraCardsHtml = (rel.shura || [])
    .map(
      (sh, idx) => `
      <button type="button" class="card-inset" data-side-shura="${idx}" style="text-align: left; border-color: ${shuraOn && idx === activeShuraIdx ? "var(--amber)" : "var(--border-subtle)"};">
        <div class="section-head">
          <span class="badge badge-amber">修罗场 #${idx + 1}</span>
          <span class="mono" style="font-size: var(--fs-xs);">张力 ${Math.round((sh.score || 0.85) * 100)} 分</span>
        </div>
        <strong class="serif" style="display: block; margin-top: var(--sp-1); font-size: var(--fs-sm);">${escapeHtml(sh.label)}</strong>
        ${sh.one_line_hook ? `<p class="section-sub" style="margin-top: var(--sp-1); color: var(--gold-light);">${escapeHtml(sh.one_line_hook)}</p>` : ""}
      </button>
    `
    )
    .join("");

  panel.innerHTML = `
    <div>
      <span class="section-eyebrow">SHUANGDIAN GRAPH OVERVIEW</span>
      <h3 class="serif" style="font-size: var(--fs-h2);">《${escapeHtml(store.getWork(workId)?.title || "")}》人际爽点谱</h3>
      <p class="section-sub">
        共 <strong class="mono">${rel.nodes.length} 位</strong>人物 ·
        <strong class="mono">${(rel.acts || []).length} 幕</strong>演进 ·
        <strong class="mono">${rel.edges.length} 条</strong>关系边 ·
        <strong class="mono">${(rel.shura || []).length} 处</strong>修罗场爆点
      </p>
    </div>
    ${
      shuraCardsHtml
        ? `<div style="display: flex; flex-direction: column; gap: var(--sp-2);">
            <strong style="font-size: var(--fs-xs); color: var(--amber);">核心戏剧爽点与伦理修罗场（点击聚光定位）</strong>
            ${shuraCardsHtml}
          </div>`
        : `<div class="card-inset dim" style="font-size: var(--fs-xs);">点击画布中的任意人物或双轨连线，可查看台面/私下双重关系、四维爽点标签与原句引文。</div>`
    }
    <div data-slot="relation.inspector.panels" data-target-kind="work" data-target-id="${escapeHtml(workId)}"></div>
  `;
  panel.querySelectorAll("[data-side-shura]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeShuraIdx = Number(btn.dataset.sideShura) || 0;
      shuraOn = true;
      activeThrillKey = "";
      renderRelationsPage(pageContainer, workId);
    });
  });
  slots.mountAllSlots(panel);
}

function wireSvgZoomPan(svg) {
  if (zoomPanAbort) {
    zoomPanAbort.abort();
  }
  zoomPanAbort = new AbortController();
  const { signal } = zoomPanAbort;

  let dragging = false;
  let sx = 0, sy = 0, vx = 0, vy = 0;

  svg.addEventListener(
    "wheel",
    (ev) => {
      ev.preventDefault();
      const factor = ev.deltaY < 0 ? 1.14 : 1 / 1.14;
      const nw = Math.max(320, Math.min(W, viewBox.w / factor));
      const nh = (nw * H) / W;
      viewBox.x = Math.max(0, Math.min(W - nw, viewBox.x + (viewBox.w - nw) / 2));
      viewBox.y = Math.max(0, Math.min(H - nh, viewBox.y + (viewBox.h - nh) / 2));
      viewBox.w = nw;
      viewBox.h = nh;
      svg.setAttribute("viewBox", `${viewBox.x} ${viewBox.y} ${viewBox.w} ${viewBox.h}`);
    },
    { passive: false, signal }
  );

  svg.addEventListener(
    "mousedown",
    (ev) => {
      if (ev.button !== 0) return;
      dragging = true;
      sx = ev.clientX;
      sy = ev.clientY;
      vx = viewBox.x;
      vy = viewBox.y;
    },
    { signal }
  );

  window.addEventListener(
    "mousemove",
    (ev) => {
      if (!dragging) return;
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const dx = (ev.clientX - sx) * (viewBox.w / rect.width);
      const dy = (ev.clientY - sy) * (viewBox.h / rect.height);
      viewBox.x = Math.max(0, Math.min(W - viewBox.w, vx - dx));
      viewBox.y = Math.max(0, Math.min(H - viewBox.h, vy - dy));
      svg.setAttribute("viewBox", `${viewBox.x} ${viewBox.y} ${viewBox.w} ${viewBox.h}`);
    },
    { signal }
  );

  window.addEventListener(
    "mouseup",
    () => {
      dragging = false;
    },
    { signal }
  );

  svg.addEventListener(
    "dblclick",
    () => {
      viewBox = { x: 0, y: 0, w: W, h: H };
      svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    },
    { signal }
  );
}
