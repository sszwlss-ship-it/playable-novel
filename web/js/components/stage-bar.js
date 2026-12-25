/* ==========================================================================
   stage-bar.js —— 七状态唯一映射与微缩阶段条唯一实现（05 §2.6 & §三）
   ========================================================================== */

import { ZH_CN, escapeHtml } from "../i18n/zh-CN.js";

export const STATE_META = {
  completed: { icon: "check", label: "完成", pill: "pill-completed" },
  running: { icon: "loader", label: "进行中", pill: "pill-running" },
  queued: { icon: "clock", label: "排队中", pill: "pill-queued" },
  pending: { icon: "circle", label: "未开始", pill: "pill-pending" },
  failed: { icon: "x", label: "失败", pill: "pill-failed" },
  partial_failed: { icon: "alert-triangle", label: "部分失败", pill: "pill-partial_failed" },
  stale: { icon: "slash", label: "待重建", pill: "pill-stale" },
};

/* 全站唯一的 renderMiniStageBar(stages) 实现（05 §三）：
   7 个 3px 高等宽小格，间隙 2px；不足 7 项补 pending；空数组整条不渲染；
   非 completed 阶段数 > 0 时右侧挂琥珀圆角标 */
export function renderMiniStageBar(stages) {
  if (!Array.isArray(stages) || stages.length === 0) {
    return "";
  }
  const normalized = [];
  for (let i = 0; i < 7; i++) {
    const item = stages[i];
    const st = item && STATE_META[item.state] ? item.state : "pending";
    const label = ZH_CN.stages[i]?.label || `阶段 ${i + 1}`;
    normalized.push({ state: st, label });
  }
  const incomplete = normalized.filter((s) => s.state !== "completed").length;

  return `
    <div class="mini-stage-wrap" title="${normalized
      .map((s) => `${s.label}：${STATE_META[s.state].label}`)
      .join(" / ")}">
      <div class="mini-stage-bar">
        ${normalized
          .map((s) => `<span class="mini-stage-cell" data-state="${escapeHtml(s.state)}"></span>`)
          .join("")}
      </div>
      ${incomplete > 0 ? `<span class="mini-stage-badge" title="${incomplete} 个阶段未完工">${incomplete}</span>` : ""}
    </div>
  `;
}

export function renderStagesTrack(stages) {
  const normalized = ZH_CN.stages.map((meta, idx) => {
    const found = (stages || []).find((s) => s.key === meta.key) || (stages || [])[idx];
    const state = found && STATE_META[found.state] ? found.state : "pending";
    return { key: meta.key, label: meta.label, state, stateMeta: STATE_META[state] };
  });

  return `
    <div class="stages-track">
      ${normalized
        .map(
          (s) => `
        <div class="stage-cell" data-state="${escapeHtml(s.state)}" title="${escapeHtml(s.label)}：${escapeHtml(s.stateMeta.label)}">
          <div class="hero-badges-row" style="gap: var(--sp-1);">
            <i data-lucide="${s.stateMeta.icon}" class="ico-12"></i>
            <span>${escapeHtml(s.label)}</span>
          </div>
          <span style="font-size: var(--fs-micro); opacity: 0.85;">${escapeHtml(s.stateMeta.label)}</span>
        </div>
      `
        )
        .join("")}
    </div>
  `;
}
