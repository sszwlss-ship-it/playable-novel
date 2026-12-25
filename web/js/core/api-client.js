/* ==========================================================================
   api-client.js —— 穿书 2.0 API v2 客户端（04_接口约定.md）
   --------------------------------------------------------------------------
   双模自适应：
   1. 本机服务运行（127.0.0.1:8766）：自动连接 /api/v2/* 与 SSE /api/v2/events/stream，
      所有写请求强制附加同源防护头 `X-Chuanshu: 1`，并支持单书详情按需懒加载与 SSE 去抖同步。
   2. 未连接本机服务时保留已加载的资料，写操作提示连接后重试。
   ========================================================================== */

import { store } from "./store.js";
import { bus } from "./events.js";
import { router } from "./router.js";

const WRITE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

class ApiClient {
  constructor() {
    this.isPreviewOnly = Boolean(window.__CHUANSHU_CANVAS_PREVIEW__);
    this.liveAvailable = false;
    this._loadedWorkBundles = new Set();
    this._personPreviews = new Map();
    this._workReadingCache = new Map();
    this._attentionRefreshTimer = null;
    this._queueRefreshTimer = null;
    this._taskUpdateVersion = 0;
    this._syncDebounceTimer = null;
    this._syncInFlight = null;
    this._writeInFlight = new Map();
    this.networkLost = false;
    this._reconnectTimer = null;
  }

  async init() {
    if (this.isPreviewOnly || location.protocol === "file:") {
      this.liveAvailable = false;
      store.state.liveBackend = false;
      return;
    }
    let snap;
    try {
      const focusWid = router.current?.params?.workId || "";
      const qs = focusWid ? `?focus_work=${encodeURIComponent(focusWid)}` : "";
      const res = await fetch(`/api/v2/bootstrap${qs}`, { method: "GET" });
      if (!res.ok) throw new Error("无法读取书库");
      snap = await res.json();
    } catch {
      this._markNetworkLost();
      return;
    }
    this.liveAvailable = true;
    this._applyLiveSnapshot(snap);
    bus.on("work.stage_changed", (data) => this.applyWorkStageChanged(data));
    bus.on("proposal.updated", () => this.scheduleLiveSync());
    bus.on("task.updated", (event) => this.applyTaskUpdate(event));
    for (const name of ["task.queue_changed", "series.queue_changed", "series.work_blocked"]) {
      bus.on(name, () => this.scheduleQueueRefresh());
    }
    for (const name of [
      "library.title_grouping_completed", "library.title_grouping_updated", "library.review_queue_updated",
    ]) {
      bus.on(name, () => this.scheduleAttentionRefresh());
    }
    bus.on("autopilot.activity", (event) => {
      if (event?.kind === "inbox_auto_ingested") this.scheduleAttentionRefresh();
    });
    bus.on("connection.changed", ({ reconnected }) => {
      if (reconnected) {
        this.scheduleQueueRefresh();
        this.scheduleAttentionRefresh();
      }
    });
    bus.on("extension.updated", () => this.scheduleLiveSync());
    bus.on("steward.report_ready", (data) => {
      store.state.bossReportSummary = {
        unread_count: (store.state.bossReportSummary?.unread_count || 0) + 1,
        latest: { ...(store.state.bossReportSummary?.latest || {}), ...(data || {}), is_read: false },
      };
      bus.emit("store.changed", { reason: "steward_report_ready" });
    });
    bus.on("steward.report_read", () => {
      if (store.state.bossReportSummary) store.state.bossReportSummary.unread_count = 0;
      bus.emit("store.changed", { reason: "steward_report_read" });
    });
    bus.on("gpu.state_changed", (data) => {
      if (data && typeof data === "object") {
        Object.assign(store.state.scheduler, data);
        if (data.state) store.state.scheduler.gpu_state = data.state;
      }
    });
    if (this.networkLost) this._markNetworkRecovered();
    else bus.connectSSE("/api/v2/events/stream");
  }

  applyTaskUpdate(event) {
    if (!event?.task_id) return;
    this._taskUpdateVersion++;
    const task = store.state.tasks.find((item) => item.task_id === event.task_id);
    const state = event.state || event.status;
    if (task) {
      if (state) task.state = state;
      task.progress = {
        cur: event.cur ?? task.progress?.cur ?? 0,
        total: event.total ?? task.progress?.total ?? 0,
        note: event.note ?? task.progress?.note ?? "",
      };
      if (event.required_model) task.required_model = event.required_model;
    }
    const scheduler = store.state.scheduler;
    if (state === "running" && event.work_title != null) scheduler.current = { ...event };
    if (scheduler.current?.task_id === event.task_id) {
      if (state && state !== "running") scheduler.current = null;
      else {
        for (const key of ["cur", "total", "note", "chunk_idx"]) {
          if (event[key] != null) scheduler.current[key] = event[key];
        }
      }
    }
    if (!task || state !== "running") this.scheduleQueueRefresh();
    if (["failed", "completed", "partial_failed", "approved"].includes(state)) this.scheduleAttentionRefresh();
    bus.emit("store.changed", {
      reason: "task_progress", work_id: event.work_id, stage: event.stage_key ?? task?.stage_key, status: state,
    });
  }

  scheduleQueueRefresh() {
    if (this._queueRefreshTimer) return;
    this._queueRefreshTimer = setTimeout(async () => {
      this._queueRefreshTimer = null;
      const version = this._taskUpdateVersion;
      try {
        const [tasks, scheduler] = await Promise.all([
          this._requestLive("GET", "/api/v2/tasks"),
          this._requestLive("GET", "/api/v2/scheduler"),
        ]);
        if (version !== this._taskUpdateVersion) {
          this.scheduleQueueRefresh();
          return;
        }
        store.state.tasks = tasks.items;
        store.state.scheduler = scheduler;
        bus.emit("store.changed", { reason: "task_queue_updated" });
      } catch {
        // 下次队列通知或重连后重试。
      }
    }, 350);
  }

