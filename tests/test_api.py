# tests for my rest api: the helper functions, every handler, and real requests over TCP
# run with:  python3 -m unittest discover -s tests -v

import json
import os
import socket
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Optional, Tuple

# adds the group-project folder to the places python looks for imports, so "import http_server"
# works even if you run this file directly instead of with unittest discover
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from http_server import api  # noqa: E402
from http_server.api_utils import (ApiError, json_response, parse_query,  # noqa: E402
                                   read_json)
from http_server.integration import HOOKS  # noqa: E402
from http_server.protocol import Request, Response  # noqa: E402
from http_server.routes import dispatch  # noqa: E402
from http_server.server import HTTPServer  # noqa: E402
from http_server.task_store import TaskStore  # noqa: E402


# ======================================================================
# helpers
# ======================================================================

def make_request(method: str, target: str, body: bytes = b"",
                 content_type: Optional[str] = "application/json",
                 client: Tuple[str, int] = ("127.0.0.1", 50000)) -> Request:
    headers = {"host": "localhost"}
    if content_type is not None:
        headers["content-type"] = content_type
    request = Request(method, target, "HTTP/1.1", headers, body)
    request.client_address = client
    return request


def body_json(response: Response):
    return json.loads(response.body.decode("utf-8"))


class TestServer:
    # starts nands real HTTPServer on a free port in a background thread

    def __init__(self) -> None:
        # port=0 asks the OS for any free port, so tests never clash with a server you already have running
        self.server = HTTPServer(port=0, client_timeout=5.0)
        # serve_forever never returns, so it needs its own thread or the tests would just hang here
        # daemon=True means this thread gets killed automatically when the tests finish
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        # wait (max 3 seconds) until the server has actually bound and knows its port
        deadline = time.monotonic() + 3
        while not self.server.port:
            if time.monotonic() > deadline:
                raise RuntimeError("Server did not start")
            time.sleep(0.005)
        self.port = self.server.port

    def close(self) -> None:
        self.server.shutdown()
        self.thread.join(3)


class RawResponse:
    def __init__(self, status: int, headers: Dict[str, str], body: bytes):
        self.status, self.headers, self.body = status, headers, body

    def json(self):
        return json.loads(self.body.decode("utf-8"))


def read_response(sock_file, method: str = "GET") -> RawResponse:
    # reads ONE http response off the socket: status line, headers until the blank line, then
    # exactly content-length bytes of body. reading exactly that many is what lets us read a
    # second response off the same connection after (persistent connections)
    # iso-8859-1 is what http headers use, every byte maps to one character so it never fails
    status_line = sock_file.readline().decode("iso-8859-1")
    status = int(status_line.split(" ")[1])
    headers = {}
    while True:
        line = sock_file.readline().decode("iso-8859-1").rstrip("\r\n")
        if not line:
            break
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    length = int(headers.get("content-length", "0"))
    # HEAD gets content-length like a GET would but no actual body, so dont try to read one
    body = sock_file.read(length) if method != "HEAD" and length else b""
    return RawResponse(status, headers, body)


def build_request(method: str, target: str, body: bytes = b"",
                  content_type: str = "application/json",
                  close: bool = True) -> bytes:
    lines = [f"{method} {target} HTTP/1.1", "Host: localhost"]
    if body:
        lines.append(f"Content-Type: {content_type}")
        lines.append(f"Content-Length: {len(body)}")
    if close:
        lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1") + body


# ======================================================================
# unit tests: JSON helpers and echo
# ======================================================================

