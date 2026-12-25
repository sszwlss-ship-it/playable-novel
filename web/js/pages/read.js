/* ==========================================================================
   read.js —— 书内 · 阅读页（06_页面与交互.md §三）
   --------------------------------------------------------------------------
   核心能力：
   1. 模式 A 双栏对照：左栏 recap_markdown（完整解析单换行 ### 标题、列表与 <think> 净化防护） + [q_<16hex>] 引文胶囊联动右栏原句暗金高亮
   2. 审阅闭环：就地编辑、保存（下游自动标 stale）、确认这一片、一键确认全部待审片、历史版本恢复
   3. 模式 B 原文纯读：68ch 思源宋体纸感底 + ← / → / Space 翻片 + T 切目录抽屉
   4. 页面插槽：reader.header.guide（全书导读）与 reader.margin.widgets（同时挂载 chunk 级与 work.continuation 馆员续写手稿）
   ========================================================================== */

import { store } from "../core/store.js";
import { api } from "../core/api-client.js";
import { router } from "../core/router.js";
import { bus } from "../core/events.js";
import { slots } from "../core/slot-registry.js";
import { showToast } from "../components/toast.js";
import { openAssistantDrawer } from "../components/assistant-drawer.js";
import { companionDock } from "../components/companion-dock.js";
import { ZH_CN, escapeHtml, formatChars } from "../i18n/zh-CN.js";

let drawerOpen = true;
let isEditingRecap = false;
let showRevisions = false;
let highlightedLines = new Set();
let activeLineToolNo = null;
let saveStateTimer = null;
let _freshChunkKey = "";
let _pendingChunkReq = null;
let _observedChunkStates = new Map();
let _lastReaderSignature = "";
let _readerLiveHooked = false;
let _readerSyncTimer = null;
let _readerSyncing = false;
let _readerNeedsSnapshot = false;

function findActiveRecapTask(workId, chunkIdx) {
  const tasks = Array.isArray(store.state.tasks) ? store.state.tasks : [];
  const active = tasks.filter((t) => t.work_id === workId && t.stage_key === "recap" && ["queued", "running", "paused"].includes(t.state));
  if (!active.length) return null;
  const exact = active.find((t) => t.chunk_idx === chunkIdx || t.chunk_idx === null || t.chunk_idx === undefined);
  return exact || null;
}

function recapTaskBanner(workId, curIdx, curChunk) {
  const doneState = curChunk.recap_state === "draft_ready" || curChunk.recap_state === "stale" || curChunk.recap_state === "approved";
  const localPending = Boolean(_pendingChunkReq && _pendingChunkReq.workId === workId && _pendingChunkReq.chunkIdx === curIdx);
  if (doneState) {
    if (_pendingChunkReq && _pendingChunkReq.workId === workId && _pendingChunkReq.chunkIdx === curIdx) _pendingChunkReq = null;
    return "";
  }
  const task = findActiveRecapTask(workId, curIdx);
  if (!task && !localPending && curChunk.recap_state !== "running") return "";
  if (task && _pendingChunkReq && _pendingChunkReq.workId === workId && _pendingChunkReq.chunkIdx === curIdx) _pendingChunkReq = null;
  const isPaused = task?.state === "paused";
  const isRunning = !isPaused && (curChunk.recap_state === "running" || task?.state === "running");
  const { cur = 0, total = 0, note = "" } = task?.progress || {};
  const prog = total > 1 ? `（${cur}/${total}）` : "";
  let detail = "";
  if (isPaused) {
    detail = "本片生成已暂停，继续后会重新排入模型队列";
  } else if (isRunning) {
    detail = note ? `${note}${prog}` : `模型正在处理第 ${curIdx + 1} 片，完成后会自动载入${prog}`;
  } else {
    const tasks = Array.isArray(store.state.tasks) ? store.state.tasks : [];
    const queuedLlm = tasks.filter((t) => t.state === "queued" && (t.resource === "llm" || t.stage_key === "recap"));
    const pos = task?.task_id ? queuedLlm.findIndex((t) => t.task_id === task.task_id) : -1;
    const waitTxt = pos >= 0 ? `，当前模型队列第 ${pos + 1} 位` : "";
    detail = note && note !== "已排入模型亲和波次队列"
      ? `${note}${waitTxt}`
      : `已排入生成队列${waitTxt}，等待模型槽；可以先离开本页，完成后会自动载入`;
  }
  const elapsed = _pendingChunkReq ? Math.max(0, Math.round((Date.now() - _pendingChunkReq.startedAt) / 1000)) : 0;
  return `
    <div class="card-inset process-panel" id="readerChunkTaskBanner" aria-live="polite" style="margin-bottom: var(--sp-4);">
      <div class="hero-badges-row">
        ${isPaused ? '<span class="badge badge-amber">已暂停</span>' : '<span class="btn-spinner"></span>'}
        <strong>第 ${curIdx + 1} 片故事脉络${isPaused ? "已暂停" : isRunning ? "生成中" : "排队中"}</strong>
        <span class="dim" style="font-size: var(--fs-xs);">${escapeHtml(detail)}</span>
        ${elapsed ? `<span class="mono dim" style="font-size: var(--fs-xs);">已等待 ${elapsed} 秒</span>` : ""}
        ${
          task?.task_id
            ? isPaused
              ? `<button type="button" class="btn btn-secondary btn-sm" data-resume-chunk-task="${escapeHtml(task.task_id)}">继续本片</button>`
              : task.state === "queued"
                ? `<button type="button" class="btn btn-plain btn-sm" data-pause-chunk-task="${escapeHtml(task.task_id)}">暂停本片</button>
                   <button type="button" class="btn btn-plain btn-sm" data-promote-chunk-task="${escapeHtml(task.task_id)}">优先处理</button>`
                : ""
            : ""
        }
      </div>
    </div>`;
}