  _applyLiveSnapshot(snap) {
    if (!snap || typeof snap !== "object") return;
    store.state.liveBackend = true;
    const directKeys = [
      "scheduler", "settings", "models", "comfy", "taxonomy", "shelfTagCounts", "prompts", "doctor",
      "series", "works", "intakePending", "tasks", "proposals", "operationLog",
      "modelCalls", "extensionDefinitions", "extensionValues", "bossReportSummary", "attentionInbox",
    ];
    for (const k of directKeys) {
      if (snap[k] !== undefined) {
        store.state[k] = snap[k];
      }
    }
    const activeWorkIds = new Set((snap.works || []).map((w) => w.work_id));
    for (const mapKey of ["structures", "dualViews", "relations", "persons"]) {
      if (snap[mapKey] && typeof snap[mapKey] === "object") {
        const prev = store.state[mapKey] || {};
        const cleanedPrev = {};
        if (mapKey === "dualViews") {
          Object.assign(cleanedPrev, prev);
        } else {
          for (const [k, v] of Object.entries(prev)) {
            if (activeWorkIds.has(k)) cleanedPrev[k] = v;
          }
        }
        store.state[mapKey] = { ...cleanedPrev, ...snap[mapKey] };
      }
    }
    if (snap.assistantSessions && typeof snap.assistantSessions === "object") {
      for (const role of ["steward", "classifier", "writer", "companion"]) {
        const incoming = snap.assistantSessions[role];
        store.state.assistantSessions[role] = Array.isArray(incoming) ? incoming : [];
      }
    }
    if (typeof snap.shelfMainTotal === "number") store.state.shelfMainTotal = snap.shelfMainTotal;
    if (typeof snap.worksTotal === "number") store.state.worksTotal = snap.worksTotal;
    if (typeof snap.seriesTotal === "number") store.state.seriesTotal = snap.seriesTotal;
    if (Array.isArray(snap.loadedWorkBundles)) {
      snap.loadedWorkBundles.forEach((wid) => {
        this._loadedWorkBundles.add(wid);
        this.touchReadingBundle(wid);
      });
      this.pruneReadingCache();
    }
  }

  scheduleAttentionRefresh() {
    if (this._attentionRefreshTimer) return;
    this._attentionRefreshTimer = setTimeout(async () => {
      this._attentionRefreshTimer = null;
      try {
        store.state.attentionInbox = await this._requestLive("GET", "/api/v2/attention-inbox");
        bus.emit("store.changed", { reason: "attention_updated" });
      } catch (error) {
        // 后续任务通知或页面刷新会重试。
      }
    }, 500);
  }

  touchReadingBundle(workId) {
    const chunks = store.state.structures[workId]?.chunks || [];
    const oldIds = this._workReadingCache.get(workId) || [];
    const currentIds = new Set(chunks.map((chunk) => chunk.chunk_id));
    for (const id of oldIds) {
      if (!currentIds.has(id)) delete store.state.dualViews[id];
    }
    this._workReadingCache.delete(workId);
    this._workReadingCache.set(workId, currentIds);
  }

  pruneReadingCache() {
    const active = router.current?.params?.workId;
    for (const [workId, chunks] of this._workReadingCache) {
      if (this._workReadingCache.size <= 6) break;
      if (workId === active) continue;
      for (const id of chunks) delete store.state.dualViews[id];
      this._workReadingCache.delete(workId);
      this._loadedWorkBundles.delete(workId);
    }
  }

  applyWorkStageChanged(data) {
    // 增量推送：只局部更新这一本书的阶段状态，不再为了一个任务事件全量拉 bootstrap。
    if (!this.liveAvailable || !data || !data.work_id) return;
    if (["recap", "graph", "dossier", "work_details", "synopsis", "book_intro"].includes(data.stage)
      && ["completed", "approved", "partial_failed"].includes(data.status)) {
      this._loadedWorkBundles.delete(data.work_id);
      bus.emit("work.bundle_changed", { workId: data.work_id, stage: data.stage });
    }
    if (data.stage === "recap" && ["completed", "failed", "partial_failed"].includes(data.status)) {
      this.scheduleAttentionRefresh();
    }
    const work = (store.state.works || []).find((w) => w.work_id === data.work_id);
    if (!work) return;
    const stateMap = {
      running: "running",
      queued: "queued",
      completed: "completed",
      failed: "failed",
      paused: "queued",
      partial_failed: "partial_failed",
    };
    const nextState = stateMap[data.status] || data.status;
    if (Array.isArray(work.stages)) {
      const st = work.stages.find((s) => s.key === data.stage);
      if (st) st.state = nextState;
    }
    if (typeof data.score === "number" && data.score > 0) {
      work.quality_score = data.score;
    }
    bus.emit("store.changed", {
      reason: "work_stage_changed",
      work_id: data.work_id,
      stage: data.stage,
      status: data.status,
    });
  }

  scheduleLiveSync(delayMs = 240) {
    if (!this.liveAvailable) return;
    clearTimeout(this._syncDebounceTimer);
    this._syncDebounceTimer = setTimeout(() => {
      this.syncFromLive();
    }, delayMs);
  }

  async syncFromLive() {
    if (!this.liveAvailable) return;
    if (this._syncInFlight) return this._syncInFlight;
    this._syncInFlight = (async () => {
      try {
        const focusWid = router.current?.params?.workId || "";
        const qs = focusWid ? `?focus_work=${encodeURIComponent(focusWid)}` : "?light=1";
        const version = this._taskUpdateVersion;
        const snap = await this._requestLive("GET", `/api/v2/bootstrap${qs}`);
        if (version !== this._taskUpdateVersion) {
          delete snap.tasks;
          delete snap.scheduler;
        }
        this._applyLiveSnapshot(snap);
        bus.emit("store.changed", { reason: "live_sync" });
      } catch (e) {
        // 静默忽略短暂网络抖动
      } finally {
        this._syncInFlight = null;
      }
    })();
    return this._syncInFlight;
  }

  async ensureWorkLoaded(workId, { force = false } = {}) {
    if (!this.liveAvailable || !workId) return;
    const hasDual = (() => {
      const st = store.state.structures[workId];
      const firstCid = st?.chunks?.[0]?.chunk_id;
      return Boolean(firstCid && store.state.dualViews[firstCid]);
    })();
    const hasRel = Boolean(store.state.relations[workId]);
    const hasPersons = Array.isArray(store.state.persons[workId]);
    if (!force && this._loadedWorkBundles.has(workId) && hasDual && hasRel && hasPersons) {
      this.touchReadingBundle(workId);
      return;
    }
    try {
      if (!store.getWork(workId)) {
        const wCard = await this._requestLive("GET", `/api/v2/works/${encodeURIComponent(workId)}`);
        if (wCard && wCard.work_id) {
          store.state.works.push(wCard);
        }
      }
      const bundle = await this._requestLive("GET", `/api/v2/works/${encodeURIComponent(workId)}/bundle`);
      if (bundle) {
        if (Array.isArray(bundle.extensionValues)) {
          const chunks = new Set([
            ...(store.state.structures[workId]?.chunks || []),
            ...(bundle.structure?.chunks || []),
          ].map((chunk) => chunk.chunk_id));
          const people = new Set([
            ...(store.state.persons[workId] || []),
            ...(bundle.persons || []),
          ].map((person) => person.entity_id));
          const otherValues = (store.state.extensionValues || []).filter((value) => {
            if (value.target_kind === "work") return value.target_id !== workId;
            if (value.target_kind === "chunk") return !chunks.has(value.target_id);
            if (value.target_kind === "entity") return !people.has(value.target_id);
            return true;
          });
          store.state.extensionValues = [...otherValues, ...bundle.extensionValues];
        }
        if (bundle.structure) store.state.structures[workId] = bundle.structure;
        if (bundle.dualViews) Object.assign(store.state.dualViews, bundle.dualViews);
        if (bundle.relations) store.state.relations[workId] = bundle.relations;
        if (bundle.persons) store.state.persons[workId] = bundle.persons;
        this._loadedWorkBundles.add(workId);
        this.touchReadingBundle(workId);
        this.pruneReadingCache();
        if (this.hasPersonPreview(workId)) await this.refreshPersonPreview(workId);
      }
    } catch (e) {}
  }

