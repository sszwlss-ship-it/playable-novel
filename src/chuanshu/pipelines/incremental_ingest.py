"""跨天增量入库：raw_files 账本幂等 + work_groups 召回（已上架老组 / waiting_base 残卷组）+ 增量合本.

流程：
1. 进来的每个 .txt/.md 先算 sha256 查 raw_files，已存在直接幂等跳过；
2. 新文件解码、清洗、提取书名主干 title_stem 与 4 个 LSH 采样桶；
3. 去 work_groups 同时检索已上架老书组和挂单残卷组；
4. 命中且角色为 main/duplicate/segment/superset → 并入该组重新编译合本（走章节级脏标记增量重算）；
5. 未命中且缺第 1 章、库里也没有底本（过滤四位年份文件名误判）→ waiting_base 隐藏挂单 + 系统提醒；
6. 其余未命中文件交给四步 v2 批处理初分组。
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
from typing import Any

from ..ids import new_id, sha256_bytes, sha256_text
from ..storage.db import utc_now_iso
from ..text.decode import decode_novel_bytes_traced
from ..text.chapter_split import split_trailing_extras
from .content_completeness import MERGEABLE_ROLES, merge_most_complete
from .content_dedup_manifest import (
    clean_content_and_build_manifest,
    is_year_like_filename,
    write_manifest_files,
)
from .incremental_merge import rebuild_edition_content
from .raw_file_ledger import (
    clean_title_stem,
    compute_sample_buckets,
    find_matching_groups,
    get_raw_file,
    register_raw_file,
    should_be_waiting_base,
    update_raw_file,
)

YEARS_RE = re.compile(r"(?:^|\D)(20[12]\d)(?:\D|$)")


def decode_raw_bytes(name: str, raw: bytes) -> str:
    try:
        text, _enc, _trace = decode_novel_bytes_traced(raw, filename=name)
        return text
    except Exception:
        for enc in ("utf-8", "gb18030", "big5"):
            try:
                return raw.decode(enc)
            except Exception:
                continue
        return raw.decode("utf-8", errors="ignore")


def _detect_standalone_kind(filename: str) -> str:
    """识别独立成书的尾部番外/独立番外/前传/续作（不混入正本正文）."""
    text = pathlib.Path(str(filename or "")).stem
    if re.search(r"(?:番外(?:篇)?|后记|特典|IF线|外传)(?:[\s_\-—·]|$)", text, re.IGNORECASE):
        return "extra"
    if re.search(r"(?:前传|前篇|序传)(?:[\s_\-—·]|$)", text):
        return "prequel"
    from .raw_file_ledger import sequel_marker

    if sequel_marker(filename) not in ("", "1"):
        return "sequel"
    return ""


def _guess_role(filename: str, coverage: dict[str, Any], cleaned_chars: int, existing_chars: int, has_base: bool) -> str:
    name = str(filename or "")
    low = name.casefold()
    if re.search(r"加料|未删减|完整版|精校|全集|修订|更新版|superset|uncut", low):
        return "superset"
    if should_be_waiting_base(name, coverage, group_has_base=has_base):
        return "segment"
    if bool(coverage.get("missing_front")) and has_base:
        return "segment"
    if existing_chars > 0 and cleaned_chars > int(existing_chars * 1.08):
        return "superset"
    if has_base and cleaned_chars <= existing_chars:
        return "duplicate"
    return "main"


def prepare_ledger_entry(raw_bytes: bytes, filename: str, out_dir: pathlib.Path) -> dict[str, Any]:
    text = decode_raw_bytes(filename, raw_bytes)
    sha = sha256_bytes(raw_bytes)
    cleaned = clean_content_and_build_manifest(text, source_name=filename)
    clean_text = str(cleaned.get("cleaned_text") or "")
    buckets = compute_sample_buckets(clean_text or text)
    title_stem = clean_title_stem(filename)
    paths = write_manifest_files(cleaned, out_dir / "files" / sha)
    return {
        "sha256": sha,
        "filename": filename,
        "raw_bytes": raw_bytes,
        "byte_size": len(raw_bytes),
        "text": text,
        "cleaned_text": clean_text,
        "manifest": cleaned.get("manifest") or {},
        "stats": cleaned.get("stats") or {},
        "coverage": (cleaned.get("manifest") or {}).get("chapter_coverage") or {},
        "title_stem": title_stem,
        "buckets": buckets,
        "clean_path": paths.get("clean_path", ""),
        "manifest_path": paths.get("manifest_path", ""),
        "cleaned_chars": len(clean_text),
    }


def _ensure_series(conn: Any, series_id: str, name: str) -> str:
    if not series_id:
        series_id = new_id("series")
    conn.execute(
        "INSERT OR IGNORE INTO series(series_id, name, channel) VALUES (?, ?, 'webnovel')",
        (series_id, name),
    )
    return series_id


def _read_clean_text(path: str, fallback: str = "") -> str:
    try:
        p = pathlib.Path(path)
        if path and p.is_file():
            return p.read_text(encoding="utf-8")
    except OSError:
        pass
    return fallback


def _existing_group_members(conn: Any, group_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM work_group_files WHERE group_id = ? ORDER BY merged DESC, file_id ASC", (group_id,)
    ).fetchall()]


def _write_provenance_edition(
    conn: Any,
    blobs: Any,
    *,
    work_id: str,
    canonical_edition_id: str,
    filename: str,
    raw_sha: str,
    clean_text: str,
    role: str,
) -> str:
    """为并入正本的原始版本文件保留溯源 edition 记录（editions 版本列表即产物1溯源清单）."""
    row = conn.execute(
        "SELECT edition_id FROM editions WHERE work_id = ? AND original_filename = ? AND raw_sha256 = ? LIMIT 1",
        (work_id, filename, raw_sha),
    ).fetchone()
    if row:
        return str(row["edition_id"])
    if blobs is None:
        return ""
    clean_sha = blobs.put_bytes(clean_text.encode("utf-8"), media_type="text/plain", ext="txt")
    eid = new_id("ed")
    edition_role = "uncut_superset" if role == "superset" else ("subset" if role == "segment" else "duplicate")
    conn.execute(
        """INSERT INTO editions
           (edition_id, work_id, original_filename, encoding, raw_sha256, clean_sha256, clean_rules_json,
            char_count, line_count, chapter_count, edition_role, absorbed_into_id)
           VALUES (?, ?, ?, 'utf-8', ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            eid,
            work_id,
            filename,
            raw_sha,
            clean_sha,
            json.dumps({"source": "incremental_merge", "role": role}, ensure_ascii=False),
            len(clean_text),
            clean_text.count("\n") + 1,
            0,
            edition_role,
            canonical_edition_id,
        ),
    )
    return eid


