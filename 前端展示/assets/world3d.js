// world3d.js —— 开场动画与世界页共用的 WebGL 场景引擎
//
// 一个 canvas 贯穿两件事：开场（词 → 点云 → 世界）与世界页（三层视差 + 人物 + 地点）。
// 开场是 world.html 的一个模式，不跨页，所以「同一 canvas 继续」与「跨页跳转不加过场」
// 两条规范同时成立。
//
// 依赖：three（vendor）+ EffectComposer / UnrealBloomPass / OutputPass（vendor）。
// 着色器全部内联在这里，不放 .glsl（mimetypes 认不出，会按 octet-stream 下发）。
//
// 颜色一律从 tokens.css 读，不在着色器里写死色值。

import * as THREE from 'three';
import { EffectComposer } from 'three/addons/postprocessing/EffectComposer.js';
import { RenderPass } from 'three/addons/postprocessing/RenderPass.js';
import { ShaderPass } from 'three/addons/postprocessing/ShaderPass.js';
import { UnrealBloomPass } from 'three/addons/postprocessing/UnrealBloomPass.js';
import { OutputPass } from 'three/addons/postprocessing/OutputPass.js';

// ---------------------------------------------------------------- 场景常量

const SCENE_ASPECT = 16 / 9;
const SCENE_W = SCENE_ASPECT;      // 场景平面宽（单位：场景高 = 1）
const SCENE_H = 1;
const FOV = 30;
const FOV_RAD = (FOV / 2) * Math.PI / 180;              // 半视场角，弧度
const PROJ_K = (2 * Math.tan(FOV_RAD)).toFixed(4);      // 投影比例 2·tan(fov/2)，着色器换算像素用
// 相机在 Z0 时，场景平面（高 1）正好铺满视口高度
const Z0 = 1 / (2 * Math.tan(FOV_RAD));

const LAYER_KEYS = ['far', 'mid', 'near'];
const LAYER_Z = { far: -0.6, mid: -0.3, near: 0 };
// 舞台整体上抬：人物站在地面（场景 62%–86% 高度），不抬就被底部船坞挡住
const SCENE_LIFT = 0.2;
// 词图集铺到场景上的比例：小于 1 才不会把首尾的字裁掉
const WORD_SCALE = 0.94;

const TIERS = {
  high: { creation: 450000, ambient: 5200, pixelRatio: 2 },
  mid: { creation: 220000, ambient: 3200, pixelRatio: 1.5 },
  low: { creation: 90000, ambient: 1600, pixelRatio: 1 },
};

// ---------------------------------------------------------------- 工具

/** 从 tokens.css 读颜色，着色器里的色值不许写死。 */
export function readTokens(root) {
  const cs = getComputedStyle(root || document.documentElement);
  const pick = (name, fallback) => {
    const raw = cs.getPropertyValue(name).trim();
    return new THREE.Color(raw || fallback);
  };
  return {
    void: pick('--bg-void', '#000000'),
    skyTop: pick('--sky-top', '#0c1a22'),
    skyBottom: pick('--sky-bottom', '#1e4a55'),
    mist: pick('--mist', '#b9c2cc'),
    ridge: pick('--ridge', '#4a5058'),
    lamp: pick('--lamp', '#ffb765'),
    gold: pick('--gold', '#d4b483'),
    goldLight: pick('--gold-light', '#f3dfc1'),
    pointDim: pick('--point-dim', '#6f5a3c'),
    fontSerif: cs.getPropertyValue('--font-serif').trim() || 'serif',
  };
}

function loadImage(url) {
  return new Promise((resolve) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => resolve(null);          // 单层失败不该整页失败
    img.src = url;
  });
}

function rand(seed) {
  let s = seed >>> 0;
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0;
    return s / 4294967296;
  };
}

// ---------------------------------------------------------------- 着色器

const CREATION_VERT = /* glsl */ `
attribute vec3 aText;
attribute vec3 aWorld;
attribute float aSeed;
attribute float aWord;
attribute float aSize;
attribute float aLum;
attribute float aLayer;

uniform float uTime;
uniform float uTextReveal;
uniform float uGather;
uniform float uBurst;
uniform float uForm;
uniform float uFade;
uniform float uViewH;
uniform float uSizeScale;
uniform float uTextSize;
uniform float uFocusZ;
uniform vec3 uPointer;
uniform float uPointerStrength;

varying float vAlpha;
varying float vLum;
varying float vForm;

void main() {
  // 词云 → 被手聚拢
  vec3 p = aText;
  float g = uGather * (0.5 + 0.5 * aSeed);
  p = mix(p, uPointer, g * 0.78);

  // 爆发：从聚拢处向外炸开
  vec3 dir = normalize(vec3(p.xy, 0.0) + vec3(0.0001, 0.0002, 0.0));
  float spread = (0.35 + 1.5 * aSeed) * uBurst;
  p += dir * spread;
  p.z += (aSeed - 0.5) * 1.1 * uBurst;

  // 长成世界：远山先落，云海次之，道观最后。
  // 延迟上限必须 ≤ 1 - 0.46，否则 uForm=1 时还有粒子没 morph 完，飘在半空成尘雾
  float delay = aLayer * 0.16 + aSeed * 0.22;
  float f = smoothstep(0.0, 1.0, clamp((uForm - delay) / 0.46, 0.0, 1.0));
  p = mix(p, aWorld, f);

  // 手的力场：只在词与爆发阶段生效，长成世界后不干扰构图
  vec2 d = p.xy - uPointer.xy;
  float dist = length(d);
  float pull = uPointerStrength * exp(-dist * dist * 10.0) * (1.0 - f);
  p.xy -= normalize(d + 0.0001) * pull * 0.32;

  vec4 mv = modelViewMatrix * vec4(p, 1.0);
  gl_Position = projectionMatrix * mv;

  float depth = max(0.05, -mv.z);
  float blur = abs(depth - uFocusZ) / max(0.001, uFocusZ);
  // 词阶段用小点；爆发时放大成火星；成形后回落到点云尺寸。
  // 脉冲必须随成形回落，否则爆发后点一直是 2.4 倍，叠在一起直接过曝。
  float phase = max(uBurst, f);
  float pulse = uBurst * (1.0 - f);
  float size = aSize * uSizeScale * mix(uTextSize, 1.0, phase) * (1.0 + pulse * 1.4);
  size *= (1.0 + blur * 5.0);
  gl_PointSize = clamp(size * uViewH / (${PROJ_K} * depth), 1.0, 64.0);

  float wordIn = smoothstep(aWord * 0.8, aWord * 0.8 + 0.2, uTextReveal);
  vAlpha = uFade * mix(wordIn, 1.0, max(uBurst, f)) / (1.0 + blur * 3.0);
  vLum = mix(0.35, aLum, f);
  vForm = f;
}
`;