  _markNetworkLost() {
    if (!this.networkLost) {
      this.networkLost = true;
      store.state.networkOffline = true;
      bus.emit("connection.changed", { connected: false, reconnected: false });
      this._startReconnectLoop();
    }
  }

  _markNetworkRecovered() {
    if (this.networkLost) {
      this.networkLost = false;
      store.state.networkOffline = false;
      clearInterval(this._reconnectTimer);
      this._reconnectTimer = null;
      bus.connectSSE("/api/v2/events/stream");
      bus.emit("connection.changed", { connected: true, reconnected: true });
    }
  }

  _startReconnectLoop() {
    if (this._reconnectTimer) return;
    this._reconnectTimer = setInterval(() => this.reconnect(), 2500);
  }

  async reconnect() {
    if (this._reconnectInFlight) return;
    this._reconnectInFlight = true;
    try {
      if (!this.liveAvailable) {
        await this.init();
      } else {
        await this.syncFromLive();
      }
    } finally {
      this._reconnectInFlight = false;
    }
  }

  _requireBackend() {
    if (this.liveAvailable && !this.networkLost) return;
    throw new Error("请先连接本地书库服务，再重试此操作");
  }

  async _requestLive(method, path, body = null) {
    const isWrite = WRITE_METHODS.has(method);
    const flightKey = isWrite ? `${method}:${path}:${body ? JSON.stringify(body).slice(0, 240) : ""}` : "";
    if (isWrite && this._writeInFlight.has(flightKey)) {
      return this._writeInFlight.get(flightKey);
    }

    const runFetch = async () => {
      const headers = { Accept: "application/json" };
      if (isWrite) {
        headers["X-Chuanshu"] = "1";
      }
      const opts = { method, headers };
      if (body !== null) {
        headers["Content-Type"] = "application/json";
        opts.body = JSON.stringify(body);
      }
      let res;
      try {
        res = await fetch(path, opts);
      } catch (netErr) {
        this._markNetworkLost();
        const err = new Error("本地服务连接中断，正在自动重连…");
        err.user_hint = "本地服务暂时断线，页面数据已保护，恢复后自动同步";
        throw err;
      }
      if (res.status === 502 || res.status === 503 || res.status === 504) {
        this._markNetworkLost();
        const err = new Error("本地服务繁忙或离线，正在自动重连…");
        err.user_hint = "检测到网络或服务闪断，系统正在后台重连恢复";
        throw err;
      }
      this._markNetworkRecovered();
      if (!res.ok) {
        let errBody = {};
        try {
          errBody = await res.json();
        } catch (e) {}
        const err = new Error(errBody.user_hint || errBody.title || "请求未通过校验");
        err.user_hint = errBody.user_hint || "建议检查当前片确认状态后重试";
        err.detail = errBody.detail || "";
        err.title = errBody.title || "";
        err.code = errBody.code || res.status;
        throw err;
      }
      return res.json();
    };

    if (!isWrite) return runFetch();
    const p = runFetch().finally(() => {
      setTimeout(() => this._writeInFlight.delete(flightKey), 280);
    });
    this._writeInFlight.set(flightKey, p);
    return p;
  }

  /* ---------- 二、书架与作品 ---------- */
  async getShelf({ q = "", channel = "all", tags = [], excludeTags = [], tagMode = "facet_and", sort = "recent", limit = 48, offset = 0 } = {}) {
    if (this.liveAvailable) {
      const sp = new URLSearchParams();
      if (q) sp.set("q", q);
      if (channel && channel !== "all") sp.set("channel", channel);
      tags.forEach((t) => sp.append("tag", t));
      (excludeTags || []).forEach((t) => sp.append("exclude_tag", t));
      if (tagMode) sp.set("tag_mode", tagMode);
      if (sort) sp.set("sort", sort);
      sp.set("limit", String(limit));
      sp.set("offset", String(offset));
      try {
        const res = await this._requestLive("GET", `/api/v2/shelf?${sp.toString()}`);
        if (res?.tag_counts && typeof res.tag_counts === "object") {
          store.state.shelfTagCounts = res.tag_counts;
        }
        if (Array.isArray(res?.items) && res.items.length > 0) {
          if ((store.state.worksTotal || 0) > 240 && offset === 0 && !q && (!tags || !tags.length) && (!excludeTags || !excludeTags.length)) {
            // 万书模式下保持内存 store.state.works 精简（<= 200 张活跃卡），彻底防止 DOM 与 JS 内存膨胀！
            const keep = new Map(res.items.map((w) => [w.work_id, w]));
            for (const oldW of (store.state.works || []).slice(0, 96)) {
              if (!keep.has(oldW.work_id)) keep.set(oldW.work_id, oldW);
            }
            store.state.works = Array.from(keep.values());
          } else {
            const byId = new Map((store.state.works || []).map((w) => [w.work_id, w]));
            res.items.forEach((w) => byId.set(w.work_id, w));
            store.state.works = Array.from(byId.values());
          }
        }
        return res;
      } catch (e) {
        // 断网期间优雅回退本地已缓存书架，零未捕获异常！
      }
    }

    let items = store.getActiveWorks().filter((w) => !w.hidden_in_main_grid).map((w) => ({ ...w, matched_member: null }));
    const kw = q.trim().toLowerCase();
    if (kw) {
      items = items.filter((w) => {
        const directHit =
          w.title.toLowerCase().includes(kw) ||
          w.author.toLowerCase().includes(kw) ||
          (w.tags || []).some((t) => t.toLowerCase().includes(kw));
        let innerMatch = null;
        if (w.series_id) {
          const ser = store.state.series.find((s) => s.series_id === w.series_id);
          if (ser) {
            for (const m of ser.members) {
              const titleHit = m.work_id !== w.work_id && m.title.toLowerCase().includes(kw);
              const edHit = (m.editions || []).find((ed) => (ed.original_filename || "").toLowerCase().includes(kw));
              if (titleHit || edHit) {
                innerMatch = {
                  title: m.title,
                  work_kind: m.work_kind,
                  continuity_lane: m.continuity_lane,
                  hit_filename: edHit ? edHit.original_filename : null,
                };
                break;
              }
            }
          }
        }
        if (innerMatch) {
          w.matched_member = innerMatch;
          return true;
        }
        return directHit;
      });
    }
    if (channel === "literary" || channel === "webnovel") {
      items = items.filter((w) => w.channel === channel);
    } else if (channel === "grouped") {
      items = items.filter((w) => (w.family_count || 1) >= 2);
    } else if (channel === "ungrouped") {
      items = items.filter((w) => !w.series_id || (w.family_count || 1) <= 1);
    }
    if (excludeTags && excludeTags.length > 0) {
      items = items.filter((w) => !(w.tags || []).some((t) => excludeTags.includes(t)));
    }
    if (tags.length > 0) {
      if (tagMode === "facet_and" && tags.length > 1) {
        const dimOf = {};
        for (const d of (store.state.taxonomy?.dimensions || [])) {
          for (const opt of (d.options || [])) dimOf[opt] = d.key;
        }
        const groups = {};
        for (const t of tags) {
          const dk = dimOf[t] || "core_tags";
          if (!groups[dk]) groups[dk] = [];
          groups[dk].push(t);
        }
        items = items.filter((w) => {
          const wtags = w.tags || [];
          return Object.values(groups).every((grp) => grp.some((t) => wtags.includes(t)));
        });
      } else {
        items = items.filter((w) => (w.tags || []).some((t) => tags.includes(t)));
      }
    }
    items = items.slice().sort((a, b) => {
      if (sort === "chars") return (b.char_count || 0) - (a.char_count || 0);
      if (sort === "title") return a.title.localeCompare(b.title, "zh-CN");
      return 0;
    });
    return { items, total: items.length };
  }

