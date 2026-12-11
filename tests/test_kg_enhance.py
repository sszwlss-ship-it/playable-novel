#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
规格书第 6 节全部 10 条核心回归测试套件（纯 Python 3.11 unittest，零第三方依赖）。
运行命令：
  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kg_enhance.kg_check import check_graph, check_graph_v3
from kg_enhance.alias_norm import (
    apply_alias_merges,
    generate_alias_candidates,
    replay_alias_merges,
    run_alias_normalization_pipeline,
)
from kg_enhance.extract_relations import (
    derive_legacy_phase_fields,
    normalize_phase_tags,
    strip_v3_fields,
)
from kg_enhance.shura_miner import annotate_tensions_and_mine_shura
from kg_enhance.text_index import build_text_span_index
from kg_enhance.vocab_and_schema import BOND_VOCAB, KIN_VOCAB, SOCIAL_VOCAB, VALID_V2_KINDS


def _make_base_graph() -> dict:
    return {
        "schema_version": 2,
        "book_title": "河湾工坊",
        "protagonist_name": "杭景舟",
        "stage_names": ["入方家", "初到河湾", "出门勘测", "调度物资", "交班归队"],
        "nodes": [
            {
                "id": "杭景舟", "short_name": "杭二", "aliases": ["杭二", "二哥"],
                "faction": "方家", "tier": 1, "weight": 10, "start": 0, "dead_at": 5,
                "role": "方家新任管事", "stage_bio": ["入府", "立功", "出征", "封王", "归隐"],
            },
            {
                "id": "方知筠", "short_name": "方知筠", "aliases": ["大小姐"],
                "faction": "方家", "tier": 1, "weight": 9, "start": 0, "dead_at": 5,
                "role": "方家长女", "stage_bio": ["掌家", "倾心", "守业", "相伴", "归隐"],
            },
            {
                "id": "方知芮", "short_name": "知芮", "aliases": ["二小姐"],
                "faction": "方家", "tier": 2, "weight": 8, "start": 0, "dead_at": 5,
                "role": "方家次女", "stage_bio": ["懵懂", "崇拜", "相思", "成婚", "归隐"],
            },
            {
                "id": "夏绵绵", "short_name": "夏绵绵", "aliases": [],
                "faction": "河湾站", "tier": 2, "weight": 7, "start": 1, "dead_at": 5,
                "role": "夏家千金", "stage_bio": ["…", "掌管酒楼", "等待", "团聚", "归隐"],
            },
            {
                "id": "绵绵", "short_name": "绵绵", "aliases": ["小绵"],
                "faction": "河湾站", "tier": 3, "weight": 5, "start": 0, "dead_at": 2,
                "role": "温柔少女", "stage_bio": ["初遇杭二", "…", "…", "…", "…"],
            },
        ],
        "links": [
            {
                "source": "杭景舟",
                "target": "夏绵绵",
                "phases": [
                    {"label": "", "kind": "none", "flipped": False, "evidence": ""},
                    {"label": "恋人", "kind": "love", "flipped": False, "evidence": "夏绵绵把告白信递给杭景舟"},
                    {"label": "", "kind": "none", "flipped": False, "evidence": ""},
                    {"label": "", "kind": "none", "flipped": False, "evidence": ""},
                    {"label": "", "kind": "none", "flipped": False, "evidence": ""},
                ],
            },
            {
                "source": "绵绵",
                "target": "杭景舟",
                "phases": [
                    {"label": "单恋", "kind": "love", "flipped": False, "evidence": "绵绵在车站等杭景舟回信"},
                    {"label": "盟友", "kind": "ally", "flipped": False, "evidence": "绵绵帮杭景舟整理河湾站的清单"},
                    {"label": "", "kind": "none", "flipped": False, "evidence": ""},
                    {"label": "", "kind": "none", "flipped": False, "evidence": ""},
                    {"label": "", "kind": "none", "flipped": False, "evidence": ""},
                ],
            },
        ],
        "stage_summaries": ["一", "二", "三", "四", "五"],
        "coverage": {"done": 5, "total": 5, "digest": "测试"},
    }


