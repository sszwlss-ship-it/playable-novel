import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "src")

import config
import reader_data as R


LONG = "这一段的正文足够长，用来跨过一百三十字的有效阈值。" * 8

MD = f"""# 逐片剧情记录

<!-- chunk_chars: 33000 -->

<!-- chunk 0 -->
## 第 1 片（第 1-3 行）

第一片正文第一段，{LONG}

第一片正文第二段，{LONG}

<!-- chunk 1 -->
## 第 2 片（第 4-6 行）

第二片正文，{LONG}

<!-- chunk 2 -->
## 第 3 片（第 7-9 行）

<!-- chunk 3 -->
## 第 4 片（第 10-12 行）

第四片正文，{LONG}
"""

PLAN = {
    "version": "adaptive-v1",
    "bounds": [[0, 3], [3, 6], [6, 9], [9, 12]],
    "chunks": [
        {"id": 0, "start": 1, "end": 3, "score": 3, "level": "easy"},
        {"id": 1, "start": 4, "end": 6, "score": 5, "level": "hard"},
        {"id": 2, "start": 7, "end": 9, "score": 2, "level": "easy"},
        {"id": 3, "start": 10, "end": 12, "score": 4, "level": "medium"},
    ],
}

QUALITY = [
    {"chunk": 0, "score": 92.0, "retries": 0, "status": "ok", "elapsed_sec": 45.5},
    {"chunk": 1, "score": 58.0, "retries": 0, "status": "bad", "reason": "结尾疑似被截断"},
    {"chunk": 1, "score": 80.0, "retries": 1, "status": "ok", "elapsed_sec": 30.0},
]

FAIL_LOG = (
    "2026-12-03 09:00:00\t测试书\t第 3 片\t7-9 行\t质量 40/100：结尾疑似被截断\n"
    "2026-12-03 09:10:00\t测试书\t第 3 片\t7-9 行\t质量 55/100：重复循环\n"
)


class BookFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.out = self.root / "输出"
        self.inp = self.root / "输入"
        self.book = "《测试》"
        (self.out / self.book).mkdir(parents=True)
        (self.inp).mkdir()
        self._orig = (config.OUT_DIR, config.ROOT)
        config.OUT_DIR = self.out
        config.ROOT = self.inp
        self.write_md(MD)
        self.write_plan(PLAN)
        self.write_quality(QUALITY)
        self.write_fail(FAIL_LOG)
        self.write_source("第一行页头\n第二行\n第三行\n第四行\n第五行\n第六行\n"
                          "第七行\n第八行\n第九行\n第十行\n第十一行\n第十二行\n")

    def tearDown(self):
        config.OUT_DIR, config.ROOT = self._orig
        self.tmp.cleanup()

    def write_md(self, text):
        (self.out / self.book / f"{self.book}_解说.md").write_text(text, encoding="utf-8")

    def write_plan(self, payload):
        (self.out / self.book / f"{self.book}_解说.md.plan.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def write_quality(self, records):
        (self.out / self.book / "耗时质量.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in records), encoding="utf-8")

    def write_fail(self, text):
        (self.out / self.book / "失败片.log").write_text(text, encoding="utf-8")

    def write_source(self, text):
        (self.inp / f"{self.book}.txt").write_text(text, encoding="utf-8")


class SplitTests(BookFixture):
    def test_markers_stripped_and_headings_removed(self):
        body = R.split_md(MD)[0]
        self.assertNotIn("<!--", body)
        self.assertNotIn("## 第", body)
        self.assertIn("第一片正文第一段", body)

    def test_empty_chunk_is_empty_string(self):
        self.assertEqual(R.split_md(MD)[2], "")

    def test_missing_chunk_key(self):
        self.assertNotIn(9, R.split_md(MD))


class ChaptersTests(BookFixture):
    def test_total_from_plan_and_states(self):
        d = R.build_chapters(self.book)
        self.assertEqual(d["total"], 4)                 # plan 4 条，md 4 个标记
        self.assertTrue(d["hasBody"])
        states = [c["state"] for c in d["chunks"]]
        # 0 完成；1 有正文但质量记录最新是 ok（覆盖失败）；2 空片 + 失败日志；3 有正文
        self.assertEqual(states, ["completed", "completed", "failed", "completed"])

    def test_quality_and_difficulty_are_separate_fields(self):
        chunks = R.build_chapters(self.book)["chunks"]
        self.assertEqual(chunks[0]["score"], 92.0)      # 质量分 0–100
        self.assertEqual(chunks[0]["difficulty"], 3)    # 难度分 1–5
        self.assertEqual(chunks[1]["score"], 80.0)      # 取最后一条质量记录
        self.assertEqual(chunks[1]["rewrites"], 1)

    def test_failure_reason_takes_latest_line(self):
        chunk = R.build_chapters(self.book)["chunks"][2]
        self.assertEqual(chunk["state"], "failed")
        self.assertIn("重复循环", chunk["failureReason"])   # 同一片两行，取最新

    def test_text_has_no_markers(self):
        for chunk in R.build_chapters(self.book)["chunks"]:
            self.assertNotIn("<!--", chunk["text"])
            self.assertIsNone(chunk["title"])

    def test_reads_counts_body_over_130(self):
        d = R.build_chapters(self.book)
        self.assertEqual(d["reads"], 3)                   # 第 3 片没正文，不算读过

    def test_plan_total_wins_over_fewer_markers(self):
        self.write_md(MD.split("<!-- chunk 2 -->")[0])   # 只剩 2 个标记
        d = R.build_chapters(self.book)
        self.assertEqual(d["total"], 4)                   # 以 plan 为准，不重算
        self.assertEqual(d["chunks"][2]["state"], "failed")   # 失败日志还在，照实报失败
        self.assertEqual(d["chunks"][3]["state"], "pending")  # 标记没了、也没有失败记录

    def test_plan_missing_falls_back_to_markers(self):
        (self.out / self.book / f"{self.book}_解说.md.plan.json").unlink()
        d = R.build_chapters(self.book)
        self.assertTrue(d["planMissing"])
        self.assertEqual(d["total"], 4)                   # md 里 4 个标记
        self.assertIsNone(d["chunks"][0]["startLine"])
        self.assertFalse(d["chunks"][0]["sourceAvailable"])

    def test_no_md_has_body_false(self):
        (self.out / self.book / f"{self.book}_解说.md").unlink()
        d = R.build_chapters(self.book)
        self.assertFalse(d["hasBody"])
        self.assertEqual(d["reads"], 0)
        self.assertEqual(d["total"], 4)                   # 仍以 plan 为准

    def test_unsafe_book_id_rejected(self):
        for bad in ("../etc/passwd", "a/b", ".hidden"):
            with self.assertRaises(ValueError):
                R.build_chapters(bad)


class SourceTests(BookFixture):
    def test_slice_is_one_based_and_inclusive(self):
        s = R.get_source(self.book, 1)
        self.assertTrue(s["available"])
        self.assertEqual(s["startLine"], 1)
        self.assertEqual(s["endLine"], 3)
        self.assertEqual(s["text"].splitlines(), ["第一行页头", "第二行", "第三行"])

    def test_second_chunk(self):
        s = R.get_source(self.book, 2)
        self.assertEqual(s["text"].splitlines(), ["第四行", "第五行", "第六行"])

    def test_missing_source_file(self):
        (self.inp / f"{self.book}.txt").unlink()
        s = R.get_source(self.book, 1)
        self.assertFalse(s["available"])
        self.assertIn("输入", s["reason"])

    def test_missing_plan_cannot_slice(self):
        (self.out / self.book / f"{self.book}_解说.md.plan.json").unlink()
        s = R.get_source(self.book, 1)
        self.assertFalse(s["available"])
        self.assertIn("切片计划", s["reason"])

    def test_range_beyond_file(self):
        s = R.get_source(self.book, 9)
        self.assertFalse(s["available"])
        self.assertTrue(s["reason"])

    def test_gbk_source_is_decoded(self):
        (self.inp / f"{self.book}.txt").write_bytes(
            "第一行页头\n第二行\n第三行\n第四行\n第五行\n第六行\n".encode("gb18030"))
        s = R.get_source(self.book, 1)
        self.assertTrue(s["available"])
        self.assertIn("第一行页头", s["text"])

    def test_zero_or_negative_chunk_rejected(self):
        with self.assertRaises(ValueError):
            R.get_source(self.book, 0)


if __name__ == "__main__":
    unittest.main()
