import json
import pathlib
import tempfile
import unittest

from chuanshu.llm import service
from chuanshu.llm.driver import LocalLLMDriver, estimate_text_tokens, fit_messages_to_budget
from chuanshu.llm.routing import (
    DEFAULT_BUSINESS_MODELS,
    load_business_models,
    normalize_purpose,
    resolve_business_route,
)
from chuanshu.server.serializers import LibrarySerializerMixin
from chuanshu.storage.db import Db


class ModelRoutingTests(unittest.TestCase):
    def test_full_business_matrix_assigns_models_and_context(self):
        required = {
            "chat_intent_and_directive_catcher",
            "librarian_step_1",
            "librarian_step_2",
            "librarian_step_3",
            "agent_rem_dreaming",
            "intake_classify_batch",
            "work_tagging",
            "recap_tap1",
            "atoms_tap2",
            "author_character_profile",
            "writer_continuation",
            "companion_recap",
            "companion_chat",
            "digital_human_turn",
            "assistant_tool_synthesis",
            "assistant_self_intro",
            "assistant_grounded_qa",
            "assistant_l1",
            "directive_confirm_reply",
        }
        self.assertTrue(required.issubset(set(DEFAULT_BUSINESS_MODELS)))
        structural = [
            "librarian_step_1",
            "librarian_step_2",
            "librarian_step_3",
            "agent_rem_dreaming",
            "intake_classify_batch",
            "work_tagging",
        ]
        resident = [
            "chat_intent_and_directive_catcher",
            "assistant_tool_synthesis",
            "assistant_self_intro",
            "assistant_grounded_qa",
            "assistant_l1",
            "directive_confirm_reply",
            "curator_recommend",
        ]
        prose = [
            "recap_tap1",
            "author_character_profile",
            "writer_continuation",
            "companion_recap",
            "companion_chat",
            "digital_human_turn",
        ]
        for key in structural:
            entry = DEFAULT_BUSINESS_MODELS[key]
            self.assertEqual(entry["model"], "qwen4_35b", key)
            self.assertGreaterEqual(entry["context"], 2048)
            self.assertLessEqual(entry["context"], 8192, key)
            self.assertGreater(entry["max_tokens"], 0)
        for key in resident:
            entry = DEFAULT_BUSINESS_MODELS[key]
            self.assertEqual(entry["model"], "resident", key)
            self.assertGreaterEqual(entry["context"], 2048)
            self.assertLessEqual(entry["context"], 8192, key)
            self.assertGreater(entry["max_tokens"], 0)
        for key in prose:
            entry = DEFAULT_BUSINESS_MODELS[key]
            self.assertEqual(entry["model"], "gemma12b", key)
            self.assertGreaterEqual(entry["context"], 2048)
            self.assertLessEqual(entry["context"], 32768, key)
            self.assertGreater(entry["max_tokens"], 0)
        self.assertEqual(DEFAULT_BUSINESS_MODELS["recap_tap1"]["context"], 32768)
        self.assertEqual(DEFAULT_BUSINESS_MODELS["atoms_tap2"]["context"], 32768)
        self.assertEqual(DEFAULT_BUSINESS_MODELS["atoms_tap2"]["model"], "qwen4_35b")

    def test_config_override_and_context_clamped_by_profile(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "配置").mkdir()
            (root / "配置" / "models.json").write_text(json.dumps({
                "active_local": "gemma12b",
                "local": [
                    {"name": "gemma12b", "model": "g.gguf", "context": 32768, "enabled": True},
                    {"name": "qwen4_35b", "model": "q.gguf", "context": 16384, "enabled": True},
                ],
                "business_models": {
                    "work_tagging": {"model": "gemma12b", "context": 2048, "max_tokens": 128},
                    "librarian_step_1": {"model": "qwen4_35b", "context": 999999},
                    "chat_intent_and_directive_catcher": {"context": 999999},
                },
            }, ensure_ascii=False), encoding="utf-8")
            merged = load_business_models(root)
            self.assertEqual(merged["work_tagging"]["model"], "gemma12b")
            self.assertEqual(merged["librarian_step_1"]["model"], "qwen4_35b")
            route = resolve_business_route(root, "work_tagging_reask", fallback_model="gemma12b")
            self.assertEqual(route["normalized_purpose"], "work_tagging")
            self.assertEqual(route["model"], "gemma12b")
            self.assertEqual(route["context"], 2048)
            self.assertEqual(route["max_tokens"], 128)
            clamped = resolve_business_route(root, "librarian_step_1", fallback_model="gemma12b")
            self.assertEqual(clamped["context"], 16384)  # 被 qwen4 档案上下文上限钳制
            db = Db(root / "chuanshu.db")
            try:
                driver = LocalLLMDriver(db, active_model="gemma12b", root_dir=root)
                r2 = driver.resolve_route("librarian_step_1")
                self.assertEqual(r2["model"], "qwen4_35b")
                self.assertEqual(r2["context"], 16384)
                # 驻留模型：解析为当前驻留的 gemma12b，且上下文按 Gemma 档案上限钳制
                r3 = driver.resolve_route("chat_intent_and_directive_catcher")
                self.assertEqual(r3["model"], "gemma12b")
                self.assertEqual(r3.get("route_mode"), "resident")
                self.assertEqual(r3["context"], 32768)
            finally:
                db.close()
        self.assertEqual(normalize_purpose("librarian_step_2_reask"), "librarian_step_2")

    def test_fit_messages_respects_context_budget_and_keeps_tail(self):
        messages = [
            {"role": "system", "content": "系统规则" * 40},
            {"role": "user", "content": "历史对话" * 200},
            {"role": "user", "content": "前面的资料" * 1200 + "\n【最后指令】请只输出结论。"},
        ]
        fitted = fit_messages_to_budget(messages, 1200)
        total = sum(estimate_text_tokens(m["content"]) for m in fitted)
        self.assertLessEqual(total, 1200)
        self.assertEqual(fitted[0]["role"], "system")
        self.assertIn("【最后指令】请只输出结论。", fitted[-1]["content"])
        short = [{"role": "user", "content": "你好"}]
        self.assertEqual(fit_messages_to_budget(short, 1024), short)

    def test_profile_backend_is_used_for_executable_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cfg_dir = root / "配置"
            cfg_dir.mkdir()
            backend = root / "llama-b13032" / "bin"
            backend.mkdir(parents=True)
            exe = backend / "llama-server.exe"
            exe.write_bytes(b"MZ")
            model_file = root / "qwen.gguf"
            model_file.write_bytes(b"GGUF")
            (cfg_dir / "models.json").write_text(json.dumps({
                "active_local": "qwen4_35b",
                "local": [{
                    "name": "qwen4_35b",
                    "model": str(model_file),
                    "backend": str(backend),
                    "context": 32768,
                    "enabled": True,
                }],
            }), encoding="utf-8")
            resolved = service._resolve_executable(root, "qwen4_35b")
            self.assertEqual(str(resolved), str(exe))
            unknown = service.ensure_model_loaded(root, "no_such_model", port=18799)
            self.assertFalse(unknown["ok"])
            self.assertEqual(unknown["reason"], "unknown_model")

    def test_default_release_models_cfg_contains_qwen4_and_business_matrix(self):
        cfg = LibrarySerializerMixin._default_models_cfg()
        names = {x["name"] for x in cfg["local"]}
        self.assertIn("qwen4_35b", names)
        qwen = next(x for x in cfg["local"] if x["name"] == "qwen4_35b")
        self.assertEqual(qwen["context"], 32768)
        self.assertTrue(qwen["backend"].endswith("llama-b13032\\bin"))
        self.assertEqual(len(cfg["business_models"]), len(DEFAULT_BUSINESS_MODELS))
        self.assertEqual(cfg["active_local"], "qwen4_35b")
        self.assertEqual(cfg["main_local"], "qwen4_35b")

    def test_switch_model_releases_stale_owned_process_before_starting_target(self):
        """回归：taskkill 旧模型后必须清空 _owned_process，否则 start_if_needed 会把刚死的旧进程当成
        仍在启动，轮询随即误判 target_process_exited 并回滚，导致切 Gemma 失败、小传退成兜底草稿。"""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            cfg_dir = root / "配置"
            cfg_dir.mkdir()
            (root / "g.gguf").write_bytes(b"GGUF")
            (root / "q.gguf").write_bytes(b"GGUF")
            (cfg_dir / "models.json").write_text(json.dumps({
                "active_local": "gemma12b",
                "local": [
                    {"name": "gemma12b", "model": str(root / "g.gguf"), "enabled": True},
                    {"name": "qwen4_35b", "model": str(root / "q.gguf"), "enabled": True},
                ],
            }, ensure_ascii=False), encoding="utf-8")

            class _DeadProc:
                pid = 12345

                def poll(self):
                    return 1

                def wait(self, timeout=None):
                    return 1

            class _NewProc:
                pid = 23456

                def poll(self):
                    return None

            seen: dict[str, object] = {}
            old_proc = service._owned_process
            orig = (service.validate_model_profile, service._stop_port_listener, service.start_if_needed, service._probe, service.actual_model_name)
            try:
                service._owned_process = _DeadProc()
                service.validate_model_profile = lambda rd, name: {"ok": True, "model": name}
                service._stop_port_listener = lambda port, owned_pid=None: {"ok": True, "stopped": True, "pid": owned_pid}

                def fake_start(rd, port=18767):
                    seen["owned_at_start"] = service._owned_process
                    service._owned_process = _NewProc()
                    return {"ok": True, "phase": "starting", "pid": 23456}

                service.start_if_needed = fake_start
                service._probe = lambda url: True
                service.actual_model_name = lambda rd, url=None: "qwen4_35b"
                result = service.switch_model(root, "qwen4_35b", previous_model="gemma12b")
                self.assertTrue(result.get("ok"), result)
                self.assertEqual(result.get("model"), "qwen4_35b")
                self.assertIsNone(seen["owned_at_start"], "切换前应清掉已退出的旧 _owned_process，避免回滚")
            finally:
                service._owned_process = old_proc
                (
                    service.validate_model_profile,
                    service._stop_port_listener,
                    service.start_if_needed,
                    service._probe,
                    service.actual_model_name,
                ) = orig


if __name__ == "__main__":
    unittest.main()
