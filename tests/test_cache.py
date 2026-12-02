#Tests for the HTTP response cache
#Run with:  python3 -m unittest discover -s tests -v
#Imports
import json
import os
import socket
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from http_server.cache import (CacheEntry, CachingHandler, ResponseCache, build_cached_handler, etag_matches, make_etag)
from http_server.integration import HOOKS
from http_server.protocol import Request, Response
from http_server.routes import dispatch
from http_server.server import HTTPServer

class FakeClock:
    def __init__(self):
        self.now = 1000.0
    def __call__(self):
        return self.now

class CountingHandler:
    # A route handler that records how often it actually runs
    def __init__(self):
        self.calls = {}
        self.lock = threading.Lock()
        self.version = 1

    def __call__(self, request):
        path = request.target.partition("?")[0]
        with self.lock:
            self.calls[path] = self.calls.get(path, 0) + 1
        if path == "/page":
            return Response(200, f"page v{self.version}".encode(), {"Content-Type": "text/html; charset=utf-8"})
        if path == "/secret":
            return Response(200, b"private", {"Cache-Control": "no-store"})
        if path == "/big":
            return Response(200, b"x" * 600 * 1024)
        if path.startswith("/api/"):
            return Response(200, b"{}", {"Content-Type": "application/json"})
        if request.method == "POST" and path == "/page":
            return Response(200, b"updated")
        return Response(404, b"Not found\n")

def request(target, method: str = "GET", **headers):
    lowered = {"host": "localhost"}
    for k, v in headers.items():
        n_k = k.replace("_", "-").lower()
        lowered[n_k] = v
    return Request(method, target, "HTTP/1.1", lowered, b"")
def entry(body: bytes, stored_at: float = 1000.0):
    return CacheEntry(body, (), make_etag(body), stored_at)

# ETag helpers
class EtagTests(unittest.TestCase):
    def test_same_body_same_etag(self):
        self.assertEqual(make_etag(b"abc"), make_etag(b"abc"))
        self.assertNotEqual(make_etag(b"abc"), make_etag(b"abd"))
        self.assertRegex(make_etag(b"abc"), r'^"[0-9a-f]{32}"$')

    def test_matching_rules(self):
        tag = make_etag(b"abc")
        self.assertTrue(etag_matches(tag, tag))
        self.assertTrue(etag_matches("W/" + tag, tag))
        self.assertTrue(etag_matches(f'"other", {tag}', tag))
        self.assertTrue(etag_matches("*", tag))
        self.assertFalse(etag_matches('"other"', tag))
        self.assertFalse(etag_matches("", tag))


