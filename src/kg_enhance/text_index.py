#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
3MB 级小说原文单遍最长优先跨度扫描器（纯 Python 3.11 标准库）。
核心作用：
1. 最长词优先非重叠匹配：确保原文出现“夏绵绵笑道”时只命中“夏绵绵”，绝不拆出子串“绵绵”造成伪同句共现。
2. 统计任意两节点的不重叠同段共现、同句共现、主宾交互句频次（如“方知筠对方知芮道”）、以及本名揭示句。
3. 为灰区候选对提取 <=90 字的紧凑原文上下文摘句，供单槽 12B 模型极速裁决。
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SENT_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")

# 同句独立双人交互连接模式（如：A与B、A和B、A对B道、A看着B、A向B行礼）
INTERACT_GAP_RE = re.compile(
    r"^(?:与|和|同|跟|、|及|以及|对|向|朝|冲|问|看着|望着|瞪了|瞪着|拉着|挽着|扶着|瞅着|瞥了|笑道|喝道|怒道|忙对|却对|便对|转向)"
)

# 本名/小名/字号揭示模式（如：夏绵绵，小名绵绵 / 绵绵本名夏绵绵）
ALIAS_REVEAL_GAP_RE = re.compile(
    r"(?:本名|原名|大名|全名|真名|闺名|小名|乳名|字|号|绰号|外号|人称|正是|便是|乃是|即是|实乃)"
)

# 泛化头衔不参与“单词唯一绑定”，防止把所有“大小姐”都记到同一个人头上放大伪共现
GENERIC_SURFACE_TERMS: frozenset[str] = frozenset(
    {"大小姐", "二小姐", "三小姐", "小姐", "公子", "少爷", "老爷", "夫人", "大人", "师父", "掌门", "皇上", "娘娘", "将军"}
)


def make_pair_key(u: str, v: str) -> tuple[str, str]:
    return (u, v) if u < v else (v, u)


@dataclass(slots=True)
class TextSpanIndex:
    paragraphs: list[str]
    node_paras: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    pair_cooccur_paras: dict[tuple[str, str], set[int]] = field(default_factory=lambda: defaultdict(set))
    disjoint_sent_cooccur: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    interact_hits: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    alias_reveal_hits: dict[tuple[str, str], str] = field(default_factory=dict)
    pair_snippets: dict[tuple[str, str], list[str]] = field(default_factory=lambda: defaultdict(list))
    solo_snippets: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))

    def para_cooccur_count(self, u: str, v: str) -> int:
        if u == v:
            return len(self.node_paras.get(u, set()))
        return len(self.pair_cooccur_paras.get(make_pair_key(u, v), set()))

    def sent_cooccur_count(self, u: str, v: str) -> int:
        if u == v:
            return 0
        return self.disjoint_sent_cooccur.get(make_pair_key(u, v), 0)

    def interact_count(self, u: str, v: str) -> int:
        if u == v:
            return 0
        return self.interact_hits.get(make_pair_key(u, v), 0)

    def get_judge_snippets(self, u: str, v: str, max_items: int = 3) -> list[str]:
        pkey = make_pair_key(u, v)
        out: list[str] = []
        if pkey in self.alias_reveal_hits:
            out.append(f"[揭示句] {self.alias_reveal_hits[pkey]}")
        for s in self.pair_snippets.get(pkey, []):
            if len(out) < max_items:
                out.append(f"[同场句] {s}")
        for s in self.solo_snippets.get(u, [])[:1]:
            if len(out) < max_items:
                out.append(f"[{u}语境] {s}")
        for s in self.solo_snippets.get(v, [])[:1]:
            if len(out) < max_items:
                out.append(f"[{v}语境] {s}")
        return out


def collect_node_surface_forms(node: dict[str, Any]) -> set[str]:
    forms: set[str] = set()
    for candidate in (node.get("id", ""), node.get("short_name", ""), *node.get("aliases", [])):
        if isinstance(candidate, str):
            clean = candidate.strip()
            if len(clean) >= 2:
                forms.add(clean)
    return forms


