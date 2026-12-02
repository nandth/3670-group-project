/* Live dashboard.
 *
 * Server contract (all optional; the page degrades gracefully):
 *   GET  /api/stats        -> { total_requests, active_connections, average_latency_ms, p95_latency_ms,
 *                               status_codes:{"200":n},
 *                               recent_requests:[{time,method,path,status,latency_ms}] }
 *   GET /api/cache          -> {enabled,hits,misses,entries,evictions}
 *   GET/PUT /api/config     -> {cache_enabled,persistent_connections,cache_ttl_seconds,cache_max_entries}
 *   GET  /api/static-stats -> static file engine counters   (implemented in static_files.py)
 *   POST /api/static-config-> { gzip, etag, ranges, autoindex }
 * Without /api/stats the dashboard shows client-side measurements of REAL requests.
 */
performance.setResourceTimingBufferSize?.(5000);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const TARGETS = [['Health check', '/health'], ['Home page', '/'], ['Stylesheet', '/css/style.css'], ['JPEG image', '/img/sample.jpg'],
  ['Large text file (250 KB)', '/files/big.txt'], ['Conditional GET → 304', '@304'], ['Missing file (404)', '/nope-404'],
  ['Slow endpoint (200 ms)', '/api/delay?ms=200'], ['Mixed workload', '@mix']];
$('#g-target').innerHTML = TARGETS.map(([n, v]) => `<option value="${v}">${n}</option>`).join('');
const MIX = ['/health', '/', '/css/style.css', '/img/sample.jpg', '/files/big.txt', '/nope-404'];

let paused = false, mode = 'connecting', busy = false, stopFlag = {stop: false}, prev = null, lastRecent = [], t0 = Date.now();
const H = {total: [], rps: [], active: [], avg: [], p95: [], err: []}, MAXH = 60;
const local = {total: 0, codes: {}, lat: [], log: [], errors: 0};

