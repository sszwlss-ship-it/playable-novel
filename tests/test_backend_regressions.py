"""Backend regressions from the browser audit; all data lives in temporary trees."""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

sys.path.insert(0, "src")

import config
import bookinfo
import library_catalog
import library_server as server
import model_service
import process_utils
import site_config
import task_runner as tasks
import user_state
import run_novel


class AtomicPublishRegressions(unittest.TestCase):
    def test_transient_windows_file_handle_does_not_lose_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "new", Path(tmp) / "current"
            src.write_text("published", encoding="utf-8")
            dst.write_text("old", encoding="utf-8")
            denied = PermissionError()
            denied.winerror = 32
            replace = os.replace
            with patch.object(process_utils.os, "replace",
                              side_effect=[denied, denied, None]) as mocked:
                def retry(source, destination):
                    if mocked.call_count <= 2:
                        raise denied
                    return replace(source, destination)

                mocked.side_effect = retry
                process_utils.replace_file(src, dst)
            self.assertEqual(dst.read_text(encoding="utf-8"), "published")
            self.assertEqual(mocked.call_count, 3)


class BackendTree(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.base = Path(self.tmp)
        self.input = self.base / "input"
        self.output = self.base / "output"
        self.input.mkdir()
        self.output.mkdir()
        for name, value in (("ROOT", self.input), ("OUT_DIR", self.output),
                            ("PROJECTS_DIR", self.output)):
            self.stack.enter_context(patch.object(config, name, value))
        for name, value in (("OUT_DIR", self.output),
                            ("TASK_FILE", self.output / ".task.json"),
                            ("LOG_FILE", self.output / ".task.log"),
                            ("LOCK_FILE", self.output / ".running")):
            self.stack.enter_context(patch.object(tasks, name, value))
        self.stack.enter_context(patch.object(tasks, "probe_metrics", return_value=None))
        # 任务会自动拉起文本模型（见 task_runner._run）：测试里没有模型服务，
        # 不拦住会真的去启动 llama-server 并等到超时，任务也就永远产不出 FakeProcess。
        self.stack.enter_context(patch.object(model_service, "is_up", return_value=True))
        self.runner = tasks.Runner()
        self.addCleanup(self.runner.stop)

    def source(self, book="甲"):
        path = self.input / f"{book}.txt"
        path.write_text("第一章\n" + "测试正文。" * 300, encoding="utf-8")
        return path


class FakeProcess:
    """Popen-shaped process with deterministic marker output and no child process."""
    pid = 987654321

    def __init__(self, lines=(), before_output=None):
        self.lines = lines
        self.before_output = before_output
        self.terminated = False
        self.finished = False
        self.stdout = self._output()

    def _output(self):
        if self.before_output:
            self.before_output()
        yield from self.lines
        self.finished = True

    def wait(self, timeout=None):
        self.finished = True
        return -15 if self.terminated else 0

    def poll(self):
        return (-15 if self.terminated else 0) if self.finished or self.terminated else None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


class TaskRegressions(BackendTree):
    def run_fake(self, proc):
        self.source()
        tid = self.runner.enqueue("甲")
        task = next(t for t in self.runner.state["queue"] if t["id"] == tid)
        # The heartbeat is unrelated to these marker and lifecycle checks.
        with patch.object(tasks.subprocess, "Popen", return_value=proc), \
                patch.object(self.runner, "_beat", return_value=None):
            self.runner._run_one(task)
        return tid

    def test_recover_does_not_requeue_interrupted_task_and_deduplicates_history(self):
        running = {"id": "old", "book": "甲", "action": "recap", "state": "running"}
        queued = {"id": "next", "book": "乙", "action": "recap", "state": "queued"}
        state = {"current": dict(running), "queue": [dict(running), dict(queued)],
                 "recent": [dict(running, state="failed"), dict(running, state="done")]}
        recovered = tasks.recover(state)
        self.assertIsNone(recovered["current"])
        self.assertEqual([t["id"] for t in recovered["queue"]], ["next"])
        history = [t for t in recovered["recent"] if t["id"] == "old"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["state"], "failed")
        recovered = tasks.recover(recovered)
        self.assertEqual(len([t for t in recovered["recent"] if t["id"] == "old"]), 1)

    def test_recover_preserves_tasks_that_were_only_queued(self):
        state = {"current": None, "queue": [{"id": "q", "book": "甲", "state": "queued"}],
                 "recent": []}
        self.assertEqual(tasks.recover(state)["queue"][0]["id"], "q")

    def test_enqueue_rejects_duplicate_in_runner(self):
        self.runner.enqueue("甲", "recap")
        with self.assertRaises(ValueError):
            self.runner.enqueue("甲", "recap")
        self.assertEqual(len(self.runner.status()["queue"]), 1)

    def test_enqueue_allows_distinct_stages(self):
        self.runner.enqueue("甲", "recap")
        self.runner.enqueue("甲", "tag")
        self.assertEqual(len(self.runner.status()["queue"]), 2)

    def test_enqueue_duplicate_check_is_atomic_for_concurrent_requests(self):
        gate = threading.Barrier(5)
        accepted, rejected = [], []

        def submit():
            gate.wait(timeout=3)
            try:
                accepted.append(self.runner.enqueue("甲", "recap"))
            except ValueError:
                rejected.append(True)

        threads = [threading.Thread(target=submit) for _ in range(4)]
        for thread in threads:
            thread.start()
        gate.wait(timeout=3)
        for thread in threads:
            thread.join(timeout=3)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(len(rejected), 3)

    def test_running_task_is_removed_from_queue(self):
        snapshots = []
        self.run_fake(FakeProcess(["[CHUNK_DONE] 1 90\n"],
                                  before_output=lambda: snapshots.append(self.runner.status())))
        self.assertIsNotNone(snapshots[0]["current"])
        self.assertEqual(snapshots[0]["queue"], [])

    def test_cancel_queued_task_records_cancelled_history(self):
        tid = self.runner.enqueue("甲")
        self.assertTrue(self.runner.cancel(tid))
        state = self.runner.status()
        self.assertEqual(state["queue"], [])
        entries = [t for t in state["recent"] if t["id"] == tid]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["state"], "cancelled")

    def test_cancel_running_task_terminates_process_and_keeps_cancelled_state(self):
        cancel_results = []

        def cancel_current():
            tid = self.runner.status()["current"]["id"]
            cancel_results.append(self.runner.cancel(tid))

        proc = FakeProcess(before_output=cancel_current)
        tid = self.run_fake(proc)
        self.assertEqual(cancel_results, [True])
        self.assertTrue(proc.terminated)
        state = self.runner.status()
        self.assertIsNone(state["current"])
        self.assertEqual(next(t for t in state["recent"] if t["id"] == tid)["state"], "cancelled")

    def test_first_generated_plan_refreshes_total_on_marker(self):
        md = self.output / "甲" / "甲_解说.md"
        md.parent.mkdir()
        self.runner.state["current"] = {
            "id": "first", "book": "甲", "action": "recap", "state": "running",
            "chunk_total": None, "chunk_done": 0,
        }
        Path(str(md) + ".plan.json").write_text(json.dumps({
            "chunks": [{"start": 1, "end": 2}, {"start": 3, "end": 4}],
        }), encoding="utf-8")
        self.runner._on_line("[CHUNK_START] 1 1-2\n")
        self.assertEqual(self.runner.status()["current"]["chunk_total"], 2)

    def test_retry_reports_existing_progress_and_only_plans_missing_piece(self):
        md = self.output / "甲" / "甲_解说.md"
        md.parent.mkdir()
        md.write_text("\n".join(f"<!-- chunk {i} -->\n" + "正文。" * 60
                                for i in range(37) if i != 16), encoding="utf-8")
        Path(str(md) + ".plan.json").write_text(json.dumps({"chunks": [{}] * 37}), encoding="utf-8")
        states = []
        self.run_fake(FakeProcess(["[RECAP_PLAN] 37 1\n", "[CHUNK_START] 17 1-2\n", "[CHUNK_DONE] 17 90\n"],
                                  before_output=lambda: states.append(self.runner.status()["current"])))
        self.assertEqual(states[0]["chunk_done"], 0)
        self.assertEqual(len(states[0]["chunk_completed"]), 36)
        self.assertNotIn(17, states[0]["chunk_completed"])
        final = self.runner.status()["recent"][0]
        self.assertEqual(final["chunk_planned"], 1)
        self.assertEqual(final["chunk_done"], 1)
        self.assertEqual(final["chunk_completed"], list(range(1, 38)))

    def test_chunk_fail_cannot_be_reported_as_done_even_if_process_returns_zero(self):
        tid = self.run_fake(FakeProcess(["[CHUNK_START] 1 1-2\n", "[CHUNK_FAIL] 1\n"]))
        entry = next(t for t in self.runner.status()["recent"] if t["id"] == tid)
        self.assertEqual(entry["state"], "failed")


