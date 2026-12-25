/* ==========================================================================
   app.js —— 穿书前端入口（ES Modules 和 Hash 路由）
   ========================================================================== */

import { api } from "./core/api-client.js";
import { store } from "./core/store.js";
import { router } from "./core/router.js";
import { bus } from "./core/events.js";
import { slots } from "./core/slot-registry.js";
import { renderHeader } from "./components/header.js";
import { openAssistantDrawer, renderAssistantDrawer } from "./components/assistant-drawer.js";
import { showToast } from "./components/toast.js";
import { companionDock } from "./components/companion-dock.js";
import { digitalHumanStage } from "./components/digital-human-stage.js";
import { renderShelfPage, unmountShelf } from "./pages/shelf.js";
import { renderReadPage, handleReaderShortcut } from "./pages/read.js";
import { renderRelationsPage } from "./pages/relations.js";
import { renderPersonsPage } from "./pages/persons.js";
import { renderTasksPage } from "./pages/tasks.js";
import { renderSettingsPage } from "./pages/settings.js";
import { renderGovernancePage } from "./pages/governance.js";
import { escapeHtml } from "./i18n/zh-CN.js";

let _routeSeq = 0;

function skeletonLines(count, widthPattern) {
  let html = "";
  for (let i = 0; i < count; i++) {
    const w = widthPattern[i % widthPattern.length];
    html += `<div class="skeleton" style="height: 13px; width: ${w}; margin-bottom: 10px;"></div>`;
  }
  return html;
}

function renderBookPageSkeleton(root, page, workId) {
  const work = store.getWork(workId);
  const title = work?.title || "这部藏书";
  root.className = "page-shell is-book-page";
  const head = `
    <div class="reader-toolbar">
      <div class="reader-toolbar-inner">
        <div class="skeleton" style="width: 110px; height: 32px; border-radius: 8px;"></div>
        <div class="skeleton" style="width: 170px; height: 32px; border-radius: 8px;"></div>
        <span class="hero-badges-row" style="margin-left: auto;">
          <span class="btn-spinner"></span>
          <span class="section-sub">正在打开《${escapeHtml(title)}》…</span>
        </span>
      </div>
    </div>`;
  if (page === "read") {
    root.innerHTML = `${head}
      <div class="reader-workspace">
        <aside class="chunk-sidebar" aria-hidden="true">
          <div class="chunk-sidebar-head"><span class="skeleton" style="width: 130px; height: 14px;"></span></div>
          <div style="padding: 10px; display: flex; flex-direction: column; gap: 12px;">
            ${skeletonLines(8, ["86%", "72%", "92%", "64%"])}
          </div>
        </aside>
        <div class="reader-center">
          <div class="card-inset" style="display: flex; align-items: center; gap: 10px; margin-bottom: var(--sp-4);">
            <span class="btn-spinner"></span>
            <span class="section-sub">正在加载本片故事脉络与原文对照，首屏就绪后立即显示…</span>
          </div>
          <div class="dual-columns">
            <section class="reader-pane" aria-hidden="true">
              <div class="skeleton" style="width: 180px; height: 12px; margin-bottom: 18px;"></div>
              <div class="skeleton" style="width: 62%; height: 26px; margin-bottom: 22px;"></div>
              ${skeletonLines(10, ["100%", "96%", "88%", "100%", "74%"])}
            </section>
            <section class="reader-pane" aria-hidden="true">
              <div class="skeleton" style="width: 150px; height: 12px; margin-bottom: 18px;"></div>
              ${skeletonLines(12, ["92%", "100%", "84%", "98%", "70%"])}
            </section>
          </div>
        </div>
      </div>`;
    return;
  }
  root.innerHTML = `${head}
    <div class="reader-workspace">
      <div class="card" style="padding: var(--sp-6); width: 100%; display: flex; flex-direction: column; gap: var(--sp-3);">
        <div class="hero-badges-row"><span class="btn-spinner"></span><span class="section-sub">正在整理《${escapeHtml(title)}》的${page === "relations" ? "人物关系" : page === "persons" ? "角色档案" : "馆藏数据"}…</span></div>
        <div class="skeleton" style="width: 240px; height: 24px;"></div>
        ${skeletonLines(7, ["100%", "94%", "88%", "76%"])}
      </div>
    </div>`;
}

async function mountCurrentRoute() {
  const mySeq = ++_routeSeq;
  const root = document.getElementById("appRoot");
  if (!root) return;
  try {
    await renderCurrentRoute(root, mySeq);
  } catch (error) {
    if (mySeq !== _routeSeq) return;
    console.error("页面加载失败", error);
    root.innerHTML = `<div class="empty card" role="alert"><p>页面暂时无法显示。</p>
      <button type="button" class="btn btn-outline">重新加载</button></div>`;
    root.querySelector("button").addEventListener("click", mountCurrentRoute);
  }
}

