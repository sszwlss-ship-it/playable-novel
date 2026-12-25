"""应用用户在设置中确认的编目规则。"""

from __future__ import annotations

from typing import Any

from ..assistant.memory_store import human_locked_work_fields
from ..storage.db import utc_now_iso

SETTINGS_KEY = "catalog_rules"


def validate_catalog_rules(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict) or set(value) - {"author_aliases", "title_tags"}:
        raise ValueError("编目规则只能包含作者别名和书名标签")

    def entries(key: str):
        rules = value.get(key, {})
        if not isinstance(rules, dict) or len(rules) > 500:
            raise ValueError("每类编目规则最多可保存 500 条")
        seen = set()
        for name, target in rules.items():
            label = clean_text(name)
            normalized = label.casefold()
            if normalized in seen:
                raise ValueError(f"规则重复：{label}")
            seen.add(normalized)
            yield label, target

    def clean_text(text: Any, limit: int = 100) -> str:
        if (
            not isinstance(text, str) or not text.strip() or len(text.strip()) > limit
            or any(ord(char) < 32 or char in "<>" for char in text)
        ):
            raise ValueError(f"书名、作者名和标签均须为非空文字，每项最多 {limit} 字")
        return text.strip()

    aliases = {name: clean_text(target) for name, target in entries("author_aliases")}
    alias_keys = {name.casefold() for name in aliases}
    if any(author.casefold() in alias_keys for author in aliases.values()):
        raise ValueError("作者别名须直接指向正式署名，正式署名不能同时是别名")
    tags = {}
    for title, values in entries("title_tags"):
        if not isinstance(values, list) or not 1 <= len(values) <= 12:
            raise ValueError(f"《{title}》需要填写 1 到 12 个标签")
        tags[title] = list(dict.fromkeys(clean_text(tag, 18) for tag in values))
    return {"author_aliases": aliases, "title_tags": tags}


def load_catalog_rules(db: Any) -> tuple[dict[str, str], dict[str, list[str]]]:
    try:
        rules = validate_catalog_rules(db.get_settings_dict().get(SETTINGS_KEY, {}))
    except ValueError:
        return {}, {}
    return (
        {name.casefold(): target for name, target in rules["author_aliases"].items()},
        {title.casefold(): tags for title, tags in rules["title_tags"].items()},
    )


def apply_author_alias(db: Any, work_id: str, aliases: dict[str, str], author: str) -> bool:
    if author.strip().casefold() not in aliases:
        return False
    with db.write() as conn:
        if {"author", "edition_spine"} & human_locked_work_fields(conn, work_id):
            return False
        return bool(conn.execute(
            "UPDATE works SET author = ?, updated_at = ? WHERE work_id = ? AND author = ? AND deleted_at IS NULL",
            (aliases[author.strip().casefold()], utc_now_iso(), work_id, author),
        ).rowcount)
