# -*- coding: utf-8 -*-
"""library_catalog 的判定逻辑测试。

覆盖 `文档/状态机-v1.md §七` 里 catalog 能管的用例（1/2/3/4/5/7/8），
外加去重、1 基片号、隐藏目录、校验函数。用临时目录造产物，不碰真实 `输出/`。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "src")

import library_catalog as C


DIMS = {"channel": {"label": "频道"}, "primary_genre": {"label": "题材"}}


class Tree:
    """一棵最小的项目目录：输入/输出/标签/前端展示/配置。"""

    def __init__(self, base: Path, book="《甲》"):
        self.base = base
        self.book = book
        self.root = base / "输入"
        self.out = base / "输出"
        self.tags = base / "标签"
        self.front = base / "前端展示"
        self.covers = self.front / "assets" / "covers"
        self.vdir = self.out / book
        self.md = self.vdir / f"{book}_解说.md"
        for p in (self.root, self.tags, self.front, self.covers, self.vdir, base / "配置"):
            p.mkdir(parents=True, exist_ok=True)
        self.taxonomy = base / "配置" / "taxonomy.json"
        self.taxonomy.write_text(
            json.dumps({"schema_version": "9.9", "dimensions": DIMS}, ensure_ascii=False),
            encoding="utf-8")
        self.meta = base / "配置" / "books_meta.json"

    # ---- 产物构造 ----

    def src(self, chapters=3, enc="gb18030", size_pad=0):
        lines = []
        for i in range(1, chapters + 1):
            lines += [f"第{i}章", "正" * 50 + "文" * size_pad]
        (self.root / f"{self.book}.txt").write_bytes("\n".join(lines).encode(enc))

    def body(self, pages=4, total=None):
        """写解说完工稿；pages 是写成的片数，total 只用于 plan 里多出来的空位。"""
        text = "# 标题\n"
        for i in range(pages):
            text += f"<!-- chunk {i} -->\n" + "正文" * 200 + "\n\n"
        self.md.write_text(text, encoding="utf-8")

    def plan(self, n):
        Path(str(self.md) + ".plan.json").write_text(
            json.dumps({"version": "adaptive-v1", "chunks": [{"s": i, "e": i} for i in range(n)]}),
            encoding="utf-8")

    def quality(self, rows):
        """rows: [(chunk, status, score, elapsed), ...]，按写入顺序。"""
        lines = []
        for chunk, status, score, elapsed in rows:
            lines.append(json.dumps({"chunk": chunk, "status": status, "score": score,
                                     "elapsed_sec": elapsed, "reason": "结尾疑似被截断"
                                     if status != "ok" else ""}, ensure_ascii=False))
        (self.vdir / "耗时质量.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def graph(self, nodes=3, links=0, title="甲的解说版", protagonist="甲"):
        data = {
            "book_title": title,
            "protagonist_name": protagonist,
            "nodes": [{"id": f"人{i}", "short_name": f"人{i}", "role": "主角" if i == 0 else "配角",
                       "weight": 10 - i, "stage_bio": ["前期登场。", "后期收场"]}
                      for i in range(nodes)],
            "links": [{"source": "人0", "target": "人1",
                       "phases": [{"label": "初识", "kind": "ally", "flipped": False},
                                  {"label": "反目", "kind": "rival", "flipped": False},
                                  {"label": "和解", "kind": "ally", "flipped": False}]}
                      for _ in range(links)],
        }
        (self.vdir / "人物关系-多幕.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def tagged(self, complete=True):
        tags = {"channel": "严肃文学与纯文学", "primary_genre": "乡土家族",
                "plot_tropes": ["世情白描", "女性觉醒"], "tone_style": ["沉郁苍凉"],
                "content_warnings": ["时代苦难"]}
        if not complete:
            tags.pop("primary_genre")
        rec = {"file_name": f"{self.book}.txt", "book_title": "甲",
               "meta": {"encoding": "gb18030", "total_chars": 463719,
                        "chapter_count": 33, "elapsed_sec": 32.13},
               "tags": tags}
        (self.tags / "打标结果明细.jsonl").write_text(
            json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")

    def task_json(self, current=None, queue=None):
        (self.out / ".task.json").write_text(
            json.dumps({"current": current, "queue": queue or []}, ensure_ascii=False),
            encoding="utf-8")

    # ---- 调用 ----

    def build(self, **kw):
        return C.build_catalog(root=self.root, out_dir=self.out, tags_dir=self.tags,
                               frontend_dir=self.front, covers_dir=self.covers,
                               taxonomy_path=self.taxonomy, meta_path=self.meta,
                               book_tags_path=self.base / "配置" / "book_tags.json", **kw)

    def book_of(self, doc=None):
        doc = doc or self.build()
        return next(b for b in doc["books"] if b["id"] == self.book)


def stage(book, sid):
    return next(s for s in book["stages"] if s["id"] == sid)


class CatalogCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Tree(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()


# ---------------------------------------------------------------- 状态机用例

class StateMachineCases(CatalogCase):
    def test_one_recap_fragment_does_not_complete_downstream_products(self):
        self.t.src()
        self.t.body(pages=1)
        self.t.plan(40)
        self.t.graph(nodes=11)
        (self.t.vdir / "人物档案.json").write_text(json.dumps({"characters": [
            {"id": f"人{i}", "surface": "已生成", "status": "ok"} for i in range(11)
        ]}), encoding="utf-8")
        shared = self.t.front / "immersive" / "index.html"
        shared.parent.mkdir(parents=True)
        shared.write_text("<html></html>", encoding="utf-8")
        book = self.t.book_of()
        for key in ("graph", "dossier", "immersive"):
            self.assertEqual(stage(book, key)["state"], "partial", key)
            self.assertIn("1/40", stage(book, key)["detail"])
        self.assertTrue(book["detailReady"])

        graph_path = self.t.vdir / "人物关系-多幕.json"
        graph = json.loads(graph_path.read_text(encoding="utf-8"))
        graph["coverage"] = C.narrative_scope.snapshot(self.t.md)
        graph_path.write_text(json.dumps(graph), encoding="utf-8")
        self.t.body(pages=40)
        book = self.t.book_of()
        self.assertEqual(stage(book, "recap")["state"], "completed")
        for key in ("graph", "dossier", "immersive"):
            self.assertEqual(stage(book, key)["state"], "stale", key)
        self.assertEqual(stage(book, "graph")["coverage"], {"done": 1, "total": 40})
        self.assertNotIn("40/40", stage(book, "immersive")["detail"])

    def test_1_empty_book_all_pending(self):
        """全空目录：所有阶段 pending，recap counts 全 0，pct 0。"""
        b = self.t.book_of()
        self.assertEqual([s["state"] for s in b["stages"]], ["pending"] * len(C.STAGE_ORDER))
        self.assertEqual(b["chunks"], {"total": 0, "done": 0, "failed": 0})
        self.assertEqual(b["progressPct"], 0)
        self.assertEqual(stage(b, "recap")["counts"], {"total": 0, "ok": 0, "failed": 0})

    def test_2_all_done_is_completed(self):
        """北岸来信式：14/14、0 失败 → recap completed，avgScore 是中位数。"""
        self.t.src()
        self.t.body(pages=3)
        self.t.plan(3)
        self.t.quality([(0, "ok", 60, 50), (0, "ok", 92, 58),   # 重写后仍是 ok
                        (1, "ok", 92, 58), (2, "ok", 92, 58)])
        b = self.t.book_of()
        recap = stage(b, "recap")
        self.assertEqual(recap["state"], "completed")
        self.assertEqual(recap["counts"], {"total": 3, "ok": 3, "failed": 0})
        self.assertEqual(recap["avgScore"], 92.0)     # 中位；均值会被 60 拉低
        self.assertEqual(b["progressPct"], 100)

    def test_3_partial_failed_counts_failures(self):
        """醒世姻缘传式：跑过、有产出、部分不合格 → partial_failed，不是 failed。"""
        self.t.src()
        self.t.body(pages=2)
        self.t.plan(4)
        self.t.quality([(0, "ok", 80, 40), (1, "ok", 80, 40), (2, "fail", 40, 30)])
        b = self.t.book_of()
        recap = stage(b, "recap")
        self.assertEqual(recap["state"], "partial_failed")
        self.assertEqual(recap["counts"], {"total": 4, "ok": 2, "failed": 1})
        self.assertEqual(recap["detail"], "2/4 片 · 失败 1")
        self.assertEqual(b["progressPct"], 50)
        self.assertEqual(b["chunks"]["failed"], 1)

    def test_4_dedupe_by_chunk_not_rows(self):
        """山口邮局式：18 行只有 15 片，ok 必须是 12 不是 15/18。"""
        rows = [(c, "ok", 70, 40) for c in range(12)]
        rows += [(9, "ok", 70, 40), (10, "ok", 70, 40), (11, "ok", 70, 40)]  # 重写追加
        rows += [(c, "fail", 30, 10) for c in (12, 13, 14)]
        self.assertEqual(len(rows), 18)
        self.assertEqual(sum(1 for r in rows if r[1] == "ok"), 15)     # 按行数是 15
        stats = C.recap_stats([{"chunk": c, "status": s, "score": sc, "elapsed_sec": e}
                               for c, s, sc, e in rows])
        self.assertEqual((stats["rows"], len(stats["ok"]), len(stats["failed"])), (18, 12, 3))

    def test_5_zero_relations_is_completed(self):
        """醒世姻缘传式：11 人 0 关系是 completed，不是 failed。"""
        self.t.src()
        self.t.body(pages=1)
        self.t.plan(1)
        self.t.graph(nodes=11, links=0)
        g = stage(self.t.book_of(), "graph")
        self.assertEqual(g["state"], "completed")
        self.assertEqual(g["detail"], "11 人 · 0 关系")

    def test_5b_too_few_people_is_failed(self):
        self.t.graph(nodes=2)
        self.assertEqual(stage(self.t.book_of(), "graph")["state"], "failed")

    def test_7_missing_plan_is_failed_4002_and_not_recomputed(self):
        """plan.json 丢了：split 报 failed + 4002，且绝不重算（不写文件）。"""
        self.t.src()
        self.t.body(pages=1)
        plan = Path(str(self.t.md) + ".plan.json")
        self.assertFalse(plan.exists())
        b = self.t.book_of()
        split = stage(b, "split")
        self.assertEqual(split["state"], "failed")
        self.assertIn("4002", split["detail"])
        self.assertFalse(plan.exists())                 # 没被顺手重算
        self.assertEqual(stage(b, "recap")["state"], "pending")

    def test_7b_corrupt_plan_is_failed(self):
        self.t.src()
        self.t.body(pages=1)
        Path(str(self.t.md) + ".plan.json").write_text("{坏", encoding="utf-8")
        self.assertEqual(stage(self.t.book_of(), "split")["state"], "failed")

    def test_8_graph_newer_than_page_is_stale(self):
        """人物资料比页面新 → immersive stale。"""
        self.t.graph()
        page = self.t.front / "immersive" / self.t.book / "index.html"
        page.parent.mkdir(parents=True)
        page.write_text("<html></html>", encoding="utf-8")
        os.utime(page, (1000, 1000))
        t = self.t.vdir / "人物关系-多幕.json"
        os.utime(t, (2000, 2000))
        im = stage(self.t.book_of(), "immersive")
        self.assertEqual(im["state"], "stale")
        self.assertTrue(self.t.book_of()["detailReady"])


# ---------------------------------------------------------------- running / queued

class JobCases(CatalogCase):
    def setUp(self):
        super().setUp()
        self.t.src()
        self.t.body(pages=2)
        self.t.plan(4)
        self.t.quality([(0, "ok", 80, 40)])

    def test_running_needs_live_pid(self):
        self.t.task_json(current={"book": self.t.book, "state": "running",
                                  "chunk_no": 3, "chunk_done": 1})
        (self.t.out / ".running").write_text(str(os.getpid()), encoding="utf-8")
        recap = stage(self.t.book_of(), "recap")
        self.assertEqual(recap["state"], "running")
        self.assertEqual(recap["currentChunk"], 3)
        self.assertIn("第 3 片", recap["detail"])

    def test_dead_pid_is_not_running(self):
        """进程死了但 .task.json 还写 running：不许显示成正在跑。"""
        self.t.task_json(current={"book": self.t.book, "state": "running",
                                  "chunk_no": 3, "chunk_done": 1})
        (self.t.out / ".running").write_text("99999999", encoding="utf-8")
        self.assertNotEqual(stage(self.t.book_of(), "recap")["state"], "running")

    def test_other_book_running_does_not_mark_this_one(self):
        self.t.task_json(current={"book": "别的书", "state": "running", "chunk_no": 1})
        (self.t.out / ".running").write_text(str(os.getpid()), encoding="utf-8")
        self.assertNotEqual(stage(self.t.book_of(), "recap")["state"], "running")

    def test_queued(self):
        self.t.task_json(queue=[{"book": self.t.book, "action": "recap", "state": "queued"}])
        self.assertEqual(stage(self.t.book_of(), "recap")["state"], "queued")


# ---------------------------------------------------------------- 字段与边界

class FieldCases(CatalogCase):
    def test_display_metadata_preserves_book_identifier(self):
        value = C.book_display("[附带番外]《潮汐观测记》作者：云尺")
        self.assertEqual(value, {"title": "潮汐观测记", "author": "云尺", "marks": ["附带番外"]})

    def test_book_id_keeps_brackets_title_strips(self):
        doc = self.t.build()
        b = doc["books"][0]
        self.assertEqual(b["id"], "《甲》")
        self.assertEqual(b["title"], "甲")

    def test_hidden_ab_dir_is_listed_not_built(self):
        ab = self.t.out / "《甲》_AB_有长度闸门"
        ab.mkdir()
        (ab / "x.txt").write_text("x", encoding="utf-8")
        doc = self.t.build()
        self.assertIn("《甲》_AB_有长度闸门", doc["hiddenDirs"])
        self.assertNotIn("《甲》_AB_有长度闸门", [b["id"] for b in doc["books"]])

    def test_tags_come_from_tag_record(self):
        self.t.tagged()
        b = self.t.book_of()
        self.assertEqual(b["tags"], ["严肃文学", "乡土家族", "世情白描", "女性觉醒"])
        self.assertEqual(b["tone"], "沉郁苍凉")
        self.assertEqual(b["mood"], "时代苦难")
        self.assertEqual(b["realm"], "literary")

    def test_manual_tag_override_wins_over_tag_record(self):
        self.t.tagged()
        path = self.t.base / "配置" / "book_tags.json"
        path.write_text(json.dumps({"books": {"《甲》": {"tags": ["自定义标签"]}}},
                                   ensure_ascii=False), encoding="utf-8")
        self.assertEqual(self.t.book_of()["tags"], ["自定义标签"])

    def test_tag_partial_when_dimension_missing(self):
        self.t.tagged(complete=False)
        tag = stage(self.t.book_of(), "tag")
        self.assertEqual(tag["state"], "partial_failed")
        self.assertIn("缺 1 个维度", tag["detail"])

    def test_tag_completed_mentions_taxonomy_version(self):
        self.t.tagged()
        tag = stage(self.t.book_of(), "tag")
        self.assertEqual(tag["state"], "completed")
        self.assertIn("taxonomy v9.9", tag["detail"])
        self.assertEqual(tag["durationSec"], 32)

    def test_untagged_book_can_be_found_with_unclassified_filter(self):
        self.t.src()
        b = self.t.book_of()
        self.assertEqual(b["tags"], ["未分类"])
        self.assertIn("未分类", self.t.build()["filterTags"])
        self.assertEqual(stage(b, "tag")["state"], "pending")

    def test_cover_found_by_title(self):
        (self.t.covers / "甲_16x9.webp").write_bytes(b"x")
        b = self.t.book_of()
        self.assertEqual(stage(b, "cover")["state"], "completed")
        self.assertTrue(stage(b, "cover")["assetReady"])
        self.assertEqual(stage(b, "cover")["assetSource"], "imported")
        self.assertTrue(stage(b, "cover")["generationSupported"])
        self.assertEqual(b["cover"], "./assets/covers/甲_16x9.webp")
        self.assertEqual(b["cover"], b["artwork"])

    def test_missing_cover_is_empty_string_not_fake_path(self):
        b = self.t.book_of()
        self.assertEqual(b["cover"], "")
        self.assertEqual(stage(b, "cover")["state"], "pending")

    def test_characters_top_six_by_weight(self):
        self.t.graph(nodes=9)
        b = self.t.book_of()
        self.assertEqual(len(b["characters"]), 6)
        self.assertEqual(b["characters"][0]["weight"], 10)
        self.assertEqual(b["characters"][0]["bio"], "前期登场；后期收场")

    def test_relations_take_middle_phase(self):
        self.t.graph(nodes=3, links=1)
        rel = self.t.book_of()["relations"][0]
        self.assertEqual((rel["label"], rel["kind"]), ("反目", "rival"))

    def test_filter_tags_sorted_by_count(self):
        other = Tree(Path(self.tmp.name) / "b", book="《乙》")
        other.src()
        other.tagged()
        self.t.src()
        self.t.tagged()
        doc = self.t.build()          # build 只看 t 的目录，乙不在其输入下
        self.assertEqual(doc["filterTags"][0], "严肃文学")
        self.assertEqual(doc["filterTags"], list(dict.fromkeys(doc["filterTags"])))

    def test_books_meta_supplies_author_and_title(self):
        self.t.meta.write_text(json.dumps(
            {"books": {"《甲》": {"author": "某作者", "title": "甲传",
                               "logline": "一句话", "accentGlow": "#123456"}}},
            ensure_ascii=False), encoding="utf-8")
        b = self.t.book_of()
        self.assertEqual((b["author"], b["title"], b["logline"]), ("某作者", "甲传", "一句话"))
        self.assertEqual(b["accentGlow"], "#123456")

    def test_ranks_are_assigned(self):
        doc = self.t.build()
        b = doc["books"][0]
        self.assertEqual((b["rank"], b["spineNo"], b["addedOrder"]), (1, "01", 1))

    def test_build_writes_nothing_under_output(self):
        self.t.src()
        self.t.body(pages=1)
        self.t.graph()
        before = {p.name for p in self.t.vdir.iterdir()}
        self.t.build()
        self.assertEqual(before, {p.name for p in self.t.vdir.iterdir()})


# ---------------------------------------------------------------- 校验与工具

class ValidateCases(unittest.TestCase):
    def _doc(self):
        with tempfile.TemporaryDirectory() as d:
            t = Tree(Path(d))
            t.src()
            t.body(pages=1)
            t.plan(1)
            t.quality([(0, "ok", 90, 40)])
            return t.build()

    def test_real_shape_passes(self):
        self.assertEqual(C.validate_books(self._doc()), [])

    def test_missing_stage_is_caught(self):
        doc = self._doc()
        doc["books"][0]["stages"].pop()
        self.assertTrue(any(f"{len(C.STAGE_ORDER)} 段" in p for p in C.validate_books(doc)))

    def test_bad_state_is_caught(self):
        doc = self._doc()
        doc["books"][0]["stages"][0]["state"] = "ok"     # 旧词表，已废弃
        self.assertTrue(any("state 非法" in p for p in C.validate_books(doc)))

    def test_wrong_pct_is_caught(self):
        doc = self._doc()
        doc["books"][0]["chunks"]["done"] = 0
        self.assertTrue(any("progressPct" in p for p in C.validate_books(doc)))

    def test_counts_only_on_recap(self):
        doc = self._doc()
        doc["books"][0]["stages"][0]["counts"] = {"total": 0, "ok": 0, "failed": 0}
        self.assertTrue(any("只有 recap" in p for p in C.validate_books(doc)))


class UtilCases(unittest.TestCase):
    def test_detect_text_prefers_utf8_then_gb18030(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.txt"
            p.write_text("第一章", encoding="utf-8")
            self.assertEqual(C.detect_text(p)[0], "utf-8")
            p.write_bytes("第一章".encode("gb18030"))
            self.assertEqual(C.detect_text(p)[0], "gb18030")
            p.write_bytes(b"\xff\xfe\xff\xff")
            self.assertIsNone(C.detect_text(p)[0])

    def test_word_label(self):
        self.assertEqual(C.word_label(463719), "46.4万字")
        self.assertEqual(C.word_label(800), "800字")

    def test_failed_chunks_are_one_based(self):
        recs = [{"chunk": 6, "status": "fail", "score": 67, "reason": "结尾疑似被截断",
                 "time": "2026-12-03 09:07:44"}]
        self.assertEqual(C.failed_chunks(recs),
                         [{"chunk": 7, "reason": "结尾疑似被截断",
                           "score": 67, "at": "2026-12-03 09:07:44"}])

    def test_failed_chunks_drop_recovered_ones(self):
        recs = [{"chunk": 4, "status": "fail", "score": 40, "reason": "x"},
                {"chunk": 4, "status": "ok", "score": 90, "reason": ""}]
        self.assertEqual(C.failed_chunks(recs), [])

    def test_read_progress_counts_only_written_pages(self):
        """标记写了但正文空 → 不算写成。"""
        text = "<!-- chunk 1 -->\n" + "正文" * 100 + "\n<!-- chunk 2 -->\n短\n"
        self.assertEqual(len(C.bookinfo.read_progress(text)), 1)


if __name__ == "__main__":
    unittest.main()
