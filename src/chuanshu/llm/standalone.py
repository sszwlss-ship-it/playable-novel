"""独立启动本地 llama-server，并让模型生命周期绑定到当前宿主进程。"""

from __future__ import annotations

import argparse
import pathlib
import sys

from . import service


def main() -> int:
    parser = argparse.ArgumentParser(description="启动穿书本地模型服务")
    parser.add_argument("--root", required=True, help="穿书项目根目录")
    parser.add_argument("--port", type=int, default=18767)
    args = parser.parse_args()
    root_dir = pathlib.Path(args.root).resolve()

    result = service.start_if_needed(root_dir, port=args.port)
    if not result.get("ok"):
        print(f"[未就绪] 模型服务启动失败：{result}", flush=True)
        return 1
    if result.get("external"):
        print(f"[已就绪] {result['url']} 已由其他进程占用，本窗口不接管该模型。", flush=True)
        return 0

    process = service._owned_process
    if process is None:
        print("[未就绪] 模型宿主没有取得 llama-server 进程。", flush=True)
        return 1

    print(f"[已启动] llama-server PID {process.pid}，关闭本窗口会自动回收模型。", flush=True)
    try:
        return int(process.wait())
    except KeyboardInterrupt:
        process.terminate()
        try:
            return int(process.wait(timeout=10))
        except Exception:
            process.kill()
            return int(process.wait())


if __name__ == "__main__":
    sys.exit(main())
