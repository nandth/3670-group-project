## Logging, metrics and benchmarks

### Running the full server

```bash
python3 -m http_server.metrics --port 8080                     # metrics + cache + API
python3 -m http_server.metrics --port 8080 --access-log access.log
python3 -m http_server.metrics --port 8080 --no-cache --quiet  # cache off, no log lines
```

This starts Nand's server with every component plugged in:
server → metrics → cache → routes. `/api/stats`, `/api/cache` and `/api/config` all
work immediately. It takes the same `--host`, `--timeout` and `--max-clients` options
as `python3 -m http_server.server`.

### Access log

One line per request, in Common Log Format plus the processing time:

```
127.0.0.1 - - [30/Nov/2026:16:47:41 -0500] "GET /api/health HTTP/1.1" 200 78 0.08ms
```

The fields are: client, `-`, `-`, time, request line, status, body bytes, and server
processing time. The lines go to the `http_server.access` logger, so they are printed
by default and can also be written to a file with `--access-log`.

### Metrics (`GET /api/stats`)

```json
{"uptime_seconds": 360.2, "total_requests": 1240, "active_connections": 8,
 "peak_connections": 21, "total_connections": 310, "bytes_sent": 512000,
 "methods": {"GET": 1000, "POST": 200, "PUT": 30, "DELETE": 10},
 "status_codes": {"200": 1100, "201": 100, "400": 20, "404": 20},
 "requests_per_second": 32.8, "average_latency_ms": 4.2, "p95_latency_ms": 12.5,
 "max_latency_ms": 40.1, "latency_samples": 1000,
 "recent_requests": [{"time": 1796075261.08, "client": "127.0.0.1", "method": "GET",
                      "path": "/", "status": 200, "latency_ms": 0.1, "bytes": 35}]}
```

| Field | Meaning |
|---|---|
| `total_requests`, `methods`, `status_codes`, `bytes_sent` | All-time counts since start-up |
| `active_connections` / `peak_connections` / `total_connections` | Open now / most open at once / opened since start-up |
| `requests_per_second` | Requests in the last 10 seconds ÷ 10 (or ÷ uptime, if the server has run for less than 10 s) |
| `average_latency_ms`, `p95_latency_ms`, `max_latency_ms` | Over the latest 1,000 requests. p95 uses nearest rank, so it is always a latency that actually happened. |
| `recent_requests` | The latest 20 requests, newest first, for the dashboard's request log. `time` is a Unix timestamp. |

**What latency means here:** the time from when a request is handed to the handlers
until the response is ready. It does not include reading the request or sending the
response over the network. That is the benchmark's job, which measures from the
client side.

**What is not counted:** requests rejected by the parser before they reach a handler
(malformed requests, 413, 431, and so on).

Every request is counted, including the dashboard's own polling of `/api/stats`. At
one poll per second, that adds 1 to `requests_per_second`.

### How it plugs in without changing other files

* `MetricsHandler` wraps the handler chain, the same way the cache does.
* `MonitoredHTTPServer` subclasses `HTTPServer` and overrides `_serve_client`, which
  runs once per connection in that client's own thread. It counts connections and
  stores the client's address in a thread-local. `MetricsHandler` then copies that
  address onto `request.client_address`. That gives the access log its client
  column, and it means `PUT /api/config` works without the change to `server.py`.
* `build_server()` assembles the stack and registers the metrics with the REST API.
  If Nand wants `python3 -m http_server.server` to run the full stack, his `main()`
  can call `build_server(...)` instead of `HTTPServer(...)`.

All counters sit behind one lock. Recording a request is a few dictionary updates.
`snapshot()` copies the latency samples while holding the lock, then sorts them
after releasing it.

### Benchmarks

```bash
python3 -m benchmarks.benchmark                          # full run, about 5 seconds
python3 -m benchmarks.benchmark --quick                  # smaller numbers
python3 -m benchmarks.benchmark --target 127.0.0.1:8080  # test a server already running
python3 -m benchmarks.benchmark --scenarios cache,bandwidth --out results/run2
```

By default the benchmark starts its own private copy of the full server on a free
port, so the results don't depend on anyone's settings. That private server adds one
extra page, `/bench/report`: 20 KB that takes about 20 ms to produce, standing in for
an expensive page so the cache comparison has something to save.

| Scenario | What it does |
|---|---|
| `concurrency` | 1, 10, 50 and 100 clients at once, each sending 5 × `GET /api/delay?ms=50` |
| `persistent` | 10 clients × 200 × `GET /`, first over one kept-alive connection each, then with a new connection per request |
| `cache` | 10 clients × 20 × `GET /bench/report`, with the cache turned off and then on through `PUT /api/config`. The original setting is restored afterwards. |
| `bandwidth` | 50 × `GET /bench/report`, without and then with `If-None-Match`, counting every byte received |
| `reliability` | 11 kinds of malformed request, checks each gets the right status and the server stays healthy, then a burst of 55 at once followed by normal traffic |

Latency is measured by the client: from starting to send (including the TCP connect,
when a new connection is used) until the whole response has arrived.

**Checks before anything is reported:**

* Any 4xx or 5xx response counts as an error, not a success, and is left out of
  throughput. 304 counts as a success.
* `bandwidth` only compares the two runs if every plain request got a 200 and every
  conditional request got a 304. Otherwise it is marked skipped, with the status codes
  it actually got.
* `cache` reads the hit counter from `/api/cache` before and after each run. With the
  cache on, every request must be a hit. With it off, there must be no hits. A path
  the cache never stores, such as `/api/...`, is reported instead of benchmarked.
  If the original cache setting can't be restored afterwards, a warning is printed
  and shown in `results.md`, even when the run was skipped.

The hit counter is server-wide, so run benchmarks while nobody else is using the
server, with the dashboard closed. Otherwise other clients' hits get mixed into the
cache check, and their requests slow down the measurements.

Output (in `benchmark_results/` by default):

* `results.json`: every number, plus the server's own `/api/stats` at the end
* `results.md`: the same numbers as tables
* SVG charts: `concurrency_throughput`, `concurrency_latency`, `persistent_throughput`,
  `persistent_latency`, `cache_latency`, `cache_throughput` and `bandwidth_200_vs_304`.
  Insert them into slides directly (PowerPoint: Insert → Pictures). They stay sharp at
  any size.

With `--target`, start the server with `--max-clients 150` or more, because 100
benchmark clients plus the dashboard would go over the default limit of 100. Use
`--path` to choose the page for the cache and bandwidth runs.

Run the benchmarks on the machine you present from, and close other heavy programs
first. Numbers vary between machines and between runs, so run it two or three times
and report typical values.

### Static file integration

The response cache avoids storing negotiated static file responses (Last-Modified, Vary or Content-Encoding) and passes Range and date-conditional requests through to the static file engine. Directory listings are not stored. Static gzip and ETag behavior remains independent of the response cache. Use `/health` for a simple live cache HIT/MISS demonstration; the private benchmark still uses `/bench/report` to measure caching expensive responses. The integrated server also exposes `persistent_connections` through `GET/PUT /api/config`.
