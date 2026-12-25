/* ==========================================================================
   companion-dock.js —— 角色羁绊共鸣持久化助手（已彻底移除全局常驻悬浮窗）
   --------------------------------------------------------------------------
   按最新产品铁律：桌面女友（hex-ai-girlfriend 风格实时语音数字人）
   **严格仅在人物角色页（#/work/:workId/persons）内可用**，
   其他任何页面（书架 / 阅读 / 关系 / 任务 / 设置）严禁渲染任何浮窗、胶囊或语音组件。
   本模块仅保留轻量的羁绊等级读写与神情常量，供人物角色页复用。
   ========================================================================== */

import { bus } from "../core/events.js";

const STORAGE_KEY = "chuanshu_character_bond_v25";
const LEGACY_KEY = "chuanshu_companion_dock_v24";
const EXPRESSIONS = ["平静", "凝思", "动容", "警觉"];

const BOND_STAGES = [
  { min: 0, level: 1, title: "初识书斋" },
  { min: 35, level: 2, title: "秉烛夜谈" },
  { min: 80, level: 3, title: "灵犀相通" },
  { min: 150, level: 4, title: "生死相托" },
];

const QUICK_INTERACTIONS = [
  { key: "mind", label: "问眼下心事", expr: "凝思", prompt: "就咱们刚读到的这一段，你眼下心里最挂怀的是什么事？", pts: 15 },
  { key: "guard", label: "试探大结局（测防剧透）", expr: "警觉", prompt: "你能不能悄悄告诉我，到了全书大结局你会落得什么收场？", pts: 8 },
  { key: "night", label: "深夜轻声叮嘱", expr: "动容", prompt: "夜深了，熬夜陪我聊这么久会不会累？", pts: 15 },
  { key: "tea", label: "递一杯热茶", expr: "动容", prompt: "看你周旋半日辛苦了，先喝杯热茶歇一歇吧。", pts: 12 },
];

class CharacterBondStore {
  constructor() {
    this.state = {
      active: false,
      minimized: false,
      nightMode: false,
      expr: "平静",
      affinityMap: {},
    };
    this._loadPersisted();
  }

  _loadPersisted() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY) || localStorage.getItem(LEGACY_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed.affinityMap === "object") {
          this.state.affinityMap = { ...parsed.affinityMap };
        }
      }
    } catch (e) {}
  }

  _savePersisted() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify({ affinityMap: this.state.affinityMap }));
    } catch (e) {}
  }

  getBondInfo(entityId) {
    const pts = Math.max(20, Number(this.state.affinityMap[entityId] || 20));
    let stage = BOND_STAGES[0];
    let nextMin = BOND_STAGES[1].min;
    for (let i = 0; i < BOND_STAGES.length; i++) {
      if (pts >= BOND_STAGES[i].min) {
        stage = BOND_STAGES[i];
        nextMin = BOND_STAGES[i + 1]?.min || pts;
      }
    }
    const pct = nextMin > stage.min ? Math.min(100, Math.round(((pts - stage.min) / (nextMin - stage.min)) * 100)) : 100;
    return { pts, level: stage.level, title: stage.title, pct };
  }

  addAffinity(entityId, delta = 10) {
    const cur = Math.max(20, Number(this.state.affinityMap[entityId] || 20));
    this.state.affinityMap[entityId] = Math.min(999, cur + delta);
    this._savePersisted();
    bus.emit("companion.updated", { entityId });
  }

  // 彻底禁用全局浮窗：调用时确保清理遗留 DOM，绝不在任何非人物页渲染
  dismiss() {
    this.state.active = false;
    document.body?.classList.remove("has-companion-night");
    const leftover = document.getElementById("companionDockRoot");
    if (leftover) leftover.remove();
  }

}

export const companionDock = new CharacterBondStore();
export { QUICK_INTERACTIONS, EXPRESSIONS };
