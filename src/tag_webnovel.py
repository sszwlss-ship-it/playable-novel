#!/usr/bin/env python3
"""
小说自动打标（分层抽样 + 本地大模型多维标签）

来源：外部工具包 tag_webnovel.py，2026-12-03 并入本仓。
改动只有四处，抽样与断点逻辑保持原样：
1. 默认路径改走 config：输入 输入/，词表 配置/taxonomy.json，结果 标签/。
2. 新增 --backend llama，直接对本仓的 llama-server（config.SERVER）说话。
3. 结构化输出加回退：json_schema → json_object → 纯文本解析，
   因为 llama-server 各版本对 response_format 的支持不一致。
4. CSV 列由词表动态生成：在 taxonomy.json 里加维度，表格自动多一列，不用改代码。

核心特性（沿用原工具）：
- 词表与代码完全解耦，改 taxonomy.json 即改提示词与解码约束。
- 零强制第三方依赖；装有 jieba 时自动启用高频词扫描。
- 自动识别 UTF-8 / UTF-16 / GB18030；无章节标题的书走字节偏移兜底。
- 两步分流：先锁频道与视角，再按频道裁剪题材候选池。
- 支持单本、整目录批量与 JSONL 断点续跑。

用法示例：
  # 自检：只抽样、不调模型
  python src/tag_webnovel.py --dry-run

  # 用本仓的 llama-server 给 输入/ 里所有书打标
  python src/tag_webnovel.py --backend llama

  # 只打一本
  python src/tag_webnovel.py 输入/醒世姻缘传.txt --backend llama

  # 用 Ollama
  python src/tag_webnovel.py 输入 --backend ollama --model qwen2.5:14b
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import config

# 本仓默认位置：输入、词表、结果都从 config 推，业务代码里不写死盘符。
DEFAULT_INPUT = config.ROOT
DEFAULT_TAXONOMY = config.PROJECT_DIR / "配置" / "taxonomy.json"
DEFAULT_OUT_DIR = config.TAGS_DIR
DEFAULT_OUTPUT = DEFAULT_OUT_DIR / "打标结果明细.jsonl"
DEFAULT_CSV = DEFAULT_OUT_DIR / "打标结果汇总.csv"

# 可选加载 jieba：若本地已安装则提取全书高频词，未安装则自动退回纯标准库统计
try:
    import jieba.analyse as _jieba_analyse  # type: ignore
    HAS_JIEBA = True
except ImportError:
    HAS_JIEBA = False


# 匹配主流中文网文章节标题（如“第一章 陨落的天才”、“第1024章 飞升仙界（大结局）”、“Chapter 12”）
CHAPTER_HEADER_RE = re.compile(
    r"^[ \t\u3000]*(?:正文[ \t\u3000]*)?"
    r"(?:第[零一二三四五六七八九十百千万亿两0-9]+[章节回卷集部篇]|(?:Chapter|CHAPTER)[ \t]+[0-9]+)"
    r"[^\r\n]{0,55}$",
    re.MULTILINE,
)

# 盗版站点常见头尾广告行过滤
AD_NOISE_RE = re.compile(
    r"^[ \t]*(?:={3,}|\*{3,}|-{4,}|本书由.+整理|更多免费txt.+|请记住本站域名.+|手机阅读访问.+)[ \t]*$",
    re.MULTILINE | re.IGNORECASE,
)

# 跨地图 / 飞升跃迁特征词（用于辅助 10MB 长篇换地图识别）
WORLD_HOP_KEYWORDS = (
    "飞升", "上界", "仙界", "神界", "圣界", "星空", "宇宙", "域外", "位面", "主神空间", "新世界"
)

# 完本特征词
COMPLETION_KEYWORDS = ("全书完", "大结局", "完本感言", "新书已发", "终章")


@dataclass
class Chapter:
    index: int
    title: str
    content: str


@dataclass
class NovelFeaturePack:
    file_name: str
    book_title: str
    encoding: str
    file_size_mb: float
    total_chars: int
    chapter_count: int
    split_mode: str
    local_signals: dict[str, Any]
    router_excerpt: str
    full_sampled_prompt_text: str


# ============================================================================
# 模块一：编码自动识别与 10MB 网文极速清洗切章
# ============================================================================

def read_novel_text(file_path: Path) -> tuple[str, str, float]:
    """极速读取大体积 TXT 并自动判定 UTF-8 / UTF-16 / GB18030 编码。"""
    raw = file_path.read_bytes()
    size_mb = round(len(raw) / (1024 * 1024), 2)

    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace"), "utf-8-sig", size_mb
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace"), "utf-16", size_mb

    # CPython 底层 UTF-8 解码遇到首个非法字节即毫秒级中断，无多字节截断误判风险
    try:
        text = raw.decode("utf-8")
        return text, "utf-8", size_mb
    except UnicodeDecodeError:
        # gb18030 完整向下兼容 gb2312 与 gbk，同时支持网文常见古风生僻字
        text = raw.decode("gb18030", errors="replace")
        return text, "gb18030", size_mb


def clean_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = AD_NOISE_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def infer_book_title(file_path: Path, prologue: str) -> str:
    stem = re.sub(r"[\[【(（].*?[\]】)）]|精校版|校对版|全本|完结|作者[:：].*$", "", file_path.stem).strip()
    stem = stem.strip("《》<>「」『』 ").strip()
    m = re.search(r"《([^》]{1,30})》", prologue[:600])
    if m and (not stem or stem.isdigit()):
        return m.group(1).strip()
    return stem or file_path.stem


def split_chapters(text: str) -> tuple[str, list[Chapter]]:
    """切分前言/简介与正文章节列表；过滤正文内误匹配的伪标题。"""
    matches = list(CHAPTER_HEADER_RE.finditer(text))
    if len(matches) < 15:
        return text[:2000].strip(), []

    prologue = text[: matches[0].start()].strip()
    chapters: list[Chapter] = []
    for idx, match in enumerate(matches):
        title = re.sub(r"\s+", " ", match.group(0)).strip()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        # 过滤目录页空标题连排（正文不足 60 字的视为目录索引行而非真实章节）
        if len(body) < 60:
            continue
        chapters.append(Chapter(index=len(chapters) + 1, title=title, content=body))

    if len(chapters) < 15:
        return text[:2000].strip(), []
    return prologue, chapters


# ============================================================================
# 模块二：全书零 Token 本地统计雷达 + 分层抽样打包
# ============================================================================

def analyze_fulltext_signals(
    text: str, chapters: list[Chapter]
) -> dict[str, Any]:
    """毫秒级扫描 10MB 全文，提取人称视角比例、完本标志、地图跃迁词频与高频专名。"""
    sample_head = text[:120_000]
    # 剔除双引号内台词后再统计叙述主语，避免角色对话中的“我”干扰第一人称判断
    narration_only = re.sub(r"[“\"「『][^”\"」』]{0,200}[”\"」』]", "", sample_head)
    cnt_i = narration_only.count("我")
    cnt_he_she = narration_only.count("他") + narration_only.count("她")
    pov_ratio = round(cnt_i / max(1, cnt_i + cnt_he_she), 3)
    pov_hint = "疑似第一人称（叙述段‘我’占比高）" if pov_ratio >= 0.42 else "疑似第三人称"

    mid_point = len(text) // 2
    early_text, late_text = text[:mid_point], text[mid_point:]
    hop_hits = {
        kw: {"前50%频次": early_text.count(kw), "后50%频次": late_text.count(kw)}
        for kw in WORLD_HOP_KEYWORDS
        if late_text.count(kw) >= 8 and late_text.count(kw) > early_text.count(kw) * 1.5
    }

    tail_window = text[-8000:]
    tail_titles = " ".join(c.title for c in chapters[-5:]) if chapters else ""
    is_completed_hint = any(k in tail_window or k in tail_titles for k in COMPLETION_KEYWORDS)

    signals: dict[str, Any] = {
        "narration_first_person_ratio": pov_ratio,
        "pov_statistical_hint": pov_hint,
        "completion_marker_detected": is_completed_hint,
        "late_stage_world_hop_keywords": hop_hits,
    }

    if HAS_JIEBA:
        # 抽样全书 20 个均匀切片提取 TF-IDF 高频专名/设定词，控制耗时在 0.3 秒以内
        stride = max(1, len(text) // 20)
        even_slices = "\n".join(text[i : i + 4000] for i in range(0, len(text), stride))
        top_keywords = _jieba_analyse.extract_tags(even_slices, topK=25, allowPOS=("nr", "ns", "nt", "nz", "n"))
        signals["top_tfidf_terms"] = top_keywords

    return signals


def build_toc_digest(chapters: list[Chapter], max_titles: int = 120) -> str:
    """对上千章目录做首尾保真 + 中段等距采样，保留完整升级与换地图脉络。"""
    total = len(chapters)
    if total <= max_titles:
        picked = chapters
    else:
        head_n = 35
        tail_n = 20
        mid_budget = max(10, max_titles - head_n - tail_n)
        mid_pool = chapters[head_n : total - tail_n]
        step = max(1, len(mid_pool) // mid_budget)
        picked_mid = mid_pool[::step][:mid_budget]
        picked = chapters[:head_n] + picked_mid + chapters[total - tail_n :]

    return "\n".join(f"[{c.index}/{total}] {c.title}" for c in picked)


def extract_feature_pack(file_path: Path, max_chars: int = 28_000) -> NovelFeaturePack:
    """将 10MB 网文按黄金比例浓缩为指定字数预算的结构化特征包。"""
    raw_text, encoding, size_mb = read_novel_text(file_path)
    text = clean_text(raw_text)
    total_chars = len(text)
    prologue, chapters = split_chapters(text)
    book_title = infer_book_title(file_path, prologue)
    signals = analyze_fulltext_signals(text, chapters)

    # 按总预算分配各段采样配额
    synopsis_budget = min(1500, int(max_chars * 0.05))
    toc_budget = min(4500, int(max_chars * 0.16))
    opening_budget = int(max_chars * 0.45)
    mid_each_budget = int(max_chars * 0.06)  # 25%, 50%, 75% 三处共 18%
    ending_budget = int(max_chars * 0.16)

    if chapters:
        split_mode = "regex_chapters"
        synopsis = prologue[:synopsis_budget] if prologue else "（无独立前言简介）"
        toc_digest = build_toc_digest(chapters)[:toc_budget]

        # 黄金开篇：连续取前若干章直至达到 opening_budget
        opening_chunks: list[str] = []
        used = 0
        for ch in chapters[:30]:
            piece = f"【{ch.title}】\n{ch.content}"
            if used + len(piece) > opening_budget and opening_chunks:
                remaining = opening_budget - used
                if remaining > 400:
                    opening_chunks.append(piece[:remaining] + "……[本章截断]")
                break
            opening_chunks.append(piece)
            used += len(piece)
        opening_text = "\n\n".join(opening_chunks)

        # 中段 25% / 50% / 75% 锚点抽样
        mid_chunks: list[str] = []
        n_ch = len(chapters)
        for pct_label, ratio in (("25%进度", 0.25), ("50%进度", 0.50), ("75%进度", 0.75)):
            idx = min(n_ch - 1, max(0, int(n_ch * ratio)))
            ch = chapters[idx]
            snippet = ch.content[:mid_each_budget]
            mid_chunks.append(f"--- {pct_label}（第{ch.index}/{n_ch}章 {ch.title}）---\n{snippet}")
        mid_text = "\n\n".join(mid_chunks)

        # 结尾收官抽样（倒数最多 5 章，优先保留最后 1 章末尾以确认 CP 与完本状态）
        tail_chapters = chapters[-5:]
        tail_joined = "\n\n".join(f"【{c.title}】\n{c.content}" for c in tail_chapters)
        ending_text = tail_joined[-ending_budget:] if len(tail_joined) > ending_budget else tail_joined
    else:
        split_mode = "byte_offset_fallback"
        synopsis = text[:synopsis_budget]
        toc_digest = "（未检测到规范章节标题，启用全文等距偏移切片模式）"
        opening_text = text[:opening_budget]
        mid_chunks = []
        for pct_label, ratio in (("25%进度", 0.25), ("50%进度", 0.50), ("75%进度", 0.75)):
            pos = int(total_chars * ratio)
            mid_chunks.append(f"--- {pct_label}切片 ---\n{text[pos : pos + mid_each_budget]}")
        mid_text = "\n\n".join(mid_chunks)
        ending_text = text[-ending_budget:]

    router_excerpt = (
        f"书名：《{book_title}》\n"
        f"全书字数：{total_chars:,} 字 | 章节数：{len(chapters) or '无章节标题'}\n"
        f"本地统计信号：{json.dumps(signals, ensure_ascii=False)}\n"
        f"【前言简介】\n{synopsis}\n\n"
        f"【目录抽样（前部与尾部）】\n{toc_digest[:1500]}\n\n"
        f"【开篇试读】\n{opening_text[:3800]}"
    )

    full_sampled = (
        f"================ 书籍基础元数据 ================\n"
        f"书名：《{book_title}》\n"
        f"文件大小：{size_mb} MB ({encoding}) | 总字数：{total_chars:,} 字 | 识别章节数：{len(chapters)}\n"
        f"全书本地扫描统计：{json.dumps(signals, ensure_ascii=False)}\n\n"
        f"================ 1. 前言与简介 ================\n{synopsis}\n\n"
        f"================ 2. 全书章节目录脉络 ================\n{toc_digest}\n\n"
        f"================ 3. 黄金开篇正文抽样 ================\n{opening_text}\n\n"
        f"================ 4. 中后段 25%/50%/75% 进度切片 ================\n{mid_text}\n\n"
        f"================ 5. 结局收尾章节抽样 ================\n{ending_text}"
    )

    return NovelFeaturePack(
        file_name=file_path.name,
        book_title=book_title,
        encoding=encoding,
        file_size_mb=size_mb,
        total_chars=total_chars,
        chapter_count=len(chapters),
        split_mode=split_mode,
        local_signals=signals,
        router_excerpt=router_excerpt,
        full_sampled_prompt_text=full_sampled,
    )


# ============================================================================
# 模块三：读取外部 taxonomy.json，动态构建 JSON Schema 与同步提示词
# ============================================================================

def load_taxonomy(taxonomy_path: Path) -> dict[str, Any]:
    if not taxonomy_path.exists():
        raise FileNotFoundError(f"未找到词表配置文件: {taxonomy_path}")
    data = json.loads(taxonomy_path.read_text(encoding="utf-8"))
    if "dimensions" not in data or not isinstance(data["dimensions"], dict):
        raise ValueError("taxonomy.json 格式错误：缺少顶层 'dimensions' 字典字段。")
    return data


def _active_options(options: list[str], disabled: list[str]) -> list[str]:
    disabled_set = set(disabled or [])
    opts = [o for o in options if o not in disabled_set]
    if not opts:
        raise ValueError("某维度的所有候选词均被禁用，请检查 taxonomy.json。")
    return opts


def build_stage1_router_schema(taxonomy: dict[str, Any]) -> dict[str, Any]:
    """第一阶段轻量路由 Schema：仅锁定频道与叙事视角。"""
    dims = taxonomy["dimensions"]
    ch_cfg = dims["channel"]
    pov_cfg = dims["narrative_pov"]
    ch_opts = _active_options(ch_cfg["options"], ch_cfg.get("disabled_options", []))
    pov_opts = _active_options(pov_cfg["options"], pov_cfg.get("disabled_options", []))
    return {
        "type": "object",
        "properties": {
            "channel": {"type": "string", "enum": ch_opts},
            "narrative_pov": {"type": "string", "enum": pov_opts},
        },
        "required": ["channel", "narrative_pov"],
        "additionalProperties": False,
    }


def build_dynamic_schema_and_guide(
    taxonomy: dict[str, Any], locked_channel: str | None = None
) -> tuple[dict[str, Any], str]:
    """
    核心解耦引擎：从外部 taxonomy.json 同时编译出：
    1) 供 Ollama / vLLM 解码层硬锁定的 JSON Schema 字典
    2) 供 System Prompt 阅读的维度判别规则与易混词注释（保证 100% 同步）
    """
    dims = taxonomy["dimensions"]
    props: dict[str, Any] = {
        "evidence_summary": {
            "type": "string",
            "description": "120字以内简述开篇设定、金手指机制、目录地图跨度与结局伴侣归宿，作为后续标签依据",
        }
    }
    guide_lines: list[str] = []

    for key, cfg in dims.items():
        label = cfg.get("label", key)
        dtype = cfg["type"]
        disabled = cfg.get("disabled_options", [])
        rule_hint = cfg.get("rule_hint", "")

        if key == "channel" and locked_channel:
            props[key] = {"type": "string", "enum": [locked_channel]}
            guide_lines.append(f"- 【{label} ({key})】[已锁定为：{locked_channel}]")
            continue

        if dtype == "single_select":
            opts = _active_options(cfg["options"], disabled)
            props[key] = {"type": "string", "enum": opts}
            guide_lines.append(
                f"- 【{label} ({key})】[单选必选1项] 候选：{' / '.join(opts)}。规则：{rule_hint}"
            )
        elif dtype == "boolean":
            props[key] = {"type": "boolean"}
            guide_lines.append(f"- 【{label} ({key})】[布尔值 true/false] 规则：{rule_hint}")
        elif dtype == "single_select_routed":
            pools: dict[str, list[str]] = cfg["pools"]
            if locked_channel and locked_channel in pools:
                raw_opts = pools[locked_channel]
            else:
                raw_opts = [item for sub in pools.values() for item in sub]
            # 去重且保序
            dedup_opts = list(dict.fromkeys(raw_opts))
            opts = _active_options(dedup_opts, disabled)
            props[key] = {"type": "string", "enum": opts}
            guide_lines.append(
                f"- 【{label} ({key})】[单选必选1项] 候选：{' / '.join(opts)}。规则：{rule_hint}"
            )
        elif dtype == "multi_select":
            opts = _active_options(cfg["options"], disabled)
            min_i = int(cfg.get("min_items", 0))
            max_i = int(cfg.get("max_items", 3))
            props[key] = {
                "type": "array",
                "items": {"type": "string", "enum": opts},
                "minItems": min_i,
                "maxItems": max_i,
                "uniqueItems": True,
            }
            line = (
                f"- 【{label} ({key})】[多选，限选 {min_i}~{max_i} 项] "
                f"候选：{' / '.join(opts)}。规则：{rule_hint}"
            )
            hints_map: dict[str, str] = cfg.get("disambiguation_hints", {})
            active_hints = [f"{k}（{v}）" for k, v in hints_map.items() if k in opts]
            if active_hints:
                line += " 易混辨析：" + "；".join(active_hints)
            guide_lines.append(line)
        else:
            raise ValueError(f"未知的维度类型 '{dtype}'（字段: {key}）")

    schema = {
        "type": "object",
        "properties": props,
        "required": list(props.keys()),
        "additionalProperties": False,
    }
    return schema, "\n".join(guide_lines)


# ============================================================================
# 模块四：本地大模型客户端（兼容 Ollama 原生接口与 vLLM / OpenAI 兼容接口）
# ============================================================================

def _http_post_json(url: str, payload: dict[str, Any], api_key: str = "", timeout: int = 180) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        url=url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_json_object(text: str) -> dict[str, Any]:
    """从模型回复里取 JSON。结构化输出正常时 text 就是 JSON。"""
    s = (text or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s).strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        return json.loads(s[i:j + 1])
    raise ValueError("回复里没有 JSON 对象：" + s[:120])


def _openai_compatible_call(
    url: str,
    model: str,
    messages: list[dict[str, str]],
    json_schema: dict[str, Any],
    api_key: str,
    timeout: int,
) -> dict[str, Any]:
    """llama-server / vLLM / LM Studio 共用的 /v1/chat/completions。

    结构化输出按三级回退，因为各家对 response_format 的支持不一致：
    json_schema（最严格）→ json_object（只要 JSON）→ 纯文本 + 本地解析。
    """
    base_payload = {"model": model, "messages": messages, "temperature": 0.0,
                    "max_tokens": 2048}
    schema_payload = dict(base_payload, response_format={
        "type": "json_schema",
        "json_schema": {"name": "novel_tags", "strict": True, "schema": json_schema},
    })
    try:
        data = _http_post_json(url, schema_payload, api_key=api_key, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code not in (400, 422):
            raise
        # 有些 llama-server 版本认 guided_json，不认 response_format。
        try:
            data = _http_post_json(
                url, dict(base_payload, guided_json=json_schema),
                api_key=api_key, timeout=timeout)
        except urllib.error.HTTPError as exc2:
            if exc2.code not in (400, 422):
                raise
            try:
                data = _http_post_json(
                    url, dict(base_payload, response_format={"type": "json_object"}),
                    api_key=api_key, timeout=timeout)
            except urllib.error.HTTPError as exc3:
                if exc3.code not in (400, 422):
                    raise
                data = _http_post_json(url, base_payload, api_key=api_key, timeout=timeout)

    content = data["choices"][0]["message"].get("content") or ""
    # 推理模型可能带 <think> 前缀，剥掉后再解析
    content = re.sub(r"^<think>.*?</think>\s*", "", content, flags=re.DOTALL)
    return _extract_json_object(content)


def call_local_llm_structured(
    backend: str,
    api_base: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    json_schema: dict[str, Any],
    num_ctx: int = 32768,
    api_key: str = "EMPTY",
    timeout: int = 240,
) -> dict[str, Any]:
    """调用本地推理服务，返回符合 json_schema 的字典。"""
    base = api_base.rstrip("/")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    if backend == "ollama":
        url = f"{base}/api/chat"
        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "format": json_schema,
            "options": {
                "temperature": 0.0,
                "num_ctx": num_ctx,
                "num_predict": 2048,
            },
        }
        data = _http_post_json(url, payload, timeout=timeout)
        return _extract_json_object(data["message"]["content"])

    if backend in ("vllm", "openai", "llama"):
        return _openai_compatible_call(
            f"{base}/v1/chat/completions", model, messages,
            json_schema, api_key, timeout)

    raise ValueError(f"不支持的 backend 类型: {backend}")


def validate_and_clean_result(
    raw_result: dict[str, Any], schema: dict[str, Any]
) -> dict[str, Any]:
    """二次本地校验：确保数组去重、截取长度上限，彻底防止任何脏标签入库。"""
    cleaned: dict[str, Any] = {}
    props = schema["properties"]
    for key, rule in props.items():
        val = raw_result.get(key)
        if rule["type"] == "array" and isinstance(val, list):
            allowed = set(rule["items"]["enum"])
            deduped = [x for x in dict.fromkeys(val) if x in allowed]
            max_i = rule.get("maxItems", len(deduped))
            cleaned[key] = deduped[:max_i]
        else:
            cleaned[key] = val
    return cleaned


# ============================================================================
# 模块五：端到端单书打标与文件夹批量断点续跑调度
# ============================================================================

def work_prior(title: str, taxonomy: dict[str, Any]) -> dict[str, str]:
    """只匹配词表明确登记的原著全名；尊重用户屏蔽的候选项。"""
    if title.strip("《》 ") not in taxonomy.get("classical_titles", []):
        return {}
    dims = taxonomy["dimensions"]
    channel = "严肃文学与纯文学"
    if channel not in _active_options(dims["channel"]["options"], dims["channel"].get("disabled_options", [])):
        return {}
    prior = {"channel": channel}
    genre = dims["primary_genre"]
    if "古典名著" in _active_options(genre["pools"].get(channel, []), genre.get("disabled_options", [])):
        prior["primary_genre"] = "古典名著"
    return prior


def tag_single_novel(
    novel_path: Path,
    taxonomy: dict[str, Any],
    backend: str,
    api_base: str,
    model: str,
    max_chars: int = 28_000,
    num_ctx: int = 32768,
    two_stage: bool = True,
    api_key: str = "EMPTY",
) -> dict[str, Any]:
    t0 = time.time()
    pack = extract_feature_pack(novel_path, max_chars=max_chars)
    prior = work_prior(pack.book_title, taxonomy)

    locked_channel: str | None = None
    locked_pov: str | None = None

    if two_stage and "channel" in taxonomy["dimensions"]:
        router_schema = build_stage1_router_schema(taxonomy)
        if prior:
            router_schema["properties"]["channel"]["enum"] = [prior["channel"]]
        router_sys = (
            "你是资深小说编辑。请根据书名、简介、目录与开篇试读，准确判断本书所属的频道基底与叙事视角，只输出合法 JSON。"
            + "\n频道规则：" + taxonomy["dimensions"]["channel"].get("rule_hint", "")
            + "\n视角规则：" + taxonomy["dimensions"]["narrative_pov"].get("rule_hint", "")
        )
        stage1_res = call_local_llm_structured(
            backend=backend,
            api_base=api_base,
            model=model,
            system_prompt=router_sys,
            user_prompt=pack.router_excerpt,
            json_schema=router_schema,
            num_ctx=min(num_ctx, 16384),
            api_key=api_key,
        )
        locked_channel = prior.get("channel") or stage1_res.get("channel")
        locked_pov = stage1_res.get("narrative_pov")

    full_schema, dim_guide = build_dynamic_schema_and_guide(
        taxonomy, locked_channel=prior.get("channel") or locked_channel
    )
    if "primary_genre" in prior:
        full_schema["properties"]["primary_genre"]["enum"] = [prior["primary_genre"]]
        dim_guide += "\n已核对原著书名：一级核心题材固定为古典名著，其余标签仍须依据正文。"
    system_prompt = (
        "你是一位有十年经验的中文小说编辑与书库数据架构师。\n"
        "请阅读下方经过分层抽样的作品特征包（含元数据统计、前言简介、全书目录脉络、开篇、中段切片与结局收尾），"
        "严格遵循以下各维度定义与候选池完成结构化打标，禁止编造候选池以外的标签。\n"
        "候选池同时包含网络文学与严肃文学的维度：先判断本书属于哪一类，再只填写适配该类的维度，"
        "不适用的维度按该维度规则里给出的“不适用/无外挂”等兜底选项填写。\n\n"
        f"{dim_guide}\n\n"
        "请先在 evidence_summary 中用精炼中文写明判断依据，再给出所有维度标签，直接输出 JSON 对象。"
    )

    raw_tags = call_local_llm_structured(
        backend=backend,
        api_base=api_base,
        model=model,
        system_prompt=system_prompt,
        user_prompt=pack.full_sampled_prompt_text,
        json_schema=full_schema,
        num_ctx=num_ctx,
        api_key=api_key,
    )
    if locked_pov and "narrative_pov" in raw_tags and not raw_tags.get("narrative_pov"):
        raw_tags["narrative_pov"] = locked_pov

    raw_tags.update(prior)
    verified_tags = validate_and_clean_result(raw_tags, full_schema)
    elapsed = round(time.time() - t0, 2)

    return {
        "file_name": pack.file_name,
        "book_title": pack.book_title,
        "schema_version": taxonomy.get("schema_version", "unknown"),
        "model": model,
        "model_profile": config.ACTIVE_MODEL,
        "meta": {
            "file_size_mb": pack.file_size_mb,
            "encoding": pack.encoding,
            "total_chars": pack.total_chars,
            "chapter_count": pack.chapter_count,
            "split_mode": pack.split_mode,
            "sampled_chars": len(pack.full_sampled_prompt_text),
            "elapsed_sec": elapsed,
        },
        "tags": verified_tags,
    }



import csv

META_COLUMNS = [
    ("evidence_summary", "打标依据摘要"),
    ("file_size_mb", "文件大小(MB)"),
    ("total_chars", "总字数"),
    ("chapter_count", "章节数"),
]


def csv_columns(taxonomy: dict[str, Any]) -> list[tuple[str, str]]:
    """表格列由词表决定：taxonomy.json 里加一个维度，CSV 自动多一列。

    这样才是真正的「改 JSON 不用改代码」。列顺序 = 词表里的顺序。
    """
    cols = [("file_name", "文件名"), ("book_title", "书名")]
    for key, cfg in taxonomy.get("dimensions", {}).items():
        cols.append((key, cfg.get("label", key)))
    cols.extend(META_COLUMNS)
    return cols


def append_record_to_csv(
    csv_path: Path, record: dict[str, Any], taxonomy: dict[str, Any]
) -> None:
    """导出带 UTF-8 BOM 的 CSV 表格，方便 Windows Excel 直接双击打开不乱码。"""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0
    columns = csv_columns(taxonomy)
    tags = record.get("tags", {})
    meta = record.get("meta", {})
    row: dict[str, Any] = {}
    for key, col_name in columns:
        if key in ("file_name", "book_title"):
            val = record.get(key, "")
        elif key in meta:
            val = meta.get(key, "")
        else:
            val = tags.get(key, "")
        if isinstance(val, list):
            val = " | ".join(str(x) for x in val)
        elif isinstance(val, bool):
            val = "是" if val else "否"
        row[col_name] = val

    with csv_path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[col for _, col in columns])
        if write_header:
            writer.writeheader()
        writer.writerow(row)


def collect_txt_files(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    if target.is_dir():
        return sorted(p for p in target.rglob("*.txt") if p.is_file())
    raise FileNotFoundError(f"输入路径不存在: {target}")


def load_processed_filenames(output_path: Path) -> set[str]:
    done: set[str] = set()
    if not output_path.exists():
        return done
    with output_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                if "file_name" in rec and "tags" in rec:
                    done.add(rec["file_name"])
            except json.JSONDecodeError:
                continue
    return done


def main() -> int:
    parser = argparse.ArgumentParser(
        description="读取外部 taxonomy.json 并对 10MB 级网文 TXT 执行分层抽样与本地大模型多维打标"
    )
    parser.add_argument(
        "input_path",
        nargs="?",
        type=Path,
        default=DEFAULT_INPUT,
        help="单本 .txt 或文件夹（默认扫描 输入/）",
    )
    parser.add_argument(
        "--taxonomy",
        type=Path,
        default=DEFAULT_TAXONOMY,
        help="外部词表 JSON（默认 配置/taxonomy.json）",
    )
    parser.add_argument(
        "--backend",
        choices=["llama", "ollama", "vllm", "openai"],
        default="ollama",
        help="推理后端：llama=本仓 llama-server，ollama，或 vllm/openai 兼容端点",
    )
    parser.add_argument(
        "--api-base",
        type=str,
        default="",
        help="服务地址（llama 默认 config.SERVER，ollama 默认 11434，vllm 默认 8000）",
    )
    parser.add_argument(
        "--model",
        type=str,
        default="",
        help="模型名（llama 默认 config.MODEL_NAME，ollama 默认 qwen2.5:14b）",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=28000,
        help="单本书浓缩抽样总字数上限（默认 28000 字，适配 32K 显存上下文）",
    )
    parser.add_argument(
        "--num-ctx",
        type=int,
        default=32768,
        help="Ollama 上下文窗口大小 num_ctx（默认 32768）",
    )
    parser.add_argument(
        "--single-stage",
        action="store_true",
        help="关闭两步频道分流，改为单次推理输出全部维度（适合 32B 及以上较强本地模型）",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="输出 JSONL 明细（默认 标签/打标结果明细.jsonl，支持断点续跑）",
    )
    parser.add_argument(
        "--csv-output",
        type=Path,
        default=DEFAULT_CSV,
        help="同步输出 CSV（默认 标签/打标结果汇总.csv）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅执行本地 10MB 切章抽样并预览动态生成的 JSON Schema，不请求大模型",
    )
    parser.add_argument("--force", action="store_true", help="重新打标，追加最新记录覆盖旧结果")
    args = parser.parse_args()

    taxonomy = load_taxonomy(args.taxonomy)
    files = collect_txt_files(args.input_path)
    if not files:
        print(f"未在 {args.input_path} 下找到 .txt 文件。", file=sys.stderr)
        return 1

    if args.backend == "llama":
        api_base = args.api_base or config.SERVER
        model = args.model or config.MODEL_NAME
    elif args.backend == "ollama":
        api_base = args.api_base or "http://127.0.0.1:11434"
        model = args.model or "qwen2.5:14b"
    else:
        api_base = args.api_base or "http://127.0.0.1:8000"
        model = args.model or "local"

    if args.dry_run:
        pack = extract_feature_pack(files[0], max_chars=args.max_chars)
        schema, guide = build_dynamic_schema_and_guide(taxonomy, locked_channel=None)
        preview = {
            "book_title": pack.book_title,
            "encoding": pack.encoding,
            "file_size_mb": pack.file_size_mb,
            "total_chars": pack.total_chars,
            "chapter_count": pack.chapter_count,
            "split_mode": pack.split_mode,
            "sampled_chars": len(pack.full_sampled_prompt_text),
            "compression_ratio": f"{round(len(pack.full_sampled_prompt_text) / max(1, pack.total_chars) * 100, 2)}%",
            "local_signals": pack.local_signals,
            "dynamic_schema_field_count": len(schema["properties"]),
            "sample_prompt_guide_lines": guide.splitlines()[:4],
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    already_done = load_processed_filenames(args.output) if args.output and not args.force else set()

    for idx, fpath in enumerate(files, 1):
        if fpath.name in already_done:
            print(f"[{idx}/{len(files)}] 跳过已处理文件: {fpath.name}", file=sys.stderr)
            continue

        print(f"[{idx}/{len(files)}] 正在抽样并打标: {fpath.name} ...", file=sys.stderr)
        try:
            record = tag_single_novel(
                novel_path=fpath,
                taxonomy=taxonomy,
                backend=args.backend,
                api_base=api_base,
                model=model,
                max_chars=args.max_chars,
                num_ctx=args.num_ctx,
                two_stage=not args.single_stage,
            )
        except Exception as exc:
            print(f"[{idx}/{len(files)}] 处理失败 {fpath.name}: {exc}", file=sys.stderr)
            if len(files) == 1:
                return 2
            continue

        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("a", encoding="utf-8") as out_f:
                out_f.write(json.dumps(record, ensure_ascii=False) + "\n")
        if args.csv_output:
            append_record_to_csv(args.csv_output, record, taxonomy)
        print(
            f"  -> 完成《{record['book_title']}》({record['meta']['elapsed_sec']}s) | "
            f"主分类: {record['tags'].get('channel')}-{record['tags'].get('primary_genre')} | "
            f"已写入 {args.csv_output.name}",
            file=sys.stderr,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
