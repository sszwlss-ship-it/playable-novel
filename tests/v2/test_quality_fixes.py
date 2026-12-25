import json
import pathlib
import tempfile
import unittest
from datetime import datetime, timezone

from chuanshu.assistant.engine import AssistantEngine
from chuanshu.assistant.intent_router import ConversationalDirectiveCatcher
from chuanshu.assistant.memory_store import HierarchicalMemoryStore
from chuanshu.assistant.probes import LibraryInspectorProbes
from chuanshu.assistant.schemas import CapturedDirectiveItem, ChatTurnPlan
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import TaskScheduler


class _FakeLLM:
    active_model = "gemma12b"

    def is_live_online(self):
        return True


class _FakeComfy:
    def free_vram(self):
        return True


class _BriefStub:
    def build_brief(self, **kwargs):
        return {"prompt_block": "", "valid_work_ids": set(), "total_works": 0}


class _RaisingLLM:
    def generate_structured(self, **kwargs):
        raise AssertionError("确定性运维指令不应再消耗一次路由 LLM 调用")


class _HallucinatingRuleLLM:
    """模拟模型把“写人物小传”误抽成老板规矩的场景."""

    def generate_structured(self, **kwargs):
        plan = ChatTurnPlan(
            primary_intent="directive_or_memory_chat",
            captured_directives=[CapturedDirectiveItem(kind="general_rule", summary="给萧强写人物小传提案")],
            paraphrase_confirmation="已记住这条规矩",
        )
        return plan, {}


