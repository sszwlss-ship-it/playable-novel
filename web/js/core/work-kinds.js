/* ==========================================================================
   work-kinds.js —— 作品类型、版本角色与正统/平行轨硬约束（轻量常量模块）
   ========================================================================== */

export const WORK_KIND_META = {
  main: { label: "正传主本", lane: "canonical", badge: "badge-gold" },
  sequel: { label: "续作 / 第二部", lane: "canonical", badge: "badge-blue" },
  prequel: { label: "前传", lane: "canonical", badge: "badge-blue" },
  extra: { label: "番外篇", lane: "canonical", badge: "badge-gold" },
  spinoff: { label: "外传 / 支线", lane: "canonical", badge: "badge-blue" },
  fanwork: { label: "同人衍生", lane: "parallel", badge: "badge-purple" },
  rewrite: { label: "改写 / 加料版", lane: "parallel", badge: "badge-amber" },
  reskin: { label: "换皮改编版", lane: "parallel", badge: "badge-purple" },
};

export const EDITION_ROLE_META = {
  spine: { label: "主干激活版", absorbed: false },
  uncut_superset: { label: "未删减超集（可晋升继承）", absorbed: false },
  variant: { label: "异文校勘版（并列保留）", absorbed: false },
  subset: { label: "节选子集（自动吸收）", absorbed: true },
  duplicate: { label: "同内容重复本（自动吸收）", absorbed: true },
};