/* ---------- measured requests (feeds the local fallback) ---------- */
function track(method, path, status, ms) {
  local.total++; local.codes[status] = (local.codes[status] || 0) + 1; if (status >= 500 || status === 0) local.errors++;
  local.lat.push(ms); if (local.lat.length > 300) local.lat.shift();
  local.log.unshift({time: new Date().toLocaleTimeString(), method, path, status, ms: +ms.toFixed(2)}); local.log.length = Math.min(local.log.length, 200);
}
async function timed(method, url, headers, cacheMode = "no-store") {
  const t = performance.now();
  try { const r = await fetch(url, {method, cache: cacheMode, headers}); const b = await r.arrayBuffer(); const ms = performance.now() - t; track(method, url, r.status, ms); return {status: r.status, ms, bytes: b.byteLength, cacheStatus: r.headers.get("x-cache")}; }
  catch { const ms = performance.now() - t; track(method, url, 0, ms); return {status: 0, ms, bytes: 0}; }
}
async function post(url, body, method = "POST") {
  try { const r = await fetch(url, {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    if (!r.ok) { toast(`${url} replied ${r.status}: request failed`, 'err'); return false; } return true; }
  catch (e) { toast('Could not reach server: ' + e.message, 'err'); return false; }
}
async function getEtag(path) { const r = await fetch(path, {method: 'HEAD', cache: 'no-store'}); return r.headers.get('etag'); }

/* ---------- normalise live / local data ---------- */
const errShare = codes => { const t = Object.values(codes).reduce((a, b) => a + b, 0); return t ? 100 * Object.entries(codes).filter(([c]) => c >= 500 || c === '0').reduce((a, [, n]) => a + n, 0) / t : 0; };
function fromApi(s, cache) {
  const recent = (s.recent_requests || []).map(r => ({...r, time: typeof r.time === "number" ? new Date(r.time * 1000).toLocaleTimeString() : r.time, ms: r.latency_ms}));
  const codes = s.status_codes || recent.reduce((a, r) => (a[r.status] = (a[r.status] || 0) + 1, a), {});
  return {total: s.total_requests || 0, active: s.active_connections ?? null, avg: s.average_latency_ms || 0, p95: s.p95_latency_ms || 0, cache: cache || null, codes, recent, err: errShare(codes)};
}
const fromLocal = () => ({total: local.total, active: null, avg: local.lat.length ? local.lat.reduce((a, b) => a + b, 0) / local.lat.length : 0, p95: pct(local.lat, 95), cache: null, codes: local.codes, recent: local.log, err: errShare(local.codes)});

/* ---------- drawing ---------- */
function spark(id, data, color) {
  const {ctx, w, h} = fitCanvas($(id)); if (data.length < 2) return;
  const max = Math.max(...data, 1e-9), min = Math.min(...data, 0), pts = data.map((v, i) => [i / (MAXH - 1) * w, h - 3 - (h - 6) * (v - min) / ((max - min) || 1)]);
  const g = ctx.createLinearGradient(0, 0, 0, h); g.addColorStop(0, color + '55'); g.addColorStop(1, color + '00');
  ctx.beginPath(); pts.forEach(([x, y], i) => i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)); ctx.strokeStyle = color; ctx.lineWidth = 1.6; ctx.stroke();
  ctx.lineTo(pts.at(-1)[0], h); ctx.lineTo(pts[0][0], h); ctx.fillStyle = g; ctx.fill();
}
function drawChart() {
  const {ctx, w, h} = fitCanvas($('#chart')), padL = 40, padB = 20, max = Math.max(1, ...H.avg, ...H.p95) * 1.2;
  ctx.font = '11px system-ui'; ctx.fillStyle = cssVar('--muted'); ctx.strokeStyle = cssVar('--line'); ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) { const y = h - padB - (h - padB - 8) * i / 4; ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w, y); ctx.stroke(); ctx.fillText((max * i / 4).toFixed(max < 10 ? 1 : 0), 4, y + 4); }
  const X = i => padL + (w - padL - 6) * i / (MAXH - 1), Y = v => h - padB - (h - padB - 8) * v / max;
  const line = (d, c, fill) => { if (d.length < 2) return; ctx.beginPath(); d.forEach((v, i) => i ? ctx.lineTo(X(i), Y(v)) : ctx.moveTo(X(i), Y(v)));
    ctx.strokeStyle = c; ctx.lineWidth = 2.2; ctx.lineJoin = 'round'; ctx.stroke();
    if (fill) { ctx.lineTo(X(d.length - 1), h - padB); ctx.lineTo(X(0), h - padB); const g = ctx.createLinearGradient(0, 0, 0, h); g.addColorStop(0, c + '44'); g.addColorStop(1, c + '00'); ctx.fillStyle = g; ctx.fill(); } };
  line(H.avg, cssVar('--a1'), true); line(H.p95, cssVar('--warn'), false);
}
const CODE_COL = c => c < 300 ? '--good' : c < 400 ? '--info' : c < 500 ? '--warn' : '--bad';
function drawDonut(codes) {
  const {ctx, w, h} = fitCanvas($('#donut')), entries = Object.entries(codes).sort(), total = entries.reduce((a, [, n]) => a + n, 0), cx = w / 2, cy = h / 2, R = 74, r = 50;
  ctx.lineWidth = R - r; ctx.strokeStyle = cssVar('--card2'); ctx.beginPath(); ctx.arc(cx, cy, (R + r) / 2, 0, 7); ctx.stroke();
  let a = -Math.PI / 2; for (const [c, n] of entries) { const d = 2 * Math.PI * n / total; ctx.beginPath(); ctx.strokeStyle = cssVar(CODE_COL(+c)); ctx.arc(cx, cy, (R + r) / 2, a, a + d - (entries.length > 1 ? .03 : 0)); ctx.stroke(); a += d; }
  ctx.fillStyle = cssVar('--text'); ctx.textAlign = 'center'; ctx.font = '800 22px system-ui'; ctx.fillText(fmtNum(total), cx, cy + 4);
  ctx.font = '11px system-ui'; ctx.fillStyle = cssVar('--muted'); ctx.fillText('responses', cx, cy + 20);
  $('#codes').innerHTML = entries.length ? entries.map(([c, n]) => `<span><i style="background:var(${CODE_COL(+c)})"></i><b>${esc(c)}</b> × ${fmtNum(n)}</span>`).join('') : '<span>No data yet</span>';
}

