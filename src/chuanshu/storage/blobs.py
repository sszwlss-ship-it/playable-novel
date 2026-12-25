"""01_数据底座.md §二.1 & §四.8 内容寻址大对象仓（blobs/ab/cd/<sha256>.<ext>）与孤儿清理."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import pathlib
from typing import Any

from ..ids import sha256_bytes
from .db import Db, utc_now_iso


class BlobStore:
    def __init__(self, db: Db, data_dir: pathlib.Path | str) -> None:
        self.db = db
        self.data_dir = pathlib.Path(data_dir)
        self.blobs_root = self.data_dir / "blobs"
        self.blobs_root.mkdir(parents=True, exist_ok=True)

    def put_bytes(
        self,
        raw: bytes | str,
        media_type: str = "text/plain",
        ext: str = "txt",
        meta: dict[str, Any] | None = None,
    ) -> str:
        """按字节 SHA256 写入物理文件（先落盘再入库），天然去重幂等."""
        data = raw.encode("utf-8") if isinstance(raw, str) else raw
        clean_ext = ext.lstrip(".").lower() or "bin"
        digest = sha256_bytes(data)
        rel_path = f"blobs/{digest[:2]}/{digest[2:4]}/{digest}.{clean_ext}"
        abs_path = self.data_dir / rel_path
        if not abs_path.exists():
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = abs_path.with_suffix(f".{clean_ext}.tmp")
            tmp_path.write_bytes(data)
            tmp_path.replace(abs_path)

        with self.db.write() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO blobs
                   (sha256, media_type, ext, byte_size, rel_path, meta_json, ref_count, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 1, ?)""",
                (
                    digest,
                    media_type,
                    clean_ext,
                    len(data),
                    rel_path,
                    json.dumps(meta or {}, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )
        return digest

    def put_file(self, src_path: pathlib.Path | str, media_type: str, ext: str | None = None) -> str:
        p = pathlib.Path(src_path)
        inferred_ext = ext or p.suffix.lstrip(".") or "bin"
        return self.put_bytes(p.read_bytes(), media_type=media_type, ext=inferred_ext)

    def get_path(self, sha256_hex: str) -> tuple[pathlib.Path, str, str] | None:
        if not sha256_hex:
            return None
        row = self.db.read_conn().execute(
            "SELECT rel_path, media_type, ext FROM blobs WHERE sha256 = ?",
            (sha256_hex,),
        ).fetchone()
        if not row:
            return None
        full = self.data_dir / row["rel_path"]
        if not full.exists():
            return None
        return full, row["media_type"], row["ext"]

    def read_bytes(self, sha256_hex: str) -> bytes | None:
        info = self.get_path(sha256_hex)
        if not info:
            return None
        return info[0].read_bytes()

    def read_text(self, sha256_hex: str) -> str:
        raw = self.read_bytes(sha256_hex)
        return raw.decode("utf-8", errors="replace") if raw is not None else ""

    def read_text_window(
        self,
        sha256_hex: str,
        *,
        head_bytes: int = 5400,
        mid_bytes: int = 3600,
    ) -> str:
        """流式偏移截取小说开篇与中段文本窗口（单本仅读 ~9KB，避免把千万字长篇整本读入内存）."""
        info = self.get_path(sha256_hex)
        if not info:
            return ""
        fp = info[0]
        try:
            fsize = os.path.getsize(fp)
            if fsize <= 0:
                return ""
            if fsize <= head_bytes + mid_bytes + 512:
                return fp.read_bytes().decode("utf-8", errors="ignore")
            parts: list[str] = []
            with fp.open("rb") as fh:
                if head_bytes > 0:
                    # 适度跳过极短下载站文件头，读取开篇核心设定区
                    head_raw = fh.read(head_bytes)
                    parts.append(head_raw.decode("utf-8", errors="ignore"))
                if mid_bytes > 0:
                    # 取全书 35% 处（避开末尾完本感言/新书广告，捕获中期核心剧情）
                    mid_offset = max(head_bytes, int(fsize * 0.35))
                    fh.seek(mid_offset)
                    mid_raw = fh.read(mid_bytes)
                    # 丢弃首尾可能被截断的半个 UTF-8 多字节字符
                    mid_txt = mid_raw.decode("utf-8", errors="ignore")
                    if len(mid_txt) > 4:
                        parts.append(mid_txt[1:-1])
            return "\n---\n".join(p for p in parts if p)
        except OSError:
            return ""

    def gc_orphan_blobs(self, min_age_seconds: int = 3600) -> int:
        """01 §四.8：用 4 条 NOT EXISTS 反查满 1 小时的无引用孤儿 blob 并清理."""
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=min_age_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        query = """
            SELECT sha256, rel_path FROM blobs
            WHERE created_at < ?
              AND NOT EXISTS (SELECT 1 FROM editions WHERE raw_sha256 = blobs.sha256 OR clean_sha256 = blobs.sha256)
              AND NOT EXISTS (SELECT 1 FROM works WHERE cover_sha = blobs.sha256)
              AND NOT EXISTS (SELECT 1 FROM entities WHERE primary_image_sha = blobs.sha256)
              AND NOT EXISTS (SELECT 1 FROM extension_values WHERE blob_sha256 = blobs.sha256)
        """
        orphans = self.db.read_conn().execute(query, (cutoff,)).fetchall()
        if not orphans:
            return 0
        removed = 0
        with self.db.write() as conn:
            for r in orphans:
                conn.execute("DELETE FROM blobs WHERE sha256 = ?", (r["sha256"],))
                fp = self.data_dir / r["rel_path"]
                if fp.exists():
                    try:
                        fp.unlink()
                    except OSError:
                        pass
                removed += 1
        return removed
