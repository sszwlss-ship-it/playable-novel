/* ==========================================================================
   assistant-drawer.js —— 穿书 2.6 暗金馆长-馆员单流自治、对话叮嘱捕捉与三阶做梦工作台
   --------------------------------------------------------------------------
   四大视图一体化（零侵入挂载于原有 #assistantDrawer）：
   1. 对话指令（chat）：支持自然聊天随口立规矩/忌口/改口/护孤本实时入筐反馈 + 查库真干活提案卡
   2. 述职简报（briefing）：未读红点联动、百格健康印章、绿灯自愈一键撤销、做梦筛洗统计、涌现献策与路障解绑
   3. 馆务信箱（mailbox）：单流分时轮班下馆长与馆员的派工单、动态 1~2 步追问证据链、反向纠偏与跨天悬案
   4. 记忆档案（memories）：OpenClaw 三阶做梦池面板（一键做梦筛洗）+ 永久金句槽（9~10分永不遗忘）+ 绝版孤本锁
   ========================================================================== */

import { store } from "../core/store.js";
import { api } from "../core/api-client.js";
import { router } from "../core/router.js";
import { bus } from "../core/events.js";
import { showToast } from "./toast.js";
import { openCloudConfirmModal } from "./modals.js";
import { escapeHtml } from "../i18n/zh-CN.js";

let activeRole = "steward";
const assistantSessionIds = (() => {
  try {
    const raw = window.localStorage.getItem("chuanshu.assistant.sessions.v1");
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch (_err) {
    return {};
  }
})();
let activeDrawerMode = "chat"; // chat | briefing | mailbox | memories
let pendingL2Action = null;
let lastToolStep = "";
let lastCapturedMemories = [];
let _drawerSendingLock = false;
let _activeTurn = null; // 当前正在流式生成的对话回合：{ turnId, role, sessionId, streamText, gotDelta, cancelRequested }
let _shiftRunningLock = false;
let _dreamRunningLock = false;
let _bgJobs = {}; // kind -> 运行中的后台任务快照（shift / dream）
let _lastStewardEventAt = 0;

function isBgJobBusy(kind) {
  return Boolean(_bgJobs[kind] && _bgJobs[kind].status === "running");
}
function shiftBusy() {
  return _shiftRunningLock || isBgJobBusy("shift");
}
function dreamBusy() {
  return _dreamRunningLock || isBgJobBusy("dream");
}
function shiftBusyLabel() {
  return isBgJobBusy("shift") ? "后台轮班中…" : "单流轮班巡检中…";
}
let _thinkingTimer = null;
let _thinkingState = {
  active: false,
  roleLabel: "馆长",
  stepText: "正在检测本地模型在线状态…",
  progressPct: 16,
  elapsedSec: "0.0",
  startedAt: 0,
  slowHint: "",
};

const ROLE_GUIDES = {
  steward: {
    title: "馆长 · 馆藏总管",
    desc: "盘点馆藏、巡查全馆、编排工序与派活都归馆长管；问数字会按实时账本回答，专属工具箱内可自主处理，删作品与续写由老板亲自操作。",
    prompts: ["现在书架上一共有多少本书？", "查一下当前任务队列和卡点", "把缺失的工序补排一下"],
  },
  classifier: {
    title: "分类馆员 · 书系与版本",
    desc: "负责整理散落书系、合并同源版本、清洗元数据与撞名考据；在专属工具箱内自主处理，老板锁定的内容不动，遇冲突向你报告。",
    prompts: ["帮我看看有哪些散落书系可以归并", "有哪些书需要清洗元数据？", "检查一下重复版本"],
  },
  writer: {
    title: "写作馆员 · 脉络与人物",
    desc: "基于已确认脉络整理人物小传与生图设定词、修订脉络；只依据真实原文与已确认内容，续写正文由老板亲自发起。",
    prompts: ["整理一下这本书的主要人物", "这本书哪些伏笔适合续写？", "根据已确认脉络写人物小传"],
  },
  companion: {
    title: "伴读馆员 · 陪读不剧透",
    desc: "只根据你当前读到的分片回答人物、伏笔与情节问题，不会提前剧透后文；可边读边问。",
    prompts: ["这本书目前讲到哪了？", "还记得上次看到哪了吗？", "刚才出场的人物是谁？"],
  },
};

function _updateThinkingDomInPlace() {
  const dlg = document.getElementById("assistantDrawer");
  if (!dlg || !_thinkingState.active) return;
  const elStep = dlg.querySelector("#thinkingStepText");
  const elTime = dlg.querySelector("#thinkingElapsed");
  const elHint = dlg.querySelector("#thinkingSlowHint");
  if (elStep) elStep.textContent = _thinkingState.stepText;
  if (elTime) elTime.textContent = `${_thinkingState.elapsedSec}s`;
  if (elHint) elHint.textContent = _thinkingState.slowHint;
}

function _startThinkingIndicator(roleLabel) {
  _stopThinkingIndicator();
  _thinkingState = {
    active: true,
    roleLabel: roleLabel || "馆长",
    stepText: "正在检测本地模型在线状态…",
    progressPct: 16,
    elapsedSec: "0.0",
    startedAt: Date.now(),
    slowHint: "",
  };
  _thinkingTimer = setInterval(() => {
    if (!_thinkingState.active) return;
    const sec = (Date.now() - _thinkingState.startedAt) / 1000;
    _thinkingState.elapsedSec = sec.toFixed(1);
    if (sec >= 12 && !_thinkingState.slowHint) {
      _thinkingState.slowHint = "本地单卡模型正在生成，耗时可能较长，请再稍候；可先关闭抽屉，回来仍在继续。";
    }
    _updateThinkingDomInPlace();
  }, 250);
}

function _stopThinkingIndicator() {
  if (_thinkingTimer) {
    clearInterval(_thinkingTimer);
    _thinkingTimer = null;
  }
  _thinkingState.active = false;
}

function _paintStreamingBubble() {
  const dlg = document.getElementById("assistantDrawer");
  const streamEl = dlg?.querySelector("#assistantStream");
  if (!dlg || !streamEl || !_activeTurn || !_activeTurn.gotDelta) return;
  let bubble = streamEl.querySelector("#assistantStreamingMsg");
  if (!bubble) {
    bubble = document.createElement("div");
    bubble.id = "assistantStreamingMsg";
    bubble.className = "chat-msg is-agent";
    bubble.style.whiteSpace = "pre-wrap";
    const thinkingCard = streamEl.querySelector(".chat-thinking-card");
    if (thinkingCard && thinkingCard.parentNode === streamEl) {
      streamEl.insertBefore(bubble, thinkingCard);
    } else {
      streamEl.appendChild(bubble);
    }
  }
  bubble.textContent = _activeTurn.streamText || "";
  if (_thinkingState.active) {
    _thinkingState.stepText = _activeTurn.cancelRequested ? "正在中断本次推理并释放推理槽…" : "正在生成回复…";
    const elStep = dlg.querySelector("#thinkingStepText");
    if (elStep) elStep.textContent = _thinkingState.stepText;
  }
  streamEl.scrollTop = streamEl.scrollHeight;
}

function _resetStreamingBubble() {
  if (!_activeTurn) return;
  _activeTurn.streamText = "";
  _activeTurn.gotDelta = false;
  const dlg = document.getElementById("assistantDrawer");
  const bubble = dlg?.querySelector("#assistantStreamingMsg");
  if (bubble) bubble.remove();
}

async function cancelActiveAssistantTurn() {
  if (!_activeTurn || _activeTurn.cancelRequested) return;
  _activeTurn.cancelRequested = true;
  const tid = _activeTurn.turnId;
  const dlg = document.getElementById("assistantDrawer");
  const btn = dlg?.querySelector("#btnCancelAssistantTurn");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "正在停止…";
  }
  _thinkingState.stepText = "正在中断本次推理并释放推理槽…";
  _updateThinkingDomInPlace();
  try {
    // 请求刚发出时后端可能尚未注册取消槽，短暂重试几次覆盖极短竞态窗口。
    for (let i = 0; i < 6 && _activeTurn && _activeTurn.turnId === tid; i++) {
      const res = await api.cancelAssistantTurn(tid);
      if (res?.ok) return;
      await new Promise((resolve) => setTimeout(resolve, 160));
    }
  } catch (_err) {
    if (_activeTurn && _activeTurn.turnId === tid) {
      _activeTurn.cancelRequested = false;
      const liveBtn = document.getElementById("assistantDrawer")?.querySelector("#btnCancelAssistantTurn");
      if (liveBtn) {
        liveBtn.disabled = false;
        liveBtn.textContent = "停止";
      }
    }
  }
}

let _briefingCache = null;
let _mailboxCache = { items: [], open_cases: [] };
let _mailboxFilter = "all"; // all | counter | parked
let _memoriesCache = null;
let _selectedMemoryWorkId = "";

