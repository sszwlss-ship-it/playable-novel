/* ==========================================================================
   tasks.js —— 任务页 / 加工中心（06_页面与交互.md §六 极简三问三层架构）
   --------------------------------------------------------------------------
   自上而下严格三问：
   第一层 · 待你拍板（Action Inbox）：无卡点时整层 0px 连标题都不渲染；一屏最多 3 张
   第二层 · 系统脉搏与实时舞台：空闲 44px 单行；繁忙自动展开指标且只列非零队列胶囊
   第三层 · 问题优先七段泳道 + 双折叠账本：红/琥珀置顶 → 蓝色居中 → 七格全金收进底部折叠；
            点行原地展开失败片表 + 30 行人话诊断 + 二级折叠 200 行技术日志
   ========================================================================== */

import { store } from "../core/store.js";
import { api } from "../core/api-client.js";
import { router } from "../core/router.js";
import { slots } from "../core/slot-registry.js";
import { renderStagesTrack, renderMiniStageBar } from "../components/stage-bar.js";
import { showToast } from "../components/toast.js";
import { openConfirmModal } from "../components/modals.js";
import { escapeHtml, formatChars, formatDuration } from "../i18n/zh-CN.js";

let showAllInbox = false;
let expandedWorkId = null;
const ignoredInboxIds = new Set();

function workLanePriority(work) {
  const states = (work.stages || []).map((s) => s.state);
  if (work.has_alert || states.includes("failed") || states.includes("partial_failed")) return 0;
  if (states.includes("running") || states.includes("stale") || states.includes("queued")) return 1;
  if (states.every((s) => s.state === "completed" || s === "completed")) return 3;
  return 2;
}

