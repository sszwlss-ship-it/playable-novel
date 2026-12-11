# -*- coding: utf-8 -*-
"""人物图谱的公共底座：读解说稿、调模型、分批、合并。

**这里没有入口，也没有产物。** 唯一的使用方是 `panorama_temporal.py`
（多幕人物全景图，菜单 [5]），它 import 本模块后自己组织 build / sanitize / save。

历史
----
这里原本是 `panorama.py`，即 v1 全景图（一张静态图，人物 + 当前关系）。
2026-12-03 用户确认多幕版可用、只要一个关系功能，v1 的
`PANORAMA_SCHEMA` / `map_block` / `reduce_graph` / `sanitize` / `sharded_build`
/ `build` / `save` / `main` 连同 `panorama_html.py` 一并删除，
只留下被多幕版复用的这十几个函数，改名为 `graph_core`。
同一天 `relations.py`（逐窗读原文的旧方案）整份删除。

剩下的都是与「哪一版图谱」无关的东西：解说稿怎么读、模型怎么调、
输出撞上限怎么抢救、500 人怎么分批建档。换一版图谱照样能用。

用法（只有库，没有 CLI）
------------------------
    import graph_core as G
    body = G.recap_body(G.load_recap(path))
    text, sec, fin = G.call(config.BASE, config.MODEL_NAME, msgs, schema=MY_SCHEMA)
"""
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import config     # noqa: E402

# 超过这个字数就分块提炼，否则一次喂完。
# 3 万字 ≈ 模型能在一屏上下文里看到全书前因后果；再长注意力会散。
ONE_SHOT_CHARS = 30000
BLOCK_CHARS = 18000
TEMPERATURE = 0.0


# ---------- 解说稿读取与分块 ----------
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_DIGITS = re.compile(r"(\d+)")
RECAP_SUFFIXES = (".md", ".txt")


def _natural_key(path):
    """自然数序：第 2 集排在 第 10 集前面。

    普通 sorted 会按字符比，1, 10, 2 —— 分集解说稿一旦超过 9 集顺序就全乱。
    数字段转成 (0, int)，文字段转成 (1, str)，两类不会互相比较。
    """
    return [(0, int(x)) if x.isdigit() else (1, x.lower())
            for x in _DIGITS.split(path.name)]


def recap_files(path):
    """解说稿来源：单文件原样返回；目录按自然数序取其中的 .md/.txt。

    目录输入是开发手册 §1 的硬要求（分集解说稿），空目录报错而不是
    静默返回空文本——空解说稿会一路走到「名单为空」才停，那时已经很难看出根因。
    """
    p = Path(path)
    if not p.is_dir():
        return [p]
    files = [f for f in p.iterdir()
             if f.is_file() and f.suffix.lower() in RECAP_SUFFIXES]
    if not files:
        raise FileNotFoundError(f"解说稿目录里没有 .md/.txt 文件：{p}")
    return sorted(files, key=_natural_key)


def load_recap(path):
    """读解说稿，去掉 HTML 注释（chunk 标记、切片参数），保留正文与片标题。

    path 可以是单个文件，也可以是分集解说目录；目录会按自然数序拼接。
    """
    text = "\n\n".join(f.read_text(encoding="utf-8", errors="ignore")
                       for f in recap_files(path))
    text = COMMENT_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def recap_body(text):
    """去掉一级标题和片号标题，只留剧情正文。分块和喂模型都用它。"""
    lines = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("#"):
            continue
        lines.append(ln)
    out = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def chunk_recap(text, size=BLOCK_CHARS):
    """按段落边界切块，不按字符硬切——硬切会把一句话劈成两半。"""
    paras = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    blocks, cur = [], ""
    for p in paras:
        if cur and len(cur) + len(p) + 2 > size:
            blocks.append(cur.strip())
            cur = p
        else:
            cur = (cur + "\n\n" + p).strip() if cur else p
    if cur.strip():
        blocks.append(cur.strip())
    return blocks


