"""SQLite 数据表到前端 API v2 / Bootstrap 状态树的只读高性能序列化器."""

from __future__ import annotations

from collections import defaultdict
import json
import time
from typing import Any

from ..assistant.attention import build_attention_summary
from ..paths import load_config
from ..llm.routing import DEFAULT_BUSINESS_MODELS
from ..pipelines.dossier_art import ACTIVE_11_SLOTS
from ..system.doctor import load_prompts_with_upgrade_protection, run_doctor
from ..text.sketch import normalize_series_root_title
from ..text.tag_sniffer import sanitize_logline_text

# 内置封面与立绘的词根自动匹配表（当新导入小说尚无 ComfyUI 生成图时自动匹配对应典藏封面与主角头像）
BUILTIN_COVER_MAP: list[tuple[tuple[str, ...], str]] = [
    (("哈利波特", "哈利·波特", "霍格沃茨", "魔法石", "邓布利多"), "/assets/covers/哈利波特_16x9.webp"),
    (("火影", "鸣人", "木叶", "宇智波", "佐助", "晓组织"), "/assets/covers/火影忍者_16x9.webp"),
    (("斗罗", "唐三", "武魂", "史莱克", "海神", "昊天"), "/assets/covers/斗罗大陆_16x9.webp"),
    (("白鹿原", "白嘉轩", "田小娥", "鹿子霖"), "/assets/covers/白鹿原_16x9.webp"),
    (("九霄问道", "陆长生", "问道"), "/assets/covers/九霄问道录_16x9.webp"),
    (("昆仑剑墟", "昆仑", "剑墟"), "/assets/covers/昆仑剑墟录_16x9.webp"),
    (("早春晴朗", "尚之桃", "栾念"), "/assets/covers/早春晴朗_16x9.webp"),
    (("废都", "庄之蝶"), "/assets/covers/废都_16x9.webp"),
    (("丰乳肥臀", "上官鲁氏"), "/assets/covers/丰乳肥臀_16x9.webp"),
    (("金瓶梅", "西门庆"), "/assets/covers/金瓶梅_16x9.webp"),
]

BUILTIN_PORTRAIT_MAP: list[tuple[tuple[str, ...], str]] = [
    (("哈利", "波特"), "/assets/portraits/hp_01_harry_portrait.webp"),
    (("赫敏", "格兰杰"), "/assets/portraits/hp_02_hermione_portrait.webp"),
    (("斯内普", "西弗勒斯", "邓布利多"), "/assets/portraits/hp_03_snape_portrait.webp"),
    (("鸣人", "漩涡鸣人"), "/assets/portraits/naruto_01_naruto_portrait.webp"),
    (("佐助", "宇智波"), "/assets/portraits/naruto_02_sasuke_portrait.webp"),
    (("卡卡西", "旗木"), "/assets/portraits/naruto_03_kakashi_portrait.webp"),
    (("唐三",), "/assets/portraits/dl_01_tangsan_portrait.webp"),
    (("小舞",), "/assets/portraits/dl_02_xiaowu_portrait.webp"),
    (("比比东", "千仞雪"), "/assets/portraits/dl_03_bibidong_portrait.webp"),
    (("白嘉轩",), "/assets/portraits/bly_01_baijiaxuan_portrait.webp"),
    (("黑娃", "鹿兆谦"), "/assets/portraits/bly_02_heiwa_portrait.webp"),
    (("田小娥",), "/assets/portraits/bly_03_tianxiaoe_portrait.webp"),
    (("鹿子霖", "鹿兆鹏", "冷先生", "鹿三"), "/assets/portraits/bly_04_luzilin_portrait.webp"),
    (("陆长生",), "/assets/portraits/xx_01_luchangsheng_portrait.webp"),
    (("萧景云",), "/assets/portraits/xx_02_xiaojingyun_portrait.webp"),
    (("苏清寒",), "/assets/portraits/xx_03_suqinghan_portrait.webp"),
    (("苏晚晴", "尚之桃"), "/assets/portraits/wp_01_suwanqing_portrait.webp"),
    (("林默", "栾念"), "/assets/portraits/wp_02_linmo_portrait.webp"),
]

WORK_KIND_BADGES = {
    "main": "正传主本",
    "sequel": "正统续作",
    "prequel": "正统前传",
    "extra": "作者番外",
    "spinoff": "同世界外传",
    "fanwork": "同人衍生",
    "rewrite": "改写加料",
    "reskin": "换皮衍生",
}