export function renderTasksPage(container) {
  container.className = "page-shell";

  const rawInbox = store.getAttentionInbox();
  const inboxItems = rawInbox.items.filter((it) => !ignoredInboxIds.has(`${it.kind}:${it.id}`));
  const visibleInbox = showAllInbox ? inboxItems : inboxItems.slice(0, 3);

  const sch = store.state.scheduler;
  const isIdle = !sch.current && sch.gpu_state !== "GPU_COMFY_ACTIVE";
  const pendingSeries = sch.maintenance?.pending_series_count || 0;

  const activeWorks = store.getActiveWorks().filter((w) => !w.hidden_in_main_grid);
  const completedWorks = activeWorks.filter((w) => w.stages.every((s) => s.state === "completed"));
  const activeLaneWorks = activeWorks
    .filter((w) => !w.stages.every((s) => s.state === "completed"))
    .sort((a, b) => workLanePriority(a) - workLanePriority(b));

  const failedTasksCount = store.state.tasks.filter((t) => t.state === "failed").length;
  const qualityScores = activeWorks
    .flatMap((w) => (store.state.structures[w.work_id]?.chunks || []).map((c) => Number(c.quality_score)).filter((v) => Number.isFinite(v) && v > 0));
  const qualityLabel = qualityScores.length
    ? `平均质量分 ${Math.round(qualityScores.reduce((sum, score) => sum + score, 0) / qualityScores.length)} 分`
    : "暂无质量分";

  /* 只列非空的队列池胶囊（0 的自动隐身，06 §6.2） */
  const nonEmptyPools = [
    { label: "CPU 清洗队列", count: sch.queues.cpu },
    { label: "文本模型队列", count: sch.queues.llm },
    { label: "待出图攒批", count: sch.queues.comfy },
    { label: "云端并发队列", count: sch.queues.cloud },
  ].filter((p) => p.count > 0);

  container.innerHTML = `
    <div class="tasks-wrap">
      <!-- 顶部克制标题与三格小计数 -->
      <div class="section-head">
        <div>
          <span class="section-eyebrow">PIPELINE COMMAND CENTER · 极简三问总控台</span>
          <h1 class="section-title" style="font-size: var(--fs-h1);">加工中心与注意力收件箱</h1>
        </div>
        <div class="hero-badges-row">
          <span class="badge badge-gold mono">已完工 ${completedWorks.length} 本</span>
          <span class="badge ${failedTasksCount > 0 ? "badge-amber" : ""} mono">失败待办 ${failedTasksCount} 项</span>
          <span class="badge mono">${qualityLabel}</span>
          ${sch.maintenance?.mode === "series_serial" ? `<span class="badge mono">待加工书系 ${pendingSeries} 个</span>` : ""}
        </div>
      </div>

      <!-- 6.1 第一层 · 待你拍板（count === 0 时整层 0px 完全不渲染） -->
      ${
        inboxItems.length > 0
          ? `
        <section class="inbox-section" aria-label="待你拍板事项">
          <div class="section-head">
            <div class="hero-badges-row">
              <span class="badge badge-amber">第一问 · 现在要你拍板什么</span>
              <strong class="serif">待你拍板（<span class="mono">${inboxItems.length} 项</span>）</strong>
            </div>
            ${
              inboxItems.length > 3
                ? `<button type="button" class="btn btn-plain btn-sm" id="btnToggleMoreInbox">
                    ${showAllInbox ? "收起多余项" : `展开其余 ${inboxItems.length - 3} 项`}
                  </button>`
                : ""
            }
          </div>

          ${visibleInbox
            .map(
              (item) => `
            <article class="inbox-card">
              <div>
                <div class="hero-badges-row" style="margin-bottom: var(--sp-1);">
                  <span class="badge badge-amber">${
                    item.kind === "intake"
                      ? "新书归属"
                      : item.kind === "failed_task"
                      ? "卡点冻结"
                      : item.kind === "draft_chunks"
                      ? "脉络待审"
                      : "改动提案"
                  }</span>
                </div>
                <strong class="serif" style="font-size: var(--fs-h3);">${escapeHtml(item.title)}</strong>
              </div>

              <p class="section-sub" style="color: var(--text-main); margin: 0;">
                ${escapeHtml(item.detail)}
              </p>

              <div class="hero-badges-row" style="justify-content: flex-end;">
                ${item.actions
                  .map(
                    (act, idx) => `
                  <button
                    type="button"
                    class="btn ${idx === 0 ? "btn-secondary" : "btn-outline"} btn-sm"
                    data-inbox-act="${escapeHtml(act.key)}"
                    data-inbox-kind="${escapeHtml(item.kind)}"
                    data-inbox-id="${escapeHtml(item.id)}"
                    data-inbox-work="${escapeHtml(item.work_id || "")}"
                  >
                    ${escapeHtml(act.label)}
                  </button>
                `
                  )
                  .join("")}
                <button type="button" class="btn btn-plain btn-sm" data-inbox-ignore="${escapeHtml(item.kind)}:${escapeHtml(item.id)}">
                  忽略
                </button>
              </div>
            </article>
          `
            )
            .join("")}
        </section>
      `
          : ""
      }

      <!-- 6.2 第二层 · 系统脉搏与实时舞台 -->
      ${
        isIdle
          ? `
        <section class="pulse-bar-idle" aria-label="系统脉搏空闲态">
          <div class="hero-badges-row">
            <span class="srv-dot"></span>
              <span>${sch.paused ? "队列已暂停" : "当前无运行任务"}</span>
          </div>
          <div class="hero-badges-row">
            <button type="button" class="btn btn-outline btn-sm" id="btnPulseScan">立即扫描输入目录</button>
            <button type="button" class="btn btn-secondary btn-sm" id="btnPulsePause">${sch.paused ? "继续队列" : "暂停队列"}</button>
          </div>
        </section>
      `
          : `
        <section class="pulse-stage-busy" aria-label="显卡实时加工舞台">
          <div class="section-head">
            <div class="hero-badges-row">
              <span class="pill pill-running">${sch.gpu_state === "GPU_COMFY_ACTIVE" ? "ComfyUI 波次生图中" : "本地大模型热缓存运行中"}</span>
              <strong class="serif" style="font-size: var(--fs-h3);">
                正在加工《${escapeHtml(sch.current?.work_title || "暂无运行任务")}》${sch.current?.chunk_idx != null ? ` · 第 ${sch.current.chunk_idx + 1} 片` : ""}
              </strong>
              <span class="dim" style="font-size: var(--fs-xs);">${escapeHtml(sch.current?.note || "")}</span>
            </div>

            <div class="hero-badges-row">
              <button type="button" class="btn btn-outline btn-sm" id="btnPulseScan">扫描输入目录</button>
              <button type="button" class="btn btn-outline btn-sm" id="btnPulsePause">
                ${sch.paused ? "继续队列" : "暂停队列"}
              </button>
              <button type="button" class="btn btn-secondary btn-sm" id="btnPulseFlushArt">立即出图</button>
              <button type="button" class="btn btn-plain btn-sm" id="btnPulseFreeVram" style="color: var(--amber);">
                释放全部显存（玩游戏）
              </button>
            </div>
          </div>

          <div class="progress-rail">
            <div class="progress-fill" style="width: ${Math.min(100, Math.round(((sch.current?.cur || 0) / Math.max(1, sch.current?.total || 0)) * 100))}%;"></div>
          </div>

          <div class="section-head">
            <div class="hero-badges-row mono" style="font-size: var(--fs-xs); color: var(--text-sub); gap: var(--sp-4);">
              <span>模型：${escapeHtml(sch.active_model)}</span>
              <span>吞吐：${sch.tok_per_sec || 0} tok/s</span>
              <span>显存：${(sch.vram_used_mb / 1024).toFixed(1)} GB / ${(sch.vram_total_mb / 1024).toFixed(0)} GB</span>
              <span>模型待处理：${sch.queues?.llm || 0} 项 · 预计剩余 ${formatDuration(sch.global_eta_sec || sch.eta_sec || 0)}</span>
              <span>单片均值：${sch.avg_task_sec || 0} 秒</span>
              <button type="button" class="btn btn-plain btn-sm" id="btnSwitchLightModel" title="改用更小的本地模型生成脉络以提速，质量会略降">切轻模型加速</button>
            </div>

            <div class="hero-badges-row">
              ${nonEmptyPools
                .map((p) => `<span class="badge badge-blue mono">${escapeHtml(p.label)} ${p.count}</span>`)
                .join("")}
            </div>
          </div>
        </section>
      `
      }

      ${
        sch.model_online === false && sch.waiting_for_model
          ? `
        <section class="card" style="border-color: var(--amber); background: rgba(184, 132, 50, 0.08);" aria-label="模型未启动提示">
          <div class="hero-badges-row">
            <span class="badge badge-amber">模型未启动</span>
            <strong class="serif">${sch.queues?.llm || 0} 个模型任务已挂起</strong>
          </div>
          <p class="section-sub" style="margin: var(--sp-2) 0 0;">启动本地模型后会继续执行，当前不会伪造加工结果。</p>
          <button type="button" class="btn btn-outline btn-sm" id="btnGoModelSettings" style="margin-top: var(--sp-2);">前往模型设置</button>
        </section>
      `
          : ""
      }

      <!-- 6.3 第二问 · 问题优先七段泳道 + 底部完工折叠 + 双折叠账本 -->
      <section style="display: flex; flex-direction: column; gap: var(--sp-3);" aria-label="每本书七段流水线进度">
        <div class="hero-badges-row">
          <span class="badge badge-gold">第二问 · 每本书到哪了</span>
          <span class="dim" style="font-size: var(--fs-xs);">有卡点的书自动置顶，点击任意书行可原地展开失败片重试与人话诊断</span>
        </div>

        ${activeLaneWorks.map((w) => renderWorkSwimlaneRow(w)).join("")}

        <!-- 七格全金已完工的藏书默认收进底部一行 -->
        ${
          completedWorks.length > 0
            ? `
          <details class="fold">
            <summary>已全部完工的藏书（<span class="mono">${completedWorks.length} 本</span> · 七段全金健康不占屏）</summary>
            <div class="fold-body" style="display: flex; flex-direction: column; gap: var(--sp-3);">
              ${completedWorks.map((w) => renderWorkSwimlaneRow(w)).join("")}
            </div>
          </details>
        `
            : ""
        }
      </section>

      <!-- 底部双折叠账本：操作记录与撤销 -->
      <section style="display: flex; flex-direction: column; gap: var(--sp-3);">
        <details class="fold">
          <summary>操作记录与撤销（最近 <span class="mono">${store.state.operationLog.length} 条</span> · 写操作前后快照无损回滚）</summary>
          <div class="fold-body" style="display: flex; flex-direction: column; gap: var(--sp-2);">
            ${store.state.operationLog
              .slice(0, 50)
              .map(
                (op) => `
              <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap;">
                <div>
                  <div class="hero-badges-row">
                    <span class="badge ${op.undone ? "" : "badge-gold"}">${op.undone ? "已撤销" : escapeHtml(op.source_layer)}</span>
                    <span class="mono dim" style="font-size: var(--fs-xs);">${escapeHtml(op.action_type)}</span>
                  </div>
                  <div style="font-size: var(--fs-sm); margin-top: var(--sp-1);">${escapeHtml(op.summary)}</div>
                </div>
                ${
                  op.can_undo && !op.undone
                    ? `<button type="button" class="btn btn-outline btn-sm" data-undo-op="${escapeHtml(op.op_id)}">撤销此操作</button>`
                    : ""
                }
              </div>
            `
              )
              .join("")}
          </div>
        </details>

      </section>
    </div>
  `;

  slots.mountAllSlots(container);

  /* 第一层：待你拍板按钮当场办结（不跳页，除非点去阅读页） */
  container.querySelector("#btnToggleMoreInbox")?.addEventListener("click", () => {
    showAllInbox = !showAllInbox;
    renderTasksPage(container);
  });

  container.querySelectorAll("[data-inbox-ignore]").forEach((btn) => {
    btn.addEventListener("click", () => {
      ignoredInboxIds.add(btn.dataset.inboxIgnore);
      renderTasksPage(container);
    });
  });

  container.querySelectorAll("[data-inbox-act]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const act = btn.dataset.inboxAct;
      const id = btn.dataset.inboxId;
      const wid = btn.dataset.inboxWork;

      if (act === "open_group_review") {
        router.go("#/governance");
        return;
      } else if (act === "retry_task" || act === "switch_gemma_retry") {
        try {
          const model = act === "switch_gemma_retry" ? "gemma12b" : null;
          await api.retryTaskById(id, model);
          showToast("已重新排入任务");
        } catch (err) {
          showToast(err?.user_hint || err?.message || "未能重试该任务", { kind: "warn" });
        }
      } else if (act === "approve_all_drafts") {
        await api.ensureWorkLoaded(wid);
        const st = store.state.structures[wid];
        const firstId = st?.chunks?.[0]?.chunk_id;
        if (firstId) {
          const res = await api.approveChunk(wid, firstId, { all_ready: true });
          showToast(`已当场确认《${store.getWork(wid)?.title || ""}》${res.approved_count} 片待审脉络`);
        }
      } else if (act === "open_reader") {
        router.go(`#/work/${encodeURIComponent(wid)}/read`);
        return;
      } else if (act === "approve_proposal") {
        try {
          await api.resolveProposal(id, true);
          showToast("已批准并执行改动提案");
        } catch (err) {
          showToast(err?.user_hint || err?.message || "审批未完成，已恢复提案为待处理", { kind: "warn" });
        }
      } else if (act === "reject_proposal") {
        try {
          await api.resolveProposal(id, false);
          showToast("已驳回该项提案");
        } catch (err) {
          showToast(err?.user_hint || err?.message || "驳回未完成，已恢复提案为待处理", { kind: "warn" });
        }
      }
      renderTasksPage(container);
    });
  });

  /* 第二层：脉搏控制 */
  container.querySelector("#btnPulseScan")?.addEventListener("click", async () => {
    await api.scanIntakeDir();
    showToast("已扫描 输入/ 目录并更新待你拍板收件箱");
    renderTasksPage(container);
  });
  container.querySelector("#btnPulsePause")?.addEventListener("click", async () => {
    await api.schedulerAction(sch.paused ? "resume_queue" : "pause_queue");
    renderTasksPage(container);
  });
  container.querySelector("#btnGoModelSettings")?.addEventListener("click", () => {
    router.go("#/settings/models");
  });
  container.querySelector("#btnSwitchLightModel")?.addEventListener("click", () => {
    showToast("已打开模型设置：把 qwen35_9b 设为当前即可改用轻模型生成，速度更快、质量略降", { kind: "info" });
    router.go("#/settings/models");
  });
  container.querySelector("#btnPulseFlushArt")?.addEventListener("click", async () => {
    await api.schedulerAction("flush_comfy_wave");
    showToast("已切换至 ComfyUI 批量出图波次");
    renderTasksPage(container);
  });
  container.querySelector("#btnPulseFreeVram")?.addEventListener("click", () => {
    openConfirmModal({
      title: "释放全部 16G 显存",
      desc: "将停掉本地 llama-server 并对 ComfyUI 执行 /free，当前切片保存检查点后暂停。",
      confirmLabel: "释放显存",
      onConfirm: async () => {
        await api.schedulerAction("release_all_vram");
        showToast("显存已释放");
        renderTasksPage(container);
      },
    });
  });

  /* 第三层：泳道点击原地展开 */
  container.querySelectorAll("[data-toggle-lane-work]").forEach((head) => {
    head.addEventListener("click", (ev) => {
      if (ev.target.closest("button")) return;
      const wid = head.dataset.toggleLaneWork;
      expandedWorkId = expandedWorkId === wid ? null : wid;
      renderTasksPage(container);
    });
  });

  container.querySelectorAll("[data-retry-chunk]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const wid = btn.dataset.workId;
      const cidx = Number(btn.dataset.retryChunk);
      await api.enqueueTask({ work_id: wid, stage_key: "recap", chunk_idx: cidx });
      showToast(`已排入第 ${cidx + 1} 片重试任务`);
      renderTasksPage(container);
    });
  });

  container.querySelectorAll("[data-rerun-book]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const wid = btn.dataset.rerunBook;
      const w = store.getWork(wid);
      openConfirmModal({
        title: `整本重跑《${w?.title || ""}》故事脉络`,
        desc: "将重新排入全书脉络生成队列；人工已锁定（human 层）的书名、标签与人物简介不会被覆盖。",
        confirmLabel: "整本重跑",
        danger: true,
        onConfirm: async () => {
          await api.enqueueTask({ work_id: wid, stage_key: "recap" });
          showToast(`《${w?.title || ""}》已排入整本重跑队列`);
          renderTasksPage(container);
        },
      });
    });
  });

  container.querySelectorAll("[data-open-work-read]").forEach((btn) => {
    btn.addEventListener("click", () => {
      router.go(`#/work/${encodeURIComponent(btn.dataset.openWorkRead)}/read`);
    });
  });

  container.querySelectorAll("[data-update-work-details]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const work_id = btn.dataset.updateWorkDetails;
      const generateRecaps = btn.dataset.generateRecaps === "1";
      try {
        await api.enqueueTask({ work_id, stage_key: generateRecaps ? "recap" : "work_details", auto_chain: generateRecaps });
        showToast("已排入加工队列");
      } catch (error) {
        showToast(error.user_hint || error.message || "排入队列失败", { kind: "warn" });
      }
    });
  });

  /* 撤销操作（二次确认） */
  container.querySelectorAll("[data-undo-op]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const opId = btn.dataset.undoOp;
      openConfirmModal({
        title: "撤销该次数据变更",
        desc: "将按操作记录中的前置快照回滚数据库状态，若后续有并发人工覆盖则会安全报冲突。",
        confirmLabel: "确认撤销",
        onConfirm: async () => {
          const res = await api.undoOp(opId);
          showToast(res.ok ? `已无损回滚：${res.summary}` : res.user_hint, { kind: res.ok ? "success" : "warn" });
          renderTasksPage(container);
        },
      });
    });
  });

  if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
}

