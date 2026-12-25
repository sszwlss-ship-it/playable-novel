"""Pydantic v2 强类型数据契约门卫（内置标准库降级兜底，确保解压即用零崩溃）.

穿书 2.6 升级重点：
1. 三级分级记忆卡片新增「置顶永久结晶槽（pinned_golden_rules / pinned_notes，9~10分永不挤丢）」、
   「可执行结构化馆规（structured_directives）」与「新旧改口修正历史（superseded_history）」；
2. 对话叮嘱捕捉与有界查库规划契约（ChatTurnPlan + CapturedDirectiveItem）；
3. OpenClaw 三阶做梦记忆整合契约（DreamPoolEntry / DreamDecisionItem / DreamCycleReport）；
4. 考据馆员动态多步追问探针契约（LibrarianStepDecision + MailboxEnvelope.investigation_trace）。
"""

from __future__ import annotations

from typing import Any, Literal, get_type_hints

try:
    from pydantic import BaseModel, ConfigDict, Field

    PYDANTIC_AVAILABLE = True
except ImportError:  # pragma: no cover - 纯标准库极限兜底
    PYDANTIC_AVAILABLE = False

    def Field(default: Any = None, *, default_factory: Any = None, **kwargs: Any) -> Any:  # type: ignore[misc]
        if default_factory is not None:
            return default_factory()
        return default

    class ConfigDict(dict):  # type: ignore[no-redef]
        pass

    class BaseModel:  # type: ignore[no-redef]
        def __init__(self, **data: Any) -> None:
            try:
                annotations = get_type_hints(self.__class__)
            except (NameError, TypeError):
                annotations = getattr(self.__class__, "__annotations__", {})

            def coerce(annotation: Any, value: Any) -> Any:
                origin = getattr(annotation, "__origin__", None)
                args = getattr(annotation, "__args__", ())
                if value is None:
                    return None
                if origin is list and args and isinstance(value, list):
                    return [coerce(args[0], item) for item in value]
                if origin is dict and len(args) == 2 and isinstance(value, dict):
                    return {key: coerce(args[1], item) for key, item in value.items()}
                if isinstance(value, dict) and isinstance(annotation, type) and issubclass(annotation, BaseModel):
                    return annotation(**value)
                return value

            for k in annotations:
                if k in data:
                    setattr(self, k, coerce(annotations[k], data[k]))
                elif hasattr(self.__class__, k):
                    val = getattr(self.__class__, k)
                    setattr(
                        self,
                        k,
                        list(val) if isinstance(val, list) else (dict(val) if isinstance(val, dict) else val),
                    )
                else:
                    setattr(self, k, None)
            for k, v in data.items():
                if not hasattr(self, k):
                    setattr(self, k, v)

        def model_dump(self) -> dict[str, Any]:
            out: dict[str, Any] = {}
            for k, v in self.__dict__.items():
                if isinstance(v, BaseModel):
                    out[k] = v.model_dump()
                elif isinstance(v, list):
                    out[k] = [x.model_dump() if isinstance(x, BaseModel) else x for x in v]
                else:
                    out[k] = v
            return out

        @classmethod
        def model_validate(cls, obj: dict[str, Any]) -> Any:
            return cls(**(obj or {}))


class StrictContractModel(BaseModel):
    if PYDANTIC_AVAILABLE:
        model_config = ConfigDict(extra="ignore", validate_assignment=True)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()


# ==================== 1. 三级分级记忆卡（含永久金句置顶槽 + 可执行指令槽，严控字数预算） ====================


