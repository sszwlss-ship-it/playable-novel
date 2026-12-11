"""加工任务队列：单槽串行、持锁、解析子进程 marker、每秒写心跳。

为什么要有这个文件：
    `run_novel.py` 自己不加锁，也不写任何进度状态。网页要显示"第 7 片正在跑"，
    只能由外面起进程、读它的 stdout、把状态落盘。这个模块就是那层"外面"。

任务类型（2026-12-05 起不止解说）：
    recap   解说         run_novel.py        逐片，有 [CHUNK_*] marker
    graph   人物关系     panorama_temporal.py 读解说稿出多幕图
    dossier 人物设定     dossier_build.py     读多幕图出人物档案
    tag     打标         tag_webnovel.py     读原文做多维打标
    art     生图         art_pipeline.py    单张封面或人物定妆照

对外形状：
    r = Runner()
    r.start()                          # 起后台线程；顺带把上次残局收拾掉
    tid = r.enqueue("北岸来信", "recap", only=7)
    r.status()                         # 给 /api/process 用，可直接 json 化
    r.stop()

状态文件 `输出/.task.json` 每秒重写一次（约 300 字节，原子替换），
锁沿用 `输出/.running`（PID），与 `main.py` 的菜单入口互斥。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import config
import bookinfo
import process_utils

OUT_DIR = config.OUT_DIR
TASK_FILE = OUT_DIR / ".task.json"
LOG_FILE = OUT_DIR / ".task.log"
LOCK_FILE = OUT_DIR / ".running"

SCHEMA_VERSION = 2
DEFAULT_AVG_SEC = 45.5          # 历史样本均值，仅在没有历史时兜底
HEARTBEAT_SEC = 1.0
METRICS_URL = "http://127.0.0.1:1234/metrics"

# [CHUNK_START] 7 1990-2683 / [CHUNK_DONE] 7 92 / [CHUNK_FAIL] 7
MARKER_RE = re.compile(r"^\[CHUNK_(START|FAIL|DONE)\]\s+(\d+)(?:\s+(\S+))?")
# 非解说任务的粗进度：[STEP] 3 12 抽人物设定
STEP_RE = re.compile(r"^\[STEP\]\s+(\d+)\s+(\d+)(?:\s+(.*))?$")
RECAP_PLAN_RE = re.compile(r"^\[RECAP_PLAN\]\s+(\d+)\s+(\d+)\s*$")

STAGE_LABELS = {
    "recap": "解说",
    "graph": "人物关系",
    "dossier": "人物设定",
    "tag": "打标",
    "art": "生图",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def stage_label(action: str) -> str:
    return STAGE_LABELS.get(action or "recap", action or "解说")


def parse_marker(line: str):
    """把一行 stdout 解析成 (event, chunk_no, payload)；不是 marker 返回 None。"""
    m = MARKER_RE.match(line.strip())
    if not m:
        return None
    event, no, payload = m.group(1).lower(), int(m.group(2)), m.group(3)
    if event == "done":
        try:
            payload = float(payload) if payload is not None else None
        except ValueError:
            payload = None
    return event, no, payload


def parse_step(line: str):
    """[STEP] i n 说明 → (i, n, 说明)；不是返回 None。"""
    m = STEP_RE.match(line.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), (m.group(3) or "").strip()


def eta_from(avg_sec: float, remaining: int) -> int:
    """剩余片数 × 平均单片耗时。平均未知时用兜底值。"""
    return max(0, int(round((avg_sec or DEFAULT_AVG_SEC) * max(0, remaining))))


def recent_avg_sec(md_path: Path, n: int = 5):
    """从本书的 耗时质量.jsonl 取最近 n 条，算平均耗时；取不到返回 None。"""
    p = Path(str(md_path) + ".metrics.jsonl")
    if not p.exists():
        p = Path(md_path).parent / "耗时质量.jsonl"
    if not p.exists():
        return None
    secs = []
    try:
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines()[-n:]:
            line = line.strip()
            if not line:
                continue
            try:
                secs.append(float(json.loads(line).get("elapsed_sec") or 0))
            except (ValueError, TypeError):
                continue
    except OSError:
        return None
    secs = [s for s in secs if s > 0]
    return sum(secs) / len(secs) if secs else None


def chunk_total(md_path: Path):
    """启动时读取已保存的计划，解说进程随后会报告实际计划。"""
    plan = Path(str(md_path) + ".plan.json")
    if plan.exists():
        try:
            return len(json.loads(plan.read_text(encoding="utf-8")).get("chunks") or [])
        except (OSError, ValueError):
            pass
    return None


def completed_chunks(md_path, total=None):
    try:
        written = bookinfo.read_progress(md_path.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        return []
    return sorted(i + 1 for i in written if not total or i < total)


def probe_metrics(url: str = METRICS_URL, timeout: float = 0.4):
    """读 llama-server 的 tokens_predicted_total；没开 --metrics 时返回 None。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            text = r.read().decode("utf-8", "ignore")
    except Exception:
        return None
    m = re.search(r"tokens_predicted_total\s+([0-9.eE+]+)", text)
    if not m:
        return None
    try:
        return int(float(m.group(1)))
    except ValueError:
        return None