  async getRecommend(tag = "") {
    if (this.liveAvailable) {
      try {
        const qs = tag ? `?tag=${encodeURIComponent(tag)}` : "";
        return await this._requestLive("GET", `/api/v2/shelf/recommend${qs}`);
      } catch (e) {}
    }
    const all = store.getActiveWorks().filter((w) => !w.hidden_in_main_grid);
    if (!tag || tag === "殿堂封神榜") {
      return { tag: "殿堂封神榜", items: all.filter((w) => (w.tags || []).includes("殿堂封神榜")).slice(0, 4) };
    }
    const matched = all.filter((w) => (w.tags || []).some((t) => t.includes(tag) || tag.includes(t)));
    return { tag, items: (matched.length ? matched : all).slice(0, 4) };
  }

  async patchWork(workId, patch) {
    this._requireBackend();
    const r = await this._requestLive("PATCH", `/api/v2/works/${encodeURIComponent(workId)}`, patch);
    await this.syncFromLive();
    return r;
  }

  async softDeleteWork(workId) {
    this._requireBackend();
    const r = await this._requestLive("DELETE", `/api/v2/works/${encodeURIComponent(workId)}?confirm=1`);
    await this.syncFromLive();
    return r;
  }

  async exportWorkMarkdownAsync(workId) {
    if (this.liveAvailable) {
      try {
        const res = await fetch(`/api/v2/works/${encodeURIComponent(workId)}/export?format=md`);
        if (res.ok) return await res.text();
      } catch (e) {}
    }
    return this.exportWorkMarkdown(workId);
  }

  exportWorkMarkdown(workId) {
    const work = store.getWork(workId);
    if (!work) return "";
    const st = store.state.structures[workId];
    const lines = [`# 《${work.title}》已确认故事脉络汇编`, `> 作者：${work.author}`, ""];
    if (st) {
      for (const ch of st.chunks.filter((c) => c.recap_state === "approved")) {
        const dv = store.state.dualViews[ch.chunk_id];
        lines.push(`## 第 ${ch.chunk_idx + 1} 片 · ${ch.recap_title}（${ch.chapter_range}）`);
        lines.push(dv ? dv.recap_markdown : "（已确认脉络正文）");
        lines.push("");
      }
    } else {
      lines.push(`导语：${work.logline}`);
    }
    return lines.join("\n");
  }

  /* ---------- 三、导入与分组确认 ---------- */
  async scanIntakeDir({ skipLlmFastMode = false } = {}) {
    this._requireBackend();
    const out = await this._requestLive("POST", "/api/v2/intake/scan", { skip_llm_fast_mode: skipLlmFastMode });
    await this.syncFromLive();
    return out;
  }

  /* ---------- 三·B 全馆标题初编组与审校闭环 ---------- */
  async getTitleGroupingGroups(runId = "", { kind = "", limit = 0, offset = 0 } = {}) {
    if (!this.liveAvailable) return { run: null, stats: {}, groups: [], pending_review: 0 };
    const query = new URLSearchParams();
    if (runId) query.set("run_id", runId);
    if (kind) query.set("kind", kind);
    if (limit) query.set("limit", String(limit));
    if (offset) query.set("offset", String(offset));
    return await this._requestLive("GET", "/api/v2/library/title-grouping/groups?" + query);
  }

  async runTitleGrouping({ useLlm = true, batchSize = 60 } = {}) {
    this._requireBackend();
    return await this._requestLive("POST", "/api/v2/library/title-grouping/run", {
      use_llm: useLlm,
      batch_size: batchSize,
    });
  }

  async confirmTitleGroup(groupId, { name = "", reason = "" } = {}) {
    return await this._requestLive(
      "POST",
      `/api/v2/library/title-grouping/groups/${encodeURIComponent(groupId)}/confirm`,
      { name, reason }
    );
  }

  async splitTitleGroup(groupId, { titleIds = [], name = "", reason = "" } = {}) {
    return await this._requestLive(
      "POST",
      `/api/v2/library/title-grouping/groups/${encodeURIComponent(groupId)}/split`,
      { title_ids: titleIds, name, reason }
    );
  }

  async getReviewQueue(status = "pending") {
    if (!this.liveAvailable) return { items: [] };
    return await this._requestLive("GET", `/api/v2/review/queue?status=${encodeURIComponent(status)}`);
  }

  async resolveReviewItem(itemId, { status = "resolved", reason = "" } = {}) {
    return await this._requestLive(
      "POST",
      `/api/v2/review/queue/${encodeURIComponent(itemId)}/resolve`,
      { status, reason }
    );
  }

