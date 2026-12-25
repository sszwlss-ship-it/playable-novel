"""`python -m chuanshu` 便携式命令行启动入口."""

from __future__ import annotations

import argparse
import pathlib
import sys
import threading
import webbrowser

from . import __version__
from .server.app import ChuanshuHTTPServer
from .server.handlers import ApiRouterContext
from .storage.db import Db
from .paths import data_dir, input_dir, load_config
from .storage.seed import seed_initial_library_if_empty
from .system.doctor import run_doctor
from .llm.service import start_if_needed, stop_owned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"穿书 {__version__} 本地流媒体小说典藏馆")
    parser.add_argument("--root", default="", help="项目便携根目录（默认自动定位）")
    parser.add_argument("--port", type=int, default=8766, help="本机监听端口（默认 8766）")
    parser.add_argument("--empty", action="store_true", help="纯空库冷启动（默认即为纯净零Mock空库）")
    parser.add_argument("--seed-demo", action="store_true", help="显式注入演示样书种子（默认关闭）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动弹开系统浏览器")
    parser.add_argument("--doctor-only", action="store_true", help="仅运行 12 项环境自检并退出")
    parser.add_argument("--no-model-autostart", action="store_true", help="不自动拉起配置中的本地 llama-server")
    args = parser.parse_args(argv)

    root_dir = pathlib.Path(args.root).resolve() if args.root else pathlib.Path(__file__).resolve().parents[2]
    runtime_data_dir = data_dir(root_dir)
    for sub in ("blobs", "kv_slots", "exports", "backups", "plugins"):
        (runtime_data_dir / sub).mkdir(parents=True, exist_ok=True)
    input_dir(root_dir).mkdir(parents=True, exist_ok=True)
    (root_dir / "配置").mkdir(parents=True, exist_ok=True)

    db = Db(runtime_data_dir / "chuanshu.db")
    if args.doctor_only:
        rep = run_doctor(root_dir, db, args.port)
        print(rep["diagnostic_text"])
        db.close()
        return 0

    if not args.no_model_autostart:
        model_status = start_if_needed(root_dir)
        print(f"[本地模型] {model_status.get('phase')} · {model_status.get('url')}")

    ctx = ApiRouterContext(root_dir, db, port=args.port)
    if args.seed_demo and not args.empty:
        seeded = seed_initial_library_if_empty(root_dir, db, ctx.blobs, ctx.exts)
        if seeded:
            print(f"[穿书 {__version__}] 已导入演示样书。")

    ctx.scheduler.start_background_worker()
    url = f"http://127.0.0.1:{args.port}/"
    srv = ChuanshuHTTPServer(("127.0.0.1", args.port), ctx)
    print(f"============================================================")
    print(f"  穿书 v{__version__} 本机服务已就绪: {url}")
    print(f"  数据目录: {runtime_data_dir}")
    print(f"  安全模式: 仅监听 127.0.0.1 · 零跨域 · 关闭此窗口即可停止服务")
    print(f"============================================================")

    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print(f"\n[穿书 {__version__}] 正在保存队列状态并退出……")
    finally:
        ctx.scheduler.stop_background_worker()
        srv.server_close()
        db.close()
        stop_owned()
    return 0


if __name__ == "__main__":
    sys.exit(main())
