/* ==========================================================================
   header.js —— 顶部固定导航（64px 主导航 & 56px 书内三页签顶栏）
   --------------------------------------------------------------------------
   严格落实 06 §0.1 注意力预算与 05 §三（一页最多 1 个主按钮）：
   - 阅读页（#/work/.../read）：静默顶栏任务跳字与红点，不打扰沉浸精读
   - 书架页（#/shelf）：仅在 N > 0 时显示安静琥珀胶囊「待你拍板 N」，N=0 彻底隐藏（0px）
   ========================================================================== */

import { store } from "../core/store.js";
import { api } from "../core/api-client.js";
import { router } from "../core/router.js";
import { bus } from "../core/events.js";
import { showToast } from "./toast.js";
import { openImportModal, openTaskQueueModal, openConfirmModal } from "./modals.js";
import { openAssistantDrawer } from "./assistant-drawer.js";
import { ZH_CN, escapeHtml, formatChars } from "../i18n/zh-CN.js";

let gpuMenuOpen = false;
let searchTimer = null;

function formatGpuCapsuleText(sch) {
  if (sch.paused && sch.gpu_state === "GPU_IDLE") {
    return "空闲 · 已释显存";
  }
  if (sch.gpu_state === "GPU_LLM_ACTIVE") {
    return `${sch.active_model} · ${(sch.vram_used_mb / 1024).toFixed(1)}G`;
  }
  if (sch.gpu_state === "GPU_COMFY_ACTIVE") {
    return `生图 ${sch.current?.cur || 1}/${sch.current?.total || 6}`;
  }
  return ZH_CN.gpu.idle;
}