#ResponseCache storage
class ResponseCacheTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.cache = ResponseCache(ttl_seconds=60, max_entries=3, clock=self.clock)

    def test_hit_and_miss_counting(self):
        self.assertIsNone(self.cache.get("/a"))
        self.cache.put("/a", entry(b"A"))
        self.assertEqual(self.cache.get("/a").body, b"A")
        stats = self.cache.stats()
        self.assertEqual((stats["hits"], stats["misses"], stats["hit_rate"]), (1, 1, 50.0))

    def test_zero_lookups_hit_rate(self):
        self.assertEqual(self.cache.stats()["hit_rate"], 0.0)

    def test_ttl_expiration(self):
        self.cache.put("/a", entry(b"A", stored_at=self.clock.now))
        self.clock.now += 59.9
        self.assertIsNotNone(self.cache.get("/a"))
        self.clock.now += 0.1
        self.assertIsNone(self.cache.get("/a"))
        self.assertEqual(self.cache.stats()["expirations"], 1)
        self.assertEqual(self.cache.stats()["entries"], 0)
    def test_ttl_change_applies_to_stored_entries(self):
        self.cache.put("/a", entry(b"A", stored_at=self.clock.now))
        self.clock.now += 30
        self.cache.set_ttl(10)
        self.assertIsNone(self.cache.get("/a"))

    def test_lru_eviction(self):
        for key in ("/a", "/b", "/c"):
            self.cache.put(key, entry(key.encode()))
        self.cache.get("/a")
        self.cache.put("/d", entry(b"D"))
        self.assertIsNone(self.cache.get("/b"))
        for key in ("/a", "/c", "/d"):
            self.assertIsNotNone(self.cache.get(key), key)
        self.assertEqual(self.cache.stats()["evictions"], 1)

    def test_shrinking_max_entries_evicts(self):
        for key in ("/a", "/b", "/c"):
            self.cache.put(key, entry(key.encode()))
        self.cache.set_max_entries(1)
        stats = self.cache.stats()
        self.assertEqual((stats["entries"], stats["evictions"]), (1, 2))
        self.assertIsNotNone(self.cache.get("/c"))

    def test_byte_limits(self):
        cache = ResponseCache(max_bytes=10, max_entry_bytes=6, clock=self.clock)
        self.assertFalse(cache.put("/huge", entry(b"x" * 7)))
        cache.put("/a", entry(b"x" * 6))
        cache.put("/b", entry(b"y" * 6))
        stats = cache.stats()
        self.assertEqual((stats["entries"], stats["bytes"]), (1, 6))
        self.assertIsNone(cache.get("/a"))
    def test_replacing_an_entry_keeps_byte_count_right(self):
        self.cache.put("/a", entry(b"12345"))
        self.cache.put("/a", entry(b"12"))
        self.assertEqual(self.cache.stats()["bytes"], 2)

    def test_disable_clears_and_blocks_storage(self):
        self.cache.put("/a", entry(b"A"))
        self.cache.set_enabled(False)
        self.assertEqual(self.cache.stats()["entries"], 0)
        self.assertFalse(self.cache.put("/a", entry(b"A")))

    def test_invalidate_path_includes_queries(self):
        for key in ("/a", "/a?x=1", "/ab"):
            self.cache.put(key, entry(key.encode()))
        self.assertEqual(self.cache.invalidate_path("/a"), 2)
        self.assertIsNotNone(self.cache.get("/ab"))

    def test_stats_is_a_snapshot_and_reset_stats(self):
        self.cache.get("/x")
        snapshot = self.cache.stats()
        snapshot["misses"] = 999
        self.assertEqual(self.cache.stats()["misses"], 1)
        self.cache.reset_stats()
        self.assertEqual(self.cache.stats()["misses"], 0)

    def test_invalid_settings_rejected(self):
        with self.assertRaises(ValueError):
            self.cache.set_ttl(-1)
        with self.assertRaises(ValueError):
            self.cache.set_max_entries(0)
        with self.assertRaises(ValueError):
            ResponseCache(max_entries=0)

