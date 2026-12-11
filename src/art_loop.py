# -*- coding: utf-8 -*-
"""用 qwen4 出画面设定 -> ComfyUI 出图 -> qwen4 看图验收 -> 改提示词重出。

本机 16GB 显存只能串行：文本模型和 ComfyUI 不能同时驻留。
所以一次尝试的顺序固定为：
    1. 停 qwen4
    2. 起 ComfyUI，按画面设定出图，关 ComfyUI
    3. 起 qwen4（带 mmproj），把图和画面设定一起发回去验收
    4. 验收不过就把修改建议追加到提示词，重来

用法：
    python src/art_loop.py --book "输入/某本书.txt" --character 杜清禾 --target portrait
    python src/art_loop.py --book ... --character 杜清禾 --attempts 2 --profile qwen21_edit
"""
from __future__ import annotations

import argparse
import base64
import io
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
from dossier_build import repair_quotes  # noqa: E402


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def encode_image(path: Path, max_side: int = 1024) -> str:
    from PIL import Image

    image = Image.open(path).convert("RGB")
    image.thumbnail((max_side, max_side))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def pick_visual(book: str, character: str) -> dict:
    _, doc = visual_spec.load(book)
    plans = [plan for plan in (doc.get("versions") or {}).values()
             if isinstance(plan, dict) and plan.get("scope") == "character"
             and plan.get("subjectId") == character]
    if not plans:
        raise SystemExit(f"{character} 还没有角色画面设定，先跑 visual_spec.generate")
    return plans[-1]


def review_prompt(character: str, target: str, spec: dict, prompt: str) -> tuple[str, str]:
    brief = visual_spec.brief(spec, target)
    system = (
        "你是影视剧照的严格画面审核员。只根据画面与给定设定判断，不放宽标准。"
        "只输出一个 JSON 对象，不要 markdown。字符串里不要写英文双引号，引用词句用「」。"
    )
    user = (
        f"人物：{character}\n图片位置：{target}\n\n"
        "【画面设定】\n" + json.dumps(brief, ensure_ascii=False, indent=2) + "\n\n"
        "【本次生成提示词】\n" + prompt + "\n\n"
        "请检查：人物是否同一人、年龄/脸型/发型/眼镜/身高体型是否符合设定，"
        "服装材质与颜色是否正确，时代和地点是否穿帮，是否多出人/手/文字/水印，"
        "构图和背景是否符合位置要求。\n"
        "输出键：pass(布尔)、score(0-100 整数)、issues(字符串数组，指出具体错误)、"
        "fixes(字符串，给生成提示词的具体修改建议)、suggested_prompt(字符串，可选，直接给改写后的英文提示词)。"
    )
    return system, user


def review(image_path: Path, character: str, target: str, spec: dict, prompt: str) -> dict:
    system, user = review_prompt(character, target, spec, prompt)
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": [
            {"type": "text", "text": user},
            {"type": "image_url", "image_url": {"url": encode_image(image_path)}},
        ]},
    ]
    text, sec, finish = G.call(config.BASE, config.MODEL_NAME, messages,
                               max_tokens=900, retries=1, timeout=600, temperature=0.1)
    raw = text
    data = None
    for candidate in (text, repair_quotes(text)):
        try:
            data = G.parse_json_reply(candidate)
            break
        except Exception:                                    # noqa: BLE001
            continue
    if not isinstance(data, dict):
        return {"pass": False, "score": 0, "issues": ["模型没有返回可解析 JSON"],
                "fixes": "", "suggested_prompt": "", "raw": raw[:1200],
                "elapsed_sec": round(sec, 1), "finish": finish}
    issues = data.get("issues")
    if not isinstance(issues, list):
        issues = [str(issues)] if issues else []
    score = data.get("score")
    try:
        score = int(score)
    except (TypeError, ValueError):
        score = 0
    passed = data.get("pass")
    if isinstance(passed, str):
        passed = passed.strip().lower() in ("true", "yes", "1", "通过")
    return {
        "pass": bool(passed) and score >= 70,
        "score": score,
        "issues": [str(item) for item in issues][:8],
        "fixes": str(data.get("fixes") or ""),
        "suggested_prompt": str(data.get("suggested_prompt") or ""),
        "raw": raw[:1200],
        "elapsed_sec": round(sec, 1),
        "finish": finish,
    }


def record_paths(book: str) -> tuple[Path, Path]:
    stem = Path(book).stem
    safe = "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in stem)
    folder = config.PROJECT_DIR / "记录"
    return folder / f"素材闭环-{safe}.jsonl", folder / f"素材闭环-{safe}.md"


