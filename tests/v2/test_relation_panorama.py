from __future__ import annotations

import json
import pathlib
import re
import tempfile
import unittest

from chuanshu.pipelines.relation_panorama import build_panorama_payload, render_panorama_page
from chuanshu.pipelines.relations import RelationPipeline
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager

REPO_WEB = pathlib.Path(__file__).resolve().parents[2] / "web"


class _FakeRelPipe:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def get_relations_payload(self, work_id: str) -> dict:
        return self.payload


class RelationPanoramaTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        (self.root / "数据").mkdir()
        self.db = Db(self.root / "chuanshu.db")
        self.wid = "work_pano_1"
        self.eid = "edition_pano_1"
        sha = "b" * 64
        with self.db.write() as conn:
            conn.execute(
                "INSERT INTO blobs (sha256, media_type, ext, byte_size, rel_path) VALUES (?,?,?,?,?)",
                (sha, "text/plain", "txt", 256, "b.txt"),
            )
            conn.execute("INSERT INTO series (series_id, name) VALUES (?, ?)", ("series_pano_1", "全景书系"))
            conn.execute(
                """INSERT INTO works (work_id, series_id, title, author, active_edition_id, logline, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    self.wid,
                    "series_pano_1",
                    "测试书（基于测试）",
                    "测试作者",
                    self.eid,
                    "用于验证全景关系前端迁移",
                    "2026-12-21T00:00:00Z",
                    "2026-12-21T00:00:00Z",
                ),
            )
            conn.execute(
                """INSERT INTO editions (edition_id, work_id, original_filename, raw_sha256, char_count, chapter_count, edition_role)
                   VALUES (?,?,?,?,?,?,?)""",
                (self.eid, self.wid, "测试书.txt", sha, 20000, 20, "spine"),
            )
            conn.execute(
                """INSERT INTO chunks (chunk_id, edition_id, chunk_idx, act_no, line_start, line_end, char_count,
                                       slice_digest, recap_title, recap_markdown, recap_state)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                ("chunk_pano_1", self.eid, 0, 1, 1, 40, 10000, "d1", "雨夜入城", "开篇。", "approved"),
            )
            conn.execute(
                """INSERT INTO chunks (chunk_id, edition_id, chunk_idx, act_no, line_start, line_end, char_count,
                                       slice_digest, recap_title, recap_markdown, recap_state)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                ("chunk_pano_2", self.eid, 1, 2, 41, 80, 10000, "d2", "古玩城初试", "再会。", "approved"),
            )
            conn.execute(
                """INSERT INTO entities (entity_id, series_id, work_id, entity_type, name, aliases_json,
                                         role_tier, first_chunk_idx, brief)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                ("ent_pano_a", "series_pano_1", self.wid, "character", "顾靖", '["穿越者"]', "protagonist", 0, ""),
            )
            conn.execute(
                """INSERT INTO entities (entity_id, series_id, work_id, entity_type, name, aliases_json,
                                         role_tier, first_chunk_idx, brief)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                ("ent_pano_b", "series_pano_1", self.wid, "character", "席老师", "[]", "supporting", 0, ""),
            )
            conn.execute(
                """INSERT INTO relations (relation_id, work_id, from_entity_id, to_entity_id, first_chunk_idx)
                   VALUES (?,?,?,?,?)""",
                ("rel_pano_1", self.wid, "ent_pano_a", "ent_pano_b", 0),
            )
            conn.execute(
                """INSERT INTO relation_phases (phase_id, relation_id, act_no, short_label, relation_kind,
                                                 direction, tags_json, tension_score, quote_ids_json)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                ("ph_pano_1", "rel_pano_1", 1, "师生", "alliance", "mutual", "[]", 0.2, '["q_pano_1"]'),
            )
            conn.execute(
                """INSERT INTO relation_phases (phase_id, relation_id, act_no, short_label, relation_kind,
                                                 direction, tags_json, tension_score, quote_ids_json)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                ("ph_pano_2", "rel_pano_1", 2, "合伙人", "alliance", "mutual", "[]", 0.5, "[]"),
            )
            conn.execute(
                """INSERT INTO quotes (quote_id, edition_id, chunk_idx, line_start, line_end, verbatim_text)
                   VALUES (?,?,?,?,?,?)""",
                ("q_pano_1", self.eid, 0, 1, 2, "顾靖在雨夜敲开了席老师的门。"),
            )
        exts = ExtensionManager(self.db)
        exts.put_value(
            target_kind="entity",
            target_id="ent_pano_a",
            ext_key="entity.dossier",
            payload={"title": "顾靖 · 阶段实证评传", "markdown": "**顾靖**（第 1 片首次登场）：带着穿越记忆的学生。"},
            sub_key="stage_bio",
            time_slice="early",
            valid_from_chunk=0,
            origin_type="fact",
            source_layer="assistant",
            quote_ids=["q_pano_1"],
            actor="writer",
            record_oplog=False,
        )
        self.rel_pipe = RelationPipeline(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_reader_panorama_hides_unread_act(self) -> None:
        exts = ExtensionManager(self.db)
        for act_no, markdown in ((1, "只在第一幕公开的人物资料"), (2, "只在第二幕公开的人物资料")):
            exts.put_value(
                "entity", "ent_pano_a", "entity.dossier", {"markdown": markdown},
                sub_key=f"stage_bio_act_{act_no}", time_slice=f"act_{act_no}",
                valid_from_chunk=act_no - 1, record_oplog=False,
            )
        html = render_panorama_page(
            self.root, REPO_WEB, self.db, self.rel_pipe, self.wid, limit_to_reading=True,
        )
        self.assertIn("师生", html)
        self.assertNotIn("古玩城初试", html)
        self.assertNotIn("合伙人", html)
        self.assertNotIn("带着穿越记忆的学生", html)
        self.assertIn("只在第一幕公开的人物资料", html)
        self.assertNotIn("只在第二幕公开的人物资料", html)
        self.assertIn("已读范围", html)
        self.assertIn(f'/panorama/{self.wid}?preview_all=1', html)
        self.assertIn(f'/#/work/{self.wid}/read', html)
        preview = render_panorama_page(
            self.root, REPO_WEB, self.db, self.rel_pipe, self.wid, limit_to_reading=True, preview_all=True,
        )
        self.assertIn("已确认全书", preview)
        self.assertIn("古玩城初试", preview)
        self.assertIn("返回已读范围", preview)
        self.assertIn("只在第二幕公开的人物资料", preview)
        def embedded_graph(page: str) -> dict:
            return json.loads(re.search(r'<script id="panorama-data"[^>]*>(.*?)</script>', page, re.S)[1])

        read_graph = embedded_graph(html)
        preview_graph = embedded_graph(preview)
        self.assertEqual(read_graph["coverage"], {"done": 1, "total": 2})
        self.assertEqual([p["label"] for p in read_graph["links"][0]["phases"]], ["师生"])
        self.assertEqual([p["label"] for p in preview_graph["links"][0]["phases"]], ["师生", "合伙人"])

    def test_missing_protagonist_keeps_relations_without_inventing_a_journey(self) -> None:
        with self.db.write() as conn:
            conn.execute("UPDATE entities SET role_tier = 'supporting' WHERE work_id = ?", (self.wid,))
        graph = build_panorama_payload(self.db, self.rel_pipe, self.wid)
        self.assertEqual(graph["protagonist_name"], "")
        self.assertEqual(graph["protagonist_journey"], [])
        self.assertEqual(len(graph["links"]), 1)

    def test_adapter_maps_current_relation_payload_to_legacy_contract(self) -> None:
        payload = build_panorama_payload(self.db, self.rel_pipe, self.wid)
        self.assertEqual(payload["book_title"], "测试书")
        self.assertEqual(payload["protagonist_name"], "顾靖")
        self.assertEqual(payload["stage_names"], ["雨夜入城", "古玩城初试"])
        self.assertEqual(payload["tier_names"], ["核心人物", "核心圈层", "外围关联"])
        self.assertEqual(payload["coverage"], {"done": 2, "total": 2})

        nodes = {n["id"]: n for n in payload["nodes"]}
        self.assertEqual(nodes["顾靖"]["short_name"], "顾靖")
        self.assertEqual(nodes["顾靖"]["aliases"], ["穿越者"])
        self.assertEqual(nodes["顾靖"]["tier"], 0)
        self.assertEqual(nodes["顾靖"]["weight"], 10)
        self.assertEqual(nodes["顾靖"]["faction"], "主角圈")
        self.assertEqual(nodes["顾靖"]["role"], "主角")
        self.assertEqual(nodes["顾靖"]["start"], 0)
        self.assertEqual(nodes["顾靖"]["dead_at"], 99)
        self.assertIn("带着穿越记忆的学生", nodes["顾靖"]["stage_bio"][0])
        self.assertEqual(nodes["席老师"]["faction"], "配角圈")
        self.assertEqual(nodes["席老师"]["stage_bio"], ["", ""])

        self.assertEqual(len(payload["links"]), 1)
        link = payload["links"][0]
        self.assertEqual({link["source"], link["target"]}, {"顾靖", "席老师"})
        self.assertEqual(len(link["phases"]), 2)
        self.assertEqual(link["phases"][0]["kind"], "ally")
        self.assertEqual(link["phases"][0]["label"], "师生")
        self.assertIn("顾靖在雨夜敲开了席老师的门。", link["phases"][0]["evidence"])
        self.assertEqual(link["phases"][1]["label"], "合伙人")

        for step in payload["protagonist_journey"]:
            for side_key in ("allies", "rivals"):
                for side in step[side_key]:
                    self.assertIn("out", side)
                    self.assertIsInstance(side["out"], bool)

    def test_adapter_maps_explicit_shura_tags_kinds_and_journey(self) -> None:
        fake_payload = {
            "protagonist": "顾靖",
            "acts": [{"act_no": 1, "name": "第1幕", "chunk_start": 0, "chunk_end": 1}],
            "nodes": [
                {"entity_id": "e1", "name": "顾靖", "role_tier": "protagonist", "faction": "核心人物谱", "first_chunk_idx": 0},
                {"entity_id": "e2", "name": "甲", "role_tier": "core", "faction": "核心人物谱", "first_chunk_idx": 0},
                {"entity_id": "e3", "name": "乙", "role_tier": "minor", "faction": "核心人物谱", "first_chunk_idx": 1},
            ],
            "edges": [
                {
                    "relation_id": "r1",
                    "from": "e1",
                    "to": "e2",
                    "phases": [
                        {
                            "act_no": 1,
                            "short_label": "恋慕",
                            "kind": "romance",
                            "direction": "forward",
                            "tags": [{"dim": "bond", "label": "爱慕", "dir": "s2t"}],
                            "tension_score": 0.9,
                            "quote_ids": ["q_pano_1"],
                            "flipped": False,
                        }
                    ],
                },
                {
                    "relation_id": "r2",
                    "from": "e1",
                    "to": "e3",
                    "phases": [
                        {
                            "act_no": 1,
                            "short_label": "情敌",
                            "kind": "rivalry",
                            "direction": "forward",
                            "tags": [],
                            "tension_score": 0.8,
                            "quote_ids": [],
                            "flipped": True,
                        }
                    ],
                },
            ],
            "shura": [
                {
                    "shura_id": "sh1",
                    "motif": "love_triangle",
                    "label": "多角情劫修罗场（顾靖 × 甲 × 乙）",
                    "score": 0.9,
                    "members": ["e1", "e2", "e3"],
                    "edges": ["r1", "r2"],
                }
            ],
            "protagonist_journey": [
                {
                    "stage_idx": 0,
                    "rank_short": "少年",
                    "rank_full": "顾靖 · 少年",
                    "event_title": "初遇",
                    "level": 2,
                    "plot_summary": "初入局。",
                    "allies": [{"name": "甲", "note": "恋人", "flipped": False}],
                    "rivals": [{"name": "乙", "note": "情敌", "flipped": True}],
                }
            ],
        }
        payload = build_panorama_payload(self.db, _FakeRelPipe(fake_payload), self.wid)
        links = {frozenset((l["source"], l["target"])): l for l in payload["links"]}
        love_link = links[frozenset(("顾靖", "甲"))]
        self.assertEqual(love_link["phases"][0]["kind"], "love")
        self.assertEqual(love_link["phases"][0]["tags"][0]["label"], "爱慕")
        self.assertIn("顾靖在雨夜敲开了席老师的门。", love_link["phases"][0]["evidence"])
        self.assertEqual(love_link["phases"][0]["shura_ids"], ["sh1"])
        rival_link = links[frozenset(("顾靖", "乙"))]
        self.assertEqual(rival_link["phases"][0]["kind"], "rival")
        self.assertTrue(rival_link["phases"][0]["flipped"])

        self.assertEqual(len(payload["shura_fields"]), 1)
        sf = payload["shura_fields"][0]
        self.assertEqual(sf["id"], "sh1")
        self.assertEqual(sf["hub"], "顾靖")
        self.assertEqual(sf["rivals"], ["甲", "乙"])
        self.assertEqual(sf["members"], ["顾靖", "甲", "乙"])
        self.assertEqual(sf["intensity"], 9)
        self.assertEqual(sf["stage"], 0)
        self.assertEqual(sf["cross_ties"], ["r1", "r2"])
        self.assertEqual(payload["protagonist_journey"][0]["allies"][0]["out"], False)
        self.assertTrue(payload["protagonist_journey"][0]["rivals"][0]["flipped"])

    def test_render_returns_legacy_visual_page_with_embedded_data(self) -> None:
        html = render_panorama_page(self.root, REPO_WEB, self.db, self.rel_pipe, self.wid)
        self.assertIn("<title>测试书", html)
        self.assertIn("分组聚落", html)
        self.assertIn("id=\"panorama-data\"", html)
        self.assertIn('"short_name": "顾靖"', html)
        self.assertIn('"book_title": "测试书"', html)
        self.assertIn("维护视图", html)
        for placeholder in ("__DATA__", "__TITLE__", "__NAV_LINKS__", "/*__TOKENS__*/", "/*__COMPONENTS__*/", "/*__FONT_FACES__*/"):
            self.assertNotIn(placeholder, html)

    def test_legacy_snapshot_takes_priority_over_live_adapter(self) -> None:
        snap_dir = self.root / "数据" / "relation_snapshots"
        snap_dir.mkdir(parents=True, exist_ok=True)
        snapshot = {
            "book_title": "旧版快照书",
            "protagonist_name": "顾靖",
            "stage_names": ["旧幕一"],
            "tier_names": ["核心人物", "核心圈层", "外围关联"],
            "nodes": [
                {
                    "id": "顾靖",
                    "short_name": "顾靖",
                    "aliases": [],
                    "faction": "主角",
                    "tier": 0,
                    "weight": 10,
                    "start": 0,
                    "dead_at": 99,
                    "role": "穿越者",
                    "stage_bio": ["旧版阶段小传"],
                }
            ],
            "links": [],
            "protagonist_journey": [],
            "coverage": {"done": 33, "total": 33, "digest": "旧快照"},
            "shura_fields": [],
        }
        (snap_dir / f"{self.wid}.json").write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        html = render_panorama_page(self.root, REPO_WEB, self.db, self.rel_pipe, self.wid)
        self.assertIn('"book_title": "旧版快照书"', html)
        self.assertIn("旧版阶段小传", html)
        self.assertNotIn("雨夜入城", html)


if __name__ == "__main__":
    unittest.main()
