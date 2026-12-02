"""Request logging and live performance metrics for the HTTP server.

Three pieces, none of which change server.py, protocol.py or routes.py:

* ``ServerMetrics``: thread-safe counters and latency samples. ``snapshot()``
  is what ``GET /api/stats`` returns.
* ``MetricsHandler``: wraps the route handler (usually the caching handler),
  timing every request and writing one access-log line per request.
* ``MonitoredHTTPServer``: a subclass of Nand's ``HTTPServer`` that counts
  open connections and makes each client's address available to handlers.

``build_server()`` assembles the full stack (server -> metrics -> cache ->
routes) and registers it with the REST API. To run it:

    python3 -m http_server.metrics --port 8080

What is measured: latency is the time from when a request is handed to the
handler chain until the response object comes back. It excludes reading the
request from the socket and writing the response, so it is server processing
time. Requests rejected by the parser (400, 413, 431, ...) never reach a
handler, so they are not counted.
"""

import argparse
import collections
import logging
import math
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional

from .protocol import Request, Response
from .server import HTTPServer

Handler = Callable[[Request], Response]

ACCESS_LOGGER = logging.getLogger("http_server.access")

DEFAULT_LATENCY_WINDOW = 1000      # latest N requests used for average and p95
DEFAULT_RECENT_LOG_SIZE = 50       # latest N requests kept for the dashboard log
DEFAULT_RPS_WINDOW_SECONDS = 10    # throughput is measured over this sliding window
RECENT_REQUESTS_IN_SNAPSHOT = 20


def percentile(sorted_values: List[float], fraction: float) -> float:
    """Nearest-rank percentile of an already sorted list (0.0 if empty).

    Nearest-rank always returns a value that was actually observed, which is
    easier to explain than an interpolated one: p95 of 20 samples is the
    19th smallest.
    """
    if not sorted_values:
        return 0.0
    rank = max(1, math.ceil(fraction * len(sorted_values)))
    return sorted_values[rank - 1]


class ServerMetrics:
    """All counters for one server. Every method is safe to call from any thread.

    Recording a request takes the lock for a few dictionary updates only.
    ``snapshot()`` copies the latency samples under the lock and sorts them
    after releasing it, so a dashboard polling /api/stats never makes client
    threads wait on a sort.
    """

    def __init__(self, latency_window: int = DEFAULT_LATENCY_WINDOW,
                 recent_log_size: int = DEFAULT_RECENT_LOG_SIZE,
                 rps_window_seconds: int = DEFAULT_RPS_WINDOW_SECONDS,
                 clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time):
        if latency_window < 1 or recent_log_size < 1 or rps_window_seconds < 1:
            raise ValueError("Metric windows must be positive")
        self._lock = threading.Lock()
        self._clock = clock
        self._wall_clock = wall_clock
        self._latency_window = latency_window
        self._recent_log_size = recent_log_size
        self._rps_window = rps_window_seconds
        self.reset()

    def reset(self) -> None:
        """Zero everything except open connections (between benchmark runs)."""
        with self._lock:
            active = getattr(self, "_active_connections", 0)
            self._started_at = self._clock()
            self._total_requests = 0
            self._total_connections = 0
            self._active_connections = active
            self._peak_connections = active
            self._bytes_sent = 0
            self._methods: Dict[str, int] = {}
            self._status_codes: Dict[int, int] = {}
            self._latencies: Deque[float] = collections.deque(maxlen=self._latency_window)
            self._recent: Deque[Dict[str, Any]] = collections.deque(maxlen=self._recent_log_size)
            # [second, count] pairs, oldest first, for requests per second.
            self._per_second: Deque[List[int]] = collections.deque()

    # ---- recording (called by MonitoredHTTPServer and MetricsHandler)

    def connection_opened(self) -> None:
        with self._lock:
            self._active_connections += 1
            self._total_connections += 1
            self._peak_connections = max(self._peak_connections, self._active_connections)

    def connection_closed(self) -> None:
        with self._lock:
            self._active_connections = max(0, self._active_connections - 1)

    def record_request(self, method: str, target: str, status: int, latency_ms: float,
                       bytes_sent: int, client: Optional[str] = None) -> None:
        entry = {
            "time": self._wall_clock(),
            "client": client or "-",
            "method": method,
            "path": target,
            "status": status,
            "latency_ms": round(latency_ms, 3),
            "bytes": bytes_sent,
        }
        with self._lock:
            # Read the clock while holding the lock, so threads add to the per-second
            # buckets in time order and the newest bucket is always last.
            now = self._clock()
            self._total_requests += 1
            self._bytes_sent += bytes_sent
            self._methods[method] = self._methods.get(method, 0) + 1
            self._status_codes[status] = self._status_codes.get(status, 0) + 1
            self._latencies.append(latency_ms)
            self._recent.append(entry)
            second = int(now)
            if self._per_second and self._per_second[-1][0] == second:
                self._per_second[-1][1] += 1
            else:
                self._per_second.append([second, 1])
            self._drop_old_seconds_locked(now)

    def _window_start(self, now: float) -> int:
        """First second inside the window: the current second plus the W-1 before it."""
        return int(now) - (self._rps_window - 1)

    def _drop_old_seconds_locked(self, now: float) -> None:
        oldest_kept = self._window_start(now)
        while self._per_second and self._per_second[0][0] < oldest_kept:
            self._per_second.popleft()

    # ---- reading (registered as the /api/stats provider)

    def snapshot(self) -> Dict[str, Any]:
        """A new dict of plain JSON values; never resets anything."""
        now = self._clock()
        with self._lock:
            self._drop_old_seconds_locked(now)
            latencies = list(self._latencies)
            recent = list(self._recent)[-RECENT_REQUESTS_IN_SNAPSHOT:]
            in_window = sum(count for _, count in self._per_second)
            started_at = self._started_at
            data = {
                "uptime_seconds": round(now - self._started_at, 3),
                "total_requests": self._total_requests,
                "active_connections": self._active_connections,
                "peak_connections": self._peak_connections,
                "total_connections": self._total_connections,
                "bytes_sent": self._bytes_sent,
                "methods": dict(self._methods),
                "status_codes": {str(code): count
                                 for code, count in sorted(self._status_codes.items())},
            }

        latencies.sort()  # outside the lock
        # Seconds the window really covers: shorter just after start-up or a reset.
        covered = min(now - self._window_start(now), now - started_at)
        data["requests_per_second"] = round(in_window / max(covered, 1.0), 2)
        data["average_latency_ms"] = round(sum(latencies) / len(latencies), 3) if latencies else 0.0
        data["p95_latency_ms"] = round(percentile(latencies, 0.95), 3)
        data["max_latency_ms"] = round(latencies[-1], 3) if latencies else 0.0
        data["latency_samples"] = len(latencies)
        data["recent_requests"] = [dict(entry) for entry in reversed(recent)]  # newest first
        return data


