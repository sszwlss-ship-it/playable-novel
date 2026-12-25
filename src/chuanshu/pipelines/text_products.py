"""最终交付给馆长 Agent 的 6 类高密度文字产物与锚定图谱写库（CPU 纯 Python/SQL 层）.

产物：
1. 洁净精编正本：works + chapters（含三元坐标 content_sha256）+ editions 原始版本溯源；
2. 有序书系族谱：series + works(series_order) + work_relations；
3. 主从与跨界宇宙网：universes + work_universes（primary/crossover）；
4. 金字塔三级脉络：works.synopsis_digest（800字总纲+看点/雷点）+ volume_recaps + chunks 分段摘要；
5. 锚定章号的剧情原子与关系图谱：story_atoms + relation_edges（都带 volume_no, chapter_no）；
6. 零污染双层角色档案：character_masters + work_characters（身份/阵营/外貌/魔改点）。
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..ids import new_id, sha256_text
from ..storage.db import utc_now_iso


_CHANGE_TYPE_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("betrayal", ("背叛", "反目", "出卖", "betray", "决裂", "复仇")),
    ("mentor", ("师徒", "师父", "师傅", "传艺", "授业", "指点", "master_disciple")),
    ("alliance", ("结盟", "同盟", "联盟", "盟友", "结义", "合作", "alliance", "friend", "friend")),
    ("conflict", ("敌对", "仇敌", "冲突", "对决", "战斗", "厮杀", "rivalry", "enemy", "hostile")),
    ("romance", ("恋爱", "情愫", "道侣", "婚约", "喜欢", "romance", "love")),
    ("kinship", ("父子", "母子", "兄妹", "姐弟", "亲属", "血缘", "kinship", "clan", "family")),
]

_CLIMAX_MARKERS = ("决战", "高潮", "大结局", "突破", "觉醒", "陨落", "反转", "背叛", "生死", "决战", "终局")


def _classify_change_type(detail: dict[str, Any], short_label: str = "") -> str:
    kind = str(detail.get("kind") or detail.get("relation_kind") or "").strip().lower()
    tags = detail.get("tags")
    tag_text = " ".join(str(t) for t in tags) if isinstance(tags, list) else str(tags or "")
    hay = f"{kind} {short_label} {tag_text} {detail.get('detail') or detail.get('change') or ''}".lower()
    for change_type, needles in _CHANGE_TYPE_RULES:
        if any(n.lower() in hay for n in needles):
            return change_type
    return "interaction"


def _chapter_coords_for_chunk(conn: Any, edition_id: str, chunk_idx: int, quote_id: str | None = None) -> dict[str, Any]:
    ch = None
    if quote_id:
        ch = conn.execute(
            """SELECT c.chapter_idx, c.chapter_title, c.volume_no, c.chapter_no
               FROM quotes q JOIN chapters c
                 ON c.edition_id = q.edition_id AND q.line_start BETWEEN c.line_start AND c.line_end
               WHERE q.quote_id = ? AND q.edition_id = ? AND q.chunk_idx = ?
               ORDER BY c.chapter_idx DESC LIMIT 1""",
            (quote_id, edition_id, chunk_idx),
        ).fetchone()
    ch_idx = 0
    if ch is None:
        ck = conn.execute(
            "SELECT chapter_idx_start FROM chunks WHERE edition_id = ? AND chunk_idx = ?",
            (edition_id, chunk_idx),
        ).fetchone()
        ch_idx = int(ck["chapter_idx_start"] or 0) if ck else 0
        ch = conn.execute(
            "SELECT chapter_idx, chapter_title, volume_no, chapter_no FROM chapters WHERE edition_id = ? AND chapter_idx = ?",
            (edition_id, ch_idx),
        ).fetchone()
    if ch is None:
        return {"volume_no": 1, "chapter_no": ch_idx + 1, "chapter_title": "", "chapter_idx": ch_idx}
    return {
        "volume_no": int(ch["volume_no"] or 1),
        "chapter_no": int(ch["chapter_no"] or (int(ch["chapter_idx"]) + 1)),
        "chapter_title": str(ch["chapter_title"] or ""),
        "chapter_idx": int(ch["chapter_idx"]),
    }


def build_anchored_products(db: Any, work_id: str) -> dict[str, Any]:
    """从已确认切片的 chunk_atoms 构建带 (volume_no, chapter_no) 出处的 story_atoms 与 relation_edges."""
    conn = db.read_conn()
    w = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
    if not w:
        return {"work_id": work_id, "story_atoms": 0, "relation_edges": 0}
    edition_id = str(w["active_edition_id"] or "")
    if not edition_id:
        return {"work_id": work_id, "story_atoms": 0, "relation_edges": 0}
    approved_chunks = {
        int(r["chunk_idx"])
        for r in conn.execute("SELECT chunk_idx FROM chunks WHERE edition_id = ? AND recap_state = 'approved'", (edition_id,)).fetchall()
    }
    atoms = conn.execute(
        """SELECT * FROM chunk_atoms
           WHERE work_id = ? AND edition_id = ? AND category IN ('edge','lore')
           ORDER BY chunk_idx ASC, seq_no ASC""",
        (work_id, edition_id),
    ).fetchall()
    coord_cache: dict[tuple[int, str], dict[str, Any]] = {}
    now = utc_now_iso()
    story_count = 0
    edge_count = 0
    with db.write() as wconn:
        wconn.execute("DELETE FROM story_atoms WHERE work_id = ?", (work_id,))
        wconn.execute("DELETE FROM relation_edges WHERE work_id = ?", (work_id,))
        for a in atoms:
            chunk_idx = int(a["chunk_idx"])
            if chunk_idx not in approved_chunks:
                continue
            qid_val = str(a["quote_id"] or "").strip()
            cache_k = (chunk_idx, qid_val)
            if cache_k not in coord_cache:
                coord_cache[cache_k] = _chapter_coords_for_chunk(conn, edition_id, chunk_idx, quote_id=qid_val or None)
            coord = coord_cache[cache_k]
            try:
                detail = json.loads(a["detail_json"] or "{}")
            except ValueError:
                detail = {}
            subject = str(a["subject_name"] or "").strip()
            obj = str(a["object_name"] or "").strip()
            # 关系变化边：结盟 / 背叛 / 师徒 / 冲突等，锚定到章
            if a["category"] == "edge" and subject and obj:
                change_type = _classify_change_type(detail)
                kind = str(detail.get("kind") or change_type or "alliance")
                short_label = str(detail.get("short_label") or detail.get("label") or "")[:24]
                edge_id = "redge_" + sha256_text(
                    f"{work_id}|{subject}|{obj}|{kind}|{change_type}|{coord['volume_no']}|{coord['chapter_no']}"
                )[:16]
                wconn.execute(
                    """INSERT OR IGNORE INTO relation_edges
                       (edge_id, work_id, edition_id, from_name, to_name, relation_kind, change_type,
                        volume_no, chapter_no, source_chunk_idx, short_label, evidence_json, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        edge_id,
                        work_id,
                        edition_id,
                        subject,
                        obj,
                        kind,
                        change_type,
                        int(coord["volume_no"]),
                        int(coord["chapter_no"]),
                        chunk_idx,
                        short_label,
                        json.dumps({"detail": detail, "quote_id": a["quote_id"] or ""}, ensure_ascii=False)[:2000],
                        now,
                    ),
                )
                edge_count += 1
            # 剧情原子：高潮事件/转折节点，锚定到章
            should_atom = False
            atom_kind = "event"
            if a["category"] == "edge":
                tension = float(detail.get("tension") or 0.0)
                hay = json.dumps(detail, ensure_ascii=False)
                if tension >= 0.7 or any(m in hay for m in _CLIMAX_MARKERS):
                    should_atom = True
                    atom_kind = "climax"
            elif a["category"] == "lore" and str(a["sub_key"] or "") in ("剧情事件表", "event"):
                should_atom = True
                atom_kind = "event"
            if should_atom:
                atom_id = "satom_" + sha256_text(
                    f"{work_id}|{chunk_idx}|{subject}|{obj}|{atom_kind}|{a['seq_no']}"
                )[:16]
                wconn.execute(
                    """INSERT OR IGNORE INTO story_atoms
                       (atom_id, work_id, edition_id, volume_no, chapter_no, chapter_title, atom_kind,
                        subject_name, detail_json, quote_id, source_chunk_idx, seq_no, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        atom_id,
                        work_id,
                        edition_id,
                        int(coord["volume_no"]),
                        int(coord["chapter_no"]),
                        str(coord["chapter_title"] or ""),
                        atom_kind,
                        subject or obj,
                        json.dumps(detail or {"detail": str(a["detail_json"] or "")}, ensure_ascii=False)[:2000],
                        a["quote_id"],
                        chunk_idx,
                        int(a["seq_no"] or 0),
                        now,
                    ),
                )
                story_count += 1
    return {
        "work_id": work_id,
        "story_atoms": story_count,
        "relation_edges": edge_count,
    }


def generate_volume_recaps(db: Any, work_id: str) -> list[dict[str, Any]]:
    """按卷汇总已确认分段脉络形成 volume_recaps（纯 CPU 确定性聚合，不占显卡）."""
    conn = db.read_conn()
    w = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
    if not w or not w["active_edition_id"]:
        return []
    edition_id = str(w["active_edition_id"])
    chapters = conn.execute(
        "SELECT chapter_idx, chapter_title, volume_no, volume_title FROM chapters WHERE edition_id = ? ORDER BY chapter_idx ASC",
        (edition_id,),
    ).fetchall()
    if not chapters:
        return []
    chunks = conn.execute(
        """SELECT chunk_idx, chapter_idx_start, chapter_idx_end, recap_title, recap_markdown
           FROM chunks WHERE edition_id = ? AND recap_state = 'approved'
             AND COALESCE(recap_markdown,'') != '' ORDER BY chunk_idx ASC""",
        (edition_id,),
    ).fetchall()
    vols: dict[int, dict[str, Any]] = {}
    for ch in chapters:
        vno = int(ch["volume_no"] or 1)
        entry = vols.setdefault(
            vno,
            {"volume_no": vno, "volume_title": str(ch["volume_title"] or "") or (f"第 {vno} 卷" if vno > 1 else "正文"), "idx_min": int(ch["chapter_idx"]), "idx_max": int(ch["chapter_idx"]), "titles": []},
        )
        entry["idx_min"] = min(entry["idx_min"], int(ch["chapter_idx"]))
        entry["idx_max"] = max(entry["idx_max"], int(ch["chapter_idx"]))
        if len(entry["titles"]) < 6:
            entry["titles"].append(str(ch["chapter_title"] or ""))
    now = utc_now_iso()
    out: list[dict[str, Any]] = []
    with db.write() as wconn:
        for vno in sorted(vols):
            v = vols[vno]
            pieces: list[str] = []
            used = 0
            for ck in chunks:
                s, e = ck["chapter_idx_start"], ck["chapter_idx_end"]
                if s is None or e is None:
                    continue
                if int(e) < v["idx_min"] or int(s) > v["idx_max"]:
                    continue
                md = re.sub(r"\[[a-z0-9_:-]+\]", "", str(ck["recap_markdown"] or "")).strip()
                title = str(ck["recap_title"] or "").strip()
                seg = f"【{title}】{md[:260]}" if title else md[:260]
                if used + len(seg) > 1800:
                    break
                pieces.append(seg)
                used += len(seg)
            recap_text = "\n".join(pieces).strip() or f"本卷《{v['volume_title']}》涵盖章节：" + "、".join(t for t in v["titles"] if t)
            based = sha256_text("|".join([str(vno), *pieces]))
            rid = "vrec_" + sha256_text(f"{work_id}|{edition_id}|{vno}")[:16]
            wconn.execute(
                """INSERT OR REPLACE INTO volume_recaps
                   (volume_recap_id, work_id, edition_id, volume_no, volume_title, recap_text, chapter_count,
                    based_on_digest, model, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rid,
                    work_id,
                    edition_id,
                    vno,
                    v["volume_title"],
                    recap_text,
                    v["idx_max"] - v["idx_min"] + 1,
                    based,
                    "deterministic_cpu",
                    now,
                    now,
                ),
            )
            out.append({"volume_no": vno, "volume_title": v["volume_title"], "recap_text": recap_text})
    return out


