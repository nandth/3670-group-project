## REST API (`/api/...`)

API responses are JSON (`Content-Type: application/json; charset=utf-8`) with
`Cache-Control: no-store`. The exception is `DELETE /api/tasks`, which returns
204 with an empty body. Errors from the API look like `{"error": "message"}`.
`Content-Length` and `Connection` are set by the core server, not by the API.

Some errors happen before a request reaches the API: malformed HTTP, headers over
16 KiB (431), bodies over 1 MiB (413), `Transfer-Encoding` (501) and so on. Those
come from the core server's parser as plain text, not JSON, and close the
connection.

| Method | Endpoint | Success | Notes |
|---|---|---|---|
| GET | `/api/health` | 200 | `status`, `protocols`, `uptime_seconds` (approximate until the server registers its start time; the old `/health` still works) |
| POST | `/api/echo` | 200 | Returns any JSON value unchanged |
| GET | `/api/query?...` | 200 | `{"parameters": {"name": ["value", ...]}}` |
| GET | `/api/tasks` | 200 | `{"tasks": [...]}` |
| GET | `/api/tasks?id=N` | 200 | One task, 404 if missing |
| POST | `/api/tasks` | 201 | Server assigns `id`; `Location: /api/tasks?id=N` |
| PUT | `/api/tasks?id=N` | 200 | Full replacement of `title`, `description`, `completed` |
| DELETE | `/api/tasks?id=N` | 204 | Empty body |
| GET | `/api/delay?ms=N` | 200 | Sleeps N ms (0–5000) |
| GET | `/api/stats` | 200 | Snapshot from the metrics component (503 if not registered) |
| GET | `/api/cache` | 200 | Snapshot from the cache component (503 if not registered) |
| GET | `/api/config` | 200 | Current runtime settings |
| PUT | `/api/config` | 200 | Loopback clients only (403 otherwise) |

### JSON request bodies

* `Content-Type` must be `application/json` (an optional `charset=utf-8` is allowed), otherwise **415**.
* **400** for: an empty body, invalid UTF-8, malformed JSON, `NaN`/`Infinity`,
  numbers too large to represent, duplicate keys, JSON nested too deeply, or
  escapes that decode to invalid Unicode (an unpaired surrogate such as `"\ud800"`).
  These are all checked before any data is stored.
* Bodies over 1 MiB are rejected with **413** by the core server.

### Query strings

`+` and `%20` both decode to a space, repeated names keep every value, `a=` and a
bare `a` give `""`. Invalid percent-escapes, non-UTF-8 bytes, empty names and more
than 100 parameters give **400**. Only `&` separates parameters.

### Tasks

```json
{"id": 1, "title": "Implement HTTP caching", "description": "Test ETag support", "completed": false}
```

| Field | Rule |
|---|---|
| `id` | Positive integer assigned by the server. Never reused after deletion. Sending it is a 400. |
| `title` | Required string, not blank, at most 100 characters |
| `description` | Optional string, at most 500 characters, default `""` |
| `completed` | Optional boolean (not `0`/`1`), default `false` |

Unknown fields are a 400. On PUT, omitted optional fields reset to their defaults.
The store holds at most 1000 tasks; creating more returns **507**.

All task data is guarded by one `threading.Lock`, which also covers ID generation,
so concurrent POSTs cannot get duplicate IDs. Handlers get copies of tasks, so JSON
encoding happens after the lock is released.

### Delay

`ms` must appear exactly once, be a non-negative number (decimals allowed) and be
at most 5000. The handler sleeps in its own client thread without holding any
lock, so other clients are not blocked:

```bash
for i in 1 2 3 4 5; do curl -s "localhost:8080/api/delay?ms=500" & done; wait
```

### Connecting the other components

The API does not keep its own copies of metrics, cache state or settings. Each
component registers with `http_server.integration.HOOKS` at start-up:

```python
from http_server.integration import HOOKS

# Server core
HOOKS.set_server_start_time(time.monotonic())
HOOKS.register_setting("persistent_connections", bool, getter, setter)

# Metrics: a function returning a NEW dict (thread-safe snapshot)
HOOKS.register_metrics_provider(metrics.snapshot)

# Cache
HOOKS.register_cache_stats_provider(cache.stats)
# API responses carry Cache-Control: no-store; the HTTP cache must not store them.
HOOKS.register_setting("cache_enabled", bool, cache.is_enabled, cache.set_enabled)
HOOKS.register_setting("cache_ttl_seconds", int, cache.get_ttl, cache.set_ttl,
                       minimum=0, maximum=3600)
```

`PUT /api/config` accepts any subset of the registered settings. Every value is
validated before anything changes. If a setter fails, every setting touched so
far, including the one that failed, is set back to its previous value. This
rollback is best effort: if a component's setter also fails while restoring, that
value may stay changed. `GET /api/config` waits for any update in progress, so it
never shows half an update.

**Client address for `PUT /api/config`:** `Request` has no client-address
field, so the server must attach one after parsing each request:

```python
request.client_address = address   # the tuple returned by accept()
```

The integrated server now sets this field; without it, configuration changes are refused (403).

This is an access restriction, not authentication: any program running on the
same machine can change the settings. Because PUT with a JSON body triggers a
CORS preflight that this server never approves, other websites open in the same
browser cannot change them.

### Tests

```bash
python3 -m unittest discover -s tests -v
```

`tests/test_api.py` covers the helper functions, every endpoint, and real TCP
requests through `HTTPServer` from `server.py`: keep-alive, 204 framing, 405 + `Allow`, HEAD, concurrent creates
(unique IDs), concurrent reads and writes, and parallel delay requests.
