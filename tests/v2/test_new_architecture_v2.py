"""测试增量入库、世界观关联、任务调度和作品资料。"""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from chuanshu.pipelines.content_completeness import merge_most_complete
from chuanshu.pipelines.flow_v2_pipeline import ingest_files_with_flow_v2
from chuanshu.pipelines.incremental_merge import mark_chunks_dirty_for_chapters, rebuild_edition_content
from chuanshu.pipelines.raw_file_ledger import (
    clean_title_stem,
    compute_sample_buckets,
    find_matching_groups,
)
from chuanshu.pipelines.text_products import (
    build_anchored_products,
    build_six_products,
    generate_volume_recaps,
)
from chuanshu.pipelines.universes import (
    apply_universe_contract,
    delete_universe,
    list_universes,
    series_order_for,
    upsert_universe,
)
from chuanshu.pipelines.work_summary import WorkSummaryPipeline
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import TaskScheduler
from chuanshu.text.chapter_split import (
    assign_chapter_coords,
    parse_chapter_volume,
    split_chapters_zero_llm,
    split_trailing_extras,
)


def _book_text(prefix: str, chapters: int = 10, *, vol: int = 1, extra_ch2: str = "") -> str:
    parts = []
    for i in range(1, chapters + 1):
        body = f"{prefix}第{i}章正文：" + ("林青在旧城追查线索，与苏婉核对账册，发现幕后之人留下新的记号。" * 4)
        if extra_ch2 and i == 2:
            body += extra_ch2
        heading = f"第{i}章 线索{i}" if vol == 1 else f"第{vol}卷第{i}章 线索{i}"
        parts.append(f"{heading}\n{body}")
    return "\n\n".join(parts)


class _FakeLLM:
    active_model = "gemma12b"

    def __init__(self, synopsis: str | None = None) -> None:
        self._synopsis = synopsis

    def is_live_online(self) -> bool:
        return True

    def generate_text(self, messages, **kwargs):
        payload = {
            "synopsis": self._synopsis or "全书总纲：林青在旧城追查线索，与苏婉由猜忌走向同盟，最终揭开幕后黑手的身份。",
            "highlights": ["双线追查悬念足", "人物关系反转"],
            "pitfalls": ["中段节奏偏慢"],
        }
        return json.dumps(payload, ensure_ascii=False), {"route_model": "gemma12b"}


class _FakeComfy:
    def free_vram(self) -> bool:
        return True