const CREATION_FRAG = /* glsl */ `
uniform vec3 uColDim;
uniform vec3 uColGold;
uniform vec3 uColLamp;
uniform float uGain;

varying float vAlpha;
varying float vLum;
varying float vForm;

void main() {
  vec2 c = gl_PointCoord - 0.5;
  float r = length(c) * 2.0;
  float disc = smoothstep(1.0, 0.0, r);
  disc *= disc;
  vec3 col = mix(uColDim, uColGold, clamp(vLum * 1.5, 0.0, 1.0));
  col = mix(col, uColLamp, smoothstep(0.7, 1.0, vLum));
  // uGain 压住加法混合的叠加：45 万粒子不压会直接烧成白块。
  // 成形后粒子挤在图层轮廓里，密度更高，再压一档。
  float gain = uGain * mix(1.0, 0.55, vForm);
  gl_FragColor = vec4(col, disc * vAlpha * gain);
}
`;

const AMBIENT_VERT = /* glsl */ `
attribute float aSeed;
attribute float aSize;

uniform float uTime;
uniform float uViewH;
uniform float uSizeScale;
uniform float uFocusZ;
uniform float uWeather;     // 0 晴 1 阴 2 雨 3 霾 4 雪
uniform float uAmount;

varying float vAlpha;
varying float vSeed;
varying float vStreak;
varying float vSnow;

void main() {
  vec3 p = position;
  float t = uTime;
  float w = uWeather;

  // 晴/阴：缓慢上浮的暖尘；霾：几乎不动；雨：快速下落；雪：飘落
  float speedY = 0.035;
  speedY = mix(speedY, 0.012, step(0.5, w));    // 阴
  speedY = mix(speedY, -0.9, step(1.5, w));     // 雨
  speedY = mix(speedY, 0.006, step(2.5, w));    // 霾
  speedY = mix(speedY, -0.11, step(3.5, w));    // 雪
  p.y = mod(p.y + speedY * t * (0.6 + 0.8 * aSeed) + 0.5, 1.0) - 0.5;
  p.x += sin(t * (0.3 + aSeed) + aSeed * 40.0) * 0.012;
  p.x = mod(p.x + 0.5, 1.0) - 0.5;

  vec4 mv = modelViewMatrix * vec4(p, 1.0);
  gl_Position = projectionMatrix * mv;
  float depth = max(0.05, -mv.z);
  float blur = abs(depth - uFocusZ) / max(0.001, uFocusZ);
  gl_PointSize = clamp(aSize * uSizeScale * (1.0 + blur * 6.0) * uViewH / (${PROJ_K} * depth), 1.0, 48.0);

  float twinkle = 0.55 + 0.45 * sin(t * (0.8 + aSeed * 2.0) + aSeed * 90.0);
  vAlpha = uAmount * twinkle / (1.0 + blur * 4.0);
  vSeed = aSeed;
  vStreak = step(1.5, w) * step(w, 2.5);        // 只有雨是竖向细线
  vSnow = step(3.5, w);
}
`;

const AMBIENT_FRAG = /* glsl */ `
uniform vec3 uColGold;
uniform vec3 uColLamp;
uniform vec3 uColMist;

varying float vAlpha;
varying float vSeed;
varying float vStreak;
varying float vSnow;

void main() {
  vec2 c = gl_PointCoord - 0.5;
  float disc = smoothstep(1.0, 0.0, length(c) * 2.0);
  float line = smoothstep(0.16, 0.0, abs(c.x)) * smoothstep(1.0, 0.2, abs(c.y) * 2.0);
  float shape = mix(disc, line, vStreak);
  shape *= shape;
  vec3 col = mix(uColGold, uColLamp, fract(vSeed * 7.0));
  col = mix(col, uColMist, vSnow * 0.85);
  gl_FragColor = vec4(col, shape * vAlpha);
}
`;

const SKY_FRAG = /* glsl */ `
varying vec2 vUv;

uniform vec3 uSkyTop;
uniform vec3 uSkyBottom;
uniform vec3 uMist;
uniform vec3 uLamp;
uniform float uTime;
uniform float uReveal;
uniform float uDim;

float hash(vec2 p) {
  return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453123);
}

void main() {
  vec3 col = mix(uSkyBottom, uSkyTop, smoothstep(0.0, 0.9, vUv.y));

  // 月牙与月晕
  vec2 m = vUv - vec2(0.80, 0.76);
  m.x *= 1.7778;
  float d = length(m);
  float moon = smoothstep(0.036, 0.028, d);
  float bite = smoothstep(0.030, 0.022, length(m - vec2(0.016, 0.008)));
  col += uMist * (moon * (1.0 - bite) * 0.95 + exp(-d * 11.0) * 0.32);

  // 星：稀疏、不闪
  vec2 g = floor(vUv * vec2(240.0, 135.0));
  float star = step(0.9975, hash(g)) * smoothstep(0.5, 0.9, vUv.y);
  col += uMist * star * 0.5;

  // 地平线一线暖光
  col += uLamp * exp(-abs(vUv.y - 0.34) * 18.0) * 0.10;

  col *= (1.0 - uDim);
  gl_FragColor = vec4(col, uReveal);
}
`;

