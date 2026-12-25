/* ==========================================================================
   slot-registry.js —— 页面命名插槽与六类声明式渲染引擎（07_扩展机制.md §三 / AC-10）
   --------------------------------------------------------------------------
   内置 10 个页面插槽，6 类渲染器：
   badge_list / markdown / key_value_cards / media_gallery / timeline / custom_esm
   收到 extension.updated 事件时局部刷新对应插槽，无需改页面源码、无需刷新整页。
   ========================================================================== */

import { store } from "./store.js";
import { bus } from "./events.js";
import { escapeHtml } from "../i18n/zh-CN.js";

const ORIGIN_LABELS = {
  fact: { cls: "badge-gold", text: "原句实证" },
  inferred: { cls: "badge-amber", text: "推演" },
  authored: { cls: "badge-blue", text: "助手编写" },
};

function formatInlineQuotes(rawText) {
  const safe = escapeHtml(rawText);
  return safe
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(
      /\[(q_[0-9a-f]{16})\]/gi,
      '<button type="button" class="quote-anchor" data-quote-jump="$1" title="点击定位至原句">$1</button>'
    );
}

function renderOriginBadge(originType, sourceLayer) {
  if (sourceLayer === "human") {
    return '<span class="badge badge-gold">人工锁定</span>';
  }
  const meta = ORIGIN_LABELS[originType] || ORIGIN_LABELS.authored;
  return `<span class="badge ${meta.cls}">${meta.text}</span>`;
}

const RENDERERS = {
  badge_list(def, val) {
    const list = Array.isArray(val.payload) ? val.payload : (val.payload?.items || val.payload?.tags || []);
    if (!list.length) return "";
    return `<div class="hero-badges-row">${list
      .map((item) => `<span class="badge badge-gold">${escapeHtml(item)}</span>`)
      .join("")}</div>`;
  },

  markdown(def, val) {
    const title = val.payload?.title || def.display_name;
    const body = val.payload?.markdown || val.payload?.text || "";
    if (!body) return "";
    return `
      <article class="ext-widget-card" data-ext-key="${escapeHtml(def.ext_key)}" data-value-id="${escapeHtml(val.value_id)}">
        <div class="section-head">
          <div class="hero-badges-row">
            <strong class="serif">${escapeHtml(title)}</strong>
            ${renderOriginBadge(val.origin_type, val.source_layer)}
          </div>
          <div class="hero-badges-row">
            <button type="button" class="btn btn-plain btn-sm" data-ext-edit="${escapeHtml(val.value_id)}">编辑</button>
            <button type="button" class="btn btn-plain btn-sm" data-ext-rewrite="${escapeHtml(val.value_id)}">让写作助手重写</button>
          </div>
        </div>
        <div class="section-sub" style="line-height: var(--lh-body); color: var(--text-prose);">
          ${formatInlineQuotes(body)}
        </div>
      </article>
    `;
  },

  key_value_cards(def, val) {
    const obj = val.payload && typeof val.payload === "object" ? val.payload : {};
    const entries = Object.entries(obj);
    if (!entries.length) return "";
    return `
      <article class="ext-widget-card" data-ext-key="${escapeHtml(def.ext_key)}" data-value-id="${escapeHtml(val.value_id)}">
        <div class="section-head">
          <div class="hero-badges-row">
            <strong class="serif">${escapeHtml(def.display_name)}</strong>
            ${renderOriginBadge(val.origin_type, val.source_layer)}
          </div>
          <button type="button" class="btn btn-plain btn-sm" data-ext-edit="${escapeHtml(val.value_id)}">编辑</button>
        </div>
        <div class="ext-kv-grid">
          ${entries
            .map(
              ([k, v]) => `
            <div class="ext-kv-cell">
              <div class="dim" style="margin-bottom: var(--sp-1);">${escapeHtml(k)}</div>
              <div style="color: var(--text-main); line-height: var(--lh-sm);">${formatInlineQuotes(
                Array.isArray(v) ? v.join(" · ") : String(v)
              )}</div>
            </div>
          `
            )
            .join("")}
        </div>
      </article>
    `;
  },

  media_gallery(def, val) {
    const tracks = val.payload?.tracks || val.payload?.items || [];
    const note = val.payload?.note || "";
    return `
      <article class="ext-widget-card" data-ext-key="${escapeHtml(def.ext_key)}">
        <div class="hero-badges-row">
          <i data-lucide="music" class="ico-16"></i>
          <strong class="serif">${escapeHtml(def.display_name)}</strong>
          ${renderOriginBadge(val.origin_type, val.source_layer)}
        </div>
        ${note ? `<p class="section-sub">${escapeHtml(note)}</p>` : ""}
        <div class="hero-badges-row">
          ${tracks
            .map(
              (t, idx) => `
            <button type="button" class="btn btn-secondary btn-sm" data-play-synth="${idx}" data-track-name="${escapeHtml(t)}">
              <i data-lucide="play" class="ico-12"></i>
              <span>${escapeHtml(t)}</span>
            </button>
          `
            )
            .join("")}
        </div>
      </article>
    `;
  },

  timeline(def, val) {
    const events = val.payload?.events || [];
    if (!events.length) return "";
    return `
      <article class="ext-widget-card" data-ext-key="${escapeHtml(def.ext_key)}">
        <strong class="serif">${escapeHtml(def.display_name)}</strong>
        <div class="dossier-stack">
          ${events
            .map(
              (ev) => `<div class="ext-kv-cell"><span class="mono" style="color: var(--gold);">${escapeHtml(ev.when || "")}</span> · ${formatInlineQuotes(ev.what || "")}</div>`
            )
            .join("")}
        </div>
      </article>
    `;
  },

  custom_esm(def, val) {
    return `
      <article class="ext-widget-card">
        <strong class="serif">${escapeHtml(def.display_name)}</strong>
        <p class="section-sub mono">ESM 模块挂载位：${escapeHtml(val.payload?.module || "custom_module.js")}</p>
      </article>
    `;
  },
};