/* ---------- render ---------- */
function render(m) {
  const now = Date.now(); let rps = 0;
  if (prev && now > prev.t) rps = Math.max(0, (m.total - prev.total) / ((now - prev.t) / 1000)); prev = {t: now, total: m.total};
  const set = (id, v) => $(id).innerHTML = v;
  set('#k-total', fmtNum(m.total)); set('#k-rps', `${rps.toFixed(1)}<small> req/s</small>`);
  set('#k-active', m.active ?? '<small>n/a</small>'); set('#k-avg', `${m.avg.toFixed(2)}<small> ms</small>`);
  set('#k-p95', `${m.p95.toFixed(2)}<small> ms</small>`); set('#k-err', `${m.err.toFixed(1)}<small> %</small>`);
  const push = (k, v) => { H[k].push(v); if (H[k].length > MAXH) H[k].shift(); };
  push('total', m.total); push('rps', rps); push('active', m.active || 0); push('avg', m.avg); push('p95', m.p95); push('err', m.err);
  const col = cssVar('--a1'); for (const k of Object.keys(H)) spark('#sp-' + k, H[k], k === 'err' ? cssVar('--bad') : k === 'p95' ? cssVar('--warn') : col);
  drawChart(); drawDonut(m.codes);
  const c = m.cache, tot = c ? c.hits + c.misses : 0, rate = tot ? c.hits / tot : 0;
  $('#hitRate').textContent = tot ? Math.round(rate * 100) + '%' : '–'; $('#ringArc').setAttribute('stroke-dasharray', `${rate * 264} 264`);
  $('#c-hits').textContent = c ? fmtNum(c.hits) : '–'; $('#c-miss').textContent = c ? fmtNum(c.misses) : '–';
  $('#c-ent').textContent = c ? fmtNum(c.entries) : '–'; $('#c-evict').textContent = c?.evictions !== undefined ? fmtNum(c.evictions) : '–';
  if (c && !busy && c.enabled !== undefined && document.activeElement !== $('#cacheToggle')) $('#cacheToggle').checked = c.enabled;
  lastRecent = m.recent; renderLog();
}
function renderLog() {
  const t = $('#f-text').value.toLowerCase(), me = $('#f-method').value, st = $('#f-status').value;
  const rows = lastRecent.filter(r => (!t || String(r.path).toLowerCase().includes(t)) && (!me || r.method === me) && (!st || String(r.status)[0] === st)).slice(0, 40);
  $('#log').innerHTML = rows.map(r => `<tr><td class="muted">${esc(r.time)}</td><td><b>${esc(r.method)}</b></td><td class="mono">${esc(r.path)}</td><td><span class="pill ${statusClass(r.status)}">${esc(r.status)}</span></td><td class="mono">${esc(r.ms)}</td></tr>`).join('') || '<tr><td colspan="5" class="muted">No matching requests yet.</td></tr>';
  $('#logNote').textContent = `Showing ${rows.length} of ${lastRecent.length} recent requests.`;
}
['#f-text', '#f-method', '#f-status'].forEach(s => $(s).addEventListener('input', renderLog));
$('#csv').onclick = () => {
  const csv = 'time,method,path,status,ms\n' + lastRecent.map(r => [r.time, r.method, `"${String(r.path).replace(/"/g, '""')}"`, r.status, r.ms].join(',')).join('\n');
  const a = Object.assign(document.createElement('a'), {href: URL.createObjectURL(new Blob([csv], {type: 'text/csv'})), download: 'requests.csv'}); a.click(); URL.revokeObjectURL(a.href);
};

