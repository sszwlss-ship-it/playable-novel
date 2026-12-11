# -*- coding: utf-8 -*-
"""把 v3 关系页接进生产：按需渲染，不落盘。

生产端 `/graphs/<书>` 以前每次请求都现渲染旧渲染器（`panorama_temporal_html`）。
现在改成先试 v3（`前端展示-v3/relation/render.py:build_page`），拿不到就回退旧渲染器，
所以这个模块**任何失败都必须返回 None**，不能让关系页整体 500。

模板和样式只有一份，仍在 `前端展示-v3/` 里；`前端展示-v3/relation/render.py`
是开发入口（写 out/ 供截图对比），这里是生产入口（只返回字符串）。
"""
import importlib.util
import json
import sys

import config

V3_RELATION_DIR = config.PROJECT_DIR / "前端展示-v3" / "relation"
_MODULE_NAME = "v3_relation_render"      # 不叫 render，避免和别的同名模块撞
_module = None

DOSSIER_FIELDS = ("drive", "core", "flaw", "habit", "quote", "surface")


def _dossiers(book_id):
    """读人物档案，按人物 ID 收成抽屉要展示的字段；没有档案就返回空。"""
    try:
        path = config.project_dir(book_id) / "人物档案.json"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    people = data.get("characters") if isinstance(data, dict) else None
    return {person["id"]: {key: person.get(key) for key in DOSSIER_FIELDS if person.get(key)}
            for person in people or [] if isinstance(person, dict) and person.get("id")}


def available() -> bool:
    """v3 关系页的渲染器与模板都在才启用。"""
    return (V3_RELATION_DIR / "render.py").is_file() and (V3_RELATION_DIR / "template.html").is_file()


def _load():
    global _module
    if _module is None:
        spec = importlib.util.spec_from_file_location(_MODULE_NAME, V3_RELATION_DIR / "render.py")
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[_MODULE_NAME] = mod
        spec.loader.exec_module(mod)
        _module = mod
    return _module


def render_relation_v3(graph, notice="", book_id=""):
    """返回 v3 关系页 HTML 字符串；v3 不可用或渲染出错时返回 None（调用方回退旧渲染器）。"""
    if not available():
        return None
    try:
        mod = _load()
        if mod is None or not hasattr(mod, "build_page"):
            return None
        graph = dict(graph)
        if book_id:
            dossiers = _dossiers(book_id)
            if dossiers:
                graph["nodes"] = [{**node, "dossier": dossiers.get(node.get("id"), {})}
                                  for node in graph.get("nodes") or [] if isinstance(node, dict)]
        return mod.build_page(graph, notice=notice, book_id=book_id)
    except Exception:
        return None
