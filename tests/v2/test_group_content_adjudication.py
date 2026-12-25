"""四步流程 v2 第三步：模型只看不重复内容做组内正文/番外/误放/合并判定测试."""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from chuanshu.pipelines.content_dedup_manifest import clean_content_and_build_manifest
from chuanshu.pipelines.group_content_adjudication import (
    adjudicate_group_contents,
    build_adjudication_payload,
    write_adjudication_file,
)


class _FakeLLM:
    def __init__(self, output: str = "", fail: Exception | None = None):
        self.output = output
        self.fail = fail
        self.calls: list[dict] = []

    def generate_text(self, messages, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        if self.fail is not None:
            raise self.fail
        return self.output, {}


def _book_a() -> str:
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
                f"他们在城南旧宅翻出一册账簿，逐页核对每笔银钱的来路与去处；灯下纸页发黄，字迹却仍清楚。"
            ) * 5
        if i in (3, 4):
            body += "\n" + dup_para
        chapters.append(f"第{i}章 线索{i}\n{ad}\n{body}")
    return "\n\n".join(chapters)


def _book_b() -> str:
    chapters = []
    for i in range(1, 9):
        body = (
            f"番外第{i}篇：林青与苏婉在春日集市买灯，遇到一位自称旧友的旅人，说起十年前一桩未结的旧案。"
            f"两人沿河走了很久，直到夜深才回到药铺，把今日见闻记在册子背面。"
        ) * 4
        chapters.append(f"番外{i} 春日集市{i}\n{body}")
    return "\n\n".join(chapters)


def _book_c() -> str:
    chapters = []
    for i in range(1, 9):
        body = (
            f"星际第{i}章：战舰穿过小行星带，领航员在休眠舱前核对了第{i}份星图，发现坐标被人改动。"
            f"舰长下令全舰静默，等待下一次跃迁窗口。"
        ) * 4
        chapters.append(f"第{i}章 星图{i}\n{body}")
    return "\n\n".join(chapters)


class GroupContentAdjudicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _results(self) -> list[dict]:
        return [
            clean_content_and_build_manifest(_book_a(), source_name="www.biquge.com@主本1-1180.txt"),
            clean_content_and_build_manifest(_book_b(), source_name="主本番外合集.txt"),
            clean_content_and_build_manifest(_book_c(), source_name="星际争锋.txt"),
        ]

    def test_payload_contains_only_unique_content(self) -> None:
        results = self._results()
        payload = build_adjudication_payload(results)
        text = json.dumps(payload, ensure_ascii=False)
        self.assertEqual(len(payload["files"]), 3)
        # 清单指向的不重复内容出现在 payload
        self.assertIn("林青在雨夜进城", text)
        self.assertIn("番外第1篇", text)
        # 第二步已剔除的重复长段落不得出现在给模型的输入里
        self.assertNotIn("被下载站重复粘贴的长段落", text)
        self.assertEqual(payload["files"][0]["source_name"], "www.biquge.com@主本1-1180.txt")
        self.assertGreaterEqual(payload["files"][0]["removed_summary"]["removed_blocks"], 1)
        # 给模型补充章节范围证据，便于区分分段本与完整本
        cr = payload["files"][0]["chapter_range"]
        self.assertEqual(cr["unique_chapters"], payload["files"][0]["unique_block_total"])
        self.assertTrue(cr["first_chapter"])
        self.assertTrue(cr["last_chapter"])

    def test_adjudicate_valid_decision(self) -> None:
        results = self._results()
        payload = build_adjudication_payload(results)
        f1, f2, f3 = [f["file_id"] for f in payload["files"]]
        out = json.dumps(
            {
                "canonical_file_id": f1,
                "files": [
                    {"file_id": f1, "role": "main", "keep": True, "reason": "主线完整"},
                    {"file_id": f2, "role": "extra", "keep": True, "reason": "番外合集"},
                    {"file_id": f3, "role": "misplaced", "keep": False, "reason": "星际题材与本书无关"},
                ],
                "merge_plan": {
                    "primary_file_id": f1,
                    "append_files": [{"file_id": f2, "position": "after_main", "as": "extra", "reason": "番外附主本后"}],
                    "exclude_files": [f3],
                },
                "misplaced_files": [f3],
                "needs_review": False,
            },
            ensure_ascii=False,
        )
        llm = _FakeLLM(out)
        res = adjudicate_group_contents(results, llm, root_dir=self.root)
        self.assertTrue(res["ok"])
        self.assertFalse(res["needs_review"])
        self.assertEqual(res["canonical_file_id"], f1)
        self.assertEqual(res["merge_plan"]["primary_file_id"], f1)
        # 番外不并入正文，即使模型放进 append_files 也要被规范化剔除
        self.assertEqual(res["merge_plan"]["append_files"], [])
        self.assertEqual(res["merge_plan"]["exclude_files"], [f3])
        self.assertEqual(res["misplaced_files"], [f3])
        roles = {x["file_id"]: x["role"] for x in res["files"]}
        self.assertEqual(roles[f1], "main")
        self.assertEqual(roles[f2], "extra")
        self.assertEqual(roles[f3], "misplaced")
        # 模型看到的是不重复内容
        user_msg = llm.calls[0]["messages"][1]["content"]
        self.assertNotIn("被下载站重复粘贴的长段落", user_msg)

    def test_only_same_work_versions_allowed_in_append_files(self) -> None:
        results = self._results()
        payload = build_adjudication_payload(results)
        f_main, f_dup, f_fan = [f["file_id"] for f in payload["files"]]
        out = json.dumps(
            {
                "canonical_file_id": f_main,
                "files": [
                    {"file_id": f_main, "role": "main", "keep": True, "reason": "主线完整"},
                    {"file_id": f_dup, "role": "duplicate", "keep": True, "reason": "同书分段版本"},
                    {"file_id": f_fan, "role": "fanwork", "keep": True, "reason": "同题材同人独立作品"},
                ],
                "merge_plan": {
                    "primary_file_id": f_main,
                    "append_files": [
                        {"file_id": f_dup, "position": "after_main", "as": "duplicate", "reason": "同书版本补全"},
                        {"file_id": f_fan, "position": "after_main", "as": "fanwork", "reason": "模型误放番外进合并"},
                    ],
                    "exclude_files": [],
                },
                "misplaced_files": [],
                "needs_review": False,
            },
            ensure_ascii=False,
        )
        res = adjudicate_group_contents(results, _FakeLLM(out), root_dir=self.root)
        self.assertTrue(res["ok"])
        self.assertFalse(res["needs_review"])
        self.assertEqual([x["file_id"] for x in res["merge_plan"]["append_files"]], [f_dup])
        self.assertEqual(res["merge_plan"]["append_files"][0]["as"], "duplicate")
        roles = {x["file_id"]: x["role"] for x in res["files"]}
        self.assertEqual(roles[f_fan], "fanwork")

    def test_invalid_output_marked_for_review(self) -> None:
        results = self._results()
        payload = build_adjudication_payload(results)
        f1 = payload["files"][0]["file_id"]
        out = json.dumps(
            {
                "canonical_file_id": "f_not_exist",
                "files": [{"file_id": f1, "role": "weird_role"}],
                "merge_plan": {"primary_file_id": "f_not_exist", "append_files": [{"file_id": "x"}], "exclude_files": ["x"]},
                "needs_review": False,
            },
            ensure_ascii=False,
        )
        res = adjudicate_group_contents(results, _FakeLLM(out), root_dir=self.root)
        self.assertTrue(res["needs_review"])
        self.assertEqual(res["misplaced_files"], [])
        # 模型漏报的文件被标记 unknown 且必须复核
        self.assertTrue(any(x["role"] == "unknown" for x in res["files"]))

    def test_llm_failure_returns_review_not_crash(self) -> None:
        results = self._results()
        res = adjudicate_group_contents(results, _FakeLLM(fail=RuntimeError("offline")), root_dir=self.root)
        self.assertFalse(res["ok"])
        self.assertTrue(res["needs_review"])
        self.assertIn("RuntimeError", res["error"])
        self.assertEqual(res["merge_plan"]["primary_file_id"], "")

    def test_single_file_group_skips_llm(self) -> None:
        results = [self._results()[0]]
        llm = _FakeLLM("should not be called")
        res = adjudicate_group_contents(results, llm, root_dir=self.root)
        self.assertTrue(res["ok"])
        self.assertEqual(len(llm.calls), 0)
        self.assertEqual(res["canonical_file_id"], build_adjudication_payload(results)["files"][0]["file_id"])

    def test_write_adjudication_file(self) -> None:
        res = {"ok": True, "canonical_file_id": "f_x"}
        path = write_adjudication_file(res, self.root / "adj.json")
        self.assertEqual(json.loads(pathlib.Path(path).read_text(encoding="utf-8")), res)


if __name__ == "__main__":
    unittest.main()
