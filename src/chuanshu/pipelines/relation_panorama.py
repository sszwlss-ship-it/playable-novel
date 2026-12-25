"""旧版 v3「人物全景 · 多幕关系图谱」前端迁移与数据适配。

把旧项目 `前端展示-v3/relation` 的视觉页面（tokens/components/template + 四视图 JS）
迁入当前项目，并把当前关系库的 payload 适配成旧前端的数据契约，实现：
- 旧视觉：分组聚落 / 层级泳道 / 圆环弦图 / 主角晋升路，分幕回放、关系焦点、修罗场、档案侧栏；
- 新数据：从当前 `RelationPipeline.get_relations_payload()` 适配节点、分幕关系、明暗双轨、跨维背德张力、
  原文证据、晋升路、修罗场与已读覆盖；同时支持读取运行数据目录里导入的旧版人物关系快照。
"""

from __future__ import annotations

from functools import lru_cache
import html as _html
import json
import pathlib
import re
from typing import Any
import urllib.parse

from ..paths import data_dir
from ..storage.db import Db
from ..storage.extensions import ExtensionManager
from .entity_quality import is_valid_alias
from .relations import RelationPipeline

OLD_TIER_NAMES = ["核心人物", "核心圈层", "外围关联"]
TIER_INDEX = {"protagonist": 0, "core": 1, "supporting": 2, "minor": 2}
ROLE_LABEL = {"protagonist": "主角", "core": "核心人物", "supporting": "重要配角", "minor": "次要人物"}
ROLE_WEIGHT = {"protagonist": 10, "core": 7, "supporting": 5, "minor": 4}
FACTION_BY_ROLE = {"protagonist": "主角圈", "core": "核心圈", "supporting": "配角圈", "minor": "配角圈"}


def _clean_title(raw: Any) -> str:
    text = re.sub(r"[（(]\s*(基于|依据|根据|取材)[^）)]*[）)]\s*$", "", str(raw or "")).strip()
    return text or "人物关系图谱"


def _plain_text(value: Any, limit: int = 420) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    text = re.sub(r"[*_`#]+", "", text)
    return text[:limit]


def _map_old_kind(raw: Any) -> str:
    k = str(raw or "").strip().lower()
    if not k or k in ("none", "无", "没关系"):
        return "none"
    if k in ("clan", "kinship", "family", "kin"):
        return "clan"
    if k in ("love", "romance", "romantic", "lover"):
        return "love"
    if k in ("rival", "rivalry", "enemy", "hostile"):
        return "rival"
    if any(x in k for x in ("love", "romance", "情")):
        return "love"
    if any(x in k for x in ("rival", "敌", "仇", "争")):
        return "rival"
    if any(x in k for x in ("clan", "kin", "亲", "族", "血缘")):
        return "clan"
    return "ally"


def _dossier_markdown(raw: Any) -> str:
    if not raw:
        return ""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return _plain_text(raw)
    if isinstance(data, str):
        return _plain_text(data)
    if isinstance(data, dict):
        for key in ("markdown", "content", "text", "bio", "summary", "stage_bio"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return _plain_text(val)
    return ""


def _legacy_snapshot_payload(root_dir: pathlib.Path, work_id: str) -> dict[str, Any] | None:
    try:
        base = data_dir(root_dir) / "relation_snapshots"
    except Exception:
        return None
    path = base / f"{work_id}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("nodes"), list)
        or not isinstance(data.get("links"), list)
    ):
        return None
    data.setdefault("stage_names", ["前期", "中期", "后期"])
    data.setdefault("tier_names", OLD_TIER_NAMES)
    data.setdefault("protagonist_name", "")
    data.setdefault("protagonist_journey", [])
    data.setdefault("coverage", {})
    data.setdefault("shura_fields", [])
    data.setdefault("book_title", "人物关系图谱")
    return data


