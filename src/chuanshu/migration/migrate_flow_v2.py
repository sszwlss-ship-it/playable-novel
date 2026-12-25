"""旧版 flow_v2 跑批快照三表清理器.

编组状态已扶正为持久化的 work_groups / work_group_files 表（定义在 storage/schema.py 唯一版本真源），
不再每次跑批 DELETE FROM 全表抹除，也不会出现“新扫一本书，上次待审核编组全丢”的事故。
本模块仅负责在启动迁移时清掉遗留的 flow_v2_runs / flow_v2_groups / flow_v2_files 快照表。
"""

from __future__ import annotations

import sqlite3

LEGACY_SNAPSHOT_TABLES = ("flow_v2_files", "flow_v2_groups", "flow_v2_runs")


def apply(conn: sqlite3.Connection) -> list[str]:
    """幂等清理旧 flow_v2 快照表，返回被清理的表名列表."""
    dropped: list[str] = []
    for name in LEGACY_SNAPSHOT_TABLES:
        row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        if row:
            conn.execute(f"DROP TABLE {name}")
            dropped.append(name)
    return dropped
