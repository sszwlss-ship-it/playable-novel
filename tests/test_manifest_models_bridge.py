import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "src")

import book_manifest
import model_catalog


class ManifestAndModelsTests(unittest.TestCase):
    def test_manifest_overlay_uses_persisted_state_when_source_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "input"
            out = Path(tmp) / "output"
            root.mkdir()
            (root / "书.txt").write_text("原文", encoding="utf-8")
            book_dir = out / "书"
            book_dir.mkdir(parents=True)
            manifest = book_manifest.build("书", root=root, out_dir=out)
            manifest["stages"] = {"recap": {"state": "completed", "detail": "已完成"}}
            (book_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            rows = [{"id": "recap", "state": "pending", "detail": "未开始"}]
            with patch.object(book_manifest.config, "ROOT", root):
                result = book_manifest.overlay_stages("书", rows, root=root, out_dir=out)
            self.assertEqual(result[0]["state"], "completed")
            self.assertEqual(result[0]["detail"], "已完成")

    def test_model_catalog_reports_missing_model(self):
        item = model_catalog.profile_status("demo", {"label": "演示", "model": "missing.gguf"})
        self.assertFalse(item["ready"])
        self.assertEqual(item["modelFile"], "missing.gguf")


if __name__ == "__main__":
    unittest.main()
