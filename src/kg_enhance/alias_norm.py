#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
任务一核心模块：别名归一化（候选召回、硬否决排歧、单槽 12B 批量裁决、无损图合并与离线零模型重放）。
仅依赖 Python 3.11 标准库。
"""

from __future__ import annotations

import argparse
import copy
import json
import re
from collections import defaultdict
from itertools import combinations
from pathlib import Path
from typing import Any

from .extract_relations import (
    derive_legacy_phase_fields,
    extract_effective_tags_from_phase,
    invert_tag_dir,
    normalize_phase_tags,
)
from .llm_client import LlmJsonCaller, make_llama_server_caller
from .text_index import GENERIC_SURFACE_TERMS, TextSpanIndex, build_text_span_index, collect_node_surface_forms, make_pair_key
from .vocab_and_schema import ALIAS_JUDGE_PROMPT, ALIAS_JUDGE_SCHEMA

# 常见复姓与单姓集合（用于同姓短称、尊称派生与正式全名选举）
COMPOUND_SURNAMES: frozenset[str] = frozenset(
    {"欧阳", "司徒", "上官", "慕容", "诸葛", "宇文", "独孤", "皇甫", "令狐", "长孙", "南宫", "东方", "西门", "夏侯", "公孙", "轩辕"}
)
COMMON_SINGLE_SURNAMES: frozenset[str] = frozenset(
    list(
        "李王张刘陈杨赵黄周吴徐孙胡朱高林何郭马罗梁宋郑谢韩唐冯于董萧肖程曹袁邓许傅沈曾彭吕苏卢蒋蔡贾丁魏薛叶阎余潘杜戴夏钟汪田任姜范方石姚谭廖邹熊金陆郝孔白崔康毛邱秦江史顾侯邵孟龙万段雷钱汤尹黎易常武乔贺赖龚文安宁柳白楚燕洛月冷冰玉云花柳叶苏秦"
    )
)

TITLE_SUFFIX_RE = re.compile(
    r"^(?:大小姐|二小姐|三小姐|小姐|公子|少爷|老爷|夫人|大人|姑娘|女侠|仙子|圣女|妖女|总管|家丁|寨主|教主|盟主|大师|道长|将军|尚书|侍郎|王爷|公主|[一二三四五六七八九十]+(?:哥|姐|弟|妹|叔|伯|爷)?)$"
)
DIMINUTIVE_AFFIX_RE = re.compile(r"^(?:[小阿老](.+)|(.+)[儿姐哥妹弟爷公老])$")

# 仅针对 role 的核心中心语（取最后一个“的”之后的名词短语）做性别与辈分冲突检测，防止“大小姐的家丁”误判为女性
FEMALE_HEAD_MARKERS: tuple[str, ...] = (
    "长女", "次女", "幼女", "独女", "之女", "女儿", "大小姐", "二小姐", "小姐", "夫人", "姨娘",
    "姑娘", "丫鬟", "侍女", "圣女", "妖女", "仙子", "公主", "太后", "皇后", "贵妃", "娘娘",
    "尼姑", "师太", "寡妇", "母亲", "生母", "姐姐", "妹妹", "表姐", "表妹", "红颜", "才女",
)
MALE_HEAD_MARKERS: tuple[str, ...] = (
    "长子", "次子", "幼子", "独子", "之子", "儿子", "公子", "少爷", "老爷", "家丁", "书童",
    "太监", "公公", "和尚", "高僧", "皇子", "太子", "王爷", "皇帝", "父亲", "生父", "哥哥",
    "弟弟", "老汉", "大汉", "壮汉", "才子", "驸马",
)
ORDINAL_KIN_MARKERS: tuple[set[str], ...] = (
    {"长女", "大小姐", "大姐"},
    {"次女", "二小姐", "二姐"},
    {"三女", "三小姐", "三妹"},
    {"长子", "大少爷", "大哥"},
    {"次子", "二少爷", "二哥"},
)
ANTONYM_SHORT_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        make_pair_key("大小姐", "二小姐"),
        make_pair_key("长女", "次女"),
        make_pair_key("老爷", "夫人"),
        make_pair_key("公子", "小姐"),
        make_pair_key("师父", "师娘"),
        make_pair_key("师兄", "师妹"),
        make_pair_key("师姐", "师妹"),
        make_pair_key("姐姐", "妹妹"),
        make_pair_key("哥哥", "弟弟"),
    }
)


def extract_surname(name: str) -> str:
    if len(name) >= 3 and name[:2] in COMPOUND_SURNAMES:
        return name[:2]
    if len(name) >= 2 and name[0] in COMMON_SINGLE_SURNAMES:
        return name[0]
    return ""


def is_formal_fullname(name: str) -> bool:
    if name in GENERIC_SURFACE_TERMS:
        return False
    sn = extract_surname(name)
    if not sn:
        return False
    rest = name[len(sn) :]
    if not (1 <= len(rest) <= 2):
        return False
    if TITLE_SUFFIX_RE.match(rest):
        return False
    return True


def is_edit_distance_one(a: str, b: str) -> bool:
    la, lb = len(a), len(b)
    if abs(la - lb) > 1 or a == b:
        return False
    if make_pair_key(a, b) in ANTONYM_SHORT_PAIRS:
        return False
    if la == lb:
        diffs = sum(1 for ca, cb in zip(a, b) if ca != cb)
        return diffs == 1
    # 长度相差 1（等价于单字符插入/删除，当短串>=2且为子串时已由 substr 覆盖，此处覆盖中间插删如 方知大筠/方知筠）
    short, long_s = (a, b) if la < lb else (b, a)
    i = j = diffs = 0
    while i < len(short) and j < len(long_s):
        if short[i] == long_s[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            j += 1
            if diffs > 1:
                return False
    return True


def _match_diminutive(forms_u: set[str], forms_v: set[str]) -> bool:
    """匹配 '秋岚 <-> 岚儿'、'方知筠 <-> 筠筠'、'杭景舟 <-> 小杭' 等昵称派生。"""
    for full_cand in forms_u | forms_v:
        if not is_formal_fullname(full_cand):
            continue
        sn = extract_surname(full_cand)
        given = full_cand[len(sn) :]
        tail_char = given[-1]
        other_pool = forms_v if full_cand in forms_u else forms_u
        for other in other_pool:
            if other == tail_char * 2:  # 叠字昵称：筠筠、凝凝
                return True
            m = DIMINUTIVE_AFFIX_RE.match(other)
            if m:
                stem = m.group(1) or m.group(2)
                if stem and (stem == given or stem == tail_char or stem == sn):
                    return True
    return False


def _match_surname_short(u: dict[str, Any], v: dict[str, Any], forms_u: set[str], forms_v: set[str]) -> bool:
    """匹配同姓短称或姓+尊称（如 方知筠 <-> 知筠 / 方大小姐，杭景舟 <-> 杭二）。"""
    for a in forms_u:
        for b in forms_v:
            if a == b:
                continue
            for full_s, short_s in ((a, b), (b, a)):
                sn = extract_surname(full_s)
                if not sn or not is_formal_fullname(full_s):
                    continue
                given = full_s[len(sn) :]
                if len(given) >= 2 and short_s == given:
                    return True
                if short_s.startswith(sn):
                    tail = short_s[len(sn) :]
                    if tail and TITLE_SUFFIX_RE.match(tail):
                        return True
    return False


def _is_sibling_generation_pattern(id_a: str, id_b: str) -> bool:
    """识别 '方知筠 / 方知芮'（同姓 + 同辈分排字，仅末字或中间字不同）。"""
    sn_a, sn_b = extract_surname(id_a), extract_surname(id_b)
    if not sn_a or sn_a != sn_b:
        return False
    ga, gb = id_a[len(sn_a) :], id_b[len(sn_b) :]
    if len(ga) == 2 and len(gb) == 2 and ga != gb:
        if ga[0] == gb[0] or ga[1] == gb[1]:
            return True
    return False


def _infer_head_gender(node: dict[str, Any]) -> str:
    role = str(node.get("role", "")).strip()
    head = role.split("的")[-1] if role else ""
    aliases_text = " ".join(str(a) for a in node.get("aliases", []) if "的" not in str(a))
    probe = f"{head} {aliases_text}"
    has_f = any(m in probe for m in FEMALE_HEAD_MARKERS)
    has_m = any(m in probe for m in MALE_HEAD_MARKERS)
    if has_f and not has_m:
        return "F"
    if has_m and not has_f:
        return "M"
    return "U"


def _extract_ordinal_slot(node: dict[str, Any]) -> int | None:
    role_head = str(node.get("role", "")).split("的")[-1]
    tokens = {role_head, *node.get("aliases", []), node.get("id", "")}
    for slot_idx, marker_set in enumerate(ORDINAL_KIN_MARKERS):
        if any(any(m in tok for m in marker_set) for tok in tokens if tok):
            return slot_idx
    return None


def _build_existing_link_lookup(links: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for lk in links:
        s, t = lk.get("source", ""), lk.get("target", "")
        if s and t and s != t:
            out[make_pair_key(s, t)] = lk
    return out


def _build_neighbor_map(links: list[dict[str, Any]]) -> dict[str, dict[str, set[str]]]:
    """node_id -> {neighbor_id: set_of_active_kinds}"""
    adj: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for lk in links:
        s, t = lk.get("source", ""), lk.get("target", "")
        active_kinds = {p.get("kind", "none") for p in lk.get("phases", []) if p.get("kind", "none") != "none"}
        if s and t and active_kinds:
            adj[s][t].update(active_kinds)
            adj[t][s].update(active_kinds)
    return adj


def select_canonical_id(node_a: dict[str, Any], node_b: dict[str, Any], protagonist_name: str = "") -> tuple[str, str]:
    """选举保留主节点 (keep_id, drop_id)。"""
    for first, second in ((node_a, node_b), (node_b, node_a)):
        if first["id"] == protagonist_name:
            return (first["id"], second["id"])

    fa, fb = is_formal_fullname(node_a["id"]), is_formal_fullname(node_b["id"])
    if fa != fb:
        return (node_a["id"], node_b["id"]) if fa else (node_b["id"], node_a["id"])

    key_a = (int(node_a.get("weight", 0)), -int(node_a.get("tier", 9)), len(node_a["id"]), node_a["id"])
    key_b = (int(node_b.get("weight", 0)), -int(node_b.get("tier", 9)), len(node_b["id"]), node_b["id"])
    return (node_a["id"], node_b["id"]) if key_a >= key_b else (node_b["id"], node_a["id"])


def generate_alias_candidates(
    nodes: list[dict[str, Any]],
    links: list[dict[str, Any]],
    idx: TextSpanIndex,
    protagonist_name: str = "",
) -> list[dict[str, Any]]:
    """
    纯本地四路候选召回 + 三道硬否决排歧门。
    返回包含硬拒绝审计记录与待裁决候选对的完整列表（用于写入 别名合并.json）。
    """
    link_lookup = _build_existing_link_lookup(links)
    neighbor_map = _build_neighbor_map(links)
    forms_by_id = {n["id"]: collect_node_surface_forms(n) for n in nodes}

    results: list[dict[str, Any]] = []
    pair_seq = 1

    for u, v in combinations(nodes, 2):
        uid, vid = u["id"], v["id"]
        fu, fv = forms_by_id[uid], forms_by_id[vid]
        non_gen_u = fu - GENERIC_SURFACE_TERMS
        non_gen_v = fv - GENERIC_SURFACE_TERMS

        channels: list[str] = []
        # R1 包含关系（如 绵绵 ⊂ 夏绵绵）或昵称词缀派生
        has_substr = any(
            len(a) >= 2 and len(b) > len(a) and a in b
            for a in (non_gen_u or fu)
            for b in (non_gen_v or fv)
        ) or any(
            len(b) >= 2 and len(a) > len(b) and b in a
            for a in (non_gen_u or fu)
            for b in (non_gen_v or fv)
        )
        if has_substr or _match_diminutive(fu, fv):
            channels.append("substr")

        # R2 同姓短称/尊称
        if _match_surname_short(u, v, fu, fv):
            channels.append("surname_short")

        # R3 编辑距离 == 1
        if any(
            min(len(a), len(b)) >= 2 and is_edit_distance_one(a, b)
            for a in (non_gen_u or {uid})
            for b in (non_gen_v or {vid})
        ):
            channels.append("edit_dist_1")

        # R4 非泛化别名交集
        if (fu & fv) - GENERIC_SURFACE_TERMS:
            channels.append("alias_intersect")

        if not channels:
            continue

        pkey = make_pair_key(uid, vid)
        sent_co = idx.sent_cooccur_count(uid, vid)
        para_co = idx.para_cooccur_count(uid, vid)
        inter_cnt = idx.interact_count(uid, vid)
        has_reveal = pkey in idx.alias_reveal_hits
        shared_nbrs = sorted(set(neighbor_map[uid].keys()) & set(neighbor_map[vid].keys()))
        direct_link = link_lookup.get(pkey)
        direct_kinds = (
            {p.get("kind", "none") for p in direct_link.get("phases", []) if p.get("kind", "none") != "none"}
            if direct_link
            else set()
        )

        keep_id, drop_id = select_canonical_id(u, v, protagonist_name)
        rule_gate = "pass_to_llm"
        reject_reason = ""

        # 硬否决 HN-1：同姓兄弟姐妹排字命名（如 方知筠 / 方知芮）
        slot_u, slot_v = _extract_ordinal_slot(u), _extract_ordinal_slot(v)
        same_faction = bool(u.get("faction") and u.get("faction") == v.get("faction"))
        if _is_sibling_generation_pattern(uid, vid) and not has_reveal:
            if (
                sent_co >= 1
                or "clan" in direct_kinds
                or (slot_u is not None and slot_v is not None and slot_u != slot_v)
            ):
                rule_gate = "HN1_SIBLING_NAME"
                reject_reason = "同姓同辈排字且存在独立共现/亲属排行互斥"

        # 硬否决 HN-2：同句独立主宾交互高频共现，或已存在有原文证据的亲属/敌对/婚恋边
        if rule_gate == "pass_to_llm" and not has_reveal:
            if inter_cnt >= 2 or (sent_co >= 4 and inter_cnt >= 1):
                rule_gate = "HN2_CO_INTERACT"
                reject_reason = f"原文出现 {inter_cnt} 次同句双人主宾交互（共现 {sent_co} 句）"
            elif direct_kinds & {"clan", "rival", "love"} and sent_co >= 1:
                rule_gate = "HN2_EXISTING_DIRECT_EDGE"
                reject_reason = f"已存在活跃直接关系边 {sorted(direct_kinds)} 且同句独立共现"

        # 硬否决 HN-3：性别核心词互斥、同家族长幼排行互斥、或先死后出且无揭示句
        if rule_gate == "pass_to_llm" and not has_reveal:
            gu, gv = _infer_head_gender(u), _infer_head_gender(v)
            if gu != "U" and gv != "U" and gu != gv:
                rule_gate = "HN3_GENDER_CONFLICT"
                reject_reason = f"角色核心性别特征互斥 ({gu} vs {gv})"
            elif same_faction and slot_u is not None and slot_v is not None and slot_u != slot_v:
                rule_gate = "HN3_ORDINAL_KIN_CONFLICT"
                reject_reason = "同一家族内长幼排行互斥（如长女 vs 次女）"

        # 计算先验置信度分数，用于高置信直通或灰区 Top-K 排序送模型
        score = 0.45
        if has_reveal:
            score += 0.48
        if "alias_intersect" in channels:
            score += 0.35
        if "substr" in channels:
            score += 0.28
        if "surname_short" in channels:
            score += 0.15
        if shared_nbrs:
            score += min(0.15, 0.06 * len(shared_nbrs))
        if same_faction:
            score += 0.08
        if sent_co > 0 and not has_reveal:
            score -= min(0.30, 0.10 * sent_co)
        score = round(max(0.05, min(0.99, score)), 3)

        results.append(
            {
                "pair_id": f"P{pair_seq:03d}",
                "node_a": uid,
                "node_b": vid,
                "keep_id": keep_id,
                "drop_id": drop_id,
                "recall_by": channels,
                "features": {
                    "para_cooccur": para_co,
                    "disjoint_sent_cooccur": sent_co,
                    "interact_hits": inter_cnt,
                    "has_alias_reveal": has_reveal,
                    "shared_neighbors": shared_nbrs[:5],
                },
                "prior_score": score,
                "rule_gate": rule_gate,
                "llm_verdict": "skip_rejected" if rule_gate != "pass_to_llm" else "pending",
                "confidence": 0.0 if rule_gate != "pass_to_llm" else score,
                "reason": reject_reason,
                "snippets": idx.get_judge_snippets(uid, vid),
                "manual_override": None,
                "effective_action": "reject" if rule_gate != "pass_to_llm" else "pending",
            }
        )
        pair_seq += 1

    return results


def filter_and_adjudicate(
    candidates: list[dict[str, Any]],
    nodes: list[dict[str, Any]],
    idx: TextSpanIndex,
    llm_call: LlmJsonCaller | None = None,
    protagonist_name: str = "",
    batch_size: int = 10,
    max_calls: int = 3,
) -> list[dict[str, Any]]:
    """
    对未命中硬否决的候选对执行裁决：
    1. 确定性铁证（含原文“本名/小名”揭示句，或唯一全名包含小名且 0 同句共现 + 共享关系邻居）：直接高置信通过，省去模型调用。
    2. 其余灰区按 prior_score 降序打包，每批 <=10 对，全书最多调用 `max_calls`（默认 <=3 次，远低于 10 次红线）。
    """
    node_map = {n["id"]: n for n in nodes}

    # 统计每个短名能匹配到多少个不同全名（唯一包含才允许免模型高置信直通）
    substr_parent_count: dict[str, int] = defaultdict(int)
    for item in candidates:
        if item["rule_gate"] == "pass_to_llm" and "substr" in item["recall_by"]:
            substr_parent_count[item["drop_id"]] += 1

    gray_queue: list[dict[str, Any]] = []
    for item in candidates:
        if item["rule_gate"] != "pass_to_llm":
            continue

        feats = item["features"]
        keep_n, drop_n = node_map[item["keep_id"]], node_map[item["drop_id"]]
        unique_substr_match = (
            "substr" in item["recall_by"]
            and is_formal_fullname(keep_n["id"])
            and len(drop_n["id"]) >= 2
            and drop_n["id"] in keep_n["id"]
            and substr_parent_count[item["drop_id"]] == 1
            and feats["disjoint_sent_cooccur"] == 0
            and feats["interact_hits"] == 0
            and (bool(feats["shared_neighbors"]) or keep_n.get("faction") == drop_n.get("faction"))
        )

        if feats["has_alias_reveal"] or (
            "alias_intersect" in item["recall_by"] and feats["interact_hits"] == 0
        ) or unique_substr_match:
            item["rule_gate"] = "AUTO_HIGH_CONF"
            item["llm_verdict"] = "same"
            item["confidence"] = max(item["prior_score"], 0.93)
            item["reason"] = "唯一全名包含简称且零同场拆立共现/命中本名揭示"
            item["effective_action"] = "merge"
        else:
            gray_queue.append(item)

    gray_queue.sort(key=lambda x: x["prior_score"], reverse=True)
    budget_cap = batch_size * max_calls
    to_judge = gray_queue[:budget_cap]
    overflow = gray_queue[budget_cap:]

    for item in overflow:
        item["llm_verdict"] = "budget_deferred"
        item["effective_action"] = "review"
        item["reason"] = "超出单本模型调用预算上限，保留不合并供抽查"

    if llm_call is None:
        for item in to_judge:
            item["llm_verdict"] = "offline_no_llm"
            item["effective_action"] = "review"
            item["reason"] = "未连接本地推理服务，灰区候选默认保守不合并"
        return candidates

    for start in range(0, len(to_judge), batch_size):
        batch = to_judge[start : start + batch_size]
        batch_input = []
        for item in batch:
            na, nb = node_map[item["node_a"]], node_map[item["node_b"]]
            batch_input.append(
                {
                    "pair_id": item["pair_id"],
                    "node_a": {
                        "id": na["id"],
                        "aliases": na.get("aliases", []),
                        "faction": na.get("faction", ""),
                        "role": na.get("role", ""),
                    },
                    "node_b": {
                        "id": nb["id"],
                        "aliases": nb.get("aliases", []),
                        "faction": nb.get("faction", ""),
                        "role": nb.get("role", ""),
                    },
                    "shared_neighbors": item["features"]["shared_neighbors"],
                    "snippets": item["snippets"],
                }
            )

        full_prompt = f"{ALIAS_JUDGE_PROMPT}\n\n候选对输入：\n{json.dumps(batch_input, ensure_ascii=False)}"
        resp = llm_call(full_prompt, ALIAS_JUDGE_SCHEMA)
        verdict_map = {d["pair_id"]: d for d in resp.get("decisions", []) if isinstance(d, dict) and "pair_id" in d}

        for item in batch:
            d = verdict_map.get(item["pair_id"])
            if not d:
                item["llm_verdict"] = "unsure"
                item["effective_action"] = "review"
                item["reason"] = "模型未返回该对裁决"
                continue

            verdict = d.get("verdict", "unsure")
            conf = float(d.get("confidence", 0.5))
            cand_canon = str(d.get("canonical_id", "")).strip()
            if cand_canon in (item["node_a"], item["node_b"]) and item["keep_id"] != protagonist_name:
                item["keep_id"] = cand_canon
                item["drop_id"] = item["node_b"] if cand_canon == item["node_a"] else item["node_a"]

            item["llm_verdict"] = verdict
            item["confidence"] = round(conf, 3)
            item["reason"] = str(d.get("reason", ""))[:36]
            item["effective_action"] = "merge" if (verdict == "same" and conf >= 0.80) else (
                "reject" if verdict == "diff" else "review"
            )

    # 最后一道硬闸：合并不看模型说了什么，只看名称有无包含关系或共同别名。
    # 实测 12B 会把「郁书岑（郁诚之女）」和「郁诚」判成同一人，把「席乐川」也判进去，
    # 三个节点并成一个，整张图都错。真同一人必然满足这条（绵绵 ⊂ 夏绵绵，杭二 ∈ 杭景舟的别名）。
    for item in candidates:
        if item.get("effective_action") != "merge":
            continue
        na, nb = node_map.get(item["node_a"], {}), node_map.get(item["node_b"], {})
        fa = {item["node_a"], *(na.get("aliases") or [])}
        fb = {item["node_b"], *(nb.get("aliases") or [])}
        linked = bool(fa & fb)
        if not linked:
            for x in fa:
                for y in fb:
                    short, long_ = (x, y) if len(x) <= len(y) else (y, x)
                    if len(short) >= 2 and short in long_:
                        linked = True
                        break
                if linked:
                    break
        if not linked:
            item["effective_action"] = "review"
            item["confidence"] = min(float(item.get("confidence") or 0), 0.5)
            item["reason"] = "名称无包含关系且无共同别名，改人工复核"

    return candidates


def _resolve_effective_action(pair_item: dict[str, Any]) -> str:
    override = pair_item.get("manual_override")
    if override == "veto":
        return "reject"
    if override == "force_merge":
        return "merge"
    return pair_item.get("effective_action", "reject")


def _build_safe_clusters(
    nodes: list[dict[str, Any]],
    pairs: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """
    带冲突阻断的并查集聚类：
    若 A-B 与 B-C 拟合并，但 A-C 已被人工 veto 或被硬否决门拦截，则拒绝打通产生冲突的那条低置信度边，
    确保人工否决某对后重放时绝不会发生传递粘连。
    """
    node_ids = [n["id"] for n in nodes]
    parent = {nid: nid for nid in node_ids}
    members = {nid: {nid} for nid in node_ids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    forbidden_pairs: set[tuple[str, str]] = set()
    merge_edges: list[dict[str, Any]] = []

    for item in pairs:
        act = _resolve_effective_action(item)
        if act == "reject" or item.get("manual_override") == "veto" or str(item.get("rule_gate", "")).startswith("HN"):
            forbidden_pairs.add(make_pair_key(item["node_a"], item["node_b"]))
        elif act == "merge":
            merge_edges.append(item)

    # 人工强制合并优先，其次按置信度从高到低合并
    merge_edges.sort(
        key=lambda x: (1 if x.get("manual_override") == "force_merge" else 0, float(x.get("confidence", 0.0))),
        reverse=True,
    )

    for edge in merge_edges:
        ra, rb = find(edge["node_a"]), find(edge["node_b"])
        if ra == rb:
            continue
        # 检查两个连通块合并后是否会违反任意 forbidden_pairs
        conflict = any(
            make_pair_key(x, y) in forbidden_pairs
            for x in members[ra]
            for y in members[rb]
        )
        if conflict:
            continue
        parent[rb] = ra
        members[ra].update(members[rb])
        members[rb].clear()

    node_by_id = {n["id"]: n for n in nodes}
    clusters: list[list[dict[str, Any]]] = []
    for root_id, comp_ids in members.items():
        if comp_ids:
            clusters.append([node_by_id[nid] for nid in sorted(comp_ids)])
    return clusters


def _is_placeholder_bio(bio: str) -> bool:
    s = bio.strip()
    return not s or s in {"…", "...", "无", "暂无", "-"}


def _flip_phase_copy(phase: dict[str, Any]) -> dict[str, Any]:
    """当被合并边的 (source, target) 与主边端点方向相反时，精确反转 flipped 与所有非对称 tag.dir。"""
    p = copy.deepcopy(phase)
    if p.get("kind", "none") == "none":
        return p

    if "tags" in p and isinstance(p["tags"], list):
        for tag in p["tags"]:
            tag["dir"] = invert_tag_dir(tag.get("dir", "sym"))
        label, kind, flipped = derive_legacy_phase_fields(p["tags"])
        p["label"], p["kind"], p["flipped"] = label, kind, flipped
    else:
        eff_tags = extract_effective_tags_from_phase(p)
        has_asym = any(t.get("dir", "sym") != "sym" for t in eff_tags)
        p["flipped"] = (not p.get("flipped", False)) if has_asym else False
    return p


def apply_alias_merges(graph_data: dict[str, Any], merge_ledger: dict[str, Any]) -> dict[str, Any]:
    """
    依据 `别名合并.json`（merge_ledger）对图谱执行确定性合并：
    - 完整维护 aliases、merged_from、weight、tier、start/dead_at（区分小名停用断档与真实死亡）、stage_bio
    - 重写全部无向边端点、消除自环、补偿反向端点 flipped/dir、保留原句 evidence 不拼接
    """
    out = copy.deepcopy(graph_data)
    nodes = out.get("nodes", [])
    links = out.get("links", [])
    num_stages = len(out.get("stage_names", []))
    protagonist = out.get("protagonist_name", "")
    pairs = merge_ledger.get("pairs", [])

    # 记录人工显式指定过的 keep_id 偏好
    preferred_keeps: set[str] = {
        p["keep_id"]
        for p in pairs
        if _resolve_effective_action(p) == "merge" and p.get("keep_id")
    }

    clusters = _build_safe_clusters(nodes, pairs)

    # 预先统计每个原始节点在 links 中活跃的最晚幕次（用于判定小名提前断档 vs 真实死亡）
    node_last_active_stage: dict[str, int] = defaultdict(lambda: -1)
    for n in nodes:
        for st, bio in enumerate(n.get("stage_bio", [])):
            if not _is_placeholder_bio(str(bio)):
                node_last_active_stage[n["id"]] = max(node_last_active_stage[n["id"]], st)
    for lk in links:
        for st, ph in enumerate(lk.get("phases", [])):
            if ph.get("kind", "none") != "none":
                node_last_active_stage[lk["source"]] = max(node_last_active_stage[lk["source"]], st)
                node_last_active_stage[lk["target"]] = max(node_last_active_stage[lk["target"]], st)

    global_max_weight = max((int(n.get("weight", 1)) for n in nodes), default=10)
    weight_cap = 10 if global_max_weight <= 10 else max(global_max_weight, 100)

    id_remap: dict[str, str] = {}
    new_nodes: list[dict[str, Any]] = []

    for comp in clusters:
        if len(comp) == 1:
            new_nodes.append(comp[0])
            continue

        # 选举保留主节点
        comp_sorted = sorted(
            comp,
            key=lambda n: (
                1 if n["id"] == protagonist else 0,
                1 if is_formal_fullname(n["id"]) else 0,
                1 if n["id"] in preferred_keeps else 0,
                int(n.get("weight", 0)),
                -int(n.get("tier", 9)),
                len(n["id"]),
            ),
            reverse=True,
        )
        keep = copy.deepcopy(comp_sorted[0])
        drops = comp_sorted[1:]
        for d in drops:
            id_remap[d["id"]] = keep["id"]

        # 1. aliases 与 merged_from
        merged_aliases: list[str] = []
        for cand_a in (
            *keep.get("aliases", []),
            *[item for d in drops for item in (d["id"], d.get("short_name", ""), *d.get("aliases", []))],
        ):
            clean_a = str(cand_a).strip()
            if clean_a and clean_a != keep["id"] and clean_a not in merged_aliases:
                merged_aliases.append(clean_a)
        keep["aliases"] = merged_aliases
        prev_merged = keep.get("merged_from", [])
        keep["merged_from"] = sorted({*prev_merged, *(d["id"] for d in drops)})

        # 2. short_name：若原 short_name 等于全名且被合并节点有 2 字简称，采用更亲切的 2 字简称或维持原值
        if not keep.get("short_name"):
            keep["short_name"] = keep["id"]

        # 3. tier、weight、faction、role
        keep["tier"] = min(int(n.get("tier", 3)) for n in comp_sorted)
        weights = sorted((int(n.get("weight", 1)) for n in comp_sorted), reverse=True)
        if weight_cap == 10:
            keep["weight"] = min(10, weights[0] + (1 if len(weights) > 1 and weights[1] >= 4 else 0))
        else:
            keep["weight"] = min(weight_cap, sum(weights))

        valid_factions = [n.get("faction", "") for n in comp_sorted if n.get("faction", "") not in {"", "无", "未知"}]
        if valid_factions:
            keep["faction"] = valid_factions[0]

        valid_roles = [str(n.get("role", "")).strip() for n in comp_sorted if str(n.get("role", "")).strip()]
        if valid_roles and not keep.get("role"):
            keep["role"] = max(valid_roles, key=len)

        # 4. start 与 dead_at（核心：区分小名半途停用与真实角色阵亡）
        keep["start"] = min(int(n.get("start", 0)) for n in comp_sorted)
        comp_last_active = max(node_last_active_stage[n["id"]] for n in comp_sorted)
        explicit_deaths = [int(n.get("dead_at", num_stages)) for n in comp_sorted if int(n.get("dead_at", num_stages)) < num_stages]
        valid_real_deaths = [d_st for d_st in explicit_deaths if d_st > comp_last_active]
        if all(int(n.get("dead_at", num_stages)) < num_stages for n in comp_sorted):
            keep["dead_at"] = max(explicit_deaths)
        elif valid_real_deaths:
            keep["dead_at"] = min(valid_real_deaths)
        else:
            keep["dead_at"] = num_stages

        # 5. stage_bio 逐幕归并并把旧名字替换为保留名/简称
        merged_bios: list[str] = []
        for st in range(num_stages):
            stage_parts: list[str] = []
            for n in comp_sorted:
                bios = n.get("stage_bio", [])
                if st < len(bios) and not _is_placeholder_bio(str(bios[st])):
                    txt = str(bios[st]).strip()
                    if txt not in stage_parts and not any(txt in existing for existing in stage_parts):
                        stage_parts.append(txt)
            if stage_parts:
                merged_bios.append("；".join(stage_parts))
            else:
                orig_bios = keep.get("stage_bio", [])
                merged_bios.append(orig_bios[st] if st < len(orig_bios) else "")
        keep["stage_bio"] = merged_bios
        new_nodes.append(keep)

    # 保持原节点相对顺序
    orig_order = {n["id"]: idx for idx, n in enumerate(nodes)}
    new_nodes.sort(key=lambda n: orig_order.get(n["id"], 999999))
    out["nodes"] = new_nodes
    node_lookup = {n["id"]: n for n in new_nodes}

    # 重写无向边并合并重复边
    merged_links_map: dict[tuple[str, str], dict[str, Any]] = {}
    link_order: list[tuple[str, str]] = []

    for lk in links:
        s = id_remap.get(lk["source"], lk["source"])
        t = id_remap.get(lk["target"], lk["target"])
        if s == t:
            # 自环直接丢弃
            continue

        existing_key = (
            (s, t)
            if (s, t) in merged_links_map
            else ((t, s) if (t, s) in merged_links_map else None)
        )
        if existing_key is None:
            canon_key = (s, t)
            merged_links_map[canon_key] = copy.deepcopy(lk)
            merged_links_map[canon_key]["source"] = s
            merged_links_map[canon_key]["target"] = t
            link_order.append(canon_key)
            continue

        dst_link = merged_links_map[existing_key]
        is_reversed = existing_key != (s, t)

        for st in range(min(num_stages, len(lk.get("phases", [])))):
            inc_p = _flip_phase_copy(lk["phases"][st]) if is_reversed else copy.deepcopy(lk["phases"][st])
            dst_p = dst_link["phases"][st]

            if inc_p.get("kind", "none") == "none":
                continue
            if dst_p.get("kind", "none") == "none":
                dst_link["phases"][st] = inc_p
                continue

            # 同一幕两条旧边都有有效关系：合并为 v3 多标签，并检测是否存在同幕爱恨冲突
            tags_dst = extract_effective_tags_from_phase(dst_p)
            tags_inc = extract_effective_tags_from_phase(inc_p)
            combined_raw = [*tags_dst, *tags_inc]

            kinds_present = {dst_p.get("kind"), inc_p.get("kind")}
            has_love_rival_clash = "love" in kinds_present and "rival" in kinds_present

            merged_tags = normalize_phase_tags(
                combined_raw,
                node_lookup.get(existing_key[0]),
                node_lookup.get(existing_key[1]),
            )
            label, kind, flipped = derive_legacy_phase_fields(merged_tags)

            # evidence 铁律：绝不拼接造句，优先取与派生主 kind 一致的非空原句，否则取较长非空原句
            ev_dst = str(dst_p.get("evidence", ""))
            ev_inc = str(inc_p.get("evidence", ""))
            if ev_dst and dst_p.get("kind") == kind:
                chosen_ev = ev_dst
            elif ev_inc and inc_p.get("kind") == kind:
                chosen_ev = ev_inc
            else:
                chosen_ev = ev_dst if len(ev_dst) >= len(ev_inc) else ev_inc

            new_phase: dict[str, Any] = {
                "label": label,
                "kind": kind,
                "flipped": flipped,
                "evidence": chosen_ev,
                "tags": merged_tags,
            }
            if has_love_rival_clash or dst_p.get("disputed") or inc_p.get("disputed"):
                new_phase["disputed"] = True
            dst_link["phases"][st] = new_phase

    out["links"] = [merged_links_map[k] for k in link_order]
    return out


def run_alias_normalization_pipeline(
    graph_data: dict[str, Any],
    novel_path: Path | None = None,
    raw_text: str | None = None,
    output_dir: Path | None = None,
    llm_call: LlmJsonCaller | None = None,
    batch_size: int = 10,
    max_calls: int = 3,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """一站式执行候选生成 -> 硬排歧 -> 批量裁决 -> 保存快照与别名合并表 -> 应用合并。"""
    idx = build_text_span_index(graph_data.get("nodes", []), novel_path=novel_path, raw_text=raw_text)
    protagonist = graph_data.get("protagonist_name", "")
    candidates = generate_alias_candidates(
        graph_data.get("nodes", []),
        graph_data.get("links", []),
        idx,
        protagonist_name=protagonist,
    )
    adjudicated = filter_and_adjudicate(
        candidates,
        graph_data.get("nodes", []),
        idx,
        llm_call=llm_call,
        protagonist_name=protagonist,
        batch_size=batch_size,
        max_calls=max_calls,
    )

    ledger: dict[str, Any] = {
        "book_title": graph_data.get("book_title", ""),
        "source_snapshot": "graph.pre_merge.json",
        "pairs": adjudicated,
    }

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "graph.pre_merge.json").write_text(
            json.dumps(graph_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (output_dir / "别名合并.json").write_text(
            json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    merged_graph = apply_alias_merges(graph_data, ledger)
    if output_dir is not None:
        (output_dir / "graph.json").write_text(
            json.dumps(merged_graph, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    return merged_graph, ledger


def replay_alias_merges(pre_merge_path: Path, ledger_path: Path, output_path: Path) -> dict[str, Any]:
    """人工在 `别名合并.json` 修改 `manual_override` ("veto" 或 "force_merge") 后，零模型调用毫秒级重放。"""
    raw_graph = json.loads(pre_merge_path.read_text(encoding="utf-8"))
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    merged = apply_alias_merges(raw_graph, ledger)
    output_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged


def main() -> None:
    parser = argparse.ArgumentParser(description="长篇小说人物图谱别名归一化与离线重放工具")
    parser.add_argument("--graph", type=Path, help="输入图谱 JSON 路径（重放模式下为 graph.pre_merge.json）")
    parser.add_argument("--novel", type=Path, help="小说原文 TXT 路径")
    parser.add_argument("--out-dir", type=Path, default=Path("输出/默认书目"), help="输出目录")
    parser.add_argument("--llama-url", type=str, default="", help="本地 llama-server 地址（如 http://127.0.0.1:8080/v1；留空则仅用确定性高置信规则）")
    parser.add_argument("--replay", action="store_true", help="离线重放模式：不调模型，按 别名合并.json 重新生成图谱")
    args = parser.parse_args()

    if args.replay:
        pre_p = args.graph or (args.out_dir / "graph.pre_merge.json")
        led_p = args.out_dir / "别名合并.json"
        out_p = args.out_dir / "graph.json"
        replay_alias_merges(pre_p, led_p, out_p)
        print(f"[重放完成] 已根据 {led_p} 重新生成 {out_p}（0 次模型调用）。")
        return

    if not args.graph:
        parser.error("首次运行请通过 --graph 指定输入图谱 JSON 路径。")

    graph_data = json.loads(args.graph.read_text(encoding="utf-8"))
    caller = make_llama_server_caller(args.llama_url) if args.llama_url else None
    merged, ledger = run_alias_normalization_pipeline(
        graph_data=graph_data,
        novel_path=args.novel,
        output_dir=args.out_dir,
        llm_call=caller,
    )
    merged_cnt = sum(1 for p in ledger["pairs"] if _resolve_effective_action(p) == "merge")
    print(f"[归一化完成] 采纳合并对 {merged_cnt} 组，剩余节点 {len(merged['nodes'])} 个，结果已写入 {args.out_dir}")


if __name__ == "__main__":
    main()
