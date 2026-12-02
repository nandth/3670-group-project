const PRESETS = {
  'Static files': [['GET', '/'], ['GET', '/css/style.css'], ['GET', '/img/sample.png'], ['GET', '/files/data.json'], ['GET', '/files/big.txt'], ['GET', '/files/']],
  'Conditional & partial': [['GET', '/files/big.txt', [['Range', 'bytes=0-99']]], ['GET', '/files/notes.txt', [['Range', 'bytes=-20']]], ['GET', '/files/notes.txt', [['Range', 'bytes=9999-']]]],
  'Errors & security': [['GET', '/does-not-exist'], ['GET', '/.env'], ['GET', '/..%5c..%5cetc%5cpasswd'], ['POST', '/index.html'], ['GET', '/files']],
  'REST API (Dante)': [['GET', '/api/stats'], ['POST', '/api/echo', [['Content-Type', 'application/json']], '{"hello":"world"}'], ['GET', '/api/tasks'], ['POST', '/api/tasks', [['Content-Type', 'application/json']], '{"title":"demo"}'], ['DELETE', '/api/tasks?id=1'], ['PUT', '/api/tasks?id=1', [['Content-Type', 'application/json']], '{"title":"Updated task","completed":true}'], ['GET', '/api/cache'], ['GET', '/api/config'], ['GET', '/api/delay?ms=300']],
  'Server engine': [['GET', '/api/static-stats'], ['POST', '/api/static-config', [['Content-Type', 'application/json']], '{"gzip": false}'], ['POST', '/api/static-config', [['Content-Type', 'application/json']], '{"gzip": true}']],
};
const STATUS = {200: 'OK', 201: 'Created', 204: 'No Content', 206: 'Partial Content: only the requested byte range', 301: 'Moved Permanently: follow the Location header', 304: 'Not Modified: your cached copy is still valid, no body sent',
  400: 'Bad Request', 403: 'Forbidden: blocked by the server', 404: 'Not Found', 405: 'Method Not Allowed: see the Allow header', 413: 'Payload Too Large', 416: 'Range Not Satisfiable', 500: 'Internal Server Error', 501: 'Not Implemented'};
const rows = {params: [], headers: []};
let lastEtag = null, lastRes = null, blobUrl = null;

/* ---------- key/value editors ---------- */
function renderKV(kind) {
  $('#kv-' + kind).innerHTML = rows[kind].map((r, i) => `<div class="kv"><input type="checkbox" data-k="${kind}:${i}:on" ${r.on ? 'checked' : ''}>
    <input placeholder="Name" value="${esc(r.k)}" data-k="${kind}:${i}:k"><input placeholder="Value" value="${esc(r.v)}" data-k="${kind}:${i}:v"><button class="btn sm ghost" data-del="${kind}:${i}">✕</button></div>`).join('') || '<p class="small muted" style="margin:0 0 8px">Nothing here yet.</p>';
}
document.addEventListener('input', e => { const k = e.target.dataset?.k; if (!k) return; const [kind, i, f] = k.split(':'); rows[kind][i][f] = f === 'on' ? e.target.checked : e.target.value; refreshRaw(); });
document.addEventListener('click', e => {
  const add = e.target.dataset?.add, del = e.target.dataset?.del;
  if (add) { rows[add].push({on: true, k: '', v: ''}); renderKV(add); }
  if (del) { const [kind, i] = del.split(':'); rows[kind].splice(+i, 1); renderKV(kind); refreshRaw(); }
});
function setRows(kind, list) { rows[kind] = list.map(([k, v]) => ({on: true, k, v})); renderKV(kind); }
function addHeader(k, v) { const ex = rows.headers.find(r => r.k.toLowerCase() === k.toLowerCase()); ex ? (ex.v = v, ex.on = true) : rows.headers.push({on: true, k, v}); renderKV('headers'); refreshRaw(); }

/* ---------- tabs ---------- */
$$('.tabs').forEach(tabs => tabs.addEventListener('click', e => {
  if (!e.target.dataset.t) return; const g = tabs.dataset.group;
  $$('.tab', tabs).forEach(b => b.classList.toggle('on', b === e.target));
  $$(`[data-panel^="${g}:"]`).forEach(p => p.classList.toggle('hide', p.dataset.panel !== `${g}:${e.target.dataset.t}`));
  if (e.target.dataset.t === 'raw' && g === 'req') refreshRaw();
}));

