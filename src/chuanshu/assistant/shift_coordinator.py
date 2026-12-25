"""单模型串流轮班协调器（穿书 2.6：新增馆员动态 1~2 步追问查案循环、老板口头馆规自动落地与空闲做梦联动）.

核心设计：
1. 严格单一在线租约（SingleStreamLease）：任何时刻全局最多 1 个角色在岗，绝不并发抢占单卡 llama-server；
2. 共享前缀热切工牌（Hot-KV Persona Swap）：馆长与馆员共用同一套 System Prefix，利用 Slot 0 前缀缓存 0.1 秒切角色；
3. 考据馆员动态多步追问（Dynamic Multi-Step Forensic Loop）：首尾证据存疑（如换头盗版、同开局中盘分叉 IF 线、化名续作）时，
   自动追调 `probe_middle_chapters` 与 `probe_character_overlap` 1~2 步查清真相，并将完整追问轨迹写入公文信箱；
4. 老板对话叮嘱真干活：自动读取 `BossPolicyMemory.structured_directives`（作者专属书架列、简介【虐主预警】、孤本最高保护锁），
   在轮班整理与查重中真正执行；班末若未整理梦境池满阈值自动触发 OpenClaw 三阶做梦筛洗。
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import pathlib
import re
import threading
from typing import Any, Callable, Iterator, TypedDict

from ..paths import data_dir
from ..ids import new_id
from ..llm.driver import LocalLLMDriver
from ..storage.blobs import BlobStore
from ..storage.db import Db, utc_now_iso
from ..storage.extensions import ExtensionManager
from ..storage.oplog import write_with_snapshot
from ..tasks.scheduler import EventHub, TaskScheduler
from ..text.sketch import clean_filename_to_title_author, normalize_series_root_title
from ..text.tag_sniffer import sanitize_and_repair_tags, synthesize_logline_from_text
from .dreaming import OpenClawDreamingEngine
from .mailbox import AgentMailboxStore
from .memory_store import HierarchicalMemoryStore
from .probes import LibraryInspectorProbes, _cjk_4gram_jaccard
from .schemas import (
    LIBRARIAN_STEP_JSON_SCHEMA,
    AutoHealedRecord,
    BossPeriodicReport,
    LibrarianStepDecision,
    ShiftScratchpad,
)
from .structured_llm import StructuredLLMClient

try:
    from langgraph.Graph import END, START, StateGraph  # type: ignore[import-not-found]
except ImportError:
    try:
        from langgraph.graph import END, START, StateGraph  # type: ignore[import-not-found]

        LANGGRAPH_AVAILABLE = True
    except ImportError:
        StateGraph = None
        START = "__start__"
        END = "__end__"
        LANGGRAPH_AVAILABLE = False
else:
    LANGGRAPH_AVAILABLE = True


SEQUEL_SIGNAL_RE = re.compile(
    r"(?:第二部|第三部|第四部|第[二三四五六2-9][部卷篇季]|续集|续篇|后传|飞升篇|仙界篇|神界篇|下卷|终章之后|[23ⅡⅢ][:：])",
    re.IGNORECASE,
)
FANWORK_SIGNAL_RE = re.compile(
    r"(?:同人|人在.{1,10}开局|签到|IF线|平行番外|魔改|穿书|反派|系统在|重写|假如)",
    re.IGNORECASE,
)
PURE_PIRATE_NOISE_RE = re.compile(
    r"(?:www\.[a-z0-9.-]+|m\.[a-z0-9.-]+|dzxsw|zxcs|qinkan|笔趣阁|最新章节|精校无删减|[★☆◆◇]{2,}|\.txt$)",
    re.IGNORECASE,
)


class ShiftWorkflowState(TypedDict, total=False):
    shift_id: str
    started_at: str
    preempted: bool
    active_role: str
    green_healed: list[dict[str, Any]]
    dispatched_mail_ids: list[str]
    counter_highlights: list[str]
    yellow_proposals: list[dict[str, Any]]
    red_dilemmas: list[dict[str, Any]]
    emergent_schemes: list[dict[str, Any]]
    bottlenecks: list[dict[str, Any]]
    dream_summary: dict[str, Any]
    health_score: int
    health_dimensions: dict[str, int]
    report_id: str


def _format_batch_proposal_reason(kind: str, items: list[dict[str, Any]]) -> str:
    """黄灯批量提案理由：逐项列出「哪本书 → 归到哪里 / 和谁合」，同类理由只保留一次，不截断半句、不重复粘贴。"""
    details: list[str] = []
    seen: set[tuple[str, str]] = set()
    reasons: list[str] = []
    for it in items:
        if kind == "relink":
            src = str(it.get("clean_title") or it.get("source_title") or "").strip()
            reason_txt = str(it.get("reason") or "")
            targets = re.findall(r"《([^》]{1,44})》", reason_txt)
            dst = targets[-1] if len(targets) >= 2 else (targets[0] if targets and targets[0] != src else "")
            lane = "平行番外轨" if it.get("continuity_lane") == "parallel" else "正统续作轨"
            if src:
                label = f"《{src}》→ {('《' + dst + '》') if dst else '目标家族'}"
                detail = f"{label}（{lane}）"
            else:
                detail = f"《{str(it.get('work_kind') or '作品')}》归入{('《' + dst + '》') if dst else '目标家族'}（{lane}）"
            dedup_key = (src or detail, dst or lane)
        else:
            src = str(it.get("source_title") or it.get("source_work_id") or "候补版本").strip()
            dst = str(it.get("target_title") or it.get("target_work_id") or "主本").strip()
            sim = it.get("similarity")
            try:
                sim_txt = f"，指纹重合 {float(sim) * 100:.1f}%"
            except (TypeError, ValueError):
                sim_txt = ""
            detail = f"《{src}》↔《{dst}》（同源副本{sim_txt}）"
            dedup_key = (src, dst)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        details.append(detail)
        r_clean = re.sub(r"\s+", " ", str(it.get("reason") or "").strip())
        if r_clean and r_clean not in reasons:
            reasons.append(r_clean)

    shown = details[:8]
    head = f"共 {len(details)} 项：" + "；".join(shown)
    if len(details) > len(shown):
        head += f" 等 {len(details)} 项"
    if kind == "relink":
        head += "。判定依据：" + (reasons[0][:120] if reasons else "馆员多步核对确认归属。")
    else:
        head += "。均经馆员核对为同书不同版本，可静默收入主本版本栈。" if not reasons else f"。判定依据：{reasons[0][:100]}"
    return head


class SingleStreamLease:
    """物理保证同一时刻全局最多只有 1 个 Agent 在岗占用推理流."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.on_duty_role: str = "idle"
        self.shift_transitions: list[str] = []

    @contextmanager
    def duty_shift(self, role: str) -> Iterator[None]:
        acquired = self._lock.acquire(blocking=False)
        if not acquired:
            raise RuntimeError(f"单流租约冲突：{self.on_duty_role} 尚未下班，拒绝 {role} 同时上线")
        try:
            self.on_duty_role = role
            self.shift_transitions.append(role)
            if len(self.shift_transitions) > 64:
                self.shift_transitions = self.shift_transitions[-32:]
            yield
        finally:
            self.on_duty_role = "idle"
            self._lock.release()


