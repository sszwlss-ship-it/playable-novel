"""04_接口约定.md 全路由业务处理器与前端 store 实时同步组装器."""

from __future__ import annotations

import json
from itertools import groupby
import pathlib
import threading
import time
from typing import Any
import urllib.parse

from ..art.comfy_client import ComfyArtClient
from ..assistant.engine import ASSISTANT_ACTIONS_CATALOG, AssistantEngine
from ..assistant.digital_human import (
    build_default_persona_md,
    check_dh_health,
    load_dh_config,
    run_digital_human_turn,
    save_dh_config,
)
from ..ids import new_id, sha256_text
from ..llm.driver import LocalLLMDriver
from ..llm import service as llm_service
from ..llm.gateway import CloudGateway
from ..pipelines.dossier_art import ACTIVE_11_SLOTS, DossierArtPipeline
from ..pipelines.relations import RelationPipeline
from ..pipelines.raw_file_ledger import clean_title_stem
from ..pipelines.flow_v2_pipeline import (
    confirm_flow_v2_group,
    find_source_edition,
    ingest_files_with_flow_v2,
    run_library_flow_v2,
    split_flow_v2_group,
)
from ..pipelines.group_display import group_display_name, unique_display_titles
from ..pipelines.review_actions import resolve_review_item
from ..paths import config_dir, data_dir, input_dir, load_config
from ..storage.blobs import BlobStore
from ..storage.db import Db, utc_now_iso
from ..storage.extensions import ExtensionManager
from ..storage.oplog import UndoConflictError, undo_operation, write_with_snapshot
from ..system.doctor import run_doctor, save_user_prompt
from ..tasks.scheduler import ApprovalRequiredError, EventHub, TaskScheduler
from ..text.decode import IntakeGateError
from ..text.sketch import CleanTooAggressiveError, compute_oph_sketch, oph_similarity
from .mcp import handle_mcp_jsonrpc
from .security import ApiProblem
from .validators import clamp_settings_payload, clean_person_name, clean_str, clean_tag_name
from .serializers import LibrarySerializerMixin


def _enforce_continuity_lane(work_kind: str) -> str:
    return "parallel" if str(work_kind or "") in ("fanwork", "rewrite", "reskin") else "canonical"


