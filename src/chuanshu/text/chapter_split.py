"""02_处理管线.md §三 & 01 §七.10：12 簇中文目录零模型切章（AC-21）、切片构建与行号平移重锚."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from typing import Any

from ..ids import make_quote_id, new_id, sha256_text
from .decode import build_chunk_sentences

CHAPTER_KIND_RANK = {"prologue": 0, "main": 1, "extra": 2}
_HEADING_DECOR_RE = re.compile(r"^[=＝~～*＊#＃_＿—─━◆◇★☆※]{3,}\s*|\s*[=＝~～*＊#＃_＿—─━◆◇★☆※]{3,}$")
_CHAPTER_NUMBER_TOKEN = r"[零〇一二两三四五六七八九十百千万0-9]+"
_PROLOGUE_HEAD_RE = re.compile(r"^\s*(?:楔子|序章|序言|引子|卷首序篇|卷首引文)(?:\s|$|[：:、·，,.．\-—])")
_EXTRA_KIND_RE = re.compile(r"^\s*(?:\d{1,4}\s*[.、．]\s*)?(?:番外(?:篇)?|后记|特典|IF线|外传)(?:\s|$|[：:、·，,.．\-—0-9一二三四五六七八九十第])", re.IGNORECASE)
_VOLUME_HEAD_RE = re.compile(r"^\s*(?:第\s*([零〇一二两三四五六七八九十百千万0-9]+)\s*卷|卷\s*([零〇一二两三四五六七八九十百千万0-9]+))(?:\s|$|[：:、·，,.．\-—]|[^\n]{0,20}第\s*[零〇一二两三四五六七八九十百千万0-9]+\s*章)")


def parse_chapter_volume(title: str) -> int | None:
    """从章题/卷题解析卷号：第X卷、卷X（含「第一卷 第一章」前缀写法）."""
    text = unicodedata.normalize("NFKC", chapter_heading_text(title))
    match = _VOLUME_HEAD_RE.match(text)
    if not match:
        return None
    token = match.group(1) or match.group(2) or ""
    value = _parse_cn_or_int(token)
    return value if value and value > 0 else None


def _parse_cn_or_int(token: str) -> int | None:
    token = unicodedata.normalize("NFKC", str(token or "")).strip()
    if not token:
        return None
    if token.isdigit():
        return int(token) if len(token) <= 5 else None
    if all(char in _CN_DIGITS for char in token):
        if len(token) > 5:
            return None
        return int("".join(str(_CN_DIGITS[char]) for char in token)) or None
    total = 0
    section = 0
    number = 0
    for char in token:
        if char in _CN_DIGITS:
            number = _CN_DIGITS[char]
        elif char in _CN_UNITS:
            unit = _CN_UNITS[char]
            if unit == 10000:
                section = (section + number) * unit
                total += section
                section = 0
            else:
                section += (number or 1) * unit
            number = 0
        else:
            return None
    value = total + section + number
    return value if value > 0 else None


def chapter_sort_key(volume_no: int, chapter_kind: str, chapter_no: int, seq: int = 0) -> str:
    """三元复合章节键排序坐标：prologue=(vol,0,seq)，main=(vol,1,chap_no)，extra=(vol,2,...)."""
    kind = chapter_kind if chapter_kind in CHAPTER_KIND_RANK else "main"
    return f"{max(0, int(volume_no)):05d}:{CHAPTER_KIND_RANK[kind]}:{max(0, int(chapter_no)):06d}:{max(0, int(seq)):04d}"


def classify_chapter_kind(title: str) -> str:
    text = unicodedata.normalize("NFKC", chapter_heading_text(title))
    if _PROLOGUE_HEAD_RE.match(text):
        return "prologue"
    if _EXTRA_KIND_RE.match(text):
        return "extra"
    return "main"


def assign_chapter_coords(
    chapters: list[dict[str, Any]],
    *,
    lines: list[str] | None = None,
    volume_markers: list[tuple[int, int]] | None = None,
) -> list[dict[str, Any]]:
    """给切好的章节补上三元坐标 (volume_no, chapter_kind, chapter_no) 与正文 content_sha256."""
    src_lines = lines if lines is not None else []
    markers = sorted(volume_markers or [], key=lambda x: x[0])
    per_vol_prologue: dict[int, int] = {}
    per_vol_extra: dict[int, int] = {}
    last_main_no_by_vol: dict[int, int] = {}
    current_vol = 1
    marker_pos = 0
    for idx, ch in enumerate(chapters):
        title = str(ch.get("chapter_title") or "")
        line_start = int(ch.get("line_start") or 0)
        while marker_pos < len(markers) and markers[marker_pos][0] <= line_start:
            current_vol = max(1, int(markers[marker_pos][1]))
            marker_pos += 1
        explicit_vol = parse_chapter_volume(title)
        if explicit_vol:
            current_vol = explicit_vol
        vol = current_vol
        kind = classify_chapter_kind(title)
        # 去掉番外/楔子前缀后再解析章号（支持「番外 第1章」「1. 番外」）
        clean_title = re.sub(r"^\s*(?:番外(?:篇)?|后记|特典|IF线|外传|楔子|序章|序言|引子|卷首序篇|卷首引文)\s*", "", unicodedata.normalize("NFKC", title))
        number = parse_chapter_number(clean_title) if clean_title != unicodedata.normalize("NFKC", title).strip() else parse_chapter_number(title)
        if kind == "prologue":
            per_vol_prologue[vol] = per_vol_prologue.get(vol, 0) + 1
            coord_no = per_vol_prologue[vol]
            seq = coord_no
        elif kind == "extra":
            per_vol_extra[vol] = per_vol_extra.get(vol, 0) + 1
            coord_no = number if number is not None else per_vol_extra[vol]
            seq = per_vol_extra[vol]
        else:
            if number is None:
                number = last_main_no_by_vol.get(vol, 0) + 1
            per_vol_extra.pop(vol, None)
            last_main_no_by_vol[vol] = max(last_main_no_by_vol.get(vol, 0), int(number))
            coord_no = int(number)
            seq = 0
        body = ""
        if src_lines:
            lo = max(0, line_start)
            hi = min(len(src_lines) - 1, int(ch.get("line_end") or lo))
            seg = src_lines[lo : hi + 1] if lo <= hi else []
            if seg and chapter_heading_text(seg[0]) == title.strip():
                seg = seg[1:]
            body = re.sub(r"\s+", "", "\n".join(seg))
        if not body and ch.get("content_sha256"):
            digest = str(ch.get("content_sha256"))
        else:
            digest = hashlib.sha256(body.encode("utf-8", "ignore")).hexdigest() if body else hashlib.sha256(f"{title}|{idx}".encode("utf-8")).hexdigest()
        ch["volume_no"] = vol
        ch["chapter_kind"] = kind
        ch["chapter_no"] = coord_no
        ch["seq_no"] = seq
        ch["sort_key"] = chapter_sort_key(vol, kind, coord_no, seq)
        ch["content_sha256"] = digest
        if kind == "extra" and not ch.get("volume_title"):
            ch["volume_title"] = "番外"
    return chapters

# 12 类中文与混合章卷正则簇（单一簇命中 >= 8 章即 0 模型调用直接建章）
# 章题分隔符必须覆盖真实网文全部分隔写法：空白、全/半角冒号、顿号、全/半角逗号、句点、连线，
# 以及「第一章1993，末世」这类章号后直接紧贴标题、无任何分隔符的写法。
_TITLE_SEP = r"[^\n]*$"
_EXPLICIT_NUMBERED = frozenset({"cn_zhang", "cn_hui", "cn_jie", "cn_pian", "en_chapter"})
CHAPTER_CLUSTERS: list[tuple[str, re.Pattern[str]]] = [
    ("cn_zhang", re.compile(rf"^(?:第\s*{_CHAPTER_NUMBER_TOKEN}\s*卷[^\n]{{0,20}}?)?第\s*{_CHAPTER_NUMBER_TOKEN}\s*章" + _TITLE_SEP)),
    ("cn_hui", re.compile(rf"^第\s*{_CHAPTER_NUMBER_TOKEN}\s*回" + _TITLE_SEP)),
    ("cn_jie", re.compile(rf"^第\s*{_CHAPTER_NUMBER_TOKEN}\s*节" + _TITLE_SEP)),
    ("cn_pian", re.compile(rf"^第\s*{_CHAPTER_NUMBER_TOKEN}\s*[篇幕集部]" + _TITLE_SEP)),
    ("cn_juan", re.compile(r"^\s*(?:第[零一二三四五六七八九十百千万两0-9]+\s*卷|卷[零一二三四五六七八九十百千万两0-9]+)" + _TITLE_SEP)),
    ("en_chapter", re.compile(r"^\s*Chapter\s+\d+(?:\s+.*|[:.-].*|$)", re.IGNORECASE)),
    ("num_colon", re.compile(r"^[0-9]{1,5}\s*:\s*(?![0-9\W])[A-Za-z\u4e00-\u9fff][^\n]*$")),
    ("bracket_num", re.compile(r"^\s*[【\[（(]\s*(?:第?[零一二三四五六七八九十百千万0-9]+[章回节]?|\d{1,4})\s*[】\]）)](?:\s*.*|$)")),
    ("num_dot", re.compile(r"^\s*\d{1,4}\s*[.、．]\s*\S.{0,36}$")),
    ("cn_num_only", re.compile(r"^\s*[一二三四五六七八九十百]{1,5}\s*[、.．\s]\s*\S.{0,32}$")),
    ("cn_pure_num", re.compile(r"^\s*[一二三四五六七八九十百]{1,5}\s*$")),
    ("arab_pure_num", re.compile(r"^\s*\d{1,3}\s*$")),
    ("prologue_epilogue", re.compile(r"^\s*(?:楔子|序章|序言|引子|尾声|后记|番外(?:\s*[一二三四五六七八九十0-9]+)?)(?:\s+.*|[：:、·，,.．].*|$)")),
]


_SEP_NOISE_RE = re.compile(r"[\s:：、，,．.·\-—_！!？?（）()【】\[\]「」『』<>《》]+")

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}


def chapter_heading_text(line: str) -> str:
    return _HEADING_DECOR_RE.sub("", str(line or "").strip()).strip()


def parse_chapter_number(title: str) -> int | None:
    """把第X章/节/回、纯数字章名与 001. 章名统一为整数章号."""
    text = unicodedata.normalize("NFKC", chapter_heading_text(title))
    volume = _VOLUME_HEAD_RE.match(text)
    if volume:
        chapter = re.match(r"^[^\n]{0,20}?(第\s*[0-9零〇一二两三四五六七八九十百千万]+\s*[章节回])", text[volume.end(1) if volume.group(1) else volume.end(2):])
        if chapter:
            text = chapter.group(1)
    # 「番外 第1章」「后记 第2章」：剥离番外类前缀后再解析章号
    stripped_extra = re.sub(r"^\s*(?:番外(?:篇)?|后记|特典|IF线|外传)\s*", "", text, flags=re.IGNORECASE)
    if stripped_extra != text and re.match(r"^第\s*[0-9零〇一二两三四五六七八九十百千万]+\s*[章节回]", stripped_extra):
        text = stripped_extra
    bracket = re.match(rf"^[\[(【]\s*第?\s*({_CHAPTER_NUMBER_TOKEN})\s*[章回节]?\s*[\])】]", text)
    if bracket:
        return _parse_cn_or_int(bracket.group(1))
    match = re.match(rf"^第\s*({_CHAPTER_NUMBER_TOKEN})\s*[章节回篇幕集部]", text)
    if not match:
        match = re.match(r"^Chapter\s+([0-9]{1,5})\b", text, re.IGNORECASE)
    if not match:
        match = re.match(r"^([0-9]{1,5}|[零〇一二两三四五六七八九十百千万]+)(?:\s*$|[\s、:\-—]|\.(?![0-9]))", text)
    return _parse_cn_or_int(match.group(1)) if match else None


_EXTRA_HEADING_RE = re.compile(
    r"^\s*(?:(?:\d{1,4}\s*[.、．]\s*)?(?:番外(?:篇)?|外传|后记|特典|IF线)|(?:番外(?:篇)?|外传|后记|特典|IF线)\s*(?:第?\s*[0-9一二三四五六七八九十百]+章?)?)"
    r"(?:\s|$|[：:、·，,.．\-—0-9一二三四五六七八九十])",
    re.IGNORECASE,
)
_MAIN_END_RE = re.compile(r"^\s*(?:正文完|全文完|全书完|大结局)(?:\s|$|[：:、·，,.．\-—])")
_CHAPTER_ANNOUNCEMENT_RE = re.compile(
    r"^第\s*" + _CHAPTER_NUMBER_TOKEN + r"\s*[章节回]\s*[、，,:：]?\s*"
    r"(?:第\s*" + _CHAPTER_NUMBER_TOKEN + r"\s*[章节回]|(?:已经|都已|刚刚)?(?:放出来了|上传了|修改了一下|改了一下|发出来了))"
)
_PAGE_SUFFIX_RE = re.compile(r"(?<!\d)[2-9][0-9]*/[0-9]+\s*$")


def _looks_like_dialogue(title: str) -> bool:
    if not title.endswith(("。", "！", "？", "!", "?")):
        return False
    return not re.search(r"[章回节篇卷幕集部][\s：:、，,.．·—-]", title)


def _has_numbered_sequence(
    hits: list[tuple[int, str]], lines: list[str], *, consecutive: bool = False,
) -> bool:
    numbers = [parse_chapter_number(title) for _, title in hits]
    for (left, _), (right, _), a, b in zip(hits, hits[1:], numbers, numbers[1:]):
        if a is None or b is None or b != a + 1:
            if consecutive:
                return False
            continue
        has_body = any(re.search(r"[\u4e00-\u9fa5A-Za-z]", line) for line in lines[left + 1:right])
        if consecutive and not has_body:
            return False
        if not consecutive and has_body:
            return True
    return consecutive and len(hits) >= 2


def _is_main_chapter_heading(title: str) -> bool:
    """判定是否为正文连续章号标题（排除番外/后记等尾部附属标题）."""
    title = chapter_heading_text(title)
    if not title or len(title) > 80:
        return False
    if _EXTRA_HEADING_RE.match(title) or _MAIN_END_RE.match(title):
        return False
    return (classify_chapter_kind(title) == "main" and parse_chapter_number(title) is not None
            and not _looks_like_dialogue(title) and not _CHAPTER_ANNOUNCEMENT_RE.match(title))


def split_trailing_extras(clean_text: str) -> tuple[str, str]:
    """拆分全书尾部番外/外传/后记/特典/IF线独立作品。

    规则：
    - 遇到 正文完/全书完/大结局，或位于全书 75% 进度之后；
    - 标题命中 番外/后记/特典/IF线（含「番外 第1章」「1. 番外」）即拆为独立番外；
    - 若候选之后出现连续递增的正文章号，说明正文尚未结束（命中番外词也不拆尾段正文）。
    """
    text = str(clean_text or "")
    lines = text.split("\n")
    if len(lines) < 3:
        return text, ""
    total_chars = max(1, len(text))
    # 记录每条行之前的【正文】最近章号，用于判断候选之后是否仍在连续递增正文
    main_numbers: list[tuple[int, int]] = []  # (line_idx, chapter_no)
    cursor = 0
    end_seen = False
    candidates: list[int] = []
    for idx, line in enumerate(lines):
        title = line.strip()
        if title and len(title) <= 50:
            if _MAIN_END_RE.match(title):
                end_seen = True
            is_extra = bool(_EXTRA_HEADING_RE.match(title))
            is_main_no = _is_main_chapter_heading(title)
            if is_main_no:
                num = parse_chapter_number(title)
                if num is not None:
                    main_numbers.append((idx, num))
            if is_extra and (end_seen or cursor / total_chars >= 0.75):
                candidates.append(idx)
        cursor += len(line) + 1
    for start in candidates:
        suffix = lines[start:]
        if not any(line.strip() for line in lines[:start]) or not any(line.strip() for line in suffix):
            continue
        # 候选之前的最大正文章号
        prev_main = max((n for li, n in main_numbers if li < start), default=0)
        valid = True
        next_consecutive = prev_main
        extras_started = False
        for line in suffix[1:]:
            title = line.strip()
            if not title or len(title) > 50:
                continue
            if _EXTRA_HEADING_RE.match(title) or _MAIN_END_RE.match(title) or re.match(r"^(?:尾声|完本感言)", title):
                extras_started = True
                continue
            if _is_main_chapter_heading(title):
                num = parse_chapter_number(title)
                if num is not None and num == next_consecutive + 1:
                    # 连续递增正文章号：正文仍未结束，不在此处拆番外
                    next_consecutive = num
                    valid = False
                    break
                # 非连续编号的章节标题出现在番外段内也视为正文混入
                valid = False
                break
            if parse_chapter_number(title) is not None and not extras_started:
                valid = False
                break
        if valid:
            return "\n".join(lines[:start]).rstrip() + "\n", "\n".join(suffix).strip() + "\n"
    return text, ""


def _titles_equivalent(a: str, b: str) -> bool:
    """判断两个章头是否指向同一章：忽略空白与标点后完全相同，或短者为长者前缀（>=6 字）."""
    na = _SEP_NOISE_RE.sub("", a or "")
    nb = _SEP_NOISE_RE.sub("", b or "")
    if not na or not nb:
        return False
    if na == nb:
        return True
    short, long = (na, nb) if len(na) <= len(nb) else (nb, na)
    return len(short) >= 6 and long.startswith(short)


def _numbered_runs(hits: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """只保留得到相邻章号支持的候选标题，过滤时间和散落的编号。"""
    numbers = [parse_chapter_number(title) for _, title in hits]
    linked = set()
    for i, (left, right) in enumerate(zip(numbers, numbers[1:])):
        if left is not None and right == left + 1:
            linked.update((i, i + 1))
    return [hit for i, hit in enumerate(hits) if i in linked]


def _extend_chapter_headings(
    primary: list[tuple[int, str]], secondary: list[tuple[int, str]],
) -> list[tuple[int, str]]:
    """接续另一种编号格式；同一段内并列的两套编号只留主目录。"""
    if not primary or not secondary:
        return primary
    first, last = primary[0], primary[-1]
    first_no, last_no = parse_chapter_number(first[1]), parse_chapter_number(last[1])
    if first_no is None or last_no is None:
        return primary
    before = []
    for hit in reversed(secondary):
        if hit[0] < first[0] and parse_chapter_number(hit[1]) == first_no - 1:
            before.append(hit)
            first, first_no = hit, first_no - 1
    after = []
    for hit in secondary:
        if hit[0] > last[0] and parse_chapter_number(hit[1]) == last_no + 1:
            after.append(hit)
            last, last_no = hit, last_no + 1
    return list(reversed(before)) + primary + after


def _without_numbering_outliers(hits: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """覆盖统计忽略短暂跳号，目录仍保留原稿标题。"""
    numbers = [parse_chapter_number(title) for _, title in hits]
    outliers: set[int] = set()
    for i, number in enumerate(numbers[:-1]):
        previous = numbers[i - 1] if i else None
        if previous is None or number is None or number <= previous + 20:
            continue
        for j in range(i + 1, min(i + 4, len(numbers))):
            candidate = numbers[j]
            if candidate == previous + 1:
                outliers.update(range(i, j))
                break
            if candidate is None or candidate <= previous + 20 or candidate == number + 1:
                break
    return [hit for i, hit in enumerate(hits) if i not in outliers]


def split_chapters_zero_llm(
    clean_text: str,
    max_single_chapter_chars: int = 120000,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """AC-21：扫描清洗稿行并用 12 类正则簇打分；结合章头格式与章号顺序切章."""
    lines = clean_text.split("\n")
    total_lines = len(lines)
    if total_lines == 0:
        return [], {"cluster": "empty", "llm_calls": 0}

    cluster_hits: dict[str, list[tuple[int, str]]] = {name: [] for name, _ in CHAPTER_CLUSTERS}
    prologue_hits: list[tuple[int, str]] = []

    for line_idx, raw_line in enumerate(lines):
        s = chapter_heading_text(raw_line)
        if not s or len(s) > 80:
            continue
        normalized = unicodedata.normalize("NFKC", s)
        if _looks_like_dialogue(normalized) or _CHAPTER_ANNOUNCEMENT_RE.match(normalized) or _PAGE_SUFFIX_RE.search(normalized):
            continue
        if not re.search(r"[\u4e00-\u9fa5A-Za-z]", s) and not re.fullmatch(
            r"(?:\d{1,3}|[\[(【]\s*\d{1,4}\s*[\])】])", normalized
        ):
            continue
        for name, pat in CHAPTER_CLUSTERS:
            if len(s) > 50 and name not in _EXPLICIT_NUMBERED and name != "num_colon":
                continue
            if pat.match(normalized):
                # 含「第X卷第Y章」的行属于章节标题（cn_zhang），不能同时算作纯卷标题（cn_juan），
                # 否则多卷小说会误选 cn_juan 簇并吞掉章号。
                if name == "cn_juan" and re.search(r"第\s*[零〇一二两三四五六七八九十百千万0-9]+\s*[章回节]", s):
                    continue
                if name == "prologue_epilogue":
                    prologue_hits.append((line_idx, s))
                else:
                    cluster_hits[name].append((line_idx, s))

    cluster_hits["num_colon"] = _numbered_runs(cluster_hits["num_colon"])
    chapter_hits = cluster_hits["cn_zhang"]
    section_hits = cluster_hits["cn_jie"]
    bare_sections = sum(bool(re.fullmatch(rf"第\s*{_CHAPTER_NUMBER_TOKEN}\s*节", title)) for _, title in section_hits)
    if len(chapter_hits) >= 8 and bare_sections > len(section_hits) / 2:
        cluster_hits["cn_jie"] = [hit for hit in section_hits if hit[0] < chapter_hits[0][0] or hit[0] > chapter_hits[-1][0]]

    best_name = "fallback_window"
    best_matches: list[tuple[int, str]] = []
    for name, hits in cluster_hits.items():
        if name == "arab_pure_num" or (
            name == "bracket_num" and all(re.fullmatch(r"[\[(【]\s*\d{1,4}\s*[\])】]", unicodedata.normalize("NFKC", title)) for _, title in hits)
        ):
            if len(hits) < 8 or not _has_numbered_sequence(hits, lines, consecutive=True):
                continue
        # 有成串的正文章头时，列表或零散数字不能盖过书的目录。
        if name in {"num_dot", "cn_num_only", "cn_pure_num"} and len(hits) >= 8:
            hits = _numbered_runs(hits)
        if len(hits) > len(best_matches):
            best_name = name
            best_matches = hits

    used_zero_llm = len(best_matches) >= 8 or (
        best_name in _EXPLICIT_NUMBERED and bool(best_matches) and (
            _has_numbered_sequence(best_matches, lines)
            or (len(best_matches) == 1 and any(line.strip() for line in lines[best_matches[0][0] + 1:]))
        )
    )
    if used_zero_llm and best_name in _EXPLICIT_NUMBERED | {"num_colon"}:
        secondary = sorted({
            hit for name in _EXPLICIT_NUMBERED | {"num_colon"} if name != best_name
            for hit in (section_hits if name == "cn_jie" else cluster_hits[name])
        })
        best_matches = _extend_chapter_headings(best_matches, secondary)
    # 优先使用可靠的章头；证据不足时按自然段切分。
    merged_heads = sorted({idx: title for idx, title in (prologue_hits + best_matches)}.items()) if used_zero_llm else []

    # 相邻重复章头去重：真实书稿常见「标题行连续出现两次」（目录残留或复制导致），
    # 若不去重会切出大量只有标题、没有正文的空章，并让门卫误判为「整段重复粘贴」。
    if merged_heads:
        deduped_heads: list[tuple[int, str]] = []
        for ln, title in merged_heads:
            if deduped_heads and ln - deduped_heads[-1][0] <= 3 and _titles_equivalent(deduped_heads[-1][1], title):
                continue
            deduped_heads.append((ln, title))
        merged_heads = deduped_heads
    reliable_numbered_lines = {
        line_idx for line_idx, _ in _without_numbering_outliers(best_matches)
    }

    chapters: list[dict[str, Any]] = []
    if merged_heads:
        # 保留首章前的非空内容，避免清洗时遗漏短序言。
        first_line = merged_heads[0][0]
        if first_line > 0:
            pre_text = "\n".join(lines[:first_line]).strip()
            if pre_text:
                chapters.append(
                    {
                        "chapter_idx": 0,
                        "volume_title": "",
                        "chapter_title": "卷首序篇",
                        "line_start": 0,
                        "line_end": first_line - 1,
                        "char_count": len(pre_text),
                    }
                )
        for i, (ln_start, title) in enumerate(merged_heads):
            ln_end = merged_heads[i + 1][0] - 1 if i + 1 < len(merged_heads) else total_lines - 1
            seg_chars = sum(len(lines[k]) for k in range(ln_start, ln_end + 1))
            chapters.append(
                {
                    "chapter_idx": len(chapters),
                    "volume_title": "",
                    "chapter_title": title,
                    "source_chapter_no": (
                        parse_chapter_number(title) if ln_start in reliable_numbered_lines else None
                    ),
                    "line_start": ln_start,
                    "line_end": max(ln_start, ln_end),
                    "char_count": max(1, seg_chars),
                }
            )
    else:
        # 无显式章题短篇或散文长卷：按约 8000 字自然段边界切分虚拟节，绝不漏行
        cur_start = 0
        acc_chars = 0
        for idx, ln in enumerate(lines):
            acc_chars += len(ln)
            if acc_chars >= 8000 and (not ln.strip() or idx == total_lines - 1):
                chapters.append(
                    {
                        "chapter_idx": len(chapters),
                        "volume_title": "",
                        "chapter_title": f"第 {len(chapters) + 1} 节",
                        "line_start": cur_start,
                        "line_end": idx,
                        "char_count": max(1, acc_chars),
                    }
                )
                cur_start = idx + 1
                acc_chars = 0
            elif acc_chars >= 16000:
                # 全文没有空行（软换行后的「一行到底」文本）时，累计到 1.6 万字仍在行边界强制落一节，避免整本并成 1 章
                chapters.append(
                    {
                        "chapter_idx": len(chapters),
                        "volume_title": "",
                        "chapter_title": f"第 {len(chapters) + 1} 节",
                        "line_start": cur_start,
                        "line_end": idx,
                        "char_count": max(1, acc_chars),
                    }
                )
                cur_start = idx + 1
                acc_chars = 0
        if cur_start < total_lines:
            rem = sum(len(lines[k]) for k in range(cur_start, total_lines))
            chapters.append(
                {
                    "chapter_idx": len(chapters),
                    "volume_title": "",
                    "chapter_title": f"第 {len(chapters) + 1} 节",
                    "line_start": cur_start,
                    "line_end": total_lines - 1,
                    "char_count": max(1, rem),
                }
            )

    # 空章折叠：书稿常见「章标题单独占一行，正文却在下一个同名标题行之后」，
    # 会切出大量只有标题、没有正文的空章，并让门卫误判整本重复。这里把空章并入下一章。
    if len(chapters) >= 1:
        folded: list[dict[str, Any]] = []
        for i, ch in enumerate(chapters):
            seg = lines[ch["line_start"] : ch["line_end"] + 1]
            head = (ch.get("chapter_title") or "").strip()
            body = [ln for ln in seg if ln.strip() and chapter_heading_text(ln) != head]
            has_next = i + 1 < len(chapters)
            if not body and has_next:
                nxt = chapters[i + 1]
                nxt["line_start"] = min(nxt["line_start"], ch["line_start"])
                nxt["char_count"] = sum(len(lines[k]) for k in range(nxt["line_start"], nxt["line_end"] + 1))
                if head:
                    nxt["chapter_title"] = head
                    nxt["source_chapter_no"] = ch.get("source_chapter_no")
                continue
            folded.append(ch)
        for idx, ch in enumerate(folded):
            ch["chapter_idx"] = idx
        chapters = folded

    # 短章折叠：书稿里常有「第X章 85」这类只有页码/过渡句的碎章，
    # 正文不足 30 字的并入下一章；末章则并入上一章，避免目录出现无意义空壳。
    if len(chapters) > 1:
        def _body_chars(ch: dict[str, Any]) -> int:
            head = (ch.get("chapter_title") or "").strip()
            return sum(
                len(re.sub(r"\s+", "", lines[k]))
                for k in range(ch["line_start"], ch["line_end"] + 1)
                if lines[k].strip() and chapter_heading_text(lines[k]) != head
            )

        merged: list[dict[str, Any]] = []
        i = 0
        while i < len(chapters):
            ch = chapters[i]
            if ch.get("source_chapter_no") is None and _body_chars(ch) < 30:
                if i + 1 < len(chapters):
                    nxt = chapters[i + 1]
                    nxt["line_start"] = min(nxt["line_start"], ch["line_start"])
                    nxt["char_count"] = sum(len(lines[k]) for k in range(nxt["line_start"], nxt["line_end"] + 1))
                    i += 1
                    continue
                if merged:
                    prev = merged[-1]
                    prev["line_end"] = max(prev["line_end"], ch["line_end"])
                    prev["char_count"] = sum(len(lines[k]) for k in range(prev["line_start"], prev["line_end"] + 1))
                    i += 1
                    continue
            merged.append(ch)
            i += 1
        for idx, ch in enumerate(merged):
            ch["chapter_idx"] = idx
        chapters = merged

    # 在自然段边界拆开超长章，续段沿用原章标题和编号。
    if chapters and max(c["char_count"] for c in chapters) > max_single_chapter_chars:
        normalized: list[dict[str, Any]] = []
        for ch in chapters:
            if ch["char_count"] <= max_single_chapter_chars:
                normalized.append(ch)
                continue
            sub_start = ch["line_start"]
            acc = 0
            part_no = 1
            for ln_no in range(ch["line_start"], ch["line_end"] + 1):
                acc += len(lines[ln_no]) + 1
                if acc >= max_single_chapter_chars and (not lines[ln_no].strip() or ln_no == ch["line_end"]):
                    seg = "\n".join(lines[sub_start : ln_no + 1])
                    normalized.append(
                        {
                            "chapter_idx": 0,
                            "volume_title": ch.get("volume_title", ""),
                            "chapter_title": ch["chapter_title"] if part_no == 1 else f'{ch["chapter_title"]} · 续 {part_no}',
                            "source_chapter_no": ch.get("source_chapter_no") if part_no == 1 else None,
                            "line_start": sub_start,
                            "line_end": ln_no,
                            "char_count": max(1, len(seg)),
                        }
                    )
                    part_no += 1
                    sub_start = ln_no + 1
                    acc = 0
            if sub_start <= ch["line_end"]:
                seg = "\n".join(lines[sub_start : ch["line_end"] + 1])
                if seg.strip():
                    normalized.append(
                        {
                            "chapter_idx": 0,
                            "volume_title": ch.get("volume_title", ""),
                            "chapter_title": ch["chapter_title"] if part_no == 1 else f'{ch["chapter_title"]} · 续 {part_no}',
                            "source_chapter_no": ch.get("source_chapter_no") if part_no == 1 else None,
                            "line_start": sub_start,
                            "line_end": ch["line_end"],
                            "char_count": max(1, len(seg)),
                        }
                    )
        for i, ch in enumerate(normalized):
            ch["chapter_idx"] = i
        chapters = normalized

    max_chap = max((c["char_count"] for c in chapters), default=0)
    # 三元复合章节坐标：扫描独立卷标题行，给出 (volume_no, chapter_kind, chapter_no) 与 content_sha256
    volume_markers: list[tuple[int, int]] = []
    _cn_chap_re = re.compile(r"第\s*[零〇一二两三四五六七八九十百千万0-9]+\s*[章回节篇]")
    for line_idx, raw_line in enumerate(lines):
        title = chapter_heading_text(raw_line)
        if not title or len(title) > 50:
            continue
        if _cn_chap_re.search(title):
            continue
        vol = parse_chapter_volume(title)
        if vol:
            volume_markers.append((line_idx, vol))
    if not volume_markers and not any(parse_chapter_volume(title) for _, title in merged_heads):
        numbered = [(line, parse_chapter_number(title)) for line, title in best_matches]
        next_volume = 2
        for previous, current, following in zip(numbered, numbered[1:], numbered[2:]):
            if (previous[1] or 0) >= 8 and current[1] == 1 and following[1] == 2:
                volume_markers.append((current[0], next_volume))
                next_volume += 1
    chapters = assign_chapter_coords(chapters, lines=lines, volume_markers=volume_markers)
    return chapters, {
        "cluster": best_name if used_zero_llm else "fallback_window",
        "zero_llm_matched": used_zero_llm and max_chap <= max_single_chapter_chars,
        "llm_calls": 0,
        "chapter_count": len(chapters),
        "volume_count": len({int(c.get("volume_no") or 1) for c in chapters}),
    }


def build_chunks_from_chapters(
    clean_text: str,
    chapters: list[dict[str, Any]],
    target_chars: int = 38000,
    max_chars: int | None = None,
) -> list[dict[str, Any]]:
    if max_chars is None:
        max_chars = max(target_chars + 500, int(target_chars * 1.18))
    """按章节边界聚合 38,000 字左右的切片（超大单章在段落边界硬切以保证无片超过 max_chars）."""
    lines = clean_text.split("\n")
    raw_slices: list[dict[str, Any]] = []

    buf_chaps: list[dict[str, Any]] = []
    buf_chars = 0

    def flush_buf() -> None:
        nonlocal buf_chaps, buf_chars
        if not buf_chaps:
            return
        ls = buf_chaps[0]["line_start"]
        le = buf_chaps[-1]["line_end"]
        slice_txt = "\n".join(lines[ls : le + 1])
        raw_slices.append(
            {
                "chapter_idx_start": buf_chaps[0]["chapter_idx"],
                "chapter_idx_end": buf_chaps[-1]["chapter_idx"],
                "line_start": ls,
                "line_end": le,
                "char_count": len(slice_txt),
                "slice_digest": sha256_text(slice_txt),
            }
        )
        buf_chaps = []
        buf_chars = 0

    for ch in chapters:
        ch_len = ch["char_count"]
        if ch_len > max_chars:
            flush_buf()
            # 单章超大：按行拆成多个 <= max_chars 的子片
            sub_start = ch["line_start"]
            sub_acc = 0
            for ln_no in range(ch["line_start"], ch["line_end"] + 1):
                line_len = len(lines[ln_no]) + 1
                if sub_acc + line_len > target_chars and sub_acc > 0:
                    stxt = "\n".join(lines[sub_start:ln_no])
                    raw_slices.append(
                        {
                            "chapter_idx_start": ch["chapter_idx"],
                            "chapter_idx_end": ch["chapter_idx"],
                            "line_start": sub_start,
                            "line_end": ln_no - 1,
                            "char_count": len(stxt),
                            "slice_digest": sha256_text(stxt),
                        }
                    )
                    sub_start = ln_no
                    sub_acc = 0
                sub_acc += line_len
            if sub_start <= ch["line_end"]:
                stxt = "\n".join(lines[sub_start : ch["line_end"] + 1])
                raw_slices.append(
                    {
                        "chapter_idx_start": ch["chapter_idx"],
                        "chapter_idx_end": ch["chapter_idx"],
                        "line_start": sub_start,
                        "line_end": ch["line_end"],
                        "char_count": len(stxt),
                        "slice_digest": sha256_text(stxt),
                    }
                )
            continue

        if buf_chaps and (buf_chars + ch_len > max_chars or buf_chars >= target_chars):
            flush_buf()
        buf_chaps.append(ch)
        buf_chars += ch_len

    flush_buf()

    total_chunks = max(1, len(raw_slices))
    num_acts = min(6, max(1, (total_chunks + 2) // 3))
    chunks: list[dict[str, Any]] = []
    for idx, sl in enumerate(raw_slices):
        act_no = min(num_acts, (idx * num_acts) // total_chunks + 1)
        chunks.append({"chunk_id": new_id("chunk"), "chunk_idx": idx, "act_no": act_no, **sl})
    return chunks


def _paragraph_covered_ratio(source: str, target: str, min_len: int = 20) -> float:
    """source 中按字数计的段落，有多大比例在 target 中逐字出现；用于区分真重复与局部撞段."""
    paras = [ln.strip() for ln in source.split("\n") if len(ln.strip()) >= min_len]
    if not paras:
        return 0.0
    target_set = {ln.strip() for ln in target.split("\n") if len(ln.strip()) >= min_len}
    hit = sum(len(p) for p in paras if p in target_set)
    return hit / max(1, sum(len(p) for p in paras))


def detect_adjacent_chapter_duplication(
    clean_text: str,
    chapters: list[dict[str, Any]],
    *,
    threshold: float = 0.90,
    min_chars: int = 200,
) -> dict[str, Any]:
    """入库门卫：计算相邻章节正文的 4-gram 重合率，超过阈值视为「正文被整段重复粘贴」的直接证据."""
    if len(chapters) < 2:
        return {"blocked": False, "pairs": [], "threshold": threshold}
    lines = clean_text.split("\n")

    def chapter_body(ch: dict[str, Any]) -> str:
        lo = max(0, int(ch.get("line_start") or 0))
        hi = min(len(lines) - 1, int(ch.get("line_end") or lo))
        return "\n".join(lines[lo : hi + 1])

    def gram_set(text: str) -> set[str]:
        compact = re.sub(r"\s+", "", text)
        if len(compact) < 4:
            return set()
        return {compact[i : i + 4] for i in range(len(compact) - 3)}

    pairs: list[dict[str, Any]] = []
    for left, right in zip(chapters, chapters[1:]):
        lt = chapter_body(left).strip()
        rt = chapter_body(right).strip()
        if len(lt) < min_chars or len(rt) < min_chars:
            continue
        lg, rg = gram_set(lt), gram_set(rt)
        if not lg or not rg:
            continue
        overlap = len(lg & rg) / max(1, min(len(lg), len(rg)))
        if overlap < threshold:
            continue
        # 4-gram 集合交集对「章节开头重复一段」极其敏感，会把正常连载体误判成整段重复。
        # 这里再算「段落级覆盖」：只有整段原文在另一章逐字出现才算真重复。
        para_cov = max(_paragraph_covered_ratio(lt, rt), _paragraph_covered_ratio(rt, lt))
        identical = lt == rt
        len_ratio = min(len(lt), len(rt)) / max(1, max(len(lt), len(rt)))
        severity = "block" if (identical or (para_cov >= 0.85 and len_ratio >= 0.8)) else "suspect"
        pairs.append(
            {
                "left_chapter": left.get("chapter_title") or left.get("chapter_idx"),
                "right_chapter": right.get("chapter_title") or right.get("chapter_idx"),
                "overlap": round(overlap, 4),
                "identical": identical,
                "severity": severity,
            }
        )
    return {
        "blocked": any(p["severity"] == "block" for p in pairs),
        "pairs": pairs[:5],
        "threshold": threshold,
    }


def reanchor_quotes_on_line_shift(
    conn: sqlite3.Connection,
    edition_id: str,
    new_clean_text: str,
) -> int:
    """01 §七.10：当清洗稿行号因微调平移但原句未变时，按 text_sha256 重锚行号且保持 approved 不标 stale."""
    lines = new_clean_text.split("\n")
    chunks = conn.execute(
        "SELECT * FROM chunks WHERE edition_id = ? ORDER BY chunk_idx ASC",
        (edition_id,),
    ).fetchall()
    updated_quotes = 0

    for ch in chunks:
        cidx = int(ch["chunk_idx"])
        sents = build_chunk_sentences(lines, ch["line_start"], ch["line_end"])
        by_sha: dict[str, list[dict[str, Any]]] = {}
        for s in sents:
            by_sha.setdefault(sha256_text(s["text"]), []).append(s)

        q_rows = conn.execute(
            "SELECT * FROM quotes WHERE edition_id = ? AND chunk_idx = ?",
            (edition_id, cidx),
        ).fetchall()
        id_remap: dict[str, str] = {}
        for qr in q_rows:
            t_sha = qr["text_sha256"] or sha256_text(qr["verbatim_text"])
            candidates = by_sha.get(t_sha, [])
            if not candidates:
                continue
            old_sent = int(qr["sent_idx"])
            best = min(candidates, key=lambda c: abs(c["sent_idx"] - max(0, old_sent)))
            if best["line_no"] == int(qr["line_start"]):
                continue
            new_qid = make_quote_id(edition_id, cidx, best["line_no"], qr["verbatim_text"])
            old_qid = qr["quote_id"]
            if new_qid != old_qid:
                conn.execute(
                    """INSERT OR IGNORE INTO quotes
                       (quote_id, edition_id, chunk_idx, chapter_idx, line_start, line_end, sent_idx, text_sha256, verbatim_text)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        new_qid,
                        edition_id,
                        cidx,
                        qr["chapter_idx"],
                        best["line_no"],
                        best["line_no"],
                        best["sent_idx"],
                        t_sha,
                        qr["verbatim_text"],
                    ),
                )
                id_remap[old_qid] = new_qid
                updated_quotes += 1

        if id_remap:
            new_md = ch["recap_markdown"]
            for old_q, new_q in id_remap.items():
                new_md = new_md.replace(f"[{old_q}]", f"[{new_q}]")
            new_slice_dig = sha256_text("\n".join(lines[ch["line_start"] : ch["line_end"] + 1]))
            new_app_dig = (
                sha256_text(f"{new_slice_dig}|{sha256_text(new_md)}")
                if ch["recap_state"] == "approved"
                else ch["approved_digest"]
            )
            conn.execute(
                "UPDATE chunks SET recap_markdown = ?, slice_digest = ?, approved_digest = ? WHERE chunk_id = ?",
                (new_md, new_slice_dig, new_app_dig, ch["chunk_id"]),
            )
    return updated_quotes
