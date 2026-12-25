/* ==========================================================================
   persons.js —— 穿书 V2.8「无数字人主舞台 · 公开身份与私下身份人设 · 动态爽感槽 · 角色互动」
   --------------------------------------------------------------------------
   产品与交互架构（V2.8 升级定版）：
   1. 公开身份与私下身份巨幕 Hero（Dual-Mask Spotlight）：
      - 顶部沉浸选角胶片轨（展示角色定位、暗线标记与 12B 灵魂唤醒状态）；
      - 右上角收纳工具簇：深夜烛火氛围、重塑本幕灵魂包、二级低调「语音通话舱」开关（默认关闭）；
      - 左栏「公开身份与私下身份撕裂卡」（点击一键揭开/掩上私密暗面）+「原著宿命 vs 本书魔改暴击条」；
      - 原味带动作迎客台词 + 四维口癖声纹胶囊（称呼演进 / 嘴硬句式 / 微动作破绽 / 死穴软肋）；
      - 纯 CPU 真实推导「四维动态爽感仪盘」（博弈拿捏度 / 防线破防值 / 掉马引爆风险 / 已读戏份热度）。
   2. 三段式主视图切换（默认聚焦爽感与互动，11 槽原画工坊收纳为独立二级页签）：
      - [默认] 公开身份与私下身份与微剧场：3 组零延迟剧情把柄试探按钮 + 小说级三段反馈（神态+口白+可偷听心声OS）
        + 内嵌自由文字追问续聊 + 按幕解锁私密手札/未发送备忘录 +「她眼中的众人」第一人称锐评 + 原句金印；
      - 分幕蜕变与实证纪传：跨幕身份态度演进轨（未读幕防剧透封印）+ 原著分期实证插槽（严格传入 spoilerCap）；
      - 视觉原画工坊 (X/11)：导演去修辞视觉设定词人工优先锁 + 4 槽宽银幕分幕剧照 + 7 槽立体设定原画集。
   ========================================================================== */

import { store } from "../core/store.js";
import { api } from "../core/api-client.js";
import { slots } from "../core/slot-registry.js";
import { router } from "../core/router.js";
import { showToast } from "../components/toast.js";
import { openAddPersonModal, openArtLightboxModal } from "../components/modals.js";
import { openAssistantDrawer } from "../components/assistant-drawer.js";
import { companionDock, EXPRESSIONS } from "../components/companion-dock.js";
import { digitalHumanStage } from "../components/digital-human-stage.js";
import { ZH_CN, escapeHtml } from "../i18n/zh-CN.js";

const WIDE_4_SLOTS = [
  { key: "theme", code: "KEYFRAME 00", label: "书级主题主视觉", sub: "16:9 宽银幕典藏母版", wide: true },
  { key: "act1", code: "ACT I", label: "第一幕概念空镜", sub: "开篇世界观氛围锚点", wide: true },
  { key: "act2", code: "ACT II", label: "第二幕概念空镜", sub: "中盘冲突升级剧照", wide: true },
  { key: "act3", code: "ACT III", label: "第三幕概念空镜", sub: "终局命运高潮空镜", wide: true },
];

const PORTRAIT_7_SLOTS = [
  { key: "portrait", code: "MASTER", label: "角色典藏主立绘", sub: "3:4 核心人物肖像", wide: false },
  { key: "slot01", code: "SHEET 01", label: "面部基准锚点", sub: "五官骨相与眼神特写", wide: false },
  { key: "slot02", code: "SHEET 02", label: "常服全身制式", sub: "头身比例与衣袍剪裁", wide: false },
  { key: "slot03", code: "SHEET 03", label: "室内近景神态", sub: "烛火/自然光影层次", wide: false },
  { key: "slot04", code: "SHEET 04", label: "四态微表情谱", sub: "平静/凝思/动容/警觉", wide: false },
  { key: "slot05", code: "SHEET 05", label: "衣料材质特写", sub: "织物纹理与岁月痕迹", wide: false },
  { key: "slot06", code: "SHEET 06", label: "随身器物道具", sub: "标志性信物与法宝细节", wide: false },
];

const RETAINED_11_SLOTS = [...WIDE_4_SLOTS, ...PORTRAIT_7_SLOTS];

const ROLE_TIER_CN = {
  protagonist: "灵魂主角",
  core: "核心群像",
  supporting: "关键配角",
  minor: "支线群像",
};

const ROLE_TIER_EYEBROW = {
  protagonist: "PROTAGONIST · 灵魂主角双面档案",
  core: "CORE ENSEMBLE · 核心群像双面档案",
  supporting: "SUPPORTING · 关键配角双面档案",
  minor: "CAMEO · 支线人物双面档案",
};

let activeEntityId = null;
let activeTimeSlice = "early";
let activeExpr = "平静";
let activeStudioTab = "theater"; // theater (默认首屏爽感与微剧场) | codex | studio
let nightCompanionMode = false;
let editingSpec = false;
let selectedSlotsForQueue = new Set(["portrait", "slot01"]);

// V2.8 无数字人交互状态
let secretMaskRevealed = new Set(); // entity_id -> 是否已撕开暗面伪装
let expandedOrbitPartner = new Map(); // entity_id -> 当前展开第一人称锐评的 partner_id
let activeEncounterByEntity = new Map(); // entity_id -> 当前激活微剧场条目
let encounterLogByEntity = new Map(); // entity_id -> Array<reaction>
let hiddenOsRevealed = new Set(); // entity_id -> 是否点开偷听心声 OS
let gaugeBoostByEntity = new Map(); // entity_id -> { defenses_broken: delta, exposure_risk: delta }

let _soulInFlight = new Set();
let _microTurnBusy = false;
let _artEnqueueBusy = false;
let _specSaveBusy = false;

function hasSlotAsset(slot, person, work) {
  if ((person.art_slots?.[slot.key] || []).length > 0) return true;
  if (slot.key === "portrait" && person.avatar_url) return true;
  if (slot.key === "theme" && (work?.backdrop_url || work?.cover_url)) return true;
  return false;
}

function fallbackGaugesForLegacy(person, orbitCount) {
  const hasSec = Boolean(person.mask?.has_secret);
  return [
    { key: "dominance_balance", title: "博弈拿捏度", display: hasSec ? "+76" : "+35", pct: hasSec ? 88 : 68, label: hasSec ? "主角占优拿捏" : "双向试探", trend: "实时推导" },
    { key: "defenses_broken", title: "心理防线破防值", display: hasSec ? "82%" : "36%", pct: hasSec ? 82 : 36, label: hasSec ? "口嫌体正动摇" : "体面维持", trend: "随幕演进" },
    { key: "exposure_risk", title: "掉马/修罗场引爆值", display: hasSec ? "88%" : "22%", pct: hasSec ? 88 : 22, label: hasSec ? "暗流高危" : "风平浪静", trend: `${orbitCount} 条羁绊` },
    { key: "narrative_heat", title: "已读戏份热度", display: "84", pct: 84, label: "核心焦点", trend: `第 ${(person.first_chunk_idx || 0) + 1} 片登场` },
  ];
}

