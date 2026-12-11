"""环境自检：CLI 与网页 /api/health?full=1 共用同一套检查。

检查项按 `文档/开发文档-v1.md §3.11` 收口：端口、模型、显存、磁盘、
字体、目录、状态文件、ComfyUI、版本与图像方案。拿不到的项降级为警告，
不阻塞阅读与文本加工。
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import app_version
import config
import model_catalog
import user_state


def _port(host, port, timeout=0.25):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _check(label, ok, detail, level=None):
    return {"id": label, "label": label, "ok": bool(ok), "detail": str(detail),
            "level": level or ("ok" if ok else "fail")}


def _gpu_memory():
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=4, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    line = (out.stdout or "").strip().splitlines()
    if not line:
        return None
    try:
        free, total = [int(x.strip()) for x in line[0].split(",")[:2]]
    except (TypeError, ValueError):
        return None
    return free, total


def _disk(path):
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return usage.total, usage.free


def _comfy_port():
    try:
        data = json.loads((config.PROJECT_DIR / "配置" / "art.json").read_text(encoding="utf-8"))
        url = (data.get("comfy") or {}).get("url") or "http://127.0.0.1:8188"
    except (OSError, ValueError, TypeError):
        url = "http://127.0.0.1:8188"
    parsed = urlsplit(url)
    return parsed.hostname or "127.0.0.1", parsed.port or 8188


def _state_ok():
    path = Path(user_state.STATE_FILE)
    if not path.exists():
        return True, "尚无状态文件（首次使用会创建）"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, f"状态文件损坏：{path}"
    return isinstance(data, dict), ("可解析" if isinstance(data, dict) else "顶层不是对象")


def _schema_ok():
    path = Path(config.BOOKS_JSON)
    if not path.exists():
        return True, "尚无 books.json（打开书架会生成）"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "books.json 无法解析"
    version = data.get("schemaVersion")
    expected = 1
    try:
        import library_catalog
        expected = library_catalog.SCHEMA_VERSION
    except (ImportError, AttributeError):
        pass
    return version == expected, f"schemaVersion={version} / 期望 {expected}"


def checks() -> list[dict]:
    rows = []
    for label, path in (("输入目录", config.ROOT), ("输出目录", config.OUT_DIR),
                        ("前端目录", config.FRONTEND_DIR), ("标签目录", config.TAGS_DIR)):
        rows.append(_check(label, Path(path).is_dir(), path))
    profiles = model_catalog.list_profiles()
    active = next((item for item in profiles if item["id"] == config.ACTIVE_MODEL), None)
    rows.append(_check("当前模型", bool(active and active.get("ready")),
                       active.get("model") if active else config.ACTIVE_MODEL))
    rows.append(_check("模型权重", bool(active and active.get("ready")),
                       "全部可用" if active and active.get("ready")
                       else "当前档位文件缺失，先放模型或换档"))
    rows.append(_check("llama 端口 1234", _port(config.HOST, config.PORT),
                       f"{config.HOST}:{config.PORT}"))
    library_busy = _port("127.0.0.1", config.LIBRARY_PORT)
    rows.append(_check("图书馆端口 8766", True,
                       "已监听（通常是本服务）" if library_busy else "空闲",
                       level="ok"))
    gpu = _gpu_memory()
    rows.append(_check("显存", gpu is not None,
                       "nvidia-smi 不可用，跳过" if gpu is None else f"可用 {gpu[0]} / {gpu[1]} MB",
                       level="ok" if gpu else "warn"))
    disk = _disk(config.OUT_DIR)
    rows.append(_check("磁盘空间", bool(disk and disk[1] > 2 * 1024 ** 3),
                       f"剩余 {disk[1] / 1024 ** 3:.1f} GB" if disk else "无法读取磁盘"))
    fonts = list((Path(config.FRONTEND_DIR) / "assets" / "vendor" / "fonts").glob("*.woff2"))
    rows.append(_check("中文衬线字体", bool(fonts), f"{len(fonts)} 个 woff2"))
    writable = True
    for directory in (config.OUT_DIR, config.TAGS_DIR, config.PROJECT_DIR / "配置"):
        try:
            Path(directory).mkdir(parents=True, exist_ok=True)
            probe = Path(directory) / ".doctor-write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError:
            writable = False
    rows.append(_check("目录可写", writable, "输出/标签/配置均可写" if writable else "有目录不可写"))
    state_ok, state_detail = _state_ok()
    rows.append(_check("状态文件", state_ok, state_detail))
    host, port = _comfy_port()
    comfy = _port(host, port)
    rows.append(_check("ComfyUI（可选）", comfy, f"{host}:{port}",
                       level="ok" if comfy else "warn"))
    schema_ok, schema_detail = _schema_ok()
    rows.append(_check("数据版本", schema_ok, schema_detail))
    gpu = _gpu_memory()
    if comfy:
        advice = "本地出图可用：优先 MOSS / Qwen"
    elif gpu and gpu[0] < 6000:
        advice = "显存偏紧：建议云端或先停文本模型"
    else:
        advice = "ComfyUI 未连接：可先用云端，或启动 ComfyUI 后本地出图"
    rows.append(_check("图像方案", True, advice, level="ok"))
    return rows


def diagnostics() -> str:
    """一键诊断包：版本、系统、检查项与日志尾。"""
    rows = [f"{app_version.INFO['product']} {app_version.INFO['version']}",
            f"Python {sys.version.split()[0]} · {config.ACTIVE_MODEL}"]
    rows.extend(f"[{'OK' if row['ok'] else row['level'].upper()}] {row['label']}: {row['detail']}"
                for row in checks())
    log = Path(config.OUT_DIR) / ".task.log"
    if log.exists():
        tail = log.read_text(encoding="utf-8", errors="ignore").splitlines()[-50:]
        rows.append("--- task.log 尾 50 行 ---")
        rows.extend(tail)
    return "\n".join(rows)


def run() -> int:
    rows = checks()
    for row in rows:
        mark = "通过" if row["ok"] else ("警告" if row["level"] == "warn" else "需处理")
        print(f"{row['label']}: {mark} · {row['detail']}")
    return 0 if all(row["ok"] or row["level"] == "warn" for row in rows) else 2


if __name__ == "__main__":
    raise SystemExit(run())
