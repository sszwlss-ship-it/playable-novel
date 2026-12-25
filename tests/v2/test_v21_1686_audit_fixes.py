"""Regression tests for Chuanshu Smart v2.1 audit fixes across the 1,686-book test library."""
from __future__ import annotations

import json
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from chuanshu.assistant.attention import build_attention_summary
from chuanshu.assistant.engine import AssistantEngine
from chuanshu.llm.driver import LocalLLMDriver
from chuanshu.pipelines.flow_v2_pipeline import _display_title, ingest_files_with_flow_v2
from chuanshu.pipelines.prerecap_prepare import prepare_prerecap_metadata
from chuanshu.pipelines.raw_file_ledger import clean_title_stem, parse_raw_filename_meta
from chuanshu.pipelines.raw_title_grouping import group_raw_titles
from chuanshu.pipelines.tagging import run_work_tagging
from chuanshu.pipelines.text_products import build_six_products, update_text_products
from chuanshu.pipelines.universes import list_universes, match_universes_by_occurrence
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import EventHub, TaskScheduler
from chuanshu.text.tag_sniffer import sniff_webnovel_tags


class _ComfyStub:
    def free_vram(self) -> bool:
        return True


def _repo_root() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[2]


def _make_novel(chapters: list[tuple[int, str, str]]) -> str:
    parts = []
    for no, title, body in chapters:
        parts.append(f"第{no}章 {title}\n{body}\n")
    return "\n".join(parts)