class HttpFixture(BackendTree):
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(server, "CATALOG_BUILDER", return_value={"books": []}))
        self.stack.enter_context(patch.object(server.model_service, "is_up", return_value=False))
        self.stack.enter_context(patch.object(user_state, "STATE_DIR", self.base / "state"))
        self.stack.enter_context(patch.object(user_state, "STATE_FILE", self.base / "state" / "state.json"))
        self.stack.enter_context(patch.object(site_config, "UI_PATH", self.base / "ui.json"))
        self.stack.enter_context(patch.object(site_config, "PIPELINE_PATH", self.base / "pipeline.json"))
        handler = type("IsolatedHandler", (server.Handler,), {"runner": self.runner})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)

    def request(self, method, path, body=None, raw=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=3)
        payload = raw if raw is not None else json.dumps(body).encode("utf-8") if body is not None else None
        connection.request(method, path, body=payload,
                           headers={"Content-Type": "application/octet-stream" if raw is not None else "application/json"})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        try:
            decoded = json.loads(data)
        except ValueError:
            decoded = {"raw": data.decode("utf-8", errors="replace")}
        return response.status, decoded


class HttpRegressions(HttpFixture):
    def test_cancel_route_reaches_real_runner(self):
        tid = self.runner.enqueue("甲")
        code, body = self.request("POST", "/api/cancel", {"task_id": tid})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(self.runner.status()["queue"], [])

    def test_export_rejects_book_path_before_filesystem_lookup(self):
        code, body = self.request("GET", "/api/export?book=" + quote("../outside", safe=""))
        self.assertEqual(code, 400, body)
        self.assertEqual(body["slug"], "book_id_invalid")

    def test_run_retry_and_graph_reject_existing_source_outside_input(self):
        (self.base / "outside.txt").write_text("正文" * 600, encoding="utf-8")
        for route in ("/api/run", "/api/retry", "/api/graph"):
            with self.subTest(route=route):
                code, body = self.request("POST", route, {"book": "../outside", "chunk": 1})
                self.assertEqual(code, 400, body)
                self.assertEqual(body["slug"], "book_id_invalid")
        self.assertEqual(self.runner.status()["queue"], [])

    def test_gbk_upload_word_count_matches_catalog_and_preserves_text(self):
        text = "第一章\r\n" + "中文 正文\t\r\n" * 400
        code, body = self.request("POST", "/api/upload?name=" + quote("编码.txt"),
                                  raw=text.encode("gb18030"))
        self.assertEqual(code, 200, body)
        self.assertEqual(body["chars"], library_catalog.count_chars(text))
        self.assertEqual((self.input / "编码.txt").read_bytes(), text.encode("utf-8"))

    def test_invalid_state_types_return_400_without_writing_file(self):
        for invalid in ({"reading": []}, {"prefs": None}, {"recent": {}},
                        {"reading": {"甲": "bad"}}, {"recent": [7]}):
            with self.subTest(invalid=invalid):
                code, body = self.request("PUT", "/api/state", invalid)
                self.assertEqual(code, 400, body)
                self.assertEqual(body["slug"], "state_invalid")
                self.assertFalse(user_state.STATE_FILE.exists())

    def test_pipeline_patch_validates_ranges_after_merging_existing_values(self):
        for invalid in ({"targetWordsMin": 1000}, {"qualityFloor": 90},
                        {"rewriteThreshold": 40}):
            with self.subTest(invalid=invalid):
                code, body = self.request("PUT", "/api/config", {
                    "section": "pipeline", "data": invalid,
                })
                self.assertEqual(code, 422, body)
                self.assertEqual(body["slug"], "config_invalid")
                self.assertFalse(site_config.PIPELINE_PATH.exists())