#cachingHandler behaviour
class CachingHandlerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.routes = CountingHandler()
        self.cache = ResponseCache(ttl_seconds=60, clock=self.clock)
        self.handler = CachingHandler(self.routes, self.cache)

    def test_miss_then_hit(self):
        first = self.handler(request("/page"))
        second = self.handler(request("/page"))
        self.assertEqual(first.headers["X-Cache"], "MISS")
        self.assertEqual(second.headers["X-Cache"], "HIT")
        self.assertEqual(second.body, b"page v1")
        self.assertEqual(second.headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(self.routes.calls["/page"], 1)
        self.assertEqual(first.headers["ETag"], second.headers["ETag"])
        self.assertEqual(first.headers["Cache-Control"], "no-cache")

    def test_age_header_on_hit(self):
        self.handler(request("/page"))
        self.clock.now += 12
        self.assertEqual(self.handler(request("/page")).headers["Age"], "12")

    def test_if_none_match_returns_304(self):
        etag = self.handler(request("/page")).headers["ETag"]
        response = self.handler(request("/page", if_none_match=etag))
        self.assertEqual(response.status, 304)
        self.assertEqual(response.body, b"")
        self.assertEqual(response.headers["ETag"], etag)
        self.assertEqual(response.headers["Content-Type"], "text/html; charset=utf-8")
        stats = self.cache.stats()
        self.assertEqual((stats["not_modified"], stats["bytes_saved"]), (1, len(b"page v1")))
    def test_304_even_after_server_copy_expired(self):
        etag = self.handler(request("/page")).headers["ETag"]
        self.clock.now += 120
        self.assertEqual(self.handler(request("/page", if_none_match=etag)).status, 304)
        self.assertEqual(self.routes.calls["/page"], 2)

    def test_changed_content_gets_new_etag_and_200(self):
        old = self.handler(request("/page")).headers["ETag"]
        self.routes.version = 2
        self.clock.now += 120
        response = self.handler(request("/page", if_none_match=old))
        self.assertEqual(response.status, 200)
        self.assertNotEqual(response.headers["ETag"], old)

    def test_stale_etag_returns_full_body(self):
        self.handler(request("/page"))
        response = self.handler(request("/page", if_none_match='"stale"'))
        self.assertEqual((response.status, response.body), (200, b"page v1"))

    def test_head_uses_cache(self):
        self.handler(request("/page", method="HEAD"))
        self.assertEqual(self.handler(request("/page")).headers["X-Cache"], "HIT")

    def test_query_strings_are_separate_entries(self):
        self.handler(request("/page?a=1"))
        self.assertEqual(self.handler(request("/page?a=2")).headers["X-Cache"], "MISS")

    def test_api_never_cached(self):
        for _ in range(2):
            response = self.handler(request("/api/stats"))
        self.assertNotIn("X-Cache", response.headers)
        self.assertNotIn("ETag", response.headers)
        self.assertEqual(self.routes.calls["/api/stats"], 2)

    def test_no_store_and_errors_not_cached(self):
        for path in ("/secret", "/missing", "/big"):
            self.handler(request(path))
            self.handler(request(path))
            self.assertEqual(self.routes.calls[path], 2)
        self.assertEqual(self.cache.stats()["entries"], 0)

    def test_authorization_bypasses_cache(self):
        self.handler(request("/page", authorization="Basic abc"))
        self.handler(request("/page", authorization="Basic abc"))
        self.assertEqual(self.routes.calls["/page"], 2)

    def test_request_no_cache_revalidates(self):
        self.handler(request("/page"))
        self.routes.version = 2
        response = self.handler(request("/page", cache_control="no-cache"))
        self.assertEqual(response.body, b"page v2")
        self.assertEqual(self.handler(request("/page")).body, b"page v2")

    def test_no_cache_request_is_counted_as_bypass(self):
        self.handler(request("/page"))
        response = self.handler(request("/page", cache_control="no-cache"))
        self.assertEqual(response.headers["X-Cache"], "BYPASS")
        self.handler(request("/page", pragma="no-cache"))
        self.handler(request("/page"))
        stats = self.cache.stats()
        self.assertEqual((stats["hits"], stats["misses"], stats["bypasses"]), (1, 1, 2))
        self.assertEqual(stats["hit_rate"], 50.0)

    def test_head_304_saves_no_body_bytes(self):
        etag = self.handler(request("/page")).headers["ETag"]
        self.assertEqual(self.handler(request("/page", method="HEAD", if_none_match=etag)).status, 304)
        self.assertEqual(self.cache.stats()["bytes_saved"], 0)
        self.handler(request("/page", if_none_match=etag))
        self.assertEqual(self.cache.stats()["bytes_saved"], len(b"page v1"))

    def test_update_during_slow_get_does_not_store_stale_copy(self):
        entered, release = threading.Event(), threading.Event()
        version = {"value": 1}

        def slow_routes(req):
            if req.method == "GET":
                body = f"v{version['value']}".encode()
                entered.set()
                release.wait(2)
                return Response(200, body)
            version["value"] += 1
            return Response(200, b"updated")
        handler = CachingHandler(slow_routes, self.cache)
        with ThreadPoolExecutor(max_workers=1) as pool:
            slow_get = pool.submit(handler, request("/item"))
            self.assertTrue(entered.wait(2))
            handler(request("/item", method="PUT"))
            release.set()
            self.assertEqual(slow_get.result(2).body, b"v1")
        self.assertEqual(self.cache.stats()["entries"], 0, "stale v1 must not be stored")
        self.assertEqual(handler(request("/item")).body, b"v2")

    def test_unsafe_method_invalidates(self):
        self.handler(request("/page"))
        self.handler(request("/page", method="POST"))
        self.assertEqual(self.handler(request("/page")).headers["X-Cache"], "MISS")

    def test_disabled_is_plain_pass_through(self):
        self.cache.set_enabled(False)
        etag = make_etag(b"page v1")
        response = self.handler(request("/page", if_none_match=etag))
        self.assertEqual(response.status, 200)
        self.assertNotIn("ETag", response.headers)
        self.assertNotIn("X-Cache", response.headers)

    def test_concurrent_requests_keep_consistent_counts(self):
        total = 400
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(lambda i: self.handler(request(f"/page?n={i % 20}")), range(total)))
        self.assertTrue(all(r.body == b"page v1" for r in results))
        stats = self.cache.stats()
        self.assertEqual(stats["hits"] + stats["misses"], total)
        self.assertEqual(stats["entries"], 20)
        self.assertGreaterEqual(stats["hits"], total - 20 * 16)


