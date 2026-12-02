# imports
import hashlib
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from .protocol import Request, Response

# constants & configuration
DEFAULT_TTL_SECONDS = 60
DEFAULT_MAX_ENTRIES = 100
DEFAULT_MAX_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_ENTRY_BYTES = 512 * 1024
MAX_TTL_SECONDS = 3600
MAX_ENTRIES_LIMIT = 10000
SAFE_METHODS = ("GET", "HEAD")
NEVER_CACHED_PREFIXES = ("/api/",)
VALIDATOR_HEADERS = ("ETag", "Cache-Control", "Content-Type", "Content-Language", "Content-Location", "Vary", "Expires")

@dataclass(frozen=True)
#One stored 200 response. Immutable, thus safe to share across threads
class CacheEntry:
    body: bytes
    headers: tuple
    etag: str
    stored_at: float
    @property
    def size(self):
        return len(self.body)

# helper functions

# Generate an ETag using the hash of the response body
def make_etag(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'

#Check if If-None-Match header matches the ETag
def etag_matches(if_none_match, etag):
    def opaque(tag):
        tag = tag.strip()
        return tag[2:] if tag.startswith("W/") else tag

    value = if_none_match.strip()
    if value == "*":
        return True
    target = opaque(etag)
    return any(opaque(candidate) == target for candidate in value.split(","))

def _directives(value):
    if not value:
        return set()
    return {part.split("=", 1)[0].strip().lower() for part in value.split(",")}

class ResponseCache:
    #thread-safe in-memory cache for HTTP responses, with TTL and size limits
    def __init__(self, ttl_seconds = DEFAULT_TTL_SECONDS, max_entries = DEFAULT_MAX_ENTRIES, max_bytes = DEFAULT_MAX_BYTES, max_entry_bytes = DEFAULT_MAX_ENTRY_BYTES, enabled = True, clock= time.monotonic):
        if ttl_seconds < 0 or max_entries < 1 or max_bytes < 1 or max_entry_bytes < 1:
            raise ValueError("Cache limits must be positive and the TTL non-negative")
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, CacheEntry] = OrderedDict()
        self._clock = clock
        self._enabled = enabled
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._max_entry_bytes = max_entry_bytes
        self._bytes = 0
        self._generation = 0
        self.reset_counters()

    def reset_counters(self):
        self._hits = 0
        self._misses = 0
        self._not_modified = 0
        self._evictions = 0
        self._expirations = 0
        self._invalidations = 0
        self._bypasses = 0
        self._bytes_saved = 0

    # settings management
    def is_enabled(self):
        with self._lock:
            return self._enabled

    #turning cache off empties it, thus re-enabled cache starts cold
    def set_enabled(self, enabled):
        with self._lock:
            self._enabled = bool(enabled)
            if not self._enabled:
                self._entries.clear()
                self._bytes = 0
                self._generation += 1

    def get_ttl(self):
        with self._lock:
            return self._ttl

    def set_ttl(self, ttl_seconds):
        if ttl_seconds < 0:
            raise ValueError("TTL must not be negative")
        with self._lock:
            self._ttl = ttl_seconds

    def get_max_entries(self):
        with self._lock:
            return self._max_entries

    def set_max_entries(self, max_entries):
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        with self._lock:
            self._max_entries = max_entries
            self.evict_locked()

    # core storage operations
    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if entry and self.is_expired_locked(entry):
                self.remove_locked(key)
                self._expirations += 1
                entry = None
            if entry is None:
                self._misses += 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            return entry

    def generation(self):
        with self._lock:
            return self._generation

    def put(self, key, entry, generation=None):
        if entry.size > self._max_entry_bytes:
            return False
        with self._lock:
            if not self._enabled:
                return False
            if generation is not None and generation != self._generation:
                return False
            if key in self._entries:
                self.remove_locked(key)
            self._entries[key] = entry
            self._bytes += entry.size
            self.evict_locked()
            return key in self._entries

    def invalidate_path(self, path):
        with self._lock:
            doomed = [key for key in self._entries if key == path or key.startswith(path + "?")]
            for key in doomed:
                self.remove_locked(key)
            self._invalidations += len(doomed)
            self._generation += 1
            return len(doomed)

    def clear(self):
        with self._lock:
            self._entries.clear()
            self._bytes = 0
            self._generation += 1

    def reset_stats(self):
        with self._lock:
            self.reset_counters()

    def stats(self):
        with self._lock:
            for key in [k for k, e in self._entries.items() if self.is_expired_locked(e)]:
                self.remove_locked(key)
                self._expirations += 1

            lookups = self._hits + self._misses
            return {
                "enabled": self._enabled, "hits": self._hits, "misses": self._misses, "bypasses": self._bypasses, "hit_rate": round(100.0 * self._hits / lookups, 2) if lookups else 0.0, "not_modified": self._not_modified,
                "bytes_saved": self._bytes_saved, "entries": len(self._entries), "max_entries": self._max_entries, "bytes": self._bytes, "max_bytes": self._max_bytes,
                "evictions": self._evictions, "expirations": self._expirations, "invalidations": self._invalidations, "ttl_seconds": self._ttl,
            }

    #internal helpers (lock held)
    def is_expired_locked(self, entry):
        return self._clock() - entry.stored_at >= self._ttl

    def remove_locked(self, key):
        entry = self._entries.pop(key)
        self._bytes -= entry.size

    def evict_locked(self):
        while self._entries and (len(self._entries) > self._max_entries or self._bytes > self._max_bytes):
            key = next(iter(self._entries))
            self.remove_locked(key)
            self._evictions += 1

    def now(self):
        return self._clock()


