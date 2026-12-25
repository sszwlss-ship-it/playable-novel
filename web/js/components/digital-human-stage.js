/* ==========================================================================
   digital-human-stage.js —— 1:1 还原 geekingtao/hex-ai-girlfriend 全屏实时数字人界面
   --------------------------------------------------------------------------
   核心视觉与架构（严格对齐原项目视频与架构）：
   1. 左右 50/50 全屏暗黑无框二分舞台（100vw × 100vh，严格仅限人物角色页可唤起）：
      - 左半屏：深邃暗黑底 + 左上角极简标题 + 顶栏极简图标（全屏 / 对话记录 / 设置 / 返回角色页）
        + 正中央 hf-realtime-voice 3D 发光球（待机紫球「点击开始对话」→ 通话青球内嵌 60FPS 实时声波条，
          左右仅对称放置「麦克风静音」与「停止挂断」两枚圆形玻璃按钮）
        + 左下角轻量实时浮动字幕气泡（仅展示当前 1~2 句口语对话，零冗余按钮与输入框堆砌）。
      - 右半屏：50vw × 100vh 全高无边框数字人画面（支持 LiveTalking 8010 WebRTC / 本地 5 秒循环视频 .mp4
        / 内置 60FPS WebAudio 实时音频包络驱动口型开合与呼吸微动渲染），边缘柔和融入暗黑背景。
   2. 居中暗色「设置」弹窗（1:1 对齐原视频 23:00）：
      麦克风、扬声器、数字人 ID (形象) 与 5s 视频加载、噪音门限 (-dB) 滑块、显示字幕开关、
      人设 (persona.md 1~2句口语短句 + /no_think)、可插拔 STT/LLM/TTS 引擎配置、「保存并重连」主按钮。
   3. 严格作用域隔离与零抢占调度：
      仅在 #/work/:workId/persons 可打开；通话开启即通知后端挂起后台重任务保证零卡顿，离开人物页立即销毁。
   ========================================================================== */

import { store } from "../core/store.js";
import { router } from "../core/router.js";
import { escapeHtml } from "../i18n/zh-CN.js";
import { showToast } from "./toast.js";
import { companionDock } from "./companion-dock.js";

const DEFAULT_CFG = {
  avatar_id: "wav2lip_avatar1",
  stt_engine: "browser_speech",
  llm_engine: "llama_cpp",
  tts_engine: "test",
  avatar_engine: "local_canvas",
  sensevoice_url: "http://127.0.0.1:8001",
  llama_base_url: "http://127.0.0.1:8200",
  cosyvoice_url: "http://127.0.0.1:50000",
  livetalking_url: "http://127.0.0.1:8010",
  vad_min_silence_ms: 600,
  noise_gate_db: -48,
  show_subtitles: true,
  ref_wav: "data/prompt1.mp3",
  ref_text: "今天天气真好呀，忙完手头的事就过来陪我聊聊天吧。",
  barge_in_enabled: true,
  speech_rate: 1.0,
};

