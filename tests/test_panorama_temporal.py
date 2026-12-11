import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "src")

import graph_core as G
import panorama_temporal as T
import panorama_temporal_html as H


def raw(**over):
    base = {
        "book_title": "测书",
        "stage_names": ["一", "二", "三"],
        "tier_names": ["上", "中", "下"],
        "nodes": [
            {"id": "舟景行", "short_name": "景行", "aliases": ["舟队长"],
             "faction": "舟家", "tier": 2, "weight": 10, "start": 0, "dead_at": 99,
             "role": "族长", "stage_bio": ["娶妻", "修祠堂", "终老"]},
            {"id": "谷知澜", "short_name": "知澜", "aliases": [],
             "faction": "谷家", "tier": 2, "weight": 9, "start": 0, "dead_at": 99,
             "role": "乡约", "stage_bio": ["较劲", "争地", "疯癫"]},
        ],
        "links": [
            {"source": "舟景行", "target": "谷知澜", "phases": [
                {"label": "换地", "kind": "rival", "flipped": False},
                {"label": "争地", "kind": "rival", "flipped": False},
                {"label": "反目", "kind": "rival", "flipped": True}]},
        ],
    }
    base.update(over)
    return base


class JourneyChecks(unittest.TestCase):
    def step(self, **over):
        base = {"rank_short": "试用专员", "rank_full": "P4 基层专员", "level": 2,
                "stage_idx": 0, "event_title": "背锅翻盘", "plot_summary": "找出免责条款",
                "allies": [{"name": "唐果（技术骨干）", "note": "核对日志",
                            "flipped": False, "out": False}],
                "rivals": [{"name": "周科长（直属主管）", "note": "推卸黑锅",
                            "flipped": False, "out": True}]}
        base.update(over)
        return base

    def test_schema_closed(self):
        js = T.TEMPORAL_SCHEMA["properties"]["protagonist_journey"]["items"]
        self.assertFalse(js["additionalProperties"])
        self.assertIn("level", js["required"])
        self.assertFalse(js["properties"]["allies"]["items"]["additionalProperties"])

    def test_steps_trimmed_to_eight(self):
        g = T.sanitize_temporal(raw(protagonist_journey=[self.step() for _ in range(12)]))
        self.assertEqual(len(g["protagonist_journey"]), 8)

    def test_level_and_stage_clamped(self):
        g = T.sanitize_temporal(raw(protagonist_journey=[
            self.step(level=99, stage_idx=9)]))
        st = g["protagonist_journey"][0]
        self.assertEqual(st["level"], 10)
        self.assertEqual(st["stage_idx"], 2)

    def test_actors_trimmed_to_three(self):
        many = [{"name": f"人{i}", "note": "n", "flipped": False, "out": False}
                for i in range(6)]
        g = T.sanitize_temporal(raw(protagonist_journey=[
            self.step(allies=many, rivals=many)]))
        self.assertEqual(len(g["protagonist_journey"][0]["allies"]), 3)
        self.assertEqual(len(g["protagonist_journey"][0]["rivals"]), 3)

    def test_empty_actor_name_dropped(self):
        g = T.sanitize_temporal(raw(protagonist_journey=[
            self.step(allies=[{"name": "  ", "note": "x", "flipped": False, "out": False},
                              {"name": "唐果", "note": "y", "flipped": False, "out": False}])]))
        self.assertEqual([a["name"] for a in g["protagonist_journey"][0]["allies"]],
                         ["唐果"])

    def test_protagonist_falls_back_to_top_weight(self):
        g = T.sanitize_temporal(raw(protagonist_name=""))
        self.assertEqual(g["protagonist_name"], "景行")

    def test_protagonist_kept(self):
        g = T.sanitize_temporal(raw(protagonist_name="舟景行"))
        self.assertEqual(g["protagonist_name"], "舟景行")

    def test_no_journey_is_fine(self):
        g = T.sanitize_temporal(raw())
        self.assertEqual(g["protagonist_journey"], [])
        self.assertEqual(g["stats"]["steps"], 0)

    def test_rank_short_capped(self):
        g = T.sanitize_temporal(raw(protagonist_journey=[
            self.step(rank_short="集团大区执行副总裁")]))
        self.assertLessEqual(len(g["protagonist_journey"][0]["rank_short"]), 7)

    def test_demo_journey_shape(self):
        steps = T.demo_graph()["protagonist_journey"]
        self.assertEqual(len(steps), 4)
        self.assertEqual(steps[0]["stage_idx"], 0)
        self.assertEqual(steps[-1]["level"], 10)
        # 要有低谷，否则「曲线」没意义
        self.assertLess(min(s["level"] for s in steps), 10)
        self.assertTrue(any(a["flipped"] for s in steps
                            for a in s["allies"] + s["rivals"]))


