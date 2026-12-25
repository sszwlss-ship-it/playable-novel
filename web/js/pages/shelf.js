/* ==========================================================================
   shelf.js —— 书架首页（06_页面与交互.md §二 / AC-17 严格区块顺序 & 百书防爆屏加固）
   --------------------------------------------------------------------------
   区块顺序与 0.7.2 index.html 100% 一致：
   巨幕 Hero → 液态筛选与排序船坞 → 待裁定候选 → 作品家族入口（智能折叠防撑爆） →
   空态/无匹配态 → 标签驱动推荐轨（保留巨型镂空数字） → 16:9 主书架网格（分页加载 + 单主按钮规范）
   ========================================================================== */

import { store } from "../core/store.js";
import { api } from "../core/api-client.js";
import { router } from "../core/router.js";
import { bus } from "../core/events.js";
import { slots } from "../core/slot-registry.js";
import { renderMiniStageBar } from "../components/stage-bar.js";
import { showToast } from "../components/toast.js";
import {
  openImportModal,
  openEditBookModal,
  openTagEditModal,
  openConfirmModal,
  openSeriesDrawer,
} from "../components/modals.js";
import { ZH_CN, escapeHtml, formatChars, formatPct } from "../i18n/zh-CN.js";

let heroIndex = 0;
let heroTimer = null;
let openMoreWorkId = null;
let showAllFamilies = false;
let shelfPageLimit = 24;
let _shelfRenderSeq = 0;
let _reclusterUi = null;
let _reclusterTick = null;

function renderReclusterPanel() {
  if (!_reclusterUi) return "";
  const u = _reclusterUi;
  if (u.running) {
    const sec = Math.max(0, Math.round((Date.now() - u.startedAt) / 1000));
    return `
      <div class="card-inset process-panel" id="shelfReclusterPanel" aria-live="polite">
        <div class="hero-badges-row">
          <span class="btn-spinner"></span>
          <strong>本地分类助手正在扫描书架并归并书系…</strong>
          <span class="mono dim" id="shelfReclusterElapsed">已用时 ${sec} 秒</span>
        </div>
        <div class="section-sub">正在逐本比对书名、作者与文本指纹，预计十几秒；期间可继续浏览其他页面。</div>
      </div>`;
  }
  if (u.error) {
    return `
      <div class="card-inset process-panel is-failed" id="shelfReclusterPanel">
        <div class="hero-badges-row">
          <span class="badge badge-red">AI 编组未完成</span>
          <strong>${escapeHtml(u.error)}</strong>
          <button type="button" class="btn btn-plain btn-sm" id="btnDismissReclusterPanel">知道了</button>
        </div>
      </div>`;
  }
  const items = u.items || [];
  const itemLines = items.length
    ? `<div class="process-steps">${items
        .map(
          (it) =>
            `<div class="process-step"><span class="process-step-dot is-done"></span><span>《${escapeHtml(it.title || "")}》 → 归入《${escapeHtml(it.target_series_name || it.target_title || "对应书系")}》${it.work_kind === "parallel" || it.continuity_lane === "parallel" ? '<span class="badge badge-purple">平行轨</span>' : '<span class="badge badge-green">正统轨</span>'}</span></div>`
        )
        .join("")}</div>`
    : `<div class="section-sub">本次没有发现需要重新归并的散书。</div>`;
  return `
    <div class="card-inset process-panel" id="shelfReclusterPanel">
      <div class="hero-badges-row">
        <span class="badge badge-green">已完成</span>
        <strong>已扫描 ${u.scanned} 部作品，新归并 ${u.merged} 部关联作品</strong>
        <span class="mono dim">用时 ${(Math.max(0, u.elapsedMs || 0) / 1000).toFixed(1)} 秒</span>
        <button type="button" class="btn btn-plain btn-sm" id="btnDismissReclusterPanel">收起</button>
      </div>
      ${itemLines}
    </div>`;
}

function applyChameleonAura(work) {
  const root = document.documentElement;
  if (!work) return;
  root.style.setProperty("--aura-primary", work.aura_primary || "rgba(212, 180, 131, 0.22)");
  root.style.setProperty("--aura-secondary", work.aura_secondary || "rgba(94, 158, 255, 0.14)");
}

