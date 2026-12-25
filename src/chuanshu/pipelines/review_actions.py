"""人工处理待审队列项（resolved / dismissed / pending）."""

from __future__ import annotations

from typing import Any

from ..storage.db import utc_now_iso


def resolve_review_item(
    db: Any,
    item_id: str,
    status: str = "resolved",
    actor: str = "user",
    reason: str = "",
) -> dict[str, Any]:
    if status not in ("resolved", "dismissed", "pending"):
        raise ValueError("status 只能为 resolved / dismissed / pending")
    now = utc_now_iso()
    with db.write() as conn:
        row = conn.execute("SELECT * FROM review_queue WHERE item_id = ?", (item_id,)).fetchone()
        if not row:
            raise KeyError("review_item_not_found")
        conn.execute(
            "UPDATE review_queue SET status = ?, decided_by = ?, decided_at = ? WHERE item_id = ?",
            (status, actor if status != "pending" else "", now if status != "pending" else None, item_id),
        )
    return {"item_id": item_id, "status": status}