class BossPolicyMemory(StrictContractModel):
    """第一层：全局仅 1 份的《老板总规矩》（硬预算 <= 420 字，置顶金句绝不挤丢）."""

    pinned_golden_rules: list[str] = Field(default_factory=list)
    rules: list[str] = Field(
        default_factory=lambda: [
            "同人、IF线与改写番外一律归入对应家族的平行番外轨（parallel），不混入正统主线",
            "导语（logline）保持克制平实的典藏叙事风格，不使用营销号感叹号堆砌",
            "老板亲手修改过的书名、作者、标签与脉络自带最高保护锁，未经单独请示绝不覆盖",
        ]
    )
    preferred_genres: list[str] = Field(default_factory=list)
    rejected_patterns: list[str] = Field(default_factory=list)
    structured_directives: list[dict[str, Any]] = Field(default_factory=list)
    superseded_history: list[dict[str, Any]] = Field(default_factory=list)
    approval_streaks: dict[str, int] = Field(default_factory=dict)
    auto_green_actions: list[str] = Field(
        default_factory=lambda: [
            "auto_backup_sqlite",
            "scrub_pirate_title_noise",
        ]
    )
    updated_at: str = ""

    def render_compact_card(self, max_chars: int = 400) -> str:
        lines = ["【老板总规矩】"]
        seen: set[str] = set()
        # 1. 9~10 分置顶永久结晶（最高优先级，绝不被后续日常记录挤丢）
        for idx, g_rule in enumerate(self.pinned_golden_rules[:5], 1):
            clean_g = g_rule.strip()
            if clean_g and clean_g not in seen:
                seen.add(clean_g)
                lines.append(f"★铁律{idx}. {clean_g[:62]}")
        # 2. 常规活跃馆规（按剩余槽位补充）
        rem_slots = max(1, 6 - len(seen))
        reg_idx = 1
        for r in self.rules:
            clean_r = r.strip()
            if not clean_r or clean_r in seen:
                continue
            seen.add(clean_r)
            lines.append(f"{reg_idx}. {clean_r[:54]}")
            reg_idx += 1
            if reg_idx > rem_slots:
                break
        if self.rejected_patterns:
            lines.append(f"避坑与少推：{'；'.join(self.rejected_patterns[-4:])[:86]}")
        if self.preferred_genres:
            lines.append(f"近期偏好看点：{'、'.join(self.preferred_genres[:6])}")
        return "\n".join(lines)[:max_chars]


class SeriesFamilyMemory(StrictContractModel):
    """第二层：每个书系家族 1 份的《家族户口本》（硬预算 <= 480 字）."""

    series_id: str
    series_name: str = ""
    pinned_notes: list[str] = Field(default_factory=list)
    anchor_protagonists: list[str] = Field(default_factory=list)
    world_keywords: list[str] = Field(default_factory=list)
    canonical_order: list[str] = Field(default_factory=list)
    parallel_spin_offs: list[str] = Field(default_factory=list)
    compacted_history: str = ""
    recent_notes: list[str] = Field(default_factory=list)
    updated_at: str = ""

    def render_compact_card(self, max_chars: int = 450) -> str:
        lines = [f"【家族户口本：{self.series_name or self.series_id}】"]
        for pn in self.pinned_notes[:3]:
            lines.append(f"★永久设定：{pn[:68]}")
        if self.anchor_protagonists:
            lines.append(f"核心人物锚点：{'、'.join(self.anchor_protagonists[:6])}")
        if self.world_keywords:
            lines.append(f"世界观/宗门信物：{'、'.join(self.world_keywords[:6])}")
        if self.canonical_order:
            lines.append(f"正统轨排位：{' → '.join(self.canonical_order[:5])}")
        if self.parallel_spin_offs:
            lines.append(f"平行番外轨：{'、'.join(self.parallel_spin_offs[:4])}")
        if self.compacted_history:
            lines.append(f"历史结论：{self.compacted_history[:105]}")
        for n in self.recent_notes[-2:]:
            lines.append(f"- {n[:64]}")
        return "\n".join(lines)[:max_chars]