function triggerMarkdownDownload(filename, text) {
  const blob = new Blob([text], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function unmountShelf() {
  _shelfRenderSeq++;
  if (heroTimer) {
    clearInterval(heroTimer);
    heroTimer = null;
  }
}

export async function renderShelfPage(container) {
  unmountShelf();
  const mySeq = ++_shelfRenderSeq;
  const page = router.current.page;
  if (page !== "shelf" && page !== "search") return;
  container.className = "page-shell";

  const mem = store.shelfMemory;
  if (!Array.isArray(mem.excludeTags)) mem.excludeTags = [];
  if (!mem.tagMode) mem.tagMode = "facet_and";
  if (!mem.facetTab) mem.facetTab = "all";
  const shelfRes = await api.getShelf({
    q: mem.q,
    channel: mem.channel,
    tags: mem.tags,
    excludeTags: mem.excludeTags,
    tagMode: mem.tagMode,
    sort: mem.sort,
    limit: shelfPageLimit,
    offset: 0,
  });
  const shelfItems = shelfRes.items || [];
  const totalMatchedShelf = typeof shelfRes.total === "number" ? shelfRes.total : shelfItems.length;

  const allMainWorks = store.getActiveWorks().filter((w) => !w.hidden_in_main_grid);
  const cleanHeroCandidates = allMainWorks.filter(
    (w) => w.logline && !/[★☆?\ufffd【】]|乱码|crawl|缺章|重复抓取/.test(w.title) && w.logline !== "本地小模型分类判定" && (w.cover_url || (w.tags && w.tags.length > 0))
  );
  const heroPool = (cleanHeroCandidates.length > 0 ? cleanHeroCandidates : allMainWorks).slice(0, 6);
  if (heroIndex >= heroPool.length) heroIndex = 0;
  const heroBook = heroPool[heroIndex] || allMainWorks[0] || null;
  if (heroBook) applyChameleonAura(heroBook);

  const shelfRows = store.state.settings.shelf_rows || ["殿堂封神榜"];
  if (!shelfRows.includes(mem.recommendTag)) {
    mem.recommendTag = shelfRows[0] || "殿堂封神榜";
  }
  const { items: recItems } = await api.getRecommend(mem.recommendTag);
  if (mySeq !== _shelfRenderSeq || router.current.page !== page) return;

  const taxDims = (store.state.taxonomy?.dimensions || []).filter((d) => d.key !== "channel");
  const rawCounts = store.state.shelfTagCounts || (() => {
    const map = {};
    for (const w of allMainWorks) {
      for (const t of (w.tags || [])) map[t] = (map[t] || 0) + 1;
    }
    return map;
  })();
  const facetTabs = [
    { key: "all", label: "高频热标" },
    ...taxDims.map((d) => ({ key: d.key, label: d.label.replace(/底座|与叙事机制|与排雷锚点/g, "") })),
  ];
  const candidateOptions = (() => {
    const base = mem.facetTab === "all"
      ? Array.from(new Set(taxDims.flatMap((d) => d.options || [])))
      : Array.from(new Set(taxDims.find((d) => d.key === mem.facetTab)?.options || []));
    const withHits = base.filter((t) => (rawCounts[t] || 0) > 0 || mem.tags.includes(t) || mem.excludeTags.includes(t));
    const list = (mem.showAllVocab || withHits.length === 0) ? base : withHits;
    return list.slice().sort((a, b) => (rawCounts[b] || 0) - (rawCounts[a] || 0));
  })();
  const pendingList = store.state.intakePending.filter((x) => x.status === "awaiting_approval");

  // 优先展示真正包含多部作品或已吸收多份版本的作品家族；单本无多版本的散书默认折叠，彻底杜绝 100+ 本书撑爆首屏
  const allSeries = store.state.series.filter((s) => s.members.length >= 1);
  const trueFamilies = allSeries.filter(
    (s) => s.members.length > 1 || s.members.reduce((acc, m) => acc + ((m.editions || []).length || 1), 0) > 1
  );
  // 同名书系折叠：历史导入可能产生多组同名「逆天邪神书系」单本条目，展示层合并为一行并标 ×N，避免展开后大量重复条目刷屏。
  const familyEntries = (() => {
    const map = new Map();
    for (const sr of allSeries) {
      const key = String(sr.name || "").trim() || sr.series_id;
      if (!map.has(key)) {
        map.set(key, { name: key, primary: sr, count: 0, memberCount: 0, editionCount: 0, hasParallel: false });
      }
      const entry = map.get(key);
      entry.count += 1;
      entry.memberCount += sr.members.length;
      entry.editionCount += sr.members.reduce((acc, m) => acc + ((m.editions || []).length || 1), 0);
      entry.hasParallel = entry.hasParallel || sr.members.some((m) => m.continuity_lane === "parallel");
    }
    return Array.from(map.values());
  })();
  const trueFamilyKeys = new Set(trueFamilies.map((s) => String(s.name || "").trim() || s.series_id));
  const coreFamilyEntries = familyEntries.filter((e) => trueFamilyKeys.has(e.name));
  const baseFamilyEntries = coreFamilyEntries.length > 0 ? coreFamilyEntries : familyEntries;
  const visibleFamilies = showAllFamilies ? familyEntries : baseFamilyEntries.slice(0, 8);
  const hiddenFamiliesCount = Math.max(0, familyEntries.length - visibleFamilies.length);

  const visibleShelfItems = shelfItems.slice(0, shelfPageLimit);
  const remainingShelfCount = Math.max(0, totalMatchedShelf - visibleShelfItems.length);

  container.innerHTML = `
    <!-- 3. 全画幅光谱自适应焦点巨幕 Hero -->
    ${
      heroBook
        ? `
      <section id="heroBillboardSection" class="hero-stage ${heroBook.backdrop_url || heroBook.cover_url ? "has-artwork" : ""}">
        <div class="hero-bg-wrap">
          ${
            heroBook.backdrop_url || heroBook.cover_url
              ? `<img class="hero-backdrop-img" src="${escapeHtml(heroBook.backdrop_url || heroBook.cover_url)}" alt="${escapeHtml(heroBook.title)}宽银幕概念剧照" />`
              : ""
          }
          <div class="hero-ambient"></div>
          <div class="film-grain" style="position: absolute; inset: 0; opacity: 0.4;"></div>
          <div class="hero-stage-scrim"></div>
        </div>

        <div class="hero-content">
          <div class="hero-copy">
            <div class="hero-badges-row">
              <span class="badge badge-gold caps">CODEX SPOTLIGHT · ${heroBook.channel === "literary" ? "传世名著" : "幻想典藏"}</span>
              <span class="badge">${escapeHtml(heroBook.honor_badge || "馆藏精选")}</span>
              <span class="dim" style="font-size: var(--fs-xs);">${escapeHtml((heroBook.tags || []).slice(0, 3).join(" · "))}</span>
            </div>

            <div class="hero-title-row">
              <h1 class="hero-title">${escapeHtml(heroBook.title)}</h1>
              <span class="author-seal">${escapeHtml(heroBook.author)} 著</span>
            </div>

            <div class="hero-specs-row">
              <span class="mono" style="color: var(--gold-light); font-weight: 600;">
                ${formatChars(heroBook.char_count)} · ${heroBook.chapter_count || 1} 章 · ${heroBook.chunk_count || 1} 片
              </span>
              <span style="color: var(--blue);">${escapeHtml(heroBook.tone_text || "")}</span>
              ${heroBook.mood_pill ? `<span class="badge badge-amber">${escapeHtml(heroBook.mood_pill)}</span>` : ""}
            </div>

            <p class="hero-logline">${escapeHtml(heroBook.book_summary?.content || heroBook.logline || "")}</p>

            <div class="hero-cta-row">
              <button type="button" class="btn btn-primary-light btn-lg" id="btnHeroRead">
                <i data-lucide="play" class="ico-16"></i>
                <span>立即开始阅读</span>
              </button>
              <button type="button" class="btn btn-secondary btn-lg" id="btnHeroGraph">
                <i data-lucide="git-fork" class="ico-16"></i>
                <span>查看人物图谱</span>
              </button>
              <button type="button" class="btn btn-outline btn-lg" id="btnHeroExport">
                <i data-lucide="download" class="ico-16"></i>
                <span>导出脉络</span>
              </button>
            </div>
          </div>

          <div class="hero-selector">
            <span class="section-eyebrow">SPECTRAL STAGE SELECTOR · 点击切换全屏光谱</span>
            <div class="hero-thumbs no-scrollbar">
              ${heroPool
                .map(
                  (b, idx) => `
                <button type="button" class="hero-thumb-btn ${idx === heroIndex ? "is-active" : ""}" data-hero-idx="${idx}" aria-label="切换焦点巨幕为${escapeHtml(b.title)}">
                  ${b.cover_url ? `<img src="${escapeHtml(b.cover_url)}" alt="${escapeHtml(b.title)}" />` : `<div class="generative-jacket"></div>`}
                  <span class="hero-thumb-label">${escapeHtml(b.title)}</span>
                </button>
              `
                )
                .join("")}
            </div>
          </div>
        </div>
      </section>
    `
        : ""
    }

    <main class="shelf-main">
      <!-- 4. V2.7 四维分面液态光学筛选船坞（同维 OR + 跨维 AND + 一键排雷 NOT） -->
      <section aria-label="四维受控标签筛选与排雷船坞" class="liquid-dock tag-facet-dock">
        <div class="dock-row tag-facet-top">
          <div class="hero-badges-row">
            <div class="segmented" role="tablist" aria-label="标签四维分面切换">
              ${facetTabs
                .map(
                  (ft) => `
                <button type="button" class="seg-btn ${mem.facetTab === ft.key ? "is-active" : ""}" data-facet-tab="${escapeHtml(ft.key)}">
                  ${escapeHtml(ft.label)}
                </button>`
                )
                .join("")}
            </div>
            <button type="button" class="filter-chip ${mem.pitfallMode ? "is-pitfall-mode" : ""}" id="btnTogglePitfallMode" title="开启后点击任意标签即为红色删除线排雷（NOT），也可右键直接排雷">
              <span>${mem.pitfallMode ? "排雷剔除模式：开" : "排雷剔除 (NOT)"}</span>
            </button>
            <button type="button" class="btn btn-plain btn-sm" id="btnToggleVocabZero">
              ${mem.showAllVocab ? "仅看有书标签" : "展开全词表"}
            </button>
          </div>

          <div class="hero-badges-row" style="flex-shrink: 0;">
            <button type="button" class="filter-chip" id="btnToggleTagLogic" title="点击切换跨维交集（例：大明风华 AND 截胡流）与传统全局并联 OR">
              ${mem.tagMode === "facet_and" ? "同维 OR · 跨维 AND" : "全局并联 OR"}
            </button>
            <div class="segmented" role="group" aria-label="排序方式">
              <button type="button" class="seg-btn ${mem.sort === "recent" ? "is-active" : ""}" data-sort-by="recent">最近</button>
              <button type="button" class="seg-btn ${mem.sort === "chars" ? "is-active" : ""}" data-sort-by="chars">字数</button>
              <button type="button" class="seg-btn ${mem.sort === "title" ? "is-active" : ""}" data-sort-by="title">书名</button>
            </div>
          </div>
        </div>

        <div class="dock-row">
          <div class="filter-tags-scroll no-scrollbar">
            <button type="button" class="filter-chip ${mem.tags.length === 0 && mem.excludeTags.length === 0 ? "is-active" : ""}" data-filter-clear>
              全部馆藏
            </button>
            ${candidateOptions
              .map((tag) => {
                const isInc = mem.tags.includes(tag);
                const isExc = mem.excludeTags.includes(tag);
                const cnt = rawCounts[tag] || 0;
                return `
              <button
                type="button"
                class="filter-chip ${isInc ? "is-active" : ""} ${isExc ? "is-excluded" : ""}"
                data-filter-tag="${escapeHtml(tag)}"
                title="左键${mem.pitfallMode ? "排雷剔除" : "筛选包含"} · 右键一键排雷剔除（NOT）"
              >
                <span>${isExc ? "禁 " : ""}${escapeHtml(tag)}</span>
                ${cnt > 0 ? `<span class="chip-count mono">${cnt}</span>` : ""}
              </button>`;
              })
              .join("")}
          </div>
        </div>

        ${
          mem.tags.length > 0 || mem.excludeTags.length > 0
            ? `
          <div class="tag-active-summary">
            <span class="dim" style="font-size: var(--fs-xs);">当前组合条件：</span>
            ${mem.tags
              .map(
                (t) => `<span class="badge badge-blue">含 · ${escapeHtml(t)} <button type="button" class="tag-mini-x" data-remove-inc="${escapeHtml(t)}" aria-label="移除筛选">×</button></span>`
              )
              .join("")}
            ${mem.excludeTags
              .map(
                (t) => `<span class="badge badge-red tag-strike">排雷 · ${escapeHtml(t)} <button type="button" class="tag-mini-x" data-remove-exc="${escapeHtml(t)}" aria-label="取消排雷">×</button></span>`
              )
              .join("")}
            <button type="button" class="btn btn-plain btn-sm" data-filter-clear>清空条件</button>
          </div>`
            : ""
        }
      </section>

      <!-- 5. 待裁定候选区（有数据时才渲染） -->
      ${
        pendingList.length > 0
          ? `
        <section class="liquid-dock" aria-label="待裁定候选">
          <div class="dock-row">
            <div class="hero-badges-row">
              <span class="badge badge-amber caps">PENDING INTAKE</span>
              <span style="font-size: var(--fs-sm);">
                发现 <strong class="mono">${pendingList.length} 份</strong> 待确认归属的新书/疑似重复版本（${escapeHtml(pendingList[0].filename)}）
              </span>
            </div>
            <button type="button" class="btn btn-secondary btn-sm" id="btnOpenPendingIntake">
              查看书组
            </button>
          </div>
        </section>
      `
          : ""
      }

      <!-- 6. 作品家族入口（正统轨 / 平行轨抽屉入口 + 智能折叠防百书撑爆视口） -->
      ${
        allSeries.length > 0
          ? `
        <section class="liquid-dock" aria-label="作品家族书系">
          <div class="dock-row" style="align-items: flex-start;">
            <div class="hero-badges-row" style="flex: 1; min-width: 0;">
              <span class="section-eyebrow" style="margin: 0;">
                FAMILIES · 作品家族（${coreFamilyEntries.length > 0 ? `${coreFamilyEntries.length} 核心家族 / 共 ${familyEntries.length} 组` : `${familyEntries.length} 组`}）
              </span>
              ${visibleFamilies
                .map((entry) => {
                  const s = entry.primary;
                  return `
                    <button type="button" class="tag" data-open-series="${escapeHtml(s.series_id)}" title="${entry.count > 1 ? `同名书系共 ${entry.count} 组，已折叠展示` : "查看书系作品"}"${entry.count > 1 ? ` data-folded-series-count="${entry.count}"` : ""}>
                      <i data-lucide="library" class="ico-12" style="color: var(--gold);"></i>
                      <span class="serif">${escapeHtml(entry.name)}</span>
                      <span class="mono dim">${entry.memberCount} 部 / ${entry.editionCount} 版本${entry.count > 1 ? ` · ×${entry.count}` : ""}</span>
                      ${entry.hasParallel ? `<span class="badge badge-purple">含平行轨</span>` : ""}
                    </button>
                  `;
                })
                .join("")}
              ${
                familyEntries.length > 8 || hiddenFamiliesCount > 0
                  ? `<button type="button" class="btn btn-plain btn-sm" id="btnToggleAllFamilies">
                      ${showAllFamilies ? "收起单本书系 ▴" : `展开其余 ${hiddenFamiliesCount} 组 ▾`}
                    </button>`
                  : ""
              }
            </div>
            <div class="hero-badges-row" style="flex-shrink: 0;">
              <button type="button" class="btn btn-outline btn-sm" id="btnShelfAiRecluster" title="调用本地分类助手对书架上的散装书籍按书名与指纹重新归并书系" ${_reclusterUi?.running ? "disabled" : ""}>
                ${_reclusterUi?.running ? '<span class="btn-spinner"></span><span>正在扫描归并…</span>' : '<i data-lucide="wand-sparkles" class="ico-12"></i><span>AI 编组散书</span>'}
              </button>
              <button type="button" class="btn btn-plain btn-sm" id="btnReplayIntro" title="播放 3D 点云开屏">
                <i data-lucide="sparkles" class="ico-12"></i>
                <span>${ZH_CN.nav.replayIntro}</span>
              </button>
            </div>
          </div>
          ${renderReclusterPanel()}
          ${
            mem.channel === "grouped"
              ? `<div class="series-matrix-grid">
                  ${(trueFamilies.length > 0 ? trueFamilies : allSeries)
                    .map((s) => {
                      const canon = s.members.filter((m) => m.continuity_lane === "canonical");
                      const para = s.members.filter((m) => m.continuity_lane === "parallel");
                      const absorbed = s.members.reduce(
                        (acc, m) => acc + (m.editions || []).filter((e) => e.absorbed_into_id).length,
                        0
                      );
                      return `
                        <div class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-2);">
                          <div class="section-head">
                            <strong class="serif" style="color: var(--gold-light);">${escapeHtml(s.name)}</strong>
                            <button type="button" class="btn btn-secondary btn-sm" data-open-series="${escapeHtml(s.series_id)}">管理书系和版本</button>
                          </div>
                          <div class="hero-badges-row">
                            <span class="badge badge-gold mono">正统轨 ${canon.length} 部</span>
                            <span class="badge badge-purple mono">平行轨 ${para.length} 部</span>
                            ${absorbed > 0 ? `<span class="badge mono">已静默吸收 ${absorbed} 份重复/子集</span>` : ""}
                          </div>
                          <div class="dim" style="font-size: var(--fs-xs); display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;">
                            ${s.members.map((m) => `${m.continuity_lane === "parallel" ? "[平行]" : "[正统]"} ${escapeHtml(m.title)}`).join(" · ")}
                          </div>
                        </div>
                      `;
                    })
                    .join("")}
                </div>`
              : ""
          }
        </section>
      `
          : ""
      }

      <!-- 7. 空态 / 筛选无匹配态（严格遵循 05 §5.3 文案，禁用 emoji） -->
      ${
        allMainWorks.length === 0
          ? `
        <section class="empty card">
          <span class="empty-icon"><i data-lucide="book-plus" class="ico-24"></i></span>
          <h2 class="empty-title">${escapeHtml(ZH_CN.empty.noBooksTitle)}</h2>
          <p class="empty-desc">${escapeHtml(ZH_CN.empty.noBooksDesc)}</p>
          <button type="button" class="btn btn-primary" id="btnEmptyImport">导入新书</button>
        </section>
      `
          : shelfItems.length === 0
          ? `
        <section class="empty card">
          <span class="empty-icon"><i data-lucide="search-x" class="ico-24"></i></span>
          <h2 class="empty-title">${escapeHtml(ZH_CN.empty.noFilterMatchTitle)}</h2>
          <p class="empty-desc">${escapeHtml(ZH_CN.empty.noFilterMatchDesc)}</p>
          <button type="button" class="btn btn-secondary" id="btnClearAllFilters">${escapeHtml(ZH_CN.empty.clearFilters)}</button>
        </section>
      `
          : ""
      }

      <!-- 8. 标签驱动推荐轨（保留巨型金属镂空描边排行数字） -->
      ${
        allMainWorks.length > 0
          ? `
        <section aria-label="精选推荐轨">
          <div class="codex-rule">
            <div class="section-head">
              <div>
                <span class="section-eyebrow">VOL. I · CURATED SPOTLIGHT RAIL</span>
                <h2 class="section-title">${escapeHtml(mem.recommendTag)}</h2>
              </div>
              <div class="recommend-tabs no-scrollbar" role="tablist" aria-label="切换推荐轨标签">
                ${shelfRows
                  .map(
                    (rowTag) => `
                  <button type="button" class="filter-chip ${mem.recommendTag === rowTag ? "is-active" : ""}" data-rec-tag="${escapeHtml(rowTag)}">
                    ${escapeHtml(rowTag)}
                  </button>
                `
                  )
                  .join("")}
              </div>
            </div>
          </div>

          <div class="recommend-rail no-scrollbar">
            ${recItems
              .map(
                (b, idx) => `
              <div class="rank-item-wrap" data-card-open="${escapeHtml(b.work_id)}">
                <span class="rank-hollow-num" aria-hidden="true">${idx + 1}</span>
                <div class="rank-card">
                  ${
                    b.cover_url
                      ? `<img src="${escapeHtml(b.cover_url)}" alt="${escapeHtml(b.title)}" />`
                      : `<div class="generative-jacket" aria-hidden="true"><span class="generative-monogram serif">${escapeHtml((b.title || "典").replace(/[【】《》\[\]★☆?\ufffd\s]/g, "").slice(0, 1) || "典")}</span></div>`
                  }
                  <div class="rank-card-caption">
                    <div class="serif" style="font-weight: 700; font-size: var(--fs-h3);">${escapeHtml(b.title)}</div>
                    <div class="dim" style="font-size: var(--fs-xs);">${escapeHtml(b.author)} · <span class="mono">${formatChars(b.char_count)}</span></div>
                  </div>
                </div>
              </div>
            `
              )
              .join("")}
          </div>
        </section>
      `
          : ""
      }

      <!-- 9. 主书架：16:9 电影概念卡片网格 -->
      ${
        shelfItems.length > 0
          ? `
        <section aria-label="馆藏典藏片单">
          <div class="codex-rule" style="margin-bottom: var(--sp-5);">
            <div class="section-head">
              <div>
                <span class="section-eyebrow">VOL. II · COMPLETE ARCHIVE CODEX</span>
                <div class="hero-badges-row">
                  <h2 class="section-title">馆藏典藏片单</h2>
                  <span class="badge mono">${totalMatchedShelf.toLocaleString("zh-CN")} 部主卡</span>
                </div>
              </div>
              <span class="dim" style="font-size: var(--fs-xs);">悬停卡片联动全屏光谱，展开进度、七段微缩条与快捷操作</span>
            </div>
          </div>

          <div class="books-grid">
            ${visibleShelfItems.map((w) => renderBookCard(w)).join("")}
          </div>

          ${
            remainingShelfCount > 0
              ? `
            <div style="display: flex; justify-content: center; margin-top: var(--sp-6);">
              <button type="button" class="btn btn-secondary" id="btnLoadMoreShelf">
                加载更多馆藏（剩余 <span class="mono">${remainingShelfCount}</span> 部）
              </button>
            </div>
          `
              : ""
          }
        </section>
      `
          : ""
      }
    </main>
  `;

  slots.mountAllSlots(container);

  container.querySelector("#btnHeroRead")?.addEventListener("click", () => {
    if (heroBook) router.go(`#/work/${encodeURIComponent(heroBook.work_id)}/read?from=shelf`);
  });
  container.querySelector("#btnHeroGraph")?.addEventListener("click", () => {
    if (heroBook) router.go(`#/work/${encodeURIComponent(heroBook.work_id)}/relations?from=shelf`);
  });
  container.querySelector("#btnHeroExport")?.addEventListener("click", async () => {
    if (!heroBook) return;
    const md = await api.exportWorkMarkdownAsync(heroBook.work_id);
    triggerMarkdownDownload(`${heroBook.title}_故事脉络.md`, md);
    showToast(`已导出《${heroBook.title}》已确认脉络 Markdown`);
  });

  container.querySelectorAll("[data-hero-idx]").forEach((btn) => {
    btn.addEventListener("click", () => {
      heroIndex = Number(btn.dataset.heroIdx) || 0;
      renderShelfPage(container);
    });
  });

  if (heroPool.length > 1) {
    heroTimer = setInterval(() => {
      if (document.hidden || router.current.page !== "shelf" || openMoreWorkId) return;
      heroIndex = (heroIndex + 1) % heroPool.length;
      renderShelfPage(container);
    }, 8500);
  }

  container.querySelectorAll("[data-filter-clear]").forEach((el) => {
    el.addEventListener("click", () => {
      mem.tags = [];
      mem.excludeTags = [];
      renderShelfPage(container);
    });
  });
  container.querySelectorAll("[data-facet-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      mem.facetTab = btn.dataset.facetTab;
      renderShelfPage(container);
    });
  });
  container.querySelector("#btnTogglePitfallMode")?.addEventListener("click", () => {
    mem.pitfallMode = !mem.pitfallMode;
    renderShelfPage(container);
  });
  container.querySelector("#btnToggleVocabZero")?.addEventListener("click", () => {
    mem.showAllVocab = !mem.showAllVocab;
    renderShelfPage(container);
  });
  container.querySelector("#btnToggleTagLogic")?.addEventListener("click", () => {
    mem.tagMode = mem.tagMode === "facet_and" ? "or" : "facet_and";
    renderShelfPage(container);
  });
  const toggleExcludeTag = (t) => {
    mem.tags = mem.tags.filter((x) => x !== t);
    if (mem.excludeTags.includes(t)) {
      mem.excludeTags = mem.excludeTags.filter((x) => x !== t);
    } else {
      mem.excludeTags.push(t);
    }
    renderShelfPage(container);
  };
  container.querySelectorAll("[data-filter-tag]").forEach((btn) => {
    const t = btn.dataset.filterTag;
    btn.addEventListener("click", () => {
      if (mem.pitfallMode) {
        toggleExcludeTag(t);
        return;
      }
      mem.excludeTags = mem.excludeTags.filter((x) => x !== t);
      if (mem.tags.includes(t)) {
        mem.tags = mem.tags.filter((x) => x !== t);
      } else {
        mem.tags.push(t);
      }
      renderShelfPage(container);
    });
    btn.addEventListener("contextmenu", (ev) => {
      ev.preventDefault();
      toggleExcludeTag(t);
    });
  });
  container.querySelectorAll("[data-remove-inc]").forEach((b) => {
    b.addEventListener("click", () => {
      mem.tags = mem.tags.filter((x) => x !== b.dataset.removeInc);
      renderShelfPage(container);
    });
  });
  container.querySelectorAll("[data-remove-exc]").forEach((b) => {
    b.addEventListener("click", () => {
      mem.excludeTags = mem.excludeTags.filter((x) => x !== b.dataset.removeExc);
      renderShelfPage(container);
    });
  });

  container.querySelectorAll("[data-sort-by]").forEach((btn) => {
    btn.addEventListener("click", () => {
      mem.sort = btn.dataset.sortBy;
      renderShelfPage(container);
    });
  });

  container.querySelector("#btnOpenPendingIntake")?.addEventListener("click", () => {
    router.go("#/governance");
  });

  container.querySelector("#btnToggleAllFamilies")?.addEventListener("click", () => {
    showAllFamilies = !showAllFamilies;
    renderShelfPage(container);
  });

  container.querySelector("#btnLoadMoreShelf")?.addEventListener("click", () => {
    shelfPageLimit += 48;
    renderShelfPage(container);
  });

  container.querySelectorAll("[data-open-series]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openSeriesDrawer(btn.dataset.openSeries);
    });
  });
  container.querySelector("#btnShelfAiRecluster")?.addEventListener("click", async () => {
    if (_reclusterUi?.running) return;
    const startedAt = Date.now();
    _reclusterUi = { running: true, startedAt, scanned: 0, merged: 0, items: [] };
    renderShelfPage(container);
    if (_reclusterTick) clearInterval(_reclusterTick);
    _reclusterTick = setInterval(() => {
      const el = document.getElementById("shelfReclusterElapsed");
      if (el && _reclusterUi?.running) {
        el.textContent = `已用时 ${Math.max(1, Math.round((Date.now() - _reclusterUi.startedAt) / 1000))} 秒`;
      }
    }, 1000);
    try {
      const res = await api.reclusterShelfWithLLM();
      _reclusterUi = {
        running: false,
        startedAt,
        elapsedMs: Date.now() - startedAt,
        scanned: Number(res?.scanned || 0),
        merged: Number(res?.merged || 0),
        items: Array.isArray(res?.items) ? res.items : [],
      };
      showToast(`本地分类助手已扫描 ${_reclusterUi.scanned} 部作品，新归并 ${_reclusterUi.merged} 部关联作品进对应家族`);
    } catch (err) {
      _reclusterUi = {
        running: false,
        startedAt,
        elapsedMs: Date.now() - startedAt,
        error: err?.user_hint || err?.message || "本地分类助手暂时不可用，请稍后重试",
      };
      showToast(`AI 编组未完成：${_reclusterUi.error}`, { kind: "warn" });
    } finally {
      if (_reclusterTick) {
        clearInterval(_reclusterTick);
        _reclusterTick = null;
      }
    }
    if (router.current.page === "shelf") renderShelfPage(container);
  });
  container.querySelector("#btnDismissReclusterPanel")?.addEventListener("click", () => {
    _reclusterUi = null;
    renderShelfPage(container);
  });

  container.querySelector("#btnReplayIntro")?.addEventListener("click", () => {
    if (window.__CHUANSHU_CANVAS_PREVIEW__) {
      bus.emit("preview.open_intro");
      return;
    }
    try {
      sessionStorage.removeItem("intro_played");
    } catch (e) {}
    location.href = "./intro.html";
  });

  container.querySelector("#btnEmptyImport")?.addEventListener("click", () => openImportModal());
  container.querySelector("#btnClearAllFilters")?.addEventListener("click", () => {
    mem.q = "";
    mem.channel = "all";
    mem.tags = [];
    mem.excludeTags = [];
    bus.emit("shelf.filter_changed");
  });

  container.querySelectorAll("[data-rec-tag]").forEach((btn) => {
    btn.addEventListener("click", () => {
      mem.recommendTag = btn.dataset.recTag;
      renderShelfPage(container);
    });
  });

  container.querySelectorAll("[data-card-open]").forEach((el) => {
    el.addEventListener("click", () => {
      router.go(`#/work/${encodeURIComponent(el.dataset.cardOpen)}/read?from=shelf`);
    });
  });

  container.querySelectorAll("[data-book-card]").forEach((card) => {
    const wid = card.dataset.bookCard;
    const w = store.getWork(wid);
    card.addEventListener("mouseenter", () => {
      if (w) applyChameleonAura(w);
    });
  });

  container.querySelectorAll("[data-act-read]").forEach((b) => {
    b.addEventListener("click", (ev) => {
      ev.stopPropagation();
      router.go(`#/work/${encodeURIComponent(b.dataset.actRead)}/read?from=shelf`);
    });
  });
  container.querySelectorAll("[data-act-rel]").forEach((b) => {
    b.addEventListener("click", (ev) => {
      ev.stopPropagation();
      router.go(`#/work/${encodeURIComponent(b.dataset.actRel)}/relations?from=shelf`);
    });
  });
  container.querySelectorAll("[data-act-family]").forEach((b) => {
    b.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openSeriesDrawer(b.dataset.actFamily);
    });
  });

  container.querySelectorAll("[data-toggle-more]").forEach((b) => {
    b.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const wid = b.dataset.toggleMore;
      openMoreWorkId = openMoreWorkId === wid ? null : wid;
      renderShelfPage(container);
    });
  });

  container.querySelectorAll("[data-more-cmd]").forEach((b) => {
    b.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const cmd = b.dataset.moreCmd;
      const wid = b.dataset.workId;
      openMoreWorkId = null;
      const w = store.getWork(wid);
      if (!w) return;

      if (cmd === "recap") router.go(`#/work/${encodeURIComponent(wid)}/read?from=shelf`);
      else if (cmd === "relations") router.go(`#/work/${encodeURIComponent(wid)}/relations?from=shelf`);
      else if (cmd === "persons") router.go(`#/work/${encodeURIComponent(wid)}/persons?from=shelf`);
      else if (cmd === "tags") openTagEditModal(wid);
      else if (cmd === "edit") openEditBookModal(wid);
      else if (cmd === "export") {
        const md = await api.exportWorkMarkdownAsync(wid);
        triggerMarkdownDownload(`${w.title}_故事脉络.md`, md);
        showToast(`已导出《${w.title}》故事脉络`);
      } else if (cmd === "delete") {
        openConfirmModal({
          title: `将《${w.title}》移入回收站`,
          desc: "软删除只会标记 deleted_at 并从书架隐藏，7 天内可在操作记录里一键无损复原，不会立即物理删除切片与原稿。",
          confirmLabel: "移入回收站",
          danger: true,
          onConfirm: async () => {
            await api.softDeleteWork(wid);
            showToast(`《${w.title}》已移入回收站，可在操作记录中撤销`);
            renderShelfPage(container);
          },
        });
      }
    });
  });

  if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
}

