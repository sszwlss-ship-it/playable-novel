"""01_数据底座.md §1.2 不可变主键与确定性引文 ID 生成器."""

from __future__ import annotations

import hashlib
import secrets


def new_id(prefix: str) -> str:
    """生成 `<prefix>_<16位十六进制>` 不可变随机主键."""
    clean = prefix.rstrip("_")
    return f"{clean}_{secrets.token_hex(8)}"


def make_quote_id(edition_id: str, chunk_idx: int, line_start: int, verbatim_text: str) -> str:
    """确定性生成原句 ID：`q_` + sha256(edition_id|chunk_idx|line_start|verbatim_text)[:16]."""
    raw = f"{edition_id}|{int(chunk_idx)}|{int(line_start)}|{verbatim_text}".encode("utf-8")
    return "q_" + hashlib.sha256(raw).hexdigest()[:16]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_pair(entity_a: str, entity_b: str) -> tuple[str, str, bool]:
    """按字典序规范化无向关系两端，返回 (from_id, to_id, swapped)."""
    if entity_a == entity_b:
        raise ValueError("自环关系不合法: from_entity_id 不能等于 to_entity_id")
    if entity_a < entity_b:
        return entity_a, entity_b, False
    return entity_b, entity_a, True