const GREEN_ACTION_OPTIONS = [
  { key: "auto_backup_sqlite", label: "自动数据库热备份" },
  { key: "scrub_pirate_title_noise", label: "洗盗版网址脏后缀" },
  { key: "absorb_exact_subset_edition", label: "吞100%纯子集残本" },
  { key: "promote_uncut_superset", label: "未删减足本自动晋升" },
  { key: "relink_work_to_family", label: "核实续集自动归宗" },
  { key: "maintain_library_metadata", label: "自动补导语与标签" },
  { key: "batch_merge_aliases", label: "自动合并人物外号" },
  { key: "split_shelf", label: "自动演化专题书架" },
  { key: "consolidate_series", label: "核实副本自动收纳" },
];

const LOCKABLE_WORK_FIELDS = [
  { key: "title", label: "书名保护锁" },
  { key: "author", label: "作者保护锁" },
  { key: "logline", label: "导语保护锁" },
  { key: "tags", label: "标签保护锁" },
  { key: "edition_spine", label: "绝版孤本锁（禁覆盖）" },
];

function currentContextLabel() {
  const r = router.current;
  if (r.isBookPage) {
    const w = store.getWork(r.params.workId);
    const st = store.state.structures[r.params.workId];
    const chIdx = st?.reading_state?.last_chunk_idx ?? 0;
    const subMap = { read: `阅读 · 第 ${chIdx + 1} 片`, relations: "关系图谱", persons: "人物设定" };
    return {
      text: `当前：《${w?.title || r.params.workId}》 · ${subMap[r.page] || r.page}`,
      page: r.page,
      work_id: r.params.workId,
      series_id: w?.series_id || "",
      chunk_idx: chIdx,
    };
  }
  const pageMap = { shelf: "书架首页", tasks: "加工中心", settings: "系统设置" };
  return { text: `当前：${pageMap[r.page] || "书架"}`, page: r.page, work_id: null, series_id: "", chunk_idx: null };
}

function getUnreadReportCount() {
  return Number(store.state.bossReportSummary?.unread_count || 0);
}

export function syncAssistantFabBadge() {
  const fab = document.getElementById("assistantFab");
  if (!fab) return;
  const unreadRep = getUnreadReportCount();
  const pendingProps = (store.state.proposals || []).filter((p) => p.status === "pending").length;
  const hasRedDot = unreadRep > 0 || pendingProps > 0;
  let dot = fab.querySelector(".fab-red-dot");
  if (hasRedDot && !dot) {
    dot = document.createElement("span");
    dot.className = "fab-red-dot";
    dot.title = unreadRep > 0 ? "有未读的馆长定时述职简报" : `有 ${pendingProps} 项提案待你拍板`;
    fab.appendChild(dot);
  } else if (!hasRedDot && dot) {
    dot.remove();
  }
}

async function refreshActiveModeData() {
  const ctx = currentContextLabel();
  if (activeDrawerMode === "briefing") {
    const res = await api.getBossReport({ autoGenerate: false });
    _briefingCache = res?.latest || null;
    if (api.liveAvailable && !api.networkLost && getUnreadReportCount() > 0 && _briefingCache) {
      await api.markBossReportRead(_briefingCache.report_id || "");
    }
  } else if (activeDrawerMode === "mailbox") {
    _mailboxCache = await api.getAgentMailbox();
  } else if (activeDrawerMode === "memories") {
    const targetWid = _selectedMemoryWorkId || ctx.work_id || store.getActiveWorks()[0]?.work_id || "";
    _selectedMemoryWorkId = targetWid;
    const targetWork = store.getWork(targetWid);
    _memoriesCache = await api.getAgentMemories({
      workId: targetWid,
      seriesId: targetWork?.series_id || ctx.series_id || "",
    });
  }
  syncAssistantFabBadge();
}

function handleOfflineCommand() {
  pendingL2Action = null;
  lastToolStep = "";
  lastCapturedMemories = [];
  return {
    reply: "本地书库服务未连接。请启动图书馆，再发送消息。",
    offline: true,
  };
}

/* ==================== 子面板渲染 1：老板定时述职简报 ==================== */

