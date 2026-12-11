// content 必须覆盖全部页面：process / reader / settings / world / intro 也用 Tailwind 类，
// 只扫 index.html 会让这些页缺类（字号静默回落 16px）。
module.exports = {
  content: [
    './前端展示/*.html',
    './前端展示/assets/*.js',
    './前端展示/immersive/**/*.{html,js}',
  ],
  theme: { extend: {} },
  plugins: [],
};
