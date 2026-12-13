// @ts-check
/* FeedGraph · 全站共享脚本：主题切换、统一顶栏、Toast 与常用工具 */
(function () {
  const THEME_KEY = 'fg_theme';
  const MARK_FG = '<svg viewBox="-108 -108 216 216" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M -37 -44 C 0 -44 2 -6 25 0 M -37 44 C 0 44 2 6 25 0" stroke-width="14"/><circle cx="-55" cy="-44" r="18" stroke-width="14"/><circle cx="-55" cy="44" r="18" stroke-width="14"/><circle cx="49" cy="0" r="24" fill="var(--coin, #A87424)" stroke="none"/></svg>';
  const SUN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';
  const MOON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';

  function getTheme() {
    try {
      const saved = localStorage.getItem(THEME_KEY);
      if (saved === 'dark' || saved === 'light') return saved;
    } catch (_) {}
    return 'light';
  }

  /* 裸 querySelectorAll 只报 Element，而下面要读 .dataset / .title / .onclick：
     断言只写这一处（假定查到的都是 HTML 标签）。 */
  /** @param {string} sel @returns {HTMLElement[]} */
  const all = sel => /** @type {HTMLElement[]} */ (Array.from(document.querySelectorAll(sel)));

  function i18n() {
    return /** @type {any} */ (window).FGI18N;
  }

  /** @param {string} key @param {Record<string, string | number>} [vars] @returns {string} */
  function t(key, vars) {
    const api = i18n();
    return api ? api.t(key, vars) : key;
  }

  function applyTheme(tMode) {
    document.documentElement.setAttribute('data-theme', tMode);
    all('[data-fg-theme]').forEach(btn => {
      btn.innerHTML = tMode === 'dark' ? SUN : MOON;
      btn.title = tMode === 'dark' ? t('theme.to_light') : t('theme.to_dark');
      btn.setAttribute('aria-label', btn.title);
    });
  }

  function toggleTheme() {
    const next = getTheme() === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem(THEME_KEY, next); } catch (_) {}
    applyTheme(next);
  }

  // 立即应用，减少首屏闪烁
  applyTheme(getTheme());

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
  }

  function when(iso) {
    if (!iso) return t('common.never');
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso).slice(0, 16);
    const min = Math.round((Date.now() - d.getTime()) / 60000);
    if (min < 1) return t('common.just_now');
    if (min < 60) return t('common.mins_ago', { n: min });
    if (min < 60 * 24) return t('common.hours_ago', { n: Math.round(min / 60) });
    const api = i18n();
    const loc = api ? api.getLang() : 'zh-CN';
    return d.toLocaleString(loc, { hour12: false }).slice(5, 16);
  }

  async function copy(text) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (_) {}
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.cssText = 'position:fixed;opacity:0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return ok;
    } catch (_) {
      return false;
    }
  }

  let toastEl = null;
  let toastTimer = null;
  function toast(msg, bad = false) {
    if (!toastEl) {
      toastEl = document.createElement('div');
      toastEl.className = 'fg-toast';
      document.body.appendChild(toastEl);
    }
    toastEl.textContent = msg;
    toastEl.className = 'fg-toast ' + (bad ? 'err' : 'ok');
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toastEl.hidden = true; }, bad ? 5000 : 2400);
  }

  function bindThemeButtons() {
    all('[data-fg-theme]').forEach(btn => {
      if (btn.dataset.fgBound) return;
      btn.dataset.fgBound = '1';
      btn.onclick = toggleTheme;
    });
    applyTheme(getTheme());
  }

  function bindLangSelectors() {
    const api = i18n();
    if (!api) return;
    const list = api.locales();
    const cur = api.getLang();
    document.querySelectorAll('[data-fg-lang]').forEach(el => {
      if (!(el instanceof HTMLSelectElement)) return;
      if (!el.dataset.fgBound) {
        el.dataset.fgBound = '1';
        el.innerHTML = list.map(l => `<option value="${esc(l.code)}">${esc(l.native)}</option>`).join('');
        el.onchange = () => api.setLang(el.value);
      }
      el.value = cur;
      el.setAttribute('aria-label', t('nav.lang_label'));
    });
  }

  function mountNav(active) {
    const host = document.getElementById('fg-nav');
    if (!host) return;
    const items = [
      { id: 'graphs', href: '/', key: 'nav.graphs', label: t('nav.graphs') },
      { id: 'feeds', href: '/feeds', key: 'nav.feeds', label: t('nav.feeds') },
      { id: 'settings', href: '/settings', key: 'nav.settings', label: t('nav.settings') },
    ];
    host.className = 'fg-nav';
    host.innerHTML = `<div class="fg-nav-in">
      <a class="fg-brand" href="/"><span class="fg-brand-mark">${MARK_FG}</span><span>FeedGraph</span></a>
      <nav class="fg-links">${items.map(it =>
        `<a href="${it.href}" data-i18n="${it.key}"${it.id === active ? ' class="active"' : ''}>${it.label}</a>`
      ).join('')}</nav>
      <div class="fg-nav-right">
        <select class="fg-lang-sel" data-fg-lang></select>
        <button type="button" class="fg-theme-btn" data-fg-theme></button>
      </div>
    </div>`;
    bindThemeButtons();
    bindLangSelectors();
    if (!document.querySelector('.fg-colophon')) {
      const foot = document.createElement('footer');
      foot.className = 'fg-colophon';
      foot.innerHTML = '<a class="fg-colophon-brand" href="https://inkandcoin.com/" target="_blank" rel="noopener">Ink &amp; Coin Studio</a>';
      document.body.appendChild(foot);
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    const active = document.body && document.body.dataset.nav;
    if (active) mountNav(active);
    bindThemeButtons();
    bindLangSelectors();
    const api = i18n();
    if (api) api.apply(document);
  });

  document.addEventListener('fg:langchange', () => {
    applyTheme(getTheme());
    bindLangSelectors();
  });

  /** @type {any} */ (window).GL =
    { esc, when, copy, toast, getTheme, applyTheme, toggleTheme, mountNav, MARK_FG, t };
})();