def build_panorama_payload(
    db: Db, rel_pipe: RelationPipeline, work_id: str, *, spoiler_chunk_cap: int | None = None,
) -> dict[str, Any]:
    """把当前关系库数据适配成旧版 v3 人物全景前端的数据契约（补齐 tension 与四维 tags）."""
    conn = db.read_conn()
    work = conn.execute("SELECT * FROM works WHERE work_id = ?", (work_id,)).fetchone()
    if work is None:
        raise KeyError(f"未找到作品: {work_id}")
    rel = (
        rel_pipe.get_relations_payload(work_id)
        if spoiler_chunk_cap is None
        else rel_pipe.get_relations_payload(work_id, spoiler_chunk_cap=spoiler_chunk_cap)
    )
    edition_id = str(work["active_edition_id"] or "")
    acts = [a for a in (rel.get("acts") or []) if isinstance(a, dict)]
    if not acts:
        acts = [{"act_no": 1, "name": "第1幕", "chunk_start": 0, "chunk_end": 0}]
    n_stages = len(acts)
    chunk_act: dict[int, int] = {}
    for idx, a in enumerate(acts):
        start_i = int(a.get("chunk_start") or 0)
        end_i = int(a.get("chunk_end") or start_i)
        for ci in range(start_i, end_i + 1):
            chunk_act[ci] = idx

    chunk_rows = conn.execute(
        "SELECT chunk_idx, act_no, recap_title, recap_state FROM chunks WHERE edition_id = ? ORDER BY chunk_idx ASC",
        (edition_id,),
    ).fetchall()
    total_chunks = len(chunk_rows)
    readable_acts = {int(a["act_no"]) for a in acts}
    if spoiler_chunk_cap is not None:
        readable_acts.difference_update(
            int(r["act_no"]) for r in chunk_rows
            if int(r["chunk_idx"]) > spoiler_chunk_cap or r["recap_state"] != "approved"
        )
        chunk_rows = [r for r in chunk_rows if int(r["chunk_idx"]) <= spoiler_chunk_cap and r["recap_state"] == "approved"]
    chunk_titles = {int(r["chunk_idx"]): str(r["recap_title"] or "").strip() for r in chunk_rows}
    stage_names: list[str] = []
    for idx, a in enumerate(acts):
        name = ""
        s_i, e_i = int(a.get("chunk_start") or 0), int(a.get("chunk_end") or 0)
        for ci in range(s_i, e_i + 1):
            cand = chunk_titles.get(ci, "")
            if cand and not re.fullmatch(r"第\s*\d+\s*[片章节].*", cand):
                name = cand[:18]
                break
        stage_names.append(name or str(a.get("name") or f"第{idx + 1}幕"))
    done_chunks = sum(1 for r in chunk_rows if str(r["recap_state"] or "") == "approved")

    quote_map: dict[str, str] = {}
    if edition_id:
        for q in conn.execute(
            "SELECT quote_id, verbatim_text FROM quotes WHERE edition_id = ?", (edition_id,)
        ).fetchall():
            quote_map[str(q["quote_id"])] = _plain_text(q["verbatim_text"], 140)

    dossier_map: dict[str, str] = {}
    stage_bios_map: dict[str, list[str]] = {}
    alias_map: dict[str, list[str]] = {}
    all_character_names = {
        str(r["name"]).strip()
        for r in conn.execute(
            "SELECT name FROM entities WHERE work_id = ? AND entity_type = 'character'", (work_id,)
        ).fetchall()
        if str(r["name"]).strip()
    }
    legacy_entities = conn.execute(
        "SELECT entity_id, name, aliases_json FROM entities WHERE work_id = ? AND entity_type = 'character'", (work_id,)
    ).fetchall() if spoiler_chunk_cap is None else []
    for e in legacy_entities:
        try:
            al = json.loads(e["aliases_json"] or "[]")
            if isinstance(al, list):
                alias_map[str(e["entity_id"])] = [
                    str(x).strip()
                    for x in al
                    if str(x).strip() and is_valid_alias(str(x).strip(), str(e["name"]).strip(), all_character_names)
                ]
        except ValueError:
            alias_map[str(e["entity_id"])] = []
        for ev in conn.execute(
            """SELECT payload_json FROM extension_values
               WHERE target_kind = 'entity' AND target_id = ? AND ext_key = 'entity.dossier'
                 AND sub_key = 'stage_bio' AND is_active = 1
               ORDER BY version_no DESC, created_at DESC LIMIT 1""",
            (e["entity_id"],),
        ).fetchall():
            md = _dossier_markdown(ev["payload_json"])
            if md:
                dossier_map[str(e["entity_id"])] = md
            try:
                payload_obj = json.loads(ev["payload_json"] or "{}")
            except ValueError:
                payload_obj = {}
            if isinstance(payload_obj, dict):
                raw_bios = payload_obj.get("stage_bios")
                if isinstance(raw_bios, list):
                    stage_bios_map[str(e["entity_id"])] = [
                        _plain_text(x, 220) if str(x or "").strip() else "" for x in raw_bios
                    ]

    raw_nodes = [n for n in (rel.get("nodes") or []) if isinstance(n, dict)]
    act_indices = {int(act["act_no"]): i for i, act in enumerate(acts) if int(act["act_no"]) in readable_acts}
    act_bios: dict[tuple[str, int], str] = {}
    for value in ExtensionManager(db).get_effective_values(
        "entity", ext_key="entity.dossier", spoiler_chunk_cap=spoiler_chunk_cap,
        target_ids=[str(node["entity_id"]) for node in raw_nodes if node.get("entity_id")],
    ):
        match = re.fullmatch(r"stage_bio_act_(\d+)", value["sub_key"])
        if match and int(match[1]) in act_indices:
            bio = _dossier_markdown(value["payload"])
            if bio:
                act_bios[(value["target_id"], act_indices[int(match[1])])] = bio
    old_id_by_entity: dict[str, str] = {}
    used_names: dict[str, int] = {}
    for n in raw_nodes:
        eid = str(n.get("entity_id") or "")
        base_name = str(n.get("name") or eid).strip() or eid
        count = used_names.get(base_name, 0)
        used_names[base_name] = count + 1
        old_id_by_entity[eid] = base_name if count == 0 else f"{base_name}{count + 1}"

    nodes: list[dict[str, Any]] = []
    for n in raw_nodes:
        eid = str(n.get("entity_id") or "")
        rt = str(n.get("role_tier") or "supporting")
        old_id = old_id_by_entity[eid]
        start = int(n.get("start", chunk_act.get(int(n.get("first_chunk_idx") or 0), 0)))
        start = max(0, min(start, n_stages - 1))
        per_stage = stage_bios_map.get(eid) or []
        if per_stage:
            stage_bio = [per_stage[si] if si < len(per_stage) and si >= start else "" for si in range(n_stages)]
        else:
            bio_text = dossier_map.get(eid, "")
            stage_bio = [bio_text if (bio_text and si >= start) else "" for si in range(n_stages)]
        for si in range(start, n_stages):
            stage_bio[si] = act_bios.get((eid, si), stage_bio[si])
        faction = str(n.get("faction") or "").strip() or FACTION_BY_ROLE.get(rt, "配角圈")
        role_raw = str(n.get("role") or "").strip()
        if not role_raw or role_raw in ("protagonist", "core", "supporting", "minor") or re.search(
            r"第\s*\d+\s*片登场人物", role_raw
        ):
            role = ROLE_LABEL.get(rt, "人物")
        else:
            role = role_raw[:24]
        payload_aliases = n.get("aliases")
        aliases = (
            [str(x).strip() for x in payload_aliases if str(x).strip()]
            if isinstance(payload_aliases, list)
            else alias_map.get(eid, [])
        )
        nodes.append(
            {
                "id": old_id,
                "short_name": old_id,
                "aliases": aliases,
                "faction": faction,
                "tier": int(n.get("tier", TIER_INDEX.get(rt, 2))),
                "weight": int(n.get("weight", ROLE_WEIGHT.get(rt, 4))),
                "start": start,
                "dead_at": int(n.get("dead_at", 99)),
                "role": role,
                "stage_bio": stage_bio,
            }
        )

    shura_list = [s for s in (rel.get("shura") or []) if isinstance(s, dict)]
    shura_ids_by_rel: dict[str, list[str]] = {}
    for s in shura_list:
        sid = str(s.get("shura_id") or s.get("id") or "")
        for rid in s.get("edges") or []:
            if sid:
                shura_ids_by_rel.setdefault(str(rid), []).append(sid)

    links: list[dict[str, Any]] = []
    for edge in rel.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        src = old_id_by_entity.get(str(edge.get("from") or ""))
        dst = old_id_by_entity.get(str(edge.get("to") or ""))
        if not src or not dst or src == dst:
            continue
        phases_arr: list[dict[str, Any]] = [
            {"label": "", "kind": "none", "flipped": False} for _ in range(n_stages)
        ]
        has_any = False
        rel_id = str(edge.get("relation_id") or "")
        for ph in edge.get("phases") or []:
            if not isinstance(ph, dict):
                continue
            idx = int(ph.get("act_no") or 0) - 1
            if idx < 0 or idx >= n_stages:
                continue
            kind = _map_old_kind(ph.get("kind"))
            if kind == "none":
                continue
            label = str(ph.get("short_label") or "").strip() or {
                "clan": "亲缘",
                "ally": "同盟",
                "love": "情感",
                "rival": "敌对",
            }.get(kind, "关系")
            evidence = "；".join(
                q for q in (quote_map.get(str(qid), "") for qid in (ph.get("quote_ids") or [])[:2]) if q
            )
            item: dict[str, Any] = {
                "label": label,
                "kind": kind,
                "flipped": bool(ph.get("flipped")),
                "evidence": evidence,
            }
            if ph.get("public_label"):
                item["public_label"] = str(ph["public_label"])
            if ph.get("secret_label"):
                item["secret_label"] = str(ph["secret_label"])
            if ph.get("tension") in ("taboo", "love_hate", "shura"):
                item["tension"] = str(ph["tension"])
            tags: list[dict[str, Any]] = []
            for tg in ph.get("tags") or []:
                if isinstance(tg, dict) and tg.get("label"):
                    t_item = {
                        "dim": str(tg.get("dim") or "social"),
                        "label": str(tg.get("label") or "")[:12],
                        "dir": str(tg.get("dir") or "sym"),
                    }
                    if tg.get("vis") in ("pub", "sec"):
                        t_item["vis"] = str(tg["vis"])
                    tags.append(t_item)
            if tags:
                item["tags"] = tags
            sids = shura_ids_by_rel.get(rel_id) or []
            if sids:
                item["shura_ids"] = sids
            phases_arr[idx] = item
            has_any = True
        if has_any:
            links.append({"source": src, "target": dst, "phases": phases_arr, "relation_id": rel_id})

    journey: list[dict[str, Any]] = []
    for step in rel.get("protagonist_journey") or []:
        if not isinstance(step, dict):
            continue
        item = dict(step)
        for side_key in ("allies", "rivals"):
            normalized = []
            for side in step.get(side_key) or []:
                if not isinstance(side, dict):
                    continue
                normalized.append(
                    {
                        "name": str(side.get("name") or ""),
                        "note": str(side.get("note") or ""),
                        "flipped": bool(side.get("flipped")),
                        "out": bool(side.get("out", False)),
                    }
                )
            item[side_key] = normalized
        journey.append(item)

    edge_act_map: dict[str, int] = {}
    for edge in rel.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        acts_e = [
            int(ph.get("act_no") or 1) - 1
            for ph in edge.get("phases") or []
            if isinstance(ph, dict) and _map_old_kind(ph.get("kind")) != "none"
        ]
        if acts_e:
            edge_act_map[str(edge.get("relation_id") or "")] = min(acts_e)

    shura_fields: list[dict[str, Any]] = []
    node_by_eid = {str(n.get("entity_id") or ""): n for n in raw_nodes}
    for s in shura_list:
        member_eids = [str(m) for m in (s.get("members") or [])]
        member_ids = [
            old_id_by_entity.get(m, str(node_by_eid.get(m, {}).get("name") or m)) for m in member_eids
        ]
        if not member_ids:
            continue
        rel_edges = [str(x) for x in (s.get("edges") or [])]
        acts_s = [edge_act_map[eid] for eid in rel_edges if eid in edge_act_map]
        score = float(s.get("score") or 0.8)
        label = str(s.get("label") or "修罗场")
        badge = label.split("（")[0].strip() or "修罗场"
        sf_item: dict[str, Any] = {
            "id": str(s.get("shura_id") or s.get("id") or f"shura_{len(shura_fields) + 1}"),
            "badge": badge[:14],
            "intensity": max(1, min(10, int(round(score * 10)))),
            "hub": member_ids[0],
            "rivals": member_ids[1:],
            "members": member_ids,
            "stage": min(acts_s) if acts_s else 0,
            "cross_ties": rel_edges,
        }
        if s.get("one_line_hook"):
            sf_item["hook"] = str(s["one_line_hook"])
        shura_fields.append(sf_item)

    protagonist_name = str(rel.get("protagonist") or "").strip()
    if not protagonist_name:
        for n in raw_nodes:
            if str(n.get("role_tier") or "") == "protagonist":
                protagonist_name = old_id_by_entity.get(str(n.get("entity_id") or ""), str(n.get("name") or ""))
                break

    return {
        "book_title": _clean_title(work["title"]),
        "protagonist_name": protagonist_name,
        "stage_names": stage_names,
        "tier_names": OLD_TIER_NAMES,
        "nodes": nodes,
        "links": links,
        "protagonist_journey": journey,
        "coverage": {"done": done_chunks, "total": total_chunks},
        "shura_fields": shura_fields,
    }


