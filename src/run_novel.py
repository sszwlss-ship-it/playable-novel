# -*- coding: utf-8 -*-
"""整本小说：逐片精细解读，每片落盘 + 打印。

这里同时是"解说引擎"的公共模块：run_folder.py 从本文件导入
SYSTEM / USER_TPL / ask / call / check_output / write_chunk / one_line。

关键设计：
1. 每片脚本内部单独调模型，原文不进对话，对话里只有解读结果
2. 输出先过 check_output，不合格重试一次，避免把空片/残片写成"已完成"
3. 写盘后 fsync，进程被杀也不会留下半片
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

import bookinfo
import config
import metrics

def load_system(path=None):
    """读提示词正文。缺文件、缺 prompt 字段或空文件直接停，不兜底到另一套格式。

    以前这里内置了一份结构化提示词做兜底，而现用提示词是叙事格式。
    一旦文件缺失，程序会静默切换格式，连带 check_output 的校验规则也换一套，
    产物混杂却不报错——所以宁可直接停。

    同样地，模型档案缺少 prompt 字段时也直接停：以前缺字段会静默退到
    提示词/解说.txt，那是一份口径相反的旧版（器官级描写 vs 关系与交换），
    换错了也不报错。该文件现已改名为 _废弃_解说.txt，不再有任何代码路径加载它。
    """
    explicit = path is not None
    if path is None:
        profile = config.MODEL_PROFILES.get(config.ACTIVE_MODEL, {})
        name = profile.get("prompt")
        if name is None:
            raise SystemExit(
                f"模型档案 {config.ACTIVE_MODEL!r} 没有 prompt 字段。\n"
                f"在 src/config.py 的对应档案里加上 \"prompt\": \"解说_xxx.txt\"，"
                f"或用 --prompt 明确指定提示词文件。")
        path = config.PROMPTS / name
    path = Path(path)
    if not path.exists():
        hint = ("检查 --prompt 传入的路径是否正确。"
                if explicit else
                f"当前模型档案 {config.ACTIVE_MODEL} 对应这个文件，"
                f"检查 src/config.py 里的 prompt 字段，或把文件补回来。")
        raise SystemExit(f"提示词文件不存在：{path}\n{hint}")
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit(f"提示词文件是空的：{path}")
    return text


SYSTEM = load_system()

USER_TPL = "本片行号：第 {a}-{b} 行\n\n【本片原文】\n{chunk}"

NARRATIVE = "剧情进展" not in SYSTEM

BAN = ("展现了", "体现了", "凸显了", "反映了", "为后续埋下伏笔", "值得一提的是")
NARRATIVE_INFERENCE = (
    "这让", "这意味着", "这说明", "因此", "从单纯", "从陌生人变成",
    "从长辈与晚辈变成", "关系从", "开始谋划如何", "掌握了支配权",
    "占据了主动权", "关系更加稳固", "陷入了僵局", "产生了深刻的印象",
)


TEMPERATURE = 0.3
REQUEST_TIMEOUT = 1200
MAX_TOKENS = None


def apply_pipeline_settings():
    """每次任务启动时读取设置；运行中的任务沿用自己的参数快照。"""
    global TEMPERATURE, REQUEST_TIMEOUT, MAX_TOKENS
    import site_config
    pipe = site_config.effective_pipeline()
    problems = site_config.validate_pipeline(pipe)
    if problems:
        raise ValueError("生成参数无效：" + "；".join(problems))
    config.LEN_MIN = pipe["targetWordsMin"]
    config.LEN_MAX = pipe["targetWordsMax"]
    config.QUALITY_THRESHOLD = pipe["rewriteThreshold"]
    config.QUALITY_FLOOR = pipe["qualityFloor"]
    config.LEN_GATE = pipe["lengthGate"]
    config.ENFORCE_LENGTH_GATE = pipe["enforceLengthGate"]
    TEMPERATURE = pipe["temperature"]
    REQUEST_TIMEOUT = pipe["requestTimeoutSec"]
    MAX_TOKENS = pipe["maxTokens"]
    return pipe


def call(base, model, msgs, max_tokens=None, retries=3, timeout=None):
    max_tokens = max_tokens if max_tokens is not None else (MAX_TOKENS or 700)
    timeout = timeout if timeout is not None else REQUEST_TIMEOUT
    body = {"model": model, "messages": msgs, "max_tokens": max_tokens,
            "temperature": TEMPERATURE, "stream": False,
            "chat_template_kwargs": {"enable_thinking": False}}
    data = json.dumps(body).encode("utf-8")
    err = None
    t0 = time.time()
    for i in range(retries):
        try:
            req = urllib.request.Request(base, data=data,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8"))
            u = d.get("usage", {})
            return (d["choices"][0]["message"].get("content") or "").strip(), \
                   time.time() - t0, u.get("prompt_tokens", 0)
        except Exception as e:
            err = e
            if i < retries - 1:
                time.sleep(3 * (i + 1))
    raise RuntimeError(str(err))


def user_msg(a, b, chunk, extra="", prev=""):
    head = ("【上文衔接参考】\n"
            "只用于确认人物和前因，不要复述上一片，直接从本片新事件切入。\n"
            f"{prev}\n\n" if prev else "")
    m = head + USER_TPL.format(a=a, b=b, chunk=chunk)
    return m + ("\n\n" + extra if extra else "")


def ask(base, model, a, b, chunk, extra="", max_tokens=700, prev=""):
    """按「本片原文 + 行号」发一次请求。extra 用于不合格时补一句纠正。"""
    return call(base, model,
                [{"role": "system", "content": SYSTEM},
                 {"role": "user", "content": user_msg(a, b, chunk, extra, prev)}],
                max_tokens=max_tokens)


def check_context_budget(chunk, extra="", prev="", max_tokens=700):
    """发送前保守估算 token，避免服务端才报 context exceeded。

    中文按 1.5 token/字估算，并给 system、模板和重试留出余量；宁可提前暂停，
    也不截断原文后继续写错片。
    """
    profile = config.MODEL_PROFILES[config.ACTIVE_MODEL]
    limit = int(profile.get("context", 131072))
    chars = len(SYSTEM) + len(chunk) + len(extra) + len(prev) + 1200
    estimated = int(chars * 1.5) + max_tokens
    reserve = min(4096, max(1024, limit // 16))
    if estimated + reserve > limit:
        return False, (f"当前模型上下文预算不足：估算 {estimated + reserve:,} tokens，"
                       f"上限 {limit:,}；请切换大上下文模型或缩小切片")
    return True, ""


def check_output(txt, a, b):
    """写盘前的硬校验，返回 (是否合格, 原因)。

    只卡结构：太短、行号不对、没有「一句话」。风格问题交给 style_warnings，
    不然模型一用某个词就重跑，白烧 15 秒。
    """
    t = (txt or "").strip()
    if NARRATIVE:
        if len(t) < 140:
            return False, f"太短，只有 {len(t)} 字"
        if t.startswith(("好的", "以下是", "下面是", "本文将", "这段文本")):
            return False, "写了开场白"
        if len(t) >= 700 and t[-1] not in "。！？；：”’）》）.!?;:)]}":
            return False, "结尾疑似被截断"
        return True, ""
    if len(t) < 250:
        return False, f"太短，只有 {len(t)} 字"
    if not re.search(rf"第\s*{a}\s*-\s*{b}\s*行", t):
        return False, f"没写对行号（应为第 {a}-{b} 行）"
    if "一句话" not in t:
        return False, "缺「一句话」"
    return True, ""


def length_penalty(n):
    """长度偏离目标时的扣分，返回 (扣分, 原因)。

    阈值沿用旧项目结构化模式的口径：目标区间不扣，偏一档 8 分、两档 15 分、
    再远 25 分。25 分能把 92 分的正常输出压到重写线以下，但压不到拒收线，
    所以超长只会触发一次重写，不会让这一片失败。

    注意分档故意放得比较松（约 1.2 倍 / 1.45 倍）：实测 1031 片的正文长度
    中位数是 923 字，若按 450-700 严格执行，八成的片都要重写，机时翻倍。
    这里只回收明显失控的那部分。
    """
    lo, hi = config.LEN_MIN, config.LEN_MAX
    if lo <= n <= hi:
        return 0, ""
    why = f"正文长度 {n} 字（目标 {lo}-{hi}）"
    if lo * 0.7 <= n <= hi * 1.2:
        return 8, why
    if lo * 0.55 <= n <= hi * 1.45:
        return 15, why
    return 25, why


def quality_score(txt, a, b):
    """按结构、长度和重复情况给成品打分，不调用模型。

    返回 (0-100 分, 问题列表)。评分只决定是否进行一次质量重写，
    不决定这一片能不能落盘——能不能落盘由 check_output 管。
    """
    t = (txt or "").strip()
    if NARRATIVE:
        reasons = []
        if len(t) < 140:
            reasons.append(f"太短（{len(t)} 字）")
        if any(w in t for w in BAN):
            reasons.append("有评论腔禁用词")
        inference_hits = sum(t.count(w) for w in NARRATIVE_INFERENCE)
        if inference_hits:
            reasons.append(f"推断性句式 {inference_hits} 处")
        normalized = [re.sub(r"[，。！？；、\s]+", "", x)
                      for x in t.splitlines() if len(x.strip()) >= 16]
        duplicates = len(normalized) - len(set(normalized))
        if duplicates:
            reasons.append(f"重复句 {duplicates} 条")
        over_len, len_why = (length_penalty(len(re.sub(r"\s+", "", t)))
                             if config.LEN_GATE else (0, ""))
        if len_why:
            reasons.append(len_why)
        score = 92
        if len(t) < 140:
            score -= 45
        if any(w in t for w in BAN):
            score -= 10
        # 长度罚分与推断罚分取较大值而不是直接叠加，防止"超长且用了几个'因此'"
        # 的正常片子跌破拒收线。两者都是风格提示，不是结构性错误。
        inference_pen = min(35, inference_hits * 8)
        score -= max(inference_pen, over_len)
        score -= min(15, duplicates * 5)
        return max(0, score), reasons
    score = 100
    reasons = []

    hard_ok, hard_reason = check_output(t, a, b)
    if not hard_ok:
        score -= 40
        reasons.append(hard_reason)

    required = ("剧情进展", "关键人物", "伏笔", "一句话")
    missing = [label for label in required if label not in t]
    if missing:
        score -= 20 * len(missing)
        reasons.append("缺少" + "、".join(f"「{x}」" for x in missing))

    headings = set(re.findall(r"(?m)^\s*([1-4])[.、]", t))
    missing_headings = [str(i) for i in range(1, 5) if str(i) not in headings]
    if missing_headings:
        score -= 30 * len(missing_headings)
        reasons.append("缺少第" + "、".join(missing_headings) + "个主题")

    bullet_count = len(re.findall(r"(?m)^\s*-\s+", t))
    if bullet_count < 8:
        penalty = 20 if bullet_count < 4 else 10
        score -= penalty
        reasons.append(f"要点只有 {bullet_count} 条")

    over_len, len_why = length_penalty(len(re.sub(r"\s+", "", t)))
    if len_why:
        score -= over_len
        reasons.append(len_why)

    normalized = []
    for line in t.splitlines():
        line = re.sub(r"[*#\s]+", "", line)
        if len(line) >= 12:
            normalized.append(line)
    duplicates = len(normalized) - len(set(normalized))
    if duplicates:
        score -= min(15, duplicates * 3)
        reasons.append(f"重复句 {duplicates} 条")

    score = max(0, min(100, score))
    return score, reasons


def quality_retry_reason(score, reasons):
    """生成给模型看的质量重写要求。"""
    detail = "；".join(reasons) if reasons else "整体结构不够完整"
    if NARRATIVE:
        squeeze = ""
        if "正文长度" in detail:
            squeeze = (f"把正文压到 {config.LEN_MIN}—{config.LEN_MAX} 个汉字："
                       "合并次要事件，保留主线的动作、对话和直接结果，删掉重复解释，"
                       "不要写成逐条罗列。")
        return (f"这次输出质量评分为 {score}/100，存在：{detail}。"
                "请只根据本段正文重写，删除没有原文动作或对话支持的推断，"
                "不要复述上一片，不要加标题、行号、人物档案或总结性评价，"
                f"{squeeze}直接输出连续叙事正文。")
    return (f"这次输出质量评分为 {score}/100，存在：{detail}。"
            "请只重写当前片段，补齐四个主题、关键人物、伏笔和一句话，"
            "保留正确行号，避免重复复述原文。")


def truncation_retry_extra():
    """输出撞到 token 上限时的压缩重写要求。"""
    return ("上一次输出在句子中途被截断。请大幅压缩，只保留本片最重要的 4 个事件，"
            "每个事件只写动作和直接结果，删除环境、背景、心理、情色细节和重复解释；"
            "正文控制在 350—500 个汉字，分 3 段，最后必须是完整句子并以句号结束。只输出正文。")


def truncation_final_extra():
    """多次截断后的最短兜底，优先保证能落盘。"""
    return ("前两次输出仍然超长。现在只写本片的主线事件：最多 3 件事，每件一句，"
            "只保留人物、动作和结果；删除所有背景、形容词、亲密细节和关系总结。"
            "只输出 250—350 个汉字的 2—3 段正文，必须用完整句号收尾。")


def log_quality(book, ci, score, reasons, out=None):
    """记录每片最终质量分，便于定位勉强通过或反复失败的片段。"""
    detail = "；".join(reasons) if reasons else "通过"
    line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{book}\t"
            f"第 {ci + 1} 片\t{score}/100\t{detail}\n")
    project_log = (Path(out).parent / "质量.log"
                   if out is not None else config.project_log(book, "质量.log"))
    paths = [project_log,
             config.QUALITY_LOG, config.QUALITY_LOG_FALLBACK]
    for path in paths:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
            return
        except OSError:
            continue


def style_warnings(txt):
    """提示词里禁掉的空话，出现了只记录、不重跑。"""
    return [w for w in BAN if w in txt]


def output_tokens(chars):
    """叙事模式给更大的生成空间，避免长片在 token 上限处截断。"""
    base = bookinfo.out_tokens(chars)
    tokens = max(base, 1200) if NARRATIVE else base
    return MAX_TOKENS if MAX_TOKENS is not None else tokens


def write_chunk(out, ci, a, b, txt, chs):
    """追加一片并落盘。标记在前、正文在后，relations.py 靠这个顺序切分。"""
    block = (f"<!-- chunk {ci} -->\n## 第 {ci + 1} 片"
             f"（第 {a}-{b} 行{bookinfo.span(chs, a, b)}）\n\n{txt}\n\n")
    with open(out, "a", encoding="utf-8") as fh:
        fh.write(block)
        fh.flush()
        os.fsync(fh.fileno())


def one_line(t):
    """取"一句话："后的内容；找不到时取第一个完整句（以句末标点结尾的最短前缀）。

    之前的实现取最后一行的前 50 字，叙事提示词从不写"一句话："，导致看板里
    永远是文章结尾被硬截的半句话——既不是摘要也不是完整句子。
    """
    m = re.search(r"一句话[：:]\s*(.+)", t)
    if m:
        return m.group(1).strip().strip("*").strip()
    # 找第一个以句末标点结束的句子
    sentence_end = re.compile(r"[。！？!?…]+")
    for line in t.splitlines():
        line = line.strip()
        if not line:
            continue
        em = sentence_end.search(line)
        if em:
            return line[:em.end()].strip()
    # 实在没有标点，取第一行前 50 字
    ls = [x.strip() for x in t.splitlines() if x.strip()]
    return ls[0][:50] if ls else ""


def log_fail(book, ci, a, z, why, out=None):
    """把没写成的片记到本书的失败片.log。重跑时会自动重试这些片。"""
    path = Path(out).parent / "失败片.log" if out is not None else config.project_log(book, "失败片.log")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{book}\t第 {ci + 1} 片\t"
                    f"{a}-{z} 行\t{why}\n")
    except OSError:
        pass


def generate_chunk(base, model, a, b, chunk, coverage="", prev="", max_tokens=700):
    """生成一片并校验，不合格按需重写，最多三次。

    重试策略集中在这里，避免每个入口各写一套、慢慢走偏。
    返回 dict：txt / sec / retries / ok / why / score / reasons。
    """
    retries = 1
    txt, sec, _ = ask(base, model, a, b, chunk, extra=coverage,
                      max_tokens=max_tokens, prev=prev)
    ok, why = check_output(txt, a, b)
    score, reasons = quality_score(txt, a, b)

    # 长度只是报告项；除非显式开启闸门，否则不因字数重新采样。
    length_only = reasons and all("正文长度" in r for r in reasons)
    needs_retry = (not ok or score < config.QUALITY_THRESHOLD) and not (
        length_only and not config.ENFORCE_LENGTH_GATE)
    if needs_retry:
        retry_reason = why or quality_retry_reason(score, reasons)
        format_hint = ("只输出连续叙事正文，不要标题和行号。"
                       if NARRATIVE else
                       f"第一行必须是「剧情进展（第 {a}-{b} 行）」。")
        hint = truncation_retry_extra() if why == "结尾疑似被截断" else format_hint
        txt, sec2, _ = ask(base, model, a, b, chunk,
                           extra=f"{coverage}\n上一次输出不合格：{retry_reason}。{hint}",
                           max_tokens=max_tokens, prev=prev)
        retries += 1
        sec += sec2
        ok, why = check_output(txt, a, b)
        score, reasons = quality_score(txt, a, b)

        for extra, cap in ((truncation_retry_extra(), min(max_tokens, 650)),
                           (truncation_final_extra(), 500)):
            if ok or why != "结尾疑似被截断":
                break
            txt, sec_n, _ = ask(base, model, a, b, chunk,
                                extra=f"{coverage}\n{extra}",
                                max_tokens=cap, prev=prev)
            retries += 1
            sec += sec_n
            ok, why = check_output(txt, a, b)
            score, reasons = quality_score(txt, a, b)

    return {"txt": txt, "sec": sec, "retries": retries, "ok": ok,
            "why": why, "score": score, "reasons": reasons}


def main():
    global SYSTEM, NARRATIVE
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="小说 txt 路径")
    ap.add_argument("--out", help="解说路径，默认沿用已有稿或写入本书项目目录")
    ap.add_argument("--board", help="看板路径，默认放入本书项目目录")
    ap.add_argument("--chunk", type=int, default=0,
                    help="按行切片的片长（不是片号！），0=按书自适应")
    ap.add_argument("--only", type=int, default=0,
                    help="只跑第 N 片（1 基，与界面一致）；已写成的片会被跳过")
    ap.add_argument("--chunks", default="",
                    help="只跑这几片，逗号分隔，如 6,7,8（1 基）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--continue-on-fail", action="store_true",
                    help="单片失败不中断，跑完整本再汇总（入口脚本默认开启）")
    ap.add_argument("--no-length-gate", action="store_true",
                    help="关闭长度扣分，退回旧项目行为（只用于对照实验）")
    ap.add_argument("--base", default=config.BASE)
    ap.add_argument("--model", default=config.MODEL_NAME)
    ap.add_argument("--prompt", default="", help="使用指定提示词文件，不改全局模型配置")
    args = ap.parse_args()
    pipe = apply_pipeline_settings()
    if not pipe["stages"]["recap"]:
        raise SystemExit("解说阶段已关闭，请在设置页启用。")
    if args.no_length_gate:
        config.LEN_GATE = False
        print("长度闸门已关闭：长度不扣分、不触发重写")
    if args.prompt:
        SYSTEM = load_system(args.prompt)
        NARRATIVE = "剧情进展" not in SYSTEM
    book_stem = Path(args.input).stem
    explicit_out = args.out is not None
    args.out = Path(args.out) if explicit_out else config.out_path(book_stem)
    args.board = (Path(args.board) if args.board else
                  args.out.parent / "进度看板.md" if explicit_out else
                  config.project_board(book_stem))

    lines = bookinfo.read_lines(args.input)
    r = bookinfo.cjk_ratio(lines)
    if r < 0.2:
        print(f"文本读出来不像中文（汉字占比 {r:.0%}），可能是编码不支持，已中止。")
        sys.exit(1)
    profile = config.MODEL_PROFILES[config.ACTIVE_MODEL]
    spec = bookinfo.marker_spec(args.out)
    if args.chunk and spec and spec[0] == "chars":
        # 已经有按字切片的文件，忽略 --chunk，否则边界换算法会让片号整体错位。
        print(f"已有按字切片文件（chunk_chars: {spec[1]}），忽略 --chunk，继续用原口径。")
        args.chunk = 0
    if args.chunk:
        # 显式指定按行切片：调试与历史文件兼容用，不产生切片计划。
        bounds = bookinfo.slice_lines(lines, args.chunk)
        mode, tgt = "lines", args.chunk
    else:
        # 与旧项目 run_folder 同一条路径：按字数切，复杂度高的片再对半拆。
        # 已有文件会先读 plan.json / 文件头标记，保证续跑片号不变。
        # 先把输出目录建好：adaptive_plan(persist=True) 要往本片目录写 plan.json，
        # 目录不存在会静默退到 计划/，下次续跑的片号来源就换了地方。
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        bounds, tgt, _ = bookinfo.adaptive_plan(
            lines, book_path=args.input, md_path=args.out,
            persist=not (spec and spec[0] == "lines"),
            max_chars=profile.get("max_chunk_chars"))
        mode = spec[0] if spec else "chars"
    total = len(bounds)
    chs = bookinfo.parse(lines)
    print(f"切片 {mode}，片长 {tgt}，共 {total} 片")

    done = set()
    if os.path.exists(args.out):
        with open(args.out, encoding="utf-8") as f:
            done = set(bookinfo.read_progress(f.read()))
        done = {i for i in done if i < total}
        fp_old = bookinfo.read_src(args.out)
        fp_now = bookinfo.src_fp(args.input)
        if fp_old and done and fp_old != fp_now:
            print("原文已改动，旧片号不再可靠。本次停止，请先处理已有解说文件。")
            return 1
    else:
        out_dir = os.path.dirname(args.out)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        head = "# 逐片剧情记录\n\n"
        if mode == "lines":
            head += f"<!-- chunk_size: {tgt} -->\n\n"
        else:
            head += f"<!-- chunk_chars: {tgt} -->\n\n"
            head += "<!-- chunk_plan: adaptive-v1 -->\n\n"
        head += f"<!-- src: {bookinfo.src_fp(args.input)} -->\n\n"
        args.out.write_text(head, encoding="utf-8")
    if not os.path.exists(args.board):
        board_dir = os.path.dirname(args.board)
        if board_dir:
            os.makedirs(board_dir, exist_ok=True)
        args.board.write_text(
            "# 进度看板\n\n| 片 | 行范围 | 一句话 |\n|---|---|---|\n", encoding="utf-8")

    todo = [i for i in range(total) if i not in done]
    if args.only or args.chunks:
        # 明确点名要跑的片。只接受"还没写成"的片：write_chunk 是追加写，
        # 重跑已完成的片会在 md 里插第二份，read_progress 取最长的那份，
        # 结果是旧内容被静默保留、新内容永远读不到。所以这里直接拒绝。
        sel = ([args.only - 1] if args.only else
               sorted({int(x) - 1 for x in args.chunks.split(",") if x.strip()}))
        bad = [i for i in sel if not 0 <= i < total]
        if bad:
            print(f"片号超出范围（本书共 {total} 片）："
                  + "、".join(str(i + 1) for i in bad))
            return 1
        skip = [i for i in sel if i in done]
        if skip:
            print("这些片已经写成，重跑会写重，已跳过："
                  + "、".join(f"第 {i + 1} 片" for i in skip))
        todo = [i for i in sel if i not in done]
        if not todo:
            print(f"[RECAP_PLAN] {total} 0", flush=True)
            print("要跑的片都已存在，没有需要重做的。"
                  "要整片重写请先手工删掉该片章节再跑。")
            return
    if args.limit:
        todo = todo[:args.limit]

    print(f"[RECAP_PLAN] {total} {len(todo)}", flush=True)
    print(f"全书 {len(lines)} 行 / {total} 片，已完成 {len(done)}，本次 {len(todo)} 片")
    if not todo:
        print("全部已完成")
        return

    written = 0
    failed = 0
    last_tail = bookinfo.prev_tail(args.out.read_text(encoding="utf-8", errors="ignore"), todo[0]) if (todo and todo[0] > 0 and args.out.exists()) else ""
    for i in todo:
        s0, e0 = bounds[i]
        a, b = s0 + 1, e0
        chunk = "\n".join(lines[s0:e0])
        mt = output_tokens(len(chunk))
        coverage = bookinfo.chapter_hint(lines[a - 1:b])
        budget_ok, budget_why = check_context_budget(
            chunk, coverage, last_tail, mt)
        if not budget_ok:
            print(f"第 {i + 1} 片暂停：{budget_why}", flush=True)
            failed += 1
            print(f"[CHUNK_FAIL] {i + 1}", flush=True)
            break
        retries = 0
        print(f"[CHUNK_START] {i + 1} {a}-{b}", flush=True)
        t0 = time.time()
        try:
            r = generate_chunk(args.base, args.model, a, b, chunk,
                               coverage=coverage, prev=last_tail, max_tokens=mt)
        except Exception as e:
            why = f"调用失败：{e}"
            log_fail(book_stem, i, a, b, why, out=args.out)
            metrics.append(args.out, book=book_stem, chunk=i,
                           start_line=a, end_line=b, input_chars=len(chunk),
                           output_chars=0, elapsed=time.time() - t0, score=0,
                           retries=0, status="failed", reason=why,
                           model=config.ACTIVE_MODEL, prompt=metrics.prompt_id(SYSTEM))
            failed += 1
            print(f"[CHUNK_FAIL] {i + 1}", flush=True)
            print(f"\n第 {i + 1} 片调用失败：{e}", flush=True)
            if not args.continue_on_fail:
                print("本书暂停，重跑会从这里继续（加 --continue-on-fail 可跳过失败片）")
                break
            print("已记入失败片.log，继续下一片", flush=True)
            continue

        txt, sec, retries = r["txt"], r["sec"], r["retries"]
        ok, why, score, reasons = r["ok"], r["why"], r["score"], r["reasons"]
        # 拒收只看结构（空片、截断、格式错）和极低分；长度超标只扣分，不拒收，
        # 否则一片写长了就会把整本书卡住。
        if not ok or score < config.QUALITY_FLOOR:
            why = why or quality_retry_reason(score, reasons)
            log_quality(book_stem, i, score, reasons, out=args.out)
            log_fail(book_stem, i, a, b, f"质量 {score}/100：{why}", out=args.out)
            metrics.append(args.out, book=book_stem, chunk=i,
                           start_line=a, end_line=b, input_chars=len(chunk),
                           output_chars=len(txt or ""), elapsed=sec, score=score,
                           retries=retries, status="failed", reason=why,
                           model=config.ACTIVE_MODEL, prompt=metrics.prompt_id(SYSTEM))
            failed += 1
            print(f"[CHUNK_FAIL] {i + 1}", flush=True)
            print(f"\n第 {i + 1} 片不合格（{why}）", flush=True)
            if not args.continue_on_fail:
                print("本书暂停，重跑会从这里继续（加 --continue-on-fail 可跳过失败片）")
                break
            print("已记入失败片.log，继续下一片", flush=True)
            continue
        log_quality(book_stem, i, score, reasons, out=args.out)
        metrics.append(args.out, book=book_stem, chunk=i,
                       start_line=a, end_line=b, input_chars=len(chunk),
                       output_chars=len(txt), elapsed=sec, score=score,
                       retries=max(0, retries - 1), model=config.ACTIVE_MODEL,
                       prompt=metrics.prompt_id(SYSTEM))
        if score < config.QUALITY_THRESHOLD and reasons:
            print(f"  提示：质量分 {score}，{'；'.join(reasons)}（已写入，不再重写）", flush=True)
        for w in style_warnings(txt):
            print(f"  提示：出现了禁用词「{w}」", flush=True)

        write_chunk(args.out, i, a, b, txt, chs)
        print(f"[CHUNK_DONE] {i + 1} {score}", flush=True)
        last_tail = bookinfo.block_context(txt)
        written += 1
        with open(args.board, "a", encoding="utf-8") as f:
            f.write(f"| {i + 1} | {a}-{b} | {one_line(txt)} |\n")

        print("\n" + "-" * 60)
        print(f"第 {i + 1} 片 · 第 {a}-{b} 行 · 读完 {b - a + 1} 行 · {sec:.0f}s")
        print("-" * 60)
        print(txt)
        print(f"（已写入 {os.path.basename(args.out)}，全书进度 "
              f"{len(done) + written}/{total}）", flush=True)

    print("\n" + "=" * 60)
    print(f"本批完成。全书进度 {len(done) + written}/{total}"
          + (f"，失败 {failed} 片" if failed else ""))
    if failed:
        print(f"失败清单：{config.project_log(book_stem, '失败片.log')}")
        print("重跑同一本书会自动重试这些片。")
    print(f"产物：{args.out}")
    metrics.write_report(args.out, total, book_stem)
    return 2 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