class LibrarySerializerMixin:
    # ---------- 数据序列化助手 ----------
    def _blob_url(self, sha: str | None) -> str:
        if not sha:
            return ""
        info = self.blobs.get_path(sha)
        ext = info[2] if info else "webp"
        return f"/blobs/{sha}.{ext}"

    def _resolve_cover_url(self, cover_sha: str | None, title: str, series_name: str = "") -> str:
        blob_u = self._blob_url(cover_sha)
        if blob_u:
            return blob_u
        hay = f"{title} {series_name} {normalize_series_root_title(title)}"
        for keywords, asset_url in BUILTIN_COVER_MAP:
            if any(kw in hay for kw in keywords):
                rel = asset_url.lstrip("/")
                if (self.web_dir / rel).is_file():
                    return asset_url
        return ""

    def _resolve_portrait_url(self, primary_image_sha: str | None, char_name: str) -> str:
        blob_u = self._blob_url(primary_image_sha)
        if blob_u:
            return blob_u
        for keywords, asset_url in BUILTIN_PORTRAIT_MAP:
            if any(kw in char_name for kw in keywords):
                rel = asset_url.lstrip("/")
                if (self.web_dir / rel).is_file():
                    return asset_url
        return ""

    def _get_cached_doctor_items(self, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        cache = getattr(self, "_doctor_cache", None)
        if not force and cache and (now - cache[0]) < 30.0:
            return cache[1]
        items = run_doctor(self.root_dir, self.db, self.port)["items"]
        self._doctor_cache = (now, items)
        return items

    def _compute_work_stages(self, work_id: str, edition_id: str | None) -> tuple[list[dict[str, str]], int, bool, str]:
        conn = self.db.read_conn()
        chap_cnt = conn.execute("SELECT COUNT(*) AS c FROM chapters WHERE edition_id = ?", (edition_id,)).fetchone()["c"] if edition_id else 0
        chunks = conn.execute("SELECT recap_state FROM chunks WHERE edition_id = ?", (edition_id,)).fetchall() if edition_id else []
        total_ck = len(chunks)
        app_ck = sum(1 for c in chunks if c["recap_state"] == "approved")
        draft_ck = sum(1 for c in chunks if c["recap_state"] == "draft_ready")
        fail_ck = sum(1 for c in chunks if c["recap_state"] == "failed")
        stale_ck = sum(1 for c in chunks if c["recap_state"] == "stale")
        pct = round((app_ck / total_ck) * 100) if total_ck > 0 else 0

        tags = self.exts.get_effective_values("work", work_id, "work.tags")
        rel_cnt = conn.execute("SELECT COUNT(*) AS c FROM relations WHERE work_id = ?", (work_id,)).fetchone()["c"]
        ent_cnt = conn.execute("SELECT COUNT(*) AS c FROM entities WHERE work_id = ? AND entity_type = 'character'", (work_id,)).fetchone()["c"]
        active_tasks = {
            r["stage_key"]: r["state"]
            for r in conn.execute(
                "SELECT stage_key, state FROM tasks WHERE work_id = ? AND state IN ('queued','running','failed')",
                (work_id,),
            ).fetchall()
        }

        def resolve_stage(key: str, done_cond: bool, partial_cond: bool = False, is_stale: bool = False) -> str:
            if active_tasks.get(key) == "running":
                return "running"
            if active_tasks.get(key) == "queued":
                return "queued"
            if active_tasks.get(key) == "failed":
                return "partial_failed" if partial_cond else "failed"
            if is_stale:
                return "stale"
            if done_cond:
                return "completed"
            if partial_cond:
                return "running" if draft_ck > 0 else "pending"
            return "pending"

        recap_st = "completed" if (total_ck > 0 and app_ck == total_ck) else (
            "partial_failed" if fail_ck > 0 else ("stale" if stale_ck > 0 else ("running" if active_tasks.get("recap") == "running" else ("queued" if active_tasks.get("recap") == "queued" else ("completed" if app_ck > 0 and draft_ck == 0 else "pending"))))
        )
        if draft_ck > 0 and recap_st == "pending":
            recap_st = "queued"

        stages = [
            {"key": "raw", "state": "completed" if edition_id else "pending"},
            {"key": "split", "state": resolve_stage("split", chap_cnt > 0)},
            {"key": "tag", "state": resolve_stage("tag", len(tags) > 0)},
            {"key": "recap", "state": recap_st},
            {"key": "graph", "state": resolve_stage("graph", rel_cnt > 0)},
            {"key": "dossier", "state": resolve_stage("dossier", ent_cnt > 0)},
        ]
        has_alert = fail_ck > 0 or ("failed" in active_tasks.values())
        note = (
            f"{draft_ck} 片脉络待你确认" if draft_ck > 0 else (f"已完成 {app_ck}/{total_ck} 片精读确认" if total_ck else "已入库待切章")
        )
        return stages, pct, has_alert, note

    def build_default_shelf_page(self, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        conn = self.db.read_conn()
        ranked = """WITH ranked AS (
            SELECT w.work_id, w.sort_pin, w.created_at, w.rowid,
                   ROW_NUMBER() OVER (
                       PARTITION BY s.series_id, CASE WHEN s.series_id IS NULL THEN w.work_id END
                       ORDER BY (w.work_id IS NOT s.main_work_id), w.sort_pin DESC, w.created_at DESC, w.rowid
                   ) AS position
            FROM works w LEFT JOIN series s ON s.series_id = w.series_id
            WHERE w.deleted_at IS NULL AND w.is_hidden = 0
        )"""
        total = conn.execute(f"{ranked} SELECT COUNT(*) FROM ranked WHERE position = 1").fetchone()[0]
        page = conn.execute(
            f"""{ranked} SELECT work_id FROM ranked WHERE position = 1
                ORDER BY sort_pin DESC, created_at DESC, rowid LIMIT ? OFFSET ?""",
            (limit, offset),
        ).fetchall()
        return self.build_all_work_cards_fast(work_ids=[row["work_id"] for row in page]), total

    def build_shelf_tag_counts(self) -> dict[str, int]:
        """统计当前书架可见主卡上的有效标签分布本数，供前端四维筛选船坞展示真实命中角标."""
        conn = self.db.read_conn()
        main_rows = conn.execute(
            """WITH ranked AS (
                SELECT w.work_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY s.series_id, CASE WHEN s.series_id IS NULL THEN w.work_id END
                           ORDER BY (w.work_id IS NOT s.main_work_id), w.sort_pin DESC, w.created_at DESC, w.rowid
                       ) AS slot
                FROM works w LEFT JOIN series s ON s.series_id = w.series_id
                WHERE w.deleted_at IS NULL AND w.is_hidden = 0
            )
            SELECT work_id FROM ranked WHERE slot = 1"""
        ).fetchall()
        main_ids = [str(r["work_id"]) for r in main_rows]
        if not main_ids:
            return {}
        per_work: dict[str, set[str]] = defaultdict(set)
        for tv in self.exts.get_effective_values(target_kind="work", ext_key="work.tags", target_ids=main_ids):
            if isinstance(tv.get("payload"), list):
                wid = str(tv["target_id"])
                for t in tv["payload"]:
                    ts = str(t).strip()
                    if ts:
                        per_work[wid].add(ts)
        counts: dict[str, int] = defaultdict(int)
        for tset in per_work.values():
            for t in tset:
                counts[t] += 1
        return dict(counts)

    def build_filtered_shelf_page(
        self, limit: int, offset: int, *, query: str, channel: str,
        tags: list[str], alert_only: bool, sort_by: str,
        exclude_tags: list[str] | None = None, tag_mode: str = "or",
    ) -> tuple[list[dict[str, Any]], int]:
        """筛选轻量书目后，只为当前页聚合书架卡片。"""
        conn = self.db.read_conn()
        rows = conn.execute(
            """WITH ranked AS (
                SELECT w.work_id, w.title, w.author, s.series_id, s.name AS series_name,
                       COALESCE(s.channel, 'webnovel') AS channel, w.sort_pin, w.created_at,
                       w.rowid AS position, w.active_edition_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY s.series_id, CASE WHEN s.series_id IS NULL THEN w.work_id END
                           ORDER BY (w.work_id IS NOT s.main_work_id), w.sort_pin DESC, w.created_at DESC, w.rowid
                       ) AS slot,
                       COUNT(*) OVER (
                           PARTITION BY s.series_id, CASE WHEN s.series_id IS NULL THEN w.work_id END
                       ) AS family_count
                FROM works w LEFT JOIN series s ON s.series_id = w.series_id
                WHERE w.deleted_at IS NULL AND w.is_hidden = 0
            )
            SELECT r.*, COALESCE(e.char_count, 0) AS char_count
            FROM ranked r LEFT JOIN editions e ON e.edition_id = r.active_edition_id
            WHERE r.slot = 1
              AND (? NOT IN ('literary', 'webnovel') OR r.channel = ?)
              AND (? != 'grouped' OR r.family_count >= 2)
              AND (NOT ? OR
                   EXISTS(SELECT 1 FROM chunks c WHERE c.edition_id = r.active_edition_id AND c.recap_state = 'failed')
                   OR EXISTS(
                       SELECT 1 FROM tasks t WHERE t.work_id = r.work_id AND t.state = 'failed'
                         AND NOT EXISTS(
                             SELECT 1 FROM tasks next
                             WHERE next.work_id = t.work_id AND next.stage_key = t.stage_key
                               AND next.state IN ('queued','running','failed') AND next.rowid > t.rowid
                         )
                   ))
            ORDER BY r.sort_pin DESC, r.created_at DESC, r.position""",
            (channel, channel, channel, alert_only),
        ).fetchall()
        excl_set = {str(x).strip() for x in (exclude_tags or []) if str(x).strip()}
        by_work: dict[str, list[str]] = defaultdict(list)
        if tags or excl_set or query:
            for row in self.exts.get_effective_values(
                target_kind="work", ext_key="work.tags", target_ids=[r["work_id"] for r in rows]
            ):
                if isinstance(row["payload"], list):
                    by_work[row["target_id"]].extend(str(tag) for tag in row["payload"])
        if excl_set:
            rows = [row for row in rows if not excl_set.intersection(by_work[row["work_id"]])]
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        if clean_tags:
            if tag_mode == "facet_and" and len(clean_tags) > 1:
                from ..text.tag_sniffer import TaxonomyGate

                gate = TaxonomyGate.load(self.cfg_dir)
                groups_by_dim: dict[str, set[str]] = defaultdict(set)
                for t in clean_tags:
                    groups_by_dim[gate.tag_to_dim.get(t, "core_tags")].add(t)
                # 同维多选并联 OR，跨维多选交集 AND（例：大明风华 AND 截胡流 -> 精准筛出大明截胡文）
                rows = [
                    row for row in rows
                    if all(dim_set.intersection(by_work[row["work_id"]]) for dim_set in groups_by_dim.values())
                ]
            else:
                tag_set = set(clean_tags)
                rows = [row for row in rows if tag_set.intersection(by_work[row["work_id"]])]

        matched_members: dict[str, dict[str, Any]] = {}
        if query:
            main_by_series = {row["series_id"]: row["work_id"] for row in rows if row["series_id"]}
            members = conn.execute(
                """SELECT w.work_id, w.series_id, w.title, w.work_kind, w.continuity_lane,
                          e.original_filename
                   FROM works w LEFT JOIN editions e ON e.work_id = w.work_id
                   WHERE w.deleted_at IS NULL AND w.is_hidden = 0
                     AND w.series_id IN (SELECT value FROM json_each(?))
                   ORDER BY w.created_at, w.rowid, e.created_at, e.rowid""",
                (json.dumps(list(main_by_series)),),
            )
            for member in members:
                sid = member["series_id"]
                old_hit = matched_members.get(sid)
                if old_hit and (old_hit["work_id"] != member["work_id"] or old_hit["hit_filename"] is not None):
                    continue
                filename = member["original_filename"] or ""
                if query in filename.lower() or (member["work_id"] != main_by_series[sid] and query in member["title"].lower()):
                    matched_members[sid] = {
                        "work_id": member["work_id"], "title": member["title"],
                        "work_kind": member["work_kind"], "continuity_lane": member["continuity_lane"],
                        "hit_filename": filename if query in filename.lower() else None,
                    }
            rows = [
                row for row in rows
                if row["series_id"] in matched_members
                or any(query in value.lower() for value in (
                    row["title"], row["author"] or "佚名", row["series_name"] or "", *by_work[row["work_id"]]
                ))
            ]
        if sort_by == "chars":
            rows.sort(key=lambda row: row["char_count"], reverse=True)
        elif sort_by == "title":
            rows.sort(key=lambda row: row["title"])
        page_ids = [row["work_id"] for row in rows[offset:offset + limit]]
        cards = {card["work_id"]: card for card in self.build_all_work_cards_fast(work_ids=page_ids)}
        items = []
        for work_id in page_ids:
            if work_id in cards:
                card = cards[work_id]
                match = matched_members.get(card["series_id"])
                card["matched_member"] = {k: v for k, v in match.items() if k != "work_id"} if match else None
                items.append(card)
        return items, len(rows)

    def build_all_work_cards_fast(self, *, work_ids: list[str] | None = None) -> list[dict[str, Any]]:
        """批量聚合作品卡片。提供 ID 时，只组装指定的卡片和对应的书系资料。"""
        conn = self.db.read_conn()
        if work_ids == []:
            return []

        def scope(column: str, values: list[str] | None) -> tuple[str, tuple[str, ...]]:
            if values is None:
                return "", ()
            return f" AND {column} IN (SELECT value FROM json_each(?))", (json.dumps(values),)

        work_scope, work_params = scope("work_id", work_ids)
        w_rows = conn.execute(
            f"""SELECT * FROM works WHERE deleted_at IS NULL AND is_hidden = 0{work_scope}
                ORDER BY sort_pin DESC, created_at DESC, rowid""",
            work_params,
        ).fetchall()
        if not w_rows:
            return []
        series_ids = list({row["series_id"] for row in w_rows if row["series_id"]}) if work_ids is not None else None
        edition_ids = list({row["active_edition_id"] for row in w_rows if row["active_edition_id"]}) if work_ids is not None else None
        series_scope, series_params = scope("series_id", series_ids)
        edition_scope, edition_params = scope("edition_id", edition_ids)
        series_map = {
            r["series_id"]: dict(r) for r in conn.execute(f"SELECT * FROM series WHERE 1{series_scope}", series_params)
        }
        ed_map = {
            r["edition_id"]: dict(r) for r in conn.execute(
                f"SELECT edition_id, char_count, chapter_count FROM editions WHERE 1{edition_scope}", edition_params
            )
        }
        members = w_rows if work_ids is None else conn.execute(
            f"""SELECT work_id, series_id, continuity_lane FROM works
                WHERE deleted_at IS NULL AND is_hidden = 0{series_scope}
                ORDER BY sort_pin DESC, created_at DESC, rowid""",
            series_params,
        ).fetchall()
        members_by_series: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for wr in members:
            members_by_series[wr["series_id"]].append({"work_id": wr["work_id"], "continuity_lane": wr["continuity_lane"]})

        chunk_stats: dict[str, dict[str, int]] = {}
        for r in conn.execute(
            f"""SELECT edition_id,
                      COUNT(*) AS total_ck,
                      SUM(CASE WHEN recap_state = 'approved' THEN 1 ELSE 0 END) AS app_ck,
                      SUM(CASE WHEN recap_state = 'draft_ready' THEN 1 ELSE 0 END) AS draft_ck,
                      SUM(CASE WHEN recap_state = 'failed' THEN 1 ELSE 0 END) AS fail_ck,
                      SUM(CASE WHEN recap_state = 'stale' THEN 1 ELSE 0 END) AS stale_ck
               FROM chunks WHERE 1{edition_scope} GROUP BY edition_id""",
            edition_params,
        ).fetchall():
            chunk_stats[r["edition_id"]] = {
                "total": int(r["total_ck"] or 0),
                "approved": int(r["app_ck"] or 0),
                "draft": int(r["draft_ck"] or 0),
                "failed": int(r["fail_ck"] or 0),
                "stale": int(r["stale_ck"] or 0),
            }

        rel_counts = {
            r["work_id"]: int(r["c"])
            for r in conn.execute(f"SELECT work_id, COUNT(*) AS c FROM relations WHERE 1{work_scope} GROUP BY work_id", work_params)
        }
        ent_counts = {
            r["work_id"]: int(r["c"])
            for r in conn.execute(
                f"SELECT work_id, COUNT(*) AS c FROM entities WHERE entity_type = 'character'{work_scope} GROUP BY work_id",
                work_params,
            )
        }
        tags_by_work: dict[str, list[str]] = defaultdict(list)
        tag_locked_by_work: dict[str, bool] = {}
        for tv in self.exts.get_effective_values(target_kind="work", ext_key="work.tags", target_ids=work_ids):
            if tv.get("source_layer") == "human" and tv.get("sub_key") == "taxonomy":
                tag_locked_by_work[tv["target_id"]] = True
            if isinstance(tv["payload"], list):
                for x in tv["payload"]:
                    xs = str(x)
                    if xs not in tags_by_work[tv["target_id"]]:
                        tags_by_work[tv["target_id"]].append(xs)

        tag_meta_by_work: dict[str, dict[str, Any]] = {}
        for mr in conn.execute(
            f"SELECT target_id, payload_json FROM extension_values WHERE target_kind = 'work' AND ext_key = 'work.tag_meta' AND is_active = 1{scope('target_id', work_ids)[0]} ORDER BY version_no ASC",
            scope("target_id", work_ids)[1],
        ).fetchall():
            try:
                m_obj = json.loads(mr["payload_json"] or "{}")
                if isinstance(m_obj, dict):
                    tag_meta_by_work[mr["target_id"]] = m_obj
            except ValueError:
                pass

        summaries_by_work: dict[str, dict[str, Any]] = {}
        for r in conn.execute(
            f"""SELECT summary_id, work_id, content, model, status, based_on_recap_digest, created_at
               FROM work_summaries WHERE summary_type = 'book_intro'{work_scope} ORDER BY created_at ASC""",
            work_params,
        ).fetchall():
            if str(r["content"] or "").strip():
                summaries_by_work[r["work_id"]] = {
                    "summary_id": r["summary_id"],
                    "content": r["content"],
                    "model": r["model"],
                    "status": r["status"],
                    "based_on_recap_digest": r["based_on_recap_digest"],
                    "created_at": r["created_at"],
                }

        active_tasks_by_work: dict[str, dict[str, str]] = defaultdict(dict)
        for r in conn.execute(
            f"SELECT work_id, stage_key, state FROM tasks WHERE state IN ('queued','running','failed'){work_scope} ORDER BY rowid",
            work_params,
        ).fetchall():
            if r["work_id"]:
                active_tasks_by_work[r["work_id"]][r["stage_key"]] = r["state"]

        cards: list[dict[str, Any]] = []
        for w_row in w_rows:
            wid = w_row["work_id"]
            sid = w_row["series_id"]
            ed_id = w_row["active_edition_id"]
            ser = series_map.get(sid)
            ed = ed_map.get(ed_id) if ed_id else None
            members = members_by_series.get(sid, [])
            cks = chunk_stats.get(ed_id or "", {"total": 0, "approved": 0, "draft": 0, "failed": 0, "stale": 0})
            total_ck, app_ck, draft_ck, fail_ck, stale_ck = (
                cks["total"],
                cks["approved"],
                cks["draft"],
                cks["failed"],
                cks["stale"],
            )
            pct = round((app_ck / total_ck) * 100) if total_ck > 0 else 0
            chap_cnt = int(ed["chapter_count"]) if ed else 0
            tags = list(dict.fromkeys(tags_by_work.get(wid, [])))
            active_tasks = active_tasks_by_work.get(wid, {})

            def resolve_stage(key: str, done_cond: bool, partial_cond: bool = False, is_stale: bool = False) -> str:
                st = active_tasks.get(key)
                if st == "running":
                    return "running"
                if st == "queued":
                    return "queued"
                if st == "failed":
                    return "partial_failed" if partial_cond else "failed"
                if is_stale:
                    return "stale"
                if done_cond:
                    return "completed"
                if partial_cond:
                    return "running" if draft_ck > 0 else "pending"
                return "pending"

            recap_st = "completed" if (total_ck > 0 and app_ck == total_ck) else (
                "partial_failed"
                if fail_ck > 0
                else (
                    "stale"
                    if stale_ck > 0
                    else (
                        "running"
                        if active_tasks.get("recap") == "running"
                        else (
                            "queued"
                            if active_tasks.get("recap") == "queued"
                            else ("completed" if app_ck > 0 and draft_ck == 0 else "pending")
                        )
                    )
                )
            )
            if draft_ck > 0 and recap_st == "pending":
                recap_st = "queued"

            stages = [
                {"key": "raw", "state": "completed" if ed_id else "pending"},
                {"key": "split", "state": resolve_stage("split", chap_cnt > 0)},
                {"key": "tag", "state": resolve_stage("tag", len(tags) > 0)},
                {"key": "recap", "state": recap_st},
                {"key": "graph", "state": resolve_stage("graph", rel_counts.get(wid, 0) > 0)},
                {"key": "dossier", "state": resolve_stage("dossier", ent_counts.get(wid, 0) > 0)},
            ]
            has_alert = fail_ck > 0 or ("failed" in active_tasks.values())
            note = (
                f"{draft_ck} 片脉络待你确认"
                if draft_ck > 0
                else (f"已完成 {app_ck}/{total_ck} 片精读确认" if total_ck else "已入库待切章")
            )

            aura = json.loads(ser["aura_json"] or "{}") if ser else {}
            ser_name = ser["name"] if ser else ""
            cover_url = self._resolve_cover_url(w_row["cover_sha"], w_row["title"], ser_name)
            main_wid = ser["main_work_id"] if (ser and any(m["work_id"] == ser["main_work_id"] for m in members)) else (members[0]["work_id"] if members else wid)
            is_main_card = (not ser) or (main_wid == wid) or (len(members) <= 1)

            cards.append(
                {
                    "work_id": wid,
                    "title": w_row["title"],
                    "author": w_row["author"] or "佚名",
                    "channel": ser["channel"] if ser else "webnovel",
                    "series_id": sid,
                    "series_name": ser_name,
                    "work_kind": w_row["work_kind"],
                    "continuity_lane": w_row["continuity_lane"],
                    "active_edition_id": ed_id,
                    "cover_url": cover_url,
                    "backdrop_url": cover_url,
                    "honor_badge": WORK_KIND_BADGES.get(w_row["work_kind"], w_row["work_kind"]),
                    "mood_pill": note,
                    "tone_text": ser_name,
                    "protagonist": "",
                    "logline": sanitize_logline_text(w_row["logline"] or ""),
                    "book_summary": summaries_by_work.get(wid),
                    "char_count": int(ed["char_count"]) if ed else 0,
                    "chapter_count": chap_cnt,
                    "chunk_count": total_ck,
                    "progress_pct": pct,
                    "tags": tags,
                    "tag_locked": bool(tag_locked_by_work.get(wid, False)),
                    "tag_tier": "human" if tag_locked_by_work.get(wid) else str((tag_meta_by_work.get(wid) or {}).get("tier") or "L0_rule"),
                    "tag_confidence": 1.0 if tag_locked_by_work.get(wid) else float((tag_meta_by_work.get(wid) or {}).get("confidence") or 0.8),
                    "tag_evidence": (tag_meta_by_work.get(wid) or {}).get("evidence") or {},
                    "aura_primary": aura.get("primary", "rgba(212, 180, 131, 0.24)"),
                    "aura_secondary": aura.get("secondary", "rgba(94, 158, 255, 0.14)"),
                    "family_count": len(members),
                    "has_fanfic": any(m["continuity_lane"] == "parallel" for m in members),
                    "has_alert": has_alert,
                    "human_lane_note": note,
                    "deleted_at": w_row["deleted_at"],
                    "hidden_in_main_grid": not is_main_card,
                    "stages": stages,
                }
            )
        return cards

    def build_work_card(self, w_row: Any) -> dict[str, Any]:
        conn = self.db.read_conn()
        wid = w_row["work_id"]
        sid = w_row["series_id"]
        ser = conn.execute("SELECT * FROM series WHERE series_id = ?", (sid,)).fetchone()
        ed = conn.execute("SELECT * FROM editions WHERE edition_id = ?", (w_row["active_edition_id"],)).fetchone()
        members = conn.execute("SELECT work_id, continuity_lane FROM works WHERE series_id = ? AND deleted_at IS NULL AND is_hidden = 0", (sid,)).fetchall()
        chunks_cnt = conn.execute("SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ?", (w_row["active_edition_id"],)).fetchone()["c"] if w_row["active_edition_id"] else 0

        tag_vals = self.exts.get_effective_values("work", wid, "work.tags")
        tags: list[str] = []
        tag_locked = False
        for tv in tag_vals:
            if tv.get("source_layer") == "human" and tv.get("sub_key") == "taxonomy":
                tag_locked = True
            if isinstance(tv["payload"], list):
                tags.extend(str(x) for x in tv["payload"])
        tags = list(dict.fromkeys(tags))
        from ..pipelines.tagging import get_work_tag_meta

        tmeta = get_work_tag_meta(conn, wid)

        aura = json.loads(ser["aura_json"] or "{}") if ser else {}
        ser_name = ser["name"] if ser else ""
        cover_url = self._resolve_cover_url(w_row["cover_sha"], w_row["title"], ser_name)
        stages, pct, has_alert, note = self._compute_work_stages(wid, w_row["active_edition_id"])
        main_wid = ser["main_work_id"] if (ser and any(m["work_id"] == ser["main_work_id"] for m in members)) else (members[0]["work_id"] if members else wid)
        is_main_card = (not ser) or (main_wid == wid) or (len(members) <= 1)

        return {
            "work_id": wid,
            "title": w_row["title"],
            "author": w_row["author"] or "佚名",
            "channel": ser["channel"] if ser else "webnovel",
            "series_id": sid,
            "series_name": ser_name,
            "work_kind": w_row["work_kind"],
            "continuity_lane": w_row["continuity_lane"],
            "active_edition_id": w_row["active_edition_id"],
            "cover_url": cover_url,
            "backdrop_url": cover_url,
            "honor_badge": WORK_KIND_BADGES.get(w_row["work_kind"], w_row["work_kind"]),
            "mood_pill": note,
            "tone_text": ser_name,
            "protagonist": "",
            "logline": sanitize_logline_text(w_row["logline"] or ""),
            "char_count": int(ed["char_count"]) if ed else 0,
            "chapter_count": int(ed["chapter_count"]) if ed else 0,
            "chunk_count": int(chunks_cnt),
            "progress_pct": pct,
            "tags": tags,
            "tag_locked": tag_locked,
            "tag_tier": "human" if tag_locked else str(tmeta.get("tier") or "L0_rule"),
            "tag_confidence": 1.0 if tag_locked else float(tmeta.get("confidence") or 0.8),
            "tag_evidence": tmeta.get("evidence") or {},
            "aura_primary": aura.get("primary", "rgba(212, 180, 131, 0.24)"),
            "aura_secondary": aura.get("secondary", "rgba(94, 158, 255, 0.14)"),
            "family_count": len(members),
            "has_fanfic": any(m["continuity_lane"] == "parallel" for m in members),
            "has_alert": has_alert,
            "human_lane_note": note,
            "deleted_at": w_row["deleted_at"],
            "hidden_in_main_grid": not is_main_card,
            "stages": stages,
        }

    def build_series_list(self, max_items: int | None = None) -> list[dict[str, Any]]:
        conn = self.db.read_conn()
        s_rows = conn.execute("SELECT * FROM series ORDER BY created_at ASC").fetchall()
        w_all = conn.execute(
            "SELECT * FROM works WHERE deleted_at IS NULL AND is_hidden = 0 ORDER BY created_at ASC"
        ).fetchall()
        ed_all = conn.execute(
            "SELECT edition_id, work_id, original_filename, edition_role, char_count, absorbed_into_id FROM editions ORDER BY created_at ASC"
        ).fetchall()

        works_by_sid: dict[str, list[Any]] = defaultdict(list)
        for wr in w_all:
            works_by_sid[wr["series_id"]].append(wr)

        eds_by_wid: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for ed in ed_all:
            d = dict(ed)
            d.pop("work_id", None)
            eds_by_wid[ed["work_id"]].append(d)

        summaries_by_work: dict[str, dict[str, Any]] = {}
        for r in conn.execute(
            """SELECT summary_id, work_id, content, model, status, created_at
               FROM work_summaries WHERE summary_type = 'book_intro' ORDER BY created_at ASC"""
        ).fetchall():
            if str(r["content"] or "").strip():
                summaries_by_work[r["work_id"]] = {
                    "summary_id": r["summary_id"],
                    "content": r["content"],
                    "model": r["model"],
                    "status": r["status"],
                    "created_at": r["created_at"],
                }

        out: list[dict[str, Any]] = []
        for sr in s_rows:
            w_rows = works_by_sid.get(sr["series_id"], [])
            if not w_rows:
                continue
            members = []
            for wr in w_rows:
                ed_list = eds_by_wid.get(wr["work_id"], [])
                spine_chars = next((int(e["char_count"]) for e in ed_list if e["edition_role"] == "spine"), int(ed_list[0]["char_count"]) if ed_list else 0)
                absorbed_n = sum(1 for e in ed_list if e["absorbed_into_id"])
                members.append(
                    {
                        "work_id": wr["work_id"],
                        "title": wr["title"],
                        "work_kind": wr["work_kind"],
                        "continuity_lane": wr["continuity_lane"],
                        "char_count": spine_chars,
                        "edition_note": f"挂载 {len(ed_list)} 份版本" + (f" · 已吸收 {absorbed_n} 份重复/子集" if absorbed_n else ""),
                        "book_summary": summaries_by_work.get(wr["work_id"]),
                        "editions": ed_list,
                    }
                )
            main_id = sr["main_work_id"] if any(m["work_id"] == sr["main_work_id"] for m in members) else members[0]["work_id"]
            out.append(
                {
                    "series_id": sr["series_id"],
                    "name": sr["name"],
                    "channel": sr["channel"],
                    "main_work_id": main_id,
                    "members": members,
                    "works": members,
                }
            )
        # 多部作品或多版本吸收的家族排在前面，单本散书排后面
        out.sort(
            key=lambda s: (
                -(len(s["members"]) > 1 or sum(len(m["editions"]) for m in s["members"]) > 1),
                -len(s["members"]),
                -sum(len(m["editions"]) for m in s["members"]),
                s["name"],
            )
        )
        return out[:max_items] if max_items else out

    def build_structure_only(self, work_id: str) -> dict[str, Any]:
        """仅查询 SQLite 元数据构建作品章节与切片结构（不读磁盘 TXT 大对象，极速返回）."""
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if not w or not w["active_edition_id"]:
            return {}
        ed_id = w["active_edition_id"]
        chaps = [
            dict(r)
            for r in conn.execute(
                "SELECT chapter_idx, chapter_title, char_count FROM chapters WHERE edition_id = ? ORDER BY chapter_idx ASC",
                (ed_id,),
            ).fetchall()
        ]
        ck_rows = conn.execute(
            """SELECT chunk_id, chunk_idx, act_no, chapter_idx_start, chapter_idx_end, char_count,
                      recap_title, recap_state, quality_score,
                      CASE WHEN json_valid(metrics_json) THEN json_extract(metrics_json, '$.tap1_model') END AS actual_model,
                      CASE WHEN json_valid(metrics_json) THEN json_extract(metrics_json, '$.route_fallback') END AS route_fallback
               FROM chunks WHERE edition_id = ? ORDER BY chunk_idx ASC""",
            (ed_id,),
        ).fetchall()
        rs_row = conn.execute("SELECT * FROM reading_state WHERE work_id = ?", (work_id,)).fetchone()
        reading_state = {
            "preferred_mode": rs_row["preferred_mode"] if rs_row else "dual",
            "last_chunk_idx": int(rs_row["last_chunk_idx"]) if rs_row else 0,
            "last_chapter_idx": int(rs_row["last_chapter_idx"]) if rs_row else 0,
        }
        chunks_out = []
        for ck in ck_rows:
            c_start = int(ck["chapter_idx_start"] or 0)
            c_end = int(ck["chapter_idx_end"] or c_start)
            c_range = f"第 {c_start + 1} 章" if c_start == c_end else f"第 {c_start + 1} 章 – 第 {c_end + 1} 章"
            chunks_out.append(
                {
                    "chunk_idx": int(ck["chunk_idx"]),
                    "chunk_id": ck["chunk_id"],
                    "act_no": int(ck["act_no"]),
                    "chapter_idx_start": c_start,
                    "chapter_idx_end": c_end,
                    "chapter_range": c_range,
                    "char_count": int(ck["char_count"]),
                    "recap_title": ck["recap_title"] or f"第 {int(ck['chunk_idx']) + 1} 片",
                    "recap_state": ck["recap_state"],
                    "quality_score": ck["quality_score"],
                    "actual_model": ck["actual_model"] or "",
                    "route_fallback": bool(ck["route_fallback"]),
                }
            )
        return {
            "work_id": work_id,
            "edition_id": ed_id,
            "chapters": chaps,
            "chunks": chunks_out,
            "reading_state": reading_state,
        }

    def build_single_chunk_dualview(self, chunk_id: str) -> dict[str, Any]:
        """按需构建单个切片的双栏原文+引文+历史修订视图（避免一次加载全馆 100 本书正文）."""
        conn = self.db.read_conn()
        ck = conn.execute(
            "SELECT c.*, e.work_id, e.clean_sha256, e.raw_sha256 FROM chunks c JOIN editions e ON e.edition_id = c.edition_id WHERE c.chunk_id = ?",
            (chunk_id,),
        ).fetchone()
        if not ck:
            return {}
        ed_id = ck["edition_id"]
        clean_lines = self.blobs.read_text(ck["clean_sha256"] or ck["raw_sha256"]).split("\n")
        ls = max(0, int(ck["line_start"]))
        le = min(len(clean_lines) - 1, int(ck["line_end"]))
        src_lines = [
            {"line_no": lno, "text": clean_lines[lno]}
            for lno in range(ls, le + 1)
            if lno < len(clean_lines) and clean_lines[lno].strip()
        ][:160]
        q_rows = conn.execute(
            "SELECT quote_id, line_start, line_end, verbatim_text FROM quotes WHERE edition_id = ? AND chunk_idx = ?",
            (ed_id, ck["chunk_idx"]),
        ).fetchall()
        rev_rows = conn.execute(
            "SELECT revision_no, recap_title, recap_markdown, created_by, created_at FROM chunk_revisions WHERE chunk_id = ? ORDER BY revision_no ASC",
            (chunk_id,),
        ).fetchall()
        prev_row = conn.execute(
            "SELECT chunk_id FROM chunks WHERE edition_id = ? AND chunk_idx = ?",
            (ed_id, int(ck["chunk_idx"]) - 1),
        ).fetchone()
        next_row = conn.execute(
            "SELECT chunk_id FROM chunks WHERE edition_id = ? AND chunk_idx = ?",
            (ed_id, int(ck["chunk_idx"]) + 1),
        ).fetchone()
        lore_items = self.exts.get_effective_values("chunk", chunk_id, "chunk.lore")
        return {
            "chunk_id": chunk_id,
            "chunk_idx": int(ck["chunk_idx"]),
            "recap_title": ck["recap_title"] or f"第 {int(ck['chunk_idx']) + 1} 片",
            "recap_markdown": ck["recap_markdown"] or "（本片尚未生成故事脉络，可在加工中心或点击重跑生成）",
            "recap_state": ck["recap_state"],
            "source_lines": src_lines or [{"line_no": 1, "text": "（本片正文段落）"}],
            "quotes": [dict(q) for q in q_rows],
            "revisions": [dict(rv) for rv in rev_rows],
            "widgets": {"extension_key": "chunk.lore", "items": lore_items},
            "prev_chunk_id": prev_row["chunk_id"] if prev_row else None,
            "next_chunk_id": next_row["chunk_id"] if next_row else None,
        }

    def build_structure_and_dualviews(self, work_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if not w or not w["active_edition_id"]:
            return {}, {}
        ed_id = w["active_edition_id"]
        ed = conn.execute("SELECT * FROM editions WHERE edition_id = ?", (ed_id,)).fetchone()
        clean_lines = self.blobs.read_text(ed["clean_sha256"] or ed["raw_sha256"]).split("\n") if ed else []

        structure = self.build_structure_only(work_id)
        ck_rows = conn.execute("SELECT * FROM chunks WHERE edition_id = ? ORDER BY chunk_idx ASC", (ed_id,)).fetchall()

        dual_views: dict[str, Any] = {}
        for idx, ck in enumerate(ck_rows):
            cid = ck["chunk_id"]
            ls = max(0, int(ck["line_start"]))
            le = min(len(clean_lines) - 1, int(ck["line_end"]))
            src_lines = [{"line_no": lno, "text": clean_lines[lno]} for lno in range(ls, le + 1) if lno < len(clean_lines) and clean_lines[lno].strip()][:160]
            q_rows = conn.execute("SELECT quote_id, line_start, line_end, verbatim_text FROM quotes WHERE edition_id = ? AND chunk_idx = ?", (ed_id, ck["chunk_idx"])).fetchall()
            rev_rows = conn.execute("SELECT revision_no, recap_title, recap_markdown, created_by, created_at FROM chunk_revisions WHERE chunk_id = ? ORDER BY revision_no ASC", (cid,)).fetchall()
            dual_views[cid] = {
                "chunk_id": cid,
                "chunk_idx": int(ck["chunk_idx"]),
                "recap_title": ck["recap_title"] or f"第 {int(ck['chunk_idx']) + 1} 片",
                "recap_markdown": ck["recap_markdown"] or "（本片尚未生成故事脉络，可在加工中心或点击重跑生成）",
                "recap_state": ck["recap_state"],
                "source_lines": src_lines or [{"line_no": 1, "text": "（本片正文段落）"}],
                "quotes": [dict(q) for q in q_rows],
                "revisions": [dict(rv) for rv in rev_rows],
                "prev_chunk_id": ck_rows[idx - 1]["chunk_id"] if idx > 0 else None,
                "next_chunk_id": ck_rows[idx + 1]["chunk_id"] if idx + 1 < len(ck_rows) else None,
            }
        return structure, dual_views

    def build_persons_for_work(
        self,
        work_id: str,
        spoiler_chunk_cap: int | None = None,
        rel_payload: dict[str, Any] | None = None,
        *, preview_all: bool = False,
    ) -> list[dict[str, Any]]:
        from ..pipelines.persona_soul import compute_person_v28_view, resolve_effective_spoiler_cap

        conn = self.db.read_conn()
        w_row = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if not w_row:
            return []
        eff_cap, max_app = resolve_effective_spoiler_cap(
            conn, work_id, w_row["active_edition_id"], spoiler_chunk_cap, preview_all=preview_all,
        )
        if rel_payload is None:
            try:
                rel_payload = self.rel_pipe.get_relations_payload(work_id)
            except Exception:
                rel_payload = {}

        ents = conn.execute(
            """SELECT e.*, m.canonical_name AS master_name, m.universe_id AS master_universe_id, u.name AS universe_name
               FROM entities e
               LEFT JOIN character_masters m ON m.master_id = e.master_id
               LEFT JOIN universes u ON u.universe_id = m.universe_id
               WHERE e.work_id = ? AND e.entity_type = 'character'
               ORDER BY CASE e.role_tier WHEN 'protagonist' THEN 0 WHEN 'core' THEN 1 WHEN 'supporting' THEN 2 ELSE 3 END,
                        e.first_chunk_idx ASC, e.entity_id ASC""",
            (work_id,),
        ).fetchall()
        work_slots = conn.execute(
            "SELECT * FROM extension_values WHERE target_kind = 'work' AND target_id = ? AND ext_key = 'art.slot' ORDER BY version_no DESC",
            (work_id,),
        ).fetchall()

        avatar_by_id: dict[str, str] = {
            ent["entity_id"]: self._resolve_portrait_url(ent["primary_image_sha"], ent["name"]) for ent in ents
        }
        out = []
        for ent in ents:
            eid = ent["entity_id"]
            if int(ent["first_chunk_idx"] or 0) > eff_cap:
                continue
            specs = self.exts.get_effective_values("entity", eid, "entity.visual_spec", spoiler_chunk_cap=eff_cap)
            vspec = specs[0]["payload"] if specs else {
                "appearance_fact": f"{ent['name']}，鲜明原著人物神态",
                "inferred_detail": "契合原著世界观衣饰细节",
                "comfy_params": "CFG 5.5 · 832×1216",
            }
            dossiers = self.exts.get_effective_values("entity", eid, "entity.dossier", spoiler_chunk_cap=eff_cap)
            # Older dossiers stored the complete story in one value. Only show versioned act summaries here.
            dossiers = [value for value in dossiers if str(value["sub_key"]).startswith("stage_bio_act_")]
            ent_slots = conn.execute(
                "SELECT * FROM extension_values WHERE target_kind = 'entity' AND target_id = ? AND ext_key = 'art.slot' ORDER BY version_no DESC",
                (eid,),
            ).fetchall()
            slots_map: dict[str, list[dict[str, Any]]] = {k: [] for k in ACTIVE_11_SLOTS}
            for sr in [*work_slots, *ent_slots]:
                sk = sr["sub_key"]
                if sk in slots_map and sr["blob_sha256"]:
                    slots_map[sk].append(
                        {
                            "value_id": sr["value_id"],
                            "version_no": int(sr["version_no"]),
                            "is_active": bool(sr["is_active"]),
                            "blob_url": self._blob_url(sr["blob_sha256"]),
                            "created_at": sr["created_at"],
                        }
                    )
            slot_count = sum(1 for v in slots_map.values() if v)
            avatar_url = avatar_by_id.get(eid, "")
            pending_dossier = (not dossiers) and str(ent["brief"] or "").startswith("由读者手动增补")
            base_dict = {
                "entity_id": eid,
                "name": ent["name"],
                "master_id": ent["master_id"] if "master_id" in ent.keys() else None,
                "master_name": ent["master_name"] or "",
                "universe_name": ent["universe_name"] or "",
                "role_tier": ent["role_tier"],
                "faction": "核心人物",
                "first_chunk_idx": int(ent["first_chunk_idx"] or 0),
                "avatar_url": avatar_url,
                "stage_dossiers": [
                    {"title": value["payload"].get("title", ""), "text": value["payload"].get("markdown", "")}
                    for value in dossiers if isinstance(value["payload"], dict)
                ],
                "dossier_state": "pending" if pending_dossier else ("ready" if dossiers else "basic"),
                "_pending_dossier": pending_dossier,
                "slot_count": slot_count,
                "chat_enabled": True,
                "aliases": json.loads(ent["aliases_json"] or "[]"),
                "brief": "",
                "greeting": f"我是{ent['name']}。",
                "spoiler_replies": {"early": f"我是{ent['name']}。"},
                "visual_spec": vspec,
                "art_slots": slots_map,
            }
            v28_person = compute_person_v28_view(
                self.db,
                self.exts,
                rel_payload,
                w_row,
                ent,
                spoiler_chunk_cap=eff_cap,
                max_approved_chunk=max_app,
                base_person_dict=base_dict,
            )
            for ov in v28_person.get("orbit_views") or []:
                ov["partner_avatar"] = avatar_by_id.get(ov["partner_id"], "")
            out.append(v28_person)
        return out

    def build_attention_inbox(self) -> dict[str, Any]:
        """04 §7.7：服务端统一聚合『待你拍板』4 类事项，与前端 store.getAttentionInbox 100% 同源对齐."""
        conn = self.db.read_conn()
        items: list[dict[str, Any]] = []

        # 1. intake 待裁定候选
        pending_rows = conn.execute(
            "SELECT * FROM tasks WHERE state = 'awaiting_approval' AND stage_key = 'raw' ORDER BY created_at DESC"
        ).fetchall()
        for pr in pending_rows:
            inp = json.loads(pr["input_json"] or "{}")
            prop = inp.get("proposal", {})
            fn = inp.get("filename", "待确认书稿.txt")
            items.append(
                {
                    "kind": "intake",
                    "id": pr["edition_id"],
                    "work_id": prop.get("matched_work_id"),
                    "title": f"《{fn}》待确认书系归属",
                    "detail": prop.get("reason", "分类助手建议人工核定书系归属"),
                    "actions": ["confirm", "reject"],
                }
            )

        for group in conn.execute(
            "SELECT group_id, canonical_work_id, name FROM work_groups WHERE status = 'needs_review' ORDER BY updated_at DESC, group_id"
        ):
            items.append({
                "kind": "intake",
                "id": group["group_id"],
                "work_id": group["canonical_work_id"] or None,
                "title": group["name"] or "书组待确认",
                "detail": "请核对这些文件是否属于同一本书",
                "actions": ["open_group_review"],
            })

        # 2. failed_task 等人冻结任务
        failed_rows = conn.execute(
            """SELECT t.*, w.title AS work_title
               FROM tasks t
               LEFT JOIN works w ON w.work_id = t.work_id
               WHERE t.waits_for_person = 1 AND t.state = 'failed'
               ORDER BY t.created_at DESC"""
        ).fetchall()
        for t in failed_rows:
            c_str = f"第 {int(t['chunk_idx']) + 1} 片" if t["chunk_idx"] is not None else t["stage_key"]
            items.append(
                {
                    "kind": "failed_task",
                    "id": t["task_id"],
                    "work_id": t["work_id"],
                    "title": f"《{t['work_title'] or '馆藏作品'}》{c_str}连续重试未过已暂停",
                    "detail": t["error_detail"] or "连续重试未过校验，已冻结自动重试等你拍板",
                    "actions": ["retry", "ignore"],
                }
            )

        # 3. draft_chunks 按书聚合的待确认脉络片
        draft_rows = conn.execute(
            """SELECT w.work_id, w.title, COUNT(*) AS draft_cnt, MIN(c.chunk_idx) AS first_draft
               FROM works w
               JOIN chunks c ON c.edition_id = w.active_edition_id
               WHERE w.deleted_at IS NULL AND w.is_hidden = 0 AND c.recap_state = 'draft_ready'
               GROUP BY w.work_id, w.title"""
        ).fetchall()
        for dr in draft_rows:
            items.append(
                {
                    "kind": "draft_chunks",
                    "id": dr["work_id"],
                    "work_id": dr["work_id"],
                    "title": f"《{dr['title']}》有 {int(dr['draft_cnt'])} 片故事脉络待确认",
                    "detail": "确认后即可解锁下游多幕关系图与人物档案更新",
                    "draft_count": int(dr["draft_cnt"]),
                    "chunk_idx": int(dr["first_draft"]),
                    "actions": ["open_reader"],
                }
            )

        # 4. proposal 待批准 L3 改动提案
        prop_rows = conn.execute(
            "SELECT * FROM change_proposals WHERE status = 'pending' ORDER BY created_at DESC"
        ).fetchall()
        for p in prop_rows:
            imp = json.loads(p["impact_json"] or "{}")
            items.append(
                {
                    "kind": "proposal",
                    "id": p["proposal_id"],
                    "work_id": None,
                    "title": p["title"],
                    "detail": f"{p['reason']}（{imp.get('summary', '')}）",
                    "actions": ["approve", "reject"],
                }
            )

        attention = build_attention_summary(self.db)
        return {
            "count": len(items),
            "items": items,
            "breakdown": attention["breakdown"],
            "attention": attention,
        }

    def build_work_full_bundle(self, work_id: str) -> dict[str, Any]:
        """按需返回单部作品的全套阅读器、关系图、人物与扩展数据（供前端进入书内页秒级补齐）."""
        st, dv = self.build_structure_and_dualviews(work_id)
        rel = self.rel_pipe.get_relations_payload(work_id)
        persons = self.build_persons_for_work(work_id, rel_payload=rel)
        chunk_ids = [c["chunk_id"] for c in st.get("chunks", [])]
        entity_ids = [p["entity_id"] for p in persons]

        ext_vals = list(self.exts.get_effective_values("work", work_id))
        for cid in chunk_ids:
            ext_vals.extend(self.exts.get_effective_values("chunk", cid))
        for eid in entity_ids:
            ext_vals.extend(self.exts.get_effective_values("entity", eid))
        return {
            "work_id": work_id,
            "structure": st,
            "dualViews": dv,
            "relations": rel,
            "persons": persons,
            "extensionValues": ext_vals,
        }

    def build_full_bootstrap(self, focus_work_id: str | None = None, light: bool = False) -> dict[str, Any]:
        """返回首页卡片。指定作品时，优先加载该书的阅读、人物和关系数据。"""
        conn = self.db.read_conn()
        total_works_count = conn.execute(
            "SELECT COUNT(*) FROM works WHERE deleted_at IS NULL AND is_hidden = 0"
        ).fetchone()[0]
        if total_works_count > 240:
            works, shelf_total_main = self.build_default_shelf_page(72, 0)
            picked = {card["work_id"] for card in works}
            extra_ids = [row["work_id"] for row in conn.execute(
                """SELECT w.work_id FROM works w
                   WHERE w.deleted_at IS NULL AND w.is_hidden = 0
                     AND w.work_id NOT IN (SELECT value FROM json_each(?))
                     AND (
                         w.work_id = ?
                         OR EXISTS (SELECT 1 FROM chunks c WHERE c.edition_id = w.active_edition_id AND c.recap_state = 'failed')
                         OR EXISTS (SELECT 1 FROM tasks t WHERE t.work_id = w.work_id AND t.state = 'failed')
                     )
                   ORDER BY (w.work_id = ?) DESC, w.sort_pin DESC, w.created_at DESC, w.rowid LIMIT 24""",
                (json.dumps(sorted(picked)), focus_work_id or "", focus_work_id or ""),
            )]
            works.extend(self.build_all_work_cards_fast(work_ids=extra_ids))
        else:
            works = self.build_all_work_cards_fast()
            shelf_total_main = sum(1 for w in works if not w["hidden_in_main_grid"])

        main_visible_ids = [w["work_id"] for w in works if not w["hidden_in_main_grid"]]
        eager_ids = {focus_work_id} if focus_work_id else set(main_visible_ids[:6])

        structures: dict[str, Any] = {}
        dual_views: dict[str, Any] = {}
        relations_map: dict[str, Any] = {}
        persons_map: dict[str, Any] = {}

        # 杜绝万书 10,000 次 build_structure_only 循环！仅预热焦点作品，其余进阅读页时走 /bundle 毫秒懒加载
        structure_warm_ids = set(main_visible_ids[:16]) | eager_ids
        for wid in structure_warm_ids:
            if wid in eager_ids and not light:
                st, dv = self.build_structure_and_dualviews(wid)
                structures[wid] = st
                dual_views.update(dv)
                relations_map[wid] = self.rel_pipe.get_relations_payload(wid)
                persons_map[wid] = self.build_persons_for_work(wid, rel_payload=relations_map[wid])
            else:
                structures[wid] = self.build_structure_only(wid)

        pending_rows = conn.execute(
            "SELECT * FROM tasks WHERE state = 'awaiting_approval' AND stage_key = 'raw' ORDER BY created_at DESC"
        ).fetchall()
        intake_pending = []
        for pr in pending_rows:
            inp = json.loads(pr["input_json"] or "{}")
            intake_pending.append(
                {
                    "edition_id": pr["edition_id"],
                    "task_id": pr["task_id"],
                    "filename": inp.get("filename", "待确认书稿.txt"),
                    "char_count": inp.get("char_count", 0),
                    "status": "awaiting_approval",
                    "proposal": inp.get("proposal", {}),
                }
            )

        task_rows = conn.execute(
            """SELECT t.*, w.title AS work_title FROM tasks t
               LEFT JOIN works w ON w.work_id = t.work_id
               WHERE t.state != 'awaiting_approval'
               ORDER BY t.created_at DESC LIMIT 80"""
        ).fetchall()
        tasks_list = [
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
            for t in task_rows
        ]

        prop_rows = conn.execute("SELECT * FROM change_proposals ORDER BY created_at DESC LIMIT 40").fetchall()
        proposals = [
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
            for p in prop_rows
        ]

        oplog_rows = conn.execute(
            "SELECT op_id, actor, action_type, summary, is_reverted, created_at FROM operation_log ORDER BY created_at DESC LIMIT 100"
        ).fetchall()
        oplog = [
            {
                "op_id": o["op_id"],
                "action_type": o["action_type"],
                "summary": o["summary"],
                "source_layer": o["actor"],
                "created_at": o["created_at"],
                "undone": bool(o["is_reverted"]),
                "can_undo": o["action_type"] not in ("undo", "migrate_v072") and not bool(o["is_reverted"]),
            }
            for o in oplog_rows
        ]

        mc_rows = conn.execute("SELECT * FROM model_calls ORDER BY created_at DESC LIMIT 50").fetchall()
        if total_works_count > 240:
            # 万书模式下仅随 bootstrap 下发当前预热作品的扩展值，单书详情随 /bundle 按需挂载
            warm_wids = {w["work_id"] for w in works}
            ext_vals = [v for v in self.exts.get_effective_values(target_kind="work") if v["target_id"] in warm_wids]
            for eid_list in persons_map.values():
                for p_obj in eid_list:
                    ext_vals.extend(self.exts.get_effective_values("entity", p_obj["entity_id"]))
            for st_obj in structures.values():
                for ck_obj in st_obj.get("chunks", [])[:8]:
                    ext_vals.extend(self.exts.get_effective_values("chunk", ck_obj["chunk_id"]))
        else:
            ext_vals = self.exts.get_effective_values()
        settings = self.db.get_settings_dict()
        settings["data_dir"] = str(self.data_dir)

        models_cfg = self._load_json_config("models.json", self._default_models_cfg())
        for c in models_cfg.get("cloud", []):
            c["api_key_masked"] = self.cloud.get_masked_key(c.get("name", ""), c.get("api_key_env", ""))
            c.pop("api_key", None)

        assistant_hist = self.assistant.list_sessions_and_messages()["recent_by_role"]

        return {
            "liveBackend": True,
            "scheduler": self.scheduler.get_status_snapshot(),
            "settings": settings,
            "models": models_cfg,
            "comfy": self._load_json_config("comfy_bindings.json", self._default_comfy_cfg()),
            "taxonomy": self._load_json_config("taxonomy.json", self._default_taxonomy_cfg()),
            "shelfTagCounts": self.build_shelf_tag_counts(),
            "prompts": load_prompts_with_upgrade_protection(self.cfg_dir),
            "doctor": self._get_cached_doctor_items(),
            "series": self.build_series_list(max_items=60 if total_works_count > 240 else None),
            "seriesTotal": int(
                conn.execute(
                    "SELECT COUNT(DISTINCT series_id) AS c FROM works WHERE deleted_at IS NULL AND is_hidden = 0"
                ).fetchone()["c"]
            ),
            "works": works,
            "worksTotal": total_works_count,
            "shelfMainTotal": shelf_total_main,
            "intakePending": intake_pending,
            "structures": structures,
            "dualViews": dual_views,
            "relations": relations_map,
            "persons": persons_map,
            "tasks": tasks_list,
            "proposals": proposals,
            "operationLog": oplog,
            "modelCalls": [dict(m) for m in mc_rows],
            "extensionDefinitions": self.exts.list_definitions(include_disabled=True),
            "extensionValues": ext_vals,
            "assistantSessions": assistant_hist,
            "bossReportSummary": (
                {
                    "unread_count": self.assistant.mailbox.get_unread_report_count(),
                    "latest": self.assistant.mailbox.get_latest_boss_report(),
                }
                if hasattr(self, "assistant") and self.assistant is not None
                else {"unread_count": 0, "latest": None}
            ),
            "attentionInbox": self.build_attention_inbox(),
            "loadedWorkBundles": list(eager_ids) if not light else [],
        }

    def _load_json_config(self, filename: str, default_obj: dict[str, Any]) -> dict[str, Any]:
        if filename == "models.json":
            return load_config(self.root_dir, filename, default_obj, local_overlay=True)
        p = self.cfg_dir / filename
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
        self.cfg_dir.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(default_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        return default_obj

    @staticmethod
    def _default_models_cfg() -> dict[str, Any]:
        return {
            "schema_version": 1,
            "active_local": "qwen4_35b",
            "main_local": "qwen4_35b",
            "stage_models": {"split": "qwen4_35b", "recap": "gemma12b", "graph": "qwen4_35b", "dossier": "qwen4_35b", "tag": "qwen4_35b"},
            "local": [
                {"name": "gemma12b", "label": "Gemma4 12B QAT Uncensored Q4_K_M（散文/叙事/陪伴主力）", "model": r"E:\LMStudio\models\HauhauCS\Gemma4-12B-QAT-Uncensored-HauhauCS-Balanced\Gemma4-12B-QAT-Uncensored-HauhauCS-Balanced-Q4_K_M.gguf", "context": 32768, "gpu_layers": 99, "n_cpu_moe": 0, "reasoning_off": "none", "enabled": True},
                {"name": "qwen35_9b", "label": "Qwen3.5 9B Uncensored Q4_K_M（轻量快速巡检）", "model": r"E:\LMStudio\models\HauhauCS\Qwen3.5-9B-Uncensored-HauhauCS-Aggressive\Qwen3.5-9B-Uncensored-HauhauCS-Aggressive-Q4_K_M.gguf", "context": 32768, "gpu_layers": 99, "n_cpu_moe": 0, "reasoning_off": "budget", "enabled": True},
                {"name": "qwen4_35b", "label": "Qwen4 35B-A3B Uncensored Q4_K_M（结构推理/馆长维护主力，需 llama-b13032 后端）", "model": r"E:\LMStudio\models\OpenUncensored\Qwen4-35B-A3B-Uncensored-GGUF\Qwen4-35B-A3B-Uncensored-Q4_K_M.gguf", "backend": r"E:\LMStudio\llama-b13032\bin", "context": 32768, "gpu_layers": 99, "n_cpu_moe": 38, "moe_cache_mib": 4096, "threads": 16, "lazy_mode": "auto", "fit": True, "cache_type_k": "q8_0", "cache_type_v": "q8_0", "reasoning_off": "budget", "enabled": True},
            ],
            "business_models": {k: dict(v) for k, v in DEFAULT_BUSINESS_MODELS.items()},
            "cloud": [{"name": "deepseek", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key_env": "CHUANSHU_DEEPSEEK_KEY", "context": 128000}],
        }

    @staticmethod
    def _default_comfy_cfg() -> dict[str, Any]:
        return {
            "schema_version": 1,
            "base_url": "127.0.0.1:8188",
            "last_test_ok": True,
            "last_test_note": "未启动 ComfyUI 时自动由内置 Pillow 暗金典藏画板生成概念海报 WebP",
            "bindings": [
                {"binding_id": "bind_cinematic_16x9", "name": "宽银幕概念剧照工作流（16:9）", "workflow_file": "配置/workflows/cinematic_cover_16x9.json", "prompt_node": "6.inputs.text", "size_node": "5.inputs.width/height", "seed_node": "3.inputs.seed", "slots": ["theme", "act1", "act2", "act3"]},
                {"binding_id": "bind_character_sheet", "name": "东方写实人物立绘与设定六槽（3:4）", "workflow_file": "配置/workflows/character_portrait_v2.json", "prompt_node": "12.inputs.positive", "size_node": "8.inputs.width/height", "seed_node": "4.inputs.noise_seed", "ref_node": "19.inputs.image", "slots": ["portrait", "slot01", "slot02", "slot03", "slot04", "slot05", "slot06"]},
            ],
        }

    @staticmethod
    def _default_taxonomy_cfg() -> dict[str, Any]:
        return {
            "schema_version": "1.3.0",
            "dimensions": [
                {"key": "channel", "label": "频道基底", "options": ["严肃文学与纯文学", "男频", "女频", "通用轻小说与悬疑"], "disabled": []},
                {"key": "world_setting", "label": "世界观底座", "options": ["民国城乡（1911-1949）", "东方古典仙武", "奇幻魔法学园", "忍者忍界大陆", "武魂玄幻大陆", "历史真实朝代", "现代都市写实"], "disabled": []},
                {"key": "core_tags", "label": "题材与调性标签", "options": ["家族史诗", "乡土", "古典仙侠", "奇幻魔法", "热血忍者", "玄幻武魂", "凡人流", "苟道长生", "都市职场", "破镜重圆", "世情白描", "殿堂封神榜"], "disabled": []},
            ],
        }
