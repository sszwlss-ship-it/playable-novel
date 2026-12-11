#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
任务二核心模块：升级版人物关系图谱一致性校验器（`graph_check.py`）。
设计原则：
1. 默认只读输出「问题清单」，绝不静默篡改主数据（带 `--apply-safe-fixes` 时仅修复标记 `auto_fixable=True` 的确定性无损项）。
2. 完全向后兼容现有 `check_graph(graph_data) -> (problems, warnings)` 双列表调用接口，同时提供结构化 `check_graph_v3`。
3. 覆盖四大校验域：
   - 对称性与角色辈分方向倒置（如把家丁标成大小姐的“主”、把女儿标成母亲的“母”）
   - 保守单跳传递推断（共现阈值 N=5，严防主角中心星型扩散、超 12 人大阵营完全图、姻亲假传递与跨幕生死错位）
   - 同幕爱恨矛盾与 `flipped` 派生不一致检测
   - `dead_at` 死后幽灵边与 `start` 未出场提前建边检测
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from itertools import combinations
from pathlib import Path
from typing import Any, Literal

from kg_enhance.extract_relations import (
    LOVE_BOND_SET,
    RIVAL_BOND_SET,
    RIVAL_SOCIAL_SET,
    derive_legacy_phase_fields,
    extract_effective_tags_from_phase,
    invert_tag_dir,
)
from kg_enhance.text_index import TextSpanIndex, build_text_span_index, make_pair_key
from kg_enhance.vocab_and_schema import STRICT_ASYMMETRIC_LABELS, STRICT_SYMMETRIC_LABELS, VALID_V2_KINDS

# 大型泛组织黑名单与阵营人数上限（防传递推断把“朝廷/方家”推成全员两两相连）
GENERIC_LARGE_FACTIONS: frozenset[str] = frozenset(
    {"", "无", "未知", "朝廷", "皇室", "皇宫", "江湖", "散修", "百姓", "京城", "金陵", "大华"}
)
MAX_FACTION_SIZE_FOR_TRANSITIVE: int = 12
DEFAULT_COOCCUR_THRESHOLD_N: int = 5

SERVANT_ROLE_MARKERS: tuple[str, ...] = ("家丁", "丫鬟", "侍女", "书童", "仆人", "奴婢", "下人", "护院")
MASTER_ROLE_MARKERS: tuple[str, ...] = ("大小姐", "二小姐", "老爷", "夫人", "家主", "长女", "次女", "少爷", "公子")


@dataclass(slots=True)
class CheckIssue:
    code: str
    severity: Literal["error", "warn"]
    category: Literal["schema", "symmetry", "transitivity", "contradiction", "lifecycle"]
    locator: dict[str, Any]
    message: str
    suggested_action: Literal[
        "fix_schema",
        "flip_dir",
        "normalize_sym",
        "suggest_link",
        "mark_disputed",
        "sync_derived",
        "drop_phase",
        "extend_dead_at",
        "adjust_start",
    ]
    auto_fixable: bool = False

    def format_line(self) -> str:
        loc_parts = []
        if "stage" in self.locator:
            loc_parts.append(f"stage={self.locator['stage']}")
        if "link" in self.locator:
            loc_parts.append("-".join(self.locator["link"]))
        elif "node" in self.locator:
            loc_parts.append(str(self.locator["node"]))
        loc_str = " ".join(loc_parts)
        fix_tag = " [可自动修]" if self.auto_fixable else ""
        return f"[{self.code}] {loc_str}: {self.message} -> 建议:{self.suggested_action}{fix_tag}"


def _head_role(node: dict[str, Any]) -> str:
    role = str(node.get("role", "")).strip()
    return role.split("的")[-1] if role else ""