def ingest_into_matched_group(
    db: Any,
    blobs: Any,
    exts: Any,
    group: dict[str, Any],
    entry: dict[str, Any],
    *,
    out_dir: pathlib.Path,
    root_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """把新文件并入命中的 work_group 并重新编译合本；如为残卷组首次拿到底本则扶正上架."""
    from .flow_v2_pipeline import _create_work_with_attached_extras, _write_group_outputs, _display_title

    now = utc_now_iso()
    gid = str(group["group_id"])
    conn_ro = db.read_conn()
    existing_files = _existing_group_members(conn_ro, gid)
    canonical_work_id = str(group.get("canonical_work_id") or "")
    canonical_row = None
    if canonical_work_id:
        canonical_row = conn_ro.execute(
            "SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (canonical_work_id,)
        ).fetchone()
    if canonical_row is None:
        row_by_group = conn_ro.execute(
            "SELECT work_id FROM works WHERE deleted_at IS NULL AND work_id IN (?)",
            (canonical_work_id or "__none__",),
        ).fetchone()
        canonical_row = row_by_group
    canonical_is_waiting = canonical_row is not None and str(canonical_row["group_status"] or "") == "waiting_base"
    has_base = canonical_row is not None and bool(canonical_row["active_edition_id"]) and not canonical_is_waiting
    file_id = "raw_" + entry["sha256"][:12]

    # 齿轮2契约：命中同书系的独立番外/前传/续作不混入正本，独立成书并挂同一书系
    standalone_kind = _detect_standalone_kind(entry["filename"]) if has_base else ""
    if standalone_kind and canonical_row is not None:
        from .flow_v2_pipeline import _create_work_with_attached_extras, _display_title
        from .universes import series_order_for

        series_id = str(group.get("series_id") or canonical_row["series_id"] or "")
        if not series_id:
            series_id = new_id("series")
        existing_count = int(conn_ro.execute(
            "SELECT COUNT(*) c FROM works WHERE series_id = ? AND work_kind = ? AND deleted_at IS NULL",
            (series_id, standalone_kind),
        ).fetchone()["c"] or 0)
        order = series_order_for(standalone_kind, existing_count)
        kind_title = _display_title(entry["filename"])
        with db.write() as conn:
            _ensure_series(conn, series_id, f"{_display_title(str(canonical_row['title'] or kind_title))}书系")
            created = _create_work_with_attached_extras(
                conn,
                db,
                blobs,
                exts,
                allow_split=False,
                title=kind_title,
                source_name=entry["filename"],
                raw_sha=entry["sha256"],
                clean_text=entry["cleaned_text"],
                work_kind=standalone_kind,
                edition_role="variant",
                series_id=series_id,
                series_name=f"{_display_title(str(canonical_row['title'] or kind_title))}书系",
                is_series_main=False,
                group_status="confirmed",
                series_order=order,
            )
            new_work_id = str(created[0]["work_id"])
            relation_type = {"extra": "extra_of", "prequel": "prequel_of", "sequel": "sequel_of"}[standalone_kind]
            conn.execute(
                """INSERT INTO work_relations(relation_id, work_id, related_work_id, relation_type, confidence, evidence_json, source, status, created_at)
                   VALUES (?, ?, ?, ?, 0.9, '{}', 'incremental_ingest', 'confirmed', ?)""",
                (new_id("rel"), new_work_id, str(canonical_row["work_id"]), relation_type, now),
            )
            register_raw_file(
                conn,
                sha256=entry["sha256"],
                filename=entry["filename"],
                title_stem=entry["title_stem"],
                buckets=entry["buckets"],
                byte_size=entry["byte_size"],
                char_count=len(entry["text"]),
                group_id=gid,
                role=standalone_kind,
                status="grouped",
            )
            update_raw_file(conn, entry["sha256"], group_id=gid, role=standalone_kind, status="grouped")
            conn.execute(
                """INSERT OR REPLACE INTO work_group_files
                   (group_id, file_id, source_name, role, merged, cleaned_chars, manifest_path, clean_path, reason, sha256, created_at)
                   VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)""",
                (
                    gid,
                    file_id,
                    entry["filename"],
                    standalone_kind,
                    int(entry["cleaned_chars"]),
                    entry["manifest_path"],
                    entry["clean_path"],
                    "独立番外/前传/续作：挂入同一书系，不混入正本正文",
                    entry["sha256"],
                    now,
                ),
            )
            conn.execute("UPDATE work_groups SET updated_at = ? WHERE group_id = ?", (now, gid))
        item = created[0]
        item.update(
            {
                "group_id": gid,
                "role": standalone_kind,
                "status": "separate_work",
                "series_id": series_id,
                "series_order": order,
                "canonical_work_id": str(canonical_row["work_id"]),
            }
        )
        return {
            "items": [item],
            "matched_group": gid,
            "dirty_stats": {},
            "retired_waiting": [],
            "merged_paths": {},
            "series_id": series_id,
            "work_id": new_work_id,
        }

    existing_chars = max((int(f.get("cleaned_chars") or 0) for f in existing_files), default=0)
    role = _guess_role(entry["filename"], entry["coverage"], int(entry["cleaned_chars"]), existing_chars, has_base)
    if role not in MERGEABLE_ROLES:
        role = "duplicate"

    # 读取所有组内成员（含历史成员）的清洗正文作为合本输入
    member_payloads: list[dict[str, Any]] = []
    role_map: dict[str, str] = {}
    seen_file_ids: set[str] = set()
    for f in existing_files:
        fid = str(f.get("file_id") or "")
        text = _read_clean_text(str(f.get("clean_path") or ""))
        if not fid or not text.strip():
            continue
        seen_file_ids.add(fid)
        role_map[fid] = str(f.get("role") or "main")
        manifest: dict[str, Any] = {"source_name": str(f.get("source_name") or ""), "unique_blocks": []}
        mpath = str(f.get("manifest_path") or "")
        if mpath:
            try:
                loaded = json.loads(pathlib.Path(mpath).read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    manifest = loaded
            except (OSError, ValueError):
                pass
        if not manifest.get("unique_blocks"):
            try:
                rebuilt = clean_content_and_build_manifest(text, source_name=str(f.get("source_name") or entry["filename"]))
                manifest = rebuilt.get("manifest") or manifest
            except Exception:
                pass
        member_payloads.append(
            {
                "file_id": fid,
                "cleaned_text": text,
                "manifest": manifest,
            }
        )
    if file_id not in seen_file_ids:
        role_map[file_id] = role
        member_payloads.append(
            {
                "file_id": file_id,
                "cleaned_text": entry["cleaned_text"],
                "manifest": entry["manifest"],
            }
        )

    merged = merge_most_complete(member_payloads, file_roles=role_map, file_ids=[m["file_id"] for m in member_payloads])
    merged_text = str(merged.get("merged_text") or "") if merged.get("ok") else ""
    needs_review = bool(merged.get("needs_review")) or not bool(merged.get("ok"))
    base_file_id = str(merged.get("base_file_id") or "")
    included = list(merged.get("included_files") or [])
    excluded = list(merged.get("excluded_files") or [])
    decision = {
        "ok": bool(merged.get("ok")),
        "canonical_file_id": base_file_id,
        "files": [{"file_id": fid, "role": member_role} for fid, member_role in role_map.items()],
        "merge_plan": {
            "primary_file_id": base_file_id,
            "append_files": [
                {"file_id": fid, "position": "auto", "as": role_map[fid], "reason": "按章节和段落对齐"}
                for fid in included if fid != base_file_id
            ],
            "exclude_files": [item["file_id"] for item in excluded],
        },
        "misplaced_files": [item["file_id"] for item in excluded if item["role"] == "misplaced"],
        "needs_review": needs_review,
        "merge_conflict_count": int((merged.get("stats") or {}).get("conflicting_replacements") or 0),
        "merge_conflict_examples": ((merged.get("merged_manifest") or {}).get("conflicts") or [])[:5],
    }
    merged_paths = _write_group_outputs(out_dir, gid, decision, merged if merged.get("ok") else None)
    file_status = "needs_review" if needs_review else "merged"

    # 如果未合并成功但新文件本身含第 1 章，退化为用新文件正文直接建/更新
    if not merged_text.strip():
        merged_text = entry["cleaned_text"]

    base_title = _display_title(entry["filename"]) if not existing_files else _display_title(str(existing_files[0].get("source_name") or entry["filename"]))
    series_id = str(group.get("series_id") or "")
    items: list[dict[str, Any]] = []
    dirty_stats: dict[str, Any] = {}
    retired_waiting: list[str] = []

    with db.write() as conn:
        # 记录本文件入组
        conn.execute(
            """INSERT INTO work_group_files
               (group_id, file_id, source_name, role, merged, cleaned_chars, manifest_path, clean_path, reason, sha256, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(group_id, file_id) DO UPDATE SET
                 role = excluded.role, merged = excluded.merged, cleaned_chars = excluded.cleaned_chars,
                 clean_path = excluded.clean_path, manifest_path = excluded.manifest_path,
                 reason = excluded.reason, sha256 = excluded.sha256""",
            (
                gid,
                file_id,
                entry["filename"],
                role,
                int(not needs_review),
                int(entry["cleaned_chars"]),
                entry["manifest_path"],
                entry["clean_path"],
                "重叠章节有不同写法，等待确认" if needs_review else "跨天增量命中已有组，直接并入合本",
                entry["sha256"],
                now,
            ),
        )
        register_raw_file(
            conn,
            sha256=entry["sha256"],
            filename=entry["filename"],
            title_stem=entry["title_stem"],
            buckets=entry["buckets"],
            byte_size=entry["byte_size"],
            char_count=len(entry["text"]),
            group_id=gid,
            role=role,
            status="grouped" if needs_review else "merged",
        )
        update_raw_file(conn, entry["sha256"], group_id=gid, role=role, status="grouped" if needs_review else "merged")

        if needs_review:
            conn.execute(
                """UPDATE work_groups SET status = 'needs_review', needs_review = 1,
                   summary_json = json_set(summary_json, '$.decision', json(?), '$.merged', json(?)),
                   updated_at = ? WHERE group_id = ?""",
                (
                    json.dumps(decision, ensure_ascii=False),
                    json.dumps({"stats": merged.get("stats") or {}, **merged_paths}, ensure_ascii=False),
                    now, gid,
                ),
            )
            return {
                "items": [{
                    "work_id": canonical_work_id,
                    "title": base_title,
                    "filename": entry["filename"],
                    "group_id": gid,
                    "status": file_status,
                    "role": role,
                    "reason": "版本内容存在冲突，已保留原稿，等待确认",
                }],
                "matched_group": gid,
                "dirty_stats": {},
                "retired_waiting": [],
                "merged_paths": merged_paths,
                "series_id": series_id,
                "work_id": canonical_work_id,
            }

        if canonical_row is not None and canonical_row["active_edition_id"] and not canonical_is_waiting:
            work_id = str(canonical_row["work_id"])
            edition_id = str(canonical_row["active_edition_id"])
            old_clean = ""
            if canonical_row["work_id"] and blobs is not None:
                ed = conn.execute("SELECT clean_sha256 FROM editions WHERE edition_id = ?", (edition_id,)).fetchone()
                if ed and ed["clean_sha256"]:
                    try:
                        old_clean = blobs.read_text(ed["clean_sha256"])
                    except Exception:
                        old_clean = ""
            from ..text.sketch import compute_oph_sketch

            clean_sha = blobs.put_bytes(merged_text.encode("utf-8"), media_type="text/plain", ext="txt") if blobs is not None else ""
            sketch = compute_oph_sketch(merged_text)
            conn.execute(
                """UPDATE editions
                   SET clean_sha256 = ?, oph_sketch = ?, char_count = ?, line_count = ?, edition_role = 'spine', absorbed_into_id = NULL
                   WHERE edition_id = ?""",
                (clean_sha, sketch, len(merged_text), merged_text.count("\n") + 1, edition_id),
            )
            _write_provenance_edition(
                conn,
                blobs,
                work_id=work_id,
                canonical_edition_id=edition_id,
                filename=entry["filename"],
                raw_sha=entry["sha256"],
                clean_text=entry["cleaned_text"],
                role=role,
            )
            dirty_stats = rebuild_edition_content(
                conn,
                db,
                edition_id,
                work_id,
                merged_text,
                old_text=old_clean,
            )
            conn.execute(
                "UPDATE editions SET chapter_count = ?, char_count = ?, line_count = ? WHERE edition_id = ?",
                (int(dirty_stats.get("chapter_count") or 0), len(merged_text), merged_text.count("\n") + 1, edition_id),
            )
            from .raw_file_ledger import parse_raw_filename_meta
            source_names = [entry["filename"], *(f["source_name"] for f in existing_files)]
            authors = (parse_raw_filename_meta(name)["author"] for name in source_names)
            candidate_author = next((author for author in authors if author), "")
            conn.execute(
                "UPDATE works SET group_status = 'confirmed', group_source = 'incremental_merge', is_hidden = 0, author = CASE WHEN COALESCE(author, '') = '' AND ? != '' THEN ? ELSE author END, updated_at = ? WHERE work_id = ?",
                (candidate_author, candidate_author, now, work_id),
            )
            conn.execute(
                "UPDATE work_groups SET status = 'confirmed', needs_review = 0, canonical_work_id = ?, updated_at = ? WHERE group_id = ?",
                (work_id, now, gid),
            )
            items.append(
                {
                    "work_id": work_id,
                    "edition_id": edition_id,
                    "title": str(canonical_row["title"] or base_title),
                    "filename": entry["filename"],
                    "series_id": str(canonical_row["series_id"] or series_id),
                    "status": "merged_incremental",
                    "group_id": gid,
                    "role": role,
                    "dirty_chunks": int(dirty_stats.get("dirty_chunks") or 0),
                    "preserved_chunks": int(dirty_stats.get("preserved_chunks") or 0),
                    "changed_chapters": int(dirty_stats.get("changed_chapters") or 0),
                    "changed_chapter_coords": dirty_stats.get("changed_chapter_coords") or [],
                    "chapter_count": int(dirty_stats.get("chapter_count") or 0),
                    "chunk_count": int(dirty_stats.get("chunk_count") or 0),
                }
            )
        else:
            # 残卷组/尚无正本：用合本正文创建/扶正唯一精编正本
            series_name = f"{base_title}书系"
            series_id = _ensure_series(conn, series_id, series_name)
            created_rows = _create_work_with_attached_extras(
                conn,
                db,
                blobs,
                exts,
                title=base_title,
                source_name=entry["filename"],
                author="",
                raw_sha=entry["sha256"],
                clean_text=merged_text,
                work_kind="main",
                edition_role="spine",
                series_id=series_id,
                series_name=series_name,
                is_series_main=True,
                group_status="confirmed",
                series_order=100,
            )
            main = created_rows[0]
            work_id = main["work_id"]
            _write_provenance_edition(
                conn,
                blobs,
                work_id=work_id,
                canonical_edition_id=main["edition_id"],
                filename=entry["filename"],
                raw_sha=entry["sha256"],
                clean_text=entry["cleaned_text"],
                role=role,
            )
            conn.execute(
                """UPDATE work_groups SET status = 'confirmed', needs_review = 0, group_kind = 'shelved',
                   canonical_work_id = ?, series_id = ?, updated_at = ? WHERE group_id = ?""",
                (work_id, series_id, now, gid),
            )
            # 扶正后把该组原挂单残卷的隐藏作品软删并关闭提醒
            waiting_rows = conn.execute(
                """SELECT w.work_id FROM works w
                   JOIN editions e ON e.edition_id = w.active_edition_id
                   WHERE w.group_status = 'waiting_base' AND w.deleted_at IS NULL
                     AND (e.original_filename IN (SELECT source_name FROM work_group_files WHERE group_id = ?)
                          OR e.raw_sha256 IN (SELECT sha256 FROM work_group_files WHERE group_id = ?))""",
                (gid, gid),
            ).fetchall()
            for wr in waiting_rows:
                oid = str(wr["work_id"])
                if oid == work_id:
                    continue
                conn.execute("UPDATE works SET deleted_at = ?, is_hidden = 1, group_status = 'merged' WHERE work_id = ?", (now, oid))
                conn.execute("UPDATE alerts SET state = 'handled', resolved_at = ? WHERE work_id = ? AND category = 'waiting_base' AND state = 'open'", (now, oid))
                conn.execute("UPDATE review_queue SET status = 'handled', decided_at = ?, decided_by = 'incremental_merge' WHERE target_id = ? AND item_type = 'waiting_base' AND status = 'pending'", (now, oid))
                retired_waiting.append(oid)
            for row in created_rows:
                row["group_id"] = gid
                row["role"] = "main"
                row["status"] = "merged_incremental"
                items.append(row)
    result_main = items[0] if items else {}
    return {
        "items": items,
        "matched_group": gid,
        "dirty_stats": dirty_stats,
        "retired_waiting": retired_waiting,
        "merged_paths": merged_paths,
        "series_id": series_id,
        "work_id": result_main.get("work_id", ""),
    }


def create_waiting_base_work(
    db: Any,
    blobs: Any,
    exts: Any,
    entry: dict[str, Any],
    *,
    group_id: str = "",
) -> dict[str, Any]:
    """缺第1章且库里没有底本：隐藏挂单 waiting_base + 系统提醒（alerts + review_queue）."""
    from .flow_v2_pipeline import _create_work_from_clean_text, _display_title

    now = utc_now_iso()
    title = _display_title(entry["filename"])
    gid = group_id or ("fg_" + hashlib.sha256(f"{entry['sha256']}|waiting".encode()).hexdigest()[:12])
    file_id = "raw_" + entry["sha256"][:12]
    series_id = new_id("series")
    with db.write() as conn:
        _ensure_series(conn, series_id, f"{title}书系")
        info = _create_work_from_clean_text(
            conn,
            db,
            blobs,
            exts,
            title=title,
            source_name=entry["filename"],
            raw_sha=entry["sha256"],
            clean_text=entry["cleaned_text"],
            work_kind="main",
            edition_role="variant",
            series_id=series_id,
            series_name=f"{title}书系",
            is_series_main=False,
            group_status="waiting_base",
            is_hidden=True,
            series_order=100,
        )
        register_raw_file(
            conn,
            sha256=entry["sha256"],
            filename=entry["filename"],
            title_stem=entry["title_stem"],
            buckets=entry["buckets"],
            byte_size=entry["byte_size"],
            char_count=len(entry["text"]),
            group_id=gid,
            role="segment",
            status="waiting_base",
        )
        update_raw_file(conn, entry["sha256"], group_id=gid, role="segment", status="waiting_base")
        conn.execute(
            """INSERT OR REPLACE INTO work_groups
               (group_id, last_run_id, name, status, canonical_file_id, needs_review, summary_json,
                title_stem, sample_buckets_json, group_kind, canonical_work_id, series_id, created_at, updated_at)
               VALUES (?, '', ?, 'waiting_base', '', 0, ?, ?, ?, 'waiting_base', ?, ?, ?, ?)""",
            (
                gid,
                title,
                json.dumps({"waiting_base": True, "coverage": entry["coverage"]}, ensure_ascii=False),
                entry["title_stem"],
                json.dumps(entry["buckets"], ensure_ascii=False),
                info["work_id"],
                series_id,
                now,
                now,
            ),
        )
        conn.execute(
            """INSERT OR REPLACE INTO work_group_files
               (group_id, file_id, source_name, role, merged, cleaned_chars, manifest_path, clean_path, reason, sha256, created_at)
               VALUES (?, ?, ?, 'segment', 0, ?, ?, ?, '缺第1章且无底本，隐藏挂单等待补书', ?, ?)""",
            (
                gid,
                file_id,
                entry["filename"],
                int(entry["cleaned_chars"]),
                entry["manifest_path"],
                entry["clean_path"],
                entry["sha256"],
                now,
            ),
        )
        first_no = int(entry["coverage"].get("first_chapter_no") or 0)
        detail = f"该文件从第 {first_no} 章附近开始，缺少第 1 章至第 {max(1, first_no - 1)} 章；已隐藏挂单，不跑后续产物，等待含开端的同书版本。"
        conn.execute(
            """INSERT INTO alerts(alert_id, level, category, work_id, title, detail, state, created_at)
               VALUES (?, 'warning', 'waiting_base', ?, ?, ?, 'open', ?)""",
            (new_id("alert"), info["work_id"], f"残卷待补：{entry['filename']}", detail, now),
        )
        conn.execute(
            """INSERT INTO review_queue(item_id, item_type, target_type, target_id, reason, payload_json, status, created_at)
               VALUES (?, 'waiting_base', 'work', ?, ?, ?, 'pending', ?)""",
            (
                new_id("review"),
                info["work_id"],
                detail,
                json.dumps({"source_name": entry["filename"], "chapter_coverage": entry["coverage"]}, ensure_ascii=False),
                now,
            ),
        )
    info["group_id"] = gid
    info["role"] = "segment"
    info["status"] = "waiting_base"
    return info


def sync_batch_ledger(
    db: Any,
    entries_by_sha: dict[str, dict[str, Any]],
    flow_result: dict[str, Any],
) -> None:
    """将四步 v2 批处理结果回填到 raw_files 账本与 work_groups 元数据（title_stem/桶/canonical_work/series）."""
    now = utc_now_iso()
    groups = flow_result.get("groups") or []
    with db.write() as conn:
        for g in groups:
            gid = str(g.get("group_id") or "")
            if not gid:
                continue
            files = g.get("files") or []
            base_file = next((f for f in files if f.get("file_id") == g.get("canonical_file_id")), None) or (files[0] if files else {})
            base_name = str((base_file or {}).get("source_name") or "")
            base_entry = entries_by_sha.get(base_file.get("sha256")) or {}
            stem = base_entry.get("title_stem") or clean_title_stem(base_name)
            buckets = base_entry.get("buckets") or []
            applied = g.get("applied") or {}
            work_id = str(applied.get("work_id") or "")
            series_ids = applied.get("series_ids") or []
            series_id = str(series_ids[0] if series_ids else "")
            if not work_id:
                from .flow_v2_pipeline import find_source_edition

                first = files[0] if files else {}
                wrow = find_source_edition(conn, first.get("source_name", ""), first.get("sha256", ""))
                if wrow:
                    work_id = str(wrow["work_id"] or "")
                    series_id = series_id or str(wrow["series_id"] or "")
            if work_id and not series_id:
                row = conn.execute("SELECT series_id FROM works WHERE work_id = ?", (work_id,)).fetchone()
                if row:
                    series_id = str(row["series_id"] or "")
            group_kind = "waiting_base" if g.get("status") == "waiting_base" else "shelved"
            merged_summary = g.get("merged_summary") or {}
            merged_ids = set(str(x) for x in (merged_summary.get("included_files") or []))
            # 组元数据：补齐主干/桶/正本/书系
            conn.execute(
                """UPDATE work_groups SET title_stem = CASE WHEN COALESCE(title_stem,'')='' THEN ? ELSE title_stem END,
                   sample_buckets_json = CASE WHEN COALESCE(sample_buckets_json,'[]') IN ('','[]') THEN ? ELSE sample_buckets_json END,
                   group_kind = ?, canonical_work_id = CASE WHEN COALESCE(canonical_work_id,'')='' THEN ? ELSE canonical_work_id END,
                   series_id = CASE WHEN COALESCE(series_id,'')='' THEN ? ELSE series_id END,
                   updated_at = ? WHERE group_id = ?""",
                (
                    stem,
                    json.dumps(buckets, ensure_ascii=False),
                    group_kind,
                    work_id,
                    series_id,
                    now,
                    gid,
                ),
            )
            for f in files:
                fid = str(f.get("file_id") or "")
                source_name = str(f.get("source_name") or "")
                entry = entries_by_sha.get(f.get("sha256"))
                if not entry:
                    continue
                sha = entry["sha256"]
                if get_raw_file(conn, sha) is None:
                    register_raw_file(
                        conn,
                        sha256=sha,
                        filename=source_name,
                        title_stem=entry["title_stem"],
                        buckets=entry["buckets"],
                        byte_size=entry["byte_size"],
                        char_count=len(entry["text"]),
                    )
                role = str(f.get("role") or "main")
                if g.get("status") == "waiting_base" or f.get("waiting_base"):
                    status = "waiting_base"
                elif fid in merged_ids or len(files) == 1:
                    status = "merged"
                else:
                    status = "grouped"
                update_raw_file(conn, sha, group_id=gid, role=role, status=status)
                conn.execute(
                    """INSERT OR IGNORE INTO work_group_files
                       (group_id, file_id, source_name, role, merged, cleaned_chars, manifest_path, clean_path, reason, sha256, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        gid,
                        fid,
                        source_name,
                        role,
                        1 if fid in merged_ids else 0,
                        int(f.get("cleaned_chars") or 0),
                        str(f.get("manifest_path") or ""),
                        str(f.get("clean_path") or ""),
                        str(f.get("reason") or "")[:300],
                        sha,
                        now,
                    ),
                )
                conn.execute(
                    "UPDATE work_group_files SET sha256 = ?, clean_path = ?, manifest_path = ? WHERE group_id = ? AND file_id = ? AND (COALESCE(sha256,'') = '' OR clean_path = '')",
                    (sha, str(f.get("clean_path") or ""), str(f.get("manifest_path") or ""), gid, fid),
                )
