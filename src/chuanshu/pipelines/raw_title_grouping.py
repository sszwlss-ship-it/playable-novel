"""四步流程 v2 · 第一步：按原始文件名直接初分组。

设计原则（对应 feat/flow-v2）：
- 不调用任何书名清洗（不剥站点前缀、不剥章节范围、不算词根/信号词/版本词）；
- 不输出“谁和谁有关系”的边，直接让模型输出分组名单；
- 不用阈值、作者冲突规则自动否掉模型分组——作者/同名异书等留到第三步结合清洗后正文再判；
- 原始文件名原样送给模型，分组结果只作为初分组，后续第二步清洗正文、第三步由模型在组内定主本/番外/误放/多本合一。
"""

from __future__ import annotations

import hashlib
import json
import pathlib
from typing import Any

RAW_GROUPING_PROMPT_FALLBACK = (
    "你是中文小说书库的书名初分组助手。输入是一批原始文件名，没有经过任何清洗，可能包含站点前缀、域名、星号装饰、"
    "章节范围、卷次、版本词等，请原样看待，不要改写文件名。\n"
    "你的任务：1) 只根据文件名，判断哪些文件属于同一本书或同一书名家族，输出分组名单；"
    "2) 顺带识别文件名中明确写出的作者署名（如“作者：某某”“某某 著”），写入 authors。\n"
    '只输出 JSON：{"authors":{"raw_aaaa":"作者名"},"groups":[{"ids":["raw_aaaa","raw_bbbb"],"reason":"同一书名的不同版本"}]}。\n'
    "authors 只填文件名里明确出现的作者；没有明确写出的文件不要放进 authors，不要猜测、不要凭记忆补全；authors 不参与分组判定。\n"
    "每个分组至少 2 个 id；单本不要输出；同一个 id 只能出现在一个分组里；题材词相同不构成分组；拿不准不要强行并组。"
)

DEFAULT_BATCH_SIZE = 200
_SINGLE_GROUP_MAX_REASON = 60


def _raw_title_id(raw_filename: str, occurrence: int = 1) -> str:
    """只由原始文件名决定的稳定编号；不依赖清洗结果与模型输出."""
    key = str(raw_filename or "").strip()
    if occurrence > 1:
        key = f"{key}\x00{occurrence}"
    return "raw_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def build_raw_entries(raw_names: list[str] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把原始文件名列表规范化为带稳定 id 的初分组条目，文件名一个字都不改."""
    entries: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for item in raw_names or []:
        if isinstance(item, dict):
            raw_name = str(item.get("filename") or item.get("raw_name") or item.get("title") or "").strip()
            extra = {k: v for k, v in item.items() if k not in ("filename", "raw_name", "title", "id")}
        else:
            raw_name = str(item or "").strip()
            extra = {}
        if not raw_name:
            continue
        seen[raw_name] = seen.get(raw_name, 0) + 1
        entry = {
            "id": _raw_title_id(raw_name, seen[raw_name]),
            "filename": raw_name,
            "author": "",
        }
        entry.update(extra)
        entries.append(entry)
    return entries


def _load_system_prompt(root_dir: pathlib.Path | None) -> str:
    if root_dir is None:
        return RAW_GROUPING_PROMPT_FALLBACK
    try:
        from ..paths import config_dir
        from ..system.doctor import load_effective_prompt

        text = load_effective_prompt(config_dir(root_dir), "raw_title_grouping", RAW_GROUPING_PROMPT_FALLBACK).strip()
        return text or RAW_GROUPING_PROMPT_FALLBACK
    except Exception:
        return RAW_GROUPING_PROMPT_FALLBACK


def _build_user_payload(batch: list[dict[str, Any]]) -> str:
    # 只给 id 和原始文件名，不传任何清洗字段。
    items = [{"id": e["id"], "filename": e["filename"]} for e in batch]
    return json.dumps({"files": items}, ensure_ascii=False)


def _parse_groups(raw_text: str, allowed_ids: set[str]) -> list[dict[str, Any]]:
    """解析模型返回的分组名单；容忍 groups/list、ids/members 两种写法，丢弃非法 id 与单本."""
    if not raw_text or not raw_text.strip():
        return []
    try:
        from ..llm.gateway import salvage_json

        data = salvage_json(raw_text)
    except Exception:
        return []
    if isinstance(data, dict):
        raw_groups = data.get("groups")
    elif isinstance(data, list):
        raw_groups = data
    else:
        raw_groups = None
    if not isinstance(raw_groups, list):
        return []
    out: list[dict[str, Any]] = []
    for g in raw_groups:
        reason = ""
        if isinstance(g, dict):
            raw_ids = g.get("ids") if "ids" in g else g.get("members")
            reason = str(g.get("reason") or "").strip()[:_SINGLE_GROUP_MAX_REASON]
        elif isinstance(g, list):
            raw_ids = g
        else:
            continue
        if not isinstance(raw_ids, list):
            continue
        ids: list[str] = []
        for x in raw_ids:
            sid = str(x or "").strip()
            if sid in allowed_ids and sid not in ids:
                ids.append(sid)
        if len(ids) >= 2:
            out.append({"ids": ids, "reason": reason})
    return out