async function renderCurrentRoute(root, mySeq) {
  const r = router.current;
  // 默认打开全景，只有“维护视图”留在书内页面。
  if (r.page === "relations" && String((r.query || {}).view || "") !== "advanced") {
    window.location.replace(`/panorama/${encodeURIComponent(r.params.workId)}`);
    return;
  }

  renderHeader();

  if (r.page !== "shelf") {
    unmountShelf();
  }
  if (r.page !== "persons") {
    digitalHumanStage.unmount();
    companionDock.dismiss();
  }

  if (r.isBookPage && r.params.workId) {
    const cachedStructure = store.state.structures[r.params.workId]?.chunks?.length;
    if (r.page === "read" && cachedStructure) {
      renderReadPage(root, r.params.workId, r.query);
    } else {
      renderBookPageSkeleton(root, r.page, r.params.workId);
    }
    await api.ensureWorkLoaded(r.params.workId, {
      force: r.page === "persons" && api.hasPersonPreview(r.params.workId),
    });
    if (mySeq !== _routeSeq) return;
  }

  if (r.page === "shelf") {
    await renderShelfPage(root);
  } else if (r.page === "search") {
    store.shelfMemory.q = String(r.query.q || "").trim();
    await renderShelfPage(root);
  } else if (r.page === "read") {
    renderReadPage(root, r.params.workId, r.query);
  } else if (r.page === "relations") {
    renderRelationsPage(root, r.params.workId, r.query);
  } else if (r.page === "persons") {
    renderPersonsPage(root, r.params.workId, r.query);
  } else if (r.page === "tasks") {
    renderTasksPage(root);
  } else if (r.page === "governance") {
    await renderGovernancePage(root);
  } else if (r.page === "settings") {
    renderSettingsPage(root, r.params.tab);
  }

  const drawer = document.getElementById("assistantDrawer");
  if (drawer?.open) {
    renderAssistantDrawer();
  }
}

function wireGlobalKeyboard() {
  window.addEventListener("keydown", (ev) => {
    const tag = (ev.target?.tagName || "").toLowerCase();
    const isInput = tag === "input" || tag === "textarea" || tag === "select" || ev.target?.isContentEditable;

    if (ev.key === "/" && !isInput) {
      const searchIn = document.getElementById("globalSearchInput");
      if (searchIn) {
        ev.preventDefault();
        searchIn.focus();
        return;
      }
    }

    if (!isInput && router.current.page === "read") {
      if (["ArrowLeft", "ArrowRight", " ", "t", "T"].includes(ev.key)) {
        const handled = handleReaderShortcut(ev.key);
        if (handled) ev.preventDefault();
      }
    }
  });
}

async function bootstrap() {
  await api.init();

  document.getElementById("assistantFab")?.addEventListener("click", () => {
    const defaultRole = router.current.page === "read" ? "companion" : "steward";
    openAssistantDrawer(defaultRole);
  });

  bus.on("shelf.filter_changed", () => {
    renderHeader();
    if (router.current.page === "shelf" || router.current.page === "search") {
      renderShelfPage(document.getElementById("appRoot"));
    }
  });

  // 顶栏搜索逐字联想时只刷新书架网格，不重绘顶栏（避免把正在输入/展示下拉的节点换掉）。
  bus.on("shelf.search_changed", () => {
    if (router.current.page === "shelf" || router.current.page === "search") {
      renderShelfPage(document.getElementById("appRoot"));
    }
  });

  bus.on("store.changed", (event) => {
    const taskOnly = ["task_progress", "task_queue_updated"].includes(event?.reason);
    if (document.activeElement?.id !== "globalSearchInput") renderHeader();
    const root = document.getElementById("appRoot");
    if (!root) return;
    if (router.current.page === "shelf" && !taskOnly && event?.reason !== "attention_updated") {
      renderShelfPage(root);
    } else if (router.current.page === "tasks") {
      renderTasksPage(root);
    } else if (router.current.isBookPage && !taskOnly) {
      slots.mountAllSlots(root);
    }
    const drawer = document.getElementById("assistantDrawer");
    if (drawer?.open && !taskOnly) {
      renderAssistantDrawer();
    }
  });

  let governanceTimer;
  function refreshGovernance() {
    if (router.current.page !== "governance" || governanceTimer) return;
    governanceTimer = setTimeout(() => {
      governanceTimer = null;
      const root = document.getElementById("appRoot");
      if (root && router.current.page === "governance") renderGovernancePage(root, { background: true });
    }, 400);
  }
  for (const name of [
    "library.title_grouping_completed", "library.title_grouping_updated", "library.review_queue_updated",
  ]) bus.on(name, refreshGovernance);
  bus.on("autopilot.activity", (event) => {
    if (event?.kind !== "inbox_auto_ingested") return;
    refreshGovernance();
    const root = document.getElementById("appRoot");
    if (root && ["shelf", "search"].includes(router.current.page)) renderShelfPage(root);
  });

  bus.on("alert", (evt) => {
    showToast(evt?.title || "后台任务有新状态待你查看", { kind: "warn", isBackground: true });
  });

  let workRefreshTimer;
  bus.on("work.bundle_changed", ({ workId }) => {
    if (router.current.params?.workId !== workId) return;
    clearTimeout(workRefreshTimer);
    workRefreshTimer = setTimeout(async () => {
      const route = router.current;
      const root = document.getElementById("appRoot");
      if (!root || route.params?.workId !== workId) return;
      if (route.page === "relations") {
        await mountCurrentRoute();
        return;
      }
      const reading = store.state.structures[workId]?.reading_state;
      await api.ensureWorkLoaded(workId);
      if (router.current !== route || root.querySelector("#editRecapMdIn, dialog[open]")) return;
      if (route.page === "read") {
        const current = store.state.structures[workId]?.reading_state;
        if (current && reading && reading.edition_id === current.edition_id) Object.assign(current, reading);
        renderReadPage(root, workId, route.query);
      } else if (route.page === "persons") {
        if (!store.state.scheduler?.foreground_voice_active) renderPersonsPage(root, workId, route.query);
      }
    }, 240);
  });

  bus.on("connection.changed", ({ connected, reconnected }) => {
    store.state.networkOffline = !connected;
    renderHeader();
    if (reconnected) {
      mountCurrentRoute();
    }
  });

  companionDock.dismiss();
  wireGlobalKeyboard();
  router.init(() => {
    mountCurrentRoute();
  });
}

bootstrap();
