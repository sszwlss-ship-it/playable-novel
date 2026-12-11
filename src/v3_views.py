# -*- coding: utf-8 -*-
"""v3 只读视图接入生产：情感矩阵（/qc）与世界观（/worldview）按需渲染。

这两个页面和生产同名页不是一回事：
- `/qc/<书>`       = v3 `process` 模板，单本情感矩阵 + 数据质检（只读分析视图）；
- `/worldview/<书>` = v3 `world` 模板，单本势力旭日图 + 人物/地点（只读）。

生产 `process.html`（加工队列/跑批）与 `world.html`（3D 场景）保持原样，不受影响。
和 relation_v3_html 一样：任何失败都返回 None，由调用方决定 404 还是回退。

渲染一次约 2MB（字体已内联），所以按「JSON 的 mtime+size」做进程内缓存，最多 4 本。
"""
import importlib.util
import sys
from collections import OrderedDict
from urllib.parse import quote

import config

V3_DIR = config.PROJECT_DIR / "前端展示-v3"
_MODULES = {}
_CACHE = OrderedDict()          # key -> (mtime, size, html)
_CACHE_MAX = 4


def available(kind):
    return ((V3_DIR / kind / "render.py").is_file()
            and (V3_DIR / kind / "template.html").is_file())


def _load(kind):
    if kind in _MODULES:
        return _MODULES[kind]
    path = V3_DIR / kind / "render.py"
    if not path.is_file():
        return None
    name = "v3_%s_render" % kind
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    _MODULES[kind] = mod
    return mod


def _cache_get(key):
    item = _CACHE.get(key)
    if item is None:
        return None
    _CACHE.move_to_end(key)
    return item


def _cache_put(key, value):
    _CACHE[key] = value
    _CACHE.move_to_end(key)
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)


def _stamp(book_id):
    path = config.OUT_DIR / book_id / "人物关系-多幕.json"
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime, st.st_size


def render_matrix_v3(book_id, graph):
    """情感矩阵页；模板或数据不完整时返回 None。"""
    if not available("process"):
        return None
    stamp = _stamp(book_id)
    key = ("qc", book_id)
    if stamp:
        hit = _cache_get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    try:
        mod = _load("process")
        page = mod.build_page(graph,
                              graph_url="/graphs/" + quote(book_id, safe=""),
                              book_url="/")
    except Exception:
        return None
    if page is None:
        return None
    if stamp:
        _cache_put(key, (stamp, page))
    return page


def render_world_v3(book_id, graph):
    """世界观页；模板或数据不完整时返回 None。"""
    if not available("world"):
        return None
    stamp = _stamp(book_id)
    key = ("world", book_id)
    if stamp:
        hit = _cache_get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    q = quote(book_id, safe="")
    try:
        mod = _load("world")
        page = mod.build_page(graph, book_id,
                              graph_url="/graphs/" + q,
                              book_url="/",
                              qc_url="/qc/" + q)
    except Exception:
        return None
    if page is None:
        return None
    if stamp:
        _cache_put(key, (stamp, page))
    return page