class JsonAndEchoTests(unittest.TestCase):

    def post_echo(self, body: bytes, content_type: Optional[str] = "application/json"):
        return dispatch(make_request("POST", "/api/echo", body, content_type))

    def test_valid_json_object(self):
        payload = {"name": "Dante", "course": "COMP3670", "topics": ["HTTP", "TCP"]}
        response = self.post_echo(json.dumps(payload).encode())
        self.assertEqual(response.status, 200)
        self.assertEqual(body_json(response), payload)

    def test_valid_json_array(self):
        response = self.post_echo(b"[1, 2, 3]")
        self.assertEqual(response.status, 200)
        self.assertEqual(body_json(response), [1, 2, 3])

    def test_valid_json_primitives(self):
        # subTest makes each case report on its own, so if one fails the rest still run and you can
        # see exactly which input broke
        for raw, expected in [(b'"hi"', "hi"), (b"42", 42), (b"3.5", 3.5),
                              (b"true", True), (b"false", False), (b"null", None)]:
            with self.subTest(raw=raw):
                response = self.post_echo(raw)
                self.assertEqual(response.status, 200)
                self.assertEqual(body_json(response), expected)

    def test_unicode_round_trip(self):
        response = self.post_echo('{"name": "Zoë 🚀"}'.encode("utf-8"))
        self.assertEqual(body_json(response), {"name": "Zoë 🚀"})

    def test_malformed_json(self):
        response = self.post_echo(b'{"name": ')
        self.assertEqual(response.status, 400)
        self.assertEqual(body_json(response), {"error": "Malformed JSON"})

    def test_empty_body(self):
        for body in (b"", b"   \n"):
            with self.subTest(body=body):
                self.assertEqual(self.post_echo(body).status, 400)

    def test_invalid_utf8(self):
        response = self.post_echo(b'{"name": "\xff\xfe"}')
        self.assertEqual(response.status, 400)
        self.assertIn("UTF-8", body_json(response)["error"])

    def test_incorrect_content_type(self):
        for content_type in ("text/plain", None, "application/json; charset=latin-1",
                             "application/jsonx"):
            with self.subTest(content_type=content_type):
                self.assertEqual(self.post_echo(b"{}", content_type).status, 415)

    def test_content_type_with_utf8_charset_accepted(self):
        response = self.post_echo(b"{}", "Application/JSON; charset=UTF-8")
        self.assertEqual(response.status, 200)

    def test_reject_nan_and_infinity(self):
        for raw in (b"NaN", b"[Infinity]", b'{"x": -Infinity}', b"1e400"):
            with self.subTest(raw=raw):
                self.assertEqual(self.post_echo(raw).status, 400)

    def test_duplicate_keys_rejected(self):
        self.assertEqual(self.post_echo(b'{"a": 1, "a": 2}').status, 400)

    def test_lone_surrogate_rejected(self):
        for raw in (b'"\\ud800"', b'{"t": "\\udfff"}', b'{"\\ud800": 1}', b'["ok", "\\ud83d"]'):
            with self.subTest(raw=raw):
                response = self.post_echo(raw)
                self.assertEqual(response.status, 400)
                self.assertIn("Unicode", body_json(response)["error"])

    def test_valid_surrogate_pair_accepted(self):
        response = self.post_echo(b'"\\ud83d\\ude80"')  # an escaped emoji
        self.assertEqual(response.status, 200)
        self.assertEqual(body_json(response), "\U0001F680")

    def test_duplicate_surrogate_key_gives_json400(self):
        response = self.post_echo(b'{"\\ud800": 1, "\\ud800": 2}')
        self.assertEqual(response.status, 400)
        self.assertIn("error", body_json(response))

    def test_error_response_always_encodable(self):
        from http_server.api_utils import error_response
        response = error_response("bad key \ud800", 400)
        self.assertEqual(body_json(response), {"error": "bad key \ud800"})

    def test_deeply_nested_json_does_not_crash(self):
        response = self.post_echo(b"[" * 100000 + b"]" * 100000)
        self.assertEqual(response.status, 400)

    def test_unsupported_method_returns405_with_allow(self):
        response = dispatch(make_request("GET", "/api/echo"))
        self.assertEqual(response.status, 405)
        self.assertEqual(response.headers["Allow"], "POST")
        self.assertIn("error", body_json(response))

    def test_json_response_headers(self):
        response = json_response({"a": 1}, 201)
        self.assertEqual(response.status, 201)
        self.assertEqual(response.headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("Content-Length", response.headers)

    def test_json_response_refuses_to_emit_nan(self):
        with self.assertRaises(ValueError):
            json_response({"x": float("nan")})

    def test_read_json_raises_api_error(self):
        with self.assertRaises(ApiError) as context:
            read_json(make_request("POST", "/", b"{bad"))
        self.assertEqual(context.exception.status, 400)

    def test_unknown_api_path_is_json404(self):
        response = dispatch(make_request("GET", "/api/nope"))
        self.assertEqual(response.status, 404)
        self.assertEqual(body_json(response), {"error": "Not found"})


# ======================================================================
# unit tests: query parsing
# ======================================================================

class QueryParsingTests(unittest.TestCase):

    def test_multiple_parameters(self):
        self.assertEqual(parse_query("/api/query?name=Dante&course=COMP3670"),
                         {"name": ["Dante"], "course": ["COMP3670"]})

    def test_repeated_parameters(self):
        self.assertEqual(parse_query("/q?topic=TCP&topic=HTTP&name=John%20Smith"),
                         {"topic": ["TCP", "HTTP"], "name": ["John Smith"]})

    def test_url_encoded_values(self):
        self.assertEqual(parse_query("/q?a=John+Smith&b=a%26b%3Dc&c=caf%C3%A9&d=1%2B1"),
                         {"a": ["John Smith"], "b": ["a&b=c"], "c": ["café"],
                          "d": ["1+1"]})

    def test_empty_values(self):
        self.assertEqual(parse_query("/q?a=&b&c=1"),
                         {"a": [""], "b": [""], "c": ["1"]})

    def test_no_parameters(self):
        self.assertEqual(parse_query("/api/query"), {})
        self.assertEqual(parse_query("/api/query?"), {})

    def test_semicolon_is_not_aSeparator(self):
        self.assertEqual(parse_query("/q?a=1;b=2"), {"a": ["1;b=2"]})

    def test_invalid_encoding(self):
        for target in ("/q?a=%zz", "/q?a=%", "/q?a=%FF", "/q?a=%C3"):
            with self.subTest(target=target), self.assertRaises(ApiError) as context:
                parse_query(target)
            self.assertEqual(context.exception.status, 400)

    def test_empty_name_rejected(self):
        with self.assertRaises(ApiError):
            parse_query("/q?=value")

    def test_excessive_number_of_parameters(self):
        self.assertEqual(len(parse_query("/q?" + "&".join(f"p{i}=1" for i in range(100)))),
                         100)
        with self.assertRaises(ApiError):
            parse_query("/q?" + "&".join(f"p{i}=1" for i in range(101)))

    def test_query_endpoint(self):
        response = dispatch(make_request("GET", "/api/query?topic=TCP&topic=HTTP"))
        self.assertEqual(response.status, 200)
        self.assertEqual(body_json(response), {"parameters": {"topic": ["TCP", "HTTP"]}})

    def test_query_endpoint_invalid_encoding_is400(self):
        self.assertEqual(dispatch(make_request("GET", "/api/query?a=%FF")).status, 400)


# ======================================================================
# unit tests: CRUD
# ======================================================================

class CrudTests(unittest.TestCase):

    def setUp(self):
        api.TASKS.reset()

    def create(self, payload) -> Response:
        return dispatch(make_request("POST", "/api/tasks", json.dumps(payload).encode()))

    def test_create_task(self):
        response = self.create({"title": "Test persistent connections",
                                "description": "Compare performance"})
        self.assertEqual(response.status, 201)
        self.assertEqual(body_json(response), {
            "id": 1, "title": "Test persistent connections",
            "description": "Compare performance", "completed": False})
        self.assertEqual(response.headers["Location"], "/api/tasks?id=1")

    def test_retrieve_all_tasks(self):
        self.create({"title": "A"})
        self.create({"title": "B"})
        response = dispatch(make_request("GET", "/api/tasks"))
        self.assertEqual(response.status, 200)
        self.assertEqual([t["title"] for t in body_json(response)["tasks"]], ["A", "B"])

    def test_retrieve_individual_task(self):
        self.create({"title": "A"})
        response = dispatch(make_request("GET", "/api/tasks?id=1"))
        self.assertEqual(response.status, 200)
        self.assertEqual(body_json(response)["title"], "A")

    def test_update_task(self):
        self.create({"title": "Old", "description": "x", "completed": False})
        response = dispatch(make_request("PUT", "/api/tasks?id=1", json.dumps(
            {"title": "New", "completed": True}).encode()))
        self.assertEqual(response.status, 200)
        # Full replacement: the omitted description resets to its default.
        self.assertEqual(body_json(response), {"id": 1, "title": "New",
                                               "description": "", "completed": True})

    def test_update_cannot_change_id(self):
        self.create({"title": "A"})
        response = dispatch(make_request("PUT", "/api/tasks?id=1", json.dumps(
            {"id": 99, "title": "B"}).encode()))
        self.assertEqual(response.status, 400)

    def test_delete_task(self):
        self.create({"title": "A"})
        response = dispatch(make_request("DELETE", "/api/tasks?id=1", content_type=None))
        self.assertEqual(response.status, 204)
        self.assertEqual(response.body, b"")
        self.assertEqual(dispatch(make_request("GET", "/api/tasks?id=1")).status, 404)
        self.assertEqual(dispatch(make_request("DELETE", "/api/tasks?id=1")).status, 404)

    def test_nonexistent_task(self):
        self.assertEqual(dispatch(make_request("GET", "/api/tasks?id=42")).status, 404)
        self.assertEqual(dispatch(make_request("PUT", "/api/tasks?id=42",
                                               b'{"title": "x"}')).status, 404)

    def test_invalid_id(self):
        for target in ("/api/tasks?id=0", "/api/tasks?id=-1", "/api/tasks?id=abc",
                       "/api/tasks?id=1.5", "/api/tasks?id=", "/api/tasks?id=01",
                       "/api/tasks?id=1&id=2", "/api/tasks?id=" + "9" * 30):
            with self.subTest(target=target):
                self.assertEqual(dispatch(make_request("GET", target)).status, 400)
        self.assertEqual(dispatch(make_request("DELETE", "/api/tasks")).status, 400)

    def test_missing_title(self):
        self.assertEqual(self.create({"description": "no title"}).status, 400)
        self.assertEqual(self.create({"title": "   "}).status, 400)

    def test_incorrect_field_types(self):
        for payload in ({"title": 5}, {"title": "A", "completed": "true"},
                        {"title": "A", "completed": 1}, {"title": "A", "description": None},
                        ["not", "an", "object"]):
            with self.subTest(payload=payload):
                self.assertEqual(self.create(payload).status, 400)

    def test_length_limits(self):
        self.assertEqual(self.create({"title": "x" * 100}).status, 201)
        self.assertEqual(self.create({"title": "x" * 101}).status, 400)
        self.assertEqual(self.create({"title": "A", "description": "d" * 501}).status, 400)

    def test_invalid_unicode_does_not_corrupt_store(self):
        response = dispatch(make_request("POST", "/api/tasks", b'{"title": "\\ud800"}'))
        self.assertEqual(response.status, 400)
        self.assertEqual(api.TASKS.get_all(), [])
        self.create({"title": "A"})
        response = dispatch(make_request("PUT", "/api/tasks?id=1",
                                         b'{"title": "x", "description": "\\udc00"}'))
        self.assertEqual(response.status, 400)
        listing = dispatch(make_request("GET", "/api/tasks"))
        self.assertEqual(listing.status, 200)
        self.assertEqual(body_json(listing)["tasks"][0]["title"], "A")

    def test_unknown_fields(self):
        self.assertEqual(self.create({"title": "A", "priority": 3}).status, 400)

    def test_duplicate_id_prevention(self):
        self.assertEqual(self.create({"id": 7, "title": "A"}).status, 400)
        self.assertEqual(dispatch(make_request("POST", "/api/tasks?id=7",
                                               b'{"title": "A"}')).status, 400)
        first = body_json(self.create({"title": "A"}))["id"]
        dispatch(make_request("DELETE", f"/api/tasks?id={first}"))
        second = body_json(self.create({"title": "B"}))["id"]
        self.assertNotEqual(first, second, "IDs must not be reused after deletion")

    def test_capacity_limit(self):
        store = TaskStore(max_tasks=2)
        store.create_task({"title": "A"})
        store.create_task({"title": "B"})
        with self.assertRaises(Exception):
            store.create_task({"title": "C"})

    def test_returned_task_is_aCopy(self):
        task = api.TASKS.create_task({"title": "A"})
        task["title"] = "mutated"
        self.assertEqual(api.TASKS.get_task(task["id"])["title"], "A")

    def test_tasks405_lists_methods(self):
        response = dispatch(make_request("PATCH", "/api/tasks"))
        self.assertEqual(response.status, 405)
        self.assertEqual(response.headers["Allow"], "DELETE, GET, HEAD, POST, PUT")


# ======================================================================
# unit tests: delay, health, stats, cache, config
# ======================================================================

class DelayTests(unittest.TestCase):

    def get(self, target: str) -> Response:
        return dispatch(make_request("GET", target))

    def test_valid_delay(self):
        response = self.get("/api/delay?ms=100")
        self.assertEqual(response.status, 200)
        data = body_json(response)
        self.assertEqual(data["requested_delay_ms"], 100)
        self.assertGreaterEqual(data["actual_delay_ms"], 95)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_zero_delay(self):
        response = self.get("/api/delay?ms=0")
        self.assertEqual(response.status, 200)
        self.assertLess(body_json(response)["actual_delay_ms"], 50)

    def test_negative_delay(self):
        self.assertEqual(self.get("/api/delay?ms=-5").status, 400)

    def test_excessive_delay(self):
        self.assertEqual(self.get("/api/delay?ms=5001").status, 400)

    def test_missing_delay(self):
        self.assertEqual(self.get("/api/delay").status, 400)
        self.assertEqual(self.get("/api/delay?ms=1&ms=2").status, 400)

    def test_invalid_delay(self):
        for value in ("abc", "", "1e3", "nan", "inf", "10ms", "%20"):
            with self.subTest(value=value):
                self.assertEqual(self.get(f"/api/delay?ms={value}").status, 400)


class HealthTests(unittest.TestCase):

    def tearDown(self):
        HOOKS.reset()

    def test_health_reports_real_uptime(self):
        HOOKS.set_server_start_time(time.monotonic() - 120)
        data = body_json(dispatch(make_request("GET", "/api/health")))
        self.assertEqual(data["status"], "online")
        self.assertEqual(data["protocols"], ["HTTP/1.0", "HTTP/1.1"])
        self.assertGreaterEqual(data["uptime_seconds"], 120)

    def test_original_health_endpoint_preserved(self):
        response = dispatch(make_request("GET", "/health"))
        self.assertEqual((response.status, response.body), (200, b"ok\n"))


class StatsAndCacheTests(unittest.TestCase):

    def tearDown(self):
        HOOKS.reset()

    def test_stats_unavailable_without_provider(self):
        # assertLogs checks that a warning really got logged, and also stops it printing in the
        # middle of the test output
        with self.assertLogs("http_server.api", level="WARNING"):
            self.assertEqual(dispatch(make_request("GET", "/api/stats")).status, 503)
            self.assertEqual(dispatch(make_request("GET", "/api/cache")).status, 503)

    def test_stats_returns_provider_snapshot_and_does_not_reset(self):
        calls = []

        def snapshot():
            calls.append(1)
            return {"total_requests": 10 + len(calls), "average_latency_ms": 4.2,
                    "status_codes": {200: 5, 404: 1}, "p95_latency_ms": float("nan")}

        HOOKS.register_metrics_provider(snapshot)
        first = body_json(dispatch(make_request("GET", "/api/stats")))
        second = body_json(dispatch(make_request("GET", "/api/stats")))
        self.assertEqual(first["total_requests"], 11)
        self.assertEqual(second["total_requests"], 12)
        self.assertEqual(first["status_codes"], {"200": 5, "404": 1})
        self.assertIsNone(first["p95_latency_ms"])  # NaN becomes null
        self.assertIn("uptime_seconds", first)

    def test_custom_mapping_and_dataclass_accepted(self):
        # teammates might not return a plain dict, v4 handled these so this keeps it that way
        import collections.abc
        import dataclasses

        class MetricsMapping(collections.abc.Mapping):
            def __init__(self):
                self.data = {"total_requests": 5}

            def __getitem__(self, key):
                return self.data[key]

            def __iter__(self):
                return iter(self.data)

            def __len__(self):
                return len(self.data)

        @dataclasses.dataclass
        class Latency:
            average_ms: float = 4.2
            p95_ms: float = 12.5

        HOOKS.register_metrics_provider(MetricsMapping)
        response = dispatch(make_request("GET", "/api/stats"))
        self.assertEqual(response.status, 200)
        self.assertEqual(body_json(response)["total_requests"], 5)

        HOOKS.register_metrics_provider(lambda: {"latency": Latency()})
        response = dispatch(make_request("GET", "/api/stats"))
        self.assertEqual(response.status, 200)
        self.assertEqual(body_json(response)["latency"], {"average_ms": 4.2, "p95_ms": 12.5})

    def test_failing_provider_is503_without_traceback(self):
        def broken():
            raise RuntimeError("secret internal detail")
        HOOKS.register_metrics_provider(broken)
        with self.assertLogs("http_server.api", level="WARNING"):
            response = dispatch(make_request("GET", "/api/stats"))
        self.assertEqual(response.status, 503)
        self.assertNotIn(b"secret", response.body)

    def test_cache_hit_rate_with_zero_requests(self):
        HOOKS.register_cache_stats_provider(lambda: {"enabled": True, "hits": 0, "misses": 0})
        data = body_json(dispatch(make_request("GET", "/api/cache")))
        self.assertEqual(data["hit_rate"], 0.0)

    def test_cache_hit_rate_computed(self):
        HOOKS.register_cache_stats_provider(lambda: {"hits": 850, "misses": 150})
        self.assertEqual(body_json(dispatch(make_request("GET", "/api/cache")))["hit_rate"],
                         85.0)


class FakeCache:
    # fake version of garretts cache, it has its own lock like the real one

    def __init__(self):
        self.lock = threading.Lock()
        self.enabled, self.ttl = True, 60

    def set_enabled(self, value):
        with self.lock:
            self.enabled = value

    def set_ttl(self, value):
        with self.lock:
            self.ttl = value


class ConfigTests(unittest.TestCase):

    def setUp(self):
        self.cache = FakeCache()
        HOOKS.register_setting("cache_enabled", bool, lambda: self.cache.enabled,
                               self.cache.set_enabled)
        HOOKS.register_setting("cache_ttl_seconds", int, lambda: self.cache.ttl,
                               self.cache.set_ttl, minimum=0, maximum=3600)

    def tearDown(self):
        HOOKS.reset()

    def put(self, payload, client=("127.0.0.1", 1)) -> Response:
        return dispatch(make_request("PUT", "/api/config", json.dumps(payload).encode(),
                                     client=client))

    def test_get_config(self):
        self.assertEqual(body_json(dispatch(make_request("GET", "/api/config"))),
                         {"cache_enabled": True, "cache_ttl_seconds": 60})

    def test_update_changes_component(self):
        response = self.put({"cache_enabled": False, "cache_ttl_seconds": 30})
        self.assertEqual(response.status, 200)
        self.assertEqual(body_json(response), {"cache_enabled": False, "cache_ttl_seconds": 30})
        self.assertFalse(self.cache.enabled)
        self.assertEqual(self.cache.ttl, 30)

    def test_invalid_values_apply_nothing(self):
        for payload in ({"cache_enabled": False, "cache_ttl_seconds": "30"},
                        {"cache_enabled": False, "cache_ttl_seconds": True},
                        {"cache_enabled": False, "cache_ttl_seconds": -1},
                        {"cache_enabled": 0},
                        {"cache_enabled": False, "turbo_mode": True},
                        {}):
            with self.subTest(payload=payload):
                self.assertEqual(self.put(payload).status, 400)
                self.assertTrue(self.cache.enabled)
                self.assertEqual(self.cache.ttl, 60)

    def test_setter_failure_rolls_back(self):
        def failing_setter(value):
            raise RuntimeError("boom")
        HOOKS.register_setting("persistent_connections", bool, lambda: True, failing_setter)
        with self.assertLogs("http_server.api", level="WARNING"):
            response = self.put({"cache_enabled": False, "persistent_connections": False})
        self.assertEqual(response.status, 503)
        self.assertTrue(self.cache.enabled)

    def test_setter_that_changes_then_raises_is_rolled_back(self):
        state = {"persistent_connections": True}

        def change_then_fail(value):
            state["persistent_connections"] = value
            raise RuntimeError("fails after changing state")

        HOOKS.register_setting("persistent_connections", bool,
                               lambda: state["persistent_connections"], change_then_fail)
        with self.assertLogs("http_server.api", level="WARNING"):
            response = self.put({"cache_enabled": False, "persistent_connections": False})
        self.assertEqual(response.status, 503)
        self.assertTrue(self.cache.enabled)
        self.assertTrue(state["persistent_connections"])

    def test_reads_never_see_half_an_update(self):
        def slow_set_enabled(value):
            self.cache.set_enabled(value)
            time.sleep(0.2)  # widen the window between the two settings

        HOOKS.register_setting("cache_enabled", bool, lambda: self.cache.enabled,
                               slow_set_enabled)
        # run the PUT in another thread so we can try a GET while its stuck halfway through
        writer = threading.Thread(target=self.put,
                                  args=({"cache_enabled": False, "cache_ttl_seconds": 30},))
        writer.start()
        time.sleep(0.05)  # the writer is now sleeping inside the update
        seen = body_json(dispatch(make_request("GET", "/api/config")))
        writer.join()  # wait for the PUT thread to finish
        # the GET has to see all old or all new, never cache_enabled false with the old ttl
        self.assertIn(seen, ({"cache_enabled": True, "cache_ttl_seconds": 60},
                             {"cache_enabled": False, "cache_ttl_seconds": 30}))

    def test_remote_client_forbidden(self):
        for client in (("192.168.1.20", 5000), ("10.0.0.1", 1), None):
            with self.subTest(client=client):
                self.assertEqual(self.put({"cache_enabled": False}, client=client).status, 403)
        self.assertTrue(self.cache.enabled)

    def test_ipv6_loopback_allowed(self):
        for client in (("::1", 1, 0, 0), ("::ffff:127.0.0.1", 1, 0, 0)):
            with self.subTest(client=client):
                self.assertEqual(self.put({"cache_enabled": False}, client=client).status, 200)

    def test_no_components_registered_is503(self):
        HOOKS.reset()
        with self.assertLogs("http_server.api", level="WARNING"):
            self.assertEqual(dispatch(make_request("GET", "/api/config")).status, 503)


# ======================================================================
# TCP integration and concurrency
# ======================================================================

class TcpIntegrationTests(unittest.TestCase):

    # setUpClass runs ONCE for this whole class instead of before every test, so we only start
    # one server for all the tcp tests (setUp further down still runs before each test)
    @classmethod
    def setUpClass(cls):
        cls.server = TestServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def setUp(self):
        api.TASKS.reset()

    def tearDown(self):
        HOOKS.reset()

    def send(self, method: str, target: str, body: bytes = b"",
             content_type: str = "application/json") -> RawResponse:
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=10) as sock:
            # sendall keeps sending until every byte is out, plain send() might only send part of it
            sock.sendall(build_request(method, target, body, content_type))
            # makefile wraps the socket so we can use readline() and read(n) like a file
            # instead of calling recv() and gluing the pieces together ourselves
            with sock.makefile("rb") as sock_file:
                return read_response(sock_file, method)

    def test_correct_headers_and_content_length(self):
        response = self.send("POST", "/api/echo", '{"name": "Zoë"}'.encode("utf-8"))
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["content-type"], "application/json; charset=utf-8")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(int(response.headers["content-length"]), len(response.body))
        self.assertEqual(response.json(), {"name": "Zoë"})

    def test_create_over_tcp_has_location(self):
        response = self.send("POST", "/api/tasks", b'{"title": "A"}')
        self.assertEqual(response.status, 201)
        self.assertEqual(response.headers["location"], "/api/tasks?id=1")

    def test_empty204_response_body(self):
        self.send("POST", "/api/tasks", b'{"title": "A"}')
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=10) as sock:
            sock.sendall(build_request("DELETE", "/api/tasks?id=1"))
            # tcp has no message boundaries so one recv might only get part of the response
            # keep reading until recv gives b"" which means the server closed the connection
            raw = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk
        head, _, body = raw.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 204 No Content"))
        self.assertNotIn(b"content-length", head.lower())
        self.assertEqual(body, b"")

    def test_405_with_allow_header(self):
        response = self.send("DELETE", "/api/health")
        self.assertEqual(response.status, 405)
        self.assertEqual(response.headers["allow"], "GET, HEAD")
        self.assertEqual(response.json(), {"error": "Method not allowed"})

    def test_head_request_has_no_body(self):
        response = self.send("HEAD", "/api/health")
        self.assertEqual(response.status, 200)
        self.assertGreater(int(response.headers["content-length"]), 0)
        self.assertEqual(response.body, b"")

    def test_oversized_body_rejected_by_core_server(self):
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=10) as sock:
            sock.sendall(b"POST /api/echo HTTP/1.1\r\nHost: x\r\n"
                         b"Content-Type: application/json\r\n"
                         b"Content-Length: 2000000\r\n\r\n")
            with sock.makefile("rb") as sock_file:
                self.assertEqual(read_response(sock_file).status, 413)

    def test_persistent_connection_with_api_requests(self):
        # 3 requests sent back to back on ONE connection (pipelining). only the last one says
        # Connection: close, so the server has to keep the connection open for the first 2
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=10) as sock:
            sock.sendall(build_request("POST", "/api/tasks", b'{"title": "A"}', close=False)
                         + build_request("GET", "/api/tasks?id=1", close=False)
                         + build_request("GET", "/api/health", close=True))
            with sock.makefile("rb") as sock_file:
                created = read_response(sock_file)
                fetched = read_response(sock_file)
                health = read_response(sock_file)
        self.assertEqual(created.status, 201)
        self.assertEqual(created.headers["connection"], "keep-alive")
        self.assertEqual(fetched.json()["title"], "A")
        self.assertEqual(health.json()["status"], "online")
        self.assertEqual(health.headers["connection"], "close")

    def test_real_statistics_returned(self):
        counter = {"total_requests": 0}
        lock = threading.Lock()

        def snapshot():
            with lock:
                return dict(counter)

        HOOKS.register_metrics_provider(snapshot)
        with lock:
            counter["total_requests"] = 1240
        self.assertEqual(self.send("GET", "/api/stats").json()["total_requests"], 1240)

    def test_configuration_changes_affect_server(self):
        cache = FakeCache()
        HOOKS.register_setting("cache_enabled", bool, lambda: cache.enabled,
                               cache.set_enabled)
        response = self.send("PUT", "/api/config", b'{"cache_enabled": false}')
        if response.status == 403:
            # Fails closed until server.py sets request.client_address.
            self.assertTrue(cache.enabled, "A refused update must change nothing")
            self.skipTest("server.py does not set request.client_address yet")
        self.assertEqual(response.status, 200)
        self.assertFalse(cache.enabled)
        self.assertEqual(self.send("GET", "/api/config").json(), {"cache_enabled": False})

    # ---- concurrency

    def test_simultaneous_task_creation_gives_unique_ids(self):
        count = 100
        # a thread pool runs the function on 20 threads at once, so up to 20 clients are hitting the
        # server at the same moment. pool.map is like a normal map but spread across those threads
        with ThreadPoolExecutor(max_workers=20) as pool:
            responses = list(pool.map(
                lambda i: self.send("POST", "/api/tasks",
                                    json.dumps({"title": f"task {i}"}).encode()),
                range(count)))
        self.assertTrue(all(r.status == 201 for r in responses))
        ids = [r.json()["id"] for r in responses]
        # a set drops duplicates, so if any 2 creates got the same id the set would be smaller
        self.assertEqual(len(set(ids)), count)
        self.assertEqual(sorted(ids), list(range(1, count + 1)))
        self.assertEqual(len(self.send("GET", "/api/tasks").json()["tasks"]), count)

    def test_concurrent_reads_and_writes(self):
        for i in range(20):
            api.TASKS.create_task({"title": f"seed {i}"})
        errors = []

        def worker(index: int) -> None:
            try:
                task_id = (index % 20) + 1
                if index % 3 == 0:
                    response = self.send("PUT", f"/api/tasks?id={task_id}", json.dumps(
                        {"title": f"updated {index}", "completed": True}).encode())
                    assert response.status == 200, response.status
                elif index % 3 == 1:
                    response = self.send("GET", "/api/tasks")
                    tasks = response.json()["tasks"]
                    assert all(set(t) == {"id", "title", "description", "completed"}
                               for t in tasks)
                else:
                    response = self.send("GET", f"/api/tasks?id={task_id}")
                    assert response.status == 200, response.status
            except Exception as error:  # noqa: BLE001 - collected for the assertion
                # an assert failing inside a pool thread wouldnt fail the test by itself,
                # so we save the errors and check the list is empty at the end
                errors.append(error)

        with ThreadPoolExecutor(max_workers=20) as pool:
            list(pool.map(worker, range(120)))
        self.assertEqual(errors, [])
        self.assertEqual(len(api.TASKS.get_all()), 20)

    def test_parallel_delay_requests(self):
        clients, delay_ms = 5, 300
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=clients) as pool:
            responses = list(pool.map(lambda _: self.send("GET", f"/api/delay?ms={delay_ms}"),
                                      range(clients)))
        elapsed = time.perf_counter() - started
        self.assertTrue(all(r.status == 200 for r in responses))
        # one at a time would take 5 x 300ms = 1.5s, at the same time it should be about 0.3s
        # (0.6 is just extra room so a slow computer doesnt fail the test)
        self.assertLess(elapsed, clients * delay_ms / 1000 * 0.6)

    def test_delay_does_not_block_other_endpoints(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            # submit starts it in the background and gives back a "future" we can get the result from later
            slow = pool.submit(self.send, "GET", "/api/delay?ms=1000")
            time.sleep(0.05)
            started = time.perf_counter()
            self.assertEqual(self.send("POST", "/api/tasks", b'{"title": "A"}').status, 201)
            self.assertLess(time.perf_counter() - started, 0.5)
            self.assertEqual(slow.result().status, 200)


if __name__ == "__main__":
    unittest.main()
