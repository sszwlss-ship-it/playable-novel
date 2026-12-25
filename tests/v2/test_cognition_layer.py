"""馆长认知层测试：实时工作台快照、流程/提示词按需注入、自然流式对话、动作请求仍走安全链路."""

from __future__ import annotations

import json
import pathlib
import queue
import tempfile
import unittest

from chuanshu.assistant.cognition import LibraryCognition
from chuanshu.assistant.engine import AssistantEngine
from chuanshu.llm.driver import STREAMABLE_PURPOSES, LocalLLMDriver
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import EventHub, TaskScheduler


class _ComfyStub:
    def free_vram(self) -> bool:
        return True


class CognitionLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        (self.root / "数据").mkdir()
        prompts = self.root / "配置" / "prompts"
        prompts.mkdir(parents=True)
        (prompts / "recap_tap1.md").write_text("测试脉络提示词：结构化五幕_RECAP_PROMPT_XYZ", encoding="utf-8")
        (prompts / "cognition_steward.md").write_text("你是测试馆长，说话自然直接。", encoding="utf-8")
        self.db = Db(self.root / "chuanshu.db")
        self.captured: list[list[dict[str, str]]] = []

        def streamer(messages, _temp):
            self.captured.append(messages)
            yield "目前"
            yield "馆里"
            yield "正常"

        self.blobs = BlobStore(self.db, self.root / "数据")
        self.exts = ExtensionManager(self.db)
        self.llm = LocalLLMDriver(
            self.db,
            active_model="qwen4_35b",
            mock_streamer=streamer,
            root_dir=self.root,
        )
        self.hub = EventHub()
        self.scheduler = TaskScheduler(self.db, self.blobs, self.exts, self.llm, _ComfyStub(), self.root, self.hub)
        self.engine = AssistantEngine(self.db, self.exts, self.llm, self.scheduler, self.hub, blobs=self.blobs)
        self._seed_library()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _seed_library(self) -> None:
        sha = "a" * 64
        with self.db.write() as conn:
            conn.execute(
                "INSERT INTO blobs (sha256, media_type, ext, byte_size, rel_path) VALUES (?,?,?,?,?)",
                (sha, "text/plain", "txt", 128, "a.txt"),
            )
            conn.execute("INSERT INTO series (series_id, name) VALUES (?, ?)", ("series_cog_1", "测试书系"))
            conn.execute(
                """INSERT INTO works (work_id, series_id, title, author, active_edition_id, logline, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("work_cog_1", "series_cog_1", "测试真书", "测试作者", "edition_cog_1", "一本用于验证认知层的书", "2026-12-21T00:00:00Z", "2026-12-21T00:00:00Z"),
            )
            conn.execute(
                """INSERT INTO editions (edition_id, work_id, original_filename, raw_sha256, char_count, chapter_count, edition_role)
                   VALUES (?,?,?,?,?,?,?)""",
                ("edition_cog_1", "work_cog_1", "测试真书.txt", sha, 12000, 12, "spine"),
            )
            conn.execute(
                """INSERT INTO chunks (chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest,
                                       recap_title, recap_markdown, recap_state)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                ("chunk_cog_1", "edition_cog_1", 0, 1, 40, 12000, "digest-1", "开篇风波", "主角在雨夜进城。", "draft_ready"),
            )
            conn.execute(
                """INSERT INTO chunks (chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest, recap_state)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("chunk_cog_2", "edition_cog_1", 1, 41, 80, 12000, "digest-2", "pending"),
            )
        self.scheduler.enqueue_task("work_cog_1", "recap", chunk_idx=1, priority=80)

    def test_snapshot_contains_full_library_state_and_targeted_prompt(self):
        cog = self.engine.cognition
        self.assertIsInstance(cog, LibraryCognition)
        bundle = cog.build_context("故事脉络是怎么做的？提示词是什么？", work_id="work_cog_1")
        text = bundle["text"]
        self.assertIn("测试真书", text)
        self.assertIn("故事脉络已确认", text)
        self.assertIn("任务明细", text)
        self.assertIn("排队", text)
        self.assertIn("_RECAP_PROMPT_XYZ", text)
        self.assertIn("公开流程说明", text)
        self.assertIn("read_prompt", bundle["loaded"])

    def test_status_question_uses_cognition_chat_with_real_facts_and_streams(self):
        sub = self.hub.subscribe()
        res = self.engine.chat(role="steward", message="现在图书馆在做什么，下一步做什么？")
        try:
            events = []
            while True:
                try:
                    events.append(sub.get_nowait())
                except queue.Empty:
                    break
        finally:
            self.hub.unsubscribe(sub)
        self.assertEqual(res.get("reply"), "目前馆里正常")
        self.assertTrue(res.get("cognitive_snapshot"))
        messages = self.captured[-1]
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("测试馆长", messages[0]["content"])
        user_block = messages[-1]["content"]
        self.assertIn("测试真书", user_block)
        self.assertIn("任务明细", user_block)
        self.assertIn("现在图书馆在做什么", user_block)
        rows = self.db.read_conn().execute(
            "SELECT purpose, target, ok FROM model_calls WHERE purpose='assistant_cognitive_chat'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["target"], "steward_cognitive")
        deltas = [d.get("delta") for n, d in events if n == "assistant.token" and d.get("delta")]
        self.assertEqual("".join(deltas), "目前馆里正常")

    def test_prompt_question_injects_effective_prompt(self):
        self.engine.chat(role="steward", message="故事脉络是怎么做的？提示词是什么？")
        user_block = self.captured[-1][-1]["content"]
        self.assertIn("_RECAP_PROMPT_XYZ", user_block)
        self.assertIn("recap_tap1", user_block)

    def test_focused_book_uses_current_edition_before_library_overview_details(self):
        with self.db.write() as conn:
            conn.execute(
                "UPDATE works SET synopsis_digest = ? WHERE work_id = 'work_cog_1'",
                (json.dumps({"synopsis": "主角寻找失踪的船员", "partial": True}),),
            )
            conn.execute(
                """INSERT INTO editions (edition_id, work_id, original_filename, raw_sha256)
                   VALUES ('edition_old', 'work_cog_1', '旧版.txt', ?)""",
                ("a" * 64,),
            )
            conn.executemany(
                """INSERT INTO volume_recaps (volume_recap_id, work_id, edition_id, volume_no, recap_text)
                   VALUES (?, 'work_cog_1', ?, 1, ?)""",
                [
                    ("old_recap", "edition_old", "旧版卷摘要"),
                    ("new_recap", "edition_cog_1", "新版卷摘要"),
                ],
            )
        bundle = self.engine.cognition.build_context(
            "这本书讲了什么？", work_id="work_cog_1", max_context_chars=320,
        )
        self.assertIn("总纲（根据已整理的章节生成）：主角寻找失踪的船员", bundle["text"])
        self.assertIn("新版卷摘要", bundle["text"])
        self.assertNotIn("旧版卷摘要", bundle["text"])

    def test_world_search_matches_short_name_and_alias(self):
        with self.db.write() as conn:
            conn.execute(
                "INSERT INTO universes (universe_id, name, aliases_json) VALUES (?, ?, ?)",
                ("uni_test", "海港宇宙", json.dumps(["雾城"])),
            )
            conn.execute(
                "INSERT INTO work_universes (work_id, universe_id, role) VALUES ('work_cog_1', 'uni_test', 'primary')",
            )
        for query in ("海港", "雾城里有什么书", "UNI_TEST"):
            with self.subTest(query=query):
                result = self.engine.execute_l1_action("search_library_works", {"query": query})
                items = result["data"]["items"]
                self.assertEqual([item["work_id"] for item in items], ["work_cog_1"])
                self.assertEqual(items[0]["matched_universes"], ["海港宇宙"])
        self.engine.chat(role="steward", message="雾城里有什么书？")
        prompt = self.captured[-1][-1]["content"]
        self.assertIn("《测试真书》｜海港宇宙", prompt)

    def test_action_request_executes_autonomously_without_card(self):
        before = bool(getattr(self.engine.scheduler, "paused", False))
        res = self.engine.chat(role="steward", message="帮我暂停队列")
        self.assertEqual(self.captured, [], "动作请求不应误走认知层自由生成")
        self.assertNotIn("l2_action_card", res, "三级权限取消后不应再返回 L2 确认卡")
        self.assertTrue(res.get("autonomous_executed"))
        self.assertTrue(bool(getattr(self.engine.scheduler, "paused", False)))
        self.assertNotEqual(before, bool(getattr(self.engine.scheduler, "paused", False)))
        self.assertIn("已经处理", res.get("reply", ""))

    def test_cognitive_purpose_is_streamable(self):
        self.assertIn("assistant_cognitive_chat", STREAMABLE_PURPOSES)


if __name__ == "__main__":
    unittest.main()
