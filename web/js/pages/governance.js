/* ==========================================================================
   governance.js —— 全馆标题初编组与确认闭环（S1 标题粗分组审校台）
   --------------------------------------------------------------------------
   功能：
   - 展示全馆标题初编组结果（按标题家族聚合，含置信度/来源/成员作品）
   - 确认整组（状态置 confirmed，锁定不被后续自动编组覆盖）
   - 拆分所选成员（人工确认的新组，写审计与待审队列联动）
   - 重跑标题初编组（模型资源在线时实时调用）
   - 展示待审队列并处理标题相关待审项
   ========================================================================== */

import { api } from "../core/api-client.js";
import { showToast } from "../components/toast.js";
import { escapeHtml } from "../i18n/zh-CN.js";

const STATUS_META = {
  title_coarse: { label: "候选", badge: "badge-gold" },
  needs_review: { label: "待复核", badge: "badge-amber" },
  confirmed: { label: "已确认", badge: "badge-green" },
  locked: { label: "已锁定", badge: "badge-purple" },
  rejected: { label: "已驳回", badge: "badge-red" },
};

const REVIEW_TYPE_LABEL = {
  title_group: "标题关系待审",
  title_ambiguous: "同名存疑待审",
  intake_candidate: "新书归属待审",
};

const PAGE_SIZE = 24;
const groupPage = { multi: 0, single: 0, review: 0 };
let _showSingletons = false;
let _selectedByGroup = new Map();
let _running = false;
let _renderSeq = 0;

function shell(content) {
  return `<div class="tasks-wrap" style="max-width: var(--content-max, 1280px); margin: 0 auto;">${content}</div>`;
}

function statsBlock(data) {
  const stats = data.stats || {};
  const files = stats.source_files;
  const run = data.run || {};
  return `
    <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-3);">
      <div class="section-head">
        <div>
          <span class="section-eyebrow">S1 · TITLE COARSE GROUPING · 全馆标题初编组</span>
          <h1 class="section-title" style="font-size: var(--fs-h1);">标题粗分组确认与拆分</h1>
        </div>
        <div class="hero-badges-row">
          ${files ? `
            <span class="badge badge-gold mono">原稿 ${Number(files.total || 0)}</span>
            <span class="badge badge-green mono">已确认 ${Number(files.confirmed || 0)}</span>
            <span class="badge badge-amber mono">待核对 ${Number(files.needs_review || 0)}</span>
            <span class="badge mono">等底本 ${Number(files.waiting_base || 0)}</span>
            ${files.total > files.confirmed + files.needs_review + files.waiting_base
              ? `<span class="badge mono">处理中 ${files.total - files.confirmed - files.needs_review - files.waiting_base}</span>` : ""}
          ` : `<span class="badge badge-gold mono">本次运行标题 ${Number(stats.titles || 0)}</span>`}
        </div>
      </div>
      <p class="section-sub" style="margin: 0;">
        ${
          run.run_id
            ? `最近一次运行：<span class="mono">${escapeHtml(run.run_id)}</span> · 模型 <strong>${escapeHtml(run.model || "未记录")}</strong> · 完成于 <span class="mono">${escapeHtml(run.finished_at || run.started_at || "")}</span>。初编组只产出候选家族，不会自动改写书系归属；确认后的组会被保护，不再被后续自动编组覆盖。`
            : "尚未执行过全馆标题初编组。请点击“重跑标题初编组”，或先扫描入库。"
        }
      </p>
      <div class="hero-badges-row">
        <button type="button" class="btn btn-primary btn-sm" id="btnGovRunGrouping" ${_running ? "disabled" : ""}>
          <i data-lucide="sparkles" class="ico-14"></i>
          <span>${_running ? "标题初编组运行中…" : "重跑标题初编组"}</span>
        </button>
        <button type="button" class="btn btn-outline btn-sm" id="btnGovToggleSingletons">
          ${_showSingletons ? "只看多元家族" : `显示单本候选（${Number(stats.singletons || 0)}）`}
        </button>
        ${_running ? `<span class="section-sub"><span class="btn-spinner"></span> 正在分批调用本地模型对书名做全局归并，大库可能需要数分钟…</span>` : ""}
      </div>
    </div>
  `;
}

