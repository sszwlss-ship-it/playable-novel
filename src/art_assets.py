"""按书读取已完成的生图资产；旧手工素材仍走原来的路径。"""
import json
import re
from pathlib import Path
from urllib.parse import urlencode

import config
import site_config
from process_utils import replace_file


def read_json(path):
    try:
        value = Path(path).read_text(encoding="utf-8")
        result = json.loads(value)
    except (OSError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def assets_dir(book, settings, out_dir=None):
    output = Path(out_dir or config.OUT_DIR).resolve()
    book_dir = (output / book).resolve()
    if book_dir.parent != output:
        raise ValueError("书籍资产目录不合法")
    template = settings.get("assets_root", "输出/{book}/assets")
    relative = Path(template.replace("{book}", book))
    if relative.is_absolute() or relative.drive:
        raise ValueError("生图资产目录须使用项目相对路径")
    base = output if relative.parts and relative.parts[0] == "输出" else config.PROJECT_DIR
    parts = relative.parts[1:] if base == output else relative.parts
    target = base.joinpath(*parts).resolve()
    if book_dir not in target.parents:
        raise ValueError("生图资产目录须位于对应书籍的输出目录内")
    return target


def manifest_at(directory, book):
    manifest = read_json(directory / "manifest.json")
    if manifest.get("book") == book and manifest.get("schema_version") == 1:
        return manifest
    return {"schema_version": 1, "book": book, "portraits": {}}


def image_record(directory, record):
    if not isinstance(record, dict) or record.get("source") != "generated":
        return None
    filename = record.get("file")
    if not isinstance(filename, str) or not re.fullmatch(r"[0-9a-f]{32}\.webp", filename):
        return None
    path = (directory / filename).resolve()
    return path if path.parent == directory and path.is_file() else None


def load(book, out_dir=None):
    try:
        directory = assets_dir(book, read_json(site_config.ART_PATH), out_dir)
    except (ValueError, AttributeError):
        return None, {}
    return directory, manifest_at(directory, book)


def get_image(book, target, character=""):
    directory, manifest = load(book)
    if directory is None:
        return None
    return image_record(directory, current_record(manifest, target, character))


def current_record(manifest, target, subject=""):
    if target == "theme":
        return manifest.get("cover")
    if target == "portrait" and isinstance(manifest.get("portraits"), dict):
        return manifest["portraits"].get(subject)
    return (manifest.get("targets") or {}).get(target, {}).get(subject)


def set_current(manifest, target, subject, record):
    if target == "theme":
        manifest["cover"] = record
    elif target == "portrait":
        manifest.setdefault("portraits", {})[subject] = record
    else:
        manifest.setdefault("targets", {}).setdefault(target, {})[subject] = record
    manifest.setdefault("versions", {})[record["assetId"]] = record


def version_image(book, asset_id):
    directory, manifest = load(book)
    if directory is None:
        return None
    return image_record(directory, (manifest.get("versions") or {}).get(asset_id))


def image_url(book, target="", character="", *, asset_id=""):
    query = {"book": book, "assetId": asset_id} if asset_id else {"book": book, "target": target}
    if character and not asset_id:
        query["character"] = character
    return "/api/art/image?" + urlencode(query)


def current_keys(manifest):
    """把 manifest 里所有"当前在用"的资产编号映射到 (位置, 主体)。"""
    current = {}
    cover = manifest.get("cover")
    if isinstance(cover, dict) and cover.get("assetId"):
        current[cover["assetId"]] = ("theme", "")
    portraits = manifest.get("portraits")
    if isinstance(portraits, dict):
        for subject, record in portraits.items():
            if isinstance(record, dict) and record.get("assetId"):
                current[record["assetId"]] = ("portrait", subject)
    targets = manifest.get("targets")
    if isinstance(targets, dict):
        for target, rows in targets.items():
            if not isinstance(rows, dict):
                continue
            for subject, record in rows.items():
                if isinstance(record, dict) and record.get("assetId"):
                    current[record["assetId"]] = (target, subject)
    return current


def list_assets(book):
    """列出这本书的所有生图版本（成品与中间稿），供隐藏资产库和回填使用。"""
    directory, manifest = load(book)
    if directory is None:
        return []
    current = current_keys(manifest)
    rows = []
    for asset_id, record in (manifest.get("versions") or {}).items():
        if not isinstance(record, dict) or not image_record(directory, record):
            continue
        target, subject = current.get(asset_id, (record.get("target") or "", record.get("subject") or ""))
        rows.append({
            "assetId": asset_id,
            "target": target,
            "subject": subject,
            "style": record.get("style") or "",
            "prompt": record.get("prompt") or "",
            "width": record.get("width"),
            "height": record.get("height"),
            "mode": record.get("mode") or "",
            "profile": record.get("profile") or "",
            "generatedAt": record.get("generated_at") or "",
            "current": asset_id in current,
            "url": image_url(book, asset_id=asset_id),
        })
    rows.sort(key=lambda row: row["generatedAt"], reverse=True)
    return rows


def set_current_asset(book, asset_id):
    """把某张历史图重新设为该位置当前图（只换指针，不复制文件）。"""
    if not isinstance(asset_id, str) or not re.fullmatch(r"[0-9a-f]{32}", asset_id):
        raise ValueError("资产编号不合法")
    directory, manifest = load(book)
    if directory is None:
        raise ValueError("这本书还没有生图资产")
    record = (manifest.get("versions") or {}).get(asset_id)
    if not isinstance(record, dict) or not image_record(directory, record):
        raise ValueError("找不到这张历史图片")
    target = record.get("target")
    if not isinstance(target, str) or not target:
        raise ValueError("这张图缺少图片位置")
    manifest = manifest_at(directory, book)
    set_current(manifest, target, record.get("subject") or "", record)
    tmp = directory / (asset_id + ".manifest.tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    replace_file(tmp, directory / "manifest.json")
    return {"assetId": asset_id, "target": target, "subject": record.get("subject") or ""}


def scene_label(book, manifest):
    metadata = (read_json(config.BOOKS_META).get("books") or {}).get(book) or {}
    label = metadata.get("sceneLabel")
    if isinstance(label, str) and label.strip():
        return label.strip()
    cover = manifest.get("cover") or {}
    details = (cover.get("promptSpec") or {}).get("details") or {}
    scene = details.get("environment")
    if isinstance(scene, str) and scene.strip():
        return re.split(r"[；;\n]", scene, maxsplit=1)[0].strip()
    places = (manifest.get("targets") or {}).get("place") or {}
    return " · ".join(list(places)[:3])
