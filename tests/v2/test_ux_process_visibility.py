"""体验优化「等待黑箱 → 过程可见」后端契约测试：模型切换分步事件、后台长任务排队与完成通知."""

from __future__ import annotations

import json
import pathlib
import queue
import tempfile
import threading
import time
import types
import unittest

from chuanshu.assistant.engine import AssistantEngine
from chuanshu.llm import service
from chuanshu.llm.driver import LocalLLMDriver
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import EventHub, TaskScheduler


class _ComfyStub:
    def free_vram(self) -> bool:
        return True


class ModelSwitchProgressTests(unittest.TestCase):
    def _build_root(self, td: str) -> pathlib.Path:
        root = pathlib.Path(td)
        cfg_dir = root / "配置"
        cfg_dir.mkdir()
        (root / "g.gguf").write_bytes(b"GGUF")
        (root / "q.gguf").write_bytes(b"GGUF")
        (cfg_dir / "models.json").write_text(
            json.dumps(
                {
                    "active_local": "gemma12b",
                    "local": [
                        {"name": "gemma12b", "model": str(root / "g.gguf"), "enabled": True},
                        {"name": "qwen4_35b", "model": str(root / "q.gguf"), "enabled": True},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return root

    def test_switch_reports_ordered_stages_and_ready(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._build_root(td)

            class _NewProc:
                pid = 23456

                def poll(self):
                    return None

            old_proc = service._owned_process
            orig = (service.validate_model_profile, service._stop_port_listener, service.start_if_needed, service._probe, service.actual_model_name)
            stages: list[tuple[str, str]] = []
            try:
                service._owned_process = None
                service.validate_model_profile = lambda rd, name: {"ok": True, "model": name}
                service._stop_port_listener = lambda port, owned_pid=None: {"ok": True, "stopped": True}

                def fake_start(rd, port=18767):
                    service._owned_process = _NewProc()
                    return {"ok": True, "phase": "starting", "pid": 23456}

                service.start_if_needed = fake_start
                service._probe = lambda url: True
                service.actual_model_name = lambda rd, url=None: "qwen4_35b"
                result = service.switch_model(
                    root,
                    "qwen4_35b",
                    previous_model="gemma12b",
                    progress=lambda stage, msg: stages.append((stage, msg)),
                )
                self.assertTrue(result.get("ok"), result)
                names = [s for s, _ in stages]
                self.assertEqual(names, ["validating", "stopping", "starting", "loading", "ready"])
                self.assertTrue(all(msg for _, msg in stages))
            finally:
                service._owned_process = old_proc
                (
                    service.validate_model_profile,
                    service._stop_port_listener,
                    service.start_if_needed,
                    service._probe,
                    service.actual_model_name,
                ) = orig

    def test_switch_failure_reports_rolled_back_stage(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._build_root(td)
            old_proc = service._owned_process
            orig = (service.validate_model_profile, service._stop_port_listener, service.start_if_needed, service._probe, service.actual_model_name)
            stages: list[str] = []
            start_calls = {"n": 0}
            try:
                service._owned_process = None
                service.validate_model_profile = lambda rd, name: {"ok": True, "model": name}
                service._stop_port_listener = lambda port, owned_pid=None: {"ok": True, "stopped": True}

                def fake_start(rd, port=18767):
                    start_calls["n"] += 1
                    if start_calls["n"] == 1:
                        return {"ok": False, "phase": "failed", "reason": "spawn_failed"}
                    return {"ok": True, "phase": "starting"}

                service.start_if_needed = fake_start
                service._probe = lambda url: False
                service.actual_model_name = lambda rd, url=None: "gemma12b"
                result = service.switch_model(
                    root,
                    "qwen4_35b",
                    previous_model="gemma12b",
                    progress=lambda stage, msg: stages.append(stage),
                )
                self.assertFalse(result.get("ok"))
                self.assertEqual(result.get("rolled_back_to"), "gemma12b")
                self.assertIn("rolled_back", stages)
                self.assertEqual(start_calls["n"], 2, "失败后应自动重新拉起原模型")
            finally:
                service._owned_process = old_proc
                (
                    service.validate_model_profile,
                    service._stop_port_listener,
                    service.start_if_needed,
                    service._probe,
                    service.actual_model_name,
                ) = orig


class BackgroundJobTests(unittest.TestCase):
    def _build_engine(self, root: pathlib.Path, db: Db):
        blobs = BlobStore(db, root / "数据")
        exts = ExtensionManager(db)
        llm = LocalLLMDriver(db, active_model="gemma12b", mock_streamer=lambda _m, _t: ["ok"], root_dir=root)
        hub = EventHub()
        scheduler = TaskScheduler(db, blobs, exts, llm, _ComfyStub(), root, hub)
        engine = AssistantEngine(db, exts, llm, scheduler, hub, blobs=blobs)
        engine.is_model_online = lambda: True  # type: ignore[method-assign]
        return engine, hub

    def _wait_event(self, sub_q: queue.Queue, name: str, timeout: float = 4.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                ev_name, data = sub_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if ev_name == name:
                return data
        self.fail(f"未在 {timeout}s 内收到事件 {name}")

    def test_shift_background_queues_returns_immediately_and_notifies(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "数据").mkdir()
            db = Db(root / "chuanshu.db")
            try:
                engine, hub = self._build_engine(root, db)
                gate = threading.Event()

                def fake_shift(**kwargs):
                    gate.wait(timeout=3)
                    return {"completed": True, "health_score": 91, "report_id": "rep_bg_1"}

                engine.shift.run_autonomous_shift = fake_shift  # type: ignore[method-assign]
                sub_q = hub.subscribe()
                try:
                    t0 = time.monotonic()
                    resp = engine.dispatch_extension_routes("POST", "/api/v2/assistant/run-shift", {}, {"background": True})
                    self.assertLess(time.monotonic() - t0, 1.0, "后台排班接口应立即返回")
                    self.assertTrue(resp.get("queued"))
                    self.assertEqual(resp.get("job", {}).get("kind"), "shift")
                    self.assertEqual(resp.get("job", {}).get("status"), "running")
                    dup = engine.dispatch_extension_routes("POST", "/api/v2/assistant/run-shift", {}, {"background": True})
                    self.assertTrue(dup.get("already_running"))
                    gate.set()
                    done = self._wait_event(sub_q, "steward.job_completed")
                    self.assertTrue(done.get("ok"))
                    self.assertEqual(done.get("kind"), "shift")
                    self.assertIn("91", done.get("summary", ""))
                    jobs = engine.dispatch_extension_routes("GET", "/api/v2/assistant/jobs", {}, {})
                    self.assertEqual(jobs["jobs"][0]["status"], "done")
                finally:
                    hub.unsubscribe(sub_q)
            finally:
                db.close()

    def test_dream_background_reports_summary(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "数据").mkdir()
            db = Db(root / "chuanshu.db")
            try:
                engine, hub = self._build_engine(root, db)
                report = types.SimpleNamespace(
                    to_dict=lambda: {
                        "scanned_count": 5,
                        "pinned_golden_count": 2,
                        "discarded_noise_count": 3,
                    }
                )
                engine.dreaming.run_dream_cycle = lambda max_batch=24: report  # type: ignore[method-assign]
                sub_q = hub.subscribe()
                try:
                    resp = engine.dispatch_extension_routes("POST", "/api/v2/assistant/dream", {}, {"background": True, "max_batch": 8})
                    self.assertTrue(resp.get("queued"))
                    done = self._wait_event(sub_q, "steward.job_completed")
                    self.assertTrue(done.get("ok"))
                    self.assertEqual(done.get("kind"), "dream")
                    self.assertIn("扫描 5 条", done.get("summary", ""))
                    self.assertIn("置顶永久金句 2 条", done.get("summary", ""))
                finally:
                    hub.unsubscribe(sub_q)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