class PromptChecks(unittest.TestCase):
    def test_system_prompt_fills_nodes(self):
        # 提示词里有 {"kind":"none"} 这种花括号，用 format 会直接抛 KeyError
        prompt = T.system_prompt(18)
        self.assertIn("至多 18 位有证据的关键人物", prompt)
        self.assertNotIn("{max_nodes}", prompt)

    def test_system_prompt_keeps_literal_json(self):
        self.assertIn('{"label":"","kind":"none","flipped":false}', T.system_prompt())

    def test_patch_group_is_one(self):
        # 一批塞 6 个人时模型写不完 phases，补查整批截断（实测 8→8 条边）；
        # 一次只补一个人稳定多出 6-7 条（两轮实测 8→14/15，孤点 16→11/12）。
        self.assertEqual(T.PATCH_GROUP, 1)

    def test_stage_bio_and_phases_have_max_items(self):
        # 没有 maxItems 时模型会把同一句小传重复上百遍，输出撞上限、整批报废。
        # 实测读原文模式：人物批 2 个人写 13608 字、0 条结果；加上界后 8 秒拿到 2 条。
        self.assertEqual(T.NODE_ITEMS["properties"]["stage_bio"]["maxItems"], T.MAX_STAGES)
        self.assertEqual(T.LINK_ITEMS["properties"]["phases"]["maxItems"], T.MAX_STAGES)


class PhaseKindChecks(unittest.TestCase):
    def test_stage_name_without_kind_is_dropped(self):
        # 模型把幕名当关系标签写进来、又说不出类型，这是真错，要作废
        self.assertEqual(T.phase_kind("前期·开篇立局", "none", ["前期·开篇立局"]), T.NONE_KIND)
        self.assertEqual(T.phase_kind("前期·开篇立局", "", ["前期·开篇立局"]), T.NONE_KIND)

    def test_stage_name_with_explicit_kind_is_kept(self):
        # 幕名本身可能就是通用短语。样本中幕名是「筹备与分工」等，
        # 模型写关系时也用这些词且明确给了 ally，整条丢掉会误杀真关系。
        stages = ["筹备与分工", "冲突爆发与成长", "职场蜕变与离职"]
        self.assertEqual(T.phase_kind("筹备与分工", "ally", stages), "ally")

    def test_label_evidence_overrides_kind(self):
        # 标签自带证据时以标签为准：模型给 ally 但标签写「亲姐妹」
        self.assertEqual(T.phase_kind("亲姐妹", "ally", ["一", "二"]), "clan")
        self.assertEqual(T.phase_kind("反目", "ally", ["一", "二"]), "rival")

    def test_plain_label_falls_back_to_kind(self):
        self.assertEqual(T.phase_kind("一起去买菜", "ally", ["一", "二"]), "ally")
        self.assertEqual(T.phase_kind("一起去买菜", "bogus", ["一", "二"]), T.NONE_KIND)


