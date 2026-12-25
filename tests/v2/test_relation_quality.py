from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from chuanshu.pipelines.dossier_art import DossierArtPipeline
from chuanshu.pipelines.entity_quality import is_non_person_name, is_valid_alias, resolve_canonical_name
from chuanshu.pipelines.recap_atoms import _normalize_aliases, _normalize_tags
from chuanshu.pipelines.relations import RelationPipeline
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager


class EntityQualityTests(unittest.TestCase):
    def test_rejects_objects_places_and_broken_fragments(self) -> None:
        for bad in ("古琴", "巨型鸡血石", "卫生间", "紫罗兰翡翠", "不会", "他说了"):
            self.assertTrue(is_non_person_name(bad), bad)

    def test_keeps_real_character_names(self) -> None:
        # 蒋妍叫 这类尾部误切不在这里硬拒，交给 resolve_canonical_name 归一，避免误杀真名
        for good in ("顾靖", "孙老板", "周队长", "崔玉梅", "席老师", "蒋妍叫"):
            self.assertFalse(is_non_person_name(good), good)

    def test_resolves_chopped_alias_to_full_name(self) -> None:
        known = {"邹月娥", "蒋妍", "顾靖", "母亲", "莉莉母亲"}
        self.assertEqual(resolve_canonical_name("月娥", known), "邹月娥")
        self.assertEqual(resolve_canonical_name("蒋妍一", known), "蒋妍")
        self.assertEqual(resolve_canonical_name("蒋妍叫", known), "蒋妍")
        # 泛称不参与合并，也不能把真实人物误并成更长的称谓
        self.assertEqual(resolve_canonical_name("母亲", known), "母亲")
        self.assertEqual(resolve_canonical_name("顾靖", known), "顾靖")

    def test_alias_quality_filters_pronouns_generic_and_bad_phrases(self) -> None:
        for bad in ("她", "他", "妈妈", "叔叔", "晏婉如的号码", "镜子"):
            self.assertFalse(is_valid_alias(bad, "晏婉如", None), bad)
        self.assertFalse(is_valid_alias("蒋妍", "蒋妍一", {"蒋妍", "蒋妍一"}))
        for good in ("晏老师", "小靖", "月娥", "邹姨"):
            self.assertTrue(is_valid_alias(good, "晏婉如" if "晏" in good else "邹月娥", {"邹月娥", "晏婉如"}), good)

    def test_normalize_tags_filters_to_fixed_vocabulary(self) -> None:
        raw = [
            {"dim": "亲缘", "label": "父子", "dir": "正向"},
            {"dim": "BOND", "label": "爱慕", "dir": "t→s"},
            "同盟",
            {"dim": "social", "label": "父子", "dir": "sym"},
            {"dim": "social", "label": "", "dir": "sym"},
            {"label": "同乡"},
            {"label": "恩义"},
            {"label": "第六个"},
        ]
        tags = _normalize_tags(raw)
        self.assertEqual(len(tags), 4)
        self.assertEqual(tags[0], {"dim": "kin", "label": "父子", "dir": "s2t"})
        self.assertEqual(tags[1], {"dim": "bond", "label": "爱慕", "dir": "t2s"})
        self.assertEqual(tags[2], {"dim": "social", "label": "同盟", "dir": "sym"})
        self.assertEqual(tags[3]["label"], "同乡")

    def test_normalize_tags_handles_bad_input(self) -> None:
        self.assertEqual(_normalize_tags(None), [])
        self.assertEqual(_normalize_tags("不是列表"), [])
        self.assertEqual(_normalize_tags([1, 2, None]), [])

    def test_normalize_aliases_drops_self_and_noise(self) -> None:
        aliases = _normalize_aliases(["晏老师", "顾靖", "", "  席主任 ", "过长的一个别名超过十二个字了"], "顾靖")
        self.assertEqual(aliases, ["晏老师", "席主任"])


class RelationBuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        (self.root / "数据").mkdir()
        self.db = Db(self.root / "chuanshu.db")
        self.wid, self.eid = "work_q_1", "edition_q_1"
        self.rel_pipe = RelationPipeline(self.db)
        with self.db.write() as conn:
            conn.execute(
                "INSERT INTO blobs (sha256, media_type, ext, byte_size, rel_path) VALUES (?,?,?,?,?)",
                ("c" * 64, "text/plain", "txt", 256, "c.txt"),
            )
            conn.execute("INSERT INTO series (series_id, name) VALUES (?, ?)", ("series_q_1", "质量书系"))
            conn.execute(
                """INSERT INTO works (work_id, series_id, title, author, active_edition_id, logline, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (self.wid, "series_q_1", "质量测试书", "作者", self.eid, "", "2026-12-21T00:00:00Z", "2026-12-21T00:00:00Z"),
            )
            conn.execute(
                """INSERT INTO editions (edition_id, work_id, original_filename, raw_sha256, char_count, chapter_count, edition_role)
                   VALUES (?,?,?,?,?,?,?)""",
                (self.eid, self.wid, "质量测试书.txt", "c" * 64, 20000, 20, "spine"),
            )
            for idx, act in ((0, 1), (1, 1), (2, 2), (3, 2)):
                conn.execute(
                    """INSERT INTO chunks (chunk_id, edition_id, chunk_idx, act_no, line_start, line_end, char_count,
                                           slice_digest, recap_title, recap_state)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (f"chunk_q_{idx}", self.eid, idx, act, idx * 40, idx * 40 + 40, 5000, f"d{idx}", f"第{idx}片", "approved"),
                )

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _atom(self, chunk_idx: int, category: str, subject: str, obj: str, detail: dict, sub_key: str = "") -> None:
        with self.db.write() as conn:
            conn.execute(
                """INSERT INTO chunk_atoms (atom_id, work_id, edition_id, chunk_idx, category, sub_key,
                                            subject_name, object_name, detail_json, origin_type, seq_no, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    f"atom_{chunk_idx}_{category}_{subject}",
                    self.wid,
                    self.eid,
                    chunk_idx,
                    category,
                    sub_key,
                    subject,
                    obj,
                    json.dumps(detail, ensure_ascii=False),
                    "fact",
                    chunk_idx,
                    "2026-12-21T00:00:00Z",
                ),
            )

    def test_build_drops_non_person_merges_alias_and_carries_relation_across_acts(self) -> None:
        # 幕1：顾靖与邹月娥有同盟关系；同时出现"古琴"这一物件误抽
        self._atom(0, "edge", "顾靖", "邹月娥", {"kind": "alliance", "short_label": "同伴", "act_no": 1,
                                                   "tags": [{"dim": "social", "label": "同盟", "dir": "sym"}]})
        self._atom(1, "edge", "顾靖", "古琴", {"kind": "alliance", "short_label": "把玩", "act_no": 1})
        # 幕2：两人仍共现，但没有抽到显式边 → 应产生跨幕延续
        self._atom(2, "edge", "顾靖", "邹月娥", {"kind": "alliance", "short_label": "同伴", "act_no": 2})
        self._atom(3, "visual", "顾靖", "", {"appearance": "二十岁上下"})
        # 别名碎片独立出现，应并入邹月娥
        self._atom(3, "edge", "月娥", "顾靖", {"kind": "alliance", "short_label": "同伴", "act_no": 2})

        self.rel_pipe.build_graph_from_approved_atoms(self.wid)
        conn = self.db.read_conn()
        names = {r["name"] for r in conn.execute(
            "SELECT name FROM entities WHERE work_id = ? AND entity_type = 'character'", (self.wid,)
        ).fetchall()}
        self.assertIn("顾靖", names)
        self.assertIn("邹月娥", names)
        self.assertNotIn("古琴", names)
        self.assertNotIn("月娥", names)

        payload = self.rel_pipe.get_relations_payload(self.wid)
        edge = next(e for e in payload["edges"] if len(e["phases"]) >= 1)
        tagged = [ph for ph in edge["phases"] if ph.get("tags")]
        self.assertTrue(tagged, "标签应被持久化到相位")
        self.assertEqual(tagged[0]["tags"][0]["label"], "同盟")

    def test_carry_forward_only_when_both_alive_and_co_occur(self) -> None:
        self._atom(0, "edge", "甲", "乙", {"kind": "alliance", "short_label": "同伴", "act_no": 1})
        self._atom(2, "visual", "甲", "", {"appearance": "青年"})
        self._atom(2, "visual", "乙", "", {"appearance": "中年"})
        self.rel_pipe.build_graph_from_approved_atoms(self.wid)
        payload = self.rel_pipe.get_relations_payload(self.wid)
        self.assertTrue(payload["edges"])
        inherited = [ph for e in payload["edges"] for ph in e["phases"] if ph.get("inherited")]
        self.assertTrue(inherited, "两人在下一幕仍共现时应补延续相位")
        self.assertEqual(inherited[0]["act_no"], 2)
        self.assertEqual(inherited[0]["quote_ids"], [])

    def test_payload_merges_alias_duplicates_and_drops_non_person_nodes(self) -> None:
        with self.db.write() as conn:
            for eid, name, tier in (
                ("ent_a_gu", "顾靖", "protagonist"),
                ("ent_b_jing", "靖", "supporting"),
                ("ent_c_mirror", "镜子", "supporting"),
                ("ent_d_yan", "晏婉如", "core"),
                ("ent_e_xi", "席老师", "supporting"),
                ("ent_f_wo", "我", "supporting"),
            ):
                conn.execute(
                    """INSERT INTO entities (entity_id, series_id, work_id, entity_type, name, aliases_json,
                                             role_tier, first_chunk_idx, brief)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (eid, "series_q_1", self.wid, "character", name, "[]", tier, 0, ""),
                )
            for rid, a, b, chunks, act_no in (
                ("rel_gu_yan", "ent_a_gu", "ent_d_yan", 0, 1),
                ("rel_jing_yan", "ent_b_jing", "ent_d_yan", 0, 1),
                ("rel_mirror_xi", "ent_c_mirror", "ent_e_xi", 0, 1),
                ("rel_gu_xi", "ent_a_gu", "ent_e_xi", 2, 2),
                ("rel_wo_xi", "ent_e_xi", "ent_f_wo", 2, 1),
            ):
                conn.execute(
                    "INSERT INTO relations (relation_id, work_id, from_entity_id, to_entity_id, first_chunk_idx) VALUES (?,?,?,?,?)",
                    (rid, self.wid, a, b, chunks),
                )
                conn.execute(
                    """INSERT INTO relation_phases (phase_id, relation_id, act_no, short_label, relation_kind,
                                                     direction, tags_json, tension_score, quote_ids_json)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (f"ph_{rid}", rid, act_no, "同伴", "alliance", "mutual",
                     json.dumps([{"dim": "social", "label": "同盟", "dir": "sym"}], ensure_ascii=False),
                     0.5, "[]"),
                )

        payload = self.rel_pipe.get_relations_payload(self.wid)
        nodes = {n["id"] if "id" in n else n["name"]: n for n in payload["nodes"]}
        self.assertIn("顾靖", nodes)
        self.assertNotIn("靖", nodes)
        self.assertNotIn("镜子", nodes)
        self.assertNotIn("我", nodes)
        aliases = set(nodes["顾靖"]["aliases"])
        self.assertIn("靖", aliases)
        self.assertIn("我", aliases)
        pairs = {frozenset((e["from"], e["to"])) for e in payload["edges"]}
        self.assertNotIn(frozenset(("ent_c_mirror", "ent_e_xi")), pairs)

        def find_edge(a: str, b: str) -> dict:
            return next(e for e in payload["edges"] if {e["from"], e["to"]} == {a, b})

        gu_yan_phases = find_edge("ent_a_gu", "ent_d_yan")["phases"]
        self.assertEqual(len(gu_yan_phases), 2)
        self.assertTrue(gu_yan_phases[1]["inherited"])
        self.assertEqual(len(find_edge("ent_a_gu", "ent_e_xi")["phases"]), 2)

    def test_dossier_builds_per_act_stage_bios(self) -> None:
        self._atom(0, "lore", "顾靖", "", {"detail": "在雨夜敲开席老师家门求助。"}, sub_key="人物档案与小传")
        self._atom(2, "edge", "顾靖", "邹月娥", {"kind": "alliance", "short_label": "同伴", "act_no": 2})
        self.rel_pipe.build_graph_from_approved_atoms(self.wid)
        exts = ExtensionManager(self.db)
        DossierArtPipeline(self.db, exts).build_dossiers_and_visual_specs(self.wid)

        rows = self.db.read_conn().execute(
            """SELECT v.payload_json FROM extension_values v
               JOIN entities e ON e.entity_id = v.target_id
               WHERE e.name = '顾靖' AND v.ext_key = 'entity.dossier'
                 AND v.sub_key LIKE 'stage_bio_act_%' AND v.is_active = 1
               ORDER BY v.valid_from_chunk"""
        ).fetchall()
        payloads = [json.loads(row["payload_json"]) for row in rows]
        self.assertEqual(len(payloads), 2)
        self.assertIn("雨夜敲开席老师家门", payloads[0]["markdown"])
        self.assertNotIn("承担核心叙事支点", payloads[0]["markdown"])


if __name__ == "__main__":
    unittest.main()
