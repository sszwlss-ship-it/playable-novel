"""Gemini 单书原型的数据适配；只组合已有产物，不生成小说事实。"""
from urllib.parse import quote

import config
import art_assets
from character_data import bio_text, dossier_ready, human_nodes, is_pet, public_graph
import library_catalog as catalog
import reader_data
import novel_reader
from content_values import clean_missing
from relationship_kind import classify_links
import visual_spec


def _asset(path):
    if isinstance(path, str) and path.startswith("./assets/"):
        return "/" + path[2:]
    if isinstance(path, str) and path.startswith("/api/art/image?"):
        return path
    return ""


def _placeholder(title):
    from html import escape
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1600 900">'
           '<defs><linearGradient id="b"><stop stop-color="#30251d"/>'
           '<stop offset="1" stop-color="#080c16"/></linearGradient></defs>'
           '<rect width="1600" height="900" fill="url(#b)"/>'
           f'<text x="800" y="450" fill="#d4b483" text-anchor="middle" font-size="72">{escape(title)}</text></svg>')
    return "data:image/svg+xml," + quote(svg, safe="")


def _visual_payload(plan, color):
    """把 画面设定.json 的扁平字段转成人物页要的 palette/variants。"""
    fields = visual_spec.flat(plan or {})

    def text(key):
        value = fields.get(key) or []
        if isinstance(value, dict):
            value = [value]
        return "；".join(item.get("value", "") for item in value if isinstance(item, dict))

    palette_text = text("palette")
    outer, inner = text("outer"), text("inner")
    upper = text("portraitUpper")
    variants = [{
        "code": "画面设定 · 日常装扮",
        "stage": text("storyStage") or "当前阶段",
        "outerwear": outer or upper or text("fullWardrobe"),
        "innerwear": inner or "原文未写",
    }]
    result = {
        "palette": [{"name": palette_text, "hex": color}] if palette_text else [],
        "variants": variants if (outer or inner or upper) else [],
    }
    face = text("faceHair")
    if face:
        result["faceHair"] = face
    return result


def _exhibits(character, person, style):
    """随身物证：只从档案已有的 items 生成，不编新物件。"""
    items = [str(item) for item in (person.get("items") or []) if str(item).strip()]
    quote = person.get("quote") or ""
    return [{
        "code": f"EXH-{character}-{index:02d}",
        "title": item,
        "type": "随身物证",
        "chapter": "",
        "unlockAct": 1,
        "style": style,
        "body": f"持有人：{character}\n关键物品：{item}\n记录内容：来自人物档案的随身物记录。",
        "marginNote": quote,
    } for index, item in enumerate(items[:3], 1)]


