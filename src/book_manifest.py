"""按书维护阶段产物清单。

manifest 是书级事实索引。旧产物仍按原路径保存，清单只登记它们的存在、
大小、更新时间和内容指纹，供后续阶段判断输入是否过期。
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import config
from process_utils import replace_file

SCHEMA_VERSION = 1
CONTENT_VERSION = 1
ARTIFACTS = {
    "recap": ("*_解说.md",),
    "plan": ("*_解说.md.plan.json",),
    "metrics": ("耗时质量.jsonl",),
    "graph": ("人物关系-多幕.json",),
    "graphPage": ("人物全景图-多幕.html",),
    "dossier": ("人物档案.json",),
    "places": ("地点.json",),
    "visualSpec": ("画面设定.json",),
    "artManifest": ("画面资产/manifest.json", "assets/manifest.json"),
}
STAGE_ARTIFACTS = {
    "raw": None,
    "split": "plan",
    "tag": None,
    "recap": "recap",
    "graph": "graph",
    "dossier": "dossier",
    "cover": "artManifest",
    "immersive": None,
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _file_record(path: Path, book_dir: Path) -> dict:
    stat = path.stat()
    return {
        "path": path.relative_to(book_dir).as_posix(),
        "bytes": stat.st_size,
        "modifiedAt": datetime.fromtimestamp(stat.st_mtime, timezone.utc).astimezone().isoformat(timespec="seconds"),
        "sha256": _sha256(path),
    }


def _find_artifact(book_dir: Path, patterns: tuple[str, ...]) -> Path | None:
    for pattern in patterns:
        direct = book_dir / pattern
        if direct.is_file():
            return direct
        matches = sorted(book_dir.glob(pattern))
        if matches:
            return matches[0]
    return None


def build(book_id: str, *, root: Path = None, out_dir: Path = None,
          stages: list | None = None) -> dict:
    root = Path(root or config.ROOT)
    out_dir = Path(out_dir or config.OUT_DIR)
    book_dir = out_dir / book_id
    source = root / f"{book_id}.txt"
    artifacts = {}
    if book_dir.is_dir():
        for name, patterns in ARTIFACTS.items():
            path = _find_artifact(book_dir, patterns)
            if path:
                artifacts[name] = _file_record(path, book_dir)
    source_record = None
    if source.is_file():
        source_record = _file_record(source, root)
    stage_rows = {}
    for row in stages or []:
        if isinstance(row, dict) and row.get("id"):
            stage_rows[row["id"]] = {
                "state": row.get("state", "pending"),
                "detail": row.get("detail", ""),
                "artifact": artifacts.get(STAGE_ARTIFACTS.get(row["id"], row["id"])),
            }
    return {
        "schemaVersion": SCHEMA_VERSION,
        "contentVersion": CONTENT_VERSION,
        "bookId": book_id,
        "updatedAt": _now(),
        "source": source_record,
        "artifacts": artifacts,
        "stages": stage_rows,
    }


def write(book_id: str, *, root: Path = None, out_dir: Path = None,
          stages: list | None = None) -> Path:
    out_dir = Path(out_dir or config.OUT_DIR)
    book_dir = out_dir / book_id
    book_dir.mkdir(parents=True, exist_ok=True)
    target = book_dir / "manifest.json"
    temp = target.with_suffix(".json.tmp")
    temp.write_text(json.dumps(build(book_id, root=root, out_dir=out_dir, stages=stages),
                               ensure_ascii=False, indent=2), encoding="utf-8")
    replace_file(temp, target)
    return target


def read(book_id: str, *, out_dir: Path = None) -> dict | None:
    path = Path(out_dir or config.OUT_DIR) / book_id / "manifest.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if "schemaVersion" not in data and "schema_version" in data:
        data["schemaVersion"] = data["schema_version"]
    return data


def source_matches(manifest: dict, *, book_id: str, root: Path = None) -> bool:
    """判断清单对应的原文是否仍是当前版本。"""
    source = (manifest or {}).get("source")
    if not isinstance(source, dict):
        return False
    path = Path(root or config.ROOT) / f"{book_id}.txt"
    try:
        stat = path.stat()
        modified = datetime.fromtimestamp(stat.st_mtime, timezone.utc).astimezone().isoformat(timespec="seconds")
        if source.get("bytes") == stat.st_size and source.get("modifiedAt") == modified:
            return True
        return source.get("sha256") == _sha256(path)
    except OSError:
        return False


def overlay_stages(book_id: str, stages: list, *, root: Path = None,
                   out_dir: Path = None) -> list:
    """读取持久化阶段状态，保留当前队列中的运行态。"""
    manifest = read(book_id, out_dir=out_dir)
    if not manifest or not source_matches(manifest, book_id=book_id, root=root):
        return stages
    stored = manifest.get("stages")
    if not isinstance(stored, dict):
        return stages
    result = []
    transient = {"running", "queued"}
    for row in stages or []:
        current = dict(row)
        saved = stored.get(current.get("id"))
        if isinstance(saved, dict) and current.get("state") not in transient:
            if saved.get("state") in {"completed", "failed", "partial", "partial_failed", "pending", "stale"}:
                current["state"] = saved["state"]
                if saved.get("detail"):
                    current["detail"] = saved["detail"]
        result.append(current)
    return result


def update_stage(book_id: str, stage_id: str, state: str, detail: str = "",
                 *, root: Path = None, out_dir: Path = None) -> Path:
    """更新单个阶段并重新扫描产物，作为任务收口的唯一写入口。"""
    current = read(book_id, out_dir=out_dir) or build(book_id, root=root, out_dir=out_dir)
    rows = current.get("stages") if isinstance(current.get("stages"), dict) else {}
    rows = dict(rows)
    prior = rows.get(stage_id) if isinstance(rows.get(stage_id), dict) else {}
    rows[stage_id] = {"state": state, "detail": detail or prior.get("detail", ""),
                      "artifact": prior.get("artifact")}
    current["stages"] = rows
    current["updatedAt"] = _now()
    out_dir = Path(out_dir or config.OUT_DIR)
    book_dir = out_dir / book_id
    book_dir.mkdir(parents=True, exist_ok=True)
    target = book_dir / "manifest.json"
    temp = target.with_suffix(".json.tmp")
    fresh = build(book_id, root=root, out_dir=out_dir, stages=[])
    current["source"] = fresh.get("source")
    current["artifacts"] = fresh.get("artifacts", {})
    for key, row in rows.items():
        if isinstance(row, dict):
            artifact_key = STAGE_ARTIFACTS.get(key, key)
            row["artifact"] = current["artifacts"].get(artifact_key) if artifact_key else None
    temp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    replace_file(temp, target)
    return target


def sync_all(*, root: Path = None, out_dir: Path = None) -> list[Path]:
    root = Path(root or config.ROOT)
    out_dir = Path(out_dir or config.OUT_DIR)
    ids = {p.stem for p in root.glob("*.txt")} if root.exists() else set()
    ids.update(p.name for p in out_dir.iterdir() if p.is_dir() and not p.name.startswith(".")) if out_dir.exists() else None
    return [write(book_id, root=root, out_dir=out_dir) for book_id in sorted(ids)]


def sync_catalog(catalog: dict, *, root: Path = None, out_dir: Path = None) -> list[Path]:
    """用书架已经算出的阶段状态生成清单，避免再次猜测状态。"""
    root = Path(root or config.ROOT)
    out_dir = Path(out_dir or config.OUT_DIR)
    paths = []
    for book in catalog.get("books") or []:
        if not isinstance(book, dict) or not book.get("id"):
            continue
        paths.append(write(book["id"], root=root, out_dir=out_dir,
                           stages=book.get("stages") or []))
    return paths


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成每本书的 manifest.json")
    parser.add_argument("--book", default="", help="只更新一本书")
    args = parser.parse_args(argv)
    paths = [write(args.book)] if args.book else sync_all()
    print(f"已更新 {len(paths)} 份 manifest.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