class SingleStreamShiftCoordinator:
    """馆长 — 馆员单流分时轮班自治协调引擎（含馆员动态多步追问与做梦记忆联动）."""

    ORDERED_NODES = (
        "curator_triage",
        "librarian_investigate",
        "librarian_curate",
        "curator_review",
        "publish_boss_report",
    )

    def __init__(
        self,
        *,
        db: Db,
        exts: ExtensionManager,
        llm: LocalLLMDriver,
        scheduler: TaskScheduler,
        events: EventHub,
        memory: HierarchicalMemoryStore,
        mailbox: AgentMailboxStore,
        probes: LibraryInspectorProbes,
        blobs: BlobStore | None = None,
        root_dir: pathlib.Path | None = None,
        shared_system_prefix: str = "",
        structured_llm: StructuredLLMClient | None = None,
        dreaming: OpenClawDreamingEngine | None = None,
    ) -> None:
        self.db = db
        self.exts = exts
        self.llm = llm
        self.sllm = structured_llm or StructuredLLMClient(llm)
        self.scheduler = scheduler
        self.events = events
        self.memory = memory
        self.mailbox = mailbox
        self.probes = probes
        self.blobs = blobs
        self.root_dir = root_dir
        self.shared_prefix = shared_system_prefix
        self.dreaming = dreaming
        self.lease = SingleStreamLease()

    def is_boss_busy_or_preempting(self) -> bool:
        return bool(self.scheduler.foreground_voice_active or self.scheduler._p0_preempt_flag.is_set())

    # ==================== 检查点持久化与可中断恢复 ====================

    def _load_checkpoint(self, thread_id: str) -> tuple[str, ShiftWorkflowState] | None:
        row = self.db.read_conn().execute(
            "SELECT next_node, state_json FROM agent_shift_checkpoints WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if not row:
            return None
        try:
            return str(row["next_node"]), json.loads(row["state_json"] or "{}")
        except Exception:
            return None

    def _save_checkpoint(self, thread_id: str, next_node: str, state: ShiftWorkflowState) -> None:
        with self.db.write() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO agent_shift_checkpoints(thread_id, next_node, state_json, updated_at)
                   VALUES (?, ?, ?, ?)""",
                (thread_id, next_node, json.dumps(state, ensure_ascii=False), utc_now_iso()),
            )

    def _clear_checkpoint(self, thread_id: str) -> None:
        with self.db.write() as conn:
            conn.execute("DELETE FROM agent_shift_checkpoints WHERE thread_id = ?", (thread_id,))

    def run_autonomous_shift(
        self,
        thread_id: str = "daily_library_patrol",
        enable_green_auto_heal: bool = True,
        allow_auto_backup: bool = True,
        preempt_hook: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        check_preempt = preempt_hook or self.is_boss_busy_or_preempting
        ckpt = self._load_checkpoint(thread_id)
        if ckpt:
            start_node, state = ckpt
            state["preempted"] = False
        else:
            start_node = self.ORDERED_NODES[0]
            state = ShiftWorkflowState(
                shift_id=new_id("shift"),
                started_at=utc_now_iso(),
                preempted=False,
                active_role="idle",
                green_healed=[],
                dispatched_mail_ids=[],
                counter_highlights=[],
                yellow_proposals=[],
                red_dilemmas=[],
                emergent_schemes=[],
                bottlenecks=[],
                dream_summary={},
                health_score=100,
                health_dimensions={},
                report_id="",
            )

        node_fns: dict[str, Callable[[ShiftWorkflowState], ShiftWorkflowState]] = {
            "curator_triage": lambda s: self._node_curator_triage(
                s, enable_green_auto_heal=enable_green_auto_heal, allow_auto_backup=allow_auto_backup
            ),
            "librarian_investigate": lambda s: self._node_librarian_investigate(s, check_preempt=check_preempt),
            "librarian_curate": lambda s: self._node_librarian_curate(s, check_preempt=check_preempt),
            "curator_review": self._node_curator_review,
            "publish_boss_report": self._node_publish_boss_report,
        }

        if LANGGRAPH_AVAILABLE and StateGraph is not None and start_node == self.ORDERED_NODES[0] and preempt_hook is None:
            graph_builder = StateGraph(ShiftWorkflowState)
            for n_key in self.ORDERED_NODES:
                graph_builder.add_node(n_key, node_fns[n_key])
            graph_builder.add_edge(START, "curator_triage")
            for idx in range(len(self.ORDERED_NODES) - 1):
                cur_n = self.ORDERED_NODES[idx]
                nxt_n = self.ORDERED_NODES[idx + 1]
                graph_builder.add_conditional_edges(
                    cur_n,
                    lambda st, nxt=nxt_n: END if st.get("preempted") else nxt,
                )
            graph_builder.add_edge("publish_boss_report", END)
            compiled = graph_builder.compile()
            final_state = compiled.invoke(state, config={"recursion_limit": 12})
            if not final_state.get("preempted"):
                self._clear_checkpoint(thread_id)
            return dict(final_state)

        start_idx = self.ORDERED_NODES.index(start_node) if start_node in self.ORDERED_NODES else 0
        for idx in range(start_idx, len(self.ORDERED_NODES)):
            node_name = self.ORDERED_NODES[idx]
            if check_preempt():
                state["preempted"] = True
                self._save_checkpoint(thread_id, node_name, state)
                return {"resumed_from": start_node, "paused_at": node_name, **state}

            state = node_fns[node_name](state)
            if state.get("preempted"):
                self._save_checkpoint(thread_id, node_name, state)
                return {"resumed_from": start_node, "paused_at": node_name, **state}

            if idx + 1 < len(self.ORDERED_NODES):
                self._save_checkpoint(thread_id, self.ORDERED_NODES[idx + 1], state)

        self._clear_checkpoint(thread_id)
        return {"completed": True, "resumed_from": start_node, **state}

    # ==================== Step 1：馆长早班摸底、绿灯自愈（严守孤本保护锁）与疑点派单 ====================

    def _node_curator_triage(
        self,
        state: ShiftWorkflowState,
        *,
        enable_green_auto_heal: bool = True,
        allow_auto_backup: bool = True,
    ) -> ShiftWorkflowState:
        with self.lease.duty_shift("steward"):
            state["active_role"] = "steward"
            conn = self.db.read_conn()
            now = utc_now_iso()
            healed: list[dict[str, Any]] = list(state.get("green_healed") or [])
            dispatched: list[str] = list(state.get("dispatched_mail_ids") or [])

            woken_cases = self.mailbox.scan_and_wake_mature_cases()
            for wc in woken_cases:
                env = self.mailbox.send_mail(
                    sender="steward",
                    recipient="librarian",
                    kind="dispatch_order",
                    case_id=wc.case_id,
                    work_id=wc.work_id,
                    peer_work_id=wc.peer_work_id,
                    subject=f"悬案唤醒复查：{wc.question}",
                    hypothesis_or_verdict=f"该书现已满足唤醒条件（{wc.wake_condition_type}>={wc.wake_threshold}），请结合新出炉脉络复核原假设：{wc.initial_hypothesis}",
                )
                dispatched.append(env.mail_id)

            if enable_green_auto_heal and allow_auto_backup and self.root_dir is not None:
                last_bak = str(self.db.get_settings_dict().get("last_backup_at") or "")
                if "尚未" in last_bak or not last_bak:
                    bak_path = data_dir(self.root_dir) / "backups" / "chuanshu_auto_steward.db"
                    try:
                        bak_res = self.db.backup_to(bak_path)
                        healed.append(
                            AutoHealedRecord(
                                summary=f"自动完成全馆数据库在线安全热备份（{max(1, bak_res['bytes'] // 1024)} KB）",
                                op_id="",
                                affected_count=1,
                            ).to_dict()
                        )
                    except Exception:
                        pass

            works = [
                dict(r)
                for r in conn.execute(
                    """SELECT w.work_id, w.title, w.author, w.logline, w.series_id, w.work_kind, w.continuity_lane,
                              w.active_edition_id, e.edition_id, e.original_filename, e.char_count, e.chapter_count,
                              e.clean_sha256, e.raw_sha256, e.oph_sketch
                       FROM works w
                       LEFT JOIN editions e ON e.edition_id = w.active_edition_id
                       WHERE w.deleted_at IS NULL AND w.is_hidden = 0"""
                ).fetchall()
            ]

            if enable_green_auto_heal:
                scrub_changes: list[dict[str, Any]] = []
                scrubbed_titles: list[str] = []
                for w in works[:80]:
                    raw_t = w["title"] or ""
                    if not PURE_PIRATE_NOISE_RE.search(raw_t):
                        continue
                    locked_cols = self.memory.get_human_locked_work_fields(w["work_id"])
                    if "title" in locked_cols or "edition_spine" in locked_cols:
                        continue
                    clean_t, clean_au = clean_filename_to_title_author(w["original_filename"] or raw_t)
                    clean_t = re.sub(r"[?★☆◆◇@#$%^&]+", "", clean_t).strip(" _-—·")
                    if clean_t and clean_t != raw_t and len(clean_t) >= 2:
                        upd_vals: dict[str, Any] = {"title": clean_t, "updated_at": now}
                        if (not w["author"] or w["author"] in ("佚名", "未知")) and clean_au and "author" not in locked_cols:
                            upd_vals["author"] = clean_au
                        scrub_changes.append(
                            {"table": "works", "op": "update", "pk": {"work_id": w["work_id"]}, "values": upd_vals}
                        )
                        scrubbed_titles.append(f"《{raw_t[:16]}》→《{clean_t}》")
                        w["title"] = clean_t
                if scrub_changes:
                    with self.db.write() as wconn:
                        op_id = write_with_snapshot(
                            wconn,
                            actor="steward",
                            action_type="auto_scrub_pirate_titles",
                            summary=f"绿灯自愈：清洗 {len(scrub_changes)} 本藏书的盗版站残余书名后缀",
                            changes=scrub_changes,
                        )
                    healed.append(
                        AutoHealedRecord(
                            summary=f"自动洗净 {len(scrub_changes)} 本书的盗版网址/星号脏后缀（{'、'.join(scrubbed_titles[:3])}）",
                            op_id=op_id,
                            affected_count=len(scrub_changes),
                        ).to_dict()
                    )

            dup_candidates = self.probes.find_oph_duplicate_candidates_lsh(works, min_sim=0.30, max_pairs=24)
            green_absorbs: list[dict[str, Any]] = []
            for cand in dup_candidates:
                # 严守老板钦定孤本铁律（edition_spine）：凡涉及孤本，严禁自动吞并或派合并工单覆盖！
                if self.memory.is_orphan_protected(cand["source_work_id"]) or self.memory.is_orphan_protected(cand["target_work_id"]):
                    continue
                if enable_green_auto_heal and cand["risk_tier"] == "green_auto":
                    if not self.memory.get_human_locked_work_fields(cand["source_work_id"]):
                        green_absorbs.append(cand)
                        continue
                env = self.mailbox.send_mail(
                    sender="steward",
                    recipient="librarian",
                    kind="dispatch_order",
                    work_id=cand["source_work_id"],
                    peer_work_id=cand["target_work_id"],
                    subject=f"核查《{cand['source_title']}》与《{cand['target_title']}》的版本或续作关系",
                    hypothesis_or_verdict=(
                        f"馆长初步发现两书 OPH 正文指纹重合度为 {cand['similarity'] * 100:.1f}%。"
                        "初步怀疑是盗版改名重复本或节选残本；若首尾证据存疑，请主动追调中盘章节与人物共现探针查实。"
                    ),
                    recommended_action="merge_editions",
                    recommended_args=cand,
                    confidence=float(cand["similarity"]),
                )
                dispatched.append(env.mail_id)

            if green_absorbs:
                abs_changes: list[dict[str, Any]] = []
                for ga in green_absorbs[:15]:
                    abs_changes.append(
                        {
                            "table": "editions",
                            "op": "update",
                            "pk": {"edition_id": ga["source_edition_id"]},
                            "values": {
                                "work_id": ga["target_work_id"],
                                "edition_role": "subset",
                                "absorbed_into_id": ga["target_edition_id"],
                            },
                        }
                    )
                    abs_changes.append(
                        {
                            "table": "works",
                            "op": "update",
                            "pk": {"work_id": ga["source_work_id"]},
                            "values": {"deleted_at": now},
                        }
                    )
                with self.db.write() as wconn:
                    op_abs = write_with_snapshot(
                        wconn,
                        actor="steward",
                        action_type="auto_absorb_exact_subsets",
                        summary=f"绿灯自愈：静默收纳 {len(green_absorbs[:15])} 份完全重合的节选/副本进主书版本栈",
                        changes=abs_changes,
                    )
                healed.append(
                    AutoHealedRecord(
                        summary=f"静默收纳 {len(green_absorbs[:15])} 份 100% 重合副本/试读残本叠入主书版本栈（原稿零删除）",
                        op_id=op_abs,
                        affected_count=len(green_absorbs[:15]),
                    ).to_dict()
                )

            already_paired = {(c["source_work_id"], c["target_work_id"]) for c in dup_candidates} | {
                (c["target_work_id"], c["source_work_id"]) for c in dup_candidates
            }
            by_root: dict[str, list[dict[str, Any]]] = {}
            for w in works:
                if w["work_id"] in {g["source_work_id"] for g in green_absorbs}:
                    continue
                rk = normalize_series_root_title(w["title"] or "").split("：", 1)[0].split(":", 1)[0].strip()
                if len(rk) >= 2:
                    by_root.setdefault(rk, []).append(w)
            for rk, grp in by_root.items():
                sids = {g["series_id"] for g in grp}
                if len(sids) > 1 and len(dispatched) < 12:
                    anchor = next((g for g in grp if g["work_kind"] == "main"), grp[0])
                    for other in grp:
                        if other["work_id"] == anchor["work_id"] or other["series_id"] == anchor["series_id"]:
                            continue
                        if (other["work_id"], anchor["work_id"]) in already_paired:
                            continue
                        if self.memory.is_orphan_protected(other["work_id"]):
                            continue
                        env = self.mailbox.send_mail(
                            sender="steward",
                            recipient="librarian",
                            kind="dispatch_order",
                            work_id=other["work_id"],
                            peer_work_id=anchor["work_id"],
                            subject=f"核查散落作品《{other['title']}》是否应归入《{anchor['title']}》家族",
                            hypothesis_or_verdict=(
                                f"两书共享核心词根「{rk}」但散落在不同书系。请馆员翻阅首尾原句（遇疑点可继续追查中盘章节与人物谱），"
                                "判断它是重复本、正统第二部续作、平行同人番外、还是仅仅书名撞车的无关小说。"
                            ),
                            recommended_action="merge_editions",
                            recommended_args={
                                "source_work_id": other["work_id"],
                                "source_title": other["title"],
                                "source_edition_id": other["edition_id"],
                                "target_work_id": anchor["work_id"],
                                "target_title": anchor["title"],
                                "target_edition_id": anchor["edition_id"],
                                "similarity": 0.25,
                            },
                            confidence=0.60,
                        )
                        dispatched.append(env.mail_id)

            self.memory.save_scratchpad(
                ShiftScratchpad(
                    role="steward",
                    handoff_memo=f"早班已完结 {len(healed)} 项绿灯自愈，向馆员信箱派发 {len(dispatched)} 宗查证工单。",
                    updated_at=now,
                )
            )
            state["green_healed"] = healed
            state["dispatched_mail_ids"] = dispatched
            return state

    # ==================== Step 2：馆员接棒 · 动态多步追问翻书查证与反驳纠偏 ====================

    def _node_librarian_investigate(
        self,
        state: ShiftWorkflowState,
        *,
        check_preempt: Callable[[], bool],
    ) -> ShiftWorkflowState:
        with self.lease.duty_shift("librarian"):
            state["active_role"] = "librarian"
            inbox_orders = self.mailbox.fetch_inbox("librarian", status="unread", limit=8)
            pad = self.memory.get_scratchpad("librarian")

            for order in inbox_orders:
                if check_preempt():
                    pad.active_case_id = order.case_id
                    pad.interrupted_by_preemption = True
                    pad.handoff_memo = f"查办《{order.subject}》前遇老板前台操作抢占，已保存断点让出显卡。"
                    self.memory.save_scratchpad(pad)
                    state["preempted"] = True
                    return state

                self.mailbox.mark_mail_status(order.mail_id, "processing")

                scoped_mem = self.memory.assemble_scoped_memory_context(
                    role="librarian",
                    work_id=order.work_id,
                )
                src_ev = self.probes.peek_work_head_tail_evidence(order.work_id)
                dst_ev = self.probes.peek_work_head_tail_evidence(order.peer_work_id) if order.peer_work_id else {}

                if not src_ev:
                    self.mailbox.mark_mail_status(order.mail_id, "resolved")
                    continue

                ed_row = self.db.read_conn().execute(
                    "SELECT active_edition_id FROM works WHERE work_id = ?",
                    (order.work_id,),
                ).fetchone()
                chap_diag = (
                    self.probes.scan_chapter_continuity(ed_row["active_edition_id"])
                    if ed_row and ed_row["active_edition_id"]
                    else {"healthy": True, "reason": "正常", "missing_ranges": []}
                )
                evidence_qids = [q["quote_id"] for q in (src_ev.get("sample_quotes") or [])[:2]] + [
                    q["quote_id"] for q in (dst_ev.get("sample_quotes") or [])[:1]
                ]

                if check_preempt():
                    pad.active_case_id = order.case_id
                    pad.step_index = 1
                    pad.current_hypothesis = f"已提取《{src_ev['title']}》首尾章初步证据，待唤醒后展开动态追问裁决"
                    pad.collected_quote_ids = evidence_qids
                    pad.interrupted_by_preemption = True
                    self.memory.save_scratchpad(pad)
                    self.mailbox.mark_mail_status(order.mail_id, "unread")
                    state["preempted"] = True
                    return state

                # 动态多步查证主循环（最多追问 2 步额外只读探针：probe_middle_chapters -> probe_character_overlap / probe_family_fts）
                verdict_obj, trace_steps, extra_qids = self._run_dynamic_multistep_investigation(
                    scoped_mem=scoped_mem,
                    order_text=order.hypothesis_or_verdict,
                    src_ev=src_ev,
                    dst_ev=dst_ev,
                    similarity=float(order.recommended_args.get("similarity") or order.confidence),
                )
                for eq in extra_qids:
                    if eq and eq not in evidence_qids:
                        evidence_qids.append(eq)

                verdict = str(verdict_obj.get("verdict") or "distinct_collision")
                reason_txt = str(verdict_obj.get("plain_reason") or "已完成多步交叉核验。")
                conf = float(verdict_obj.get("confidence") or 0.88)
                is_counter = bool(verdict_obj.get("counter_steward"))

                wcard = self.memory.get_work_card(order.work_id)
                wcard.chapter_health = chap_diag["reason"]
                wcard.missing_chapter_ranges = list(chap_diag.get("missing_ranges") or [])
                self.memory.update_work_card(
                    wcard,
                    new_event=f"馆员{len(trace_steps)}步考据结论：{verdict}（{reason_txt[:38]}）",
                )

                if self.dreaming is not None:
                    self.dreaming.stage_daytime_memory(
                        source_type="librarian_case",
                        scope_id=f"work:{order.work_id}",
                        raw_text=f"考据《{src_ev['title']}》({len(trace_steps)}步取证)结论为 {verdict}：{reason_txt[:72]}",
                        prelim_score=7 if is_counter else 5,
                    )

                if verdict == "park_need_more_chunks":
                    self.mailbox.park_open_case(
                        case_id=order.case_id,
                        work_id=order.work_id,
                        peer_work_id=order.peer_work_id,
                        question=order.subject,
                        initial_hypothesis=reason_txt,
                        wake_condition_type="min_draft_chunks",
                        wake_threshold=2,
                        evidence_notes=[reason_txt],
                        quote_ids=evidence_qids,
                    )
                    self.mailbox.send_mail(
                        sender="librarian",
                        recipient="steward",
                        kind="park_open_case",
                        case_id=order.case_id,
                        work_id=order.work_id,
                        peer_work_id=order.peer_work_id,
                        subject=f"暂缓定论挂起悬案：《{src_ev['title']}》需等前2片脉络出炉再复查",
                        hypothesis_or_verdict=reason_txt,
                        quote_ids=evidence_qids,
                        investigation_trace=trace_steps,
                        confidence=conf,
                    )
                    self.mailbox.mark_mail_status(order.mail_id, "resolved")
                    continue

                if verdict in ("canonical_sequel", "parallel_fanwork"):
                    lane = "canonical" if verdict == "canonical_sequel" else "parallel"
                    wkind = "sequel" if verdict == "canonical_sequel" else "fanwork"
                    clean_sug_title = str(verdict_obj.get("clean_title") or clean_filename_to_title_author(src_ev["title"])[0])
                    self.mailbox.send_mail(
                        sender="librarian",
                        recipient="steward",
                        kind="counter_opinion" if is_counter else "evidence_report",
                        case_id=order.case_id,
                        work_id=order.work_id,
                        peer_work_id=order.peer_work_id,
                        subject=f"馆员{len(trace_steps)}步纠偏回执：《{src_ev['title']}》并非重复本，实为{'正统续作' if lane == 'canonical' else '平行同人'}",
                        hypothesis_or_verdict=reason_txt,
                        recommended_action="relink_work_to_family",
                        recommended_args={
                            "source_work_id": order.work_id,
                            "target_work_id": order.peer_work_id,
                            "work_kind": wkind,
                            "continuity_lane": lane,
                            "clean_title": clean_sug_title,
                        },
                        quote_ids=evidence_qids,
                        investigation_trace=trace_steps,
                        confidence=conf,
                    )
                elif verdict in ("exact_duplicate", "subset_preview", "superset_uncut"):
                    self.mailbox.send_mail(
                        sender="librarian",
                        recipient="steward",
                        kind="evidence_report",
                        case_id=order.case_id,
                        work_id=order.work_id,
                        peer_work_id=order.peer_work_id,
                        subject=f"馆员{len(trace_steps)}步实锤回执：《{src_ev['title']}》确系《{dst_ev.get('title', '主本')}》的同源副本",
                        hypothesis_or_verdict=reason_txt,
                        recommended_action="merge_editions",
                        recommended_args=order.recommended_args,
                        quote_ids=evidence_qids,
                        investigation_trace=trace_steps,
                        confidence=conf,
                    )
                else:
                    self.mailbox.send_mail(
                        sender="librarian",
                        recipient="steward",
                        kind="escalate_dilemma",
                        case_id=order.case_id,
                        work_id=order.work_id,
                        peer_work_id=order.peer_work_id,
                        subject=f"疑难撞名预警：《{src_ev['title']}》与《{dst_ev.get('title', '')}》存在冲突线索",
                        hypothesis_or_verdict=reason_txt,
                        recommended_action="hold_separate_ask_boss",
                        recommended_args={"source_work_id": order.work_id, "target_work_id": order.peer_work_id},
                        quote_ids=evidence_qids,
                        investigation_trace=trace_steps,
                        confidence=conf,
                    )

                self.mailbox.close_case(order.case_id, reason_txt)
                self.mailbox.mark_mail_status(order.mail_id, "resolved")

            pad.active_case_id = ""
            pad.step_index = 0
            pad.interrupted_by_preemption = False
            pad.handoff_memo = f"已完成 {len(inbox_orders)} 宗信箱工单的动态多步翻书核查与回信。"
            self.memory.save_scratchpad(pad)
            return state

    def _run_dynamic_multistep_investigation(
        self,
        *,
        scoped_mem: str,
        order_text: str,
        src_ev: dict[str, Any],
        dst_ev: dict[str, Any],
        similarity: float,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
        """馆员有界多步查案引擎（初审首尾 -> 遇疑点主动追问 1~2 步探针 -> 实锤结案）."""
        s_wid = str(src_ev.get("work_id") or "")
        d_wid = str(dst_ev.get("work_id") or "")
        s_title = src_ev.get("title") or ""
        d_title = dst_ev.get("title") or ""
        s_head = src_ev.get("head_excerpt") or ""
        d_head = dst_ev.get("head_excerpt") or ""
        head_sim = _cjk_4gram_jaccard(s_head[:800], d_head[:800]) if d_head else 0.0

        trace: list[dict[str, Any]] = [
            {
                "step": 1,
                "probe": "peek_work_head_tail_evidence",
                "summary": f"首尾初检：OPH 指纹 {similarity * 100:.1f}%，开篇首段 4-gram 重合 {head_sim * 100:.1f}%",
            }
        ]
        extra_qids: list[str] = []
        collected_probe_observations: list[str] = []
        used_probes: set[str] = set()

        def _execute_probe(p_name: str, p_query: str) -> dict[str, Any]:
            if p_name == "probe_middle_chapters":
                res = self.probes.probe_middle_chapters(s_wid, d_wid)
                diag = res.get("pattern_diagnosis")
                mid_ov = float(res.get("middle_4gram_overlap") or 0.0)
                if diag == "same_opening_mid_divergence_if_rewrite":
                    note = f"追查中盘第35%/70%章节发现大反转：开篇重合 {head_sim * 100:.0f}% 但中盘骤降至 {mid_ov * 100:.0f}%，实锤为『同开局中盘分叉 IF 魔改同人』"
                elif diag == "fake_prologue_pirate_duplicate":
                    note = f"追查中盘章节破案：开篇虽被塞入异文序言（仅 {head_sim * 100:.0f}%），但中盘正文重合高达 {mid_ov * 100:.0f}%，实锤为『换头盗版副本』"
                else:
                    note = f"追查中盘章节：中盘正文 4-gram 重合度 {mid_ov * 100:.1f}%"
                trace.append({"step": len(trace) + 1, "probe": p_name, "summary": note})
                return res
            if p_name == "probe_character_overlap":
                res = self.probes.probe_character_overlap(s_wid, d_wid)
                shared_ents = res.get("shared_core_entities") or []
                extra_qids.extend(res.get("matched_quote_ids") or [])
                note = (
                    f"追查角色与专名谱：共现核心人物/势力 {'、'.join(shared_ents[:4])}"
                    if shared_ents
                    else "追查角色与专名谱：两书主角名与核心专名零交集"
                )
                trace.append({"step": len(trace) + 1, "probe": p_name, "summary": note})
                return res
            res = self.probes.probe_family_fts(p_query or s_title)
            fams = res.get("matched_families") or []
            note = f"跨库户口本检索：命中关联书系 {len(fams)} 组"
            trace.append({"step": len(trace) + 1, "probe": "probe_family_fts", "summary": note})
            return res

        def _deterministic_step_brain(round_idx: int, probe_results: dict[str, dict[str, Any]]) -> LibrarianStepDecision:
            mid_res = probe_results.get("probe_middle_chapters")
            char_res = probe_results.get("probe_character_overlap")
            s_au = (src_ev.get("author") or "").strip()
            d_au = (dst_ev.get("author") or "").strip()

            # 第 0 轮遇到疑点（开篇相似但全书指纹偏低、或灰区指纹、或疑似假序言/无显式续作同人词）-> 主动追问第 1 步：抽检中盘章节！
            is_suspicious_gray = (
                (head_sim >= 0.50 and similarity < 0.80)
                or (0.28 <= similarity < 0.78)
                or ("序" in s_head[:80] or "整理" in s_head[:120] or "简介" in s_head[:100])
            )
            if round_idx == 0 and d_wid and is_suspicious_gray and "probe_middle_chapters" not in used_probes:
                return LibrarianStepDecision(
                    step_action="call_probe",
                    probe_name="probe_middle_chapters",
                    curiosity_reason="首尾摘录与全局 OPH 指纹存在灰区张力，需抽检中盘 35%/70% 深度章节排除『同开局 IF 魔改』或『换头假序言盗版』。",
                )

            # 若中盘探针发现『同开局中盘分叉 IF 魔改』，直接反驳馆长的合并假设！
            if mid_res and mid_res.get("pattern_diagnosis") == "same_opening_mid_divergence_if_rewrite":
                clean_t, _ = clean_filename_to_title_author(s_title, s_head)
                return LibrarianStepDecision(
                    step_action="final_verdict",
                    verdict="parallel_fanwork",
                    clean_title=clean_t,
                    confidence=0.95,
                    plain_reason=(
                        f"馆员初看首章与《{d_title}》高度重合，但起疑追查中盘第35%/70%章节后发现正文重合率骤降至 "
                        f"{float(mid_res['middle_4gram_overlap']) * 100:.1f}%，实锤为『同开局中盘分叉的 IF 魔改线』，按馆规推翻合并假设改入平行番外轨。"
                    ),
                    counter_steward=True,
                )

            # 若中盘探针发现『换头假序言盗版副本』，实锤合并版本！
            if mid_res and mid_res.get("pattern_diagnosis") in ("fake_prologue_pirate_duplicate", "high_middle_body_match"):
                return LibrarianStepDecision(
                    step_action="final_verdict",
                    verdict="subset_preview" if src_ev.get("char_count", 0) <= dst_ev.get("char_count", 0) else "superset_uncut",
                    clean_title=d_title or s_title,
                    confidence=0.94,
                    plain_reason=(
                        f"馆员追查中盘章节破案：《{s_title}》开篇虽被篡改或加了站点序言，但中盘核心章节正文重合高达 "
                        f"{float(mid_res['middle_4gram_overlap']) * 100:.1f}%，确系《{d_title}》同源副本。"
                    ),
                    counter_steward=False,
                )

            # 第 1 轮后若中盘低重合但两书同词根，主动追问第 2 步：比对角色与专名共现谱！
            if round_idx <= 1 and d_wid and "probe_character_overlap" not in used_probes and not FANWORK_SIGNAL_RE.search(s_title):
                if similarity < 0.68:
                    return LibrarianStepDecision(
                        step_action="call_probe",
                        probe_name="probe_character_overlap",
                        curiosity_reason="中盘并非重复正文，需进一步核对两书核心主角与宗门专名共现谱，区分『正统续卷』与『撞名异书』。",
                    )

            # 终审裁决逻辑（融合首尾 + 中盘 + 人物共现全部证据）
            if FANWORK_SIGNAL_RE.search(s_title) or FANWORK_SIGNAL_RE.search(s_head[:320]):
                clean_t, _ = clean_filename_to_title_author(s_title, s_head)
                return LibrarianStepDecision(
                    step_action="final_verdict",
                    verdict="parallel_fanwork",
                    clean_title=clean_t,
                    confidence=0.93,
                    plain_reason=f"馆员核对首章与人物特征发现同人衍生设定，按老板馆规推翻合并假设，应归入《{d_title}》家族平行番外轨。",
                    counter_steward=True,
                )

            shared_ents = list((char_res or {}).get("shared_core_entities") or [])
            if not shared_ents:
                d_tail = dst_ev.get("tail_excerpt") or ""
                shared_ents = [
                    tok
                    for tok in re.findall(r"[\u4e00-\u9fff]{2,4}", d_tail[-300:] + d_head[:300])
                    if tok in s_head and tok not in ("第一章", "第二章", "不知道", "所有人", "下一刻")
                ]

            if SEQUEL_SIGNAL_RE.search(s_title) or (
                similarity < 0.70
                and shared_ents
                and any(k in s_head or k in s_title for k in ("飞升", "二年级", "百年后", "续", "万年之后", "三年", "神界"))
            ):
                clean_t, _ = clean_filename_to_title_author(s_title, s_head)
                return LibrarianStepDecision(
                    step_action="final_verdict",
                    verdict="canonical_sequel",
                    clean_title=clean_t,
                    confidence=0.93,
                    plain_reason=(
                        f"馆员经多步核对发现《{s_title}》中盘完全独立且承接《{d_title}》核心人物（{shared_ents[0] if shared_ents else '同源主角'}）后续时间线，"
                        "并非重复残本，已改拟归入同一家族正统续作轨。"
                    ),
                    counter_steward=True,
                )

            if similarity >= 0.68:
                return LibrarianStepDecision(
                    step_action="final_verdict",
                    verdict="subset_preview" if src_ev.get("char_count", 0) <= dst_ev.get("char_count", 0) else "superset_uncut",
                    clean_title=d_title or s_title,
                    confidence=round(max(0.86, similarity), 2),
                    plain_reason=f"首尾与章节结构高度一致（指纹重合 {similarity * 100:.1f}%），确认属于同书不同版本。",
                    counter_steward=False,
                )

            if int(src_ev.get("approved_chunks") or 0) == 0 and int(src_ev.get("char_count") or 0) > 15000 and similarity >= 0.30 and not s_au:
                return LibrarianStepDecision(
                    step_action="final_verdict",
                    verdict="park_need_more_chunks",
                    clean_title=s_title,
                    confidence=0.55,
                    plain_reason="开篇使用化名且尚未跑完前2片故事脉络，为防误合撞名书，馆员决定先挂起悬案，等前2片脉络抽出核心宗门后再复查。",
                    counter_steward=False,
                )

            au_note = f"（作者分别为 {s_au or '未知'} 与 {d_au or '未知'}）" if (s_au or d_au) else ""
            return LibrarianStepDecision(
                step_action="final_verdict",
                verdict="distinct_collision",
                clean_title=s_title,
                confidence=0.65,
                plain_reason=f"经查对中盘与人物谱，两书虽局部词根接近{au_note}，但核心人物与主线独立，严禁私自合并，呈报老板单本定夺。",
                counter_steward=True,
            )

        probe_results_cache: dict[str, dict[str, Any]] = {}
        max_rounds = 3  # Round 0 + 最多 2 次动态探针追问

        for round_idx in range(max_rounds):
            allow_more_probes = round_idx < (max_rounds - 1)
            obs_block = (
                "\n【已执行的追问探针实证】\n" + "\n".join(collected_probe_observations)
                if collected_probe_observations
                else ""
            )
            step_prompt = (
                f"{scoped_mem}\n\n"
                f"【馆长派工单】{order_text}（全局 OPH 指纹重合={similarity * 100:.1f}%，开篇重合={head_sim * 100:.1f}%）\n"
                f"【候选书A】《{s_title}》（作者：{src_ev.get('author') or '未知'}，字数：{src_ev.get('char_count')}，首章：{src_ev.get('first_chapters')[:2]}）\n"
                f"开篇摘录：{s_head[:380]}\n"
                f"【参照书B】《{d_title}》（作者：{dst_ev.get('author') or '未知'}，字数：{dst_ev.get('char_count')}，终章：{dst_ev.get('last_chapters')[-2:]}）\n"
                f"开篇摘录：{d_head[:240]}\n结尾摘录：{(dst_ev.get('tail_excerpt') or '')[-240:]}"
                f"{obs_block}\n\n"
                f"【考据馆员动态查案工牌（当前第 {round_idx + 1}/{max_rounds} 步）】\n"
                + (
                    "若仅看首尾仍有疑点（例如怀疑『第一章相同但中盘魔改的IF同人』或『开头加了假序言的换头盗版』或『需核对角色共现』），"
                    f"请设 step_action='call_probe' 并从尚未调用的探针中选择（可选：{sorted({'probe_middle_chapters','probe_character_overlap','probe_family_fts'} - used_probes)}）；"
                    "若证据已确凿，设 step_action='final_verdict' 给出最终裁决（若是续作或同人必须设 counter_steward=true）。"
                    if allow_more_probes
                    else "已达追问步数上限，请综合上方全部探针实证，必须设 step_action='final_verdict' 给出最终裁决。"
                )
            )

            def _validate_step(dec: LibrarianStepDecision) -> str | None:
                if dec.step_action == "call_probe":
                    if not allow_more_probes:
                        return "最后一轮必须输出 step_action='final_verdict'"
                    if dec.probe_name == "none" or dec.probe_name in used_probes:
                        return f"探针 {dec.probe_name} 无效或已调用过，请换未调用探针或直接 final_verdict"
                return None

            decision, _ = self.sllm.generate_structured(
                system_prompt=self.shared_prefix,
                user_prompt=step_prompt,
                response_model=LibrarianStepDecision,
                json_schema=LIBRARIAN_STEP_JSON_SCHEMA,
                purpose=f"librarian_step_{round_idx + 1}",
                target=s_wid or "case",
                temperature=0.15,
                max_tokens=460,
                validator_fn=_validate_step,
                fallback_fn=lambda r_idx=round_idx: _deterministic_step_brain(r_idx, probe_results_cache),
                max_reasks=1,
            )

            if decision.step_action == "call_probe" and allow_more_probes and decision.probe_name != "none":
                p_name = decision.probe_name
                used_probes.add(p_name)
                p_out = _execute_probe(p_name, decision.probe_query)
                probe_results_cache[p_name] = p_out
                collected_probe_observations.append(
                    f"- 第{len(used_probes)}次追问 `{p_name}`（疑点：{decision.curiosity_reason or '交叉核实'}）-> 结果：{json.dumps(p_out, ensure_ascii=False)[:380]}"
                )
                continue

            return decision.to_dict(), trace, extra_qids

        final_fb = _deterministic_step_brain(max_rounds - 1, probe_results_cache)
        return final_fb.to_dict(), trace, extra_qids

    # ==================== Step 3：馆员梳理元数据、执行老板口头馆规（专属架/虐文标预警）与入梦境池 ====================

    def _node_librarian_curate(
        self,
        state: ShiftWorkflowState,
        *,
        check_preempt: Callable[[], bool],
    ) -> ShiftWorkflowState:
        with self.lease.duty_shift("librarian"):
            state["active_role"] = "librarian"
            conn = self.db.read_conn()
            policy = self.memory.get_boss_policy()
            works = conn.execute(
                """SELECT w.work_id, w.title, w.author, w.logline, w.series_id, w.work_kind, w.active_edition_id,
                          e.original_filename, e.clean_sha256, e.raw_sha256, e.char_count, e.chapter_count
                   FROM works w LEFT JOIN editions e ON e.edition_id = w.active_edition_id
                   WHERE w.deleted_at IS NULL AND w.is_hidden = 0 LIMIT 200"""
            ).fetchall()

            tags_by_wid: dict[str, list[str]] = {}
            for tv in self.exts.get_effective_values(target_kind="work", ext_key="work.tags"):
                if isinstance(tv["payload"], list):
                    tags_by_wid[tv["target_id"]] = [str(x) for x in tv["payload"]]

            # 提取老板在聊天里立下的作者专属书架规矩（如：辰东 -> 辰东专区）
            author_shelf_rules = {
                str(d.get("author")).strip(): str(d.get("shelf_name")).strip()
                for d in (policy.structured_directives or [])
                if d.get("type") == "author_dedicated_shelf" and d.get("author") and d.get("shelf_name")
            }
            has_warning_directives = any(
                d.get("type") == "logline_content_warning" for d in (policy.structured_directives or [])
            )

            dirty_batch: list[dict[str, Any]] = []
            alias_batch: list[dict[str, Any]] = []
            seen_sids: set[str] = set()
            routine_logged = 0

            for w in works:
                if check_preempt():
                    state["preempted"] = True
                    return state

                wid = w["work_id"]
                locked = self.memory.get_human_locked_work_fields(wid)

                if w["active_edition_id"]:
                    c_diag = self.probes.scan_chapter_continuity(w["active_edition_id"])
                    if not c_diag["healthy"]:
                        wcard = self.memory.get_work_card(wid)
                        wcard.chapter_health = c_diag["reason"]
                        wcard.missing_chapter_ranges = list(c_diag.get("missing_ranges") or [])
                        self.memory.update_work_card(wcard)
                    elif self.dreaming is not None and routine_logged < 6:
                        # 白天巡查正常的流水账原样丢入未整理梦境池（1~3分候选，供做梦时直接遗忘清理，绝不直接挤爆病历卡！）
                        routine_logged += 1
                        self.dreaming.stage_daytime_memory(
                            source_type="patrol_log",
                            scope_id=f"work:{wid}",
                            raw_text=f"例行巡查《{w['title']}》章节连续正常无异常",
                            prelim_score=2,
                        )

                if "edition_spine" in locked:
                    continue

                cur_log = (w["logline"] or "").strip()
                cur_au = (w["author"] or "").strip()
                clean_t, clean_au = clean_filename_to_title_author(w["original_filename"] or w["title"])
                eff_au = clean_au or cur_au
                needs_log = ("logline" not in locked) and (len(cur_log) < 12 or "暂无简介" in cur_log or "待补全" in cur_log)
                needs_au = ("author" not in locked) and (not cur_au or cur_au in ("佚名", "未知", "待核定作者")) and bool(clean_au)
                cur_tags = list(tags_by_wid.get(wid, []))
                repaired_tags, needs_tags = sanitize_and_repair_tags(cur_tags, clean_t, cur_log, work_kind=w["work_kind"])

                # 落地老板指令 A：凡命中作者专属书架（如「辰东」），自动贴上「辰东专区」标签以便首页专题列聚合
                for rule_au, rule_shelf in author_shelf_rules.items():
                    if rule_au and (rule_au in eff_au or rule_au in (w["original_filename"] or "")):
                        if rule_shelf not in repaired_tags:
                            repaired_tags = [rule_shelf, *repaired_tags]
                            needs_tags = True

                if "tags" in locked:
                    needs_tags = False

                # 落地老板指令 B：若有导语排雷规矩（如「遇到虐文在简介里给我标出来」），抽读前段检查是否需加【虐主预警】
                sample_txt = ""
                if (needs_log or needs_tags or (has_warning_directives and "logline" not in locked)) and len(dirty_batch) < 35:
                    sha = w["clean_sha256"] or w["raw_sha256"]
                    if sha and self.blobs is not None:
                        try:
                            sample_txt = self.blobs.read_text(sha)[:3600]
                        except Exception:
                            sample_txt = ""

                if sample_txt and needs_tags:
                    base_rep, _ = sanitize_and_repair_tags(cur_tags, clean_t, sample_txt, work_kind=w["work_kind"])
                    for extra_t in repaired_tags:
                        if extra_t not in base_rep:
                            base_rep.insert(0, extra_t)
                    repaired_tags = base_rep

                candidate_log = (
                    synthesize_logline_from_text(clean_t, eff_au, sample_txt, repaired_tags) if needs_log else cur_log
                )
                if has_warning_directives and "logline" not in locked:
                    warned_log, hit_badges = self.probes.apply_boss_logline_warnings(
                        candidate_log, sample_txt, clean_t, repaired_tags, policy
                    )
                    if hit_badges and warned_log != cur_log:
                        candidate_log = warned_log
                        needs_log = True

                if needs_log or needs_au or needs_tags:
                    dirty_batch.append(
                        {
                            "work_id": wid,
                            "old_title": w["title"],
                            "clean_title": w["title"] if "title" in locked else clean_t,
                            "clean_author": (clean_au if needs_au else cur_au),
                            "fix_author": needs_au,
                            "fix_logline": needs_log,
                            "clean_logline": candidate_log,
                            "fix_tags": needs_tags,
                            "clean_tags": repaired_tags,
                        }
                    )

                if len(alias_batch) < 12:
                    alias_batch.extend(self.probes.discover_alias_merge_candidates(wid))

                sid = w["series_id"]
                if sid and sid not in seen_sids and len(seen_sids) < 40:
                    seen_sids.add(sid)
                    smem = self.memory.get_series_memory(sid)
                    self.memory.update_series_memory(smem)

            # 若老板立了作者专属书架规矩（如「辰东专区」）且首页尚未建列，馆员主动发信呈请建架
            cur_shelves = set(self.db.get_settings_dict().get("shelf_rows") or [])
            missing_author_shelves = [sh for au, sh in author_shelf_rules.items() if sh not in cur_shelves]
            if missing_author_shelves:
                self.mailbox.send_mail(
                    sender="librarian",
                    recipient="steward",
                    kind="evidence_report",
                    subject=f"编目馆员：落实老板口头嘱咐，增设 {' / '.join(missing_author_shelves)} 专属书架列",
                    hypothesis_or_verdict=f"按《老板总规矩》置顶叮嘱，建议在首页新增 {'、'.join(missing_author_shelves)} 单独排架。",
                    recommended_action="split_shelf",
                    recommended_args={"parent_tag": "老板钦定作者专架", "sub_shelves": missing_author_shelves},
                    confidence=0.98,
                )

            if dirty_batch:
                self.mailbox.send_mail(
                    sender="librarian",
                    recipient="steward",
                    kind="evidence_report",
                    subject=f"数据馆员：整理完毕 {len(dirty_batch)} 本藏书的导语（含老板排雷预警）、作者与分类标签",
                    hypothesis_or_verdict="已严格跳过人工锁与绝版孤本，落实老板最新导语预警与作者专架规则，请馆长打包呈批。",
                    recommended_action="maintain_library_metadata",
                    recommended_args={"items": dirty_batch},
                    confidence=0.92,
                )

            if alias_batch:
                self.mailbox.send_mail(
                    sender="librarian",
                    recipient="steward",
                    kind="evidence_report",
                    work_id=alias_batch[0]["work_id"],
                    subject=f"图谱馆员：检出 {len(alias_batch)} 组同书人物本名与外号分身可合并",
                    hypothesis_or_verdict="；".join(
                        f"「{a['canonical_name']}」←「{a['duplicate_name']}」（{a['reason']}）" for a in alias_batch[:4]
                    ),
                    recommended_action="batch_merge_aliases",
                    recommended_args={"items": alias_batch},
                    quote_ids=[q for a in alias_batch for q in a.get("quote_ids", [])][:6],
                    confidence=0.89,
                )

            state["emergent_schemes"] = [e.to_dict() for e in self.probes.mine_emergent_schemes()]
            state["bottlenecks"] = [b.to_dict() for b in self.probes.diagnose_bottlenecks()]
            return state

    # ==================== Step 4：馆长晚班复核回信、打包黄灯提案与隔离红灯请示 ====================

    def _node_curator_review(self, state: ShiftWorkflowState) -> ShiftWorkflowState:
        with self.lease.duty_shift("steward"):
            state["active_role"] = "steward"
            replies = self.mailbox.fetch_inbox("steward", status="unread", limit=25)
            policy = self.memory.get_boss_policy()

            counter_notes: list[str] = list(state.get("counter_highlights") or [])
            yellow_props: list[dict[str, Any]] = list(state.get("yellow_proposals") or [])
            red_dilemmas: list[dict[str, Any]] = list(state.get("red_dilemmas") or [])

            relink_items: list[dict[str, Any]] = []
            merge_ed_items: list[dict[str, Any]] = []
            seen_note_keys: set[str] = set()
            seen_relink_keys: set[tuple[Any, ...]] = set()
            seen_merge_keys: set[tuple[Any, ...]] = set()
            seen_red_keys: set[tuple[Any, ...]] = set()

            def _subject_key(subject: str) -> str:
                m_t = re.search(r"《([^》]{1,60})》", subject or "")
                return (m_t.group(1) if m_t else str(subject or "")[:28]).strip()

            for rep in replies:
                if rep.kind in ("counter_opinion", "park_open_case"):
                    nkey = _subject_key(rep.subject)
                    if nkey in seen_note_keys:
                        self.mailbox.mark_mail_status(rep.mail_id, "resolved")
                        continue
                    seen_note_keys.add(nkey)
                    if rep.kind == "counter_opinion":
                        counter_notes.append(f"{rep.subject} —— {rep.hypothesis_or_verdict}")
                    else:
                        counter_notes.append(f"【留白挂起】{rep.subject}：{rep.hypothesis_or_verdict}")

                if rep.recommended_action == "relink_work_to_family":
                    r_args = rep.recommended_args
                    rkey = (
                        r_args.get("source_work_id"),
                        r_args.get("target_work_id"),
                        r_args.get("work_kind"),
                        r_args.get("continuity_lane"),
                    )
                    if rkey not in seen_relink_keys:
                        seen_relink_keys.add(rkey)
                        relink_items.append({**r_args, "reason": rep.hypothesis_or_verdict, "quote_ids": rep.quote_ids})
                elif rep.recommended_action == "merge_editions" and rep.kind == "evidence_report":
                    m_args = rep.recommended_args
                    mkey = (m_args.get("source_edition_id"), m_args.get("target_edition_id"))
                    if mkey not in seen_merge_keys:
                        seen_merge_keys.add(mkey)
                        merge_ed_items.append({**m_args, "reason": rep.hypothesis_or_verdict})
                elif rep.recommended_action == "split_shelf":
                    subs = rep.recommended_args.get("sub_shelves") or []
                    if subs:
                        if "split_shelf" in policy.auto_green_actions:
                            op_id = self._execute_split_shelf_atomic(subs)
                            if op_id:
                                state.setdefault("green_healed", []).append(
                                    AutoHealedRecord(
                                        summary=f"按绿灯馆规自动增设 {' / '.join(subs)} 专属书架列",
                                        op_id=op_id,
                                        affected_count=len(subs),
                                    ).to_dict()
                                )
                        else:
                            pid = self._upsert_batch_proposal(
                                title=f"黄灯请示：按你的嘱咐新增 {' / '.join(subs)} 专属书架列",
                                reason=rep.hypothesis_or_verdict,
                                action_name="split_shelf",
                                action_args=rep.recommended_args,
                                books_count=len(subs),
                            )
                            yellow_props.append({"proposal_id": pid, "title": f"新增 {' / '.join(subs)} 书架列", "books": len(subs)})
                elif rep.recommended_action == "maintain_library_metadata":
                    items = rep.recommended_args.get("items") or []
                    if items:
                        if "maintain_library_metadata" in policy.auto_green_actions:
                            op_id, fixed_cnt = self._execute_maintain_metadata_atomic(items)
                            if op_id:
                                state.setdefault("green_healed", []).append(
                                    AutoHealedRecord(
                                        summary=f"馆员自动梳理补齐 {fixed_cnt} 本藏书的导语、作者、排雷标注与分类标签（已保护人工锁）",
                                        op_id=op_id,
                                        affected_count=fixed_cnt,
                                    ).to_dict()
                                )
                        else:
                            pid = self._upsert_batch_proposal(
                                title=f"黄灯打包请示：批量补齐 {len(items)} 本书的导语、排雷标注与标签（已保护人工锁）",
                                reason=rep.hypothesis_or_verdict,
                                action_name="maintain_library_metadata",
                                action_args={"items": items},
                                books_count=len(items),
                            )
                            yellow_props.append({"proposal_id": pid, "title": f"批量补齐 {len(items)} 本书导语与标签", "books": len(items)})
                elif rep.recommended_action == "batch_merge_aliases":
                    items = rep.recommended_args.get("items") or []
                    if items:
                        if "batch_merge_aliases" in policy.auto_green_actions:
                            op_id = self._execute_batch_merge_aliases_atomic(items)
                            if op_id:
                                state.setdefault("green_healed", []).append(
                                    AutoHealedRecord(
                                        summary=f"图谱馆员自动合并 {len(items)} 组同书人物本名与尊称外号分身",
                                        op_id=op_id,
                                        affected_count=len(items),
                                    ).to_dict()
                                )
                        else:
                            pid = self._upsert_batch_proposal(
                                title=f"黄灯打包请示：合并 {len(items)} 组同书角色本名与尊称分身",
                                reason=rep.hypothesis_or_verdict,
                                action_name="batch_merge_aliases",
                                action_args={"items": items},
                                books_count=len({x["work_id"] for x in items}),
                            )
                            yellow_props.append({"proposal_id": pid, "title": f"合并 {len(items)} 组角色外号分身", "books": len(items)})
                elif rep.kind == "escalate_dilemma":
                    red_key = (_subject_key(rep.subject), rep.work_id, rep.peer_work_id)
                    if red_key in seen_red_keys:
                        self.mailbox.mark_mail_status(rep.mail_id, "resolved")
                        continue
                    seen_red_keys.add(red_key)
                    red_dilemmas.append(
                        {
                            "case_id": rep.case_id,
                            "title": rep.subject,
                            "reason": rep.hypothesis_or_verdict,
                            "work_id": rep.work_id,
                            "peer_work_id": rep.peer_work_id,
                            "options": ["保持两书独立不合并", "强制归入同一书系平行轨"],
                        }
                    )

                self.mailbox.mark_mail_status(rep.mail_id, "resolved")

            if relink_items:
                if "relink_work_to_family" in policy.auto_green_actions:
                    op_id = self._execute_family_relink_atomic(relink_items)
                    state.setdefault("green_healed", []).append(
                        AutoHealedRecord(
                            summary=f"按你授权的绿灯馆规，自动将 {len(relink_items)} 部核实完毕的续集/同人归入对应家族双轨",
                            op_id=op_id,
                            affected_count=len(relink_items),
                        ).to_dict()
                    )
                else:
                    pid = self._upsert_batch_proposal(
                        title=f"黄灯打包请示：将 {len(relink_items)} 部经馆员多步核实的续作/同人归入家族双轨",
                        reason=_format_batch_proposal_reason("relink", relink_items),
                        action_name="relink_work_to_family",
                        action_args={"items": relink_items},
                        books_count=len(relink_items),
                        items=[
                            {
                                "source_title": it.get("clean_title") or it.get("source_title") or "",
                                "target_title": "",
                                "lane": it.get("continuity_lane") or "canonical",
                                "reason": it.get("reason") or "",
                            }
                            for it in relink_items
                        ],
                    )
                    yellow_props.append({"proposal_id": pid, "title": f"归拢 {len(relink_items)} 部续作与同人进家族户口本", "books": len(relink_items)})

            if merge_ed_items:
                if "consolidate_series" in policy.auto_green_actions:
                    op_id, merged_n = self._execute_merge_editions_atomic(merge_ed_items)
                    if op_id:
                        state.setdefault("green_healed", []).append(
                            AutoHealedRecord(
                                summary=f"按绿灯馆规自动收纳 {merged_n} 对经馆员多步核实的同源副本进主书版本栈",
                                op_id=op_id,
                                affected_count=merged_n,
                            ).to_dict()
                        )
                else:
                    pid = self._upsert_batch_proposal(
                        title=f"黄灯打包请示：收纳 {len(merge_ed_items)} 对经馆员核实的同源副本进主书版本栈",
                        reason=_format_batch_proposal_reason("merge", merge_ed_items),
                        action_name="consolidate_series",
                        action_args={"duplicate_pairs": merge_ed_items},
                        books_count=len(merge_ed_items),
                        items=[
                            {
                                "source_title": it.get("source_title") or "",
                                "target_title": it.get("target_title") or "",
                                "similarity": it.get("similarity"),
                                "reason": it.get("reason") or "",
                            }
                            for it in merge_ed_items
                        ],
                    )
                    yellow_props.append({"proposal_id": pid, "title": f"收纳 {len(merge_ed_items)} 对同源副本", "books": len(merge_ed_items)})

            state["counter_highlights"] = counter_notes
            state["yellow_proposals"] = yellow_props
            state["red_dilemmas"] = red_dilemmas
            return state

    def _upsert_batch_proposal(
        self,
        *,
        title: str,
        reason: str,
        action_name: str,
        action_args: dict[str, Any],
        books_count: int,
        items: list[dict[str, Any]] | None = None,
    ) -> str:
        conn = self.db.read_conn()
        existing = conn.execute(
            "SELECT proposal_id, action_json FROM change_proposals WHERE status = 'pending' AND assistant_role = 'steward' ORDER BY created_at DESC LIMIT 20"
        ).fetchall()
        action_str = json.dumps({"name": action_name, "args": action_args}, ensure_ascii=False)
        impact_str = json.dumps(
            {"books": books_count, "rows": books_count, "can_undo": True, "summary": f"涉及 {books_count} 项，全事务支持一键无损撤销"},
            ensure_ascii=False,
        )
        items_str = json.dumps(items or [], ensure_ascii=False)
        for ex in existing:
            try:
                if json.loads(ex["action_json"] or "{}").get("name") == action_name:
                    with self.db.write() as wconn:
                        wconn.execute(
                            "UPDATE change_proposals SET title = ?, reason = ?, action_json = ?, impact_json = ?, items_json = ? WHERE proposal_id = ?",
                            (title, reason, action_str, impact_str, items_str, ex["proposal_id"]),
                        )
                    return str(ex["proposal_id"])
            except Exception:
                continue

        prop_id = new_id("prop")
        with self.db.write() as wconn:
            wconn.execute(
                """INSERT INTO change_proposals
                   (proposal_id, created_at, session_id, assistant_role, title, reason, action_json, impact_json, items_json, status)
                   VALUES (?, ?, NULL, 'steward', ?, ?, ?, ?, ?, 'pending')""",
                (prop_id, utc_now_iso(), title, reason, action_str, impact_str, items_str),
            )
        self.events.emit("proposal.updated", {"proposal_id": prop_id, "status": "pending"})
        return prop_id

    def _execute_family_relink_atomic(self, items: list[dict[str, Any]]) -> str:
        conn = self.db.read_conn()
        now = utc_now_iso()
        changes: list[dict[str, Any]] = []
        for it in items:
            src_wid = it.get("source_work_id")
            dst_wid = it.get("target_work_id")
            dst = conn.execute("SELECT series_id FROM works WHERE work_id = ?", (dst_wid,)).fetchone()
            if not src_wid or not dst:
                continue
            locked = self.memory.get_human_locked_work_fields(src_wid)
            if "edition_spine" in locked:
                continue
            vals: dict[str, Any] = {
                "series_id": dst["series_id"],
                "work_kind": it.get("work_kind") or "sequel",
                "continuity_lane": it.get("continuity_lane") or "canonical",
                "updated_at": now,
            }
            if it.get("clean_title") and "title" not in locked:
                vals["title"] = it["clean_title"]
            changes.append({"table": "works", "op": "update", "pk": {"work_id": src_wid}, "values": vals})
        if not changes:
            return ""
        with self.db.write() as wconn:
            return write_with_snapshot(
                wconn,
                actor="steward",
                action_type="relink_work_to_family",
                summary=f"归拢 {len(changes)} 部同家族续作/平行番外",
                changes=changes,
            )

    def _execute_split_shelf_atomic(self, sub_shelves: list[str]) -> str:
        now = utc_now_iso()
        cur_settings = self.db.get_settings_dict()
        old_rows = list(cur_settings.get("shelf_rows") or ["殿堂封神榜"])
        new_rows = list(old_rows)
        added = False
        for s_name in sub_shelves:
            if s_name and s_name not in new_rows:
                new_rows.append(str(s_name))
                added = True
        if not added:
            return ""
        has_row = self.db.read_conn().execute("SELECT 1 FROM settings WHERE key = 'shelf_rows'").fetchone() is not None
        with self.db.write() as wconn:
            return write_with_snapshot(
                wconn,
                actor="steward",
                action_type="split_shelf",
                summary=f"绿灯自治：增设 {' / '.join(sub_shelves)} 专题书架列",
                changes=[
                    {
                        "table": "settings",
                        "op": "update" if has_row else "insert",
                        "pk": {"key": "shelf_rows"},
                        "values": {"value_json": json.dumps(new_rows, ensure_ascii=False), "updated_at": now},
                    }
                ],
            )

    def _execute_maintain_metadata_atomic(self, items: list[dict[str, Any]]) -> tuple[str, int]:
        now = utc_now_iso()
        fixed_books = 0
        with self.db.write() as wconn:
            m_changes: list[dict[str, Any]] = []
            for it in items:
                wid = it.get("work_id")
                if not wid:
                    continue
                locked = self.memory.get_human_locked_work_fields(wid)
                if "edition_spine" in locked:
                    continue
                v: dict[str, Any] = {}
                if it.get("clean_title") and "title" not in locked:
                    v["title"] = it["clean_title"]
                if it.get("clean_author") and "author" not in locked:
                    v["author"] = it["clean_author"]
                if it.get("fix_logline") and "logline" not in locked:
                    v["logline"] = it.get("clean_logline") or f"《{it.get('clean_title') or '馆藏作品'}》经图书数据馆员核定入档。"
                touched = False
                if v:
                    v["updated_at"] = now
                    m_changes.append({"table": "works", "op": "update", "pk": {"work_id": wid}, "values": v})
                    touched = True
                if it.get("fix_tags") and it.get("clean_tags") and "tags" not in locked:
                    old_rows = wconn.execute(
                        "SELECT value_id, source_layer, version_no FROM extension_values WHERE target_kind = 'work' AND target_id = ? AND ext_key = 'work.tags' ORDER BY version_no DESC",
                        (wid,),
                    ).fetchall()
                    if not any(r["source_layer"] == "human" for r in old_rows):
                        next_ver = (int(old_rows[0]["version_no"]) + 1) if old_rows else 1
                        for r in old_rows:
                            m_changes.append({"table": "extension_values", "op": "update", "pk": {"value_id": r["value_id"]}, "values": {"is_active": 0}})
                        m_changes.append(
                            {
                                "table": "extension_values",
                                "op": "insert",
                                "pk": {"value_id": new_id("extv")},
                                "values": {
                                    "ext_key": "work.tags",
                                    "target_kind": "work",
                                    "target_id": wid,
                                    "sub_key": "taxonomy",
                                    "time_slice": "all",
                                    "valid_from_chunk": 0,
                                    "version_no": next_ver,
                                    "is_active": 1,
                                    "origin_type": "inferred",
                                    "source_layer": "assistant",
                                    "payload_json": json.dumps(list(it["clean_tags"]), ensure_ascii=False),
                                    "quote_ids_json": "[]",
                                    "created_at": now,
                                },
                            }
                        )
                        touched = True
                if touched:
                    fixed_books += 1
            if not m_changes:
                return "", 0
            op_id = write_with_snapshot(
                wconn,
                actor="writer",
                action_type="maintain_metadata",
                summary=f"绿灯自治：批量梳理 {fixed_books} 本作品的导语、作者与分类标签",
                changes=m_changes,
            )
            return op_id, fixed_books

    def _execute_batch_merge_aliases_atomic(self, items: list[dict[str, Any]]) -> str:
        now = utc_now_iso()
        al_changes: list[dict[str, Any]] = []
        conn = self.db.read_conn()
        for it in items:
            c_eid = it.get("canonical_entity_id")
            d_eid = it.get("duplicate_entity_id")
            merged_al = list(it.get("merged_aliases") or [])
            if c_eid:
                al_changes.append(
                    {
                        "table": "entities",
                        "op": "update",
                        "pk": {"entity_id": c_eid},
                        "values": {"aliases_json": json.dumps(merged_al, ensure_ascii=False), "updated_at": now},
                    }
                )
            if d_eid and d_eid != c_eid:
                has_rel = conn.execute(
                    "SELECT 1 FROM relations WHERE from_entity_id = ? OR to_entity_id = ? LIMIT 1",
                    (d_eid, d_eid),
                ).fetchone()
                if not has_rel:
                    al_changes.append({"table": "entities", "op": "delete", "pk": {"entity_id": d_eid}})
        if not al_changes:
            return ""
        with self.db.write() as wconn:
            return write_with_snapshot(
                wconn,
                actor="classifier",
                action_type="merge_alias",
                summary=f"绿灯自治：合并 {len(items)} 组角色本名与外号分身",
                changes=al_changes,
            )

    def _execute_merge_editions_atomic(self, pairs: list[dict[str, Any]]) -> tuple[str, int]:
        now = utc_now_iso()
        conn = self.db.read_conn()
        changes: list[dict[str, Any]] = []
        merged_n = 0
        for dp in pairs:
            src_wid, dst_wid = dp.get("source_work_id"), dp.get("target_work_id")
            if not src_wid or not dst_wid or src_wid == dst_wid:
                continue
            if self.memory.get_human_locked_work_fields(src_wid) or self.memory.is_orphan_protected(src_wid) or self.memory.is_orphan_protected(dst_wid):
                continue
            src_ed = dp.get("source_edition_id")
            dst_ed = dp.get("target_edition_id")
            if not dst_ed:
                dw = conn.execute("SELECT active_edition_id FROM works WHERE work_id = ?", (dst_wid,)).fetchone()
                dst_ed = dw["active_edition_id"] if dw else ""
            if not src_ed:
                sw = conn.execute("SELECT active_edition_id FROM works WHERE work_id = ?", (src_wid,)).fetchone()
                src_ed = sw["active_edition_id"] if sw else ""
            if not src_ed or not dst_ed:
                continue
            changes.append(
                {
                    "table": "editions",
                    "op": "update",
                    "pk": {"edition_id": src_ed},
                    "values": {"work_id": dst_wid, "edition_role": "duplicate", "absorbed_into_id": dst_ed},
                }
            )
            changes.append({"table": "works", "op": "update", "pk": {"work_id": src_wid}, "values": {"deleted_at": now}})
            merged_n += 1
        if not changes:
            return "", 0
        with self.db.write() as wconn:
            op_id = write_with_snapshot(
                wconn,
                actor="classifier",
                action_type="consolidate_and_maintain",
                summary=f"绿灯自治：收纳 {merged_n} 对经馆员核实的同源副本进主书版本栈",
                changes=changes,
            )
            return op_id, merged_n

    # ==================== Step 5：空闲做梦记忆筛洗 + 计算健康分并签发《老板定时述职简报》 ====================

    def _node_publish_boss_report(self, state: ShiftWorkflowState) -> ShiftWorkflowState:
        with self.lease.duty_shift("steward"):
            state["active_role"] = "steward"

            # 若未整理梦境池已满阈值（默认 15 条），顺势在晚班结尾做一次梦筛洗白天流水！
            dream_dict: dict[str, Any] = {}
            if self.dreaming is not None:
                d_rep = self.dreaming.maybe_dream_on_idle(force=False)
                if d_rep is not None:
                    dream_dict = d_rep.to_dict()
            state["dream_summary"] = dream_dict

            prog = self.probes.compute_library_progress_and_tiers()
            tot = max(1, int(prog["total_works"]))
            smap = prog["stage_progress_map"]

            catalog_score = min(100, int((smap["split"]["done"] * 0.5 + smap["tag"]["done"] * 0.5) / tot * 100))
            red_cnt = len(state.get("red_dilemmas") or [])
            yellow_cnt = len(state.get("yellow_proposals") or [])
            order_score = max(50, 100 - red_cnt * 8 - yellow_cnt * 4)
            deep_done = smap["recap"]["done"] + smap["graph"]["done"] + smap["dossier"]["done"]
            deep_score = min(100, max(60, int(60 + (deep_done / (tot * 3)) * 40)))
            b_cnt = len(state.get("bottlenecks") or [])
            sys_score = max(55, 100 - b_cnt * 9)

            overall = int(round(catalog_score * 0.30 + order_score * 0.30 + deep_score * 0.20 + sys_score * 0.20))
            dims = {
                "编目整洁度": catalog_score,
                "家族与书架秩序": order_score,
                "重点书深加工度": deep_score,
                "系统与算力畅通度": sys_score,
            }

            healed_models = [AutoHealedRecord.model_validate(x) for x in (state.get("green_healed") or [])]
            from .schemas import BottleneckFeedbackItem, EmergentSchemeItem

            em_models = [EmergentSchemeItem.model_validate(x) for x in (state.get("emergent_schemes") or [])]
            bf_models = [BottleneckFeedbackItem.model_validate(x) for x in (state.get("bottlenecks") or [])]

            dream_tail = (
                f"，夜间做梦筛除 {dream_dict.get('discarded_noise_count', 0)} 条流水噪音并置顶 {dream_dict.get('pinned_golden_count', 0)} 条金句"
                if dream_dict.get("scanned_count")
                else ""
            )
            headline = (
                f"本次空闲轮班共巡检 {prog['total_works']} 部藏书：馆长与馆员已自动办妥 {len(healed_models)} 项绿灯杂活，"
                f"馆内多步查证纠偏 {len(state.get('counter_highlights') or [])} 宗，打包 {yellow_cnt} 项黄灯提案与 {red_cnt} 项红灯疑难等你拍板，"
                f"另涌现 {len(em_models)} 项优化献策、检出 {len(bf_models)} 处可解绑卡点{dream_tail}。"
            )

            report = BossPeriodicReport(
                report_id=new_id("rep"),
                created_at=utc_now_iso(),
                health_score=overall,
                health_dimensions=dims,
                tier_distribution=prog["tier_distribution"],
                stage_progress_map=smap,
                headline_plain=headline,
                green_auto_healed=healed_models,
                yellow_batch_proposals=list(state.get("yellow_proposals") or []),
                red_dilemma_decisions=list(state.get("red_dilemmas") or []),
                librarian_counter_highlights=list(state.get("counter_highlights") or []),
                emergent_schemes=em_models,
                bottleneck_feedbacks=bf_models,
                dream_summary=dream_dict,
            )
            self.mailbox.save_boss_report(report)
            self.events.emit(
                "steward.report_ready",
                {"report_id": report.report_id, "health_score": overall, "headline": headline},
            )
            if self.llm.is_live_online() and self.db.get_settings_dict().get("autopilot_enabled", True):
                try:
                    self.scheduler.enqueue_missing_stages()
                except Exception:
                    pass

            state["health_score"] = overall
            state["health_dimensions"] = dims
            state["report_id"] = report.report_id
            state["active_role"] = "idle"
            return state