def chunk_lines(text, size=BLOCK_CHARS):
    """按行切块，给原文用。

    网文 txt 用单换行分段、几乎没有空行，
    走 chunk_recap 会把 60 万字切成一块，一次喂给模型直接超上下文。
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    blocks, cur = [], ""
    for ln in lines:
        if cur and len(cur) + len(ln) + 1 > size:
            blocks.append(cur.strip())
            cur = ln
        else:
            cur = (cur + "\n" + ln) if cur else ln
    if cur.strip():
        blocks.append(cur.strip())
    return blocks


def block_label(i, n):
    return f"第 {i + 1}/{n} 块"


# ---------- 模型调用 ----------
def call(base, model, msgs, max_tokens=1500, retries=2, timeout=1800,
         schema=None, temperature=TEMPERATURE, opener=None):
    """结构化调用。schema 为 None 时走纯文本。

    llama-server 的 response_format 因版本而异：json_schema 不被支持时
    自动退到 json_object，两者都不行就退到纯文本（由调用方解析）。

    返回 (正文, 秒, finish_reason)。**第三位是 finish_reason**，
    不是 token 数——与 run_novel.call 的第三位语义不同，别混用。
    """
    body = {"model": model, "messages": msgs, "max_tokens": max_tokens,
            "temperature": temperature, "stream": False,
            "chat_template_kwargs": {"enable_thinking": False}}
    if schema is not None:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "graph", "schema": schema, "strict": True},
        }
    data = json.dumps(body).encode("utf-8")
    err = None
    t0 = time.time()
    open_request = opener.open if opener else urllib.request.urlopen
    for i in range(retries):
        try:
            req = urllib.request.Request(
                base, data=data, headers={"Content-Type": "application/json"})
            with open_request(req, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8"))
            ch = d["choices"][0]
            return ((ch["message"].get("content") or "").strip(),
                    time.time() - t0, ch.get("finish_reason"))
        except Exception as e:                     # noqa: BLE001
            err = e
            if i < retries - 1:
                time.sleep(3 * (i + 1))
    raise RuntimeError(str(err))


def parse_json_reply(text):
    """从回复里取出 JSON 对象。结构化输出正常时 text 就是 JSON；
    模型偶尔会包 ``` 或加前言，这里兜底。"""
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


def salvage_json(text):
    """输出撞到 max_tokens 被砍断时，尽量捞出已经写完整的条目。

    模型不会先收尾再停，JSON 会在半句里断掉，直接解析只会抛
    `Expecting ',' delimiter`，用户看到的是一整页 traceback。
    这里按括号栈找到**最后一个完整的顶层数组元素**，补上 ]} 再解析：
    能出多少人就出多少人，出不了的由调用方按人数门槛决定停不停。
    捞不出来就照抛，不装成功。
    """
    s = (text or "").strip()
    start = s.find("{")
    if start < 0:
        raise ValueError("回复里没有 JSON 对象：" + s[:120])
    s = s[start:]
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass

    stack, in_str, esc = [], False, False
    cut = None
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "[{":
            stack.append(ch)
        elif ch in "]}":
            if not stack:
                break
            stack.pop()
            # 关掉的是「根对象里的数组」中的一个元素，就是一个安全落点
            if ch == "}" and stack == ["{", "["]:
                cut = i + 1
    if cut is None:
        raise ValueError("截断发生在第一个完整条目之前，无法抢救：" + s[:120])
    return json.loads(s[:cut] + "]}")


def direct_graph(msgs, max_tokens=8000, schema=None, verbose=True):
    """一次调用的整图。撞输出上限就返回 (None, 秒)，交给调用方改走分批。

    **不缩人数。** 一次写不下 500 人就分批写，而不是只写 20 个人当交差。
    """
    text, sec, fin = call(config.BASE, config.MODEL_NAME, msgs,
                          max_tokens=max_tokens, schema=schema)
    if fin == "length":
        if verbose:
            print(f"  ⚠ 一次输出撞到 max_tokens（已写 {len(text)} 字）", flush=True)
        return None, sec
    return parse_json_reply(text), sec


# ---------- 分批生成：500 人也照建，不靠减人头 ----------
ROSTER_SCHEMA = {
    "type": "object",
    "properties": {"names": {"type": "array", "items": {"type": "string", "maxLength": 16}}},
    "required": ["names"],
    "additionalProperties": False,
}

ROSTER_SYSTEM = (
    "你是人物关系图谱整理器。只输出 JSON。\n"
    "任务：列出这部小说里所有**有名有姓、推动过剧情**的人物，包括次要但立得住的；\n"
    "纯路人、普通宠物、群体称谓、组织和地名不要。同一人的别名并到最常用的本名。\n"
    "只给名字，不要关系、不要描述。名单必须全——它是后续分批建档的总名单，漏掉的补不回来。"
)


def roster_names(body, verbose=True):
    """全书解说 -> 总名单。名字便宜，一次调用就能拿全。"""
    msgs = [
        {"role": "system", "content": ROSTER_SYSTEM},
        {"role": "user", "content": f"以下是全书剧情解说：\n\n{body}"},
    ]
    text, sec, fin = call(config.BASE, config.MODEL_NAME, msgs,
                          max_tokens=6000, schema=ROSTER_SCHEMA)
    if fin == "length":
        if verbose:
            print("  ⚠ 名单被截断（名字数组没有对象边界），按已写出的名字继续",
                  flush=True)
        raw = [n for n in re.findall(r'"([^"\\]{1,16})"', text) if n != "names"]
    else:
        raw = list(parse_json_reply(text).get("names") or [])

    seen, names = set(), []
    for n in raw:
        n = str(n).strip()
        if n and n not in seen and is_plausible_name(n):
            seen.add(n)
            names.append(n)
    if verbose:
        print(f"  名单：{len(names)} 人 · {sec:.0f}s", flush=True)
    return names, sec


def _json_array_call(system, user, key, items_schema, max_tokens=4000,
                     verbose=True, label=""):
    """一次调用拿一个对象数组。批内被截断就抢救这个批，不连累别的批。

    抢救失败时返回空列表而不是抛错：一个批挂了不该让整张图归零。
    调用方拿到 [] 后自行决定要不要停（人数门槛由 sanitize 那边管）。
    """
    schema = {
        "type": "object",
        "properties": {key: {"type": "array", "items": items_schema}},
        "required": [key],
        "additionalProperties": False,
    }
    msgs = [{"role": "system", "content": system},
            {"role": "user", "content": user}]
    text, sec, fin = call(config.BASE, config.MODEL_NAME, msgs,
                          max_tokens=max_tokens, schema=schema)
    if fin == "length":
        if verbose:
            print(f"  ⚠ {label} 被截断，保留完整条目", flush=True)
        try:
            data = salvage_json(text)
        except ValueError:
            if verbose:
                print(f"  ⚠ {label} 连一个完整条目都没有，跳过这一批", flush=True)
            return [], sec
    else:
        data = parse_json_reply(text)
    return list(data.get(key) or []), sec


def batch_nodes(names, body, node_items, hint, size=12, verbose=True, max_tokens=4000, kind="解说"):
    """按批为指定人物建档。每批只输出点名的人，输出小，写不满。"""
    out, total = [], 0.0
    chunks = [names[i:i + size] for i in range(0, len(names), size)]
    for k, chunk in enumerate(chunks):
        system = ("你从小说" + kind + "里为**指定人物**建档。只输出 JSON。\n"
                  "只输出下面点到的人，一个都不许多；" + kind + "里没提到的人跳过，不要编。\n"
                  + hint)
        user = ("本批只建这些人：" + "、".join(chunk) + "\n\n"
                "以下是全书" + kind + "：\n\n" + body)
        got, sec = _json_array_call(system, user, "nodes", node_items,
                                    max_tokens=max_tokens, verbose=verbose,
                                    label=f"人物批 {k + 1}/{len(chunks)}")
        out.extend(got)
        total += sec
        if verbose:
            print(f"  人物批 {k + 1}/{len(chunks)}：{len(chunk)} 人 -> "
                  f"{len(got)} 条", flush=True)
    return out, total


def batch_links(names, body, link_items, hint, size=8, verbose=True):
    """按批抽关系。每批指定若干 source，只输出与这些人有关的关系。"""
    out, total = [], 0.0
    chunks = [names[i:i + size] for i in range(0, len(names), size)]
    for k, chunk in enumerate(chunks):
        system = ("你从小说解说里整理**指定人物**与其他人的关系。只输出 JSON。\n"
                  "source 必须是下面点名的人；target 必须是有名有姓的人物；\n"
                  "只写解说里明确提到的关系，不要编。\n" + hint)
        user = ("本批只抽这些人作为 source：" + "、".join(chunk) + "\n\n"
                "以下是全书剧情解说：\n\n" + body)
        got, sec = _json_array_call(system, user, "links", link_items,
                                    max_tokens=5000, verbose=verbose,
                                    label=f"关系批 {k + 1}/{len(chunks)}")
        out.extend(got)
        total += sec
        if verbose:
            print(f"  关系批 {k + 1}/{len(chunks)}：{len(chunk)} 人 -> "
                  f"{len(got)} 条", flush=True)
    return out, total


def merge_shards(nodes_raw, links_raw):
    """各批结果合并。节点按 id 去重，关系按 (source,target,relation) 去重。"""
    nodes, order = {}, []
    for n in nodes_raw:
        if not isinstance(n, dict):
            continue
        nid = str(n.get("id") or "").strip()
        if not nid:
            continue
        if nid not in nodes:
            order.append(nid)
        nodes[nid] = n
    links, seen = [], set()
    for e in links_raw:
        if not isinstance(e, dict):
            continue
        s = str(e.get("source") or "").strip()
        t = str(e.get("target") or "").strip()
        if not s or not t or s == t:
            continue
        key = (s, t, str(e.get("relation") or e.get("phases") or ""))
        if key in seen:
            continue
        seen.add(key)
        links.append(e)
    return {"nodes": [nodes[i] for i in order], "links": links}


# ---------- 清洗 ----------
def is_plausible_name(name):
    """人名粗筛：挡掉第一人称、泛称和明显的长描述。

    只做粗筛，细判在各版 sanitize 里。比已删除的 relations.is_valid_name 松：
    那条卡 6 字、禁「的」，会把「亚历山大·冯·莱茵哈特」这类长译名挡掉。
    """
    n = (name or "").strip()
    if not n or len(n) > 12:
        return False
    if n in {"我", "我们", "你们", "他们", "众人", "某人", "那女人"}:
        return False
    return bool(re.search(r"[一-鿿A-Za-z]", n))


# ---------- 主流程辅助 ----------
def find_recap(stem, explicit=""):
    if explicit:
        p = Path(explicit)
        return p if p.exists() else None
    p = config.out_path(stem)
    return p if p.exists() else None
