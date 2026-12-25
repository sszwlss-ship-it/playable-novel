"""纯 CPU 零显存「标签语义原型匹配引擎」（两阶段字符 N-gram + 叙事母题 TF-IDF 质心余弦分类器）."""

from __future__ import annotations

from collections import Counter, defaultdict
import json
import math
import pathlib
import re
from typing import Any, Iterable

from ..text.tag_sniffer import TaxonomyGate, strip_noise_for_sampling

_CJK_SEQ_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

SEED_TAG_PROTOTYPES: dict[str, str] = {
    "破镜重圆": "重逢 前任 分手多年 再次遇见 旧爱 眼眶泛红 久别重逢 高中那年 回国 同学聚会 当年不告而别 复合",
    "救赎治愈": "温柔 救赎 治愈 阴影 创伤 孤僻 潮湿 雨夜 抱紧 光亮 心疼 陪伴 慢慢变好 渡他 深渊 救赎他",
    "双向奔赴": "暗恋 心动 喜欢 双向 告白 脸红 偏爱 温柔注视 耳机 晚风 盛夏 校园 心跳 奔赴 蓄谋已久",
    "先婚后爱": "领证 结婚 协议 联姻 婚后 同居 夫妻 相亲 户口本 先生 太太 契约 试婚 日久生情",
    "豪门总裁": "集团 总裁 董事长 秘书 宴会 豪门 晚礼服 拍卖 顶层办公室 矜贵 西装 继承人 家族联姻",
    "虐恋情深": "心痛 眼泪 决绝 误会 替身 卑微 放手 折磨 爱而不得 苦涩 窒息 诀别 悔恨",
    "青梅竹马": "竹马 青梅 从小一起 邻居家 大院 发小 童年 校服 单车 一起长大 护着她",
    "古言权谋": "王府 世子 殿下 陛下 朝堂 公主 嫡女 谋略 江山 权臣 诏书 宫门 轿辇 锦衣 侯门",
    "宫斗宅斗": "后宫 娘娘 贵妃 皇后 请安 庶女 嫡母 主母 祠堂 宅院 姨娘 嫁妆 掌家 嬷嬷",
    "悬疑刑侦": "尸体 案发现场 警局 刑警 法医 凶手 线索 审讯 卷宗 嫌疑人 死者 推理 真相 失踪 密室",
    "都市职场": "写字楼 加班 汇报 部门 总监 客户 合同 职场 简历 面试 升职 项目 会议室 咖啡",
    "日常轻松": "搞笑 吐槽 沙雕 悠闲 晒太阳 喝茶 邻里 烟火气 轻松 慢生活 摆烂 快乐",
    "古典仙侠": "剑气 飞剑 灵力 师尊 宗门 洞府 道心 渡劫 仙山 丹药 神识 闭关 问道",
    "克苏鲁诡秘": "迷雾 呓语 触手 理智 疯狂 污染 祭坛 古神 黑暗 诡异 仪式 教堂 蒸汽",
    "星际机甲": "舰队 跃迁 星球 机甲 驾驶舱 联邦 帝国 轨道 激光 宇宙 殖民地 指挥官",
    "末世囤货": "丧尸 物资 极寒 停电 超市 安全屋 异能 废墟 幸存者 围墙 罐头 变异",
    "家族史诗": "祠堂 族长 几代人 祖辈 土地 岁月 家族 兴衰 牌位 年代 宗族 家训",
    "乡土": "庄稼 麦田 黄土 村口 锄头 生产队 牛车 旱烟 窑洞 秋收 泥土",
    "世情白描": "胡同 街坊 院子 柴米油盐 酒席 媒人 家长里短 茶馆 市井 日子",
    "耽美纯爱": "双男主 主受 主攻 同性 纯爱 竹马成双 男友 师兄吻 学长喉结 万人迷受",
}