/* ---------- build request ---------- */
function build() {
  const method = $('#method').value; let url = $('#url').value.trim() || '/';
  const [base, ...q] = url.split('?'); const sp = new URLSearchParams(q.join('?'));
  rows.params.filter(r => r.on && r.k).forEach(r => sp.append(r.k, r.v));
  const full = base + (sp.toString() ? '?' + sp : '');
  const headers = {}; rows.headers.filter(r => r.on && r.k).forEach(r => headers[r.k] = r.v);
  const body = ['GET', 'HEAD'].includes(method) ? undefined : ($('#body').value || undefined);
  return {method, url: full, headers, body};
}
function refreshRaw() {
  const {method, url, headers, body} = build();
  const h = {Host: location.host, ...headers}; if (body !== undefined) h['Content-Length'] = new Blob([body]).size;
  $('#raw').textContent = `${method} ${url} HTTP/1.1\n${Object.entries(h).map(([k, v]) => `${k}: ${v}`).join('\n')}\n\n${body ?? ''}\n\n(approximate: the browser adds Connection, Accept-Encoding, User-Agent…)`;
}
const sh = s => `'${String(s).replace(/'/g, `'\\''`)}'`;
function curl() { const {method, url, headers, body} = build(); return `curl -i -X ${method} ${sh(location.origin + url)}` + Object.entries(headers).map(([k, v]) => ` -H ${sh(k + ': ' + v)}`).join('') + (body !== undefined ? ` --data-raw ${sh(body)}` : ''); }
function validateJson() { const v = $('#body').value.trim(), s = $('#jsonState'); if (!v) return s.textContent = ''; try { JSON.parse(v); s.textContent = '✓ valid JSON'; s.style.color = 'var(--good)'; } catch (e) { s.textContent = '✗ ' + e.message; s.style.color = 'var(--bad)'; } }
$('#body').addEventListener('input', () => { validateJson(); refreshRaw(); }); $('#url').addEventListener('input', refreshRaw); $('#method').addEventListener('change', refreshRaw);
$('#beautify').onclick = () => { try { $('#body').value = JSON.stringify(JSON.parse($('#body').value), null, 2); validateJson(); } catch { toast('Body is not valid JSON', 'err'); } };
$('#addJson').onclick = () => { addHeader('Content-Type', 'application/json'); if (!$('#body').value) $('#body').value = '{\n  "hello": "world"\n}'; if ($('#method').value === 'GET') $('#method').value = 'POST'; validateJson(); refreshRaw(); toast('JSON body added'); };
$('#addRange').onclick = () => { addHeader('Range', 'bytes=0-99'); toast('Range header added: try GET /files/big.txt'); };
$('#addInm').onclick = () => lastEtag ? (addHeader('If-None-Match', lastEtag), toast('If-None-Match added: send again to get 304')) : toast('Send a request to a file first to learn its ETag', 'err');
$('#curl').onclick = async () => { try { await navigator.clipboard.writeText(curl()); toast('cURL command copied'); } catch { toast(curl()); } };

/* ---------- send ---------- */
const highlight = json => esc(json).replace(/(&quot;(?:\\.|[^&\\]|&(?!quot;))*?&quot;)(\s*:)?|\b(true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g,
  (m, s, colon, kw) => s ? `<span class="${colon ? 'json-k' : 'json-s'}">${s}</span>${colon || ''}` : kw ? `<span class="json-b">${m}</span>` : `<span class="json-n">${m}</span>`);
async function send() {
  const {method, url, headers, body} = build(); const btn = $('#send'); btn.disabled = true; btn.textContent = 'Sending…';
  const t = performance.now(); performance.clearResourceTimings();
  try {
    const r = await fetch(url, {method, headers, body, cache: $('#cacheMode').value}); const blob = await r.blob(); const ms = performance.now() - t;
    const ct = r.headers.get('content-type') || '', isText = /text|json|xml|javascript|svg/.test(ct) || blob.size === 0;
    const text = isText ? await blob.text() : null;
    const e = performance.getEntriesByType('resource').at(-1);
    if (r.headers.get('etag')) lastEtag = r.headers.get('etag');
    lastRes = {text, status: r.status, headers: [...r.headers], method, url};
    $('#status').textContent = r.status; $('#status').className = 'pill ' + statusClass(r.status);
    $('#statusText').textContent = STATUS[r.status] || r.statusText;
    const chips = [`⏱ ${ms.toFixed(1)} ms`, `📦 ${fmtBytes(blob.size)} body`, e ? `🌐 ${fmtBytes(e.transferSize || e.encodedBodySize)} on the wire` : '', r.headers.get('content-encoding') ? `🗜 ${r.headers.get('content-encoding')}` : '', r.redirected ? `↪ redirected to ${new URL(r.url).pathname}` : '', ct ? ct.split(';')[0] : ''].filter(Boolean);
    $('#meta').innerHTML = chips.map(c => `<span class="badge">${esc(c)}</span>`).join('');
    let shown = text; if (text && /json/.test(ct)) { try { $('#rBody').innerHTML = highlight(JSON.stringify(JSON.parse(text), null, 2)); shown = null; } catch { /* plain */ } }
    if (shown !== null) $('#rBody').textContent = text === null ? `(binary ${ct || 'data'}, ${fmtBytes(blob.size)}: see Preview)` : (text || (r.status === 304 ? '(304: no body, use your cached copy)' : '(empty body)'));
    $('#rHeaders').innerHTML = [...r.headers].map(([k, v]) => `<tr><td class="mono"><b>${esc(k)}</b></td><td class="mono">${esc(v)}</td></tr>`).join('') || '<tr><td class="muted">No headers visible</td></tr>';
    $('#rRaw').textContent = `HTTP/1.1 ${r.status} ${r.statusText}\n${[...r.headers].map(([k, v]) => `${k}: ${v}`).join('\n')}\n\n${text ?? '(binary)'}`;
    if (blobUrl) URL.revokeObjectURL(blobUrl);
    if (ct.startsWith('image/')) { blobUrl = URL.createObjectURL(blob); $('#rPrev').innerHTML = `<img class="prev" src="${blobUrl}" alt="response">`; }
    else if (ct.startsWith('text/html')) { $('#rPrev').innerHTML = '<iframe class="prev" sandbox></iframe>'; $('#rPrev iframe').srcdoc = text; }
    else $('#rPrev').innerHTML = '<span class="muted small">Previews appear for images and HTML.</span>';
    remember({method, url, headers, body, status: r.status, ms});
  } catch (err) {
    $('#status').textContent = 'ERR'; $('#status').className = 'pill s5'; $('#statusText').textContent = 'Request failed'; $('#rBody').textContent = err.message; $('#meta').innerHTML = '';
  } finally { btn.disabled = false; btn.textContent = 'Send'; }
}
$('#send').onclick = send;
addEventListener('keydown', e => { if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') send(); });
$('#copyRes').onclick = async () => { try { await navigator.clipboard.writeText(lastRes?.text ?? ''); toast('Body copied'); } catch { toast('Copy not permitted', 'err'); } };

/* ---------- presets & history ---------- */
function load(req) {
  $('#method').value = req.method || req[0]; $('#url').value = req.url || req[1]; const hs = req.headers || req[2] || []; const body = req.body ?? req[3] ?? '';
  setRows('headers', Array.isArray(hs) ? hs : Object.entries(hs)); setRows('params', []); $('#body').value = body; validateJson(); refreshRaw();
}
$('#presets').innerHTML = Object.entries(PRESETS).map(([g, list]) => `<div class="grp"><b>${g}</b>${list.map(([m, u], i) => `<button class="item" data-p="${g}|${i}"><span class="m m-${m}">${m}</span><span class="u">${esc(u)}</span></button>`).join('')}</div>`).join('');
$('#presets').addEventListener('click', e => { const b = e.target.closest('[data-p]'); if (!b) return; const [g, i] = b.dataset.p.split('|'); load(PRESETS[g][i]); });
let hist = store.get('pg-history', []);
function remember(r) { hist = [r, ...hist.filter(h => !(h.method === r.method && h.url === r.url && JSON.stringify(h.body) === JSON.stringify(r.body)))].slice(0, 20); store.set('pg-history', hist); drawHist(); }
function drawHist() {
  $('#history').innerHTML = hist.map((h, i) => `<button class="item" data-h="${i}"><span class="m m-${h.method}">${h.method}</span><span class="u">${esc(h.url)}</span><span class="pill ${statusClass(h.status)}">${h.status}</span></button>`).join('') || '<span class="small muted">Requests you send appear here.</span>';
}
$('#history').addEventListener('click', e => { const b = e.target.closest('[data-h]'); if (b) load(hist[+b.dataset.h]); });
$('#clearHist').onclick = () => { hist = []; store.set('pg-history', []); drawHist(); };
renderKV('params'); setRows('headers', [['Accept', '*/*']]); drawHist(); refreshRaw();
