/* ==========================================================================
   modals.js —— 原生 <dialog> 弹窗与作品家族抽屉（06 §八）
   --------------------------------------------------------------------------
   1. 导入新书（合并本地 输入/ 目录扫描）
   3. 编辑书籍资料（人工优先层）
   4. 任务状态队列速览
   5. 添加角色（多选/手输）
   6. 图片大图与多版本切换（v1/v2 设为当前 / 重绘）
   7. 人工标签编辑
   8. 破坏性操作二次确认（05 §5.5）
   9. 云端发送前可见确认（08 §5.2 AC-15）
   + 作品家族正统轨/平行轨抽屉
   ========================================================================== */

import { store } from "../core/store.js";
import { api } from "../core/api-client.js";
import { bus } from "../core/events.js";
import { router } from "../core/router.js";
import { showToast } from "./toast.js";
import { escapeHtml, formatChars } from "../i18n/zh-CN.js";
import { WORK_KIND_META, EDITION_ROLE_META } from "../core/work-kinds.js";

function showDialog(dlg) {
  if (!dlg) return;
  if (!dlg.open) {
    dlg.showModal();
  }
  if (window.lucide) {
    window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
  }
}

function wireBackdropClose(dlg) {
  if (!dlg || dlg.dataset.backdropWired === "1") return;
  dlg.dataset.backdropWired = "1";
  dlg.addEventListener("click", (ev) => {
    if (ev.target === dlg) dlg.close();
  });
}

/* 8. 破坏性操作二次确认（05 §5.5） */
export function openConfirmModal({ title, desc, confirmLabel, danger = false, onConfirm }) {
  const dlg = document.getElementById("confirmActionModal");
  if (!dlg) return;
  wireBackdropClose(dlg);
  dlg.innerHTML = `
    <div class="modal-head">
      <h3 class="modal-title">${escapeHtml(title)}</h3>
      <button type="button" class="icon-btn" data-close-dlg aria-label="关闭弹窗">
        <i data-lucide="x" class="ico-16"></i>
      </button>
    </div>
    <div class="modal-body">
      <p class="section-sub" style="font-size: var(--fs-body); line-height: var(--lh-body); color: var(--text-main);">
        ${escapeHtml(desc)}
      </p>
    </div>
    <div class="modal-foot">
      <button type="button" class="btn btn-secondary" data-close-dlg>取消</button>
      <button type="button" class="btn ${danger ? "btn-danger" : "btn-primary"}" id="confirmModalGoBtn">
        ${escapeHtml(confirmLabel)}
      </button>
    </div>
  `;
  dlg.querySelectorAll("[data-close-dlg]").forEach((b) => b.addEventListener("click", () => dlg.close()));
  dlg.querySelector("#confirmModalGoBtn").addEventListener("click", async () => {
    dlg.close();
    if (typeof onConfirm === "function") await onConfirm();
  });
  showDialog(dlg);
}

/* 9. 云端发送前确认（08 §5.2 AC-15） */
export function openCloudConfirmModal({ provider = "deepseek", baseUrl = "api.deepseek.com/v1", charsCount = 4521, purpose = "助手指令推理", onConfirm }) {
  if (store.state.settings.session_skip_cloud_confirm || !store.state.settings.cloud_confirm_before_send) {
    if (typeof onConfirm === "function") onConfirm();
    return;
  }
  const dlg = document.getElementById("cloudConfirmModal");
  if (!dlg) return;
  wireBackdropClose(dlg);
  dlg.innerHTML = `
    <div class="modal-head">
      <h3 class="modal-title">确认发送文本至云端模型</h3>
      <button type="button" class="icon-btn" data-close-dlg aria-label="关闭弹窗">
        <i data-lucide="x" class="ico-16"></i>
      </button>
    </div>
    <div class="modal-body" style="display: flex; flex-direction: column; gap: var(--sp-3);">
      <p style="font-size: var(--fs-body); line-height: var(--lh-body);">
        本次要把 <strong class="mono" style="color: var(--gold-light);">${charsCount.toLocaleString()} 字</strong> 送到云端
        <strong class="mono">${escapeHtml(provider)}</strong>（<span class="mono">${escapeHtml(baseUrl)}</span>），用于
        <strong>${escapeHtml(purpose)}</strong>。
      </p>
      <label class="hero-badges-row" style="cursor: pointer; font-size: var(--fs-sm); color: var(--text-sub);">
        <input type="checkbox" id="skipCloudAskSession" />
        <span>本次会话不再询问（每次调用仍会写入模型调用记录）</span>
      </label>
    </div>
    <div class="modal-foot">
      <button type="button" class="btn btn-secondary" data-close-dlg>取消</button>
      <button type="button" class="btn btn-primary" id="cloudConfirmSendBtn">发送至云端</button>
    </div>
  `;
  dlg.querySelectorAll("[data-close-dlg]").forEach((b) => b.addEventListener("click", () => dlg.close()));
  dlg.querySelector("#cloudConfirmSendBtn").addEventListener("click", () => {
    const skip = dlg.querySelector("#skipCloudAskSession")?.checked;
    if (skip) store.state.settings.session_skip_cloud_confirm = true;
    store.state.modelCalls.unshift({
      call_id: "mc_cloud_" + Date.now().toString(36),
      provider: `cloud:${provider}`,
      model: "deepseek-chat",
      purpose,
      target: "助手实时会话",
      chars_sent: charsCount,
      tokens_in: Math.round(charsCount * 0.65),
      tokens_out: 310,
      duration_ms: 2100,
      ok: true,
      created_at: new Date().toISOString(),
    });
    bus.emit("model_call", { provider: `cloud:${provider}`, chars_sent: charsCount, purpose });
    dlg.close();
    if (typeof onConfirm === "function") onConfirm();
  });
  showDialog(dlg);
}