# ---- per-connection context ------------------------------------------------

# Each client connection is served by exactly one thread, so a thread-local is
# a safe way for the server to tell handlers which client they are serving.
_connection = threading.local()


class MetricsHandler:
    """Times each request, records it, and writes an access-log line."""

    def __init__(self, handler: Handler, metrics: ServerMetrics):
        self.handler = handler
        self.metrics = metrics

    def __call__(self, request: Request) -> Response:
        address = getattr(_connection, "address", None)
        if address is not None and getattr(request, "client_address", None) is None:
            # Lets PUT /api/config see the client even before server.py sets it.
            request.client_address = address
        client = _format_client(getattr(request, "client_address", None))

        started = time.perf_counter()
        try:
            response = self.handler(request)
        except Exception:
            # server.py turns this into a 500; count it as one before re-raising.
            self._record(request, client, 500, 0, started)
            raise
        body_bytes = 0 if request.method == "HEAD" else len(response.body)
        self._record(request, client, response.status, body_bytes, started)
        return response

    def _record(self, request: Request, client: str, status: int, body_bytes: int,
                started: float) -> None:
        latency_ms = (time.perf_counter() - started) * 1000
        self.metrics.record_request(request.method, request.target, status, latency_ms,
                                    body_bytes, client)
        if ACCESS_LOGGER.isEnabledFor(logging.INFO):
            # Common Log Format, plus the processing time at the end.
            ACCESS_LOGGER.info('%s - - [%s] "%s %s %s" %d %d %.2fms', client,
                               time.strftime("%d/%b/%Y:%H:%M:%S %z"), request.method,
                               request.target, request.version, status, body_bytes, latency_ms)


def _format_client(address: Any) -> str:
    if isinstance(address, tuple) and address:
        return str(address[0])
    return str(address) if address else "-"


class MonitoredHTTPServer(HTTPServer):
    """Nand's server, plus connection counting and the client address."""

    def __init__(self, *args: Any, metrics: Optional[ServerMetrics] = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.metrics = metrics or ServerMetrics()

    def _serve_client(self, connection, address):
        # Runs in the client's own worker thread for the life of the connection.
        self.metrics.connection_opened()
        _connection.address = address
        try:
            super()._serve_client(connection, address)
        finally:
            _connection.address = None
            self.metrics.connection_closed()


# ---- assembling the server --------------------------------------------------

def register_with_api(metrics: ServerMetrics) -> None:
    """Expose the metrics through GET /api/stats."""
    from .integration import HOOKS

    HOOKS.register_metrics_provider(metrics.snapshot)


def build_server(host: str = "127.0.0.1", port: int = 8080, client_timeout: float = 10.0,
                 max_clients: int = 100, cache_enabled: bool = True,
                 routes: Optional[Handler] = None,
                 metrics: Optional[ServerMetrics] = None) -> MonitoredHTTPServer:
    """Server -> metrics -> cache -> routes, registered with the REST API."""
    from .cache import ResponseCache, build_cached_handler
    from .integration import HOOKS
    from .routes import dispatch

    metrics = metrics or ServerMetrics()
    cached = build_cached_handler(routes or dispatch, ResponseCache(enabled=cache_enabled))
    register_with_api(metrics)
    HOOKS.set_server_start_time(time.monotonic())
    server = MonitoredHTTPServer(host, port, handler=MetricsHandler(cached, metrics),
                               client_timeout=client_timeout, max_clients=max_clients,
                               metrics=metrics)
    HOOKS.register_setting("persistent_connections", bool,
                           server.get_persistent_connections, server.set_persistent_connections)
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the server with caching and metrics")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8080, type=int)
    parser.add_argument("--timeout", default=10.0, type=float)
    parser.add_argument("--max-clients", default=100, type=int)
    parser.add_argument("--no-cache", action="store_true", help="Start with caching disabled")
    parser.add_argument("--access-log", metavar="FILE",
                        help="Also append access-log lines to FILE")
    parser.add_argument("--quiet", action="store_true", help="Do not print access-log lines")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.quiet:
        ACCESS_LOGGER.setLevel(logging.WARNING)
    if args.access_log:
        file_handler = logging.FileHandler(args.access_log)
        file_handler.setFormatter(logging.Formatter("%(message)s"))
        ACCESS_LOGGER.addHandler(file_handler)

    server = build_server(args.host, args.port, args.timeout, args.max_clients,
                          cache_enabled=not args.no_cache)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.getLogger(__name__).info("Server stopped")


if __name__ == "__main__":
    main()
