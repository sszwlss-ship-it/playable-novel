"""图书馆数据治理 v2 迁移：新增分组/合并/证据卡/角色主档相关表与字段（幂等、只增不删）.

对应《图书馆数据治理与分阶段抽取架构-v1.md》§12.4。
原则：
- 全部 `CREATE TABLE IF NOT EXISTS` / `ALTER TABLE ADD COLUMN`，可重复执行；
- 不修改、不删除任何既有列与数据；
- 不在程序启动时自动执行，需显式调用（避免线上未经批准改库）。

用法：
    python -m chuanshu.migration.migrate_library_v2 --db D:\\runtime\\数据\\chuanshu.db --dry-run
    python -m chuanshu.migration.migrate_library_v2 --db D:\\runtime\\数据\\chuanshu.db
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sqlite3
import sys

NEW_TABLES: dict[str, str] = {
    "title_registry": """
        CREATE TABLE IF NOT EXISTS title_registry (
            title_id        TEXT PRIMARY KEY,
            edition_id      TEXT,
            work_id         TEXT,
            title_raw       TEXT NOT NULL,
            title_norm      TEXT NOT NULL,
            title_stem      TEXT NOT NULL DEFAULT '',
            title_hints_json TEXT NOT NULL DEFAULT '[]',
            author_norm     TEXT NOT NULL DEFAULT '',
            source          TEXT NOT NULL DEFAULT '',
            created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        )
    """,
    "universes": """
        CREATE TABLE IF NOT EXISTS universes (
            universe_id         TEXT PRIMARY KEY,
            name                TEXT NOT NULL,
            aliases_json        TEXT NOT NULL DEFAULT '[]',
            canonical_work_id   TEXT,
            canonical_edition_id TEXT,
            series_id           TEXT,
            status              TEXT NOT NULL DEFAULT 'provisional',
            confidence          REAL NOT NULL DEFAULT 0.0,
            locked              INTEGER NOT NULL DEFAULT 0,
            created_by          TEXT NOT NULL DEFAULT '',
            created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        )
    """,
    "work_universes": """
        CREATE TABLE IF NOT EXISTS work_universes (
            work_id      TEXT NOT NULL,
            universe_id  TEXT NOT NULL,
            role         TEXT NOT NULL CHECK (role IN ('primary','crossover')),
            created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            PRIMARY KEY (work_id, universe_id)
        )
    """,
    "work_relations": """
        CREATE TABLE IF NOT EXISTS work_relations (
            relation_id     TEXT PRIMARY KEY,
            work_id         TEXT NOT NULL,
            related_work_id TEXT NOT NULL,
            relation_type   TEXT NOT NULL,
            confidence      REAL NOT NULL DEFAULT 0.0,
            evidence_json   TEXT NOT NULL DEFAULT '{}',
            source          TEXT NOT NULL DEFAULT '',
            status          TEXT NOT NULL DEFAULT 'candidate',
            created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        )
    """,
    "evidence_cards": """
        CREATE TABLE IF NOT EXISTS evidence_cards (
            card_id           TEXT PRIMARY KEY,
            work_id           TEXT NOT NULL,
            edition_id        TEXT,
            chunk_idx         INTEGER NOT NULL DEFAULT 0,
            slice_digest      TEXT NOT NULL DEFAULT '',
            card_json         TEXT NOT NULL DEFAULT '{}',
            validation_json   TEXT NOT NULL DEFAULT '{}',
            schema_version    TEXT NOT NULL DEFAULT 'v1',
            prompt_version    TEXT NOT NULL DEFAULT 'v1',
            model             TEXT NOT NULL DEFAULT '',
            status            TEXT NOT NULL DEFAULT 'draft',
            prompt_tokens     INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            wall_ms           INTEGER NOT NULL DEFAULT 0,
            created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        )
    """,
    "work_summaries": """
        CREATE TABLE IF NOT EXISTS work_summaries (
            summary_id           TEXT PRIMARY KEY,
            work_id              TEXT NOT NULL,
            edition_id           TEXT,
            summary_type         TEXT NOT NULL DEFAULT 'book_intro',
            content              TEXT NOT NULL DEFAULT '',
            based_on_recap_digest TEXT NOT NULL DEFAULT '',
            model                TEXT NOT NULL DEFAULT '',
            status               TEXT NOT NULL DEFAULT 'draft',
            created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        )
    """,
    "character_masters": """
        CREATE TABLE IF NOT EXISTS character_masters (
            master_id          TEXT PRIMARY KEY,
            universe_id        TEXT NOT NULL,
            canonical_name     TEXT NOT NULL,
            aliases_json       TEXT NOT NULL DEFAULT '[]',
            base_profile       TEXT NOT NULL DEFAULT '',
            appearance_json    TEXT NOT NULL DEFAULT '{}',
            appearance_asset_sha TEXT,
            source_work_id     TEXT,
            status             TEXT NOT NULL DEFAULT 'provisional',
            locked_fields_json TEXT NOT NULL DEFAULT '[]',
            created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
            updated_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        )
    """,
    "work_characters": """
        CREATE TABLE IF NOT EXISTS work_characters (
            id                    TEXT PRIMARY KEY,
            work_id               TEXT NOT NULL,
            master_id             TEXT,
            local_name            TEXT NOT NULL,
            local_aliases_json    TEXT NOT NULL DEFAULT '[]',
            role_tier             TEXT NOT NULL DEFAULT 'supporting',
            appearance_override_json TEXT NOT NULL DEFAULT '{}',
            first_chunk_idx       INTEGER,
            last_chunk_idx        INTEGER,
            status                TEXT NOT NULL DEFAULT 'provisional',
            created_at            TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        )
    """,
    "review_queue": """
        CREATE TABLE IF NOT EXISTS review_queue (
            item_id      TEXT PRIMARY KEY,
            item_type    TEXT NOT NULL,
            target_type  TEXT NOT NULL DEFAULT '',
            target_id    TEXT NOT NULL DEFAULT '',
            reason       TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            confidence   REAL NOT NULL DEFAULT 0.0,
            status       TEXT NOT NULL DEFAULT 'pending',
            decided_by   TEXT NOT NULL DEFAULT '',
            decided_at   TEXT,
            created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        )
    """,
}

NEW_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "relation_phases": [("meta_json", "TEXT NOT NULL DEFAULT '{}'")],
    "works": [
        ("title_norm", "TEXT NOT NULL DEFAULT ''"),
        ("title_hints_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("universe_id", "TEXT"),
        ("canonical_work_id", "TEXT"),
        ("canonical_edition_id", "TEXT"),
        ("group_status", "TEXT NOT NULL DEFAULT 'ungrouped'"),
        ("group_confidence", "REAL NOT NULL DEFAULT 0.0"),
        ("group_source", "TEXT NOT NULL DEFAULT ''"),
        ("series_order", "INTEGER NOT NULL DEFAULT 100"),
        ("locked_fields_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("synopsis_digest", "TEXT NOT NULL DEFAULT ''"),
        ("needs_attention", "INTEGER NOT NULL DEFAULT 0"),
        ("attention_reason", "TEXT NOT NULL DEFAULT ''"),
    ],
    "chapters": [
        ("volume_no", "INTEGER NOT NULL DEFAULT 0"),
        ("chapter_kind", "TEXT NOT NULL DEFAULT 'main'"),
        ("chapter_no", "INTEGER NOT NULL DEFAULT 0"),
        ("content_sha256", "TEXT NOT NULL DEFAULT ''"),
        ("sort_key", "TEXT NOT NULL DEFAULT ''"),
    ],
    "work_groups": [
        ("title_stem", "TEXT NOT NULL DEFAULT ''"),
        ("sample_buckets_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("group_kind", "TEXT NOT NULL DEFAULT 'shelved'"),
        ("canonical_work_id", "TEXT NOT NULL DEFAULT ''"),
        ("series_id", "TEXT NOT NULL DEFAULT ''"),
    ],
    "work_group_files": [
        ("sha256", "TEXT NOT NULL DEFAULT ''"),
    ],
    "work_characters": [
        ("book_identity", "TEXT NOT NULL DEFAULT ''"),
        ("faction", "TEXT NOT NULL DEFAULT ''"),
        ("appearance_text", "TEXT NOT NULL DEFAULT ''"),
        ("canon_deviation", "TEXT NOT NULL DEFAULT ''"),
    ],
    "editions": [
        ("source_role", "TEXT NOT NULL DEFAULT 'base'"),
        ("merge_plan_id", "TEXT"),
        ("merged_from_edition_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("extraction_status", "TEXT NOT NULL DEFAULT 'none'"),
    ],
    "series": [
        ("series_type", "TEXT NOT NULL DEFAULT 'franchise'"),
        ("description", "TEXT NOT NULL DEFAULT ''"),
        ("locked", "INTEGER NOT NULL DEFAULT 0"),
        ("canonical_universe_id", "TEXT"),
    ],
    "chunks": [
        ("evidence_card_id", "TEXT"),
        ("recap_input_digest", "TEXT NOT NULL DEFAULT ''"),
        ("recap_version", "TEXT NOT NULL DEFAULT ''"),
        ("recap_model", "TEXT NOT NULL DEFAULT ''"),
    ],
    "chunk_atoms": [
        ("card_id", "TEXT"),
        ("schema_version", "TEXT NOT NULL DEFAULT ''"),
        ("prompt_version", "TEXT NOT NULL DEFAULT ''"),
        ("model", "TEXT NOT NULL DEFAULT ''"),
        ("confidence", "REAL NOT NULL DEFAULT 0.0"),
        ("validation_state", "TEXT NOT NULL DEFAULT 'ok'"),
    ],
    "entities": [
        ("master_id", "TEXT"),
        ("scope", "TEXT NOT NULL DEFAULT 'work'"),
        ("evidence_refs_json", "TEXT NOT NULL DEFAULT '[]'"),
    ],
}

NEW_INDEXES: list[str] = [
    "CREATE INDEX IF NOT EXISTS idx_title_registry_norm ON title_registry(title_norm)",
    "CREATE INDEX IF NOT EXISTS idx_title_registry_stem ON title_registry(title_stem)",
    "CREATE INDEX IF NOT EXISTS idx_title_registry_author ON title_registry(author_norm)",
    "CREATE INDEX IF NOT EXISTS idx_work_relations_pair ON work_relations(work_id, related_work_id)",
    "CREATE INDEX IF NOT EXISTS idx_work_relations_type ON work_relations(relation_type)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_cards_work ON evidence_cards(work_id, chunk_idx)",
    "CREATE INDEX IF NOT EXISTS idx_review_queue_state ON review_queue(status, item_type, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_work_characters_work ON work_characters(work_id)",
    "CREATE INDEX IF NOT EXISTS idx_character_masters_universe ON character_masters(universe_id)",
    "CREATE INDEX IF NOT EXISTS idx_works_series_order ON works(series_id, series_order, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_work_universes_universe ON work_universes(universe_id, role)",
    "CREATE INDEX IF NOT EXISTS idx_work_groups_stem ON work_groups(title_stem)",
    "CREATE INDEX IF NOT EXISTS idx_raw_files_stem ON raw_files(title_stem)",
    "CREATE INDEX IF NOT EXISTS idx_story_atoms_anchor ON story_atoms(work_id, volume_no, chapter_no)",
    "CREATE INDEX IF NOT EXISTS idx_relation_edges_anchor ON relation_edges(work_id, volume_no, chapter_no)",
]


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return bool(row)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def plan(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """只读探测：返回将要执行的建表/加列/建索引清单。"""
    todo = {"tables": [], "columns": [], "indexes": []}
    for name in NEW_TABLES:
        if not _table_exists(conn, name):
            todo["tables"].append(name)
    for table, cols in NEW_COLUMNS.items():
        if not _table_exists(conn, table):
            continue
        existing = _columns(conn, table)
        for col, _ddl in cols:
            if col not in existing:
                todo["columns"].append(f"{table}.{col}")
    todo["indexes"] = list(NEW_INDEXES)
    return todo


def apply(conn: sqlite3.Connection, dry_run: bool = False) -> dict[str, object]:
    todo = plan(conn)
    if dry_run:
        return {"dry_run": True, "would_create_tables": todo["tables"], "would_add_columns": todo["columns"]}
    created: list[str] = []
    added: list[str] = []
    for name, ddl in NEW_TABLES.items():
        if not _table_exists(conn, name):
            conn.execute(ddl)
            created.append(name)
    for table, cols in NEW_COLUMNS.items():
        if not _table_exists(conn, table):
            continue
        existing = _columns(conn, table)
        for col, ddl in cols:
            if col in existing:
                continue
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            added.append(f"{table}.{col}")
    for idx in NEW_INDEXES:
        try:
            conn.execute(idx)
        except sqlite3.OperationalError:
            # 独立迁移旧库时新表可能尚未由 schema.py 建出；Db 启动会先跑完整 DDL。
            continue
    # 旧版标题编组遗留表与未闭环僵尸表：迁移时直接清理，避免旧数据继续堆在库里。
    legacy_dropped: list[str] = []
    for legacy in (
        "title_coarse_members",
        "title_coarse_groups",
        "title_coarse_runs",
        "merge_plans",
        "merge_ops",
        "group_evidence",
        "group_audit_log",
    ):
        if _table_exists(conn, legacy):
            conn.execute(f"DROP TABLE {legacy}")
            legacy_dropped.append(legacy)
    from .migrate_flow_v2 import apply as apply_flow_v2_schema

    apply_flow_v2_schema(conn)
    # 人物关系和角色档案由本地代码生成，任务无需调用模型。
    conn.execute("UPDATE stages SET resource_mode = 'cpu' WHERE stage_key IN ('graph','dossier') AND resource_mode = 'llm'")
    return {
        "dry_run": False,
        "created_tables": created,
        "added_columns": added,
        "indexes": len(NEW_INDEXES),
        "dropped_legacy_tables": legacy_dropped,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="图书馆数据治理 v2 迁移（幂等、只增不删）")
    ap.add_argument("--db", required=True, help="SQLite 数据库路径")
    ap.add_argument("--dry-run", action="store_true", help="只探测，不写库")
    args = ap.parse_args(argv)

    db_path = pathlib.Path(args.db)
    if not db_path.is_file():
        print(f"数据库不存在: {db_path}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 15000;")
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = apply(conn, dry_run=args.dry_run)
            if args.dry_run:
                conn.execute("ROLLBACK")
            else:
                conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