/* 1. 导入新书弹窗（合并上传 TXT 与扫描 输入/ 目录） */
export function openImportModal() {
  const dlg = document.getElementById("importModal");
  if (!dlg) return;
  wireBackdropClose(dlg);

  let skipLlmFastMode = true;
  let intakeRun = null;
  let intakeShowAll = false;
  const INTAKE_LIST_PREVIEW = 8;

  const paintIntakeProgress = () => {
    const card = dlg.querySelector("#intakeProgressCard");
    if (!card || !intakeRun) return;
    const label = card.querySelector("#intakeProgressLabel");
    if (label) label.textContent = intakeRun.label || "";
    const bar = card.querySelector("#intakeProgressBar");
    if (bar) bar.style.width = `${Math.max(2, Math.min(100, Number(intakeRun.percent) || 0))}%`;
  };

  const renderIntakeRunItems = (run) => {
    const items = Array.isArray(run?.items) ? run.items : [];
    const errors = Array.isArray(run?.errors) ? run.errors : [];
    if (items.length === 0 && errors.length === 0) return "";
    const visibleItems = intakeShowAll ? items : items.slice(0, INTAKE_LIST_PREVIEW);
    const itemRows = visibleItems
      .map((it, idx) => {
        const name = it.filename || it.title || it.name || `第 ${idx + 1} 份文件`;
        const awaiting = it.status === "awaiting_approval" || it.status === "pending";
        const doneStatuses = ["ok", "ingested", "created", "completed", "done"];
        const skippedStatuses = ["already_exists", "duplicate", "skipped", "unchanged"];
        const statusText = awaiting
          ? "待核定归组"
          : it.status && skippedStatuses.includes(String(it.status))
            ? "已存在，已跳过"
            : it.status && !doneStatuses.includes(String(it.status))
              ? String(it.status)
              : "已写入书库";
        const badgeCls = awaiting ? "badge-amber" : it.status && skippedStatuses.includes(String(it.status)) ? "" : "badge-green";
        const reason = it.proposal?.reason || it.reason || "";
        return `<div class="process-step is-done"><span class="process-step-dot is-done"></span><span><strong>${escapeHtml(name)}</strong> <span class="badge ${badgeCls}">${escapeHtml(statusText)}</span>${reason ? `<span class="section-sub" style="margin-left: 6px;">${escapeHtml(reason)}</span>` : ""}</span></div>`;
      })
      .join("");
    const errRows = errors
      .map((er) => {
        const name = er.filename || er.title || "未导入文件";
        const hint = er.user_hint || er.title || er.message || "未通过校验";
        return `<div class="process-step is-failed"><span class="process-step-dot is-failed"></span><span><strong>${escapeHtml(name)}</strong> <span class="badge badge-red">未导入</span><span class="section-sub" style="margin-left: 6px;">${escapeHtml(hint)}</span></span></div>`;
      })
      .join("");
    const hiddenCount = Math.max(0, items.length - visibleItems.length);
    const more = hiddenCount > 0
      ? `<div class="section-sub" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
           <span>其余 ${hiddenCount} 份已按同样流程处理，可在书架与待确认列表查看。</span>
           <button type="button" class="btn btn-plain btn-sm" id="btnIntakeShowAll">展开全部 ${items.length} 项</button>
         </div>`
      : items.length > INTAKE_LIST_PREVIEW
        ? `<div class="section-sub"><button type="button" class="btn btn-plain btn-sm" id="btnIntakeShowAll">收起，只看前 ${INTAKE_LIST_PREVIEW} 项</button></div>`
        : "";
    return `<div class="process-steps" style="max-height: 320px; overflow-y: auto; contain: content;">${itemRows}${errRows}${more}</div>`;
  };

  const renderIntakeProgressCard = () => {
    if (!intakeRun) return "";
    const running = ["uploading", "processing", "scanning"].includes(intakeRun.phase);
    const badges = running
      ? '<span class="btn-spinner"></span><span class="badge badge-blue">进行中</span>'
      : intakeRun.failed
        ? '<span class="badge badge-red">未完成</span>'
        : '<span class="badge badge-green">已完成</span>';
    return `
      <div class="card-inset process-panel${intakeRun.failed ? " is-failed" : ""}" id="intakeProgressCard" aria-live="polite">
        <div class="hero-badges-row">
          ${badges}
          <strong id="intakeProgressLabel">${escapeHtml(intakeRun.label || "")}</strong>
        </div>
        ${
          intakeRun.phase === "uploading"
            ? `<div class="progress-rail"><div class="progress-fill" id="intakeProgressBar" style="width: ${Math.max(2, Math.min(100, Number(intakeRun.percent) || 0))}%"></div></div>`
            : ""
        }
        ${intakeRun.hint ? `<div class="section-sub">${escapeHtml(intakeRun.hint)}</div>` : ""}
        ${renderIntakeRunItems(intakeRun)}
      </div>`;
  };

  const describeUploadResult = (out, selectedCount) => {
    const items = Array.isArray(out?.items) ? out.items : [];
    const errors = Array.isArray(out?.errors) ? out.errors : [];
    const awaiting = items.filter((item) => item.status === "awaiting_approval").length;
    const entered = items.length - awaiting;
    const parts = [];
    if (entered > 0) parts.push(`${entered} 份已写入书库`);
    if (awaiting > 0) parts.push(`${awaiting} 份待核定，确认后显示在书架`);
    if (errors.length > 0) parts.push(`${errors.length} 份未导入`);
    if (parts.length === 0) {
      return errors[0]?.user_hint || errors[0]?.title || `未接收到可导入文件（已选择 ${selectedCount} 份）`;
    }
    return parts.join("，") + (errors[0]?.user_hint ? `。${errors[0].user_hint}` : "");
  };

  const uploadSelectedFiles = async (files, input) => {
    const selectedCount = files.length;
    if (!selectedCount) {
      showToast("没有选择可导入的 TXT 文件", { kind: "warn" });
      return;
    }
    intakeRun = {
      phase: "uploading",
      percent: 0,
      label: `正在上传 ${selectedCount} 份文件（0%）…`,
      hint: "上传完成后服务端会逐份做编码探测、去重与分类分组",
      items: [],
      errors: [],
    };
    renderBody();
    try {
      const out = await api.uploadFiles(files, {
        skipLlmFastMode,
        onProgress: (p) => {
          if (!intakeRun) return;
          if (p.phase === "upload") {
            intakeRun.phase = "uploading";
            intakeRun.percent = p.percent || 0;
            intakeRun.label = `正在上传 ${selectedCount} 份文件（${p.percent || 0}%）…`;
            intakeRun.hint = "上传完成后服务端会逐份做编码探测、去重与分类分组";
          } else if (p.phase === "processing") {
            intakeRun.phase = "processing";
            intakeRun.percent = 100;
            intakeRun.label = `文件已送达，服务端正识别编码、去重并分组 ${selectedCount} 份书稿…`;
            intakeRun.hint = "大文件可能需要十几秒，请稍候；完成后会逐条列出结果";
          }
          paintIntakeProgress();
        },
      });
      const items = Array.isArray(out?.items) ? out.items : [];
      const errors = Array.isArray(out?.errors) ? out.errors : [];
      intakeRun = { phase: "done", label: describeUploadResult(out, selectedCount), hint: "", items, errors };
      showToast(intakeRun.label, { kind: items.length > 0 ? "info" : "warn" });
      renderBody();
    } catch (err) {
      const hint = err?.user_hint || err?.message || "上传失败，请检查图书馆服务状态";
      intakeRun = { phase: "failed", failed: true, label: hint, hint: err?.detail || "可检查文件格式与本地服务状态后重试", items: [], errors: [] };
      showToast(hint, { kind: "warn" });
      renderBody();
    } finally {
      // 允许再次选择同一个文件，否则浏览器不会重复触发 change 事件。
      if (input) input.value = "";
    }
  };

  const renderBody = () => {
    dlg.innerHTML = `
      <div class="modal-head">
        <div class="hero-badges-row">
          <i data-lucide="folder-plus" class="ico-20" style="color: var(--gold);"></i>
          <h3 class="modal-title">导入新书</h3>
        </div>
        <button type="button" class="icon-btn" data-close-dlg aria-label="关闭弹窗">
          <i data-lucide="x" class="ico-16"></i>
        </button>
      </div>
      <div class="modal-body" style="display: flex; flex-direction: column; gap: var(--sp-4);">
        <label class="card-inset hero-badges-row" style="cursor: pointer; justify-content: space-between;">
          <div>
            <strong style="font-size: var(--fs-sm); color: var(--gold-light);">导入时分组策略：${skipLlmFastMode ? "跳过导入时的模型分组" : "同步调用本地分类助手"}</strong>
            <p class="section-sub">需要模型比较文件名和正文时，取消勾选。</p>
          </div>
          <input type="checkbox" id="chkSkipLlmFast" ${skipLlmFastMode ? "checked" : ""} />
        </label>

        ${renderIntakeProgressCard()}

        <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between; gap: var(--sp-4); flex-wrap: wrap;">
          <div>
            <strong style="font-size: var(--fs-body);">方式一：上传本地 TXT 文件或整文件夹</strong>
            <p class="section-sub">可同时选择多份 TXT 文件。</p>
          </div>
          <div class="hero-badges-row">
            <button type="button" class="btn btn-primary" id="btnPickTxtFiles">
              <i data-lucide="file-plus" class="ico-16"></i>
              <span>选择 TXT 文件</span>
            </button>
            <button type="button" class="btn btn-outline" id="btnPickTxtFolder">
              <i data-lucide="folder-open" class="ico-16"></i>
              <span>选择文件夹</span>
            </button>
          </div>
        </div>

        <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between; gap: var(--sp-4); flex-wrap: wrap;">
          <div>
            <strong style="font-size: var(--fs-body);">方式二：扫描便携目录 输入/</strong>
            <p class="section-sub mono">路径：当前项目\输入\*.txt</p>
          </div>
          <button type="button" class="btn btn-secondary" id="btnScanInputDir">
            <i data-lucide="radar" class="ico-16"></i>
            <span>扫描 输入/ 目录</span>
          </button>
        </div>

        <a class="btn btn-outline btn-sm" href="#/governance" data-close-dlg>查看书组和待复核记录</a>
      </div>
      <div class="modal-foot">
        <button type="button" class="btn btn-plain" data-close-dlg>收起到后台</button>
      </div>
    `;

    dlg.querySelectorAll("[data-close-dlg]").forEach((b) => b.addEventListener("click", () => dlg.close()));
    dlg.querySelector("#btnIntakeShowAll")?.addEventListener("click", () => {
      intakeShowAll = !intakeShowAll;
      renderBody();
    });
    dlg.querySelector("#chkSkipLlmFast")?.addEventListener("change", (ev) => {
      skipLlmFastMode = Boolean(ev.target.checked);
      renderBody();
    });
    dlg.querySelector("#btnPickTxtFiles")?.addEventListener("click", () => {
      const inp = document.getElementById("hiddenTxtFiles");
      if (!inp) return;
      inp.onchange = async () => {
        await uploadSelectedFiles(Array.from(inp.files || []), inp);
      };
      inp.click();
    });
    dlg.querySelector("#btnPickTxtFolder")?.addEventListener("click", () => {
      const inp = document.getElementById("hiddenTxtFolder");
      if (!inp) return;
      inp.onchange = async () => {
        const txts = Array.from(inp.files || []).filter((f) => f.name.toLowerCase().endsWith(".txt"));
        await uploadSelectedFiles(txts, inp);
      };
      inp.click();
    });
    dlg.querySelector("#btnScanInputDir")?.addEventListener("click", async () => {
      intakeShowAll = false;
      intakeRun = {
        phase: "scanning",
        label: "正在扫描 输入/ 目录：读取文件、识别编码、去重并分组…",
        hint: "大目录可能需要一会儿，完成后会逐条列出处理结果",
        items: [],
        errors: [],
      };
      renderBody();
      try {
        const out = await api.scanIntakeDir({ skipLlmFastMode });
        const items = Array.isArray(out?.items) ? out.items : [];
        const errors = Array.isArray(out?.errors) ? out.errors : [];
        intakeRun = {
          phase: "done",
          label: `已扫描 输入/ 目录：${items.length} 份已处理${errors.length ? `，${errors.length} 份未导入` : ""}`,
          hint: "",
          items,
          errors,
        };
        showToast(intakeRun.label, { kind: items.length > 0 ? "info" : "warn" });
        renderBody();
      } catch (err) {
        const hint = err?.user_hint || err?.message || "扫描 输入/ 目录失败，请检查图书馆服务状态";
        intakeRun = { phase: "failed", failed: true, label: hint, hint: err?.detail || "请检查 输入/ 目录权限或本地服务状态", items: [], errors: [] };
        showToast(hint, { kind: "warn" });
        renderBody();
      }
    });
    if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
  };

  renderBody();
  showDialog(dlg);
}