class StateConcurrencyRegressions(BackendTree):
    def test_concurrent_reading_updates_to_two_books_are_both_preserved(self):
        with patch.object(user_state, "STATE_DIR", self.base / "state"), \
                patch.object(user_state, "STATE_FILE", self.base / "state" / "state.json"):
            original_read = user_state.read
            first_read = threading.Event()
            second_read = threading.Event()
            sequence_lock = threading.Lock()
            sequence = []
            errors = []

            def delayed_first_read():
                snapshot = original_read()
                with sequence_lock:
                    sequence.append(True)
                    index = len(sequence)
                if index == 1:
                    first_read.set()
                    # An unlocked merge lets the second read race ahead here. A
                    # locked merge waits briefly, then completes before that read.
                    second_read.wait(timeout=0.15)
                elif index == 2:
                    second_read.set()
                return snapshot

            def update(book, chunk):
                try:
                    user_state.merge({"reading": {book: {"lastChunk": chunk,
                                                         "updatedAt": "2026-12-05"}}})
                except Exception as exc:
                    errors.append(exc)

            with patch.object(user_state, "read", side_effect=delayed_first_read):
                first = threading.Thread(target=update, args=("甲", 2))
                second = threading.Thread(target=update, args=("乙", 7))
                first.start()
                self.assertTrue(first_read.wait(timeout=2))
                second.start()
                first.join(timeout=3)
                second.join(timeout=3)
                self.assertFalse(first.is_alive() or second.is_alive())
            self.assertEqual(errors, [])
            state = original_read()
            self.assertEqual(state["reading"]["甲"]["lastChunk"], 2)
            self.assertEqual(state["reading"]["乙"]["lastChunk"], 7)


