"""四步流程 v2 总编排（干净入口，替代旧编组链路）.

步骤：
1. 原始文件名初分组（不清洗书名）；
2. 每本正文清洗去重 + 生成唯一内容清单 manifest（书名称不变）；
3. 模型只看不重复内容做组内判定（主本/番外/放错/多本合一）；
   随后用确定性完整性算法，在同书不同版本间拼出最完整本（番外/同人/放错组不参与合并）；
4. 落库（只写 flow_v2 三张干净表，大文本只落盘为文件，不往库里堆数组）+ 输出组结果。

组状态：
- confirmed：判定无需复核且已产出最完整本，可供后续跑脉络；
- needs_review：模型失败/证据不足，停止等待人工确认，不自动合并。
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import tempfile
from concurrent.futures import ProcessPoolExecutor
from typing import Any

from ..ids import new_id, sha256_bytes
from ..migration.migrate_flow_v2 import apply as apply_flow_v2_schema
from ..paths import data_dir
from ..storage.db import utc_now_iso
from ..text.decode import decode_novel_bytes_traced
from .content_completeness import merge_most_complete
from .content_dedup_manifest import (
    build_group_manifest,
    clean_content_and_build_manifest,
    write_manifest_files,
)
from .group_content_adjudication import adjudicate_group_contents, write_adjudication_file
from .raw_title_grouping import group_raw_titles


_STEP2_PARALLEL_MIN_FILES = 4
_STEP2_DEFAULT_MAX_WORKERS = 12


def _group_id_for(member_ids: list[str]) -> str:
    return "fg_" + hashlib.sha256("|".join(sorted(member_ids)).encode("utf-8")).hexdigest()[:12]


def _raw_group_sort_key(filename: str) -> str:
    """只用于送模前排序，让同主干/同前缀/同系列（即使带[附带番外]或书名号）紧邻落入同批；传给模型的文件名保持原样."""
    from .raw_file_ledger import clean_title_stem
    return clean_title_stem(filename)


def _clean_and_write_step2(task: tuple[str, str, str, str]) -> tuple[str, dict[str, Any], dict[str, str]]:
    """第二步多进程工作单元：清洗单本、生成唯一内容清单并落盘，书名称原样保留."""
    fid, filename, text, files_dir = task
    res = clean_content_and_build_manifest(text, source_name=filename)
    res["file_id"] = fid
    paths = write_manifest_files(res, pathlib.Path(files_dir))
    return fid, res, paths


def _resolve_clean_workers(clean_workers: int | None, task_count: int) -> int:
    if task_count <= 1:
        return 1
    requested = int(clean_workers) if clean_workers is not None else min(os.cpu_count() or 1, _STEP2_DEFAULT_MAX_WORKERS)
    return max(1, min(requested, task_count))


def _display_title(source_name: str) -> str:
    """原始文件名只保留在 editions；书架展示名去卷次、站点前缀、作者尾缀、水印和版本装饰."""
    from .raw_file_ledger import parse_raw_filename_meta
    return parse_raw_filename_meta(source_name)["display_title"]


def _group_output_dir(output_dir: pathlib.Path, group_id: str) -> pathlib.Path:
    digest = hashlib.sha256(group_id.encode("utf-8")).hexdigest()
    path = output_dir / "groups" / digest[:2] / digest[2:4]
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_group_outputs(
    output_dir: pathlib.Path,
    group_id: str,
    decision: dict[str, Any],
    merged: dict[str, Any] | None,
) -> dict[str, str]:
    groups_dir = _group_output_dir(output_dir, group_id)
    paths: dict[str, str] = {}
    paths["adjudication_path"] = write_adjudication_file(decision, groups_dir / f"{group_id}.adjudication.json")
    if merged and merged.get("ok"):
        merged_clean = groups_dir / f"{group_id}.merged.txt"
        merged_manifest_path = groups_dir / f"{group_id}.merged.manifest.json"
        merged_clean.write_text(str(merged.get("merged_text") or ""), encoding="utf-8")
        merged_manifest_path.write_text(
            json.dumps(merged.get("merged_manifest") or {}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        paths["merged_clean_path"] = str(merged_clean)
        paths["merged_manifest_path"] = str(merged_manifest_path)
    return paths


def persist_flow_v2_run(db: Any, result: dict[str, Any]) -> str:
    """把 v2 流水线结果幂等写入持久化作品组表（只更新本次涉及的组，不抹除其它待审编组）."""
    run_id = str(result.get("run_id") or "")
    now = utc_now_iso()
    with db.write() as conn:
        apply_flow_v2_schema(conn)
        conn.execute(
            "INSERT OR REPLACE INTO settings(key, value_json, updated_at) VALUES ('flow_v2_last_run', ?, ?)",
            (
                json.dumps(
                    {
                        "run_id": run_id,
                        "model": "flow_v2",
                        "prompt_version": "v2",
                        "status": str(result.get("status") or "completed"),
                        "stats": result.get("stats") or {},
                        "created_at": now,
                    },
                    ensure_ascii=False,
                ),
                now,
            ),
        )
        touched_groups: list[str] = []
        for g in result.get("groups") or []:
            gid = str(g.get("group_id") or "")
            if not gid:
                continue
            touched_groups.append(gid)
            summary = {
                "stats": g.get("stats") or {},
                "decision": {
                    "ok": bool((g.get("decision") or {}).get("ok")),
                    "needs_review": bool((g.get("decision") or {}).get("needs_review")),
                    "canonical_file_id": (g.get("decision") or {}).get("canonical_file_id") or "",
                    "merge_plan": (g.get("decision") or {}).get("merge_plan") or {},
                    "misplaced_files": (g.get("decision") or {}).get("misplaced_files") or [],
                    "merge_conflict_count": int((g.get("decision") or {}).get("merge_conflict_count") or 0),
                    "merge_conflict_examples": ((g.get("decision") or {}).get("merge_conflict_examples") or [])[:5],
                },
                "merged": g.get("merged_summary") or {},
            }
            conn.execute(
                """INSERT INTO work_groups
                   (group_id, last_run_id, name, status, canonical_file_id, needs_review, summary_json, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(group_id) DO UPDATE SET
                     last_run_id = excluded.last_run_id,
                     name = excluded.name,
                     status = excluded.status,
                     canonical_file_id = excluded.canonical_file_id,
                     needs_review = excluded.needs_review,
                     summary_json = excluded.summary_json,
                     updated_at = excluded.updated_at""",
                (
                    gid,
                    run_id,
                    str(g.get("name") or ""),
                    str(g.get("status") or "needs_review"),
                    str(g.get("canonical_file_id") or ""),
                    1 if g.get("needs_review") else 0,
                    json.dumps(summary, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            prev_sha = {
                str(r["file_id"]): str(r["sha256"] or "")
                for r in conn.execute("SELECT file_id, sha256 FROM work_group_files WHERE group_id = ?", (gid,)).fetchall()
            }
            conn.execute("DELETE FROM work_group_files WHERE group_id = ?", (gid,))
            for f in g.get("files") or []:
                fid = str(f.get("file_id") or "")
                conn.execute(
                    """INSERT INTO work_group_files
                       (group_id, file_id, source_name, role, merged, cleaned_chars, manifest_path, clean_path, reason, sha256, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        gid,
                        fid,
                        str(f.get("source_name") or ""),
                        str(f.get("role") or ""),
                        1 if f.get("merged") else 0,
                        int(f.get("cleaned_chars") or 0),
                        str(f.get("manifest_path") or ""),
                        str(f.get("clean_path") or ""),
                        str(f.get("reason") or "")[:300],
                        str(f.get("sha256") or prev_sha.get(fid, "")),
                        now,
                    ),
                )
    return run_id


