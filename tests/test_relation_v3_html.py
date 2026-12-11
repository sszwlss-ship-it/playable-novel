# -*- coding: utf-8 -*-
"""v3 关系页：把人物档案注入抽屉。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import config
import relation_v3_html


class DossierInjectionTests(unittest.TestCase):
    def test_dossiers_only_keeps_known_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            book = Path(folder) / "书"
            book.mkdir()
            (book / "人物档案.json").write_text(json.dumps({"characters": [
                {"id": "甲", "drive": "动机", "core": "内核", "status": "ok"},
                {"id": "乙", "surface": "白衣", "noise": "x"},
            ]}, ensure_ascii=False), encoding="utf-8")
            with patch.object(config, "PROJECTS_DIR", Path(folder)):
                rows = relation_v3_html._dossiers("书")
        self.assertEqual(rows["甲"], {"drive": "动机", "core": "内核"})
        self.assertEqual(rows["乙"], {"surface": "白衣"})

    def test_render_merges_dossier_into_nodes(self):
        captured = {}

        class Stub:
            @staticmethod
            def build_page(graph, notice="", book_id=""):
                captured["graph"] = graph
                return "<html></html>"

        with tempfile.TemporaryDirectory() as folder:
            book = Path(folder) / "书"
            book.mkdir()
            (book / "人物档案.json").write_text(json.dumps({"characters": [
                {"id": "甲", "drive": "动机"}]}, ensure_ascii=False), encoding="utf-8")
            with patch.object(config, "PROJECTS_DIR", Path(folder)), \
                    patch.object(relation_v3_html, "available", return_value=True), \
                    patch.object(relation_v3_html, "_load", return_value=Stub):
                page = relation_v3_html.render_relation_v3(
                    {"nodes": [{"id": "甲"}, {"id": "乙"}]}, book_id="书")
        self.assertEqual(page, "<html></html>")
        nodes = {node["id"]: node for node in captured["graph"]["nodes"]}
        self.assertEqual(nodes["甲"]["dossier"], {"drive": "动机"})
        self.assertEqual(nodes["乙"]["dossier"], {})


if __name__ == "__main__":
    unittest.main()
