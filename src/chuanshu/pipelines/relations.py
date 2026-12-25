"""02_处理管线.md §八 & 04 §五：纯 SQL 原子预聚合关系图、规范无向边(AC-26)、四维爽点/伦理明暗双轨增强与跨边背德/截胡修罗场挖掘."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
import hashlib
from itertools import combinations
import json
from typing import Any

from ..ids import canonical_pair, new_id
from ..storage.db import Db
from ..storage.oplog import write_with_snapshot
from .entity_quality import is_non_person_name, is_valid_alias, resolve_canonical_name

LOVE_KINDS = frozenset({"romance", "love"})
HOSTILE_KINDS = frozenset({"rival", "rivalry", "enemy"})
KIN_KINDS = frozenset({"kinship", "clan"})
HIERARCHY_KINDS = frozenset({"mentor", "master_disciple", "hierarchy"})

DEFAULT_TIER_NAMES = ["主角核心", "核心圈层", "外围关联"]

TABOO_KIN_KEYWORDS = (
    "小姨", "姨甥", "女友小姨", "女友母亲", "女友长辈", "妻子小姨", "岳母", "丈母娘",
    "大姨子", "小姨子", "嫂", "弟妹", "婶", "姑", "母女", "母子", "父女", "姐妹", "叔嫂", "师娘", "小妈",
)
MENTOR_ROLE_KEYWORDS = ("师生", "师徒", "老师", "班主任", "导师", "教授", "师尊", "师父", "师娘", "师叔", "教习")
ROMANCE_BOND_KEYWORDS = ("恋人", "情人", "地下情人", "地下恋", "暧昧", "爱慕", "暗恋", "倒贴", "偷情", "宠妃", "双修")
SECRET_BOND_KEYWORDS = ("地下", "偷", "暗恋", "暧昧", "隐情", "私会", "私通", "假太监", "日记", "心声", "截胡")
RAID_THRILL_KEYWORDS = ("截胡", "撬", "抢亲", "夺爱", "苦主", "绿", "绝后", "逃婚")
CREMATORIUM_KEYWORDS = ("退婚", "火葬场", "悔", "前任", "前未婚", "追夫", "休书", "休妻", "前倨后恭")

THRILL_CATEGORY_MAP = {
    "师生禁忌": "taboo",
    "长辈背德": "taboo",
    "背着正宫": "taboo",
    "姐妹同收": "taboo",
    "母女修罗": "taboo",
    "叔嫂错位": "taboo",
    "身份掉马": "reversal",
    "截胡夺爱": "raid",
    "截胡机缘": "raid",
    "撬走墙角": "raid",
    "苦主破防": "raid",
    "斩断原著线": "raid",
    "退婚打脸": "reversal",
    "追夫火葬场": "reversal",
    "前倨后恭": "reversal",
    "软饭硬吃": "reversal",
    "道德反杀": "crush",
    "辈分压制": "crush",
    "信息差戏耍": "crush",
    "脑补迪化": "crush",
    "薅光羊毛": "crush",
    "宿敌处刑": "crush",
    "众禽处刑": "crush",
}


def _flip_tag_direction(tags: list[Any] | None, swapped: bool) -> list[Any]:
    if not tags:
        return []
    if not swapped:
        return [dict(t) if isinstance(t, dict) else t for t in tags]
    flipped: list[Any] = []
    for t in tags:
        if isinstance(t, dict):
            item = dict(t)
            d = item.get("dir")
            if d == "s2t":
                item["dir"] = "t2s"
            elif d == "t2s":
                item["dir"] = "s2t"
            flipped.append(item)
        else:
            flipped.append(t)
    return flipped


def _resolve_stored_dominant(raw_dom: str, stored_dir: str, swapped: bool) -> str:
    d = (raw_dom or "").strip().lower()
    if d in ("u", "from", "forward", "s2t"):
        return "to" if swapped else "from"
    if d in ("v", "to", "reverse", "t2s"):
        return "from" if swapped else "to"
    if d in ("eq", "balanced", "mutual", "sym"):
        return "balanced"
    if stored_dir == "forward":
        return "from"
    if stored_dir == "reverse":
        return "to"
    return "balanced"


def _add_tag_unique(tags: list[dict[str, Any]], dim: str, label: str, dir_val: str = "sym", vis: str = "") -> None:
    clean = (label or "").strip()[:12]
    if not clean:
        return
    if any(isinstance(t, dict) and t.get("label") == clean for t in tags):
        return
    item: dict[str, str] = {"dim": dim, "label": clean, "dir": dir_val}
    if vis in ("pub", "sec"):
        item["vis"] = vis
    tags.append(item)


def upsert_canonical_relation_phase(
    conn: Any,
    work_id: str,
    entity_a: str,
    entity_b: str,
    act_no: int,
    relation_kind: str,
    short_label: str,
    semantic_direction: str = "mutual",
    tension_score: float = 0.5,
    quote_ids: list[str] | None = None,
    first_chunk_idx: int = 0,
    tags: list[Any] | None = None,
    public_label: str = "",
    secret_label: str = "",
    dominant: str = "",
    tension_type: str = "",
) -> str:
    """AC-26：强制 from_entity_id < to_entity_id 字典序唯一无向边；同幕多重关系按 (relation_id, act_no, relation_kind) 并存."""
    from_id, to_id, swapped = canonical_pair(entity_a, entity_b)
    if semantic_direction == "mutual":
        stored_dir = "mutual"
    elif semantic_direction == "forward":
        stored_dir = "reverse" if swapped else "forward"
    elif semantic_direction == "reverse":
        stored_dir = "forward" if swapped else "reverse"
    else:
        stored_dir = "mutual"

    stored_dom = _resolve_stored_dominant(dominant, stored_dir, swapped)
    aligned_tags = _flip_tag_direction(list(tags or []), swapped)

    existing = conn.execute(
        "SELECT relation_id, first_chunk_idx FROM relations WHERE work_id = ? AND from_entity_id = ? AND to_entity_id = ?",
        (work_id, from_id, to_id),
    ).fetchone()
    if existing:
        rel_id = existing["relation_id"]
        if first_chunk_idx < int(existing["first_chunk_idx"]):
            conn.execute("UPDATE relations SET first_chunk_idx = ? WHERE relation_id = ?", (first_chunk_idx, rel_id))
    else:
        rel_id = new_id("rel")
        conn.execute(
            """INSERT INTO relations(relation_id, work_id, from_entity_id, to_entity_id, first_chunk_idx)
               VALUES (?, ?, ?, ?, ?)""",
            (rel_id, work_id, from_id, to_id, first_chunk_idx),
        )

    clean_label = (short_label or public_label or secret_label or relation_kind)[:12]
    q_json = json.dumps(list(quote_ids or []), ensure_ascii=False)
    t_json = json.dumps(aligned_tags, ensure_ascii=False)
    meta_obj: dict[str, Any] = {}
    if public_label:
        meta_obj["public_label"] = public_label[:12]
    if secret_label:
        meta_obj["secret_label"] = secret_label[:12]
    if stored_dom:
        meta_obj["dominant"] = stored_dom
    if tension_type:
        meta_obj["tension"] = tension_type
    m_json = json.dumps(meta_obj, ensure_ascii=False)
    has_meta_col = "meta_json" in {row[1] for row in conn.execute("PRAGMA table_info(relation_phases)")}

    ex_phase = conn.execute(
        "SELECT phase_id FROM relation_phases WHERE relation_id = ? AND act_no = ? AND relation_kind = ?",
        (rel_id, int(act_no), relation_kind),
    ).fetchone()
    if ex_phase:
        if has_meta_col:
            conn.execute(
                """UPDATE relation_phases
                   SET short_label = ?, direction = ?, tension_score = ?, quote_ids_json = ?, tags_json = ?, meta_json = ?
                   WHERE phase_id = ?""",
                (clean_label, stored_dir, float(tension_score), q_json, t_json, m_json, ex_phase["phase_id"]),
            )
        else:
            conn.execute(
                """UPDATE relation_phases
                   SET short_label = ?, direction = ?, tension_score = ?, quote_ids_json = ?, tags_json = ?
                   WHERE phase_id = ?""",
                (clean_label, stored_dir, float(tension_score), q_json, t_json, ex_phase["phase_id"]),
            )
    else:
        if has_meta_col:
            conn.execute(
                """INSERT INTO relation_phases
                   (phase_id, relation_id, act_no, short_label, relation_kind, direction, tags_json, tension_score, quote_ids_json, meta_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (new_id("ph"), rel_id, int(act_no), clean_label, relation_kind, stored_dir, t_json, float(tension_score), q_json, m_json),
            )
        else:
            conn.execute(
                """INSERT INTO relation_phases
                   (phase_id, relation_id, act_no, short_label, relation_kind, direction, tags_json, tension_score, quote_ids_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (new_id("ph"), rel_id, int(act_no), clean_label, relation_kind, stored_dir, t_json, float(tension_score), q_json),
            )
    return rel_id


def _enrich_single_edge_phases(edges: list[dict[str, Any]]) -> None:
    """CPU 零模型增强：自动补齐单边明暗双轨、反转标记 prev_label 与伦理/火葬场张力."""
    for edge in edges:
        phases = edge.get("phases") or []
        had_early_hostile = False
        had_early_reject_kw = False
        prev_explicit: dict[str, Any] | None = None

        for ph in phases:
            tags = [t for t in (ph.get("tags") or []) if isinstance(t, dict)]
            ph["tags"] = tags
            short_lbl = str(ph.get("short_label") or "").strip()
            pub_lbl = str(ph.get("public_label") or "").strip()
            sec_lbl = str(ph.get("secret_label") or "").strip()
            kind = str(ph.get("kind") or "alliance")

            all_text = " ".join(
                [short_lbl, pub_lbl, sec_lbl] + [str(t.get("label") or "") for t in tags]
            )
            pub_tags = [t for t in tags if t.get("vis") != "sec" and t.get("dim") in ("kin", "social")]
            sec_tags = [t for t in tags if t.get("vis") == "sec" or t.get("label") in ("地下情人", "暗恋", "暧昧拉扯")]

            has_taboo_kin = any(kw in all_text for kw in TABOO_KIN_KEYWORDS) or (
                any(t.get("dim") == "kin" and t.get("label") not in ("夫妻", "未婚夫妻", "前未婚夫妻", "前任夫妻") for t in tags)
                and (kind in LOVE_KINDS or any(kw in all_text for kw in ROMANCE_BOND_KEYWORDS))
            )
            has_mentor = kind in HIERARCHY_KINDS or any(kw in all_text for kw in MENTOR_ROLE_KEYWORDS)
            has_romance = kind in LOVE_KINDS or any(kw in all_text for kw in ROMANCE_BOND_KEYWORDS)
            has_hostile = kind in HOSTILE_KINDS or any(t.get("label") in ("仇敌", "宿敌", "情敌", "竞争") for t in tags)

            if has_mentor and has_romance:
                ph["tension"] = "taboo"
                _add_tag_unique(tags, "thrill", "师生禁忌", "sym", "sec")
            if has_taboo_kin and has_romance:
                ph["tension"] = "taboo"
                _add_tag_unique(tags, "thrill", "长辈背德", "sym", "sec")
            if not ph.get("tension"):
                if any(t.get("dim") == "thrill" and THRILL_CATEGORY_MAP.get(str(t.get("label")), "") == "taboo" for t in tags):
                    ph["tension"] = "taboo"
                elif has_hostile and (has_romance or any(kw in all_text for kw in CREMATORIUM_KEYWORDS)):
                    ph["tension"] = "love_hate"
                elif any(kw in all_text for kw in RAID_THRILL_KEYWORDS):
                    ph["tension"] = "shura"

            # 自动拆分“明严师·暗情人”或标签隐含的明暗双轨
            if not pub_lbl and not sec_lbl:
                if "·" in short_lbl and ("明" in short_lbl or "暗" in short_lbl):
                    parts = [p.strip() for p in short_lbl.split("·", 1)]
                    pub_lbl = parts[0].lstrip("明面:").lstrip("明")[:12]
                    sec_lbl = parts[1].lstrip("暗面:").lstrip("暗")[:12]
                elif ph.get("tension") == "taboo" and pub_tags and (sec_tags or has_romance):
                    pub_lbl = "·".join(str(t.get("label")) for t in pub_tags[:2])[:12]
                    sec_cand = next((str(t.get("label")) for t in sec_tags if t.get("dim") == "bond"), "")
                    sec_lbl = sec_cand[:12]
                elif any(kw in all_text for kw in SECRET_BOND_KEYWORDS) and pub_tags and sec_tags:
                    pub_lbl = str(pub_tags[0].get("label") or "")[:12]
                    sec_lbl = str(sec_tags[0].get("label") or "")[:12]

            ph["public_label"] = pub_lbl or short_lbl
            ph["secret_label"] = sec_lbl
            if not ph.get("dominant"):
                d_val = str(ph.get("direction") or "mutual")
                ph["dominant"] = "from" if d_val == "forward" else ("to" if d_val == "reverse" else "balanced")

            # 跨幕火葬场与前倨后恭翻转识别
            if prev_explicit is not None:
                kind_changed = prev_explicit.get("kind") != kind
                sec_changed = (not ph.get("inherited")) and bool(sec_lbl) and prev_explicit.get("secret_label") != sec_lbl
                high_label_shift = (
                    (not ph.get("inherited"))
                    and prev_explicit.get("short_label") != short_lbl
                    and (float(ph.get("tension_score") or 0) >= 0.78 or bool(ph.get("tension")))
                )
                if kind_changed or sec_changed or high_label_shift:
                    ph["flipped"] = True
                    ph["prev_label"] = str(prev_explicit.get("short_label") or "")
            if (had_early_hostile or had_early_reject_kw) and (has_romance or "悔" in all_text or "火葬场" in all_text):
                ph["tension"] = ph.get("tension") or "love_hate"
                _add_tag_unique(tags, "thrill", "追夫火葬场", "sym")
                _add_tag_unique(tags, "thrill", "前倨后恭", "sym")

            if has_hostile:
                had_early_hostile = True
            if any(k in all_text for k in ("退婚", "嫌弃", "拒", "休", "分手")):
                had_early_reject_kw = True
            if not ph.get("inherited"):
                prev_explicit = ph


def mine_shura_subgraphs(
    nodes: list[dict[str, Any]], edges: list[dict[str, Any]], *, verified_quotes: set[str] | None = None,
) -> list[dict[str, Any]]:
    """多角修罗场与跨边伦理背德/截胡/火葬场子图挖掘（0 模型调用，实时计算并反哺边张力）."""
    _enrich_single_edge_phases(edges)
    node_map = {n["entity_id"]: n for n in nodes}
    pair_to_edge: dict[tuple[str, str], dict[str, Any]] = {}
    acts_seen: set[int] = set()

    for e in edges:
        u, v = sorted((e["from"], e["to"]))
        pair_to_edge[(u, v)] = e
        for ph in e.get("phases", []):
            acts_seen.add(int(ph["act_no"]))

    if not acts_seen:
        acts_seen = {1}

    def _phases_at(e: dict[str, Any], act_no: int) -> list[dict[str, Any]]:
        return [p for p in e.get("phases", []) if int(p["act_no"]) == act_no]

    def _phase_has_love(phs: list[dict[str, Any]]) -> bool:
        for p in phs:
            if p.get("kind") in LOVE_KINDS:
                return True
            txt = " ".join([str(p.get("short_label", "")), str(p.get("secret_label", ""))] + [str(t.get("label", "")) for t in p.get("tags", []) if isinstance(t, dict)])
            if any(kw in txt for kw in ROMANCE_BOND_KEYWORDS):
                return True
        return False

    def _phase_has_kin(phs: list[dict[str, Any]]) -> str:
        for p in phs:
            for t in p.get("tags", []):
                if isinstance(t, dict) and t.get("dim") == "kin" and t.get("label") not in ("夫妻", "恋人"):
                    return str(t.get("label"))
            if p.get("kind") in KIN_KINDS:
                return str(p.get("short_label") or "亲缘")
        return ""

    def _phase_has_mentor(phs: list[dict[str, Any]]) -> str:
        for p in phs:
            if p.get("kind") in HIERARCHY_KINDS:
                return str(p.get("short_label") or "师生")
            for t in p.get("tags", []):
                if isinstance(t, dict) and any(kw in str(t.get("label", "")) for kw in MENTOR_ROLE_KEYWORDS):
                    return str(t.get("label"))
        return ""

    shura_map: dict[tuple[str, ...], dict[str, Any]] = {}

    # 1. 专项扫描跨边伦理背德三角（例如：男主 A — 正牌女友 B — 小姨兼老师 C — 地下情人男主 A）
    for act_no in sorted(acts_seen):
        love_neighbors: dict[str, list[tuple[str, dict[str, Any], list[dict[str, Any]]]]] = defaultdict(list)
        for e in edges:
            phs = _phases_at(e, act_no)
            if phs and _phase_has_love(phs):
                love_neighbors[e["from"]].append((e["to"], e, phs))
                love_neighbors[e["to"]].append((e["from"], e, phs))

        for hub, partners in love_neighbors.items():
            if len(partners) < 2:
                continue
            hub_name = node_map.get(hub, {}).get("name", hub)
            for (b_id, edge_hb, phs_hb), (c_id, edge_hc, phs_hc) in combinations(partners, 2):
                edge_bc = pair_to_edge.get(tuple(sorted((b_id, c_id))))
                if not edge_bc:
                    continue
                phs_bc = [phase for phase in _phases_at(edge_bc, act_no) if not phase.get("inherited")]
                phs_hb = [phase for phase in phs_hb if not phase.get("inherited")]
                phs_hc = [phase for phase in phs_hc if not phase.get("inherited")]
                if not phs_bc or not phs_hb or not phs_hc:
                    continue
                def has_secret_evidence(phases: list[dict[str, Any]]) -> bool:
                    return any(
                        phase.get("secret_label") and any(
                            verified_quotes is None or quote_id in verified_quotes
                            for quote_id in phase.get("quote_ids", [])
                        )
                        for phase in phases
                    )

                secret_b = has_secret_evidence(phs_hb)
                secret_c = has_secret_evidence(phs_hc)
                if not (secret_b or secret_c):
                    continue
                kin_bc = _phase_has_kin(phs_bc)
                mentor_bc = _phase_has_mentor(phs_bc)
                mentor_hc = _phase_has_mentor(phs_hc)
                mentor_hb = _phase_has_mentor(phs_hb)
                if not (kin_bc or mentor_bc or mentor_hc or mentor_hb):
                    continue

                b_name = node_map.get(b_id, {}).get("name", b_id)
                c_name = node_map.get(c_id, {}).get("name", c_id)
                # 判断 B 与 C 谁是带长辈/师长属性的一方，把传导出来的背德标签反哺回 hub 与该方的边
                c_score = int(bool(mentor_hc)) + int(bool(kin_bc)) + int(any(bool(p.get("secret_label")) for p in phs_hc))
                b_score = int(bool(mentor_hb)) + int(any(bool(p.get("secret_label")) for p in phs_hb))
                elder_id, elder_name, partner_name, target_phs = (
                    (c_id, c_name, b_name, phs_hc) if secret_c and (not secret_b or c_score >= b_score) else (b_id, b_name, c_name, phs_hb)
                )
                for p_t in target_phs:
                    p_t["tension"] = "taboo"
                    t_list = p_t.setdefault("tags", [])
                    _add_tag_unique(t_list, "thrill", "背着正宫", "sym", "sec")
                    if kin_bc:
                        _add_tag_unique(t_list, "thrill", "长辈背德", "sym", "sec")
                        if not any(t.get("dim") == "kin" for t in t_list if isinstance(t, dict)):
                            _add_tag_unique(t_list, "kin", f"{partner_name}亲长"[:12], "sym", "pub")
                    if mentor_hc or mentor_bc or mentor_hb:
                        _add_tag_unique(t_list, "thrill", "师生禁忌", "sym", "sec")
                    p_t["inferred_tags"] = True

                is_double = bool(kin_bc and (mentor_hc or mentor_bc or mentor_hb))
                motif = "double_taboo_triangle" if is_double else "kin_taboo_triangle"
                prefix = "亲缘×师道双重背德" if is_double else "伦理错位背德"
                members = tuple(sorted((hub, b_id, c_id)))
                ordered_members = [hub, partner_name and (b_id if elder_id == c_id else c_id), elder_id]
                inv_edges = [edge_hb["relation_id"], edge_hc["relation_id"], edge_bc["relation_id"]]
                for ed_obj in (edge_hb, edge_hc, edge_bc):
                    ed_obj["is_shura"] = True
                max_t = max(
                    0.92,
                    *(float(p.get("tension_score", 0.85)) for p in (*phs_hb, *phs_hc, *phs_bc)),
                )
                role_desc = "兼".join(x for x in (kin_bc, mentor_hc or mentor_bc) if x) or "多重禁忌身份"
                sid_hash = hashlib.sha256("|".join(members).encode("utf-8")).hexdigest()[:10]
                shura_map[members] = {
                    "shura_id": f"sh_{sid_hash}",
                    "motif": motif,
                    "act_no": act_no,
                    "label": f"{prefix}修罗场（{hub_name} × {partner_name} × {elder_name}）",
                    "one_line_hook": f"关系线索：{elder_name}的{role_desc}身份与本幕私下关系并存",
                    "inferred": True,
                    "quote_ids": sorted({qid for p in target_phs for qid in p.get("quote_ids", [])}),
                    "score": round(min(0.99, max_t), 2),
                    "members": ordered_members,
                    "edges": inv_edges,
                }

    # 2. 通用高张力团块挖掘（兼容截胡苦主三角、火葬场抢亲三角与原有 5 类 motif）
    for act_no in sorted(acts_seen):
        high_adj: dict[str, set[str]] = defaultdict(set)
        love_adj: dict[str, set[str]] = defaultdict(set)

        for e in edges:
            phs = _phases_at(e, act_no)
            if not phs:
                continue
            u, v = e["from"], e["to"]
            is_love = _phase_has_love(phs)
            has_thrill = any(
                isinstance(t, dict) and t.get("dim") == "thrill"
                for p in phs
                for t in (p.get("tags") or [])
            )
            is_intense = (
                is_love
                or has_thrill
                or any(float(p.get("tension_score", 0)) >= 0.78 for p in phs)
                or bool(e.get("is_shura"))
            )
            if is_love:
                love_adj[u].add(v)
                love_adj[v].add(u)
            if is_intense:
                high_adj[u].add(v)
                high_adj[v].add(u)

        hubs = sorted(
            (hid for hid, partners in high_adj.items() if len(partners) >= 2),
            key=lambda h: (1 if node_map.get(h, {}).get("role_tier") == "protagonist" else 0, len(love_adj[h]), len(high_adj[h]), h),
            reverse=True,
        )
        for hub in hubs:
            partners = sorted(high_adj[hub])
            cross_adj: dict[str, set[str]] = defaultdict(set)
            for u, v in combinations(partners, 2):
                pkey = tuple(sorted((u, v)))
                if pkey in pair_to_edge or (u in love_adj[hub] and v in love_adj[hub]):
                    cross_adj[u].add(v)
                    cross_adj[v].add(u)

            visited: set[str] = set()
            for start_u in partners:
                if start_u in visited or start_u not in cross_adj:
                    continue
                comp: list[str] = []
                q: deque[str] = deque([start_u])
                visited.add(start_u)
                while q:
                    cur = q.popleft()
                    comp.append(cur)
                    for nxt in sorted(cross_adj[cur]):
                        if nxt not in visited:
                            visited.add(nxt)
                            q.append(nxt)
                if len(comp) < 2:
                    continue

                members = tuple(sorted({hub, *comp}))
                if members in shura_map:
                    continue

                inv_edges = []
                kinds_in_clique: set[str] = set()
                thrill_labels: set[str] = set()
                max_t = 0.78
                for a, b in combinations(members, 2):
                    ed_obj = pair_to_edge.get(tuple(sorted((a, b))))
                    if ed_obj:
                        inv_edges.append(ed_obj["relation_id"])
                        ed_obj["is_shura"] = True
                        for p in ed_obj.get("phases", []):
                            kinds_in_clique.add(p["kind"])
                            max_t = max(max_t, float(p.get("tension_score", 0.75)))
                            if not p.get("tension") and LOVE_KINDS & {p["kind"]}:
                                p["tension"] = "shura"
                            for tg in p.get("tags") or []:
                                if isinstance(tg, dict) and tg.get("dim") == "thrill":
                                    thrill_labels.add(str(tg.get("label") or ""))

                ordered = [hub] + [m for m in members if m != hub]
                names_list = [node_map.get(m, {}).get("name", m) for m in ordered[:4]]
                names_str = " × ".join(names_list)

                if any(k in thrill_labels for k in ("追夫火葬场", "退婚打脸")) and LOVE_KINDS & kinds_in_clique:
                    motif, prefix = "crematorium_raid_triangle", "火葬场争锋"
                    hook = f"{names_list[0]}强势崛起后前任追悔莫及，新旧红颜同台引爆修罗场"
                elif any(k in thrill_labels for k in ("截胡夺爱", "苦主破防", "撬走墙角")) or (
                    HOSTILE_KINDS & kinds_in_clique and LOVE_KINDS & kinds_in_clique and KIN_KINDS & kinds_in_clique
                ):
                    motif, prefix = "cuckold_raid_triangle", "截胡夺爱"
                    hook = f"{names_list[0]}截胡核心红颜与机缘，令对手苦主心态彻底破防"
                elif KIN_KINDS & kinds_in_clique and LOVE_KINDS & kinds_in_clique:
                    motif, prefix = "kin_taboo_triangle", "宗族禁忌"
                    hook = f"{names_str}陷入亲缘伦理与隐秘情愫交织的禁忌漩涡"
                elif HIERARCHY_KINDS & kinds_in_clique and LOVE_KINDS & kinds_in_clique:
                    motif, prefix = "hierarchy_chain", "师徒阶层"
                    hook = f"{names_str}在师门辈分/上下级权属与情感沦陷之间剧烈拉扯"
                elif HOSTILE_KINDS & kinds_in_clique and LOVE_KINDS & kinds_in_clique:
                    motif, prefix = "love_hate_shura", "爱恨围猎"
                    hook = f"{names_str}集宿敌博弈与情感纠葛于一身，爱恨张力拉满"
                elif LOVE_KINDS & kinds_in_clique:
                    motif, prefix = "love_triangle", "多角情劫"
                    hook = f"多位核心人物围绕{names_list[0]}展开情感修罗场拉扯"
                else:
                    motif, prefix = "high_tension_clique", "高压博弈"
                    hook = f"{names_str}多方势力正面硬刚，压制与反杀一触即发"

                sid_hash = hashlib.sha256("|".join(members).encode("utf-8")).hexdigest()[:10]
                shura_map[members] = {
                    "shura_id": f"sh_{sid_hash}",
                    "motif": motif,
                    "act_no": act_no,
                    "label": f"{prefix}修罗场（{names_str}）",
                    "one_line_hook": hook,
                    "score": round(min(0.99, max_t), 2),
                    "members": ordered,
                    "edges": inv_edges,
                }

    return sorted(shura_map.values(), key=lambda s: (-float(s.get("score", 0)), str(s.get("shura_id", ""))))


class RelationPipeline:
    def __init__(self, db: Db) -> None:
        self.db = db

    def build_graph_from_approved_atoms(self, work_id: str) -> dict[str, Any]:
        """AC-13 & 02 §八：纯 SQL 聚合已确认切片的 chunk_atoms(edge)，绝不重读小说原文."""
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if not w:
            raise KeyError(f"未找到作品: {work_id}")

        approved_chunks = conn.execute(
            "SELECT chunk_idx, act_no FROM chunks WHERE edition_id = ? AND recap_state = 'approved' ORDER BY chunk_idx ASC",
            (w["active_edition_id"],),
        ).fetchall()
        if not approved_chunks:
            raise RuntimeError("recap_not_approved")

        approved_indices = [int(r["chunk_idx"]) for r in approved_chunks]
        total_chunks = conn.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ?",
            (w["active_edition_id"],),
        ).fetchone()["c"]
        skipped_unapproved = max(0, int(total_chunks) - len(approved_indices))

        marks = ",".join("?" for _ in approved_indices)
        edge_atoms = conn.execute(
            f"""SELECT * FROM chunk_atoms
                WHERE work_id = ? AND edition_id = ? AND category = 'edge' AND chunk_idx IN ({marks})
                ORDER BY chunk_idx ASC, seq_no ASC""",
            [work_id, w["active_edition_id"], *approved_indices],
        ).fetchall()

        existing_ents = {
            r["name"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM entities WHERE work_id = ? AND entity_type = 'character'",
                (work_id,),
            ).fetchall()
        }

        char_atoms = conn.execute(
            f"""SELECT subject_name, chunk_idx, detail_json FROM chunk_atoms
                WHERE work_id = ? AND edition_id = ? AND chunk_idx IN ({marks})
                  AND ((category = 'lore' AND sub_key IN ('人物档案与小传', '人物出场表')) OR category = 'visual')
                ORDER BY chunk_idx ASC, seq_no ASC""",
            [work_id, w["active_edition_id"], *approved_indices],
        ).fetchall()

        known_for_alias = set(existing_ents)
        alias_by_name: dict[str, list[str]] = defaultdict(list)
        latest_brief_by_name: dict[str, str] = {}
        for ca in char_atoms:
            nm = (ca["subject_name"] or "").strip()
            if not nm:
                continue
            try:
                adet = json.loads(ca["detail_json"] or "{}")
            except ValueError:
                adet = {}
            if isinstance(adet, dict):
                det_txt = str(adet.get("detail") or "").strip()
                if det_txt:
                    latest_brief_by_name[nm] = det_txt[:80]
                raw_aliases = adet.get("aliases")
                if isinstance(raw_aliases, list):
                    for alias in raw_aliases:
                        alias_txt = str(alias or "").strip()
                        if alias_txt and is_valid_alias(alias_txt, nm, known_for_alias) and alias_txt not in alias_by_name[nm]:
                            alias_by_name[nm].append(alias_txt)

        name_first_chunk: dict[str, int] = {}
        name_freq: dict[str, int] = defaultdict(int)
        for ea in edge_atoms:
            for nm in (ea["subject_name"], ea["object_name"]):
                clean_nm = str(nm or "").strip()
                if not clean_nm or is_non_person_name(clean_nm):
                    continue
                name_freq[clean_nm] += 2
                c_idx = int(ea["chunk_idx"])
                if clean_nm not in name_first_chunk or c_idx < name_first_chunk[clean_nm]:
                    name_first_chunk[clean_nm] = c_idx
        for ca in char_atoms:
            nm = (ca["subject_name"] or "").strip()
            if not nm or is_non_person_name(nm):
                continue
            name_freq[nm] += 1
            c_idx = int(ca["chunk_idx"])
            if nm not in name_first_chunk or c_idx < name_first_chunk[nm]:
                name_first_chunk[nm] = c_idx

        known_pool = set(existing_ents) | set(name_freq)
        alias_redirect: dict[str, str] = {}
        for nm in name_freq:
            canon = resolve_canonical_name(nm, known_pool)
            if canon and canon != nm:
                alias_redirect[nm] = canon
        if alias_redirect:
            merged_freq: dict[str, int] = defaultdict(int)
            merged_first: dict[str, int] = {}
            for nm, freq in name_freq.items():
                target = alias_redirect.get(nm, nm)
                merged_freq[target] += freq
                fc = name_first_chunk.get(nm, 0)
                if target not in merged_first or fc < merged_first[target]:
                    merged_first[target] = fc
            name_freq = merged_freq
            name_first_chunk = merged_first

        ranked_names = [nm for nm, _ in sorted(name_freq.items(), key=lambda kv: (-kv[1], kv[0]))]

        with self.db.write() as wconn:
            for rank_i, nm in enumerate(ranked_names):
                if nm not in existing_ents:
                    eid = new_id("ent")
                    tier = "protagonist" if rank_i == 0 else ("core" if rank_i <= 3 else "supporting")
                    sh_row = wconn.execute(
                        "SELECT shell_id FROM person_shells WHERE series_id = ? AND canonical_name = ?",
                        (w["series_id"], nm),
                    ).fetchone()
                    if sh_row:
                        shell_id = sh_row["shell_id"]
                    else:
                        shell_id = new_id("shl")
                        wconn.execute(
                            "INSERT INTO person_shells(shell_id, series_id, canonical_name) VALUES (?, ?, ?)",
                            (shell_id, w["series_id"], nm),
                        )
                    init_brief = latest_brief_by_name.get(nm) or f"《{w['title']}》第 {name_first_chunk.get(nm, 0) + 1} 片登场人物。"
                    wconn.execute(
                        """INSERT INTO entities
                           (entity_id, series_id, work_id, shell_id, continuity_lane, entity_type, name, role_tier, first_chunk_idx, brief, source_layer)
                           VALUES (?, ?, ?, ?, ?, 'character', ?, ?, ?, ?, 'pipeline')""",
                        (
                            eid,
                            w["series_id"],
                            work_id,
                            shell_id,
                            w["continuity_lane"],
                            nm,
                            tier,
                            name_first_chunk.get(nm, 0),
                            init_brief,
                        ),
                    )
                    existing_ents[nm] = {"entity_id": eid, "name": nm, "role_tier": tier, "first_chunk_idx": name_first_chunk.get(nm, 0)}

            for ea in edge_atoms:
                fnm = alias_redirect.get(str(ea["subject_name"] or "").strip(), str(ea["subject_name"] or "").strip())
                tnm = alias_redirect.get(str(ea["object_name"] or "").strip(), str(ea["object_name"] or "").strip())
                if is_non_person_name(fnm) or is_non_person_name(tnm):
                    continue
                if fnm not in existing_ents or tnm not in existing_ents or fnm == tnm:
                    continue
                det = json.loads(ea["detail_json"] or "{}")
                q_ids = [ea["quote_id"]] if ea["quote_id"] else []
                raw_tags = det.get("tags")
                upsert_canonical_relation_phase(
                    wconn,
                    work_id=work_id,
                    entity_a=existing_ents[fnm]["entity_id"],
                    entity_b=existing_ents[tnm]["entity_id"],
                    act_no=int(det.get("act_no", 1)),
                    relation_kind=str(det.get("kind", "alliance")),
                    short_label=str(det.get("short_label", "交集"))[:12],
                    semantic_direction=str(det.get("direction", "mutual")),
                    tension_score=float(det.get("tension", 0.5)),
                    quote_ids=q_ids,
                    first_chunk_idx=int(ea["chunk_idx"]),
                    tags=raw_tags if isinstance(raw_tags, list) else [],
                    public_label=str(det.get("public_label") or "")[:12],
                    secret_label=str(det.get("secret_label") or "")[:12],
                    dominant=str(det.get("dominant") or ""),
                    tension_type=str(det.get("tension_type") or ""),
                )

            for nm, aliases in alias_by_name.items():
                ent = existing_ents.get(nm)
                if not ent or not aliases:
                    continue
                eid = ent["entity_id"]
                cur_row = wconn.execute(
                    "SELECT aliases_json FROM entities WHERE entity_id = ?", (eid,)
                ).fetchone()
                try:
                    cur_aliases = json.loads((cur_row["aliases_json"] if cur_row else "") or "[]")
                except ValueError:
                    cur_aliases = []
                merged = [str(x) for x in cur_aliases if str(x).strip()]
                for alias_txt in aliases:
                    if alias_txt not in merged:
                        merged.append(alias_txt)
                if merged != [str(x) for x in cur_aliases if str(x).strip()]:
                    wconn.execute(
                        "UPDATE entities SET aliases_json = ? WHERE entity_id = ?",
                        (json.dumps(merged[:8], ensure_ascii=False), eid),
                    )

        return {
            "work_id": work_id,
            "entities_total": len(existing_ents),
            "approved_chunks_used": len(approved_indices),
            "skipped_unapproved_chunks": skipped_unapproved,
        }

    def get_relations_payload(self, work_id: str, *, spoiler_chunk_cap: int | None = None) -> dict[str, Any]:
        """04 §5.1：组装前端五视图 SVG 渲染所需的完整爽点关系图数据（实时跑跨边背德修罗场挖掘与原句引文映射）."""
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if not w:
            raise KeyError(f"未找到作品: {work_id}")

        chunks = conn.execute(
            "SELECT chunk_idx, act_no, recap_title FROM chunks WHERE edition_id = ? ORDER BY chunk_idx ASC",
            (w["active_edition_id"],),
        ).fetchall()
        acts_dict: dict[int, dict[str, Any]] = {}
        for ck in chunks:
            if spoiler_chunk_cap is not None and int(ck["chunk_idx"]) > spoiler_chunk_cap:
                break
            ano = int(ck["act_no"])
            if ano not in acts_dict:
                acts_dict[ano] = {
                    "act_no": ano,
                    "name": f"第{ano}幕",
                    "chunk_start": int(ck["chunk_idx"]),
                    "chunk_end": int(ck["chunk_idx"]),
                }
            else:
                acts_dict[ano]["chunk_end"] = int(ck["chunk_idx"])
        acts = list(acts_dict.values()) or [{"act_no": 1, "name": "第一幕", "chunk_start": 0, "chunk_end": 0}]

        approved_indices = [
            int(row["chunk_idx"])
            for row in conn.execute(
                "SELECT chunk_idx FROM chunks WHERE edition_id = ? AND recap_state = 'approved' ORDER BY chunk_idx ASC",
                (w["active_edition_id"],),
            ).fetchall()
        ]

        if spoiler_chunk_cap is not None:
            approved_indices = [idx for idx in approved_indices if idx <= spoiler_chunk_cap]
            approved_set = set(approved_indices)
            readable_acts = {int(ck["act_no"]) for ck in chunks} - {
                int(ck["act_no"]) for ck in chunks if int(ck["chunk_idx"]) not in approved_set
            }
        ent_rows = conn.execute(
            "SELECT * FROM entities WHERE work_id = ? AND entity_type = 'character' ORDER BY first_chunk_idx ASC, entity_id ASC",
            (work_id,),
        ).fetchall()
        if spoiler_chunk_cap is not None:
            ent_rows = [r for r in ent_rows if int(r["first_chunk_idx"]) in approved_set]
        tier_map = {"protagonist": 0, "core": 1, "supporting": 2, "minor": 2}
        tier_label = {"protagonist": "主角", "core": "核心人物", "supporting": "重要配角", "minor": "次要人物"}
        faction_by_tier = {0: "主角圈", 1: "核心圈", 2: "配角圈"}
        act_ranges = [(int(a["chunk_start"]), int(a["chunk_end"])) for a in acts]

        def chunk_to_stage(ci: int) -> int:
            for idx, (s_i, e_i) in enumerate(act_ranges):
                if s_i <= ci <= e_i:
                    return idx
            return 0 if ci < 0 or not act_ranges else len(act_ranges) - 1

        faction_names = [
            str(fr["name"]).strip()
            for fr in conn.execute(
                "SELECT name FROM entities WHERE work_id = ? AND entity_type = 'faction'",
                (work_id,),
            ).fetchall()
            if str(fr["name"]).strip()
        ]

        last_chunk_by_name: dict[str, int] = {}
        for lr in conn.execute(
            """SELECT subject_name AS nm, MAX(chunk_idx) AS last_idx FROM chunk_atoms
               WHERE work_id = ? AND edition_id = ? AND subject_name != ''
               GROUP BY subject_name
               UNION ALL
               SELECT object_name AS nm, MAX(chunk_idx) AS last_idx FROM chunk_atoms
               WHERE work_id = ? AND edition_id = ? AND object_name != ''
               GROUP BY object_name""",
            (work_id, w["active_edition_id"], work_id, w["active_edition_id"]),
        ).fetchall():
            nm = str(lr["nm"] or "").strip()
            if nm:
                last_chunk_by_name[nm] = max(last_chunk_by_name.get(nm, -1), int(lr["last_idx"]))

        final_stage = max(0, len(act_ranges) - 1)

        name_to_eid = {str(r["name"]).strip(): r["entity_id"] for r in ent_rows if str(r["name"]).strip()}
        all_ent_names = set(name_to_eid)
        alias_owner: dict[str, str] = {}
        aliases_by_eid: dict[str, list[str]] = {}
        for r in ent_rows:
            eid = r["entity_id"]
            nm = str(r["name"]).strip()
            try:
                raw_al = [str(x).strip() for x in json.loads(r["aliases_json"] or "[]") if str(x).strip()]
            except ValueError:
                raw_al = []
            al_list = [a for a in raw_al if is_valid_alias(a, nm, all_ent_names)] if spoiler_chunk_cap is None else []
            aliases_by_eid[eid] = al_list
            for alias_txt in al_list:
                alias_owner.setdefault(alias_txt, eid)
        protagonist_eid = next((r["entity_id"] for r in ent_rows if r["role_tier"] == "protagonist"), "")

        redirect_eid: dict[str, str] = {}
        for r in ent_rows:
            eid = r["entity_id"]
            nm = str(r["name"]).strip()
            if not nm:
                continue
            if nm in alias_owner and alias_owner[nm] != eid:
                redirect_eid[eid] = alias_owner[nm]
                continue
            canon_nm = resolve_canonical_name(nm, all_ent_names)
            if canon_nm != nm and canon_nm in name_to_eid and name_to_eid[canon_nm] != eid:
                redirect_eid[eid] = name_to_eid[canon_nm]
        if protagonist_eid:
            for r in ent_rows:
                if str(r["name"]).strip() in ("我", "俺", "本人", "自己") and r["entity_id"] != protagonist_eid:
                    redirect_eid.setdefault(r["entity_id"], protagonist_eid)

        def canon_entity_id(eid: str) -> str:
            seen: set[str] = set()
            while eid in redirect_eid and eid not in seen:
                seen.add(eid)
                eid = redirect_eid[eid]
            return eid

        tier_rank = {"protagonist": 0, "core": 1, "supporting": 2, "minor": 3}
        grouped: dict[str, list[Any]] = defaultdict(list)
        for r in ent_rows:
            nm = str(r["name"]).strip()
            if not nm or is_non_person_name(nm):
                continue
            grouped[canon_entity_id(r["entity_id"])].append(r)

        nodes = []
        node_names_by_id: dict[str, set[str]] = {}
        for ceid, group_rows in grouped.items():
            group_rows = sorted(
                group_rows,
                key=lambda rr: (0 if rr["entity_id"] == ceid else 1, tier_rank.get(str(rr["role_tier"]), 9)),
            )
            main = group_rows[0]
            main_name = str(main["name"]).strip()
            raw_tier = str(main["role_tier"] or "supporting")
            first_idx = min(int(rr["first_chunk_idx"]) for rr in group_rows)
            start_stage = chunk_to_stage(first_idx)
            brief = str(main["brief"] or "").strip() if spoiler_chunk_cap is None else ""
            if not brief or "片登场人物" in brief:
                role = tier_label.get(raw_tier, "人物")
            else:
                role = brief[:24]
            faction = next((fn for fn in faction_names if fn and fn in brief), "")
            if not faction:
                tier_no = tier_map.get(raw_tier, 2)
                faction = faction_by_tier.get(tier_no, "配角圈")
            group_name_set = {str(rr["name"]).strip() for rr in group_rows if str(rr["name"]).strip()}
            for rr in group_rows:
                group_name_set.update(aliases_by_eid.get(rr["entity_id"], []))
            merged_aliases: list[str] = []
            for nm in sorted(group_name_set):
                if nm and nm != main_name and nm not in merged_aliases:
                    merged_aliases.append(nm)
            last_idx = max((last_chunk_by_name.get(nm, -1) for nm in group_name_set), default=-1)
            end_stage = final_stage if last_idx < 0 or spoiler_chunk_cap is not None else chunk_to_stage(last_idx)
            node = {
                "entity_id": ceid,
                "name": main_name,
                "aliases": merged_aliases,
                "role_tier": raw_tier,
                "tier": tier_map.get(raw_tier, 2),
                "weight": 10 if raw_tier == "protagonist" else 6,
                "role": role,
                "faction": faction,
                "first_chunk_idx": first_idx,
                "start": start_stage,
                "dead_at": 99 if end_stage >= final_stage else end_stage,
                "brief": brief,
            }
            nodes.append(node)
            node_names_by_id[ceid] = group_name_set | {main_name}

        rel_rows = conn.execute("SELECT * FROM relations WHERE work_id = ?", (work_id,)).fetchall()
        rel_ids = [rr["relation_id"] for rr in rel_rows]
        phases_by_rel: dict[str, list[Any]] = defaultdict(list)
        if rel_ids:
            marks = ",".join("?" for _ in rel_ids)
            for pr in conn.execute(
                f"SELECT * FROM relation_phases WHERE relation_id IN ({marks}) ORDER BY act_no ASC",
                rel_ids,
            ).fetchall():
                phases_by_rel[pr["relation_id"]].append(pr)

        readable_quotes: set[str] = set()
        if spoiler_chunk_cap is not None:
            readable_quotes = {row["quote_id"] for row in conn.execute(
                """SELECT q.quote_id FROM quotes q
                   JOIN chunks c ON c.edition_id = q.edition_id AND c.chunk_idx = q.chunk_idx
                   WHERE q.edition_id = ? AND q.chunk_idx <= ? AND c.recap_state = 'approved'""",
                (w["active_edition_id"], spoiler_chunk_cap),
            )}
        node_ids = {n["entity_id"] for n in nodes}
        edges_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
        all_quote_ids: set[str] = set()
        for rr in rel_rows:
            src = canon_entity_id(rr["from_entity_id"])
            dst = canon_entity_id(rr["to_entity_id"])
            if src not in node_ids or dst not in node_ids or src == dst:
                continue
            phases = phases_by_rel.get(rr["relation_id"], [])
            if spoiler_chunk_cap is not None:
                if int(rr["first_chunk_idx"]) > spoiler_chunk_cap:
                    continue
                phases = [
                    ph for ph in phases
                    if int(ph["act_no"]) in readable_acts
                    # The schema uses 999999 for a phase with no recorded end.
                    and (ph["chunk_end"] == 999999 or int(ph["chunk_end"] or 0) <= spoiler_chunk_cap)
                    and set(json.loads(ph["quote_ids_json"] or "[]")) <= readable_quotes
                ]
                if not phases:
                    continue
            pair_swapped = src > dst
            key = tuple(sorted((src, dst)))
            edge = edges_by_pair.get(key)
            if edge is None:
                edge = {
                    "relation_id": rr["relation_id"],
                    "from": key[0],
                    "to": key[1],
                    "first_chunk_idx": int(rr["first_chunk_idx"]),
                    "is_shura": spoiler_chunk_cap is None and bool(rr["is_shura_edge"]),
                    "phases": [],
                }
                edges_by_pair[key] = edge
            else:
                edge["first_chunk_idx"] = min(edge["first_chunk_idx"], int(rr["first_chunk_idx"]))
                edge["is_shura"] = edge["is_shura"] or (spoiler_chunk_cap is None and bool(rr["is_shura_edge"]))
            for pr in phases:
                qids = json.loads(pr["quote_ids_json"] or "[]")
                all_quote_ids.update(str(q) for q in qids if q)
                tags = _flip_tag_direction(json.loads(pr["tags_json"] or "[]"), pair_swapped)
                pr_keys = pr.keys()
                raw_meta = json.loads((pr["meta_json"] if "meta_json" in pr_keys else "") or "{}")
                if not isinstance(raw_meta, dict):
                    raw_meta = {}
                existing_phase = next(
                    (
                        x
                        for x in edge["phases"]
                        if x["act_no"] == int(pr["act_no"]) and x["kind"] == pr["relation_kind"]
                    ),
                    None,
                )
                if existing_phase is not None:
                    for tg in tags:
                        if isinstance(tg, dict) and tg.get("label"):
                            _add_tag_unique(
                                existing_phase.setdefault("tags", []),
                                str(tg.get("dim") or "social"),
                                str(tg.get("label")),
                                str(tg.get("dir") or "sym"),
                                str(tg.get("vis") or ""),
                            )
                    for qid in qids:
                        if qid not in existing_phase["quote_ids"]:
                            existing_phase["quote_ids"].append(qid)
                    existing_phase["tension_score"] = max(existing_phase["tension_score"], float(pr["tension_score"]))
                    if not existing_phase.get("secret_label") and raw_meta.get("secret_label"):
                        existing_phase["secret_label"] = str(raw_meta["secret_label"])
                    if not existing_phase.get("public_label") and raw_meta.get("public_label"):
                        existing_phase["public_label"] = str(raw_meta["public_label"])
                    continue
                dom_stored = str(raw_meta.get("dominant") or "")
                if pair_swapped and dom_stored in ("from", "to"):
                    dom_stored = "to" if dom_stored == "from" else "from"
                edge["phases"].append(
                    {
                        "act_no": int(pr["act_no"]),
                        "short_label": pr["short_label"],
                        "public_label": str(raw_meta.get("public_label") or ""),
                        "secret_label": str(raw_meta.get("secret_label") or ""),
                        "dominant": dom_stored,
                        "tension": str(raw_meta.get("tension") or ""),
                        "kind": pr["relation_kind"],
                        "direction": {"forward": "reverse", "reverse": "forward"}.get(pr["direction"], pr["direction"])
                        if pair_swapped else pr["direction"],
                        "tags": tags,
                        "tension_score": float(pr["tension_score"]),
                        "quote_ids": qids,
                        "flipped": False,
                    }
                )

        edges: list[dict[str, Any]] = list(edges_by_pair.values())
        for edge in edges:
            edge["phases"].sort(key=lambda p: int(p["act_no"]))
            prev_kind = None
            for ph in edge["phases"]:
                ph["flipped"] = bool(prev_kind and prev_kind != ph["kind"])
                prev_kind = ph["kind"]
        total_phases = sum(len(e["phases"]) for e in edges)
        evidenced_phases = sum(1 for e in edges for ph in e["phases"] if ph.get("quote_ids"))

        node_by_id = {n["entity_id"]: n for n in nodes}
        last_act_no = max(int(a["act_no"]) for a in acts)
        for e in edges:
            src_node = node_by_id.get(e["from"], {})
            dst_node = node_by_id.get(e["to"], {})
            src_name, dst_name = str(src_node.get("name") or ""), str(dst_node.get("name") or "")
            if not src_name or not dst_name or not e["phases"]:
                continue
            explicit = sorted(e["phases"], key=lambda p: int(p["act_no"]))
            existing_acts = {int(p["act_no"]) for p in explicit}
            alive_until = min(int(src_node.get("dead_at", 99)), int(dst_node.get("dead_at", 99)))
            alive_until = min(alive_until, last_act_no)
            first_act = min(existing_acts)
            for ano in range(first_act, alive_until + 1):
                if ano in existing_acts:
                    continue
                prior = [p for p in explicit if int(p["act_no"]) < ano]
                base_phase = prior[-1] if prior else explicit[0]
                e["phases"].append(
                    {
                        "act_no": ano,
                        "short_label": base_phase.get("short_label", "关系延续"),
                        "public_label": base_phase.get("public_label", ""),
                        "secret_label": base_phase.get("secret_label", ""),
                        "dominant": base_phase.get("dominant", ""),
                        "tension": base_phase.get("tension", ""),
                        "kind": base_phase.get("kind", "alliance"),
                        "direction": base_phase.get("direction", "mutual"),
                        "tags": [dict(t) if isinstance(t, dict) else t for t in (base_phase.get("tags") or [])],
                        "tension_score": base_phase.get("tension_score", 0.5),
                        "quote_ids": [],
                        "flipped": False,
                        "inherited": True,
                    }
                )
            tag_fallback = {
                "kinship": {"dim": "kin", "label": "亲缘", "dir": "sym"},
                "romance": {"dim": "bond", "label": "情感", "dir": "sym"},
                "rivalry": {"dim": "bond", "label": "敌对", "dir": "sym"},
                "alliance": {"dim": "social", "label": "同盟", "dir": "sym"},
                "master_disciple": {"dim": "social", "label": "师徒", "dir": "sym"},
                "hierarchy": {"dim": "social", "label": "上下级", "dir": "sym"},
            }
            for ph in e["phases"]:
                if not ph.get("tags"):
                    fb = tag_fallback.get(str(ph.get("kind") or "alliance"), {"dim": "social", "label": "关联", "dir": "sym"})
                    ph["tags"] = [dict(fb)]
            e["phases"].sort(key=lambda p: int(p["act_no"]))
            prev_kind = None
            for ph in e["phases"]:
                ph["flipped"] = bool(prev_kind and prev_kind != ph["kind"])
                prev_kind = ph["kind"]

        degree: dict[str, int] = defaultdict(int)
        for e in edges:
            degree[e["from"]] += 1
            degree[e["to"]] += 1
        for n in nodes:
            deg = degree.get(n["entity_id"], 0)
            if n["role_tier"] == "protagonist":
                n["weight"] = 10
            else:
                n["weight"] = max(3, min(9, 3 + deg // 2))
            n["degree"] = deg

        # 修罗场挖掘（同时对单边与跨边三角自动注入 taboo / thrill / secret_label / flipped）
        quote_meta: dict[str, dict[str, Any]] = {}
        if all_quote_ids and w["active_edition_id"]:
            q_list = sorted(all_quote_ids)
            q_marks = ",".join("?" for _ in q_list)
            for qr in conn.execute(
                f"SELECT quote_id, chunk_idx, chapter_idx, verbatim_text FROM quotes WHERE edition_id = ? AND quote_id IN ({q_marks})",
                [w["active_edition_id"], *q_list],
            ).fetchall():
                quote_meta[str(qr["quote_id"])] = {
                    "chunk_idx": int(qr["chunk_idx"] or 0),
                    "chapter_idx": int(qr["chapter_idx"]) if qr["chapter_idx"] is not None else None,
                    "snippet": str(qr["verbatim_text"] or "").strip()[:110],
                }

        existing_pairs = {tuple(sorted((e["from"], e["to"]))) for e in edges}
        issues: list[dict[str, Any]] = []
        patch_candidates: list[dict[str, Any]] = []
        atom_evidence: dict[str, set[int]] = defaultdict(set)
        atom_quotes: dict[str, set[str]] = defaultdict(set)
        shura_list = mine_shura_subgraphs(nodes, edges, verified_quotes=set(quote_meta))

        # 汇总全书爽点雷达胶囊（供前端顶部一键点亮特定爽感关系）
        thrill_counter: Counter[str] = Counter()
        secret_edge_count = 0
        flipped_edge_count = 0
        for e in edges:
            edge_thrills: set[str] = set()
            has_sec = False
            has_flip = False
            for ph in e.get("phases", []):
                if ph.get("inherited"):
                    continue
                if ph.get("secret_label") or ph.get("tension") == "taboo":
                    has_sec = True
                if ph.get("flipped"):
                    has_flip = True
                for tg in ph.get("tags") or []:
                    if isinstance(tg, dict) and tg.get("dim") == "thrill" and tg.get("label"):
                        edge_thrills.add(str(tg["label"]))
            for tl in edge_thrills:
                thrill_counter[tl] += 1
            if has_sec:
                secret_edge_count += 1
            if has_flip:
                flipped_edge_count += 1

        active_thrill_filters: list[dict[str, Any]] = []
        if secret_edge_count > 0:
            active_thrill_filters.append({"key": "__secret__", "label": "明暗隐情", "count": secret_edge_count, "category": "taboo"})
        if flipped_edge_count > 0:
            active_thrill_filters.append({"key": "__flipped__", "label": "关系反转", "count": flipped_edge_count, "category": "reversal"})
        for tag_lbl, cnt in thrill_counter.most_common(10):
            active_thrill_filters.append(
                {
                    "key": tag_lbl,
                    "label": tag_lbl,
                    "count": cnt,
                    "category": THRILL_CATEGORY_MAP.get(tag_lbl, "thrill"),
                }
            )

        # 原句引文元数据（修复前端跳阅读页 chunk=0 硬编码，并支持侧栏直接预览原句）

        if approved_indices:
            marks = ",".join("?" for _ in approved_indices)
            for atom in conn.execute(
                f"""SELECT subject_name, object_name, chunk_idx, quote_id
                    FROM chunk_atoms
                    WHERE work_id = ? AND edition_id = ? AND chunk_idx IN ({marks})""",
                [work_id, w["active_edition_id"], *approved_indices],
            ).fetchall():
                chunk_idx = int(atom["chunk_idx"])
                for name in (atom["subject_name"], atom["object_name"]):
                    clean_name = str(name or "").strip()
                    if clean_name:
                        atom_evidence[clean_name].add(chunk_idx)
                        if atom["quote_id"]:
                            atom_quotes[clean_name].add(str(atom["quote_id"]))

        if len(nodes) >= 3:
            ranked_for_patch = sorted(nodes, key=lambda n: (-int(n.get("weight", 0)), int(n.get("first_chunk_idx", 0))))[:12]
            for a, b in combinations(ranked_for_patch, 2):
                pkey = tuple(sorted((a["entity_id"], b["entity_id"])))
                if pkey not in existing_pairs:
                    shared_chunks = atom_evidence.get(a["name"], set()) & atom_evidence.get(b["name"], set())
                    shared_quotes = atom_quotes.get(a["name"], set()) | atom_quotes.get(b["name"], set())
                    if not shared_chunks or not atom_quotes.get(a["name"]) or not atom_quotes.get(b["name"]):
                        continue
                    patch_candidates.append(
                        {
                            "pair_id": f"cand_{a['entity_id'][-4:]}_{b['entity_id'][-4:]}",
                            "from": a["entity_id"],
                            "to": b["entity_id"],
                            "from_name": a["name"],
                            "to_name": b["name"],
                            "chunks": sorted(shared_chunks),
                            "quote_ids": sorted(shared_quotes)[:8],
                            "context": f"{a['name']} 与 {b['name']} 在已确认切片 {', '.join(str(x + 1) for x in sorted(shared_chunks)[:4])} 中有带引文原子共现，可增量补查关系边",
                        }
                    )
                    if len(issues) == 0:
                        issues.append(
                            {
                                "issue_id": f"chk_sym_{a['entity_id'][-4:]}_{b['entity_id'][-4:]}",
                                "code": "missing_cooccur_edge",
                                "from_id": a["entity_id"],
                                "to_id": b["entity_id"],
                                "chunks": sorted(shared_chunks),
                                "quote_ids": sorted(shared_quotes)[:8],
                                "message": f"{a['name']} ↔ {b['name']} 同幕高频出现但缺少显式关联边（安全补齐项）",
                                "is_safe_fix": True,
                                "fixed": False,
                            }
                        )
                if len(patch_candidates) >= 6:
                    break

        protag = next((n for n in nodes if n["role_tier"] == "protagonist"), None)
        journey: list[dict[str, Any]] = []
        if protag:
            for idx, act in enumerate(acts):
                ano = act["act_no"]
                allies, rivals = [], []
                for e in edges:
                    if protag["entity_id"] not in (e["from"], e["to"]):
                        continue
                    other_id = e["to"] if e["from"] == protag["entity_id"] else e["from"]
                    other_name = next((n["name"] for n in nodes if n["entity_id"] == other_id), other_id)
                    ph = next((p for p in e["phases"] if p["act_no"] == ano), None)
                    if not ph:
                        continue
                    note_txt = ph.get("secret_label") and f"明:{ph.get('public_label') or ph['short_label']} · 暗:{ph['secret_label']}" or ph["short_label"]
                    if ph["kind"] in HOSTILE_KINDS:
                        rivals.append({"name": other_name, "note": note_txt, "flipped": ph.get("flipped", False)})
                    else:
                        allies.append({"name": other_name, "note": note_txt, "flipped": ph.get("flipped", False)})
                journey.append(
                    {
                        "stage_idx": idx,
                        "rank_short": f"第{ano}幕阶段",
                        "rank_full": f"{protag['name']} · {act['name']}（第 {act['chunk_start'] + 1}–{act['chunk_end'] + 1} 片）",
                        "event_title": f"{act['name']}核心局势推进",
                        "level": min(10, 4 + idx * 2),
                        "plot_summary": f"{protag['name']}在本幕与 {len(allies)} 位同盟/红颜产生羁绊、直面 {len(rivals)} 路对手博弈。",
                        "allies": allies[:4],
                        "rivals": rivals[:4],
                    }
                )

        coverage = round(evidenced_phases / max(1, total_phases), 2) if total_phases else 1.0
        recommended_view = "thrill" if (shura_list or active_thrill_filters) else "cluster"
        return {
            "work_id": work_id,
            "protagonist": protag["name"] if protag else "",
            "protagonist_id": protag["entity_id"] if protag else "",
            "tier_names": DEFAULT_TIER_NAMES,
            "recommended_view": recommended_view,
            "active_thrill_filters": active_thrill_filters,
            "quote_meta": quote_meta,
            "acts": acts,
            "nodes": nodes,
            "edges": edges,
            "parallel_diff_edges": [],
            "shura": shura_list,
            "protagonist_journey": journey,
            "check": {"evidence_coverage": coverage, "issues": issues},
            "candidates": patch_candidates,
            "patch_candidates": patch_candidates,
        }

    def apply_safe_fixes(self, work_id: str) -> dict[str, Any]:
        payload = self.get_relations_payload(work_id)
        safe = [i for i in payload["check"]["issues"] if i.get("is_safe_fix") and not i.get("fixed")]
        if not safe:
            return {"fixed": 0, "op_id": ""}

        changes: list[dict[str, Any]] = []
        with self.db.write() as conn:
            for item in safe:
                first_chunk = min(item.get("chunks") or [0])
                act = next((a for a in payload["acts"] if a["chunk_start"] <= first_chunk <= a["chunk_end"]), None)
                if act is None:
                    continue
                act_chunks = [idx for idx in item["chunks"] if act["chunk_start"] <= idx <= act["chunk_end"]]
                quote_ids = [row["quote_id"] for row in conn.execute(
                    """SELECT q.quote_id FROM quotes q JOIN works w ON w.active_edition_id = q.edition_id
                       WHERE w.work_id = ? AND q.quote_id IN (SELECT value FROM json_each(?))
                       AND q.chunk_idx IN (SELECT value FROM json_each(?))""",
                    (work_id, json.dumps(item.get("quote_ids") or []), json.dumps(act_chunks)),
                )]
                if not quote_ids:
                    continue
                fid, tid, _ = canonical_pair(item["from_id"], item["to_id"])
                rel_id = new_id("rel")
                ph_id = new_id("ph")
                changes.append(
                    {
                        "table": "relations",
                        "op": "insert",
                        "pk": {"relation_id": rel_id},
                        "values": {
                            "work_id": work_id,
                            "from_entity_id": fid,
                            "to_entity_id": tid,
                            "is_shura_edge": 0,
                            "shura_motif": "",
                            "first_chunk_idx": first_chunk,
                        },
                    }
                )
                changes.append(
                    {
                        "table": "relation_phases",
                        "op": "insert",
                        "pk": {"phase_id": ph_id},
                        "values": {
                            "relation_id": rel_id,
                            "act_no": act["act_no"],
                            "chunk_start": first_chunk,
                            "chunk_end": max(act_chunks),
                            "short_label": "同幕关联",
                            "relation_kind": "alliance",
                            "direction": "mutual",
                            "tags_json": "[]",
                            "tension_score": 0.45,
                            "quote_ids_json": json.dumps(quote_ids, ensure_ascii=False),
                        },
                    }
                )
            if not changes:
                return {"fixed": 0, "op_id": ""}
            op_id = write_with_snapshot(
                conn,
                actor="assistant",
                action_type="apply_safe_relations",
                summary=f"按原文补充 {len(changes) // 2} 条人物共现关系",
                changes=changes,
            )
        return {"fixed": len(changes) // 2, "op_id": op_id}
