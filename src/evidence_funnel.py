# -*- coding: utf-8 -*-
"""人物抽取三级漏斗：解说定位片 → 原文挖段 → 句级取证。

规格见 `文档/人物设定页-数据与图片规范.md` §九，不允许跳级：

  01_片号.json   一级：从解说稿片头里找出这个人在哪几片
  02_窗口.json   二级：只在这些片对应的原文行范围里挖段，前后各带 1 段
  03_抽取.json   三级：只从窗口里抽 A 类字段，每条必须带行号和原文引句

为什么单独一个模块：
    `dossier_build` 原来只吃解说稿 2600 字，`visual_spec` 直接扫全文；
    两条路都没法回答“这条依据来自原文哪一行”。漏斗把中间产物落盘，
    抽错了能定位是哪一级错。

跑法：
    python src/evidence_funnel.py --book "输入/《河湾工坊》_example.org.txt" --character 简青萝 --no-llm
    python src/evidence_funnel.py --book "输入/《河湾工坊》_example.org.txt" --character 简青萝
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import bookinfo
import config
import graph_core as G

SCHEMA_VERSION = 1
MAX_WINDOW_CHARS = 15000          # 单角色单批窗口上限（规格 §9.2）
MIN_QUOTE_CHARS = 6               # 引句短于这个长度视为没有依据
RE_CHUNK = re.compile(r"^##\s*第\s*(\d+)\s*片（第\s*(\d+)\s*-\s*(\d+)\s*行[^）]*）", re.M)
RE_NORM = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]+")

SYSTEM = (
    "你是原文取证员。只根据给出的原文窗口，抽取目标人物的身份、外貌与衣装事实。\n"
    "衣装分四槽：outer 外衣、inner 内搭、underlayers 贴身衣物鞋袜、materials 面料纹理；"
    "原文没写就 null，不要把别人的衣服算给目标。\n"
    "【五条铁律】\n"
    "1. 每条必须给 `line`（单个整数行号，例如 36663，不要写 L36663-L36669）"
    "和 `quote`（原文连续片段，不得改写）。\n"
    "2. `value` 必须能由 `quote` 直接支撑；quote 里没有的物品、身份、外貌不要写进 value。\n"
    "3. 原文没写的字段给 null，严禁推断、补写、把常识当原文。\n"
    "4. 只抽目标人物。同场其他人的衣着、动作、外貌不要算到目标身上。\n"
    "5. 只输出 JSON，不要解释，不要 markdown；每项一句话，不要展开。"
)

FIELD_KEYS = ("aliases", "debut", "ageBone", "origin", "faceHair",
              "bodyPosture", "outer", "inner", "underlayers", "materials",
              "items", "quote", "variants")


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _norm(text):
    return "".join(RE_NORM.findall(text or ""))


def _safe_name(name):
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or "未命名"


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def book_dir(book):
    """书 ID：传原文路径时取文件名，传书 ID 时原样使用。"""
    path = Path(book)
    if path.suffix.lower() == ".txt" and path.is_file():
        return config.project_dir(path.stem)
    return config.project_dir(str(book))


def funnel_dir(book, character):
    return book_dir(book) / "抽取" / _safe_name(character)


def parse_recap(recap_path):
    """读出解说稿的片号、正文和片头行号。重复片号保留第一次。"""
    text = Path(recap_path).read_text(encoding="utf-8")
    chunks, order = {}, []
    matches = list(RE_CHUNK.finditer(text))
    for index, match in enumerate(matches):
        no = int(match.group(1))
        if no in chunks:
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        chunks[no] = {
            "no": no,
            "headerStart": int(match.group(2)),
            "headerEnd": int(match.group(3)),
            "text": text[match.end():end],
        }
        order.append(no)
    return chunks, order


def load_plan(book, recap_path):
    """片界以 plan.json 为唯一真相；找不到时退回片头行号。"""
    plan_path = Path(str(recap_path) + ".plan.json")
    if plan_path.is_file():
        try:
            data = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        bounds = data.get("bounds")
        if isinstance(bounds, list) and bounds and all(
                isinstance(row, list) and len(row) == 2 for row in bounds):
            return {"source": "plan", "path": str(plan_path), "bounds": bounds}
    return {"source": "header", "path": "", "bounds": None}


def locate_chunks(recap_path, names, plan):
    """一级：解说稿里提到目标的片号。"""
    chunks, order = parse_recap(recap_path)
    bounds = plan.get("bounds")
    rows = []
    for no in order:
        chunk = chunks[no]
        text = chunk["text"]
        hits = sum(text.count(name) for name in names if name)
        if not hits:
            continue
        if bounds and 0 < no <= len(bounds):
            start, end = bounds[no - 1]
        else:
            start, end = chunk["headerStart"] - 1, chunk["headerEnd"]
        rows.append({"no": no, "startLine": int(start) + 1, "endLine": int(end),
                     "mentions": hits, "headerStart": chunk["headerStart"],
                     "headerEnd": chunk["headerEnd"]})
    return rows


def _paragraphs(lines, start, end):
    """原文一行一段；空行只作分隔。返回 (起始行, 结束行, 文本)，行号 0 基。"""
    rows = []
    for index in range(max(0, start), min(len(lines), end)):
        text = lines[index].strip()
        if text:
            rows.append((index, index, text))
    return rows


def extract_windows(book_path, plan, chunks, names):
    """二级：只在命中片里挖段，每段前后各带 1 段。"""
    lines = bookinfo._read_lines_raw(book_path)
    bounds = plan.get("bounds")
    windows = []
    for chunk in chunks:
        no = chunk["no"]
        if bounds and 0 < no <= len(bounds):
            start, end = bounds[no - 1]
        else:
            start, end = chunk["headerStart"] - 1, chunk["headerEnd"]
        paragraphs = _paragraphs(lines, int(start), int(end))
        take = set()
        for index, (_first, _last, text) in enumerate(paragraphs):
            if any(name in text for name in names if name):
                take.update({max(0, index - 1), index, min(len(paragraphs) - 1, index + 1)})
        if not take:
            continue
        ordered = sorted(take)
        group = []
        for index in ordered:
            first, last, text = paragraphs[index]
            if group and first <= group[-1][1] + 2:
                group[-1] = (group[-1][0], last, group[-1][2] + "\n" + text)
            else:
                group.append((first, last, text))
        for first, last, text in group:
            windows.append({
                "id": f"w{len(windows) + 1}",
                "chunk": no,
                "startLine": first + 1,
                "endLine": last + 1,
                "names": [name for name in names if name and name in text],
                "text": text,
            })
    batches, current, size = [], [], 0
    for window in windows:
        if current and size + len(window["text"]) > MAX_WINDOW_CHARS:
            batches.append(current)
            current, size = [], 0
        current.append(window["id"])
        size += len(window["text"])
    if current:
        batches.append(current)
    return windows, batches


def _quote_ok(quote, corpus_norm):
    value = _norm(quote)
    if len(value) < MIN_QUOTE_CHARS:
        return False
    if value in corpus_norm:
        return True
    # 模型可能用省略号截断长句：允许滑窗命中
    span = max(MIN_QUOTE_CHARS, min(10, len(value)))
    return any(value[i:i + span] in corpus_norm
               for i in range(0, len(value) - span + 1, 2))


def _supported(value, quote, require_all=False):
    """value 至少要有原文片段出现在引句里；列表可要求每一项都出现。"""
    quote_norm = _norm(quote)

    def ok(item):
        text = " ".join(str(v) for v in item.values()) if isinstance(item, dict) else str(item)
        norm = _norm(text)
        grams = {norm[i:i + 2] for i in range(len(norm) - 1)}
        return bool(grams & {quote_norm[i:i + 2] for i in range(len(quote_norm) - 1)})

    items = value if isinstance(value, list) else [value]
    checks = [ok(item) for item in items]
    return bool(checks) and (all(checks) if require_all else any(checks))


def _line_of(value):
    """模型偶尔把窗口范围写进行号：取第一个整数，仍按整数校验。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        match = re.search(r"\d+", value)
        return int(match.group()) if match else None
    return None


