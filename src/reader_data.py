"""阅读器的数据层：片目录与原文取片（数据契约 `/api/chapters` `/api/source`）。

为什么单独一个文件：
    `library_server` 只管路由，不许写"切片/拼路径"的活（它的文档头第 1 条）。
    阅读器要的切片规则不比加工中心少——标记剥离、行号 1 基、失败片去重、
    质量分与难度分拆两个字段——所以单独一层，可单测。

四条硬口径（`阅读器-数据与交互规范` §二 §三）：
    1. 片数只认 `plan.json`；没有 plan 才退回 md 标记数。**永不重算**（重算会让片号漂移）。
    2. `score` 是质量分 0–100（耗时质量.jsonl），`difficulty` 是难度分 1–5（plan.chunks[].score）。
       两个数在源文件里同名，这里必须拆开。
    3. `text` 不含任何 `<!-- -->` 标记；标题行（`## 第 N 片（第 a-b 行）`）也剥掉。
    4. 原文按 1 基原始行号取，**含开头页头**，不预处理。

跑法：只被 library_server 调用，没有命令行入口。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import bookinfo
import config
import library_catalog
from user_messages import failure_reason

CHUNK_RE = re.compile(r"<!--\s*chunk\s+(\d+)\s*-->")
HEADING_RE = re.compile(r"^\s*#{1,6}\s*第\s*\d+\s*片.*$", re.M)
FAIL_NO_RE = re.compile(r"第\s*(\d+)\s*片")
BOARD_ROW_RE = re.compile(r"^\|\s*(\d+)\s*\|\s*([^|]*?)\s*\|\s*(.*?)\s*\|\s*$", re.M)

MIN_BODY = bookinfo.PROGRESS_MIN          # 130 字：低于它算没写成
MAX_SOURCE_CHARS = 200_000                # 单片原文理论上 3 万字，留足余量防坏 plan

SCHEMA_VERSION = 1


# ------------------------------------------------------------------ 路径

def _book_dir(book_id: str) -> Path:
    return Path(config.OUT_DIR) / book_id


def md_path(book_id: str) -> Path:
    return _book_dir(book_id) / f"{book_id}_解说.md"


def plan_path(book_id: str) -> Path:
    return _book_dir(book_id) / f"{book_id}_解说.md.plan.json"


def quality_path(book_id: str) -> Path:
    return _book_dir(book_id) / "耗时质量.jsonl"


def fail_log_path(book_id: str) -> Path:
    return _book_dir(book_id) / "失败片.log"


def board_path(book_id: str) -> Path:
    return _book_dir(book_id) / "进度看板.md"


def source_path(book_id: str) -> Path:
    return Path(config.ROOT) / f"{book_id}.txt"


def is_safe_book_id(book_id: str) -> bool:
    """书 ID 只取文件名，不许带路径分隔符、不许 .."""
    if not isinstance(book_id, str) or not book_id or book_id != book_id.strip():
        return False
    if any(c in book_id for c in '/\\:<>"|?*') or any(ord(c) < 32 for c in book_id):
        return False
    if book_id.startswith(".") or ".." in book_id or book_id.endswith((".", " ")):
        return False
    return book_id.split(".")[0].upper() not in {
        "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }


# ------------------------------------------------------------------ 解析

def split_md(text: str) -> dict:
    """按 `<!-- chunk N -->` 切片。返回 {idx: 正文}，已剥标记与片标题行。"""
    out = {}
    pos = 0
    current = None
    for match in CHUNK_RE.finditer(text):
        if current is not None:
            out[current] = text[pos:match.start()]
        current = int(match.group(1))
        pos = match.end()
    if current is not None:
        out[current] = text[pos:]

    cleaned = {}
    for idx, body in out.items():
        body = HEADING_RE.sub("", body, count=1)
        body = body.strip()
        body = re.sub(r"\n{3,}", "\n\n", body)
        cleaned[idx] = body
    return cleaned


def load_plan(book_id: str) -> dict:
    return library_catalog.load_json(plan_path(book_id)) or {}


def load_quality(book_id: str) -> dict:
    """每片最后一条质量记录（后写的覆盖先写的：重写后的才是现状）。"""
    latest = {}
    for rec in library_catalog.load_jsonl(quality_path(book_id)):
        try:
            idx = int(rec.get("chunk"))
        except (TypeError, ValueError):
            continue
        latest[idx] = rec
    return latest


def load_failures(book_id: str) -> dict:
    """`失败片.log` 是累积追加，同一片会有多行 → 按片号取最新一条。

    行格式：`时间\\t书名\\t第 N 片\\t起-止 行\\t原因`
    """
    latest = {}
    try:
        text = fail_log_path(book_id).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return latest
    for line in text.splitlines():
        parts = line.split("\t")
        match = FAIL_NO_RE.search(line)
        if not match:
            continue
        no = int(match.group(1))
        reason = failure_reason(parts[-1].strip() if parts else "")
        latest[no] = {"no": no, "reason": reason, "at": parts[0] if parts else ""}
    return latest


def load_board(book_id: str) -> dict:
    """`进度看板.md` 的每片一句话，按 1 基片号取。没有就不给。"""
    try:
        text = board_path(book_id).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}
    out = {}
    for match in BOARD_ROW_RE.finditer(text):
        try:
            no = int(match.group(1))
        except ValueError:
            continue
        summary = match.group(3).strip()
        if summary and summary != "一句话":
            out[no] = summary
    return out


# ------------------------------------------------------------------ 片目录

def build_chapters(book_id: str) -> dict:
    """`GET /api/chapters` 的返回体。"""
    if not is_safe_book_id(book_id):
        raise ValueError(f"非法的书 ID：{book_id!r}")

    md_file = md_path(book_id)
    has_md = md_file.is_file()
    md_text = ""
    if has_md:
        try:
            md_text = md_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            has_md = False

    bodies = split_md(md_text) if md_text else {}
    plan = load_plan(book_id)
    quality = load_quality(book_id)
    failures = load_failures(book_id)
    board = load_board(book_id)

    plan_chunks = plan.get("chunks") if isinstance(plan.get("chunks"), list) else []
    marker_count = (max(bodies) + 1) if bodies else 0
    # 片数：plan 优先，其次 md 标记数。两者不重算、不互相校正。
    total = len(plan_chunks) if plan_chunks else marker_count
    src_exists = source_path(book_id).is_file()

    chunks = []
    for idx in range(total):
        no = idx + 1
        body = bodies.get(idx, "")
        chars = len(body)
        rec = quality.get(idx) or {}
        plan_chunk = plan_chunks[idx] if idx < len(plan_chunks) and isinstance(plan_chunks[idx], dict) else {}

        start_line = plan_chunk.get("start")
        end_line = plan_chunk.get("end")
        quality_ok = rec.get("status") == "ok"
        failed_entry = failures.get(no)

        # 状态判定：有正文就算完成；没正文再看是"失败"还是"还没写"
        if chars >= MIN_BODY:
            state = "completed"
        elif failed_entry or (rec and not quality_ok):
            state = "failed"
        else:
            state = "pending"

        score = rec.get("score")
        failure_reason = None
        if state == "failed":
            failure_reason = ((failed_entry or {}).get("reason")
                              or rec.get("reason") or "未通过质量检查")
        chunks.append({
            "idx": idx,                                   # 0 基，前端内部用
            "no": no,                                     # 1 基，对外显示
            "startLine": start_line,
            "endLine": end_line,
            "state": state,
            "read": chars >= MIN_BODY,
            "score": float(score) if isinstance(score, (int, float)) else None,
            "difficulty": plan_chunk.get("score"),        # plan 的 score 是 1–5 难度
            "level": plan_chunk.get("level"),
            "rewrites": rec.get("retries") if isinstance(rec.get("retries"), int) else None,
            "chars": chars,
            "elapsedSec": rec.get("elapsed_sec"),
            "summary": board.get(no),
            "title": None,                                # 产物里没有七字标题，前端显示「第 N 片」
            "failureReason": failure_reason,
            "anchor": {"chunk": idx, "line": start_line},
            "text": body,
            "sourceAvailable": bool(src_exists and start_line and end_line),
        })

    reads = sum(1 for c in chunks if c["read"])
    return {
        "schemaVersion": SCHEMA_VERSION,
        "bookId": book_id,
        "title": library_catalog.book_display(book_id, (library_catalog.load_json(config.BOOKS_META) or {})
                                               .get("books", {}).get(book_id))["title"],
        "total": total,
        "hasBody": bool(md_text.strip() and any(c["chars"] > 0 for c in chunks)),
        "reads": reads,
        "planMissing": not bool(plan_chunks),
        "chunks": chunks,
        "sourceFile": src_exists,
    }


# ------------------------------------------------------------------ 原文取片

def get_source(book_id: str, chunk_no: int) -> dict:
    """`GET /api/source` 的返回体。chunk_no 是 1 基片号。"""
    if not is_safe_book_id(book_id):
        raise ValueError(f"非法的书 ID：{book_id!r}")
    if chunk_no < 1:
        raise ValueError("chunk 是 1 基片号，最小 1")

    plan = load_plan(book_id)
    plan_chunks = plan.get("chunks") if isinstance(plan.get("chunks"), list) else []
    idx = chunk_no - 1
    plan_chunk = plan_chunks[idx] if idx < len(plan_chunks) and isinstance(plan_chunks[idx], dict) else {}

    start_line = plan_chunk.get("start")
    end_line = plan_chunk.get("end")
    src = source_path(book_id)
    base = {
        "schemaVersion": SCHEMA_VERSION,
        "bookId": book_id,
        "no": chunk_no,
        "idx": idx,
        "startLine": start_line,
        "endLine": end_line,
        "chars": 0,
        "text": "",
        "available": False,
        "reason": None,
    }

    if not src.is_file():
        base["reason"] = "原文不在 输入/ 里"
        return base
    if not (isinstance(start_line, int) and isinstance(end_line, int)):
        # plan 丢了不许重算片号，只能照实说取不到
        base["reason"] = "切片计划缺失，取不到这一片的行范围"
        return base

    lines = bookinfo._read_lines_raw(src)
    if start_line < 1 or end_line > len(lines) or start_line > end_line:
        base["reason"] = (f"行范围 {start_line}-{end_line} 超出原文（共 {len(lines)} 行）")
        return base

    text = "\n".join(lines[start_line - 1:end_line]).strip()
    if len(text) > MAX_SOURCE_CHARS:
        text = text[:MAX_SOURCE_CHARS]
        base["truncated"] = True
    base.update({
        "chars": len(text),
        "text": text,
        "available": bool(text),
        "reason": None if text else "这一片的行范围是空的",
    })
    return base
