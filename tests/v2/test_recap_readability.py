"""脉络可读性与排队体验测试：引文变体兼容、标题兜底、引文预算、全馆 ETA、单任务暂停与优先级."""

from __future__ import annotations

import pathlib
import tempfile
import unittest

from chuanshu.pipelines.recap_atoms import (
    SENT_REF_VARIANT_DOLLAR_RE,
    SENT_REF_VARIANT_RANGE_RE,
    _fallback_recap_title,
)
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.llm.driver import LocalLLMDriver
from chuanshu.tasks.scheduler import EventHub, TaskScheduler


class _ComfyStub:
    def free_vram(self) -> bool:
        return True


class RecapReadabilityTests(unittest.TestCase):
    def test_range_and_dollar_variants_normalized(self):
        text = "他推门而入[§1-§4]，又停下脚步[$2]。"
        step1 = SENT_REF_VARIANT_RANGE_RE.sub(lambda m: f"[§{m.group(1)}]", text)
        step2 = SENT_REF_VARIANT_DOLLAR_RE.sub(lambda m: f"[§{m.group(1)}]", step1)
        self.assertEqual(step2, "他推门而入[§1]，又停下脚步[§2]。")

    def test_fallback_title_prefers_first_clause(self):
        body = "陈砚在长街尽头停下脚步，听见风铃轻响。\n随后他转身离开。"
        title = _fallback_recap_title(body, ["陈砚"], 3)
        self.assertEqual(title, "陈砚在长街尽头停下脚步")
        self.assertLessEqual(len(title), 16)

    def test_fallback_title_ignores_citation_marks(self):
        body = "[q_0123456789abcdef] 雨夜归人独行，灯火次第熄灭。"
        title = _fallback_recap_title(body, [], 0)
        self.assertIn("雨夜归人独行", title)
        self.assertNotIn("q_", title)

    def test_fallback_title_uses_name_when_body_too_short(self):
        title = _fallback_recap_title("很短。", ["柳氏"], 7)
        self.assertIn("柳氏", title)
        self.assertIn("第 8 片", title)


class QueueExperienceTests(unittest.TestCase):
    def _build(self, root: pathlib.Path) -> tuple[Db, TaskScheduler]:
        (root / "数据").mkdir(parents=True, exist_ok=True)
        db = Db(root / "chuanshu.db")
        blobs = BlobStore(db, root / "数据")
        exts = ExtensionManager(db)
        llm = LocalLLMDriver(db, active_model="gemma12b", mock_streamer=lambda _m, _t: ["ok"], root_dir=root)
        return db, TaskScheduler(db, blobs, exts, llm, _ComfyStub(), root, EventHub())

    def _seed_work(self, db: Db) -> str:
        wid = "work_ux_1"
        with db.write() as conn:
            conn.execute("INSERT INTO series (series_id, name) VALUES (?, ?)", ("series_ux_1", "排队体验书系"))
            conn.execute(
                "INSERT INTO works (work_id, title, author, series_id, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (wid, "排队体验测试书", "测试作者", "series_ux_1", "2026-12-21T00:00:00Z", "2026-12-21T00:00:00Z"),
            )
        return wid

    def test_priority_pause_resume_and_eta_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            db, sch = self._build(root)
            try:
                wid = self._seed_work(db)
                task = sch.enqueue_task(wid, "recap", chunk_idx=0, priority=70)
                tid = task["task_id"]

                self.assertTrue(sch.adjust_task_priority(tid, 95)["ok"])
                row = db.read_conn().execute("SELECT priority FROM tasks WHERE task_id = ?", (tid,)).fetchone()
                self.assertEqual(int(row["priority"]), 95)

                self.assertTrue(sch.pause_task(tid)["ok"])
                row = db.read_conn().execute("SELECT state FROM tasks WHERE task_id = ?", (tid,)).fetchone()
                self.assertEqual(row["state"], "paused")
                self.assertFalse(sch.pause_task(tid)["ok"], "已暂停的任务不能再次暂停")

                self.assertTrue(sch.resume_task(tid)["ok"])
                row = db.read_conn().execute("SELECT state FROM tasks WHERE task_id = ?", (tid,)).fetchone()
                self.assertEqual(row["state"], "queued")

                snap = sch.get_status_snapshot()
                self.assertIn("global_eta_sec", snap)
                self.assertIn("avg_task_sec", snap)
                self.assertIn("per_work_eta", snap)
                self.assertEqual(snap["queues"]["llm"], 1)
                self.assertEqual(snap["per_work_eta"][0]["work_id"], wid)
                self.assertEqual(snap["per_work_eta"][0]["remaining"], 1)
                self.assertGreater(snap["per_work_eta"][0]["seconds"], 0)

                self.assertFalse(sch.adjust_task_priority("task_missing", 90)["ok"])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