@lru_cache(maxsize=4)
def _relation_v3_assets(web_dir_str: str) -> tuple[str, str, str]:
    base = pathlib.Path(web_dir_str) / "relation_v3"
    template = (base / "template.html").read_text(encoding="utf-8")
    tokens_css = (base / "tokens.css").read_text(encoding="utf-8")
    tokens_css = re.sub(r"@font-face\s*\{[^}]*\}", "", tokens_css)
    relation_css = (base / "tokens-relation.css").read_text(encoding="utf-8")
    components_css = (base / "components.css").read_text(encoding="utf-8")
    return template, tokens_css + "\n" + relation_css, components_css


def _font_faces_css(web_dir: pathlib.Path) -> str:
    faces: list[str] = []
    for weight, name in ((400, "NotoSerifSC-subset-regular.woff2"), (700, "NotoSerifSC-subset-bold.woff2")):
        if (web_dir / "assets" / "vendor" / "fonts" / name).is_file():
            faces.append(
                '@font-face { font-family: "Noto Serif CJK SC"; '
                'src: url("/assets/vendor/fonts/%s") format("woff2"); '
                "font-weight: %d; font-style: normal; font-display: swap; }" % (name, weight)
            )
    return "\n".join(faces)


def _nav_links(work_id: str, *, limit_to_reading: bool, preview_all: bool) -> str:
    wid = urllib.parse.quote(str(work_id), safe="")
    scope_link = ""
    if limit_to_reading:
        if preview_all:
            scope_link = f'<a class="btn btn-outline btn-sm" href="/panorama/{wid}">返回已读范围</a>'
        else:
            scope_link = f'<a class="btn btn-outline btn-sm" href="/panorama/{wid}?preview_all=1">预览全书（含剧透）</a>'
    return (
        scope_link +
        f'<a class="btn btn-outline btn-sm" href="/#/work/{wid}/relations?view=advanced" target="_top" rel="noopener">维护视图</a>'
        f'<a class="btn btn-outline btn-sm" href="/#/work/{wid}/read" target="_top" rel="noopener">返回阅读</a>'
        f'<a class="btn btn-outline btn-sm" href="/#/" id="ui-back" target="_top" rel="noopener">回到图书馆</a>'
    )