def _check_entry(entry, allowed, corpus_norm, *, require_all=False):
    """校验一条 {value,line,quote}。行号不在集合里就丢弃。"""
    if entry is None:
        return None, ""
    if not isinstance(entry, dict):
        return None, "shape"
    value = entry.get("value")
    if value in (None, "", [], {}):
        return None, ""
    line, quote = _line_of(entry.get("line")), str(entry.get("quote") or "").strip()
    if line is None or line not in allowed:
        return None, "line"
    if not _quote_ok(quote, corpus_norm):
        return None, "quote"
    if not _supported(value, quote, require_all):
        return None, "unsupported"
    return {"value": value, "line": line, "quote": quote}, ""


def validate_payload(payload, windows):
    """三级：逐字段做行号归属与引文回查，不合格的丢弃并计数。"""
    allowed = {line for window in windows for line in range(window["startLine"], window["endLine"] + 1)}
    corpus_norm = _norm("\n".join(window["text"] for window in windows))
    fields, dropped = {}, []
    for key in FIELD_KEYS[:-1]:
        cleaned, reason = _check_entry(payload.get(key), allowed, corpus_norm,
                                       require_all=(key == "items"))
        fields[key] = cleaned
        if reason:
            entry = payload.get(key) if isinstance(payload.get(key), dict) else {}
            dropped.append({"field": key, "reason": reason,
                            "line": entry.get("line"), "quote": str(entry.get("quote") or "")[:120]})
    variants, raw = [], payload.get("variants")
    for index, entry in enumerate(raw if isinstance(raw, list) else []):
        if isinstance(entry, dict) and not entry.get("value"):
            value = {key: entry.get(key) for key in ("name", "desc") if entry.get(key)}
            if value:
                entry = dict(entry, value=value)
        cleaned, reason = _check_entry(entry, allowed, corpus_norm)
        if cleaned:
            variants.append(cleaned)
        else:
            dropped.append({"field": f"variants[{index}]", "reason": reason,
                            "line": entry.get("line") if isinstance(entry, dict) else None,
                            "quote": str(entry.get("quote") or "")[:120] if isinstance(entry, dict) else ""})
    fields["variants"] = variants[:3] or None
    filled = sum(1 for key in FIELD_KEYS if fields.get(key))
    return fields, {"expected": len(FIELD_KEYS), "filled": filled,
                    "dropped": dropped, "droppedCount": len(dropped)}