/* 3. 编辑书籍资料弹窗 */
export function openEditBookModal(workId) {
  const work = store.getWork(workId);
  if (!work) return;
  const dlg = document.getElementById("editBookModal");
  if (!dlg) return;
  wireBackdropClose(dlg);

  dlg.innerHTML = `
    <div class="modal-head">
      <h3 class="modal-title">编辑《${escapeHtml(work.title)}》资料</h3>
      <button type="button" class="icon-btn" data-close-dlg aria-label="关闭弹窗">
        <i data-lucide="x" class="ico-16"></i>
      </button>
    </div>
    <div class="modal-body" style="display: flex; flex-direction: column; gap: var(--sp-3);">
      <p class="section-sub">人工修改写入最高优先层（human），后续重跑流水线或助手打标均不会覆盖；改书名与作者不会造成切片或图片断链（AC-01）。</p>
      <div style="display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-3);">
        <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
          <span>书名</span>
          <input class="input" id="editTitleIn" value="${escapeHtml(work.title)}" />
        </label>
        <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
          <span>作者</span>
          <input class="input" id="editAuthorIn" value="${escapeHtml(work.author)}" />
        </label>
      </div>
      <div style="display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-3);">
        <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
          <span>所属分馆</span>
          <select class="select" id="editChannelSel">
            <option value="literary" ${work.channel === "literary" ? "selected" : ""}>传世名著馆</option>
            <option value="webnovel" ${work.channel === "webnovel" ? "selected" : ""}>幻想网文馆</option>
          </select>
        </label>
        <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
          <span>书系名称</span>
          <input class="input" id="editSeriesIn" value="${escapeHtml(work.series_name || "")}" placeholder="留空表示独立单书" />
        </label>
      </div>
      <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
        <span>一句话导语（Logline）</span>
        <textarea class="textarea" id="editLoglineIn">${escapeHtml(work.logline || "")}</textarea>
      </label>
      <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
        <span>排雷与调性胶囊</span>
        <input class="input" id="editMoodIn" value="${escapeHtml(work.mood_pill || "")}" />
      </label>
    </div>
    <div class="modal-foot">
      <button type="button" class="btn btn-plain" data-close-dlg>取消</button>
      <button type="button" class="btn btn-primary" id="btnSaveBookEdit">保存修改</button>
    </div>
  `;
  dlg.querySelectorAll("[data-close-dlg]").forEach((b) => b.addEventListener("click", () => dlg.close()));
  dlg.querySelector("#btnSaveBookEdit").addEventListener("click", async () => {
    const seriesName = dlg.querySelector("#editSeriesIn").value.trim();
    await api.patchWork(workId, {
      title: dlg.querySelector("#editTitleIn").value.trim() || work.title,
      author: dlg.querySelector("#editAuthorIn").value.trim() || work.author,
      channel: dlg.querySelector("#editChannelSel").value,
      series_name: seriesName || null,
      series_id: seriesName ? (work.series_id || "series_" + workId) : null,
      logline: dlg.querySelector("#editLoglineIn").value.trim(),
      mood_pill: dlg.querySelector("#editMoodIn").value.trim(),
    });
    dlg.close();
    showToast("已保存书籍资料");
  });
  showDialog(dlg);
}

