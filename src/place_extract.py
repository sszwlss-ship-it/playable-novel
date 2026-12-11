# -*- coding: utf-8 -*-
"""从解说稿定位地点，再回原文取事件，写 输出/<书名>/地点.json。

为什么单独一步：
    地点信息（哪、干什么用、哪幕出现）和人物关系不是一类东西，塞进
    人物关系-多幕.json 会让那个文件越来越难画。这里独立成一份，world 页直接读。

证据不交给模型：
    模型只给「地名 / 别名 / 一句话 / 出现在哪几幕」。事件出处按人物漏斗的
    第一二级走：解说片号 → plan.bounds 原文行窗口 ±1 段，ref 是真实行号；
    拿不到原文或 plan 才回退解说摘句，且不写 ref。

用法：
    python src/place_extract.py --book 输入/《河湾工坊》_example.org.txt
    python src/place_extract.py --book ... --dry-run     # 不调模型，只打印分块统计
    被 panorama_temporal.py 在出图后自动调用一次；单独跑也幂等覆盖。
"""
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import bookinfo       # noqa: E402
import config       # noqa: E402
import evidence_funnel   # noqa: E402
import graph_core as G   # noqa: E402

MIN_PLACES = 3
MAX_PLACES = 6
SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")
EVENT_MAX = 200
EVIDENCE_MAX = 200

PLACE_ITEMS = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "maxLength": 20},
        "aka": {"type": "array", "items": {"type": "string", "maxLength": 20}, "maxItems": 3},
        "one_line": {"type": "string", "maxLength": 40},
        "first_stage": {"type": "integer", "minimum": 0, "maximum": 5},
        "stages": {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 5},
                   "maxItems": 6},
    },
    "required": ["name", "one_line", "first_stage", "stages"],
    "additionalProperties": False,
}

SYSTEM = (
    "你从小说解说里挑出有戏的地点。只输出 JSON。\n"
    "1. 只收人物真正活动、且反复出现的地点；一次路过、泛指（如「街上」）不要。\n"
    "2. 3-6 个，按首次出场先后排序。\n"
    "3. name 用原文叫法（地名或建筑名，≤20 字），不要加书名或注释。\n"
    "4. aka 是原文里同一地点的其他叫法，最多 3 个；没有就给空数组。\n"
    "5. one_line 一句话说清这是哪、干什么用的（≤30 字）。\n"
    "6. first_stage 是它首次出现的幕下标（0 起）；stages 是出现过的全部幕下标。\n"
    "幕次以给出的 stage_names 顺序为准，不要自己编号。"
)


def split_sentences(text):
    out = []
    for m in SENTENCE_RE.finditer(text):
        s = m.group().strip()
        if len(s) >= 6:
            out.append((m.start(), s))
    return out


def stage_range(i, n, total):
    """把正文按幕等分，左右各放宽 10%，只用于定位摘句。"""
    lo = int(total * i / n * 0.9)
    hi = total if i == n - 1 else int(total * (i + 1) / n * 1.1)
    return lo, hi


def pick_quote(sentences, name, lo, hi):
    for pos, s in sentences:
        if lo <= pos <= hi and name in s:
            return s[:EVENT_MAX], s[:EVIDENCE_MAX]
    return "", ""


def _chunk_bounds(chunk, bounds):
    """片号 → plan 里的原文行范围；没有 plan 或片号越界返回 None。"""
    no = chunk.get("no")
    if bounds and isinstance(no, int) and 0 < no <= len(bounds):
        row = bounds[no - 1]
        if isinstance(row, (list, tuple)) and len(row) == 2:
            return int(row[0]), int(row[1])
    return None


def _original_windows(lines, names, start, end):
    """在原文行范围里找地名命中段，前后各带 1 段。行号 0 基。"""
    rows = []
    for index in range(max(0, start), min(len(lines), end)):
        text = lines[index].strip()
        if text:
            rows.append((index, text))
    take = set()
    for index, (_line, text) in enumerate(rows):
        if any(name in text for name in names if name):
            take.update({max(0, index - 1), index, min(len(rows) - 1, index + 1)})
    groups = []
    for index in sorted(take):
        line, text = rows[index]
        if groups and line <= groups[-1][1] + 2:
            groups[-1] = (groups[-1][0], line, groups[-1][2] + "\n" + text)
        else:
            groups.append((line, line, text))
    return groups


def _pick_sentence(text, names):
    for _pos, sentence in split_sentences(text):
        if any(name in sentence for name in names if name):
            return sentence
    return text.strip().splitlines()[0] if text.strip() else ""


def _events_from_original(lines, names, plan, chunks, n):
    """二级+三级：只在 plan bounds 内取原文窗口，每幕选命中最多的一段。

    关系图没有「幕 → 原文行号」映射，幕归属按窗口起始行在全书中的位置近似；
    ref 是精确行号，不会伪造。
    """
    bounds = plan.get("bounds") if plan else None
    total = max(1, len(lines))
    best = {}
    for no in sorted(chunks):
        span = _chunk_bounds(chunks[no], bounds)
        if span is None:
            continue
        start, end = span
        for first, last, text in _original_windows(lines, names, start, end):
            stage = min(n - 1, max(0, int(first * n / total)))
            score = sum(text.count(name) for name in names if name)
            current = best.get(stage)
            if current is None or score > current[0]:
                best[stage] = (score, first, last, text)
    events = []
    for stage in sorted(best):
        _score, first, last, text = best[stage]
        excerpt = _pick_sentence(text, names)[:EVENT_MAX]
        if not excerpt:
            continue
        events.append({"stage": stage, "text": excerpt, "evidence": excerpt,
                       "ref": [first + 1, last + 1]})
    return events


