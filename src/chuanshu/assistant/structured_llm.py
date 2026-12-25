"""面向本地 35B-A3B / 9B~12B 量化模型的结构化推理网关与高信噪比工作台快照组装器.

设计依据（社区 Qwen3/3.5/4-35B-A3B MoE + Instructor + llama.cpp GBNF 最佳实践）：
1. 本地 35B-A3B Q4_K_M 每个 Token 仅激活约 3B 参数：绝不能裸塞上万字全库表或深度嵌套 JSON Schema；
2. 优先复用开源 `instructor` + `pydantic`（若环境已装），并在底层 `LocalLLMDriver` 原生内置同构的
   「扁平 GBNF JSON Schema 语法锁 + Pydantic 强类型校验 + 错误回喂单轮自纠错（Validation Re-ask）」；
3. 提供 `GroundedWorkspaceBriefBuilder`：在对话前按消息关键词毫秒级预捞关联的真实书籍 ID、作者、标签与当前书架列，
   解决 2.5 版只喂 5 个统计整数导致大模型“瞎编书号或只会报书数、没法真干活”的痛点。
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Callable, TypeVar

from ..llm.driver import LocalLLMDriver
from ..llm.gateway import salvage_json, strip_thinking_blocks
from ..storage.db import Db
from ..storage.extensions import ExtensionManager

try:
    import instructor  # type: ignore[import-not-found]
    from openai import OpenAI  # type: ignore[import-not-found]

    INSTRUCTOR_AVAILABLE = True
except ImportError:
    instructor = None
    OpenAI = None
    INSTRUCTOR_AVAILABLE = False

try:
    import jieba  # type: ignore[import-not-found]

    JIEBA_AVAILABLE = True
except ImportError:
    jieba = None
    JIEBA_AVAILABLE = False

T = TypeVar("T")

STOPWORDS_CJK = {
    "馆长", "馆员", "记住", "以后", "凡是", "另外", "最近", "不想", "遇到", "给我",
    "一下", "什么", "哪些", "帮我", "书库", "图书馆", "目前", "现在", "多少", "本书",
    "这本", "那本", "里面", "出来", "单独", "可以", "不要", "千万", "老板", "交代",
}


def extract_cjk_search_tokens(text: str, max_tokens: int = 8) -> list[str]:
    """提取适合本地 SQLite 检索的关键词（优先使用开源 jieba 分词，无依赖时回退至引号提取+中文词块切分）."""
    raw = (text or "").strip()
    if not raw:
        return []

    tokens: list[str] = []
    # 1. 优先保留书名号/引号中的精确实体
    for m in re.findall(r"[《「『“”\"']([^》」』“”\"']{2,20})[》」』“”\"']", raw):
        t = m.strip()
        if t and t not in STOPWORDS_CJK and t not in tokens:
            tokens.append(t)

    # 2. 提取「有哪些XX写的书」「凡是XX的书」「作者XX」等高频句式槽位
    cleaned_q = re.sub(r"(?:帮我|请问|馆里|书库里|查一下|找一下|看看|有哪些|有没有|凡是|以后|记住)", " ", raw)
    for m in re.findall(r"([\u4e00-\u9fffA-Za-z·]{2,8}?)(?:写的|的书|的作品|的小说|著)", cleaned_q):
        t = m.strip()
        if t and t not in STOPWORDS_CJK and t not in tokens:
            tokens.append(t)

    # 3. 开源 jieba 分词或纯标准库 CJK 连续词块提取
    if JIEBA_AVAILABLE and jieba is not None:
        for w in jieba.cut(raw):
            w_s = w.strip()
            if 2 <= len(w_s) <= 8 and w_s not in STOPWORDS_CJK and re.search(r"[\u4e00-\u9fffA-Za-z0-9]", w_s):
                if w_s not in tokens:
                    tokens.append(w_s)
    else:
        for chunk in re.findall(r"[\u4e00-\u9fff]{2,8}|[A-Za-z0-9_]{3,16}", raw):
            if chunk not in STOPWORDS_CJK and chunk not in tokens:
                tokens.append(chunk)
            # 对 4~8 字无标点短语补充首尾 2 字词根（如「辰东的书」->「辰东」）
            if len(chunk) >= 4:
                head2 = chunk[:2]
                if head2 not in STOPWORDS_CJK and head2 not in tokens:
                    tokens.append(head2)

    return tokens[:max_tokens]


def flatten_schema_for_llama_gbnf(schema: dict[str, Any]) -> dict[str, Any]:
    """内联展开 Pydantic 生成的 `$defs` / `$ref`，确保 llama-server GBNF 语法编译器 100% 稳定解析."""
    raw = copy.deepcopy(schema)
    defs = raw.pop("$defs", {}) or raw.pop("definitions", {})

    def _resolve(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                ref_key = str(node["$ref"]).split("/")[-1]
                if ref_key in defs:
                    return _resolve(copy.deepcopy(defs[ref_key]))
            cleaned: dict[str, Any] = {}
            for k, v in node.items():
                if k in ("title", "default", "description"):
                    continue
                cleaned[k] = _resolve(v)
            return cleaned
        if isinstance(node, list):
            return [_resolve(x) for x in node]
        return node

    return _resolve(raw)


class StructuredLLMClient:
    """结合 Instructor 思想与 llama-server GBNF 的本地小模型容错结构化推理客户端."""

    def __init__(self, llm: LocalLLMDriver) -> None:
        self.llm = llm

    def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        json_schema: dict[str, Any] | None = None,
        purpose: str,
        target: str,
        temperature: float = 0.15,
        max_tokens: int = 640,
        validator_fn: Callable[[T], str | None] | None = None,
        fallback_fn: Callable[[], T] | None = None,
        max_reasks: int = 1,
    ) -> tuple[T, dict[str, Any]]:
        """执行 GBNF 约束推理 -> Pydantic 校验 -> 自定义业务校验；若失败自动回喂错误自纠错重试 1 次."""
        effective_schema = json_schema
        if effective_schema is None and hasattr(response_model, "model_json_schema"):
            effective_schema = flatten_schema_for_llama_gbnf(response_model.model_json_schema())  # type: ignore[attr-defined]

        # 若本地没有在线 llama-server 且无 mock_streamer，直接走确定性兜底避免无谓拼装
        if not self.llm.is_live_online():
            if fallback_fn is not None:
                return fallback_fn(), {"mode": "offline_deterministic", "reasks": 0}
            return response_model.model_validate({}), {"mode": "offline_empty", "reasks": 0}  # type: ignore[attr-defined]

        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        last_error_msg = ""
        reasks_used = 0

        # 支持在同一把 SingleFlight 原子锁内完成首轮生成 + 潜在错误重问，保住 Slot 0 KV Cache！
        with self.llm.two_tap_atomic_session():
            for attempt in range(max_reasks + 1):
                cur_temp = temperature if attempt == 0 else max(0.05, round(temperature * 0.5, 2))
                raw_text, meta = self.llm.generate_text(
                    messages=messages,
                    purpose=purpose if attempt == 0 else f"{purpose}_reask",
                    target=target,
                    temperature=cur_temp,
                    max_tokens=max_tokens,
                    json_schema=effective_schema,
                    fallback_fn=None,
                )
                cleaned = strip_thinking_blocks(raw_text)
                try:
                    parsed_dict = salvage_json(cleaned)
                    if not isinstance(parsed_dict, dict):
                        raise ValueError("顶层 JSON 必须是对象 (object)")
                    # 检查必填键是否真的出现在模型输出中（防止空对象 `{}` 或无关 `{"ok": true}` 蒙混过关）
                    req_keys = (effective_schema or {}).get("required") or []
                    missing_req = [rk for rk in req_keys if rk not in parsed_dict]
                    if missing_req:
                        raise ValueError(f"缺少必填字段: {', '.join(missing_req)}")

                    validated: T = response_model.model_validate(parsed_dict)  # type: ignore[attr-defined]
                    if validator_fn is not None:
                        biz_err = validator_fn(validated)
                        if biz_err:
                            raise ValueError(biz_err)
                    return validated, {**meta, "mode": "llm_structured", "reasks": reasks_used}
                except Exception as exc:
                    last_error_msg = str(exc)[:260]
                    if attempt < max_reasks:
                        reasks_used += 1
                        messages.append({"role": "assistant", "content": cleaned[:600] or "{}"})
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    f"【结构化校验未通过】原因：{last_error_msg}。\n"
                                    f"请严格按给定 JSON Schema 修正并仅输出合法的 JSON 对象（必填字段：{', '.join((effective_schema or {}).get('required') or [])}）。"
                                ),
                            }
                        )
                        continue

        if fallback_fn is not None:
            return fallback_fn(), {"mode": f"fallback_after_validation_error:{last_error_msg[:80]}", "reasks": reasks_used}
        raise ValueError(f"本地模型结构化输出校验失败: {last_error_msg}")


class GroundedWorkspaceBriefBuilder:
    """为 35B-A3B 模型构建 <= 900 字的高信噪比真实馆藏快照，让模型拿到真实 work_id / 作者 / 标签去干实活."""

    def __init__(self, db: Db, exts: ExtensionManager) -> None:
        self.db = db
        self.exts = exts

    def build_brief(
        self,
        *,
        user_message: str,
        focus_work_id: str | None = None,
        max_candidates: int = 8,
    ) -> dict[str, Any]:
        conn = self.db.read_conn()
        settings = self.db.get_settings_dict()
        shelf_rows = list(settings.get("shelf_rows") or ["殿堂封神榜"])

        all_works = conn.execute(
            """SELECT w.work_id, w.title, w.author, w.logline, w.series_id, w.work_kind, w.continuity_lane,
                      COALESCE(e.char_count, 0) AS char_count, COALESCE(e.chapter_count, 0) AS chapter_count
               FROM works w LEFT JOIN editions e ON e.edition_id = w.active_edition_id
               WHERE w.deleted_at IS NULL AND w.is_hidden = 0
               ORDER BY w.sort_pin DESC, w.created_at DESC"""
        ).fetchall()

        tags_by_wid: dict[str, list[str]] = {}
        for tv in self.exts.get_effective_values(target_kind="work", ext_key="work.tags"):
            if isinstance(tv["payload"], list):
                tags_by_wid[tv["target_id"]] = [str(x) for x in tv["payload"]]

        tokens = extract_cjk_search_tokens(user_message)
        scored: list[tuple[int, dict[str, Any]]] = []
        for idx, r in enumerate(all_works):
            w = dict(r)
            wid = w["work_id"]
            w_tags = tags_by_wid.get(wid, [])
            w["tags"] = w_tags
            score = 0
            if focus_work_id and wid == focus_work_id:
                score += 100
            hay = f"{w['title']} {w['author']} {' '.join(w_tags)} {(w['logline'] or '')[:80]}"
            if w["author"] and len(w["author"]) >= 2 and w["author"] in user_message:
                score += 60
            if w["title"] and len(w["title"]) >= 2 and w["title"] in user_message:
                score += 60
            for tok in tokens:
                if tok == w["author"] or tok == w["title"]:
                    score += 50
                elif tok in hay:
                    score += 20
            # 保留前几本代表作作为兜底可见上下文
            if score == 0 and idx < 4:
                score = 4 - idx
            if score > 0:
                scored.append((score, w))

        scored.sort(key=lambda x: -x[0])
        picked = [w for _, w in scored[:max_candidates]]
        valid_work_ids = {r["work_id"] for r in all_works}

        lines = [
            f"【实时馆藏底座】全馆有效作品 {len(all_works)} 部｜当前首页书架列：{'、'.join(str(s) for s in shelf_rows[:10])}"
        ]
        if picked:
            lines.append("【当前对话关联候选藏书（仅可使用下列真实 work_id，严禁编造）】")
            for w in picked:
                tag_str = "、".join(w["tags"][:4]) if w["tags"] else "未打标"
                lines.append(
                    f"- [{w['work_id']}] 《{w['title']}》（作者：{w['author'] or '佚名'}｜{w['work_kind']}/{w['continuity_lane']}｜"
                    f"{w['chapter_count']}章/{w['char_count']}字｜标签：{tag_str}）导语：{(w['logline'] or '')[:48]}"
                )

        return {
            "total_works": len(all_works),
            "shelf_rows": shelf_rows,
            "candidates": picked,
            "valid_work_ids": valid_work_ids,
            "prompt_block": "\n".join(lines)[:920],
        }
