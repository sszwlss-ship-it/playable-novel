# -*- coding: utf-8 -*-
"""小说解说 · 唯一入口。

双击 `开始.bat`，或 `python src/main.py`。
服务没开会自动拉起；跑完直接看 `输出/<书名>/`。

菜单：
    [1] 跑解说（断点续跑）   [2] 只跑 3 片验风格
    [3] 看进度详情           [4] 停止服务
    [5] 生成人物关系全景图   ← 读已写好的解说稿，分幕/分层/每幕小传/主角晋升路

人物关系只剩这一个入口。旧的逐窗读原文方案（relations.py）与 v1 静态图
（panorama.py）已于 2026-12-03 删除，见 记录/2026-12-03.md。

命令行也能直接用：
    python src/main.py --limit 3          # 每本只跑 3 片，验风格
    python src/main.py --book 北岸来信       # 只跑书名含关键词的
"""
import argparse
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import bookinfo
import config
import model_service
import process_utils

SRC = Path(__file__).resolve().parent
PROJECT = SRC.parent
SERVER_LOG = config.PROJECT_DIR / "记录" / "server.log"
MTP_OFF = "关闭MTP.txt"
PROCS = []
RUNNING_FILE = config.OUT_DIR / ".running"

sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _acquire_lock():
    """写 .running PID 文件；已有存活进程时打印提示并退出。"""
    try:
        process_utils.acquire_lock(RUNNING_FILE)
    except RuntimeError as exc:
        print(str(exc))
        raise SystemExit(1) from None


def _release_lock():
    process_utils.release_lock(RUNNING_FILE)


def _pid_alive(pid):
    """PID 是否仍存活。Windows 用 tasklist，其它平台用 os.kill(pid, 0)。"""
    return process_utils.pid_alive(pid)


def _check_model_identity():
    """服务已在线时，向 /v1/models 确认实际加载的模型文件名与配置一致。

    llama-server 启动后把 --alias 或模型路径尾部文件名暴露在 id 字段里。
    匹配逻辑：取配置文件路径的最后一段（无扩展名），看是否是返回 id 的子串。
    这样即使 llama-server 给文件名加了前缀也能命中。
    """
    profile = config.MODEL_PROFILES.get(config.ACTIVE_MODEL, {})
    model_path = profile.get("model", "")
    # 模型路径是 Windows 写法，不能直接用 Path()：反斜杠在非 Windows 平台不算分隔符。
    fname = re.split(r"[\\/]", model_path)[-1] if model_path else ""
    expected = fname.rsplit(".gguf", 1)[0].lower() if fname else ""
    if not expected:
        return  # 档案里没写路径，跳过校验
    try:
        req = urllib.request.Request(config.SERVER + "/v1/models")
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read().decode("utf-8"))
        ids = [x.get("id", "").lower() for x in data.get("data", [])]
        # llama-server 可能把 id 报成全路径或只报文件名，双向子串匹配都算命中。
        if ids and not any(expected in mid or mid in expected
                           or expected in re.split(r"[\\/]", mid)[-1]
                           for mid in ids):
            print(f"\n  警告：服务端模型 {ids[0]} 与配置 {config.ACTIVE_MODEL!r} 不符。")
            print(f"  档案期望：{fname}")
            print("  可能是上次手动换了模型忘记更新 当前模型.txt，或服务没有重启。")
            answer = input("  继续用当前服务？[y/N] ").strip().lower()
            if answer != "y":
                sys.exit(1)
    except SystemExit:
        raise
    except Exception:
        pass  # /v1/models 接口不存在或超时，跳过校验


def vt():
    """打开 Windows 控制台的 ANSI 转义支持。"""
    try:
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)
        m = ctypes.c_uint32()
        k.GetConsoleMode(h, ctypes.byref(m))
        k.SetConsoleMode(h, m.value | 0x0004)
    except Exception:
        pass


def cls():
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


def up():
    try:
        urllib.request.urlopen(config.SERVER + "/health", timeout=2).read()
        return True
    except Exception:
        return False


def vram():
    try:
        return subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader"],
            text=True, timeout=5).strip()
    except Exception:
        return "—"