function renderBriefingPanelHtml() {
  const repWrap = _briefingCache;
  const rep = repWrap?.report || null;
  const pendingProposals = (store.state.proposals || []).filter((p) => p.status === "pending");

  if (!rep) {
    return `
      <div class="gold-panel-card" style="align-items: center; text-align: center; padding: var(--sp-6) var(--sp-4);">
        <i data-lucide="scroll-text" class="ico-24" style="color: var(--gold);"></i>
        <div class="serif" style="font-size: var(--fs-h3); font-weight: 700;">尚无归档的馆长述职简报</div>
        <p class="section-sub">平时电脑显卡空闲时馆长会自动带馆员轮班巡检并做梦筛记忆；你也可以现在点击下方按钮立即跑一班体检出报。</p>
        ${isBgJobBusy("shift") ? `<p class="section-sub" style="color: var(--gold-light);">馆长已在后台排队轮班巡检，可关闭抽屉继续做别的事，完成后会弹出通知并自动刷新本页。</p>` : ""}
        <button type="button" class="btn btn-primary btn-sm" id="btnRunShiftNow" ${shiftBusy() ? "disabled" : ""}>
          ${shiftBusy() ? `<span class="btn-spinner"></span><span>${shiftBusyLabel()}</span>` : '<i data-lucide="play" class="ico-12"></i><span>立即派班巡检出报</span>'}
        </button>
      </div>
    `;
  }

  const dims = rep.health_dimensions || {};
  const tiers = rep.tier_distribution || {};
  const greenList = rep.green_auto_healed || [];
  const counters = rep.librarian_counter_highlights || [];
  const schemes = rep.emergent_schemes || [];
  const bottlenecks = rep.bottleneck_feedbacks || [];
  const redList = rep.red_dilemma_decisions || [];
  const dreamSum = rep.dream_summary || {};

  return `
    <div class="gold-panel-card">
      <div class="health-hero-row">
        <div class="health-score-ring">
          <span class="health-score-num">${Number(rep.health_score || repWrap.health_score || 90)}</span>
          <span class="dim" style="font-size: var(--fs-micro);">全馆健康分</span>
        </div>
        <div style="flex: 1; min-width: 0;">
          <div class="hero-badges-row" style="justify-content: space-between;">
            <span class="badge badge-gold">老板定时述职简报 · 轮班快照${rep.created_at ? " " + escapeHtml(String(rep.created_at).replace("T", " ").slice(5, 16)) : ""}</span>
            <span class="dim" style="font-size: var(--fs-xs);">历史轮班记录；实时待办以顶部「待你拍板」为准</span>
            <button type="button" class="btn btn-outline btn-sm" id="btnRunShiftNow" ${shiftBusy() ? "disabled" : ""}>
              ${shiftBusy() ? (isBgJobBusy("shift") ? "后台轮班中…" : "轮班中…") : "重新巡检"}
            </button>
          </div>
          <p class="section-sub" style="color: var(--text-main); margin-top: var(--sp-1);">${escapeHtml(rep.headline_plain || repWrap.headline || "")}</p>
        </div>
      </div>

      <div class="dim-bar-list" style="margin-top: var(--sp-1);">
        ${Object.entries(dims)
          .map(
            ([label, score]) => `
          <div class="dim-bar-row">
            <span class="muted">${escapeHtml(label)}</span>
            <div class="dim-track"><div class="dim-fill" style="width: ${Math.max(8, Math.min(100, Number(score) || 0))}%;"></div></div>
            <span class="mono" style="text-align: right; color: var(--gold-light);">${Number(score) || 0}</span>
          </div>
        `
          )
          .join("")}
      </div>

      <div class="tier-stat-grid" style="margin-top: var(--sp-1);">
        <div class="tier-stat-cell">
          <div class="mono" style="font-weight: 700; color: var(--gold-light);">${tiers.tier_a_spotlight ?? 0}</div>
          <div class="dim" style="font-size: var(--fs-micro);">镇馆精装级</div>
        </div>
        <div class="tier-stat-cell">
          <div class="mono" style="font-weight: 700; color: var(--blue);">${tiers.tier_b_taster ?? 0}</div>
          <div class="dim" style="font-size: var(--fs-micro);">黄金试读级</div>
        </div>
        <div class="tier-stat-cell">
          <div class="mono" style="font-weight: 700; color: var(--text-sub);">${tiers.tier_c_catalog ?? 0}</div>
          <div class="dim" style="font-size: var(--fs-micro);">普查安家级</div>
        </div>
      </div>
    </div>

    ${
      dreamSum.scanned_count
        ? `
      <div class="gold-panel-card">
        <div class="hero-badges-row">
          <span class="badge badge-gold">夜间三阶做梦记忆筛洗</span>
          <span class="mono dim" style="font-size: var(--fs-xs);">回放 ${Number(dreamSum.scanned_count)} 条记忆碎片</span>
        </div>
        <p class="section-sub" style="color: var(--text-main);">
          置顶永久金句 <strong>${Number(dreamSum.pinned_golden_count || 0)}</strong> 条 ｜ 新旧改口修正 <strong>${Number(dreamSum.superseded_count || 0)}</strong> 处 ｜ 直接遗忘无营养流水账 <strong>${Number(dreamSum.discarded_noise_count || 0)}</strong> 条
        </p>
      </div>
    `
        : ""
    }

    ${
      greenList.length
        ? `
      <div class="gold-panel-card">
        <div class="hero-badges-row">
          <span class="badge" style="color: var(--emerald); border-color: color-mix(in srgb, var(--emerald) 45%, transparent);">绿灯已自动办妥</span>
          <span class="dim" style="font-size: var(--fs-xs);">零风险苦力活，不满意可随时退回</span>
        </div>
        ${greenList
          .map(
            (g) => `
          <div class="hero-badges-row" style="justify-content: space-between; font-size: var(--fs-xs); padding-top: var(--sp-1); border-top: 1px solid var(--border-subtle);">
            <span style="flex: 1;">${escapeHtml(g.summary)}</span>
            ${
              g.op_id
                ? `<button type="button" class="btn btn-plain btn-sm" data-undo-green="${escapeHtml(g.op_id)}">一键撤销</button>`
                : `<span class="dim">已归档</span>`
            }
          </div>
        `
          )
          .join("")}
      </div>
    `
        : ""
    }

    ${
      counters.length
        ? `
      <div class="gold-panel-card is-counter-highlight">
        <div class="hero-badges-row">
          <span class="badge badge-amber">单流轮班 · 馆员多步追问纠偏纪要</span>
        </div>
        ${counters
          .map((c) => `<p class="section-sub" style="color: var(--text-main);">· ${escapeHtml(c)}</p>`)
          .join("")}
      </div>
    `
        : ""
    }

    ${
      pendingProposals.length
        ? (() => {
            const inbox = store.getAttentionInbox();
            return `<div class="hero-badges-row" style="gap: var(--sp-2); font-size: var(--fs-xs);">
              <span class="badge badge-amber mono">待审提案 ${inbox.breakdown.proposal}</span>
              <span class="badge mono">冻结任务 ${inbox.breakdown.failed_task}</span>
              <span class="badge mono">待确认收件 ${inbox.breakdown.intake}</span>
              <span class="badge mono">待确认脉络 ${inbox.breakdown.draft_chunks}</span>
              <span class="dim">与顶部「待你拍板 ${inbox.count}」同一收件箱口径</span>
            </div>`;
          })()
        : ""
    }
    ${pendingProposals
      .map(
        (p) => `
      <div class="proposal-card" data-prop-card="${escapeHtml(p.proposal_id)}">
        <div class="hero-badges-row">
          <span class="badge badge-amber">黄灯请示老板</span>
          <strong class="serif">${escapeHtml(p.title)}</strong>
        </div>
        ${
          Array.isArray(p.items) && p.items.length
            ? `<ul class="section-sub" style="color: var(--text-main); margin: 0 0 var(--sp-1); padding-left: 1.1em;">${p.items
                .map((it) => {
                  const src = escapeHtml(it.source_title || it.title || "候补项");
                  const dst = escapeHtml(it.target_title || "");
                  const sim = Number.isFinite(Number(it.similarity)) && it.similarity !== null && it.similarity !== undefined
                    ? `（指纹重合 ${(Number(it.similarity) * 100).toFixed(1)}%）`
                    : "";
                  return `<li>《${src}》${dst ? `↔《${dst}》` : ""}${sim}</li>`;
                })
                .join("")}</ul>`
            : `<p class="section-sub" style="color: var(--text-main);">${escapeHtml(p.reason)}</p>`
        }
        <input class="mem-input" data-prop-note="${escapeHtml(p.proposal_id)}" placeholder="可选：附一句馆规批示（驳回或同意都会记入长期记忆）" />
        <div class="hero-badges-row" style="justify-content: flex-end;">
          <button type="button" class="btn btn-plain btn-sm" data-prop-reject="${escapeHtml(p.proposal_id)}">不同意并教它</button>
          <button type="button" class="btn btn-primary btn-sm" data-prop-approve="${escapeHtml(p.proposal_id)}">同意执行</button>
        </div>
      </div>
    `
      )
      .join("")}

    ${redList
      .map(
        (rd) => `
      <div class="gold-panel-card is-obstacle-card">
        <div class="hero-badges-row">
          <span class="badge" style="color: var(--red);">红灯疑难 · 本次轮班记录 ${redList.length} 项</span>
          <strong class="serif">${escapeHtml(rd.title || "疑似撞名冲突")}</strong>
        </div>
        <p class="section-sub" style="color: var(--text-main);">${escapeHtml(rd.reason || "")}</p>
      </div>
    `
      )
      .join("")}

    ${
      schemes.length
        ? `
      <div class="gold-panel-card">
        <div class="hero-badges-row">
          <span class="badge badge-gold">干活攒经验 · 涌现新方案</span>
        </div>
        ${schemes
          .map(
            (em) => `
          <div style="padding-top: var(--sp-1); border-top: 1px solid var(--border-subtle);">
            <div class="serif" style="font-size: var(--fs-sm); font-weight: 700; color: var(--gold-light);">${escapeHtml(em.title)}</div>
            <p class="section-sub">${escapeHtml(em.plain_explanation)}</p>
          </div>
        `
          )
          .join("")}
      </div>
    `
        : ""
    }

    ${
      bottlenecks.length
        ? `
      <div class="gold-panel-card is-obstacle-card">
        <div class="hero-badges-row">
          <span class="badge badge-amber">拦着我们发挥的卡点（求老板解绑）</span>
        </div>
        ${bottlenecks
          .map(
            (bf, idx) => `
          <div style="padding-top: var(--sp-2); border-top: 1px solid var(--border-subtle); display: flex; flex-direction: column; gap: var(--sp-1);">
            <strong style="font-size: var(--fs-xs); color: var(--gold-light);">${escapeHtml(bf.obstacle_title)}</strong>
            <p class="section-sub">${escapeHtml(bf.plain_reason)}</p>
            <div class="hero-badges-row" style="justify-content: space-between;">
              <span class="dim" style="font-size: var(--fs-xs);">建议：${escapeHtml(bf.boss_unlock_suggestion)}</span>
              ${
                bf.quick_action_name
                  ? `<button type="button" class="btn btn-secondary btn-sm" data-unlock-idx="${idx}">一键解绑</button>`
                  : ""
              }
            </div>
          </div>
        `
          )
          .join("")}
      </div>
    `
        : ""
    }
  `;
}

/* ==================== 子面板渲染 2：馆长-馆员异步公文信箱（含多步追问证据链） ==================== */