class _TempDbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        self.db = Db(self.root / "chuanshu.db")
        self.blobs = BlobStore(self.db, self.root / "数据")
        self.exts = ExtensionManager(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()


class ChapterCoordsTests(unittest.TestCase):
    def test_ternary_coordinates_keep_multi_volume_and_prologue_ordered(self) -> None:
        words = ["起风", "暗巷", "旧约", "追问", "回声", "重逢", "旧敌", "暗流", "抉择", "终局"]
        text = (
            "楔子\n楔子正文，交代旧城往事，并引出多年以前尚未解开的那桩旧案，这段补充说明让序章正文长度超过短章折叠阈值。\n\n"
            + "\n\n".join(
                f"第一卷 第{i}章 {words[i - 1]}\n第一卷第{i}章正文内容较长，用来验证多卷坐标与序章排序不会被短章折叠吞掉，这段补充文字用来保证本章正文长度超过短章阈值。"
                for i in range(1, 6)
            )
            + "\n\n"
            + "\n\n".join(
                f"第二卷 第{i}章 {words[i + 4]}\n第二卷第{i}章正文内容较长，多卷重新编号也不会互相吞章，这段补充文字用来保证本章正文长度超过短章阈值。"
                for i in range(1, 6)
            )
        )
        chapters, info = split_chapters_zero_llm(text)
        self.assertGreaterEqual(info["chapter_count"], 4)
        mains = [c for c in chapters if c["chapter_kind"] == "main"]
        self.assertEqual(len(mains), 10)
        coords = [(c["volume_no"], c["chapter_no"]) for c in mains]
        self.assertIn((1, 1), coords)
        self.assertIn((1, 5), coords)
        self.assertIn((2, 1), coords)
        self.assertIn((2, 5), coords)
        # 多卷重新编号不互相吞章：第一卷 5 章 + 第二卷 5 章都在
        self.assertEqual(len(set(coords)), 10)
        prologues = [c for c in chapters if c["chapter_kind"] == "prologue"]
        self.assertTrue(prologues)
        # 序章排序坐标天然钉死在该卷第 1 章之前
        self.assertLess(prologues[0]["sort_key"], mains[0]["sort_key"])
        self.assertEqual(parse_chapter_volume("第二卷 第一章 重逢"), 2)
        self.assertTrue(all(len(c["content_sha256"]) == 64 for c in chapters))

    def test_tail_extras_split_for_keywords_and_not_for_consecutive_main(self) -> None:
        long_main = "\n\n".join(
            f"第{i}章 标题{i}\n" + ("正文内容举例。" * 40) for i in range(1, 9)
        )
        text = long_main + "\n\n正文完\n番外 第1章 后日谈\n番外专属正文。\n"
        main, extra = split_trailing_extras(text)
        self.assertIn("第8章", main)
        self.assertNotIn("番外专属正文", main)
        self.assertIn("番外 第1章 后日谈", extra)
        # 「1. 番外」「特典」也能拆
        text2 = long_main + "\n\n1. 番外 小剧场\n小剧场正文。\n"
        main2, extra2 = split_trailing_extras(text2)
        self.assertTrue(extra2.strip())
        self.assertIn("小剧场正文", extra2)
        # 没有番外词但后文继续连续递增正文 → 不拆
        text3 = "\n\n".join(f"第{i}章 标题{i}\n" + ("正文内容举例。" * 40) for i in range(1, 7))
        text3 += "\n\n第7章 续章\n第7章正文。\n第8章 再续\n第8章正文。\n"
        main3, extra3 = split_trailing_extras(text3)
        self.assertEqual(extra3, "")
        self.assertIn("第8章 再续", main3)

    def test_assign_chapter_coords_marks_extra_with_chapter_no(self) -> None:
        chapters = [
            {"chapter_title": "第1章 开端", "line_start": 0, "line_end": 1},
            {"chapter_title": "番外 第1章 后日谈", "line_start": 2, "line_end": 3},
        ]
        assign_chapter_coords(chapters, lines=["第1章 开端", "正文", "番外 第1章 后日谈", "番外正文"])
        self.assertEqual(chapters[0]["chapter_kind"], "main")
        self.assertEqual(chapters[1]["chapter_kind"], "extra")
        self.assertEqual(chapters[1]["chapter_no"], 1)
        self.assertGreater(chapters[1]["sort_key"], chapters[0]["sort_key"])


class IncrementalLedgerTests(_TempDbCase):
    def test_title_stem_and_lsh_buckets_are_deterministic(self) -> None:
        self.assertEqual(clean_title_stem("www.xx.com@斗罗大陆 未删减加料版 1-500章.txt"), "斗罗大陆")
        self.assertEqual(clean_title_stem("【精校】斗罗大陆（第二卷）.txt"), "斗罗大陆")
        text_a = _book_text("斗罗", 4)
        self.assertEqual(compute_sample_buckets(text_a), compute_sample_buckets(text_a))
        self.assertEqual(len(compute_sample_buckets(text_a)), 4)
        other = "完全不同的一本书内容，主角在赛博都市中破解谜题。" * 80
        self.assertNotEqual(compute_sample_buckets(text_a), compute_sample_buckets(other))

    def test_sha_idempotent_and_cross_day_superset_dirty_recompute(self) -> None:
        self.db.update_settings({"chunk_target_chars": 250})
        base_name = "斗罗大陆 1-10章.txt"
        base_text = _book_text("斗罗", 10)
        # 每章正文 ~ 160 字，目标 250 字 → 第 1 章一片，近似一章一片
        r1 = ingest_files_with_flow_v2(
            self.db,
            self.blobs,
            None,
            [(base_name, base_text.encode("utf-8"))],
            root_dir=self.root,
            use_llm=False,
        )
        self.assertEqual(len(r1["items"]), 1)
        wid = r1["items"][0]["work_id"]
        conn = self.db.read_conn()
        raw_row = conn.execute("SELECT * FROM raw_files").fetchone()
        self.assertIsNotNone(raw_row)
        self.assertEqual(raw_row["title_stem"], "斗罗大陆")
        self.assertEqual(raw_row["status"], "merged")
        group = conn.execute("SELECT * FROM work_groups").fetchone()
        self.assertEqual(group["title_stem"], "斗罗大陆")
        self.assertEqual(group["canonical_work_id"], wid)
        # 4 路采样桶已登记
        self.assertEqual(len(json.loads(raw_row["sample_buckets_json"])), 4)

        # 同字节再进：raw_files sha256 幂等跳过
        r2 = ingest_files_with_flow_v2(
            self.db,
            self.blobs,
            None,
            [(base_name, base_text.encode("utf-8"))],
            root_dir=self.root,
            use_llm=False,
        )
        self.assertEqual(len(r2["items"]), 0)
        self.assertEqual(r2["stats"]["ledger_skipped"], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM works").fetchone()["c"], 1)

        # 把正本各分片都标为已确认并写好摘要，后文只应重算被改动章节覆盖的分片
        with self.db.write() as wc:
            chunks = wc.execute(
                "SELECT chunk_id, chunk_idx, chapter_idx_start, chapter_idx_end FROM chunks ORDER BY chunk_idx"
            ).fetchall()
            for i, ck in enumerate(chunks):
                wc.execute(
                    """UPDATE chunks SET recap_title=?, recap_markdown=?, recap_char_count=10, recap_state='approved',
                       review_source='human_approved', approved_digest=?, quality_score=88 WHERE chunk_id=?""",
                    (f"摘要{i}", f"已确认摘要内容{i}", f"dg{i}", ck["chunk_id"]),
                )
        before = {
            r["chunk_idx"]: (r["recap_markdown"], r["recap_state"])
            for r in self.db.read_conn().execute("SELECT * FROM chunks").fetchall()
        }

        # 第二天进来「未删减加料版」：仅第 2 章多了一段
        added = "【加料补段】林青在暗格里发现半张残图，线索指向城南旧码头。"
        new_name = "斗罗大陆 未删减加料版.txt"
        new_text = _book_text("斗罗", 10, extra_ch2=added)
        r3 = ingest_files_with_flow_v2(
            self.db,
            self.blobs,
            None,
            [(new_name, new_text.encode("utf-8"))],
            root_dir=self.root,
            use_llm=False,
        )
        self.assertEqual(len(r3["items"]), 1)
        item = r3["items"][0]
        self.assertEqual(item["work_id"], wid)
        self.assertEqual(item["status"], "merged_incremental")
        self.assertEqual(item["role"], "superset")
        self.assertEqual(item["changed_chapters"], 1)
        self.assertGreater(item["dirty_chunks"], 0)
        self.assertGreater(item["preserved_chunks"], 0)
        # 合本正文包含补段，且新增了溯源版本记录
        ed = self.db.read_conn().execute("SELECT * FROM editions WHERE work_id=? AND absorbed_into_id IS NULL", (wid,)).fetchone()
        merged_text = self.blobs.read_text(ed["clean_sha256"])
        self.assertIn("【加料补段】", merged_text)
        self.assertEqual(self.db.read_conn().execute("SELECT COUNT(*) c FROM editions WHERE work_id=?", (wid,)).fetchone()["c"], 2)

        after_rows = self.db.read_conn().execute("SELECT * FROM chunks ORDER BY chunk_idx").fetchall()
        # 未变章节覆盖的分片摘要分毫不动，变化章节覆盖的分片被标 dirty(stale)
        preserved = [
            r for r in after_rows if before.get(r["chunk_idx"], ("", ""))[0] and r["recap_state"] == "approved" and r["recap_markdown"] == before[r["chunk_idx"]][0]
        ]
        dirty = [r for r in after_rows if r["recap_state"] == "stale"]
        self.assertGreaterEqual(len(preserved), 1)
        self.assertGreaterEqual(len(dirty), 1)
        self.assertEqual(len(preserved) + len(dirty) + sum(1 for r in after_rows if r["recap_state"] == "pending"), len(after_rows))
        # 章节级 content_sha256 已记录且仅第 2 章变化
        chs = self.db.read_conn().execute("SELECT chapter_no, content_sha256 FROM chapters ORDER BY chapter_idx").fetchall()
        self.assertTrue(all(len(c["content_sha256"]) == 64 for c in chs))
        changed_nos = [c["chapter_no"] for c in item["changed_chapter_coords"]]
        self.assertEqual(changed_nos, [2])

    def test_attached_extra_is_separate_work_same_series_and_canonical_unchanged(self) -> None:
        main_name = "斗罗大陆 1-10章.txt"
        main_text = _book_text("斗罗", 10)
        r1 = ingest_files_with_flow_v2(
            self.db, self.blobs, None, [(main_name, main_text.encode("utf-8"))], root_dir=self.root, use_llm=False
        )
        main_wid = r1["items"][0]["work_id"]
        main_sid = self.db.read_conn().execute("SELECT series_id FROM works WHERE work_id=?", (main_wid,)).fetchone()["series_id"]
        extra_text = "\n\n".join(
            f"番外 第{i}章 后日谈{i}\n番外专属正文，讲述番外篇里发生的小故事，正文长度足够避免被折叠。" for i in range(1, 5)
        )
        r2 = ingest_files_with_flow_v2(
            self.db,
            self.blobs,
            None,
            [("斗罗大陆 番外.txt", extra_text.encode("utf-8"))],
            root_dir=self.root,
            use_llm=False,
        )
        self.assertEqual(len(r2["items"]), 1, r2.get("errors"))
        extra = r2["items"][0]
        self.assertEqual(extra["status"], "separate_work")
        self.assertEqual(extra["role"], "extra")
        self.assertNotEqual(extra["work_id"], main_wid)
        conn = self.db.read_conn()
        extra_work = conn.execute("SELECT * FROM works WHERE work_id=?", (extra["work_id"],)).fetchone()
        self.assertEqual(extra_work["work_kind"], "extra")
        self.assertEqual(extra_work["series_id"], main_sid)
        self.assertGreaterEqual(int(extra_work["series_order"]), 101)
        # 正本仍只有原来那本，主版本正文未被番外污染
        main_ed = conn.execute("SELECT * FROM editions WHERE work_id=? AND absorbed_into_id IS NULL", (main_wid,)).fetchone()
        self.assertNotIn("番外专属正文", self.blobs.read_text(main_ed["clean_sha256"]))
        self.assertIsNotNone(conn.execute("SELECT 1 FROM work_relations WHERE work_id=? AND related_work_id=? AND relation_type='extra_of'", (extra["work_id"], main_wid)).fetchone())
        # 独立番外继承书系主宇宙（同一宇宙）
        self.assertEqual(conn.execute("SELECT universe_id FROM works WHERE work_id=?", (main_wid,)).fetchone()["universe_id"], conn.execute("SELECT universe_id FROM works WHERE work_id=?", (extra["work_id"],)).fetchone()["universe_id"])

    def test_mark_dirty_only_covers_changed_chapters(self) -> None:
        with self.db.write() as conn:
            conn.execute("INSERT INTO blobs(sha256, media_type, ext, byte_size, rel_path) VALUES ('sha','text/plain','txt',10,'x')")
            conn.execute("INSERT INTO series(series_id, name) VALUES ('s1','书系')")
            conn.execute("INSERT INTO works(work_id, series_id, title, active_edition_id) VALUES ('w1','s1','书','e1')")
            conn.execute(
                "INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, char_count, line_count) VALUES ('e1','w1','a.txt','sha',10,1)"
            )
            for i in range(4):
                conn.execute(
                    """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, chapter_idx_start, chapter_idx_end, line_start, line_end, char_count, slice_digest, recap_state)
                       VALUES (?, 'e1', ?, ?, ?, 0,1,10, ?, 'approved')""",
                    (f"ck_{i}", i, i, i, f"d{i}"),
                )
        with self.db.write() as conn:
            marked = mark_chunks_dirty_for_chapters(conn, "e1", [2])
        states = {r["chunk_id"]: r["recap_state"] for r in self.db.read_conn().execute("SELECT chunk_id, recap_state FROM chunks").fetchall()}
        self.assertEqual(marked, 1)
        self.assertEqual(states["ck_2"], "stale")
        for cid in ("ck_0", "ck_1", "ck_3"):
            self.assertEqual(states[cid], "approved")

    def test_waiting_base_hidden_then_promoted_by_new_base_and_year_filename_ignored(self) -> None:
        frag_name = "某本奇书 2-3章.txt"
        frag_text = "第2章 续接\n续接正文，从第二章开始，缺少第一章。\n\n第3章 再续\n再续正文。"
        r1 = ingest_files_with_flow_v2(
            self.db, self.blobs, None, [(frag_name, frag_text.encode("utf-8"))], root_dir=self.root, use_llm=False
        )
        self.assertEqual(r1["stats"]["waiting_base"], 1)
        info = r1["items"][0]
        self.assertEqual(info["status"], "waiting_base")
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id=?", (info["work_id"],)).fetchone()
        self.assertEqual(int(w["is_hidden"]), 1)
        self.assertEqual(w["group_status"], "waiting_base")
        self.assertIsNotNone(conn.execute("SELECT 1 FROM alerts WHERE work_id=? AND category='waiting_base' AND state='open'", (info["work_id"],)).fetchone())
        self.assertIsNotNone(conn.execute("SELECT 1 FROM review_queue WHERE target_id=? AND item_type='waiting_base' AND status='pending'", (info["work_id"],)).fetchone())
        grp = conn.execute("SELECT * FROM work_groups WHERE group_kind='waiting_base'").fetchone()
        self.assertIsNotNone(grp)
        self.assertEqual(grp["title_stem"], "某本奇书")

        # 第二天来了含第 1 章的底本：同书名主干召回 waiting_base 组 → 扶正上架
        full_name = "某本奇书 1-3章.txt"
        full_text = "第1章 开端\n开端正文。\n\n第2章 续接\n续接正文，从第二章开始，缺少第一章。\n\n第3章 再续\n再续正文。"
        r2 = ingest_files_with_flow_v2(
            self.db, self.blobs, None, [(full_name, full_text.encode("utf-8"))], root_dir=self.root, use_llm=False
        )
        self.assertEqual(len(r2["items"]), 1)
        promoted = r2["items"][0]
        self.assertEqual(promoted["status"], "merged_incremental")
        new_wid = promoted["work_id"]
        self.assertNotEqual(new_wid, info["work_id"])
        conn = self.db.read_conn()
        new_work = conn.execute("SELECT * FROM works WHERE work_id=?", (new_wid,)).fetchone()
        self.assertEqual(int(new_work["is_hidden"]), 0)
        old_work = conn.execute("SELECT * FROM works WHERE work_id=?", (info["work_id"],)).fetchone()
        self.assertIsNotNone(old_work["deleted_at"])
        self.assertEqual(conn.execute("SELECT state FROM alerts WHERE work_id=? AND category='waiting_base'", (info["work_id"],)).fetchone()["state"], "handled")
        grp2 = conn.execute("SELECT * FROM work_groups WHERE group_id=?", (grp["group_id"],)).fetchone()
        self.assertEqual(grp2["group_kind"], "shelved")
        self.assertEqual(grp2["canonical_work_id"], new_wid)

        # 2024 这类四位年份文件名不误判为缺第 1 章残卷
        year_text = "这是一本 2024 年度合集，正文没有章号。"
        r3 = ingest_files_with_flow_v2(
            self.db, self.blobs, None, [("2024.txt", year_text.encode("utf-8"))], root_dir=self.root, use_llm=False
        )
        self.assertEqual(r3["stats"].get("waiting_base", 0), 0)
        self.assertEqual(
            self.db.read_conn().execute("SELECT COUNT(*) c FROM alerts WHERE category='waiting_base'").fetchone()["c"], 1
        )


class UniverseContractTests(_TempDbCase):
    def _work(self, conn, wid: str, title: str, *, kind: str = "main", lane: str = "canonical", author: str = "", sid: str | None = None) -> None:
        sid = sid or f"s_{wid}"
        conn.execute("INSERT OR IGNORE INTO series(series_id, name, main_work_id) VALUES (?, ?, ?)", (sid, f"{title}书系", wid))
        conn.execute(
            """INSERT INTO works(work_id, series_id, title, author, work_kind, continuity_lane, active_edition_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (wid, sid, title, author, kind, lane, f"ed_{wid}"),
        )

    def test_universes_json_crud_and_order_contract(self) -> None:
        # 外置词典可增删（写入 root/配置/universes.json）
        added = upsert_universe(
            {"name": "测试新宇宙", "keywords": ["测试关键词"], "aliases": ["测试"], "canon_titles": ["测试正传"], "canon_authors": ["测试作者"]},
            self.root,
        )
        names = {u["name"] for u in list_universes(self.root)}
        self.assertIn("测试新宇宙", names)
        self.assertTrue(delete_universe(added["universe_id"], self.root))
        self.assertNotIn("测试新宇宙", {u["name"] for u in list_universes(self.root)})
        self.assertEqual(series_order_for("prequel"), 90)
        self.assertEqual(series_order_for("main"), 100)
        self.assertGreaterEqual(series_order_for("extra"), 101)
        self.assertEqual(series_order_for("sequel"), 110)

    def test_five_relation_contracts(self) -> None:
        with self.db.write() as conn:
            self._work(conn, "w_canon", "斗罗大陆", author="唐家三少")
            self._work(conn, "w_extra", "斗罗大陆·番外篇", kind="extra")
            self._work(conn, "w_fan", "穿越斗罗大陆当反派", kind="fanwork", lane="parallel")
            self._work(conn, "w_share", "四合院之我是路人甲", kind="fanwork", lane="parallel")
            self._work(conn, "w_cross", "木叶：重生宇智波的我，双穿海贼", kind="fanwork", lane="parallel")
        with self.db.write() as conn:
            res_canon = apply_universe_contract(conn, conn.execute("SELECT * FROM works WHERE work_id='w_canon'").fetchone(), root_dir=self.root)
            res_extra = apply_universe_contract(conn, conn.execute("SELECT * FROM works WHERE work_id='w_extra'").fetchone(), root_dir=self.root)
            res_fan = apply_universe_contract(conn, conn.execute("SELECT * FROM works WHERE work_id='w_fan'").fetchone(), root_dir=self.root)
            res_share = apply_universe_contract(conn, conn.execute("SELECT * FROM works WHERE work_id='w_share'").fetchone(), root_dir=self.root)
            res_cross = apply_universe_contract(conn, conn.execute("SELECT * FROM works WHERE work_id='w_cross'").fetchone(), root_dir=self.root)
        conn = self.db.read_conn()
        # 1) 正版正传：扶正 canonical、加锁、主宇宙
        uni = conn.execute("SELECT * FROM universes WHERE universe_id=?", (res_canon["primary_universe_id"],)).fetchone()
        self.assertEqual(uni["name"], "斗罗大陆宇宙")
        self.assertEqual(uni["canonical_work_id"], "w_canon")
        self.assertEqual(int(uni["locked"]), 1)
        self.assertEqual(res_canon["canonical_work_id"], "w_canon")
        # 2) 番外继承宇宙，但正传仍锁定为 canonical，同人不能顶替
        self.assertEqual(res_extra["primary_universe_id"], res_canon["primary_universe_id"])
        self.assertEqual(res_fan["primary_universe_id"], res_canon["primary_universe_id"])
        self.assertEqual(res_fan["canonical_work_id"], "w_canon")
        self.assertEqual(conn.execute("SELECT canonical_work_id FROM universes WHERE universe_id=?", (res_canon["primary_universe_id"],)).fetchone()["canonical_work_id"], "w_canon")
        # 3) 无原著底本纯同人：无主共享宇宙 canonical_work_id = NULL
        self.assertTrue(res_share["ownerless"])
        shared_uni = conn.execute("SELECT * FROM universes WHERE universe_id=?", (res_share["primary_universe_id"],)).fetchone()
        self.assertIsNone(shared_uni["canonical_work_id"])
        self.assertEqual(shared_uni["status"], "shared")
        self.assertEqual(int(shared_uni["locked"]), 0)
        # 4) 跨界双穿：按关键词首次出现定主宇宙（木叶=火影） + 海贼 crossover
        cur_uni = conn.execute("SELECT * FROM universes WHERE universe_id=?", (res_cross["primary_universe_id"],)).fetchone()
        self.assertEqual(cur_uni["name"], "火影忍者宇宙")
        cross_names = [
            r["name"]
            for r in conn.execute(
                """SELECT u.name FROM work_universes wu JOIN universes u ON u.universe_id=wu.universe_id
                   WHERE wu.work_id='w_cross' AND wu.role='crossover'"""
            ).fetchall()
        ]
        self.assertIn("海贼宇宙", cross_names)
        # 双向检索：海贼宇宙下可捞出该双穿作品
        found = conn.execute(
            """SELECT w.work_id FROM works w JOIN work_universes wu ON wu.work_id=w.work_id
               JOIN universes u ON u.universe_id=wu.universe_id
               WHERE u.name='海贼宇宙' AND w.work_id='w_cross'"""
        ).fetchone()
        self.assertIsNotNone(found)


class SchedulerNewArchitectureTests(_TempDbCase):
    def _make_ready_work(self, conn, wid: str, *, series_id: str = "s1", tag: bool = False) -> None:
        conn.execute("INSERT OR IGNORE INTO blobs(sha256, media_type, ext, byte_size, rel_path) VALUES ('sha','text/plain','txt',10,'x')")
        conn.execute("INSERT OR IGNORE INTO series(series_id, name, main_work_id) VALUES (?, ?, ?)", (series_id, f"书系{series_id}", wid))
        conn.execute(
            """INSERT INTO works(work_id, series_id, title, author, work_kind, active_edition_id, group_status, group_source, series_order)
               VALUES (?, ?, ?, '作者', 'main', ?, 'confirmed', 'flow_v2', 100)""",
            (wid, series_id, f"书{wid}", f"ed_{wid}"),
        )
        conn.execute(
            """INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256, char_count, line_count)
               VALUES (?, ?, ?, 'sha', 'sha', 10, 1)""",
            (f"ed_{wid}", wid, f"{wid}.txt"),
        )
        conn.execute(
            """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest, recap_state)
               VALUES (?, ?, 0, 0, 1, 10, 'd', 'pending')""",
            (f"ck_{wid}", f"ed_{wid}"),
        )

    def test_gpu_wave_25_works_qwen_then_single_switch_to_gemma(self) -> None:
        n = 27
        with self.db.write() as conn:
            for i in range(n):
                self._make_ready_work(conn, f"w{i:02d}", series_id="s_big")
        scheduler = TaskScheduler(self.db, self.blobs, self.exts, _FakeLLM(), _FakeComfy(), self.root)
        enq = scheduler.dispatch_gpu_wave()
        conn = self.db.read_conn()
        state = self.db.get_settings_dict().get("gpu_wave_state") or {}
        self.assertEqual(len(state.get("work_ids") or []), 25)
        self.assertEqual(state.get("phase"), "tag")
        tag_tasks = conn.execute("SELECT work_id, required_model, state FROM tasks WHERE stage_key='tag'").fetchall()
        self.assertEqual(len(tag_tasks), 25)
        self.assertTrue(all(t["required_model"] == "qwen4_35b" for t in tag_tasks))
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM tasks WHERE stage_key='recap'").fetchone()["c"], 0)
        self.assertGreaterEqual(enq, 25)

        # 模拟 qwen4_35b 一口气跑完这 25 本的标签/宇宙判定
        with self.db.write() as wconn:
            wconn.execute("UPDATE tasks SET state='completed' WHERE stage_key='tag'")
        for wid in state["work_ids"]:
            self.exts.put_value("work", wid, "work.tags", ["测试"], sub_key="taxonomy", source_layer="pipeline")
        scheduler.dispatch_gpu_wave()
        conn = self.db.read_conn()
        state2 = self.db.get_settings_dict().get("gpu_wave_state") or {}
        self.assertEqual(state2.get("phase"), "recap")
        recap_tasks = conn.execute("SELECT work_id, required_model, state FROM tasks WHERE stage_key='recap'").fetchall()
        self.assertEqual(len(recap_tasks), 25)
        self.assertTrue(all(t["required_model"] == "gemma12b" for t in recap_tasks))
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM tasks WHERE stage_key='tag' AND state IN ('queued','running')").fetchone()["c"], 0)

    def test_track_a_prioritize_series_preempts_wave_and_low_score_isolated(self) -> None:
        with self.db.write() as conn:
            for i in range(3):
                self._make_ready_work(conn, f"wa{i}", series_id="sa")
            self._make_ready_work(conn, "wb0", series_id="sb")
        scheduler = TaskScheduler(self.db, self.blobs, self.exts, _FakeLLM(), _FakeComfy(), self.root)
        # 确认编组/优先梳理按钮 → prioritize=True 焦点书系直通道
        res = scheduler.register_series_for_maintenance(["sa"], prioritize=True)
        self.assertEqual(res["active_series_id"], "sa")
        self.assertTrue(res["prioritized"])
        self.assertIn("sa", self.db.get_settings_dict().get("autopilot_priority_series_ids") or [])
        # 轨道A 存在时不开后台波次
        self.assertEqual(scheduler.dispatch_gpu_wave(), 0)
        task = scheduler.enqueue_task("wa0", "tag", priority=88)
        self.assertFalse(task.get("deduplicated"))
        row = self.db.read_conn().execute("SELECT priority, required_model FROM tasks WHERE task_id=?", (task["task_id"],)).fetchone()
        self.assertEqual(int(row["priority"]), 88)
        # 单书低分只标该书 needs_attention + 提醒，不影响其他作品
        scheduler._mark_needs_attention("wb0", "摘要质量分 20 低于阈值 60")
        conn = self.db.read_conn()
        wb = conn.execute("SELECT needs_attention, attention_reason FROM works WHERE work_id='wb0'").fetchone()
        self.assertEqual(int(wb["needs_attention"]), 1)
        self.assertIn("低于阈值", wb["attention_reason"])
        self.assertIsNotNone(conn.execute("SELECT 1 FROM alerts WHERE work_id='wb0' AND category='needs_attention' AND state='open'").fetchone())
        self.assertEqual(int(conn.execute("SELECT needs_attention FROM works WHERE work_id='wa0'").fetchone()["needs_attention"]), 0)

    def test_cpu_instant_post_recap_runs_graph_and_dossier_without_llm_queue(self) -> None:
        with self.db.write() as conn:
            self._make_ready_work(conn, "w_done")
            conn.execute("UPDATE chunks SET recap_state='approved', recap_title='开端', recap_markdown='林青与苏婉在旧城相遇。' WHERE chunk_id='ck_w_done'")
            conn.execute(
                """INSERT INTO chapters(chapter_id, edition_id, chapter_idx, volume_title, chapter_title, line_start, line_end, char_count, volume_no, chapter_kind, chapter_no, content_sha256)
                   VALUES ('ch1','ed_w_done',0,'第一卷','第1章 开端',0,1,10,1,'main',1,'sha')"""
            )
            conn.execute(
                """INSERT INTO quotes(quote_id, edition_id, chunk_idx, chapter_idx, line_start, line_end, text_sha256, verbatim_text)
                   VALUES ('q1','ed_w_done',0,0,0,1,'t','“我们合作吧。”')"""
            )
            conn.execute(
                """INSERT INTO chunk_atoms(atom_id, work_id, edition_id, chunk_idx, category, sub_key, subject_name, object_name, detail_json, origin_type, seq_no, text_sha256)
                   VALUES ('a1','w_done','ed_w_done',0,'edge','','林青','苏婉','{"kind":"结盟","detail":"两人决定结盟","tension":0.8}','fact',0,'t')"""
            )
        scheduler = TaskScheduler(self.db, self.blobs, self.exts, _FakeLLM(), _FakeComfy(), self.root)
        res = scheduler.update_work_after_recap("w_done")
        self.assertTrue(res["ok"])
        conn = self.db.read_conn()
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM tasks WHERE work_id='w_done' AND stage_key='graph' AND resource='cpu' AND state='completed'").fetchone()["c"], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM tasks WHERE work_id='w_done' AND stage_key='dossier' AND resource='cpu' AND state='completed'").fetchone()["c"], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM tasks WHERE work_id='w_done' AND stage_key IN ('graph','dossier') AND resource='llm'").fetchone()["c"], 0)
        # 检查剧情事件是否保存到对应章节。
        self.assertGreaterEqual(conn.execute("SELECT COUNT(*) c FROM relation_edges WHERE work_id='w_done' AND volume_no=1 AND chapter_no=1").fetchone()["c"], 1)
        self.assertGreaterEqual(conn.execute("SELECT COUNT(*) c FROM story_atoms WHERE work_id='w_done' AND volume_no=1 AND chapter_no=1").fetchone()["c"], 1)


class SixTextProductsTests(_TempDbCase):
    def _seed(self):
        with self.db.write() as conn:
            conn.execute("INSERT INTO blobs(sha256, media_type, ext, byte_size, rel_path) VALUES ('raw1','text/plain','txt',10,'r1')")
            conn.execute("INSERT INTO blobs(sha256, media_type, ext, byte_size, rel_path) VALUES ('clean1','text/plain','txt',10,'c1')")
            conn.execute("INSERT INTO series(series_id, name, main_work_id) VALUES ('s1','林青书系','w1')")
            conn.execute(
                """INSERT INTO works(work_id, series_id, title, author, work_kind, active_edition_id, universe_id, series_order, group_status)
                   VALUES ('w1','s1','旧城线索','作者','main','e1','u1',100,'confirmed')"""
            )
            conn.execute(
                """INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256, char_count, line_count, chapter_count)
                   VALUES ('e1','w1','旧城线索.txt','raw1','clean1',100,10,2)"""
            )
            conn.execute(
                """INSERT INTO chapters(chapter_id, edition_id, chapter_idx, volume_title, chapter_title, line_start, line_end, char_count, volume_no, chapter_kind, chapter_no, content_sha256, sort_key)
                   VALUES ('c1','e1',0,'第二卷','第3章 旧城',0,1,50,2,'main',3,'h1','00002:1:000003:0000'),
                          ('c2','e1',1,'第二卷','第4章 追问',2,3,50,2,'main',4,'h2','00002:1:000004:0000')"""
            )
            conn.execute(
                """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, chapter_idx_start, chapter_idx_end, line_start, line_end, char_count, slice_digest, recap_title, recap_markdown, recap_char_count, recap_state, quality_score)
                   VALUES ('ck0','e1',0,0,1,0,3,100,'sd','旧城揭密','林青在旧城追查线索，与苏婉结盟，共同对抗幕后黑手。',20,'approved',90)"""
            )
            conn.execute(
                """INSERT INTO quotes(quote_id, edition_id, chunk_idx, chapter_idx, line_start, line_end, text_sha256, verbatim_text)
                   VALUES ('q1','e1',0,0,0,1,'t','“我们结盟吧。”')"""
            )
            conn.execute(
                """INSERT INTO chunk_atoms(atom_id, work_id, edition_id, chunk_idx, category, sub_key, subject_name, object_name, detail_json, origin_type, seq_no, text_sha256)
                   VALUES ('a1','w1','e1',0,'edge','','林青','苏婉','{"kind":"结盟","detail":"两人结盟","tension":0.8}','fact',0,'t'),
                          ('a2','w1','e1',0,'edge','','苏婉','林青','{"kind":"背叛","detail":"苏婉背叛","tension":0.9}','fact',1,'t')"""
            )
            conn.execute("INSERT INTO universes(universe_id, name, canonical_work_id, status, locked) VALUES ('u1','林青宇宙','w1','canonical',1)")
            conn.execute("INSERT INTO work_universes(work_id, universe_id, role) VALUES ('w1','u1','primary')")
            conn.execute("INSERT INTO character_masters(master_id, universe_id, canonical_name, base_profile, status) VALUES ('m1','u1','林青','主角','canonical')")
            conn.execute(
                """INSERT INTO work_characters(id, work_id, master_id, local_name, role_tier, book_identity, faction, appearance_text, canon_deviation, status)
                   VALUES ('wc1','w1','m1','林青','protagonist','原著正传','旧城派','黑发青年','','final')"""
            )
            conn.execute("INSERT INTO raw_files(sha256, filename, title_stem, sample_buckets_json, group_id, role, status) VALUES ('raw1','旧城线索.txt','旧城线索','[]','fg1','main','merged')")
            conn.execute(
                """INSERT INTO work_groups(group_id, name, status, canonical_work_id, series_id) VALUES ('fg1','旧城线索','confirmed','w1','s1')"""
            )

    def test_anchored_atoms_edges_volume_recaps_and_six_products(self) -> None:
        self._seed()
        anchored = build_anchored_products(self.db, "w1")
        self.assertGreaterEqual(anchored["relation_edges"], 2)
        self.assertGreaterEqual(anchored["story_atoms"], 2)
        edges = self.db.read_conn().execute("SELECT * FROM relation_edges WHERE work_id='w1'").fetchall()
        self.assertTrue(all(int(e["volume_no"]) == 2 and int(e["chapter_no"]) in (3, 4) for e in edges))
        self.assertIn("betrayal", {e["change_type"] for e in edges})
        self.assertIn("alliance", {e["change_type"] for e in edges})
        atoms = self.db.read_conn().execute("SELECT * FROM story_atoms WHERE work_id='w1'").fetchall()
        self.assertTrue(all(int(a["volume_no"]) == 2 for a in atoms))

        volumes = generate_volume_recaps(self.db, "w1")
        self.assertEqual(len(volumes), 1)
        self.assertEqual(volumes[0]["volume_no"], 2)
        self.assertIn("旧城", self.db.read_conn().execute("SELECT recap_text FROM volume_recaps WHERE work_id='w1'").fetchone()["recap_text"])

        # gemma12b 用分段摘要合成 800 字总纲 + 看点/雷点，写 works.synopsis_digest 并同步 CPU 产物
        summary_pipe = WorkSummaryPipeline(self.db, _FakeLLM(), self.root)  # type: ignore[arg-type]
        res = summary_pipe.generate_synopsis_digest("w1")
        self.assertIn("synopsis_digest", res)
        digest = json.loads(self.db.read_conn().execute("SELECT synopsis_digest FROM works WHERE work_id='w1'").fetchone()["synopsis_digest"])
        self.assertIn("全书总纲", digest["synopsis"])
        self.assertTrue(digest["highlights"])
        self.assertTrue(digest["pitfalls"])
        self.assertGreaterEqual(digest["chunks_used"], 1)

        products = build_six_products(self.db, "w1")
        for key in (
            "product_1_canonical_work",
            "product_2_series_family",
            "product_3_universe_network",
            "product_4_pyramid",
            "product_5_anchored_graph",
            "product_6_character_archive",
        ):
            self.assertIn(key, products)
        p1 = products["product_1_canonical_work"]
        self.assertEqual(len(p1["chapters"]), 2)
        self.assertEqual(p1["chapters"][0]["chapter_no"], 3)
        self.assertTrue(p1["provenance"]["editions"])
        self.assertTrue(p1["provenance"]["raw_files"])
        p4 = products["product_4_pyramid"]
        self.assertIn("全书总纲", p4["synopsis_digest"]["synopsis"])
        self.assertEqual(len(p4["volume_recaps"]), 1)
        self.assertEqual(len(p4["recap_chunks"]), 1)
        p5 = products["product_5_anchored_graph"]
        self.assertGreaterEqual(len(p5["story_atoms"]), 2)
        self.assertGreaterEqual(len(p5["relation_edges"]), 2)
        p6 = products["product_6_character_archive"]
        self.assertTrue(p6["character_masters"])
        self.assertEqual(p6["work_characters"][0]["book_identity"], "原著正传")


if __name__ == "__main__":
    unittest.main()