function readerSignature(workId, curIdx, curChunk, dual) {
  const task = findActiveRecapTask(workId, curIdx);
  const localPending = _pendingChunkReq && _pendingChunkReq.workId === workId && _pendingChunkReq.chunkIdx === curIdx ? "1" : "";
  return [
    workId,
    curIdx,
    curChunk.recap_state,
    curChunk.recap_title || "",
    String(dual?.recap_markdown || "").length,
    (dual?.revisions || []).length,
    task ? `${task.task_id}:${task.state}:${task.progress?.cur || 0}:${task.progress?.total || 0}:${task.progress?.note || ""}` : "",
    localPending,
  ].join("|");
}

function scheduleReaderRefresh({ reload = false } = {}) {
  if (router.current.page !== "read") return;
  _readerNeedsSnapshot ||= reload;
  if (_readerSyncTimer || _readerSyncing) return;
  _readerSyncTimer = setTimeout(async () => {
    _readerSyncTimer = null;
    const route = router.current;
    const shouldReload = _readerNeedsSnapshot;
    _readerNeedsSnapshot = false;
    if (route.page !== "read") return;
    const workId = route.params.workId;
    const active = document.activeElement;
    if (isEditingRecap || document.querySelector("#readingOverviewDialog[open]")
        || (active && active.matches && active.matches("input, textarea, select"))) return;
    _readerSyncing = true;
    try {
      if (shouldReload) await api.syncFromLive();
    } catch (e) {
    } finally {
      _readerSyncing = false;
      if (_readerNeedsSnapshot) scheduleReaderRefresh();
    }
    if (router.current !== route || document.querySelector("#readingOverviewDialog[open]")) return;
    const st = store.state.structures[workId];
    if (!st || !st.chunks?.length) return;
    const idx = Math.max(0, Math.min(st.chunks.length - 1, st.reading_state?.last_chunk_idx || 0));
    const ch = st.chunks[idx];
    const dv = store.state.dualViews[ch.chunk_id] || { recap_markdown: "", revisions: [] };
    const sig = readerSignature(workId, idx, ch, dv);
    if (sig === _lastReaderSignature) return;
    const prevState = _observedChunkStates.get(ch.chunk_id);
    if (prevState && ["pending", "running"].includes(prevState) && ["draft_ready", "stale"].includes(ch.recap_state)) {
      _freshChunkKey = ch.chunk_id;
      showToast(`第 ${idx + 1} 片故事脉络已生成，已自动载入，请审阅确认`);
    } else if (prevState && ["pending", "running"].includes(prevState) && ch.recap_state === "failed") {
      showToast(`第 ${idx + 1} 片故事脉络生成失败，可点击重试这一片`, { kind: "warn" });
    }
    const root = document.getElementById("appRoot") || document.querySelector(".page-shell");
    if (root) renderReadPage(root, workId, route.query);
  }, 350);
}

function hookReaderLiveEvents() {
  if (_readerLiveHooked) return;
  _readerLiveHooked = true;
  bus.on("store.changed", (evt) => {
    if (evt?.reason === "live_sync" || evt?.reason === "task_queue_updated") scheduleReaderRefresh();
    if (evt?.reason === "task_progress" && evt.work_id === router.current.params.workId && evt.stage === "recap") {
      scheduleReaderRefresh({ reload: ["completed", "failed", "partial_failed"].includes(evt.status) });
    }
  });
}

function renderReadingOverview({ synopsis_digest: summary, volume_recaps: volumes }) {
  const renderList = (title, items) => Array.isArray(items) && items.length
    ? `<section><h3>${title}</h3><ul>${items.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul></section>`
    : "";
  const text = String(summary?.synopsis || "").trim();
  const overview = text
    ? `<section><h3>全书总纲</h3>
         ${summary.partial ? '<p class="dim">根据目前已确认的片段生成，尚未覆盖全书。</p>' : ""}
         <p style="white-space: pre-wrap;">${escapeHtml(text)}</p></section>`
    : '<p class="dim">全书总纲尚未生成。确认全书脉络后，可到加工中心更新全书资料。</p>';
  const volumeList = (volumes || []).map((volume) => `
    <details class="card-inset">
      <summary>${escapeHtml(volume.volume_title || `第 ${volume.volume_no} 卷`)}</summary>
      <p style="white-space: pre-wrap;">${escapeHtml(volume.recap_text || "")}</p>
    </details>`).join("");
  return `${overview}${renderList("看点", summary?.highlights)}${renderList("雷点", summary?.pitfalls)}
    <section><h3>分卷摘要</h3>${volumeList || '<p class="dim">暂无分卷摘要。</p>'}</section>`;
}

async function openReadingOverview(container, workId) {
  const dialog = container.querySelector("#readingOverviewDialog");
  const body = dialog.querySelector("[data-overview-body]");
  body.textContent = "正在读取全书资料…";
  dialog.showModal();
  try {
    const overview = await api.getReadingOverview(workId);
    if (dialog.open && dialog.isConnected) body.innerHTML = renderReadingOverview(overview);
  } catch (error) {
    if (dialog.open && dialog.isConnected) body.textContent = error.user_hint || error.message || "读取失败，请重新打开。";
  }
}

function optimisticApproveChunks(workId, chunkIds) {
  const structure = store.state.structures[workId];
  const idSet = new Set(chunkIds);
  const prev = [];
  for (const ch of structure?.chunks || []) {
    if (!idSet.has(ch.chunk_id)) continue;
    prev.push({ chunk_id: ch.chunk_id, recap_state: ch.recap_state });
    ch.recap_state = "approved";
    const dv = store.state.dualViews[ch.chunk_id];
    if (dv) dv.recap_state = "approved";
  }
  return () => {
    for (const p of prev) {
      const ch = structure?.chunks?.find((c) => c.chunk_id === p.chunk_id);
      if (ch) ch.recap_state = p.recap_state;
      const dv = store.state.dualViews[p.chunk_id];
      if (dv) dv.recap_state = p.recap_state;
    }
  };
}

