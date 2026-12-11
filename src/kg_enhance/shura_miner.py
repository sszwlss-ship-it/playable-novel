#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
零模型调用的多角修罗场诱导子图挖掘与跨维背德张力标注器（纯 Python 3.11 标准库）。
核心覆盖场景：
1. 单边背德/身份冲突张力（`tension="taboo"` 或 `"love_hate"`）：
   - 同一对人在同一幕兼具 `social in {师生, 师徒, 主仆}`（或 `kin`）与 `bond in {夫妻, 恋人, 暧昧, 单恋}`。
   - 同一对人在同一幕兼具 `宿敌/仇敌/反目` 与 `恋人/暧昧`（相爱相杀）。
2. 多角修罗场诱导子图（`shura_fields[]`）：
   - 对每一幕任意中心角色 `hub`（如男主），提取其婚恋邻接集 `L_st(hub)`（人数 >= 2）；
   - 在 `L_st(hub)` 内部抽取由持久血缘（如 `姐妹/表亲/母女`）、阶层师承（如 `老师姐 -> 女主 -> 学生妹` 隔代师生链）、
     同门学籍（`同门/同学`）或情敌宿敌构成的交叉诱导子图；
   - 按连通分量生成高可读的修罗场卡片（`kin_sisters`, `hierarchy_chain`, `hierarchy_pair`, `faction_rivals` 等），
     并将 `shura_ids` 回填至参与该修罗场的所有相关边，方便前端一键高亮整个修罗场子网。
