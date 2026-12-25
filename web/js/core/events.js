/* ==========================================================================
   events.js —— 前端事件总线与 SSE 实时通道（05 §5.8 & 07 §四）
   --------------------------------------------------------------------------
   支持全部 9 类 SSE 事件：
   gpu.state_changed / task.updated / work.stage_changed / assistant.tool_step /
   assistant.token / assistant.done / proposal.updated / alert / extension.updated / model_call
   ========================================================================== */

class EventBus {
  constructor() {
    this.listeners = new Map();
    this.sse = null;
    this.connected = false;
  }

  on(eventName, handler) {
    if (!this.listeners.has(eventName)) {
      this.listeners.set(eventName, new Set());
    }
    this.listeners.get(eventName).add(handler);
    return () => this.off(eventName, handler);
  }

  off(eventName, handler) {
    const set = this.listeners.get(eventName);
    if (set) set.delete(handler);
  }

  emit(eventName, payload) {
    const set = this.listeners.get(eventName);
    if (set) {
      for (const fn of set) {
        try {
          fn(payload);
        } catch (err) {
          console.warn("[events] handler error:", eventName, err);
        }
      }
    }
  }

  connectSSE(streamUrl) {
    if (!streamUrl || typeof EventSource === "undefined") return;
    try {
      if (this.sse) this.sse.close();
      const es = new EventSource(streamUrl);
      this.sse = es;

      es.onopen = () => {
        const wasOffline = !this.connected;
        this.connected = true;
        this.emit("connection.changed", { connected: true, reconnected: wasOffline });
      };

      es.onerror = () => {
        this.connected = false;
        this.emit("connection.changed", { connected: false, reconnected: false });
      };

      const sseEvents = [
        "gpu.state_changed",
        "task.updated",
        "task.queue_changed",
        "work.stage_changed",
        "series.queue_changed",
        "series.work_blocked",
        "library.title_grouping_completed",
        "library.title_grouping_updated",
        "library.review_queue_updated",
        "assistant.tool_step",
        "assistant.token",
        "assistant.done",
        "proposal.updated",
        "alert",
        "extension.updated",
        "model_call",
        "steward.report_ready",
        "steward.report_read",
        "steward.dream_completed",
        "steward.job_started",
        "steward.job_completed",
        "model.switch_progress",
        "autopilot.activity",
      ];

      for (const name of sseEvents) {
        es.addEventListener(name, (ev) => {
          try {
            const data = ev.data ? JSON.parse(ev.data) : {};
            this.emit(name, data);
          } catch (err) {
            console.warn("[SSE] JSON parse warning:", name, err);
          }
        });
      }
    } catch (err) {
      this.connected = false;
    }
  }
}

export const bus = new EventBus();
