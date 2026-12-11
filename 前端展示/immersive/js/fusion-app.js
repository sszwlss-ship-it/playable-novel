/* ==========================================================================
   单本小说专属沉浸页核心交互脚本 (js/fusion-app.js)
   四大板块：小说封面 · 阅读正文 · 登场人物 · 关键物证
   100% 日常中文提示与按钮，阅读章节自动解锁人物前中后期变化与物证防剧透
   ========================================================================== */
document.addEventListener('DOMContentLoaded', async function () {
  let live;
  try { live = await window.LibraryImmersion.load(); }
  catch (error) { window.LibraryImmersion.error(error); return; }
  const DOSSIER_BOOKS = window.DOSSIER_BOOKS || {};
  const MASTER_DECON_SHEETS = window.MASTER_DECON_SHEETS || {};
  const EXTRA_CHAR_DATA = window.EXTRA_CHAR_DATA || {};
  const IMMERSION_DATA = window.IMMERSION_DATA || {};

  const CHAR_SLUGS = {}; // 真实书籍的图片仅通过资产字段提供，避免同名人物串用原型图。
  live.dossier.characters.forEach(character => { if (character.assetSlug) CHAR_SLUGS[character.id] = character.assetSlug; });

  const WORLD_THEMES = {[live.bookId]: {bgSrc: live.book.image}};

  function resolveAsset(src) {
    if (!src) return '';
    if (window.__ASSET_POOL) {
      if (window.__ASSET_POOL[src]) return window.__ASSET_POOL[src];
      const norm = src.startsWith('./') ? src : ('./' + src.replace(/^\/+/, ''));
      if (window.__ASSET_POOL[norm]) return window.__ASSET_POOL[norm];
    }
    return src;
  }

  function escapeXml(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  // 把原先数据里的英文工程代号清洗成自然中文（统一转为 前期 / 中期 / 后期）
  function humanizeActText(txt) {
    return String(txt || '')
      .replace(/^ACT\s*I\s*·\s*/i, '前期 · ')
      .replace(/^ACT\s*II\s*·\s*/i, '中期 · ')
      .replace(/^ACT\s*III\s*·\s*/i, '后期 · ')
      .replace(/^V1\s*·\s*/i, '前期穿搭 · ')
      .replace(/^V2\s*·\s*/i, '中期穿搭 · ')
      .replace(/^V3\s*·\s*/i, '后期穿搭 · ');
  }

  function stageWord(act) {
    return act === 3 ? '后期' : (act === 2 ? '中期' : '前期');
  }

  // ==================== 单书核心状态 ====================
  const state = {
    books: Array.isArray(window.WORLD_HUB_BOOKS) ? [...window.WORLD_HUB_BOOKS] : [],
    activeBookKey: live.bookId,
    mainTab: 'cover', // 'cover' | 'reader' | 'dossier' | 'exhibits'
    cameFromReader: false,
    activePinIndex: -1,
    activePinOutcome: '',
    readerFontSize: LibraryImmersion.fontSize,
    readerPaperMode: false,
    readerWeatherOn: true,
    showAnnotations: true,
    exhibitFilter: 'all', // 'all' | 'unlocked' | 'locked'
    progressBus: {
      workplace: { chapterIdx: 0, activeAct: 1, hasRead: false },
      literary: { chapterIdx: 0, activeAct: 1, hasRead: false },
      xianxia: { chapterIdx: 0, activeAct: 1, hasRead: false }
    },
    paletteCache: {},
    weatherOverride: null,
    weatherModeActive: 'rain',
    ambientSoundOn: false,
    audioPlaying: false,
    audioStepIndex: 0,
    audioTimer: null,
    pendingCustomImage: null
  };

  let currentCharId = '';
  let currentFactionFilter = 'ALL';
  let charSearchQuery = '';
  let currentVariantIndex = 0;
  let selectedSlotIndex = 1;
  let cameraFocusSlot = 'all';
  let wireframeMode = false;
  let loupeEnabled = false;
  let torchActive = false;
  let compareCharId = '';
  let exportPaperVintage = true;
  let activeBgBuf = 'a';
  let lastBgUrl = '';

  let archiveContextList = [];
  let activeExhibitIndex = 0;
  let archiveShowAnnotations = true;
  let archiveDeredact = false;
  const tempUnlockedSpoilers = new Set();
  const customAudioUrls = {};

  try {
    const saved = localStorage.getItem('library_immersion_v1:' + live.bookId);
    if (saved) {
      const parsed = JSON.parse(saved);
      if (parsed.progressBus && typeof parsed.progressBus === 'object') {
        Object.assign(state.progressBus, parsed.progressBus);
      }
      if (parsed.activeBookKey && state.books.some(b => b.bookKey === parsed.activeBookKey)) {
        state.activeBookKey = parsed.activeBookKey;
      }
    }
  } catch (_) {}

  function persistState() {
    try {
      localStorage.setItem('library_immersion_v1:' + live.bookId, JSON.stringify({
        activeBookKey: state.activeBookKey,
        progressBus: state.progressBus
      }));
    } catch (_) {}
    const bus = ensureBookBus(state.activeBookKey);
    LibraryImmersion.save(bus.chapterIdx, bus.hasRead);
  }

  function ensureBookBus(bookKey) {
    const bk = bookKey || state.activeBookKey;
    if (!state.progressBus[bk]) {
      state.progressBus[bk] = { chapterIdx: 0, activeAct: 1, hasRead: false };
    }
    return state.progressBus[bk];
  }

  function getActiveBook() {
    return state.books.find(b => b.bookKey === state.activeBookKey) || state.books[0];
  }

  function getDossierBook(bookKey) {
    return DOSSIER_BOOKS[bookKey || state.activeBookKey] || {characters:[]};
  }

  function getCurrentChar() {
    const dBook = getDossierBook(state.activeBookKey);
    return dBook.characters.find(c => c.id === currentCharId) || dBook.characters[0] || null;
  }

  function getActiveAct() {
    return ensureBookBus(state.activeBookKey).activeAct || 1;
  }

  function showToast(msg) {
    const wrap = document.getElementById('toastContainer');
    if (!wrap) return;
    const el = document.createElement('div');
    el.className = 'px-4 py-2.5 rounded-full text-xs font-medium bg-[#141824]/95 text-white border border-white/18 shadow-2xl backdrop-blur-xl animate-panel';
    el.textContent = msg;
    wrap.appendChild(el);
    setTimeout(() => {
      el.style.opacity = '0';
      el.style.transition = 'opacity 0.28s ease';
      setTimeout(() => el.remove(), 300);
    }, 2600);
  }

  function copyTextSafe(text, okMsg) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(() => showToast(okMsg)).catch(() => fallbackCopy(text, okMsg));
    } else {
      fallbackCopy(text, okMsg);
    }
  }
  function fallbackCopy(text, okMsg) {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); showToast(okMsg); } catch (_) {}
    document.body.removeChild(ta);
  }

  const offscreenCanvas = document.createElement('canvas');
  offscreenCanvas.width = 1600;
  offscreenCanvas.height = 1200;
  let loupeSnapshotUrl = '';
  const imageCache = {};

  function loadImg(src) {
    return new Promise((resolve) => {
      if (!src) { resolve(null); return; }
      if (imageCache[src] && imageCache[src].complete) { resolve(imageCache[src]); return; }
      const im = new Image();
      im.onload = () => { imageCache[src] = im; resolve(im); };
      im.onerror = () => resolve(null);
      im.src = src;
    });
  }

  function getEffectiveGallery(ch) {
    const raw = Array.isArray(ch.gallery) ? ch.gallery : [];
    if (!raw.length) {
      /* v2 评审调整：占位卡原来是一片近黑的渐变 + 18% 透明度的细圆圈，
         11 张卡排开时看起来像「没做完」的黑框，是沉浸页最伤质感的地方。

         现在占位也要有设计：
           · 用人物自己的 color（势力色）打一层径向光，让 11 张卡彼此有区分
           · 首字做成大号衬线字当图形，不是小字标签
           · 底部压暗渐变，给名字留可读性
         没 color 就用主题金兜底。 */
      const tint = ch.color || '#d4b483';
      const initial = escapeXml((ch.id || '?').charAt(0));
      const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 800">
<defs>
<radialGradient id="glow" cx="50%" cy="38%" r="70%">
<stop offset="0%" stop-color="${tint}" stop-opacity="0.42"/>
<stop offset="55%" stop-color="${tint}" stop-opacity="0.10"/>
<stop offset="100%" stop-color="#0b0e16" stop-opacity="0"/>
</radialGradient>
<linearGradient id="bg" x1="0" y1="0" x2="0" y2="1">
<stop offset="0%" stop-color="#1a2233"/>
<stop offset="100%" stop-color="#0a0d14"/>
</linearGradient>
<linearGradient id="foot" x1="0" y1="0" x2="0" y2="1">
<stop offset="0%" stop-color="#000" stop-opacity="0"/>
<stop offset="100%" stop-color="#000" stop-opacity="0.72"/>
</linearGradient>
</defs>
<rect width="600" height="800" fill="url(#bg)"/>
<rect width="600" height="800" fill="url(#glow)"/>
<text x="300" y="400" text-anchor="middle" fill="${tint}" fill-opacity="0.5"
 font-size="260" font-weight="900" font-family="'Noto Serif CJK SC','Source Han Serif SC',serif">${initial}</text>
<rect y="520" width="600" height="280" fill="url(#foot)"/>
</svg>`;
      return [{ title: ch.id, src: 'data:image/svg+xml;utf8,' + encodeURIComponent(svg) }];
    }
    return raw.map(g => Object.assign({}, g, { src: resolveAsset(g.src) }));
  }

  function getImmersionMeta(ch, bookKeyOverride) {
    if (!ch) return {soundscape:{title:'环境配乐',meta:'合成环境音',mode:'literary'},acts:[],exhibits:[]};
    const bk = bookKeyOverride || state.activeBookKey;
    if (IMMERSION_DATA[ch.id]) return IMMERSION_DATA[ch.id];
    return {
      soundscape: {
        title: `《${ch.id} · 角色配乐》`,
        meta: '环境氛围背景音乐',
        mode: bk === 'literary' ? 'literary' : (bk === 'xianxia' ? 'xianxia' : 'workplace'),
        rootHz: 146.83
      },
      acts: [
        { act: 1, label: '前期 · 初登场', role: ch.role || '', quote: ch.quote || '', stats: ch.stats || [8,8,8,8,8], grade: '' },
        { act: 2, label: '中期 · 剧情深入', role: ch.role || '', quote: ch.quote || '', stats: ch.stats || [9,8,9,8,9], grade: '' },
        { act: 3, label: '后期 · 终局状态', role: ch.role || '', quote: ch.quote || '', stats: ch.stats || [9,9,9,9,10], grade: '' }
      ],
      exhibits: [
        {
          code: 'EXH-ORIG-01',
          title: `${ch.id}的随身信物记录`,
          type: '随身物证原件',
          chapter: '第 1 章',
          unlockAct: 1,
          style: bk === 'literary' ? 'paper' : (bk === 'xianxia' ? 'jade' : 'audit'),
          body: `持有人：${ch.id}\n关键物品：${(ch.items || ['随身信物']).join('、')}\n记录内容：{{REDACTED:这件物品里藏着解开后面谜团的重要线索}}。`,
          marginNote: `${ch.id}的手写备注：${ch.quote || ch.surface || ''}`
        }
      ]
    };
  }

  // ==================== 环境声音播放器 ====================
  const UnifiedAudio = (function () {
    let ctx = null;
    let masterGain = null;
    let modeActive = 'none';
    let activeNodes = [];
    let chordTimer = null;
    let customAudioEl = null;

    function ensureCtx() {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      if (!ctx) ctx = new AC();
      if (ctx.state === 'suspended') ctx.resume();
      return ctx;
    }

    function clearNodes() {
      if (chordTimer) { clearInterval(chordTimer); chordTimer = null; }
      activeNodes.forEach(n => {
        try { if (n.stop) n.stop(); } catch (_) {}
        try { if (n.disconnect) n.disconnect(); } catch (_) {}
      });
      activeNodes = [];
      if (customAudioEl) {
        try { customAudioEl.pause(); } catch (_) {}
      }
    }

    function playWorldAmbient() {
      const c = ensureCtx();
      if (!c) return;
      clearNodes();
      modeActive = 'world';
      state.ambientSoundOn = true;

      masterGain = c.createGain();
      masterGain.gain.setValueAtTime(0.001, c.currentTime);
      masterGain.gain.exponentialRampToValueAtTime(0.055, c.currentTime + 1.0);
      masterGain.connect(c.destination);

      const wm = state.weatherModeActive || 'mist';
      const freqs = (wm === 'abyss' || wm === 'stardust')
        ? [146.83, 220.0, 329.63]
        : (wm === 'sand' ? [130.81, 196.0, 293.66] : [174.61, 261.63, 392.0]);

      freqs.forEach((f, idx) => {
        const osc = c.createOscillator();
        const g = c.createGain();
        osc.type = idx === 2 ? 'triangle' : 'sine';
        osc.frequency.value = f;
        g.gain.value = idx === 2 ? 0.14 : 0.34;
        osc.connect(g);
        g.connect(masterGain);
        osc.start();
        activeNodes.push(osc, g);
      });
      syncAudioUI();
    }

    function playCharScore(ch) {
      const c = ensureCtx();
      if (!c) return;
      clearNodes();
      modeActive = 'char';
      state.ambientSoundOn = true;

      const customUrl = customAudioUrls[ch.id];
      if (customUrl) {
        if (!customAudioEl) {
          customAudioEl = new Audio();
          customAudioEl.loop = true;
        }
        customAudioEl.src = customUrl;
        customAudioEl.volume = 0.72;
        customAudioEl.play().catch(() => {});
        syncAudioUI();
        return;
      }

      const meta = getImmersionMeta(ch).soundscape;
      const mode = meta.mode || state.activeBookKey || 'workplace';
      const rootHz = meta.rootHz || 146.83;

      masterGain = c.createGain();
      masterGain.gain.setValueAtTime(0.001, c.currentTime);
      masterGain.gain.linearRampToValueAtTime(0.16, c.currentTime + 0.85);
      masterGain.connect(c.destination);

      const bufSize = c.sampleRate * 2;
      const noiseBuf = c.createBuffer(1, bufSize, c.sampleRate);
      const out = noiseBuf.getChannelData(0);
      let b0 = 0, b1 = 0, b2 = 0;
      for (let i = 0; i < bufSize; i++) {
        const w = Math.random() * 2 - 1;
        b0 = 0.997 * b0 + w * 0.029;
        b1 = 0.985 * b1 + w * 0.032;
        b2 = 0.950 * b2 + w * 0.048;
        out[i] = (b0 + b1 + b2) * 0.24;
      }
      const noise = c.createBufferSource();
      noise.buffer = noiseBuf;
      noise.loop = true;

      const filter = c.createBiquadFilter();
      filter.type = mode === 'workplace' ? 'bandpass' : 'lowpass';
      filter.frequency.value = mode === 'workplace' ? 920 : (mode === 'literary' ? 420 : 1250);
      filter.Q.value = mode === 'workplace' ? 0.7 : 1.1;

      const nGain = c.createGain();
      nGain.gain.value = mode === 'workplace' ? 0.20 : 0.15;
      noise.connect(filter).connect(nGain).connect(masterGain);
      noise.start();
      activeNodes.push(noise, filter, nGain);

      const ratios = mode === 'xianxia' ? [1, 1.5, 2, 3] : (mode === 'literary' ? [1, 1.125, 1.5] : [1, 1.5, 1.189]);
      ratios.forEach((r, idx) => {
        const osc = c.createOscillator();
        const oGain = c.createGain();
        const lp = c.createBiquadFilter();
        osc.type = idx === 0 ? 'sine' : 'triangle';
        osc.frequency.value = rootHz * r * (idx === 0 ? 0.5 : 1);
        lp.type = 'lowpass';
        lp.frequency.value = mode === 'xianxia' ? 1400 : 620;
        oGain.gain.value = idx === 0 ? 0.22 : 0.08;
        osc.connect(lp).connect(oGain).connect(masterGain);
        osc.start();
        activeNodes.push(osc, lp, oGain);
      });

      const scale = mode === 'xianxia' ? [1, 1.125, 1.333, 1.5, 1.778, 2] : [1, 1.2, 1.333, 1.5, 1.8];
      chordTimer = setInterval(() => {
        if (modeActive !== 'char' || !ctx || !masterGain) return;
        const now = ctx.currentTime;
        const osc = ctx.createOscillator();
        const g = ctx.createGain();
        const ratio = scale[Math.floor(Math.random() * scale.length)];
        osc.type = mode === 'xianxia' ? 'sine' : 'triangle';
        osc.frequency.setValueAtTime(rootHz * 2 * ratio, now);
        g.gain.setValueAtTime(0.0001, now);
        g.gain.linearRampToValueAtTime(0.07, now + 0.08);
        g.gain.exponentialRampToValueAtTime(0.0001, now + 2.5);
        osc.connect(g).connect(masterGain);
        osc.start(now);
        osc.stop(now + 2.6);
      }, 2800);

      syncAudioUI();
    }

    function stopAll() {
      modeActive = 'none';
      state.ambientSoundOn = false;
      if (masterGain && ctx) {
        try { masterGain.gain.linearRampToValueAtTime(0.0001, ctx.currentTime + 0.22); } catch (_) {}
      }
      setTimeout(() => { if (modeActive === 'none') clearNodes(); }, 250);
      syncAudioUI();
    }

    function toggleGlobal() {
      if (state.ambientSoundOn) {
        stopAll();
        showToast('已关闭背景环境音');
      } else {
        if (state.mainTab === 'dossier' && getCurrentChar()) playCharScore(getCurrentChar());
        else playWorldAmbient();
        showToast('已开启背景环境音');
      }
    }

    function toggleChar(ch) {
      if (state.ambientSoundOn && modeActive === 'char') stopAll();
      else playCharScore(ch);
    }

    function syncForTab(tab) {
      if (!state.ambientSoundOn) { syncAudioUI(); return; }
      if (tab === 'dossier' && getCurrentChar()) playCharScore(getCurrentChar());
      else playWorldAmbient();
    }

    return {
      playWorldAmbient, playCharScore, stopAll, toggleGlobal, toggleChar, syncForTab,
      isCharPlaying: () => state.ambientSoundOn && modeActive === 'char'
    };
  })();

  function syncAudioUI() {
    const lbl = document.getElementById('globalAudioLabel');
    const icon = document.getElementById('globalAudioIcon');
    if (lbl) lbl.textContent = state.ambientSoundOn ? '环境音: 开' : '环境音: 关';
    if (icon) icon.setAttribute('data-lucide', state.ambientSoundOn ? 'volume-2' : 'volume-x');

    const ch = getCurrentChar();
    const sc = getImmersionMeta(ch).soundscape;
    const cleanTitle = String(sc.title || '').split('·')[0].trim() + (String(sc.title || '').includes('》') && !String(sc.title || '').split('·')[0].includes('》') ? '》' : '');
    const titleEl = document.getElementById('soundscape-title');
    const metaEl = document.getElementById('soundscape-meta');
    const eqEl = document.getElementById('soundscape-eq');
    const playIcon = document.getElementById('soundscape-play-icon');
    const playingChar = UnifiedAudio.isCharPlaying();
    if (titleEl) titleEl.textContent = ch && customAudioUrls[ch.id] ? `${cleanTitle}（自定义音乐）` : cleanTitle;
    if (metaEl) metaEl.textContent = sc.meta;
    if (eqEl) eqEl.classList.toggle('is-playing', playingChar);
    if (playIcon) playIcon.setAttribute('data-lucide', playingChar ? 'pause' : 'play');

    if (window.lucide) window.lucide.createIcons();
  }

  // ==================== 封面色调提取与动态天气画布 ====================
  function computePaletteFromRGB(r, g, b, preferredAccent) {
    const lum = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
    const isLight = lum >= 0.48;
    const mr = isLight ? Math.round(r * 0.68 + 242 * 0.32) : Math.round(r * 0.72 + 11 * 0.28);
    const mg = isLight ? Math.round(g * 0.68 + 240 * 0.32) : Math.round(g * 0.72 + 15 * 0.28);
    const mb = isLight ? Math.round(b * 0.68 + 235 * 0.32) : Math.round(b * 0.72 + 24 * 0.28);
    return { r: mr, g: mg, b: mb, isLight, accent: preferredAccent || (isLight ? '#b83b2a' : '#5E9EFF') };
  }

  function extractBookPalette(book, onReady) {
    if (state.paletteCache[book.id]) {
      onReady(state.paletteCache[book.id]);
      return;
    }
    const img = new Image();
    img.onload = () => {
      try {
        const canvas = document.getElementById('paletteCanvas');
        const ctx = canvas.getContext('2d', { willReadFrequently: true });
        ctx.clearRect(0, 0, 96, 64);
        ctx.drawImage(img, 0, 0, 96, 64);
        const data = ctx.getImageData(4, 8, 44, 48).data;
        let rSum = 0, gSum = 0, bSum = 0, count = 0;
        for (let i = 0; i < data.length; i += 4) {
          if (data[i + 3] < 128) continue;
          rSum += data[i]; gSum += data[i + 1]; bSum += data[i + 2]; count++;
        }
        if (count > 0) {
          const fb = book.fallbackPalette || { r: 18, g: 26, b: 40, accent: '#5E9EFF' };
          const pal = computePaletteFromRGB(
            Math.round((rSum / count) * 0.45 + fb.r * 0.55),
            Math.round((gSum / count) * 0.45 + fb.g * 0.55),
            Math.round((bSum / count) * 0.45 + fb.b * 0.55),
            fb.accent
          );
          state.paletteCache[book.id] = pal;
          onReady(pal);
          return;
        }
      } catch (_) {}
      const fb = book.fallbackPalette || { r: 18, g: 26, b: 40, accent: '#5E9EFF' };
      const pal = computePaletteFromRGB(fb.r, fb.g, fb.b, fb.accent);
      state.paletteCache[book.id] = pal;
      onReady(pal);
    };
    img.onerror = () => {
      const fb = book.fallbackPalette || { r: 18, g: 26, b: 40, accent: '#5E9EFF' };
      const pal = computePaletteFromRGB(fb.r, fb.g, fb.b, fb.accent);
      state.paletteCache[book.id] = pal;
      onReady(pal);
    };
    img.src = resolveAsset(book.image);
  }

  function applyCSSPalette(pal) {
    const root = document.documentElement;
    root.style.setProperty('--mist-r', String(pal.r));
    root.style.setProperty('--mist-g', String(pal.g));
    root.style.setProperty('--mist-b', String(pal.b));
    root.style.setProperty('--mist-accent', pal.accent);

    if (pal.isLight) {
      root.style.setProperty('--mist-text', '#1b1d21');
      root.style.setProperty('--mist-muted', 'rgba(27, 29, 33, 0.65)');
      root.style.setProperty('--mist-subtle', 'rgba(27, 29, 33, 0.12)');
      root.style.setProperty('--mist-card-bg', 'rgba(248, 245, 238, 0.84)');
      root.style.setProperty('--mist-card-border', 'rgba(27, 29, 33, 0.15)');
    } else {
      root.style.setProperty('--mist-text', '#f4efe6');
      root.style.setProperty('--mist-muted', 'rgba(244, 239, 230, 0.68)');
      root.style.setProperty('--mist-subtle', 'rgba(244, 239, 230, 0.16)');
      root.style.setProperty('--mist-card-bg', 'rgba(14, 18, 29, 0.82)');
      root.style.setProperty('--mist-card-border', 'rgba(244, 239, 230, 0.15)');
    }
  }

  const weatherEngine = {
    rafId: null,
    particles: [],
    initParticles(count) {
      this.particles = [];
      for (let i = 0; i < count; i++) {
        this.particles.push({
          x: Math.random(), y: Math.random(),
          r: 1 + Math.random() * 2.5,
          alpha: 0.18 + Math.random() * 0.55,
          phase: Math.random() * Math.PI * 2
        });
      }
    },
    start() {
      if (this.rafId) cancelAnimationFrame(this.rafId);
      if (!this.particles.length) this.initParticles(68);
      const tick = () => {
        let canvasId = null;
        if (state.mainTab === 'cover') canvasId = 'coverWeatherCanvas';
        else if (state.mainTab === 'reader' && state.readerWeatherOn && !state.readerPaperMode) canvasId = 'readerWeatherCanvas';

        if (canvasId) {
          const canvas = document.getElementById(canvasId);
          if (canvas) {
            const rect = canvas.getBoundingClientRect();
            if (rect.width > 0 && rect.height > 0) {
              if (canvas.width !== Math.floor(rect.width) || canvas.height !== Math.floor(rect.height)) {
                canvas.width = Math.floor(rect.width);
                canvas.height = Math.floor(rect.height);
              }
              this.drawFrame(canvas, canvas.width, canvas.height);
            }
          }
        }
        this.rafId = requestAnimationFrame(tick);
      };
      this.rafId = requestAnimationFrame(tick);
    },
    drawFrame(canvas, w, h) {
      const ctx = canvas.getContext('2d');
      ctx.clearRect(0, 0, w, h);
      const mode = state.weatherOverride || state.weatherModeActive || 'mist';
      for (let i = 0; i < this.particles.length; i++) {
        const p = this.particles[i];
        p.phase += 0.024;
        if (mode === 'rain') {
          p.x -= 0.0022; p.y += 0.014 + p.r * 0.002;
          if (p.y > 1.05) { p.y = -0.05; p.x = Math.random() * 1.15; }
          if (p.x < -0.05) p.x = 1.05;
          ctx.strokeStyle = `rgba(210, 230, 245, ${p.alpha * 0.48})`;
          ctx.lineWidth = 1.1;
          ctx.beginPath();
          ctx.moveTo(p.x * w, p.y * h);
          ctx.lineTo(p.x * w - 5, p.y * h + 18);
          ctx.stroke();
        } else if (mode === 'snow') {
          p.x += Math.sin(p.phase) * 0.0006; p.y += 0.0018 + p.r * 0.0005;
          if (p.y > 1.03) { p.y = -0.03; p.x = Math.random(); }
          ctx.fillStyle = `rgba(248, 251, 255, ${p.alpha * 0.78})`;
          ctx.beginPath();
          ctx.arc(p.x * w, p.y * h, p.r * 1.05, 0, Math.PI * 2);
          ctx.fill();
        } else if (mode === 'stardust') {
          p.x += Math.cos(p.phase * 0.7) * 0.0003; p.y -= 0.0008 + p.r * 0.0002;
          if (p.y < -0.03) { p.y = 1.03; p.x = Math.random(); }
          const tw = 0.35 + 0.65 * Math.abs(Math.sin(p.phase * 1.4));
          ctx.fillStyle = i % 4 === 0 ? `rgba(242, 198, 114, ${p.alpha * tw})` : `rgba(210, 228, 255, ${p.alpha * tw})`;
          ctx.beginPath();
          ctx.arc(p.x * w, p.y * h, p.r * 0.9, 0, Math.PI * 2);
          ctx.fill();
        } else if (mode === 'sand') {
          p.x += 0.0032 + p.r * 0.0007; p.y += Math.sin(p.phase) * 0.0006;
          if (p.x > 1.04) { p.x = -0.04; p.y = Math.random(); }
          ctx.fillStyle = `rgba(232, 174, 92, ${p.alpha * 0.56})`;
          ctx.beginPath();
          ctx.arc(p.x * w, p.y * h, p.r * 0.95, 0, Math.PI * 2);
          ctx.fill();
        } else if (mode === 'abyss') {
          p.x += Math.sin(p.phase * 0.8) * 0.0005; p.y -= 0.0011 + p.r * 0.0003;
          if (p.y < -0.04) { p.y = 1.04; p.x = Math.random(); }
          const glow = 0.4 + 0.6 * Math.abs(Math.sin(p.phase));
          ctx.fillStyle = i % 3 === 0 ? `rgba(124, 220, 194, ${p.alpha * glow * 0.75})` : `rgba(232, 194, 116, ${p.alpha * glow * 0.55})`;
          ctx.beginPath();
          ctx.arc(p.x * w, p.y * h, p.r * 1.25, 0, Math.PI * 2);
          ctx.fill();
        } else {
          p.x += 0.00045; p.y += Math.sin(p.phase * 0.6) * 0.0003;
          if (p.x > 1.05) p.x = -0.05;
          ctx.fillStyle = `rgba(255, 253, 248, ${p.alpha * 0.34})`;
          ctx.beginPath();
          ctx.arc(p.x * w, p.y * h, p.r * 1.6, 0, Math.PI * 2);
          ctx.fill();
        }
      }
    }
  };

  // ==================== 全局板块切换与进度同步 ====================
  function switchMainTab(targetTab, opts) {
    stopAudioGuide();
    state.mainTab = targetTab;
    document.body.dataset.tab = targetTab;
    document.body.dataset.world = state.activeBookKey;

    if (opts && typeof opts.cameFromReader === 'boolean') {
      state.cameFromReader = opts.cameFromReader;
    } else if (targetTab !== 'dossier') {
      state.cameFromReader = false;
    }

    document.getElementById('coverStage').classList.toggle('hidden', targetTab !== 'cover');
    document.getElementById('readerStage').classList.toggle('hidden', targetTab !== 'reader');
    document.getElementById('dossierView').classList.toggle('hidden', targetTab !== 'dossier');
    document.getElementById('exhibitsStage').classList.toggle('hidden', targetTab !== 'exhibits');

    renderTopNav();

    if (targetTab === 'cover') renderCoverStage();
    else if (targetTab === 'reader') renderReaderStage();
    else if (targetTab === 'dossier') {
      if (!getDossierBook().characters.length) {
        document.getElementById('dossierView').innerHTML = '<div class="library-empty">这本书还没有人物关系数据。可在加工中心生成后查看。</div>';
        return;
      }
      if (opts && opts.charId) {
        currentCharId = opts.charId;
      }
      const act = getActiveAct();
      const ch = getCurrentChar();
      const vLen = (ch.visualSpec && Array.isArray(ch.visualSpec.variants)) ? ch.visualSpec.variants.length : 1;
      currentVariantIndex = Math.min(act - 1, Math.max(0, vLen - 1));
      renderDossierAll(true);
      window.scrollTo({ top: 0, behavior: 'instant' });
    } else if (targetTab === 'exhibits') {
      renderExhibitsStage();
      window.scrollTo({ top: 0, behavior: 'instant' });
    }

    UnifiedAudio.syncForTab(targetTab);
  }

  function switchBookUniverse(bookKey) {
    if (!DOSSIER_BOOKS[bookKey]) return;
    stopAudioGuide();
    state.activeBookKey = bookKey;
    state.weatherOverride = null;
    state.activePinIndex = -1;
    state.activePinOutcome = '';
    currentFactionFilter = 'ALL';
    compareCharId = '';
    cameraFocusSlot = 'all';
    currentCharId = DOSSIER_BOOKS[bookKey].characters.length ? DOSSIER_BOOKS[bookKey].characters[0].id : '';
    lastBgUrl = '';
    document.body.dataset.world = bookKey;
    document.title = `${getActiveBook().title} · 小说沉浸阅读与人物设定页`;
    const assetLink = document.getElementById('asset-library-link');
    if (assetLink) {
      const bookId = (window.LibraryImmersion && window.LibraryImmersion.data && window.LibraryImmersion.data.bookId) || bookKey;
      assetLink.href = '/art-assets/' + encodeURIComponent(bookId);
    }
    persistState();
    switchMainTab('cover');
  }

  function setGlobalAct(nextAct, silent) {
    const bus = ensureBookBus(state.activeBookKey);
    const clamped = Math.max(1, Math.min(3, Number(nextAct) || 1));
    bus.activeAct = clamped;
    persistState();

    const ch = getCurrentChar();
    if (!ch) { renderTopNav(); return; }
    const vLen = (ch.visualSpec && Array.isArray(ch.visualSpec.variants)) ? ch.visualSpec.variants.length : 1;
    currentVariantIndex = Math.min(clamped - 1, Math.max(0, vLen - 1));

    renderTopNav();
    if (state.mainTab === 'reader') renderReaderStage();
    else if (state.mainTab === 'dossier') renderDossierAll(false);
    else if (state.mainTab === 'exhibits') renderExhibitsStage();

    if (!silent) {
      showToast(`防剧透范围已切至「${stageWord(clamped)}」，人物经历与物证已同步刷新`);
    }
  }

  function setReaderChapter(chapIdx) {
    const book = getActiveBook();
    const bus = ensureBookBus(state.activeBookKey);
    bus.hasRead = true;
    bus.chapterIdx = Math.max(0, Math.min((book.chapters || []).length - 1, chapIdx));
    const chap = (book.chapters || [])[bus.chapterIdx];
    const chapAct = (chap && chap.actLevel) ? chap.actLevel : 1;

    let unlockedNew = false;
    if (chapAct > bus.activeAct) {
      bus.activeAct = chapAct;
      unlockedNew = true;
    }
    persistState();
    renderTopNav();

    if (unlockedNew) {
      showToast(`已读到第 ${bus.chapterIdx + 1} 章：自动为你解锁了人物「${stageWord(chapAct)}」的新变化与隐藏物证！`);
    }
  }

  function renderTopNav() {
    const book = getActiveBook();
    const dBook = getDossierBook(state.activeBookKey);
    const act = getActiveAct();
    const totalChars = (dBook.characters || []).length;
    const totalExs = (dBook.characters || []).reduce((s, c) => s + (getImmersionMeta(c).exhibits || []).length, 0);

    document.getElementById('navBookTitle').textContent = `《${book.title}》`;
    document.getElementById('navBookSubtitle').textContent = book.subtitle || '';
    document.getElementById('navTabCharsLabel').textContent = `登场人物 (${totalChars})`;
    document.getElementById('navTabExhibitsLabel').textContent = `关键物证 (${totalExs})`;
    document.querySelector('[data-main-tab="exhibits"]').hidden = totalExs === 0;

    document.querySelectorAll('.main-tab-btn').forEach(btn => {
      const active = btn.getAttribute('data-main-tab') === state.mainTab;
      btn.className = active
        ? 'main-tab-btn px-3 sm:px-4 py-1.5 rounded-full font-semibold bg-white text-slate-950 shadow transition shrink-0 flex items-center gap-1.5'
        : 'main-tab-btn px-3 sm:px-4 py-1.5 rounded-full text-white/75 hover:text-white transition shrink-0 flex items-center gap-1.5';
    });

    document.querySelectorAll('.global-act-btn').forEach(btn => {
      const a = Number(btn.getAttribute('data-global-act'));
      const active = a === act;
      btn.className = active
        ? 'global-act-btn px-2.5 py-1 rounded-full bg-white text-slate-950 font-semibold transition'
        : 'global-act-btn px-2.5 py-1 rounded-full text-white/65 hover:text-white transition';
    });

    // 同步抽屉内的示例作品切换器
    const sw = document.getElementById('drawerBookSwitcher');
    if (sw) {
      sw.replaceChildren();
      state.books.forEach(b => {
        const active = b.bookKey === state.activeBookKey;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = active
          ? 'px-2.5 py-2 rounded-xl bg-white text-slate-950 font-semibold text-xs truncate transition'
          : 'px-2.5 py-2 rounded-xl bg-white/[0.06] hover:bg-white/[0.14] text-white/80 text-xs truncate transition';
        btn.textContent = `《${b.title}》`;
        btn.addEventListener('click', () => {
          document.getElementById('studio-drawer-backdrop').classList.add('hidden');
          document.getElementById('studio-drawer-backdrop').classList.remove('flex');
          switchBookUniverse(b.bookKey);
          showToast(`已切换为《${b.title}》单书专属沉浸页`);
        });
        sw.appendChild(btn);
      });
    }

    if (window.lucide) window.lucide.createIcons();
  }

  // ==================== 板块 1：小说封面与故事地点预览 ====================
  function renderCoverStage() {
    const book = getActiveBook();
    const dBook = getDossierBook(state.activeBookKey);
    const bus = ensureBookBus(state.activeBookKey);

    state.weatherModeActive = book.weatherMode || 'mist';
    const heroImg = document.getElementById('coverHeroImg');
    const wTheme = WORLD_THEMES[state.activeBookKey] || {};
    heroImg.src = wTheme.customBg || resolveAsset(book.image);

    extractBookPalette(book, (pal) => {
      if (state.mainTab !== 'cover') return;
      applyCSSPalette(pal);
    });

    const scene = document.getElementById('coverCoordText');
    scene.parentElement.style.display = book.worldCoord ? '' : 'none';
    scene.textContent = book.worldCoord ? `故事主要场景：${book.worldCoord}` : '';
    document.getElementById('coverBookTitle').textContent = book.title;
    document.getElementById('coverAuthorLine').textContent = book.author || '';
    document.getElementById('coverLogline').textContent = book.logline || '';
    document.getElementById('coverEpigraph').textContent = book.epigraph ? `“${book.epigraph}”` : '';

    const tagsRow = document.getElementById('coverTagsRow');
    tagsRow.replaceChildren();
    (book.tags || []).forEach(t => {
      const sp = document.createElement('span');
      sp.className = 'px-2.5 py-0.5 rounded-full text-xs';
      sp.style.background = 'var(--mist-card-bg)';
      sp.style.border = '1px solid var(--mist-card-border)';
      sp.textContent = t;
      tagsRow.appendChild(sp);
    });

    const bookmark = readingPosition(LibraryImmersion.reading, LibraryImmersion.data.hasSource);
    document.getElementById('coverStartReadLabel').textContent =
      bus.hasRead && bookmark.label ? `继续阅读 · ${bookmark.label}` : '开始阅读';
    document.getElementById('coverOpenCharsLabel').textContent =
      `认识登场人物 (${(dBook.characters || []).length}人)`;
    const graphLink = document.getElementById('coverGraphLink');
    graphLink.hidden = !LibraryImmersion.data.graphUrl;
    if (!graphLink.hidden) graphLink.href = LibraryImmersion.data.graphUrl;

    // 渲染画面上的地点圆点与推拉镜头
    const rig = document.getElementById('worldCameraRig');
    const pinsLayer = document.getElementById('coverHotspotsLayer');
    const detailCol = document.getElementById('coverPinDetailCol');
    const mistEl = document.getElementById('coverMistOverlay');
    pinsLayer.replaceChildren();
    detailCol.replaceChildren();

    const hotspots = book.hotspots || [];
    if (state.activePinIndex >= 0 && hotspots[state.activePinIndex]) {
      const h = hotspots[state.activePinIndex];
      rig.style.transformOrigin = `${h.x}% ${h.y}%`;
      rig.style.transform = `scale(${h.zoom || 1.56})`;
      mistEl.className = 'absolute inset-0 mist-veil-pin pointer-events-none';

      const choicesHtml = (h.choices || []).map((c, idx) => `
        <button type="button" data-cover-choice="${idx}" class="w-full text-left px-3.5 py-2.5 rounded-xl text-xs sm:text-sm bg-white/10 hover:bg-white/20 border border-white/15 text-white transition flex items-center justify-between gap-2">
          <span>${escapeXml(c.action)}</span>
          <i data-lucide="chevron-right" class="w-4 h-4 shrink-0 opacity-70"></i>
        </button>
      `).join('');

      const card = document.createElement('div');
      card.className = 'w-full max-w-md rounded-3xl bg-[#0e111a]/88 backdrop-blur-2xl border border-white/20 p-5 text-[#f5f1e8] shadow-2xl pointer-events-auto select-text animate-panel';
      card.innerHTML = `
        <div class="flex items-center justify-between gap-2 pb-2.5 mb-2.5 border-b border-white/10">
          <span class="text-xs text-[#e2b866] font-medium">故事地点 ${state.activePinIndex + 1} · ${escapeXml(h.subtitle)}</span>
          <button type="button" id="closePinCardBtn" class="px-2.5 py-1 rounded-full text-xs bg-white/10 hover:bg-white/20 text-white/85">收回全图</button>
        </div>
        <h3 class="font-editorial text-xl font-bold mb-2">${escapeXml(h.title)}</h3>
        <p class="text-xs sm:text-sm text-white/85 leading-relaxed mb-3.5">${escapeXml(h.sensory)}</p>
        <div class="space-y-2 mb-3">
          <div class="text-xs text-white/55">在现场看看细节：</div>
          ${choicesHtml}
        </div>
        ${state.activePinOutcome ? `
          <div class="p-3 rounded-2xl bg-[#e2b866]/15 border border-[#e2b866]/35 text-xs sm:text-sm text-[#f8e7be] leading-relaxed mb-3 animate-panel">
            ${escapeXml(state.activePinOutcome)}
          </div>
        ` : ''}
        <div class="flex flex-wrap items-center justify-between gap-2 pt-2.5 border-t border-white/10 text-xs">
          <div class="flex items-center gap-1.5">
            ${h.leadChar ? `<button type="button" id="pinGotoCharBtn" class="px-3 py-1.5 rounded-full bg-white/12 hover:bg-white/20 text-white">查看人物：${escapeXml(h.leadChar)}</button>` : ''}
            ${h.exhibitRef ? `<button type="button" id="pinGotoExBtn" class="px-3 py-1.5 rounded-full bg-white/12 hover:bg-white/20 text-amber-200">查看这件物证</button>` : ''}
          </div>
          <button type="button" id="pinGotoChapBtn" class="px-3.5 py-1.5 rounded-full bg-white text-slate-950 font-semibold">去读这一章 →</button>
        </div>
      `;

      card.querySelector('#closePinCardBtn').addEventListener('click', () => {
        state.activePinIndex = -1;
        state.activePinOutcome = '';
        renderCoverStage();
      });
      card.querySelectorAll('[data-cover-choice]').forEach(btn => {
        btn.addEventListener('click', () => {
          const ch = (h.choices || [])[Number(btn.getAttribute('data-cover-choice'))];
          if (ch) {
            state.activePinOutcome = ch.outcome;
            renderCoverStage();
          }
        });
      });
      const cBtn = card.querySelector('#pinGotoCharBtn');
      if (cBtn && h.leadChar) {
        cBtn.addEventListener('click', () => switchMainTab('dossier', { charId: h.leadChar }));
      }
      const eBtn = card.querySelector('#pinGotoExBtn');
      if (eBtn && h.exhibitRef) {
        eBtn.addEventListener('click', () => openExhibitByCharAndCode(h.exhibitRef.charId, h.exhibitRef.code));
      }
      card.querySelector('#pinGotoChapBtn').addEventListener('click', () => {
        setReaderChapter(h.chapterJump || 0);
        switchMainTab('reader');
      });

      detailCol.appendChild(card);
    } else {
      rig.style.transformOrigin = '62% 50%';
      rig.style.transform = 'scale(1.02)';
      mistEl.className = 'absolute inset-0 mist-veil-cover pointer-events-none';
    }

    hotspots.forEach((h, idx) => {
      const isSel = state.activePinIndex === idx;
      const pin = document.createElement('button');
      pin.type = 'button';
      pin.className = 'absolute pointer-events-auto group flex items-center gap-2 -translate-x-1/2 -translate-y-1/2 z-20 transition-transform hover:scale-110';
      pin.style.left = `${h.x}%`;
      pin.style.top = `${h.y}%`;
      pin.innerHTML = `
        <span class="relative flex items-center justify-center w-7 h-7 rounded-full shadow-xl border ${
          isSel ? 'bg-white text-slate-950 border-white scale-110' : 'bg-black/65 text-white border-white/80 backdrop-blur-md'
        }">
          <span class="hotspot-ring"></span>
          <span class="text-xs font-bold">${idx + 1}</span>
        </span>
        <span class="px-2.5 py-1 rounded-full text-xs font-medium whitespace-nowrap bg-black/70 text-white border border-white/20 backdrop-blur-md shadow-lg">
          ${escapeXml(h.title)}
        </span>
      `;
      pin.addEventListener('click', (e) => {
        e.stopPropagation();
        state.activePinIndex = isSel ? -1 : idx;
        state.activePinOutcome = '';
        renderCoverStage();
      });
      pinsLayer.appendChild(pin);
    });

    if (window.lucide) window.lucide.createIcons();
  }

  // ==================== 板块 2：阅读正文（段落内直接看物证与人物） ====================
  function renderReaderStage() {
    const book = getActiveBook();
    const bus = ensureBookBus(state.activeBookKey);
    bus.hasRead = true;
    const chapters = book.chapters || [];
    if (bus.chapterIdx >= chapters.length) bus.chapterIdx = 0;
    const chap = chapters[bus.chapterIdx];
    const emptyMount = document.getElementById('readerContentMount');
    if (!chap) {
      emptyMount.innerHTML = '<div class="library-empty">这本书暂时没有可读内容。</div>';
      return;
    }
    if (!Array.isArray(chap.paragraphs)) {
      emptyMount.innerHTML = '<div class="library-empty">正在读取原文…</div>';
      LibraryImmersion.source(chap).then(paragraphs => {
        chap.paragraphs = paragraphs;
        if (getActiveBook() === book && state.mainTab === 'reader' && book.chapters[bus.chapterIdx] === chap) renderReaderStage();
      }).catch(error => {
        emptyMount.innerHTML = '';
        const text = document.createElement('p'); text.className = 'library-empty'; text.textContent = error.message;
        emptyMount.appendChild(text);
      });
      return;
    }
    LibraryImmersion.save(bus.chapterIdx, true);

    const wTheme = WORLD_THEMES[state.activeBookKey] || {};
    document.getElementById('readerBgImg').src = wTheme.customBg || resolveAsset(book.image);
    state.weatherModeActive = (chap && chap.moodShift && chap.moodShift.weather) ? chap.moodShift.weather : (book.weatherMode || 'mist');

    const fontSizeClass = state.readerFontSize === 'sm' ? 'text-[15px] leading-8' : (state.readerFontSize === 'lg' ? 'text-xl leading-10' : 'text-[17px] leading-9');
    const mount = document.getElementById('readerContentMount');
    mount.replaceChildren();

    const chapBtnsHtml = chapters.map((c, idx) => {
      const active = idx === bus.chapterIdx;
      return `
        <button type="button" data-read-chap="${idx}" class="px-3.5 py-1.5 rounded-full text-xs font-medium transition shrink-0 ${
          active ? 'bg-white text-slate-950 font-semibold shadow' : 'bg-white/[0.08] text-white/75 hover:bg-white/15 hover:text-white'
        }">
          ${escapeXml(c.title)}
        </button>
      `;
    }).join('');

    const paperSurfaceClass = state.readerPaperMode
      ? 'bg-[#f6f1e5] text-[#1f1d1a] border border-black/10 shadow-2xl'
      : 'bg-[#0f131d]/88 text-[#f2eee6] border border-white/12 backdrop-blur-2xl shadow-2xl';

    const paragraphsHtml = (chap.paragraphs || []).map((p, pIdx) => {
      const triggers = (p.triggers || []).map((tr, tIdx) => {
        if (tr.type === 'exhibit') {
          return `<button type="button" data-inline-tr="${pIdx}-${tIdx}" class="px-3.5 py-1.5 rounded-full text-xs font-medium inline-flex items-center gap-1.5 transition hover:scale-[1.02] ${
            state.readerPaperMode ? 'bg-[#8c2d23] text-white' : 'bg-[var(--theme-tint)] text-slate-950 font-semibold'
          }">
            <i data-lucide="file-text" class="w-3.5 h-3.5"></i>
            <span>${escapeXml(tr.label)}</span>
          </button>`;
        }
        if (tr.type === 'cinema') {
          return `<button type="button" data-inline-tr="${pIdx}-${tIdx}" class="px-3.5 py-1.5 rounded-full text-xs font-semibold inline-flex items-center gap-1.5 transition hover:scale-[1.02] ${
            state.readerPaperMode ? 'bg-[#1f1d1a] text-[#f6f1e5]' : 'bg-white text-slate-950'
          }">
            <i data-lucide="message-circle" class="w-3.5 h-3.5"></i>
            <span>${escapeXml(tr.label)}</span>
          </button>`;
        }
        return `<button type="button" data-inline-tr="${pIdx}-${tIdx}" class="px-3.5 py-1.5 rounded-full text-xs font-medium inline-flex items-center gap-1.5 transition hover:scale-[1.02] ${
          state.readerPaperMode ? 'bg-black/[0.07] text-[#1f1d1a] hover:bg-black/15' : 'bg-white/[0.09] text-white hover:bg-white/20 border border-white/15'
        }">
          <i data-lucide="user" class="w-3.5 h-3.5"></i>
          <span>${escapeXml(tr.label)}</span>
        </button>`;
      }).join('');

      return `
        <div class="space-y-3">
          <p class="font-editorial ${fontSizeClass} indent-8 tracking-wide">${escapeXml(p.text)}</p>
          ${state.showAnnotations && p.annotation ? `
            <div class="ml-4 sm:ml-8 px-3.5 py-2 rounded-xl text-xs leading-relaxed border-l-2 ${
              state.readerPaperMode ? 'bg-black/[0.045] text-[#57524a] border-l-[#8c2d23]' : 'bg-white/[0.05] text-white/65 border-l-[var(--theme-tint)]'
            }">
              ${escapeXml(p.annotation)}
            </div>
          ` : ''}
          ${triggers ? `<div class="ml-4 sm:ml-8 flex flex-wrap items-center gap-2 pt-0.5">${triggers}</div>` : ''}
        </div>
      `;
    }).join('');

    const unit = LibraryImmersion.mode === 'source' ? '章' : '片';
    const sheet = document.createElement('div');
    sheet.className = `rounded-3xl p-6 sm:p-10 transition-colors animate-panel ${paperSurfaceClass}`;
    sheet.innerHTML = `
      <!-- 顶部章节切换与阅读习惯工具栏 -->
      <div class="flex flex-wrap items-center justify-between gap-3 pb-5 mb-6 border-b ${state.readerPaperMode ? 'border-black/10' : 'border-white/10'}">
        <div class="flex items-center gap-1.5 overflow-x-auto no-scrollbar">${chapBtnsHtml}</div>

        <div class="flex flex-wrap items-center gap-2 text-xs">
          <button type="button" id="btnReadingMode" class="px-3 py-1 rounded-full bg-white/10">${LibraryImmersion.mode === 'source' ? '原文 · 切换解说' : '解说 · 切换原文'}</button>
          <button type="button" id="btnToggleReaderNotes" class="px-3 py-1 rounded-full ${state.readerPaperMode ? 'bg-black/[0.07]' : 'bg-white/[0.08]'}">
            阅读提示：${state.showAnnotations ? '开' : '关'}
          </button>
          <button type="button" id="btnTogglePaperMode" class="px-3 py-1 rounded-full ${state.readerPaperMode ? 'bg-[#1f1d1a] text-white' : 'bg-white/[0.08]'}">
            ${state.readerPaperMode ? '切回深色夜景' : '护眼纸张模式'}
          </button>
          <div class="flex items-center rounded-full overflow-hidden ${state.readerPaperMode ? 'bg-black/[0.07]' : 'bg-white/[0.08]'}">
            <button type="button" data-rfont="sm" class="px-2.5 py-1 ${state.readerFontSize === 'sm' ? 'font-bold underline' : 'opacity-70'}">小</button>
            <button type="button" data-rfont="base" class="px-2.5 py-1 ${state.readerFontSize === 'base' ? 'font-bold underline' : 'opacity-70'}">中</button>
            <button type="button" data-rfont="lg" class="px-2.5 py-1 ${state.readerFontSize === 'lg' ? 'font-bold underline' : 'opacity-70'}">大</button>
          </div>
        </div>
      </div>

      <!-- 章节标题 -->
      <div class="mb-7">
        <h2 class="font-editorial text-2xl sm:text-3xl font-bold mb-1.5">${escapeXml(chap.title)}</h2>
        <p class="text-xs ${state.readerPaperMode ? 'text-black/55' : 'text-white/55'}">${escapeXml(chap.note || '')}</p>
      </div>

      <!-- 正文段落与穿插的物证/人物按钮 -->
      <div class="space-y-7 mb-10 select-text">${paragraphsHtml}</div>

      <!-- 底部翻章栏 -->
      <div class="pt-5 border-t flex flex-wrap items-center justify-between gap-3 text-xs sm:text-sm ${state.readerPaperMode ? 'border-black/10' : 'border-white/10'}">
        <button type="button" id="btnPrevChap" ${bus.chapterIdx === 0 ? 'disabled' : ''} class="px-5 py-2.5 rounded-full transition disabled:opacity-35 ${state.readerPaperMode ? 'bg-black/[0.08]' : 'bg-white/10 hover:bg-white/20'}">
          ← 上一${unit}
        </button>

        <span class="text-xs opacity-60">第 ${bus.chapterIdx + 1} / ${chapters.length} ${unit} · 当前已解锁至「${stageWord(bus.activeAct)}」</span>

        <button type="button" id="btnNextChap" ${bus.chapterIdx >= chapters.length - 1 ? 'disabled' : ''} class="px-5 py-2.5 rounded-full font-semibold transition disabled:opacity-35 ${state.readerPaperMode ? 'bg-[#1f1d1a] text-white' : 'bg-white text-slate-950 hover:opacity-90'}">
          ${bus.chapterIdx >= chapters.length - 1 ? '已读到末尾' : '下一' + unit + ' →'}
        </button>
      </div>
    `;

    sheet.querySelectorAll('[data-read-chap]').forEach(btn => {
      btn.addEventListener('click', () => {
        setReaderChapter(Number(btn.getAttribute('data-read-chap')));
        renderReaderStage();
        window.scrollTo({ top: 0, behavior: 'smooth' });
      });
    });

    sheet.querySelectorAll('[data-inline-tr]').forEach(btn => {
      btn.addEventListener('click', () => {
        const [pIdx, tIdx] = btn.getAttribute('data-inline-tr').split('-').map(Number);
        const tr = chap.paragraphs[pIdx] && chap.paragraphs[pIdx].triggers && chap.paragraphs[pIdx].triggers[tIdx];
        if (!tr) return;
        if (tr.type === 'exhibit') {
          openExhibitByCharAndCode(tr.charId, tr.code);
        } else if (tr.type === 'cinema') {
          currentCharId = tr.charId;
          openAiCinemaSuite();
        } else {
          switchMainTab('dossier', { charId: tr.charId, cameFromReader: true });
        }
      });
    });

    sheet.querySelector('#btnToggleReaderNotes').addEventListener('click', () => {
      state.showAnnotations = !state.showAnnotations;
      renderReaderStage();
    });
    sheet.querySelector('#btnReadingMode').addEventListener('click', () => {
      const next = LibraryImmersion.mode === 'source' ? 'recap' : 'source';
      const list = next === 'source' ? live.sourceChapters : live.recapChapters;
      if (!list.length) { showToast(next === 'source' ? '这本书没有原文' : '解说尚未生成'); return; }
      LibraryImmersion.mode = next;
      book.chapters = list;
      const reading = LibraryImmersion.reading || {};
      bus.chapterIdx = Math.max(0, Math.min(list.length - 1, (next === 'source' ? reading.originalChapter : reading.lastChunk) - 1 || 0));
      bus.activeAct = Math.max(bus.activeAct || 1, list[bus.chapterIdx].actLevel || 1);
      renderReaderStage();
    });
    sheet.querySelector('#btnTogglePaperMode').addEventListener('click', () => {
      state.readerPaperMode = !state.readerPaperMode;
      renderReaderStage();
    });
    sheet.querySelectorAll('[data-rfont]').forEach(btn => {
      btn.addEventListener('click', () => {
        state.readerFontSize = btn.getAttribute('data-rfont');
        API.put('/api/config', {section:'ui',data:{fontSize:{sm:'小',base:'中',lg:'大'}[state.readerFontSize]}});
        renderReaderStage();
      });
    });
    sheet.querySelector('#btnPrevChap').addEventListener('click', () => {
      if (bus.chapterIdx > 0) {
        setReaderChapter(bus.chapterIdx - 1);
        renderReaderStage();
        window.scrollTo({ top: 0, behavior: 'smooth' });
      }
    });
    sheet.querySelector('#btnNextChap').addEventListener('click', () => {
      if (bus.chapterIdx < chapters.length - 1) {
        setReaderChapter(bus.chapterIdx + 1);
        renderReaderStage();
        window.scrollTo({ top: 0, behavior: 'smooth' });
      }
    });

    mount.appendChild(sheet);
    if (window.lucide) window.lucide.createIcons();
  }

  // ==================== 板块 4：关键物证汇总页 ====================
  function renderExhibitsStage() {
    const book = getActiveBook();
    const dBook = getDossierBook(state.activeBookKey);
    const act = getActiveAct();
    const mount = document.getElementById('exhibitsStageMount');
    mount.replaceChildren();

    const allItems = [];
    (dBook.characters || []).forEach(ch => {
      (getImmersionMeta(ch).exhibits || []).forEach(ex => {
        allItems.push({ charId: ch.id, ex });
      });
    });

    const filtered = allItems.filter(item => {
      const locked = item.ex.unlockAct > act && !tempUnlockedSpoilers.has(`${item.charId}-ex-${item.ex.code}`);
      if (state.exhibitFilter === 'unlocked') return !locked;
      if (state.exhibitFilter === 'locked') return locked;
      return true;
    });

    const filterPills = [
      { k: 'all', label: `全部物证 (${allItems.length})` },
      { k: 'unlocked', label: '当前已解锁' },
      { k: 'locked', label: '后续章节解锁' }
    ].map(f => `
      <button type="button" data-ex-filter="${f.k}" class="px-4 py-1.5 rounded-full text-xs font-medium transition ${
        state.exhibitFilter === f.k ? 'bg-white text-slate-950 font-semibold' : 'bg-white/[0.06] text-white/70 hover:text-white'
      }">${f.label}</button>
    `).join('');

    const cardsHtml = filtered.map((item, idx) => {
      const locked = item.ex.unlockAct > act && !tempUnlockedSpoilers.has(`${item.charId}-ex-${item.ex.code}`);
      return `
        <button type="button" data-ex-card="${idx}" class="group text-left p-5 rounded-2xl luxe-surface hover:border-white/30 transition flex items-start justify-between gap-4">
          <div class="min-w-0 space-y-1.5">
            <div class="flex flex-wrap items-center gap-2 text-xs text-white/55">
              <span class="text-[var(--theme-tint)] font-medium">相关人物：${escapeXml(item.charId)}</span>
              <span>·</span>
              <span>${escapeXml(item.ex.chapter)}</span>
            </div>
            <h3 class="font-serif text-base font-bold text-white group-hover:text-[var(--theme-tint)] transition">${escapeXml(item.ex.title)}</h3>
            <p class="text-xs text-white/55">
              ${escapeXml(item.ex.type)} ${locked ? ` · 读到「${stageWord(item.ex.unlockAct)}」章节后解锁` : ' · 点击打开查看原件'}
            </p>
          </div>
          <span class="w-9 h-9 rounded-full bg-white/[0.07] group-hover:bg-white group-hover:text-slate-950 flex items-center justify-center shrink-0 transition">
            <i data-lucide="${locked ? 'lock' : 'file-text'}" class="w-4 h-4"></i>
          </span>
        </button>
      `;
    }).join('');

    const wrap = document.createElement('div');
    wrap.className = 'space-y-6 animate-panel';
    wrap.innerHTML = `
      <div class="flex flex-col sm:flex-row sm:items-end justify-between gap-4 border-b border-white/10 pb-5">
        <div>
          <div class="text-xs text-[var(--theme-tint)] font-medium mb-1">《${escapeXml(book.title)}》故事线索原件汇总</div>
          <h1 class="font-serif text-2xl sm:text-3xl font-bold text-white">书内关键物证与信件账单</h1>
        </div>
        <div class="flex flex-wrap gap-2">${filterPills}</div>
      </div>
      <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        ${cardsHtml || '<div class="col-span-3 py-12 text-center text-white/50 text-sm">当前筛选下没有物证</div>'}
      </div>
    `;

    wrap.querySelectorAll('[data-ex-filter]').forEach(btn => {
      btn.addEventListener('click', () => {
        state.exhibitFilter = btn.getAttribute('data-ex-filter');
        renderExhibitsStage();
      });
    });

    wrap.querySelectorAll('[data-ex-card]').forEach(btn => {
      btn.addEventListener('click', () => {
        archiveContextList = filtered;
        activeExhibitIndex = Number(btn.getAttribute('data-ex-card'));
        document.getElementById('modal-archive-viewer').classList.remove('hidden');
        renderArchiveModal();
      });
    });

    mount.appendChild(wrap);
    if (window.lucide) window.lucide.createIcons();
  }

  // ==================== 板块 3：登场人物主页与穿搭随身包拆解 ====================
  function getCharExtra(ch) {
    if (!ch) return {dialogues:[]};
    if (EXTRA_CHAR_DATA[ch.id]) return EXTRA_CHAR_DATA[ch.id];
    return {
      dialogues: [
        { ctx: '代表台词', line: ch.quote, subtext: `${ch.id}一贯的行事态度。`, voiceRate: 0.92, pitch: 0.95 },
        { ctx: '私下独白', line: `“走到这一步，没人能替我做决定。”`, subtext: ch.drive || ch.core, voiceRate: 0.90, pitch: 0.93 }
      ]
    };
  }

  function ensureCharComfySlots(ch) {
    if (Array.isArray(ch._comfySlots) && ch._comfySlots.length === 6) return ch._comfySlots;
    const slug = CHAR_SLUGS[ch.id] || ('custom_' + ch.id);
    const hasPreset = Boolean(CHAR_SLUGS[ch.id]);
    const dm = MASTER_DECON_SHEETS[ch.id] || {
      garmentNotes: [ch.role, '贴身衣物与鞋袜搭配'],
      exprNotes: ['① 平时神态 ｜ ② 害羞脸红', '③ 认真专注 ｜ ④ 私下疲惫'],
      textureNotes: ['面料细节：衣服材质与随身物品局部放大'],
      bagNotes: [`包里常备：${(ch.items || ['随身物品']).join('、')}`, '私下藏起来的小物件']
    };
    const vs = ch.visualSpec || {};

    const fallbackSvg = (lbl) => 'data:image/svg+xml;utf8,' + encodeURIComponent(
      `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 320"><rect x="16" y="16" width="368" height="288" rx="14" fill="rgba(255,255,255,0.4)" stroke="#8C6239" stroke-dasharray="6 5"/><text x="200" y="162" text-anchor="middle" fill="#3A2F25" font-size="18" font-family="serif">${escapeXml(lbl)}</text></svg>`
    );

    ch._comfySlots = [
      {
        slotKey: 'slot01_anchor', code: '人物全身图', shortName: '人物全身图', title: '全身穿搭整体效果',
        storyDetail: `${vs.faceHair || ch.role}。展示人物日常站姿、身高比例与整体穿衣风格。`,
        defaultSrc: hasPreset ? `./assets/slots/${slug}_slot01_anchor.webp` : fallbackSvg(`${ch.id} 全身图`),
        box: { left: 36.2, top: 6.2, width: 27.6, height: 86.5 },
        dx: 0, dy: 0, scale: 100, blend: 'normal',
        sectionHeader: null, notePos: null, note: '', arrowTo: null
      },
      {
        slotKey: 'slot02_garment', code: '外套与内搭', shortName: '外套与内搭', title: '外层服装与内搭单品',
        storyDetail: `${dm.garmentNotes[0] || ''}。对比人物在外面见人时的正式外套，以及回到室内脱掉外套后的穿法。`,
        defaultSrc: hasPreset ? `./assets/slots/${slug}_slot02_garment.webp` : fallbackSvg('外套与内搭'),
        box: { left: 2.6, top: 6.6, width: 29.5, height: 34.5 },
        dx: 0, dy: 0, scale: 100, blend: 'normal',
        sectionHeader: { text: '外套与内搭', left: 3.0, top: 2.0 },
        notePos: { left: 2.8, top: 41.6, width: 30.2 },
        note: dm.garmentNotes[0] || '',
        arrowTo: { x: 47.0, y: 28.5, bend: -26 },
        camOrigin: '18% 26%'
      },
      {
        slotKey: 'slot03_intimate', code: '贴身衣物', shortName: '贴身衣物', title: '贴身衣物与鞋袜细节',
        storyDetail: `${dm.garmentNotes[1] || ''}。从贴身衣物的舒适度与款式，侧面体现人物私下的生活习惯。`,
        defaultSrc: hasPreset ? `./assets/slots/${slug}_slot03_intimate.webp` : fallbackSvg('贴身衣物细节'),
        box: { left: 3.0, top: 52.8, width: 28.5, height: 33.2 },
        dx: 0, dy: 0, scale: 100, blend: 'normal',
        sectionHeader: null,
        notePos: { left: 2.8, top: 86.6, width: 30.2 },
        note: dm.garmentNotes[1] || '',
        arrowTo: { x: 47.8, y: 61.5, bend: 28 },
        camOrigin: '18% 72%'
      },
      {
        slotKey: 'slot04_expressions', code: '常用表情', shortName: '常用表情', title: '四种不同情绪下的表情变化',
        storyDetail: `${dm.exprNotes.join(' ； ')}。包含平时防备、害羞脸红、认真做事以及独处疲惫时的神态反差。`,
        defaultSrc: hasPreset ? `./assets/slots/${slug}_slot04_expressions.webp` : fallbackSvg('四种常见表情'),
        box: { left: 67.2, top: 5.6, width: 29.8, height: 21.0 },
        dx: 0, dy: 0, scale: 100, blend: 'normal',
        sectionHeader: { text: '常见表情', left: 67.5, top: 1.8 },
        notePos: { left: 67.2, top: 27.0, width: 30.5 },
        note: dm.exprNotes.join(' ｜ '),
        arrowTo: { x: 54.0, y: 16.0, bend: -22 },
        camOrigin: '82% 18%'
      },
      {
        slotKey: 'slot05_materials', code: '面料细节', shortName: '面料细节', title: '衣服面料与随身器物放大图',
        storyDetail: `${dm.textureNotes[0] || ''}。近距离展示衣服布料纹理、刺绣走线或随身老物件的磨损痕迹。`,
        defaultSrc: hasPreset ? `./assets/slots/${slug}_slot05_materials.webp` : fallbackSvg('面料细节放大'),
        box: { left: 67.8, top: 39.4, width: 28.5, height: 16.4 },
        dx: 0, dy: 0, scale: 100, blend: 'normal',
        sectionHeader: { text: '面料放大', left: 67.5, top: 35.2 },
        notePos: { left: 67.2, top: 56.2, width: 30.5 },
        note: dm.textureNotes[0] || '',
        arrowTo: { x: 55.2, y: 44.5, bend: 18 },
        camOrigin: '82% 48%'
      },
      {
        slotKey: 'slot06_bag_props', code: '包里有什么', shortName: '包里有什么', title: '随身包里的日常用品与私藏小物',
        storyDetail: `${dm.bagNotes.join(' ； ')}。把平时背的包打开，看看里面装的工作用品和藏着不让人看见的私人小物。`,
        defaultSrc: hasPreset ? `./assets/slots/${slug}_slot06_bag_props.webp` : fallbackSvg('包里装的物品'),
        box: { left: 66.8, top: 67.2, width: 30.4, height: 22.6 },
        dx: 0, dy: 0, scale: 100, blend: 'normal',
        sectionHeader: { text: '随身包里装的东西', left: 67.5, top: 63.0 },
        notePos: { left: 66.8, top: 90.2, width: 30.8 },
        note: dm.bagNotes.join(' ｜ '),
        arrowTo: { x: 56.2, y: 66.5, bend: 26 },
        camOrigin: '82% 80%'
      }
    ];
    // 迁移保留：优先用后端给的 slotImages（ComfyUI 生成的图），
    // 其次才是本地预设 slug 图，都没有才显示「尚未配图」。
    // 旧版就是这个优先级，v2 复制时丢了这层，导致加工中心生成的图不显示。
    ch._comfySlots.forEach(slot => {
      const asset = ch.slotImages?.[slot.slotKey];
      if (asset) {
        slot.defaultSrc = asset;
      } else if (!hasPreset) {
        slot.note = '尚未配图';
        slot.storyDetail = '这本书还没有对应的角色图片，可在加工中心生成。';
      }
    });
    return ch._comfySlots;
  }

  function renderHeroBillboard(ch, animateTransition) {
    const book = getActiveBook();
    const dBook = getDossierBook(state.activeBookKey);
    const bus = ensureBookBus(state.activeBookKey);

    const retBtn = document.getElementById('btn-return-reading');
    if (state.cameFromReader) {
      retBtn.classList.remove('hidden');
      retBtn.classList.add('inline-flex');
      document.getElementById('return-reading-label').textContent = `回到刚才读的第 ${bus.chapterIdx + 1} ${LibraryImmersion.mode === 'source' ? '章' : '片'}`;
    } else {
      retBtn.classList.add('hidden');
      retBtn.classList.remove('inline-flex');
    }

    const wTheme = WORLD_THEMES[state.activeBookKey] || {};
    const bgTarget = wTheme.customBg || resolveAsset(wTheme.bgSrc || book.image);
    const bgA = document.getElementById('hero-world-bg-a');
    const bgB = document.getElementById('hero-world-bg-b');
    if (bgTarget !== lastBgUrl) {
      lastBgUrl = bgTarget;
      if (activeBgBuf === 'a') {
        bgB.src = bgTarget; bgB.classList.replace('opacity-0', 'opacity-100'); bgA.classList.replace('opacity-100', 'opacity-0'); activeBgBuf = 'b';
      } else {
        bgA.src = bgTarget; bgA.classList.replace('opacity-0', 'opacity-100'); bgB.classList.replace('opacity-100', 'opacity-0'); activeBgBuf = 'a';
      }
    }

    const accent = ch.color || '#C83E37';
    document.documentElement.style.setProperty('--char-accent', accent);
    document.getElementById('hero-ambient-glow').style.background =
      `radial-gradient(circle at 72% 40%, ${accent}48 0%, ${accent}14 38%, transparent 70%)`;

    const keyartEl = document.getElementById('billboard-keyart');
    const portraitSrc = getEffectiveGallery(ch)[0].src;
    if (animateTransition && keyartEl.src && keyartEl.src !== portraitSrc) {
      keyartEl.classList.add('switching-out');
      setTimeout(() => { keyartEl.src = portraitSrc; keyartEl.classList.remove('switching-out'); }, 200);
    } else {
      keyartEl.src = portraitSrc;
    }

    document.getElementById('book-name').textContent = `《${book.title}》`;
    document.getElementById('hero-faction').textContent = ch.faction || '';
    document.getElementById('hero-tier-tag').textContent = ch.tierLabel || '主要人物';
    document.getElementById('hero-name').textContent = ch.id;
    document.getElementById('dossier-status').textContent = ch.dossierStatus === 'pending'
      ? '档案待生成 · 当前显示关系资料'
      : ch.dossierStatus === 'partial' ? '档案待补充'
      : ch.dossierLayer === 'L0' ? '基础档案' : ch.dossierLayer === 'L1' ? '深度档案' : '';
    const analysis = live.analysisStatus || {};
    const coverage = [analysis.graph, analysis.dossier].find(row => row && ['partial', 'stale'].includes(row.state));
    document.getElementById('dossier-coverage').textContent = coverage ? coverage.detail : '';
    document.getElementById('persona-surface-label').textContent = ch.surfaceSource === 'graph'
      ? '关系资料摘要（独立档案待补充）' : '表面给人的印象';
    document.getElementById('btn-open-archive-hero').hidden = !(getImmersionMeta(ch).exhibits || []).length;
    document.getElementById('hero-role').textContent = ch.role || '';
    document.getElementById('hero-quote').textContent = ch.quote || '';

    if (animateTransition) {
      const grp = document.getElementById('billboard-copy-group');
      grp.querySelectorAll('.stagger-1, .stagger-2, .stagger-3, .stagger-4').forEach(el => {
        el.style.animation = 'none'; void el.offsetWidth; el.style.animation = '';
      });
    }

    const factions = ['ALL', ...Array.from(new Set((dBook.characters || []).map(c => c.faction)))];
    const fChips = document.getElementById('faction-chips');
    fChips.replaceChildren();
    factions.forEach(fac => {
      const b = document.createElement('button');
      b.type = 'button';
      const act = currentFactionFilter === fac;
      b.className = act
        ? 'px-2.5 py-0.5 rounded-full text-xs bg-white text-slate-950 font-semibold transition'
        : 'px-2.5 py-0.5 rounded-full text-xs text-white/60 hover:text-white bg-white/[0.06] transition';
      b.textContent = fac === 'ALL' ? '全部人物' : fac;
      b.addEventListener('click', () => { currentFactionFilter = fac; renderCastRail(); });
      fChips.appendChild(b);
    });

    renderCastRail();
  }

  function renderCastRail() {
    const dBook = getDossierBook(state.activeBookKey);
    const q = charSearchQuery.trim().toLowerCase();
    const filtered = (dBook.characters || []).filter(c => {
      if (currentFactionFilter !== 'ALL' && c.faction !== currentFactionFilter) return false;
      if (!q) return true;
      return [c.id, c.faction, c.tierLabel, c.role, ...(c.aliases || []), ...(c.items || [])].join(' ').toLowerCase().includes(q);
    });

    const rail = document.getElementById('roster-list');
    rail.replaceChildren();
    filtered.forEach((c, idx) => {
      const active = c.id === currentCharId;
      const thumb = getEffectiveGallery(c)[0].src;
      const card = document.createElement('button');
      card.type = 'button';
      card.className = 'cast-rail-card text-left group ' + (active ? 'cast-active' : '');
      card.innerHTML = `
        <img src="${thumb}" alt="${escapeXml(c.id)}" class="absolute inset-0 w-full h-full object-cover transition-transform duration-500 group-hover:scale-105" style="object-position: center 22%;" />
        <div class="absolute inset-0 bg-gradient-to-t from-black/90 via-black/30 to-transparent"></div>
        ${active ? `
          <div class="absolute inset-x-0 bottom-0 p-3 flex items-end justify-between gap-2">
            <div class="min-w-0">
              <div class="text-[10px] text-[var(--theme-tint)] font-medium">人物 0${idx + 1}</div>
              <div class="font-serif text-sm font-bold text-white truncate">${escapeXml(c.id)}</div>
              <div class="text-[11px] text-white/70 truncate">${c.dossierStatus === 'pending' ? '档案待生成' : escapeXml(c.tierLabel)}</div>
            </div>
            <span class="w-6 h-6 rounded-full bg-white text-slate-950 flex items-center justify-center shrink-0 text-[10px] font-bold">▶</span>
          </div>
        ` : `
          <div class="absolute inset-x-0 bottom-0 p-2 text-center">
            <div class="font-serif text-xs font-semibold text-white/90 truncate">${escapeXml(c.id)}</div>
            ${c.dossierStatus === 'pending' ? '<div class="text-[10px] text-amber-200">档案待生成</div>' : ''}
          </div>
        `}
      `;
      card.addEventListener('click', () => {
        if (currentCharId === c.id) return;
        switchToCharacter(c.id);
      });
      rail.appendChild(card);
    });
  }

  function switchToCharacter(charId) {
    currentCharId = charId;
    const ch = getCurrentChar();
    const act = getActiveAct();
    const vLen = (ch.visualSpec && Array.isArray(ch.visualSpec.variants)) ? ch.visualSpec.variants.length : 1;
    currentVariantIndex = Math.min(act - 1, Math.max(0, vLen - 1));
    cameraFocusSlot = 'all';
    if ('speechSynthesis' in window) window.speechSynthesis.cancel();
    renderDossierAll(true);
    if (UnifiedAudio.isCharPlaying()) UnifiedAudio.playCharScore(ch);
  }

  function computeSlotRectPct(slot) {
    return {
      left: slot.box.left + (slot.dx || 0),
      top: slot.box.top + (slot.dy || 0),
      width: slot.box.width,
      height: slot.box.height
    };
  }

  function computeArrowGeometry(slot, anchorSlot) {
    if (!slot.arrowTo) return null;
    const r = computeSlotRectPct(slot);
    const aRect = computeSlotRectPct(anchorSlot);
    const adx = aRect.left - anchorSlot.box.left;
    const ady = aRect.top - anchorSlot.box.top;
    const isLeft = (r.left + r.width / 2) < 50;
    const sx = (isLeft ? (r.left + r.width + 0.6) : (r.left - 0.6)) * 12;
    const sy = (r.top + r.height * 0.48) * 9;
    const tx = (slot.arrowTo.x + adx) * 12;
    const ty = (slot.arrowTo.y + ady) * 9;
    const mx = (sx + tx) / 2;
    const my = (sy + ty) / 2 + (slot.arrowTo.bend || 0);
    return {
      sx, sy,
      c1x: sx + (mx - sx) * 0.65, c1y: sy + (my - sy) * 0.85,
      c2x: tx + (mx - tx) * 0.55, c2y: ty + (my - ty) * 0.55,
      tx, ty
    };
  }

  function applyCameraDollyFocus(ch) {
    const slots = ensureCharComfySlots(ch);
    const stageEl = document.getElementById('compositor-stage');
    const hudEl = document.getElementById('focus-detail-hud');

    document.querySelectorAll('.cam-pill').forEach(btn => {
      const act = String(btn.dataset.focus) === String(cameraFocusSlot);
      btn.className = act
        ? 'cam-pill px-3.5 py-1.5 rounded-full bg-white text-slate-950 font-semibold shadow transition'
        : 'cam-pill px-3 py-1.5 rounded-full text-white/75 hover:text-white transition';
    });

    stageEl.querySelectorAll('.comp-slot-node').forEach(node => {
      const idx = parseInt(node.dataset.slotIdx || '0', 10);
      node.classList.toggle('camera-target-slot', idx === cameraFocusSlot || idx === 0);
    });

    if (cameraFocusSlot === 'all') {
      stageEl.classList.remove('camera-zoomed');
      stageEl.style.transformOrigin = '50% 50%';
      stageEl.style.transform = 'scale(1) translate3d(0,0,0)';
      hudEl.classList.add('hidden');
    } else {
      const slot = slots[cameraFocusSlot];
      if (!slot) return;
      selectedSlotIndex = cameraFocusSlot;
      stageEl.classList.add('camera-zoomed');
      stageEl.style.transformOrigin = slot.camOrigin || '50% 50%';
      stageEl.style.transform = 'scale(1.68)';

      const isLeftSlot = slot.box.left < 40;
      hudEl.style.left = isLeftSlot ? 'auto' : '1.5rem';
      hudEl.style.right = isLeftSlot ? '1.5rem' : 'auto';

      document.getElementById('hud-slot-tag').textContent = slot.code;
      document.getElementById('hud-slot-title').textContent = slot.title;
      document.getElementById('hud-slot-desc').textContent = slot.storyDetail || slot.note;
      hudEl.classList.remove('hidden');
      renderStudioDrawer(ch);
    }
  }

  function renderConceptTheater(ch) {
    const slots = ensureCharComfySlots(ch);
    const stageEl = document.getElementById('compositor-stage');
    stageEl.classList.toggle('wireframe-active', wireframeMode);

    // 一张穿搭图都没有时，别让用户对着虚线框猜：直接给去加工中心的入口
    const emptyHint = document.getElementById('slot-empty-hint');
    if (emptyHint) {
      const generated = Object.keys(ch.slotImages || {}).length;
      emptyHint.hidden = generated > 0;
      const link = emptyHint.querySelector('a');
      if (link) link.href = '/process.html?book=' + encodeURIComponent(getActiveBook().id || '');
    }

    document.getElementById('parchment-top-stamp').textContent = `${ch.id} · 穿搭细节与随身包一览`;
    document.getElementById('parchment-seal-mark').textContent = `${ch.id}设定`;

    const slotsLayer = document.getElementById('compositor-slots-layer');
    slotsLayer.replaceChildren();

    [1, 2, 3, 4, 5, 0].forEach(idx => {
      const slot = slots[idx];
      const rect = computeSlotRectPct(slot);
      const node = document.createElement('div');
      node.className = 'comp-slot-node';
      node.style.left = `${rect.left}%`;
      node.style.top = `${rect.top}%`;
      node.style.width = `${rect.width}%`;
      node.style.height = `${rect.height}%`;
      node.style.zIndex = idx === 0 ? '16' : '14';
      node.dataset.slotIdx = String(idx);

      const img = document.createElement('img');
      img.src = slot.customSrc || resolveAsset(slot.defaultSrc);
      img.alt = slot.title;
      img.draggable = false;
      img.className = 'w-full h-full object-contain pointer-events-none';
      img.style.transform = `scale(${(slot.scale || 100) / 100})`;
      img.style.mixBlendMode = slot.blend === 'multiply' ? 'multiply' : 'normal';
      node.appendChild(img);

      node.addEventListener('click', (e) => {
        e.stopPropagation();
        if (wireframeMode) {
          selectedSlotIndex = idx;
          renderStudioDrawer(ch);
          return;
        }
        cameraFocusSlot = (idx === 0 || cameraFocusSlot === idx) ? 'all' : idx;
        applyCameraDollyFocus(ch);
      });

      node.addEventListener('mousedown', (e) => {
        if (!wireframeMode || e.button !== 0) return;
        e.preventDefault();
        selectedSlotIndex = idx;
        const bounds = stageEl.getBoundingClientRect();
        const sx = e.clientX, sy = e.clientY;
        const odx = slot.dx || 0, ody = slot.dy || 0;
        function onMove(ev) {
          slot.dx = Math.max(-25, Math.min(25, Math.round((odx + ((ev.clientX - sx) / bounds.width) * 100) * 10) / 10));
          slot.dy = Math.max(-25, Math.min(25, Math.round((ody + ((ev.clientY - sy) / bounds.height) * 100) * 10) / 10));
          node.style.left = `${slot.box.left + slot.dx}%`;
          node.style.top = `${slot.box.top + slot.dy}%`;
          renderArrowsAndNotes(ch);
        }
        function onUp() {
          window.removeEventListener('mousemove', onMove);
          window.removeEventListener('mouseup', onUp);
          refreshOffscreenComposite(ch);
        }
        window.addEventListener('mousemove', onMove);
        window.addEventListener('mouseup', onUp);
      });

      slotsLayer.appendChild(node);
    });

    stageEl.onclick = () => {
      if (cameraFocusSlot !== 'all') {
        cameraFocusSlot = 'all';
        applyCameraDollyFocus(ch);
      }
    };

    renderArrowsAndNotes(ch);
    applyCameraDollyFocus(ch);
    refreshTorchLayer(ch);
    refreshOffscreenComposite(ch);

    const vs = ch.visualSpec || {};
    const palEl = document.getElementById('palette-swatches');
    palEl.replaceChildren();
    (vs.palette || []).forEach(sw => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-white/[0.05] hover:bg-white/[0.12] border border-white/10 transition';
      b.innerHTML = `<span class="w-2.5 h-2.5 rounded-full border border-white/25" style="background:${escapeXml(sw.hex)}"></span><span class="text-xs text-white/85">${escapeXml(sw.name)}</span>`;
      b.addEventListener('click', () => copyTextSafe(sw.hex, `已复制颜色 ${sw.name} (${sw.hex})`));
      palEl.appendChild(b);
    });

    const variants = (vs.variants && vs.variants.length) ? vs.variants : [{ code: '前期穿搭 · 日常装扮', stage: '初登场时期', outerwear: ch.role, innerwear: '日常内搭' }];
    if (currentVariantIndex >= variants.length) currentVariantIndex = 0;
    const vTabs = document.getElementById('variant-tabs');
    vTabs.replaceChildren();
    const humanStageNames = ['前期穿搭', '中期穿搭', '后期穿搭'];
    variants.forEach((v, i) => {
      const tb = document.createElement('button');
      tb.type = 'button';
      tb.className = i === currentVariantIndex
        ? 'px-3 py-1 rounded-full bg-white text-slate-950 font-semibold text-xs transition'
        : 'px-3 py-1 rounded-full bg-white/[0.06] text-white/65 hover:text-white text-xs transition';
      tb.textContent = humanStageNames[i] || `造型 ${i + 1}`;
      tb.addEventListener('click', () => {
        currentVariantIndex = i;
        renderConceptTheater(ch);
      });
      vTabs.appendChild(tb);
    });
    const curV = variants[currentVariantIndex];
    document.getElementById('variant-detail-panel').innerHTML = `
      <div class="flex flex-wrap items-center justify-between gap-2 mb-1">
        <span class="font-semibold text-white">${escapeXml(humanizeActText(curV.code))}</span>
        <span class="text-xs text-[var(--theme-tint)]">${escapeXml(curV.stage || '')}</span>
      </div>
      <div class="text-white/75 leading-relaxed">外衣：${escapeXml(curV.outerwear || '')} ｜ 内搭：${escapeXml(curV.innerwear || '')}</div>
    `;
  }

  function renderArrowsAndNotes(ch) {
    const slots = ensureCharComfySlots(ch);
    const svgEl = document.getElementById('compositor-arrows-svg');
    const labelsEl = document.getElementById('compositor-labels-layer');
    svgEl.replaceChildren();
    labelsEl.replaceChildren();

    const anchor = slots[0];
    const ns = 'http://www.w3.org/2000/svg';

    slots.forEach(slot => {
      const g = computeArrowGeometry(slot, anchor);
      if (g) {
        const group = document.createElementNS(ns, 'g');
        const p1 = document.createElementNS(ns, 'path');
        p1.setAttribute('d', `M ${g.sx.toFixed(1)} ${g.sy.toFixed(1)} C ${g.c1x.toFixed(1)} ${g.c1y.toFixed(1)}, ${g.c2x.toFixed(1)} ${g.c2y.toFixed(1)}, ${g.tx.toFixed(1)} ${g.ty.toFixed(1)}`);
        p1.setAttribute('fill', 'none');
        p1.setAttribute('stroke', '#3A2F25');
        p1.setAttribute('stroke-width', '1.85');
        p1.setAttribute('stroke-linecap', 'round');
        p1.setAttribute('class', 'ink-arrow-draw');
        group.appendChild(p1);

        const ang = Math.atan2(g.ty - g.c2y, g.tx - g.c2x);
        const hl = 11;
        const head = document.createElementNS(ns, 'path');
        head.setAttribute('d', `M ${(g.tx - hl * Math.cos(ang - 0.46)).toFixed(1)} ${(g.ty - hl * Math.sin(ang - 0.46)).toFixed(1)} L ${g.tx.toFixed(1)} ${g.ty.toFixed(1)} L ${(g.tx - hl * Math.cos(ang + 0.48)).toFixed(1)} ${(g.ty - hl * Math.sin(ang + 0.48)).toFixed(1)}`);
        head.setAttribute('fill', 'none');
        head.setAttribute('stroke', '#3A2F25');
        head.setAttribute('stroke-width', '1.85');
        head.setAttribute('stroke-linecap', 'round');
        group.appendChild(head);

        const dot = document.createElementNS(ns, 'circle');
        dot.setAttribute('cx', g.sx.toFixed(1));
        dot.setAttribute('cy', g.sy.toFixed(1));
        dot.setAttribute('r', '2.5');
        dot.setAttribute('fill', '#3A2F25');
        group.appendChild(dot);
        svgEl.appendChild(group);
      }

      if (slot.sectionHeader) {
        const hEl = document.createElement('div');
        hEl.className = 'parchment-sec-header font-serif text-[12px] sm:text-[14px]';
        hEl.style.left = `${slot.sectionHeader.left + (slot.dx || 0)}%`;
        hEl.style.top = `${slot.sectionHeader.top + (slot.dy || 0)}%`;
        hEl.textContent = slot.sectionHeader.text;
        labelsEl.appendChild(hEl);
      }
      if (slot.notePos && slot.note) {
        const nEl = document.createElement('div');
        nEl.className = 'parchment-slot-note font-hand text-[10px] sm:text-[11.5px] font-semibold';
        nEl.style.left = `${slot.notePos.left + (slot.dx || 0)}%`;
        nEl.style.top = `${slot.notePos.top + (slot.dy || 0)}%`;
        nEl.style.width = `${slot.notePos.width}%`;
        nEl.textContent = slot.note;
        labelsEl.appendChild(nEl);
      }
    });
  }

  function renderEpisodesAndProfile(ch) {
    const book = getActiveBook();
    const dBook = getDossierBook(state.activeBookKey);
    const np = ch.novelProfile || {};
    document.getElementById('novel-debut-badge').textContent = np.debut ? `首次出场：${np.debut}` : '';

    const shelfEl = document.getElementById('episodes-shelf');
    shelfEl.replaceChildren();
    const wTheme = WORLD_THEMES[state.activeBookKey] || {};
    const bgUrl = wTheme.customBg || resolveAsset(wTheme.bgSrc || book.image);
    const actImages = (book.actImages || []).map(resolveAsset);
    const portraitUrl = getEffectiveGallery(ch)[0].src;

    const stageLabels = ['前期经历', '中期转折', '后期结局'];
    const episodes = [
      ...(ch.arc || []).map((a, i) => ({
        epCode: stageLabels[i] || `阶段 ${i + 1}`,
        badge: a.mood || a.stage,
        title: `${a.stage} · ${a.title}`,
        desc: a.detail,
        objPos: `${25 + i * 25}% 30%`,
        bgSrc: actImages.length ? actImages[i % actImages.length] : ""
      })),
      ...((ch.moments || []).slice(0, 1).map(m => ({
        epCode: '高光片段',
        badge: m.tag,
        title: m.title,
        desc: m.desc,
        objPos: '50% 18%',
        usePortrait: true
      })))
    ];

    episodes.slice(0, 4).forEach(ep => {
      const card = document.createElement('article');
      card.className = 'group luxe-surface rounded-2xl overflow-hidden flex flex-col justify-between transition duration-300 hover:-translate-y-1 hover:border-white/25';
      card.innerHTML = `
        <div>
          <div class="relative aspect-[16/9] overflow-hidden bg-slate-950">
            <img src="${ep.usePortrait ? portraitUrl : (ep.bgSrc || bgUrl)}" alt="${escapeXml(ep.title)}" class="w-full h-full object-cover transition duration-700 group-hover:scale-105" style="object-position:${ep.objPos}; filter: brightness(0.75) contrast(1.08);" />
            <div class="absolute inset-0 bg-gradient-to-t from-[#0B0D14] via-transparent to-black/30"></div>
            <div class="absolute top-3 left-3 px-2.5 py-0.5 rounded-full bg-black/65 backdrop-blur-md text-[11px] text-white/90">${escapeXml(ep.epCode)}</div>
            <div class="absolute bottom-2.5 right-3 px-2 py-0.5 rounded-full bg-white/15 backdrop-blur-md text-[10px] text-white">${escapeXml(ep.badge)}</div>
          </div>
          <div class="p-4 space-y-1.5">
            <h3 class="font-serif text-sm font-bold text-white leading-snug">${escapeXml(ep.title)}</h3>
            <p class="text-xs text-white/65 leading-relaxed">${escapeXml(ep.desc)}</p>
          </div>
        </div>
      `;
      shelfEl.appendChild(card);
    });

    document.getElementById('persona-surface').textContent = ch.surface || '';
    document.getElementById('persona-core').textContent = ch.core || '';
    document.getElementById('persona-drive').textContent = ch.drive || '';
    document.getElementById('persona-flaw').textContent = ch.flaw || '';
    document.getElementById('persona-habit').textContent = ch.habit || '';
    document.getElementById('persona-bottomline').textContent = np.bottomLine || np.powerSystem || '';
    const basic = ch.dossierLayer === 'L0' || ch.dossierStatus === 'pending';
    for (const field of ['core', 'drive', 'flaw', 'habit', 'bottomline']) {
      document.getElementById('persona-' + field).parentElement.hidden = basic;
    }

    const cmpSel = document.getElementById('compare-select');
    cmpSel.replaceChildren();
    const o0 = document.createElement('option');
    o0.value = '';
    o0.textContent = '对比人物：无';
    cmpSel.appendChild(o0);
    (dBook.characters || []).filter(c => c.id !== ch.id).forEach(c => {
      const o = document.createElement('option');
      o.value = c.id;
      o.textContent = `和 ${c.id} 对比`;
      if (c.id === compareCharId) o.selected = true;
      cmpSel.appendChild(o);
    });
    renderRadar(ch, dBook.radarDims || ['洞察', '谋略', '手腕', '统御', '抗压']);

    const castGrid = document.getElementById('cast-bonds-grid');
    castGrid.replaceChildren();
    (ch.bonds || []).forEach(bond => {
      const targetChar = (dBook.characters || []).find(c => c.id === bond.target);
      const tThumb = targetChar ? getEffectiveGallery(targetChar)[0].src : portraitUrl;
      const card = document.createElement('button');
      card.type = 'button';
      card.className = 'group text-left p-3 rounded-2xl bg-white/[0.035] hover:bg-white/[0.08] border border-white/[0.08] hover:border-white/25 transition flex flex-col justify-between gap-3';
      const kindColors = {clan:'#78bdf2', ally:'#70d2b0', love:'#f3a4c5', rival:'#f29a86'};
      const kindColor = kindColors[bond.kind] || '#b4b9c8';
      card.style.borderColor = kindColor;
      card.innerHTML = `
        <div class="flex items-center gap-3">
          <img src="${tThumb}" alt="${escapeXml(bond.target)}" class="w-12 h-14 rounded-xl object-cover object-top shrink-0 border border-white/15" />
          <div class="min-w-0">
            <div class="font-serif text-sm font-bold text-white group-hover:text-[var(--theme-tint)] transition truncate">${escapeXml(bond.target)}</div>
            <div class="text-[11px] truncate mt-0.5" style="color:${kindColor}">${escapeXml(bond.rel)}</div>
          </div>
        </div>
        <p class="text-xs text-white/68 leading-relaxed line-clamp-3">${escapeXml(bond.note)}</p>
      `;
      if (targetChar) {
        card.addEventListener('click', () => {
          switchToCharacter(targetChar.id);
          window.scrollTo({ top: 0, behavior: 'smooth' });
        });
      }
      castGrid.appendChild(card);
    });

    document.getElementById('voice-spec-line').textContent = np.voice ? `声音特点：${np.voice}` : '';
    const extra = getCharExtra(ch);
    const dgGrid = document.getElementById('dialogue-lines-grid');
    dgGrid.replaceChildren();
    (extra.dialogues || []).forEach((dg, idx) => {
      const row = document.createElement('div');
      row.className = 'group p-3.5 rounded-2xl bg-white/[0.035] hover:bg-white/[0.07] border border-white/[0.07] transition flex items-start justify-between gap-3';
      row.innerHTML = `
        <div class="space-y-1 min-w-0">
          <div class="flex items-center gap-2">
            <span class="text-xs font-medium text-[var(--theme-tint)]">片段 ${idx + 1} · ${escapeXml(dg.ctx)}</span>
          </div>
          <p class="font-serif text-xs sm:text-sm text-white/92 leading-relaxed">${escapeXml(dg.line)}</p>
          <p class="text-[11px] text-white/50">真实想法：${escapeXml(dg.subtext || '')}</p>
        </div>
        <button type="button" class="play-track-btn shrink-0 w-9 h-9 rounded-full bg-white/10 group-hover:bg-white group-hover:text-slate-950 flex items-center justify-center transition" title="播放语音">
          <i data-lucide="play" class="w-3.5 h-3.5"></i>
        </button>
      `;
      row.querySelector('.play-track-btn').addEventListener('click', () => speakLine(ch, dg));
      dgGrid.appendChild(row);
    });
  }

  function speakLine(ch, dg) {
    if (!('speechSynthesis' in window)) {
      showToast('当前浏览器不支持语音朗读');
      return;
    }
    window.speechSynthesis.cancel();
    const utter = new SpeechSynthesisUtterance(String(dg.line).replace(/[“”"]/g, ''));
    utter.lang = 'zh-CN';
    utter.rate = dg.voiceRate || 0.92;
    utter.pitch = dg.pitch || 0.95;
    window.speechSynthesis.speak(utter);
    showToast(`正在朗读 ${ch.id} 的台词`);
  }

  function renderRadar(charObj, dims) {
    const svg = document.getElementById('radar-svg');
    svg.replaceChildren();
    document.getElementById('ability-score-panel').hidden = !Array.isArray(charObj.stats) || !charObj.stats.length;
    if (!Array.isArray(charObj.stats) || !charObj.stats.length) {
      const text = document.createElementNS('http://www.w3.org/2000/svg','text');
      text.setAttribute('x','140'); text.setAttribute('y','112'); text.setAttribute('text-anchor','middle');
      text.setAttribute('fill','rgba(255,255,255,.55)'); text.setAttribute('font-size','14');
      text.textContent = '暂无能力评分'; svg.appendChild(text); return;
    }
    const ns = 'http://www.w3.org/2000/svg';
    const cx = 140, cy = 112, R = 68;
    const el = (t, a) => {
      const n = document.createElementNS(ns, t);
      Object.entries(a).forEach(([k, v]) => n.setAttribute(k, String(v)));
      return n;
    };

    [0.33, 0.66, 1].forEach(lv => {
      const pts = dims.map((_, i) => {
        const a = -Math.PI / 2 + (i * 2 * Math.PI) / dims.length;
        return `${(cx + Math.cos(a) * R * lv).toFixed(1)},${(cy + Math.sin(a) * R * lv).toFixed(1)}`;
      }).join(' ');
      svg.appendChild(el('polygon', { points: pts, fill: 'none', stroke: 'rgba(255,255,255,0.12)', 'stroke-width': 0.9 }));
    });

    dims.forEach((d, i) => {
      const a = -Math.PI / 2 + (i * 2 * Math.PI) / dims.length;
      svg.appendChild(el('line', { x1: cx, y1: cy, x2: cx + Math.cos(a) * R, y2: cy + Math.sin(a) * R, stroke: 'rgba(255,255,255,0.1)', 'stroke-width': 0.8 }));
      const t = el('text', { x: cx + Math.cos(a) * (R + 24), y: cy + Math.sin(a) * (R + 18), fill: 'rgba(245,245,247,0.75)', 'font-size': '11', 'text-anchor': 'middle', 'dominant-baseline': 'central' });
      t.textContent = `${d} ${(charObj.stats && charObj.stats[i]) || 8}`;
      svg.appendChild(t);
    });

    const dBook = getDossierBook(state.activeBookKey);
    const cmp = compareCharId ? (dBook.characters || []).find(c => c.id === compareCharId) : null;
    if (cmp && cmp.id !== charObj.id) {
      const cPts = dims.map((_, i) => {
        const v = ((cmp.stats && cmp.stats[i]) || 7) / 10;
        const a = -Math.PI / 2 + (i * 2 * Math.PI) / dims.length;
        return `${(cx + Math.cos(a) * R * v).toFixed(1)},${(cy + Math.sin(a) * R * v).toFixed(1)}`;
      }).join(' ');
      svg.appendChild(el('polygon', { points: cPts, fill: 'rgba(255,255,255,0.08)', stroke: 'rgba(255,255,255,0.55)', 'stroke-width': 1.4, 'stroke-dasharray': '4 3' }));
    }

    const mPts = dims.map((_, i) => {
      const v = ((charObj.stats && charObj.stats[i]) || 8) / 10;
      const a = -Math.PI / 2 + (i * 2 * Math.PI) / dims.length;
      return `${(cx + Math.cos(a) * R * v).toFixed(1)},${(cy + Math.sin(a) * R * v).toFixed(1)}`;
    }).join(' ');
    svg.appendChild(el('polygon', { points: mPts, fill: 'rgba(122, 167, 255, 0.22)', stroke: 'var(--theme-tint)', 'stroke-width': 2 }));
  }

  function applyActMetamorphosis(ch) {
    const currentAct = getActiveAct();
    const imm = getImmersionMeta(ch);
    const actObj = imm.acts[currentAct - 1] || imm.acts[0];
    const dBook = getDossierBook(state.activeBookKey);

    const actBadge = document.getElementById('hero-act-badge');
    if (actBadge) actBadge.textContent = humanizeActText(actObj.label);
    const heroRole = document.getElementById('hero-role');
    if (heroRole && actObj.role) heroRole.textContent = actObj.role;
    const heroQuote = document.getElementById('hero-quote');
    if (heroQuote && actObj.quote) heroQuote.textContent = actObj.quote;
    const keyart = document.getElementById('billboard-keyart');
    if (keyart) keyart.style.filter = actObj.grade || '';

    if (actObj.stats && Array.isArray(actObj.stats)) {
      const origStats = ch.stats;
      ch.stats = actObj.stats;
      renderRadar(ch, dBook.radarDims || ['洞察', '谋略', '手腕', '统御', '抗压']);
      ch.stats = origStats;
    }

    const shelfCards = document.querySelectorAll('#episodes-shelf > article');
    shelfCards.forEach((card, idx) => {
      const reqAct = idx === 0 ? 1 : (idx === 1 ? 2 : 3);
      const key = `${ch.id}-ep-${idx}`;
      const locked = reqAct > currentAct && !tempUnlockedSpoilers.has(key);
      const existingOverlay = card.querySelector('.ep-spoiler-overlay');
      if (existingOverlay) existingOverlay.remove();
      card.classList.remove('relative');
      if (locked) {
        card.classList.add('relative');
        const ov = document.createElement('div');
        ov.className = 'ep-spoiler-overlay absolute inset-0 z-20 rounded-2xl bg-black/78 backdrop-blur-md flex flex-col items-center justify-center p-4 text-center gap-2 border border-white/10';
        ov.innerHTML = `
          <i data-lucide="lock" class="w-5 h-5 text-[var(--theme-tint)]"></i>
          <div class="text-xs font-serif font-bold text-white">读到${stageWord(reqAct)}章节后解锁</div>
          <button type="button" class="px-3 py-1 rounded-full bg-white/15 hover:bg-white text-white hover:text-slate-950 text-[11px] font-medium transition">点此提前看</button>
        `;
        ov.querySelector('button').addEventListener('click', () => {
          tempUnlockedSpoilers.add(key);
          ov.remove();
        });
        card.appendChild(ov);
      }
    });

    const coreEl = document.getElementById('persona-core');
    if (coreEl) {
      const coreKey = `${ch.id}-core`;
      const locked = currentAct < 2 && !tempUnlockedSpoilers.has(coreKey);
      coreEl.classList.toggle('spoiler-blurred', locked);
      coreEl.title = locked ? '点击提前查看（或读到第 2 章自动解锁）' : '';
      coreEl.style.cursor = locked ? 'pointer' : '';
      coreEl.onclick = locked ? () => {
        tempUnlockedSpoilers.add(coreKey);
        applyActMetamorphosis(ch);
      } : null;
    }

    renderArchivalStrip(ch);
    syncAudioUI();
    if (window.lucide) window.lucide.createIcons();
  }

  function renderArchivalStrip(ch) {
    const strip = document.getElementById('archival-exhibits-strip');
    if (!strip) return;
    const currentAct = getActiveAct();
    const exhibits = getImmersionMeta(ch).exhibits || [];
    document.getElementById('character-exhibits-panel').hidden = exhibits.length === 0;
    strip.replaceChildren();
    exhibits.forEach((ex, idx) => {
      const locked = ex.unlockAct > currentAct && !tempUnlockedSpoilers.has(`${ch.id}-ex-${ex.code}`);
      const card = document.createElement('button');
      card.type = 'button';
      card.className = 'group text-left p-4 rounded-2xl bg-white/[0.035] hover:bg-white/[0.08] border border-white/[0.08] hover:border-white/25 transition flex items-start justify-between gap-3';
      card.innerHTML = `
        <div class="min-w-0 space-y-1.5">
          <div class="text-xs text-white/50">${escapeXml(ex.chapter)} · ${escapeXml(ex.type)}</div>
          <div class="font-serif text-sm font-bold text-white group-hover:text-[var(--theme-tint)] transition truncate">${escapeXml(ex.title)}</div>
          <div class="text-[11px] text-white/50">
            ${locked ? `<span class="text-amber-300/85">读到${stageWord(ex.unlockAct)}章节解锁</span>` : '点击查看原件内容'}
          </div>
        </div>
        <div class="w-8 h-8 rounded-full bg-white/[0.06] group-hover:bg-white group-hover:text-slate-950 flex items-center justify-center shrink-0 transition">
          <i data-lucide="${locked ? 'lock' : 'file-text'}" class="w-3.5 h-3.5"></i>
        </div>
      `;
      card.addEventListener('click', () => {
        archiveContextList = exhibits.map(item => ({ charId: ch.id, ex: item }));
        activeExhibitIndex = idx;
        document.getElementById('modal-archive-viewer').classList.remove('hidden');
        renderArchiveModal();
      });
      strip.appendChild(card);
    });
  }

  function openExhibitByCharAndCode(charId, exCode) {
    const dBook = getDossierBook(state.activeBookKey);
    const ch = (dBook.characters || []).find(c => c.id === charId) || dBook.characters[0];
    const exhibits = getImmersionMeta(ch).exhibits || [];
    archiveContextList = exhibits.map(item => ({ charId: ch.id, ex: item }));
    const foundIdx = exhibits.findIndex(e => e.code === exCode);
    activeExhibitIndex = foundIdx >= 0 ? foundIdx : 0;
    document.getElementById('modal-archive-viewer').classList.remove('hidden');
    renderArchiveModal();
  }

  function formatArchiveBody(raw, revealedAll) {
    const escaped = escapeXml(raw);
    return escaped.replace(/\{\{REDACTED:([\s\S]*?)\}\}/g, (_, inner) => {
      return `<span class="redact-chip ${revealedAll ? 'is-revealed' : ''}" title="点击显示涂黑文字">${inner}</span>`;
    });
  }

  function renderArchiveModal() {
    if (!archiveContextList.length) {
      const ch = getCurrentChar();
      archiveContextList = (getImmersionMeta(ch).exhibits || []).map(item => ({ charId: ch.id, ex: item }));
    }
    if (!archiveContextList.length) return;
    if (activeExhibitIndex >= archiveContextList.length) activeExhibitIndex = 0;
    if (activeExhibitIndex < 0) activeExhibitIndex = archiveContextList.length - 1;

    const entry = archiveContextList[activeExhibitIndex];
    const ex = entry.ex;
    const ownerId = entry.charId;
    const currentAct = getActiveAct();
    const exKey = `${ownerId}-ex-${ex.code}`;
    const isLocked = ex.unlockAct > currentAct && !tempUnlockedSpoilers.has(exKey);

    document.getElementById('archive-modal-title').textContent = ex.title;
    document.getElementById('archive-modal-meta').textContent = `相关人物：${ownerId} · 出自 ${ex.chapter} · ${ex.type}`;
    document.getElementById('archive-counter').textContent = `${activeExhibitIndex + 1} / ${archiveContextList.length}`;
    document.getElementById('archive-goto-char-label').textContent = `去看${ownerId}的人物档案`;

    const frame = document.getElementById('archive-sheet-frame');
    frame.className = `archive-sheet relative rounded-2xl p-6 sm:p-8 transition-all duration-300 style-${ex.style || 'audit'}`;
    document.getElementById('archive-stamp').textContent =
      ex.stamp || '原文物证';

    const spoilerOv = document.getElementById('archive-spoiler-overlay');
    if (isLocked) {
      spoilerOv.classList.remove('hidden');
      document.getElementById('archive-spoiler-label').textContent = `这件物证在${stageWord(ex.unlockAct)}章节出现`;
    } else {
      spoilerOv.classList.add('hidden');
    }

    const bodyEl = document.getElementById('archive-body-text');
    bodyEl.innerHTML = formatArchiveBody(ex.body, archiveDeredact && !isLocked);
    bodyEl.querySelectorAll('.redact-chip').forEach(chip => {
      chip.addEventListener('click', () => chip.classList.toggle('is-revealed'));
    });

    const marginBox = document.getElementById('archive-margin-box');
    marginBox.classList.toggle('hidden', !archiveShowAnnotations);
    document.getElementById('archive-margin-text').textContent = ex.marginNote || '';

    const btnAnn = document.getElementById('btn-archive-annotations');
    btnAnn.classList.toggle('bg-white', archiveShowAnnotations);
    btnAnn.classList.toggle('text-slate-950', archiveShowAnnotations);
    btnAnn.classList.toggle('bg-white/10', !archiveShowAnnotations);
    btnAnn.classList.toggle('text-white', !archiveShowAnnotations);

    const btnRed = document.getElementById('btn-archive-deredact');
    btnRed.classList.toggle('bg-white', archiveDeredact);
    btnRed.classList.toggle('text-slate-950', archiveDeredact);
    btnRed.classList.toggle('text-white/85', !archiveDeredact);

    if (window.lucide) window.lucide.createIcons();
  }

  // ==================== 有声介绍控制 ====================
  function startAudioGuide(book) {
    stopAudioGuide();
    state.audioPlaying = true;
    state.audioStepIndex = 0;
    document.getElementById('audioGuideBar').classList.remove('hidden');
    playCurrentAudioStep(book);
  }

  function playCurrentAudioStep(book) {
    if (!state.audioPlaying) return;
    const lines = book.audioScript || [book.logline];
    if (state.audioStepIndex >= lines.length) state.audioStepIndex = 0;
    const line = lines[state.audioStepIndex];
    document.getElementById('audioGuideStepLabel').textContent = `《${book.title}》有声介绍 (${state.audioStepIndex + 1}/${lines.length})`;
    document.getElementById('audioGuideSubtitle').textContent = line;

    const icon = document.getElementById('audioBarPlayIcon');
    if (icon) icon.setAttribute('data-lucide', 'pause');
    document.getElementById('audioWaveform').classList.remove('opacity-30');
    if (window.lucide) window.lucide.createIcons();

    let usedSpeech = false;
    try {
      if ('speechSynthesis' in window) {
        window.speechSynthesis.cancel();
        const utter = new SpeechSynthesisUtterance(line);
        utter.lang = 'zh-CN';
        utter.rate = 0.98;
        utter.onend = () => { if (state.audioPlaying) advanceAudioStep(); };
        window.speechSynthesis.speak(utter);
        usedSpeech = true;
      }
    } catch (_) {}

    clearTimeout(state.audioTimer);
    state.audioTimer = setTimeout(() => {
      if (!state.audioPlaying) return;
      if (!usedSpeech || !window.speechSynthesis || !window.speechSynthesis.speaking) advanceAudioStep();
    }, Math.max(5200, line.length * 210));
  }

  function advanceAudioStep() {
    const book = getActiveBook();
    const lines = book.audioScript || [book.logline];
    if (state.audioStepIndex < lines.length - 1) {
      state.audioStepIndex++;
      playCurrentAudioStep(book);
    } else {
      stopAudioGuide();
    }
  }

  function stopAudioGuide() {
    state.audioPlaying = false;
    clearTimeout(state.audioTimer);
    try { if ('speechSynthesis' in window) window.speechSynthesis.cancel(); } catch (_) {}
    const bar = document.getElementById('audioGuideBar');
    if (bar) bar.classList.add('hidden');
  }

  // ==================== 高清大图合成与后台抽屉 ====================
  function wrapText(ctx, text, x, y, maxW, lh) {
    let line = '', cy = y;
    for (const ch of Array.from(text || '')) {
      if (ctx.measureText(line + ch).width > maxW && line) {
        ctx.fillText(line, x, cy); line = ch; cy += lh;
      } else { line += ch; }
    }
    if (line) ctx.fillText(line, x, cy);
  }

  async function renderCompositeToCanvas(ch, canvas, vintagePaper) {
    const W = canvas.width, H = canvas.height;
    const ctx = canvas.getContext('2d');
    const slots = ensureCharComfySlots(ch);

    ctx.fillStyle = vintagePaper ? '#F2EAE0' : '#F7F7F5';
    ctx.fillRect(0, 0, W, H);
    ctx.strokeStyle = 'rgba(110, 83, 50, 0.26)';
    ctx.lineWidth = 2;
    ctx.strokeRect(22, 20, W - 44, H - 40);

    ctx.fillStyle = 'rgba(82, 65, 46, 0.72)';
    ctx.font = '600 15px serif';
    ctx.textAlign = 'center';
    ctx.fillText(`${ch.id} · 穿搭细节与随身包设定图`, W * 0.5, 46);
    ctx.textAlign = 'left';

    const imgs = await Promise.all(slots.map(s => loadImg(s.customSrc || resolveAsset(s.defaultSrc))));
    [1, 2, 3, 4, 5, 0].forEach(idx => {
      const s = slots[idx], im = imgs[idx];
      if (!im || !im.naturalWidth) return;
      const r = computeSlotRectPct(s);
      const bx = (r.left / 100) * W, by = (r.top / 100) * H, bw = (r.width / 100) * W, bh = (r.height / 100) * H;
      const sc = (s.scale || 100) / 100;
      const ir = im.naturalWidth / im.naturalHeight, br = bw / bh;
      const dw = (ir > br ? bw : bh * ir) * sc;
      const dh = (ir > br ? bw / ir : bh) * sc;
      ctx.save();
      ctx.globalCompositeOperation = s.blend === 'multiply' ? 'multiply' : 'source-over';
      ctx.drawImage(im, bx + (bw - dw) / 2, by + (bh - dh) / 2, dw, dh);
      ctx.restore();
    });

    const sxS = W / 1200, syS = H / 900;
    slots.forEach(s => {
      const g = computeArrowGeometry(s, slots[0]);
      if (g) {
        ctx.save();
        ctx.strokeStyle = '#352A20';
        ctx.lineWidth = 2.5;
        ctx.beginPath();
        ctx.moveTo(g.sx * sxS, g.sy * syS);
        ctx.bezierCurveTo(g.c1x * sxS, g.c1y * syS, g.c2x * sxS, g.c2y * syS, g.tx * sxS, g.ty * syS);
        ctx.stroke();
        const ang = Math.atan2((g.ty - g.c2y) * syS, (g.tx - g.c2x) * sxS);
        ctx.beginPath();
        ctx.moveTo(g.tx * sxS - 14 * Math.cos(ang - 0.46), g.ty * syS - 14 * Math.sin(ang - 0.46));
        ctx.lineTo(g.tx * sxS, g.ty * syS);
        ctx.lineTo(g.tx * sxS - 14 * Math.cos(ang + 0.48), g.ty * syS - 14 * Math.sin(ang + 0.48));
        ctx.stroke();
        ctx.restore();
      }
      if (s.sectionHeader) {
        ctx.save();
        ctx.fillStyle = '#221B15';
        ctx.font = 'bold 21px serif';
        ctx.fillText(s.sectionHeader.text, ((s.sectionHeader.left + (s.dx || 0)) / 100) * W, ((s.sectionHeader.top + (s.dy || 0)) / 100) * H + 22);
        ctx.restore();
      }
      if (s.notePos && s.note) {
        ctx.save();
        ctx.fillStyle = '#2E261F';
        ctx.font = '600 15px serif';
        wrapText(ctx, s.note, ((s.notePos.left + (s.dx || 0)) / 100) * W, ((s.notePos.top + (s.dy || 0)) / 100) * H + 18, (s.notePos.width / 100) * W, 22);
        ctx.restore();
      }
    });
  }

  let snapToken = 0;
  async function refreshOffscreenComposite(ch) {
    const tk = ++snapToken;
    await renderCompositeToCanvas(ch, offscreenCanvas, true);
    if (tk === snapToken) loupeSnapshotUrl = offscreenCanvas.toDataURL('image/jpeg', 0.86);
  }

  function renderStudioDrawer(ch) {
    const slots = ensureCharComfySlots(ch);
    if (selectedSlotIndex >= slots.length) selectedSlotIndex = 0;
    const slot = slots[selectedSlotIndex];

    const pills = document.getElementById('slot-selector-pills');
    pills.replaceChildren();
    slots.forEach((s, i) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = i === selectedSlotIndex
        ? 'px-2.5 py-1.5 rounded-xl bg-white text-slate-950 font-semibold text-[11px] truncate transition'
        : 'px-2.5 py-1.5 rounded-xl bg-white/[0.05] text-white/70 hover:text-white text-[11px] truncate transition';
      b.textContent = s.code;
      b.addEventListener('click', () => {
        selectedSlotIndex = i;
        renderStudioDrawer(ch);
      });
      pills.appendChild(b);
    });

    document.getElementById('inspector-slot-thumb').src = slot.customSrc || resolveAsset(slot.defaultSrc);
    document.getElementById('inspector-slot-title').textContent = `${ch.id} · ${slot.code}`;
    document.getElementById('slot-blend-select').value = slot.blend || 'normal';
    document.getElementById('slot-scale-range').value = String(slot.scale || 100);
    document.getElementById('slot-scale-val').textContent = `${slot.scale || 100}%`;
    document.getElementById('slot-note-input').value = slot.note || '';
    document.getElementById('btn-mode-wireframe').textContent = wireframeMode ? '拖拽调位置:开' : '拖拽调位置:关';
  }

  function applyUploadedSlotFile(ch, idx, file) {
    const r = new FileReader();
    r.onload = () => {
      const s = ensureCharComfySlots(ch)[idx];
      s.customSrc = r.result;
      if (file.type === 'image/jpeg') s.blend = 'multiply';
      renderConceptTheater(ch);
      renderStudioDrawer(ch);
      showToast(`已替换「${s.shortName}」图片`);
    };
    r.readAsDataURL(file);
  }

  function renderDossierAll(animateHero) {
    const ch = getCurrentChar();
    renderHeroBillboard(ch, Boolean(animateHero));
    renderConceptTheater(ch);
    renderEpisodesAndProfile(ch);
    renderStudioDrawer(ch);
    applyActMetamorphosis(ch);
    if (window.lucide) window.lucide.createIcons();
  }

  // ==================== 手电筒找隐藏字、上锁日记与对话窗口 ====================
  function getCharInteractiveMeta(ch) {
    const d = (ch.id.charCodeAt(0) % 8) + 1;
    const recorded = value => value && !['尚无记录', '尚无详细档案'].includes(value) ? value : '';
    return {
      secrets: [
        { x: 10, y: 25, text: recorded(ch.surface) || '该人物档案待生成' },
        { x: 66, y: 76, text: recorded(ch.flaw) || recorded(ch.core) || '暂无更多人物记录' }
      ],
      code: [0, d, 0, 9],
      clue: `密码提示：数字【0】【${d}】【0】【9】`,
      pages: [
        { meta: '据现有人物资料整理 · 非原文日记', title: '已知经历', body: recorded(ch.surface) || '档案待生成，暂无可整理的内容。' },
        { meta: '据现有人物资料整理 · 非原文日记', title: '人物关系', body: (ch.bonds || []).map(b => `· ${b.target}（${b.rel}）：${b.note}`).join('\n\n') || '暂无人物关系记录。' },
        { meta: '据现有人物资料整理 · 非原文日记', title: '动机与随身物', body: [recorded(ch.drive), (ch.items || []).length ? '随身物：' + ch.items.join('、') : ''].filter(Boolean).join('\n') || '暂无相关档案记录。' }
      ],
      openingScene: `安静独处时 · 和 ${ch.id} 面对面聊天`,
      openingSpoken: ch.quote || `“既然找过来了，有什么话不妨直说。”`,
      openingSubtext: `保持着平时的神态，一边听你说话一边暗中观察你的诚意。`,
      cues: [
        `（递过一杯热茶）我知道你私下一直扛着不少压力。`,
        `关于眼下的局面，我们合作怎么样？`,
        ch.items && ch.items.length ? `档案中提到「${ch.items[0]}」，可以说说它吗？` : '可以说说你的经历吗？'
      ]
    };
  }

  function refreshTorchLayer(ch) {
    const torchBtn = document.getElementById('btn-toggle-torch');
    const torchShroud = document.getElementById('torch-shroud');
    const secretInkLayer = document.getElementById('secret-ink-layer');
    torchBtn.className = torchActive
      ? 'px-3.5 py-2 rounded-full bg-amber-400 text-slate-950 font-semibold text-xs flex items-center gap-1.5 shadow transition'
      : 'px-3.5 py-2 rounded-full luxe-surface text-xs text-white/85 hover:text-white flex items-center gap-1.5 transition';
    secretInkLayer.replaceChildren();
    if (!torchActive) {
      torchShroud.classList.add('hidden');
      secretInkLayer.classList.add('hidden');
      return;
    }
    torchShroud.classList.remove('hidden');
    secretInkLayer.classList.remove('hidden');
    getCharInteractiveMeta(ch).secrets.forEach(s => {
      const n = document.createElement('div');
      n.className = 'secret-ink-note font-hand';
      n.style.left = `${s.x}%`;
      n.style.top = `${s.y}%`;
      n.textContent = s.text;
      secretInkLayer.appendChild(n);
    });
  }

  let wheelDigits = [0, 0, 0, 0];
  let journalPageIdx = 0;

  function renderJournalModal(ch) {
    const meta = getCharInteractiveMeta(ch);
    document.getElementById('journal-modal-title').textContent = `${ch.id} · 上锁的人物笔记`;
    document.getElementById('journal-clue-text').textContent = meta.clue;
    const unlocked = Boolean(ch._journalOpen);
    document.getElementById('journal-locked-pane').classList.toggle('hidden', unlocked);
    document.getElementById('journal-open-pane').classList.toggle('hidden', !unlocked);

    if (!unlocked) {
      const wBox = document.getElementById('journal-wheels');
      wBox.replaceChildren();
      wheelDigits.forEach((d, idx) => {
        const col = document.createElement('div');
        col.className = 'flex flex-col items-center gap-1';
        col.innerHTML = `
          <button type="button" class="w-up text-xs text-white/50 hover:text-white px-2">▲</button>
          <div class="obsidian-wheel w-12 h-14 rounded-xl flex items-center justify-center font-mono text-xl font-semibold text-white">${d}</div>
          <button type="button" class="w-dn text-xs text-white/50 hover:text-white px-2">▼</button>
        `;
        col.querySelector('.w-up').addEventListener('click', () => { wheelDigits[idx] = (wheelDigits[idx] + 1) % 10; renderJournalModal(ch); });
        col.querySelector('.w-dn').addEventListener('click', () => { wheelDigits[idx] = (wheelDigits[idx] + 9) % 10; renderJournalModal(ch); });
        wBox.appendChild(col);
      });
    } else {
      const pg = meta.pages[journalPageIdx] || meta.pages[0];
      document.getElementById('journal-page-meta').textContent = pg.meta;
      document.getElementById('journal-page-num').textContent = `${journalPageIdx + 1} / ${meta.pages.length}`;
      document.getElementById('journal-page-title').textContent = pg.title;
      document.getElementById('journal-page-content').textContent = pg.body;
    }
  }

  // 和角色对话窗口
  const aiModal = document.getElementById('ai-cinema-modal');
  const stillCanvas = document.getElementById('ai-still-canvas');
  let aiTtsEnabled = true;
  let aiGuard = 82;
  let aiTrust = 24;
  let aiCurrentMood = 'ALOOF';
  let latestStillPromptEn = '';
  let transcriptHistory = [];
  let subtitleTypeTimer = null;

  const localEngineCfg = {
    llmUrl: '', llmModel: 'qwen2.5:14b',
    comfyUrl: '', comfyPreset: 'pulid_flux',
    ttsUrl: '', ttsVoice: 'default'
  };

  const MOOD_MAP = {
    ALOOF: { pos: '0% 0%', label: '冷淡防备' },
    SHY: { pos: '100% 0%', label: '有些脸红' },
    SHARP: { pos: '0% 100%', label: '认真果断' },
    VULNERABLE: { pos: '100% 100%', label: '卸下防备' }
  };

  function buildCharacterSystemPrompt(ch) {
    const act = getActiveAct();
    return [
      `你正在扮演小说《${getActiveBook().title}》里的角色「${ch.id}」（当前处于故事${stageWord(act)}，身份：${ch.role}）。`,
      `表面印象：${ch.surface}；私下真实性格：${ch.core}；最想做的事：${ch.drive}；软肋：${ch.flaw}。`,
      `请用第一人称自然对话，直接输出 JSON：{"mood":"ALOOF|SHY|SHARP|VULNERABLE","guard_delta":-10,"trust_delta":15,"spoken":"说出口的话","subtext":"神态动作与心里真实想法"}`
    ].join('\n');
  }

  async function drawCinemaEncounterStill(ch, moodKey, subtitleLine, flashDevelop) {
    const ctx = stillCanvas.getContext('2d');
    const W = stillCanvas.width, H = stillCanvas.height;
    const book = getActiveBook();
    const wTheme = WORLD_THEMES[state.activeBookKey] || {};
    const bgImg = await loadImg(wTheme.customBg || resolveAsset(wTheme.bgSrc || book.image));
    const portImg = await loadImg(getEffectiveGallery(ch)[0].src);

    ctx.clearRect(0, 0, W, H);
    if (bgImg) {
      ctx.save();
      ctx.filter = moodKey === 'SHARP' ? 'contrast(1.15) saturate(1.15) brightness(0.68)'
        : (moodKey === 'SHY' ? 'sepia(0.12) saturate(1.2) brightness(0.72)' : 'brightness(0.62) contrast(1.08)');
      ctx.drawImage(bgImg, 0, 0, W, H);
      ctx.restore();
    } else {
      ctx.fillStyle = '#0B0E16';
      ctx.fillRect(0, 0, W, H);
    }

    if (portImg) {
      const off = document.createElement('canvas');
      off.width = 580; off.height = 720;
      const octx = off.getContext('2d');
      const ir = portImg.naturalWidth / portImg.naturalHeight;
      const dh = 720, dw = dh * ir;
      octx.drawImage(portImg, (580 - dw) / 2, 0, dw, dh);
      octx.globalCompositeOperation = 'destination-in';
      const g = octx.createRadialGradient(310, 280, 90, 300, 320, 340);
      g.addColorStop(0, 'rgba(0,0,0,1)');
      g.addColorStop(0.68, 'rgba(0,0,0,0.78)');
      g.addColorStop(1, 'rgba(0,0,0,0)');
      octx.fillStyle = g;
      octx.fillRect(0, 0, 580, 720);
      ctx.drawImage(off, W - 610, 12);
    }

    const tintGrad = ctx.createLinearGradient(0, 0, W, H);
    tintGrad.addColorStop(0, 'rgba(8, 10, 16, 0.55)');
    tintGrad.addColorStop(0.55, 'rgba(8, 10, 16, 0.12)');
    tintGrad.addColorStop(1, 'rgba(8, 10, 16, 0.78)');
    ctx.fillStyle = tintGrad;
    ctx.fillRect(0, 0, W, H);

    if (flashDevelop) {
      stillCanvas.classList.remove('still-developing');
      void stillCanvas.offsetWidth;
      stillCanvas.classList.add('still-developing');
      ctx.fillStyle = '#050608';
      ctx.fillRect(0, 0, W, 36);
      ctx.fillRect(0, H - 46, W, 46);
      ctx.fillStyle = 'rgba(255,255,255,0.65)';
      ctx.font = '13px sans-serif';
      ctx.fillText(`《${book.title}》 · ${ch.id}`, 28, 23);
      if (subtitleLine) {
        ctx.fillStyle = 'rgba(255,255,255,0.92)';
        ctx.font = '18px serif';
        ctx.textAlign = 'center';
        ctx.fillText(String(subtitleLine).slice(0, 44), W / 2, H - 18);
        ctx.textAlign = 'left';
      }
    }
  }

  function setEncounterVisualState(ch, moodKey, guardVal, trustVal, userCue, spoken, subtext) {
    aiCurrentMood = MOOD_MAP[moodKey] ? moodKey : 'ALOOF';
    aiGuard = Math.max(5, Math.min(98, guardVal));
    aiTrust = Math.max(5, Math.min(100, trustVal));

    const slots = ensureCharComfySlots(ch);
    const exprImg = document.getElementById('ai-live-expr-img');
    exprImg.src = slots[3].customSrc || resolveAsset(slots[3].defaultSrc);
    exprImg.style.objectPosition = MOOD_MAP[aiCurrentMood].pos;
    document.getElementById('ai-live-mood-tag').textContent = MOOD_MAP[aiCurrentMood].label;

    document.getElementById('ai-guard-num').textContent = `${aiGuard}%`;
    document.getElementById('ai-guard-bar').style.width = `${aiGuard}%`;
    document.getElementById('ai-trust-num').textContent = `${aiTrust}%`;
    document.getElementById('ai-trust-bar').style.width = `${aiTrust}%`;

    document.getElementById('ai-last-user-cue').textContent = userCue ? `你刚才说：${userCue}` : '';
    document.getElementById('ai-inner-subtext').textContent = subtext || '';

    if (subtitleTypeTimer) clearInterval(subtitleTypeTimer);
    const subEl = document.getElementById('ai-spoken-subtitle');
    subEl.textContent = '';
    const chars = Array.from(spoken || '');
    let idx = 0;
    subtitleTypeTimer = setInterval(() => {
      if (idx >= chars.length) { clearInterval(subtitleTypeTimer); subtitleTypeTimer = null; return; }
      subEl.textContent += chars.slice(idx, idx + 2).join('');
      idx += 2;
    }, 22);

    if (aiTtsEnabled && spoken) {
      if (window.LocalAIBridge && window.LocalAIBridge.isTtsConfigured(localEngineCfg)) {
        window.LocalAIBridge.speakWithLocalTts(spoken, localEngineCfg).catch(() => speakLine(ch, { ctx: '对话', line: spoken }));
      } else if ('speechSynthesis' in window) {
        window.speechSynthesis.cancel();
        const u = new SpeechSynthesisUtterance(String(spoken).replace(/[“”"]/g, ''));
        u.lang = 'zh-CN';
        u.rate = 0.94;
        window.speechSynthesis.speak(u);
      }
    }
  }

  function simulateCharacterTurn(ch, userText) {
    const t = userText.toLowerCase();
    const item0 = (ch.items && ch.items[0]) || '随身物品';
    const bond0 = (ch.bonds && ch.bonds[0] && ch.bonds[0].target) || '同伴';

    if (/茶|水|胃|药|休息|睡|累|冷|披|伞|疼|帮|丹|冰糖/.test(t)) {
      return {
        mood: 'SHY', guard_delta: -18, trust_delta: 22,
        spoken: `“……谁让你管这些闲事的？（眼神稍微移开了一点，语气却比刚才软了不少）放桌角吧，把正事说完早点回去休息。”`,
        subtext: `没想到你会注意到这些细节，嘴上虽然还在逞强，心里其实已经放下了大半戒备。`
      };
    }
    if (/账|证据|联手|合作|刀|底牌|破局|剑|杀|反击|秘密|乡约|古玉/.test(t)) {
      return {
        mood: 'SHARP', guard_delta: -12, trust_delta: 26,
        spoken: `“好，既然你把话说到这个份上，我${ch.id}陪你干到底。把门关上，我们重新对一遍手里的底牌。”`,
        subtext: `手指轻轻敲了敲桌上的「${item0}」，眼神一下子亮了起来，真正把你当成了可以交底的自己人。`
      };
    }
    if (/口红|日记|镜子|哭|怕|发抖|害羞|喜欢|偷偷|腰|伤/.test(t)) {
      return {
        mood: 'VULNERABLE', guard_delta: -10, trust_delta: 18,
        spoken: `“你——！（愣了一下，连忙压低声音）有些事自己知道就行了，别到处乱说……算我欠你一个人情。”`,
        subtext: `平时伪装得很好的外壳被你一句话戳穿，既有点不好意思，又暗暗松了一口气。`
      };
    }
    return {
      mood: aiTrust > 55 ? 'SHARP' : 'ALOOF', guard_delta: -6, trust_delta: 12,
      spoken: `“你这话倒让我想起${bond0}之前提过的事。（看着你的眼睛）接着往下说，我想听听你到底打算怎么做。”`,
      subtext: `表面不动声色地听着，心里正在认真盘算你的提议靠不靠谱。`
    };
  }

  function renderTranscriptList() {
    const listEl = document.getElementById('script-log-list');
    listEl.replaceChildren();
    if (!transcriptHistory.length) {
      listEl.innerHTML = '<div class="text-white/40 py-8 text-center">还没有聊天记录，在下面发一句话试试吧</div>';
      return;
    }
    transcriptHistory.forEach((item, idx) => {
      const d = document.createElement('div');
      d.className = 'p-3.5 rounded-xl bg-white/[0.04] border border-white/[0.08] space-y-1.5';
      d.innerHTML = `
        <div class="flex justify-between text-xs text-white/50">
          <span>第 ${idx + 1} 句 · 你说：${escapeXml(item.user)}</span>
          <span class="text-[var(--theme-tint)]">${escapeXml((MOOD_MAP[item.mood] && MOOD_MAP[item.mood].label) || '')}</span>
        </div>
        <div class="font-serif text-sm text-white">${escapeXml(item.spoken)}</div>
        <div class="text-xs text-white/60">心里想的是：${escapeXml(item.subtext)}</div>
      `;
      listEl.appendChild(d);
    });
  }

  async function handleUserEncounterTurn(userText) {
    const ch = getCurrentChar();
    const cleanText = userText.trim();
    if (!cleanText) return;

    const sendBtn = document.getElementById('btn-send-ai-line');
    sendBtn.disabled = true; sendBtn.style.opacity = '0.6';

    let reply = null;
    if (window.LocalAIBridge && window.LocalAIBridge.isLlmConfigured(localEngineCfg)) {
      try {
        reply = await window.LocalAIBridge.chatWithCharacter(ch, buildCharacterSystemPrompt(ch), transcriptHistory, cleanText, localEngineCfg);
      } catch (_) {
        showToast('未连上本地模型接口，已使用内置角色回复');
      }
    }
    if (!reply) reply = simulateCharacterTurn(ch, cleanText);

    const nextGuard = aiGuard + (reply.guard_delta || -8);
    const nextTrust = aiTrust + (reply.trust_delta || 14);
    latestStillPromptEn = reply.scene_prompt_en || `Cinematic 16:9 film still of ${ch.id}, dramatic lighting`;

    transcriptHistory.push({
      user: cleanText, charId: ch.id, mood: reply.mood || 'ALOOF', spoken: reply.spoken, subtext: reply.subtext
    });

    setEncounterVisualState(ch, reply.mood || 'ALOOF', nextGuard, nextTrust, cleanText, reply.spoken, reply.subtext);
    await drawCinemaEncounterStill(ch, reply.mood || 'ALOOF', '', false);
    renderTranscriptList();

    sendBtn.disabled = false; sendBtn.style.opacity = '1';
  }

  async function openAiCinemaSuite() {
    const ch = getCurrentChar();
    const meta = getCharInteractiveMeta(ch);
    const act = getActiveAct();
    const imm = getImmersionMeta(ch);
    const actObj = imm.acts[act - 1] || imm.acts[0];

    const initGuard = act === 1 ? 82 : (act === 2 ? 48 : 22);
    const initTrust = act === 1 ? 24 : (act === 2 ? 58 : 88);
    const initMood = act === 1 ? 'ALOOF' : (act === 2 ? 'VULNERABLE' : 'SHARP');
    const relDesc = act === 1 ? '前期 · 互相试探' : (act === 2 ? '中期 · 暗中联手' : '后期 · 生死搭档');

    transcriptHistory = [];
    latestStillPromptEn = `Cinematic 16:9 film still of ${ch.id}, ${meta.openingScene}`;

    document.getElementById('ai-suite-header-title').textContent = `和 ${ch.id} 对话`;
    document.getElementById('ai-engine-mode-badge').textContent =
      localEngineCfg.llmUrl ? `已连自定义模型` : `当前关系：${relDesc}`;
    document.getElementById('still-download-pill').classList.add('hidden');
    document.getElementById('still-download-pill').classList.remove('flex');
    document.getElementById('local-model-cfg-drawer').classList.add('hidden');
    document.getElementById('script-log-drawer').classList.add('hidden');
    document.getElementById('script-log-drawer').classList.remove('flex');

    const cuesEl = document.getElementById('ai-quick-cues');
    cuesEl.replaceChildren();
    meta.cues.forEach(cue => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'shrink-0 px-3 py-1 rounded-full bg-white/[0.07] hover:bg-white/[0.15] border border-white/12 text-white/85 hover:text-white transition';
      b.textContent = cue;
      b.addEventListener('click', () => handleUserEncounterTurn(cue));
      cuesEl.appendChild(b);
    });

    aiModal.classList.remove('hidden');
    aiModal.classList.add('flex');
    if (window.lucide) window.lucide.createIcons();

    const openingLine = act > 1 ? actObj.quote : meta.openingSpoken;
    setEncounterVisualState(ch, initMood, initGuard, initTrust, '', openingLine, meta.openingSubtext);
    await drawCinemaEncounterStill(ch, initMood, '', false);
  }

  // ==================== 全局事件绑定 ====================
  function bindEvents() {
    document.getElementById('brandBookTitleBtn').addEventListener('click', () => switchMainTab('cover'));

    document.querySelectorAll('.main-tab-btn').forEach(btn => {
      btn.addEventListener('click', () => switchMainTab(btn.getAttribute('data-main-tab')));
    });

    document.querySelectorAll('.global-act-btn').forEach(btn => {
      btn.addEventListener('click', () => setGlobalAct(Number(btn.getAttribute('data-global-act'))));
    });

    document.getElementById('toggleGlobalAudioBtn').addEventListener('click', () => UnifiedAudio.toggleGlobal());

    // 封面按钮
    document.getElementById('coverStartReadBtn').addEventListener('click', () => switchMainTab('reader'));
    document.getElementById('coverOpenCharsBtn').addEventListener('click', () => switchMainTab('dossier'));
    document.getElementById('coverListenIntroBtn').addEventListener('click', () => {
      if (state.audioPlaying) stopAudioGuide();
      else startAudioGuide(getActiveBook());
    });

    document.getElementById('toggleAudioPlayBtn').addEventListener('click', () => {
      const book = getActiveBook();
      if (state.audioPlaying) {
        state.audioPlaying = false;
        clearTimeout(state.audioTimer);
        try { if ('speechSynthesis' in window) window.speechSynthesis.cancel(); } catch (_) {}
        document.getElementById('audioBarPlayIcon').setAttribute('data-lucide', 'play');
        document.getElementById('audioWaveform').classList.add('opacity-30');
        if (window.lucide) window.lucide.createIcons();
      } else {
        state.audioPlaying = true;
        playCurrentAudioStep(book);
      }
    });
    document.getElementById('prevAudioLineBtn').addEventListener('click', () => {
      state.audioStepIndex = Math.max(0, state.audioStepIndex - 1);
      state.audioPlaying = true;
      playCurrentAudioStep(getActiveBook());
    });
    document.getElementById('nextAudioLineBtn').addEventListener('click', () => {
      const lines = getActiveBook().audioScript || [getActiveBook().logline];
      state.audioStepIndex = (state.audioStepIndex + 1) % lines.length;
      state.audioPlaying = true;
      playCurrentAudioStep(getActiveBook());
    });
    document.getElementById('closeAudioBarBtn').addEventListener('click', stopAudioGuide);

    // 人物页控制
    document.getElementById('btn-return-reading').addEventListener('click', () => switchMainTab('reader'));

    document.getElementById('char-search').addEventListener('input', (e) => {
      charSearchQuery = e.target.value || '';
      renderCastRail();
    });

    document.getElementById('btn-scroll-concept').addEventListener('click', () => {
      const el = document.getElementById('section-concept-theater');
      if (el) el.scrollIntoView({ behavior: 'smooth' });
    });

    document.getElementById('btn-hero-voice').addEventListener('click', () => {
      const ch = getCurrentChar();
      const dg = (getCharExtra(ch).dialogues || [])[0] || { ctx: '代表台词', line: ch.quote };
      speakLine(ch, dg);
    });
    document.getElementById('btn-stop-voice').addEventListener('click', () => {
      if ('speechSynthesis' in window) window.speechSynthesis.cancel();
      showToast('已停止播放');
    });

    document.getElementById('btn-soundscape-toggle').addEventListener('click', () => UnifiedAudio.toggleChar(getCurrentChar()));
    document.getElementById('soundscape-file-input').addEventListener('change', (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      const ch = getCurrentChar();
      if (customAudioUrls[ch.id]) URL.revokeObjectURL(customAudioUrls[ch.id]);
      customAudioUrls[ch.id] = URL.createObjectURL(file);
      UnifiedAudio.playCharScore(ch);
      showToast(`已换上你上传的音乐：${file.name}`);
      e.target.value = '';
    });

    document.querySelectorAll('.cam-pill').forEach(btn => {
      btn.addEventListener('click', () => {
        const v = btn.dataset.focus;
        cameraFocusSlot = v === 'all' ? 'all' : parseInt(v, 10);
        applyCameraDollyFocus(getCurrentChar());
      });
    });
    document.getElementById('btn-hud-reset-cam').addEventListener('click', () => {
      cameraFocusSlot = 'all';
      applyCameraDollyFocus(getCurrentChar());
    });

    const stageEl = document.getElementById('compositor-stage');
    const viewportInner = document.getElementById('compositor-viewport-inner');
    const loupeEl = document.getElementById('decon-loupe');

    document.getElementById('btn-toggle-loupe').addEventListener('click', () => {
      loupeEnabled = !loupeEnabled;
      if (loupeEnabled && cameraFocusSlot !== 'all') {
        cameraFocusSlot = 'all';
        applyCameraDollyFocus(getCurrentChar());
      }
      if (!loupeEnabled) loupeEl.classList.add('hidden');
      document.getElementById('btn-toggle-loupe').className = loupeEnabled
        ? 'px-3.5 py-2 rounded-full bg-white text-slate-950 font-semibold text-xs flex items-center gap-1.5 shadow transition'
        : 'px-3.5 py-2 rounded-full luxe-surface text-xs text-white/85 hover:text-white flex items-center gap-1.5 transition';
    });

    viewportInner.addEventListener('mousemove', (e) => {
      if (!loupeEnabled || !loupeSnapshotUrl) { loupeEl.classList.add('hidden'); return; }
      const r = viewportInner.getBoundingClientRect();
      const x = e.clientX - r.left, y = e.clientY - r.top;
      if (x < 0 || y < 0 || x > r.width || y > r.height) { loupeEl.classList.add('hidden'); return; }
      const zoom = 2.5, rad = 108;
      loupeEl.classList.remove('hidden');
      loupeEl.style.left = `${Math.min(r.width - rad * 2, Math.max(0, x - rad))}px`;
      loupeEl.style.top = `${Math.min(r.height - rad * 2, Math.max(0, y - rad))}px`;
      loupeEl.style.backgroundImage = `url("${loupeSnapshotUrl}")`;
      loupeEl.style.backgroundSize = `${r.width * zoom}px ${r.height * zoom}px`;
      loupeEl.style.backgroundPosition = `${-(x * zoom - rad)}px ${-(y * zoom - rad)}px`;
    });
    viewportInner.addEventListener('mouseleave', () => loupeEl.classList.add('hidden'));

    document.getElementById('btn-toggle-torch').addEventListener('click', () => {
      torchActive = !torchActive;
      if (torchActive && cameraFocusSlot !== 'all') {
        cameraFocusSlot = 'all';
        applyCameraDollyFocus(getCurrentChar());
      }
      refreshTorchLayer(getCurrentChar());
      if (torchActive) showToast('移动鼠标用手电筒照画板，能看到角色藏起来的红字心事');
    });
    stageEl.addEventListener('mousemove', (e) => {
      if (!torchActive) return;
      const r = stageEl.getBoundingClientRect();
      stageEl.style.setProperty('--torch-x', `${(((e.clientX - r.left) / r.width) * 100).toFixed(1)}%`);
      stageEl.style.setProperty('--torch-y', `${(((e.clientY - r.top) / r.height) * 100).toFixed(1)}%`);
    });

    const journalModal = document.getElementById('secret-journal-modal');
    document.getElementById('btn-open-secret-journal').addEventListener('click', () => {
      wheelDigits = [0, 0, 0, 0]; journalPageIdx = 0;
      renderJournalModal(getCurrentChar());
      journalModal.classList.remove('hidden'); journalModal.classList.add('flex');
    });
    document.getElementById('btn-close-journal').addEventListener('click', () => { journalModal.classList.add('hidden'); journalModal.classList.remove('flex'); });
    document.getElementById('btn-unlock-journal').addEventListener('click', () => {
      const ch = getCurrentChar();
      const code = getCharInteractiveMeta(ch).code;
      if (wheelDigits.every((v, i) => v === code[i])) {
        ch._journalOpen = true; renderJournalModal(ch);
      } else {
        showToast('密码不对，可以照提示再试一次，或者点右边跳过密码直接看');
      }
    });
    document.getElementById('btn-bypass-journal').addEventListener('click', () => {
      const ch = getCurrentChar(); ch._journalOpen = true; renderJournalModal(ch);
    });
    document.getElementById('btn-journal-relock').addEventListener('click', () => {
      const ch = getCurrentChar(); ch._journalOpen = false; wheelDigits = [0, 0, 0, 0]; renderJournalModal(ch);
    });
    document.getElementById('btn-journal-prev').addEventListener('click', () => {
      const len = getCharInteractiveMeta(getCurrentChar()).pages.length;
      journalPageIdx = (journalPageIdx + len - 1) % len;
      renderJournalModal(getCurrentChar());
    });
    document.getElementById('btn-journal-next').addEventListener('click', () => {
      const len = getCharInteractiveMeta(getCurrentChar()).pages.length;
      journalPageIdx = (journalPageIdx + 1) % len;
      renderJournalModal(getCurrentChar());
    });

    // 右侧后台抽屉
    const drawerBackdrop = document.getElementById('studio-drawer-backdrop');
    const openStudioDrawer = () => {
      renderTopNav();
      if (getCurrentChar()) renderStudioDrawer(getCurrentChar());
      drawerBackdrop.classList.remove('hidden');
      drawerBackdrop.classList.add('flex');
    };
    const closeStudioDrawer = () => { drawerBackdrop.classList.add('hidden'); drawerBackdrop.classList.remove('flex'); };

    document.getElementById('btn-open-studio-drawer').addEventListener('click', openStudioDrawer);
    document.getElementById('btn-hud-edit-slot').addEventListener('click', openStudioDrawer);
    document.getElementById('btn-close-studio-drawer').addEventListener('click', closeStudioDrawer);
    drawerBackdrop.addEventListener('click', (e) => { if (e.target === drawerBackdrop) closeStudioDrawer(); });

    document.querySelectorAll('[data-weather-pick]').forEach(btn => {
      btn.addEventListener('click', () => {
        state.weatherOverride = btn.getAttribute('data-weather-pick');
        showToast(`已切换天气效果：${btn.textContent}`);
      });
    });

    document.getElementById('upload-world-bg-input').addEventListener('change', (e) => {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      const r = new FileReader();
      r.onload = () => {
        if (!WORLD_THEMES[state.activeBookKey]) WORLD_THEMES[state.activeBookKey] = {};
        WORLD_THEMES[state.activeBookKey].customBg = r.result;
        const b = getActiveBook();
        b.image = r.result;
        delete state.paletteCache[b.id];
        lastBgUrl = '';
        if (state.mainTab === 'cover') renderCoverStage();
        else if (state.mainTab === 'reader') renderReaderStage();
        else if (state.mainTab === 'dossier') renderDossierAll(true);
        showToast('已更换小说封面与背景大图');
      };
      r.readAsDataURL(f);
      e.target.value = '';
    });

    document.getElementById('upload-portrait-input').addEventListener('change', (e) => {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      const r = new FileReader();
      r.onload = () => {
        const ch = getCurrentChar();
        if (!Array.isArray(ch.gallery)) ch.gallery = [];
        ch.gallery.unshift({ title: `${ch.id}`, src: r.result });
        if (state.mainTab === 'dossier') renderDossierAll(true);
        showToast(`已更换 ${ch.id} 的人物主照`);
      };
      r.readAsDataURL(f);
      e.target.value = '';
    });

    document.getElementById('slot-upload-input').addEventListener('change', (e) => {
      const f = e.target.files && e.target.files[0];
      if (f) applyUploadedSlotFile(getCurrentChar(), selectedSlotIndex, f);
      e.target.value = '';
    });

    document.getElementById('btn-reset-single-slot').addEventListener('click', () => {
      const ch = getCurrentChar();
      const s = ensureCharComfySlots(ch)[selectedSlotIndex];
      delete s.customSrc; s.dx = 0; s.dy = 0; s.scale = 100; s.blend = 'normal';
      renderConceptTheater(ch); renderStudioDrawer(ch);
      showToast('已恢复默认原图');
    });

    document.getElementById('btn-mode-wireframe').addEventListener('click', () => {
      wireframeMode = !wireframeMode;
      cameraFocusSlot = 'all';
      if (state.mainTab !== 'dossier') switchMainTab('dossier');
      renderConceptTheater(getCurrentChar());
      if (getCurrentChar()) renderStudioDrawer(getCurrentChar());
      if (wireframeMode) showToast('现在可以直接用鼠标拖动穿搭画板上的小图调整位置了');
    });

    document.getElementById('btn-reset-layout').addEventListener('click', () => {
      const ch = getCurrentChar();
      delete ch._comfySlots;
      cameraFocusSlot = 'all';
      renderConceptTheater(ch);
      renderStudioDrawer(ch);
      showToast('已恢复默认位置');
    });

    document.getElementById('slot-blend-select').addEventListener('change', (e) => {
      ensureCharComfySlots(getCurrentChar())[selectedSlotIndex].blend = e.target.value;
      renderConceptTheater(getCurrentChar());
    });
    document.getElementById('slot-scale-range').addEventListener('input', (e) => {
      const s = ensureCharComfySlots(getCurrentChar())[selectedSlotIndex];
      s.scale = parseInt(e.target.value, 10) || 100;
      document.getElementById('slot-scale-val').textContent = `${s.scale}%`;
      renderConceptTheater(getCurrentChar());
    });
    document.getElementById('slot-note-input').addEventListener('input', (e) => {
      const ch = getCurrentChar();
      ensureCharComfySlots(ch)[selectedSlotIndex].note = e.target.value;
      renderArrowsAndNotes(ch);
      refreshOffscreenComposite(ch);
    });

    document.getElementById('compare-select').addEventListener('change', (e) => {
      compareCharId = e.target.value;
      renderRadar(getCurrentChar(), getDossierBook(state.activeBookKey).radarDims || ['洞察', '谋略', '手腕', '统御', '抗压']);
    });

    // 保存高清大图弹窗
    const exportModal = document.getElementById('export-composite-modal');
    let latestPngUrl = '';
    async function openExportModal() {
      await renderCompositeToCanvas(getCurrentChar(), offscreenCanvas, exportPaperVintage);
      latestPngUrl = offscreenCanvas.toDataURL('image/png');
      document.getElementById('export-preview-img').src = latestPngUrl;
      document.getElementById('btn-export-paper-style').textContent = exportPaperVintage ? '底纸：暖米色纸' : '底纸：纯白背景';
      exportModal.classList.remove('hidden');
      exportModal.classList.add('flex');
    }
    document.getElementById('btn-export-composite').addEventListener('click', openExportModal);
    document.getElementById('btn-export-paper-style').addEventListener('click', async () => { exportPaperVintage = !exportPaperVintage; await openExportModal(); });
    document.getElementById('btn-download-composite-png').addEventListener('click', () => {
      if (!latestPngUrl) return;
      const a = document.createElement('a');
      a.href = latestPngUrl;
      a.download = `${getCurrentChar().id}_穿搭与随身包大图_1600x1200.png`;
      a.click();
    });
    document.getElementById('btn-close-export-modal').addEventListener('click', () => { exportModal.classList.add('hidden'); exportModal.classList.remove('flex'); });

    // 添加与修改人物弹窗
    const createModal = document.getElementById('create-char-modal');
    const closeCreate = () => { createModal.classList.add('hidden'); createModal.classList.remove('flex'); };
    document.getElementById('btn-new-char').addEventListener('click', () => { closeStudioDrawer(); createModal.classList.remove('hidden'); createModal.classList.add('flex'); });
    document.getElementById('btn-close-create').addEventListener('click', closeCreate);
    document.getElementById('btn-cancel-create').addEventListener('click', closeCreate);
    document.getElementById('create-char-form').addEventListener('submit', (e) => {
      e.preventDefault();
      const name = document.getElementById('new-char-name').value.trim();
      if (!name) return;
      const tier = document.getElementById('new-char-tier').value.trim() || '主要人物';
      const faction = document.getElementById('new-char-faction').value.trim() || '核心角色';
      const color = document.getElementById('new-char-color').value || '#5E9EFF';
      const role = document.getElementById('new-char-role').value.trim() || '登场人物';
      const quote = document.getElementById('new-char-quote').value.trim() || '“有些事总要有人去做。”';
      const items = (document.getElementById('new-char-items').value || '随身信物').split(/[,，、]/).map(s => s.trim()).filter(Boolean);
      const dBook = getDossierBook(state.activeBookKey);
      dBook.characters.unshift({
        id: name, faction, color, tierLabel: tier, role, quote,
        surface: role, core: '外冷内热的关键人物。', drive: '查清主线真相。', flaw: '习惯自己扛事。', habit: `思考时会摸一摸${items[0]}。`,
        items, stats: [8, 8, 8, 8, 8],
        novelProfile: { debut: '新添加人物', voice: '自然清晰', bottomLine: '守住底线' },
        gallery: [],
        visualSpec: { faceHair: role, palette: [{ name: '代表色', hex: color }], variants: [{ code: '前期穿搭 · 日常装扮', stage: '初登场', outerwear: role, innerwear: '日常内搭' }] },
        arc: [{ stage: '前期', title: '初次登场', mood: '沉稳', detail: role }],
        moments: [{ tag: '名场面', title: `${name}出场`, desc: quote }],
        bonds: dBook.characters.slice(0, 2).map(c => ({ target: c.id, rel: '对手戏关系', note: `和${c.id}有不少关键交集。` }))
      });
      e.target.reset();
      closeCreate();
      switchMainTab('dossier', { charId: name });
      showToast(`已添加新人物：${name}`);
    });

    const editModal = document.getElementById('edit-char-modal');
    const closeEdit = () => { editModal.classList.add('hidden'); editModal.classList.remove('flex'); };
    document.getElementById('btn-edit-char').addEventListener('click', () => {
      const ch = getCurrentChar(), dBook = getDossierBook(state.activeBookKey);
      document.getElementById('edit-char-tier').value = ch.tierLabel || '';
      document.getElementById('edit-char-color').value = ch.color || '#5E9EFF';
      document.getElementById('edit-char-role').value = ch.role || '';
      document.getElementById('edit-char-quote').value = ch.quote || '';
      document.getElementById('edit-char-surface').value = ch.surface || '';
      document.getElementById('edit-char-core').value = ch.core || '';
      const sliders = document.getElementById('edit-stats-sliders');
      sliders.replaceChildren();
      (dBook.radarDims || ['洞察', '谋略', '手腕', '统御', '抗压']).forEach((d, i) => {
        const v = (ch.stats && ch.stats[i]) || 8;
        const w = document.createElement('div');
        w.innerHTML = `<div class="flex justify-between text-[11px] mb-1"><span>${escapeXml(d)}</span><span id="es-${i}">${v}</span></div><input type="range" min="1" max="10" value="${v}" class="ed-rng w-full accent-white" />`;
        w.querySelector('input').addEventListener('input', (ev) => { w.querySelector(`#es-${i}`).textContent = ev.target.value; });
        sliders.appendChild(w);
      });
      editModal.classList.remove('hidden');
      editModal.classList.add('flex');
    });
    document.getElementById('btn-close-edit').addEventListener('click', closeEdit);
    document.getElementById('btn-cancel-edit').addEventListener('click', closeEdit);
    document.getElementById('edit-char-form').addEventListener('submit', (e) => {
      e.preventDefault();
      const ch = getCurrentChar();
      ch.tierLabel = document.getElementById('edit-char-tier').value.trim() || ch.tierLabel;
      ch.color = document.getElementById('edit-char-color').value || ch.color;
      ch.role = document.getElementById('edit-char-role').value.trim() || ch.role;
      ch.quote = document.getElementById('edit-char-quote').value.trim() || ch.quote;
      ch.surface = document.getElementById('edit-char-surface').value.trim() || ch.surface;
      ch.core = document.getElementById('edit-char-core').value.trim() || ch.core;
      const ns = [];
      document.querySelectorAll('.ed-rng').forEach(r => ns.push(parseInt(r.value, 10) || 8));
      if (ns.length) ch.stats = ns;
      closeEdit();
      renderDossierAll(false);
      showToast('已保存人物修改');
    });

    // 物证查看窗事件
    document.getElementById('btn-open-archive-hero').addEventListener('click', () => {
      const ch = getCurrentChar();
      archiveContextList = (getImmersionMeta(ch).exhibits || []).map(item => ({ charId: ch.id, ex: item }));
      activeExhibitIndex = 0;
      document.getElementById('modal-archive-viewer').classList.remove('hidden');
      renderArchiveModal();
    });
    document.getElementById('btn-close-archive').addEventListener('click', () => document.getElementById('modal-archive-viewer').classList.add('hidden'));
    document.getElementById('btn-archive-prev').addEventListener('click', () => { activeExhibitIndex -= 1; renderArchiveModal(); });
    document.getElementById('btn-archive-next').addEventListener('click', () => { activeExhibitIndex += 1; renderArchiveModal(); });
    document.getElementById('btn-archive-annotations').addEventListener('click', () => { archiveShowAnnotations = !archiveShowAnnotations; renderArchiveModal(); });
    document.getElementById('btn-archive-deredact').addEventListener('click', () => { archiveDeredact = !archiveDeredact; renderArchiveModal(); });
    document.getElementById('btn-archive-peek').addEventListener('click', () => {
      const entry = archiveContextList[activeExhibitIndex];
      if (entry) {
        tempUnlockedSpoilers.add(`${entry.charId}-ex-${entry.ex.code}`);
        renderArchiveModal();
        if (state.mainTab === 'dossier') renderArchivalStrip(getCurrentChar());
        else if (state.mainTab === 'exhibits') renderExhibitsStage();
      }
    });
    document.getElementById('btn-archive-goto-char').addEventListener('click', () => {
      const entry = archiveContextList[activeExhibitIndex];
      document.getElementById('modal-archive-viewer').classList.add('hidden');
      if (entry) switchMainTab('dossier', { charId: entry.charId, cameFromReader: state.mainTab === 'reader' });
    });
    document.getElementById('btn-archive-ai-expand').addEventListener('click', () => {
      const entry = archiveContextList[activeExhibitIndex];
      if (!entry) return;
      const dBook = getDossierBook(state.activeBookKey);
      const ch = (dBook.characters || []).find(c => c.id === entry.charId) || getCurrentChar();
      const imm = getImmersionMeta(ch);
      const act = getActiveAct();
      const nextNum = imm.exhibits.length + 1;
      const newEx = {
        code: `EXH-NEW-0${nextNum}`,
        title: `${ch.id}的补充线索记录 #${nextNum}`,
        type: '补充线索',
        chapter: `${stageWord(act)}补充`,
        unlockAct: act,
        style: state.activeBookKey === 'literary' ? 'paper' : (state.activeBookKey === 'xianxia' ? 'jade' : 'audit'),
        body: `围绕「${(ch.items && ch.items[0]) || ch.id}」的补充细节：\n${ch.drive || ch.surface}\n{{REDACTED:当天晚上还有另一位目击者在场，却一直没有出声}}。`,
        marginNote: `${ch.id}备注：这件事当时没有写进明面上的记录里。`
      };
      imm.exhibits.push(newEx);
      archiveContextList.push({ charId: ch.id, ex: newEx });
      activeExhibitIndex = archiveContextList.length - 1;
      renderTopNav();
      renderArchiveModal();
      if (state.mainTab === 'dossier') renderArchivalStrip(getCurrentChar());
      else if (state.mainTab === 'exhibits') renderExhibitsStage();
      showToast(`已新增一条关于 ${ch.id} 的线索物证`);
    });

    // 对话窗口事件
    document.getElementById('btn-open-ai-cinema').addEventListener('click', openAiCinemaSuite);
    document.getElementById('btn-close-ai-cinema').addEventListener('click', () => {
      if ('speechSynthesis' in window) window.speechSynthesis.cancel();
      aiModal.classList.add('hidden'); aiModal.classList.remove('flex');
    });
    document.getElementById('ai-chat-form').addEventListener('submit', (e) => {
      e.preventDefault();
      const inp = document.getElementById('ai-chat-input');
      const val = inp.value;
      if (!val.trim()) return;
      inp.value = '';
      handleUserEncounterTurn(val);
    });
    document.getElementById('btn-shutter-comfy-still').addEventListener('click', async () => {
      const ch = getCurrentChar();
      const lbl = document.getElementById('shutter-btn-label');
      lbl.textContent = '正在生成...';
      const subTxt = document.getElementById('ai-spoken-subtitle').textContent;
      if (window.LocalAIBridge && window.LocalAIBridge.isComfyConfigured(localEngineCfg)) {
        try {
          const remoteUrl = await window.LocalAIBridge.generateStillViaComfy(latestStillPromptEn, localEngineCfg);
          const rImg = await loadImg(remoteUrl);
          if (rImg) stillCanvas.getContext('2d').drawImage(rImg, 0, 0, stillCanvas.width, stillCanvas.height);
        } catch (_) {
          await drawCinemaEncounterStill(ch, aiCurrentMood, subTxt, true);
        }
      } else {
        await drawCinemaEncounterStill(ch, aiCurrentMood, subTxt, true);
      }
      lbl.textContent = '保存当前画面';
      const pill = document.getElementById('still-download-pill');
      pill.classList.remove('hidden'); pill.classList.add('flex');
      showToast('已生成当前对话画面，可点击右上角下载');
    });
    document.getElementById('btn-download-still').addEventListener('click', () => {
      const a = document.createElement('a');
      a.href = stillCanvas.toDataURL('image/png');
      a.download = `${getCurrentChar().id}_对话画面.png`;
      a.click();
    });
    document.getElementById('btn-toggle-ai-tts').addEventListener('click', () => {
      aiTtsEnabled = !aiTtsEnabled;
      if (!aiTtsEnabled && 'speechSynthesis' in window) window.speechSynthesis.cancel();
      document.getElementById('ai-tts-label').textContent = aiTtsEnabled ? '语音朗读:开' : '语音朗读:关';
    });
    document.getElementById('btn-toggle-local-cfg').addEventListener('click', () => {
      document.getElementById('script-log-drawer').classList.add('hidden');
      document.getElementById('local-model-cfg-drawer').classList.toggle('hidden');
    });
    document.getElementById('btn-save-local-cfg').addEventListener('click', () => {
      localEngineCfg.llmUrl = document.getElementById('cfg-llm-url').value.trim();
      localEngineCfg.llmModel = document.getElementById('cfg-llm-model').value.trim() || 'qwen2.5:14b';
      localEngineCfg.comfyUrl = document.getElementById('cfg-comfy-url').value.trim();
      localEngineCfg.comfyPreset = document.getElementById('cfg-comfy-preset').value;
      localEngineCfg.ttsUrl = document.getElementById('cfg-tts-url').value.trim();
      localEngineCfg.ttsVoice = document.getElementById('cfg-tts-voice').value.trim();
      document.getElementById('local-model-cfg-drawer').classList.add('hidden');
      showToast('已保存接口设置');
    });
    document.getElementById('btn-copy-sys-prompt').addEventListener('click', () => copyTextSafe(buildCharacterSystemPrompt(getCurrentChar()), '已复制角色人设提示词'));
    document.getElementById('btn-toggle-script-log').addEventListener('click', () => {
      document.getElementById('local-model-cfg-drawer').classList.add('hidden');
      const dr = document.getElementById('script-log-drawer');
      const hidden = dr.classList.contains('hidden');
      dr.classList.toggle('hidden', !hidden);
      dr.classList.toggle('flex', hidden);
      renderTranscriptList();
    });
    document.getElementById('btn-close-script-log').addEventListener('click', () => {
      const dr = document.getElementById('script-log-drawer');
      dr.classList.add('hidden'); dr.classList.remove('flex');
    });
    document.getElementById('btn-export-transcript').addEventListener('click', () => {
      const txt = transcriptHistory.map((t, i) => `第${i + 1}句\n你：${t.user}\n${t.charId}：${t.spoken}\n心里想法：${t.subtext}`).join('\n\n');
      copyTextSafe(txt || '暂无记录', '已复制全部对话记录');
    });

    // 换成我的小说弹窗
    const uploadModal = document.getElementById('uploadModal');
    document.getElementById('openUploadModalBtn').addEventListener('click', () => { location.assign('../index.html?nointro=1'); });
    document.getElementById('closeUploadModalBtn').addEventListener('click', () => uploadModal.classList.add('hidden'));
    document.getElementById('cancelUploadModalBtn').addEventListener('click', () => uploadModal.classList.add('hidden'));

    document.getElementById('customImageInput').addEventListener('change', (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = (ev) => { state.pendingCustomImage = ev.target.result; };
      reader.readAsDataURL(file);
    });

    document.getElementById('customBookForm').addEventListener('submit', (e) => {
      e.preventDefault();
      const title = document.getElementById('customTitleInput').value.trim() || '云海浮城志';
      const author = document.getElementById('customAuthorInput').value.trim() || '原创连载';
      const tags = (document.getElementById('customTagsInput').value || '原创小说').split(/[,，、\s]+/).map(s => s.trim()).filter(Boolean).slice(0, 4);
      const weatherMode = document.getElementById('customWeatherSelect').value || 'mist';
      const logline = document.getElementById('customLoglineInput').value.trim() || '一段专属于你的原创故事。';
      const charRaw = document.getElementById('customCharNameInput').value.trim() || '沈星河 · 观云司祭';
      const parts = charRaw.split('·').map(s => s.trim());
      const charName = parts[0] || '沈星河';
      const charTier = parts[1] || '主角';
      const charQuote = document.getElementById('customCharQuoteInput').value.trim() || `“${logline}”`;
      const bodyLines = (document.getElementById('customChapterBodyInput').value || logline).split(/\n+/).map(s => s.trim()).filter(Boolean);

      const bookKey = 'custom_' + Date.now();
      const imgSrc = state.pendingCustomImage || fallbackSvg('自定义主题');

      DOSSIER_BOOKS[bookKey] = {
        codePrefix: 'OR',
        genreLabel: author,
        title: `《${title}》`,
        radarDims: ['决断力', '观察力', '行动力', '亲和力', '抗压力'],
        characters: [
          {
            id: charName, faction: '核心主角', color: '#E2B866', tierLabel: charTier,
            role: `${title} · ${charTier}`, quote: charQuote,
            surface: logline, core: `推动《${title}》主线发展的核心人物。`,
            drive: '查清故事背后的真相。', flaw: '习惯独自承担秘密。', habit: '思考时轻触随身旧物。',
            items: ['旧航图', '随身信物'], stats: [9, 9, 8, 8, 9],
            novelProfile: { debut: '第 1 章出场', voice: '清晰沉稳', bottomLine: '守住本心' },
            gallery: [],
            visualSpec: {
              faceHair: `${charName} · ${charTier}`,
              palette: [{ name: '主色调', hex: '#E2B866' }, { name: '深色底', hex: '#1E2433' }],
              variants: [
                { code: '前期穿搭 · 日常装扮', stage: '故事前期', outerwear: `${charTier}常服`, innerwear: '轻便内搭' }
              ]
            },
            arc: [{ stage: '前期', title: '故事开篇', mood: '初登场', detail: logline }],
            moments: [{ tag: '开篇片段', title: `${charName}初次露面`, desc: charQuote }],
            bonds: []
          }
        ]
      };
      WORLD_THEMES[bookKey] = { bgSrc: imgSrc };

      const newBook = {
        id: bookKey, bookKey, title, subtitle: author,
        author: `${author} · 可在右上角「换书/设置」继续添加人物和配图`,
        image: imgSrc,
        fallbackPalette: { r: 20, g: 28, b: 42, accent: '#e2b866' },
        weatherMode, worldCoord: `${title} · 开篇主场景`, tags, logline, epigraph: charQuote.replace(/[“”"]/g, ''),
        hotspots: [
          {
            x: 62, y: 45, zoom: 1.55,
            title: `${title} · 开篇发生地`, subtitle: `${charName}出场的地方`,
            leadChar: charName, exhibitRef: { charId: charName, code: 'EXH-ORIG-01' },
            sensory: logline,
            choices: [{ action: '看看现场留下的痕迹', outcome: `${charQuote}` }],
            chapterJump: 0
          }
        ],
        audioScript: [`欢迎来到《${title}》的专属沉浸阅读页。`, logline],
        chapters: [
          {
            title: `第 1 章 · 开篇`,
            note: '故事前期 · 已自动生成人物与物证按钮',
            actLevel: 1,
            moodShift: null,
            paragraphs: bodyLines.map((txt, idx) => ({
              text: txt,
              annotation: idx === 0 ? '【阅读提示】点下面可以直接看主角的随身物证或进入人物页。' : null,
              triggers: idx === 0 ? [
                { type: 'exhibit', charId: charName, code: 'EXH-ORIG-01', label: `查看物证：${charName}的随身信物` },
                { type: 'char', charId: charName, label: `人物档案：${charName}` },
                { type: 'cinema', charId: charName, label: `和${charName}对话` }
              ] : []
            }))
          }
        ]
      };

      state.books.unshift(newBook);
      ensureBookBus(bookKey);
      state.pendingCustomImage = null;
      uploadModal.classList.add('hidden');
      switchBookUniverse(bookKey);
      showToast(`已切换为你的小说《${title}》专属页！`);
    });

    // 键盘快捷键
    document.addEventListener('keydown', (e) => {
      const tag = (e.target && e.target.tagName) || '';
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      if (e.key === 'Escape') {
        drawerBackdrop.classList.add('hidden'); drawerBackdrop.classList.remove('flex');
        createModal.classList.add('hidden'); createModal.classList.remove('flex');
        editModal.classList.add('hidden'); editModal.classList.remove('flex');
        exportModal.classList.add('hidden'); exportModal.classList.remove('flex');
        aiModal.classList.add('hidden'); aiModal.classList.remove('flex');
        journalModal.classList.add('hidden'); journalModal.classList.remove('flex');
        document.getElementById('modal-archive-viewer').classList.add('hidden');
        uploadModal.classList.add('hidden');
        if (cameraFocusSlot !== 'all') { cameraFocusSlot = 'all'; applyCameraDollyFocus(getCurrentChar()); }
      } else if (state.mainTab === 'dossier' && (e.key === 'ArrowRight' || e.key === 'ArrowLeft')) {
        const chars = getDossierBook(state.activeBookKey).characters || [];
        const idx = chars.findIndex(c => c.id === currentCharId);
        if (idx === -1) return;
        const next = e.key === 'ArrowRight' ? (idx + 1) % chars.length : (idx + chars.length - 1) % chars.length;
        switchToCharacter(chars[next].id);
      }
    });
  }

  // ==================== 启动 ====================
  bindEvents();
  const coverHint = document.querySelector('#coverCoordText').parentElement.nextElementSibling;
  if (coverHint) coverHint.hidden = true;
  if (!live.dossier.characters.length) {
    ['btn-open-ai-cinema','btn-open-secret-journal','btn-toggle-torch'].forEach(id => {
      const button = document.getElementById(id);
      if (button) { button.disabled = true; button.title = '请先在加工中心生成人物资料'; }
    });
    document.querySelectorAll('#studio-drawer-panel input,#studio-drawer-panel textarea,#studio-drawer-panel select').forEach(control => { control.disabled = true; });
    ['btn-reset-slot','btn-mode-wireframe','btn-reset-layout','btn-export-composite','btn-change-portrait','btn-edit-char'].forEach(id => {
      const control = document.getElementById(id); if(control) {control.disabled = true; control.title = '尚无人物资料';}
    });
  }
  const initDossier = getDossierBook(state.activeBookKey);
  currentCharId = initDossier.characters.length ? initDossier.characters[0].id : '';
  const bus = ensureBookBus(live.bookId);
  const savedChapter = LibraryImmersion.mode === 'source' ? LibraryImmersion.reading.originalChapter : LibraryImmersion.reading.lastChunk;
  bus.chapterIdx = Math.max(0, Math.min(getActiveBook().chapters.length - 1, Number(savedChapter || 1) - 1));
  bus.activeAct = Math.max(1, Math.min(3, Number(bus.activeAct) || 1));
  bus.hasRead = Boolean(savedChapter);
  document.title = `${getActiveBook().title} · 小说沉浸阅读与人物设定页`;
  const initialChapter = getActiveBook().chapters[bus.chapterIdx];
  if (bus.hasRead && initialChapter) bus.activeAct = Math.max(bus.activeAct, initialChapter.actLevel || 1);
  const requestedTab = new URLSearchParams(location.search).get('tab');
  switchMainTab(['cover','reader','dossier','exhibits'].includes(requestedTab) ? requestedTab : 'cover');
  document.getElementById('libraryLoading').hidden = true;
  weatherEngine.start();
});
