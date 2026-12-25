"""按智能馆长项目规则递增版本.json。"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION_PATH = ROOT / "版本.json"
INIT_PATH = ROOT / "src" / "chuanshu" / "__init__.py"


def bump_version(current: str, *, bug: bool = False, feature: bool = False, architecture: bool = False, major: bool = False) -> str:
    if not re.fullmatch(r"[0-9]+\.[0-9]\.[0-9]", current):
        raise ValueError("版本号格式应为 主版本.十分位.百分位，例如 1.0.0")
    major_no, tenths, hundredths = map(int, current.split("."))
    if major:
        delta = 100
    elif architecture:
        delta = 10
    else:
        delta = int(bug) + 2 * int(feature)
    if not delta:
        raise ValueError("请选择至少一种变更类型")
    next_major, fraction = divmod(major_no * 100 + tenths * 10 + hundredths + delta, 100)
    next_tenths, next_hundredths = divmod(fraction, 10)
    return f"{next_major}.{next_tenths}.{next_hundredths}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按智能馆长版本规则递增版本")
    parser.add_argument("--bug", action="store_true", help="Bug 修复，增加 0.01")
    parser.add_argument("--feature", action="store_true", help="小功能，增加 0.02")
    parser.add_argument("--architecture", action="store_true", help="架构调整，增加 0.1")
    parser.add_argument("--major", action="store_true", help="整体大改，增加 1")
    parser.add_argument("--dry-run", action="store_true", help="只预览版本号")
    args = parser.parse_args(argv)
    data = json.loads(VERSION_PATH.read_text(encoding="utf-8"))
    old = str(data["version"])
    new = bump_version(old, bug=args.bug, feature=args.feature, architecture=args.architecture, major=args.major)
    if not args.dry_run:
        data["version"] = new
        VERSION_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        text = INIT_PATH.read_text(encoding="utf-8")
        text = re.sub(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{new}"', text, count=1)
        INIT_PATH.write_text(text, encoding="utf-8")
    print(f"{old} -> {new}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