class WindowChecks(unittest.TestCase):
    def test_window_material_merges_overlapping(self):
        src = "A" * 300 + "唐医生" + "B" * 300 + "唐医生" + "C" * 300
        # 两处相距 306 字，±500 的窗口必然重叠，应合并成一段
        out = T.window_material(src, ["唐医生"], 500, 30000)
        self.assertEqual(out.count("唐医生"), 2)
        self.assertNotIn("\n\n", out)

    def test_window_material_separates_far_apart(self):
        src = "A" * 2000 + "唐医生" + "B" * 4000 + "唐医生" + "C" * 2000
        out = T.window_material(src, ["唐医生"], 100, 30000)
        self.assertIn("\n\n", out)
        self.assertEqual(out.count("唐医生"), 2)

    def test_window_material_respects_cap(self):
        # 出现得密时窗口会连成一整段，单段就可能远超上限
        src = "".join("唐医生" + "字" * 400 for _ in range(200))
        out = T.window_material(src, ["唐医生"], 500, 5000)
        self.assertLessEqual(len(out), 5000)

    def test_window_material_missing_name(self):
        self.assertEqual(T.window_material("没有这个名字", ["唐医生"], 500, 30000), "")

    def test_window_patch_skips_without_source(self):
        graph = {"nodes": [{"id": f"人{i}", "aliases": []} for i in range(5)],
                 "links": [], "stage_names": T.DEFAULT_STAGES}
        self.assertIs(T.window_patch_links(graph, "", False), graph)

    def test_window_patch_skips_when_few_isolated(self):
        # 例如整张图只有 1 个孤点，跑一遍不值
        graph = {"nodes": [{"id": f"人{i}", "aliases": []} for i in range(5)],
                 "links": [{"source": "人0", "target": "人1"},
                           {"source": "人1", "target": "人2"},
                           {"source": "人2", "target": "人3"},
                           {"source": "人3", "target": "人0"},
                           {"source": "人0", "target": "人2"}],
                 "stage_names": T.DEFAULT_STAGES}
        self.assertIs(T.window_patch_links(graph, "人0 人1 人2", False), graph)

    def test_window_patch_drops_unlabelled_and_repeated(self):
        # 张三李四已有关系，孤点是 王五/赵六/孙七，正好 3 人
        names = ("张三", "李四", "王五", "赵六", "孙七")
        graph = {"nodes": [{"id": n, "aliases": []} for n in names],
                 "links": [{"source": "张三", "target": "李四",
                            "phases": [dict(T.NONE_PHASE)] * len(T.DEFAULT_STAGES)}],
                 "stage_names": T.DEFAULT_STAGES}
        replies = {
            # 王五：说不清关系，整条丢
            "王五": [{"source": "王五", "target": "张三",
                      "phases": [{"label": "", "kind": "none", "flipped": False}] * 3}],
            # 赵六：同一标签重复 3 次，退化，整条丢
            "赵六": [{"source": "赵六", "target": "张三",
                      "phases": [{"label": "一起去买菜", "kind": "ally", "flipped": False}] * 3}],
            # 孙七：有真实标签，留
            "孙七": [{"source": "孙七", "target": "张三",
                      "phases": [{"label": "表姐", "kind": "clan", "flipped": False},
                                 {"label": "拌嘴", "kind": "rival", "flipped": False},
                                 {"label": "", "kind": "none", "flipped": False}]}],
        }

        def fake(system, user, key, schema, max_tokens=4000, verbose=True, label=""):
            return replies[label.replace("窗口补查 ", "")], 0.0

        original = G._json_array_call
        G._json_array_call = fake
        try:
            out = T.window_patch_links(graph, " ".join(names) * 4, False)
        finally:
            G._json_array_call = original
        pairs = {frozenset((l["source"], l["target"])) for l in out["links"]}
        self.assertIn(frozenset(("张三", "孙七")), pairs)
        self.assertNotIn(frozenset(("张三", "王五")), pairs)
        self.assertNotIn(frozenset(("张三", "赵六")), pairs)
        self.assertEqual(len(out["links"][0]["phases"]), len(T.DEFAULT_STAGES))

    def test_window_patch_ignores_single_char_alias(self):
        # 单字别名会误伤：抓「梁」会把所有姓梁的算进来。
        # 原文里只有单字「梁」，没有「唐医生」，不该产生任何材料。
        graph = {"nodes": [{"id": "唐医生", "aliases": ["梁"]},
                           {"id": "甲", "aliases": []}, {"id": "乙", "aliases": []},
                           {"id": "丙", "aliases": []}],
                 "links": [], "stage_names": T.DEFAULT_STAGES}
        seen = []

        def fake(system, user, key, schema, max_tokens=4000, verbose=True, label=""):
            seen.append(label)
            return [], 0.0

        original = G._json_array_call
        G._json_array_call = fake
        try:
            T.window_patch_links(graph, "梁 梁 梁 甲 乙 丙", False)
        finally:
            G._json_array_call = original
        self.assertNotIn("窗口补查 唐医生", seen)


