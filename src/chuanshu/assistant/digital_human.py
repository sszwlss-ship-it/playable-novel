"""geekingtao/hex-ai-girlfriend 架构对齐的本地实时数字人语音后端模块（严格仅服务于人物角色页）.

核心能力（1:1 对齐 hex-ai-girlfriend config.yaml + persona.md）：
1. 可插拔引擎：
   - STT: sensevoice | browser_speech | test
   - LLM: llama_cpp (127.0.0.1:8200) | chuanshu_local (127.0.0.1:18767) | test
   - TTS: cosyvoice2 (ref_wav + ref_text) | browser_tts | test (内置音节包络 WAV 驱动数字人开口)
   - Avatar: livetalking (127.0.0.1:8010 WebRTC /humanaudio) | local_canvas (60FPS 实时口型形变)
2. 人设规范（persona.md）：
   - 每次仅回复简短自然的 1~2 句口语（15~45 字），严禁长篇大论，严禁 Markdown/星号/列表/括号旁白，默认追加 /no_think 零思考延迟；
   - 底层经由 CompanionRestrictedDB 物理裁剪 SQL，硬锁定当前阅读进度（防剧透结界）。
"""

from __future__ import annotations

import io
import json
import math
import pathlib
import re
import socket
import struct
from typing import Any
import urllib.parse
import wave

from ..llm.driver import LocalLLMDriver
from ..paths import config_dir
from ..storage.db import Db
from ..storage.extensions import ExtensionManager
from .engine import CompanionRestrictedDB

DEFAULT_DH_CONFIG: dict[str, Any] = {
    "enabled": True,
    "avatar_id": "wav2lip_avatar1",
    "stt_engine": "browser_speech",    # sensevoice | browser_speech | test
    "llm_engine": "llama_cpp",         # llama_cpp | chuanshu_local | test
    "tts_engine": "test",              # cosyvoice2 | browser_tts | test
    "avatar_engine": "local_canvas",   # livetalking | local_canvas
    "sensevoice_url": "http://127.0.0.1:8001",
    "llama_base_url": "http://127.0.0.1:8200",
    "cosyvoice_url": "http://127.0.0.1:50000",
    "livetalking_url": "http://127.0.0.1:8010",
    "vad_min_silence_ms": 600,
    "noise_gate_db": -48,              # -60 (Off) .. -10 dB
    "show_subtitles": True,
    "ref_wav": "data/prompt1.mp3",
    "ref_text": "今天天气真好呀，忙完手头的事就过来陪我聊聊天吧。",
    "barge_in_enabled": True,
    "speech_rate": 1.0,
    "custom_personas": {},             # entity_id -> custom persona.md text
}

VALID_STT = {"sensevoice", "browser_speech", "test", "test_sim"}
VALID_LLM = {"llama_cpp", "chuanshu_local", "test", "test_sim"}
VALID_TTS = {"cosyvoice2", "browser_tts", "test", "test_sim"}
VALID_AVATAR = {"livetalking", "local_canvas", "livetalking_wav2lip", "canvas_lipsync"}


def _config_path(root_dir: pathlib.Path) -> pathlib.Path:
    return config_dir(root_dir) / "digital_human.json"


def load_dh_config(root_dir: pathlib.Path) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_DH_CONFIG))
    fp = _config_path(root_dir)
    if fp.is_file():
        try:
            loaded = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    return cfg


def save_dh_config(root_dir: pathlib.Path, patch: dict[str, Any]) -> dict[str, Any]:
    cfg = load_dh_config(root_dir)
    if "stt_engine" in patch and patch["stt_engine"] in VALID_STT:
        cfg["stt_engine"] = "test" if patch["stt_engine"] == "test_sim" else patch["stt_engine"]
    if "llm_engine" in patch and patch["llm_engine"] in VALID_LLM:
        cfg["llm_engine"] = "test" if patch["llm_engine"] == "test_sim" else patch["llm_engine"]
    if "tts_engine" in patch and patch["tts_engine"] in VALID_TTS:
        cfg["tts_engine"] = "test" if patch["tts_engine"] == "test_sim" else patch["tts_engine"]
    if "avatar_engine" in patch and patch["avatar_engine"] in VALID_AVATAR:
        v = patch["avatar_engine"]
        cfg["avatar_engine"] = "livetalking" if v.startswith("livetalking") else "local_canvas"

    for url_key in ("sensevoice_url", "llama_base_url", "cosyvoice_url", "livetalking_url"):
        if url_key in patch:
            u = str(patch[url_key] or "").strip()[:240]
            if u.startswith(("http://", "https://")) or u == "":
                cfg[url_key] = u

    if "vad_min_silence_ms" in patch:
        try:
            cfg["vad_min_silence_ms"] = max(250, min(2500, int(patch["vad_min_silence_ms"])))
        except Exception:
            pass
    if "noise_gate_db" in patch:
        try:
            cfg["noise_gate_db"] = max(-60, min(-10, int(float(patch["noise_gate_db"]))))
        except Exception:
            pass
    for str_key in ("avatar_id", "ref_wav", "ref_text"):
        if str_key in patch:
            cfg[str_key] = str(patch[str_key] or "").strip()[:400]
    for bool_key in ("enabled", "barge_in_enabled", "show_subtitles"):
        if bool_key in patch:
            cfg[bool_key] = bool(patch[bool_key])
    if "speech_rate" in patch:
        try:
            cfg["speech_rate"] = round(max(0.6, min(1.8, float(patch["speech_rate"]))), 2)
        except Exception:
            pass
    if "persona_entity_id" in patch and "persona_text" in patch:
        eid = str(patch["persona_entity_id"] or "").strip()
        ptxt = str(patch["persona_text"] or "").strip()[:1600]
        if eid:
            personas = dict(cfg.get("custom_personas") or {})
            if ptxt:
                personas[eid] = ptxt
            else:
                personas.pop(eid, None)
            cfg["custom_personas"] = personas

    fp = _config_path(root_dir)
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


