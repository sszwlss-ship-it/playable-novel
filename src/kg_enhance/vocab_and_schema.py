#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
受控词表、同义词归一化映射、方向属性定义、提示词草稿与 JSON Schema 常量。
仅依赖 Python 3.11 标准库。
"""

from __future__ import annotations

from typing import Any

# ==============================================================================
# 1. 三维正交受控词表（每个维度 <= 10 个核心词，单标签 <= 3 字，两维拼接 A·B <= 7 字）
# ==============================================================================

DIM_ORDER: dict[str, int] = {"kin": 0, "social": 1, "bond": 2}
DIM_CN_NAMES: dict[str, str] = {
    "kin": "血缘宗亲",
    "social": "社会身份",
    "bond": "情感态度",
}

# kin: 严格只收先天血缘、收养与结拜，绝不收“夫妻/情侣”，从根源消除与 bond 的重复标注
KIN_VOCAB: frozenset[str] = frozenset(
    {"父女", "父子", "母女", "母子", "姐妹", "兄弟", "姐弟", "表亲", "长幼亲", "义亲"}
)

# social: 仅收具备师承、契约、学籍、编制、雇佣或门派阵营的客观社会连接
SOCIAL_VOCAB: frozenset[str] = frozenset(
    {"师生", "师徒", "同门", "同学", "主仆", "护卫", "上下级", "同僚", "盟友", "宿敌"}
)

# bond: 主观情感、婚恋状态与私交恩怨
BOND_VOCAB: frozenset[str] = frozenset(
    {"夫妻", "恋人", "暧昧", "单恋", "挚友", "恩义", "情敌", "嫌隙", "反目", "仇敌"}
)

VOCAB_BY_DIM: dict[str, frozenset[str]] = {
    "kin": KIN_VOCAB,
    "social": SOCIAL_VOCAB,
    "bond": BOND_VOCAB,
}

VALID_V2_KINDS: frozenset[str] = frozenset({"clan", "ally", "love", "rival", "none"})
VALID_DIRS: frozenset[str] = frozenset({"sym", "s2t", "t2s"})

# 严格对称标签：dir 必须为 "sym"，旧版 flipped 必须为 False
STRICT_SYMMETRIC_LABELS: frozenset[str] = frozenset(
    {"同学", "同门", "同僚", "盟友", "宿敌", "夫妻", "恋人", "暧昧", "挚友", "情敌", "反目", "仇敌"}
)

# 严格非对称标签：首字/高位对应施动或尊长端，末字/低位对应受动或晚辈端
# 例如："主仆"(主->仆)、"师生"(师->生)、"护卫"(护卫者->被护卫者)、"单恋"(暗恋方->被暗恋方)
STRICT_ASYMMETRIC_LABELS: frozenset[str] = frozenset(
    {"父女", "父子", "母女", "母子", "长幼亲", "师生", "师徒", "主仆", "护卫", "上下级", "单恋"}
)

# 同义词与反向词归一化映射：raw_word -> (canonical_dim, canonical_label, should_invert_dir)
SYNONYM_TO_CANONICAL: dict[str, tuple[str, str, bool]] = {
    # kin 同义与反向归一
    "亲姐妹": ("kin", "姐妹", False),
    "义姐妹": ("kin", "义亲", False),
    "亲兄弟": ("kin", "兄弟", False),
    "结拜": ("kin", "义亲", False),
    "义父女": ("kin", "义亲", False),
    "义父子": ("kin", "义亲", False),
    "兄妹": ("kin", "姐弟", False),
    "表姐妹": ("kin", "表亲", False),
    "表兄妹": ("kin", "表亲", False),
    "表姐": ("kin", "表亲", False),
    "表妹": ("kin", "表亲", False),
    "堂姐妹": ("kin", "表亲", False),
    "祖孙": ("kin", "长幼亲", False),
    "叔侄": ("kin", "长幼亲", False),
    "姑侄": ("kin", "长幼亲", False),
    "女父": ("kin", "父女", True),
    "子父": ("kin", "父子", True),
    "女母": ("kin", "母女", True),
    "子母": ("kin", "母子", True),
    # social 同义与反向归一
    "老师": ("social", "师生", False),
    "学生": ("social", "师生", True),
    "生师": ("social", "师生", True),
    "师父": ("social", "师徒", False),
    "徒弟": ("social", "师徒", True),
    "徒师": ("social", "师徒", True),
    "师兄妹": ("social", "同门", False),
    "师姐妹": ("social", "同门", False),
    "师兄弟": ("social", "同门", False),
    "同窗": ("social", "同学", False),
    "室友": ("social", "同学", False),
    "雇主": ("social", "主仆", False),
    "家丁": ("social", "主仆", True),
    "丫鬟": ("social", "主仆", True),
    "仆主": ("social", "主仆", True),
    "保镖": ("social", "护卫", False),
    "贴身保镖": ("social", "护卫", False),
    "上司": ("social", "上下级", False),
    "下属": ("social", "上下级", True),
    "君臣": ("social", "上下级", False),
    "同事": ("social", "同僚", False),
    "合作": ("social", "盟友", False),
    "结盟": ("social", "盟友", False),
    "世仇": ("social", "宿敌", False),
    # bond 同义归一
    "妻子": ("bond", "夫妻", False),
    "丈夫": ("bond", "夫妻", False),
    "平妻": ("bond", "夫妻", False),
    "情侣": ("bond", "恋人", False),
    "女友": ("bond", "恋人", False),
    "男友": ("bond", "恋人", False),
    "红颜": ("bond", "恋人", False),
    "欢喜冤家": ("bond", "暧昧", False),
    "情愫": ("bond", "暧昧", False),
    "暗恋": ("bond", "单恋", False),
    "追求": ("bond", "单恋", False),
    "闺蜜": ("bond", "挚友", False),
    "好友": ("bond", "挚友", False),
    "朋友": ("bond", "挚友", False),
    "死党": ("bond", "挚友", False),
    "救命": ("bond", "恩义", False),
    "恩人": ("bond", "恩义", False),
    "吃醋": ("bond", "情敌", False),
    "不和": ("bond", "嫌隙", False),
    "决裂": ("bond", "反目", False),
    "背叛": ("bond", "反目", False),
    "死敌": ("bond", "仇敌", False),
    "敌人": ("bond", "仇敌", False),
}

# v3 关系页五色调色板映射（严格复用现有五色）
V3_COLOR_PALETTE: dict[str, str] = {
    "kin": "#d4b483",        # 金：血缘宗亲底座
    "social": "#5E9EFF",     # 蓝：社会契约身份与正向盟友
    "bond_love": "#a78bfa",  # 紫：夫妻/恋人/暧昧/单恋
    "bond_rival": "#f87171", # 红：仇敌/反目/宿敌/嫌隙
    "shura": "#fbbf24",      # 琥珀：修罗场/情敌/师生主仆背德张力高亮
}


# ==============================================================================
# 2. 提示词草稿与 llama-server JSON Schema（单槽 12B 本地模型直接可用）
# ==============================================================================

# 严格 <= 400 中文字（332 字）
ALIAS_JUDGE_PROMPT: str = """你是中文小说人物实体消歧专家。请判断每组候选节点是否指代同一人物。
裁决准则：
1. 判为 same（同一人）：姓氏+名与闺名/小名/字号/排行简称对应（如夏绵绵与绵绵），人物阵营与履历吻合，且摘句中从未作为两个独立个体同场对话。
2. 判为 diff（不同人）：同姓兄弟姐妹排字（如方知筠与方知芮）、父子母女、主仆师徒，或摘句出现“A对B道/A与B”等两人同句独立互动。
3. 摘句证据不足或疑似同名龙套时判为 unsure，宁可漏并，严禁误并。
4. 若判为 same，canonical_id 必须选正式全名（无全名选信息量更大者）。
输入为候选对 JSON 数组。仅输出严格符合 Schema 的 JSON，禁止任何解释：
{"decisions":[{"pair_id":"P01","verdict":"same","canonical_id":"夏绵绵","confidence":0.95,"reason":"闺名简称且邻接关系一致"}]}"""

ALIAS_JUDGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["decisions"],
    "additionalProperties": False,
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["pair_id", "verdict", "canonical_id", "confidence", "reason"],
                "additionalProperties": False,
                "properties": {
                    "pair_id": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["same", "diff", "unsure"]},
                    "canonical_id": {"type": "string"},
                    "confidence": {"type": "number"},
                    "reason": {"type": "string", "maxLength": 24},
                },
            },
        }
    },
}

MULTI_LABEL_EXTRACTION_PROMPT: str = """【每幕人物关系多维标签输出规范】
对每一对存在明确关系的 {source, target}，按全书 {stage_count} 幕依次输出 `phases` 数组（无交集的幕输出空数组 `[]`）。
每一幕最多输出 3 个标签对象 `{"dim": "...", "label": "...", "dir": "..."}`，严格遵守三层正交边界，禁止把同一事实拆成多维重复标签：

