"""对标 OpenClaw v2026.12 的单模型三阶「做梦（Dreaming）」后台记忆筛选与遗忘引擎.

三阶段仿生睡眠架构（Light Sleep -> REM Sleep -> Deep Sleep）：
1. 白天高速收进「未整理梦境池 (`agent_dream_pool`)」：
   - 无论是老板聊天随口吩咐、提案批示、还是馆员查了 50 本书留下的零碎流水，白天 `<1ms` 原样落池，绝不拖慢前台响应；
   - 结构化污点门禁（Taint Gate）：任何来源于小说正文（`untrusted_book_body`）的字符串物理禁止晋升入《老板总规矩》，彻底防提示词注入。
2. 空闲唤醒 35B 模型执行三阶做梦（攒满阈值默认 15 条，或老板点「立即做梦筛选」，或空闲心跳触发）：
   - 【浅睡期 Light Sleep】：使用 RapidFuzz / CJK 双字特征集 Jaccard 去重（阈值 0.82），把重复的「巡查第N本书章节正常」折叠归并；
   - 【快速眼动期 REM Sleep】：唤醒主力 35B 模型做梦境回放，按 1~10 分输出结构化操作决策（而非直接重写全文，防小模型漏删旧规矩）：
       * 9~10 分 (`PIN_GOLDEN`)：老板亲口规矩、特殊保护孤本、跨书核心同宇宙设定 -> 钉入卡片顶部「永久金句槽」，过三年也不挤掉；
       * 新旧改口 (`SUPERSEDE_OLD`)：识别前后心意变化（如以前「爱看系统流」，今天「系统流看腻了少推」），自动作废旧条、保留最新心意；
       * 4~8 分 (`KEEP_ACTIVE` / `MERGE_SUMMARY`)：有价值的阶段性笔记 -> 合并入家族/单书浓缩病史；
       * 1~3 分 (`DISCARD_NOISE`)：「例行检查正常」「排队完成」等毫无营养的流水账 -> 直接遗忘丢弃，保持大脑清爽锐利！
   - 【深睡期 Deep Sleep】：执行「零金句误删安全护栏（Zero-Golden-Loss Gate）」校验后原子落库，并生成人类可读的《梦境日记.md》。
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any

from ..ids import new_id
from ..storage.db import Db, utc_now_iso
from .memory_store import HierarchicalMemoryStore, _merge_similar_rule, directive_identity
from .schemas import (
    CHAT_CONSOLIDATION_JSON_SCHEMA,
    DREAM_CONSOLIDATION_JSON_SCHEMA,
    ChatConsolidationEnvelope,
    DreamCycleReport,
    DreamDecisionItem,
    DreamPoolEntry,
    StrictContractModel,
    TopicThreadItem,
)
from .structured_llm import StructuredLLMClient

try:
    from rapidfuzz.fuzz import token_set_ratio  # type: ignore[import-not-found]

    RAPIDFUZZ_AVAILABLE = True
except ImportError:
    token_set_ratio = None
    RAPIDFUZZ_AVAILABLE = False


LOW_VALUE_NOISE_RE = re.compile(
    r"(?:例行巡查|例行检查|章节正常|校验正常|无异常|排队完成|任务入队|健康阈值正常|未发现缺章|常规扫描完毕|检查第\s*\d+\s*本.*正常)",
    re.IGNORECASE,
)

HIGH_VALUE_BOSS_RE = re.compile(
    r"(?:老板|铁律|严禁|绝版|孤本|千万别|不准|禁止|单独排|标出来|预警|同宇宙|永久|记住以后|凡是)",
    re.IGNORECASE,
)

REVERSAL_CUES_RE = re.compile(
    r"(?:看腻了|不想看|少推|别推|不爱看|改看|换成|不再喜欢|戒了|腻了)",
    re.IGNORECASE,
)

KNOWN_GENRE_TOKENS = (
    "系统流", "凡人流", "凡人苟道流", "苟道流", "无限流", "虐主文", "虐文",
    "古典仙侠", "奇幻魔法", "家族史诗", "都市职场", "重生流", "签到流", "无敌流", "群像文",
)


class _DreamLLMOutputEnvelope(StrictContractModel):
    diary_narrative: str = ""
    decisions: list[DreamDecisionItem] = []


def _cjk_char_bigrams(text: str) -> set[str]:
    # 剥离数字编号，使「今天巡查第12本书没问题」与「今天巡查第13本书没问题」能被浅睡去重折叠！
    norm = re.sub(r"\d+", "#", re.sub(r"\s+|[^\u4e00-\u9fffA-Za-z0-9]", "", text or ""))
    if len(norm) < 2:
        return {norm} if norm else set()
    return {norm[i : i + 2] for i in range(len(norm) - 1)}


def compute_light_sleep_similarity(a: str, b: str) -> float:
    """浅睡期高速文本相似度计算（优先复用开源 RapidFuzz SIMD，无依赖时走去编号 CJK Bigram Jaccard）."""
    na = re.sub(r"\d+", "#", a or "")
    nb = re.sub(r"\d+", "#", b or "")
    if RAPIDFUZZ_AVAILABLE and token_set_ratio is not None:
        rf_sim = float(token_set_ratio(na, nb)) / 100.0
        bg_a, bg_b = _cjk_char_bigrams(na), _cjk_char_bigrams(nb)
        jac = (len(bg_a & bg_b) / max(1, len(bg_a | bg_b))) if (bg_a or bg_b) else 0.0
        return max(rf_sim, jac)
    bg_a, bg_b = _cjk_char_bigrams(na), _cjk_char_bigrams(nb)
    if not bg_a and not bg_b:
        return 1.0
    return len(bg_a & bg_b) / max(1, len(bg_a | bg_b))


class OpenClawDreamingEngine:
    """单模型三阶做梦记忆整合器（Light Sleep -> REM Sleep -> Deep Sleep）."""

    DEFAULT_BATCH_THRESHOLD = 15
    CHAT_DIGEST_THRESHOLD = 6
    MAX_REPLAY_BATCH = 24

    def __init__(
        self,
        *,
        db: Db,
        memory: HierarchicalMemoryStore,
        structured_llm: StructuredLLMClient,
        shared_system_prefix: str,
        root_dir: pathlib.Path | None = None,
        event_emitter: Any = None,
    ) -> None:
        self.db = db
        self.memory = memory
        self.sllm = structured_llm
        self.shared_prefix = shared_system_prefix
        self.root_dir = root_dir
        self.event_emitter = event_emitter

    # ==================== 白天高速入池（< 1ms，不阻塞干活） ====================

    def stage_daytime_memory(
        self,
        *,
        source_type: str,
        raw_text: str,
        scope_id: str = "global",
        topic_key: str = "",
        prelim_score: int = 5,
    ) -> DreamPoolEntry | None:
        clean = (raw_text or "").strip()
        if not clean:
            return None
        valid_src = (
            source_type
            if source_type in ("boss_chat", "boss_approval", "librarian_case", "patrol_log", "chat_digest", "untrusted_book_body")
            else "patrol_log"
        )
        # Taint Gate（OpenClaw 结构化污点门禁）：小说正文片段绝不允许挂载到 global 作用域
        if valid_src == "untrusted_book_body" and scope_id == "global":
            scope_id = "quarantine:book_body"

        now = utc_now_iso()
        entry = DreamPoolEntry(
            entry_id=new_id("drm"),
            source_type=valid_src,  # type: ignore[arg-type]
            scope_id=scope_id,
            raw_text=clean[:360],
            topic_key=topic_key[:48],
            prelim_score=max(1, min(10, int(prelim_score))),
            recall_hits=1,
            dream_state="unstaged",
            created_at=now,
        )
        with self.db.write() as conn:
            conn.execute(
                """INSERT INTO agent_dream_pool
                   (entry_id, source_type, scope_id, raw_text, topic_key, prelim_score, recall_hits, dream_state, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 1, 'unstaged', ?)""",
                (
                    entry.entry_id,
                    entry.source_type,
                    entry.scope_id,
                    entry.raw_text,
                    entry.topic_key,
                    entry.prelim_score,
                    entry.created_at,
                ),
            )
        return entry

    def get_unstaged_count(self) -> int:
        row = self.db.read_conn().execute(
            "SELECT COUNT(*) AS c FROM agent_dream_pool WHERE dream_state = 'unstaged'"
        ).fetchone()
        return int(row["c"] or 0) if row else 0

    def get_unstaged_chat_count(self) -> int:
        row = self.db.read_conn().execute(
            "SELECT COUNT(*) AS c FROM agent_dream_pool WHERE dream_state = 'unstaged' AND source_type = 'chat_digest'"
        ).fetchone()
        return int(row["c"] or 0) if row else 0

    def get_last_dream_age_seconds(self) -> float | None:
        """距上次做梦多少秒；从未做过返回 None。"""
        row = self.db.read_conn().execute(
            "SELECT created_at FROM agent_dream_runs ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if not row or not row["created_at"]:
            return None
        try:
            from datetime import datetime, timezone

            dt = datetime.strptime(str(row["created_at"])[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
        except Exception:
            return None

    def get_dream_status(self) -> dict[str, Any]:
        conn = self.db.read_conn()
        unstaged_rows = conn.execute(
            "SELECT * FROM agent_dream_pool WHERE dream_state = 'unstaged' ORDER BY created_at DESC LIMIT 15"
        ).fetchall()
        unstaged_total = self.get_unstaged_count()
        latest_run = conn.execute(
            "SELECT * FROM agent_dream_runs ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        policy = self.memory.get_boss_policy()

        latest_report = json.loads(latest_run["report_json"]) if latest_run else None
        return {
            "unstaged_count": unstaged_total,
            "trigger_threshold": self.DEFAULT_BATCH_THRESHOLD,
            "ready_to_dream": unstaged_total >= self.DEFAULT_BATCH_THRESHOLD,
            "pinned_golden_count": len(policy.pinned_golden_rules),
            "pinned_golden_rules": list(policy.pinned_golden_rules),
            "superseded_count": len(policy.superseded_history),
            "superseded_history": list(policy.superseded_history[-6:]),
            "unstaged_preview": [
                {
                    "entry_id": r["entry_id"],
                    "source_type": r["source_type"],
                    "scope_id": r["scope_id"],
                    "raw_text": r["raw_text"],
                    "prelim_score": int(r["prelim_score"]),
                    "created_at": r["created_at"],
                }
                for r in unstaged_rows
            ],
            "latest_dream_report": latest_report,
        }

    def maybe_dream_on_idle(self, force: bool = False) -> DreamCycleReport | None:
        cnt = self.get_unstaged_count()
        if cnt == 0:
            return None
        if not force and cnt < self.DEFAULT_BATCH_THRESHOLD and self.get_unstaged_chat_count() < self.CHAT_DIGEST_THRESHOLD:
            return None
        return self.run_dream_cycle(max_batch=self.MAX_REPLAY_BATCH)

    def _consolidate_chat_digests(self, texts: list[str], *, dream_id: str = "") -> tuple[int, int]:
        """REM 扩展：把一段会话要点提炼成 老板画像更新 + 长期话题线程；离线走确定性主题归纳."""
        prof = self.memory.get_user_profile()
        topics_existing = self.memory.get_topic_threads(limit=8)
        prof_compact = json.dumps(
            {k: [str(it.get("text") or "")[:28] for it in prof.get(k, [])[:4]] for k in self.memory.PROFILE_FIELDS if prof.get(k)},
            ensure_ascii=False,
        )
        topic_compact = "；".join(f"{str(t.get('title') or '')[:18]}" for t in topics_existing[:6]) or "暂无"

        def deterministic() -> ChatConsolidationEnvelope:
            topics: list[TopicThreadItem] = []
            for txt in texts[:4]:
                m = re.search(r"老板问：(.+?)｜答：(.+)", txt)
                q = (m.group(1) if m else txt).strip()[:44]
                a = (m.group(2) if m else "").strip()[:50]
                title = q[:22]
                topics.append(TopicThreadItem(title=title, summary=(q + (" → " + a if a else ""))[:72], state="open", evidence=txt[:48]))
            return ChatConsolidationEnvelope(profile_updates=[], topics=topics)

        prompt = (
            f"【现有老板画像】{prof_compact or '（暂无）'}\n"
            f"【现有长期话题】{topic_compact}\n"
            f"【本次会话要点（共 {len(texts)} 条）】\n"
            + "\n".join(f"- {t[:120]}" for t in texts[:8])
            + "\n\n【记忆提炼工牌】只依据上面要点，输出 JSON：\n"
            "1. profile_updates：最多 3 条，仅当要点明确体现长期偏好/雷区/沟通要求/反复请求才填；"
            "field 只能是 tastes(喜好口味)、taboos(雷区禁忌)、communication(沟通习惯，如要简短)、recurring_requests(常办事项)；"
            "text 用一句短语（≤24字），confidence 0~1；一次性的具体问题不算偏好。没有就空数组。\n"
            "2. topics：最多 4 条长期话题线程：title ≤18字，summary ≤48字说明聊到哪/结论/待办，state=open(未完成/持续关注) 或 done；"
            "与现有话题同主题请沿用其标题。\n"
            "不要编造要点里没有的内容。"
        )
        env, _meta = self.sllm.generate_structured(
            system_prompt=self.shared_prefix,
            user_prompt=prompt,
            response_model=ChatConsolidationEnvelope,
            json_schema=CHAT_CONSOLIDATION_JSON_SCHEMA,
            purpose="agent_chat_consolidation",
            target=dream_id or "dream",
            temperature=0.15,
            max_tokens=700,
            fallback_fn=deterministic,
            max_reasks=0,
        )
        updates = [u.model_dump() for u in (env.profile_updates or []) if str(u.text or "").strip()][:4]
        prof_n = self.memory.update_user_profile(updates) if updates else 0
        top_n = 0
        for t in (env.topics or [])[:6]:
            if str(t.title or "").strip() and self.memory.upsert_topic_thread(t.title, t.summary, t.state, t.evidence):
                top_n += 1
        return prof_n, top_n

    # ==================== 三阶段仿生做梦主循环 ====================

    def run_dream_cycle(self, max_batch: int = 24) -> DreamCycleReport:
        now = utc_now_iso()
        dream_id = new_id("dream")
        conn = self.db.read_conn()
        raw_rows = conn.execute(
            "SELECT * FROM agent_dream_pool WHERE dream_state = 'unstaged' ORDER BY created_at ASC LIMIT ?",
            (max_batch,),
        ).fetchall()

        if not raw_rows:
            empty_rep = DreamCycleReport(
                dream_id=dream_id,
                created_at=now,
                diary_narrative="今晚未整理梦境池为空，馆长与馆员脑海清爽，无需额外筛洗。",
            )
            return empty_rep

        # ---------- Phase 1: Light Sleep（浅睡去重、污点隔离与相似流水折叠） ----------
        representatives: list[dict[str, Any]] = []
        duplicate_map: dict[str, str] = {}  # dup_entry_id -> rep_entry_id
        tainted_ids: list[str] = []

        for r in raw_rows:
            d = dict(r)
            if d["source_type"] == "untrusted_book_body" or str(d["scope_id"]).startswith("quarantine:"):
                tainted_ids.append(d["entry_id"])
                continue
            merged_to = None
            for rep in representatives:
                if rep["scope_id"] == d["scope_id"] and rep["source_type"] == d["source_type"]:
                    if compute_light_sleep_similarity(rep["raw_text"], d["raw_text"]) >= 0.80:
                        merged_to = rep["entry_id"]
                        rep["cluster_size"] = rep.get("cluster_size", 1) + 1
                        break
            if merged_to:
                duplicate_map[d["entry_id"]] = merged_to
            else:
                d["cluster_size"] = 1
                representatives.append(d)

        light_deduped_cnt = len(duplicate_map) + len(tainted_ids)
        policy_before = self.memory.get_boss_policy()

        # ---------- Phase 2: REM Sleep（35B 梦境回放：1~10 分轻重评判 + 新旧改口冲突消解） ----------
        def deterministic_rem_judge() -> _DreamLLMOutputEnvelope:
            decisions: list[DreamDecisionItem] = []
            for rep in representatives:
                txt = rep["raw_text"]
                src = rep["source_type"]
                c_size = int(rep.get("cluster_size", 1))

                # 0. 会话要点（chat_digest）：只浓缩进“最近聊过”卡片，不进入总规矩
                if src == "chat_digest":
                    decisions.append(
                        DreamDecisionItem(
                            entry_id=rep["entry_id"],
                            score=4,
                            action="MERGE_SUMMARY",
                            distilled_rule=txt[:64],
                            reason="会话要点：做梦时合并进跨会话『最近聊过』摘要卡，不污染老板总规矩。",
                        )
                    )
                    continue

                # 1. 识别新旧改口冲突（如「系统流看腻了少推」）
                if src in ("boss_chat", "boss_approval") and REVERSAL_CUES_RE.search(txt):
                    hit_genre = ""
                    for gt in KNOWN_GENRE_TOKENS:
                        if gt in txt or gt.rstrip("流文") in txt:
                            hit_genre = gt
                            break
                    if not hit_genre:
                        m_g = re.search(r"([\u4e00-\u9fff]{2,5}(?:流|文))", txt)
                        hit_genre = m_g.group(1) if m_g else ""
                    if hit_genre:
                        decisions.append(
                            DreamDecisionItem(
                                entry_id=rep["entry_id"],
                                score=9,
                                action="SUPERSEDE_OLD",
                                distilled_rule=txt[:64],
                                supersedes_keyword=hit_genre,
                                reason=f"检测到老板对「{hit_genre}」口味前后改口，自动作废旧偏好并切换为最新心意。",
                            )
                        )
                        continue

                # 2. 识别 1~3 分无营养日常流水账（直接遗忘清空）
                if LOW_VALUE_NOISE_RE.search(txt) and src == "patrol_log":
                    decisions.append(
                        DreamDecisionItem(
                            entry_id=rep["entry_id"],
                            score=2,
                            action="DISCARD_NOISE",
                            distilled_rule="",
                            reason=f"属于事后无营养的例行巡检流水账（同类折叠 {c_size} 条），直接遗忘释放脑容量。",
                        )
                    )
                    continue

                # 3. 识别 9~10 分永久结晶（老板立规矩、孤本保护、跨书核心设定）
                if src in ("boss_chat", "boss_approval") or HIGH_VALUE_BOSS_RE.search(txt) or int(rep["prelim_score"]) >= 9:
                    decisions.append(
                        DreamDecisionItem(
                            entry_id=rep["entry_id"],
                            score=10 if ("孤本" in txt or "千万别" in txt or "严禁" in txt) else 9,
                            action="PIN_GOLDEN",
                            distilled_rule=txt[:64],
                            reason="涉及老板亲口立规、孤本保护或核心宇宙锚点，置顶钉入永久金句槽绝不遗忘。",
                        )
                    )
                    continue

                # 4. 其余 4~8 分有价值的考据/病史 -> 归并入浓缩摘要
                decisions.append(
                    DreamDecisionItem(
                        entry_id=rep["entry_id"],
                        score=max(5, min(8, int(rep["prelim_score"]))),
                        action="MERGE_SUMMARY",
                        distilled_rule=txt[:64],
                        reason="具备中期查考价值，浓缩归入对应档案卡病史摘要。",
                    )
                )

            narrative = (
                f"深夜梦境回放完成：共审阅 {len(raw_rows)} 条白天记忆碎片（浅睡折叠重复流水 {light_deduped_cnt} 条），"
                f"已将高价值铁律置顶结晶，并清空无营养巡检噪音。"
            )
            return _DreamLLMOutputEnvelope(diary_narrative=narrative, decisions=decisions)

        cand_lines = [
            f"- id={rep['entry_id']} | 来源={rep['source_type']} | 作用域={rep['scope_id']} | 重复次数={rep['cluster_size']} | 内容：{rep['raw_text']}"
            for rep in representatives
        ]
        rem_prompt = (
            f"【现行老板总规矩快照】\n{policy_before.render_compact_card(max_chars=380)}\n"
            f"现行喜爱流派：{policy_before.preferred_genres}\n"
            f"现行避雷记录：{policy_before.rejected_patterns}\n\n"
            f"【待做梦筛选的白天记忆池候选（共 {len(representatives)} 组）】\n"
            + "\n".join(cand_lines)
            + "\n\n【做梦记忆整理工牌】请对每条候选打 1~10 分并给出操作指令：\n"
            "1. 9~10分选 PIN_GOLDEN（老板立的规矩、绝版孤本保护、跨书核心设定，永久置顶）；\n"
            "2. 若与现行喜爱/规矩前后改口冲突（如以前爱看某流派、现在看腻了少推），选 SUPERSEDE_OLD 并填好 supersedes_keyword；\n"
            "3. 4~8分有效查案发现选 MERGE_SUMMARY 或 KEEP_ACTIVE；\n"
            "4. 1~3分例行检查正常、任务完成等无营养流水账一律选 DISCARD_NOISE 直接遗忘；\n"
            "5. 作用域为 chat_digest 的条目是老板日常对话要点：选 MERGE_SUMMARY 或 DISCARD_NOISE，禁止升为老板规矩/金句。"
        )

        valid_ids = {rep["entry_id"] for rep in representatives}

        def _validate_rem_output(env_obj: _DreamLLMOutputEnvelope) -> str | None:
            out_ids = {d.entry_id for d in env_obj.decisions}
            if not valid_ids.issubset(out_ids):
                missing = sorted(valid_ids - out_ids)
                return f"decisions 漏掉了候选 entry_id: {', '.join(missing[:4])}"
            return None

        envelope, _ = self.sllm.generate_structured(
            system_prompt=self.shared_prefix,
            user_prompt=rem_prompt,
            response_model=_DreamLLMOutputEnvelope,
            json_schema=DREAM_CONSOLIDATION_JSON_SCHEMA,
            purpose="agent_rem_dreaming",
            target=dream_id,
            temperature=0.15,
            max_tokens=900,
            validator_fn=_validate_rem_output,
            fallback_fn=deterministic_rem_judge,
            max_reasks=1,
        )

        # ---------- Phase 3: Deep Sleep（零金句丢失安全护栏 + 落库 +《梦境日记.md》） ----------
        rep_by_id = {r["entry_id"]: r for r in representatives}
        dec_by_id = {d.entry_id: d for d in envelope.decisions if d.entry_id in rep_by_id}

        policy = self.memory.get_boss_policy()
        prior_golden_snapshot = list(policy.pinned_golden_rules)

        pinned_items: list[str] = []
        superseded_items: list[str] = []
        discarded_samples: list[str] = []
        merged_cnt = 0
        discarded_cnt = len(tainted_ids)

        db_updates: list[tuple[str, str, int, str, str]] = []  # (dream_state, action, score, dreamed_at, entry_id)
        for tid in tainted_ids:
            db_updates.append(("discarded", "TAINT_BLOCKED", 0, now, tid))

        for eid, rep in rep_by_id.items():
            dec = dec_by_id.get(eid)
            if dec is None:
                continue
            scope = str(rep["scope_id"])
            rule_txt = (dec.distilled_rule or rep["raw_text"]).strip()[:68]
            sc = max(1, min(10, int(dec.score)))

            if scope == "chat_digest":
                # 会话要点：低分遗忘，其余合并进『最近聊过』摘要卡（不进总规矩/金句）
                if dec.action == "DISCARD_NOISE" or sc <= 3:
                    discarded_cnt += 1
                    discarded_samples.append(rep["raw_text"][:48])
                    db_updates.append(("discarded", "DISCARD_NOISE", sc, now, eid))
                else:
                    merged_cnt += 1
                    self.memory.merge_chat_digest(rule_txt)
                    db_updates.append(("dreamed", "MERGE_SUMMARY", sc, now, eid))
                continue

            if dec.action == "DISCARD_NOISE" or sc <= 3:
                cluster_n = int(rep.get("cluster_size", 1))
                discarded_cnt += cluster_n
                discarded_samples.append(rep["raw_text"][:48])
                db_updates.append(("discarded", "DISCARD_NOISE", sc, now, eid))

            elif dec.action == "SUPERSEDE_OLD":
                old_kw = (dec.supersedes_keyword or "").strip()
                if old_kw:
                    policy.preferred_genres = [g for g in policy.preferred_genres if old_kw not in g and g not in old_kw]
                    policy.rules = [
                        r for r in policy.rules if not (old_kw in r and any(w in r for w in ("爱看", "喜欢", "偏好", "多推")))
                    ]
                    policy.pinned_golden_rules = [
                        r for r in policy.pinned_golden_rules if not (old_kw in r and any(w in r for w in ("爱看", "喜欢", "偏好", "多推")))
                    ]
                    rej_txt = f"近期改口少推：{old_kw}（{rule_txt[:36]}）"
                    if rej_txt not in policy.rejected_patterns:
                        policy.rejected_patterns.append(rej_txt)
                policy.superseded_history.append(
                    {"old": old_kw or "旧偏好", "new": rule_txt, "superseded_at": now}
                )
                if sc >= 9:
                    policy.pinned_golden_rules = _merge_similar_rule(list(policy.pinned_golden_rules), rule_txt)
                superseded_items.append(f"作废「{old_kw or '旧条'}」→ 采纳「{rule_txt}」")
                db_updates.append(("dreamed", "SUPERSEDE_OLD", sc, now, eid))

            elif dec.action == "PIN_GOLDEN" or sc >= 9:
                if scope.startswith("work:"):
                    wid = scope.removeprefix("work:")
                    wcard = self.memory.get_work_card(wid)
                    self.memory.update_work_card(wcard, pin_note=rule_txt)
                elif scope.startswith("series:"):
                    sid = scope.removeprefix("series:")
                    smem = self.memory.get_series_memory(sid)
                    self.memory.update_series_memory(smem, pin_note=rule_txt)
                else:
                    policy.pinned_golden_rules = _merge_similar_rule(list(policy.pinned_golden_rules), rule_txt)
                pinned_items.append(f"[{sc}分] {rule_txt}")
                db_updates.append(("dreamed", "PIN_GOLDEN", sc, now, eid))

            else:
                merged_cnt += 1
                if scope.startswith("work:"):
                    wid = scope.removeprefix("work:")
                    wcard = self.memory.get_work_card(wid)
                    self.memory.update_work_card(wcard, new_event=rule_txt)
                elif scope.startswith("series:"):
                    sid = scope.removeprefix("series:")
                    smem = self.memory.get_series_memory(sid)
                    self.memory.update_series_memory(smem, new_note=rule_txt)
                else:
                    policy.rules = _merge_similar_rule(list(policy.rules), rule_txt)
                db_updates.append(("dreamed", dec.action, sc, now, eid))

        # 同步折叠掉的浅睡重复项状态
        for dup_id, rep_id in duplicate_map.items():
            rep_dec = dec_by_id.get(rep_id)
            st = "discarded" if (rep_dec is None or rep_dec.action == "DISCARD_NOISE" or rep_dec.score <= 3) else "dreamed"
            db_updates.append((st, "LIGHT_SLEEP_DEDUP", rep_dec.score if rep_dec else 2, now, dup_id))

        # Zero-Golden-Loss Safety Gate（除非被 SUPERSEDE_OLD 显式作废，否则历史置顶金句一条都不许少！）
        superseded_kws = [
            (d.supersedes_keyword or "").strip()
            for d in dec_by_id.values()
            if d.action == "SUPERSEDE_OLD" and (d.supersedes_keyword or "").strip()
        ]
        for old_g in prior_golden_snapshot:
            explicitly_superseded = any(
                kw in old_g and any(w in old_g for w in ("爱看", "喜欢", "偏好", "多推")) for kw in superseded_kws
            )
            old_ident = directive_identity("", old_g)
            merged_into_new = bool(old_ident) and any(directive_identity("", cur) == old_ident for cur in policy.pinned_golden_rules)
            if not explicitly_superseded and not merged_into_new and old_g not in policy.pinned_golden_rules:
                policy.pinned_golden_rules.insert(0, old_g)

        self.memory.save_boss_policy(policy)

        # 二次提炼：把本次做梦扫描到的会话要点并成长期主题线程与老板画像（不进总规矩）
        chat_texts = [
            str(rep["raw_text"])
            for eid, rep in rep_by_id.items()
            if str(rep.get("scope_id")) == "chat_digest"
            and not (dec_by_id.get(eid) is not None and (dec_by_id[eid].action == "DISCARD_NOISE" or int(dec_by_id[eid].score) <= 3))
        ]
        profile_updates_n = 0
        topics_updated_n = 0
        if chat_texts:
            try:
                profile_updates_n, topics_updated_n = self._consolidate_chat_digests(chat_texts[:8], dream_id=dream_id)
            except Exception:
                profile_updates_n, topics_updated_n = 0, 0

        narrative = (envelope.diary_narrative or "").strip() or (
            f"本次梦境回放共筛洗 {len(raw_rows)} 条白天记忆：置顶永久金句 {len(pinned_items)} 条，"
            f"新旧改口修正 {len(superseded_items)} 处，浓缩归档 {merged_cnt} 条，直接遗忘无营养流水账 {discarded_cnt} 条。"
        )

        report = DreamCycleReport(
            dream_id=dream_id,
            created_at=now,
            scanned_count=len(raw_rows),
            light_deduped_count=light_deduped_cnt,
            pinned_golden_count=len(pinned_items),
            superseded_count=len(superseded_items),
            merged_summary_count=merged_cnt,
            discarded_noise_count=discarded_cnt,
            pinned_items=pinned_items,
            superseded_items=superseded_items,
            discarded_samples=discarded_samples[:6],
            profile_updates_count=profile_updates_n,
            topics_updated_count=topics_updated_n,
            diary_narrative=narrative,
        )

        diary_md_lines = [
            f"# 馆长与馆员梦境日记（{now[:19]}）",
            "",
            f"> {narrative}",
            "",
            f"- **扫描白天暂存池**：{report.scanned_count} 条（浅睡折叠相似噪音 {report.light_deduped_count} 条）",
            f"- **9~10 分置顶永久结晶**：{report.pinned_golden_count} 条",
            f"- **新旧冲突改口修正**：{report.superseded_count} 条",
            f"- **1~3 分直接遗忘丢弃**：{report.discarded_noise_count} 条",
        ]
        if pinned_items:
            diary_md_lines.extend(["", "## ★ 新晋永久金句槽（绝不遗忘）", *[f"- {x}" for x in pinned_items]])
        if superseded_items:
            diary_md_lines.extend(["", "## ↻ 前后改口自动修正", *[f"- {x}" for x in superseded_items]])
        if discarded_samples:
            diary_md_lines.extend(["", "## ✕ 已遗忘清空的流水账样本", *[f"- ~~{x}~~" for x in discarded_samples]])
        if profile_updates_n or topics_updated_n:
            diary_md_lines.extend(
                ["", "## ◆ 会话要点沉淀", f"- 老板画像更新 {profile_updates_n} 条；长期话题线程 {topics_updated_n} 条（见《老板画像.md》）"]
            )
        diary_md = "\n".join(diary_md_lines) + "\n"

        with self.db.write() as wconn:
            wconn.executemany(
                "UPDATE agent_dream_pool SET dream_state = ?, decision_action = ?, final_score = ?, dreamed_at = ? WHERE entry_id = ?",
                db_updates,
            )
            wconn.execute(
                """INSERT INTO agent_dream_runs
                   (dream_id, scanned_count, pinned_count, superseded_cnt, discarded_cnt, report_json, diary_markdown, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    dream_id,
                    report.scanned_count,
                    report.pinned_golden_count,
                    report.superseded_count,
                    report.discarded_noise_count,
                    json.dumps(report.to_dict(), ensure_ascii=False),
                    diary_md,
                    now,
                ),
            )

        self.memory._mirror_md("梦境日记.md", diary_md)
        if self.event_emitter is not None:
            self.event_emitter("steward.dream_completed", report.to_dict())
        return report