def _parse_authors(raw_text: str, allowed_ids: set[str]) -> dict[str, str]:
    """解析模型从原始文件名里明确读出的作者；没写作者的文件不返回，不做任何规则猜测."""
    if not raw_text or not raw_text.strip():
        return {}
    try:
        from ..llm.gateway import salvage_json

        data = salvage_json(raw_text)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    raw_authors = data.get("authors")
    pairs: list[tuple[Any, Any]] = []
    if isinstance(raw_authors, dict):
        pairs = list(raw_authors.items())
    elif isinstance(raw_authors, list):
        for item in raw_authors:
            if isinstance(item, dict):
                pairs.append((item.get("id"), item.get("author") or item.get("name")))
    out: dict[str, str] = {}
    for fid, val in pairs:
        sid = str(fid or "").strip()
        if sid not in allowed_ids:
            continue
        name = str(val or "").strip().strip("《》\"'“”").strip()
        if not name or len(name) > 30 or name.lower() in ("unknown", "none", "未知", "佚名", "不详", "无"):
            continue
        out[sid] = name
    return out


def _merge_overlapping_groups(raw_groups: list[dict[str, Any]]) -> list[list[str]]:
    """模型偶尔把同一 id 放进两组：按并查集合并，避免一人多组."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for g in raw_groups:
        ids = list(g.get("ids") or [])
        for i in range(1, len(ids)):
            union(ids[0], ids[i])
    buckets: dict[str, list[str]] = {}
    for sid in list(parent.keys()):
        buckets.setdefault(find(sid), []).append(sid)
    return [sorted(members) for members in buckets.values() if len(members) >= 2]


def group_raw_titles(
    raw_names: list[str] | list[dict[str, Any]],
    llm: Any,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    root_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """第一步主入口：只看原始文件名分批让模型初分组.

    返回结构保持简单：entries / groups / batches / stats。
    无模型或无输出时返回空分组（不退回旧规则编组）。
    """
    from .raw_file_ledger import clean_title_stem

    entries = build_raw_entries(raw_names)
    by_id = {e["id"]: e for e in entries}
    effective_batch = max(2, min(int(batch_size or DEFAULT_BATCH_SIZE), len(entries) or DEFAULT_BATCH_SIZE))
    # 同一书名的相邻文件留在同一批，便于模型比较分卷和版本。
    batches: list[list[dict[str, Any]]] = []
    if entries:
        stems = [clean_title_stem(e["filename"]) for e in entries]
        cur = 0
        n_total = len(entries)
        while cur < n_total:
            end = min(n_total, cur + effective_batch)
            while end < n_total and stems[end - 1] and stems[end - 1] == stems[end]:
                end += 1
            batches.append(entries[cur:end])
            cur = end

    sys_prompt = _load_system_prompt(root_dir)
    all_raw_groups: list[dict[str, Any]] = []
    batch_reports: list[dict[str, Any]] = []

    for bi, batch in enumerate(batches):
        allowed = {e["id"] for e in batch}
        text = ""
        err = ""
        if llm is not None:
            try:
                text, _meta = llm.generate_text(
                    [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": _build_user_payload(batch)},
                    ],
                    purpose="raw_title_grouping",
                    target=f"原始书名初分组（第 {bi + 1} 批 / {len(batch)} 本）",
                    temperature=0.1,
                    max_tokens=3200,
                )
            except Exception as exc:
                err = f"{type(exc).__name__}: {exc}"[:200]
        got = _parse_groups(text, allowed)
        authors = _parse_authors(text, allowed)
        for fid, author in authors.items():
            if fid in by_id:
                by_id[fid]["author"] = author
        all_raw_groups.extend(got)
        batch_reports.append(
            {"batch": bi, "size": len(batch), "groups": len(got), "authors": len(authors), "error": err}
        )

    merged_members = _merge_overlapping_groups(all_raw_groups)
    groups: list[dict[str, Any]] = []
    for members in sorted(merged_members, key=lambda m: (-len(m), m[0])):
        member_set = set(members)
        names = [e["filename"] for e in entries if e["id"] in member_set]
        reason = next((g.get("reason") or "" for g in all_raw_groups if set(g.get("ids") or []) & set(members)), "")
        group_id = "rtg_" + hashlib.sha256("|".join(sorted(members)).encode("utf-8")).hexdigest()[:12]
        groups.append(
            {
                "raw_group_id": group_id,
                "size": len(members),
                "member_ids": members,
                "raw_names": names,
                "name": " / ".join(names[:3]),
                "reason": reason,
                "source": "llm",
            }
        )

    grouped_ids = {m for g in groups for m in g["member_ids"]}
    return {
        "stats": {
            "files": len(entries),
            "batches": len(batches),
            "batch_size": effective_batch,
            "groups": len(groups),
            "grouped_files": len(grouped_ids),
            "singletons": len(entries) - len(grouped_ids),
        },
        "entries": entries,
        "groups": groups,
        "batches": batch_reports,
    }
