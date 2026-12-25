"""书名台账登记：轻量解析书名特征并写入 title_registry（旧版 title_registry 粗聚类模块已删除）."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..storage.db import utc_now_iso

SITE_PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*\.[a-z]{2,6}\s*[@＠_\-—]\s*", re.IGNORECASE)
DOMAIN_RE = re.compile(r"(?:https?://\S+)|(?:www\.[a-z0-9.-]+)|(?:m\.[a-z0-9.-]+)", re.IGNORECASE)
DECOR_RE = re.compile(r"[★☆✦✧※●◆◇■□▲△▼▽·•・]+")
BRACKET_NOISE_RE = re.compile(
    r"【[^】]*】|\[[^\]]*\]"
    r"|[（(](?:精校|全本|完结|无删减|未删减|足本|典藏|校注|试读|节选|抢先|正版|珍藏|全集|著|作者|txt|TXT|\d+|上卷|中卷|下卷)[^)）]*[)）]"
)
EDGE_PUNCT = " \t_-—:：·《》〈〉[]【】()（）\"'“”‘’,，.。!！?"
HINT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("fanwork", r"同人|IF线|if线|平行线|联动|跨界|综漫|重生同人|反穿|二创"),
    ("rewrite", r"加料|加肉|魔改|改写|扩写|重写|无刀版|圆满结局|加强版|加长版"),
    ("reskin", r"换皮|现代改编|赛博"),
    ("prequel", r"前传|前篇|序篇"),
    ("extra", r"番外|外传|后记|短篇集|合集"),
    ("spinoff", r"支线|手札|视角篇"),
    ("sequel", r"第[二三四五六七八九十百零2-9]+[部卷季篇]|续作|续集|终章|大结局"),
    ("version", r"未删减|无删减|删减|精校|全本|完本|完结|已完结|连载中|校对|修订|典藏|足本|完整版"),
)
VOLUME_RE = re.compile(r"第([一二三四五六七八九十百零两2-9]+)[部卷季篇章]")
RANGE_TAIL_RE = re.compile(r"[(（\[]?\s*\d{1,5}\s*[-~－—–至]\s*\d{1,5}\s*[)）\]]?\s*$")
AUTHOR_TAIL_RE = re.compile(r"\s*(?:作者|著者|著)\s*[:：]\s*.*$")
STEM_STRIP_KEYS = {"version", "sequel", "prequel", "extra", "spinoff"}
STEM_NOISE_RE = re.compile(
    r"(?:"
    + "|".join(f"(?:{p})" for key, p in HINT_PATTERNS if key in STEM_STRIP_KEYS)
    + r"|第[二三四五六七八九十百零两2-9]+[部卷季篇章]"
    + r"|[:：\-—·_ ]*(?:上|中|下)?(?:卷|册|篇)$"
    + r")",
    re.IGNORECASE,
)
CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_to_int(s: str) -> int:
    if s.isdigit():
        return int(s)
    if s in CN_NUM:
        return CN_NUM[s]
    if "十" in s:
        head, _, tail = s.partition("十")
        tens = CN_NUM.get(head, 1) if head else 1
        ones = CN_NUM.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return 0


def normalize_author(author: str) -> str:
    a = (author or "").strip()
    a = re.sub(r"^(?:作者|著)\s*[:：]\s*", "", a)
    a = re.sub(r"[·•・.\s_\-—]+", "", a)
    return a.lower()


def clean_title(raw: str) -> str:
    t = (raw or "").strip()
    t = re.sub(r"\.(?:txt|epub|mobi|azw3)$", "", t, flags=re.IGNORECASE)
    for _ in range(3):
        stripped = SITE_PREFIX_RE.sub("", t).strip()
        if stripped == t:
            break
        t = stripped
    t = DOMAIN_RE.sub(" ", t)
    t = DECOR_RE.sub("", t)
    m = re.search(r"《([^》]{1,60})》", t)
    if m:
        t = m.group(1)
    else:
        t = BRACKET_NOISE_RE.sub(" ", t)
    t = re.sub(r"\s{2,}", " ", t)
    t = AUTHOR_TAIL_RE.sub("", t)
    t = re.sub("|".join(p for key, p in HINT_PATTERNS if key == "version"), " ", t, flags=re.IGNORECASE)
    t = RANGE_TAIL_RE.sub("", t)
    return t.strip(EDGE_PUNCT)


def extract_hints(title_norm: str, raw: str = "") -> list[str]:
    probe = f"{title_norm} {raw}"
    return [key for key, pat in HINT_PATTERNS if re.search(pat, probe, re.IGNORECASE)]


def extract_volume(title_norm: str) -> int:
    m = VOLUME_RE.search(title_norm)
    return _cn_to_int(m.group(1)) if m else 0


def build_stem(title_norm: str) -> str:
    s = RANGE_TAIL_RE.sub("", title_norm)
    s = VOLUME_RE.sub(" ", s)
    s = STEM_NOISE_RE.sub(" ", s)
    s = re.sub(r"[\s:：\-—·_！!？?，,、；;]+", "", s)
    return s.strip(EDGE_PUNCT)


def stable_title_id(raw_title: str, author: str = "") -> str:
    key = f"{(raw_title or '').strip()}\x00{normalize_author(author)}"
    return "ttl_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


@dataclass
class TitleFeatures:
    title_id: str
    title_raw: str
    title_norm: str
    title_stem: str
    title_hints: list[str] = field(default_factory=list)
    author_norm: str = ""


def parse_title(raw_title: str, author: str = "") -> TitleFeatures:
    norm = clean_title(raw_title) or (raw_title or "").strip()
    return TitleFeatures(
        title_id=stable_title_id(raw_title, author),
        title_raw=(raw_title or "").strip(),
        title_norm=norm,
        title_stem=build_stem(norm),
        title_hints=extract_hints(norm, raw_title),
        author_norm=normalize_author(author),
    )


def upsert_title_row_from_conn(
    conn: Any,
    title: str,
    author: str = "",
    work_id: str | None = None,
    edition_id: str | None = None,
    source: str = "intake",
) -> str:
    title_s = str(title or "").strip()
    if not title_s:
        return ""
    f = parse_title(title_s, str(author or ""))
    now = utc_now_iso()
    conn.execute(
        """INSERT OR REPLACE INTO title_registry
           (title_id, edition_id, work_id, title_raw, title_norm, title_stem, title_hints_json, author_norm, source, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            f.title_id,
            edition_id,
            work_id,
            f.title_raw,
            f.title_norm,
            f.title_stem,
            json.dumps(f.title_hints, ensure_ascii=False),
            f.author_norm,
            source,
            now,
        ),
    )
    if work_id:
        conn.execute(
            "UPDATE works SET title_norm = ?, title_hints_json = ? WHERE work_id = ?",
            (f.title_norm, json.dumps(f.title_hints, ensure_ascii=False), work_id),
        )
    return f.title_id
