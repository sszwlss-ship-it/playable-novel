# -*- coding: utf-8 -*-
"""v3 关系页渲染器：读「人物关系-多幕.json」，产单文件零外链 HTML。

用法：
    python render.py                # 渲染 输出/ 下所有书 + 一份示例世界
    python render.py <书目录名>      # 只渲染一本

数据侧完全复用生产链路：public_graph 脱敏 + classify_links 补关系类型，
只读 src/，不改 src/。样式来自 前端展示-v3/assets/，渲染时内联。
"""
import base64
import html as _html
import io
import json
import os
import random
import re
import sys
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
V3 = HERE.parent
ROOT = V3.parent
sys.path.insert(0, str(ROOT / "src"))

from character_data import public_graph          # noqa: E402
from relationship_kind import classify_links     # noqa: E402

TEMPLATE = HERE / "template.html"
ASSETS = V3 / "assets"
OUT_DIR = HERE / "out"
OUT_ROOT = ROOT / "输出"

PAYLOAD_KEYS = ("book_title", "protagonist_name", "stage_names", "tier_names",
                "nodes", "links", "protagonist_journey", "coverage", "shura_fields")


def font_faces():
    """思源宋体子集内联：单文件零外链，字体与 前端展示 对齐。"""
    faces = []
    base = ASSETS / "vendor" / "fonts"
    for weight, name in ((400, "NotoSerifSC-subset-regular.woff2"),
                         (700, "NotoSerifSC-subset-bold.woff2")):
        path = base / name
        if not path.exists():
            continue
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        faces.append(
            '@font-face { font-family: "Noto Serif CJK SC"; '
            'src: url(data:font/woff2;base64,%s) format("woff2"); '
            'font-weight: %d; font-style: normal; font-display: swap; }'
            % (b64, weight))
    return "\n".join(faces)


def tokens():
    """基础令牌 + 关系页令牌。tokens.css 里的 @font-face 用相对 url，必须剥掉。"""
    base = (ASSETS / "tokens.css").read_text(encoding="utf-8")
    base = re.sub(r"@font-face\s*\{[^}]*\}", "", base)
    relation = (ASSETS / "tokens-relation.css").read_text(encoding="utf-8")
    components = (ASSETS / "components.css").read_text(encoding="utf-8")
    return base + "\n" + relation, components


def clean_title(raw):
    """书名常被模型带上「（基于剧情材料）」这类说明后缀，展示时去掉。"""
    text = re.sub(r"[（(]\s*(基于|依据|根据|取材)[^）)]*[）)]\s*$", "", str(raw or "")).strip()
    return text or "人物关系图谱"