"""

from __future__ import annotations

from collections import defaultdict, deque
from itertools import combinations
from typing import Any

from .extract_relations import LOVE_BOND_SET, extract_effective_tags_from_phase, invert_tag_dir
from .text_index import TextSpanIndex, make_pair_key

TABOO_SOCIAL_LABELS: frozenset[str] = frozenset({"师生", "师徒", "主仆"})
HIERARCHY_SOCIAL_LABELS: frozenset[str] = frozenset({"师生", "师徒", "主仆", "上下级"})
HOSTILE_LABELS: frozenset[str] = frozenset({"宿敌", "仇敌", "反目"})


def _orient_dir(u: str, v: str, link_src: str, tag_dir: str) -> str:
    if tag_dir == "sym" or u == link_src:
        return tag_dir
    return invert_tag_dir(tag_dir)


def annotate_tensions_and_mine_shura(
    graph_data: dict[str, Any],
    idx: TextSpanIndex | None = None,
    cooccur_jealousy_threshold: int = 5,
) -> list[dict[str, Any]]:
    """
    原地为 `graph_data` 标注每幕边的 `tension` 与 `shura_ids`，并在根对象写入 `shura_fields`。
    返回生成的 `shura_fields` 列表（耗时 < 15ms，0 次模型调用）。
    """
    nodes = graph_data.get("nodes", [])
    links = graph_data.get("links", [])
    num_stages = len(graph_data.get("stage_names", []))
    node_map = {n["id"]: n for n in nodes}

    # 先清理旧的自动修罗场标注以保证幂等可重入
    for lk in links:
        for ph in lk.get("phases", []):
            ph.pop("shura_ids", None)
            ph.pop("tension", None)

    # 1. 建立 (u, v) -> link 索引，并收集先天持久血缘关系（只要两人在某幕均在世，先天血缘天然持续存在）
    pair_to_link: dict[tuple[str, str], dict[str, Any]] = {}
    persistent_kin_by_pair: dict[tuple[str, str], tuple[int, dict[str, str]]] = {}

    for lk in links:
        s, t = lk.get("source", ""), lk.get("target", "")
        if not s or not t or s == t:
            continue
        pkey = make_pair_key(s, t)
        pair_to_link[pkey] = lk

        for st, ph in enumerate(lk.get("phases", [])):
            if ph.get("kind", "none") == "none":
                continue
            tags = extract_effective_tags_from_phase(ph)
            kin_tags = [tg for tg in tags if tg["dim"] == "kin"]
            social_tags = [tg for tg in tags if tg["dim"] == "social"]
            bond_tags = [tg for tg in tags if tg["dim"] == "bond"]

            has_love = any(tg["label"] in LOVE_BOND_SET for tg in bond_tags) or ph.get("kind") == "love"
            has_taboo_role = bool(kin_tags) or any(tg["label"] in TABOO_SOCIAL_LABELS for tg in social_tags)
            has_hostile = any(tg["label"] in HOSTILE_LABELS for tg in [*social_tags, *bond_tags])
            has_jealousy = any(tg["label"] == "情敌" for tg in bond_tags)

            # 单边双人跨维张力判定
            if has_love and has_taboo_role:
                ph["tension"] = "taboo"
            elif has_love and has_hostile:
                ph["tension"] = "love_hate"
            elif has_jealousy:
                ph["tension"] = "shura"

            if kin_tags and pkey not in persistent_kin_by_pair:
                # 记录血缘首次出现幕次及相对于 (lk.source -> lk.target) 的方向
                persistent_kin_by_pair[pkey] = (st, kin_tags[0])

    def _is_alive(nid: str, stage: int) -> bool:
        n = node_map.get(nid)
        if not n:
            return True
        return int(n.get("start", 0)) <= stage < int(n.get("dead_at", num_stages))

    # 2. 逐幕扫描多角婚恋中心与情敌间交叉诱导子图
    shura_fields: list[dict[str, Any]] = []
    protagonist = graph_data.get("protagonist_name", "")

    for st in range(num_stages):
        love_adj: dict[str, set[str]] = defaultdict(set)
        for lk in links:
            s, t = lk.get("source", ""), lk.get("target", "")
            phases = lk.get("phases", [])
            if st >= len(phases):
                continue
            ph = phases[st]
            if ph.get("kind", "none") == "none":
                continue
            tags = extract_effective_tags_from_phase(ph)
            is_love = ph.get("kind") == "love" or any(
                tg["dim"] == "bond" and tg["label"] in LOVE_BOND_SET for tg in tags
            )
            if is_love and _is_alive(s, st) and _is_alive(t, st):
                love_adj[s].add(t)
                love_adj[t].add(s)

        # 按中心人物排序（主角优先，其次按后宫/情敌度数降序）
        candidate_hubs = sorted(
            (hid for hid, partners in love_adj.items() if len(partners) >= 2),
            key=lambda hid: (1 if hid == protagonist else 0, len(love_adj[hid]), hid),
            reverse=True,
        )

        seen_cliques_this_stage: set[tuple[str, tuple[str, ...]]] = set()
        used_love_pairs: set[tuple[str, str]] = set()   # 已归入某张修罗场卡的婚恋边，防同一对人被两张卡重复收录
        stage_seq = 1

        for hub_id in candidate_hubs:
            partners = sorted(love_adj[hub_id])
            cross_adj: dict[str, set[str]] = defaultdict(set)
            cross_ties_by_pair: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)

            for u, v in combinations(partners, 2):
                pkey = make_pair_key(u, v)
                lk = pair_to_link.get(pkey)
                active_tags: list[dict[str, str]] = []

                if lk is not None and st < len(lk.get("phases", [])):
                    ph_uv = lk["phases"][st]
                    if ph_uv.get("kind", "none") != "none":
                        for tg in extract_effective_tags_from_phase(ph_uv):
                            active_tags.append(
                                {
                                    "u": u,
                                    "v": v,
                                    "dim": tg["dim"],
                                    "label": tg["label"],
                                    "dir": _orient_dir(u, v, lk["source"], tg.get("dir", "sym")),
                                }
                            )

                # 补入先天持久血缘（例如第 0 幕交代了老师姐与学生妹是亲姐妹，第 1 幕两人同恋男主时姐妹血缘依然成立）
                if pkey in persistent_kin_by_pair and not any(t["dim"] == "kin" for t in active_tags):
                    first_st, kin_tg = persistent_kin_by_pair[pkey]
                    if first_st <= st and lk is not None:
                        active_tags.insert(
                            0,
                            {
                                "u": u,
                                "v": v,
                                "dim": "kin",
                                "label": kin_tg["label"],
                                "dir": _orient_dir(u, v, lk["source"], kin_tg.get("dir", "sym")),
                            },
                        )

                # 若无显式边，但两情敌在原文高频同段共现（>=N 次）且阵营对立，补充潜在情敌交锋线索
                if not active_tags and idx is not None and idx.para_cooccur_count(u, v) >= cooccur_jealousy_threshold:
                    fu = node_map.get(u, {}).get("faction", "")
                    fv = node_map.get(v, {}).get("faction", "")
                    if fu and fv and fu != fv:
                        active_tags.append(
                            {"u": u, "v": v, "dim": "bond", "label": "情敌", "dir": "sym"}
                        )

                if active_tags:
                    cross_adj[u].add(v)
                    cross_adj[v].add(u)
                    cross_ties_by_pair[pkey].extend(active_tags)

            # 在情敌交叉图中提取连通块（规模 >= 2 即构成结构化修罗场，天然支持 3 人三角、4 人姐妹+隔代师生链等）
            visited: set[str] = set()
            covered: set[str] = set()
            for start_u in partners:
                if start_u in visited or start_u not in cross_adj:
                    continue
                comp: list[str] = []
                q: deque[str] = deque([start_u])
                visited.add(start_u)
                while q:
                    curr = q.popleft()
                    comp.append(curr)
                    for nxt in sorted(cross_adj[curr]):
                        if nxt not in visited:
                            visited.add(nxt)
                            q.append(nxt)

                if len(comp) < 2:
                    continue

                comp_sorted = tuple(sorted(comp))
                sig = (hub_id, comp_sorted)
                if sig in seen_cliques_this_stage:
                    continue
                seen_cliques_this_stage.add(sig)
                covered.update(comp_sorted)

                comp_ties: list[dict[str, str]] = []
                for cu, cv in combinations(comp_sorted, 2):
                    comp_ties.extend(cross_ties_by_pair.get(make_pair_key(cu, cv), []))

                archetypes, badge, intensity = _classify_shura_motif(comp_sorted, comp_ties, node_map)
                sf_id = f"sf_s{st}_{stage_seq:02d}"
                stage_seq += 1

                shura_fields.append(
                    {
                        "id": sf_id,
                        "stage": st,
                        "hub": hub_id,
                        "rivals": list(comp_sorted),
                        "archetypes": archetypes,
                        "badge": badge,
                        "intensity": intensity,
                        "cross_ties": comp_ties,
                    }
                )

                # 将 shura_id 回写到中心辐射边与情敌内部交叉边上
                involved_pairs = [make_pair_key(hub_id, r) for r in comp_sorted] + [
                    make_pair_key(cu, cv) for cu, cv in combinations(comp_sorted, 2)
                ]
                for ipkey in involved_pairs:
                    used_love_pairs.add(ipkey)
                    ilk = pair_to_link.get(ipkey)
                    if ilk is not None and st < len(ilk.get("phases", [])):
                        iph = ilk["phases"][st]
                        if iph.get("kind", "none") != "none":
                            sids = iph.setdefault("shura_ids", [])
                            if sf_id not in sids:
                                sids.append(sf_id)
                            if "tension" not in iph:
                                iph["tension"] = "shura"

            # 纯多角恋：hub 同时与 >=2 人保持婚恋，但这几个人彼此没有可解释的边。
            # 只收结构化修罗场没收录的人，避免和三角卡重复。
            leftover = [p for p in partners
                        if p not in covered
                        and make_pair_key(hub_id, p) not in used_love_pairs]
            if len(leftover) >= 2:
                sig = (hub_id, tuple(leftover))
                if sig not in seen_cliques_this_stage:
                    seen_cliques_this_stage.add(sig)
                    sf_id = f"sf_s{st}_{stage_seq:02d}"
                    stage_seq += 1
                    shura_fields.append({
                        "id": sf_id, "stage": st, "hub": hub_id,
                        "rivals": leftover,
                        "archetypes": ["love_polyamory"],
                        "badge": "多角恋",
                        "intensity": 1,
                        "cross_ties": [],
                    })
                    for other in leftover:
                        ok = make_pair_key(hub_id, other)
                        used_love_pairs.add(ok)
                        olk = pair_to_link.get(ok)
                        if olk is None or st >= len(olk.get("phases", [])):
                            continue
                        oph = olk["phases"][st]
                        if oph.get("kind", "none") == "none":
                            continue
                        sids = oph.setdefault("shura_ids", [])
                        if sf_id not in sids:
                            sids.append(sf_id)
                        if "tension" not in oph:
                            oph["tension"] = "shura"

    if shura_fields:
        graph_data["shura_fields"] = shura_fields
    else:
        graph_data.pop("shura_fields", None)

    return shura_fields


def _classify_shura_motif(
    members: tuple[str, ...],
    ties: list[dict[str, str]],
    node_map: dict[str, dict[str, Any]],
) -> tuple[list[str], str, int]:
    """根据内部交叉边拓扑自动归纳修罗场原型标签、<=12字徽章短语与烈度（1..5）。"""
    kin_labels = [t["label"] for t in ties if t["dim"] == "kin"]
    hier_ties = [t for t in ties if t["dim"] == "social" and t["label"] in HIERARCHY_SOCIAL_LABELS]
    sect_ties = [t for t in ties if t["dim"] == "social" and t["label"] in {"同门", "同学"}]
    hostile_ties = [
        t
        for t in ties
        if t["label"] in {"宿敌", "仇敌", "反目", "情敌"}
    ]
    factions = {node_map.get(m, {}).get("faction", "") for m in members} - {"", "无", "未知"}

    archetypes: list[str] = []
    badge_parts: list[str] = []

    if kin_labels:
        archetypes.append("kin_sisters" if "姐妹" in kin_labels or "表亲" in kin_labels else "kin_blood")
        badge_parts.append("姐妹" if "姐妹" in kin_labels else kin_labels[0])

    if len(hier_ties) >= 2:
        archetypes.append("hierarchy_chain")
        badge_parts.append("隔代师生" if any(t["label"] in {"师生", "师徒"} for t in hier_ties) else "多重阶层")
    elif len(hier_ties) == 1:
        archetypes.append("hierarchy_pair")
        badge_parts.append(hier_ties[0]["label"])

    if sect_ties and not hier_ties:
        archetypes.append("sect_peers")
        badge_parts.append(sect_ties[0]["label"])

    if hostile_ties or len(factions) >= 2:
        if any(t["label"] in {"宿敌", "仇敌", "反目"} for t in hostile_ties):
            archetypes.append("faction_rivals")
            badge_parts.append("正邪宿敌")
        elif not badge_parts:
            archetypes.append("love_rivals")
            badge_parts.append("争锋情敌")

    if not archetypes:
        archetypes.append("friend_triangle")
        badge_parts.append("闺蜜")

    prefix = "·".join(badge_parts[:2])
    badge = f"{prefix}修罗场"[:12]

    # 烈度评分（1~5）：基础 2 分 + 亲缘叠加 +1 + 师生/辈分链叠加 +1~2 + 敌对冲突 +1
    score = 2
    if kin_labels:
        score += 1
    if len(hier_ties) >= 2:
        score += 2
    elif len(hier_ties) == 1:
        score += 1
    if any(t["label"] in {"宿敌", "仇敌", "反目", "情敌"} for t in hostile_ties):
        score += 1
    intensity = min(5, score)

    return (archetypes, badge, intensity)