function renderArtSlotCard(slot, person, work) {
  const versions = person.art_slots?.[slot.key] || [];
  const activeVer = versions.find((v) => v.is_active) || versions[0] || null;
  const presetUrl = !activeVer
    ? slot.key === "portrait"
      ? person.avatar_url || ""
      : slot.key === "theme"
      ? work?.backdrop_url || work?.cover_url || ""
      : ""
    : "";
  const imgUrl = activeVer?.blob_url || presetUrl;
  const checked = selectedSlotsForQueue.has(slot.key);

  return `
    <article class="studio-slot-card ${slot.wide ? "is-wide" : "is-portrait"} ${checked ? "is-selected" : ""} ${imgUrl ? "is-ready" : "is-empty"}">
      <div class="studio-slot-media" data-open-lightbox="${escapeHtml(slot.key)}" data-slot-label="${escapeHtml(slot.label)}">
        ${
          imgUrl
            ? `<img src="${escapeHtml(imgUrl)}" alt="${escapeHtml(person.name)} · ${escapeHtml(slot.label)}" loading="lazy" />`
            : `<div class="studio-slot-placeholder">
                 <span class="studio-reticle-icon"><i data-lucide="sparkles" class="ico-20"></i></span>
                 <strong class="serif" style="color: var(--gold-light);">${escapeHtml(slot.label)}</strong>
                 <span class="dim">${escapeHtml(slot.sub)}</span>
               </div>`
        }
        <div class="studio-slot-topbadges">
          <span class="studio-code-pill mono">${escapeHtml(slot.code)}</span>
          ${
            versions.length > 0
              ? `<span class="badge badge-gold mono">v${activeVer.version_no}${versions.length > 1 ? `/${versions.length}` : ""}</span>`
              : presetUrl
              ? `<span class="badge badge-gold mono">典藏母版</span>`
              : `<span class="badge mono">待生成</span>`
          }
        </div>
        <div class="studio-slot-hoverbar">
          ${imgUrl ? `<button type="button" class="btn btn-secondary btn-sm" data-open-lightbox="${escapeHtml(slot.key)}" data-slot-label="${escapeHtml(slot.label)}">${versions.length > 1 ? "版本 / 放大" : "高清预览"}</button>` : ""}
          <button type="button" class="btn btn-cinema-gold btn-sm" data-redraw-one="${escapeHtml(slot.key)}">
            刷设定词
          </button>
        </div>
      </div>

      <div class="studio-slot-meta">
        <label class="studio-slot-check">
          <input type="checkbox" ${checked ? "checked" : ""} data-check-slot="${escapeHtml(slot.key)}" />
          <div>
            <div class="studio-slot-title serif">${escapeHtml(slot.label)}</div>
            <div class="studio-slot-sub dim">${escapeHtml(slot.sub)}</div>
          </div>
        </label>
        <button type="button" class="studio-mini-redraw mono" data-redraw-one="${escapeHtml(slot.key)}" title="重抽外貌设定">
          重抽
        </button>
      </div>
    </article>
  `;
}

