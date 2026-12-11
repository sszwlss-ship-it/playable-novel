#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
任务三核心模块：多标签清洗、正交边界去重与旧版 v2 字段（label / kind / flipped）确定性派生。
保证：
1. 任意新结构派生出的 `kind` 严格属于 {clan, ally, love, rival, none}，`len(label) <= 8`。
2. `evidence` 字段原样保留确定性摘句，绝不篡改或拼接。
3. 提供 `strip_v3_fields` 支持一键剥离 v3 扩展字段回退至纯净 v2 JSON。
"""

from __future__ import annotations

import copy
from typing import Any

from .vocab_and_schema import (
    DIM_ORDER,
    STRICT_SYMMETRIC_LABELS,
    SYNONYM_TO_CANONICAL,
    VALID_DIRS,
    VOCAB_BY_DIM,
)

LOVE_BOND_SET: frozenset[str] = frozenset({"夫妻", "恋人", "暧昧", "单恋"})
RIVAL_BOND_SET: frozenset[str] = frozenset({"仇敌", "反目", "情敌"})
RIVAL_SOCIAL_SET: frozenset[str] = frozenset({"宿敌"})

KIND_DEFAULT_DIM: dict[str, str] = {
    "clan": "kin",
    "ally": "social",
    "love": "bond",
    "rival": "bond",
}


def invert_tag_dir(direction: str) -> str:
    if direction == "s2t":
        return "t2s"
    if direction == "t2s":
        return "s2t"
    return "sym"


def normalize_phase_tags(
    raw_tags: list[dict[str, Any]],
    source_node: dict[str, Any] | None = None,
    target_node: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """
    清洗并正交化单幕 tags 列表：
    1. 同义词/反向词映射至标准词表（如 "家丁" -> ("social", "主仆", dir反转)；"闺蜜" -> ("bond", "挚友")）
    2. 拦截跨维错位（如误把“夫妻”塞进 kin 时自动迁入 bond）
    3. 每个 dim 同幕最多保留 1 个最高优标签（从物理上封死同维近义堆砌）
    4. 跨维冗余折叠：若同阵营两人同时标了 social:宿敌 与 bond:仇敌，折叠掉 social:宿敌
    """
    by_dim: dict[str, dict[str, str]] = {}

    for item in raw_tags or []:
        if not isinstance(item, dict):
            continue
        raw_dim = str(item.get("dim", "")).strip()
        raw_label = str(item.get("label", "")).strip()
        raw_dir = str(item.get("dir", "sym")).strip()
        if not raw_label:
            continue

        if raw_dir in ("双向", "bidirectional", "undirected"):
            raw_dir = "sym"
        elif raw_dir == "单向":
            raw_dir = "s2t"
        elif raw_dir not in VALID_DIRS:
            raw_dir = "sym"

        # 先查同义词与反向词表
        if raw_label in SYNONYM_TO_CANONICAL:
            mapped_dim, mapped_label, need_invert = SYNONYM_TO_CANONICAL[raw_label]
            dim = mapped_dim
            label = mapped_label
            direction = invert_tag_dir(raw_dir) if need_invert else raw_dir
        else:
            # 检查是否直接命中标准词表（即使模型填错了 dim 也自动纠正到标准词表所属 dim）
            matched_dim = next((d for d, vocab in VOCAB_BY_DIM.items() if raw_label in vocab), None)
            dim = matched_dim or (raw_dim if raw_dim in DIM_ORDER else "social")
            label = raw_label[:3]  # 截断防超长，确保两词拼接 A·B <= 7 字
            direction = raw_dir

        if label in STRICT_SYMMETRIC_LABELS:
            direction = "sym"

        # 每个维度只保留首个标签
        if dim not in by_dim:
            by_dim[dim] = {"dim": dim, "label": label, "dir": direction}

    # 跨维冗余折叠：同阵营无门派世仇时，social:宿敌 与 bond:仇敌 折叠为 bond:仇敌
    if "social" in by_dim and "bond" in by_dim:
        if by_dim["social"]["label"] == "宿敌" and by_dim["bond"]["label"] in {"仇敌", "反目"}:
            f1 = (source_node or {}).get("faction", "")
            f2 = (target_node or {}).get("faction", "")
            if not f1 or not f2 or f1 == f2:
                by_dim.pop("social", None)

    return [by_dim[d] for d in ("kin", "social", "bond") if d in by_dim]


def derive_legacy_phase_fields(tags: list[dict[str, str]]) -> tuple[str, str, bool]:
    """
    从 v3 `tags` 确定性派生旧版四页渲染器所需的 `(label, kind, flipped)`：
    - kind 优先级瀑布：love > rival > clan > ally（无标签为 none）
    - label：按 kin -> social -> bond 取前 2 个标签以 '·' 拼接，恒 <= 8 字
    - flipped：取决定 kind 的主导标签（若主导标签为 sym，回退取首个非 sym 标签），dir == "t2s" 时为 True
    """
    if not tags:
        return ("", "none", False)

    ordered = sorted(tags, key=lambda t: DIM_ORDER.get(t["dim"], 99))

    lead_tag: dict[str, str] | None = None
    kind = "ally"

    love_tag = next((t for t in ordered if t["dim"] == "bond" and t["label"] in LOVE_BOND_SET), None)
    rival_tag = next(
        (
            t
            for t in ordered
            if (t["dim"] == "bond" and t["label"] in RIVAL_BOND_SET)
            or (t["dim"] == "social" and t["label"] in RIVAL_SOCIAL_SET)
        ),
        None,
    )
    kin_tag = next((t for t in ordered if t["dim"] == "kin"), None)

    if love_tag is not None:
        kind = "love"
        lead_tag = love_tag
    elif rival_tag is not None:
        kind = "rival"
        lead_tag = rival_tag
    elif kin_tag is not None:
        kind = "clan"
        lead_tag = kin_tag
    else:
        kind = "ally"
        lead_tag = ordered[0]

    if len(ordered) == 1:
        label = ordered[0]["label"][:8]
    else:
        # 优先展示“身份底座(kin/social) + 情感状态(bond)”组合
        joined = f"{ordered[0]['label']}·{ordered[-1]['label']}" if len(ordered) == 3 else f"{ordered[0]['label']}·{ordered[1]['label']}"
        label = joined[:8]

    dir_carrier = lead_tag
    if dir_carrier is None or dir_carrier.get("dir", "sym") == "sym":
        dir_carrier = next((t for t in ordered if t.get("dir", "sym") != "sym"), lead_tag)

    flipped = bool(dir_carrier and dir_carrier.get("dir") == "t2s")
    return (label, kind, flipped)


def extract_effective_tags_from_phase(phase: dict[str, Any]) -> list[dict[str, str]]:
    """
    兼容读取器：若 phase 已含 v3 `tags` 则直接归一化返回；
    若为无 `tags` 的老 v2 数据，支持将 `label`（含 '·' 或 '/' 分隔复合词）无损映射为等效 tags 列表。
    """
    if "tags" in phase and isinstance(phase["tags"], list):
        return normalize_phase_tags(phase["tags"])

    kind = phase.get("kind", "none")
    raw_label = str(phase.get("label", "")).strip()
    if kind == "none" or not raw_label:
        return []

    default_dir = "t2s" if phase.get("flipped", False) else "s2t"
    default_dim = KIND_DEFAULT_DIM.get(kind, "social")

    parts = [p.strip() for p in raw_label.replace("/", "·").replace("+", "·").split("·") if p.strip()]
    synth_raw = [{"dim": default_dim, "label": p, "dir": default_dir} for p in parts]
    return normalize_phase_tags(synth_raw)


def sync_phase_v3_to_legacy(
    phase: dict[str, Any],
    source_node: dict[str, Any] | None = None,
    target_node: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """根据 phase['tags'] 原地同步归一化并刷新 label / kind / flipped，绝不改动 evidence。"""
    evidence = phase.get("evidence", "")
    tags = normalize_phase_tags(phase.get("tags", []), source_node, target_node)
    label, kind, flipped = derive_legacy_phase_fields(tags)
    phase["label"] = label
    phase["kind"] = kind
    phase["flipped"] = flipped
    phase["evidence"] = evidence
    if tags:
        phase["tags"] = tags
    else:
        phase.pop("tags", None)
    return phase


def strip_v3_fields(graph_data: dict[str, Any]) -> dict[str, Any]:
    """一键回退工具：剥离所有 v3 新增可选字段，导出纯净的 schema_version=2 数据结构。"""
    out = copy.deepcopy(graph_data)
    out["schema_version"] = 2
    out.pop("shura_fields", None)
    for node in out.get("nodes", []):
        node.pop("merged_from", None)
    for link in out.get("links", []):
        for phase in link.get("phases", []):
            for v3_key in ("tags", "tension", "disputed", "shura_ids"):
                phase.pop(v3_key, None)
    return out