function renderBookCard(w) {
  const isMenuOpen = openMoreWorkId === w.work_id;
  return `
    <article class="book-card ${isMenuOpen ? "is-expanded" : ""}" data-book-card="${escapeHtml(w.work_id)}">
      <div class="book-cover-layer">
        ${
          w.cover_url
            ? `<img class="book-cover-img" src="${escapeHtml(w.cover_url)}" alt="${escapeHtml(w.title)}封面" />`
            : `<div class="generative-jacket" aria-hidden="true">
                <span class="generative-monogram serif">${escapeHtml((w.title || "典").replace(/[【】《》\[\]★☆?\ufffd\s]/g, "").slice(0, 1) || "典")}</span>
              </div>`
        }
      </div>

      <div class="book-poster-vignette"></div>

      <div class="book-top-badges">
        <div class="hero-badges-row">
          <span class="badge badge-gold">${w.channel === "literary" ? "名著馆" : "网文馆"}</span>
          ${w.family_count > 1 ? `<span class="badge">家族 ${w.family_count} 卷</span>` : ""}
          ${w.has_fanfic ? `<span class="badge badge-purple">含同人</span>` : ""}
        </div>
        <span class="badge mono">${formatPct(w.progress_pct)}</span>
      </div>

      <div class="book-idle-caption">
        ${
          w.matched_member
            ? `<button type="button" class="book-search-match" data-open-series="${escapeHtml(w.series_id)}">
                <i data-lucide="sparkles" class="ico-12"></i>
                <span>家族内命中：${escapeHtml(w.matched_member.hit_filename || w.matched_member.title)}（${w.matched_member.continuity_lane === "parallel" ? "平行轨" : "正统轨"}）▸</span>
              </button>`
            : ""
        }
        <div>
          <h3 class="serif book-card-title">${escapeHtml(w.title)}</h3>
          <div class="dim" style="font-size: var(--fs-xs);">${escapeHtml(w.author)} · <span class="mono">${formatChars(w.char_count)}</span></div>
        </div>
        <div class="hero-badges-row">
          ${(w.tags || [])
            .slice(0, 4)
            .map((t) => {
              const ev = (w.tag_evidence || {})[t];
              const tip = ev ? `[${ev.src || "受控打标"}] ${ev.why || ""}` : (w.tag_locked ? "[人工锁定] 馆长亲手审定" : "受控词表标签（点击更多→人工打标可查依据）");
              const isRel = ev && String(ev.src || "").includes("关系");
              const cls = w.tag_locked ? "badge badge-gold" : (isRel ? "badge badge-amber" : "badge");
              return `<span class="${cls}" title="${escapeHtml(tip)}">${escapeHtml(t)}</span>`;
            })
            .join("")}
        </div>
        <div data-slot="shelf.card.badges" data-target-kind="work" data-target-id="${escapeHtml(w.work_id)}"></div>
        ${renderMiniStageBar(w.stages)}
      </div>

      <!-- 悬停毛玻璃详情面板（严格遵循 05 §三：全页仅 Hero 保留唯一主按钮，书卡内统一用次按钮） -->
      <div class="book-hover-panel">
        <div style="display: flex; flex-direction: column; gap: var(--sp-2);">
          <div class="section-head">
            <div>
              <h3 class="serif" style="font-size: var(--fs-h3); font-weight: 700;">${escapeHtml(w.title)}</h3>
              <span class="dim" style="font-size: var(--fs-xs);">${escapeHtml(w.author)} · <span class="mono">${formatChars(w.char_count)}</span></span>
            </div>
            ${
              w.series_id
                ? `<button type="button" class="badge badge-gold" data-act-family="${escapeHtml(w.series_id)}">家族轨道 ▸</button>`
                : ""
            }
          </div>
          ${w.mood_pill ? `<span class="badge badge-amber" style="align-self: flex-start;">${escapeHtml(w.mood_pill)}</span>` : ""}
          ${w.book_summary?.content ? `<span class="badge badge-gold" style="align-self: flex-start;">书简介</span>` : ""}
          <p class="section-sub" style="display: -webkit-box; -webkit-line-clamp: ${w.book_summary?.content ? 4 : 2}; -webkit-box-orient: vertical; overflow: hidden; color: var(--text-main);">
            ${escapeHtml(w.book_summary?.content || w.logline || "")}
          </p>
        </div>

        <div style="display: flex; flex-direction: column; gap: var(--sp-2);">
          <div data-slot="shelf.card.sections" data-target-kind="work" data-target-id="${escapeHtml(w.work_id)}"></div>
          ${renderMiniStageBar(w.stages)}
          <div class="section-head">
            <div class="hero-badges-row">
              <button type="button" class="btn btn-secondary btn-sm" data-act-read="${escapeHtml(w.work_id)}">
                <i data-lucide="book-open" class="ico-12"></i>
                <span>阅读</span>
              </button>
              <button type="button" class="btn btn-outline btn-sm" data-act-rel="${escapeHtml(w.work_id)}">
                <i data-lucide="git-fork" class="ico-12"></i>
                <span>人物</span>
              </button>
            </div>

            <div class="book-more-wrap">
              <button type="button" class="btn btn-outline btn-sm" data-toggle-more="${escapeHtml(w.work_id)}" aria-label="更多书籍操作">
                <i data-lucide="more-horizontal" class="ico-16"></i>
                <span>更多</span>
              </button>
              ${
                isMenuOpen
                  ? `
                <div class="book-more-menu">
                  <button type="button" class="book-more-item" data-more-cmd="recap" data-work-id="${escapeHtml(w.work_id)}">故事脉络</button>
                  <button type="button" class="book-more-item" data-more-cmd="relations" data-work-id="${escapeHtml(w.work_id)}">人物关系</button>
                  <button type="button" class="book-more-item" data-more-cmd="persons" data-work-id="${escapeHtml(w.work_id)}">人物设定</button>
                  <button type="button" class="book-more-item" data-more-cmd="tags" data-work-id="${escapeHtml(w.work_id)}">人工打标</button>
                  <button type="button" class="book-more-item" data-more-cmd="edit" data-work-id="${escapeHtml(w.work_id)}">编辑资料</button>
                  <button type="button" class="book-more-item" data-more-cmd="export" data-work-id="${escapeHtml(w.work_id)}">导出脉络</button>
                  <button type="button" class="book-more-item is-danger" data-more-cmd="delete" data-work-id="${escapeHtml(w.work_id)}">移入回收站</button>
                </div>
              `
                  : ""
              }
            </div>
          </div>
        </div>
      </div>

      <div class="reading-progress-track">
        <div class="reading-progress-fill" style="width: ${Math.max(0, Math.min(100, w.progress_pct || 0))}%;"></div>
      </div>
    </article>
  `;
}