class WorkMedicalCard(StrictContractModel):
    """第三层：每本书 1 份的《单书体检病历卡》（硬预算 <= 400 字，支持绝版孤本锁 edition_spine）."""

    work_id: str
    title: str = ""
    curation_tier: Literal["tier_a_spotlight", "tier_b_taster", "tier_c_catalog"] = "tier_c_catalog"
    human_locked_fields: list[str] = Field(default_factory=list)
    pinned_notes: list[str] = Field(default_factory=list)
    chapter_health: str = "未检出缺章断层"
    missing_chapter_ranges: list[str] = Field(default_factory=list)
    compacted_summary: str = ""
    recent_events: list[str] = Field(default_factory=list)
    updated_at: str = ""

    def render_compact_card(self, max_chars: int = 380) -> str:
        tier_label = {
            "tier_a_spotlight": "镇馆精装级（全7道工序）",
            "tier_b_taster": "黄金试读级（前3片精修）",
            "tier_c_catalog": "普查安家级（编目排架完备）",
        }.get(self.curation_tier, "普查安家级")
        lines = [f"【单书病历卡：《{self.title or self.work_id}》｜{tier_label}】"]
        for pn in self.pinned_notes[:3]:
            lines.append(f"★老板特批：{pn[:72]}")
        if self.human_locked_fields:
            lines.append(f"人工保护锁字段（严禁自动覆盖）：{', '.join(self.human_locked_fields)}")
        lines.append(f"章节完整度：{self.chapter_health}")
        if self.compacted_summary:
            lines.append(f"既往病史：{self.compacted_summary[:96]}")
        for ev in self.recent_events[-2:]:
            lines.append(f"- {ev[:60]}")
        return "\n".join(lines)[:max_chars]


class ShiftScratchpad(StrictContractModel):
    """轮班随身交接手札（支持精确到动态查案微步的抢占中断与原地续接）."""

    role: Literal["steward", "librarian"]
    active_case_id: str = ""
    step_index: int = 0
    max_steps: int = 3
    current_hypothesis: str = ""
    pending_probe: str = ""
    pending_probe_args: dict[str, Any] = Field(default_factory=dict)
    collected_quote_ids: list[str] = Field(default_factory=list)
    investigation_trace: list[dict[str, Any]] = Field(default_factory=list)
    interrupted_by_preemption: bool = False
    handoff_memo: str = ""
    updated_at: str = ""


# ==================== 2. 对话叮嘱捕捉器与有界查库对话规划 ====================


class CapturedDirectiveItem(StrictContractModel):
    """从老板日常自然聊天中捕捉出的单条口味、馆规、孤本保护或改口修正."""

    kind: Literal[
        "shelf_rule",
        "taste_preference",
        "dislike_or_warning",
        "preference_reversal",
        "book_protection",
        "general_rule",
    ] = "general_rule"
    scope: Literal["global", "series", "work"] = "global"
    target_work_id: str = ""
    summary: str
    importance_score: int = 9
    pin_golden: bool = True
    preferred_genre_add: str = ""
    disliked_genre_add: str = ""
    supersede_old_genre: str = ""
    dedicated_author_shelf: str = ""
    logline_warning_keyword: str = ""
    logline_warning_badge: str = ""
    lock_orphan_edition: bool = False


class ChatTurnPlan(StrictContractModel):
    """单轮对话语义理解与查库行动计划（彻底告别死板关键词 if/elif）."""

    primary_intent: Literal[
        "directive_or_memory_chat",
        "search_or_qa_library",
        "run_shift_and_report",
        "run_dream_consolidation",
        "diagnose_bottlenecks",
        "inspect_memories",
        "inspect_mailbox",
        "merge_aliases_scan",
        "patrol_and_dispatch",
        "split_shelf",
        "cross_book_recommend",
        "merge_and_organize",
        "author_continuation",
        "author_character_profile",
        "enqueue_missing_tags",
        "maintain_metadata",
        "edit_tags",
        "edit_work",
        "add_person",
        "delete_work",
        "switch_model",
        "retry_failed",
        "pause_or_resume",
        "release_vram",
        "enqueue_missing",
        "library_summary",
    ] = "library_summary"
    probe_tool: Literal[
        "none",
        "search_works",
        "inspect_work_evidence",
        "check_author_works",
        "query_memory_fts",
    ] = "none"
    probe_query: str = ""
    target_work_id: str = ""
    captured_directives: list[CapturedDirectiveItem] = Field(default_factory=list)
    # 最多三步的受限工具计划。每项必须由 ToolRegistry 再次校验。
    requested_tools: list[dict[str, Any]] = Field(default_factory=list)
    paraphrase_confirmation: str = ""


