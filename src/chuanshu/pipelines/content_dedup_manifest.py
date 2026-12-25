"""四步流程 v2 · 第二步：正文内容清洗去重 + 唯一内容清单（manifest）.

对应设计：
- 只清洗正文、去重重复内容，**不改书名/文件名**（source_name 原样保留）；
- 算法完成后产出 manifest 文件，明确标出：
  - `unique_blocks`：去重后保留下来的不重复内容块（在 cleaned_text 中的行范围）；
  - `removed_blocks`：被剔除的重复章节/段落及原因、重复自哪个块。
- 第三步大模型只读 manifest 中 `unique_blocks` 指向的部分，据正文判断主本/番外/误放/多本合一。
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
from typing import Any

from ..text.book_filename import is_year_like_filename, is_year_like_token
from ..text.chapter_split import chapter_heading_text, split_chapters_zero_llm
from ..text.sketch import (
    CleanTooAggressiveError,
    detect_and_clean_ads,
    soft_wrap_long_lines,
)

MANIFEST_VERSION = "flow-v2.step2.1"
DEFAULT_MIN_DUP_CHAPTER_CHARS = 200
DEFAULT_MIN_DUP_LINE_CHARS = 40
MAX_CLEANUP_REMOVED_RATIO = 0.35


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:16]


def _norm_body(lines: list[str]) -> str:
    return re.sub(r"\s+", "", "\n".join(lines))


def _count_chars(text: str) -> int:
    return len(re.sub(r"\s+", "", text))


def _chapter_coverage(chapters: list[dict[str, Any]], source_name: str) -> dict[str, Any]:
    # 残卷判定使用目录选中的原稿章号。虚拟分节和正文数字都不能作为底本证据。
    numbered = [ch for ch in chapters if ch.get("source_chapter_no") is not None]
    numbers = [int(ch["source_chapter_no"]) for ch in numbered]
    first_no = numbers[0] if numbers else None
    last_no = max(numbers) if numbers else None
    if not numbers and not is_year_like_filename(source_name):
        # 无章头文本才用文件名范围兜底；有正文证据时不被文件名编号误导。
        # 2020-2025 这类四位年份文件名（如「2024.txt」「2020-2025合集」）直接忽略。
        ranges = [
            (int(a), int(b))
            for a, b in re.findall(r"(?<!\d)(\d{1,5})\s*[-~—至]\s*(\d{1,5})(?!\d)", source_name)
            if not (is_year_like_token(a) and is_year_like_token(b))
        ]
        if ranges:
            first_no, last_no = ranges[-1][0], ranges[-1][1]
    first_volume = numbered[0].get("volume_no") if numbered else None
    has_one = first_no == 1 or any(
        ch["source_chapter_no"] == 1 and ch.get("volume_no") == first_volume for ch in numbered
    )
    return {
        "first_chapter_no": first_no,
        "last_chapter_no": last_no,
        "has_chapter_one": has_one,
        "missing_front": bool(first_no is not None and first_no > 1 and not has_one),
        "missing_range": f"1-{first_no - 1}" if first_no is not None and first_no > 1 else "",
    }


def clean_content_and_build_manifest(
    raw_text: str,
    *,
    source_name: str = "",
    min_duplicate_chapter_chars: int = DEFAULT_MIN_DUP_CHAPTER_CHARS,
    min_duplicate_line_chars: int = DEFAULT_MIN_DUP_LINE_CHARS,
) -> dict[str, Any]:
    """清理广告和重复内容。清理幅度过大时保留正文并记录原因。"""
    return _build_manifest(
        str(raw_text or ""), source_name, min_duplicate_chapter_chars, min_duplicate_line_chars
    )


def _build_manifest(
    raw_text: str,
    source_name: str,
    min_duplicate_chapter_chars: int,
    min_duplicate_line_chars: int,
    *,
    fallback_reason: str = "",
) -> dict[str, Any]:
    cleaned_input = text = soft_wrap_long_lines(raw_text)
    ads_info: dict[str, Any] = {}
    if fallback_reason:
        ads_info["reason"] = fallback_reason
    else:
        try:
            cleaned_input, ads_info = detect_and_clean_ads(text)
        except CleanTooAggressiveError as exc:
            return _build_manifest(
                raw_text, source_name, min_duplicate_chapter_chars, min_duplicate_line_chars,
                fallback_reason=str(exc),
            )
    input_chars = _count_chars(text)
    after_ads_chars = _count_chars(cleaned_input)

    def removed_ratio(chars: int) -> float:
        return max(0, input_chars - chars) / max(1, input_chars)

    if not fallback_reason and removed_ratio(after_ads_chars) > MAX_CLEANUP_REMOVED_RATIO:
        return _build_manifest(
            raw_text, source_name, min_duplicate_chapter_chars, min_duplicate_line_chars,
            fallback_reason=f"广告和重复块清理拟删 {removed_ratio(after_ads_chars):.1%}，已保留正文，建议核对原稿",
        )

    line_count = max(0, len(cleaned_input.split("\n"))) if cleaned_input else 0
    chapters: list[dict[str, Any]] = []
    split_info: dict[str, Any] = {}
    if cleaned_input.strip():
        chapters, split_info = split_chapters_zero_llm(cleaned_input)
    if not chapters and cleaned_input.strip():
        chapters = [
            {
                "chapter_idx": 0,
                "volume_title": "",
                "chapter_title": "全文",
                "line_start": 0,
                "line_end": line_count - 1,
                "char_count": len(cleaned_input),
            }
        ]
        split_info = {"cluster": "single_block", "llm_calls": 0}
    src_lines = cleaned_input.split("\n") if cleaned_input else []

    # 第一遍：按章节正文指纹判整章重复（保留首次出现，后续重复章整章剔除）
    chapter_sig: list[str] = []
    chapter_body_len: list[int] = []
    for ch in chapters:
        lo = max(0, int(ch.get("line_start") or 0))
        hi = min(len(src_lines) - 1, int(ch.get("line_end") or lo))
        seg = src_lines[lo : hi + 1] if lo <= hi else []
        title = str(ch.get("chapter_title") or "").strip()
        body_lines = list(seg)
        if body_lines and chapter_heading_text(body_lines[0]) == title:
            body_lines = body_lines[1:]
        norm = _norm_body(body_lines)
        chapter_sig.append(_sha_text(norm) if norm else "")
        chapter_body_len.append(len(norm))

    first_sig_block: dict[str, str] = {}
    unique_blocks: list[dict[str, Any]] = []
    removed_blocks: list[dict[str, Any]] = []
    out_lines: list[str] = []
    seen_long_lines: dict[str, str] = {}  # 长行指纹 -> 首次出现所在 block_id

    for ci, ch in enumerate(chapters):
        lo = max(0, int(ch.get("line_start") or 0))
        hi = min(len(src_lines) - 1, int(ch.get("line_end") or lo))
        seg = src_lines[lo : hi + 1] if lo <= hi else []
        title = str(ch.get("chapter_title") or "").strip()
        sig = chapter_sig[ci] if ci < len(chapter_sig) else ""
        body_len = chapter_body_len[ci] if ci < len(chapter_body_len) else 0

        if not fallback_reason and sig and body_len >= int(min_duplicate_chapter_chars) and sig in first_sig_block:
            removed_blocks.append(
                {
                    "kind": "duplicate_chapter",
                    "chapter_title": title,
                    "source_line_start": lo + 1,
                    "source_line_end": hi + 1,
                    "chars": body_len,
                    "reason": "章节正文与前面章节完全相同（重复粘贴）",
                    "duplicate_of": first_sig_block[sig],
                }
            )
            continue

        block_id = f"ub_{len(unique_blocks) + 1:04d}"
        if sig and body_len >= int(min_duplicate_chapter_chars):
            first_sig_block[sig] = block_id

        out_start = len(out_lines) + 1
        removed_in_chapter = 0
        header_skipped = False
        for li, ln in enumerate(seg):
            stripped = ln.strip()
            if not header_skipped and chapter_heading_text(stripped) == title:
                out_lines.append(ln)
                header_skipped = True
                continue
            if not fallback_reason and len(stripped) >= int(min_duplicate_line_chars):
                h = _sha_text(stripped)
                if h in seen_long_lines:
                    removed_in_chapter += 1
                    removed_blocks.append(
                        {
                            "kind": "duplicate_paragraph",
                            "chapter_title": title,
                            "source_line_start": lo + li + 1,
                            "chars": len(stripped),
                            "preview": stripped[:60],
                            "reason": "长段落与前面内容逐字重复，仅保留首次出现",
                            "duplicate_of": seen_long_lines[h],
                        }
                    )
                    continue
                seen_long_lines[h] = block_id
            out_lines.append(ln)
        out_end = len(out_lines)
        if out_end < out_start:
            # 整章正文都被判重复（只剩空行），仍保留块记录但为空
            continue
        block_text = "\n".join(out_lines[out_start - 1 : out_end])
        unique_blocks.append(
            {
                "block_id": block_id,
                "kind": "chapter",
                "chapter_idx": int(ch.get("chapter_idx") or ci),
                "chapter_title": title,
                "volume_no": ch.get("volume_no", 1),
                "source_chapter_no": ch.get("source_chapter_no"),
                "explicit_heading": (
                    split_info.get("cluster") not in {"fallback_window", "single_block"}
                    and bool(seg and chapter_heading_text(seg[0]) == title)
                ),
                "line_start": out_start,
                "line_end": out_end,
                "chars": _count_chars(block_text),
                "sha256": sig or _sha_text(_norm_body(seg)),
                "preview": re.sub(r"\s+", " ", block_text).strip()[:80],
                "duplicate_paragraphs_removed": removed_in_chapter,
            }
        )

    cleaned_text = "\n".join(out_lines)
    final_chars = _count_chars(cleaned_text)
    final_ratio = removed_ratio(final_chars)
    if not fallback_reason and final_ratio > MAX_CLEANUP_REMOVED_RATIO:
        return _build_manifest(
            raw_text, source_name, min_duplicate_chapter_chars, min_duplicate_line_chars,
            fallback_reason=f"广告和去重合计拟删 {final_ratio:.1%}，已保留正文，建议核对原稿",
        )
    dup_chapters = sum(1 for x in removed_blocks if x["kind"] == "duplicate_chapter")
    dup_paras = sum(1 for x in removed_blocks if x["kind"] == "duplicate_paragraph")

    coverage = _chapter_coverage(chapters, source_name)
    manifest = {
        "version": MANIFEST_VERSION,
        "source_name": source_name,
        "chapter_coverage": coverage,
        "title_policy": "book_title_unchanged",
        "read_policy": (
            "第三步只读取 unique_blocks 的 line_start..line_end 范围（不与 removed_blocks 重复）；"
            "removed_blocks 仅为已剔除的重复内容说明，不要用于判断正文/番外归属。"
        ),
        "stats": {
            "raw_chars": len(raw_text),
            "input_chars_after_ads": len(cleaned_input),
            "cleaned_chars": len(cleaned_text),
            "chapters_total": len(chapters),
            "unique_blocks": len(unique_blocks),
            "duplicate_chapters_removed": dup_chapters,
            "duplicate_paragraphs_removed": dup_paras,
            "ads_removed_chars": int(ads_info.get("removed_chars") or 0),
            "collapsed_duplicate_blocks": int(ads_info.get("collapsed_duplicate_blocks") or 0),
            "collapsed_duplicate_chars": int(ads_info.get("collapsed_duplicate_chars") or 0),
            "dedup_removed_chars": max(0, after_ads_chars - final_chars),
            "total_removed_ratio": round(final_ratio, 5),
            "circuit_breaker_fallback": bool(fallback_reason),
            "cleanup_review_reason": fallback_reason,
        },
        "unique_blocks": unique_blocks,
        "removed_blocks": removed_blocks,
        "ads_clean": ads_info,
        "split": split_info,
    }
    return {"cleaned_text": cleaned_text, "manifest": manifest, "stats": manifest["stats"]}


def _safe_basename(raw_name: str) -> str:
    base = pathlib.Path(str(raw_name or "未命名")).name or "未命名"
    return re.sub(r'[\\/:*?"<>|]+', "_", base)


def write_manifest_files(result: dict[str, Any], output_dir: pathlib.Path | str) -> dict[str, str]:
    """把单本清洗稿与 manifest 写到输出目录；manifest 文件名沿用原始文件名（不改书名）."""
    out_dir = pathlib.Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = _safe_basename(str((result.get("manifest") or {}).get("source_name") or "未命名"))
    manifest_path = out_dir / f"{base}.manifest.json"
    clean_path = out_dir / f"{base}.clean.txt"
    clean_path.write_text(str(result.get("cleaned_text") or ""), encoding="utf-8")
    manifest_path.write_text(json.dumps(result.get("manifest") or {}, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"manifest_path": str(manifest_path), "clean_path": str(clean_path)}


def build_group_manifest(file_results: list[dict[str, Any]]) -> dict[str, Any]:
    """把同一初分组内多本书的清洗清单合并成一个组清单，供第三步模型只看不重复内容."""
    files: list[dict[str, Any]] = []
    total_blocks = 0
    total_chars = 0
    for res in file_results or []:
        m = res.get("manifest") or {}
        blocks = m.get("unique_blocks") or []
        total_blocks += len(blocks)
        total_chars += int((m.get("stats") or {}).get("cleaned_chars") or 0)
        files.append(
            {
                "source_name": m.get("source_name") or "",
                "stats": m.get("stats") or {},
                "chapter_coverage": m.get("chapter_coverage") or {},
                "unique_blocks": blocks,
                "removed_blocks": m.get("removed_blocks") or [],
            }
        )
    return {
        "version": "flow-v2.step2-group",
        "read_policy": "第三步只读取各文件 unique_blocks 指向的不重复内容，据此判断主本/番外/误放/多本合一。",
        "stats": {"files": len(files), "unique_blocks": total_blocks, "cleaned_chars": total_chars},
        "files": files,
    }


def write_group_manifest_file(group_manifest: dict[str, Any], output_path: pathlib.Path | str) -> str:
    path = pathlib.Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(group_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)
