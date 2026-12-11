# -*- coding: utf-8 -*-
"""v3 世界页渲染器：世界观区块（篇章 × 势力旭日图 + 势力构成 + 分幕规模）。

用法：
    python render.py                # 渲染 输出/ 下所有书 + 一份示例世界
    python render.py <书目录名>

数据来自「人物关系-多幕.json」（势力、幕、登场区间、逐幕关系），
复用生产 public_graph 脱敏；缺数据时用结构一致的示例世界兜底。
"""
import base64
import html as _html
import io
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
V3 = HERE.parent
ROOT = V3.parent
sys.path.insert(0, str(ROOT / "src"))

from character_data import public_graph          # noqa: E402

TEMPLATE = HERE / "template.html"
ASSETS = V3 / "assets"
OUT_DIR = HERE / "out"
OUT_ROOT = ROOT / "输出"


def font_faces():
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


def styles():
    base = (ASSETS / "tokens.css").read_text(encoding="utf-8")
    base = re.sub(r"@font-face\s*\{[^}]*\}", "", base)
    relation = (ASSETS / "tokens-relation.css").read_text(encoding="utf-8")
    components = (ASSETS / "components.css").read_text(encoding="utf-8")
    return base + "\n" + relation, components


def clean_title(raw):
    text = re.sub(r"[（(]\s*(基于|依据|根据|取材)[^）)]*[）)]\s*$", "", str(raw or "")).strip()
    return text or "世界观"


def build_payload(graph, title, graph_url="", places=None):
    stages = graph.get("stage_names") or []
    nodes = graph.get("nodes") or []
    links = graph.get("links") or []
    n = len(stages)
    if not n or not nodes:
        return None

    fac = {}
    for node in nodes:
        name = node.get("faction") or "其他"
        f = fac.setdefault(name, {"name": name, "members": [], "per_stage": [0] * n})
        f["members"].append(node.get("id"))
        start = int(node.get("start") or 0)
        dead = int(node.get("dead_at") or 99)
        for i in range(n):
            if start <= i < dead:
                f["per_stage"][i] += 1

    stage_objs = []
    for i, name in enumerate(stages):
        people = sum(f["per_stage"][i] for f in fac.values())
        relations = 0
        for link in links:
            phases = link.get("phases") or []
            if i < len(phases) and isinstance(phases[i], dict) \
                    and phases[i].get("kind") not in (None, "none"):
                relations += 1
        stage_objs.append({"name": name, "people": people,
                           "relations": relations, "faction_sum": people})

    factions = sorted(fac.values(), key=lambda f: (-len(f["members"]), f["name"]))
    for f in factions:
        f["count"] = len(f["members"])

    # 幕摘要：优先用 stage_summaries（数据侧保证与幕等长），没有再退回晋升站的剧情摘要
    stage_summary = {}
    for step in (graph.get("protagonist_journey") or []):
        si = int(step.get("stage_idx") or 0)
        txt = (step.get("plot_summary") or "").strip()
        if txt:
            stage_summary[si] = txt
    stage_sums = graph.get("stage_summaries") or []
    for i, s in enumerate(stage_objs):
        own = stage_sums[i] if i < len(stage_sums) else ""
        s["summary"] = (own or stage_summary.get(i, "")).strip()

    # 人物卡：按权重取前 12
    cast = []
    for n in sorted(nodes, key=lambda x: -(x.get("weight") or 0))[:12]:
        bio = ""
        for b in (n.get("stage_bio") or []):
            if b and b != "暂无本幕记录":
                bio = b
        cast.append({
            "id": n["id"],
            "name": n.get("short_name") or n["id"],
            "faction": n.get("faction") or "",
            "role": n.get("role") or "",
            "bio": bio,
        })

    return {"book_title": title, "stages": stage_objs, "factions": factions,
            "cast": cast, "places": places or [], "graph_url": graph_url,
            "people": len(nodes), "source": "real"}


def load_places(book_dir):
    """读 输出/<书>/地点.json，转成模板要的 {name, desc}。"""
    path = OUT_ROOT / book_dir / "地点.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [{"name": p.get("name", ""), "desc": p.get("one_line", "")}
            for p in doc.get("places") or [] if p.get("name")]


