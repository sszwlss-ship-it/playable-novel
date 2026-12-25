/* ==========================================================================
   store.js —— 响应式内存仓库、注意力收件箱聚合与操作快照撤销引擎（AC-05）
   ========================================================================== */

import { createInitialDemoState } from "./demo-data.js";
import { bus } from "./events.js";

const STORAGE_KEY = "chuanshu_v24_ui_prefs";

class Store {
  constructor() {
    this.state = createInitialDemoState();
    this.snapshots = new Map();
    this.shelfMemory = {
      scrollY: 0,
      channel: "all",
      q: "",
      tags: [],
      excludeTags: [],
      tagMode: "facet_and",
      facetTab: "all",
      pitfallMode: false,
      showAllVocab: false,
      sort: "recent",
      recommendTag: "殿堂封神榜",
    };
    this._restorePrefs();
  }

  _restorePrefs() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      const saved = JSON.parse(raw);
      if (saved && typeof saved === "object") {
        if (saved.assistant_names) {
          Object.assign(this.state.settings.assistant_names, saved.assistant_names);
        }
        if (Array.isArray(saved.shelf_rows) && saved.shelf_rows.length) {
          this.state.settings.shelf_rows = saved.shelf_rows;
        }
        if (typeof saved.reader_font_size === "number") {
          this.state.settings.reader_font_size = saved.reader_font_size;
        }
      }
    } catch (e) {}
  }

  persistPrefs() {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          assistant_names: this.state.settings.assistant_names,
          shelf_rows: this.state.settings.shelf_rows,
          reader_font_size: this.state.settings.reader_font_size,
        })
      );
    } catch (e) {}
  }

  getActiveWorks() {
    return this.state.works.filter((w) => !w.deleted_at);
  }

  getWork(workId) {
    return this.state.works.find((w) => w.work_id === workId && !w.deleted_at) || null;
  }

  /* 统一聚合 GET /api/v2/attention-inbox（04 §7.7 & 06 §6.1）：
     书架顶栏胶囊计数与任务页第一层共用同一份数据源 */
  getAttentionInbox() {
    const inbox = this.state.attentionInbox;
    if (this.state.liveBackend && inbox) {
      const actionsByKind = {
        intake: [{ key: "open_group_review", label: "查看书组" }],
        failed_task: [
          { key: "retry_task", label: "重试任务" },
          { key: "switch_gemma_retry", label: "切 gemma12b 重试" },
        ],
        proposal: [
          { key: "approve_proposal", label: "同意执行" },
          { key: "reject_proposal", label: "不同意" },
        ],
      };
      const items = inbox.items.map((item) => ({
        ...item,
        actions: item.kind === "draft_chunks" ? [
          { key: "approve_all_drafts", label: `一键确认这 ${item.draft_count} 片` },
          { key: "open_reader", label: "去阅读页逐片审阅" },
        ] : actionsByKind[item.kind] || [],
      }));
      return { count: inbox.count, items, breakdown: inbox.breakdown };
    }
    const items = [];

    for (const item of this.state.intakePending) {
      if (item.status === "awaiting_approval") {
        items.push({
          kind: "intake",
          id: item.edition_id,
          work_id: item.proposal.matched_work_id || null,
          title: `《${item.filename}》待确认书系归属`,
          detail: item.proposal.reason,
          actions: [
            { key: "open_group_review", label: "查看书组" },
          ],
        });
      }
    }

    for (const t of this.state.tasks) {
      if (t.waits_for_person === 1 && t.state === "failed") {
        items.push({
          kind: "failed_task",
          id: t.task_id,
          work_id: t.work_id,
          title: `《${t.work_title}》第 ${(t.chunk_idx ?? 0) + 1} 片连续两次超时已暂停`,
          detail: t.error_detail || "连续重试两次未过校验，已冻结自动重试等你拍板",
          actions: [
            { key: "retry_task", label: "重试这一片" },
            { key: "switch_gemma_retry", label: "切 gemma12b 重试" },
          ],
        });
      }
    }

    for (const w of this.getActiveWorks()) {
      const st = this.state.structures[w.work_id];
      if (!st) continue;
      const drafts = st.chunks.filter((c) => c.recap_state === "draft_ready");
      if (drafts.length > 0) {
        items.push({
          kind: "draft_chunks",
          id: w.work_id,
          work_id: w.work_id,
          title: `《${w.title}》有 ${drafts.length} 片故事脉络待确认`,
          detail: `第 ${drafts.map((c) => c.chunk_idx + 1).join("、")} 片质量分均 ≥87 分，确认后即可解锁下游关系与人物档案更新`,
          actions: [
            { key: "approve_all_drafts", label: `一键确认这 ${drafts.length} 片` },
            { key: "open_reader", label: "去阅读页逐片审阅" },
          ],
        });
      }
    }

    for (const p of this.state.proposals) {
      if (p.status === "pending") {
        items.push({
          kind: "proposal",
          id: p.proposal_id,
          work_id: null,
          title: `改动提案：${p.title}`,
          detail: `${p.reason}（${p.impact.summary}）`,
          actions: [
            { key: "approve_proposal", label: "同意执行" },
            { key: "reject_proposal", label: "不同意" },
          ],
        });
      }
    }

    const breakdown = { proposal: 0, failed_task: 0, intake: 0, draft_chunks: 0 };
    for (const it of items) {
      if (it.kind in breakdown) breakdown[it.kind] += 1;
    }
    return {
      count: items.length,
      items,
      breakdown,
    };
  }

  /* 记录可逆操作快照（支持 POST /api/v2/operation-log/{op_id}/undo） */
  recordOperation(actionType, summary, undoFn, sourceLayer = "human") {
    const opId = "op_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 6);
    if (typeof undoFn === "function") {
      this.snapshots.set(opId, undoFn);
    }
    const entry = {
      op_id: opId,
      action_type: actionType,
      summary,
      source_layer: sourceLayer,
      created_at: new Date().toISOString(),
      undone: false,
      can_undo: typeof undoFn === "function",
    };
    this.state.operationLog.unshift(entry);
    bus.emit("store.changed", { reason: actionType, opId });
    return entry;
  }

  undoOperation(opId) {
    const entry = this.state.operationLog.find((o) => o.op_id === opId);
    if (!entry || !entry.can_undo || entry.undone) {
      return { ok: false, user_hint: "该条记录不支持撤销或已被撤销" };
    }
    const fn = this.snapshots.get(opId);
    if (!fn) {
      return { ok: false, user_hint: "该初始历史记录无内存快照，仅本次会话内产生的新操作可现场回滚" };
    }
    fn();
    entry.undone = true;
    this.snapshots.delete(opId);
    bus.emit("store.changed", { reason: "undo", opId });
    return { ok: true, summary: entry.summary };
  }
}

export const store = new Store();