export function renderHeader() {
  const header = document.getElementById("globalHeader");
  if (!header) return;

  const r = router.current;
  const sch = store.state.scheduler;
  const inbox = store.getAttentionInbox();
  const isQuietRead = router.isQuietReader();

  if (r.isBookPage) {
    const work = store.getWork(r.params.workId);
    header.innerHTML = `
      <div class="nav-inner is-book-bar">
        <div class="book-nav-left">
          <button type="button" class="btn btn-outline btn-sm" id="btnBackToShelf">
            ${escapeHtml(ZH_CN.nav.backToShelf)}
          </button>
          <span class="book-nav-title">${escapeHtml(work ? `《${work.title}》` : "作品详情")}</span>
          ${work ? `<span class="dim" style="font-size: var(--fs-xs);">${escapeHtml(work.author)}</span>` : ""}
        </div>

        <nav class="book-tabs" aria-label="书内页签">
          <button type="button" class="book-tab ${r.page === "persons" ? "is-active" : ""}" data-book-tab="persons">
            <i data-lucide="users" class="ico-16"></i>
            <span>${ZH_CN.nav.tabPersons}</span>
          </button>
          <button type="button" class="book-tab ${r.page === "relations" ? "is-active" : ""}" data-book-tab="relations">
            <i data-lucide="git-fork" class="ico-16"></i>
            <span>${ZH_CN.nav.tabRelations}</span>
          </button>
          <button type="button" class="book-tab ${r.page === "read" ? "is-active" : ""}" data-book-tab="read">
            <i data-lucide="book-open" class="ico-16"></i>
            <span>${ZH_CN.nav.tabRead}</span>
          </button>
        </nav>

        <div class="nav-actions">
          ${
            isQuietRead
              ? `<span class="dim" style="font-size: var(--fs-xs);">沉浸静默保护中</span>`
              : renderGpuStatusCluster(sch)
          }
          <button type="button" class="btn btn-secondary btn-sm" id="btnBookOpenAssistant">
            <i data-lucide="bot" class="ico-16"></i>
            <span>${escapeHtml(
              r.page === "read"
                ? store.state.settings.assistant_names.companion
                : store.state.settings.assistant_names.steward
            )}</span>
          </button>
        </div>
      </div>
    `;

    header.querySelector("#btnBackToShelf")?.addEventListener("click", () => router.backToShelf());
    header.querySelectorAll("[data-book-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        router.go(`#/work/${encodeURIComponent(r.params.workId)}/${btn.dataset.bookTab}?from=shelf`);
      });
    });
    header.querySelector("#btnBookOpenAssistant")?.addEventListener("click", () => {
      openAssistantDrawer(r.page === "read" ? "companion" : "steward");
    });
  } else {
    const activeChannel = store.shelfMemory.channel || "all";
    const runningCount = store.state.tasks.filter((t) => t.state === "running" || t.state === "queued").length;

    header.innerHTML = `
      <div class="nav-inner">
        <div class="hero-badges-row" style="gap: var(--sp-3); flex-shrink: 0;">
          <button type="button" class="brand-btn" id="btnBrandHome" title="回到书架首页">
            <span class="brand-mark-box">
              <i data-lucide="sparkles" class="ico-16"></i>
            </span>
            <span>
              <span class="brand-name">${ZH_CN.appName}</span>
              <span class="brand-sub-en">${ZH_CN.appSub}</span>
            </span>
          </button>

          ${
            r.page === "shelf"
              ? `<nav class="channel-pills" aria-label="分馆频道">
                  ${ZH_CN.channels
                    .map(
                      (ch) => `
                    <button type="button" class="channel-pill ${activeChannel === ch.key ? "is-active" : ""}" data-channel-key="${ch.key}">
                      ${escapeHtml(ch.label)}
                    </button>
                  `
                    )
                    .join("")}
                </nav>`
              : `<nav class="channel-pills" aria-label="全局主导航">
                  <button type="button" class="channel-pill" data-go-hash="#/shelf">书架</button>
                  <button type="button" class="channel-pill ${r.page === "tasks" ? "is-active" : ""}" data-go-hash="#/tasks">加工中心</button>
                  <button type="button" class="channel-pill ${r.page === "governance" ? "is-active" : ""}" data-go-hash="#/governance">标题编组</button>
                  <button type="button" class="channel-pill ${r.page === "settings" ? "is-active" : ""}" data-go-hash="#/settings">设置</button>
                </nav>`
          }
        </div>

        <div class="search-wrap">
          <div class="search-shell">
            <i data-lucide="search" class="ico-16 dim"></i>
            <input
              id="globalSearchInput"
              class="search-input"
              type="text"
              autocomplete="off"
              value="${escapeHtml(store.shelfMemory.q || "")}"
              placeholder="搜书名、作者、标签…"
            />
            ${
              store.shelfMemory.q
                ? `<button type="button" class="icon-btn" id="btnClearSearch" style="width: 20px; height: 20px;" aria-label="清空搜索"><i data-lucide="x" class="ico-12"></i></button>`
                : `<span class="kbd">/</span>`
            }
          </div>
          <div id="globalSearchDropdown" class="search-dropdown hidden"></div>
        </div>

        <div class="nav-actions">
          ${
            inbox.count > 0
              ? `<button type="button" class="attention-capsule" id="btnAttentionCapsule" title="待审提案 ${inbox.breakdown.proposal} 项 · 冻结任务 ${inbox.breakdown.failed_task} 项 · 待确认收件 ${inbox.breakdown.intake} 项 · 待确认脉络 ${inbox.breakdown.draft_chunks} 项（点击前往收件箱）">
                  <i data-lucide="bell-ring" class="ico-12"></i>
                  <span>待你拍板 <strong class="mono">${inbox.count}</strong></span>
                </button>`
              : ""
          }

          ${renderGpuStatusCluster(sch)}

          <button type="button" class="btn btn-outline btn-sm" id="btnNavTasks" title="加工中心与极简三问任务台">
            <i data-lucide="layers" class="ico-16" style="color: var(--gold);"></i>
            <span>${ZH_CN.nav.tasksCenter}</span>
            ${runningCount > 0 ? `<span class="mono" style="color: var(--gold);">${runningCount}</span>` : ""}
          </button>

          <button type="button" class="btn btn-outline btn-sm" id="btnNavTaskQuick" title="弹窗速览当前任务队列" aria-label="任务队列弹窗">
            <i data-lucide="list-checks" class="ico-16" style="color: var(--gold);"></i>
          </button>

          <button type="button" class="btn btn-outline btn-sm" id="btnNavGovernance" title="全馆标题初编组与确认审校">
            <i data-lucide="folder-tree" class="ico-16" style="color: var(--gold);"></i>
            <span>标题编组</span>
          </button>

          <button type="button" class="btn btn-outline btn-sm" id="btnNavSettings" title="系统规制与扩展设置">
            <i data-lucide="sliders" class="ico-16" style="color: var(--gold);"></i>
            <span>${ZH_CN.nav.settings}</span>
          </button>

          <button type="button" class="btn btn-secondary btn-sm" id="btnNavImport" title="上传 TXT 或扫描 输入/ 目录">
            <i data-lucide="plus" class="ico-16"></i>
            <span>${ZH_CN.nav.importBook}</span>
          </button>
        </div>
      </div>
    `;

    header.querySelector("#btnBrandHome")?.addEventListener("click", () => {
      store.shelfMemory.channel = "all";
      store.shelfMemory.q = "";
      store.shelfMemory.tags = [];
      store.shelfMemory.excludeTags = [];
      if (router.current.page === "shelf") {
        bus.emit("shelf.filter_changed");
        window.scrollTo({ top: 0, behavior: "smooth" });
      } else {
        router.go("#/shelf");
      }
    });

    header.querySelectorAll("[data-channel-key]").forEach((btn) => {
      btn.addEventListener("click", () => {
        store.shelfMemory.channel = btn.dataset.channelKey;
        renderHeader();
        bus.emit("shelf.filter_changed");
      });
    });

    header.querySelectorAll("[data-go-hash]").forEach((btn) => {
      btn.addEventListener("click", () => router.go(btn.dataset.goHash));
    });

    header.querySelector("#btnAttentionCapsule")?.addEventListener("click", () => router.go("#/tasks"));
    header.querySelector("#btnNavTasks")?.addEventListener("click", () => router.go("#/tasks"));
    header.querySelector("#btnNavGovernance")?.addEventListener("click", () => router.go("#/governance"));
    header.querySelector("#btnNavSettings")?.addEventListener("click", () => router.go("#/settings/models"));
    header.querySelector("#btnNavImport")?.addEventListener("click", () => openImportModal());
    header.querySelector("#btnNavTaskQuick")?.addEventListener("click", () => openTaskQueueModal());

    const searchIn = header.querySelector("#globalSearchInput");
    const drop = header.querySelector("#globalSearchDropdown");

    searchIn?.addEventListener("input", () => {
      clearTimeout(searchTimer);
      const kwNow = searchIn.value.trim();
      searchTimer = setTimeout(async () => {
        const kw = searchIn.value.trim();
        store.shelfMemory.q = kw;
        if (router.current.page === "shelf" || router.current.page === "search") {
          // 只刷新书架网格，不能重绘整个顶栏：顶栏重绘会把搜索框/下拉替换成新节点，导致联想结果渲染在已脱离 DOM 的旧节点上（表现为搜索完全失效）。
          bus.emit("shelf.search_changed");
        }
        if (!kw) {
          drop?.classList.add("hidden");
          if (drop) drop.innerHTML = "";
          return;
        }
        try {
          const { items } = await api.getShelf({ q: kw });
          // 输入框已继续变化或顶栏已换代时丢弃过期联想响应。
          if (searchIn.value.trim() !== kw || !drop?.isConnected) return;
          if (!items.length) {
            drop.innerHTML = `<div class="dim" style="padding: var(--sp-3); font-size: var(--fs-xs);">没有匹配「${escapeHtml(kw)}」的书名、作者或标签</div>`;
          } else {
            drop.innerHTML = items
              .slice(0, 10)
              .map(
                (w) => `
            <button type="button" class="search-hit-item" data-jump-work="${escapeHtml(w.work_id)}">
              ${
                w.cover_url
                  ? `<img class="search-hit-thumb" src="${escapeHtml(w.cover_url)}" alt="${escapeHtml(w.title)}" />`
                  : `<div class="search-hit-thumb"></div>`
              }
              <div style="min-width: 0; flex: 1;">
                <div class="serif" style="font-weight: 700; font-size: var(--fs-sm);">${escapeHtml(w.title)}</div>
                <div class="dim" style="font-size: var(--fs-xs);">${escapeHtml(w.author)} · ${formatChars(w.char_count)}</div>
              </div>
            </button>
          `
              )
              .join("") +
              `
            <button type="button" class="search-hit-item" id="globalSearchViewAll" style="justify-content: center; color: var(--gold);">
              <span>查看全部 ${items.length} 条匹配结果 →</span>
            </button>`;
            drop.querySelectorAll("[data-jump-work]").forEach((b) => {
              b.addEventListener("click", () => {
                drop.classList.add("hidden");
                router.go(`#/work/${encodeURIComponent(b.dataset.jumpWork)}/read?from=shelf`);
              });
            });
            drop.querySelector("#globalSearchViewAll")?.addEventListener("click", () => {
              drop.classList.add("hidden");
              store.shelfMemory.q = kw;
              router.go(`#/search?q=${encodeURIComponent(kw)}`);
            });
          }
          drop.classList.remove("hidden");
        } catch (err) {
          if (drop?.isConnected) {
            drop.innerHTML = `<div class="dim" style="padding: var(--sp-3); font-size: var(--fs-xs);">搜索暂不可用：${escapeHtml(err?.user_hint || err?.message || "请稍后重试")}</div>`;
            drop.classList.remove("hidden");
          }
        }
      }, 240);
      // 输入框清空时即时收起下拉（不必等防抖）。
      if (!kwNow && drop) {
        drop.classList.add("hidden");
        drop.innerHTML = "";
      }
    });

    searchIn?.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        drop?.classList.add("hidden");
        searchIn.blur();
        return;
      }
      if (ev.key !== "Enter" || !drop) return;
      ev.preventDefault();
      const first = drop.querySelector("[data-jump-work]");
      if (first) {
        first.click();
      } else if (searchIn.value.trim()) {
        showToast(`没有找到匹配「${searchIn.value.trim()}」的书名、作者或标签`, { kind: "info" });
      }
    });

    header.querySelector("#btnClearSearch")?.addEventListener("click", () => {
      store.shelfMemory.q = "";
      if (router.current.page === "search") {
        router.go("#/shelf");
        return;
      }
      renderHeader();
      bus.emit("shelf.filter_changed");
    });
  }

  if (store.state.networkOffline) {
    const banner = document.createElement("div");
    banner.className = "offline-banner";
    banner.dataset.offlineIndicator = "1";
    banner.innerHTML = `<span>本地服务连接暂时中断，当前页面内容已安全保留，后台正在自动探测重连…</span><button type="button" class="btn btn-outline btn-sm" id="btnRetryReconnectNow">立即重连</button>`;
    header.appendChild(banner);
    banner.querySelector("#btnRetryReconnectNow")?.addEventListener("click", () => api.reconnect());
  }
  wireGpuMenu(header);
  if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
}

