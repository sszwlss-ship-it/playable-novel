/* ==========================================================================
   settings.js —— 设置页 12 页签全集（06_页面与交互.md §七）
   --------------------------------------------------------------------------
   页签清单：
   1. models     模型（本地档案、云端掩码 sk-****9a3f、云端总开关、调用记录）
   2. comfy      生图（ComfyUI 地址、黑盒节点绑定、测 /prompt 与 /free）
   3. taxonomy   标签词表（维度/选项启停增删）
   4. params     生成参数（阈值、7 阶段开关、底部只读口径区）
   5. ui         界面（首页推荐轨 shelf_rows 实时增删改、默认字号、简体中文）
   6. assistants 助手（4 角色显示名实时可改、权限开关、steward_rules 只读）
   7. prompts    提示词（官方默认模板更新时左右并排对比：保留我的修改 / 升级为新版默认 AC-31）
   8. extensions 扩展（8 内置扩展启停 + 注册新扩展表单，支持一键验证 AC-10）
   9. doctor     环境自检（12 项逐项检查、人话建议、单项重测、一键复制诊断包 AC-20）
   10. backup    数据与备份（SQLite 在线热备份 AC-27、导入导出设置）
   11. oplog     操作记录（全量账本与一键撤销 AC-05）
   12. about     关于（版本号 2.0.0、Apache-2.0、五棒施工里程碑）
   ========================================================================== */

import { store } from "../core/store.js";
import { api } from "../core/api-client.js";
import { router } from "../core/router.js";
import { bus } from "../core/events.js";
import { slots } from "../core/slot-registry.js";
import { showToast } from "../components/toast.js";
import { openConfirmModal } from "../components/modals.js";
import { ZH_CN, escapeHtml, formatDuration } from "../i18n/zh-CN.js";

const MODEL_SWITCH_STEPS = [
  { key: "validating", label: "校验目标档案" },
  { key: "stopping", label: "卸载旧模型" },
  { key: "starting", label: "启动目标模型" },
  { key: "loading", label: "加载模型权重" },
  { key: "ready", label: "健康检查就绪" },
];
let _modelSwitchUi = null;
let _tagAuditState = null;
let _tagBatchUi = null;
let _aliasTestResult = null;

function modelSwitchStageIndex(stage) {
  return MODEL_SWITCH_STEPS.findIndex((s) => s.key === stage);
}

function renderModelSwitchCardInner() {
  const u = _modelSwitchUi;
  if (!u) return "";
  const failed = Boolean(u.failed);
  const done = Boolean(u.done);
  const maxIdx = Math.max(0, Number(u.maxIdx || 0));
  const stepHtml = MODEL_SWITCH_STEPS.map((step, idx) => {
    let state = "pending";
    if (done) state = "done";
    else if (failed) state = idx < maxIdx ? "done" : idx === maxIdx ? "failed" : "pending";
    else state = idx < maxIdx ? "done" : idx === maxIdx ? "active" : "pending";
    const icon =
      state === "done"
        ? '<span class="process-step-dot is-done"></span>'
        : state === "active"
          ? '<span class="btn-spinner"></span>'
          : state === "failed"
            ? '<span class="process-step-dot is-failed"></span>'
            : '<span class="process-step-dot"></span>';
    return `<span class="process-step ${state === "done" ? "is-done" : state === "failed" ? "is-failed" : state === "active" ? "is-active" : ""}">${icon}${escapeHtml(step.label)}</span>`;
  }).join("");
  const badge = done
    ? '<span class="badge badge-green">已就绪</span>'
    : failed
      ? '<span class="badge badge-red">切换失败</span>'
      : '<span class="badge badge-blue">切换中</span>';
  const dismiss = done || failed ? '<button type="button" class="btn btn-plain btn-sm" id="btnDismissModelSwitchCard">收起</button>' : "";
  return `
    <div class="hero-badges-row">
      ${badge}
      <strong>${escapeHtml(u.target || "目标模型")}${u.previous ? `（原模型 ${escapeHtml(u.previous)}）` : ""}</strong>
      ${dismiss}
    </div>
    <div class="process-steps">${stepHtml}</div>
    <div class="section-sub">${escapeHtml(u.message || "")}</div>
    ${failed && u.detail ? `<div class="section-sub" style="color: var(--amber);">${escapeHtml(u.detail)}</div>` : ""}
  `;
}

function renderModelSwitchCard() {
  if (!_modelSwitchUi) return "";
  const cls = _modelSwitchUi.failed ? " is-failed" : "";
  return `<div class="card-inset process-panel${cls}" id="modelSwitchCard" aria-live="polite">${renderModelSwitchCardInner()}</div>`;
}

function paintModelSwitchCard() {
  const card = document.getElementById("modelSwitchCard");
  if (!card) return;
  if (!_modelSwitchUi) {
    card.remove();
    return;
  }
  card.classList.toggle("is-failed", Boolean(_modelSwitchUi.failed));
  card.innerHTML = renderModelSwitchCardInner();
  wireModelSwitchCard();
}

function wireModelSwitchCard() {
  const btn = document.getElementById("btnDismissModelSwitchCard");
  if (!btn) return;
  btn.onclick = () => {
    _modelSwitchUi = null;
    paintModelSwitchCard();
  };
}

bus.on("model.switch_progress", (evt) => {
  if (!_modelSwitchUi || !evt) return;
  if (evt.model && _modelSwitchUi.target && evt.model !== _modelSwitchUi.target) return;
  const stage = String(evt.stage || "");
  const idx = modelSwitchStageIndex(stage);
  if (idx >= 0) {
    _modelSwitchUi.maxIdx = Math.max(Number(_modelSwitchUi.maxIdx || 0), idx);
    _modelSwitchUi.stage = stage;
  } else {
    _modelSwitchUi.stage = stage;
  }
  if (stage === "ready") {
    _modelSwitchUi.done = true;
    _modelSwitchUi.failed = false;
    _modelSwitchUi.maxIdx = MODEL_SWITCH_STEPS.length - 1;
  } else if (stage === "failed" || stage === "rolled_back") {
    _modelSwitchUi.failed = true;
    _modelSwitchUi.done = false;
  }
  if (evt.message) _modelSwitchUi.message = evt.message;
  paintModelSwitchCard();
});

const SETTINGS_TABS = [
  { key: "models", label: "模型", icon: "cpu" },
  { key: "comfy", label: "生图", icon: "image" },
  { key: "taxonomy", label: "标签词表", icon: "tags" },
  { key: "params", label: "生成参数", icon: "sliders" },
  { key: "ui", label: "界面", icon: "layout" },
  { key: "assistants", label: "助手", icon: "bot" },
  { key: "prompts", label: "提示词", icon: "file-code" },
  { key: "extensions", label: "扩展", icon: "puzzle" },
  { key: "doctor", label: "环境自检", icon: "stethoscope" },
  { key: "backup", label: "数据与备份", icon: "database" },
  { key: "oplog", label: "操作记录", icon: "history" },
  { key: "about", label: "关于", icon: "info" },
];

function editableModelsConfig(models) {
  const { runtime, runtime_switch, ...persisted } = models || {};
  return persisted;
}

export function renderSettingsPage(container, activeTab = "models") {
  container.className = "page-shell";
  const tabKey = SETTINGS_TABS.some((t) => t.key === activeTab) ? activeTab : "models";

  container.innerHTML = `
    <div class="settings-wrap">
      <nav class="settings-nav no-scrollbar" aria-label="设置分类导航">
        ${SETTINGS_TABS.map(
          (t) => `
          <button type="button" class="settings-tab-btn ${t.key === tabKey ? "is-active" : ""}" data-settings-tab="${t.key}">
            <span class="hero-badges-row">
              <i data-lucide="${t.icon}" class="ico-16"></i>
              <span>${escapeHtml(t.label)}</span>
            </span>
            ${t.key === "prompts" && store.state.prompts.some((p) => p.has_official_update) ? `<span class="badge badge-amber">有更新</span>` : ""}
          </button>
        `
        ).join("")}
      </nav>

      <main class="settings-panel" id="settingsPanelBody">
        ${renderTabContent(tabKey)}
      </main>
    </div>
  `;

  slots.mountAllSlots(container);

  container.querySelectorAll("[data-settings-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      router.go(`#/settings/${btn.dataset.settingsTab}`);
    });
  });

  wireTabInteractions(container, tabKey);
  if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
}

