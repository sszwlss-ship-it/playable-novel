"""四步流程 v2 · 第三步配套：确定性完整性算法（不靠模型猜哪本最完整）.

职责：
- 只处理同一本书的不同版本（同书异本/重复本），**绝不并入番外、前传、续作、支线、同人、放错组**；
- 以“章节 + 段落并集”计算每个版本的内容覆盖，选出底本并拼出最完整本：
  - 同一章节：补入可对齐的新增段落，改写冲突保留底本并记录；
  - 某版本独有的章节：整章补进最完整本，保证不丢内容；
  - 记录每个版本贡献了哪些章节/段落、是否被完整包含。
"""

from __future__ import annotations

import difflib
import hashlib
import heapq
import re
import unicodedata
from typing import Any

from ..text.chapter_split import (
    chapter_heading_text,
    chapter_sort_key,
    classify_chapter_kind,
    parse_chapter_number,
    parse_chapter_volume,
)

MERGEABLE_ROLES = frozenset({"main", "duplicate", "segment", "superset"})
NON_MERGE_ROLES = frozenset(
    {"extra", "prequel", "sequel", "spinoff", "fanwork", "rewrite", "misplaced"}
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _sha(text: str) -> str:
    return hashlib.sha256(_norm(text).encode("utf-8", "ignore")).hexdigest()[:16]


def _chapter_key(title: str, idx: int, current_volume: int = 1) -> str:
    """三元复合章节键：v{vol}|{kind}|{no}；多卷重新编号不再互相吞章，序章天然排在第 1 章前."""
    normalized = unicodedata.normalize("NFKC", chapter_heading_text(title))
    vol = parse_chapter_volume(normalized) or max(1, int(current_volume or 1))
    kind = classify_chapter_kind(normalized)
    clean_title = re.sub(
        r"^\s*(?:番外(?:篇)?|后记|特典|IF线|外传|楔子|序章|序言|引子|卷首序篇|卷首引文)\s*",
        "",
        normalized,
    )
    number = parse_chapter_number(clean_title) if clean_title != normalized.strip() else parse_chapter_number(normalized)
    if number is None:
        number = parse_chapter_number(normalized)
    if number is not None:
        return f"v{vol}|{kind}|{int(number)}"
    compact = re.sub(r"[\W_]+", "", normalized, flags=re.UNICODE).lower()
    return f"v{vol}|{kind}|t:{compact}" if compact else f"v{vol}|{kind}|__chapter_{idx}"


def _para_alignment_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"[\W_]+", "", normalized, flags=re.UNICODE).lower()


def _chapter_sort_key(key: str, first_seen: int) -> tuple[int, int, int, int, str]:
    parts = key.split("|", 2)
    kind_rank = {"prologue": 0, "main": 1, "extra": 2}
    if len(parts) == 3 and parts[0].startswith("v"):
        try:
            vol = int(parts[0][1:])
        except ValueError:
            vol = 0
        kr = kind_rank.get(parts[1], 1)
        raw_no = parts[2]
        if raw_no.isdigit():
            return vol, kr, int(raw_no), first_seen, key
        return vol, kr, 10**12, first_seen, key
    number = int(key[2:]) if key.startswith("n:") and key[2:].isdigit() else 10**12
    return 0, 1, number, first_seen, key


