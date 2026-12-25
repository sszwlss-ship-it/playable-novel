"""三级分层记忆中枢（升级穿书 2.6：置顶永久金句槽 + 绝版孤本保护锁 + CJK 双粒度 FTS5 + 白话 Markdown 镜像）.

解决万书记忆不爆上下文且重要嘱咐永不挤丢的四大机制：
1. 分柜归档：按 `global`（老板总规矩）、`series:{id}`（家族户口本）、`work:{id}`（单书病历卡）、`scratchpad:{role}` 四层隔离存放；
2. 置顶永久结晶槽（9~10 分）：`pinned_golden_rules` / `pinned_notes` 物理免疫任何 FIFO 挤压，过三年也钉在卡片顶部；
3. 按需抽档：处理某书时仅抽出该书关联的 3 张薄卡（恒定 <= 1,350 字，与全馆总书数彻底解耦）；
4. 双粒度本地检索：同时支持 3+ 字 trigram FTS5 与 2 字中文专名（如「辰东」「林渊」「虐文」）毫秒级精确召回。
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any

from ..paths import data_dir
from ..ids import new_id
from ..storage.db import Db, utc_now_iso
from .schemas import (
    BossPolicyMemory,
    CapturedDirectiveItem,
    SeriesFamilyMemory,
    ShiftScratchpad,
    WorkMedicalCard,
)

try:
    import sqlite_vec  # type: ignore[import-not-found]

    SQLITE_VEC_AVAILABLE = True
except ImportError:
    sqlite_vec = None
    SQLITE_VEC_AVAILABLE = False

MEMORY_EXTRA_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS fts_agent_memories USING fts5(
    scope_id UNINDEXED,
    mem_key UNINDEXED,
    searchable_text,
    tokenize = 'trigram'
);
"""


def directive_identity(kind: str, text: str) -> str:
    """抽取叮嘱的业务身份键（如 shelf:辰东 / warn:虐），用于同名规矩跨措辞去重合并."""
    t = str(text or "")
    if kind in ("shelf_rule", "author_dedicated_shelf", "shelf") or ("单独排" in t or "专区" in t or "单独成列" in t or "单独一列" in t):
        m = re.search(r"作者\s*[「『\"“]?([\u4e00-\u9fffA-Za-z·]{2,8})[」』\"”]?", t)
        if not m:
            m = re.search(r"凡是\s*[「『\"“]?([\u4e00-\u9fffA-Za-z·]{2,8}?)[」』\"”]?的(?:书|作品|藏书)", t)
        if not m:
            m = re.search(r"([\u4e00-\u9fffA-Za-z·]{2,8})的(?:书|作品|藏书)", t)
        if not m:
            m = re.search(r"「?([\u4e00-\u9fffA-Za-z·]{2,8}?)专区", t)
        if m:
            return "shelf:" + m.group(1)
    if kind in ("dislike_or_warning", "logline_warning") or "预警" in t or "标出" in t or "标注" in t:
        m = re.search(r"遇到\s*([\u4e00-\u9fff]{1,5})", t)
        if not m:
            m = re.search(r"[【\[]([\u4e00-\u9fff]{1,4})(?:预警|标注)?[】\]]", t)
        if not m:
            m = re.search(r"「([\u4e00-\u9fff]{1,4})[^」]*预警", t)
        if m:
            return "warn:" + m.group(1).rstrip("文流")
    return ""


def _merge_similar_rule(items: list[str], new_text: str, threshold: float = 0.85) -> list[str]:
    """把语义/业务身份相同的新规矩并入列表：旧条被替换，避免同一规矩堆积多条."""
    ident = directive_identity("", new_text)
    kept: list[str] = []
    for it in items:
        if it == new_text:
            continue
        if ident and directive_identity("", it) == ident:
            continue
        if threshold and _rough_text_similarity(it, new_text) >= threshold:
            continue
        kept.append(it)
    kept.append(new_text)
    return kept


def _rough_text_similarity(a: str, b: str) -> float:
    """轻量去重相似度（CJK 双字 Jaccard），用于聊天要点/同类规矩去重，不引开发包依赖."""
    def grams(x: str) -> set[str]:
        norm = re.sub(r"\s+|[^\u4e00-\u9fffA-Za-z0-9]", "", x or "")
        if len(norm) < 2:
            return {norm} if norm else set()
        return {norm[i : i + 2] for i in range(len(norm) - 1)}

    ga, gb = grams(a), grams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / max(1, len(ga | gb))


def human_locked_work_fields(conn: Any, work_id: str) -> set[str]:
    """从 operation_log 与单书记忆中精确识别老板亲手改过的字段及绝版孤本锁（edition_spine）."""
    locked: set[str] = set()
    rows = conn.execute(
        """SELECT after_snapshot FROM operation_log
           WHERE actor IN ('user', 'human') AND is_reverted = 0
             AND action_type IN ('edit_work', 'manual_edit_work', 'write_extension', 'patch_work')
             AND after_snapshot LIKE ?
           LIMIT 30""",
        (f"%{work_id}%",),
    ).fetchall()
    for r in rows:
        try:
            tables = json.loads(r["after_snapshot"] or "{}").get("tables", {})
            for item in tables.get("works", []):
                if (item.get("pk") or {}).get("work_id") == work_id and isinstance(item.get("row"), dict):
                    for col in ("title", "author", "logline"):
                        if col in item["row"]:
                            locked.add(col)
        except Exception:
            continue

    human_tag = conn.execute(
        """SELECT 1 FROM extension_values
           WHERE target_kind = 'work' AND target_id = ? AND ext_key = 'work.tags'
             AND source_layer = 'human' AND is_active = 1 LIMIT 1""",
        (work_id,),
    ).fetchone()
    if human_tag:
        locked.add("tags")

    memo = conn.execute(
        """SELECT mem_value_json FROM assistant_memories
           WHERE role = 'shared' AND scope_id = ? AND mem_key = 'medical_card'""",
        (f"work:{work_id}",),
    ).fetchone()
    try:
        raw_mem = json.loads(memo["mem_value_json"]) if memo else {}
    except (TypeError, ValueError):
        raw_mem = {}
    if isinstance(raw_mem, dict):
        locked.update(str(x) for x in (raw_mem.get("human_locked_fields") or []))
    return locked