function renderTabContent(tabKey) {
  const s = store.state.settings || {};
  const m = store.state.models || {};
  const runtimeModel = m.runtime?.actual_model || (m.runtime?.online ? store.state.scheduler?.active_model : "") || m.active_local;
  const localProfiles = Array.isArray(m?.local) ? m.local : [];
  const cloudProfiles = Array.isArray(m?.cloud) ? m.cloud : [];
  const businessModels = Object.entries(m?.business_models || {}).filter(([, cfg]) => cfg && typeof cfg === "object");
  const taxonomyRaw = store.state.taxonomy || {};
  const taxonomyDimensions = Array.isArray(taxonomyRaw.dimensions)
    ? taxonomyRaw.dimensions
    : Object.entries(taxonomyRaw)
        .filter(([, options]) => Array.isArray(options))
        .map(([key, options]) => ({ key, label: key, options, disabled: [] }));
  const doctorItems = Array.isArray(store.state.doctor) ? store.state.doctor : [];

  if (tabKey === "models") {
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div class="section-head">
          <div>
            <span class="section-eyebrow">LOCAL LLAMA-SERVER PROFILES</span>
            <h2 class="section-title">本地模型档案与单卡亲和调度</h2>
            <p class="section-sub">使用本地模型时，书稿全程不出本机（仅监听 127.0.0.1）。</p>
          </div>
          <div class="hero-badges-row"><span class="badge badge-gold mono">当前运行：${escapeHtml(runtimeModel || "未启动")}</span><button type="button" class="btn btn-secondary btn-sm" id="btnStartLocalModel">启动本地模型</button><button type="button" class="btn btn-outline btn-sm" id="btnStopLocalModel">关闭本地模型</button></div>
        </div>

        ${renderModelSwitchCard()}

        <div style="display: flex; flex-direction: column; gap: var(--sp-2);">
          ${localProfiles
            .map(
              (prof) => `
            <div class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-3);">
              <div style="min-width: 0; flex: 1;">
                <div class="hero-badges-row">
                  <strong class="mono" style="color: var(--gold-light);">${escapeHtml(prof.name)}</strong>
                  <span>${escapeHtml(prof.label)}</span>
                  <span class="badge mono">CTX ${prof.context}</span>
                  <span class="badge ${prof.enabled ? "badge-gold" : "badge-amber"}">${prof.enabled ? "已启用" : "已停用"}</span>
                </div>
                <div class="model-profile-editor" data-model-editor="${escapeHtml(prof.name)}" style="display: grid; grid-template-columns: minmax(180px, 2fr) repeat(5, minmax(90px, 1fr)); gap: var(--sp-2); margin-top: var(--sp-2);">
                  <label class="dim" style="font-size: var(--fs-xs);">GGUF 路径<input class="input mono" data-model-field="model" value="${escapeHtml(prof.model || "")}" /></label>
                  <label class="dim" style="font-size: var(--fs-xs);">上下文<input class="input mono" type="number" data-model-field="context" value="${Number(prof.context || 32768)}" /></label>
                  <label class="dim" style="font-size: var(--fs-xs);">GPU 层数<input class="input mono" type="number" data-model-field="gpu_layers" value="${Number(prof.gpu_layers ?? 99)}" /></label>
                  <label class="dim" style="font-size: var(--fs-xs);">CPU MoE 层数<input class="input mono" type="number" data-model-field="n_cpu_moe" value="${Number(prof.n_cpu_moe ?? 0)}" /></label>
                  <label class="dim" style="font-size: var(--fs-xs);">推理模式<select class="select" data-model-field="reasoning_off"><option value="budget" ${prof.reasoning_off === "budget" ? "selected" : ""}>关闭推理</option><option value="none" ${!prof.reasoning_off || prof.reasoning_off === "none" ? "selected" : ""}>默认</option><option value="on" ${prof.reasoning_off === "on" ? "selected" : ""}>开启推理</option></select></label>
                  <label class="dim" style="font-size: var(--fs-xs);">启用状态<select class="select" data-model-field="enabled"><option value="true" ${prof.enabled ? "selected" : ""}>启用</option><option value="false" ${!prof.enabled ? "selected" : ""}>停用</option></select></label>
                </div>
              </div>
              <div class="hero-badges-row">
                <button type="button" class="btn btn-secondary btn-sm" data-save-local="${escapeHtml(prof.name)}">保存档案</button>
                <button type="button" class="btn btn-outline btn-sm" data-test-local="${escapeHtml(prof.name)}">测试探活</button>
                <button type="button" class="btn ${m.active_local === prof.name ? "btn-secondary" : "btn-outline"} btn-sm" data-activate-local="${escapeHtml(prof.name)}">
                  ${m.active_local === prof.name ? "当前主力" : "设为当前"}
                </button>
              </div>
            </div>
          `
            )
            .join("")}
          ${
            localProfiles.length === 0
              ? `<div class="card-inset" style="color: var(--amber);">
                  未读取到本地模型档案。请先在 配置/models.local.json 填写模型路径并启用档案，或双击“启动本地模型.bat”。
                </div>`
              : ""
          }
        </div>
        <div class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-2);">
          <strong>新增本地模型档案</strong>
          <div style="display: grid; grid-template-columns: repeat(2, minmax(120px, 1fr)); gap: var(--sp-2);">
            <input class="input" id="newLocalModelName" placeholder="档案名，例如 qwen4_35b" />
            <input class="input" id="newLocalModelLabel" placeholder="显示名称，例如 Qwen4 35B" />
            <input class="input mono" id="newLocalModelPath" placeholder="GGUF 路径，例如 models/qwen4_35b.gguf" />
            <input class="input mono" id="newLocalModelContext" type="number" value="262144" placeholder="上下文长度" />
            <input class="input mono" id="newLocalModelGpuLayers" type="number" value="99" placeholder="GPU 层数" />
            <input class="input mono" id="newLocalModelCpuMoe" type="number" value="0" placeholder="CPU MoE 层数" />
            <select class="select" id="newLocalModelReasoning"><option value="budget" selected>关闭推理</option><option value="none">默认</option><option value="on">开启推理</option></select>
          </div>
          <div class="hero-badges-row">
            <button type="button" class="btn btn-secondary btn-sm" id="btnAddLocalModel">添加模型档案</button>
            <span class="dim" style="font-size: var(--fs-xs);">添加后先保存，再启用并设为当前，最后点击启动。</span>
          </div>
        </div>
      </div>

      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div class="section-head">
          <div>
            <span class="section-eyebrow">BUSINESS × MODEL × CONTEXT ROUTING</span>
            <h3 class="section-title">全部业务的模型与上下文预算</h3>
            <p class="section-sub">每次模型调用按业务用途自动路由：结构性/推理业务走 Qwen4 35B，散文/叙事/陪伴业务走 Gemma 12B；context 为单次调用总 token 预算（含输出），max_tokens 为输出上限。</p>
          </div>
          <div class="hero-badges-row"><span class="badge mono">${businessModels.length} 项业务</span></div>
        </div>
        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: var(--sp-2);">
          ${businessModels
            .map(([key, cfg]) => {
              const rawModel = String(cfg.model || "-");
              const isResident = rawModel === "resident";
              const prof = localProfiles.find((p) => p.name === rawModel);
              const profLabel = isResident
                ? "驻留模型：谁在岗谁回答（Qwen 在岗=馆长当班 / Gemma 在岗=馆员代班，不为对话切模型）"
                : (prof?.label || "");
              return `
              <div class="card-inset" style="padding: var(--sp-3); display: flex; flex-direction: column; gap: 4px;">
                <strong style="font-size: var(--fs-sm);">${escapeHtml(cfg.label || key)}</strong>
                <span class="mono dim" style="font-size: var(--fs-xs);">${escapeHtml(key)}</span>
                <div class="hero-badges-row" style="gap: 4px;">
                  <span class="badge badge-gold mono">${escapeHtml(isResident ? "驻留模型" : rawModel)}</span>
                  <span class="badge mono">CTX ${Number(cfg.context || 0)}</span>
                  <span class="badge mono">OUT ≤${Number(cfg.max_tokens || 0)}</span>
                </div>
                <label class="dim" style="font-size: var(--fs-xs);">分配模型
                  <select class="select" data-business-model="${escapeHtml(key)}">
                    <option value="resident" ${isResident ? "selected" : ""}>resident（随驻留/在岗模型）</option>
                    ${localProfiles
                      .map(
                        (p) => `<option value="${escapeHtml(p.name)}" ${rawModel === p.name ? "selected" : ""}>${escapeHtml(p.label || p.name)}（${escapeHtml(p.name)}）</option>`
                      )
                      .join("")}
                    ${!isResident && !prof ? `<option value="${escapeHtml(rawModel)}" selected>${escapeHtml(rawModel)}</option>` : ""}
                  </select>
                </label>
                <span class="dim" style="font-size: var(--fs-xs);">${escapeHtml(profLabel)}</span>
              </div>`;
            })
            .join("")}
        </div>
        <div class="hero-badges-row">
          <button type="button" class="btn btn-secondary btn-sm" id="btnSaveBusinessModels">保存角色/阶段模型分配</button>
          <span class="dim" style="font-size: var(--fs-xs);">按业务用途（角色对话 / 人物小传 / 脉絡 / 做梦等）分配本地模型档案，保存后即时生效。</span>
        </div>
      </div>

      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div class="section-head">
          <div>
            <span class="section-eyebrow">CLOUD PRIVACY GATE · AC-15</span>
            <h3 class="section-title">云端模型开关与掩码密钥</h3>
            <p class="section-sub">默认关闭；开启后每次向外发送字数均可见、可弹窗确认并永久记入调用账本。</p>
          </div>
        </div>

        <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between;">
          <div>
            <strong>云端总开关（默认关闭）</strong>
            <p class="section-sub">关闭状态下全站任何工序与助手都不会向外部发起网络请求</p>
          </div>
          <button type="button" class="switch" role="switch" aria-checked="${s.cloud_enabled ? "true" : "false"}" id="swCloudEnabled"></button>
        </div>

        <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between;">
          <div>
            <strong>每次云端调用前弹窗确认（默认开启）</strong>
            <p class="section-sub">发送前明确展示本次发送字数、目标地址与用途</p>
          </div>
          <button type="button" class="switch" role="switch" aria-checked="${s.cloud_confirm_before_send ? "true" : "false"}" id="swCloudConfirm"></button>
        </div>

        ${cloudProfiles
          .map(
            (c) => `
          <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap;">
            <div>
              <div class="hero-badges-row">
                <strong class="mono">${escapeHtml(c.name)}</strong>
                <span class="mono dim">${escapeHtml(c.base_url)}</span>
                <span class="badge mono">API Key: ${escapeHtml(c.api_key_masked)}</span>
              </div>
              <p class="section-sub">密钥明文仅存 配置/secrets.local.json，接口永远只回掩码</p>
            </div>
            <select class="select" id="selCloudUsage">
              <option value="off" ${s.cloud_usage === "off" ? "selected" : ""}>不使用云端</option>
              <option value="assistant" ${s.cloud_usage === "assistant" ? "selected" : ""}>仅用于助手对话</option>
              <option value="all" ${s.cloud_usage === "all" ? "selected" : ""}>允许用于助手与阶段</option>
            </select>
          </div>
        `
          )
          .join("")}

        <details class="fold">
          <summary>模型调用记录（最近 <span class="mono">${store.state.modelCalls.length} 条</span>）</summary>
          <div class="fold-body" style="display: flex; flex-direction: column; gap: var(--sp-2);">
            ${store.state.modelCalls
              .map(
                (mc) => `
              <div class="readonly-row mono" style="font-size: var(--fs-xs);">
                <span>${escapeHtml(mc.provider)} · ${escapeHtml(mc.purpose)} · ${escapeHtml(mc.target)}</span>
                <span>发送 ${mc.chars_sent} 字 · 耗时 ${formatDuration(mc.duration_ms, true)}</span>
              </div>
            `
              )
              .join("")}
          </div>
        </details>
      </div>
    `;
  }

  if (tabKey === "comfy") {
    const cf = store.state.comfy;
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div class="section-head">
          <div>
            <span class="section-eyebrow">COMFYUI WORKFLOW BINDINGS · AC-08</span>
            <h2 class="section-title">生图服务与黑盒工作流占位符绑定</h2>
          </div>
          <button type="button" class="btn btn-secondary btn-sm" id="btnTestComfy">测试 /prompt 与 /free</button>
        </div>

        <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
          <span>本机 ComfyUI 地址</span>
          <input class="input mono" id="comfyUrlIn" value="${escapeHtml(cf.base_url)}" />
        </label>

        <div class="card-inset" style="font-size: var(--fs-xs); color: var(--gold-light);">
          最近连通状态：${escapeHtml(cf.last_test_note)}
        </div>

        ${cf.bindings
          .map(
            (b) => `
          <div class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-2);">
            <div class="section-head">
              <strong>${escapeHtml(b.name)}</strong>
              <span class="mono dim" style="font-size: var(--fs-xs);">${escapeHtml(b.workflow_file)}</span>
            </div>
            <div class="mono dim" style="font-size: var(--fs-xs);">
              正向词注入：${escapeHtml(b.prompt_node)} · 宽高：${escapeHtml(b.size_node)} · 种子：${escapeHtml(b.seed_node)}
            </div>
            <div class="hero-badges-row">
              ${b.slots.map((sl) => `<span class="badge badge-gold mono">${escapeHtml(sl)}</span>`).join("")}
            </div>
          </div>
        `
          )
          .join("")}
      </div>
    `;
  }

  if (tabKey === "taxonomy") {
    const aud = _tagAuditState;
    const aliasEntries = Object.entries(taxonomyRaw.aliases || {});
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div class="section-head">
          <div>
            <span class="section-eyebrow">CLOSED-VOCABULARY TAG ENGINE V2.7 · 四维受控词表与三级漏斗总控台</span>
            <h2 class="section-title">网文与严肃文学四维正交受控标签体系（严禁乱造新词）</h2>
            <p class="section-sub">单一事实源驱动 L0 预编译秒过、L1 灰区 10 本一包常驻 12B 精判、L2 人物关系爽点自动回写（人工锁定层永不覆盖）。</p>
          </div>
          <div class="hero-badges-row">
            <button type="button" class="btn btn-outline btn-sm" id="btnRefreshTagAudit">刷新全馆体检</button>
            <button type="button" class="btn btn-outline btn-sm" id="btnBatchSanitize" ${_tagBatchUi?.running ? "disabled" : ""}>清洗历史野词</button>
            <button type="button" class="btn btn-secondary btn-sm" id="btnBatchZeroVram" ${_tagBatchUi?.running ? "disabled" : ""}>零显存全馆极速重标</button>
            <button type="button" class="btn btn-primary btn-sm" id="btnBatchMicroLlm" ${_tagBatchUi?.running ? "disabled" : ""}>L0+灰区 Micro-Batch 精判</button>
          </div>
        </div>

        ${
          aud
            ? `
          <div class="tag-audit-kpis">
            <div class="card-inset">
              <div class="dim" style="font-size: var(--fs-xs);">受控词表 / 同义归一规则</div>
              <div class="mono" style="font-size: var(--fs-h2); color: var(--gold-light); font-weight: 700;">${aud.active_vocabulary_size} 词 / ${aud.alias_rules_size} 映射</div>
            </div>
            <div class="card-inset">
              <div class="dim" style="font-size: var(--fs-xs);">全馆已打标 / L0高置信秒过</div>
              <div class="mono" style="font-size: var(--fs-h2); color: var(--emerald); font-weight: 700;">${aud.tagged_works} / ${aud.total_works} <span style="font-size: var(--fs-xs); color: var(--text-sub);">(L0:${aud.l0_fast_count})</span></div>
            </div>
            <div class="card-inset">
              <div class="dim" style="font-size: var(--fs-xs);">L1精判 / L2关系爽点回写</div>
              <div class="mono" style="font-size: var(--fs-h2); color: var(--blue); font-weight: 700;">${aud.l1_refined_count} / ${aud.l2_backflow_count}</div>
            </div>
            <div class="card-inset">
              <div class="dim" style="font-size: var(--fs-xs);">人工锁定 / 待清洗野词书</div>
              <div class="mono" style="font-size: var(--fs-h2); color: ${aud.dirty_works_count > 0 ? "var(--amber)" : "var(--gold)"}; font-weight: 700;">${aud.human_locked_count} 锁 / ${aud.dirty_works_count} 待洗</div>
            </div>
          </div>`
            : `<div class="card-inset dim" style="font-size: var(--fs-xs);">正在读取全馆标签三级漏斗健康度体检…</div>`
        }

        ${
          _tagBatchUi
            ? `
          <div class="card-inset process-panel ${_tagBatchUi.error ? "is-failed" : ""}">
            <div class="hero-badges-row">
              ${_tagBatchUi.running ? '<span class="btn-spinner"></span>' : `<span class="badge ${_tagBatchUi.error ? "badge-red" : "badge-gold"}">${_tagBatchUi.error ? "执行异常" : "已完成"}</span>`}
              <strong>${escapeHtml(_tagBatchUi.headline || "")}</strong>
              ${_tagBatchUi.elapsed_ms ? `<span class="mono dim">耗时 ${_tagBatchUi.elapsed_ms} ms</span>` : ""}
            </div>
            ${
              (_tagBatchUi.items || []).length > 0
                ? `<div class="process-steps" style="max-height: 160px; overflow-y: auto; margin-top: var(--sp-2);">
                    ${_tagBatchUi.items
                      .slice(0, 20)
                      .map(
                        (it) => `<div class="process-step"><span class="process-step-dot is-done"></span><span>《${escapeHtml(it.title || it.work_id)}》 → <strong style="color: var(--gold-light);">${escapeHtml((it.tags || it.after || []).join(" · "))}</strong> <span class="mono dim">[${escapeHtml(it.tier || "归一清洗")}]</span></span></div>`
                      )
                      .join("")}
                  </div>`
                : ""
            }
          </div>`
            : ""
        }

        <div class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-2);">
          <div class="section-head">
            <strong style="font-size: var(--fs-sm);">同义词归一与防造词闸门在线沙盒（共 ${aliasEntries.length} 条内置映射）</strong>
            <span class="dim" style="font-size: var(--fs-xs);">例如测试：大明王朝 / 华娱 / 曹贼 / 后宫流 / 女装 / 超级无敌爽炸天</span>
          </div>
          <div class="hero-badges-row">
            <input class="input" id="inpTestAliasGate" placeholder="输入任意模型可能吐出的非标词测试闸门拦截结果…" style="flex: 1;" />
            <button type="button" class="btn btn-secondary btn-sm" id="btnRunAliasGateTest">测试闸门</button>
          </div>
          ${
            _aliasTestResult
              ? `<div style="font-size: var(--fs-xs); color: ${_aliasTestResult.accepted ? "var(--emerald)" : "var(--red)"};">
                  ${
                    _aliasTestResult.accepted
                      ? `放行：输入「${escapeHtml(_aliasTestResult.raw)}」 → 自动对齐官方受控词「${escapeHtml(_aliasTestResult.canonical)}」（维度：${escapeHtml(_aliasTestResult.dim)}，规则：${escapeHtml(_aliasTestResult.reason)}）`
                      : `已拦截野词：「${escapeHtml(_aliasTestResult.raw)}」不在受控词表内，禁止落库！${(_aliasTestResult.suggestions || []).length ? `相近标准词：${_aliasTestResult.suggestions.join("、")}` : ""}`
                  }
                </div>`
              : ""
          }
        </div>

        ${taxonomyDimensions
          .map(
            (dim) => `
          <div class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-2);">
            <div class="section-head">
              <strong>${escapeHtml(dim.label)}（<span class="mono">${escapeHtml(dim.key)}</span>）</strong>
              <div class="hero-badges-row">
                <span class="mono dim" style="font-size: var(--fs-xs);">${dim.options.length} 项启用 · ${(dim.disabled || []).length} 项已停用</span>
                <input class="input" data-new-tax-in="${escapeHtml(dim.key)}" placeholder="新增官方标准词…" style="width: 160px; height: 28px;" />
                <button type="button" class="btn btn-outline btn-sm" data-add-tax-btn="${escapeHtml(dim.key)}">+ 扩容词条</button>
              </div>
            </div>
            <div class="hero-badges-row">
              ${dim.options
                .map(
                  (opt) => `
                <span class="tag">
                  <span>${escapeHtml(opt)}</span>
                  <button type="button" class="tag-del" data-disable-tax="${escapeHtml(dim.key)}:${escapeHtml(opt)}" title="停用该标签">×</button>
                </span>
              `
                )
                .join("")}
              ${(dim.disabled || [])
                .map(
                  (opt) => `
                <button type="button" class="tag tag-blocked" data-enable-tax="${escapeHtml(dim.key)}:${escapeHtml(opt)}" title="点击重新启用该标签">
                  <span>${escapeHtml(opt)} ↺</span>
                </button>`
                )
                .join("")}
            </div>
          </div>
        `
          )
          .join("")}
      </div>
    `;
  }

  if (tabKey === "params") {
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div>
          <span class="section-eyebrow">PIPELINE THRESHOLDS & STAGE GATES</span>
          <h2 class="section-title">生成参数与七阶段总开关</h2>
        </div>

        <label>
          <input id="paramAutopilot" type="checkbox" ${s.autopilot_enabled !== false ? "checked" : ""} />
          自动加工新书
        </label>

        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-4);">
          <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
            <span>单切片目标字数（字）</span>
            <input class="input mono" id="paramChunkChars" type="number" value="${s.chunk_target_chars}" />
          </label>
          <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
            <span>脉络自动确认质量分阈值（默认 85，设 0 关闭自动确认 AC-23）</span>
            <input class="input mono" id="paramAutoApprove" type="number" min="0" max="100" value="${s.recap_auto_approve_threshold}" />
          </label>
          <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
            <span>解码温度（Temperature）</span>
            <input class="input mono" id="paramTemp" type="number" step="0.05" value="${s.temperature}" />
          </label>
          <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
            <span>单片超时上限（秒）</span>
            <input class="input mono" id="paramTimeout" type="number" value="${s.timeout_sec}" />
          </label>
        </div>

        <div>
          <strong style="font-size: var(--fs-sm); display: block; margin-bottom: var(--sp-2);">七阶段工序启用开关</strong>
          <div style="display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--sp-2);">
            ${ZH_CN.stages
              .map(
                (st) => `
              <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between;">
                <span>${escapeHtml(st.label)}（<span class="mono">${st.key}</span>）</span>
                <button type="button" class="switch" role="switch" aria-checked="${s.stage_switches[st.key] ? "true" : "false"}" data-stage-sw="${st.key}"></button>
              </div>
            `
              )
              .join("")}
          </div>
        </div>

        <div style="display: flex; justify-content: flex-end;">
          <button type="button" class="btn btn-primary" id="btnSaveParams">保存生成参数</button>
        </div>
        <div class="card-inset" style="display: grid; gap: var(--sp-3);">
          <h3>编目规则</h3>
          <p>保存后用于后续导入或打标。已手动确认的资料优先。</p>
          <label>
            作者别名（每行一条，如「旧笔名 = 正式署名」）
            <textarea class="input" id="catalogAuthorAliases" rows="4" style="width: 100%;">${escapeHtml(
              Object.entries(s.catalog_rules?.author_aliases || {}).map(([name, author]) => `${name} = ${author}`).join("\n")
            )}</textarea>
          </label>
          <label>
            固定标签（每行一本，如「小说名 = 仙侠、群像」）
            <textarea class="input" id="catalogTitleTags" rows="4" style="width: 100%;">${escapeHtml(
              Object.entries(s.catalog_rules?.title_tags || {}).map(([title, tags]) => `${title} = ${tags.join("、")}`).join("\n")
            )}</textarea>
          </label>
          <button type="button" class="btn btn-primary" id="btnSaveCatalogRules">确认并保存编目规则</button>
        </div>

        <div>
          <strong style="font-size: var(--fs-xs); color: var(--gold);">系统底层只读口径（硬规则写死在校验层）</strong>
          <div class="readonly-row"><span>数据库片号基准</span><span class="mono">0 基（界面统一展示 chunk_idx + 1）</span></div>
          <div class="readonly-row"><span>阅读进度计算公式</span><span class="mono">approved 片数 ÷ 总片数 × 100（取整）</span></div>
          <div class="readonly-row"><span>有效脉络最低字数门槛</span><span class="mono">130 字（PROGRESS_MIN）</span></div>
          <div class="readonly-row"><span>引文锚点唯一标识格式</span><span class="mono">[q_&lt;16位十六进制&gt;]（由 Tap 1 [§句号] 代码回填）</span></div>
          <div class="readonly-row"><span>复读看门狗熔断窗口</span><span class="mono">连续重复短语 ≥ 150 字立即掐流重试（AC-30）</span></div>
        </div>
      </div>
    `;
  }

  if (tabKey === "ui") {
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div>
          <span class="section-eyebrow">SHELF RAILS & READER DEFAULTS</span>
          <h2 class="section-title">界面与首页推荐轨标签配置</h2>
          <p class="section-sub">在此增删的标签会立即同步至书架首页「推荐轨」页签（首个标签默认保留巨型金属镂空排行样式）。</p>
        </div>

        <div class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-3);">
          <strong style="font-size: var(--fs-sm);">首页推荐轨标签列表（shelf_rows）</strong>
          <div class="hero-badges-row">
            ${s.shelf_rows
              .map(
                (r) => `
              <span class="tag">
                <span>${escapeHtml(r)}</span>
                ${s.shelf_rows.length > 1 ? `<button type="button" class="tag-del" data-del-shelf-row="${escapeHtml(r)}">×</button>` : ""}
              </span>
            `
              )
              .join("")}
          </div>
          <div class="hero-badges-row">
            <input class="input" id="newShelfRowIn" placeholder="新增推荐轨标签，如：男频 / 魔幻现实" style="flex: 1;" />
            <button type="button" class="btn btn-secondary btn-sm" id="btnAddShelfRow">添加至首页推荐轨</button>
          </div>
        </div>

        <div class="readonly-row"><span>视觉主题</span><span>深色暗金典藏（唯一视觉语言）</span></div>
        <div class="readonly-row"><span>界面语言</span><span>简体中文（zh-CN，已预留多语言字典位）</span></div>
      </div>
    `;
  }

  if (tabKey === "assistants") {
    const names = s.assistant_names;
    const perms = s.assistant_permissions;
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div>
          <span class="section-eyebrow">LIBRARY AGENTS & PERMISSIONS</span>
          <h2 class="section-title">四个助手工牌显示名与权限边界</h2>
          <p class="section-sub">共用同一个本地 llama-server 实例，系统前缀固定不动以保障 KV 缓存命中，角色工牌指令拼在末尾。</p>
        </div>

        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-3);">
          <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
            <span>steward（总管指令调度）</span>
            <input class="input" id="agentNameSteward" value="${escapeHtml(names.steward)}" />
          </label>
          <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
            <span>classifier（入库清洗/切章/打标）</span>
            <input class="input" id="agentNameClassifier" value="${escapeHtml(names.classifier)}" />
          </label>
          <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
            <span>writer（脉络/资料/关系/档案）</span>
            <input class="input" id="agentNameWriter" value="${escapeHtml(names.writer)}" />
          </label>
          <label style="display: flex; flex-direction: column; gap: var(--sp-1); font-size: var(--fs-xs); color: var(--text-sub);">
            <span>companion（防剧透考据问答）</span>
            <input class="input" id="agentNameCompanion" value="${escapeHtml(names.companion)}" />
          </label>
        </div>

        <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between;">
          <span>允许助手排入流水线任务（L2 动作确认后执行）</span>
          <button type="button" class="switch" role="switch" aria-checked="${perms.allow_enqueue ? "true" : "false"}" data-perm-sw="allow_enqueue"></button>
        </div>
        <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between;">
          <span>允许助手发起改动提案（L3 必须经人批准，禁止直接写表）</span>
          <button type="button" class="switch" role="switch" aria-checked="${perms.allow_propose_edit ? "true" : "false"}" data-perm-sw="allow_propose_edit"></button>
        </div>

        <div class="readonly-row"><span>总管自动巡检档位（steward_rules）</span><span class="mono">2.0 仅观察模式（只汇入待你拍板，不自动代点）</span></div>

        <div style="display: flex; justify-content: flex-end;">
          <button type="button" class="btn btn-primary" id="btnSaveAssistantNames">保存助手显示名</button>
        </div>
      </div>
    `;
  }

  if (tabKey === "prompts") {
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div>
          <span class="section-eyebrow">PROMPT UPGRADE PROTECTION · AC-31</span>
          <h2 class="section-title">内置提示词与版本升级保护</h2>
          <p class="section-sub">你手动改过的提示词独立存为 *.user.md；程序升级官方默认模板时绝不自动覆盖，由你并排比对决定去留。</p>
        </div>

        ${store.state.prompts
          .map(
            (p) => `
          <div class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-3);">
            <div class="section-head">
              <div class="hero-badges-row">
                <strong class="mono" style="color: var(--gold-light);">${escapeHtml(p.key)}</strong>
                <span>${escapeHtml(p.title)}</span>
                ${p.user_modified ? `<span class="badge badge-gold">用户自定义版生效中</span>` : `<span class="badge">内置 v${escapeHtml(p.builtin_version)}</span>`}
                ${p.has_official_update ? `<span class="badge badge-amber">官方默认模板已更新</span>` : ""}
              </div>
            </div>

            ${
              p.has_official_update
                ? `
              <div class="prompt-diff-grid">
                <div style="display: flex; flex-direction: column; gap: var(--sp-2);">
                  <span class="badge badge-gold" style="align-self: flex-start;">我的当前修改版（*.user.md）</span>
                  <textarea class="textarea" data-prompt-edit="${escapeHtml(p.key)}" style="min-height: 120px;">${escapeHtml(p.user_content)}</textarea>
                  <button type="button" class="btn btn-secondary btn-sm" data-keep-user-prompt="${escapeHtml(p.key)}">保留我的修改</button>
                </div>
                <div style="display: flex; flex-direction: column; gap: var(--sp-2);">
                  <span class="badge badge-amber" style="align-self: flex-start;">新版官方默认模板（v${escapeHtml(p.builtin_version)}）</span>
                  <textarea class="textarea" readonly style="min-height: 120px; opacity: 0.85;">${escapeHtml(p.official_new_content)}</textarea>
                  <button type="button" class="btn btn-outline btn-sm" data-adopt-official-prompt="${escapeHtml(p.key)}">升级为新版默认</button>
                </div>
              </div>
            `
                : `
              <textarea class="textarea" data-prompt-edit="${escapeHtml(p.key)}">${escapeHtml(p.user_content)}</textarea>
              <div style="display: flex; justify-content: flex-end;">
                <button type="button" class="btn btn-outline btn-sm" data-save-prompt="${escapeHtml(p.key)}">保存自定义提示词</button>
              </div>
            `
            }
          </div>
        `
          )
          .join("")}
      </div>
    `;
  }

  if (tabKey === "extensions") {
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div class="section-head">
          <div>
            <span class="section-eyebrow">EXTENSION DEFINITIONS & SLOTS · AC-10</span>
            <h2 class="section-title">声明式扩展字段与页面插槽管理</h2>
            <p class="section-sub">新增功能只需注册一条扩展定义并写入扩展值，前端对应命名插槽自动挂载渲染，零表结构修改、零页面代码改动。</p>
          </div>
        </div>

        <div style="display: flex; flex-direction: column; gap: var(--sp-2);">
          ${store.state.extensionDefinitions
            .map(
              (def) => `
            <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap;">
              <div>
                <div class="hero-badges-row">
                  <strong class="mono" style="color: var(--gold-light);">${escapeHtml(def.ext_key)}</strong>
                  <span>${escapeHtml(def.display_name)}</span>
                  <span class="badge">${def.is_builtin ? "内置种子" : "动态注册"}</span>
                </div>
                <div class="mono dim" style="font-size: var(--fs-xs); margin-top: 2px;">
                  目标：${escapeHtml(def.target_kind)} → 插槽：${escapeHtml(def.ui_slot)}（渲染器：${escapeHtml(def.ui_renderer)}）
                </div>
              </div>
              <button type="button" class="switch" role="switch" aria-checked="${def.enabled ? "true" : "false"}" data-ext-toggle="${escapeHtml(def.ext_key)}"></button>
            </div>
          `
            )
            .join("")}
        </div>

        <form id="registerExtForm" class="card-inset" style="display: flex; flex-direction: column; gap: var(--sp-3);">
          <strong class="serif">手动注册新扩展定义</strong>
          <div style="display: grid; grid-template-columns: 1fr 1fr; gap: var(--sp-3);">
            <input class="input mono" id="newExtKey" placeholder="ext_key（如 chunk.tension_note）" required />
            <input class="input" id="newExtName" placeholder="显示名称（如 本片张力批注）" required />
            <select class="select" id="newExtTarget">
              <option value="chunk">chunk（切片级）</option>
              <option value="work">work（作品级）</option>
              <option value="entity">entity（人物级）</option>
            </select>
            <select class="select" id="newExtSlot">
              <option value="reader.margin.widgets">reader.margin.widgets（阅读页右侧栏）</option>
              <option value="reader.header.guide">reader.header.guide（阅读页导读区）</option>
              <option value="relation.inspector.panels">relation.inspector.panels（关系页详情栏）</option>
              <option value="person.tabs">person.tabs（人物页左栏）</option>
              <option value="settings.sections">settings.sections（设置页扩展区）</option>
            </select>
            <select class="select" id="newExtRenderer">
              <option value="key_value_cards">key_value_cards（键值卡片）</option>
              <option value="markdown">markdown（长文卡片）</option>
              <option value="media_gallery">media_gallery（音画画廊）</option>
              <option value="badge_list">badge_list（徽章列表）</option>
            </select>
          </div>
          <div style="display: flex; justify-content: flex-end;">
            <button type="submit" class="btn btn-primary btn-sm">注册扩展定义</button>
          </div>
        </form>

        <div class="readonly-row"><span>外部插件包目录（数据/plugins/）</span><span>2.4 仅冻结 manifest.json 权限白名单约定，未启用外部代码加载器</span></div>
        <div data-slot="settings.sections" data-target-kind="work" data-target-id="work_bailuyuan"></div>
      </div>
    `;
  }

  if (tabKey === "doctor") {
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div class="section-head">
          <div>
            <span class="section-eyebrow">ENVIRONMENT DOCTOR · 12 项启动与运行自检</span>
            <h2 class="section-title">本机便携环境健康报告</h2>
          </div>
          <div class="hero-badges-row">
            <button type="button" class="btn btn-outline btn-sm" id="btnRecheckAllDoctor">全部重测</button>
            <button type="button" class="btn btn-primary btn-sm" id="btnCopyDiagBundle">一键复制诊断包</button>
          </div>
        </div>

        <div class="doctor-grid">
          ${doctorItems
            .map(
              (d) => `
            <article class="doctor-item" data-state="${escapeHtml(d.state)}">
              <div class="section-head">
                <strong>${escapeHtml(d.name)}</strong>
                <div class="hero-badges-row">
                  <span class="badge ${d.state === "pass" ? "badge-gold" : d.state === "warn" ? "badge-amber" : ""}">
                    ${d.state === "pass" ? "正常" : d.state === "warn" ? "提示" : "未就绪"}
                  </span>
                  <button type="button" class="btn btn-plain btn-sm" style="height: 20px; padding: 0 var(--sp-1); font-size: var(--fs-micro);" data-recheck-one="${escapeHtml(d.key)}">重测</button>
                </div>
              </div>
              <div class="mono" style="font-size: var(--fs-xs); color: var(--text-main);">${escapeHtml(d.message)}</div>
              <div class="dim" style="font-size: var(--fs-xs);">${escapeHtml(d.user_hint)}</div>
            </article>
          `
            )
            .join("")}
          ${doctorItems.length === 0 ? `<div class="card-inset" style="color: var(--amber);">尚未取得环境自检结果，请点击“全部重测”。</div>` : ""}
        </div>
      </div>
    `;
  }

  if (tabKey === "backup") {
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div>
          <span class="section-eyebrow">SQLITE ONLINE HOT BACKUP · AC-27</span>
          <h2 class="section-title">数据目录与在线热备份</h2>
          <p class="section-sub">采用 SQLite Connection.backup() 在线热备份协议，任务运行中也可安全生成一致性副本，绝不裸拷 .db 文件。</p>
        </div>

        <div class="card-inset">
          <div class="readonly-row"><span>当前数据根目录</span><span class="mono">${escapeHtml(s.data_dir)}</span></div>
          <div class="readonly-row"><span>主数据库文件</span><span class="mono">${escapeHtml(s.data_dir)}\\chuanshu.db（WAL 模式）</span></div>
          <div class="readonly-row"><span>上次热备份时间</span><span class="mono">${escapeHtml(s.last_backup_at)}</span></div>
        </div>

        <div class="hero-badges-row">
          <button type="button" class="btn btn-primary" id="btnHotBackupNow">立即生成在线热备份</button>
          <button type="button" class="btn btn-outline" id="btnExportSettingsJson">导出当前设置 JSON</button>
        </div>
      </div>
    `;
  }

  if (tabKey === "oplog") {
    return `
      <div class="card" style="padding: var(--sp-5); display: flex; flex-direction: column; gap: var(--sp-4);">
        <div>
          <span class="section-eyebrow">OPERATION AUDIT & SNAPSHOT UNDO · AC-05</span>
          <h2 class="section-title">全馆写操作账本与无损撤销</h2>
        </div>

        <div style="display: flex; flex-direction: column; gap: var(--sp-2);">
          ${store.state.operationLog
            .map(
              (op) => `
            <div class="card-inset" style="display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap;">
              <div>
                <div class="hero-badges-row">
                  <span class="badge ${op.undone ? "" : "badge-gold"}">${op.undone ? "已回滚" : escapeHtml(op.source_layer)}</span>
                  <span class="mono dim" style="font-size: var(--fs-xs);">${escapeHtml(op.action_type)} · ${escapeHtml(op.created_at)}</span>
                </div>
                <div style="margin-top: var(--sp-1); font-size: var(--fs-sm);">${escapeHtml(op.summary)}</div>
              </div>
              ${
                op.can_undo && !op.undone
                  ? `<button type="button" class="btn btn-secondary btn-sm" data-settings-undo="${escapeHtml(op.op_id)}">撤销</button>`
                  : ""
              }
            </div>
          `
            )
            .join("")}
        </div>
      </div>
    `;
  }

  return `
    <div class="card" style="padding: var(--sp-6); display: flex; flex-direction: column; gap: var(--sp-4);">
      <div>
        <span class="section-eyebrow">CHUANSHU PORTABLE CODEX</span>
        <h2 class="section-title" style="font-size: var(--fs-h1);">穿书 · 本地流媒体典藏馆 v2.0.0</h2>
        <p class="section-sub">面向单卡 RTX 4060 Ti 16GB Windows 便携环境打造的本地小说精读、Two-Tap 热缓存解构、多幕人物谱系与角色视觉资产系统。</p>
      </div>
      <div class="card-inset">
        <div class="readonly-row"><span>当前架构版本</span><span class="mono">v2.0.0（Schema 2）</span></div>
        <div class="readonly-row"><span>开源许可协议</span><span class="mono">Apache-2.0</span></div>
        <div class="readonly-row"><span>前端构建依赖</span><span class="mono">零构建原生 ES Modules · 零外部 CDN · 本地思源宋体子集</span></div>
        <div class="readonly-row"><span>五棒里程碑验收覆盖</span><span class="mono">AC-01 ～ AC-32 全链路对齐</span></div>
      </div>
    </div>
  `;
}

