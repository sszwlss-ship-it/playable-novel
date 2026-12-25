"""可持续开发用的代码、配置和运行数据路径约定。"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any


def data_dir(root_dir: Path) -> Path:
    return Path(os.environ.get("CHUANSHU_DATA_DIR") or (root_dir / "数据")).resolve()


def input_dir(root_dir: Path) -> Path:
    return Path(os.environ.get("CHUANSHU_INPUT_DIR") or (root_dir / "输入")).resolve()


def config_dir(root_dir: Path) -> Path:
    return Path(os.environ.get("CHUANSHU_CONFIG_DIR") or (root_dir / "配置")).resolve()


def _merge_config(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_config(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def load_config(root_dir: Path, filename: str, default: dict[str, Any] | None = None, *, local_overlay: bool = False) -> dict[str, Any]:
    cfg_root = config_dir(root_dir)
    base_path = cfg_root / filename
    try:
        base = json.loads(base_path.read_text(encoding="utf-8")) if base_path.exists() else copy.deepcopy(default or {})
    except (OSError, ValueError):
        base = copy.deepcopy(default or {})
    if not isinstance(base, dict):
        base = copy.deepcopy(default or {})
    if local_overlay:
        local_path = cfg_root / f"{Path(filename).stem}.local{Path(filename).suffix}"
        try:
            local = json.loads(local_path.read_text(encoding="utf-8")) if local_path.exists() else {}
        except (OSError, ValueError):
            local = {}
        if isinstance(local, dict):
            base = _merge_config(base, local)
    return base
