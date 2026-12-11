# -*- coding: utf-8 -*-
"""章节识别、分片、断点校验。所有脚本共用的底层。"""
import os
import json
import re
from pathlib import Path

import config

# 兼容中文数字章号（北岸来信等），只用于 chapter_hint / span / parse，不要求转成 int。
# 曾另有一个只认阿拉伯数字的 PAT，2026-12-03 确认无人使用后删除。
PAT_CH = re.compile(r"^\s*第\s*([0-9一二三四五六七八九十百千零〇两]{1,10})\s*([章节回卷集])")

PROGRESS_MIN = 130      # 低于这个字数视为没写成；须小于 check_output 的 140 下限
PLAN_VERSION = "adaptive-v1"


def decode_text(raw):
    """严格解码，不能先丢弃字节再猜编码；上传、书架和原文共用。"""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    elif raw.startswith(b"\xef\xbb\xbf"):
        encodings = ("utf-8-sig",)
    else:
        encodings = ("utf-8", "gb18030")
    for encoding in encodings:
        try:
            text = raw.decode(encoding)
            if any(ch in text for ch in ("\ufffe", "\uffff", "\x00")):
                continue
            return text, encoding
        except UnicodeError:
            continue
    return None, None


def _read_lines_raw(path):
    """读文本，自动识别编码（UTF-8 / GB18030 / UTF-16）。

    网文 txt 大量是 GBK，用 utf-8 硬读会静默丢字，模型收到空白就会瞎编。
    """
    raw = Path(path).read_bytes()
    text, _ = decode_text(raw)
    if text is not None:
        return [x.rstrip() for x in text.splitlines()]
    best, best_ratio = None, 0.0
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            t = raw.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            # 混合编码（GBK 里夹几段 UTF-8）很常见，丢坏字节也比整本丢掉强
            try:
                t = raw.decode(enc, errors="ignore")
            except Exception:
                continue
        sample = t[:4000]
        if not sample:
            continue
        ratio = sum(1 for c in sample if "\u4e00" <= c <= "\u9fff") / len(sample)
        if ratio > 0.2:
            return [x.rstrip() for x in t.splitlines()]
        if ratio > best_ratio:
            best, best_ratio = t, ratio
    if best is not None:
        return [x.rstrip() for x in best.splitlines()]
    return [x.rstrip() for x in raw.decode("utf-8", "ignore").splitlines()]


def cjk_ratio(lines, n=200):
    """抽样汉字占比，用来判断文本是否读坏了。"""
    buf = "".join(lines[:n])
    if not buf:
        return 0.0
    return sum(1 for c in buf if "一" <= c <= "鿿") / len(buf)


_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}


def cn2int(s):
    """中文数字转整数，认到千位；认不出返回 None。

    只处理章号这种规整写法（一、十二、二十、一百零三），不做"两万三"这类口语换算。
    """
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total, cur = 0, 0
    for ch in s:
        if ch in _CN_DIGIT:
            cur = _CN_DIGIT[ch]
        elif ch in _CN_UNIT:
            total += (cur or 1) * _CN_UNIT[ch]
            cur = 0
        else:
            return None
    return total + cur


def parse(lines):
    """返回 [(行号, 章号)]，章号统一转成整数。

    阿拉伯数字与中文数字都认（北岸来信、渡口纪事的章标题都是"第X章"中文写法）。
    中文数字归一成 int，span() 才能正确比较首末章的新旧。
    """
    out = []
    for i, ln in enumerate(lines, start=1):
        m = PAT_CH.match(ln)
        if not m:
            continue
        n = cn2int(m.group(1))
        if n is not None:
            out.append((i, n))
    return out


def chapter_hint(lines):
    """提取当前片段的章节锚点，提醒模型按原文顺序覆盖内容。

    同时识别阿拉伯数字和中文数字章号（如"第三章"、"第十二章"），
    统一显示成阿拉伯数字，避免北岸来信等书静默返回空字符串。
    """
    anchors = []
    current = None
    unit = "章"
    snippets = []
    for line in lines:
        match = PAT_CH.match(line)
        if match:
            n = cn2int(match.group(1))
            current = n if n is not None else match.group(1)
            unit = match.group(2)
            snippets = []
            continue
        text = line.strip()
        if current and text and len(text) >= 8:
            meaningful = sum(1 for c in text if c.isalnum() or "\u4e00" <= c <= "\u9fff")
            if meaningful < 6:
                continue
            snippets.append(text)
            if len(snippets) >= 2:
                anchors.append(f"第{current}{unit}：{' '.join(snippets)[:80]}")
                current = None
    if not anchors:
        return ""
    return ("【章节覆盖提示】本片按原文顺序覆盖这些章节，必须先写前面的章节和背景，"
            "再写后面的事件，不要只挑结尾或最刺激的段落：" + "；".join(anchors))