function renderGpuStatusCluster(sch) {
  const isOffline = Boolean(store.state.networkOffline);
  const srvOnline = store.state.liveBackend && !isOffline;
  return `
    <div class="status-cluster">
      <button type="button" class="gpu-capsule ${isOffline ? "is-offline" : ""}" id="btnGpuCapsule" data-offline-indicator="${isOffline ? "1" : "0"}" data-gpu="${escapeHtml(sch.gpu_state)}" title="${isOffline ? "服务连接中断，正在自动重连…" : (srvOnline ? "服务正常（本机 127.0.0.1）" : "未连接本地书库")}">
        <span class="srv-dot" data-offline="${isOffline ? "true" : "false"}"></span>
        <span class="mono">${escapeHtml(isOffline ? "重连中…" : formatGpuCapsuleText(sch))}</span>
        <i data-lucide="chevron-down" class="ico-12"></i>
      </button>
      ${
        gpuMenuOpen
          ? `<div class="gpu-menu" id="gpuQuickMenu">
              <button type="button" class="gpu-menu-item" data-gpu-act="${sch.paused ? "resume_queue" : "pause_queue"}">
                <i data-lucide="${sch.paused ? "play" : "pause"}" class="ico-16"></i>
                <span>${sch.paused ? ZH_CN.gpu.resumeQueue : ZH_CN.gpu.pauseQueue}</span>
              </button>
              <button type="button" class="gpu-menu-item" data-gpu-act="flush_comfy_wave">
                <i data-lucide="image" class="ico-16"></i>
                <span>${ZH_CN.gpu.flushComfy}</span>
              </button>
              <button type="button" class="gpu-menu-item" data-gpu-act="release_all_vram" style="color: var(--amber);">
                <i data-lucide="zap-off" class="ico-16"></i>
                <span>${ZH_CN.gpu.releaseVram}</span>
              </button>
            </div>`
          : ""
      }
    </div>
  `;
}

