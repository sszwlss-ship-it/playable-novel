# -*- coding: utf-8 -*-
"""生图控制台：完整提示词、生成尺寸、资产库与回填指针。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import art_assets
import art_pipeline
import asset_library_html

BOOK = "测试藏书"
SETTINGS = {
    "models": [{"id": "cloud", "provider": "banana", "enabled": True, "display": "云端"}],
    "default_profile": "cloud",
    "styles": {"real": {"label": "写实", "prompt": "photoreal"}},
    "default_style": "real",
    "targets": {
        "theme": {"label": "封面", "scope": "book", "w": 1360, "h": 759, "gen": [1344, 768],
                  "mode": "rgb", "reference": None},
    },
    "prompts": {
        "version": 1,
        "fields": {"environment": "环境"},
        "targets": {"theme": {"subjectType": "scene", "fields": ["environment"],
                              "composition": "wide", "subjectRules": "rule",
                              "background": "scene", "exclude": ["text"]}},
    },
    "assets_root": "输出/{book}/assets",
    "postprocess": {"quality": 90},
}


def portrait_settings():
    """人物定妆照的最小配置。"""
    return dict(SETTINGS, targets={"portrait": {
        "label": "定妆照", "scope": "character", "w": 1200, "h": 1600,
        "gen": [896, 1152], "mode": "rgb", "reference": None}}, prompts={
        "version": 1,
        "fields": {"faceHair": "人物五官与发型", "build": "身高、体型与比例",
                   "wardrobe": "服装与搭配", "props": "衣物配件与随身物品",
                   "expressions": "四种指定表情", "palette": "主色和光线"},
        "targets": {"portrait": {"subjectType": "character",
                                 "fields": ["faceHair", "build", "wardrobe", "props",
                                            "expressions", "palette"],
                                 "composition": "waist-up", "subjectRules": "one person",
                                 "background": "scene", "exclude": ["text"]}}})


FUNNEL = {"fields": {
    "origin": {"value": "玉德仙坊的传人", "line": 1, "quote": "q"},
    "faceHair": {"value": "绝丽的面庞", "line": 2, "quote": "q"},
    "bodyPosture": {"value": "高贵如仙，气质截然不同，身材挺立", "line": 3, "quote": "q"},
    "items": {"value": ["宝剑"], "line": 4, "quote": "q"},
    "variants": [{"value": {"name": "白衣白裙", "desc": "淡雅如仙，丰满的身材俏然挺立"},
                  "line": 5, "quote": "q"}],
}}


class PreviewTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(art_pipeline.art_api, "configured", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_prompt_uses_template(self):
        result = art_pipeline.preview(BOOK, {"target": "theme"}, SETTINGS)
        self.assertIn("Exclude: text", result["prompt"])
        self.assertEqual((result["width"], result["height"]), (1344, 768))
        self.assertEqual((result["assetWidth"], result["assetHeight"]), (1360, 759))

    def test_full_prompt_is_verbatim(self):
        result = art_pipeline.preview(BOOK, {"target": "theme", "promptFull": "自定义提示词 ABC"}, SETTINGS)
        self.assertEqual(result["prompt"], "自定义提示词 ABC")

    def test_custom_size_round_trip(self):
        args = art_pipeline.validate_request(BOOK, {"target": "theme", "width": 1024, "height": 576}, SETTINGS)
        self.assertEqual((args["width"], args["height"]), (1024, 576))

    def test_custom_size_rejects_bad_values(self):
        for values in ({"width": 1024}, {"width": 1001, "height": 576},
                       {"width": 100, "height": 576}, {"width": "1024", "height": 576}):
            with self.assertRaises(art_pipeline.ArtError):
                art_pipeline.validate_request(BOOK, dict(values, target="theme"), SETTINGS)

    def test_custom_prompt_rejects_batch(self):
        settings = dict(SETTINGS, targets=dict(SETTINGS["targets"], act1=dict(
            SETTINGS["targets"]["theme"], label="第二张")))
        with self.assertRaises(art_pipeline.ArtError):
            art_pipeline.production_plan(BOOK, {"targets": ["theme", "act1"], "promptFull": "x"}, settings)

    def test_preview_reports_missing_visual_spec(self):
        import model_service
        import visual_spec
        with patch.object(visual_spec, "inputs", return_value=("rev", {})), \
                patch.object(visual_spec, "load", return_value=(Path("x"), {"versions": {}})), \
                patch.object(model_service, "running_model_name", return_value=""), \
                patch.object(model_service, "effective_model", return_value="gemma12b"):
            result = art_pipeline.preview(BOOK, {"target": "theme"}, SETTINGS)
        self.assertFalse(result["visualReady"])
        self.assertIn("尚无画面设定", result["visualHint"])

    def test_preview_uses_saved_visual_spec(self):
        import model_service
        import visual_spec
        visual = {"visualSpecId": "rev", "fields": {
            "environment": [{"value": "古代山门", "origin": "text"}]}}
        with patch.object(visual_spec, "inputs", return_value=("rev", {})), \
                patch.object(visual_spec, "load",
                             return_value=(Path("x"), {"versions": {"rev": visual}})), \
                patch.object(model_service, "running_model_name", return_value=""), \
                patch.object(model_service, "effective_model", return_value="gemma12b"):
            result = art_pipeline.preview(BOOK, {"target": "theme"}, SETTINGS)
        self.assertTrue(result["visualReady"])
        self.assertIn("古代山门", result["prompt"])

    def test_portrait_prefers_funnel_fields(self):
        import evidence_funnel
        with patch.object(evidence_funnel, "load_extraction", return_value=FUNNEL), \
                patch.object(art_pipeline, "characters",
                             return_value={"简青萝": {"role": "仙子/伴侣"}}):
            result = art_pipeline.preview(
                BOOK, {"target": "portrait", "character": "简青萝"}, portrait_settings())
        prompt = result["prompt"]
        self.assertIn("绝丽的面庞", prompt)
        self.assertIn("高贵如仙，身材挺立", prompt)
        self.assertNotIn("气质截然不同", prompt)
        self.assertIn("白衣白裙，淡雅如仙", prompt)
        self.assertNotIn("丰满", prompt)
        self.assertIn("神情平静，双唇自然闭合，不露齿", prompt)
        self.assertIn("玉德仙坊的传人", prompt)

    def test_portrait_falls_back_without_funnel(self):
        import evidence_funnel
        with patch.object(evidence_funnel, "load_extraction", return_value={}), \
                patch.object(art_pipeline, "characters",
                             return_value={"简青萝": {"role": "仙子", "visualSpec": None}}):
            result = art_pipeline.preview(
                BOOK, {"target": "portrait", "character": "简青萝"}, portrait_settings())
        self.assertNotIn("绝丽的面庞", result["prompt"])

    def test_funnel_brief_feeds_wardrobe_slots(self):
        import evidence_funnel
        payload = {"fields": {
            "outer": {"value": "青缎长衫", "line": 1, "quote": "q"},
            "inner": {"value": "月白内搭", "line": 2, "quote": "q"},
            "underlayers": {"value": "白色中衣与布鞋", "line": 3, "quote": "q"},
            "materials": {"value": "暗纹提花", "line": 4, "quote": "q"},
            "variants": [{"value": {"name": "日常造型", "desc": "青色长衫"},
                          "line": 5, "quote": "q"}],
        }}
        with patch.object(evidence_funnel, "load_extraction", return_value=payload):
            slot02, _ = art_pipeline.funnel_brief(BOOK, "简青萝", None, "slot02_garment")
            slot03, _ = art_pipeline.funnel_brief(BOOK, "简青萝", None, "slot03_intimate")
            slot05, _ = art_pipeline.funnel_brief(BOOK, "简青萝", None, "slot05_materials")
        self.assertIn("左侧外衣：青缎长衫", slot02["wardrobe"])
        self.assertIn("右侧内搭：月白内搭", slot02["wardrobe"])
        self.assertEqual(slot03["wardrobe"], "白色中衣与布鞋")
        self.assertEqual(slot05["materials"], "暗纹提花")


class AssetLibraryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.asset_id = "a" * 32
        self.record = {"file": self.asset_id + ".webp", "assetId": self.asset_id, "source": "generated",
                       "target": "theme", "subject": "", "style": "real", "prompt": "p",
                       "width": 1360, "height": 759, "mode": "rgb",
                       "generated_at": "2026-12-10T00:00:00+00:00"}
        self.manifest = {"schema_version": 1, "book": BOOK, "portraits": {},
                         "cover": self.record, "versions": {self.asset_id: self.record}}
        (self.root / (self.asset_id + ".webp")).write_bytes(b"webp")
        (self.root / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")
        patcher = patch.object(art_assets, "load", return_value=(self.root, self.manifest))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_list_marks_current(self):
        rows = art_assets.list_assets(BOOK)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["current"])
        self.assertEqual(rows[0]["target"], "theme")
        self.assertIn("assetId=" + self.asset_id, rows[0]["url"])

    def test_list_skips_missing_file(self):
        (self.root / (self.asset_id + ".webp")).unlink()
        self.assertEqual(art_assets.list_assets(BOOK), [])

    def test_set_current_writes_manifest(self):
        other = dict(self.record, assetId="b" * 32, file="b" * 32 + ".webp")
        (self.root / ("b" * 32 + ".webp")).write_bytes(b"webp")
        self.manifest["versions"][other["assetId"]] = other
        (self.root / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")
        result = art_assets.set_current_asset(BOOK, other["assetId"])
        self.assertEqual(result["assetId"], other["assetId"])
        saved = json.loads((self.root / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["cover"]["assetId"], other["assetId"])

    def test_bad_asset_id_is_rejected(self):
        with self.assertRaises(ValueError):
            art_assets.set_current_asset(BOOK, "../../etc/passwd")


class AssetPageTests(unittest.TestCase):
    def test_page_escapes_and_links(self):
        rows = [{"assetId": "a" * 32, "target": "theme", "subject": "<script>",
                 "style": "real", "prompt": "<b>x</b>", "width": 1, "height": 1, "mode": "rgb",
                 "profile": "c", "generatedAt": "t", "current": True,
                 "url": "/api/art/image?book=x&assetId=" + "a" * 32}]
        page = asset_library_html.build_page(BOOK, rows)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", page)
        self.assertIn("/api/art/current", page)


if __name__ == "__main__":
    unittest.main()
