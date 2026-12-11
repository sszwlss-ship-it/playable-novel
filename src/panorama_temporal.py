# -*- coding: utf-8 -*-
"""人物关系多幕全景图：关系画在连线上，再加一条时间轴。

这是本仓**唯一**的人物关系功能（菜单 [5]）。产出两样：
`输出/<书名>/人物关系-多幕.json` 与 `人物全景图-多幕.html`。

图上多出三样东西：**分幕（2-6）**、**纵向分层（3 层）**、**每个角色的分幕小传
与每对关系的分幕状态**。适合长篇：同一对关系能看到「游学知己 → 阵营敌对 →
秘密结盟」，而不是压成一句「先结盟后反目」。少 3 人直接停，不出空图。

旁边那三个模块的分工
--------------------
- `graph_core.py`：公共底座（读解说稿、调模型、抢救截断、分批、合并），无入口。
- `panorama_temporal_html.py`：本模块的渲染器，零外链单文件。
- 已删除（2026-12-03）：v1 `panorama.py` + `panorama_html.py`（静态图，同一张
  `人物全景图.html` 被两个写方抢写），以及逐窗读原文的旧方案 `relations.py`。
  历史说明见 `记录/2026-12-03.md`。

与开发手册（归档/文档-已完成/人物关系4个功能.md）的差异——不是抄，是改
----------------------------------------------------
手册按 Ollama + pydantic + CDN D3 写，本仓三条都不成立：

1. **推理走 llama-server** 的 `/v1/chat/completions`（复用 graph_core.call），
   没有 ollama 包；模型名恒为 "local"，换模型靠 config.activate_model 重启服务。
   所以手册的「9B 初筛 → 35B 汇总」两次切模在这里做不到，一次只用一个模型，
   分块只用来压缩上下文，不用来换模型。
2. **pydantic 未安装**，契约用 JSON Schema dict + sanitize。
3. **零外链**是 tests/test_panorama_temporal.py 断言的红线，不能引 CDN D3；
   布局用原生 JS 重写（分层 / 圆环 / 聚落），坐标一次算死并缓存。

另外手册的 `phases: list[Optional[PhaseRel]]` 正是它自己第 1 节禁止的
「对象或 null」联合类型——llama.cpp 把 json_schema 转 GBNF 时对 anyOf+null
最不稳，这里改成 `kind="none"` 的固定对象，长度照旧对齐幕数。

用法
----
    python src/panorama_temporal.py --book 输入/《北岸来信》.txt
    python src/panorama_temporal.py --book 输入/《北岸来信》.txt --dry-run
    python src/panorama_temporal.py --demo --out 输出/多幕示例.html   # 不调模型
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import config       # noqa: E402
import bookinfo
import narrative_scope
from character_data import NO_BIO, human_nodes, identity_passages
from relationship_kind import GUIDE, KINDS, classify
import graph_core as G   # noqa: E402

# 解说稿超过这个字数就分块提炼。与 v1 同一个阈值，免得同一本书两个方案
# 在「一次喂完 / 分块」上给出不同结果，对比时说不清差在哪。
ONE_SHOT_CHARS = G.ONE_SHOT_CHARS
BLOCK_CHARS = G.BLOCK_CHARS

MAX_STAGES = 6
MIN_STAGES = 2
DEFAULT_STAGES = ["前期·开篇立局", "中期·冲突激变", "后期·终局落幕"]
DEFAULT_TIERS = ["前辈与上位势力层", "中坚掌权与次核心层", "核心主角与同辈交锋层"]
MAX_SHORT = 5          # 画布标签上限。中文 5 字 ≈ 一个圆点直径，再多就压线
DEFAULT_MAX_NODES = 28  # 每个角色带分幕小传，输出比 v1 长得多，别一上来就 36

# 补查少边人物：每批人数与输出上限。样本中——每条关系要带与幕数等长的 phases，
# 一批塞 6 个人（最多 24 对）时模型写不完，两批一批被截断、一批一个完整条目都没写出来，
# 救稀疏的那道工序等于没跑。改成一次只补一个人后稳定多出 6-7 条边（两轮实测 8→14/15 条，
# 孤点 16→11/12）。上限不是瓶颈：单人时 3200 就够。
PATCH_GROUP = 1
PATCH_MAX_TOKENS = 3200

# 补建名单里漏掉的人物：每批人数与输出上限。每人一档要写满 6 幕小传，一批 8 个人
# 4000 token 必截断——实测读原文时 5 个人整批报废，一次丢掉 10 个人。
ROSTER_GROUP = 2
ROSTER_MAX_TOKENS = 8000

# 人名窗口补查：孤点按人名在原文里抓 ±WINDOW_HALF 字，合并去重后交给模型判关系。
# 现在的 complete_sparse_links 每个配对只取 1 段，模型分不清真关系和恰好同场；
# 样本中改成窗口后孤点 16→1（1 段是 16→11）。±1000 只多 1 条边、多花 20% 时间。
WINDOW_HALF = 500
WINDOW_CAP = 30000        # 每人上限。唐医生出现 825 次，不设上限会抓到 9 万字
WINDOW_MIN_ISOLATED = 3   # 孤点太少就不跑：例如整张图只有 1 个孤点
# 一个高频人物能连出七八条关系，每条带满幕 phases，3200 token 会撞上限。
# 样本中Evan 就是这样丢的：单独重跑不截断、能拿 4 条，正式跑那次撞了上限。
WINDOW_MAX_TOKENS = 8000

PHASE_KINDS = KINDS
NONE_KIND = "none"
NONE_PHASE = {"label": "", "kind": NONE_KIND, "flipped": False, "evidence": ""}

# 证据由解说/原文确定性摘句回填，不让模型自己写：模型只会转述，转述过的句子
# 既不能当出处，也过不了「必须出现在原文里」这道校验。
SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")
EVIDENCE_MAX = 80

# ---------- JSON Schema：固定字段，不递归，不含 anyOf/null ----------
JOURNEY_ACTOR_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "maxLength": 20},
        "note": {"type": "string", "maxLength": 16},
        "flipped": {"type": "boolean"},
        "out": {"type": "boolean"},
    },
    "required": ["name", "note", "flipped", "out"],
    "additionalProperties": False,
}

JOURNEY_STEP_SCHEMA = {
    "type": "object",
    "properties": {
        "rank_short": {"type": "string", "maxLength": 12},
        "rank_full": {"type": "string", "maxLength": 24},
        "level": {"type": "integer", "minimum": 1, "maximum": 10},
        "stage_idx": {"type": "integer", "minimum": 0, "maximum": 5},
        "event_title": {"type": "string", "maxLength": 40},
        "plot_summary": {"type": "string", "maxLength": 120},
        "allies": {"type": "array", "items": JOURNEY_ACTOR_SCHEMA},
        "rivals": {"type": "array", "items": JOURNEY_ACTOR_SCHEMA},
    },
    "required": ["rank_short", "rank_full", "level", "stage_idx",
                 "event_title", "plot_summary", "allies", "rivals"],
    "additionalProperties": False,
}

TEMPORAL_SCHEMA = {
    "type": "object",
    "properties": {
        "book_title": {"type": "string", "maxLength": 40},
        "protagonist_name": {"type": "string", "maxLength": 20},
        "stage_names": {"type": "array", "items": {"type": "string", "maxLength": 24},
                        "maxItems": MAX_STAGES},
        "tier_names": {"type": "array", "items": {"type": "string", "maxLength": 24},
                       "maxItems": 3},
        "stage_summaries": {"type": "array", "items": {"type": "string", "maxLength": 60},
                            "maxItems": MAX_STAGES},
        "protagonist_journey": {"type": "array", "items": JOURNEY_STEP_SCHEMA,
                                "maxItems": 8},
        "nodes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "maxLength": 20},
                    "short_name": {"type": "string", "maxLength": 12},
                    "aliases": {"type": "array", "items": {"type": "string", "maxLength": 20}},
                    "faction": {"type": "string", "maxLength": 12},
                    "tier": {"type": "integer", "minimum": 0, "maximum": 2},
                    "weight": {"type": "integer", "minimum": 1, "maximum": 10},
                    "start": {"type": "integer", "minimum": 0, "maximum": 5},
                    "dead_at": {"type": "integer", "minimum": 0, "maximum": 99},
                    "role": {"type": "string", "maxLength": 20},
                    "stage_bio": {"type": "array", "items": {"type": "string", "maxLength": 40},
                                  "maxItems": MAX_STAGES},
                },
                "required": ["id", "short_name", "aliases", "faction", "tier", "weight",
                             "start", "dead_at", "role", "stage_bio"],
                "additionalProperties": False,
            },
        },
        "links": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "maxLength": 20},
                    "target": {"type": "string", "maxLength": 20},
                    "phases": {
                        "type": "array",
                        "maxItems": MAX_STAGES,
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string", "maxLength": 16},
                                "kind": {"type": "string",
                                         "enum": ["clan", "ally", "love", "rival", "none"]},
                                "flipped": {"type": "boolean"},
                                "tags": {
                                    "type": "array",
                                    "maxItems": 3,
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "dim": {"type": "string",
                                                    "enum": ["kin", "social", "bond"]},
                                            "label": {"type": "string", "maxLength": 6},
                                            "dir": {"type": "string",
                                                    "enum": ["sym", "s2t", "t2s"]},
                                        },
                                        "required": ["dim", "label"],
                                        "additionalProperties": False,
                                    },
                                },
                            },
                            "required": ["label", "kind", "flipped"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["source", "target", "phases"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["book_title", "protagonist_name", "stage_names", "tier_names",
                 "stage_summaries", "nodes", "links", "protagonist_journey"],
    "additionalProperties": False,
}

TEMPORAL_SYSTEM = (
    "你是资深文学责编，负责把一部小说的剧情解说整理成「多幕人物关系全景图 + 主角晋升路」。只输出 JSON。\n"
    "规则：\n"
    "1. 同一人物的别名并入唯一全名。aliases 只写真正用于称呼此人的姓名或昵称。"
    "职业、亲属或恋爱身份放 role。同名对象分开；宠物和普通动物不入人物表。\n"
    "   short_name 是画布上的短标签，中文 5 字以内，长译名取首段（如「何塞·阿尔卡蒂奥」→「何塞」）。\n"
    "2. 阵营收敛到 2-7 个，一人一派等于没分。\n"
    "3. 在提供的剧情里选至多 {max_nodes} 位有证据的关键人物，过滤纯路人。\n"
    "4. 分幕 2-6：常规线性叙事分 3 幕；无限流、快穿、单元探案按大篇章分 4-6 幕。\n"
    "   stage_bio 与每条关系的 phases 长度必须与 stage_names 完全相等，顺序一一对应。\n"
    "   stage_summaries 同样与幕等长，每幕一句话（≤60 字），写这一幕的主事件链，不复述人物小传。\n"
    "5. 分层固定 3 条泳道 tier_names，按题材定制（家族文：父祖/掌权/子侄；职场文：集团高层/中层主管/一线骨干；\n"
    "   修仙文：老祖/长老/弟子），每层都别空着，tier 只能是 0/1/2。\n"
    "6. 时间：start 是首次登场幕下标（0 起），dead_at 是身故或永久退场幕下标，活到结局填 99；\n"
    "   某幕两人无交集时 phases 该位置填 {\"label\":\"\",\"kind\":\"none\",\"flipped\":false}。\n"
    "7. 关系发生反目、背叛或和解的那一幕，flipped 置 true。\n"
    "8. 主角晋升路 protagonist_journey：按时间顺序取主角最关键的 4-8 个职位/地位/境界跃迁站点。\n"
    "   遭遇贬职、背锅、明升暗降、跌境的重伤低谷，如实压低 level（1-10），别一路直线上升；\n"
    "   每站列 1-3 位助力者 allies 与 1-3 位阻击者 rivals，name 带当站身份（如「赵总监（部门总）」）；\n"
    "   昔日伯乐变对手、旧敌变盟友，该站 actor 的 flipped 置 true；本站被彻底击败出局的对手 out 置 true。\n"
    "   protagonist_name 填主角的简短称呼。\n"
    "9. 抽取配角彼此的同事、亲属、合作与冲突。不把同场或同单位当作关系。"
    "区分已证实关系和玩笑、误传或当事人随后否认的关系。\n" + GUIDE
)

MAP_SYSTEM_TEMPORAL = (
    "你从一段小说解说里抽取人物与关系线索。只输出行，不写解释、不写表头。\n"
    "三种行，按文中出现顺序写：\n"
    "主角：当前职级/地位/境界 | 关键跃迁或跌落事件 | 谁提拔 / 谁打压\n"
    "人物：全名 | 短称呼 | 阵营 | 身份 | 本段生死或退场\n"
    "关系：人物A | 人物B | 本段关系（8 字内）| 有无反转\n"
    "同一对人物关系在本段发生变化就再写一行。保留配角彼此的互动和关系，"
    "区分事实和玩笑、误传。组织和普通宠物不入人物表。"
)

# 多幕版输出更长（小传 + 分幕关系 + 晋升站），一次写不下时同样改分批，
# 不靠砍人数。分批时把契约拆成「元信息 / 人物 / 关系」三块。
_META_KEYS = ("book_title", "protagonist_name", "stage_names",
              "tier_names", "stage_summaries", "protagonist_journey")
META_SCHEMA = {
    "type": "object",
    "properties": {k: TEMPORAL_SCHEMA["properties"][k] for k in _META_KEYS},
    "required": list(_META_KEYS),
    "additionalProperties": False,
}
NODE_ITEMS = TEMPORAL_SCHEMA["properties"]["nodes"]["items"]
LINK_ITEMS = TEMPORAL_SCHEMA["properties"]["links"]["items"]

TEMPORAL_META_SYSTEM = (
    "你为一部小说划分叙事结构。只输出 JSON。\n"
    "1. stage_names：2-6 幕，按剧情大转折或副本划分。\n"
    "2. tier_names：固定 3 条纵向泳道，按题材定制，别空着。\n"
    "3. protagonist_name：主角的简短称呼。\n"
    "4. stage_summaries：与 stage_names 等长，每幕一句话（≤60 字），写主事件链。\n"
    "5. protagonist_journey：主角 4-8 个关键升迁/沉浮站点，遇贬职、背锅、明升暗降"
    "要压低 level；每站 1-3 位 allies 与 rivals，name 带当站身份；\n"
    "   伯乐变对手、旧敌变盟友的该站 actor 的 flipped 置 true；出局者 out 置 true。\n"
    "本文这一步不要人物名单，不要关系。"
)

TEMPORAL_NODE_HINT = (
    "节点字段：id 标准全名；short_name 画布短名 ≤5 字；aliases 经证实的别名或昵称，"
    "职位与关系只写入 role，宠物不入人物表；"
    "faction 阵营或部门；tier 0/1/2；weight 戏份 1-10；start 首次登场幕下标；"
    "dead_at 身故或永久退场幕下标（活到结局填 99）；role 身份 ≤12 字；"
    "stage_bio 与幕数等长的字符串列表，每幕 ≤20 字。"
)
TEMPORAL_LINK_HINT = (
    "每条关系：source/target 必须是全名；phases 与幕数等长，每幕取 "
    "{\"label\":\"≤8字\",\"kind\":\"clan|ally|love|rival|none\",\"flipped\":false,"
    "\"tags\":[{\"dim\":\"kin|social|bond\",\"label\":\"≤3字\",\"dir\":\"sym|s2t|t2s\"}]}；"
    "该幕无交集填 kind=none。同一对人物只写一条。\n"
    "tags 是同一幕的叠加身份，最多 3 个、每维最多 1 个：kin 只收血缘收养结拜"
    "（父女/母子/姐妹/兄弟/姐弟/表亲/长幼亲/义亲）；social 只收师承学籍雇佣编制"
    "（师生/师徒/同门/同学/主仆/护卫/上下级/同僚/盟友/宿敌）；bond 只收情感婚恋与私交"
    "（夫妻/恋人/暧昧/单恋/挚友/恩义/情敌/嫌隙/反目/仇敌）。夫妻只能进 bond，"
    "表兄妹成婚才允许 kin 与 bond 并存。对称关系 dir=sym，主仆/师生/护卫/单恋按施动方判 s2t 或 t2s。\n" + GUIDE
)


def system_prompt(max_nodes=DEFAULT_MAX_NODES):
    """填人数上限。用 replace 不用 format——提示词里本身就有 {"kind":"none"} 的花括号。"""
    return TEMPORAL_SYSTEM.replace("{max_nodes}", str(max_nodes))


# ---------- 短标签 ----------
def make_short_label(full_id, raw_short, limit=MAX_SHORT):
    """把模型给的短名压到 limit 字以内，超长的长译名按间隔号取首段。

    模型常把别名或称谓当画布短名（样本中柏遥 → Drew、《山口邮局》司徒程氏 → 母亲），
    短名不是全名的一部分时画布上认不出是谁，改用全名。
    """
    full = (full_id or "").strip()
    cand = (raw_short or "").strip() or full
    if cand not in full:
        cand = full
    if len(cand) <= limit:
        return cand
    if "·" in cand:
        first = cand.split("·")[0].strip()
        if 1 < len(first) <= limit:
            return first
    return cand[:limit] + "…"


# ---------- 清洗：把模型输出修成能画的图 ----------
def phase_kind(label, raw_kind, stages):
    """判定一幕的关系类型。

    模型偶尔会把幕名当关系标签写进来（那时它给不出有效 kind），要作废。
    但幕名本身可能就是通用短语——样本中幕名是「筹备与分工」等，
    模型写关系时也用这些词，此时它明确给了 ally 之类，就该信它而不是整条丢掉。
    """
    kind = str(raw_kind or "").strip()
    if kind not in PHASE_KINDS and label in stages:
        return NONE_KIND
    return classify(label, kind)


def clean_tags(raw_tags):
    """三维叠加标签。词表外的一律丢弃，不做猜测；空列表不落字段。"""
    if not isinstance(raw_tags, list):
        return []
    try:
        from kg_enhance.extract_relations import normalize_phase_tags
    except Exception:
        return []
    return normalize_phase_tags(raw_tags)


def tags_from_label(label, kind):
    """模型没给 tags 时，用标签词反推一档。只查表，不新增判断。

    必须与本幕 kind 同维，否则会和主字段打架（实测「姐妹」配 ally、
    「下属」配 ally 都会触发派生不一致告警）。对不上就干脆不给标签。
    """
    word = str(label or "").strip()
    if not word:
        return []
    try:
        from kg_enhance.vocab_and_schema import SYNONYM_TO_CANONICAL, VOCAB_BY_DIM
    except Exception:
        return []
    dim = lab = None
    invert = False
    if word in SYNONYM_TO_CANONICAL:
        dim, lab, invert = SYNONYM_TO_CANONICAL[word]
    else:
        for name, vocab in VOCAB_BY_DIM.items():
            if word in vocab:
                dim, lab = name, word
                break
    if not dim:
        return []
    ok = ((kind == "clan" and dim == "kin")
          or (kind == "ally" and dim == "social")
          or (kind in ("love", "rival") and dim == "bond"))
    if not ok:
        return []
    return [{"dim": dim, "label": lab, "dir": "s2t" if invert else "sym"}]


def make_phase(label, kind, flipped, evidence="", tags=None):
    """统一构造一幕：老字段照旧，tags 只在有内容时出现，老数据渲染不受影响。"""
    phase = {"label": label, "kind": kind, "flipped": flipped, "evidence": evidence}
    tags = clean_tags(tags) if tags else []
    if not tags and kind != NONE_KIND and label:
        tags = tags_from_label(label, kind)
    if tags:
        phase["tags"] = tags
    return phase


def sanitize_temporal(raw, max_nodes=DEFAULT_MAX_NODES):
    """校验并修复模型输出。返回可直接渲染的 dict（含 stats）。

    修的都是实测会崩的地方：幕数越界、tier 越界导致坐标 NaN、别名撞车把
    连线改到别人身上、同一对关系的两份 phases 被后者覆盖、同幕即死被判成永生。
    """
    if not isinstance(raw, dict):
        raise ValueError("模型返回的不是 JSON 对象")

    # 1. 幕数 2-6
    stages = [str(s).strip() for s in (raw.get("stage_names") or []) if str(s).strip()]
    if len(stages) < MIN_STAGES:
        stages = list(DEFAULT_STAGES)
    elif len(stages) > MAX_STAGES:
        stages = stages[:MAX_STAGES]
    num_stages = len(stages)

    # 2. 泳道恰好 3 条。缺哪条补哪条，别整体往后挤——
    #    模型只给 1 条时若直接拼接，第二条会被填成「前辈层」，层级含义全错。
    tiers = [str(t).strip() for t in (raw.get("tier_names") or []) if str(t).strip()]
    tiers = [tiers[i] if i < len(tiers) else DEFAULT_TIERS[i] for i in range(3)]

    # 3. 节点
    nodes = {}
    for rn in human_nodes(raw.get("nodes")):
        nid = str(rn.get("id") or "").strip()
        if not G.is_plausible_name(nid) or nid in nodes:
            continue
        try:
            weight = int(rn.get("weight"))
        except (TypeError, ValueError):
            weight = 3
        try:
            tier = int(rn.get("tier"))
        except (TypeError, ValueError):
            tier = 2
        try:
            start = int(rn.get("start"))
        except (TypeError, ValueError):
            start = 0
        try:
            dead = int(rn.get("dead_at"))
        except (TypeError, ValueError):
            dead = 99

        start = max(0, min(num_stages - 1, start))
        if dead != 99:
            if dead <= start:
                # 同幕登场同幕就死：图上一幕都活不了。放到下一幕退场，
                # 至少让人看见他存在过；已经是最后一幕就只能算活到结局。
                dead = start + 1 if start + 1 < num_stages else 99
            elif dead >= num_stages:
                dead = 99

        aliases = []
        for al in rn.get("aliases") or []:
            al = str(al).strip()
            if al and G.is_plausible_name(al) and al != nid and al not in aliases:
                aliases.append(al[:20])

        bios = [b or NO_BIO for b in rn["stage_bio"]]
        bios = (bios + [NO_BIO] * num_stages)[:num_stages]

        nodes[nid] = {
            "id": nid,
            "short_name": make_short_label(nid, rn.get("short_name")),
            "aliases": aliases[:6],
            "faction": (str(rn.get("faction") or "").strip() or "其他")[:12],
            "tier": max(0, min(2, tier)),
            "weight": max(1, min(10, weight)),
            "start": start,
            "dead_at": dead,
            "role": str(rn.get("role") or "").strip()[:20],
            "stage_bio": bios,
        }

    # 4. 别名映射：正名优先。短名/别名撞车时**先到先得**，
    #    不能让后处理的人把别人的关系线抢走。
    alias_to_id = {nid: nid for nid in nodes}
    for nid, n in nodes.items():
        alias_to_id.setdefault(n["short_name"], nid)
        for al in n["aliases"]:
            alias_to_id.setdefault(al, nid)

    # 5. 连线
    by_pair, dropped = {}, 0

    def live_count(phases):
        return sum(1 for ph in phases if ph["kind"] != NONE_KIND)

    for rl in raw.get("links") or []:
        if not isinstance(rl, dict):
            dropped += 1
            continue
        s = alias_to_id.get(str(rl.get("source") or "").strip())
        t = alias_to_id.get(str(rl.get("target") or "").strip())
        if not s or not t or s == t:
            dropped += 1
            continue

        phases = []
        for rp in (rl.get("phases") or [])[:num_stages]:
            if not isinstance(rp, dict):
                phases.append(dict(NONE_PHASE))
                continue
            label = str(rp.get("label") or "").strip()
            kind = phase_kind(label, rp.get("kind"), stages)
            if kind not in PHASE_KINDS:
                kind = NONE_KIND
            phases.append(make_phase(
                label[:8] if kind != NONE_KIND else "",
                kind,
                bool(rp.get("flipped")) and kind != NONE_KIND,
                str(rp.get("evidence") or "").strip()[:EVIDENCE_MAX]
                if kind != NONE_KIND else "",
                rp.get("tags")))
        phases += [dict(NONE_PHASE) for _ in range(num_stages - len(phases))]

        if not live_count(phases):
            dropped += 1
            continue
        key = (s, t) if s < t else (t, s)
        old = by_pair.get(key)
        if old is None or live_count(phases) > live_count(old["phases"]):
            by_pair[key] = {"source": s, "target": t, "phases": phases}

    # 6. 人数超限按重要度砍，砍掉的节点连带删边
    if len(nodes) > max_nodes:
        keep = dict(sorted(nodes.items(),
                           key=lambda kv: (-kv[1]["weight"], kv[0]))[:max_nodes])
        nodes = keep
        before = len(by_pair)
        by_pair = {k: v for k, v in by_pair.items()
                   if v["source"] in nodes and v["target"] in nodes}
        dropped += before - len(by_pair)

    # 6.5 退场幕不能早于或等于自己还有活跃关系的幕（实测模型常把 dead_at 写小一拍）；
    #     登场幕不能晚于自己已有活跃关系的幕（样本中 21 处 start 写晚，
    #     前端会把人物画成「未出」而连线已经亮着，自相矛盾）。
    alive_until, first_seen = {}, {}
    for link in by_pair.values():
        for si, ph in enumerate(link["phases"]):
            if ph["kind"] == NONE_KIND:
                continue
            for nid in (link["source"], link["target"]):
                if si > alive_until.get(nid, -1):
                    alive_until[nid] = si
                if si < first_seen.get(nid, MAX_STAGES):
                    first_seen[nid] = si
    for nid, node in nodes.items():
        if node.get("dead_at") != 99:
            node["dead_at"] = max(node.get("dead_at") or 0, alive_until.get(nid, -1) + 1)
        if nid in first_seen:
            node["start"] = min(node.get("start") or 0, first_seen[nid])

    # 7. 主角晋升路：站数、层级、每侧人数都钳死，前端才不会被撑爆
    def clean_actors(raw_actors):
        out = []
        for a in (raw_actors if isinstance(raw_actors, list) else [])[:3]:
            if not isinstance(a, dict):
                continue
            name = str(a.get("name") or "").strip()[:20]
            if not name:
                continue
            out.append({
                "name": name,
                "note": str(a.get("note") or "").strip()[:16],
                "flipped": bool(a.get("flipped")),
                "out": bool(a.get("out")),
            })
        return out

    protagonist = str(raw.get("protagonist_name") or "").strip()[:20]
    if not protagonist and nodes:
        protagonist = max(nodes.values(), key=lambda n: n["weight"])["short_name"]

    # 主角自己的阵营常被模型填成「其他」，配角反倒填「主角」。
    lead = next((n for nid, n in nodes.items() if nid == protagonist or n["short_name"] == protagonist), None)
    if lead and lead["faction"] in {"其他", ""}:
        lead["faction"] = "主角"

    steps = []
    for rs in (raw.get("protagonist_journey")
               if isinstance(raw.get("protagonist_journey"), list) else [])[:8]:
        if not isinstance(rs, dict):
            continue
        try:
            level = int(rs.get("level"))
        except (TypeError, ValueError):
            level = 5
        try:
            stage_idx = int(rs.get("stage_idx"))
        except (TypeError, ValueError):
            stage_idx = 0
        rank_short = make_short_label(str(rs.get("rank_short") or "").strip()
                                      or "第 %d 站" % (len(steps) + 1),
                                      rs.get("rank_short"), limit=6)
        steps.append({
            "rank_short": rank_short,
            "rank_full": str(rs.get("rank_full") or "").strip()[:24] or rank_short,
            "level": max(1, min(10, level)),
            "stage_idx": max(0, min(num_stages - 1, stage_idx)),
            "event_title": str(rs.get("event_title") or "").strip()[:40],
            "plot_summary": str(rs.get("plot_summary") or "").strip()[:120],
            "allies": clean_actors(rs.get("allies")),
            "rivals": clean_actors(rs.get("rivals")),
        })

    # 8. 幕摘要：模型没写就按晋升站的剧情摘要兜底，保证与幕等长
    raw_sums = raw.get("stage_summaries")
    summaries = ([str(s).strip()[:60] for s in raw_sums]
                 if isinstance(raw_sums, list) else [])[:num_stages]
    summaries += [""] * (num_stages - len(summaries))
    for step in steps:
        idx = step["stage_idx"]
        if idx < num_stages and not summaries[idx] and step["plot_summary"]:
            summaries[idx] = step["plot_summary"][:60]

    out = {
        "schema_version": 2,
        "book_title": str(raw.get("book_title") or "").strip()[:40],
        "protagonist_name": protagonist,
        "stage_names": stages,
        "tier_names": tiers,
        "stage_summaries": summaries,
        "nodes": list(nodes.values()),
        "links": list(by_pair.values()),
        "protagonist_journey": steps,
        "stats": {"nodes": len(nodes), "links": len(by_pair),
                  "steps": len(steps), "dropped": dropped},
    }
    # 这里原来把顶层附加字段全丢了：补查阶段重新 sanitize 一次，coverage 就没了，
    # 页面上的「已读几片」随之变空。
    if isinstance(raw.get("coverage"), dict):
        out["coverage"] = raw["coverage"]
    return out


# ---------- 两段式 ----------
def map_block_temporal(block, idx, total, verbose=True, kind="解说"):
    """一段解说 -> 人物/关系线索行。带上进度，归并时才有时间序依据。"""
    pct = int(((idx + 0.5) / total) * 100)
    msgs = [
        {"role": "system", "content": MAP_SYSTEM_TEMPORAL},
        {"role": "user", "content": f"【{G.block_label(idx, total)} · 位于已提供{kind}约 {pct}% 处】\n\n{block}"},
    ]
    text, sec, _ = G.call(config.BASE, config.MODEL_NAME, msgs, max_tokens=1200)
    if verbose:
        n = len([x for x in text.splitlines() if x.strip()])
        print(f"  {G.block_label(idx, total)} {len(block)} 字 -> {n} 行 · {sec:.0f}s",
              flush=True)
    return text, sec


def reduce_temporal(source_text, verbose=True, max_nodes=DEFAULT_MAX_NODES):
    """线索 -> 多幕 JSON。撞输出上限返回 None，由 build 改走分批。"""
    msgs = [
        {"role": "system", "content": system_prompt(max_nodes)},
        {"role": "user", "content":
            "以下是这部小说的剧情材料（按时间顺序）。请通读全局，划分 2-6 幕，"
            "整理每对人物在每一幕的关系状态，输出 JSON：\n\n" + source_text},
    ]
    graph, sec = G.direct_graph(msgs, max_tokens=8192, schema=TEMPORAL_SCHEMA,
                                verbose=verbose)
    if verbose and graph is not None:
        print(f"  归并：{len(source_text)} 字 -> JSON · {sec:.0f}s", flush=True)
    return graph, sec


def extract_meta(body, verbose=True):
    """幕次、泳道、主角与晋升路。输出小，一次调用就够。"""
    msgs = [
        {"role": "system", "content": TEMPORAL_META_SYSTEM},
        {"role": "user", "content": f"以下是本次提供的剧情解说，可能只覆盖部分内容：\n\n{body}"},
    ]
    text, sec, fin = G.call(config.BASE, config.MODEL_NAME, msgs,
                            max_tokens=4000, schema=META_SCHEMA)
    if fin == "length":
        if verbose:
            print("  ⚠ 幕次/晋升路被截断，保留已写完整的站点", flush=True)
        data = G.salvage_json(text)
    else:
        data = G.parse_json_reply(text)
    return data, sec


def sharded_build_temporal(body, batch_node=8, batch_link=5, verbose=True):
    """分批建多幕图：元信息 -> 总名单 -> 人物批 -> 关系批 -> 合并。"""
    if verbose:
        print("  分批模式：幕次与晋升路 -> 总名单 -> 人物批 -> 关系批（不减少人物）",
              flush=True)
    meta, _ = extract_meta(body, verbose=verbose)
    names, _ = G.roster_names(body, verbose=verbose)
    if not names:
        raise RuntimeError("总名单为空，分批建图无从下手。先看解说稿是不是空的。")
    if verbose:
        n_node = (len(names) + batch_node - 1) // batch_node
        n_link = (len(names) + batch_link - 1) // batch_link
        print(f"  预计 {2 + n_node + n_link} 次调用"
              f"（元信息 1 + 名单 1 + 人物 {n_node} + 关系 {n_link}）", flush=True)
    nodes_raw, _ = G.batch_nodes(names, body, NODE_ITEMS, TEMPORAL_NODE_HINT,
                                 size=batch_node, verbose=verbose)
    links_raw, _ = G.batch_links(names, body, LINK_ITEMS, TEMPORAL_LINK_HINT,
                                 size=batch_link, verbose=verbose)
    merged = G.merge_shards(nodes_raw, links_raw)
    raw = dict(meta)
    raw["nodes"] = merged["nodes"]
    raw["links"] = merged["links"]
    return raw


def complete_sparse_links(graph, body, verbose, group=PATCH_GROUP, max_tokens=PATCH_MAX_TOKENS,
                          kind="解说"):
    """全局归并后回看未连线人物的具体互动，避免主角挤占输出篇幅。"""
    nodes = graph["nodes"]
    degree = {node["id"]: 0 for node in nodes}
    for link in graph["links"]:
        degree[link["source"]] += 1
        degree[link["target"]] += 1
    if not nodes or (len(graph["links"]) >= len(nodes)
                     and sum(n == 0 for n in degree.values()) * 2 < len(nodes)):
        return graph

    roster = {node["id"]: [node["id"], *node["aliases"]] for node in nodes}
    by_name = {alias.casefold(): name for name, aliases in roster.items() for alias in aliases}
    pattern = re.compile("|".join(
        rf"(?<![A-Za-z]){re.escape(alias)}(?![A-Za-z])" if alias.isascii() else re.escape(alias)
        for alias in sorted(by_name, key=len, reverse=True)), re.I)
    paragraphs = [line.strip() for line in body.splitlines() if line.strip()]
    passages = []
    for i, line in enumerate(paragraphs):
        if len(line) < 20:
            continue
        # 原来只扫前 520 字，长段落后半段的人名整段看不到，实测漏掉一批配角对。
        head = line[:900]
        names = {by_name[hit[0].casefold()] for hit in pattern.finditer(head)}
        if len(names) >= 2:
            passages.append((i, names, head))
    focus = [node["id"] for node in sorted(nodes, key=lambda node: -node["weight"])
             if degree[node["id"]] <= 1 and any(node["id"] in names for _, names, _ in passages)][:18]
    links = []
    for start in range(0, len(focus), group):
        batch = focus[start:start + group]
        selected = {}
        pairs = set()
        for name in batch:
            candidates = [(i, names, line) for i, names, line in passages if name in names]
            # 为每个同框人物保留一段，再由模型判定是否真的有明确关系。
            others = dict.fromkeys(n for _, names, _ in candidates for n in sorted(names - {name}))
            for other in sorted(others, key=lambda other: degree[other])[:4]:
                # 一对只给一段时，那一段没写关系就判 none。取前三段不同场景再让模型看。
                taken = 0
                for i, names, line in candidates:
                    if other not in names or i in selected:
                        continue
                    selected[i] = line
                    taken += 1
                    if taken >= 3:
                        break
                pairs.add(frozenset((name, other)))
        if not selected:
            continue
        user = ("固定幕次：" + " / ".join(graph["stage_names"]) + "\n"
                "只补这些人物的关系：" + "、".join(batch) + "\n"
                "标准人名：" + "、".join(roster) + "\n\n"
                + "\n".join(f"全书{kind}进度约 {i * 100 // max(len(paragraphs), 1)}%：{selected[i]}"
                            for i in sorted(selected)))
        found, _ = G._json_array_call(
            "逐段读取小说" + kind + "中的明确互动。至少一端是本批人物，保留配角之间的关系。"
            "组织名、同场、传闻、玩笑和被否认的身份不能单独作为关系证据。"
            "幕次固定按给出的顺序，只在有事件支持的幕填写标签。只输出 JSON。\n" + TEMPORAL_LINK_HINT,
            user, "links", LINK_ITEMS, max_tokens=max_tokens, verbose=verbose, label="补查人物关系")
        links.extend(link for link in found if isinstance(link, dict) and
                     frozenset((str(link.get("source")), str(link.get("target")))) in pairs)
    if not links:
        return graph
    merged = sanitize_temporal(dict(graph, links=[*graph["links"], *links]), max_nodes=len(nodes))
    if verbose:
        print(f"  补查少边人物：{len(graph['links'])} → {len(merged['links'])} 条关系", flush=True)
    return merged


def window_material(source, forms, half, cap):
    """把某个人的各处出现位置各抓 ±half 字，重叠的合并，总量封顶 cap。"""
    low = source.casefold()
    spans = []
    for form in forms:
        needle = form.casefold()
        start = 0
        while True:
            i = low.find(needle, start)
            if i < 0:
                break
            spans.append((max(0, i - half), min(len(source), i + half)))
            start = i + 1
    if not spans:
        return ""
    spans.sort()
    merged = [list(spans[0])]
    for a, b in spans[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out, total = [], 0
    for a, b in merged:
        piece = source[a:b].strip()
        if not piece:
            continue
        # 出现得密时窗口会连成一整段，单段就可能超上限，必须按剩余额度截断
        room = cap - total
        if room <= 0:
            break
        if len(piece) > room:
            piece = piece[:room]
        out.append(piece)
        total += len(piece)
        if total >= cap:
            break
    return "\n\n".join(out)


def window_patch_links(graph, source, verbose, half=WINDOW_HALF, cap=WINDOW_CAP,
                       min_isolated=WINDOW_MIN_ISOLATED, max_tokens=WINDOW_MAX_TOKENS):
    """孤点按人名抓原文窗口再判一次关系。

    complete_sparse_links 每个配对只取 1 段，模型分不清真关系和恰好同场。
    这里把同一个人各处出现的上下文各抓一段，让模型看到完整对话再判断。
    """
    if not source:
        return graph
    nodes = graph["nodes"]
    degree = {node["id"]: 0 for node in nodes}
    for link in graph["links"]:
        for key in ("source", "target"):
            if link[key] in degree:
                degree[link[key]] += 1
    isolated = [node["id"] for node in nodes if degree[node["id"]] == 0]
    if len(isolated) < min_isolated:
        if verbose:
            print(f"  孤点 {len(isolated)} 人，少于 {min_isolated}，跳过窗口补查", flush=True)
        return graph

    spellings, all_forms = {}, {}
    for node in nodes:
        forms = {node["id"]}
        for alias in node.get("aliases") or []:
            if isinstance(alias, str) and alias.strip():
                forms.add(alias.strip())
        all_forms[node["id"]] = sorted(forms)
        # 单字写法只用于定位窗口，不能用来搜：样本中6 人有 柏/杜/唐/齐/叶/冉，
        # 抓「梁」会把所有姓梁的都算进来。但它仍要留在名单里，否则模型提到此人时会被判为无效。
        spellings[node["id"]] = sorted(f for f in forms if len(f) >= 2)
    by_form = {form.casefold(): name for name, forms in all_forms.items() for form in forms}

    stages = graph.get("stage_names") or DEFAULT_STAGES
    num_stages = len(stages)
    existing = {frozenset((link["source"], link["target"])) for link in graph["links"]}
    added = []
    for name in isolated:
        material = window_material(source, spellings[name], half, cap)
        if not material:
            if verbose:
                print(f"  窗口补查 {name}：原文里找不到，跳过", flush=True)
            continue
        user = ("固定幕次：" + " / ".join(stages) + "\n"
                "只补这个人物的关系：" + name + "\n"
                "标准人名：" + "、".join(sorted(by_form)) + "\n\n"
                + material)
        found, _ = G._json_array_call(
            "逐段读取小说原文中的明确互动。至少一端是本批人物，保留配角之间的关系。"
            "组织名、同场、传闻、玩笑和被否认的身份不能单独作为关系证据。"
            "幕次固定按给出的顺序，只在有事件支持的幕填写标签。只输出 JSON。\n" + TEMPORAL_LINK_HINT,
            user, "links", LINK_ITEMS, max_tokens=max_tokens, verbose=verbose,
            label=f"窗口补查 {name}")
        for link in found:
            if not isinstance(link, dict):
                continue
            s = by_form.get(str(link.get("source") or "").strip().casefold())
            t = by_form.get(str(link.get("target") or "").strip().casefold())
            if not s or not t or s == t or (s != name and t != name):
                continue
            key = frozenset((s, t))
            if key in existing:
                continue
            phases = []
            for rp in (link.get("phases") or [])[:num_stages]:
                if not isinstance(rp, dict):
                    phases.append(dict(NONE_PHASE))
                    continue
                label = str(rp.get("label") or "").strip()
                kind = phase_kind(label, rp.get("kind"), stages)
                if kind not in PHASE_KINDS:
                    kind = NONE_KIND
                phases.append(make_phase(
                    label[:8] if kind != NONE_KIND else "",
                    kind,
                    bool(rp.get("flipped")) and kind != NONE_KIND,
                    str(rp.get("evidence") or "").strip()[:EVIDENCE_MAX]
                    if kind != NONE_KIND else "",
                    rp.get("tags")))
            phases += [dict(NONE_PHASE) for _ in range(num_stages - len(phases))]
            labels = [ph["label"] for ph in phases if ph["kind"] != NONE_KIND and ph["label"]]
            # 过滤一：模型把人列出来了，但说不出是什么关系（实测 55 条里 24 条）
            if not labels:
                continue
            # 过滤二：同一标签重复 3 次以上是退化（实测 5 条，如「一起去农贸市场」×6）
            if len(labels) >= 3 and len(set(labels)) == 1:
                continue
            existing.add(key)
            added.append({"source": s, "target": t, "phases": phases})
    if not added:
        if verbose:
            print("  窗口补查没有新增关系", flush=True)
        return graph
    merged = sanitize_temporal(dict(graph, links=[*graph["links"], *added]), max_nodes=len(nodes))
    if verbose:
        print(f"  窗口补查：{len(graph['links'])} → {len(merged['links'])} 条关系", flush=True)
    return merged


def is_organization(name, source):
    """同一名称同时作为入离职对象和组织下属单位的上级时，排除于人物名单。"""
    n = re.escape(name)
    return bool(source and re.search(r"(?:入职|加入|离开|应聘)" + n, source, re.I)
                and re.search(n + r"(?:的)?(?:总部|董事会|分公司|市场部|企划部|员工|中国区)", source, re.I))


def complete_mapped_roster(raw_graph, notes, source, max_nodes, batch_node, verbose, kind="解说"):
    roster = {}
    for line in notes.splitlines():
        match = re.match(r"\s*(?:[-*]\s*)?人物\s*[:：]\s*([^|｜]+)[|｜]", line)
        if match:
            name = match[1].strip()
            if G.is_plausible_name(name) and not is_organization(name, source):
                roster.setdefault(name.casefold(), name)
    present = human_nodes(raw_graph.get("nodes"))
    known = {name.casefold() for node in present
             for name in [node["id"], *node["aliases"]]}
    lower_source = source.casefold()
    names = [name for key, name in roster.items() if key not in known
             and (not source or key in lower_source)][:max(0, max_nodes - len(present))]
    if not names:
        return raw_graph
    stages = raw_graph.get("stage_names") or DEFAULT_STAGES
    # 每人一档要写满 6 幕小传，一批 8 个人 4000 token 必截断（实测读原文时 5 个人就整批报废，
    # 一次丢掉 10 个人）。这里改成小批 + 大上限，宁可多几次调用也别丢人。
    nodes, _ = G.batch_nodes(
        names, notes, NODE_ITEMS, TEMPORAL_NODE_HINT + " 只使用这组固定幕次：" + " / ".join(stages),
        size=ROSTER_GROUP, verbose=verbose, max_tokens=ROSTER_MAX_TOKENS, kind=kind)
    expected = {name.casefold() for name in names}
    return dict(raw_graph, nodes=[*(raw_graph.get("nodes") or []),
                                  *(node for node in nodes if isinstance(node, dict)
                                    and str(node.get("id", "")).casefold() in expected)])


_RISKY_ROLE = re.compile(r"前[男女]友|前任|父亲|母亲|宠物")


def merge_confirmed_aliases(graph, source):
    """只在原文明确给出称呼时合并重复的英文名节点。"""
    nodes = [node for node in graph.get("nodes") or [] if isinstance(node, dict) and isinstance(node.get("id"), str)]
    indexed = {node["id"].casefold(): node["id"] for node in nodes}
    owners = {}
    for node in nodes:
        name, short = node["id"], node.get("short_name") or ""
        if not isinstance(short, str) or not re.fullmatch(r"[A-Za-z][A-Za-z .-]{1,19}", short):
            continue
        duplicate = indexed.get(short.casefold())
        if not duplicate or duplicate == name:
            continue
        spoken = rf"(?:指了指|指指|指着){re.escape(name)}[：:，, “「\"]{{1,8}}(?:这是|这位是)\s*"
        named = rf"{re.escape(name)}的?英文名(?:是|叫)\s*"
        if re.search(rf"(?:{spoken}|{named}){re.escape(short)}(?![A-Za-z])", source, re.I):
            owners.setdefault(duplicate, []).append(name)
    aliases = {duplicate: candidates[0] for duplicate, candidates in owners.items() if len(candidates) == 1}
    if not aliases:
        return graph
    merged = [dict(node, aliases=[*node.get("aliases", []), *(alias for alias, name in aliases.items()
                                                              if name == node["id"])])
              for node in nodes if node["id"] not in aliases]
    links = [dict(link, source=aliases.get(link.get("source"), link.get("source")),
                  target=aliases.get(link.get("target"), link.get("target")))
             for link in graph.get("links") or [] if isinstance(link, dict)]
    return dict(graph, nodes=merged, links=links)


def grounded_roster(raw_graph, source, verbose):
    """在发布前用原文核对容易被玩笑、亲属称谓和宠物叙述误导的身份。"""
    raw_graph = merge_confirmed_aliases(raw_graph, source)
    nodes = [p for p in raw_graph.get("nodes") or [] if isinstance(p, dict)
             and isinstance(p.get("id"), str) and G.is_plausible_name(p["id"])
             and not is_organization(p["id"], source)]
    protagonist = str(raw_graph.get("protagonist_name") or "").strip()
    if G.is_plausible_name(protagonist) and protagonist in source and not any(
            node["id"] == protagonist for node in human_nodes(nodes)):
        nodes = [node for node in nodes if node["id"] != protagonist]
        nodes.insert(0, {"id": protagonist, "role": "主角", "tier": 2, "weight": 10})
    suspects = [node for node in nodes if _RISKY_ROLE.search(" ".join(
        [str(node.get("role") or ""), *map(str, node.get("aliases") or [])]))][:12]
    lines = source.splitlines()
    evidence = {}
    for node in suspects:
        name = node["id"]
        excerpts = identity_passages(lines, name, limit=3)
        if excerpts:
            evidence[name] = {"candidateRole": node.get("role"), "passages": excerpts}
    if not evidence:
        return dict(raw_graph, nodes=nodes)
    schema = {"type": "object", "properties": {
        "id": {"type": "string", "enum": list(evidence)}, "role": {"type": "string"},
        "kind": {"type": "string", "enum": ["person", "animal", "unclear"]}, "quote": {"type": "string"}},
        "required": ["id", "role", "kind", "quote"], "additionalProperties": False}
    verified, _ = G._json_array_call(
        "校对人物身份，只依据该人名下的原文。直接确认的亲属、朋友或前任身份才写入 role。"
        "分辨玩笑和被否认的关系。对着别人的宠物说话不代表这个人是宠物。"
        "quote 逐字引用一小段直接支持身份的原文，找不到则 kind=unclear 并留空。只输出 JSON。",
        json.dumps(evidence, ensure_ascii=False), "people", schema, max_tokens=1600,
        verbose=verbose, label="原文身份核对")
    checked = {}
    for item in verified:
        if not isinstance(item, dict):
            continue
        name, quote = item.get("id"), item.get("quote")
        if name in evidence and isinstance(quote, str) and len(quote.strip()) >= 3 and any(
                quote.strip() in passage for passage in evidence[name]["passages"]):
            checked[name] = item
    result = []
    for node in nodes:
        name = node["id"]
        item = checked.get(name)
        if item and item.get("kind") == "animal" and name != protagonist:
            continue
        if item and item.get("kind") == "person" and isinstance(item.get("role"), str) and item["role"].strip():
            node = dict(node, role=item["role"], aliases=[])
        elif name in evidence and _RISKY_ROLE.search(str(node.get("role") or "")):
            node = dict(node, role="登场人物", stage_bio=[
                "" if _RISKY_ROLE.search(str(bio)) else bio for bio in node.get("stage_bio") or []])
        result.append(node)
    return dict(raw_graph, nodes=result)


# ---------- 主流程 ----------
def attach_evidence(graph, body, verbose=True):
    """按幕区间在解说/原文里找同时提到双方的句子，回填 phases[].evidence。

    不让模型写证据：12B 只会转述，转述句既不能当出处，也过不了「必须出现在正文」
    这道校验。这里只摘现成句子，找不到就留空，宁缺毋滥。幕区间按正文等分
    （解说本身按时间顺序写），只用于定位，附近找不到再全局兜底。
    """
    if not body:
        return graph
    stages = graph.get("stage_names") or []
    n = max(1, len(stages))
    total = len(body)
    forms = {}
    for node in graph.get("nodes") or []:
        cand = {str(node.get("id") or "")}
        cand.update(a for a in (node.get("aliases") or [])
                    if isinstance(a, str) and len(a) >= 2)
        forms[node["id"]] = [f for f in cand if f]
    hits = []
    for m in SENTENCE_RE.finditer(body):
        sent = m.group().strip()
        if len(sent) < 6:
            continue
        who = {nid for nid, fs in forms.items() if any(f in sent for f in fs)}
        if len(who) >= 2:
            hits.append((m.start(), sent[:EVIDENCE_MAX], who))
    if not hits:
        if verbose:
            print("  证据回填：正文里没有双方同句，全部留空", flush=True)
        return graph

    def pick(a, b, lo, hi):
        best = ""
        for pos, sent, who in hits:
            if pos < lo or pos > hi or a not in who or b not in who:
                continue
            if len(sent) > len(best):
                best = sent
        return best

    filled = total_live = 0
    for link in graph.get("links") or []:
        a, b = link.get("source"), link.get("target")
        for i, ph in enumerate(link.get("phases") or []):
            if ph.get("kind") in (None, NONE_KIND):
                continue
            total_live += 1
            if str(ph.get("evidence") or "").strip():
                filled += 1
                continue
            lo = int(total * i / n * 0.9)
            hi = total if i == n - 1 else int(total * (i + 1) / n * 1.1)
            sent = pick(a, b, lo, hi) or pick(a, b, 0, total)
            if sent:
                ph["evidence"] = sent
                filled += 1
    if verbose:
        rate = (filled * 100.0 / total_live) if total_live else 0.0
        print(f"  证据回填：{filled}/{total_live} 段有原文出处（{rate:.0f}%）", flush=True)
    return graph


def build(recap_path, block_size=BLOCK_CHARS, one_shot=ONE_SHOT_CHARS,
          max_nodes=DEFAULT_MAX_NODES, verbose=True, shard=False,
          batch_node=8, batch_link=5, book_path=None, source_mode="recap",
          patch_group=PATCH_GROUP, patch_tokens=PATCH_MAX_TOKENS,
          window_half=WINDOW_HALF):
    """解说稿 -> 多幕图谱。返回 (graph, 秒, 模式)。

    一次写不下不是终点：改走分批，人物一个不少。

    source_mode="book" 时改读原文抽关系。解说稿只有原文的百分之几且是主角视角，
    配角之间的互动大多不在里面，关系稀疏的根子在这（样本中原文 60 万字、
    解说 3.4 万字，16/25 人无关系）。代价是分块数涨十几倍。
    """
    raw = G.load_recap(recap_path)
    body = G.recap_body(raw)
    source = "\n".join(bookinfo._read_lines_raw(book_path)) if book_path and book_path.is_file() else ""
    if source_mode == "book":
        if not source:
            raise RuntimeError("读原文模式需要 --book 指向真实原文")
        body = source
    kind = "原文" if source_mode == "book" else "解说"
    t0 = time.time()

    def finish(raw_graph, mode):
        if source:
            raw_graph = grounded_roster(raw_graph, source, verbose)
        graph = sanitize_temporal(raw_graph, max_nodes=max_nodes)
        graph = complete_sparse_links(graph, body, verbose, patch_group, patch_tokens, kind)
        if window_half > 0:
            graph = window_patch_links(graph, source, verbose, half=window_half)
        graph = attach_evidence(graph, body, verbose)
        return graph, time.time() - t0, mode

    if shard:
        raw_graph = sharded_build_temporal(body, batch_node, batch_link, verbose)
        return finish(raw_graph, "sharded")

    if len(body) <= one_shot:
        if verbose:
            print(f"  全文 {len(body)} 字，一次喂完")
        graph, _ = reduce_temporal(body, verbose=verbose, max_nodes=max_nodes)
        if graph is not None:
            return finish(graph, "one-shot")
        if verbose:
            print("  → 改走分批生成（人物不减少，只是拆成多次调用）", flush=True)
        raw_graph = sharded_build_temporal(body, batch_node, batch_link, verbose)
        return finish(raw_graph, "sharded")

    blocks = G.chunk_lines(body, block_size) if source_mode == "book" else G.chunk_recap(body, block_size)
    if verbose:
        print(f"  全文 {len(body)} 字，切成 {len(blocks)} 块提炼")
    notes = []
    for i, b in enumerate(blocks):
        text, _ = map_block_temporal(b, i, len(blocks), verbose=verbose, kind=kind)
        notes.append(f"=== 第 {i + 1}/{len(blocks)} 块（位于已提供{kind}约 "
                     f"{int(((i + 0.5) / len(blocks)) * 100)}%） ===\n{text.strip()}")
    notes_text = "\n\n".join(notes)
    graph, _ = reduce_temporal(notes_text, verbose=verbose,
                               max_nodes=max_nodes)
    if graph is None:
        if verbose:
            print("  → 归并也超预算，改走分批生成（人物不减少）", flush=True)
        raw_graph = sharded_build_temporal(body, batch_node, batch_link, verbose)
        return finish(raw_graph, "sharded")
    graph = complete_mapped_roster(graph, notes_text, source, max_nodes, batch_node, verbose, kind)
    return finish(graph, "map-reduce")


def save(stem, graph):
    jp = config.temporal_json_path(stem)
    jp.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: graph[k] for k in ("schema_version", "book_title", "protagonist_name",
                                     "stage_names", "tier_names", "stage_summaries",
                                     "nodes", "links", "protagonist_journey")
               if k in graph}
    if 'coverage' in graph:
        payload['coverage'] = graph['coverage']
    jp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    hp = config.temporal_html_path(stem)
    from panorama_temporal_html import render_temporal_html
    hp.write_text(render_temporal_html(payload, payload.get("book_title") or stem),
                  encoding="utf-8")
    return jp, hp


# ---------- 示例数据：不调模型也能把功能看全 ----------
DEMO_RAW = {
    "book_title": "示例：四幕西幻（不调模型）",
    "protagonist_name": "莱茵哈特",
    "stage_names": ["第一幕·微末初识", "第二幕·副本激变", "第三幕·乱局重逢", "第四幕·终局决战"],
    "tier_names": ["幕后上位与导师层", "中坚骨干层", "核心主角与同辈层"],
    "nodes": [
        {"id": "亚历山大·冯·莱茵哈特", "short_name": "莱茵哈特", "aliases": ["银翼执政官"],
         "faction": "自由同盟", "tier": 2, "weight": 10, "start": 0, "dead_at": 99,
         "role": "青年舰队统帅",
         "stage_bio": ["军校优等生初露锋芒", "边境副本孤军突围", "识破议会阴谋集结旧部", "率同盟赢得终局和平"]},
        {"id": "克劳迪娅·奥古斯都", "short_name": "克劳迪娅", "aliases": [],
         "faction": "帝国枢密院", "tier": 2, "weight": 9, "start": 0, "dead_at": 99,
         "role": "帝国皇女",
         "stage_bio": ["微服游学结识莱茵哈特", "立场对立被迫交锋", "暗中联手清剿极端派", "签署停战盟约"]},
        {"id": "梅林·霍华德伯爵", "short_name": "老伯爵", "aliases": ["守夜人"],
         "faction": "自由同盟", "tier": 0, "weight": 8, "start": 0, "dead_at": 2,
         "role": "同盟元老导师",
         "stage_bio": ["破格提拔莱茵哈特", "掩护主力撤退重伤陨落", "已故", "已故"]},
        {"id": "灰雾引渡人·卡隆", "short_name": "卡隆", "aliases": ["摆渡客"],
         "faction": "迷雾剧场", "tier": 1, "weight": 6, "start": 1, "dead_at": 2,
         "role": "第二幕副本首领",
         "stage_bio": ["尚未登场", "在迷雾星域设局试炼主角", "随副本崩塌退场", "已退场"]},
        {"id": "塞拉菲娜·罗斯柴尔德", "short_name": "塞拉菲娜", "aliases": [],
         "faction": "自由同盟", "tier": 1, "weight": 7, "start": 0, "dead_at": 99,
         "role": "同盟情报官",
         "stage_bio": ["与莱茵哈特同期受训", "护送难民穿越封锁线", "被诬通敌受审", "洗清罪名接管议会"]},
        {"id": "奥托·冯·俾斯麦", "short_name": "奥托", "aliases": ["铁血首相"],
         "faction": "帝国枢密院", "tier": 0, "weight": 7, "start": 0, "dead_at": 99,
         "role": "枢密院议长",
         "stage_bio": ["暗中观察双主角", "签发围剿令", "与主角秘密谈判", "被迫签署停战"]},
        {"id": "伊莎贝拉·德·拉·克鲁兹", "short_name": "伊莎贝拉", "aliases": ["商盟主母"],
         "faction": "商盟", "tier": 1, "weight": 6, "start": 1, "dead_at": 99,
         "role": "横跨两国的商人",
         "stage_bio": ["尚未登场", "向双方同时出售军情", "押注主角一方", "掌控战后航道"]},
        {"id": "无名囚徒", "short_name": "囚徒", "aliases": [],
         "faction": "迷雾剧场", "tier": 2, "weight": 4, "start": 2, "dead_at": 3,
         "role": "第三幕的关键证人",
         "stage_bio": ["尚未登场", "尚未登场", "在狱中交出密档", "作证后遇刺"]},
    ],
    "links": [
        {"source": "亚历山大·冯·莱茵哈特", "target": "克劳迪娅·奥古斯都", "phases": [
            {"label": "游学知己", "kind": "ally", "flipped": False},
            {"label": "阵营敌对交战", "kind": "rival", "flipped": True},
            {"label": "秘密结盟锄奸", "kind": "ally", "flipped": True},
            {"label": "终局生死伴侣", "kind": "love", "flipped": True}]},
        {"source": "亚历山大·冯·莱茵哈特", "target": "梅林·霍华德伯爵", "phases": [
            {"label": "忘年恩师", "kind": "ally", "flipped": False},
            {"label": "舍命托付遗志", "kind": "ally", "flipped": False},
            {"label": "", "kind": "none", "flipped": False},
            {"label": "", "kind": "none", "flipped": False}]},
        {"source": "亚历山大·冯·莱茵哈特", "target": "灰雾引渡人·卡隆", "phases": [
            {"label": "", "kind": "none", "flipped": False},
            {"label": "死局博弈", "kind": "rival", "flipped": True},
            {"label": "", "kind": "none", "flipped": False},
            {"label": "", "kind": "none", "flipped": False}]},
        {"source": "克劳迪娅·奥古斯都", "target": "奥托·冯·俾斯麦", "phases": [
            {"label": "叔侄", "kind": "clan", "flipped": False},
            {"label": "被迫听命", "kind": "clan", "flipped": False},
            {"label": "软禁夺权", "kind": "rival", "flipped": True},
            {"label": "交还权柄", "kind": "clan", "flipped": True}]},
        {"source": "亚历山大·冯·莱茵哈特", "target": "塞拉菲娜·罗斯柴尔德", "phases": [
            {"label": "同窗袍泽", "kind": "ally", "flipped": False},
            {"label": "并肩突围", "kind": "ally", "flipped": False},
            {"label": "被指通敌", "kind": "rival", "flipped": True},
            {"label": "沉冤得雪", "kind": "ally", "flipped": True}]},
        {"source": "伊莎贝拉·德·拉·克鲁兹", "target": "奥托·冯·俾斯麦", "phases": [
            {"label": "", "kind": "none", "flipped": False},
            {"label": "军情买卖", "kind": "ally", "flipped": False},
            {"label": "坐地起价", "kind": "ally", "flipped": False},
            {"label": "断航反目", "kind": "rival", "flipped": True}]},
        {"source": "无名囚徒", "target": "塞拉菲娜·罗斯柴尔德", "phases": [
            {"label": "", "kind": "none", "flipped": False},
            {"label": "", "kind": "none", "flipped": False},
            {"label": "狱中证人", "kind": "ally", "flipped": False},
            {"label": "证人遇刺", "kind": "ally", "flipped": False}]},
    ],
    "protagonist_journey": [
        {"rank_short": "军校生", "rank_full": "银翼军校 · 优等学员", "level": 2, "stage_idx": 0,
         "event_title": "毕业演武以一敌三，被老伯爵破格收入银翼舰队",
         "plot_summary": "演武场上顶撞贵族子弟险些除名，老伯爵当众点名保下，直接授予旗舰见习官。",
         "allies": [{"name": "老伯爵（同盟元老）", "note": "当众保荐破格提拔",
                     "flipped": False, "out": False}],
         "rivals": [{"name": "奥托（枢密院议长）", "note": "暗中记名列入观察名单",
                     "flipped": False, "out": False}]},
        {"rank_short": "边境舰长", "rank_full": "自由同盟 · 边境分舰队舰长", "level": 5, "stage_idx": 1,
         "event_title": "迷雾星域孤军突围，拿回失联舰队残部",
         "plot_summary": "副本首领卡隆设局试炼，莱茵哈特以残舰诱敌反包围，救回三成残部，一战成名。",
         "allies": [{"name": "塞拉菲娜（情报官）", "note": "截获航道情报助其突围",
                     "flipped": False, "out": False}],
         "rivals": [{"name": "卡隆（副本首领）", "note": "设局诱杀未果随副本退场",
                     "flipped": False, "out": True}]},
        {"rank_short": "后勤参议", "rank_full": "同盟本部 · 后勤参议（明升暗降）", "level": 3, "stage_idx": 2,
         "event_title": "功高震主被调离前线，冷板凳上查出议会贪腐链",
         "plot_summary": "老伯爵阵亡后失去庇护，被以「历练」名义调去后勤；他借军需账册反查，掌握极端派通敌铁证。",
         "allies": [{"name": "塞拉菲娜（受审同僚）", "note": "狱中递出关键账册",
                     "flipped": False, "out": False}],
         "rivals": [{"name": "奥托（前庇护者）", "note": "由默许转为削权打压",
                     "flipped": True, "out": False},
                    {"name": "伊莎贝拉（商盟主母）", "note": "断供军需逼其低头",
                     "flipped": True, "out": False}]},
        {"rank_short": "同盟统帅", "rank_full": "自由同盟 · 全军统帅", "level": 10, "stage_idx": 3,
         "event_title": "集结旧部清算通敌议会，率同盟赢得终局和平",
         "plot_summary": "以通敌铁证逼枢密院摊牌，联合皇女清剿极端派；战后主导停战盟约，接管同盟军权。",
         "allies": [{"name": "克劳迪娅（帝国皇女）", "note": "联手锄奸签署停战",
                     "flipped": True, "out": False},
                    {"name": "塞拉菲娜（议会接管人）", "note": "洗清罪名接管议会",
                     "flipped": False, "out": False}],
         "rivals": [{"name": "奥托（被迫停战）", "note": "权柄交还后退出中枢",
                     "flipped": False, "out": True}]},
    ],
}


def demo_graph():
    return sanitize_temporal(DEMO_RAW)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--book", default="", help="原文路径，用于推导书名与输出目录")
    ap.add_argument("--recap", default="", help="解说稿路径；默认 输出/<书名>/<书名>_解说.md")
    ap.add_argument("--block", type=int, default=BLOCK_CHARS)
    ap.add_argument("--one-shot", type=int, default=ONE_SHOT_CHARS)
    ap.add_argument("--max-nodes", type=int, default=DEFAULT_MAX_NODES)
    ap.add_argument("--shard", action="store_true",
                    help="强制分批生成（元信息/名单/人物批/关系批），人多时用")
    ap.add_argument("--batch-nodes", type=int, default=8)
    ap.add_argument("--batch-links", type=int, default=5)
    ap.add_argument("--source", choices=("recap", "book"), default="recap",
                    help="抽关系的材料：recap 解说稿（默认，快）；book 原文（慢十几倍，配角关系更全）")
    ap.add_argument("--patch-group", type=int, default=PATCH_GROUP,
                    help="补查少边人物每批人数")
    ap.add_argument("--patch-tokens", type=int, default=PATCH_MAX_TOKENS,
                    help="补查少边人物单次输出上限；太小会整批截断")
    ap.add_argument("--window-half", type=int, default=WINDOW_HALF,
                    help="孤点按人名抓原文上下多少字；0 关闭窗口补查")
    ap.add_argument("--no-pair-patch", action="store_true",
                    help="关闭对补查（默认开：图上没边但原文同框的人物对，回原文判一次）")
    ap.add_argument("--no-alias-merge", action="store_true",
                    help="关闭别名归一化（默认开：候选对交本地模型裁决，防同一人被拆成两个节点）")
    ap.add_argument("--alias-calls", type=int, default=3, help="别名裁决最多调几次模型")
    ap.add_argument("--pair-hits", type=int, default=5, help="对补查的原文同框次数门槛")
    ap.add_argument("--pair-max", type=int, default=16, help="对补查最多处理多少组人物对")
    ap.add_argument("--out", default="", help="--demo 时的输出 HTML 路径")
    ap.add_argument("--dry-run", action="store_true", help="只打印分块，不调模型")
    ap.add_argument("--demo", action="store_true", help="用内置示例数据出一张图，不调模型")
    args = ap.parse_args()

    if args.demo:
        graph = demo_graph()
        out = Path(args.out) if args.out else (config.OUT_DIR / "多幕示例.html")
        out.parent.mkdir(parents=True, exist_ok=True)
        from panorama_temporal_html import render_temporal_html
        out.write_text(render_temporal_html(graph, graph["book_title"]), encoding="utf-8")
        print(f"示例图：{out.resolve()}")
        return

    if not args.book:
        raise SystemExit("要么给 --book，要么用 --demo 看示例。")
    book = Path(args.book)
    stem = book.stem
    recap = G.find_recap(stem, args.recap)
    if recap is None:
        raise SystemExit(
            f"找不到解说稿：{config.out_path(stem)}\n"
            f"这个方案读的是已经写好的解说，先跑一遍解说再来。")
    body = G.recap_body(G.load_recap(recap))
    if args.source == "book":
        body = "\n".join(bookinfo._read_lines_raw(book))
        print(f"解说稿：{recap}（本次改读原文）\n原文 {len(body)} 字")
    else:
        print(f"解说稿：{recap}\n正文 {len(body)} 字")
    if args.dry_run:
        if len(body) <= args.one_shot:
            print("模式：一次成图（不分块）")
        else:
            blocks = (G.chunk_lines(body, args.block) if args.source == "book"
                      else G.chunk_recap(body, args.block))
            print(f"模式：分块提炼，{len(blocks)} 块")
            for i, b in enumerate(blocks):
                print(f"  {G.block_label(i, len(blocks))} {len(b)} 字")
        return

    scope = narrative_scope.snapshot(recap)
    graph, sec, mode = build(recap, args.block, args.one_shot,
                             args.max_nodes, shard=args.shard,
                             batch_node=args.batch_nodes,
                             batch_link=args.batch_links, book_path=book,
                             source_mode=args.source,
                             patch_group=args.patch_group,
                             patch_tokens=args.patch_tokens,
                             window_half=args.window_half)
    if graph["stats"]["nodes"] < 3:
        raise SystemExit(
            f"只拿到 {graph['stats']['nodes']} 个人，不出图。\n"
            "多半是模型没按 schema 出 nodes，或少给 --max-nodes。先看日志里 finish 值。")
    if scope != narrative_scope.snapshot(recap):
        raise SystemExit('生成关系期间解说输入有变动，请重新生成。')
    graph['coverage'] = scope
    if not args.no_alias_merge:
        try:
            from kg_enhance.alias_norm import run_alias_normalization_pipeline
            from kg_enhance.llm_client import make_local_caller
            before = len(graph["nodes"])
            graph, _ledger = run_alias_normalization_pipeline(
                graph_data=graph,
                novel_path=book if book.is_file() else None,
                output_dir=config.temporal_json_path(stem).parent,
                llm_call=make_local_caller(max_tokens=600),
                batch_size=10,
                max_calls=args.alias_calls,
            )
            merged = before - len(graph["nodes"])
            print(f"  别名归一化：{before} → {len(graph['nodes'])} 人（合并 {merged} 个）", flush=True)
        except Exception as exc:      # 裁决服务没起时保守跳过，不影响主流程
            print(f"  别名归一化跳过：{exc}", flush=True)
    if not args.no_pair_patch:
        try:
            import link_patch
            src = "\n".join(bookinfo._read_lines_raw(book)) if book.is_file() else ""
            if src:
                forms = link_patch.forms_of(graph)
                existing = {frozenset((l["source"], l["target"])) for l in graph["links"]}
                pairs = link_patch.find_pairs(src, forms, existing, args.pair_hits)[:args.pair_max]
                if pairs:
                    print(f"  对补查候选 {len(pairs)} 组", flush=True)
                    graph, extra = link_patch.patch_graph(graph, src, pairs)
                    print(f"  对补查：新增 {len(extra)} 条关系", flush=True)
        except Exception as exc:      # 补查是加分项，不该连累主流程
            print(f"  对补查失败（关系图照常落盘）：{exc}")
    jp, hp = save(stem, graph)
    try:
        import place_extract
        place_extract.extract(stem, body, graph["stage_names"],
                              book_path=book, recap_path=recap)
    except Exception as exc:      # 地点是加分项，不该连累关系图
        print(f"  地点抽取失败（关系图已落盘）：{exc}")
    st = graph["stats"]
    print(f"\n{'=' * 52}")
    print(f"模式 {mode} · {sec:.0f}s")
    print(f"{len(graph['stage_names'])} 幕 · 人物 {st['nodes']} · 关系 {st['links']} "
          f"· 晋升站 {st['steps']} · 丢弃 {st['dropped']}")
    print(f"数据 {jp}")
    print(f"图   {hp}")


if __name__ == "__main__":
    main()