/* 4. 任务状态队列速览弹窗 */
export function openTaskQueueModal() {
  const dlg = document.getElementById("taskQueueModal");
  if (!dlg) return;
  wireBackdropClose(dlg);
  const sch = store.state.scheduler;
  const tasks = store.state.tasks.slice(0, 8);

  dlg.innerHTML = `
    <div class="modal-head">
      <div>
        <h3 class="modal-title">流水线任务队列速览</h3>
        <p class="section-sub mono">显卡：${escapeHtml(sch.gpu_state)} · 模型：${escapeHtml(sch.active_model)} · 显存 ${(sch.vram_used_mb / 1024).toFixed(1)}G / ${(sch.vram_total_mb / 1024).toFixed(0)}G</p>
      </div>
      <button type="button" class="icon-btn" data-close-dlg aria-label="关闭弹窗">
        <i data-lucide="x" class="ico-16"></i>
      </button>
    </div>
    <div class="modal-body" style="display: flex; flex-direction: column; gap: var(--sp-2);">
      ${tasks
        .map(
          (t) => `
        <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3);">
          <div>
            <div class="hero-badges-row">
              <strong class="serif">《${escapeHtml(t.work_title)}》</strong>
              <span class="badge">${escapeHtml(t.stage_key)}</span>
              ${t.chunk_idx !== null ? `<span class="mono dim">第 ${t.chunk_idx + 1} 片</span>` : ""}
            </div>
            <p class="section-sub">${escapeHtml(t.progress?.note || "")}${t.progress?.total > 1 ? ` · ${t.progress.cur}/${t.progress.total}` : ""}</p>
          </div>
          <span class="pill pill-${t.state === "cancelled" ? "pending" : escapeHtml(t.state)}">${escapeHtml(t.state)}</span>
        </div>
      `
        )
        .join("")}
    </div>
    <div class="modal-foot">
      <button type="button" class="btn btn-plain" data-close-dlg>关闭</button>
      <button type="button" class="btn btn-primary" id="btnGoFullTasks">前往加工中心完整台</button>
    </div>
  `;
  dlg.querySelectorAll("[data-close-dlg]").forEach((b) => b.addEventListener("click", () => dlg.close()));
  dlg.querySelector("#btnGoFullTasks").addEventListener("click", () => {
    dlg.close();
    router.go("#/tasks");
  });
  showDialog(dlg);
}

bus.on("store.changed", ({ reason } = {}) => {
  if (["task_progress", "task_queue_updated", "live_sync"].includes(reason)
      && document.getElementById("taskQueueModal")?.open) openTaskQueueModal();
});

/* 5. 添加角色弹窗 */
export function openAddPersonModal(workId, onAdded) {
  const dlg = document.getElementById("addPersonModal");
  if (!dlg) return;
  wireBackdropClose(dlg);
  const relNodes = store.state.relations[workId]?.nodes || [];
  const existingIds = new Set((store.state.persons[workId] || []).map((p) => p.entity_id));
  const candidates = relNodes.filter((n) => !existingIds.has(n.entity_id));

  dlg.innerHTML = `
    <div class="modal-head">
      <h3 class="modal-title">添加人物档案卡</h3>
      <button type="button" class="icon-btn" data-close-dlg aria-label="关闭弹窗">
        <i data-lucide="x" class="ico-16"></i>
      </button>
    </div>
    <div class="modal-body" style="display: flex; flex-direction: column; gap: var(--sp-3);">
      ${
        candidates.length
          ? `<div>
              <div class="dim" style="font-size: var(--fs-xs); margin-bottom: var(--sp-2);">从已出场关系名单勾选（可多选）</div>
              <div class="hero-badges-row">
                ${candidates
                  .map(
                    (c) => `
                  <label class="tag" style="cursor: pointer;">
                    <input type="checkbox" value="${escapeHtml(c.name)}" data-cand-person />
                    <span>${escapeHtml(c.name)}（${escapeHtml(c.role || c.faction)}）</span>
                  </label>
                `
                  )
                  .join("")}
              </div>
            </div>`
          : ""
      }
      <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
        <span>手动输入新角色姓名（多个用逗号分隔）</span>
        <input class="input" id="manualPersonNames" placeholder="例如：朱先生，白灵" />
      </label>
    </div>
    <div class="modal-foot">
      <button type="button" class="btn btn-plain" data-close-dlg>取消</button>
      <button type="button" class="btn btn-primary" id="btnAddPersonSubmit">添加并排入档案抽取</button>
    </div>
  `;
  dlg.querySelectorAll("[data-close-dlg]").forEach((b) => b.addEventListener("click", () => dlg.close()));
  dlg.querySelector("#btnAddPersonSubmit").addEventListener("click", async () => {
    const checked = Array.from(dlg.querySelectorAll("[data-cand-person]:checked")).map((el) => el.value);
    const manual = dlg
      .querySelector("#manualPersonNames")
      .value.split(/[,，、]/)
      .map((s) => s.trim())
      .filter(Boolean);
    const names = Array.from(new Set([...checked, ...manual]));
    if (!names.length) {
      showToast("请至少勾选或输入一位角色姓名", { kind: "warn" });
      return;
    }
    if (api.liveAvailable) {
      const btn = dlg.querySelector("#btnAddPersonSubmit");
      if (btn) btn.disabled = true;
      try {
        const res = await api.addPersons(workId, names);
        const addedItems = Array.isArray(res?.items) ? res.items : [];
        // 兜底保证人物列表即时出现新角色（即使实时同步稍有延迟，也不至于仍显示"还没有人物档案"）。
        const list = store.state.persons[workId] || [];
        for (const it of addedItems) {
          if (it?.entity_id && !list.some((p) => p.entity_id === it.entity_id)) {
            list.push({
              entity_id: it.entity_id,
              name: it.name || "未命名角色",
              role_tier: it.role_tier || "supporting",
              faction: it.faction || "待核定",
              first_chunk_idx: it.first_chunk_idx ?? 0,
              avatar_url: "",
              aliases: [],
              brief: it.brief || "由读者手动增补入人物名册，等待档案抽取。",
              greeting: `我是${it.name || "新角色"}，刚入馆建档，咱们可就已读章节聊聊。`,
              visual_spec: { appearance_fact: "待从原句提取", inferred_detail: "待推演衣饰细节", comfy_params: "CFG 5.5 · 832×1216" },
              art_slots: {},
              _pending_dossier: true,
            });
          }
        }
        if (addedItems.length) store.state.persons[workId] = list;
        dlg.close();
        const queuedNote = res?.dossier_enqueued ? "，已排入人物档案抽取队列" : "，待有已确认脉络片后再排档案抽取";
        showToast(`已添加 ${addedItems.length || names.length} 位角色并写入数据库${queuedNote}`);
        if (typeof onAdded === "function") onAdded(addedItems[0]?.entity_id || null);
      } catch (err) {
        showToast(err?.user_hint || err?.message || "添加角色失败，请稍后重试", { kind: "warn" });
        if (btn) btn.disabled = false;
      }
      return;
    }
    store.state.persons[workId] = store.state.persons[workId] || [];
    let lastId = null;
    for (const nm of names) {
      const eid = "ent_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 5);
      lastId = eid;
      store.state.persons[workId].push({
        entity_id: eid,
        name: nm,
        role_tier: "新增角色 · 档案抽取排队中",
        faction: "待核定",
        first_chunk_idx: 0,
        avatar_url: "",
        slot_count: 0,
        chat_enabled: true,
        aliases: [],
        brief: `已由人工加入人物名册，写作助手正在汇总《${store.getWork(workId)?.title || ""}》已确认片中的出场原句。`,
        greeting: `我是${nm}，刚入馆建档，咱们可就已读章节随便聊聊。`,
        spoiler_replies: { early: `关于我（${nm}）在目前章节里的行迹，都在原句里有据可查。`, mid: `越往后走局势越紧，我也得步步留心。` },
        visual_spec: { appearance_fact: "待写作助手从原句提取去修辞外貌", inferred_detail: "待推演衣饰细节", comfy_params: "CFG 5.5 · 832×1216" },
        art_slots: { theme: [], act1: [], act2: [], act3: [], portrait: [], slot01: [], slot02: [], slot03: [], slot04: [], slot05: [], slot06: [] },
      });
    }
    await api.enqueueTask({ work_id: workId, stage_key: "dossier" });
    dlg.close();
    showToast(`已添加 ${names.length} 位角色并排入档案任务`);
    if (typeof onAdded === "function") onAdded(lastId);
  });
  showDialog(dlg);
}