def _detect_role_inversion(
    u_node: dict[str, Any],
    v_node: dict[str, Any],
    label: str,
    eff_dir: str,
) -> str | None:
    """
    检查非对称标签方向是否与两端角色客观身份设定颠倒。
    eff_dir == 's2t' 表示 u 是首字（主/师/父/母），v 是末字（仆/生/子/女）。
    """
    if eff_dir not in ("s2t", "t2s"):
        return None
    senior, junior = (u_node, v_node) if eff_dir == "s2t" else (v_node, u_node)
    s_head, j_head = _head_role(senior), _head_role(junior)
    s_full_role, j_full_role = str(senior.get("role", "")), str(junior.get("role", ""))

    if label == "主仆":
        s_is_servant = any(m in s_head for m in SERVANT_ROLE_MARKERS)
        j_is_master = any(m in j_head for m in MASTER_ROLE_MARKERS) and not any(
            m in j_head for m in SERVANT_ROLE_MARKERS
        )
        if s_is_servant and j_is_master:
            return f"‘主仆’方向颠倒：{senior['id']}({s_full_role}) 被标为主，{junior['id']}({j_full_role}) 被标为仆"

    if label in {"父女", "父子", "母女", "母子"}:
        # 若所谓“父母端”的 role 明确写着“<晚辈端>之女/之子/长女/次女”
        if f"{junior['id']}之女" in s_full_role or f"{junior['id']}之子" in s_full_role:
            return f"‘{label}’辈分颠倒：{senior['id']}({s_full_role}) 实为 {junior['id']} 的子女"

    if label in {"师生", "师徒"}:
        if f"{junior['id']}之徒" in s_full_role or f"{junior['id']}的学生" in s_full_role:
            return f"‘{label}’师承颠倒：{senior['id']}({s_full_role}) 实为 {junior['id']} 的学生/徒弟"

    return None


