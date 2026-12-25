"""02_处理管线.md §2.1 & §2.5：极端脏书名去噪归一化、128 桶 OPH BookSketch 相似指纹、Aho-Corasick 去广告与 >8% 熔断器."""

from __future__ import annotations

from collections import deque
import hashlib
import re
import struct
from typing import Any

from .book_filename import parse_raw_filename_meta

NUM_BUCKETS = 128
EMPTY_HASH = 0xFFFFFFFF

AD_SIGNAL_PATTERNS = [
    re.compile(r"(?:手机阅读请访问|记住本站域名|最新章节请访问|一秒记住|天才一秒记住)[^\n]{0,60}", re.IGNORECASE),
    re.compile(r"(?:www\.[a-z0-9_-]+\.(?:com|net|org|cc|la|tw|info)|m\.[a-z0-9_-]+\.(?:com|net|cc|la)|https?://[^\s\u4e00-\u9fff]+)", re.IGNORECASE),
    re.compile(r"（本章未完，请翻页）|\(本章未完，请翻页\)|【求推荐票[^】]{0,20}】|【求月票[^】]{0,30}】"),
    re.compile(r"^[\s*=_-]*(?:txt下载|电子书下载|精校版说明|本书由.+整理)[^\n]*$", re.IGNORECASE),
]

_AD_LINE_PREFIX_RE = re.compile(
    r"^[\s=＝~～*＊_—◇◆★☆※]+|^(?:【[^】]{1,28}】\s*)+(?=分享|欢迎|全网|【本作品来自互联网)"
)
_AD_LINE_RE = re.compile(
    r"^(?:分享(?:废[卢芦]|飞卢)(?:\s*[,，、]|等全网小说)|"
    r"欢迎(?:加入|进群)(?:[『「【《\[]?[^\n]{0,30}(?:小说[群裙]|交流[群裙])|交流)|"
    r"全网小说资源[\s！!。:：]*$|"
    r"[（(]?\s*(?:【[^】]+】)?\s*(?:小说交流|灵珑内部|中转|备用|外部|交流|找书)\s*"
    r"(?:[一二三四五六七八九十\d]+\s*)?[群裙]\s*[:：]?\s*\d{5,12}|"
    r"以上群号搜不到可以加\s*qq\s*\d{5,12}|"
    r"(?:[【\[]?\s*本作品来自互联网及出版图书|作品仅供读者预览|请在下载\s*24\s*小时内删除)|"
    r"https?://\S+$)", re.IGNORECASE,
)


def is_book_ad_line(line: str) -> bool:
    """识别独立的资源站推广行，保留正文中提到的站点名。"""
    text = _AD_LINE_PREFIX_RE.sub("", line.strip()).strip()
    if ("本作品来自互联网" in text or "请在下载24小时内删除" in text
            or "请在下载 24 小时内删除" in text):
        return True
    return bool(_AD_LINE_RE.match(text))

def normalize_series_root_title(title: str) -> str:
    """提取作品的核心家族词根（如『哈利·波特2：宿命终章』『人在哈利波特，开局神级签到同人』→『哈利波特』）."""
    t = parse_raw_filename_meta(title)["display_title"].strip(" _-—:：·()（）《》[]【】") if title else ""
    t = re.sub(r"[·•・.\s]+", "", t)
    # 处理常见同人前缀：「人在XX，...」「穿越XX之...」「从XX开始...」
    m_fan = re.match(r"^(?:人在|穿越到?|重生在?)([\u4e00-\u9fff]{2,12}?)(?:[，,：:之]|开局|签到)", t)
    if m_fan:
        t = m_fan.group(1)
    # 剥离「XX之...同人」「XX2：...」「XX前传/外传/番外/第三部...」
    t = re.sub(
        r"(?:之.{2,18}(?:同人|重写|魔改|版)|同人[:：]?.*|IF线.*|续集[:：]?.*|前传[:：]?.*|外传[:：]?.*|番外[:：]?.*|疾风传.*|博人传.*|(?:第[二三四五六七八九十2-9]+[部卷季篇]).*|(?:II|III|IV|Ⅴ|Ⅵ|Ⅶ|(?<=[一-鿿])[2-9])(?:[:：\s_-]*[一-鿿]{2,14})?$|超长单章.*|无分章.*|英文章标.*|极简数字.*|现代改编.*|赛博.*|换皮.*|魔改.*|圆满.*|无刀版.*|上卷.*|中卷.*|下卷.*|前\d+章.*)$",
        "",
        t,
        flags=re.IGNORECASE,
    )
    return t.strip(" _-—:：·()（）《》[]【】") or (title or "").strip()