def _ordered_chapter_keys(items: list[dict[str, Any]], ranked: list[int]) -> tuple[list[str], dict[str, str]]:
    """用各版本相邻章节关系做拓扑排序；无编号章节依靠前后锚点落位，编号章按章号兜底."""
    titles: dict[str, str] = {}
    first_seen: dict[str, int] = {}
    outgoing: dict[str, set[str]] = {}
    indegree: dict[str, int] = {}
    sequence = 0
    for pos in ranked:
        previous = ""
        for block in items[pos]["blocks"]:
            key = block["key"]
            if key not in titles:
                titles[key] = block["title"]
                first_seen[key] = sequence
                sequence += 1
                outgoing[key] = set()
                indegree[key] = 0
            if previous and previous != key and key not in outgoing[previous]:
                outgoing[previous].add(key)
                indegree[key] += 1
            previous = key
    ready = [( _chapter_sort_key(key, first_seen[key]), key) for key, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    ordered: list[str] = []
    emitted: set[str] = set()
    while len(emitted) < len(indegree):
        if not ready:
            # 异常循环编号也不能让合并失败；按章号/首次出现位置确定性解开。
            remaining = [key for key in indegree if key not in emitted]
            key = min(remaining, key=lambda k: _chapter_sort_key(k, first_seen[k]))
        else:
            _, key = heapq.heappop(ready)
        if key in emitted:
            continue
        emitted.add(key)
        ordered.append(key)
        for nxt in sorted(outgoing.get(key) or set()):
            indegree[nxt] = max(0, indegree[nxt] - 1)
            if indegree[nxt] == 0 and nxt not in emitted:
                heapq.heappush(ready, (_chapter_sort_key(nxt, first_seen[nxt]), nxt))
    return ordered, titles


def _similar_paragraph(a: str, b: str) -> bool:
    """只合并对齐窗口内高度近似的段落，避免误吞正文里正常重复的短对话."""
    ka, kb = _para_alignment_key(a), _para_alignment_key(b)
    if ka == kb:
        return True
    if min(len(ka), len(kb)) < 24:
        return False
    if min(len(ka), len(kb)) / max(len(ka), len(kb)) < 0.94:
        return False
    return difflib.SequenceMatcher(None, ka, kb, autojunk=False).ratio() >= 0.975


def _merge_paragraph_variant(
    current: list[str],
    current_owners: list[str],
    variant: list[str],
    variant_owner: str,
    conflicts: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """补入独立新增段落；遇到两版改写同一位置时保留底本。"""
    current_keys = [_para_alignment_key(p) for p in current]
    variant_keys = [_para_alignment_key(p) for p in variant]
    matcher = difflib.SequenceMatcher(None, current_keys, variant_keys, autojunk=False)
    out: list[str] = []
    owners: list[str] = []

    def emit(text: str, owner: str) -> None:
        out.append(text)
        owners.append(owner)

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                emit(current[i1 + offset], current_owners[i1 + offset])
            continue
        if tag == "delete":
            for offset in range(i2 - i1):
                emit(current[i1 + offset], current_owners[i1 + offset])
            continue
        if tag == "replace":
            # 同一段正文可能在另一版本被拆成多行。完整内容相同就沿用底本的段落。
            if "".join(current_keys[i1:i2]) == "".join(variant_keys[j1:j2]):
                for idx in range(i1, i2):
                    emit(current[idx], current_owners[idx])
                continue
            for offset in range(max(i2 - i1, j2 - j1)):
                old_idx, new_idx = i1 + offset, j1 + offset
                if old_idx >= i2:
                    emit(variant[new_idx], variant_owner)
                    continue
                if new_idx >= j2:
                    emit(current[old_idx], current_owners[old_idx])
                    continue
                old_key, new_key = current_keys[old_idx], variant_keys[new_idx]
                long_enough = min(len(old_key), len(new_key)) >= 12
                if long_enough and old_key in new_key:
                    emit(variant[new_idx], variant_owner)
                    continue
                emit(current[old_idx], current_owners[old_idx])
                if long_enough and new_key in old_key:
                    continue
                if long_enough and difflib.SequenceMatcher(None, old_key, new_key, autojunk=False).ratio() >= 0.8:
                    conflicts.append({
                        "base_file_id": current_owners[old_idx],
                        "incoming_file_id": variant_owner,
                        "base_excerpt": current[old_idx][:160],
                        "incoming_excerpt": variant[new_idx][:160],
                    })
                    continue
                emit(variant[new_idx], variant_owner)
            continue
        # insert：新增段只与邻近锚点判重，然后插在共同下一段之前。
        for new_text in variant[j1:j2]:
            nearby = current[max(0, i1 - 1) : min(len(current), i2 + 1)]
            if any(_similar_paragraph(new_text, old_text) for old_text in nearby):
                continue
            emit(new_text, variant_owner)
    return out, owners


def _split_blocks(cleaned_result: dict[str, Any]) -> list[dict[str, Any]]:
    """读取第二步产物：按 manifest.unique_blocks 提取每章正文行，形成章节列表."""
    manifest = cleaned_result.get("manifest") if isinstance(cleaned_result.get("manifest"), dict) else cleaned_result
    lines = str(cleaned_result.get("cleaned_text") or "").split("\n")
    blocks: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    current_volume = 1
    for i, blk in enumerate(manifest.get("unique_blocks") or []):
        if not isinstance(blk, dict):
            continue
        lo = max(0, int(blk.get("line_start") or 1) - 1)
        hi = min(len(lines), int(blk.get("line_end") or lo))
        seg = lines[lo:hi] if lines else []
        title = str(blk.get("chapter_title") or "").strip()
        explicit_vol = parse_chapter_volume(title)
        current_volume = explicit_vol or int(blk.get("volume_no") or current_volume)
        # 去掉章题行，只把正文段落纳入合并
        if seg and chapter_heading_text(seg[0]) == title:
            body = seg[1:]
        else:
            body = seg
        paragraphs = [ln.strip() for ln in body if ln.strip()]
        key = _chapter_key(title, i, current_volume)
        if key in seen_keys:
            # 原稿本身重号时保留两段正文，不能把同一个文件内的两章当作版本冲突。
            key = f"{key}|repeat:{_para_alignment_key(title)}"
            if key in seen_keys:
                key = f"{key}|{i}"
        seen_keys.add(key)
        blocks.append(
            {
                "key": key,
                "title": title,
                "paragraphs": paragraphs,
                "chars": sum(len(_norm(p)) for p in paragraphs),
                "sha": _sha("\n".join(paragraphs)),
            }
        )
    return blocks


def merge_most_complete(
    cleaned_results: list[dict[str, Any]],
    *,
    file_roles: dict[str, str] | None = None,
    file_ids: list[str] | None = None,
) -> dict[str, Any]:
    """在同一本书的多个版本中选/拼出最完整本（排除番外/同人/放错组）。

    cleaned_results：第二步产物列表（每项含 source_name/cleaned_text/manifest）。
    file_roles：{file_id: role}；file_ids：与 cleaned_results 一一对应的稳定 file_id。
    """
    roles = dict(file_roles or {})
    items: list[dict[str, Any]] = []
    for idx, res in enumerate(cleaned_results or []):
        manifest = res.get("manifest") if isinstance(res.get("manifest"), dict) else res
        source_name = str(manifest.get("source_name") or res.get("source_name") or f"file_{idx + 1}")
        fid = str((file_ids or [None] * len(cleaned_results))[idx] or res.get("file_id") or f"f_{idx + 1}")
        blocks = _split_blocks(res)
        total_chars = sum(b["chars"] for b in blocks)
        items.append(
            {
                "file_id": fid,
                "source_name": source_name,
                "role": roles.get(fid, "main"),
                "blocks": blocks,
                "total_chars": total_chars,
                "cleaned_result": res,
            }
        )

    included = [it for it in items if it["role"] in MERGEABLE_ROLES]
    excluded = [
        {
            "file_id": it["file_id"],
            "source_name": it["source_name"],
            "role": it["role"],
            "reason": "番外/同人/续作/放错组不并入正文" if it["role"] in NON_MERGE_ROLES else "非正文版本",
        }
        for it in items
        if it["role"] not in MERGEABLE_ROLES
    ]
    if not included:
        return {
            "ok": False,
            "error": "no_mergeable_versions",
            "merged_text": "",
            "merged_manifest": {},
            "base_file_id": "",
            "included_files": [],
            "excluded_files": excluded,
            "stats": {"same_work_versions": 0, "merged_chapters": 0, "merged_chars": 0},
        }

    # 底本：去重后有效字数最多、章节数最多、其次文件顺序靠前者
    ranked = sorted(
        range(len(included)),
        key=lambda i: (-included[i]["total_chars"], -len(included[i]["blocks"]), i),
    )

    chapter_order, chapter_titles = _ordered_chapter_keys(included, ranked)
    variants_by_chapter: dict[str, list[tuple[str, list[str]]]] = {}
    for pos in ranked:
        it = included[pos]
        for blk in it["blocks"]:
            variants_by_chapter.setdefault(blk["key"], []).append((it["file_id"], blk["paragraphs"]))

    merged_blocks: list[dict[str, Any]] = []
    merged_lines: list[str] = []
    # 记录每段、每章首次来源，便于统计每个版本真实贡献
    first_para_owner: dict[str, str] = {}
    chapter_contributors: dict[str, set[str]] = {}
    conflicts: list[dict[str, Any]] = []
    for key in chapter_order:
        chapter_conflicts: list[dict[str, Any]] = []
        variants = variants_by_chapter.get(key) or []
        merged_paras: list[str] = []
        merged_owners: list[str] = []
        for owner, paragraphs in variants:
            if not merged_paras:
                merged_paras = list(paragraphs)
                merged_owners = [owner] * len(paragraphs)
                continue
            merged_paras, merged_owners = _merge_paragraph_variant(
                merged_paras, merged_owners, paragraphs, owner, chapter_conflicts
            )
        conflicts.extend({"chapter_title": chapter_titles[key], **conflict} for conflict in chapter_conflicts)
        for paragraph, owner in zip(merged_paras, merged_owners):
            first_para_owner.setdefault(_norm(paragraph), owner)
        chapter_contributors[key] = set(merged_owners)
        title = chapter_titles[key]
        block_id = f"mb_{len(merged_blocks) + 1:04d}"
        block_lines: list[str] = []
        if title:
            block_lines.append(title)
        block_lines.extend(merged_paras)
        out_start = len(merged_lines) + 1
        merged_lines.extend(block_lines)
        out_end = len(merged_lines)
        merged_blocks.append(
            {
                "block_id": block_id,
                "kind": "chapter",
                "chapter_title": title,
                "line_start": out_start,
                "line_end": out_end,
                "chars": sum(len(_norm(p)) for p in merged_paras),
                "sha256": _sha("\n".join(merged_paras)),
                "paragraphs": len(merged_paras),
                "preview": re.sub(r"\s+", " ", "\n".join(block_lines)).strip()[:80],
            }
        )
    # 统计每个版本真实贡献的章节/段落/字符
    contributor_stats: dict[str, dict[str, int]] = {
        it["file_id"]: {"chapters_contributed": 0, "paragraphs_contributed": 0, "chars_contributed": 0}
        for it in included
    }
    for nk, owner in first_para_owner.items():
        contributor_stats[owner]["paragraphs_contributed"] += 1
        contributor_stats[owner]["chars_contributed"] += len(nk)
    for owners in chapter_contributors.values():
        for owner in owners:
            contributor_stats[owner]["chapters_contributed"] += 1

    merged_text = "\n".join(merged_lines)
    base = included[ranked[0]]
    merged_chars = sum(b["chars"] for b in merged_blocks)

    # 每个候选版本相对最完整本的覆盖率
    all_para_norm = set(first_para_owner.keys())
    coverage: list[dict[str, Any]] = []
    for it in included:
        own = {_norm(p) for blk in it["blocks"] for p in blk["paragraphs"] if _norm(p)}
        cov = len(own & all_para_norm) / max(1, len(all_para_norm))
        is_superset = len(own) > 0 and own == all_para_norm
        coverage.append(
            {
                "file_id": it["file_id"],
                "source_name": it["source_name"],
                "cleaned_chars": it["total_chars"],
                "paragraphs": len(own),
                "coverage_of_most_complete": round(cov, 4),
                "is_most_complete_alone": bool(is_superset),
                "contributed": contributor_stats.get(it["file_id"], {}),
            }
        )

    merged_manifest = {
        "version": "flow-v2.step3-most-complete",
        "title_policy": "book_title_unchanged",
        "base_file_id": base["file_id"],
        "included_files": [it["file_id"] for it in included],
        "excluded_files": excluded,
        "stats": {
            "same_work_versions": len(included),
            "merged_chapters": len(merged_blocks),
            "merged_paragraphs": len(first_para_owner),
            "merged_chars": merged_chars,
            "extra_or_other_versions_excluded": len(excluded),
            "conflicting_replacements": len(conflicts),
        },
        "unique_blocks": merged_blocks,
        "conflicts": conflicts,
        "coverage": coverage,
        "merged_text_sha256": _sha(merged_text),
    }
    return {
        "ok": True,
        "error": "",
        "merged_text": merged_text,
        "merged_manifest": merged_manifest,
        "base_file_id": base["file_id"],
        "base_source_name": base["source_name"],
        "included_files": [it["file_id"] for it in included],
        "excluded_files": excluded,
        "coverage": coverage,
        "stats": merged_manifest["stats"],
        "needs_review": bool(conflicts),
    }