class ChunkingChecks(unittest.TestCase):
    def test_chunk_lines_splits_single_newline_text(self):
        # 网文 txt 几乎没有空行，按空行切会得到一整块，一次喂给模型直接超上下文
        text = "\n".join(f"第{i}行" + "字" * 40 for i in range(500))
        blocks = G.chunk_lines(text, 1000)
        self.assertGreater(len(blocks), 5)
        self.assertTrue(all(len(b) <= 1000 for b in blocks))
        self.assertEqual("".join(blocks).replace("\n", ""), text.replace("\n", ""))

    def test_chunk_lines_keeps_every_line(self):
        text = "\n".join(f"行{i}" for i in range(50))
        joined = "\n".join(G.chunk_lines(text, 30))
        self.assertEqual(joined, text)


class SchemaChecks(unittest.TestCase):
    """手册自己写的红线：固定字段、不递归、不出现 anyOf/null。"""

    def test_no_union_types(self):
        blob = json.dumps(T.TEMPORAL_SCHEMA)
        self.assertNotIn("anyOf", blob)
        self.assertNotIn("oneOf", blob)
        self.assertNotIn('"null"', blob)
        self.assertNotIn("pattern", blob)

    def test_every_object_is_closed(self):
        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "object":
                    self.assertFalse(node.get("additionalProperties", True),
                                     "有开放的 object 契约")
                    self.assertIn("required", node)
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(T.TEMPORAL_SCHEMA)

    def test_phase_kinds_are_enum(self):
        props = T.TEMPORAL_SCHEMA["properties"]["links"]["items"]["properties"]["phases"]
        self.assertEqual(props["items"]["properties"]["kind"]["enum"],
                         ["clan", "ally", "love", "rival", "none"])

    def test_no_optional_phase_object(self):
        # 手册的 list[Optional[PhaseRel]] 在这里被改成 kind="none" 的固定对象
        blob = json.dumps(T.TEMPORAL_SCHEMA, ensure_ascii=False)
        self.assertIn('"none"', blob)
        self.assertNotIn("null", blob)


