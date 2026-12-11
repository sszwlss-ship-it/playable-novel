# -*- coding: utf-8 -*-
import json
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, "src")

import dossier_build as D
import evidence_funnel


class QuoteRepairTests(unittest.TestCase):
    def test_repairs_unescaped_quotes_inside_values(self):
        raw = '{"surface":"被评"没脑子"，很尴尬","quote":"他说"好"","items":["a","b"]}'
        data = json.loads(D.repair_quotes(raw))
        self.assertEqual(data["surface"], '被评"没脑子"，很尴尬')
        self.assertEqual(data["quote"], '他说"好"')
        self.assertEqual(data["items"], ["a", "b"])

    def test_keeps_chinese_quotes_and_valid_json(self):
        raw = '{"surface":"他说「好」，然后走了","ending":"活着"}'
        self.assertEqual(json.loads(D.repair_quotes(raw)), json.loads(raw))

    def test_parse_uses_repair_after_plain_parse_fails(self):
        raw = '{"surface":"被评"没脑子"，很尴尬"}'
        self.assertEqual(D._parse(raw), {"surface": '被评"没脑子"，很尴尬'})


class FunnelIntegrationTests(unittest.TestCase):
    def test_funnel_evidence_falls_back_to_alias(self):
        def fake(book, name):
            return {"character": name, "fields": {"quote": {
                "value": "我会守好测站的门。", "line": 41614,
                "quote": "「我会守好测站的门。」"}}} if name == "简师傅" else {}
        with patch.object(evidence_funnel, "load_extraction", side_effect=fake):
            text, used = D.funnel_evidence("书", {"id": "简青萝", "aliases": ["简师傅"]})
        self.assertEqual(used, "简师傅")
        self.assertIn("三级漏斗", text)
        self.assertIn("41614", text)

    def test_extract_includes_funnel_block(self):
        messages = []

        def fake_call(base, model, msgs, **kwargs):
            messages.extend(msgs)
            return '{"tierLabel":"守护仙子"}', 0.1, "stop"

        with patch.object(D.G, "call", side_effect=fake_call):
            D.extract({"id": "简青萝", "aliases": []}, "解说摘录", True, "base", "model",
                      funnel="【三级漏斗·原文取证】origin（第1行）：「原文」")
        self.assertIn("三级漏斗·原文取证", messages[-1]["content"])
        self.assertIn("解说摘录", messages[-1]["content"])


if __name__ == "__main__":
    unittest.main()