function wireGpuMenu(header) {
  header.querySelector("#btnGpuCapsule")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    gpuMenuOpen = !gpuMenuOpen;
    renderHeader();
  });

  header.querySelectorAll("[data-gpu-act]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const act = btn.dataset.gpuAct;
      gpuMenuOpen = false;
      if (act === "release_all_vram") {
        openConfirmModal({
          title: "释放全部 16G 显存",
          desc: "将立即停止本地 llama-server 并通知 ComfyUI 执行 /free 回收显存；当前进行中的切片会在保存检查点后暂停。",
          confirmLabel: "释放显存",
          danger: false,
          onConfirm: async () => {
            await api.schedulerAction("release_all_vram");
            showToast("已释放全部显存，可安心运行大型游戏");
            renderHeader();
          },
        });
        return;
      }
      await api.schedulerAction(act);
      showToast(act === "flush_comfy_wave" ? "已切换至 ComfyUI 生图波次" : "已更新调度队列状态");
      renderHeader();
    });
  });
}

window.addEventListener("click", () => {
  if (gpuMenuOpen) {
    gpuMenuOpen = false;
    renderHeader();
  }
  document.getElementById("globalSearchDropdown")?.classList.add("hidden");
});

window.addEventListener("scroll", () => {
  const h = document.getElementById("globalHeader");
  if (h) h.classList.toggle("is-scrolled", window.scrollY > 40);
});
