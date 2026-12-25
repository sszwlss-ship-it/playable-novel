"""万书级高性能探针工具箱、馆员动态多步追问查案探针、老板叮嘱执行器、经验涌现挖掘器与五大路障诊断引擎.

穿书 2.6 新增核心探针（供馆员遇疑点动态多追问 1~2 步 + 对话实时查库干活）：
1. `probe_middle_chapters(work_id, peer_work_id)`：中盘（35% / 70% 深度）抽样与 4-gram 重合率比对，
   一眼识破「换头加假序言的盗版书」与「第一章相同但中盘分叉的同开局 IF 魔改线」；
2. `probe_character_overlap(work_id, peer_work_id)`：提取两书核心人物/专名共现谱与原句引文 ID，识别化名外传或同名撞车；
3. `probe_family_fts(clue_keywords)`：跨全库检索家族户口本、人物表与引文索引；
4. `search_library_for_chat(...)` & `apply_boss_logline_warnings(...)`：让大模型在聊天与巡检时真正落地老板立下的书架规矩与简介预警！
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import pathlib
import re
from typing import Any

from ..storage.blobs import BlobStore
from ..storage.db import Db
from ..storage.extensions import ExtensionManager
from ..system.doctor import run_doctor
from ..text.sketch import clean_filename_to_title_author, normalize_series_root_title, oph_similarity
from ..text.tag_sniffer import sanitize_and_repair_tags
from .memory_store import HierarchicalMemoryStore
from .schemas import BossPolicyMemory, BottleneckFeedbackItem, EmergentSchemeItem
from .structured_llm import extract_cjk_search_tokens

EMPTY_PAIR_BYTES = b"\xff\xff\xff\xff\xff\xff\xff\xff"

CN_DIGIT_MAP = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
CN_UNIT_MAP = {"十": 10, "百": 100, "千": 1000, "万": 10000}

CHAPTER_NO_RE = re.compile(
    r"^\s*(?:第[零〇一二两三四五六七八九十百千万0-9]+\s*[卷集部篇][^\n]{0,16}\s+)?"
    r"(?:第\s*([零〇一二两三四五六七八九十百千万0-9]{1,9})\s*[章回节话]"
    r"|Chapter\s+(\d{1,5})"
    r"|[【\[（(]\s*(\d{1,4})\s*[】\]）)]"
    r"|(\d{1,4})\s*[.、．])",
    re.IGNORECASE,
)

COMMON_NON_NAMES = {
    "第一章", "第二章", "第三章", "第四章", "第五章", "不知道", "所有人", "下一刻",
    "这个时候", "就在这时", "不由得", "深吸一口", "点了点头", "微微一笑", "怎么可能",
}


def parse_cn_or_int(token: str) -> int | None:
    s = (token or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total = 0
    section = 0
    num = 0
    saw_any = False
    for ch in s:
        if ch in CN_DIGIT_MAP:
            num = CN_DIGIT_MAP[ch]
            saw_any = True
        elif ch in CN_UNIT_MAP:
            unit = CN_UNIT_MAP[ch]
            saw_any = True
            if unit == 10000:
                section = (section + (num or 1)) * unit
                total += section
                section = 0
            else:
                section += (num if num > 0 else 1) * unit
            num = 0
        else:
            return None
    val = total + section + num
    return val if saw_any and val > 0 else None


def extract_chapter_seq_no(chapter_title: str) -> int | None:
    m = CHAPTER_NO_RE.match(chapter_title or "")
    if not m:
        return None
    tok = m.group(1) or m.group(2) or m.group(3) or m.group(4) or ""
    return parse_cn_or_int(tok)


def _cjk_4gram_jaccard(text_a: str, text_b: str) -> float:
    ca = re.sub(r"\s+|[^\u4e00-\u9fffA-Za-z0-9]", "", text_a or "")
    cb = re.sub(r"\s+|[^\u4e00-\u9fffA-Za-z0-9]", "", text_b or "")
    if len(ca) < 8 or len(cb) < 8:
        return 0.0
    ga = {ca[i : i + 4] for i in range(0, min(len(ca) - 3, 2400), 2)}
    gb = {cb[i : i + 4] for i in range(0, min(len(cb) - 3, 2400), 2)}
    if not ga or not gb:
        return 0.0
    return round(len(ga & gb) / max(1, min(len(ga), len(gb))), 3)


class LibraryInspectorProbes:
    """万书级 O(N) 高速扫描、馆员动态多步查案探针与老板规矩执行工具箱."""

    def __init__(
        self,
        db: Db,
        exts: ExtensionManager,
        memory: HierarchicalMemoryStore,
        blobs: BlobStore | None = None,
        root_dir: pathlib.Path | None = None,
    ) -> None:
        self.db = db
        self.exts = exts
        self.memory = memory
        self.blobs = blobs
        self.root_dir = root_dir

    # ==================== 1. 万书 LSH 分桶 OPH 查重 ====================

    @staticmethod
    def find_oph_duplicate_candidates_lsh(
        works: list[dict[str, Any]],
        min_sim: float = 0.35,
        max_pairs: int = 60,
    ) -> list[dict[str, Any]]:
        indexed: list[dict[str, Any]] = [
            w for w in works if w.get("oph_sketch") and len(w["oph_sketch"]) == 512 and w.get("edition_id")
        ]
        if len(indexed) < 2:
            return []

        pair_buckets: dict[tuple[int, bytes], list[int]] = defaultdict(list)
        for pos, w in enumerate(indexed):
            sk: bytes = w["oph_sketch"]
            for band_idx in range(64):
                off = band_idx * 8
                sl = sk[off : off + 8]
                if sl != EMPTY_PAIR_BYTES:
                    pair_buckets[(band_idx, sl)].append(pos)

        hit_counter: Counter[tuple[int, int]] = Counter()
        for members in pair_buckets.values():
            if len(members) < 2 or len(members) > 80:
                continue
            for i in range(len(members)):
                u = members[i]
                for j in range(i + 1, len(members)):
                    v = members[j]
                    pair = (u, v) if u < v else (v, u)
                    hit_counter[pair] += 1

        results: list[dict[str, Any]] = []
        seen_wids: set[tuple[str, str]] = set()

        by_root: dict[str, list[int]] = defaultdict(list)
        for pos, w in enumerate(indexed):
            rk = normalize_series_root_title(w.get("title") or "").split("：", 1)[0].split(":", 1)[0].strip()
            if len(rk) >= 2:
                by_root[rk].append(pos)
        for group in by_root.values():
            if 2 <= len(group) <= 15:
                for i in range(len(group)):
                    for j in range(i + 1, len(group)):
                        u, v = (group[i], group[j]) if group[i] < group[j] else (group[j], group[i])
                        hit_counter[(u, v)] += 2

        for (u, v), _ in hit_counter.most_common(max_pairs * 4):
            if len(results) >= max_pairs:
                break
            wa, wb = indexed[u], indexed[v]
            if wa["work_id"] == wb["work_id"]:
                continue
            sim = oph_similarity(wa["oph_sketch"], wb["oph_sketch"])
            if sim < min_sim:
                continue
            def _anchor_rank(item: dict[str, Any]) -> tuple[int, int, int]:
                t_raw = (item.get("title") or "").strip()
                rk_t = normalize_series_root_title(t_raw)
                is_pure_root = 1 if (t_raw == rk_t and not re.search(r"[:：]|同人|番外|外传|续|IF", t_raw)) else 0
                return (is_pure_root, int(item.get("chapter_count") or 0), int(item.get("char_count") or 0))

            target_m, src_m = (wa, wb) if _anchor_rank(wa) >= _anchor_rank(wb) else (wb, wa)
            key = (target_m["work_id"], src_m["work_id"])
            if key in seen_wids:
                continue
            seen_wids.add(key)

            t_chars = max(1, int(target_m.get("char_count") or 1))
            s_chars = int(src_m.get("char_count") or 0)
            is_strict_green_subset = (
                (target_m.get("clean_sha256") and target_m.get("clean_sha256") == src_m.get("clean_sha256"))
                or (
                    sim >= 0.88
                    and s_chars <= t_chars
                    and normalize_series_root_title(target_m["title"]) == normalize_series_root_title(src_m["title"])
                )
            )
            results.append(
                {
                    "target_work_id": target_m["work_id"],
                    "target_title": target_m["title"],
                    "target_edition_id": target_m["edition_id"],
                    "target_chars": t_chars,
                    "source_work_id": src_m["work_id"],
                    "source_title": src_m["title"],
                    "source_edition_id": src_m["edition_id"],
                    "source_chars": s_chars,
                    "similarity": sim,
                    "risk_tier": "green_auto" if is_strict_green_subset else ("yellow_batch" if sim >= 0.72 else "red_gray_zone"),
                }
            )
        return results

    # ==================== 2. 章节序号连续性与断层扫描 ====================

    def scan_chapter_continuity(self, edition_id: str) -> dict[str, Any]:
        rows = self.db.read_conn().execute(
            "SELECT chapter_idx, chapter_title, char_count FROM chapters WHERE edition_id = ? ORDER BY chapter_idx ASC",
            (edition_id,),
        ).fetchall()
        if not rows:
            return {"healthy": False, "reason": "尚未切出任何章节", "missing_ranges": [], "used_fallback_sections": False}

        gaps: list[str] = []
        stub_chapters: list[str] = []
        fallback_sec_hits = 0
        prev_no: int | None = None

        for r in rows:
            title = (r["chapter_title"] or "").strip()
            c_len = int(r["char_count"] or 0)
            if re.fullmatch(r"第\s*\d+\s*节", title):
                fallback_sec_hits += 1
            if c_len < 90 and not re.search(r"序|楔子|引子|后记|尾声|假条|完结感言", title):
                stub_chapters.append(title[:24])

            seq = extract_chapter_seq_no(title)
            if seq is not None:
                if prev_no is not None and seq > prev_no + 1 and (seq - prev_no) <= 80:
                    miss_start = prev_no + 1
                    miss_end = seq - 1
                    rng = f"第{miss_start}章" if miss_start == miss_end else f"第{miss_start}～{miss_end}章"
                    gaps.append(rng)
                prev_no = seq

        used_fallback = fallback_sec_hits >= max(3, int(len(rows) * 0.8))
        healthy = (not gaps) and (not stub_chapters) and (not used_fallback)
        reasons: list[str] = []
        if gaps:
            reasons.append(f"目录跳号疑似缺失 {'、'.join(gaps[:3])}")
        if stub_chapters:
            reasons.append(f"含 {len(stub_chapters)} 处不足90字空壳短章")
        if used_fallback:
            reasons.append("未命中标准章名，当前按8000字虚拟分节")

        return {
            "healthy": healthy,
            "chapter_count": len(rows),
            "missing_ranges": gaps[:8],
            "stub_count": len(stub_chapters),
            "used_fallback_sections": used_fallback,
            "reason": "；".join(reasons) if reasons else "章节连续完整",
        }

    # ==================== 3. 同书人物异名分身发现探针 ====================

    def discover_alias_merge_candidates(self, work_id: str) -> list[dict[str, Any]]:
        conn = self.db.read_conn()
        chars = conn.execute(
            """SELECT entity_id, name, aliases_json, role_tier, first_chunk_idx, brief, source_layer
               FROM entities
               WHERE work_id = ? AND entity_type = 'character'
               ORDER BY (CASE role_tier WHEN 'protagonist' THEN 0 WHEN 'core' THEN 1 ELSE 2 END), first_chunk_idx ASC""",
            (work_id,),
        ).fetchall()
        if len(chars) < 2:
            return []

        honorific_suffixes = ("师兄", "师姐", "师叔", "师尊", "真人", "老祖", "道人", "长老", "公子", "先生", "前辈", "仙子", "神君")
        candidates: list[dict[str, Any]] = []
        used_ids: set[str] = set()

        for i in range(len(chars)):
            base = chars[i]
            b_id = base["entity_id"]
            b_name = (base["name"] or "").strip()
            if len(b_name) < 2 or b_id in used_ids:
                continue
            existing_aliases = set(json.loads(base["aliases_json"] or "[]"))

            for j in range(i + 1, len(chars)):
                other = chars[j]
                o_id = other["entity_id"]
                o_name = (other["name"] or "").strip()
                if o_id in used_ids or not o_name or o_name in existing_aliases:
                    continue

                matched_reason = ""
                for suf in honorific_suffixes:
                    if o_name.endswith(suf):
                        stem = o_name[: -len(suf)]
                        if stem and (b_name.startswith(stem) or b_name.endswith(stem)):
                            matched_reason = f"称谓词根吻合（「{b_name}」与尊称「{o_name}」）"
                            break

                if not matched_reason and ("·" in b_name or len(b_name) >= 3) and len(o_name) >= 2:
                    if o_name in b_name.split("·") or (len(b_name) >= 4 and b_name.startswith(o_name)):
                        matched_reason = f"译名/长名简称吻合（「{b_name}」与「{o_name}」）"

                if not matched_reason:
                    continue

                w_row = conn.execute("SELECT active_edition_id FROM works WHERE work_id = ?", (work_id,)).fetchone()
                q_ev: list[str] = []
                if w_row and w_row["active_edition_id"]:
                    q_rows = conn.execute(
                        """SELECT quote_id FROM quotes
                           WHERE edition_id = ? AND verbatim_text LIKE ?
                           LIMIT 2""",
                        (w_row["active_edition_id"], f"%{o_name}%"),
                    ).fetchall()
                    q_ev = [q["quote_id"] for q in q_rows]

                used_ids.add(o_id)
                merged_aliases = sorted(existing_aliases | {o_name})
                candidates.append(
                    {
                        "work_id": work_id,
                        "canonical_entity_id": b_id,
                        "canonical_name": b_name,
                        "duplicate_entity_id": o_id,
                        "duplicate_name": o_name,
                        "merged_aliases": merged_aliases,
                        "reason": matched_reason,
                        "quote_ids": q_ev,
                    }
                )
        return candidates

    # ==================== 4. 馆员当班只读查案工具（首尾取证 + 新增 3 大动态追问探针） ====================

    def _read_work_full_text(self, work_id: str) -> tuple[dict[str, Any] | None, str]:
        conn = self.db.read_conn()
        w = conn.execute(
            """SELECT w.work_id, w.title, w.author, w.work_kind, w.continuity_lane, w.series_id, w.logline,
                      e.edition_id, e.clean_sha256, e.raw_sha256, e.char_count, e.chapter_count
               FROM works w LEFT JOIN editions e ON e.edition_id = w.active_edition_id
               WHERE w.work_id = ?""",
            (work_id,),
        ).fetchone()
        if not w:
            return None, ""
        full_txt = ""
        sha = w["clean_sha256"] or w["raw_sha256"]
        if sha and self.blobs is not None:
            try:
                full_txt = self.blobs.read_text(sha)
            except Exception:
                full_txt = ""
        return dict(w), full_txt

    def peek_work_head_tail_evidence(self, work_id: str) -> dict[str, Any]:
        w, full = self._read_work_full_text(work_id)
        if not w:
            return {}
        conn = self.db.read_conn()
        ed_id = w["edition_id"] or ""
        first_chaps = [
            r["chapter_title"]
            for r in conn.execute(
                "SELECT chapter_title FROM chapters WHERE edition_id = ? ORDER BY chapter_idx ASC LIMIT 4",
                (ed_id,),
            ).fetchall()
        ]
        last_chaps = [
            r["chapter_title"]
            for r in conn.execute(
                "SELECT chapter_title FROM chapters WHERE edition_id = ? ORDER BY chapter_idx DESC LIMIT 3",
                (ed_id,),
            ).fetchall()
        ]
        head_txt = full[:1100] if full else ""
        tail_txt = full[-700:] if len(full) > 1100 else ""
        quotes = [
            {"quote_id": r["quote_id"], "chunk_idx": r["chunk_idx"], "text": r["verbatim_text"][:90]}
            for r in conn.execute(
                "SELECT quote_id, chunk_idx, verbatim_text FROM quotes WHERE edition_id = ? ORDER BY chunk_idx ASC LIMIT 4",
                (ed_id,),
            ).fetchall()
        ]
        approved_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE edition_id = ? AND recap_state = 'approved'",
            (ed_id,),
        ).fetchone()["c"]
        return {
            "work_id": w["work_id"],
            "title": w["title"],
            "author": w["author"],
            "char_count": int(w["char_count"] or 0),
            "chapter_count": int(w["chapter_count"] or 0),
            "approved_chunks": int(approved_cnt or 0),
            "first_chapters": first_chaps,
            "last_chapters": list(reversed(last_chaps)),
            "head_excerpt": head_txt,
            "tail_excerpt": tail_txt,
            "sample_quotes": quotes,
        }

    def probe_middle_chapters(self, work_id: str, peer_work_id: str = "") -> dict[str, Any]:
        """动态追问探针 1：抽检两书中盘（35% 与 70% 位置）章节标题与正文 4-gram 重合率.

        专门破解：
        - 换头盗版（开头塞了 1000 字假序言导致首段不同，但中盘重合率 > 80%）；
        - 同开局 IF 魔改同人（第一章照搬原著开局导致首段高度相似，但中盘分叉重合率 < 20%）。
        """
        wa, txt_a = self._read_work_full_text(work_id)
        wb, txt_b = self._read_work_full_text(peer_work_id) if peer_work_id else (None, "")
        if not wa:
            return {"error": "未找到候选书"}

        def _slice_mid(full: str) -> tuple[str, str]:
            if not full:
                return "", ""
            n = len(full)
            p35 = int(n * 0.35)
            p70 = int(n * 0.70)
            return full[p35 : p35 + 900], full[p70 : p70 + 900]

        mid35_a, mid70_a = _slice_mid(txt_a)
        mid35_b, mid70_b = _slice_mid(txt_b)
        head_overlap = _cjk_4gram_jaccard(txt_a[:1000], txt_b[:1000]) if txt_b else 0.0
        # 交叉比较中盘两个采样窗口与全文子串包含度，容忍一长一短节选位移
        mid_overlap = 0.0
        if txt_b and mid35_a:
            direct_mid = max(_cjk_4gram_jaccard(mid35_a, mid35_b), _cjk_4gram_jaccard(mid70_a, mid70_b))
            cross_contain = _cjk_4gram_jaccard(mid35_a, txt_b)
            mid_overlap = round(max(direct_mid, cross_contain), 3)

        conn = self.db.read_conn()
        mid_chaps_a = [
            r["chapter_title"]
            for r in conn.execute(
                "SELECT chapter_title FROM chapters WHERE edition_id = ? ORDER BY chapter_idx ASC LIMIT 4 OFFSET 2",
                (wa.get("edition_id") or "",),
            ).fetchall()
        ]
        mid_chaps_b = (
            [
                r["chapter_title"]
                for r in conn.execute(
                    "SELECT chapter_title FROM chapters WHERE edition_id = ? ORDER BY chapter_idx ASC LIMIT 4 OFFSET 2",
                    (wb.get("edition_id") or "",),
                ).fetchall()
            ]
            if wb
            else []
        )

        pattern_diagnosis = "normal"
        if head_overlap >= 0.55 and mid_overlap < 0.22:
            pattern_diagnosis = "same_opening_mid_divergence_if_rewrite"
        elif head_overlap < 0.30 and mid_overlap >= 0.68:
            pattern_diagnosis = "fake_prologue_pirate_duplicate"
        elif mid_overlap >= 0.68:
            pattern_diagnosis = "high_middle_body_match"

        return {
            "probe": "probe_middle_chapters",
            "head_4gram_overlap": head_overlap,
            "middle_4gram_overlap": mid_overlap,
            "pattern_diagnosis": pattern_diagnosis,
            "src_mid_chapters": mid_chaps_a,
            "dst_mid_chapters": mid_chaps_b,
            "src_mid_excerpt": mid35_a[:280],
            "dst_mid_excerpt": mid35_b[:280],
        }

    def probe_character_overlap(self, work_id: str, peer_work_id: str = "") -> dict[str, Any]:
        """动态追问探针 2：提取两书已建档角色与高频专名锚点共现度及原句 quote_id."""
        conn = self.db.read_conn()
        wa, txt_a = self._read_work_full_text(work_id)
        wb, txt_b = self._read_work_full_text(peer_work_id) if peer_work_id else (None, "")

        def _extract_names(wid: str, txt: str) -> list[str]:
            db_names = [
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM entities WHERE work_id = ? AND LENGTH(name) >= 2 ORDER BY first_chunk_idx ASC LIMIT 12",
                    (wid,),
                ).fetchall()
            ]
            if db_names:
                return db_names
            # 尚未跑完实体抽取时，从正文高频对话动作主语提取候选人名/宗门词
            cand_counter: Counter[str] = Counter()
            for m in re.findall(r"([\u4e00-\u9fff]{2,3})(?:说道|沉声|冷笑|握紧|抬头|问道|拱手|拔剑|师兄|师尊|真人)", txt[:12000]):
                if m not in COMMON_NON_NAMES:
                    cand_counter[m] += 1
            return [name for name, cnt in cand_counter.most_common(8) if cnt >= 2]

        names_a = _extract_names(work_id, txt_a) if wa else []
        names_b = _extract_names(peer_work_id, txt_b) if wb else []
        # 交叉检索 B 的主角名是否频繁出现在 A 正文中
        shared = sorted(set(names_a) & set(names_b))
        for nb in names_b:
            if nb not in shared and len(nb) >= 2 and txt_a.count(nb) >= 2:
                shared.append(nb)
        for na in names_a:
            if na not in shared and len(na) >= 2 and txt_b.count(na) >= 2:
                shared.append(na)

        matched_qids: list[str] = []
        if shared and wa and wa.get("edition_id"):
            q_rows = conn.execute(
                "SELECT quote_id FROM quotes WHERE edition_id = ? AND verbatim_text LIKE ? LIMIT 2",
                (wa["edition_id"], f"%{shared[0]}%"),
            ).fetchall()
            matched_qids.extend(r["quote_id"] for r in q_rows)

        return {
            "probe": "probe_character_overlap",
            "src_entities": names_a[:8],
            "dst_entities": names_b[:8],
            "shared_core_entities": shared[:8],
            "matched_quote_ids": matched_qids,
        }

    def probe_family_fts(self, clue_query: str) -> dict[str, Any]:
        """动态追问探针 3：用线索词跨全馆检索家族户口本、人物库与原句索引."""
        kws = extract_cjk_search_tokens(clue_query, max_tokens=5)
        fams = self.memory.search_related_families(kws, limit=3)
        conn = self.db.read_conn()
        ent_hits: list[dict[str, str]] = []
        for kw in kws[:3]:
            rows = conn.execute(
                """SELECT DISTINCT e.name, e.entity_type, w.work_id, w.title
                   FROM entities e JOIN works w ON w.work_id = e.work_id
                   WHERE w.deleted_at IS NULL AND e.name LIKE ? LIMIT 4""",
                (f"%{kw}%",),
            ).fetchall()
            for r in rows:
                ent_hits.append({"entity": r["name"], "type": r["entity_type"], "work_id": r["work_id"], "title": r["title"]})
        return {
            "probe": "probe_family_fts",
            "keywords": kws,
            "matched_families": [
                {"series_id": f.series_id, "series_name": f.series_name, "protagonists": f.anchor_protagonists[:4]}
                for f in fams
            ],
            "entity_cross_hits": ent_hits[:6],
        }

    # ==================== 4B. 对话实时查库与老板导语预警落地工具 ====================

    def effective_tags_by_work(self) -> dict[str, list[str]]:
        tags_by_work: dict[str, list[str]] = defaultdict(list)
        for row in self.exts.get_effective_values(target_kind="work", ext_key="work.tags"):
            if isinstance(row["payload"], list):
                tags_by_work[row["target_id"]].extend(str(tag) for tag in row["payload"])
        return tags_by_work

    def search_library_for_chat(
        self, query_text: str, author_only: str = "", limit: int = 8, *, tag_only: str = ""
    ) -> dict[str, Any]:
        """供馆长/馆员在日常对话中真正查库回答问题（支持按作者、标签、主角名、原句线索混合查书）."""
        conn = self.db.read_conn()
        works = conn.execute(
            """SELECT w.work_id, w.title, w.author, w.logline, w.series_id, w.work_kind, w.continuity_lane,
                      COALESCE(e.char_count, 0) AS char_count, COALESCE(e.chapter_count, 0) AS chapter_count
               FROM works w LEFT JOIN editions e ON e.edition_id = w.active_edition_id
               WHERE w.deleted_at IS NULL AND w.is_hidden = 0
                 AND (? = '' OR instr(lower(COALESCE(w.author, '')), lower(?)) > 0)
               ORDER BY w.created_at DESC, w.work_id""",
            (author_only.strip(), author_only.strip()),
        ).fetchall()

        tags_by_wid = self.effective_tags_by_work()
        tag = tag_only.strip().casefold()
        if tag:
            works = [w for w in works if any(tag == t.casefold() for t in tags_by_wid.get(w["work_id"], []))]

        ents_by_wid: dict[str, list[str]] = defaultdict(list)
        for er in conn.execute("SELECT work_id, name FROM entities WHERE entity_type = 'character'").fetchall():
            if len(ents_by_wid[er["work_id"]]) < 6:
                ents_by_wid[er["work_id"]].append(er["name"])

        if not query_text.strip() and (author_only.strip() or tag):
            matched = [
                {**dict(w), "tags": tags_by_wid.get(w["work_id"], []),
                 "characters": ents_by_wid.get(w["work_id"], [])}
                for w in works[:limit]
            ]
            return {"query": author_only.strip() or tag, "mode": "author_filter" if author_only else "tag_filter",
                    "count": len(works), "items": matched}

        query_lower = query_text.casefold()
        matched_universes: dict[str, str] = {}
        for row in conn.execute("SELECT universe_id, name, aliases_json FROM universes"):
            try:
                aliases = json.loads(row["aliases_json"])
            except (TypeError, ValueError):
                aliases = []
            name = row["name"]
            names = [name, name.removesuffix("宇宙"), row["universe_id"]]
            if isinstance(aliases, list):
                names.extend(alias for alias in aliases if isinstance(alias, str))
            names = [value.strip().casefold() for value in names if len(value.strip()) >= 2]
            if any(
                re.search(rf"(?<![a-z0-9_]){re.escape(value)}(?![a-z0-9_])", query_lower)
                if value.isascii() else value in query_lower
                for value in names
            ):
                matched_universes[row["universe_id"]] = name

        universes_by_work: dict[str, list[str]] = defaultdict(list)
        if matched_universes:
            for row in conn.execute(
                """SELECT work_id, universe_id FROM work_universes
                   ORDER BY CASE WHEN role = 'primary' THEN 0 ELSE 1 END, universe_id"""
            ):
                if row["universe_id"] in matched_universes:
                    universes_by_work[row["work_id"]].append(matched_universes[row["universe_id"]])

        tokens = extract_cjk_search_tokens(query_text, max_tokens=6)
        scored: list[tuple[int, dict[str, Any]]] = []
        for w in works:
            wid = w["work_id"]
            w_tags = tags_by_wid.get(wid, [])
            w_chars = ents_by_wid.get(wid, [])
            hay = f"{w['title']} {w['author']} {' '.join(w_tags)} {' '.join(w_chars)} {w['logline'] or ''}"
            sc = 55 if wid in universes_by_work else 0
            if w["author"] and len(w["author"]) >= 2 and w["author"] in query_text:
                sc += 65
            if w["title"] and len(w["title"]) >= 2 and w["title"] in query_text:
                sc += 65
            if any(len(c) >= 2 and c in query_text for c in w_chars):
                sc += 45
            if any(len(t) >= 2 and t in query_text for t in w_tags):
                sc += 40
            for tok in tokens:
                if tok in (w["title"] or "") or tok in (w["author"] or ""):
                    sc += 40
                elif any(tok in c for c in w_chars) or any(tok in t for t in w_tags):
                    sc += 30
                elif tok in hay:
                    sc += 15
            if sc > 0:
                d = dict(w)
                d["tags"] = w_tags
                d["characters"] = w_chars
                if wid in universes_by_work:
                    d["matched_universes"] = universes_by_work[wid]
                scored.append((sc, d))

        scored.sort(key=lambda x: -x[0])
        return {
            "query": query_text,
            "tokens": tokens,
            "mode": "hybrid_search",
            "count": len(scored),
            "items": [d for _, d in scored[:limit]],
        }

    @staticmethod
    def apply_boss_logline_warnings(
        base_logline: str,
        sample_text: str,
        title: str,
        tags: list[str],
        policy: BossPolicyMemory,
    ) -> tuple[str, list[str]]:
        """把老板在聊天里立下的『遇到虐文在简介标出来』等结构化叮嘱真正落实到书籍导语上！"""
        out_log = (base_logline or "").strip()
        triggered_badges: list[str] = []
        hay = f"{title} {' '.join(tags)} {out_log} {(sample_text or '')[:4500]}"

        for d in policy.structured_directives or []:
            if d.get("type") != "logline_content_warning":
                continue
            badge = str(d.get("badge") or "【排雷预警】").strip()
            kws = [str(k).strip() for k in (d.get("keywords") or []) if str(k).strip()]
            if any(k in hay for k in kws):
                triggered_badges.append(badge)
                if badge not in out_log:
                    out_log = f"{badge}{out_log}" if out_log else f"{badge}《{title}》馆藏作品。"
        return out_log, triggered_badges

    # ==================== 5. 万书三层仓位与七道工序进度地图 ====================

    def compute_library_progress_and_tiers(self) -> dict[str, Any]:
        conn = self.db.read_conn()
        reading_wids = {r["work_id"] for r in conn.execute("SELECT work_id FROM reading_state").fetchall()}
        works = conn.execute(
            """SELECT w.work_id, w.title, w.author, w.logline, w.series_id, w.sort_pin, w.active_edition_id,
                      COALESCE(e.char_count, 0) AS char_count, COALESCE(e.chapter_count, 0) AS chapter_count
               FROM works w LEFT JOIN editions e ON e.edition_id = w.active_edition_id
               WHERE w.deleted_at IS NULL AND w.is_hidden = 0"""
        ).fetchall()

        ck_stats = {
            r["edition_id"]: (
                int(r["tot"] or 0),
                int(r["app"] or 0),
                int(r["draft"] or 0),
                int(r["stale"] or 0),
                int(r["low_q"] or 0),
            )
            for r in conn.execute(
                """SELECT edition_id,
                          COUNT(*) AS tot,
                          SUM(CASE WHEN recap_state = 'approved' THEN 1 ELSE 0 END) AS app,
                          SUM(CASE WHEN recap_state = 'draft_ready' THEN 1 ELSE 0 END) AS draft,
                          SUM(CASE WHEN recap_state = 'stale' THEN 1 ELSE 0 END) AS stale,
                          SUM(CASE WHEN quality_score IS NOT NULL AND quality_score < 85 THEN 1 ELSE 0 END) AS low_q
                   FROM chunks GROUP BY edition_id"""
            ).fetchall()
        }
        tagged_wids = {
            r["target_id"]
            for r in conn.execute(
                "SELECT DISTINCT target_id FROM extension_values WHERE target_kind = 'work' AND ext_key = 'work.tags' AND is_active = 1"
            ).fetchall()
        }
        graph_wids = {r["work_id"] for r in conn.execute("SELECT DISTINCT work_id FROM relations").fetchall()}
        dossier_wids = {
            r["work_id"]
            for r in conn.execute("SELECT DISTINCT work_id FROM entities WHERE entity_type = 'character'").fetchall()
        }
        art_wids = {
            r["work_id"]
            for r in conn.execute("SELECT work_id FROM works WHERE cover_sha IS NOT NULL AND deleted_at IS NULL").fetchall()
        }

        tiers = {"tier_a_spotlight": 0, "tier_b_taster": 0, "tier_c_catalog": 0}
        stage_done = {"raw": 0, "split": 0, "tag": 0, "recap": 0, "graph": 0, "dossier": 0, "art": 0}
        total_w = len(works)

        for idx, w in enumerate(works):
            wid = w["work_id"]
            ed_id = w["active_edition_id"] or ""
            tot_ck, app_ck, draft_ck, _, _ = ck_stats.get(ed_id, (0, 0, 0, 0, 0))

            if wid in reading_wids or int(w["sort_pin"] or 0) > 0:
                tiers["tier_a_spotlight"] += 1
            elif idx < min(max(10, total_w // 5), 300) or (app_ck + draft_ck) > 0:
                tiers["tier_b_taster"] += 1
            else:
                tiers["tier_c_catalog"] += 1

            if ed_id:
                stage_done["raw"] += 1
            if int(w["chapter_count"] or 0) > 0:
                stage_done["split"] += 1
            if wid in tagged_wids:
                stage_done["tag"] += 1
            if tot_ck > 0 and app_ck == tot_ck:
                stage_done["recap"] += 1
            if wid in graph_wids:
                stage_done["graph"] += 1
            if wid in dossier_wids:
                stage_done["dossier"] += 1
            if wid in art_wids:
                stage_done["art"] += 1

        stage_map = {
            k: {"done": v, "missing": max(0, total_w - v), "total": total_w}
            for k, v in stage_done.items()
        }
        return {"total_works": total_w, "tier_distribution": tiers, "stage_progress_map": stage_map, "chunk_stats": ck_stats}

    # ==================== 6. 干活攒经验涌现器（Emergence Miner） ====================

    def mine_emergent_schemes(self) -> list[EmergentSchemeItem]:
        conn = self.db.read_conn()
        schemes: list[EmergentSchemeItem] = []

        fallback_eds = conn.execute(
            """SELECT e.work_id, w.title, e.clean_sha256, e.raw_sha256
               FROM chapters c
               JOIN editions e ON e.edition_id = c.edition_id
               JOIN works w ON w.active_edition_id = e.edition_id
               WHERE w.deleted_at IS NULL AND c.chapter_title IN ('第 1 节', '第 2 节', '第 3 节')
               GROUP BY e.edition_id HAVING COUNT(*) >= 2 LIMIT 10"""
        ).fetchall()
        if len(fallback_eds) >= 2:
            schemes.append(
                EmergentSchemeItem(
                    scheme_id="em_chapter_rule",
                    category="new_chapter_pattern",
                    title="涌现新切章规则：检出多部藏书使用非标章名导致落入虚拟切节",
                    evidence_count=len(fallback_eds),
                    plain_explanation=(
                        f"馆员在整理《{fallback_eds[0]['title']}》等 {len(fallback_eds)} 本书时发现它们未采用常规『第X章』标题，"
                        "建议增补特殊符号卷章切分规则并重切章节，使目录定位更精准。"
                    ),
                    proposed_patch={"affected_work_ids": [r["work_id"] for r in fallback_eds]},
                )
            )

        cur_shelves = set(self.db.get_settings_dict().get("shelf_rows") or [])
        tag_counter: Counter[str] = Counter()
        pair_cooccur: Counter[tuple[str, str]] = Counter()
        for tv in self.exts.get_effective_values(target_kind="work", ext_key="work.tags"):
            if isinstance(tv["payload"], list):
                tlist = sorted({str(x).strip() for x in tv["payload"] if str(x).strip()})
                for t in tlist:
                    tag_counter[t] += 1
                for i in range(len(tlist)):
                    for j in range(i + 1, len(tlist)):
                        pair_cooccur[(tlist[i], tlist[j])] += 1

        unshelved_hot = [(tg, cnt) for tg, cnt in tag_counter.most_common(8) if tg not in cur_shelves and cnt >= 2]
        if unshelved_hot:
            top_tg, top_cnt = unshelved_hot[0]
            sub_flavors = [
                f"{a}·{b}" for (a, b), c in pair_cooccur.most_common(6) if (a == top_tg or b == top_tg) and c >= 2
            ][:2]
            desc_extra = f"（高频复合风味：{'、'.join(sub_flavors)}）" if sub_flavors else ""
            schemes.append(
                EmergentSchemeItem(
                    scheme_id=f"em_shelf_{top_tg}",
                    category="dynamic_shelf_evolution",
                    title=f"涌现新专题书架：建议增设「{top_tg}」书架轨",
                    evidence_count=top_cnt,
                    plain_explanation=(
                        f"馆藏中带有「{top_tg}」特征的作品已积攒达 {top_cnt} 部{desc_extra}，但首页尚无对应书架，"
                        "单开一排专题书架可大幅提升找书效率。"
                    ),
                    proposed_patch={"new_shelf_row": top_tg, "compound_flavors": sub_flavors},
                )
            )

        cross_universe = conn.execute(
            """SELECT name, COUNT(DISTINCT series_id) AS scnt, GROUP_CONCAT(DISTINCT series_id) AS sids
               FROM entities
               WHERE LENGTH(name) >= 2 AND role_tier IN ('protagonist', 'core')
               GROUP BY name HAVING scnt >= 2 LIMIT 3"""
        ).fetchall()
        for cu in cross_universe:
            schemes.append(
                EmergentSchemeItem(
                    scheme_id=f"em_univ_{cu['name']}",
                    category="shared_universe_link",
                    title=f"发现跨书系隐藏联动：核心角色/势力「{cu['name']}」跨越 {cu['scnt']} 个书系出现",
                    evidence_count=int(cu["scnt"]),
                    plain_explanation=(
                        f"考据馆员对比户口本发现「{cu['name']}」在 {cu['scnt']} 个独立书系中均作为核心实体登场，"
                        "建议绑定至跨书人物外壳（person_shells）建立同宇宙联动档案。"
                    ),
                    proposed_patch={"canonical_name": cu["name"], "series_ids": str(cu["sids"]).split(",")},
                )
            )

        human_revs = conn.execute(
            "SELECT COUNT(*) AS c FROM chunk_revisions WHERE created_by = 'human'"
        ).fetchone()["c"]
        if int(human_revs) >= 2:
            schemes.append(
                EmergentSchemeItem(
                    scheme_id="em_boss_style",
                    category="boss_style_distillation",
                    title="从老板亲改手稿中提炼出专属脉络文风规范",
                    evidence_count=int(human_revs),
                    plain_explanation=(
                        f"检测到你已亲手修订过 {human_revs} 处故事脉络，馆长对比原稿与你的改稿后，"
                        "建议将你的行文篇幅与克制叙事偏好固化入自定义提示词保护槽（*.user.md）。"
                    ),
                    proposed_patch={"human_revisions_analyzed": int(human_revs)},
                )
            )

        policy = self.memory.get_boss_policy()
        for act_key, streak in (policy.approval_streaks or {}).items():
            if int(streak) >= 5 and act_key not in policy.auto_green_actions:
                schemes.append(
                    EmergentSchemeItem(
                        scheme_id=f"em_trust_{act_key}",
                        category="trust_promotion",
                        title=f"权限升级建议：「{act_key}」已连续 {streak} 次获你全票批准，可升为绿灯自动办结",
                        evidence_count=int(streak),
                        plain_explanation=(
                            f"你在过去 {streak} 次同类提案中均一键同意、零驳回，馆员对此类业务已完全吃透你的标准，"
                            "开启绿灯自动办结后可省去重复审批，事后在简报看账即可。"
                        ),
                        proposed_patch={"promote_action": act_key},
                    )
                )
        return schemes

    # ==================== 7. 五大拦路虎自检与向老板求援反馈 ====================

    def diagnose_bottlenecks(self) -> list[BottleneckFeedbackItem]:
        conn = self.db.read_conn()
        settings = self.db.get_settings_dict()
        threshold = float(settings.get("recap_auto_approve_threshold", 85))
        feedbacks: list[BottleneckFeedbackItem] = []

        # 串行书系轮转停滞检测：当前书系已无在途任务，队列里却堆着其他书系任务且 GPU 空闲
        queued_llm = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM tasks WHERE state = 'queued' AND waits_for_person = 0 AND resource = 'llm'"
            ).fetchone()["c"]
        )
        running_n = int(conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE state = 'running'").fetchone()["c"])
        active_sid = str(settings.get("autopilot_active_series_id") or "")
        if settings.get("autopilot_series_mode", True) and queued_llm > 0 and running_n == 0:
            oldest_row = conn.execute(
                "SELECT MIN(created_at) AS oldest FROM tasks WHERE state = 'queued' AND waits_for_person = 0 AND resource = 'llm'"
            ).fetchone()
            oldest_ts = str(oldest_row["oldest"] or "")
            stale = False
            try:
                oldest_dt = datetime.strptime(oldest_ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                stale = (datetime.now(timezone.utc) - oldest_dt).total_seconds() >= 90
            except Exception:
                stale = False
            if stale:
                recent_cutoff = (datetime.now(timezone.utc) - timedelta(seconds=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
                recent_done = int(
                    conn.execute(
                        "SELECT COUNT(*) AS c FROM tasks WHERE state IN ('completed', 'running') AND COALESCE(finished_at, started_at) >= ?",
                        (recent_cutoff,),
                    ).fetchone()["c"]
                )
                if recent_done > 0:
                    stale = False
            if stale:
                active_wait = 0
                if active_sid:
                    active_wait = int(
                        conn.execute(
                            """SELECT COUNT(*) AS c FROM tasks t
                               JOIN works w ON w.work_id = t.work_id
                               WHERE w.series_id = ? AND t.state IN ('queued', 'running', 'paused')""",
                            (active_sid,),
                        ).fetchone()["c"]
                    )
                if not active_sid or active_wait == 0:
                    blocker = f"当前激活书系（{active_sid}）已排空" if active_sid else "串行模式当前没有激活书系"
                    feedbacks.append(
                        BottleneckFeedbackItem(
                            code="series_rotation_stalled",
                            severity="high",
                            obstacle_title=f"串行书系轮转停住：{blocker}，队列里 {queued_llm} 项任务未开跑",
                            plain_reason=(
                                f"队列里有 {queued_llm} 项 LLM 任务等待执行，GPU 处于空闲且没有在跑任务；"
                                "当前书系已无在途任务，但串行轮转没有切到下一个书系，导致队列干等。"
                            ),
                            boss_unlock_suggestion="点击批准恢复队列，馆长会立即推进书系轮转并继续消费排队任务。",
                            quick_action_name="pause_or_resume_queue",
                            quick_action_args={"action": "resume"},
                        )
                    )

        gated_books = conn.execute(
            """SELECT w.work_id, w.title, MAX(COALESCE(c.quality_score, 80)) AS best_q
               FROM works w
               JOIN chunks c ON c.edition_id = w.active_edition_id
               WHERE w.deleted_at IS NULL AND w.is_hidden = 0
               GROUP BY w.work_id
               HAVING SUM(CASE WHEN c.recap_state = 'approved' THEN 1 ELSE 0 END) = 0
                  AND SUM(CASE WHEN c.recap_state = 'draft_ready' THEN 1 ELSE 0 END) > 0"""
        ).fetchall()
        if gated_books:
            feedbacks.append(
                BottleneckFeedbackItem(
                    code="gatekeeper_recap_unapproved",
                    severity="high",
                    obstacle_title=f"审阅门禁拦住了 {len(gated_books)} 本书的人物关系图与角色立绘工序",
                    plain_reason=(
                        f"《{gated_books[0]['title']}》等 {len(gated_books)} 本书已写好故事梗概草稿，但尚未满 {int(threshold)} 分自动放行线且未经你点确认，"
                        "按安全门禁规则，后续关系图、人物小传与海报全部停工等待。"
                    ),
                    boss_unlock_suggestion="可在阅读页一键确认首片脉络，或准许馆长将优质草稿批量放行以解锁下游图谱。",
                    quick_action_name="batch_approve_high_drafts",
                    quick_action_args={"work_ids": [r["work_id"] for r in gated_books[:20]]},
                )
            )

        if self.root_dir is not None:
            doc = run_doctor(self.root_dir, self.db)
            by_key = {it["key"]: it for it in doc.get("items", [])}
            llm_chk = by_key.get("llama_server")
            if llm_chk and llm_chk["state"] != "pass":
                feedbacks.append(
                    BottleneckFeedbackItem(
                        code="local_llm_offline",
                        severity="warning",
                        obstacle_title="本地大模型推理服务（18767端口）当前未开启，馆员正以基础规则模式值班",
                        plain_reason="未检测到本地 llama-server 在线，馆员目前只能靠内置词典洗书名打标签，无法展开深度语义考据与精准消歧。",
                        boss_unlock_suggestion="启动本机 llama-server（挂载 Qwen4-35B-A3B 或 Gemma4-12B）后，馆员即刻恢复满血智商。",
                    )
                )
            disk_chk = by_key.get("disk")
            if disk_chk and disk_chk["state"] != "pass":
                feedbacks.append(
                    BottleneckFeedbackItem(
                        code="low_disk_space",
                        severity="high",
                        obstacle_title="磁盘剩余空间不足 5GB，自动热备份与批量高清生图已受限",
                        plain_reason=disk_chk["message"],
                        boss_unlock_suggestion="请清理磁盘或转移旧备份文件，腾出空间后馆长再恢复自动热备份与角色生图。",
                    )
                )

        watchdog_trips = conn.execute(
            "SELECT COUNT(*) AS c FROM model_calls WHERE note LIKE '%degraded_fallback%' OR ok = 0"
        ).fetchone()["c"]
        if int(watchdog_trips) >= 2:
            feedbacks.append(
                BottleneckFeedbackItem(
                    code="model_overload_or_repeat",
                    severity="warning",
                    obstacle_title=f"近期模型推理出现 {watchdog_trips} 次复读熔断或超时降级",
                    plain_reason="轻量模型在面对几十人复杂群像或超长段落时脑力吃紧，触发了 150 字复读保护。",
                    boss_unlock_suggestion="建议将复杂关系图（graph）与档案（dossier）阶段绑定至 35B 主力模型，把小模型留给简单打标。",
                    quick_action_name="switch_model",
                    quick_action_args={"model_name": "qwen4_35b"},
                )
            )

        frozen_rows = conn.execute(
            """SELECT t.task_id, t.work_id, t.stage_key, t.error_detail, w.title
               FROM tasks t LEFT JOIN works w ON w.work_id = t.work_id
               WHERE t.waits_for_person = 1 AND t.state = 'failed' LIMIT 15"""
        ).fetchall()
        if frozen_rows:
            transient = [r for r in frozen_rows if any(k in (r["error_detail"] or "") for k in ("看门狗", "timeout", "Connection", "中断"))]
            hard_fail = [r for r in frozen_rows if r not in transient]
            if transient:
                feedbacks.append(
                    BottleneckFeedbackItem(
                        code="frozen_transient_tasks",
                        severity="warning",
                        obstacle_title=f"有 {len(transient)} 项任务因上次关机或超时被贴了暂停封条",
                        plain_reason=f"馆长验过《{transient[0]['title'] or '馆藏'}》报错记录，属于临时中断而非书籍损坏，但安全封条拦住了自动重跑。",
                        boss_unlock_suggestion="点击批准『批量重试失败任务』即可揭掉封条继续完工。",
                        quick_action_name="retry_failed",
                        quick_action_args={},
                    )
                )
            if hard_fail:
                feedbacks.append(
                    BottleneckFeedbackItem(
                        code="frozen_corrupt_source",
                        severity="warning",
                        obstacle_title=f"有 {len(hard_fail)} 本书疑因原文件排版/编码异常连续解析失败",
                        plain_reason=f"《{hard_fail[0]['title'] or '异常书稿'}》连续校验未过（{hard_fail[0]['error_detail'][:42]}），馆长已停手避免空耗显卡。",
                        boss_unlock_suggestion="建议更换一份精校版 txt 重新导入，系统会自动继承已审成果。",
                    )
                )

        open_alerts = conn.execute(
            "SELECT alert_id, level, category, title, detail FROM alerts WHERE state = 'open' ORDER BY created_at DESC LIMIT 10"
        ).fetchall()
        if open_alerts:
            feedbacks.append(
                BottleneckFeedbackItem(
                    code="unhandled_system_alerts",
                    severity="high" if any(a["level"] == "critical" for a in open_alerts) else "info",
                    obstacle_title=f"后台告警箱积压了 {len(open_alerts)} 条未消解警报（首条：{open_alerts[0]['title'][:28]}）",
                    plain_reason=open_alerts[0]["detail"][:88],
                    boss_unlock_suggestion="馆长已将其纳入本次巡检台账，确认知悉后可一键归档清理。",
                )
            )

        last_bak = str(settings.get("last_backup_at") or "")
        if "尚未" in last_bak or not last_bak:
            feedbacks.append(
                BottleneckFeedbackItem(
                    code="backup_overdue",
                    severity="info",
                    obstacle_title="开馆至今尚未生成过完整单文件热备份",
                    plain_reason="虽然日常修改均有快照后悔药，但定期生成独立备份文件可防硬盘意外损坏。",
                    boss_unlock_suggestion="开启空闲绿灯巡检后，馆长将自动为你定期生成 SQLite 热备份。",
                )
            )
        else:
            try:
                dt = datetime.strptime(last_bak[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                days = (datetime.now(timezone.utc) - dt).days
                if days >= 7:
                    feedbacks.append(
                        BottleneckFeedbackItem(
                            code="backup_stale",
                            severity="info",
                            obstacle_title=f"距离上次全馆数据库备份已过去 {days} 天",
                            plain_reason="近期馆藏与记忆有新变动，建议刷新一次归档备份。",
                            boss_unlock_suggestion="下次空闲班次馆长将按绿灯权限自动完成热备份。",
                        )
                    )
            except Exception:
                pass

        return feedbacks
