"""持久增量归并底座：raw_files 原始文件账本 + 书名主干 + 4 路 LSH 采样桶 + 跨天召回.

规则：
- 每个进来的 .txt/.md 先算 sha256 查 raw_files，已存在直接幂等跳过；
- 新文件提取清洗后的书名主干 title_stem 与正文采样特征（32 位 MinHash 分 4 带 → 4 个桶 ID）；
- 用 title_stem 与 4 个桶同时在 work_groups 检索：既召回已正常上架的老书组，也召回挂单等底本的残卷组。
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
import unicodedata
from typing import Any

from ..storage.db import utc_now_iso
from ..text.book_filename import is_year_like_filename, parse_raw_filename_meta

BUCKET_BANDS = 4
HASHES_PER_BAND = 8
TOTAL_HASHES = BUCKET_BANDS * HASHES_PER_BAND
SHINGLE_SIZE = 5
SAMPLE_WINDOWS = (0.0, 0.33, 0.66, 0.9)
SAMPLE_CHARS = 6000

_EXTRA_SUFFIX_RE = re.compile(r"(?:[\s_\-—·]*(?:番外(?:篇)?|后记|特典|IF线|外传|续集|前传)(?:[\s_\-—·]*\d+)?)$", re.IGNORECASE)
_VOLUME_RE = re.compile(r"[（(]?\s*(?:第\s*[零〇一二两三四五六七八九十百千万0-9]+\s*卷|卷\s*[零〇一二两三四五六七八九十百千万0-9]+)\s*[）)]?")


_PART_SUFFIX_RE = re.compile(
    r"(?:(?:第\s*([一二三四五六七八九十]|[1-9]\d?)\s*部)|([ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ])|(?<=[\u4e00-\u9fff])([1-9]))$"
)
_PART_NUMBERS = {
    **dict(zip("一二三四五六七八九十", range(1, 11))),
    **dict(zip("ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ", range(1, 11))),
}


def sequel_marker(filename: str) -> str:
    title = parse_raw_filename_meta(filename)["display_title"]
    match = _PART_SUFFIX_RE.search(title)
    if match:
        number = next(part for part in match.groups() if part is not None)
        return str(_PART_NUMBERS.get(number, number))
    return "sequel" if title.endswith(("续集", "续作", "后传")) else ""


def clean_title_stem(filename: str) -> str:
    """从原始文件名提取清洗后的书名主干（去站点前缀/序号/作者/水印/卷次/版本词/章节范围/番外尾缀/全半角标点）."""
    meta = parse_raw_filename_meta(filename)
    if not meta["raw_stem"]:
        return ""
    title = unicodedata.normalize("NFKC", meta["display_title"])
    title = title.replace("_", " ").strip()
    title = _VOLUME_RE.sub("", title)
    title = _EXTRA_SUFFIX_RE.sub("", title)
    title = "".join(char for char in title if char.isalnum())
    return title.casefold()


def _normalize_body(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text).casefold()


def _sample_shingles(text: str) -> list[str]:
    body = _normalize_body(text)
    if not body:
        return []
    if len(body) <= SAMPLE_CHARS * 2:
        segments = [body]
    else:
        segments = []
        for frac in SAMPLE_WINDOWS:
            start = min(len(body) - 1, int(len(body) * frac))
            seg = body[start : start + SAMPLE_CHARS]
            if seg and seg not in segments:
                segments.append(seg)
    shingles: set[str] = set()
    for seg in segments:
        for i in range(0, max(0, len(seg) - SHINGLE_SIZE + 1), 3):
            shingles.add(seg[i : i + SHINGLE_SIZE])
    return sorted(shingles)


def _minhash_values(shingles: list[str]) -> list[int]:
    mins = [1 << 63] * TOTAL_HASHES
    for sh in shingles:
        sb = sh.encode("utf-8")
        for seed in range(TOTAL_HASHES):
            digest = hashlib.blake2b(sb, digest_size=8, key=str(seed).encode("ascii")).digest()
            val = int.from_bytes(digest, "big")
            if val < mins[seed]:
                mins[seed] = val
    return mins


def compute_sample_buckets(text: str) -> list[str]:
    """计算正文采样特征的 4 个 LSH 桶 ID（32 位 MinHash 分 4 带，每带 8 位）."""
    shingles = _sample_shingles(text)
    if not shingles:
        return ["b_0_0000000000000000"] * BUCKET_BANDS
    mins = _minhash_values(shingles)
    buckets: list[str] = []
    for band in range(BUCKET_BANDS):
        chunk = mins[band * HASHES_PER_BAND : (band + 1) * HASHES_PER_BAND]
        digest = hashlib.sha1(json.dumps(chunk).encode("ascii")).hexdigest()[:16]
        buckets.append(f"b_{band}_{digest}")
    return buckets


def dv_distance(a: str, b: str, max_dist: int = 1) -> bool:
    """对短书名主干做一次编辑距离近似判断，容忍 1 字差异（如缺/多一字）."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > max_dist:
        return False
    if max_dist == 0:
        return False
    if len(a) == len(b):
        diff = sum(1 for x, y in zip(a, b) if x != y)
        return diff <= max_dist
    short, long = (a, b) if len(a) < len(b) else (b, a)
    i = j = edits = 0
    while i < len(short) and j < len(long):
        if short[i] == long[j]:
            i += 1
            j += 1
            continue
        edits += 1
        if edits > max_dist:
            return False
        j += 1
    return True


