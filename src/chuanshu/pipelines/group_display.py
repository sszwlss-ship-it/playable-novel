"""标题组展示名去重（避免同名不同标点版本在组名里重复 3~4 次）."""

from __future__ import annotations

import re
from typing import Iterable


def _title_dedupe_key(text: str) -> str:
    return re.sub(r"[\s《》·:：\-—!！?？。，,、]+", "", str(text or "")).lower()


def unique_display_titles(titles: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in titles or []:
        s = str(raw or "").strip()
        if not s:
            continue
        key = _title_dedupe_key(s)
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def group_display_name(titles: Iterable[str], limit: int = 3) -> str:
    uniq = unique_display_titles(list(titles or []))
    return " / ".join(uniq[:limit]) if uniq else "未命名标题组"