class EncodingAndProcessRegressions(BackendTree):
    def test_original_reader_and_catalog_decode_identical_gbk_and_bom_utf16(self):
        text = "第一章 潮汐观测记\n她在仓库门边找到了一枚旧站牌。\n第二章\n再次相遇。"
        fixtures = {
            "gb18030": text.encode("gb18030"),
            "utf-16-le-bom": b"\xff\xfe" + text.encode("utf-16-le"),
            "utf-16-be-bom": b"\xfe\xff" + text.encode("utf-16-be"),
        }
        for name, raw in fixtures.items():
            with self.subTest(encoding=name):
                path = self.input / f"{name}.txt"
                path.write_bytes(raw)
                encoding, catalog_text, size = library_catalog.detect_text(path)
                self.assertIsNotNone(encoding)
                self.assertEqual(catalog_text, text)
                self.assertEqual("\n".join(bookinfo._read_lines_raw(path)), text)
                self.assertEqual(size, len(raw))

    def test_process_probe_detects_self_and_dead_pid_without_windows_signals(self):
        if os.name == "nt":
            with patch.object(process_utils.os, "kill",
                              side_effect=AssertionError("Windows probe must never signal a process")):
                self.assertTrue(process_utils.pid_alive(os.getpid()))
                self.assertFalse(process_utils.pid_alive(987654321))
        else:
            self.assertTrue(process_utils.pid_alive(os.getpid()))
            self.assertFalse(process_utils.pid_alive(987654321))
        self.assertFalse(process_utils.pid_alive(0))
        self.assertFalse(process_utils.pid_alive(-1))

    def test_stale_lock_recovery_allows_only_one_concurrent_owner(self):
        lock = self.output / ".running"
        dead_pid = 987654321
        lock.write_text(str(dead_pid), encoding="utf-8")
        gate = threading.Barrier(7)
        accepted, rejected, errors = [], [], []
        original_probe = process_utils.pid_alive

        def delayed_probe(pid):
            if pid == dead_pid:
                # Give competing callers time to read the same old PID if the
                # cleanup path is accidentally moved outside the OS guard.
                import time
                time.sleep(0.05)
                return False
            return original_probe(pid)

        def acquire():
            try:
                gate.wait(timeout=3)
                process_utils.acquire_lock(lock)
                accepted.append(True)
            except RuntimeError:
                rejected.append(True)
            except Exception as exc:
                errors.append(exc)

        with patch.object(process_utils, "pid_alive", side_effect=delayed_probe):
            workers = [threading.Thread(target=acquire) for _ in range(6)]
            for worker in workers:
                worker.start()
            gate.wait(timeout=3)
            for worker in workers:
                worker.join(timeout=3)
            self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual(len(accepted), 1)
        self.assertEqual(len(rejected), 5)
        self.assertEqual(process_utils.lock_pids(lock), (os.getpid(), 0))
        process_utils.release_lock(lock)

    def test_live_worker_prevents_cleanup_when_owner_is_dead(self):
        lock = self.output / ".running"
        payload = {"owner": 987654321, "worker": os.getpid()}
        lock.write_text(json.dumps(payload), encoding="utf-8")
        process_utils.clean_dead_lock(lock)
        self.assertTrue(lock.exists())
        self.assertEqual(process_utils.lock_pids(lock), (987654321, os.getpid()))
        with self.assertRaises(RuntimeError):
            process_utils.acquire_lock(lock)
        self.assertEqual(json.loads(lock.read_text(encoding="utf-8")), payload)

    def test_lock_pid_reader_accepts_legacy_pid_and_owner_worker_record(self):
        lock = self.output / ".running"
        for payload, expected in ((str(os.getpid()), (os.getpid(), 0)),
                                  (json.dumps({"owner": 123, "worker": 456}), (123, 456))):
            with self.subTest(payload=payload):
                lock.write_text(payload + "\n", encoding="utf-8")
                self.assertEqual(process_utils.lock_pids(lock), expected)