class QualityFixTests(unittest.TestCase):
    def test_operational_commands_route_to_actions_not_directive_memory(self):
        catcher = object.__new__(ConversationalDirectiveCatcher)
        cases = [
            (
                "帮我巡查一下图书馆现在有没有异常，看看加工队列和模型状态健不健康，给我一份简明体检结论。",
                "patrol_and_dispatch",
            ),
            ("请给全馆做一次环境自检和瓶颈诊断，把发现的问题按严重程度列出来，并告诉我该先修什么。", "diagnose_bottlenecks"),
            ("现在开始全馆巡检，检查失败任务、缺失工序和异常作品，并列出需要我处理的事项。", "patrol_and_dispatch"),
            ("开始一轮自主值班，让馆员自己找活干，把该补的工序补上。", "run_shift_and_report"),
            ("现在就执行自主轮班 run_autonomous_shift，让馆员处理待办任务，不要只记录规则。", "run_shift_and_report"),
            ("做一轮轮班巡检，然后给我交一份老板简报。", "run_shift_and_report"),
        ]
        for msg, expected in cases:
            with self.subTest(msg=msg[:16]):
                directives = catcher.extract_directives_deterministic(msg)
                intent, _probe, _query = catcher.classify_action_intent_deterministic(
                    "steward", msg, has_directives=bool(directives)
                )
                self.assertEqual(intent, expected)
                # 运维执行口令不允许被快速路由误判成“老板立规矩”并调用模型重新解释
                plan, _brief = catcher_plan_stub().plan_turn(role="steward", msg=msg)
                self.assertEqual(plan.primary_intent, expected)
                self.assertEqual(plan.captured_directives, [])

    def test_model_hallucinated_directive_on_task_request_is_discarded(self):
        with tempfile.TemporaryDirectory() as td:
            db = Db(pathlib.Path(td) / "chuanshu.db")
            try:
                catcher = ConversationalDirectiveCatcher(
                    memory=HierarchicalMemoryStore(db),
                    structured_llm=_HallucinatingRuleLLM(),
                    brief_builder=_BriefStub(),
                    shared_system_prefix="",
                )
                plan, _brief = catcher.plan_turn(
                    role="steward",
                    msg="给《九霄问道》的主角萧强写一份人物小传提案，先让我审核，不要直接改动书稿。",
                )
                self.assertEqual(plan.captured_directives, [])
                self.assertEqual(plan.paraphrase_confirmation, "")
                self.assertNotEqual(plan.primary_intent, "directive_or_memory_chat")
            finally:
                db.close()

    def test_recent_completion_suppresses_transient_stall_alert(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name) VALUES ('sb', '书系B')")
                    conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('wb', 'sb', '乙书')")
                    conn.execute(
                        """INSERT INTO tasks(task_id, work_id, stage_key, resource, required_model, state, created_at)
                           VALUES ('t_stuck', 'wb', 'recap', 'llm', 'gemma12b', 'queued', '2026-01-01T00:00:00Z')"""
                    )
                    conn.execute(
                        """INSERT INTO tasks(task_id, work_id, stage_key, resource, required_model, state, created_at, finished_at)
                           VALUES ('t_done', 'wb', 'recap', 'llm', 'gemma12b', 'completed', ?, ?)""",
                        (now_iso, now_iso),
                    )
                db.update_settings(
                    {
                        "autopilot_series_mode": True,
                        "autopilot_active_series_id": "sa",
                        "autopilot_series_cooldown_until": 0,
                    }
                )
                probes = LibraryInspectorProbes(db, ExtensionManager(db), HierarchicalMemoryStore(db))
                codes = [b.code for b in probes.diagnose_bottlenecks()]
                self.assertNotIn("series_rotation_stalled", codes)
            finally:
                db.close()

    def test_rule_messages_still_capture_directives(self):
        catcher = object.__new__(ConversationalDirectiveCatcher)
        for msg in ("以后凡是辰东的书都单独排一列。", "记住，遇到虐文在简介里标出来。"):
            directives = catcher.extract_directives_deterministic(msg)
            self.assertTrue(directives)
            intent, _p, _q = catcher.classify_action_intent_deterministic(
                "steward", msg, has_directives=bool(directives)
            )
            self.assertEqual(intent, "directive_or_memory_chat")

    def test_series_queue_rotates_when_active_series_is_drained(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name) VALUES ('sa', '书系A')")
                    conn.execute("INSERT INTO series(series_id, name) VALUES ('sb', '书系B')")
                    conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('wa', 'sa', '甲书')")
                    conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('wb', 'sb', '乙书')")
                    conn.execute(
                        """INSERT INTO tasks(task_id, work_id, stage_key, resource, required_model, priority, state, dedup_key, created_by, created_at)
                           VALUES ('t_recap_b', 'wb', 'recap', 'llm', 'gemma12b', 99, 'queued', 'recap:wb:0', 'steward', '2026-01-01T00:00:00Z')"""
                    )
                db.update_settings(
                    {
                        "autopilot_enabled": True,
                        "autopilot_series_mode": True,
                        "autopilot_active_series_id": "sa",
                        "autopilot_series_stage": "art",
                        "autopilot_pending_series_ids": ["sb"],
                        "autopilot_series_cooldown_until": 0,
                    }
                )
                exts = ExtensionManager(db)
                blobs = BlobStore(db, root / "数据")
                scheduler = TaskScheduler(db, blobs, exts, _FakeLLM(), _FakeComfy(), root)
                enqueued = scheduler.dispatch_series_maintenance()
                settings = db.get_settings_dict()
                self.assertEqual(settings["autopilot_active_series_id"], "sb")
                self.assertGreaterEqual(enqueued, 0)
                # sb 原先已排有一项等跑的任务，轮转后必须能被 worker 立即挑中，而不是被旧书系过滤饿死
                picked = scheduler._pick_next_task(require_live_llm=True)
                self.assertIsNotNone(picked)
                self.assertEqual(picked["work_id"], "wb")
                self.assertEqual(picked["state"], "queued")
            finally:
                db.close()

    def test_series_registration_orders_multi_work_first_and_manual_priority(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                with db.write() as conn:
                    for sid, name, count in (("sa", "书系A", 1), ("sb", "书系B", 3), ("sc", "书系C", 2)):
                        conn.execute("INSERT INTO series(series_id, name) VALUES (?, ?)", (sid, name))
                        for idx in range(count):
                            conn.execute(
                                "INSERT INTO works(work_id, series_id, title, group_status) VALUES (?,?,?, 'confirmed')",
                                (f"w_{sid}_{idx}", sid, f"{name}{idx}"),
                            )
                exts = ExtensionManager(db)
                scheduler = TaskScheduler(db, BlobStore(db, root / "数据"), exts, _FakeLLM(), _FakeComfy(), root)
                first = scheduler.register_series_for_maintenance(["sa", "sb", "sc"])
                self.assertEqual(first["active_series_id"], "sb")
                self.assertEqual(first["pending_series_ids"], ["sc", "sa"])
                # 手动插队：当前书系无在途任务时立即切到人工指定书系，原书系退回队首
                second = scheduler.register_series_for_maintenance(["sa"], prioritize=True)
                self.assertEqual(second["active_series_id"], "sa")
                self.assertEqual(second["pending_series_ids"], ["sb", "sc"])
            finally:
                db.close()

    def test_low_score_recap_stops_only_that_work_and_continues_series(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            blobs = BlobStore(db, root / "数据")
            exts = ExtensionManager(db)
            try:
                sha = blobs.put_bytes("测试正文", "text/plain", "txt")
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name, main_work_id) VALUES ('s1', '测试书系', 'w_ok')")
                    for wid in ("w_ok", "w_extra"):
                        conn.execute(
                            "INSERT INTO works(work_id, series_id, title, active_edition_id, group_status, group_source) VALUES (?, 's1', ?, ?, 'confirmed', 'flow_v2')",
                            (wid, wid, f"e_{wid}"),
                        )
                        conn.execute(
                            """INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256, char_count, line_count)
                               VALUES (?, ?, ?, ?, ?, 4, 1)""",
                            (f"e_{wid}", wid, f"{wid}.txt", sha, sha),
                        )
                    conn.execute(
                        """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest, recap_state)
                           VALUES ('c_ok', 'e_w_ok', 0, 0, 1, 4, 'd_ok', 'approved')"""
                    )
                    conn.execute(
                        """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest, recap_state)
                           VALUES ('c_extra', 'e_w_extra', 0, 0, 1, 4, 'd_extra', 'draft_ready')"""
                    )
                for wid in ("w_ok", "w_extra"):
                    exts.put_value("work", wid, "work.tags", ["测试"], sub_key="taxonomy", source_layer="pipeline")
                db.update_settings(
                    {
                        "autopilot_enabled": True,
                        "autopilot_series_mode": True,
                        "autopilot_active_series_id": "s1",
                        "autopilot_series_stage": "graph",
                        "autopilot_pending_series_ids": [],
                        "autopilot_series_cooldown_until": 0,
                    }
                )
                scheduler = TaskScheduler(db, blobs, exts, _FakeLLM(), _FakeComfy(), root)
                scheduler.dispatch_series_maintenance()
                conn = db.read_conn()
                # 人物关系和角色档案直接更新，检查完成记录。
                queued_llm_graph = conn.execute(
                    "SELECT work_id FROM tasks WHERE stage_key='graph' AND resource='llm' AND state IN ('queued','running','paused')"
                ).fetchall()
                self.assertEqual(queued_llm_graph, [])
                instant_graph = conn.execute(
                    "SELECT work_id FROM tasks WHERE stage_key='graph' AND resource='cpu' AND state='completed'"
                ).fetchall()
                self.assertEqual([r["work_id"] for r in instant_graph], ["w_ok"])
                no_extra = conn.execute(
                    "SELECT COUNT(*) c FROM tasks WHERE work_id='w_extra' AND stage_key IN ('graph','dossier','art')"
                ).fetchone()["c"]
                self.assertEqual(no_extra, 0)

                # 模拟主书 seven 产物收尾；低分番外仍缺 approved 脉络，不误报完成
                with db.write() as wconn:
                    wconn.execute("UPDATE works SET cover_sha=? WHERE work_id='w_ok'", (sha,))
                events = []
                q = scheduler.events.subscribe()
                try:
                    with db.write() as wconn:
                        scheduler._finish_series_rotation(wconn, "s1", "stage_wave_finished")
                    while not q.empty():
                        events.append(q.get_nowait())
                finally:
                    scheduler.events.unsubscribe(q)
                done_events = [e for name, e in events if name == "series.maintenance_completed"]
                self.assertEqual(len(done_events), 1)
                self.assertFalse(done_events[0]["complete"])
                self.assertEqual([x["work_id"] for x in done_events[0]["incomplete_works"]], ["w_extra"])
                alert = db.read_conn().execute(
                    "SELECT * FROM alerts WHERE work_id='w_extra' AND category='series_incomplete' AND state='open'"
                ).fetchone()
                self.assertIsNotNone(alert)
                self.assertIn("recap_review_required", alert["detail"])
            finally:
                db.close()

    def test_stalled_series_queue_is_diagnosed(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name) VALUES ('sb', '书系B')")
                    conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('wb', 'sb', '乙书')")
                    conn.execute(
                        """INSERT INTO tasks(task_id, work_id, stage_key, resource, required_model, state, created_at)
                           VALUES ('t_stuck', 'wb', 'recap', 'llm', 'gemma12b', 'queued', '2026-01-01T00:00:00Z')"""
                    )
                db.update_settings(
                    {
                        "autopilot_series_mode": True,
                        "autopilot_active_series_id": "sa",
                        "autopilot_series_cooldown_until": 0,
                    }
                )
                probes = LibraryInspectorProbes(db, ExtensionManager(db), HierarchicalMemoryStore(db))
                codes = [b.code for b in probes.diagnose_bottlenecks()]
                self.assertIn("series_rotation_stalled", codes)
            finally:
                db.close()

    def test_work_qa_and_character_evidence_use_real_recaps(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                with db.write() as conn:
                    conn.execute(
                        "INSERT INTO blobs(sha256, media_type, ext, byte_size, rel_path) VALUES ('rawsha', 'text/plain', 'txt', 10, 'b/raw.txt')"
                    )
                    conn.execute("INSERT INTO series(series_id, name) VALUES ('s1', '书系')")
                    conn.execute("INSERT INTO works(work_id, series_id, title, author, logline) VALUES ('w1', 's1', '九霄问道', '测试作者', '当铺里的仙界客')")
                    conn.execute(
                        "INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, char_count, chapter_count) VALUES ('ed1', 'w1', 'a.txt', 'rawsha', 1200, 2)"
                    )
                    conn.execute("UPDATE works SET active_edition_id = 'ed1' WHERE work_id = 'w1'")
                    conn.execute(
                        """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest, recap_state, recap_markdown)
                           VALUES ('ck1', 'ed1', 0, 0, 10, 600, 'd1', 'approved',
                                   '### 当铺日常\n萧强经营着一家当铺，接待穿越而来的荆轲与秦始皇。[q_abcdef1234567890]')"""
                    )
                    conn.execute(
                        "INSERT INTO entities(entity_id, series_id, work_id, entity_type, name, role_tier, brief) VALUES ('e1', 's1', 'w1', 'character', '萧强', 'protagonist', '当铺经理')"
                    )
                    conn.execute(
                        "INSERT INTO entities(entity_id, series_id, work_id, entity_type, name, role_tier, brief) VALUES ('e2', 's1', 'w1', 'character', '荆轲', 'core', '刺客')"
                    )
                    conn.execute(
                        "INSERT INTO relations(relation_id, work_id, from_entity_id, to_entity_id, first_chunk_idx) VALUES ('r1', 'w1', 'e1', 'e2', 0)"
                    )
                    conn.execute(
                        "INSERT INTO relation_phases(phase_id, relation_id, act_no, short_label, relation_kind, direction, tension_score) VALUES ('p1', 'r1', 1, '主顾', 'alliance', 'mutual', 0.4)"
                    )
                engine = AssistantEngine.__new__(AssistantEngine)
                engine.db = db
                payload = engine._build_work_qa_payload("w1", "《九霄问道》讲了什么？主要人物关系是什么？")
                self.assertEqual(payload["work"]["title"], "九霄问道")
                self.assertIn("萧强经营着一家当铺", payload["recap_digest"][0]["excerpt"])
                self.assertEqual({e["name"] for e in payload["entities"]}, {"萧强", "荆轲"})
                self.assertEqual(payload["relations"][0]["label"], "主顾")

                ev = engine._build_character_profile_evidence(
                    {"name": "萧强", "brief": "当铺经理", "role_tier": "protagonist", "first_chunk_idx": 0}, "w1", "九霄问道"
                )
                self.assertIn("萧强经营着一家当铺", ev["recap_evidence"][0]["excerpt"])
                self.assertEqual(ev["relations"][0]["with"], "荆轲")
            finally:
                db.close()

    def test_tool_reply_is_not_generic_or_duplicated(self):
        engine = AssistantEngine.__new__(AssistantEngine)
        reply = engine._reply_from_l1_tool(
            "get_work_detail",
            {
                "data": {
                    "found": True,
                    "work": {"title": "九霄问道", "author": "测试作者"},
                    "chunks": {"approved": 2},
                    "relations": 3,
                    "tasks": [{"stage_key": "recap", "state": "completed"}],
                }
            },
        )
        self.assertIn("《九霄问道》", reply)
        self.assertIn("已确认 2 片", reply)
        merged = engine._dedupe_reply_lines(["已读取该作品。", "已读取该作品。", "共找到 6 条馆藏记录。"])
        self.assertEqual(merged, "已读取该作品。\n共找到 6 条馆藏记录。")


def catcher_plan_stub():
    catcher = ConversationalDirectiveCatcher(
        memory=None,
        structured_llm=_RaisingLLM(),
        brief_builder=_BriefStub(),
        shared_system_prefix="",
    )
    return catcher


if __name__ == "__main__":
    unittest.main()