def demo_graph():
    """结构与真实数据一致的示例世界：8 势力 × 6 幕 × 40 人，有反转、有三角。"""
    rnd = random.Random(20261208)
    stages = ["集结", "启程", "勘测", "会合", "修复", "返航"]
    tiers = ["协调层", "执行层", "见习层"]
    cast = []
    for group in ("测绘", "通讯", "设备", "物资", "航行", "医疗", "气象", "联络"):
        roles = ["队长", "记录员", "工程师", "观察员", "学员"]
        cast.append((group, [group + role for role in roles], roles))
    prot = cast[0][1][0]
    nodes = []
    for fname, names, roles in cast:
        for i, name in enumerate(names):
            start = 0 if i < 2 else rnd.choice([0, 0, 1, 2])
            dead = 99 if i < 3 else rnd.choice([99, 99, 3, 4, 5])
            tier = 0 if i == 0 else (1 if i < 3 else 2)
            bio = []
            for s in range(len(stages)):
                if s < start or s >= dead:
                    bio.append("暂无本幕记录")
                else:
                    bio.append("%s在第%d幕的处境。" % (name, s + 1))
            nodes.append({
                "id": name,
                "short_name": name,
                "aliases": [],
                "faction": fname,
                "tier": tier,
                "weight": max(1, 9 - i * 2),
                "start": start,
                "dead_at": dead,
                "role": roles[i],
                "stage_bio": bio,
            })

    labels = {
        "clan": ["父子", "兄弟", "宗亲", "母女"],
        "ally": ["同盟", "合作", "庇护", "同窗"],
        "love": ["夫妻", "暗恋", "婚约", "相好"],
        "rival": ["敌对", "竞争", "仇怨", "猜忌"],
    }
    kinds = ["clan", "ally", "love", "rival"]
    by_id = {n["id"]: n for n in nodes}

    def phases_for(a, b):
        na, nb = by_id[a], by_id[b]
        base = rnd.choice(kinds)
        out, prev = [], None
        for s in range(len(stages)):
            if s < max(na["start"], nb["start"]) or s >= min(na["dead_at"], nb["dead_at"]):
                out.append({"label": "", "kind": "none", "flipped": False})
                continue
            if rnd.random() < 0.22:
                out.append({"label": "", "kind": "none", "flipped": False})
                prev = None
                continue
            kind = base if prev is None else rnd.choice([base, base, rnd.choice(kinds)])
            flipped = prev is not None and kind != prev
            out.append({
                "label": rnd.choice(labels[kind]),
                "kind": kind,
                "flipped": flipped,
                "evidence": "示例依据：第 %d 幕原文片段。" % (s + 1),
            })
            prev = kind
        return out

    links, seen = [], set()

    def add(a, b):
        if a == b:
            return
        key = tuple(sorted([a, b]))
        if key in seen:
            return
        seen.add(key)
        links.append({"source": a, "target": b, "phases": phases_for(a, b)})

    ids = [n["id"] for n in nodes]
    for n in nodes:
        if n["id"] != prot and rnd.random() < 0.8:
            add(prot, n["id"])
    for _ in range(70):
        a, b = rnd.sample(ids, 2)
        add(a, b)

    journey = []
    ranks = ["见习员", "值班员", "记录员", "副队长", "队长", "领航员", "协调员", "总指挥"]
    for i, rank in enumerate(ranks):
        journey.append({
            "rank_short": rank,
            "rank_full": rank,
            "level": min(10, 2 + i),
            "stage_idx": min(len(stages) - 1, i * len(stages) // len(ranks)),
            "event_title": rank,
            "plot_summary": "第 %d 站：%s，示例剧情摘要。" % (i + 1, rank),
            "allies": [{"name": rnd.choice(ids), "note": "助力", "flipped": False, "out": False}],
            "rivals": [{"name": rnd.choice(ids), "note": "阻力", "flipped": False, "out": False}],
        })

    return {
        "book_title": "示例世界",
        "protagonist_name": prot,
        "stage_names": stages,
        "tier_names": tiers,
        "nodes": nodes,
        "links": links,
        "protagonist_journey": journey,
    }


def nav_links(book_id=""):
    """生产端导航：回图书馆 + 同书的情感矩阵/世界观。离线快照（无 book_id）不注入。"""
    if not book_id:
        return ""
    quoted = quote(book_id, safe="")
    return ('<a class="btn btn-outline btn-sm" href="/qc/%s" target="_top" rel="noopener">情感矩阵</a>'
            '<a class="btn btn-outline btn-sm" href="/worldview/%s" target="_top" rel="noopener">世界观</a>'
            '<a class="btn btn-outline btn-sm" href="/" id="ui-back" target="_top" rel="noopener">回到图书馆</a>'
            % (quoted, quoted))


def build_page(graph, notice="", book_id=""):
    """把图数据渲染成 v3 关系页 HTML 字符串，不落盘。

    生产端 `/graphs/<书>` 按需渲染走的就是这个函数（见 src/relation_v3_html.py），
    所以这里不能有写文件、清目录之类的副作用。
    """
    graph = public_graph(graph)
    graph["links"] = classify_links(graph.get("links"))
    # 修罗场只在渲染时算（纯本地 <15ms），不落盘、不影响生产链路
    try:
        from kg_enhance.shura_miner import annotate_tensions_and_mine_shura
        graph["shura_fields"] = annotate_tensions_and_mine_shura(graph)
    except Exception:
        graph["shura_fields"] = []

    payload = {k: graph.get(k) or ([] if k in ("stage_names", "tier_names", "nodes",
                                               "links", "protagonist_journey",
                                               "shura_fields") else
                                   ({} if k == "coverage" else ""))
               for k in PAYLOAD_KEYS}
    payload["book_title"] = clean_title(payload["book_title"])
    # </script> 会提前关掉数据块；JSON 里所有 </ 都拆开
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    tok, comp = tokens()
    page = TEMPLATE.read_text(encoding="utf-8")
    page = (page
            .replace("/*__FONT_FACES__*/", font_faces())
            .replace("/*__TOKENS__*/", tok)
            .replace("/*__COMPONENTS__*/", comp)
            .replace("__TITLE__", _html.escape(payload["book_title"] or "人物关系图谱"))
            .replace("__NAV_LINKS__", nav_links(book_id))
            .replace('<p class="notice" id="ui-notice" role="status" hidden>__NOTICE__</p>',
                     ('<p class="notice" id="ui-notice" role="status">'
                      + _html.escape(notice) + "</p>") if notice
                     else '<p class="notice" id="ui-notice" role="status" hidden></p>')
            .replace("__DATA__", blob))
    return page


def render_graph(graph, out_name, notice="", book_id=""):
    page = build_page(graph, notice, book_id=book_id)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / out_name
    io.open(out, "w", encoding="utf-8").write(page)
    return out, page


def render(book_dir, notice=""):
    src = OUT_ROOT / book_dir / "人物关系-多幕.json"
    if not src.is_file():
        raise SystemExit("找不到数据：%s" % src)
    graph = json.loads(src.read_text(encoding="utf-8"))
    return render_graph(graph, book_dir + ".html", notice)


def selfcheck(page, out):
    """单文件零外链自检：外链只允许 SVG 命名空间那一处。"""
    problems = []
    if page.count("https://") > 0:
        problems.append("出现 https:// %d 处" % page.count("https://"))
    http = page.count("http://")
    if http != 1:
        problems.append("http:// 应只有 SVG 命名空间 1 处，实际 %d 处" % http)
    if "<script src" in page or "<link " in page or "@import" in page:
        problems.append("存在外部脚本 / 样式引用")
    ext_url = re.findall(r'url\((?!["\']?data:)(?!["\']?#)[^)]*\)', page)
    if ext_url:
        problems.append("存在非 data: 的 url() %d 处：%s" % (len(ext_url), ext_url[:3]))
    if problems:
        raise SystemExit("自检失败 %s\n  %s" % (out.name, "\n  ".join(problems)))


def main():
    argv = sys.argv[1:]
    if argv:
        books = argv
    else:
        books = sorted(p.name for p in OUT_ROOT.iterdir()
                       if (p / "人物关系-多幕.json").is_file()
                       and not p.name.startswith("_"))
    for name in books:
        out, page = render(name)
        selfcheck(page, out)
        print("ok  %-40s %6.1f KB" % (out.name, out.stat().st_size / 1024.0))

    if not argv:
        out, page = render_graph(demo_graph(), "_示例世界.html")
        selfcheck(page, out)
        print("ok  %-40s %6.1f KB" % (out.name, out.stat().st_size / 1024.0))


if __name__ == "__main__":
    main()