class PipelineRuntimeRegressions(BackendTree):
    def test_saved_pipeline_controls_real_request_body_timeout_and_quality_settings(self):
        pipeline = site_config.default_pipeline()
        pipeline.update(targetWordsMin=320, targetWordsMax=680, rewriteThreshold=80,
                        qualityFloor=45, temperature=0.65, requestTimeoutSec=90,
                        maxTokens=900, lengthGate=False, enforceLengthGate=True)
        pipeline_path = self.base / "pipeline.json"
        pipeline_path.write_text(json.dumps(pipeline), encoding="utf-8")
        with ExitStack() as stack:
            stack.enter_context(patch.object(site_config, "PIPELINE_PATH", pipeline_path))
            for name in ("LEN_MIN", "LEN_MAX", "QUALITY_THRESHOLD", "QUALITY_FLOOR",
                         "LEN_GATE", "ENFORCE_LENGTH_GATE"):
                stack.enter_context(patch.object(config, name, getattr(config, name)))
            for name in ("TEMPERATURE", "REQUEST_TIMEOUT", "MAX_TOKENS"):
                stack.enter_context(patch.object(run_novel, name, getattr(run_novel, name)))
            loaded = run_novel.apply_pipeline_settings()
            self.assertEqual(loaded["maxTokens"], 900)
            self.assertEqual((config.LEN_MIN, config.LEN_MAX), (320, 680))
            self.assertEqual((config.QUALITY_THRESHOLD, config.QUALITY_FLOOR), (80, 45))
            self.assertFalse(config.LEN_GATE)
            self.assertTrue(config.ENFORCE_LENGTH_GATE)
            self.assertEqual(run_novel.output_tokens(8000), 900)
            with patch.object(run_novel.urllib.request, "urlopen") as opener:
                opener.return_value.__enter__.return_value.read.return_value = json.dumps({
                    "choices": [{"message": {"content": "测试结果。"}}],
                    "usage": {"prompt_tokens": 25},
                }).encode("utf-8")
                result = run_novel.call("http://model.invalid/v1/chat/completions", "local",
                                        [{"role": "user", "content": "测试"}], retries=1)
            request = opener.call_args.args[0]
            body = json.loads(request.data)
            self.assertEqual(body["temperature"], 0.65)
            self.assertEqual(body["max_tokens"], 900)
            self.assertEqual(opener.call_args.kwargs["timeout"], 90)
            self.assertEqual(result[0], "测试结果。")

    def test_missing_adaptive_plan_rejects_recalculation_of_existing_marked_book(self):
        source = self.source()
        md = self.output / "甲" / "甲_解说.md"
        md.parent.mkdir()
        md.write_text("<!-- chunk_chars: 8000 -->\n<!-- chunk_plan: adaptive-v1 -->\n"
                      "<!-- chunk 0 -->\n" + "已完成正文。" * 30, encoding="utf-8")
        with patch.object(config, "PLAN_FALLBACK_DIR", self.base / "plans"):
            with self.assertRaises(ValueError):
                bookinfo.adaptive_plan(bookinfo._read_lines_raw(source), book_path=source,
                                       md_path=md, persist=True)
        self.assertFalse(Path(str(md) + ".plan.json").exists())
        self.assertFalse((self.base / "plans").exists())