# ==================== 3. OpenClaw 三阶做梦（Dreaming）记忆筛选契约 ====================


class DreamPoolEntry(StrictContractModel):
    """白天写入的未整理梦境暂存池条目."""

    entry_id: str
    source_type: Literal["boss_chat", "boss_approval", "librarian_case", "patrol_log", "chat_digest", "untrusted_book_body"]
    scope_id: str = "global"
    raw_text: str
    topic_key: str = ""
    prelim_score: int = 5
    recall_hits: int = 1
    dream_state: Literal["unstaged", "dreamed", "discarded"] = "unstaged"
    decision_action: str = ""
    final_score: int = 0
    created_at: str = ""
    dreamed_at: str = ""


class DreamDecisionItem(StrictContractModel):
    """做梦回放阶段模型对单条候选记忆的结构化裁决（返回操作指令而非全文覆写，防止丢失旧规矩）."""

    entry_id: str
    score: int = 5
    action: Literal["PIN_GOLDEN", "KEEP_ACTIVE", "SUPERSEDE_OLD", "MERGE_SUMMARY", "DISCARD_NOISE"]
    distilled_rule: str = ""
    supersedes_keyword: str = ""
    reason: str = ""


class ProfileUpdateItem(StrictContractModel):
    """做梦提炼出的一条长期用户画像更新."""

    field: Literal["tastes", "taboos", "communication", "recurring_requests"]
    text: str = ""
    confidence: float = 0.6
    evidence: str = ""


class TopicThreadItem(StrictContractModel):
    """做梦提炼出的一条长期话题线程（反复聊到/未完成的事）."""

    title: str = ""
    summary: str = ""
    state: Literal["open", "done"] = "open"
    evidence: str = ""


class ChatConsolidationEnvelope(StrictContractModel):
    """做梦 REM 阶段对会话要点的二次提炼：画像更新 + 主题线程."""

    profile_updates: list[ProfileUpdateItem] = Field(default_factory=list)
    topics: list[TopicThreadItem] = Field(default_factory=list)


CHAT_CONSOLIDATION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["profile_updates", "topics"],
    "properties": {
        "profile_updates": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["field", "text"],
                "properties": {
                    "field": {"type": "string", "enum": ["tastes", "taboos", "communication", "recurring_requests"]},
                    "text": {"type": "string"},
                    "confidence": {"type": "number"},
                    "evidence": {"type": "string"},
                },
            },
        },
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["title", "summary", "state"],
                "properties": {
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "state": {"type": "string", "enum": ["open", "done"]},
                    "evidence": {"type": "string"},
                },
            },
        },
    },
}


class DreamCycleReport(StrictContractModel):
    """单次三阶做梦整理完成后的《梦境日记》结构化回执."""

    dream_id: str
    created_at: str
    scanned_count: int = 0
    light_deduped_count: int = 0
    pinned_golden_count: int = 0
    superseded_count: int = 0
    merged_summary_count: int = 0
    discarded_noise_count: int = 0
    pinned_items: list[str] = Field(default_factory=list)
    superseded_items: list[str] = Field(default_factory=list)
    discarded_samples: list[str] = Field(default_factory=list)
    profile_updates_count: int = 0
    topics_updated_count: int = 0
    diary_narrative: str = ""


# ==================== 4. 异步馆务信箱（含多步追问查证轨迹）与跨天悬案 ====================