function formatInlineRecap(text, citeState) {
  const state = citeState || { n: 0 };
  return escapeHtml(text)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/\[(q_[0-9a-f]{16})\]/gi, (_m, qid) => {
      state.n += 1;
      return `<button type="button" class="cite-mark" data-quote-id="${qid}" title="第 ${state.n} 处引文 · 点击定位右侧原句">${state.n}</button>`;
    })
    .replace(/\[§(\d+)(?:\s*[-–~至]\s*§?(\d+))?\]/g, (_m, a, b) => {
      state.n += 1;
      return `<span class="cite-mark is-broken" title="旧版句号引用 ${b ? `§${a}-§${b}` : `§${a}`} · 可在右侧原文对照">${b ? `${a}-${b}` : a}</span>`;
    })
    .replace(/\[\$(\d+)\]/g, (_m, a) => {
      state.n += 1;
      return `<span class="cite-mark is-broken" title="旧版引用标记 $${a} · 可在右侧原文对照">${a}</span>`;
    });
}

function renderRecapHtml(markdown) {
  // 前端二次防御：即便历史旧数据残留 <think> 或末尾 TITLE: 行，也在渲染层干净剥离
  const cleaned = String(markdown || "")
    .replace(/<(?:think|thinking|reasoning)>[\s\S]*?<\/(?:think|thinking|reasoning)>/gi, "")
    .replace(/<(?:think|thinking|reasoning)>[\s\S]*$/gi, "")
    .replace(/^\s*(?:TITLE|标题)\s*[:：].*$/gim, "")
    .trim();

  const lines = cleaned.split(/\r?\n/);
  const out = [];
  const citeState = { n: 0 };
  let paraBuf = [];
  let listBuf = [];

  const flushPara = () => {
    if (paraBuf.length) {
      out.push(`<p>${formatInlineRecap(paraBuf.join(" "), citeState)}</p>`);
      paraBuf = [];
    }
  };
  const flushList = () => {
    if (listBuf.length) {
      out.push(`<ul style="padding-left: var(--sp-4); margin: var(--sp-2) 0; display: flex; flex-direction: column; gap: var(--sp-1);">${listBuf.map((li) => `<li>${formatInlineRecap(li, citeState)}</li>`).join("")}</ul>`);
      listBuf = [];
    }
  };

  for (const rawLine of lines) {
    const trimmed = rawLine.trim();
    if (!trimmed) {
      flushPara();
      flushList();
      continue;
    }
    const hMatch = trimmed.match(/^#{1,4}\s+(.+)$/);
    if (hMatch) {
      flushPara();
      flushList();
      out.push(`<h3>${formatInlineRecap(hMatch[1].trim(), citeState)}</h3>`);
      continue;
    }
    const liMatch = trimmed.match(/^[-*•]\s+(.+)$/);
    if (liMatch) {
      flushPara();
      listBuf.push(liMatch[1].trim());
      continue;
    }
    flushList();
    paraBuf.push(trimmed);
  }
  flushPara();
  flushList();
  return out.join("");
}

function copyTextFallback(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).catch(() => {});
    return;
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand("copy");
  } catch (e) {}
  document.body.removeChild(ta);
}

