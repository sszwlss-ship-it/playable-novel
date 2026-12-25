"""提示词槽接入回归：设置页保存的 *.user.md 必须真正进入发给本地模型的消息."""

from __future__ import annotations

from contextlib import contextmanager
import json
import pathlib
import tempfile
import unittest

from chuanshu.assistant.engine import AssistantEngine
from chuanshu.pipelines.raw_title_grouping import group_raw_titles
from chuanshu.pipelines.recap_atoms import TwoTapRecapPipeline
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.system.doctor import load_effective_prompt, load_prompts_with_upgrade_protection


def _write_prompt(root: pathlib.Path, filename: str, content: str) -> None:
    pdir = root / "配置" / "prompts"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / filename).write_text(content, encoding="utf-8")


class _FakeLLM:
    def __init__(self, root: pathlib.Path, author_line: str = "") -> None:
        self.root_dir = root
        self.author_line = author_line
        self.calls: list[dict] = []
        self.tap2_output: str | Exception = json.dumps({"lore": [], "edges": [], "visuals": []})

    @contextmanager
    def two_tap_atomic_session(self):
        yield

    def generate_text(self, messages, purpose, target, json_schema=None, fallback_fn=None, **kwargs):
        self.calls.append({"purpose": purpose, "messages": [dict(m) for m in messages]})
        if purpose == "recap_tap1":
            text = (
                "### 开局·夜雨来客\n张三推开木门，在桌上发现一封没有署名的信，心中顿生疑窦 [§0]。\n\n"
                "### 中盘·门外低语\n李四站在门外低声说明这封信是昨夜有人送来的，两人意识到事情绝不简单 [§1]。\n\n"
                "### 收束·天亮之前\n两人约定天亮前查清真相，为后续风波埋下伏笔 [§2]。\n"
                "TITLE: 夜雨来信"
            )
            if self.author_line:
                text += f"\nAUTHOR: {self.author_line}"
            return text, {"duration_ms": 12, "kv_cache_hit": False, "model": "qwen4_35b", "route_model": "gemma12b"}
        if isinstance(self.tap2_output, Exception):
            raise self.tap2_output
        return self.tap2_output, {"duration_ms": 9, "kv_cache_hit": True}