class TestV21Audit1686Fixes(unittest.TestCase):
    def test_title_stem_and_display_title_1686_traps(self) -> None:
        pairs = [
            ("综影：开局胜天半子，我一路狂飙 作者：康巴汉子.txt", "综影：开局胜天半子，我一路狂飙1-218.txt", "综影：开局胜天半子，我一路狂飙281-516.txt"),
            ("四合院：易中海是个好人1-441.txt", "四合院：易中海是个好人1-441(1).txt"),
            ("港片：从靓坤开始制霸全球1-338.txt", "港片：从靓坤开始制霸全球1-338（完结）.txt"),
            ("四合院：开局退婚秦淮茹1-293.txt", "四合院：开局退婚秦淮茹1-293『灵珑』.txt"),
            ("大唐：从寇仲开始崛起诸天！1-234.txt", "大唐：从寇仲开始崛起诸天！207.txt"),
            ("三国：开局截胡大乔小乔1－342.txt", "三国：开局截胡大乔小乔(1-1072).txt"),
        ]
        for group in pairs:
            stems = {clean_title_stem(fn) for fn in group}
            self.assertEqual(len(stems), 1, f"Expected identical stem for {group}, got {stems}")

        meta1 = parse_raw_filename_meta("[附带番外]扶贫公主（夜笑）.txt")
        self.assertEqual(meta1["display_title"], "扶贫公主")
        self.assertEqual(meta1["author"], "夜笑")
        self.assertTrue(meta1["has_attached_extra"])

        meta2 = parse_raw_filename_meta("综影：开局胜天半子，我一路狂飙 作者：康巴汉子.txt")
        self.assertEqual(_display_title("综影：开局胜天半子，我一路狂飙 作者：康巴汉子.txt"), "综影：开局胜天半子，我一路狂飙")
        self.assertEqual(meta2["author"], "康巴汉子")

        self.assertIn("1980", _display_title("重回1980.txt"))
        self.assertEqual(_display_title("101.xxx.txt"), "101.xxx")
        self.assertEqual(_display_title("天.蚕.txt"), "天.蚕")
        self.assertEqual(_display_title("【星海】漫游.txt"), "【星海】漫游")
        self.assertEqual(clean_title_stem("修改命运.txt"), "修改命运")

    def test_stem_aware_batching_prevents_200_boundary_split(self) -> None:
        entries = [f"AAA测试作品{idx:04d}_1-100.txt" for idx in range(198)]
        entries.extend([
            "综影：开局胜天半子，我一路狂飙 作者：康巴汉子.txt",
            "综影：开局胜天半子，我一路狂飙1-218.txt",
            "综影：开局胜天半子，我一路狂飙281-516.txt",
        ])
        entries.extend([f"ZZZ尾部作品{idx:04d}.txt" for idx in range(201, 205)])

        def fake_grouping_llm(messages, **_kwargs):
            payload = json.loads(messages[1]["content"])
            hit_ids = [it["id"] for it in payload.get("files", []) if "开局胜天半子" in json.dumps(it, ensure_ascii=False)]
            groups = [{"ids": hit_ids, "reason": "同书跨段版本"}] if len(hit_ids) >= 2 else []
            return json.dumps({"groups": groups, "authors": []}, ensure_ascii=False), {"duration_ms": 1}

        class _StubGroupingLLM:
            generate_text = staticmethod(fake_grouping_llm)

        res = group_raw_titles(entries, llm=_StubGroupingLLM(), batch_size=200)
        target_groups = [
            g for g in res["groups"]
            if any("开局胜天半子" in fn for fn in g["raw_names"])
        ]
        self.assertEqual(len(target_groups), 1)
        self.assertEqual(len(target_groups[0]["raw_names"]), 3)

    def test_orphan_fragment_single_waiting_base_and_base_promotion(self) -> None:
        root = _repo_root()
        with tempfile.TemporaryDirectory() as td:
            tpath = pathlib.Path(td)
            (tpath / "数据").mkdir()
            db = Db(tpath / "test.db")
            blobs = BlobStore(db, tpath / "数据")
            exts = ExtensionManager(db)
            try:
                frag_chaps = [(no, f"中段风云{no}", f"这是第{no}章的完整正文内容。" * 25) for no in range(281, 291)]
                frag_bytes = _make_novel(frag_chaps).encode("utf-8")

                ingest_files_with_flow_v2(
                    db,
                    blobs,
                    None,
                    [("综影：开局胜天半子，我一路狂飙281-290.txt", frag_bytes)],
                    root_dir=root,
                    exts=exts,
                    use_llm=False,
                )
                all_works = db.read_conn().execute("SELECT work_id, is_hidden, group_status FROM works WHERE deleted_at IS NULL").fetchall()
                self.assertEqual(len(all_works), 1)
                self.assertEqual(int(all_works[0]["is_hidden"]), 1)
                self.assertEqual(all_works[0]["group_status"], "waiting_base")

                att = build_attention_summary(db)
                self.assertGreaterEqual(att["waiting_base_works"], 1)

                base_chaps = [(no, f"开局狂飙{no}" if no < 281 else f"中段风云{no}", f"这是第{no}章的完整正文内容。" * 25) for no in range(1, 286)]
                base_bytes = _make_novel(base_chaps).encode("utf-8")

                ingest_files_with_flow_v2(
                    db,
                    blobs,
                    None,
                    [("综影：开局胜天半子，我一路狂飙1-285.txt", base_bytes)],
                    root_dir=root,
                    exts=exts,
                    use_llm=False,
                )
                visible_works = db.read_conn().execute(
                    "SELECT work_id, title FROM works WHERE deleted_at IS NULL AND COALESCE(is_hidden, 0) = 0"
                ).fetchall()
                self.assertEqual(len(visible_works), 1)
                waiting_groups = db.read_conn().execute(
                    "SELECT COUNT(*) AS c FROM work_groups WHERE status = 'waiting_base'"
                ).fetchone()["c"]
                self.assertEqual(int(waiting_groups), 0)
                merged_chaps = db.read_conn().execute(
                    "SELECT COUNT(*) AS c FROM chapters WHERE edition_id = (SELECT active_edition_id FROM works WHERE work_id = ?)",
                    (visible_works[0]["work_id"],),
                ).fetchone()["c"]
                self.assertEqual(int(merged_chaps), 290)
            finally:
                db.close()

    def test_expanded_universes_and_non_polluting_tag_stage(self) -> None:
        root = _repo_root()
        unis = list_universes(root)
        self.assertGreaterEqual(len(unis), 40)

        hits = match_universes_by_occurrence(["盗墓：从九叔弟子开始探秘鲁王宫", "", "林九与张起灵在古墓相遇"], root)
        hit_ids = [u["universe_id"] for u in hits]
        self.assertIn("uni_daomu", hit_ids)
        self.assertIn("uni_jiushu", hit_ids)

        tags_sim, _ch = sniff_webnovel_tags("都市精灵：我的人生模拟器不对劲了", "训练家开启宝可梦模拟面板")
        self.assertTrue(any(t in tags_sim for t in ("模拟器", "精灵宝可梦", "系统流")), f"Got {tags_sim}")
        self.assertNotIn("穿越重生", tags_sim)

        with tempfile.TemporaryDirectory() as td:
            tpath = pathlib.Path(td)
            (tpath / "数据").mkdir()
            db = Db(tpath / "test.db")
            blobs = BlobStore(db, tpath / "数据")
            exts = ExtensionManager(db)
            llm = LocalLLMDriver(db, active_model="qwen4_35b", root_dir=root)
            hub = EventHub()
            sched = TaskScheduler(db, blobs, exts, llm, _ComfyStub(), root, hub)
            try:
                chaps = [(no, f"古墓惊魂{no}", f"吴邪与张起灵走入七星鲁王宫第{no}层密室，青铜棺椁寒气森森。" * 30) for no in range(1, 10)]
                b1 = _make_novel(chaps).encode("utf-8")
                with patch.dict(os.environ, {"CHUANSHU_DATA_DIR": str(tpath / "数据")}):
                    ingest_files_with_flow_v2(
                        db, blobs, None, [("盗墓：七星鲁王宫秘录 作者：测试作者.txt", b1)], root_dir=root, exts=exts, use_llm=False
                    )
                wrow0 = db.read_conn().execute("SELECT work_id, active_edition_id FROM works WHERE COALESCE(is_hidden,0)=0 LIMIT 1").fetchone()
                wid, eid0 = wrow0["work_id"], wrow0["active_edition_id"]

                prepare_prerecap_metadata(db, blobs, exts, root_dir=root)
                self.assertTrue(sched._work_needs_stage_wave(wid, eid0, "tag"), "Sniffed tags must NOT skip Qwen4-35B tag stage")

                run_work_tagging(db, blobs, exts, llm, wid, root / "配置")
                self.assertFalse(sched._work_needs_stage_wave(wid, eid0, "tag"))
            finally:
                db.close()

    def test_quote_anchored_chapter_coords_and_cognition_products(self) -> None:
        root = _repo_root()
        with tempfile.TemporaryDirectory() as td:
            tpath = pathlib.Path(td)
            (tpath / "数据").mkdir()
            db = Db(tpath / "test.db")
            blobs = BlobStore(db, tpath / "数据")
            exts = ExtensionManager(db)
            llm = LocalLLMDriver(db, active_model="qwen4_35b", root_dir=root)
            hub = EventHub()
            sched = TaskScheduler(db, blobs, exts, llm, _ComfyStub(), root, hub)
            engine = AssistantEngine(db, exts, llm, sched, hub, blobs=blobs)
            try:
                chaps = [
                    (no, f"四合院风云{no}", f"何雨柱在轧钢厂第{no}回交锋，易中海与许大茂各怀心思。" * 30)
                    for no in range(1, 11)
                ]
                b1 = _make_novel(chaps).encode("utf-8")
                with patch.dict(os.environ, {"CHUANSHU_DATA_DIR": str(tpath / "数据")}):
                    ingest_files_with_flow_v2(
                        db, blobs, None, [("四合院：食堂掌勺人 作者：测试员.txt", b1)], root_dir=root, exts=exts, use_llm=False
                    )
                wrow = db.read_conn().execute("SELECT work_id, active_edition_id FROM works LIMIT 1").fetchone()
                wid, eid = wrow["work_id"], wrow["active_edition_id"]

                ch6 = db.read_conn().execute(
                    "SELECT chapter_no, line_start, line_end FROM chapters WHERE edition_id = ? AND chapter_no = 6",
                    (eid,),
                ).fetchone()
                self.assertIsNotNone(ch6)
                ck0 = db.read_conn().execute(
                    "SELECT chunk_id, chunk_idx FROM chunks WHERE edition_id = ? ORDER BY chunk_idx ASC LIMIT 1",
                    (eid,),
                ).fetchone()
                with db.write() as wc:
                    wc.execute(
                        "UPDATE chunks SET chapter_idx_start = 0, chapter_idx_end = 9, recap_state = 'approved' WHERE chunk_id = ?",
                        (ck0["chunk_id"],),
                    )
                    wc.execute(
                        """INSERT INTO quotes(quote_id, edition_id, chunk_idx, line_start, line_end, text_sha256, verbatim_text)
                           VALUES (?,?,?,?,?,?,?)""",
                        ("q_ch6", eid, int(ck0["chunk_idx"]), int(ch6["line_start"]) + 1, int(ch6["line_end"]), "sha_q6", "何雨柱在轧钢厂第6回交锋"),
                    )
                    wc.execute(
                        """INSERT INTO chunk_atoms(atom_id, work_id, edition_id, chunk_idx, category, sub_key, subject_name, detail_json, origin_type, quote_id)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        ("at_ch6", wid, eid, int(ck0["chunk_idx"]), "lore", "event", "何雨柱", json.dumps({"detail": "何雨柱第六回破局"}, ensure_ascii=False), "fact", "q_ch6"),
                    )
                    wc.execute(
                        "UPDATE works SET synopsis_digest = ? WHERE work_id = ?",
                        (json.dumps({"synopsis": "何雨柱在四合院凭厨艺与技术破局立威的总纲。", "highlights": ["智斗全院大会"], "pitfalls": []}, ensure_ascii=False), wid),
                    )

                update_text_products(db, wid)
                products = build_six_products(db, wid)
                atoms = products["product_5_anchored_graph"]["story_atoms"]
                self.assertTrue(any(int(a["chapter_no"]) == 6 for a in atoms), f"Expected atom anchored to chapter 6, got {atoms}")

                detail = engine.execute_l1_action("get_work_detail", {"work_id": wid})
                self.assertIn("six_products", detail["data"])
                self.assertIn("何雨柱在四合院", json.dumps(detail["data"]["six_products"]["product_4_pyramid"], ensure_ascii=False))

                focus = engine.cognition.focus_work_detail(wid)
                self.assertIsNotNone(focus)
                self.assertIn("何雨柱在四合院", json.dumps(focus, ensure_ascii=False))
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
