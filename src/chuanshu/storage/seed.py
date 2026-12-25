"""纯净库启动占位模块：已按零 Mock 规范移除预置演示假书."""

from __future__ import annotations
import pathlib
from typing import Any


def seed_initial_library_if_empty(root_dir: pathlib.Path, db: Any, blobs: Any, exts: Any) -> bool:
    return False
