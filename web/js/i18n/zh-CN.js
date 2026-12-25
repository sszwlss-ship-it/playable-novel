/* ==========================================================================
   zh-CN.js —— 穿书 2.4 简体中文文案字典与单位格式化（05_界面规范.md §五–§七）
   --------------------------------------------------------------------------
   铁律：
   1. 按钮用动词，状态用名词短语，数字一律带单位（万字 / 片 / 秒 / %）
   2. 全站严禁使用感叹号（! / ！）
   3. 严禁出现“暂无数据”“出错了”“请稍后再试”
   ========================================================================== */

export const ZH_CN = {
  appName: "穿书",
  appSub: "STREAMING ARCHIVE",
  nav: {
    backToShelf: "‹ 返回书架",
    tasksCenter: "加工中心",
    settings: "设置",
    importBook: "导入新书",
    taskStatus: "任务状态",
    replayIntro: "重播开屏",
    tabPersons: "人物",
    tabRelations: "关系",
    tabRead: "阅读",
  },
  channels: [
    { key: "all", label: "全部书系" },
    { key: "literary", label: "传世名著馆" },
    { key: "webnovel", label: "幻想网文馆" },
    { key: "grouped", label: "按书系" },
    { key: "ungrouped", label: "未归类" },
  ],
  stages: [
    { key: "raw", label: "入库清洗" },
    { key: "split", label: "切章分片" },
    { key: "tag", label: "多维打标" },
    { key: "recap", label: "故事脉络" },
    { key: "graph", label: "多幕关系" },
    { key: "dossier", label: "人物档案" },
    { key: "art", label: "视觉出图" },
  ],
  stateLabels: {
    completed: "完成",
    approved: "已确认",
    draft_ready: "草稿待确认",
    running: "进行中",
    queued: "排队中",
    pending: "未开始",
    failed: "失败",
    partial_failed: "部分失败",
    stale: "待重建",
  },
  empty: {
    noBooksTitle: "还没有书。把 txt 放进 输入/ 目录，或点下面的按钮导入",
    noBooksDesc: "导入本地 TXT 后将自动完成去广告清洗、章节切分、双栏故事脉络与多幕人物图谱构建",
    noFilterMatchTitle: "没有符合当前条件的书",
    noFilterMatchDesc: "可以调整搜索关键词、切换分馆频道或清除当前选中的标签",
    clearFilters: "清除筛选",
    noRelationsTitle: "这本书的关系提取结果为空",
    noRelationsDesc: "可能是人物出场太分散，或尚未确认故事脉络片",
    noRecapTitle: "这本书还没有故事脉络。去任务页排一个",
    noDossierTitle: "还没生成人物档案",
  },
  gpu: {
    idle: "空闲",
    pauseQueue: "暂停队列",
    resumeQueue: "继续队列",
    flushComfy: "立即出图",
    releaseVram: "释放显存（玩游戏）",
  },
};

export function formatChars(n) {
  const num = Number(n) || 0;
  if (num >= 10000) {
    const wan = num / 10000;
    return (wan >= 100 ? Math.round(wan) : Number(wan.toFixed(1))) + " 万字";
  }
  return num + " 字";
}

export function formatPct(n) {
  const num = Math.max(0, Math.min(100, Math.round(Number(n) || 0)));
  return num + "%";
}

export function formatDuration(msOrSec, isMs = false) {
  const totalSec = Math.max(0, Math.round(isMs ? (Number(msOrSec) || 0) / 1000 : Number(msOrSec) || 0));
  if (totalSec < 60) return totalSec + " 秒";
  const m = Math.floor(totalSec / 60);
  const s = totalSec % 60;
  return s > 0 ? `${m} 分 ${s} 秒` : `${m} 分钟`;
}

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}