def render_panorama_page(
    root_dir: pathlib.Path,
    web_dir: pathlib.Path,
    db: Db,
    rel_pipe: RelationPipeline,
    work_id: str,
    *,
    limit_to_reading: bool = False,
    preview_all: bool = False,
) -> str:
    """渲染旧版 v3 人物全景页面；有旧版快照优先使用快照，否则用当前关系库实时适配."""
    web_dir = pathlib.Path(web_dir)
    template, tokens_css, components_css = _relation_v3_assets(str(web_dir))
    if limit_to_reading:
        from .persona_soul import resolve_effective_spoiler_cap

        conn = db.read_conn()
        work = conn.execute("SELECT active_edition_id FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if work is None:
            raise KeyError(f"未找到作品: {work_id}")
        cap, _ = resolve_effective_spoiler_cap(conn, work_id, work["active_edition_id"], preview_all=preview_all)
        payload = build_panorama_payload(db, rel_pipe, work_id, spoiler_chunk_cap=cap)
    else:
        payload = _legacy_snapshot_payload(pathlib.Path(root_dir), work_id)
        if payload is None:
            payload = build_panorama_payload(db, rel_pipe, work_id)
    if not payload.get("book_title"):
        conn = db.read_conn()
        w = conn.execute("SELECT title FROM works WHERE work_id = ?", (work_id,)).fetchone()
        if w is not None and not payload.get("book_title"):
            payload["book_title"] = _clean_title(w["title"])

    scope_label = "已读范围" if limit_to_reading and not preview_all else "已确认全书"
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    title = _clean_title(payload.get("book_title"))
    page = (
        template.replace("/*__FONT_FACES__*/", _font_faces_css(web_dir))
        .replace("/*__TOKENS__*/", tokens_css)
        .replace("/*__COMPONENTS__*/", components_css)
        .replace("__TITLE__", _html.escape(title))
        .replace("__SCOPE_LABEL__", scope_label)
        .replace("__PREVIEW_ALL__", "true" if preview_all else "false")
        .replace("__NAV_LINKS__", _nav_links(work_id, limit_to_reading=limit_to_reading, preview_all=preview_all))
        .replace(
            '<p class="notice" id="ui-notice" role="status" hidden>__NOTICE__</p>',
            '<p class="notice" id="ui-notice" role="status" hidden></p>',
        )
        .replace("__DATA__", blob)
    )
    return page
