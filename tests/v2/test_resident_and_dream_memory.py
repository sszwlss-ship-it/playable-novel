import json
import pathlib
import tempfile
import threading
import unittest

from chuanshu.assistant.dreaming import OpenClawDreamingEngine
from chuanshu.assistant.engine import AssistantEngine
from chuanshu.assistant.intent_router import ConversationalDirectiveCatcher
from chuanshu.assistant.memory_store import HierarchicalMemoryStore
from chuanshu.assistant.schemas import (
    CapturedDirectiveItem,
    ChatConsolidationEnvelope,
    ProfileUpdateItem,
    TopicThreadItem,
)
from chuanshu.llm import routing
from chuanshu.llm.driver import LLMTaskPreempted, LocalLLMDriver
from chuanshu.storage.db import Db
from chuanshu.tasks.scheduler import TaskScheduler


class _ConsolidatingStub:
    """模拟 REM 两阶段：做梦裁决走离线兜底；会话提炼返回固定画像与主题."""

    def generate_structured(self, **kwargs):
        schema = kwargs.get("json_schema") or {}
        if "profile_updates" in (schema.get("properties") or {}):
            return (
                ChatConsolidationEnvelope(
                    profile_updates=[
                        ProfileUpdateItem(field="tastes", text="古典仙侠、穿越日常", confidence=0.9, evidence="聊过九霄问道"),
                    ],
                    topics=[
                        TopicThreadItem(title="九霄问道 剧情", summary="问过当铺开局与人物关系", state="open", evidence="九霄问道"),
                    ],
                ),
                {"mode": "llm_structured"},
            )
        return kwargs["fallback_fn"](), {"mode": "offline_deterministic"}


class _RaisingRouterLLM:
    """确定性可判定消息不应再调用路由 LLM。"""

    def generate_structured(self, **kwargs):
        raise AssertionError("该消息应走确定性直通，不应调用路由模型")


class _BriefStub:
    def build_brief(self, **kwargs):
        return {"prompt_block": "", "valid_work_ids": set(), "total_works": 0}


class _OfflineStructuredStub:
    """模拟离线结构化客户端：直接走确定性 fallback 裁决."""

    def generate_structured(self, **kwargs):
        fallback_fn = kwargs.get("fallback_fn")
        return fallback_fn(), {"mode": "offline_deterministic"}


