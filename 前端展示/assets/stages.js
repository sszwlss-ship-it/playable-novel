/* ==========================================================================
   stages.js —— 图书馆阶段和状态的展示规则
   --------------------------------------------------------------------------
   规矩：
   1. 书架 renderMiniStageBar 与加工中心 renderStagePills 共用同一份数据
   2. 字段统一用 state（兼容 status）
   3. 不足 7 个阶段时补 pending，空数组返回 []
   4. 颜色值与 tokens.css 的七状态令牌对应（硬编码是因为此文件不引 CSS）
   ========================================================================== */

(function () {
  "use strict";

  var STAGE_IDS = ["raw", "split", "tag", "recap", "graph", "dossier", "cover", "immersive"];

  var STAGE_LABELS = {
    raw:       "原始",
    split:     "切章",
    tag:       "打标",
    recap:     "解说",
    graph:     "关系",
    dossier:   "档案",
    cover:     "封面",
    immersive: "沉浸页"
  };

  var STATE_COLORS = {
    completed:      "#d4b483",
    running:        "#5E9EFF",
    queued:         "rgba(255,255,255,0.45)",
    pending:        "rgba(255,255,255,0.28)",
    failed:         "#f87171",
    partial:        "#fbbf24",
    partial_failed: "#fbbf24",
    stale:          "#a78bfa"
  };

  var STATE_KEYS = ["completed", "running", "queued", "pending", "failed", "partial", "partial_failed", "stale"];
  var STATE_LABELS = {completed:"已完成", running:"进行中", queued:"排队中", pending:"待处理",
    failed:"失败", partial:"部分完成", partial_failed:"部分失败", stale:"待更新"};

  function tooltip(item) {
    return UI.escapeHtml((STAGE_LABELS[item.id] || item.id) + "：" +
      (STATE_LABELS[item.state] || STATE_LABELS.pending) + (item.detail ? " · " + item.detail : ""));
  }

  /**
   * 把任意形状的 stages 数组规范化成 7 项，每项 { id, state }。
   * 兼容 { state } 与 { status }；id 缺失时按 STAGE_IDS 顺序补。
   */
  function normalizeStages(stages) {
    if (!Array.isArray(stages) || stages.length === 0) return [];
    var out = stages.map(function (item, i) {
      if (typeof item === "string") {
        return { id: STAGE_IDS[i] || "s" + i, state: item };
      }
      var st = item.state || item.status || "pending";
      var id = item.id || STAGE_IDS[i] || "s" + i;
      return { id: id, state: st, detail: item.detail || null, name: item.name || STAGE_LABELS[id] || id };
    });
    return STAGE_IDS.map(function (id) {
      return out.find(function (item) { return item.id === id; }) || { id:id, state:"pending", detail:null };
    });
  }

  /**
   * 书架卡片底部 7 格 × 3px 微缩条 + 未完成角标。
   * 返回 HTML 字符串，纯内联样式，零外部依赖。
   * 与旧 process.html renderMiniStageBar 兼容，直接替换。
   */
  function renderMiniStageBar(stages) {
    var items = normalizeStages(stages);
    if (items.length === 0) return "";

    var incomplete = items.filter(function (s) {
      return s.state !== "completed";
    }).length;

    var cells = items.map(function (item) {
      var color = STATE_COLORS[item.state] || STATE_COLORS.pending;
      var extra = "";
      if (item.state === "partial_failed") {
        extra = "background: linear-gradient(90deg, #fbbf24 50%, repeating-linear-gradient(135deg,#fbbf24 0,#fbbf24 2px,transparent 0,transparent 50%) 50%);background-size:100%,4px 4px;";
      }
      return '<div title="' + tooltip(item) + '"' +
        ' style="flex:1;height:3px;border-radius:2px;background:' + color + ';' + extra + '"></div>';
    }).join('<div style="width:2px"></div>');

    var badge = (incomplete > 0 && incomplete < STAGE_IDS.length)
      ? '<div style="position:absolute;top:-5px;right:-4px;min-width:14px;height:14px;' +
        'border-radius:7px;background:#fbbf24;color:#0b0f19;font-size:9px;font-weight:700;' +
        'display:flex;align-items:center;justify-content:center;padding:0 3px;line-height:1;">' +
        incomplete + "</div>"
      : "";

    return '<div style="position:relative;display:flex;gap:0;width:100%;align-items:center;">' +
      cells + badge + "</div>";
  }

  /**
   * 加工中心泳道内七枚状态胶囊（inline-flex）。
   * 返回 HTML 字符串，使用页面现有 .pill / .pill-<state> 类。
   */
  function renderStagePills(stages) {
    var items = normalizeStages(stages);
    if (items.length === 0) return "";
    return items.map(function (item) {
      var label = STAGE_LABELS[item.id] || item.id;
      var state = STATE_KEYS.includes(item.state) ? item.state : 'pending';
      var suffix = state === 'partial' || state === 'stale' ? ' · ' + STATE_LABELS[state] : '';
      return '<span class="pill pill-' + state + '" title="' + tooltip(item) + '">' + label + suffix + "</span>";
    }).join("");
  }

  window.STAGES = {
    STAGE_IDS: STAGE_IDS,
    STATE_KEYS: STATE_KEYS,
    STATE_COLORS: STATE_COLORS,
    stageLabel: function (id) { return STAGE_LABELS[id] || id; },
    normalizeStages: normalizeStages,
    renderMiniStageBar: renderMiniStageBar,
    renderStagePills: renderStagePills
  };
})();