class SanitizeChecks(unittest.TestCase):
    def test_stage_count_clamped(self):
        self.assertEqual(len(T.sanitize_temporal(raw(stage_names=["一"]))["stage_names"]), 3)
        eight = [str(i) for i in range(8)]
        self.assertEqual(len(T.sanitize_temporal(raw(stage_names=eight))["stage_names"]), 6)

    def test_five_stages_kept(self):
        g = T.sanitize_temporal(raw(stage_names=["一", "二", "三", "四", "五"]))
        self.assertEqual(len(g["stage_names"]), 5)

    def test_tiers_always_three(self):
        g = T.sanitize_temporal(raw(tier_names=["上"]))
        self.assertEqual(len(g["tier_names"]), 3)
        self.assertEqual(g["tier_names"][0], "上")
        self.assertEqual(g["tier_names"][1], T.DEFAULT_TIERS[1])

    def test_short_label_cut(self):
        self.assertEqual(T.make_short_label("何塞·阿尔卡蒂奥·布恩迪亚", "何塞·阿尔卡蒂奥"), "何塞")

    def test_short_label_keeps_real_abbreviation(self):
        self.assertEqual(T.make_short_label("齐景川", "齐景"), "齐景")

    def test_short_label_rejects_alias_or_title(self):
        # 模型把别名/称谓当画布短名时用全名，否则画布上认不出是谁
        self.assertEqual(T.make_short_label("柏遥", "Drew"), "柏遥")
        self.assertEqual(T.make_short_label("司徒程氏", "母亲"), "司徒程氏")

    def test_protagonist_faction_is_not_left_as_other(self):
        g = T.sanitize_temporal(raw(
            protagonist_name="杜清禾",
            nodes=[
                {"id": "杜清禾", "short_name": "之桃", "aliases": [], "faction": "其他",
                 "tier": 2, "weight": 10, "start": 0, "dead_at": 99, "role": "主角",
                 "stage_bio": ["入职", "成长", "离职"]},
                {"id": "柏遥", "short_name": "柏遥", "aliases": ["Drew"], "faction": "职场",
                 "tier": 1, "weight": 9, "start": 0, "dead_at": 99, "role": "上司",
                 "stage_bio": ["打压", "合作", "切割"]},
            ]))
        factions = {n["id"]: n["faction"] for n in g["nodes"]}
        self.assertEqual(factions["杜清禾"], "主角")
        self.assertEqual(factions["柏遥"], "职场")

    def test_non_protagonist_other_faction_is_kept(self):
        g = T.sanitize_temporal(raw(protagonist_name="舟景行"))
        factions = {n["id"]: n["faction"] for n in g["nodes"]}
        self.assertEqual(factions["舟景行"], "舟家")
        self.assertEqual(factions["谷知澜"], "谷家")
        self.assertEqual(T.make_short_label("亚历山大·冯·莱茵哈特", "亚历山大·冯"), "亚历山大")
        self.assertEqual(T.make_short_label("舟景行", "舟景行"), "舟景行")
        self.assertTrue(len(T.make_short_label("甲乙丙丁戊己庚", "甲乙丙丁戊己庚")) <= 6)

    def test_tier_clamped(self):
        g = T.sanitize_temporal(raw(nodes=[
            {"id": "甲", "short_name": "甲", "aliases": [], "faction": "x",
             "tier": 7, "weight": 99, "start": 0, "dead_at": 99,
             "role": "", "stage_bio": []}]))
        n = g["nodes"][0]
        self.assertEqual(n["tier"], 2)
        self.assertEqual(n["weight"], 10)

    def test_same_act_death_moves_to_next(self):
        g = T.sanitize_temporal(raw(nodes=[
            {"id": "甲", "short_name": "甲", "aliases": [], "faction": "x",
             "tier": 1, "weight": 5, "start": 1, "dead_at": 1,
             "role": "", "stage_bio": []},
            {"id": "乙", "short_name": "乙", "aliases": [], "faction": "x",
             "tier": 1, "weight": 5, "start": 2, "dead_at": 2,
             "role": "", "stage_bio": []}]))
        by = {n["id"]: n for n in g["nodes"]}
        self.assertEqual(by["甲"]["dead_at"], 2)   # 登场那幕活着，下一幕退场
        self.assertEqual(by["乙"]["dead_at"], 99)  # 最后一幕登场，只能算活到结局

    def test_dead_at_beyond_acts_is_alive(self):
        g = T.sanitize_temporal(raw(nodes=[
            {"id": "甲", "short_name": "甲", "aliases": [], "faction": "x",
             "tier": 0, "weight": 5, "start": 0, "dead_at": 9,
             "role": "", "stage_bio": []}]))
        self.assertEqual(g["nodes"][0]["dead_at"], 99)

    def test_empty_bio_filled(self):
        g = T.sanitize_temporal(raw(nodes=[
            {"id": "甲", "short_name": "甲", "aliases": [], "faction": "x",
             "tier": 0, "weight": 5, "start": 0, "dead_at": 99,
             "role": "", "stage_bio": ["只有一幕"]}]))
        n = g["nodes"][0]
        self.assertEqual(len(n["stage_bio"]), 3)
        self.assertEqual(n["stage_bio"][1], "暂无本幕记录")

    def test_alias_maps_to_real_id(self):
        payload = raw(links=[{"source": "舟队长", "target": "知澜", "phases": [
            {"label": "同族", "kind": "clan", "flipped": False},
            {"label": "", "kind": "none", "flipped": False},
            {"label": "", "kind": "none", "flipped": False}]}])
        g = T.sanitize_temporal(payload)
        self.assertEqual(g["links"][0]["source"], "舟景行")
        self.assertEqual(g["links"][0]["target"], "谷知澜")

    def test_ambiguous_and_non_name_aliases_are_not_published(self):
        nodes = raw()["nodes"]
        nodes[0]["aliases"] = ["谷知澜/主角", "谷知澜", "前女友", "舟队长", "Drew"]
        nodes.append({"id": "卢克", "role": "职场宠物", "aliases": ["宠物狗"]})
        g = T.sanitize_temporal(raw(nodes=nodes))
        self.assertEqual(g["nodes"][0]["aliases"], ["舟队长", "Drew"])
        self.assertNotIn("卢克", {n["id"] for n in g["nodes"]})

    def test_sparse_relationships_revisit_passages_and_reject_unsupported_pairs(self):
        from unittest.mock import patch

        nodes = [{"id": name, "weight": 5} for name in ("舟景行", "谷知澜", "江弦")]
        graph = T.sanitize_temporal(raw(nodes=nodes, links=[]))
        phases = [{"label": "雇主与长工", "kind": "ally"}]
        returned = [{"source": "江弦", "target": "舟景行", "phases": phases},
                    {"source": "江弦", "target": "谷知澜", "phases": phases}]
        with patch.object(T.G, "_json_array_call", return_value=(returned, 0)) as call:
            graph = T.complete_sparse_links(graph, "江弦替舟景行整理图纸，舟景行和江弦在站房核对目录。", False)
        self.assertEqual([(x["source"], x["target"]) for x in graph["links"]], [("江弦", "舟景行")])
        self.assertIn("固定幕次", call.call_args.args[1])

    def test_mapped_roster_recovers_secondary_person_without_adding_employer(self):
        from unittest.mock import patch

        graph = raw(nodes=[{"id": "徐晴", "weight": 10}])
        notes = "人物：徐晴 | 徐晴 | 公司\n人物：陆宁 | 陆宁 | 同事\n人物：启明 | 启明 | 部门负责人"
        source = "徐晴入职启明。陆宁从启明总部回来。"
        with patch.object(T.G, "batch_nodes", return_value=([{"id": "陆宁"}], 0)) as call:
            result = T.complete_mapped_roster(graph, notes, source, 12, 8, False)
        self.assertEqual(call.call_args.args[0], ["陆宁"])
        self.assertEqual([n["id"] for n in result["nodes"]], ["徐晴", "陆宁"])

    def test_grounded_roster_retains_main_character_and_checks_disputed_role(self):
        from unittest.mock import patch

        graph = raw(protagonist_name="徐晴", nodes=[{"id": "陆宁", "role": "前女友", "aliases": ["前任"]}])
        source = "徐晴对陆宁打了招呼。\n陆宁是他表姐，前女友的说法是玩笑。\n"
        verified = [{"id": "陆宁", "role": "表姐", "kind": "person", "quote": "陆宁是他表姐"}]
        with patch.object(T.G, "_json_array_call", return_value=(verified, 0)):
            result = T.grounded_roster(graph, source, False)
        self.assertEqual([(node["id"], node["role"]) for node in result["nodes"]],
                         [("徐晴", "主角"), ("陆宁", "表姐")])
        self.assertEqual(result["nodes"][1]["aliases"], [])

    def test_explicit_english_alias_rejoins_owner_and_pet_is_removed(self):
        graph = raw(nodes=[
            {"id": "陆宁", "short_name": "Ning", "role": "负责人"},
            {"id": "Ning", "role": "新人"},
            {"id": "团团", "faction": "宠物", "role": "登场人物",
             "stage_bio": ["作为宠物狗出现"]},
            {"id": "徐晴", "role": "同事"},
        ], links=[{"source": "Ning", "target": "徐晴",
                   "phases": [{"label": "同事", "kind": "ally"}]}])
        source = "张远指了指陆宁：“这是Ning，企划部负责人。”\n"
        normalized = T.sanitize_temporal(T.merge_confirmed_aliases(graph, source))
        self.assertEqual([n["id"] for n in normalized["nodes"]], ["陆宁", "徐晴"])
        self.assertEqual(normalized["nodes"][0]["aliases"], ["Ning"])
        self.assertEqual(normalized["links"][0]["source"], "陆宁")

    def test_identity_evidence_keeps_a_claim_and_its_correction(self):
        lines = ["“陆宁是你前女友？”", "“我随口开个玩笑。”", "陆宁其实是他的表姐。"]
        passages = T.identity_passages(lines, "陆宁")
        self.assertIn("\n".join(lines), passages)

    def test_alias_collision_does_not_steal(self):
        # 谷知澜把「景行」写进自己的别名，不许把舟景行的线抢走
        payload = raw(nodes=[
            {"id": "舟景行", "short_name": "景行", "aliases": [], "faction": "舟家",
             "tier": 2, "weight": 10, "start": 0, "dead_at": 99, "role": "", "stage_bio": []},
            {"id": "谷知澜", "short_name": "知澜", "aliases": ["景行"], "faction": "谷家",
             "tier": 2, "weight": 9, "start": 0, "dead_at": 99, "role": "", "stage_bio": []}],
            links=[{"source": "景行", "target": "知澜", "phases": [
                {"label": "换地", "kind": "rival", "flipped": False},
                {"label": "", "kind": "none", "flipped": False},
                {"label": "", "kind": "none", "flipped": False}]}])
        g = T.sanitize_temporal(payload)
        self.assertEqual(g["links"][0]["source"], "舟景行")

    def test_duplicate_pair_keeps_richer(self):
        thin = {"source": "舟景行", "target": "谷知澜", "phases": [
            {"label": "换地", "kind": "rival", "flipped": False}]}
        rich = {"source": "谷知澜", "target": "舟景行", "phases": [
            {"label": "换地", "kind": "rival", "flipped": False},
            {"label": "争地", "kind": "rival", "flipped": False},
            {"label": "反目", "kind": "rival", "flipped": True}]}
        for order in ([thin, rich], [rich, thin]):
            g = T.sanitize_temporal(raw(links=list(order)))
            self.assertEqual(len(g["links"]), 1)
            self.assertEqual(len([p for p in g["links"][0]["phases"]
                                  if p["kind"] != "none"]), 3)

    def test_unknown_endpoint_dropped(self):
        g = T.sanitize_temporal(raw(links=[
            {"source": "舟景行", "target": "路人甲", "phases": [
                {"label": "?", "kind": "ally", "flipped": False}]}]))
        self.assertEqual(g["links"], [])
        self.assertEqual(g["stats"]["dropped"], 1)

    def test_self_link_dropped(self):
        g = T.sanitize_temporal(raw(links=[
            {"source": "舟景行", "target": "舟景行", "phases": [
                {"label": "自指", "kind": "clan", "flipped": False}]}]))
        self.assertEqual(g["links"], [])

    def test_phases_padded_and_labels_dropped_on_none(self):
        g = T.sanitize_temporal(raw(links=[{"source": "舟景行", "target": "谷知澜",
                                            "phases": [{"label": "换地", "kind": "rival",
                                                        "flipped": False}]}]))
        phases = g["links"][0]["phases"]
        self.assertEqual(len(phases), 3)
        self.assertEqual(phases[1]["kind"], "none")
        self.assertEqual(phases[1]["label"], "")
        self.assertFalse(phases[1]["flipped"])

    def test_unknown_kind_becomes_none(self):
        g = T.sanitize_temporal(raw(links=[{"source": "舟景行", "target": "谷知澜",
                                            "phases": [{"label": "打架", "kind": "fight",
                                                        "flipped": True},
                                                       {"label": "换地", "kind": "rival",
                                                        "flipped": False}]}]))
        self.assertEqual(g["links"][0]["phases"][0]["kind"], "none")
        self.assertEqual(g["links"][0]["phases"][0]["label"], "")

    def test_phase_labels_correct_wrong_ally_classification(self):
        labels = ["结拜", "私通", "情杀"]
        g = T.sanitize_temporal(raw(links=[{
            "source": "舟景行", "target": "谷知澜",
            "phases": [{"label": label, "kind": "ally"} for label in labels],
        }]))
        self.assertEqual([p["kind"] for p in g["links"][0]["phases"]], ["ally", "love", "rival"])

    def test_max_nodes_drops_links(self):
        nodes = [{"id": f"人{i}", "short_name": f"人{i}", "aliases": [], "faction": "x",
                  "tier": 2, "weight": i, "start": 0, "dead_at": 99,
                  "role": "", "stage_bio": []} for i in range(1, 7)]
        g = T.sanitize_temporal(raw(nodes=nodes, links=[
            {"source": "人1", "target": "人2", "phases": [
                {"label": "同胞", "kind": "clan", "flipped": False}]},
            {"source": "人5", "target": "人6", "phases": [
                {"label": "同胞", "kind": "clan", "flipped": False}]}]), max_nodes=3)
        self.assertEqual(len(g["nodes"]), 3)
        self.assertEqual(len(g["links"]), 1)

    def test_empty_graph_no_crash(self):
        g = T.sanitize_temporal({"nodes": [], "links": []})
        self.assertEqual(g["stats"]["nodes"], 0)
        self.assertEqual(len(g["stage_names"]), 3)


