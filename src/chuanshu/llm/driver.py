"""03_任务与调度.md §三：本地 llama-server (127.0.0.1:18767) 单飞驱动、Two-Tap 原子锁、自动剥离思考块、故障回退与 150 字复读看门狗."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import pathlib
import socket
import threading
import time
from typing import Any, Callable, Iterable, Iterator
import urllib.error
import urllib.parse
import urllib.request


_SCHEMA_MODE_CACHE: dict[tuple[str, str], str] = {}


class LLMTaskPreempted(Exception):
    """后台任务在 LLM 调用边界收到用户实时对话抢占信号，应暂停并让出推理槽."""


class LLMGenerationCancelled(Exception):
    """用户主动停止当前对话推理：携带已生成的部分文本，供保存与前端保留半截回复."""

    def __init__(self, partial_text: str = "", turn_id: str = "") -> None:
        super().__init__("user_canceled_generation")
        self.partial_text = partial_text
        self.turn_id = turn_id


# 对话助手可流式输出的最终回复 purpose 白名单（结构化路由/提案草稿等不流到聊天气泡）
STREAMABLE_PURPOSES = frozenset({
    "companion_chat",
    "companion_recap",
    "assistant_tool_synthesis",
    "assistant_self_intro",
    "curator_recommend",
    "assistant_l1",
    "assistant_cognitive_chat",
    "assistant_cognitive_classifier",
    "assistant_cognitive_writer",
    "directive_confirm_reply",
    "assistant_grounded_qa",
})

_CANCEL_LOCK = threading.Lock()
_CANCEL_EVENTS: dict[str, threading.Event] = {}
_STREAM_TLS = threading.local()


def register_cancel_event(turn_id: str) -> threading.Event:
    evt = threading.Event()
    with _CANCEL_LOCK:
        _CANCEL_EVENTS[turn_id] = evt
    return evt


def unregister_cancel_event(turn_id: str) -> None:
    with _CANCEL_LOCK:
        _CANCEL_EVENTS.pop(turn_id, None)


def request_cancel_generation(turn_id: str) -> bool:
    with _CANCEL_LOCK:
        evt = _CANCEL_EVENTS.get(turn_id)
    if evt is None:
        return False
    evt.set()
    return True


def begin_stream_capture(
    turn_id: str,
    on_delta: Callable[[str], None],
    cancel_event: threading.Event,
    on_reset: Callable[[], None] | None = None,
    purposes: Iterable[str] | None = None,
) -> None:
    _STREAM_TLS.sink = {
        "turn_id": turn_id,
        "on_delta": on_delta,
        "cancel_event": cancel_event,
        "on_reset": on_reset,
        "purposes": set(purposes or STREAMABLE_PURPOSES),
    }


def end_stream_capture() -> None:
    if hasattr(_STREAM_TLS, "sink"):
        try:
            del _STREAM_TLS.sink
        except AttributeError:
            pass


def current_stream_sink() -> dict[str, Any] | None:
    return getattr(_STREAM_TLS, "sink", None)


class _IncrementalThinkingFilter:
    """流式增量剥离 <think>...</think> 思考块，避免把模型内部思考实时喷到聊天气泡."""

    OPEN = "<think>"
    CLOSE = "</think>"

    def __init__(self) -> None:
        self._buf = ""
        self._in_think = False

    @staticmethod
    def _partial_suffix_len(text: str, token: str) -> int:
        max_n = min(len(text), len(token) - 1)
        for n in range(max_n, 0, -1):
            if text.endswith(token[:n]):
                return n
        return 0

    def feed(self, piece: str) -> str:
        self._buf += str(piece or "")
        out: list[str] = []
        while self._buf:
            if not self._in_think:
                idx = self._buf.find(self.OPEN)
                if idx >= 0:
                    if idx:
                        out.append(self._buf[:idx])
                    self._buf = self._buf[idx + len(self.OPEN):]
                    self._in_think = True
                    continue
                hold = self._partial_suffix_len(self._buf, self.OPEN)
                if hold:
                    if len(self._buf) > hold:
                        out.append(self._buf[:-hold])
                    self._buf = self._buf[-hold:]
                else:
                    out.append(self._buf)
                    self._buf = ""
                break
            idx = self._buf.find(self.CLOSE)
            if idx >= 0:
                self._buf = self._buf[idx + len(self.CLOSE):]
                self._in_think = False
                continue
            hold = self._partial_suffix_len(self._buf, self.CLOSE)
            self._buf = self._buf[-hold:] if hold else ""
            break
        return "".join(out)

    def flush(self) -> str:
        if not self._in_think and self._buf:
            out = self._buf
            self._buf = ""
            return out
        self._buf = ""
        return ""


def _watch_cancel_socket(resp: Any, cancel_event: threading.Event, done_event: threading.Event) -> None:
    """等待取消信号：即使模型还在长提示词 prefill 阶段也立即断开连接，迫使 llama-server 停止生成."""
    while not done_event.is_set():
        if cancel_event.wait(0.05):
            if done_event.is_set():
                return
            try:
                sock = resp.fp.raw._sock  # type: ignore[attr-defined]
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                try:
                    resp.close()
                except Exception:
                    pass
            return


from ..ids import new_id
from ..paths import config_dir, load_config
from ..storage.db import Db, utc_now_iso
from .gateway import strip_thinking_blocks
from .routing import profile_context_limit, resolve_business_route


def estimate_text_tokens(text: Any) -> int:
    """本地模型没有提供精确计数时使用的输入预算估算。"""
    s = str(text or "")
    if not s:
        return 0
    cjk = 0
    other = 0
    for ch in s:
        cp = ord(ch)
        if cp >= 0x2E80:
            cjk += 1
        elif not ch.isspace():
            other += 1
    return (cjk * 3 + 1) // 2 + (other + 3) // 4 + 1


def _truncate_to_tokens(text: str, budget_tokens: int) -> str:
    s = str(text or "")
    budget = max(16, int(budget_tokens))
    if estimate_text_tokens(s) <= budget:
        return s
    marker = "\n…[已按上下文预算裁剪]…\n"
    keep_chars = max(24, int(len(s) * budget / max(1, estimate_text_tokens(s)) * 0.92))
    for _ in range(8):
        if keep_chars >= len(s):
            return s
        head_n = int(keep_chars * 0.62)
        tail_n = max(0, keep_chars - head_n)
        cand = s[:head_n] + marker + (s[-tail_n:] if tail_n else "")
        if estimate_text_tokens(cand) <= budget:
            return cand
        keep_chars = int(keep_chars * 0.85)
    return s[: max(16, keep_chars)]


def fit_messages_to_budget(messages: list[dict[str, Any]], budget_tokens: int) -> list[dict[str, str]]:
    """按业务 context 预算裁剪消息：保留 system、最近一轮提问和必要证据的尾部指令."""
    msgs = [
        {"role": str(m.get("role", "user") or "user"), "content": str(m.get("content", "") or "")}
        for m in (messages or [])
        if isinstance(m, dict)
    ]
    if not msgs:
        return []
    budget = max(512, int(budget_tokens))
    if sum(estimate_text_tokens(m["content"]) for m in msgs) <= budget:
        return msgs

    system_msg = None
    body = msgs
    if msgs and msgs[0]["role"] == "system":
        system_msg = dict(msgs[0])
        body = msgs[1:]
    sys_budget = 0
    if system_msg is not None:
        raw_cap = max(128, int(budget * 0.22))
        sys_budget = min(estimate_text_tokens(system_msg["content"]), raw_cap)
        system_msg["content"] = _truncate_to_tokens(system_msg["content"], sys_budget)
        sys_budget = estimate_text_tokens(system_msg["content"])
    remaining = max(128, budget - sys_budget)
    if not body:
        if system_msg is not None:
            system_msg["content"] = _truncate_to_tokens(system_msg["content"], budget)
            return [system_msg]
        return []

    last = dict(body[-1])
    prev = [dict(m) for m in body[:-1]]
    prev_budget = max(0, int(remaining * 0.38)) if prev else 0
    # 历史消息从最新往前保留，超预算时丢弃最旧一轮
    kept_prev: list[dict[str, str]] = []
    used_prev = 0
    for item in reversed(prev):
        t = estimate_text_tokens(item["content"])
        if used_prev + t <= prev_budget:
            kept_prev.append(item)
            used_prev += t
        elif prev_budget - used_prev > 32:
            item["content"] = _truncate_to_tokens(item["content"], prev_budget - used_prev)
            kept_prev.append(item)
            used_prev += estimate_text_tokens(item["content"])
            break
        else:
            break
    kept_prev.reverse()
    last_cap = max(128, remaining - used_prev)
    last["content"] = _truncate_to_tokens(last["content"], last_cap)
    out: list[dict[str, str]] = [system_msg] if system_msg is not None else []
    out.extend(kept_prev)
    out.append(last)
    return out


class RepeatWatchdogTripped(RuntimeError):
    """AC-30：流式输出连续 ~150 字复读同一片段，立即掐流降温重试."""


class StreamingRepeatWatchdog:
    """03 §3.4 & AC-30：滑动检测流式生成文本，若连续 ~150 字出现周期复读立即中断."""

    def __init__(self, window_chars: int = 150) -> None:
        self.window_chars = window_chars
        self.buffer = ""

    def feed(self, token_text: str) -> None:
        self.buffer += token_text
        if len(self.buffer) < self.window_chars:
            return
        tail = self.buffer[-self.window_chars :]
        for period in range(6, 51):
            unit = tail[-period:]
            if not unit.strip():
                continue
            repeats = self.window_chars // period
            if repeats >= 3 and (unit * repeats) in tail:
                raise RepeatWatchdogTripped(
                    f"流式复读看门狗触发：检测到短语「{unit[:16]}」连续重复达 {self.window_chars} 字窗口，已掐断流重试"
                )


def build_llama_server_cli_args(profile: dict[str, Any], port: int = 18767, kv_slot_dir: pathlib.Path | None = None) -> list[str]:
    """03 §3.3：生成单卡 16G 省显存启动参数（避开 1234/11434，量化 KV，按家族关思考链，禁超长 mmproj）."""
    ctx = int(profile.get("context", 32768))
    batch = int(profile.get("batch", 2048))
    ubatch = int(profile.get("ubatch", 512))
    args = [
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "-m",
        str(profile.get("model", "")),
        "-c",
        str(ctx),
        "-b",
        str(batch),
        "-ub",
        str(ubatch),
        "-ngl",
        str(profile.get("gpu_layers", 99)),
        "--parallel",
        "1",
        "--cache-reuse",
        "256",
        "-fa",
        "on",
        "-ctk",
        str(profile.get("cache_type_k", "q8_0")),
        "-ctv",
        str(profile.get("cache_type_v", "q8_0")),
        "--jinja",
    ]
    n_cpu_moe = int(profile.get("n_cpu_moe", 0))
    if n_cpu_moe > 0:
        args.extend(["--n-cpu-moe", str(n_cpu_moe)])
    if profile.get("threads"):
        args.extend(["-t", str(profile["threads"])])
    if profile.get("lazy_mode"):
        args.extend(["-lzm", str(profile["lazy_mode"])])
    if profile.get("moe_cache_mib"):
        args.extend(["--moe-cache-mib", str(profile["moe_cache_mib"])])
    if profile.get("fit"):
        args.extend(["--fit", "on"])
    if profile.get("fit_target"):
        args.extend(["--fit-target", str(profile["fit_target"])])
    r_off = profile.get("reasoning_off")
    if r_off == "budget":
        args.extend(["--reasoning-budget", "0"])
    elif r_off == "on":
        args.extend(["--reasoning-budget", "-1"])
    else:
        args.extend(["--reasoning", "off"])
    if profile.get("draft") and not profile.get("cpu_only"):
        args.extend(["-md", str(profile["draft"]), "--spec-type", "draft-mtp", "--spec-draft-n-max", "4"])
    if kv_slot_dir:
        args.extend(["--slot-save-path", str(kv_slot_dir)])
    vision_ctx = int(profile.get("vision_context", 65536))
    if profile.get("mmproj") and ctx <= min(65536, vision_ctx):
        args.extend(["--mmproj", str(profile["mmproj"])])
    return args


class SingleFlightLLMGate:
    """AC-11：保证任何时刻只有 1 个推理请求进入本地 llama-server Slot 0，支持 Two-Tap 连续锁槽."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._depth = 0
        self.active_prefix_hash: str = ""
        self.total_calls: int = 0
        self.prefix_cache_hits: int = 0

    @property
    def is_busy(self) -> bool:
        return self._depth > 0

    @contextmanager
    def acquire_slot(self) -> Iterator[None]:
        with self._lock:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1


