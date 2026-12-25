import tempfile
import unittest
from pathlib import Path

from chuanshu.assistant.engine import AssistantEngine
from chuanshu.llm.gateway import salvage_json
from chuanshu.llm import service
from chuanshu.storage.db import Db


class NonDigitalRepairTests(unittest.TestCase):
    def test_unknown_work_is_not_bound_to_first_book(self):
        with tempfile.TemporaryDirectory() as td:
            db = Db(Path(td) / "chuanshu.db")
            try:
                with db.write() as conn:
                    conn.execute(
                        "INSERT INTO series(series_id, name, channel) VALUES ('s1', '测试书系', 'literary')"
                    )
                    conn.execute(
                        "INSERT INTO works(work_id, series_id, title, is_hidden) VALUES ('w1', 's1', '第一本', 0)"
                    )
                engine = AssistantEngine.__new__(AssistantEngine)
                engine.db = db
                target, unmatched = engine._resolve_target_work_safe("把不存在的书移入回收站", None, {})
                self.assertIsNone(target)
                self.assertIsNone(unmatched)
            finally:
                db.close()

    def test_salvage_json_ignores_trailing_bracket_note(self):
        self.assertEqual(salvage_json('{"intent":"list_works"} 注：已核对[书架]'), {"intent": "list_works"})
        self.assertEqual(salvage_json('[{"name":"甲"}] 注：[已完成]'), [{"name": "甲"}])

    def test_model_validation_uses_submitted_profiles(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            model_file = root / "model.gguf"
            model_file.write_bytes(b"test")
            result = service.validate_model_profile(
                root,
                "new-local",
                config_override={"local": [{"name": "new-local", "enabled": True, "model": str(model_file)}]},
            )
            self.assertTrue(result["ok"])

    def test_l1_reply_contains_real_work_rows(self):
        engine = AssistantEngine.__new__(AssistantEngine)
        reply = engine._reply_from_l1_tool(
            "list_works",
            {"data": {"count": 1, "items": [{"title": "白鹿原", "author": "陈忠实", "logline": "家族与时代"}]}},
        )
        self.assertIn("《白鹿原》", reply)
        self.assertIn("陈忠实", reply)


if __name__ == "__main__":
    unittest.main()
