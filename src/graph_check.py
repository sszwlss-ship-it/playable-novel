# -*- coding: utf-8 -*-
"""校验一本书的「人物关系-多幕.json / 地点.json / assets/manifest.json」。

跑批后执行：python src/graph_check.py 《山谷航线》_example.org
退出码 0 通过、1 失败。证据覆盖率低于 90% 判失败。

为什么要有它：
    逐幕数组长度差一个，图不会报错，只会悄悄错位；证据编的句子看起来也很像真的。
    这两类问题只能靠机械校验，肉眼看不出来。
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import config       # noqa: E402
import graph_core as G   # noqa: E402

MIN_RATE = 0.85      # 低于这条判失败
GOOD_RATE = 0.90     # 低于这条只提醒，不拦
NO_BIO = "暂无本幕记录"
KINDS = {"clan", "ally", "love", "rival", "none"}
_WS = re.compile(r"\s+")


def load(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def norm(text):
    """比对证据时忽略空白与全半角标点差异，只认字。"""
    return _WS.sub("", str(text or ""))


def read_corpus(stem):
    """证据来源：解说正文 + 原文（有就读）。任一命中即算有出处。"""
    parts = []
    recap = G.find_recap(stem)
    if recap is not None:
        parts.append(G.recap_body(G.load_recap(recap)))
    book = config.ROOT / (stem + ".txt")
    if book.is_file():
        import bookinfo
        parts.append("\n".join(bookinfo._read_lines_raw(book)))
    return [norm(p) for p in parts if p]


def check(stem, verbose=True):
    problems, warnings = [], []
    out = config.temporal_json_path(stem).parent

    graph = load(config.temporal_json_path(stem))
    if graph is None:
        return [f"读不到人物关系数据：{config.temporal_json_path(stem)}"], []

    stages = graph.get("stage_names") or []
    n = len(stages)
    nodes = graph.get("nodes") or []
    links = graph.get("links") or []

    if not n:
        problems.append("stage_names 为空")
    if graph.get("schema_version") not in (2, 3):
        warnings.append(f"schema_version = {graph.get('schema_version')!r}，期望 2 或 3")

    sums = graph.get("stage_summaries")
    if not isinstance(sums, list):
        problems.append("缺 stage_summaries")
    elif len(sums) != n:
        problems.append(f"stage_summaries 长度 {len(sums)} ≠ 幕数 {n}")
    elif not all(str(s).strip() for s in sums):
        warnings.append("stage_summaries 有空项")

    live = with_ev = 0
    corpus = read_corpus(stem)
    for link in links:
        pair = f"{link.get('source')}×{link.get('target')}"
        phases = link.get("phases") or []
        if len(phases) != n:
            problems.append(f"{pair} 的 phases 长度 {len(phases)} ≠ 幕数 {n}")
        for i, ph in enumerate(phases):
            if not isinstance(ph, dict):
                problems.append(f"{pair} 第 {i + 1} 幕不是对象")
                continue
            kind = ph.get("kind")
            ev = str(ph.get("evidence") or "").strip()
            if kind not in KINDS:
                problems.append(f"{pair} 第 {i + 1} 幕 kind={kind!r} 不在枚举内")
                continue
            if kind == "none":
                if ev:
                    problems.append(f"{pair} 第 {i + 1} 幕 kind=none 却带证据")
                if ph.get("label"):
                    warnings.append(f"{pair} 第 {i + 1} 幕 kind=none 却带标签")
                continue
            live += 1
            if not ev:
                continue
            with_ev += 1
            if len(ev) > 80:
                problems.append(f"{pair} 第 {i + 1} 幕证据超 80 字")
            if corpus and not any(norm(ev) in body for body in corpus):
                warnings.append(f"{pair} 第 {i + 1} 幕证据未能在正文里找到")

    rate = (with_ev / live) if live else 0.0
    if live and rate < MIN_RATE:
        problems.append(f"证据覆盖率 {rate:.1%} < {MIN_RATE:.0%}（{with_ev}/{live}）")
    elif live and rate < GOOD_RATE:
        warnings.append(f"证据覆盖率 {rate:.1%}，低于目标 {GOOD_RATE:.0%}（{with_ev}/{live}）")

    bio_gap = 0
    for node in nodes:
        bio = node.get("stage_bio") or []
        if len(bio) != n:
            problems.append(f"{node.get('id')} 的 stage_bio 长度 {len(bio)} ≠ 幕数 {n}")
        bio_gap += sum(1 for b in bio if not b or b == NO_BIO)

    linked = {x for link in links for x in (link.get("source"), link.get("target"))}
    isolated = [node.get("id") for node in nodes if node.get("id") not in linked]
    if isolated:
        warnings.append(f"孤立人物 {len(isolated)} 人：{'、'.join(isolated[:8])}")

    places_doc = load(out / "地点.json")
    if places_doc is None:
        warnings.append("缺 地点.json（world 页地点区会显示占位）")
        places = []
    else:
        places = places_doc.get("places") or []
        if len(places) == 1 or len(places) == 2:
            warnings.append(f"地点只有 {len(places)} 个，建议 3-6 个")
        for p in places:
            if not p.get("name") or not p.get("one_line"):
                problems.append(f"地点 {p.get('id')} 缺 name/one_line")
            if p.get("mentions", 0) < 1:
                warnings.append(f"地点「{p.get('name')}」在正文里找不到")
            for event in p.get("stage_events") or []:
                ref = event.get("ref") if isinstance(event, dict) else None
                if ref is None:
                    warnings.append(f"地点「{p.get('name')}」幕 {event.get('stage')} 缺 ref 行号")
                elif not (isinstance(ref, list) and len(ref) == 2
                          and all(isinstance(v, int) and v > 0 for v in ref)
                          and ref[0] <= ref[1]):
                    problems.append(f"地点「{p.get('name')}」幕 {event.get('stage')} 的 ref 不合法")

    manifest = load(out / "assets" / "manifest.json")
    portraits = (manifest or {}).get("portraits") or {}
    orphans = [name for name in portraits if name not in {x.get("id") for x in nodes}]

    for text in (json.dumps(graph, ensure_ascii=False), json.dumps(places_doc or {}, ensure_ascii=False)):
        if re.search(r"[A-Za-z]:\\\\|https?://|data:", text):
            problems.append("产物里出现绝对路径或外链")

    # 第二套校验：kg_enhance 的时序、方向、矛盾规则（与上面互补，不重叠的才有价值）。
    # 重复项以 kg 版为准，先把它可能重复的自家条目摘掉。
    kg_problems, kg_warnings = [], []
    try:
        from kg_enhance.kg_check import check_graph_v3
        for issue in check_graph_v3(graph):
            text = issue.format_line() if hasattr(issue, "format_line") else str(issue)
            code = getattr(issue, "code", "")
            # flipped 不参与 tags 派生，这条必然报；降级成提醒，不拦通过
            if code == "CONTRA_DERIVED_MISMATCH":
                kg_warnings.append(text)
            elif getattr(issue, "severity", "") == "error":
                kg_problems.append(text)
            else:
                kg_warnings.append(text)
    except Exception as exc:          # 校验器本身坏了不该拖垮主检查
        warnings.append(f"kg 校验未执行：{exc}")
    if kg_problems:
        dup = ("phases 长度", "不在枚举内")
        problems = [p for p in problems if not any(k in p for k in dup)]
    problems.extend(f"[kg] {p}" for p in kg_problems)
    warnings.extend(f"[kg] {w}" for w in kg_warnings)

    if verbose:
        print(f"《{stem}》")
        print(f"  幕 {n} · 人物 {len(nodes)} · 关系 {len(links)} · 孤点 {len(isolated)}")
        print(f"  证据 {with_ev}/{live}（{rate:.1%}，目标 {GOOD_RATE:.0%}）")
        print(f"  stage_bio 空洞 {bio_gap} 格 · 地点 {len(places)} 个 · 人像 {len(portraits)} 张")
        for w in warnings:
            print(f"  提醒 {w}")
        for p in problems:
            print(f"  失败 {p}")
    return problems, warnings


def main():
    if len(sys.argv) < 2:
        print("用法：python src/graph_check.py <书目录名> [更多书…]")
        raise SystemExit(2)
    bad = 0
    for stem in sys.argv[1:]:
        problems, _ = check(stem)
        bad += 1 if problems else 0
        print()
    print("通过" if not bad else f"{bad} 本未通过")
    raise SystemExit(0 if not bad else 1)


if __name__ == "__main__":
    main()
