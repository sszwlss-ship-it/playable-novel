"""把旧项目的原文和产物接到新项目配置。

默认只检查。`--apply` 只写本项目被忽略的 paths.local.json，不触碰旧项目文件。
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

import config


def detect() -> dict:
    base = config.PROJECT_DIR.parents[1]
    root = base / "小说"
    return {"root": root, "out_dir": root / "剧情记录",
            "project": base / "tools"}


def apply_binding(paths: dict | None = None) -> Path:
    paths = paths or detect()
    payload = {
        "root": str(Path(paths["root"]).resolve()),
        "out_dir": str(config.OUT_DIR.resolve()),
        "legacy_out_dir": str(Path(paths["out_dir"]).resolve()),
        "llama_backend": "runtime/llama",
        "vendor": "runtime/llama/vendor",
    }
    config.PATHS_LOCAL.parent.mkdir(parents=True, exist_ok=True)
    config.PATHS_LOCAL.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return config.PATHS_LOCAL


def import_outputs(paths: dict | None = None) -> int:
    """把旧项目已有书籍产物补到新项目，已有文件一律保留。"""
    paths = paths or detect()
    source = Path(paths["out_dir"])
    target = Path(config.OUT_DIR)
    copied = 0
    if not source.is_dir():
        return copied
    for book_dir in source.iterdir():
        if not book_dir.is_dir() or book_dir.name.startswith(".") or "_AB_" in book_dir.name:
            continue
        target_dir = target / book_dir.name
        for item in book_dir.rglob("*"):
            if not item.is_file():
                continue
            relative = item.relative_to(book_dir)
            destination = target_dir / relative
            if destination.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, destination)
            copied += 1
    return copied


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="检查或绑定旧项目数据目录")
    parser.add_argument("--apply", action="store_true", help="写入本项目的 paths.local.json")
    parser.add_argument("--import", dest="do_import", action="store_true",
                        help="绑定后把旧项目书籍产物补到新项目，不覆盖已有文件")
    args = parser.parse_args(argv)
    found = detect()
    for key in ("root", "out_dir", "project"):
        path = Path(found[key])
        print(f"{key}: {path} · {'存在' if path.exists() else '缺失'}")
    if args.apply:
        target = apply_binding(found)
        print(f"已绑定：{target}")
    else:
        print("预演完成。确认路径后加 --apply 写入本项目配置。")
    if args.do_import:
        if not args.apply:
            apply_binding(found)
        print(f"已导入旧项目产物：{import_outputs(found)} 个文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
