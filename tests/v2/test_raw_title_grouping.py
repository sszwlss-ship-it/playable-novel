"""四步流程 v2 第一步：原始书名初分组测试（不清洗、直接分组名单、可落库）."""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from chuanshu.pipelines.raw_title_grouping import (
    build_raw_entries,
    group_raw_titles,
)


class _FakeLLM:
    def __init__(self, outputs: list[str]):
        self.outputs = list(outputs)
        self.calls: list[dict] = []

    def generate_text(self, messages, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        idx = min(len(self.calls) - 1, len(self.outputs) - 1)
        return self.outputs[idx], {}


class RawTitleGroupingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_entries_keep_raw_filename_untouched(self) -> None:
        raws = ["www.soushu2025.com@《次元轮回：开局成为空我！》1-1180.txt", "★★书名★★(完本).txt", ""]
        entries = build_raw_entries(raws)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["filename"], raws[0])
        self.assertEqual(entries[1]["filename"], raws[1])
        self.assertTrue(entries[0]["id"].startswith("raw_"))

    def test_group_by_raw_names_only_and_no_cleaning(self) -> None:
        raws = [
            "www.soushu2025.com@《次元轮回：开局成为空我！》1-1180.txt",
            "次元轮回：开局成为空我（精校全本）.txt",
            "完全不相关的书.txt",
            "另一本同名异书.txt",
        ]
        entries = build_raw_entries(raws)
        a, b, c, d = [e["id"] for e in entries]
        out = json.dumps({
            "groups": [
                {"ids": [a, b], "reason": "同名不同标点版本"},
                {"ids": [c, "raw_not_exist"], "reason": "非法 id 应被丢弃"},
                {"ids": [d], "reason": "单本不应输出"},
            ]
        }, ensure_ascii=False)
        llm = _FakeLLM([out])
        result = group_raw_titles(raws, llm, batch_size=200, root_dir=self.root)
        self.assertEqual(result["stats"]["files"], 4)
        self.assertEqual(result["stats"]["groups"], 1)
        self.assertEqual(result["stats"]["singletons"], 2)
        self.assertEqual(result["groups"][0]["member_ids"], sorted([a, b]))
        self.assertEqual(result["groups"][0]["raw_names"], [raws[0], raws[1]])
        # 传给模型的是原始文件名，没有任何清洗后的字段
        payload = json.loads(llm.calls[0]["messages"][1]["content"])
        self.assertEqual([x["filename"] for x in payload["files"]], raws)
        self.assertNotIn("clean_title", llm.calls[0]["messages"][1]["content"])
        self.assertNotIn("stem", llm.calls[0]["messages"][1]["content"])

    def test_batching_and_overlapping_groups_merged(self) -> None:
        raws = ["a.txt", "b.txt", "c.txt", "d.txt"]
        entries = build_raw_entries(raws)
        a, b, c, d = [e["id"] for e in entries]
        llm = _FakeLLM([
            json.dumps({"groups": [{"ids": [a, b], "reason": "r1"}]}, ensure_ascii=False),
            json.dumps({"groups": [{"ids": [c, d], "reason": "r2"}]}, ensure_ascii=False),
        ])
        result = group_raw_titles(raws, llm, batch_size=2, root_dir=self.root)
        self.assertEqual(result["stats"]["batches"], 2)
        self.assertEqual(len(llm.calls), 2)
        self.assertEqual(sorted(g["member_ids"] for g in result["groups"]), sorted([sorted([a, b]), sorted([c, d])]))

        # 同一 id 被放进两组时应合并，不能一人多组
        llm2 = _FakeLLM([json.dumps({"groups": [
            {"ids": [a, b]}, {"ids": [b, c]},
        ]}, ensure_ascii=False)])
        result2 = group_raw_titles(raws, llm2, batch_size=200, root_dir=self.root)
        self.assertEqual(len(result2["groups"]), 1)
        self.assertEqual(result2["groups"][0]["member_ids"], sorted([a, b, c]))

    def test_extracts_authors_only_when_explicit_in_filename(self) -> None:
        raws = [
            "综影：开局胜天半子，我一路狂飙 作者：康巴汉子.txt",
            "没有署名的书.txt",
        ]
        entries = build_raw_entries(raws)
        a, b = [e["id"] for e in entries]
        out = json.dumps(
            {
                "authors": {a: "康巴汉子", b: "未知", "raw_not_exist": "某人"},
                "groups": [],
            },
            ensure_ascii=False,
        )
        result = group_raw_titles(raws, _FakeLLM([out]), batch_size=200, root_dir=self.root)
        by_id = {e["id"]: e for e in result["entries"]}
        self.assertEqual(by_id[a]["author"], "康巴汉子")
        self.assertEqual(by_id[b]["author"], "")
        self.assertEqual(result["batches"][0]["authors"], 1)

    def test_llm_failure_returns_empty_groups_not_legacy_rules(self) -> None:
        raws = ["同名.txt", "同名.txt"]
        class _BoomLLM:
            def generate_text(self, messages, **kwargs):
                raise RuntimeError("offline")
        result = group_raw_titles(raws, _BoomLLM(), batch_size=200, root_dir=self.root)
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["stats"]["singletons"], 2)
        self.assertEqual(result["batches"][0]["error"], "RuntimeError: offline")

if __name__ == "__main__":
    unittest.main()