# API integration and real TCP requests
def local_request(method, target, body = b""):
    req = Request(method, target, "HTTP/1.1", {"host": "localhost", "content-type": "application/json"}, body)
    req.client_address = ("127.0.0.1", 1)
    return req


def http(port, method, target, headers = None):
    lines = [f"{method} {target} HTTP/1.1", "Host: localhost", "Connection: close"]
    lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        raw = bytearray()
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            raw.extend(chunk)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    status = int(lines[0].split()[1])
    headers = {name.lower(): value.strip() for line in lines[1:] for name, value in [line.split(":", 1)]}
    return status, headers, body

class ApiIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.cache = ResponseCache()
        self.handler = build_cached_handler(dispatch, self.cache)

    def tearDown(self):
        HOOKS.reset()

    def test_api_cache_endpoint_reports_cache(self):
        self.handler(request("/health"))
        self.handler(request("/health"))
        response = self.handler(request("/api/cache"))
        data = json.loads(response.body)
        self.assertEqual((data["hits"], data["misses"], data["entries"]), (1, 1, 1))
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_config_endpoint_controls_cache(self):
        response = self.handler(local_request("PUT", "/api/config", b'{"cache_enabled": false, "cache_ttl_seconds": 5, "cache_max_entries": 10}'))
        self.assertEqual(response.status, 200)
        self.assertFalse(self.cache.is_enabled())
        self.assertEqual((self.cache.get_ttl(), self.cache.get_max_entries()), (5, 10))
        self.assertNotIn("X-Cache", self.handler(request("/health")).headers)

    def test_config_rejects_bad_cache_values(self):
        for body in (b'{"cache_ttl_seconds": 3601}', b'{"cache_max_entries": 0}'):
            with self.subTest(body=body):
                self.assertEqual(self.handler(local_request("PUT", "/api/config", body)).status, 400)
        self.assertEqual(self.cache.get_ttl(), 60)

class TcpCacheTests(unittest.TestCase):

    def setUp(self):
        self.cache = ResponseCache()
        self.server = HTTPServer(port=0, client_timeout=2.0, handler=build_cached_handler(dispatch, self.cache))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 3
        while not self.server.port:
            if time.monotonic() > deadline:
                self.fail("Server did not start")
            time.sleep(0.005)

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(3)
        HOOKS.reset()

    def test_304_over_tcp_has_no_body(self):
        status, headers, body = http(self.server.port, "GET", "/health")
        self.assertEqual((status, headers["x-cache"]), (200, "MISS"))
        self.assertEqual(int(headers["content-length"]), len(body))
        status, headers, body = http(self.server.port, "GET", "/health", {"If-None-Match": headers["etag"]})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertNotIn("content-length", headers)
    def test_bandwidth_difference_between_200_and_304(self):
        _, headers, full = http(self.server.port, "GET", "/health")
        _, _, empty = http(self.server.port, "GET", "/health", {"If-None-Match": headers["etag"]})
        self.assertGreater(len(full), 0)
        self.assertEqual(len(empty), 0)

    def test_toggling_cache_changes_server_behaviour(self):
        http(self.server.port, "GET", "/health")
        self.assertEqual(http(self.server.port, "GET", "/health")[1]["x-cache"], "HIT")
        self.cache.set_enabled(False)
        headers = http(self.server.port, "GET", "/health")[1]
        self.assertNotIn("x-cache", headers)
        self.assertNotIn("etag", headers)

    def test_api_responses_not_cached_over_tcp(self):
        status, headers, _ = http(self.server.port, "GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertNotIn("etag", headers)
        self.assertEqual(headers["cache-control"], "no-store")

    def test_parallel_clients(self):
        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(lambda _: http(self.server.port, "GET", "/health"), range(60)))
        self.assertTrue(all(status == 200 for status, _, _ in results))
        self.assertEqual(len({headers["etag"] for _, headers, _ in results}), 1)
        stats = self.cache.stats()
        self.assertEqual(stats["hits"] + stats["misses"], 60)

if __name__ == "__main__":
    unittest.main()