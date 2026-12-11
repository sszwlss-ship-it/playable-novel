"""中文长篇小说人物关系图谱 v3 增强管线（纯 Python 3.11 标准库实现）。"""

from .vocab_and_schema import (
    ALIAS_JUDGE_PROMPT,
    ALIAS_JUDGE_SCHEMA,
    BOND_VOCAB,
    KIN_VOCAB,
    MULTI_LABEL_EXTRACTION_PROMPT,
    SOCIAL_VOCAB,
)

__all__ = [
    "KIN_VOCAB",
    "SOCIAL_VOCAB",
    "BOND_VOCAB",
    "ALIAS_JUDGE_PROMPT",
    "ALIAS_JUDGE_SCHEMA",
    "MULTI_LABEL_EXTRACTION_PROMPT",
]
