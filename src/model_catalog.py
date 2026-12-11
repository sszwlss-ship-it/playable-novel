"""模型档案的只读视图与本机可用性检查。"""
from __future__ import annotations

from pathlib import Path

import config


def _path_value(profile: dict, key: str) -> Path | None:
    value = profile.get(key)
    if not isinstance(value, str) or not value.strip():
        return None
    return Path(value)


def profile_status(name: str, profile: dict) -> dict:
    model = _path_value(profile, "model")
    draft = _path_value(profile, "draft")
    mmproj = _path_value(profile, "mmproj")
    missing = [str(model)] if model and not model.is_file() else []
    optional_missing = [str(path) for path in (draft, mmproj) if path and not path.is_file()]
    return {
        "id": name,
        "label": str(profile.get("label") or name),
        "ready": not missing,
        "model": str(model) if model else "",
        "modelFile": model.name if model else "",
        "context": profile.get("context"),
        "prompt": profile.get("prompt", ""),
        "missing": missing,
        "optionalMissing": optional_missing,
        "manualDownload": True,
        "download": dict(profile.get("download") or {}),
    }


def list_profiles() -> list[dict]:
    return [profile_status(name, profile)
            for name, profile in config.MODEL_PROFILES.items()
            if isinstance(profile, dict)]


def summary() -> dict:
    profiles = list_profiles()
    return {"active": config.ACTIVE_MODEL, "profiles": profiles,
            "readyCount": sum(1 for item in profiles if item["ready"]),
            "totalCount": len(profiles)}