function memberRow(group, m) {
  const checked = (_selectedByGroup.get(group.coarse_group_id) || new Set()).has(m.title_id);
  const locked = group.status === "locked";
  const disabled = locked || group.size <= 1;
  return `
    <label class="card-inset" style="display: flex; align-items: center; gap: var(--sp-2); padding: var(--sp-2) var(--sp-3); cursor: ${disabled ? "default" : "pointer"};">
      <input type="checkbox" data-gov-check data-group-id="${escapeHtml(group.coarse_group_id)}" data-title-id="${escapeHtml(m.title_id)}" ${checked ? "checked" : ""} ${disabled ? "disabled" : ""} />
      <span style="min-width: 0; flex: 1;">
        <strong class="serif">${escapeHtml(m.title_norm || m.title_raw || m.title_id)}</strong>
        ${m.author_norm ? `<span class="dim" style="font-size: var(--fs-xs);"> · ${escapeHtml(m.author_norm)}</span>` : ""}
        <span class="badge" style="margin-left: var(--sp-2); font-size: 10px;">${escapeHtml(m.source || "rule")}</span>
      </span>
      <span class="mono dim" style="font-size: var(--fs-xs);">${Math.round(Number(m.confidence || 0) * 100)}%</span>
    </label>
  `;
}

function groupCard(group) {
  const meta = STATUS_META[group.status] || { label: group.status, badge: "" };
  const selected = _selectedByGroup.get(group.coarse_group_id) || new Set();
  const locked = group.status === "locked";
  const canSplit = !locked && selected.size >= 1 && selected.size < group.size;
  const canConfirm = !locked && group.status !== "confirmed";
  const conflicts = group.merge_conflict_examples || [];
  const sourceName = (id) => group.members?.find((member) => member.title_id === id)?.title_raw || "来源待核对";
  return `
    <article class="card" style="padding: var(--sp-4); display: flex; flex-direction: column; gap: var(--sp-2);">
      <div class="section-head">
        <div class="hero-badges-row">
          <span class="badge ${meta.badge}">${escapeHtml(meta.label)}</span>
          <strong class="serif" style="font-size: var(--fs-h3);">${escapeHtml(group.name || "未命名标题组")}</strong>
          ${group.merge_conflict_count ? `<span class="dim">有 ${Number(group.merge_conflict_count)} 处重叠正文写法不同，已保留各版本。确认书组仅确认归属。</span>` : ""}
          <span class="mono dim" style="font-size: var(--fs-xs);">${group.size} 个标题 · 来源 ${escapeHtml(group.source || "rule")} · 置信 ${Math.round(Number(group.confidence || 0) * 100)}%</span>
        </div>
        <div class="hero-badges-row">
          ${
            canConfirm
              ? `<button type="button" class="btn btn-secondary btn-sm" data-gov-confirm="${escapeHtml(group.coarse_group_id)}">
                  <i data-lucide="check" class="ico-14"></i>
                  <span>确认整组</span>
                </button>`
              : `<span class="badge badge-green">${group.status === "locked" ? "已锁定" : "已确认"}</span>`
          }
          <button type="button" class="btn btn-outline btn-sm" data-gov-split="${escapeHtml(group.coarse_group_id)}" data-group-size="${group.size}" ${canSplit ? "" : "disabled"} title="${group.size <= 1 ? "单本无需拆分" : "勾选要拆出的成员后点击"}">
            <i data-lucide="split" class="ico-14"></i>
            <span>拆分所选（${selected.size}/${group.size}）</span>
          </button>
        </div>
      </div>
      ${conflicts.length ? `<details class="card-inset">
        <summary>查看冲突示例</summary>
        ${conflicts.map((item) => `<div>
          <strong>${escapeHtml(item.chapter_title || "未命名章节")}</strong>
          <p>${escapeHtml(sourceName(item.base_file_id))} · ${escapeHtml(item.base_excerpt || "")}</p>
          <p>${escapeHtml(sourceName(item.incoming_file_id))} · ${escapeHtml(item.incoming_excerpt || "")}</p>
        </div>`).join("")}
      </details>` : ""}
      <div style="display: flex; flex-direction: column; gap: var(--sp-1);">
        ${(group.members || []).map((m) => memberRow(group, m)).join("")}
      </div>
    </article>
  `;
}