class HierarchicalMemoryStore:
    """基于 SQLite assistant_memories + FTS5 + 白话 Markdown 档案夹的分级记忆总管."""

    MAX_RECENT_ITEMS = 5
    PROMPT_BUDGET_CHARS = 2000
    EPISODE_RETENTION = 400
    PROFILE_FIELDS = ("tastes", "taboos", "communication", "recurring_requests")

    def __init__(self, db: Db, root_dir: pathlib.Path | None = None, mirror_markdown: bool = True) -> None:
        self.db = db
        self.root_dir = root_dir
        self.mirror_markdown = mirror_markdown and (root_dir is not None)
        self._ensure_indexes()

    def _ensure_indexes(self) -> None:
        with self.db.write() as conn:
            conn.execute(MEMORY_EXTRA_DDL.strip())
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'fts_assistant_messages' AND type = 'table'"
            ).fetchone():
                conn.execute(
                    """CREATE VIRTUAL TABLE fts_assistant_messages USING fts5(
                           content, content='assistant_messages', content_rowid='rowid', tokenize='trigram')"""
                )
                conn.execute(
                    "INSERT INTO fts_assistant_messages(fts_assistant_messages) VALUES ('rebuild')"
                )
                conn.execute(
                    """CREATE TRIGGER assistant_message_search_insert AFTER INSERT ON assistant_messages BEGIN
                           INSERT INTO fts_assistant_messages(rowid, content) VALUES (NEW.rowid, NEW.content);
                       END"""
                )
                conn.execute(
                    """CREATE TRIGGER assistant_message_search_delete AFTER DELETE ON assistant_messages BEGIN
                           INSERT INTO fts_assistant_messages(fts_assistant_messages, rowid, content)
                           VALUES ('delete', OLD.rowid, OLD.content);
                       END"""
                )
                conn.execute(
                    """CREATE TRIGGER assistant_message_search_update AFTER UPDATE OF content ON assistant_messages BEGIN
                           INSERT INTO fts_assistant_messages(fts_assistant_messages, rowid, content)
                           VALUES ('delete', OLD.rowid, OLD.content);
                           INSERT INTO fts_assistant_messages(rowid, content) VALUES (NEW.rowid, NEW.content);
                       END"""
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assistant_messages_session_role "
                "ON assistant_messages(session_id, assistant_role)"
            )
            if SQLITE_VEC_AVAILABLE and sqlite_vec is not None:
                try:
                    conn.enable_load_extension(True)
                    sqlite_vec.load(conn)
                    conn.enable_load_extension(False)
                except Exception:
                    pass

    def search_session_messages(
        self,
        role: str,
        *,
        query: str = "",
        session_id: str = "",
        around_msg_id: str = "",
        exclude_session_id: str = "",
        limit: int = 5,
        window: int = 2,
        char_offset: int = 0,
    ) -> dict[str, Any]:
        """按馆员角色查找历史对话，或读取同一会话中指定消息的上下文。"""
        conn = self.db.read_conn()
        role_filter = """COALESCE(NULLIF(m.assistant_role, ''),
                            (SELECT s.role FROM assistant_sessions s WHERE s.session_id = m.session_id)) = ?"""
        filters = [role_filter, "m.role IN ('user', 'assistant')"]
        params: list[Any] = [role]
        if session_id:
            filters.append("m.session_id = ?")
            params.append(session_id)
        if exclude_session_id:
            filters.append("m.session_id != ?")
            params.append(exclude_session_id)
        where = " AND ".join(filters)
        columns = "m.msg_id, m.session_id, m.role, m.content, m.created_at"
        if around_msg_id:
            anchor = conn.execute(
                f"SELECT m.rowid, {columns} FROM assistant_messages m WHERE {where} AND m.msg_id = ?",
                [*params, around_msg_id],
            ).fetchone()
            if not anchor:
                return {"items": [], "count": 0}
            window = max(0, min(5, window))

            def neighbors(operator: str, order: str) -> list[dict[str, Any]]:
                return [dict(row) for row in conn.execute(
                    f"""SELECT {columns} FROM assistant_messages m
                        WHERE m.session_id = ? AND {role_filter} AND m.role IN ('user', 'assistant')
                          AND m.rowid {operator} ? ORDER BY m.rowid {order} LIMIT ?""",
                    (anchor["session_id"], role, anchor["rowid"], window),
                )]

            items = list(reversed(neighbors("<", "DESC"))) + [dict(anchor)] + neighbors(">", "ASC")
        else:
            query = query.strip()
            if not query:
                return {"items": [], "count": 0, "error": "请提供要查找的关键词或消息 ID"}
            limit = max(1, min(8, limit))
            if len(query) >= 3 and "\x00" not in query:
                term = '"' + query.replace('"', '""') + '"'
                rows = conn.execute(
                    f"""SELECT {columns} FROM fts_assistant_messages
                        JOIN assistant_messages m ON m.rowid = fts_assistant_messages.rowid
                        WHERE fts_assistant_messages MATCH ? AND {where}
                        ORDER BY m.rowid DESC LIMIT ?""",
                    [term, *params, limit],
                )
            else:
                rows = conn.execute(
                    f"""SELECT {columns} FROM assistant_messages m WHERE {where}
                        AND instr(lower(m.content), lower(?)) > 0 ORDER BY m.rowid DESC LIMIT ?""",
                    [*params, query, limit],
                )
            items = [dict(row) for row in rows]

        for item in items:
            item.pop("rowid", None)
            content = item["content"]
            is_anchor = item["msg_id"] == around_msg_id
            start = max(0, char_offset) if is_anchor else 0
            if not around_msg_id:
                match_at = content.lower().find(query.lower())
                start = max(0, match_at - 120)
            stop = start + (1500 if is_anchor else 500)
            item["content"] = content[start:stop]
            item["char_offset"] = start
            item["next_char_offset"] = stop if stop < len(content) else None
        return {"items": items, "count": len(items)}

    # ==================== 底层通用 CRUD 与 FTS 同步 ====================

    def _upsert_raw(
        self,
        role: str,
        scope_id: str,
        mem_key: str,
        payload: dict[str, Any],
        searchable_text: str = "",
    ) -> None:
        now = utc_now_iso()
        payload = {**payload, "updated_at": now}
        val_json = json.dumps(payload, ensure_ascii=False)
        with self.db.write() as conn:
            existing = conn.execute(
                "SELECT memory_id FROM assistant_memories WHERE role = ? AND scope_id = ? AND mem_key = ?",
                (role, scope_id, mem_key),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE assistant_memories SET mem_value_json = ?, updated_at = ? WHERE memory_id = ?",
                    (val_json, now, existing["memory_id"]),
                )
            else:
                conn.execute(
                    """INSERT INTO assistant_memories(memory_id, role, scope_id, mem_key, mem_value_json, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (new_id("mem"), role, scope_id, mem_key, val_json, now),
                )
            conn.execute(
                "DELETE FROM fts_agent_memories WHERE scope_id = ? AND mem_key = ?",
                (scope_id, mem_key),
            )
            if searchable_text.strip():
                conn.execute(
                    "INSERT INTO fts_agent_memories(scope_id, mem_key, searchable_text) VALUES (?, ?, ?)",
                    (scope_id, mem_key, searchable_text.strip()[:2400]),
                )

    def _read_raw(self, role: str, scope_id: str, mem_key: str) -> dict[str, Any] | None:
        row = self.db.read_conn().execute(
            "SELECT mem_value_json FROM assistant_memories WHERE role = ? AND scope_id = ? AND mem_key = ?",
            (role, scope_id, mem_key),
        ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["mem_value_json"] or "{}")
        except Exception:
            return None

    def _mirror_md(self, rel_path: str, markdown_body: str) -> None:
        if not self.mirror_markdown or self.root_dir is None:
            return
        try:
            fp = data_dir(self.root_dir) / "记忆档案" / rel_path
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(markdown_body, encoding="utf-8")
        except Exception:
            pass

    # ==================== 1. 老板总馆规记忆（含永久金句槽、结构化指令与改口历史） ====================

    def get_boss_policy(self) -> BossPolicyMemory:
        raw = self._read_raw("shared", "global", "boss_policy")
        if raw:
            return BossPolicyMemory.model_validate(raw)
        return BossPolicyMemory(updated_at=utc_now_iso())

    def save_boss_policy(self, policy: BossPolicyMemory) -> BossPolicyMemory:
        # 永久金句槽（9~10分置顶）去重且永不按 FIFO 丢弃老金句（上限 12 条高优金句）
        policy.pinned_golden_rules = list(dict.fromkeys(r.strip() for r in policy.pinned_golden_rules if r.strip()))[:12]
        pinned_set = set(policy.pinned_golden_rules)
        policy.rules = [
            r for r in dict.fromkeys(r.strip() for r in policy.rules if r.strip()) if r not in pinned_set
        ][-8:]
        policy.rejected_patterns = list(dict.fromkeys(r.strip() for r in policy.rejected_patterns if r.strip()))[-8:]
        policy.preferred_genres = list(dict.fromkeys(g.strip() for g in policy.preferred_genres if g.strip()))[:10]
        policy.superseded_history = list(policy.superseded_history or [])[-12:]

        # 结构化指令按 (type, author/badge/target) 去重合并
        dedup_dirs: list[dict[str, Any]] = []
        seen_dir_keys: set[str] = set()
        for d in policy.structured_directives or []:
            if not isinstance(d, dict):
                continue
            dk = f"{d.get('type')}:{d.get('author', '')}:{d.get('badge', '')}:{','.join(d.get('keywords', []))}"
            if dk not in seen_dir_keys:
                seen_dir_keys.add(dk)
                dedup_dirs.append(d)
        policy.structured_directives = dedup_dirs[-16:]

        data = policy.to_dict()
        card_txt = policy.render_compact_card(max_chars=520)
        search_txt = " ".join(
            [
                card_txt,
                *policy.pinned_golden_rules,
                *policy.rules,
                *policy.preferred_genres,
                *policy.rejected_patterns,
            ]
        )
        self._upsert_raw("shared", "global", "boss_policy", data, searchable_text=search_txt)

        md_lines = ["# 老板总规矩（白盒持久化档案）", "", card_txt]
        if policy.superseded_history:
            md_lines.extend(["", "## 口味与规矩新旧演进台账（自动改口修正）"])
            for sh in policy.superseded_history[-5:]:
                md_lines.append(f"- `{sh.get('superseded_at', '')[:19]}` 作废旧条「{sh.get('old', '')}」 → 现行「{sh.get('new', '')}」")
        self._mirror_md("老板总规矩.md", "\n".join(md_lines) + "\n")
        return policy

    def apply_captured_directive_immediately(
        self,
        directive: CapturedDirectiveItem,
        fallback_work_id: str | None = None,
    ) -> dict[str, Any]:
        """当老板在聊天框里亲口交代规矩/口味/孤本保护/改口时，当场生效并钉入对应记忆卡."""
        now = utc_now_iso()
        policy = self.get_boss_policy()
        applied_info: dict[str, Any] = {
            "kind": directive.kind,
            "summary": directive.summary,
            "score": directive.importance_score,
            "pinned": False,
            "superseded": None,
            "locked_work_id": None,
        }

        # 分支 1：特定单书保护（如「这本残卷是绝版孤本，千万别拿精校版覆盖它」）
        target_wid = (directive.target_work_id or "").strip() or (fallback_work_id if directive.scope == "work" or directive.lock_orphan_edition else "")
        if (directive.kind == "book_protection" or directive.lock_orphan_edition) and target_wid:
            wcard = self.get_work_card(target_wid)
            lock_all = sorted(set(wcard.human_locked_fields) | {"title", "author", "logline", "tags", "edition_spine"})
            wcard.human_locked_fields = lock_all
            wcard.curation_tier = "tier_a_spotlight"
            pin_txt = directive.summary.strip()[:72]
            if pin_txt and pin_txt not in wcard.pinned_notes:
                wcard.pinned_notes.insert(0, pin_txt)
            self.update_work_card(wcard, new_event=f"老板钦定孤本最高保护锁：{pin_txt[:42]}")
            # 同步钉入总馆规金句槽，双保险绝不遗忘
            g_note = f"孤本铁律：《{wcard.title}》严禁被任何外部版本吸收或自动覆盖"
            if g_note not in policy.pinned_golden_rules:
                policy.pinned_golden_rules.insert(0, g_note)
            self.save_boss_policy(policy)
            applied_info["pinned"] = True
            applied_info["locked_work_id"] = target_wid
            return applied_info

        # 分支 2：前后口味改口（如以前「爱看系统流」，今天「系统流看腻了少推」）
        old_kw = (directive.supersede_old_genre or "").strip()
        if old_kw:
            removed_old: list[str] = []
            new_prefs = []
            for pg in policy.preferred_genres:
                if old_kw in pg or pg in old_kw:
                    removed_old.append(pg)
                else:
                    new_prefs.append(pg)
            policy.preferred_genres = new_prefs

            # 同时清理 rules / pinned_golden_rules 里夸赞该旧口味的过时记录
            clean_old_re = lambda s: (old_kw in s and any(w in s for w in ("爱看", "喜欢", "偏好", "多推")))
            for lst_name in ("rules", "pinned_golden_rules"):
                cur_lst = getattr(policy, lst_name)
                kept_lst = []
                for item in cur_lst:
                    if clean_old_re(item):
                        removed_old.append(item)
                    else:
                        kept_lst.append(item)
                setattr(policy, lst_name, kept_lst)

            old_desc = " / ".join(removed_old) if removed_old else f"旧偏好：{old_kw}"
            policy.superseded_history.append(
                {"old": old_desc[:60], "new": directive.summary[:68], "superseded_at": now}
            )
            dislike_note = f"近期少推/看腻：{old_kw}"
            if dislike_note not in policy.rejected_patterns:
                policy.rejected_patterns.append(dislike_note)
            applied_info["superseded"] = {"old": old_desc, "new": directive.summary}

        # 分支 3：新增喜爱流派 / 避雷流派
        if directive.preferred_genre_add.strip():
            pg_add = directive.preferred_genre_add.strip()
            # 若之前在避雷列表里，反向移除旧避雷（反向改口！）
            policy.rejected_patterns = [r for r in policy.rejected_patterns if pg_add not in r]
            if pg_add not in policy.preferred_genres:
                policy.preferred_genres.insert(0, pg_add)

        if directive.disliked_genre_add.strip():
            dg_add = directive.disliked_genre_add.strip()
            policy.preferred_genres = [p for p in policy.preferred_genres if dg_add not in p and p not in dg_add]
            rej_label = directive.summary[:68] if len(directive.summary) <= 28 else f"避雷忌口：{dg_add}"
            if rej_label not in policy.rejected_patterns:
                policy.rejected_patterns.append(rej_label)

        # 分支 4：可执行结构化指令（作者专属书架列 + 导语避雷标注）
        if directive.dedicated_author_shelf.strip():
            au = directive.dedicated_author_shelf.strip()
            shelf_name = f"{au}专区" if not au.endswith(("专区", "书架", "集")) else au
            policy.structured_directives.append(
                {"type": "author_dedicated_shelf", "author": au.replace("专区", ""), "shelf_name": shelf_name}
            )

        if directive.logline_warning_keyword.strip():
            kw = directive.logline_warning_keyword.strip()
            badge = (directive.logline_warning_badge or f"【{kw.rstrip('文')}预警】").strip()
            if not badge.startswith("【"):
                badge = f"【{badge.strip('[]【】')}】"
            watch_kws = [kw, kw.rstrip("文流")]
            if "虐" in kw:
                watch_kws.extend(["虐主", "虐心", "悲剧", "憋屈", "刀子", "灭门惨死", "家破人亡", "郁郁而终"])
            policy.structured_directives.append(
                {
                    "type": "logline_content_warning",
                    "keywords": list(dict.fromkeys(k for k in watch_kws if len(k) >= 2)),
                    "badge": badge,
                }
            )

        # 分支 5：按重要度决定钉入永久金句槽（9~10 分）还是常规馆规槽
        clean_sum = directive.summary.strip()[:64]
        if clean_sum:
            # 同一业务身份/语义相近的旧规矩先移除再追加，避免“说两遍措辞不同”堆成多条
            policy.pinned_golden_rules = _merge_similar_rule(list(policy.pinned_golden_rules), clean_sum)
            policy.rules = _merge_similar_rule(list(policy.rules), clean_sum)
            if directive.pin_golden or int(directive.importance_score) >= 9:
                applied_info["pinned"] = True

        self.save_boss_policy(policy)
        return applied_info

    def learn_from_boss_decision(
        self,
        action_name: str,
        title: str,
        approved: bool,
        boss_feedback: str = "",
        case_details: dict[str, Any] | None = None,
    ) -> BossPolicyMemory:
        """从老板每次点击『同意执行』或『不同意』中自动学习偏好与累计信任连胜."""
        policy = self.get_boss_policy()
        streaks = dict(policy.approval_streaks or {})
        if approved:
            streaks[action_name] = int(streaks.get(action_name, 0)) + 1
            if boss_feedback.strip():
                fb = f"老板批示：{boss_feedback.strip()[:54]}"
                if fb not in policy.pinned_golden_rules:
                    policy.pinned_golden_rules.append(fb)
        else:
            streaks[action_name] = 0
            if boss_feedback.strip():
                fb_rej = f"老板驳回铁律：{boss_feedback.strip()[:56]}"
                if fb_rej not in policy.pinned_golden_rules:
                    policy.pinned_golden_rules.append(fb_rej)
                policy.rejected_patterns.append(boss_feedback.strip()[:68])
            else:
                lesson = f"老板曾驳回「{title[:32]}」（同类操作需谨慎核实）"
                policy.rejected_patterns.append(lesson[:68])
        policy.approval_streaks = streaks
        self._record_decision_case(action_name, title, approved, boss_feedback, case_details or {})
        return self.save_boss_policy(policy)

    def _record_decision_case(self, action_name: str, title: str, approved: bool, feedback: str, details: dict[str, Any]) -> None:
        """把人工裁决保存成可检索案例，供后续同类判断参考。"""
        now = utc_now_iso()
        payload = {
            "action_name": action_name,
            "title": title[:160],
            "approved": bool(approved),
            "feedback": feedback.strip()[:600],
            "details": details,
            "created_at": now,
        }
        mem_key = f"decision_case:{action_name}:{now}"
        self._upsert_raw("shared", "decision_cases", mem_key, payload, searchable_text=f"{action_name} {title} {feedback} {json.dumps(details, ensure_ascii=False)[:800]}")

    def get_recent_decision_cases(self, limit: int = 8, action_name: str | None = None) -> list[dict[str, Any]]:
        rows = self.db.read_conn().execute(
            "SELECT mem_value_json FROM assistant_memories WHERE role='shared' AND scope_id='decision_cases' AND mem_key LIKE 'decision_case:%' ORDER BY updated_at DESC LIMIT ?",
            (max(1, min(30, int(limit))),),
        ).fetchall()
        out=[]
        for row in rows:
            try:
                item=json.loads(row["mem_value_json"] or "{}")
            except (TypeError,ValueError):
                continue
            if action_name and item.get("action_name") != action_name:
                continue
            out.append(item)
        return out


    def record_tool_outcome(
        self,
        tool_name: str,
        *,
        ok: bool,
        duration_ms: int = 0,
        approved: bool | None = None,
        reverted: bool = False,
        manual_correction: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        """记录工具结果。只做统计和建议，不自动扩大工具权限。"""
        now = utc_now_iso()
        payload = {
            "tool_name": str(tool_name),
            "ok": bool(ok),
            "duration_ms": max(0, int(duration_ms)),
            "approved": approved,
            "reverted": bool(reverted),
            "manual_correction": bool(manual_correction),
            "details": details or {},
            "created_at": now,
        }
        self._upsert_raw("shared", "tool_outcomes", f"tool_outcome:{new_id('out')}", payload, searchable_text=f"{tool_name} {ok}")

    def get_tool_metrics(self, tool_name: str | None = None, limit: int = 500) -> dict[str, Any]:
        rows = self.db.read_conn().execute(
            "SELECT mem_value_json FROM assistant_memories WHERE role='shared' AND scope_id='tool_outcomes' AND mem_key LIKE 'tool_outcome:%' ORDER BY updated_at DESC LIMIT ?",
            (max(1, min(2000, int(limit))),),
        ).fetchall()
        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                item = json.loads(row["mem_value_json"] or "{}")
            except (TypeError, ValueError):
                continue
            name = str(item.get("tool_name") or "")
            if not name or (tool_name and name != tool_name):
                continue
            rec = grouped.setdefault(name, {"calls":0,"success":0,"failures":0,"approvals":0,"rejections":0,"reverted":0,"manual_corrections":0,"duration_ms_total":0})
            rec["calls"] += 1
            rec["success"] += int(bool(item.get("ok")))
            rec["failures"] += int(not item.get("ok"))
            if item.get("approved") is True: rec["approvals"] += 1
            if item.get("approved") is False: rec["rejections"] += 1
            rec["reverted"] += int(bool(item.get("reverted")))
            rec["manual_corrections"] += int(bool(item.get("manual_correction")))
            rec["duration_ms_total"] += int(item.get("duration_ms") or 0)
        for rec in grouped.values():
            rec["success_rate"] = round(rec["success"] / max(1, rec["calls"]), 4)
            rec["approval_rate"] = round(rec["approvals"] / max(1, rec["approvals"] + rec["rejections"]), 4) if rec["approvals"] + rec["rejections"] else None
            rec["avg_duration_ms"] = round(rec["duration_ms_total"] / max(1, rec["calls"]))
            rec["score"] = rec["success"] * 1.0 + rec["approvals"] * 2.0 - rec["failures"] * 2.0 - rec["reverted"] * 4.0 - rec["manual_corrections"] * 2.0
        return grouped if tool_name is None else grouped.get(tool_name, {"calls":0,"success":0,"failures":0,"score":0})

    def render_tool_metrics(self, limit: int = 8) -> str:
        metrics = self.get_tool_metrics()
        if not metrics:
            return "暂无工具历史结果"
        rows = sorted(metrics.items(), key=lambda kv: kv[1].get("score", 0), reverse=True)[:max(1, int(limit))]
        return "；".join(f"{name}: 成功率{int(m.get('success_rate',0)*100)}%，调用{m.get('calls',0)}次，评分{m.get('score',0):.1f}" for name,m in rows)

    # ==================== 2. 家族户口本记忆（按 series_id 隔离 + 秒搜认亲） ====================

    def get_series_memory(self, series_id: str) -> SeriesFamilyMemory:
        raw = self._read_raw("shared", f"series:{series_id}", "family_dossier")
        if raw:
            return SeriesFamilyMemory.model_validate(raw)
        conn = self.db.read_conn()
        s_row = conn.execute("SELECT name FROM series WHERE series_id = ?", (series_id,)).fetchone()
        w_rows = conn.execute(
            """SELECT work_id, title, work_kind, continuity_lane
               FROM works WHERE series_id = ? AND deleted_at IS NULL AND is_hidden = 0
               ORDER BY created_at ASC""",
            (series_id,),
        ).fetchall()
        ent_rows = conn.execute(
            """SELECT DISTINCT name, entity_type, role_tier FROM entities
               WHERE series_id = ? AND role_tier IN ('protagonist', 'core')
               LIMIT 10""",
            (series_id,),
        ).fetchall()
        protags = [r["name"] for r in ent_rows if r["entity_type"] == "character"][:6]
        world_kws = [r["name"] for r in ent_rows if r["entity_type"] != "character"][:6]
        canon = [w["title"] for w in w_rows if w["continuity_lane"] == "canonical"]
        para = [w["title"] for w in w_rows if w["continuity_lane"] == "parallel"]
        return SeriesFamilyMemory(
            series_id=series_id,
            series_name=s_row["name"] if s_row else series_id,
            anchor_protagonists=protags,
            world_keywords=world_kws,
            canonical_order=canon,
            parallel_spin_offs=para,
            updated_at=utc_now_iso(),
        )

    def update_series_memory(
        self,
        mem: SeriesFamilyMemory,
        new_note: str = "",
        pin_note: str = "",
    ) -> SeriesFamilyMemory:
        if pin_note.strip():
            pn = pin_note.strip()[:72]
            if pn not in mem.pinned_notes:
                mem.pinned_notes.insert(0, pn)
            mem.pinned_notes = mem.pinned_notes[:5]

        if new_note.strip():
            mem.recent_notes.append(new_note.strip()[:72])

        if len(mem.recent_notes) > self.MAX_RECENT_ITEMS:
            overflow = mem.recent_notes[:-2]
            mem.recent_notes = mem.recent_notes[-2:]
            merged_hist = "；".join([mem.compacted_history, *overflow]).strip("； ")
            clauses = list(dict.fromkeys(c.strip() for c in merged_hist.split("；") if c.strip()))
            mem.compacted_history = "；".join(clauses[-3:])[:110]

        search_blob = " ".join(
            [
                mem.series_name,
                *mem.pinned_notes,
                *mem.anchor_protagonists,
                *mem.world_keywords,
                *mem.canonical_order,
                mem.compacted_history,
            ]
        )
        self._upsert_raw("shared", f"series:{mem.series_id}", "family_dossier", mem.to_dict(), searchable_text=search_blob)
        safe_sid = re.sub(r"[^a-zA-Z0-9_-]", "_", mem.series_id)
        self._mirror_md(f"家族/{safe_sid}.md", f"# 家族户口本：{mem.series_name}\n\n{mem.render_compact_card()}\n")
        return mem

    def search_memories_fts(self, query_keywords: list[str], mem_key: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        """双粒度记忆检索：3+字走 FTS5 trigram 倒排，2字中文专名走 SQLite 精确子串匹配，毫秒级返回."""
        conn = self.db.read_conn()
        hits: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        for kw in query_keywords:
            clean_kw = kw.strip().replace('"', "")
            if len(clean_kw) < 2:
                continue
            if len(clean_kw) >= 3:
                sql = "SELECT scope_id, mem_key, searchable_text FROM fts_agent_memories WHERE searchable_text MATCH ?"
                params: list[Any] = [f'"{clean_kw}"']
                if mem_key:
                    sql += " AND mem_key = ?"
                    params.append(mem_key)
                sql += " LIMIT ?"
                params.append(limit)
                rows = conn.execute(sql, params).fetchall()
            else:
                sql = "SELECT scope_id, mem_key, mem_value_json AS searchable_text FROM assistant_memories WHERE mem_value_json LIKE ?"
                params = [f"%{clean_kw}%"]
                if mem_key:
                    sql += " AND mem_key = ?"
                    params.append(mem_key)
                sql += " LIMIT ?"
                params.append(limit)
                rows = conn.execute(sql, params).fetchall()

            for r in rows:
                pair = (str(r["scope_id"]), str(r["mem_key"]))
                if pair not in seen:
                    seen.add(pair)
                    hits.append({"scope_id": pair[0], "mem_key": pair[1], "snippet": str(r["searchable_text"])[:180]})
                if len(hits) >= limit:
                    return hits
        return hits

    def search_related_families(self, clue_keywords: list[str], limit: int = 3) -> list[SeriesFamilyMemory]:
        raw_hits = self.search_memories_fts(clue_keywords, mem_key="family_dossier", limit=limit)
        sids = [h["scope_id"].removeprefix("series:") for h in raw_hits if h["scope_id"].startswith("series:")]
        return [self.get_series_memory(sid) for sid in sids[:limit]]

    # ==================== 3. 单书体检病历卡与人工/孤本保护锁 ====================

    def get_human_locked_work_fields(self, work_id: str) -> set[str]:
        return human_locked_work_fields(self.db.read_conn(), work_id)

    def is_orphan_protected(self, work_id: str) -> bool:
        """判断该书是否被老板设定为绝版孤本（禁止被其他版本静默吸收或覆盖主干）."""
        return "edition_spine" in self.get_human_locked_work_fields(work_id)

    def get_work_card(self, work_id: str) -> WorkMedicalCard:
        raw = self._read_raw("shared", f"work:{work_id}", "medical_card")
        locked = sorted(self.get_human_locked_work_fields(work_id))
        if raw:
            card = WorkMedicalCard.model_validate(raw)
            card.human_locked_fields = sorted(set(card.human_locked_fields) | set(locked))
            return card
        w = self.db.read_conn().execute(
            "SELECT title, sort_pin FROM works WHERE work_id = ?",
            (work_id,),
        ).fetchone()
        reading = self.db.read_conn().execute(
            "SELECT 1 FROM reading_state WHERE work_id = ? LIMIT 1",
            (work_id,),
        ).fetchone()
        tier = "tier_a_spotlight" if (reading or (w and int(w["sort_pin"] or 0) > 0)) else "tier_c_catalog"
        return WorkMedicalCard(
            work_id=work_id,
            title=w["title"] if w else work_id,
            curation_tier=tier,  # type: ignore[arg-type]
            human_locked_fields=locked,
            updated_at=utc_now_iso(),
        )

    def update_work_card(
        self,
        card: WorkMedicalCard,
        new_event: str = "",
        pin_note: str = "",
    ) -> WorkMedicalCard:
        if pin_note.strip():
            pn = pin_note.strip()[:72]
            if pn not in card.pinned_notes:
                card.pinned_notes.insert(0, pn)
            card.pinned_notes = card.pinned_notes[:5]

        if new_event.strip():
            card.recent_events.append(new_event.strip()[:68])
        if len(card.recent_events) > self.MAX_RECENT_ITEMS:
            older = card.recent_events[:-2]
            card.recent_events = card.recent_events[-2:]
            merged = "；".join([card.compacted_summary, *older]).strip("； ")
            uniq = list(dict.fromkeys(x.strip() for x in merged.split("；") if x.strip()))
            card.compacted_summary = "；".join(uniq[-3:])[:105]

        search_blob = (
            f"{card.title} {' '.join(card.pinned_notes)} {card.chapter_health} "
            f"{card.compacted_summary} {' '.join(card.recent_events)}"
        )
        self._upsert_raw("shared", f"work:{card.work_id}", "medical_card", card.to_dict(), searchable_text=search_blob)
        safe_wid = re.sub(r"[^a-zA-Z0-9_-]", "_", card.work_id)
        self._mirror_md(f"单书/{safe_wid}.md", f"# 单书病历卡：《{card.title}》\n\n{card.render_compact_card()}\n")
        return card

    # ==================== 4. 轮班断点手札（Scratchpad） ====================

    def get_scratchpad(self, role: str) -> ShiftScratchpad:
        norm_role = "librarian" if role != "steward" else "steward"
        raw = self._read_raw(norm_role, f"scratchpad:{norm_role}", "active_shift")
        if raw:
            return ShiftScratchpad.model_validate(raw)
        return ShiftScratchpad(role=norm_role)  # type: ignore[arg-type]

    def save_scratchpad(self, pad: ShiftScratchpad) -> ShiftScratchpad:
        self._upsert_raw(pad.role, f"scratchpad:{pad.role}", "active_shift", pad.to_dict())
        return pad

    # ==================== 5. 按需精准抽档组装器（恒定 <= 1,350 字，置顶金句永驻） ====================

    # ==================== 会话摘要（跨会话“最近聊过”+ 做梦清洗后的长期话题）与同类指令记忆 ====================

    def get_chat_digest(self, limit: int = 3) -> list[str]:
        raw = self._read_raw("shared", "chat_digest", "recent_chat_topics") or {}
        items = raw.get("items") if isinstance(raw, dict) else None
        out: list[str] = []
        for it in items or []:
            txt = str((it or {}).get("text") or "").strip() if isinstance(it, dict) else str(it).strip()
            if txt:
                out.append(txt)
        return out[-max(1, min(12, int(limit or 3))) :]

    def merge_chat_digest(self, text: str, *, max_items: int = 8) -> bool:
        """做梦深睡期调用：把一条会话要点并入『最近聊过』卡片（相似折叠、只留最近 N 条）."""
        clean = re.sub(r"\s+", " ", (text or "")).strip()[:120]
        if not clean:
            return False
        raw = self._read_raw("shared", "chat_digest", "recent_chat_topics") or {}
        prior = [it for it in (raw.get("items") or []) if isinstance(it, dict) and str(it.get("text") or "").strip()]
        for it in prior:
            old_txt = str(it.get("text") or "")
            if _rough_text_similarity(old_txt, clean) >= 0.72:
                it["text"] = clean if len(clean) >= len(old_txt) else old_txt
                it["updated_at"] = utc_now_iso()
                break
        else:
            prior.append({"text": clean, "updated_at": utc_now_iso()})
        prior = prior[-max(2, int(max_items)) :]
        payload = {"items": prior, "updated_at": utc_now_iso()}
        self._upsert_raw(
            "shared",
            "chat_digest",
            "recent_chat_topics",
            payload,
            searchable_text=" ".join(str(x.get("text") or "") for x in prior),
        )
        return True

    def record_directive_memo(self, role: str, scope_id: str, kind: str, summary: str, score: int = 5) -> bool:
        """写入单条叮嘱镜像记忆；同 kind 且语义相近的旧条目原地合并，避免同一句话重复堆库."""
        clean = re.sub(r"\s+", " ", (summary or "")).strip()[:120]
        if not clean:
            return False
        now = utc_now_iso()
        rows = self.db.read_conn().execute(
            "SELECT memory_id, mem_value_json FROM assistant_memories WHERE role = ? AND scope_id = ? AND mem_key LIKE ?",
            (role, scope_id, f"{kind}:%"),
        ).fetchall()
        for row in rows:
            try:
                old = json.loads(row["mem_value_json"] or "{}")
            except (TypeError, ValueError):
                old = {}
            old_txt = str(old.get("summary") or "")
            ident_new = directive_identity(kind, clean)
            same_identity = bool(ident_new) and directive_identity(kind, old_txt) == ident_new
            if old_txt and (same_identity or _rough_text_similarity(old_txt, clean) >= 0.80):
                with self.db.write() as conn:
                    conn.execute(
                        "UPDATE assistant_memories SET mem_value_json = ?, updated_at = ? WHERE memory_id = ?",
                        (json.dumps({"summary": clean if len(clean) >= len(old_txt) else old_txt, "score": score}, ensure_ascii=False), now, row["memory_id"]),
                    )
                return True
        with self.db.write() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO assistant_memories(memory_id, role, scope_id, mem_key, mem_value_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    new_id("mem"),
                    role,
                    scope_id,
                    f"{kind}:{clean[:24]}",
                    json.dumps({"summary": clean, "score": score}, ensure_ascii=False),
                    now,
                ),
            )
        return True

    # ==================== 话题账本（每轮问答可检索）、长期主题线程与老板画像 ====================

    def record_chat_episode(
        self,
        *,
        role: str,
        session_id: str,
        question: str,
        answer: str,
    ) -> str | None:
        """每轮对话落一条可检索的情境账本（episode），供以后按关键词翻旧账；超量自动裁剪最旧."""
        q = re.sub(r"\s+", " ", str(question or "")).strip()[:140]
        a = re.sub(r"\s+", " ", str(answer or "")).strip()[:260]
        if len(q) < 2 or not a:
            return None
        now = utc_now_iso()
        eid = new_id("ep")
        self._upsert_raw(
            "shared",
            "chat_episodes",
            eid,
            {"episode_id": eid, "role": role, "session_id": session_id or "", "q": q, "a": a, "at": now},
            searchable_text=f"{q} {a}",
        )
        try:
            extra = self.db.read_conn().execute(
                "SELECT mem_key FROM assistant_memories WHERE role='shared' AND scope_id='chat_episodes' ORDER BY updated_at DESC LIMIT -1 OFFSET ?",
                (self.EPISODE_RETENTION,),
            ).fetchall()
            if extra:
                keys = [str(r["mem_key"]) for r in extra]
                with self.db.write() as conn:
                    conn.executemany(
                        "DELETE FROM assistant_memories WHERE role='shared' AND scope_id='chat_episodes' AND mem_key = ?",
                        [(k,) for k in keys],
                    )
                    conn.executemany(
                        "DELETE FROM fts_agent_memories WHERE scope_id='chat_episodes' AND mem_key = ?",
                        [(k,) for k in keys],
                    )
        except Exception:
            pass
        return eid

    def get_recent_episodes(self, limit: int = 300) -> list[dict[str, Any]]:
        rows = self.db.read_conn().execute(
            "SELECT mem_value_json FROM assistant_memories WHERE role='shared' AND scope_id='chat_episodes' ORDER BY updated_at DESC LIMIT ?",
            (max(1, min(600, int(limit))),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                item = json.loads(r["mem_value_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(item, dict) and item.get("q"):
                out.append(item)
        return out

    def extract_memory_keywords(self, text: str, extra_text: str = "") -> list[str]:
        """从当前问题和最近对话中抽旧账检索词：书名/作者/人物 + 提示词后名词（如“上次聊过的当铺”）."""
        blob = f"{text or ''} {extra_text or ''}"[:1200]
        kws: list[str] = []

        def push(x: str) -> None:
            t = re.sub(r"^[的了是在有过着和与及、，。？?\s]+", "", str(x or "").strip())
            t = t.rstrip("了吗呢吧啊的")
            if len(t) >= 2 and t not in ("什么", "哪个", "这个", "那个", "上次", "之前", "内容", "问题", "东西", "一下", "我们", "老板", "话题") and t not in kws:
                kws.append(t[:24])

        for m in re.finditer(r"《([^》]{1,30})》", blob):
            push(m.group(1))
        # 线索词后面跟的名词（如“聊过当铺的事”“关于萧强”）：切掉助词再收词
        for cue in ("关于", "聊过", "聊到", "聊的", "聊了", "提过", "说的", "那本", "那个", "那部", "记得"):
            idx = blob.find(cue)
            while idx >= 0:
                seg = blob[idx + len(cue) : idx + len(cue) + 12]
                seg = re.sub(r"^[的了过着\s《「『\"“]+", "", seg)
                for piece in re.split(r"[的了过着，。？?！!、；;\s那这还吗呢吧啊]", seg):
                    piece = piece.strip("《》「」『』\"'“”")
                    if 2 <= len(piece) <= 8:
                        push(piece)
                idx = blob.find(cue, idx + 1)
        # 空白/标点分隔的短词（如 “九霄问道 后来呢”）
        for seg in re.split(r"[\s，。？?！!、；;：:]+", blob):
            if 2 <= len(seg) <= 10:
                push(seg)
        try:
            conn = self.db.read_conn()
            for row in conn.execute("SELECT DISTINCT title, author FROM works WHERE deleted_at IS NULL AND title IS NOT NULL").fetchall():
                title = str(row["title"] or "").strip()
                if len(title) >= 2 and title in blob:
                    push(title)
                author = str(row["author"] or "").strip()
                if 2 <= len(author) <= 8 and author in blob:
                    push(author)
            for row in conn.execute("SELECT DISTINCT name FROM entities WHERE name IS NOT NULL AND length(name) BETWEEN 2 AND 8 LIMIT 800").fetchall():
                name = str(row["name"] or "").strip()
                if len(name) >= 2 and name in blob:
                    push(name)
            # 已知长期话题的标题片段出现在问题里也算命中
            for t in self.get_topic_threads(limit=20):
                for seg in re.split(r"[\s·,，、:：/｜|]+", str(t.get("title") or "")):
                    if len(seg) >= 2 and seg in blob:
                        push(seg)
        except Exception:
            pass
        return kws[:8]

    def search_chat_episodes(self, keywords: list[str], *, limit: int = 3, exclude_question: str = "") -> list[dict[str, Any]]:
        """按关键词检索旧对话情境账本：命中词数优先、较新优先；同一问题不重复召回."""
        clean_kws = [str(k).strip() for k in (keywords or []) if len(str(k).strip()) >= 2]
        if not clean_kws:
            return []
        excl = re.sub(r"\s+", " ", str(exclude_question or "")).strip()[:140]
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for ep in self.get_recent_episodes(limit=300):
            q, a = str(ep.get("q") or ""), str(ep.get("a") or "")
            if excl and q == excl:
                continue
            text = f"{q} {a}"
            hits = sum(1 for kw in clean_kws if kw in text)
            if hits > 0:
                scored.append((hits, str(ep.get("at") or ""), ep))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [x[2] for x in scored[: max(1, int(limit))]]

    def get_topic_threads(self, limit: int = 8) -> list[dict[str, Any]]:
        rows = self.db.read_conn().execute(
            "SELECT mem_value_json FROM assistant_memories WHERE role='shared' AND scope_id='topic_threads' ORDER BY updated_at DESC LIMIT ?",
            (max(1, min(40, int(limit))),),
        ).fetchall()
        out = []
        for r in rows:
            try:
                d = json.loads(r["mem_value_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(d, dict) and d.get("title"):
                out.append(d)
        return out

    def upsert_topic_thread(self, title: str, summary: str = "", state: str = "open", evidence: str = "") -> dict[str, Any] | None:
        """做梦深睡期：把反复聊到/未完成的话题并成长期主题线程（同主题累计次数，不靠 FIFO）."""
        clean_t = re.sub(r"\s+", " ", str(title or "")).strip()[:36]
        clean_s = re.sub(r"\s+", " ", str(summary or "")).strip()[:140]
        clean_e = re.sub(r"\s+", " ", str(evidence or "")).strip()[:120]
        if len(clean_t) < 2:
            return None
        st = state if state in ("open", "done") else "open"
        now = utc_now_iso()
        existing = self.get_topic_threads(limit=40)
        target = None
        for t in existing:
            ot = str(t.get("title") or "")
            if ot and (_rough_text_similarity(ot, clean_t) >= 0.62 or ot in clean_t or clean_t in ot):
                target = t
                break
        if target is not None:
            target["count"] = int(target.get("count") or 1) + 1
            if len(clean_s) >= len(str(target.get("summary") or "")) and clean_s:
                target["summary"] = clean_s
            target["state"] = st if st == "open" else str(target.get("state") or "done")
            target["last_at"] = now
            if clean_e:
                ev = list(target.get("evidence") or [])
                if clean_e not in ev:
                    ev.append(clean_e)
                target["evidence"] = ev[-5:]
            payload = target
            mem_key = str(target.get("topic_key") or f"topic_{target.get('topic_id') or new_id('tp')}")
            payload["topic_key"] = mem_key
        else:
            tid = new_id("tp")
            mem_key = f"topic_{tid}"
            payload = {
                "topic_id": tid,
                "topic_key": mem_key,
                "title": clean_t,
                "summary": clean_s,
                "state": st,
                "count": 1,
                "created_at": now,
                "last_at": now,
                "evidence": [clean_e] if clean_e else [],
            }
        self._upsert_raw(
            "shared",
            "topic_threads",
            mem_key,
            payload,
            searchable_text=f"{payload['title']} {payload.get('summary', '')}",
        )
        return payload

    def search_topic_threads(self, keywords: list[str], *, limit: int = 2) -> list[dict[str, Any]]:
        clean_kws = [str(k).strip() for k in (keywords or []) if len(str(k).strip()) >= 2]
        if not clean_kws:
            return []
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for t in self.get_topic_threads(limit=30):
            text = f"{t.get('title', '')} {t.get('summary', '')}"
            hits = sum(1 for kw in clean_kws if kw in text)
            if hits > 0:
                scored.append((hits, str(t.get("last_at") or ""), t))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [x[2] for x in scored[: max(1, int(limit))]]

    def get_user_profile(self) -> dict[str, Any]:
        raw = self._read_raw("shared", "profile", "user_profile") or {}
        prof: dict[str, Any] = {field: [] for field in self.PROFILE_FIELDS}
        if isinstance(raw, dict):
            for field in self.PROFILE_FIELDS:
                items = raw.get(field)
                if isinstance(items, list):
                    prof[field] = [it for it in items if isinstance(it, dict) and str(it.get("text") or "").strip()]
            prof["updated_at"] = str(raw.get("updated_at") or "")
        return prof

    def update_user_profile(self, updates: list[dict[str, Any]]) -> int:
        """做梦深睡期：把提炼出的长期偏好/雷区/沟通习惯/常办事项并入老板画像卡（相似合并，每栏≤6条）."""
        prof = self.get_user_profile()
        changed = 0
        now = utc_now_iso()
        for upd in updates or []:
            if not isinstance(upd, dict):
                continue
            field = str(upd.get("field") or "").strip()
            text = re.sub(r"\s+", " ", str(upd.get("text") or "")).strip()[:56]
            if field not in self.PROFILE_FIELDS or len(text) < 2:
                continue
            try:
                conf = float(upd.get("confidence", 0.6))
            except (TypeError, ValueError):
                conf = 0.6
            if conf < 0.45:
                continue
            items = list(prof.get(field) or [])
            merged = False
            for it in items:
                old = str(it.get("text") or "")
                if old and (_rough_text_similarity(old, text) >= 0.68 or old in text or text in old):
                    it["text"] = text if len(text) >= len(old) else old
                    it["count"] = int(it.get("count") or 1) + 1
                    it["updated_at"] = now
                    merged = True
                    break
            if not merged:
                items.append({"text": text, "count": 1, "updated_at": now})
            prof[field] = items[-6:]
            changed += 1
        if changed:
            prof["updated_at"] = now
            search_txt = " ".join(str(it.get("text") or "") for field in self.PROFILE_FIELDS for it in prof.get(field) or [])
            self._upsert_raw("shared", "profile", "user_profile", prof, searchable_text=search_txt)
            md = ["# 老板画像卡（做梦提炼，长期有效）", ""]
            labels = {"tastes": "偏好/口味", "taboos": "雷区/避讳", "communication": "沟通习惯", "recurring_requests": "常办事项"}
            for field in self.PROFILE_FIELDS:
                its = prof.get(field) or []
                if its:
                    md.append(f"- **{labels[field]}**：" + "；".join(f"{it.get('text')}（×{it.get('count', 1)}）" for it in its))
            self._mirror_md("老板画像.md", "\n".join(md) + "\n")
        return changed

    def render_profile_card(self, max_chars: int = 170) -> str:
        prof = self.get_user_profile()
        labels = {"tastes": "偏好", "taboos": "雷区", "communication": "沟通", "recurring_requests": "常办"}
        parts = []
        for field in self.PROFILE_FIELDS:
            its = prof.get(field) or []
            if its:
                parts.append(labels[field] + "：" + "、".join(str(it.get("text") or "")[:28] for it in its[:3]))
        if not parts:
            return ""
        return ("【老板画像】" + "；".join(parts))[:max_chars]

    def assemble_scoped_memory_context(
        self,
        *,
        role: str = "librarian",
        work_id: str | None = None,
        series_id: str | None = None,
        clue_keywords: list[str] | None = None,
        query_text: str | None = None,
        history_text: str | None = None,
    ) -> str:
        """按需组装记忆：总规矩/画像/案例/最近聊过/旧账召回/长期主题在前保底，书系书卡其次."""
        blocks: list[str] = []
        policy = self.get_boss_policy()
        blocks.append(policy.render_compact_card(max_chars=360))

        if role != "companion":
            prof_txt = self.render_profile_card(max_chars=170)
            if prof_txt:
                blocks.append(prof_txt)

        cases = self.get_recent_decision_cases(limit=4)
        if cases:
            case_lines = ["【老板历史裁决案例】"]
            for case in cases[:4]:
                verdict = "批准" if case.get("approved") else "驳回"
                note = case.get("feedback") or "按当次证据裁决"
                case_lines.append(f"- {verdict}「{str(case.get('title') or '')[:42]}」：{note[:80]}")
            blocks.append("\n".join(case_lines)[:240])

        # 最近聊过（约 150 字）：放在书系书卡之前，避免被长卡挤掉
        if role != "companion":
            digest_items = self.get_chat_digest(limit=3)
            if digest_items:
                blocks.append(("【最近与老板聊过】" + "；".join(x[:50] for x in digest_items))[:160])

        # 按当前问题翻旧账：抽书名/作者/人物/线索词 → 召回旧对话情境与长期主题
        kws = list(clue_keywords or [])
        if not kws and (query_text or history_text):
            kws = self.extract_memory_keywords(query_text or "", history_text or "")
        if role != "companion" and kws:
            eps = self.search_chat_episodes(kws, limit=3, exclude_question=query_text or "")
            if eps:
                lines = ["【与当前问题相关的旧对话】"]
                for ep in eps:
                    at = str(ep.get("at") or "")[5:10]
                    lines.append(f"- [{at}] 老板问：{str(ep.get('q') or '')[:58]}｜答：{str(ep.get('a') or '')[:44]}")
                blocks.append("\n".join(lines)[:300])
            topics = self.search_topic_threads(kws, limit=2)
            if topics:
                tlines = ["【相关长期话题】"]
                for t in topics:
                    tlines.append(f"- {str(t.get('title') or '')[:26]}（聊过{int(t.get('count') or 1)}次/{t.get('state', 'open')}）：{str(t.get('summary') or '')[:50]}")
                blocks.append("\n".join(tlines)[:190])

        resolved_sid = series_id
        if work_id and not resolved_sid:
            w_row = self.db.read_conn().execute("SELECT series_id FROM works WHERE work_id = ?", (work_id,)).fetchone()
            if w_row:
                resolved_sid = w_row["series_id"]

        if resolved_sid:
            fam = self.get_series_memory(resolved_sid)
            blocks.append(fam.render_compact_card(max_chars=360))
        elif clue_keywords:
            matched_fams = self.search_related_families(clue_keywords, limit=2)
            for mf in matched_fams:
                blocks.append(mf.render_compact_card(max_chars=200))

        if work_id:
            wcard = self.get_work_card(work_id)
            blocks.append(wcard.render_compact_card(max_chars=340))

        pad = self.get_scratchpad(role)
        if pad.handoff_memo or pad.current_hypothesis:
            memo = f"【本班手札】上次进度：{pad.current_hypothesis or pad.handoff_memo}"[:150]
            blocks.append(memo)

        combined = "\n\n".join(b for b in blocks if b.strip())
        return combined[: self.PROMPT_BUDGET_CHARS]
