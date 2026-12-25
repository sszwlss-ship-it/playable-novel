"""助手流式输出与取消推理回归：SSE 增量文本、思考块过滤、取消中断与槽位释放."""

from __future__ import annotations

import pathlib
import queue
import tempfile
import threading
import unittest

from chuanshu.assistant.engine import AssistantEngine
from chuanshu.llm.driver import (
    LLMGenerationCancelled,
    LocalLLMDriver,
    begin_stream_capture,
    end_stream_capture,
    register_cancel_event,
    request_cancel_generation,
    unregister_cancel_event,
)
from chuanshu.storage.blobs import BlobStore
from chuanshu.storage.db import Db
from chuanshu.storage.extensions import ExtensionManager
from chuanshu.tasks.scheduler import EventHub, TaskScheduler


class _ComfyStub:
    def free_vram(self) -> bool:
        return True


class StreamingDriverTests(unittest.TestCase):
    def test_streamable_purpose_emits_incremental_tokens_and_filters_thinking(self):
        with tempfile.TemporaryDirectory() as td:
            db = Db(pathlib.Path(td) / "chuanshu.db")
            try:
                driver = LocalLLMDriver(
                    db,
                    mock_streamer=lambda _m, _t: ["<think>", "内部推理", "</think>", "你", "好", "！"],
                )
                tid = "turn_stream_0001"
                evt = register_cancel_event(tid)
                deltas: list[str] = []
                resets: list[int] = []
                begin_stream_capture(tid, deltas.append, evt, on_reset=lambda: resets.append(1))
                try:
                    text, meta = driver.generate_text(
                        messages=[{"role": "user", "content": "hi"}],
                        purpose="assistant_l1",
                        target="test",
                    )
                finally:
                    end_stream_capture()
                    unregister_cancel_event(tid)
                self.assertEqual(text, "你好！")
                self.assertEqual("".join(deltas), "你好！")
                self.assertEqual(deltas, ["你", "好", "！"])
                self.assertEqual(resets, [])
                self.assertTrue(meta.get("duration_ms", 0) >= 1)
                rows = db.read_conn().execute("SELECT ok, note FROM model_calls WHERE purpose='assistant_l1'").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(int(rows[0]["ok"]), 1)
            finally:
                db.close()

    def test_non_streamable_purpose_and_structured_calls_are_not_streamed(self):
        with tempfile.TemporaryDirectory() as td:
            db = Db(pathlib.Path(td) / "chuanshu.db")
            try:
                driver = LocalLLMDriver(db, mock_streamer=lambda _m, _t: ['{"items":[]}'])
                tid = "turn_stream_0002"
                evt = register_cancel_event(tid)
                deltas: list[str] = []
                begin_stream_capture(tid, deltas.append, evt)
                try:
                    driver.generate_text(
                        messages=[{"role": "user", "content": "hi"}],
                        purpose="recap_tap1",
                        target="test",
                    )
                    driver.generate_text(
                        messages=[{"role": "user", "content": "hi"}],
                        purpose="assistant_l1",
                        target="test",
                        json_schema={"type": "object"},
                    )
                finally:
                    end_stream_capture()
                    unregister_cancel_event(tid)
                self.assertEqual(deltas, [])
            finally:
                db.close()

    def test_cancel_mid_generation_raises_with_partial_and_releases_slot(self):
        with tempfile.TemporaryDirectory() as td:
            db = Db(pathlib.Path(td) / "chuanshu.db")
            try:
                tid = "turn_cancel_0001"
                streamed: list[str] = []

                def gen(_messages, _temp):
                    yield "第一段"
                    self.assertTrue(request_cancel_generation(tid))
                    yield "绝不应出现"

                driver = LocalLLMDriver(db, mock_streamer=gen)
                evt = register_cancel_event(tid)
                begin_stream_capture(tid, streamed.append, evt)
                try:
                    with self.assertRaises(LLMGenerationCancelled) as ctx:
                        driver.generate_text(
                            messages=[{"role": "user", "content": "hi"}],
                            purpose="assistant_l1",
                            target="test",
                        )
                finally:
                    end_stream_capture()
                    unregister_cancel_event(tid)
                self.assertEqual(ctx.exception.partial_text, "第一段")
                self.assertEqual("".join(streamed), "第一段")
                self.assertFalse(driver.gate.is_busy)
                rows = db.read_conn().execute(
                    "SELECT ok, note, tokens_out FROM model_calls WHERE purpose='assistant_l1'"
                ).fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(int(rows[0]["ok"]), 0)
                self.assertIn("user_canceled", str(rows[0]["note"]))
                self.assertFalse(request_cancel_generation(tid))
            finally:
                db.close()

    def test_cancel_before_start_skips_model_call(self):
        with tempfile.TemporaryDirectory() as td:
            db = Db(pathlib.Path(td) / "chuanshu.db")
            try:
                invoked = {"n": 0}

                def gen(_messages, _temp):
                    invoked["n"] += 1
                    yield "不应执行"

                driver = LocalLLMDriver(db, mock_streamer=gen)
                tid = "turn_cancel_0002"
                evt = register_cancel_event(tid)
                evt.set()
                begin_stream_capture(tid, lambda _d: None, evt)
                try:
                    with self.assertRaises(LLMGenerationCancelled):
                        driver.generate_text(
                            messages=[{"role": "user", "content": "hi"}],
                            purpose="assistant_l1",
                            target="test",
                        )
                finally:
                    end_stream_capture()
                    unregister_cancel_event(tid)
                self.assertEqual(invoked["n"], 0)
                self.assertFalse(driver.gate.is_busy)
            finally:
                db.close()