def span(chs, a, b):
    """分片 a-b 行覆盖的章范围，返回 ' · 第 X-Y 章' 或 ''"""
    inside = [n for ln, n in chs if a <= ln <= b]
    if not inside:
        return ""
    if inside[0] == inside[-1]:
        return f" · 第 {inside[0]} 章"
    return f" · 第 {inside[0]}-{inside[-1]} 章"


MARK = re.compile(r"<!-- (chunk_size|chunk_chars): (\d+) -->")


def marker_spec(md_path):
    """从已有解说文件头里读回切片方式：(类型, 大小)，没有返回 None。

    类型 'lines' = run_novel 写的按行切片；'chars' = run_folder 写的按字切片。
    两种必须分开，否则会把按行的旧书当成按字，切出几千片。
    """
    if not md_path:
        return None
    p = Path(md_path)
    if not p.exists():
        return None
    head = p.read_text(encoding="utf-8", errors="ignore")[:300]
    m = MARK.search(head)
    if not m:
        # 兼容早期没有 chunk_size 标记、但标题保存了首片行范围的文件。
        legacy = re.search(r"## 第\s*1\s*片（第\s*1\s*-\s*(\d+)\s*行", head)
        if legacy:
            return "lines", int(legacy.group(1))
        return None
    kind = "lines" if m.group(1) == "chunk_size" else "chars"
    return kind, int(m.group(2))