export class SlotRegistry {
  constructor() {
    bus.on("extension.updated", (evt) => {
      this.mountAllSlots(document, evt?.target_id || null);
    });
  }

  getDefinitionsForSlot(slotName) {
    return store.state.extensionDefinitions.filter((d) => d.enabled && d.ui_slot === slotName);
  }

  mountSlot(el, { timeSlice = null, spoilerCap = null } = {}) {
    if (!el) return;
    const slotName = el.dataset.slot;
    const targetKind = el.dataset.targetKind;
    const targetId = el.dataset.targetId;
    if (!slotName || !targetKind || !targetId) return;
    if (spoilerCap === null && el.dataset.spoilerCap !== undefined) {
      spoilerCap = Number(el.dataset.spoilerCap);
    }

    const defs = this.getDefinitionsForSlot(slotName);
    if (!defs.length) {
      el.innerHTML = "";
      return;
    }

    const blocks = [];
    for (const def of defs) {
      /* art.slot 与 entity.visual_spec 在人物页右栏有专门精细交互面板，避免重复堆叠 */
      if (def.ext_key === "art.slot" || def.ext_key === "entity.visual_spec" || def.ext_key === "work.tags") {
        continue;
      }
      if (slotName === "person.tabs" && def.ext_key === "entity.dossier") continue;
      const vals = store.state.extensionValues.filter((v) => {
        if (!v.is_active) return false;
        if (v.ext_key !== def.ext_key) return false;
        if (v.target_kind !== targetKind || v.target_id !== targetId) return false;
        if (timeSlice && v.time_slice && v.time_slice !== "all" && v.time_slice !== timeSlice) return false;
        if (typeof spoilerCap === "number" && typeof v.valid_from_chunk === "number" && v.valid_from_chunk > spoilerCap) {
          return false;
        }
        return true;
      });

      const renderer = RENDERERS[def.ui_renderer] || RENDERERS.key_value_cards;
      for (const val of vals) {
        const html = renderer(def, val);
        if (html) blocks.push(html);
      }
    }

    el.innerHTML = blocks.join("");
    if (window.lucide && blocks.length) {
      window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
    }
  }

  mountAllSlots(root = document, onlyTargetId = null, options = {}) {
    const nodes = root.querySelectorAll("[data-slot]");
    nodes.forEach((el) => {
      if (onlyTargetId && el.dataset.targetId !== onlyTargetId) return;
      this.mountSlot(el, options);
    });
  }
}

export const slots = new SlotRegistry();