function renderMailboxPanelHtml() {
  const allMails = _mailboxCache?.items || [];
  const openCases = _mailboxCache?.open_cases || [];
  const filteredMails =
    _mailboxFilter === "counter"
      ? allMails.filter((m) => m.kind === "counter_opinion")
      : _mailboxFilter === "parked"
      ? []
      : allMails;

  const roleBadgeName = (r) => (r === "steward" ? "馆长" : r === "librarian" ? "考据馆员" : "老板");
  const kindLabelMap = {
    dispatch_order: { text: "调查派工单", cls: "badge-blue" },
    evidence_report: { text: "多步取证回执", cls: "badge-gold" },
    counter_opinion: { text: "馆员反驳纠偏", cls: "badge-amber" },
    park_open_case: { text: "留白挂起悬案", cls: "badge-gold" },
    escalate_dilemma: { text: "呈报老板定夺", cls: "badge-amber" },
  };

  return `
    <div class="hero-badges-row" style="justify-content: space-between;">
      <div class="drawer-quick-tags">
        <button type="button" class="tag ${_mailboxFilter === "all" ? "is-active" : ""}" data-mail-filter="all">全部公文 (${allMails.length})</button>
        <button type="button" class="tag ${_mailboxFilter === "counter" ? "is-active" : ""}" data-mail-filter="counter">馆员纠偏 (${allMails.filter((m) => m.kind === "counter_opinion").length})</button>
        <button type="button" class="tag ${_mailboxFilter === "parked" ? "is-active" : ""}" data-mail-filter="parked">跨天悬案 (${openCases.length})</button>
      </div>
      <button type="button" class="btn btn-outline btn-sm" id="btnRunShiftFromMail" ${shiftBusy() ? "disabled" : ""}>
        ${shiftBusy() ? (isBgJobBusy("shift") ? "后台轮班中…" : "轮班中…") : "触发轮班"}
      </button>
    </div>

    ${
      (_mailboxFilter === "all" || _mailboxFilter === "parked") && openCases.length > 0
        ? openCases
            .map(
              (oc) => `
          <div class="gold-panel-card is-counter-highlight">
            <div class="mail-route-header">
              <span class="badge badge-gold">跨天追踪悬案 · ${oc.state === "parked" ? "静候新脉络唤醒" : "已满足条件待结案"}</span>
              <span class="mono dim">唤醒阈值: ${escapeHtml(oc.wake_condition_type)} >= ${Number(oc.wake_threshold || 2)}</span>
            </div>
            <strong class="serif" style="font-size: var(--fs-sm);">${escapeHtml(oc.question)}</strong>
            <p class="section-sub" style="color: var(--text-main);">${escapeHtml(oc.initial_hypothesis)}</p>
          </div>
        `
            )
            .join("")
        : ""
    }

    ${
      filteredMails.length > 0
        ? filteredMails
            .map((m) => {
              const km = kindLabelMap[m.kind] || { text: m.kind, cls: "badge-gold" };
              const qTags = Array.isArray(m.quote_ids) ? m.quote_ids : [];
              const traceList = Array.isArray(m.investigation_trace) ? m.investigation_trace : [];
              return `
            <div class="gold-panel-card ${m.kind === "counter_opinion" ? "is-counter-highlight" : ""}">
              <div class="mail-route-header">
                <div class="hero-badges-row">
                  <span class="badge ${km.cls}">${escapeHtml(km.text)}</span>
                  <span class="mono" style="color: var(--gold-light);">${roleBadgeName(m.sender)} → ${roleBadgeName(m.recipient)}</span>
                </div>
                <span class="mono dim">把握度 ${Math.round((Number(m.confidence) || 0.85) * 100)}%</span>
              </div>
              <strong class="serif" style="font-size: var(--fs-sm);">${escapeHtml(m.subject)}</strong>
              <p class="section-sub" style="color: var(--text-main);">${escapeHtml(m.hypothesis_or_verdict)}</p>
              ${
                traceList.length > 0
                  ? `
                <div class="trace-step-list">
                  <div class="mono" style="font-size: var(--fs-micro); color: var(--gold);">考据馆员多步追问证据链（${traceList.length} 步）</div>
                  ${traceList
                    .map(
                      (st) => `
                    <div class="trace-step-item">
                      <span class="mono" style="color: var(--gold-light); flex-shrink: 0;">#${Number(st.step || 1)}</span>
                      <span>${escapeHtml(st.summary || st.probe || "")}</span>
                    </div>
                  `
                    )
                    .join("")}
                </div>
              `
                  : ""
              }
              ${
                qTags.length
                  ? `<div class="hero-badges-row">${qTags.map((qid) => `<span class="tag mono">[${escapeHtml(qid)}]</span>`).join("")}</div>`
                  : ""
              }
            </div>
          `;
            })
            .join("")
        : _mailboxFilter !== "parked"
        ? `<div class="gold-panel-card" style="text-align: center; padding: var(--sp-5);">
            <span class="dim" style="font-size: var(--fs-xs);">信箱目前干干净净，点击右上角「触发轮班」可观察馆长派单与馆员多步追问往来。</span>
          </div>`
        : ""
    }
  `;
}

/* ==================== 子面板渲染 3：OpenClaw 三阶做梦引擎 + 三级分级记忆编辑 ==================== */

function renderMemoriesPanelHtml() {
  const works = store.getActiveWorks();
  const mem = _memoriesCache;
  if (!mem) {
    return `<div class="gold-panel-card"><span class="dim">正在从记忆档案柜按需调取当前卡片…</span></div>`;
  }

  const usedChars = Number(mem.char_budget_used || 0);
  const maxChars = Number(mem.char_budget_max || 1350);
  const pct = Math.min(100, Math.round((usedChars / Math.max(1, maxChars)) * 100));

  const bp = mem.boss_policy || {};
  const sm = mem.series_memory || null;
  const wc = mem.work_card || null;
  const ds = mem.dream_status || {};
  const latestDream = ds.latest_dream_report || null;
  const greenSet = new Set(bp.auto_green_actions || []);
  const lockSet = new Set(wc?.human_locked_fields || []);

  return `
    <!-- 顶部：脑容量监控 + OpenClaw 三阶做梦引擎 -->
    <div class="gold-panel-card">
      <div class="hero-badges-row" style="justify-content: space-between;">
        <span style="font-size: var(--fs-xs); font-weight: 700; color: var(--gold-light);">按需抽档脑容量监控（万书零爆仓保护）</span>
        <span class="mono" style="font-size: var(--fs-xs); color: var(--emerald);">${usedChars} / ${maxChars} 字</span>
      </div>
      <div class="dim-track">
        <div class="dim-fill is-safe" style="width: ${Math.max(4, pct)}%;"></div>
      </div>

      <div class="hero-badges-row" style="justify-content: space-between; margin-top: var(--sp-2); padding-top: var(--sp-2); border-top: 1px solid var(--border-subtle);">
        <div class="hero-badges-row">
          <span class="badge badge-gold">OpenClaw 做梦引擎</span>
          <span class="dim" style="font-size: var(--fs-xs);">空闲 1~10 分筛轻重 · 遗忘流水噪音</span>
        </div>
        <button type="button" class="btn btn-outline btn-sm" id="btnRunDreamNow" ${dreamBusy() ? "disabled" : ""}>
          ${dreamBusy() ? (isBgJobBusy("dream") ? '<span class="btn-spinner"></span><span>后台做梦整理中…</span>' : "做梦回放中…") : "立即做梦筛选"}
        </button>
      </div>

      <div class="dream-stat-grid">
        <div class="tier-stat-cell">
          <div class="mono" style="font-weight: 700; color: var(--amber);">${ds.unstaged_count ?? 0} / ${ds.trigger_threshold ?? 15}</div>
          <div class="dim" style="font-size: var(--fs-micro);">未整理梦境池</div>
        </div>
        <div class="tier-stat-cell">
          <div class="mono" style="font-weight: 700; color: var(--gold-light);">${(bp.pinned_golden_rules || []).length}</div>
          <div class="dim" style="font-size: var(--fs-micro);">永久金句槽(9-10分)</div>
        </div>
        <div class="tier-stat-cell">
          <div class="mono" style="font-weight: 700; color: var(--emerald);">${(bp.superseded_history || []).length}</div>
          <div class="dim" style="font-size: var(--fs-micro);">新旧改口修正</div>
        </div>
      </div>

      ${
        latestDream && latestDream.diary_narrative
          ? `
        <div class="golden-pin-box">
          <div class="mono" style="font-size: var(--fs-micro); color: var(--gold);">最近一次《梦境日记》回放</div>
          <p class="section-sub" style="color: var(--text-main);">${escapeHtml(latestDream.diary_narrative)}</p>
        </div>
      `
          : ""
      }

      <div class="hero-badges-row" style="justify-content: space-between; margin-top: var(--sp-1);">
        <span class="dim" style="font-size: var(--fs-xs);">切换调阅书籍：</span>
        <select id="selMemoryTargetWork" class="mem-input" style="width: auto; flex: 1;">
          ${works
            .map(
              (w) =>
                `<option value="${escapeHtml(w.work_id)}" ${w.work_id === _selectedMemoryWorkId ? "selected" : ""}>《${escapeHtml(w.title)}》（${escapeHtml(w.author || "佚名")}）</option>`
            )
            .join("")}
        </select>
      </div>
    </div>

    <!-- 第 1 袋：老板总规矩（含永久金句槽） -->
    <div class="gold-panel-card">
      <div class="hero-badges-row" style="justify-content: space-between;">
        <div class="hero-badges-row">
          <span class="badge badge-gold">第 1 袋 · 全局仅 1 份</span>
          <strong class="serif">《老板总规矩》</strong>
        </div>
        <button type="button" class="btn btn-primary btn-sm" id="btnSaveBossPolicy">保存总馆规</button>
      </div>

      <label class="mem-field-label" for="inpBossPinnedGolden">★ 永久金句槽（9~10分置顶结晶，绝不被日常流水挤掉）</label>
      <textarea id="inpBossPinnedGolden" class="mem-textarea" rows="3" placeholder="你在聊天里随口立下的铁律、孤本保护与作者专架规矩会自动钉在此处…">${escapeHtml((bp.pinned_golden_rules || []).join("\n"))}</textarea>

      <label class="mem-field-label" for="inpBossRules">常规核心馆规（每行一条，馆长与馆员每班必读）</label>
      <textarea id="inpBossRules" class="mem-textarea" rows="3">${escapeHtml((bp.rules || []).join("\n"))}</textarea>

      <label class="mem-field-label" for="inpBossPreferred">近期偏爱流派看点（顿号或逗号分隔，改口时做梦引擎自动更新）</label>
      <input id="inpBossPreferred" class="mem-input" value="${escapeHtml((bp.preferred_genres || []).join("、"))}" placeholder="例如：凡人苟道流、家族史诗" />

      <label class="mem-field-label" for="inpBossRejected">忌口避雷与改口少推记录（每行一条）</label>
      <textarea id="inpBossRejected" class="mem-textarea" rows="2" placeholder="不想看的虐主文、看腻的流派或提案驳回批示会自动记入这里…">${escapeHtml((bp.rejected_patterns || []).join("\n"))}</textarea>

      <div class="mem-field-label">绿灯免审自动办结开关（点击切换，随时收回权限）</div>
      <div class="lock-chip-group" id="bossGreenToggles">
        ${GREEN_ACTION_OPTIONS.map(
          (opt) => `
          <button type="button" class="lock-chip ${greenSet.has(opt.key) ? "is-locked" : ""}" data-green-toggle="${escapeHtml(opt.key)}">
            <i data-lucide="${greenSet.has(opt.key) ? "check-circle-2" : "circle"}" class="ico-12"></i>
            <span>${escapeHtml(opt.label)}</span>
          </button>
        `
        ).join("")}
      </div>
    </div>

    <!-- 第 2 袋：家族户口本 -->
    ${
      sm
        ? `
      <div class="gold-panel-card">
        <div class="hero-badges-row" style="justify-content: space-between;">
          <div class="hero-badges-row">
            <span class="badge badge-blue">第 2 袋 · 家族共享</span>
            <strong class="serif">《家族户口本》</strong>
          </div>
          <button type="button" class="btn btn-secondary btn-sm" id="btnSaveSeriesCard" data-sid="${escapeHtml(sm.series_id)}">保存户口本</button>
        </div>
        <label class="mem-field-label" for="inpSeriesName">书系家族名称</label>
        <input id="inpSeriesName" class="mem-input" value="${escapeHtml(sm.series_name || "")}" />

        <label class="mem-field-label" for="inpSeriesProtags">核心主角/灵魂人物锚点（用顿号或逗号分隔）</label>
        <input id="inpSeriesProtags" class="mem-input" value="${escapeHtml((sm.anchor_protagonists || []).join("、"))}" placeholder="例如：林渊、青衫客、玄机子" />

        <label class="mem-field-label" for="inpSeriesWorld">世界观与宗门特征词（新书认亲秒搜依据）</label>
        <input id="inpSeriesWorld" class="mem-input" value="${escapeHtml((sm.world_keywords || []).join("、"))}" placeholder="例如：昆仑剑墟、北冥剑诀" />

        <label class="mem-field-label" for="inpSeriesHist">家族历史浓缩结论</label>
        <textarea id="inpSeriesHist" class="mem-textarea" rows="2">${escapeHtml(sm.compacted_history || "")}</textarea>
      </div>
    `
        : ""
    }

    <!-- 第 3 袋：单书体检病历卡 -->
    ${
      wc
        ? `
      <div class="gold-panel-card">
        <div class="hero-badges-row" style="justify-content: space-between;">
          <div class="hero-badges-row">
            <span class="badge badge-amber">第 3 袋 · 单书专属</span>
            <strong class="serif">《单书病历卡》</strong>
          </div>
          <button type="button" class="btn btn-secondary btn-sm" id="btnSaveWorkCard" data-wid="${escapeHtml(wc.work_id)}">保存病历卡</button>
        </div>

        <label class="mem-field-label" for="selWorkTier">万书分等精养仓位（决定后台投多少显卡算力）</label>
        <select id="selWorkTier" class="mem-input">
          <option value="tier_a_spotlight" ${wc.curation_tier === "tier_a_spotlight" ? "selected" : ""}>镇馆精装级（优先跑满全 7 道工序与 11 槽立绘）</option>
          <option value="tier_b_taster" ${wc.curation_tier === "tier_b_taster" ? "selected" : ""}>黄金试读级（先精修前 3 片梗概与核心人物卡）</option>
          <option value="tier_c_catalog" ${wc.curation_tier === "tier_c_catalog" ? "selected" : ""}>普查安家级（洗净书名切章归家族打标签，省显存）</option>
        </select>

        <div class="mem-field-label">人工最高保护锁（含绝版孤本禁覆盖锁）</div>
        <div class="lock-chip-group" id="workLockToggles">
          ${LOCKABLE_WORK_FIELDS.map(
            (lf) => `
            <button type="button" class="lock-chip ${lockSet.has(lf.key) ? "is-locked" : ""}" data-lock-toggle="${escapeHtml(lf.key)}">
              <i data-lucide="${lockSet.has(lf.key) ? "lock" : "unlock"}" class="ico-12"></i>
              <span>${escapeHtml(lf.label)}</span>
            </button>
          `
          ).join("")}
        </div>

        <label class="mem-field-label" for="inpWorkChapterHealth">章节完整度与断层体检诊断</label>
        <input id="inpWorkChapterHealth" class="mem-input" value="${escapeHtml(wc.chapter_health || "")}" />

        <label class="mem-field-label" for="inpWorkSummary">既往维护病史浓缩摘要</label>
        <textarea id="inpWorkSummary" class="mem-textarea" rows="2">${escapeHtml(wc.compacted_summary || "")}</textarea>
      </div>
    `
        : ""
    }

    <details class="fold">
      <summary>
        <i data-lucide="eye" class="ico-16" style="color: var(--gold);"></i>
        <span>透明白盒预览：当前实际送进单模型大脑的卡片全文</span>
      </summary>
      <pre class="mono dim" style="white-space: pre-wrap; font-size: var(--fs-xs); padding-bottom: var(--sp-3);">${escapeHtml(mem.scoped_prompt_preview || "")}</pre>
    </details>
  `;
}