/* ---------- static engine card (always live: served by static_files.py) ---------- */
async function loadStatic() {
  try {
    const s = await (await fetch('/api/static-stats', {cache: 'no-store'})).json(), f = (id, v) => $(id).textContent = v;
    f('#s-req', fmtNum(s.requests)); f('#s-ok', fmtNum(s.ok)); f('#s-304', fmtNum(s.not_modified)); f('#s-206', fmtNum(s.partial));
    f('#s-err', `${fmtNum(s.not_found)} / ${fmtNum(s.forbidden)}`); f('#s-gz', fmtNum(s.gzipped)); f('#s-bytes', fmtBytes(s.bytes_sent));
    f('#s-sgz', fmtBytes(s.bytes_saved_by_gzip)); f('#s-s304', fmtBytes(s.bytes_saved_by_304));
    for (const [id, k] of [['#t-gzip', 'gzip_enabled'], ['#t-etag', 'etag_enabled'], ['#t-ranges', 'ranges_enabled']]) if (document.activeElement !== $(id)) $(id).checked = s.config[k];
    const max = Math.max(1, ...Object.values(s.by_type).map(v => v.bytes));
    $('#types').innerHTML = Object.entries(s.by_type).sort((a, b) => b[1].bytes - a[1].bytes).slice(0, 7).map(([t, v]) =>
      `<div style="margin-bottom:10px"><div class="row small" style="justify-content:space-between"><span class="mono">${esc(t)}</span><span class="muted">${fmtNum(v.count)} · ${fmtBytes(v.bytes)}</span></div><div class="bar"><i style="width:${100 * v.bytes / max}%"></i></div></div>`).join('') || '<span class="muted small">Nothing served yet: browse the site.</span>';
  } catch { /* opened without the server */ }
}
[['#t-gzip', 'gzip'], ['#t-etag', 'etag'], ['#t-ranges', 'ranges']].forEach(([id, k]) => $(id).onchange = async e => { if (await post('/api/static-config', {[k]: e.target.checked})) toast(`${k} ${e.target.checked ? 'enabled' : 'disabled'}`); });
$('#cacheToggle').onchange = async e => { if (await post('/api/config', {cache_enabled: e.target.checked}, 'PUT')) toast('Caching ' + (e.target.checked ? 'enabled' : 'disabled')); };
$('#kaToggle').onchange = async e => { if (await post('/api/config', {persistent_connections: e.target.checked}, 'PUT')) toast('Persistent connections ' + (e.target.checked ? 'on' : 'off')); };
['#ttl', '#maxEnt'].forEach(id => $(id).addEventListener('input', () => $(id).dataset.dirty = '1'));
$('#applyCache').onclick = async () => { if (await post('/api/config', {cache_ttl_seconds: +$('#ttl').value, cache_max_entries: +$('#maxEnt').value}, 'PUT')) { delete $('#ttl').dataset.dirty; delete $('#maxEnt').dataset.dirty; toast('Cache limits applied'); } };

