"""异步馆务公文信箱（agent_mailboxes，含多步追问查证轨迹）、跨天悬案卷宗（agent_open_cases）与老板述职报告归档库."""

from __future__ import annotations

import json
from typing import Any

from ..ids import new_id
from ..storage.db import Db, utc_now_iso
from .schemas import BossPeriodicReport, MailboxEnvelope, OpenCaseDossier

class AgentMailboxStore:
    """持久化异步馆务信箱、跨天悬案卷宗与老板简报仓库（表结构统一由 storage/schema.py 定义）."""

    def __init__(self, db: Db) -> None:
        self.db = db

    # ==================== 异步信件收发 ====================

    def send_mail(
        self,
        *,
        sender: str,
        recipient: str,
        kind: str,
        subject: str,
        hypothesis_or_verdict: str,
        work_id: str = "",
        peer_work_id: str = "",
        case_id: str = "",
        recommended_action: str = "",
        recommended_args: dict[str, Any] | None = None,
        quote_ids: list[str] | None = None,
        investigation_trace: list[dict[str, Any]] | None = None,
        confidence: float = 0.85,
    ) -> MailboxEnvelope:
        now = utc_now_iso()
        env = MailboxEnvelope(
            mail_id=new_id("mail"),
            case_id=case_id or new_id("case"),
            sender=sender,  # type: ignore[arg-type]
            recipient=recipient,  # type: ignore[arg-type]
            kind=kind,  # type: ignore[arg-type]
            work_id=work_id or "",
            peer_work_id=peer_work_id or "",
            subject=subject[:160],
            hypothesis_or_verdict=hypothesis_or_verdict[:900],
            recommended_action=recommended_action,
            recommended_args=dict(recommended_args or {}),
            quote_ids=list(quote_ids or []),
            investigation_trace=list(investigation_trace or []),
            confidence=round(float(confidence), 3),
            status="unread",
            created_at=now,
        )
        with self.db.write() as conn:
            conn.execute(
                """INSERT INTO agent_mailboxes
                   (mail_id, case_id, sender, recipient, kind, work_id, peer_work_id, subject,
                    hypothesis_or_verdict, recommended_action, recommended_args_json, quote_ids_json,
                    investigation_trace_json, confidence, status, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unread', ?)""",
                (
                    env.mail_id,
                    env.case_id,
                    env.sender,
                    env.recipient,
                    env.kind,
                    env.work_id,
                    env.peer_work_id,
                    env.subject,
                    env.hypothesis_or_verdict,
                    env.recommended_action,
                    json.dumps(env.recommended_args, ensure_ascii=False),
                    json.dumps(env.quote_ids, ensure_ascii=False),
                    json.dumps(env.investigation_trace, ensure_ascii=False),
                    env.confidence,
                    env.created_at,
                ),
            )
        return env

    def fetch_inbox(self, recipient: str, status: str = "unread", limit: int = 12) -> list[MailboxEnvelope]:
        rows = self.db.read_conn().execute(
            """SELECT * FROM agent_mailboxes
               WHERE recipient = ? AND status = ?
               ORDER BY created_at ASC LIMIT ?""",
            (recipient, status, limit),
        ).fetchall()
        return [self._row_to_envelope(r) for r in rows]

    def mark_mail_status(self, mail_id: str, status: str) -> None:
        with self.db.write() as conn:
            conn.execute("UPDATE agent_mailboxes SET status = ? WHERE mail_id = ?", (status, mail_id))

    def list_recent_dialogue(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.read_conn().execute(
            "SELECT * FROM agent_mailboxes ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [self._row_to_envelope(r).to_dict() for r in rows]

    @staticmethod
    def _row_to_envelope(row: Any) -> MailboxEnvelope:
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        trace_raw = row["investigation_trace_json"] if "investigation_trace_json" in keys else "[]"
        return MailboxEnvelope(
            mail_id=row["mail_id"],
            case_id=row["case_id"],
            sender=row["sender"],
            recipient=row["recipient"],
            kind=row["kind"],
            work_id=row["work_id"],
            peer_work_id=row["peer_work_id"],
            subject=row["subject"],
            hypothesis_or_verdict=row["hypothesis_or_verdict"],
            recommended_action=row["recommended_action"],
            recommended_args=json.loads(row["recommended_args_json"] or "{}"),
            quote_ids=json.loads(row["quote_ids_json"] or "[]"),
            investigation_trace=json.loads(trace_raw or "[]"),
            confidence=float(row["confidence"]),
            status=row["status"],
            created_at=row["created_at"],
        )

    # ==================== 跨天追踪悬案卷宗 ====================

    def park_open_case(
        self,
        *,
        work_id: str,
        question: str,
        initial_hypothesis: str,
        peer_work_id: str = "",
        wake_condition_type: str = "min_approved_chunks",
        wake_threshold: int = 2,
        evidence_notes: list[str] | None = None,
        quote_ids: list[str] | None = None,
        case_id: str = "",
    ) -> OpenCaseDossier:
        now = utc_now_iso()
        cid = case_id or new_id("case")
        dossier = OpenCaseDossier(
            case_id=cid,
            work_id=work_id,
            peer_work_id=peer_work_id,
            question=question[:240],
            initial_hypothesis=initial_hypothesis[:300],
            wake_condition_type=wake_condition_type,  # type: ignore[arg-type]
            wake_threshold=max(1, int(wake_threshold)),
            evidence_notes=list(evidence_notes or []),
            quote_ids=list(quote_ids or []),
            state="parked",
            created_at=now,
            updated_at=now,
        )
        with self.db.write() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO agent_open_cases
                   (case_id, work_id, peer_work_id, question, initial_hypothesis,
                    wake_condition_type, wake_threshold, evidence_notes_json, quote_ids_json,
                    state, resolution, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'parked', '', ?, ?)""",
                (
                    dossier.case_id,
                    dossier.work_id,
                    dossier.peer_work_id,
                    dossier.question,
                    dossier.initial_hypothesis,
                    dossier.wake_condition_type,
                    dossier.wake_threshold,
                    json.dumps(dossier.evidence_notes, ensure_ascii=False),
                    json.dumps(dossier.quote_ids, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return dossier

    def scan_and_wake_mature_cases(self) -> list[OpenCaseDossier]:
        conn = self.db.read_conn()
        parked = conn.execute("SELECT * FROM agent_open_cases WHERE state = 'parked'").fetchall()
        woken: list[OpenCaseDossier] = []
        now = utc_now_iso()
        for r in parked:
            wid = r["work_id"]
            w = conn.execute("SELECT active_edition_id FROM works WHERE work_id = ? AND deleted_at IS NULL", (wid,)).fetchone()
            if not w or not w["active_edition_id"]:
                continue
            ed_id = w["active_edition_id"]
            cond = r["wake_condition_type"]
            thresh = int(r["wake_threshold"] or 1)
            mature = False
            if cond == "min_approved_chunks":
                cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state = 'approved'",
                    (ed_id,),
                ).fetchone()["c"]
                mature = int(cnt) >= thresh
            elif cond == "min_draft_chunks":
                cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state IN ('draft_ready','approved')",
                    (ed_id,),
                ).fetchone()["c"]
                mature = int(cnt) >= thresh
            elif cond == "new_edition_imported":
                cnt = conn.execute("SELECT COUNT(*) AS c FROM editions WHERE work_id = ?", (wid,)).fetchone()["c"]
                mature = int(cnt) >= thresh

            if mature:
                with self.db.write() as wconn:
                    wconn.execute(
                        "UPDATE agent_open_cases SET state = 'ready_to_wake', updated_at = ? WHERE case_id = ?",
                        (now, r["case_id"]),
                    )
                woken.append(
                    OpenCaseDossier(
                        case_id=r["case_id"],
                        work_id=wid,
                        peer_work_id=r["peer_work_id"],
                        question=r["question"],
                        initial_hypothesis=r["initial_hypothesis"],
                        wake_condition_type=cond,
                        wake_threshold=thresh,
                        evidence_notes=json.loads(r["evidence_notes_json"] or "[]"),
                        quote_ids=json.loads(r["quote_ids_json"] or "[]"),
                        state="ready_to_wake",
                        created_at=r["created_at"],
                        updated_at=now,
                    )
                )
        return woken

    def close_case(self, case_id: str, resolution: str) -> None:
        with self.db.write() as conn:
            conn.execute(
                "UPDATE agent_open_cases SET state = 'closed', resolution = ?, updated_at = ? WHERE case_id = ?",
                (resolution[:400], utc_now_iso(), case_id),
            )

    # ==================== 老板定时述职简报归档 ====================

    def save_boss_report(self, report: BossPeriodicReport) -> BossPeriodicReport:
        md = report.render_plain_markdown()
        with self.db.write() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO boss_periodic_reports
                   (report_id, health_score, headline, report_json, markdown_txt, is_read, created_at)
                   VALUES (?, ?, ?, ?, ?, 0, ?)""",
                (
                    report.report_id,
                    int(report.health_score),
                    report.headline_plain,
                    json.dumps(report.to_dict(), ensure_ascii=False),
                    md,
                    report.created_at,
                ),
            )
        return report

    def get_latest_boss_report(self) -> dict[str, Any] | None:
        row = self.db.read_conn().execute(
            "SELECT * FROM boss_periodic_reports ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        return {
            "report_id": row["report_id"],
            "health_score": row["health_score"],
            "headline": row["headline"],
            "markdown": row["markdown_txt"],
            "report": json.loads(row["report_json"] or "{}"),
            "is_read": bool(row["is_read"]),
            "created_at": row["created_at"],
        }

    def list_open_cases(self, include_closed: bool = False, limit: int = 15) -> list[dict[str, Any]]:
        sql = "SELECT * FROM agent_open_cases"
        if not include_closed:
            sql += " WHERE state != 'closed'"
        sql += " ORDER BY updated_at DESC LIMIT ?"
        rows = self.db.read_conn().execute(sql, (limit,)).fetchall()
        return [
            {
                "case_id": r["case_id"],
                "work_id": r["work_id"],
                "peer_work_id": r["peer_work_id"],
                "question": r["question"],
                "initial_hypothesis": r["initial_hypothesis"],
                "wake_condition_type": r["wake_condition_type"],
                "wake_threshold": int(r["wake_threshold"] or 1),
                "evidence_notes": json.loads(r["evidence_notes_json"] or "[]"),
                "quote_ids": json.loads(r["quote_ids_json"] or "[]"),
                "state": r["state"],
                "resolution": r["resolution"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def mark_boss_reports_read(self, report_id: str | None = None) -> dict[str, Any]:
        with self.db.write() as conn:
            if report_id:
                conn.execute("UPDATE boss_periodic_reports SET is_read = 1 WHERE report_id = ?", (report_id,))
            else:
                conn.execute("UPDATE boss_periodic_reports SET is_read = 1 WHERE is_read = 0")
        return {"ok": True}

    def get_unread_report_count(self) -> int:
        row = self.db.read_conn().execute("SELECT COUNT(*) AS c FROM boss_periodic_reports WHERE is_read = 0").fetchone()
        return int(row["c"] or 0) if row else 0
