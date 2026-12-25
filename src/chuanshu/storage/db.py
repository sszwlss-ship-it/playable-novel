"""01_数据底座.md §三 & §六 多读单写连接池、启动崩溃自愈、WAL 检查点与在线热备份引擎."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import pathlib
import sqlite3
import threading
from typing import Any, Iterator

from .. import SCHEMA_VERSION
from .schema import DDL_SCRIPT, seed_builtin_metadata


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SchemaTooNewError(RuntimeError):
    """数据库 schema_version 高于当前程序支持版本."""


class Db:
    """SQLite 多读单写底座（AC-12, AC-14, AC-27）.

    - 读线程：每线程独立 `PRAGMA query_only = ON` 连接，弱引用登记并支持并发安全读取。
    - 写入口：全进程唯一 `threading.RLock()` + `BEGIN IMMEDIATE` + 周期性 WAL PASSIVE 检查点。
    - 热备份：统一经 `sqlite3.Connection.backup()` 输出合并 WAL 后的完整单文件。
    """

    def __init__(self, db_path: pathlib.Path | str) -> None:
        self.db_path = pathlib.Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._conn_list_lock = threading.Lock()
        self._local = threading.local()
        self._read_conns: list[sqlite3.Connection] = []
        self._tx_counter = 0
        self._closed = False
        self._write_conn = self._open_raw_conn(readonly=False)
        self._init_and_migrate()

    def _open_raw_conn(self, readonly: bool) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -65536;")
        if readonly:
            conn.execute("PRAGMA query_only = ON;")
        else:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA wal_autocheckpoint = 1000;")
        return conn

    def _init_and_migrate(self) -> None:
        with self._write_lock:
            self._write_conn.executescript(DDL_SCRIPT)
            row = self._write_conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
            cur_ver = int(row["v"]) if row and row["v"] is not None else 0
            if cur_ver > SCHEMA_VERSION:
                raise SchemaTooNewError(
                    f"SCHEMA_TOO_NEW: 数据库版本 {cur_ver} 高于当前程序版本 {SCHEMA_VERSION}，请升级程序"
                )
            self._write_conn.execute("BEGIN IMMEDIATE")
            try:
                proposal_cols = {r[1] for r in self._write_conn.execute("PRAGMA table_info(change_proposals)").fetchall()}
                if "items_json" not in proposal_cols:
                    self._write_conn.execute("ALTER TABLE change_proposals ADD COLUMN items_json TEXT NOT NULL DEFAULT '[]'")
                if cur_ver == 0:
                    self._write_conn.execute(
                        "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                        (SCHEMA_VERSION, utc_now_iso()),
                    )
                seed_builtin_metadata(self._write_conn)
                # 启动即幂等补齐图书馆 v2 表/列/索引（只增不删），保证标题初编组、证据卡、书简介等真实流程可用。
                from ..migration.migrate_library_v2 import apply as apply_library_v2
                apply_library_v2(self._write_conn)
                self._ensure_work_group_bucket_index(self._write_conn)
                self._recover_orphan_running_states(self._write_conn)
                self._heal_series_main_work_pointers(self._write_conn)
                self._write_conn.execute("COMMIT")
            except Exception:
                if self._write_conn.in_transaction:
                    self._write_conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _ensure_work_group_bucket_index(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_work_groups_stem_length ON work_groups(length(title_stem))")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_edition_state ON chunks(edition_id, recap_state)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_work_state ON tasks(work_id, state)")
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'work_group_buckets' AND type = 'table'"
        ).fetchone()
        if exists:
            return
        conn.execute(
            """CREATE TABLE work_group_buckets (
                   bucket_id TEXT NOT NULL,
                   group_id TEXT NOT NULL REFERENCES work_groups(group_id) ON DELETE CASCADE,
                   PRIMARY KEY (bucket_id, group_id)
               )"""
        )
        conn.execute("CREATE INDEX idx_work_group_buckets_group ON work_group_buckets(group_id)")
        bucket_values = """json_each(CASE WHEN json_valid({column}) THEN
                            CASE WHEN json_type({column}) = 'array' THEN {column} ELSE '[]' END
                            ELSE '[]' END)"""
        new_values = bucket_values.format(column="NEW.sample_buckets_json")
        insert_sql = f"""INSERT OR IGNORE INTO work_group_buckets(bucket_id, group_id)
                         SELECT value, NEW.group_id FROM {new_values}
                         WHERE type = 'text' AND trim(value) != '';"""
        conn.execute(
            f"""CREATE TRIGGER work_group_buckets_insert AFTER INSERT ON work_groups BEGIN
                  {insert_sql}
                END"""
        )
        conn.execute(
            f"""CREATE TRIGGER work_group_buckets_update AFTER UPDATE OF sample_buckets_json ON work_groups BEGIN
                  DELETE FROM work_group_buckets WHERE group_id = OLD.group_id;
                  {insert_sql}
                END"""
        )
        saved_values = bucket_values.format(column="g.sample_buckets_json")
        conn.execute(
            f"""INSERT OR IGNORE INTO work_group_buckets(bucket_id, group_id)
                SELECT b.value, g.group_id FROM work_groups g, {saved_values} b
                WHERE b.type = 'text' AND trim(b.value) != ''"""
        )

    @staticmethod
    def _recover_orphan_running_states(conn: sqlite3.Connection) -> None:
        """AC-14：程序启动时将上次异常退出遗留的 running 状态降级为 queued / pending."""
        conn.execute(
            """UPDATE tasks
               SET state = 'queued',
                   progress_note = '上次中断后自动恢复排队'
               WHERE state = 'running'"""
        )
        conn.execute(
            """UPDATE chunks
               SET recap_state = CASE WHEN recap_char_count >= 130 THEN 'draft_ready' ELSE 'pending' END
               WHERE recap_state = 'running'"""
        )
        conn.execute(
            "UPDATE effects SET state = 'pending' WHERE state = 'running'"
        )

    @staticmethod
    def _heal_series_main_work_pointers(conn: sqlite3.Connection) -> None:
        """修复缺失或已经失效的书系主本。"""
        broken = conn.execute(
            """SELECT s.series_id FROM series s
               LEFT JOIN works w ON w.work_id = s.main_work_id AND w.series_id = s.series_id
                                 AND w.deleted_at IS NULL AND w.is_hidden = 0
               WHERE w.work_id IS NULL"""
        ).fetchall()
        for row in broken:
            series_id = row["series_id"]
            candidate = conn.execute(
                """SELECT work_id FROM works
                   WHERE series_id = ? AND deleted_at IS NULL AND is_hidden = 0
                   ORDER BY (CASE WHEN continuity_lane = 'canonical' THEN 0 ELSE 1 END) ASC,
                            (CASE WHEN work_kind = 'main' THEN 0 ELSE 1 END) ASC,
                            created_at ASC
                   LIMIT 1""",
                (series_id,),
            ).fetchone()
            conn.execute(
                "UPDATE series SET main_work_id = ? WHERE series_id = ?",
                (candidate["work_id"] if candidate else None, series_id),
            )

    def recover_orphan_running_now(self) -> None:
        """供单元测试与运行时手动调用的崩溃状态恢复."""
        with self.write() as conn:
            self._recover_orphan_running_states(conn)
            self._heal_series_main_work_pointers(conn)

    def quick_integrity_check(self) -> tuple[bool, str]:
        row = self.read_conn().execute("PRAGMA quick_check(1);").fetchone()
        msg = str(row[0]) if row else "unknown"
        return msg.lower() == "ok", msg

    def read_conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.ProgrammingError:
                conn = None
        conn = self._open_raw_conn(readonly=True)
        self._local.conn = conn
        with self._conn_list_lock:
            # 防止短生命周期 HTTP 线程无限累积已死连接句柄
            if len(self._read_conns) > 128:
                stale = self._read_conns[:48]
                self._read_conns = self._read_conns[48:]
                for sc in stale:
                    if sc is not conn:
                        try:
                            sc.close()
                        except Exception:
                            pass
            self._read_conns.append(conn)
        return conn

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            in_tx = self._write_conn.in_transaction
            if not in_tx:
                self._write_conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._write_conn
                if not in_tx:
                    self._write_conn.execute("COMMIT")
                    self._tx_counter += 1
                    if self._tx_counter % 80 == 0:
                        try:
                            self._write_conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
                        except Exception:
                            pass
            except Exception:
                if not in_tx and self._write_conn.in_transaction:
                    self._write_conn.execute("ROLLBACK")
                raise

    def enqueue_effect(self, conn: sqlite3.Connection, kind: str, dedup_key: str, payload: dict[str, Any]) -> None:
        """01 §六：事务内只往 effects 记账（同 kind+dedup_key 原地合并），提交后才执行."""
        from ..ids import new_id

        now = utc_now_iso()
        p_json = json.dumps(payload, ensure_ascii=False)
        existing = conn.execute(
            "SELECT effect_id FROM effects WHERE kind = ? AND dedup_key = ? AND state IN ('pending','running')",
            (kind, dedup_key),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE effects SET payload_json = ?, updated_at = ? WHERE effect_id = ?",
                (p_json, now, existing["effect_id"]),
            )
        else:
            conn.execute(
                """INSERT INTO effects(effect_id, kind, dedup_key, payload_json, state, due_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)""",
                (new_id("eff"), kind, dedup_key, p_json, now, now, now),
            )

    def backup_to(self, dst_path: pathlib.Path | str) -> dict[str, Any]:
        """01 §3.1 & AC-27：使用 SQLite Connection.backup() 生成合并 WAL 后的单文件副本."""
        dst = pathlib.Path(dst_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        src_conn = self._open_raw_conn(readonly=True)
        try:
            dst_conn = sqlite3.connect(str(dst))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        ts = utc_now_iso()
        with self.write() as wconn:
            wconn.execute(
                "INSERT OR REPLACE INTO settings(key, value_json, updated_at) VALUES ('last_backup_at', ?, ?)",
                (json.dumps(ts), ts),
            )
        return {"path": str(dst), "bytes": dst.stat().st_size, "created_at": ts}

    def get_settings_dict(self) -> dict[str, Any]:
        rows = self.read_conn().execute("SELECT key, value_json FROM settings").fetchall()
        out: dict[str, Any] = {}
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value_json"])
            except Exception:
                out[r["key"]] = r["value_json"]
        if out.get("reader_line_width") == "standard":
            out["reader_line_width"] = 72
        if "target_chunk_chars" not in out and "chunk_target_chars" in out:
            out["target_chunk_chars"] = out["chunk_target_chars"]
        return out

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        if "reader_line_width" in patch and patch["reader_line_width"] == "standard":
            patch = {**patch, "reader_line_width": 72}
        if "target_chunk_chars" in patch and "chunk_target_chars" not in patch:
            patch = {**patch, "chunk_target_chars": patch["target_chunk_chars"]}
        with self.write() as conn:
            for k, v in patch.items():
                conn.execute(
                    "INSERT OR REPLACE INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                    (k, json.dumps(v, ensure_ascii=False), now),
                )
        return self.get_settings_dict()

    def close(self) -> None:
        self._closed = True
        with self._conn_list_lock:
            conns = list(self._read_conns)
            self._read_conns.clear()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        with self._write_lock:
            try:
                self._write_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except Exception:
                pass
            try:
                self._write_conn.close()
            except Exception:
                pass
