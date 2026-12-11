import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "src")

import config
import site_config as C


class PathIsolation(unittest.TestCase):
    """把两份配置指到临时目录，绝不碰真实 配置/。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self._orig = (C.CONFIG_DIR, C.UI_PATH, C.PIPELINE_PATH,
                      C.TAXONOMY_PATH, C.TAG_CACHE_FILES, C.SERVICE_PATH)
        C.CONFIG_DIR = root
        C.UI_PATH = root / "ui.json"
        C.PIPELINE_PATH = root / "pipeline.json"
        C.TAXONOMY_PATH = root / "taxonomy.json"
        C.SERVICE_PATH = root / "service.json"
        self.tags_dir = root / "标签"
        self.tags_dir.mkdir()
        self._orig_tags = config.TAGS_DIR
        config.TAGS_DIR = self.tags_dir

    def tearDown(self):
        (C.CONFIG_DIR, C.UI_PATH, C.PIPELINE_PATH,
         C.TAXONOMY_PATH, C.TAG_CACHE_FILES, C.SERVICE_PATH) = self._orig
        config.TAGS_DIR = self._orig_tags
        self.tmp.cleanup()


def sample_taxonomy():
    return {
        "schema_version": "1.0.0",
        "description": "测试词表",
        "dimensions": {
            "channel": {
                "label": "频道基底", "type": "single_select",
                "options": ["男频", "女频"], "disabled_options": [],
                "rule_hint": "按题材归频道",
            },
            "primary_genre": {
                "label": "一级核心题材", "type": "single_select_routed",
                "pools": {"男频": ["玄幻"], "女频": ["古代言情"]},
                "disabled_options": [], "rule_hint": "按频道分流",
            },
        },
        "legacy_aliases": {"系统流": "系统任务奖励"},
    }


class Defaults(unittest.TestCase):
    def test_pipeline_defaults_come_from_config(self):
        p = C.default_pipeline()
        self.assertEqual(p["targetWordsMin"], config.LEN_MIN)
        self.assertEqual(p["targetWordsMax"], config.LEN_MAX)
        self.assertEqual(p["rewriteThreshold"], config.QUALITY_THRESHOLD)
        self.assertEqual(p["qualityFloor"], config.QUALITY_FLOOR)
        self.assertEqual(p["lengthGate"], config.LEN_GATE)
        self.assertEqual(p["enforceLengthGate"], config.ENFORCE_LENGTH_GATE)

    def test_temperature_is_run_novel_real_value(self):
        """run_novel.TEMPERATURE 是 0.3，样稿里的 0.7 是假的。"""
        self.assertEqual(C.default_pipeline()["temperature"], 0.3)
        self.assertEqual(C.default_pipeline()["requestTimeoutSec"], 1200)

    def test_stages_seven_and_dossier_art_on(self):
        stages = C.default_stages()
        self.assertEqual(len(stages), 7)
        self.assertEqual(list(stages), [s[0] for s in C.STAGE_ORDER])
        self.assertTrue(stages["dossier"])
        self.assertTrue(stages["art"])
        self.assertNotIn("cover", stages)
        self.assertNotIn("immersive", stages)
        self.assertTrue(stages["recap"])

    def test_readonly_has_five_items(self):
        self.assertEqual(len(C.READONLY_ITEMS), 5)
        for item in C.READONLY_ITEMS:
            self.assertTrue(item["label"] and item["value"] and item["note"])


class Merge(PathIsolation):
    def test_missing_files_give_defaults_and_write_nothing(self):
        self.assertEqual(C.effective_ui(), C.default_ui())
        self.assertEqual(C.effective_pipeline()["stages"], C.default_stages())
        self.assertFalse(C.UI_PATH.exists())
        self.assertFalse(C.PIPELINE_PATH.exists())

    def test_file_overrides_default_and_unknown_keys_dropped(self):
        C.UI_PATH.write_text(json.dumps(
            {"gridCols": 2, "bogus": 1}), encoding="utf-8")
        ui = C.effective_ui()
        self.assertEqual(ui["gridCols"], 2)
        self.assertNotIn("bogus", ui)
        self.assertEqual(ui["theme"], "gold")

    def test_corrupt_file_falls_back_to_defaults(self):
        C.UI_PATH.write_text("{not json", encoding="utf-8")
        self.assertEqual(C.effective_ui()["gridCols"], 3)

    def test_stages_partial_merge(self):
        C.PIPELINE_PATH.write_text(json.dumps(
            {"stages": {"dossier": False}}), encoding="utf-8")
        stages = C.effective_pipeline()["stages"]
        self.assertFalse(stages["dossier"])
        self.assertTrue(stages["recap"])       # 没写的键保持默认

    def test_write_json_atomic_leaves_no_tmp(self):
        C.write_json_atomic(C.UI_PATH, {"a": 1})
        self.assertTrue(C.UI_PATH.exists())
        self.assertFalse(C.UI_PATH.with_suffix(".json.tmp").exists())
        self.assertEqual(json.loads(C.UI_PATH.read_text(encoding="utf-8")), {"a": 1})


class TaxonomyValidation(unittest.TestCase):
    def test_sample_passes(self):
        self.assertEqual(C.validate_taxonomy(sample_taxonomy()), [])

    def test_empty_dimensions(self):
        problems = C.validate_taxonomy({"dimensions": {}})
        self.assertTrue(any("dimensions" in p for p in problems))

    def test_empty_options(self):
        tax = sample_taxonomy()
        tax["dimensions"]["channel"]["options"] = []
        self.assertTrue(any("options 不能为空" in p for p in C.validate_taxonomy(tax)))

    def test_duplicate_options(self):
        tax = sample_taxonomy()
        tax["dimensions"]["channel"]["options"] = ["男频", "男频"]
        self.assertTrue(any("重复" in p for p in C.validate_taxonomy(tax)))

    def test_disabled_must_be_subset(self):
        tax = sample_taxonomy()
        tax["dimensions"]["channel"]["disabled_options"] = ["不存在的词"]
        self.assertTrue(any("disabled_options" in p for p in C.validate_taxonomy(tax)))

    def test_empty_rule_hint(self):
        tax = sample_taxonomy()
        tax["dimensions"]["channel"]["rule_hint"] = "  "
        self.assertTrue(any("rule_hint" in p for p in C.validate_taxonomy(tax)))

    def test_boolean_dimension_needs_no_options(self):
        tax = sample_taxonomy()
        tax["dimensions"]["has_world_hop"] = {
            "label": "中后期跨界换地图", "type": "boolean",
            "rule_hint": "跨位面远征填 true，同世界闭环填 false",
        }
        self.assertEqual(C.validate_taxonomy(tax), [])

    def test_real_taxonomy_file_passes(self):
        real = json.loads(
            (Path(__file__).resolve().parent.parent / "配置" / "taxonomy.json")
            .read_text(encoding="utf-8"))
        self.assertEqual(C.validate_taxonomy(real), [])
        self.assertIsInstance(real["dimensions"], dict)

    def test_pools_empty_and_duplicate(self):
        tax = sample_taxonomy()
        tax["dimensions"]["primary_genre"]["pools"] = {"男频": ["玄幻", "玄幻"]}
        self.assertTrue(any("重复" in p for p in C.validate_taxonomy(tax)))
        tax["dimensions"]["primary_genre"]["pools"] = {"男频": []}
        self.assertTrue(any("不能为空" in p for p in C.validate_taxonomy(tax)))


class UiValidation(unittest.TestCase):
    def test_good(self):
        self.assertEqual(C.validate_ui({"gridCols": 2, "fontSize": "大"}), [])

    def test_grid_cols_range(self):
        for bad in (0, 5, "3", True, 2.5):
            self.assertTrue(C.validate_ui({"gridCols": bad}))

    def test_font_size_enum(self):
        self.assertTrue(C.validate_ui({"fontSize": "base"}))

    def test_poll_bounds(self):
        self.assertTrue(C.validate_ui({"pollRunningMs": 100}))
        self.assertEqual(C.validate_ui({"pollRunningMs": 2000}), [])

    def test_unknown_key_rejected(self):
        self.assertTrue(any("没有这个键" in p for p in C.validate_ui({"grid_cols": 3})))

    def test_dim_colors_hex(self):
        self.assertEqual(C.validate_ui({"dimColors": {"channel": "#d4b483"}}), [])
        self.assertTrue(C.validate_ui({"dimColors": {"channel": "red"}}))

    def test_filter_dims_unknown_dimension(self):
        problems = C.validate_ui({"filterDims": ["channel", "nope"]},
                                 sample_taxonomy())
        self.assertTrue(any("nope" in p for p in problems))


class PipelineValidation(unittest.TestCase):
    def test_good(self):
        self.assertEqual(C.validate_pipeline(C.default_pipeline()), [])

    def test_min_must_be_below_max(self):
        self.assertTrue(C.validate_pipeline(
            {"targetWordsMin": 800, "targetWordsMax": 700}))

    def test_floor_above_threshold(self):
        self.assertTrue(C.validate_pipeline(
            {"qualityFloor": 90, "rewriteThreshold": 75}))

    def test_temperature_range(self):
        self.assertTrue(C.validate_pipeline({"temperature": 3}))
        self.assertEqual(C.validate_pipeline({"temperature": 0.3}), [])

    def test_unknown_stage(self):
        self.assertTrue(C.validate_pipeline({"stages": {"narrate": True}}))

    def test_stage_value_must_be_bool(self):
        self.assertTrue(C.validate_pipeline({"stages": {"recap": "yes"}}))


class Update(PathIsolation):
    def test_taxonomy_write_asks_for_retag(self):
        result = C.update_section("taxonomy", sample_taxonomy())
        self.assertTrue(result["needsRetag"])
        self.assertTrue(C.TAXONOMY_PATH.exists())

    def test_taxonomy_invalid_does_not_write(self):
        tax = sample_taxonomy()
        tax["dimensions"]["channel"]["rule_hint"] = ""
        with self.assertRaises(C.ConfigError) as ctx:
            C.update_section("taxonomy", tax)
        self.assertFalse(ctx.exception.readonly)
        self.assertFalse(C.TAXONOMY_PATH.exists())

    def test_ui_write_merges_and_stamps(self):
        C.update_section("ui", {"gridCols": 2})
        saved = json.loads(C.UI_PATH.read_text(encoding="utf-8"))
        self.assertEqual(saved["gridCols"], 2)
        self.assertEqual(saved["theme"], "gold")       # 没传的键保留默认
        self.assertIn("updatedAt", saved)

    def test_model_write_updates_service(self):
        C.update_section("model", {"active": "qwen4_35b"})
        saved = json.loads(C.SERVICE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(saved["model"], "qwen4_35b")
        self.assertEqual(C.model_summary()["active"], "qwen4_35b")

    def test_model_rejects_unknown_profile(self):
        with self.assertRaises(C.ConfigError):
            C.update_section("model", {"active": "不存在的模型"})

    def test_ui_invalid_does_not_write(self):
        with self.assertRaises(C.ConfigError):
            C.update_section("ui", {"gridCols": 9})
        self.assertFalse(C.UI_PATH.exists())

    def test_pipeline_and_stages_share_file(self):
        C.update_section("stages", {"dossier": False})
        C.update_section("pipeline", {"targetWordsMin": 500})
        saved = json.loads(C.PIPELINE_PATH.read_text(encoding="utf-8"))
        self.assertFalse(saved["stages"]["dossier"])
        self.assertEqual(saved["targetWordsMin"], 500)

    def test_readonly_section_rejected(self):
        with self.assertRaises(C.ConfigError) as ctx:
            C.update_section("readonly", {"chunkBase": "1 基"})
        self.assertTrue(ctx.exception.readonly)

    def test_unknown_section(self):
        with self.assertRaises(C.ConfigError):
            C.update_section("nonsense", {})


class Reset(PathIsolation):
    def test_reset_ui_and_pipeline(self):
        C.update_section("ui", {"gridCols": 1})
        C.update_section("pipeline", {"targetWordsMin": 600})
        C.reset_section("ui")
        C.reset_section("pipeline")
        self.assertEqual(C.effective_ui()["gridCols"], 3)
        self.assertEqual(C.effective_pipeline()["targetWordsMin"], 450)

    def test_reset_all(self):
        C.update_section("ui", {"gridCols": 1})
        result = C.reset_section("all")
        self.assertTrue(result["restored"])
        self.assertEqual(C.effective_ui()["gridCols"], 3)

    def test_reset_taxonomy_clears_tag_cache_only(self):
        C.TAXONOMY_PATH.write_text(json.dumps(sample_taxonomy()), encoding="utf-8")
        (Path(config.TAGS_DIR) / "打标结果明细.jsonl").write_text("{}", encoding="utf-8")
        (Path(config.TAGS_DIR) / "打标结果汇总.csv").write_text("x", encoding="utf-8")
        result = C.reset_section("taxonomy")
        self.assertFalse(result["restored"])
        self.assertEqual(result["cleared"], 2)
        self.assertTrue(C.TAXONOMY_PATH.exists())      # 词表本身不动
        self.assertFalse((Path(config.TAGS_DIR) / "打标结果汇总.csv").exists())

    def test_clear_tag_cache_missing_files_is_zero(self):
        self.assertEqual(C.clear_tag_cache(), 0)

    def test_reset_unknown(self):
        with self.assertRaises(C.ConfigError):
            C.reset_section("taxonomy2")


class FilterDims(PathIsolation):
    def test_index_includes_pools(self):
        index = C.filter_dim_index(sample_taxonomy())
        self.assertEqual(index["男频"], "channel")
        self.assertEqual(index["玄幻"], "primary_genre")

    def test_none_means_all(self):
        self.assertEqual(C.filter_visible_tags(["男频", "玄幻"]),
                         ["男频", "玄幻"])

    def test_subset_filters_by_dimension(self):
        C.UI_PATH.write_text(json.dumps({"filterDims": ["channel"]}), encoding="utf-8")
        C.TAXONOMY_PATH.write_text(json.dumps(sample_taxonomy()), encoding="utf-8")
        tags = ["男频", "玄幻", "手工标签"]
        self.assertEqual(C.filter_visible_tags(tags),
                         ["男频", "手工标签"])   # 查不到维度的标签不能藏

    def test_unknown_dim_names_do_not_crash(self):
        C.UI_PATH.write_text(json.dumps({"filterDims": ["ghost"]}), encoding="utf-8")
        C.TAXONOMY_PATH.write_text(json.dumps(sample_taxonomy()), encoding="utf-8")
        self.assertEqual(C.filter_visible_tags(["男频"]), [])


if __name__ == "__main__":
    unittest.main()
