# -*- coding: utf-8 -*-
"""v3 加工中心情感矩阵渲染器：制作模式质检视图。

用法：
    python render.py                # 渲染 输出/ 下所有书
    python render.py <书目录名>

每行一个人物，每列一幕，格子是他在这一幕与主角的关系；
「在场·无记录」和空小传会被标成缺口，用于定位抽取质量问题。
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
from relationship_kind import classify_links     # noqa: E402

TEMPLATE = HERE / "template.html"
ASSETS = V3 / "assets"
OUT_DIR = HERE / "out"
OUT_ROOT = ROOT / "输出"
MAX_ROWS = 40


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
    return text or "人物关系图谱"


def build_payload(graph):
    stages = graph.get("stage_names") or []
    nodes = graph.get("nodes") or []
    links = graph.get("links") or []
    if not stages or not nodes:
        return None
    prot = graph.get("protagonist_name") or ""

    prot_ids = set()
    for n in nodes:
        hay = [n.get("id"), n.get("short_name") or ""] + list(n.get("aliases") or [])
        if prot and prot in hay:
            prot_ids.add(n["id"])

    # 只取与主角相连的人物
    link_of = {}
    for l in links:
        a, b = l.get("source"), l.get("target")
        if a in prot_ids and b not in prot_ids:
            link_of.setdefault(b, l)
        elif b in prot_ids and a not in prot_ids:
            link_of.setdefault(a, l)

    rows, none_cells, bio_gaps = [], 0, 0
    for n in nodes:
        nid = n.get("id")
        if nid in prot_ids:
            continue
        link = link_of.get(nid)
        if link is None:
            continue
        phases = link.get("phases") or []
        cells = []
        for si in range(len(stages)):
            start = int(n.get("start") or 0)
            dead = int(n.get("dead_at") or 99)
            if si < start:
                cells.append({"s": "unborn"})
                continue
            if si >= dead:
                cells.append({"s": "dead"})
                continue
            ph = phases[si] if si < len(phases) else None
            kind = (ph or {}).get("kind")
            if not ph or not kind or kind == "none":
                bio = (n.get("stage_bio") or [])
                bio_txt = bio[si] if si < len(bio) else ""
                if bio_txt and bio_txt != "暂无本幕记录":
                    cells.append({"s": "none", "b": bio_txt})
                else:
                    cells.append({"s": "none"})
                    bio_gaps += 1
                none_cells += 1
                continue
            cells.append({
                "s": "rel", "k": kind,
                "l": (ph.get("label") or "").strip() or kind,
                "f": bool(ph.get("flipped")),
                "e": (ph.get("evidence") or ph.get("quote") or "").strip(),
                # 三维叠加标签：kin 血缘 / social 社会身份 / bond 情感
                "t": [[tg.get("dim") or "social", tg.get("label")] for tg in (ph.get("tags") or [])
                      if isinstance(tg, dict) and tg.get("label")][:3],
            })
        rel_count = sum(1 for c in cells if c["s"] == "rel")
        rows.append({
            "id": nid,
            "name": n.get("short_name") or nid,
            "faction": n.get("faction") or "",
            "role": n.get("role") or "",
            "cells": cells,
            "_rel": rel_count,
        })

    rows.sort(key=lambda r: (-r["_rel"], r["id"]))
    rows = rows[:MAX_ROWS]
    for r in rows:
        r.pop("_rel", None)

    changes = flips = 0
    for l in links:
        prev = None
        for ph in (l.get("phases") or []):
            k = (ph or {}).get("kind")
            if not k or k == "none":
                continue
            if prev and k != prev:
                changes += 1
            if (ph or {}).get("flipped"):
                flips += 1
            prev = k

    cov = graph.get("coverage") or {}
    total_chunks = cov.get("total")
    done_chunks = cov.get("done")
    # 数据质检：kg_enhance 的时序/方向/矛盾规则，页面直接可看，不用再翻命令行
    issues = []
    try:
        from kg_enhance.kg_check import check_graph_v3
        for it in check_graph_v3(graph):
            loc = it.locator or {}
            issues.append({
                "code": it.code,
                "sev": it.severity,
                "cat": it.category,
                "stage": loc.get("stage"),
                "pair": list(loc.get("link") or []),
                "msg": it.message,
                "fix": it.suggested_action,
                "auto": bool(it.auto_fixable),
            })
    except Exception:
        issues = []
    return {
        "book_title": clean_title(graph.get("book_title")),
        "protagonist": prot,
        "stages": stages,
        "rows": rows,
        "issues": issues,
        "stats": {
            "people": len(nodes),
            "links": len(links),
            "changes": changes,
            "flips": flips,
            "none_cells": none_cells,
            "bio_gaps": bio_gaps,
            "coverage": (f"{done_chunks}/{total_chunks}"
                         if done_chunks is not None and total_chunks else "—"),
            "coverage_bad": bool(total_chunks) and done_chunks != total_chunks,
        },
    }


def nav_links(graph_url="", book_url="/"):
    if not graph_url:
        return ""
    return ('<a class="btn btn-outline btn-sm" href="%s" target="_top" rel="noopener">人物关系图</a>'
            '<a class="btn btn-outline btn-sm" href="%s" target="_top" rel="noopener">回到图书馆</a>'
            % (_html.escape(graph_url), _html.escape(book_url)))


def build_html(payload, graph_url="", book_url="/"):
    """payload -> 单文件 HTML 字符串，不落盘（生产端按需渲染走这里）。"""
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    tok, comp = styles()
    page = TEMPLATE.read_text(encoding="utf-8")
    return (page
            .replace("/*__FONT_FACES__*/", font_faces())
            .replace("/*__TOKENS__*/", tok)
            .replace("/*__COMPONENTS__*/", comp)
            .replace("__TITLE__", _html.escape(payload["book_title"]))
            .replace("__NAV_LINKS__", nav_links(graph_url, book_url))
            .replace("__DATA__", blob))


def build_page(graph, graph_url="", book_url="/"):
    """图数据 -> 整页 HTML；缺幕或缺人物返回 None（调用方回退/404）。"""
    graph = public_graph(graph)
    graph["links"] = classify_links(graph.get("links"))
    payload = build_payload(graph)
    if payload is None:
        return None
    return build_html(payload, graph_url=graph_url, book_url=book_url)


def render(payload, out_name):
    page = build_html(payload)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / out_name
    io.open(out, "w", encoding="utf-8").write(page)
    return out, page


def selfcheck(page, out):
    problems = []
    if page.count("https://"):
        problems.append("出现 https:// %d 处" % page.count("https://"))
    if page.count("http://"):
        problems.append("出现 http:// %d 处" % page.count("http://"))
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
        graph = json.loads(src.read_text(encoding="utf-8"))
        graph = public_graph(graph)
        graph["links"] = classify_links(graph.get("links"))
        payload = build_payload(graph)
        if payload is None:
            print("跳过（无幕或无人物）：", name)
            continue
        out, page = render(payload, name + ".html")
        selfcheck(page, out)
        print("ok  %-40s %6.1f KB  行 %d" % (out.name, out.stat().st_size / 1024.0,
                                            len(payload["rows"])))


if __name__ == "__main__":
    main()
