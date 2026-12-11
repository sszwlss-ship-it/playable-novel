import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "src")

import task_runner as T


class MarkerChecks(unittest.TestCase):
    def test_start_carries_line_range(self):
        self.assertEqual(T.parse_marker("[CHUNK_START] 7 1990-2683"), ("start", 7, "1990-2683"))

    def test_done_carries_score_as_float(self):
        ev = T.parse_marker("[CHUNK_DONE] 3 92")
        self.assertEqual(ev[0], "done")
        self.assertEqual(ev[1], 3)
        self.assertEqual(ev[2], 92.0)

    def test_fail_has_no_payload(self):
        self.assertEqual(T.parse_marker("[CHUNK_FAIL] 12"), ("fail", 12, None))

    def test_ordinary_output_is_ignored(self):
        for line in ("第 3 片 · 第 492-695 行", "", "  提示：质量分 80",
                     "切片 chars，片长 33000，共 14 片", "[CHUNK_XSTART] 1 2-3"):
            self.assertIsNone(T.parse_marker(line), line)

    def test_reason_after_marker_does_not_break_parse(self):
        # 真实日志里 marker 独占一行，但缩进/尾随空格不该影响识别
        self.assertEqual(T.parse_marker("  [CHUNK_START] 1 1-165  "), ("start", 1, "1-165"))


class EtaChecks(unittest.TestCase):
    def test_uses_average(self):
        self.assertEqual(T.eta_from(45.0, 4), 180)

    def test_falls_back_when_average_missing(self):
        self.assertEqual(T.eta_from(None, 2), int(round(T.DEFAULT_AVG_SEC * 2)))

    def test_never_negative(self):
        self.assertEqual(T.eta_from(45.0, -3), 0)


class StateFileChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.runner = T.Runner(out_dir=self.dir)

    def tearDown(self):
        self.runner.stop()
        self.tmp.cleanup()

    def test_roundtrip_keeps_queue(self):
        tid = self.runner.enqueue("北岸来信", "recap", only=7)
        saved = json.loads((self.dir / ".task.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["queue"][0]["id"], tid)
        self.assertEqual(saved["queue"][0]["args"], {"only": 7})
        self.assertEqual(saved["queue"][0]["state"], "queued")
        self.assertIn("server_now", saved)
        self.assertGreater(saved["tick"], 0)

    def test_status_is_a_copy(self):
        self.runner.enqueue("甲")
        snap = self.runner.status()
        snap["queue"].clear()
        self.assertEqual(len(self.runner.state["queue"]), 1)

    def test_recover_downgrades_dangling_current(self):
        state = {"current": {"id": "t1", "book": "北岸来信", "state": "running"},
                 "queue": [{"id": "t2", "state": "queued"}], "recent": []}
        T.TASK_FILE = self.dir / ".task.json"
        T.save_state(state)
        got = T.recover(T.load_state())
        self.assertIsNone(got["current"])
        self.assertEqual(got["recent"][0]["state"], "failed")
        self.assertEqual(got["queue"][0]["state"], "queued")   # 排队的不受影响

    def test_recover_clears_dead_lock(self):
        lock = self.dir / ".running"
        T.LOCK_FILE = lock
        lock.write_text("999999\n", encoding="utf-8")           # 几乎不可能存活的 PID
        T.recover({"queue": [], "recent": [], "current": None})
        self.assertFalse(lock.exists())


class SourceChecks(unittest.TestCase):
    def test_recent_avg_reads_jsonl(self):
        with tempfile.TemporaryDirectory() as d:
            md = Path(d) / "书_解说.md"
            md.write_text("", encoding="utf-8")
            rows = [{"elapsed_sec": 40}, {"elapsed_sec": 50}, {"elapsed_sec": 60}]
            (Path(d) / "耗时质量.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows), encoding="utf-8")
            self.assertEqual(T.recent_avg_sec(md), 50.0)

    def test_recent_avg_missing_returns_none(self):
        with tempfile.TemporaryDirectory() as d:
            md = Path(d) / "书_解说.md"
            md.write_text("", encoding="utf-8")
            self.assertIsNone(T.recent_avg_sec(md))

    def test_chunk_total_prefers_plan(self):
        with tempfile.TemporaryDirectory() as d:
            md = Path(d) / "书_解说.md"
            md.write_text("", encoding="utf-8")
            Path(str(md) + ".plan.json").write_text(
                json.dumps({"chunks": [{"id": i} for i in range(9)]}), encoding="utf-8")
            self.assertEqual(T.chunk_total(md), 9)

    def test_probe_metrics_returns_none_when_absent(self):
        # 9 端口一般没人听；探测失败必须安静返回 None，不能抛
        self.assertIsNone(T.probe_metrics("http://127.0.0.1:9/metrics", timeout=0.2))


class StageModelChecks(unittest.TestCase):
    def test_reads_mapping_and_ignores_unknown(self):
        import config
        old = config.STAGE_MODELS_PATH
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "阶段模型.json"
            path.write_text(json.dumps({
                "graph": "qwen4_35b", "tag": "", "bad": "不存在",
            }), encoding="utf-8")
            config.STAGE_MODELS_PATH = path
            try:
                self.assertEqual(config.stage_model("graph"), "qwen4_35b")
                self.assertEqual(config.stage_model("tag"), "")
                self.assertEqual(config.stage_model("bad"), "")
                self.assertEqual(config.stage_model("missing"), "")
            finally:
                config.STAGE_MODELS_PATH = old

    def test_missing_file_means_follow_running_model(self):
        import config
        old = config.STAGE_MODELS_PATH
        config.STAGE_MODELS_PATH = Path(tempfile.gettempdir()) / "不存在的阶段模型.json"
        try:
            self.assertEqual(config.stage_model("graph"), "")
        finally:
            config.STAGE_MODELS_PATH = old


class ArtSchedulingChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runner = T.Runner(out_dir=Path(self.tmp.name))

    def tearDown(self):
        self.runner.stop()
        self.tmp.cleanup()

    def test_front_task_jumps_the_queue(self):
        self.runner.enqueue("甲")
        self.runner.enqueue("乙")
        self.runner.enqueue("丙", "graph", front=True)
        self.assertEqual([t["book"] for t in self.runner.state["queue"]], ["丙", "甲", "乙"])
        self.assertNotIn("front", self.runner.state["queue"][0]["args"])

    def test_enqueue_art_front_jumps_the_queue(self):
        self.runner.enqueue("甲")
        self.runner.enqueue_art("乙", [{"target": "theme"}], front=True)
        self.assertEqual(self.runner.state["queue"][0]["book"], "乙")

    def test_enqueue_art_merges_same_config_into_one_batch(self):
        self.runner.enqueue_art("甲", [{"target": "portrait", "character": "甲角色",
                                        "style": "cinematic", "profile": "moss_image"}])
        self.runner.enqueue_art("甲", [{"target": "portrait", "character": "乙角色",
                                        "style": "cinematic", "profile": "moss_image"}])
        queue = self.runner.state["queue"]
        self.assertEqual(len(queue), 1)
        self.assertEqual([row["character"] for row in queue[0]["args"]["plan"]], ["甲角色", "乙角色"])

    def test_enqueue_art_rejects_same_position_with_other_config(self):
        self.runner.enqueue_art("甲", [{"target": "portrait", "character": "甲角色", "style": "cinematic"}])
        with self.assertRaises(ValueError):
            self.runner.enqueue_art("甲", [{"target": "portrait", "character": "甲角色", "style": "ink"}])

    def test_dossier_all_raises_max_people(self):
        cmd = self.runner._command("dossier", Path("输入/甲.txt"), Path("输出/甲/甲_解说.md"), {"all": True})
        self.assertIn("--max-people", cmd)
        self.assertIn("60", cmd)
        self.assertIn("--auto-funnel", cmd)
        plain = self.runner._command("dossier", Path("输入/甲.txt"), Path("输出/甲/甲_解说.md"), {})
        self.assertNotIn("--max-people", plain)
        self.assertIn("--auto-funnel", plain)

    def test_await_model_returns_true_when_ready(self):
        class Svc:
            READY_TIMEOUT_SEC = 5

            def is_up(self, timeout=1.5):
                return True

            def status(self):
                return {"phase": "ready"}

        self.assertTrue(self.runner._await_model(Svc(), "t1"))

    def test_await_model_returns_false_when_cancelled(self):
        class Svc:
            READY_TIMEOUT_SEC = 5

            def is_up(self, timeout=1.5):
                return False

            def status(self):
                return {"phase": "starting"}

        self.runner._cancelled.add("t1")
        self.assertFalse(self.runner._await_model(Svc(), "t1"))

    def test_await_model_raises_when_start_failed(self):
        class Svc:
            READY_TIMEOUT_SEC = 5

            def is_up(self, timeout=1.5):
                return False

            def status(self):
                return {"phase": "failed"}

        with self.assertRaises(RuntimeError):
            self.runner._await_model(Svc(), "t1")

    def test_run_art_releases_idle_text_service_before_generating(self):
        from unittest.mock import patch
        import art_pipeline
        import model_service

        task = {"id": "t1", "book": "甲", "action": "art", "args": {"target": "theme"}}
        with patch.object(model_service, "status", return_value={"alive": True, "phase": "ready"}), \
                patch.object(model_service, "stop", return_value={"ok": True}) as stop, \
                patch.object(model_service, "is_up", return_value=False), \
                patch.object(art_pipeline, "generate", return_value={"assetId": "x"}):
            self.runner._run_art(task)
        stop.assert_called_once()
        self.assertEqual(self.runner.state["recent"][0]["state"], "done")


class LockWaitChecks(unittest.TestCase):
    """别的进程占着加工锁时，队列任务要等，不能秒失败。

    线上现象：菜单/收尾脚本持锁跑批时，网页点「开始解说」的任务
    立刻失败成「已有加工任务正在运行」，看起来像这本书启动不了。
    """

    def setUp(self):
        import process_utils
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.runner = T.Runner(out_dir=self.dir)
        self.lock = self.dir / ".running"
        process_utils.acquire_lock(self.lock)      # 模拟另一个进程正在跑

    def tearDown(self):
        import process_utils
        process_utils.release_lock(self.lock)
        self.runner.stop()
        self.tmp.cleanup()

    def test_waits_for_other_process_instead_of_failing(self):
        import threading
        import time as _time
        from unittest.mock import patch
        import process_utils
        task = {"id": "t1", "book": "甲", "action": "recap", "state": "running"}
        with self.runner._lock:
            self.runner.state["current"] = {"id": "t1", "book": "甲", "state": "running"}
        result = {}
        original = _time.sleep

        def worker():
            result["acquired"] = self.runner._acquire_lock_waiting(task)

        with patch.object(T.time, "sleep", lambda _s: original(0.02)):
            thread = threading.Thread(target=worker)
            thread.start()
            original(0.2)
            self.assertEqual(result, {})                       # 还在等，没判失败
            self.assertIn("等待其他进程", self.runner.state["current"]["step_note"])
            process_utils.release_lock(self.lock)
            thread.join(3)
        self.assertTrue(result.get("acquired"))
        self.assertEqual(self.runner.state["current"]["state"], "running")


if __name__ == "__main__":
    unittest.main()