function wireTabInteractions(container, tabKey) {
  const s = store.state.settings;
  const m = store.state.models || {};
  const localProfiles = Array.isArray(m?.local) ? m.local : [];

  if (tabKey === "models") {
    wireModelSwitchCard();
    container.querySelector("#btnStopLocalModel")?.addEventListener("click", () => {
      openConfirmModal({
        title: "关闭本地模型",
        desc: "只关闭由当前图书馆进程管理的本地模型。外部独立启动的模型服务不会被强制终止。",
        confirmLabel: "关闭模型",
        danger: true,
        onConfirm: async () => {
          const result = await api.stopLocalModel();
          showToast(result?.stopped ? "本地模型已关闭" : "当前模型由外部进程管理，请关闭对应模型窗口");
          renderSettingsPage(container, tabKey);
        },
      });
    });
    container.querySelector("#btnStartLocalModel")?.addEventListener("click", async () => {
      try {
        const result = await api.startLocalModel();
        showToast(result?.phase === "ready" || result?.phase === "starting" ? "本地模型启动请求已提交" : "本地模型已启动");
        renderSettingsPage(container, tabKey);
      } catch (err) {
        showToast(err?.user_hint || err?.message || "本地模型启动失败", { kind: "warn" });
      }
    });
    container.querySelector("#btnSaveBusinessModels")?.addEventListener("click", async () => {
      const nextBusiness = JSON.parse(JSON.stringify(m?.business_models || {}));
      container.querySelectorAll("[data-business-model]").forEach((sel) => {
        const key = sel.dataset.businessModel;
        if (!key || !nextBusiness[key] || typeof nextBusiness[key] !== "object") return;
        nextBusiness[key].model = sel.value;
      });
      try {
        await api.saveModelsConfig({ ...editableModelsConfig(m), business_models: nextBusiness });
        showToast("角色/阶段模型分配已保存，后续调用即时生效");
        renderSettingsPage(container, tabKey);
      } catch (err) {
        showToast(err?.user_hint || err?.message || "保存模型分配失败", { kind: "warn" });
      }
    });
    container.querySelectorAll("[data-save-local]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const name = btn.dataset.saveLocal;
        const profile = localProfiles.find((item) => item.name === name);
        const editor = container.querySelector(`[data-model-editor="${CSS.escape(name)}"]`);
        if (!profile || !editor) return;
        const read = (field) => editor.querySelector(`[data-model-field="${field}"]`)?.value ?? "";
        const nextProfile = {
          ...profile,
          model: read("model").trim(),
          context: Math.max(2048, Number(read("context") || 32768)),
          gpu_layers: Math.max(0, Number(read("gpu_layers") || 0)),
          n_cpu_moe: Math.max(0, Number(read("n_cpu_moe") || 0)),
          reasoning_off: read("reasoning_off") || "budget",
          enabled: read("enabled") === "true",
        };
        try {
          await api.saveModelsConfig({ ...editableModelsConfig(m), local: localProfiles.map((item) => (item.name === name ? nextProfile : item)) });
          showToast(`模型档案 ${name} 已保存`);
          renderSettingsPage(container, tabKey);
        } catch (err) {
          showToast(err?.user_hint || err?.message || "模型档案保存失败", { kind: "warn" });
        }
      });
    });
    container.querySelector("#btnAddLocalModel")?.addEventListener("click", async () => {
      const name = container.querySelector("#newLocalModelName")?.value.trim();
      const label = container.querySelector("#newLocalModelLabel")?.value.trim() || name;
      const modelPath = container.querySelector("#newLocalModelPath")?.value.trim();
      const context = Math.max(2048, Number(container.querySelector("#newLocalModelContext")?.value || 262144));
      const gpuLayers = Math.max(0, Number(container.querySelector("#newLocalModelGpuLayers")?.value || 99));
      const cpuMoe = Math.max(0, Number(container.querySelector("#newLocalModelCpuMoe")?.value || 0));
      const reasoningOff = container.querySelector("#newLocalModelReasoning")?.value || "budget";
      if (!name || !modelPath) {
        showToast("请填写档案名和 GGUF 路径", { kind: "warn" });
        return;
      }
      if (localProfiles.some((item) => item.name === name)) {
        showToast(`模型档案 ${name} 已存在`, { kind: "warn" });
        return;
      }
      try {
        await api.saveModelsConfig({
          ...editableModelsConfig(m),
          local: [...localProfiles, { name, label, model: modelPath, context, gpu_layers: gpuLayers, n_cpu_moe: cpuMoe, enabled: false, reasoning_off: reasoningOff }],
        });
        showToast(`模型档案 ${name} 已添加，请启用后设为当前`);
        renderSettingsPage(container, tabKey);
      } catch (err) {
        showToast(err?.user_hint || err?.message || "新增模型档案失败", { kind: "warn" });
      }
    });
    container.querySelectorAll("[data-test-local]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const name = btn.dataset.testLocal;
        const profile = localProfiles.find((item) => item.name === name);
        const editor = container.querySelector(`[data-model-editor="${CSS.escape(name)}"]`);
        let nextProfile = profile || { name };
        if (editor) {
          const read = (field) => editor.querySelector(`[data-model-field="${field}"]`)?.value ?? "";
          nextProfile = {
            ...nextProfile,
            model: read("model").trim(),
            context: Math.max(2048, Number(read("context") || 32768)),
            gpu_layers: Math.max(0, Number(read("gpu_layers") || 0)),
            n_cpu_moe: Math.max(0, Number(read("n_cpu_moe") || 0)),
            reasoning_off: read("reasoning_off") || "budget",
            enabled: read("enabled") === "true",
          };
        }
        try {
          const res = await api.validateLocalModel(name, nextProfile);
          if (res?.ok) {
            showToast(`本地档案 ${name} 校验通过：GGUF 存在，llama-server 可用`);
          } else {
            const reasonText = {
              unknown_model: "档案不存在",
              disabled_model: "档案仍处于停用状态",
              model_file_missing: `GGUF 文件不存在：${res?.path || ""}`,
              llama_server_missing: "未找到 llama-server.exe",
            }[res?.reason] || res?.reason || "校验失败";
            showToast(`本地档案 ${name} 校验未通过：${reasonText}`, { kind: "warn" });
          }
        } catch (err) {
          showToast(err?.user_hint || err?.message || "本地档案校验请求失败", { kind: "warn" });
        }
      });
    });
    container.querySelectorAll("[data-activate-local]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.dataset.activateLocal;
        if (next === m.active_local) return;
        if (_modelSwitchUi?.running) {
          showToast("上一次模型切换仍在进行，请稍候完成", { kind: "warn" });
          return;
        }
        openConfirmModal({
          title: `切换本地模型为 ${next}`,
          desc: "将平滑切换 llama-server 加载的模型权重，进行中的任务会在当前片完成后继续。切换过程会分步显示进度，失败会自动回滚原模型。",
          confirmLabel: "确认切换模型",
          onConfirm: async () => {
            const prevModel = runtimeModel || m.active_local || "";
            _modelSwitchUi = {
              target: next,
              previous: prevModel && prevModel !== next ? prevModel : "",
              stage: "validating",
              maxIdx: 0,
              message: `准备把本地模型切换为 ${next}（${MODEL_SWITCH_STEPS[0].label}）…`,
              failed: false,
              done: false,
              running: true,
            };
            renderSettingsPage(container, tabKey);
            try {
              const nextConfig = { ...editableModelsConfig(m), active_local: next };
              const saved = await api.saveModelsConfig(nextConfig);
              const runtime = saved?.runtime_switch || saved?.runtime;
              if (runtime?.ok && (runtime.phase === "ready" || runtime.phase === "starting")) {
                store.state.scheduler.active_model = next;
                _modelSwitchUi = {
                  ..._modelSwitchUi,
                  running: false,
                  done: true,
                  failed: false,
                  stage: "ready",
                  maxIdx: MODEL_SWITCH_STEPS.length - 1,
                  message: `已切换本地模型为 ${next}，服务已就绪`,
                };
                showToast(`已切换本地模型为 ${next}，服务正在加载或已就绪`);
              } else if (runtime?.phase === "blocked" && runtime?.stop?.reason === "foreign_process") {
                _modelSwitchUi = {
                  ..._modelSwitchUi,
                  running: false,
                  failed: true,
                  message: "配置已保存，但 18767 被外部 llama-server 占用",
                  detail: "请先关闭现有外部模型服务后，再回来重新切换。",
                };
                showToast(`配置已保存，但 18767 被外部 llama-server 占用，请先关闭现有模型服务后再切换`, { kind: "warn" });
              } else if (runtime?.ok) {
                _modelSwitchUi = {
                  ..._modelSwitchUi,
                  running: false,
                  done: true,
                  stage: "ready",
                  message: `模型配置已保存，运行态：${runtime.phase || "unknown"}`,
                };
                showToast(`模型配置已保存，运行态：${runtime.phase || "unknown"}`);
              } else {
                _modelSwitchUi = {
                  ..._modelSwitchUi,
                  running: false,
                  failed: true,
                  message: runtime?.detail || "模型配置已保存，但服务尚未就绪",
                  detail: "请运行环境自检确认 18767 状态。",
                };
                showToast(runtime?.detail || "模型配置已保存，但服务尚未就绪，请运行环境自检确认 18767 状态", { kind: "warn" });
              }
            } catch (err) {
              const hint = err?.user_hint || err?.message || "切换模型失败";
              const detail = err?.detail || "";
              _modelSwitchUi = {
                ..._modelSwitchUi,
                running: false,
                failed: true,
                message: hint,
                detail: detail ? `失败原因：${detail}` : "已自动恢复切换前的模型配置。",
              };
              showToast(hint, { kind: "warn" });
            }
            renderSettingsPage(container, tabKey);
          },
        });
      });
    });
    container.querySelector("#swCloudEnabled")?.addEventListener("click", async () => {
      const nextEnabled = !s.cloud_enabled;
      const nextUsage = !nextEnabled ? "off" : (s.cloud_usage === "off" ? "assistant" : s.cloud_usage);
      await api.saveSettings({ cloud_enabled: nextEnabled, cloud_usage: nextUsage });
      showToast(nextEnabled ? "已开启云端通道（默认每次调用前确认）" : "已关闭云端通道，恢复纯本地模式");
      renderSettingsPage(container, tabKey);
    });
    container.querySelector("#swCloudConfirm")?.addEventListener("click", async () => {
      await api.saveSettings({ cloud_confirm_before_send: !s.cloud_confirm_before_send });
      renderSettingsPage(container, tabKey);
    });
    container.querySelector("#selCloudUsage")?.addEventListener("change", async (ev) => {
      const nextUsage = ev.target.value;
      await api.saveSettings({ cloud_usage: nextUsage, cloud_enabled: nextUsage !== "off" });
      renderSettingsPage(container, tabKey);
    });
  }

  if (tabKey === "comfy") {
    container.querySelector("#btnTestComfy")?.addEventListener("click", async () => {
      const nextUrl = container.querySelector("#comfyUrlIn").value.trim() || "127.0.0.1:8188";
      store.state.comfy.base_url = nextUrl;
      const res = await api.testComfyConnection(nextUrl);
      store.state.comfy.last_test_note = res.note || `已探测 ${nextUrl}`;
      await api.saveComfyConfig(store.state.comfy);
      showToast(store.state.comfy.last_test_note);
      renderSettingsPage(container, tabKey);
    });
  }

  if (tabKey === "taxonomy") {
    if (!_tagAuditState) {
      api.getTagAudit().then((res) => {
        _tagAuditState = res;
        if (router.current.page === "settings") renderSettingsPage(container, "taxonomy");
      }).catch(() => {});
    }
    container.querySelector("#btnRefreshTagAudit")?.addEventListener("click", async () => {
      _tagAuditState = await api.getTagAudit();
      showToast("已刷新全馆标签健康度体检");
      renderSettingsPage(container, tabKey);
    });
    const runBatchAction = async (mode, label) => {
      _tagBatchUi = { running: true, headline: `正在执行：${label}…`, items: [] };
      renderSettingsPage(container, tabKey);
      try {
        const r = await api.batchRetagLibrary({ mode, batch_size: 10 });
        const summary = mode === "sanitize_only"
          ? `已按受控词表清洗全馆 ${r.total} 本书（修正野词/非标词 ${r.updated} 本，保护人工锁 ${r.human_skipped} 本）`
          : `三级漏斗完成 ${r.total} 本：L0高置信秒过 ${r.l0_fast_passed || 0} 本 · 书系继承 ${r.series_inherited || 0} 本 · L1模型精判 ${r.l1_llm_tagged || 0} 本（仅 ${r.llm_batch_calls || 0} 次打包调用）· 语义原型 ${r.l1_prototype_tagged || 0} 本 · 拦截生造词 ${r.rejected_neologisms_total || 0} 个`;
        _tagBatchUi = { running: false, headline: summary, elapsed_ms: r.elapsed_ms, items: r.items || [] };
        _tagAuditState = await api.getTagAudit();
        showToast(summary);
      } catch (err) {
        _tagBatchUi = { running: false, error: true, headline: err?.user_hint || err?.message || "批量打标失败" };
        showToast(_tagBatchUi.headline, { kind: "warn" });
      }
      renderSettingsPage(container, tabKey);
    };
    container.querySelector("#btnBatchSanitize")?.addEventListener("click", () => runBatchAction("sanitize_only", "全馆历史非标词归一与野词清洗"));
    container.querySelector("#btnBatchZeroVram")?.addEventListener("click", () => runBatchAction("zero_vram", "零显存 L0 规则 + 语义原型全馆极速重打标"));
    container.querySelector("#btnBatchMicroLlm")?.addEventListener("click", () => runBatchAction("micro_batch", "三级漏斗 L0 秒过 + 灰区 10本/包常驻模型 Micro-Batch 精判"));

    container.querySelector("#btnRunAliasGateTest")?.addEventListener("click", async () => {
      const val = container.querySelector("#inpTestAliasGate")?.value.trim();
      if (!val) return;
      _aliasTestResult = await api.normalizeTagInput(val);
      renderSettingsPage(container, tabKey);
    });

    container.querySelectorAll("[data-disable-tax]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const [dKey, opt] = btn.dataset.disableTax.split(":");
        const dim = store.state.taxonomy.dimensions.find((d) => d.key === dKey);
        if (dim) {
          dim.options = dim.options.filter((o) => o !== opt);
          dim.disabled = Array.from(new Set([...(dim.disabled || []), opt]));
          await api.saveTaxonomyConfig(store.state.taxonomy);
          _tagAuditState = await api.getTagAudit();
          showToast(`已停用「${opt}」，可点击上方“清洗历史野词”立即从全馆非人工锁书籍中剔除`);
          renderSettingsPage(container, tabKey);
        }
      });
    });

    container.querySelectorAll("[data-enable-tax]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const [dKey, opt] = btn.dataset.enableTax.split(":");
        const dim = store.state.taxonomy.dimensions.find((d) => d.key === dKey);
        if (dim) {
          dim.disabled = (dim.disabled || []).filter((o) => o !== opt);
          if (!dim.options.includes(opt)) dim.options.push(opt);
          await api.saveTaxonomyConfig(store.state.taxonomy);
          _tagAuditState = await api.getTagAudit();
          showToast(`已重新启用官方标签「${opt}」`);
          renderSettingsPage(container, tabKey);
        }
      });
    });

    container.querySelectorAll("[data-add-tax-btn]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const dKey = btn.dataset.addTaxBtn;
        const inp = container.querySelector(`[data-new-tax-in="${dKey}"]`);
        const val = (inp?.value || "").trim().slice(0, 14);
        if (!val) return;
        const dim = store.state.taxonomy.dimensions.find((d) => d.key === dKey);
        if (dim) {
          if (!dim.options.includes(val)) dim.options.push(val);
          dim.disabled = (dim.disabled || []).filter((o) => o !== val);
          await api.saveTaxonomyConfig(store.state.taxonomy);
          _tagAuditState = await api.getTagAudit();
          showToast(`已向「${dim.label}」正式扩容官方标准标签「${val}」`);
          renderSettingsPage(container, tabKey);
        }
      });
    });
  }

  if (tabKey === "params") {
    container.querySelectorAll("[data-stage-sw]").forEach((sw) => {
      sw.addEventListener("click", () => {
        const k = sw.dataset.stageSw;
        s.stage_switches[k] = !s.stage_switches[k];
        renderSettingsPage(container, tabKey);
      });
    });
    container.querySelector("#btnSaveCatalogRules")?.addEventListener("click", async () => {
      function readRules(selector, parseTarget) {
        const entries = new Map();
        for (const line of container.querySelector(selector).value.split(/\r?\n/)) {
          if (!line.trim()) continue;
          const separator = line.indexOf("=");
          const name = line.slice(0, separator).trim();
          const target = line.slice(separator + 1).trim();
          if (separator <= 0 || !name || !target || entries.has(name)) {
            throw new Error(`请检查这条规则：${line}`);
          }
          entries.set(name, parseTarget(target));
        }
        return Object.fromEntries(entries);
      }
      try {
        await api.saveCatalogRules({
          author_aliases: readRules("#catalogAuthorAliases", (value) => value),
          title_tags: readRules("#catalogTitleTags", (value) => value.split(/[、，,]/).map((tag) => tag.trim())),
        });
        showToast("编目规则已保存");
      } catch (error) {
        showToast(error.user_hint || error.message || "编目规则保存失败", { kind: "warn" });
      }
    });
    container.querySelector("#btnSaveParams")?.addEventListener("click", async () => {
      await api.saveSettings({
        autopilot_enabled: container.querySelector("#paramAutopilot").checked,
        chunk_target_chars: Number(container.querySelector("#paramChunkChars").value) || 38000,
        recap_auto_approve_threshold: Number(container.querySelector("#paramAutoApprove").value) || 0,
        temperature: Number(container.querySelector("#paramTemp").value) || 0.35,
        timeout_sec: Number(container.querySelector("#paramTimeout").value) || 180,
        stage_switches: s.stage_switches,
      });
      showToast("生成参数与自动确认阈值已写入数据库");
    });
  }

  if (tabKey === "ui") {
    container.querySelectorAll("[data-del-shelf-row]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const nextRows = s.shelf_rows.filter((r) => r !== btn.dataset.delShelfRow);
        await api.saveSettings({ shelf_rows: nextRows });
        showToast("已更新书架推荐轨标签");
        renderSettingsPage(container, tabKey);
      });
    });
    container.querySelector("#btnAddShelfRow")?.addEventListener("click", async () => {
      const val = container.querySelector("#newShelfRowIn").value.trim();
      if (val && !s.shelf_rows.includes(val)) {
        const nextRows = [...s.shelf_rows, val];
        await api.saveSettings({ shelf_rows: nextRows });
        showToast(`已将「${val}」加入书架首页推荐轨`);
        renderSettingsPage(container, tabKey);
      }
    });
  }

  if (tabKey === "assistants") {
    container.querySelectorAll("[data-perm-sw]").forEach((sw) => {
      sw.addEventListener("click", async () => {
        const k = sw.dataset.permSw;
        const nextPerms = { ...s.assistant_permissions, [k]: !s.assistant_permissions[k] };
        await api.saveSettings({ assistant_permissions: nextPerms });
        renderSettingsPage(container, tabKey);
      });
    });
    container.querySelector("#btnSaveAssistantNames")?.addEventListener("click", async () => {
      const nextNames = {
        steward: container.querySelector("#agentNameSteward").value.trim() || "总管助手",
        classifier: container.querySelector("#agentNameClassifier").value.trim() || "分类助手",
        writer: container.querySelector("#agentNameWriter").value.trim() || "写作助手",
        companion: container.querySelector("#agentNameCompanion").value.trim() || "阅读助手",
      };
      await api.saveSettings({ assistant_names: nextNames });
      showToast("助手工牌显示名已写入数据库，顶栏与抽屉已实时同步");
      renderSettingsPage(container, tabKey);
    });
  }

  if (tabKey === "prompts") {
    container.querySelectorAll("[data-keep-user-prompt]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const p = store.state.prompts.find((x) => x.key === btn.dataset.keepUserPrompt);
        if (p) {
          const ta = container.querySelector(`[data-prompt-edit="${p.key}"]`);
          const content = ta ? ta.value : p.user_content;
          p.user_content = content;
          p.has_official_update = false;
          await api.savePromptConfig({ key: p.key, content, adopt_official: false });
          showToast(`已保留并持久化你在 ${p.key} 上的自定义修改`);
          renderSettingsPage(container, tabKey);
        }
      });
    });
    container.querySelectorAll("[data-adopt-official-prompt]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const p = store.state.prompts.find((x) => x.key === btn.dataset.adoptOfficialPrompt);
        if (p) {
          p.user_content = p.official_new_content;
          p.user_modified = false;
          p.has_official_update = false;
          await api.savePromptConfig({ key: p.key, content: "", adopt_official: true });
          showToast(`已将 ${p.key} 升级为 v${p.builtin_version} 官方默认模板`);
          renderSettingsPage(container, tabKey);
        }
      });
    });
    container.querySelectorAll("[data-save-prompt]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const p = store.state.prompts.find((x) => x.key === btn.dataset.savePrompt);
        const ta = container.querySelector(`[data-prompt-edit="${btn.dataset.savePrompt}"]`);
        if (p && ta) {
          p.user_content = ta.value;
          p.user_modified = true;
          await api.savePromptConfig({ key: p.key, content: ta.value, adopt_official: false });
          showToast(`已另存为用户提示词 ${p.key}.user.md`);
          renderSettingsPage(container, tabKey);
        }
      });
    });
  }

  if (tabKey === "extensions") {
    container.querySelectorAll("[data-ext-toggle]").forEach((sw) => {
      sw.addEventListener("click", async () => {
        const def = store.state.extensionDefinitions.find((d) => d.ext_key === sw.dataset.extToggle);
        if (def) {
          def.enabled = !def.enabled;
          await api.toggleExtensionDefinition(def.ext_key);
          showToast(`${def.display_name} 已${def.enabled ? "启用" : "停用"}`);
          renderSettingsPage(container, tabKey);
        }
      });
    });

    container.querySelector("#registerExtForm")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const extKey = container.querySelector("#newExtKey").value.trim();
      const disp = container.querySelector("#newExtName").value.trim();
      const targetKind = container.querySelector("#newExtTarget").value;
      const uiSlot = container.querySelector("#newExtSlot").value;
      const uiRenderer = container.querySelector("#newExtRenderer").value;
      try {
        await api.registerExtensionDefinition({
          ext_key: extKey,
          display_name: disp,
          target_kind: targetKind,
          ui_slot: uiSlot,
          ui_renderer: uiRenderer,
        });
        showToast(`扩展 ${extKey} 已注册`);
        renderSettingsPage(container, tabKey);
      } catch (err) {
        showToast(err.message, { kind: "warn" });
      }
    });
  }

  if (tabKey === "doctor") {
    container.querySelectorAll("[data-recheck-one]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api.recheckDoctor(btn.dataset.recheckOne);
        const item = store.state.doctor.find((d) => d.key === btn.dataset.recheckOne);
        showToast(`单项复测完成：${item?.name || ""}（${item?.state === "pass" ? "正常" : "已刷新状态"}）`);
        renderSettingsPage(container, tabKey);
      });
    });
    container.querySelector("#btnRecheckAllDoctor")?.addEventListener("click", async () => {
      await api.recheckDoctor();
      showToast("12 项环境自检已从本机实时重新探活");
      renderSettingsPage(container, tabKey);
    });
    container.querySelector("#btnCopyDiagBundle")?.addEventListener("click", () => {
      const text = store.state.doctor.map((d) => `[${d.state.toUpperCase()}] ${d.name}: ${d.message}`).join("\n");
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).catch(() => {});
      }
      showToast("已复制 12 项脱敏环境诊断包（不含任何 API 密钥明文）");
    });
  }

  if (tabKey === "backup") {
    container.querySelector("#btnHotBackupNow")?.addEventListener("click", async () => {
      const b = await api.triggerHotBackup();
      showToast(`已生成 SQLite 在线热备份（${b.path ? b.path.split(/[\\/]/).pop() : "chuanshu_backup.db"}）`);
      renderSettingsPage(container, tabKey);
    });
    container.querySelector("#btnExportSettingsJson")?.addEventListener("click", () => {
      const blob = new Blob([JSON.stringify(store.state.settings, null, 2)], { type: "application/json" });
      const u = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = u;
      a.download = "chuanshu_v200_settings.json";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(() => URL.revokeObjectURL(u), 1000);
      showToast("已导出设置 JSON 文件");
    });
  }

  if (tabKey === "oplog") {
    container.querySelectorAll("[data-settings-undo]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const res = await api.undoOp(btn.dataset.settingsUndo);
        showToast(res.ok ? `已无损回滚：${res.summary}` : res.user_hint, { kind: res.ok ? "success" : "warn" });
        renderSettingsPage(container, tabKey);
      });
    });
  }
}
