"""无副作用的进程探活，以及 CLI / 网页共用的单槽锁。"""
from __future__ import annotations

import os
import json
import time
from contextlib import contextmanager
from pathlib import Path


def replace_file(source, destination):
    """Windows 上读者短暂打开文件时，等待句柄释放再原子发布。"""
    for delay in (0.02, 0.04, 0.08, 0.16, 0.32):
        try:
            os.replace(source, destination)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)
    os.replace(source, destination)


def pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5  # 无权限的进程仍然占用锁
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@contextmanager
def _guard(path):
    """操作 PID 文件时持有操作系统文件锁，防止两方同时回收旧锁。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".guard").open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            for i in range(50):
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if i == 49:
                        raise RuntimeError("加工队列正忙，请稍后再试。") from None
                    time.sleep(0.02)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def lock_pids(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, int):
            return value, 0
        return int(value.get("owner") or 0), int(value.get("worker") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return 0, 0


def clean_dead_lock(path):
    with _guard(path):
        if path.exists() and not any(pid_alive(p) for p in lock_pids(path)):
            path.unlink(missing_ok=True)


def acquire_lock(path: Path) -> None:
    """以独占创建方式抢锁；锁归启动者持有，子进程收尾后才释放。"""
    with _guard(path):
        if path.exists():
            if any(pid_alive(p) for p in lock_pids(path)):
                raise RuntimeError("已有加工任务正在运行，请稍后再试。")
            path.unlink(missing_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            stream.write(str(os.getpid()) + "\n")


def set_worker(path, pid):
    with _guard(path):
        owner, _ = lock_pids(path)
        if owner != os.getpid():
            raise RuntimeError("加工锁已变化，请重试。")
        tmp = path.with_suffix(".worker.tmp")
        tmp.write_text(json.dumps({"owner": owner, "worker": pid}), encoding="utf-8")
        tmp.replace(path)


def release_lock(path: Path) -> None:
    with _guard(path):
        if lock_pids(path)[0] == os.getpid():
            path.unlink(missing_ok=True)