def start_server():
    # 参数拼装只有一份，在 model_service.build_args；网页的「启动服务」走同一份。
    # 档位以 配置/service.json 为准，没写才回落到 当前模型.txt。
    profile = config.MODEL_PROFILES[model_service.effective_model()]
    print(f"  模型：{profile['label']}")
    if (config.TOOLS / MTP_OFF).exists():
        print(f"  已关闭 MTP（发现 {MTP_OFF}）")
    args = model_service.build_args()
    backend = profile.get("backend") or config.BACKEND
    SERVER_LOG.parent.mkdir(parents=True, exist_ok=True)
    PROCS.append(subprocess.Popen(
        args, cwd=backend, env=model_service.env_with_backend(backend),
        stdout=open(SERVER_LOG, "w", encoding="utf-8"),
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
    print(f"  正在加载模型…（日志 {SERVER_LOG}）", flush=True)
    for _ in range(60):
        if up():
            time.sleep(1)
            print("  服务已就绪", flush=True)
            return True
        time.sleep(2)
    print("  加载超时，看 记录/server.log", flush=True)
    return False


def ensure_server():
    if up():
        _check_model_identity()
        return True
    print("\n  推理服务没在跑，现在启动（约 30 秒）…")
    ok = start_server()
    if ok:
        _check_model_identity()
    return ok


def stop_server():
    while PROCS:
        p = PROCS.pop()
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(6)
            except Exception:
                p.kill()
    time.sleep(1)
    if up():
        subprocess.call(["taskkill", "/F", "/IM", "llama-server.exe"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)


def shelf(book_kw=""):
    """扫 输入/，算出每本书的片数和已完成的片。"""
    profile = config.MODEL_PROFILES[config.ACTIVE_MODEL]
    rows = []
    for p in sorted(config.ROOT.glob("*.txt")):
        if book_kw and book_kw not in p.stem:
            continue
        md = config.find_md(p.stem)
        try:
            _, bounds, _ = bookinfo.plan_for(p, md, profile.get("max_chunk_chars"))
        except Exception as e:
            rows.append({"path": p, "md": md, "total": 0, "done": 0, "err": str(e)})
            continue
        total = len(bounds)
        done = 0
        if md and md.exists():
            text = md.read_text(encoding="utf-8", errors="ignore")
            done = len([i for i in bookinfo.read_progress(text) if i < total])
        rows.append({"path": p, "md": md, "total": total, "done": done, "err": ""})
    return rows


def run_book(row, limit=0):
    cmd = [sys.executable, str(SRC / "run_novel.py"),
           "--input", str(row["path"]), "--continue-on-fail"]
    if limit:
        cmd += ["--limit", str(limit)]
    print()
    subprocess.call(cmd, cwd=str(PROJECT))


def run_panorama_temporal(row):
    """人物关系全景图。读已写好的解说稿，出分幕/分层/小传/晋升路。"""
    cmd = [sys.executable, str(SRC / "panorama_temporal.py"),
           "--book", str(row["path"])]
    print()
    subprocess.call(cmd, cwd=str(PROJECT))


def offer_relations(rows):
    """单本跑完后问：要不要顺手生成人物关系全景图。

    只有一条路（读解说稿出多幕图）。旧的两选一在 2026-12-03 随
    relations.py 一起删掉了。
    """
    if not rows:
        return
    if len(rows) == 1:
        targets = rows
        print(f"\n  {targets[0]['path'].stem} 已跑完。")
    else:
        print(f"\n  本批 {len(rows)} 本已跑完。")
    print("  [1] 生成人物关系全景图（读解说稿）")
    print("  [0] 返回菜单")
    c = input("  选择: ").strip()
    if c != "1":
        return
    if not up():
        print("  推理服务没在跑，无法生成。先选 [1] 跑书，或 [4] 后手动启动服务。")
        input("  回车返回菜单")
        return
    for r in targets:
        if not r.get("md") or not r["md"].exists():
            print(f"  {r['path'].stem} 还没有解说稿，先跑 [1] 生成解说。")
            continue
        print(f"\n  生成 {r['path'].stem} 的人物关系全景图…")
        run_panorama_temporal(r)
    input("\n  回车返回菜单")


def parse_selection(raw, rows):
    """Return selected rows; empty means cancel, invalid input raises."""
    raw = raw.strip().lower().replace("，", ",")
    if not raw or raw == "0":
        if raw == "0":
            raise ValueError("书号从 1 开始；回车取消")
        return []
    if raw in ("all", "全部"):
        return list(rows)
    selected = set()
    for token in raw.split(","):
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", token.strip())
        if not match:
            raise ValueError("请输入书号、范围或 all")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if not 1 <= start <= end <= len(rows):
            raise ValueError("书号超出范围或范围顺序错误")
        selected.update(range(start - 1, end))
    return [row for i, row in enumerate(rows) if i in selected]


def pick(rows):
    print("  单本：2；多本：1,3,5 或 2-4；全部：all；回车取消")
    while True:
        try:
            return parse_selection(input("  选择书籍: "), rows)
        except ValueError as exc:
            print(f"  {exc}，请重新输入。")


def show(rows):
    print(f"  {'#':<2} {'书名':<36} {'片数':>5} {'已完成':>7} {'解说':>5}")
    print("  " + "-" * 62)
    for i, r in enumerate(rows, 1):
        name = r["path"].stem
        name = name if len(name) <= 34 else name[:32] + ".."
        has = "有" if (r.get("md") and r["md"].exists()) else "—"
        if r["err"]:
            print(f"  {i:<2} {name:<36} {'读取失败':>5} {'':>7} {'':>5}")
            continue
        print(f"  {i:<2} {name:<36} {r['total']:>5} {r['done']:>7} {has:>5}")


def banner():
    cls()
    w = max(60, shutil.get_terminal_size((80, 24)).columns - 1)
    print("=" * w)
    print("  小说解说 · 单本 / 批量运行")
    print("=" * w)
    print(f"  服务 {'运行中' if up() else '未启动':<8} 显存 {vram()}   模型 {config.ACTIVE_MODEL}")
    print("-" * w)
    return w


def menu_loop():
    while True:
        rows = shelf()
        banner()
        if not rows:
            print(f"\n  输入目录里没有 txt：{config.ROOT}")
            print("  把小说放进去再启动。\n")
            input("  回车退出")
            return
        show(rows)
        print("-" * 60)
        print("  [1] 单本 / 批量跑解说（断点继续）      [2] 只跑 3 片（验风格）")
        print("  [3] 看进度详情            [4] 停止服务（释放显存）")
        print("  [5] 单本 / 批量生成人物关系全景图（四视图 + 主角晋升路）")
        print("  [0] 退出")
        c = input("  选择: ").strip()

        if c == "1":
            targets = pick(rows)
            if not targets:
                continue
            if ensure_server():
                for r in targets:
                    run_book(r, 0)
                offer_relations(targets)
            else:
                input("\n  回车返回菜单")
        elif c == "2":
            targets = pick(rows)
            if not targets:
                continue
            if ensure_server():
                for r in targets:
                    run_book(r, 3)
                offer_relations(targets)
            else:
                input("\n  回车返回菜单")
        elif c == "3":
            cls()
            rows = shelf()
            show(rows)
            for r in rows:
                if r["md"] and r["md"].exists():
                    print(f"\n  产物：{r['md']}")
                    print(f"  看板：{r['md'].parent / '进度看板.md'}")
                    print(f"  记录：{r['md'].parent / '耗时质量.jsonl'}")
            input("\n  回车返回菜单")
        elif c == "4":
            stop_server()
            print("\n  服务已停止。" if not up() else "\n  停止失败")
            input("  回车返回菜单")
        elif c == "5":
            targets = pick(rows)
            if not targets:
                continue
            ready = [r for r in targets if r.get("md") and r["md"].exists()]
            for r in targets:
                if r not in ready:
                    print(f"  {r['path'].stem} 没有解说稿，跳过"
                          f"（先跑 [1] 生成解说）")
            if not ready:
                input("\n  没有可生成的书。回车返回菜单")
                continue
            if not ensure_server():
                input("\n  回车返回菜单")
                continue
            for r in ready:
                print(f"\n  生成 {r['path'].stem} 的人物关系全景图…")
                run_panorama_temporal(r)
            input("\n  回车返回菜单")
        elif c == "0":
            return


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", default="", help="只跑书名含该关键词的")
    ap.add_argument("--limit", type=int, default=0, help="每本只跑 N 片")
    ap.add_argument("--start", action="store_true", help="只启动服务，不进菜单")
    args = ap.parse_args()

    vt()
    import migrations
    migrations.migrate_all(apply=True)
    config.ensure_dirs()
    _acquire_lock()
    try:
        _main_inner(args)
    finally:
        _release_lock()


def _main_inner(args):
    if args.start:
        ok = ensure_server()
        sys.exit(0 if ok else 1)

    if args.limit or args.book:
        rows = shelf(args.book)
        if not rows:
            print(f"输入目录里没有匹配的 txt：{config.ROOT}")
            sys.exit(1)
        if not ensure_server():
            sys.exit(1)
        try:
            for r in rows:
                run_book(r, args.limit)
        finally:
            stop_server()
        return

    try:
        menu_loop()
    except KeyboardInterrupt:
        print("\n  已退出（服务仍在运行，菜单里可选 4 停止）")


if __name__ == "__main__":
    main()