class LocalLLMDriver:
    """本地 llama-server 驱动（在线走 HTTP，支持环境变量 CHUANSHU_LLM_URL 覆盖，遇 HTTP 5xx/超时/断流平滑回退不卡死）."""

    def __init__(
        self,
        db: Db,
        base_url: str | None = None,
        mock_streamer: Callable[[list[dict[str, str]], float], Iterable[str]] | None = None,
        active_model: str | None = None,
        root_dir: pathlib.Path | str | None = None,
    ) -> None:
        self.db = db
        self.root_dir = pathlib.Path(root_dir).resolve() if root_dir else None
        resolved_url = base_url or os.environ.get("CHUANSHU_LLM_URL", "http://127.0.0.1:18767")
        self.base_url = resolved_url.rstrip("/")
        self.gate = SingleFlightLLMGate()
        self.mock_streamer = mock_streamer
        self.active_model = active_model or os.environ.get("CHUANSHU_ACTIVE_MODEL", "qwen4_35b")
        self._health_cache_ts = 0.0
        self._health_cache_ok = False
        self._model_probe_ts = 0.0
        # 由调度器挂接：返回 True 表示当前线程是后台任务且用户对话正在抢占，应立即暂停让槽
        self.preempt_hook: Callable[[], bool] | None = None

    # ---------- 业务模型路由与上下文预算 ----------

    def resolve_route(self, purpose: str) -> dict[str, Any]:
        route = resolve_business_route(
            self.root_dir,
            purpose,
            fallback_model=self.active_model,
            fallback_context=8192,
            fallback_max_tokens=800,
        )
        # 驻留模型模式：对话类业务不指定模型，谁在岗就由谁回答（驻留 Gemma=馆员代班 / 驻留 Qwen=馆长）
        if str(route.get("model") or "").strip().lower() == "resident":
            route["route_mode"] = "resident"
            route["model"] = self.active_model
            limit = profile_context_limit(self.root_dir, self.active_model)
            if limit:
                route["context"] = min(int(route.get("context") or limit), limit)
        return route

    def _switch_route_model(self, target_model: str) -> dict[str, Any]:
        """按业务路由把常驻 llama-server 切到目标模型；失败时返回原因由调用方降级到当前模型."""
        if self.root_dir is None or self.mock_streamer is not None:
            return {"ok": False, "reason": "no_root_or_mock"}
        try:
            from . import service as llm_service

            endpoint = urllib.parse.urlsplit(self.base_url)
            if endpoint.hostname not in ("127.0.0.1", "localhost"):
                return {"ok": False, "reason": "model_endpoint_not_local"}
            return llm_service.ensure_model_loaded(
                self.root_dir,
                target_model,
                port=endpoint.port or 18767,
                current_model=self.active_model,
            )
        except Exception as exc:
            return {"ok": False, "reason": f"switch_exception:{type(exc).__name__}:{str(exc)[:80]}"}

    def is_live_online(self) -> bool:
        if self.mock_streamer is not None:
            return True
        # 另一线程正按业务切换模型时，聊天探活应等待切换完成，而不是抢在停机窗口误报“馆长已下线”.
        # 注意 threading.Event.wait() 在事件已被 set 时会立刻返回，必须用循环等待“清除”。
        try:
            from . import service as llm_service

            switch_evt = getattr(llm_service, "_switch_event", None)
            deadline = time.monotonic() + 60
            while switch_evt is not None and switch_evt.is_set() and time.monotonic() < deadline:
                time.sleep(0.15)
        except Exception:
            pass
        now = time.monotonic()
        # 只缓存正向探活结果：模型切换/重载的短暂不可用不能被 1.5 秒负缓存放大成“馆长已下线”。
        if now - self._health_cache_ts < 1.5 and self._health_cache_ok:
            return True
        try:
            req = urllib.request.Request(f"{self.base_url}/health", method="GET")
            with urllib.request.urlopen(req, timeout=0.5) as resp:
                ok = resp.status == 200
        except Exception:
            ok = False
        self._health_cache_ts = now
        self._health_cache_ok = ok
        return ok

    @contextmanager
    def two_tap_atomic_session(self) -> Iterator[None]:
        """Tap 1 与 Tap 2 共享同一把可重入锁，期间任何其它任务或聊天请求不得插入冲掉 Slot 0 KV 缓存."""
        with self.gate.acquire_slot():
            yield

    def generate_text(
        self,
        messages: list[dict[str, str]],
        purpose: str,
        target: str,
        temperature: float = 0.30,
        max_tokens: int = 1600,
        json_schema: dict[str, Any] | None = None,
        fallback_fn: Callable[[], str] | None = None,
        stream_callback: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        required_local_model: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """单飞推理：自动裁剪过长输入防爆本地模型上下文、150字复读熔断、自动剥离 <think>、网络异常优雅降级.

        对话回合内可通过 begin_stream_capture 注入流式回调与取消事件：白名单 purpose 的最终回复
        会逐段回调，任意阶段收到取消信号都会立即断开 llama-server 连接并抛出 LLMGenerationCancelled。
        """
        sink = current_stream_sink()
        if sink is not None and cancel_event is None:
            cancel_event = sink.get("cancel_event")
        cancel_turn_id = str(sink.get("turn_id") or "") if sink is not None else ""
        # 用户实时对话抢占：后台任务在下一次 LLM 调用前让槽暂停（本线程若是对话自身则 hook 返回 False）
        if self.mock_streamer is None and self.preempt_hook is not None:
            try:
                if self.preempt_hook():
                    raise LLMTaskPreempted("user_chat_preemption")
            except LLMTaskPreempted:
                raise
            except Exception:
                pass
        with self.gate.acquire_slot():
            t0 = time.monotonic()
            if cancel_event is not None and cancel_event.is_set():
                raise LLMGenerationCancelled("", turn_id=cancel_turn_id)
            route_stream_cb: Callable[[str], None] | None = stream_callback
            if route_stream_cb is None and sink is not None and json_schema is None and purpose in sink.get("purposes", ()):
                route_stream_cb = sink.get("on_delta")
            stream_reset_cb: Callable[[], None] | None = sink.get("on_reset") if sink is not None else None
            # 业务级路由：按 purpose 决定模型与上下文预算；模型不一致时才做一次显式切换。
            if self.mock_streamer is None and self.root_dir is not None and t0 - self._model_probe_ts >= 5:
                from .service import actual_model_name

                self._model_probe_ts = t0
                running_model = actual_model_name(self.root_dir, self.base_url)
                if running_model and running_model != self.active_model:
                    self.active_model = running_model
                    self.gate.active_prefix_hash = ""
            route = self.resolve_route(purpose)
            target_model = str(required_local_model or route.get("model") or self.active_model)
            context_budget = max(1024, int(route.get("context") or 8192))
            effective_max_tokens = max(32, min(int(max_tokens or 512), int(route.get("max_tokens") or max_tokens or 512)))
            route_note = ""
            switched = False
            if required_local_model:
                limit = profile_context_limit(self.root_dir, target_model)
                if limit:
                    context_budget = min(context_budget, limit)
            if self.mock_streamer is None and self.root_dir is not None and target_model and target_model != self.active_model:
                if self.is_live_online():
                    sw = self._switch_route_model(target_model)
                    if sw.get("ok"):
                        self.active_model = target_model
                        self._health_cache_ts = 0.0
                        self._health_cache_ok = False
                        self.gate.active_prefix_hash = ""
                        switched = True
                        route_note = f"|route_switch:{target_model}"
                    else:
                        reason = str(sw.get("reason") or sw.get("phase") or "failed")
                        route_note = f"|route_fallback:{reason[:36]}"
                else:
                    route_note = "|route_offline"
            if required_local_model and self.mock_streamer is None:
                if target_model != self.active_model or not self.is_live_online():
                    raise RuntimeError(f"需要本地模型 {target_model}，切换未完成（{route_note.lstrip('|') or '模型未启动'}）")
            if route_note.startswith("|route_fallback"):
                live_limit = profile_context_limit(self.root_dir, self.active_model)
                if live_limit:
                    context_budget = min(context_budget, live_limit)
            effective_max_tokens = max(32, min(effective_max_tokens, max(32, context_budget - 256)))
            input_budget = max(256, context_budget - effective_max_tokens - 384)
            safe_messages = fit_messages_to_budget(messages, input_budget)
            prefix_sig = (
                json.dumps(safe_messages[:2], ensure_ascii=False)[:512]
                if len(safe_messages) >= 2
                else (safe_messages[0]["content"][:256] if safe_messages else "")
            )
            cache_hit = bool(prefix_sig and prefix_sig == self.gate.active_prefix_hash)
            self.gate.total_calls += 1
            if cache_hit:
                self.gate.prefix_cache_hits += 1
            self.gate.active_prefix_hash = prefix_sig

            chars_sent = sum(len(m.get("content", "")) for m in safe_messages)
            used_temp = temperature
            last_err: Exception | None = None
            output_text = ""
            watchdog_retries = 0
            ok_flag = 1
            note_extra = ""
            cancel_err: LLMGenerationCancelled | None = None
            streamed_any = False

            for attempt in range(2):
                if attempt > 0 and streamed_any:
                    if stream_reset_cb is not None:
                        try:
                            stream_reset_cb()
                        except Exception:
                            pass
                    streamed_any = False
                watchdog = StreamingRepeatWatchdog(window_chars=150)
                chunks: list[str] = []
                think_filter = _IncrementalThinkingFilter() if route_stream_cb is not None else None

                def _emit_piece(piece: str) -> None:
                    nonlocal streamed_any
                    if route_stream_cb is None or think_filter is None:
                        return
                    visible = think_filter.feed(piece)
                    if visible:
                        streamed_any = True
                        try:
                            route_stream_cb(visible)
                        except Exception:
                            pass

                try:
                    if self.mock_streamer is not None:
                        for tok in self.mock_streamer(safe_messages, used_temp):
                            if cancel_event is not None and cancel_event.is_set():
                                raise LLMGenerationCancelled("".join(chunks), turn_id=cancel_turn_id)
                            watchdog.feed(tok)
                            chunks.append(tok)
                            _emit_piece(tok)
                        output_text = "".join(chunks)
                    elif self.is_live_online():
                        output_text = self._call_live_llama_server(
                            safe_messages,
                            used_temp,
                            effective_max_tokens,
                            json_schema,
                            watchdog,
                            repeat_penalty=1.12 if attempt > 0 else 1.05,
                            on_delta=_emit_piece if route_stream_cb is not None else None,
                            cancel_event=cancel_event,
                        )
                    elif fallback_fn is not None and not required_local_model:
                        output_text = fallback_fn()
                        note_extra = "|offline_fallback"
                    else:
                        output_text = "{}"
                    if think_filter is not None:
                        tail = think_filter.flush()
                        if tail:
                            streamed_any = True
                            try:
                                route_stream_cb(tail)  # type: ignore[misc]
                            except Exception:
                                pass
                    last_err = None
                    break
                except LLMGenerationCancelled as ce:
                    last_err = ce
                    cancel_err = ce
                    ok_flag = 0
                    note_extra = "|user_canceled"
                    output_text = ce.partial_text or "".join(chunks)
                    break
                except RepeatWatchdogTripped as trip:
                    last_err = trip
                    watchdog_retries += 1
                    used_temp = max(0.05, round(used_temp - 0.15, 2))
                    continue
                except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as net_err:
                    # 本地 llama-server 瞬时 503/超时/崩溃时：标记健康缓存失效，重试一次或平滑降级至代码引擎，绝不卡死整个图书馆
                    self._health_cache_ts = 0.0
                    last_err = net_err
                    if attempt == 0:
                        time.sleep(0.25)
                        continue
                    break

            canceled = cancel_err is not None
            if last_err is not None and not canceled:
                if fallback_fn is not None and not required_local_model:
                    output_text = fallback_fn()
                    note_extra = f"|degraded_fallback:{type(last_err).__name__}"
                else:
                    ok_flag = 0
                    raise last_err

            # 核心净化：统一剥离任何残留的 <think>...</think> 思考块！
            output_text = strip_thinking_blocks(output_text)
            if not canceled and not output_text and fallback_fn is not None and not required_local_model:
                output_text = strip_thinking_blocks(fallback_fn())
                note_extra += "|empty_recovered"

            dur_ms = max(1, int((time.monotonic() - t0) * 1000))
            call_id = new_id("mc")
            note = ("kv_prefix_hit" if cache_hit else "cold_prefill") + note_extra + route_note
            tokens_in_est = sum(estimate_text_tokens(m.get("content", "")) for m in safe_messages)
            tokens_out_est = estimate_text_tokens(output_text)
            with self.db.write() as conn:
                conn.execute(
                    """INSERT INTO model_calls
                       (call_id, created_at, provider, model, base_url, purpose, target, chars_sent, tokens_in, tokens_out, duration_ms, ok, note)
                       VALUES (?, ?, 'local', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        call_id,
                        utc_now_iso(),
                        self.active_model,
                        self.base_url,
                        purpose,
                        target,
                        chars_sent,
                        tokens_in_est,
                        tokens_out_est,
                        dur_ms,
                        ok_flag,
                        note,
                    ),
                )
            if canceled:
                raise LLMGenerationCancelled(output_text, turn_id=cancel_turn_id)
            return output_text, {
                "call_id": call_id,
                "duration_ms": dur_ms,
                "kv_cache_hit": cache_hit,
                "watchdog_retries": watchdog_retries,
                "model": self.active_model,
                "mode": "fallback" if note_extra else "live",
                "route_model": target_model,
                "route_switched": switched,
                "route_fallback": route_note if "route_fallback" in route_note or "route_offline" in route_note else "",
                "context_budget": context_budget,
                "input_budget": input_budget,
                "max_tokens": effective_max_tokens,
                "tokens_in_est": tokens_in_est,
            }

    def _call_live_llama_server(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        json_schema: dict[str, Any] | None,
        watchdog: StreamingRepeatWatchdog,
        repeat_penalty: float = 1.05,
        on_delta: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        cache_key = (self.base_url, self.active_model)
        cached_mode = _SCHEMA_MODE_CACHE.get(cache_key) if json_schema is not None else None
        modes = [cached_mode] if cached_mode else (["json_schema", "json_object", "text"] if json_schema else ["text"])
        if cached_mode and cached_mode != "text":
            modes.extend(mode for mode in ("json_schema", "json_object", "text") if mode != cached_mode)

        last_schema_error: urllib.error.HTTPError | None = None
        for mode in modes:
            if cancel_event is not None and cancel_event.is_set():
                raise LLMGenerationCancelled("")
            request_messages = list(messages)
            body: dict[str, Any] = {
                "messages": request_messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "repeat_penalty": repeat_penalty,
                "stream": True,
                "id_slot": 0,
                "cache_prompt": True,
            }
            if json_schema is not None and mode == "json_schema":
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "chuanshu_step", "strict": True, "schema": json_schema},
                }
            elif json_schema is not None and mode == "json_object":
                body["response_format"] = {"type": "json_object"}
                request_messages.append(
                    {"role": "user", "content": "只返回一个 JSON 对象，字段结构如下：" + json.dumps(json_schema, ensure_ascii=False)}
                )
                body["messages"] = request_messages
            elif json_schema is not None and mode == "text":
                request_messages.append(
                    {"role": "user", "content": "不要解释，只返回一个符合以下结构的 JSON 对象：" + json.dumps(json_schema, ensure_ascii=False)}
                )
                body["messages"] = request_messages

            req = urllib.request.Request(
                f"{self.base_url}/v1/chat/completions",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            out: list[str] = []
            done_evt = threading.Event()
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    if cancel_event is not None:
                        threading.Thread(target=_watch_cancel_socket, args=(resp, cancel_event, done_evt), daemon=True).start()
                    try:
                        for raw_line in resp:
                            if cancel_event is not None and cancel_event.is_set():
                                raise LLMGenerationCancelled("".join(out))
                            line = raw_line.decode("utf-8", errors="replace").strip()
                            if not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if payload == "[DONE]":
                                break
                            try:
                                obj = json.loads(payload)
                                choice = (obj.get("choices") or [{}])[0]
                                delta = choice.get("delta", {}).get("content") or choice.get("message", {}).get("content") or ""
                                if delta:
                                    watchdog.feed(delta)
                                    out.append(delta)
                                    if on_delta is not None:
                                        try:
                                            on_delta(delta)
                                        except Exception:
                                            pass
                            except json.JSONDecodeError:
                                continue
                    finally:
                        done_evt.set()
                    if cancel_event is not None and cancel_event.is_set():
                        raise LLMGenerationCancelled("".join(out))
            except LLMGenerationCancelled:
                raise
            except urllib.error.HTTPError as exc:
                if json_schema is not None and mode != "text" and exc.code in (400, 422):
                    last_schema_error = exc
                    exc.close()
                    continue
                raise
            except OSError as net_err:
                if cancel_event is not None and cancel_event.is_set():
                    raise LLMGenerationCancelled("".join(out)) from None
                raise net_err
            if json_schema is not None:
                _SCHEMA_MODE_CACHE[cache_key] = mode
            return "".join(out)
        if last_schema_error is not None:
            raise last_schema_error
        return ""