/* 6. 图片大图与多版本管理弹窗 */
export function openArtLightboxModal({ workId, entityId, slotKey, slotLabel, onChanged }) {
  const person = api.getPersons(workId).find((p) => p.entity_id === entityId);
  if (!person) return;
  const versions = person.art_slots?.[slotKey] || [];
  const dlg = document.getElementById("artLightboxModal");
  if (!dlg) return;
  wireBackdropClose(dlg);

  let activeVer = versions.find((v) => v.is_active) || versions[0] || null;

  const render = () => {
    dlg.innerHTML = `
      <div class="modal-head">
        <div>
          <h3 class="modal-title">${escapeHtml(person.name)} · ${escapeHtml(slotLabel)}（<span class="mono">${escapeHtml(slotKey)}</span>）</h3>
          <p class="section-sub">支持多版本并存回溯，切换激活版本立即同步至立绘与书架展示</p>
        </div>
        <button type="button" class="icon-btn" data-close-dlg aria-label="关闭弹窗">
          <i data-lucide="x" class="ico-16"></i>
        </button>
      </div>
      <div class="modal-body" style="display: flex; flex-direction: column; gap: var(--sp-4); align-items: center;">
        ${
          activeVer
            ? `<img src="${escapeHtml(activeVer.blob_url)}" alt="${escapeHtml(person.name)} ${escapeHtml(slotLabel)}" style="max-height: 52vh; border-radius: var(--radius-md); border: 1px solid var(--border-gold);" />`
            : `<div class="empty" style="padding: var(--sp-10);"><span class="empty-title">该槽位尚未生成图片，可点击下方重绘入队</span></div>`
        }
        <div class="hero-badges-row">
          ${versions
            .map(
              (v) => `
            <button type="button" class="btn ${v === activeVer ? "btn-secondary" : "btn-outline"} btn-sm mono" data-pick-ver="${escapeHtml(v.value_id)}">
              v${v.version_no} ${v.is_active ? "· 当前使用" : ""}
            </button>
          `
            )
            .join("")}
        </div>
      </div>
      <div class="modal-foot">
        <button type="button" class="btn btn-outline" id="btnRedrawSlot">重绘新版本</button>
        ${
          activeVer && !activeVer.is_active
            ? `<button type="button" class="btn btn-primary" id="btnSetSlotActive">设为当前激活版本</button>`
            : `<button type="button" class="btn btn-plain" data-close-dlg>关闭</button>`
        }
      </div>
    `;

    dlg.querySelectorAll("[data-close-dlg]").forEach((b) => b.addEventListener("click", () => dlg.close()));
    dlg.querySelectorAll("[data-pick-ver]").forEach((b) => {
      b.addEventListener("click", () => {
        activeVer = versions.find((v) => v.value_id === b.dataset.pickVer) || activeVer;
        render();
      });
    });
    dlg.querySelector("#btnSetSlotActive")?.addEventListener("click", async () => {
      if (api.liveAvailable && activeVer?.value_id) {
        await api.activateArtSlot(activeVer.value_id);
        showToast(`已将 ${slotLabel} 切换为 v${activeVer.version_no}`);
        if (typeof onChanged === "function") onChanged();
        dlg.close();
        return;
      }
      versions.forEach((v) => {
        v.is_active = v === activeVer;
      });
      if (slotKey === "portrait" && activeVer) {
        person.avatar_url = activeVer.blob_url;
      }
      showToast(`已将 ${slotLabel} 切换为 v${activeVer.version_no}`);
      if (typeof onChanged === "function") onChanged();
      render();
    });
    dlg.querySelector("#btnRedrawSlot")?.addEventListener("click", async () => {
      await api.requestArt(workId, entityId, [slotKey]);
      dlg.close();
      showToast(`已将 ${person.name} · ${slotLabel} 加入 ComfyUI 生图波次队列`);
      if (typeof onChanged === "function") onChanged();
    });
    if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
  };

  render();
  showDialog(dlg);
}