def check_graph_v3(
    graph_data: dict[str, Any],
    idx: TextSpanIndex | None = None,
    cooccur_threshold_n: int = DEFAULT_COOCCUR_THRESHOLD_N,
    ignore_codes: set[str] | None = None,
) -> list[CheckIssue]:
    """执行全量一致性核验，返回结构化 CheckIssue 清单。"""
    ignore = ignore_codes or set()
    issues: list[CheckIssue] = []

    def emit(issue: CheckIssue) -> None:
        if issue.code not in ignore:
            issues.append(issue)

    stage_names = graph_data.get("stage_names", [])
    num_stages = len(stage_names)
    protagonist = graph_data.get("protagonist_name", "")
    nodes = graph_data.get("nodes", [])
    links = graph_data.get("links", [])

    node_map: dict[str, dict[str, Any]] = {}
    for n in nodes:
        nid = n.get("id", "")
        if nid in node_map:
            emit(
                CheckIssue(
                    code="SCHEMA_DUP_NODE",
                    severity="error",
                    category="schema",
                    locator={"node": nid},
                    message=f"存在重复节点 ID '{nid}'",
                    suggested_action="fix_schema",
                )
            )
        node_map[nid] = n
        if len(n.get("stage_bio", [])) != num_stages:
            emit(
                CheckIssue(
                    code="SCHEMA_BIO_LEN",
                    severity="error",
                    category="schema",
                    locator={"node": nid},
                    message=f"stage_bio 长度({len(n.get('stage_bio', []))})与幕数({num_stages})不一致",
                    suggested_action="fix_schema",
                )
            )

    faction_counts = Counter(
        n.get("faction", "")
        for n in nodes
        if n.get("faction", "") not in GENERIC_LARGE_FACTIONS
    )

    seen_undirected_pairs: set[tuple[str, str]] = set()
    # 按幕构建结构化邻接表供传递推断使用：stage -> u -> v -> list_of_oriented_tags
    stage_adj: list[dict[str, dict[str, list[dict[str, str]]]]] = [
        defaultdict(lambda: defaultdict(list)) for _ in range(num_stages)
    ]
    any_stage_pairs: set[tuple[str, str]] = set()

    for lk in links:
        s, t = lk.get("source", ""), lk.get("target", "")
        if s == t:
            emit(
                CheckIssue(
                    code="SCHEMA_SELF_LOOP",
                    severity="error",
                    category="schema",
                    locator={"link": [s, t]},
                    message="存在自环无向边",
                    suggested_action="fix_schema",
                    auto_fixable=True,
                )
            )
            continue

        if s not in node_map or t not in node_map:
            emit(
                CheckIssue(
                    code="SCHEMA_DANGLING_EDGE",
                    severity="error",
                    category="schema",
                    locator={"link": [s, t]},
                    message="边引用了不存在于 nodes[] 中的角色 ID",
                    suggested_action="fix_schema",
                )
            )
            continue

        pkey = make_pair_key(s, t)
        if pkey in seen_undirected_pairs:
            emit(
                CheckIssue(
                    code="SCHEMA_DUP_LINK",
                    severity="error",
                    category="schema",
                    locator={"link": [s, t]},
                    message=f"同一对人物存在多条重复无向边 ({s}, {t})",
                    suggested_action="fix_schema",
                )
            )
        seen_undirected_pairs.add(pkey)

        phases = lk.get("phases", [])
        if len(phases) != num_stages:
            emit(
                CheckIssue(
                    code="SCHEMA_PHASE_LEN",
                    severity="error",
                    category="schema",
                    locator={"link": [s, t]},
                    message=f"phases 长度({len(phases)})不等于幕数({num_stages})",
                    suggested_action="fix_schema",
                )
            )
            continue

        u_node, v_node = node_map[s], node_map[t]
        min_dead = min(int(u_node.get("dead_at", num_stages)), int(v_node.get("dead_at", num_stages)))
        max_start = max(int(u_node.get("start", 0)), int(v_node.get("start", 0)))

        for st, ph in enumerate(phases):
            kind = ph.get("kind", "none")
            label = str(ph.get("label", ""))
            flipped = bool(ph.get("flipped", False))

            if kind not in VALID_V2_KINDS:
                emit(
                    CheckIssue(
                        code="SCHEMA_INVALID_KIND",
                        severity="error",
                        category="schema",
                        locator={"link": [s, t], "stage": st},
                        message=f"非法 kind 值 '{kind}'",
                        suggested_action="fix_schema",
                    )
                )
            if len(label) > 8:
                emit(
                    CheckIssue(
                        code="SCHEMA_LABEL_TOO_LONG",
                        severity="error",
                        category="schema",
                        locator={"link": [s, t], "stage": st},
                        message=f"label '{label}' 超过 8 字硬上限",
                        suggested_action="fix_schema",
                    )
                )

            if kind == "none":
                continue

            any_stage_pairs.add(pkey)

            # 1. 生死生命周期核验（dead_at 早于或等于当前活跃幕）
            if st >= min_dead:
                dead_who = s if int(u_node.get("dead_at", num_stages)) <= st else t
                # 若有原文索引且死者在全书大量存活段落，提示检查 dead_at 是否过早，否则建议丢弃该幕幽灵边
                action: Literal["drop_phase", "extend_dead_at"] = "drop_phase"
                emit(
                    CheckIssue(
                        code="LIFE_POSTHUMOUS_EDGE",
                        severity="error",
                        category="lifecycle",
                        locator={"link": [s, t], "stage": st, "dead_node": dead_who},
                        message=f"角色 '{dead_who}' dead_at={node_map[dead_who].get('dead_at')} 早于或等于第 {st} 幕，却仍标有活跃关系 '{label}'",
                        suggested_action=action,
                    )
                )
            if st < max_start:
                late_who = s if int(u_node.get("start", 0)) > st else t
                emit(
                    CheckIssue(
                        code="LIFE_BEFORE_START",
                        severity="warn",
                        category="lifecycle",
                        locator={"link": [s, t], "stage": st, "node": late_who},
                        message=f"角色 '{late_who}' start={node_map[late_who].get('start')} 晚于第 {st} 幕，却提前出现活跃关系 '{label}'",
                        suggested_action="adjust_start",
                    )
                )

            # 2. 对称性、方向与派生一致性检查
            eff_tags = extract_effective_tags_from_phase(ph)
            if "tags" in ph and ph["tags"]:
                exp_label, exp_kind, exp_flipped = derive_legacy_phase_fields(eff_tags)
                if exp_kind != kind or exp_flipped != flipped:
                    emit(
                        CheckIssue(
                            code="CONTRA_DERIVED_MISMATCH",
                            severity="error",
                            category="contradiction",
                            locator={"link": [s, t], "stage": st},
                            message=f"主字段 (kind={kind}, flipped={flipped}) 与 tags 派生值 ({exp_kind}, {exp_flipped}) 不一致",
                            suggested_action="sync_derived",
                            auto_fixable=True,
                        )
                    )
            else:
                if label in STRICT_SYMMETRIC_LABELS and flipped:
                    emit(
                        CheckIssue(
                            code="SYM_FLIPPED_NOISE",
                            severity="warn",
                            category="symmetry",
                            locator={"link": [s, t], "stage": st},
                            message=f"对称标签 '{label}' 不应设置 flipped=true",
                            suggested_action="normalize_sym",
                            auto_fixable=True,
                        )
                    )

            for tg in eff_tags:
                tg_label, tg_dir = tg["label"], tg.get("dir", "sym")
                if tg_label in STRICT_SYMMETRIC_LABELS and tg_dir != "sym":
                    emit(
                        CheckIssue(
                            code="SYM_TAG_DIR_NOISE",
                            severity="warn",
                            category="symmetry",
                            locator={"link": [s, t], "stage": st},
                            message=f"对称子标签 '{tg_label}' 的 dir 应为 'sym'（当前为 '{tg_dir}'）",
                            suggested_action="normalize_sym",
                            auto_fixable=True,
                        )
                    )
                if tg_label in STRICT_ASYMMETRIC_LABELS:
                    inv_msg = _detect_role_inversion(u_node, v_node, tg_label, tg_dir)
                    if inv_msg:
                        emit(
                            CheckIssue(
                                code="DIR_ROLE_INVERTED",
                                severity="error",
                                category="symmetry",
                                locator={"link": [s, t], "stage": st},
                                message=inv_msg,
                                suggested_action="flip_dir",
                            )
                        )

            # 3. 同幕 love 与 rival 矛盾并存检测
            has_love = any(tg["dim"] == "bond" and tg["label"] in LOVE_BOND_SET for tg in eff_tags)
            has_rival = any(
                (tg["dim"] == "bond" and tg["label"] in RIVAL_BOND_SET - {"情敌"})
                or (tg["dim"] == "social" and tg["label"] in RIVAL_SOCIAL_SET)
                for tg in eff_tags
            )
            if has_love and has_rival and not ph.get("disputed", False):
                emit(
                    CheckIssue(
                        code="CONTRA_LOVE_RIVAL",
                        severity="warn",
                        category="contradiction",
                        locator={"link": [s, t], "stage": st},
                        message=f"同一幕同时存在婚恋标签与敌对反目标签 ({[t['label'] for t in eff_tags]}) 且未标 disputed",
                        suggested_action="mark_disputed",
                    )
                )

            # 填入当幕双向邻接表供单跳传递检查使用
            for tg in eff_tags:
                stage_adj[st][s][t].append(tg)
                stage_adj[st][t][s].append(
                    {"dim": tg["dim"], "label": tg["label"], "dir": invert_tag_dir(tg.get("dir", "sym"))}
                )

    # 4. 保守单跳传递推断（仅做 1-hop 三角提示，严格遵守四类反例护栏）
    suggested_trans_pairs: set[tuple[str, str]] = set()

    for st in range(num_stages):
        adj = stage_adj[st]
        for b_id, nbr_dict in adj.items():
            # 反例守卫 1：禁止通过主角中心辐射传递！且中介度数过高（>25）时跳过
            if b_id == protagonist or len(nbr_dict) > 25:
                continue

            nbr_ids = sorted(nbr_dict.keys())
            for a_id, c_id in combinations(nbr_ids, 2):
                pkey = make_pair_key(a_id, c_id)
                if pkey in any_stage_pairs or pkey in suggested_trans_pairs:
                    continue

                na, nb, nc = node_map[a_id], node_map[b_id], node_map[c_id]
                # 仅关注至少一方为核心/重要角色（tier <= 2），避免给边缘龙套补满网格
                if min(int(na.get("tier", 3)), int(nc.get("tier", 3))) > 2:
                    continue
                # 反例守卫 2：生死与登场窗口必须在当前幕重叠有效
                if st >= min(int(na.get("dead_at", num_stages)), int(nc.get("dead_at", num_stages))):
                    continue
                if st < max(int(na.get("start", 0)), int(nc.get("start", 0))):
                    continue

                tags_ba = nbr_dict[a_id]  # 方向均为 b -> a
                tags_bc = nbr_dict[c_id]  # 方向均为 b -> c

                # 若中介边当幕存在敌对/反目（如叛出师门），禁止做同门/同窗传递
                if any(t["label"] in {"反目", "仇敌", "宿敌"} for t in [*tags_ba, *tags_bc]):
                    continue

                inferred_desc: str | None = None

                # 规则 T1：同门/师徒传递 -> 同门（要求三人非泛化阵营一致，且阵营总人数 <= 12）
                fa, fb, fc = na.get("faction", ""), nb.get("faction", ""), nc.get("faction", "")
                if (
                    fa not in GENERIC_LARGE_FACTIONS
                    and fa == fb == fc
                    and faction_counts[fa] <= MAX_FACTION_SIZE_FOR_TRANSITIVE
                    and any(t["label"] in {"同门", "师徒", "师生"} for t in tags_ba)
                    and any(t["label"] in {"同门", "师徒", "师生"} for t in tags_bc)
                ):
                    inferred_desc = f"同属小型宗门/学派‘{fa}’且均与 {b_id} 为师门关系 -> 建议补‘同门’"

                # 规则 T2：精确直系血亲传递（反例守卫 3：绝不在粗粒度 clan 或夫妻姻亲上传递！）
                if inferred_desc is None:
                    b_is_parent_of_a = any(
                        t["label"] in {"父女", "父子", "母女", "母子"} and t["dir"] == "s2t" for t in tags_ba
                    )
                    b_is_parent_of_c = any(
                        t["label"] in {"父女", "父子", "母女", "母子"} and t["dir"] == "s2t" for t in tags_bc
                    )
                    if b_is_parent_of_a and b_is_parent_of_c:
                        inferred_desc = f"共同父母 {b_id} -> 建议补手足血亲（姐妹/兄弟/姐弟）"
                    elif any(t["label"] == "姐妹" for t in tags_ba) and any(t["label"] == "姐妹" for t in tags_bc):
                        inferred_desc = f"均与 {b_id} 为姐妹 -> 建议补‘姐妹’"

                # 规则 T3：同幕同窗传递
                if inferred_desc is None:
                    if any(t["label"] == "同学" for t in tags_ba) and any(t["label"] == "同学" for t in tags_bc):
                        inferred_desc = f"第 {st} 幕均与 {b_id} 为同学 -> 建议补‘同学’"

                if inferred_desc is None:
                    continue

                # 原文共现门槛校验（N=5 段独立共现，或 >=2 次同句不重叠共现）
                if idx is not None:
                    p_co = idx.para_cooccur_count(a_id, c_id)
                    s_co = idx.sent_cooccur_count(a_id, c_id)
                    if p_co < cooccur_threshold_n and s_co < 2:
                        continue
                    co_note = f"（原文共现 {p_co} 段 / {s_co} 句）"
                else:
                    co_note = "（未挂载原文索引，仅结构命中）"

                suggested_trans_pairs.add(pkey)
                emit(
                    CheckIssue(
                        code="TRANS_SUGGEST",
                        severity="warn",
                        category="transitivity",
                        locator={"link": list(pkey), "stage": st, "via": b_id},
                        message=f"{inferred_desc}{co_note}",
                        suggested_action="suggest_link",
                    )
                )

    return issues


