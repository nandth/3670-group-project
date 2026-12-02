"""Benchmarks for the HTTP server, using raw TCP sockets and the standard library only.

Scenarios (all run by default):

    concurrency   1, 10, 50 and 100 simultaneous clients
    persistent    keep-alive connections vs a new connection per request
    cache         caching enabled vs disabled (toggled through PUT /api/config)
    bandwidth     bytes per response for 200 OK vs 304 Not Modified
    reliability   malformed requests: right error status, server stays up

Usage:

    python3 -m benchmarks.benchmark                     # start a private server and test it
    python3 -m benchmarks.benchmark --quick             # small numbers, about 10 seconds
    python3 -m benchmarks.benchmark --target 127.0.0.1:8080
    python3 -m benchmarks.benchmark --scenarios cache,bandwidth --out results/run2

Results go to the output folder: results.json (every number), results.md
(tables) and one SVG chart per comparison.

Latency here is measured by the client: from starting to send a request
(including connecting, for non-persistent runs) until the whole response has
arrived. It is the latency a user would see on this machine.
"""

import argparse
import json
import os
import socket
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

if __package__ in (None, ""):  # allow "python3 benchmarks/benchmark.py" too
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from benchmarks.charts import grouped_bar_chart  # noqa: E402
else:
    from .charts import grouped_bar_chart

from http_server.metrics import percentile  # noqa: E402

BENCH_PAGE_PATH = "/bench/report"
BENCH_PAGE_WORK_MS = 20
BENCH_PAGE_BYTES = 20 * 1024


# ============================================================ HTTP client

@dataclass
class HttpResult:
    status: int
    headers: Dict[str, str]
    body: bytes
    wire_bytes: int  # everything received: status line + headers + body


class Target:
    def __init__(self, host: str, port: int, timeout: float = 10.0):
        self.host, self.port, self.timeout = host, port, timeout

    def connect(self) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock

    def __str__(self) -> str:
        return f"{self.host}:{self.port}"


def build_request(method: str, path: str, host: str, keep_alive: bool,
                  headers: Optional[Dict[str, str]] = None, body: bytes = b"") -> bytes:
    lines = [f"{method} {path} HTTP/1.1", f"Host: {host}",
             "Connection: " + ("keep-alive" if keep_alive else "close")]
    for name, value in (headers or {}).items():
        lines.append(f"{name}: {value}")
    if body:
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1") + body


def read_response(stream, method: str) -> HttpResult:
    """Read exactly one response, so the next one can follow on a kept-alive socket."""
    status_line = stream.readline()
    if not status_line:
        raise ConnectionError("Server closed the connection")
    wire = len(status_line)
    status = int(status_line.split(b" ", 2)[1])
    headers: Dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            raise ConnectionError("Connection closed inside headers")
        wire += len(line)
        if line in (b"\r\n", b"\n"):
            break
        name, _, value = line.decode("iso-8859-1").partition(":")
        headers[name.strip().lower()] = value.strip()
    body = b""
    if method != "HEAD" and status not in (204, 304) and status >= 200:
        length = int(headers.get("content-length", "0"))
        body = stream.read(length)
        if len(body) != length:
            raise ConnectionError("Connection closed inside body")
        wire += length
    return HttpResult(status, headers, body, wire)


def request_once(target: Target, method: str, path: str,
                 headers: Optional[Dict[str, str]] = None, body: bytes = b"") -> HttpResult:
    """One request on a fresh connection."""
    with target.connect() as sock, sock.makefile("rb") as stream:
        sock.sendall(build_request(method, path, target.host, False, headers, body))
        return read_response(stream, method)


# ============================================================ load generation

@dataclass
class LoadResult:
    label: str
    clients: int
    requests: int
    ok: int
    errors: int
    elapsed_s: float
    throughput_rps: float
    avg_ms: float
    p50_ms: float
    p95_ms: float
    max_ms: float
    wire_bytes: int
    bytes_per_response: float
    statuses: Dict[str, int] = field(default_factory=dict)