/* ---------- load generator ---------- */
async function runLoad({count, conc, target, etag, onProgress, cacheMode = "no-store"}) {
  performance.clearResourceTimings(); const w0 = performance.now();
  if (target === '@304' && etag === undefined) etag = await getEtag('/files/big.txt');
  const lat = [], codes = {}, measuredUrls = new Set(); let sent = 0, done = 0, fail = 0, hits = 0;
  const pick = i => target === '@mix' ? [MIX[i % MIX.length]] : target === '@304' ? ['/files/big.txt', etag ? {'If-None-Match': etag} : undefined] : [target];
  const worker = async () => { while (sent < count && !stopFlag.stop) { const i = sent++, [url, headers] = pick(i);
    measuredUrls.add(new URL(url, location.href).href);
    const r = await timed('GET', url, headers, cacheMode);
    if (r.cacheStatus === 'HIT') hits++;
    lat.push(r.ms); codes[r.status] = (codes[r.status] || 0) + 1; if (r.status === 0 || r.status >= 500) fail++; done++; onProgress?.(done / count); } };
  const t = performance.now(); await Promise.all(Array.from({length: Math.min(conc, count)}, worker)); const secs = (performance.now() - t) / 1000;
  const wire = performance.getEntriesByType('resource').filter(e => e.startTime >= w0 && e.initiatorType === 'fetch' && measuredUrls.has(e.name)).reduce((a, e) => a + (e.transferSize || e.encodedBodySize || 0), 0);
  return {done, secs, rps: done / secs, avg: lat.reduce((a, b) => a + b, 0) / (lat.length || 1), p95: pct(lat, 95), fail, wire, codes, hits};
}
$('#gen').onclick = async () => {
  busy = true; stopFlag = {stop: false}; $('#gen').disabled = true; $('#stop').disabled = false; $('#genState').textContent = 'Running…';
  const r = await runLoad({count: +$('#g-count').value, conc: +$('#g-conc').value, target: $('#g-target').value, onProgress: p => $('#genBar').style.width = (p * 100) + '%'});
  $('#genRes').innerHTML = [[r.rps.toFixed(0), 'req/s'], [r.avg.toFixed(1) + ' ms', 'avg latency'], [r.p95.toFixed(1) + ' ms', 'p95'], [fmtBytes(r.wire), 'on the wire'], [r.fail, 'failed'], [Object.entries(r.codes).map(([c, n]) => `${c}×${n}`).join(' '), 'statuses']]
    .map(([v, l]) => `<div class="chip"><b style="font-size:17px">${esc(v)}</b><span>${l}</span></div>`).join('');
  $('#genState').textContent = stopFlag.stop ? 'Stopped' : `Done in ${r.secs.toFixed(2)}s`; $('#gen').disabled = false; $('#stop').disabled = true; busy = false;
};
$('#stop').onclick = () => stopFlag.stop = true;

/* ---------- A/B benchmark ---------- */
const AB = {
  gzip: {target: () => '/files/big.txt', toggle: '#t-gzip', set: v => post('/api/static-config', {gzip: v}), on: 'gzip ON', off: 'gzip OFF'},
  etag: {target: () => '@304', toggle: '#t-etag', set: v => post('/api/static-config', {etag: v}), on: 'ETag ON (304)', off: 'ETag OFF (200)'},
  cache: {target: () => '/health', toggle: '#cacheToggle', set: v => post('/api/config', {cache_enabled: v}, 'PUT'), on: 'cache ON', off: 'cache OFF'},
};
$('#ab').onclick = async () => {
  const cfg = AB[$('#ab-kind').value], orig = $(cfg.toggle).checked; busy = true; stopFlag = {stop: false}; $('#ab').disabled = true;
  const out = $('#abOut'); out.innerHTML = '<span class="muted small">Running variant A…</span>';
  try {
    let etag; if (cfg.target() === '@304') { await cfg.set(true); etag = await getEtag('/files/big.txt'); }
    const res = [];
    for (const v of [true, false]) {
      if (!await cfg.set(v)) return out.innerHTML = '<span class="muted small">The settings update failed; comparison stopped.</span>';
      await sleep(150); out.innerHTML = `<span class="muted small">Running ${v ? cfg.on : cfg.off}…</span>`;
      const isCache = $('#ab-kind').value === 'cache';
      const target = isCache ? '/health?ab=' + Date.now() : cfg.target();
      if (isCache && v) await timed('GET', target, undefined, 'default');
      const run = await runLoad({count: 150, conc: 20, target, etag, cacheMode: isCache ? 'default' : 'no-store'});
      if (isCache && (run.done !== 150 || run.codes[200] !== 150 || (v && run.hits !== run.done) || (!v && run.hits !== 0))) {
        out.textContent = 'Cache comparison could not verify hits in this browser. Use the Python benchmark for reliable results.';
        return;
      }
      if ($('#ab-kind').value === 'etag' && run.codes[v ? 304 : 200] !== 150) {
        out.textContent = 'Conditional comparison could not verify expected HTTP statuses. Use the Python benchmark.';
        return;
      }
      if ($('#ab-kind').value === 'gzip' && run.codes[200] !== 150) {
        out.textContent = 'Compression comparison did not receive all 200 responses.';
        return;
      }
      res.push(run);
    }
    const [a, b] = res, M = [['Throughput', r => r.rps, v => v.toFixed(0) + ' req/s', true], ['Avg latency', r => r.avg, v => v.toFixed(1) + ' ms', false], ['Bytes on wire', r => r.wire, fmtBytes, false]];
    out.innerHTML = M.map(([name, get, fmt, hi]) => { const x = get(a), y = get(b), mx = Math.max(x, y, 1e-9), win = (hi ? x >= y : x <= y) ? 'ON' : 'OFF', diff = Math.abs(x - y) / (Math.max(x, y) || 1) * 100;
      return `<div><div class="row small" style="justify-content:space-between;margin-bottom:6px"><b>${name}</b><span class="pill s2">${win} better by ${diff.toFixed(0)}%</span></div>
        <div class="line"><span class="small muted">${cfg.on}</span><div class="bar"><i style="width:${100 * x / mx}%"></i></div><b class="mono small">${fmt(x)}</b></div>
        <div class="line"><span class="small muted">${cfg.off}</span><div class="bar alt"><i style="width:${100 * y / mx}%"></i></div><b class="mono small">${fmt(y)}</b></div></div>`; }).join('');
  } finally { if (!await cfg.set(orig)) toast('Could not restore original settings', 'err'); busy = false; $('#ab').disabled = false; }
};

