"""共享的书稿文件名解析。展示书名保留分册号和题材标点。"""

from __future__ import annotations

import pathlib
import re
from typing import Any

def is_year_like_token(value: Any) -> bool:
    """2020-2025 这类四位年份数字只是文件名/标题里的年份，不是章节号."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return False
    return 1900 <= n <= 2099


def is_year_like_filename(source_name: str) -> bool:
    stem = pathlib.Path(str(source_name or "")).stem
    stem = re.split(r"\s*(?:作者|Author)\s*[:：]", stem, maxsplit=1, flags=re.IGNORECASE)[0]
    ranges = re.findall(r"(?<!\d)(\d{1,5})\s*[-~—至]\s*(\d{1,5})(?!\d)", stem)
    if any(not (is_year_like_token(a) and is_year_like_token(b)) for a, b in ranges):
        return False
    tokens = re.findall(r"(?<!\d)(\d{4})(?!\d)", stem)
    return bool(tokens) and all(is_year_like_token(t) for t in tokens) and not re.search(r"(?:第|章|回|节)\s*\d", stem)


_VERSION_WORDS = re.compile(
    r"(?:精校无删减|精校版|校对版|未删减版|未删减|加料版|加料|完整版|全本|完结版|完本|连载版|修订版|修改版|最新版|典藏版|校对|精校|TXT|txt)+$"
)
_SITE_WATERMARK_TAIL_RE = re.compile(r"\s*(?:『灵珑』|【(?:精校|完结|全本|灵珑)[^】]{0,10}】)\s*$")
_COPY_INDEX_TAIL_RE = re.compile(r"\s*[（(]\s*(\d{1,2})\s*[）)]\s*$")
_LEADING_BRACKET_TAG_RE = re.compile(r"^\s*[\[【（(]((?:附带番外|含番外|精校|完结|全本))[\]】）)]\s*")
_AUTHOR_TAIL_RE = re.compile(
    r"(?:\s+|(?<=[！!？?）)》]))作者\s*[:：]\s*([^\s（）()\[\]【】『』]{1,24}?)(?:\s*(\d{1,5}\s*[-~—－至]\s*\d{1,5}))?\s*$"
)
_COMPLETION_TAIL_RE = re.compile(
    r"(?:\s*[-—]\s*完结|\s*[（(]\s*(?:完结|完本|全本)\s*[）)]|\s+(?:完结|完本|全本)|(?:完本|全本|完结版|精校版|校对版|未删减版|加料版|修改版))\s*$"
)
_COMPLEX_RANGE_TAIL_RE = re.compile(
    r"(?:"
    r"\s*[（(]\s*\d{1,5}\s*[-~—－至]\s*\d{1,5}\s*(?:章|节|回|完|完结)?\s*[）)]"
    r"|(?:txt)?\s*至第?[零〇一二两三四五六七八九十百千万0-9]+卷\s*\d+\s*章?"
    r"|\s*1\s*[-~—－至]\s*(?:完结|最新卷\d+章?|[^0-9\s]{1,10}卷\d+章?)"
    r"|\s*[-~—－]\s*\d{1,4}卷\d{1,5}章?"
    r"|\s*\d{1,5}\s*[-~—－至]\s*\d{1,5}\s*(?:章|节|回|完|完结)?"
    r")\s*$",
    re.IGNORECASE,
)
_BARE_CHAP_TAIL_RE = re.compile(r"(?:(?<![A-Za-z0-9])[-－—](\d{2,5})|\s+(\d{2,5})|(?<=[！!？?])(\d{2,5}))\s*$")


def parse_raw_filename_meta(filename: str) -> dict[str, Any]:
    """从原始文件名无损提取展示书名、作者、附带番外标记和完结标记，保留原始文件名."""
    raw_name = pathlib.Path(str(filename or "")).name.strip()
    raw_stem = re.sub(r"\.(?:txt|md|epub|mobi|azw3|docx|json)$", "", raw_name, flags=re.IGNORECASE).strip()
    if not raw_stem:
        return {"raw_stem": "", "display_title": "未命名", "author": "", "has_attached_extra": False, "is_completed": False, "copy_no": None}
    s = re.sub(r"^[^@＠]{1,50}[@＠]", "", raw_stem).strip()
    s = re.sub(r"^\s*(?:[（(]少年梦[)）]|『[^』]{1,8}』)\s*", "", s)
    s = re.sub(r"^[a-z0-9][a-z0-9._-]*\.[a-z]{2,6}\s*[_\-—]\s*", "", s, flags=re.IGNORECASE)
    has_attached_extra = False
    is_completed = False
    copy_no: int | None = None
    author = ""

    while True:
        m_lead = _LEADING_BRACKET_TAG_RE.match(s)
        if not m_lead:
            break
        tag = m_lead.group(1).strip()
        if "番外" in tag:
            has_attached_extra = True
        s = s[m_lead.end():].strip()

    s = re.sub(r"^\s*\d{1,5}\s*(?:[、．]\s*|\.\s+|\.(?=[\u4e00-\u9fff]))", "", s).strip()

    # 循环剥离尾部多层装饰：如 1-316（完结）(1)、1-293『灵珑』、1-129 作者：XXX、作者：XXX1-358
    for _ in range(8):
        prev = s
        s = _SITE_WATERMARK_TAIL_RE.sub("", s).strip()
        m_copy = _COPY_INDEX_TAIL_RE.search(s)
        if m_copy:
            copy_no = int(m_copy.group(1))
            s = s[:m_copy.start()].strip()
        m_au = _AUTHOR_TAIL_RE.search(s)
        if m_au:
            cand_au = m_au.group(1).strip().strip("《》\"'“”")
            if cand_au and cand_au.lower() not in ("unknown", "none", "未知", "佚名", "不详", "无"):
                author = author or cand_au
            s = s[:m_au.start()].strip()
        if has_attached_extra and not author:
            m_p = re.search(r"[（(]([^（）()]{1,14})[）)]\s*$", s)
            if m_p and m_p.group(1).strip() not in ("重生", "清穿", "穿书", "快穿", "完结", "全本", "未删减"):
                author = m_p.group(1).strip()
                s = s[:m_p.start()].strip()
        if suffix := _COMPLETION_TAIL_RE.search(s):
            is_completed |= any(word in suffix.group() for word in ("完结", "完本", "全本"))
            s = s[:suffix.start()].strip()
        m_rng = _COMPLEX_RANGE_TAIL_RE.search(s)
        if m_rng:
            rng_txt = m_rng.group(0)
            nums = [int(x) for x in re.findall(r"\d{1,5}", rng_txt)]
            if not (len(nums) == 2 and all(1900 <= n <= 2099 for n in nums) and is_year_like_filename(filename)):
                s = s[:m_rng.start()].strip()
        m_bare = _BARE_CHAP_TAIL_RE.search(s)
        if m_bare:
            num_str = m_bare.group(1) or m_bare.group(2) or m_bare.group(3) or "0"
            num_val = int(num_str)
            if not (1900 <= num_val <= 2099):
                s = s[:m_bare.start()].strip()
        if s == prev:
            break

    s = _VERSION_WORDS.sub("", s).rstrip(" _-—")
    s = re.sub(r"[★☆✦✧※●◆◇■□▲△▼▽]+", "", s)
    s = s.strip("《》").strip()
    return {
        "raw_stem": raw_stem,
        "display_title": s or raw_stem or "未命名",
        "author": author,
        "has_attached_extra": has_attached_extra,
        "is_completed": is_completed,
        "copy_no": copy_no,
    }
