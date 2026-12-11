"""应用版本信息的唯一读取入口。"""
from __future__ import annotations

import json
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent.parent
VERSION_PATH = PROJECT_DIR / "版本.json"
DEFAULT_VERSION = "0.1.0"


def load() -> dict:
    try:
        data = json.loads(VERSION_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    version = str(data.get("version") or DEFAULT_VERSION).strip() or DEFAULT_VERSION
    return {
        "product": str(data.get("product") or "穿书"),
        "version": version,
        "channel": str(data.get("channel") or "portable"),
        "build": str(data.get("build") or ""),
    }


INFO = load()
VERSION = INFO["version"]