class CachingHandler:
    #wraps route dispatch with cache evaluation and conds
    def __init__(self, handler, cache):
        self.handler = handler
        self.cache = cache

    def __call__(self, request):
        path = request.target.partition("?")[0]
        if not self.cache.is_enabled() or not (request.method in SAFE_METHODS
            and not path.startswith(NEVER_CACHED_PREFIXES)
            and "authorization" not in request.headers
            and "range" not in request.headers
            and "if-modified-since" not in request.headers
            and "if-range" not in request.headers):
            response = self.handler(request)
            if request.method not in SAFE_METHODS and 200 <= response.status < 400:
                self.cache.invalidate_path(path)
            return response

        request_directives = (_directives(request.headers.get("cache-control")) | _directives(request.headers.get("pragma")))
        bypass = bool(request_directives & {"no-cache", "no-store"})

        if bypass:
            with self.cache._lock:
                self.cache._bypasses += 1
            entry, status = None, "BYPASS"
        else:
            entry = self.cache.get(request.target)
            status = "HIT" if entry else "MISS"

        if entry is None:
            generation = self.cache.generation()
            response = self.handler(request)

            if response.status != 200:
                return response
            # Static files own their validators and negotiated representations.
            if any(key.lower() in {"last-modified", "vary", "content-encoding"}
                   for key in response.headers):
                return response
            cache_control = next(
                (value for key, value in response.headers.items() if key.lower() == "cache-control"),
                None
            )
            directives = _directives(cache_control)
            if directives & {"no-store", "private"}:
                return response
            
            headers = dict(response.headers)
            if not any(key.lower() == "cache-control" for key in headers):
                headers["Cache-Control"] = "no-cache"
            for key in [k for k in headers if k.lower() == "etag"]:
                del headers[key]

            etag = make_etag(response.body)
            headers["ETag"] = etag
            entry = CacheEntry(response.body, tuple(headers.items()), etag, self.cache.now())

            if "no-store" not in request_directives:
                self.cache.put(request.target, entry, generation)

        if_none_match = request.headers.get("if-none-match")
        if if_none_match and etag_matches(if_none_match, entry.etag):
            with self.cache._lock:
                self.cache._not_modified += 1
                self.cache._bytes_saved += entry.size if request.method == "GET" else 0

            headers = {name: value for name, value in entry.headers
                if name.lower() in {h.lower() for h in VALIDATOR_HEADERS}}
            headers["X-Cache"] = status
            return Response(304, b"", headers)
        headers = dict(entry.headers)
        headers["X-Cache"] = status

        if status == "HIT":
            headers["Age"] = str(max(0, int(self.cache.now() - entry.stored_at)))

        return Response(200, entry.body, headers)


# API registrating and initializing
def register_with_api(cache):
    from .integration import HOOKS
    HOOKS.register_cache_stats_provider(cache.stats)
    HOOKS.register_setting("cache_enabled", bool, cache.is_enabled, cache.set_enabled)
    HOOKS.register_setting("cache_ttl_seconds", int, cache.get_ttl, cache.set_ttl, minimum=0, maximum=MAX_TTL_SECONDS)
    HOOKS.register_setting("cache_max_entries", int, cache.get_max_entries, cache.set_max_entries, minimum=1, maximum=MAX_ENTRIES_LIMIT)


def build_cached_handler(handler, cache):
    if handler is None:
        from .routes import dispatch
        handler = dispatch
    cache = cache or ResponseCache()
    register_with_api(cache)
    return CachingHandler(handler, cache)