def clean_filename_to_title_author(filename: str, head_text: str = "") -> tuple[str, str]:
    """从文件名提取书名和作者，必要时查阅文件头。"""
    meta = parse_raw_filename_meta(filename)
    title, author = meta["display_title"], meta["author"]
    if not author:
        match = re.search(r"(?:作者|著)\s*[:：]\s*([^\s（）()\[\]【】]{1,24})", head_text[:1200])
        if match:
            author = match.group(1).strip()
    if not meta["raw_stem"] or re.fullmatch(r"[a-z0-9_.\s()-]+", title, re.IGNORECASE):
        match = re.search(r"《([^》]{1,42})》", head_text[:600])
        if match:
            title = match.group(1).strip()
    return title, author


def compute_oph_sketch(text: str) -> bytes:
    """128 桶 One-Permutation Hashing (OPH) 局部敏感指纹（512 字节 BLOB）."""
    compact = re.sub(r"\s+", "", text)
    if len(compact) < 16:
        return struct.pack(f"<{NUM_BUCKETS}I", *([EMPTY_HASH] * NUM_BUCKETS))

    buckets = [EMPTY_HASH] * NUM_BUCKETS
    step = max(1, len(compact) // 18000)
    for i in range(0, len(compact) - 4, step):
        shingle = compact[i : i + 5].encode("utf-8")
        h64 = int.from_bytes(hashlib.blake2b(shingle, digest_size=8).digest(), "little")
        b_idx = h64 & (NUM_BUCKETS - 1)
        val32 = (h64 >> 7) & 0xFFFFFFFF
        if val32 < buckets[b_idx]:
            buckets[b_idx] = val32

    for _ in range(2):
        for i in range(NUM_BUCKETS):
            if buckets[i] == EMPTY_HASH:
                prev_val = buckets[(i - 1) % NUM_BUCKETS]
                if prev_val != EMPTY_HASH:
                    buckets[i] = (prev_val ^ ((i + 1) * 2654435761)) & 0xFFFFFFFF

    return struct.pack(f"<{NUM_BUCKETS}I", *buckets)


def oph_similarity(sketch_a: bytes | None, sketch_b: bytes | None) -> float:
    if not sketch_a or not sketch_b or len(sketch_a) != NUM_BUCKETS * 4 or len(sketch_b) != NUM_BUCKETS * 4:
        return 0.0
    ua = struct.unpack(f"<{NUM_BUCKETS}I", sketch_a)
    ub = struct.unpack(f"<{NUM_BUCKETS}I", sketch_b)
    valid = 0
    same = 0
    for a, b in zip(ua, ub):
        if a == EMPTY_HASH and b == EMPTY_HASH:
            continue
        valid += 1
        if a == b:
            same += 1
    return round(same / max(1, valid), 4)


class AhoCorasickAutomaton:
    """纯标准库 Aho-Corasick 多模式单遍匹配机（用于高速剔除站点水印子串）."""

    def __init__(self, patterns: list[str]) -> None:
        self.goto: list[dict[str, int]] = [{}]
        self.out: list[list[str]] = [[]]
        self.fail: list[int] = [0]
        for pat in patterns:
            if not pat:
                continue
            state = 0
            for ch in pat:
                if ch not in self.goto[state]:
                    self.goto[state][ch] = len(self.goto)
                    self.goto.append({})
                    self.out.append([])
                    self.fail.append(0)
                state = self.goto[state][ch]
            self.out[state].append(pat)

        q: deque[int] = deque()
        for ch, nxt in self.goto[0].items():
            self.fail[nxt] = 0
            q.append(nxt)
        while q:
            r = q.popleft()
            for ch, u in self.goto[r].items():
                q.append(u)
                v = self.fail[r]
                while v and ch not in self.goto[v]:
                    v = self.fail[v]
                self.fail[u] = self.goto[v].get(ch, 0)
                self.out[u].extend(self.out[self.fail[u]])

    def strip_all(self, line: str, protected: set[str]) -> str:
        for p in protected:
            if p and p in line:
                return line
        if len(self.goto) == 1:
            return line
        spans: list[tuple[int, int]] = []
        state = 0
        for idx, ch in enumerate(line):
            while state and ch not in self.goto[state]:
                state = self.fail[state]
            state = self.goto[state].get(ch, 0)
            if self.out[state]:
                longest = max(self.out[state], key=len)
                spans.append((idx - len(longest) + 1, idx + 1))
        if not spans:
            return line
        merged: list[tuple[int, int]] = []
        for s, e in sorted(spans):
            if not merged or s >= merged[-1][1]:
                merged.append((s, e))
            else:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        buf: list[str] = []
        pos = 0
        for s, e in merged:
            buf.append(line[pos:s])
            pos = e
        buf.append(line[pos:])
        return "".join(buf)


class CleanTooAggressiveError(RuntimeError):
    """02 §2.5：清洗删除字数 > 全书 8% 时触发熔断，绝不落库."""


def collapse_repeated_blocks(text: str) -> tuple[str, dict[str, int]]:
    """折叠整段重复的连续占位文本（至少连续 3 次完全相同的 1~8 行块）。

    典型场景：导入稿把同一段导语/占位正文复制 18 遍。仅折叠「逐行完全一致且连续」的块，
    不触碰正常章节里的独立重复句，返回 (清理后文本, 统计信息)。
    """
    lines = text.split("\n")
    out: list[str] = []
    n = len(lines)
    i = 0
    collapsed_groups = 0
    removed_chars = 0
    while i < n:
        best: tuple[int, int, int] | None = None
        for blen in range(1, 9):
            if i + blen * 3 > n:
                break
            block = lines[i : i + blen]
            if sum(len(x.strip()) for x in block) < 24:
                continue
            if not any(x.strip() for x in block):
                continue
            reps = 1
            j = i + blen
            while j + blen <= n and lines[j : j + blen] == block:
                reps += 1
                j += blen
            if reps >= 3:
                savings = (reps - 1) * blen
                if best is None or savings > best[0]:
                    best = (savings, blen, j)
        if best is not None:
            _, blen, j = best
            out.extend(lines[i : i + blen])
            collapsed_groups += 1
            removed_chars += sum(len(x) + 1 for x in lines[i + blen : j])
            i = j
        else:
            out.append(lines[i])
            i += 1

    # 二次折叠：整段长句在全文反复占据大篇幅（例如叠加在重复块外还有一份相同导语）时只保留首次出现。
    # 阈值收紧到 30%：正常短篇/诗歌里偶发重复的长句不会触发误删，只有真正占掉全书近三分之一篇幅的异常重复才折叠。
    from collections import Counter

    total_chars = max(1, sum(len(x.strip()) for x in out))
    counts = Counter(x.strip() for x in out if len(x.strip()) >= 40)
    dominant = {
        txt
        for txt, cnt in counts.items()
        if cnt >= 2 and len(txt) * cnt >= total_chars * 0.30
    }
    if dominant:
        kept_again: set[str] = set()
        deduped: list[str] = []
        extra_removed = 0
        for line in out:
            st = line.strip()
            if st in dominant:
                if st in kept_again:
                    extra_removed += len(line) + 1
                    continue
                kept_again.add(st)
            deduped.append(line)
        out = deduped
        removed_chars += extra_removed
        collapsed_groups += len(kept_again)
    return "\n".join(out), {"collapsed_groups": collapsed_groups, "collapsed_chars": removed_chars}


_SENT_SPLIT_RE = re.compile(r"(?<=[。！？!?；;…])")


def soft_wrap_long_lines(text: str, max_line_len: int = 1200) -> str:
    """把「一行到底」的超长行按句末标点软换行，让切章/切片能按段落工作（只插入换行，不改动正文字符）."""
    if not text:
        return text
    if max((len(x) for x in text.split("\n")), default=0) <= max_line_len:
        return text
    out: list[str] = []
    for line in text.split("\n"):
        if len(line) <= max_line_len:
            out.append(line)
            continue
        buf = ""
        for seg in _SENT_SPLIT_RE.split(line):
            if not seg:
                continue
            buf += seg
            if len(buf) >= max_line_len:
                out.append(buf)
                buf = ""
        if buf:
            out.append(buf)
    return "\n".join(out)


def detect_and_clean_ads(
    raw_text: str,
    extra_rules: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """探测高频站点广告行并用 Aho-Corasick 过滤；内置保护系统流提示词；删除率 >8% 立即抛 CleanTooAggressiveError."""
    dedup_text, dedup_info = collapse_repeated_blocks(raw_text)
    raw_text = dedup_text
    lines = raw_text.split("\n")
    line_freq: dict[str, int] = {}
    for ln in lines:
        s = ln.strip()
        if 4 <= len(s) <= 72:
            line_freq[s] = line_freq.get(s, 0) + 1

    auto_exact = {ln.strip() for ln in lines[:60] + lines[-60:] if is_book_ad_line(ln)}
    auto_subs: set[str] = set()
    auto_protected: set[str] = set()
    for ln in lines[:200]:
        if "【系统提示" in ln or "【叮" in ln:
            auto_protected.add("【系统提示")
            auto_protected.add("【叮")

    for s, cnt in line_freq.items():
        if cnt >= 3 and any(p.search(s) for p in AD_SIGNAL_PATTERNS):
            auto_exact.add(s)

    for ln in lines[:60] + lines[-60:]:
        s = ln.strip()
        for pat in AD_SIGNAL_PATTERNS:
            for m in pat.finditer(s):
                hit = m.group(0).strip()
                if len(hit) >= 6:
                    auto_subs.add(hit)

    rules = {
        "remove_exact_lines": sorted(set((extra_rules or {}).get("remove_exact_lines", [])) | auto_exact),
        "strip_substrings": sorted(set((extra_rules or {}).get("strip_substrings", [])) | auto_subs),
        "protected_phrases": sorted(set((extra_rules or {}).get("protected_phrases", [])) | auto_protected),
        "collapsed_duplicate_blocks": int(dedup_info.get("collapsed_groups", 0)),
        "collapsed_duplicate_chars": int(dedup_info.get("collapsed_chars", 0)),
    }
    if not rules["remove_exact_lines"] and not rules["strip_substrings"]:
        return raw_text, {**rules, "removed_chars": 0, "removed_ratio": 0.0}

    exact_set = set(rules["remove_exact_lines"])
    prot_set = set(rules["protected_phrases"])
    ac = AhoCorasickAutomaton(rules["strip_substrings"])

    out_lines: list[str] = []
    for ln in lines:
        stripped = ln.strip()
        if stripped in exact_set and not any(p in stripped for p in prot_set):
            continue
        cleaned_ln = ac.strip_all(ln, prot_set)
        out_lines.append(cleaned_ln)

    cleaned_text = "\n".join(out_lines)
    orig_len = max(1, len(raw_text))
    removed_chars = max(0, len(raw_text) - len(cleaned_text))
    ratio = removed_chars / orig_len
    if ratio > 0.08:
        raise CleanTooAggressiveError(
            f"清洗熔断触发：拟删除 {removed_chars} 字（占全书 {ratio * 100:.1f}% > 8% 安全上限），已拒绝覆盖原稿"
        )
    return cleaned_text, {**rules, "removed_chars": removed_chars, "removed_ratio": round(ratio, 5)}