export function renderPersonsPage(container, workId, query = {}) {
  container.className = "page-shell is-book-page";
  const work = store.getWork(workId);
  const list = api.getPersons(workId);
  const isFullPreview = api.hasPersonPreview(workId);
  const wirePreviewToggle = () => {
    container.querySelector("#btnToggleSpoilerPreview")?.addEventListener("click", async (event) => {
      if (_microTurnBusy || _soulInFlight.size) return;
      const route = router.current;
      const button = event.currentTarget;
      button.disabled = true;
      try {
        await api.setPersonPreview(workId, !isFullPreview);
        if (router.current === route && button.isConnected) renderPersonsPage(container, workId, query);
      } catch (error) {
        showToast(error.user_hint || error.message, { kind: "warn" });
      } finally {
        button.disabled = false;
      }
    });
  };

  if (!work || list.length === 0) {
    container.innerHTML = `
      <div class="persons-wrap">
        <div class="empty card">
          <span class="empty-icon"><i data-lucide="users" class="ico-24"></i></span>
          <h2 class="empty-title">${escapeHtml(ZH_CN.empty.noDossierTitle)}</h2>
          <p class="empty-desc">确认至少一片故事脉络后即可生成双面角色档案与角色互动，也可手动添加角色建档</p>
          <div class="hero-badges-row">
            <button type="button" class="btn btn-primary" id="btnEnqueueDossier">立即生成人物双面档案</button>
            <button type="button" class="btn btn-secondary" id="btnEmptyAddPerson">+ 添加角色</button>
            ${work && api.liveAvailable ? `<button type="button" class="btn btn-outline" id="btnToggleSpoilerPreview">${isFullPreview ? "返回已读范围" : "预览已确认全幕（含剧透）"}</button>` : ""}
          </div>
        </div>
      </div>
    `;
    container.querySelector("#btnEnqueueDossier")?.addEventListener("click", async (ev) => {
      const btn = ev.currentTarget;
      if (btn.disabled) return;
      btn.disabled = true;
      try {
        await api.enqueueTask({ work_id: workId, stage_key: "dossier" });
        showToast("已排入人物档案任务");
        router.go("#/tasks");
      } catch (err) {
        showToast(err.user_hint || err.message, { kind: "warn" });
      } finally {
        btn.disabled = false;
      }
    });
    container.querySelector("#btnEmptyAddPerson")?.addEventListener("click", () => {
      openAddPersonModal(workId, (newId) => {
        activeEntityId = newId;
        renderPersonsPage(container, workId);
      });
    });
    wirePreviewToggle();
    if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
    return;
  }

  if (query.entity && list.some((p) => p.entity_id === query.entity)) {
    activeEntityId = query.entity;
  }
  if (!activeEntityId || !list.some((p) => p.entity_id === activeEntityId)) {
    activeEntityId = list[0].entity_id;
  }

  const person = list.find((p) => p.entity_id === activeEntityId) || list[0];
  const readingCap = store.state.structures[workId]?.reading_state?.last_chunk_idx ?? 0;
  const maxApproved = typeof person.max_approved_chunk === "number" ? person.max_approved_chunk : readingCap;
  const spoilerCap = person.spoiler_cap_chunk ?? (isFullPreview ? maxApproved : readingCap);
  const interactionKey = `${workId}:${person.entity_id}:${spoilerCap}:${isFullPreview}`;

  const filledSlotCount = RETAINED_11_SLOTS.filter((s) => hasSlotAsset(s, person, work)).length;
  const mainPortraitUrl =
    person.art_slots?.portrait?.find((v) => v.is_active)?.blob_url ||
    person.avatar_url ||
    "";
  const heroBackdropUrl =
    person.art_slots?.theme?.find((v) => v.is_active)?.blob_url ||
    work.backdrop_url ||
    work.cover_url ||
    mainPortraitUrl;

  const bond = companionDock.getBondInfo(person.entity_id);
  const orbitViews = Array.isArray(person.orbit_views) ? person.orbit_views : [];
  const rawGauges = Array.isArray(person.thrill_gauges) && person.thrill_gauges.length
    ? person.thrill_gauges
    : fallbackGaugesForLegacy(person, orbitViews.length);
  const boost = gaugeBoostByEntity.get(interactionKey) || { defenses_broken: 0, exposure_risk: 0 };
  const gauges = rawGauges.map((g) => {
    const delta = Number(boost[g.key] || 0);
    if (!delta) return { ...g, liveDelta: 0 };
    const nextPct = Math.max(5, Math.min(99, Number(g.pct || 50) + delta));
    return {
      ...g,
      pct: nextPct,
      display: String(g.display || "").endsWith("%") ? `${nextPct}%` : g.display,
      liveDelta: delta,
    };
  });

  const cleanAliases = (person.aliases || []).filter((a) => a && a !== person.faction && a !== person.name).slice(0, 4);
  const mask = person.mask || {
    public_persona: person.brief || `《${work.title}》核心人物`,
    secret_persona: "",
    has_secret: false,
    status_stamp: ROLE_TIER_CN[person.role_tier] || "馆藏角色",
  };
  const isMaskRevealed = mask.has_secret && secretMaskRevealed.has(person.entity_id);
  const canonDiff = person.canon_diff || { is_fanwork_twist: false, canon_baseline: "", book_twist: "" };
  const voicePrint = person.voice_print || {
    address_evolution: ["初见称呼", "当前称呼"],
    catchphrase: "贴合身份立场的说话腔调",
    micro_teller: "情绪波动时的细微神态动作",
    soft_spot: "眼下极力守护的底牌或软肋",
  };
  const shuraBadges = Array.isArray(person.shura_badges) ? person.shura_badges : [];
  const signatureQuotes = Array.isArray(person.signature_quotes) ? person.signature_quotes : [];
  const anchorProps = Array.isArray(person.anchor_props) ? person.anchor_props : [];
  const actTimeline = Array.isArray(person.act_timeline) ? person.act_timeline : [];
  const secretDiaries = Array.isArray(person.secret_diaries) ? person.secret_diaries : [];
  const microEncounters = Array.isArray(person.micro_encounters) ? person.micro_encounters : [];

  const soulFlightKey = `${workId}:${person.entity_id}:${spoilerCap}`;
  const isSoulLoading = _soulInFlight.has(soulFlightKey);
  const curEncounter = activeEncounterByEntity.get(interactionKey) || microEncounters[0] || null;
  const encounterLogs = encounterLogByEntity.get(interactionKey) || [];
  const osOpen = hiddenOsRevealed.has(interactionKey);
  const activeOrbitPartnerId = expandedOrbitPartner.get(person.entity_id) || (orbitViews[0]?.partner_id || "");

  container.innerHTML = `
    <div class="cinema-persona-page ${nightCompanionMode ? "is-night-sanctuary" : ""}">
      <!-- =================================================================
           1. 公开身份与私下身份角色巨幕 Hero (Dual-Mask Spotlight · 无数字人干扰主舞台)
           ================================================================= -->
      <section class="cinema-persona-hero" aria-label="角色公开身份与私下身份主视觉">
        <div class="cinema-hero-backdrop">
          ${heroBackdropUrl ? `<img src="${escapeHtml(heroBackdropUrl)}" alt="" class="cinema-hero-bg-img" />` : ""}
          <div class="cinema-hero-aura"></div>
          <div class="cinema-hero-scrim"></div>
        </div>

        <div class="cinema-hero-inner">
          <!-- 顶部栏：左侧选角胶片轨 + 右上角低调工具簇（数字人收纳为右上角二级按钮，默认关闭） -->
          <div class="v28-hero-topbar">
            <nav class="cinema-cast-rail no-scrollbar" aria-label="登场人物选角轨">
              ${list
                .map((p) => {
                  const isCur = p.entity_id === person.entity_id;
                  const pHasSec = Boolean(p.mask?.has_secret);
                  const pSoulReady = p.soul_state === "ready";
                  return `
                    <button type="button" class="cinema-cast-pill ${isCur ? "is-active" : ""}" data-pick-person="${escapeHtml(p.entity_id)}">
                      ${
                        p.avatar_url
                          ? `<img class="cinema-cast-avatar" src="${escapeHtml(p.avatar_url)}" alt="${escapeHtml(p.name)}" />`
                          : `<span class="cinema-cast-avatar serif">${escapeHtml(p.name.slice(0, 1))}</span>`
                      }
                      <div class="cinema-cast-meta">
                        <span class="serif cinema-cast-name">${escapeHtml(p.name)}</span>
                        <span class="cinema-cast-tier">
                          ${escapeHtml(ROLE_TIER_CN[p.role_tier] || "角色")}${pHasSec ? " · 暗线" : ""}${pSoulReady ? " · 已唤醒" : ""}
                        </span>
                      </div>
                    </button>
                  `;
                })
                .join("")}

              <button type="button" class="cinema-cast-add" id="btnAddPerson">
                <i data-lucide="user-plus" class="ico-16"></i>
                <span>新增角色</span>
              </button>
            </nav>

            <div class="v28-utility-cluster">
              <button type="button" class="btn btn-outline btn-sm" id="btnRefreshSoulPack" ${isSoulLoading ? "disabled" : ""} title="调用本地 12B 重新合成当前幕灵魂手札与角色互动">
                <i data-lucide="sparkles" class="ico-14"></i>
                <span>${isSoulLoading ? "正在生成人物手记…" : person.soul_state === "ready" ? "重新生成人物手记" : "生成人物手记"}</span>
              </button>
              <button type="button" class="btn btn-outline btn-sm ${nightCompanionMode ? "is-night-active" : ""}" id="btnToggleNightSanctuary">
                <i data-lucide="moon" class="ico-14"></i>
                <span>${nightCompanionMode ? "退出守夜" : "烛火氛围"}</span>
              </button>
              <button type="button" class="btn btn-plain btn-sm v28-dh-secondary-btn" id="btnSecondaryDigitalHuman" title="可选实验功能：打开实时语音通话舱（默认关闭）">
                <i data-lucide="headphones" class="ico-14"></i>
                <span>语音舱</span>
              </button>
            </div>
          </div>

          <!-- 左右非对称双面主舞台 -->
          <div class="cinema-hero-grid">
            <div class="cinema-hero-copy">
              <div class="hero-badges-row">
                <span class="cinema-eyebrow mono">${escapeHtml(ROLE_TIER_EYEBROW[person.role_tier] || "CHARACTER CODEX · 双面人物志")}</span>
                <span class="badge badge-gold">${escapeHtml(mask.status_stamp || "核心焦点")}</span>
                ${shuraBadges.map((sb) => `<span class="badge badge-amber">${escapeHtml(sb)}</span>`).join("")}
                ${
                  isSoulLoading
                    ? `<span class="cinema-llm-pill mono is-online">正在从已读原句唤醒第 ${person.active_act_no || 1} 幕灵魂手札…</span>`
                    : person.soul_state === "ready"
                    ? `<span class="cinema-llm-pill mono is-online">第 ${person.active_act_no || 1} 幕 12B 灵魂包已就绪</span>`
                    : `<span class="cinema-llm-pill mono">CPU 实证引擎零延迟就绪</span>`
                }
              </div>

              <div class="cinema-title-block">
                <h1 class="serif cinema-char-title">${escapeHtml(person.name)}</h1>
                <span class="author-seal">${escapeHtml(person.faction || work.title)}</span>
                <span class="badge mono">第 ${(person.first_chunk_idx || 0) + 1} 片初登场</span>
                ${person.universe_name ? `<span class="badge badge-purple">${escapeHtml(person.universe_name)}</span>` : ""}
                ${cleanAliases.map((a) => `<span class="badge">又名 · ${escapeHtml(a)}</span>`).join("")}
              </div>

              <!-- 第一层核心爽点：公开身份与私下身份撕裂人设盒 (Public Mask vs Secret Persona) -->
              <div class="v28-mask-card ${isMaskRevealed ? "is-torn-open" : ""} ${mask.has_secret ? "has-secret" : ""}">
                <div class="v28-mask-layer is-public">
                  <div class="v28-mask-head">
                    <span class="badge badge-gold">台面体面身份</span>
                    ${
                      mask.has_secret
                        ? `<button type="button" class="v28-tear-btn" id="btnToggleSecretMask">
                             <i data-lucide="${isMaskRevealed ? "eye-off" : "flame"}" class="ico-14"></i>
                             <span>${isMaskRevealed ? "掩回体面伪装" : "撕开暗面隐情"}</span>
                           </button>`
                        : `<span class="mono dim">表里合一 · 正线推进</span>`
                    }
                  </div>
                  <p class="serif v28-mask-maintext">${escapeHtml(mask.public_persona)}</p>
                </div>

                ${
                  mask.has_secret
                    ? `<div class="v28-mask-layer is-secret ${isMaskRevealed ? "is-visible" : "is-sealed"}" id="secretMaskPanel">
                         <div class="v28-mask-head">
                           <span class="badge badge-amber">私下破防 / 地下实情</span>
                           <span class="mono dim">防剧透锁定至第 ${spoilerCap + 1} 片</span>
                         </div>
                         <p class="serif v28-secret-text">
                           ${
                             isMaskRevealed
                               ? escapeHtml(mask.secret_persona)
                               : "检测到强烈的表里身份反差与地下暗线——点击右上角「撕开暗面隐情」揭露真相"
                           }
                         </p>
                       </div>`
                    : ""
                }
              </div>

              <!-- 同人熟人魔改 vs 原著宿命并排暴击条（覆盖书库近 60% 同人/诸天/四合院/影视作品） -->
              ${
                canonDiff.is_fanwork_twist
                  ? `<div class="v28-canon-diff-strip">
                       <div class="v28-canon-col">
                         <span class="mono dim">原著固有宿命</span>
                         <p>${escapeHtml(canonDiff.canon_baseline)}</p>
                       </div>
                       <div class="v28-canon-arrow mono">⚡ 截胡改命</div>
                       <div class="v28-canon-col is-twist">
                         <span class="mono" style="color: var(--gold-light);">本书魔改现状</span>
                         <p>${escapeHtml(canonDiff.book_twist)}</p>
                       </div>
                     </div>`
                  : ""
              }

              <!-- 原味迎面台词 + 四维声纹口癖锚点 -->
              <blockquote class="serif cinema-pull-quote">
                ${escapeHtml(person.greeting || person.brief || `愿在这卷《${work.title}》的风云里与你共局。`)}
              </blockquote>

              <div class="v28-voiceprint-grid">
                <div class="v28-vp-pill">
                  <span class="dim">称呼变化</span>
                  <strong>${escapeHtml((voicePrint.address_evolution || []).join(" → "))}</strong>
                </div>
                <div class="v28-vp-pill">
                  <span class="dim">说话腔调</span>
                  <strong>${escapeHtml(voicePrint.catchphrase || "")}</strong>
                </div>
                <div class="v28-vp-pill">
                  <span class="dim">破绽微动作</span>
                  <strong>${escapeHtml(voicePrint.micro_teller || "")}</strong>
                </div>
                <div class="v28-vp-pill">
                  <span class="dim">死穴软肋</span>
                  <strong>${escapeHtml(voicePrint.soft_spot || "")}</strong>
                </div>
              </div>

              <!-- 第二层核心爽点：纯 CPU 真实推导四维动态爽感仪盘 + 灵犀羁绊 -->
              <div class="cinema-telemetry-strip">
                <div class="cinema-bond-box">
                  <div class="section-head">
                    <span class="serif" style="color: var(--gold-light); font-weight: 700;">在场共鸣 Lv.${bond.level} · ${escapeHtml(bond.title)}</span>
                    <span class="mono dim">默契值 ${bond.pts} · 已解锁第 ${person.active_act_no || 1}/${person.total_acts || 1} 幕</span>
                  </div>
                  <div class="persona-meter-track">
                    <div class="persona-meter-fill is-gold" style="width: ${bond.pct}%;"></div>
                  </div>
                </div>

                <div class="cinema-arc-grid">
                  ${gauges
                    .map(
                      (g) => `
                    <div class="cinema-arc-cell">
                      <div class="section-head">
                        <span class="dim">${escapeHtml(g.title)}</span>
                        <span class="mono" style="color: var(--gold-light);">
                          ${escapeHtml(g.display)}
                          ${g.liveDelta ? `<em class="v28-gauge-delta">+${g.liveDelta}</em>` : ""}
                        </span>
                      </div>
                      <div class="persona-meter-track">
                        <div class="persona-meter-fill" style="width: ${g.pct}%;"></div>
                      </div>
                      <div class="v28-gauge-sub">
                        <span>${escapeHtml(g.label || "")}</span>
                        <span class="mono dim">${escapeHtml(g.trend || "")}</span>
                      </div>
                    </div>
                  `
                    )
                    .join("")}
                </div>
              </div>
            </div>

            <!-- 右栏：纯粹立绘展台（点击立绘放大鉴赏原画，不再劫持跳转语音舱） -->
            <div class="cinema-portrait-pedestal">
              <div class="cinema-portrait-card" id="heroPortraitInspect" data-expr="${escapeHtml(activeExpr)}" title="点击高清鉴赏角色主立绘">
                <div class="cinema-portrait-glow"></div>
                ${
                  mainPortraitUrl
                    ? `<img class="cinema-portrait-img" src="${escapeHtml(mainPortraitUrl)}" alt="${escapeHtml(person.name)}典藏主立绘" />`
                    : `<div class="cinema-portrait-fallback serif">${escapeHtml(person.name.slice(0, 1))}</div>`
                }
                <div class="cinema-portrait-overlay-cta">
                  <span class="cinema-live-badge mono">
                    <span>神态：${escapeHtml(activeExpr)} · 点击查看原画母版</span>
                  </span>
                </div>
              </div>

              <div class="cinema-expr-bar" role="group" aria-label="角色神态预览">
                ${EXPRESSIONS.map(
                  (ex) => `<button type="button" class="cinema-expr-pill ${activeExpr === ex ? "is-active" : ""}" data-expr="${ex}">${ex}</button>`
                ).join("")}
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- =================================================================
           2. 三段式视图导航栏 + 阅读进度保护 / 全幕预览一键切换
           ================================================================= -->
      <div class="cinema-subnav-wrap">
        <div class="cinema-subnav-bar">
          <div class="segmented">
            <button type="button" class="seg-btn ${activeStudioTab === "theater" ? "is-active" : ""}" data-studio-tab="theater">
              公开身份与私下身份与微剧场
            </button>
            <button type="button" class="seg-btn ${activeStudioTab === "codex" ? "is-active" : ""}" data-studio-tab="codex">
              分幕蜕变与实证纪传
            </button>
            <button type="button" class="seg-btn ${activeStudioTab === "studio" ? "is-active" : ""}" data-studio-tab="studio">
              视觉原画工坊 (${filledSlotCount}/11)
            </button>
          </div>

          <div class="hero-badges-row mono dim" style="font-size: var(--fs-xs);">
            <span>${isFullPreview ? `全幕预览：已解锁至第 ${spoilerCap + 1} 片` : `阅读进度保护：锁至已读第 ${spoilerCap + 1} 片`}</span>
            ${
              maxApproved > readingCap
                ? `<button type="button" class="btn btn-outline btn-sm" id="btnToggleSpoilerPreview">
                     ${isFullPreview ? `切回阅读防剧透（第 ${readingCap + 1} 片）` : `预览全部已确认幕（至第 ${maxApproved + 1} 片）`}
                   </button>`
                : ""
            }
          </div>
        </div>
      </div>

      <div class="cinema-main-body">
        <!-- ===============================================================
             3A. 默认首屏：情境试探微剧场 + 私密手札 + 她眼中的众人 + 原句金印
             =============================================================== -->
        ${
          activeStudioTab === "theater"
            ? `
          <section class="cinema-codex-zone" aria-label="在场角色互动与主观羁绊">
            <div class="cinema-codex-bento">
              <!-- 左 7 列：零延迟情境试探微剧场 + 私密心声手札 -->
              <div class="cinema-dossier-col v28-stack-col">
                <article class="cinema-glass-panel is-gold-accent">
                  <div class="section-head">
                    <div>
                      <span class="section-eyebrow">INTERACTIVE NOVEL MICRO-THEATER · 在场情境试探</span>
                      <h3 class="serif" style="font-size: var(--fs-h2); color: var(--gold-light);">戳破伪装 · 动作与话语试探微剧场</h3>
                    </div>
                    <span class="badge badge-gold mono">零延迟秒回 · 防剧透第 ${spoilerCap + 1} 片</span>
                  </div>

                  <p class="dim" style="font-size: var(--fs-sm); margin-top: var(--sp-2);">
                    选择一个紧扣当前幕把柄的动作试探「${escapeHtml(person.name)}」，或在下方自由输入你的举动，观察她的微表情破绽并偷听潜台词心声：
                  </p>

                  <div class="v28-probe-chips">
                    ${microEncounters
                      .map((me, idx) => {
                        const isPicked = curEncounter && curEncounter.key === me.key;
                        return `
                          <button type="button" class="v28-probe-btn ${isPicked ? "is-active" : ""}" data-pick-encounter="${idx}">
                            <span class="mono v28-probe-num">0${idx + 1}</span>
                            <span>${escapeHtml(me.trigger_label)}</span>
                          </button>
                        `;
                      })
                      .join("")}
                  </div>

                  ${
                    curEncounter
                      ? `
                    <div class="v28-stage-box">
                      <div class="v28-stage-trigger mono dim">
                        你的试探：${escapeHtml(curEncounter.trigger_label)}
                      </div>
                      <p class="v28-stage-action">${escapeHtml(curEncounter.action_desc)}</p>
                      <blockquote class="serif v28-stage-spoken">${escapeHtml(curEncounter.spoken_line)}</blockquote>

                      <div class="v28-stage-os-wrap ${osOpen ? "is-open" : ""}">
                        <div class="section-head">
                          <button type="button" class="btn btn-outline btn-sm" id="btnToggleInnerOs">
                            <i data-lucide="${osOpen ? "unlock" : "ear"}" class="ico-14"></i>
                            <span>${osOpen ? "已窃听内心潜台词 OS" : "点击偷听她此刻真实心声 OS"}</span>
                          </button>
                          <div class="hero-badges-row mono" style="font-size: var(--fs-xs);">
                            <span class="badge badge-amber">破防 +${curEncounter.gauge_delta?.defenses_broken || 6}</span>
                            <span class="badge">掉马风险 +${curEncounter.gauge_delta?.exposure_risk || 4}</span>
                          </div>
                        </div>
                        ${
                          osOpen
                            ? `<p class="serif v28-stage-os-text">【内心 OS：${escapeHtml(curEncounter.inner_os)}】</p>`
                            : ""
                        }
                      </div>
                    </div>
                  `
                      : ""
                  }

                  ${
                    encounterLogs.length > 0
                      ? `<div class="v28-history-stack">
                           <div class="mono dim" style="font-size: var(--fs-xs);">刚才的连续交锋记录（${encounterLogs.length} 回合）：</div>
                           ${encounterLogs
                             .slice(-3)
                             .map(
                               (item) => `
                             <div class="v28-history-item">
                               <div class="mono dim" style="font-size: var(--fs-xs);">你：${escapeHtml(item.trigger_label)}</div>
                               <div class="v28-history-action">${escapeHtml(item.action_desc)}</div>
                               <div class="serif" style="color: var(--gold-light);">${escapeHtml(item.spoken_line)}</div>
                               <div class="v28-history-os">【内心 OS：${escapeHtml(item.inner_os)}】</div>
                             </div>
                           `
                             )
                             .join("")}
                         </div>`
                      : ""
                  }

                  <!-- 内嵌式小说风自由追问输入栏（复用常驻 12B，无需任何数字人语音） -->
                  <div class="v28-free-turn-bar">
                    <input
                      type="text"
                      class="input"
                      id="microTurnInput"
                      maxlength="160"
                      placeholder="顺着刚才的话输入你的动作或台词继续试探她（回车发送）…"
                      ${_microTurnBusy ? "disabled" : ""}
                    />
                    <button type="button" class="btn btn-cinema-gold" id="btnSendMicroTurn" ${_microTurnBusy ? "disabled" : ""}>
                      <span>${_microTurnBusy ? "推演反应中…" : "试探她"}</span>
                    </button>
                  </div>
                </article>

                <!-- 私密心声手札 / 未发送备忘录（按幕解锁） -->
                <article class="cinema-glass-panel">
                  <div class="section-head">
                    <div>
                      <span class="section-eyebrow">SECRET DIARY &amp; UNSENT MEMOS · 私密手札</span>
                      <h3 class="serif" style="font-size: var(--fs-h3); color: var(--gold-light);">${escapeHtml(person.name)} · 藏匿手札与未发送心声</h3>
                    </div>
                    <span class="badge mono">随确认幕次掉落</span>
                  </div>

                  <div class="v28-diary-list">
                    ${secretDiaries
                      .map((d) =>
                        d.locked
                          ? `
                        <div class="v28-diary-item is-locked">
                          <div class="hero-badges-row">
                            <i data-lucide="lock" class="ico-14"></i>
                            <strong class="serif dim">${escapeHtml(d.carrier_title)}</strong>
                          </div>
                          <p class="mono dim" style="font-size: var(--fs-xs); margin-top: var(--sp-1);">${escapeHtml(d.unlock_hint)}</p>
                        </div>
                      `
                          : `
                        <div class="v28-diary-item">
                          <div class="section-head">
                            <strong class="serif" style="color: var(--gold-light);">${escapeHtml(d.carrier_title)}</strong>
                            <span class="badge badge-gold mono">第 ${d.act_no} 幕</span>
                          </div>
                          <p class="serif v28-diary-prose">“${escapeHtml(d.content)}”</p>
                        </div>
                      `
                      )
                      .join("")}
                  </div>
                </article>
              </div>

              <!-- 右 5 列：她眼中的众人（明暗双轨+第一人称锐评）+ 原句声纹金印 + 随身把柄器物 -->
              <div class="cinema-orbit-col v28-stack-col">
                <article class="cinema-glass-panel">
                  <div class="section-head">
                    <div>
                      <span class="section-eyebrow">SUBJECTIVE RELATIONAL LENS</span>
                      <h3 class="serif" style="font-size: var(--fs-h3); color: var(--gold-light);">她眼中的众人 · 明暗关系与私下锐评（${orbitViews.length}）</h3>
                    </div>
                    <button type="button" class="btn btn-plain btn-sm" id="btnGoRelationsGraph">
                      <span>全书爽点图谱</span>
                      <i data-lucide="arrow-up-right" class="ico-14"></i>
                    </button>
                  </div>

                  ${
                    orbitViews.length > 0
                      ? `<div class="cinema-rel-list">
                          ${orbitViews
                            .map((r) => {
                              const isExp = activeOrbitPartnerId === r.partner_id;
                              return `
                                <div class="v28-orbit-card ${isExp ? "is-expanded" : ""}">
                                  <div class="v28-orbit-row" data-toggle-orbit="${escapeHtml(r.partner_id)}">
                                    ${
                                      r.partner_avatar
                                        ? `<img src="${escapeHtml(r.partner_avatar)}" alt="${escapeHtml(r.partner_name)}" class="cinema-rel-avatar" />`
                                        : `<span class="cinema-rel-avatar serif">${escapeHtml(r.partner_name.slice(0, 1))}</span>`
                                    }
                                    <div class="cinema-rel-info">
                                      <div class="hero-badges-row">
                                        <strong class="serif">${escapeHtml(r.partner_name)}</strong>
                                        <span class="badge badge-gold">${escapeHtml(r.public_rel || r.short_label)}</span>
                                        ${r.secret_rel ? `<span class="badge badge-amber">暗：${escapeHtml(r.secret_rel)}</span>` : ""}
                                        ${r.flipped_from ? `<span class="badge badge-purple">${escapeHtml(r.flipped_from)} → ${escapeHtml(r.short_label)}</span>` : ""}
                                      </div>
                                      <div class="dim" style="font-size: var(--fs-xs);">
                                        ${escapeHtml(r.dominant_badge || "核心交集")} · 点击展开${escapeHtml(person.name)}对TA的私下想法
                                      </div>
                                    </div>
                                    <button type="button" class="btn btn-plain btn-sm" data-jump-partner="${escapeHtml(r.partner_id)}" title="切换至该角色档案">
                                      看TA →
                                    </button>
                                  </div>

                                  ${
                                    isExp
                                      ? `<div class="v28-orbit-monologue">
                                           <div class="serif v28-monologue-text">“${escapeHtml(r.first_person_view)}”</div>
                                           ${
                                             r.quote_id && r.quote_snippet
                                               ? `<button type="button" class="v28-quote-link" data-quote-jump="${escapeHtml(r.quote_id)}" data-quote-chunk="0">
                                                    原句实证：${escapeHtml(r.quote_snippet.slice(0, 48))}… →
                                                  </button>`
                                               : ""
                                           }
                                         </div>`
                                      : ""
                                  }
                                </div>
                              `;
                            })
                            .join("")}
                         </div>`
                      : `<p class="dim" style="font-size: var(--fs-sm);">当前已解锁切片暂无显式人物关系边，确认更多脉络片后自动浮现。</p>`
                  }
                </article>

                <!-- 原著原句声纹三连金印（100% 绑定 quotes 表真实行号直跳） -->
                <article class="cinema-glass-panel">
                  <div class="section-head">
                    <div>
                      <span class="section-eyebrow">VERBATIM VOICE ANCHORS</span>
                      <h3 class="serif" style="font-size: var(--fs-h3); color: var(--gold-light);">原著原句声纹金印（零幻觉直跳）</h3>
                    </div>
                  </div>
                  ${
                    signatureQuotes.length > 0
                      ? `<div class="v28-quotes-list">
                           ${signatureQuotes
                             .map(
                               (q) => `
                             <div class="v28-quote-card">
                               <div class="section-head">
                                 <span class="badge badge-gold">${escapeHtml(q.scene_tag || "原著原声")}</span>
                                 <button type="button" class="btn btn-plain btn-sm mono" data-quote-jump="${escapeHtml(q.quote_id)}" data-quote-chunk="${q.chunk_idx || 0}">
                                   第 ${(q.chunk_idx || 0) + 1} 片原文 →
                                 </button>
                               </div>
                               <p class="serif v28-quote-verbatim">“${escapeHtml(q.verbatim)}”</p>
                             </div>
                           `
                             )
                             .join("")}
                         </div>`
                      : `<p class="dim" style="font-size: var(--fs-sm);">重跑 V2.8 故事脉络 Tap 2 后将自动锚定角色亲口台词原句。</p>`
                  }
                </article>

                <!-- 随身信物与把柄器物（联动 11 槽原画工坊 slot06） -->
                <article class="cinema-glass-panel">
                  <div class="section-head">
                    <div>
                      <span class="section-eyebrow">SIGNATURE PROPS &amp; LEVERAGE</span>
                      <h3 class="serif" style="font-size: var(--fs-h3); color: var(--gold-light);">随身信物与把柄器物</h3>
                    </div>
                    <button type="button" class="btn btn-plain btn-sm" id="btnPropToStudio">
                      <span>器物原画槽 →</span>
                    </button>
                  </div>
                  <div class="v28-props-list">
                    ${anchorProps
                      .map(
                        (pr) => `
                      <div class="v28-prop-item">
                        <strong class="serif" style="color: var(--gold-light);">${escapeHtml(pr.name)}</strong>
                        <p class="dim" style="font-size: var(--fs-xs); margin-top: var(--sp-1);">${escapeHtml(pr.hook)}</p>
                      </div>
                    `
                      )
                      .join("")}
                  </div>
                </article>
              </div>
            </div>
          </section>
        `
            : ""
        }

        <!-- ===============================================================
             3B. 二级页签：分幕蜕变时间轴与原著分期实证纪传
             =============================================================== -->
        ${
          activeStudioTab === "codex"
            ? `
          <section class="cinema-codex-zone" aria-label="人物跨幕蜕变与分期纪传">
            <div class="cinema-zone-header">
              <div>
                <span class="section-eyebrow">ACT-BY-ACT EVOLUTION &amp; VERBATIM CODEX</span>
                <h2 class="serif cinema-zone-title">${escapeHtml(person.name)} · 跨幕身份蜕变与原著实证纪传</h2>
              </div>
              <div class="segmented">
                <button type="button" class="seg-btn ${activeTimeSlice === "early" ? "is-active" : ""}" data-slice="early">初登场期</button>
                <button type="button" class="seg-btn ${activeTimeSlice === "mid" ? "is-active" : ""}" data-slice="mid">中盘裂变期</button>
                <button type="button" class="seg-btn ${activeTimeSlice === "all" ? "is-active" : ""}" data-slice="all">已解锁汇总</button>
              </div>
            </div>

            <div class="v28-timeline-grid">
              ${actTimeline
                .map((at) =>
                  at.locked
                    ? `
                  <article class="cinema-glass-panel v28-act-card is-locked">
                    <div class="section-head">
                      <span class="badge mono">第 ${at.act_no} 幕 · ${escapeHtml(at.chunk_range)}</span>
                      <i data-lucide="lock" class="ico-16"></i>
                    </div>
                    <p class="dim" style="margin-top: var(--sp-3); font-size: var(--fs-sm);">${escapeHtml(at.unlock_hint)}</p>
                  </article>
                `
                    : `
                  <article class="cinema-glass-panel v28-act-card">
                    <div class="section-head">
                      <span class="badge badge-gold mono">第 ${at.act_no} 幕 · ${escapeHtml(at.chunk_range)}</span>
                      <span class="badge badge-amber">${escapeHtml(at.state_tag || "剧情推进")}</span>
                    </div>
                    <div style="margin-top: var(--sp-3);">
                      <div class="serif" style="color: var(--gold-light); font-weight: 700;">明：${escapeHtml(at.public_role || "")}</div>
                      ${at.secret_role ? `<div class="serif" style="color: var(--amber); margin-top: var(--sp-1);">暗：${escapeHtml(at.secret_role)}</div>` : ""}
                      <p class="dim" style="font-size: var(--fs-sm); margin-top: var(--sp-2); line-height: var(--lh-body);">${escapeHtml(at.summary || "")}</p>
                    </div>
                  </article>
                `
                )
                .join("")}
            </div>

            <div
              id="personDossierSlot"
              class="cinema-dossier-col"
              style="margin-top: var(--sp-6);"
            ></div>
            <div
              data-slot="person.tabs"
              data-target-kind="entity"
              data-target-id="${escapeHtml(person.entity_id)}"
              data-spoiler-cap="${spoilerCap}"
            ></div>
          </section>
        `
            : ""
        }

        <!-- ===============================================================
             3C. 三级独立页签：典藏视觉设定工坊与 11 槽原画画廊
             =============================================================== -->
        ${
          activeStudioTab === "studio"
            ? `
          <section class="cinema-studio-zone" id="visualConceptStudioSection" aria-label="典藏视觉设定工坊与 11 槽画廊">
            <div class="cinema-zone-header">
              <div>
                <span class="section-eyebrow">ART DIRECTION &amp; 11 CONCEPT SLOTS · 视觉设定母版库</span>
                <h2 class="serif cinema-zone-title">${escapeHtml(person.name)} · 导演视觉设定与概念原画集</h2>
              </div>
              <div class="hero-badges-row">
                <button type="button" class="btn btn-outline btn-sm" id="btnToggleEditSpec">
                  <i data-lucide="sliders" class="ico-16"></i>
                  <span>${editingSpec ? "收起设定词编辑" : "微调导演设定词"}</span>
                </button>
                <button type="button" class="btn btn-cinema-gold btn-sm" id="btnEnqueueSelectedSlots" ${_artEnqueueBusy ? 'disabled aria-busy="true"' : ""}>
                  <i data-lucide="sparkles" class="ico-16"></i>
                  <span>刷新已选外貌设定（<span class="mono">${selectedSlotsForQueue.size}</span>）</span>
                </button>
              </div>
            </div>

            <div class="cinema-spec-banner">
              ${
                editingSpec
                  ? `
                <div class="cinema-spec-editor">
                  <label class="dh-field">
                    <span>显性外貌锚点（原著原句去修辞实证，限 400 字）</span>
                    <textarea class="textarea" id="specFactIn" maxlength="400">${escapeHtml(person.visual_spec?.appearance_fact || "")}</textarea>
                  </label>
                  <label class="dh-field">
                    <span>气质与服饰造型推演（标注推演，限 240 字）</span>
                    <input class="input" id="specInferIn" maxlength="240" value="${escapeHtml(person.visual_spec?.inferred_detail || "")}" />
                  </label>
                  <div class="hero-badges-row" style="justify-content: flex-end;">
                    <button type="button" class="btn btn-plain btn-sm" id="btnCancelEditSpec">取消</button>
                    <button type="button" class="btn btn-cinema-gold btn-sm" id="btnSaveVisualSpec">锁定保存至人工优先层</button>
                  </div>
                </div>
              `
                  : `
                <div class="cinema-spec-cols">
                  <div class="cinema-spec-item">
                    <div class="hero-badges-row">
                      <span class="mono dim">01 · CANON APPEARANCE</span>
                      <span class="badge badge-gold">原句去修辞</span>
                    </div>
                    <p>${escapeHtml(person.visual_spec?.appearance_fact || `${person.name}，鲜明原著人物骨相与神态基准。`)}</p>
                  </div>
                  <div class="cinema-spec-item">
                    <div class="hero-badges-row">
                      <span class="mono dim">02 · COSTUME &amp; AURA</span>
                      <span class="badge badge-amber">导演造型推演</span>
                    </div>
                    <p>${escapeHtml(person.visual_spec?.inferred_detail || "契合时代与阵营身份的衣料质感与克制光影层次。")}</p>
                  </div>
                  <div class="cinema-spec-item">
                    <div class="hero-badges-row">
                      <span class="mono dim">03 · RENDER PIPELINE</span>
                      <span class="badge mono">文字规格母版直出</span>
                    </div>
                    <p class="mono" style="font-size: var(--fs-xs); color: var(--gold-light);">${escapeHtml(person.visual_spec?.comfy_params || "CFG 5.5 · 832×1216 Portrait / 1344×768 Wide · 外貌规格已落库")}</p>
                  </div>
                </div>
              `
              }
            </div>

            <div class="studio-track-block">
              <div class="studio-track-head">
                <strong class="serif">宽银幕分幕概念剧照（16:9 Widescreen Act Keyframes · 4 槽）</strong>
                <span class="mono dim">点击任意画幅高清放大预览历史版本</span>
              </div>
              <div class="studio-wide-grid">
                ${WIDE_4_SLOTS.map((slot) => renderArtSlotCard(slot, person, work)).join("")}
              </div>
            </div>

            <div class="studio-track-block">
              <div class="studio-track-head">
                <strong class="serif">角色七槽立体设定原画集（3:4 Character &amp; Prop Concept Sheets · 7 槽）</strong>
                <span class="mono dim">主立绘与面部/常服/近景/表情谱/材质/随身器物完整资产矩阵</span>
              </div>
              <div class="studio-portrait-grid">
                ${PORTRAIT_7_SLOTS.map((slot) => renderArtSlotCard(slot, person, work)).join("")}
              </div>
            </div>
          </section>
        `
            : ""
        }
      </div>
    </div>
  `;

  /* 选角胶片轨自动居中当前角色 */
  const rail = container.querySelector(".cinema-cast-rail");
  const activeCast = rail?.querySelector(".cinema-cast-pill.is-active");
  if (rail && activeCast) {
    rail.scrollLeft = Math.max(0, activeCast.offsetLeft - Math.round((rail.clientWidth - activeCast.clientWidth) / 2));
  }

  /* 挂载分期实证插槽（严格传入 spoilerCap 修复 v2.3 剧透漏洞） */
  const dossierSlotEl = container.querySelector("#personDossierSlot");
  if (dossierSlotEl) {
    const dossiers = Array.isArray(person.stage_dossiers) ? person.stage_dossiers : [];
    dossierSlotEl.innerHTML = dossiers.map((dossier) => `
      <article class="ext-widget-card">
        <strong>${escapeHtml(dossier.title)}</strong>
        <p>${escapeHtml(dossier.text)}</p>
      </article>
    `).join("");
    if (!dossierSlotEl.innerHTML.trim()) {
      dossierSlotEl.innerHTML = `
        <article class="ext-widget-card">
          <div class="section-head">
            <strong class="serif">${escapeHtml(person.name)} · 已解锁原著人物纪传</strong>
            <span class="badge badge-gold">防剧透第 ${spoilerCap + 1} 片</span>
          </div>
          <p class="section-sub" style="color: var(--text-main); line-height: var(--lh-prose);">${escapeHtml(person.brief || "")}</p>
        </article>
      `;
    }
  }

  /* 1. 公开身份与私下身份撕开/掩回交互 */
  container.querySelector("#btnToggleSecretMask")?.addEventListener("click", () => {
    if (secretMaskRevealed.has(person.entity_id)) {
      secretMaskRevealed.delete(person.entity_id);
      activeExpr = "平静";
    } else {
      secretMaskRevealed.add(person.entity_id);
      activeExpr = "警觉";
      companionDock.addAffinity(person.entity_id, 6);
    }
    renderPersonsPage(container, workId);
  });
  container.querySelector("#secretMaskPanel")?.addEventListener("click", () => {
    if (!secretMaskRevealed.has(person.entity_id)) {
      secretMaskRevealed.add(person.entity_id);
      activeExpr = "警觉";
      renderPersonsPage(container, workId);
    }
  });

  /* 2. 右上角低调数字人二级开关（仅在用户主动点击时才启动语音舱） */
  container.querySelector("#btnSecondaryDigitalHuman")?.addEventListener("click", () => {
    digitalHumanStage.openFullScreen(workId, person, { autoStart: false });
  });

  /* 3. 立绘点击 -> 高清原画灯箱（不再劫持进语音舱） */
  container.querySelector("#heroPortraitInspect")?.addEventListener("click", () => {
    openArtLightboxModal({
      workId,
      entityId: person.entity_id,
      slotKey: "portrait",
      slotLabel: `${person.name} · 角色主立绘`,
      onChanged: () => renderPersonsPage(container, workId),
    });
  });

  /* 4. 手动重塑当前幕 12B 灵魂包 */
  container.querySelector("#btnRefreshSoulPack")?.addEventListener("click", async () => {
    if (!api.liveAvailable) {
      showToast("离线时可查看已有资料", { kind: "warn" });
      return;
    }
    if (_soulInFlight.has(soulFlightKey)) return;
    _soulInFlight.add(soulFlightKey);
    renderPersonsPage(container, workId);
    try {
      await api.generatePersonSoulPack(workId, person.entity_id, { spoilerChunkCap: spoilerCap, force: true, previewAll: isFullPreview });
      showToast(`已更新「${person.name}」第 ${person.active_act_no || 1} 幕人物手记与互动`);
    } catch (err) {
      showToast(err.user_hint || err.message, { kind: "warn" });
    } finally {
      _soulInFlight.delete(soulFlightKey);
      if (router.current.page === "persons") renderPersonsPage(container, workId);
    }
  });

  /* 5. 阅读进度保护 vs 已确认全幕预览一键切换 */
  wirePreviewToggle();
  slots.mountAllSlots(container);

  /* 6. 情境试探微剧场：零延迟按钮切换 + 偷听内心 OS + 内嵌自由文字追问 */
  container.querySelectorAll("[data-pick-encounter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const idx = Number(btn.dataset.pickEncounter || 0);
      const picked = microEncounters[idx];
      if (!picked) return;
      activeEncounterByEntity.set(interactionKey, picked);
      hiddenOsRevealed.add(interactionKey);
      const prevBoost = gaugeBoostByEntity.get(interactionKey) || { defenses_broken: 0, exposure_risk: 0 };
      gaugeBoostByEntity.set(interactionKey, {
        defenses_broken: Math.min(24, prevBoost.defenses_broken + Number(picked.gauge_delta?.defenses_broken || 4)),
        exposure_risk: Math.min(24, prevBoost.exposure_risk + Number(picked.gauge_delta?.exposure_risk || 3)),
      });
      activeExpr = (picked.gauge_delta?.defenses_broken || 0) >= 8 ? "动容" : "警觉";
      companionDock.addAffinity(person.entity_id, 10);
      renderPersonsPage(container, workId);
    });
  });

  container.querySelector("#btnToggleInnerOs")?.addEventListener("click", () => {
    if (hiddenOsRevealed.has(interactionKey)) hiddenOsRevealed.delete(interactionKey);
    else {
      hiddenOsRevealed.add(interactionKey);
      companionDock.addAffinity(person.entity_id, 5);
    }
    renderPersonsPage(container, workId);
  });

  const submitMicroTurn = async () => {
    if (_microTurnBusy) return;
    const inp = container.querySelector("#microTurnInput");
    const actionText = (inp?.value || "").trim();
    if (!actionText) {
      showToast("请先输入你想对TA做的试探动作或台词", { kind: "warn" });
      return;
    }
    _microTurnBusy = true;
    renderPersonsPage(container, workId);
    try {
      const logs = encounterLogByEntity.get(interactionKey) || [];
      const historyPayload = logs.slice(-4).map((x) => ({ trigger: x.trigger_label, spoken: x.spoken_line }));
      let reaction;
      if (api.liveAvailable) {
        const res = await api.runPersonMicroTurn(workId, person.entity_id, {
          spoilerChunkCap: spoilerCap,
          previewAll: isFullPreview,
          action: actionText,
          history: historyPayload,
        });
        reaction = res?.reaction;
      } else {
        reaction = {
          trigger_label: actionText,
          action_desc: `${person.name}${voicePrint.micro_teller || "目光微闪"}，没想到你会突然来这一手。`,
          spoken_line: `“${actionText.slice(0, 14)}……隔墙有耳，你说话最好留点分寸！”`,
          inner_os: `嘴上虽硬撑着「${mask.public_persona.slice(0, 12)}」的体面，心跳却早乱了拍。`,
          gauge_delta: { defenses_broken: 6, exposure_risk: 5 },
        };
      }
      if (reaction) {
        logs.push(reaction);
        encounterLogByEntity.set(interactionKey, logs);
        activeEncounterByEntity.set(interactionKey, reaction);
        hiddenOsRevealed.add(interactionKey);
        const prevBoost = gaugeBoostByEntity.get(interactionKey) || { defenses_broken: 0, exposure_risk: 0 };
        gaugeBoostByEntity.set(interactionKey, {
          defenses_broken: Math.min(30, prevBoost.defenses_broken + Number(reaction.gauge_delta?.defenses_broken || 5)),
          exposure_risk: Math.min(30, prevBoost.exposure_risk + Number(reaction.gauge_delta?.exposure_risk || 3)),
        });
        companionDock.addAffinity(person.entity_id, 14);
      }
    } catch (err) {
      showToast(err.user_hint || err.message, { kind: "warn" });
    } finally {
      _microTurnBusy = false;
      if (router.current.page === "persons") renderPersonsPage(container, workId);
    }
  };

  container.querySelector("#btnSendMicroTurn")?.addEventListener("click", submitMicroTurn);
  container.querySelector("#microTurnInput")?.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      submitMicroTurn();
    }
  });

  /* 7. 她眼中的众人：展开第一人称私密锐评 & 切换关联角色 */
  container.querySelectorAll("[data-toggle-orbit]").forEach((row) => {
    row.addEventListener("click", (ev) => {
      if (ev.target.closest("[data-jump-partner]")) return;
      const pid = row.dataset.toggleOrbit;
      const cur = expandedOrbitPartner.get(person.entity_id);
      expandedOrbitPartner.set(person.entity_id, cur === pid ? "" : pid);
      renderPersonsPage(container, workId);
    });
  });

  container.querySelectorAll("[data-jump-partner]").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const pid = btn.dataset.jumpPartner;
      if (list.some((p) => p.entity_id === pid)) {
        activeEntityId = pid;
        editingSpec = false;
        renderPersonsPage(container, workId);
      } else {
        router.go(`#/work/${encodeURIComponent(workId)}/relations`);
      }
    });
  });

  container.querySelector("#btnPropToStudio")?.addEventListener("click", () => {
    activeStudioTab = "studio";
    selectedSlotsForQueue.add("slot06");
    renderPersonsPage(container, workId);
  });

  container.querySelector("#btnToggleNightSanctuary")?.addEventListener("click", () => {
    nightCompanionMode = !nightCompanionMode;
    if (nightCompanionMode) activeExpr = "动容";
    renderPersonsPage(container, workId);
  });

  container.querySelectorAll("[data-studio-tab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeStudioTab = btn.dataset.studioTab;
      renderPersonsPage(container, workId);
    });
  });

  container.querySelector("#btnGoRelationsGraph")?.addEventListener("click", () => {
    router.go(`#/work/${encodeURIComponent(workId)}/relations`);
  });

  container.querySelectorAll("[data-quote-jump]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const cIdx = Number(btn.dataset.quoteChunk || 0);
      router.go(`#/work/${encodeURIComponent(workId)}/read?chunk=${cIdx}&quote=${encodeURIComponent(btn.dataset.quoteJump)}`);
    });
  });

  container.querySelectorAll("[data-ext-rewrite]").forEach((btn) => {
    btn.addEventListener("click", () => openAssistantDrawer("writer"));
  });

  container.querySelectorAll("[data-pick-person]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeEntityId = btn.dataset.pickPerson;
      editingSpec = false;
      renderPersonsPage(container, workId);
    });
  });

  container.querySelector("#btnAddPerson")?.addEventListener("click", () => {
    openAddPersonModal(workId, (newId) => {
      activeEntityId = newId;
      renderPersonsPage(container, workId);
    });
  });

  container.querySelectorAll("[data-slice]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeTimeSlice = btn.dataset.slice;
      renderPersonsPage(container, workId);
    });
  });

  container.querySelectorAll("[data-expr]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeExpr = btn.dataset.expr;
      renderPersonsPage(container, workId);
    });
  });

  container.querySelector("#btnToggleEditSpec")?.addEventListener("click", () => {
    editingSpec = !editingSpec;
    renderPersonsPage(container, workId);
  });
  container.querySelector("#btnCancelEditSpec")?.addEventListener("click", () => {
    editingSpec = false;
    renderPersonsPage(container, workId);
  });

  container.querySelector("#btnSaveVisualSpec")?.addEventListener("click", async () => {
    if (_specSaveBusy) return;
    _specSaveBusy = true;
    try {
      const prev = structuredClone(person.visual_spec);
      const nextSpec = {
        ...person.visual_spec,
        appearance_fact: (container.querySelector("#specFactIn")?.value || "").trim().slice(0, 400),
        inferred_detail: (container.querySelector("#specInferIn")?.value || "").trim().slice(0, 240),
      };
      person.visual_spec = nextSpec;
      if (api.liveAvailable) {
        await api.patchEntity(workId, person.entity_id, { visual_spec: nextSpec });
      } else {
        store.recordOperation("edit_visual_spec", `微调《${work.title}》角色「${person.name}」视觉设定词（人工层锁定）`, () => {
          person.visual_spec = prev;
        });
      }
      editingSpec = false;
      showToast("导演视觉设定词已锁定保存至人工优先层");
      renderPersonsPage(container, workId);
    } finally {
      _specSaveBusy = false;
    }
  });

  container.querySelectorAll("[data-check-slot]").forEach((chk) => {
    chk.addEventListener("change", () => {
      const k = chk.dataset.checkSlot;
      if (chk.checked) selectedSlotsForQueue.add(k);
      else selectedSlotsForQueue.delete(k);
      renderPersonsPage(container, workId);
    });
  });

  container.querySelector("#btnEnqueueSelectedSlots")?.addEventListener("click", async () => {
    if (_artEnqueueBusy) return;
    if (selectedSlotsForQueue.size === 0) {
      showToast("请先勾选需要刷新的视觉槽位", { kind: "warn" });
      return;
    }
    _artEnqueueBusy = true;
    renderPersonsPage(container, workId);
    try {
      const res = await api.requestArt(workId, person.entity_id, Array.from(selectedSlotsForQueue));
      await api.ensureWorkLoaded(workId, { force: true });
      showToast(res?.message || `已更新 ${person.name} 的外貌文字设定规格`);
    } catch (err) {
      showToast(err.user_hint || err.message, { kind: "warn" });
    } finally {
      setTimeout(() => {
        _artEnqueueBusy = false;
        if (router.current.page === "persons") renderPersonsPage(container, workId);
      }, 650);
    }
  });

  container.querySelectorAll("[data-redraw-one]").forEach((btn) => {
    btn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      const b = ev.currentTarget;
      if (b.disabled) return;
      b.disabled = true;
      const slotKey = btn.dataset.redrawOne;
      try {
        const res = await api.requestArt(workId, person.entity_id, [slotKey]);
        showToast(res?.message || `已触发「${person.name}」外貌设定刷新`);
        setTimeout(async () => {
          await api.ensureWorkLoaded(workId, { force: true });
          if (router.current.page === "persons") renderPersonsPage(container, workId);
        }, 700);
      } finally {
        setTimeout(() => {
          b.disabled = false;
        }, 650);
      }
    });
  });

  container.querySelectorAll("[data-open-lightbox]").forEach((el) => {
    el.addEventListener("click", (ev) => {
      if (ev.target.closest("[data-redraw-one]")) return;
      openArtLightboxModal({
        workId,
        entityId: person.entity_id,
        slotKey: el.dataset.openLightbox,
        slotLabel: el.dataset.slotLabel || el.dataset.openLightbox,
        onChanged: () => renderPersonsPage(container, workId),
      });
    });
  });

  if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
}