const GLOW_FRAG = /* glsl */ `
varying vec2 vUv;

uniform vec3 uColLamp;
uniform float uTime;
uniform float uOpacity;
uniform float uHot;

void main() {
  vec2 c = (vUv - 0.5) * 2.0;
  c.y *= 2.6;                                   // 压成贴地椭圆
  float d = length(c);
  float core = exp(-d * d * 5.0);
  float ring = smoothstep(0.06, 0.0, abs(d - fract(uTime * 0.33) * 0.9)) * (1.0 - fract(uTime * 0.33));
  float a = (core * (0.55 + 0.45 * uHot) + ring * 0.5) * uOpacity;
  gl_FragColor = vec4(uColLamp, a);
}
`;

const FINAL_SHADER = {
  uniforms: {
    tDiffuse: { value: null },
    uTime: { value: 0 },
    uGrain: { value: 0.045 },
    uVignette: { value: 0.55 },
  },
  vertexShader: /* glsl */ `
    varying vec2 vUv;
    void main() {
      vUv = uv;
      gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
    }
  `,
  fragmentShader: /* glsl */ `
    uniform sampler2D tDiffuse;
    uniform float uTime;
    uniform float uGrain;
    uniform float uVignette;
    varying vec2 vUv;

    float hash(vec2 p) {
      return fract(sin(dot(p, vec2(12.9898, 78.233))) * 43758.5453);
    }

    void main() {
      vec4 c = texture2D(tDiffuse, vUv);
      vec2 q = vUv - 0.5;
      float v = 1.0 - uVignette * smoothstep(0.25, 0.95, length(q) * 1.25);
      float g = hash(vUv * 800.0 + fract(uTime) * 60.0) - 0.5;
      gl_FragColor = vec4(c.rgb * v + g * uGrain, c.a);
    }
  `,
};

// ---------------------------------------------------------------- 词图集

/**
 * 把真词画成一张图集，再按像素采样成粒子目标点。
 * 每个词按自身笔画密度分配粒子，词与词之间天然有疏密。
 */
function buildWordAtlas(words, fontFamily, rnd) {
  const W = 2048;
  const H = 1024;
  const cv = document.createElement('canvas');
  cv.width = W;
  cv.height = H;
  const ctx = cv.getContext('2d', { willReadFrequently: true });
  ctx.clearRect(0, 0, W, H);
  ctx.textBaseline = 'alphabetic';

  const sorted = words.slice().sort((a, b) => b.weight - a.weight);
  const boxes = [];
  let x = 56;
  let y = 48;
  let rowH = 0;
  for (const w of sorted) {
    // 长词自动降字号，否则十几个字的幕名会把屏幕占满
    const size = Math.round(Math.min(16 + 40 * w.weight, 620 / Math.max(2, w.text.length)));
    const weight = w.weight > 0.55 ? 700 : 400;
    ctx.font = `${weight} ${size}px ${fontFamily}`;
    const tw = ctx.measureText(w.text).width;
    if (x + tw > W - 56) {
      x = 56;
      y += rowH + 26;
      rowH = 0;
    }
    if (y + size > H - 32) break;              // 放不下就停，不硬塞
    // 行内上下错落一点，别排成一条条横带
    const jitter = (rnd() - 0.5) * rowH * 0.5;
    ctx.fillStyle = '#ffffff';
    ctx.fillText(w.text, x, y + size * 0.86 + jitter);
    boxes.push({
      x: Math.floor(x), y: Math.floor(y + jitter - size * 0.1),
      w: Math.ceil(tw), h: Math.ceil(size * 1.3), word: w.text,
    });
    x += tw + 44;
    rowH = Math.max(rowH, size);
  }

  // 每个词单独取像素：词与词之间的粒子疏密天然跟着笔画走
  const groups = [];
  for (const b of boxes) {
    const data = ctx.getImageData(b.x, b.y, b.w, b.h).data;
    const list = [];
    for (let j = 0; j < b.h; j++) {
      for (let i = 0; i < b.w; i++) {
        if (data[(j * b.w + i) * 4 + 3] > 140) list.push([b.x + i, b.y + j]);
      }
    }
    if (list.length) groups.push({ box: b, list });
  }
  // 只保留真正用到的高度：图集是 2:1，直接铺到 16:9 的平面上会把字纵向拉伸，
  // 而且底部大片空白会把词挤到屏幕上半截
  const usedH = Math.min(H, Math.max(64, y + rowH + 32));
  const out = document.createElement('canvas');
  out.width = W;
  out.height = usedH;
  out.getContext('2d').drawImage(cv, 0, 0);
  return { W, H, usedH, groups, canvas: out };
}

// ---------------------------------------------------------------- 引擎