def _schema_text():
    return (
        '{\n'
        '  "aliases": {"value": ["别名"], "line": 123, "quote": "原文原句"},\n'
        '  "debut": {"value": "首次登场", "line": 123, "quote": "原文原句"},\n'
        '  "ageBone": {"value": "年龄与骨相", "line": 123, "quote": "原文原句"},\n'
        '  "origin": {"value": "身份来历", "line": 123, "quote": "原文原句"},\n'
        '  "faceHair": {"value": "脸型发型", "line": 123, "quote": "原文原句"},\n'
        '  "bodyPosture": {"value": "身段体态", "line": 123, "quote": "原文原句"},\n'
        '  "outer": {"value": "外衣单品", "line": 123, "quote": "原文原句"},\n'
        '  "inner": {"value": "内搭上衣", "line": 123, "quote": "原文原句"},\n'
        '  "underlayers": {"value": "贴身衣物鞋袜", "line": 123, "quote": "原文原句"},\n'
        '  "materials": {"value": "面料纹理", "line": 123, "quote": "原文原句"},\n'
        '  "items": {"value": ["随身物"], "line": 123, "quote": "原文原句"},\n'
        '  "quote": {"value": "代表台词", "line": 123, "quote": "原文原句"},\n'
        '  "variants": [{"name": "造型名", "desc": "造型描述", "line": 123, "quote": "原文原句"}]\n'
        '}\n'
        '没有依据的字段直接给 null。'
    )


def build_messages(character, names, windows):
    lines = [f"目标人物：{character}（别名：{'、'.join(names) or '无'}）", "【原文窗口】"]
    for window in windows:
        lines.append(f"[L{window['startLine']}-L{window['endLine']}]")
        lines.append(window["text"])
    lines += ["", "只输出 JSON，结构如下：", _schema_text()]
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": "\n".join(lines)}]


def _merge_fields(base, incoming):
    for key in FIELD_KEYS:
        if not base.get(key) and incoming.get(key):
            base[key] = incoming[key]


def extract_fields(character, names, windows, batches, base, model):
    """三级：逐批调用模型，先出现且通过校验的字段优先。"""
    by_id = {window["id"]: window for window in windows}
    merged = {key: None for key in FIELD_KEYS}
    coverage = {"expected": len(FIELD_KEYS), "filled": 0, "dropped": [], "droppedCount": 0,
                "errors": [], "batches": len(batches)}
    for number, batch in enumerate(batches, 1):
        part = [by_id[wid] for wid in batch]
        try:
            text, _sec, finish = G.call(base, model, build_messages(character, names, part),
                                        max_tokens=5200, retries=2)
            try:
                payload = G.parse_json_reply(text)
            except Exception:                                # noqa: BLE001
                payload = G.salvage_json(text)
            if not isinstance(payload, dict):
                raise ValueError(f"没有返回可解析的 JSON（finish={finish}）")
        except Exception as error:                           # noqa: BLE001
            coverage["errors"].append({"batch": number, "reason": str(error)[:200]})
            continue
        fields, part_coverage = validate_payload(payload, part)
        _merge_fields(merged, fields)
        coverage["dropped"].extend(part_coverage["dropped"])
        coverage["droppedCount"] += part_coverage["droppedCount"]
    coverage["filled"] = sum(1 for key in FIELD_KEYS if merged.get(key))
    return merged, coverage


