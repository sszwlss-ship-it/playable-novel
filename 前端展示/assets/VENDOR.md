# 需要 vendor 的文件清单

原则见 `文档/依赖与选型原则.md` §一：静态资源可以直接复制进仓库，不算依赖。
本目录下的 `vendor/` 放所有第三方文件，每个都要注明来源与许可。

---

## 1. lucide 图标（必需）

取代已废弃的 `_deprecated/icons.js`。

- **下载**：`https://unpkg.com/lucide@0.460.0/dist/umd/lucide.min.js`
- **放到**：`前端展示/assets/vendor/lucide.min.js`
- **许可**：ISC（可商用、可再分发，保留版权声明即可）
- **大小**：355,975 字节（实测 2026-12-05，原文档估的 120 KB 偏小）
- **状态**：已放入（2026-12-05）
- **用法**：

```html
<script src="./assets/vendor/lucide.min.js"></script>
<i data-lucide="search"></i>
<script>lucide.createIcons();</script>
```

**尺寸收敛**（lucide 没有这个策略，保留自造，约 20 行）：

```js
// 全项目只允许 12 / 16 / 20 / 24
function normalizeIconSizes(root) {
  (root || document).querySelectorAll("[data-lucide]").forEach(function (el) {
    var n = parseInt(el.getAttribute("width") || el.dataset.size || 16, 10);
    var allowed = [12, 16, 20, 24];
    var size = allowed.find(function (a) { return n <= a; }) || 24;
    el.setAttribute("width", size);
    el.setAttribute("height", size);
    el.setAttribute("stroke-width", 1.5);
  });
}
// 在 lucide.createIcons() 之后调用一次
```

**离线校验**：下载后 `grep -c "createIcons" vendor/lucide.min.js` 应大于 0。

---

## 2. three.js r170（开场动画 / 世界页）

- **下载**：`https://unpkg.com/three@0.170.0/build/three.module.min.js` 与 `examples/jsm/` 下 10 个文件
- **放到**：`前端展示/assets/vendor/three/`，**保持 addons 的相对目录结构**（`../shaders/` 必须能解析）
- **许可**：MIT
- **大小**：核心 691,648 字节；addons 合计约 29 KB
- **文件清单**：

```
three.module.min.js
addons/postprocessing/{EffectComposer,Pass,MaskPass,ShaderPass,RenderPass,UnrealBloomPass,OutputPass}.js
addons/shaders/{CopyShader,LuminosityHighPassShader,OutputShader}.js
```

- **用法**：页面用 importmap 映射裸说明符。**importmap 里不许出现 URL**，否则 check_style 判外链：

```html
<script type="importmap">{"imports":{"three":"./assets/vendor/three/three.module.min.js","three/addons/":"./assets/vendor/three/addons/"}}</script>
```

- **约束**：着色器一律内联进 `world3d.js`，不放 `.glsl`（`mimetypes.guess_type` 认不出，会按 octet-stream 下发）。
- **状态**：已放入（2026-12-05）。`three.module.min.js` 自包含无相对 import；10 个 addon 的依赖链已核对齐全。

---

## 3. Tailwind 独立 CLI（✅ 已定：使用）

首页使用 Tailwind v3.4.17 构建本地 CSS，运行时无需联网。

**已接入：本地 CLI 构建**
- **下载**：`https://github.com/tailwindlabs/tailwindcss/releases` 里的 `tailwindcss-windows-x64.exe`（v3.x，约 40 MB，**无需 Node**）
- **放到**：`工具/tailwindcss.exe`（不进 `vendor/`，它是构建期工具不是运行期资源）
- **构建**：`工具\tailwindcss.exe -c tailwind.config.cjs -i 前端展示/assets/tailwind.src.css -o 前端展示/assets/tailwind.build.css --minify`
- **产物进仓库**，页面引 `tailwind.build.css`，**不再引 CDN**
- **许可**：MIT

**路 B（已否决）**：新首页不用 Tailwind 直接写 CSS——等于手写一个 Tailwind 替代品，属于造轮子。

**状态（2026-12-05）：已落地，首页已替换两个 CDN；Tailwind CSS 与 lucide 均从本地加载。**

构建工具来源：`https://github.com/tailwindlabs/tailwindcss/releases/download/v3.4.17/tailwindcss-windows-x64.exe`。修改首页类名后重新运行上述构建命令。

---

## 4. 中文字体（已做子集）

标题依赖 `Noto Serif CJK SC` / `Source Han Serif SC`。Windows 自带 `SimSun`（宋体）可回退，
**不 vendor 也能用**，只是标题观感差一点。

已做（2026-12-05）：思源宋体 subset，只保留页面真正会渲染的字。