def check_graph(
    graph_data: dict[str, Any],
    novel_path: Path | None = None,
    raw_text: str | None = None,
) -> tuple[list[str], list[str]]:
    """
    兼容现有 `graph_check.py` 的标准入口：返回 `(problems, warnings)` 两个人类可读字符串列表。
    - `severity == "error"` 归入 `problems`
    - `severity == "warn"` 归入 `warnings`
    """
    idx = (
        build_text_span_index(graph_data.get("nodes", []), novel_path=novel_path, raw_text=raw_text)
        if (novel_path is not None or raw_text is not None)
        else None
    )
    issues = check_graph_v3(graph_data, idx=idx)
    problems = [iss.format_line() for iss in issues if iss.severity == "error"]
    warnings = [iss.format_line() for iss in issues if iss.severity == "warn"]
    return (problems, warnings)


def main() -> None:
    parser = argparse.ArgumentParser(description="长篇小说人物关系图谱一致性校验器 (v2/v3 兼容)")
    parser.add_argument("graph", type=Path, help="待校验的图谱 JSON 路径")
    parser.add_argument("--novel", type=Path, default=None, help="可选：小说原文 TXT 路径（启用 N=5 原文共现核验）")
    parser.add_argument("--report-out", type=Path, default=None, help="可选：导出结构化 校验报告.json 路径")
    parser.add_argument("--cooccur-n", type=int, default=DEFAULT_COOCCUR_THRESHOLD_N, help="传递补边最低同段共现次数 N（默认 5）")
    parser.add_argument("--ignore-checks", type=str, default="", help="逗号分隔的忽略规则码，如 LIFE_POSTHUMOUS_EDGE,TRANS_SUGGEST")
    args = parser.parse_args()

    data = json.loads(args.graph.read_text(encoding="utf-8"))
    idx = build_text_span_index(data.get("nodes", []), novel_path=args.novel) if args.novel else None
    ignore_set = {c.strip() for c in args.ignore_checks.split(",") if c.strip()}

    issues = check_graph_v3(data, idx=idx, cooccur_threshold_n=args.cooccur_n, ignore_codes=ignore_set)
    problems = [i for i in issues if i.severity == "error"]
    warnings = [i for i in issues if i.severity == "warn"]

    print(f"=== 校验完成：{args.graph.name} | Problems(error): {len(problems)} | Warnings(warn): {len(warnings)} ===")
    for p in problems:
        print("  [ERROR]", p.format_line())
    for w in warnings:
        print("  [WARN] ", w.format_line())

    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "book_title": data.get("book_title", ""),
            "error_count": len(problems),
            "warn_count": len(warnings),
            "problems": [i.format_line() for i in problems],
            "warnings": [i.format_line() for i in warnings],
            "issues": [asdict(i) for i in issues],
        }
        args.report_out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"结构化校验报告已写入：{args.report_out}")


if __name__ == "__main__":
    main()
