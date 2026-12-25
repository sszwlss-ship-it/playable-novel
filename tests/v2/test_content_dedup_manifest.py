"""四步流程 v2 第二步：正文清洗去重 + 唯一内容清单测试."""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from chuanshu.pipelines.content_dedup_manifest import (
    build_group_manifest,
    clean_content_and_build_manifest,
    write_group_manifest_file,
    write_manifest_files,
)


def _make_book() -> str:
    ad = "天才一秒记住本站域名 www.biquge-test.com 最快更新"
    dup_body = (
        "第一段正文讲述林青在雨夜进城，提刀走过长街，敲开一间药铺的门。"
        "第二段正文写苏婉掌柜递给他一盏旧灯，说这盏灯照过三个人的命。"
        "第三段正文写两人约定天亮之前不许提任何人的名字，以免被城外的耳目听见。"
        "第四段正文写雨声渐小，巷口传来马蹄声，林青把灯芯压低，等门外的人先开口。"
    ) * 6
    dup_para = "这是一段被下载站重复粘贴的长段落，用来验证算法只保留第一次出现的位置，不在后面重复给模型看，避免影响辨别。"
    chapters = []
    for i in range(1, 9):
        if i in (1, 2):
            body = dup_body
        else:
            body = (
                f"第{i}章专属正文：林青在城中查到第{i}条线索，与苏婉核对旧账，发现幕后之人换了名字。"
                f"他们在城南旧宅翻出一册账簿，逐页核对每笔银钱的来路与去处；灯下纸页发黄，字迹却仍清楚，"
                f"每一笔都指向同一条暗巷与同一个代号。苏婉把关键几页抄下收好，林青则去码头打听第{i}条线索的证人。"
            ) * 5
        if i in (3, 4):
            body += "\n" + dup_para
        chapters.append(f"第{i}章 线索{i}\n{ad}\n{body}")
    return "\n\n".join(chapters)


class ContentDedupManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_dedup_chapters_and_paragraphs_with_manifest(self) -> None:
        raw_name = "www.soushu2025.com@《测试书》1-1180.txt"
        raw = _make_book()
        res = clean_content_and_build_manifest(raw, source_name=raw_name)
        manifest = res["manifest"]
        cleaned = res["cleaned_text"]

        # 书名/原始文件名保持不变
        self.assertEqual(manifest["source_name"], raw_name)
        self.assertEqual(manifest["title_policy"], "book_title_unchanged")

        # 广告清洗生效，重复的第二章被整章剔除
        self.assertNotIn("www.biquge-test.com", cleaned)
        removed = manifest["removed_blocks"]
        dup_chapters = [x for x in removed if x["kind"] == "duplicate_chapter"]
        self.assertEqual(len(dup_chapters), 1)
        self.assertEqual(dup_chapters[0]["chapter_title"], "第2章 线索2")
        self.assertTrue(dup_chapters[0]["duplicate_of"].startswith("ub_"))

        # 重复长段落只保留首次出现
        dup_paras = [x for x in removed if x["kind"] == "duplicate_paragraph"]
        self.assertEqual(len(dup_paras), 1)
        self.assertIn("重复粘贴的长段落", dup_paras[0]["preview"])

        # unique_blocks 行范围对应 cleaned_text 中真实内容，且提示词可按清单只读这些块
        lines = cleaned.split("\n")
        self.assertGreaterEqual(len(manifest["unique_blocks"]), 7)
        for blk in manifest["unique_blocks"]:
            self.assertGreaterEqual(blk["line_start"], 1)
            self.assertLessEqual(blk["line_end"], len(lines))
            segment = "\n".join(lines[blk["line_start"] - 1 : blk["line_end"]])
            self.assertTrue(segment.strip())
            self.assertGreater(blk["chars"], 0)
        self.assertIn("unique_blocks", manifest["read_policy"])
        self.assertEqual(manifest["stats"]["duplicate_chapters_removed"], 1)
        self.assertEqual(manifest["stats"]["duplicate_paragraphs_removed"], 1)

    def test_write_manifest_files_keeps_raw_source_name(self) -> None:
        raw_name = "www.xxx.net@测试书（精校全本）.txt"
        res = clean_content_and_build_manifest(_make_book(), source_name=raw_name)
        paths = write_manifest_files(res, self.root / "step2")
        m = json.loads(pathlib.Path(paths["manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(m["source_name"], raw_name)
        self.assertTrue(pathlib.Path(paths["clean_path"]).read_text(encoding="utf-8"))
        self.assertTrue(pathlib.Path(paths["manifest_path"]).name.startswith("www.xxx.net@"))
        self.assertNotIn("clean_title", json.dumps(m, ensure_ascii=False))

    def test_group_manifest_aggregates_files(self) -> None:
        r1 = clean_content_and_build_manifest(_make_book(), source_name="a.txt")
        r2 = clean_content_and_build_manifest(_make_book(), source_name="b.txt")
        gm = build_group_manifest([r1, r2])
        self.assertEqual(gm["stats"]["files"], 2)
        self.assertEqual(len(gm["files"]), 2)
        self.assertEqual(gm["files"][0]["source_name"], "a.txt")
        self.assertTrue(all("unique_blocks" in f for f in gm["files"]))
        out = write_group_manifest_file(gm, self.root / "group_manifest.json")
        loaded = json.loads(pathlib.Path(out).read_text(encoding="utf-8"))
        self.assertEqual(loaded["version"], "flow-v2.step2-group")

    def test_circuit_breaker_does_not_crash(self) -> None:
        # 大量站点广告行触发 detect_and_clean_ads 的 8% 熔断，应降级为只折叠重复块而不是抛错
        ad = "手机阅读请访问 www.example-ad.com 最新章节请访问"
        raw = "\n".join([ad] * 30 + ["第一章 开始", "正文只有很少一段。", ad, "结尾。"])
        res = clean_content_and_build_manifest(raw, source_name="dirty.txt")
        self.assertIn("circuit_breaker_fallback", res["stats"])
        self.assertIsInstance(res["manifest"]["unique_blocks"], list)


if __name__ == "__main__":
    unittest.main()