class AssistantStreamCancelIntegrationTests(unittest.TestCase):
    def test_chat_streams_deltas_and_cancel_returns_partial_then_next_turn_works(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "数据").mkdir()
            db = Db(root / "chuanshu.db")
            try:
                release_gate = threading.Event()
                call_no = {"n": 0}

                def streamer(_messages, _temp):
                    call_no["n"] += 1
                    if call_no["n"] == 1:
                        yield "甲"
                        release_gate.wait(timeout=3)
                        yield "乙"
                    else:
                        yield "正"
                        yield "常"

                blobs = BlobStore(db, root / "数据")
                exts = ExtensionManager(db)
                llm = LocalLLMDriver(db, active_model="gemma12b", mock_streamer=streamer, root_dir=root)
                hub = EventHub()
                scheduler = TaskScheduler(db, blobs, exts, llm, _ComfyStub(), root, hub)
                engine = AssistantEngine(db, exts, llm, scheduler, hub, blobs=blobs)
                engine._stage_chat_digest_memory = lambda *a, **k: None  # type: ignore[method-assign]

                def fake_agent_turn(session_id, turn_id, role, msg, work_id, entity_id, context):
                    text, _ = llm.generate_text(
                        messages=[
                            {"role": "system", "content": "测试"},
                            {"role": "user", "content": msg},
                        ],
                        purpose="assistant_l1",
                        target="test",
                        fallback_fn=lambda: "兜底",
                    )
                    return {"reply": text, "tool_calls": []}

                engine._run_library_agent_turn = fake_agent_turn  # type: ignore[method-assign]

                sub_q = hub.subscribe()
                turn1 = "turn_client_cancel_01"
                result_box: dict = {}

                def run_chat():
                    result_box["res"] = engine.chat(
                        role="steward",
                        message="介绍一下馆藏",
                        client_turn_id=turn1,
                    )

                t = threading.Thread(target=run_chat)
                t.start()
                saw_delta = False
                events: list[tuple[str, dict]] = []
                while True:
                    try:
                        ev_name, data = sub_q.get(timeout=2.0)
                    except queue.Empty:
                        break
                    events.append((ev_name, data))
                    if (
                        ev_name == "assistant.token"
                        and data.get("turn_id") == turn1
                        and data.get("delta") == "甲"
                    ):
                        saw_delta = True
                        self.assertTrue(engine.cancel_turn(turn1))
                        release_gate.set()
                        break
                self.assertTrue(saw_delta, "未收到流式增量 token 事件")
                t.join(timeout=5)
                self.assertFalse(t.is_alive())
                while True:
                    try:
                        ev_name, data = sub_q.get_nowait()
                        events.append((ev_name, data))
                    except queue.Empty:
                        break
                hub.unsubscribe(sub_q)

                res = result_box["res"]
                self.assertTrue(res.get("canceled"))
                self.assertEqual(res.get("reply"), "甲")
                self.assertFalse(llm.gate.is_busy)
                tokens = [d for n, d in events if n == "assistant.token" and d.get("turn_id") == turn1]
                delta_text = "".join(str(d.get("delta") or "") for d in tokens if d.get("delta"))
                self.assertEqual(delta_text, "甲")
                finals = [d for d in tokens if d.get("final")]
                self.assertTrue(finals)
                self.assertTrue(finals[-1].get("canceled"))
                self.assertEqual(finals[-1].get("text"), "甲")
                dones = [d for n, d in events if n == "assistant.done" and d.get("turn_id") == turn1]
                self.assertTrue(dones)
                self.assertTrue(dones[-1].get("canceled"))
                self.assertFalse(engine.cancel_turn(turn1))

                # 取消后推理槽已释放，下一轮对话可正常流式完成
                turn2 = "turn_client_normal_02"
                sub_q2 = hub.subscribe()
                try:
                    res2 = engine.chat(role="steward", message="再介绍一下", client_turn_id=turn2)
                finally:
                    hub.unsubscribe(sub_q2)
                self.assertFalse(bool(res2.get("canceled")))
                self.assertEqual(res2.get("reply"), "正常")
                self.assertEqual(res2.get("turn_id"), turn2)
                self.assertFalse(llm.gate.is_busy)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