class CatalogStageRegressions(BackendTree):
    def test_last_tag_record_for_exact_input_filename_wins(self):
        records = [
            {"file_name": "甲.txt", "tags": {"primary_genre": "旧类型"}},
            {"file_name": "乙.txt", "book_title": "甲", "tags": {"primary_genre": "别本书"}},
            {"file_name": "甲.txt", "tags": {"primary_genre": "新类型"}},
        ]
        self.assertEqual(library_catalog.find_tag_record("甲", records)["tags"]["primary_genre"], "新类型")
        self.assertIsNone(library_catalog.find_tag_record("没有", records))

    def test_graph_and_tag_tasks_do_not_mark_recap_as_running_or_queued(self):
        self.source()
        (self.output / ".running").write_text(str(os.getpid()), encoding="utf-8")
        for action in ("graph", "tag", "dossier"):
            for task_state in ("running", "queued"):
                with self.subTest(action=action, state=task_state):
                    task = {"id": "task", "book": "甲", "action": action,
                            "state": task_state}
                    job = {"current": task if task_state == "running" else None,
                           "queue": [task] if task_state == "queued" else []}
                    catalog = library_catalog.build_catalog(
                        root=self.input, out_dir=self.output,
                        tags_dir=self.base / "tags", frontend_dir=self.base / "front",
                        covers_dir=self.base / "covers", taxonomy_path=self.base / "taxonomy.json",
                        meta_path=self.base / "meta.json", job_state=job,
                    )
                    recap = next(stage for stage in catalog["books"][0]["stages"]
                                 if stage["id"] == "recap")
                    self.assertNotIn(recap["state"], ("running", "queued"))