def slice_lines(lines, n):
    """按行切片。"""
    n = max(1, n)
    return [(i * n, min((i + 1) * n, len(lines)))
            for i in range((len(lines) + n - 1) // n)]


def target_chars(total_chars):
    """按原文总字数选择目标片长。

    字数决定每片的信息量，行数只用于保留原文行号和切片边界。
    已有解说文件传入 target 时会沿用旧片长，不受新策略影响。
    """
    # 在原分级基础上扩大约 1.5 倍，减少总片数，保持每片仍在模型上下文承受范围内。
    if total_chars <= 150_000:
        return 18_000
    if total_chars <= 1_000_000:
        return 33_000
    if total_chars <= 5_000_000:
        return 42_000
    if total_chars <= 15_000_000:
        return 50_000
    return 55_000


def _chars(lines, start=0, end=None):
    return sum(len(x) + 1 for x in lines[start:end])


def _slice_by_chars(lines, target, hard_limit=None):
    """按字数切片，不对短文本做整本特判。"""
    target = max(1, int(target))
    bounds, start, acc = [], 0, 0
    for i, line in enumerate(lines):
        # 不拆原文行；单行本身过长时留给请求前的 token 检查处理。
        if hard_limit and acc and acc + len(line) + 1 > hard_limit:
            bounds.append((start, i))
            start, acc = i, 0
        acc += len(line) + 1
        if acc >= target:
            bounds.append((start, i + 1))
            start, acc = i + 1, 0
    if start < len(lines):
        bounds.append((start, len(lines)))
    return bounds or ([(0, len(lines))] if lines else [])


def complexity(lines):
    """用规则估算片段复杂度，返回 (分数, 等级, 指标)。"""
    text = "\n".join(lines)
    chars = max(len(text), 1)
    chapters = len(parse(lines))
    dialogue = sum(text.count(mark) for mark in ('“', '”', '"', '「', '」'))
    relation_words = ("妻", "丈夫", "情人", "父亲", "母亲", "兄弟", "姐妹",
                      "上司", "下属", "朋友", "敌人", "合作", "背叛")
    transition_words = ("突然", "却", "但是", "然而", "没想到", "反而", "终于",
                        "转身", "发现", "决定", "威胁", "冲突", "交换")
    relation_hits = sum(text.count(word) for word in relation_words)
    transition_hits = sum(text.count(word) for word in transition_words)
    score = 0
    score += 2 if chapters >= 5 else 1 if chapters >= 2 else 0
    dialogue_ratio = dialogue / chars
    score += 2 if dialogue_ratio >= 0.12 else 1 if dialogue_ratio >= 0.05 else 0
    score += 2 if relation_hits >= 10 else 1 if relation_hits >= 4 else 0
    score += 2 if transition_hits >= 10 else 1 if transition_hits >= 4 else 0
    level = "high" if score >= 5 else "medium" if score >= 3 else "low"
    return score, level, {
        "chars": len(text),
        "chapters": chapters,
        "dialogue_ratio": round(dialogue_ratio, 4),
        "relation_hits": relation_hits,
        "transition_hits": transition_hits,
    }


def plan_path(md_path):
    """动态切片计划的旁车文件路径。"""
    return Path(str(md_path) + ".plan.json") if md_path else None


def plan_paths(md_path):
    if not md_path:
        return []
    primary = plan_path(md_path)
    fallback = config.PLAN_FALLBACK_DIR / (Path(md_path).name + ".plan.json")
    return [primary, fallback]


def load_plan(md_path, book_path=None):
    for path in plan_paths(md_path):
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("version") != PLAN_VERSION:
            continue
        if book_path and data.get("source") != src_fp(book_path):
            continue
        bounds = data.get("bounds")
        if isinstance(bounds, list) and all(
                isinstance(x, list) and len(x) == 2 for x in bounds):
            return data
    return None


def _save_plan(md_path, book_path, bounds, target, details):
    data = {
        "version": PLAN_VERSION,
        "source": src_fp(book_path),
        "target_chars": target,
        "bounds": bounds,
        "chunks": details,
    }
    for path in plan_paths(md_path):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                            encoding="utf-8")
            return True
        except OSError:
            continue
    return False


def adaptive_plan(lines, book_path=None, md_path=None, persist=False, max_chars=None):
    """按复杂度调整片长，返回 (bounds, 基准片长, 详情)。

    有已保存计划或旧解说时直接复用，模型切换不能改变历史片号。
    只有新计划按当前模型限制字数；准确 token 预算在发送请求前检查。
    """
    saved = load_plan(md_path, book_path)
    if saved:
        return ([tuple(x) for x in saved["bounds"]],
                int(saved.get("target_chars", 0)), saved.get("chunks", []))

    if md_path and Path(md_path).is_file():
        existing = Path(md_path).read_text(encoding="utf-8")
        if "<!-- chunk_plan: adaptive-v1 -->" in existing:
            raise ValueError("切片计划缺失或原文已变化，已停止，避免续跑片号漂移。请先恢复计划文件。")

    spec = marker_spec(md_path)
    if spec:
        if spec[0] == "lines":
            bounds = slice_lines(lines, spec[1])
        else:
            bounds = _slice_by_chars(lines, spec[1])
        return bounds, spec[1], []

    # 没有标记但已经存在的旧解说，沿用旧版按字数计划，避免历史片号漂移。
    if md_path and Path(md_path).exists():
        bounds, target = plan(lines)
        return bounds, target, []

    if max_chars is None:
        max_chars = config.MODEL_PROFILES[config.ACTIVE_MODEL]["max_chunk_chars"]
    total = _chars(lines)
    target = total if total <= 45000 else target_chars(total)
    if max_chars:
        target = min(target, max_chars)
    if total <= 45000 and (not max_chars or total <= max_chars):
        bounds = [(0, len(lines))] if lines else []
        details = []
    else:
        base = _slice_by_chars(lines, target, hard_limit=max_chars)
        min_chars = max(8_000, int(target * 0.5))
        merge_limit = min(50_000, int(target * 1.35))
        if max_chars:
            merge_limit = min(merge_limit, max_chars)
        pieces = []
        for start, end in base:
            part = lines[start:end]
            score, level, metrics = complexity(part)
            part_chars = _chars(lines, start, end)
            if level == "high" and part_chars >= min_chars * 1.5:
                midpoint = _slice_by_chars(part, max(min_chars, part_chars // 2),
                                           hard_limit=max_chars)
                if len(midpoint) > 1:
                    for local_start, local_end in midpoint:
                        pieces.append((start + local_start, start + local_end))
                    continue
            pieces.append((start, end))

        merged = []
        for start, end in pieces:
            if merged:
                prev_start, prev_end = merged[-1]
                prev_score, prev_level, _ = complexity(lines[prev_start:prev_end])
                combined_chars = _chars(lines, prev_start, end)
                if (prev_level == "low" and complexity(lines[start:end])[1] == "low"
                        and combined_chars <= merge_limit):
                    merged[-1] = (prev_start, end)
                    continue
            merged.append((start, end))
        bounds = merged
        details = []

    for index, (start, end) in enumerate(bounds):
        score, level, metrics = complexity(lines[start:end])
        details.append({"id": index, "start": start + 1, "end": end,
                        "score": score, "level": level, **metrics})
    if persist and md_path and book_path:
        _save_plan(md_path, book_path, bounds, target, details)
    return bounds, target, details


def plan(lines, lo=6000, hi=38000, parts=12, target=None):
    """按字数切片，返回 ([(起始行下标, 结束行下标)], 目标字数)。

    行数不等于内容量：有的书每行 60 字，有的 180 字。
    按字数切才能保证每片的"材料量"一致。
    target 给定时照它切——续跑时用文件头记下的旧片长，保证切片不变。
    """
    total = sum(len(x) + 1 for x in lines)
    if target is None:
        if total <= 45000:          # 小书整本一片，别切成多片
            return [(0, len(lines))], total
        # 保留旧入口的固定分片口径，历史文件续跑不能改变片号。
        target = max(lo, min(hi, round(total / parts)))
    target = max(1, target)
    bounds, start, acc = [], 0, 0
    for i, ln in enumerate(lines):
        acc += len(ln) + 1
        if acc >= target:
            bounds.append((start, i + 1))
            start, acc = i + 1, 0
    if start < len(lines):
        bounds.append((start, len(lines)))
    return bounds, target


def plan_for(book_path, md_path=None, max_chars=None):
    """读一本书并给出切片，返回 (lines, bounds, 字/片)。

    切片方式优先沿用解说文件头里记下的：按行就按行、按字就按字。
    app / status / run_folder 都走这里，三处算出来的片数才对得上。
    """
    lines = read_lines(book_path)
    bounds, target, _ = adaptive_plan(
        lines, book_path=book_path, md_path=md_path,
        persist=False, max_chars=max_chars)
    return lines, bounds, target


_BLOCK = re.compile(r"<!-- chunk (\d+) -->\n?(.*?)(?=<!-- chunk \d+ -->|\Z)", re.S)


def read_progress(text, min_len=PROGRESS_MIN):
    """返回 {片号: 正文字数}，只算真正写成的那几片。

    断点续跑用它，而不是数 <!-- chunk --> 的个数：标记写了、正文空或
    写了一半被杀掉的片必须重跑，否则那片永远补不回来。
    同一个片号出现多次，取最长的一份。
    """
    out = {}
    for m in _BLOCK.finditer(text or ""):
        i = int(m.group(1))
        n = len(m.group(2).strip())
        if n >= min_len and n > out.get(i, 0):
            out[i] = n
    return out


def out_tokens(chars):
    """输出上限：大片 700，小片 600。

    小片不压缩输出，而是靠"片数多"来增加总细节；
    压输出会让短片变成干瘪的提纲。
    """
    return 700 if chars >= 20000 else 600


def src_fp(path):
    """源文件指纹：大小-修改时间。原文一改，旧片号就不可信了。"""
    import os
    st = os.stat(path)
    return f"{st.st_size}-{int(st.st_mtime)}"


def read_src(md_path):
    p = Path(md_path)
    if not p.exists():
        return None
    head = p.read_text(encoding="utf-8", errors="ignore")[:400]
    m = re.search(r"<!-- src: ([0-9-]+) -->", head)
    return m.group(1) if m else None


_CACHE = {}


def read_lines(path):
    """带缓存的读文件：按 (大小, 修改时间) 判定是否复用。

    主控、书单、批处理会反复读同一本书，缓存最近 4 本够用。
    """
    key = str(path)
    st = os.stat(key)
    sig = (st.st_size, int(st.st_mtime))
    hit = _CACHE.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    lines = _read_lines_raw(path)
    if len(_CACHE) >= 4:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = (sig, lines)
    return lines


def block_context(body, n=5):
    """从一个已完成片段取开头两句和结尾三句。"""
    body = re.sub(r"^\s*##.*?\n", "", (body or "").strip())
    sents = re.findall(r"[^。！？\n]{4,}[。！？]", body)
    if not sents:
        return body[-300:]
    head = sents[:2]
    tail = sents[-max(3, n - 2):]
    return "上一片开头：" + "".join(head) + "\n上一片结尾：" + "".join(tail)


def prev_tail(text, idx, n=5):
    """取最近已完成片段的开头和结尾，给模型做连续性参考。"""
    if idx <= 0:
        return ""
    blocks = []
    for candidate in range(idx - 1, -1, -1):
        m = re.search(rf"<!-- chunk {candidate} -->(.*?)(?=<!-- chunk \d+ -->|\Z)",
                      text, re.S)
        if m:
            blocks.append(m.group(1))
            break
    if not blocks:
        return ""
    return block_context(blocks[0], n)