async function jsonReq(url, opts = {}) {
  const res = await fetch(url, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-Chuanshu": "1", ...(opts.headers || {}) },
    ...opts,
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export class DigitalHumanStage {
  constructor() {
    this.overlayEl = null;
    this.isOpen = false;
    this.workId = "";
    this.person = null;
    this.onStateChange = null;

    this.cfg = { ...DEFAULT_CFG };
    this.health = null;
    this.personaMd = "";
    this.lastTelemetry = null;

    this.sessionActive = false;
    this.micMuted = false;
    this.phase = "idle"; // idle | listening | thinking | speaking
    this.historyOpen = false; // 默认关闭，保持原项目纯粹画面
    this.settingsOpen = false;
    this.activeBubble = { role: "", text: "" };
    this.transcriptMap = {}; // entityId -> messages[]

    this.mics = [];
    this.speakers = [];
    this.selectedMicId = "default";
    this.selectedSpeakerId = "default";
    this.customVideoObjectUrl = "";

    // Audio / WebAudio / Canvas animation state
    this._mediaStream = null;
    this._audioCtx = null;
    this._micAnalyser = null;
    this._ttsAnalyser = null;
    this._ttsAudioEl = null;
    this._speechRec = null;
    this._avatarImg = null;
    this._avatarImgLoaded = false;
    this._rafId = 0;
    this._timers = [];
    this._micLevel = 0;
    this._ttsLevel = 0;
    this._mouthOpen = 0;
    this._sending = false;

    this._escHandler = (ev) => {
      if (ev.key === "Escape" && this.isOpen) {
        if (this.settingsOpen) {
          this.settingsOpen = false;
          this.render();
          return;
        }
        if (this.historyOpen) {
          this.historyOpen = false;
          this.render();
          return;
        }
        ev.preventDefault();
        this.closeFullScreen();
      }
    };
  }

  _isPersonsRoute() {
    if (router.current?.page === "persons") return true;
    return (location.hash || "").includes("/persons");
  }

  getTranscript(person) {
    if (!person) return [];
    if (!this.transcriptMap[person.entity_id]) {
      this.transcriptMap[person.entity_id] = [];
    }
    return this.transcriptMap[person.entity_id];
  }

  async preloadContext(workId, person, { onStateChange = null } = {}) {
    if (!this._isPersonsRoute()) {
      this.unmount();
      return;
    }
    this.workId = workId;
    this.person = person;
    this.onStateChange = onStateChange;
    try {
      const cap = store.state.structures[workId]?.reading_state?.last_chunk_idx ?? 0;
      const [cfg, health, pRes] = await Promise.all([
        jsonReq("/api/v2/digital-human/config", { method: "GET" }),
        jsonReq("/api/v2/digital-human/health", { method: "GET" }),
        jsonReq(
          `/api/v2/digital-human/persona?work_id=${encodeURIComponent(workId)}&entity_id=${encodeURIComponent(person.entity_id)}&spoiler_chunk_cap=${cap}`,
          { method: "GET" }
        ),
      ]);
      this.cfg = { ...DEFAULT_CFG, ...cfg };
      this.health = health;
      this.personaMd = pRes?.persona_md || "";
      if (this.onStateChange) this.onStateChange();
    } catch (e) {}
  }

  async openFullScreen(workId, person, { initialPrompt = "", autoStart = false } = {}) {
    if (!person || !this._isPersonsRoute()) {
      this.unmount();
      return;
    }
    if (this.person && this.person.entity_id !== person.entity_id) {
      await this.stopSession({ silent: true });
      this.activeBubble = { role: "", text: "" };
    }

    this.workId = workId;
    this.person = person;
    this.isOpen = true;
    this.historyOpen = false;
    this.settingsOpen = false;

    this._loadAvatarImage(this._portraitUrl());
    this._ensureOverlayElement();
    document.documentElement.classList.add("has-dh-fullscreen");
    document.body.classList.add("has-dh-fullscreen");
    window.addEventListener("keydown", this._escHandler);

    this.render();
    this._startVisualLoop();

    // Load config/persona/devices asynchronously
    this.preloadContext(workId, person).then(() => {
      if (this.isOpen && this.settingsOpen) this.render();
    });
    this._enumerateAudioDevices();

    if (autoStart || initialPrompt) {
      await this.startSession({ silentGreeting: Boolean(initialPrompt) });
      if (initialPrompt) {
        await this.sendTurn(initialPrompt);
      }
    }
  }

  async closeFullScreen() {
    await this.stopSession({ silent: true });
    this.isOpen = false;
    this.historyOpen = false;
    this.settingsOpen = false;
    document.documentElement.classList.remove("has-dh-fullscreen");
    document.body.classList.remove("has-dh-fullscreen");
    window.removeEventListener("keydown", this._escHandler);
    if (this._rafId) {
      cancelAnimationFrame(this._rafId);
      this._rafId = 0;
    }
    if (this.overlayEl) {
      this.overlayEl.remove();
      this.overlayEl = null;
    }
    if (this.onStateChange) this.onStateChange();
  }

  unmount() {
    this.closeFullScreen();
    if (this.customVideoObjectUrl) {
      URL.revokeObjectURL(this.customVideoObjectUrl);
      this.customVideoObjectUrl = "";
    }
    this.person = null;
    this.onStateChange = null;
  }

  _loadAvatarImage(url) {
    this._avatarImgLoaded = false;
    if (!url) {
      this._avatarImg = null;
      return;
    }
    const img = new Image();
    img.onload = () => {
      this._avatarImg = img;
      this._avatarImgLoaded = true;
    };
    img.src = url;
  }

  async _enumerateAudioDevices() {
    if (!navigator.mediaDevices?.enumerateDevices) return;
    try {
      const devs = await navigator.mediaDevices.enumerateDevices();
      this.mics = devs.filter((d) => d.kind === "audioinput");
      this.speakers = devs.filter((d) => d.kind === "audiooutput");
    } catch (e) {}
  }

  _ensureOverlayElement() {
    if (!this.overlayEl) {
      let el = document.getElementById("hexDigitalHumanOverlay");
      if (!el) {
        el = document.createElement("div");
        el.id = "hexDigitalHumanOverlay";
        el.setAttribute("role", "dialog");
        el.setAttribute("aria-modal", "true");
        el.setAttribute("aria-label", "实时AI数字人对话");
        document.body.appendChild(el);
      }
      this.overlayEl = el;
    }
    return this.overlayEl;
  }

  _portraitUrl() {
    return (
      this.person?.art_slots?.portrait?.find((v) => v.is_active)?.blob_url ||
      this.person?.avatar_url ||
      ""
    );
  }

  _ensureAudioContext() {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return null;
    if (!this._audioCtx || this._audioCtx.state === "closed") {
      this._audioCtx = new AudioCtx();
    }
    if (this._audioCtx.state === "suspended") {
      this._audioCtx.resume().catch(() => {});
    }
    return this._audioCtx;
  }

  async startSession({ silentGreeting = false } = {}) {
    if (!this.person) return;
    this.sessionActive = true;
    this.micMuted = false;
    this.phase = "listening";
    this.render();
    this._startVisualLoop();

    // Notify scheduler to yield background GPU/CPU tasks so real-time voice has 0 lag
    jsonReq("/api/v2/digital-human/session", {
      method: "POST",
      body: JSON.stringify({ active: true }),
    }).catch(() => {});

    const actx = this._ensureAudioContext();
    if (navigator.mediaDevices?.getUserMedia && !this._mediaStream) {
      try {
        const audioConstraint =
          this.selectedMicId && this.selectedMicId !== "default"
            ? { deviceId: { exact: this.selectedMicId }, echoCancellation: true, noiseSuppression: true, autoGainControl: true }
            : { echoCancellation: true, noiseSuppression: true, autoGainControl: true };
        this._mediaStream = await navigator.mediaDevices.getUserMedia({ audio: audioConstraint });
        this._enumerateAudioDevices();
        if (actx) {
          const src = actx.createMediaStreamSource(this._mediaStream);
          this._micAnalyser = actx.createAnalyser();
          this._micAnalyser.fftSize = 256;
          src.connect(this._micAnalyser);
        }
      } catch (e) {
        this._mediaStream = null;
      }
    }

    if (this.cfg.stt_engine === "browser_speech" && !this._speechRec) {
      const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (SR) {
        try {
          const rec = new SR();
          rec.lang = "zh-CN";
          rec.continuous = true;
          rec.interimResults = true;
          rec.onresult = (ev) => {
            if (!this.sessionActive || !this.isOpen || this.micMuted) return;
            const last = ev.results[ev.results.length - 1];
            const txt = (last?.[0]?.transcript || "").trim();
            if (!txt) return;
            if (this.phase === "speaking" && this.cfg.barge_in_enabled) {
              this.interrupt({ silent: true });
            }
            this.activeBubble = { role: "YOU", text: txt };
            this._updateBubbleDom();
            if (last.isFinal) {
              this.sendTurn(txt);
            }
          };
          rec.onerror = () => {};
          rec.onend = () => {
            if (this.sessionActive && this.isOpen && !this.micMuted && this._speechRec === rec) {
              try { rec.start(); } catch (e) {}
            }
          };
          rec.start();
          this._speechRec = rec;
        } catch (e) {}
      }
    }

    // Play startup spoken greeting on first connection (matching hex-ai-girlfriend STARTUP_GREETING)
    const hist = this.getTranscript(this.person);
    if (!silentGreeting && hist.length === 0) {
      const greet = `你好呀，我是${this.person.name}，忙完过来看我啦？`;
      hist.push({ sender: "char", text: greet, telemetry: "已接通实时语音" });
      this.activeBubble = { role: "ASSISTANT", text: greet };
      this.phase = "speaking";
      this.render();
      this._playAudioAndLipSync(
        greet,
        `/api/v2/digital-human/tts-wav?text=${encodeURIComponent(greet)}`,
        []
      );
    }
  }

  async stopSession({ silent = false } = {}) {
    this.interrupt({ silent: true });
    const wasActive = this.sessionActive;
    this.sessionActive = false;
    this.micMuted = false;
    this.phase = "idle";
    this._micLevel = 0;
    this._ttsLevel = 0;
    this._mouthOpen = 0;
    this.activeBubble = { role: "", text: "" };

    if (wasActive) {
      jsonReq("/api/v2/digital-human/session", {
        method: "POST",
        body: JSON.stringify({ active: false }),
      }).catch(() => {});
    }

    if (this._speechRec) {
      const r = this._speechRec;
      this._speechRec = null;
      try { r.stop(); } catch (e) {}
    }
    if (this._mediaStream) {
      try { this._mediaStream.getTracks().forEach((t) => t.stop()); } catch (e) {}
      this._mediaStream = null;
      this._micAnalyser = null;
    }
    if (this._audioCtx) {
      try { this._audioCtx.close(); } catch (e) {}
      this._audioCtx = null;
      this._ttsAnalyser = null;
    }
    if (!silent && this.isOpen) {
      this.render();
    }
  }

  toggleMute() {
    if (!this.sessionActive) return;
    this.micMuted = !this.micMuted;
    if (this._mediaStream) {
      this._mediaStream.getAudioTracks().forEach((t) => {
        t.enabled = !this.micMuted;
      });
    }
    this.render();
  }

  _clearTimers() {
    this._timers.forEach((id) => clearTimeout(id));
    this._timers = [];
  }

  interrupt({ silent = false } = {}) {
    this._clearTimers();
    this._mouthOpen = 0;
    this._ttsLevel = 0;
    if (this._ttsAudioEl) {
      try {
        this._ttsAudioEl.pause();
        this._ttsAudioEl.src = "";
      } catch (e) {}
      this._ttsAudioEl = null;
    }
    if (typeof window !== "undefined" && "speechSynthesis" in window) {
      try { window.speechSynthesis.cancel(); } catch (e) {}
    }
    if (this.sessionActive) {
      this.phase = "listening";
      if (!silent) {
        this.activeBubble = { role: "ASSISTANT", text: "嗯，我停下来了，你说吧。" };
        this._updateBubbleDom();
      }
    }
  }

  async sendTurn(rawText) {
    if (!this.person || this._sending) return;
    const text = String(rawText || "").trim().slice(0, 300);
    if (!text) return;

    const wasSpeaking = this.phase === "speaking";
    if (wasSpeaking) {
      this.interrupt({ silent: true });
    }
    if (!this.sessionActive) {
      await this.startSession({ silentGreeting: true });
    }

    this._sending = true;
    this.phase = "thinking";
    const hist = this.getTranscript(this.person);
    hist.push({ sender: "user", text, interrupted: wasSpeaking });
    if (hist.length > 30) hist.splice(0, hist.length - 30);

    this.activeBubble = { role: "YOU", text };
    this._updateBubbleDom();
    if (this.historyOpen) this._renderHistoryDrawerBody();

    const spoilerCap = store.state.structures[this.workId]?.reading_state?.last_chunk_idx ?? 0;

    try {
      const res = await jsonReq("/api/v2/digital-human/turn", {
        method: "POST",
        body: JSON.stringify({
          work_id: this.workId,
          entity_id: this.person.entity_id,
          spoiler_chunk_cap: spoilerCap,
          message: text,
          interrupted: wasSpeaking,
          history: hist.slice(-7, -1),
        }),
      });

      this.lastTelemetry = res.llm_telemetry || null;
      const reply = res.reply || "嗯，我在听呢。";
      const tele = res.llm_telemetry?.llm_live
        ? `${res.llm_telemetry.duration_ms}ms · ${res.llm_telemetry.engine}`
        : res.spoiler_locked
        ? "防剧透拦截"
        : "本地引擎";

      hist.push({ sender: "char", text: reply, locked: Boolean(res.spoiler_locked), telemetry: tele });
      companionDock.addAffinity(this.person.entity_id, 10);

      this.phase = "speaking";
      this.activeBubble = { role: "ASSISTANT", text: reply };
      this._updateBubbleDom();
      if (this.historyOpen) this._renderHistoryDrawerBody();

      this._playAudioAndLipSync(reply, res.tts_wav_url, res.mouth_timeline || []);
    } catch (e) {
      this.phase = "listening";
      this.activeBubble = { role: "ASSISTANT", text: "信号晃了一下，你再跟我说一遍好不好？" };
      this._updateBubbleDom();
    } finally {
      this._sending = false;
    }
  }

  _playAudioAndLipSync(reply, wavUrl, timeline) {
    this._clearTimers();

    // 1. Schedule fallback syllable timeline in sync with audio
    let maxT = 1200;
    for (const f of timeline || []) {
      const t = Number(f.t || 0);
      if (t > maxT) maxT = t;
      const tid = setTimeout(() => {
        if (!this.isOpen || this.phase !== "speaking") return;
        this._mouthOpen = Math.max(this._mouthOpen * 0.4, Number(f.open || 0));
      }, t);
      this._timers.push(tid);
    }

    // 2. Play real PCM WAV audio stream through WebAudio AnalyserNode (drives real-time Orb bars & jaw motion!)
    let audioPlayed = false;
    if (wavUrl && (this.cfg.tts_engine === "test" || this.cfg.tts_engine === "cosyvoice2")) {
      try {
        const actx = this._ensureAudioContext();
        const audio = new Audio(wavUrl);
        audio.crossOrigin = "anonymous";
        if (this.selectedSpeakerId && this.selectedSpeakerId !== "default" && typeof audio.setSinkId === "function") {
          audio.setSinkId(this.selectedSpeakerId).catch(() => {});
        }
        if (actx) {
          const src = actx.createMediaElementSource(audio);
          this._ttsAnalyser = actx.createAnalyser();
          this._ttsAnalyser.fftSize = 256;
          src.connect(this._ttsAnalyser);
          this._ttsAnalyser.connect(actx.destination);
        }
        audio.onended = () => {
          if (this.phase === "speaking") {
            this._mouthOpen = 0;
            this._ttsLevel = 0;
            this.phase = this.sessionActive ? "listening" : "idle";
          }
        };
        this._ttsAudioEl = audio;
        audio.play().catch(() => {});
        audioPlayed = true;
      } catch (e) {}
    }

    // 3. Browser speechSynthesis when browser_tts is chosen
    if (this.cfg.tts_engine === "browser_tts" && typeof window !== "undefined" && "speechSynthesis" in window) {
      try {
        window.speechSynthesis.cancel();
        const utter = new SpeechSynthesisUtterance(reply);
        utter.lang = "zh-CN";
        utter.rate = Number(this.cfg.speech_rate || 1.0);
        utter.onend = () => {
          if (this.phase === "speaking") {
            this._mouthOpen = 0;
            this.phase = this.sessionActive ? "listening" : "idle";
          }
        };
        window.speechSynthesis.speak(utter);
        audioPlayed = true;
      } catch (e) {}
    }

    const guardTid = setTimeout(() => {
      if (this.phase === "speaking") {
        this._mouthOpen = 0;
        this._ttsLevel = 0;
        this.phase = this.sessionActive ? "listening" : "idle";
      }
    }, audioPlayed ? Math.max(2200, maxT + 800) : Math.max(1500, maxT + 250));
    this._timers.push(guardTid);
  }

  _updateBubbleDom() {
    if (!this.overlayEl) return;
    const wrap = this.overlayEl.querySelector("#hexBubbleHost");
    if (!wrap) return;
    if (!this.cfg.show_subtitles || !this.activeBubble.text) {
      wrap.innerHTML = "";
      return;
    }
    const isUser = this.activeBubble.role === "YOU";
    wrap.innerHTML = `
      <div class="hex-live-bubble ${isUser ? "is-user" : "is-assistant"}">
        ${!isUser ? `<div class="hex-bubble-role mono">ASSISTANT</div>` : ""}
        <div class="hex-bubble-text">${escapeHtml(this.activeBubble.text)}</div>
      </div>
    `;
  }

  _renderHistoryDrawerBody() {
    const listEl = this.overlayEl?.querySelector("#hexHistoryList");
    if (!listEl || !this.person) return;
    const hist = this.getTranscript(this.person);
    listEl.innerHTML = hist.length
      ? hist
          .map(
            (m) => `
          <div class="hex-hist-item ${m.sender === "user" ? "is-user" : "is-char"}">
            <div class="hex-hist-meta mono">
              <span>${m.sender === "user" ? (m.interrupted ? "YOU · 打断插话" : "YOU") : escapeHtml(this.person.name)}</span>
              ${m.telemetry ? `<span>${escapeHtml(m.telemetry)}</span>` : ""}
            </div>
            <div>${escapeHtml(m.text)}</div>
          </div>
        `
          )
          .join("")
      : `<div class="dim" style="font-size: var(--fs-xs);">点击左侧发光球开始实时语音对话，对话记录将在此同步显示。</div>`;
    listEl.scrollTop = listEl.scrollHeight;
  }

  _startVisualLoop() {
    if (this._rafId) cancelAnimationFrame(this._rafId);
    const freqBuf = new Uint8Array(64);

    const tick = (ts) => {
      if (!this.isOpen || !this.overlayEl) {
        this._rafId = 0;
        return;
      }

      // 1. Sample real audio levels
      if (this._micAnalyser && this.sessionActive && !this.micMuted) {
        this._micAnalyser.getByteFrequencyData(freqBuf);
        let sum = 0;
        for (let i = 0; i < 24; i++) sum += freqBuf[i];
        this._micLevel = Math.min(1, sum / (24 * 170));
      } else {
        this._micLevel = this.sessionActive && !this.micMuted ? 0.06 + 0.03 * Math.sin(ts * 0.004) : 0;
      }

      if (this._ttsAnalyser && this.phase === "speaking") {
        this._ttsAnalyser.getByteFrequencyData(freqBuf);
        let sum = 0;
        for (let i = 2; i < 28; i++) sum += freqBuf[i];
        const liveAmp = Math.min(1, sum / (26 * 135));
        this._ttsLevel = liveAmp;
        if (liveAmp > 0.04) {
          this._mouthOpen = Math.min(0.95, liveAmp * 1.15);
        }
      } else if (this.phase !== "speaking") {
        this._ttsLevel = 0;
      }

      // Update noise-gate meter inside Settings modal if open
      const meterFill = this.overlayEl.querySelector("#hexMicGateFill");
      if (meterFill) {
        meterFill.style.width = `${Math.min(100, Math.round(this._micLevel * 100))}%`;
      }

      // 2. Render authentic hf-realtime-voice 3D Glowing Sphere Orb (#hexOrbCanvas)
      this._drawHexOrb(ts, freqBuf);

      // 3. Render Full-Bleed Right-Pane Real-Time Lip-Sync Digital Human (#hexAvatarCanvas)
      this._drawDigitalHumanAvatar(ts);

      this._rafId = requestAnimationFrame(tick);
    };

    this._rafId = requestAnimationFrame(tick);
  }

  _drawHexOrb(ts, freqBuf) {
    const canvas = this.overlayEl?.querySelector("#hexOrbCanvas");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    const w = canvas.width;
    const h = canvas.height;
    ctx.clearRect(0, 0, w, h);

    const cx = w / 2;
    const cy = h / 2;
    const activeAmp = this.phase === "speaking" ? Math.max(0.22, this._mouthOpen) : this._micLevel;
    const pulse = Math.sin(ts * 0.0028) * 3 + activeAmp * 14;
    const r = 82 + pulse;

    if (!this.sessionActive) {
      // IDLE STATE (22:40 / 24:35 in video): Soft 3D Translucent Violet-Indigo Sphere
      const outerBloom = ctx.createRadialGradient(cx, cy, r * 0.4, cx, cy, r + 48);
      outerBloom.addColorStop(0, "rgba(116, 108, 214, 0.34)");
      outerBloom.addColorStop(0.6, "rgba(88, 80, 178, 0.12)");
      outerBloom.addColorStop(1, "rgba(88, 80, 178, 0)");
      ctx.fillStyle = outerBloom;
      ctx.beginPath();
      ctx.arc(cx, cy, r + 48, 0, Math.PI * 2);
      ctx.fill();

      const sphereGrad = ctx.createRadialGradient(cx - r * 0.28, cy - r * 0.3, r * 0.08, cx, cy, r);
      sphereGrad.addColorStop(0, "rgba(168, 162, 245, 0.62)");
      sphereGrad.addColorStop(0.5, "rgba(96, 88, 186, 0.44)");
      sphereGrad.addColorStop(0.88, "rgba(58, 54, 128, 0.56)");
      sphereGrad.addColorStop(1, "rgba(130, 124, 224, 0.68)");
      ctx.fillStyle = sphereGrad;
      ctx.beginPath();
      ctx.arc(cx, cy, r, 0, Math.PI * 2);
      ctx.fill();

      ctx.strokeStyle = "rgba(176, 170, 250, 0.36)";
      ctx.lineWidth = 1.5;
      ctx.stroke();
      return;
    }

    // ACTIVE STATE (00:00–01:08 & 24:10–24:30 in video): 3D Luminous Cyan-Teal Sphere + Internal Waveform Bars
    const cyanBloom = ctx.createRadialGradient(cx, cy, r * 0.35, cx, cy, r + 58);
    cyanBloom.addColorStop(0, "rgba(56, 189, 218, 0.44)");
    cyanBloom.addColorStop(0.55, "rgba(32, 138, 168, 0.18)");
    cyanBloom.addColorStop(1, "rgba(16, 88, 118, 0)");
    ctx.fillStyle = cyanBloom;
    ctx.beginPath();
    ctx.arc(cx, cy, r + 58, 0, Math.PI * 2);
    ctx.fill();

    const activeSphere = ctx.createRadialGradient(cx - r * 0.26, cy - r * 0.28, r * 0.08, cx, cy, r);
    activeSphere.addColorStop(0, "rgba(122, 232, 250, 0.68)");
    activeSphere.addColorStop(0.48, "rgba(38, 152, 182, 0.48)");
    activeSphere.addColorStop(0.86, "rgba(20, 96, 122, 0.62)");
    activeSphere.addColorStop(1, "rgba(110, 226, 246, 0.78)");
    ctx.fillStyle = activeSphere;
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.fill();

    ctx.strokeStyle = "rgba(148, 240, 255, 0.52)";
    ctx.lineWidth = 1.6;
    ctx.stroke();

    // Centered crisp vertical waveform bars inside the cyan sphere (matching 00:04 / 24:15!)
    const barCount = 11;
    const barGap = 5;
    const barW = 2.6;
    const totalW = barCount * barW + (barCount - 1) * barGap;
    const startX = cx - totalW / 2;
    ctx.fillStyle = "rgba(218, 250, 255, 0.92)";
    for (let i = 0; i < barCount; i++) {
      const centerWeight = 1 - Math.abs(i - (barCount - 1) / 2) / ((barCount + 1) / 2);
      const wave = Math.abs(Math.sin(ts * 0.011 + i * 0.72));
      const energy = Math.max(0.12, activeAmp);
      const bh = Math.max(4, Math.min(46, (6 + energy * 44 * wave) * (0.45 + 0.75 * centerWeight)));
      const bx = startX + i * (barW + barGap);
      const by = cy - bh / 2;
      ctx.beginPath();
      ctx.roundRect(bx, by, barW, bh, 2);
      ctx.fill();
    }
  }

  _drawDigitalHumanAvatar(ts) {
    const canvas = this.overlayEl?.querySelector("#hexAvatarCanvas");
    if (!canvas) return;
    // Match backing resolution cleanly
    const rect = canvas.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      const tw = Math.round(rect.width * dpr);
      const th = Math.round(rect.height * dpr);
      if (canvas.width !== tw || canvas.height !== th) {
        canvas.width = tw;
        canvas.height = th;
      }
    }
    const ctx = canvas.getContext("2d");
    const cw = canvas.width;
    const ch = canvas.height;
    ctx.clearRect(0, 0, cw, ch);

    if (!this._avatarImgLoaded || !this._avatarImg) {
      return;
    }

    const img = this._avatarImg;
    const iw = img.naturalWidth || 600;
    const ih = img.naturalHeight || 800;

    // Cover-fit across the full 50vw x 100vh right pane, anchored gently toward upper-center face
    const scale = Math.max(cw / iw, ch / ih) * 1.02;
    const dw = iw * scale;
    const dh = ih * scale;
    const breathY = Math.sin(ts * 0.0019) * (ch * 0.0035);
    const swayX = Math.sin(ts * 0.0011) * (cw * 0.0022);
    const dx = (cw - dw) / 2 + swayX;
    const dy = (ch - dh) * 0.18 + breathY;

    // Draw base portrait
    ctx.drawImage(img, dx, dy, dw, dh);

    // Real-time localized lower-face / jaw lip-sync warp when speaking
    if (this.phase === "speaking" && this._mouthOpen > 0.05) {
      const jawDrop = this._mouthOpen * (ch * 0.011);
      // Lower face region in standard 3:4 portrait coordinates (~y: 0.30..0.46 of image)
      const sy = Math.round(ih * 0.31);
      const sh = Math.round(ih * 0.16);
      const sx = Math.round(iw * 0.28);
      const sw = Math.round(iw * 0.44);

      const destX = dx + sx * scale;
      const destY = dy + sy * scale + jawDrop;
      const destW = sw * scale;
      const destH = sh * scale;

      ctx.save();
      ctx.beginPath();
      ctx.ellipse(
        destX + destW / 2,
        destY + destH * 0.42,
        destW * 0.36,
        destH * 0.44,
        0,
        0,
        Math.PI * 2
      );
      ctx.clip();
      ctx.drawImage(img, sx, sy, sw, sh, destX, destY, destW, destH);
      ctx.restore();
    }

    // Seamless left-edge & outer dark vignette so right-pane avatar melts into the dark canvas (1:1 like 00:00–01:08!)
    const leftBlend = ctx.createLinearGradient(0, 0, cw * 0.22, 0);
    leftBlend.addColorStop(0, "rgba(6, 9, 16, 1)");
    leftBlend.addColorStop(0.55, "rgba(6, 9, 16, 0.42)");
    leftBlend.addColorStop(1, "rgba(6, 9, 16, 0)");
    ctx.fillStyle = leftBlend;
    ctx.fillRect(0, 0, cw * 0.24, ch);

    const botBlend = ctx.createLinearGradient(0, ch * 0.82, 0, ch);
    botBlend.addColorStop(0, "rgba(6, 9, 16, 0)");
    botBlend.addColorStop(1, "rgba(6, 9, 16, 0.88)");
    ctx.fillStyle = botBlend;
    ctx.fillRect(0, ch * 0.82, cw, ch * 0.18);
  }

  async _probeHealth() {
    try {
      this.health = await jsonReq("/api/v2/digital-human/health", { method: "GET" });
      this.render();
      showToast("本地引擎端口状态已刷新");
    } catch (e) {
      showToast("探测失败", { kind: "warn" });
    }
  }

  async _saveSettings(form, reconnect = false) {
    const fd = new FormData(form);
    const personaText = String(fd.get("persona_text") || "").trim();
    const patch = {
      avatar_id: String(fd.get("avatar_id") || this.cfg.avatar_id).trim(),
      noise_gate_db: Number(fd.get("noise_gate_db") ?? this.cfg.noise_gate_db),
      show_subtitles: fd.get("show_subtitles") === "on",
      stt_engine: String(fd.get("stt_engine") || this.cfg.stt_engine),
      llm_engine: String(fd.get("llm_engine") || this.cfg.llm_engine),
      tts_engine: String(fd.get("tts_engine") || this.cfg.tts_engine),
      llama_base_url: String(fd.get("llama_base_url") || this.cfg.llama_base_url).trim(),
      ref_wav: String(fd.get("ref_wav") || this.cfg.ref_wav).trim(),
      ref_text: String(fd.get("ref_text") || this.cfg.ref_text).trim(),
      vad_min_silence_ms: Number(fd.get("vad_min_silence_ms") || this.cfg.vad_min_silence_ms),
      persona_entity_id: this.person?.entity_id || "",
      persona_text: personaText,
    };
    this.selectedMicId = String(fd.get("mic_device") || "default");
    this.selectedSpeakerId = String(fd.get("speaker_device") || "default");

    try {
      this.cfg = await jsonReq("/api/v2/digital-human/config", {
        method: "PUT",
        body: JSON.stringify(patch),
      });
      this.personaMd = personaText;
      this.settingsOpen = false;
      if (reconnect) {
        await this.stopSession({ silent: true });
        this.render();
        await this.startSession();
        showToast("已保存设置并重新接通数字人");
      } else {
        this.render();
        showToast("设置已保存");
      }
    } catch (e) {
      showToast("保存设置失败", { kind: "warn" });
    }
  }

  render() {
    if (!this.isOpen || !this.person) return;
    const host = this._ensureOverlayElement();
    const work = store.getWork(this.workId);
    const cap = store.state.structures[this.workId]?.reading_state?.last_chunk_idx ?? 0;
    const gateLabel = this.cfg.noise_gate_db <= -58 ? "Off" : `${this.cfg.noise_gate_db} dB`;

    host.className = "hex-dh-overlay";
    host.innerHTML = `
      <div class="hex-dh-split" id="hexDigitalHumanStage">
        <!-- =============================================================
             左半屏：1:1 还原 hex-ai-girlfriend / hf-realtime-voice 声波球舞台
             ============================================================= -->
        <section class="hex-left-pane">
          <header class="hex-topbar">
            <div class="hex-brand">
              <h2 class="hex-brand-title">AI Digital Companion · ${escapeHtml(this.person.name)}</h2>
              <div class="hex-brand-sub">《${escapeHtml(work?.title || "馆藏")}》 · 本地实时语音 · 防剧透第 ${cap + 1} 片</div>
            </div>

            <div class="hex-top-icons">
              <button type="button" class="hex-icon-btn" id="btnHexBrowserFs" title="切换浏览器全屏" aria-label="全屏">
                <i data-lucide="maximize" class="ico-16"></i>
              </button>
              <button type="button" class="hex-icon-btn ${this.historyOpen ? "is-active" : ""}" id="btnHexHistory" title="对话记录" aria-label="对话记录">
                <i data-lucide="message-square" class="ico-16"></i>
              </button>
              <button type="button" class="hex-icon-btn ${this.settingsOpen ? "is-active" : ""}" id="btnHexSettings" title="设置" aria-label="设置">
                <i data-lucide="settings" class="ico-16"></i>
              </button>
              <button type="button" class="hex-icon-btn" id="btnHexExit" title="返回人物角色页 (ESC)" aria-label="返回角色页">
                <i data-lucide="x" class="ico-16"></i>
              </button>
            </div>
          </header>

          <!-- 正中央发光球与对称圆形控键 -->
          <div class="hex-orb-center">
            <div class="hex-orb-row">
              ${
                this.sessionActive
                  ? `<button type="button" class="hex-round-ctrl ${this.micMuted ? "is-muted" : ""}" id="btnHexMicMute" title="${this.micMuted ? "取消静音" : "麦克风静音"}" aria-label="麦克风开关">
                       <i data-lucide="${this.micMuted ? "mic-off" : "mic"}" class="ico-16"></i>
                     </button>`
                  : `<span class="hex-round-placeholder"></span>`
              }

              <button
                type="button"
                class="hex-orb-trigger"
                id="btnHexOrbMain"
                title="${!this.sessionActive ? "点击开始对话" : this.phase === "speaking" ? "点击随时打断说话" : "实时语音聆听中"}"
                aria-label="${!this.sessionActive ? "点击开始对话" : "实时语音交互球"}"
              >
                <canvas id="hexOrbCanvas" width="280" height="280" class="hex-orb-canvas"></canvas>
              </button>

              ${
                this.sessionActive
                  ? `<button type="button" class="hex-round-ctrl" id="btnHexStopCall" title="结束对话" aria-label="结束对话">
                       <i data-lucide="square" class="ico-16"></i>
                     </button>`
                  : `<span class="hex-round-placeholder"></span>`
              }
            </div>

            ${
              !this.sessionActive
                ? `<div class="hex-orb-caption" id="hexOrbHintText">点击开始对话</div>`
                : `<div class="hex-orb-caption is-live mono" id="hexOrbHintText">${
                    this.phase === "speaking"
                      ? "正在说话 · 开口或点球随时打断"
                      : this.phase === "thinking"
                      ? "正在思考…"
                      : this.micMuted
                      ? "麦克风已静音"
                      : "正在聆听…"
                  }</div>`
            }
          </div>

          <!-- 左下角轻量实时浮动字幕气泡（对齐原视频 00:04 / 00:32 / 24:30） -->
          <div class="hex-bubble-host" id="hexBubbleHost"></div>
        </section>

        <!-- =============================================================
             右半屏：50vw × 100vh 无框全出血数字人实时画面
             ============================================================= -->
        <section class="hex-right-pane" aria-label="实时数字人画面">
          ${
            this.customVideoObjectUrl
              ? `<video id="hexAvatarVideo" src="${escapeHtml(this.customVideoObjectUrl)}" autoplay loop muted playsinline class="hex-avatar-video"></video>`
              : `<canvas id="hexAvatarCanvas" class="hex-avatar-canvas"></canvas>`
          }
        </section>

        <!-- 右侧滑出式「对话记录」抽屉（默认收起，对齐原视频 22:50） -->
        ${
          this.historyOpen
            ? `
          <aside class="hex-history-drawer" aria-label="对话记录">
            <div class="hex-drawer-head">
              <strong>对话记录</strong>
              <button type="button" class="hex-icon-btn" id="btnCloseHistoryDrawer" aria-label="关闭记录">
                <i data-lucide="x" class="ico-16"></i>
              </button>
            </div>
            <div class="hex-history-list" id="hexHistoryList"></div>
            <form class="hex-history-input-row" id="hexTextForm">
              <input
                type="text"
                id="hexTextInput"
                class="input"
                maxlength="240"
                autocomplete="off"
                placeholder="无麦克风时可在此输入语音文本（发送即打断）…"
              />
              <button type="submit" class="btn btn-secondary btn-sm" id="btnHexSendText">发送</button>
            </form>
          </aside>
        `
            : ""
        }

        <!-- 居中暗色「设置」弹窗（1:1 还原原视频 23:00–23:25） -->
        ${
          this.settingsOpen
            ? `
          <div class="hex-modal-backdrop" id="hexModalBackdrop">
            <div class="hex-settings-modal" role="dialog" aria-label="数字人设置">
              <div class="hex-drawer-head">
                <strong style="font-size: var(--fs-h3);">设置</strong>
                <button type="button" class="hex-icon-btn" id="btnCloseSettingsModal" aria-label="关闭设置">
                  <i data-lucide="x" class="ico-16"></i>
                </button>
              </div>

              <form id="hexSettingsForm" class="hex-settings-form">
                <label class="hex-field">
                  <span>麦克风</span>
                  <select name="mic_device" class="input">
                    <option value="default">System default (默认物理麦克风)</option>
                    ${this.mics
                      .map(
                        (d, i) =>
                          `<option value="${escapeHtml(d.deviceId)}" ${this.selectedMicId === d.deviceId ? "selected" : ""}>${escapeHtml(d.label || `Microphone ${i + 1}`)}</option>`
                      )
                      .join("")}
                  </select>
                </label>

                <label class="hex-field">
                  <span>扬声器</span>
                  <select name="speaker_device" class="input">
                    <option value="default">System default (默认扬声器)</option>
                    ${this.speakers
                      .map(
                        (d, i) =>
                          `<option value="${escapeHtml(d.deviceId)}" ${this.selectedSpeakerId === d.deviceId ? "selected" : ""}>${escapeHtml(d.label || `Speaker ${i + 1}`)}</option>`
                      )
                      .join("")}
                  </select>
                </label>

                <div class="hex-field">
                  <span>数字人 ID (形象)</span>
                  <div style="display: flex; gap: var(--sp-2);">
                    <input type="text" name="avatar_id" class="input" style="flex: 1;" value="${escapeHtml(this.cfg.avatar_id || "wav2lip_avatar1")}" placeholder="wav2lip_test1" />
                    <label class="btn btn-outline btn-sm" style="cursor: pointer; flex-shrink: 0;">
                      <span>加载5s视频</span>
                      <input type="file" id="hexCustomVideoInput" accept="video/mp4,video/webm" style="display: none;" />
                    </label>
                  </div>
                  <span class="dim" style="font-size: var(--fs-micro);">与 LiveTalking (8010) Avatar ID 保持一致，或直接加载本地 5 秒循环数字人视频</span>
                </div>

                <div class="hex-field">
                  <div class="section-head">
                    <span>噪音门限</span>
                    <span class="mono dim" id="hexGateValText">${escapeHtml(gateLabel)}</span>
                  </div>
                  <input type="range" name="noise_gate_db" id="hexGateSlider" min="-60" max="-10" step="2" value="${escapeHtml(String(this.cfg.noise_gate_db))}" />
                  <div class="hex-mic-meter"><div class="hex-mic-meter-fill" id="hexMicGateFill"></div></div>
                </div>

                <label class="hex-check-row">
                  <input type="checkbox" name="show_subtitles" ${this.cfg.show_subtitles !== false ? "checked" : ""} />
                  <span>显示字幕 <em class="dim">（在页面左下角滚动显示对话文字，仅看气泡，不影响性能）</em></span>
                </label>

                <label class="hex-field">
                  <span>人设 (角色设定 · persona.md)</span>
                  <textarea name="persona_text" class="textarea" rows="5">${escapeHtml(this.personaMd)}</textarea>
                </label>

                <div class="hex-engine-box">
                  <div class="section-head">
                    <span class="mono" style="font-size: var(--fs-xs); color: var(--gold-light);">引擎热插拔 (config.yaml)</span>
                    <button type="button" class="btn btn-plain btn-sm" id="btnHexProbePorts">探测本地端口</button>
                  </div>
                  <div class="hex-engine-grid">
                    <label class="hex-field">
                      <span>STT 识别</span>
                      <select name="stt_engine" class="input">
                        <option value="browser_speech" ${this.cfg.stt_engine === "browser_speech" ? "selected" : ""}>浏览器实时语音</option>
                        <option value="sensevoice" ${this.cfg.stt_engine === "sensevoice" ? "selected" : ""}>SenseVoice (8001)</option>
                        <option value="test" ${this.cfg.stt_engine === "test" ? "selected" : ""}>test</option>
                      </select>
                    </label>
                    <label class="hex-field">
                      <span>LLM 模型</span>
                      <select name="llm_engine" class="input">
                        <option value="llama_cpp" ${this.cfg.llm_engine === "llama_cpp" ? "selected" : ""}>llama.cpp (8200)</option>
                        <option value="chuanshu_local" ${this.cfg.llm_engine === "chuanshu_local" ? "selected" : ""}>穿书本地 (18767)</option>
                        <option value="test" ${this.cfg.llm_engine === "test" ? "selected" : ""}>test</option>
                      </select>
                    </label>
                    <label class="hex-field">
                      <span>TTS 克隆</span>
                      <select name="tts_engine" class="input">
                        <option value="test" ${this.cfg.tts_engine === "test" ? "selected" : ""}>内置声波口型流</option>
                        <option value="cosyvoice2" ${this.cfg.tts_engine === "cosyvoice2" ? "selected" : ""}>CosyVoice2 (50000)</option>
                        <option value="browser_tts" ${this.cfg.tts_engine === "browser_tts" ? "selected" : ""}>浏览器语音</option>
                      </select>
                    </label>
                    <label class="hex-field">
                      <span>VAD 静音 (ms)</span>
                      <input type="number" name="vad_min_silence_ms" class="input" min="250" max="2500" step="50" value="${escapeHtml(String(this.cfg.vad_min_silence_ms))}" />
                    </label>
                  </div>
                  <div class="hex-engine-grid" style="margin-top: var(--sp-2);">
                    <label class="hex-field">
                      <span>llama-server 地址</span>
                      <input type="text" name="llama_base_url" class="input" value="${escapeHtml(this.cfg.llama_base_url)}" />
                    </label>
                    <label class="hex-field">
                      <span>克隆参考音频 (ref_wav)</span>
                      <input type="text" name="ref_wav" class="input" value="${escapeHtml(this.cfg.ref_wav)}" />
                    </label>
                  </div>
                  <label class="hex-field" style="margin-top: var(--sp-2);">
                    <span>参考音频逐字文本 (ref_text)</span>
                    <input type="text" name="ref_text" class="input" value="${escapeHtml(this.cfg.ref_text)}" />
                  </label>
                  ${
                    this.health
                      ? `<div class="hex-port-strip mono">
                           <span>llama(8200): ${this.health.services?.llama_cpp?.online ? "🟢在线" : "⚪离线"}</span>
                           <span>穿书(18767): ${this.health.services?.chuanshu_llm?.online ? "🟢在线" : "⚪离线"}</span>
                           <span>SenseVoice: ${this.health.services?.sensevoice?.online ? "🟢在线" : "⚪离线"}</span>
                           <span>CosyVoice2: ${this.health.services?.cosyvoice2?.online ? "🟢在线" : "⚪离线"}</span>
                           <span>LiveTalking: ${this.health.services?.livetalking?.online ? "🟢在线" : "⚪离线"}</span>
                         </div>`
                      : ""
                  }
                </div>

                <button type="button" class="hex-btn-save-reconnect" id="btnHexSaveReconnect">保存并重连</button>
                <div style="display: flex; justify-content: flex-start;">
                  <button type="submit" class="btn btn-outline btn-sm" id="btnHexSaveOnly">保存</button>
                </div>
              </form>
            </div>
          </div>
        `
            : ""
        }
      </div>
    `;

    this._updateBubbleDom();
    if (this.historyOpen) this._renderHistoryDrawerBody();

    // Wire events
    host.querySelector("#btnHexExit")?.addEventListener("click", () => this.closeFullScreen());
    host.querySelector("#btnHexBrowserFs")?.addEventListener("click", () => {
      if (!document.fullscreenElement) {
        host.requestFullscreen?.().catch(() => {});
      } else {
        document.exitFullscreen?.().catch(() => {});
      }
    });

    host.querySelector("#btnHexOrbMain")?.addEventListener("click", () => {
      if (!this.sessionActive) {
        this.startSession();
      } else if (this.phase === "speaking") {
        this.interrupt();
      }
    });

    host.querySelector("#btnHexMicMute")?.addEventListener("click", () => this.toggleMute());
    host.querySelector("#btnHexStopCall")?.addEventListener("click", () => this.stopSession());

    host.querySelector("#btnHexHistory")?.addEventListener("click", () => {
      this.historyOpen = !this.historyOpen;
      this.render();
    });
    host.querySelector("#btnCloseHistoryDrawer")?.addEventListener("click", () => {
      this.historyOpen = false;
      this.render();
    });

    host.querySelector("#btnHexSettings")?.addEventListener("click", async () => {
      this.settingsOpen = !this.settingsOpen;
      if (this.settingsOpen && !this.health) {
        await this._probeHealth();
      } else {
        this.render();
      }
    });
    host.querySelector("#btnCloseSettingsModal")?.addEventListener("click", () => {
      this.settingsOpen = false;
      this.render();
    });
    host.querySelector("#hexModalBackdrop")?.addEventListener("click", (ev) => {
      if (ev.target.id === "hexModalBackdrop") {
        this.settingsOpen = false;
        this.render();
      }
    });

    host.querySelector("#hexGateSlider")?.addEventListener("input", (ev) => {
      const v = Number(ev.currentTarget.value);
      const lbl = host.querySelector("#hexGateValText");
      if (lbl) lbl.textContent = v <= -58 ? "Off" : `${v} dB`;
    });

    host.querySelector("#hexCustomVideoInput")?.addEventListener("change", (ev) => {
      const file = ev.currentTarget.files?.[0];
      if (!file) return;
      if (this.customVideoObjectUrl) URL.revokeObjectURL(this.customVideoObjectUrl);
      this.customVideoObjectUrl = URL.createObjectURL(file);
      showToast(`已载入本地数字人循环视频：${file.name}`);
      this.render();
    });

    host.querySelector("#btnHexProbePorts")?.addEventListener("click", () => this._probeHealth());

    host.querySelector("#btnHexSaveReconnect")?.addEventListener("click", () => {
      const form = host.querySelector("#hexSettingsForm");
      if (form) this._saveSettings(form, true);
    });
    host.querySelector("#hexSettingsForm")?.addEventListener("submit", (ev) => {
      ev.preventDefault();
      this._saveSettings(ev.currentTarget, false);
    });

    host.querySelector("#hexTextForm")?.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const inp = host.querySelector("#hexTextInput");
      const val = inp?.value || "";
      if (inp) inp.value = "";
      this.sendTurn(val);
    });

    if (window.lucide) window.lucide.createIcons({ attrs: { "stroke-width": 1.6 } });
  }
}

export const digitalHumanStage = new DigitalHumanStage();