def write_attempt(book: str, row: dict) -> None:
    jsonl, _ = record_paths(book)
    jsonl.parent.mkdir(parents=True, exist_ok=True)
    with jsonl.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_summary(book: str, rows: list[dict]) -> Path:
    _, markdown = record_paths(book)
    lines = [f"# 素材闭环 · {Path(book).stem}", ""]
    for row in rows:
        lines += [f"## 第 {row['attempt']} 次 · {'通过' if row.get('pass') else '未通过'}",
                  f"- 时间：{row['time']}",
                  f"- 目标：{row['target']} / {row['character']}",
                  f"- 耗时：出图 {row.get('image_sec')} 秒，验收 {row.get('review_sec')} 秒",
                  f"- 分数：{row.get('score')}",
                  f"- 图片：`{row.get('image')}`",
                  f"- 问题：{'；'.join(row.get('issues') or []) or '无'}",
                  f"- 修改建议：{row.get('fixes') or '无'}",
                  ""]
    markdown.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return markdown


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="qwen4 出提示词 + ComfyUI 出图 + qwen4 验收的闭环")
    ap.add_argument("--book", required=True, help="原文路径")
    ap.add_argument("--character", required=True, help="人物名")
    ap.add_argument("--target", default="portrait", help="图片位置，默认 portrait")
    ap.add_argument("--profile", default="qwen21_edit", help="ComfyUI 模型档")
    ap.add_argument("--style", default="cinematic", help="画面风格")
    ap.add_argument("--attempts", type=int, default=2, help="最多生成几次")
    args = ap.parse_args(argv)

    book_path = Path(args.book)
    book = book_path.stem
    settings = art_pipeline.load_settings()
    people = art_pipeline.characters(book)
    if args.character not in people:
        raise SystemExit(f"{args.character} 不在人物档案里")
    spec = pick_visual(book, args.character)
    target = args.target
    rows = []
    extra = ""

    for attempt in range(1, max(1, args.attempts) + 1):
        values = {"target": target, "character": args.character,
                  "profile": args.profile, "style": args.style,
                  "prompt": extra, "brief": {}}
        request = art_pipeline.validate_request(book, values, settings)
        prompt, _structured = art_pipeline.prompt_for(book, request, settings, spec)
        print(f"[{attempt}] 停文本模型，准备出图", flush=True)
        if model_service.is_up():
            model_service.stop()
        profile = art_pipeline.profiles(settings)[args.profile]
        client = art_pipeline.client_for(settings, profile)
        image_start = time.time()
        with comfy_service.session(client, lambda: False):
            receipt = art_pipeline.generate(
                book, values, settings=settings, visual=spec,
                cancelled=lambda: False, step=lambda _n, note: print("  " + note, flush=True))
        image_sec = round(time.time() - image_start, 1)
        image_path = art_assets.version_image(book, receipt.get("assetId", ""))
        if not image_path:
            raise SystemExit("没有拿到生成的图片文件")
        print(f"  图片：{image_path}（{image_sec}s）", flush=True)

        print("  启动 qwen4 视觉验收", flush=True)
        started = model_service.start("qwen4_35b", wait=True, context=32768)
        if not started.get("ok"):
            raise SystemExit(f"qwen4 启动失败：{started}")
        review_start = time.time()
        verdict = review(image_path, args.character, target, spec, prompt)
        review_sec = round(time.time() - review_start, 1)
        row = {
            "time": now(), "book": book, "character": args.character,
            "target": target, "attempt": attempt, "prompt": prompt,
            "image": str(image_path), "image_sec": image_sec,
            "review_sec": review_sec, "score": verdict.get("score"),
            "pass": bool(verdict.get("pass")), "issues": verdict.get("issues") or [],
            "fixes": verdict.get("fixes") or "",
            "suggested_prompt": verdict.get("suggested_prompt") or "",
        }
        rows.append(row)
        write_attempt(book, row)
        print(f"  验收：{'通过' if row['pass'] else '未通过'} · {row['score']} 分", flush=True)
        for issue in row["issues"]:
            print("    - " + issue, flush=True)
        if row["pass"]:
            break
        extra = (row["suggested_prompt"] or row["fixes"] or "").strip()
        if not extra:
            print("  没有拿到可执行的修改建议，停止重试", flush=True)
            break
        if len(extra) > 1800:
            extra = extra[:1800]

    summary = write_summary(book, rows)
    print(f"\n闭环记录：{summary}")
    if model_service.is_up():
        model_service.stop()
    return 0 if rows and rows[-1]["pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
