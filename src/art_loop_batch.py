# -*- coding: utf-8 -*-
"""批量素材闭环：一轮出多个人物，qwen4 统一验收，失败的改画面设定再重出。

为什么按轮跑而不是一个人跑到底：
    16GB 显卡上 qwen4 与 ComfyUI 只能二选一。5 个人如果逐个切模型，
    光加载就要十几次；按轮批量出图、批量验收，只需要两次切换。

用法：
    python src/art_loop_batch.py --book "输入/某本书.txt" \
        --characters 杜清禾,柏遥,冉星,齐景川,叶岑 --rounds 2
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import art_assets  # noqa: E402
import art_pipeline  # noqa: E402
import comfy_service  # noqa: E402
import config  # noqa: E402
import graph_core as G  # noqa: E402
import model_service  # noqa: E402
import visual_spec  # noqa: E402
from art_loop import review  # noqa: E402
from dossier_build import repair_quotes  # noqa: E402

SPEC_KEYS = ("portraitUpper", "fullWardrobe", "build", "expressions",
             "faceHair", "palette", "eyewear", "props")
CRITICAL = ("服装结构", "连衣裙", "体型", "身高", "表情", "多出", "多余", "文字",
            "水印", "解剖", "手", "穿帮", "不像", "换人")


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def critical_issues(issues: list[str]) -> list[str]:
    return [item for item in issues if any(word in item for word in CRITICAL)]


def latest_spec(doc: dict, character: str) -> dict:
    plans = [plan for plan in (doc.get("versions") or {}).values()
             if isinstance(plan, dict) and plan.get("scope") == "character"
             and plan.get("subjectId") == character]
    if not plans:
        raise ValueError(f"{character} 没有角色画面设定")
    return plans[-1]


def save_revision(path: Path, doc: dict, spec: dict, values: dict) -> dict:
    fields = json.loads(json.dumps(spec.get("fields") or {}, ensure_ascii=False))
    for key in SPEC_KEYS:
        value = str(values.get(key) or "").strip()
        if value:
            fields[key] = [{"value": value, "origin": "inferred",
                            "evidenceIds": [], "quote": ""}]
    digest = hashlib.sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    revised = dict(spec)
    revised["fields"] = fields
    revised["visualSpecId"] = digest
    visual_spec.save(path, doc, revised)
    return revised


def revise_spec(character: str, spec: dict, verdict: dict) -> dict | None:
    system = (
        "你在修正小说人物的画面设定。只输出 JSON，不要解释。"
        "字符串里不要写英文双引号，引用词句用「」。"
    )
    user = (
        f"人物：{character}\n"
        "【当前画面设定】\n" + json.dumps(
            {key: [item.get("value") for item in (spec.get("fields") or {}).get(key) or []]
             for key in SPEC_KEYS}, ensure_ascii=False, indent=2) +
        "\n\n【验收指出的问题】\n" + "\n".join(verdict.get("issues") or []) +
        "\n\n【修改建议】\n" + str(verdict.get("fixes") or "") +
        "\n\n请只输出这些键的修正值（没有把握的键给空字符串）：\n"
        '{"portraitUpper":"","fullWardrobe":"","build":"","expressions":"",'
        '"faceHair":"","palette":"","eyewear":"","props":""}\n'
        "要求：保留原文已证实的硬事实；服装必须明确写清一体式/分体式；"
        "体型写具体比例；表情写可画出的神态。"
    )
    text, _sec, _fin = G.call(config.BASE, config.MODEL_NAME,
                              [{"role": "system", "content": system},
                               {"role": "user", "content": user}],
                              max_tokens=900, retries=1, timeout=300, temperature=0.1)
    for candidate in (text, repair_quotes(text)):
        try:
            data = G.parse_json_reply(candidate)
        except Exception:                                    # noqa: BLE001
            continue
        if isinstance(data, dict):
            return data
    return None


def paths(book: str) -> tuple[Path, Path]:
    stem = "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in Path(book).stem)
    folder = config.PROJECT_DIR / "记录"
    return folder / f"素材闭环-{stem}-5人.jsonl", folder / f"素材闭环-{stem}-5人.md"


def append_row(book: str, row: dict) -> None:
    jsonl, _ = paths(book)
    jsonl.parent.mkdir(parents=True, exist_ok=True)
    with jsonl.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_summary(book: str, rows: list[dict]) -> Path:
    _, markdown = paths(book)
    latest = {}
    jsonl, _ = paths(book)
    if jsonl.exists():
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("character"):
                latest[row["character"]] = row
    for row in rows:
        latest[row["character"]] = row
    lines = [f"# 素材闭环 · {Path(book).stem} · {len(latest)} 人", ""]
    for character, row in latest.items():
        lines += [f"## {character} · 第 {row['round']} 轮 · "
                  f"{'通过' if row['pass'] else '未通过'}",
                  f"- 分数：{row['score']}",
                  f"- 图片：`{row['image']}`",
                  f"- 问题：{'；'.join(row.get('issues') or []) or '无'}",
                  f"- 设定版本：`{row.get('spec_id')}`",
                  ""]
    markdown.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return markdown


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="批量人物图 + qwen4 视觉验收 + 改设定重出")
    ap.add_argument("--book", required=True, help="原文路径")
    ap.add_argument("--characters", required=True, help="逗号分隔的人物名")
    ap.add_argument("--target", default="portrait")
    ap.add_argument("--profile", default="qwen21_edit")
    ap.add_argument("--style", default="cinematic")
    ap.add_argument("--rounds", type=int, default=2)
    args = ap.parse_args(argv)

    book_path = Path(args.book)
    book = book_path.stem
    settings = art_pipeline.load_settings()
    people = art_pipeline.characters(book)
    characters = [name.strip() for name in args.characters.split(",") if name.strip()]
    missing = [name for name in characters if name not in people]
    if missing:
        raise SystemExit("人物不在档案里：" + "、".join(missing))

    doc_path, doc = visual_spec.load(book)
    specs = {name: latest_spec(doc, name) for name in characters}
    extras = {name: "" for name in characters}
    pending = characters[:]
    rows = []
    profile = art_pipeline.profiles(settings)[args.profile]
    client = art_pipeline.client_for(settings, profile)

    for round_no in range(1, max(1, args.rounds) + 1):
        if not pending:
            break
        print(f"\n===== 第 {round_no} 轮：{len(pending)} 人出图 =====", flush=True)
        if model_service.is_up():
            model_service.stop()
        generated = {}
        with comfy_service.session(client, lambda: False):
            for name in pending:
                values = {"target": args.target, "character": name,
                          "profile": args.profile, "style": args.style,
                          "prompt": extras[name], "brief": {}}
                request = art_pipeline.validate_request(book, values, settings)
                prompt, _ = art_pipeline.prompt_for(book, request, settings, specs[name])
                print(f"  出图 · {name}", flush=True)
                started = time.time()
                receipt = art_pipeline.generate(
                    book, values, settings=settings, visual=specs[name],
                    cancelled=lambda: False, step=lambda _n, note: None)
                image = art_assets.version_image(book, receipt.get("assetId", ""))
                generated[name] = {"image": image, "prompt": prompt,
                                   "sec": round(time.time() - started, 1),
                                   "receipt": receipt}
                print(f"    {image}（{generated[name]['sec']}s）", flush=True)

        print(f"  qwen4 验收 {len(generated)} 人", flush=True)
        started = model_service.start("qwen4_35b", wait=True, context=32768)
        if not started.get("ok"):
            raise SystemExit(f"qwen4 启动失败：{started}")

        failed = []
        for name in pending:
            item = generated[name]
            print(f"  验收 · {name}", flush=True)
            review_start = time.time()
            verdict = review(item["image"], name, args.target, specs[name], item["prompt"])
            issues = verdict.get("issues") or []
            critical = critical_issues(issues)
            passed = bool(verdict.get("pass")) and int(verdict.get("score") or 0) >= 85 and not critical
            row = {
                "time": now(), "book": book, "round": round_no, "character": name,
                "target": args.target, "score": verdict.get("score"),
                "pass": passed, "issues": issues, "critical": critical,
                "fixes": verdict.get("fixes") or "",
                "image": str(item["image"]), "image_sec": item["sec"],
                "review_sec": round(time.time() - review_start, 1),
                "spec_id": specs[name].get("visualSpecId"),
            }
            rows.append(row)
            append_row(book, row)
            print(f"    {'通过' if passed else '未通过'} · {row['score']} 分", flush=True)
            for issue in issues:
                print("      - " + issue, flush=True)
            if not passed:
                failed.append(name)
                if round_no < args.rounds:
                    revision = revise_spec(name, specs[name], verdict)
                    if revision:
                        specs[name] = save_revision(doc_path, doc, specs[name], revision)
                        print(f"    已改写画面设定：{specs[name]['visualSpecId'][:12]}…", flush=True)
                    else:
                        extras[name] = (verdict.get("fixes") or "")[:1800]
                        print("    改写设定失败，退回附加提示词", flush=True)
        pending = failed

    summary = write_summary(book, rows)
    print(f"\n闭环记录：{summary}")
    if model_service.is_up():
        model_service.stop()
    passed = sum(1 for row in rows if row["pass"])
    print(f"最终：{passed}/{len(characters)} 人通过")
    return 0 if passed == len(characters) else 2


if __name__ == "__main__":
    raise SystemExit(main())