class MailboxEnvelope(StrictContractModel):
    """馆长与馆员不同时在线时的异步交流信件（新增 investigation_trace 展示多步追问证据链）."""

    mail_id: str
    case_id: str = ""
    sender: Literal["steward", "librarian", "boss"]
    recipient: Literal["steward", "librarian", "boss"]
    kind: Literal[
        "dispatch_order",
        "evidence_report",
        "counter_opinion",
        "park_open_case",
        "escalate_dilemma",
    ]
    work_id: str = ""
    peer_work_id: str = ""
    subject: str
    hypothesis_or_verdict: str
    recommended_action: str = ""
    recommended_args: dict[str, Any] = Field(default_factory=dict)
    quote_ids: list[str] = Field(default_factory=list)
    investigation_trace: list[dict[str, Any]] = Field(default_factory=list)
    confidence: float = 0.85
    status: Literal["unread", "processing", "resolved", "archived"] = "unread"
    created_at: str = ""


class OpenCaseDossier(StrictContractModel):
    """跨天追踪悬案卷宗."""

    case_id: str
    work_id: str
    peer_work_id: str = ""
    question: str
    initial_hypothesis: str
    wake_condition_type: Literal["min_approved_chunks", "min_draft_chunks", "new_edition_imported", "manual"]
    wake_threshold: int = 2
    evidence_notes: list[str] = Field(default_factory=list)
    quote_ids: list[str] = Field(default_factory=list)
    state: Literal["parked", "ready_to_wake", "closed"] = "parked"
    resolution: str = ""
    created_at: str = ""
    updated_at: str = ""


class LibrarianStepDecision(StrictContractModel):
    """考据馆员动态多步查案单步输出契约：可直接结案，也可针对疑点主动追调 1~2 步探针."""

    step_action: Literal["call_probe", "final_verdict"] = "final_verdict"
    probe_name: Literal["none", "probe_middle_chapters", "probe_character_overlap", "probe_family_fts"] = "none"
    probe_query: str = ""
    curiosity_reason: str = ""
    verdict: Literal[
        "exact_duplicate",
        "subset_preview",
        "superset_uncut",
        "canonical_sequel",
        "parallel_fanwork",
        "distinct_collision",
        "park_need_more_chunks",
    ] = "distinct_collision"
    clean_title: str = ""
    confidence: float = 0.85
    plain_reason: str = ""
    counter_steward: bool = False


# ==================== 5. 经验涌现、路障求援与老板定时述职简报 ====================


class EmergentSchemeItem(StrictContractModel):
    scheme_id: str
    category: Literal[
        "new_clean_watermark",
        "new_chapter_pattern",
        "dynamic_shelf_evolution",
        "shared_universe_link",
        "boss_style_distillation",
        "trust_promotion",
    ]
    title: str
    evidence_count: int = 1
    plain_explanation: str
    proposed_patch: dict[str, Any] = Field(default_factory=dict)


class BottleneckFeedbackItem(StrictContractModel):
    code: str
    severity: Literal["info", "warning", "high"] = "warning"
    obstacle_title: str
    plain_reason: str
    boss_unlock_suggestion: str
    quick_action_name: str = ""
    quick_action_args: dict[str, Any] = Field(default_factory=dict)


class AutoHealedRecord(StrictContractModel):
    summary: str
    op_id: str = ""
    affected_count: int = 1


