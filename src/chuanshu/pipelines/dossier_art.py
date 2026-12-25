"""02_处理管线.md §九～§十 & 04 §六：人物时期档案、四步去修辞视觉规格与 11 槽生图前置校验."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..ids import new_id
from ..server.validators import clean_person_name
from ..storage.db import Db, utc_now_iso
from ..storage.extensions import ExtensionManager
from ..storage.oplog import write_with_snapshot

ACTIVE_11_SLOTS = (
    "theme",
    "act1",
    "act2",
    "act3",
    "portrait",
    "slot01",
    "slot02",
    "slot03",
    "slot04",
    "slot05",
    "slot06",
)

DEACTIVATED_4_WORLD_SLOTS = frozenset({"layer_far", "layer_mid", "layer_near", "world_portrait"})


class DossierArtPipeline:
    def __init__(self, db: Db, exts: ExtensionManager) -> None:
        self.db = db
        self.exts = exts

    def build_dossiers_and_visual_specs(self, work_id: str) -> dict[str, Any]:
        """从已确认片的 chunk_atoms(lore/visual) 聚合并写入 entity.dossier 与 entity.visual_spec（保护 human 层 AC-04）."""
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if not w:
            raise KeyError(f"未找到作品: {work_id}")

        approved = conn.execute(
            "SELECT chunk_idx FROM chunks WHERE edition_id = ? AND recap_state = 'approved'",
            (w["active_edition_id"],),
        ).fetchall()
        if not approved:
            raise RuntimeError("recap_not_approved")
        app_set = [int(r["chunk_idx"]) for r in approved]
        marks = ",".join("?" for _ in app_set)

        chars = conn.execute(
            "SELECT * FROM entities WHERE work_id = ? AND entity_type = 'character' ORDER BY first_chunk_idx ASC",
            (work_id,),
        ).fetchall()

        # 幕边界与关系伙伴预取：让每个人物小传按幕落到真实素材，而不是一句通用占位
        act_bounds: dict[int, tuple[int, int]] = {}
        for cr in conn.execute(
            "SELECT chunk_idx, act_no FROM chunks WHERE edition_id = ? ORDER BY chunk_idx ASC",
            (w["active_edition_id"],),
        ).fetchall():
            ano, ci = int(cr["act_no"]), int(cr["chunk_idx"])
            if ano in act_bounds:
                act_bounds[ano] = (act_bounds[ano][0], ci)
            else:
                act_bounds[ano] = (ci, ci)
        act_order = sorted(act_bounds)

        def _act_of(chunk_idx_val: int) -> int:
            for ano in act_order:
                s_idx, e_idx = act_bounds[ano]
                if s_idx <= chunk_idx_val <= e_idx:
                    return ano
            return act_order[0] if act_order else 1

        name_by_eid = {r["entity_id"]: r["name"] for r in chars}
        partners_by_act: dict[tuple[str, int], list[tuple[str, str]]] = {}
        for pr in conn.execute(
            """SELECT r.from_entity_id AS f, r.to_entity_id AS t, p.act_no AS a, p.short_label AS l
               FROM relations r JOIN relation_phases p ON p.relation_id = r.relation_id
               WHERE r.work_id = ?""",
            (work_id,),
        ).fetchall():
            f_eid, t_eid, act_no = pr["f"], pr["t"], int(pr["a"])
            label = str(pr["l"] or "").strip()
            for me, other in ((f_eid, t_eid), (t_eid, f_eid)):
                partners_by_act.setdefault((me, act_no), []).append((name_by_eid.get(other, other), label))

        built = 0
        appearance_by_entity: dict[str, str] = {}
        faction_by_entity: dict[str, str] = {}
        for ch_ent in chars:
            eid = ch_ent["entity_id"]
            nm = ch_ent["name"]
            first_idx = int(ch_ent["first_chunk_idx"])

            atoms = conn.execute(
                f"""SELECT * FROM chunk_atoms
                    WHERE work_id = ? AND edition_id = ? AND subject_name = ? AND chunk_idx IN ({marks})
                    ORDER BY chunk_idx ASC""",
                [work_id, w["active_edition_id"], nm, *app_set],
            ).fetchall()

            q_ids = [a["quote_id"] for a in atoms if a["quote_id"]]
            lore_by_act: dict[int, list[str]] = {}
            lore_notes: list[str] = []
            vis_notes: list[tuple[str, str]] = []
            char_factions: list[str] = []
            for a in atoms:
                try:
                    a_det = json.loads(a["detail_json"] or "{}")
                except ValueError:
                    a_det = {}
                if a["category"] == "lore":
                    detail_txt = str(a_det.get("detail") or "").strip()
                    fac_txt = str(a_det.get("faction") or "").strip()
                    if fac_txt:
                        char_factions.append(fac_txt)
                    if detail_txt:
                        lore_notes.append(detail_txt)
                        lore_by_act.setdefault(_act_of(int(a["chunk_idx"])), []).append(detail_txt)
                elif a["category"] == "visual" and a["origin_type"] == "fact" and a["quote_id"]:
                    note = str(a_det.get("appearance") or "").strip()
                    if note:
                        vis_notes.append((note, a["quote_id"]))

            # 逐幕小传：优先本幕人物素材，其次本幕关系事实，都无则留空（前端显示“暂无本幕记录”）
            stage_bios: list[str] = []
            for ano in act_order:
                act_lore = lore_by_act.get(ano) or []
                if act_lore:
                    stage_bios.append(" ".join(act_lore)[:200])
                    continue
                partners = partners_by_act.get((eid, ano)) or []
                if partners:
                    uniq: list[str] = []
                    for p_name, p_label in partners:
                        seg = f"{p_name}（{p_label}）" if p_label else str(p_name)
                        if seg not in uniq:
                            uniq.append(seg)
                    stage_bios.append(("本幕与 " + "、".join(uniq[:4]) + " 保持往来。")[:200])
                else:
                    stage_bios.append("")

            if char_factions:
                faction_by_entity[eid] = char_factions[-1]
            self.exts.put_value(
                target_kind="entity",
                target_id=eid,
                ext_key="entity.dossier",
                payload={"title": f"{nm} · 初登场档案", "markdown": f"{nm}在第 {first_idx + 1} 片出场。"},
                sub_key="stage_bio",
                time_slice="early",
                valid_from_chunk=first_idx,
                origin_type="fact" if q_ids else "inferred",
                source_layer="assistant",
                quote_ids=[],
                actor="writer",
                record_oplog=False,
            )
            for act_no, bio in zip(act_order, stage_bios):
                if not bio:
                    continue
                self.exts.put_value(
                    target_kind="entity", target_id=eid, ext_key="entity.dossier",
                    payload={"title": f"{nm} · 第 {act_no} 幕", "markdown": bio, "stage_bios": [bio]},
                    sub_key=f"stage_bio_act_{act_no}", time_slice=f"act_{act_no}",
                    valid_from_chunk=act_bounds[act_no][1], origin_type="inferred",
                    source_layer="assistant", actor="writer", record_oplog=False,
                )

            # 只抽取角色外貌描述文字并落表（appearance_text），生图阶段已冻结，
            # 未来独立生图消费者直接读取 character_masters.appearance_json / visual_spec 即可。
            appearance_fact, appearance_quote = vis_notes[0] if vis_notes else ("", "")
            appearance_by_entity[eid] = appearance_fact
            self.exts.put_value(
                target_kind="entity",
                target_id=eid,
                ext_key="entity.visual_spec",
                payload={
                    "appearance_text": appearance_fact,
                    "appearance_fact": appearance_fact,
                },
                sub_key="default",
                time_slice="early",
                valid_from_chunk=first_idx,
                origin_type="fact" if appearance_quote else "inferred",
                source_layer="assistant",
                quote_ids=[appearance_quote] if appearance_quote else [],
                actor="writer",
                record_oplog=False,
            )
            built += 1

        masters_synced = self._sync_character_masters(work_id, appearance_by_entity, faction_by_entity)
        return {"work_id": work_id, "characters_built": built, "character_masters": masters_synced}

    def _sync_character_masters(self, work_id: str, appearance_by_entity: dict[str, str] | None = None, faction_by_entity: dict[str, str] | None = None) -> int:
        appearance_by_entity = appearance_by_entity or {}
        faction_by_entity = faction_by_entity or {}
        """按主宇宙+联动次宇宙匹配角色主档；原著正传锁基准，同人只写作品局部角色。"""
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if not w:
            return 0
        series = conn.execute("SELECT * FROM series WHERE series_id = ?", (w["series_id"],)).fetchone()
        now = utc_now_iso()
        synced = 0
        with self.db.write() as wconn:
            universe_id = w["universe_id"] or (series["canonical_universe_id"] if series else None)
            universe_row = None
            if universe_id:
                universe_row = wconn.execute("SELECT * FROM universes WHERE universe_id = ?", (universe_id,)).fetchone()
            if universe_row is None and w["series_id"]:
                universe_row = wconn.execute(
                    "SELECT * FROM universes WHERE series_id = ? ORDER BY created_at ASC LIMIT 1",
                    (w["series_id"],),
                ).fetchone()
                if universe_row is not None:
                    universe_id = universe_row["universe_id"]
            if universe_row is None:
                from .universes import shared_universe_for_series

                w_kind_early = str(w["work_kind"] or "main")
                w_lane_early = str(w["continuity_lane"] or "canonical")
                is_fanwork_early = w_kind_early in ("fanwork", "rewrite", "reskin") or w_lane_early == "parallel"
                is_series_main = w_kind_early == "main" and (
                    series is None or not series["main_work_id"] or str(series["main_work_id"]) == work_id
                )
                if (not is_fanwork_early) and is_series_main:
                    uid_canon = "uni_canon_" + hashlib.sha256(str(w["series_id"] or work_id).encode("utf-8")).hexdigest()[:12]
                    u_name = (str(series["name"] if series else w["title"]).removesuffix("书系") or str(w["title"])) + "宇宙"
                    wconn.execute(
                        """INSERT OR IGNORE INTO universes
                           (universe_id, name, aliases_json, canonical_work_id, canonical_edition_id, series_id, status, confidence, locked, created_by, created_at, updated_at)
                           VALUES (?, ?, '[]', ?, ?, ?, 'canonical', 1.0, 1, 'canonical_series_main', ?, ?)""",
                        (uid_canon, u_name, work_id, w["active_edition_id"], w["series_id"], now, now),
                    )
                    universe_row = wconn.execute("SELECT * FROM universes WHERE universe_id = ?", (uid_canon,)).fetchone()
                    universe_id = uid_canon
                else:
                    shared = shared_universe_for_series(wconn, str(w["series_id"] or work_id), (series["name"] if series else f"{w['title']}书系"))
                    universe_id = str(shared["universe_id"])
                    universe_row = shared
            wconn.execute(
                "INSERT OR IGNORE INTO work_universes (work_id, universe_id, role) VALUES (?, ?, 'primary')",
                (work_id, universe_id),
            )
            wconn.execute(
                "UPDATE works SET universe_id = ? WHERE work_id = ? AND COALESCE(universe_id, '') = ''",
                (universe_id, work_id),
            )
            if w["series_id"]:
                wconn.execute(
                    "UPDATE series SET canonical_universe_id = ? WHERE series_id = ? AND (canonical_universe_id IS NULL OR canonical_universe_id = '')",
                    (universe_id, w["series_id"]),
                )
                wconn.execute(
                    "UPDATE works SET universe_id = ? WHERE series_id = ? AND (universe_id IS NULL OR universe_id = '')",
                    (universe_id, w["series_id"]),
                )

            chars = wconn.execute(
                "SELECT * FROM entities WHERE work_id = ? AND entity_type = 'character'",
                (work_id,),
            ).fetchall()
            universe_ids = [str(universe_id)] + [
                str(r["universe_id"])
                for r in wconn.execute(
                    "SELECT universe_id FROM work_universes WHERE work_id = ? AND role = 'crossover' ORDER BY universe_id",
                    (work_id,),
                ).fetchall()
                if str(r["universe_id"]) != str(universe_id)
            ]
            placeholders = ",".join("?" for _ in universe_ids)
            existing_masters = wconn.execute(
                f"SELECT * FROM character_masters WHERE universe_id IN ({placeholders}) ORDER BY CASE WHEN universe_id = ? THEN 0 ELSE 1 END, canonical_name",
                [*universe_ids, universe_id],
            ).fetchall()
            masters = [dict(m) for m in existing_masters]
            canonical_by_universe = {
                str(r["universe_id"]): str(r["canonical_work_id"] or "")
                for r in wconn.execute(
                    f"SELECT universe_id, canonical_work_id FROM universes WHERE universe_id IN ({placeholders})",
                    universe_ids,
                ).fetchall()
            }
            work_kind = str(w["work_kind"] or "main")
            work_lane = str(w["continuity_lane"] or "canonical")
            fanwork_like = work_kind in ("fanwork", "rewrite", "reskin") or work_lane == "parallel"
            for ch in chars:
                name = str(ch["name"] or "").strip()
                if not name:
                    continue
                appearance_text = str(appearance_by_entity.get(ch["entity_id"], "") or "").strip()
                appearance_json_txt = json.dumps({"appearance_text": appearance_text}, ensure_ascii=False) if appearance_text else "{}"
                try:
                    aliases = [str(a) for a in json.loads(ch["aliases_json"] or "[]") if str(a).strip()]
                except ValueError:
                    aliases = []
                match = None
                for m in masters:
                    m_aliases = []
                    try:
                        m_aliases = [str(a) for a in json.loads(m.get("aliases_json") or "[]")]
                    except ValueError:
                        pass
                    if name == m["canonical_name"] or name in m_aliases or any(a == m["canonical_name"] or a in m_aliases for a in aliases):
                        match = m
                        break
                master_universe_id = str((match or {}).get("universe_id") or universe_id)
                owner_canonical = canonical_by_universe.get(master_universe_id, "")
                # 主档写入锁：只有宇宙 canonical 正传（且非无主共享宇宙）可以新增/改写 character_masters；
                # 同人/穿越/魔改/crossover 一律只写 work_characters。
                can_write_master = (not fanwork_like) and bool(owner_canonical) and owner_canonical == work_id
                master_id = str(match["master_id"]) if match else None
                if match is None and can_write_master:
                    master_id = "cm_" + hashlib.sha256(f"{universe_id}|{name}".encode()).hexdigest()[:14]
                    wconn.execute(
                        """INSERT OR REPLACE INTO character_masters
                           (master_id, universe_id, canonical_name, aliases_json, base_profile, appearance_json, appearance_asset_sha, source_work_id, status, locked_fields_json, created_at, updated_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            master_id,
                            universe_id,
                            name,
                            json.dumps(aliases, ensure_ascii=False),
                            str(ch["brief"] or ""),
                            appearance_json_txt,
                            None,
                            work_id,
                            "canonical",
                            '["base_profile"]',
                            now,
                            now,
                        ),
                    )
                    match = {
                        "master_id": master_id,
                        "canonical_name": name,
                        "aliases_json": json.dumps(aliases, ensure_ascii=False),
                        "universe_id": universe_id,
                    }
                    masters.append(match)
                elif match is not None and can_write_master:
                    try:
                        m_aliases = [str(a) for a in json.loads(match.get("aliases_json") or "[]")]
                    except ValueError:
                        m_aliases = []
                    merged = list(m_aliases)
                    for a in [*aliases, name]:
                        if a and a != match["canonical_name"] and a not in merged:
                            merged.append(a)
                    match["aliases_json"] = json.dumps(merged, ensure_ascii=False)
                    # 原著正传刷新并锁住基准人设
                    wconn.execute(
                        """UPDATE character_masters SET aliases_json = ?, base_profile = ?, appearance_json = ?, source_work_id = ?,
                           status = 'canonical', locked_fields_json = '["base_profile"]', updated_at = ? WHERE master_id = ?""",
                        (match["aliases_json"], str(ch["brief"] or ""), appearance_json_txt, work_id, now, master_id),
                    )

                book_identity = "原著正传" if can_write_master else ("同人本书" if fanwork_like else f"本书（{work_kind}）")
                canon_deviation = "同人魔改：仅记录本书设定，不改写原著主档" if (fanwork_like or not can_write_master) else ""
                wc_id = "wc_" + hashlib.sha256(f"{work_id}|{master_id}|{name}".encode()).hexdigest()[:16]
                wconn.execute(
                    """INSERT OR REPLACE INTO work_characters
                       (id, work_id, master_id, local_name, local_aliases_json, role_tier, appearance_override_json,
                        first_chunk_idx, last_chunk_idx, status, created_at, book_identity, faction, appearance_text, canon_deviation)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        wc_id,
                        work_id,
                        master_id,
                        name,
                        json.dumps(aliases, ensure_ascii=False),
                        str(ch["role_tier"] or "supporting"),
                        appearance_json_txt,
                        ch["first_chunk_idx"],
                        None,
                        "provisional",
                        now,
                        book_identity,
                        str(faction_by_entity.get(ch["entity_id"], "") or ""),
                        appearance_text,
                        canon_deviation,
                    ),
                )
                wconn.execute(
                    "UPDATE entities SET master_id = ?, scope = 'work' WHERE entity_id = ?",
                    (match["master_id"] if isinstance(match, dict) and "master_id" in match else master_id, ch["entity_id"]),
                )
                synced += 1
        return synced

    def add_manual_persons(self, work_id: str, names: list[str]) -> list[dict[str, Any]]:
        w = self.db.read_conn().execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if not w:
            raise KeyError(f"未找到作品: {work_id}")
        created: list[dict[str, Any]] = []
        with self.db.write() as conn:
            seen_batch: set[str] = set()
            for raw_nm in names[:20]:
                nm = clean_person_name(raw_nm)
                if not nm or nm in seen_batch:
                    continue
                seen_batch.add(nm)
                exists = conn.execute(
                    "SELECT * FROM entities WHERE work_id = ? AND entity_type = 'character' AND name = ?",
                    (work_id, nm),
                ).fetchone()
                if exists:
                    created.append(dict(exists))
                    continue
                eid = new_id("ent")
                write_with_snapshot(
                    conn,
                    actor="user",
                    action_type="add_person",
                    summary=f"手动添加角色《{nm}》",
                    changes=[
                        {
                            "table": "entities",
                            "op": "insert",
                            "pk": {"entity_id": eid},
                            "values": {
                                "series_id": w["series_id"],
                                "work_id": work_id,
                                "shell_id": None,
                                "continuity_lane": w["continuity_lane"],
                                "entity_type": "character",
                                "name": nm,
                                "aliases_json": "[]",
                                "role_tier": "supporting",
                                "first_chunk_idx": 0,
                                "primary_image_sha": None,
                                "brief": f"由读者手动增补入《{w['title']}》人物名册。",
                                "source_layer": "human",
                                "updated_at": utc_now_iso(),
                            },
                        }
                    ],
                )
                created.append({"entity_id": eid, "name": nm, "role_tier": "supporting", "first_chunk_idx": 0})
        return created

    def validate_slots_and_plan_art_tasks(
        self,
        work_id: str,
        entity_id: str | None,
        slots: list[str],
        regenerate_spec: bool = False,
    ) -> dict[str, Any]:
        """04 §6.6：过滤已停用 4 槽；若缺 visual_spec，先排 resource='llm' 前置设定任务再排 resource='comfy' 生图任务."""
        valid_slots = [s for s in slots if s in ACTIVE_11_SLOTS and s not in DEACTIVATED_4_WORLD_SLOTS]
        if not valid_slots:
            raise ValueError("未指定有效的 11 槽画面槽位（世界剧场旧 4 槽已停用）")

        target_id = entity_id or work_id
        target_kind = "entity" if entity_id else "work"
        has_spec = bool(self.exts.get_effective_values(target_kind, target_id, "entity.visual_spec"))
        needs_llm_prereq = regenerate_spec or not has_spec
        return {
            "valid_slots": valid_slots,
            "needs_llm_prereq": needs_llm_prereq,
            "target_kind": target_kind,
            "target_id": target_id,
        }