1. `dim="kin"`（血缘宗亲层，同幕最多1个）：仅限先天血缘、收养或结拜。词表：`父女|父子|母女|母子|姐妹|兄弟|姐弟|表亲|长幼亲|义亲`。
   - 禁令：夫妻或未婚情侣严禁填进 `kin`（一律填 `bond`；仅当两人原本就是表兄妹且又成婚时，才允许同时填 `kin:表亲` + `bond:夫妻`）。
2. `dim="social"`（社会契约身份层，同幕最多1个）：仅限师承、学籍、雇佣、编制或门派阵营。词表：`师生|师徒|同门|同学|主仆|护卫|上下级|同僚|盟友|宿敌`。
   - 禁令：普通朋友、闺蜜、私人仇怨严禁填进 `social`（一律填 `bond`）。
3. `dim="bond"`（情感与婚恋层，同幕最多1个）：主观情感或婚恋状态。词表：`夫妻|恋人|暧昧|单恋|挚友|恩义|情敌|嫌隙|反目|仇敌`。

【方向 `dir` 填写规则】
- 对称关系（同学/同门/同僚/盟友/宿敌/夫妻/恋人/暧昧/挚友/情敌/反目/仇敌）统一填 `"sym"`。
- 非对称关系按“首字对应高位/施动方，末字对应低位/受动方”判定：若 `source` 是师/主/父/母/姐/护卫/单恋发起方，填 `"s2t"`；反之若 `target` 是上述角色，填 `"t2s"`。
- 注意捕捉非男主视角下的女性角色间交叉关系（如女角色之间的 `姐妹`、`师生`、`同门`、`挚友`、`情敌`），即使两人同时是男主的恋人也必须独立标注她们彼此的边。"""