def build_immersive(book_id):
    if not reader_data.is_safe_book_id(book_id):
        raise ValueError("书名不合法")
    book = next(iter(catalog.build_catalog(only_book=book_id)["books"]), None)
    if book is None:
        raise FileNotFoundError("书籍不存在")
    raw_graph = catalog.load_json(config.temporal_json_path(book_id)) or {}
    graph = public_graph(raw_graph)
    dossier = clean_missing(catalog.load_json(config.project_dir(book_id) / "人物档案.json") or {})
    pets = {p.get("id") for p in raw_graph.get("nodes") or [] if isinstance(p, dict) and is_pet(p)}
    people = {p["id"]: p for p in human_nodes(dossier.get("characters")) if p["id"] not in pets}
    nodes = graph["nodes"]
    for key, person in people.items():
        if not any(n["id"] == key for n in nodes):
            nodes.append(person)
    nodes.sort(key=lambda n: -(n.get("weight") or 0))
    links = classify_links(graph.get('links'))
    stages = graph.get("stage_names") or []
    colors = [book["accentGlow"], "#4ead8b", "#a78bfa", "#5e9eff", "#c08497"]
    manifest = catalog.load_json(config.FRONTEND_DIR / "immersive" / "assets" / "manifest.json") or {}
    asset_names = (manifest.get("books") or {}).get(book_id) or {}
    art_dir, generated_art = art_assets.load(book_id)
    portraits = generated_art.get("portraits")
    portraits = portraits if isinstance(portraits, dict) else {}
    slots = (generated_art.get("targets") or {})
    visuals = {}
    try:
        _, visual_doc = visual_spec.load(book_id)
        for plan in (visual_doc.get("versions") or {}).values():
            if isinstance(plan, dict) and plan.get("scope") == "character" and plan.get("subjectId"):
                visuals[plan["subjectId"]] = plan
    except (OSError, ValueError):
        visuals = {}
    characters, immersion, extra = [], {}, {}
    for index, node in enumerate(nodes):
        cid = node["id"]
        person = people.get(cid, {})
        generated = dossier_ready(person)
        dossier_status = ("partial" if person.get("status") == "partial" else "ready") if generated else "pending"
        bios = node.get("stage_bio") or []
        arc = person.get("arc") or []
        if not arc:
            for act, label in enumerate(("前期", "中期", "后期")):
                start, end = act * len(stages) // 3, (act + 1) * len(stages) // 3
                lines = [f"{stages[i]}：{bios[i]}" for i in range(start, end) if i < len(bios) and bios[i]]
                if lines:
                    arc.append({"stage": label, "title": stages[start], "mood": "关系资料", "detail": "；".join(lines)})
        bonds = []
        for link in links:
            if cid not in (link.get("source"), link.get("target")):
                continue
            phases = [p for p in link['phases'] if p['kind'] != 'none' and p.get('label')]
            if not phases:
                continue
            phase = phases[-1]
            target = link.get("target") if link.get("source") == cid else link.get("source")
            if not any(n["id"] == target for n in nodes):
                continue
            bonds.append({"target": target, "rel": phase["label"], "note": "；".join(p["label"] for p in phases), "kind": phase.get("kind", "none")})
        character = {
            "id": cid, "faction": node.get("faction") or "未分组", "color": colors[index % len(colors)],
            "dossierStatus": dossier_status,
            "dossierLayer": person.get("layer") if generated else None,
            "surfaceSource": "dossier" if person.get("surface") and generated else "graph",
            "arcSource": "dossier" if person.get("arc") and generated else "graph",
            "tierLabel": person.get("tierLabel") or (node.get("role") if generated else "") or "登场人物",
            "weight": node.get("weight") or 0, "role": person.get("role") or node.get("role") or "",
            "aliases": node.get("aliases") or [], "quote": person.get("quote") or "",
            "surface": bio_text(person.get("surface")) or next((b for b in bios if b), "尚无详细档案"),
            "core": person.get("core") or "尚无记录", "drive": person.get("drive") or "尚无记录",
            "flaw": person.get("flaw") or "尚无记录", "habit": person.get("habit") or "尚无记录",
            "items": person.get("items") or [], "ending": person.get("ending") or "",
            "stats": person.get("stats"), "novelProfile": person.get("novelProfile") or {},
            "gallery": [],
            "visualSpec": _visual_payload(visuals.get(cid), colors[index % len(colors)]),
            "arc": arc, "moments": person.get("moments") or [], "bonds": bonds,
        }
        slug = asset_names.get(cid)
        if isinstance(slug, str) and slug.replace("_", "").isalnum():
            image = config.FRONTEND_DIR / "immersive" / "assets" / "portraits" / f"{slug}_portrait.webp"
            if image.is_file():
                character["gallery"] = [{"src": f"/immersive/assets/portraits/{slug}_portrait.webp", "title": "Gemini 原型角色参考图"}]
                character["assetSlug"] = slug
        if art_dir and art_assets.image_record(art_dir, portraits.get(cid)):
            character["gallery"].insert(0, {"src": art_assets.image_url(book_id, "portrait", cid), "title": "AI 生成人物定妆照"})
        character["slotImages"] = {
            target: art_assets.image_url(book_id, target, cid)
            for target, records in slots.items() if target.startswith("slot") and isinstance(records, dict)
            and art_dir and art_assets.image_record(art_dir, records.get(cid))
        }
        characters.append(character)
        immersion[cid] = {
            "soundscape": {"title": f"《{cid} · 氛围配乐》", "meta": "合成环境音", "mode": "literary" if book["realm"] == "literary" else "xianxia", "rootHz": 146.83},
            "acts": [{"act": act, "label": label, "role": character["role"], "quote": character["quote"], "grade": ""}
                     for act, label in enumerate(("前期", "中期", "后期"), 1)],
            "exhibits": _exhibits(cid, person,
                                  "paper" if book["realm"] == "literary" else "audit"),
        }
        extra[cid] = {"dialogues": [{"ctx": "人物档案", "line": character["quote"], "subtext": ""}] if character["quote"] else []}
    directory = reader_data.build_chapters(book_id)
    chapters = []
    for chunk in directory["chunks"]:
        text = chunk["text"] or (chunk.get("failureReason") if chunk["state"] == "failed" else "这一片解说尚未生成，可切换原文阅读。")
        paragraphs = []
        for line in text.splitlines():
            if not line.strip():
                continue
            triggers = [{"type": "char", "charId": c["id"], "label": "人物档案：" + c["id"]} for c in characters if c["id"] in line][:3]
            paragraphs.append({"text": line, "triggers": triggers})
        chapters.append({"no": chunk["no"], "title": f"第 {chunk['no']} 片", "note": "解说 · " + (chunk.get("summary") or ""),
                         "actLevel": min(3, chunk["idx"] * 3 // max(1, directory["total"]) + 1),
                         "paragraphs": paragraphs, "sourceAvailable": chunk["sourceAvailable"]})
    recap_chapters = chapters
    try:
        source_rows = novel_reader.read_novel(book_id)["chapters"]
    except FileNotFoundError:
        source_rows = []
    source_chapters = [dict(row, note="小说原文", paragraphs=None,
                            actLevel=min(3, index * 3 // max(1, len(source_rows)) + 1))
                       for index, row in enumerate(source_rows)]
    cover = _asset(book["cover"]) or _placeholder(book["title"])
    act_images = []
    for idx in (1, 2, 3):
        target = f"act{idx}"
        record = ((generated_art.get("targets") or {}).get(target) or {}).get("")
        if art_dir and art_assets.image_record(art_dir, record):
            act_images.append(art_assets.image_url(book_id, target))
    world = {
        "id": book_id, "bookKey": book_id, "title": book["title"], "subtitle": book["author"], "author": book["author"],
        "image": cover, "actImages": act_images,
        "fallbackPalette": {"r": 28, "g": 24, "b": 26, "accent": book["accentGlow"]},
        "weatherMode": "mist", "worldCoord": art_assets.scene_label(book_id, generated_art), "tags": book["tags"],
        "logline": book["logline"] or f"{book['wordCount']} · {len(characters)} 位登场人物 · {directory['total']} 片解说",
        "epigraph": "", "hotspots": [], "audioScript": [f"欢迎来到《{book['title']}》。", book["logline"] or "从正文、人物经历与关系，走进这本书。"],
        "chapters": source_chapters or recap_chapters,
    }
    return {"schemaVersion": 1, "bookId": book_id, "book": world,
            "analysisStatus": {row["id"]: row for row in book["stages"] if row["id"] in ("graph", "dossier")},
            "dossier": {"name": book["title"], "characters": characters, "radarDims": []},
            "immersion": immersion, "extra": extra, "hasSource": bool(source_chapters),
            "sourceChapters": source_chapters, "recapChapters": recap_chapters,
            "graphUrl": book["graphUrl"]}