def _client(target: Target, path: str, count: int, keep_alive: bool,
            headers: Optional[Dict[str, str]], start: threading.Event,
            out: Dict[str, Any]) -> None:
    """One simulated user: sends ``count`` requests one after another."""
    latencies: List[float] = []
    statuses: Dict[str, int] = {}
    errors = 0
    wire = 0
    sock = stream = None
    start.wait()
    for _ in range(count):
        began = time.perf_counter()
        try:
            if sock is None:
                sock = target.connect()
                stream = sock.makefile("rb")
            sock.sendall(build_request("GET", path, target.host, keep_alive, headers))
            result = read_response(stream, "GET")
            latencies.append((time.perf_counter() - began) * 1000)
            statuses[str(result.status)] = statuses.get(str(result.status), 0) + 1
            wire += result.wire_bytes
            # 4xx and 5xx both mean the request failed. 304 is a success: it means
            # "your copy is still good".
            if result.status >= 400:
                errors += 1
            if not keep_alive or result.headers.get("connection", "").lower() == "close":
                stream.close()
                sock.close()
                sock = stream = None
        except (OSError, ValueError, IndexError):
            errors += 1
            if sock is not None:
                stream.close()
                sock.close()
            sock = stream = None
    if sock is not None:
        stream.close()
        sock.close()
    out.update(latencies=latencies, statuses=statuses, errors=errors, wire=wire)


def run_load(target: Target, label: str, path: str, clients: int, per_client: int,
             keep_alive: bool = True, headers: Optional[Dict[str, str]] = None) -> LoadResult:
    """``clients`` threads start together, each sending ``per_client`` requests."""
    start = threading.Event()
    outputs: List[Dict[str, Any]] = [{} for _ in range(clients)]
    threads = [threading.Thread(target=_client, daemon=True,
                                args=(target, path, per_client, keep_alive, headers, start,
                                      outputs[i]))
               for i in range(clients)]
    for thread in threads:
        thread.start()
    began = time.perf_counter()
    start.set()
    for thread in threads:
        thread.join()
    elapsed = time.perf_counter() - began

    latencies = sorted(l for out in outputs for l in out.get("latencies", []))
    statuses: Dict[str, int] = {}
    for out in outputs:
        for code, count in out.get("statuses", {}).items():
            statuses[code] = statuses.get(code, 0) + count
    errors = sum(out.get("errors", 0) for out in outputs)
    wire = sum(out.get("wire", 0) for out in outputs)
    total = clients * per_client
    ok = sum(count for code, count in statuses.items() if int(code) < 400)
    return LoadResult(
        label=label, clients=clients, requests=total, ok=ok, errors=errors,
        elapsed_s=round(elapsed, 4),
        throughput_rps=round(ok / elapsed, 1) if elapsed > 0 else 0.0,
        avg_ms=round(sum(latencies) / len(latencies), 3) if latencies else 0.0,
        p50_ms=round(percentile(latencies, 0.50), 3),
        p95_ms=round(percentile(latencies, 0.95), 3),
        max_ms=round(latencies[-1], 3) if latencies else 0.0,
        wire_bytes=wire,
        bytes_per_response=round(wire / len(latencies), 1) if latencies else 0.0,
        statuses=statuses)


# ============================================================ scenarios

def scenario_concurrency(target: Target, levels: List[int], per_client: int,
                         path: str) -> Dict[str, Any]:
    runs = [asdict(run_load(target, f"{n} client" + ("" if n == 1 else "s"), path, n, per_client)) for n in levels]
    return {"path": path, "per_client": per_client, "runs": runs}


def scenario_persistent(target: Target, clients: int, per_client: int,
                        path: str) -> Dict[str, Any]:
    runs = [asdict(run_load(target, "Persistent (keep-alive)", path, clients, per_client, True)),
            asdict(run_load(target, "New connection each request", path, clients, per_client,
                            False))]
    return {"path": path, "clients": clients, "per_client": per_client, "runs": runs}


def _set_cache(target: Target, enabled: bool) -> Optional[str]:
    """Toggle caching through the REST API. Returns an error message or None."""
    body = json.dumps({"cache_enabled": enabled}).encode()
    try:
        result = request_once(target, "PUT", "/api/config",
                              {"Content-Type": "application/json"}, body)
    except OSError as error:
        return f"could not reach /api/config: {error}"
    if result.status != 200:
        return f"PUT /api/config returned {result.status}: {result.body[:200]!r}"
    return None


