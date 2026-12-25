"""01_数据底座.md §五 字段级 JSON Diff 操作账本与 409 undo_conflict 冲突检测撤销引擎."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..ids import new_id
from .db import Db, utc_now_iso

ALLOWED_TABLES = {
    "settings",
    "series",
    "works",
    "editions",
    "chapters",
    "chunks",
    "chunk_revisions",
    "quotes",
    "entities",
    "relations",
    "relation_phases",
    "extension_values",
    "change_proposals",
}


class UndoConflictError(RuntimeError):
    """目标记录已被后续操作修改，拒绝强制回滚（AC-24）."""

    def __init__(self, detail: str, conflicts: list[dict[str, Any]]) -> None:
        super().__init__(detail)
        self.conflicts = conflicts


def _where_pk(pk: dict[str, Any]) -> tuple[str, list[Any]]:
    cols = list(pk.keys())
    clause = " AND ".join(f"{c} = ?" for c in cols)
    vals = [pk[c] for c in cols]
    return clause, vals


def write_with_snapshot(
    conn: sqlite3.Connection,
    actor: str,
    action_type: str,
    summary: str,
    changes: list[dict[str, Any]],
    reason: str = "",
) -> str:
    """在同一个写事务内记录字段级 before/after Diff 并应用修改，返回 op_id.

    changes 每项格式：
      - 更新列：{"table": "works", "op": "update", "pk": {"work_id": "..."}, "values": {"title": "新名"}}
      - 插入行：{"table": "entities", "op": "insert", "pk": {"entity_id": "..."}, "values": {...完整列...}}
      - 删除行：{"table": "extension_values", "op": "delete", "pk": {"value_id": "..."}}
    """
    before_tables: dict[str, list[dict[str, Any]]] = {}
    after_tables: dict[str, list[dict[str, Any]]] = {}

    for ch in changes:
        tbl = ch["table"]
        if tbl not in ALLOWED_TABLES:
            raise ValueError(f"不允许快照写入的数据表: {tbl}")
        op = ch["op"]
        pk: dict[str, Any] = ch["pk"]
        vals: dict[str, Any] = ch.get("values", {})
        where_sql, where_args = _where_pk(pk)

        if op == "insert":
            before_tables.setdefault(tbl, []).append({"pk": pk, "row": None})
            all_cols = {**pk, **vals}
            col_names = list(all_cols.keys())
            placeholders = ", ".join("?" for _ in col_names)
            conn.execute(
                f"INSERT INTO {tbl} ({', '.join(col_names)}) VALUES ({placeholders})",
                [all_cols[c] for c in col_names],
            )
            after_tables.setdefault(tbl, []).append({"pk": pk, "row": all_cols})

        elif op == "update":
            if not vals:
                continue
            col_names = list(vals.keys())
            cur_row = conn.execute(
                f"SELECT {', '.join(col_names)} FROM {tbl} WHERE {where_sql}",
                where_args,
            ).fetchone()
            if cur_row is None:
                raise KeyError(f"{tbl} 未找到主键 {pk}")
            old_subset = {c: cur_row[c] for c in col_names}
            before_tables.setdefault(tbl, []).append({"pk": pk, "row": old_subset})

            set_sql = ", ".join(f"{c} = ?" for c in col_names)
            conn.execute(
                f"UPDATE {tbl} SET {set_sql} WHERE {where_sql}",
                [vals[c] for c in col_names] + where_args,
            )
            after_tables.setdefault(tbl, []).append({"pk": pk, "row": dict(vals)})

        elif op == "delete":
            cur_row = conn.execute(f"SELECT * FROM {tbl} WHERE {where_sql}", where_args).fetchone()
            if cur_row is None:
                continue
            full_old = dict(cur_row)
            before_tables.setdefault(tbl, []).append({"pk": pk, "row": full_old})
            conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", where_args)
            after_tables.setdefault(tbl, []).append({"pk": pk, "row": None})
        else:
            raise ValueError(f"未知快照操作类型: {op}")

    op_id = new_id("op")
    conn.execute(
        """INSERT INTO operation_log
           (op_id, actor, action_type, summary, reason, before_snapshot, after_snapshot, is_reverted, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)""",
        (
            op_id,
            actor,
            action_type,
            summary,
            reason,
            json.dumps({"tables": before_tables}, ensure_ascii=False),
            json.dumps({"tables": after_tables}, ensure_ascii=False),
            utc_now_iso(),
        ),
    )
    return op_id


def undo_operation(db: Db, op_id: str, actor: str = "user") -> dict[str, Any]:
    """AC-05 & AC-24：校验当前值等于 after_snapshot 后回滚至 before_snapshot；若被后续改动过则抛 UndoConflictError."""
    with db.write() as conn:
        op_row = conn.execute("SELECT * FROM operation_log WHERE op_id = ?", (op_id,)).fetchone()
        if op_row is None:
            raise KeyError(f"未找到操作记录: {op_id}")
        if int(op_row["is_reverted"]) == 1:
            raise UndoConflictError("该操作已经撤销过，不可重复撤销", [{"op_id": op_id}])
        if op_row["action_type"] in ("migrate_v072", "undo"):
            raise UndoConflictError("迁移与撤销记录本身不支持再次撤销", [{"op_id": op_id}])

        before_tables = json.loads(op_row["before_snapshot"]).get("tables", {})
        after_tables = json.loads(op_row["after_snapshot"]).get("tables", {})

        conflicts: list[dict[str, Any]] = []
        # 1. 冲突预校验（逆序检查）
        for tbl, after_items in after_tables.items():
            for item in after_items:
                pk = item["pk"]
                expected = item["row"]
                where_sql, where_args = _where_pk(pk)
                if expected is None:
                    exists = conn.execute(f"SELECT 1 FROM {tbl} WHERE {where_sql}", where_args).fetchone()
                    if exists is not None:
                        conflicts.append({"table": tbl, "pk": pk, "reason": "已删除的主键被重新插入"})
                else:
                    cols = list(expected.keys())
                    live = conn.execute(
                        f"SELECT {', '.join(cols)} FROM {tbl} WHERE {where_sql}",
                        where_args,
                    ).fetchone()
                    if live is None:
                        conflicts.append({"table": tbl, "pk": pk, "reason": "目标行已被后续操作删除"})
                    else:
                        for c in cols:
                            if live[c] != expected[c]:
                                conflicts.append(
                                    {"table": tbl, "pk": pk, "column": c, "expected": expected[c], "actual": live[c]}
                                )

        if conflicts:
            raise UndoConflictError("后续操作已修改了相关字段，为防止冲掉新改动，拒绝撤销", conflicts)

        # 2. 按逆序写回 before_snapshot
        for tbl in reversed(list(before_tables.keys())):
            items = list(reversed(before_tables[tbl]))
            for item in items:
                pk = item["pk"]
                prev_row = item["row"]
                where_sql, where_args = _where_pk(pk)
                if prev_row is None:
                    conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", where_args)
                else:
                    live_exists = conn.execute(f"SELECT 1 FROM {tbl} WHERE {where_sql}", where_args).fetchone()
                    if live_exists is None:
                        cols = list(prev_row.keys())
                        placeholders = ", ".join("?" for _ in cols)
                        conn.execute(
                            f"INSERT INTO {tbl} ({', '.join(cols)}) VALUES ({placeholders})",
                            [prev_row[c] for c in cols],
                        )
                    else:
                        cols = [c for c in prev_row.keys() if c not in pk]
                        if cols:
                            set_sql = ", ".join(f"{c} = ?" for c in cols)
                            conn.execute(
                                f"UPDATE {tbl} SET {set_sql} WHERE {where_sql}",
                                [prev_row[c] for c in cols] + where_args,
                            )

        conn.execute("UPDATE operation_log SET is_reverted = 1 WHERE op_id = ?", (op_id,))
        undo_log_id = new_id("op")
        conn.execute(
            """INSERT INTO operation_log
               (op_id, actor, action_type, summary, reason, before_snapshot, after_snapshot, is_reverted, created_at)
               VALUES (?, ?, 'undo', ?, '', '{}', '{}', 0, ?)""",
            (undo_log_id, actor, f"撤销操作：{op_row['summary']}", utc_now_iso()),
        )
        return {"ok": True, "reverted_op_id": op_id, "summary": op_row["summary"], "undo_op_id": undo_log_id}
