"""业务级模型路由与上下文预算矩阵（模型×业务×上下文）.

- 对话/问答/路由/确认类业务默认 model="resident"（驻留模型优先：当前谁在岗谁答，不为一句话来回切模型）；
- 结构性后台业务（馆员多步查证/做梦裁决/入库分类/打标）默认走 qwen4_35b（Qwen4 35B-A3B）；
- 散文叙事/创作/陪伴类业务默认走 gemma12b（Gemma4 12B QAT，16G 显存可全量上卡）；
- 每个 purpose 都有独立 context（单次调用总 token 预算，含输出）与 max_tokens 输出上限；
- 配置 `配置/models.json` 的 `business_models` 可逐项覆盖默认值（支持改模型/上下文）。
"""

from __future__ import annotations

from copy import deepcopy
import pathlib
from typing import Any

from ..paths import load_config

# 模型分工矩阵（全部模型调用用途；purpose 末尾的 _reask 会自动归并到基础用途）
DEFAULT_BUSINESS_MODELS: dict[str, dict[str, Any]] = {
    # ---------- 结构推理 / 馆长维护（Qwen4 35B-A3B） ----------
    "chat_intent_and_directive_catcher": {
        "label": "馆长/馆员：意图路由与叮嘱捕捉（JSON 规划，驻留模型）",
        "model": "resident",
        "context": 4096,
        "max_tokens": 560,
    },
    "librarian_step_1": {
        "label": "馆员：多步查证第 1 步（探针决策）",
        "model": "qwen4_35b",
        "context": 4096,
        "max_tokens": 460,
    },
    "librarian_step_2": {
        "label": "馆员：多步查证第 2 步（交叉核实）",
        "model": "qwen4_35b",
        "context": 4096,
        "max_tokens": 460,
    },
    "librarian_step_3": {
        "label": "馆员：多步查证第 3 步（最终裁决）",
        "model": "qwen4_35b",
        "context": 4096,
        "max_tokens": 460,
    },
    "agent_rem_dreaming": {
        "label": "馆长：三阶做梦记忆裁决（JSON 结构化）",
        "model": "qwen4_35b",
        "context": 6144,
        "max_tokens": 900,
    },
    "agent_chat_consolidation": {
        "label": "馆长：做梦提炼会话要点→老板画像/长期话题",
        "model": "qwen4_35b",
        "context": 6144,
        "max_tokens": 700,
    },
    "raw_title_grouping": {
        "label": "分类馆员：按文件名初步分组并识别作者（JSON）",
        "model": "qwen4_35b",
        "context": 16384,
        "max_tokens": 3200,
    },
    "group_content_adjudication": {
        "label": "分类馆员：比较不同文件，区分正本、番外、同人和副本",
        "model": "qwen4_35b",
        "context": 16384,
        "max_tokens": 1600,
    },
    "book_summary_from_recaps": {
        "label": "写作馆员：由分段脉络总结全书简介",
        "model": "gemma12b",
        "context": 8192,
        "max_tokens": 600,
    },
    "synopsis_digest": {
        "label": "写作馆员：由分段脉络合成 800 字总纲与看点/雷点",
        "model": "gemma12b",
        "context": 16384,
        "max_tokens": 1600,
    },
    "intake_classify_batch": {
        "label": "分类馆员：批量入库书系/版本识别（JSON）",
        "model": "qwen4_35b",
        "context": 8192,
        "max_tokens": 1200,
    },
    "work_tagging": {
        "label": "分类馆员：作品多维打标（JSON）",
        "model": "qwen4_35b",
        "context": 4096,
        "max_tokens": 320,
    },
    "work_tagging_batch": {
        "label": "分类馆员：批量打标",
        "model": "qwen4_35b",
        "context": 16384,
        "max_tokens": 1800,
    },
    # ---------- 散文叙事 / 创作 / 陪伴（Gemma4 12B） ----------
    "recap_tap1": {
        "label": "写作馆员：精读脉络 Tap1（散文叙事·32K 原文）",
        "model": "gemma12b",
        "context": 32768,
        "max_tokens": 1400,
    },
    "atoms_tap2": {
        "label": "按原文提取人物、关系和事件",
        "model": "qwen4_35b",
        "context": 32768,
        "max_tokens": 2200,
    },
    "author_character_profile": {
        "label": "写作馆员：人物小传、档案与生图提示词",
        "model": "gemma12b",
        "context": 6144,
        "max_tokens": 800,
    },
    "character_interaction": {
        "label": "写作馆员：人物手记与角色互动",
        "model": "gemma12b",
        "context": 8192,
        "max_tokens": 1100,
    },
    "writer_continuation": {
        "label": "写作馆员：续写正文",
        "model": "gemma12b",
        "context": 8192,
        "max_tokens": 1100,
    },
    "curator_recommend": {
        "label": "馆长/馆员：跨书推荐文案（驻留模型，对话中不切模型）",
        "model": "resident",
        "context": 4096,
        "max_tokens": 520,
    },
    "companion_recap": {
        "label": "伴读：前情提要",
        "model": "gemma12b",
        "context": 4096,
        "max_tokens": 600,
    },
    "companion_chat": {
        "label": "伴读馆员认知层：已读范围防剧透自然对话",
        "model": "gemma12b",
        "context": 8192,
        "max_tokens": 800,
    },
    "digital_human_turn": {
        "label": "数字人：实时语音短句",
        "model": "gemma12b",
        "context": 2048,
        "max_tokens": 128,
    },
    "assistant_tool_synthesis": {
        "label": "馆长：工具结果综合回复（说人话）",
        "model": "resident",
        "context": 6144,
        "max_tokens": 400,
    },
    "assistant_self_intro": {
        "label": "馆长：自我介绍与能力说明",
        "model": "resident",
        "context": 2048,
        "max_tokens": 240,
    },
    "assistant_grounded_qa": {
        "label": "馆长：基于真实馆藏的问答",
        "model": "resident",
        "context": 8192,
        "max_tokens": 460,
    },
    "assistant_l1": {
        "label": "馆长：馆藏汇总对话",
        "model": "resident",
        "context": 6144,
        "max_tokens": 600,
    },
    "assistant_cognitive_chat": {
        "label": "馆长认知层：实时工作台自然对话（长上下文）",
        "model": "qwen4_35b",
        "context": 32768,
        "max_tokens": 1600,
    },
    "assistant_cognitive_classifier": {
        "label": "分类馆员认知层：书系版本与元数据工作台自然对话",
        "model": "qwen4_35b",
        "context": 32768,
        "max_tokens": 1600,
    },
    "assistant_cognitive_writer": {
        "label": "写作馆员认知层：已确认脉络与人物工作台自然对话",
        "model": "gemma12b",
        "context": 32768,
        "max_tokens": 1600,
    },
    "directive_confirm_reply": {
        "label": "馆长：叮嘱复述确认",
        "model": "resident",
        "context": 4096,
        "max_tokens": 380,
    },
}