/* ==================== 主抽屉渲染与事件绑定 ==================== */

export function renderAssistantDrawer() {
  syncAssistantFabBadge();
  const dlg = document.getElementById("assistantDrawer");
  if (!dlg) return;

  dlg.classList.toggle("is-wide-panel", activeDrawerMode !== "chat");

  const names = store.state.settings.assistant_names;
  const ctx = currentContextLabel();
  const messages = store.state.assistantSessions[activeRole] || [];
  const pendingProposals = (store.state.proposals || []).filter((p) => p.status === "pending");
  const unreadRep = getUnreadReportCount();

  const fabLabel = document.getElementById("assistantFabLabel");
  if (fabLabel) fabLabel.textContent = names[activeRole] || "总管助手";

  dlg.innerHTML = `
    <div class="drawer-head">
      <div class="section-head">
        <div class="hero-badges-row">
          <i data-lucide="bot" class="ico-20" style="color: var(--gold);"></i>
          <h3 class="modal-title">馆长与馆员自治中枢</h3>
        </div>
        <button type="button" class="icon-btn" id="btnCloseAssistant" aria-label="关闭助手抽屉">
          <i data-lucide="x" class="ico-16"></i>
        </button>
      </div>

      <div class="drawer-mode-bar" role="tablist" aria-label="切换自治工作台视图">
        <button type="button" class="drawer-mode-btn ${activeDrawerMode === "chat" ? "is-active" : ""}" data-drawer-mode="chat">
          <span>对话指令</span>
        </button>
        <button type="button" class="drawer-mode-btn ${activeDrawerMode === "briefing" ? "is-active" : ""}" data-drawer-mode="briefing">
          <span>述职简报</span>
          ${unreadRep > 0 ? `<span class="tab-red-dot" title="有新述职报告"></span>` : ""}
        </button>
        <button type="button" class="drawer-mode-btn ${activeDrawerMode === "mailbox" ? "is-active" : ""}" data-drawer-mode="mailbox">
          <span>馆务信箱</span>
        </button>
        <button type="button" class="drawer-mode-btn ${activeDrawerMode === "memories" ? "is-active" : ""}" data-drawer-mode="memories">
          <span>记忆档案</span>
        </button>
      </div>

      ${
        activeDrawerMode === "chat"
          ? `
        <div class="segmented" role="tablist" aria-label="切换馆内助手工牌">
          ${["steward", "classifier", "writer", "companion"]
            .map(
              (r) => `
            <button type="button" class="seg-btn ${activeRole === r ? "is-active" : ""}" data-agent-role="${r}">
              ${escapeHtml(names[r])}
            </button>
          `
            )
            .join("")}
        </div>
      `
          : ""
      }

      <div class="drawer-context-bar">
        <span style="min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${escapeHtml(ctx.text)}</span>
        <span class="badge ${store.state.settings.cloud_enabled ? "badge-amber" : "badge-gold"}" style="flex-shrink: 0;">
          ${store.state.settings.cloud_enabled ? "云端可用" : "听话留忆 · 三阶做梦"}
        </span>
      </div>
    </div>

    <div class="drawer-stream" id="assistantStream">
      ${
        activeDrawerMode === "briefing"
          ? renderBriefingPanelHtml()
          : activeDrawerMode === "mailbox"
          ? renderMailboxPanelHtml()
          : activeDrawerMode === "memories"
          ? renderMemoriesPanelHtml()
          : `
            ${
              messages.length === 0
                ? (() => {
                    const g = ROLE_GUIDES[activeRole] || ROLE_GUIDES.steward;
                    return `
              <div class="chat-empty-guide">
                <span class="badge badge-gold">${escapeHtml(g.title)}</span>
                <p class="section-sub" style="margin: var(--sp-1) 0 0;">${escapeHtml(g.desc)}</p>
                <div class="chat-guide-prompts">
                  ${g.prompts
                    .map(
                      (pr) => `<button type="button" class="tag" data-role-suggestion="${escapeHtml(pr)}">${escapeHtml(pr)}</button>`
                    )
                    .join("")}
                </div>
              </div>
            `;
                  })()
                : ""
            }

            ${messages
              .map(
                (m) => `
              <div class="chat-msg ${m.sender === "user" ? "is-user" : "is-agent"}" style="white-space: pre-wrap;">${escapeHtml(m.text)}</div>
              ${
                m.sender !== "user" && m.canceled
                  ? `<div class="section-sub dim" style="font-size: var(--fs-xs);">已手动停止生成</div>`
                  : ""
              }
              ${
                  api.liveAvailable && !api.networkLost && m.sender !== "user" && (m.offline || /已下线/.test(String(m.text || "")))
                  ? `<div class="chat-offline-cta"><button type="button" class="btn btn-secondary btn-sm" data-goto-models>去「设置 → 模型」启动本地模型</button></div>`
                  : ""
              }
            `
              )
              .join("")}

            ${
              _drawerSendingLock && _thinkingState.active
                ? `
              <div class="chat-thinking-card" role="status" aria-live="polite">
                <div class="thinking-head-row">
                  <span class="thinking-title-wrap">
                    <span class="btn-spinner"></span>
                    <span>${escapeHtml(_thinkingState.roleLabel)}正在处理…</span>
                  </span>
                  <span style="display: inline-flex; align-items: center; gap: var(--sp-2); flex-shrink: 0;">
                    <span class="mono dim" style="font-size: var(--fs-xs);">
                      已等待 <span id="thinkingElapsed">${escapeHtml(_thinkingState.elapsedSec)}s</span>
                    </span>
                    ${
                      api.liveAvailable
                        ? `<button type="button" class="btn btn-plain btn-sm" id="btnCancelAssistantTurn">停止</button>`
                        : ""
                    }
                  </span>
                </div>
                <div class="thinking-step-text" id="thinkingStepText">${escapeHtml(_thinkingState.stepText)}</div>
                <div class="thinking-bar-track">
                  <div class="thinking-bar-fill is-indeterminate" id="thinkingBarFill" aria-hidden="true"></div>
                </div>
                <div class="thinking-step-text dim" id="thinkingSlowHint">${escapeHtml(_thinkingState.slowHint || "")}</div>
              </div>
            `
                : ""
            }

            ${
              lastCapturedMemories.length > 0
                ? `
              <div class="captured-directive-pill">
                <div class="hero-badges-row">
                  <i data-lucide="sparkles" class="ico-12"></i>
                  <strong>对话叮嘱已收进记忆筐（置顶生效）</strong>
                </div>
                ${lastCapturedMemories
                  .map((cm) => `<div>· ${escapeHtml(cm.summary || "")}</div>`)
                  .join("")}
              </div>
            `
                : ""
            }

            ${lastToolStep ? `<div class="tool-step-pill"><i data-lucide="terminal" class="ico-12"></i><span>${escapeHtml(lastToolStep)}</span></div>` : ""}

            ${
              pendingL2Action
                ? `
              <div class="proposal-card">
                <div class="hero-badges-row">
                  <span class="badge badge-blue">L2 操作确认卡</span>
                  <strong>${escapeHtml(pendingL2Action.title)}</strong>
                </div>
                <p class="section-sub">${escapeHtml(pendingL2Action.desc)}</p>
                <div class="hero-badges-row" style="justify-content: flex-end;">
                  <button type="button" class="btn btn-plain btn-sm" id="btnCancelL2">取消</button>
                  <button type="button" class="btn btn-primary btn-sm" id="btnConfirmL2">确认执行</button>
                </div>
              </div>
            `
                : ""
            }

            ${pendingProposals
              .map(
                (p) => `
              <div class="proposal-card" data-prop-card="${escapeHtml(p.proposal_id)}">
                <div class="hero-badges-row">
                  <span class="badge badge-amber">L3 改动提案卡</span>
                  <strong class="serif">${escapeHtml(p.title)}</strong>
                </div>
                <p class="section-sub" style="color: var(--text-main);"><strong>为什么改：</strong>${escapeHtml(p.reason)}</p>
                <p class="section-sub"><strong>影响范围：</strong>${escapeHtml(p.impact?.summary || "支持一键无损回滚")}</p>
                <input class="mem-input" data-prop-note="${escapeHtml(p.proposal_id)}" placeholder="可选：附一句馆规批示（自动记入《老板总规矩》）" />
                <div class="hero-badges-row" style="justify-content: flex-end; margin-top: var(--sp-1);">
                  <button type="button" class="btn btn-plain btn-sm" data-prop-reject="${escapeHtml(p.proposal_id)}">不同意</button>
                  <button type="button" class="btn btn-primary btn-sm" data-prop-approve="${escapeHtml(p.proposal_id)}">同意执行</button>
                </div>
              </div>
            `
              )
              .join("")}
          `
      }
    </div>

    ${
      activeDrawerMode === "chat"
        ? `
      <div class="drawer-foot">
        <form id="assistantChatForm" style="display: flex; gap: var(--sp-2);">
          <input class="input" id="assistantInput" placeholder="随口交代馆规、忌口，或给${escapeHtml(names[activeRole])}派活…" style="flex: 1;" autocomplete="off" />
          <button type="submit" class="btn btn-primary" ${_drawerSendingLock ? 'disabled aria-busy="true"' : ""}>${_drawerSendingLock ? '<span class="btn-spinner"></span>' : "发送"}</button>
        </form>
      </div>
    `
        : ""
    }
  `;

  dlg.querySelector("#btnCloseAssistant")?.addEventListener("click", () => dlg.close());
  dlg.querySelector("#btnCancelAssistantTurn")?.addEventListener("click", () => {
    void cancelActiveAssistantTurn();
  });

  dlg.querySelectorAll("[data-goto-models]").forEach((btn) => {
    btn.addEventListener("click", () => {
      dlg.close();
      router.go("#/settings/models");
    });
  });

  dlg.querySelectorAll("[data-role-suggestion]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const inp = dlg.querySelector("#assistantInput");
      if (!inp) return;
      inp.value = btn.dataset.roleSuggestion || "";
      inp.focus();
    });
  });

  dlg.querySelectorAll("[data-drawer-mode]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      activeDrawerMode = btn.dataset.drawerMode;
      await refreshActiveModeData();
      renderAssistantDrawer();
    });
  });

  dlg.querySelectorAll("[data-agent-role]").forEach((b) => {
    b.addEventListener("click", () => {
      activeRole = b.dataset.agentRole;
      lastToolStep = "";
      lastCapturedMemories = [];
      renderAssistantDrawer();
    });
  });

  const triggerShift = async () => {
    if (shiftBusy()) return;
    _shiftRunningLock = true;
    renderAssistantDrawer();
    try {
      const res = await api.runAutonomousShift({ background: true });
      if (res?.queued) {
        _bgJobs.shift = res.job || { job_id: "", kind: "shift", status: "running", started_at: new Date().toISOString() };
        showToast(
          res.already_running ? "馆长轮班已在后台队列中，完成后会通知你" : "已排入后台轮班队列；界面已解锁，可继续做别的事，完成后会通知你",
          { kind: "info", isBackground: true }
        );
        return;
      }
      _briefingCache = res?.latest || _briefingCache;
      if (activeDrawerMode === "briefing" && _briefingCache) {
        await api.markBossReportRead(_briefingCache.report_id || "");
      } else if (activeDrawerMode === "mailbox") {
        _mailboxCache = await api.getAgentMailbox();
      }
      showToast("馆长与馆员已完成单流轮班与多步查案，述职简报已更新");
    } catch (err) {
      showToast(err.user_hint || err.message, { kind: "warn" });
    } finally {
      _shiftRunningLock = false;
      renderAssistantDrawer();
    }
  };
  dlg.querySelector("#btnRunShiftNow")?.addEventListener("click", triggerShift);
  dlg.querySelector("#btnRunShiftFromMail")?.addEventListener("click", triggerShift);

  dlg.querySelector("#btnRunDreamNow")?.addEventListener("click", async () => {
    if (dreamBusy()) return;
    _dreamRunningLock = true;
    renderAssistantDrawer();
    try {
      const r = await api.runDreamCycle(24, { background: true });
      if (r?.queued) {
        _bgJobs.dream = r.job || { job_id: "", kind: "dream", status: "running", started_at: new Date().toISOString() };
        showToast(
          r.already_running ? "后台做梦整理已在队列中，完成后会通知你" : "已排入后台做梦整理；可关闭抽屉继续阅读，完成后会通知你",
          { kind: "info", isBackground: true }
        );
        return;
      }
      await refreshActiveModeData();
      const rep = r?.dream_report;
      showToast(
        rep
          ? `做梦完成：置顶金句 ${rep.pinned_golden_count} 条，改口修正 ${rep.superseded_count} 处，遗忘噪音 ${rep.discarded_noise_count} 条`
          : "已完成三阶做梦记忆筛洗"
      );
    } catch (err) {
      showToast(err.user_hint || err.message, { kind: "warn" });
    } finally {
      _dreamRunningLock = false;
      renderAssistantDrawer();
    }
  });

  dlg.querySelectorAll("[data-undo-green]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const opId = btn.dataset.undoGreen;
      const r = await api.undoOp(opId);
      if (r.ok) {
        showToast(`已无损撤销该项绿灯自动操作：${r.summary || opId}`);
        await refreshActiveModeData();
        renderAssistantDrawer();
      } else {
        showToast(r.user_hint || "无法撤销该操作", { kind: "warn" });
      }
    });
  });

  dlg.querySelectorAll("[data-unlock-idx]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const idx = Number(btn.dataset.unlockIdx);
      const bf = _briefingCache?.report?.bottleneck_feedbacks?.[idx];
      if (!bf || !bf.quick_action_name) return;
      try {
        await api.executeAssistantL2Action(bf.quick_action_name, bf.quick_action_args || {});
        showToast(`已执行解绑操作：${bf.obstacle_title}`);
        await refreshActiveModeData();
      } catch (err) {
        showToast(err.user_hint || err.message, { kind: "warn" });
      }
      renderAssistantDrawer();
    });
  });

  dlg.querySelectorAll("[data-mail-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      _mailboxFilter = btn.dataset.mailFilter;
      renderAssistantDrawer();
    });
  });

  dlg.querySelector("#selMemoryTargetWork")?.addEventListener("change", async (ev) => {
    _selectedMemoryWorkId = ev.target.value;
    await refreshActiveModeData();
    renderAssistantDrawer();
  });

  dlg.querySelectorAll("[data-green-toggle]").forEach((chip) => {
    chip.addEventListener("click", () => chip.classList.toggle("is-locked"));
  });
  dlg.querySelectorAll("[data-lock-toggle]").forEach((chip) => {
    chip.addEventListener("click", () => chip.classList.toggle("is-locked"));
  });

  const splitTokens = (val) =>
    String(val || "")
      .split(/[、，,;；\s]+/)
      .map((s) => s.trim())
      .filter(Boolean);

  dlg.querySelector("#btnSaveBossPolicy")?.addEventListener("click", async () => {
    const pinnedGolden = (dlg.querySelector("#inpBossPinnedGolden")?.value || "")
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean);
    const rules = (dlg.querySelector("#inpBossRules")?.value || "")
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean);
    const preferred = splitTokens(dlg.querySelector("#inpBossPreferred")?.value);
    const rejected = (dlg.querySelector("#inpBossRejected")?.value || "")
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean);
    const autoGreen = Array.from(dlg.querySelectorAll("[data-green-toggle].is-locked")).map((el) => el.dataset.greenToggle);
    await api.saveBossPolicyMemory({
      pinned_golden_rules: pinnedGolden,
      rules,
      preferred_genres: preferred,
      rejected_patterns: rejected,
      auto_green_actions: autoGreen,
    });
    await refreshActiveModeData();
    showToast("《老板总规矩》永久金句槽与绿灯权限已保存");
    renderAssistantDrawer();
  });

  dlg.querySelector("#btnSaveSeriesCard")?.addEventListener("click", async (ev) => {
    const sid = ev.currentTarget.dataset.sid;
    await api.saveSeriesMemoryCard({
      series_id: sid,
      series_name: dlg.querySelector("#inpSeriesName")?.value || "",
      anchor_protagonists: splitTokens(dlg.querySelector("#inpSeriesProtags")?.value),
      world_keywords: splitTokens(dlg.querySelector("#inpSeriesWorld")?.value),
      compacted_history: dlg.querySelector("#inpSeriesHist")?.value || "",
    });
    await refreshActiveModeData();
    showToast("《家族户口本》已保存，后续新书认亲将实时参考此锚点");
    renderAssistantDrawer();
  });

  dlg.querySelector("#btnSaveWorkCard")?.addEventListener("click", async (ev) => {
    const wid = ev.currentTarget.dataset.wid;
    const lockedFields = Array.from(dlg.querySelectorAll("[data-lock-toggle].is-locked")).map((el) => el.dataset.lockToggle);
    await api.saveWorkMemoryCard({
      work_id: wid,
      curation_tier: dlg.querySelector("#selWorkTier")?.value || "tier_c_catalog",
      human_locked_fields: lockedFields,
      chapter_health: dlg.querySelector("#inpWorkChapterHealth")?.value || "",
      compacted_summary: dlg.querySelector("#inpWorkSummary")?.value || "",
    });
    await refreshActiveModeData();
    showToast("《单书病历卡》与人工/孤本保护锁已保存");
    renderAssistantDrawer();
  });

  dlg.querySelector("#btnCancelL2")?.addEventListener("click", () => {
    pendingL2Action = null;
    renderAssistantDrawer();
  });
  dlg.querySelector("#btnConfirmL2")?.addEventListener("click", async () => {
    const act = pendingL2Action;
    pendingL2Action = null;
    if (act) {
      try {
        await act.run();
      } catch (err) {
        showToast(err.user_hint || err.message, { kind: "warn" });
      }
    }
    renderAssistantDrawer();
  });

  const readProposalNote = (pid) => {
    const inp = dlg.querySelector(`[data-prop-note="${CSS.escape ? CSS.escape(pid) : pid}"]`);
    return inp ? inp.value.trim() : "";
  };

  dlg.querySelectorAll("[data-prop-approve]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const pid = btn.dataset.propApprove;
      const note = readProposalNote(pid);
      try {
        await api.resolveProposal(pid, true, note);
        showToast(note ? "提案已执行，附带批示已钉入《老板总规矩》金句槽" : "改动提案已批准执行，支持一键无损撤销");
        if (activeDrawerMode === "briefing") await refreshActiveModeData();
      } catch (err) {
        showToast(err.user_hint || err.message || "审批未完成，已恢复提案为待处理", { kind: "error" });
      }
      renderAssistantDrawer();
    });
  });

  dlg.querySelectorAll("[data-prop-reject]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const pid = btn.dataset.propReject;
      const note = readProposalNote(pid);
      try {
        await api.resolveProposal(pid, false, note);
        showToast(note ? "已驳回提案并将你的馆规教训记入长期记忆" : "已驳回该项改动提案并记录偏好");
        if (activeDrawerMode === "briefing") await refreshActiveModeData();
      } catch (err) {
        showToast(err.user_hint || err.message || "驳回未完成，已恢复提案为待处理", { kind: "error" });
      }
      renderAssistantDrawer();
    });
  });

  const submitQuestion = (rawText) => {
    if (_drawerSendingLock) return;
    const text = String(rawText || "").trim().slice(0, 800);
    if (!text) return;
    const executeTurn = async () => {
      if (_drawerSendingLock) return;
      _drawerSendingLock = true;
      lastCapturedMemories = [];
      lastToolStep = "";
      const clientTurnId = `turn_c_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
      _activeTurn = {
        turnId: clientTurnId,
        role: activeRole,
        sessionId: assistantSessionIds[activeRole] || "",
        streamText: "",
        gotDelta: false,
        cancelRequested: false,
      };
      store.state.assistantSessions[activeRole] = store.state.assistantSessions[activeRole] || [];
      store.state.assistantSessions[activeRole].push({ sender: "user", role: activeRole, text });
      _startThinkingIndicator(names[activeRole] || "馆长");
      renderAssistantDrawer();
      const preStream = dlg.querySelector("#assistantStream");
      if (preStream) preStream.scrollTop = preStream.scrollHeight;
      try {
        if (api.liveAvailable) {
          try {
            const liveRes = await api.assistantChat({
              role: activeRole,
              session_id: assistantSessionIds[activeRole] || undefined,
              work_id: ctx.work_id,
              spoiler_chunk_cap: ctx.chunk_idx ?? 0,
              message: text,
              context: { page: ctx.page, work_id: ctx.work_id, chunk_idx: ctx.chunk_idx },
              client_turn_id: clientTurnId,
            });
            if (liveRes?.session_id) {
              assistantSessionIds[activeRole] = liveRes.session_id;
              if (_activeTurn) _activeTurn.sessionId = liveRes.session_id;
              try {
                window.localStorage.setItem("chuanshu.assistant.sessions.v1", JSON.stringify(assistantSessionIds));
              } catch (_err) {
                // 本地存储不可用时仍保留当前页面会话。
              }
            }
            _thinkingState.progressPct = 100;
            _updateThinkingDomInPlace();
            if (liveRes?.offline) {
              pendingL2Action = null;
              lastToolStep = "";
              lastCapturedMemories = [];
            }
            const liveOffline = Boolean(liveRes?.offline || /已下线/.test(String(liveRes?.reply || "")));
            if (Array.isArray(liveRes?.captured_memories) && liveRes.captured_memories.length > 0) {
              lastCapturedMemories = liveRes.captured_memories;
            }
            if (Array.isArray(liveRes?.tool_calls) && liveRes.tool_calls.length > 0) {
              const tc = liveRes.tool_calls.map((x) => `${x.action}(${x.tier || "L1"})`).join(" → ");
              lastToolStep = `执行动作链：${tc}`;
            }
            if (liveRes?.boss_report) {
              _briefingCache = liveRes.boss_report;
            }
            if (liveRes?.l2_action_card) {
              const card = liveRes.l2_action_card;
              pendingL2Action = {
                title: card.title,
                desc: card.desc,
                run: async () => {
                  const execRes = await api.executeAssistantL2Action(card.action, card.args || {});
                  if (card.action === "switch_model") {
                    showToast(`已切换本地主力模型为 ${execRes.active_model || card.args?.model_name}`);
                  } else if (card.action === "dispatch_librarian_patrol_plan") {
                    showToast(
                      `馆长派单已执行：排入 ${execRes.enqueued_count || 0} 项任务，归并 ${execRes.reclustered_works || 0} 部关联作品`
                    );
                  } else {
                    showToast("已按确认卡执行后台调度指令");
                  }
                },
              };
            }
            store.state.assistantSessions[activeRole] = store.state.assistantSessions[activeRole] || [];
            const list = store.state.assistantSessions[activeRole];
            const replyText = liveRes?.reply || "已执行完成。";
            if (!list.length || list[list.length - 1].text !== replyText) {
              list.push({
                sender: "agent",
                role: activeRole,
                text: replyText,
                offline: liveOffline,
                canceled: Boolean(liveRes?.canceled),
              });
            } else if (liveRes?.canceled && list.length) {
              list[list.length - 1].canceled = true;
            }
          } catch (err) {
            store.state.assistantSessions[activeRole].push({
              sender: "agent",
              role: activeRole,
              text: `执行提示：${err.user_hint || err.message}`,
            });
          }
        } else {
          const res = handleOfflineCommand(text, ctx);
          store.state.assistantSessions[activeRole].push({ sender: "agent", role: activeRole, text: res.reply, offline: true });
        }
      } finally {
        _stopThinkingIndicator();
        _drawerSendingLock = false;
        _activeTurn = null;
        renderAssistantDrawer();
        const stream = dlg.querySelector("#assistantStream");
        if (stream) stream.scrollTop = stream.scrollHeight;
      }
    };

    if (store.state.settings.cloud_enabled && store.state.settings.cloud_usage !== "off") {
      openCloudConfirmModal({
        provider: "deepseek",
        baseUrl: "api.deepseek.com/v1",
        charsCount: text.length + 1420,
        purpose: `${names[activeRole]}指令对话`,
        onConfirm: executeTurn,
      });
    } else {
      executeTurn();
    }
  };


  dlg.querySelector("#assistantChatForm")?.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const inp = dlg.querySelector("#assistantInput");
    if (inp?.value.trim()) {
      submitQuestion(inp.value.trim());
    }
  });

  if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.5 } });
}

export async function openAssistantDrawer(forceRole = null, forceMode = null) {
  if (forceRole) activeRole = forceRole;
  if (forceMode) {
    activeDrawerMode = forceMode;
  } else if (activeRole === "companion") {
    activeDrawerMode = "chat";
  }
  const dlg = document.getElementById("assistantDrawer");
  if (!dlg) return;
  if (dlg.dataset.backdropWired !== "1") {
    dlg.dataset.backdropWired = "1";
    dlg.addEventListener("click", (ev) => {
      if (ev.target === dlg) dlg.close();
    });
  }
  if (api.liveAvailable) {
    try {
      const jobsRes = await api.getAssistantJobs();
      const running = (jobsRes?.jobs || []).filter((j) => j && j.status === "running");
      _bgJobs = {};
      for (const j of running) {
        if (j.kind) _bgJobs[j.kind] = j;
      }
    } catch (_err) {}
  }
  await refreshActiveModeData();
  renderAssistantDrawer();
  if (!dlg.open) dlg.showModal();
  const stream = dlg.querySelector("#assistantStream");
  if (stream && activeDrawerMode === "chat") stream.scrollTop = stream.scrollHeight;
}

bus.on("store.changed", () => syncAssistantFabBadge());
bus.on("assistant.tool_step", (evt) => {
  if (!_thinkingState.active) return;
  if (_activeTurn) {
    if (evt?.turn_id && evt.turn_id !== _activeTurn.turnId) return;
    if (evt?.role && evt.role !== _activeTurn.role) return;
    if (!evt?.turn_id && evt?.session_id && _activeTurn.sessionId && evt.session_id !== _activeTurn.sessionId) return;
  }
  if (evt?.summary && !(_activeTurn && _activeTurn.gotDelta)) _thinkingState.stepText = String(evt.summary);
  _updateThinkingDomInPlace();
});
bus.on("assistant.token", (evt) => {
  if (!_thinkingState.active || !_activeTurn) return;
  if (evt?.turn_id && evt.turn_id !== _activeTurn.turnId) return;
  if (evt?.role && evt.role !== _activeTurn.role) return;
  if (evt?.reset) {
    _resetStreamingBubble();
    return;
  }
  if (evt?.final) {
    const finalText = String(evt.text || "");
    if (finalText && _activeTurn.gotDelta) {
      _activeTurn.streamText = finalText;
      _paintStreamingBubble();
    }
    return;
  }
  const delta = String(evt?.delta || "");
  if (!delta) return;
  _activeTurn.gotDelta = true;
  _activeTurn.streamText += delta;
  _paintStreamingBubble();
});
bus.on("autopilot.activity", (evt) => {
  api.scheduleLiveSync(120);
  if (evt?.kind === "inbox_auto_ingested" && evt?.count > 0) {
    showToast(`智能馆长已自动从 输入/ 接管 ${evt.count} 本新书并启动后台全自动梳理`, {
      kind: "info",
      isBackground: true,
    });
  }
});
bus.on("proposal.updated", () => syncAssistantFabBadge());
bus.on("steward.report_ready", (evt) => {
  _lastStewardEventAt = Date.now();
  delete _bgJobs.shift;
  syncAssistantFabBadge();
  showToast(evt?.headline ? `馆长呈交新简报：${evt.headline.slice(0, 34)}…` : "馆长已完成空闲轮班并呈交定时述职简报", {
    kind: "info",
    isBackground: true,
  });
  if (activeDrawerMode === "briefing" || activeDrawerMode === "mailbox") {
    refreshActiveModeData().then(() => {
      if (document.getElementById("assistantDrawer")?.open) renderAssistantDrawer();
    });
  }
});
bus.on("steward.dream_completed", (evt) => {
  _lastStewardEventAt = Date.now();
  delete _bgJobs.dream;
  if (activeDrawerMode === "memories") {
    refreshActiveModeData().then(() => renderAssistantDrawer());
  }
  showToast(
    evt?.diary_narrative ? `做梦完成：${evt.diary_narrative.slice(0, 36)}…` : "已完成夜间三阶做梦记忆筛洗",
    { kind: "info", isBackground: true }
  );
});
bus.on("steward.job_started", (evt) => {
  if (!evt?.kind) return;
  _bgJobs[evt.kind] = { job_id: evt.job_id || "", kind: evt.kind, status: "running", label: evt.label || "" };
  if (document.getElementById("assistantDrawer")?.open) renderAssistantDrawer();
});
bus.on("steward.job_completed", async (evt) => {
  if (!evt?.kind) return;
  delete _bgJobs[evt.kind];
  if (!evt.ok) {
    showToast(`${evt.kind === "dream" ? "后台做梦整理" : "后台轮班巡检"}未完成：${evt.error || "未知原因"}`, { kind: "warn", isBackground: true });
  } else {
    if (activeDrawerMode === "briefing" || activeDrawerMode === "mailbox" || activeDrawerMode === "memories") {
      try {
        await refreshActiveModeData();
      } catch (_err) {}
    }
    if (evt.summary && Date.now() - _lastStewardEventAt > 1500) {
      showToast(evt.summary, { kind: "info", isBackground: true });
    }
  }
  if (document.getElementById("assistantDrawer")?.open) renderAssistantDrawer();
});
