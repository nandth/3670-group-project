/* Shared helpers: theme, nav, toasts, formatting */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const fmtBytes = n => n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(2)} MB`;
const fmtNum = n => Number(n || 0).toLocaleString();
const pct = (arr, p) => { if (!arr.length) return 0; const s = [...arr].sort((a, b) => a - b); return s[Math.min(s.length - 1, Math.ceil(p / 100 * s.length) - 1)]; };
const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* private mode */ } },
};
const statusClass = s => 's' + String(s)[0];

function applyTheme(t) { document.documentElement.dataset.theme = t; store.set('theme', t); }
applyTheme(store.get('theme', matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'));

function toast(msg, kind = 'ok') {
  let box = $('.toasts'); if (!box) { box = document.createElement('div'); box.className = 'toasts'; document.body.append(box); }
  const t = document.createElement('div'); t.className = 'toast ' + kind; t.textContent = msg; box.append(t);
  setTimeout(() => t.remove(), 3600);
}

(function nav() {
  const page = document.body.dataset.page, host = $('#nav'); if (!host) return;
  host.className = 'nav';
  host.innerHTML = `<a class="brand" href="index.html"><img src="img/logo.svg" alt="">Socket HTTP Server</a>` +
    [['home', 'Home', 'index.html'], ['dashboard', 'Dashboard', 'dashboard.html'], ['playground', 'Playground', 'playground.html'], ['files', 'Files', 'files/']]
      .map(([k, t, h]) => `<a class="link ${k === page ? 'on' : ''}" href="${h}">${t}</a>`).join('') +
    `<button class="icon-btn" id="theme" title="Toggle theme" aria-label="Toggle theme">◐</button>`;
  $('#theme').onclick = () => applyTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
})();

/* HiDPI canvas: returns a 2D context scaled to CSS pixels */
function fitCanvas(cv) {
  const dpr = devicePixelRatio || 1, w = cv.clientWidth, h = cv.clientHeight;
  if (cv.width !== w * dpr || cv.height !== h * dpr) { cv.width = w * dpr; cv.height = h * dpr; }
  const ctx = cv.getContext('2d'); ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, w, h);
  return {ctx, w, h};
}
const cssVar = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