class DemoChecks(unittest.TestCase):
    def test_demo_is_consistent(self):
        g = T.demo_graph()
        self.assertEqual(len(g["stage_names"]), 4)
        self.assertGreaterEqual(len(g["nodes"]), 6)
        for n in g["nodes"]:
            self.assertEqual(len(n["stage_bio"]), 4)
            self.assertTrue(1 <= n["tier"] <= 2 or n["tier"] == 0)
        for l in g["links"]:
            self.assertEqual(len(l["phases"]), 4)
        self.assertTrue(any(p["flipped"] for l in g["links"] for p in l["phases"]))

    def test_demo_shows_short_name_not_full(self):
        g = T.demo_graph()
        by = {n["id"]: n for n in g["nodes"]}
        self.assertEqual(by["亚历山大·冯·莱茵哈特"]["short_name"], "莱茵哈特")
        self.assertEqual(by["灰雾引渡人·卡隆"]["short_name"], "卡隆")


class HtmlChecks(unittest.TestCase):
    def test_no_external_links(self):
        html = H.render_temporal_html(T.demo_graph(), "测试")
        self.assertEqual(html.count("https://"), 0)
        self.assertEqual(html.count("http://"),
                         html.count("http://www.w3.org/2000/svg"))
        self.assertNotIn("<script src", html)
        self.assertNotIn("<link", html)

    def test_title_escaped(self):
        # 标题直接进 <title>，必须转义；书名进的是 application/json 数据块，
        # 浏览器不当 HTML 解析，只要 </script 被拆开就不会提前闭合。
        html = H.render_temporal_html({"book_title": "<img src=x onerror=alert(1)>",
                                       "nodes": [], "links": []}, "<b>书</b>")
        self.assertNotIn("<title><b>书</b>", html)
        self.assertIn("<title>&lt;b&gt;书&lt;/b&gt;", html)
        m = re.search(r'id="panorama-data" type="application/json">(.*?)</script>', html, re.S)
        self.assertEqual(json.loads(m.group(1))["book_title"],
                         "<img src=x onerror=alert(1)>")
        self.assertIn('textContent = (DATA.book_title || "人物")', html)

    def test_payload_parseable(self):
        html = H.render_temporal_html(T.demo_graph(), "测试")
        m = re.search(r'id="panorama-data" type="application/json">(.*?)</script>', html, re.S)
        data = json.loads(m.group(1).replace("<\\/", "</"))
        self.assertEqual(len(data["stage_names"]), 4)
        self.assertEqual(len(data["nodes"]), len(T.demo_graph()["nodes"]))

    def test_closes_script_safely(self):
        g = T.demo_graph()
        g["book_title"] = "</script><script>alert(1)</script>"
        html = H.render_temporal_html(g, "x")
        self.assertNotIn("</script><script>alert(1)", html)

    def test_stage_and_mode_hooks_present(self):
        html = H.render_temporal_html(T.demo_graph(), "测试")
        for hook in ('id="stage-tabs"', 'data-mode="cluster"', 'data-mode="tier"',
                     'data-mode="radial"', 'id="btn-active-only"'):
            self.assertIn(hook, html)

    def test_journey_view_hooks_present(self):
        html = H.render_temporal_html(T.demo_graph(), "测试")
        for hook in ('data-mode="journey"', 'id="btn-mode-journey"',
                     'id="btn-j-prev"', 'id="btn-j-next"',
                     'id="bar-journey-legend"', 'function renderJourney',
                     'findNodeByActor', 'protagonist_journey'):
            self.assertIn(hook, html)

    def test_journey_payload_has_steps(self):
        html = H.render_temporal_html(T.demo_graph(), "测试")
        m = re.search(r'id="panorama-data" type="application/json">(.*?)</script>', html, re.S)
        data = json.loads(m.group(1).replace("<\\/", "</"))
        self.assertEqual(len(data["protagonist_journey"]), 4)
        self.assertEqual(data["protagonist_name"], "莱茵哈特")
        self.assertEqual(data["protagonist_journey"][0]["allies"][0]["name"],
                         "老伯爵（同盟元老）")

    def test_empty_graph_renders(self):
        html = H.render_temporal_html({"nodes": [], "links": []}, "空")
        self.assertIn("<!DOCTYPE html>", html)


class SaveChecks(unittest.TestCase):
    def test_writes_json_and_html(self):
        import config
        tmp = Path(tempfile.mkdtemp())
        old = config.PROJECTS_DIR
        try:
            config.PROJECTS_DIR = tmp
            jp, hp = T.save("测书", T.demo_graph())
            self.assertTrue(Path(jp).exists())
            self.assertTrue(Path(hp).exists())
            data = json.loads(Path(jp).read_text(encoding="utf-8"))
            self.assertEqual(len(data["stage_names"]), 4)
            self.assertNotIn("stats", data)
            self.assertIn("panorama-data", Path(hp).read_text(encoding="utf-8"))
        finally:
            config.PROJECTS_DIR = old


if __name__ == "__main__":
    unittest.main()