def _probe_tcp(url: str, timeout: float = 0.25) -> bool:
    if not url:
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host:
            return False
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def check_dh_health(root_dir: pathlib.Path, llm: LocalLLMDriver | None = None) -> dict[str, Any]:
    cfg = load_dh_config(root_dir)
    chuanshu_llm_url = llm.base_url if llm is not None else "http://127.0.0.1:18767"
    chuanshu_llm_online = llm.is_live_online() if llm is not None else _probe_tcp(chuanshu_llm_url)
    llama_cpp_online = _probe_tcp(cfg["llama_base_url"])
    livetalking_online = _probe_tcp(cfg["livetalking_url"])
    return {
        "ok": True,
        "services": {
            "llama_cpp": {
                "url": cfg["llama_base_url"],
                "online": llama_cpp_online,
                "selected": cfg["llm_engine"] == "llama_cpp",
            },
            "chuanshu_llm": {
                "url": chuanshu_llm_url,
                "online": chuanshu_llm_online,
                "selected": cfg["llm_engine"] == "chuanshu_local",
            },
            "sensevoice": {
                "url": cfg["sensevoice_url"],
                "online": _probe_tcp(cfg["sensevoice_url"]),
                "selected": cfg["stt_engine"] == "sensevoice",
            },
            "cosyvoice2": {
                "url": cfg["cosyvoice_url"],
                "online": _probe_tcp(cfg["cosyvoice_url"]),
                "selected": cfg["tts_engine"] == "cosyvoice2",
            },
            "livetalking": {
                "url": cfg["livetalking_url"],
                "online": livetalking_online,
                "selected": cfg["avatar_engine"] == "livetalking",
            },
        },
        "any_local_llm_online": bool(chuanshu_llm_online or llama_cpp_online),
        "livetalking_online": livetalking_online,
        "active_engines": {
            "stt": cfg["stt_engine"],
            "llm": cfg["llm_engine"],
            "tts": cfg["tts_engine"],
            "avatar": cfg["avatar_engine"],
        },
        "vad_min_silence_ms": cfg["vad_min_silence_ms"],
    }


def build_default_persona_md(work_title: str, name: str, brief: str, cap: int) -> str:
    """生成对齐 hex-ai-girlfriend persona.md 规范的默认角色设定模板."""
    return (
        f"你叫{name}，是《{work_title}》里的人物，正在和读者面对面实时语音聊天。你不是AI助手，不要暴露自己是程序。\n\n"
        f"背景与防剧透边界：{brief or f'你是《{work_title}》的核心角色。'}当前读者只读到第 {cap + 1} 片，你绝对不知道第 {cap + 1} 片之后的任何结局或未发生的事。\n\n"
        f"说话方式：每次只回复简短的一到两句话，内容控制在15到40字以内。口语化、自然、有温度，适当带嗯、呀、哎等语气词，不要做重复问候。\n"
        f"严禁使用 Markdown、列表、星号、编号、表情符号或括号动作描写。\n"
        f"/no_think"
    )


