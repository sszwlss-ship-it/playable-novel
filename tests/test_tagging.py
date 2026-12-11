import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

import tag_webnovel as T


class TaxonomyChecks(unittest.TestCase):
    def setUp(self):
        self.tax = T.load_taxonomy(T.DEFAULT_TAXONOMY)

    def test_词表同时保留网文与严肃文学维度(self):
        dims = self.tax["dimensions"]
        # 网文原有维度一个不少
        for key in ("channel", "primary_genre", "golden_finger",
                    "plot_tropes", "romance_pattern"):
            self.assertIn(key, dims)
        # 新增的严肃文学维度
        for key in ("literary_theme", "narrative_scale", "language_texture"):
            self.assertIn(key, dims)
        self.assertIn("严肃文学与纯文学", dims["channel"]["options"])
        self.assertIn("严肃文学与纯文学", dims["primary_genre"]["pools"])

    def test_Schema包含全部维度且禁用的词不出现(self):
        tax = json.loads(json.dumps(self.tax))  # 深拷贝，别改到共享对象
        tax["dimensions"]["tone_style"]["disabled_options"] = ["反讽"]
        schema, guide = T.build_dynamic_schema_and_guide(tax)
        self.assertIn("evidence_summary", schema["properties"])
        for key in tax["dimensions"]:
            self.assertIn(key, schema["properties"])
        self.assertNotIn("反讽", schema["properties"]["tone_style"]["items"]["enum"])
        self.assertIn("语言质地", guide)

    def test_频道锁定后题材池被裁剪(self):
        schema, _ = T.build_dynamic_schema_and_guide(self.tax, locked_channel="严肃文学与纯文学")
        enum = schema["properties"]["primary_genre"]["enum"]
        self.assertIn("乡土家族", enum)
        self.assertNotIn("玄幻奇幻", enum)

    def test_全部候选被禁用时报错(self):
        with self.assertRaises(ValueError):
            T._active_options(["甲"], ["甲"])

    def test_classics_are_in_the_literary_genre_pool(self):
        schema, _ = T.build_dynamic_schema_and_guide(self.tax, locked_channel="严肃文学与纯文学")
        self.assertIn("古典名著", schema["properties"]["primary_genre"]["enum"])


class RoutingChecks(unittest.TestCase):
    def test_router_receives_taxonomy_rules_and_known_original_cannot_be_misrouted(self):
        tax = T.load_taxonomy(T.DEFAULT_TAXONOMY)
        pack = T.NovelFeaturePack("醒世姻缘传.txt", "醒世姻缘传", "utf-8", 1.0, 100, 100,
                                  "chapter", {}, "开篇", "正文抽样")
        wrong = {"channel": "通用轻小说与悬疑", "primary_genre": "民俗诡异"}
        with patch.object(T, "extract_feature_pack", return_value=pack), \
             patch.object(T, "call_local_llm_structured", side_effect=[wrong.copy(), wrong.copy()]) as call:
            record = T.tag_single_novel(Path(pack.file_name), tax, "llama", "http://local", "local")
        self.assertIn(tax["dimensions"]["channel"]["rule_hint"], call.call_args_list[0].kwargs["system_prompt"])
        self.assertEqual(record["tags"]["channel"], "严肃文学与纯文学")
        self.assertEqual(record["tags"]["primary_genre"], "古典名著")

    def test_classic_prior_does_not_apply_to_retellings_or_disabled_choices(self):
        tax = T.load_taxonomy(T.DEFAULT_TAXONOMY)
        self.assertEqual(T.work_prior("醒世姻缘传同人", tax), {})
        self.assertEqual(T.work_prior("山口邮局", tax), {})
        tax["dimensions"]["primary_genre"]["disabled_options"] = ["古典名著"]
        self.assertNotIn("primary_genre", T.work_prior("醒世姻缘传", tax))


class ResultChecks(unittest.TestCase):
    def test_清洗时去重并截断到上限(self):
        schema = {"properties": {
            "tags": {"type": "array", "items": {"type": "string", "enum": ["a", "b", "c"]},
                     "maxItems": 2},
        }}
        cleaned = T.validate_and_clean_result({"tags": ["a", "b", "a", "c", "乱写"]}, schema)
        self.assertEqual(cleaned["tags"], ["a", "b"])

    def test_能从围栏和前言里取出JSON(self):
        self.assertEqual(T._extract_json_object('```json\n{"k": 1}\n```'), {"k": 1})
        self.assertEqual(T._extract_json_object('说明文字 {"k": 2} 尾巴'), {"k": 2})
        with self.assertRaises(ValueError):
            T._extract_json_object("没有对象")


class FallbackChecks(unittest.TestCase):
    """llama-server 各版本对 response_format 支持不一致，回退链必须真的走下去。"""

    def _call_with(self, failures: int, content: str = '{"ok": 1}'):
        seen = []

        def fake_post(url, payload, api_key="", timeout=180):
            seen.append(payload)
            if len(seen) <= failures:
                raise urllib.error.HTTPError(url, 400, "bad", {}, None)
            return {"choices": [{"message": {"content": content}}]}

        with patch.object(T, "_http_post_json", fake_post):
            out = T._openai_compatible_call("http://x/v1/chat/completions", "local",
                                            [], {}, "", 10)
        return out, seen

    def test_支持json_schema时只调一次(self):
        out, seen = self._call_with(0)
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(seen[0]["response_format"]["type"], "json_schema")

    def test_连吃两次400后退到json_object(self):
        out, seen = self._call_with(2)
        self.assertEqual(out, {"ok": 1})
        self.assertIn("guided_json", seen[1])
        self.assertEqual(seen[2]["response_format"]["type"], "json_object")

    def test_结构化全不支持时退到纯文本并剥掉think(self):
        out, seen = self._call_with(3, '```json\n<think>想一下</think>\n{"ok": 2}\n```')
        self.assertEqual(out, {"ok": 2})
        self.assertNotIn("response_format", seen[3])


class CsvChecks(unittest.TestCase):
    def test_CSV列由词表决定(self):
        tax = json.loads(T.DEFAULT_TAXONOMY.read_text(encoding="utf-8"))
        cols = [c for _, c in T.csv_columns(tax)]
        self.assertEqual(cols[:2], ["文件名", "书名"])
        self.assertIn("严肃文学主题", cols)
        self.assertIn("语言质地", cols)

    def test_写出的CSV带BOM且能读到新列(self):
        tax = json.loads(T.DEFAULT_TAXONOMY.read_text(encoding="utf-8"))
        record = {
            "file_name": "某书.txt", "book_title": "某书",
            "tags": {"channel": "严肃文学与纯文学", "literary_theme": ["家族兴衰", "女性命运"],
                     "evidence_summary": "测试"},
            "meta": {"total_chars": 100, "chapter_count": 3,
                     "file_size_mb": 0.1},
        }
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "结果.csv"
            T.append_record_to_csv(out, record, tax)
            raw = out.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
            text = out.read_text(encoding="utf-8-sig")
            self.assertIn("严肃文学主题", text)
            self.assertIn("家族兴衰 | 女性命运", text)


if __name__ == "__main__":
    unittest.main()
