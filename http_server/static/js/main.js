const FEATURES = [
  ['📁', 'Static file serving', 'HTML, CSS, JS, images and downloads, with MIME types detected automatically.'],
  ['🛡️', 'Traversal-proof', 'Percent-decoding, symlink resolution, dotfile and null-byte blocking.'],
  ['🏷️', 'ETag & 304', 'Conditional GET via If-None-Match / If-Modified-Since saves bandwidth.'],
  ['🗜️', 'gzip compression', 'Text is compressed on the fly, cached, and negotiated via Accept-Encoding.'],
  ['📏', 'Range requests', 'Partial content (206) lets clients resume and stream large files.'],
  ['📊', 'Live dashboard', 'Requests, latency percentiles, cache hit rate and a searchable request log.'],
  ['🧪', 'HTTP playground', 'Send any request, inspect headers, timing and raw messages, copy as curl.'],
  ['⚡', 'Benchmark lab', 'Generate traffic and A/B-test caching and compression in real time.'],
];
$('#features').innerHTML = FEATURES.map(([i, t, d], n) =>
  `<div class="card feat" style="animation-delay:${n * 50}ms"><div class="ic">${i}</div><div><h3>${t}</h3><p>${d}</p></div></div>`).join('');

/* live counters from the static handler */
async function counters() {
  try {
    const s = await (await fetch('api/static-stats', {cache: 'no-store'})).json();
    $('#c-req').textContent = fmtNum(s.requests); $('#c-304').textContent = fmtNum(s.not_modified);
    $('#c-gz').textContent = fmtBytes(s.bytes_saved_by_gzip); $('#c-304b').textContent = fmtBytes(s.bytes_saved_by_304);
  } catch { /* opened from disk: no server */ }
}
counters(); setInterval(counters, 3000);

/* ---------------- Security lab ---------------- */
const ATTACKS = [
  ['Backslash traversal', 'GET', '/..%5c..%5cetc%5cpasswd', 403],
  ['Encoded dot-dot + backslash', 'GET', '/%2e%2e%5c%2e%2e%5cwindows%5cwin.ini', 403],
  ['Null-byte injection', 'GET', '/files/notes.txt%00.png', 403],
  ['Hidden file (.env)', 'GET', '/.env', 403],
  ['Hidden folder (.git)', 'GET', '/.git/config', 403],
  ['Double-encoded dots (inert)', 'GET', '/%252e%252e/%252e%252e/etc/passwd', 404],
  ['Missing file', 'GET', '/definitely-not-here.html', 404],
  ['Wrong method on a file', 'POST', '/index.html', 405],
];
$('#attacks').innerHTML = ATTACKS.map(([n, m, p], i) =>
  `<div class="result" data-i="${i}"><span><b>${esc(n)}</b><br><code>${m} ${esc(p)}</code></span><span class="pill s0" data-r>–</span></div>`).join('');
$('#attack').onclick = async () => {
  let blocked = 0;
  for (const [i, [, m, p, want]] of ATTACKS.entries()) {
    const pill = $(`[data-i="${i}"] [data-r]`);
    try {
      const r = await fetch(p, {method: m, cache: 'no-store'}); await r.arrayBuffer();
      const ok = r.status === want; blocked += ok;
      pill.textContent = `${r.status} ${ok ? '✓ blocked' : '✗ unexpected'}`; pill.className = 'pill ' + (ok ? 's2' : 's5');
    } catch (e) { pill.textContent = 'error'; pill.className = 'pill s5'; }
  }
  $('#attackSum').textContent = `${blocked}/${ATTACKS.length} behaved correctly`;
  toast(blocked === ATTACKS.length ? 'All attacks were refused 🎉' : 'Some attacks were not handled as expected', blocked === ATTACKS.length ? 'ok' : 'err');
};

/* ---------------- File lab ---------------- */
const FILES = ['index.html', 'css/style.css', 'js/common.js', 'img/logo.svg', 'img/sample.png', 'img/sample.jpg', 'img/sample.gif', 'favicon.ico', 'files/data.json', 'files/notes.txt', 'files/demo.csv', 'files/big.txt'];
const etags = {};
$('#filelab').innerHTML = FILES.map(f => `<tr data-f="${f}"><td class="mono">/${f}</td><td>–</td><td>–</td><td>–</td><td>–</td><td>–</td><td class="mono small">–</td></tr>`).join('');
async function probe(conditional) {
  for (const f of FILES) {
    const row = $(`[data-f="${f}"]`), cells = row.children, headers = {};
    if (conditional && etags[f]) headers['If-None-Match'] = etags[f];
    const t0 = performance.now();
    try {
      const r = await fetch(f, {cache: 'no-store', headers}); const body = await r.arrayBuffer();
      const e = performance.getEntriesByName(new URL(f, location.href).href).at(-1);
      if (r.headers.get('etag')) etags[f] = r.headers.get('etag');
      cells[1].innerHTML = `<span class="pill ${statusClass(r.status)}">${r.status}</span>`;
      cells[2].textContent = (r.headers.get('content-type') || '–').replace('; charset=utf-8', '');
      cells[3].textContent = r.headers.get('content-encoding') || 'identity';
      cells[4].textContent = fmtBytes(body.byteLength);
      cells[5].textContent = e ? fmtBytes(e.encodedBodySize) : '–';
      cells[5].style.color = r.status === 304 ? 'var(--good)' : '';
      cells[6].textContent = (r.headers.get('etag') || etags[f] || '–').replace(/"/g, '');
    } catch (e) { cells[1].innerHTML = '<span class="pill s5">err</span>'; }
  }
  counters();
}
$('#probe').onclick = () => probe(false);
$('#probe304').onclick = () => { if (!Object.keys(etags).length) { toast('Run “Fetch all” first to collect ETags', 'err'); return; } probe(true); };