/* 7. V2.7 多维受控标签精修台（证据溯源 + 四维全词表搜索 + 同义词归一防造词闸门 + 单书重打标） */
export async function openTagEditModal(workId) {
  const work = store.getWork(workId);
  if (!work) return;
  const dlg = document.getElementById("tagEditModal");
  if (!dlg) return;
  wireBackdropClose(dlg);

  const dims = (store.state.taxonomy?.dimensions || []).filter((d) => (d.options || []).length > 0);
  let activeDimKey = dims.find((d) => d.key === "world_setting")?.key || dims[0]?.key || "core_tags";
  let searchKw = "";
  let gateHint = null;
  let pendingRegisterTag = "";
  let retagging = false;
  let detail = {
    tags: work.tags || [],
    human_locked: Boolean(work.tag_locked),
    tier: work.tag_tier || "L0_rule",
    confidence: work.tag_confidence || 0.85,
    evidence: work.tag_evidence || {},
    l0_candidates: [],
    prototype_candidates: [],
  };

  const workingTags = new Set(work.tags || []);

  const dimOfTag = (t) => {
    for (const d of dims) {
      if ((d.options || []).includes(t)) return d.key;
    }
    return "wild";
  };

  const render = () => {
    const kw = searchKw.trim().toLowerCase();
    const curDim = dims.find((d) => d.key === activeDimKey) || dims[0] || { key: "core_tags", label: "核心标签", options: [] };
    const pool = kw
      ? Array.from(new Set(dims.flatMap((d) => d.options || []))).filter((o) => o.toLowerCase().includes(kw))
      : (curDim.options || []);
    const suggestions = Array.from(
      new Set([
        ...(detail.l0_candidates || []),
        ...(detail.prototype_candidates || []).map((p) => p.tag),
      ])
    ).filter((t) => t && !workingTags.has(t));

    dlg.innerHTML = `
      <div class="modal-head">
        <div>
          <h3 class="modal-title">多维受控标签精修台 · 《${escapeHtml(work.title)}》</h3>
          <div class="dim" style="font-size: var(--fs-xs); margin-top: 2px;">
            当前层级：<span class="mono" style="color: var(--gold-light);">${escapeHtml(detail.human_locked ? "人工优先锁 (human)" : detail.tier)}</span>
            · 置信度 <span class="mono">${Math.round((detail.confidence || 0.85) * 100)}%</span>
            · 受控防造词闸门已启用
          </div>
        </div>
        <button type="button" class="icon-btn" data-close-dlg aria-label="关闭弹窗">
          <i data-lucide="x" class="ico-16"></i>
        </button>
      </div>

      <div class="modal-body" style="display: flex; flex-direction: column; gap: var(--sp-3);">
        <div>
          <div class="section-head" style="margin-bottom: var(--sp-2);">
            <span class="dim" style="font-size: var(--fs-xs);">当前生效标签与命中证据锚点（保存后升格为人工锁，自动打标永不覆盖）</span>
            <div class="hero-badges-row">
              <button type="button" class="btn btn-outline btn-sm" id="btnRetagFast" ${retagging ? "disabled" : ""}>
                ${retagging ? '<span class="btn-spinner"></span>' : ""}L0+原型秒算
              </button>
              <button type="button" class="btn btn-secondary btn-sm" id="btnRetagLlm" ${retagging ? "disabled" : ""}>
                常驻12B精判
              </button>
            </div>
          </div>

          <div class="tag-evidence-list">
            ${
              workingTags.size === 0
                ? `<div class="card-inset dim" style="font-size: var(--fs-sm);">已人工置空（保存后保持空标签锁，不被后台自动覆盖）</div>`
                : Array.from(workingTags)
                    .map((t) => {
                      const ev = (detail.evidence || {})[t] || {};
                      const dk = dimOfTag(t);
                      const isWild = dk === "wild";
                      return `
                  <div class="tag-evidence-item ${isWild ? "is-wild" : ""}">
                    <div class="hero-badges-row">
                      <span class="badge ${isWild ? "badge-red" : "badge-gold"}">${escapeHtml(t)}</span>
                      <span class="mono dim" style="font-size: var(--fs-xs);">${escapeHtml(isWild ? "非词表野词" : (ev.src || "受控词表"))}</span>
                      <span class="dim" style="font-size: var(--fs-xs);">${escapeHtml(ev.why || (isWild ? "不在官方受控词表中，建议移除或点右侧归一" : "人工/规则选定"))}</span>
                    </div>
                    <button type="button" class="tag-del" data-del-tag="${escapeHtml(t)}" aria-label="移除标签">×</button>
                  </div>`;
                    })
                    .join("")
            }
          </div>
        </div>

        ${
          suggestions.length > 0
            ? `
          <div class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-2);">
            <span class="dim" style="font-size: var(--fs-xs);">本作品多信号智能推荐候选（L0 章节扫描 + 语义原型先验）：</span>
            <div class="hero-badges-row">
              ${suggestions
                .slice(0, 8)
                .map((s) => `<button type="button" class="tag-add" data-add-tag="${escapeHtml(s)}">+ ${escapeHtml(s)}</button>`)
                .join("")}
            </div>
          </div>`
            : ""
        }

        <div style="display: flex; flex-direction: column; gap: var(--sp-2);">
          <div class="section-head">
            <div class="segmented" role="tablist">
              ${dims
                .map(
                  (d) => `
                <button type="button" class="seg-btn ${!kw && d.key === curDim.key ? "is-active" : ""}" data-modal-dim="${escapeHtml(d.key)}">
                  ${escapeHtml(d.label.replace(/底座|与叙事机制|与排雷锚点/g, ""))} (${(d.options || []).length})
                </button>`
                )
                .join("")}
            </div>
            <input class="input" id="modalVocabSearch" value="${escapeHtml(searchKw)}" placeholder="搜索受控标签或输入同义词（如：华娱/女装）" style="width: 240px;" />
          </div>

          <div class="tag-vocab-box">
            ${
              pool.filter((o) => !workingTags.has(o)).length === 0
                ? `<span class="dim" style="font-size: var(--fs-xs);">当前分面无更多匹配受控词，可尝试下方同义词归一检测。</span>`
                : pool
                    .filter((o) => !workingTags.has(o))
                    .map((o) => `<button type="button" class="tag-add" data-add-tag="${escapeHtml(o)}">+ ${escapeHtml(o)}</button>`)
                    .join("")
            }
          </div>
        </div>

        <div class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-2);">
          <div class="hero-badges-row">
            <input class="input" id="customTagIn" placeholder="同义词检测与防造词闸门：输入任意词（如“大明王朝”“华娱”“曹贼”）自动对齐官方标准词" style="flex: 1;" />
            <button type="button" class="btn btn-outline btn-sm" id="btnAddCustomTag">校验并添加</button>
          </div>
          ${
            gateHint
              ? `<div class="hero-badges-row" style="font-size: var(--fs-xs); color: ${gateHint.ok ? "var(--emerald)" : "var(--amber)"};">
                  <span>${escapeHtml(gateHint.msg)}</span>
                  ${
                    gateHint.suggestions?.length
                      ? gateHint.suggestions.map((sg) => `<button type="button" class="tag-add" data-add-tag="${escapeHtml(sg)}">改用「${escapeHtml(sg)}」</button>`).join("")
                      : ""
                  }
                  ${
                    pendingRegisterTag
                      ? `<button type="button" class="btn btn-outline btn-sm" id="btnRegisterOfficialTag">正式扩容「${escapeHtml(pendingRegisterTag)}」至当前维度并使用</button>`
                      : ""
                  }
                </div>`
              : ""
          }
        </div>
      </div>

      <div class="modal-foot">
        <button type="button" class="btn btn-plain" data-close-dlg>取消</button>
        <button type="button" class="btn btn-primary" id="btnSaveHumanTags">锁定保存受控标签</button>
      </div>
    `;

    dlg.querySelectorAll("[data-close-dlg]").forEach((b) => b.addEventListener("click", () => dlg.close()));
    dlg.querySelectorAll("[data-modal-dim]").forEach((b) => {
      b.addEventListener("click", () => {
        activeDimKey = b.dataset.modalDim;
        searchKw = "";
        render();
      });
    });
    const searchEl = dlg.querySelector("#modalVocabSearch");
    searchEl?.addEventListener("input", (ev) => {
      searchKw = ev.target.value;
      render();
      const nextEl = dlg.querySelector("#modalVocabSearch");
      if (nextEl) {
        nextEl.focus();
        nextEl.setSelectionRange(searchKw.length, searchKw.length);
      }
    });
    dlg.querySelectorAll("[data-del-tag]").forEach((b) => {
      b.addEventListener("click", () => {
        workingTags.delete(b.dataset.delTag);
        render();
      });
    });
    dlg.querySelectorAll("[data-add-tag]").forEach((b) => {
      b.addEventListener("click", () => {
        workingTags.add(b.dataset.addTag);
        gateHint = null;
        pendingRegisterTag = "";
        render();
      });
    });
    dlg.querySelector("#btnAddCustomTag")?.addEventListener("click", async () => {
      const v = dlg.querySelector("#customTagIn").value.trim();
      if (!v) return;
      const norm = await api.normalizeTagInput(v);
      if (norm.accepted && norm.canonical) {
        workingTags.add(norm.canonical);
        pendingRegisterTag = "";
        gateHint = {
          ok: true,
          msg: norm.canonical === v
            ? `已精确匹配受控标准词「${norm.canonical}」`
            : `防造词闸门已将「${v}」自动归一为官方标准词「${norm.canonical}」`,
        };
      } else {
        pendingRegisterTag = v.slice(0, 14);
        gateHint = {
          ok: false,
          msg: `「${v}」不在官方受控词表中，已拦截自由造词。建议选用相近标准词，或显式扩容进词表：`,
          suggestions: norm.suggestions || [],
        };
      }
      render();
    });
    dlg.querySelector("#btnRegisterOfficialTag")?.addEventListener("click", async () => {
      if (!pendingRegisterTag) return;
      workingTags.add(pendingRegisterTag);
      await api.patchWork(workId, {
        tags: Array.from(workingTags),
        register_to_taxonomy_dim: activeDimKey,
        strict_taxonomy: true,
      });
      dlg.close();
      showToast(`已将「${pendingRegisterTag}」正式扩容至官方词表并锁定保存`);
    });
    const runRetag = async (forceLlm) => {
      retagging = true;
      render();
      try {
        const r = await api.retagWork(workId, { force_llm: forceLlm });
        workingTags.clear();
        (r.tags || []).forEach((t) => workingTags.add(t));
        detail = await api.getWorkTagDetail(workId);
        showToast(r.human_protected ? "已保留人工标签，可直接编辑后保存" :
          r.tier === "needs_review" ? "证据不足，请确认题材" : `打标完成：${(r.tags || []).join(" · ")}`);
      } catch (err) {
        showToast(err?.user_hint || err?.message || "重打标未完成", { kind: "warn" });
      } finally {
        retagging = false;
        render();
      }
    };
    dlg.querySelector("#btnRetagFast")?.addEventListener("click", () => runRetag(false));
    dlg.querySelector("#btnRetagLlm")?.addEventListener("click", () => runRetag(true));
    dlg.querySelector("#btnSaveHumanTags")?.addEventListener("click", async () => {
      await api.patchWork(workId, { tags: Array.from(workingTags), strict_taxonomy: true });
      dlg.close();
      showToast("受控标签已锁定至人工优先层");
    });
    if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
  };

  render();
  showDialog(dlg);
  try {
    detail = await api.getWorkTagDetail(workId);
    render();
  } catch (e) {}
}

