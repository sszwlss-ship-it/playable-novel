"""章节级脏标记增量重算：合本只重跑 content_sha256 发生变化的章节覆盖的 recap_chunks.

规则：
- chapters 记录每章合并后的 content_sha256；
- 合并引擎完成段落级插补后，只有 content_sha256 发生变化的章节覆盖的 chunks 被标为 dirty（recap_state='stale'）；
- 其余章节的旧 chunks 摘要（recap_title / recap_markdown / approved_digest / quality_score）原样保留，不重跑大模型。
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import unicodedata
from typing import Any

from ..ids import new_id, sha256_text
from ..storage.db import utc_now_iso
from ..text.chapter_split import build_chunks_from_chapters, split_chapters_zero_llm

_RECAP_CARRY_FIELDS = (
    "recap_title",
    "recap_markdown",
    "recap_char_count",
    "recap_state",
    "review_source",
    "approved_digest",
    "quality_score",
    "metrics_json",
)


def _norm_title(title: str) -> str:
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", str(title or "")), flags=re.UNICODE).lower()


def _chapter_identity(volume_no: int, chapter_kind: str, chapter_no: int, title: str) -> str:
    if int(chapter_no or 0) > 0:
        return f"v{int(volume_no or 1)}|{chapter_kind or 'main'}|{int(chapter_no)}"
    return f"t:{_norm_title(title)}"


def _chapter_body_hash(clean_text: str, ch: dict[str, Any]) -> str:
    lines = clean_text.split("\n")
    lo = max(0, int(ch.get("line_start") or 0))
    hi = min(len(lines) - 1, int(ch.get("line_end") or lo))
    seg = lines[lo : hi + 1] if lo <= hi else []
    title = str(ch.get("chapter_title") or "").strip()
    if seg and str(seg[0]).strip() == title:
        seg = seg[1:]
    body = re.sub(r"\s+", "", "\n".join(seg))
    return hashlib.sha256(body.encode("utf-8", "ignore")).hexdigest() if body else hashlib.sha256(f"{title}|{ch.get('chapter_idx')}".encode()).hexdigest()


def _old_chapter_hashes(conn: Any, edition_id: str, old_text: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT chapter_id, chapter_idx, chapter_title, volume_title, line_start, line_end,
                  volume_no, chapter_kind, chapter_no, content_sha256
           FROM chapters WHERE edition_id = ? ORDER BY chapter_idx ASC""",
        (edition_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        digest = str(d.get("content_sha256") or "").strip()
        if not digest and old_text:
            digest = _chapter_body_hash(old_text, d)
        d["content_sha256"] = digest
        out.append(d)
    return out


def _chunk_chapter_key(chapter_hashes: list[str], start: int | None, end: int | None, fallback: str = "") -> str:
    if start is None or end is None:
        return fallback
    lo = max(0, int(start))
    hi = min(len(chapter_hashes) - 1, int(end))
    if hi < lo:
        return fallback
    return sha256_text("|".join(chapter_hashes[lo : hi + 1]))


def rebuild_edition_content(
    conn: Any,
    db: Any,
    edition_id: str,
    work_id: str,
    new_text: str,
    *,
    old_text: str = "",
    target_chars: int | None = None,
    reset_reading: bool = True,
) -> dict[str, Any]:
    """重建版本章节与切片；按章节 content_sha256 只把变化章节覆盖的 chunks 标 dirty。"""
    effective_target = int(
        target_chars
        if target_chars is not None
        else (db.get_settings_dict().get("chunk_target_chars", 38000) if db is not None else 38000)
    )
    new_chapters, _info = split_chapters_zero_llm(new_text)
    old_chapters = _old_chapter_hashes(conn, edition_id, old_text)
    old_chunk_rows = [dict(r) for r in conn.execute(
        "SELECT * FROM chunks WHERE edition_id = ? ORDER BY chunk_idx ASC", (edition_id,)
    ).fetchall()]

    old_hashes = [str(c.get("content_sha256") or "") for c in old_chapters]
    new_hashes = [str(c.get("content_sha256") or "") for c in new_chapters]

    # 按章节三元坐标（或标题指纹）比较新旧正文哈希，找变化章节
    old_by_ident: dict[str, str] = {}
    for c in old_chapters:
        ident = _chapter_identity(int(c.get("volume_no") or 0), str(c.get("chapter_kind") or "main"), int(c.get("chapter_no") or 0), str(c.get("chapter_title") or ""))
        old_by_ident[ident] = str(c.get("content_sha256") or "")
    changed_idxs: set[int] = set()
    changed_coords: list[dict[str, Any]] = []
    for idx, ch in enumerate(new_chapters):
        ident = _chapter_identity(int(ch.get("volume_no") or 1), str(ch.get("chapter_kind") or "main"), int(ch.get("chapter_no") or 0), str(ch.get("chapter_title") or ""))
        old_hash = old_by_ident.get(ident)
        if old_hash is None:
            # 老库章节可能无坐标，退回按标题匹配
            norm = _norm_title(str(ch.get("chapter_title") or ""))
            old_hash = next(
                (str(c.get("content_sha256") or "") for c in old_chapters if _norm_title(str(c.get("chapter_title") or "")) == norm),
                None,
            )
        if old_hash is None or old_hash != str(ch.get("content_sha256") or ""):
            changed_idxs.add(idx)
            changed_coords.append(
                {
                    "chapter_idx": idx,
                    "volume_no": int(ch.get("volume_no") or 1),
                    "chapter_kind": str(ch.get("chapter_kind") or "main"),
                    "chapter_no": int(ch.get("chapter_no") or 0),
                    "chapter_title": str(ch.get("chapter_title") or ""),
                }
            )

    # 旧 chunk 按覆盖章节哈希串建索引
    old_chunk_by_key: dict[str, dict[str, Any]] = {}
    old_chunk_by_range: dict[tuple[int, int], dict[str, Any]] = {}
    for ck in old_chunk_rows:
        key = _chunk_chapter_key(old_hashes, ck.get("chapter_idx_start"), ck.get("chapter_idx_end"), str(ck.get("slice_digest") or ""))
        old_chunk_by_key.setdefault(key, ck)
        s, e = ck.get("chapter_idx_start"), ck.get("chapter_idx_end")
        if s is not None and e is not None:
            old_chunk_by_range[(int(s), int(e))] = ck

    new_chunks = build_chunks_from_chapters(new_text, new_chapters, target_chars=effective_target)

    conn.execute("DELETE FROM chunks WHERE edition_id = ?", (edition_id,))
    conn.execute("DELETE FROM chapters WHERE edition_id = ?", (edition_id,))
    if new_chapters:
        conn.executemany(
            """INSERT INTO chapters
               (chapter_id, edition_id, chapter_idx, volume_title, chapter_title, line_start, line_end, char_count,
                volume_no, chapter_kind, chapter_no, content_sha256, sort_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    new_id("chap"),
                    edition_id,
                    int(ch["chapter_idx"]),
                    ch.get("volume_title", ""),
                    ch["chapter_title"],
                    int(ch["line_start"]),
                    int(ch["line_end"]),
                    int(ch["char_count"]),
                    int(ch.get("volume_no") or 1),
                    str(ch.get("chapter_kind") or "main"),
                    int(ch.get("chapter_no") or 0),
                    str(ch.get("content_sha256") or ""),
                    str(ch.get("sort_key") or ""),
                )
                for ch in new_chapters
            ],
        )

    dirty_chunks = 0
    preserved_chunks = 0
    pending_chunks = 0
    for ck in new_chunks:
        s, e = ck.get("chapter_idx_start"), ck.get("chapter_idx_end")
        chunk_key = _chunk_chapter_key(new_hashes, s, e, str(ck.get("slice_digest") or ""))
        old_ck = old_chunk_by_key.get(chunk_key)
        is_dirty = any((i in changed_idxs) for i in range(int(s or 0), int(e or -1) + 1)) if s is not None and e is not None else True
        base_row = {
            "chunk_id": ck["chunk_id"],
            "edition_id": edition_id,
            "chunk_idx": int(ck["chunk_idx"]),
            "act_no": int(ck["act_no"]),
            "chapter_idx_start": s,
            "chapter_idx_end": e,
            "line_start": int(ck["line_start"]),
            "line_end": int(ck["line_end"]),
            "char_count": int(ck["char_count"]),
            "slice_digest": str(ck["slice_digest"]),
        }
        carry: dict[str, Any] = {}
        if old_ck is not None and not is_dirty:
            # 覆盖章节内容完全未变：原样搬运已跑好的摘要分毫不动
            carry = {k: old_ck.get(k) for k in _RECAP_CARRY_FIELDS}
            preserved_chunks += 1
        elif is_dirty:
            dirty_chunks += 1
            # 优先从覆盖同一章节范围的旧 chunk 保留旧摘要正文作展示，但状态标 dirty(stale) 等待重提炼
            candidate = old_ck or old_chunk_by_range.get((int(s or 0), int(e or -1)))
            if candidate and str(candidate.get("recap_markdown") or "").strip():
                carry = {k: candidate.get(k) for k in _RECAP_CARRY_FIELDS}
                carry["recap_state"] = "stale"
                carry["approved_digest"] = ""
                carry["review_source"] = "none"
            else:
                has_any_recap = any(str(r.get("recap_markdown") or "").strip() for r in old_chunk_rows)
                carry = {"recap_state": "stale" if has_any_recap else "pending"}
        else:
            carry = {"recap_state": "pending"}
            pending_chunks += 1
        for k in _RECAP_CARRY_FIELDS:
            if k not in carry or carry[k] is None:
                carry[k] = {
                    "recap_title": "",
                    "recap_markdown": "",
                    "recap_char_count": 0,
                    "recap_state": "pending",
                    "review_source": "none",
                    "approved_digest": "",
                    "quality_score": None,
                    "metrics_json": "{}",
                }[k]
            elif k == "metrics_json" and not isinstance(carry[k], str):
                carry[k] = json.dumps(carry[k], ensure_ascii=False)
        row = {**base_row, **carry, "updated_at": utc_now_iso()}
        conn.execute(
            """INSERT INTO chunks
               (chunk_id, edition_id, chunk_idx, act_no, chapter_idx_start, chapter_idx_end, line_start, line_end,
                char_count, slice_digest, recap_title, recap_markdown, recap_char_count, recap_state, review_source,
                approved_digest, quality_score, metrics_json, updated_at)
               VALUES (:chunk_id,:edition_id,:chunk_idx,:act_no,:chapter_idx_start,:chapter_idx_end,:line_start,:line_end,
                       :char_count,:slice_digest,:recap_title,:recap_markdown,:recap_char_count,:recap_state,:review_source,
                       :approved_digest,:quality_score,:metrics_json,:updated_at)""",
            row,
        )

    conn.execute(
        "INSERT OR IGNORE INTO reading_state(work_id, edition_id, preferred_mode, last_chunk_idx, last_chapter_idx) VALUES (?, ?, 'dual', 0, 0)",
        (work_id, edition_id),
    )
    if reset_reading:
        conn.execute(
            "UPDATE reading_state SET last_chunk_idx = 0, last_chapter_idx = 0 WHERE edition_id = ?",
            (edition_id,),
        )
    return {
        "chapter_count": len(new_chapters),
        "chunk_count": len(new_chunks),
        "total_chapters": len(new_chapters),
        "changed_chapters": len(changed_idxs),
        "changed_chapter_coords": changed_coords,
        "dirty_chunks": dirty_chunks,
        "preserved_chunks": preserved_chunks,
        "pending_chunks": pending_chunks,
    }


def old_chunks_exist(rows: list[dict[str, Any]]) -> bool:
    return bool(rows)


def mark_chunks_dirty_for_chapters(
    conn: Any,
    edition_id: str,
    changed_chapter_idxs: list[int],
) -> int:
    """只把覆盖指定变化章节的 chunks 标为 dirty(stale)；其余 chunks 不动."""
    if not changed_chapter_idxs:
        return 0
    changed = set(int(x) for x in changed_chapter_idxs)
    rows = conn.execute(
        "SELECT chunk_id, chapter_idx_start, chapter_idx_end FROM chunks WHERE edition_id = ? ORDER BY chunk_idx ASC",
        (edition_id,),
    ).fetchall()
    marked = 0
    for r in rows:
        s, e = r["chapter_idx_start"], r["chapter_idx_end"]
        if s is None or e is None:
            continue
        if any(i in changed for i in range(int(s), int(e) + 1)):
            conn.execute(
                "UPDATE chunks SET recap_state = 'stale', approved_digest = '', review_source = 'none', updated_at = ? WHERE chunk_id = ?",
                (utc_now_iso(), r["chunk_id"]),
            )
            marked += 1
    return marked
