/* ==========================================================================
   ui.js —— 全站共用 UI 工具（P0-3，2026-12-05）
   --------------------------------------------------------------------------
   统一三页不同的 toast 实现、加载/错误/空三态骨架。
   视觉样式第二批再收敛到 tokens.css；本版保持各页现有外观不变。
   ========================================================================== */

(function () {
  "use strict";

  /* ------------------------------------------------------------------
     1. escapeHtml
  ------------------------------------------------------------------ */
  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  /* ------------------------------------------------------------------
     2. toast(msg, kind, actionLabel, onAction)
        kind: "success" | "error" | "amber" | "info"（默认 info）
        统一插入 #toastStack 或 #toastContainer，哪个存在用哪个。
  ------------------------------------------------------------------ */
  var toastTimer = {};
  var toastSeq = 0;

  var KIND_COLOR = {
    success: "#4ead8b",
    error:   "#f87171",
    amber:   "#fbbf24",
    info:    "#5E9EFF"
  };

  function toast(msg, kind, actionLabel, onAction) {
    var container = document.getElementById("toastStack") ||
                    document.getElementById("toastContainer");
    if (!container) return;

    kind = kind || "info";
    var color = KIND_COLOR[kind] || KIND_COLOR.info;
    var id = "toast-" + (++toastSeq);

    var div = document.createElement("div");
    div.id = id;
    div.style.cssText = [
      "display:flex;align-items:center;gap:10px;",
      "padding:10px 14px;border-radius:10px;",
      "background:#0c101b;border:1px solid rgba(255,255,255,0.12);",
      "font-size:12px;color:rgba(255,255,255,0.90);",
      "box-shadow:0 8px 28px rgba(0,0,0,0.6);",
      "max-width:360px;pointer-events:auto;",
      "animation:fadeInUp 0.18s ease;"
    ].join("");

    var dot = document.createElement("span");
    dot.style.cssText = "width:6px;height:6px;border-radius:50%;flex-shrink:0;background:" + color;

    var text = document.createElement("span");
    text.style.cssText = "flex:1;line-height:1.4;";
    text.textContent = msg;

    div.appendChild(dot);
    div.appendChild(text);

    if (actionLabel && onAction) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = actionLabel;
      btn.style.cssText = [
        "flex-shrink:0;padding:3px 9px;border-radius:6px;font-size:11px;font-weight:600;",
        "background:rgba(255,255,255,0.10);border:1px solid rgba(255,255,255,0.18);",
        "color:rgba(255,255,255,0.90);cursor:pointer;"
      ].join("");
      btn.addEventListener("click", function () {
        onAction();
        dismiss(id);
      });
      div.appendChild(btn);
    }

    container.appendChild(div);

    var t = setTimeout(function () { dismiss(id); }, 3800);
    toastTimer[id] = t;
  }

  function dismiss(id) {
    clearTimeout(toastTimer[id]);
    delete toastTimer[id];
    var el = document.getElementById(id);
    if (el) el.parentNode && el.parentNode.removeChild(el);
  }

  /* ------------------------------------------------------------------
     3. setBlockState(container, state, payload)
        state: "loading" | "error" | "empty" | "ready"
        payload for error: { title, detail, user_hint, retryable, onRetry }
        payload for ready: 任意（调用方自己渲染内容，此函数只管清骨架）
  ------------------------------------------------------------------ */
  function setBlockState(container, state, payload) {
    if (typeof container === "string") {
      container = document.getElementById(container);
    }
    if (!container) return;

    // 移除现有骨架/错误条
    var old = container.querySelector("[data-block-state]");
    if (old) old.parentNode.removeChild(old);

    if (state === "ready") return; // 调用方自己渲染
    if (state === "loading") {
      container.insertAdjacentHTML("afterbegin", skeletonHtml());
      return;
    }
    if (state === "empty") {
      container.insertAdjacentHTML("afterbegin", emptyHtml(payload));
      return;
    }
    if (state === "error") {
      container.insertAdjacentHTML("afterbegin", errorHtml(payload || {}));
    }
  }

  function skeletonHtml() {
    return [
      '<div data-block-state="loading" style="',
      "padding:24px 0;display:flex;flex-direction:column;gap:10px;",
      '">',
      skel(100, 18), skel(80, 14), skel(60, 14),
      "</div>"
    ].join("");
  }

  function skel(w, h) {
    return '<div style="width:' + w + "%;height:" + h + "px;border-radius:6px;" +
      "background:rgba(255,255,255,0.07);animation:shimmer 1.4s linear infinite;\"></div>";
  }

  function emptyHtml(payload) {
    var msg = (payload && payload.message) || "暂无数据";
    return [
      '<div data-block-state="empty" style="',
      "padding:32px 0;text-align:center;color:rgba(255,255,255,0.38);font-size:13px;",
      '">',
      escapeHtml(msg),
      "</div>"
    ].join("");
  }

  function errorHtml(p) {
    var title = p.title || "加载失败";
    var hint  = p.user_hint || p.detail || "";
    var retry = p.retryable !== false;
    var id    = "err-retry-" + (++toastSeq);

    var html = [
      '<div data-block-state="error" style="',
      "padding:14px 16px;border-radius:10px;",
      "background:rgba(248,113,113,0.08);border:1px solid rgba(248,113,113,0.25);",
      "font-size:12px;color:rgba(255,255,255,0.80);display:flex;gap:10px;align-items:flex-start;",
      '">',
      '<span style="color:#f87171;font-size:16px;line-height:1;flex-shrink:0;">⚠</span>',
      '<div style="flex:1;min-width:0;">',
      '<div style="font-weight:600;color:#f87171;">', escapeHtml(title), "</div>"
    ].join("");

    if (hint) {
      html += '<div style="margin-top:3px;color:rgba(255,255,255,0.55);">' + escapeHtml(hint) + "</div>";
    }
    if (retry && p.onRetry) {
      html += '<button id="' + id + '" type="button" style="' +
        "margin-top:8px;padding:4px 12px;border-radius:6px;font-size:11px;" +
        "background:rgba(248,113,113,0.15);border:1px solid rgba(248,113,113,0.40);" +
        'color:#f87171;cursor:pointer;">重试</button>';
    }
    html += "</div></div>";

    // 绑定重试按钮（延迟，因为 insertAdjacentHTML 后 DOM 才可用）
    if (retry && p.onRetry) {
      setTimeout(function () {
        var btn = document.getElementById(id);
        if (btn) btn.addEventListener("click", p.onRetry);
      }, 0);
    }
    return html;
  }

  /* 全局加一条 shimmer keyframes（只插一次） */
  if (!document.getElementById("_ui_shimmer_style")) {
    var style = document.createElement("style");
    style.id = "_ui_shimmer_style";
    style.textContent = [
      "@keyframes shimmer{0%{opacity:.45}50%{opacity:.18}100%{opacity:.45}}",
      "@keyframes fadeInUp{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}"
    ].join("");
    document.head.appendChild(style);
  }

  window.UI = {
    escapeHtml: escapeHtml,
    confirmTaskCancellation: function (running) {
      return window.confirm(running ? "取消正在加工的任务？已完成的内容会保留，当前步骤可能需要重跑。" : "取消这条排队任务？");
    },
    toast: toast,
    setBlockState: setBlockState
  };
})();