class ResidentRoutingTests(unittest.TestCase):
    def test_conversation_purposes_use_resident_model(self):
        resident_purposes = [
            "chat_intent_and_directive_catcher",
            "assistant_tool_synthesis",
            "assistant_self_intro",
            "assistant_grounded_qa",
            "assistant_l1",
            "directive_confirm_reply",
            "curator_recommend",
        ]
        for key in resident_purposes:
            self.assertEqual(routing.DEFAULT_BUSINESS_MODELS[key]["model"], "resident", key)
        for key in ("librarian_step_1", "agent_rem_dreaming", "intake_classify_batch", "work_tagging", "atoms_tap2"):
            self.assertEqual(routing.DEFAULT_BUSINESS_MODELS[key]["model"], "qwen4_35b", key)
        for key in ("recap_tap1", "author_character_profile"):
            self.assertEqual(routing.DEFAULT_BUSINESS_MODELS[key]["model"], "gemma12b", key)

    def test_conversation_and_qa_skip_router_llm_via_deterministic_plan(self):
        with tempfile.TemporaryDirectory() as td:
            db = Db(pathlib.Path(td) / "chuanshu.db")
            try:
                catcher = ConversationalDirectiveCatcher(
                    memory=HierarchicalMemoryStore(db),
                    structured_llm=_RaisingRouterLLM(),
                    brief_builder=_BriefStub(),
                    shared_system_prefix="",
                )
                cases = [
                    ("《九霄问道》讲了什么？主要人物是谁？", "search_or_qa_library"),
                    ("推荐两本和《九霄问道》类似的书", "cross_book_recommend"),
                    ("给《九霄问道》的主角萧强写一份人物小传提案，先让我审核", "author_character_profile"),
                    ("你好馆长，今天过得怎么样？随便聊两句。", "library_summary"),
                ]
                for msg, expected in cases:
                    plan, _brief = catcher.plan_turn(role="steward", msg=msg)
                    self.assertEqual(plan.primary_intent, expected, msg)
                    self.assertEqual(plan.captured_directives, [], msg)
            finally:
                db.close()

    def test_maybe_restore_main_model_switches_back_when_idle(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "配置").mkdir()
            (root / "配置" / "models.json").write_text(
                json.dumps({"active_local": "gemma12b", "main_local": "qwen4_35b", "local": []}, ensure_ascii=False),
                encoding="utf-8",
            )
            eng = object.__new__(AssistantEngine)
            eng.root_dir = root
            eng.llm = type("_LLM", (), {"active_model": "gemma12b"})()
            eng._last_restore_main_try = 0.0
            calls = []
            import chuanshu.assistant.engine as eng_mod

            orig = eng_mod.llm_service.ensure_model_loaded
            try:
                eng_mod.llm_service.ensure_model_loaded = lambda rd, name, **kw: (calls.append((name, kw.get("current_model"))) or {"ok": True})
                self.assertTrue(eng._maybe_restore_main_model())
                self.assertEqual(eng.llm.active_model, "qwen4_35b")
                self.assertEqual(calls, [("qwen4_35b", "gemma12b")])
                # 已是主模型后不再调用切换
                self.assertFalse(eng._maybe_restore_main_model())
                # 前景推理槽被占用时绝不回切（否则会打断正在用 Gemma 写作的请求）
                eng.llm.active_model = "gemma12b"
                eng._last_restore_main_try = 0.0

                class _Gate:
                    is_busy = True

                eng.llm.gate = _Gate()
                calls.clear()
                self.assertFalse(eng._maybe_restore_main_model())
                self.assertEqual(calls, [])
            finally:
                eng_mod.llm_service.ensure_model_loaded = orig

    def test_driver_resolves_resident_to_current_model_without_switching(self):
        with tempfile.TemporaryDirectory() as td:
            db = Db(pathlib.Path(td) / "chuanshu.db")
            try:
                driver = LocalLLMDriver(db, active_model="gemma12b", mock_streamer=lambda _m, _t: [])
                route = driver.resolve_route("assistant_grounded_qa")
                self.assertEqual(route["model"], "gemma12b")
                self.assertEqual(route.get("route_mode"), "resident")
                driver.active_model = "qwen4_35b"
                route2 = driver.resolve_route("chat_intent_and_directive_catcher")
                self.assertEqual(route2["model"], "qwen4_35b")
                self.assertEqual(route2.get("route_mode"), "resident")
            finally:
                db.close()


class PreemptionTests(unittest.TestCase):
    def test_driver_raises_preempted_when_hook_requests(self):
        with tempfile.TemporaryDirectory() as td:
            db = Db(pathlib.Path(td) / "chuanshu.db")
            try:
                driver = LocalLLMDriver(db, active_model="gemma12b")
                driver.preempt_hook = lambda: True
                with self.assertRaises(LLMTaskPreempted):
                    driver.generate_text(
                        messages=[{"role": "user", "content": "hi"}],
                        purpose="recap_tap1",
                        target="t",
                    )
            finally:
                db.close()

    def test_scheduler_only_preempts_other_threads(self):
        sch = object.__new__(TaskScheduler)
        sch._p0_preempt_flag = threading.Event()
        sch._p0_preempt_lock = threading.Lock()
        sch._p0_preempt_owners = {-1: 1}
        self.assertFalse(sch.is_background_preempted())
        sch._p0_preempt_flag.set()
        self.assertTrue(sch.is_background_preempted())
        sch._p0_preempt_owners[threading.get_ident()] = 1
        self.assertFalse(sch.is_background_preempted())
        sch._p0_preempt_flag.clear()
        self.assertFalse(sch.is_background_preempted())