def demo_payload():
    """结构与真实数据一致的示例世界：势力更多、幕更多，用来看理想形态。"""
    stages = ["集结", "启程", "勘测", "会合", "修复", "返航"]
    raw = []
    for i, group in enumerate(("测绘", "通讯", "设备", "物资", "航行", "医疗", "气象")):
        members = [group + role for role in ("队长", "记录员", "工程师", "观察员", "学员")]
        raw.append((group, members, i % len(stages)))
    n = len(stages)
    factions = []
    for name, members, center in raw:
        per = []
        for i in range(n):
            d = abs(i - center)
            per.append(max(0, round(len(members) * max(0.15, 1 - d * 0.32))))
        per[center] = len(members)
        factions.append({"name": name, "members": members,
                         "count": len(members), "per_stage": per})

    stage_objs = []
    for i, name in enumerate(stages):
        people = sum(f["per_stage"][i] for f in factions)
        stage_objs.append({"name": name, "people": people,
                           "relations": round(people * 0.8), "faction_sum": people,
                           "summary": "示例摘要：第 %d 幕「%s」的主要转折。" % (i + 1, name)})

    cast = []
    for f in factions:
        for name in f["members"][:2]:
            cast.append({"id": name, "name": name, "faction": f["name"],
                         "role": "示例身份", "bio": "示例小传：%s的核心人物。" % f["name"]})
    cast = cast[:12]

    return {"book_title": "示例世界", "stages": stage_objs, "factions": factions,
            "cast": cast, "places": [], "graph_url": "",
            "people": sum(f["count"] for f in factions), "source": "demo"}


def nav_links(graph_url="/", book_url="/", qc_url=""):
    out = []
    if graph_url:
        out.append('<a class="btn btn-outline btn-sm" href="%s" target="_top" rel="noopener">人物关系图</a>'
                   % _html.escape(graph_url))
    if qc_url:
        out.append('<a class="btn btn-outline btn-sm" href="%s" target="_top" rel="noopener">情感矩阵</a>'
                   % _html.escape(qc_url))
    out.append('<a class="btn btn-outline btn-sm" href="%s" target="_top" rel="noopener">回到图书馆</a>'
               % _html.escape(book_url))
    return "".join(out)


def build_html(payload, graph_url="/", book_url="/", qc_url=""):
    """把 payload 渲染成单文件 HTML 字符串，不落盘（生产端按需渲染走这里）。"""
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    tok, comp = styles()
    page = TEMPLATE.read_text(encoding="utf-8")
    return (page
            .replace("/*__FONT_FACES__*/", font_faces())
            .replace("/*__TOKENS__*/", tok)
            .replace("/*__COMPONENTS__*/", comp)
            .replace("__TITLE__", _html.escape(payload["book_title"]))
            .replace("__NAV_LINKS__", nav_links(graph_url, book_url, qc_url))
            .replace("__DATA__", blob))


def build_page(graph, book_dir, graph_url="", book_url="/", qc_url=""):
    """图数据 -> 整页 HTML；缺幕或缺人物返回 None（调用方回退/404）。"""
    graph = public_graph(graph)
    payload = build_payload(graph, clean_title(graph.get("book_title")),
                           graph_url=graph_url, places=load_places(book_dir))
    if payload is None:
        return None
    return build_html(payload, graph_url=graph_url, book_url=book_url, qc_url=qc_url)


def render(payload, out_name, graph_url="/", book_url="/"):
    page = build_html(payload, graph_url=graph_url, book_url=book_url)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / out_name
    io.open(out, "w", encoding="utf-8").write(page)
    return out, page


def selfcheck(page, out):
    problems = []
    if page.count("https://"):
        problems.append("出现 https:// %d 处" % page.count("https://"))
    if page.count("http://") != 1:
        problems.append("http:// 应只有 SVG 命名空间 1 处，实际 %d 处" % page.count("http://"))
    if "<script src" in page or "<link " in page or "@import" in page:
        problems.append("存在外部脚本 / 样式引用")
    ext = re.findall(r'url\((?!["\']?data:)(?!["\']?#)[^)]*\)', page)
    if ext:
        problems.append("存在非 data: 的 url() %d 处：%s" % (len(ext), ext[:3]))
    if problems:
        raise SystemExit("自检失败 %s\n  %s" % (out.name, "\n  ".join(problems)))


def main():
    argv = sys.argv[1:]
    books = argv or sorted(p.name for p in OUT_ROOT.iterdir()
                           if (p / "人物关系-多幕.json").is_file()
                           and not p.name.startswith("_"))
    for name in books:
        src = OUT_ROOT / name / "人物关系-多幕.json"
        if not src.is_file():
            print("跳过：", name)
            continue
        graph = public_graph(json.loads(src.read_text(encoding="utf-8")))
        payload = build_payload(graph, clean_title(graph.get("book_title")),
                               graph_url="/graphs/" + name, places=load_places(name))
        if payload is None:
            print("跳过（无幕或无人物）：", name)
            continue
        out, page = render(payload, name + ".html",
                           graph_url="/graphs/" + name, book_url="/")
        selfcheck(page, out)
        print("ok  %-40s %6.1f KB" % (out.name, out.stat().st_size / 1024.0))

    if not argv:
        out, page = render(demo_payload(), "_示例世界.html")
        selfcheck(page, out)
        print("ok  %-40s %6.1f KB" % (out.name, out.stat().st_size / 1024.0))


if __name__ == "__main__":
    main()