_STOP_BIGRAMS = {
    "了一", "的一", "是一", "在一", "有一", "一个", "没有", "自己", "什么",
    "怎么", "这个", "那个", "不是", "可以", "就是", "已经", "还是", "知道", "看到",
    "看着", "说道", "只是", "不过", "因为", "所以", "如果", "他们", "我们", "你们",
}


def _extract_features(text: str, max_chars: int = 2400) -> Counter[str]:
    clean = strip_noise_for_sampling(text)[:max_chars]
    counts: Counter[str] = Counter()
    for seg in _CJK_SEQ_RE.findall(clean):
        n = len(seg)
        for i in range(n - 1):
            bg = seg[i : i + 2]
            if bg not in _STOP_BIGRAMS:
                counts[bg] += 1
        for i in range(n - 2):
            tg = seg[i : i + 3]
            counts[tg] += 1
    return counts


class SemanticTagPrototypeIndex:
    def __init__(self, gate: TaxonomyGate) -> None:
        self.gate = gate
        self.idf: dict[str, float] = {}
        self.centroids: dict[str, dict[str, float]] = {}

    def build(self, labeled_docs: list[tuple[str, list[str]]]) -> None:
        tag_term_accum: dict[str, Counter[str]] = defaultdict(Counter)
        df: Counter[str] = Counter()
        total_docs = 0

        for tag, seed_txt in SEED_TAG_PROTOTYPES.items():
            canon, _ = self.gate.normalize_one(tag)
            if not canon:
                continue
            feats: Counter[str] = Counter()
            for tok in seed_txt.split():
                tok = tok.strip()
                if len(tok) >= 2:
                    feats[tok] += 4
                    for k, v in _extract_features(tok).items():
                        feats[k] += v * 2
            if feats:
                total_docs += 1
                for term in feats:
                    df[term] += 1
                tag_term_accum[canon].update(feats)

        for doc_text, doc_tags in labeled_docs[:450]:
            valid_tags = []
            for t in doc_tags:
                canon, _ = self.gate.normalize_one(t)
                if canon:
                    valid_tags.append(canon)
            if not valid_tags or not doc_text:
                continue
            feats = _extract_features(doc_text, max_chars=1200)
            if not feats:
                continue
            total_docs += 1
            for term in feats:
                df[term] += 1
            for vt in valid_tags:
                for term, cnt in feats.most_common(120):
                    tag_term_accum[vt][term] += 1.0 + math.log1p(cnt)

        n_docs = max(1, total_docs)
        self.idf = {
            term: math.log((n_docs + 1.0) / (doc_freq + 1.0)) + 1.0
            for term, doc_freq in df.items()
        }

        self.centroids = {}
        for tag, term_counts in tag_term_accum.items():
            weighted: dict[str, float] = {}
            for term, tf_sum in term_counts.most_common(180):
                weighted[term] = (1.0 + math.log1p(tf_sum)) * self.idf.get(term, 1.0)
            norm = math.sqrt(sum(v * v for v in weighted.values())) or 1.0
            self.centroids[tag] = {term: val / norm for term, val in weighted.items()}

    def query(self, text: str, top_k: int = 4, min_sim: float = 0.065) -> list[dict[str, Any]]:
        feats = _extract_features(text, max_chars=2400)
        if not feats or not self.centroids:
            return []
        q_vec: dict[str, float] = {}
        for term, cnt in feats.items():
            idf_v = self.idf.get(term)
            if idf_v is not None:
                q_vec[term] = (1.0 + math.log1p(cnt)) * idf_v
        if not q_vec:
            return []
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0
        for term in q_vec:
            q_vec[term] /= q_norm

        scores: list[tuple[float, str, list[str]]] = []
        for tag, c_vec in self.centroids.items():
            if tag not in self.gate.active_tags:
                continue
            dot = 0.0
            contrib: list[tuple[float, str]] = []
            for term, q_w in q_vec.items():
                c_w = c_vec.get(term)
                if c_w:
                    prod = q_w * c_w
                    dot += prod
                    if len(term) >= 2:
                        contrib.append((prod, term))
            if dot >= min_sim:
                contrib.sort(reverse=True)
                scores.append((dot, tag, [t for _, t in contrib[:3]]))

        scores.sort(key=lambda x: x[0], reverse=True)
        return [
            {
                "tag": tag,
                "dim": self.gate.tag_to_dim.get(tag, "core_tags"),
                "similarity": round(sim, 4),
                "why": f"语义原型余弦匹配({'/'.join(terms)})" if terms else "语义原型特征匹配",
            }
            for sim, tag, terms in scores[:top_k]
        ]


