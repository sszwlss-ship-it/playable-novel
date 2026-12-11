"""启动并释放本机图书馆使用的 ComfyUI 实例。"""
import os
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import art_assets
import config


def probe(url: str) -> bool:
    """只看端口能否连通。0.42 没有 /health，不能拿 HTTP 探活。"""
    try:
        parts = urlsplit(url)
        if not parts.hostname:
            return False
        with socket.create_connection((parts.hostname, parts.port or 80), timeout=0.3):
            return True
    except OSError:
        return False


def launch_args(client):
    local = art_assets.read_json(config.PROJECT_DIR / "配置" / "comfy.local.json")
    home = os.environ.get("NOVEL_COMFY_HOME") or local.get("portableHome")
    if not isinstance(home, str) or not home:
        return None
    root = Path(home).expanduser().resolve()
    python = root / "python_embeded" / "python.exe"
    main = root / "ComfyUI" / "main.py"
    endpoint = urlsplit(client.url)
    if not python.is_file() or not main.is_file() or endpoint.path or not endpoint.port:
        return None
    # --disable-assets：0.42 的资产库（ComfyUI/user/comfyui.db）一旦损坏，
    # 整个进程会在启动阶段直接退出，而本项目只走 /prompt 接口，不需要资产系统。
    return root, [str(python), "-s", str(main), "--windows-standalone-build",
                  "--listen", endpoint.hostname, "--port", str(endpoint.port),
                  "--disable-auto-launch", "--disable-dynamic-vram", "--lowvram",
                  "--disable-assets"]


@contextmanager
def session(client, cancelled):
    from art_pipeline import ArtCancelled, ArtError

    try:
        busy = client.busy(timeout=0.5)
    except ArtError:
        pass
    else:
        if busy:
            raise ArtError("ComfyUI 正在处理其他任务，请等它空闲后重试。")
        yield
        return

    launch = launch_args(client)
    if not launch:
        raise ArtError("ComfyUI 未启动。请配置本机便携版安装目录或启动对应端口的服务。")
    root, args = launch
    path = config.PROJECT_DIR / "记录" / "comfy-library.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as log:
        try:
            process = subprocess.Popen(args, cwd=root, stdout=log, stderr=subprocess.STDOUT,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as error:
            raise ArtError("无法启动本机 ComfyUI，请检查安装目录。") from error
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if cancelled():
                raise ArtCancelled()
            if process.poll() is not None:
                raise ArtError("ComfyUI 启动后退出，请查看记录/comfy-library.log。")
            try:
                busy = client.busy(timeout=0.5)
            except ArtError:
                time.sleep(0.3)
                continue
            if busy:
                raise ArtError("ComfyUI 正在处理其他任务，请等它空闲后重试。")
            break
        else:
            raise ArtError("ComfyUI 启动超时，请查看记录/comfy-library.log。")
        yield
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
