"""Static file serving: MIME types, traversal protection, conditional requests
(ETag / If-None-Match / If-Modified-Since -> 304), gzip, byte ranges (206),
security headers, directory listings and live statistics for the dashboard."""

import gzip
import html
import json
import mimetypes
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, asdict
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from .protocol import Request, Response

STATIC_ROOT = (Path(__file__).parent / "static").resolve()


@dataclass
class StaticConfig:
    index_file: str = "index.html"
    autoindex: bool = True            # list directories that have no index.html
    gzip_enabled: bool = True
    gzip_min_bytes: int = 512
    ranges_enabled: bool = True
    etag_enabled: bool = True         # ETag + conditional requests
    allow_dotfiles: bool = False
    revalidate_cache: str = "no-cache"            # html/css/js/json: always revalidate (cheap 304s)
    asset_cache: str = "public, max-age=3600"     # images, fonts, media


CONFIG = StaticConfig()

MIME_OVERRIDES = {
    ".html": "text/html", ".htm": "text/html", ".css": "text/css", ".js": "text/javascript",
    ".mjs": "text/javascript", ".json": "application/json", ".txt": "text/plain",
    ".csv": "text/csv", ".md": "text/markdown", ".xml": "application/xml",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".pdf": "application/pdf",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mp3": "audio/mpeg", ".map": "application/json",
}
CHARSET_TYPES = {"application/json", "application/xml", "image/svg+xml"}
COMPRESSIBLE = {"application/json", "application/xml", "image/svg+xml", "image/x-icon"}
REVALIDATE_TYPES = {"text/html", "text/css", "text/javascript", "application/json"}

# ---------------------------------------------------------------- statistics
_lock = threading.Lock()
_COUNTERS = ("requests", "ok", "not_modified", "partial", "redirects", "not_found",
             "forbidden", "errors", "gzipped", "bytes_sent", "bytes_saved_by_gzip",
             "bytes_saved_by_304")
_stats = dict.fromkeys(_COUNTERS, 0)
_by_type = {}


def _bump(**kw):
    with _lock:
        for k, v in kw.items():
            _stats[k] += v


def _count_type(mime, size):
    key = mime.split(";")[0]
    with _lock:
        row = _by_type.setdefault(key, {"count": 0, "bytes": 0})
        row["count"] += 1
        row["bytes"] += size


def reset_stats():
    with _lock:
        for k in _stats:
            _stats[k] = 0
        _by_type.clear()


def stats_snapshot():
    with _lock:
        snap = dict(_stats)
        types = {k: dict(v) for k, v in _by_type.items()}
    return {**snap, "by_type": types, "config": asdict(CONFIG)}


# --------------------------------------------------------------------- mime
def guess_mime(path: Path) -> str:
    """Content-Type for a file; text types get charset=utf-8."""
    mime = MIME_OVERRIDES.get(path.suffix.lower())
    if mime is None:
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if mime.startswith("text/") or mime in CHARSET_TYPES:
        return f"{mime}; charset=utf-8"
    return mime


def _base(ctype):
    return ctype.split(";")[0]


def is_compressible(ctype):
    base = _base(ctype)
    return base.startswith("text/") or base in COMPRESSIBLE


# ---------------------------------------------------------- path protection
def resolve_safe_path(target, root=STATIC_ROOT, allow_dotfiles=False):
    """Map a request target to a path inside root, or None if it is unsafe.

    Percent-escapes are decoded first (so %2e%2e%2f is caught). Rejected: null
    bytes, backslashes, '..' or hidden (dot) segments, and anything that resolves
    (through symlinks) outside root."""
    root = Path(root).resolve()
    raw = unquote(urlsplit(target).path)
    if "\x00" in raw or "\\" in raw:
        return None
    segments = [s for s in raw.split("/") if s]
    if any(s == ".." or (s.startswith(".") and not allow_dotfiles) for s in segments):
        return None
    candidate = (root / raw.lstrip("/")).resolve()
    if candidate == root or root in candidate.parents:
        return candidate
    return None


def static_exists(target, root=STATIC_ROOT, config=None):
    """True if target maps to a real file or directory inside the static root."""
    path = resolve_safe_path(target, root, (config or CONFIG).allow_dotfiles)
    try:
        return path is not None and (path.is_file() or path.is_dir())
    except OSError:
        return False


# ----------------------------------------------------------------- responses
_SEC = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin"}