/* 作品家族三级身份（书系 Series → 作品 Works → 版本栈 Editions）与双轨拖拽抽屉（06 §二.6 + 继承 0.7.2 family.html 管理能力） */
export function openSeriesDrawer(seriesId) {
  let activeSeriesId = seriesId;
  const dlg = document.getElementById("seriesDrawer");
  if (!dlg) return;
  wireBackdropClose(dlg);

  const renderMemberCard = (ser, m) => {
    const kindMeta = WORK_KIND_META[m.work_kind] || { label: m.work_kind || "正传", badge: "badge-gold" };
    const isMain = m.work_id === ser.main_work_id;
    const editions = m.editions || [];
    const otherSeries = store.state.series.filter((s) => s.series_id !== ser.series_id);
    const memberWork = store.getWork(m.work_id);
    const summaryText = memberWork?.book_summary?.content || m.book_summary?.content || "";

    return `
      <div class="card-inset family-member-card" draggable="true" data-drag-work="${escapeHtml(m.work_id)}" style="display: flex; flex-direction: column; gap: var(--sp-2);">
        <div class="section-head">
          <div class="hero-badges-row">
            <i data-lucide="grip-vertical" class="ico-12 dim"></i>
            <strong class="serif">${escapeHtml(m.title)}</strong>
            <span class="badge ${kindMeta.badge}">${escapeHtml(kindMeta.label)}</span>
            ${isMain ? `<span class="badge badge-gold">书架主卡代表</span>` : ""}
          </div>
          <span class="mono dim" style="font-size: var(--fs-xs);">${formatChars(m.char_count)}</span>
        </div>
        <p class="section-sub">${escapeHtml(m.edition_note || "")}</p>
        ${
          summaryText
            ? `<p class="section-sub" style="display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; color: var(--text-main);"><strong style="color: var(--gold-light);">书简介：</strong>${escapeHtml(summaryText)}</p>`
            : ""
        }
        ${
          editions.length > 0
            ? `<div class="edition-stack">
                <div class="dim" style="font-size: var(--fs-xs);">挂载版本栈（${editions.length} 份底层 TXT 文件）：</div>
                ${editions
                  .map((ed) => {
                    const roleMeta = EDITION_ROLE_META[ed.edition_role] || { label: ed.edition_role };
                    return `
                      <div class="edition-row">
                        <span class="mono" style="word-break: break-all;">${escapeHtml(ed.original_filename)}</span>
                        <span class="badge ${ed.absorbed_into_id ? "" : "badge-gold"}">${escapeHtml(roleMeta.label)} · ${formatChars(ed.char_count)}</span>
                      </div>
                    `;
                  })
                  .join("")}
              </div>`
            : ""
        }
        <div class="hero-badges-row">
          <button type="button" class="btn btn-secondary btn-sm" data-open-member="${escapeHtml(m.work_id)}">打开阅读</button>
          ${
            !isMain
              ? `<button type="button" class="btn btn-outline btn-sm" data-set-main="${escapeHtml(m.work_id)}">设为主卡</button>`
              : ""
          }
          ${
            !isMain
              ? `<button type="button" class="btn btn-outline btn-sm" data-toggle-lane="${escapeHtml(m.work_id)}">${m.continuity_lane === "canonical" ? "移至平行轨" : "调回正统轨"}</button>`
              : ""
          }
          ${
            ser.members.length > 1
              ? `<button type="button" class="btn btn-plain btn-sm" data-detach-work="${escapeHtml(m.work_id)}">独立成书</button>`
              : ""
          }
        </div>
        ${
          otherSeries.length > 0 && !isMain
            ? `<div class="hero-badges-row" style="padding-top: var(--sp-1);">
                <select class="select" data-move-target-sel="${escapeHtml(m.work_id)}" style="height: 28px; font-size: var(--fs-xs); flex: 1;">
                  ${otherSeries.map((os) => `<option value="${escapeHtml(os.series_id)}">迁往：${escapeHtml(os.name)}</option>`).join("")}
                </select>
                <button type="button" class="btn btn-outline btn-sm" data-move-series-go="${escapeHtml(m.work_id)}">迁移书系</button>
              </div>`
            : ""
        }
      </div>
    `;
  };

  const render = () => {
    const ser = store.state.series.find((s) => s.series_id === activeSeriesId) || store.state.series[0];
    if (!ser) {
      dlg.close();
      return;
    }
    activeSeriesId = ser.series_id;
    const canonical = ser.members.filter((m) => m.continuity_lane === "canonical");
    const parallel = ser.members.filter((m) => m.continuity_lane === "parallel");
    const totalEditions = ser.members.reduce((acc, m) => acc + ((m.editions || []).length || 1), 0);

    dlg.innerHTML = `
      <div class="drawer-head">
        <div class="section-head">
          <div>
            <span class="section-eyebrow">3-TIER SERIES · WORKS · EDITIONS</span>
            <h3 class="modal-title">${escapeHtml(ser.name)}</h3>
          </div>
          <button type="button" class="icon-btn" data-close-dlg aria-label="关闭家族抽屉">
            <i data-lucide="x" class="ico-16"></i>
          </button>
        </div>
        <p class="section-sub">共收纳 <span class="mono">${ser.members.length}</span> 部作品、<span class="mono">${totalEditions}</span> 份原始 TXT 版本；支持将作品卡直接在正统轨与平行轨之间拖拽调轨。</p>
        <div class="filter-tags-scroll no-scrollbar" style="padding-top: var(--sp-1);">
          ${store.state.series
            .map(
              (s) => `
            <button type="button" class="filter-chip ${s.series_id === ser.series_id ? "is-active" : ""}" data-switch-series="${escapeHtml(s.series_id)}">
              ${escapeHtml(s.name)}（${s.members.length}）
            </button>
          `
            )
            .join("")}
        </div>
      </div>
      <div class="drawer-stream">
        <div class="ext-widget-card lane-dropzone" data-lane-drop="canonical">
          <div class="section-head">
            <div class="hero-badges-row">
              <span class="badge badge-gold">正统轨（canonical）</span>
              <span class="mono dim">${canonical.length} 部 · 共享人物身份壳</span>
            </div>
            <span class="dim" style="font-size: var(--fs-xs);">可拖入此处</span>
          </div>
          ${canonical.length === 0 ? `<p class="section-sub">拖拽作品卡到此设为正统轨</p>` : canonical.map((m) => renderMemberCard(ser, m)).join("")}
        </div>

        <div class="ext-widget-card lane-dropzone" data-lane-drop="parallel">
          <div class="section-head">
            <div class="hero-badges-row">
              <span class="badge badge-purple">平行轨（parallel · 同人/魔改/换皮）</span>
              <span class="mono dim">${parallel.length} 部 · 物理隔离防污染正传</span>
            </div>
            <span class="dim" style="font-size: var(--fs-xs);">可拖入此处</span>
          </div>
          ${
            parallel.length === 0
              ? `<p class="section-sub">当前无平行轨衍生作品（可将同人或加料改写本拖入此轨隔离）</p>`
              : parallel.map((m) => renderMemberCard(ser, m)).join("")
          }
        </div>
      </div>
    `;

    dlg.querySelectorAll("[data-close-dlg]").forEach((b) => b.addEventListener("click", () => dlg.close()));
    dlg.querySelectorAll("[data-switch-series]").forEach((b) => {
      b.addEventListener("click", () => {
        activeSeriesId = b.dataset.switchSeries;
        render();
      });
    });
    dlg.querySelectorAll("[data-open-member]").forEach((b) => {
      b.addEventListener("click", () => {
        dlg.close();
        router.go(`#/work/${encodeURIComponent(b.dataset.openMember)}/read?from=shelf`);
      });
    });
    dlg.querySelectorAll("[data-toggle-lane]").forEach((b) => {
      b.addEventListener("click", async () => {
        await api.reorganizeSeriesMember({ series_id: ser.series_id, work_id: b.dataset.toggleLane, action: "switch_lane" });
        showToast("已切换连续性轨道并同步书架卡状态");
        render();
      });
    });
    dlg.querySelectorAll("[data-set-main]").forEach((b) => {
      b.addEventListener("click", async () => {
        await api.reorganizeSeriesMember({ series_id: ser.series_id, work_id: b.dataset.setMain, action: "set_main_work" });
        showToast("已切换书系主卡代表作");
        render();
      });
    });
    dlg.querySelectorAll("[data-detach-work]").forEach((b) => {
      b.addEventListener("click", async () => {
        await api.reorganizeSeriesMember({ series_id: ser.series_id, work_id: b.dataset.detachWork, action: "detach_standalone" });
        showToast("已拆出书系并在主书架独立成书");
        render();
      });
    });
    dlg.querySelectorAll("[data-move-series-go]").forEach((b) => {
      b.addEventListener("click", async () => {
        const wid = b.dataset.moveSeriesGo;
        const sel = dlg.querySelector(`[data-move-target-sel="${wid}"]`);
        if (!sel?.value) return;
        await api.reorganizeSeriesMember({
          series_id: ser.series_id,
          work_id: wid,
          action: "move_to_series",
          target_series_id: sel.value,
        });
        showToast("已迁移至目标书系");
        render();
      });
    });

    /* HTML5 双轨拖拽支持（继承 0.7.2 family.html） */
    let draggedWorkId = null;
    dlg.querySelectorAll("[data-drag-work]").forEach((card) => {
      card.addEventListener("dragstart", (ev) => {
        draggedWorkId = card.dataset.dragWork;
        if (ev.dataTransfer) ev.dataTransfer.setData("text/plain", draggedWorkId);
      });
    });
    dlg.querySelectorAll("[data-lane-drop]").forEach((zone) => {
      zone.addEventListener("dragover", (ev) => {
        ev.preventDefault();
        zone.classList.add("is-dragover");
      });
      zone.addEventListener("dragleave", () => zone.classList.remove("is-dragover"));
      zone.addEventListener("drop", async (ev) => {
        ev.preventDefault();
        zone.classList.remove("is-dragover");
        const wid = draggedWorkId || ev.dataTransfer?.getData("text/plain");
        const targetLane = zone.dataset.laneDrop;
        if (!wid || !targetLane) return;
        const mem = ser.members.find((m) => m.work_id === wid);
        if (!mem || mem.continuity_lane === targetLane) return;
        if (wid === ser.main_work_id && targetLane === "parallel" && canonical.length <= 1) {
          showToast("当前唯一正统轨主卡不可直接拖入平行轨，请先指定其它正统主卡", { kind: "warn" });
          return;
        }
        await api.reorganizeSeriesMember({
          series_id: ser.series_id,
          work_id: wid,
          action: "switch_lane",
          target_lane: targetLane,
        });
        showToast(`已拖拽调入${targetLane === "parallel" ? "平行轨" : "正统轨"}`);
        render();
      });
    });

    if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
  };

  render();
  showDialog(dlg);
}
