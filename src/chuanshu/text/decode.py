"""02_处理管线.md §1.8 & §2.1：全编码探测链（含 UTF-8/BOM/GB18030/GBK/Big5/UTF-16）、中文占比校验与 0 基切句器."""

from __future__ import annotations

import re
from typing import Any

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
ENCODINGS_CHAIN = ("utf-8-sig", "utf-8", "gb18030", "gbk", "big5")
COMMON_HAN = frozenset("的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会可主发年动同工也能下过子说产种面而方后多定行学法所民得经十三之进着等部度家电力里如水化高自二理起小物现实加量都两体制机当使点从业本去把性好应开它合还因由其些然前外天政四日那社义事平形相全表间样与关各重新线内数正心反你明看原又么利比或但质气第向道命此变条只没结解问意建月公无系军很情者最立代想已通并提直题党程展五果料象员革位入常文总次品式活设及管特件长求老头基资边流路级少图山统接知较将组见计别她手角期根论运农指几九区强放决西被干做必战先回则任取据处队南给色光门即保治北造百规热领七海口东导器压志世金增争济阶油思术极交受联什认六共权收证改清己美再采转更单风切打白教速花带安场身车例真务具万每目至达走积示议声报斗完类八离华名确才科张信马节话米整空元况今集温传土许步群广石记需段研界拉林律叫且究观越织装影算低持音众书布复容儿须际商非验连断深难近矿千周委素技备半办青省列习响约支般史感劳便团往酸历市克何除消构府称太准精值号率族维划选标写存候毛亲快效斯院查江型眼王按格养易置派层片始却专状育厂京识适属圆包火住调满县局照参红细引听该铁价严")


def _common_han_ratio(text: str) -> float:
    non_ws = [ch for ch in text if not ch.isspace()]
    if not non_ws:
        return 0.0
    return sum(1 for ch in non_ws if ch in COMMON_HAN) / len(non_ws)


def _detect_utf16_encoding(raw: bytes) -> str | None:
    """识别 UTF-16 字节流：BOM 直判；无 BOM 时看奇偶位 NUL 密度，或解码后是否像自然中文/西文而非随机伪汉字."""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return "utf-16"
    sample = raw[:8192]
    if len(sample) >= 8 and b"\x00" in sample:
        half = len(sample) // 2
        even_zero = sum(1 for i in range(0, half * 2, 2) if sample[i] == 0)
        odd_zero = sum(1 for i in range(1, half * 2, 2) if sample[i] == 0)
        if half and odd_zero / half > 0.25 and even_zero / half < 0.10:
            return "utf-16-le"
        if half and even_zero / half > 0.25 and odd_zero / half < 0.10:
            return "utf-16-be"
    # 罕见场景：纯中文无 BOM UTF-16 没有 \x00。必须先排除「常规编码已能解出正常中文」的情况，
    # 再要求 UTF-16 候选的常用汉字占比足够高（随机字节解出的伪汉字通常不足 3%，正常中文约 30%~60%），
    # 避免把 UTF-8/GBK 正常中文错判成 UTF-16，也避免把纯 ASCII 的 "hello" 解成「敨汬」这类伪汉字。
    if len(raw) >= 8:
        for plain_enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                plain = raw.decode(plain_enc)
            except (UnicodeDecodeError, LookupError):
                continue
            probe_plain = plain[:4000]
            _, cjk_plain = _cjk_ratio_of(probe_plain)
            if cjk_plain >= 0.25 and _common_han_ratio(probe_plain) >= 0.12:
                return None
        for enc in ("utf-16-le", "utf-16-be"):
            try:
                cand = raw.decode(enc)
            except UnicodeDecodeError:
                continue
            probe = cand[:4000]
            if "\ufffd" in probe:
                continue
            _, cjk = _cjk_ratio_of(probe)
            if cjk >= 0.25 and _common_han_ratio(probe) >= 0.18:
                return enc
    return None
ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff\x00-\x08\x0b\x0c\x0e-\x1f]")
SENTENCE_RE = re.compile(r"[^。！？!?]+(?:[。！？!?][”’」』\"')）]*|$)")
CHAPTER_HEAD_QUICK_RE = re.compile(
    r"^\s*(?:第[零一二三四五六七八九十百千万两0-9]+[章回节卷集部篇幕]|卷[零一二三四五六七八九十百千万两0-9]+|Chapter\s+\d+\b|楔子|序章|引子|尾声|番外)",
    re.IGNORECASE,
)


class IntakeGateError(ValueError):
    def __init__(self, slug: str, title: str, user_hint: str, status: int = 400) -> None:
        super().__init__(title)
        self.slug = slug
        self.title = title
        self.user_hint = user_hint
        self.status = status


def _cjk_ratio_of(text: str) -> tuple[int, float]:
    non_ws = [ch for ch in text if not ch.isspace()]
    if not non_ws:
        return 0, 0.0
    cjk_count = sum(1 for ch in non_ws if "\u4e00" <= ch <= "\u9fff")
    return len(non_ws), cjk_count / len(non_ws)