export function renderReadPage(container, workId, query = {}) {
  container.className = "page-shell is-book-page";
  const work = store.getWork(workId);
  if (!work) {
    container.innerHTML = `
      <div class="empty">
        <span class="empty-icon"><i data-lucide="book-x" class="ico-24"></i></span>
        <h2 class="empty-title">未找到该部藏书</h2>
        <button type="button" class="btn btn-secondary" id="btnMissingBack">${ZH_CN.nav.backToShelf}</button>
      </div>
    `;
    container.querySelector("#btnMissingBack")?.addEventListener("click", () => router.backToShelf());
    if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
    return;
  }

  const structure = store.state.structures[workId];
  if (!structure || !structure.chunks?.length) {
    container.innerHTML = `
      <div class="reader-workspace">
        <div class="empty card" style="width: 100%;">
          <span class="empty-icon"><i data-lucide="sparkles" class="ico-24"></i></span>
          <h2 class="empty-title">${escapeHtml(ZH_CN.empty.noRecapTitle)}</h2>
          <p class="empty-desc">《${escapeHtml(work.title)}》已完成入库，排入故事脉络任务后即可开启双栏对照精读</p>
          <button type="button" class="btn btn-primary" id="btnStartRecapTask">开始生成故事脉络</button>
        </div>
      </div>
    `;
    container.querySelector("#btnStartRecapTask")?.addEventListener("click", async () => {
      await api.enqueueTask({ work_id: workId, stage_key: "recap" });
      showToast(`已为《${work.title}》排入故事脉络任务`);
      router.go("#/tasks");
    });
    if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
    return;
  }

  if (query.chunk !== undefined) {
    const idx = Number(query.chunk);
    if (!Number.isNaN(idx) && idx >= 0 && idx < structure.chunks.length) {
      structure.reading_state.last_chunk_idx = idx;
    }
  }

  const rs = structure.reading_state;
  const mode = rs.preferred_mode || "dual";
  const curIdx = Math.max(0, Math.min(structure.chunks.length - 1, rs.last_chunk_idx || 0));
  const curChunk = structure.chunks[curIdx];
  const dual = store.state.dualViews[curChunk.chunk_id] || {
    chunk_id: curChunk.chunk_id,
    chunk_idx: curChunk.chunk_idx,
    recap_title: curChunk.recap_title,
    recap_state: curChunk.recap_state,
    recap_markdown: "该片脉络正在准备中。",
    quotes: [],
    source_lines: [{ line_no: 1, text: `《${work.title}》 ${curChunk.chapter_range} 原文片段。` }],
    revisions: [],
  };

  if (query.quote) {
    const qHit = (dual.quotes || []).find((q) => q.quote_id === query.quote);
    if (qHit) {
      highlightedLines = new Set([qHit.line_start]);
    }
  }

  hookReaderLiveEvents();
  _lastReaderSignature = readerSignature(workId, curIdx, curChunk, dual);
  _observedChunkStates.set(curChunk.chunk_id, curChunk.recap_state);

  const draftChunks = structure.chunks.filter((c) => c.recap_state === "draft_ready");
  const fontSize = store.state.settings.reader_font_size || 15;

  const statePillMap = {
    approved: { cls: "pill-completed", text: "已确认" },
    draft_ready: { cls: "pill-partial_failed", text: "草稿待确认" },
    pending: { cls: "pill-queued", text: "待生成脉络" },
    running: { cls: "pill-running", text: "正在生成" },
    failed: { cls: "pill-failed", text: "生成失败" },
    stale: { cls: "pill-stale", text: "上游已改 · 待重建" },
  };
  const pillInfo = statePillMap[curChunk.recap_state] || statePillMap.draft_ready;

  container.innerHTML = `
    <!-- 顶栏下方阅读器工具条 -->
    <div class="reader-toolbar">
      <div class="reader-toolbar-inner">
        <div class="hero-badges-row">
          <button type="button" class="btn btn-outline btn-sm" id="btnToggleChunkDrawer" title="快捷键 T">
            <i data-lucide="panel-left" class="ico-16"></i>
            <span>片目录</span>
            <span class="kbd">T</span>
          </button>

          <div class="segmented" role="group" aria-label="阅读模式切换">
            <button type="button" class="seg-btn ${mode === "dual" ? "is-active" : ""}" data-read-mode="dual">双栏对照</button>
            <button type="button" class="seg-btn ${mode === "plain" ? "is-active" : ""}" data-read-mode="plain">原文纯读</button>
          </div>

          <div class="stepper" title="阅读字号调节">
            <button type="button" class="stepper-btn" id="btnFontDec" aria-label="减小字号">−</button>
            <input class="stepper-input" type="text" readonly value="${fontSize}px" aria-label="当前字号" />
            <button type="button" class="stepper-btn" id="btnFontInc" aria-label="增大字号">+</button>
          </div>
        </div>

        <div class="hero-badges-row">
          ${
            draftChunks.length > 0
              ? `
            <span class="badge badge-amber mono">${draftChunks.length} 片待确认</span>
            <button type="button" class="btn btn-secondary btn-sm" id="btnApproveAllReady">
              确认本书全部待审片
            </button>
          `
              : `<span class="badge badge-gold">已审片全部就绪</span>`
          }
          <button type="button" class="btn btn-outline btn-sm" id="btnReprocessWork" title="正文整段重复/切片异常时重跑清洗、折叠重复段并重切章节与切片（会重置阅读进度）">
            <i data-lucide="refresh-cw" class="ico-16"></i>
            <span>重跑切片</span>
          </button>
          <button type="button" class="btn btn-outline btn-sm" id="btnRedecodeWork" title="源稿编码识别错导致乱码时，从原始稿重新识别编码并重跑清洗切片">
            <i data-lucide="file-search" class="ico-16"></i>
            <span>重识别编码</span>
          </button>
          <button type="button" class="btn btn-outline btn-sm" id="btnExportWorkRecap">
            <i data-lucide="download" class="ico-16"></i>
            <span>导出脉络</span>
          </button>
          <button type="button" class="btn btn-outline btn-sm" id="btnReadingOverview">全书总纲（含剧透）</button>
        </div>
      </div>
    </div>

    <dialog class="modal" id="readingOverviewDialog" aria-labelledby="readingOverviewTitle">
      <div class="modal-head">
        <h2 class="modal-title" id="readingOverviewTitle">全书资料（含剧透）</h2>
        <form method="dialog"><button type="submit" class="btn btn-outline btn-sm" autofocus>关闭</button></form>
      </div>
      <div class="modal-body dossier-stack" data-overview-body aria-live="polite"></div>
    </dialog>

    <div class="reader-workspace">
      <!-- 左侧片目录抽屉 -->
      ${
        drawerOpen
          ? `
        <aside class="chunk-sidebar" aria-label="切片目录">
          <div class="chunk-sidebar-head">
            <span>全书切片（<span class="mono">${structure.chunks.length} 片</span>）</span>
            <span class="dim mono" style="font-size: var(--fs-xs);">第 ${curIdx + 1} 片</span>
          </div>
          <div class="chunk-list">
            ${structure.chunks
              .map(
                (ch) => `
              <button type="button" class="chunk-item" data-jump-chunk="${ch.chunk_idx}" data-current="${ch.chunk_idx === curIdx ? "true" : "false"}">
                <div style="min-width: 0; flex: 1;">
                  <div class="mono" style="font-size: var(--fs-xs); color: var(--gold);">第 ${ch.chunk_idx + 1} 片 · ${escapeHtml(ch.chapter_range)}</div>
                  <div style="white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: var(--text-main);">
                    ${escapeHtml(ch.recap_title)}
                  </div>
                </div>
                <span class="chunk-dot" data-state="${escapeHtml(ch.recap_state)}"></span>
              </button>
            `
              )
              .join("")}
          </div>
        </aside>
      `
          : ""
      }

      <!-- 中央阅读舞台 -->
      <div class="reader-center" style="font-size: ${fontSize}px;">
        <!-- 顶部全书导读插槽（reader.header.guide） -->
        <details class="fold" open>
          <summary>全书导读与阅读提示（可折叠）</summary>
          <div class="fold-body">
            <div data-slot="reader.header.guide" data-target-kind="work" data-target-id="${escapeHtml(workId)}"></div>
          </div>
        </details>

        ${recapTaskBanner(workId, curIdx, curChunk)}

        ${
          curChunk.recap_state === "failed"
            ? `
          <div class="card-inset" style="border-color: var(--red); display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap;">
            <div>
              <div class="hero-badges-row">
                <span class="pill pill-failed">本片生成失败</span>
                <strong>第 ${curIdx + 1} 片 · ${escapeHtml(curChunk.chapter_range)}</strong>
              </div>
              <p class="section-sub" style="color: var(--text-main); margin-top: var(--sp-1);">
                ${escapeHtml(curChunk.error_hint || "重试这一片通常能修好")}
              </p>
            </div>
            <button type="button" class="btn btn-secondary" id="btnRetryFailedChunk">重试这一片</button>
          </div>
        `
            : ""
        }

        ${
          mode === "dual"
            ? `
          <div class="dual-columns">
            <!-- 左栏：故事脉络与审阅操作 -->
            <section class="reader-pane" aria-label="故事脉络栏">
              <div class="reader-pane-head">
                <div>
                  <div class="hero-badges-row">
                    <span class="mono" style="font-size: var(--fs-xs); color: var(--gold);">第 ${curIdx + 1} / ${structure.chunks.length} 片</span>
                    <span class="pill ${pillInfo.cls}">${pillInfo.text}</span>
                    ${curChunk.quality_score ? `<span class="badge mono">格式与引文 ${curChunk.quality_score} 分</span>` : ""}
                    ${curChunk.actual_model ? `<span class="badge mono">${curChunk.route_fallback ? "改用 " : "模型 "}${escapeHtml(curChunk.actual_model)}</span>` : ""}
                  </div>
                  <h2 class="serif" style="font-size: var(--fs-h2); margin-top: var(--sp-1);">${escapeHtml(dual.recap_title)}</h2>
                </div>

                <div class="hero-badges-row">
                  ${
                    curChunk.recap_state === "pending"
                      ? `<button type="button" class="btn btn-secondary btn-sm" id="btnGenerateThisChunk">生成本片脉络</button>`
                      : ""
                  }
                  <button type="button" class="btn btn-outline btn-sm" id="btnToggleEditRecap">
                    ${isEditingRecap ? "取消编辑" : "编辑"}
                  </button>
                  ${
                    curChunk.recap_state === "draft_ready" || curChunk.recap_state === "stale"
                      ? `<button type="button" class="btn btn-primary btn-sm" id="btnApproveThisChunk">确认这一片</button>`
                      : ""
                  }
                  <button type="button" class="btn btn-plain btn-sm" id="btnToggleRevisions">
                    历史版本（<span class="mono">${(dual.revisions || []).length}</span>）
                  </button>
                </div>
              </div>

              ${
                showRevisions
                  ? `
                <div class="card-inset" style="margin-bottom: var(--sp-4); display: flex; flex-direction: column; gap: var(--sp-2);">
                  <strong style="font-size: var(--fs-xs); color: var(--gold);">历史修订列表（点击可恢复到该版本）</strong>
                  ${
                    (dual.revisions || []).length === 0
                      ? `<span class="dim" style="font-size: var(--fs-xs);">当前为首版脉络，尚无人工修订历史</span>`
                      : (dual.revisions || [])
                          .map(
                            (rev) => `
                        <div style="display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2); font-size: var(--fs-xs);">
                          <span><strong class="mono">v${rev.revision_no}</strong> · ${escapeHtml(rev.recap_title)}（${escapeHtml(rev.created_by)}）</span>
                          <button type="button" class="btn btn-secondary btn-sm" data-restore-rev="${rev.revision_no}">恢复此版</button>
                        </div>
                      `
                          )
                          .join("")
                  }
                </div>
              `
                  : ""
              }

              ${
                isEditingRecap
                  ? `
                <div style="display: flex; flex-direction: column; gap: var(--sp-3);">
                  <input class="input" id="editRecapTitleIn" value="${escapeHtml(dual.recap_title)}" />
                  <textarea class="textarea" id="editRecapMdIn" style="min-height: 260px; font-family: var(--font-ui);">${escapeHtml(dual.recap_markdown)}</textarea>
                  <div class="hero-badges-row" style="justify-content: flex-end;">
                    <button type="button" class="btn btn-primary btn-sm" id="btnSaveRecapEdit">保存脉络修订</button>
                  </div>
                </div>
              `
                  : `<div class="recap-prose ${_freshChunkKey === curChunk.chunk_id ? "recap-fresh" : ""}">${renderRecapHtml(dual.recap_markdown)}</div>`
              }

              <div class="section-head" style="margin-top: var(--sp-6); padding-top: var(--sp-3); border-top: 1px solid var(--border-subtle);">
                <button type="button" class="btn btn-outline btn-sm" id="btnPrevChunk" ${curIdx === 0 ? 'disabled title="已是第一片"' : ""}>← 上一片</button>
                <span class="dim mono" style="font-size: var(--fs-xs);">${formatChars(curChunk.char_count)}</span>
                <button type="button" class="btn btn-outline btn-sm" id="btnNextChunk" ${curIdx >= structure.chunks.length - 1 ? 'disabled title="已是最后一片"' : ""}>下一片 →</button>
              </div>
            </section>

            <!-- 右栏：带行号原文与原句回溯高亮 -->
            <section class="reader-pane" aria-label="原文对照栏">
              <div class="reader-pane-head">
                <div>
                  <span class="section-eyebrow">VERBATIM SOURCE · 原著行号对账</span>
                  <strong class="serif">${escapeHtml(curChunk.chapter_range)}</strong>
                </div>
                <span class="dim" style="font-size: var(--fs-xs);">点左栏引文锚点自动滚动高亮；点任意原句可复制或考据</span>
              </div>

              <div class="source-lines-box" id="sourceLinesBox">
                ${(dual.source_lines || [])
                  .map(
                    (ln) => `
                  <div class="source-line ${highlightedLines.has(ln.line_no) ? "is-highlighted" : ""}" data-line-no="${ln.line_no}">
                    <span class="source-line-no">${ln.line_no}</span>
                    <div class="source-line-text">
                      <div>${escapeHtml(ln.text)}</div>
                      ${
                        activeLineToolNo === ln.line_no
                          ? `
                        <div class="line-mini-tools">
                          <button type="button" class="btn btn-secondary btn-sm" data-ask-line="${ln.line_no}">看关联资料</button>
                          <button type="button" class="btn btn-outline btn-sm" data-copy-line="${escapeHtml(ln.text)}">复制原句</button>
                        </div>
                      `
                          : ""
                      }
                    </div>
                  </div>
                `
                  )
                  .join("")}
              </div>
            </section>
          </div>
        `
            : `
          <!-- 模式 B：68ch 原文纯读 -->
          <section class="plain-paper-wrap" aria-label="原文纯读纸张">
            <div class="section-head" style="margin-bottom: var(--sp-6); padding-bottom: var(--sp-3); border-bottom: 1px solid var(--border-subtle);">
              <div>
                <span class="mono" style="font-size: var(--fs-xs); color: var(--gold);">第 ${curIdx + 1} / ${structure.chunks.length} 片 · ${escapeHtml(curChunk.chapter_range)}</span>
                <h2 class="serif" style="font-size: var(--fs-h1); margin-top: var(--sp-1);">${escapeHtml(dual.recap_title)}</h2>
              </div>
              <span class="dim" style="font-size: var(--fs-xs);">按 ← / → 或空格键翻片</span>
            </div>
            <div class="plain-paper-prose">
              ${(dual.source_lines || []).map((ln) => `<p>${escapeHtml(ln.text)}</p>`).join("")}
            </div>
            <div style="margin-top: var(--sp-8);">
              <div class="progress-rail">
                <div class="progress-fill" style="width: ${Math.round(((curIdx + 1) / structure.chunks.length) * 100)}%;"></div>
              </div>
              <div class="section-head" style="margin-top: var(--sp-3);">
                <button type="button" class="btn btn-outline btn-sm" id="btnPrevChunk" ${curIdx === 0 ? 'disabled title="已是第一片"' : ""}>← 上一片</button>
                <span class="mono dim" style="font-size: var(--fs-xs);">全书进度 ${Math.round(((curIdx + 1) / structure.chunks.length) * 100)}%</span>
                <button type="button" class="btn btn-outline btn-sm" id="btnNextChunk" ${curIdx >= structure.chunks.length - 1 ? 'disabled title="已是最后一片"' : ""}>下一片 →</button>
              </div>
            </div>
          </section>
        `
        }
      </div>

      <!-- 右侧扩展挂载栏（同时挂载本片 chunk.lore/动态扩展 与作品级 work.continuation 馆员续写手稿） -->
      ${
        mode === "dual"
          ? `
        <aside class="reader-margin-rail" aria-label="本片考据与扩展插槽">
          <div data-slot="reader.margin.widgets" data-target-kind="chunk" data-target-id="${escapeHtml(curChunk.chunk_id)}"></div>
          <div data-slot="reader.margin.widgets" data-target-kind="work" data-target-id="${escapeHtml(workId)}"></div>
        </aside>
      `
          : ""
      }
    </div>
  `;

  slots.mountAllSlots(container);

  if (_freshChunkKey === curChunk.chunk_id) {
    setTimeout(() => {
      const el = container.querySelector(".recap-fresh");
      if (el) el.classList.remove("recap-fresh");
      if (_freshChunkKey === curChunk.chunk_id) _freshChunkKey = "";
    }, 2600);
  }

  if (highlightedLines.size > 0) {
    const firstNo = Array.from(highlightedLines)[0];
    const targetEl = container.querySelector(`[data-line-no="${firstNo}"]`);
    if (targetEl) {
      setTimeout(() => targetEl.scrollIntoView({ behavior: "smooth", block: "center" }), 60);
    }
  }

  /* 500ms 防抖将阅读进度与模式真实落库 PUT /api/v2/works/{id}/reading-state */
  const saveReadingProgress = () => {
    clearTimeout(saveStateTimer);
    saveStateTimer = setTimeout(() => {
      api.saveReadingState(workId, {
        preferred_mode: rs.preferred_mode || "dual",
        last_chunk_idx: rs.last_chunk_idx || 0,
        last_chapter_idx: rs.last_chapter_idx || 0,
      });
    }, 500);
  };

  const switchChunk = (nextIdx) => {
    if (nextIdx < 0) {
      showToast("已经是第一片了");
      return;
    }
    if (nextIdx >= structure.chunks.length) {
      showToast("已经是最后一片了");
      return;
    }
    rs.last_chunk_idx = nextIdx;
    isEditingRecap = false;
    showRevisions = false;
    highlightedLines.clear();
    activeLineToolNo = null;
    saveReadingProgress();
    renderReadPage(container, workId);
  };

  container.querySelector("#btnToggleChunkDrawer")?.addEventListener("click", () => {
    drawerOpen = !drawerOpen;
    renderReadPage(container, workId);
  });

  container.querySelectorAll("[data-read-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      rs.preferred_mode = btn.dataset.readMode;
      saveReadingProgress();
      renderReadPage(container, workId);
    });
  });

  container.querySelector("#btnFontDec")?.addEventListener("click", () => {
    const nextSz = Math.max(13, fontSize - 1);
    api.saveSettings({ reader_font_size: nextSz });
    renderReadPage(container, workId);
  });
  container.querySelector("#btnFontInc")?.addEventListener("click", () => {
    const nextSz = Math.min(20, fontSize + 1);
    api.saveSettings({ reader_font_size: nextSz });
    renderReadPage(container, workId);
  });

  container.querySelectorAll("[data-jump-chunk]").forEach((btn) => {
    btn.addEventListener("click", () => switchChunk(Number(btn.dataset.jumpChunk)));
  });
  container.querySelector("#btnPrevChunk")?.addEventListener("click", () => switchChunk(curIdx - 1));
  container.querySelector("#btnNextChunk")?.addEventListener("click", () => switchChunk(curIdx + 1));

  const handleQuoteClick = (qid) => {
    const qObj = (dual.quotes || []).find((q) => q.quote_id === qid);
    if (!qObj) {
      showToast(`引文锚点 ${qid} 已记录，对应原句位于本片`, { kind: "info" });
      return;
    }
    highlightedLines = new Set();
    for (let ln = qObj.line_start; ln <= qObj.line_end; ln++) {
      highlightedLines.add(ln);
    }
    renderReadPage(container, workId);
  };

  container.querySelectorAll("[data-quote-id]").forEach((btn) => {
    btn.addEventListener("click", () => handleQuoteClick(btn.dataset.quoteId));
  });
  container.querySelectorAll("[data-quote-jump]").forEach((btn) => {
    btn.addEventListener("click", () => handleQuoteClick(btn.dataset.quoteJump));
  });

  container.querySelectorAll(".source-line").forEach((row) => {
    row.addEventListener("click", (ev) => {
      if (ev.target.closest("button")) return;
      const ln = Number(row.dataset.lineNo);
      activeLineToolNo = activeLineToolNo === ln ? null : ln;
      renderReadPage(container, workId);
    });
  });
  container.querySelectorAll("[data-copy-line]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      copyTextFallback(btn.dataset.copyLine);
      showToast("已复制该行原著字句");
    });
  });
  container.querySelectorAll("[data-ask-line]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openAssistantDrawer("companion");
    });
  });

  container.querySelectorAll("[data-ext-rewrite]").forEach((btn) => {
    btn.addEventListener("click", () => openAssistantDrawer("writer"));
  });
  container.querySelectorAll("[data-ext-edit]").forEach((btn) => {
    btn.addEventListener("click", () => {
      showToast("可在设置 › 扩展或通过写作助手提案修订该扩展条目");
    });
  });
  container.querySelectorAll("[data-play-synth]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (Ctx) {
        const ctx = new Ctx();
        [261.63, 329.63, 392.0].forEach((f, i) => {
          const osc = ctx.createOscillator();
          const g = ctx.createGain();
          osc.type = "sine";
          osc.frequency.value = f;
          g.gain.setValueAtTime(0.001, ctx.currentTime);
          g.gain.exponentialRampToValueAtTime(0.03 / (i + 1), ctx.currentTime + 0.25);
          g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 1.8);
          osc.connect(g);
          g.connect(ctx.destination);
          osc.start();
          osc.stop(ctx.currentTime + 1.9);
        });
      }
      showToast(`正在试听扩展音轨：${btn.dataset.trackName}`);
    });
  });

  container.querySelector("#btnGenerateThisChunk")?.addEventListener("click", async () => {
    _pendingChunkReq = { workId, chunkIdx: curIdx, startedAt: Date.now() };
    renderReadPage(container, workId);
    try {
      await api.enqueueTask({ work_id: workId, stage_key: "recap", chunk_idx: curIdx });
      showToast(`已排入第 ${curIdx + 1} 片故事脉络生成任务`);
    } catch (err) {
      _pendingChunkReq = null;
      showToast(err?.user_hint || err?.message || "排入脉络任务失败", { kind: "warn" });
    }
    if (router.current.page === "read" && router.current.params.workId === workId) renderReadPage(container, workId);
  });

  container.querySelectorAll("[data-pause-chunk-task]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api.pauseTask(btn.dataset.pauseChunkTask);
        showToast("已暂停本片生成，可随时继续");
      } catch (err) {
        showToast(err?.user_hint || err?.message || "暂停未完成", { kind: "warn" });
      }
      if (router.current.page === "read" && router.current.params.workId === workId) renderReadPage(container, workId);
    });
  });

  container.querySelectorAll("[data-resume-chunk-task]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api.resumeTask(btn.dataset.resumeChunkTask);
        showToast("已继续本片生成");
      } catch (err) {
        showToast(err?.user_hint || err?.message || "继续未完成", { kind: "warn" });
      }
      if (router.current.page === "read" && router.current.params.workId === workId) renderReadPage(container, workId);
    });
  });

  container.querySelectorAll("[data-promote-chunk-task]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api.adjustTaskPriority(btn.dataset.promoteChunkTask, 95);
        showToast("已把本片提到最前，下一位模型空出就生成");
      } catch (err) {
        showToast(err?.user_hint || err?.message || "调整优先级失败", { kind: "warn" });
      }
      if (router.current.page === "read" && router.current.params.workId === workId) renderReadPage(container, workId);
    });
  });

  container.querySelector("#btnToggleEditRecap")?.addEventListener("click", () => {
    isEditingRecap = !isEditingRecap;
    renderReadPage(container, workId);
  });
  container.querySelector("#btnSaveRecapEdit")?.addEventListener("click", async () => {
    const newTitle = container.querySelector("#editRecapTitleIn").value.trim() || dual.recap_title;
    const newMd = container.querySelector("#editRecapMdIn").value.trim() || dual.recap_markdown;
    await api.saveChunkRecap(workId, curChunk.chunk_id, { recap_title: newTitle, recap_markdown: newMd });
    isEditingRecap = false;
    showToast("已保存本片脉络修订，依赖该片的下游关系已标为待重建");
    renderReadPage(container, workId);
  });

  container.querySelector("#btnApproveThisChunk")?.addEventListener("click", async () => {
    const undo = optimisticApproveChunks(workId, [curChunk.chunk_id]);
    renderReadPage(container, workId);
    try {
      await api.approveChunk(workId, curChunk.chunk_id);
      showToast("本片已确认，现在可以跑关系或人物档案了");
    } catch (err) {
      undo();
      showToast(err.user_hint || err.message, { kind: "error" });
    }
    renderReadPage(container, workId);
  });

  container.querySelector("#btnApproveAllReady")?.addEventListener("click", async () => {
    const readyIds = structure.chunks.filter((c) => c.recap_state === "draft_ready").map((c) => c.chunk_id);
    const undo = optimisticApproveChunks(workId, readyIds);
    renderReadPage(container, workId);
    try {
      const res = await api.approveChunk(workId, curChunk.chunk_id, { all_ready: true });
      showToast(`已确认本书全部 ${res.approved_count} 片待审脉络`);
    } catch (err) {
      undo();
      showToast(err.user_hint || err.message, { kind: "error" });
    }
    renderReadPage(container, workId);
  });

  container.querySelector("#btnToggleRevisions")?.addEventListener("click", () => {
    showRevisions = !showRevisions;
    renderReadPage(container, workId);
  });

  container.querySelectorAll("[data-restore-rev]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const no = Number(btn.dataset.restoreRev);
      const rev = (dual.revisions || []).find((r) => r.revision_no === no);
      if (rev) {
        await api.saveChunkRecap(workId, curChunk.chunk_id, {
          recap_title: rev.recap_title,
          recap_markdown: rev.recap_markdown,
        });
        showRevisions = false;
        showToast(`已恢复至历史版本 v${no}`);
        renderReadPage(container, workId);
      }
    });
  });

  container.querySelector("#btnRetryFailedChunk")?.addEventListener("click", async () => {
    _pendingChunkReq = { workId, chunkIdx: curIdx, startedAt: Date.now() };
    renderReadPage(container, workId);
    try {
      await api.enqueueTask({ work_id: workId, stage_key: "recap", chunk_idx: curIdx });
      showToast(`已重试第 ${curIdx + 1} 片并解除等人冻结`);
    } catch (err) {
      _pendingChunkReq = null;
      showToast(err?.user_hint || err?.message || "重试排入失败", { kind: "warn" });
    }
    if (router.current.page === "read" && router.current.params.workId === workId) renderReadPage(container, workId);
  });

  const runReprocess = async (mode, label) => {
    const tip =
      mode === "redecode"
        ? "将从原始稿重新识别文本编码，并重跑清洗、折叠重复段、重切章节与切片，同时重置本书阅读进度。是否继续？"
        : "将重新清洗现有正文（折叠整段重复正文）、重切章节与切片，并重置本书阅读进度。是否继续？";
    if (!window.confirm(tip)) return;
    try {
      const res = await api.reprocessWork(workId, mode);
      if (res?.status === "blocked") {
        showToast("仍检测到相邻章节正文高度重复，已中止：请检查源稿是否被整段重复粘贴", { kind: "warn" });
        return;
      }
      showToast(`已${label}：${res?.chapter_count ?? 0} 章 / ${res?.chunk_count ?? 0} 片`);
      renderReadPage(container, workId);
    } catch (err) {
      showToast(err?.user_hint || err?.message || `${label}失败`, { kind: "warn" });
    }
  };
  container.querySelector("#btnReprocessWork")?.addEventListener("click", () => runReprocess("reclean", "重跑切片"));
  container.querySelector("#btnRedecodeWork")?.addEventListener("click", () => runReprocess("redecode", "重识别编码"));
  container.querySelector("#btnReadingOverview")?.addEventListener("click", () => openReadingOverview(container, workId));

  container.querySelector("#btnExportWorkRecap")?.addEventListener("click", async () => {
    const md = await api.exportWorkMarkdownAsync(workId);
    const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
    const u = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = u;
    a.download = `${work.title}_已确认故事脉络.md`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(u), 1000);
    showToast("已导出已确认故事脉络 Markdown");
  });

  if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
}

export function handleReaderShortcut(key) {
  if (document.querySelector("#readingOverviewDialog[open]")) return false;
  if (router.current.page !== "read") return false;
  const workId = router.current.params.workId;
  const st = store.state.structures[workId];
  const root = document.getElementById("appRoot");
  if (!st || !root) return false;

  if (key === "t" || key === "T") {
    drawerOpen = !drawerOpen;
    renderReadPage(root, workId);
    return true;
  }
  const cur = st.reading_state.last_chunk_idx || 0;
  if (key === "ArrowLeft" && cur > 0) {
    st.reading_state.last_chunk_idx = cur - 1;
    api.saveReadingState(workId, st.reading_state);
    renderReadPage(root, workId);
    return true;
  }
  if ((key === "ArrowRight" || key === " ") && cur < st.chunks.length - 1) {
    st.reading_state.last_chunk_idx = cur + 1;
    api.saveReadingState(workId, st.reading_state);
    renderReadPage(root, workId);
    return true;
  }
  return false;
}