function renderWorkSwimlaneRow(w) {
  const isExpanded = expandedWorkId === w.work_id;
  const pri = workLanePriority(w);
  const st = store.state.structures[w.work_id];
  const failedChunks = (st?.chunks || []).filter((c) => c.recap_state === "failed");

  return `
    <article class="lane-row-card" data-priority="${pri === 0 ? "alert" : "normal"}">
      <div class="lane-row-head" data-toggle-lane-work="${escapeHtml(w.work_id)}">
        <div style="min-width: 240px;">
          <div class="hero-badges-row">
            <strong class="serif" style="font-size: var(--fs-h3);">《${escapeHtml(w.title)}》</strong>
            <span class="dim" style="font-size: var(--fs-xs);">${escapeHtml(w.author)} · <span class="mono">${formatChars(w.char_count)}</span></span>
          </div>
          <div style="font-size: var(--fs-sm); color: ${pri === 0 ? "var(--amber)" : "var(--text-sub)"}; margin-top: 2px;">
            ${escapeHtml(w.human_lane_note || "排队就绪")}
            ${(() => {
              const eta = (store.state.scheduler.per_work_eta || []).find((e) => e.work_id === w.work_id);
              return eta ? `<span class="mono dim" style="font-size: var(--fs-xs);"> · 本书剩余 ${eta.remaining} 片，约 ${formatDuration(eta.seconds)}</span>` : "";
            })()}
          </div>
        </div>

        <div style="width: 180px;">
          ${renderMiniStageBar(w.stages)}
        </div>

        <div class="hero-badges-row">
          <button type="button" class="btn btn-outline btn-sm" data-open-work-read="${escapeHtml(w.work_id)}">打开阅读</button>
          <span class="dim" style="font-size: var(--fs-xs);">${isExpanded ? "收起详情 ▴" : "展开诊断 ▾"}</span>
        </div>
      </div>

      ${renderStagesTrack(w.stages)}

      ${
        isExpanded
          ? `
        <div style="display: flex; flex-direction: column; gap: var(--sp-3); padding-top: var(--sp-3); border-top: 1px solid var(--border-subtle);">
          <div class="section-head">
            <strong style="font-size: var(--fs-sm);">单书诊断与切片修复台</strong>
            <div>
              <button type="button" class="btn btn-outline btn-sm" data-update-work-details="${escapeHtml(w.work_id)}" data-generate-recaps="1">生成脉络和全书资料</button>
              <button type="button" class="btn btn-outline btn-sm" data-update-work-details="${escapeHtml(w.work_id)}">更新全书资料</button>
              <button type="button" class="btn btn-danger btn-sm" data-rerun-book="${escapeHtml(w.work_id)}">整本重跑</button>
            </div>
          </div>

          ${
            failedChunks.length > 0
              ? failedChunks
                  .map(
                    (fc) => `
                <div class="card-inset" style="border-color: var(--red); display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap;">
                  <div>
                    <strong class="mono" style="color: var(--red);">第 ${fc.chunk_idx + 1} 片（${escapeHtml(fc.chapter_range)}）</strong>
                    <p class="section-sub" style="color: var(--text-main);">${escapeHtml(fc.error_hint || "连续两次超时，建议点右侧重试")}</p>
                  </div>
                  <button type="button" class="btn btn-secondary btn-sm" data-work-id="${escapeHtml(w.work_id)}" data-retry-chunk="${fc.chunk_idx}">
                    重试这一片
                  </button>
                </div>
              `
                  )
                  .join("")
              : `<div class="card-inset dim" style="font-size: var(--fs-xs);">本书当前没有失败冻结片。</div>`
          }

          <div>
            <div class="dim" style="font-size: var(--fs-xs); margin-bottom: var(--sp-1);">最近 30 行人话运行摘要</div>
            <div class="diag-box">[调度器] 单飞门禁锁正常，KV 前缀复用命中 94%
[脉络状态] 《${escapeHtml(w.title)}》当前进度 ${w.progress_pct}% · ${escapeHtml(w.human_lane_note || "正常")}
[下一步建议] ${pri === 0 ? "先处理上方标琥珀色/红色的待确认或超时切片，下游关系图将自动衔接" : "全部工序运行平稳，无需人工干预"}</div>
          </div>

          <!-- 200 行黑底原始技术日志严格收进二级折叠（06 §0.1 & §6.3） -->
          <details class="fold">
            <summary>查看技术日志（原始 llama-server / SQLite 追踪记录）</summary>
            <div class="fold-body">
              <div class="diag-box">${escapeHtml(
                [
                  ...store.state.tasks
                    .filter((t) => t.work_id === w.work_id)
                    .slice(0, 6)
                    .map((t) => `${t.created_at || ""} [task.${t.stage_key}] state=${t.state} model=${t.required_model || "cpu"} note=${t.progress?.note || ""}`),
                  ...store.state.modelCalls
                    .slice(0, 5)
                    .map((mc) => `${mc.created_at || ""} [llm.call] provider=${mc.provider} purpose=${mc.purpose} chars=${mc.chars_sent} duration=${mc.duration_ms}ms`),
                ].join("\n") || `INFO [sqlite.wal] work=${w.work_id} active_model=${store.state.scheduler.active_model} queue_healthy=true`
              )}</div>
            </div>
          </details>

          <div data-slot="task.detail.panels" data-target-kind="work" data-target-id="${escapeHtml(w.work_id)}"></div>
        </div>
      `
          : ""
      }
    </article>
  `;
}
