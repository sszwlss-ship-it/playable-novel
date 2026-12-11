import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

import bookinfo
import config
from run_novel import check_output, quality_score, length_penalty


class CoreChecks(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_read_progress_requires_body(self):
        text = "<!-- chunk 1 -->\n\n<!-- chunk 2 -->\n有效正文"
        self.assertEqual(bookinfo.read_progress(text, min_len=1), {2: 4})

    def test_read_progress_prefers_longer_duplicate(self):
        text = ("<!-- chunk 0 -->\n" + "短" * 2 + "\n"
                "<!-- chunk 0 -->\n" + "长" * 5 + "\n")
        self.assertEqual(bookinfo.read_progress(text, min_len=1), {0: 5})

    def test_ab_output_is_not_selected(self):
        # 用临时目录当真输出根，免得被 输出/ 下真实存在的书影响判断。
        # 走真的 iter_mds 与非核心的 project_dir，测的是 find_md 自身的过滤，
        # 不是被 patch 掉的假清单。
        ab = self.tmp / "醒世姻缘传_AB_gemma12b"
        ab.mkdir()
        (ab / "醒世姻缘传_解说.md").write_text("正文", encoding="utf-8")
        with patch.object(config, "OUT_DIR", self.tmp), \
             patch.object(config, "PROJECTS_DIR", self.tmp):
            self.assertIsNone(config.find_md("醒世姻缘传"))

    def test_normal_output_is_selected(self):
        book = self.tmp / "醒世姻缘传"
        book.mkdir()
        (book / "醒世姻缘传_解说.md").write_text("正文", encoding="utf-8")
        with patch.object(config, "OUT_DIR", self.tmp), \
             patch.object(config, "PROJECTS_DIR", self.tmp):
            self.assertEqual(config.find_md("醒世姻缘传"),
                             book / "醒世姻缘传_解说.md")

    def test_empty_output_is_rejected(self):
        self.assertEqual(check_output("", 1, 1)[0], False)

    def test_quality_score_flags_ban_words(self):
        body = "他把门关上。" * 30 + "这展现了人物的处境。"
        score, reasons = quality_score(body, 1, 60)
        self.assertLess(score, 92)
        self.assertTrue(any("禁用词" in r for r in reasons))

    def test_length_penalty_bands(self):
        self.assertEqual(length_penalty(config.LEN_MIN)[0], 0)
        self.assertEqual(length_penalty(config.LEN_MAX)[0], 0)
        self.assertEqual(length_penalty(800)[0], 8)
        self.assertEqual(length_penalty(1000)[0], 15)
        self.assertEqual(length_penalty(1185)[0], 25)

    def test_overlong_output_drops_below_rewrite_line(self):
        body = "他把门关上，屋里只剩两个人。" * 100
        score, reasons = quality_score(body, 1, 100)
        self.assertLess(score, config.QUALITY_THRESHOLD)
        self.assertGreaterEqual(score, config.QUALITY_FLOOR)
        self.assertTrue(any("正文长度" in r for r in reasons))

    def test_normal_length_is_not_penalized(self):
        body = "他把门关上，屋里只剩两个人。" * 40
        score, reasons = quality_score(body, 1, 100)
        self.assertGreaterEqual(score, config.QUALITY_THRESHOLD)
        self.assertFalse(any("正文长度" in r for r in reasons))

    def test_length_gate_can_be_disabled(self):
        body = "他把门关上，屋里只剩两个人。" * 100
        old = config.ENFORCE_LENGTH_GATE
        try:
            config.ENFORCE_LENGTH_GATE = False
            score, reasons = quality_score(body, 1, 100)
            self.assertTrue(any("正文长度" in r for r in reasons))
        finally:
            config.ENFORCE_LENGTH_GATE = old

    def test_marker_spec_reads_both_kinds(self):
        chars = self.tmp / "a.md"
        chars.write_text("<!-- chunk_chars: 22000 -->\n", encoding="utf-8")
        self.assertEqual(bookinfo.marker_spec(chars), ("chars", 22000))
        lines = self.tmp / "b.md"
        lines.write_text("## 第 1 片（第 1-600 行）\n", encoding="utf-8")
        self.assertEqual(bookinfo.marker_spec(lines), ("lines", 600))

    def test_slice_by_chars_has_no_gaps(self):
        lines = ["一二三四五"] * 100
        bounds = bookinfo._slice_by_chars(lines, 120)
        self.assertEqual(bounds[0][0], 0)
        self.assertEqual(bounds[-1][1], len(lines))
        for (_, prev_end), (next_start, _) in zip(bounds, bounds[1:]):
            self.assertEqual(prev_end, next_start)

    def test_adaptive_plan_reuses_saved_plan(self):
        lines = ["甲乙丙丁戊己庚辛"] * 400
        book = self.tmp / "book.txt"
        book.write_text("\n".join(lines), encoding="utf-8")
        md = self.tmp / "book_解说.md"
        first, target, details = bookinfo.adaptive_plan(
            lines, book_path=book, md_path=md, persist=True, max_chars=2000)
        self.assertTrue(bookinfo.plan_path(md).exists())
        again, _, _ = bookinfo.adaptive_plan(
            lines, book_path=book, md_path=md, persist=True, max_chars=999999)
        self.assertEqual(first, again)

    def test_line_marker_keeps_line_slicing(self):
        lines = ["一" * 30] * 100
        md = self.tmp / "book_解说.md"
        md.write_text("<!-- chunk_size: 25 -->\n", encoding="utf-8")
        bounds, target, _ = bookinfo.adaptive_plan(
            lines, md_path=md, persist=False, max_chars=45000)
        self.assertEqual(target, 25)
        self.assertEqual(len(bounds), 4)

    def test_chars_marker_keeps_char_slicing(self):
        lines = ["一" * 99] * 100
        md = self.tmp / "book_解说.md"
        md.write_text("<!-- chunk_chars: 500 -->\n", encoding="utf-8")
        bounds, target, _ = bookinfo.adaptive_plan(
            lines, md_path=md, persist=False, max_chars=45000)
        self.assertEqual(target, 500)
        self.assertLess(len(bounds), 100)
        self.assertEqual(bounds[-1][1], len(lines))

    def test_chapter_hint_chinese_numerals(self):
        lines = ["第一章 舟景行清早来到测站，发现昨夜的风向记录缺了一格。",
                 " 舟景行清早来到测站，发现昨夜的风向记录缺了一格。",
                 "一些正文内容行，长度超过八个汉字的正文内容。",
                 "另一行足够长的正文内容，用来凑满摘要条目。"]
        hint = bookinfo.chapter_hint(lines)
        self.assertIn("第1章", hint)

    def test_chapter_hint_arabic_numerals(self):
        lines = ["第 3 章 某标题",
                 "足够长的一行正文内容，超过八个汉字。",
                 "再一行足够长的正文内容。"]
        hint = bookinfo.chapter_hint(lines)
        self.assertIn("第3章", hint)

    def test_cn2int_handles_regular_numerals(self):
        # 章号只会是规整写法；"两万三"这类口语换算不在支持范围
        self.assertEqual(bookinfo.cn2int("十二"), 12)
        self.assertEqual(bookinfo.cn2int("二十"), 20)
        self.assertEqual(bookinfo.cn2int("一百零三"), 103)
        self.assertEqual(bookinfo.cn2int("3"), 3)
        self.assertIsNone(bookinfo.cn2int("第一章"))
        self.assertIsNone(bookinfo.cn2int(""))

    def test_parse_reads_both_numeral_styles(self):
        lines = ["第一章 开篇", "正文", "第 2 章 承接", "正文", "不是章标题"]
        self.assertEqual(bookinfo.parse(lines), [(1, 1), (3, 2)])

    def test_span_reports_single_and_range(self):
        chs = bookinfo.parse(["第一章 a", "正文", "第二章 b", "正文"])
        self.assertEqual(bookinfo.span(chs, 1, 2), " · 第 1 章")
        self.assertEqual(bookinfo.span(chs, 1, 4), " · 第 1-2 章")
        self.assertEqual(bookinfo.span(chs, 99, 100), "")


if __name__ == "__main__":
    unittest.main()