def graph_aliases(stem, character):
    """从人物关系图里补别名；没有关系图就只用主名。"""
    try:
        data = json.loads(config.temporal_json_path(stem).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    for node in data.get("nodes") or []:
        if isinstance(node, dict) and node.get("id") == character:
            return [alias for alias in node.get("aliases") or [] if alias]
    return []


def run(book, character, *, aliases=None, recap_path=None, use_llm=True,
        base=None, model=None):
    book_path = Path(book)
    stem = book_path.stem
    recap_path = Path(recap_path) if recap_path else G.find_recap(stem)
    if not recap_path or not recap_path.exists():
        raise FileNotFoundError(f"找不到解说稿：{recap_path}")
    if aliases is None:
        aliases = graph_aliases(stem, character)
    names = [character] + [alias for alias in (aliases or []) if alias and alias != character]
    names = list(dict.fromkeys(names))
    plan = load_plan(book, recap_path)
    chunks = locate_chunks(recap_path, names, plan)
    if not chunks:
        raise ValueError(f"解说稿里没有找到 {character}，请检查别名")
    windows, batches = extract_windows(book_path, plan, chunks, names)
    out_dir = funnel_dir(book, character)
    level1 = {"schema_version": SCHEMA_VERSION, "book": stem, "character": character,
              "aliases": names[1:], "chunks": chunks, "chunkCount": len(chunks),
              "plan": plan["source"], "built_at": _now()}
    level2 = {"schema_version": SCHEMA_VERSION, "book": stem, "character": character,
              "windows": windows, "windowCount": len(windows),
              "totalChars": sum(len(window["text"]) for window in windows),
              "batches": batches, "built_at": _now()}
    _write_json(out_dir / "01_片号.json", level1)
    _write_json(out_dir / "02_窗口.json", level2)
    if not use_llm:
        return {"chunks": len(chunks), "windows": len(windows), "fields": None}
    fields, coverage = extract_fields(character, names, windows, batches,
                                      base or config.BASE, model or config.MODEL_NAME)
    level3 = {"schema_version": SCHEMA_VERSION, "book": stem, "character": character,
              "aliases": names[1:], "fields": fields, "coverage": coverage,
              "windows": len(windows), "chars": level2["totalChars"],
              "source": {"book": str(book_path), "recap": str(recap_path), "plan": plan["source"]},
              "built_at": _now()}
    _write_json(out_dir / "03_抽取.json", level3)
    return {"chunks": len(chunks), "windows": len(windows), "fields": coverage}


def load_extraction(book, character):
    path = funnel_dir(book, character) / "03_抽取.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("fields") else {}


def format_for_prompt(data):
    """把 03 转成 dossier_build 可读的证据块；空字段不占位。"""
    rows = [f"【三级漏斗·原文取证】目标：{data.get('character', '')}"]
    for key in FIELD_KEYS:
        entry = (data.get("fields") or {}).get(key)
        if not entry:
            continue
        if key == "variants":
            for variant in entry if isinstance(entry, list) else []:
                if not isinstance(variant, dict):
                    continue
                value = variant.get("value")
                if isinstance(value, dict):
                    value = "；".join(f"{k}：{v}" for k, v in value.items() if v)
                rows.append(f"- 造型（第{variant.get('line')}行）：「{variant.get('quote')}」→ {value}")
            continue
        if isinstance(entry, list):          # 兼容旧格式
            rows.append(f"- {key}：" + "、".join(str(item) for item in entry))
            continue
        value = entry.get("value")
        if isinstance(value, list):
            value = "、".join(str(item) for item in value)
        elif isinstance(value, dict):
            value = "；".join(f"{k}：{v}" for k, v in value.items())
        rows.append(f"- {key}（第{entry.get('line')}行）：「{entry.get('quote')}」→ {value}")
    return "\n".join(rows) if len(rows) > 1 else ""


def main(argv=None):
    parser = argparse.ArgumentParser(description="人物抽取三级漏斗")
    parser.add_argument("--book", required=True, help="原文路径")
    parser.add_argument("--character", required=True, help="人物主名")
    parser.add_argument("--aliases", default="", help="别名，逗号分隔")
    parser.add_argument("--recap", default="", help="解说稿路径，默认自动找")
    parser.add_argument("--no-llm", action="store_true", help="只跑一级和二级，不调模型")
    parser.add_argument("--base", default=config.BASE)
    parser.add_argument("--model", default=config.MODEL_NAME)
    args = parser.parse_args(argv)
    aliases = [item.strip() for item in args.aliases.replace("，", ",").split(",") if item.strip()]
    try:
        result = run(args.book, args.character, aliases=aliases or None,
                     recap_path=args.recap or None, use_llm=not args.no_llm,
                     base=args.base, model=args.model)
    except (FileNotFoundError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    print(f"片 {result['chunks']}，窗口 {result['windows']}")
    if result["fields"]:
        print(f"字段 {result['fields']['filled']}/{result['fields']['expected']}，"
              f"丢弃 {result['fields']['droppedCount']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
