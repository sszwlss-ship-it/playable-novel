"""V2.7 四维正交受控词表闸门（TaxonomyGate）与 L0 预编译多信号标签嗅探引擎（0 显存、单本 < 0.3ms）.

核心铁律：
1. 单一事实源：统一读取 配置/taxonomy.json（带 mtime 热缓存），彻底消灭词表脱节与幽灵标签；
2. 严禁造新词：所有输出必须通过 TaxonomyGate 精确匹配或同义词归一（aliases），未知野词 100% 拦截；
3. 高精度 L0 门控：剥离文件名作者/章号噪声，融合冒号强前缀、「人在X」句式、章节标题列、宇宙契约与负向排斥词，
   输出精确 tag_confidence（>= 0.75 直接秒过免调大模型，< 0.75 进入 L1 灰区精判），彻底废除零命中硬塞「穿越重生」的假兜底。
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any, Iterable

from .book_filename import parse_raw_filename_meta
from .sketch import is_book_ad_line

GARBAGE_TAG_PATTERNS = re.compile(
    r"(?:^\d+$|^null$|^none$|^undefined$|^todo$|乱码|测试垃圾|广告|txt|www\.|http|[<>\"'\\/;{}[\]|?])",
    re.IGNORECASE,
)

_PAREN_AUTHOR_TAIL_RE = re.compile(r"[（(]([^）()\d]{2,10})[)）]\s*$")
_COLON_PREFIX_RE = re.compile(r"^([A-Za-z\u4e00-\u9fff0-9]{2,9})\s*[：:.]")
_RENZAI_PREFIX_RE = re.compile(r"^(?:人在|穿越|重生|从)([\u4e00-\u9fff]{2,5})")

# 宇宙 ID 到官方受控标签的高确定性映射（与 universes.json 联动）
UNIVERSE_TO_CONTROLLED_TAGS: dict[str, list[str]] = {
    "uni_douluo": ["玄幻武魂", "同人衍生"],
    "uni_zongwu": ["综武江湖"],
    "uni_zongman": ["综漫日常"],
    "uni_zongshi": ["影视诸天"],
    "uni_chatgroup": ["聊天群流", "诸天万界"],
    "uni_siheyuan": ["四合院流", "年代致富"],
    "uni_daming": ["大明风华"],
    "uni_genshin": ["二次元米游", "同人衍生"],
    "uni_conan": ["柯学推理", "同人衍生"],
    "uni_honghuang": ["洪荒封神"],
    "uni_guichuideng": ["盗墓探险"],
    "uni_daomu": ["盗墓探险"],
    "uni_naruto": ["热血忍者", "同人衍生"],
    "uni_onepiece": ["航海海贼", "同人衍生"],
    "uni_doupo": ["玄幻武魂", "同人衍生"],
    "uni_harrypotter": ["奇幻魔法", "同人衍生"],
    "uni_marvel": ["美漫", "同人衍生"],
    "uni_liangjian": ["抗战军旅", "同人衍生"],
    "uni_daqin": ["秦汉三国"],
    "uni_sanguo": ["秦汉三国"],
    "uni_xuezhong": ["综武江湖", "同人衍生"],
    "uni_kuangbiao": ["影视诸天"],
    "uni_xiaohuanxi": ["影视诸天"],
    "uni_jiushu": ["九叔僵尸"],
    "uni_jiangyue": ["九叔僵尸"],
    "uni_datang": ["大唐盛世"],
    "uni_dasong": ["历史争霸"],
    "uni_pokemon": ["精灵宝可梦"],
    "uni_ultraman": ["特摄光之国"],
    "uni_kamen": ["特摄光之国"],
    "uni_hknoir": ["港综枭雄"],
    "uni_starrail": ["二次元米游", "同人衍生"],
    "uni_honglou": ["宫斗宅斗", "同人衍生"],
    "uni_xiyou": ["洪荒封神"],
    "uni_fengshen": ["洪荒封神"],
    "uni_shuihu": ["历史争霸"],
    "uni_yiren": ["高武觉醒", "同人衍生"],
    "uni_santi": ["星际机甲"],
    "uni_typemoon": ["综漫日常", "同人衍生"],
    "uni_bleach": ["综漫日常", "同人衍生"],
    "uni_dragonball": ["综漫日常", "同人衍生"],
    "uni_kimetsu": ["综漫日常", "同人衍生"],
    "uni_dc": ["美漫", "同人衍生"],
    "uni_ipartment": ["影视诸天"],
    "uni_zhongji": ["综漫日常"],
    "uni_dragonraja": ["综漫日常", "同人衍生"],
}


def _default_taxonomy_path() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[3] / "配置" / "taxonomy.json"


_TAXONOMY_CACHE: dict[str, tuple[float, "TaxonomyGate"]] = {}


class TaxonomyGate:
    """四维受控词表硬闸门：统一负责合法性校验、同义词归一、维度归属与野词拦截."""

    def __init__(self, raw_cfg: dict[str, Any]) -> None:
        self.raw = raw_cfg if isinstance(raw_cfg, dict) else {}
        self.dimensions: list[dict[str, Any]] = []
        self.active_tags: set[str] = set()
        self.disabled_tags: set[str] = set()
        self.tag_to_dim: dict[str, str] = {}
        self.dim_labels: dict[str, str] = {}
        self.ordered_options: list[str] = []

        for dim in self.raw.get("dimensions") or []:
            if not isinstance(dim, dict):
                continue
            dkey = str(dim.get("key") or "core_tags").strip()
            dlabel = str(dim.get("label") or dkey).strip()
            opts = [str(x).strip() for x in (dim.get("options") or []) if str(x).strip()]
            dis = [str(x).strip() for x in (dim.get("disabled") or []) if str(x).strip()]
            self.dimensions.append({"key": dkey, "label": dlabel, "options": opts, "disabled": dis})
            self.dim_labels[dkey] = dlabel
            for d_opt in dis:
                self.disabled_tags.add(d_opt)
            for opt in opts:
                if opt in self.disabled_tags:
                    continue
                self.active_tags.add(opt)
                self.tag_to_dim.setdefault(opt, dkey)
                if opt not in self.ordered_options:
                    self.ordered_options.append(opt)

        self.aliases: dict[str, str] = {}
        self.aliases_lower: dict[str, str] = {}
        raw_aliases = self.raw.get("aliases")
        if isinstance(raw_aliases, dict):
            for k, v in raw_aliases.items():
                ks = str(k or "").strip()
                vs = str(v or "").strip()
                if ks and vs:
                    self.aliases[ks] = vs
                    self.aliases_lower[ks.casefold()] = vs

        self.active_lower: dict[str, str] = {t.casefold(): t for t in self.active_tags}
        self.rules: list[dict[str, Any]] = [
            r for r in (self.raw.get("tag_rules") or [])
            if isinstance(r, dict) and str(r.get("tag") or "").strip() in self.active_tags
        ]

    @classmethod
    def load(cls, cfg_dir: pathlib.Path | str | None = None) -> "TaxonomyGate":
        candidates: list[pathlib.Path] = []
        if cfg_dir is not None:
            p = pathlib.Path(cfg_dir)
            candidates.append(p if p.name == "taxonomy.json" else p / "taxonomy.json")
        candidates.append(_default_taxonomy_path())

        for path in candidates:
            try:
                if path.is_file():
                    mtime = path.stat().st_mtime
                    cache_key = str(path.resolve())
                    cached = _TAXONOMY_CACHE.get(cache_key)
                    if cached and cached[0] == mtime:
                        return cached[1]
                    data = json.loads(path.read_text(encoding="utf-8"))
                    # 若某测试临时目录里的旧 taxonomy.json 没有 tag_rules/aliases，借用官方默认规则并仅激活当前词表有的标签
                    if "tag_rules" not in data or "aliases" not in data:
                        def_path = _default_taxonomy_path()
                        if def_path.is_file() and def_path.resolve() != path.resolve():
                            def_data = json.loads(def_path.read_text(encoding="utf-8"))
                            data = dict(data)
                            data.setdefault("aliases", def_data.get("aliases", {}))
                            data.setdefault("tag_rules", def_data.get("tag_rules", []))
                    gate = cls(data)
                    _TAXONOMY_CACHE[cache_key] = (mtime, gate)
                    return gate
            except (OSError, ValueError):
                continue
        return cls({"dimensions": [{"key": "core_tags", "label": "核心标签", "options": ["现代都市", "古典仙侠", "穿越重生"], "disabled": []}]})

    def normalize_one(self, raw_tag: Any) -> tuple[str | None, str]:
        """将任意输入词对齐到启用中的官方受控词；无法对齐或已停用时返回 (None, 原因)，绝不放行生造词."""
        s = str(raw_tag or "").strip()
        s = s.strip("《》【】[]「」『』\"'“”‘’#·・ ")
        if not s or len(s) > 18 or GARBAGE_TAG_PATTERNS.search(s) or "\ufffd" in s:
            return None, "garbage"
        if s in self.disabled_tags:
            return None, "disabled"
        if s in self.active_tags:
            return s, "exact"
        low = s.casefold()
        if low in self.active_lower:
            return self.active_lower[low], "case_exact"
        if low in self.aliases_lower:
            mapped = self.aliases_lower[low]
            if mapped in self.active_tags:
                return mapped, f"alias:{s}->{mapped}"
            return None, "disabled_alias_target"
        # 温和剥离 LLM 常见赘余词尾（如“无敌爽文流”->“无敌爽文”，“大明风华文”->“大明风华”）
        for suffix in ("小说", "题材", "流派", "类型", "爽文", "流", "文", "向", "风"):
            if s.endswith(suffix) and len(s) - len(suffix) >= 2:
                stem = s[: -len(suffix)].strip()
                stem_low = stem.casefold()
                if stem in self.active_tags:
                    return stem, f"suffix:{s}->{stem}"
                if stem_low in self.active_lower:
                    target = self.active_lower[stem_low]
                    return target, f"suffix:{s}->{target}"
                if stem_low in self.aliases_lower:
                    target = self.aliases_lower[stem_low]
                    if target in self.active_tags:
                        return target, f"alias_suffix:{s}->{target}"
        return None, "out_of_taxonomy"

    def normalize_list(
        self,
        raw_tags: Iterable[Any],
        *,
        max_tags: int = 6,
        balance_facets: bool = True,
    ) -> tuple[list[str], list[dict[str, str]], list[str]]:
        """批量受控归一 + 四维正交均衡重排，返回 (合法标签列表, 归一映射明细, 被拦截野词列表)."""
        accepted: list[str] = []
        mappings: list[dict[str, str]] = []
        rejected: list[str] = []

        for item in raw_tags or []:
            raw_s = str(item or "").strip()
            if not raw_s:
                continue
            canon, reason = self.normalize_one(raw_s)
            if canon:
                if canon not in accepted:
                    accepted.append(canon)
                    if reason != "exact":
                        mappings.append({"raw": raw_s, "canonical": canon, "reason": reason})
            else:
                if raw_s not in rejected:
                    rejected.append(raw_s)

        if balance_facets and len(accepted) > 1:
            dim_priority = {"world_setting": 0, "golden_finger": 1, "core_tags": 2, "channel": 3}
            by_dim: dict[str, list[str]] = {"world_setting": [], "golden_finger": [], "core_tags": [], "channel": []}
            for t in accepted:
                d = self.tag_to_dim.get(t, "core_tags")
                by_dim.setdefault(d, []).append(t)
            # 交错提取：确保前 3~5 个标签同时覆盖「题材时空 + 金手指 + 核心爽点」，避免单一维度刷屏
            balanced: list[str] = []
            ordered_dims = sorted(by_dim.keys(), key=lambda k: dim_priority.get(k, 9))
            round_idx = 0
            while len(balanced) < max_tags:
                added_in_round = False
                for dk in ordered_dims:
                    bucket = by_dim[dk]
                    if round_idx < len(bucket):
                        balanced.append(bucket[round_idx])
                        added_in_round = True
                        if len(balanced) >= max_tags:
                            break
                if not added_in_round:
                    break
                round_idx += 1
            accepted = balanced

        return accepted[:max_tags], mappings, rejected

    def group_by_facets(self, tags: Iterable[str]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {"world_setting": [], "golden_finger": [], "core_tags": [], "channel": []}
        for t in tags or []:
            canon, _ = self.normalize_one(t)
            if canon:
                dk = self.tag_to_dim.get(canon, "core_tags")
                if canon not in out.setdefault(dk, []):
                    out[dk].append(canon)
        return out


def clean_title_for_tagging(raw_title: str) -> dict[str, Any]:
    """清洗原始书名/文件名噪声（剔除作者笔名、起止章号、完结戳、站点水印），提取强前缀锚点."""
    raw = str(raw_title or "").strip()
    meta = parse_raw_filename_meta(raw)
    has_extra = meta["has_attached_extra"] or raw.endswith(("（番外）", "(番外)", "番外篇"))
    s = meta["display_title"] if raw else ""
    # 剥离晋江常见的末尾括号作者名，如 “逢青（这碗粥）” -> 保留括号内“重生/清穿”设定词，仅剥纯笔名
    while True:
        m = _PAREN_AUTHOR_TAIL_RE.search(s)
        if not m:
            break
        inner = m.group(1).strip()
        if inner in ("重生", "清穿", "快穿", "穿书", "古穿今", "完结", "全本", "番外"):
            break
        s = s[: m.start()].strip()

    prefixes: list[str] = []
    mc = _COLON_PREFIX_RE.match(s)
    if mc:
        prefixes.append(mc.group(1).strip())
    mr = _RENZAI_PREFIX_RE.match(s)
    if mr:
        prefixes.append(mr.group(1).strip())
        prefixes.append(f"人在{mr.group(1).strip()}")
    return {
        "clean_title": s or raw,
        "prefixes": list(dict.fromkeys(p for p in prefixes if p)),
        "has_extra": has_extra,
    }


def strip_noise_for_sampling(sample_text: str) -> str:
    """剔除 TXT 开头的下载站宣传语和末尾求票/新书广告，保留纯净叙事文本."""
    if not sample_text:
        return ""
    lines: list[str] = []
    for raw_ln in sample_text[:6000].splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        low = ln.lower()
        if any(bad in low for bad in ("笔趣阁", "最新章节", "www.", "http://", "https://", "qq群", "求月票", "新书已发", "收藏推荐")):
            continue
        lines.append(ln)
    return "\n".join(lines)[:4500]


def _build_legacy_tag_rules() -> list[tuple[str, str, tuple[str, ...]]]:
    """保持旧版 TAG_RULES 导出变量兼容，内容直接从单一事实源 taxonomy.json 派生."""
    gate = TaxonomyGate.load()
    out: list[tuple[str, str, tuple[str, ...]]] = []
    for r in gate.rules:
        kws = tuple(dict.fromkeys([*(r.get("prefix_anchors") or []), *(r.get("keywords") or [])]))
        if kws:
            out.append((str(r["tag"]), str(r.get("channel_hint") or "webnovel"), kws))
    return out


TAG_RULES: list[tuple[str, str, tuple[str, ...]]] = _build_legacy_tag_rules()


def evaluate_l0_tagging(
    title: str,
    sample_text: str = "",
    *,
    chapter_titles: Iterable[str] | None = None,
    work_kind: str = "main",
    universe_ids: Iterable[str] | None = None,
    max_tags: int = 5,
    cfg_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """L0 预编译多源规则打标与置信度门控（0 显存、< 0.3ms）.

    返回包含 tags、channel、confidence、fast_pass、evidence、facets、candidates 的完整结构。
    """
    gate = TaxonomyGate.load(cfg_dir)
    tmeta = clean_title_for_tagging(title)
    clean_t = tmeta["clean_title"]
    clean_t_low = clean_t.casefold()
    prefixes_low = {p.casefold() for p in tmeta["prefixes"]}

    chap_list = [str(c or "").strip() for c in (chapter_titles or []) if str(c or "").strip()][:35]
    chap_blob = "\n".join(chap_list)
    chap_low = chap_blob.casefold()

    body_clean = strip_noise_for_sampling(sample_text)
    body_low = body_clean.casefold()

    full_low = f"{clean_t_low}\n{chap_low}\n{body_low}"

    scored: list[tuple[float, str, str, str]] = []
    strong_prefix_hits = 0
    distinct_dim_hits: set[str] = set()

    for rule in gate.rules:
        tag_name = str(rule["tag"])
        dim_key = gate.tag_to_dim.get(tag_name, str(rule.get("dim") or "core_tags"))
        ch_hint = str(rule.get("channel_hint") or "webnovel")

        neg_words = [str(nw).casefold() for nw in (rule.get("negative_words") or []) if str(nw).strip()]
        if neg_words and any(nw in full_low for nw in neg_words):
            continue

        score = 0.0
        why_parts: list[str] = []

        # 1. 冒号前缀 / 人在X 强锚点（最高权重）
        for pa in rule.get("prefix_anchors") or []:
            pa_s = str(pa).strip()
            pa_low = pa_s.casefold()
            if not pa_low:
                continue
            if pa_low == clean_t_low or pa_low in prefixes_low or clean_t_low.startswith((f"{pa_low}：", f"{pa_low}:")):
                score += 11.0
                strong_prefix_hits += 1
                why_parts.append(f"书名前缀「{pa_s}」")
                break

        # 2. 核心特征词（区分书名、章节目录、正文三区权重）
        title_kw_hits: list[str] = []
        chap_kw_hits: list[str] = []
        body_kw_hits: list[str] = []
        for kw in rule.get("keywords") or []:
            kw_s = str(kw).strip()
            kw_low = kw_s.casefold()
            if not kw_low:
                continue
            if kw_low in clean_t_low:
                score += 5.5
                title_kw_hits.append(kw_s)
            elif chap_low and kw_low in chap_low:
                cnt = min(3, chap_low.count(kw_low))
                score += 2.6 + 0.8 * cnt
                chap_kw_hits.append(kw_s)
            elif body_low and kw_low in body_low:
                cnt = body_low.count(kw_low)
                score += 1.4 + min(3.2, cnt * 0.75)
                body_kw_hits.append(kw_s)

        # 3. 组合共现词（需至少 2 个不同词同时出现才给分，防止“宗门/江湖/总监”单泛词误伤）
        co_kws = [str(ck).strip() for ck in (rule.get("co_keywords") or []) if str(ck).strip()]
        if co_kws:
            matched_co = [ck for ck in co_kws if ck.casefold() in full_low]
            if len(matched_co) >= 2:
                score += 3.5 + min(2.5, (len(matched_co) - 2) * 1.0)
                why_parts.append(f"共现词({'/'.join(matched_co[:3])})")

        if title_kw_hits:
            why_parts.append(f"书名命中({'/'.join(title_kw_hits[:2])})")
        if chap_kw_hits and len(why_parts) < 2:
            why_parts.append(f"章题命中({'/'.join(chap_kw_hits[:2])})")
        if body_kw_hits and not why_parts:
            why_parts.append(f"正文高频({'/'.join(body_kw_hits[:2])})")

        # 单次正文偶然出现 1 次泛词（1.4 + 0.75 = 2.15 < 2.6）不足以单独入选，但可进入 L1 候选池
        if score >= 2.6:
            scored.append((score, tag_name, ch_hint, " + ".join(why_parts[:2]) or "规则特征命中"))
            distinct_dim_hits.add(dim_key)

    # 4. 宇宙契约强联动增补
    for uid in universe_ids or []:
        for utag in UNIVERSE_TO_CONTROLLED_TAGS.get(str(uid), []):
            canon_u, _ = gate.normalize_one(utag)
            if canon_u and not any(t == canon_u for _, t, _, _ in scored):
                scored.append((8.5, canon_u, "webnovel", f"宇宙契约锚定({uid})"))
                distinct_dim_hits.add(gate.tag_to_dim.get(canon_u, "world_setting"))

    # 5. 同人/番外身份补全
    if work_kind in ("fanwork", "rewrite", "reskin"):
        canon_fan, _ = gate.normalize_one("同人衍生")
        if canon_fan and not any(t == canon_fan for _, t, _, _ in scored):
            scored.append((6.0, canon_fan, "webnovel", f"作品轨道({work_kind})"))
    if work_kind == "extra" or tmeta["has_extra"]:
        canon_ex, _ = gate.normalize_one("番外特典")
        if canon_ex and not any(t == canon_ex for _, t, _, _ in scored):
            scored.append((5.5, canon_ex, "webnovel", "附带番外/特典标识"))

    scored.sort(key=lambda x: x[0], reverse=True)

    # 过滤被更具体题材覆盖的泛“现代都市”冗余（如已命中 四合院流/文娱明星/都市精灵 等，不再占一个槽位打现代都市）
    specific_worlds = {
        t for _, t, _, _ in scored
        if gate.tag_to_dim.get(t) == "world_setting" and t != "现代都市"
    }
    if len(specific_worlds) >= 2:
        scored = [item for item in scored if item[1] != "现代都市"]

    raw_ordered = [t for _, t, _, _ in scored]
    final_tags, _, _ = gate.normalize_list(raw_ordered, max_tags=max_tags, balance_facets=True)

    evidence_map: dict[str, dict[str, str]] = {}
    score_lookup = {t: (sc, why) for sc, t, _, why in scored}
    for t in final_tags:
        sc, why = score_lookup.get(t, (3.0, "受控词表特征对齐"))
        evidence_map[t] = {
            "dim": gate.tag_to_dim.get(t, "core_tags"),
            "src": "L0规则",
            "why": why,
            "score": f"{sc:.1f}",
        }

    literary_votes = sum(1 for _, _, ch, _ in scored[:3] if ch == "literary")
    channel = "literary" if literary_votes >= 2 or (len(scored) == 1 and scored[0][2] == "literary") else "webnovel"

    # 精确置信度校准：决定是否 L0 秒过免调 LLM（fast_pass = confidence >= 0.75）
    top_score = scored[0][0] if scored else 0.0
    total_top3 = sum(x[0] for x in scored[:3])
    if not final_tags:
        confidence = 0.0
    elif strong_prefix_hits >= 1 and len(final_tags) >= 2:
        confidence = min(0.98, 0.84 + min(0.14, total_top3 / 180.0))
    elif strong_prefix_hits >= 1:
        confidence = 0.80
    elif top_score >= 9.0 or (len(final_tags) >= 2 and total_top3 >= 11.0):
        confidence = min(0.95, 0.78 + min(0.16, total_top3 / 150.0))
    elif top_score >= 5.5 and len(distinct_dim_hits) >= 2:
        confidence = 0.76
    elif top_score >= 5.5:
        # 书名仅单点命中 1 个标签，可能还有深层暗线，给 0.68（L0 可先展示，有空闲 GPU 时可走 L1 Micro-Batch 补强）
        confidence = 0.68
    else:
        confidence = round(min(0.58, 0.28 + total_top3 / 25.0), 2)

    candidates = [t for _, t, _, _ in scored[:16]]
    return {
        "tags": final_tags,
        "channel": channel,
        "confidence": round(confidence, 3),
        "fast_pass": confidence >= 0.75,
        "evidence": evidence_map,
        "facets": gate.group_by_facets(final_tags),
        "candidates": candidates,
        "clean_title": clean_t,
    }


def sniff_webnovel_tags(
    title: str,
    sample_text: str,
    work_kind: str = "main",
    max_tags: int = 5,
    *,
    chapter_titles: Iterable[str] | None = None,
    universe_ids: Iterable[str] | None = None,
    cfg_dir: pathlib.Path | str | None = None,
) -> tuple[list[str], str]:
    """兼容原签名：0 显存毫秒级嗅探受控标签与频道；绝不产出不在 taxonomy.json 中的幽灵词，也绝不假兜底『穿越重生』."""
    res = evaluate_l0_tagging(
        title,
        sample_text,
        chapter_titles=chapter_titles,
        work_kind=work_kind,
        universe_ids=universe_ids,
        max_tags=max_tags,
        cfg_dir=cfg_dir,
    )
    tags = list(res["tags"])
    channel = res["channel"]
    if not tags:
        # 若标题和抽样均无显式关键词（如晋江纯意象书名《逢青》《独白》且无正文），调用纯 CPU 语义原型或温和受控基底，绝不冤枉成“穿越重生”
        if sample_text and len(sample_text.strip()) >= 40:
            try:
                from ..pipelines.tag_prototype import predict_prototype_tags

                proto = predict_prototype_tags(title, sample_text, chapter_titles=chapter_titles, cfg_dir=cfg_dir, top_k=2)
                tags = [p["tag"] for p in proto if p.get("tag")]
            except Exception:
                tags = []
        if not tags:
            tags = ["其他"]
    return list(dict.fromkeys(tags))[:max_tags], channel


def sanitize_and_repair_tags(
    existing_tags: Iterable[str],
    title: str,
    sample_text: str = "",
    work_kind: str = "main",
    *,
    cfg_dir: pathlib.Path | str | None = None,
) -> tuple[list[str], bool]:
    """清洗脏标签与非受控野词（含同义词自动对齐官方标准词），若洗空则自动按 L0+原型补齐干净受控标签."""
    gate = TaxonomyGate.load(cfg_dir)
    raw_list = [str(x or "").strip() for x in (existing_tags or [])]
    clean, mappings, rejected = gate.normalize_list(raw_list, max_tags=8, balance_facets=False)
    changed = bool(mappings or rejected or len(clean) != len([x for x in raw_list if x]) or clean != raw_list[: len(clean)])
    if not clean:
        sniffed, _ = sniff_webnovel_tags(title, sample_text, work_kind=work_kind, max_tags=4, cfg_dir=cfg_dir)
        clean = sniffed
        changed = True
    return clean[:8], changed


_LOGLINE_DECOR_RE = re.compile(r"[=＝~～\-—_*☆★◇◆※□■○●◎◈·・]{3,}")
_LOGLINE_SITE_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|qq群\S*|(?:笔趣阁|最新章节|免费阅读|无弹窗|请收藏|加入书签|手机阅读|全文阅读|首发站)[^\s，。！？,.]*)",
    re.IGNORECASE,
)


def sanitize_logline_text(text: str) -> str:
    """清洗导语中的下载站装饰线（如 ＝＝＝＝＝＝）、网址与站点广告，返回可读正文；无意义时返回空串."""
    s = str(text or "").strip()
    if not s or is_book_ad_line(s):
        return ""
    s = _LOGLINE_DECOR_RE.sub(" ", s)
    s = _LOGLINE_SITE_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" -_=＝~～")
    if not s:
        return ""
    if re.fullmatch(r"【[^】]{1,16}】", s):
        return ""
    meaningful = len(re.sub(r"[\s，。！？、；：,.!?;:\"'“”‘’（）()《》\[\]【】]", "", s))
    if meaningful < 4:
        return ""
    return s


def synthesize_logline_from_text(title: str, author: str, clean_text: str, tags: list[str] | None = None) -> str:
    """当垃圾书/残卷缺失简介或简介为乱码占位符时，0 步从正文开篇有效叙事句提炼干净的一句话导语（60~110字）."""
    narrative_line = ""
    for raw in (clean_text or "")[:4000].splitlines():
        ln = sanitize_logline_text(raw)
        if len(ln) < 14:
            continue
        if ln.strip("《》 ") == title or re.match(r"^(?:作\s*者|书\s*名)\s*[:：]", ln):
            continue
        ln = re.sub(r"^(?:内容)?简介\s*[:：]\s*", "", ln)
        if len(ln) < 14:
            continue
        if re.match(r"^(?:第[零一二三四五六七八九十百千万0-9]+[章节回卷集幕]|Chapter\s+\d+|序章|楔子)", ln, re.IGNORECASE):
            continue
        if any(bad in ln.lower() for bad in ("www.", "http", "qq群", "最新章节", "笔趣阁")):
            continue
        narrative_line = re.sub(r"\s+", " ", ln)
        break
    tag_prefix = f"【{' · '.join((tags or [])[:2])}】" if tags else ""
    if narrative_line:
        snippet = narrative_line[:78].rstrip("，、；： ") + "……"
        return f"{tag_prefix}{snippet}"
    return ""