def normalize_purpose(purpose: str) -> str:
    """统一 purpose 键：去空白，并把结构化重问 _reask 后缀归并到基础用途."""
    key = str(purpose or "").strip()
    while key.endswith("_reask"):
        key = key[: -len("_reask")]
    return key


def load_business_models(root_dir: pathlib.Path | str | None) -> dict[str, dict[str, Any]]:
    """合并默认矩阵与配置 `business_models`（配置缺项时保留默认，不丢业务）."""
    merged = deepcopy(DEFAULT_BUSINESS_MODELS)
    if root_dir is None:
        return merged
    try:
        cfg = load_config(pathlib.Path(root_dir), "models.json", {}, local_overlay=True)
    except (OSError, ValueError):
        cfg = {}
    overrides = cfg.get("business_models") if isinstance(cfg, dict) else None
    if isinstance(overrides, dict):
        for key, val in overrides.items():
            if not isinstance(val, dict):
                continue
            norm = normalize_purpose(str(key))
            base = dict(merged.get(norm) or {})
            base.update({k: v for k, v in val.items() if v is not None})
            base.setdefault("label", norm)
            merged[norm] = base
    return merged


def profile_context_limit(root_dir: pathlib.Path | str | None, model_name: str) -> int | None:
    if root_dir is None or not model_name:
        return None
    try:
        cfg = load_config(pathlib.Path(root_dir), "models.json", {}, local_overlay=True)
    except (OSError, ValueError):
        return None
    for prof in cfg.get("local", []) if isinstance(cfg, dict) else []:
        if isinstance(prof, dict) and prof.get("name") == model_name:
            try:
                return int(prof.get("context") or 0) or None
            except (TypeError, ValueError):
                return None
    return None


def resolve_business_route(
    root_dir: pathlib.Path | str | None,
    purpose: str,
    *,
    fallback_model: str,
    fallback_context: int = 8192,
    fallback_max_tokens: int = 800,
) -> dict[str, Any]:
    """返回单个 purpose 的有效路由：{purpose, label, model, context, max_tokens, configured}."""
    key = normalize_purpose(purpose)
    matrix = load_business_models(root_dir)
    rule = matrix.get(key)
    if not isinstance(rule, dict):
        return {
            "purpose": purpose,
            "normalized_purpose": key,
            "label": key or "unknown",
            "model": fallback_model,
            "context": int(fallback_context),
            "max_tokens": int(fallback_max_tokens),
            "configured": False,
        }
    if key in ("work_tagging_batch", "character_interaction"):
        source = "work_tagging" if key == "work_tagging_batch" else "author_character_profile"
        rule = {**rule, "model": (matrix.get(source) or {}).get("model") or rule.get("model")}
    model = str(rule.get("model") or fallback_model).strip() or fallback_model
    try:
        context = max(1024, int(rule.get("context") or fallback_context))
    except (TypeError, ValueError):
        context = int(fallback_context)
    try:
        max_tokens = max(32, int(rule.get("max_tokens") or fallback_max_tokens))
    except (TypeError, ValueError):
        max_tokens = int(fallback_max_tokens)
    limit = profile_context_limit(root_dir, model)
    if limit and context > limit:
        context = limit
    return {
        "purpose": purpose,
        "normalized_purpose": key,
        "label": str(rule.get("label") or key),
        "model": model,
        "context": context,
        "max_tokens": max_tokens,
        "configured": True,
    }