def decode_novel_bytes_traced(raw: bytes, filename: str = "") -> tuple[str, str, dict[str, Any]]:
    """按多编码链智能探测最优解码（防止 GB18030 吞掉 UTF-16/Big5 伪码导致乱码），并返回探测轨迹供落库追溯."""
    if len(filename) > 250:
        raise IntakeGateError("filename_too_long", "文件名过长", "请将文件名缩短到 250 字以内再导入")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise IntakeGateError("file_too_large", "文件超过 50MB 上限", "请将超大合集拆分为单部 TXT 后再导入", status=413)

    tried: set[str] = set()
    best_decoded: str | None = None
    best_enc = "utf-8"
    best_ratio = -1.0
    trace: dict[str, Any] = {"rules": [], "tried": []}

    # UTF-16 必须先按字节结构判定，绝不能让 gb18030 / 伪汉字 CJK 占比抢先误判（会把 ASCII 的 "hello" 变成「敨汬」）。
    utf16_enc = _detect_utf16_encoding(raw)
    if utf16_enc:
        try:
            cand = raw.decode(utf16_enc)
        except (UnicodeDecodeError, LookupError):
            cand = ""
        if cand:
            best_decoded = ZERO_WIDTH_RE.sub("", cand).replace("\r\n", "\n").replace("\r", "\n")
            best_enc = utf16_enc
            tried.add("utf-16")
            trace["rules"].append(f"utf16_probe:{utf16_enc}")

    if best_decoded is None:
        for enc in (*ENCODINGS_CHAIN,):
            if enc in tried:
                continue
            tried.add(enc)
            try:
                cand = raw.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
            cleaned_cand = ZERO_WIDTH_RE.sub("", cand).replace("\r\n", "\n").replace("\r", "\n")
            _, ratio = _cjk_ratio_of(cleaned_cand[:12000])
            if enc in ("utf-8-sig", "utf-8") and ratio >= 0.25:
                best_decoded = cleaned_cand
                best_enc = enc
                best_ratio = ratio
                trace["rules"].append(f"utf8_cjk_ratio>={ratio:.2f}")
                break
            if ratio > best_ratio:
                best_decoded = cleaned_cand
                best_enc = enc
                best_ratio = ratio
                trace["rules"] = [f"chain_best:{enc}:cjk_ratio={ratio:.2f}"]
                if enc in ("gb18030", "gbk") and ratio >= 0.45:
                    break

    if best_decoded is None:
        # 容错：若文件只有少量尾部损坏字节，尝试 utf-8 / gb18030 ignore 兜底并检查中文占比
        for fallback_enc in ("utf-8", "gb18030"):
            decoded = raw.decode(fallback_enc, errors="surrogateescape")
            invalid = re.findall(r"[\udc80-\udcff]", decoded)
            cand = re.sub(r"[\udc80-\udcff]", "", decoded)
            cand = ZERO_WIDTH_RE.sub("", cand).replace("\r\n", "\n").replace("\r", "\n")
            _, ratio = _cjk_ratio_of(cand[:12000])
            if ratio >= 0.45:
                best_decoded = cand
                best_enc = fallback_enc
                trace["rules"] = [f"ignore_fallback:{fallback_enc}:cjk_ratio={ratio:.2f}"]
                trace["undecodable_bytes"] = len(invalid)
                break

    if best_decoded is None:
        raise IntakeGateError("decode_failed", "无法识别文本编码", "请将文件另存为 UTF-8 或 GB18030 编码的纯文本 TXT")

    non_ws_len, cjk_ratio = _cjk_ratio_of(best_decoded)
    if non_ws_len < 1000:
        raise IntakeGateError("too_short", "正文字数不足 1000 字", "站点下载说明或空文件已自动跳过，请选择完整小说 TXT")

    if cjk_ratio < 0.30:
        raise IntakeGateError("not_chinese_novel", "不是中文小说文本", "中文字符占比低于 30%，仅支持导入中文小说稿件")

    trace["chosen"] = best_enc
    trace["candidates"] = sorted(tried)
    trace["cjk_ratio"] = round(cjk_ratio, 4)
    trace["common_han_ratio"] = round(_common_han_ratio(best_decoded[:12000]), 4)
    trace["non_ws_len"] = non_ws_len
    return best_decoded, best_enc, trace


def decode_novel_bytes(raw: bytes, filename: str = "") -> tuple[str, str]:
    """兼容入口：只返回解码文本与命中编码."""
    text, enc, _ = decode_novel_bytes_traced(raw, filename)
    return text, enc


def build_chunk_sentences(lines: list[str], line_start: int, line_end: int) -> list[dict[str, Any]]:
    """02 §1.8：按清洗稿 line_start..line_end 重建确定性 0 基句子数组 sentences[0..N-1].

    返回: [{"sent_idx": 0, "line_no": 12, "text": "..."}]
    """
    sentences: list[dict[str, Any]] = []
    upper = min(len(lines) - 1, int(line_end))
    for line_no in range(max(0, int(line_start)), upper + 1):
        raw_line = lines[line_no].strip()
        if not raw_line:
            continue
        if len(raw_line) <= 48 and CHAPTER_HEAD_QUICK_RE.match(raw_line):
            continue
        for match in SENTENCE_RE.finditer(raw_line):
            seg = match.group(0).strip()
            if not seg:
                continue
            if len(seg) <= 600:
                sentences.append({"sent_idx": len(sentences), "line_no": line_no, "text": seg})
            else:
                for offset in range(0, len(seg), 600):
                    part = seg[offset : offset + 600].strip()
                    if part:
                        sentences.append({"sent_idx": len(sentences), "line_no": line_no, "text": part})
    return sentences
