"""统一「待你拍板」口径的唯一数据源：馆长话术、顶部徽章、述职简报、任务台都从这里取数."""

from __future__ import annotations

import json
from typing import Any

from ..storage.db import Db


def build_attention_summary(db: Db) -> dict[str, Any]:
    conn = db.read_conn()
    intake_pending = (
        int(conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE state = 'awaiting_approval' AND stage_key = 'raw'").fetchone()["c"] or 0)
        + int(conn.execute("SELECT COUNT(*) AS c FROM work_groups WHERE status = 'needs_review'").fetchone()["c"] or 0)
    )
    waiting_base_works = int(
        conn.execute("SELECT COUNT(*) AS c FROM works WHERE deleted_at IS NULL AND group_status = 'waiting_base'").fetchone()["c"] or 0
    )
    failed_tasks = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM tasks WHERE waits_for_person = 1 AND state = 'failed'"
        ).fetchone()["c"]
    )
    frozen_tasks = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM tasks WHERE waits_for_person = 1 AND state IN ('failed','awaiting_approval')"
        ).fetchone()["c"]
    )
    draft_chunk_works = int(
        conn.execute(
            """SELECT COUNT(*) AS c FROM (
                   SELECT w.work_id
                   FROM works w
                   JOIN chunks c ON c.edition_id = w.active_edition_id
                   WHERE w.deleted_at IS NULL AND w.is_hidden = 0 AND c.recap_state = 'draft_ready'
                   GROUP BY w.work_id
               )"""
        ).fetchone()["c"]
    )
    pending_proposals = int(
        conn.execute("SELECT COUNT(*) AS c FROM change_proposals WHERE status = 'pending'").fetchone()["c"]
    )
    open_alerts = int(conn.execute("SELECT COUNT(*) AS c FROM alerts WHERE state = 'open'").fetchone()["c"])

    shift_red = 0
    shift_yellow = 0
    shift_created_at = ""
    try:
        rep = conn.execute(
            "SELECT report_json, created_at FROM boss_periodic_reports ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if rep:
            rep_data = json.loads(rep["report_json"] or "{}")
            shift_red = len(rep_data.get("red_dilemma_decisions") or [])
            shift_yellow = len(rep_data.get("yellow_batch_proposals") or [])
            shift_created_at = str(rep["created_at"] or "")
    except (ValueError, KeyError, TypeError):
        pass

    inbox_total = intake_pending + failed_tasks + draft_chunk_works + pending_proposals
    return {
        "inbox_total": inbox_total,
        "breakdown": {
            "proposal": pending_proposals,
            "failed_task": failed_tasks,
            "intake": intake_pending,
            "draft_chunks": draft_chunk_works,
        },
        "pending_proposals": pending_proposals,
        "frozen_tasks": frozen_tasks,
        "failed_tasks": failed_tasks,
        "intake_pending": intake_pending,
        "draft_chunk_works": draft_chunk_works,
        "open_alerts": open_alerts,
        "waiting_base_works": waiting_base_works,
        "shift_red": shift_red,
        "shift_yellow": shift_yellow,
        "shift_report_created_at": shift_created_at,
    }