def sanitize_spoken_reply(text: str) -> str:
    """清理不适合 TTS 朗读的符号、括号动作与冗长段落，确保像真人面对面说话."""
    s = re.sub(r"^\s*\[神态[:：][^\]]+\]\s*", "", text or "")
    s = re.sub(r"[（\(][^）\)]{1,30}[）\)]", "", s)
    s = re.sub(r"\[q_[0-9a-f]{8,20}\]", "", s)
    s = re.sub(r"[*#`>_~\-]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    sents = re.findall(r"[^。！？!?]+[。！？!?]?", s)
    if len(sents) > 2:
        s = "".join(sents[:2]).strip()
    if len(s) > 76:
        s = s[:74].rstrip("，、； ") + "。"
    return s or "嗯，我在听呢，你接着说。"


def synthesize_test_tts_wav(text: str, sample_rate: int = 16000) -> bytes:
    """对齐 hex-ai-girlfriend TestTTS：按每个汉字生成柔和自然谐波音节包络 WAV，驱动前端声波球与数字人实时对嘴型."""
    clean = re.sub(r"\s+", "", text or "你好")[:80]
    samples: list[int] = []
    for idx, ch in enumerate(clean):
        if ch in "，。！？；：、,.!?;:…":
            pause_n = int(sample_rate * 0.11)
            samples.extend([0] * pause_n)
            continue
        dur_s = 0.115
        n = int(sample_rate * dur_s)
        f0 = 195.0 + ((ord(ch) + idx * 17) % 45)
        for i in range(n):
            t = i / sample_rate
            env = math.sin(math.pi * (i / max(1, n - 1))) ** 0.85
            wave_val = (
                0.60 * math.sin(2.0 * math.pi * f0 * t)
                + 0.26 * math.sin(2.0 * math.pi * (f0 * 2.0) * t)
                + 0.14 * math.sin(2.0 * math.pi * (f0 * 3.0) * t)
            )
            pcm = int(max(-32000, min(32000, wave_val * env * 6800)))
            samples.append(pcm)
        samples.extend([0] * int(sample_rate * 0.022))

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


def _build_mouth_timeline(text: str, rate: float = 1.0) -> list[dict[str, float]]:
    clean = re.sub(r"\s+", "", text or "")
    step_ms = max(65, int(135 / max(0.6, rate)))
    frames: list[dict[str, float]] = []
    t = 0
    for ch in clean[:90]:
        if ch in "，。！？；：、,.!?;:…":
            frames.append({"t": t, "open": 0.04, "wide": 0.18})
            t += int(step_ms * 0.9)
        else:
            h = ord(ch)
            open_val = round(0.30 + ((h * 7) % 58) / 100.0, 2)
            wide_val = round(0.34 + ((h * 13) % 52) / 100.0, 2)
            frames.append({"t": t, "open": open_val, "wide": wide_val})
            t += int(step_ms * 0.72)
            frames.append({"t": t, "open": 0.10, "wide": 0.22})
            t += int(step_ms * 0.28)
    frames.append({"t": t, "open": 0.0, "wide": 0.15})
    return frames


def _short_colloquial_fallback(name: str, brief: str, cap: int, q: str, interrupted: bool) -> str:
    if re.search(r"结局|死|最后|后来|收场|剧透", q):
        return f"哎，咱们才走到第{cap + 1}片呢，往后的结局我哪能未卜先知呀，先聊聊眼下的事吧。"
    if re.search(r"夜深|熬夜|睡|晚安|累|困", q):
        return "夜深啦，别熬太晚，快去睡吧，书签我替你守着。"
    if re.search(r"想你|在干嘛|陪我|你好|在吗", q):
        return "我在呢，正等着你过来陪我说话呀，刚读完这一章感觉怎么样？"
    if interrupted:
        return "嗯，我不说了，你先说，我听着呢。"
    short_b = (brief or "").split("，")[0][:18]
    return f"嗯，我是{name}，{short_b + '，' if short_b else ''}刚才第{cap + 1}片那段你怎么看呀？"


def run_digital_human_turn(
    root_dir: pathlib.Path,
    db: Db,
    exts: ExtensionManager,
    *,
    work_id: str,
    entity_id: str,
    spoiler_chunk_cap: int,
    message: str,
    interrupted: bool = False,
    history: list[dict[str, str]] | None = None,
    llm: LocalLLMDriver | None = None,
) -> dict[str, Any]:
    """执行单轮实时数字人语音对话（1~2 句口语短句 + 防剧透硬门禁 + 本地大模型直连）."""
    cfg = load_dh_config(root_dir)
    q = str(message or "").strip()[:300]
    cap = max(0, int(spoiler_chunk_cap or 0))
    restricted = CompanionRestrictedDB(db, exts, work_id, cap)
    ent = restricted.get_entity_if_unlocked(entity_id)

    conn = db.read_conn()
    w_row = conn.execute("SELECT title FROM works WHERE work_id = ?", (work_id,)).fetchone()
    work_title = w_row["title"] if w_row else "这本书"

    if ent is None:
        raw_ent = conn.execute(
            "SELECT entity_id, name, first_chunk_idx FROM entities WHERE entity_id = ?",
            (entity_id,),
        ).fetchone()
        name = raw_ent["name"] if raw_ent else "我"
        first_idx = int(raw_ent["first_chunk_idx"] or 0) if raw_ent else cap + 1
        reply = f"你现在才读到第{cap + 1}片，我{name}要到第{first_idx + 1}片才出场呢，等你读到那儿再来找我聊呀。"
        return {
            "reply": reply,
            "emotion": "警觉",
            "spoiler_locked": True,
            "spoiler_chunk_cap": cap,
            "interrupted_prev": bool(interrupted),
            "tts_wav_url": f"/api/v2/digital-human/tts-wav?text={urllib.parse.quote(reply)}",
            "mouth_timeline": _build_mouth_timeline(reply, cfg.get("speech_rate", 1.0)),
            "llm_telemetry": {"llm_live": False, "engine": "spoiler_firewall", "duration_ms": 1, "tokens_per_sec": 0.0, "call_id": None},
        }

    name = ent["name"]
    brief = ent.get("brief") or ""
    custom_personas = cfg.get("custom_personas") or {}
    persona_md = custom_personas.get(entity_id) or build_default_persona_md(work_title, name, brief, cap)

    fallback_reply = _short_colloquial_fallback(name, brief, cap, q, interrupted)

    target_driver: LocalLLMDriver | None = None
    if cfg["llm_engine"] == "llama_cpp" and cfg.get("llama_base_url"):
        cand = LocalLLMDriver(db, base_url=cfg["llama_base_url"])
        if cand.is_live_online():
            target_driver = cand
        elif llm is not None and llm.is_live_online():
            target_driver = llm
    elif cfg["llm_engine"] == "chuanshu_local":
        if llm is not None and llm.is_live_online():
            target_driver = llm
        elif cfg.get("llama_base_url"):
            cand = LocalLLMDriver(db, base_url=cfg["llama_base_url"])
            if cand.is_live_online():
                target_driver = cand

    llm_live = False
    duration_ms = 2
    tokens_per_sec = 0.0
    call_id = None
    model_used = "test"
    reply = fallback_reply

    if target_driver is not None:
        sys_prompt = (
            f"{persona_md}\n"
            f"角色姓名：{name}\n"
            f"所属作品：《{work_title}》\n"
            f"角色小传：{brief}\n"
            f"防剧透上限片号：第 {cap + 1} 片\n"
            f"【实时语音强约束】只能输出1到2句简短自然的口语（15~42字），禁止输出星号、列表、括号动作或书面长段。/no_think"
        )
        msgs: list[dict[str, str]] = [{"role": "system", "content": sys_prompt}]
        for h in (history or [])[-6:]:
            r_role = "assistant" if h.get("sender") == "char" else "user"
            h_txt = str(h.get("text") or "").strip()[:160]
            if h_txt:
                msgs.append({"role": r_role, "content": h_txt})
        user_q = f"【用户打断插话】{q} /no_think" if interrupted else f"{q} /no_think"
        msgs.append({"role": "user", "content": user_q})

        raw_out, meta = target_driver.generate_text(
            msgs,
            purpose="digital_human_turn",
            target=f"{work_id}:{entity_id}",
            temperature=0.75,
            max_tokens=120,
            fallback_fn=lambda: fallback_reply,
        )
        reply = sanitize_spoken_reply(raw_out)
        llm_live = True
        duration_ms = int(meta.get("duration_ms") or 1)
        call_id = meta.get("call_id")
        model_used = str(meta.get("model") or target_driver.active_model)
        est_tokens = max(1, int(len(reply) * 0.65))
        tokens_per_sec = round(est_tokens / max(0.02, duration_ms / 1000.0), 1)

    return {
        "reply": reply,
        "emotion": "警觉" if re.search(r"结局|剧透", q) else ("动容" if re.search(r"想你|夜深|睡|陪", q) else "平静"),
        "spoiler_locked": False,
        "spoiler_chunk_cap": cap,
        "interrupted_prev": bool(interrupted),
        "persona_md": persona_md,
        "tts_wav_url": f"/api/v2/digital-human/tts-wav?text={urllib.parse.quote(reply)}",
        "mouth_timeline": _build_mouth_timeline(reply, cfg.get("speech_rate", 1.0)),
        "llm_telemetry": {
            "llm_live": llm_live,
            "engine": cfg["llm_engine"] if llm_live else "test",
            "model": model_used,
            "base_url": target_driver.base_url if target_driver else "",
            "duration_ms": duration_ms,
            "tokens_per_sec": tokens_per_sec,
            "call_id": call_id,
        },
    }