- **来源**：`https://github.com/notofonts/noto-cjk`（`Serif/SubsetOTF/SC/NotoSerifSC-{Regular,Bold}.otf`）
- **放到**：`前端展示/assets/vendor/fonts/NotoSerifSC-subset-{regular,bold}.woff2`
- **许可**：SIL OFL 1.1（可商用，需保留许可文件）
- **大小**：771 KB + 810 KB（2900 字）
- **字集**：四本解说正文高频 3500 字 ∪ 结构化数据（人物 / 幕名 / 阵营 / 关键词）∪ 界面文案 ∪ ASCII
- **用法**：`tokens.css` 顶部已加 `@font-face`，family 名沿用 `"Noto Serif CJK SC"`，`--font-serif` 不用改
- **重建**：换书或加新文案后要重建子集，否则新字会掉回 SimSun。脚本 `工具/生图/build_font_subset.py`

---

## 5. 不需要 vendor 的

| 东西 | 为什么 |
|---|---|
| 图标字体 | 不用，lucide 是 SVG |
| jQuery / React / Vue | 原生 JS 够用，五页面的交互复杂度不值得引框架 |
| 图表库 | 关系图是自研四视图，属业务 |
| 日期库 | ISO 8601 + 标准库够用 |
| Flask / FastAPI | `http.server` 够用 |
| Stylelint | 需要 Node，与零依赖冲突；用 `评测/check_style.py` 暂代 |

---

## 6. three.js r128 + GSAP（粒子开屏）

`前端展示/intro.html`（粒子开屏）的运行期依赖。与 §2 的 r170 并存：r170 走 importmap ESM，
r128 走全局 `<script>`，两套互不干扰，**不要互相替换**。

- **来源**
  - `https://cdn.jsdelivr.net/npm/three@0.128.0/build/three.min.js`
  - `https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/shaders/{CopyShader,LuminosityHighPassShader}.js`
  - `https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/postprocessing/{EffectComposer,RenderPass,ShaderPass,UnrealBloomPass}.js`
  - `https://cdn.jsdelivr.net/npm/gsap@3.12.5/dist/gsap.min.js`
- **许可**
  - three r128：MIT（文件头 `SPDX-License-Identifier: MIT`）
  - GSAP 3.12.5：**GreenSock 标准许可，不是 MIT**（文件头写明
    `Subject to the terms at https://gsap.com/standard-license`）。对外分发或商用前先核对该条款。
- **大小**（实测 2026-12-05）
  - `three.min.js` 603,445 字节
  - `examples/js/shaders/CopyShader.js` 606、`LuminosityHighPassShader.js` 1,228
  - `examples/js/postprocessing/EffectComposer.js` 6,271、`RenderPass.js` 1,746、
    `ShaderPass.js` 1,416、`UnrealBloomPass.js` 12,612
  - `gsap.min.js` 72,214
- **放到**：`前端展示/assets/vendor/three-r128/`（保持 `examples/js/...` 相对结构）
  与 `前端展示/assets/vendor/gsap.min.js`
- **用法**（`intro.html` 头部，顺序不能变：后处理脚本依赖全局 `THREE`）

```html
<script src="./assets/vendor/three-r128/three.min.js"></script>
<script src="./assets/vendor/three-r128/examples/js/shaders/CopyShader.js"></script>
<script src="./assets/vendor/three-r128/examples/js/shaders/LuminosityHighPassShader.js"></script>
<script src="./assets/vendor/three-r128/examples/js/postprocessing/EffectComposer.js"></script>
<script src="./assets/vendor/three-r128/examples/js/postprocessing/RenderPass.js"></script>
<script src="./assets/vendor/three-r128/examples/js/postprocessing/ShaderPass.js"></script>
<script src="./assets/vendor/three-r128/examples/js/postprocessing/UnrealBloomPass.js"></script>
<script src="./assets/vendor/gsap.min.js"></script>
```

- **状态**：已放入（2026-12-05）。`intro.html` 里 `typeof THREE.EffectComposer === 'function'`
  有兜底：后处理缺失时退化成页面内的 `createFallbackBloomComposer`，仍能跑。
- **离线校验**：`grep -c "UnrealBloomPass" vendor/three-r128/examples/js/postprocessing/UnrealBloomPass.js` 大于 0；
  `grep -c "GSAP" vendor/gsap.min.js` 大于 0。

## 目录约定

```
前端展示/assets/
├─ tokens.css          自研（设计令牌，产品资产）
├─ components.css      自研（视觉是产品的一部分）
├─ VENDOR.md           本文件
├─ vendor/             ★ 所有第三方文件放这里
│  ├─ lucide.min.js
│  ├─ gsap.min.js      GSAP 3.12.5（粒子开屏）
│  ├─ three/           three.module.min.js + addons/（r170，ESM）
│  ├─ three-r128/      three.min.js + examples/js/（r128，全局，粒子开屏）
│  └─ fonts/           思源宋体子集
└─ _deprecated/
   └─ icons.js         已废弃，仅参考
```

**规矩**：`vendor/` 下的文件**不许改**，要改就在外面包一层。
每个新加的 vendor 文件，必须在本文档里补一节：来源、许可、大小、用法。