def _pid_alive(pid: int) -> bool:
    """PID 是否仍存活。

    Windows 不能用 os.kill(pid, 0) —— 那边只认 CTRL_C/CTRL_BREAK 两个信号，
    其它值的行为跟 POSIX 完全不是一回事。用 tasklist，与 main.py 保持一致。
    """
    return process_utils.pid_alive(pid)


def load_state() -> dict:
    if TASK_FILE.exists():
        try:
            data = json.loads(TASK_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if "schemaVersion" not in data and "schema_version" in data:
                    data["schemaVersion"] = data["schema_version"]
                data.setdefault("queue", [])
                data.setdefault("recent", [])
                data.setdefault("current", None)
                return data
        except (OSError, ValueError):
            pass
    return {"schemaVersion": SCHEMA_VERSION, "schema_version": SCHEMA_VERSION,
            "queue": [], "current": None,
            "recent": [], "tick": 0}


def save_state(state: dict) -> None:
    """原子替换写，避免前端读到半截 JSON。

    tick 必须写到传进来的这个 dict 上：上一版写的是 dict 副本，调用方的
    tick 永远不涨，心跳看起来像卡死（实测一直停在 9）。
    """
    state["schema_version"] = SCHEMA_VERSION
    state["schemaVersion"] = SCHEMA_VERSION
    state["server_now"] = _now_iso()
    state["tick"] = int(state.get("tick", 0)) + 1
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TASK_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    process_utils.replace_file(tmp, TASK_FILE)


def recover(state: dict) -> dict:
    """启动时收拾上次的残局。

    - current 降级为 failed（没有进程在跑的时候它一定是脏的）
    - queue 里残留的 running 退回 queued。**上一版漏了这一步**：重启后 _loop
      只找 queued，前端又过滤掉 running，那些书既不会跑也不会显示，成了隐形僵尸。
    - 锁文件里的 PID 已经不在了才删
    """
    interrupted = [state["current"]] if state.get("current") else []
    queued = []
    for task in state.get("queue") or []:
        if task.get("state") == "running":
            interrupted.append(task)
        elif task.get("state") == "queued" and not any(t.get("id") == task.get("id") for t in queued):
            queued.append(task)
    interrupted_ids = {t.get("id") for t in interrupted}
    state["queue"] = [t for t in queued if t.get("id") not in interrupted_ids]
    state["current"] = None
    entries = [dict(t, state="failed", reason="上次加工被中断，可手动继续。", ended_at=_now_iso()) for t in interrupted]
    seen = set()
    recent = []
    for task in entries + (state.get("recent") or []):
        if task.get("id") not in seen:
            recent.append(task)
            seen.add(task.get("id"))
    state["recent"] = recent[:20]

    if LOCK_FILE.exists():
        process_utils.clean_dead_lock(LOCK_FILE)
    return state


class Runner:
    """单槽串行执行器。一个进程同时只跑一本的一个阶段，其余排队。"""

    def __init__(self, out_dir: Path = None):
        global OUT_DIR, TASK_FILE, LOG_FILE, LOCK_FILE
        if out_dir is not None:
            OUT_DIR = Path(out_dir)
            TASK_FILE = OUT_DIR / ".task.json"
            LOG_FILE = OUT_DIR / ".task.log"
            LOCK_FILE = OUT_DIR / ".running"
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._seq = 0
        self.state = recover(load_state())
        self._thread = None
        self._metrics_on = True      # 探测失败一次就关掉，不再每轮打服务器
        self._proc = None
        self._cancelled = set()

    # ---------- 对外 ----------

    def start(self) -> "Runner":
        save_state(self.state)
        self._thread = threading.Thread(target=self._loop, name="task-runner", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            cur = self.state.get("current")
        if cur:
            self.cancel(cur["id"])
        if self._thread:
            self._thread.join(timeout=6)

    def _new_id(self) -> str:
        """时间戳 + 进程内序号。上一版取模 10^7，2 小时 46 分就会撞号，
        而 _finish 是按 id 删队列的，撞号会误删别人的任务。"""
        while True:
            self._seq += 1
            tid = f"t{int(time.time() * 1000)}-{self._seq}"
            used = {t.get("id") for t in self.state.get("queue", [])}
            used |= {t.get("id") for t in self.state.get("recent", [])}
            if tid not in used:
                return tid

    def enqueue(self, book: str, action: str = "recap", *, front: bool = False, **args) -> str:
        action = (action or "recap").strip().lower()
        if action not in STAGE_LABELS:
            raise ValueError(f"未知任务类型：{action}")
        with self._lock:
            active = [self.state.get("current")] + self.state["queue"]
            if any(t and t.get("book") == book and (t.get("action") or "recap") == action
                   and (action != "art" or self._art_positions(t.get("args") or {}) & self._art_positions(args)) for t in active):
                raise ValueError("这本书的同一任务已在队列中，请等待或取消后重试。")
            tid = self._append_task(book, action, args, front=front)["id"]
            save_state(self.state)
        self._wake.set()
        return tid

    @staticmethod
    def _art_position(args):
        return args.get("target", "theme"), args.get("character", ""), args.get("place", "")

    @classmethod
    def _art_positions(cls, args):
        return {cls._art_position(image) for image in (args.get("plan") or [args])}

    def _append_task(self, book, action, args, *, front=False):
        task = {
            "id": self._new_id(), "book": book, "action": action, "label": stage_label(action),
            "args": {k: v for k, v in args.items() if v not in (None, "")},
            "state": "queued", "enqueued_at": _now_iso(),
        }
        if front:
            self.state["queue"].insert(0, task)
        else:
            self.state["queue"].append(task)
        return task

    @staticmethod
    def _art_config(args):
        """同一批图片共用的一套生成参数；人物/地点是每张自己的，不参与比较。"""
        brief = args.get("brief") or {}
        return (args.get("style", ""), args.get("profile", ""), args.get("prompt", ""),
                tuple(sorted(brief.items())) if isinstance(brief, dict) else brief)

    @classmethod
    def _batch_config(cls, task):
        plan = (task.get("args") or {}).get("plan") or []
        return cls._art_config(plan[0]) if plan else cls._art_config(task.get("args") or {})

    def enqueue_art(self, book, plan, *, front=False):
        """一批图片合成一条任务；已有同配置的排队批次时把新图并进去。

        为什么合成一条：`art_batch.generate` 会一次写完画面设定再统一切 ComfyUI，
        按张建任务等于每张都停/起一遍文本模型和 ComfyUI（实测多花 60-80 秒/张）。
        """
        with self._lock:
            cur = self.state.get("current")
            running = cur if (cur and cur.get("action") == "art" and cur.get("book") == book) else None
            running_positions = self._art_positions(running.get("args") or {}) if running else set()
            queued = [t for t in self.state["queue"]
                      if t.get("action") == "art" and t.get("book") == book]
            requested = [self._art_position(args) for args in plan]
            if running_positions & set(requested):
                raise ValueError("同一位置已有生图批次，请等它完成。")
            for task in queued:
                prior = self._art_positions(task.get("args") or {})
                if prior & set(requested) and self._batch_config(task) != self._art_config(plan[0]):
                    raise ValueError("同一位置已有不同配置的任务")
            target = next((task for task in queued
                           if (task.get("args") or {}).get("plan")
                           and self._batch_config(task) == self._art_config(plan[0])), None)
            if target is not None:
                known = self._art_positions(target["args"])
                extra = [args for args in plan if self._art_position(args) not in known]
                target["args"]["plan"].extend(extra)
                save_state(self.state)
                self._wake.set()
                return [target["id"]]
            task = self._append_task(book, "art", {"plan": list(plan)}, front=front)
            save_state(self.state)
        self._wake.set()
        return [task["id"]]

    def status(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self.state, ensure_ascii=False))

    def cancel(self, tid: str) -> bool:
        """排队任务立即撤单；运行任务终止子进程，保留已完成片供续跑。"""
        with self._lock:
            cur = self.state.get("current")
            if cur and cur.get("id") == tid:
                self._cancelled.add(tid)
                cur["state"] = "cancelling"
                proc = self._proc
                save_state(self.state)
            else:
                task = next((t for t in self.state["queue"] if t.get("id") == tid), None)
                if not task:
                    return False
                self._finish(task, "cancelled", "已取消加工。")
                return True
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        return True

    # ---------- 内部 ----------

    def _loop(self) -> None:
        last_beat = 0.0
        while not self._stop.is_set():
            try:
                with self._lock:
                    task = next((t for t in self.state["queue"]
                                 if t.get("state") == "queued"), None)
                if task is None:
                    if time.time() - last_beat >= HEARTBEAT_SEC:
                        with self._lock:
                            save_state(self.state)
                        last_beat = time.time()
                    self._wake.wait(HEARTBEAT_SEC)
                    self._wake.clear()
                    continue
                self._run_one(task)
                last_beat = 0.0
            except Exception as exc:                          # noqa: BLE001
                # 线程绝不能因为一个坏任务整个死掉——死了就只剩下最后一次写的
                # .task.json，队列永远不再动，前端看起来像"队列卡住"。
                with self._lock:
                    self.state["last_error"] = f"{_now_iso()} {type(exc).__name__}: {exc}"
                    save_state(self.state)
                time.sleep(2)

    def _run_one(self, task: dict) -> None:
        action = task.get("action") or "recap"
        book = task.get("book") or ""
        txt = config.ROOT / f"{book}.txt"
        if not txt.exists():
            self._finish(task, "failed", f"找不到原文：输入/{book}.txt")
            return
        pre = self._precheck(action, book)
        if pre:
            self._finish(task, "failed", pre)
            return

        md = config.out_path(book)
        total = chunk_total(md) if action == "recap" else None
        with self._lock:
            if not any(t.get("id") == task["id"] for t in self.state["queue"]):
                return  # 已被取消，不能再启动
            self.state["queue"] = [t for t in self.state["queue"] if t.get("id") != task["id"]]
            task["state"] = "running"
            task["started_at"] = _now_iso()
            self.state["current"] = {
                "id": task["id"], "book": book, "action": action,
                "label": stage_label(action), "stage": action, "state": "running",
                "started_at": task["started_at"], "elapsed_sec": 0,
                "chunk_no": None,
                "chunk_total": total,
                "chunk_done": 0, "eta_sec": None, "step": 0, "step_total": None,
                "step_note": "",
                "args": task.get("args") or {}, "failed_chunks": [],
                "tokens_done": None, "tokens_est": None,
                "tokens_source": "estimate", "retry": 0,
            }
            if action == "recap":
                self.state["current"].update(chunk_completed=completed_chunks(md, total), chunk_planned=None)
            save_state(self.state)

        baseline = probe_metrics() if (self._metrics_on and action == "recap") else None
        if action == "recap" and baseline is None:
            self._metrics_on = False

        t0 = time.time()
        heartbeat = threading.Thread(target=self._beat,
                                     args=(t0, baseline, action == "recap", task["id"]),
                                     name="task-heartbeat", daemon=True)
        acquired = False
        try:
            acquired = self._acquire_lock_waiting(task)
            if not acquired:
                return
            if action == "art":
                heartbeat.start()
                self._run_art(task)
                return
            import model_service
            # 默认沿用当前服务模型；显式设置 NOVEL_STAGE_MODELS=1 才按工序切档，
            # 避免测试或网页随手起一个任务就把别人正在跑的模型换掉。
            stage_name = (config.stage_model(action)
                          if os.environ.get("NOVEL_STAGE_MODELS") == "1" else "")
            if not model_service.is_up():
                # 点任务就该把模型拉起来，不能让用户先去顶栏点"启动服务"。
                target_model = stage_name or model_service.effective_model()
                self._on_line(f"[STEP] 1 1 启动文本模型 {target_model}")
                started = model_service.start(target_model)
                if not started.get("ok"):
                    raise RuntimeError(started.get("error")
                                       or "文本模型启动失败，请查看记录/server.log")
                if not self._await_model(model_service, task["id"]):
                    with self._lock:
                        self._finish(task, "cancelled", "已取消加工。")
                    return
            elif stage_name:
                switched = model_service.ensure_model(stage_name)
                if not switched.get("ok"):
                    raise RuntimeError(
                        f"切换到阶段模型 {stage_name} 失败："
                        f"{switched.get('error') or switched}")
            cmd = self._command(action, txt, md, task.get("args") or {})
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(LOG_FILE, "a", encoding="utf-8") as log:
                log.write(f"\n===== {_now_iso()} {stage_label(action)} 《{book}》=====\n")
                log.flush()
                with self._lock:
                    if task["id"] in self._cancelled:
                        self._finish(task, "cancelled", "已取消加工。")
                        return
                    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
                    # 子进程与实际启动的模型共用档位，避免提示词/上下文口径漂移。
                    service = model_service.status()
                    env["NOVEL_ACTIVE_MODEL"] = (
                        stage_name or service.get("running_model")
                        or model_service.effective_model())
                    proc = subprocess.Popen(
                        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, bufsize=1, encoding="utf-8", errors="replace", env=env,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        cwd=str(config.PROJECT_DIR))
                    self._proc = proc
                    process_utils.set_worker(LOCK_FILE, proc.pid)
                heartbeat.start()
                for line in proc.stdout or []:
                    log.write(line)
                    log.flush()
                    self._on_line(line)
                code = proc.wait()
            cur = self.state.get("current") or {}
            if task["id"] in self._cancelled:
                self._finish(task, "cancelled", "已取消加工，已完成内容已保留。")
            elif code != 0 or cur.get("failed_chunks"):
                self._finish(task, "failed", "部分内容未能完成，请重试失败片或继续加工。")
            else:
                self._finish(task, "done", None)
        except Exception as e:                                # noqa: BLE001
            self._finish(task, "failed",
                         str(e) or "加工未能启动，请检查模型服务与输入文件。")
        finally:
            with self._lock:
                self._proc = None
                self._cancelled.discard(task["id"])
            if acquired:
                process_utils.release_lock(LOCK_FILE)

    def _acquire_lock_waiting(self, task: dict) -> bool:
        """抢加工锁；被别的进程（菜单入口、手工脚本）占着就等，不判失败。

        以前这里直接抛 RuntimeError，网页上排好的任务会秒失败成
        「已有加工任务正在运行」，用户看到的就是「这本书启动不了」。
        锁总会被释放，等即可；等待期间状态栏写清楚在等哪个 PID。
        返回 False 表示任务已取消或执行器已停止。
        """
        while True:
            try:
                process_utils.acquire_lock(LOCK_FILE)
                return True
            except RuntimeError:
                if self._stop.is_set() or task["id"] in self._cancelled:
                    self._finish(task, "cancelled", "已取消加工。")
                    return False
                try:
                    owner = process_utils.lock_pids(LOCK_FILE)[0]
                except (OSError, ValueError, TypeError):
                    owner = 0
                with self._lock:
                    cur = self.state.get("current")
                    if cur and cur.get("id") == task["id"]:
                        cur["step_note"] = (f"等待其他进程释放加工锁（PID {owner}）"
                                            if owner else "等待其他进程释放加工锁")
                        save_state(self.state)
                time.sleep(3)

    def _await_model(self, model_service, task_id: str) -> bool:
        """等文本模型就绪，期间可取消；返回 False 表示被取消。"""
        deadline = time.monotonic() + model_service.READY_TIMEOUT_SEC
        while time.monotonic() < deadline:
            if task_id in self._cancelled:
                return False
            if model_service.is_up(timeout=0.5):
                return True
            if model_service.status().get("phase") == "failed":
                raise RuntimeError("文本模型启动失败，请查看记录/server.log")
            time.sleep(0.5)
        raise RuntimeError("文本模型加载超时，请查看记录/server.log")

    def _run_art(self, task: dict) -> None:
        import art_batch
        import art_pipeline
        import model_service

        task_id = task["id"]

        def step(number, note):
            self._on_line(f"[STEP] {number} 3 {note}")

        def cancelled():
            with self._lock:
                return task_id in self._cancelled

        assets = []
        args = task.get("args") or {}
        state, reason = "done", None
        try:
            if args.get("plan"):
                def batch_step(number, total, note):
                    self._on_line(f"[STEP] {number} {total} {note}")

                art_batch.generate(task["book"], args["plan"], step=batch_step, cancelled=cancelled, assets=assets)
            else:
                service = model_service.status()
                if service["alive"] or service["phase"] == "starting":
                    # 单槽执行器此刻没有别的本项目任务在跑，文本服务只可能是遗留常驻，
                    # 直接收掉换 ComfyUI，不再把"用户手动停模型"当成必要条件。
                    model_service.stop()
                    if model_service.is_up():
                        raise art_pipeline.ArtError("文本模型未能停止，请手动关闭后重试。")
                assets.append(art_pipeline.generate(task["book"], args, step=step, cancelled=cancelled))
        except art_pipeline.ArtCancelled:
            state, reason = "cancelled", "已取消生图，已完成图片已保留。"
        except (ValueError, RuntimeError, OSError) as error:
            state, reason = "failed", str(error)
        result = {"asset": assets[0], "assets": assets} if assets else None
        self._finish(task, state, reason, result=result)

    def _precheck(self, action: str, book: str) -> str:
        """入队时放行、真跑时才发现东西不齐，比在队列里跑一趟再失败好。"""
        if action == "recap":
            return ""
        if action in ("graph", "dossier"):
            md = config.find_md(book)
            if not md or not md.exists():
                return "还没有解说稿，先跑解说"
        if action == "dossier":
            tpath = config.temporal_json_path(book)
            if not tpath.exists():
                return "还没有人物关系数据，先生成人物关系"
        return ""

    def _command(self, action: str, txt: Path, md: Path, args: dict) -> list:
        py = sys.executable
        src = config.SRC_DIR
        if action == "recap":
            cmd = [py, str(src / "run_novel.py"), "--input", str(txt),
                   "--out", str(md), "--continue-on-fail"]
            if args.get("only"):
                cmd += ["--only", str(args["only"])]
            if args.get("chunks"):
                cmd += ["--chunks", str(args["chunks"])]
            return cmd
        if action == "graph":
            return [py, str(src / "panorama_temporal.py"), "--book", str(txt)]
        if action == "dossier":
            # --auto-funnel：先把三级漏斗 03 跑出来，档案与定妆才有句级原文依据。
            cmd = [py, str(src / "dossier_build.py"), "--book", str(txt), "--auto-funnel"]
            # 默认只做 weight 前 12 人；"补齐剩余档案"要覆盖关系图里的全部人物
            if args.get("all"):
                cmd += ["--max-people", "60"]
            return cmd
        if action == "tag":
            return [py, str(src / "tag_webnovel.py"), str(txt), "--backend", "llama", "--force"]
        raise ValueError(f"未知任务类型：{action}")

    def _beat(self, t0: float, baseline, is_recap: bool, tid: str = None) -> None:
        """每秒刷新 current 的 elapsed / eta / tokens，供前端轮询。"""
        probe = self._metrics_on and is_recap
        avg_cache = None
        while True:
            time.sleep(HEARTBEAT_SEC)
            with self._lock:
                cur = self.state.get("current")
                if not cur or cur.get("state") != "running" or (tid and cur.get("id") != tid):
                    return
                if is_recap and not cur.get("chunk_total"):
                    cur["chunk_total"] = chunk_total(self._md_of(cur))
                cur["elapsed_sec"] = int(time.time() - t0)
                planned = cur.get("chunk_planned")
                if planned is not None and is_recap:
                    if avg_cache is None:      # 每任务只读一次 jsonl，别每秒读盘
                        avg_cache = recent_avg_sec(self._md_of(cur)) or DEFAULT_AVG_SEC
                    attempted = (cur.get("chunk_done") or 0) + len(set(cur.get("failed_chunks") or []))
                    cur["eta_sec"] = eta_from(avg_cache, planned - attempted)
                if probe:
                    cur_tokens = probe_metrics()
                    if cur_tokens is None:
                        probe = False
                        cur["tokens_source"] = "estimate"
                    elif baseline is not None:
                        cur["tokens_done"] = max(0, cur_tokens - baseline)
                        cur["tokens_source"] = "metrics"
                save_state(self.state)

    def _md_of(self, cur: dict) -> Path:
        return config.out_path(cur.get("book", ""))

    def _on_line(self, line: str) -> None:
        plan = RECAP_PLAN_RE.match(line.strip())
        if plan:
            with self._lock:
                cur = self.state.get("current")
                if cur and cur.get("action") == "recap":
                    cur["chunk_total"], cur["chunk_planned"] = map(int, plan.groups())
                    cur["chunk_completed"] = completed_chunks(self._md_of(cur), cur["chunk_total"])
                    save_state(self.state)
            return
        step = parse_step(line)
        if step:
            i, n, note = step
            with self._lock:
                cur = self.state.get("current")
                if not cur:
                    return
                cur["step"] = i
                cur["step_total"] = n
                cur["step_note"] = note
                save_state(self.state)
            return
        ev = parse_marker(line)
        if not ev:
            return
        event, no, payload = ev
        with self._lock:
            cur = self.state.get("current")
            if not cur:
                return
            if event == "start":
                cur["chunk_no"] = no
                cur["retry"] = 0
                cur["chunk_total"] = chunk_total(self._md_of(cur)) or cur.get("chunk_total")
            elif event == "fail":
                cur["retry"] = (cur.get("retry") or 0) + 1
                cur.setdefault("failed_chunks", []).append(no)
            elif event == "done":
                finished = cur.setdefault("chunk_completed", [])
                if no not in finished:
                    finished.append(no)
                    finished.sort()
                    cur["chunk_done"] = (cur.get("chunk_done") or 0) + 1
                cur["last_score"] = payload
            save_state(self.state)

    def _finish(self, task: dict, state: str, reason: str, *, result=None) -> None:
        """收尾。**不管这条任务有没有进过 current，都要留一条 recent**。

        上一版只在 current.id 对得上时才写 recent，于是"找不到原文"这种
        根本没机会开始的任务会从队列里静默消失，用户只看到书不见了。
        """
        with self._lock:
            task = dict(task)
            task["state"] = state
            task["ended_at"] = _now_iso()
            task.setdefault("action", "recap")
            task["label"] = stage_label(task.get("action"))
            if reason:
                task["reason"] = reason
            self.state["queue"] = [t for t in self.state["queue"]
                                   if t.get("id") != task["id"]]
            cur = self.state.get("current")
            entry = task
            if cur and cur.get("id") == task["id"]:
                entry = dict(cur, state=state, ended_at=task["ended_at"])
                if reason:
                    entry["reason"] = reason
                self.state["current"] = None
            if result is not None:
                entry["result"] = result
            self.state["recent"] = ([entry] + [t for t in self.state.get("recent", []) if t.get("id") != task["id"]])[:20]
            save_state(self.state)
        try:
            import book_manifest
            stage_id = "cover" if task.get("action") == "art" else (task.get("action") or "recap")
            manifest_state = "completed" if state == "done" else ("failed" if state == "failed" else "pending")
            book_manifest.update_stage(task.get("book", ""), stage_id, manifest_state,
                                       reason or "任务完成", out_dir=OUT_DIR)
        except Exception:
            pass

    def _inputs(self, task: dict):
        book = task["book"]
        txt = config.ROOT / f"{book}.txt"
        if not txt.exists():
            return None, None
        return txt, config.out_path(book)


def main(argv=None) -> int:
    """命令行入口：python src/task_runner.py 北岸来信 [--action recap] [--only 7]"""
    import argparse
    ap = argparse.ArgumentParser(description="加工任务队列（单槽）")
    ap.add_argument("book", nargs="?")
    ap.add_argument("--action", default="recap", choices=sorted(STAGE_LABELS))
    ap.add_argument("--only", type=int, default=0)
    ap.add_argument("--chunks", default="")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)

    r = Runner()
    if a.status:
        print(json.dumps(r.status(), ensure_ascii=False, indent=2))
        return 0
    if not a.book:
        print(json.dumps(r.state, ensure_ascii=False, indent=2))
        return 0
    r.start()
    tid = r.enqueue(a.book, a.action, only=a.only, chunks=a.chunks)
    print(f"已入队 {tid}：{a.book} · {stage_label(a.action)}")
    try:
        while True:
            st = r.status()
            cur = st.get("current")
            if not cur and not st.get("queue"):
                break
            if cur:
                print(f"\r{cur['book']} {cur.get('label')} 第 {cur.get('chunk_no') or '-'} 片 "
                      f"· 已完成 {cur.get('chunk_done')} · {cur.get('elapsed_sec')}s",
                      end="", flush=True)
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n中断")
    finally:
        r.stop()
    print("\n完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
