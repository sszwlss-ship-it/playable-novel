# -*- coding: utf-8 -*-
"""逐书元数据与人工标签编辑。

这两个字段都不属于生成产物：
- 作者/简介写 `配置/books_meta.json`，是人工补充；
- 逐书标签写 `配置/book_tags.json`，覆盖打标结果里的展示标签。

放独立模块是为了让 `library_server` 只做 HTTP，写盘和校验在这里。
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path

import config
import site_config

META_KEYS = ("title", "author", "logline", "hookBadge")
MAX_TEXT = 300
MAX_TAGS = 12
MAX_TAG_CHARS = 20


def _read(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _check_book(book):
    name = str(book or "").strip()
    if not name or len(name) > 200:
        raise ValueError("书名不合法")
    return name


def meta_for(book: str) -> dict:
    name = _check_book(book)
    meta = (_read(config.BOOKS_META).get("books") or {}).get(name) or {}
    tags = ((_read(config.BOOK_TAGS).get("books") or {}).get(name) or {}).get("tags") or []
    return {"book": name, "meta": meta, "tags": tags}


def update_meta(book: str, values: dict) -> dict:
    name = _check_book(book)
    if not isinstance(values, dict):
        raise ValueError("请求体必须是 JSON 对象")
    patch = {}
    for key in META_KEYS:
        if key not in values:
            continue
        value = values[key]
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError(f"{key} 必须是字符串")
        value = value.strip()
        if len(value) > MAX_TEXT:
            raise ValueError(f"{key} 最多 {MAX_TEXT} 字")
        patch[key] = value
    if not patch:
        raise ValueError("没有可保存的字段")
    doc = _read(config.BOOKS_META)
    books = doc.setdefault("books", {})
    if not isinstance(books, dict):
        books = {}
        doc["books"] = books
    entry = books.setdefault(name, {})
    if not isinstance(entry, dict):
        entry = {}
        books[name] = entry
    entry.update(patch)
    site_config.write_json_atomic(config.BOOKS_META, doc)
    return entry


def update_tags(book: str, tags) -> list:
    name = _check_book(book)
    if not isinstance(tags, list):
        raise ValueError("tags 必须是数组")
    cleaned = []
    for item in tags:
        if not isinstance(item, str):
            raise ValueError("标签必须是字符串")
        item = item.strip()[:MAX_TAG_CHARS]
        if item and item not in cleaned:
            cleaned.append(item)
        if len(cleaned) >= MAX_TAGS:
            break
    doc = _read(config.BOOK_TAGS)
    books = doc.setdefault("books", {})
    if not isinstance(books, dict):
        books = {}
        doc["books"] = books
    if cleaned:
        books[name] = {"tags": cleaned}
    else:
        books.pop(name, None)
    site_config.write_json_atomic(config.BOOK_TAGS, doc)
    return cleaned


def save_cover(book: str, payload: bytes, size=(1360, 759)) -> str:
    """把上传图裁成 16:9 封面，写 前端展示/assets/covers/<书>_16x9.webp。"""
    name = _check_book(book)
    if not payload:
        raise ValueError("封面内容为空")
    try:
        from PIL import Image
    except ImportError as error:
        raise ValueError("本机没有安装 Pillow，暂时不能上传封面") from error
    try:
        with Image.open(io.BytesIO(payload)) as source:
            image = source.convert("RGB")
            width, height = image.size
            target_w, target_h = size
            ratio = max(target_w / width, target_h / height)
            resample = getattr(Image, "Resampling", Image).LANCZOS
            resized = image.resize((max(target_w, round(width * ratio)),
                                    max(target_h, round(height * ratio))), resample)
            left = (resized.width - target_w) // 2
            top = (resized.height - target_h) // 2
            fitted = resized.crop((left, top, left + target_w, top + target_h))
    except Exception as error:                              # noqa: BLE001
        raise ValueError("上传的不是可读图片") from error
    directory = Path(config.COVERS_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}_16x9.webp"
    tmp = directory / (name + ".cover.tmp")
    try:
        fitted.save(tmp, format="WEBP", quality=82, method=4)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return f"./assets/covers/{path.name}"