  async uploadFiles(fileList, { skipLlmFastMode = false, onProgress = null } = {}) {
    this._requireBackend();
    const files = [...fileList].sort((a, b) => a.name.localeCompare(b.name, "zh-CN", { numeric: true }));
    const batches = [];
    let items = [];
    let bytes = 0;
    for (const file of files) {
      if (items.length && (items.length >= 40 || bytes + file.size > 32 * 1024 * 1024)) {
        batches.push(items);
        items = [];
        bytes = 0;
      }
      items.push(file);
      bytes += file.size;
    }
    if (items.length) batches.push(items);
    const result = { items: [], errors: [], warnings: [], skipped_files: [], llm_batches: 0 };
    const totalBytes = files.reduce((sum, file) => sum + file.size, 0);
    let completeBytes = 0;
    try {
      for (const batch of batches) {
        const batchBytes = batch.reduce((sum, file) => sum + file.size, 0);
        const response = await this._uploadFileBatch(batch, skipLlmFastMode, (event) => {
          if (!onProgress) return;
          const loaded = completeBytes + batchBytes * event.percent / 100;
          const percent = totalBytes ? Math.min(100, Math.round(100 * loaded / totalBytes)) : 100;
          onProgress({ ...event, loaded, total: totalBytes, percent });
        });
        for (const key of ["items", "errors", "warnings", "skipped_files"]) {
          result[key].push(...(response[key] || []));
        }
        result.llm_batches += response.llm_batches || 0;
        completeBytes += batchBytes;
        if (batches.length === 1) Object.assign(result, response);
      }
    } catch (error) {
      if (!completeBytes) throw error;
      result.errors.push({ title: "后续批次未完成", user_hint: error.user_hint || error.message });
    }
    await this.syncFromLive();
    return result;
  }

