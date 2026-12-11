# -*- coding: utf-8 -*-
"""补齐一本书的图片资产：封面/世界空镜 + 人物六槽。

和 art_loop 的区别：这里不做视觉验收，只负责把页面需要的资产全部生成出来。
验收由 art_loop / art_loop_batch 单独做，避免 30 张图每张都停一次模型。

用法：
    python src/art_assets_fill.py --book "输入/某本书.txt" \
        --characters 杜清禾,柏遥,冉星,齐景川,叶岑 \
        --targets theme,slot01_anchor,slot02_garment,slot03_intimate,slot04_expressions,slot05_materials,slot06_bag_props
"""
from __future__ import annotations

import argparse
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
import model_service  # noqa: E402
import visual_spec  # noqa: E402


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def latest_spec(doc: dict, character: str) -> dict | None:
    plans = [plan for plan in (doc.get("versions") or {}).values()
             if isinstance(plan, dict) and plan.get("scope") == "character"
             and plan.get("subjectId") == character]
    return plans[-1] if plans else None


def record_path(book: str) -> Path:
    stem = "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in Path(book).stem)
    return config.PROJECT_DIR / "记录" / f"素材填充-{stem}.jsonl"


def append(row: dict) -> None:
    path = record_path(row["book"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="批量补齐封面与人物六槽图")
    ap.add_argument("--book", required=True)
    ap.add_argument("--characters", default="", help="逗号分隔；只补 theme 时可空")
    ap.add_argument("--targets", default="theme,slot01_anchor,slot02_garment,slot03_intimate,"
                                        "slot04_expressions,slot05_materials,slot06_bag_props")
    ap.add_argument("--profile", default="qwen21_edit")
    ap.add_argument("--style", default="cinematic")
    args = ap.parse_args(argv)

    book = Path(args.book).stem
    settings = art_pipeline.load_settings()
    profile = art_pipeline.profiles(settings)[args.profile]
    client = art_pipeline.client_for(settings, profile)
    characters = [name.strip() for name in args.characters.split(",") if name.strip()]
    targets = [name.strip() for name in args.targets.split(",") if name.strip()]
    _, doc = visual_spec.load(book)
    people = art_pipeline.characters(book)
    _, manifest = art_assets.load(book)
    failed = []

    if model_service.is_up():
        model_service.stop()
    with comfy_service.session(client, lambda: False):
        for target in targets:
            if target == "theme" or target.startswith("act"):
                jobs = [(target, "")]
            else:
                jobs = [(target, name) for name in characters if name in people]
            for target_name, character in jobs:
                spec = latest_spec(doc, character) if character else None
                if character and not spec:
                    print(f"SKIP {character} {target_name}: 无画面设定", flush=True)
                    continue
                values = {"target": target_name, "profile": args.profile,
                          "style": args.style, "prompt": "", "brief": {}}
                if character:
                    values["character"] = character
                elif target_name == "theme":
                    values["prompt"] = "Cinematic establishing view of Beijing in early spring, quiet hutong street, soft morning light, no people."
                started = time.time()
                reference = (art_assets.current_record(manifest, "portrait", character)
                             if character else None)
                try:
                    receipt = art_pipeline.generate(
                        book, values, settings=settings, visual=spec,
                        reference_asset=reference, cancelled=lambda: False,
                        step=lambda _n, note: print(f"  {note} · {character or target_name}", flush=True))
                except Exception as error:                     # noqa: BLE001
                    failed.append({"target": target_name, "character": character, "error": str(error)})
                    print(f"FAIL {character or target_name} {target_name}: {error}", flush=True)
                    continue
                row = {"time": now(), "book": book, "target": target_name,
                       "character": character, "asset": receipt,
                       "seconds": round(time.time() - started, 1)}
                append(row)
                print(f"OK {character or target_name} {target_name} {receipt.get('assetId')}", flush=True)
    print(f"\n完成 {len(targets)} 个位置 · 失败 {len(failed)}")
    for item in failed:
        print("  -", item)
    return 0 if not failed else 2


if __name__ == "__main__":
    raise SystemExit(main())
