# -*- coding: utf-8 -*-
"""人物设定抽取：人物关系-多幕.json + 解说稿 → 输出/<书名>/人物档案.json

为什么单独一个入口：
    关系图回答"谁和谁有关系"，人物档案回答"这个人是谁"。前者已经有
    `panorama_temporal.py`，后者一直是空的（功能依赖表 BOOK-09 标"缺模块"）。
    加工页要把它们拆成两条任务，就得有一个能被队列拉起的命令行。

分层（`文档/人物设定页-数据与图片规范.md` §十）：
    L0  名单全员，轻字段（身份/标签/台词/结局/表层/随身物）
    L1  weight 前 N 人，深度字段（内核/动机/缺陷/习惯/三段弧光/名场面/快照档案）
    L2  女角色前 3 的特色层（私密层/包里/五层/四态/声场）——本期不做，留字段空着

图相关字段（gallery / hotspots / visualSpec / stats / color）本期不产出，
统一留 null：**文本先出，图后补**，跟规范 §九 的漏斗顺序一致。

跑法：
    python src/dossier_build.py --book 输入/山口邮局.txt
    python src/dossier_build.py --book 输入/山口邮局.txt --max-people 6 --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import config
import bookinfo
import evidence_funnel
import graph_core as G
from character_data import identity_passages, public_graph
from content_values import clean_missing
import narrative_scope
from relationship_kind import classify

SCHEMA_VERSION = 1
EVIDENCE_CHARS = 2600          # 每人从解说稿里捞的原文上限，够模型定性，又不撑爆上下文
DEFAULT_MAX_PEOPLE = 12
DEFAULT_DEEP = 5

# 角色主表 23 个字段的固定顺序（规范 §3.1）。缺的一律 null，别删键。
FIELDS = ["id", "faction", "color", "tierLabel", "weight", "role", "ending",
          "aliases", "quote", "surface", "core", "drive", "flaw", "habit",
          "items", "stats", "novelProfile", "gallery", "hotspots",
          "visualSpec", "arc", "moments", "bonds"]

SYSTEM_L0 = (
    "你是文学责编，正在给一部小说建人物档案。只输出 JSON，不要解释、不要 markdown。\n"
    "依据给出的小说原文、解说稿和关系数据填写。没有明确依据的字段给 null，保留人名原样。"
)

SYSTEM_L1 = (
    "你是文学责编，正在给一部小说的主要人物做深度档案。只输出 JSON，不要 markdown。\n"
    "表层写他让人看见的样子，内核写他真正在意什么，动机写他为什么行动，"
    "缺陷写他改不掉的毛病，习惯写一个具体的动作细节（要有物件或身体动作）。"
    "三段弧光按全书前/中/后期切，每段一句标题一句说明。没有依据的字段给 null。"
)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_graph(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("人物关系数据不是对象")
    return data


def names_of(node: dict) -> list:
    out = [node.get("id") or ""]
    out += [a for a in (node.get("aliases") or []) if a]
    short = node.get("short_name")
    if short:
        out.append(short)
    return [n for n in dict.fromkeys(out) if n and len(n) >= 2]


def evidence_for(body: str, names: list, limit: int = EVIDENCE_CHARS) -> str:
    """在解说稿里捞提到这个人的句子，按出现顺序拼，超了就截。

    为什么不整段喂：解说稿动辄几万字，一个人只值几百 token 的证据位。
    """
    picked, total = [], 0
    for line in body.splitlines():
        line = line.strip()
        if not line or not any(n in line for n in names):
            continue
        if total + len(line) > limit:
            break
        picked.append(line)
        total += len(line)
    return "\n".join(picked)


def repair_quotes(text: str) -> str:
    """把字符串值里没转义的英文双引号补成 \\"。

    qwen4 会在 surface/desc 里直接写 "没脑子" 这种引号，整份 JSON 因此解析失败。
    只处理字符串内部：遇到引号先看后面第一个非空白字符，是结构符就当归档引号，
    否则当人物引语补转义。中文引号「」不受影响。
    """
    out, in_string, escaped = [], False, False
    for i, char in enumerate(text or ""):
        if escaped:
            out.append(char)
            escaped = False
            continue
        if char == "\\":
            out.append(char)
            escaped = True
            continue
        if char != '"':
            out.append(char)
            continue
        if not in_string:
            in_string = True
            out.append(char)
            continue
        j = i + 1
        while j < len(text) and text[j] in " \t\r\n":
            j += 1
        if j >= len(text) or text[j] in ",}]:":
            in_string = False
            out.append(char)
        else:
            out.append('\\"')
    return "".join(out)


def _parse(text: str):
    for candidate in (text, repair_quotes(text)):
        try:
            return G.parse_json_reply(candidate)
        except Exception:                                    # noqa: BLE001
            continue
    try:
        return G.salvage_json(text)
    except Exception:                                        # noqa: BLE001
        return None


def _snippet(node: dict) -> dict:
    return {
        "id": node.get("id"),
        "short_name": node.get("short_name"),
        "aliases": node.get("aliases") or [],
        "faction": node.get("faction"),
        "role": node.get("role"),
        "weight": node.get("weight"),
        "stage_bio": node.get("stage_bio") or [],
    }


def funnel_evidence(book_id: str, node: dict) -> tuple:
    """读三级漏斗的 03_抽取.json；主名或别名目录命中即可。"""
    for name in [node.get("id")] + list(node.get("aliases") or []):
        if not name:
            continue
        data = evidence_funnel.load_extraction(book_id, name)
        text = evidence_funnel.format_for_prompt(data) if data else ""
        if text:
            return text, name
    return "", ""


def extract(node: dict, evidence: str, deep: bool, base: str, model: str, *,
            identity=(), funnel: str = "") -> dict:
    """抽一个人。返回规范化后的 dict；失败抛异常由调用方记 failed。"""
    keys = ["tierLabel", "quote", "ending", "surface", "items"]
    if deep:
        keys += ["core", "drive", "flaw", "habit", "arc", "moments", "novelProfile"]
    source = "\n\n".join(identity)
    funnel_block = f"\n\n【三级漏斗·原文取证】\n{funnel}" if funnel else ""
    user = (
        "【人物关系数据】\n" + json.dumps(_snippet(node), ensure_ascii=False) +
        funnel_block +
        "\n\n【原文身份与关系证据】\n" + (source or "（无相关摘录）") +
        "\n\n【解说稿摘录】\n" + (evidence or "（摘录里没提到这个人，只能按关系数据推断）") +
        "\n\n请输出一个 JSON 对象，键如下（没有依据的给 null）：\n"
        "- tierLabel: 一句话人设标签，4-8 字\n"
        "- quote: 代表台词，带中文引号；没有原文依据给 null\n"
        "- ending: 结局一句话，20 字内\n"
        "- surface: 表层刻画，30-60 字\n"
        "- items: 随身关键物，3 个短词\n"
    )
    if deep:
        user += (
            "- core: 内核，30-60 字\n"
            "- drive: 动机，30-60 字\n"
            "- flaw: 缺陷，20-40 字\n"
            "- habit: 一个习惯动作，20-50 字，要具体\n"
            "- arc: 3 段数组 [{stage,title,mood,detail}]，stage 依次为 前期/中期/后期，"
            "mood 是 2-4 字的情绪词\n"
            "- moments: 2-3 个名场面 [{tag,title,desc}]\n"
            "- novelProfile: {debut,ageBone,origin,voice,bottomLine,powerSystem}，"
            "每项一句话，抽不到给 null\n"
        )
    system = (SYSTEM_L1 if deep else SYSTEM_L0) + (
        "\n原文优先于解说与图谱。关系数据中的幕小传是待核对线索。"
        "有三级漏斗原文取证时，身份、外貌、随身物以它为准；解说稿只作补充。"
        "把人物的真实经历和别人身上的经历分清。玩笑、旁人揣测和随后被否认的前任或亲属关系不写入档案。"
        "角色关系无法从原文核实时，只写能核对的行为和处境。"
        "JSON 字符串内不要出现英文双引号；引用台词、绰号或原文词句一律用中文引号「」。")
    text, _sec, _fin = G.call(base, model,
                              [{"role": "system", "content": system},
                               {"role": "user", "content": user}],
                              max_tokens=3200 if deep else 2000, retries=2)
    data = _parse(text)
    if not isinstance(data, dict):
        raise ValueError("模型没返回可解析的 JSON")
    return data


def bonds_for(node_id: str, links: list) -> list:
    """从多幕关系里挑出这个人的边。同一条边多幕重复，取最后一幕的语义。"""
    out = []
    for link in links or []:
        src, dst = link.get("source"), link.get("target")
        if node_id not in (src, dst):
            continue
        other = dst if src == node_id else src
        phases = link.get("phases") or []
        last = next((p for p in reversed(phases) if isinstance(p, dict) and classify(p.get('label'), p.get('kind')) != 'none'), {})
        rel = last.get("label") or ""
        kind = classify(rel, last.get('kind'))
        if kind == 'none':
            continue
        out.append({"target": other, "rel": rel or "相关", "note": "", "kind": kind})
    return out[:12]


def normalize(node: dict, data: dict, links: list) -> dict:
    node = clean_missing(node)
    data = clean_missing(data or {})
    rec = {k: None for k in FIELDS}
    rec["id"] = node.get("id")
    rec["faction"] = node.get("faction")
    rec["weight"] = node.get("weight")
    rec["aliases"] = (node.get("aliases") or [])[:3]
    rec["role"] = node.get("role") or (data or {}).get("role")
    rec["tierLabel"] = (data or {}).get("tierLabel")
    rec["quote"] = (data or {}).get("quote")
    rec["ending"] = (data or {}).get("ending")
    rec["surface"] = (data or {}).get("surface")
    rec["core"] = (data or {}).get("core")
    rec["drive"] = (data or {}).get("drive")
    rec["flaw"] = (data or {}).get("flaw")
    rec["habit"] = (data or {}).get("habit")
    items = (data or {}).get("items")
    rec["items"] = [str(x) for x in items][:3] if isinstance(items, list) else None
    arc = (data or {}).get("arc")
    if isinstance(arc, list) and len(arc) >= 3:
        rec["arc"] = arc[:3]
    moments = (data or {}).get("moments")
    rec["moments"] = moments if isinstance(moments, list) else None
    prof = (data or {}).get("novelProfile")
    rec["novelProfile"] = prof if isinstance(prof, dict) else None
    rec["bonds"] = bonds_for(node.get("id") or "", links)
    return rec


def build(book_path: Path, recap_path: Path = None, max_people: int = DEFAULT_MAX_PEOPLE,
          deep_n: int = DEFAULT_DEEP, base: str = None, model: str = None,
          dry_run: bool = False, only=None, use_funnel: bool = True,
          auto_funnel: bool = False) -> dict:
    stem = book_path.stem
    graph_path = config.temporal_json_path(stem)
    if not graph_path.exists():
        raise FileNotFoundError(f"没有人物关系数据：{graph_path}（先跑「人物关系」）")
    graph = load_graph(graph_path)
    people_graph = public_graph(graph)

    recap_path = recap_path or G.find_recap(stem)
    scope = narrative_scope.snapshot(recap_path)
    body = ""
    if recap_path and Path(recap_path).exists():
        body = G.recap_body(G.load_recap(recap_path))
    lines = bookinfo._read_lines_raw(book_path) if book_path.is_file() and not dry_run else []

    nodes = sorted(people_graph["nodes"],
                   key=lambda n: -(n.get("weight") or 0))
    if only:
        wanted = {item.strip() for item in only if item and item.strip()}
        nodes = [node for node in nodes
                 if node.get("id") in wanted or wanted & set(node.get("aliases") or [])]
        if not nodes:
            raise ValueError(f"名单里没有这些人：{'、'.join(sorted(wanted))}")
        max_people = len(nodes)
    nodes = nodes[:max(1, max_people)]
    total = len(nodes)
    base = base or config.BASE
    model = model or config.MODEL_NAME

    chars, failed = [], []
    for i, node in enumerate(nodes, 1):
        nid = node.get("id") or f"#{i}"
        print(f"[STEP] {i} {total} {nid}", flush=True)
        print(f"  {i}/{total} {nid} …", flush=True)
        deep = i <= deep_n
        ev = evidence_for(body, names_of(node))
        if auto_funnel and use_funnel and not dry_run:
            print(f"    生成三级漏斗 {nid} …", flush=True)
            try:
                evidence_funnel.run(book_path, nid, aliases=node.get("aliases") or [],
                                    recap_path=recap_path, use_llm=True,
                                    base=base, model=model)
            except Exception as exc:                         # noqa: BLE001
                # 漏斗是加分项：单个人失败不该让整本档案停掉。
                print(f"    漏斗跳过：{exc}", flush=True)
        funnel, funnel_name = ("", "") if dry_run or not use_funnel else funnel_evidence(stem, node)
        if funnel_name:
            print(f"    漏斗证据：{funnel_name}", flush=True)
        if dry_run:
            rec = normalize(node, {}, people_graph["links"])
            rec["status"] = "dry"
            rec["layer"] = "L1" if deep else "L0"
            chars.append(rec)
            continue
        t0 = time.time()
        try:
            data = extract(node, ev, deep, base, model,
                           identity=identity_passages(lines, nid), funnel=funnel)
            rec = normalize(node, data, people_graph["links"])
            rec["status"] = "ok" if rec.get("surface") else "partial"
            rec["layer"] = "L1" if deep else "L0"
            chars.append(rec)
            print(f"    完成 {time.time() - t0:.0f}s", flush=True)
        except Exception as exc:                             # noqa: BLE001
            failed.append({"id": nid, "reason": str(exc)})
            rec = normalize(node, {}, people_graph["links"])
            rec["status"] = "failed"
            rec["layer"] = "L1" if deep else "L0"
            chars.append(rec)
            print(f"    失败：{exc}", flush=True)

    if scope != narrative_scope.snapshot(recap_path):
        raise ValueError('生成档案期间解说输入有变动，请重新生成。')
    payload = {
        "schema_version": SCHEMA_VERSION,
        "book": stem,
        "title": graph.get("book_title") or stem,
        "built_at": now_iso(),
        "source": {"graph": str(graph_path), "recap": str(recap_path or "")},
        "coverage": scope,
        "graphDigest": narrative_scope.fingerprint(graph),
        "layers": ["L0", "L1"],
        "radarDims": None,          # 与书级雷达一一对应，等书架定稿再填
        "characters": chars,
        "failed": failed,
        "note": "图相关字段（gallery/hotspots/visualSpec/stats/color）本期留空，文本先出、图后补。",
    }
    return payload


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="人物设定抽取（读多幕关系 + 解说稿）")
    ap.add_argument("--book", required=True, help="原文路径，用于推导书名")
    ap.add_argument("--recap", default="", help="解说稿路径，默认自动找")
    ap.add_argument("--out", default="", help="输出 json 路径，默认 输出/<书名>/人物档案.json")
    ap.add_argument("--max-people", type=int, default=DEFAULT_MAX_PEOPLE)
    ap.add_argument("--deep", type=int, default=DEFAULT_DEEP, help="前 N 人做深度字段")
    ap.add_argument("--only", default="", help="只跑指定人物，逗号分隔（主名或别名）")
    ap.add_argument("--no-funnel", action="store_true", help="不读 抽取/<角色>/03_抽取.json")
    ap.add_argument("--auto-funnel", action="store_true",
                    help="先跑三级漏斗生成 03_抽取.json，再生成档案（网页任务默认开）")
    ap.add_argument("--base", default=config.BASE)
    ap.add_argument("--model", default=config.MODEL_NAME)
    ap.add_argument("--dry-run", action="store_true", help="不调模型，只验证链路与输出形状")
    args = ap.parse_args(argv)

    book_path = Path(args.book)
    if not book_path.exists():
        print(f"找不到原文：{book_path}", file=sys.stderr)
        return 2
    try:
        payload = build(book_path, Path(args.recap) if args.recap else None,
                        max_people=args.max_people, deep_n=args.deep,
                        base=args.base, model=args.model, dry_run=args.dry_run,
                        only=[item.strip() for item in args.only.replace("，", ",").split(",")
                              if item.strip()] or None,
                        use_funnel=not args.no_funnel,
                        auto_funnel=args.auto_funnel)
    except (FileNotFoundError, ValueError) as exc:
        print(f"{exc}", file=sys.stderr)
        return 3

    out = Path(args.out) if args.out else (config.project_dir(book_path.stem) / "人物档案.json")
    write_json(out, payload)
    ok = sum(1 for c in payload["characters"] if c.get("status") in ("ok", "partial"))
    print(f"\n人物档案已写入 {out}")
    print(f"  角色 {len(payload['characters'])} 人，成功 {ok}，失败 {len(payload['failed'])}")
    return 0 if args.dry_run or (ok and not payload["failed"]) else 2


if __name__ == "__main__":
    raise SystemExit(main())

