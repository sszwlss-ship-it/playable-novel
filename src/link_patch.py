"""增量补查：在已有关系图上，按人物对回原文找证据，只加边、不重算名单。

为什么单独一个脚本：
    整本重跑会重算人物名单与幕结构（可能换一批人），而这里要回答的是
    「同样这 28 个人里，尤星湛和方知筠为什么没有边」。所以只做一件事：
    给定若干「解说里同框、当前无连线」的人物对，去原文抓共现窗口，让模型判一次。

跑法：
    python src/link_patch.py --book "输入/《河湾工坊》_example.org.txt"
    python src/link_patch.py --book ... --dry-run     # 只看候选对，不调模型
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bookinfo
import config
import graph_core as G
import panorama_temporal as P

WINDOW_HALF = 400       # 每段窗口左右各取多少字
WINDOW_TAKE = 3         # 每对给模型看几段
OCC_CAP = 1200          # 每个人最多扫多少处出现，防止主角把时间吃光
# 模型有时把 kind 直接写进 label（界面就显示「ally」），按类型换成中文。
KIND_LABEL = {"clan": "亲属", "ally": "同盟", "love": "情愫", "rival": "对立"}


def load_graph(stem):
    path = config.temporal_json_path(stem)
    return json.loads(path.read_text(encoding="utf-8")), path


def forms_of(graph):
    """人物 → 可用于检索的写法（≥2 字，单字姓会把所有人算进来）。"""
    out = {}
    for node in graph.get("nodes") or []:
        forms = {str(node.get("id") or "")}
        forms.update(a.strip() for a in (node.get("aliases") or [])
                     if isinstance(a, str) and a.strip())
        out[node["id"]] = sorted(f for f in forms if len(f) >= 2)
    return out


def find_pairs(source, forms, existing, min_hits, half=WINDOW_HALF):
    """原文里同框、但图里没有连线的人物对，按同框次数降序返回。"""
    ids = list(forms)
    occ = {}
    for name in ids:
        pos = []
        for form in forms[name]:
            start = 0
            while len(pos) < OCC_CAP:
                i = source.find(form, start)
                if i < 0:
                    break
                pos.append(i)
                start = i + 1
        occ[name] = sorted(pos)

    counts, spots = {}, {}
    for name in ids:
        for i in occ[name]:
            window = source[max(0, i - half):i + half]
            for other in ids:
                if other == name or frozenset((name, other)) in existing:
                    continue
                if not any(f in window for f in forms[other]):
                    continue
                key = tuple(sorted((name, other)))
                counts[key] = counts.get(key, 0) + 1
                spots.setdefault(key, []).append(max(0, i - half))

    pairs = []
    for key, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        if n < min_hits:
            continue
        picked = []
        for start in sorted(set(spots[key])):
            if all(abs(start - s) > half for s in picked):
                picked.append(start)
            if len(picked) >= WINDOW_TAKE:
                break
        pairs.append({"a": key[0], "b": key[1], "hits": n, "windows": picked})
    return pairs


def build_prompt(pairs, source, stages, names, half=WINDOW_HALF):
    lines = ["固定幕次（按顺序，下标 0 起）：" + " / ".join(stages),
             "标准人名：" + "、".join(sorted(names)), ""]
    for idx, pair in enumerate(pairs, 1):
        lines.append(f"【P{idx}】{pair['a']} × {pair['b']}（原文同框 {pair['hits']} 处）")
        for start in pair["windows"]:
            text = source[start:start + half * 2].replace("\n", " ").strip()
            lines.append("  " + text)
        lines.append("")
    return "\n".join(lines)


def forced_pairs(spec, source, forms, existing, take):
    """--pairs "A,B;C,D"：指定配对，不看同框阈值，只抓窗口。"""
    out = []
    for item in spec.split(";"):
        item = item.strip()
        if not item:
            continue
        a, _, b = item.replace("×", ",").partition(",")
        a, b = a.strip(), b.strip()
        if a not in forms or b not in forms or frozenset((a, b)) in existing:
            continue
        windows, hits = [], 0
        for name in (a, b):
            pos, start = [], 0
            while len(pos) < OCC_CAP:
                i = source.find(name, start)
                if i < 0:
                    break
                pos.append(i)
                start = i + 1
            for i in pos:
                window = source[max(0, i - WINDOW_HALF):i + WINDOW_HALF]
                if any(form in window for form in forms[b if name == a else a]):
                    hits += 1
                    start = max(0, i - WINDOW_HALF)
                    if all(abs(start - s) > WINDOW_HALF for s in windows):
                        windows.append(start)
        windows = sorted(windows)[:take]
        out.append({"a": a, "b": b, "hits": hits, "windows": windows})
    return out


def patch_graph(graph, source, pairs, batch=6, verbose=True):
    """对给定配对调模型补边。返回 (新图, 新增边)；不读写文件，跑批可直接调用。"""
    nodes = graph.get("nodes") or []
    stages = graph.get("stage_names") or P.DEFAULT_STAGES
    num = len(stages)
    existing = {frozenset((l["source"], l["target"])) for l in graph.get("links") or []}
    # 一个名字是另一个的子串（绵绵 / 夏绵绵）基本是同一人被拆成两个节点，
    # 送去判关系只会得到一条自环式的假边，单独列出来交给上游并名处理。
    alias_like = [p for p in pairs if p["a"] in p["b"] or p["b"] in p["a"]]
    pairs = [p for p in pairs if p not in alias_like]
    candidate = {frozenset((p["a"], p["b"])) for p in pairs}
    if verbose and alias_like:
        print("  疑似同一人被拆成两个节点（跳过）："
              + "、".join(f"{p['a']}×{p['b']}" for p in alias_like), flush=True)
    if not pairs:
        return graph, []

    by_form = {}
    for node in nodes:
        for form in [node["id"], *(node.get("aliases") or [])]:
            if isinstance(form, str) and form.strip():
                by_form[form.strip().casefold()] = node["id"]

    system = ("逐段读取小说原文片段，判断给出的每一对人物之间是否有明确关系。"
              "只能用本批配对的两个人名，不要引入名单外的人。"
              "组织名、同场、传闻、玩笑和被否认的身份不能单独作为关系证据。"
              "幕次固定按给出顺序，只在有事件支持的一幕写标签。只输出 JSON。\n"
              + P.TEMPORAL_LINK_HINT)

    added, seen = [], set()
    for start in range(0, len(pairs), batch):
        chunk = pairs[start:start + batch]
        user = build_prompt(chunk, source, stages, [n["id"] for n in nodes])
        found, _ = G._json_array_call(system, user, "links", P.LINK_ITEMS,
                                      max_tokens=8000, verbose=verbose,
                                      label=f"对补查 {start + 1}-{start + len(chunk)}")
        for link in found:
            if not isinstance(link, dict):
                continue
            s = by_form.get(str(link.get("source") or "").strip().casefold())
            t = by_form.get(str(link.get("target") or "").strip().casefold())
            if not s or not t or s == t:
                continue
            key = frozenset((s, t))
            if key not in candidate or key in existing or key in seen:
                continue
            phases = []
            for rp in (link.get("phases") or [])[:num]:
                rp = rp if isinstance(rp, dict) else {}
                label = str(rp.get("label") or "").strip()
                kind = P.phase_kind(label, rp.get("kind"), stages)
                if kind not in P.PHASE_KINDS:
                    kind = P.NONE_KIND
                if kind != P.NONE_KIND and label.casefold() in KIND_LABEL:
                    label = KIND_LABEL[kind]
                phases.append(P.make_phase(
                    label[:8] if kind != P.NONE_KIND else "",
                    kind,
                    bool(rp.get("flipped")) and kind != P.NONE_KIND, "", rp.get("tags")))
            phases += [dict(P.NONE_PHASE) for _ in range(num - len(phases))]
            if all(p["kind"] == P.NONE_KIND for p in phases):
                continue
            seen.add(key)
            added.append({"source": s, "target": t, "phases": phases})

    if not added:
        if verbose:
            print("  对补查：模型没判出新的明确关系", flush=True)
        return graph, []

    merged = P.sanitize_temporal(
        dict(graph, links=[*(graph.get("links") or []), *added]), max_nodes=len(nodes))
    merged = P.attach_evidence(merged, source, verbose=verbose)
    return merged, added


def patch(book, min_hits=5, max_pairs=16, batch=5, dry_run=False, verbose=True,
          pairs_spec="", take=WINDOW_TAKE):
    book = Path(book)
    stem = book.stem
    graph, path = load_graph(stem)
    forms = forms_of(graph)
    existing = {frozenset((l["source"], l["target"])) for l in graph.get("links") or []}

    source = "\n".join(bookinfo._read_lines_raw(book))
    if pairs_spec:
        pairs = forced_pairs(pairs_spec, source, forms, existing, take)
    else:
        pairs = find_pairs(source, forms, existing, min_hits)[:max_pairs]
    if verbose:
        print(f"候选对 {len(pairs)} 组（同框≥{min_hits}、当前无连线、上限 {max_pairs}）：")
        for p in pairs:
            print(f"  {p['a']} × {p['b']}  {p['hits']} 处")
    if dry_run or not pairs:
        return pairs, []

    merged, added = patch_graph(graph, source, pairs, batch, verbose)
    if not added:
        return pairs, []

    backup = path.with_name(path.name + "." + datetime.now().strftime("%H%M%S") + ".bak")
    backup.write_bytes(path.read_bytes())
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)

    if verbose:
        print(f"新增 {len(merged.get('links') or []) - len(graph.get('links') or [])} 条关系"
              f"（备份 {backup.name}）")
        for link in added:
            labels = "/".join(p["label"] for p in link["phases"] if p["label"])
            print(f"  {link['source']} × {link['target']}：{labels}")
    return pairs, added


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", required=True)
    ap.add_argument("--min-hits", type=int, default=5)
    ap.add_argument("--max-pairs", type=int, default=16)
    ap.add_argument("--batch", type=int, default=5)
    ap.add_argument("--take", type=int, default=WINDOW_TAKE)
    ap.add_argument("--pairs", default="", help='指定配对，如 "尤星湛,方知筠;方夫人,方知芮"')
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    patch(args.book, args.min_hits, args.max_pairs, args.batch, args.dry_run,
          pairs_spec=args.pairs, take=args.take)


if __name__ == "__main__":
    main()