export function createWorld(opts) {
  const {
    canvas,
    assetsBase,              // 例如 './assets/world/九霄问道录/'
    world,                  // world.json
    words,                  // [{text, weight}]
    tokens,
    tier = 'high',
  } = opts;

  const T = tokens || readTokens();
  const Q = TIERS[tier] || TIERS.high;
  const rnd = rand(20261205);

  const renderer = new THREE.WebGLRenderer({ canvas, antialias: false, powerPreference: 'high-performance' });
  renderer.setClearColor(T.void, 1);
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.info.autoReset = false;          // 一帧里多趟渲染，手动重置才能拿到整帧统计

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(FOV, 16 / 9, 0.05, 60);
  camera.position.set(0, 0, Z0);

  const root = new THREE.Group();          // 场景整体，cover 缩放挂在这里
  scene.add(root);

  // 舞台组：图层、雾带、人物、地点、粒子都在这里，整体上抬给底部船坞让位
  const stageGroup = new THREE.Group();
  stageGroup.position.y = SCENE_LIFT;
  root.add(stageGroup);

  const uniforms = {
    uTime: { value: 0 },
    uPixelRatio: { value: Q.pixelRatio },
    uViewH: { value: 900 },
    uSizeScale: { value: 1 },
    uTextSize: { value: 0.55 },
    uGain: { value: 0.25 },
    uFocusZ: { value: Z0 },
    uPointer: { value: new THREE.Vector3(0, 0, 0) },
    uPointerStrength: { value: 0 },
    uTextReveal: { value: 0 },
    uGather: { value: 0 },
    uBurst: { value: 0 },
    uForm: { value: 0 },
    uFade: { value: 1 },
    uWeather: { value: 0 },
    uAmount: { value: 0 },
    uReveal: { value: 0 },
    uDim: { value: 0 },
    uColDim: { value: T.pointDim },
    uColGold: { value: T.gold },
    uColLamp: { value: T.lamp },
    uColMist: { value: T.mist },
    uSkyTop: { value: T.skyTop },
    uSkyBottom: { value: T.skyBottom },
  };

  const state = {
    pointer: { x: 0, y: 0, down: false },
    hover: null,
    motion: true,
    paused: false,
    quality: 0,
    frameAvg: 16,
    frames: 0,
    last: 0,
    raf: 0,
    camZoom: 1,
    camZoomTarget: 1,
    focus: { x: 0, y: 0, tx: 0, ty: 0 },
    disposed: false,
  };

  // ---------- 天空 ----------
  const skyMat = new THREE.ShaderMaterial({
    uniforms: {
      uSkyTop: uniforms.uSkyTop,
      uSkyBottom: uniforms.uSkyBottom,
      uMist: uniforms.uColMist,
      uLamp: uniforms.uColLamp,
      uTime: uniforms.uTime,
      uReveal: uniforms.uReveal,
      uDim: uniforms.uDim,
    },
    vertexShader: 'varying vec2 vUv; void main(){ vUv = uv; gl_Position = projectionMatrix * modelViewMatrix * vec4(position,1.0); }',
    fragmentShader: SKY_FRAG,
    depthWrite: false,
    transparent: true,
  });
  const sky = new THREE.Mesh(new THREE.PlaneGeometry(1, 1), skyMat);
  sky.position.z = -3;
  sky.renderOrder = -10;
  root.add(sky);

  // ---------- 场景层（图片） ----------
  const layers = {};
  const layerMats = {};

  // ---------- 雾带（层与层之间） ----------
  const fogMats = [];
  function makeFog(z, y, h, opacity) {
    const mat = new THREE.ShaderMaterial({
      uniforms: {
        uColMist: uniforms.uColMist,
        uTime: uniforms.uTime,
        uOpacity: { value: opacity },
        uReveal: uniforms.uReveal,
      },
      vertexShader: 'varying vec2 vUv; void main(){ vUv = uv; gl_Position = projectionMatrix * modelViewMatrix * vec4(position,1.0); }',
      fragmentShader: /* glsl */ `
        varying vec2 vUv;
        uniform vec3 uColMist;
        uniform float uTime;
        uniform float uOpacity;
        uniform float uReveal;
        void main() {
          float band = smoothstep(0.0, 0.45, vUv.y) * smoothstep(1.0, 0.55, vUv.y);
          float drift = 0.75 + 0.25 * sin(vUv.x * 9.0 + uTime * 0.12);
          gl_FragColor = vec4(uColMist, band * drift * uOpacity * uReveal);
        }
      `,
      transparent: true,
      depthWrite: false,
    });
    const s = (Z0 - z) / Z0;
    const mesh = new THREE.Mesh(new THREE.PlaneGeometry(SCENE_W * s * 1.25, h), mat);
    mesh.position.set(0, y, z);
    stageGroup.add(mesh);
    fogMats.push(mat);
    return mesh;
  }
  makeFog(-0.45, -0.18, 0.34, 0.42);
  makeFog(-0.15, -0.26, 0.26, 0.34);

  // ---------- 人物 ----------
  const cast = [];
  const castGroup = new THREE.Group();
  stageGroup.add(castGroup);

  // ---------- 地点光晕 ----------
  const places = [];
  const placeGroup = new THREE.Group();
  stageGroup.add(placeGroup);

  // ---------- 粒子 ----------
  let creation = null;
  let ambient = null;
  let creationGeo = null;
  let wordPlane = null;
  let wordMat = null;

  function buildCreation(textAtlas, layerSamples) {
    const N = Q.creation;
    const aText = new Float32Array(N * 3);
    const aWorld = new Float32Array(N * 3);
    const aSeed = new Float32Array(N);
    const aWord = new Float32Array(N);
    const aSize = new Float32Array(N);
    const aLum = new Float32Array(N);
    const aLayer = new Float32Array(N);

    // 词图集铺到场景上的尺寸：宽度固定，高度按实际用高保持比例
    const pw = SCENE_W * WORD_SCALE;
    const ph = pw * textAtlas.usedH / textAtlas.W;

    const totalText = textAtlas.groups.reduce((s, g) => s + g.list.length, 0) || 1;
    const totalWorld = layerSamples.reduce((s, l) => s + l.list.length, 0) || 1;

    let idx = 0;
    for (let gi = 0; gi < textAtlas.groups.length && idx < N; gi++) {
      const grp = textAtlas.groups[gi];
      const share = Math.max(1, Math.round(N * 0.5 * grp.list.length / totalText));
      const wordIdx = textAtlas.groups.length > 1 ? gi / (textAtlas.groups.length - 1) : 0;
      for (let k = 0; k < share && idx < N; k++, idx++) {
        const px = grp.list[Math.floor(rnd() * grp.list.length)];
        aText[idx * 3] = (px[0] / textAtlas.W - 0.5) * pw + (rnd() - 0.5) * 0.004;
        // 减去 SCENE_LIFT：粒子在舞台组里会被上抬，词云本身不该跟着抬
        aText[idx * 3 + 1] = (0.5 - px[1] / textAtlas.usedH) * ph - SCENE_LIFT + (rnd() - 0.5) * 0.004;
        aText[idx * 3 + 2] = (rnd() - 0.5) * 0.16;
        aWord[idx] = wordIdx;
      }
    }
    // 剩下的粒子直接补到词云里，避免浪费
    while (idx < N) {
      const grp = textAtlas.groups[Math.floor(rnd() * textAtlas.groups.length)] || { list: [[0, 0]] };
      const px = grp.list[Math.floor(rnd() * grp.list.length)];
      aText[idx * 3] = (px[0] / textAtlas.W - 0.5) * pw;
      aText[idx * 3 + 1] = (0.5 - px[1] / textAtlas.usedH) * ph - SCENE_LIFT;
      aText[idx * 3 + 2] = (rnd() - 0.5) * 0.16;
      aWord[idx] = rnd();
      idx++;
    }

    // 世界点云：按亮度拒绝采样，远层先落
    let wi = 0;
    for (let li = 0; li < layerSamples.length; li++) {
      const L = layerSamples[li];
      const share = Math.round(N * 0.5 * L.list.length / totalWorld);
      for (let k = 0; k < share && wi < N; k++, wi++) {
        const s = L.list[Math.floor(rnd() * L.list.length)];
        aWorld[wi * 3] = s[0];
        aWorld[wi * 3 + 1] = s[1];
        aWorld[wi * 3 + 2] = s[2];
        aLum[wi] = s[3];
        aLayer[wi] = li;
      }
    }
    while (wi < N) {
      const li = Math.floor(rnd() * layerSamples.length);
      const L = layerSamples[li];
      const s = L.list[Math.floor(rnd() * L.list.length)] || [0, 0, 0, 0];
      aWorld[wi * 3] = s[0];
      aWorld[wi * 3 + 1] = s[1];
      aWorld[wi * 3 + 2] = s[2];
      aLum[wi] = s[3];
      aLayer[wi] = li;
      wi++;
    }

    for (let i = 0; i < N; i++) {
      aSeed[i] = rnd();
      aSize[i] = 0.0016 + rnd() * 0.0022;      // 约 1.3–3 像素（856 高的缓冲下）
    }

    creationGeo = new THREE.BufferGeometry();
    creationGeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array(N * 3), 3));
    creationGeo.setAttribute('aText', new THREE.BufferAttribute(aText, 3));
    creationGeo.setAttribute('aWorld', new THREE.BufferAttribute(aWorld, 3));
    creationGeo.setAttribute('aSeed', new THREE.BufferAttribute(aSeed, 1));
    creationGeo.setAttribute('aWord', new THREE.BufferAttribute(aWord, 1));
    creationGeo.setAttribute('aSize', new THREE.BufferAttribute(aSize, 1));
    creationGeo.setAttribute('aLum', new THREE.BufferAttribute(aLum, 1));
    creationGeo.setAttribute('aLayer', new THREE.BufferAttribute(aLayer, 1));
    creationGeo.boundingSphere = new THREE.Sphere(new THREE.Vector3(), 6);

    const mat = new THREE.ShaderMaterial({
      uniforms: {
        uTime: uniforms.uTime,
        uTextReveal: uniforms.uTextReveal,
        uGather: uniforms.uGather,
        uBurst: uniforms.uBurst,
        uForm: uniforms.uForm,
        uFade: uniforms.uFade,
        uViewH: uniforms.uViewH,
        uSizeScale: uniforms.uSizeScale,
        uTextSize: uniforms.uTextSize,
        uGain: uniforms.uGain,
        uFocusZ: uniforms.uFocusZ,
        uPointer: uniforms.uPointer,
        uPointerStrength: uniforms.uPointerStrength,
        uColDim: uniforms.uColDim,
        uColGold: uniforms.uColGold,
        uColLamp: uniforms.uColLamp,
      },
      vertexShader: CREATION_VERT,
      fragmentShader: CREATION_FRAG,
      transparent: true,
      depthWrite: false,
      blending: THREE.AdditiveBlending,
    });
    creation = new THREE.Points(creationGeo, mat);
    creation.frustumCulled = false;
    creation.renderOrder = 20;
    stageGroup.add(creation);
  }

  function buildAmbient() {
    const N = Q.ambient;
    const pos = new Float32Array(N * 3);
    const seed = new Float32Array(N);
    const size = new Float32Array(N);
    for (let i = 0; i < N; i++) {
      pos[i * 3] = (rnd() - 0.5) * SCENE_W * 1.2;
      pos[i * 3 + 1] = (rnd() - 0.5) * SCENE_H * 1.2;
      pos[i * 3 + 2] = -0.5 + rnd() * 1.1;
      seed[i] = rnd();
      size[i] = 0.002 + rnd() * 0.004;          // 约 2–5 像素
    }
    const geo = new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.BufferAttribute(pos, 3));
    geo.setAttribute('aSeed', new THREE.BufferAttribute(seed, 1));
    geo.setAttribute('aSize', new THREE.BufferAttribute(size, 1));
    geo.boundingSphere = new THREE.Sphere(new THREE.Vector3(), 6);
    const mat = new THREE.ShaderMaterial({
      uniforms: {
        uTime: uniforms.uTime,
        uViewH: uniforms.uViewH,
        uSizeScale: uniforms.uSizeScale,
        uFocusZ: uniforms.uFocusZ,
        uWeather: uniforms.uWeather,
        uAmount: uniforms.uAmount,
        uColGold: uniforms.uColGold,
        uColLamp: uniforms.uColLamp,
        uColMist: uniforms.uColMist,
      },
      vertexShader: AMBIENT_VERT,
      fragmentShader: AMBIENT_FRAG,
      transparent: true,
      depthWrite: false,
      blending: THREE.AdditiveBlending,
    });
    ambient = new THREE.Points(geo, mat);
    ambient.frustumCulled = false;
    ambient.renderOrder = 18;
    stageGroup.add(ambient);
  }

  // ---------- 后期 ----------
  const composer = new EffectComposer(renderer);
  const renderPass = new RenderPass(scene, camera);
  composer.addPass(renderPass);
  const bloom = new UnrealBloomPass(new THREE.Vector2(1280, 720), 0.6, 0.7, 0.7);
  composer.addPass(bloom);
  composer.addPass(new OutputPass());
  const finalPass = new ShaderPass(FINAL_SHADER);
  composer.addPass(finalPass);

  // ---------- 尺寸 ----------
  function resize() {
    const cw = canvas.clientWidth || window.innerWidth;
    const ch = canvas.clientHeight || window.innerHeight;
    const pr = Math.min(window.devicePixelRatio || 1, uniforms.uPixelRatio.value);
    // 缓冲尺寸必须是整数。视口落在小数像素时（实测 856.5），composer 的渲染目标
    // 尺寸会带小数，FBO 不完整，所有绘制被丢弃 —— 表现就是整屏黑。
    const bw = Math.max(1, Math.floor(cw * pr));
    const bh = Math.max(1, Math.floor(ch * pr));
    renderer.setPixelRatio(1);
    renderer.setSize(bw, bh, false);
    composer.setPixelRatio(1);
    composer.setSize(bw, bh);
    uniforms.uViewH.value = bh;
    camera.aspect = bw / bh;
    camera.updateProjectionMatrix();
    // cover：宽屏时整体放大，保证不露黑边
    const cover = Math.max(1, camera.aspect / SCENE_ASPECT);
    root.scale.setScalar(cover);
    const s = (Z0 + 3) / Z0;
    sky.scale.set(SCENE_W * s * 1.4, SCENE_H * s * 1.4, 1);
    uniforms.uSizeScale.value = Math.max(0.75, Math.min(1.6, bh / 900));
  }

  // ---------- 加载 ----------
  async function load() {
    const base = assetsBase;
    // 迁移保留：绝对路径（/graphs/xxx 之类）不能拼 base，否则变成 /base//graphs/xxx
    const assetUrl = (value) => value.startsWith('/') ? value : base + value;
    const names = world.layers || {};
    const imgs = {};
    await Promise.all(LAYER_KEYS.map(async (k) => {
      if (!names[k]) return;
      imgs[k] = await loadImage(assetUrl(names[k]));
    }));
    await Promise.all((world.cast || []).map(async (c) => {
      if (c.portrait && [c.x, c.y, c.scale].every(Number.isFinite)) {
        c._img = await loadImage(assetUrl(c.portrait));
      }
    }));
    await Promise.all((world.places || []).map(async (p) => {
      if (p.image) p._img = await loadImage(assetUrl(p.image));
    }));

    // 图片层
    for (const k of LAYER_KEYS) {
      const img = imgs[k];
      if (!img) continue;
      const z = LAYER_Z[k];
      const s = (Z0 - z) / Z0;
      const tex = new THREE.Texture(img);
      tex.colorSpace = THREE.SRGBColorSpace;
      tex.needsUpdate = true;
      const mat = new THREE.MeshBasicMaterial({
        map: tex, transparent: true, depthWrite: false, opacity: 0,
      });
      const mesh = new THREE.Mesh(new THREE.PlaneGeometry(SCENE_W * s, SCENE_H * s), mat);
      mesh.position.z = z;
      mesh.renderOrder = k === 'far' ? 1 : k === 'mid' ? 3 : 5;
      stageGroup.add(mesh);
      layers[k] = mesh;
      layerMats[k] = mat;
    }

    // 人物
    for (const c of world.cast || []) {
      if (!c._img) continue;
      const tex = new THREE.Texture(c._img);
      tex.colorSpace = THREE.SRGBColorSpace;
      tex.needsUpdate = true;
      const h = c.scale;
      const w = h * (c._img.width / c._img.height);
      const mat = new THREE.MeshBasicMaterial({ map: tex, transparent: true, depthWrite: false, opacity: 0 });
      const mesh = new THREE.Mesh(new THREE.PlaneGeometry(w, h), mat);
      mesh.position.set((c.x - 0.5) * SCENE_W, (0.5 - c.y) * SCENE_H + h / 2, 0.06);
      mesh.renderOrder = 8;
      castGroup.add(mesh);

      const shadowMat = new THREE.MeshBasicMaterial({
        color: T.void, transparent: true, depthWrite: false, opacity: 0,
      });
      const shadow = new THREE.Mesh(new THREE.CircleGeometry(1, 24), shadowMat);
      shadow.scale.set(w * 0.42, w * 0.1, 1);
      shadow.position.set(mesh.position.x, mesh.position.y - h / 2 + 0.004, 0.055);
      shadow.renderOrder = 7;
      castGroup.add(shadow);

      cast.push({ data: c, mesh, mat, shadowMat, baseScale: 1, hot: 0 });
    }

    // 地点光晕
    for (const p of world.places || []) {
      // 迁移保留：坐标缺失的地点跳过，否则 ShaderMaterial 会拿到 NaN 崩掉
      if (![p.x, p.y].every(Number.isFinite)) continue;
      const mat = new THREE.ShaderMaterial({
        uniforms: {
          uColLamp: uniforms.uColLamp,
          uTime: uniforms.uTime,
          uOpacity: { value: 0 },
          uHot: { value: 0 },
        },
        vertexShader: 'varying vec2 vUv; void main(){ vUv = uv; gl_Position = projectionMatrix * modelViewMatrix * vec4(position,1.0); }',
        fragmentShader: GLOW_FRAG,
        transparent: true,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
      });
      const mesh = new THREE.Mesh(new THREE.PlaneGeometry(0.2, 0.2), mat);
      mesh.position.set((p.x - 0.5) * SCENE_W, (0.5 - p.y) * SCENE_H, 0.05);
      mesh.renderOrder = 9;
      placeGroup.add(mesh);
      places.push({ data: p, mesh, mat, hot: 0 });
    }

    // 词图集（字体没就绪就先用回退字体，不能卡住开场）
    try {
      await Promise.race([
        document.fonts.load(`700 48px ${T.fontSerif}`),
        new Promise((r) => setTimeout(r, 1200)),
      ]);
    } catch (e) { /* 字体加载失败就用回退字体 */ }
    const atlas = buildWordAtlas(words || [{ text: world.title || '穿书', weight: 1 }], T.fontSerif, rnd);

    // 清晰的文字平面：字形靠它才读得出来，粒子只负责「从字里扬起」。
    // 粒子点太小（1px 级），单靠粒子拼字在缩放后会糊成噪点。
    if (atlas.canvas) {
      const tex = new THREE.CanvasTexture(atlas.canvas);
      tex.colorSpace = THREE.SRGBColorSpace;
      tex.needsUpdate = true;
      wordMat = new THREE.MeshBasicMaterial({
        map: tex, color: T.goldLight, transparent: true, depthWrite: false, opacity: 0,
      });
      const pw = SCENE_W * WORD_SCALE;
      const ph = pw * atlas.usedH / atlas.W;
      const plane = new THREE.Mesh(new THREE.PlaneGeometry(pw, ph), wordMat);
      // 词云不跟舞台上抬，否则顶部几行会被抬出屏幕
      plane.position.set(0, -SCENE_LIFT, 0.02);
      plane.renderOrder = 15;
      stageGroup.add(plane);
      wordPlane = plane;
    }

    // 世界点云采样：只取亮度，色相由令牌给
    const samples = [];
    for (const k of LAYER_KEYS) {
      const img = imgs[k];
      if (!img) continue;
      const cw = 512;
      const ch = 288;
      const cv = document.createElement('canvas');
      cv.width = cw;
      cv.height = ch;
      const ctx = cv.getContext('2d', { willReadFrequently: true });
      ctx.drawImage(img, 0, 0, cw, ch);
      const data = ctx.getImageData(0, 0, cw, ch).data;
      const z = LAYER_Z[k];
      const s = (Z0 - z) / Z0;
      const list = [];
      for (let y = 0; y < ch; y++) {
        for (let x = 0; x < cw; x++) {
          const i = (y * cw + x) * 4;
          const a = data[i + 3];
          if (a < 60) continue;
          const lum = (data[i] * 0.299 + data[i + 1] * 0.587 + data[i + 2] * 0.114) / 255;
          if (rnd() > lum * 0.9 + 0.1) continue;      // 亮度拒绝采样
          list.push([
            (x / cw - 0.5) * SCENE_W * s,
            (0.5 - y / ch) * SCENE_H * s,
            z + (rnd() - 0.5) * 0.05,
            lum,
          ]);
        }
      }
      if (list.length) samples.push({ key: k, list });
    }

    buildCreation(atlas, samples);
    buildAmbient();
    resize();
    return { layers: Object.keys(layers).length, cast: cast.length, places: places.length };
  }

  // ---------- 帧循环 ----------
  const frameCbs = [];
  function tick(now) {
    if (state.disposed) return;
    state.raf = requestAnimationFrame(tick);
    const dt = state.last ? Math.min(64, now - state.last) : 16;
    state.last = now;
    if (!state.paused) {
      state.frameAvg = state.frameAvg * 0.95 + dt * 0.05;
      if (state.motion) uniforms.uTime.value += dt / 1000;
    }

    // 帧率保护：先降像素比，再减粒子，最后关辉光
    state.frames++;
    if (state.frames > 90 && state.frameAvg > 22 && state.quality < 4) {
      state.quality++;
      state.frames = 0;
      if (state.quality === 1) uniforms.uPixelRatio.value = 1.5;
      else if (state.quality === 2) uniforms.uPixelRatio.value = 1;
      else if (state.quality === 3 && creationGeo) creationGeo.setDrawRange(0, Math.floor(Q.creation * 0.55));
      else if (state.quality === 4) bloom.enabled = false;
      resize();
    }

    // 相机：视差 + 推镜 + 聚焦
    const px = state.pointer.x;
    const py = state.pointer.y;
    const k = state.motion ? 1 : 0;
    state.camZoom += (state.camZoomTarget - state.camZoom) * 0.08;
    state.focus.x += (state.focus.tx - state.focus.x) * 0.07;
    state.focus.y += (state.focus.ty - state.focus.y) * 0.07;
    camera.position.set(
      px * 0.085 * k + state.focus.x,
      py * 0.05 * k + state.focus.y,
      Z0 * state.camZoom
    );
    camera.lookAt(state.focus.x * 0.6, state.focus.y * 0.6, -0.1);

    // 力场强度：按住才是「创造」，空闲时只留一点牵引
    const targetPull = state.pointer.down ? 1 : 0.05;
    uniforms.uPointerStrength.value += (targetPull - uniforms.uPointerStrength.value) * 0.1;

    // 人物与地点的悬停反馈
    for (const c of cast) {
      const hot = state.hover && state.hover.kind === 'cast' && state.hover.id === c.data.id ? 1 : 0;
      c.hot += (hot - c.hot) * 0.12;
      const s = 1 + c.hot * 0.06;
      c.mesh.scale.setScalar(s);
      c.mat.opacity = uniforms.uReveal.value * (0.82 + c.hot * 0.18);
      c.shadowMat.opacity = uniforms.uReveal.value * 0.34;
    }
    for (const p of places) {
      const hot = state.hover && state.hover.kind === 'place' && state.hover.id === p.data.id ? 1 : 0;
      p.hot += (hot - p.hot) * 0.12;
      p.mat.uniforms.uOpacity.value = uniforms.uReveal.value * (0.55 + p.hot * 0.45);
      p.mat.uniforms.uHot.value = p.hot;
      p.mesh.scale.setScalar(1 + p.hot * 0.4);
    }
    for (const k2 of LAYER_KEYS) {
      if (layerMats[k2]) layerMats[k2].opacity = uniforms.uReveal.value;
    }

    uniforms.uPointer.value.set(px * SCENE_W * 0.5, py * SCENE_H * 0.5, 0);
    finalPass.uniforms.uTime.value = uniforms.uTime.value;
    renderer.info.reset();
    composer.render();

    for (const cb of frameCbs) cb();
  }

  // ---------- 对外接口 ----------
  const api = {
    three: THREE,
    camera,
    load,
    start() {
      resize();
      if (!state.raf) state.raf = requestAnimationFrame(tick);
    },
    stop() {
      if (state.raf) cancelAnimationFrame(state.raf);
      state.raf = 0;
    },
    /** 归一化指针：x、y ∈ [-1, 1]，y 向上为正。 */
    setPointer(x, y, down) {
      state.pointer.x = x;
      state.pointer.y = y;
      state.pointer.down = !!down;
    },
    /** 开场时间轴：0–1 的七个阶段量，由 world.html 按时间推进。 */
    setIntro(p) {
      uniforms.uTextReveal.value = p.textReveal;
      uniforms.uGather.value = p.gather;
      uniforms.uBurst.value = p.burst;
      uniforms.uForm.value = p.form;
      uniforms.uFade.value = p.fade;
      uniforms.uReveal.value = p.reveal;
      uniforms.uAmount.value = p.ambient;
      uniforms.uDim.value = p.dim || 0;
      if (wordMat) wordMat.opacity = p.words || 0;
      state.camZoomTarget = p.zoom || 1;
    },
    setWeather(i) { uniforms.uWeather.value = i; },
    setHover(target) { state.hover = target; },
    setFocus(x, y) { state.focus.tx = x; state.focus.ty = y; },
    setMotion(on) { state.motion = !!on; },
    setPaused(on) { state.paused = !!on; },
    onFrame(cb) { frameCbs.push(cb); },
    /** 场景坐标 → 屏幕像素，给 DOM 叠层定位用。 */
    project(x, y, z) {
      const v = new THREE.Vector3((x - 0.5) * SCENE_W, (0.5 - y) * SCENE_H, z || 0);
      stageGroup.localToWorld(v);
      v.project(camera);
      const w = canvas.clientWidth;
      const h = canvas.clientHeight;
      return { x: (v.x * 0.5 + 0.5) * w, y: (-v.y * 0.5 + 0.5) * h };
    },
    get cast() { return cast; },
    get places() { return places; },
    /** 诊断快照，给 ?debug=1 面板用。 */
    debug() {
      const gl = renderer.getContext();
      const dbg = gl.getExtension('WEBGL_debug_renderer_info');
      return {
        lost: gl.isContextLost(),
        calls: renderer.info.render.calls,
        points: renderer.info.render.points,
        triangles: renderer.info.render.triangles,
        quality: state.quality,
        frameAvg: Math.round(state.frameAvg),
        zoom: Number(state.camZoom.toFixed(2)),
        reveal: Number(uniforms.uReveal.value.toFixed(2)),
        textReveal: Number(uniforms.uTextReveal.value.toFixed(2)),
        form: Number(uniforms.uForm.value.toFixed(2)),
        fade: Number(uniforms.uFade.value.toFixed(2)),
        layers: Object.keys(layers).length,
        cast: cast.length,
        places: places.length,
        particles: creationGeo ? creationGeo.attributes.position.count : 0,
        drawn: creationGeo ? String(creationGeo.drawRange.count) : '0',
        buffer: [canvas.width, canvas.height],
        bloom: bloom.enabled,
        extFloat: !!gl.getExtension('EXT_color_buffer_float'),
        extHalfFloat: !!gl.getExtension('EXT_color_buffer_half_float'),
        glError: gl.getError(),
        glVersion: gl.getParameter(gl.VERSION),
        glRenderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : 'n/a',
        rtType: composer.renderTarget1.texture.type,
        rtSize: [composer.renderTarget1.width, composer.renderTarget1.height],
        z0: String(Z0),
        camZoomRaw: String(state.camZoom),
        camZoomTargetRaw: String(state.camZoomTarget),
        camPosRaw: camera.position.toArray().map(String).join(','),
        pointerRaw: [String(state.pointer.x), String(state.pointer.y)],
        focusRaw: [String(state.focus.x), String(state.focus.y)],
      };
    },
    /** 诊断：绕过后期管线，直接把场景画到屏幕。 */
    debugDirect() {
      renderer.setRenderTarget(null);
      renderer.render(scene, camera);
    },
    /**
     * 诊断探针：同一任务内「清成红 → 画场景 → 读像素」。
     * 必须在渲染后立刻读，否则 preserveDrawingBuffer=false 会把缓冲清掉，读到的全是 0。
     */
    debugProbe() {
      renderer.setRenderTarget(null);
      renderer.setClearColor(0xff0000, 1);
      renderer.clear();
      renderer.render(scene, camera);
      const gl = renderer.getContext();
      const read = (fx, fy) => {
        const px = new Uint8Array(4);
        gl.readPixels(Math.floor(canvas.width * fx), Math.floor(canvas.height * fy), 1, 1,
          gl.RGBA, gl.UNSIGNED_BYTE, px);
        return Array.from(px);
      };
      const out = {
        center: read(0.5, 0.5),
        sky: read(0.8, 0.9),
        bottom: read(0.5, 0.1),
        sceneChildren: scene.children.length,
        rootChildren: root.children.length,
        layers: LAYER_KEYS.map((k) => {
          const m = layers[k];
          if (!m) return k + ': none';
          const img = m.material.map && m.material.map.image;
          return k + ': opacity=' + m.material.opacity.toFixed(2)
            + ' visible=' + m.visible
            + ' img=' + (img ? img.width + 'x' + img.height : 'none')
            + ' pos=' + m.position.toArray().map((v) => v.toFixed(2)).join(',')
            + ' scale=' + m.scale.toArray().map((v) => v.toFixed(2)).join(',');
        }),
        camera: camera.position.toArray().map((v) => v.toFixed(2)).join(','),
        rootScale: root.scale.x.toFixed(3),
        reveal: uniforms.uReveal.value,
      };
      renderer.setClearColor(T.void, 1);
      return out;
    },
    dispose() {
      state.disposed = true;
      api.stop();
      renderer.dispose();
    },
  };

  window.addEventListener('resize', resize);
  canvas.addEventListener('webglcontextlost', (e) => { e.preventDefault(); api.stop(); });

  return api;
}