def _events_from_recap(body, name, stages_list, n):
    """没有原文/plan 时的旧路径：从解说正文按幕等分摘句，不写 ref。"""
    total = len(body)
    sentences = split_sentences(body)
    events = []
    for si in stages_list:
        lo, hi = stage_range(si, n, total)
        text, evidence = pick_quote(sentences, name, lo, hi)
        if not text:
            text, evidence = pick_quote(sentences, name, 0, total)
        if text:
            events.append({"stage": si, "text": text, "evidence": evidence})
    return events


def build_places(raw_places, body, stages, lines=None, plan=None, chunks=None):
    n = max(1, len(stages))
    has_plan = bool(lines and plan and plan.get("source") == "plan"
                    and plan.get("bounds") and chunks)
    places, seen = [], set()
    for rp in raw_places:
        if not isinstance(rp, dict):
            continue
        name = str(rp.get("name") or "").strip()[:20]
        if not name or name in seen:
            continue
        seen.add(name)
        first = rp.get("first_stage")
        first = first if isinstance(first, int) else 0
        first = max(0, min(n - 1, first))
        stages_list = sorted({s for s in (rp.get("stages") or [])
                              if isinstance(s, int) and 0 <= s < n} | {first})
        aka = [str(item).strip()[:20] for item in (rp.get("aka") or [])
               if isinstance(item, str) and str(item).strip()]
        names = list(dict.fromkeys([name, *aka]))
        mentions = (sum(line.count(item) for line in lines for item in names)
                    if lines else body.count(name))
        if not mentions:
            continue
        if has_plan:
            events = _events_from_original(lines, names, plan, chunks, n)
            if events:
                stages_list = sorted(set(stages_list) | {row["stage"] for row in events})
                first = min(stages_list)
        else:
            events = _events_from_recap(body, name, stages_list, n)
        places.append({
            "id": "p%02d" % (len(places) + 1),
            "name": name,
            "aka": aka,
            "one_line": str(rp.get("one_line") or "").strip()[:40],
            "first_stage": first,
            "stages": stages_list,
            "mentions": mentions,
            "stage_events": events,
            "image": "",
        })
        if len(places) >= MAX_PLACES:
            break
    return places


def sample_body(body, limit=24000):
    """地点只需要「全书有哪些地方」，不需要逐句读。整本喂模型光 prefill 就要几分钟，
    20MB 的书更夸张，所以按段落抽样：开头多给一点（立世界），其余等距切窗。"""
    if len(body) <= limit:
        return body
    head = int(limit * 0.4)
    rest = limit - head
    tail = body[head:]
    win = 2000
    n_win = max(1, rest // win)
    step = max(1, len(tail) // n_win)
    picks = []
    for i in range(n_win):
        piece = tail[i * step:i * step + win].strip()
        if piece:
            picks.append(piece)
    return body[:head] + "\n\n…（中段略）…\n\n" + "\n\n…\n\n".join(picks)


def extract(stem, body, stages, verbose=True, book_path=None, recap_path=None):
    """调一次模型拿地点，再确定性补出处，写盘。返回写出的路径。

    模型只负责「有哪些地点、属于哪几幕」。事件出处走三级漏斗的定位方式：
    解说片号 → plan.bounds 原文行窗口 ±1 段，ref 一定落在该片真实行范围内。
    拿不到原文或 plan 时回退解说摘句，且不写 ref（不伪造行号）。
    """
    if not stages:
        stages = ["全书"]
    recap = Path(recap_path) if recap_path else G.find_recap(stem)
    book = Path(book_path) if book_path else (config.ROOT / f"{stem}.txt")
    plan, chunks, lines = {}, {}, None
    if recap and recap.is_file():
        plan = evidence_funnel.load_plan(stem, recap)
        try:
            chunks, _order = evidence_funnel.parse_recap(recap)
        except (OSError, ValueError):
            chunks = {}
    if book.is_file():
        lines = bookinfo._read_lines_raw(book)
    user = ("固定幕次（按顺序，下标 0 起）：" + " / ".join(stages) + "\n\n"
            "以下是这部小说的剧情解说抽样（按时间顺序），请挑出有戏的地点：\n\n"
            + sample_body(body))
    raw, _ = G._json_array_call(SYSTEM, user, "places", PLACE_ITEMS,
                                max_tokens=2000, verbose=verbose, label="地点抽取")
    places = build_places(raw, body, stages, lines=lines, plan=plan, chunks=chunks)
    payload = {"schema_version": 1, "book_id": stem, "places": places}
    out = config.temporal_json_path(stem).parent / "地点.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if verbose:
        extra = "" if len(places) in (0,) or len(places) >= MIN_PLACES \
            else f"（少于 {MIN_PLACES} 个，world 页仍显示占位）"
        print(f"  地点 {len(places)} 个 -> {out}{extra}", flush=True)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--book", required=True, help="原文路径，用于推导书名与输出目录")
    ap.add_argument("--recap", default="", help="解说稿路径；默认 输出/<书名>/<书名>_解说.md")
    ap.add_argument("--dry-run", action="store_true", help="只打印正文与幕数，不调模型")
    args = ap.parse_args()

    book = Path(args.book)
    stem = book.stem
    recap = G.find_recap(stem, args.recap)
    if recap is None:
        raise SystemExit(f"找不到解说稿：{config.out_path(stem)}，先跑解说。")
    body = G.recap_body(G.load_recap(recap))
    data = json.loads(config.temporal_json_path(stem).read_text(encoding="utf-8"))
    stages = data.get("stage_names") or []
    if args.dry_run:
        print(f"正文 {len(body)} 字 · {len(stages)} 幕")
        for i, name in enumerate(stages):
            print(f"  {i} {name}")
        return
    extract(stem, body, stages, book_path=book, recap_path=recap)


if __name__ == "__main__":
    main()
