import json
import tempfile
import unittest
from pathlib import Path

from chuanshu.assistant.tool_registry import build_default_tool_registry
from chuanshu.llm import service


class ReleaseSmokeTests(unittest.TestCase):
    def test_tool_registry_contract(self):
        registry = build_default_tool_registry()
        catalog = registry.catalog()
        self.assertEqual(len(catalog), 45)
        self.assertEqual({tier: sum(item["tier"] == tier for item in catalog) for tier in ("L1", "L2", "L3")}, {"L1": 18, "L2": 12, "L3": 15})
        self.assertEqual(registry.validate_args("pause_or_resume_queue", {"action": "pause"})["action"], "pause")
        with self.assertRaises(ValueError):
            registry.validate_args("pause_or_resume_queue", {"action": "pause", "unsafe": True})

    def test_disabled_model_is_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "配置").mkdir()
            model_file = root / "model.gguf"
            model_file.write_bytes(b"test")
            (root / "配置" / "models.json").write_text(json.dumps({
                "active_local": "disabled",
                "local": [
                    {"name": "enabled", "model": str(model_file), "enabled": True},
                    {"name": "disabled", "model": str(model_file), "enabled": False},
                ],
            }), encoding="utf-8")
            result = service.validate_model_profile(root, "disabled")
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason"], "disabled_model")


if __name__ == "__main__":
    unittest.main()
