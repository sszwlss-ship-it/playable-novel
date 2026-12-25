/* ==========================================================================
   toast.js —— 全局右下角通知栈（05 §三 & 06 §0.1 注意力预算）
   --------------------------------------------------------------------------
   规则：
   1. 同时最多 3 条，4.2 秒自动消失，同错误码自动聚合计数
   2. 阅读页（#/work/.../read）严格屏蔽一切后台事件 Toast，只响应用户刚点的操作
   3. 文案零感叹号
   ========================================================================== */

import { router } from "../core/router.js";
import { escapeHtml } from "../i18n/zh-CN.js";

const activeToasts = [];

export function showToast(message, { kind = "success", code = null, isBackground = false } = {}) {
  if (isBackground && router.isQuietReader()) {
    return;
  }

  const stack = document.getElementById("toastStack");
  if (!stack) return;

  const cleanMsg = String(message || "").replace(/[!\uff01]+/g, "");

  if (code) {
    const existing = activeToasts.find((t) => t.code === code);
    if (existing) {
      existing.count += 1;
      const textEl = existing.el.querySelector(".toast-msg");
      if (textEl) textEl.textContent = `${cleanMsg}（×${existing.count}）`;
      return;
    }
  }

  while (activeToasts.length >= 3) {
    const oldest = activeToasts.shift();
    if (oldest?.el?.parentNode) oldest.el.parentNode.removeChild(oldest.el);
  }

  const el = document.createElement("div");
  el.className = "toast";
  el.dataset.kind = kind;
  el.innerHTML = `<div class="toast-msg">${escapeHtml(cleanMsg)}</div>`;
  stack.appendChild(el);

  const item = { el, code, count: 1 };
  activeToasts.push(item);

  requestAnimationFrame(() => {
    el.dataset.show = "true";
  });

  setTimeout(() => {
    el.dataset.show = "false";
    setTimeout(() => {
      const idx = activeToasts.indexOf(item);
      if (idx >= 0) activeToasts.splice(idx, 1);
      if (el.parentNode) el.parentNode.removeChild(el);
    }, 260);
  }, 4200);
}
