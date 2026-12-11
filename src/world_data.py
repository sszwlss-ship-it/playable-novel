"""把书架、关系数据和人物档案合成真实书籍的世界页数据。"""
import art_assets
from character_data import bio_text, public_graph
import config
import library_catalog as catalog
import reader_data


def build_world(book_id):
    if not reader_data.is_safe_book_id(book_id):
        raise ValueError("书名不合法")
    book = next(iter(catalog.build_catalog(only_book=book_id)["books"]), None)
    if book is None:
        raise FileNotFoundError("书籍不存在")
    graph = public_graph(catalog.load_json(config.temporal_json_path(book_id)) or {})
    dossier = catalog.load_json(config.project_dir(book_id) / "人物档案.json") or {}
    bios = {c.get("id"): c for c in dossier.get("characters", []) if isinstance(c, dict)}
    journey = graph.get("protagonist_journey") or []
    nodes = graph.get("nodes") or []
    directory, manifest = art_assets.load(book_id)
    assets = manifest.get("targets") or {}
    meta = catalog.load_json(config.BOOKS_META) or {}
    scene = ((meta.get("books") or {}).get(book_id) or {}).get("artScene") or {}
    stages = []
    for index, name in enumerate(graph.get("stage_names") or []):
        step = next((j for j in journey if j.get("stage_idx") == index), {})
        stages.append({"name": name, "weather": "sunny", "summary": step.get("plot_summary") or ""})
    portraits = {
        node["id"]: record for node in nodes
        if (record := art_assets.current_record(manifest, "world_portrait", node.get("id")))
        and directory and art_assets.image_record(directory, record)
    }
    cast = []
    for node in sorted(nodes, key=lambda item: item.get("id") not in portraits)[:12]:
        person = bios.get(node.get("id"), {})
        cast.append({
            # 人物列表用全名：short_name 是画布短标签，模型可能填成别名（Drew）。
            "id": node.get("id"), "name": node.get("id"),
            "role": node.get("role") or person.get("role") or "",
            "faction": node.get("faction") or "",
            "bio": bio_text(person.get("surface")) or next((bio for bio in node["stage_bio"] if bio), ""),
        })
        subject = node.get("id")
        record = portraits.get(subject)
        if record:
            cast[-1]["portrait"] = art_assets.image_url(book_id, asset_id=record["assetId"])
            position = (scene.get("cast") or {}).get(subject) or {}
            if all(isinstance(position.get(key), (float, int)) for key in ("x", "y", "scale")):
                cast[-1].update({key: position[key] for key in ("x", "y", "scale")})
    places = [
        {"id": record["assetId"], "name": name, "image": art_assets.image_url(book_id, asset_id=record["assetId"])}
        for name, record in (assets.get("place") or {}).items()
        if directory and art_assets.image_record(directory, record)
    ]
    layers = {}
    # Positioning and composed scene appearance are approved against specific asset versions.
    for key in ("far", "mid", "near"):
        asset_id = (scene.get("layers") or {}).get(key)
        record = (manifest.get("versions") or {}).get(asset_id)
        if record and record.get("target") == "layer_" + key and art_assets.image_record(directory, record):
            layers[key] = art_assets.image_url(book_id, asset_id=asset_id)
    if len(layers) != 3:
        layers = {}
    return {
        "fictional": False, "id": book_id, "title": book["title"],
        "author": book["author"], "logline": book["logline"], "tags": book["tags"],
        "protagonist": book["protagonist"], "cover": book["cover"],
        "premise": None, "stages": stages, "cast": cast, "places": places, "layers": layers,
        "keywords": [c["name"] for c in cast] + [s["name"] for s in stages],
        "graphUrl": book["graphUrl"], "hasGraph": bool(book["graphUrl"]),
        "graphStatus": next(row for row in book["stages"] if row["id"] == "graph"),
    }