class WorldAndMessagesRegressions(HttpFixture):
    def test_world_api_combines_real_catalog_graph_and_dossier_data(self):
        self.source()
        book_dir = self.output / "甲"
        book_dir.mkdir()
        graph = {
            "book_title": "甲的世界", "protagonist_name": "甲主角",
            "stage_names": ["初识", "重逢"],
            "protagonist_journey": [{"stage_idx": 0, "plot_summary": "初次相遇。"}],
            "nodes": [
                {"id": "a", "short_name": "甲主角", "role": "主角", "weight": 10,
                 "stage_bio": ["关系数据里的小传。"]},
                {"id": "b", "short_name": "乙友人", "role": "配角", "weight": 6,
                 "stage_bio": ["{", "来自关系数据的小传。"]},
                {"id": "c", "short_name": "丙同事", "role": "配角", "weight": 3,
                 "stage_bio": []},
                {"id": "小贝", "role": "职场宠物", "aliases": ["宠物狗"],
                 "stage_bio": ["主角收养的狗。"]},
            ], "links": [],
        }
        (book_dir / "人物关系-多幕.json").write_text(json.dumps(graph), encoding="utf-8")
        (book_dir / "人物全景图-多幕.html").write_text("<html>graph</html>", encoding="utf-8")
        (book_dir / "人物档案.json").write_text(json.dumps({
            "characters": [{"id": "a", "surface": "来自人物档案的刻画。"}],
        }), encoding="utf-8")
        with ExitStack() as stack:
            for name, path in (("TAGS_DIR", self.base / "tags"),
                               ("FRONTEND_DIR", self.base / "front"),
                               ("COVERS_DIR", self.base / "covers"),
                               ("BOOKS_META", self.base / "books_meta.json"),
                               ("TAXONOMY_JSON", self.base / "taxonomy.json")):
                stack.enter_context(patch.object(config, name, path))
            code, payload = self.request("GET", "/api/world?book=" + quote("甲"))
        self.assertEqual(code, 200, payload)
        self.assertFalse(payload["fictional"])
        self.assertEqual(payload["id"], "甲")
        self.assertEqual(payload["protagonist"], "甲主角")
        self.assertEqual(payload["cast"][0]["bio"], "来自人物档案的刻画。")
        self.assertEqual(payload["cast"][1]["bio"], "来自关系数据的小传。")
        # 人物列表用全名：short_name 是画布短标签，可能是别名
        self.assertEqual([person["name"] for person in payload["cast"]], ["a", "b", "c"])
        self.assertNotIn("小贝", {person["id"] for person in payload["cast"]})
        self.assertEqual(payload["stages"][0]["summary"], "初次相遇。")
        self.assertTrue(payload["hasGraph"])
        self.assertEqual(payload["graphUrl"], "/graphs/" + quote("甲"))

    def test_world_api_rejects_unsafe_book_id(self):
        code, payload = self.request("GET", "/api/world?book=..%2Foutside")
        self.assertEqual(code, 400, payload)
        self.assertEqual(payload["slug"], "book_id_invalid")

    def test_process_sanitizes_failure_messages_but_log_api_preserves_diagnostics(self):
        raw = "调用失败：[WinError 10061] connection refused, HTTP Error 503"
        self.runner.state["recent"] = [{"id": "failed", "book": "甲", "state": "failed", "reason": raw}]
        tasks.LOG_FILE.write_text(raw + "\n", encoding="utf-8")
        book_dir = self.output / "甲"
        book_dir.mkdir()
        (book_dir / "耗时质量.jsonl").write_text(json.dumps({
            "chunk": 0, "status": "failed", "reason": raw,
        }), encoding="utf-8")
        with patch.object(server.model_service, "status", return_value={"phase": "stopped"}), \
                patch.object(server, "CATALOG_BUILDER", return_value={
                    "books": [{"id": "甲", "title": "甲", "stages": [], "chunks": {}}],
                }):
            code, process = self.request("GET", "/api/process")
        self.assertEqual(code, 200)
        self.assertTrue(process["recent"][0]["reason"])
        self.assertTrue(process["failedChunks"][0]["reason"])
        public_text = json.dumps(process, ensure_ascii=False)
        self.assertNotIn("WinError", public_text)
        self.assertNotIn("HTTP Error", public_text)
        code, logs = self.request("GET", "/api/log?lines=20")
        self.assertEqual(code, 200)
        self.assertIn(raw, logs["lines"])


class ServerIsolationRegressions(unittest.TestCase):
    def test_zero_port_is_dynamic_and_runners_do_not_leak_between_servers(self):
        class ReadOnlyRunner:
            def __init__(self, identity):
                self.identity = identity

            def status(self):
                return {"current": None, "queue": [], "recent": [], "tick": self.identity}

        with patch.object(server, "CATALOG_BUILDER", return_value={"books": []}), \
                patch.object(server.model_service, "is_up", return_value=False), \
                patch.object(server.model_service, "status", return_value={"phase": "stopped"}):
            servers = []
            threads = []
            try:
                one = server.make_server(0, ReadOnlyRunner(11))
                servers.append(one)
                two = server.make_server(0, ReadOnlyRunner(22))
                servers.append(two)
                self.assertNotEqual(one.server_port, two.server_port)
                self.assertGreater(one.server_port, 0)
                for httpd in servers:
                    thread = threading.Thread(target=httpd.serve_forever,
                                              kwargs={"poll_interval": 0.01}, daemon=True)
                    thread.start()
                    threads.append(thread)
                for httpd, expected in ((one, 11), (two, 22), (one, 11)):
                    connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=3)
                    connection.request("GET", "/api/process")
                    response = connection.getresponse()
                    payload = json.loads(response.read())
                    connection.close()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(payload["tick"], expected)
            finally:
                for index, httpd in enumerate(servers):
                    if index < len(threads):
                        httpd.shutdown()
                    httpd.server_close()
                for thread in threads:
                    thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
