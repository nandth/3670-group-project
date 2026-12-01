"""Tests for request metrics, access logging and the benchmark tool.

Run with:  python3 -m unittest discover -s tests -v
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ElementTree
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from benchmarks import benchmark  # noqa: E402
from benchmarks.charts import grouped_bar_chart, nice_ceiling  # noqa: E402
from http_server.integration import HOOKS  # noqa: E402
from http_server.metrics import (MetricsHandler, ServerMetrics, build_server,  # noqa: E402
                                 percentile)
from http_server.protocol import Request, Response  # noqa: E402


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def request(target: str = "/", method: str = "GET") -> Request:
    return Request(method, target, "HTTP/1.1", {"host": "localhost"}, b"")


# ======================================================================
# ServerMetrics
# ======================================================================

class PercentileTests(unittest.TestCase):

    def test_nearest_rank(self):
        values = sorted(float(v) for v in range(1, 21))  # 1..20
        self.assertEqual(percentile(values, 0.95), 19.0)
        self.assertEqual(percentile(values, 0.50), 10.0)
        self.assertEqual(percentile([7.0], 0.95), 7.0)
        self.assertEqual(percentile([], 0.95), 0.0)


class ServerMetricsTests(unittest.TestCase):

    def setUp(self):
        self.clock = FakeClock()
        self.metrics = ServerMetrics(latency_window=100, recent_log_size=5,
                                     rps_window_seconds=10, clock=self.clock)

    def test_empty_snapshot(self):
        data = self.metrics.snapshot()
        self.assertEqual(data["total_requests"], 0)
        self.assertEqual((data["average_latency_ms"], data["p95_latency_ms"]), (0.0, 0.0))
        self.assertEqual(data["requests_per_second"], 0.0)
        self.assertEqual(data["recent_requests"], [])
        json.dumps(data, allow_nan=False)  # must always be valid JSON

    def test_counts_methods_statuses_and_bytes(self):
        self.metrics.record_request("GET", "/", 200, 2.0, 100)
        self.metrics.record_request("GET", "/x", 404, 1.0, 10)
        self.metrics.record_request("POST", "/api/tasks", 201, 3.0, 50)
        data = self.metrics.snapshot()
        self.assertEqual(data["total_requests"], 3)
        self.assertEqual(data["methods"], {"GET": 2, "POST": 1})
        self.assertEqual(data["status_codes"], {"200": 1, "201": 1, "404": 1})
        self.assertEqual(data["bytes_sent"], 160)
        self.assertEqual(data["average_latency_ms"], 2.0)
        self.assertEqual(data["max_latency_ms"], 3.0)

    def test_p95_and_latency_window(self):
        for latency in range(1, 201):  # only the latest 100 (101..200) are kept
            self.metrics.record_request("GET", "/", 200, float(latency), 0)
        data = self.metrics.snapshot()
        self.assertEqual(data["latency_samples"], 100)
        self.assertEqual(data["p95_latency_ms"], 195.0)
        self.assertEqual(data["total_requests"], 200)  # totals are all-time

    def test_requests_per_second_sliding_window(self):
        for _ in range(30):
            self.metrics.record_request("GET", "/", 200, 1.0, 0)
        self.clock.now += 0.5
        self.assertEqual(self.metrics.snapshot()["requests_per_second"], 30.0)  # 30 in <1 s
        self.clock.now += 8.5                                    # t = 9 s: window is seconds 0-9
        self.assertEqual(self.metrics.snapshot()["requests_per_second"], 3.33)  # 30 / 9 s
        self.clock.now += 20
        self.assertEqual(self.metrics.snapshot()["requests_per_second"], 0.0)   # aged out

    def test_recent_requests_newest_first_and_capped(self):
        for index in range(8):
            self.metrics.record_request("GET", f"/{index}", 200, 1.0, 0, client="127.0.0.1")
        recent = self.metrics.snapshot()["recent_requests"]
        self.assertEqual([entry["path"] for entry in recent], ["/7", "/6", "/5", "/4", "/3"])
        self.assertEqual(recent[0]["client"], "127.0.0.1")

    def test_connections(self):
        self.metrics.connection_opened()
        self.metrics.connection_opened()
        self.metrics.connection_closed()
        data = self.metrics.snapshot()
        self.assertEqual((data["active_connections"], data["peak_connections"],
                          data["total_connections"]), (1, 2, 2))

    def test_snapshot_is_a_copy_and_does_not_reset(self):
        self.metrics.record_request("GET", "/", 200, 1.0, 0)
        first = self.metrics.snapshot()
        first["methods"]["GET"] = 999
        self.assertEqual(self.metrics.snapshot()["methods"], {"GET": 1})
        self.assertEqual(self.metrics.snapshot()["total_requests"], 1)

    def test_reset_keeps_open_connections(self):
        self.metrics.connection_opened()
        self.metrics.record_request("GET", "/", 200, 1.0, 0)
        self.metrics.reset()
        data = self.metrics.snapshot()
        self.assertEqual((data["total_requests"], data["active_connections"]), (0, 1))

    def test_concurrent_recording(self):
        metrics = ServerMetrics()

        def worker(_):
            for _ in range(500):
                metrics.record_request("GET", "/", 200, 1.0, 1)

        with ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(worker, range(16)))
        data = metrics.snapshot()
        self.assertEqual((data["total_requests"], data["bytes_sent"]), (8000, 8000))
        self.assertEqual(data["status_codes"], {"200": 8000})

    def test_clock_read_while_holding_lock(self):
        # Otherwise two threads could add per-second buckets out of time order.
        seen = []
        holder = []

        def clock():
            if holder:  # the constructor also reads the clock, before holder is filled
                seen.append(holder[0]._lock.locked())
            return 1000.0

        metrics = ServerMetrics(clock=clock)
        holder.append(metrics)
        metrics.record_request("GET", "/", 200, 1.0, 0)
        self.assertEqual(seen, [True])

    def test_invalid_windows_rejected(self):
        with self.assertRaises(ValueError):
            ServerMetrics(latency_window=0)


# ======================================================================
# MetricsHandler
# ======================================================================

class MetricsHandlerTests(unittest.TestCase):

    def setUp(self):
        self.metrics = ServerMetrics()

    def test_records_status_bytes_and_logs(self):
        handler = MetricsHandler(lambda r: Response(201, b"hello"), self.metrics)
        req = request("/api/tasks", "POST")
        req.client_address = ("127.0.0.1", 5000)
        with self.assertLogs("http_server.access", level="INFO") as logs:
            self.assertEqual(handler(req).status, 201)
        self.assertRegex(logs.output[0],
                         r'127\.0\.0\.1 - - \[.+\] "POST /api/tasks HTTP/1\.1" 201 5 \d+\.\d\dms')
        data = self.metrics.snapshot()
        self.assertEqual((data["status_codes"], data["bytes_sent"]), ({"201": 1}, 5))

    def test_head_counts_no_body_bytes(self):
        handler = MetricsHandler(lambda r: Response(200, b"hello"), self.metrics)
        with self.assertLogs("http_server.access", level="INFO"):
            handler(request("/", "HEAD"))
        self.assertEqual(self.metrics.snapshot()["bytes_sent"], 0)

    def test_handler_exception_counted_as_500_and_reraised(self):
        def broken(_):
            raise RuntimeError("boom")
        handler = MetricsHandler(broken, self.metrics)
        with self.assertLogs("http_server.access", level="INFO"), \
                self.assertRaises(RuntimeError):
            handler(request())
        self.assertEqual(self.metrics.snapshot()["status_codes"], {"500": 1})

    def test_latency_is_measured(self):
        def slow(_):
            time.sleep(0.05)
            return Response(200, b"")
        with self.assertLogs("http_server.access", level="INFO"):
            MetricsHandler(slow, self.metrics)(request())
        self.assertGreaterEqual(self.metrics.snapshot()["average_latency_ms"], 45)


# ======================================================================
# Full server over TCP
# ======================================================================

def raw_exchange(port: int, raw: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(raw)
        data = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                return data
            data += chunk


class MonitoredServerTests(unittest.TestCase):

    def setUp(self):
        self.metrics = ServerMetrics()
        self.server = build_server(port=0, client_timeout=2.0, metrics=self.metrics)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 3
        while not self.server.port:
            if time.monotonic() > deadline:
                self.fail("Server did not start")
            time.sleep(0.005)
        self.port = self.server.port

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(3)
        HOOKS.reset()

    def wait_for(self, condition, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail("condition not met in time")
            time.sleep(0.01)

    def test_active_connections_tracked(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            self.wait_for(lambda: self.metrics.snapshot()["active_connections"] == 1)
            sock.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            while sock.recv(4096):
                pass
        self.wait_for(lambda: self.metrics.snapshot()["active_connections"] == 0)
        self.assertEqual(self.metrics.snapshot()["total_connections"], 1)

    def test_api_stats_returns_real_metrics(self):
        with self.assertLogs("http_server.access", level="INFO"):
            for _ in range(3):
                raw_exchange(self.port, b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            raw = raw_exchange(self.port,
                               b"GET /api/stats HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        stats = json.loads(raw.partition(b"\r\n\r\n")[2])
        self.assertEqual(stats["total_requests"], 3)  # counted before /api/stats itself
        self.assertEqual(stats["status_codes"], {"200": 3})
        self.assertGreaterEqual(stats["active_connections"], 1)  # the stats request itself
        self.assertEqual(stats["recent_requests"][0]["client"], "127.0.0.1")

    def test_config_put_works_without_server_patch(self):
        # MonitoredHTTPServer supplies the client address, so loopback PUTs are allowed.
        body = b'{"cache_enabled": false}'
        with self.assertLogs("http_server.access", level="INFO"):
            raw = raw_exchange(self.port, b"PUT /api/config HTTP/1.1\r\nHost: x\r\n"
                                          b"Content-Type: application/json\r\nConnection: close\r\n"
                                          b"Content-Length: " + str(len(body)).encode()
                                          + b"\r\n\r\n" + body)
        self.assertTrue(raw.startswith(b"HTTP/1.1 200 "), raw[:80])
        self.assertFalse(json.loads(raw.partition(b"\r\n\r\n")[2])["cache_enabled"])

    def test_parse_errors_are_not_counted(self):
        raw_exchange(self.port, b"GARBAGE\r\n\r\n")
        self.assertEqual(self.metrics.snapshot()["total_requests"], 0)


# ======================================================================
# Charts and benchmark tool
# ======================================================================

class ChartTests(unittest.TestCase):

    def test_nice_ceiling(self):
        self.assertEqual(nice_ceiling(0), 1.0)
        self.assertEqual(nice_ceiling(87), 100)
        self.assertEqual(nice_ceiling(1260), 2000)
        self.assertEqual(nice_ceiling(21000), 25000)

    def test_chart_is_valid_svg(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "chart.svg")
            grouped_bar_chart(path, "Title & <test>", "sub", ["1", "10"],
                              {"Average": [1.5, 2.5], "95th percentile": [3.0, 0.0]}, "ms")
            root = ElementTree.parse(path).getroot()
            self.assertTrue(root.tag.endswith("svg"))
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            self.assertIn("Title &amp; &lt;test&gt;", text)
            self.assertIn("95th percentile", text)  # legend for two series

    def test_chart_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            grouped_bar_chart(os.devnull, "t", "s", ["a"], {"x": [1, 2]}, "ms")
        with self.assertRaises(ValueError):
            grouped_bar_chart(os.devnull, "t", "s", ["a"], {"a": [1], "b": [1], "c": [1]}, "ms")


class FakeServer:
    """Answers every request the same way, ignoring the request completely."""

    def __init__(self, response: bytes) -> None:
        self.response = response
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(20)
        self.target = benchmark.Target("127.0.0.1", self.listener.getsockname()[1])
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        with connection, connection.makefile("rb") as stream:
            try:
                while stream.readline():
                    while stream.readline() not in (b"\r\n", b""):
                        pass
                    connection.sendall(self.response)
            except OSError:
                pass

    def close(self) -> None:
        self.listener.close()


class BenchmarkValidationTests(unittest.TestCase):
    """The benchmark must not report results the server did not really produce."""

    def test_4xx_responses_are_errors(self):
        server = FakeServer(b"HTTP/1.1 404 Not Found\r\nContent-Length: 9\r\n\r\nnot found")
        try:
            result = benchmark.run_load(server.target, "t", "/", 2, 3)
        finally:
            server.close()
        self.assertEqual((result.ok, result.errors), (0, 6))
        self.assertEqual(result.throughput_rps, 0.0)

    def test_bandwidth_rejected_when_server_never_sends_304(self):
        server = FakeServer(b'HTTP/1.1 200 OK\r\nETag: "x"\r\nContent-Length: 5\r\n\r\nhello')
        try:
            data = benchmark.scenario_bandwidth(server.target, 3, "/")
        finally:
            server.close()
        self.assertIn("skipped", data)
        self.assertIn("304", data["skipped"])


class BenchmarkToolTests(unittest.TestCase):
    """A tiny end-to-end run against a private server."""

    @classmethod
    def setUpClass(cls):
        cls.private = benchmark.PrivateServer()
        cls.target = cls.private.target

    @classmethod
    def tearDownClass(cls):
        cls.private.close()
        HOOKS.reset()

    def test_load_run(self):
        result = benchmark.run_load(self.target, "t", "/health", clients=4, per_client=5)
        self.assertEqual((result.requests, result.ok, result.errors), (20, 20, 0))
        self.assertGreater(result.throughput_rps, 0)
        self.assertLessEqual(result.avg_ms, result.max_ms)

    def test_keep_alive_and_close_both_work(self):
        for keep_alive in (True, False):
            with self.subTest(keep_alive=keep_alive):
                result = benchmark.run_load(self.target, "t", "/", 2, 5, keep_alive)
                self.assertEqual(result.ok, 10)

    def test_cache_scenario_restores_setting(self):
        data = benchmark.scenario_cache(self.target, 2, 3, benchmark.BENCH_PAGE_PATH)
        self.assertEqual([run["label"] for run in data["runs"]], ["Cache off", "Cache on"])
        self.assertTrue(benchmark._cache_enabled(self.target))

    def test_cache_scenario_counts_real_hits(self):
        data = benchmark.scenario_cache(self.target, 2, 3, benchmark.BENCH_PAGE_PATH)
        self.assertEqual([run["cache_hits"] for run in data["runs"]], [0, 6])

    def test_cache_scenario_rejects_uncacheable_path(self):
        data = benchmark.scenario_cache(self.target, 2, 3, "/api/health")
        self.assertIn("cache hits", data["skipped"])
        self.assertTrue(benchmark._cache_enabled(self.target))  # still restored

    def test_cache_restore_failure_is_reported(self):
        real_set_cache = benchmark._set_cache
        calls = []

        def fail_on_restore(target, enabled):
            calls.append(enabled)
            if len(calls) == 3:  # off, on, then the restore
                return "simulated failure"
            return real_set_cache(target, enabled)

        with mock.patch.object(benchmark, "_set_cache", fail_on_restore), \
                mock.patch("builtins.print"):
            data = benchmark.scenario_cache(self.target, 1, 2, benchmark.BENCH_PAGE_PATH)
        real_set_cache(self.target, True)  # put it back for the other tests
        self.assertEqual(data["restore_error"], "simulated failure")

    def test_restore_failure_reported_even_when_skipped(self):
        real_set_cache = benchmark._set_cache
        calls = []

        def fail_on_restore(target, enabled):
            calls.append(enabled)
            if len(calls) == 3:  # off, on, then the restore
                return "simulated failure"
            return real_set_cache(target, enabled)

        with mock.patch.object(benchmark, "_set_cache", fail_on_restore), \
                mock.patch("builtins.print"):
            # /api/health is never cached, so the scenario is skipped part-way.
            data = benchmark.scenario_cache(self.target, 1, 2, "/api/health")
        real_set_cache(self.target, True)
        self.assertIn("skipped", data)
        self.assertEqual(data["restore_error"], "simulated failure")

        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "results.md")
            benchmark.write_markdown({"target": "t", "started": "s", "python": "3",
                                      "platform": "p", "scenarios": {"cache": data}}, path)
            with open(path, encoding="utf-8") as handle:
                report = handle.read()
        self.assertIn("could not be restored: simulated failure", report)
        self.assertIn("Skipped:", report)

    def test_bandwidth_scenario(self):
        data = benchmark.scenario_bandwidth(self.target, 3, benchmark.BENCH_PAGE_PATH)
        full, not_modified = data["runs"]
        self.assertEqual(not_modified["statuses"], {"304": 3})
        self.assertGreater(full["bytes_per_response"], 20000)
        self.assertLess(not_modified["bytes_per_response"], 500)

    def test_reliability_scenario(self):
        data = benchmark.scenario_reliability(self.target)
        failed = [case for case in data["cases"] if not case["passed"]]
        self.assertEqual(failed, [])
        self.assertEqual(data["after_burst_ok"], data["after_burst_total"])

    def test_full_quick_run_writes_outputs(self):
        with tempfile.TemporaryDirectory() as folder:
            results = benchmark.run_benchmarks(self.target, ("persistent", "bandwidth"), True,
                                               benchmark.BENCH_PAGE_PATH, log=lambda _: None)
            benchmark.write_markdown(results, os.path.join(folder, "results.md"))
            charts = benchmark.write_charts(results, folder)
            self.assertEqual(len(charts), 3)
            self.assertIn("server_stats", results)
            with open(os.path.join(folder, "results.md"), encoding="utf-8") as handle:
                self.assertIn("Persistent connections", handle.read())


if __name__ == "__main__":
    unittest.main()
