/* ==========================================================================
   AI 接口连接工具 (js/local-ai-bridge.js)
   下载到本地打开时可连接本地大模型、生图与语音服务；在线预览仅允许公开 HTTPS 接口，其余自动回退内置对话与语音
   ========================================================================== */
window.LocalAIBridge = {
  _canCallUrl(rawUrl) {
    if (!rawUrl || !String(rawUrl).trim()) return false;
    const u = String(rawUrl).trim();
    const isLocalPage = (window.location.protocol === 'file:' || window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1');
    if (isLocalPage) return true;
    if (!/^https:\/\//i.test(u)) return false;
    if (/^https:\/\/(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[0-1])\.)/i.test(u)) return false;
    return true;
  },
  isLlmConfigured(cfg) { return Boolean(cfg && this._canCallUrl(cfg.llmUrl)); },
  isComfyConfigured(cfg) { return Boolean(cfg && this._canCallUrl(cfg.comfyUrl)); },
  isTtsConfigured(cfg) { return Boolean(cfg && this._canCallUrl(cfg.ttsUrl)); },

  async chatWithCharacter(ch, sysPrompt, history, userText, cfg) {
    if (!this._canCallUrl(cfg && cfg.llmUrl)) throw new Error('Preview fallback');
    const endpoint = cfg.llmUrl.replace(/\/+$/, '') + (cfg.llmUrl.includes('/chat/completions') ? '' : '/chat/completions');
    const messages = [{ role: 'system', content: sysPrompt }];
    (history || []).slice(-6).forEach(h => {
      messages.push({ role: 'user', content: h.user });
      messages.push({ role: 'assistant', content: JSON.stringify({ mood: h.mood, spoken: h.spoken, subtext: h.subtext }) });
    });
    messages.push({ role: 'user', content: userText });

    const resp = await fetch(endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model: cfg.llmModel || 'qwen2.5:14b', messages, temperature: 0.78 })
    });
    const data = await resp.json();
    const raw = data.choices && data.choices[0] && data.choices[0].message ? data.choices[0].message.content : '';
    const jsonMatch = raw.match(/\{[\s\S]*\}/);
    if (jsonMatch) return JSON.parse(jsonMatch[0]);
    if (raw) return { mood: 'ALOOF', guard_delta: -5, trust_delta: 10, spoken: raw, subtext: '目光微动，静静看着你。' };
    throw new Error('Empty response');
  },

  async generateStillViaComfy(promptEn, cfg) {
    if (!this._canCallUrl(cfg && cfg.comfyUrl)) throw new Error('Preview fallback');
    const base = cfg.comfyUrl.replace(/\/+$/, '');
    const workflow = {
      "3": { "class_type": "KSampler", "inputs": { "seed": Math.floor(Math.random() * 1e9), "steps": 20, "cfg": 3.5, "sampler_name": "euler", "scheduler": "simple", "denoise": 1, "model": ["4", 0], "positive": ["6", 0], "negative": ["7", 0], "latent_image": ["5", 0] } },
      "4": { "class_type": "CheckpointLoaderSimple", "inputs": { "ckpt_name": "flux1-dev-fp8.safetensors" } },
      "5": { "class_type": "EmptyLatentImage", "inputs": { "width": 1280, "height": 720, "batch_size": 1 } },
      "6": { "class_type": "CLIPTextEncode", "inputs": { "text": promptEn, "clip": ["4", 1] } },
      "7": { "class_type": "CLIPTextEncode", "inputs": { "text": "text, watermark, blurry, deformed", "clip": ["4", 1] } },
      "8": { "class_type": "VAEDecode", "inputs": { "samples": ["3", 0], "vae": ["4", 2] } },
      "9": { "class_type": "SaveImage", "inputs": { "filename_prefix": "novel_scene", "images": ["8", 0] } }
    };
    const r = await fetch(base + '/prompt', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ prompt: workflow })
    });
    const { prompt_id } = await r.json();
    for (let i = 0; i < 30; i++) {
      await new Promise(res => setTimeout(res, 1000));
      const hr = await fetch(base + '/history/' + prompt_id);
      const hist = await hr.json();
      if (hist[prompt_id] && hist[prompt_id].outputs && hist[prompt_id].outputs["9"]) {
        const imgInfo = hist[prompt_id].outputs["9"].images[0];
        return `${base}/view?filename=${encodeURIComponent(imgInfo.filename)}&subfolder=${encodeURIComponent(imgInfo.subfolder || '')}&type=${encodeURIComponent(imgInfo.type || 'output')}`;
      }
    }
    throw new Error('Generation timeout');
  },

  async speakWithLocalTts(text, cfg) {
    if (!this._canCallUrl(cfg && cfg.ttsUrl)) throw new Error('Preview fallback');
    const clean = String(text).replace(/[“”"]/g, '');
    const resp = await fetch(cfg.ttsUrl, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ input: clean, text: clean, voice: cfg.ttsVoice || 'default' })
    });
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const audio = new Audio(url);
    await audio.play();
  }
};