class ApiRouterContext(LibrarySerializerMixin):
    def __init__(self, root_dir: pathlib.Path, db: Db, port: int = 8766) -> None:
        self.root_dir = root_dir
        self.data_dir = data_dir(root_dir)
        self.cfg_dir = config_dir(root_dir)
        self.input_dir = input_dir(root_dir)
        self.web_dir = root_dir / "web"
        self.port = port

        self.db = db
        self.events = EventHub()
        self.blobs = BlobStore(db, self.data_dir)
        self.exts = ExtensionManager(db)
        active_model = None
        try:
            model_cfg = load_config(root_dir, "models.json", local_overlay=True)
            active_model = str(model_cfg.get("active_local") or "") or None
        except (OSError, ValueError):
            pass
        self.llm = LocalLLMDriver(db, active_model=active_model, root_dir=root_dir)
        self.cloud = CloudGateway(db, self.cfg_dir, event_emitter=self.events.emit)
        self.comfy = ComfyArtClient(db, self.blobs, self.exts, root_dir)
        self.rel_pipe = RelationPipeline(db)
        self.dossier_pipe = DossierArtPipeline(db, self.exts)
        self.scheduler = TaskScheduler(db, self.blobs, self.exts, self.llm, self.comfy, root_dir, events=self.events)
        # 用户实时对话抢占：后台任务在每个 LLM 调用边界看到信号即暂停让槽，对话结束后自动续跑
        self.llm.preempt_hook = self.scheduler.is_background_preempted
        self.assistant = AssistantEngine(
            db,
            self.exts,
            self.llm,
            self.scheduler,
            self.events,
            blobs=self.blobs,
        )
        self._watched_inbox_signatures: set[tuple[str, int, int]] = set()
        self._scan_in_progress = threading.Lock()
        self._intake_write_lock = threading.Lock()
        self.scheduler.assistant_hook = self.assistant.maybe_run_idle_heartbeat
        self.scheduler.inbox_watch_hook = self.poll_and_ingest_inbox_dir
        self.scheduler.title_grouping_hook = self._maybe_run_title_grouping
        self.scheduler.on_work_stage_completed_hook = self.assistant.notify_library_dirty

    def intake_files(
        self, files: list[tuple[str, bytes]], *, use_llm: bool | None = None, bounded_scan: bool = False
    ) -> dict[str, Any]:
        """全项目唯一入库入口：上传、扫描输入目录、后台 inbox 监听与沙盒压测全部走这里."""
        with self._intake_write_lock:
            res = ingest_files_with_flow_v2(
                self.db,
                self.blobs,
                self.llm,
                files,
                root_dir=self.root_dir,
                scheduler=self.scheduler,
                exts=self.exts,
                use_llm=use_llm,
                bounded_scan=bounded_scan,
            )
        new_items = [it for it in res.get("items", []) if it.get("status") not in ("already_exists",)]
        if new_items:
            self.assistant.notify_library_dirty()
        return res

    def _title_grouping_groups_payload(
        self, conn: Any, run_id: str | None = None, *,
        kind: str = "", limit: int | None = None, offset: int = 0,
    ) -> dict[str, Any]:
        try:
            run_row = conn.execute("SELECT value_json FROM settings WHERE key = 'flow_v2_last_run'").fetchone()
            latest = json.loads(run_row["value_json"]) if run_row else None
        except Exception:
            latest = None
        where = "WHERE g.last_run_id = ?" if run_id else ""
        params = (run_id,) if run_id else ()
        scoped = f"""
            SELECT g.*, COALESCE(f.size, 0) AS size
            FROM work_groups g
            LEFT JOIN (SELECT group_id, COUNT(*) AS size FROM work_group_files GROUP BY group_id) f USING (group_id)
            {where}
        """
        totals = conn.execute(
            f"""SELECT COUNT(*) AS total,
                       COUNT(CASE WHEN size > 1 THEN 1 END) AS multi,
                       COUNT(CASE WHEN status = 'needs_review' THEN 1 END) AS pending
                FROM ({scoped})""",
            params,
        ).fetchone()
        total = int(totals["total"])
        multi_total = int(totals["multi"])
        single_total = total - multi_total
        page_total = multi_total if kind == "multi" else single_total if kind == "single" else total
        kind_clause = "WHERE size > 1" if kind == "multi" else "WHERE size <= 1" if kind == "single" else ""
        order = (
            "ORDER BY (status = 'confirmed') DESC, group_id"
            if run_id else "ORDER BY updated_at DESC, (status = 'confirmed') DESC, group_id"
        )
        page_clause = "LIMIT ? OFFSET ?" if limit is not None else ""
        page_params = (*params, limit, offset) if limit is not None else params
        group_rows = conn.execute(
            f"SELECT * FROM ({scoped}) {kind_clause} {order} {page_clause}", page_params,
        ).fetchall()
        if not latest:
            first = conn.execute("SELECT last_run_id, updated_at FROM work_groups ORDER BY updated_at DESC LIMIT 1").fetchone()
            if first:
                latest = {"run_id": first["last_run_id"], "model": "flow_v2", "created_at": first["updated_at"]}
        groups = []
        for g in group_rows:
            file_rows = conn.execute(
                "SELECT * FROM work_group_files WHERE group_id = ? ORDER BY merged DESC, file_id ASC",
                (g["group_id"],),
            ).fetchall()
            member_titles = [f["source_name"] or f["file_id"] for f in file_rows]
            stored_parts = [p.strip() for p in str(g["name"] or "").split(" / ") if p.strip()]
            dedup_parts = unique_display_titles(stored_parts)
            clean_name = " / ".join(dedup_parts[:3]) if dedup_parts else group_display_name(member_titles)
            members = []
            for f in file_rows:
                ed_row = find_source_edition(conn, f["source_name"], f["sha256"])
                if ed_row is None and bool(f["merged"]) and str(g["canonical_work_id"] or ""):
                    ed_row = conn.execute(
                        "SELECT active_edition_id AS edition_id, work_id FROM works WHERE work_id = ? LIMIT 1",
                        (g["canonical_work_id"],),
                    ).fetchone()
                members.append(
                    {
                        "title_id": f["file_id"],
                        "title_raw": f["source_name"] or "",
                        "title_norm": f["source_name"] or "",
                        "author_norm": "",
                        "work_id": (ed_row["work_id"] if ed_row else None),
                        "edition_id": (ed_row["edition_id"] if ed_row else None),
                        "confidence": 1.0 if g["status"] == "confirmed" else 0.5,
                        "source": f["role"] or "member",
                        "role": f["role"] or "",
                        "merged": bool(f["merged"]),
                    }
                )
            try:
                summary = json.loads(g["summary_json"] or "{}")
            except ValueError:
                summary = {}
            groups.append(
                {
                    "coarse_group_id": g["group_id"],
                    "run_id": g["last_run_id"],
                    "name": clean_name,
                    "confidence": 1.0 if g["status"] == "confirmed" else 0.5,
                    "status": g["status"],
                    "source": "flow_v2",
                    "merge_conflict_count": int((summary.get("decision") or {}).get("merge_conflict_count") or 0),
                    "merge_conflict_examples": ((summary.get("decision") or {}).get("merge_conflict_examples") or [])[:5],
                    "size": len(file_rows),
                    "titles": member_titles,
                    "members": members,
                }
            )
        stats = dict((latest or {}).get("stats") or {})
        stats = {
            **stats,
            "titles": stats.get("files", 0),
            "merged_groups": stats.get("confirmed_groups", 0),
            "llm_edges": 0,
        }
        if not run_id:
            file_counts = conn.execute(
                """SELECT COUNT(*) AS total,
                          SUM(CASE WHEN g.status IN ('confirmed', 'locked') THEN 1 ELSE 0 END) AS confirmed,
                          SUM(CASE WHEN g.status = 'needs_review' THEN 1 ELSE 0 END) AS needs_review,
                          SUM(CASE WHEN g.status = 'waiting_base' OR (g.status IS NULL AND f.status = 'waiting_base')
                                   THEN 1 ELSE 0 END) AS waiting_base
                   FROM raw_files f LEFT JOIN work_groups g ON g.group_id = f.group_id"""
            ).fetchone()
            stats["source_files"] = {key: int(file_counts[key] or 0) for key in file_counts.keys()}
        pending_review = conn.execute(
            "SELECT COUNT(*) AS c FROM review_queue WHERE status = 'pending' AND item_type IN ('title_group','title_ambiguous','intake_candidate')"
        ).fetchone()["c"]
        pending_review += int(totals["pending"])
        return {
            "run": {
                "run_id": latest.get("run_id", ""),
                "model": latest.get("model", "flow_v2"),
                "prompt_version": latest.get("prompt_version", "v2"),
                "status": latest.get("status", "completed"),
                "started_at": latest.get("created_at", ""),
                "finished_at": latest.get("created_at", ""),
            } if latest else None,
            "stats": stats,
            "groups": groups,
            "pending_review": int(pending_review or 0),
            "total": page_total,
            "multi_total": multi_total,
            "single_total": single_total,
        }

    def _maybe_run_title_grouping(self) -> None:
        """后台补跑标记：快速入库/模型暂离后，由调度线程用大模型补做全馆标题初编组。"""
        settings = self.db.get_settings_dict()
        if not settings.get("autopilot_enabled", True) or not settings.get("title_grouping_llm_pending", False):
            return
        if not self.llm.is_live_online():
            return
        try:
            summary = run_library_flow_v2(
                self.db,
                llm=self.llm,
                root_dir=self.root_dir,
                use_llm=True,
                blobs=self.blobs,
                scheduler=self.scheduler,
            )
            self.db.update_settings({"title_grouping_llm_pending": False})
            self.events.emit(
                "library.title_grouping_completed",
                {"run_id": summary.get("run_id", ""), "stats": summary.get("stats", {})},
            )
        except Exception:
            # 保留 pending 标记，下个周期继续重试
            pass

    def _scan_input_dir(
        self, *, use_llm: bool | None, watch: bool = False,
        byte_limit: int = 32 * 1024 * 1024, file_limit: int = 40,
    ) -> dict[str, Any]:
        """分批读取原稿，同书名的不同文件尽量放进同一批。"""
        if not self._scan_in_progress.acquire(blocking=False):
            raise ApiProblem(409, 2409, "scan_in_progress", "正在导入书籍", "等当前扫描结束后再试")
        try:
            return self._ingest_input_batches(use_llm, watch, byte_limit, file_limit)
        finally:
            self._scan_in_progress.release()

    def _ingest_input_batches(
        self, use_llm: bool | None, watch: bool, byte_limit: int, file_limit: int
    ) -> dict[str, Any]:
        errors: list[dict[str, Any]] = []
        candidates = []
        now = time.time()
        for path in sorted(self.input_dir.glob("*.txt")):
            try:
                stat = path.stat()
            except OSError as exc:
                if not watch:
                    errors.append({"filename": path.name, "stage": "read", "error": str(exc)})
                continue
            if not path.is_file() or not stat.st_size:
                continue
            signature = (path.name, stat.st_size, stat.st_mtime_ns)
            if watch and (now - stat.st_mtime < 1 or signature in self._watched_inbox_signatures):
                continue
            candidates.append((clean_title_stem(path.name) or path.name, path, signature))
        candidates.sort(key=lambda item: item[0])
        aggregate: dict[str, Any] = {
            "items": [], "errors": errors, "warnings": [], "skipped_files": [], "llm_batches": 0,
            "stats": {}, "title_grouping": {"run_id": "", "status": "completed", "stats": {}, "groups": []},
        }
        reports: list[str] = []
        batch = []
        size = 0
        max_batch_bytes = 0

        def ingest_batch():
            nonlocal max_batch_bytes
            files = []
            signatures = []
            for _, path, signature in batch:
                try:
                    with path.open("rb") as source:
                        data = source.read(signature[1] + 1)
                    if len(data) != signature[1] or path.stat().st_mtime_ns != signature[2]:
                        raise OSError("原稿在读取时发生变化，请等复制完成后重扫")
                except OSError as exc:
                    if not watch:
                        errors.append({"filename": path.name, "stage": "read", "error": str(exc)})
                    continue
                files.append((path.name, data))
                signatures.append(signature)
            if not files:
                return
            max_batch_bytes = max(max_batch_bytes, sum(len(data) for _, data in files))
            result = self.intake_files(files, use_llm=use_llm, bounded_scan=True)
            for key in ("items", "errors", "warnings", "skipped_files"):
                aggregate[key].extend(result.get(key) or [])
            aggregate["llm_batches"] += result.get("llm_batches", 0)
            grouping = result.get("title_grouping") or {}
            combined = aggregate["title_grouping"]
            if grouping.get("status") == "needs_review":
                combined["status"] = "needs_review"
            combined["groups"].extend(grouping.get("groups") or [])
            reports.append(grouping.get("run_id") or "")
            for target, source in ((aggregate, result), (combined, grouping)):
                for key, val in (source.get("stats") or {}).items():
                    if isinstance(val, int):
                        target["stats"][key] = target["stats"].get(key, 0) + val
            aggregate["prerecap"] = result.get("prerecap") or {}
            if watch:
                failed = {item.get("filename") for item in result.get("errors") or []}
                for signature in signatures:
                    if signature[0] not in failed:
                        self._watched_inbox_signatures.add(signature)

        for _, group in groupby(candidates, key=lambda item: item[0]):
            members = list(group)
            group_size = sum(item[2][1] for item in members)
            if batch and (size + group_size > byte_limit or len(batch) + len(members) > file_limit):
                ingest_batch()
                batch, size = [], 0
            for member in members:
                if batch and (size + member[2][1] > byte_limit or len(batch) >= file_limit):
                    ingest_batch()
                    batch, size = [], 0
                batch.append(member)
                size += member[2][1]
        if batch:
            ingest_batch()
        combined = aggregate["title_grouping"]
        if len(reports) == 1:
            combined["run_id"] = reports[0]
        elif combined["groups"]:
            combined["run_id"] = new_id("fvr")
            with self.db.write() as conn:
                conn.execute(
                    """UPDATE work_groups SET last_run_id = ? WHERE group_id IN (SELECT value FROM json_each(?))""",
                    (combined["run_id"], json.dumps([group["group_id"] for group in combined["groups"]])),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO settings(key, value_json, updated_at)
                       VALUES ('flow_v2_last_run', ?, ?)""",
                    (json.dumps({"run_id": combined["run_id"], "status": combined["status"],
                                 "stats": combined["stats"], "created_at": utc_now_iso()}), utc_now_iso()),
                )
        aggregate["batch_count"] = len(reports)
        aggregate["largest_batch_bytes"] = max_batch_bytes
        return aggregate

    def poll_and_ingest_inbox_dir(self) -> int:
        """导入投书目录中已经复制完的新稿。"""
        settings = self.db.get_settings_dict()
        if not settings.get("autopilot_enabled", True) or not settings.get("autopilot_watch_inbox", True):
            return 0
        if self._scan_in_progress.locked() or not self.input_dir.is_dir():
            return 0
        try:
            result = self._scan_input_dir(use_llm=None, watch=True)
        except ApiProblem as exc:
            if exc.slug == "scan_in_progress":
                return 0
            raise
        new_items = [it for it in result["items"] if it.get("status") != "already_exists"]
        if new_items:
            self.events.emit("autopilot.activity", {
                "kind": "inbox_auto_ingested", "count": len(new_items),
                "titles": [it.get("filename", "") for it in new_items[:5]],
            })
        return len(new_items)

    # ---------- HTTP API v2 路由分发 ----------
    def dispatch_json(self, method: str, path: str, query: dict[str, list[str]], body: dict[str, Any]) -> Any:
        conn = self.db.read_conn()

        if path == "/mcp" and method == "POST":
            return handle_mcp_jsonrpc(self.db, self.exts, self.rel_pipe, body)

        if path == "/api/v2/bootstrap" and method == "GET":
            focus_wid = (query.get("focus_work", [""])[0]).strip() or None
            light = query.get("light", ["0"])[0] == "1"
            return self.build_full_bootstrap(focus_work_id=focus_wid, light=light)

        if path == "/api/v2/scheduler" and method == "GET":
            return self.scheduler.get_status_snapshot()

        if path == "/api/v2/scheduler/actions" and method == "POST":
            action = str(body.get("action", ""))
            result = {"ok": True, "scheduler": self.scheduler.handle_action(action)}
            if action == "release_all_vram":
                result["model"] = llm_service.stop(self.root_dir)
                self.llm._health_cache_ts = 0.0
                self.llm._health_cache_ok = False
            return result

        if path == "/api/v2/attention-inbox" and method == "GET":
            return self.build_attention_inbox()

        if path == "/api/v2/shelf" and method == "GET":
            q = (query.get("q", [""])[0]).strip().lower()
            channel = query.get("channel", ["all"])[0]
            req_tags = query.get("tag", [])
            excl_tags = query.get("exclude_tag", [])
            tag_mode = query.get("tag_mode", ["facet_and"])[0]
            alert_only = query.get("alert_only", ["0"])[0] == "1"
            sort_by = query.get("sort", ["recent"])[0]

            try:
                limit = min(500, max(1, int(query.get("limit", ["120"])[0])))
            except ValueError:
                limit = 120
            try:
                offset = max(0, int(query.get("offset", ["0"])[0]))
            except ValueError:
                offset = 0
            tag_counts = self.build_shelf_tag_counts() if offset == 0 else None
            if not q and not req_tags and not excl_tags and not alert_only and channel == "all" and sort_by == "recent":
                items, total = self.build_default_shelf_page(limit, offset)
                for item in items:
                    item["matched_member"] = None
                out_res: dict[str, Any] = {"items": items, "total": total, "limit": limit, "offset": offset,
                                           "has_more": (offset + limit) < total}
                if tag_counts is not None:
                    out_res["tag_counts"] = tag_counts
                return out_res
            items, total = self.build_filtered_shelf_page(
                limit, offset, query=q, channel=channel, tags=req_tags, alert_only=alert_only, sort_by=sort_by,
                exclude_tags=excl_tags, tag_mode=tag_mode,
            )
            out_res = {"items": items, "total": total, "limit": limit, "offset": offset,
                       "has_more": (offset + limit) < total}
            if tag_counts is not None:
                out_res["tag_counts"] = tag_counts
            return out_res

        if path == "/api/v2/tags/audit" and method == "GET":
            from ..pipelines.tagging import audit_library_tags

            return audit_library_tags(self.db, self.exts, self.cfg_dir)

        if path == "/api/v2/tags/normalize" and method == "POST":
            from ..text.tag_sniffer import TaxonomyGate

            gate = TaxonomyGate.load(self.cfg_dir)
            raw_in = str(body.get("tag") or "").strip()
            canon, reason = gate.normalize_one(raw_in)
            suggestions = []
            if not canon and raw_in:
                low = raw_in.casefold()
                suggestions = [t for t in gate.ordered_options if low in t.casefold() or any(ch in t for ch in raw_in[:2])][:6]
            return {
                "raw": raw_in,
                "accepted": bool(canon),
                "canonical": canon or "",
                "dim": gate.tag_to_dim.get(canon, "") if canon else "",
                "reason": reason,
                "suggestions": suggestions,
            }

        if path == "/api/v2/tags/batch-retag" and method == "POST":
            from ..pipelines.tagging import batch_retag_library

            mode = str(body.get("mode") or "zero_vram")
            if mode not in ("sanitize_only", "zero_vram", "micro_batch"):
                mode = "zero_vram"
            work_ids = body.get("work_ids") if isinstance(body.get("work_ids"), list) else None
            bsize = int(body.get("batch_size") or 10)
            return batch_retag_library(
                self.db,
                self.blobs,
                self.exts,
                self.llm,
                self.cfg_dir,
                mode=mode,
                work_ids=work_ids,
                batch_size=bsize,
            )

        if path == "/api/v2/shelf/recommend" and method == "GET":
            tag = (query.get("tag", [""])[0]).strip()
            cards = [c for c in self.build_all_work_cards_fast() if not c["hidden_in_main_grid"]]
            if not tag:
                shelf_rows = self.db.get_settings_dict().get("shelf_rows") or ["殿堂封神榜"]
                tag = shelf_rows[0]
            matched = [c for c in cards if any(tag in t or t in tag for t in c["tags"])]
            return {"tag": tag, "items": (matched or cards)[:4]}

        if path == "/api/v2/universes" and method == "GET":
            from ..pipelines.universes import list_universes

            return {"items": list_universes(self.root_dir)}

        if path == "/api/v2/universes" and method == "POST":
            from ..pipelines.universes import upsert_universe

            try:
                item = upsert_universe(body or {}, self.root_dir)
            except ValueError as exc:
                raise ApiProblem(400, 2400, "universe_invalid", "宇宙条目无效", str(exc))
            self.events.emit("library.universes_updated", {"universe_id": item.get("universe_id")})
            return {"item": item}

        if path.startswith("/api/v2/universes/") and method == "DELETE":
            from ..pipelines.universes import delete_universe

            uid = urllib.parse.unquote(path[len("/api/v2/universes/"):].strip("/"))
            ok = delete_universe(uid, self.root_dir)
            if not ok:
                raise ApiProblem(404, 4404, "universe_not_found", "未找到该宇宙词条", "请刷新后重试")
            self.events.emit("library.universes_updated", {"universe_id": uid, "deleted": True})
            return {"ok": True, "universe_id": uid}

        if path == "/api/v2/series" and method == "GET":
            return {"items": self.build_series_list()}

        if path.startswith("/api/v2/series/"):
            sid = urllib.parse.unquote(path.split("/")[4])
            if len(path.split("/")) >= 6 and path.rstrip("/").endswith("/prioritize") and method == "POST":
                return self.scheduler.register_series_for_maintenance([sid], prioritize=True)
            if method == "GET":
                found = next((s for s in self.build_series_list() if s["series_id"] == sid), None)
                if not found:
                    raise ApiProblem(404, 4404, "series_not_found", "未找到该书系", "请刷新书架后重试")
                return found
            if method == "PATCH":
                return self._patch_series_member(sid, body)

        if path == "/api/v2/intake/scan" and method == "POST":
            self.input_dir.mkdir(parents=True, exist_ok=True)
            # 兼容前端 skip_llm_fast_mode 与旧参数 deep_classify；未显式指定时默认走深度分类 + 标题初编组。
            if "skip_llm_fast_mode" in body:
                raw_skip = body.get("skip_llm_fast_mode")
                skip_llm = raw_skip if isinstance(raw_skip, bool) else str(raw_skip).strip().lower() in ("1", "true", "yes")
            else:
                skip_llm = not bool(body.get("deep_classify", True))
            result = self._scan_input_dir(use_llm=False if skip_llm else None)
            self.events.emit("library.title_grouping_updated", {"action": "scan"})
            return result

        if path == "/api/v2/library/title-grouping/run" and method == "POST":
            batch_size = max(2, min(300, int(body.get("batch_size", 200) or 200)))
            want_llm = bool(body.get("use_llm", True))
            online = bool(self.llm.is_live_online())
            summary = run_library_flow_v2(
                self.db,
                llm=self.llm,
                root_dir=self.root_dir,
                use_llm=bool(want_llm and online),
                batch_size=batch_size,
                blobs=self.blobs,
                scheduler=self.scheduler,
            )
            if want_llm and not online:
                self.db.update_settings({"title_grouping_llm_pending": True})
                summary["llm_deferred"] = True
            self.events.emit("library.title_grouping_completed", {"run_id": summary.get("run_id", ""), "stats": summary.get("stats", {})})
            return summary

        if path == "/api/v2/library/title-grouping/groups" and method == "GET":
            limit_raw = query.get("limit", [""])[0]
            offset_raw = query.get("offset", ["0"])[0]
            limit = max(1, min(100, int(limit_raw))) if limit_raw.isdecimal() else None
            offset = int(offset_raw) if offset_raw.isdecimal() else 0
            return self._title_grouping_groups_payload(
                conn, run_id=(query.get("run_id", [""])[0] or "").strip() or None,
                kind=query.get("kind", [""])[0], limit=limit, offset=offset,
            )

        if path.startswith("/api/v2/library/title-grouping/groups/") and method == "POST":
            rest = path[len("/api/v2/library/title-grouping/groups/"):].strip("/")
            parts = rest.split("/")
            if len(parts) == 2 and parts[1] in ("confirm", "split"):
                group_id = urllib.parse.unquote(parts[0])
                action = parts[1]
                try:
                    if action == "confirm":
                        result = confirm_flow_v2_group(
                            self.db,
                            group_id,
                            name=(str(body.get("name") or "").strip() or None),
                            actor=str(body.get("actor") or "user"),
                            reason=str(body.get("reason") or ""),
                            scheduler=self.scheduler,
                        )
                    else:
                        title_ids = body.get("title_ids") or body.get("member_ids") or []
                        if not isinstance(title_ids, list):
                            raise ValueError("title_ids 必须是数组")
                        result = split_flow_v2_group(
                            self.db,
                            group_id,
                            [str(x) for x in title_ids],
                            new_name=(str(body.get("name") or "").strip() or None),
                            actor=str(body.get("actor") or "user"),
                            reason=str(body.get("reason") or ""),
                            scheduler=self.scheduler,
                        )
                except KeyError:
                    raise ApiProblem(404, 4404, "title_group_not_found", "未找到该标题组", "请刷新标题编组页后重试")
                except ValueError as exc:
                    raise ApiProblem(400, 2400, "title_group_action_invalid", "标题组操作无效", str(exc))
                self.events.emit("library.title_grouping_updated", {"coarse_group_id": group_id, "action": action})
                return result

        if path.startswith("/api/v2/review/queue/") and path.endswith("/resolve") and method == "POST":
            item_id = urllib.parse.unquote(path[len("/api/v2/review/queue/"):-len("/resolve")].strip("/"))
            try:
                result = resolve_review_item(
                    self.db,
                    item_id,
                    status=str(body.get("status") or "resolved"),
                    actor=str(body.get("actor") or "user"),
                    reason=str(body.get("reason") or ""),
                )
            except KeyError:
                raise ApiProblem(404, 4404, "review_item_not_found", "未找到该待审项", "请刷新后再试")
            except ValueError as exc:
                raise ApiProblem(400, 2400, "review_action_invalid", "待审项操作无效", str(exc))
            self.events.emit("library.review_queue_updated", {"item_id": item_id, "status": result["status"]})
            return result

        if path == "/api/v2/review/queue" and method == "GET":
            status = (query.get("status", ["pending"])[0] or "pending").strip()
            rows = conn.execute(
                "SELECT * FROM review_queue WHERE status = ? ORDER BY created_at DESC LIMIT 200",
                (status,),
            ).fetchall()
            items = []
            for r in rows:
                try:
                    payload = json.loads(r["payload_json"] or "{}")
                except ValueError:
                    payload = {}
                items.append(
                    {
                        "item_id": r["item_id"],
                        "item_type": r["item_type"],
                        "target_type": r["target_type"],
                        "target_id": r["target_id"],
                        "reason": r["reason"],
                        "payload": payload,
                        "confidence": r["confidence"],
                        "status": r["status"],
                        "created_at": r["created_at"],
                    }
                )
            return {"items": items}

        if path in ("/api/v2/intake/merge-duplicate-series", "/api/v2/intake/recluster") and method == "POST":
            return run_library_flow_v2(
                self.db,
                llm=self.llm,
                root_dir=self.root_dir,
                use_llm=self.llm.is_live_online(),
                blobs=self.blobs,
                scheduler=self.scheduler,
            )

        if path == "/api/v2/intake/pending" and method == "GET":
            pending_rows = conn.execute(
                "SELECT * FROM tasks WHERE state = 'awaiting_approval' AND stage_key = 'raw' ORDER BY created_at DESC"
            ).fetchall()
            items = []
            for pr in pending_rows:
                inp = json.loads(pr["input_json"] or "{}")
                items.append(
                    {
                        "edition_id": pr["edition_id"],
                        "task_id": pr["task_id"],
                        "filename": inp.get("filename", "待确认书稿.txt"),
                        "char_count": inp.get("char_count", 0),
                        "status": "awaiting_approval",
                        "proposal": inp.get("proposal", {}),
                    }
                )
            return {"items": items}

        if path.startswith("/api/v2/intake/") and path.endswith("/candidate") and method == "GET":
            ed_id = urllib.parse.unquote(path.split("/")[4])
            pr = conn.execute(
                "SELECT * FROM tasks WHERE edition_id = ? AND stage_key = 'raw' ORDER BY created_at DESC LIMIT 1",
                (ed_id,),
            ).fetchone()
            if not pr:
                raise ApiProblem(404, 4404, "candidate_not_found", "未找到该待确认候选版本", "可能已完成归组确认")
            inp = json.loads(pr["input_json"] or "{}")
            ed_row = conn.execute("SELECT oph_sketch FROM editions WHERE edition_id = ?", (ed_id,)).fetchone()
            sketch = ed_row["oph_sketch"] if ed_row else None
            cands = []
            for r in conn.execute(
                """SELECT s.series_id, s.name AS series_name, w.work_id, w.title, e.oph_sketch
                   FROM works w
                   JOIN series s ON s.series_id = w.series_id
                   LEFT JOIN editions e ON e.edition_id = w.active_edition_id
                   WHERE w.deleted_at IS NULL AND w.is_hidden = 0 LIMIT 12"""
            ).fetchall():
                sim = oph_similarity(sketch, r["oph_sketch"]) if (sketch and r["oph_sketch"]) else 0.0
                cands.append(
                    {
                        "series_id": r["series_id"],
                        "series_name": r["series_name"],
                        "work_id": r["work_id"],
                        "title": r["title"],
                        "similarity": round(sim, 4),
                    }
                )
            cands.sort(key=lambda x: x["similarity"], reverse=True)
            return {
                "edition_id": ed_id,
                "status": pr["state"],
                "proposal": inp.get("proposal", {}),
                "candidates": cands[:6],
            }

        if path.startswith("/api/v2/intake/") and path.endswith("/confirm") and method == "POST":
            raise ApiProblem(410, 2410, "intake_legacy_removed", "旧版逐本入库确认流程已下线", "请到标题编组页确认作品组，或重新扫描输入目录")

        if path.startswith("/api/v2/works/"):
            parts = path.split("/")
            wid = urllib.parse.unquote(parts[4])
            sub = "/".join(parts[5:])

            if sub == "" and method == "GET":
                wr = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (wid,)).fetchone()
                if not wr:
                    raise ApiProblem(404, 4404, "work_not_found", "未找到该部作品", "该作品可能已移入回收站")
                card = self.build_work_card(wr)
                rs = conn.execute("SELECT * FROM reading_state WHERE work_id = ?", (wid,)).fetchone()
                card["reading_state"] = (
                    {
                        "preferred_mode": rs["preferred_mode"],
                        "last_chunk_idx": int(rs["last_chunk_idx"]),
                        "last_chapter_idx": int(rs["last_chapter_idx"]),
                    }
                    if rs
                    else {"preferred_mode": "dual", "last_chunk_idx": 0, "last_chapter_idx": 0}
                )
                summary_row = conn.execute(
                    "SELECT * FROM work_summaries WHERE work_id = ? AND summary_type = 'book_intro' ORDER BY created_at DESC LIMIT 1",
                    (wid,),
                ).fetchone()
                card["book_summary"] = (
                    {
                        "summary_id": summary_row["summary_id"],
                        "content": summary_row["content"],
                        "model": summary_row["model"],
                        "status": summary_row["status"],
                        "based_on_recap_digest": summary_row["based_on_recap_digest"],
                        "created_at": summary_row["created_at"],
                    }
                    if summary_row
                    else None
                )
                return card

            if sub == "bundle" and method == "GET":
                wr = conn.execute("SELECT 1 FROM works WHERE work_id = ? AND deleted_at IS NULL", (wid,)).fetchone()
                if not wr:
                    raise ApiProblem(404, 4404, "work_not_found", "未找到该部作品", "该作品可能已移入回收站")
                return self.build_work_full_bundle(wid)

            if sub == "" and method == "PATCH":
                return self._patch_work(wid, body)

            if sub == "" and method == "DELETE":
                if query.get("confirm", ["0"])[0] != "1" and not body.get("confirm"):
                    raise ApiProblem(400, 2401, "confirm_required", "移入回收站需要确认参数", "请在弹窗中点击确认移入回收站")
                wr = conn.execute("SELECT * FROM works WHERE work_id = ?", (wid,)).fetchone()
                if not wr:
                    raise ApiProblem(404, 4404, "work_not_found", "未找到作品", "请刷新书架后重试")
                now = utc_now_iso()
                sid = wr["series_id"]
                with self.db.write() as wconn:
                    changes = [{"table": "works", "op": "update", "pk": {"work_id": wid}, "values": {"deleted_at": now}}]
                    # 若被删的是书系主作品，自动提升同书系另一部未删正统作品为主卡
                    ser = wconn.execute("SELECT main_work_id FROM series WHERE series_id = ?", (sid,)).fetchone()
                    if ser and ser["main_work_id"] == wid:
                        nxt = wconn.execute(
                            """SELECT work_id FROM works
                               WHERE series_id = ? AND work_id != ? AND deleted_at IS NULL AND is_hidden = 0
                               ORDER BY (CASE WHEN continuity_lane = 'canonical' THEN 0 ELSE 1 END) ASC, created_at ASC LIMIT 1""",
                            (sid, wid),
                        ).fetchone()
                        changes.append(
                            {
                                "table": "series",
                                "op": "update",
                                "pk": {"series_id": sid},
                                "values": {"main_work_id": nxt["work_id"] if nxt else None},
                            }
                        )
                    op_id = write_with_snapshot(
                        wconn,
                        actor="user",
                        action_type="soft_delete_work",
                        summary=f"将《{wr['title']}》移入回收站（7 天内可无损复原）",
                        changes=changes,
                    )
                return {"ok": True, "op_id": op_id}

            if sub == "reprocess" and method == "POST":
                try:
                    from ..pipelines.flow_v2_pipeline import reprocess_edition_with_flow_v2

                    return reprocess_edition_with_flow_v2(
                        self.db, self.blobs, wid, edition_id=body.get("edition_id"),
                        mode=str(body.get("mode") or "resplit"),
                    )
                except (KeyError, ValueError) as exc:
                    raise ApiProblem(400, 2400, "reprocess_failed", "重跑切片失败", str(exc))

            if sub == "tag-detail" and method == "GET":
                from ..pipelines.tag_prototype import predict_prototype_tags
                from ..pipelines.tagging import collect_work_tag_signals, get_existing_work_tags, get_work_tag_meta, is_work_tags_human_locked
                from ..text.tag_sniffer import TaxonomyGate, evaluate_l0_tagging

                wr = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (wid,)).fetchone()
                if not wr:
                    raise ApiProblem(404, 4404, "work_not_found", "未找到该部作品", "请刷新书架后重试")
                gate = TaxonomyGate.load(self.cfg_dir)
                sig = collect_work_tag_signals(conn, self.blobs, wr)
                l0 = evaluate_l0_tagging(
                    sig["original_filename"] or sig["title"],
                    sig["sample_text"],
                    chapter_titles=sig["chapter_titles"],
                    work_kind=sig["work_kind"],
                    universe_ids=sig["universe_ids"],
                    max_tags=6,
                    cfg_dir=self.cfg_dir,
                )
                protos = predict_prototype_tags(
                    sig["title"], sig["sample_text"], chapter_titles=sig["chapter_titles"], db=self.db, blobs=self.blobs, cfg_dir=self.cfg_dir, top_k=4
                )
                cur_tags = get_existing_work_tags(self.exts, wid)
                meta = get_work_tag_meta(conn, wid)
                return {
                    "work_id": wid,
                    "title": wr["title"],
                    "tags": cur_tags,
                    "human_locked": is_work_tags_human_locked(conn, wid),
                    "tier": "human" if is_work_tags_human_locked(conn, wid) else str(meta.get("tier") or "L0_rule"),
                    "confidence": float(meta.get("confidence") or l0["confidence"]),
                    "evidence": {**l0["evidence"], **(meta.get("evidence") or {})},
                    "l0_candidates": l0["candidates"][:8],
                    "prototype_candidates": protos,
                    "rejected_neologisms": meta.get("rejected_neologisms") or [],
                    "series_conflict": meta.get("series_conflict") or "",
                    "facets": gate.group_by_facets(cur_tags),
                }

            if sub == "retag" and method == "POST":
                from ..pipelines.tagging import run_work_tagging

                wr = conn.execute("SELECT 1 FROM works WHERE work_id = ? AND deleted_at IS NULL", (wid,)).fetchone()
                if not wr:
                    raise ApiProblem(404, 4404, "work_not_found", "未找到该部作品", "请刷新书架后重试")
                force_llm = bool(body.get("force_llm", False))
                force_unlock = bool(body.get("force_unlock", False))
                res = run_work_tagging(
                    self.db,
                    self.blobs,
                    self.exts,
                    self.llm,
                    wid,
                    self.cfg_dir,
                    force_llm=force_llm,
                    force_unlock=force_unlock,
                )
                updated_row = self.db.read_conn().execute("SELECT * FROM works WHERE work_id = ?", (wid,)).fetchone()
                return {**res, "work_card": self.build_work_card(updated_row)}

            if sub == "structure" and method == "GET":
                return self.build_structure_only(wid)

            if sub == "reading-overview" and method == "GET":
                from ..pipelines.text_products import build_reading_overview

                work = conn.execute(
                    "SELECT work_id, active_edition_id, synopsis_digest FROM works WHERE work_id = ? AND deleted_at IS NULL",
                    (wid,),
                ).fetchone()
                if work is None:
                    raise ApiProblem(404, 4404, "work_not_found", "未找到该部作品", "请刷新书架后重试")
                return build_reading_overview(conn, work)

            if sub == "products" and method == "GET":
                from ..pipelines.text_products import build_six_products

                try:
                    return build_six_products(self.db, wid)
                except KeyError:
                    raise ApiProblem(404, 4404, "work_not_found", "未找到该部作品", "请刷新书架后重试")

            if sub == "reading-state" and method == "PUT":
                with self.db.write() as wconn:
                    wconn.execute(
                        """INSERT INTO reading_state(work_id, preferred_mode, last_chunk_idx, last_chapter_idx, chunk_scroll, chapter_scroll, bookmarks_json, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(work_id) DO UPDATE SET
                             preferred_mode = excluded.preferred_mode,
                             last_chunk_idx = excluded.last_chunk_idx,
                             last_chapter_idx = excluded.last_chapter_idx,
                             chunk_scroll = excluded.chunk_scroll,
                             chapter_scroll = excluded.chapter_scroll,
                             bookmarks_json = excluded.bookmarks_json,
                             updated_at = excluded.updated_at""",
                        (
                            wid,
                            body.get("preferred_mode", "dual"),
                            int(body.get("last_chunk_idx", 0)),
                            int(body.get("last_chapter_idx", 0)),
                            float(body.get("chunk_scroll", 0.0)),
                            float(body.get("chapter_scroll", 0.0)),
                            json.dumps(body.get("bookmarks", []), ensure_ascii=False),
                            utc_now_iso(),
                        ),
                    )
                if self.db.get_settings_dict().get("autopilot_enabled", True):
                    try:
                        self.scheduler.enqueue_autopilot_for_work(wid, spotlight=True)
                    except Exception:
                        pass
                return {"ok": True}

            if sub == "relations" and method == "GET":
                return self.rel_pipe.get_relations_payload(wid)

            if sub == "relations/candidates" and method == "GET":
                rel = self.rel_pipe.get_relations_payload(wid)
                return {"items": rel.get("candidates", [])}

            if sub == "relations/check" and method == "POST":
                rel = self.rel_pipe.get_relations_payload(wid)
                return rel.get("check", {"evidence_coverage": 1.0, "issues": []})

            if sub == "relations/check/apply-safe" and method == "POST":
                return self.rel_pipe.apply_safe_fixes(wid)

            if sub == "relations/patch" and method == "POST":
                return self.scheduler.enqueue_task(wid, "graph", priority=85, input_payload={"pairs": body.get("pairs", [])})

            if sub == "persons" and method == "GET":
                cap_q = query.get("spoiler_chunk_cap", [None])[0]
                cap_val = int(cap_q) if (cap_q is not None and str(cap_q).lstrip("-").isdigit()) else None
                return {"items": self.build_persons_for_work(
                    wid, spoiler_chunk_cap=cap_val, preview_all=query.get("preview_all", ["0"])[0] == "1",
                )}

            if sub.startswith("persons/") and method == "POST":
                sub_parts = sub.split("/")
                if len(sub_parts) == 3 and sub_parts[2] in ("soul-pack", "micro-turn"):
                    from ..pipelines.persona_soul import generate_soul_pack_on_demand, run_micro_encounter_turn

                    eid = urllib.parse.unquote(sub_parts[1])
                    act_kind = sub_parts[2]
                    cap_in = body.get("spoiler_chunk_cap")
                    cap_val = int(cap_in) if (cap_in is not None and str(cap_in).lstrip("-").isdigit()) else None
                    rel_p = self.rel_pipe.get_relations_payload(wid)
                    try:
                        if act_kind == "soul-pack":
                            res = generate_soul_pack_on_demand(
                                self.root_dir,
                                self.db,
                                self.exts,
                                self.llm,
                                rel_p,
                                work_id=wid,
                                entity_id=eid,
                                spoiler_chunk_cap=cap_val,
                                preview_all=body.get("preview_all") is True,
                                force=bool(body.get("force", False)),
                            )
                            persons_now = self.build_persons_for_work(
                                wid, spoiler_chunk_cap=res["spoiler_cap_chunk"], rel_payload=rel_p,
                                preview_all=body.get("preview_all") is True,
                            )
                            person_obj = next((p for p in persons_now if p["entity_id"] == eid), None)
                            return {**res, "person": person_obj}
                        return run_micro_encounter_turn(
                            self.root_dir,
                            self.db,
                            self.exts,
                            self.llm,
                            rel_p,
                            work_id=wid,
                            entity_id=eid,
                            user_action=str(body.get("action") or ""),
                            spoiler_chunk_cap=cap_val,
                            preview_all=body.get("preview_all") is True,
                            history=body.get("history") if isinstance(body.get("history"), list) else None,
                        )
                    except KeyError as exc:
                        raise ApiProblem(404, 4404, "entity_not_found", str(exc), "请刷新人物页后重试") from exc
                    except PermissionError as exc:
                        raise ApiProblem(403, 4403, "spoiler_locked", str(exc), "继续阅读后续章节后自动解锁") from exc
                    except ValueError as exc:
                        raise ApiProblem(400, 2400, "invalid_action", str(exc), "请输入具体的试探话语或动作") from exc

            if sub == "persons" and method == "POST":
                created = self.dossier_pipe.add_manual_persons(wid, list(body.get("names", [])))
                # 若整本书已有确认脉络片，自动为新添角色排入 dossier 任务（04 §6.4）
                dossier_enqueued = False
                w_row = conn.execute("SELECT active_edition_id FROM works WHERE work_id = ?", (wid,)).fetchone()
                if w_row and w_row["active_edition_id"]:
                    app_cnt = conn.execute(
                        "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state = 'approved'",
                        (w_row["active_edition_id"],),
                    ).fetchone()["c"]
                    if int(app_cnt) > 0:
                        self.scheduler.enqueue_task(wid, "dossier", priority=75)
                        dossier_enqueued = True
                return {"items": created, "dossier_enqueued": dossier_enqueued}

            if sub == "art/slots" and method == "GET":
                eid = (query.get("entity_id", [""])[0]).strip() or None
                rows = conn.execute(
                    """SELECT * FROM extension_values
                       WHERE ext_key = 'art.slot' AND ((target_kind = 'work' AND target_id = ?) OR (? IS NOT NULL AND target_kind = 'entity' AND target_id = ?))
                       ORDER BY version_no DESC""",
                    (wid, eid, eid),
                ).fetchall()
                by_slot: dict[str, list[dict[str, Any]]] = {k: [] for k in ACTIVE_11_SLOTS}
                for sr in rows:
                    sk = sr["sub_key"]
                    if sk in by_slot and sr["blob_sha256"]:
                        by_slot[sk].append(
                            {
                                "value_id": sr["value_id"],
                                "version_no": int(sr["version_no"]),
                                "is_active": bool(sr["is_active"]),
                                "blob_url": self._blob_url(sr["blob_sha256"]),
                                "created_at": sr["created_at"],
                            }
                        )
                return {"items": [{"slot": k, "versions": v} for k, v in by_slot.items()]}

        if path.startswith("/api/v2/chunks/"):
            parts = path.split("/")
            cid = urllib.parse.unquote(parts[4])
            sub = "/".join(parts[5:])
            ck = conn.execute(
                "SELECT c.*, e.work_id FROM chunks c JOIN editions e ON e.edition_id = c.edition_id WHERE c.chunk_id = ?",
                (cid,),
            ).fetchone()
            if not ck:
                raise ApiProblem(404, 4404, "chunk_not_found", "未找到该切片", "请刷新阅读页后重试")

            if sub == "dual-view" and method == "GET":
                return self.build_single_chunk_dualview(cid)

            if sub == "revisions" and method == "GET":
                revs = conn.execute(
                    "SELECT revision_no, recap_title, recap_markdown, created_at, created_by FROM chunk_revisions WHERE chunk_id = ? ORDER BY revision_no ASC",
                    (cid,),
                ).fetchall()
                return {"items": [dict(r) for r in revs]}

            if sub == "recap" and method == "PUT":
                new_title = str(body.get("recap_title") or ck["recap_title"]).strip()
                new_md = str(body.get("recap_markdown") or "").strip()
                with self.db.write() as wconn:
                    rev_no = int(wconn.execute("SELECT COALESCE(MAX(revision_no), 0) AS m FROM chunk_revisions WHERE chunk_id = ?", (cid,)).fetchone()["m"]) + 1
                    wconn.execute(
                        "INSERT INTO chunk_revisions(revision_id, chunk_id, revision_no, recap_title, recap_markdown, created_by, created_at) VALUES (?, ?, ?, ?, ?, 'human', ?)",
                        (new_id("rev"), cid, rev_no, new_title, new_md, utc_now_iso()),
                    )
                    op_id = write_with_snapshot(
                        wconn,
                        actor="user",
                        action_type="edit_recap",
                        summary=f"修订第 {int(ck['chunk_idx']) + 1} 片故事脉络",
                        changes=[
                            {
                                "table": "chunks",
                                "op": "update",
                                "pk": {"chunk_id": cid},
                                "values": {
                                    "recap_title": new_title,
                                    "recap_markdown": new_md,
                                    "recap_char_count": len(new_md),
                                    "recap_state": "draft_ready",
                                    "review_source": "none",
                                    "quality_score": None,
                                    "approved_digest": "",
                                },
                            }
                        ],
                    )
                return {"ok": True, "op_id": op_id}

            if sub == "approve" and method == "POST":
                all_ready = bool(body.get("all_ready", False))
                targets = (
                    conn.execute("SELECT * FROM chunks WHERE edition_id = ? AND recap_state = 'draft_ready'", (ck["edition_id"],)).fetchall()
                    if all_ready
                    else [ck]
                )
                for t_ck in targets:
                    if len(t_ck["recap_markdown"] or "") < 40:
                        raise ApiProblem(409, 2112, "recap_too_short", "脉络字数不足", "补充关键情节后再点击确认这一片")
                changes = []
                for t_ck in targets:
                    app_dig = sha256_text(f"{t_ck['slice_digest']}|{sha256_text(t_ck['recap_markdown'])}")
                    changes.append(
                        {
                            "table": "chunks",
                            "op": "update",
                            "pk": {"chunk_id": t_ck["chunk_id"]},
                            "values": {"recap_state": "approved", "review_source": "human_approved", "approved_digest": app_dig},
                        }
                    )
                with self.db.write() as wconn:
                    op_id = write_with_snapshot(wconn, "user", "approve_chunk", f"确认 {len(changes)} 片故事脉络", changes)
                if changes:
                    self.scheduler.enqueue_task(str(ck["work_id"]), "work_details", priority=75)
                    self.scheduler.queue_book_intro_if_complete(str(ck["work_id"]), str(ck["edition_id"]))
                return {"ok": True, "approved_count": len(changes), "op_id": op_id}

        if path.startswith("/api/v2/entities/"):
            eid = urllib.parse.unquote(path.split("/")[4])
            if method == "GET":
                ent = conn.execute("SELECT * FROM entities WHERE entity_id = ?", (eid,)).fetchone()
                if not ent:
                    raise ApiProblem(404, 4404, "entity_not_found", "未找到该人物实体", "请刷新人物页后重试")
                cap_raw = query.get("spoiler_chunk_cap", [None])[0]
                cap = int(cap_raw) if cap_raw is not None and str(cap_raw).isdigit() else None
                if cap is not None and int(ent["first_chunk_idx"]) > cap:
                    raise ApiProblem(403, 4403, "spoiler_locked", "该角色在当前阅读进度尚未出场", "继续阅读后续章节后自动解锁")
                dossiers = self.exts.get_effective_values("entity", eid, "entity.dossier", spoiler_chunk_cap=cap)
                vspecs = self.exts.get_effective_values("entity", eid, "entity.visual_spec", spoiler_chunk_cap=cap)
                return {
                    **dict(ent),
                    "aliases": json.loads(ent["aliases_json"] or "[]"),
                    "avatar_url": self._resolve_portrait_url(ent["primary_image_sha"], ent["name"]),
                    "dossiers": dossiers,
                    "visual_specs": vspecs,
                }
            if method == "PATCH":
                if "visual_spec" in body:
                    self.exts.put_value(
                        "entity",
                        eid,
                        "entity.visual_spec",
                        body["visual_spec"],
                        sub_key="default",
                        time_slice="early",
                        origin_type="authored",
                        source_layer="human",
                    )
                vals: dict[str, Any] = {}
                if "name" in body:
                    nm_clean = clean_person_name(body["name"])
                    if nm_clean:
                        vals["name"] = nm_clean
                if "brief" in body:
                    vals["brief"] = clean_str(body["brief"], max_len=600, allow_multiline=True)
                if "role_tier" in body and body["role_tier"] in ("protagonist", "core", "supporting", "minor"):
                    vals["role_tier"] = body["role_tier"]
                if "aliases" in body and isinstance(body["aliases"], list):
                    clean_al = [clean_person_name(a) for a in body["aliases"][:12]]
                    vals["aliases_json"] = json.dumps([a for a in clean_al if a], ensure_ascii=False)
                if vals:
                    vals["source_layer"] = "human"
                    vals["updated_at"] = utc_now_iso()
                    with self.db.write() as wconn:
                        write_with_snapshot(
                            wconn,
                            "user",
                            "edit_entity",
                            f"编辑角色资料 {eid}",
                            [{"table": "entities", "op": "update", "pk": {"entity_id": eid}, "values": vals}],
                        )
                return {"ok": True}

        if path == "/api/v2/art/requests" and method == "POST":
            wid = body["work_id"]
            eid = body.get("entity_id")
            slots = list(body.get("slots", ["portrait"]))
            plan = self.dossier_pipe.validate_slots_and_plan_art_tasks(wid, eid, slots, bool(body.get("regenerate_spec", False)))
            tids: list[str] = []
            if plan["needs_llm_prereq"]:
                r_d = self.scheduler.enqueue_task(wid, "dossier", priority=60, created_by="user")
                if not r_d.get("deduplicated"):
                    tids.append(r_d["task_id"])
            return {
                "task_ids": tids,
                "frozen": True,
                "message": "生图阶段已冻结：本次只重新抽取角色外貌文字设定（appearance_text），不再生成占位图",
            }

        if path.startswith("/api/v2/art/slots/") and path.endswith("/activate") and method == "POST":
            vid = urllib.parse.unquote(path.split("/")[5])
            row = conn.execute("SELECT * FROM extension_values WHERE value_id = ?", (vid,)).fetchone()
            if row:
                with self.db.write() as wconn:
                    wconn.execute(
                        "UPDATE extension_values SET is_active = CASE WHEN value_id = ? THEN 1 ELSE 0 END WHERE target_kind = ? AND target_id = ? AND ext_key = 'art.slot' AND sub_key = ?",
                        (vid, row["target_kind"], row["target_id"], row["sub_key"]),
                    )
                    if row["target_kind"] == "entity" and row["sub_key"] == "portrait" and row["blob_sha256"]:
                        wconn.execute("UPDATE entities SET primary_image_sha = ? WHERE entity_id = ?", (row["blob_sha256"], row["target_id"]))
            return {"ok": True}

        if path == "/api/v2/tasks" and method == "GET":
            clauses = ["t.state != 'awaiting_approval'"]
            args: list[Any] = []
            if query.get("state"):
                clauses.append("t.state = ?")
                args.append(query["state"][0])
            if query.get("work_id"):
                clauses.append("t.work_id = ?")
                args.append(query["work_id"][0])
            if query.get("stage"):
                clauses.append("t.stage_key = ?")
                args.append(query["stage"][0])
            if query.get("waits_for_person"):
                clauses.append("t.waits_for_person = ?")
                args.append(int(query["waits_for_person"][0]))
            limit = min(500, max(1, int(query.get("limit", ["80"])[0])))
            offset = max(0, int(query.get("offset", ["0"])[0]))
            where_sql = " AND ".join(clauses)
            tot = conn.execute(f"SELECT COUNT(*) AS c FROM tasks t WHERE {where_sql}", args).fetchone()["c"]
            t_rows = conn.execute(
                f"""SELECT t.*, w.title AS work_title FROM tasks t
                    LEFT JOIN works w ON w.work_id = t.work_id
                    WHERE {where_sql}
                    ORDER BY t.created_at DESC LIMIT ? OFFSET ?""",
                [*args, limit, offset],
            ).fetchall()
            items = [
                {
                    "task_id": t["task_id"],
                    "dedup_key": t["dedup_key"],
                    "work_id": t["work_id"],
                    "edition_id": t["edition_id"],
                    "work_title": t["work_title"] or "馆藏任务",
                    "stage_key": t["stage_key"],
                    "chunk_idx": t["chunk_idx"],
                    "resource": t["resource"],
                    "required_model": t["required_model"],
                    "priority": int(t["priority"]),
                    "state": t["state"],
                    "retry_count": int(t["retry_count"]),
                    "waits_for_person": int(t["waits_for_person"]),
                    "error_detail": t["error_detail"],
                    "progress": {"cur": int(t["progress_cur"]), "total": int(t["progress_total"]), "note": t["progress_note"]},
                    "created_at": t["created_at"],
                    "started_at": t["started_at"],
                    "finished_at": t["finished_at"],
                }
                for t in t_rows
            ]
            return {"items": items, "total": int(tot)}

        if path == "/api/v2/tasks" and method == "POST":
            try:
                return self.scheduler.enqueue_task(
                    work_id=body["work_id"],
                    stage_key=body["stage_key"],
                    chunk_idx=body.get("chunk_idx"),
                    required_model=body.get("model_override"),
                    auto_chain=bool(body.get("auto_chain") or body.get("chain_downstream")),
                )
            except ApprovalRequiredError as aerr:
                raise ApiProblem(
                    409,
                    2110,
                    "recap_not_approved",
                    "这本书自身尚无已确认的故事脉络片（家族/标题组确认不等于作品脉络确认），请先完成并确认本书 recap 再排后续阶段",
                    str(aerr),
                )

        if path.startswith("/api/v2/tasks/") and method == "GET":
            tid = urllib.parse.unquote(path.split("/")[4])
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            if not row:
                raise ApiProblem(404, 4404, "task_not_found", "未找到该任务", "请刷新任务队列")
            d = dict(row)
            for jf in ("input_json", "checkpoint_json", "result_json"):
                d[jf] = json.loads(d[jf] or "{}")
            return d

        if path.startswith("/api/v2/tasks/") and path.endswith("/retry") and method == "POST":
            tid = urllib.parse.unquote(path.split("/")[4])
            return self.scheduler.retry_failed_task(tid, body.get("model_override"))

        if path.startswith("/api/v2/tasks/") and path.endswith("/cancel") and method == "POST":
            tid = urllib.parse.unquote(path.split("/")[4])
            with self.db.write() as wconn:
                wconn.execute("UPDATE tasks SET state = 'cancelled', waits_for_person = 0 WHERE task_id = ? AND state IN ('queued','paused','failed')", (tid,))
            self.scheduler.notify_queue_changed()
            return {"ok": True}

        if path.startswith("/api/v2/tasks/") and path.endswith("/priority") and method == "POST":
            tid = urllib.parse.unquote(path.split("/")[4])
            return self.scheduler.adjust_task_priority(tid, int(body.get("priority", 70)))

        if path.startswith("/api/v2/tasks/") and path.endswith("/pause") and method == "POST":
            tid = urllib.parse.unquote(path.split("/")[4])
            return self.scheduler.pause_task(tid)

        if path.startswith("/api/v2/tasks/") and path.endswith("/resume") and method == "POST":
            tid = urllib.parse.unquote(path.split("/")[4])
            return self.scheduler.resume_task(tid)

        ext_agent_resp = self.assistant.dispatch_extension_routes(method, path, query, body)
        if ext_agent_resp is not None:
            return ext_agent_resp

        if path == "/api/v2/assistant/actions" and method == "GET":
            return {"items": ASSISTANT_ACTIONS_CATALOG}

        if path == "/api/v2/assistant/tools" and method == "GET":
            return {"items": self.assistant.tool_registry.catalog()}

        if path == "/api/v2/assistant/tool-metrics" and method == "GET":
            return {"items": self.assistant.memory.get_tool_metrics(), "summary": self.assistant.memory.render_tool_metrics(limit=12)}

        if path == "/api/v2/assistant/evolution" and method == "GET":
            return self.assistant.evolution.assess(limit=int((query.get("limit", ["500"])[0]) or 500))

        if path == "/api/v2/assistant/sessions" and method == "GET":
            role_q = (query.get("role", [""])[0]).strip() or None
            return self.assistant.list_sessions_and_messages(role=role_q)

        if path.startswith("/api/v2/assistant/sessions/") and path.endswith("/messages") and method == "GET":
            sid = urllib.parse.unquote(path.split("/")[5])
            m_rows = conn.execute(
                "SELECT * FROM assistant_messages WHERE session_id = ? ORDER BY created_at ASC",
                (sid,),
            ).fetchall()
            return {"session_id": sid, "items": [dict(m) for m in m_rows]}

        if path.startswith("/api/v2/assistant/turns/") and path.endswith("/cancel") and method == "POST":
            tid = urllib.parse.unquote(path[len("/api/v2/assistant/turns/"):-len("/cancel")]).strip("/")
            if not tid or "/" in tid:
                raise ValueError("turn_id 不合法")
            return {"ok": self.assistant.cancel_turn(tid), "turn_id": tid}

        if path == "/api/v2/assistant/chat" and method == "POST":
            safe_msg = clean_str(body.get("message", ""), max_len=1200, allow_multiline=True, field_label="对话消息", required=True)
            return self.assistant.chat(
                role=clean_str(body.get("role", "steward"), max_len=24) or "steward",
                message=safe_msg,
                work_id=body.get("work_id"),
                entity_id=body.get("entity_id"),
                spoiler_chunk_cap=body.get("spoiler_chunk_cap"),
                session_id=body.get("session_id"),
                context=body.get("context"),
                client_turn_id=body.get("client_turn_id"),
            )

        if path == "/api/v2/assistant/execute-l2" and method == "POST":
            act_name = str(body.get("action") or body.get("name") or "")
            act_args = dict(body.get("args") or {})
            return self.assistant.execute_l2_action(act_name, act_args)

        if path == "/api/v2/assistant/proposals" and method == "GET":
            st_filter = (query.get("status", [""])[0]).strip()
            sql = "SELECT * FROM change_proposals"
            p_args: list[Any] = []
            if st_filter:
                sql += " WHERE status = ?"
                p_args.append(st_filter)
            sql += " ORDER BY created_at DESC LIMIT 50"
            p_rows = conn.execute(sql, p_args).fetchall()
            return {
                "items": [
                    {
                        "proposal_id": p["proposal_id"],
                        "title": p["title"],
                        "reason": p["reason"],
                        "items": json.loads(p["items_json"] or "[]"),
                        "action": json.loads(p["action_json"] or "{}"),
                        "impact": json.loads(p["impact_json"] or "{}"),
                        "status": p["status"],
                        "op_id": p["op_id"],
                        "created_at": p["created_at"],
                    }
                    for p in p_rows
                ]
            }

        if path.startswith("/api/v2/assistant/proposals/") and method == "POST":
            parts = path.split("/")
            pid = urllib.parse.unquote(parts[5])
            verb = parts[6]
            return self.assistant.resolve_proposal(pid, approve=(verb == "approve"), boss_feedback=str(body.get("feedback") or ""))

        if path == "/api/v2/extensions/definitions" and method == "GET":
            inc_all = query.get("all", ["1"])[0] == "1"
            return {"items": self.exts.list_definitions(include_disabled=inc_all)}

        if path == "/api/v2/extensions/definitions" and method == "POST":
            rec = self.exts.register_definition(
                ext_key=body["ext_key"],
                display_name=body["display_name"],
                target_kind=body.get("target_kind", "chunk"),
                json_schema=body.get("json_schema"),
                ui_slot=body.get("ui_slot", "reader.margin.widgets"),
                ui_renderer=body.get("ui_renderer", "key_value_cards"),
            )
            if body.get("sample_payload") and body.get("sample_target_id"):
                self.exts.put_value(
                    target_kind=rec["target_kind"],
                    target_id=body["sample_target_id"],
                    ext_key=rec["ext_key"],
                    payload=body["sample_payload"],
                    origin_type="authored",
                    source_layer="human",
                )
            self.events.emit("extension.updated", {"target_kind": rec["target_kind"], "target_id": body.get("sample_target_id", ""), "ext_key": rec["ext_key"], "sub_key": "default"})
            return rec

        if path == "/api/v2/extensions/definitions/toggle" and method == "POST":
            ek = body["ext_key"]
            with self.db.write() as wconn:
                wconn.execute("UPDATE extension_definitions SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END WHERE ext_key = ?", (ek,))
            return {"ok": True}

        if path == "/api/v2/extensions/values" and method == "GET":
            tk = (query.get("target_kind", [""])[0]).strip() or None
            tid = (query.get("target_id", [""])[0]).strip() or None
            ek = (query.get("ext_key", [""])[0]).strip() or None
            clauses = ["1=1"]
            v_args: list[Any] = []
            if tk:
                clauses.append("target_kind = ?")
                v_args.append(tk)
            if tid:
                clauses.append("target_id = ?")
                v_args.append(tid)
            if ek:
                clauses.append("ext_key = ?")
                v_args.append(ek)
            v_rows = conn.execute(
                f"SELECT * FROM extension_values WHERE {' AND '.join(clauses)} ORDER BY version_no DESC LIMIT 200",
                v_args,
            ).fetchall()
            out = []
            for r in v_rows:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json") or "{}")
                d["quote_ids"] = json.loads(d.pop("quote_ids_json") or "[]")
                d["is_active"] = bool(d["is_active"])
                out.append(d)
            return {"items": out}

        if path == "/api/v2/extensions/values" and method == "PUT":
            res = self.exts.put_value(
                target_kind=str(body["target_kind"]),
                target_id=str(body["target_id"]),
                ext_key=str(body["ext_key"]),
                payload=body.get("payload", {}),
                sub_key=str(body.get("sub_key", "default")),
                time_slice=str(body.get("time_slice", "all")),
                valid_from_chunk=int(body.get("valid_from_chunk", 0)),
                origin_type=str(body.get("origin_type", "authored")),
                source_layer="human",
                quote_ids=list(body.get("quote_ids", [])),
            )
            self.events.emit(
                "extension.updated",
                {
                    "target_kind": body["target_kind"],
                    "target_id": body["target_id"],
                    "ext_key": body["ext_key"],
                    "sub_key": body.get("sub_key", "default"),
                },
            )
            return res or {"ok": True}

        if path.startswith("/api/v2/extensions/values/") and path.endswith("/activate") and method == "POST":
            vid = urllib.parse.unquote(path.split("/")[5])
            row = conn.execute("SELECT * FROM extension_values WHERE value_id = ?", (vid,)).fetchone()
            if not row:
                raise ApiProblem(404, 4404, "ext_value_not_found", "未找到该扩展值版本", "请刷新页面后重试")
            with self.db.write() as wconn:
                wconn.execute(
                    """UPDATE extension_values SET is_active = CASE WHEN value_id = ? THEN 1 ELSE 0 END
                       WHERE target_kind = ? AND target_id = ? AND ext_key = ? AND sub_key = ? AND time_slice = ?""",
                    (vid, row["target_kind"], row["target_id"], row["ext_key"], row["sub_key"], row["time_slice"]),
                )
            return {"ok": True}

        if path.startswith("/api/v2/extensions/values/") and method == "DELETE":
            vid = urllib.parse.unquote(path.split("/")[5])
            row = conn.execute("SELECT * FROM extension_values WHERE value_id = ?", (vid,)).fetchone()
            if not row:
                raise ApiProblem(404, 4404, "ext_value_not_found", "未找到该扩展值", "请刷新页面后重试")
            with self.db.write() as wconn:
                op_id = write_with_snapshot(
                    wconn,
                    actor="user",
                    action_type="delete_extension_value",
                    summary=f"删除扩展值 {row['ext_key']} ({row['sub_key']})",
                    changes=[{"table": "extension_values", "op": "delete", "pk": {"value_id": vid}}],
                )
            return {"ok": True, "op_id": op_id}

        # ---------- 实时数字人语音通话（对标 hex-ai-girlfriend，严格仅限人物角色页调用） ----------
        if path == "/api/v2/digital-human/config":
            if method == "GET":
                return load_dh_config(self.root_dir)
            if method in ("PUT", "PATCH", "POST"):
                return save_dh_config(self.root_dir, body)

        if path == "/api/v2/digital-human/health" and method == "GET":
            return check_dh_health(self.root_dir, llm=self.llm)

        if path == "/api/v2/digital-human/persona" and method == "GET":
            wid = (query.get("work_id", [""])[0]).strip()
            eid = (query.get("entity_id", [""])[0]).strip()
            cap = int((query.get("spoiler_chunk_cap", ["0"])[0]) or 0)
            cfg = load_dh_config(self.root_dir)
            custom = (cfg.get("custom_personas") or {}).get(eid)
            if custom:
                return {"entity_id": eid, "persona_md": custom, "is_custom": True}
            w_row = conn.execute("SELECT title FROM works WHERE work_id = ?", (wid,)).fetchone()
            e_row = conn.execute("SELECT name, brief FROM entities WHERE entity_id = ?", (eid,)).fetchone()
            p_md = build_default_persona_md(
                w_row["title"] if w_row else "馆藏作品",
                e_row["name"] if e_row else "角色",
                e_row["brief"] if e_row else "",
                cap,
            )
            return {"entity_id": eid, "persona_md": p_md, "is_custom": False}

        if path == "/api/v2/digital-human/session" and method == "POST":
            active = bool(body.get("active", False))
            snap = self.scheduler.set_foreground_voice_active(active)
            return {"ok": True, "foreground_voice_active": active, "scheduler": snap}

        if path == "/api/v2/digital-human/turn" and method == "POST":
            wid = str(body.get("work_id") or "")
            eid = str(body.get("entity_id") or "")
            if not wid or not eid:
                raise ApiProblem(400, 2400, "missing_entity", "缺少书籍或角色标识", "请先在人物角色页选择一位角色")
            return run_digital_human_turn(
                self.root_dir,
                self.db,
                self.exts,
                work_id=wid,
                entity_id=eid,
                spoiler_chunk_cap=int(body.get("spoiler_chunk_cap", 0) or 0),
                message=str(body.get("message") or ""),
                interrupted=bool(body.get("interrupted", False)),
                history=body.get("history") if isinstance(body.get("history"), list) else None,
                llm=self.llm,
            )

        if path == "/api/v2/settings" and method in ("GET", "PUT", "PATCH"):
            if method in ("PUT", "PATCH"):
                safe_settings = clamp_settings_payload(body)
                return self.db.update_settings(safe_settings)
            return self.db.get_settings_dict()

        if path == "/api/v2/model/stop" and method == "POST":
            result = llm_service.stop(self.root_dir)
            self.llm._health_cache_ts = 0.0
            self.llm._health_cache_ok = False
            self.scheduler._set_gpu_state("GPU_IDLE", vram_mb=380)
            self.scheduler.current_task_info = None
            return result

        if path == "/api/v2/model/start" and method == "POST":
            result = llm_service.start_if_needed(self.root_dir, port=18767)
            if not result.get("ok"):
                reason = str(result.get("reason") or result.get("phase") or "unknown")
                hint_map = {
                    "no_model_profile": "未找到可用模型档案，请在「设置 → 模型」填写真实 GGUF 路径并启用保存",
                    "disabled_model": "当前模型档案处于停用状态，请先在「设置 → 模型」启用并保存",
                    "model_file_missing": f"模型文件不存在：{result.get('model_path') or result.get('model') or ''}",
                    "llama_server_missing": "未找到 llama-server.exe，请确认 LM Studio 后端或 runtime/llama 目录存在",
                }
                raise ApiProblem(409, 2409, "model_start_blocked", "本地模型未能启动", hint_map.get(reason, reason), detail=reason)
            self.llm._health_cache_ts = 0.0
            self.llm._health_cache_ok = False
            self.scheduler._set_gpu_state("GPU_LLM_ACTIVE")
            return {**result, "active_model": self.llm.active_model}

        if path == "/api/v2/model/validate" and method == "POST":
            name = str(body.get("name") or "").strip()
            candidate_cfg = load_config(self.root_dir, "models.json", self._default_models_cfg(), local_overlay=True)
            profile_override = body.get("profile")
            if isinstance(profile_override, dict) and name:
                locals_list = [dict(p) for p in candidate_cfg.get("local", []) if isinstance(p, dict)]
                for i, item in enumerate(locals_list):
                    if item.get("name") == name:
                        locals_list[i] = {**item, **profile_override, "name": name}
                        break
                else:
                    locals_list.append({**profile_override, "name": name})
                candidate_cfg["local"] = locals_list
            return llm_service.probe_model_profile(self.root_dir, name, config_override=candidate_cfg)

        if path == "/api/v2/settings/models" and method in ("GET", "PUT"):
            model_runtime = None
            if method == "PUT":
                cfg_path = self.cfg_dir / "models.local.json"
                previous_bytes = cfg_path.read_bytes() if cfg_path.exists() else None
                previous_active = self.llm.active_model
                requested_active = str(body.get("active_local") or "").strip()
                if requested_active:
                    candidate_cfg = load_config(self.root_dir, "models.json", self._default_models_cfg(), local_overlay=True)
                    if isinstance(body.get("local"), list):
                        candidate_cfg["local"] = body["local"]
                    validation = llm_service.validate_model_profile(self.root_dir, requested_active, config_override=candidate_cfg)
                    if not validation.get("ok"):
                        choices = "、".join(item["name"] for item in validation.get("available", [])) or "暂无可用本地档案"
                        reason_text = {
                            "unknown_model": "没有找到这个模型档案",
                            "disabled_model": "这个模型档案已禁用",
                            "model_file_missing": "这个模型的文件不存在",
                        }.get(validation.get("reason"), "模型档案校验失败")
                        raise ApiProblem(400, 2400, "invalid_model_profile", reason_text, f"可选档案：{choices}")
                for c in body.get("cloud", []):
                    if "api_key" in c:
                        raw_k = str(c.pop("api_key")).strip()
                        if raw_k and "****" not in raw_k:
                            self.cloud.save_secret_key(c.get("name", "deepseek"), raw_k)
                self.cfg_dir.mkdir(parents=True, exist_ok=True)
                overlay_body = dict(body)
                if requested_active:
                    # 用户在设置页点“设为当前”即视为把该模型设为主模型，空闲时不再被自动切回
                    overlay_body["main_local"] = requested_active
                cfg_path.write_text(json.dumps(overlay_body, ensure_ascii=False, indent=2), encoding="utf-8")
                if requested_active and requested_active != previous_active:
                    previous_running = llm_service.actual_model_name(self.root_dir) or previous_active

                    def _emit_switch_progress(stage: str, message: str) -> None:
                        self.events.emit(
                            "model.switch_progress",
                            {"model": requested_active, "previous_model": previous_running or "", "stage": stage, "message": message},
                        )

                    model_runtime = llm_service.switch_model(
                        self.root_dir,
                        requested_active,
                        port=18767,
                        previous_model=previous_running or None,
                        previous_overlay_bytes=previous_bytes,
                        progress=_emit_switch_progress,
                    )
                    if not model_runtime.get("ok"):
                        if previous_bytes is not None:
                            cfg_path.write_bytes(previous_bytes)
                        elif cfg_path.exists():
                            cfg_path.unlink()
                        self.llm.active_model = previous_active
                        self.events.emit(
                            "model.switch_progress",
                            {
                                "model": requested_active,
                                "previous_model": previous_running or "",
                                "stage": "rolled_back",
                                "message": f"切换失败，已恢复原模型 {previous_running or previous_active or '默认'}",
                            },
                        )
                        detail = model_runtime.get("stop", {}).get("reason") or model_runtime.get("reason") or model_runtime.get("phase")
                        raise ApiProblem(
                            409,
                            2409,
                            "model_switch_blocked",
                            "本次模型切换没有完成",
                            f"当前配置已自动恢复为 {previous_running or previous_active or '原模型'}，请确认模型服务由图书馆进程管理且目标档案可用",
                            detail=str(detail or "切换失败"),
                        )
                    self.llm.active_model = requested_active
                    self.events.emit("gpu.state_changed", {"state": self.scheduler.gpu_state, "active_model": requested_active, "vram_used_mb": self.scheduler.vram_used_mb, "vram_total_mb": self.scheduler.vram_total_mb})
                if body.get("stage_models"):
                    local_cfg = load_config(self.root_dir, "models.json", {}, local_overlay=True)
                    local_cfg["stage_models"] = body["stage_models"]
                    cfg_path.write_text(json.dumps(local_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            cfg = self._load_json_config("models.json", self._default_models_cfg())
            for c in cfg.get("cloud", []):
                c["api_key_masked"] = self.cloud.get_masked_key(c.get("name", ""), c.get("api_key_env", ""))
                c.pop("api_key", None)
            cfg["runtime"] = {**llm_service.status(), "actual_model": llm_service.actual_model_name(self.root_dir)}
            if model_runtime is not None:
                cfg["runtime_switch"] = model_runtime
            return cfg

        if path == "/api/v2/settings/comfy" and method in ("GET", "PUT"):
            if method == "PUT":
                self.cfg_dir.mkdir(parents=True, exist_ok=True)
                (self.cfg_dir / "comfy_bindings.json").write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
            return self._load_json_config("comfy_bindings.json", self._default_comfy_cfg())

        if path == "/api/v2/settings/comfy/test" and method == "POST":
            if body.get("base_url"):
                cf = self._load_json_config("comfy_bindings.json", self._default_comfy_cfg())
                cf["base_url"] = str(body["base_url"]).strip()
                (self.cfg_dir / "comfy_bindings.json").write_text(json.dumps(cf, ensure_ascii=False, indent=2), encoding="utf-8")
            online = self.comfy.is_online()
            note = "ComfyUI /prompt 与 /free 实时连通正常" if online else "本机 ComfyUI 未启动，当前由内置 Pillow 暗金画板自动兜底出图"
            return {"online": online, "note": note}

        if path == "/api/v2/settings/taxonomy" and method in ("GET", "PUT"):
            if method == "PUT":
                self.cfg_dir.mkdir(parents=True, exist_ok=True)
                (self.cfg_dir / "taxonomy.json").write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
            return self._load_json_config("taxonomy.json", self._default_taxonomy_cfg())

        if path == "/api/v2/settings/prompts" and method == "PUT":
            items = save_user_prompt(
                self.cfg_dir,
                key=str(body["key"]),
                content=str(body.get("content", "")),
                adopt_official=bool(body.get("adopt_official", False)),
            )
            return {"items": items}

        if path in ("/api/v2/doctor", "/api/v2/doctor/recheck"):
            only = query.get("only", [None])[0]
            res = run_doctor(self.root_dir, self.db, self.port, only_key=only)
            if not only:
                import time

                self._doctor_cache = (time.monotonic(), res["items"])
            return res

        if path == "/api/v2/backup" and method == "POST":
            ts = utc_now_iso().replace(":", "").replace("-", "")
            dst = self.data_dir / f"backups/chuanshu-{ts}.db"
            return self.db.backup_to(dst)

        if path == "/api/v2/operation-log" and method == "GET":
            limit = min(500, max(1, int(query.get("limit", ["100"])[0])))
            offset = max(0, int(query.get("offset", ["0"])[0]))
            o_rows = conn.execute(
                "SELECT op_id, actor, action_type, summary, is_reverted, created_at FROM operation_log ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            return {
                "items": [
                    {
                        "op_id": o["op_id"],
                        "action_type": o["action_type"],
                        "summary": o["summary"],
                        "source_layer": o["actor"],
                        "created_at": o["created_at"],
                        "undone": bool(o["is_reverted"]),
                        "can_undo": o["action_type"] not in ("undo", "migrate_v072") and not bool(o["is_reverted"]),
                    }
                    for o in o_rows
                ]
            }

        if path.startswith("/api/v2/operation-log/") and path.endswith("/undo") and method == "POST":
            op_id = urllib.parse.unquote(path.split("/")[4])
            try:
                return undo_operation(self.db, op_id)
            except UndoConflictError as cerr:
                raise ApiProblem(409, 4409, "undo_conflict", "后续已有新修改，无法直接回滚旧快照", str(cerr))

        if path == "/api/v2/model-calls" and method == "GET":
            limit = min(500, max(1, int(query.get("limit", ["100"])[0])))
            mc_rows = conn.execute("SELECT * FROM model_calls ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return {"items": [dict(m) for m in mc_rows]}

        raise ApiProblem(404, 4040, "route_not_found", f"未知接口 {path}", "请确认前端与后端版本一致")

    def _patch_work(self, wid: str, body: dict[str, Any]) -> dict[str, Any]:
        conn = self.db.read_conn()
        wr = conn.execute("SELECT * FROM works WHERE work_id = ?", (wid,)).fetchone()
        if not wr:
            raise ApiProblem(404, 4404, "work_not_found", "未找到对应作品", "请刷新书架后重试")

        tag_list = body.get("tags") if isinstance(body.get("tags"), list) else (body.get("collection_tags") if isinstance(body.get("collection_tags"), list) else None)
        if tag_list is not None:
            from ..pipelines.tagging import save_work_tag_meta
            from ..text.tag_sniffer import TaxonomyGate

            register_dim = str(body.get("register_to_taxonomy_dim") or "").strip()
            cleaned_raw = [t for t in dict.fromkeys(clean_tag_name(x) for x in tag_list[:24]) if t]
            if register_dim:
                tax_cfg = self._load_json_config("taxonomy.json", self._default_taxonomy_cfg())
                for dim in tax_cfg.get("dimensions") or []:
                    if dim.get("key") == register_dim:
                        for cand in cleaned_raw:
                            if cand not in dim["options"]:
                                dim["options"].append(cand)
                            if cand in (dim.get("disabled") or []):
                                dim["disabled"] = [x for x in dim["disabled"] if x != cand]
                self.cfg_dir.mkdir(parents=True, exist_ok=True)
                (self.cfg_dir / "taxonomy.json").write_text(json.dumps(tax_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            gate = TaxonomyGate.load(self.cfg_dir)
            strict_mode = bool(body.get("strict_taxonomy", False))
            if strict_mode:
                safe_tags, _, _ = gate.normalize_list(cleaned_raw, max_tags=12, balance_facets=False)
            else:
                # 兼容既有手工写标签，但优先将同义词对齐为标准受控词（例如输入“华娱”自动存入“文娱明星”）
                safe_tags = []
                for item in cleaned_raw:
                    canon, _ = gate.normalize_one(item)
                    final_t = canon or item
                    if final_t not in safe_tags:
                        safe_tags.append(final_t)
            self.exts.put_value("work", wid, "work.tags", safe_tags, sub_key="taxonomy", origin_type="authored", source_layer="human")
            ev_human = {
                t: {"dim": gate.tag_to_dim.get(t, "core_tags"), "src": "人工锁定", "why": "读者/馆长亲手审定锁定"}
                for t in safe_tags
            }
            save_work_tag_meta(self.db, self.exts, wid, {"confidence": 1.0, "tier": "human", "evidence": ev_human})

        vals: dict[str, Any] = {}
        if "title" in body and body["title"] is not None:
            vals["title"] = clean_str(body["title"], max_len=80, field_label="书名", required=True)
        if "author" in body and body["author"] is not None:
            vals["author"] = clean_person_name(body["author"]) or "佚名"
        if "logline" in body and body["logline"] is not None:
            vals["logline"] = clean_str(body["logline"], max_len=500, allow_multiline=True)
        for col in ("is_hidden", "cover_sha", "active_edition_id"):
            if col in body and body[col] is not None:
                vals[col] = body[col]
        if "channel" in body and wr["series_id"]:
            with self.db.write() as wconn:
                wconn.execute("UPDATE series SET channel = ? WHERE series_id = ?", (body["channel"], wr["series_id"]))
        if vals:
            vals["updated_at"] = utc_now_iso()
            with self.db.write() as wconn:
                write_with_snapshot(
                    wconn,
                    actor="user",
                    action_type="patch_work",
                    summary=f"编辑《{vals.get('title', wr['title'])}》书籍资料",
                    changes=[{"table": "works", "op": "update", "pk": {"work_id": wid}, "values": vals}],
                )
        updated = self.db.read_conn().execute("SELECT * FROM works WHERE work_id = ?", (wid,)).fetchone()
        return self.build_work_card(updated)

    def _patch_series_member(self, series_id: str, body: dict[str, Any]) -> dict[str, Any]:
        wid = body["work_id"]
        action = body["action"]
        with self.db.write() as conn:
            wr = conn.execute("SELECT * FROM works WHERE work_id = ?", (wid,)).fetchone()
            if not wr:
                raise ApiProblem(404, 4404, "work_not_found", "未找到作品", "请刷新书系抽屉")

            if action == "switch_lane":
                next_lane = body.get("target_lane") or ("parallel" if wr["continuity_lane"] == "canonical" else "canonical")
                next_kind = wr["work_kind"]
                if next_lane == "parallel" and next_kind not in ("fanwork", "rewrite", "reskin"):
                    next_kind = "fanwork"
                elif next_lane == "canonical" and next_kind in ("fanwork", "rewrite", "reskin"):
                    next_kind = "spinoff"
                write_with_snapshot(
                    conn,
                    actor="user",
                    action_type="switch_lane",
                    summary=f"调整《{wr['title']}》轨道至 {next_lane}",
                    changes=[{"table": "works", "op": "update", "pk": {"work_id": wid}, "values": {"continuity_lane": _enforce_continuity_lane(next_kind), "work_kind": next_kind}}],
                )
            elif action == "set_main_work":
                write_with_snapshot(
                    conn,
                    actor="user",
                    action_type="set_main_work",
                    summary=f"将《{wr['title']}》设为书系主卡代表作",
                    changes=[
                        {"table": "works", "op": "update", "pk": {"work_id": wid}, "values": {"continuity_lane": "canonical", "work_kind": "main"}},
                        {"table": "series", "op": "update", "pk": {"series_id": series_id}, "values": {"main_work_id": wid}},
                    ],
                )
            elif action == "detach_standalone":
                new_sid = new_id("series")
                write_with_snapshot(
                    conn,
                    actor="user",
                    action_type="detach_standalone",
                    summary=f"将《{wr['title']}》拆出独立成书",
                    changes=[
                        {"table": "series", "op": "insert", "pk": {"series_id": new_sid}, "values": {"name": f"{wr['title']}书系", "main_work_id": wid, "channel": "webnovel", "aura_json": "{}", "summary": ""}},
                        {"table": "works", "op": "update", "pk": {"work_id": wid}, "values": {"series_id": new_sid, "continuity_lane": "canonical", "work_kind": "main"}},
                    ],
                )
            elif action == "move_to_series" and body.get("target_series_id"):
                dst_sid = body["target_series_id"]
                write_with_snapshot(
                    conn,
                    actor="user",
                    action_type="move_to_series",
                    summary=f"将《{wr['title']}》迁往目标书系",
                    changes=[{"table": "works", "op": "update", "pk": {"work_id": wid}, "values": {"series_id": dst_sid}}],
                )
        return {"ok": True}
