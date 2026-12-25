"""四角色专属认知层与自主执行测试：角色数据源、专属模型、红线、老板最高权限、报告与工具边界."""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from chuanshu.assistant.engine import AssistantEngine
from chuanshu.llm.driver import STREAMABLE_PURPOSES, LocalLLMDriver
from chuanshu.llm.routing import resolve_business_route
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db, utc_now_iso
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import EventHub, TaskScheduler


class _ComfyStub:
    def free_vram(self) -> bool:
        return True


class RoleCognitionAutonomyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        (self.root / "数据").mkdir()
        (self.root / "配置" / "prompts").mkdir(parents=True)
        self.db = Db(self.root / "chuanshu.db")
        self.captured: list[list[dict[str, str]]] = []

        def streamer(messages, _temp):
            self.captured.append(messages)
            yield "收到"
            yield "，我来处理"

        self.blobs = BlobStore(self.db, self.root / "数据")
        self.exts = ExtensionManager(self.db)
        self.llm = LocalLLMDriver(self.db, active_model="qwen4_35b", mock_streamer=streamer, root_dir=self.root)
        self.hub = EventHub()
        self.scheduler = TaskScheduler(self.db, self.blobs, self.exts, self.llm, _ComfyStub(), self.root, self.hub)
        self.engine = AssistantEngine(self.db, self.exts, self.llm, self.scheduler, self.hub, blobs=self.blobs)
        self._seed_library()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _seed_library(self) -> None:
        sha1, sha2 = "a" * 64, "b" * 64
        with self.db.write() as conn:
            conn.execute("INSERT INTO blobs (sha256, media_type, ext, byte_size, rel_path) VALUES (?,?,?,?,?)", (sha1, "text/plain", "txt", 128, "a.txt"))
            conn.execute("INSERT INTO blobs (sha256, media_type, ext, byte_size, rel_path) VALUES (?,?,?,?,?)", (sha2, "text/plain", "txt", 128, "b.txt"))
            conn.execute("INSERT INTO series (series_id, name) VALUES (?, ?)", ("series_1", "测试书系"))
            conn.execute("INSERT INTO series (series_id, name) VALUES (?, ?)", ("series_2", "另一个书系"))
            conn.execute(
                """INSERT INTO works (work_id, series_id, title, author, active_edition_id, logline, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("work_1", "series_1", "测试真书", "测试作者", "edition_1", "一本用于验证角色认知层的书", "2026-12-21T00:00:00Z", "2026-12-21T00:00:00Z"),
            )
            conn.execute(
                """INSERT INTO works (work_id, series_id, title, author, active_edition_id, logline, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("work_2", "series_2", "待清洗的书", "", "edition_2", "", "2026-12-21T00:00:00Z", "2026-12-21T00:00:00Z"),
            )
            conn.execute(
                """INSERT INTO editions (edition_id, work_id, original_filename, raw_sha256, char_count, chapter_count, edition_role)
                   VALUES (?,?,?,?,?,?,?)""",
                ("edition_1", "work_1", "测试真书.txt", sha1, 12000, 12, "spine"),
            )
            conn.execute(
                """INSERT INTO editions (edition_id, work_id, original_filename, raw_sha256, char_count, chapter_count, edition_role)
                   VALUES (?,?,?,?,?,?,?)""",
                ("edition_2", "work_2", "待清洗的书.txt", sha2, 8000, 8, "spine"),
            )
            conn.execute(
                """INSERT INTO chunks (chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest,
                                       recap_title, recap_markdown, recap_state, review_source)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                ("chunk_1", "edition_1", 0, 1, 40, 12000, "digest-1", "雨夜入城", "主角在雨夜进城，遇到神秘老人。", "approved", "human_approved"),
            )
            conn.execute(
                """INSERT INTO chunks (chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest, recap_state)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("chunk_2", "edition_1", 1, 41, 80, 12000, "digest-2", "pending"),
            )
            conn.execute(
                """INSERT INTO entities (entity_id, series_id, work_id, entity_type, name, role_tier, first_chunk_idx, brief, source_layer)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                ("ent_1", "series_1", "work_1", "character", "林青", "protagonist", 0, "雨夜入城的年轻剑客", "pipeline"),
            )
            conn.execute(
                """INSERT INTO entities (entity_id, series_id, work_id, entity_type, name, role_tier, first_chunk_idx, brief, source_layer)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                ("ent_2", "series_1", "work_1", "character", "幕后黑手", "core", 5, "尚未登场的后期人物", "pipeline"),
            )
            conn.execute(
                """INSERT INTO quotes (quote_id, edition_id, chunk_idx, chapter_idx, line_start, line_end, verbatim_text)
                   VALUES (?,?,?,?,?,?,?)""",
                ("q_" + "1" * 16, "edition_1", 0, 0, 1, 2, "雨夜风急，少年提剑入城。"),
            )
        # 老板最高权限：手工锁定《测试真书》的书名
        with self.db.write() as conn:
            conn.execute(
                """INSERT INTO operation_log (op_id, actor, action_type, summary, before_snapshot, after_snapshot, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    "op_boss_lock",
                    "user",
                    "edit_work",
                    "老板亲手核定书名",
                    "{}",
                    json.dumps({"tables": {"works": [{"pk": {"work_id": "work_1"}, "row": {"title": "测试真书"}}]}}, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )

    def _alerts(self, category: str) -> list[dict]:
        rows = self.db.read_conn().execute(
            "SELECT * FROM alerts WHERE category = ? ORDER BY created_at ASC", (category,)
        ).fetchall()
        return [dict(r) for r in rows]

    def test_classifier_cognitive_snapshot_has_dedicated_sources(self):
        bundle = self.engine.cognition.build_context("有哪些书需要清洗元数据？重复版本有哪些？", role="classifier")
        text = bundle["text"]
        self.assertIn("元数据待清洗", text)
        self.assertIn("《待清洗的书》", text)
        self.assertIn("缺作者", text)
        self.assertIn("缺导语", text)
        self.assertIn("老板最高权限保护", text)
        self.assertIn("测试真书", text)
        self.assertIn("classifier_snapshot", bundle["loaded"])

    def test_classifier_question_uses_own_cognition_purpose(self):
        res = self.engine.chat(role="classifier", message="有哪些书需要清洗元数据？")
        self.assertTrue(res.get("cognitive_snapshot"))
        self.assertNotIn("l2_action_card", res)
        rows = self.db.read_conn().execute(
            "SELECT purpose, target, model FROM model_calls WHERE purpose='assistant_cognitive_classifier'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["target"], "classifier_cognitive")
        self.assertIn("分类馆员", self.captured[-1][0]["content"])
        self.assertIn("元数据待清洗", self.captured[-1][-1]["content"])

    def test_writer_cognitive_snapshot_uses_confirmed_recap_and_gemma_route(self):
        bundle = self.engine.cognition.build_context("这本书的主要人物和已确认脉络是什么？", role="writer", work_id="work_1")
        text = bundle["text"]
        self.assertIn("最近已确认脉络", text)
        self.assertIn("雨夜入城", text)
        self.assertIn("林青", text)
        self.assertIn("雨夜风急", text)
        route = resolve_business_route(self.root, "assistant_cognitive_writer", fallback_model="x")
        self.assertEqual(route["model"], "gemma12b")
        self.assertIn("assistant_cognitive_writer", STREAMABLE_PURPOSES)

        res = self.engine.chat(role="writer", message="这本书的主要人物和已确认脉络是什么？", work_id="work_1")
        self.assertTrue(res.get("cognitive_snapshot"))
        rows = self.db.read_conn().execute(
            "SELECT purpose, target FROM model_calls WHERE purpose='assistant_cognitive_writer'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["target"], "writer_cognitive")
        prompt = self.captured[-1][-1]["content"]
        self.assertIn("林青", prompt)
        self.assertIn("雨夜入城", prompt)
        self.assertIn("续写正文与删除作品由老板亲自操作", prompt)

    def test_companion_snapshot_hides_future_characters(self):
        bundle = self.engine.cognition.build_context("刚才出场的人物是谁？", role="companion", work_id="work_1", cap=0)
        text = bundle["text"]
        self.assertIn("已读进度", text)
        self.assertIn("林青", text)
        self.assertNotIn("幕后黑手", text)
        self.assertIn("尚未解锁", text)
        res = self.engine.chat(role="companion", message="刚才出场的人物是谁？", work_id="work_1", spoiler_chunk_cap=0)
        self.assertFalse(res.get("spoiler_blocked"))
        self.assertIn("伴读馆员", self.captured[-1][0]["content"])
        self.assertIn("林青", self.captured[-1][-1]["content"])

    def test_offline_companion_does_not_return_unrestricted_work_details(self):
        with patch.object(self.engine, "is_model_online", return_value=False):
            companion = self.engine.chat(role="companion", message="这本书的作品详情", work_id="work_1")
            steward = self.engine.chat(role="steward", message="这本书的作品详情", work_id="work_1")

        self.assertTrue(companion["offline"])
        self.assertNotIn("read_results", companion)
        self.assertEqual(companion["tool_calls"], [])
        self.assertIn("six_products", steward["read_results"])

    def test_delete_work_and_continuation_are_user_only_and_reported(self):
        res_del = self.engine.chat(role="steward", message="帮我删除《测试真书》")
        self.assertTrue(res_del.get("user_only_blocked"))
        row = self.db.read_conn().execute("SELECT deleted_at FROM works WHERE work_id='work_1'").fetchone()
        self.assertIsNone(row["deleted_at"])
        self.assertNotIn("l2_action_card", res_del)
        self.assertTrue(self._alerts("user_only_request"))

        before_calls = [m for m in self.captured]
        res_cont = self.engine.chat(role="writer", message="帮我续写一个番外", work_id="work_1")
        self.assertTrue(res_cont.get("user_only_blocked"))
        self.assertEqual(len(self.captured), len(before_calls), "续写红线不应调用续写生成")
        cont = self.db.read_conn().execute(
            "SELECT COUNT(*) AS c FROM extension_values WHERE ext_key='work.continuation' AND target_id='work_1'"
        ).fetchone()["c"]
        self.assertEqual(cont, 0)
        self.assertGreaterEqual(len(self._alerts("user_only_request")), 2)

    def test_autonomous_edit_tags_executes_and_locked_fields_are_protected(self):
        # 老板锁定了《测试真书》书名，角色改书名应被拦住并报告
        locked_res = self.engine.chat(role="classifier", message="把《测试真书》书名改为《新名字》")
        self.assertTrue(locked_res.get("autonomous_executed"))
        self.assertEqual(self.db.read_conn().execute("SELECT title FROM works WHERE work_id='work_1'").fetchone()["title"], "测试真书")
        self.assertTrue(self._alerts("user_protected_blocked"))
        self.assertIn("没法替你做", locked_res.get("reply", ""))

        # 未锁定作品的书名修改可以自主执行，不再返回确认卡或待审提案
        ok_res = self.engine.chat(role="classifier", message="把《待清洗的书》标题改为《清洗后的书》")
        self.assertTrue(ok_res.get("autonomous_executed"))
        self.assertNotIn("l2_action_card", ok_res)
        self.assertEqual(self.db.read_conn().execute("SELECT title FROM works WHERE work_id='work_2'").fetchone()["title"], "清洗后的书")
        prop = self.db.read_conn().execute(
            "SELECT status FROM change_proposals WHERE title LIKE '%清洗后的书%' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(prop["status"], "executed")

    def test_role_toolbox_boundary_blocks_out_of_scope_tools(self):
        res = self.engine.chat(role="classifier", message="帮我暂停队列")
        self.assertTrue(res.get("autonomous_executed"))
        self.assertNotIn("l2_action_card", res)
        self.assertFalse(bool(getattr(self.scheduler, "paused", False)), "分类馆员不能自主暂停队列")
        self.assertTrue(self._alerts("role_tool_denied"))
        self.assertIn("没法替你做", res.get("reply", ""))

    def test_three_level_permission_purpose_is_gone_from_dialogue_flow(self):
        self.assertNotIn("l2_action_card", self.engine.chat(role="steward", message="帮我暂停队列"))
        self.assertIn("assistant_cognitive_classifier", STREAMABLE_PURPOSES)
        self.assertEqual(resolve_business_route(self.root, "assistant_cognitive_classifier", fallback_model="x")["model"], "qwen4_35b")
        self.assertEqual(resolve_business_route(self.root, "companion_chat", fallback_model="x")["model"], "gemma12b")


if __name__ == "__main__":
    unittest.main()