class TestNovelKGEnhancements(unittest.TestCase):
    # 1. 最长优先跨度扫描：子串不产生伪共现
    def test_longest_span_no_substring_cooccur(self) -> None:
        g = _make_base_graph()
        text = "夏绵绵笑道：“二哥今日怎么有空来河湾站？”\n夏绵绵转身去端茶。"
        idx = build_text_span_index(g["nodes"], raw_text=text)
        self.assertEqual(idx.sent_cooccur_count("夏绵绵", "绵绵"), 0)
        self.assertEqual(idx.para_cooccur_count("夏绵绵", "绵绵"), 0)

    # 2. 同姓排字姐妹硬否决（方知筠 != 方知芮）
    def test_sibling_hard_negative_veto(self) -> None:
        g = _make_base_graph()
        text = (
            "方知筠对方知芮道：“二妹，那个杭二最是狡猾。”\n"
            "方知芮拉着方知筠的衣袖笑道：“姐姐莫要冤枉好人。”\n"
            "方知筠与方知芮姐妹二人并肩站在院中。"
        )
        idx = build_text_span_index(g["nodes"], raw_text=text)
        cands = generate_alias_candidates(g["nodes"], g["links"], idx, protagonist_name="杭景舟")
        pair_item = next(c for c in cands if {c["node_a"], c["node_b"]} == {"方知筠", "方知芮"})
        self.assertTrue(pair_item["rule_gate"].startswith("HN"))
        self.assertEqual(pair_item["effective_action"], "reject")

    # 3. 边合并时反向端点 flipped/dir 自动补偿，且 evidence 严禁拼接
    def test_merge_endpoint_flip_compensation(self) -> None:
        g = _make_base_graph()
        # 给 (绵绵, 杭景舟) 第 0 幕设非对称标签 dir=s2t (绵绵单恋杭景舟，flipped=False)
        # 合并到主边 (杭景舟, 夏绵绵) 后，由于端点变为 source=杭景舟, target=夏绵绵，绵绵在 target 端，故 flipped 应自动变为 True (dir=t2s)
        g["links"][1]["phases"][0] = {
            "label": "单恋",
            "kind": "love",
            "flipped": False,
            "evidence": "绵绵在车站等杭景舟回信",
            "tags": [{"dim": "bond", "label": "单恋", "dir": "s2t"}],
        }
        ledger = {
            "pairs": [
                {
                    "pair_id": "P001",
                    "node_a": "夏绵绵",
                    "node_b": "绵绵",
                    "keep_id": "夏绵绵",
                    "drop_id": "绵绵",
                    "confidence": 0.96,
                    "manual_override": None,
                    "effective_action": "merge",
                }
            ]
        }
        merged = apply_alias_merges(g, ledger)
        self.assertEqual(len(merged["links"]), 1)
        lk = merged["links"][0]
        self.assertEqual((lk["source"], lk["target"]), ("杭景舟", "夏绵绵"))
        # 第 0 幕反向端点补偿验证
        self.assertTrue(lk["phases"][0]["flipped"])
        self.assertEqual(lk["phases"][0]["tags"][0]["dir"], "t2s")
        # 第 1 幕双边合并：evidence 必须保留其中一条完整原句，绝不把两句拼在一起
        ev1 = lk["phases"][1]["evidence"]
        self.assertIn(
            ev1,
            {"夏绵绵把告白信递给杭景舟", "绵绵帮杭景舟整理河湾站的清单"},
        )

    # 4. 小名半途停用断档 vs 真实角色死亡的 dead_at 保护
    def test_dead_at_alias_retirement_vs_real_death(self) -> None:
        g = _make_base_graph()
        # 绵绵 dead_at=2（因为第2幕起改称夏绵绵），夏绵绵 dead_at=5 且第3、4幕仍有活跃 stage_bio
        merged, _ = run_alias_normalization_pipeline(
            g, raw_text="夏绵绵笑道：“二哥好。”", llm_call=None
        )
        qiao = next(n for n in merged["nodes"] if n["id"] == "夏绵绵")
        self.assertEqual(qiao["start"], 0)
        self.assertEqual(qiao["dead_at"], 5)
        self.assertIn("绵绵", qiao["aliases"])
        self.assertIn("小绵", qiao["aliases"])

    # 5. 人工否决后零模型调用毫秒级重放（且无传递粘连）
    def test_manual_veto_replay_zero_llm(self) -> None:
        g = _make_base_graph()
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            merged_1, _ = run_alias_normalization_pipeline(
                g, raw_text="夏绵绵在河湾站算账。", output_dir=out_dir, llm_call=None
            )
            self.assertEqual(len(merged_1["nodes"]), 4)  # 绵绵已并入夏绵绵

            # 人工打开 别名合并.json 否决该合并
            ledger_path = out_dir / "别名合并.json"
            ledger_data = json.loads(ledger_path.read_text(encoding="utf-8"))
            for p in ledger_data["pairs"]:
                if {p["node_a"], p["node_b"]} == {"夏绵绵", "绵绵"}:
                    p["manual_override"] = "veto"
            ledger_path.write_text(json.dumps(ledger_data, ensure_ascii=False, indent=2), encoding="utf-8")

            replayed = replay_alias_merges(
                out_dir / "graph.pre_merge.json",
                ledger_path,
                out_dir / "graph.json",
            )
            self.assertEqual(len(replayed["nodes"]), 5)  # 无需跑模型即刻拆回 5 个节点

    # 6. 传递推断严格拒绝“主角中心星型扩散”与“超 12 人大阵营”
    def test_transitive_reject_protagonist_hub_and_large_faction(self) -> None:
        g = _make_base_graph()
        # 移除绵绵干扰，构造 方知筠-杭景舟(主仆) + 夏绵绵-杭景舟(主仆)，即使两人共现 >=6 段，也绝不能经由主角杭景舟传递补边
        g["nodes"] = [n for n in g["nodes"] if n["id"] != "绵绵"]
        g["links"] = [
            {
                "source": "方知筠",
                "target": "杭景舟",
                "phases": [{"label": "主仆", "kind": "ally", "flipped": False, "evidence": "e"}] * 5,
            },
            {
                "source": "夏绵绵",
                "target": "杭景舟",
                "phases": [{"label": "主仆", "kind": "ally", "flipped": False, "evidence": "e"}] * 5,
            },
        ]
        co_text = "\n\n".join(["方知筠与夏绵绵在厅中品茗闲谈。"] * 7)
        idx = build_text_span_index(g["nodes"], raw_text=co_text)
        issues = check_graph_v3(g, idx=idx)
        trans_issues = [i for i in issues if i.code == "TRANS_SUGGEST"]
        self.assertEqual(len(trans_issues), 0)

    # 7. dead_at 早于活跃幕时必被一致性校验器检出
    def test_dead_before_active_phase_flagged(self) -> None:
        g = _make_base_graph()
        g["nodes"] = [n for n in g["nodes"] if n["id"] != "绵绵"]
        # 设夏绵绵 dead_at = 1，但在 stage=2 仍有活跃边
        for n in g["nodes"]:
            if n["id"] == "夏绵绵":
                n["dead_at"] = 1
        g["links"][0]["phases"][2] = {"label": "恋人", "kind": "love", "flipped": False, "evidence": "幽灵摘句"}
        problems, _ = check_graph(g)
        self.assertTrue(any("LIFE_POSTHUMOUS_EDGE" in p for p in problems))

    # 8. 全受控词表组合派生合规性：kind 100% 合法且 len(label) <= 8
    def test_v2_derivation_and_label_len_cap(self) -> None:
        for k_word in KIN_VOCAB:
            for s_word in SOCIAL_VOCAB:
                for b_word in BOND_VOCAB:
                    tags = normalize_phase_tags(
                        [
                            {"dim": "kin", "label": k_word, "dir": "s2t"},
                            {"dim": "social", "label": s_word, "dir": "t2s"},
                            {"dim": "bond", "label": b_word, "dir": "sym"},
                        ]
                    )
                    label, kind, flipped = derive_legacy_phase_fields(tags)
                    self.assertIn(kind, VALID_V2_KINDS - {"none"})
                    self.assertLessEqual(len(label), 8)
                    self.assertIsInstance(flipped, bool)

    # 9. 四节点复合修罗场检测：老师(姐) -> 女主 -> 学生(妹) + 姐-妹 + 三人共恋男主
    def test_compound_shura_field_detection(self) -> None:
        shura_graph = {
            "schema_version": 3,
            "book_title": "修罗场测试书",
            "protagonist_name": "男主",
            "stage_names": ["初入学院", "风波乍起"],
            "nodes": [
                {"id": "男主", "short_name": "男主", "aliases": [], "faction": "书院", "tier": 1, "weight": 10, "start": 0, "dead_at": 2, "role": "男主", "stage_bio": ["a", "b"]},
                {"id": "核心女主", "short_name": "女主", "aliases": [], "faction": "书院", "tier": 1, "weight": 9, "start": 0, "dead_at": 2, "role": "导师助教", "stage_bio": ["a", "b"]},
                {"id": "老师姐", "short_name": "老师", "aliases": [], "faction": "书院", "tier": 2, "weight": 8, "start": 0, "dead_at": 2, "role": "书院首席导师", "stage_bio": ["a", "b"]},
                {"id": "学生妹", "short_name": "学妹", "aliases": [], "faction": "书院", "tier": 2, "weight": 8, "start": 0, "dead_at": 2, "role": "核心女主之徒", "stage_bio": ["a", "b"]},
            ],
            "links": [
                {
                    "source": "男主", "target": "核心女主",
                    "phases": [
                        {"label": "恋人", "kind": "love", "flipped": False, "evidence": "e1", "tags": [{"dim": "bond", "label": "恋人", "dir": "sym"}]},
                        {"label": "恋人", "kind": "love", "flipped": False, "evidence": "e1", "tags": [{"dim": "bond", "label": "恋人", "dir": "sym"}]},
                    ],
                },
                {
                    "source": "男主", "target": "老师姐",
                    "phases": [
                        {"label": "", "kind": "none", "flipped": False, "evidence": ""},
                        {"label": "师生·恋人", "kind": "love", "flipped": True, "evidence": "e2", "tags": [{"dim": "social", "label": "师生", "dir": "t2s"}, {"dim": "bond", "label": "恋人", "dir": "sym"}]},
                    ],
                },
                {
                    "source": "男主", "target": "学生妹",
                    "phases": [
                        {"label": "", "kind": "none", "flipped": False, "evidence": ""},
                        {"label": "恋人", "kind": "love", "flipped": False, "evidence": "e3", "tags": [{"dim": "bond", "label": "恋人", "dir": "sym"}]},
                    ],
                },
                {
                    "source": "老师姐", "target": "核心女主",
                    "phases": [
                        {"label": "师生", "kind": "ally", "flipped": False, "evidence": "e4", "tags": [{"dim": "social", "label": "师生", "dir": "s2t"}]},
                        {"label": "师生", "kind": "ally", "flipped": False, "evidence": "e4", "tags": [{"dim": "social", "label": "师生", "dir": "s2t"}]},
                    ],
                },
                {
                    "source": "核心女主", "target": "学生妹",
                    "phases": [
                        {"label": "师生", "kind": "ally", "flipped": False, "evidence": "e5", "tags": [{"dim": "social", "label": "师生", "dir": "s2t"}]},
                        {"label": "师生", "kind": "ally", "flipped": False, "evidence": "e5", "tags": [{"dim": "social", "label": "师生", "dir": "s2t"}]},
                    ],
                },
                {
                    "source": "老师姐", "target": "学生妹",
                    "phases": [
                        {"label": "姐妹", "kind": "clan", "flipped": False, "evidence": "e6", "tags": [{"dim": "kin", "label": "姐妹", "dir": "s2t"}]},
                        {"label": "", "kind": "none", "flipped": False, "evidence": ""},  # 测试先天持久血缘自动延续至第 1 幕修罗场
                    ],
                },
            ],
        }
        sfs = annotate_tensions_and_mine_shura(shura_graph)
        self.assertEqual(len(sfs), 1)
        sf = sfs[0]
        self.assertEqual(sf["stage"], 1)
        self.assertEqual(sf["hub"], "男主")
        self.assertEqual(set(sf["rivals"]), {"核心女主", "老师姐", "学生妹"})
        self.assertIn("kin_sisters", sf["archetypes"])
        self.assertIn("hierarchy_chain", sf["archetypes"])
        self.assertEqual(sf["intensity"], 5)
        # 验证男主与老师姐的单边师生恋也被标上了 taboo 背德张力
        link_teacher = next(lk for lk in shura_graph["links"] if lk["target"] == "老师姐")
        self.assertEqual(link_teacher["phases"][1]["tension"], "taboo")

    # 10. 原版无新字段 v2 JSON 无损直通与一键回退校验
    def test_v2_legacy_json_passthrough(self) -> None:
        v2_orig = _make_base_graph()
        v2_orig["nodes"] = [n for n in v2_orig["nodes"] if n["id"] != "绵绵"]
        v2_orig["links"] = [v2_orig["links"][0]]
        snapshot = copy.deepcopy(v2_orig)

        problems, warnings = check_graph(v2_orig)
        self.assertEqual(problems, [])
        self.assertEqual(v2_orig, snapshot)  # 校验器零副作用

        # 注入 v3 字段再 strip_v3_fields 后与原 v2 完全一致
        mutated = copy.deepcopy(v2_orig)
        annotate_tensions_and_mine_shura(mutated)
        rolled_back = strip_v3_fields(mutated)
        self.assertEqual(rolled_back, snapshot)

    # 11. 纯多角恋：两个恋人之间没有边，也要单独成卡，且不和结构化三角重复
    def test_polyamory_fallback_card(self) -> None:
        graph = {
            "schema_version": 3,
            "book_title": "多角恋测试书",
            "protagonist_name": "男主",
            "stage_names": ["初遇"],
            "nodes": [
                {"id": nid, "short_name": nid, "aliases": [], "faction": "书院",
                 "tier": 1, "weight": 8, "start": 0, "dead_at": 1,
                 "role": "学生", "stage_bio": ["a"]}
                for nid in ("男主", "甲", "乙", "丙")
            ],
            "links": [
                {"source": "男主", "target": "甲",
                 "phases": [{"label": "恋人", "kind": "love", "flipped": False,
                             "tags": [{"dim": "bond", "label": "恋人", "dir": "sym"}]}]},
                {"source": "男主", "target": "乙",
                 "phases": [{"label": "恋人", "kind": "love", "flipped": False,
                             "tags": [{"dim": "bond", "label": "恋人", "dir": "sym"}]}]},
                {"source": "男主", "target": "丙",
                 "phases": [{"label": "恋人", "kind": "love", "flipped": False,
                             "tags": [{"dim": "bond", "label": "恋人", "dir": "sym"}]}]},
            ],
        }
        sfs = annotate_tensions_and_mine_shura(graph)
        self.assertEqual(len(sfs), 1)
        sf = sfs[0]
        self.assertEqual(sf["hub"], "男主")
        self.assertEqual(set(sf["rivals"]), {"甲", "乙", "丙"})
        self.assertEqual(sf["badge"], "多角恋")
        self.assertEqual(sf["cross_ties"], [])
        # 三条婚恋边上都应有 shura_ids，前端点卡片才能亮整片
        for lk in graph["links"]:
            self.assertIn(sf["id"], lk["phases"][0]["shura_ids"])


if __name__ == "__main__":
    unittest.main()
