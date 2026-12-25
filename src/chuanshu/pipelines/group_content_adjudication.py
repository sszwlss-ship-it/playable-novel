"""四步流程 v2 · 第三步：大模型只看“不重复内容清单”做组内判定。

输入：同一初分组内多本书的第二步产物（cleaned_text + manifest）。
- 只把 manifest.unique_blocks 指向的不重复内容摘录给模型，重复章节/段落不送；
- 模型输出：正文主本、每本角色（正文/番外/前传/续作/支线/同人/放错组/重复本）、
  多本聚合成一本的方案（主本 + 并入顺序 + 移出列表）、是否需人工复核。
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
from typing import Any

from .content_completeness import MERGEABLE_ROLES

VALID_ROLES = frozenset({"main", "extra", "prequel", "sequel", "spinoff", "fanwork", "rewrite", "misplaced", "duplicate", "segment", "superset"})
VALID_POSITIONS = frozenset({"before_main", "after_main", "side_story"})

ADJUDICATION_PROMPT_FALLBACK = (
    "你是中文小说书库的组内正文判定助手。输入是同一个初分组里的多本书，每本只提供第二步清洗后保留的不重复内容"
    "（unique_blocks 摘录、章节标题、章节范围、字数），重复章节/重复段落已经剔除不会出现。\n"
    "只根据不重复内容判断：1) 哪本是正文主本；2) 其它每本是 extra/prequel/sequel/spinoff/fanwork/misplaced/duplicate；"
    "3) 同书不同版本的合并方案（primary + append_files + exclude_files）；4) 有没有放错组的书。\n"
    "只有 main/duplicate/segment/superset 属于同一本书的不同版本，参与最完整本合并；extra/prequel/sequel/spinoff/rewrite/fanwork/misplaced 保持独立作品，"
    "绝不放入 append_files、绝不并入正文。append_files 只能出现 main/duplicate/segment/superset，通常为空；分段版本即使章节编号不同，"
    "只要与主本同书，就判 duplicate，完整性算法会按章节并集自动补齐。\n"
    '只输出 JSON：{"canonical_file_id":"f_aaaa","files":[{"file_id":"f_aaaa","role":"main","keep":true,"reason":""}],'
    '"merge_plan":{"primary_file_id":"f_aaaa","append_files":[],"exclude_files":[]},'
    '"misplaced_files":[],"needs_review":false}。\n'
    "所有 file_id 必须来自输入；role 只能取 main/extra/prequel/sequel/spinoff/rewrite/fanwork/misplaced/duplicate/segment/superset；"
    "position 只能取 before_main/after_main/side_story；只有证据不足以判断同书/主本/角色或书名与正文冲突时才 needs_review=true；"
    "不要引用输入里没有的剧情。"
)

DEFAULT_EXCERPT_CHARS_PER_BLOCK = 160
DEFAULT_MAX_BLOCKS_PER_FILE = 6
DEFAULT_MAX_TOTAL_PAYLOAD_CHARS = 9000


def _load_system_prompt(root_dir: pathlib.Path | None) -> str:
    if root_dir is None:
        return ADJUDICATION_PROMPT_FALLBACK
    try:
        from ..paths import config_dir
        from ..system.doctor import load_effective_prompt

        text = load_effective_prompt(config_dir(root_dir), "group_content_adjudication", ADJUDICATION_PROMPT_FALLBACK).strip()
        return text or ADJUDICATION_PROMPT_FALLBACK
    except Exception:
        return ADJUDICATION_PROMPT_FALLBACK


def _file_id_for(source_name: str, idx: int) -> str:
    key = f"{idx}|{source_name}"
    return "f_" + hashlib.sha256(key.encode("utf-8", "ignore")).hexdigest()[:10]


def _ensure_file_entries(group_files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """兼容第二步单本结果（cleaned_text+manifest）与组清单条目（source_name+unique_blocks）."""
    out: list[dict[str, Any]] = []
    for i, item in enumerate(group_files or []):
        if not isinstance(item, dict):
            continue
        manifest = item.get("manifest") if isinstance(item.get("manifest"), dict) else item
        source_name = str(manifest.get("source_name") or item.get("source_name") or f"file_{i + 1}")
        cleaned_text = str(item.get("cleaned_text") or "")
        blocks = manifest.get("unique_blocks") or []
        out.append(
            {
                "file_id": str(item.get("file_id") or manifest.get("file_id") or _file_id_for(source_name, i)),
                "source_name": source_name,
                "cleaned_text": cleaned_text,
                "unique_blocks": blocks if isinstance(blocks, list) else [],
                "removed_blocks": manifest.get("removed_blocks") or [],
                "stats": manifest.get("stats") or {},
                "chapter_coverage": manifest.get("chapter_coverage") or {},
            }
        )
    return out


def _pick_blocks(blocks: list[dict[str, Any]], max_blocks: int) -> list[dict[str, Any]]:
    if len(blocks) <= max_blocks:
        return list(blocks)
    # 首块 + 中段均匀抽样 + 末块，保证既看到开篇也看到后段
    picks = [blocks[0]]
    remaining = max_blocks - 2
    if remaining > 0:
        step = max(1, (len(blocks) - 2) // (remaining + 1))
        idx = 1
        for _ in range(remaining):
            if idx < len(blocks) - 1:
                picks.append(blocks[idx])
            idx += step
    picks.append(blocks[-1])
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for b in picks:
        bid = str(b.get("block_id") or "")
        if bid in seen:
            continue
        seen.add(bid)
        out.append(b)
    return out


def build_adjudication_payload(
    group_files: list[dict[str, Any]],
    *,
    excerpt_chars: int = DEFAULT_EXCERPT_CHARS_PER_BLOCK,
    max_blocks_per_file: int = DEFAULT_MAX_BLOCKS_PER_FILE,
    max_total_chars: int = DEFAULT_MAX_TOTAL_PAYLOAD_CHARS,
) -> dict[str, Any]:
    """只用 unique_blocks 指向的不重复内容构建模型输入；重复内容不进 payload."""
    entries = _ensure_file_entries(group_files)
    files_payload: list[dict[str, Any]] = []
    remaining_budget = max(500, int(max_total_chars))
    for ent in entries:
        lines = ent["cleaned_text"].split("\n") if ent["cleaned_text"] else []
        picked = _pick_blocks(ent["unique_blocks"], max_blocks_per_file)
        block_payloads: list[dict[str, Any]] = []
        removed = ent["removed_blocks"]
        stats = ent["stats"] or {}
        for blk in picked:
            if remaining_budget <= 0:
                break
            lo = max(0, int(blk.get("line_start") or 1) - 1)
            hi = min(len(lines), int(blk.get("line_end") or lo))
            content = re.sub(r"\s+", " ", "\n".join(lines[lo:hi])).strip() if lines and hi > lo else str(blk.get("preview") or "")
            cap = min(int(excerpt_chars), max(60, remaining_budget))
            excerpt = content[:cap]
            remaining_budget -= len(excerpt)
            block_payloads.append(
                {
                    "block_id": blk.get("block_id"),
                    "chapter_title": blk.get("chapter_title") or "",
                    "chars": blk.get("chars") or 0,
                    "excerpt": excerpt,
                }
            )
        all_titles = [str(b.get("chapter_title") or "").strip() for b in ent["unique_blocks"]]
        files_payload.append(
            {
                "file_id": ent["file_id"],
                "source_name": ent["source_name"],
                "cleaned_chars": int(stats.get("cleaned_chars") or 0),
                "unique_block_total": len(ent["unique_blocks"]),
                "chapter_coverage": ent.get("chapter_coverage") or {},
                "chapter_range": {
                    "unique_chapters": len(ent["unique_blocks"]),
                    "first_chapter": all_titles[0] if all_titles else "",
                    "last_chapter": all_titles[-1] if all_titles else "",
                    "leading_titles": [t for t in all_titles[:5] if t],
                    "trailing_titles": [t for t in all_titles[-5:] if t] if len(all_titles) > 5 else [],
                },
                "removed_summary": {
                    "duplicate_chapters": int(stats.get("duplicate_chapters_removed") or 0),
                    "duplicate_paragraphs": int(stats.get("duplicate_paragraphs_removed") or 0),
                    "removed_blocks": len(removed) if isinstance(removed, list) else 0,
                },
                "chapter_titles": all_titles[:20],
                "unique_content_excerpts": block_payloads,
            }
        )
    return {"files": files_payload}


def _empty_decision(error: str = "", note: str = "") -> dict[str, Any]:
    return {
        "ok": False,
        "error": error,
        "note": note,
        "canonical_file_id": "",
        "files": [],
        "merge_plan": {"primary_file_id": "", "append_files": [], "exclude_files": []},
        "misplaced_files": [],
        "needs_review": True,
    }


def _normalize_decision(raw: Any, file_ids: list[str], source_by_id: dict[str, str] | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _empty_decision("invalid_json", "模型未返回合法 JSON，需人工复核")
    valid = set(file_ids)
    needs_review = bool(raw.get("needs_review", False))
    files_out: list[dict[str, Any]] = []
    role_by_id: dict[str, str] = {}
    seen: set[str] = set()
    for item in raw.get("files") or []:
        if not isinstance(item, dict):
            continue
        fid = str(item.get("file_id") or "")
        if fid not in valid or fid in seen:
            continue
        seen.add(fid)
        role = str(item.get("role") or "").strip().lower()
        if role not in VALID_ROLES:
            role = "unknown"
            needs_review = True
        role_by_id[fid] = role
        files_out.append(
            {
                "file_id": fid,
                "role": role,
                "keep": bool(item.get("keep", role not in ("misplaced", "duplicate", "unknown"))),
                "reason": str(item.get("reason") or "").strip()[:200],
            }
        )
    # 模型漏报的文件补为 unknown 并标待复核
    for fid in file_ids:
        if fid not in seen:
            needs_review = True
            files_out.append({"file_id": fid, "role": "unknown", "keep": True, "reason": "模型未判定"})

    misplaced: list[str] = []
    for x in raw.get("misplaced_files") or []:
        fid = str(x.get("file_id") if isinstance(x, dict) else x or "")
        if fid in valid and fid not in misplaced:
            misplaced.append(fid)
    for fid, role in role_by_id.items():
        if role == "misplaced" and fid not in misplaced:
            misplaced.append(fid)

    mp_raw = raw.get("merge_plan") if isinstance(raw.get("merge_plan"), dict) else {}
    primary = str(mp_raw.get("primary_file_id") or raw.get("canonical_file_id") or "")
    if primary not in valid:
        main_ids = [f["file_id"] for f in files_out if f["role"] == "main"]
        primary = main_ids[0] if main_ids else ""
    canonical = str(raw.get("canonical_file_id") or primary or "")
    if canonical not in valid:
        canonical = primary
        if not canonical:
            needs_review = True

    # 如果文件名标明不同分部，不能仅因章号相同合并正文。
    if source_by_id and primary:
        from .raw_file_ledger import sequel_marker

        prim_marker = sequel_marker(source_by_id.get(primary, ""))
        for f_entry in files_out:
            fid = f_entry["file_id"]
            if fid == primary:
                continue
            cand_marker = sequel_marker(source_by_id.get(fid, ""))
            if f_entry["role"] not in MERGEABLE_ROLES or (cand_marker or "1") == (prim_marker or "1"):
                continue
            if not cand_marker:
                needs_review = True
            else:
                f_entry["role"] = "sequel"
                f_entry["keep"] = True
                f_entry["reason"] = (f_entry["reason"] + "；文件名标明是另一部作品").strip("；")
                role_by_id[fid] = "sequel"

    append_files: list[dict[str, Any]] = []
    for ap in mp_raw.get("append_files") or []:
        if not isinstance(ap, dict):
            continue
        fid = str(ap.get("file_id") or "")
        if fid not in valid or fid == primary:
            continue
        file_role = role_by_id.get(fid, "")
        as_role = str(ap.get("as") or ap.get("role") or file_role or "extra").strip().lower()
        if as_role not in VALID_ROLES:
            as_role = "extra"
            needs_review = True
        # 只有同一本书的不同版本(main/duplicate)才可进入合并方案；番外/同人/续作/支线/放错组保持独立作品
        if file_role not in MERGEABLE_ROLES or as_role not in MERGEABLE_ROLES:
            continue
        pos = str(ap.get("position") or "after_main").strip().lower()
        if pos not in VALID_POSITIONS:
            pos = "after_main"
            needs_review = True
        append_files.append(
            {
                "file_id": fid,
                "position": pos,
                "as": as_role,
                "reason": str(ap.get("reason") or "").strip()[:200],
            }
        )
    exclude_files: list[str] = []
    for x in mp_raw.get("exclude_files") or []:
        fid = str(x.get("file_id") if isinstance(x, dict) else x or "")
        if fid in valid and fid != primary and fid not in exclude_files:
            exclude_files.append(fid)
    for fid in misplaced:
        if fid != primary and fid not in exclude_files:
            exclude_files.append(fid)

    if not primary:
        needs_review = True
    return {
        "ok": True,
        "error": "",
        "note": "",
        "canonical_file_id": canonical,
        "files": files_out,
        "merge_plan": {"primary_file_id": primary, "append_files": append_files, "exclude_files": exclude_files},
        "misplaced_files": misplaced,
        "needs_review": needs_review,
    }


def adjudicate_group_contents(
    group_files: list[dict[str, Any]],
    llm: Any,
    *,
    root_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """第三步主入口：给模型看组内各书不重复内容，判定正文/番外/误放/多本合一."""
    entries = _ensure_file_entries(group_files)
    file_ids = [e["file_id"] for e in entries]
    if not entries:
        return _empty_decision("no_files", "组内没有可判定的文件")

    if len(entries) == 1:
        fid = file_ids[0]
        return {
            "ok": True,
            "error": "",
            "note": "single_file_group",
            "canonical_file_id": fid,
            "files": [{"file_id": fid, "role": "main", "keep": True, "reason": "组内仅此一本"}],
            "merge_plan": {"primary_file_id": fid, "append_files": [], "exclude_files": []},
            "misplaced_files": [],
            "needs_review": False,
        }

    if llm is None:
        return _empty_decision("no_llm", "模型不可用，需人工复核")

    payload = build_adjudication_payload(entries)
    try:
        raw_text, _meta = llm.generate_text(
            [
                {"role": "system", "content": _load_system_prompt(root_dir)},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            purpose="group_content_adjudication",
            target=f"组内正文判定（{len(entries)} 本）",
            temperature=0.1,
            max_tokens=1200,
        )
    except Exception as exc:
        return _empty_decision(f"{type(exc).__name__}: {exc}"[:200], "模型调用失败，需人工复核")

    try:
        from ..llm.gateway import salvage_json

        parsed = salvage_json(raw_text) if str(raw_text or "").strip() else {}
    except Exception as exc:
        return _empty_decision(f"parse_error: {type(exc).__name__}"[:200], "模型输出无法解析，需人工复核")
    return _normalize_decision(parsed, file_ids, source_by_id={e['file_id']: e['source_name'] for e in entries})


def write_adjudication_file(result: dict[str, Any], output_path: pathlib.Path | str) -> str:
    path = pathlib.Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)
