"""03_任务与调度.md：6 态 GPU 状态机、模型亲和波次(AC-25)、effects 去抖(AC-28)、等人冻结(AC-29)与 P0 抢占(AC-07)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import pathlib
import queue
import threading
import time
from typing import Any, Callable, Iterator

from ..art.comfy_client import ComfyArtClient
from ..paths import config_dir, load_config
from ..ids import new_id, sha256_text
from ..llm.driver import LLMTaskPreempted, LocalLLMDriver
from ..pipelines.dossier_art import DossierArtPipeline
from ..pipelines.recap_atoms import TwoTapRecapPipeline
from ..pipelines.work_summary import WorkSummaryPipeline
from ..pipelines.relations import RelationPipeline
from ..pipelines.tagging import run_micro_batch_tagging, run_work_tagging
from ..storage.blobs import BlobStore
from ..storage.db import Db, utc_now_iso
from ..storage.extensions import ExtensionManager


class ApprovalRequiredError(RuntimeError):
    """AC-13：整本书尚无任何已确认脉络片时拒绝排入下游 graph/dossier 任务."""


class EventHub:
    """线程安全单通道 SSE 广播中心（04 §9.9）."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue[tuple[str, dict[str, Any]]]] = []

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def emit(self, event_name: str, data: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait((event_name, data))
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait((event_name, data))
                except Exception:
                    pass


class TaskScheduler:
    def __init__(
        self,
        db: Db,
        blobs: BlobStore,
        exts: ExtensionManager,
        llm: LocalLLMDriver,
        comfy: ComfyArtClient,
        root_dir: pathlib.Path,
        events: EventHub | None = None,
    ) -> None:
        self.db = db
        self.blobs = blobs
        self.exts = exts
        self.llm = llm
        self.comfy = comfy
        self.root_dir = root_dir
        self.events = events or EventHub()

        self.recap_pipe = TwoTapRecapPipeline(db, blobs, exts, llm)
        self.rel_pipe = RelationPipeline(db)
        self.dossier_pipe = DossierArtPipeline(db, exts)

        self.gpu_state = "GPU_IDLE"
        self.paused = False
        self.foreground_voice_active = False
        self.vram_used_mb = 480
        self.vram_total_mb = 16384
        self.current_task_info: dict[str, Any] | None = None
        self.transition_history: list[str] = ["GPU_IDLE"]
        self.completed_task_ids: list[str] = []
        self._series_stage_blocked: set[tuple[str, str, str]] = set()
        self._series_finish_notified: set[str] = set()
        # 新书可以无限接收，模型精加工采用软背压，避免一次导入把对话和前台拖死。
        self.autopilot_backlog_soft_limit = 32

        self.assistant_hook: Callable[[], Any] | None = None
        self.inbox_watch_hook: Callable[[], Any] | None = None
        self.title_grouping_hook: Callable[[], Any] | None = None
        self.on_work_stage_completed_hook: Callable[[], Any] | None = None
        self.summary_pipe = WorkSummaryPipeline(db, llm, root_dir)

        self._p0_preempt_flag = threading.Event()
        self._p0_preempt_lock = threading.Lock()
        self._p0_preempt_owners: dict[int, int] = {}
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

    def is_background_worker_running(self) -> bool:
        return bool(self._worker_thread is not None and self._worker_thread.is_alive() and not self._stop_event.is_set())

    def start_background_worker(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(target=self._worker_loop, name="chuanshu-scheduler", daemon=True)
        self._worker_thread.start()

    def stop_background_worker(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._worker_thread:
            self._worker_thread.join(timeout=2.0)

    def _set_gpu_state(self, next_state: str, vram_mb: int | None = None) -> None:
        self.gpu_state = next_state
        if not self.transition_history or self.transition_history[-1] != next_state:
            self.transition_history.append(next_state)
        if vram_mb is not None:
            self.vram_used_mb = vram_mb
        self.events.emit(
            "gpu.state_changed",
            {
                "state": self.gpu_state,
                "active_model": self.llm.active_model,
                "vram_used_mb": self.vram_used_mb,
                "vram_total_mb": self.vram_total_mb,
            },
        )

    def _stage_model(self, stage_key: str) -> str | None:
        if stage_key == "raw":
            return None
        try:
            raw = load_config(self.root_dir, "models.json", {}, local_overlay=True)
            mapping = raw.get("stage_models", {}) if isinstance(raw, dict) else {}
            configured = mapping.get(stage_key)
            if configured:
                return str(configured)
        except (OSError, ValueError, TypeError):
            pass
        return self.llm.active_model

    def _recap_models(self) -> tuple[str, str]:
        resolve = getattr(self.llm, "resolve_route", None)
        if resolve is None:
            return self.llm.active_model, self.llm.active_model
        return (
            str(resolve("recap_tap1").get("model") or self.llm.active_model),
            str(resolve("atoms_tap2").get("model") or self.llm.active_model),
        )

    def enqueue_task(
        self,
        work_id: str,
        stage_key: str,
        chunk_idx: int | None = None,
        priority: int = 70,
        required_model: str | None = None,
        input_payload: dict[str, Any] | None = None,
        created_by: str = "user",
        auto_chain: bool = False,
        resume_checkpoint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """AC-13 审阅门禁 + AC-28 同 dedup_key 去抖合并 + 写入 effects 事务后触发.

        auto_chain=True 为受控测试/手动入队提供显式“完成后自动串联下游”开关（recap→graph→dossier）。
        """
        if stage_key == "art":
            raise ValueError("art_stage_frozen: 生图阶段已冻结，当前版本仅抽取角色外貌文字设定")
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (work_id,)).fetchone()
        if not w:
            raise KeyError(f"未找到作品: {work_id}")
        ed_id = w["active_edition_id"]

        # 脉络前统一总闸：flow-v2 管理的作品必须全部标签/作者/元数据与分组确认通过，才允许排 recap
        if stage_key == "recap":
            from ..pipelines.prerecap_gate import check_prerecap_readiness, format_blocker_message

            gate = check_prerecap_readiness(self.db, work_id=work_id)
            if not gate.get("ready"):
                raise ApprovalRequiredError(format_blocker_message(gate))

        # AC-13：graph / dossier 必须至少有 1 片已确认脉络
        if stage_key in ("graph", "dossier", "work_details", "synopsis"):
            app_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state = 'approved'",
                (ed_id,),
            ).fetchone()["c"]
            if int(app_cnt) == 0:
                raise ApprovalRequiredError("整本书尚无已确认的故事脉络片，请先在阅读页确认至少一片脉络")

        # 入库、整理关系图和角色档案不占用模型队列。
        resource = "cpu" if stage_key in ("raw", "graph", "dossier", "work_details") else "llm"

        if stage_key in ("tag", "recap"):
            reading = conn.execute(
                """SELECT 1 FROM reading_state WHERE work_id = ?
                   AND (last_chunk_idx > 0 OR last_chapter_idx > 0 OR chunk_scroll > 0 OR chapter_scroll > 0)""",
                (work_id,),
            ).fetchone()
            if (w["sort_pin"] or 0) > 0 or reading:
                priority = max(priority, min(98, priority + 20))
        req_model = (required_model or self._stage_model(stage_key)) if resource == "llm" else None
        if chunk_idx is not None:
            suffix = str(chunk_idx)
        elif input_payload:
            slot_s = str(input_payload.get("slot", "all"))
            ent_s = str(input_payload.get("entity_id") or "").strip()
            suffix = f"{slot_s}:{ent_s}" if ent_s else slot_s
        else:
            suffix = "all"
        dedup_key = f"{stage_key}:{ed_id or work_id}:{suffix}"
        queue_note = "已排队，等待处理"
        if resource == "llm" and not self.llm.is_live_online():
            queue_note = "模型未启动，任务已挂起，启动本地模型后继续"

        with self.db.write() as wconn:
            # 若人工点重跑某失败片，自动解除该片原失败任务的 waits_for_person 冻结
            if chunk_idx is not None and created_by == "user":
                wconn.execute(
                    """UPDATE tasks SET state = 'cancelled', waits_for_person = 0
                       WHERE work_id = ? AND stage_key = ? AND chunk_idx = ? AND state = 'failed'""",
                    (work_id, stage_key, int(chunk_idx)),
                )

            existing = wconn.execute(
                "SELECT task_id, state, input_json FROM tasks WHERE dedup_key = ? AND state IN ('queued','running')",
                (dedup_key,),
            ).fetchone()
            if existing:
                if created_by == "user" and existing["state"] == "queued":
                    payload = json.loads(existing["input_json"] or "{}")
                    payload.update(input_payload or {})
                    if auto_chain:
                        payload["_auto_chain"] = True
                    wconn.execute(
                        """UPDATE tasks SET created_by = 'user', priority = MAX(priority, ?),
                                  required_model = ?, input_json = ? WHERE task_id = ?""",
                        (priority, req_model, json.dumps(payload, ensure_ascii=False), existing["task_id"]),
                    )
                    self._wake_event.set()
                return {"task_id": existing["task_id"], "deduplicated": True}

            task_id = new_id("task")
            total_units = 1
            if stage_key == "recap" and chunk_idx is None:
                total_units = max(
                    1,
                    wconn.execute(
                        "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state IN ('pending','stale')",
                        (ed_id,),
                    ).fetchone()["c"],
                )
            stored_payload = dict(input_payload or {})
            if auto_chain:
                stored_payload["_auto_chain"] = True
            wconn.execute(
                """INSERT INTO tasks
                   (task_id, work_id, edition_id, stage_key, chunk_idx, resource, required_model, priority, state,
                    waits_for_person, dedup_key, progress_cur, progress_total, progress_note, input_json, created_by, created_at, checkpoint_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, 0, ?, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    work_id,
                    ed_id,
                    stage_key,
                    chunk_idx,
                    resource,
                    req_model,
                    int(priority),
                    dedup_key,
                    total_units,
                    queue_note,
                    json.dumps(stored_payload, ensure_ascii=False),
                    created_by,
                    utc_now_iso(),
                    json.dumps(resume_checkpoint or {}, ensure_ascii=False),
                ),
            )
            self.db.enqueue_effect(wconn, "dispatch_task", dedup_key, {"task_id": task_id})

        self.notify_queue_changed()
        return {"task_id": task_id, "deduplicated": False}

    def notify_queue_changed(self) -> None:
        """排队顺序或任务状态发生变化后唤醒调度线程，让新的优先级尽快生效."""
        self._wake_event.set()
        self.events.emit("task.queue_changed", {})

    def adjust_task_priority(self, task_id: str, priority: int) -> dict[str, Any]:
        pr = max(0, min(100, int(priority)))
        with self.db.write() as wconn:
            cur = wconn.execute(
                "UPDATE tasks SET priority = ? WHERE task_id = ? AND state IN ('queued','paused')",
                (pr, task_id),
            )
            if cur.rowcount == 0:
                return {"ok": False, "reason": "task_not_adjustable", "task_id": task_id}
        self.notify_queue_changed()
        return {"ok": True, "task_id": task_id, "priority": pr}

    def pause_task(self, task_id: str) -> dict[str, Any]:
        with self.db.write() as wconn:
            cur = wconn.execute("UPDATE tasks SET state = 'paused' WHERE task_id = ? AND state = 'queued'", (task_id,))
            if cur.rowcount == 0:
                return {"ok": False, "reason": "task_not_pausable", "task_id": task_id}
        self.notify_queue_changed()
        return {"ok": True, "task_id": task_id, "state": "paused"}

    def resume_task(self, task_id: str) -> dict[str, Any]:
        with self.db.write() as wconn:
            cur = wconn.execute("UPDATE tasks SET state = 'queued' WHERE task_id = ? AND state = 'paused'", (task_id,))
            if cur.rowcount == 0:
                return {"ok": False, "reason": "task_not_resumable", "task_id": task_id}
        self.notify_queue_changed()
        return {"ok": True, "task_id": task_id, "state": "queued"}

    def retry_failed_task(self, task_id: str, override_model: str | None = None) -> dict[str, Any]:
        """04 §7.4：人工点重试时解除原任务 waits_for_person=1 冻结并新建排队任务."""
        row = self.db.read_conn().execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            raise KeyError(f"未找到任务: {task_id}")
        with self.db.write() as conn:
            conn.execute(
                "UPDATE tasks SET state = 'cancelled', waits_for_person = 0 WHERE task_id = ?",
                (task_id,),
            )
        saved = json.loads(row["checkpoint_json"] or "{}")
        current = self.db.read_conn().execute("SELECT active_edition_id FROM works WHERE work_id = ?", (row["work_id"],)).fetchone()
        resume = saved if saved.get("batched_recap") and current and current["active_edition_id"] == row["edition_id"] and not override_model else None
        return self.enqueue_task(
            work_id=row["work_id"],
            stage_key=row["stage_key"],
            chunk_idx=row["chunk_idx"],
            priority=85,
            required_model=override_model or row["required_model"],
            input_payload=json.loads(row["input_json"] or "{}"),
            resume_checkpoint=resume,
        )

    def enqueue_missing_stages(self, work_id: str | None = None, stage_keys: list[str] | None = None) -> dict[str, Any]:
        """08 §3.2 & AC-29：补排缺失阶段（tag/recap/graph/dossier），自动跳过 waits_for_person=1 的等人冻结项."""
        conn = self.db.read_conn()
        works = (
            conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (work_id,)).fetchall()
            if work_id
            else conn.execute("SELECT * FROM works WHERE deleted_at IS NULL AND is_hidden = 0").fetchall()
        )
        enqueued: list[str] = []
        skipped_waiting = 0
        deferred = 0
        requested_stages = {str(x).strip() for x in (stage_keys or []) if str(x).strip()}
        tag_only = requested_stages == {"tag"}
        max_llm = self.autopilot_backlog_soft_limit if tag_only else None

        for w in works:
            wid = w["work_id"]
            frozen = conn.execute(
                "SELECT COUNT(*) AS c FROM tasks WHERE work_id = ? AND waits_for_person = 1 AND state IN ('failed','awaiting_approval')",
                (wid,),
            ).fetchone()["c"]
            if int(frozen) > 0:
                skipped_waiting += int(frozen)
                continue

            if tag_only:
                if max_llm is not None:
                    active_llm = conn.execute(
                        "SELECT COUNT(*) AS c FROM tasks WHERE resource = 'llm' AND state IN ('queued','running','paused')"
                    ).fetchone()["c"]
                    if int(active_llm) >= max_llm:
                        deferred += 1
                        continue
                has_tags = conn.execute(
                "SELECT COUNT(*) AS c FROM extension_values WHERE target_kind = 'work' AND target_id = ? AND ext_key = 'work.tags' AND sub_key = 'taxonomy' AND is_active = 1",
                (wid,),
            ).fetchone()["c"]
                if int(has_tags) == 0:
                    r_tag = self.enqueue_task(wid, "tag", priority=65, created_by="steward")
                    if not r_tag.get("deduplicated"):
                        enqueued.append(r_tag["task_id"])
                continue

            # 2. 基础标签始终先补齐，普通全量补缺模式不能漏掉 tag 阶段。
            has_tags = conn.execute(
                "SELECT 1 FROM extension_values WHERE target_kind='work' AND target_id=? AND ext_key='work.tags' AND sub_key='taxonomy' AND is_active=1 LIMIT 1",
                (wid,),
            ).fetchone()
            if not has_tags:
                r_tag = self.enqueue_task(wid, "tag", priority=65, created_by="steward")
                if not r_tag.get("deduplicated"):
                    enqueued.append(r_tag["task_id"])
                continue

            # 3. 有 pending 切片则排 recap
            unapproved = conn.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state IN ('pending','stale')",
                (w["active_edition_id"],),
            ).fetchone()["c"]
            if int(unapproved) > 0:
                r = self.enqueue_task(wid, "recap", created_by="steward")
                if not r.get("deduplicated"):
                    enqueued.append(r["task_id"])
                continue

            # 4. 已有确认片但缺关系图或人物档案则补排 graph / dossier（若当前版本已跑过完成则不再死循环重排）
            ed_id = w["active_edition_id"]
            approved_row = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(MAX(updated_at), '') AS latest_app FROM chunks WHERE edition_id = ? AND recap_state = 'approved'",
                (ed_id,),
            ).fetchone()
            approved_cnt = int(approved_row["c"] or 0)
            latest_app_ts = str(approved_row["latest_app"] or "")
            if approved_cnt > 0:
                rel_cnt = conn.execute("SELECT COUNT(*) AS c FROM relations WHERE work_id = ?", (wid,)).fetchone()["c"]
                graph_done = conn.execute(
                    "SELECT 1 FROM tasks WHERE edition_id = ? AND stage_key = 'graph' AND state = 'completed' AND COALESCE(finished_at, '') >= ? LIMIT 1",
                    (ed_id, latest_app_ts),
                ).fetchone()
                if int(rel_cnt) == 0 and not graph_done:
                    r_g = self.enqueue_task(wid, "graph", created_by="steward")
                    if not r_g.get("deduplicated"):
                        enqueued.append(r_g["task_id"])

                ent_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM entities WHERE work_id = ? AND entity_type = 'character'",
                    (wid,),
                ).fetchone()["c"]
                has_dossier = conn.execute(
                    """SELECT COUNT(*) AS c FROM extension_values ev
                       JOIN entities en ON en.entity_id = ev.target_id
                       WHERE en.work_id = ? AND ev.target_kind = 'entity' AND ev.ext_key = 'entity.dossier' AND ev.is_active = 1""",
                    (wid,),
                ).fetchone()["c"]
                dossier_done = conn.execute(
                    "SELECT 1 FROM tasks WHERE edition_id = ? AND stage_key = 'dossier' AND state = 'completed' AND COALESCE(finished_at, '') >= ? LIMIT 1",
                    (ed_id, latest_app_ts),
                ).fetchone()
                if (int(ent_cnt) == 0 or int(has_dossier) == 0) and not dossier_done:
                    r_d = self.enqueue_task(wid, "dossier", priority=60, created_by="steward")
                    if not r_d.get("deduplicated"):
                        enqueued.append(r_d["task_id"])

        return {"enqueued_task_ids": enqueued, "skipped_waiting_for_person": skipped_waiting, "deferred_by_backpressure": deferred}

    def enqueue_series_maintenance(self, series_ids: list[str]) -> int:
        """登记待维护书系。默认每次只激活一个书系，队列写入 settings 便于重启后继续。"""
        clean = [str(x).strip() for x in series_ids if str(x).strip()]
        if not clean:
            return 0
        settings = self.db.get_settings_dict()
        pending = [str(x) for x in (settings.get("autopilot_pending_series_ids") or []) if str(x)]
        active = str(settings.get("autopilot_active_series_id") or "")
        changed = False
        for sid in clean:
            if sid != active and sid not in pending:
                pending.append(sid)
                changed = True
        if changed:
            self.db.update_settings({"autopilot_pending_series_ids": pending})
        self._wake_event.set()
        return len(pending)

    def _work_needs_stage_wave(self, work_id: str, edition_id: str | None, stage: str) -> bool:
        conn = self.db.read_conn()
        if conn.execute("SELECT 1 FROM tasks WHERE work_id=? AND state IN ('queued','running','paused') LIMIT 1", (work_id,)).fetchone():
            return False
        if stage == "tag":
            return conn.execute("SELECT 1 FROM extension_values WHERE target_kind='work' AND target_id=? AND ext_key='work.tags' AND sub_key='taxonomy' AND is_active=1 LIMIT 1", (work_id,)).fetchone() is None
        if stage == "recap":
            return bool(edition_id and conn.execute("SELECT 1 FROM chunks WHERE edition_id=? AND recap_state IN ('pending','stale') LIMIT 1", (edition_id,)).fetchone())
        if stage == "graph":
            if not edition_id or not conn.execute("SELECT 1 FROM chunks WHERE edition_id=? AND recap_state='approved' LIMIT 1", (edition_id,)).fetchone():
                return False
            return conn.execute("SELECT 1 FROM tasks WHERE work_id=? AND stage_key='graph' AND state='completed' LIMIT 1", (work_id,)).fetchone() is None
        if stage == "dossier":
            if not edition_id or not conn.execute("SELECT 1 FROM chunks WHERE edition_id=? AND recap_state='approved' LIMIT 1", (edition_id,)).fetchone():
                return False
            return conn.execute("SELECT 1 FROM tasks WHERE work_id=? AND stage_key='dossier' AND state='completed' LIMIT 1", (work_id,)).fetchone() is None
        return False

    def _series_inflight_task_count(self, series_id: str) -> int:
        if not series_id:
            return 0
        row = self.db.read_conn().execute(
            """SELECT COUNT(*) AS c FROM tasks t
               JOIN works w ON w.work_id = t.work_id
               WHERE w.series_id = ? AND t.state IN ('queued', 'running', 'paused')""",
            (series_id,),
        ).fetchone()
        return int(row["c"] or 0)

    def _has_waiting_series_ready(self, active_sid: str) -> bool:
        """除当前书系外，是否已有其他书系的排队任务在等轮转（用于解除冷却避免假死）."""
        if active_sid:
            row = self.db.read_conn().execute(
                """SELECT COUNT(*) AS c FROM tasks t
                   JOIN works w ON w.work_id = t.work_id
                   WHERE t.state IN ('queued', 'running', 'paused')
                     AND t.resource = 'llm' AND w.series_id != ?""",
                (active_sid,),
            ).fetchone()
        else:
            row = self.db.read_conn().execute(
                """SELECT COUNT(*) AS c FROM tasks t
                   WHERE t.state IN ('queued', 'running', 'paused') AND t.resource = 'llm'"""
            ).fetchone()
        return int(row["c"] or 0) > 0

    def register_series_for_maintenance(
        self,
        series_ids: list[str],
        *,
        prioritize: bool = False,
    ) -> dict[str, Any]:
        """把已入库书系加入整组加工队列；prioritize=True 为轨道A焦点书系直通道（立刻抢占空闲槽位）."""
        requested = list(dict.fromkeys(str(s) for s in (series_ids or []) if str(s).strip()))
        settings = self.db.get_settings_dict()
        active = str(settings.get("autopilot_active_series_id") or "")
        if not requested:
            return {"registered": [], "active_series_id": active, "pending_series_ids": settings.get("autopilot_pending_series_ids") or []}
        conn = self.db.read_conn()
        placeholders = ",".join("?" for _ in requested)
        rows = conn.execute(
            f"""SELECT s.series_id, s.created_at,
                       SUM(CASE WHEN w.group_status NOT IN ('waiting_base','needs_review') THEN 1 ELSE 0 END) AS ready_count
                FROM series s JOIN works w ON w.series_id = s.series_id
                WHERE s.series_id IN ({placeholders}) AND w.deleted_at IS NULL AND COALESCE(w.is_hidden, 0) = 0
                GROUP BY s.series_id, s.created_at""",
            requested,
        ).fetchall()
        valid = [str(r["series_id"]) for r in rows if int(r["ready_count"] or 0) > 0]
        if not prioritize:
            by_id = {str(r["series_id"]): r for r in rows}
            valid.sort(key=lambda sid: (-int(by_id[sid]["ready_count"] or 0), str(by_id[sid]["created_at"] or ""), sid))
        pending = [str(x) for x in (settings.get("autopilot_pending_series_ids") or []) if str(x)]
        old_active = active
        queue = [x for x in pending if x not in valid and x != active]
        priority_ids = [str(x) for x in (settings.get("autopilot_priority_series_ids") or []) if str(x)]
        if prioritize:
            # 轨道A：手动确认编组/优先梳理的书系立刻成为焦点，按 series_order 一口气跑完正传/前传/番外。
            for sid in valid:
                if sid not in priority_ids:
                    priority_ids.append(sid)
            if valid:
                active = valid[0]
                self._series_finish_notified.discard(active)
                rest = valid[1:]
                if old_active and old_active != active and old_active not in rest and old_active not in queue:
                    queue.insert(0, old_active)
                queue = [*rest, *queue]
            else:
                queue = [*valid, *queue]
        else:
            queue = [*queue, *valid]
        queue = list(dict.fromkeys(x for x in queue if x != active))
        if not active and queue:
            active = queue.pop(0)
            self._series_finish_notified.discard(active)
        # 清掉已完工/不存在的优先书系
        self.db.update_settings(
            {
                "autopilot_active_series_id": active,
                "autopilot_pending_series_ids": queue,
                "autopilot_priority_series_ids": list(dict.fromkeys(priority_ids)),
                "autopilot_series_stage": str(settings.get("autopilot_series_stage") or "tag") if active == str(settings.get("autopilot_active_series_id") or "") else "tag",
                "autopilot_series_cooldown_until": 0,
            }
        )
        self._wake_event.set()
        self.events.emit("series.queue_changed", {"active_series_id": active, "pending_series_ids": queue, "registered": valid, "prioritized": prioritize})
        return {"registered": valid, "active_series_id": active, "pending_series_ids": queue, "prioritized": prioritize}

    def _series_block_resolved(self, work_id: str, edition_id: str | None, stage: str) -> bool:
        if stage == "recap":
            from ..pipelines.prerecap_gate import check_prerecap_readiness

            return bool(check_prerecap_readiness(self.db, work_id=work_id).get("ready"))
        if stage in ("graph", "dossier"):
            if not edition_id:
                return False
            return self.db.read_conn().execute(
                "SELECT 1 FROM chunks WHERE edition_id = ? AND recap_state = 'approved' LIMIT 1",
                (edition_id,),
            ).fetchone() is not None
        return True

    def _series_incomplete_works(self, conn: Any, series_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM works WHERE series_id = ? AND deleted_at IS NULL AND COALESCE(is_hidden, 0) = 0 ORDER BY series_order, created_at",
            (series_id,),
        ).fetchall()
        incomplete: list[dict[str, Any]] = []
        for work in rows:
            wid = str(work["work_id"])
            reasons: list[str] = []
            if str(work["group_status"] or "") in ("needs_review", "waiting_base"):
                reasons.append(str(work["group_status"]))
            ed_id = str(work["active_edition_id"] or "")
            if self._work_needs_stage_wave(wid, ed_id or None, "tag"):
                reasons.append("tag_incomplete")
            chunks = int(conn.execute("SELECT COUNT(*) c FROM chunks WHERE edition_id = ?", (ed_id,)).fetchone()["c"]) if ed_id else 0
            if not chunks:
                reasons.append("chunks_missing")
            else:
                pending = int(conn.execute("SELECT COUNT(*) c FROM chunks WHERE edition_id = ? AND recap_state != 'approved'", (ed_id,)).fetchone()["c"])
                approved = int(conn.execute("SELECT COUNT(*) c FROM chunks WHERE edition_id = ? AND recap_state = 'approved'", (ed_id,)).fetchone()["c"])
                if pending:
                    reasons.append("recap_pending")
                if not approved:
                    reasons.append("recap_review_required")
                else:
                    for stage in ("graph", "dossier"):
                        if self._work_needs_stage_wave(wid, ed_id, stage):
                            reasons.append(f"{stage}_incomplete")
            if reasons:
                incomplete.append({"work_id": wid, "title": str(work["title"] or ""), "reasons": list(dict.fromkeys(reasons))})
        return incomplete

    def _finish_series_rotation(self, conn: Any, series_id: str, reason: str) -> None:
        if not series_id or series_id in self._series_finish_notified:
            return
        try:
            # 使用调用方已打开的写连接清理焦点书系，避免在事务内嵌套开写连接
            row = conn.execute("SELECT value_json FROM settings WHERE key = 'autopilot_priority_series_ids'").fetchone()
            if row is not None:
                current = json.loads(row["value_json"] or "[]")
                pids = [str(x) for x in current if str(x) and str(x) != series_id]
                if len(pids) != len(current):
                    conn.execute(
                        "INSERT OR REPLACE INTO settings(key, value_json, updated_at) VALUES ('autopilot_priority_series_ids', ?, ?)",
                        (json.dumps(pids, ensure_ascii=False), utc_now_iso()),
                    )
        except Exception:
            pass
        incomplete = self._series_incomplete_works(conn, series_id)
        now = utc_now_iso()
        if not incomplete:
            conn.execute(
                """UPDATE alerts SET state = 'handled', resolved_at = ?
                   WHERE category = 'series_incomplete' AND state = 'open'
                     AND work_id IN (SELECT work_id FROM works WHERE series_id = ?)""",
                (now, series_id),
            )
        for item in incomplete:
            existing = conn.execute(
                "SELECT 1 FROM alerts WHERE work_id = ? AND category = 'series_incomplete' AND state = 'open'",
                (item["work_id"],),
            ).fetchone()
            if not existing:
                conn.execute(
                    """INSERT INTO alerts(alert_id, level, category, work_id, title, detail, state, created_at)
                       VALUES (?, 'warning', 'series_incomplete', ?, ?, ?, 'open', ?)""",
                    (
                        new_id("alert"),
                        item["work_id"],
                        f"书系待处理：{item['title']}",
                        f"书系轮转时已继续处理其它作品；本书暂未跑透：{', '.join(item['reasons'])}",
                        now,
                    ),
                )
        self._series_finish_notified.add(series_id)
        self.events.emit(
            "series.maintenance_completed",
            {"series_id": series_id, "complete": not incomplete, "reason": reason, "incomplete_works": incomplete},
        )

    def dispatch_series_maintenance(self) -> int:
        """书系阶段波次维护：同一书系按阶段推进，当前书系无在途任务时自动轮转到下一书系。

        注意：不能再用“全队列无 llm 任务”作为推进前提，否则某书系完工、
        其他书系仍有排队任务时会永久卡死；只检查当前书系自身是否还有在途任务。
        """
        settings = self.db.get_settings_dict()
        if self.paused or not settings.get("autopilot_enabled", True) or not settings.get("autopilot_series_mode", True):
            return 0
        if not self.llm.is_live_online():
            return 0

        stages = ["tag", "recap", "graph", "dossier"]
        cooldown_sec = max(0, int(settings.get("autopilot_series_cooldown_sec") or 0))
        active_sid = str(settings.get("autopilot_active_series_id") or "")
        pending = [str(x) for x in (settings.get("autopilot_pending_series_ids") or []) if str(x)]
        if not active_sid and not pending:
            legacy = self.db.read_conn().execute(
                """SELECT w.series_id FROM tasks t JOIN works w ON w.work_id=t.work_id
                   WHERE t.resource='llm' AND t.state IN ('queued','paused')
                     AND t.created_by IN ('autopilot','autopilot_wave') AND w.series_id IS NOT NULL
                   GROUP BY w.series_id ORDER BY MIN(t.created_at)"""
            ).fetchall()
            pending = [str(r["series_id"]) for r in legacy if r["series_id"]]

        enqueued_total = 0
        now = time.time()
        for _ in range(len(stages) + len(pending) + 4):
            if not active_sid and not pending:
                break
            settings = self.db.get_settings_dict()
            if not active_sid and now < float(settings.get("autopilot_series_cooldown_until") or 0):
                if not self._has_waiting_series_ready(active_sid):
                    return enqueued_total
                self.db.update_settings({"autopilot_series_cooldown_until": 0})
                settings = self.db.get_settings_dict()
            if not active_sid:
                active_sid = pending.pop(0)
                self._series_finish_notified.discard(active_sid)
                self.db.update_settings(
                    {
                        "autopilot_active_series_id": active_sid,
                        "autopilot_pending_series_ids": pending,
                        "autopilot_series_stage": "tag",
                    }
                )
                self.events.emit("series.queue_changed", {"active_series_id": active_sid, "pending_series_ids": pending})
                settings = self.db.get_settings_dict()

            stage = str(settings.get("autopilot_series_stage") or "tag")
            if stage not in stages:
                # 历史阶段（例如已冻结的 art）已不在文字流水线阶段链中：直接视为该阶段收尾并轮转。
                with self.db.write() as wconn:
                    self._finish_series_rotation(wconn, active_sid, "stage_wave_finished")
                self._series_stage_blocked = {x for x in self._series_stage_blocked if x[0] != active_sid}
                pending = [str(x) for x in (self.db.get_settings_dict().get("autopilot_pending_series_ids") or []) if str(x)]
                self.db.update_settings(
                    {"autopilot_active_series_id": "", "autopilot_series_stage": "tag", "autopilot_series_cooldown_until": now + cooldown_sec}
                )
                self.events.emit("series.queue_changed", {"active_series_id": "", "pending_series_ids": pending})
                active_sid = ""
                if not pending:
                    return enqueued_total
                continue
            if self._series_inflight_task_count(active_sid) > 0:
                return enqueued_total

            conn = self.db.read_conn()
            works = conn.execute(
                """SELECT work_id,active_edition_id FROM works
                   WHERE series_id=? AND deleted_at IS NULL AND is_hidden=0
                   ORDER BY series_order ASC,
                            CASE WHEN work_kind='prequel' THEN 0 WHEN work_kind='main' THEN 1 WHEN work_kind='extra' THEN 2 WHEN work_kind='sequel' THEN 3 ELSE 4 END,
                            created_at ASC""",
                (active_sid,),
            ).fetchall()

            if works and stage in ("graph", "dossier"):
                eligible = [
                    w
                    for w in works
                    if w["active_edition_id"]
                    and conn.execute(
                        "SELECT 1 FROM chunks WHERE edition_id=? AND recap_state='approved' LIMIT 1",
                        (w["active_edition_id"],),
                    ).fetchone()
                ]
                if not eligible:
                    # 当前书系没有已确认脉络：只结束该系列，并逐书提醒，不阻塞其他书系。
                    with self.db.write() as wconn:
                        self._finish_series_rotation(wconn, active_sid, "no_approved_recap")
                    self._series_stage_blocked = {x for x in self._series_stage_blocked if x[0] != active_sid}
                    pending = [str(x) for x in (self.db.get_settings_dict().get("autopilot_pending_series_ids") or []) if str(x)]
                    self.db.update_settings(
                        {"autopilot_active_series_id": "", "autopilot_series_stage": "tag", "autopilot_series_cooldown_until": now + cooldown_sec}
                    )
                    self.events.emit("series.queue_changed", {"active_series_id": "", "pending_series_ids": pending})
                    active_sid = ""
                    if not pending:
                        return enqueued_total
                    continue

            candidates = []
            for work in works:
                block_key = (active_sid, str(work["work_id"]), stage)
                if block_key in self._series_stage_blocked:
                    if self._series_block_resolved(str(work["work_id"]), work["active_edition_id"], stage):
                        self._series_stage_blocked.discard(block_key)
                    else:
                        continue
                if self._work_needs_stage_wave(work["work_id"], work["active_edition_id"], stage):
                    candidates.append(work)
            if not candidates:
                idx = stages.index(stage)
                if idx + 1 < len(stages):
                    next_stage = stages[idx + 1]
                    self.db.update_settings({"autopilot_series_stage": next_stage})
                    continue
                if (settings.get("stage_switches") or {}).get("recap", True):
                    for work in works:
                        self._maybe_generate_synopsis(work["work_id"], work["active_edition_id"])
                with self.db.write() as wconn:
                    self._finish_series_rotation(wconn, active_sid, "stage_wave_finished")
                self._series_stage_blocked = {x for x in self._series_stage_blocked if x[0] != active_sid}
                pending = [str(x) for x in (self.db.get_settings_dict().get("autopilot_pending_series_ids") or []) if str(x)]
                self.db.update_settings(
                    {"autopilot_active_series_id": "", "autopilot_series_stage": "tag", "autopilot_series_cooldown_until": now + cooldown_sec}
                )
                self.events.emit("series.queue_changed", {"active_series_id": "", "pending_series_ids": pending})
                active_sid = ""
                if not pending:
                    return enqueued_total
                continue

            if stage in ("graph", "dossier"):
                # 直接更新人物关系和角色档案，完成后写入任务记录。
                for work in candidates[:20]:
                    try:
                        self.update_work_after_recap(str(work["work_id"]))
                    except Exception:
                        pass
                return enqueued_total

            priority_ids = [str(x) for x in (settings.get("autopilot_priority_series_ids") or []) if str(x)]
            task_priority = 88 if active_sid in priority_ids else 70
            batch_size = max(
                25 if active_sid in priority_ids else 1,
                min(25 if active_sid in priority_ids else 20, int(settings.get("autopilot_series_batch_size") or 8)),
            )
            blocked_new = False
            for work in candidates[:batch_size]:
                kwargs = {"work_id": work["work_id"], "stage_key": stage, "priority": task_priority, "created_by": "autopilot"}
                try:
                    result = self.enqueue_task(**kwargs)
                except ApprovalRequiredError as exc:
                    blocked_new = True
                    self._series_stage_blocked.add((active_sid, str(work["work_id"]), stage))
                    with self.db.write() as wconn:
                        title_row = wconn.execute("SELECT title FROM works WHERE work_id = ?", (work["work_id"],)).fetchone()
                        existing = wconn.execute(
                            "SELECT 1 FROM alerts WHERE work_id = ? AND category = 'series_work_blocked' AND state = 'open'",
                            (work["work_id"],),
                        ).fetchone()
                        if not existing:
                            wconn.execute(
                                """INSERT INTO alerts(alert_id, level, category, work_id, title, detail, state, created_at)
                                   VALUES (?, 'warning', 'series_work_blocked', ?, ?, ?, 'open', ?)""",
                                (new_id("alert"), work["work_id"], f"单书暂缓：{title_row['title'] if title_row else work['work_id']}", str(exc), utc_now_iso()),
                            )
                    self.events.emit("series.work_blocked", {"series_id": active_sid, "work_id": work["work_id"], "stage": stage, "reason": str(exc)})
                    continue
                if not result.get("deduplicated"):
                    enqueued_total += 1
            if blocked_new and enqueued_total == 0:
                continue
            return enqueued_total
        return enqueued_total

    def dispatch_autopilot_backlog(self) -> int:
        """兼容旧调用点，统一转到书系级维护器（轨道A）；无焦点书系时由后台驻留波次道（轨道B）接手。"""
        return self.dispatch_series_maintenance()

    def update_work_after_recap(self, work_id: str, edition_id: str | None = None) -> dict[str, Any]:
        """故事脉络确认后，用本地规则更新人物关系、角色档案和分卷摘要。"""
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (work_id,)).fetchone()
        if not w:
            return {"ok": False, "error": "work_not_found"}
        ed_id = edition_id or str(w["active_edition_id"] or "")
        if not ed_id:
            return {"ok": False, "error": "no_edition"}
        if ed_id != w["active_edition_id"]:
            return {"ok": False, "error": "edition_changed"}
        approved = conn.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state = 'approved'",
            (ed_id,),
        ).fetchone()["c"]
        if int(approved or 0) <= 0:
            return {"ok": False, "error": "recap_not_approved"}
        out: dict[str, Any] = {"ok": True, "work_id": work_id, "edition_id": ed_id, "graph": {}, "dossier": {}, "products": {}}
        errors: dict[str, str] = {}
        switches = self.db.get_settings_dict().get("stage_switches") or {}
        ran = set()
        try:
            if switches.get("graph", True):
                ran.add("graph")
                out["graph"] = self.rel_pipe.build_graph_from_approved_atoms(work_id)
                self.rel_pipe.apply_safe_fixes(work_id)
        except Exception as exc:
            errors["graph"] = f"{type(exc).__name__}: {exc}"
        try:
            if switches.get("dossier", True):
                ran.add("dossier")
                out["dossier"] = self.dossier_pipe.build_dossiers_and_visual_specs(work_id)
        except Exception as exc:
            errors["dossier"] = f"{type(exc).__name__}: {exc}"
        try:
            from ..pipelines.text_products import update_text_products

            out["products"] = update_text_products(self.db, work_id)
        except Exception as exc:
            errors["products"] = f"{type(exc).__name__}: {exc}"
        now = utc_now_iso()
        with self.db.write() as wconn:
            for stage_key, result_key in (("graph", "graph"), ("dossier", "dossier")):
                if stage_key not in ran or stage_key in errors:
                    continue
                row = wconn.execute(
                    "SELECT task_id FROM tasks WHERE work_id = ? AND edition_id = ? AND stage_key = ? AND state = 'completed' LIMIT 1",
                    (work_id, ed_id, stage_key),
                ).fetchone()
                res_json = json.dumps(out.get(result_key) or {}, ensure_ascii=False)
                if row:
                    wconn.execute("UPDATE tasks SET result_json = ?, finished_at = ? WHERE task_id = ?", (res_json, now, row["task_id"]))
                else:
                    wconn.execute(
                        """INSERT INTO tasks
                           (task_id, work_id, edition_id, stage_key, chunk_idx, resource, priority, state, waits_for_person,
                            dedup_key, result_json, progress_cur, progress_total, progress_note, created_by, created_at, started_at, finished_at)
                           VALUES (?, ?, ?, ?, NULL, 'cpu', 80, 'completed', 0, ?, ?, 1, 1, '作品资料已更新', 'pipeline', ?, ?, ?)""",
                        (
                            new_id("task"),
                            work_id,
                            ed_id,
                            stage_key,
                            f"{stage_key}:{ed_id}:instant:{new_id('d')[:6]}",
                            res_json,
                            now,
                            now,
                            now,
                        ),
                    )
        for stage_key in sorted(ran):
            self.events.emit(
                "work.stage_changed",
                {"work_id": work_id, "stage": stage_key, "status": "failed" if stage_key in errors else "completed"},
            )
        if errors:
            out["ok"] = False
            out["errors"] = errors
        return out

    def _mark_needs_attention(self, work_id: str, reason: str) -> None:
        """单本书摘要质量分低于阈值：只标 needs_attention + 发提醒，绝不阻断波次里其余作品."""
        now = utc_now_iso()
        try:
            with self.db.write() as conn:
                conn.execute(
                    "UPDATE works SET needs_attention = 1, attention_reason = ?, updated_at = ? WHERE work_id = ?",
                    (str(reason)[:300], now, work_id),
                )
                existing = conn.execute(
                    "SELECT 1 FROM alerts WHERE work_id = ? AND category = 'needs_attention' AND state = 'open'",
                    (work_id,),
                ).fetchone()
                if not existing:
                    title_row = conn.execute("SELECT title FROM works WHERE work_id = ?", (work_id,)).fetchone()
                    conn.execute(
                        """INSERT INTO alerts(alert_id, level, category, work_id, title, detail, state, created_at)
                           VALUES (?, 'warning', 'needs_attention', ?, ?, ?, 'open', ?)""",
                        (
                            new_id("alert"),
                            work_id,
                            f"摘要需复查：{(title_row['title'] if title_row else work_id)}",
                            str(reason)[:400],
                            now,
                        ),
                    )
        except Exception:
            pass
        self.events.emit("work.needs_attention", {"work_id": work_id, "reason": str(reason)[:300]})

    def _wave_pending_works(self, wave_ids: list[str]) -> tuple[list[str], list[str]]:
        """返回 (tag_missing, recap_pending) 两组 work_id；failed 状态只标提醒不阻塞波次."""
        conn = self.db.read_conn()
        tag_missing: list[str] = []
        recap_pending: list[str] = []
        for wid in wave_ids:
            w = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (wid,)).fetchone()
            if not w or not w["active_edition_id"]:
                continue
            has_tag = conn.execute(
                "SELECT 1 FROM extension_values WHERE target_kind='work' AND target_id=? AND ext_key='work.tags' AND sub_key='taxonomy' AND is_active=1 LIMIT 1",
                (wid,),
            ).fetchone()
            if not has_tag:
                tag_missing.append(wid)
            else:
                ed_id = str(w["active_edition_id"])
                pending = int(conn.execute(
                    "SELECT COUNT(*) c FROM chunks WHERE edition_id = ? AND recap_state IN ('pending','stale')",
                    (ed_id,),
                ).fetchone()["c"] or 0)
                failed = int(conn.execute(
                    "SELECT COUNT(*) c FROM chunks WHERE edition_id = ? AND recap_state = 'failed'",
                    (ed_id,),
                ).fetchone()["c"] or 0)
                if failed > 0:
                    self._mark_needs_attention(wid, f"有 {failed} 片摘要生成失败，已跳过不阻断当前波次")
                if pending > 0:
                    recap_pending.append(wid)
        return tag_missing, recap_pending

    def dispatch_gpu_wave(self) -> int:
        """后台批量处理：每次攒齐 25 本就绪作品，先 qwen4_35b 打标/宇宙判定，再一次切 gemma12b 跑脉络+总纲."""
        settings = self.db.get_settings_dict()
        if self.paused or not settings.get("autopilot_enabled", True):
            return 0
        if not self.llm.is_live_online():
            return 0
        # 当前书系优先：存在焦点/手动插队书系或任意书系排队时，不开波次
        active_sid = str(settings.get("autopilot_active_series_id") or "")
        pending_sids = [str(x) for x in (settings.get("autopilot_pending_series_ids") or []) if str(x)]
        priority_sids = [str(x) for x in (settings.get("autopilot_priority_series_ids") or []) if str(x)]
        if active_sid or pending_sids or priority_sids:
            return 0
        conn = self.db.read_conn()
        state = settings.get("gpu_wave_state") if isinstance(settings.get("gpu_wave_state"), dict) else {}
        now = utc_now_iso()
        enqueued = 0

        if not state or not state.get("work_ids"):
            wave_size = max(1, min(50, int(settings.get("gpu_wave_size") or 25)))
            rows = conn.execute(
                """SELECT w.work_id, w.active_edition_id FROM works w
                   WHERE w.deleted_at IS NULL AND COALESCE(w.is_hidden, 0) = 0
                     AND w.group_status NOT IN ('waiting_base','needs_review')
                     AND w.active_edition_id IS NOT NULL
                   ORDER BY w.created_at ASC"""
            ).fetchall()
            ready: list[str] = []
            for r in rows:
                wid = str(r["work_id"])
                ed_id = str(r["active_edition_id"] or "")
                has_tag = conn.execute(
                    "SELECT 1 FROM extension_values WHERE target_kind='work' AND target_id=? AND ext_key='work.tags' AND sub_key='taxonomy' AND is_active=1 LIMIT 1",
                    (wid,),
                ).fetchone()
                pending = int(conn.execute(
                    "SELECT COUNT(*) c FROM chunks WHERE edition_id = ? AND recap_state IN ('pending','stale')",
                    (ed_id,),
                ).fetchone()["c"] or 0)
                if not has_tag or pending > 0:
                    ready.append(wid)
                if len(ready) >= wave_size:
                    break
            if not ready:
                return 0
            state = {"wave_id": new_id("wave"), "work_ids": ready, "phase": "tag", "created_at": now, "size": len(ready)}
            self.db.update_settings({"gpu_wave_state": state})
            self.events.emit("gpu.wave_started", {"wave_id": state["wave_id"], "size": len(ready), "work_ids": ready})
            settings = self.db.get_settings_dict()

        wave_ids = [str(x) for x in state.get("work_ids") or []]
        phase = str(state.get("phase") or "tag")
        models_cfg = settings.get("gpu_wave_phase_model") or {}
        cfg_models_file = config_dir(self.root_dir) / "models.json"
        configured_tag_model = ""
        if cfg_models_file.is_file():
            try:
                m_obj = json.loads(cfg_models_file.read_text(encoding="utf-8"))
                configured_tag_model = str((m_obj.get("stage_models") or {}).get("tag") or "")
            except Exception:
                configured_tag_model = ""
        tag_model = str(models_cfg.get("tag") or configured_tag_model or "qwen4_35b")
        recap_model = str(models_cfg.get("recap") or "gemma12b")
        inflight = conn.execute(
            "SELECT task_id, work_id, stage_key, resource, state FROM tasks WHERE state IN ('queued','running','paused') AND work_id IN (%s)"
            % ",".join("?" for _ in wave_ids),
            wave_ids,
        ).fetchall() if wave_ids else []

        if phase == "tag":
            if inflight:
                return 0
            tag_missing, recap_pending = self._wave_pending_works(wave_ids)
            if tag_missing:
                for wid in tag_missing:
                    try:
                        r = self.enqueue_task(wid, "tag", priority=45, required_model=tag_model, created_by="autopilot_wave")
                        if not r.get("deduplicated"):
                            enqueued += 1
                    except Exception:
                        continue
                return enqueued
            # 全部打完标签：当 tag_model == recap_model（生产配置均为常驻 gemma12b）时零切模型无缝进入 recap
            state["phase"] = "recap"
            self.db.update_settings({"gpu_wave_state": state})
            if tag_model != recap_model:
                self.events.emit("gpu.model_switched", {"from": tag_model, "to": recap_model, "wave_id": state.get("wave_id")})
            phase = "recap"
            inflight = conn.execute(
                "SELECT task_id, work_id, stage_key, resource, state FROM tasks WHERE state IN ('queued','running','paused') AND work_id IN (%s)"
                % ",".join("?" for _ in wave_ids),
                wave_ids,
            ).fetchall()
            tag_missing, recap_pending = self._wave_pending_works(wave_ids)

        # phase == recap：同一 gemma12b 连跑波次内 25 本的章节脉络 + 全书总纲
        if inflight:
            return 0
        if recap_pending:
            for wid in recap_pending:
                try:
                    r = self.enqueue_task(wid, "recap", priority=44, required_model=recap_model, created_by="autopilot_wave")
                    if not r.get("deduplicated"):
                        enqueued += 1
                except Exception as exc:
                    # 单本被前置门禁/异常拦住只发提醒，其余作品继续跑完当前波次
                    self._mark_needs_attention(wid, f"波次排程受阻：{type(exc).__name__}: {exc}"[:200])
                    continue
            return enqueued
        tag_missing, recap_pending = self._wave_pending_works(wave_ids)
        if tag_missing or recap_pending:
            return 0
        # 波次完成：收尾总纲与清零状态
        for wid in wave_ids:
            self._maybe_generate_synopsis(wid)
        self.db.update_settings({"gpu_wave_state": {}})
        self.events.emit("gpu.wave_completed", {"wave_id": state.get("wave_id"), "size": len(wave_ids)})
        return enqueued

    def enqueue_autopilot_for_work(self, work_id: str, spotlight: bool = False, series_mode: bool = False) -> list[str]:
        """新书入库或进入在读焦点时自动分层排程（B仓先跑开篇试读片秒出设定与图谱，后台慢炖全书）."""
        settings = self.db.get_settings_dict()
        if self.paused or not settings.get("autopilot_enabled", True):
            return []
        switches = settings.get("stage_switches") or {}
        conn = self.db.read_conn()
        queued_llm = conn.execute(
            "SELECT COUNT(*) AS c FROM tasks WHERE resource = 'llm' AND state IN ('queued','running','paused')"
        ).fetchone()["c"]
        if int(queued_llm) >= self.autopilot_backlog_soft_limit and not spotlight and not series_mode:
            return []
        w = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL AND is_hidden = 0", (work_id,)).fetchone()
        if not w or not w["active_edition_id"]:
            return []
        frozen = conn.execute(
            "SELECT COUNT(*) AS c FROM tasks WHERE work_id = ? AND waits_for_person = 1 AND state IN ('failed','awaiting_approval')",
            (work_id,),
        ).fetchone()["c"]
        if int(frozen) > 0:
            return []

        enqueued: list[str] = []
        ed_id = w["active_edition_id"]
        if switches.get("tag", True):
            r_tag = self.enqueue_task(work_id, "tag", priority=76, created_by="autopilot")
            if not r_tag.get("deduplicated"):
                enqueued.append(r_tag["task_id"])

        if switches.get("recap", True):
            pending_cks = [
                int(r["chunk_idx"])
                for r in conn.execute(
                    "SELECT chunk_idx FROM chunks WHERE edition_id = ? AND recap_state IN ('pending','stale') ORDER BY chunk_idx ASC",
                    (ed_id,),
                ).fetchall()
            ]
            taster_n = max(1, int(settings.get("autopilot_taster_chunks", 3)))
            if pending_cks:
                recap_model, extract_model = self._recap_models()
                if spotlight or len(pending_cks) <= taster_n or recap_model != extract_model:
                    r_rec = self.enqueue_task(work_id, "recap", priority=74 if spotlight else 70, created_by="autopilot")
                    if not r_rec.get("deduplicated"):
                        enqueued.append(r_rec["task_id"])
                else:
                    for c_idx in pending_cks[:taster_n]:
                        r_ck = self.enqueue_task(work_id, "recap", chunk_idx=c_idx, priority=72, created_by="autopilot")
                        if not r_ck.get("deduplicated"):
                            enqueued.append(r_ck["task_id"])
                    r_wave = self.enqueue_task(work_id, "recap", priority=52, created_by="autopilot")
                    if not r_wave.get("deduplicated"):
                        enqueued.append(r_wave["task_id"])
            else:
                self._chain_downstream_stages({"work_id": work_id, "edition_id": ed_id, "stage_key": "recap", "created_by": "autopilot"})
        return enqueued

    def _chain_downstream_stages(self, task: dict[str, Any]) -> None:
        """工序完成自动接力钩子：recap -> graph -> dossier 纯文字链全自动闭环.

        手动/受控入队（created_by=user）默认不串联；若入队时显式开启 auto_chain，
        或任务来源为 autopilot/steward/intake，则按阶段依赖自动接力。
        """
        created_by = str(task.get("created_by") or "")
        explicit_chain = bool(task.get("_auto_chain"))
        if not explicit_chain:
            try:
                inp_probe = json.loads(task.get("input_json") or "{}")
                explicit_chain = bool(inp_probe.get("_auto_chain") or inp_probe.get("auto_chain"))
            except Exception:
                explicit_chain = False
        if not explicit_chain and created_by not in ("autopilot", "steward", "intake", "autopilot_wave"):
            return
        settings = self.db.get_settings_dict()
        if not explicit_chain:
            if not settings.get("autopilot_enabled", True):
                return
            if settings.get("autopilot_series_mode", True) and created_by == "autopilot":
                return
        switches = settings.get("stage_switches") or {}
        wid = str(task.get("work_id") or "")
        if not wid:
            return
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (wid,)).fetchone()
        if not w or not w["active_edition_id"]:
            return
        ed_id = w["active_edition_id"]
        if task.get("edition_id") and task["edition_id"] != ed_id:
            return
        stage = str(task.get("stage_key") or "")

        chain_created_by = "user" if explicit_chain else "autopilot"
        if stage == "recap":
            rem_pending = conn.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state IN ('pending','stale')",
                (ed_id,),
            ).fetchone()["c"]
            if rem_pending and task.get("chunk_idx") is None and switches.get("recap", True):
                self.enqueue_task(wid, "recap", priority=50, created_by=chain_created_by, auto_chain=explicit_chain)
            app_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state = 'approved'",
                (ed_id,),
            ).fetchone()["c"]
            if app_cnt and (not rem_pending or task.get("chunk_idx") is not None):
                self.enqueue_task(wid, "work_details", priority=68, created_by=chain_created_by)

    def _maybe_generate_synopsis(self, work_id: str, edition_id: str | None = None) -> None:
        conn = self.db.read_conn()
        work = conn.execute(
            "SELECT active_edition_id, synopsis_digest FROM works WHERE work_id = ? AND deleted_at IS NULL",
            (work_id,),
        ).fetchone()
        if not work or not work["active_edition_id"] or (edition_id and edition_id != work["active_edition_id"]):
            return
        edition_id = work["active_edition_id"]
        if conn.execute(
            "SELECT 1 FROM chunks WHERE edition_id = ? AND recap_state != 'approved' LIMIT 1",
            (edition_id,),
        ).fetchone():
            return
        raw = str(work["synopsis_digest"] or "").strip()
        if raw:
            try:
                digest = json.loads(raw)
            except ValueError:
                return
            if not isinstance(digest, dict) or not digest.get("partial"):
                return
        try:
            self.summary_pipe.generate_synopsis_digest(work_id, edition_id)
        except Exception as exc:
            self._mark_needs_attention(work_id, f"生成全书总纲失败：{exc}")

    @contextmanager
    def p0_user_chat_preemption(self) -> Iterator[None]:
        """AC-07：用户发起 P0 实时对话时通知后台长波次暂停让槽，对话结束后自动唤醒续跑.

        - 抢占标志 + 归属线程：只有后台线程会收到“让槽”信号，对话线程自身照常调用模型；
        - 后台任务在下一次 LLM 调用前（driver.preempt_hook）看到信号就保存进度暂停，
          对话上下文退出时把所有 paused 任务恢复为 queued 并唤醒 worker 续跑。
        """
        owner = threading.get_ident()
        with self._p0_preempt_lock:
            self._p0_preempt_owners[owner] = self._p0_preempt_owners.get(owner, 0) + 1
            self._p0_preempt_flag.set()
        try:
            with self.llm.gate.acquire_slot():
                yield
        finally:
            with self._p0_preempt_lock:
                remaining = self._p0_preempt_owners[owner] - 1
                if remaining:
                    self._p0_preempt_owners[owner] = remaining
                else:
                    del self._p0_preempt_owners[owner]
                self._resume_background_if_idle()

    def is_background_preempted(self) -> bool:
        """供 LLM 驱动判断：当前线程是否应在下一次模型调用前让路给实时对话."""
        with self._p0_preempt_lock:
            return self._p0_preempt_flag.is_set() and threading.get_ident() not in self._p0_preempt_owners

    def _resume_background_if_idle(self) -> None:
        if self.foreground_voice_active or self._p0_preempt_owners:
            return
        self._p0_preempt_flag.clear()
        with self.db.write() as conn:
            conn.execute("UPDATE tasks SET state = 'queued' WHERE state = 'paused'")
        self._wake_event.set()

    def _pick_next_task(self, require_live_llm: bool = False) -> dict[str, Any] | None:
        """只调度纯文字链任务（cpu/llm）；生图阶段已冻结，不再抢占 GPU 或消费 comfy 任务."""
        conn = self.db.read_conn()
        allowed_res = ("cpu", "llm") if (not require_live_llm or self.llm.is_live_online()) else ("cpu",)
        res_marks = ",".join("?" for _ in allowed_res)
        settings = self.db.get_settings_dict()
        active_series = str(settings.get("autopilot_active_series_id") or "")
        automatic_sources = "('autopilot','autopilot_wave')"
        series_filter = ""
        series_args: list[Any] = []
        if not settings.get("autopilot_enabled", True):
            series_filter = f" AND t.created_by NOT IN {automatic_sources}"
        elif settings.get("autopilot_series_mode", True) and active_series:
            series_filter = f" AND (t.created_by NOT IN {automatic_sources} OR t.resource != 'llm' OR w.series_id = ?)"
            series_args.append(active_series)
        row = conn.execute(
            f"""SELECT t.*, w.title AS work_title
               FROM tasks t
               LEFT JOIN works w ON w.work_id = t.work_id
               WHERE t.state = 'queued' AND t.waits_for_person = 0 AND t.resource IN ({res_marks}){series_filter}
               ORDER BY t.priority DESC,
                        (CASE WHEN t.required_model = ? THEN 1 ELSE 0 END) DESC,
                        t.edition_id ASC,
                        COALESCE(t.chunk_idx, -1) ASC,
                        t.created_at ASC
               LIMIT 1""",
            (*allowed_res, *series_args, self.llm.active_model),
        ).fetchone()
        return dict(row) if row else None

    def flush_effects(self) -> int:
        rows = self.db.read_conn().execute(
            "SELECT effect_id FROM effects WHERE state = 'pending' ORDER BY created_at ASC LIMIT 50"
        ).fetchall()
        if not rows:
            return 0
        now = utc_now_iso()
        with self.db.write() as conn:
            for r in rows:
                conn.execute("UPDATE effects SET state = 'done', updated_at = ? WHERE effect_id = ?", (now, r["effect_id"]))
        return len(rows)

    def check_stalled_tasks(self, stall_seconds: int = 900) -> int:
        """03 §3.6：假死看门狗，running 超过 stall_seconds 无进展直接判失败并标记 waits_for_person=1."""
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=stall_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        stalled = self.db.read_conn().execute(
            "SELECT task_id FROM tasks WHERE state = 'running' AND COALESCE(last_progress_at, started_at, created_at) < ?",
            (cutoff,),
        ).fetchall()
        if not stalled:
            return 0
        now = utc_now_iso()
        with self.db.write() as conn:
            for r in stalled:
                conn.execute(
                    """UPDATE tasks
                       SET state = 'failed', waits_for_person = 1, finished_at = ?,
                           error_detail = '任务超过无进展看门狗阈值，已自动熔断等待人工核查'
                       WHERE task_id = ?""",
                    (now, r["task_id"]),
                )
        return len(stalled)

    def set_foreground_voice_active(self, active: bool) -> dict[str, Any]:
        """当前台开启人物角色页实时数字人语音通话时，自动挂起后台批处理任务确保零抢占零卡顿；挂断后自动唤醒续跑."""
        with self._p0_preempt_lock:
            self.foreground_voice_active = bool(active)
            if active:
                self._p0_preempt_flag.set()
            else:
                self._resume_background_if_idle()
        return self.get_status_snapshot()

    def run_next_step_sync(self, require_live_llm: bool = False) -> bool:
        """同步执行队列中的下一个任务（供后台线程循环与自动化验收测试确定性驱动）."""
        self.flush_effects()
        if self.paused or self.foreground_voice_active:
            return False
        if self._p0_preempt_flag.is_set():
            # 用户对话占槽中：后台暂不领取新任务，避免切模型/抢槽
            return False

        task = self._pick_next_task(require_live_llm=require_live_llm)
        if not task:
            if self.gpu_state != "GPU_IDLE":
                self._set_gpu_state("GPU_IDLE", vram_mb=480)
            self.current_task_info = None
            return False

        tid = task["task_id"]
        wid = task["work_id"]
        stage = task["stage_key"]
        res_mode = task["resource"]
        req_model = task["required_model"]

        # GPU 状态机：生图阶段冻结后只保留 LLM 占用态，不再切 ComfyUI。
        if res_mode == "llm":
            self._set_gpu_state("GPU_LLM_ACTIVE", vram_mb=14120 if self.llm.active_model == "qwen4_35b" else 9840)

        now = utc_now_iso()
        with self.db.write() as conn:
            claimed = conn.execute(
                """UPDATE tasks SET state = 'running', started_at = COALESCE(started_at, ?), last_progress_at = ?
                   WHERE task_id = ? AND state = 'queued' AND waits_for_person = 0 RETURNING *""",
                (now, now, tid),
            ).fetchone()
        if not claimed:
            return False
        task.update(dict(claimed))
        self.events.emit(
            "work.stage_changed",
            {"work_id": wid, "stage": stage, "status": "running", "score": 0.0},
        )

        self.current_task_info = {
            "task_id": tid,
            "stage": stage,
            "work_id": wid,
            "work_title": task.get("work_title") or "",
            "chunk_idx": task["chunk_idx"],
            "cur": int(task["progress_cur"]),
            "total": int(task["progress_total"]),
            "progress": f"{int(task['progress_cur'])}/{int(task['progress_total'])}",
            "note": f"正在执行 {stage} 阶段",
        }
        self.events.emit("task.updated", {
            **self.current_task_info, "stage_key": stage, "state": "running",
        })
        self.events.emit("task.queue_changed", {})

        max_retries = int(self.db.get_settings_dict().get("max_retries", 2))
        try:
            result_obj = self._execute_task_body(task)
            if result_obj.get("_preempted_paused"):
                self.current_task_info = None
                saved = self.db.read_conn().execute(
                    "SELECT state, progress_cur, progress_total, progress_note FROM tasks WHERE task_id = ?", (tid,),
                ).fetchone()
                if saved:
                    self.events.emit("task.updated", {
                        "task_id": tid, "work_id": wid, "stage_key": stage, "state": saved["state"],
                        "cur": saved["progress_cur"], "total": saved["progress_total"], "note": saved["progress_note"],
                    })
                    self.events.emit("work.stage_changed", {"work_id": wid, "stage": stage, "status": saved["state"]})
                return True
            done_ts = utc_now_iso()
            with self.db.write() as conn:
                conn.execute(
                    """UPDATE tasks
                       SET state = 'completed', progress_cur = progress_total, progress_note = '已完成',
                           result_json = ?, finished_at = ?, last_progress_at = ?
                       WHERE task_id = ?""",
                    (json.dumps(result_obj, ensure_ascii=False), done_ts, done_ts, tid),
                )
            self.completed_task_ids.append(tid)
            self.current_task_info = None
            try:
                self._chain_downstream_stages(task)
                if stage == "recap":
                    self._maybe_queue_book_intro(wid, task.get("edition_id"), created_by=task["created_by"])
            except (ApprovalRequiredError, ValueError, KeyError) as exc:
                self._mark_needs_attention(wid, f"下一步加工未能排队：{exc}")
            if stage in ("recap", "book_intro") and self.on_work_stage_completed_hook is not None:
                try:
                    self.on_work_stage_completed_hook()
                except Exception:
                    pass
            score_val = 0.0
            if isinstance(result_obj, dict):
                try:
                    score_val = float(result_obj.get("score") or result_obj.get("quality_score") or 0.0)
                except (TypeError, ValueError):
                    score_val = 0.0
            # 单片段摘要质量分低于阈值：只标该书 needs_attention + 提醒，绝不阻断波次其余作品
            if stage == "recap" and score_val > 0:
                try:
                    threshold = float(self.db.get_settings_dict().get("recap_quality_threshold", 60))
                except (TypeError, ValueError):
                    threshold = 60.0
                if score_val < threshold:
                    self._mark_needs_attention(wid, f"第 {task.get('chunk_idx')} 片摘要质量分 {score_val} 低于阈值 {threshold}")
            self.events.emit(
                "task.updated",
                {
                    "task_id": tid,
                    "work_id": wid,
                    "stage_key": stage,
                    "state": "completed",
                    "cur": task["progress_total"],
                    "total": task["progress_total"],
                    "note": "已完成",
                },
            )
            self.events.emit(
                "work.stage_changed",
                {"work_id": wid, "stage": stage, "status": "completed", "score": score_val},
            )
        except LLMTaskPreempted:
            # 用户实时对话抢占：把任务挂回暂停态（不消耗重试次数），对话结束后由抢占上下文恢复为 queued
            with self.db.write() as conn:
                conn.execute(
                    "UPDATE tasks SET state = 'paused', progress_note = ? WHERE task_id = ?",
                    ("已让路给实时对话，对话结束后自动续跑", tid),
                )
            self.current_task_info = None
            self._set_gpu_state("GPU_IDLE", vram_mb=480)
            self.events.emit(
                "task.updated",
                {"task_id": tid, "work_id": wid, "stage_key": stage, "state": "paused", "cur": int(task["progress_cur"]), "total": int(task["progress_total"]), "note": "已让路给实时对话，结束后自动续跑"},
            )
            self.events.emit(
                "work.stage_changed",
                {"work_id": wid, "stage": stage, "status": "paused", "score": 0.0},
            )
            return True
        except Exception as exc:
            retries = int(task["retry_count"]) + 1
            state = "failed" if retries >= max_retries else "queued"
            note = "连续重试未过校验，已冻结等你拍板" if state == "failed" else "等待自动重试"
            fail_ts = utc_now_iso()
            with self.db.write() as conn:
                if state == "failed":
                    # AC-29：重试次数耗尽 → failed + waits_for_person=1 彻底冻结自动重试
                    conn.execute(
                        """UPDATE tasks
                           SET state = 'failed', waits_for_person = 1, retry_count = ?,
                               error_detail = ?, progress_note = '连续重试未过校验，已冻结等你拍板', finished_at = ?
                           WHERE task_id = ?""",
                        (retries, str(exc), fail_ts, tid),
                    )
                    if stage == "recap" and task["chunk_idx"] is not None:
                        conn.execute(
                            "UPDATE chunks SET recap_state = 'failed' WHERE edition_id = ? AND chunk_idx = ?",
                            (task["edition_id"], task["chunk_idx"]),
                        )
                else:
                    conn.execute(
                        "UPDATE tasks SET state = 'queued', retry_count = ?, error_detail = ?, progress_note = ? WHERE task_id = ?",
                        (retries, str(exc), note, tid),
                    )
            self.current_task_info = None
            self.events.emit(
                "task.updated",
                {"task_id": tid, "work_id": wid, "stage_key": stage, "state": state, "note": note},
            )
            self.events.emit(
                "work.stage_changed",
                {"work_id": wid, "stage": stage, "status": state, "score": 0.0},
            )

        return True

    def queue_book_intro_if_complete(self, work_id: str, edition_id: str) -> None:
        """手动确认完成后，交给后台更新简介。"""
        self._maybe_queue_book_intro(work_id, edition_id, complete_only=True)

    def _maybe_queue_book_intro(
        self, work_id: str, edition_id: str | None, *,
        complete_only: bool = False, created_by: str = "pipeline",
    ) -> None:
        if not edition_id:
            return
        conn = self.db.read_conn()
        state = conn.execute(
            """SELECT COUNT(*) AS total, SUM(c.recap_state = 'approved') AS approved
               FROM works w JOIN chunks c ON c.edition_id = w.active_edition_id
               WHERE w.work_id = ? AND w.active_edition_id = ? AND w.deleted_at IS NULL""",
            (work_id, edition_id),
        ).fetchone()
        if not state["approved"]:
            return
        complete = state["approved"] == state["total"]
        if complete_only and not complete:
            return
        has_intro = conn.execute(
            "SELECT 1 FROM work_summaries WHERE work_id = ? AND edition_id = ? AND summary_type = 'book_intro' LIMIT 1",
            (work_id, edition_id),
        ).fetchone()
        if has_intro and not complete:
            return
        model = self.llm.resolve_route("book_summary_from_recaps").get("model")
        self.enqueue_task(work_id, "book_intro", priority=35, required_model=model, created_by=created_by)

    def _run_batched_recap(
        self, task: dict[str, Any], checkpoint: dict[str, Any], models: tuple[str, str],
    ) -> dict[str, Any]:
        """同一本书先连续写草稿，再切换模型提取资料。每片结果写入任务检查点。"""
        conn = self.db.read_conn()
        task_id, work_id, edition_id = (task[key] for key in ("task_id", "work_id", "edition_id"))
        def check_edition() -> None:
            work = conn.execute(
                "SELECT active_edition_id FROM works WHERE work_id = ? AND deleted_at IS NULL", (work_id,),
            ).fetchone()
            if not work or work["active_edition_id"] != edition_id:
                raise ValueError("原文版本已更换，请为当前版本重新排入脉络任务")

        check_edition()
        state = checkpoint.get("batched_recap")
        if not state:
            idx = task["chunk_idx"]
            if idx is None:
                chunks = conn.execute(
                    """SELECT chunk_id, chunk_idx FROM chunks WHERE edition_id = ?
                       AND recap_state IN ('pending','stale') ORDER BY chunk_idx""", (edition_id,),
                ).fetchall()
            else:
                chunks = conn.execute(
                    "SELECT chunk_id, chunk_idx FROM chunks WHERE edition_id = ? AND chunk_idx = ?", (edition_id, idx),
                ).fetchall()
                if not chunks:
                    raise KeyError(f"未找到第 {idx + 1} 片")
            if not chunks:
                return {"chunks_processed": 0}
            state = {"models": list(models), "chunks": [list(row) for row in chunks], "drafts": {}, "extracted": 0}
        write_model, extract_model = state["models"]
        chunks, drafts = state["chunks"], state["drafts"]
        total = 2 * len(chunks)
        task["progress_total"] = total
        automatic = task["created_by"] in ("autopilot", "autopilot_wave")

        def save(note: str, model: str, idx: int) -> None:
            cur = len(drafts) + 2 * state["extracted"]
            with self.db.write() as writer:
                writer.execute(
                    """UPDATE tasks SET checkpoint_json = ?, progress_cur = ?, progress_total = ?,
                       last_progress_at = ?, progress_note = ?, required_model = ? WHERE task_id = ?""",
                    (json.dumps({"batched_recap": state}, ensure_ascii=False), cur, total,
                     utc_now_iso(), note, model, task_id),
                )
            task["progress_cur"] = cur
            if self.current_task_info:
                self.current_task_info.update(cur=cur, total=total, chunk_idx=idx, progress=f"{cur}/{total}", note=note)
            self.events.emit("task.updated", {
                "task_id": task_id, "work_id": work_id, "stage_key": "recap", "state": "running",
                "cur": cur, "total": total, "note": note, "chunk_idx": idx, "required_model": model,
            })

        def pause_if_requested() -> bool:
            if self._p0_preempt_flag.is_set():
                raise LLMTaskPreempted("user_chat_preemption")
            if self.paused or (automatic and not self.db.get_settings_dict().get("autopilot_enabled", True)):
                with self.db.write() as writer:
                    writer.execute("UPDATE tasks SET state='queued', progress_note='已保存进度，等待恢复加工' WHERE task_id=?", (task_id,))
                self.current_task_info = None
                return True
            return False

        for chunk_id, idx in chunks[state["extracted"]:]:
            if chunk_id in drafts:
                continue
            if pause_if_requested():
                return {"_preempted_paused": True}
            check_edition()
            note = f"写脉络 · 第 {idx + 1} 片"
            save(note, write_model, idx)
            drafts[chunk_id] = self.recap_pipe.run_chunk_two_tap(chunk_id, phase="write", required_model=write_model)
            save(note, write_model, idx)

        for chunk_id, idx in chunks[state["extracted"]:]:
            if pause_if_requested():
                return {"_preempted_paused": True}
            check_edition()
            note = f"抽取人物、关系和事件 · 第 {idx + 1} 片"
            save(note, extract_model, idx)

            def save_reply(value: dict[str, Any]) -> None:
                drafts[chunk_id] = value
                save(note, extract_model, idx)

            state["last_result"] = self.recap_pipe.run_chunk_two_tap(
                chunk_id, phase="extract", required_model=extract_model,
                checkpoint=drafts[chunk_id], save_checkpoint=save_reply,
            )
            del drafts[chunk_id]
            state["extracted"] += 1
            save(note, extract_model, idx)
        result: dict[str, Any] = {"chunks_processed": state["extracted"], "recap_model": write_model, "extraction_model": extract_model}
        if task["chunk_idx"] is not None:
            result.update(state.get("last_result") or {})
        return result

    def _execute_task_body(self, task: dict[str, Any]) -> dict[str, Any]:
        tid = task["task_id"]
        wid = task["work_id"]
        ed_id = task["edition_id"]
        stage = task["stage_key"]
        c_idx = task["chunk_idx"]
        inp = json.loads(task["input_json"] or "{}")

        if inp.get("simulate_fail"):
            raise ValueError(str(inp["simulate_fail"]))

        if stage == "work_details":
            conn = self.db.read_conn()
            chunk_rows = conn.execute(
                """SELECT chunk_id, approved_digest, evidence_card_id, recap_markdown FROM chunks
                   WHERE edition_id = ? AND recap_state = 'approved' ORDER BY chunk_idx""", (ed_id,),
            ).fetchall()
            switches = self.db.get_settings_dict().get("stage_switches") or {}
            evidence = sha256_text(json.dumps([
                switches.get("graph", True), switches.get("dossier", True), [tuple(r) for r in chunk_rows],
            ], ensure_ascii=False))
            if task["created_by"] in ("autopilot", "autopilot_wave") and conn.execute(
                """SELECT 1 FROM tasks WHERE edition_id = ? AND stage_key = 'work_details'
                   AND state = 'completed' AND json_extract(result_json, '$.approved_content_digest') = ? LIMIT 1""",
                (ed_id, evidence),
            ).fetchone():
                return {"skipped": "already_current", "approved_content_digest": evidence}
            result = self.update_work_after_recap(wid, ed_id)
            if result.get("error") == "edition_changed":
                return {"skipped": "edition_changed"}
            if not result.get("ok"):
                raise ValueError(f"整理全书资料失败：{result.get('errors') or result.get('error')}")
            missing = conn.execute(
                "SELECT 1 FROM chunks WHERE edition_id = ? AND recap_state != 'approved' LIMIT 1", (ed_id,),
            ).fetchone()
            if not missing:
                model = self.llm.resolve_route("synopsis_digest").get("model")
                self.enqueue_task(wid, "synopsis", priority=55, required_model=model, created_by=task["created_by"])
            result["approved_content_digest"] = evidence
            return result

        if stage == "synopsis":
            result = self.summary_pipe.generate_synopsis_digest(wid, ed_id)
            if result.get("error"):
                raise ValueError(result["error"])
            return result

        if stage == "book_intro":
            current = self.db.read_conn().execute(
                "SELECT active_edition_id FROM works WHERE work_id = ? AND deleted_at IS NULL", (wid,)
            ).fetchone()
            if not current or current["active_edition_id"] != ed_id:
                return {"skipped": "edition_changed"}
            return self.summary_pipe.generate_book_summary(wid, ed_id)

        if stage == "tag":
            conn = self.db.read_conn()
            settings = self.db.get_settings_dict()
            auto_enabled = bool(settings.get("autopilot_enabled", True))
            active_series = settings.get("autopilot_active_series_id") if auto_enabled and settings.get("autopilot_series_mode", True) else None
            peers = conn.execute(
                """SELECT t.* FROM tasks t JOIN works w ON w.work_id = t.work_id
                   WHERE t.stage_key = 'tag' AND t.state = 'queued' AND t.waits_for_person = 0
                     AND t.resource = 'llm' AND t.work_id != ? AND t.required_model IS ?
                     AND t.edition_id = w.active_edition_id AND w.deleted_at IS NULL
                     AND w.is_hidden = 0
                     AND (t.created_by NOT IN ('autopilot','autopilot_wave')
                          OR (? AND (? IS NULL OR w.series_id = ?)))
                   ORDER BY t.priority DESC, t.created_at LIMIT 9""",
                (wid, task.get("required_model"), auto_enabled, active_series or None, active_series),
            ).fetchall()
            if not peers:
                return run_work_tagging(self.db, self.blobs, self.exts, self.llm, wid, config_dir(self.root_dir))
            work_ids = list(dict.fromkeys([wid, *(peer["work_id"] for peer in peers)]))
            batch = run_micro_batch_tagging(
                self.db, self.blobs, self.exts, self.llm, work_ids, config_dir(self.root_dir),
                batch_size=10, allow_llm=True,
            )
            by_work = {item["work_id"]: item for item in batch["items"]}
            finished = []
            now = utc_now_iso()
            with self.db.write() as writer:
                for peer in peers:
                    item = by_work.get(peer["work_id"])
                    if item is None:
                        continue
                    changed = writer.execute(
                        """UPDATE tasks SET state = 'completed', finished_at = ?, last_progress_at = ?,
                                  progress_cur = progress_total, progress_note = '批量打标完成', result_json = ?
                           WHERE task_id = ? AND state = 'queued' AND waits_for_person = 0
                             AND edition_id = (SELECT active_edition_id FROM works WHERE work_id = ?)""",
                        (now, now, json.dumps(item, ensure_ascii=False), peer["task_id"], peer["work_id"]),
                    )
                    if changed.rowcount:
                        finished.append(dict(peer))
            for peer in finished:
                self.completed_task_ids.append(peer["task_id"])
                self._chain_downstream_stages(peer)
                self.events.emit("task.updated", {"task_id": peer["task_id"], "work_id": peer["work_id"],
                                                "stage_key": "tag", "state": "completed"})
                self.events.emit("work.stage_changed", {"work_id": peer["work_id"], "stage": "tag", "status": "completed"})
            return by_work.get(wid) or run_work_tagging(
                self.db, self.blobs, self.exts, self.llm, wid, config_dir(self.root_dir)
            )

        if stage == "recap":
            ckpt = json.loads(task["checkpoint_json"] or "{}")
            models = self._recap_models()
            if ckpt.get("batched_recap") or (not ckpt and models[0] != models[1]):
                return self._run_batched_recap(task, ckpt, models)

            def save_recap_checkpoint(value: dict[str, Any]) -> None:
                ckpt["recap_calls"] = value
                with self.db.write() as conn:
                    conn.execute(
                        "UPDATE tasks SET checkpoint_json = ?, last_progress_at = ? WHERE task_id = ?",
                        (json.dumps(ckpt, ensure_ascii=False), utc_now_iso(), tid),
                    )

            if c_idx is not None:
                ck = self.db.read_conn().execute(
                    "SELECT chunk_id FROM chunks WHERE edition_id = ? AND chunk_idx = ?",
                    (ed_id, int(c_idx)),
                ).fetchone()
                if not ck:
                    raise KeyError(f"未找到第 {c_idx} 片")
                result = self.recap_pipe.run_chunk_two_tap(
                    ck["chunk_id"], checkpoint=ckpt.get("recap_calls"), save_checkpoint=save_recap_checkpoint,
                )
                with self.db.write() as conn:
                    conn.execute("UPDATE tasks SET checkpoint_json = '{}' WHERE task_id = ?", (tid,))
                return result

            start_from = int(ckpt.get("next_chunk_idx", 0))
            max_per_wave = max(1, int(self.db.get_settings_dict().get("max_chunks_per_wave", 20)))
            chunks = self.db.read_conn().execute(
                "SELECT chunk_id, chunk_idx FROM chunks WHERE edition_id = ? AND chunk_idx >= ? AND recap_state IN ('pending','stale') ORDER BY chunk_idx ASC LIMIT ?",
                (ed_id, start_from, max_per_wave),
            ).fetchall()
            done_cnt = int(task["progress_cur"] or 0)
            for idx_pos, ck in enumerate(chunks):
                self.recap_pipe.run_chunk_two_tap(
                    ck["chunk_id"], checkpoint=ckpt.get("recap_calls"), save_checkpoint=save_recap_checkpoint,
                )
                done_cnt += 1
                next_idx = int(ck["chunk_idx"]) + 1
                ckpt = {"next_chunk_idx": next_idx}
                now = utc_now_iso()
                with self.db.write() as conn:
                    conn.execute(
                        "UPDATE tasks SET progress_cur = ?, checkpoint_json = ?, last_progress_at = ? WHERE task_id = ?",
                        (done_cnt, json.dumps(ckpt), now, tid),
                    )
                if self.current_task_info:
                    self.current_task_info["cur"] = done_cnt
                    self.current_task_info["total"] = int(task["progress_total"])
                    self.current_task_info["chunk_idx"] = int(ck["chunk_idx"])
                    self.current_task_info["progress"] = f"{done_cnt}/{task['progress_total']}"
                self.events.emit(
                    "task.updated",
                    {
                        "task_id": tid,
                        "work_id": wid,
                        "stage_key": "recap",
                        "state": "running",
                        "cur": done_cnt,
                        "total": int(task["progress_total"]),
                        "note": f"已完成第 {ck['chunk_idx'] + 1} 片",
                    },
                )
                if idx_pos + 1 < len(chunks) and (
                    self.paused or (task["created_by"] in ("autopilot", "autopilot_wave")
                                    and not self.db.get_settings_dict().get("autopilot_enabled", True))
                ):
                    with self.db.write() as conn:
                        conn.execute("UPDATE tasks SET state = 'queued', progress_note = ? WHERE task_id = ?",
                                     ("已保存进度，等待恢复加工", tid))
                    self.current_task_info = None
                    return {"_preempted_paused": True, "next_chunk_idx": next_idx}
                if self._p0_preempt_flag.is_set() and idx_pos + 1 < len(chunks):
                    with self.db.write() as conn:
                        conn.execute(
                            "UPDATE tasks SET state = 'paused', progress_note = ? WHERE task_id = ?",
                            (f"已让路给实时对话，保存检查点于第 {next_idx + 1} 片", tid),
                        )
                    return {"_preempted_paused": True, "next_chunk_idx": next_idx}
            return {"chunks_processed": done_cnt}

        if stage == "graph":
            g_res = self.rel_pipe.build_graph_from_approved_atoms(wid)
            if str(task.get("created_by") or "") in ("autopilot", "steward"):
                try:
                    self.rel_pipe.apply_safe_fixes(wid)
                except Exception:
                    pass
            return g_res

        if stage == "dossier":
            return self.dossier_pipe.build_dossiers_and_visual_specs(wid)

        return {"ok": True}

    def _worker_loop(self) -> None:
        boot_mono = time.monotonic()
        last_watch_mono = boot_mono
        while not self._stop_event.is_set():
            now_m = time.monotonic()
            if not self.paused and not self.foreground_voice_active and (now_m - boot_mono) >= 1.5 and (now_m - last_watch_mono) >= 2.0:
                last_watch_mono = now_m
                try:
                    self.check_stalled_tasks()
                except Exception:
                    pass
                if self.inbox_watch_hook is not None:
                    try:
                        self.inbox_watch_hook()
                    except Exception:
                        pass

            try:
                self.dispatch_autopilot_backlog()
            except Exception:
                pass
            try:
                self.dispatch_gpu_wave()
            except Exception:
                pass
            if not self.paused and self.title_grouping_hook is not None:
                try:
                    self.title_grouping_hook()
                except Exception:
                    pass

            ran = self.run_next_step_sync(require_live_llm=True)
            if not ran:
                if not self.paused and not self.foreground_voice_active and (now_m - boot_mono) >= 1.5 and self.assistant_hook is not None:
                    try:
                        if self.assistant_hook():
                            continue
                    except Exception:
                        pass
                self._wake_event.wait(timeout=1.2)
                self._wake_event.clear()

    def handle_action(self, action: str) -> dict[str, Any]:
        if action == "pause_queue":
            self.paused = True
            self.events.emit("task.queue_changed", {})
        elif action == "resume_queue":
            self.paused = False
            self.notify_queue_changed()
        elif action == "flush_comfy_wave":
            # 生图阶段已冻结，此动作保留为空操作以兼容旧客户端按钮
            self._wake_event.set()
        elif action == "release_all_vram":
            self.paused = True
            self.comfy.free_vram()
            self._set_gpu_state("GPU_IDLE", vram_mb=380)
            self.current_task_info = None
        return self.get_status_snapshot()

    def compute_attention_count(self) -> int:
        """04 §7.5 & §7.7：一次聚合 4 类待你拍板计数（intake + failed_task + draft_chunks_by_work + pending_proposals）."""
        conn = self.db.read_conn()
        intake_n = (
            int(conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE state = 'awaiting_approval' AND stage_key = 'raw'").fetchone()["c"] or 0)
            + int(conn.execute("SELECT COUNT(*) AS c FROM work_groups WHERE status = 'needs_review'").fetchone()["c"] or 0)
        )
        failed_n = conn.execute(
            "SELECT COUNT(*) AS c FROM tasks WHERE waits_for_person = 1 AND state = 'failed'"
        ).fetchone()["c"]
        draft_books_n = conn.execute(
            """SELECT COUNT(DISTINCT w.work_id) AS c
               FROM works w
               JOIN chunks c ON c.edition_id = w.active_edition_id
               WHERE w.deleted_at IS NULL AND w.is_hidden = 0 AND c.recap_state = 'draft_ready'"""
        ).fetchone()["c"]
        prop_n = conn.execute(
            "SELECT COUNT(*) AS c FROM change_proposals WHERE status = 'pending'"
        ).fetchone()["c"]
        return int(intake_n) + int(failed_n) + int(draft_books_n) + int(prop_n)

    def get_status_snapshot(self) -> dict[str, Any]:
        conn = self.db.read_conn()
        q_counts = {"cpu": 0, "llm": 0, "cloud": 0}
        for r in conn.execute(
            "SELECT resource, COUNT(*) AS c FROM tasks WHERE state = 'queued' AND waits_for_person = 0 GROUP BY resource"
        ).fetchall():
            if r["resource"] in q_counts:
                q_counts[r["resource"]] = int(r["c"])

        settings = self.db.get_settings_dict()
        model_online = bool(self.llm.is_live_online())
        queued_llm = int(q_counts["llm"])
        pending_series = len(settings.get("autopilot_pending_series_ids") or [])

        # 用最近真实完成的脉络任务耗时估算剩余时间，避免固定秒数造成“本波剩余”长期失真
        avg_row = conn.execute(
            """SELECT AVG(seconds) AS avg_s FROM (
                   SELECT (julianday(finished_at) - julianday(started_at)) * 86400.0 AS seconds
                   FROM tasks
                   WHERE state = 'completed' AND stage_key = 'recap'
                     AND started_at IS NOT NULL AND finished_at IS NOT NULL
                     AND (julianday(finished_at) - julianday(started_at)) * 86400.0 BETWEEN 30 AND 1200
                   ORDER BY finished_at DESC LIMIT 20)"""
        ).fetchone()
        avg_recap_sec = float((avg_row["avg_s"] if avg_row else 0) or 0)
        if avg_recap_sec <= 0:
            # 任务时间戳可能跨恢复点而不连续，回退到模型调用自己的真实耗时会更可靠
            call_row = conn.execute(
                """SELECT AVG(duration_ms) AS avg_ms FROM (
                       SELECT duration_ms FROM model_calls
                       WHERE purpose = 'recap_tap1' AND ok = 1
                       ORDER BY created_at DESC LIMIT 20)"""
            ).fetchone()
            avg_recap_sec = float((call_row["avg_ms"] if call_row else 0) or 0) / 1000.0
        if avg_recap_sec <= 0:
            avg_recap_sec = 18.0
        per_work_eta = [
            {"work_id": r["work_id"], "remaining": int(r["c"]), "seconds": int(round(avg_recap_sec * int(r["c"])))}
            for r in conn.execute(
                """SELECT work_id, COUNT(*) AS c FROM tasks
                   WHERE state = 'queued' AND waits_for_person = 0 AND resource = 'llm'
                   GROUP BY work_id ORDER BY c DESC LIMIT 30"""
            ).fetchall()
        ]

        return {
            "gpu_state": self.gpu_state,
            "maintenance": {
                "mode": "series_serial" if settings.get("autopilot_series_mode", True) else "work_parallel",
                "active_series_id": settings.get("autopilot_active_series_id", ""),
                "pending_series_count": len(settings.get("autopilot_pending_series_ids") or []),
                "cooldown_until": settings.get("autopilot_series_cooldown_until", 0),
            },
            "paused": self.paused,
            "foreground_voice_active": self.foreground_voice_active,
            "vram_used_mb": self.vram_used_mb,
            "vram_total_mb": self.vram_total_mb,
            "active_model": self.llm.active_model,
            "model_online": model_online,
            "waiting_for_model": (not model_online) and bool(queued_llm or pending_series),
            "tok_per_sec": self._recent_local_tok_per_sec() if model_online else 0.0,
            "eta_sec": int(round(queued_llm * avg_recap_sec)),
            "global_eta_sec": int(round(queued_llm * avg_recap_sec)),
            "avg_task_sec": int(round(avg_recap_sec)),
            "per_work_eta": per_work_eta,
            "queues": q_counts,
            "current": self.current_task_info,
            "attention_count": self.compute_attention_count(),
        }

    def _recent_local_tok_per_sec(self) -> float:
        row = self.db.read_conn().execute(
            """SELECT COALESCE(SUM(tokens_out), 0) AS tokens, COALESCE(SUM(duration_ms), 0) AS duration
               FROM (SELECT tokens_out, duration_ms FROM model_calls
                     WHERE provider = 'local' AND ok = 1 ORDER BY created_at DESC LIMIT 20)"""
        ).fetchone()
        tokens = float(row["tokens"] or 0)
        duration = float(row["duration"] or 0)
        return round(tokens / (duration / 1000.0), 1) if duration > 0 else 0.0