def run_flow_v2(
    files: list[dict[str, Any]],
    llm: Any,
    *,
    output_dir: pathlib.Path | str,
    db: Any = None,
    root_dir: pathlib.Path | None = None,
    batch_size: int = 200,
    clean_workers: int | None = None,
    prepared_by_hash: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """执行完整四步流程；files 为 [{"filename": 原始文件名, "text": 正文}]，文件名不改.

    clean_workers：第二步正文清洗的进程数；None 时按 CPU 核数自动取（上限 12）。
    """
    out_dir = pathlib.Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    normalized_files: list[dict[str, str]] = []
    for f in files or []:
        if not isinstance(f, dict):
            continue
        name = str(f.get("filename") or "").strip()
        if not name:
            continue
        text = str(f.get("text") or "")
        normalized_files.append({
            "filename": name,
            "text": text,
            "sha256": str(f.get("sha256") or sha256_bytes(text.encode("utf-8"))),
        })

    normalized_files.sort(key=lambda f: _raw_group_sort_key(f["filename"]))

    # 第一步：原始书名初分组（排序只为同书系尽量同批，书名原样送模型）
    step1 = group_raw_titles([f["filename"] for f in normalized_files], llm, batch_size=batch_size, root_dir=root_dir)
    entries = step1["entries"]
    sources_by_id = {entry["id"]: source for entry, source in zip(entries, normalized_files)}
    from .raw_file_ledger import parse_raw_filename_meta
    author_by_id = {
        e["id"]: str(
            e.get("author") or parse_raw_filename_meta(e["filename"])["author"]
        )
        for e in entries
    }

    # 第二步：每本清洗去重 + 唯一内容清单（书名称不变）；多进程并行处理各本
    files_dir = out_dir / "files"
    tasks = [
        (
            ent["id"], ent["filename"], sources_by_id[ent["id"]]["text"],
            str(files_dir / sources_by_id[ent["id"]]["sha256"]),
        )
        for ent in entries
    ]
    step2_rows = []
    if prepared_by_hash:
        pending = []
        for task in tasks:
            fid, filename, _, _ = task
            prepared = prepared_by_hash.get(sources_by_id[fid]["sha256"])
            if prepared and prepared["filename"] == filename:
                step2_rows.append((fid, {**prepared, "file_id": fid}, {
                    "clean_path": prepared["clean_path"], "manifest_path": prepared["manifest_path"],
                }))
            else:
                pending.append(task)
        tasks = pending
    worker_count = _resolve_clean_workers(clean_workers, len(tasks))
    if worker_count > 1 and len(tasks) >= _STEP2_PARALLEL_MIN_FILES:
        with ProcessPoolExecutor(max_workers=worker_count) as pool:
            step2_rows.extend(pool.map(_clean_and_write_step2, tasks, chunksize=1))
    else:
        step2_rows.extend(_clean_and_write_step2(t) for t in tasks)
    cleaned_by_id: dict[str, dict[str, Any]] = {}
    file_output_paths: dict[str, dict[str, str]] = {}
    for fid, res, paths in step2_rows:
        cleaned_by_id[fid] = res
        file_output_paths[fid] = paths

    grouped_ids = {mid for g in step1["groups"] for mid in g["member_ids"]}
    # 未进入任何分组的文件按单本组处理，保证所有书都被清洗并有清单
    raw_groups: list[dict[str, Any]] = [
        {"group_id": g["raw_group_id"], "name": g.get("name") or "", "member_ids": list(g["member_ids"]), "source": "raw_title_grouping"}
        for g in step1["groups"]
    ]
    for ent in entries:
        if ent["id"] not in grouped_ids:
            raw_groups.append(
                {
                    "group_id": _group_id_for([ent["id"]]),
                    "name": ent["filename"],
                    "member_ids": [ent["id"]],
                    "source": "singleton",
                }
            )

    group_results: list[dict[str, Any]] = []
    all_confirmed = True
    saved_hashes: dict[str, dict[str, str]] = {}
    if db is not None:
        for row in db.read_conn().execute("SELECT group_id, file_id, sha256 FROM work_group_files WHERE sha256 != ''"):
            saved_hashes.setdefault(row["group_id"], {})[row["file_id"]] = row["sha256"]
    for rg in raw_groups:
        member_ids = [m for m in rg["member_ids"] if m in cleaned_by_id]
        members = [cleaned_by_id[m] for m in member_ids]
        if not members:
            continue
        gid = rg["group_id"]
        previous = saved_hashes.get(gid, {})
        current_hashes = {fid: sources_by_id[fid]["sha256"] for fid in member_ids}
        if any(fid in previous and previous[fid] != sha for fid, sha in current_hashes.items()):
            gid = _group_id_for([gid, *current_hashes.values()])
        decision = adjudicate_group_contents(members, llm, root_dir=root_dir)
        roles = {f["file_id"]: f["role"] for f in (decision.get("files") or [])}
        # 组清单只存汇总信息到文件，不把大数组塞进数据库
        group_manifest_path = _group_output_dir(out_dir, gid) / f"{gid}.step2.manifest.json"
        group_manifest_path.write_text(
            json.dumps(build_group_manifest(members), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        coverage_by_id = {
            m["file_id"]: (m.get("manifest") or {}).get("chapter_coverage") or {}
            for m in members
        }
        has_front_base = any(bool(c.get("has_chapter_one")) for c in coverage_by_id.values())
        waiting_ids = {
            fid for fid, coverage in coverage_by_id.items()
            if bool(coverage.get("missing_front")) and not has_front_base
        }
        if waiting_ids:
            decision["waiting_base_files"] = sorted(waiting_ids)
            for file_row in decision.get("files") or []:
                if file_row.get("file_id") in waiting_ids:
                    file_row["role"] = "segment"
                    file_row["reason"] = "缺第1章，先挂单等待含开端的同书底本"
            for fid in waiting_ids:
                roles[fid] = "segment"

        merged: dict[str, Any] | None = None
        needs_review = bool(decision.get("needs_review")) or not bool(decision.get("ok"))
        merge_members = [m for m in members if m["file_id"] not in waiting_ids]
        merge_ids = [m["file_id"] for m in merge_members]
        if not needs_review and merge_members:
            merged = merge_most_complete(merge_members, file_roles=roles, file_ids=merge_ids)
            if not merged.get("ok") or merged.get("needs_review"):
                needs_review = decision["needs_review"] = True
            if merged.get("needs_review"):
                decision["merge_conflict_count"] = merged["stats"]["conflicting_replacements"]
                decision["merge_conflict_examples"] = (merged["merged_manifest"].get("conflicts") or [])[:5]
        if needs_review:
            status = "needs_review"
            all_confirmed = False
        elif waiting_ids and len(waiting_ids) == len(members):
            status = "waiting_base"
        else:
            status = "confirmed"
        out_paths = _write_group_outputs(out_dir, gid, decision, merged)

        included_set = set(merged.get("included_files") or []) if merged else set()
        files_summary: list[dict[str, Any]] = []
        for m in members:
            fid = m["file_id"]
            role = roles.get(fid, "unknown")
            reason = next((x.get("reason") or "" for x in (decision.get("files") or []) if x.get("file_id") == fid), "")
            files_summary.append(
                {
                    "file_id": fid,
                    "source_name": str((m.get("manifest") or {}).get("source_name") or ""),
                    "sha256": sources_by_id[fid]["sha256"],
                    "author": author_by_id.get(fid, ""),
                    "role": role,
                    "waiting_base": fid in waiting_ids,
                    "chapter_coverage": coverage_by_id.get(fid) or {},
                    "merged": bool(not needs_review and merged and merged.get("ok") and fid in included_set),
                    "cleaned_chars": int((m.get("stats") or {}).get("cleaned_chars") or 0),
                    "cleanup_review_reason": str((m.get("stats") or {}).get("cleanup_review_reason") or ""),
                    "manifest_path": file_output_paths.get(fid, {}).get("manifest_path", ""),
                    "clean_path": file_output_paths.get(fid, {}).get("clean_path", ""),
                    "reason": reason,
                }
            )
        merged_summary = (
            {
                "base_file_id": merged.get("base_file_id") or "",
                "included_files": merged.get("included_files") or [],
                "excluded_files": merged.get("excluded_files") or [],
                "stats": merged.get("stats") or {},
                "merged_clean_path": out_paths.get("merged_clean_path", ""),
                "merged_manifest_path": out_paths.get("merged_manifest_path", ""),
            }
            if merged and merged.get("ok")
            else {}
        )
        group_results.append(
            {
                "group_id": gid,
                "name": rg.get("name") or "",
                "status": status,
                "needs_review": needs_review,
                "canonical_file_id": str((merged or {}).get("base_file_id") or decision.get("canonical_file_id") or ""),
                "decision": decision,
                "merged_summary": merged_summary,
                "paths": out_paths,
                "stats": {
                    "files": len(members),
                    "waiting_base": len(waiting_ids),
                    "cleaned_chars": sum(int((m.get("stats") or {}).get("cleaned_chars") or 0) for m in members),
                },
                "files": files_summary,
            }
        )

    run_seed = "|".join(sorted(e["id"] for e in entries)) + "|" + "|".join(sorted(g["group_id"] for g in group_results))
    run_id = "fvr_" + hashlib.sha256(run_seed.encode("utf-8")).hexdigest()[:12]
    result = {
        "run_id": run_id,
        "status": "completed" if all_confirmed else "needs_review",
        "stats": {
            "files": len(entries),
            "batches": step1["stats"].get("batches", 0),
            "groups": len(group_results),
            "confirmed_groups": sum(1 for g in group_results if g["status"] == "confirmed"),
            "needs_review_groups": sum(1 for g in group_results if g["status"] == "needs_review"),
            "waiting_base_groups": sum(1 for g in group_results if g["status"] == "waiting_base"),
            "waiting_base_files": sum(int((g.get("stats") or {}).get("waiting_base") or 0) for g in group_results),
            "singletons": step1["stats"].get("singletons", 0),
        },
        "groups": group_results,
        "paths": {"output_dir": str(out_dir)},
    }
    if db is not None:
        persist_flow_v2_run(db, result)
    return result


def find_source_edition(conn: Any, source_name: str, source_sha: str) -> Any:
    """旧书组没有原稿哈希时，只认能唯一对应到一部作品的文件名。"""
    if not source_name:
        return None
    rows = conn.execute(
        """SELECT e.edition_id, e.work_id, e.clean_sha256, w.series_id, w.active_edition_id, w.is_hidden
           FROM editions e JOIN works w ON w.work_id = e.work_id
           WHERE e.original_filename = ? AND (? = '' OR e.raw_sha256 = ?) AND w.deleted_at IS NULL
           ORDER BY e.edition_id = w.active_edition_id DESC, e.rowid DESC""",
        (source_name, source_sha, source_sha),
    ).fetchall()
    if not rows or len({row["work_id"] for row in rows}) > 1:
        return None
    return rows[0]


def _rebuild_edition_chunks(
    conn: Any,
    db: Any,
    edition_id: str,
    work_id: str,
    merged_text: str,
    *,
    old_text: str = "",
) -> tuple[int, int]:
    from .incremental_merge import rebuild_edition_content

    res = rebuild_edition_content(
        conn,
        db,
        edition_id,
        work_id,
        merged_text,
        old_text=old_text,
    )
    return int(res.get("chapter_count") or 0), int(res.get("chunk_count") or 0)


def apply_flow_v2_to_library(
    db: Any,
    blobs: Any,
    result: dict[str, Any],
    *,
    scheduler: Any = None,
) -> list[dict[str, Any]]:
    """将已确认的合并正文写入书库，并登记书系供后续处理。

    - 仅处理 confirmed 且组内 >=2 本的家族；番外/同人/放错组保持独立作品不动；
    - 合并本正文写入 blob，重建主版本 chapters/chunks 并把其他同书版本标为 duplicate 吸收；
    - 已更新书系交给调度器安排后续任务。
    """
    from ..text.sketch import compute_oph_sketch

    applied: list[dict[str, Any]] = []
    from .prerecap_prepare import prepare_prerecap_metadata

    prepare_prerecap_metadata(db, blobs)
    series_to_register: list[str] = []
    for g in result.get("groups") or []:
        if g.get("status") != "confirmed":
            continue
        if len(g.get("files") or []) < 2:
            continue
        merged = g.get("merged_summary") or {}
        clean_path = str(merged.get("merged_clean_path") or "")
        base_file_id = str(merged.get("base_file_id") or g.get("canonical_file_id") or "")
        if not clean_path or not base_file_id or not pathlib.Path(clean_path).is_file() or blobs is None:
            continue
        files = g.get("files") or []
        by_id = {f.get("file_id"): f for f in files}
        base_file = by_id.get(base_file_id)
        if not base_file:
            continue
        merged_text = pathlib.Path(clean_path).read_text(encoding="utf-8")
        if not merged_text.strip():
            continue
        base_source = str(base_file.get("source_name") or "")
        conn_read = db.read_conn()
        base_sha = str(base_file.get("sha256") or "")
        base_row = find_source_edition(conn_read, base_source, base_sha) if base_sha else None
        if not base_row:
            continue
        base_work_id = base_row["work_id"]
        base_edition_id = base_row["edition_id"]
        if base_row["active_edition_id"] and base_edition_id != base_row["active_edition_id"]:
            continue

        clean_sha = blobs.put_bytes(merged_text.encode("utf-8"), media_type="text/plain", ext="txt")
        sketch = compute_oph_sketch(merged_text)
        included_ids = [str(x) for x in (merged.get("included_files") or []) if str(x) in by_id]
        absorbed_edition_ids: list[str] = []
        absorbed_work_ids: list[str] = []
        with db.write() as conn:
            # 其它同书版本：挂到主本作品下并标 duplicate 被吸收；原作品软删除并移出书架
            for fid in included_ids:
                if fid == base_file_id:
                    continue
                other_file = by_id[fid]
                other_sha = str(other_file.get("sha256") or "")
                other = find_source_edition(conn, other_file["source_name"], other_sha) if other_sha else None
                if not other or other["edition_id"] == base_edition_id:
                    continue
                other_ed = other["edition_id"]
                other_wid = other["work_id"]
                if other_wid != base_work_id and other["active_edition_id"] and other_ed != other["active_edition_id"]:
                    continue
                conn.execute(
                    "UPDATE editions SET work_id = ?, edition_role = 'duplicate', absorbed_into_id = ? WHERE edition_id = ?",
                    (base_work_id, base_edition_id, other_ed),
                )
                conn.execute("DELETE FROM chunks WHERE edition_id = ?", (other_ed,))
                conn.execute("DELETE FROM reading_state WHERE edition_id = ?", (other_ed,))
                absorbed_edition_ids.append(other_ed)
                if other_wid != base_work_id:
                    conn.execute(
                        "UPDATE works SET deleted_at = ?, is_hidden = 1 WHERE work_id = ? AND deleted_at IS NULL",
                        (utc_now_iso(), other_wid),
                    )
                    conn.execute(
                        "UPDATE series SET main_work_id = ? WHERE main_work_id = ?",
                        (base_work_id, other_wid),
                    )
                    absorbed_work_ids.append(other_wid)

            # 用合并后的最完整正文刷新主版本与切片
            merged_line_count = merged_text.count("\n") + 1
            conn.execute(
                """UPDATE editions
                   SET clean_sha256 = ?, oph_sketch = ?, char_count = ?, line_count = ?, edition_role = 'spine', absorbed_into_id = NULL
                   WHERE edition_id = ?""",
                (clean_sha, sketch, len(merged_text), merged_line_count, base_edition_id),
            )
            conn.execute("UPDATE works SET active_edition_id = ?, is_hidden = 0, group_status = 'confirmed', group_source = 'flow_v2' WHERE work_id = ?", (base_edition_id, base_work_id))
            chapter_count, chunk_count = _rebuild_edition_chunks(conn, db, base_edition_id, base_work_id, merged_text)
            conn.execute("UPDATE editions SET chapter_count = ? WHERE edition_id = ?", (chapter_count, base_edition_id))

        series_row = db.read_conn().execute("SELECT series_id FROM works WHERE work_id = ?", (base_work_id,)).fetchone()
        series_id = str(series_row["series_id"] or "") if series_row else ""
        if series_id:
            series_to_register.append(series_id)
        info = {
            "group_id": g.get("group_id"),
            "work_id": base_work_id,
            "edition_id": base_edition_id,
            "merged_chars": len(merged_text),
            "chapter_count": chapter_count,
            "chunk_count": chunk_count,
            "absorbed_edition_ids": absorbed_edition_ids,
            "absorbed_work_ids": absorbed_work_ids,
            "series_id": series_id,
            "series_queued": False,
        }
        g["applied"] = info
        merged_summary = g.setdefault("merged_summary", {})
        merged_summary["applied"] = info
        applied.append(info)
    if scheduler is not None and series_to_register:
        queue = scheduler.register_series_for_maintenance(list(dict.fromkeys(series_to_register)))
        registered = set(queue.get("registered") or [])
        for info in applied:
            info["series_queued"] = info.get("series_id") in registered
    return applied


# ---------------------------------------------------------------------------
# 新流程入口（替换旧 title_grouping 入口）：扫描/入库/后台补跑/API 统一调用
# ---------------------------------------------------------------------------

def _decode_raw_bytes(name: str, raw: bytes) -> str:
    try:
        from ..text.decode import decode_novel_bytes_traced

        text, _enc, _trace = decode_novel_bytes_traced(raw, filename=name)
        return text
    except Exception:
        for enc in ("utf-8", "gb18030", "big5"):
            try:
                return raw.decode(enc)
            except Exception:
                continue
        return raw.decode("utf-8", errors="ignore")


def _collect_input_dir_files(root_dir: pathlib.Path | None) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    if root_dir is None:
        return out
    try:
        from ..paths import input_dir

        src_dir = input_dir(root_dir)
    except Exception:
        return out
    if not src_dir.is_dir():
        return out
    for p in sorted(src_dir.glob("*.txt")):
        if not p.is_file():
            continue
        try:
            out[p.name] = p.read_bytes()
        except Exception:
            continue
    return out


def run_library_flow_v2(
    db: Any,
    llm: Any = None,
    *,
    root_dir: pathlib.Path | None = None,
    files: list[Any] | None = None,
    use_llm: bool = True,
    batch_size: int = 200,
    blobs: Any = None,
    scheduler: Any = None,
    apply_to_library: bool = True,
) -> dict[str, Any]:
    """新流程总入口：收集原始文件名+正文，执行四步流水线并落 flow_v2 干净表."""
    by_name: dict[str, bytes | str] = dict(_collect_input_dir_files(root_dir))
    if db is not None and blobs is not None and files is None and not apply_to_library:
        rows = db.read_conn().execute(
            """SELECT e.original_filename, e.raw_sha256, e.clean_sha256
               FROM works w JOIN editions e ON e.edition_id = w.active_edition_id
               WHERE w.deleted_at IS NULL AND w.is_hidden = 0
               ORDER BY e.created_at DESC, e.edition_id"""
        ).fetchall()
        for row in rows:
            name = str(row["original_filename"] or "").strip()
            sha = str(row["raw_sha256"] or row["clean_sha256"] or "")
            if name and sha and name not in by_name:
                info = blobs.get_path(sha)
                if info is not None:
                    by_name[name] = info[0].read_bytes()
    for item in files or []:
        if isinstance(item, dict):
            name = str(item.get("filename") or "").strip()
            if not name:
                continue
            if item.get("text") is not None:
                by_name[name] = str(item.get("text") or "")
            elif item.get("raw") is not None:
                by_name[name] = bytes(item["raw"])
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            name = str(item[0] or "").strip()
            raw = item[1]
            if not name:
                continue
            by_name[name] = raw if isinstance(raw, str) else bytes(raw)

    file_items = []
    for name, source in by_name.items():
        raw = source.encode("utf-8") if isinstance(source, str) else source
        text = source if isinstance(source, str) else _decode_raw_bytes(name, raw)
        file_items.append({"filename": name, "text": text, "sha256": sha256_bytes(raw)})
    if root_dir is not None:
        try:
            from ..paths import data_dir

            out_dir = data_dir(root_dir) / "flow_v2"
        except Exception:
            out_dir = pathlib.Path(root_dir) / "数据" / "flow_v2"
    else:
        out_dir = pathlib.Path(tempfile.gettempdir()) / "chuanshu_flow_v2"
    effective_llm = llm if use_llm else None
    result = run_flow_v2(
        file_items,
        effective_llm,
        output_dir=out_dir,
        db=db,
        root_dir=root_dir,
        batch_size=batch_size,
    )
    stats = dict(result.get("stats") or {})
    stats["titles"] = stats.get("files", 0)
    stats["merged_groups"] = stats.get("confirmed_groups", 0)
    stats["llm_edges"] = 0  # v2 不再产出“关系边”，只产出分组名单
    result["stats"] = stats
    result["used_llm"] = bool(use_llm and llm is not None)
    result["llm_called"] = bool(
        use_llm
        and llm is not None
        and any((g.get("decision") or {}).get("files") for g in result.get("groups") or [] if g.get("stats", {}).get("files", 0) > 1)
    )
    if apply_to_library and blobs is not None:
        applied = apply_flow_v2_to_library(db, blobs, result, scheduler=scheduler)
        if applied:
            result["stats"]["applied_groups"] = len(applied)
            result["stats"]["recap_enqueued"] = sum(1 for x in applied if x.get("recap_task_id"))
            if db is not None:
                persist_flow_v2_run(db, result)
    return result


def _confirm_group_works(conn: Any, group_ids: tuple[str, ...]) -> list[str]:
    placeholders = ",".join("?" for _ in group_ids)
    files = conn.execute(
        f"SELECT source_name, sha256 FROM work_group_files WHERE group_id IN ({placeholders})",
        group_ids,
    ).fetchall()
    series_ids = set()
    for file in files:
        edition = find_source_edition(conn, file["source_name"], file["sha256"])
        if edition is None:
            continue
        conn.execute("UPDATE works SET group_status = 'confirmed' WHERE work_id = ?", (edition["work_id"],))
        if not edition["is_hidden"] and edition["series_id"]:
            series_ids.add(edition["series_id"])
    return sorted(series_ids)


def confirm_flow_v2_group(
    db: Any,
    group_id: str,
    *,
    name: str | None = None,
    actor: str = "user",
    reason: str = "",
    scheduler: Any = None,
) -> dict[str, Any]:
    now = utc_now_iso()
    with db.write() as conn:
        apply_flow_v2_schema(conn)
        row = conn.execute("SELECT * FROM work_groups WHERE group_id = ?", (group_id,)).fetchone()
        if not row:
            raise KeyError("title_coarse_group_not_found")
        new_name = (name or "").strip() or row["name"]
        conn.execute(
            "UPDATE work_groups SET status = 'confirmed', needs_review = 0, name = ?, updated_at = ? WHERE group_id = ?",
            (new_name, now, group_id),
        )
        series_ids = _confirm_group_works(conn, (group_id,))
    series_queue = (
        scheduler.register_series_for_maintenance(series_ids, prioritize=True)
        if scheduler is not None and series_ids
        else None
    )
    return {"coarse_group_id": group_id, "group_id": group_id, "status": "confirmed", "name": new_name, "actor": actor, "reason": reason, "series_queue": series_queue}


def _create_work_from_clean_text(
    conn: Any,
    db: Any,
    blobs: Any,
    exts: Any,
    *,
    title: str,
    source_name: str,
    raw_sha: str,
    clean_text: str,
    work_kind: str,
    edition_role: str,
    series_id: str,
    series_name: str,
    is_series_main: bool,
    author: str = "",
    group_status: str = "confirmed",
    is_hidden: bool = False,
    series_order: int = 100,
) -> dict[str, Any]:
    """直接从四步流程产物创建 obra/版本/章节/切片（不再经过旧 intake 规则清洗与分类）."""
    from ..text.chapter_split import build_chunks_from_chapters, split_chapters_zero_llm
    from ..text.sketch import compute_oph_sketch
    from ..text.tag_sniffer import sniff_webnovel_tags, synthesize_logline_from_text
    from .title_registry_store import upsert_title_row_from_conn

    line_cnt = clean_text.count("\n") + 1
    char_cnt = len(clean_text)
    clean_sha = blobs.put_bytes(clean_text.encode("utf-8"), media_type="text/plain", ext="txt")
    sketch = compute_oph_sketch(clean_text)
    chapters, _ = split_chapters_zero_llm(clean_text)
    target_chars = int(db.get_settings_dict().get("chunk_target_chars", 38000))
    chunks = build_chunks_from_chapters(clean_text, chapters, target_chars=target_chars)
    if not str(author or "").strip() and source_name:
        from .raw_file_ledger import parse_raw_filename_meta
        author = parse_raw_filename_meta(source_name)["author"]
    lane = "parallel" if work_kind in ("fanwork", "rewrite", "reskin") else "canonical"
    chap_titles = [str(c.get("chapter_title") or "") for c in (chapters or [])[:30]]
    auto_tags, sniffed_ch = sniff_webnovel_tags(title, clean_text[:4500], work_kind=work_kind, max_tags=5, chapter_titles=chap_titles)
    logline = synthesize_logline_from_text(title, "", clean_text, auto_tags)

    wid = new_id("work")
    eid = new_id("ed")
    if not conn.execute("SELECT 1 FROM series WHERE series_id = ?", (series_id,)).fetchone():
        conn.execute("INSERT INTO series(series_id, name, channel) VALUES (?,?,?)", (series_id, series_name, sniffed_ch if sniffed_ch in ("literary", "webnovel") else "webnovel"))
    if is_series_main:
        conn.execute("UPDATE series SET main_work_id = COALESCE(main_work_id, ?), channel = COALESCE(channel, ?) WHERE series_id = ?", (wid, sniffed_ch, series_id))
    conn.execute(
        """INSERT INTO works
           (work_id, series_id, title, author, work_kind, continuity_lane, logline, is_hidden, group_status, group_source, series_order)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'flow_v2', ?)""",
        (wid, series_id, title, str(author or "").strip(), work_kind, lane, logline, 1 if is_hidden else 0, group_status, int(series_order)),
    )
    conn.execute(
        """INSERT INTO editions
           (edition_id, work_id, original_filename, encoding, raw_sha256, clean_sha256, clean_rules_json, oph_sketch,
            char_count, line_count, chapter_count, edition_role)
           VALUES (?, ?, ?, 'utf-8', ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            eid,
            wid,
            source_name,
            raw_sha,
            clean_sha,
            json.dumps({"source": "flow_v2", "work_kind": work_kind}, ensure_ascii=False),
            sketch,
            char_cnt,
            line_cnt,
            len(chapters),
            edition_role,
        ),
    )
    conn.execute("UPDATE works SET active_edition_id = ? WHERE work_id = ?", (eid, wid))
    if chapters:
        conn.executemany(
            """INSERT INTO chapters
               (chapter_id, edition_id, chapter_idx, volume_title, chapter_title, line_start, line_end, char_count,
                volume_no, chapter_kind, chapter_no, content_sha256, sort_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    new_id("chap"),
                    eid,
                    ch["chapter_idx"],
                    ch.get("volume_title", ""),
                    ch["chapter_title"],
                    ch["line_start"],
                    ch["line_end"],
                    ch["char_count"],
                    int(ch.get("volume_no") or 1),
                    str(ch.get("chapter_kind") or "main"),
                    int(ch.get("chapter_no") or 0),
                    str(ch.get("content_sha256") or ""),
                    str(ch.get("sort_key") or ""),
                )
                for ch in chapters
            ],
        )
    if chunks:
        conn.executemany(
            """INSERT INTO chunks
               (chunk_id, edition_id, chunk_idx, act_no, chapter_idx_start, chapter_idx_end, line_start, line_end, char_count, slice_digest, recap_state)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
            [
                (
                    ck["chunk_id"],
                    eid,
                    ck["chunk_idx"],
                    ck["act_no"],
                    ck["chapter_idx_start"],
                    ck["chapter_idx_end"],
                    ck["line_start"],
                    ck["line_end"],
                    ck["char_count"],
                    ck["slice_digest"],
                )
                for ck in chunks
            ],
        )
    conn.execute(
        "INSERT OR IGNORE INTO reading_state(work_id, edition_id, preferred_mode, last_chunk_idx, last_chapter_idx) VALUES (?, ?, 'dual', 0, 0)",
        (wid, eid),
    )
    try:
        upsert_title_row_from_conn(conn, title, str(author or "").strip(), wid, eid, source="flow_v2")
    except Exception:
        pass
    return {
        "work_id": wid,
        "edition_id": eid,
        "series_id": series_id,
        "title": title,
        "filename": source_name,
        "work_kind": work_kind,
        "status": "waiting_base" if group_status == "waiting_base" else "completed",
        "group_status": group_status,
        "edition_role": edition_role,
        "chapter_count": len(chapters),
        "chunk_count": len(chunks),
        "char_count": char_cnt,
    }


def _create_work_with_attached_extras(
    conn: Any,
    db: Any,
    blobs: Any,
    exts: Any,
    *,
    allow_split: bool = True,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    from ..text.chapter_split import split_trailing_extras

    clean_text = str(kwargs.pop("clean_text") or "")
    main_text, extra_text = split_trailing_extras(clean_text) if allow_split else (clean_text, "")
    parent_kind = str(kwargs.get("work_kind") or "main")
    main = _create_work_from_clean_text(conn, db, blobs, exts, clean_text=main_text, **kwargs)
    created = [main]
    if extra_text.strip() and parent_kind != "extra":
        extra_kwargs = dict(kwargs)
        extra_kwargs.update(
            {
                "title": f"{kwargs.get('title') or '未命名'}·番外篇",
                "work_kind": "extra",
                "edition_role": "variant",
                "is_series_main": False,
                "series_order": int(kwargs.get("series_order") or 100) + 1,
            }
        )
        extra = _create_work_from_clean_text(conn, db, blobs, exts, clean_text=extra_text, **extra_kwargs)
        conn.execute(
            """INSERT INTO work_relations(relation_id, work_id, related_work_id, relation_type, confidence, evidence_json, source, status, created_at)
               VALUES (?, ?, ?, 'extra_of', 1.0, '{}', 'flow_v2_trailing_split', 'confirmed', ?)""",
            (new_id("rel"), extra["work_id"], main["work_id"], utc_now_iso()),
        )
        extra["role"] = "extra"
        created.append(extra)
    return created


def ingest_files_with_flow_v2(
    db: Any,
    blobs: Any,
    llm: Any,
    files: list[tuple[str, bytes]],
    *,
    root_dir: pathlib.Path | None = None,
    scheduler: Any = None,
    exts: Any = None,
    use_llm: bool | None = None,
    batch_size: int = 200,
    bounded_scan: bool = False,
) -> dict[str, Any]:
    """扫描/导入真实入口：先跑新四步（原始书名分组→正文清洗清单→模型组内判定→最完整合并），再建书目与切片."""
    t0 = __import__("time").time()
    if use_llm is None:
        online = False
        if llm is not None and hasattr(llm, "is_live_online"):
            try:
                online = bool(llm.is_live_online())
            except Exception:
                online = False
        use_llm = bool(llm is not None and online)
    file_items: list[dict[str, str]] = []
    errors: list[dict[str, Any]] = []
    skipped_existing: list[dict[str, str]] = []
    waiting_by_sha: dict[str, str] = {}
    conn = db.read_conn()
    out_dir = (data_dir(root_dir) if root_dir is not None else pathlib.Path(tempfile.gettempdir())) / "flow_v2"
    if exts is None:
        try:
            from ..storage.extensions import ExtensionManager

            exts = ExtensionManager(db)
        except Exception:
            exts = None
    hashes = [sha256_bytes(raw) for _, raw in files] if bounded_scan else None
    scope = "AND e.raw_sha256 IN (SELECT value FROM json_each(?))" if hashes is not None else ""
    existing_by_sha = {
        str(r["raw_sha256"]): str(r["work_id"])
        for r in conn.execute(
            f"""SELECT e.raw_sha256, w.work_id FROM editions e
                JOIN works w ON w.work_id = e.work_id WHERE w.deleted_at IS NULL {scope}""",
            (json.dumps(hashes),) if hashes is not None else (),
        ).fetchall()
    }
    seen_incoming: set[str] = set()

    # ---- 齿轮1：持久增量归并底座（raw_files 账本幂等 + work_groups 跨天召回 + 残卷挂单） ----
    from .incremental_ingest import (
        create_waiting_base_work,
        ingest_into_matched_group,
        prepare_ledger_entry,
        sync_batch_ledger,
    )
    from .raw_file_ledger import find_matching_groups, get_raw_file, register_raw_file, should_be_waiting_base

    incremental_items: list[dict[str, Any]] = []
    incremental_series: list[str] = []
    ledger_entries: dict[str, dict[str, Any]] = {}
    ledger_skipped = 0
    prepared: list[tuple[str, dict[str, Any]]] = []
    for name, raw in files or []:
        raw_b = raw if isinstance(raw, bytes) else str(raw).encode("utf-8")
        if not str(name).strip() or not raw_b:
            continue
        name = str(name).strip()
        digest = sha256_bytes(raw_b)
        if digest in seen_incoming:
            skipped_existing.append({"filename": name, "work_id": "", "reason": "duplicate_in_batch"})
            continue
        seen_incoming.add(digest)
        # 1) 原始文件账本 sha256 幂等跳过
        ledger_row = get_raw_file(conn, digest)
        if ledger_row is not None:
            ledger_skipped += 1
            skipped_existing.append(
                {
                    "filename": name,
                    "work_id": existing_by_sha.get(digest) or (
                        group["canonical_work_id"] if (group := conn.execute(
                            "SELECT canonical_work_id FROM work_groups WHERE group_id = ?",
                            (ledger_row["group_id"],),
                        ).fetchone()) else ""
                    ) or "",
                    "reason": "already_in_raw_files",
                    "group_id": str(ledger_row["group_id"] or ""),
                }
            )
            continue
        if digest in existing_by_sha:
            skipped_existing.append({"filename": name, "work_id": existing_by_sha[digest], "reason": "already_imported"})
            continue
        # 2) 新文件清洗 + 书名主干 + 4 路 LSH 桶（同时把原始字节写入 blob 存根，供 editions 溯源）
        try:
            if blobs is not None:
                blobs.put_bytes(raw_b, media_type="text/plain", ext="txt")
            entry = prepare_ledger_entry(raw_b, name, out_dir)
        except Exception as exc:
            errors.append({"filename": name, "stage": "ledger_prepare", "error": f"{type(exc).__name__}: {exc}"[:200]})
            continue
        prepared.append((name, entry))
    waiting_candidates: set[str] = set()
    if not use_llm:
        prepared.sort(key=lambda item: not should_be_waiting_base(item[0], item[1]["coverage"]))
    for name, entry in prepared:
        ledger_entries[entry["sha256"]] = entry
        # 3) 同时在已上架老组 + waiting_base 残卷组检索
        matches = find_matching_groups(conn, entry["title_stem"], entry["buckets"])
        if bounded_scan:
            matches = [
                hit for hit in matches
                if hit["title_stem"] == entry["title_stem"]
                or hit["bucket_overlap"] >= (2 if hit["group_kind"] == "waiting_base" else 3)
            ]
        waiting_candidates.update(hit["canonical_work_id"] for hit in matches if hit["group_kind"] == "waiting_base")
        if matches:
            match = matches[0]
            try:
                inc = ingest_into_matched_group(db, blobs, exts, match, entry, out_dir=out_dir, root_dir=root_dir)
                incremental_items.extend(inc.get("items") or [])
                for it in inc.get("items") or []:
                    if it.get("series_id"):
                        incremental_series.append(str(it["series_id"]))
                continue
            except Exception as exc:
                errors.append(
                    {
                        "filename": name,
                        "stage": "incremental_merge",
                        "error": f"{type(exc).__name__}: {exc}"[:200],
                        "group_id": match.get("group_id", ""),
                    }
                )
                # 合并失败不丢文件：回退到常规批处理
        # 离线时先登记缺开头的残卷，让同一批的底本随后接续。
        if (not use_llm or len(files) == 1) and should_be_waiting_base(name, entry["coverage"]):
            try:
                info = create_waiting_base_work(db, blobs, exts, entry)
                incremental_items.append(info)
                continue
            except Exception as exc:
                errors.append({"filename": name, "stage": "waiting_base", "error": f"{type(exc).__name__}: {exc}"[:200]})
        file_items.append({"filename": name, "text": entry["text"], "sha256": entry["sha256"]})

    # 分批导入只复核已有匹配线索的旧残卷，避免每批重复清洗无关原稿。
    if file_items:
        waiting_scope = (
            "AND w.work_id IN (SELECT value FROM json_each(?)) ORDER BY w.created_at DESC LIMIT 16"
            if bounded_scan else "ORDER BY w.created_at"
        )
        waiting_rows = conn.execute(
            f"""SELECT w.work_id, e.original_filename, e.raw_sha256, m.manifest_path, m.clean_path
               FROM works w
               JOIN editions e ON e.edition_id = w.active_edition_id
               LEFT JOIN raw_files f ON f.sha256 = e.raw_sha256
               LEFT JOIN work_group_files m ON m.rowid = (
                   SELECT member.rowid FROM work_group_files member
                   WHERE member.group_id = f.group_id AND member.sha256 = e.raw_sha256
                   ORDER BY member.created_at DESC LIMIT 1
               )
               WHERE w.deleted_at IS NULL AND w.group_status = 'waiting_base' {waiting_scope}""",
            (json.dumps(sorted(waiting_candidates)),) if bounded_scan else (),
        ) if use_llm or not bounded_scan else ()
        waiting_budget = 16 * 1024 * 1024
        seen_sha = {item["sha256"] for item in file_items}
        for row in waiting_rows:
            name = str(row["original_filename"] or "")
            sha = str(row["raw_sha256"] or "")
            if not name or not sha:
                continue
            waiting_by_sha[sha] = str(row["work_id"])
            if sha in seen_sha:
                continue
            if row["manifest_path"] and row["clean_path"]:
                from .content_dedup_manifest import MANIFEST_VERSION

                try:
                    manifest = json.loads(pathlib.Path(row["manifest_path"]).read_text(encoding="utf-8"))
                    clean_path = pathlib.Path(row["clean_path"])
                    size = clean_path.stat().st_size
                    if (isinstance(manifest, dict) and manifest.get("version") == MANIFEST_VERSION
                            and manifest.get("source_name") == name and (not bounded_scan or size <= waiting_budget)):
                        clean_text = clean_path.read_text(encoding="utf-8")
                        if clean_text.strip():
                            ledger_entries[sha] = {
                                "filename": name, "cleaned_text": clean_text, "manifest": manifest,
                                "stats": manifest.get("stats") or {}, "clean_path": str(clean_path),
                                "manifest_path": row["manifest_path"],
                            }
                            file_items.append({"filename": name, "text": "", "sha256": sha})
                            seen_sha.add(sha)
                            waiting_budget -= size
                            continue
                except (OSError, ValueError):
                    pass
            if blobs is None:
                continue
            info = blobs.get_path(sha)
            if not info:
                continue
            try:
                if bounded_scan:
                    if waiting_budget <= 0:
                        break
                    if info[0].stat().st_size > waiting_budget:
                        continue
                    with info[0].open("rb") as stream:
                        raw_b = stream.read(waiting_budget + 1)
                    if len(raw_b) > waiting_budget:
                        continue
                    waiting_budget -= len(raw_b)
                else:
                    raw_b = info[0].read_bytes()
            except OSError:
                continue
            try:
                prepared_waiting = prepare_ledger_entry(raw_b, name, out_dir)
            except (OSError, ValueError):
                continue
            if not prepared_waiting["cleaned_text"].strip():
                continue
            ledger_entries[sha] = prepared_waiting
            file_items.append({"filename": name, "text": prepared_waiting["text"], "sha256": sha})
            seen_sha.add(sha)
    if not file_items:
        prep_stats: dict[str, Any] = {}
        try:
            from .prerecap_prepare import prepare_prerecap_metadata

            # 为新增作品和已补齐开头的作品补上标签、关联世界观。
            scope_ids = [it["work_id"] for it in incremental_items if it.get("work_id")] if bounded_scan else None
            prep_stats = prepare_prerecap_metadata(db, blobs, exts, root_dir=root_dir, work_ids=scope_ids)
        except Exception as exc:
            errors.append({"filename": "prerecap_prepare", "stage": "prepare", "error": f"{type(exc).__name__}: {exc}"[:200]})
        if incremental_series and scheduler is not None:
            try:
                scheduler.register_series_for_maintenance(list(dict.fromkeys(incremental_series)))
            except Exception as exc:
                errors.append({"filename": "series_queue", "stage": "register_series", "error": f"{type(exc).__name__}: {exc}"[:200]})
        waiting_count = sum(1 for it in incremental_items if it.get("status") == "waiting_base")
        inc_hits = sum(1 for it in incremental_items if it.get("status") == "merged_incremental")
        # 将账本增量结果也写入持久化 work_groups，保证下一次跨天可召回
        persist_flow_v2_run(
            db,
            {
                "run_id": "inc_" + hashlib.sha256("|".join(sorted(ledger_entries)).encode("utf-8")).hexdigest()[:12],
                "status": "completed",
                "stats": {"files": len(incremental_items), "incremental_hits": inc_hits, "waiting_base_files": waiting_count},
                "groups": [],
            },
        )
        return {
            "status": "completed",
            "elapsed": round(__import__("time").time() - t0, 2),
            "items": incremental_items,
            "errors": errors,
            "warnings": [],
            "stats": {
                "files": len(incremental_items),
                "works": len(incremental_items),
                "chunks": sum(int(it.get("chunk_count") or 0) for it in incremental_items),
                "skipped_existing": len(skipped_existing),
                "incremental_hits": inc_hits,
                "waiting_base": waiting_count,
                "waiting_base_files": waiting_count,
                "ledger_skipped": ledger_skipped,
            },
            "title_grouping": {
                "run_id": "",
                "status": "completed",
                "stats": {
                    "files": len(incremental_items),
                    "waiting_base_files": waiting_count,
                    "incremental_hits": inc_hits,
                    "skipped_existing": len(skipped_existing),
                },
                "groups": [],
            },
            "prerecap": {"prepare": prep_stats, "gate": {"ready": True, "blockers": []}, "series_queue": {}},
            "skipped_files": skipped_existing,
            "llm_batches": 0,
        }
    print(
        f"[flow_v2] scan_start files={len(file_items)} new={len(files or []) - len(skipped_existing)} "
        f"incremental={len(incremental_items)} waiting={len(waiting_by_sha)} use_llm={use_llm}",
        flush=True,
    )

    result = run_flow_v2(
        file_items,
        llm if use_llm else None,
        output_dir=out_dir,
        db=db,
        root_dir=root_dir,
        batch_size=batch_size,
        prepared_by_hash=ledger_entries,
    )
    result.setdefault("stats", {})["skipped_existing"] = len(skipped_existing)
    result["skipped_files"] = skipped_existing
    print(f"[flow_v2] four_steps_done elapsed={__import__('time').time() - t0:.1f}s stats={json.dumps(result.get('stats'), ensure_ascii=False)}", flush=True)

    if exts is None:
        try:
            from ..storage.extensions import ExtensionManager

            exts = ExtensionManager(db)
        except Exception:
            exts = None

    items: list[dict[str, Any]] = []
    pending_series: list[tuple[dict[str, Any], str, list[str]]] = []
    for g in result.get("groups") or []:
        gid = str(g.get("group_id") or "")
        files_meta = g.get("files") or []
        merged = g.get("merged_summary") or {}
        merged_path = str(merged.get("merged_clean_path") or "")
        confirmed_multi = g.get("status") == "confirmed" and len(files_meta) >= 2 and merged_path and pathlib.Path(merged_path).is_file()
        roles = {f["file_id"]: (f.get("role") or "main") for f in files_meta}
        included = set(merged.get("included_files") or [])
        base_file_id = str(merged.get("base_file_id") or g.get("canonical_file_id") or "")
        base_meta = next((f for f in files_meta if f.get("file_id") == base_file_id), None)
        group_title = _display_title(str((base_meta or {}).get("source_name") or (files_meta[0].get("source_name") if files_meta else gid)))
        series_id = new_id("series")
        series_name = f"{group_title}书系"
        main_work_id = ""
        group_works: list[str] = []
        role_order_counts: dict[str, int] = {}
        role_order_base = {"prequel": 90, "main": 100, "sequel": 110, "extra": 101, "spinoff": 120, "rewrite": 130, "fanwork": 100, "misplaced": 100}
        with db.write() as conn:
            if confirmed_multi:
                base_clean = pathlib.Path(merged_path).read_text(encoding="utf-8")
                base_source = str((base_meta or {}).get("source_name") or group_title)
                raw_sha = base_meta["sha256"]
                created_main = _create_work_with_attached_extras(
                    conn, db, blobs, exts,
                    title=group_title,
                    source_name=base_source,
                    author=str((base_meta or {}).get("author") or ""),
                    raw_sha=raw_sha,
                    clean_text=base_clean,
                    work_kind="main",
                    edition_role="spine",
                    series_id=series_id,
                    series_name=series_name,
                    is_series_main=True,
                    group_status="confirmed",
                    series_order=100,
                )
                info = created_main[0]
                main_work_id = info["work_id"]
                for created in created_main:
                    created["group_id"] = gid
                    created.setdefault("role", "main")
                    items.append(created)
                    group_works.append(created["work_id"])
                # 番外/同人/放错组不必并入正文：各自保留为独立作品
                for fm in files_meta:
                    fid = fm.get("file_id")
                    if fid == base_file_id or fid in included:
                        continue
                    source_name = str(fm.get("source_name") or "")
                    clean_path = str(fm.get("clean_path") or "")
                    if not source_name or not clean_path or not pathlib.Path(clean_path).is_file():
                        continue
                    role = roles.get(fid, "extra")
                    kind = role if role in ("extra", "prequel", "sequel", "spinoff", "rewrite", "fanwork") else "main"
                    raw_sha = fm["sha256"]
                    role_order_counts[role] = role_order_counts.get(role, 0) + 1
                    order = role_order_base.get(role, 150) + role_order_counts[role] - 1
                    own_series = role in ("fanwork", "misplaced")
                    sid2 = new_id("series") if own_series else series_id
                    title2 = _display_title(source_name)
                    sname2 = f"{title2}书系" if own_series else series_name
                    created_rows = _create_work_with_attached_extras(
                        conn, db, blobs, exts,
                        title=title2,
                        source_name=source_name,
                        author=str(fm.get("author") or ""),
                        raw_sha=raw_sha,
                        clean_text=pathlib.Path(clean_path).read_text(encoding="utf-8"),
                        work_kind=kind,
                        edition_role="variant",
                        series_id=sid2,
                        series_name=sname2,
                        is_series_main=own_series,
                        group_status=str(g.get("status") or "needs_review"),
                        series_order=order,
                    )
                    for info2 in created_rows:
                        info2["group_id"] = gid
                        info2.setdefault("role", role)
                        items.append(info2)
                        group_works.append(info2["work_id"])
                    relation_type = {"extra": "extra_of", "prequel": "prequel_of", "sequel": "sequel_of", "spinoff": "spinoff_of", "rewrite": "rewrite_of", "fanwork": "fanfic_of"}.get(role)
                    if relation_type and main_work_id:
                        conn.execute(
                            """INSERT INTO work_relations(relation_id, work_id, related_work_id, relation_type, confidence, evidence_json, source, status, created_at)
                               VALUES (?, ?, ?, ?, 0.95, '{}', 'flow_v2_adjudication', 'confirmed', ?)""",
                            (new_id("rel"), created_rows[0]["work_id"], main_work_id, relation_type, utc_now_iso()),
                        )
            else:
                # 待复核组 / 单本：逐本保留为独立作品，不自动合并，等待人工确认
                for fm in files_meta:
                    source_name = str(fm.get("source_name") or "")
                    clean_path = str(fm.get("clean_path") or "")
                    if not source_name or not clean_path or not pathlib.Path(clean_path).is_file():
                        continue
                    raw_sha = fm["sha256"]
                    role = roles.get(fm.get("file_id"), "main")
                    kind = role if role in ("extra", "prequel", "sequel", "spinoff", "rewrite", "fanwork") else "main"
                    is_waiting = bool(fm.get("waiting_base"))
                    old_waiting = waiting_by_sha.get(raw_sha)
                    if is_waiting and old_waiting:
                        items.append({"work_id": old_waiting, "title": _display_title(source_name), "filename": source_name, "status": "waiting_base", "group_status": "waiting_base"})
                        group_works.append(old_waiting)
                        continue
                    single = len(files_meta) == 1
                    own_series = role in ("fanwork", "misplaced")
                    sid = new_id("series") if single or own_series else series_id
                    title2 = _display_title(source_name)
                    sname = f"{title2}书系" if single or own_series else series_name
                    role_order_counts[role] = role_order_counts.get(role, 0) + 1
                    order = role_order_base.get(role, 100) + role_order_counts[role] - 1
                    created_rows = _create_work_with_attached_extras(
                        conn, db, blobs, exts,
                        title=title2,
                        source_name=source_name,
                        author=str(fm.get("author") or ""),
                        raw_sha=raw_sha,
                        clean_text=pathlib.Path(clean_path).read_text(encoding="utf-8"),
                        work_kind=kind,
                        edition_role="spine",
                        series_id=sid,
                        series_name=sname,
                        is_series_main=(single or own_series or fm is files_meta[0]) and not is_waiting,
                        group_status="waiting_base" if is_waiting else str(g.get("status") or "confirmed"),
                        is_hidden=is_waiting,
                        series_order=order,
                        allow_split=not is_waiting,
                    )
                    info2 = created_rows[0]
                    for created in created_rows:
                        created["group_id"] = gid
                        created.setdefault("role", role)
                        items.append(created)
                        group_works.append(created["work_id"])
                    if is_waiting:
                        coverage = fm.get("chapter_coverage") or {}
                        first_no = int(coverage.get("first_chapter_no") or 0)
                        detail = f"该文件从第 {first_no} 章附近开始，缺少第 1 章至第 {max(1, first_no - 1)} 章；已隐藏挂单，不跑后续产物，等待含开端的同书版本。"
                        conn.execute(
                            """INSERT INTO alerts(alert_id, level, category, work_id, title, detail, state, created_at)
                               VALUES (?, 'warning', 'waiting_base', ?, ?, ?, 'open', ?)""",
                            (new_id("alert"), info2["work_id"], f"残卷待补：{pathlib.Path(source_name).stem}", detail, utc_now_iso()),
                        )
                        conn.execute(
                            """INSERT INTO review_queue(item_id, item_type, target_type, target_id, reason, payload_json, status, created_at)
                               VALUES (?, 'waiting_base', 'work', ?, ?, ?, 'pending', ?)""",
                            (new_id("review"), info2["work_id"], detail, json.dumps({"source_name": source_name, "chapter_coverage": coverage}, ensure_ascii=False), utc_now_iso()),
                        )
                        if old_waiting and old_waiting != info2["work_id"]:
                            conn.execute("UPDATE works SET deleted_at = ?, is_hidden = 1 WHERE work_id = ?", (utc_now_iso(), old_waiting))
            if confirmed_multi:
                for fm in files_meta:
                    old_waiting = waiting_by_sha.get(fm["sha256"])
                    if not old_waiting or old_waiting in group_works:
                        continue
                    conn.execute(
                        "UPDATE works SET deleted_at = ?, is_hidden = 1, group_status = 'merged' WHERE work_id = ?",
                        (utc_now_iso(), old_waiting),
                    )
                    conn.execute(
                        "UPDATE work_groups SET status = 'rejected', group_kind = 'retired_waiting', updated_at = ? WHERE canonical_work_id = ? AND group_id != ?",
                        (utc_now_iso(), old_waiting, gid),
                    )
                    conn.execute("UPDATE alerts SET state = 'handled', resolved_at = ? WHERE work_id = ? AND category = 'waiting_base' AND state = 'open'", (utc_now_iso(), old_waiting))
                    conn.execute("UPDATE review_queue SET status = 'handled', decided_at = ?, decided_by = 'flow_v2' WHERE target_id = ? AND item_type = 'waiting_base' AND status = 'pending'", (utc_now_iso(), old_waiting))
        group_series_ids = sorted({
            str(item.get("series_id") or "")
            for item in items
            if item.get("group_id") == gid and str(item.get("group_status") or "") == "confirmed" and str(item.get("series_id") or "")
        })
        g["applied"] = {"group_id": gid, "work_id": main_work_id, "work_ids": group_works, "series_ids": group_series_ids, "series_queued": False}
        if group_series_ids and str(g.get("status") or "") == "confirmed":
            pending_series.append((g, gid, group_series_ids))

    # 批处理结果回填 raw_files 账本 / work_groups 元数据（书名主干、桶、正本、书系）
    try:
        sync_batch_ledger(db, ledger_entries, result)
    except Exception as exc:
        errors.append({"filename": "ledger_sync", "stage": "sync_batch_ledger", "error": f"{type(exc).__name__}: {exc}"[:200]})
    all_items = [*incremental_items, *items]
    items = all_items

    # 脉络前准备 + 按书总闸：元数据补齐后注册书系，单书问题不阻塞全馆
    from .prerecap_gate import check_prerecap_readiness, format_blocker_message
    from .prerecap_prepare import prepare_prerecap_metadata

    warnings: list[str] = []
    print(f"[flow_v2] works_created={len(items)} preparing_prerecap_metadata...", flush=True)
    scope_ids = [it["work_id"] for it in items if it.get("work_id")] if bounded_scan else None
    prep_stats = prepare_prerecap_metadata(db, blobs, exts, root_dir=root_dir, work_ids=scope_ids)
    gate = check_prerecap_readiness(db, work_ids=scope_ids)
    print(
        f"[flow_v2] prerecap_gate ready={gate.get('ready')} checked={gate.get('checked_works')} "
        f"blockers={len(gate.get('blockers') or [])} prep={json.dumps(prep_stats, ensure_ascii=False)[:300]}",
        flush=True,
    )
    series_queue: dict[str, Any] = {"registered": [], "active_series_id": "", "pending_series_ids": []}
    series_to_register = list(dict.fromkeys([*(sid for _g, _gid, sids in pending_series for sid in sids), *incremental_series]))
    if series_to_register and scheduler is not None:
        try:
            series_queue = scheduler.register_series_for_maintenance(series_to_register)
        except Exception as exc:
            errors.append({"filename": "series_queue", "stage": "register_series", "error": f"{type(exc).__name__}: {exc}"[:200]})
    registered = set(series_queue.get("registered") or [])
    for g, _gid, sids in pending_series:
        g["applied"]["series_queued"] = any(sid in registered for sid in sids)
    if not gate.get("ready"):
        warnings.append(f"有 {len(gate.get('blockers') or [])} 本作品未通过脉络前检查；仅相关作品暂停，其它已确认书系可继续加工。")
    for g in result.get("groups") or []:
        g.setdefault("merged_summary", {})["applied"] = g.get("applied") or {}

    persist_flow_v2_run(db, result)
    result.setdefault("stats", {})["incremental_hits"] = sum(1 for it in incremental_items if it.get("status") == "merged_incremental")
    result["stats"]["waiting_base"] = sum(1 for it in incremental_items if it.get("status") == "waiting_base")
    result["stats"]["ledger_skipped"] = ledger_skipped
    print(f"[flow_v2] works_created={len(items)} elapsed={__import__('time').time() - t0:.1f}s", flush=True)
    return {
        "items": items,
        "errors": errors,
        "warnings": warnings,
        "llm_batches": 0,
        "title_grouping": result,
        "prerecap": {"prepare": prep_stats, "gate": gate, "series_queue": series_queue},
        "stats": {
            "incremental_hits": result["stats"]["incremental_hits"],
            "waiting_base": result["stats"]["waiting_base"],
            "ledger_skipped": ledger_skipped,
            "skipped_existing": len(skipped_existing),
        },
        "skipped_files": skipped_existing,
    }


def reprocess_edition_with_flow_v2(
    db: Any,
    blobs: Any,
    work_id: str,
    *,
    edition_id: str | None = None,
    mode: str = "resplit",
) -> dict[str, Any]:
    """按所选方式处理正文，并一起更新版本、章节和切片。"""
    from ..text.sketch import compute_oph_sketch

    if mode not in ("resplit", "reclean", "redecode"):
        raise ValueError(f"未知正文处理方式: {mode}")
    conn = db.read_conn()
    w = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (work_id,)).fetchone()
    if not w:
        raise KeyError(f"未找到作品: {work_id}")
    eid = edition_id or w["active_edition_id"]
    ed = conn.execute("SELECT * FROM editions WHERE edition_id = ? AND work_id = ?", (eid, work_id)).fetchone()
    if not ed:
        raise KeyError(f"未找到版本: {eid}")
    if blobs is None:
        raise ValueError("该版本缺少正文文件")
    old_clean_text = blobs.read_text(ed["clean_sha256"]) if ed["clean_sha256"] else ""
    encoding = str(ed["encoding"] or "utf-8")
    clean_text = old_clean_text
    clean_rules = None
    if mode == "redecode":
        has_other_sources = conn.execute(
            """SELECT 1 FROM editions WHERE absorbed_into_id = ?
               UNION ALL
               SELECT 1 FROM work_groups g JOIN work_group_files f ON f.group_id = g.group_id
               WHERE g.canonical_work_id = ? AND f.merged = 1 AND f.sha256 != ''
                 AND f.sha256 != ?
               UNION ALL
               SELECT 1 FROM work_relations WHERE source = 'flow_v2_trailing_split'
                 AND (work_id = ? OR related_work_id = ?)
               LIMIT 1""",
            (eid, work_id, ed["raw_sha256"], work_id, work_id),
        ).fetchone()
        if has_other_sources:
            raise ValueError("这个版本包含合并或拆分后的正文。请使用重新清洗，避免用单份原稿覆盖现有正文")
    if mode == "redecode" or (not clean_text and not ed["clean_sha256"]):
        raw = blobs.read_bytes(ed["raw_sha256"]) if ed["raw_sha256"] else None
        if not raw:
            raise ValueError("该版本缺少可读原稿")
        clean_text, encoding, _ = decode_novel_bytes_traced(raw, ed["original_filename"])
    if mode != "resplit":
        cleaned = clean_content_and_build_manifest(clean_text, source_name=ed["original_filename"])
        clean_text = cleaned["cleaned_text"]
        clean_rules = cleaned["stats"]
    if not clean_text.strip():
        raise ValueError("该版本正文为空或无法读取")
    with db.write() as wconn:
        latest = wconn.execute(
            """SELECT e.raw_sha256, e.clean_sha256, w.active_edition_id FROM editions e
               JOIN works w ON w.work_id = e.work_id
               WHERE e.edition_id = ? AND w.work_id = ? AND w.deleted_at IS NULL""",
            (eid, work_id),
        ).fetchone()
        if not latest or tuple(latest) != (ed["raw_sha256"], ed["clean_sha256"], w["active_edition_id"]):
            raise ValueError("处理期间作品版本已更新，请刷新后再试")
        if clean_rules is not None:
            clean_sha = blobs.put_bytes(clean_text, media_type="text/plain", ext="txt")
            wconn.execute(
                "UPDATE editions SET encoding = ?, clean_sha256 = ?, oph_sketch = ?, clean_rules_json = ? WHERE edition_id = ?",
                (encoding, clean_sha, compute_oph_sketch(clean_text), json.dumps(clean_rules, ensure_ascii=False), eid),
            )
        chapter_count, chunk_count = _rebuild_edition_chunks(wconn, db, eid, work_id, clean_text, old_text=old_clean_text)
        wconn.execute(
            "UPDATE editions SET chapter_count = ?, char_count = ?, line_count = ? WHERE edition_id = ?",
            (chapter_count, len(clean_text), clean_text.count("\n") + 1, eid),
        )
        wconn.execute("UPDATE works SET active_edition_id = ?, updated_at = ? WHERE work_id = ?", (eid, utc_now_iso(), work_id))
    return {
        "ok": True, "work_id": work_id, "edition_id": eid, "chapter_count": chapter_count, "chunk_count": chunk_count,
        "char_count": len(clean_text), "collapsed_duplicate_blocks": (clean_rules or {}).get("collapsed_duplicate_blocks", 0),
        "cleanup_review_reason": (clean_rules or {}).get("cleanup_review_reason", ""),
    }


def split_flow_v2_group(
    db: Any,
    group_id: str,
    file_ids: list[str],
    *,
    new_name: str | None = None,
    actor: str = "user",
    reason: str = "",
    scheduler: Any = None,
) -> dict[str, Any]:
    selected = list(dict.fromkeys(str(x) for x in file_ids if str(x).strip()))
    now = utc_now_iso()
    with db.write() as conn:
        apply_flow_v2_schema(conn)
        row = conn.execute("SELECT * FROM work_groups WHERE group_id = ?", (group_id,)).fetchone()
        if not row:
            raise KeyError("title_coarse_group_not_found")
        members = conn.execute("SELECT * FROM work_group_files WHERE group_id = ?", (group_id,)).fetchall()
        member_by_id = {m["file_id"]: m for m in members}
        moved = [fid for fid in selected if fid in member_by_id]
        remain = [m["file_id"] for m in members if m["file_id"] not in set(moved)]
        if not moved or not remain:
            raise ValueError("拆分必须保留原组至少一个成员，且至少拆出一个成员")
        new_gid = "fg_split_" + hashlib.sha256(f"{group_id}|{'|'.join(sorted(moved))}".encode("utf-8")).hexdigest()[:10]
        names = [member_by_id[fid]["source_name"] for fid in moved]
        conn.execute(
            """INSERT OR REPLACE INTO work_groups
               (group_id, last_run_id, name, status, canonical_file_id, needs_review, summary_json, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                new_gid,
                row["last_run_id"],
                (new_name or "").strip() or " / ".join(names[:3]),
                "confirmed",
                moved[0] if moved else "",
                0,
                json.dumps({"manual_split": True, "actor": actor, "reason": reason}, ensure_ascii=False),
                now,
                now,
            ),
        )
        conn.execute(
            "UPDATE work_group_files SET group_id = ? WHERE group_id = ? AND file_id IN (%s)" % ",".join("?" for _ in moved),
            [new_gid, group_id, *moved],
        )
        hashes = [member_by_id[fid]["sha256"] for fid in moved if member_by_id[fid]["sha256"]]
        if hashes:
            conn.execute(
                "UPDATE raw_files SET group_id = ?, updated_at = ? WHERE group_id = ? AND sha256 IN (%s)"
                % ",".join("?" for _ in hashes),
                [new_gid, now, group_id, *hashes],
            )
        remaining_names = [member_by_id[fid]["source_name"] for fid in remain]
        old_base = row["canonical_file_id"]
        if old_base in moved:
            conn.execute(
                """UPDATE work_groups SET canonical_file_id = ?, canonical_work_id = ''
                   WHERE group_id = ?""",
                (remain[0], group_id),
            )
            conn.execute(
                """UPDATE work_groups SET canonical_file_id = ?, canonical_work_id = ?, series_id = ?
                   WHERE group_id = ?""",
                (old_base, row["canonical_work_id"], row["series_id"], new_gid),
            )
        conn.execute(
            "UPDATE work_groups SET name = ?, status = 'confirmed', needs_review = 0, updated_at = ? WHERE group_id = ?",
            (" / ".join(remaining_names[:3]), now, group_id),
        )
        series_ids = _confirm_group_works(conn, (group_id, new_gid))
    series_queue = scheduler.register_series_for_maintenance(series_ids) if scheduler is not None and series_ids else None
    return {
        "coarse_group_id": group_id,
        "moved_title_ids": moved,
        "new_group": {"coarse_group_id": new_gid, "name": (new_name or "").strip() or " / ".join(names[:3]), "status": "confirmed", "size": len(moved)},
        "parent": {"coarse_group_id": group_id, "name": " / ".join(remaining_names[:3]), "status": "confirmed", "size": len(remain)},
        "actor": actor,
        "reason": reason,
        "series_queue": series_queue,
    }