class BossPeriodicReport(StrictContractModel):
    report_id: str
    created_at: str
    health_score: int
    health_dimensions: dict[str, int] = Field(default_factory=dict)
    tier_distribution: dict[str, int] = Field(default_factory=dict)
    stage_progress_map: dict[str, dict[str, int]] = Field(default_factory=dict)
    headline_plain: str
    green_auto_healed: list[AutoHealedRecord] = Field(default_factory=list)
    yellow_batch_proposals: list[dict[str, Any]] = Field(default_factory=list)
    red_dilemma_decisions: list[dict[str, Any]] = Field(default_factory=list)
    librarian_counter_highlights: list[str] = Field(default_factory=list)
    emergent_schemes: list[EmergentSchemeItem] = Field(default_factory=list)
    bottleneck_feedbacks: list[BottleneckFeedbackItem] = Field(default_factory=list)
    dream_summary: dict[str, Any] = Field(default_factory=dict)

    def render_plain_markdown(self) -> str:
        lines = [
            f"### 馆长定时述职报告（全馆健康度：{self.health_score} / 100 分）",
            self.headline_plain,
        ]
        if self.tier_distribution:
            td = self.tier_distribution
            lines.append(
                f"- **万书分等仓位**：镇馆精装级 {td.get('tier_a_spotlight', 0)} 本 ｜ "
                f"黄金试读级 {td.get('tier_b_taster', 0)} 本 ｜ "
                f"普查安家级 {td.get('tier_c_catalog', 0)} 本"
            )
        if self.dream_summary and self.dream_summary.get("scanned_count"):
            ds = self.dream_summary
            lines.append(
                f"- **夜间做梦记忆筛选**：回放 {ds.get('scanned_count', 0)} 条记忆碎片 → "
                f"置顶永久金句 {ds.get('pinned_golden_count', 0)} 条、修正前后改口 {ds.get('superseded_count', 0)} 条、"
                f"遗忘清理无营养流水账 {ds.get('discarded_noise_count', 0)} 条"
            )
        if self.green_auto_healed:
            lines.append("\n#### 一、绿灯区：已默默帮你办妥（随时可一键撤销）")
            for item in self.green_auto_healed:
                undo_tag = f"（可撤销单号 `{item.op_id}`）" if item.op_id else ""
                lines.append(f"- {item.summary}{undo_tag}")
        if self.librarian_counter_highlights:
            lines.append("\n#### 二、馆内轮班多步查证与纠偏纪要")
            for h in self.librarian_counter_highlights:
                lines.append(f"- {h}")
        if self.yellow_batch_proposals or self.red_dilemma_decisions:
            lines.append("\n#### 三、黄灯与红灯区：请老板拍板")
            for yp in self.yellow_batch_proposals:
                lines.append(f"- 【打包请示】{yp.get('title', '')}（涉及 {yp.get('books', 1)} 本书）")
            for rd in self.red_dilemma_decisions:
                lines.append(f"- 【单本请示】{rd.get('title', '')}：{rd.get('reason', '')}")
        if self.emergent_schemes:
            lines.append("\n#### 四、干活攒经验涌现出的新方案")
            for em in self.emergent_schemes:
                lines.append(f"- **{em.title}**（基于 {em.evidence_count} 处馆藏样本）：{em.plain_explanation}")
        if self.bottleneck_feedbacks:
            lines.append("\n#### 五、拦着我们更好发挥的卡点（求老板解绑）")
            for bf in self.bottleneck_feedbacks:
                lines.append(f"- **{bf.obstacle_title}**：{bf.plain_reason} → *建议：{bf.boss_unlock_suggestion}*")
        return "\n".join(lines)


# ==================== 6. 面向 35B-A3B Q4_K_M 扁平化优化的 llama-server GBNF JSON Schemas ====================
# 经验法则：本地 MoE 35B-A3B (3B active) 在扁平 Schema（深度 <= 2，枚举明确，无递归 $ref）下语法准确率可达 99%+

LIBRARIAN_VERDICT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["verdict", "confidence", "plain_reason"],
    "properties": {
        "verdict": {
            "type": "string",
            "enum": [
                "exact_duplicate",
                "subset_preview",
                "superset_uncut",
                "canonical_sequel",
                "parallel_fanwork",
                "distinct_collision",
                "park_need_more_chunks",
            ],
        },
        "clean_title": {"type": "string"},
        "confidence": {"type": "number"},
        "plain_reason": {"type": "string"},
        "counter_steward": {"type": "boolean"},
    },
}