/* ---------- main loop ---------- */
async function tick() {
  $('#uptime').textContent = 'watching for ' + new Date(Date.now() - t0).toISOString().slice(11, 19);
  if (paused) return;
  let live = null, cache = null;
  try { const r = await fetch('/api/stats', {cache: 'no-store'}); if (r.ok && (r.headers.get('content-type') || '').includes('json')) live = await r.json(); } catch { /* no API */ }
  if (live) {
    mode = 'live';
    try {
      const [c, config] = await Promise.all(['/api/cache', '/api/config'].map(async path => {
        const r = await fetch(path, {cache: 'no-store'}); return r.ok ? r.json() : null;
      }));
      cache = c;
      if (config && !busy) {
        for (const [id, key] of [['#ttl','cache_ttl_seconds'], ['#maxEnt','cache_max_entries']]) {
          if (document.activeElement !== $(id) && !$(id).dataset.dirty) $(id).value = config[key];
        }
        $('#kaToggle').disabled = config.persistent_connections === undefined;
        if (config.persistent_connections !== undefined && document.activeElement !== $('#kaToggle')) $('#kaToggle').checked = config.persistent_connections;
      }
    } catch { /* metrics still work without cache/config */ }
  }
  else { mode = 'local'; if (!busy) await timed('GET', '/health'); }
  const b = $('#mode'); b.className = 'badge ' + (live ? 'live' : 'local'); b.textContent = live ? 'Live: server /api/stats' : 'Client-side measurements';
  $('#modeNote').textContent = live ? 'Real server metrics, refreshed every second.' :
    'The shared /api/stats endpoint isn\'t merged yet. Showing latency measured by this page against the real server (a /health ping every second plus anything you generate).';
  render(live ? fromApi(live, cache) : fromLocal()); loadStatic();
}
$('#pause').onclick = () => { paused = !paused; $('#pause').textContent = paused ? '▶ Resume' : '⏸ Pause'; if (paused) { $('#mode').className = 'badge off'; $('#mode').textContent = 'Paused'; } else tick(); };
addEventListener('resize', () => lastRecent && drawChart());
tick(); setInterval(tick, 1000);