  async _uploadFileBatch(fileList, skipLlmFastMode, onProgress) {
    const fd = new FormData();
    for (const f of fileList) {
      fd.append("file", f, f.name);
    }
    fd.append("skip_llm_fast_mode", skipLlmFastMode ? "1" : "0");
    return await new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/v2/intake/upload");
      xhr.setRequestHeader("X-Chuanshu", "1");
      xhr.upload.onprogress = (evt) => {
        if (!onProgress) return;
        if (evt.lengthComputable && evt.total > 0) {
          onProgress({ phase: "upload", loaded: evt.loaded, total: evt.total, percent: Math.min(100, Math.round((evt.loaded / evt.total) * 100)) });
        } else {
          onProgress({ phase: "upload", loaded: evt.loaded || 0, total: 0, percent: 0 });
        }
      };
      xhr.upload.onload = () => {
        if (onProgress) onProgress({ phase: "processing", percent: 100 });
      };
      xhr.onerror = () => reject(new Error("上传时网络中断，请检查本地服务后重试"));
      xhr.onload = () => {
        let body = {};
        try {
          body = JSON.parse(xhr.responseText || "{}");
        } catch (e) {}
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(body);
        } else {
          const err = new Error(body.user_hint || body.title || "导入未通过校验");
          err.user_hint = body.user_hint || "导入未通过校验，请检查文件格式";
          err.detail = body.detail || "";
          err.code = body.code || xhr.status;
          reject(err);
        }
      };
      xhr.send(fd);
    });
  }

  async reclusterShelfWithLLM() {
    this._requireBackend();
    const res = await this._requestLive("POST", "/api/v2/intake/recluster", {});
    await this.syncFromLive();
    return res;
  }

  async reorganizeSeriesMember({ series_id, work_id, action, target_lane = null, target_series_id = null }) {
    this._requireBackend();
    const r = await this._requestLive("PATCH", `/api/v2/series/${encodeURIComponent(series_id)}`, {
      work_id,
      action,
      target_lane,
      target_series_id,
    });
    await this.syncFromLive();
    return r;
  }

  /* ---------- 四、阅读与审阅确认 ---------- */
  async saveReadingState(workId, statePatch) {
    store.persistPrefs();
    if (this.liveAvailable && workId) {
      try {
        await this._requestLive("PUT", `/api/v2/works/${encodeURIComponent(workId)}/reading-state`, statePatch);
      } catch (e) {}
    }
    return { ok: true };
  }

  async saveChunkRecap(workId, chunkId, { recap_title, recap_markdown }) {
    this._requireBackend();
    const r = await this._requestLive("PUT", `/api/v2/chunks/${encodeURIComponent(chunkId)}/recap`, { recap_title, recap_markdown });
    this._loadedWorkBundles.delete(workId);
    await this.ensureWorkLoaded(workId, { force: true });
    await this.syncFromLive();
    return r;
  }

  async approveChunk(workId, chunkId, { all_ready = false } = {}) {
    this._requireBackend();
    const r = await this._requestLive("POST", `/api/v2/chunks/${encodeURIComponent(chunkId)}/approve`, { all_ready });
    this._loadedWorkBundles.delete(workId);
    await this.ensureWorkLoaded(workId, { force: true });
    await this.syncFromLive();
    return r;
  }

  /* ---------- 五、关系图校验与增量补查 ---------- */
  async applySafeRelationFixes(workId) {
    this._requireBackend();
    const r = await this._requestLive("POST", `/api/v2/works/${encodeURIComponent(workId)}/relations/check/apply-safe`, {});
    await this.ensureWorkLoaded(workId, { force: true });
    await this.syncFromLive();
    return r;
  }

  async patchEntity(workId, entityId, patch) {
    this._requireBackend();
    const r = await this._requestLive("PATCH", `/api/v2/entities/${encodeURIComponent(entityId)}`, patch);
    if (workId) await this.ensureWorkLoaded(workId, { force: true });
    await this.syncFromLive();
    return r;
  }

  /* ---------- 六、任务与调度控制 ---------- */
  async enqueueTask({ work_id, stage_key, chunk_idx = null, model_override = null, auto_chain = false }) {
    if (this.liveAvailable) {
      const r = await this._requestLive("POST", "/api/v2/tasks", { work_id, stage_key, chunk_idx, model_override, auto_chain });
      await this.syncFromLive();
      return r;
    }
    if (stage_key !== "art") this._requireBackend();
    const work = store.getWork(work_id);
    if (!work) throw new Error("未找到对应作品");

    if (["graph", "dossier", "art"].includes(stage_key)) {
      const st = store.state.structures[work_id];
      if (st && !st.chunks.some((c) => c.recap_state === "approved")) {
        const err = new Error("整本书尚无已确认的故事脉络片");
        err.user_hint = "先在阅读页确认至少一片故事脉络，再排关系或档案任务";
        throw err;
      }
    }

    const dedup = `${work_id}:${stage_key}:${chunk_idx ?? "all"}`;
    const existing = store.state.tasks.find((t) => t.dedup_key === dedup && (t.state === "queued" || t.state === "running"));
    if (existing) {
      return { task_id: existing.task_id, deduplicated: true };
    }

    for (const old of store.state.tasks) {
      if (old.work_id === work_id && old.stage_key === stage_key && old.chunk_idx === chunk_idx && old.state === "failed") {
        old.state = "cancelled";
        old.waits_for_person = 0;
      }
    }

    const stObj = work.stages.find((s) => s.key === stage_key);
    if (stObj) stObj.state = "queued";

    const task = {
      task_id: "task_" + Date.now().toString(36),
      dedup_key: dedup,
      work_id,
      work_title: work.title,
      stage_key,
      chunk_idx,
      resource: stage_key === "art" ? "comfy" : "llm",
      required_model: stage_key === "art" ? null : (model_override || store.state.models.stage_models[stage_key] || store.state.models.active_local),
      priority: 75,
      state: "queued",
      waits_for_person: 0,
      progress: { cur: 0, total: 1, note: "已排入模型亲和波次队列" },
      created_at: new Date().toISOString(),
    };
    store.state.tasks.unshift(task);
    if (task.resource === "comfy") store.state.scheduler.queues.comfy += 1;
    else store.state.scheduler.queues.llm += 1;

    bus.emit("store.changed", { reason: "enqueue_task", task });
    return { task_id: task.task_id, deduplicated: false };
  }

  async retryTaskById(taskId, modelOverride = null) {
    this._requireBackend();
    const r = await this._requestLive("POST", `/api/v2/tasks/${encodeURIComponent(taskId)}/retry`, {
      model_override: modelOverride,
    });
    await this.syncFromLive();
    return r;
  }

  async stopLocalModel() {
    this._requireBackend();
    const r = await this._requestLive("POST", "/api/v2/model/stop", {});
    await this.syncFromLive();
    return r;
  }

  async startLocalModel() {
    if (this.liveAvailable) {
      const r = await this._requestLive("POST", "/api/v2/model/start", {});
      await this.syncFromLive();
      return r;
    }
    return { ok: false, reason: "offline" };
  }

  async validateLocalModel(name, profile = null) {
    this._requireBackend();
    return this._requestLive("POST", "/api/v2/model/validate", profile ? { name, profile } : { name });
  }

  async schedulerAction(action) {
    if (this.liveAvailable) {
      const r = await this._requestLive("POST", "/api/v2/scheduler/actions", { action });
      await this.syncFromLive();
      return r;
    }
    if (action === "pause_queue" || action === "resume_queue") this._requireBackend();
    const sch = store.state.scheduler;
    if (action === "flush_comfy_wave") {
      sch.gpu_state = "GPU_COMFY_ACTIVE";
      sch.vram_used_mb = 11840;
    } else if (action === "release_all_vram") {
      sch.gpu_state = "GPU_IDLE";
      sch.paused = true;
      sch.vram_used_mb = 420;
      sch.current = null;
    }
    bus.emit("gpu.state_changed", sch);
    bus.emit("store.changed", { reason: action });
    return { ok: true, scheduler: sch };
  }

  /* ---------- 七、改动提案审批与 L2 运维执行（08 §四 AC-16） ---------- */
  async resolveProposal(proposalId, approve, feedback = "") {
    this._requireBackend();
    const prop = store.state.proposals.find((p) => p.proposal_id === proposalId);
    const prevStatus = prop?.status;
    if (prop) {
      prop.status = approve ? "executed" : "rejected";
      bus.emit("proposal.updated", { proposal_id: proposalId, status: prop.status });
      bus.emit("store.changed", { reason: approve ? "proposal_optimistic_approve" : "proposal_optimistic_reject" });
    }
    try {
      const verb = approve ? "approve" : "reject";
      const r = await this._requestLive("POST", `/api/v2/assistant/proposals/${encodeURIComponent(proposalId)}/${verb}`, { feedback });
      this._loadedWorkBundles.clear();
      const focusWid = router.current?.params?.workId;
      if (focusWid) await this.ensureWorkLoaded(focusWid, { force: true });
      await this.syncFromLive();
      return r;
    } catch (err) {
      if (prop && prevStatus) {
        prop.status = prevStatus;
        bus.emit("proposal.updated", { proposal_id: proposalId, status: prevStatus });
        bus.emit("store.changed", { reason: "proposal_rollback" });
      }
      throw err;
    }
  }

  async executeAssistantL2Action(actionName, args = {}) {
    this._requireBackend();
    const r = await this._requestLive("POST", "/api/v2/assistant/execute-l2", {
      action: actionName,
      args,
    });
    await this.syncFromLive();
    return r;
  }

  /* ---------- 八、动态注册新扩展定义与写入扩展值（07 §2.3 AC-10） ---------- */
  async registerExtensionDefinition(def) {
    this._requireBackend();
    const r = await this._requestLive("POST", "/api/v2/extensions/definitions", def);
    await this.syncFromLive();
    return r;
  }

  async toggleExtensionDefinition(extKey) {
    this._requireBackend();
    const r = await this._requestLive("POST", "/api/v2/extensions/definitions/toggle", { ext_key: extKey });
    await this.syncFromLive();
    return r;
  }

  async addPersons(workId, names) {
    this._requireBackend();
    const r = await this._requestLive("POST", `/api/v2/works/${encodeURIComponent(workId)}/persons`, { names });
    await this.ensureWorkLoaded(workId, { force: true });
    await this.syncFromLive();
    return r;
  }

  async getReadingOverview(workId) {
    this._requireBackend();
    return this._requestLive("GET", `/api/v2/works/${encodeURIComponent(workId)}/reading-overview`);
  }

  hasPersonPreview(workId) {
    return this._personPreviews.has(workId);
  }

  getPersons(workId) {
    return this._personPreviews.get(workId) ?? store.state.persons[workId] ?? [];
  }

  async setPersonPreview(workId, enabled) {
    this._requireBackend();
    const qs = enabled ? "?preview_all=1" : "";
    const { items } = await this._requestLive("GET", `/api/v2/works/${encodeURIComponent(workId)}/persons${qs}`);
    if (!Array.isArray(items)) throw new Error("未能加载人物名单，请重试。");
    if (enabled) this._personPreviews.set(workId, items);
    else {
      store.state.persons[workId] = items;
      this._personPreviews.delete(workId);
    }
  }

  async refreshPersonPreview(workId) {
    const previous = this._personPreviews.get(workId);
    if (!previous) return;
    const path = `/api/v2/works/${encodeURIComponent(workId)}/persons?preview_all=1`;
    const { items } = await this._requestLive("GET", path);
    if (Array.isArray(items) && this._personPreviews.get(workId) === previous) this._personPreviews.set(workId, items);
  }

  async generatePersonSoulPack(workId, entityId, { spoilerChunkCap = null, force = false, previewAll = false } = {}) {
    this._requireBackend();
    const res = await this._requestLive(
      "POST",
      `/api/v2/works/${encodeURIComponent(workId)}/persons/${encodeURIComponent(entityId)}/soul-pack`,
      { spoiler_chunk_cap: spoilerChunkCap, force: Boolean(force), preview_all: previewAll }
    );
    const people = previewAll ? this._personPreviews.get(workId) : store.state.persons[workId];
    if (res?.person && people) {
      const idx = people.findIndex((p) => p.entity_id === entityId);
      if (idx >= 0) people[idx] = res.person;
    }
    return res;
  }

  async runPersonMicroTurn(workId, entityId, { spoilerChunkCap = null, action = "", history = [], previewAll = false } = {}) {
    this._requireBackend();
    return await this._requestLive(
      "POST",
      `/api/v2/works/${encodeURIComponent(workId)}/persons/${encodeURIComponent(entityId)}/micro-turn`,
      { spoiler_chunk_cap: spoilerChunkCap, action, history, preview_all: previewAll }
    );
  }

  async requestArt(workId, entityId, slots) {
    if (this.liveAvailable) {
      const r = await this._requestLive("POST", "/api/v2/art/requests", { work_id: workId, entity_id: entityId, slots });
      await this.syncFromLive();
      return r;
    }
    return this.enqueueTask({ work_id: workId, stage_key: "art" });
  }

  async activateArtSlot(valueId) {
    if (this.liveAvailable) {
      const r = await this._requestLive("POST", `/api/v2/art/slots/${encodeURIComponent(valueId)}/activate`, {});
      const focusWid = router.current?.params?.workId;
      if (focusWid) await this.ensureWorkLoaded(focusWid, { force: true });
      await this.syncFromLive();
      return r;
    }
    return { ok: true };
  }

  async assistantChat(payload) {
    if (this.liveAvailable) {
      const r = await this._requestLive("POST", "/api/v2/assistant/chat", payload);
      // 角色伴侣纯对话不改馆藏表，无需全量重刷 bootstrap；仅馆内 Agent 产生新提案时才同步！
      if (payload?.role !== "companion" || r?.proposal_id || r?.l2_action_card) {
        await this.syncFromLive();
      }
      return r;
    }
    return null;
  }

  async cancelAssistantTurn(turnId) {
    if (!this.liveAvailable || !turnId) return { ok: false };
    return this._requestLive("POST", `/api/v2/assistant/turns/${encodeURIComponent(turnId)}/cancel`, {});
  }

  async pauseTask(taskId) {
    if (!this.liveAvailable || !taskId) return { ok: false };
    const r = await this._requestLive("POST", `/api/v2/tasks/${encodeURIComponent(taskId)}/pause`, {});
    await this.syncFromLive();
    return r;
  }

  async resumeTask(taskId) {
    if (!this.liveAvailable || !taskId) return { ok: false };
    const r = await this._requestLive("POST", `/api/v2/tasks/${encodeURIComponent(taskId)}/resume`, {});
    await this.syncFromLive();
    return r;
  }

  async adjustTaskPriority(taskId, priority) {
    if (!this.liveAvailable || !taskId) return { ok: false };
    const r = await this._requestLive("POST", `/api/v2/tasks/${encodeURIComponent(taskId)}/priority`, { priority: Number(priority) || 70 });
    await this.syncFromLive();
    return r;
  }

  async reprocessWork(workId, mode = "reclean") {
    this._requireBackend();
    const r = await this._requestLive("POST", `/api/v2/works/${encodeURIComponent(workId)}/reprocess`, { mode });
    this._loadedWorkBundles.delete(workId);
    await this.ensureWorkLoaded(workId, { force: true });
    return r;
  }

  async saveCatalogRules(rules) {
    this._requireBackend();
    const settings = await this._requestLive("PUT", "/api/v2/settings", { catalog_rules: rules });
    store.state.settings.catalog_rules = settings.catalog_rules;
    return settings.catalog_rules;
  }

  async saveSettings(patch) {
    Object.assign(store.state.settings, patch);
    store.persistPrefs();
    if (this.liveAvailable) {
      await this._requestLive("PUT", "/api/v2/settings", patch);
      await this.syncFromLive();
    }
    return store.state.settings;
  }

  async saveModelsConfig(modelsObj) {
    if (this.liveAvailable) {
      const r = await this._requestLive("PUT", "/api/v2/settings/models", modelsObj);
      await this.syncFromLive();
      return r;
    }
    return store.state.models;
  }

  async saveComfyConfig(comfyObj) {
    if (this.liveAvailable) {
      const r = await this._requestLive("PUT", "/api/v2/settings/comfy", comfyObj);
      await this.syncFromLive();
      return r;
    }
    return store.state.comfy;
  }

  async testComfyConnection(baseUrl) {
    if (this.liveAvailable) {
      const r = await this._requestLive("POST", "/api/v2/settings/comfy/test", { base_url: baseUrl });
      await this.syncFromLive();
      return r;
    }
    return { online: false, note: "离线演示模式：内置 Pillow 暗金画板已就绪" };
  }

  async saveTaxonomyConfig(taxObj) {
    this._requireBackend();
    const r = await this._requestLive("PUT", "/api/v2/settings/taxonomy", taxObj);
    await this.syncFromLive();
    return r;
  }

  async getWorkTagDetail(workId) {
    if (this.liveAvailable) {
      return await this._requestLive("GET", `/api/v2/works/${encodeURIComponent(workId)}/tag-detail`);
    }
    const w = store.getWork(workId) || {};
    return {
      work_id: workId,
      title: w.title || "",
      tags: w.tags || [],
      human_locked: Boolean(w.tag_locked),
      tier: w.tag_tier || "L0_rule",
      confidence: w.tag_confidence || 0.85,
      evidence: w.tag_evidence || {},
      l0_candidates: [],
      prototype_candidates: [],
      rejected_neologisms: [],
    };
  }

  async retagWork(workId, { force_llm = false, force_unlock = false } = {}) {
    this._requireBackend();
    const r = await this._requestLive("POST", `/api/v2/works/${encodeURIComponent(workId)}/retag`, {
      force_llm,
      force_unlock,
    });
    await this.syncFromLive();
    return r;
  }

  async getTagAudit() {
    if (this.liveAvailable) {
      return await this._requestLive("GET", "/api/v2/tags/audit");
    }
    const works = store.getActiveWorks();
    return {
      total_works: works.length,
      tagged_works: works.filter((w) => (w.tags || []).length > 0).length,
      untagged_count: works.filter((w) => !(w.tags || []).length).length,
      human_locked_count: 0,
      l0_fast_count: works.length,
      l1_refined_count: 0,
      l2_backflow_count: 0,
      dirty_works_count: 0,
      wild_tags: [],
      normalizable_tags: [],
      series_conflicts: [],
      top_tags: [],
      active_vocabulary_size: (store.state.taxonomy?.dimensions || []).reduce((acc, d) => acc + (d.options?.length || 0), 0),
      alias_rules_size: Object.keys(store.state.taxonomy?.aliases || {}).length,
    };
  }

  async normalizeTagInput(rawTag) {
    const raw = String(rawTag || "").trim();
    if (this.liveAvailable) {
      return await this._requestLive("POST", "/api/v2/tags/normalize", { tag: raw });
    }
    const dims = store.state.taxonomy?.dimensions || [];
    const active = new Set(dims.flatMap((d) => d.options || []));
    const aliases = store.state.taxonomy?.aliases || {};
    if (active.has(raw)) return { raw, accepted: true, canonical: raw, reason: "exact", suggestions: [] };
    if (aliases[raw] && active.has(aliases[raw])) {
      return { raw, accepted: true, canonical: aliases[raw], reason: `alias:${raw}->${aliases[raw]}`, suggestions: [] };
    }
    const suggestions = Array.from(active).filter((t) => t.includes(raw) || raw.includes(t)).slice(0, 6);
    return { raw, accepted: false, canonical: "", reason: "out_of_taxonomy", suggestions };
  }

  async batchRetagLibrary({ mode = "zero_vram", work_ids = null, batch_size = 10 } = {}) {
    this._requireBackend();
    const body = { mode, batch_size };
    if (Array.isArray(work_ids)) body.work_ids = work_ids;
    const r = await this._requestLive("POST", "/api/v2/tags/batch-retag", body);
    await this.syncFromLive();
    return r;
  }

  async savePromptConfig({ key, content = "", adopt_official = false }) {
    this._requireBackend();
    const r = await this._requestLive("PUT", "/api/v2/settings/prompts", {
      key,
      content,
      adopt_official,
    });
    if (r?.items) store.state.prompts = r.items;
    return r;
  }

  async triggerHotBackup() {
    this._requireBackend();
    const r = await this._requestLive("POST", "/api/v2/backup", {});
    await this.syncFromLive();
    return r;
  }

  async recheckDoctor(onlyKey = "") {
    if (this.liveAvailable) {
      const qs = onlyKey ? `?only=${encodeURIComponent(onlyKey)}` : "";
      const r = await this._requestLive("GET", `/api/v2/doctor${qs}`);
      if (!onlyKey) {
        store.state.doctor = r.items;
      } else if (Array.isArray(r.items) && r.items.length > 0) {
        const idx = store.state.doctor.findIndex((d) => d.key === onlyKey);
        if (idx >= 0) store.state.doctor[idx] = r.items[0];
      }
      return r;
    }
    return { items: store.state.doctor };
  }


  /* ---------- 九、馆长定时述职简报、异步馆务信箱、OpenClaw 三阶做梦引擎与三级分级记忆（v2.6 自治扩展） ---------- */
  async getBossReport({ autoGenerate = false } = {}) {
    if (this.liveAvailable) {
      const qs = autoGenerate ? "?auto_generate=1" : "?auto_generate=0";
      const r = await this._requestLive("GET", `/api/v2/assistant/boss-report${qs}`);
      store.state.bossReportSummary = { unread_count: r.unread_count || 0, latest: r.latest || null };
      return r;
    }
    return store.state.bossReportSummary || { unread_count: 0, latest: null };
  }

  async markBossReportRead(reportId = "") {
    this._requireBackend();
    const r = await this._requestLive("POST", "/api/v2/assistant/boss-report/mark-read", { report_id: reportId });
    if (store.state.bossReportSummary) {
      store.state.bossReportSummary.unread_count = 0;
      if (store.state.bossReportSummary.latest) store.state.bossReportSummary.latest.is_read = true;
    }
    bus.emit("store.changed", { reason: "boss_report_read" });
    return r;
  }

  async runAutonomousShift({ background = false } = {}) {
    this._requireBackend();
    const r = await this._requestLive("POST", "/api/v2/assistant/run-shift", {
      enable_green_auto_heal: true,
      allow_auto_backup: true,
      background: Boolean(background),
    });
    if (r?.queued) return r;
    store.state.bossReportSummary = { unread_count: r.unread_count || 0, latest: r.latest || null };
    await this.syncFromLive();
    return r;
  }

  async getAssistantJobs() {
    if (this.liveAvailable) {
      return await this._requestLive("GET", "/api/v2/assistant/jobs");
    }
    return { ok: true, jobs: [] };
  }

  async runDreamCycle(maxBatch = 24, { background = false } = {}) {
    this._requireBackend();
    return await this._requestLive("POST", "/api/v2/assistant/dream", { max_batch: maxBatch, background: Boolean(background) });
  }

  async getAgentMailbox() {
    if (this.liveAvailable) {
      return await this._requestLive("GET", "/api/v2/assistant/mailbox");
    }
    return { items: [], open_cases: [] };
  }

  async getAgentMemories({ workId = "", seriesId = "" } = {}) {
    if (this.liveAvailable) {
      const sp = new URLSearchParams();
      if (workId) sp.set("work_id", workId);
      if (seriesId) sp.set("series_id", seriesId);
      const qs = sp.toString() ? `?${sp.toString()}` : "";
      return await this._requestLive("GET", `/api/v2/assistant/memories${qs}`);
    }
    return null;
  }

  async saveBossPolicyMemory(payload) {
    this._requireBackend();
    return await this._requestLive("POST", "/api/v2/assistant/memories/boss-policy", payload);
  }

  async saveSeriesMemoryCard(payload) {
    this._requireBackend();
    return await this._requestLive("POST", "/api/v2/assistant/memories/series-card", payload);
  }

  async saveWorkMemoryCard(payload) {
    this._requireBackend();
    return await this._requestLive("POST", "/api/v2/assistant/memories/work-card", payload);
  }

  async undoOp(opId) {
    this._requireBackend();
    try {
      const r = await this._requestLive("POST", `/api/v2/operation-log/${encodeURIComponent(opId)}/undo`, {});
      this._loadedWorkBundles.clear();
      const focusWid = router.current?.params?.workId;
      if (focusWid) await this.ensureWorkLoaded(focusWid, { force: true });
      await this.syncFromLive();
      return { ok: true, summary: r.summary };
    } catch (err) {
      return { ok: false, user_hint: err.user_hint || err.message };
    }
  }
}

export const api = new ApiClient();
