# -*- coding: utf-8 -*-
"""闭环运行记录：把一本书从解说、关系、档案、打标到画面设定的过程落到磁盘。

为什么单独一个文件：
    跑一次闭环要切模型、分阶段、写多份产物，事后想复盘“哪一步慢、哪一步少人、
    哪个模型产出了什么”只能翻散落的日志。这个脚本每 5 分钟采样一次，追加 JSONL，
    同时生成一份人看的 Markdown 摘要。它只读产物和日志，不调模型。

用法：
    python src/run_journal.py --book "输入/某本书.txt" --interval 300
    python src/run_journal.py --book "输入/某本书.txt" --once
    python src/run_journal.py --book "输入/某本书.txt" --summary
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from datetime import datetime
from glob import escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402

STAGES = ["recap", "graph", "dossier", "tag", "visual"]
STAGE_NAMES = {
    "recap": "解说",
    "graph": "人物关系",
    "dossier": "人物档案",
    "tag": "打标",
    "visual": "画面设定",
}
LOG_NAMES = {
    "recap": "解说.log",
    "graph": "关系.log",
    "dossier": "档案.log",
    "tag": "打标.log",
    "visual": "画面设定.log",
}


def _iso(moment: float | None = None) -> str:
    return datetime.fromtimestamp(moment or time.time()).astimezone().isoformat(timespec="seconds")


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip().lstrip("\ufeff")
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    except OSError:
        pass
    return rows


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").astimezone()
    except (TypeError, ValueError):
        return None


def _tail(path: Path, n: int = 8) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return [line for line in lines if line.strip()][-n:]


def _safe(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "未命名"


def book_stem(book: str) -> str:
    return Path(book).stem if str(book).lower().endswith(".txt") else str(book)


def book_dir(book: str) -> Path:
    return config.project_dir(book_stem(book))


def recap_stats(book: str) -> dict:
    folder = book_dir(book)
    rows = _read_jsonl(folder / "耗时质量.jsonl")
    scores = [float(r["score"]) for r in rows if isinstance(r.get("score"), (int, float))]
    times = [r.get("time") for r in rows if r.get("time")]
    elapsed = [float(r["elapsed_sec"]) for r in rows if isinstance(r.get("elapsed_sec"), (int, float))]
    stats_text = ""
    try:
        stats_text = (folder / "本书统计.md").read_text(encoding="utf-8")
    except OSError:
        pass
    match = re.search(r"已完成片段\s*\|\s*(\d+)/(\d+)", stats_text)
    done, total = (int(match.group(1)), int(match.group(2))) if match else (len(rows), len(rows))
    return {
        "chunks": len(rows),
        "done": done,
        "total": total,
        "avg_score": round(statistics.fmean(scores), 1) if scores else None,
        "median_score": statistics.median(scores) if scores else None,
        "min_score": min(scores) if scores else None,
        "sum_elapsed_sec": round(sum(elapsed), 1) if elapsed else None,
        "first_time": min(times) if times else None,
        "last_time": max(times) if times else None,
        "models": sorted({str(r.get("model")) for r in rows if r.get("model")}),
        "file": str(folder / "耗时质量.jsonl"),
    }


def graph_stats(book: str) -> dict:
    folder = book_dir(book)
    path = folder / "人物关系-多幕.json"
    data = _read_json(path)
    nodes = data.get("nodes") or []
    links = data.get("links") or []
    degree = {str(n.get("id")): 0 for n in nodes if isinstance(n, dict)}
    for link in links:
        if not isinstance(link, dict):
            continue
        degree[str(link.get("source"))] = degree.get(str(link.get("source")), 0) + 1
        degree[str(link.get("target"))] = degree.get(str(link.get("target")), 0) + 1
    isolated = [name for name, count in degree.items() if count == 0]
    stages = data.get("stage_names") or []
    return {
        "exists": path.exists(),
        "nodes": len(nodes),
        "links": len(links),
        "isolated": len(isolated),
        "isolated_names": isolated[:12],
        "stages": len(stages),
        "stage_names": stages,
        "protagonist": data.get("protagonist_name"),
        "mtime": _iso(path.stat().st_mtime) if path.exists() else None,
        "file": str(path),
    }


def dossier_stats(book: str) -> dict:
    folder = book_dir(book)
    path = folder / "人物档案.json"
    data = _read_json(path)
    chars = data.get("characters") or []
    fields = 0
    filled = 0
    for person in chars:
        if not isinstance(person, dict):
            continue
        for key, value in person.items():
            if key in ("status", "id"):
                continue
            fields += 1
            filled += value not in (None, "", [], {})
    return {
        "exists": path.exists(),
        "characters": len(chars),
        "ok": sum(1 for c in chars if isinstance(c, dict) and c.get("status") == "ok"),
        "failed": len(data.get("failed") or []),
        "fields": fields,
        "filled": filled,
        "fill_rate": round(filled / fields * 100, 1) if fields else None,
        "layers": data.get("layers") or [],
        "mtime": _iso(path.stat().st_mtime) if path.exists() else None,
        "file": str(path),
    }


def tag_stats(book: str) -> dict:
    path = config.TAGS_DIR / "打标结果明细.jsonl"
    target = f"{book_stem(book)}.txt"
    rows = [r for r in _read_jsonl(path) if r.get("file_name") == target]
    if not rows:
        return {"exists": path.exists(), "found": False, "file": str(path)}
    row = rows[-1]
    tags = row.get("tags") or {}
    meta = row.get("meta") or {}
    return {
        "exists": True,
        "found": True,
        "model": row.get("model"),
        "dimensions": len(tags),
        "elapsed_sec": meta.get("elapsed_sec"),
        "sampled_chars": meta.get("sampled_chars"),
        "evidence_chars": len(str(tags.get("evidence_summary") or "")),
        "file": str(path),
    }


def visual_stats(book: str) -> dict:
    folder = book_dir(book)
    path = folder / "画面设定.json"
    data = _read_json(path)
    versions = data.get("versions") or {}
    text = inferred = 0
    for plan in versions.values() if isinstance(versions, dict) else []:
        for items in (plan.get("fields") or {}).values():
            for item in items or []:
                if item.get("origin") == "text":
                    text += 1
                elif item.get("origin") == "inferred":
                    inferred += 1
    return {
        "exists": path.exists(),
        "versions": len(versions) if isinstance(versions, dict) else 0,
        "text_fields": text,
        "inferred_fields": inferred,
        "mtime": _iso(path.stat().st_mtime) if path.exists() else None,
        "file": str(path),
    }


def latest_log(book: str, stage: str) -> Path:
    """同一阶段可能重跑多次；取最后修改的那份日志。"""
    base = config.PROJECT_DIR / "记录" / f"{_safe(book_stem(book))}-{LOG_NAMES[stage]}"
    candidates = [base]
    if base.parent.exists():
        candidates += list(base.parent.glob(escape(base.stem) + "*.log"))
    existing = [path for path in dict.fromkeys(candidates) if path.exists()]
    return max(existing, key=lambda path: path.stat().st_mtime) if existing else base


def stage_attempts(book: str) -> dict:
    """同一阶段可能重跑多次（例如档案 JSON 修了五轮），逐次记下来。"""
    out = {}
    for stage in ("graph", "dossier", "tag", "visual"):
        base = config.PROJECT_DIR / "记录" / f"{_safe(book_stem(book))}-{LOG_NAMES[stage]}"
        paths = {base, *base.parent.glob(escape(base.stem) + "*.log")}
        rows = []
        previous_end = 0.0
        for path in sorted((p for p in paths if p.exists()), key=lambda p: p.stat().st_mtime):
            stat = path.stat()
            rows.append({
                "created": _iso(stat.st_ctime),
                "modified": _iso(stat.st_mtime),
                "seconds": round(max(0.0, stat.st_mtime - stat.st_ctime), 1),
                "overlap": bool(previous_end and stat.st_ctime < previous_end),
                "file": str(path),
            })
            previous_end = max(previous_end, stat.st_mtime)
        if rows:
            out[stage] = rows
    return out


def stage_windows(book: str) -> dict:
    folder = book_dir(book)
    recap = folder / "耗时质量.jsonl"
    out = {}
    if recap.exists():
        stat = recap.stat()
        out["recap"] = {
            "created": _iso(stat.st_ctime),
            "modified": _iso(stat.st_mtime),
            "seconds": round(max(0.0, stat.st_mtime - stat.st_ctime), 1),
            "file": str(recap),
        }
    for stage, rows in stage_attempts(book).items():
        first, last = rows[0], rows[-1]
        wall = (datetime.fromisoformat(last["modified"])
                - datetime.fromisoformat(first["created"])).total_seconds()
        out[stage] = {
            "created": first["created"],
            "modified": last["modified"],
            "seconds": round(sum(row["seconds"] for row in rows), 1),
            "wall_seconds": round(max(0.0, wall), 1),
            "file": last["file"],
            "attempts": len(rows),
        }
    return out


def collect(book: str) -> dict:
    recap = recap_stats(book)
    graph = graph_stats(book)
    dossier = dossier_stats(book)
    tag = tag_stats(book)
    visual = visual_stats(book)
    done = {
        "recap": bool(recap["total"] and recap["done"] >= recap["total"]),
        "graph": bool(graph["exists"] and graph["nodes"] >= 3),
        "dossier": bool(dossier["exists"] and dossier["characters"] > 0),
        "tag": bool(tag.get("found")),
        "visual": bool(visual["versions"] > 0),
    }
    current = next((stage for stage in STAGES if not done[stage]), "closed")
    try:
        import model_service
        model = model_service.running_model_name() or config.ACTIVE_MODEL
    except Exception:                                         # noqa: BLE001
        model = config.ACTIVE_MODEL
    windows = stage_windows(book)
    start = None
    if recap.get("first_time"):
        start = _parse_time(recap["first_time"])
    if start is None:
        start = datetime.now().astimezone()
    elapsed = (datetime.now().astimezone() - start).total_seconds()
    return {
        "time": _iso(),
        "book": book_stem(book),
        "started_at": start.isoformat(timespec="seconds"),
        "elapsed_sec": round(elapsed, 1),
        "model": model,
        "current": current,
        "done": done,
        "recap": recap,
        "graph": graph,
        "dossier": dossier,
        "tag": tag,
        "visual": visual,
        "windows": windows,
        "attempts": stage_attempts(book),
        "logs": {stage: _tail(latest_log(book, stage), 6)
                 for stage in STAGES if latest_log(book, stage).exists()},
    }


def summary_markdown(snapshot: dict) -> str:
    windows = snapshot.get("windows") or {}
    lines = [
        f"# 闭环运行记录 · {snapshot['book']}",
        "",
        f"- 开始：{snapshot['started_at']}",
        f"- 采样：{snapshot['time']}（已运行 {snapshot['elapsed_sec'] / 60:.1f} 分钟）",
        f"- 当前模型：{snapshot.get('model') or '未知'}",
        f"- 当前阶段：{STAGE_NAMES.get(snapshot.get('current'), '已完成')}",
        "",
        "| 阶段 | 状态 | 关键数据 | 产物 |",
        "|---|---|---|---|",
    ]
    recap = snapshot["recap"]
    graph = snapshot["graph"]
    dossier = snapshot["dossier"]
    tag = snapshot["tag"]
    visual = snapshot["visual"]
    lines.append(
        f"| 解说 | {'完成' if snapshot['done']['recap'] else '未完成'} | "
        f"{recap['done']}/{recap['total']} 片，均分 {recap.get('avg_score')}，"
        f"{recap.get('sum_elapsed_sec')} 秒 | `{recap['file']}` |")
    lines.append(
        f"| 人物关系 | {'完成' if snapshot['done']['graph'] else '未完成'} | "
        f"{graph['nodes']} 人 / {graph['links']} 边 / {graph['isolated']} 孤点 | "
        f"`{graph['file']}` |")
    lines.append(
        f"| 人物档案 | {'完成' if snapshot['done']['dossier'] else '未完成'} | "
        f"{dossier['characters']} 人，字段填充 {dossier.get('fill_rate')}% | "
        f"`{dossier['file']}` |")
    lines.append(
        f"| 打标 | {'完成' if snapshot['done']['tag'] else '未完成'} | "
        f"{tag.get('dimensions', 0)} 维，耗时 {tag.get('elapsed_sec')} 秒 | `{tag['file']}` |")
    lines.append(
        f"| 画面设定 | {'完成' if snapshot['done']['visual'] else '未完成'} | "
        f"{visual['versions']} 个版本，原文/推演字段 "
        f"{visual['text_fields']}/{visual['inferred_fields']} | `{visual['file']}` |")
    lines += ["", "## 阶段耗时（按产物与日志时间）", ""]
    for stage in STAGES:
        window = windows.get(stage)
        if window:
            attempts = f"，{window['attempts']} 次尝试" if window.get("attempts") else ""
            wall = (f" / 墙钟 {window['wall_seconds']} 秒"
                    if window.get("wall_seconds") else "")
            lines.append(f"- {STAGE_NAMES[stage]}：累计 {window['seconds']} 秒{wall}"
                         f"（{window['created']} → {window['modified']}{attempts}）")
    lines += ["", "## 阶段尝试（含重跑）", ""]
    for stage, rows in (snapshot.get("attempts") or {}).items():
        lines.append(f"### {STAGE_NAMES[stage]}")
        for row in rows:
            overlap = "（与上一轮重叠）" if row.get("overlap") else ""
            lines.append(f"- {row['seconds']} 秒{overlap}：{row['created']} → {row['modified']}"
                         f"  `{row['file']}`")
        lines.append("")
    lines += ["## 最近日志", ""]
    for stage, rows in (snapshot.get("logs") or {}).items():
        lines.append(f"### {STAGE_NAMES[stage]}")
        lines.extend(f"- {row}" for row in rows[-4:])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def paths(book: str) -> tuple[Path, Path]:
    stem = _safe(book_stem(book))
    folder = config.PROJECT_DIR / "记录"
    return folder / f"闭环-{stem}.jsonl", folder / f"闭环-{stem}.md"


def write_snapshot(book: str, snapshot: dict) -> None:
    jsonl, markdown = paths(book)
    jsonl.parent.mkdir(parents=True, exist_ok=True)
    with jsonl.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(snapshot, ensure_ascii=False) + "\n")
    markdown.write_text(summary_markdown(snapshot), encoding="utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="记录一本书从解说到画面设定的闭环运行数据")
    parser.add_argument("--book", required=True, help="原文路径或书名")
    parser.add_argument("--interval", type=int, default=300, help="采样间隔秒数，默认 300")
    parser.add_argument("--duration", type=int, default=0, help="最长运行秒数，0 表示跑到闭环")
    parser.add_argument("--once", action="store_true", help="只采样一次")
    parser.add_argument("--summary", action="store_true", help="只打印当前摘要，不写文件")
    args = parser.parse_args(argv)

    if args.summary:
        print(summary_markdown(collect(args.book)))
        return 0
    if args.once:
        snapshot = collect(args.book)
        write_snapshot(args.book, snapshot)
        print(summary_markdown(snapshot))
        return 0

    deadline = time.time() + args.duration if args.duration > 0 else None
    while True:
        snapshot = collect(args.book)
        write_snapshot(args.book, snapshot)
        print(f"[{snapshot['time']}] {snapshot['current']} "
              f"已运行 {snapshot['elapsed_sec'] / 60:.1f} 分钟", flush=True)
        if snapshot["current"] == "closed":
            break
        if deadline and time.time() >= deadline:
            break
        time.sleep(max(5, args.interval))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