class PromptWiringTests(unittest.TestCase):
    def test_effective_prompt_precedence_and_official_upgrade_slots(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_prompt(root, "recap_tap1.md", "官方默认")
            self.assertEqual(load_effective_prompt(root / "配置", "recap_tap1", "fallback"), "官方默认")
            _write_prompt(root, "recap_tap1.user.md", "用户自定义")
            self.assertEqual(load_effective_prompt(root / "配置", "recap_tap1", "fallback"), "用户自定义")
            _write_prompt(root, "recap_tap1.user.md", "   \n")
            self.assertEqual(load_effective_prompt(root / "配置", "recap_tap1", "fallback"), "官方默认")
            self.assertEqual(load_effective_prompt(root / "配置", "not_exist", "兜底"), "兜底")
            keys = {p["key"] for p in load_prompts_with_upgrade_protection(root / "配置")}
            self.assertTrue({"recap_tap1", "lore_tap2", "steward", "assistant_base"} <= keys)

    def test_recap_pipeline_uses_editable_tap1_and_tap2_prompts(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_prompt(root, "recap_tap1.md", "官方脉络提示")
            _write_prompt(root, "recap_tap1.user.md", "自定义脉络系统提示词")
            _write_prompt(root, "lore_tap2.user.md", "自定义账本抽取提示词")

            db = Db(root / "chuanshu.db")
            try:
                blobs = BlobStore(db, root / "数据")
                text = (
                    "第一章 夜雨来客\n"
                    "张三推开木门，发现桌上放着一封没有署名的信。\n"
                    "李四站在门外低声说道，这封信是昨夜有人送来的。\n"
                    "两人对视一眼，都明白这件事绝不简单，决定天亮前查清真相。"
                )
                sha = blobs.put_bytes(text, "text/plain", "txt")
                lines = text.split("\n")
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name) VALUES ('s1', '测试书系')")
                    conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('w1', 's1', '夜雨来信')")
                    conn.execute(
                        """INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256, char_count, line_count)
                           VALUES ('e1', 'w1', 'test.txt', ?, ?, ?, ?)""",
                        (sha, sha, len(text), len(lines)),
                    )
                    conn.execute("UPDATE works SET active_edition_id = 'e1' WHERE work_id = 'w1'")
                    conn.execute(
                        """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest)
                           VALUES ('c1', 'e1', 0, 0, ?, ?, 'digest-test-1')""",
                        (len(lines) - 1, len(text)),
                    )

                llm = _FakeLLM(root)
                pipe = TwoTapRecapPipeline(db, blobs, ExtensionManager(db), llm)
                res = pipe.run_chunk_two_tap("c1")
                self.assertEqual(res["quotes_anchored"], 3)
                self.assertEqual(len(llm.calls), 2)

                tap1, tap2 = llm.calls
                self.assertEqual(tap1["purpose"], "recap_tap1")
                self.assertTrue(tap1["messages"][0]["content"].startswith("自定义脉络系统提示词"))
                self.assertIn("【固定输出约束】", tap1["messages"][0]["content"])
                self.assertIn("TITLE", tap1["messages"][1]["content"])

                self.assertEqual(tap2["purpose"], "atoms_tap2")
                # Two-Tap 必须共享完全相同的前缀，Tap2 提示词只追加在最后一条 user 消息
                self.assertEqual(tap2["messages"][0], tap1["messages"][0])
                self.assertEqual(tap2["messages"][1], tap1["messages"][1])
                self.assertIn("自定义账本抽取提示词", tap2["messages"][-1]["content"])
                self.assertIn("JSON", tap2["messages"][-1]["content"])

                # 运行期改 *.user.md 下一条即生效，无需重启
                _write_prompt(root, "recap_tap1.user.md", "更新后的脉络提示词")
                pipe.run_chunk_two_tap("c1")
                self.assertTrue(llm.calls[2]["messages"][0]["content"].startswith("更新后的脉络提示词"))

                # 第二次推理中断时保留第一步。即便重试返回无法写成 JSON 的集合，也只保存为待审稿。
                checkpoints = []
                llm.calls.clear()
                llm.tap2_output = TimeoutError("第二步中断")
                with self.assertRaises(TimeoutError):
                    pipe.run_chunk_two_tap("c1", save_checkpoint=checkpoints.append)
                llm.tap2_output = "{'lore': [{'detail': {'a', 'b'}}], 'edges': [], 'visuals': []}"
                result = pipe.run_chunk_two_tap("c1", checkpoint=checkpoints[-1], save_checkpoint=checkpoints.append)
                self.assertEqual([c["purpose"] for c in llm.calls], ["recap_tap1", "atoms_tap2", "atoms_tap2"])
                self.assertTrue(result["used_fallback"])
                self.assertEqual(result["recap_state"], "draft_ready")
                self.assertEqual(result["actual_model"], "qwen4_35b")
            finally:
                db.close()

    def test_recap_tap1_backfills_author_from_explicit_signature(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db = Db(root / "chuanshu.db")
            try:
                blobs = BlobStore(db, root / "数据")
                text = (
                    "作者：夜雨楼主\n"
                    "第一章 夜雨来客\n"
                    "张三推开木门，发现桌上放着一封没有署名的信。\n"
                    "李四站在门外低声说道，这封信是昨夜有人送来的。\n"
                    "两人对视一眼，都明白这件事绝不简单，决定天亮前查清真相。"
                )
                sha = blobs.put_bytes(text, "text/plain", "txt")
                lines = text.split("\n")
                with db.write() as conn:
                    conn.execute("INSERT INTO series(series_id, name) VALUES ('s1', '测试书系')")
                    conn.execute("INSERT INTO works(work_id, series_id, title) VALUES ('w1', 's1', '夜雨来信')")
                    conn.execute(
                        """INSERT INTO editions(edition_id, work_id, original_filename, raw_sha256, clean_sha256, char_count, line_count)
                           VALUES ('e1', 'w1', 'test.txt', ?, ?, ?, ?)""",
                        (sha, sha, len(text), len(lines)),
                    )
                    conn.execute("UPDATE works SET active_edition_id = 'e1' WHERE work_id = 'w1'")
                    conn.execute(
                        """INSERT INTO chunks(chunk_id, edition_id, chunk_idx, line_start, line_end, char_count, slice_digest)
                           VALUES ('c1', 'e1', 0, 0, ?, ?, 'digest-author-1')""",
                        (len(lines) - 1, len(text)),
                    )
                llm = _FakeLLM(root, author_line="夜雨楼主")
                pipe = TwoTapRecapPipeline(db, blobs, ExtensionManager(db), llm)
                res = pipe.run_chunk_two_tap("c1")
                self.assertEqual(res["author_detected"], "夜雨楼主")
                conn = db.read_conn()
                self.assertEqual(conn.execute("SELECT author FROM works WHERE work_id='w1'").fetchone()["author"], "夜雨楼主")
                self.assertNotIn("AUTHOR:", conn.execute("SELECT recap_markdown FROM chunks WHERE chunk_id='c1'").fetchone()["recap_markdown"])
                self.assertIn("AUTHOR:", llm.calls[0]["messages"][1]["content"])
            finally:
                db.close()

    def test_title_grouping_uses_editable_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_prompt(root, "raw_title_grouping.user.md", "自定义书名分组提示词")
            llm = _FakeLLM(root)
            group_raw_titles(["甲.txt", "乙.txt"], llm, root_dir=root)
            self.assertEqual(llm.calls[0]["messages"][0]["content"], "自定义书名分组提示词")

    def test_engine_injects_assistant_base_and_steward_prompts_by_role(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_prompt(root, "assistant_base.md", "官方基座")
            _write_prompt(root, "assistant_base.user.md", "用户基座")
            _write_prompt(root, "steward.md", "官方总管规则")
            _write_prompt(root, "steward.user.md", "用户总管规则")

            engine = object.__new__(AssistantEngine)
            engine.root_dir = root
            engine.shared_system_prefix = "未使用的旧快照"
            self.assertEqual(engine._system_prompt_for("steward"), "用户基座\n\n用户总管规则")
            self.assertEqual(engine._system_prompt_for("companion"), "用户基座")
            self.assertEqual(engine._system_prompt_for("classifier"), "用户基座")
            # 删除 .user.md 后回落到官方 *.md
            (root / "配置" / "prompts" / "steward.user.md").unlink()
            self.assertEqual(engine._system_prompt_for("steward"), "用户基座\n\n官方总管规则")

    def test_engine_init_keeps_all_components_after_adding_prompt_helper(self):
        from chuanshu.llm.driver import LocalLLMDriver
        from chuanshu.tasks.scheduler import EventHub, TaskScheduler

        class _ComfyStub:
            def free_vram(self):
                return True

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "数据").mkdir()
            db = Db(root / "chuanshu.db")
            try:
                blobs = BlobStore(db, root / "数据")
                exts = ExtensionManager(db)
                llm = LocalLLMDriver(db, root_dir=root)
                scheduler = TaskScheduler(db, blobs, exts, llm, _ComfyStub(), root, EventHub())
                engine = AssistantEngine(db, exts, llm, scheduler, EventHub(), blobs=blobs)
                for attr in ("mailbox", "memory", "dreaming", "catcher", "probes", "shift", "brief_builder"):
                    self.assertTrue(hasattr(engine, attr), f"AssistantEngine.__init__ 缺少 {attr}")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
