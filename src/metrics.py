# -*- coding: utf-8 -*-
"""解说运行的耗时、质量和模型评测记录。"""
import json
import statistics
import time
from pathlib import Path

import config


EVENT_FILE = "耗时质量.jsonl"
REPORT_FILE = "本书统计.md"


def event_path(out):
    return Path(out).parent / EVENT_FILE


def report_path(out):
    return Path(out).parent / REPORT_FILE


def prompt_id(system_text):
    import hashlib
    return hashlib.sha1((system_text or "").encode("utf-8")).hexdigest()[:12]


def append(out, *, book, chunk, start_line, end_line, input_chars,
           output_chars, elapsed, score, retries, status="ok", reason="",
           model=None, prompt=""):
    """追加一条完整片段记录，写完立即落盘。"""
    row = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "book": book,
        "chunk": int(chunk),
        "start_line": int(start_line),
        "end_line": int(end_line),
        "input_chars": int(input_chars),
        "output_chars": int(output_chars),
        "elapsed_sec": round(float(elapsed), 2),
        "score": round(float(score), 1),
        "retries": int(retries),
        "status": status,
        "reason": reason,
        "model": model or config.ACTIVE_MODEL,
        "prompt": prompt,
    }
    path = event_path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()


def read(out):
    path = event_path(out)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and "chunk" in row:
            rows.append(row)
    return rows


def latest(rows, successful_only=False):
    """取每个片号最后一次记录，便于重跑后统计当前成品。"""
    picked = {}
    for row in rows:
        if successful_only and row.get("status") != "ok":
            continue
        key = (row.get("model", ""), int(row.get("chunk", -1)))
        picked[key] = row
    return list(picked.values())


def summary(out, total_chunks=None):
    rows = latest(read(out))
    ok = [r for r in rows if r.get("status") == "ok"]
    failed = [r for r in rows if r.get("status") != "ok"]
    scores = [float(r.get("score", 0)) for r in ok]
    times = [float(r.get("elapsed_sec", 0)) for r in ok]
    retries = sum(int(r.get("retries", 0)) for r in ok)
    return {
        "rows": rows,
        "ok": ok,
        "failed": failed,
        "done": len(ok),
        "total": total_chunks if total_chunks is not None else len(rows),
        "avg_score": statistics.mean(scores) if scores else 0,
        "median_score": statistics.median(scores) if scores else 0,
        "min_score": min(scores) if scores else 0,
        "avg_sec": statistics.mean(times) if times else 0,
        "total_sec": sum(times),
        "retries": retries,
        "pass_rate": len(ok) / len(rows) * 100 if rows else 0,
    }


def write_report(out, total_chunks=None, title=None):
    """生成一份可直接查看的本书统计。"""
    s = summary(out, total_chunks)
    title = title or Path(out).parent.name
    report = [f"# {title} 统计", "", "## 总览", "",
              "| 指标 | 数值 |", "|---|---:|",
              f"| 已完成片段 | {s['done']}/{s['total']} |",
              f"| 平均质量分 | {s['avg_score']:.1f}/100 |",
              f"| 中位质量分 | {s['median_score']:.1f}/100 |",
              f"| 最低质量分 | {s['min_score']:.1f}/100 |",
              f"| 通过率 | {s['pass_rate']:.1f}% |",
              f"| 重写次数 | {s['retries']} |",
              f"| 总耗时 | {_hms(s['total_sec'])} |",
              f"| 平均每片 | {s['avg_sec']:.1f} 秒 |", "",
              "质量分来自现有片段检查，主要衡量结构、长度、重复和格式。",
              "它可以用于比较模型和提示词，不能替代人工判断剧情准确性。", "",
              "## 片段明细", "",
              "| 片 | 模型 | 质量 | 耗时 | 重写 | 状态 |", "|---:|---|---:|---:|---:|---|"]
    for row in sorted(s["rows"], key=lambda x: (x.get("model", ""), int(x.get("chunk", 0)))):
        report.append(f"| {int(row.get('chunk', 0)) + 1} | {row.get('model', '')} | "
                      f"{float(row.get('score', 0)):.1f} | {float(row.get('elapsed_sec', 0)):.1f}s | "
                      f"{int(row.get('retries', 0))} | {row.get('status', '')} |")
    path = report_path(out)
    path.write_text("\n".join(report) + "\n", encoding="utf-8")
    return path, s


def _hms(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} 秒"
    return f"{seconds // 60} 分 {seconds % 60} 秒"