_PROTO_CACHE: dict[str, tuple[int, SemanticTagPrototypeIndex]] = {}


def get_or_build_prototype_index(
    db: Any = None,
    blobs: Any = None,
    cfg_dir: pathlib.Path | str | None = None,
) -> SemanticTagPrototypeIndex:
    gate = TaxonomyGate.load(cfg_dir)
    cache_key = str(pathlib.Path(cfg_dir).resolve()) if cfg_dir else "default"

    if db is None:
        cached = _PROTO_CACHE.get(cache_key)
        if cached and cached[0] == 0:
            return cached[1]
        idx = SemanticTagPrototypeIndex(gate)
        idx.build([])
        _PROTO_CACHE[cache_key] = (0, idx)
        return idx

    conn = db.read_conn()
    tag_rows = conn.execute(
        """SELECT ev.target_id, ev.payload_json, ev.source_layer, w.title, w.logline, e.clean_sha256
           FROM extension_values ev
           JOIN works w ON w.work_id = ev.target_id
           LEFT JOIN editions e ON e.edition_id = w.active_edition_id
           WHERE ev.target_kind = 'work' AND ev.ext_key = 'work.tags' AND ev.is_active = 1
             AND w.deleted_at IS NULL
           LIMIT 360"""
    ).fetchall()
    sig = len(tag_rows) + len(gate.active_tags) * 1000
    db_key = f"{cache_key}:{id(db)}"
    cached = _PROTO_CACHE.get(db_key)
    if cached and cached[0] == sig:
        return cached[1]

    labeled_docs: list[tuple[str, list[str]]] = []
    for r in tag_rows:
        try:
            tlist = json.loads(r["payload_json"] or "[]")
        except ValueError:
            continue
        if not isinstance(tlist, list) or not tlist:
            continue
        snippet = f"{r['title'] or ''}\n{r['logline'] or ''}"
        sha = str(r["clean_sha256"] or "")
        if sha and blobs is not None and len(labeled_docs) < 180:
            try:
                if hasattr(blobs, "read_text_window"):
                    snippet += "\n" + blobs.read_text_window(sha, head_bytes=1800, mid_bytes=0)
                else:
                    info = blobs.get_path(sha)
                    if info:
                        with info[0].open("rb") as fh:
                            snippet += "\n" + fh.read(1800).decode("utf-8", errors="ignore")
            except Exception:
                pass
        labeled_docs.append((snippet, [str(x) for x in tlist]))

    idx = SemanticTagPrototypeIndex(gate)
    idx.build(labeled_docs)
    _PROTO_CACHE[db_key] = (sig, idx)
    return idx


def predict_prototype_tags(
    title: str,
    sample_text: str = "",
    *,
    chapter_titles: Iterable[str] | None = None,
    db: Any = None,
    blobs: Any = None,
    cfg_dir: pathlib.Path | str | None = None,
    top_k: int = 4,
) -> list[dict[str, Any]]:
    idx = get_or_build_prototype_index(db=db, blobs=blobs, cfg_dir=cfg_dir)
    chap_str = "\n".join(str(c) for c in (chapter_titles or []) if c)
    combined = f"{title}\n{chap_str}\n{sample_text}"
    return idx.query(combined, top_k=top_k)