function reviewCard(item) {
  const payload = item.payload || {};
  const from = payload.from || {};
  const to = payload.to || {};
  const titlePair =
    from.title || to.title
      ? `<strong class="serif">${escapeHtml(from.title || "?")}</strong>${from.author ? `（${escapeHtml(from.author)}）` : ""} ↔ <strong class="serif">${escapeHtml(to.title || "?")}</strong>${to.author ? `（${escapeHtml(to.author)}）` : ""}`
      : escapeHtml(payload.filename || payload.title || item.target_id || "待审对象");
  const canResolve = item.item_type === "title_group" || item.item_type === "title_ambiguous";
  return `
    <div class="card-inset" style="padding: var(--sp-3); display: flex; flex-direction: column; gap: var(--sp-2);">
      <div class="hero-badges-row">
        <span class="badge badge-amber">${escapeHtml(REVIEW_TYPE_LABEL[item.item_type] || item.item_type)}</span>
        <span class="mono dim" style="font-size: var(--fs-xs);">${Math.round(Number(item.confidence || 0) * 100)}%</span>
        ${payload.kind ? `<span class="badge">${escapeHtml(payload.kind)}</span>` : ""}
      </div>
      <div>${titlePair}</div>
      <div class="section-sub" style="font-size: var(--fs-xs);">${escapeHtml(item.reason || "模型提示存在存疑关系")}</div>
      <div class="hero-badges-row" style="justify-content: flex-end;">
        ${
          canResolve
            ? `<button type="button" class="btn btn-secondary btn-sm" data-gov-review="${escapeHtml(item.item_id)}" data-review-status="resolved">标记已处理</button>
               <button type="button" class="btn btn-plain btn-sm" data-gov-review="${escapeHtml(item.item_id)}" data-review-status="dismissed">忽略</button>`
            : `<span class="dim" style="font-size: var(--fs-xs);">请前往 <button type="button" class="btn btn-plain btn-sm" data-gov-go-tasks>加工中心</button> 审批新书归属</span>`
        }
      </div>
    </div>
  `;
}

function pager(kind, total) {
  const page = groupPage[kind];
  const pages = Math.ceil(total / PAGE_SIZE);
  if (pages <= 1) return "";
  return `<div class="hero-badges-row">
    <button class="btn btn-outline btn-sm" data-governance-page="${kind}" data-step="-1" ${page === 0 ? "disabled" : ""}>上一页</button>
    <span>第 ${page + 1} / ${pages} 页</span>
    <button class="btn btn-outline btn-sm" data-governance-page="${kind}" data-step="1" ${page + 1 >= pages ? "disabled" : ""}>下一页</button>
  </div>`;
}

