"""持久化数据的版本迁移入口。

迁移默认只改应用管理的数据文件，并在写回前保留 `.bak`。旧文件格式仍由
各自读取模块兼容，迁移可以重复执行。
"""
from __future__ import annotations

import argparse
import json
import shutil
from dataclasses import dataclass
from pathlib import Path

import config


@dataclass
class Migration:
    path: Path
    changed: bool
    message: str


def _read(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(path: Path, data: dict, apply: bool) -> None:
    if not apply:
        return
    backup = path.with_suffix(path.suffix + ".bak")
    if not backup.exists():
        shutil.copy2(path, backup)
    temp = path.with_suffix(path.suffix + ".migration.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _public_profiles() -> dict:
    """把运行时档案收敛为可发布的相对路径，绝不泄露本机模型位置。"""
    profiles = {}
    for name, source in (config.MODEL_PROFILES or {}).items():
        if not isinstance(source, dict):
            continue
        profile = dict(source)
        for key in ("model", "draft", "mmproj", "backend"):
            value = profile.get(key)
            if not isinstance(value, str) or not value:
                continue
            path = Path(value)
            if path.is_absolute():
                if key == "backend":
                    profile[key] = "runtime/llama"
                else:
                    profile[key] = "models/" + path.name
        profiles[name] = profile
    return profiles


def migrate_file(path: Path, *, apply: bool = False) -> Migration:
    data = _read(path)
    if not isinstance(data, dict):
        return Migration(path, False, "跳过：不是 JSON 对象或文件不存在")
    changed = False
    if "schemaVersion" not in data and "schema_version" in data:
        data["schemaVersion"] = data["schema_version"]
        changed = True
    if not changed:
        return Migration(path, False, "无需迁移")
    _write(path, data, apply)
    return Migration(path, True, "补齐 schemaVersion" + ("，已写回" if apply else "，预演"))


def paths(*, root: Path = None, out_dir: Path = None) -> list[Path]:
    root = Path(root or config.PROJECT_DIR)
    out_dir = Path(out_dir or config.OUT_DIR)
    found = []
    for path in (root / "配置" / "service.json", root / "配置" / "阶段模型.json",
                 root / "配置" / "models.json", out_dir / ".task.json"):
        if path.is_file():
            found.append(path)
    if out_dir.exists():
        found.extend(out_dir.glob("*/manifest.json"))
    return found


def migrate_all(*, root: Path = None, out_dir: Path = None, apply: bool = False) -> list[Migration]:
    rows = [migrate_file(path, apply=apply) for path in paths(root=root, out_dir=out_dir)]
    models = Path(root or config.PROJECT_DIR) / "配置" / "models.json"
    if not models.exists():
        if apply:
            models.parent.mkdir(parents=True, exist_ok=True)
            models.write_text(json.dumps({"schemaVersion": 1, "profiles": _public_profiles()},
                                         ensure_ascii=False, indent=2), encoding="utf-8")
        rows.append(Migration(models, True, "创建 models.json" + ("，已写回" if apply else "，预演")))
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="检查或迁移项目持久化数据")
    parser.add_argument("--apply", action="store_true", help="备份后实际写回")
    args = parser.parse_args(argv)
    rows = migrate_all(apply=args.apply)
    for row in rows:
        print(f"{row.path}: {row.message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
