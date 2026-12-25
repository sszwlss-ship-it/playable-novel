"""脉络前统一总闸：所有 flow-v2 作品完成标签/作者/元数据与分组确认后，才允许排 recap."""

from __future__ import annotations

import json
from typing import Any


_MATCH_GROUP_SOURCE = """f.source_name = e.original_filename AND (
    f.sha256 = e.raw_sha256 OR (
        f.sha256 = '' AND NOT EXISTS (
            SELECT 1 FROM editions other JOIN works ow ON ow.work_id = other.work_id
            WHERE other.original_filename = e.original_filename
              AND other.work_id != e.work_id AND ow.deleted_at IS NULL
        )
    )
)"""


def _has_effective_tags(conn: Any, work_id: str) -> bool:
    rows = conn.execute(
        """SELECT payload_json FROM extension_values
           WHERE target_kind = 'work' AND target_id = ? AND ext_key = 'work.tags'
             AND sub_key IN ('taxonomy', 'sniffed') AND is_active = 1""",
        (work_id,),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "[]")
        except Exception:
            continue
        if isinstance(payload, list) and any(str(x).strip() for x in payload):
            return True
    return False


def _linked_group_row(conn: Any, work_id: str) -> Any:
    return conn.execute(
        f"""SELECT g.group_id, g.status, g.needs_review
           FROM editions e
           JOIN work_group_files f ON {_MATCH_GROUP_SOURCE}
           JOIN work_groups g ON g.group_id = f.group_id
           WHERE e.work_id = ?
           ORDER BY CASE WHEN e.edition_role = 'spine' THEN 0 ELSE 1 END, e.rowid
           LIMIT 1""",
        (work_id,),
    ).fetchone()


def work_blockers(conn: Any, work_row: Any) -> list[str]:
    wid = str(work_row["work_id"])
    reasons: list[str] = []
    if not str(work_row["title"] or "").strip():
        reasons.append("missing_title")
    keys = set(work_row.keys()) if hasattr(work_row, "keys") else set()
    persistent_status = str(work_row["group_status"] or "") if "group_status" in keys else ""
    if persistent_status == "waiting_base":
        reasons.append("waiting_base")
    elif persistent_status == "needs_review":
        reasons.append("group_needs_review")
    # 作者缺失不阻断 recap：文件名未写作者时，由脉络阶段附带识别后回填 works.author
    if not _has_effective_tags(conn, wid):
        reasons.append("missing_tags")
    group = _linked_group_row(conn, wid)
    if group is not None:
        if (bool(group["needs_review"]) or str(group["status"] or "") == "needs_review") and "group_needs_review" not in reasons:
            reasons.append("group_needs_review")
        elif str(group["status"] or "") == "waiting_base" and "waiting_base" not in reasons:
            reasons.append("waiting_base")
        elif str(group["status"] or "") not in ("confirmed", "waiting_base", "needs_review"):
            reasons.append("group_not_confirmed")
    ed_id = str(work_row["active_edition_id"] or "")
    if not ed_id:
        reasons.append("missing_active_edition")
    else:
        chunk_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ?", (ed_id,)
        ).fetchone()["c"]
        if int(chunk_cnt) == 0:
            reasons.append("missing_chunks")
    return reasons


def check_prerecap_readiness(db: Any, work_id: str | None = None, *, work_ids: list[str] | None = None) -> dict[str, Any]:
    """检查全馆（或指定作品）是否满足脉络前条件；不建新表，只读现有表."""
    conn = db.read_conn()
    # 旧库/旧单测没有 flow_v2 数据时，不拦截既有手工排脉络路径
    has_flow = conn.execute("SELECT EXISTS(SELECT 1 FROM work_group_files) AS c").fetchone()["c"]
    if int(has_flow) == 0:
        return {"ready": True, "blockers": [], "checked_works": 0, "ready_works": 0, "flow_v2": False}

    if work_id:
        rows = conn.execute(
            "SELECT work_id, title, author, active_edition_id, group_status, group_source FROM works WHERE work_id = ? AND deleted_at IS NULL",
            (work_id,),
        ).fetchall()
    elif work_ids is not None:
        rows = conn.execute(
            """SELECT work_id, title, author, active_edition_id, group_status, group_source FROM works
               WHERE deleted_at IS NULL AND is_hidden = 0 AND work_id IN (SELECT value FROM json_each(?))""",
            (json.dumps(work_ids),),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""SELECT w.work_id, w.title, w.author, w.active_edition_id, w.group_status, w.group_source
               FROM works w
               WHERE w.deleted_at IS NULL AND COALESCE(w.is_hidden, 0) = 0
                 AND (
                     w.group_source = 'flow_v2' OR EXISTS (
                         SELECT 1 FROM editions e
                         JOIN work_group_files f ON {_MATCH_GROUP_SOURCE}
                         WHERE e.work_id = w.work_id
                     )
                 )
               ORDER BY w.work_id"""
        ).fetchall()
    blockers: list[dict[str, Any]] = []
    ready_works = 0
    for row in rows:
        reasons = work_blockers(conn, row)
        if reasons:
            blockers.append({"work_id": row["work_id"], "title": row["title"], "reasons": reasons})
        else:
            ready_works += 1
    return {
        "ready": len(blockers) == 0,
        "blockers": blockers,
        "checked_works": len(rows),
        "ready_works": ready_works,
        "flow_v2": True,
    }


def format_blocker_message(gate: dict[str, Any], limit: int = 5) -> str:
    blockers = gate.get("blockers") or []
    preview = "；".join(
        f"《{b.get('title') or b.get('work_id')}》{','.join(b.get('reasons') or [])}"
        for b in blockers[:limit]
    )
    more = f" 等 {len(blockers)} 本" if len(blockers) > limit else ""
    return f"脉络前准备未完成：{preview}{more}"
