from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from chuanshu.pipelines.recap_atoms import _normalize_tags
from chuanshu.pipelines.relation_panorama import build_panorama_payload
from chuanshu.pipelines.relations import RelationPipeline, upsert_canonical_relation_phase
from chuanshu.storage.db import Db


class ShuangdianRelationUpgradeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        (self.root / "数据").mkdir()
        self.db = Db(self.root / "chuanshu.db")
        self.wid = "work_sd_1"
        self.eid = "ed_sd_1"
        self.rel_pipe = RelationPipeline(self.db)
        with self.db.write() as conn:
            conn.execute(
                "INSERT INTO blobs (sha256, media_type, ext, byte_size, rel_path) VALUES (?,?,?,?,?)",
                ("d" * 64, "text/plain", "txt", 512, "d.txt"),
            )
            conn.execute("INSERT INTO series (series_id, name) VALUES (?, ?)", ("ser_sd_1", "爽点测试书系"))
            conn.execute(
                """INSERT INTO works (work_id, series_id, title, author, active_edition_id, logline, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (self.wid, "ser_sd_1", "都市伦理爽点测试", "作者", self.eid, "", "2026-12-23T00:00:00Z", "2026-12-23T00:00:00Z"),
            )
            conn.execute(
                """INSERT INTO editions (edition_id, work_id, original_filename, raw_sha256, char_count, chapter_count, edition_role)
                   VALUES (?,?,?,?,?,?,?)""",
                (self.eid, self.wid, "test.txt", "d" * 64, 30000, 30, "spine"),
            )
            for idx, act in ((0, 1), (1, 2)):
                conn.execute(
                    """INSERT INTO chunks (chunk_id, edition_id, chunk_idx, act_no, line_start, line_end, char_count,
                                           slice_digest, recap_title, recap_state)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (f"ck_sd_{idx}", self.eid, idx, act, idx * 50, idx * 50 + 50, 8000, f"dg_{idx}", f"第{idx + 1}幕脉络", "approved"),
                )
            conn.execute(
                """INSERT INTO quotes (quote_id, edition_id, chunk_idx, line_start, line_end, verbatim_text)
                   VALUES (?,?,?,?,?,?)""",
                ("q_sd_act2", self.eid, 1, 55, 56, "讲台上是严厉的宋老师和小姨，放学后却在书房偷偷牵住林辰的手。"),
            )

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_four_dim_tags_and_visibility_normalization(self) -> None:
        raw = [
            {"dim": "social", "label": "师生", "dir": "v2u", "vis": "公开"},
            {"dim": "kin", "label": "女友小姨", "dir": "t2s", "vis": "pub"},
            {"dim": "bond", "label": "地下情人", "dir": "sym", "vis": "地下"},
            {"dim": "爽点", "label": "师生禁忌", "dir": "sym", "vis": "sec"},
            {"dim": "thrill", "label": "背着正宫", "dir": "u2v", "vis": "sec"},
        ]
        tags = _normalize_tags(raw, max_tags=5)
        self.assertEqual(len(tags), 5)
        self.assertEqual(tags[0], {"dim": "social", "label": "师生", "dir": "t2s", "vis": "pub"})
        self.assertEqual(tags[2], {"dim": "bond", "label": "地下情人", "dir": "sym", "vis": "sec"})
        self.assertEqual(tags[3]["dim"], "thrill")
        self.assertEqual(tags[4], {"dim": "thrill", "label": "背着正宫", "dir": "s2t", "vis": "sec"})

    def test_public_relationships_do_not_become_a_secret_across_acts(self) -> None:
        from chuanshu.pipelines.relations import mine_shura_subgraphs

        nodes = [{"entity_id": eid, "name": eid} for eid in ("a", "b", "c")]
        edges = [
            {"relation_id": "ab", "from": "a", "to": "b", "phases": [
                {"act_no": 1, "kind": "romance", "short_label": "恋人", "tension_score": 0.9},
            ]},
            {"relation_id": "ac", "from": "a", "to": "c", "phases": [
                {"act_no": 1, "kind": "romance", "short_label": "恋人", "tension_score": 0.9},
            ]},
            {"relation_id": "bc", "from": "b", "to": "c", "phases": [
                {"act_no": 2, "kind": "master_disciple", "short_label": "师生", "tension_score": 0.5},
            ]},
        ]
        results = mine_shura_subgraphs(nodes, edges)
        self.assertFalse(any("taboo" in result["motif"] for result in results))
        self.assertFalse(any(phase.get("secret_label") for edge in edges for phase in edge["phases"]))

    def test_double_taboo_triangle_mining_and_canonical_swap_alignment(self) -> None:
        # 故意设置字典序 ent_z_mc > ent_a_aunt 以测试 canonical_pair 交换时的方向与标签翻转对齐
        with self.db.write() as conn:
            for eid, nm, tier in (
                ("ent_z_mc", "林辰", "protagonist"),
                ("ent_m_gf", "乔英子", "core"),
                ("ent_a_aunt", "宋倩", "core"),
            ):
                conn.execute(
                    """INSERT INTO entities (entity_id, series_id, work_id, entity_type, name, aliases_json,
                                             role_tier, first_chunk_idx, brief)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (eid, "ser_sd_1", self.wid, "character", nm, '["小姨"]' if nm == "宋倩" else "[]", tier, 0, ""),
                )

            # 男主 -> 同班女友：正牌恋人
            upsert_canonical_relation_phase(
                conn,
                work_id=self.wid,
                entity_a="ent_z_mc",
                entity_b="ent_m_gf",
                act_no=2,
                relation_kind="romance",
                short_label="同班正牌情侣",
                semantic_direction="forward",
                tension_score=0.82,
                tags=[
                    {"dim": "social", "label": "同学", "dir": "sym", "vis": "pub"},
                    {"dim": "bond", "label": "正牌恋人", "dir": "sym", "vis": "pub"},
                ],
                public_label="同班学霸情侣",
                dominant="u",
            )
            # 女友 -> 小姨：姨甥 + 师生（注意 tension 只有 0.55，验证跨边三角照样能识别！）
            upsert_canonical_relation_phase(
                conn,
                work_id=self.wid,
                entity_a="ent_a_aunt",
                entity_b="ent_m_gf",
                act_no=2,
                relation_kind="kinship",
                short_label="亲小姨兼老师",
                semantic_direction="forward",
                tension_score=0.55,
                tags=[
                    {"dim": "kin", "label": "姨甥", "dir": "s2t", "vis": "pub"},
                    {"dim": "social", "label": "师生", "dir": "s2t", "vis": "pub"},
                ],
            )
            # 男主 -> 小姨：第1幕普通师生，第2幕升级为地下情人
            upsert_canonical_relation_phase(
                conn,
                work_id=self.wid,
                entity_a="ent_z_mc",
                entity_b="ent_a_aunt",
                act_no=1,
                relation_kind="master_disciple",
                short_label="高冷严师",
                semantic_direction="reverse",
                tension_score=0.60,
                tags=[{"dim": "social", "label": "师生", "dir": "t2s", "vis": "pub"}],
            )
            upsert_canonical_relation_phase(
                conn,
                work_id=self.wid,
                entity_a="ent_z_mc",
                entity_b="ent_a_aunt",
                act_no=2,
                relation_kind="romance",
                short_label="明严师小姨·暗地下情人",
                semantic_direction="forward",
                tension_score=0.96,
                quote_ids=["q_sd_act2"],
                tags=[
                    {"dim": "social", "label": "师生", "dir": "t2s", "vis": "pub"},
                    {"dim": "bond", "label": "地下情人", "dir": "sym", "vis": "sec"},
                ],
                public_label="班主任·女友小姨",
                secret_label="地下情人",
                dominant="u",
            )

        payload = self.rel_pipe.get_relations_payload(self.wid)
        self.assertEqual(payload["recommended_view"], "thrill")
        self.assertIn("q_sd_act2", payload["quote_meta"])
        self.assertEqual(payload["quote_meta"]["q_sd_act2"]["chunk_idx"], 1)

        # 验证 canonical swap 后（from=ent_a_aunt, to=ent_z_mc），dominant="u"(林辰) 被准确翻转为 "to"
        edge_mc_aunt = next(e for e in payload["edges"] if {e["from"], e["to"]} == {"ent_z_mc", "ent_a_aunt"})
        ph2 = next(p for p in edge_mc_aunt["phases"] if p["act_no"] == 2 and p["kind"] == "romance")
        self.assertEqual(edge_mc_aunt["from"], "ent_a_aunt")
        self.assertEqual(edge_mc_aunt["to"], "ent_z_mc")
        self.assertEqual(ph2["dominant"], "to")
        self.assertEqual(ph2["tension"], "taboo")
        self.assertEqual(ph2["public_label"], "班主任·女友小姨")
        self.assertEqual(ph2["secret_label"], "地下情人")
        self.assertTrue(ph2["flipped"])

        thrill_labels = {t["label"] for t in ph2["tags"] if t["dim"] == "thrill"}
        self.assertTrue({"师生禁忌", "长辈背德", "背着正宫"} <= thrill_labels)

        # 验证跨边合成出 double_taboo_triangle 双重背德修罗场
        motifs = {s["motif"] for s in payload["shura"]}
        self.assertIn("double_taboo_triangle", motifs)
        dt_shura = next(s for s in payload["shura"] if s["motif"] == "double_taboo_triangle")
        self.assertTrue(dt_shura["inferred"])
        self.assertIn("q_sd_act2", dt_shura["quote_ids"])

        # 验证全景适配层也拿到了 tension="taboo" 与 dim="thrill" 标签
        pano = build_panorama_payload(self.db, self.rel_pipe, self.wid)
        aunt_link = next(l for l in pano["links"] if {l["source"], l["target"]} == {"林辰", "宋倩"})
        self.assertEqual(aunt_link["phases"][1]["tension"], "taboo")
        self.assertTrue(any(t["dim"] == "thrill" for t in aunt_link["phases"][1]["tags"]))


if __name__ == "__main__":
    unittest.main()
