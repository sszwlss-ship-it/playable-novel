import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "src")

import graph_core as G

# 分批测试只需要一个「对象数组里的元素长什么样」，不必依赖任何一版图谱的完整契约。
NODE_ITEMS = {"type": "object", "properties": {"id": {"type": "string"}},
              "required": ["id"], "additionalProperties": False}
LINK_ITEMS = {"type": "object",
              "properties": {"source": {"type": "string"},
                             "target": {"type": "string"}},
              "required": ["source", "target"], "additionalProperties": False}


class RecapChecks(unittest.TestCase):
    def test_load_strips_comments(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.md"
            p.write_text("# 标题\n<!-- chunk 0 -->\n正文一\n\n\n\n正文二\n",
                         encoding="utf-8")
            got = G.load_recap(p)
            self.assertNotIn("<!--", got)
            self.assertIn("正文一", got)
            self.assertNotIn("\n\n\n", got)

    def test_body_drops_headings(self):
        text = "# 逐片剧情记录\n\n## 第 1 片（第 1-165 行）\n\n舟景行出航。\n"
        body = G.recap_body(text)
        self.assertNotIn("#", body)
        self.assertIn("舟景行出航", body)

    def test_chunk_respects_paragraphs(self):
        text = "\n\n".join(["段落" * 50 for _ in range(10)])
        blocks = G.chunk_recap(text, size=400)
        self.assertGreater(len(blocks), 1)
        for b in blocks:
            self.assertTrue(b.startswith("段落"))   # 不硬切：开头应是完整词

    def test_chunk_single_when_small(self):
        self.assertEqual(len(G.chunk_recap("短文本", size=1000)), 1)

    def test_chunk_empty(self):
        self.assertEqual(G.chunk_recap("   ", size=100), [])


class RecapDirectoryChecks(unittest.TestCase):
    """分集解说稿：目录输入，按自然数序拼接（开发手册 §1 的硬要求）。"""

    def _mk(self, root, files):
        for name, body in files:
            (root / name).write_text(f"<!-- chunk 0 -->\n{body}\n", encoding="utf-8")

    def test_natural_order_not_lexical(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self._mk(root, [("10.md", "第十集"), ("2.md", "第二集"), ("1.md", "第一集")])
            got = G.load_recap(root)
            self.assertLess(got.index("第一集"), got.index("第二集"))
            self.assertLess(got.index("第二集"), got.index("第十集"))

    def test_directory_strips_comments(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self._mk(root, [("1.md", "正文一")])
            got = G.load_recap(root)
            self.assertNotIn("<!--", got)
            self.assertIn("正文一", got)

    def test_directory_ignores_other_suffixes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self._mk(root, [("1.md", "正文一")])
            (root / "备注.json").write_text('{"x":1}', encoding="utf-8")
            (root / "草稿.bak").write_text("不要读我", encoding="utf-8")
            self.assertEqual([f.name for f in G.recap_files(root)], ["1.md"])

    def test_empty_directory_raises(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(FileNotFoundError):
                G.recap_files(Path(d))

    def test_single_file_still_works(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "全本.md"
            p.write_text("正文", encoding="utf-8")
            self.assertEqual([f.name for f in G.recap_files(p)], ["全本.md"])


class JsonReplyChecks(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(G.parse_json_reply('{"a":1}'), {"a": 1})

    def test_fenced_json(self):
        self.assertEqual(G.parse_json_reply('```json\n{"a":2}\n```'), {"a": 2})

    def test_json_with_preamble(self):
        self.assertEqual(G.parse_json_reply('好的：\n{"a":3}\n以上'), {"a": 3})

    def test_no_json_raises(self):
        with self.assertRaises(ValueError):
            G.parse_json_reply("没有 json")


class SalvageChecks(unittest.TestCase):
    """撞 max_tokens 被截断时，别把半截 JSON 丢给解析器换一屏 traceback。"""

    def test_truncated_nodes_keep_complete_ones(self):
        text = '{"nodes":[{"id":"甲","faction":"x"},{"id":"乙","faction":"y"},{"id":"丙'
        g = G.salvage_json(text)
        self.assertEqual([n["id"] for n in g["nodes"]], ["甲", "乙"])

    def test_truncated_links_keep_nodes_and_done_links(self):
        text = ('{"nodes":[{"id":"甲"},{"id":"乙"}],"links":'
                '[{"source":"甲","target":"乙"},{"source":"甲","tar')
        g = G.salvage_json(text)
        self.assertEqual(len(g["nodes"]), 2)
        self.assertEqual(len(g["links"]), 1)

    def test_complete_json_returned_as_is(self):
        text = '{"nodes":[{"id":"甲"}],"links":[],"extra":"保留"}'
        self.assertEqual(G.salvage_json(text)["extra"], "保留")

    def test_fenced_prefix_still_works(self):
        text = '```json\n{"nodes":[{"id":"甲"},{"id":"乙'
        self.assertEqual([n["id"] for n in G.salvage_json(text)["nodes"]], ["甲"])

    def test_unterminated_string_does_not_eat_entry(self):
        text = '{"nodes":[{"id":"甲"},{"id":"乙"},{"id":"半句'
        self.assertEqual([n["id"] for n in G.salvage_json(text)["nodes"]], ["甲", "乙"])

    def test_nothing_to_salvage_raises(self):
        with self.assertRaises(ValueError):
            G.salvage_json('{"nodes":[{"id":"半')
        with self.assertRaises(ValueError):
            G.salvage_json("没有 json")


class NameChecks(unittest.TestCase):
    def test_rejects_blank_and_first_person(self):
        for bad in ("", "  ", "我", "我们", "那女人", "众人"):
            self.assertFalse(G.is_plausible_name(bad), bad)

    def test_rejects_overlong(self):
        self.assertFalse(G.is_plausible_name("这是一个非常非常长的描述性称呼不止十二字"))

    def test_accepts_long_transliteration(self):
        # 旧 relations.is_valid_name 卡 6 字，会把这种长译名挡掉
        self.assertTrue(G.is_plausible_name("亚历山大·冯·莱茵哈特"))


class ShardChecks(unittest.TestCase):
    """500 人不是砍到 20 人，是拆成几十次小调用再拼。"""

    def setUp(self):
        self.old = G.call
        self.systems = []

    def tearDown(self):
        G.call = self.old

    def _batch(self, content, marker):
        i = content.find(marker) + len(marker)
        j = content.find("\n", i)
        return content[i:j].split("、")

    def fake(self, names, fail=()):
        """按 system 里的标记分流：总名单 / 建档 / 关系。"""
        def _call(base, model, msgs, **kw):
            system = msgs[0]["content"]
            self.systems.append(system)
            if len(self.systems) in fail:
                if "建档" in system:
                    return ('{"nodes":[{"id":"半成品","faction":"x"},{"id":"残',
                            0.01, "length")
                if "总名单" in system:
                    return '{"names":["甲","乙"', 0.01, "length"
                return ('{"links":[{"source":"甲","target":"乙","relation":"同乡"},'
                        '[{"source":"丙', 0.01, "length")
            if "总名单" in system:
                data = {"names": names}
            elif "建档" in system:
                picked = self._batch(msgs[1]["content"], "本批只建这些人：")
                data = {"nodes": [{"id": n} for n in picked]}
            else:
                picked = self._batch(msgs[1]["content"], "本批只抽这些人作为 source：")
                data = {"links": [{"source": n, "target": names[0]} for n in picked]}
            return json.dumps(data, ensure_ascii=False), 0.01, "stop"
        G.call = _call

    def names(self, n):
        return [f"角色{i:03d}" for i in range(n)]

    def test_node_batches_split_by_size(self):
        names = self.names(25)
        self.fake(names)
        out, _ = G.batch_nodes(names, "正文", NODE_ITEMS, "hint",
                               size=12, verbose=False)
        self.assertEqual(len(self.systems), 3)   # 12 + 12 + 1
        self.assertEqual(len(out), 25)
        self.assertEqual(len({n["id"] for n in out}), 25)

    def test_link_batches_split_by_size(self):
        names = self.names(25)
        self.fake(names)
        out, _ = G.batch_links(names, "正文", LINK_ITEMS, "hint",
                               size=8, verbose=False)
        self.assertEqual(len(self.systems), 4)   # 8 + 8 + 8 + 1
        self.assertEqual(len(out), 25)

    def test_roster_dedupes_and_filters(self):
        self.fake([])
        G.call = lambda base, model, msgs, **kw: (
            json.dumps({"names": ["甲", "甲", "我", "乙", "  ", "众人"]},
                       ensure_ascii=False), 0.01, "stop")
        names, _ = G.roster_names("正文", verbose=False)
        self.assertEqual(names, ["甲", "乙"])

    def test_merge_dedupes_links_and_keeps_order(self):
        nodes = [{"id": "甲"}, {"id": "乙"}, {"id": "甲"}]
        links = [{"source": "甲", "target": "乙", "relation": "夫妻"},
                 {"source": "甲", "target": "乙", "relation": "夫妻"},
                 {"source": "乙", "target": "甲", "relation": "夫妻"}]
        g = G.merge_shards(nodes, links)
        self.assertEqual([n["id"] for n in g["nodes"]], ["甲", "乙"])
        self.assertEqual(len(g["links"]), 2)   # 反向那条保留

    def test_direct_graph_returns_none_on_truncation(self):
        G.call = lambda base, model, msgs, **kw: ('{"nodes":[{"id":"甲"}', 0.1, "length")
        graph, _ = G.direct_graph([{"role": "system", "content": "s"},
                                   {"role": "user", "content": "u"}],
                                  verbose=False)
        self.assertIsNone(graph)


if __name__ == "__main__":
    unittest.main()