_ERROR_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{code} {text}</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b1020;color:#e8ecf8;font-family:system-ui,sans-serif}}
.b{{text-align:center;padding:32px}}.c{{font-size:clamp(72px,18vw,150px);font-weight:800;line-height:1;
background:linear-gradient(135deg,#6ea8ff,#b06cff);-webkit-background-clip:text;background-clip:text;color:transparent}}
p{{color:#98a3c4}}a{{color:#6ea8ff}}</style></head><body><div class="b"><div class="c">{code}</div>
<h1>{text}</h1><p>{detail}</p><p><a href="/">Home</a> · <a href="/dashboard.html">Dashboard</a></p></div></body></html>
"""
_DETAIL = {403: "You don't have permission to access this resource.",
           404: "That file doesn't exist on this server.",
           405: "This resource only supports GET and HEAD.",
           416: "The requested byte range can't be satisfied.",
           500: "Something went wrong while reading the file."}


def _fail(request, status, text, extra=None):
    key = {403: "forbidden", 404: "not_found"}.get(status, "errors")
    _bump(**{key: 1})
    headers = dict(_SEC, **(extra or {}))
    if "text/html" in request.headers.get("accept", ""):
        page = _ERROR_PAGE.format(code=status, text=text, detail=_DETAIL.get(status, ""))
        headers["Content-Type"] = "text/html; charset=utf-8"
        return Response(status, page.encode(), headers)
    return Response(status, f"{status} {text}\n".encode(), headers)


def _etag_matches(header, etag):
    if header.strip() == "*":
        return True
    return any(t.strip().removeprefix("W/") == etag for t in header.split(","))


def _accepts_gzip(request):
    for part in request.headers.get("accept-encoding", "").split(","):
        name, _, q = part.strip().partition(";")
        if name.strip().lower() in ("gzip", "*"):
            return not re.fullmatch(r"\s*q=0(\.0+)?\s*", q)
    return False


_gz_cache = OrderedDict()


def _gzip_cached(key, body):
    with _lock:
        if key in _gz_cache:
            _gz_cache.move_to_end(key)
            return _gz_cache[key]
    packed = gzip.compress(body, compresslevel=6, mtime=0)
    with _lock:
        _gz_cache[key] = packed
        while len(_gz_cache) > 64:
            _gz_cache.popitem(last=False)
    return packed


def _parse_range(spec, size):
    """-> (start, end) | None (ignore header) | 'unsat' (416)."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", spec.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    a, b = m.groups()
    if size == 0:
        return "unsat"
    if not a:
        n = int(b)
        return "unsat" if n == 0 else (max(size - n, 0), size - 1)
    start = int(a)
    if b and int(b) < start:
        return None
    if start >= size:
        return "unsat"
    return start, min(int(b), size - 1) if b else size - 1


def _file_response(request, path, st, cfg):
    ctype = guess_mime(path)
    size = st.st_size
    cache_control = cfg.revalidate_cache if _base(ctype) in REVALIDATE_TYPES else cfg.asset_cache
    range_header = request.headers.get("range") if cfg.ranges_enabled else None
    want_gzip = (cfg.gzip_enabled and is_compressible(ctype) and size >= cfg.gzip_min_bytes
                 and _accepts_gzip(request) and not range_header)
    etag = f'"{st.st_mtime_ns:x}-{size:x}{"-gz" if want_gzip else ""}"'
    headers = dict(_SEC, **{
        "Content-Type": ctype, "Cache-Control": cache_control,
        "Last-Modified": formatdate(st.st_mtime, usegmt=True)})
    if cfg.etag_enabled:
        headers["ETag"] = etag
    if cfg.ranges_enabled:
        headers["Accept-Ranges"] = "bytes"
    if cfg.gzip_enabled and is_compressible(ctype):
        headers["Vary"] = "Accept-Encoding"
    if _base(ctype) == "text/html":
        headers["X-Frame-Options"] = "SAMEORIGIN"

    # Conditional GET: If-None-Match wins over If-Modified-Since (RFC 9110).
    inm, ims = request.headers.get("if-none-match"), request.headers.get("if-modified-since")
    not_modified = False
    if cfg.etag_enabled and inm is not None:
        not_modified = _etag_matches(inm, etag)
    elif ims:
        try:
            not_modified = int(st.st_mtime) <= parsedate_to_datetime(ims).timestamp()
        except (TypeError, ValueError):
            pass
    if not_modified:
        _bump(requests=0, not_modified=1, bytes_saved_by_304=size)
        return Response(304, b"", headers)

    body = path.read_bytes()
    status = 200
    if range_header:
        parsed = _parse_range(range_header, len(body))
        if parsed == "unsat":
            return _fail(request, 416, "Range Not Satisfiable",
                         {"Content-Range": f"bytes */{len(body)}"})
        if parsed:
            start, end = parsed
            body, status = body[start:end + 1], 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            _bump(partial=1)
    if want_gzip:
        packed = _gzip_cached((str(path), st.st_mtime_ns, size), body)
        if len(packed) < len(body):
            _bump(gzipped=1, bytes_saved_by_gzip=len(body) - len(packed))
            body = packed
            headers["Content-Encoding"] = "gzip"
    _bump(ok=1, bytes_sent=len(body))
    _count_type(ctype, len(body))
    return Response(status, body, headers)


def _autoindex(request, directory, root, url_path):
    rows = []
    entries = sorted((p for p in directory.iterdir() if not p.name.startswith(".")),
                     key=lambda p: (not p.is_dir(), p.name.lower()))[:1000]
    for p in entries:
        st = p.stat()
        name = p.name + ("/" if p.is_dir() else "")
        size = "–" if p.is_dir() else f"{st.st_size:,} B"
        when = formatdate(st.st_mtime, usegmt=True)
        rows.append(f'<tr><td><a href="{quote(name)}">{html.escape(name)}</a></td>'
                    f"<td>{size}</td><td>{when}</td></tr>")
    parent = '<tr><td><a href="../">../</a></td><td></td><td></td></tr>' if directory != root else ""
    title = html.escape(unquote(url_path))
    page = ("<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>Index of {title}</title><link rel=\"stylesheet\" href=\"/css/style.css\"></head>"
            "<body><main class=\"wrap\"><div class=\"card\">"
            f"<h2>Index of {title}</h2><table><thead><tr><th>Name</th><th>Size</th><th>Modified</th></tr></thead>"
            f"<tbody>{parent}{''.join(rows)}</tbody></table></div></main></body></html>")
    _bump(ok=1, bytes_sent=len(page))
    return Response(200, page.encode(), dict(_SEC, **{
        "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
        "X-Frame-Options": "SAMEORIGIN"}))


def serve_static(request: Request, root=STATIC_ROOT, config=None) -> Response:
    """Serve a file from root. HEAD bodies are dropped by the socket layer."""
    cfg = config or CONFIG
    root = Path(root).resolve()
    _bump(requests=1)
    if request.method not in ("GET", "HEAD"):
        return _fail(request, 405, "Method Not Allowed", {"Allow": "GET, HEAD"})
    split = urlsplit(request.target)
    path = resolve_safe_path(request.target, root, cfg.allow_dotfiles)
    if path is None:
        return _fail(request, 403, "Forbidden")
    try:
        if path.is_dir():
            if not split.path.endswith("/"):
                _bump(redirects=1)
                loc = "/" + quote(split.path.lstrip("/")) + "/" + (f"?{split.query}" if split.query else "")
                return Response(301, b"", dict(_SEC, Location=loc))
            index = path / cfg.index_file
            if index.is_file():
                path = index
            elif cfg.autoindex:
                return _autoindex(request, path, root, split.path)
            else:
                return _fail(request, 403, "Forbidden")
        if not path.is_file():
            return _fail(request, 404, "Not Found")
        return _file_response(request, path, path.stat(), cfg)
    except PermissionError:
        return _fail(request, 403, "Forbidden")
    except FileNotFoundError:
        return _fail(request, 404, "Not Found")
    except OSError:
        return _fail(request, 500, "Internal Server Error")


# -------------------------------------------------- JSON endpoints (dashboard)
_JSON = {"Content-Type": "application/json", "Cache-Control": "no-store"}
_TOGGLES = {"gzip": "gzip_enabled", "etag": "etag_enabled", "ranges": "ranges_enabled",
            "autoindex": "autoindex"}


def stats_endpoint(request: Request) -> Response:
    return Response(200, json.dumps(stats_snapshot()).encode(), _JSON)


def config_endpoint(request: Request) -> Response:
    """POST {"gzip": bool, "etag": bool, "ranges": bool, "autoindex": bool}"""
    try:
        data = json.loads(request.body or b"{}")
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return Response(400, b'{"error":"body must be a JSON object"}', _JSON)
    bad = [k for k, v in data.items() if k not in _TOGGLES or not isinstance(v, bool)]
    if bad:
        return Response(400, json.dumps({"error": "invalid keys or values", "keys": bad}).encode(), _JSON)
    with _lock:
        for k, v in data.items():
            setattr(CONFIG, _TOGGLES[k], v)
    return stats_endpoint(request)