def update_text_products(db: Any, work_id: str) -> dict[str, Any]:
    """根据已确认的故事脉络更新人物关系、剧情事件和分卷摘要。"""
    anchored = build_anchored_products(db, work_id)
    volumes = generate_volume_recaps(db, work_id)
    return {"anchored": anchored, "volume_recaps": len(volumes)}


def build_reading_overview(conn: Any, work: Any) -> dict[str, Any]:
    synopsis_raw = str(work["synopsis_digest"] or "")
    try:
        synopsis = json.loads(synopsis_raw) if synopsis_raw.strip().startswith("{") else {"synopsis": synopsis_raw}
    except ValueError:
        synopsis = {"synopsis": synopsis_raw}
    volume_recaps = [
        dict(row)
        for row in conn.execute(
            """SELECT volume_no, volume_title, recap_text, chapter_count, based_on_digest, model
               FROM volume_recaps WHERE work_id = ? AND edition_id = ? ORDER BY volume_no ASC""",
            (work["work_id"], work["active_edition_id"]),
        )
    ]
    return {"synopsis_digest": synopsis, "volume_recaps": volume_recaps}


def build_six_products(db: Any, work_id: str) -> dict[str, Any]:
    """组装馆长 Agent 调用的 6 类文字产物."""
    conn = db.read_conn()
    w = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (work_id,)).fetchone()
    if not w:
        raise KeyError(f"未找到作品: {work_id}")
    edition_id = str(w["active_edition_id"] or "")
    chapters = [
        dict(r)
        for r in conn.execute(
            """SELECT chapter_id, chapter_idx, chapter_title, volume_title, volume_no, chapter_kind, chapter_no,
                      content_sha256, sort_key, line_start, line_end, char_count
               FROM chapters WHERE edition_id = ? ORDER BY chapter_idx ASC""",
            (edition_id,),
        ).fetchall()
    ]
    editions = [
        dict(r)
        for r in conn.execute(
            """SELECT edition_id, original_filename, raw_sha256, clean_sha256, edition_role, absorbed_into_id,
                      char_count, chapter_count, created_at
               FROM editions WHERE work_id = ? ORDER BY created_at ASC""",
            (work_id,),
        ).fetchall()
    ]
    raw_files = [
        dict(r)
        for r in conn.execute(
            """SELECT rf.sha256, rf.filename, rf.role, rf.status, rf.group_id, rf.title_stem
               FROM raw_files rf
               WHERE rf.group_id IN (SELECT group_id FROM work_groups WHERE canonical_work_id = ?)
                  OR rf.sha256 IN (SELECT raw_sha256 FROM editions WHERE work_id = ?)""",
            (work_id, work_id),
        ).fetchall()
    ]
    series_id = str(w["series_id"] or "")
    series_row = conn.execute("SELECT * FROM series WHERE series_id = ?", (series_id,)).fetchone()
    series_works = [
        dict(r)
        for r in conn.execute(
            """SELECT work_id, title, author, work_kind, continuity_lane, series_order, active_edition_id, synopsis_digest
               FROM works WHERE series_id = ? AND deleted_at IS NULL ORDER BY series_order ASC, created_at ASC""",
            (series_id,),
        ).fetchall()
    ]
    work_ids = [x["work_id"] for x in series_works] or [work_id]
    marks = ",".join("?" for _ in work_ids)
    work_relations = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM work_relations WHERE work_id IN ({marks}) OR related_work_id IN ({marks}) ORDER BY created_at ASC",
            [*work_ids, *work_ids],
        ).fetchall()
    ]
    universe_links = [
        dict(r)
        for r in conn.execute(
            """SELECT wu.work_id, wu.universe_id, wu.role, u.name, u.canonical_work_id, u.status
               FROM work_universes wu JOIN universes u ON u.universe_id = wu.universe_id
               WHERE wu.work_id = ? ORDER BY CASE WHEN wu.role = 'primary' THEN 0 ELSE 1 END, wu.universe_id""",
            (work_id,),
        ).fetchall()
    ]
    universe_ids = [x["universe_id"] for x in universe_links]
    if universe_ids:
        umarks = ",".join("?" for _ in universe_ids)
        universe_works = [
            dict(r)
            for r in conn.execute(
                f"SELECT work_id, universe_id, role FROM work_universes WHERE universe_id IN ({umarks}) ORDER BY universe_id, role",
                universe_ids,
            ).fetchall()
        ]
    else:
        universe_works = []
    chunks = [
        dict(r)
        for r in conn.execute(
            """SELECT chunk_idx, chapter_idx_start, chapter_idx_end, recap_title, recap_state, quality_score, recap_char_count
               FROM chunks WHERE edition_id = ? ORDER BY chunk_idx ASC""",
            (edition_id,),
        ).fetchall()
    ]
    story_atoms = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM story_atoms WHERE work_id = ? ORDER BY volume_no ASC, chapter_no ASC, seq_no ASC",
            (work_id,),
        ).fetchall()
    ]
    relation_edges = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM relation_edges WHERE work_id = ? ORDER BY volume_no ASC, chapter_no ASC",
            (work_id,),
        ).fetchall()
    ]
    work_characters = [
        dict(r)
        for r in conn.execute(
            """SELECT work_id, master_id, local_name, local_aliases_json, role_tier, book_identity, faction,
                      appearance_text, canon_deviation, first_chunk_idx, status
               FROM work_characters WHERE work_id = ? ORDER BY role_tier, local_name""",
            (work_id,),
        ).fetchall()
    ]
    if universe_ids:
        umarks = ",".join("?" for _ in universe_ids)
        masters = [
            dict(r)
            for r in conn.execute(
                f"""SELECT master_id, universe_id, canonical_name, aliases_json, base_profile, appearance_json,
                           source_work_id, status, locked_fields_json
                    FROM character_masters WHERE universe_id IN ({umarks}) ORDER BY canonical_name""",
                universe_ids,
            ).fetchall()
        ]
    else:
        masters = []
    edition = conn.execute("SELECT char_count FROM editions WHERE edition_id = ?", (edition_id,)).fetchone()
    return {
        "work_id": work_id,
        "product_1_canonical_work": {
            "work": {
                "work_id": w["work_id"],
                "title": w["title"],
                "author": w["author"],
                "work_kind": w["work_kind"],
                "series_id": series_id,
                "active_edition_id": edition_id,
                "char_count": edition["char_count"] if edition else 0,
            },
            "chapters": chapters,
            "provenance": {
                "editions": editions,
                "raw_files": raw_files,
                "group_files": [
                    dict(r)
                    for r in conn.execute(
                        """SELECT wgf.group_id, wgf.file_id, wgf.source_name, wgf.role, wgf.merged, wgf.cleaned_chars, wgf.sha256, wgf.reason
                           FROM work_group_files wgf
                           JOIN work_groups wg ON wg.group_id = wgf.group_id
                           WHERE wg.canonical_work_id = ? ORDER BY wgf.merged DESC, wgf.file_id ASC""",
                        (work_id,),
                    ).fetchall()
                ],
            },
        },
        "product_2_series_family": {
            "series": dict(series_row) if series_row else None,
            "works": series_works,
            "relations": work_relations,
        },
        "product_3_universe_network": {
            "work_universes": universe_links,
            "universe_works": universe_works,
        },
        "product_4_pyramid": {
            **build_reading_overview(conn, w),
            "recap_chunks": chunks,
        },
        "product_5_anchored_graph": {
            "story_atoms": story_atoms,
            "relation_edges": relation_edges,
        },
        "product_6_character_archive": {
            "character_masters": masters,
            "work_characters": work_characters,
        },
    }
