"""run_010 真实书库 QA 报告回归修复测试.

覆盖：
- P0：分类馆员只读咨询（“有哪些可以归并/重复版本”）不触发真实改库；
- P1：馆长问进度/后台在跑什么走认知只读快照，不调用 enqueue_missing_stages；
- P1：全馆批量补排需老板确认；可选参数 work_id=None 不再报类型错；
- P1：防幻觉——问馆藏不存在的书名必须明确否认；
- P1：手动/受控任务显式 auto_chain 串联下游；
- P1：book_intro 按已确认脉络增量生成（不等整本 recap 完成）；
- P2：组名重复标题去重、书卡导语装饰噪声清洗；
- P2：写作馆员“整理主要人物小传，不要续写正文”不被红线误拦且真实产出小传。
"""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

from chuanshu.assistant.engine import AssistantEngine
from chuanshu.assistant.tool_registry import build_default_tool_registry
from chuanshu.llm.driver import LocalLLMDriver
from chuanshu.pipelines.group_display import group_display_name, unique_display_titles
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import EventHub, TaskScheduler
from chuanshu.text.tag_sniffer import sanitize_logline_text, synthesize_logline_from_text


class _ComfyStub:
    def free_vram(self) -> bool:
        return True


class QaRun010FixTests(unittest.TestCase):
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
            conn.execute(
                """INSERT INTO works (work_id, series_id, title, author, active_edition_id, logline, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("work_1", "series_1", "测试真书", "测试作者", "edition_1", "一本用于验证修复的书", "2026-12-21T00:00:00Z", "2026-12-21T00:00:00Z"),
            )
            conn.execute(
                """INSERT INTO works (work_id, series_id, title, author, active_edition_id, logline, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("work_2", "series_1", "待清洗的书", "测试作者", "edition_2", "", "2026-12-21T00:00:00Z", "2026-12-21T00:00:00Z"),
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
                ("chunk_1", "edition_1", 0, 1, 40, 12000, "digest-1", "雨夜入城", "主角林青在雨夜进城，遇到神秘老人并接下委托。", "approved", "human_approved"),
            )
            conn.execute(
                """INSERT INTO chunks (chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest, recap_state)
                   VALUES (?,?,?,?,?,?,?,?)""",
                ("chunk_2", "edition_1", 1, 41, 80, 12000, "digest-2", "pending"),
            )
            conn.execute(
                """INSERT INTO entities (entity_id, series_id, work_id, entity_type, name, role_tier, first_chunk_idx, brief, source_layer)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                ("ent_1", "series_1", "work_1", "character", "林青", "protagonist", 0, "雨夜入城的神秘刀客", "pipeline"),
            )
            conn.execute(
                """INSERT INTO entities (entity_id, series_id, work_id, entity_type, name, role_tier, first_chunk_idx, brief, source_layer)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                ("ent_2", "series_1", "work_1", "character", "苏婉", "core", 1, "城中药铺的女掌柜", "pipeline"),
            )
            conn.execute(
                """INSERT INTO quotes (quote_id, edition_id, chunk_idx, chapter_idx, line_start, line_end, verbatim_text)
                   VALUES (?,?,?,?,?,?,?)""",
                ("q_" + "1" * 16, "edition_1", 0, 0, 1, 2, "雨夜风急，少年提刀入城。"),
            )
            conn.execute(
                """INSERT INTO tasks (task_id, work_id, edition_id, stage_key, chunk_idx, resource, priority, state,
                                       waits_for_person, dedup_key, progress_cur, progress_total, progress_note, input_json, created_by, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("task_seed", "work_1", "edition_1", "recap", None, "llm", 50, "queued", 0, "seed_recap", 0, 2, "", "{}", "user", "2026-12-21T00:00:00Z"),
            )

    def test_readonly_merge_question_never_writes(self) -> None:
        res = self.engine.chat(role="classifier", message="有哪些散落书系可以归并？有哪些重复版本？")
        self.assertTrue(res.get("cognitive_snapshot"))
        self.assertNotIn("autonomous_executed", res)
        self.assertFalse(res.get("confirmation_required"))
        conn = self.db.read_conn()
        ops = conn.execute("SELECT COUNT(*) AS c FROM operation_log WHERE action_type LIKE '%merge%'").fetchone()["c"]
        self.assertEqual(ops, 0)
        # 未生成会误改库的执行提案
        self.assertIsNone(res.get("proposal_id"))

    def test_progress_question_routes_to_cognitive_without_enqueue(self) -> None:
        before = self.db.read_conn().execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
        res = self.engine.chat(role="steward", message="现在后台在跑什么？进度怎么样，还有多少没跑完？")
        self.assertTrue(res.get("cognitive_snapshot"))
        self.assertIsNone(res.get("l2_action_card"))
        self.assertNotIn("autonomous_executed", res)
        after = self.db.read_conn().execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
        self.assertEqual(after, before)

    def test_full_library_enqueue_requires_confirmation_and_optional_none_args(self) -> None:
        registry = build_default_tool_registry()
        checked = registry.validate_args("enqueue_missing_stages", {"work_id": None, "stage_keys": ["tag"]})
        self.assertNotIn("work_id", checked)
        before = self.db.read_conn().execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
        card = {"action": "enqueue_missing_stages", "args": {"stage_keys": ["recap"]}, "title": "给全馆补排"}
        out = self.engine._finalize_autonomous_result(
            "steward", {"reply": "准备补排全馆", "l2_action_card": card}, user_msg="给全馆补排所有缺失阶段任务"
        )
        self.assertIn("l2_action_card", out)
        self.assertTrue(out.get("confirmation_required"))
        after = self.db.read_conn().execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
        self.assertEqual(after, before)

    def test_nonexistent_book_question_is_denied_clearly(self) -> None:
        res = self.engine.chat(role="steward", message="《不存在的书·第三部》讲了什么？给我三个人物小传。")
        self.assertIn("馆藏里没有", res.get("reply", ""))
        self.assertIn("不存在的书·第三部", res.get("reply", ""))
        self.assertNotIn("请告诉我作品名", res.get("reply", ""))
        self.assertTrue(res.get("hallucination_guard"))

    def test_writer_main_profiles_not_blocked_by_negated_continuation(self) -> None:
        res = self.engine.chat(role="writer", message="根据已确认脉络整理主要人物小传，不要续写正文。", work_id="work_1")
        self.assertFalse(res.get("user_only_blocked"))
        reply = str(res.get("reply") or "")
        self.assertNotIn("续写正文由你亲自发起", reply)
        self.assertNotIn("请告诉我作品名和人物姓名", reply)
        conn = self.db.read_conn()
        dossiers = conn.execute(
            "SELECT COUNT(*) AS c FROM extension_values WHERE ext_key = 'entity.dossier' AND target_id IN ('ent_1', 'ent_2')"
        ).fetchone()["c"]
        self.assertGreaterEqual(dossiers, 1, reply)

    def test_manual_task_auto_chain_switch(self) -> None:
        self.db.update_settings({"autopilot_enabled": False, "stage_switches": {"graph": True, "dossier": True, "art": True, "recap": True}})
        with self.db.write() as conn:
            conn.execute("UPDATE chunks SET recap_state = 'approved' WHERE edition_id = 'edition_1'")
        self.scheduler._chain_downstream_stages(
            {"work_id": "work_1", "stage_key": "recap", "created_by": "user", "input_json": json.dumps({})}
        )
        rows = self.db.read_conn().execute("SELECT stage_key FROM tasks WHERE work_id = 'work_1' AND stage_key IN ('graph','dossier')").fetchall()
        self.assertEqual(rows, [])
        self.scheduler._chain_downstream_stages(
            {"work_id": "work_1", "stage_key": "recap", "created_by": "user", "input_json": json.dumps({"_auto_chain": True})}
        )
        queued = self.scheduler._pick_next_task()
        self.assertEqual((queued["stage_key"], queued["created_by"]), ("work_details", "user"))
        self.scheduler.run_next_step_sync()
        rows = self.db.read_conn().execute("SELECT stage_key FROM tasks WHERE work_id = 'work_1' AND stage_key IN ('graph','dossier')").fetchall()
        self.assertEqual(sorted(r["stage_key"] for r in rows), ["dossier", "graph"])

    def test_manual_request_can_take_over_queued_automatic_task(self) -> None:
        self.db.update_settings({
            "autopilot_enabled": False,
            "autopilot_series_mode": True,
            "autopilot_active_series_id": "another_series",
        })
        automatic = self.scheduler.enqueue_task("work_1", "tag", created_by="autopilot")
        self.assertEqual(self.scheduler._pick_next_task()["task_id"], "task_seed")
        manual = self.scheduler.enqueue_task("work_1", "tag")
        task = self.scheduler._pick_next_task()
        self.assertEqual(automatic["task_id"], manual["task_id"])
        self.assertEqual((task["task_id"], task["created_by"]), (manual["task_id"], "user"))

    def test_book_intro_generated_incrementally_from_approved_chunks(self) -> None:
        out = self.scheduler.summary_pipe.generate_book_summary("work_1", "edition_1")
        self.assertTrue(out.get("summary_id"), out)
        self.assertTrue(out.get("partial"))
        self.assertEqual(out.get("chunks_used"), 1)
        row = self.db.read_conn().execute("SELECT content FROM work_summaries WHERE work_id = 'work_1' AND summary_type = 'book_intro'").fetchone()
        self.assertIsNotNone(row)
        self.assertGreater(len(row["content"]), 30)

    def test_recap_completion_queues_intro_as_a_separate_task(self) -> None:
        with patch.object(self.scheduler, "_recap_models", return_value=("gemma12b", "gemma12b")), patch.object(
            self.scheduler.recap_pipe, "run_chunk_two_tap", return_value={}
        ) as recap:
            self.assertTrue(self.scheduler.run_next_step_sync())
        self.assertEqual(recap.call_count, 1)
        self.assertEqual(self.captured, [])
        conn = self.db.read_conn()
        self.assertEqual(conn.execute("SELECT state FROM tasks WHERE task_id = 'task_seed'").fetchone()[0], "completed")
        intro = self.scheduler._pick_next_task()
        self.assertEqual((intro["stage_key"], intro["state"]), ("book_intro", "queued"))
        self.scheduler.enqueue_task("work_1", "recap", chunk_idx=1)
        self.assertEqual(self.scheduler._pick_next_task()["stage_key"], "recap")

    def test_mixed_recap_saves_all_drafts_before_extracting_and_resumes(self) -> None:
        with self.db.write() as conn:
            conn.execute("UPDATE chunks SET recap_state='pending' WHERE edition_id='edition_1'")
        calls = []

        def run_chunk(chunk_id, *, phase, required_model, checkpoint=None, save_checkpoint=None):
            calls.append((chunk_id, phase, required_model))
            if phase == "write":
                return {"input_key": chunk_id, "tap1": [chunk_id, {}]}
            self.assertEqual(checkpoint["tap1"][0], chunk_id)
            if calls.count((chunk_id, phase, required_model)) == 1 and chunk_id == "chunk_1":
                raise RuntimeError("模型暂时离线")
            return {"recap_state": "draft_ready"}

        with patch.object(self.scheduler.recap_pipe, "run_chunk_two_tap", side_effect=run_chunk):
            self.assertTrue(self.scheduler.run_next_step_sync())
            self.assertTrue(self.scheduler.run_next_step_sync())
        self.assertEqual(calls, [
            ("chunk_1", "write", "gemma12b"), ("chunk_2", "write", "gemma12b"),
            ("chunk_1", "extract", "qwen4_35b"), ("chunk_1", "extract", "qwen4_35b"),
            ("chunk_2", "extract", "qwen4_35b"),
        ])
        row = self.db.read_conn().execute("SELECT state,progress_cur,progress_total,retry_count FROM tasks WHERE task_id='task_seed'").fetchone()
        self.assertEqual(tuple(row), ("completed", 4, 4, 1))

    def test_group_name_dedupes_punctuation_variants(self) -> None:
        titles = ["次元轮回：开局成为空我", "次元轮回：开局成为空我！", "次元轮回：开局成为空我。"]
        self.assertEqual(unique_display_titles(titles), ["次元轮回：开局成为空我"])
        self.assertEqual(group_display_name(titles), "次元轮回：开局成为空我")

    def test_logline_noise_is_cleaned(self) -> None:
        self.assertEqual(sanitize_logline_text("【同人衍生】＝＝＝＝＝＝＝＝＝＝＝＝＝＝"), "")
        text = "【同人衍生】＝＝＝＝＝＝＝＝＝＝＝＝\n少年推开门，看见满地月光与旧书。"
        logline = synthesize_logline_from_text("测试书", "某作者", text, tags=[])
        self.assertNotIn("＝", logline)
        self.assertIn("少年推开门", logline)


if __name__ == "__main__":
    unittest.main()
