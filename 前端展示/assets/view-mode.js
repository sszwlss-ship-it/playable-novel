/* 阅读界面默认隐藏制作诊断；三页共用同一用户选择。 */
(() => {
  const key = 'library-view-mode';
  let mode = 'reader';
  try { if (localStorage.getItem(key) === 'production') mode = 'production'; } catch (_) {}
  const style = document.createElement('style');
  style.textContent = `
    [hidden]{display:none!important}
    html[data-view-mode="reader"] [data-production-only],
    html[data-view-mode="production"] [data-reader-only]{display:none!important}
    #viewModeToggle{position:fixed;bottom:18px;left:18px;z-index:100;
      padding:7px 12px;border:1px solid #d4b48366;border-radius:18px;
      color:#f3dfc1;background:#10151fee;font:12px system-ui;cursor:pointer}
  `;
  document.head.appendChild(style);
  function apply() {
    document.documentElement.dataset.viewMode = mode;
    const button = document.getElementById('viewModeToggle');
    if (button) {
      button.textContent = mode === 'reader' ? '阅读模式 · 切换制作' : '制作模式 · 切换阅读';
      button.setAttribute('aria-pressed', String(mode === 'production'));
    }
  }
  window.ViewMode = { isProduction: () => mode === 'production' };
  apply();
  document.addEventListener('DOMContentLoaded', () => {
    const button = document.createElement('button');
    button.type = 'button';
    button.id = 'viewModeToggle';
    button.addEventListener('click', () => {
      mode = mode === 'reader' ? 'production' : 'reader';
      try { localStorage.setItem(key, mode); } catch (_) {}
      apply();
      window.dispatchEvent(new Event('viewmodechange'));
    });
    document.body.appendChild(button);
    apply();
  });
})();