def _cache_enabled(target: Target) -> Optional[bool]:
    try:
        result = request_once(target, "GET", "/api/config")
        return bool(json.loads(result.body).get("cache_enabled")) if result.status == 200 else None
    except (OSError, ValueError):
        return None


def _cache_hits(target: Target) -> Optional[int]:
    try:
        result = request_once(target, "GET", "/api/cache")
        return int(json.loads(result.body)["hits"]) if result.status == 200 else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def scenario_cache(target: Target, clients: int, per_client: int, path: str) -> Dict[str, Any]:
    """Cache off, then on. Each run is checked against the cache's own hit counter,
    so a path the cache never stores (like /api/...) is reported, not benchmarked.

    The hit counter is server-wide: run this with no other clients using the server,
    or their cache hits get mixed into the check.
    """
    result: Dict[str, Any] = {"path": path, "clients": clients, "per_client": per_client}
    original = _cache_enabled(target)
    if original is None:
        result["skipped"] = "cache_enabled is not available from GET /api/config"
        return result
    runs: List[Dict[str, Any]] = []
    # Every exit below returns this same `result`, so the restore check in
    # `finally` is recorded even when the scenario is skipped part-way.
    try:
        for enabled in (False, True):
            error = _set_cache(target, enabled)
            if error:
                result["skipped"] = error
                return result
            request_once(target, "GET", path)  # warm-up: fills the cache when it is on
            label = "Cache on" if enabled else "Cache off"
            hits_before = _cache_hits(target)
            run = run_load(target, label, path, clients, per_client)
            hits_after = _cache_hits(target)
            if hits_before is None or hits_after is None:
                result["skipped"] = "could not read hit counts from GET /api/cache"
                return result
            hits = hits_after - hits_before
            if run.errors:
                result["skipped"] = (f"{label}: {run.errors} of {run.requests} requests "
                                     f"failed ({run.statuses})")
                return result
            if enabled and hits < run.ok:
                result["skipped"] = (f"only {hits} of {run.ok} requests to {path} were cache "
                                     "hits; pick a cacheable page with --path")
                return result
            if not enabled and hits:
                result["skipped"] = f"the cache served {hits} hits while it was disabled"
                return result
            run_data = asdict(run)
            run_data["cache_hits"] = hits
            runs.append(run_data)
        result["runs"] = runs
        return result
    finally:
        restore_error = _set_cache(target, original)
        if restore_error:
            # Reported loudly: later runs and the demo would use the wrong setting.
            result["restore_error"] = restore_error
            print(f"WARNING: could not restore cache_enabled={original}: {restore_error}")


def scenario_bandwidth(target: Target, count: int, path: str) -> Dict[str, Any]:
    first = request_once(target, "GET", path)
    etag = first.headers.get("etag")
    if first.status != 200 or not etag:
        return {"skipped": f"{path} returned no ETag (is caching enabled?)"}
    full = run_load(target, "200 OK (full response)", path, 1, count)
    conditional = run_load(target, "304 Not Modified", path, 1, count,
                           headers={"If-None-Match": etag})
    # Only compare if every response really was what its label says.
    if full.statuses != {"200": count}:
        return {"skipped": f"expected {count} x 200 without If-None-Match, got {full.statuses}"}
    if conditional.statuses != {"304": count}:
        return {"skipped": f"expected {count} x 304 with If-None-Match, got "
                           f"{conditional.statuses}; the server may not support ETags on {path}"}
    saved = full.bytes_per_response - conditional.bytes_per_response
    return {"path": path, "etag": etag, "runs": [asdict(full), asdict(conditional)],
            "bytes_saved_per_request": round(saved, 1),
            "percent_saved": round(100 * saved / full.bytes_per_response, 1)
            if full.bytes_per_response else 0.0}