function paint(container, data, reviewData) {
  const multi = data.groups || [];
  const reviews = reviewData.items || [];
  groupPage.review = Math.min(groupPage.review, Math.max(0, Math.ceil(reviews.length / PAGE_SIZE) - 1));
  const reviewOffset = groupPage.review * PAGE_SIZE;
  const reviewItems = reviews.slice(reviewOffset, reviewOffset + PAGE_SIZE);
  const shownSingles = data.singles || [];

  container.innerHTML = shell(`
    ${statsBlock(data)}
    <section style="margin-top: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-3);">
      <div class="section-head">
        <div>
          <span class="section-eyebrow">TITLE FAMILIES · 候选标题家族</span>
          <h2 class="section-title" style="font-size: var(--fs-h2);">多本书组（${data.multi_total || 0}）</h2>
        </div>
        <span class="section-sub">勾选成员可拆出为新组；确认整组后该组受保护，后续自动编组不会覆盖。</span>
      </div>
      ${
        multi.length
          ? `<div style="display: flex; flex-direction: column; gap: var(--sp-3);">${multi.map(groupCard).join("")}</div>`
          : `<div class="card-inset process-panel"><span class="dim">暂未发现多成员候选组；可执行标题初编组或扫描新书后重试。</span></div>`
      }
      ${pager("multi", data.multi_total || 0)}
    </section>
    ${
      shownSingles.length
        ? `<section style="margin-top: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-2);">
            <div class="section-head">
              <h2 class="section-title" style="font-size: var(--fs-h2);">单本书组（${data.single_total || 0}）</h2>
            </div>
            <div class="card" style="padding: var(--sp-3); display: flex; flex-wrap: wrap; gap: var(--sp-2);">
              ${shownSingles
                .map((g) => `<span class="badge">${escapeHtml((g.members || [])[0]?.title_norm || g.name || g.coarse_group_id)}</span>`)
                .join("")}
            </div>
            ${pager("single", data.single_total || 0)}
          </section>`
        : ""
    }
    <section style="margin-top: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-3);">
      <div class="section-head">
        <div>
          <span class="section-eyebrow">REVIEW QUEUE · 待审队列</span>
          <h2 class="section-title" style="font-size: var(--fs-h2);">待审与存疑项（${reviews.length}）</h2>
        </div>
      </div>
      ${
        reviewItems.length
          ? `<div style="display: flex; flex-direction: column; gap: var(--sp-2);">${reviewItems.map(reviewCard).join("")}</div>`
          : `<div class="card-inset process-panel"><span class="dim">当前没有待审项。</span></div>`
      }
      ${pager("review", reviews.length)}
    </section>
  `);

  if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });

  container.querySelector("#btnGovToggleSingletons")?.addEventListener("click", () => {
    _showSingletons = !_showSingletons;
    renderGovernancePage(container);
  });
  container.querySelectorAll("[data-governance-page]").forEach((button) => {
    button.addEventListener("click", () => {
      const kind = button.dataset.governancePage;
      groupPage[kind] += Number(button.dataset.step);
      if (kind === "review") paint(container, data, reviewData);
      else renderGovernancePage(container);
    });
  });
  container.querySelectorAll("[data-gov-go-tasks]").forEach((button) => {
    button.addEventListener("click", () => { location.hash = "#/tasks"; });
  });
  container.querySelector("#btnGovRunGrouping")?.addEventListener("click", async () => {
    if (_running) return;
    _running = true;
    paint(container, data, reviewData);
    try {
      const out = await api.runTitleGrouping({ useLlm: true, batchSize: 60 });
      const st = out.stats || {};
      showToast(`标题初编组完成：${Number(st.titles || 0)} 个标题，合并 ${Number(st.merged_groups || 0)} 组（模型边 ${Number(st.llm_edges || 0)}）`, { kind: "success" });
      _selectedByGroup = new Map();
      _running = false;
      await renderGovernancePage(container);
      return;
    } catch (err) {
      showToast(`标题初编组失败：${err?.user_hint || err?.message || "请稍后重试"}`, { kind: "warn" });
    }
    _running = false;
    paint(container, data, reviewData);
  });

  container.querySelectorAll("[data-gov-check]").forEach((cb) => {
    cb.addEventListener("change", () => {
      const gid = cb.dataset.groupId;
      const tid = cb.dataset.titleId;
      if (!_selectedByGroup.has(gid)) _selectedByGroup.set(gid, new Set());
      const set = _selectedByGroup.get(gid);
      if (cb.checked) set.add(tid);
      else set.delete(tid);
      const card = cb.closest("article");
      const group = groups.find((g) => g.coarse_group_id === gid);
      const splitBtn = card?.querySelector("[data-gov-split]");
      if (splitBtn && group) {
        const canSplit = group.status !== "locked" && set.size >= 1 && set.size < group.size;
        splitBtn.disabled = !canSplit;
        const label = splitBtn.querySelector("span");
        if (label) label.textContent = `拆分所选（${set.size}/${group.size}）`;
      }
    });
  });

  container.querySelectorAll("[data-gov-confirm]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const gid = btn.dataset.govConfirm;
      btn.disabled = true;
      try {
        await api.confirmTitleGroup(gid, { reason: "标题编组页人工确认" });
        showToast("已确认该标题组，后续自动编组不会再覆盖", { kind: "success" });
        _selectedByGroup.delete(gid);
        await renderGovernancePage(container);
      } catch (err) {
        showToast(`确认失败：${err?.user_hint || err?.message || "请稍后重试"}`, { kind: "warn" });
        btn.disabled = false;
      }
    });
  });

  container.querySelectorAll("[data-gov-split]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const gid = btn.dataset.govSplit;
      const selected = Array.from(_selectedByGroup.get(gid) || []);
      if (!selected.length) return;
      btn.disabled = true;
      try {
        const out = await api.splitTitleGroup(gid, { titleIds: selected, reason: "标题编组页人工拆分" });
        showToast(`已拆出 ${out.moved_title_ids?.length || selected.length} 个标题为新组，并保留原组其余成员`, { kind: "success" });
        _selectedByGroup.delete(gid);
        await renderGovernancePage(container);
      } catch (err) {
        showToast(`拆分失败：${err?.user_hint || err?.message || "请稍后重试"}`, { kind: "warn" });
        btn.disabled = false;
      }
    });
  });

  container.querySelectorAll("[data-gov-review]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const itemId = btn.dataset.govReview;
      const status = btn.dataset.reviewStatus || "resolved";
      btn.disabled = true;
      try {
        await api.resolveReviewItem(itemId, { status, reason: "标题编组页人工处理" });
        showToast(status === "dismissed" ? "已忽略该待审项" : "已标记该待审项为已处理", { kind: "success" });
        await renderGovernancePage(container);
      } catch (err) {
        showToast(`处理失败：${err?.user_hint || err?.message || "请稍后重试"}`, { kind: "warn" });
        btn.disabled = false;
      }
    });
  });
}