class MemoryAndDreamTests(unittest.TestCase):
    def test_chat_digest_is_merged_by_dream_and_never_pollutes_boss_rules(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                mem = HierarchicalMemoryStore(db, root_dir=root)
                dream = OpenClawDreamingEngine(
                    db=db,
                    memory=mem,
                    structured_llm=_OfflineStructuredStub(),
                    shared_system_prefix="",
                    root_dir=root,
                )
                before_rules = list(mem.get_boss_policy().rules)
                dream.stage_daytime_memory(
                    source_type="chat_digest",
                    scope_id="chat_digest",
                    raw_text="老板问：《九霄问道》讲了什么｜答：萧强经营当铺，接待荆轲与秦始皇",
                    topic_key="chat",
                    prelim_score=4,
                )
                # 语义近似的重复对话只保留一条
                dream.stage_daytime_memory(
                    source_type="chat_digest",
                    scope_id="chat_digest",
                    raw_text="老板问：《九霄问道》讲了什么｜答：萧强经营当铺，接待荆轲与秦始皇",
                    topic_key="chat",
                    prelim_score=4,
                )
                rep = dream.run_dream_cycle(max_batch=24)
                self.assertEqual(rep.scanned_count, 2)
                digest = mem.get_chat_digest(limit=5)
                self.assertEqual(len(digest), 1)
                self.assertIn("九霄问道", digest[0])
                self.assertEqual(mem.get_boss_policy().rules, before_rules)
                assembled = mem.assemble_scoped_memory_context(role="steward")
                self.assertIn("最近与老板聊过", assembled)
            finally:
                db.close()

    def test_directive_memo_merges_similar_entries(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                mem = HierarchicalMemoryStore(db, root_dir=root)
                mem.record_directive_memo("shared", "global", "shelf_rule", "凡是作者「辰东」的藏书一律单独排入「辰东专区」书架列", 10)
                mem.record_directive_memo("shared", "global", "shelf_rule", "凡是作者「辰东」的藏书一律单独排入「辰东专区」书架列", 10)
                rows = db.read_conn().execute(
                    "SELECT COUNT(*) AS c FROM assistant_memories WHERE role='shared' AND scope_id='global' AND mem_key LIKE 'shelf_rule:%'"
                ).fetchone()
                self.assertEqual(int(rows["c"]), 1)
            finally:
                db.close()

    def test_episodes_are_recorded_and_recalled_by_later_question(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                mem = HierarchicalMemoryStore(db, root_dir=root)
                mem.record_chat_episode(
                    role="steward",
                    session_id="s1",
                    question="《九霄问道》讲了什么？",
                    answer="萧强经营当铺，接待荆轲与秦始皇，与包子相恋。",
                )
                mem.record_chat_episode(
                    role="steward", session_id="s2", question="今天天气如何？", answer="本地不联网，无法查询天气。"
                )
                hits = mem.search_chat_episodes(["九霄问道"], exclude_question="另一个问题")
                self.assertEqual(len(hits), 1)
                self.assertIn("当铺", hits[0]["a"])
                # 新会话再问旧话题：问题关键词能召回旧对话并进入记忆卡
                card = mem.assemble_scoped_memory_context(role="steward", query_text="之前聊过《九霄问道》，再讲讲主角")
                self.assertIn("与当前问题相关的旧对话", card)
                self.assertIn("萧强经营当铺", card)
                # 线索词（非书名）也能靠上下文提示词找回
                card2 = mem.assemble_scoped_memory_context(role="steward", query_text="上次聊过的当铺那事还记得吗")
                self.assertIn("当铺", card2)
            finally:
                db.close()

    def test_profile_and_topic_threads_merge_and_render(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                mem = HierarchicalMemoryStore(db, root_dir=root)
                mem.update_user_profile(
                    [
                        {"field": "tastes", "text": "喜欢古典仙侠、穿越日常", "confidence": 0.9},
                        {"field": "tastes", "text": "喜欢古典仙侠、穿越日常", "confidence": 0.8},
                    ]
                )
                prof = mem.get_user_profile()
                self.assertEqual(len(prof["tastes"]), 1)
                self.assertEqual(int(prof["tastes"][0]["count"]), 2)
                self.assertIn("老板画像", mem.render_profile_card())
                t1 = mem.upsert_topic_thread("九霄问道 剧情", "问过当铺开局", "open", "s1")
                t2 = mem.upsert_topic_thread("九霄问道 剧情", "问过当铺开局与人物关系", "open", "s2")
                self.assertEqual(t1["topic_key"], t2["topic_key"])
                topics = mem.get_topic_threads()
                self.assertEqual(len(topics), 1)
                self.assertEqual(int(topics[0]["count"]), 2)
                self.assertEqual(len(mem.search_topic_threads(["九霄问道"])), 1)
                card = mem.assemble_scoped_memory_context(role="steward", query_text="九霄问道 后面聊到哪了")
                self.assertIn("相关长期话题", card)
                self.assertIn("老板画像", card)
            finally:
                db.close()

    def test_dream_consolidates_chat_digest_into_profile_and_topics(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                mem = HierarchicalMemoryStore(db, root_dir=root)
                dream = OpenClawDreamingEngine(
                    db=db,
                    memory=mem,
                    structured_llm=_ConsolidatingStub(),
                    shared_system_prefix="",
                    root_dir=root,
                )
                for txt in (
                    "老板问：《九霄问道》讲了什么？｜答：萧强经营当铺，接待荆轲与秦始皇",
                    "老板问：推荐两本类似九霄问道的书｜答：目前同类型较少",
                ):
                    dream.stage_daytime_memory(
                        source_type="chat_digest", scope_id="chat_digest", raw_text=txt, topic_key="chat", prelim_score=4
                    )
                rep = dream.run_dream_cycle(max_batch=24)
                self.assertGreaterEqual(rep.profile_updates_count, 1)
                self.assertGreaterEqual(rep.topics_updated_count, 1)
                prof = mem.get_user_profile()
                self.assertTrue(any("古典仙侠" in str(x.get("text")) for x in prof.get("tastes", [])))
                topics = mem.get_topic_threads()
                self.assertTrue(any("九霄问道" in str(t.get("title")) for t in topics))
                card = mem.assemble_scoped_memory_context(role="steward", query_text="上次聊过《九霄问道》，再推荐几本")
                self.assertIn("老板画像", card)
                self.assertIn("相关长期话题", card)
                self.assertIn("九霄问道", card)
            finally:
                db.close()

    def test_dream_pins_similar_boss_rules_only_once(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                mem = HierarchicalMemoryStore(db, root_dir=root)
                dream = OpenClawDreamingEngine(
                    db=db,
                    memory=mem,
                    structured_llm=_OfflineStructuredStub(),
                    shared_system_prefix="",
                    root_dir=root,
                )
                for txt in ("以后凡是辰东的书都单独排一列。", "凡是作者「辰东」的藏书一律单独排入「辰东专区」书架列"):
                    dream.stage_daytime_memory(
                        source_type="boss_chat", scope_id="global", raw_text=txt, topic_key="shelf_rule", prelim_score=9
                    )
                dream.run_dream_cycle(max_batch=24)
                policy = mem.get_boss_policy()
                hits = [x for x in policy.pinned_golden_rules + policy.rules if "辰东" in x]
                self.assertEqual(len(hits), 1, hits)
            finally:
                db.close()

    def test_same_author_shelf_rule_is_merged_across_wordings(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                mem = HierarchicalMemoryStore(db, root_dir=root)
                d1 = CapturedDirectiveItem(
                    kind="shelf_rule",
                    summary="凡是作者「辰东」的藏书一律单独排入「辰东专区」书架列",
                    dedicated_author_shelf="辰东",
                    importance_score=10,
                    pin_golden=True,
                )
                d2 = CapturedDirectiveItem(
                    kind="shelf_rule",
                    summary="凡是辰东的书都单独排一列",
                    dedicated_author_shelf="辰东",
                    importance_score=10,
                    pin_golden=True,
                )
                mem.apply_captured_directive_immediately(d1)
                mem.apply_captured_directive_immediately(d2)
                mem.record_directive_memo("shared", "global", "shelf_rule", d1.summary, 10)
                mem.record_directive_memo("shared", "global", "shelf_rule", d2.summary, 10)
                policy = mem.get_boss_policy()
                golden_hits = [x for x in policy.pinned_golden_rules if "辰东" in x]
                rule_hits = [x for x in policy.rules if "辰东" in x]
                # pinned 与 rules 互斥存储，合计只能有一条辰东规矩
                self.assertEqual(len(golden_hits) + len(rule_hits), 1, (golden_hits, rule_hits))
                directives = [d for d in policy.structured_directives if d.get("author") == "辰东"]
                self.assertEqual(len(directives), 1)
                rows = db.read_conn().execute(
                    "SELECT COUNT(*) AS c FROM assistant_memories WHERE role='shared' AND scope_id='global' AND mem_key LIKE 'shelf_rule:%'"
                ).fetchone()
                self.assertEqual(int(rows["c"]), 1)
            finally:
                db.close()

    def test_format_recent_history_keeps_roles_and_truncates(self):
        hist = [
            {"role": "user", "content": "《九霄问道》讲了什么？" + "很长" * 200},
            {"role": "assistant", "content": "萧强经营当铺，接待荆轲与秦始皇。"},
        ]
        text = AssistantEngine._format_recent_history(None, hist)
        self.assertIn("老板：", text)
        self.assertIn("我：", text)
        self.assertIn("九霄问道", text)
        self.assertLessEqual(len(text), 500)


if __name__ == "__main__":
    unittest.main()