RELIABILITY_CASES: List[Tuple[str, bytes, int]] = [
    ("Malformed request line", b"GARBAGE\r\n\r\n", 400),
    ("Missing Host header (HTTP/1.1)", b"GET / HTTP/1.1\r\n\r\n", 400),
    ("Unsupported HTTP version", b"GET / HTTP/2.0\r\nHost: x\r\n\r\n", 505),
    ("Invalid Content-Length", b"POST /api/echo HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\n",
     400),
    ("Body over 1 MiB", b"POST /api/echo HTTP/1.1\r\nHost: x\r\nContent-Length: 5000000\r\n\r\n",
     413),
    ("Headers over 16 KiB", b"GET / HTTP/1.1\r\nHost: x\r\nX-Big: " + b"a" * 20000 + b"\r\n\r\n",
     431),
    ("Chunked transfer encoding",
     b"POST /api/echo HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n", 501),
    ("Malformed JSON", b"POST /api/echo HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                       b"Content-Length: 9\r\n\r\n{\"a\": tru", 400),
    ("Wrong Content-Type", b"POST /api/echo HTTP/1.1\r\nHost: x\r\nContent-Type: text/plain\r\n"
                           b"Content-Length: 2\r\n\r\n{}", 415),
    ("Unknown path", b"GET /does-not-exist HTTP/1.1\r\nHost: x\r\n\r\n", 404),
    ("Wrong method", b"DELETE /api/health HTTP/1.1\r\nHost: x\r\n\r\n", 405),
]


def _send_raw(target: Target, raw: bytes) -> Optional[int]:
    """Send raw bytes, return the status code (None if nothing came back)."""
    with target.connect() as sock:
        try:
            sock.sendall(raw)
        except OSError:
            pass  # the server may reject and close before reading everything
        data = b""
        try:
            while b"\r\n" not in data:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        except OSError:
            pass  # a reset after the response is normal for rejected uploads
    try:
        return int(data.split(b" ", 2)[1])
    except (IndexError, ValueError):
        return None


def _healthy(target: Target) -> bool:
    try:
        return request_once(target, "GET", "/health").status == 200
    except OSError:
        return False


def scenario_reliability(target: Target) -> Dict[str, Any]:
    cases = []
    for name, raw, expected in RELIABILITY_CASES:
        try:
            status = _send_raw(target, raw)
        except OSError as error:
            status, note = None, str(error)
        else:
            note = ""
        healthy = _healthy(target)
        cases.append({"case": name, "expected": expected, "actual": status,
                      "passed": status == expected and healthy,
                      "server_healthy_after": healthy, "note": note})
    # Many bad clients at once, then check good traffic still works.
    burst = [threading.Thread(target=_send_raw, args=(target, raw), daemon=True)
             for _ in range(5) for _, raw, _ in RELIABILITY_CASES]
    for thread in burst:
        thread.start()
    for thread in burst:
        thread.join()
    after = run_load(target, "Normal traffic after burst", "/health", 5, 10)
    return {"cases": cases, "passed": sum(case["passed"] for case in cases),
            "total": len(cases), "burst_requests": len(burst),
            "after_burst_ok": after.ok, "after_burst_total": after.requests}


# ============================================================ private server

def bench_routes(dispatch: Callable) -> Callable:
    """Adds /bench/report: a cacheable page that takes ~20 ms to generate.

    It stands in for an expensive page (a database query or template render)
    so the cache comparison has something to save.
    """
    page = (("<p>" + "benchmark payload " * 40 + "</p>\n") * 64).encode()[:BENCH_PAGE_BYTES]

    def handler(request):
        from http_server.protocol import Response
        if request.target.partition("?")[0] == BENCH_PAGE_PATH and request.method in ("GET",
                                                                                     "HEAD"):
            time.sleep(BENCH_PAGE_WORK_MS / 1000)
            return Response(200, page, {"Content-Type": "text/html; charset=utf-8"})
        return dispatch(request)
    return handler


class PrivateServer:
    """Runs the full server stack (metrics, cache, API) on a free local port."""

    def __init__(self, max_clients: int = 300) -> None:
        import logging
        from http_server.metrics import ACCESS_LOGGER, build_server
        from http_server.routes import dispatch

        ACCESS_LOGGER.setLevel(logging.WARNING)  # thousands of lines would slow it down
        self.server = build_server("127.0.0.1", 0, client_timeout=10.0,
                                   max_clients=max_clients, routes=bench_routes(dispatch))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 5
        while not self.server.port:
            if time.monotonic() > deadline:
                raise RuntimeError("Benchmark server did not start")
            time.sleep(0.01)
        self.target = Target("127.0.0.1", self.server.port)

    def close(self) -> None:
        self.server.shutdown()
        self.thread.join(5)


# ============================================================ output

def write_charts(results: Dict[str, Any], out_dir: str) -> List[str]:
    written: List[str] = []

    def chart(name: str, *args: Any, **kwargs: Any) -> None:
        path = os.path.join(out_dir, name)
        grouped_bar_chart(path, *args, **kwargs)
        written.append(path)

    scenarios = results["scenarios"]
    conc = scenarios.get("concurrency")
    if conc and "runs" in conc:
        labels = [str(run["clients"]) for run in conc["runs"]]
        chart("concurrency_throughput.svg", "Throughput by number of simultaneous clients",
              f"GET {conc['path']}, {conc['per_client']} requests per client",
              labels, {"Throughput": [r["throughput_rps"] for r in conc["runs"]]},
              "requests / second", "simultaneous clients")
        chart("concurrency_latency.svg", "Latency by number of simultaneous clients",
              f"GET {conc['path']}, measured by the client", labels,
              {"Average": [r["avg_ms"] for r in conc["runs"]],
               "95th percentile": [r["p95_ms"] for r in conc["runs"]]},
              "milliseconds", "simultaneous clients")

    pers = scenarios.get("persistent")
    if pers and "runs" in pers:
        labels = ["Keep-alive", "New connection"]
        chart("persistent_throughput.svg", "Persistent vs new connection per request",
              f"{pers['clients']} clients x {pers['per_client']} requests to GET {pers['path']}",
              labels, {"Throughput": [r["throughput_rps"] for r in pers["runs"]]},
              "requests / second")
        chart("persistent_latency.svg", "Latency: persistent vs new connection per request",
              "New connections pay for a TCP handshake on every request", labels,
              {"Average": [r["avg_ms"] for r in pers["runs"]],
               "95th percentile": [r["p95_ms"] for r in pers["runs"]]}, "milliseconds")

    cache = scenarios.get("cache")
    if cache and "runs" in cache:
        labels = ["Cache off", "Cache on"]
        chart("cache_latency.svg", "Latency with caching off vs on",
              f"{cache['clients']} clients x {cache['per_client']} requests to GET {cache['path']}",
              labels, {"Average": [r["avg_ms"] for r in cache["runs"]],
                       "95th percentile": [r["p95_ms"] for r in cache["runs"]]}, "milliseconds")
        chart("cache_throughput.svg", "Throughput with caching off vs on",
              f"GET {cache['path']}", labels,
              {"Throughput": [r["throughput_rps"] for r in cache["runs"]]}, "requests / second")

    band = scenarios.get("bandwidth")
    if band and "runs" in band:
        chart("bandwidth_200_vs_304.svg", "Bytes received per response: 200 vs 304",
              f"GET {band['path']}, headers + body; 304 saves {band['percent_saved']}%",
              ["200 OK", "304 Not Modified"],
              {"Bytes": [r["bytes_per_response"] for r in band["runs"]]}, "bytes per response")
    return written


def _table(runs: List[Dict[str, Any]]) -> List[str]:
    lines = ["| Run | Requests | Errors | Throughput (req/s) | Avg (ms) | p95 (ms) | Max (ms) "
             "| Bytes/response |",
             "|---|---|---|---|---|---|---|---|"]
    for r in runs:
        lines.append(f"| {r['label']} | {r['requests']} | {r['errors']} | {r['throughput_rps']} "
                     f"| {r['avg_ms']} | {r['p95_ms']} | {r['max_ms']} | {r['bytes_per_response']} |")
    return lines


def write_markdown(results: Dict[str, Any], path: str) -> None:
    lines = ["# Benchmark results", "",
             f"Target: `{results['target']}`  ", f"Started: {results['started']}  ",
             f"Python {results['python']} on {results['platform']}", ""]
    titles = {"concurrency": "Simultaneous clients", "persistent": "Persistent connections",
              "cache": "Caching", "bandwidth": "Bandwidth: 200 vs 304"}
    for key, title in titles.items():
        data = results["scenarios"].get(key)
        if not data:
            continue
        lines += [f"## {title}", ""]
        # Shown whether or not the scenario finished.
        if data.get("restore_error"):
            lines += [f"**Warning:** the original cache setting could not be restored: "
                      f"{data['restore_error']}", ""]
        if "skipped" in data:
            lines += [f"Skipped: {data['skipped']}", ""]
            continue
        lines += _table(data["runs"]) + [""]
        if key == "cache":
            lines += ["Hit counts come from the server-wide counter in `/api/cache`, so this "
                      "run assumes no other clients were using the server.", ""]
        if key == "bandwidth":
            lines += [f"304 saves {data['bytes_saved_per_request']} bytes per request "
                      f"({data['percent_saved']}%).", ""]
    rel = results["scenarios"].get("reliability")
    if rel:
        lines += ["## Reliability", "", "| Case | Expected | Actual | Server healthy after | Pass |",
                  "|---|---|---|---|---|"]
        for case in rel["cases"]:
            lines.append(f"| {case['case']} | {case['expected']} | {case['actual']} | "
                         f"{'yes' if case['server_healthy_after'] else 'NO'} | "
                         f"{'yes' if case['passed'] else 'NO'} |")
        lines += ["", f"{rel['passed']}/{rel['total']} cases passed. After a burst of "
                      f"{rel['burst_requests']} malformed requests, "
                      f"{rel['after_burst_ok']}/{rel['after_burst_total']} normal requests "
                      "succeeded.", ""]
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


# ============================================================ main

ALL_SCENARIOS = ("concurrency", "persistent", "cache", "bandwidth", "reliability")


def run_benchmarks(target: Target, scenarios: Tuple[str, ...], quick: bool,
                   page_path: str, log: Callable[[str], None] = print) -> Dict[str, Any]:
    import platform
    scale = 0.2 if quick else 1.0

    def n(value: int) -> int:
        return max(1, int(value * scale))

    results: Dict[str, Any] = {
        "target": str(target), "started": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        "python": platform.python_version(), "platform": platform.platform(),
        "quick": quick, "scenarios": {}}
    plan = {
        "concurrency": lambda: scenario_concurrency(target, [1, 10, 50, 100], n(10) if quick
                                                    else 5, "/api/delay?ms=50"),
        "persistent": lambda: scenario_persistent(target, 10, n(200), "/"),
        "cache": lambda: scenario_cache(target, 10, n(20), page_path),
        "bandwidth": lambda: scenario_bandwidth(target, n(50), page_path),
        "reliability": lambda: scenario_reliability(target),
    }
    for name in scenarios:
        log(f"running {name} ...")
        began = time.perf_counter()
        results["scenarios"][name] = plan[name]()
        log(f"  done in {time.perf_counter() - began:.1f}s")
    try:
        stats = request_once(target, "GET", "/api/stats")
        if stats.status == 200:
            results["server_stats"] = json.loads(stats.body)
    except (OSError, ValueError):
        pass
    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark the HTTP server")
    parser.add_argument("--target", help="host:port of a running server "
                                         "(default: start a private one)")
    parser.add_argument("--scenarios", default=",".join(ALL_SCENARIOS),
                        help="comma-separated subset of: " + ", ".join(ALL_SCENARIOS))
    parser.add_argument("--quick", action="store_true", help="fewer requests, for a fast check")
    parser.add_argument("--path", help="page used for the cache and bandwidth runs "
                                       f"(default {BENCH_PAGE_PATH} on the private server, /health otherwise)")
    parser.add_argument("--out", default="benchmark_results", help="output folder")
    args = parser.parse_args(argv)

    scenarios = tuple(s.strip() for s in args.scenarios.split(",") if s.strip())
    unknown = set(scenarios) - set(ALL_SCENARIOS)
    if unknown:
        parser.error("unknown scenario: " + ", ".join(sorted(unknown)))

    private = None
    if args.target:
        host, _, port = args.target.rpartition(":")
        target = Target(host or "127.0.0.1", int(port))
        page_path = args.path or "/health"
        if "concurrency" in scenarios:
            print("note: 100 simultaneous clients needs the server started with "
                  "--max-clients above 100")
    else:
        private = PrivateServer()
        target = private.target
        page_path = args.path or BENCH_PAGE_PATH
        print(f"started a private server on {target}")

    try:
        results = run_benchmarks(target, scenarios, args.quick, page_path)
    finally:
        if private:
            private.close()

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "results.json"), "w", encoding="utf-8") as handle:
        json.dump(results, handle, indent=2)
    write_markdown(results, os.path.join(args.out, "results.md"))
    charts = write_charts(results, args.out)
    print(f"wrote results.json, results.md and {len(charts)} charts to {args.out}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