def build_text_span_index(
    nodes: list[dict[str, Any]],
    novel_path: Path | None = None,
    raw_text: str | None = None,
) -> TextSpanIndex:
    """
    对整本小说做单遍最长词优先扫描。
    传入 novel_path 或直接传入 raw_text 字符串均可（方便单元测试零磁盘开销调用）。
    """
    if raw_text is None:
        if novel_path:
            # 本项目有三本书是 GB18030；写死 utf-8 会静默读出乱码，共现统计全错。
            import bookinfo
            raw_text = "\n".join(bookinfo._read_lines_raw(Path(novel_path)))
        else:
            raw_text = ""

    paragraphs = [p.strip() for p in raw_text.splitlines() if p.strip()]
    idx = TextSpanIndex(paragraphs=paragraphs)
    if not nodes or not paragraphs:
        return idx

    term_to_nodes: dict[str, list[str]] = defaultdict(list)
    for node in nodes:
        nid = node["id"]
        for form in collect_node_surface_forms(node):
            if form in GENERIC_SURFACE_TERMS and form != nid:
                continue
            if nid not in term_to_nodes[form]:
                term_to_nodes[form].append(nid)

    if not term_to_nodes:
        return idx

    # 按字符长度严格降序编译正则分支，确保最长表面词优先吞噬，杜绝子串伪共现
    sorted_terms = sorted(term_to_nodes.keys(), key=lambda s: (-len(s), s))
    master_re = re.compile("|".join(re.escape(t) for t in sorted_terms))

    for p_idx, para in enumerate(paragraphs):
        para_distinct_spans: list[tuple[int, int, str]] = list(
            (m.start(), m.end(), m.group(0)) for m in master_re.finditer(para)
        )
        if not para_distinct_spans:
            continue

        # 记录段落级不重叠出现：只有当两个不同跨度分别命中 u 和 v 时才算同段共现
        para_span_nodes: list[list[str]] = [term_to_nodes[term] for _, _, term in para_distinct_spans]
        for span_nids in para_span_nodes:
            for nid in span_nids:
                idx.node_paras[nid].add(p_idx)

        n_spans = len(para_distinct_spans)
        if n_spans >= 2:
            # 同一段落内来自不同位置跨度 i != j 的节点才构成真实同段共现
            seen_para_pairs: set[tuple[str, str]] = set()
            for i in range(n_spans):
                for j in range(i + 1, n_spans):
                    for u in para_span_nodes[i]:
                        for v in para_span_nodes[j]:
                            if u != v:
                                seen_para_pairs.add(make_pair_key(u, v))
            for pkey in seen_para_pairs:
                idx.pair_cooccur_paras[pkey].add(p_idx)

        # 句子级精细扫描（主宾交互判定 + 摘句采集）
        for sent in SENT_SPLIT_RE.split(para):
            sent = sent.strip()
            if len(sent) < 2:
                continue
            s_matches = [(m.start(), m.end(), m.group(0)) for m in master_re.finditer(sent)]
            if not s_matches:
                continue

            if len(s_matches) == 1:
                _, _, term = s_matches[0]
                for nid in term_to_nodes[term]:
                    if len(idx.solo_snippets[nid]) < 2 and 8 <= len(sent) <= 85:
                        idx.solo_snippets[nid].append(sent)
                continue

            counted_sent_pairs: set[tuple[str, str]] = set()
            counted_interact_pairs: set[tuple[str, str]] = set()

            for i in range(len(s_matches)):
                _, end_i, term_i = s_matches[i]
                for nid in term_to_nodes[term_i]:
                    if len(idx.solo_snippets[nid]) < 2 and 8 <= len(sent) <= 85:
                        idx.solo_snippets[nid].append(sent)

                for j in range(i + 1, len(s_matches)):
                    start_j, _, term_j = s_matches[j]
                    gap = sent[end_i:start_j].strip(" ，,：:“”\"'")

                    is_reveal = len(gap) <= 12 and bool(ALIAS_REVEAL_GAP_RE.search(gap))
                    is_interact = not is_reveal and len(gap) <= 16 and bool(INTERACT_GAP_RE.search(gap))

                    for u in term_to_nodes[term_i]:
                        for v in term_to_nodes[term_j]:
                            if u == v:
                                continue
                            pkey = make_pair_key(u, v)
                            counted_sent_pairs.add(pkey)
                            if is_reveal and pkey not in idx.alias_reveal_hits:
                                idx.alias_reveal_hits[pkey] = sent[:90]
                            if is_interact:
                                counted_interact_pairs.add(pkey)
                            if len(idx.pair_snippets[pkey]) < 2:
                                snippet = sent[:90]
                                if snippet not in idx.pair_snippets[pkey]:
                                    idx.pair_snippets[pkey].append(snippet)

            for pkey in counted_sent_pairs:
                idx.disjoint_sent_cooccur[pkey] += 1
            for pkey in counted_interact_pairs:
                idx.interact_hits[pkey] += 1

    return idx