def bucket_overlap(a: list[str], b: list[str]) -> int:
    return len(set(a) & set(b))


def normalize_buckets(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value or "[]")
        except ValueError:
            value = []
    if not isinstance(value, list):
        return []
    return [str(x) for x in value if str(x).strip()]


def get_raw_file(conn: Any, sha256: str) -> Any:
    return conn.execute("SELECT * FROM raw_files WHERE sha256 = ?", (sha256,)).fetchone()


def register_raw_file(
    conn: Any,
    *,
    sha256: str,
    filename: str,
    title_stem: str,
    buckets: list[str],
    byte_size: int = 0,
    char_count: int = 0,
    group_id: str = "",
    role: str = "",
    status: str = "indexed",
) -> dict[str, Any]:
    """登记原始文件账本；已存在则原样返回（幂等）."""
    now = utc_now_iso()
    conn.execute(
        """INSERT OR IGNORE INTO raw_files
           (sha256, filename, title_stem, sample_buckets_json, byte_size, char_count, group_id, role, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            sha256,
            filename,
            title_stem,
            json.dumps(buckets, ensure_ascii=False),
            int(byte_size),
            int(char_count),
            group_id,
            role,
            status,
            now,
            now,
        ),
    )
    return dict(conn.execute("SELECT * FROM raw_files WHERE sha256 = ?", (sha256,)).fetchone())


def update_raw_file(conn: Any, sha256: str, **fields: Any) -> None:
    allowed = {"group_id", "role", "status", "title_stem", "sample_buckets_json"}
    sets: list[str] = []
    args: list[Any] = []
    for k, v in fields.items():
        if k not in allowed:
            continue
        if k == "sample_buckets_json" and isinstance(v, list):
            v = json.dumps(v, ensure_ascii=False)
        sets.append(f"{k} = ?")
        args.append(v)
    if not sets:
        return
    sets.append("updated_at = ?")
    args.append(utc_now_iso())
    args.append(sha256)
    conn.execute(f"UPDATE raw_files SET {', '.join(sets)} WHERE sha256 = ?", args)


def _group_stem_hint(conn: Any, group: Any) -> str:
    stem = str(group["title_stem"] or "").strip()
    if stem:
        return stem
    names = [str(r["source_name"] or "") for r in conn.execute(
        "SELECT source_name FROM work_group_files WHERE group_id = ? ORDER BY merged DESC, file_id ASC LIMIT 4",
        (group["group_id"],),
    ).fetchall()]
    for name in names:
        s = clean_title_stem(name)
        if s:
            return s
    return clean_title_stem(str(group["name"] or ""))


def find_matching_groups(
    conn: Any,
    title_stem: str,
    buckets: list[str],
    *,
    exclude_group_ids: set[str] | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """同时检索已上架老书组与 waiting_base 残卷组；书名主干命中或 >=2 个 LSH 桶重叠才算命中."""
    stem = str(title_stem or "").strip()
    bucket_set = set(normalize_buckets(buckets))
    if not stem and not bucket_set:
        return []
    candidates = []
    params: list[Any] = []
    if stem:
        candidates.append(
            """SELECT group_id FROM work_groups WHERE title_stem IS NULL OR title_stem = '' OR title_stem != trim(title_stem)
               UNION
               SELECT group_id FROM work_groups WHERE length(title_stem) BETWEEN ? AND ?
                 AND (abs(length(title_stem) - ?) <= 1 OR instr(title_stem, ?) OR instr(?, title_stem))"""
        )
        params.extend([max(1, len(stem) - 4), len(stem) + 4, len(stem), stem, stem])
    if bucket_set:
        candidates.append(
            """SELECT group_id FROM work_group_buckets WHERE bucket_id IN (SELECT value FROM json_each(?))
               GROUP BY group_id HAVING COUNT(*) >= 2"""
        )
        params.append(json.dumps(sorted(bucket_set)))
    candidate_sql = " UNION ".join(candidates)
    rows = conn.execute(
        f"""WITH candidates AS ({candidate_sql})
            SELECT g.* FROM candidates JOIN work_groups g USING (group_id)
            WHERE g.status != 'rejected'""",
        params,
    ).fetchall()
    scored: list[dict[str, Any]] = []
    excluded = exclude_group_ids or set()
    for row in rows:
        gid = str(row["group_id"] or "")
        if not gid or gid in excluded:
            continue
        gstem = _group_stem_hint(conn, row)
        gbuckets = normalize_buckets(row["sample_buckets_json"])
        overlap = bucket_overlap(list(bucket_set), gbuckets)
        stem_hit = False
        score = 0
        if stem and gstem:
            if stem == gstem:
                stem_hit = True
                score += 12
            elif len(stem) >= 2 and len(gstem) >= 2 and (stem in gstem or gstem in stem) and abs(len(stem) - len(gstem)) <= 4:
                stem_hit = True
                score += 8
            elif min(len(stem), len(gstem)) >= 4 and dv_distance(stem, gstem, 1):
                stem_hit = True
                score += 6
        min_overlap = 2 if str(row["group_kind"] or "shelved") == "waiting_base" else 3
        if overlap >= min_overlap:
            score += overlap * 3
        if not stem_hit and overlap < min_overlap:
            continue
        if str(row["group_kind"] or "shelved") == "shelved":
            score += 2
        if str(row["canonical_work_id"] or ""):
            score += 1
        scored.append(
            {
                "group_id": gid,
                "name": str(row["name"] or ""),
                "status": str(row["status"] or ""),
                "group_kind": str(row["group_kind"] or "shelved"),
                "title_stem": gstem,
                "buckets": gbuckets,
                "canonical_work_id": str(row["canonical_work_id"] or ""),
                "series_id": str(row["series_id"] or ""),
                "stem_hit": stem_hit,
                "bucket_overlap": overlap,
                "score": score,
            }
        )
    scored.sort(key=lambda x: (-int(x["score"]), 0 if x["group_kind"] == "shelved" else 1, x["group_id"]))
    return scored[:limit]


def should_be_waiting_base(
    filename: str,
    coverage: dict[str, Any],
    *,
    group_has_base: bool = False,
) -> bool:
    """缺第 1 章且库里没有底本才记 waiting_base；先过滤 2020-2025 这类四位年份文件名误判."""
    if is_year_like_filename(filename):
        return False
    if group_has_base:
        return False
    if coverage.get("has_chapter_one"):
        return False
    return bool(coverage.get("missing_front") or (coverage.get("first_chapter_no") and int(coverage.get("first_chapter_no") or 0) > 1))