export async function renderGovernancePage(container, { background = false } = {}) {
  if (background && _running) return;
  const seq = ++_renderSeq;
  const isCurrent = () => seq === _renderSeq && container.isConnected && location.hash.split("?")[0] === "#/governance";
  container.className = "page-shell";
  if (!background) container.innerHTML = shell(`
    <div class="card process-panel">
      <div class="hero-badges-row"><span class="btn-spinner"></span><strong>正在加载标题初编组与待审队列…</strong></div>
    </div>
  `);
  try {
    const readPage = async (kind) => {
      const loadPage = () => api.getTitleGroupingGroups("", {
        kind, limit: PAGE_SIZE, offset: groupPage[kind] * PAGE_SIZE,
      });
      let result = await loadPage();
      const finalPage = Math.max(0, Math.ceil((result.total || 0) / PAGE_SIZE) - 1);
      if (isCurrent() && groupPage[kind] > finalPage) {
        groupPage[kind] = finalPage;
        result = await loadPage();
      }
      return result;
    };
    const [data, reviewData, single] = await Promise.all([
      readPage("multi"), api.getReviewQueue("pending"),
      _showSingletons ? readPage("single") : null,
    ]);
    if (!isCurrent()) return;
    paint(container, { ...data, singles: single?.groups }, reviewData || { items: [] });
  } catch (err) {
    if (!isCurrent() || background) return;
    container.innerHTML = shell(`
      <div class="card process-panel is-failed">
        <div class="hero-badges-row">
          <span class="badge badge-red">加载失败</span>
          <strong>${escapeHtml(err?.user_hint || err?.message || "请检查本地服务后重试")}</strong>
        </div>
      </div>
    `);
  }
}
