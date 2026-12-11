# -*- coding: utf-8 -*-
"""三级漏斗的纯函数测试：片号、窗口、行号与引文校验。"""
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import evidence_funnel as F


RECAP = """# 逐片剧情记录

<!-- chunk 1 -->
## 第 1 片（第 1-6 行）
简青萝第一次出现，杭景舟看呆了。

<!-- chunk 2 -->
## 第 2 片（第 7-10 行）
方南溪提起简师傅，说她不好惹。
"""

BOOK = """第一行无关。
简青萝穿一身白衣，正在给测量仪贴标签。
第二行无关。
她低头核对了标签。
第三行无关。
简师傅转身离开。
方南溪笑着说简师傅不好惹。
第七行无关。
第八行无关。
第九行无关。
"""


class RecapTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.recap = self.root / "书_解说.md"
        self.recap.write_text(RECAP, encoding="utf-8")
        self.book = self.root / "书.txt"
        self.book.write_text(BOOK, encoding="utf-8")
        self.plan = {"source": "plan", "path": "", "bounds": [[0, 6], [6, 10]]}

    def test_parse_recap(self):
        chunks, order = F.parse_recap(self.recap)
        self.assertEqual(order, [1, 2])
        self.assertIn("简青萝", chunks[1]["text"])
        self.assertIn("方南溪", chunks[2]["text"])

    def test_locate_chunks_uses_plan_bounds(self):
        rows = F.locate_chunks(self.recap, ["简青萝", "简师傅"], self.plan)
        self.assertEqual([row["no"] for row in rows], [1, 2])
        self.assertEqual((rows[0]["startLine"], rows[0]["endLine"]), (1, 6))
        self.assertEqual((rows[1]["startLine"], rows[1]["endLine"]), (7, 10))

    def test_windows_include_context_and_stay_in_chunk(self):
        rows = F.locate_chunks(self.recap, ["简青萝", "简师傅"], self.plan)
        windows, batches = F.extract_windows(self.book, self.plan, rows, ["简青萝", "简师傅"])
        self.assertTrue(windows)
        for window in windows:
            self.assertGreaterEqual(window["startLine"], 1)
            self.assertLessEqual(window["endLine"], 10)
        text = "\n".join(window["text"] for window in windows)
        self.assertIn("简青萝穿一身白衣", text)
        self.assertIn("简师傅转身离开", text)
        flat = {wid for batch in batches for wid in batch}
        self.assertEqual(flat, {window["id"] for window in windows})

    def test_batches_split_by_size(self):
        rows = F.locate_chunks(self.recap, ["简青萝", "简师傅"], self.plan)
        with patch.object(F, "MAX_WINDOW_CHARS", 20):
            _windows, batches = F.extract_windows(self.book, self.plan, rows,
                                                   ["简青萝", "简师傅"])
        self.assertGreater(len(batches), 1)


class ValidateTests(unittest.TestCase):
    def setUp(self):
        self.windows = [{"id": "w1", "chunk": 1, "startLine": 2, "endLine": 6,
                         "text": "简青萝穿一身白衣，正在给测量仪贴标签。\n她低头核对了标签。", "names": ["简青萝"]}]

    def test_valid_entry_kept(self):
        payload = {"faceHair": {"value": "白衣", "line": 2, "quote": "简青萝穿一身白衣"}}
        fields, coverage = F.validate_payload(payload, self.windows)
        self.assertEqual(fields["faceHair"]["value"], "白衣")
        self.assertEqual(coverage["droppedCount"], 0)

    def test_wrong_line_dropped(self):
        payload = {"faceHair": {"value": "白衣", "line": 99, "quote": "简青萝穿一身白衣"}}
        fields, coverage = F.validate_payload(payload, self.windows)
        self.assertIsNone(fields["faceHair"])
        self.assertEqual(coverage["dropped"][0]["reason"], "line")

    def test_made_up_quote_dropped(self):
        payload = {"faceHair": {"value": "红衣", "line": 2, "quote": "她穿一身红衣"}}
        fields, coverage = F.validate_payload(payload, self.windows)
        self.assertIsNone(fields["faceHair"])
        self.assertEqual(coverage["dropped"][0]["reason"], "quote")

    def test_empty_fields_not_counted_as_dropped(self):
        fields, coverage = F.validate_payload({"debut": None}, self.windows)
        self.assertIsNone(fields["debut"])
        self.assertEqual(coverage["droppedCount"], 0)

    def test_variants_validated(self):
        payload = {"variants": [
            {"name": "白衣", "desc": "山门", "line": 2, "quote": "简青萝穿一身白衣"},
            {"name": "编造", "desc": "无", "line": 2, "quote": "原文没有这句"},
        ]}
        fields, coverage = F.validate_payload(payload, self.windows)
        self.assertEqual(len(fields["variants"]), 1)
        self.assertEqual(coverage["droppedCount"], 1)

    def test_format_for_prompt(self):
        data = {"character": "简青萝", "fields": {
            "faceHair": {"value": "白衣", "line": 2, "quote": "简青萝穿一身白衣"},
            "debut": None}}
        text = F.format_for_prompt(data)
        self.assertIn("faceHair（第2行）", text)
        self.assertNotIn("debut", text)


if __name__ == "__main__":
    unittest.main()
