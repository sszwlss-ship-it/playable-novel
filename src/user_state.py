"""用户状态的读写（数据契约 §四）。

存储位置：PROJECT_DIR / 状态 / state.json
只写这个文件，不写 输出/。
文件损坏时备份为 state.json.bad 并重建空结构。
键名是书 ID（带书名号，与 books[].id 同源）。
"""
from __future__ import annotations

import json
import shutil
import threading
from functools import wraps
from pathlib import Path
from typing import Any

import config

STATE_DIR  = config.PROJECT_DIR / "状态"
STATE_FILE = STATE_DIR / "state.json"
_lock = threading.RLock()


def _serialized(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return call

EMPTY_STATE: dict[str, Any] = {
    "schemaVersion": 1,
    "reading":    {},   # { "<书id>": { "lastChunk": int, "updatedAt": str } }
    "manualTags": {},   # { "<书id>": ["在读", "收藏", ...] }
    "shelves":    {},   # { "想读": ["书id", ...], ... }
    "recent":     [],   # 最近打开的书 id（最新在前）
    "prefs": {
        "theme":    "dark",
        "fontSize": "中",
        "sort":     "recent",
        "gridCols": 3,
        "showHiddenDirs": False,
        "heroAutoplay":   True,
    },
}


def _ensure_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)


@_serialized
def read() -> dict:
    """读 state.json；不存在返回空结构；损坏时备份并重建。"""
    _ensure_dir()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
        if not isinstance(data, dict):
            raise ValueError("root is not an object")
        state = dict_deep_copy(EMPTY_STATE)
        for key in ("reading", "manualTags", "shelves", "prefs"):
            if isinstance(data.get(key), dict):
                state[key].update(data[key])
        if isinstance(data.get("recent"), list):
            state["recent"] = data["recent"]
        font = state["prefs"].get("fontSize")
        state["prefs"]["fontSize"] = {"sm": "小", "base": "中", "lg": "大"}.get(font, font) if isinstance(font, str) else "中"
        # 界面偏好的唯一来源是 ui.json，兼容旧 state 消费方。
        import site_config
        ui = site_config.effective_ui()
        for key in state["prefs"]:
            if key in ui:
                state["prefs"][key] = ui[key]
        return state
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        bad = STATE_FILE.with_suffix(".json.bad")
        try:
            shutil.copy2(STATE_FILE, bad)
        except OSError:
            pass
        return dict_deep_copy(EMPTY_STATE)


@_serialized
def write(state: dict) -> None:
    """原子写 state.json（tmp → rename）。"""
    _ensure_dir()
    if not isinstance(state, dict):
        raise TypeError("state must be a dict")
    tmp = STATE_FILE.with_suffix(".json.tmp")
    text = json.dumps(state, ensure_ascii=False, indent=2)
    tmp.write_bytes(text.encode("utf-8"))   # 按字节写，避免 CRLF 漂移
    tmp.replace(STATE_FILE)


@_serialized
def merge(partial: dict) -> dict:
    """把 partial 浅合并到现有 state 并写回，返回合并后的完整 state。
    partial 只能包含 reading / manualTags / shelves / recent / prefs 顶层键。
    """
    allowed = {"reading", "manualTags", "shelves", "recent", "prefs"}
    if not isinstance(partial, dict):
        raise ValueError("状态必须是对象")
    unknown = set(partial) - allowed
    if unknown:
        raise ValueError(f"不允许修改的顶层键：{unknown}")
    for key, value in partial.items():
        if key == "recent":
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise ValueError("recent 必须是书名数组")
        elif not isinstance(value, dict):
            raise ValueError(f"{key} 必须是对象")
        elif key == "reading":
            for entry in value.values():
                if not isinstance(entry, dict):
                    raise ValueError("阅读进度必须是对象")
                chunk = entry.get("lastChunk")
                if isinstance(chunk, bool) or not isinstance(chunk, int) or chunk < 1:
                    raise ValueError("lastChunk 必须是正整数")
                original = entry.get("originalChapter")
                if original is not None and (isinstance(original, bool) or not isinstance(original, int) or original < 1):
                    raise ValueError("originalChapter 必须是正整数")
                if "mode" in entry and entry["mode"] not in ("source", "recap"):
                    raise ValueError("阅读模式须为 source 或 recap")
        elif key in ("manualTags", "shelves"):
            if not all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in value.values()):
                raise ValueError(f"{key} 的值必须是字符串数组")
    if "prefs" in partial:
        import site_config
        prefs = partial["prefs"]
        ui_patch = {k: v for k, v in prefs.items() if k in site_config.default_ui()}
        if ui_patch:
            site_config.update_section("ui", ui_patch)
    state = read()
    for k in allowed:
        if k not in partial:
            continue
        if k == "recent":
            state[k] = partial[k]
        elif k == "reading":
            for book, bookmark in partial[k].items():
                prior = state[k].get(book)
                state[k][book] = {**(prior if isinstance(prior, dict) else {}), **bookmark}
        elif isinstance(partial[k], dict):
            if k not in state or not isinstance(state[k], dict):
                state[k] = {}
            state[k].update(partial[k])
        else:
            state[k] = partial[k]
    write(state)
    return state


def dict_deep_copy(d: dict) -> dict:
    return json.loads(json.dumps(d))
