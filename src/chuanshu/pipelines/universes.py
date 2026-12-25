"""书系与宇宙分层契约：外部词典 配置/universes.json 加载、按关键词首次出现定主宇宙与跨界联动.

五类关系归宿：
1. 正版多次更新/未删减/加料版 → 段落级合并为 1 本正本，书系 order=100，宇宙 canonical 正传，拥有主档写入锁；
2. 单文件尾部番外/独立番外/前传续作 → 独立成书，同书系（前传 90 / 番外 101+ / 续作 110），继承宇宙；
3. 单一同人（穿成斗罗反派等）→ 独立成书 + 独立书系，挂斗罗宇宙 role='primary'，严禁改写主档；
4. 无原著底本的纯同人（四合院等）→ 各自独立成书，无主共享宇宙 canonical_work_id=NULL，不设主档强锁；
5. 跨界融合/双穿 → 独立成书 + 独立书系，按关键词首次出现位置定主宇宙 primary，其余 crossover 写入 work_universes。
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
from typing import Any

from ..paths import config_dir
from ..storage.db import utc_now_iso

CONFIG_FILENAME = "universes.json"
_DERIVATIVE_MARKERS = re.compile(r"穿越|穿成|反派|开局|同人|系统|重生|综[武漫视影]|聊天群|模拟器|双穿|融合|降临")


def default_config_path() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[3] / "配置" / CONFIG_FILENAME


def config_path(root_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    if root_dir is not None:
        return config_dir(pathlib.Path(root_dir)) / CONFIG_FILENAME
    return default_config_path()


def _empty_config() -> dict[str, Any]:
    return {"version": 1, "policy": {"canonical_master_lock": True, "fanwork_master_lock": False, "ownerless_shared_universe": True}, "universes": []}


def load_universes(root_dir: pathlib.Path | str | None = None) -> dict[str, Any]:
    """读取外置宇宙词典；界面增删直接写 JSON，不再把词典写死在 Python 代码里."""
    paths = []
    if root_dir is not None:
        paths.append(config_path(root_dir))
    paths.append(default_config_path())
    for p in paths:
        try:
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("universes"), list):
                    base = _empty_config()
                    base.update(data)
                    base.setdefault("policy", _empty_config()["policy"])
                    return base
        except (OSError, ValueError):
            continue
    return _empty_config()


def save_universes(config: dict[str, Any], root_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    p = config_path(root_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def universe_id_for(value: str) -> str:
    raw = str(value or "").strip()
    if raw.startswith("uni_") and len(raw) <= 64:
        return raw
    return "uni_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:14]


def _norm_universe(entry: dict[str, Any]) -> dict[str, Any]:
    name = str(entry.get("name") or "").strip()
    uid = str(entry.get("universe_id") or "").strip() or universe_id_for(name)
    aliases = [str(x) for x in (entry.get("aliases") or []) if str(x).strip()]
    keywords = [str(x) for x in (entry.get("keywords") or []) if str(x).strip()]
    if not keywords:
        keywords = list(aliases)
    canon_titles = [str(x).strip().strip("《》") for x in (entry.get("canon_titles") or []) if str(x).strip()]
    canon_authors = [str(x) for x in (entry.get("canon_authors") or []) if str(x).strip()]
    shared = entry.get("shared")
    if shared is None:
        shared = not canon_titles and not canon_authors
    return {
        "universe_id": uid,
        "name": name,
        "aliases": aliases,
        "keywords": keywords,
        "canon_titles": canon_titles,
        "canon_authors": canon_authors,
        "shared": bool(shared),
    }


def list_universes(root_dir: pathlib.Path | str | None = None) -> list[dict[str, Any]]:
    cfg = load_universes(root_dir)
    return [_norm_universe(u) for u in cfg.get("universes") or [] if isinstance(u, dict) and str(u.get("name") or "").strip()]


def upsert_universe(payload: dict[str, Any], root_dir: pathlib.Path | str | None = None) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("universe_name_required")
    entry = _norm_universe(payload)
    cfg = load_universes(root_dir)
    items = [u for u in cfg.get("universes") or [] if isinstance(u, dict)]
    replaced = False
    for i, u in enumerate(items):
        if str(u.get("universe_id") or universe_id_for(str(u.get("name") or ""))) == entry["universe_id"] or str(u.get("name") or "").strip() == name:
            items[i] = entry
            replaced = True
            break
    if not replaced:
        items.append(entry)
    cfg["universes"] = items
    save_universes(cfg, root_dir)
    return entry


def delete_universe(universe_id: str, root_dir: pathlib.Path | str | None = None) -> bool:
    cfg = load_universes(root_dir)
    items = [u for u in cfg.get("universes") or [] if isinstance(u, dict)]
    remain = [
        u
        for u in items
        if str(u.get("universe_id") or universe_id_for(str(u.get("name") or ""))) != universe_id
    ]
    if len(remain) == len(items):
        return False
    cfg["universes"] = remain
    save_universes(cfg, root_dir)
    return True


def find_universe_by_name(name: str, root_dir: pathlib.Path | str | None = None) -> dict[str, Any] | None:
    target = str(name or "").strip().strip("《》")
    if not target:
        return None
    for u in list_universes(root_dir):
        names = {u["name"], *u.get("aliases", [])}
        if target in names or target == u["name"].rstrip("宇宙"):
            return u
        if any(a and (a in target or target in a) for a in names):
            return u
    return None


def match_universes_by_occurrence(
    text_parts: list[str],
    root_dir: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """按关键词在 书名 → 文件名 → 开篇正文 中首次出现位置排序：最早者为主宇宙，其余为 crossover."""
    universes = list_universes(root_dir)
    hits: list[tuple[int, int, dict[str, Any]]] = []
    for u in universes:
        tokens = []
        for t in [*u.get("keywords", []), *u.get("aliases", [])]:
            t = str(t or "").strip()
            if t and t not in tokens:
                tokens.append(t)
        best_pos: int | None = None
        for part_idx, text in enumerate(text_parts):
            hay = str(text or "").casefold()
            if not hay:
                continue
            for tok in tokens:
                pos = hay.find(tok.casefold())
                if pos >= 0:
                    # 书名优先于正文：按部分序号 * 100000 + 出现位置
                    score = part_idx * 100000 + pos
                    if best_pos is None or score < best_pos:
                        best_pos = score
        if best_pos is not None:
            hits.append((best_pos, 0 if not u.get("shared") else 1, u))
    hits.sort(key=lambda x: (x[0], x[1], x[2]["universe_id"]))
    return [h[2] for h in hits]


def is_canonical_original(title: str, author: str, universe: dict[str, Any]) -> bool:
    if universe.get("shared"):
        return False
    clean_title = str(title or "").strip().strip("《》")
    if clean_title in set(universe.get("canon_titles") or []):
        return True
    authors = set(universe.get("canon_authors") or [])
    if str(author or "").strip() in authors and not _DERIVATIVE_MARKERS.search(clean_title):
        aliases = universe.get("aliases") or universe.get("keywords") or []
        return any(str(a).strip("：:") in clean_title for a in aliases)
    return False


def ensure_universe_row(conn: Any, universe: dict[str, Any]) -> dict[str, Any]:
    """确保 universes 表有该外置词典条目对应的行；共享宇宙保持 canonical_work_id=NULL."""
    uid = str(universe["universe_id"])
    now = utc_now_iso()
    row = conn.execute("SELECT * FROM universes WHERE universe_id = ?", (uid,)).fetchone()
    if row is None:
        status = "shared" if universe.get("shared") else "provisional"
        conn.execute(
            """INSERT INTO universes
               (universe_id, name, aliases_json, canonical_work_id, canonical_edition_id, series_id, status, confidence, locked, created_by, created_at, updated_at)
               VALUES (?, ?, ?, NULL, NULL, NULL, ?, ?, 0, 'universes.json', ?, ?)""",
            (
                uid,
                universe["name"],
                json.dumps(universe.get("aliases") or [], ensure_ascii=False),
                status,
                0.9 if status == "shared" else 0.8,
                now,
                now,
            ),
        )
    else:
        conn.execute(
            "UPDATE universes SET name = ?, aliases_json = ?, updated_at = ? WHERE universe_id = ?",
            (universe["name"], json.dumps(universe.get("aliases") or [], ensure_ascii=False), now, uid),
        )
        if universe.get("shared"):
            # 无主共享宇宙：不设强锁主档、没有 canonical 正传
            conn.execute(
                "UPDATE universes SET canonical_work_id = NULL, canonical_edition_id = NULL, status = 'shared', locked = 0, updated_at = ? WHERE universe_id = ?",
                (now, uid),
            )
    return dict(conn.execute("SELECT * FROM universes WHERE universe_id = ?", (uid,)).fetchone())


def shared_universe_for_series(conn: Any, series_id: str, series_name: str) -> dict[str, Any]:
    """为无原著底本的纯同人系列创造/复用无主共享宇宙（canonical_work_id=NULL）."""
    uid = "uni_shared_" + hashlib.sha256(str(series_id or series_name).encode("utf-8")).hexdigest()[:12]
    now = utc_now_iso()
    row = conn.execute("SELECT * FROM universes WHERE universe_id = ?", (uid,)).fetchone()
    if row is None:
        name = str(series_name or "共享同人").rstrip("书系")
        if not name.endswith("宇宙"):
            name = f"{name}宇宙"
        conn.execute(
            """INSERT INTO universes
               (universe_id, name, aliases_json, canonical_work_id, canonical_edition_id, series_id, status, confidence, locked, created_by, created_at, updated_at)
               VALUES (?, ?, '[]', NULL, NULL, ?, 'shared', 0.8, 0, 'shared_ownerless', ?, ?)""",
            (uid, name, series_id, now, now),
        )
        row = conn.execute("SELECT * FROM universes WHERE universe_id = ?", (uid,)).fetchone()
    return dict(row)


def apply_universe_contract(
    conn: Any,
    work: Any,
    *,
    root_dir: pathlib.Path | str | None = None,
    body_head: str = "",
    filename: str = "",
) -> dict[str, Any]:
    """依据词典和已有记录关联作品与世界观。

    返回 {"primary_universe_id", "crossover_universe_ids", "canonical_work_id", "ownerless"}。
    """
    wid = str(work["work_id"])
    series_id = str(work["series_id"] or "")
    title = str(work["title"] or "")
    author = str(work["author"] or "")
    kind = str(work["work_kind"] or "main")
    now = utc_now_iso()
    matched = match_universes_by_occurrence([title, filename, str(body_head or "")[:6000]], root_dir)
    existing_primary = str(work["universe_id"] or "")
    if not matched and not existing_primary:
        # 番外/前传/续作等未命中关键词：继承所属书系的 canonical 主宇宙
        srow = conn.execute("SELECT canonical_universe_id FROM series WHERE series_id = ?", (series_id,)).fetchone()
        s_uni = str(srow["canonical_universe_id"] or "") if srow else ""
        if s_uni:
            urow = conn.execute("SELECT * FROM universes WHERE universe_id = ?", (s_uni,)).fetchone()
            if urow is not None:
                try:
                    aliases_u = json.loads(urow["aliases_json"] or "[]")
                except ValueError:
                    aliases_u = []
                matched = [
                    {
                        "universe_id": s_uni,
                        "name": str(urow["name"] or s_uni),
                        "aliases": aliases_u,
                        "keywords": aliases_u,
                        "canon_titles": [],
                        "canon_authors": [],
                        "shared": str(urow["status"] or "") == "shared",
                    }
                ]
    if existing_primary:
        # 尊重已有/人工绑定的主宇宙：若在命中列表里则置顶；不在则把它作为主宇宙保留，其余命中退为 crossover
        hit_cfg = next((u for u in matched if u["universe_id"] == existing_primary), None)
        if hit_cfg is not None:
            matched = [hit_cfg] + [u for u in matched if u["universe_id"] != existing_primary]
        else:
            row_ex = conn.execute("SELECT * FROM universes WHERE universe_id = ?", (existing_primary,)).fetchone()
            if row_ex is not None:
                try:
                    aliases_ex = json.loads(row_ex["aliases_json"] or "[]")
                except ValueError:
                    aliases_ex = []
                matched = [
                    {
                        "universe_id": existing_primary,
                        "name": str(row_ex["name"] or existing_primary),
                        "aliases": aliases_ex,
                        "keywords": aliases_ex,
                        "canon_titles": [],
                        "canon_authors": [],
                        "shared": str(row_ex["status"] or "") == "shared",
                    },
                    *matched,
                ]
    if not matched:
        # 纯同人无原著底本：建无主共享宇宙，不设主档强锁
        if kind in ("fanwork", "rewrite", "reskin") or str(work["continuity_lane"] or "") == "parallel":
            series_row = conn.execute("SELECT name FROM series WHERE series_id = ?", (series_id,)).fetchone()
            uni = shared_universe_for_series(conn, series_id, str(series_row["name"] if series_row else title))
            conn.execute(
                "INSERT OR REPLACE INTO work_universes(work_id, universe_id, role) VALUES (?, ?, 'primary')",
                (wid, uni["universe_id"]),
            )
            conn.execute("UPDATE works SET universe_id = ?, canonical_work_id = NULL, updated_at = ? WHERE work_id = ?", (uni["universe_id"], now, wid))
            return {
                "primary_universe_id": uni["universe_id"],
                "crossover_universe_ids": [],
                "canonical_work_id": "",
                "ownerless": True,
            }
        return {"primary_universe_id": existing_primary, "crossover_universe_ids": [], "canonical_work_id": "", "ownerless": False}

    primary_cfg = matched[0]
    crossover_cfgs = matched[1:4]
    ownerless = bool(primary_cfg.get("shared"))
    primary_row = ensure_universe_row(conn, primary_cfg)
    primary_uid = str(primary_row["universe_id"])
    conn.execute("INSERT OR REPLACE INTO work_universes(work_id, universe_id, role) VALUES (?, ?, 'primary')", (wid, primary_uid))
    conn.execute("UPDATE works SET universe_id = ?, updated_at = ? WHERE work_id = ?", (primary_uid, now, wid))
    if series_id:
        conn.execute(
            "UPDATE series SET canonical_universe_id = ? WHERE series_id = ? AND (canonical_universe_id IS NULL OR canonical_universe_id = '')",
            (primary_uid, series_id),
        )
    crossover_ids: list[str] = []
    for cfg in crossover_cfgs:
        row = ensure_universe_row(conn, cfg)
        cid = str(row["universe_id"])
        if cid == primary_uid:
            continue
        conn.execute("INSERT OR REPLACE INTO work_universes(work_id, universe_id, role) VALUES (?, ?, 'crossover')", (wid, cid))
        crossover_ids.append(cid)

    canonical_work_id = ""
    # 只有正版原著才能扶正为宇宙 canonical 正传并拿到 character_masters 写入锁
    if not ownerless and is_canonical_original(title, author, primary_cfg) and kind in ("main", "prequel", "sequel", "extra", "spinoff"):
        conn.execute(
            """UPDATE universes SET canonical_work_id = ?, canonical_edition_id = ?, series_id = ?,
               status = 'canonical', confidence = 1.0, locked = 1, updated_at = ? WHERE universe_id = ?""",
            (wid, work["active_edition_id"], series_id, now, primary_uid),
        )
        canonical_work_id = wid
    else:
        row = conn.execute("SELECT canonical_work_id FROM universes WHERE universe_id = ?", (primary_uid,)).fetchone()
        canonical_work_id = str(row["canonical_work_id"] or "") if row else ""
    conn.execute("UPDATE works SET canonical_work_id = ? WHERE work_id = ?", (canonical_work_id or None, wid))
    return {
        "primary_universe_id": primary_uid,
        "crossover_universe_ids": crossover_ids,
        "canonical_work_id": canonical_work_id,
        "ownerless": ownerless,
    }


def series_order_for(kind: str, index_within_kind: int = 0) -> int:
    """书系内排序契约：前传 90 / 正传 100 / 番外 101+ / 续作 110."""
    k = str(kind or "main")
    if k == "prequel":
        return 90 + max(0, int(index_within_kind))
    if k == "main":
        return 100
    if k == "extra":
        return 101 + max(0, int(index_within_kind))
    if k == "sequel":
        return 110 + max(0, int(index_within_kind))
    if k == "spinoff":
        return 120 + max(0, int(index_within_kind))
    if k in ("rewrite", "reskin", "fanwork"):
        return 100 + max(0, int(index_within_kind))
    return 100 + max(0, int(index_within_kind))
