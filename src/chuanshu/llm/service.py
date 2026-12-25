"""本地 llama-server 生命周期适配器。

复用 0.6.8 的服务治理思路，但只保留 2.4 需要的接口。服务只监听
127.0.0.1，已由用户或 LM Studio 启动的外部实例不会被本模块接管或终止。
"""

from __future__ import annotations

import atexit
import json
import os
import pathlib
import subprocess
import threading
import re
import time
from typing import Any, Callable
import urllib.request

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

from .driver import build_llama_server_cli_args
from ..paths import config_dir, data_dir, load_config


_lock = threading.RLock()
_switch_event = threading.Event()
_owned_process: subprocess.Popen[Any] | None = None
_job_handle: Any = None


def _probe(base_url: str, timeout: float = 0.6) -> bool:
    try:
        req = urllib.request.Request(base_url.rstrip("/") + "/health", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def _load_models_config(root_dir: pathlib.Path) -> dict[str, Any] | None:
    payload = load_config(root_dir, "models.json", local_overlay=True)
    return payload if isinstance(payload, dict) else None

def _find_profile(root_dir: pathlib.Path, model_name: str | None = None) -> dict[str, Any] | None:
    cfg = _load_models_config(root_dir) or {}
    name = (model_name or str(cfg.get("active_local") or "")).strip()
    profiles = [dict(profile) for profile in cfg.get("local", []) if isinstance(profile, dict)]
    if name:
        for profile in profiles:
            if profile.get("name") == name:
                return profile
        return None
    # active_local 为空时，自动落到第一个已启用的档案，避免首次使用卡死
    for profile in profiles:
        if profile.get("enabled"):
            return profile
    return None


def available_model_profiles(root_dir: pathlib.Path) -> list[dict[str, Any]]:
    cfg = _load_models_config(root_dir) or {}
    return [dict(profile) for profile in cfg.get("local", []) if isinstance(profile, dict)]


def validate_model_profile(root_dir: pathlib.Path, model_name: str, config_override: dict[str, Any] | None = None) -> dict[str, Any]:
    """校验可切换档案，不返回模型密钥或完整配置。"""
    name = str(model_name or "").strip()
    cfg = config_override if isinstance(config_override, dict) else (_load_models_config(root_dir) or {})
    profiles = [dict(profile) for profile in cfg.get("local", []) if isinstance(profile, dict)]
    profile = next((item for item in profiles if item.get("name") == name), None)
    available = [
        {"name": str(p.get("name") or ""), "label": str(p.get("label") or ""), "enabled": bool(p.get("enabled"))}
        for p in profiles
        if p.get("enabled")
    ]
    if profile is None:
        return {"ok": False, "reason": "unknown_model", "model": name, "available": available}
    if not bool(profile.get("enabled")):
        return {"ok": False, "reason": "disabled_model", "model": name, "label": profile.get("label", ""), "available": available}
    model_path = pathlib.Path(str(profile.get("model") or ""))
    if not model_path.is_absolute():
        model_path = root_dir / model_path
    if not model_path.is_file():
        return {"ok": False, "reason": "model_file_missing", "model": name, "label": profile.get("label", ""), "path": str(model_path), "available": available}
    return {"ok": True, "model": name, "label": profile.get("label", ""), "available": available}


def probe_model_profile(root_dir: pathlib.Path, model_name: str, config_override: dict[str, Any] | None = None) -> dict[str, Any]:
    """真实验证模型档案：GGUF 文件存在、已启用、且能找到 llama-server 可执行文件（不启动进程）."""
    name = str(model_name or "").strip()
    validation = validate_model_profile(root_dir, name, config_override=config_override)
    if not validation.get("ok"):
        return validation
    cfg = config_override if isinstance(config_override, dict) else (_load_models_config(root_dir) or {})
    profile = next((dict(p) for p in cfg.get("local", []) if isinstance(p, dict) and p.get("name") == name), None)
    model_path = pathlib.Path(str((profile or {}).get("model") or ""))
    if not model_path.is_absolute():
        model_path = root_dir / model_path
    executable = _resolve_executable(root_dir, name)
    if executable is None:
        return {"ok": False, "reason": "llama_server_missing", "model": name, "label": validation.get("label", ""), "path": str(model_path), "executable": None}
    return {"ok": True, "model": name, "label": validation.get("label", ""), "path": str(model_path), "executable": str(executable)}


def _resolve_executable(root_dir: pathlib.Path, model_name: str | None = None) -> pathlib.Path | None:
    user_backend = pathlib.Path.home() / ".lmstudio" / "extensions" / "backends" / "llama.cpp-win-x86_64-nvidia-cuda-avx2-2.70.0" / "llama-server.exe"
    candidates: list[str] = [os.environ.get("CHUANSHU_LLAMA_SERVER", "")]
    # 档案级 llama.cpp 后端：不同家族模型可能需要不同版本（如 Qwen4 需 b13032 才能识别 qwen4 分词器）
    if model_name:
        try:
            profile = _find_profile(root_dir, model_name)
        except Exception:
            profile = None
        backend = str((profile or {}).get("backend") or "").strip()
        if backend:
            bp = pathlib.Path(backend)
            if not bp.is_absolute():
                bp = root_dir / bp
            exe = bp if bp.suffix.lower() == ".exe" else bp / "llama-server.exe"
            candidates.append(str(exe))
    candidates.extend([str(root_dir / "runtime" / "llama" / "llama-server.exe"), str(user_backend)])
    for candidate in candidates:
        if candidate and pathlib.Path(candidate).is_file():
            return pathlib.Path(candidate)
    return None


def _resolve_vendor(root_dir: pathlib.Path) -> str:
    configured = os.environ.get("CHUANSHU_CUDA_VENDOR", "")
    if configured:
        return configured
    portable = root_dir / "runtime" / "llama" / "vendor"
    if portable.is_dir():
        return str(portable)
    return str(pathlib.Path.home() / ".lmstudio" / "extensions" / "backends" / "vendor" / "win-llama-cuda-vendor-v2")


def status(base_url: str = "http://127.0.0.1:18767") -> dict[str, Any]:
    with _lock:
        process = _owned_process
        pid = process.pid if process is not None and process.poll() is None else None
    return {"online": _probe(base_url), "owned_pid": pid, "url": base_url}


def actual_model_name(root_dir: pathlib.Path, base_url: str = "http://127.0.0.1:18767") -> str | None:
    """按 llama-server /v1/models 返回的实际路径识别配置档案。"""
    try:
        req = urllib.request.Request(base_url.rstrip("/") + "/v1/models", method="GET")
        with urllib.request.urlopen(req, timeout=1.5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        ids = [str(item.get("id") or item.get("model") or "").lower() for item in payload.get("data", [])]
    except Exception:
        return None
    for profile in _load_profiles(root_dir):
        expected = pathlib.Path(str(profile.get("model", ""))).name.lower()
        if expected and any(expected in model_id or pathlib.Path(model_id).name == expected for model_id in ids):
            return str(profile.get("name"))
    return None


def _load_profiles(root_dir: pathlib.Path) -> list[dict[str, Any]]:
    cfg = _load_models_config(root_dir) or {}
    return [dict(profile) for profile in cfg.get("local", []) if isinstance(profile, dict)]


def _attach_job(process: subprocess.Popen[Any]) -> None:
    """让 Windows 在宿主 Python 进程退出时自动终止 llama-server。"""
    global _job_handle
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, wintypes.INT, wintypes.LPVOID, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION.BasicLimitInformation.LimitFlags
        # 位于结构体偏移 16。偏移 32 是 MaximumWorkingSetSize，写错后
        # KILL_ON_JOB_CLOSE 不会生效，宿主退出时模型就可能残留。
        info = ctypes.create_string_buffer(144)
        ctypes.cast(ctypes.byref(info, 16), ctypes.POINTER(wintypes.DWORD))[0] = 0x2000
        if kernel32.SetInformationJobObject(job, 9, info, ctypes.sizeof(info)) == 0:
            kernel32.CloseHandle(job)
            return
        handle = kernel32.OpenProcess(0x1F0FFF, False, process.pid)
        if not handle or kernel32.AssignProcessToJobObject(job, handle) == 0:
            if handle:
                kernel32.CloseHandle(handle)
            kernel32.CloseHandle(job)
            return
        kernel32.CloseHandle(handle)
        _job_handle = job
    except Exception:
        _job_handle = None


def start_if_needed(
    root_dir: pathlib.Path, port: int = 18767, *, model_name: str | None = None,
) -> dict[str, Any]:
    """检查并异步拉起 active_local，返回 ready/starting/unavailable 状态。"""
    global _owned_process
    base_url = f"http://127.0.0.1:{port}"
    if _probe(base_url):
        return {"ok": True, "phase": "ready", "external": True, "url": base_url}

    with _lock:
        if _owned_process is not None and _owned_process.poll() is None:
            return {"ok": True, "phase": "starting", "owned": True, "pid": _owned_process.pid, "url": base_url}

        profile = _find_profile(root_dir, model_name)
        if profile is None:
            return {
                "ok": False,
                "phase": "unavailable",
                "reason": "no_model_profile",
                "url": base_url,
                "available": [p.get("name") for p in available_model_profiles(root_dir) if p.get("enabled")],
            }
        model_name = str(profile.get("name") or "")
        if not bool(profile.get("enabled")):
            return {
                "ok": False,
                "phase": "unavailable",
                "reason": "disabled_model",
                "url": base_url,
                "model": model_name,
                "available": [p.get("name") for p in available_model_profiles(root_dir) if p.get("enabled")],
            }
        executable = _resolve_executable(root_dir, model_name)
        model_path = pathlib.Path(str(profile.get("model", ""))) if profile else pathlib.Path()
        if profile and not model_path.is_absolute():
            model_path = root_dir / model_path
            profile["model"] = str(model_path)
        if executable is None or not model_path.is_file():
            return {
                "ok": False,
                "phase": "unavailable",
                "reason": "llama_server_missing" if executable is None else "model_file_missing",
                "url": base_url,
                "model": profile.get("name") if profile else None,
                "executable": str(executable) if executable else None,
                "model_path": str(model_path),
                "model_exists": model_path.is_file() if profile else False,
            }

        runtime_data_dir = data_dir(root_dir)
        runtime_data_dir.mkdir(parents=True, exist_ok=True)
        kv_slot_dir = runtime_data_dir / "kv_slots"
        kv_slot_dir.mkdir(parents=True, exist_ok=True)
        log_path = runtime_data_dir / "llama-server.log"
        log = log_path.open("a", encoding="utf-8")
        args = build_llama_server_cli_args(profile, port=port, kv_slot_dir=kv_slot_dir)
        args[0:0] = [str(executable)]
        env = os.environ.copy()
        vendor = _resolve_vendor(root_dir)
        if executable and (executable.parent / "cublas64_12.dll").is_file():
            vendor = str(executable.parent)
        env["PATH"] = vendor + os.pathsep + env.get("PATH", "")
        try:
            _owned_process = subprocess.Popen(
                args,
                cwd=str(executable.parent),
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            _attach_job(_owned_process)
        except OSError as exc:
            log.close()
            return {"ok": False, "phase": "failed", "url": base_url, "error": str(exc)}
        log.close()
        return {"ok": True, "phase": "starting", "owned": True, "pid": _owned_process.pid, "url": base_url}


def _listener_pid(port: int) -> int | None:
    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
    except OSError:
        return None
    suffix = f":{port}"
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 5 and fields[0].upper() == "TCP" and fields[1].endswith(suffix) and fields[3].upper() == "LISTENING":
            try:
                return int(fields[4])
            except ValueError:
                return None
    return None


def _is_llama_process(pid: int) -> bool:
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
    except OSError:
        return False
    if re.search(r'"llama-server\.exe"', result.stdout, re.IGNORECASE):
        return True
    try:
        ps = subprocess.run(
            ["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {pid} -ErrorAction SilentlyContinue).ProcessName"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
        return ps.stdout.strip().lower() == "llama-server"
    except OSError:
        return False


def _stop_port_listener(port: int, owned_pid: int | None = None) -> dict[str, Any]:
    pid = _listener_pid(port)
    if pid is None:
        if owned_pid is not None:
            stop_owned()
            return {"ok": True, "stopped": True, "reason": "owned_process_not_listening"}
        return {"ok": True, "stopped": False, "reason": "no_listener"}
    if owned_pid is None or pid != owned_pid:
        return {"ok": False, "stopped": False, "reason": "foreign_process", "pid": pid}
    if not _is_llama_process(pid):
        return {"ok": False, "stopped": False, "reason": "foreign_process", "pid": pid}
    result = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        fallback = subprocess.run(
            ["powershell", "-NoProfile", "-Command", f"Stop-Process -Id {pid} -Force -ErrorAction Stop"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if fallback.returncode != 0:
            return {"ok": False, "stopped": False, "reason": "taskkill_failed", "pid": pid, "detail": (result.stderr or fallback.stderr).strip()}
    for _ in range(30):
        if _listener_pid(port) is None:
            return {"ok": True, "stopped": True, "pid": pid}
        time.sleep(0.5)
    return {"ok": False, "stopped": False, "reason": "listener_still_active", "pid": pid}


_UNSET: Any = object()


def _switch_model_impl(
    root_dir: pathlib.Path,
    model_name: str,
    port: int = 18767,
    *,
    previous_model: str | None = None,
    previous_overlay_bytes: bytes | None | Any = _UNSET,
    progress: Callable[[str, str], None] | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """只允许切换到已启用且存在的档案，并在失败时恢复原配置。

    设置页保存时会先把新配置写入 models.local.json 再调用本函数，因此必须由调用方
    传入切换前的实际运行档案（previous_model）与旧覆盖文件快照（previous_overlay_bytes），
    否则会把“刚写入的新 active_local”误判为旧档案而跳过真正的重启。
    """
    global _owned_process

    def _report(stage: str, message: str) -> None:
        if progress is None:
            return
        try:
            progress(stage, message)
        except Exception:
            pass

    _report("validating", f"正在校验目标模型档案 {model_name}…")
    validation = validate_model_profile(root_dir, model_name)
    if not validation.get("ok"):
        _report("failed", "目标模型档案校验未通过")
        return {"ok": False, "phase": "blocked", **validation}
    local_cfg_path = config_dir(root_dir) / "models.local.json"
    try:
        old_cfg = _load_models_config(root_dir) or {}
        if previous_overlay_bytes is _UNSET:
            restore_bytes: bytes | None = local_cfg_path.read_bytes() if local_cfg_path.exists() else None
        else:
            restore_bytes = previous_overlay_bytes
    except (OSError, ValueError) as exc:
        return {"ok": False, "phase": "failed", "reason": "config_read_failed", "detail": str(exc)}
    old_name = str(previous_model or "").strip() or str(old_cfg.get("active_local") or "").strip()
    base_url = f"http://127.0.0.1:{port}"

    def _restore_old_config() -> None:
        if not persist:
            return
        if restore_bytes is None:
            if local_cfg_path.exists():
                local_cfg_path.unlink()
        else:
            local_cfg_path.write_bytes(restore_bytes)

    with _lock:
        owned_pid = _owned_process.pid if _owned_process is not None and _owned_process.poll() is None else None
    if old_name == model_name and _probe(base_url):
        loaded = actual_model_name(root_dir, base_url) or old_name
        if loaded == model_name:
            _report("ready", f"{model_name} 已是当前驻留模型")
            return {"ok": True, "phase": "ready", "model": model_name, "url": base_url, "unchanged": True}
    _report("stopping", f"正在释放当前驻留模型（{old_name or '旧模型'}）占用的推理槽…")
    stop_result = _stop_port_listener(port, owned_pid=owned_pid)
    if not stop_result.get("ok"):
        _report("failed", "旧模型进程不由图书馆管理，无法安全切换")
        return {"ok": False, "phase": "blocked", "model": model_name, "reason": "model_process_not_owned", "stop": stop_result}
    with _lock:
        if _owned_process is not None:
            # taskkill 停掉旧服务后必须回收旧进程句柄并置空；否则 start_if_needed 会误把
            # 刚被杀的旧进程当作“仍在启动”，随后轮询看到它已退出就误判 target_process_exited 并回滚。
            if _owned_process.poll() is None:
                try:
                    _owned_process.wait(timeout=5)
                except Exception:
                    pass
            _owned_process = None
    _report("starting", f"正在启动目标模型 {model_name}…")
    if persist:
        try:
            overlay = json.loads(local_cfg_path.read_text(encoding="utf-8")) if local_cfg_path.exists() else {}
            if not isinstance(overlay, dict):
                raise ValueError("本机模型配置必须是 JSON 对象")
            overlay["active_local"] = model_name
            local_cfg_path.parent.mkdir(parents=True, exist_ok=True)
            local_cfg_path.write_text(json.dumps(overlay, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError) as exc:
            _restore_old_config()
            _report("failed", "写入模型切换配置失败，已保留原配置")
            return {"ok": False, "phase": "failed", "model": model_name, "reason": "config_write_failed", "detail": str(exc)}

    def start_selected(name: str) -> dict[str, Any]:
        if persist:
            return start_if_needed(root_dir, port=port)
        return start_if_needed(root_dir, port=port, model_name=name)

    started = start_selected(model_name)
    if not started.get("ok"):
        _restore_old_config()
        if old_name:
            start_selected(old_name)
        _report("rolled_back", f"目标模型启动失败，已恢复原模型 {old_name or '默认'}")
        return {"ok": False, "phase": started.get("phase", "failed"), "model": model_name, "reason": "target_start_failed", "start": started, "rolled_back_to": old_name or None}
    _report("loading", f"正在加载模型权重 {model_name}，请稍候…")
    for _ in range(90):
        owner = _owned_process
        if owner is not None and owner.poll() is not None:
            exit_code = owner.poll()
            _restore_old_config()
            if old_name:
                start_selected(old_name)
            _report("rolled_back", f"目标模型进程异常退出，已恢复原模型 {old_name or '默认'}")
            return {
                "ok": False,
                "phase": "failed",
                "model": model_name,
                "reason": "target_process_exited",
                "exit_code": exit_code,
                "rolled_back_to": old_name or None,
            }
        if _probe(base_url):
            loaded = actual_model_name(root_dir, base_url)
            if not loaded or loaded == model_name:
                _report("ready", f"{model_name} 已就绪，正在恢复业务路由")
                return {"ok": True, "phase": "ready", "model": model_name, "url": base_url, "actual_model": loaded or model_name}
        time.sleep(2)
    _restore_old_config()
    stop_owned()
    if old_name:
        start_selected(old_name)
    _report("rolled_back", f"等待目标模型就绪超时，已恢复原模型 {old_name or '默认'}")
    return {"ok": False, "phase": "timeout", "model": model_name, "reason": "target_health_timeout", "url": base_url, "rolled_back_to": old_name or None}


def switch_model(
    root_dir: pathlib.Path,
    model_name: str,
    port: int = 18767,
    *,
    previous_model: str | None = None,
    previous_overlay_bytes: bytes | None | Any = _UNSET,
    progress: Callable[[str, str], None] | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """对外切换入口：标记切换窗口，避免并发聊天把换模型间隙误判成“馆长已下线”。"""
    _switch_event.set()
    try:
        return _switch_model_impl(
            root_dir,
            model_name,
            port=port,
            previous_model=previous_model,
            previous_overlay_bytes=previous_overlay_bytes,
            progress=progress,
            persist=persist,
        )
    finally:
        _switch_event.clear()


def ensure_model_loaded(
    root_dir: pathlib.Path,
    model_name: str,
    port: int = 18767,
    *,
    current_model: str | None = None,
) -> dict[str, Any]:
    """按业务路由幂等确保常驻模型为目标档案；已是目标模型时零开销返回."""
    target = str(model_name or "").strip()
    if not target:
        return {"ok": False, "phase": "blocked", "reason": "empty_model"}
    validation = validate_model_profile(root_dir, target)
    if not validation.get("ok"):
        return {"ok": False, "phase": "blocked", **validation}
    base_url = f"http://127.0.0.1:{port}"
    with _lock:
        online = _probe(base_url)
        loaded = actual_model_name(root_dir, base_url) if online else None
        if online and (loaded == target or (loaded is None and current_model == target)):
            return {"ok": True, "phase": "ready", "model": target, "url": base_url, "unchanged": True}
        local_cfg_path = config_dir(root_dir) / "models.local.json"
        try:
            prev_bytes: bytes | None = local_cfg_path.read_bytes() if local_cfg_path.exists() else None
        except OSError:
            prev_bytes = None
        prev = str(current_model or "").strip() or loaded or str((_load_models_config(root_dir) or {}).get("active_local") or "").strip()
        if prev == target and online:
            return {"ok": True, "phase": "ready", "model": target, "url": base_url, "unchanged": True}
        return switch_model(
            root_dir,
            target,
            port=port,
            previous_model=prev or None,
            previous_overlay_bytes=prev_bytes,
            persist=False,
        )


def stop(root_dir: pathlib.Path | None = None, port: int = 18767) -> dict[str, Any]:
    """停止由当前图书馆进程管理的本地模型。外部模型进程不强制终止。"""
    with _lock:
        process = _owned_process
    if process is None or process.poll() is not None:
        return {"ok": True, "stopped": False, "reason": "external_or_not_owned"}
    stop_owned()
    return {"ok": True, "stopped": True, "pid": process.pid}


def stop_owned() -> None:
    global _owned_process
    with _lock:
        process = _owned_process
        _owned_process = None
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


atexit.register(stop_owned)