LIBRARIAN_STEP_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["step_action", "probe_name", "verdict", "confidence", "plain_reason", "counter_steward"],
    "properties": {
        "step_action": {"type": "string", "enum": ["call_probe", "final_verdict"]},
        "probe_name": {
            "type": "string",
            "enum": ["none", "probe_middle_chapters", "probe_character_overlap", "probe_family_fts"],
        },
        "probe_query": {"type": "string"},
        "curiosity_reason": {"type": "string"},
        "verdict": {
            "type": "string",
            "enum": [
                "exact_duplicate",
                "subset_preview",
                "superset_uncut",
                "canonical_sequel",
                "parallel_fanwork",
                "distinct_collision",
                "park_need_more_chunks",
            ],
        },
        "clean_title": {"type": "string"},
        "confidence": {"type": "number"},
        "plain_reason": {"type": "string"},
        "counter_steward": {"type": "boolean"},
    },
}

CHAT_TURN_PLAN_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["primary_intent", "probe_tool", "captured_directives", "paraphrase_confirmation"],
    "properties": {
        "primary_intent": {
            "type": "string",
            "enum": [
                "directive_or_memory_chat",
                "search_or_qa_library",
                "run_shift_and_report",
                "run_dream_consolidation",
                "diagnose_bottlenecks",
                "inspect_memories",
                "inspect_mailbox",
                "merge_aliases_scan",
                "patrol_and_dispatch",
                "split_shelf",
                "cross_book_recommend",
                "merge_and_organize",
                "author_continuation",
                "author_character_profile",
                "enqueue_missing_tags",
                "maintain_metadata",
                "edit_tags",
                "edit_work",
                "add_person",
                "delete_work",
                "switch_model",
                "retry_failed",
                "pause_or_resume",
                "release_vram",
                "enqueue_missing",
                "library_summary",
            ],
        },
        "probe_tool": {
            "type": "string",
            "enum": ["none", "search_works", "inspect_work_evidence", "check_author_works", "query_memory_fts"],
        },
        "probe_query": {"type": "string"},
        "target_work_id": {"type": "string"},
        "requested_tools": {
            "type": "array",
            "maxItems": 3,
            "items": {
                "type": "object",
                "required": ["name", "args"],
                "properties": {
                    "name": {"type": "string"},
                    "args": {"type": "object"}
                }
            }
        },
        "paraphrase_confirmation": {"type": "string"},
        "captured_directives": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["kind", "scope", "summary", "importance_score", "pin_golden"],
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": [
                            "shelf_rule",
                            "taste_preference",
                            "dislike_or_warning",
                            "preference_reversal",
                            "book_protection",
                            "general_rule",
                        ],
                    },
                    "scope": {"type": "string", "enum": ["global", "series", "work"]},
                    "target_work_id": {"type": "string"},
                    "summary": {"type": "string"},
                    "importance_score": {"type": "integer"},
                    "pin_golden": {"type": "boolean"},
                    "preferred_genre_add": {"type": "string"},
                    "disliked_genre_add": {"type": "string"},
                    "supersede_old_genre": {"type": "string"},
                    "dedicated_author_shelf": {"type": "string"},
                    "logline_warning_keyword": {"type": "string"},
                    "logline_warning_badge": {"type": "string"},
                    "lock_orphan_edition": {"type": "boolean"},
                },
            },
        },
    },
}

DREAM_CONSOLIDATION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["decisions", "diary_narrative"],
    "properties": {
        "diary_narrative": {"type": "string"},
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["entry_id", "score", "action", "distilled_rule", "reason"],
                "properties": {
                    "entry_id": {"type": "string"},
                    "score": {"type": "integer"},
                    "action": {
                        "type": "string",
                        "enum": ["PIN_GOLDEN", "KEEP_ACTIVE", "SUPERSEDE_OLD", "MERGE_SUMMARY", "DISCARD_NOISE"],
                    },
                    "distilled_rule": {"type": "string"},
                    "supersedes_keyword": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
    },
}
