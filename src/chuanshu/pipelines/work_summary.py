"""S5 书简介流水线：基于已确认/可用的分段脉络总结全书简介，写入 work_summaries.

契约（架构文档 §5.4 / §12.2）：
- 只吃分段脉络（recap_title + recap_markdown），不重新读全文；
- 与依据的脉络摘要哈希绑定（based_on_recap_digest），脉络变化才重算；
- 模型由 purpose `book_summary_from_recaps` 路由（配置里指向 gemma12b）。
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any

from ..ids import sha256_text
from ..llm.driver import LocalLLMDriver
from ..llm.gateway import strip_thinking_blocks
from ..paths import config_dir
from ..storage.db import Db, utc_now_iso
from ..system.doctor import load_effective_prompt

SUMMARY_SYSTEM_FALLBACK = (
    "你是中文小说典藏馆的简介编辑。只根据给定的分段故事脉络，写一段 180～260 字的全书简介："
    "交代主角、核心处境、主线冲突与故事气质，不剧透关键反转，不编造脉络中没有的情节，"
    "不使用列表或小标题，直接输出正文，不输出思考过程。"
)


class WorkSummaryPipeline:
    def __init__(self, db: Db, llm: LocalLLMDriver, root_dir: pathlib.Path | str | None = None) -> None:
        self.db = db
        self.llm = llm
        self.root_dir = pathlib.Path(root_dir) if root_dir else getattr(llm, "root_dir", None)

    def _system_prompt(self) -> str:
        if self.root_dir is None:
            return SUMMARY_SYSTEM_FALLBACK
        try:
            return load_effective_prompt(config_dir(self.root_dir), "book_summary_from_recaps", SUMMARY_SYSTEM_FALLBACK)
        except Exception:
            return SUMMARY_SYSTEM_FALLBACK

    def generate_book_summary(self, work_id: str, edition_id: str | None = None) -> dict[str, Any]:
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (work_id,)).fetchone()
        if not w:
            return {"skipped": "work_not_found"}
        ed_id = edition_id or w["active_edition_id"]
        if not ed_id:
            return {"skipped": "no_edition"}

        pending = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state IN ('pending','running','stale','failed')",
                (ed_id,),
            ).fetchone()["c"]
            or 0
        )
        # 增量策略：只要已有已确认脉络片就先产出书简介，后续更多片确认后按摘要哈希自动重算；
        # 不再等到整本 235 片 recap 全部完成才生成（长耗时下长期缺位）。
        rows = conn.execute(
            """SELECT chunk_idx, recap_title, recap_markdown
               FROM chunks
               WHERE edition_id = ? AND recap_state IN ('approved','draft_ready')
                 AND COALESCE(recap_markdown, '') != ''
               ORDER BY chunk_idx ASC""",
            (ed_id,),
        ).fetchall()
        if not rows:
            if pending > 0:
                return {"skipped": "recap_incomplete", "pending_chunks": pending}
            return {"skipped": "no_recap"}
        if pending > 0:
            # 尚有未完成分片时只使用已确认（approved）的脉络，避免把未经确认的草稿写进简介。
            rows = conn.execute(
                """SELECT chunk_idx, recap_title, recap_markdown
                   FROM chunks
                   WHERE edition_id = ? AND recap_state = 'approved'
                     AND COALESCE(recap_markdown, '') != ''
                   ORDER BY chunk_idx ASC""",
                (ed_id,),
            ).fetchall()
            if not rows:
                return {"skipped": "recap_incomplete", "pending_chunks": pending}

        pieces: list[str] = []
        budget = 7000
        used = 0
        for r in rows:
            head = f"第{r['chunk_idx'] + 1}片《{r['recap_title'] or '未命名'}》"
            md = re.sub(r"\[[a-z0-9_:-]+\]", "", str(r["recap_markdown"] or "")).strip()
            seg = f"{head}\n{md}"
            if used + len(seg) > budget:
                remain = max(0, budget - used)
                if remain > 120:
                    pieces.append(seg[:remain])
                break
            pieces.append(seg)
            used += len(seg)
        recap_digest = sha256_text("\n".join(pieces))
        based_digest = sha256_text(f"{ed_id}|{len(rows)}|{recap_digest}")

        existing = conn.execute(
            "SELECT summary_id, content, based_on_recap_digest, status FROM work_summaries WHERE work_id = ? AND summary_type = 'book_intro' ORDER BY created_at DESC LIMIT 1",
            (work_id,),
        ).fetchone()
        if existing and existing["based_on_recap_digest"] == based_digest and existing["status"] in ("ready", "approved"):
            return {"summary_id": existing["summary_id"], "cached": True, "content": existing["content"]}

        title = str(w["title"] or "")
        author = str(w["author"] or "")
        recaps_text = "\n\n".join(pieces)

        def fallback_summary() -> str:
            first_titles = "、".join(str(r["recap_title"] or "").strip() for r in rows[:3] if str(r["recap_title"] or "").strip())
            lead = f"《{title}》" + (f"（{author}著）" if author else "")
            body_hint = re.sub(r"^[#\s>*]+", "", str(rows[0]["recap_markdown"] or ""))
            body_hint = re.sub(r"\[[a-z0-9_:-]+\]", "", body_hint)
            body_hint = re.sub(r"\s+", "", body_hint)[:120]
            tail = f"故事围绕{first_titles}展开" if first_titles else "故事主线层层推进"
            return f"{lead}：{body_hint}。{tail}，在时代与处境的挤压中，人物不断作出抉择并承担后果。"

        scope_note = (
            f"（当前仅依据前 {len(rows)} 片已确认脉络，后续脉络确认后会继续补全，不要臆测未提供部分的结局）"
            if pending > 0
            else ""
        )
        user_msg = (
            f"书名：《{title}》\n作者：{author or '佚名'}\n分段故事脉络如下{scope_note}：\n\n{recaps_text}\n\n"
            "请据此写一段 180～260 字的全书简介，只输出简介正文。"
        )
        raw, meta = self.llm.generate_text(
            messages=[
                {"role": "system", "content": self._system_prompt()},
                {"role": "user", "content": user_msg},
            ],
            purpose="book_summary_from_recaps",
            target=f"《{title}》书简介",
            temperature=0.25,
            max_tokens=600,
            fallback_fn=fallback_summary,
        )
        content = strip_thinking_blocks(raw or "").strip()
        content = re.sub(r"^(?:简介|书简介|内容简介)\s*[:：]\s*", "", content).strip()
        if len(content) < 40:
            content = fallback_summary()
        if len(content) > 420:
            content = content[:420].rstrip("，。；、,") + "……"

        now = utc_now_iso()
        summary_id = "sum_" + sha256_text(f"{work_id}|book_intro|{based_digest}")[:16]
        model_name = str(
            meta.get("route_model") or meta.get("model") or getattr(self.llm, "active_model", "") or ""
        )
        with self.db.write() as wconn:
            wconn.execute(
                """INSERT OR REPLACE INTO work_summaries
                   (summary_id, work_id, edition_id, summary_type, content, based_on_recap_digest, model, status, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (summary_id, work_id, ed_id, "book_intro", content, based_digest, model_name, "ready", now),
            )
        return {
            "summary_id": summary_id,
            "cached": False,
            "content": content,
            "model": model_name,
            "based_on_recap_digest": based_digest,
            "chunks_used": len(rows),
            "partial": pending > 0,
            "pending_chunks": pending,
        }

    def generate_synopsis_digest(self, work_id: str, edition_id: str | None = None) -> dict[str, Any]:
        """产物4 金字塔顶层：gemma12b 用各段摘要合成约 800 字全书总纲 + 核心看点/雷点速览 → works.synopsis_digest."""
        conn = self.db.read_conn()
        w = conn.execute("SELECT * FROM works WHERE work_id = ? AND deleted_at IS NULL", (work_id,)).fetchone()
        if not w:
            return {"skipped": "work_not_found"}
        ed_id = edition_id or w["active_edition_id"]
        if not ed_id:
            return {"skipped": "no_edition"}
        if ed_id != w["active_edition_id"]:
            return {"skipped": "edition_changed"}
        rows = conn.execute(
            """SELECT chunk_idx, recap_title, recap_markdown FROM chunks
               WHERE edition_id = ? AND recap_state = 'approved'
                 AND COALESCE(recap_markdown,'') != ''
               ORDER BY chunk_idx ASC""",
            (ed_id,),
        ).fetchall()
        if not rows:
            return {"skipped": "no_recap"}
        pending = int(conn.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state NOT IN ('approved')",
            (ed_id,),
        ).fetchone()["c"] or 0)
        based = sha256_text(json.dumps([ed_id, [tuple(r) for r in rows]], ensure_ascii=False))
        try:
            existing = json.loads(w["synopsis_digest"] or "{}")
        except ValueError:
            existing = {}
        if (isinstance(existing, dict) and existing.get("based_on_digest") == based
                and not existing.get("partial") and not existing.get("used_fallback")):
            return {"work_id": work_id, "synopsis_digest": existing, "skipped": "already_current"}
        # 给开头、中段和结尾都留空间，长书不能只截取前几片。
        selected = rows
        if len(rows) > 100:
            selected = [rows[i * (len(rows) - 1) // 99] for i in range(100)]
        chars_per_piece = 11800 // len(selected)
        pieces = [
            (f"第{r['chunk_idx'] + 1}片《{r['recap_title'] or ''}》\n"
             + re.sub(r"\[[a-z0-9_:-]+\]", "", str(r["recap_markdown"] or "")).strip())[:chars_per_piece]
            for r in selected
        ]

        def fallback_payload() -> dict[str, Any]:
            joined = " ".join(re.sub(r"\s+", "", re.sub(r"\[[a-z0-9_:-]+\]", "", str(r["recap_markdown"] or ""))) for r in rows[:6])
            syn = joined[:780]
            return {
                "synopsis": syn,
                "highlights": [str(r["recap_title"] or "").strip() for r in rows[:3] if str(r["recap_title"] or "").strip()],
                "pitfalls": [],
            }

        system_prompt = (
            "你是中文小说典藏馆的总纲编辑。只根据给定的分段故事脉络，合成一份约 800 字的全书总纲，"
            "并给出 2~5 条核心看点（highlights）与 0~3 条阅读雷点（pitfalls，如烂尾/注水/虐主等，需有依据）。"
            '只输出 JSON：{"synopsis":"约800字总纲","highlights":["..."],"pitfalls":["..."]}，不编造未提供的情节。'
        )
        user_msg = (
            f"书名：《{w['title']}》\n作者：{w['author'] or '佚名'}\n分段脉络：\n\n" + "\n\n".join(pieces)[:12000]
        )
        raw, meta = self.llm.generate_text(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_msg},
            ],
            purpose="synopsis_digest",
            target=f"《{w['title']}》全书总纲",
            temperature=0.25,
            max_tokens=1600,
            fallback_fn=lambda: json.dumps(fallback_payload(), ensure_ascii=False),
        )
        payload = fallback_payload()
        used_fallback = True
        try:
            from ..llm.gateway import salvage_json, strip_thinking_blocks

            parsed = salvage_json(strip_thinking_blocks(raw or ""))
            if isinstance(parsed, dict) and str(parsed.get("synopsis") or "").strip():
                payload = {
                    "synopsis": str(parsed.get("synopsis") or "").strip()[:1000],
                    "highlights": [str(x).strip() for x in (parsed.get("highlights") or []) if str(x).strip()][:6],
                    "pitfalls": [str(x).strip() for x in (parsed.get("pitfalls") or []) if str(x).strip()][:4],
                }
                used_fallback = meta.get("mode") == "fallback"
        except (ValueError, TypeError, SyntaxError):
            pass
        model_name = str(meta.get("model") or getattr(self.llm, "active_model", "") or "")
        payload.update(
            {
                "based_on_digest": based,
                "chunks_used": len(selected),
                "approved_chunks": len(rows),
                "used_fallback": used_fallback,
                "partial": pending > 0,
                "model": model_name,
                "generated_at": utc_now_iso(),
            }
        )
        with self.db.write() as wconn:
            wconn.execute(
                "UPDATE works SET synopsis_digest = ?, updated_at = ? WHERE work_id = ? AND active_edition_id = ?",
                (json.dumps(payload, ensure_ascii=False), utc_now_iso(), work_id, ed_id),
            )
        return {"work_id": work_id, "synopsis_digest": payload, "model": model_name,
                "chunks_used": len(selected), "used_fallback": used_fallback}

    def latest_summary(self, work_id: str) -> dict[str, Any] | None:
        row = self.db.read_conn().execute(
            "SELECT * FROM work_summaries WHERE work_id = ? AND summary_type = 'book_intro' ORDER BY created_at DESC LIMIT 1",
            (work_id,),
        ).fetchone()
        return dict(row) if row else None
