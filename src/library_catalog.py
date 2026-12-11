# -*- coding: utf-8 -*-
"""书架数据汇总层：把 `输出/` 下的产物算成 `前端展示/books.json`。

职责（`文档/数据契约-v1.md §二`）：
    读 `输入/*.txt`、`输出/<书>/`、`标签/打标结果明细.jsonl`，算出各阶段状态、
    进度、人物/关系摘要与筛选标签。**不调模型、不写 `输出/`、不复制生成逻辑。**

阶段状态和顺序见 STATES 和 STAGE_ORDER。

四个容易静默出错的点（都在真实产物上核过）：

1. **书 ID 取文件名/目录名**，`《北岸来信》` 带书名号；`title` 才去书名号。
   改名 = 换书，所以不能拿 `book_title`（工作标题）当 ID。
2. **进度 = `read_progress`（正文 ≥130 字）÷ `plan.chunks`**，不数
   `<!-- chunk -->` 的个数——标记写了但正文没写成的片必须算没跑。
3. **`耗时质量.jsonl` 按 `chunk` 去重取最后一条**。重写会追加行：
   山口邮局 18 行只有 15 片，不去重 `ok` 会算成 18。
4. **jsonl 的 `chunk` 和 md 标记是 0 基**，`失败片.log` 是 1 基。
   内部一律用 0 基，出 `failed_chunks` 时 +1 给人看。

还有两条边界要记住：

- `plan.json` 丢了**不许重算**，`split` 报 failed 并带 4002（片号会漂移，不报错）。
- 零条关系可作为有效产物，完成度按解说来源覆盖范围判断。

已知缺口（写在这里，免得下一个人以为是 bug）：

- 阶段开关由加工入口执行，目录只汇总已存在的产物和任务。
- 从 `main.py` 菜单起的批只写 `输出/.running`（PID），不带书名，认不出是哪本。
  只有经 `task_runner` 起的任务才有 `输出/.task.json` 的书名，才可能显示 `running`。

跑法：

    python src/library_catalog.py            # 写 前端展示/books.json
    python src/library_catalog.py --print    # 只打印到 stdout，不写盘
    python src/library_catalog.py --check    # 校验现有 books.json，不重算
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import bookinfo
import config
import art_assets
import narrative_scope
from relationship_kind import classify_links
from process_utils import pid_alive as _pid_alive
from process_utils import lock_pids
from urllib.parse import quote

SCHEMA_VERSION = 1
CATALOG_VERSION = "2"          # 增加人物档案阶段和 partial 状态

STAGE_ORDER = ("raw", "split", "tag", "recap", "graph", "dossier", "cover", "immersive")
STAGE_NAMES = {
    "raw": "原始", "split": "切章", "tag": "打标", "recap": "解说",
    "graph": "关系", "dossier": "档案", "cover": "封面", "immersive": "沉浸页",
}
STATES = frozenset({
    "completed", "running", "queued", "pending", "failed", "partial", "partial_failed", "stale",
})
PROGRESS_MIN = bookinfo.PROGRESS_MIN      # 130，与断点续跑同一个口径
DEFAULT_AVG_SEC = 45.5        # 历史样本均值，只在本任务还没跑过任何片时给 ETA 兜底

HIDDEN_MARK = "_AB_"          # A/B 实验目录，默认隐藏
PLAN_MISSING_CODE = 4002      # plan.json 缺失，不许重算

# 纯装饰色：数据契约里这几项都不是必填。按题材给一套默认，books_meta.json 可覆盖。
REALM_STYLE = {
    "literary": {
        "accentGlow": "#d4b483",
        "auraPrimary": "rgba(212,180,131,0.22)",
        "auraSecondary": "rgba(94,158,255,0.14)",
        "placeholderGradient": "linear-gradient(135deg,#24190f 0%,#3d2817 48%,#0d121d 100%)",
    },
    "webnovel": {
        "accentGlow": "#5e9eff",
        "auraPrimary": "rgba(94,158,255,0.22)",
        "auraSecondary": "rgba(212,180,131,0.14)",
        "placeholderGradient": "linear-gradient(135deg,#0d1526 0%,#17263d 48%,#0a0f18 100%)",
    },
}

CHANNEL_SHORT = {"严肃文学与纯文学": "严肃文学"}
LITERARY_CHANNELS = {"严肃文学与纯文学"}


# ---------------------------------------------------------------- 小工具

def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def mb_label(nbytes: int) -> str:
    return f"{nbytes / 1048576:.1f}MB"


def word_label(n: int) -> str:
    """字数标签：12000 → '1.2万字'，800 → '800字'。"""
    if n >= 10000:
        return f"{n / 10000:.1f}万字"
    return f"{n}字"


def detect_text(path: Path):
    """返回 (编码, 文本, 字节数)；编码认不出时编码为 None。

    顺序不能反：gb18030 几乎能解码任何字节，放前面会把 utf-8 也认成 gb18030。
    """
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None, "", 0
    text, encoding = bookinfo.decode_text(raw)
    return encoding, text or "", len(raw)


def count_chars(text: str) -> int:
    """正文口径字数：去掉所有空白后的字符数（与打标脚本的 total_chars 同量级）。"""
    return sum(1 for ch in text if not ch.isspace())


def count_chapters(text: str) -> int:
    return len(bookinfo.parse(text.splitlines()))


def chapter_summary(text: str) -> tuple[int, str]:
    count = 0
    units = set()
    for line in text.splitlines():
        match = bookinfo.PAT_CH.match(line)
        if match:
            count += 1
            nested = bookinfo.PAT_CH.match(line[match.end():]) if match[2] == "卷" else None
            units.add(nested[2] if nested else match[2])
    return count, next(iter(units)) if len(units) == 1 else ""


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_jsonl(path) -> list:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def write_json_atomic(path: Path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------- 产物解析

def recap_stats(records: list) -> dict:
    """按 chunk 去重取最后一条，算 ok / failed / 中位分 / 耗时。"""
    latest = {}
    for rec in records:
        try:
            chunk = int(rec.get("chunk"))
        except (TypeError, ValueError):
            continue
        latest[chunk] = rec          # 后写的覆盖先写的：重写记录才是现状
    ok = {c for c, r in latest.items() if r.get("status") == "ok"}
    bad = {c for c, r in latest.items() if r.get("status") != "ok"}
    scores = [float(r["score"]) for c, r in latest.items()
              if c in ok and isinstance(r.get("score"), (int, float))]
    elapsed = sum(float(r.get("elapsed_sec") or 0) for c, r in latest.items() if c in ok)
    return {
        "rows": len(records),
        "chunks": len(latest),
        "ok": ok,
        "failed": bad,
        "median_score": round(statistics.median(scores), 1) if scores else None,
        "elapsed_sec": int(round(elapsed)),
    }


def failed_chunks(records: list) -> list:
    """当前仍失败的片，给 process.json 的失败台账用。片号对外 +1。"""
    stats = recap_stats(records)
    out = []
    for chunk in sorted(stats["failed"]):
        rec = next((r for r in reversed(records)
                    if str(r.get("chunk")) == str(chunk)), {})
        score = rec.get("score")
        out.append({
            "chunk": chunk + 1,                       # 0 基 → 1 基
            "reason": str(rec.get("reason") or "未通过质量检查"),
            "score": int(score) if isinstance(score, (int, float)) else None,
            "at": rec.get("time"),
        })
    return out


def read_job_state(out_dir: Path) -> dict:
    """读 `输出/.task.json`（task_runner 写的队列状态）；没有就是空状态。"""
    data = load_json(Path(out_dir) / ".task.json")
    if not isinstance(data, dict):
        return {"current": None, "queue": []}
    return {"current": data.get("current"), "queue": data.get("queue") or []}


def read_lock_pid(out_dir: Path) -> int:
    owner, worker = lock_pids(Path(out_dir) / ".running")
    return worker if worker and _pid_alive(worker) else owner


def find_tag_record(book_id: str, records: list):
    """按 `输入` 文件名认书：`《北岸来信》.txt` → 书 ID `《北岸来信》`。

    文件名是唯一真相；`book_title` 是模型给的工作标题，可能重名，只做兜底。
    """
    for rec in reversed(records):
        stem = Path(str(rec.get("file_name") or "")).stem
        if stem == book_id:
            return rec
    return None


def channel_short(channel: str) -> str:
    channel = str(channel or "").strip()
    return CHANNEL_SHORT.get(channel, channel)


def realm_of(tag: dict) -> str:
    return "literary" if str(tag.get("channel") or "") in LITERARY_CHANNELS else "webnovel"


def tags_of(tag_record) -> list:
    """展示标签 = 频道简称 + 一级题材 + 最多 3 个剧情引擎。去重保序。"""
    if not tag_record:
        return ["未分类"]
    tag = tag_record.get("tags") or {}
    out = []
    short = channel_short(tag.get("channel"))
    if short:
        out.append(short)
    genre = tag.get("primary_genre")
    if isinstance(genre, str) and genre and not genre.startswith("不适用"):
        out.append(genre)
    for item in tag.get("plot_tropes") or []:
        if item:
            out.append(str(item))
    seen, uniq = set(), []
    for t in out:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq or ["未分类"]


def joined(value) -> str:
    if isinstance(value, (list, tuple)):
        return " | ".join(str(v) for v in value if v)
    return str(value or "")


def book_display(book_id, meta=None):
    """从文件名取展示名和作者，保留书 ID 作为请求及存档键。"""
    meta = meta or {}
    text = book_id.strip()
    marks = []
    prefix = re.compile(r"^[\[【(（]\s*([^\]】)）]{1,12})\s*[\]】)）]\s*")
    while match := prefix.match(text):
        marks.append(match[1].strip())
        text = text[match.end():]
    titled = re.fullmatch(r"(.*?)\s*作\s*者\s*[:：]\s*(.+)", text)
    author = str(meta.get("author") or (titled[2] if titled else "")).strip()
    if titled:
        text = titled[1].strip()
    text = re.sub(r"\s*[（(][^）)]*(?:全本|完结|精校|校对|未删节|完整版)[^）)]*[）)]\s*$", "", text)
    text = re.sub(r"\s*[（(]\s*(?:www\.|m\.)?[\w-]+\.(?:com|net|org|cn|cc|txt)\s*[）)]\s*$", "", text, flags=re.I)
    # 下载站常把站点名贴在书名后：`《山谷航线》_example.org`，UI 上不该出现
    text = re.sub(r"[_\-]+\s*(?:www\.|m\.)?[\w-]+\.(?:com|net|org|cn|cc|txt)\s*$", "", text, flags=re.I)
    text = re.sub(r"\s*\d+\s*[-~—]\s*\d+\s*[章节回卷集].*$", "", text)
    text = re.sub(r"\s*(?:全本|未完结|完结|精校版|校对版|后记|连载中)\s*$", "", text).strip()
    title = str(meta.get("title") or text or book_id).strip()
    title = title[1:-1].strip() if title.startswith("《") and title.endswith("》") else title
    return {"title": title or book_id, "author": author, "marks": marks}


def characters_from(nodes: list, limit: int = 6) -> list:
    """人物摘要：按 weight 前 6。`nodes[]` 没有 name，显示用 short_name。

    没有 `name` 是已知数据形状（状态机 §六·2），短路名适合卡片小字；
    全名在 `id` 里，等 dossier_adapter 再补。
    """
    ranked = sorted(nodes or [],
                    key=lambda n: (-(n.get("weight") or 0), str(n.get("id") or "")))
    out = []
    for node in ranked[:limit]:
        parts = [str(p).strip(" 。；，、\t") for p in (node.get("stage_bio") or []) if p]
        parts = [p for p in dict.fromkeys(parts) if p]
        bio = "；".join([parts[0], parts[-1]]) if len(parts) > 1 else (parts[0] if parts else "")
        if len(bio) > 60:
            bio = bio[:60] + "…"
        out.append({
            "name": str(node.get("short_name") or node.get("id") or ""),
            "role": str(node.get("role") or ""),
            "bio": bio,
            "weight": node.get("weight") if isinstance(node.get("weight"), int) else 0,
        })
    return out


def relations_from(links: list) -> list:
    """取有关系的中间一幕作为书架摘要。"""
    out = []
    for link in links or []:
        phases = [p for p in link.get("phases") or [] if p["kind"] != "none"]
        if not phases:
            continue
        mid = phases[len(phases) // 2]
        out.append({
            "source": str(link.get("source") or ""),
            "target": str(link.get("target") or ""),
            "label": str(mid.get("label") or ""),
            "kind": str(mid.get("kind") or ""),
        })
    return out


# ---------------------------------------------------------------- 阶段状态

def stage(stage_id: str, state: str, detail: str, durationSec=None, **extra) -> dict:
    assert state in STATES, state
    row = {"id": stage_id, "name": STAGE_NAMES[stage_id],
           "state": state, "detail": detail, "durationSec": durationSec}
    row.update(extra)
    return row


def stage_raw(txt_path: Path):
    """原文：存在 + 编码可识 / 编码失败 / 缺失。返回 (阶段, 元信息)。"""
    meta = {"encoding": None, "chars": 0, "chapters": 0, "bytes": 0}
    if not Path(txt_path).exists():
        return stage("raw", "pending", "原文缺失"), meta
    enc, text, size = detect_text(txt_path)
    if enc is None:
        meta["bytes"] = size
        return stage("raw", "failed", "编码无法识别"), meta
    chapters, unit = chapter_summary(text)
    meta.update(encoding=enc, chars=count_chars(text), chapters=chapters, chapterUnit=unit, bytes=size)
    detail = f"{chapters} {unit or '个章节'} · {mb_label(size)} · {enc}" if chapters \
        else f"{mb_label(size)} · {enc}"
    return stage("raw", "completed", detail), meta


def stage_split(plan_path: Path, md_exists: bool):
    """切章：plan.json 是片号的唯一真相，丢了只能报错，不能重算。"""
    plan = load_json(plan_path) if Path(plan_path).exists() else None
    if Path(plan_path).exists():
        chunks = plan.get("chunks") if isinstance(plan, dict) else None
        if not isinstance(chunks, list) or not chunks:
            return stage("split", "failed",
                         f"切片计划损坏（{PLAN_MISSING_CODE}），不能重算")
        return stage("split", "completed", f"{len(chunks)} 片")
    if md_exists:
        return stage("split", "failed",
                     f"切片计划缺失（{PLAN_MISSING_CODE}）：不能重算，片号会漂移")
    return stage("split", "pending", "未切片")


def stage_tag(tag_record, taxonomy: dict):
    """打标：看明细 jsonl 里这本书的 16 维是否齐全，detail 带词表版本。"""
    if not tag_record:
        return stage("tag", "pending", "未打标")
    tag = tag_record.get("tags") or {}
    dims = list((taxonomy or {}).get("dimensions") or {})
    missing = [k for k in dims if k not in tag or tag.get(k) in ("", None)]
    duration = (tag_record.get("meta") or {}).get("elapsed_sec")
    duration = int(round(duration)) if isinstance(duration, (int, float)) else None
    # taxonomy.json 是输入配置，字段名照它的原样（snake_case），不跟 API 契约走
    version = (taxonomy or {}).get("schema_version") or "?"
    detail_tail = f" (taxonomy v{version})"
    if missing:
        return stage("tag", "partial_failed", f"缺 {len(missing)} 个维度", duration)
    detail = f"{channel_short(tag.get('channel'))} · {tag.get('primary_genre') or '—'}{detail_tail}"
    return stage("tag", "completed", detail, duration)


def stage_recap(total, done: int, stats: dict, job: dict, lock_pid: int):
    """解说：最复杂的一个，判定顺序照状态机 §3.5。"""
    counts = {
        "total": int(total or 0),
        "ok": len(stats["ok"]),
        "failed": len(stats["failed"]),
    }
    cur = job.get("current") or {}
    running_here = (cur.get("book") == job.get("book_id")
                    and (cur.get("action") or "recap") == "recap"
                    and cur.get("state") == "running" and _pid_alive(lock_pid))
    queued_here = any(q.get("book") == job.get("book_id") and q.get("state") == "queued"
                      and (q.get("action") or "recap") == "recap"
                      for q in job.get("queue") or [])
    sec_per_chunk = round(stats["elapsed_sec"] / counts["ok"], 1) if counts["ok"] else None
    eta = 0
    current_chunk = None
    if running_here:
        current_chunk = cur.get("chunk_no")
        remaining = max(0, counts["total"] - done)
        eta = cur.get("eta_sec")
        if eta is None and cur.get("chunk_planned") is None and not (cur.get("args") or {}).get("only") \
                and not (cur.get("args") or {}).get("chunks"):
            eta = int(round((sec_per_chunk or DEFAULT_AVG_SEC) * remaining))
        state, detail = "running", f"正在跑第 {current_chunk} 片" if current_chunk \
            else "正在跑"
    elif queued_here:
        state, detail = "queued", "排队中"
    elif total is None:
        state, detail = "pending", "缺切片计划，进度无法计算"
    elif done == 0:
        state, detail = "pending", "未开始"
    elif done >= total and not counts["failed"]:
        state, detail = "completed", f"{done}/{total} 片 · 0 失败"
    elif counts["failed"]:
        state, detail = "partial_failed", f"{done}/{total} 片 · 失败 {counts['failed']}"
    else:
        state, detail = "partial_failed", f"{done}/{total} 片 · 未跑完"
    return stage("recap", state, detail, stats["elapsed_sec"] or None,
                 counts=counts, avgScore=stats["median_score"],
                 secPerChunk=sec_per_chunk, etaSec=eta,
                 currentChunk=current_chunk)


def product_scope(path, data, recap_path, current):
    """旧产物仅在早于它的解说仍可核对时沿用当前片数。"""
    source = data.get('coverage')
    if 'coverage' in data:
        if not isinstance(source, dict) or 'total' not in source:
            return None, False
        done, total = source.get('done'), source['total']
        if (type(done) is not int or done < 0
                or (total is not None and (type(total) is not int or total < 1 or total < done))):
            return None, False
        changed = bool(current and (
            source.get('digest') != current['digest'] or source['total'] != current['total']))
        return source, changed
    try:
        changed = recap_path.stat().st_mtime_ns > path.stat().st_mtime_ns
    except OSError:
        return None, False
    return (None if changed else current), changed


def scoped_stage(stage_id, detail, scope, changed=False, incomplete=False):
    state = 'stale' if changed else 'partial' if incomplete or narrative_scope.unresolved(scope) else 'completed'
    if state != 'completed':
        detail += f' · {narrative_scope.describe(scope)}'
    if changed:
        detail += ' · 来源已更新，待重建'
    coverage = {k: scope[k] for k in ('done', 'total')} if scope else None
    return stage(stage_id, state, detail, coverage=coverage)


def stage_graph(t_path: Path, md: Path, current):
    data = load_json(t_path) if Path(t_path).exists() else None
    if not Path(t_path).exists():
        return stage("graph", "pending", "未提取"), data
    if not isinstance(data, dict):
        return stage("graph", "failed", "关系数据损坏"), None
    from character_data import public_graph
    visible = public_graph(data)
    nodes = visible["nodes"]
    links = visible["links"]
    if len(nodes) < 3:
        return stage("graph", "failed",
                     f"人物过少（{len(nodes)} 人），已拒绝生成"), data
    scope, changed = product_scope(t_path, data, md, current)
    return scoped_stage('graph', f'{len(nodes)} 人 · {len(links)} 关系', scope, changed), data


def stage_dossier(path, graph_path, graph, graph_stage, md, current):
    if not path.is_file():
        return stage('dossier', 'pending', '待生成人物档案')
    data = load_json(path)
    if not isinstance(data, dict) or not isinstance(data.get('characters'), list):
        return stage('dossier', 'failed', '人物档案数据损坏')
    from character_data import is_pet, public_graph
    pets = {p.get('id') for p in (graph or {}).get('nodes') or [] if isinstance(p, dict) and is_pet(p)}
    people = [p for p in data['characters'] if isinstance(p, dict)
              and p.get('id') and p['id'] not in pets and not is_pet(p)]
    ready = {p['id'] for p in people if p.get('status') in ('ok', 'partial') or
             not p.get('status') and p.get('surface')}
    expected = {p['id'] for p in public_graph(graph or {})['nodes']}
    scope, changed = product_scope(path, data, md, current)
    if data.get('graphDigest') and graph is not None:
        changed |= data['graphDigest'] != narrative_scope.fingerprint(graph)
    else:
        try:
            changed |= graph_path.stat().st_mtime_ns > path.stat().st_mtime_ns
        except OSError:
            pass
    graph_scope = graph_stage.get('coverage')
    if not graph_scope:
        scope = None
    elif scope and graph_scope['done'] < scope['done']:
        scope = graph_scope
    changed |= graph_stage['state'] == 'stale'
    return scoped_stage('dossier', f'{len(ready)}/{len(expected | ready)} 人档案', scope, changed,
                        not ready or not expected.issubset(ready) or any(p.get('status') == 'partial' for p in people))


def cover_asset(book_id: str, title: str, covers_dir: Path, out_dir: Path):
    directory, manifest = art_assets.load(book_id, out_dir)
    if directory and art_assets.image_record(directory, manifest.get("cover")):
        return (art_assets.image_url(book_id, "theme"),
                stage("cover", "completed", "封面已生成", assetReady=True, assetSource="generated", generationSupported=True))
    for name in dict.fromkeys((book_id, title)):
        path = Path(covers_dir) / f"{name}_16x9.webp"
        if path.is_file():
            return (f"./assets/covers/{path.name}",
                    stage("cover", "completed", "封面可用 · 手工导入", assetReady=True, assetSource="imported", generationSupported=True))
    return "", stage("cover", "pending", "尚无封面", assetReady=False, assetSource=None, generationSupported=True)


def cover_gallery(covers_dir=None, limit=8):
    """开屏粒子素材：封面目录里现成的图，按文件名排序，最多 limit 张。

    只读盘，不判断图片内容；页面自己负责把图算成粒子世界。
    目录不存在或读不了就返回空列表，页面会退回内置场景。
    """
    directory = Path(covers_dir or config.COVERS_DIR)
    try:
        paths = sorted(p for p in directory.iterdir()
                       if p.is_file() and p.suffix.lower() in (".webp", ".png", ".jpg", ".jpeg"))
    except OSError:
        return []
    items = []
    for path in paths[:limit]:
        name = path.stem
        if name.endswith("_16x9"):
            name = name[: -len("_16x9")]
        items.append({"url": f"./assets/covers/{path.name}", "name": name})
    return items


def stage_immersive(book_id: str, frontend_dir: Path, t_path: Path, graph, dossier):
    shared = Path(frontend_dir) / "immersive" / "index.html"
    page = shared
    if not shared.is_file():
        page = Path(frontend_dir) / "immersive" / book_id / "index.html"
        if not page.is_file():
            return stage("immersive", "pending", "未生成"), page
        if t_path.is_file() and t_path.stat().st_mtime_ns > page.stat().st_mtime_ns:
            return stage("immersive", "stale", "人物资料已更新，待重建"), page
    incomplete = graph['state'] != 'completed' or dossier['state'] != 'completed'
    stale = [row for row in (graph, dossier) if row['state'] == 'stale']
    scope = dossier.get('coverage') if dossier['state'] != 'pending' else graph.get('coverage')
    if stale and any(not row.get('coverage') for row in stale):
        scope = None
    detail = '沉浸页可打开'
    if incomplete and not stale:
        detail += ' · 人物资料待补齐'
    return scoped_stage('immersive', detail, scope, changed=bool(stale), incomplete=incomplete), page


# ---------------------------------------------------------------- 汇总

def build_book(book_id: str, *, root: Path, out_dir: Path, frontend_dir: Path,
               covers_dir: Path, tag_record, taxonomy: dict, meta: dict,
               job: dict, lock_pid: int, tag_override=None) -> dict:
    display = book_display(book_id, meta)
    title = display["title"]
    txt = Path(root) / f"{book_id}.txt"
    md = Path(out_dir) / book_id / f"{book_id}_解说.md"
    if not md.exists():
        alt = sorted((Path(out_dir) / book_id).glob("*_解说.md"))
        md = alt[0] if alt else md
    plan = Path(str(md) + ".plan.json")
    t_path = Path(out_dir) / book_id / "人物关系-多幕.json"

    raw_stage, raw_meta = stage_raw(txt)

    plan_data = load_json(plan) if plan.exists() else None
    total = len(plan_data["chunks"]) if isinstance(plan_data, dict) \
        and isinstance(plan_data.get("chunks"), list) and plan_data["chunks"] else None

    md_text = md.read_text(encoding="utf-8", errors="ignore") if md.exists() else ""
    written = bookinfo.read_progress(md_text)
    scope = narrative_scope.snapshot(md, md_text, total, progress=written)
    done = scope['done'] if scope else 0
    stats = recap_stats(load_jsonl(Path(md).parent / "耗时质量.jsonl"))
    stats["failed"] -= written.keys()

    graph_stage, graph_data = stage_graph(t_path, md, scope)
    dossier_stage = stage_dossier(t_path.with_name('人物档案.json'), t_path, graph_data, graph_stage, md, scope)
    immersive_stage, page = stage_immersive(book_id, frontend_dir, t_path, graph_stage, dossier_stage)
    tag = (tag_record or {}).get("tags") or {}

    chapters = raw_meta["chapters"] or int((tag_record or {}).get("meta", {}).get("chapter_count") or 0)
    char_count = raw_meta["chars"] or int((tag_record or {}).get("meta", {}).get("total_chars") or 0)
    realm = realm_of(tag) if tag_record else "literary"
    style = dict(REALM_STYLE[realm])
    style.update({k: v for k, v in meta.items()
                  if k in ("accentGlow", "auraPrimary", "auraSecondary", "placeholderGradient")
                  and isinstance(v, str) and v})

    cover, cover_stage = cover_asset(book_id, title, covers_dir, out_dir)

    chunks = {
        "total": int(total or 0),
        "done": done,
        "failed": len(stats["failed"]),
    }

    job_here = dict(job, book_id=book_id)
    book = {
        "id": book_id,
        **display,
        "completedChunks": sorted(i + 1 for i in written if not total or i < total),
        "subtitle": str((graph_data or {}).get("book_title") or ""),
        "realm": realm,
        "protagonist": str((graph_data or {}).get("protagonist_name") or "—"),
        "tags": list(tag_override) if isinstance(tag_override, list) and tag_override else tags_of(tag_record),
        "tone": joined(tag.get("tone_style")),
        "mood": joined(tag.get("content_warnings")),
        "wordCount": word_label(char_count) if char_count else "",
        "wordCountNum": int(char_count or -1),
        "chapters": int(chapters or 0),
        "chapterUnit": raw_meta.get("chapterUnit", ""),
        "logline": str(meta.get("logline") or ""),
        "hookBadge": str(meta.get("hookBadge") or ""),
        "cover": cover,
        "artwork": cover,
        "accentGlow": style["accentGlow"],
        "auraPrimary": style["auraPrimary"],
        "auraSecondary": style["auraSecondary"],
        "placeholderGradient": style["placeholderGradient"],
        "spineNo": "",                       # build_catalog 统一编
        "rank": 0,
        "addedOrder": 0,
        "detailReady": (Path(frontend_dir) / "immersive" / "index.html").is_file() or page.is_file(),
        "detailUrl": (f"/immersive/index.html?book={quote(book_id, safe='')}"
                      if (Path(frontend_dir) / "immersive" / "index.html").is_file()
                      else f"./immersive/{quote(book_id, safe='')}/index.html" if page.is_file() else ""),
        "graphUrl": f"/graphs/{quote(book_id, safe='')}" if (t_path.parent / "人物全景图-多幕.html").is_file() else "",
        "hasSource": raw_stage["state"] == "completed",
        "relationCount": len((graph_data or {}).get("links") or []),
        "progressPct": round(done / total * 100) if total else 0,
        "chunks": chunks,
        "stages": [
            raw_stage,
            stage_split(plan, md.exists()),
            stage_tag(tag_record, taxonomy),
            stage_recap(total, done, stats, job_here, lock_pid),
            graph_stage,
            dossier_stage,
            cover_stage,
            immersive_stage,
        ],
        "characters": characters_from((graph_data or {}).get("nodes") or []),
        "relations": relations_from(classify_links((graph_data or {}).get("links"))),
    }
    for row in book["stages"]:
        if row["id"] not in ("tag", "graph", "dossier"):
            continue
        cur = job.get("current") or {}
        if cur.get("book") == book_id and cur.get("action") == row["id"] and cur.get("state") in ("running", "cancelling") and _pid_alive(lock_pid):
            row.update(state="running", detail="正在取消" if cur.get("state") == "cancelling" else "正在加工")
        elif any(t.get("book") == book_id and t.get("action") == row["id"] and t.get("state") == "queued" for t in job.get("queue") or []):
            row.update(state="queued", detail="排队中")
    import book_manifest
    book["stages"] = book_manifest.overlay_stages(book_id, book["stages"],
                                                   root=root, out_dir=out_dir)
    return book


def discover_books(root: Path, out_dir: Path):
    """书目来源 = 输入/*.txt ∪ 输出/*/。返回 (书 ID 列表, 被隐藏的目录名)。"""
    ids = []
    root, out_dir = Path(root), Path(out_dir)
    if root.exists():
        ids += [p.stem for p in sorted(root.glob("*.txt"))]
    hidden = []
    if out_dir.exists():
        for d in sorted(out_dir.iterdir()):
            if not d.is_dir():
                continue
            if HIDDEN_MARK in d.name or d.name.startswith("."):
                hidden.append(d.name)
                continue
            if d.name not in ids:
                ids.append(d.name)
    return [i for i in dict.fromkeys(ids)], hidden


def build_catalog(root=None, out_dir=None, tags_dir=None, frontend_dir=None,
                  covers_dir=None, taxonomy_path=None, meta_path=None, book_tags_path=None,
                  job_state: dict = None, include_hidden: bool = False, only_book=None) -> dict:
    """算一份 books.json；所有路径都可注入，便于测试。

    include_hidden=True 时把 _AB_ 实验目录也当作书排进书架（设置页「显示实验目录」）。
    """
    root = Path(root or config.ROOT)
    out_dir = Path(out_dir or config.OUT_DIR)
    tags_dir = Path(tags_dir or config.TAGS_DIR)
    frontend_dir = Path(frontend_dir or config.FRONTEND_DIR)
    covers_dir = Path(covers_dir or config.COVERS_DIR)
    taxonomy_path = Path(taxonomy_path or config.TAXONOMY_JSON)
    meta_path = Path(meta_path or config.BOOKS_META)
    book_tags_path = Path(book_tags_path or config.BOOK_TAGS)

    taxonomy = load_json(taxonomy_path) or {}
    meta_all = (load_json(meta_path) or {}).get("books") or {}
    tag_overrides = (load_json(book_tags_path) or {}).get("books") or {}
    tag_records = load_jsonl(tags_dir / "打标结果明细.jsonl")
    job = job_state if job_state is not None else read_job_state(out_dir)
    lock_pid = read_lock_pid(out_dir)

    ids, hidden = discover_books(root, out_dir)
    if include_hidden:
        ids = list(dict.fromkeys(list(ids) + list(hidden)))
    if only_book is not None:
        ids = [book_id for book_id in ids if book_id == only_book]
    books = []
    for book_id in ids:
        books.append(build_book(
            book_id, root=root, out_dir=out_dir, frontend_dir=frontend_dir,
            covers_dir=covers_dir,
            tag_record=find_tag_record(book_id, tag_records),
            tag_override=(tag_overrides.get(book_id) or {}).get("tags") or [],
            taxonomy=taxonomy, meta=meta_all.get(book_id) or {},
            job=job, lock_pid=lock_pid,
        ))

    # 排架：rank 按字数从大到小，added_order 按原文时间从早到晚。
    by_size = sorted(books, key=lambda b: (-(b["wordCountNum"] or 0), b["id"]))
    for i, book in enumerate(by_size, start=1):
        book["rank"] = i
        book["spineNo"] = f"{i:02d}"
    def _added_at(book):
        src = root / f"{book['id']}.txt"
        try:
            return src.stat().st_mtime
        except OSError:
            return float("inf")            # 没有原文的排最后，别和真书抢位置

    by_time = sorted(books, key=lambda b: (_added_at(b), b["id"]))
    for i, book in enumerate(by_time, start=1):
        book["addedOrder"] = i

    counter, first_seen = {}, {}
    for i, book in enumerate(by_size):
        for tag in book["tags"]:
            counter[tag] = counter.get(tag, 0) + 1
            first_seen.setdefault(tag, i)
    filter_tags = sorted(counter, key=lambda t: (-counter[t], first_seen[t]))

    return {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": now_iso(),
        "catalogVersion": CATALOG_VERSION,
        "books": by_size,
        "filterTags": filter_tags,
        "hiddenDirs": hidden,
    }


def validate_books(doc: dict, taxonomy: dict = None) -> list:
    """校验 books.json：七段齐全、枚举合法、必填非空、口径自洽。

    返回问题列表，空列表 = 通过。数据契约 §六 第 2 条要求这个函数存在。
    """
    problems = []
    if not isinstance(doc, dict):
        return ["根节点不是对象"]
    if doc.get("schemaVersion") != SCHEMA_VERSION:
        problems.append(f"schema_version 应为 {SCHEMA_VERSION}")
    books = doc.get("books")
    if not isinstance(books, list):
        return problems + ["books 不是数组"]

    for book in books:
        bid = book.get("id")
        if not isinstance(bid, str) or not bid:
            problems.append("有书缺 id")
            continue
        for key in ("title", "realm", "protagonist", "tags", "cover", "artwork"):
            if key not in book or book[key] is None:
                problems.append(f"{bid}: 缺必填字段 {key}")
        if book.get("realm") not in ("literary", "webnovel"):
            problems.append(f"{bid}: realm 非法 {book.get('realm')!r}")
        if not isinstance(book.get("tags"), list):
            problems.append(f"{bid}: tags 不是数组")
        if book.get("cover") != book.get("artwork"):
            problems.append(f"{bid}: cover 与 artwork 应同值")
        stages = book.get("stages")
        if not isinstance(stages, list) or len(stages) != len(STAGE_ORDER):
            problems.append(f"{bid}: stages 必须正好 {len(STAGE_ORDER)} 段")
            stages = stages if isinstance(stages, list) else []
        ids = [s.get("id") for s in stages]
        if ids != list(STAGE_ORDER):
            problems.append(f"{bid}: stages 顺序应为 {list(STAGE_ORDER)}")
        for s in stages:
            if s.get("state") not in STATES:
                problems.append(f"{bid}.{s.get('id')}: state 非法 {s.get('state')!r}")
            if not isinstance(s.get("detail"), str):
                problems.append(f"{bid}.{s.get('id')}: detail 必须是字符串")
            keys = set(s)
            if s.get("id") == "recap":
                for k in ("counts", "avgScore", "secPerChunk", "etaSec", "currentChunk"):
                    if k not in keys:
                        problems.append(f"{bid}.recap: 缺 {k}")
                counts = s.get("counts") or {}
                for k in ("total", "ok", "failed"):
                    if not isinstance(counts.get(k), int):
                        problems.append(f"{bid}.recap: counts.{k} 必须是整数")
            elif keys & {"counts", "avgScore", "secPerChunk", "etaSec", "currentChunk"}:
                problems.append(f"{bid}.{s.get('id')}: 只有 recap 能有 counts/avgScore 等字段")
        chunks = book.get("chunks") or {}
        for k in ("total", "done", "failed"):
            if not isinstance(chunks.get(k), int):
                problems.append(f"{bid}.chunks: {k} 必须是整数")
        total, done = chunks.get("total"), chunks.get("done")
        if isinstance(total, int) and isinstance(done, int):
            want = round(done / total * 100) if total else 0
            if book.get("progressPct") != want:
                problems.append(f"{bid}.progressPct 应为 {want}")
        if not isinstance(book.get("progressPct"), int):
            problems.append(f"{bid}: progressPct 必须是整数")
        if len(book.get("characters") or []) > 6:
            problems.append(f"{bid}: characters 最多 6 人")
        for rel in book.get("relations") or []:
            if not rel.get("source") or not rel.get("target"):
                problems.append(f"{bid}: relations 有缺 source/target 的项")
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="把产物汇总成 books.json")
    ap.add_argument("--out", default=str(config.BOOKS_JSON))
    ap.add_argument("--print", dest="do_print", action="store_true",
                    help="只打印，不写盘")
    ap.add_argument("--check", action="store_true", help="只校验现有 books.json")
    ap.add_argument("--manifests", action="store_true", help="同时生成每本书的 manifest.json")
    a = ap.parse_args(argv)

    if a.check:
        doc = load_json(a.out)
        if doc is None:
            print(f"读不到 {a.out}")
            return 1
        problems = validate_books(doc)
        print("通过" if not problems else "\n".join(problems))
        return 0 if not problems else 1

    doc = build_catalog()
    text = json.dumps(doc, ensure_ascii=False, indent=2)
    if a.do_print:
        print(text)
    else:
        write_json_atomic(Path(a.out), doc)
        if a.manifests:
            import book_manifest
            book_manifest.sync_catalog(doc)
        print(f"已写 {a.out}：{len(doc['books'])} 本 · "
              f"{len(doc['filterTags'])} 个筛选标签")
    problems = validate_books(doc)
    if problems:
        print("校验未通过：\n" + "\n".join(problems), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
