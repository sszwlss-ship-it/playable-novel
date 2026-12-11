# -*- coding: utf-8 -*-
"""llama-server 的生命周期：起、停、探活、读日志、配置。

为什么单独一个文件：
    以前只有 `main.py` 会起模型，网页这边只能"探一下在不在"。结果是网页上
    点跑批，模型没起来，`run_novel` 一路 ConnectionRefused，用户只看到队列
    不动。加工页要能自己把服务拉起来，就得有一个进程外的、可被 HTTP 轮询
    的状态机。

对外形状（全部同步，调用方自己决定要不要放后台线程）：
    status()                  -> dict  给 GET /api/service
    start(model=None)         -> dict  立即返回，后台线程等就绪
    ensure_model(name)        -> dict  切到指定档案并等就绪（批处理用，会阻塞）
    stop()                    -> dict
    load_config()/save_config() -> dict  配置/ service.json
    is_up()                   -> bool
    model_identity()          -> dict  实际加载的模型 vs 档案期望
    log_tail(n)               -> list[str]

配置只放"启动参数"这一层的开关（模型档位 / MTP / 指标 / 额外参数），
不碰 `config.py` 里的常量：context、gpu_layers、cache 类型都跟着模型档案走，
因为 `run_novel` 的上下文预算也是按档案算的，这里改了口径就会对不上。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

import config

SERVER_LOG = config.PROJECT_DIR / "记录" / "server.log"
CONFIG_PATH = config.PROJECT_DIR / "配置" / "service.json"
MTP_OFF = "关闭MTP.txt"          # 老开关：文件存在就关 MTP，继续认
METRICS_ON = "开启指标.txt"

READY_TIMEOUT_SEC = 180
SPAWN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_lock = threading.RLock()
_proc = None                      # 本进程起的 llama-server；重启网页后为 None
_state = {"phase": "unknown", "started_at": None, "pid": None,
          "model": None, "error": ""}

DEFAULTS = {"model": None, "mtp": None, "metrics": None, "extra_args": ""}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ---------- 配置 ----------

def load_config() -> dict:
    """读 配置/service.json。缺省项按"跟随档案"处理（None 表示没覆盖）。"""
    cfg = dict(DEFAULTS)
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for k in DEFAULTS:
                if k in data:
                    cfg[k] = data[k]
    except (OSError, ValueError):
        pass
    if cfg.get("model") not in config.MODEL_PROFILES:
        cfg["model"] = None
    return cfg


def save_config(patch: dict) -> dict:
    """只写白名单字段；非法值直接抛 ValueError 由调用方转 422。"""
    cfg = load_config()
    if "model" in patch:
        model = patch.get("model")
        if model in (None, "", "auto"):
            cfg["model"] = None
        elif isinstance(model, str) and model in config.MODEL_PROFILES:
            cfg["model"] = model
        else:
            raise ValueError(f"未知模型档位：{model}")
    for key in ("mtp", "metrics"):
        if key in patch:
            val = patch.get(key)
            if val is None:
                cfg[key] = None
            elif isinstance(val, bool):
                cfg[key] = val
            else:
                raise ValueError(f"{key} 只能是 true/false/null")
    if "extra_args" in patch:
        val = patch.get("extra_args")
        if not isinstance(val, str):
            raise ValueError("extra_args 必须是字符串")
        if len(val) > 800:
            raise ValueError("extra_args 太长（上限 800 字符）")
        cfg["extra_args"] = val.strip()
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    return cfg


def effective_model(cfg: dict = None) -> str:
    cfg = cfg or load_config()
    return cfg.get("model") or config.ACTIVE_MODEL


def effective_flags(cfg: dict = None) -> dict:
    """把"没写就跟随档案/旧开关文件"折算成确定的布尔值。"""
    cfg = cfg or load_config()
    mtp = cfg.get("mtp")
    if mtp is None:
        mtp = not (config.TOOLS / MTP_OFF).exists()
    metrics = cfg.get("metrics")
    if metrics is None:
        metrics = (config.PROJECT_DIR / "配置" / METRICS_ON).exists()
    return {"mtp": bool(mtp), "metrics": bool(metrics)}


# ---------- 启动参数 ----------

def build_args(model: str = None, cfg: dict = None, *, context: int = None, cpu_only=False) -> list[str]:
    """按档案拼 llama-server 命令行。main.py 与网页共用这一份，别抄第二遍。"""
    cfg = cfg or load_config()
    name = model or effective_model(cfg)
    profile = config.MODEL_PROFILES[name]
    flags = effective_flags(cfg)

    backend = Path(profile.get("backend") or config.BACKEND)
    use_context = context or profile.get("context", 131072)
    args = [str(backend / "llama-server.exe"),
            "-m", profile["model"],
            "-c", str(use_context),
            "-ngl", str(profile.get("gpu_layers", 99)),
            "-fa", "on",
            "-ctk", profile.get("cache_type_k", "q8_0"),
            "-ctv", profile.get("cache_type_v", "q8_0"),
            "-np", "1",
            "-b", str(profile.get("batch", 2048)),
            "-ub", str(profile.get("ubatch", 512)),
            "--host", config.HOST, "--port", str(config.PORT)]
    if profile.get("reasoning_off") == "budget":
        args += ["--jinja", "--reasoning-budget", "0"]
    elif profile.get("reasoning_off") == "on":
        args += ["--jinja", "--reasoning-budget", "-1"]
    else:
        args += ["--jinja", "--reasoning", "off"]
    if profile.get("threads"):
        args += ["-t", str(profile["threads"])]
    if profile.get("n_cpu_moe"):
        args += ["--n-cpu-moe", str(profile["n_cpu_moe"])]
    if profile.get("lazy_mode"):
        args += ["-lzm", str(profile["lazy_mode"])]

    # 视觉投影只在低上下文验收时挂；256K 关系抽取再挂会多占约 0.9GB 显存。
    if profile.get("mmproj") and use_context <= profile.get("vision_context", 65536):
        args += ["--mmproj", profile["mmproj"]]

    draft = profile.get("draft")
    if draft and flags["mtp"] and not cpu_only:
        args += ["-md", draft, "--spec-type", "draft-mtp",
                 "--spec-draft-n-max", "4"]

    if profile.get("fit"):
        args += ["--fit", "on"]
    if profile.get("fit_target"):
        args += ["--fit-target", str(profile["fit_target"])]
    if profile.get("moe_cache_mib"):
        args += ["--moe-cache-mib", str(profile["moe_cache_mib"])]
    if profile.get("cpu_moe"):
        args += ["--cpu-moe"]
    if flags["metrics"]:
        args += ["--metrics"]

    extra = (cfg.get("extra_args") or "").strip()
    if extra:
        args += [a for a in re.split(r"\s+", extra) if a]
    if cpu_only:
        args += ["-ngl", "0", "--no-kv-offload"]
    return args


def env_with_backend(backend: str = None) -> dict:
    env = dict(os.environ)
    # paths.local.json 里的路径会被读成 Path，这里统一转字符串再拼 PATH。
    env["PATH"] = f"{backend or config.BACKEND};{config.VENDOR};{env.get('PATH', '')}"
    return env


# ---------- 探活 ----------

def is_up(timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(config.SERVER + "/health", timeout=timeout) as r:
            r.read()
        return True
    except Exception:
        return False


def model_identity() -> dict:
    """实际加载的模型 vs 档案期望。只读 /v1/models，不弹窗、不退出。"""
    name = effective_model()
    profile = config.MODEL_PROFILES.get(name, {})
    path = profile.get("model", "")
    fname = re.split(r"[\\/]", path)[-1] if path else ""
    expected = fname.rsplit(".gguf", 1)[0].lower() if fname else ""
    out = {"expected": expected, "actual": "", "match": None, "file": fname}
    try:
        req = urllib.request.Request(config.SERVER + "/v1/models")
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read().decode("utf-8"))
        ids = [str(x.get("id", "")) for x in data.get("data", [])]
        if not ids:
            return out
        out["actual"] = ids[0]
        if not expected:
            out["match"] = None
            return out
        low = [i.lower() for i in ids]
        out["match"] = any(expected in mid or mid in expected
                           or expected in re.split(r"[\\/]", mid)[-1]
                           for mid in low)
    except Exception:
        pass
    return out


def running_model_name():
    """按服务实际加载的模型识别档位，网页重启或修改待用配置也不会串档。"""
    try:
        with urllib.request.urlopen(config.SERVER + "/v1/models", timeout=0.5) as response:
            ids = [str(item.get("id", "")).lower() for item in json.loads(response.read()).get("data", [])]
        for name, profile in config.MODEL_PROFILES.items():
            filename = re.split(r"[\\/]", profile["model"])[-1].lower().removesuffix(".gguf")
            if filename and any(filename in actual for actual in ids):
                return name
    except (OSError, ValueError, TypeError):
        pass
    return None


def log_tail(n: int = 40) -> list[str]:
    try:
        text = SERVER_LOG.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return lines[-max(1, min(int(n), 200)):]


# ---------- 状态机 ----------

def status() -> dict:
    cfg = load_config()
    name = effective_model(cfg)
    profile = config.MODEL_PROFILES.get(name, {})
    with _lock:
        phase = _state["phase"]
        started_at = _state["started_at"]
        pid = _state["pid"]
        error = _state["error"]
        running_model = _state["model"]
    # 加工页每 2 秒问一次，探活别拖：本机端口，0.6 秒足够，连不上也会立刻拒绝
    up = is_up(0.6)

    # 探活说了算：进程可能是别人起的，也可能是我们起的但已经挂了
    if up and phase != "starting":
        phase = "ready"
        pid = pid or _read_pid()
        running_model = running_model or running_model_name() or name
    elif not up and phase == "ready":
        phase = "stopped"
        error = error or "服务已断开（进程退出或端口被占用）"
    elif phase == "unknown":
        phase = "ready" if up else "stopped"

    elapsed = 0
    if phase in ("starting", "ready") and started_at:
        try:
            elapsed = int(time.time() - datetime.fromisoformat(started_at).timestamp())
        except ValueError:
            elapsed = 0

    return {
        "phase": phase,
        "alive": up,
        "pid": pid,
        "port": config.PORT,
        "endpoint": config.SERVER,
        "model": name,
        "model_label": profile.get("label", name),
        "running_model": running_model,
        "context": profile.get("context"),
        "gpu_layers": profile.get("gpu_layers", 99),
        "elapsed_sec": elapsed,
        "started_at": started_at,
        "error": "" if up else (error or ""),
        "log_tail": log_tail(30) if phase in ("starting", "failed") else [],
        "config": {**cfg, "mtp": effective_flags(cfg)["mtp"],
                   "metrics": effective_flags(cfg)["metrics"]},
        "models": [{"key": k, "label": v.get("label", k),
                    "context": v.get("context")}
                   for k, v in config.MODEL_PROFILES.items()],
        "log_path": str(SERVER_LOG),
    }


def _read_pid() -> int:
    try:
        return int((config.PROJECT_DIR / "配置" / ".service.pid")
                   .read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        return 0


def _write_pid(pid: int) -> None:
    try:
        (config.PROJECT_DIR / "配置" / ".service.pid").write_text(
            str(pid) + "\n", encoding="utf-8")
    except OSError:
        pass


def start(model: str = None, wait: bool = False, *, context: int = None, cpu_only=False) -> dict:
    """起服务。已在跑就原样返回；否则立刻返回 starting，后台等就绪。

    `wait=True` 只给命令行/测试用，网页永远走非阻塞那条。
    """
    global _proc
    cfg = load_config()
    if model:
        cfg = dict(cfg, model=model)
    name = effective_model(cfg)
    profile = config.MODEL_PROFILES.get(name, {})
    backend = profile.get("backend") or config.BACKEND

    with _lock:
        if is_up():
            _state.update(phase="ready", model=_state.get("model") or name, error="")
            return {"ok": True, "phase": "ready", "already": True,
                    "model": _state["model"], "pid": _read_pid()}
        if _state["phase"] == "starting" and _state.get("started_at") and \
                time.time() - _ts(_state["started_at"]) < READY_TIMEOUT_SEC:
            return {"ok": True, "phase": "starting", "already": True,
                    "model": _state.get("model") or name}

        SERVER_LOG.parent.mkdir(parents=True, exist_ok=True)
        log = open(SERVER_LOG, "w", encoding="utf-8")
        try:
            _proc = subprocess.Popen(
                build_args(name, cfg, context=context, cpu_only=cpu_only), cwd=backend,
                env=env_with_backend(backend), stdout=log, stderr=subprocess.STDOUT,
                creationflags=SPAWN)
        except OSError as exc:
            _state.update(phase="failed", error=f"启动失败：{exc}", started_at=_now())
            return {"ok": False, "phase": "failed", "error": str(exc)}
        finally:
            log.close()

        _write_pid(_proc.pid)
        _state.update(phase="starting", started_at=_now(), pid=_proc.pid,
                      model=name, error="")

        process = _proc
    if wait:
        return _await_ready(name, process)
    threading.Thread(target=_await_ready, args=(name, process),
                     name="service-start", daemon=True).start()
    return {"ok": True, "phase": "starting", "model": name, "pid": process.pid}


def ensure_model(name: str, *, context: int = None) -> dict:
    """确保端口上加载的是指定档案。

    本机约定同一时间只有一个 llama-server，所以档位不同就收掉旧进程再起。
    这个函数只给批处理/命令行用；网页轮询不要调，它会阻塞到模型就绪。
    """
    if name not in config.MODEL_PROFILES:
        return {"ok": False, "phase": "failed", "error": f"未知模型档案：{name}"}
    if running_model_name() == name:
        return {"ok": True, "phase": "ready", "model": name, "already": True}
    if is_up():
        stop()
    result = start(name, wait=True, context=context)
    deadline = time.time() + READY_TIMEOUT_SEC
    while time.time() < deadline:
        actual = running_model_name()
        if actual == name:
            return {**result, "ok": True, "phase": "ready", "model": name}
        if not is_up() and result.get("phase") == "failed":
            break
        time.sleep(1.0)
    actual = running_model_name()
    return {**result, "ok": False, "model": actual or name,
            "error": result.get("error") or
                     f"服务实际加载 {actual or '未知模型'}，不是 {name}"}


def _ts(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _await_ready(name: str, process) -> dict:
    deadline = time.time() + READY_TIMEOUT_SEC
    while time.time() < deadline:
        if _proc is not process:
            return {"ok": False, "phase": "stopped"}
        if is_up():
            time.sleep(1.0)              # 端口通了，模型还要一秒才接请求
            ident = model_identity()
            with _lock:
                if _proc is not process:
                    return {"ok": False, "phase": "stopped"}
                _state.update(phase="ready", error="",
                              model=name)
            return {"ok": True, "phase": "ready", "identity": ident}
        if process.poll() is not None:
            tail = log_tail(12)
            msg = "llama-server 启动后退出了"
            for line in reversed(tail):
                if "error" in line.lower() or "failed" in line.lower():
                    msg = line
                    break
            with _lock:
                if _proc is not process:
                    return {"ok": False, "phase": "stopped"}
                _state.update(phase="failed", error=msg)
            return {"ok": False, "phase": "failed", "error": msg}
        time.sleep(1.5)
    with _lock:
        if _proc is not process:
            return {"ok": False, "phase": "stopped"}
        _state.update(phase="failed", error="加载超时（180 秒），看日志尾部")
    return {"ok": False, "phase": "failed", "error": "加载超时（180 秒）"}


def owned_pid() -> int | None:
    with _lock:
        return _proc.pid if _proc is not None and _proc.poll() is None else None


def stop_owned(pid: int) -> None:
    global _proc
    with _lock:
        if _proc is None or _proc.pid != pid:
            return
        if _proc.poll() is None:
            _proc.terminate()
            try:
                _proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                _proc.kill()
                _proc.wait(timeout=5)
        _proc = None
        _state.update(phase="stopped", error="", pid=None)
        if _read_pid() == pid:
            _write_pid(0)


def stop() -> dict:
    global _proc
    with _lock:
        proc = _proc
        _proc = None
        _state.update(phase="stopped", error="", pid=None)
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(8)
        except Exception:                                   # noqa: BLE001
            proc.kill()
    time.sleep(0.5)
    if is_up():
        # 别人起的服务（网页重启过就没有 Popen 了），按进程名收掉。
        # 和 main.py 的老做法一致：这台机器上 llama-server 只该有一个。
        subprocess.call(["taskkill", "/F", "/IM", "llama-server.exe"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.5)
    return {"ok": not is_up(), "phase": "stopped" if not is_up() else "ready"}
