import json
import tempfile
import unittest
from pathlib import Path

from chuanshu.assistant.engine import AssistantEngine
from chuanshu.llm.driver import LocalLLMDriver
from chuanshu.pipelines.raw_file_ledger import find_matching_groups
from chuanshu.server.serializers import LibrarySerializerMixin
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import TaskScheduler


class _Shelf(LibrarySerializerMixin):
    def __init__(self, db, exts, web_dir):
        self.db = db
        self.exts = exts
        self.web_dir = web_dir


class SelectiveUpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = Db(self.root / "library.db")
        self.addCleanup(self.db.close)
        self.blobs = BlobStore(self.db, self.root / "数据")
        self.exts = ExtensionManager(self.db)
        self.llm = LocalLLMDriver(self.db, active_model="qwen4_35b", root_dir=self.root)
        self.scheduler = TaskScheduler(self.db, self.blobs, self.exts, self.llm, None, self.root)

    def engine(self):
        return AssistantEngine(self.db, self.exts, self.llm, self.scheduler, self.scheduler.events, self.blobs)

    def add_work(self):
        sha = self.blobs.put_bytes(b"test source")
        with self.db.write() as conn:
            conn.execute("INSERT INTO series(series_id, name) VALUES ('s', '书系')")
            conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('w', 's', '测试小说')")
            conn.execute(
                "INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256) VALUES ('ed', 'w', '小说.txt', ?, ?)",
                (sha, sha),
            )
            conn.execute("UPDATE works SET active_edition_id = 'ed' WHERE work_id = 'w'")

    def test_chat_retrieves_old_messages_and_retries_invalid_tool_parameters(self):
        with self.db.write() as conn:
            conn.executemany(
                "INSERT INTO assistant_sessions(session_id, role, title) VALUES (?, ?, ?)",
                [("old", "steward", "旧话题"), ("other", "companion", "另外一段会话")],
            )
            conn.execute(
                "INSERT INTO assistant_messages(msg_id, session_id, role, content) VALUES ('a', 'old', 'user', '船长是谁')"
            )
            for i in range(10):
                conn.execute(
                    "INSERT INTO assistant_messages(msg_id, session_id, role, content) VALUES (?, 'other', 'user', '北纬三十七度')",
                    (str(i),),
                )
            conn.execute(
                "INSERT INTO assistant_messages(msg_id, session_id, role, assistant_role, content) VALUES ('b', 'old', 'assistant', 'steward', ?)",
                ("故事" * 2500 + "北纬三十七度的船长叫亚伯拉罕",),
            )
        engine = self.engine()
        results = engine.memory.search_session_messages("steward", query="北纬三十七度")
        self.assertEqual([item["msg_id"] for item in results["items"]], ["b"])
        self.assertIn("亚伯拉罕", results["items"][0]["content"])
        context = engine.memory.search_session_messages("steward", around_msg_id="b", window=1)
        self.assertEqual([item["msg_id"] for item in context["items"]], ["a", "b"])
        self.assertEqual(engine.memory.search_session_messages("companion", around_msg_id="b")["count"], 0)

        plans = iter([
            ("load_tool_group", '{"group": "旧聊天"}'),
            ("session_search", "broken json"),
            ("session_search", '{"query": "北纬三十七度"}'),
            ("", "{}"),
        ])
        plan_inputs = []
        def model(messages, _temperature):
            content = messages[-1]["content"]
            if "available_tools" in content:
                plan_inputs.append(content)
                tool, args = next(plans)
                yield json.dumps({"tool": tool, "arguments_json": args}, ensure_ascii=False)
            else:
                self.assertIn("亚伯拉罕", content)
                yield "上一轮查到船长叫亚伯拉罕。"

        self.llm.mock_streamer = model
        response = engine.chat("steward", "之前聊过的北纬三十七度，船长叫什么？")
        self.assertIn("亚伯拉罕", response["reply"])
        self.assertIn("error", plan_inputs[2])
        self.assertTrue(any(t["action"] == "session_search" and t.get("ok") for t in response["tool_calls"]))

        with self.db.write() as conn:
            conn.execute("UPDATE assistant_messages SET content = '改名为另一位船长' WHERE msg_id = 'b'")
        self.assertEqual(engine.memory.search_session_messages("steward", query="北纬三十七度", session_id="old")["count"], 0)
        self.assertEqual(engine.memory.search_session_messages("steward", query="另一位船长")["count"], 1)

    def test_batch_approval_skips_unscored_drafts_and_queues_completed_intro(self):
        self.add_work()
        with self.db.write() as conn:
            for i, score in enumerate((None, 30, 90)):
                conn.execute(
                    """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, line_start, line_end,
                                          char_count, slice_digest, recap_state, quality_score, recap_markdown)
                       VALUES (?, 'ed', ?, 0, 1, 10, ?, 'draft_ready', ?, ?)""",
                    (f"c{i}", i, f"source{i}", score, "一段合格长度的脉络正文。" * 5),
                )
        engine = self.engine()
        result = engine.execute_l2_action("batch_approve_high_drafts", {"work_ids": ["w"]})
        self.assertEqual((result["approved_chunks"], result["skipped_chunks"]), (1, 2))
        conn = self.db.read_conn()
        self.assertEqual(
            [(row["recap_state"], bool(row["approved_digest"])) for row in conn.execute(
                "SELECT * FROM chunks ORDER BY chunk_idx")],
            [("draft_ready", False), ("draft_ready", False), ("approved", True)],
        )
        self.assertIsNone(conn.execute("SELECT * FROM tasks WHERE stage_key = 'book_intro'").fetchone())
        with self.db.write() as wconn:
            wconn.execute("UPDATE chunks SET quality_score = 91 WHERE recap_state = 'draft_ready'")
        engine.execute_l2_action("batch_approve_high_drafts", {"work_ids": ["w"]})
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE stage_key = 'book_intro' AND state = 'queued'"
        ).fetchone()[0], 1)

    def test_chapter_window_uses_current_version_and_zero_based_line_bounds(self):
        self.add_work()
        sha = self.blobs.put_bytes("章一结尾\n第二章\n章二内容\n第三章".encode())
        with self.db.write() as conn:
            conn.execute("UPDATE editions SET clean_sha256 = ? WHERE edition_id = 'ed'", (sha,))
            conn.execute(
                """INSERT INTO chapters(chapter_id, edition_id, chapter_idx, chapter_title, line_start, line_end, char_count)
                   VALUES ('ch', 'ed', 1, '第二章', 1, 2, 10)"""
            )
        engine = self.engine()
        result = engine.execute_l1_action("read_chapter_window", {"work_id": "w", "chapter_number": 2})
        self.assertEqual(result["data"]["text"], "第二章\n章二内容")
        with self.assertRaises(ValueError):
            engine.execute_l1_action("read_chapter_window", {"work_id": "w", "chapter_number": 2}, assistant_role="companion")

    def test_exact_group_survives_many_bucket_candidates(self):
        with self.db.write() as conn:
            conn.executemany(
                """INSERT INTO work_groups(group_id, name, title_stem, sample_buckets_json)
                   VALUES (?, ?, ?, ?)""",
                [(f"noise_{i}", "无关的名字", "无关的名字", '["a","b","c"]') for i in range(420)]
                + [("target", "完全一致的书名", "完全一致的书名", '["a","b","c"]')],
            )
        conn = self.db.read_conn()
        hits = find_matching_groups(conn, "完全一致的书名", ["a", "b", "c"])
        self.assertEqual(hits[0]["group_id"], "target")
        with self.db.write() as wconn:
            wconn.execute("UPDATE work_groups SET sample_buckets_json = '[]' WHERE group_id = 'target'")
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM work_group_buckets WHERE group_id = 'target'"
        ).fetchone()[0], 0)

    def test_default_shelf_paginates_after_selecting_visible_series_cards(self):
        self.add_work()
        with self.db.write() as conn:
            conn.execute("UPDATE series SET main_work_id = 'w' WHERE series_id = 's'")
            conn.execute("INSERT INTO works(work_id, series_id, title, sort_pin) VALUES ('alt', 's', '同书系高置顶', 5)")
            conn.execute("INSERT INTO series(series_id, name) VALUES ('s2', '别的书系')")
            conn.execute("INSERT INTO works(work_id, series_id, title, sort_pin) VALUES ('other', 's2', '另一本', 1)")
        shelf = _Shelf(self.db, self.exts, self.root)
        visible = [card for card in shelf.build_all_work_cards_fast() if not card["hidden_in_main_grid"]]
        self.assertEqual(shelf.build_default_shelf_page(1, 0), (visible[:1], 2))
        self.assertEqual(shelf.build_default_shelf_page(1, 1), (visible[1:], 2))

    def test_filtered_shelf_pages_edition_matches_and_keeps_sort_order(self):
        self.add_work()
        with self.db.write() as conn:
            conn.execute("UPDATE series SET main_work_id='w' WHERE series_id='s'")
            conn.execute("UPDATE editions SET char_count=10 WHERE edition_id='ed'")
            conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('alt', 's', '另一卷')")
            conn.execute("INSERT INTO series(series_id,name) VALUES ('s2','独立')")
            conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('w2','s2','第二部小说')")
            conn.execute("INSERT INTO editions(edition_id,work_id,original_filename,raw_sha256,clean_sha256,char_count) "
                         "SELECT 'alt_ed','alt','旧版特有文件名.txt',raw_sha256,clean_sha256,20 FROM editions WHERE edition_id='ed'")
            conn.execute("INSERT INTO editions(edition_id,work_id,original_filename,raw_sha256,clean_sha256,char_count) "
                         "SELECT 'e2','w2','第二部小说.txt',raw_sha256,clean_sha256,30 FROM editions WHERE edition_id='ed'")
            conn.execute("UPDATE works SET active_edition_id='e2' WHERE work_id='w2'")
        for wid in ("w", "w2"):
            self.exts.put_value("work", wid, "work.tags", ["历史"], sub_key="taxonomy", source_layer="human")
        shelf = _Shelf(self.db, self.exts, self.root)
        items, total = shelf.build_filtered_shelf_page(1, 0, query="", channel="all", tags=["历史"],
                                                      alert_only=False, sort_by="chars")
        self.assertEqual(([row["work_id"] for row in items], total), (["w2"], 2))
        items, total = shelf.build_filtered_shelf_page(1, 0, query="特有文件名", channel="grouped", tags=[],
                                                      alert_only=False, sort_by="recent")
        self.assertEqual(([row["work_id"] for row in items], total), (["w"], 1))
        self.assertEqual(items[0]["matched_member"]["hit_filename"], "旧版特有文件名.txt")

    def test_reference_book_is_not_treated_as_the_requested_book(self):
        engine = self.engine()
        missing = engine._missing_quoted_title_for_consultation
        self.assertEqual(missing("有没有像《馆外书》那种世界观的小说？", None, "馆外书", "steward"), "")
        self.assertEqual(missing("有没有类似《馆外书》风格的书？", None, "馆外书", "steward"), "")
        self.assertEqual(missing("馆里有没有《馆外书》？", None, "馆外书", "steward"), "馆外书")
        self.assertEqual(missing("《馆外书》讲了什么？", None, "馆外书", "steward"), "馆外书")
