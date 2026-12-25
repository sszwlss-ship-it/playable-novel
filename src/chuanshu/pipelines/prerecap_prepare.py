"""脉络前准备：为 flow-v2 作品补齐受控标签元数据与宇宙契约（书名保持原样，0 显存，流式窗口读取）.

宇宙词典外置到 配置/universes.json（界面可增删），按关键词在书名/开篇正文首次出现位置
确定 1 个主宇宙（primary）与 N 个跨界联动次宇宙（crossover）；标签统一由 配置/taxonomy.json 驱动，
并同步写入 work.tag_meta 置信度与命中证据锚点。
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

from ..assistant.memory_store import human_locked_work_fields
from ..paths import config_dir
from ..text.tag_sniffer import TaxonomyGate, evaluate_l0_tagging
from .catalog_rules import apply_author_alias, load_catalog_rules
from .tagging import save_work_tag_meta
from .universes import (
    apply_universe_contract,
    ensure_universe_row,
    find_universe_by_name,
    is_canonical_original,
    universe_id_for,
)


def bind_model_universe(
    db: Any,
    work_id: str,
    universe_name: str,
    *,
    is_original: bool = False,
    original_confidence: float = 0.0,
    root_dir: Any = None,
) -> bool:
    """打标模型只在尚无主宇宙时补充宇宙；词典里查不到时创建临时宇宙，不覆盖已有绑定."""
    work = db.read_conn().execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (work_id,)).fetchone()
    name = str(universe_name or "").strip().strip("《》")
    if not work or not name or work["universe_id"]:
        return False
    found = find_universe_by_name(name, root_dir)
    if found:
        cfg = found
    else:
        if not name.endswith("宇宙"):
            name += "宇宙"
        cfg = {
            "universe_id": universe_id_for(name),
            "name": name,
            "aliases": [],
            "keywords": [name.rstrip("宇宙")],
            "canon_titles": [],
            "canon_authors": [],
            "shared": False,
        }
    with db.write() as conn:
        row = ensure_universe_row(conn, cfg)
        uid = str(row["universe_id"])
        conn.execute("INSERT OR REPLACE INTO work_universes(work_id, universe_id, role) VALUES (?, ?, 'primary')", (work_id, uid))
        conn.execute("UPDATE works SET universe_id = ? WHERE work_id = ?", (uid, work_id))
        conn.execute(
            "UPDATE series SET canonical_universe_id = ? WHERE series_id = ? AND (canonical_universe_id IS NULL OR canonical_universe_id = '')",
            (uid, work["series_id"]),
        )
        if (is_original or is_canonical_original(str(work["title"] or ""), str(work["author"] or ""), cfg)) and (is_original is False or original_confidence >= 0.9):
            if not cfg.get("shared"):
                conn.execute(
                    "UPDATE universes SET canonical_work_id = ?, canonical_edition_id = ?, series_id = ?, status = 'canonical', confidence = 1.0, locked = 1 WHERE universe_id = ? AND COALESCE(canonical_work_id, '') = ''",
                    (work_id, work["active_edition_id"], work["series_id"], uid),
                )
                conn.execute("UPDATE works SET canonical_work_id = ? WHERE work_id = ?", (work_id, work_id))
    return True


def _bind_deterministic_universe(db: Any, work: Any, *, body_head: str = "", root_dir: Any = None) -> tuple[int, int, list[str]]:
    """按词典匹配主要和关联世界观。共享世界观可以没有原著。"""
    with db.write() as conn:
        current = conn.execute("SELECT * FROM works WHERE work_id = ?", (work["work_id"],)).fetchone()
        if current is None:
            return 0, 0, []
        res = apply_universe_contract(conn, current, root_dir=root_dir, body_head=body_head)
    p_uid = str(res.get("primary_universe_id") or "")
    c_uids = [str(x) for x in (res.get("crossover_universe_ids") or []) if str(x)]
    all_uids = ([p_uid] if p_uid else []) + c_uids
    return (1 if p_uid else 0), len(c_uids), all_uids


def _work_has_tags(conn: Any, work_id: str) -> bool:
    row = conn.execute(
        """SELECT 1 FROM extension_values
           WHERE target_kind = 'work' AND target_id = ? AND ext_key = 'work.tags'
             AND sub_key IN ('taxonomy', 'sniffed') AND is_active = 1 LIMIT 1""",
        (work_id,),
    ).fetchone()
    return row is not None


def apply_contract_for_work(db: Any, work_id: str, *, body_head: str = "", root_dir: Any = None) -> dict[str, Any]:
    work = db.read_conn().execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
    if work is None:
        return {}
    with db.write() as conn:
        current = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
        return apply_universe_contract(conn, current, root_dir=root_dir, body_head=body_head)


def prepare_prerecap_metadata(db: Any, blobs: Any, exts: Any = None, *, root_dir: Any = None, work_ids: list[str] | None = None) -> dict[str, Any]:
    """逐本补齐缺失的受控标签与宇宙契约；流式切片 + 章节标题列扫描，不读整书，不调用大模型."""
    if exts is None:
        from ..storage.extensions import ExtensionManager

        exts = ExtensionManager(db)
    cfg_dir = config_dir(pathlib.Path(root_dir)) if root_dir is not None else None
    gate = TaxonomyGate.load(cfg_dir)
    conn = db.read_conn()
    scope = "AND w.work_id IN (SELECT value FROM json_each(?))" if work_ids is not None else ""
    works = conn.execute(
        f"""SELECT w.work_id, w.series_id, w.title, w.author, w.work_kind, w.active_edition_id, w.universe_id,
                  w.continuity_lane, e.original_filename, e.clean_sha256
           FROM works w
           LEFT JOIN editions e ON e.edition_id = w.active_edition_id
           WHERE w.deleted_at IS NULL AND COALESCE(w.is_hidden, 0) = 0 {scope}""",
        () if work_ids is None else (json.dumps(work_ids),),
    ).fetchall()
    aliases, fixed_tags = load_catalog_rules(db)
    stats = {"checked": len(works), "authors_normalized": 0, "tags_written": 0, "l0_high_conf": 0, "universe_bound": 0, "crossover_links": 0, "errors": []}
    for w in works:
        wid = str(w["work_id"])
        eid = str(w["active_edition_id"] or "")
        if apply_author_alias(db, wid, aliases, str(w["author"] or "")):
            stats["authors_normalized"] += 1
        raw_title_tags = fixed_tags.get(str(w["title"] or "").strip().casefold(), [])
        title_tags = list(dict.fromkeys((gate.normalize_one(t)[0] or str(t).strip()) for t in raw_title_tags if str(t).strip()))[:6]

        head = ""
        sha = str(w["clean_sha256"] or "")
        if sha and blobs is not None:
            try:
                if hasattr(blobs, "read_text_window"):
                    head = blobs.read_text_window(sha, head_bytes=4800, mid_bytes=2400)
                else:
                    head = blobs.read_text(sha)[:4500]
            except Exception:
                head = ""

        bound_uids: list[str] = []
        try:
            primary, crossover, bound_uids = _bind_deterministic_universe(
                db,
                w,
                body_head=head,
                root_dir=root_dir,
            )
            stats["universe_bound"] += primary
            stats["crossover_links"] += crossover
        except Exception as exc:
            stats["errors"].append({"work_id": wid, "stage": "universe_binding", "error": f"{type(exc).__name__}: {exc}"[:160]})

        if not _work_has_tags(conn, wid):
            chap_rows = conn.execute("SELECT chapter_title FROM chapters WHERE edition_id = ? ORDER BY chapter_idx ASC LIMIT 28", (eid,)).fetchall() if eid else []
            chap_titles = [str(r["chapter_title"] or "").strip() for r in chap_rows if str(r["chapter_title"] or "").strip()]

            l0 = evaluate_l0_tagging(
                str(w["original_filename"] or w["title"] or ""),
                head,
                chapter_titles=chap_titles,
                work_kind=str(w["work_kind"] or "main") or "main",
                universe_ids=bound_uids,
                max_tags=5,
                cfg_dir=cfg_dir,
            )
            tags = list(l0["tags"])
            if l0["fast_pass"]:
                stats["l0_high_conf"] += 1
            try:
                if title_tags and {"tags", "edition_spine"} & human_locked_work_fields(conn, wid):
                    title_tags = []
                auto_norm, _, _ = gate.normalize_list(tags, max_tags=5, balance_facets=True)
                merged = list(dict.fromkeys([*title_tags, *auto_norm]))[:6]
                exts.put_value(
                    "work",
                    wid,
                    "work.tags",
                    merged or ["其他"],
                    sub_key="sniffed",
                    origin_type="inferred",
                    source_layer="pipeline",
                    actor="intake_tag_rules_v27",
                    record_oplog=False,
                )
                save_work_tag_meta(
                    db,
                    exts,
                    wid,
                    {
                        "confidence": l0["confidence"],
                        "tier": "L0_sniffed" if merged else "needs_review",
                        "fast_pass_ready": l0["fast_pass"],
                        "evidence": l0["evidence"],
                    },
                )
                stats["tags_written"] += 1
            except Exception as exc:
                stats["errors"].append({"work_id": wid, "error": f"{type(exc).__name__}: {exc}"[:160]})
    return stats
