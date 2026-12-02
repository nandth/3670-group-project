# all the rest api endpoints under /api/
# each handler gets a full Request and gives back a Response
# nands routing only matches exact paths, so a single task is /api/tasks?id=1 and not /api/tasks/1

import dataclasses
import ipaddress
import logging
import math
import time
from collections.abc import Mapping

from .api_utils import (ApiError, api_endpoint, error_response, get_single_param, json_response,
                        method_not_allowed, no_content_response, parse_query, read_json, read_json_object,
                        reject_unknown_params)
from .integration import HOOKS, ComponentUnavailable, SettingValidationError
from .protocol import Request, Response
from .task_store import TaskCapacityError, TaskStore, TaskValidationError

logger = logging.getLogger(__name__)

API_PREFIX = "/api/"
SUPPORTED_PROTOCOLS = ["HTTP/1.0", "HTTP/1.1"]
MAX_DELAY_MS = 5000
MAX_ID_DIGITS = 18  # stops someone sending an id with a million digits

# one store shared by every client thread, the lock inside TaskStore is what makes that safe
TASKS = TaskStore()


def is_api_path(path: str) -> bool:
    return path.startswith(API_PREFIX)


def is_all_digits(text: str) -> bool:
    if len(text) == 0:
        return False

    # i didnt use str.isdigit() cuz it also says yes to stuff like "²" and arabic digits
    for character in text:
        if character < "0" or character > "9":
            return False
    return True


# ------------------------------------------------------------------ helpers

def get_task_id(parameters: dict) -> int:
    raw = get_single_param(parameters, "id")

    if raw is None:
        raise ApiError(400, "Query parameter 'id' is required")

    # positive whole number, no leading zeros (so 0, 01, -1, 1.5 and abc are all wrong)
    if not is_all_digits(raw) or raw[0] == "0" or len(raw) > MAX_ID_DIGITS:
        raise ApiError(400, "Task id must be a positive integer")

    return int(raw)


def parse_delay(raw: str) -> float:
    # allowed: 500 or 250.5   not allowed: -5, abc, 1e3, nan, inf, 10ms
    if raw.startswith("-"):
        raise ApiError(400, "Delay must not be negative")

    whole_part, dot, decimal_part = raw.partition(".")
    if not is_all_digits(whole_part) or (dot == "." and not is_all_digits(decimal_part)):
        raise ApiError(400, "Delay must be a number of milliseconds")

    return float(raw)


def make_json_safe(value):
    # copies a teammates snapshot into plain json types
    # keys become strings (status codes are usually ints), tuples and sets become lists,
    # and NaN / Infinity become null instead of crashing the response

    # this function calls itself on everything inside (recursion), so dicts inside lists inside
    # dicts all get cleaned, no matter how deep

    # a dataclass object (but not the class itself) gets turned into a dict first
    # is_dataclass is True for both, thats why the isinstance(value, type) check is there
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = dataclasses.asdict(value)

    # Mapping is the general "acts like a dict" type, so a normal dict passes AND any custom class
    # that has keys and [] lookups
    if isinstance(value, Mapping):  # dict or any dict-like class
        result = {}
        for key in value:
            result[str(key)] = make_json_safe(value[key])
        return result

    if isinstance(value, list) or isinstance(value, tuple):
        result = []
        for item in value:
            result.append(make_json_safe(item))
        return result

    if isinstance(value, set) or isinstance(value, frozenset):
        result = []
        for item in value:
            result.append(make_json_safe(item))
        result.sort()  # sets have no order, sorting makes the output the same every time
        return result

    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return round(value, 3)

    if value is None or isinstance(value, bool) or isinstance(value, int) or isinstance(value, str):
        return value

    # anything else (a datetime, a socket, some object) cant be json so we stop here
    raise TypeError("Value of type " + type(value).__name__ + " is not JSON serializable")


def get_snapshot(read_snapshot) -> dict:
    # calls one of the HOOKS getters and turns problems into the right http error
    # read_snapshot is a function being passed in (like HOOKS.get_metrics), not the result of calling it
    try:
        return make_json_safe(read_snapshot())

    except ComponentUnavailable as error:
        # __cause__ is the original error from teammates code (set by "raise ... from error")
        # exc_info=True only when there IS one, so the log shows their traceback
        logger.warning("%s", error, exc_info=error.__cause__ is not None)
        raise ApiError(503, str(error)) from None

    except TypeError:
        logger.exception("Component returned data that is not JSON serializable")
        raise ApiError(500, "Internal server error") from None


def is_local_client(request: Request) -> bool:
    # only lets loopback clients (127.0.0.1 or ::1) through
    # Request doesnt have the clients address, so nands server has to add it with
    #     request.client_address = address
    # if its missing we say no, so config is locked until thats added

    # getattr with a default gives None instead of crashing if nand hasnt added client_address yet
    address = getattr(request, "client_address", None)

    # accept() gives ("127.0.0.1", 54321) for ipv4, ipv6 gives a 4 piece tuple, host is first either way
    if isinstance(address, tuple) and len(address) > 0:
        host = address[0]
    else:
        host = address

    if not isinstance(host, str):
        return False

    host = host.split("%")[0]  # ipv6 can have a zone id like ::1%lo0 on the end

    # ipaddress does the real parsing so we dont have to string compare "127.0.0.1"
    # (that would miss 127.0.0.2, which is also loopback, the whole 127.x.x.x range is)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False

    # ::ffff:127.0.0.1 is really just ipv4 127.0.0.1
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    return ip.is_loopback


# ------------------------------------------------------------------ endpoints
# every endpoint has @api_endpoint on it (see api_utils), so they can just raise ApiError when
# something is wrong and dont need their own try/except for the error response

@api_endpoint
def health(request: Request) -> Response:
    # GET /api/health
    return json_response({
        "status": "online",
        "protocols": SUPPORTED_PROTOCOLS,
        "uptime_seconds": round(HOOKS.get_uptime(), 3),
    })


@api_endpoint
def echo(request: Request) -> Response:
    # POST /api/echo  sends back whatever valid json it got
    return json_response(read_json(request))


@api_endpoint
def query(request: Request) -> Response:
    # GET /api/query  shows how the query string got parsed
    return json_response({"parameters": parse_query(request.target)})


@api_endpoint
def get_tasks(request: Request) -> Response:
    # GET /api/tasks gives all of them, GET /api/tasks?id=N gives one
    parameters = parse_query(request.target)
    reject_unknown_params(parameters, ("id",))

    if "id" not in parameters:
        return json_response({"tasks": TASKS.get_all()})

    task = TASKS.get_task(get_task_id(parameters))
    if task is None:
        raise ApiError(404, "Task not found")

    return json_response(task)


@api_endpoint
def create_task(request: Request) -> Response:
    # POST /api/tasks  returns 201 and a Location header pointing to the new task
    parameters = parse_query(request.target)

    if "id" in parameters:
        raise ApiError(400, "Task ids are assigned by the server")
    reject_unknown_params(parameters, ())

    data = read_json_object(request)

    try:
        task = TASKS.create_task(data)
    except TaskValidationError as error:
        raise ApiError(400, str(error)) from None
    except TaskCapacityError as error:
        # 507 Insufficient Storage, the closest real status code to "the server is full"
        raise ApiError(507, str(error)) from None

    # 201 Created + Location is the standard way to tell the client where the new thing lives
    return json_response(task, 201, {"Location": "/api/tasks?id=" + str(task["id"])})


@api_endpoint
def update_task(request: Request) -> Response:
    # PUT /api/tasks?id=N  replaces every editable field, the id stays the same
    parameters = parse_query(request.target)
    reject_unknown_params(parameters, ("id",))

    task_id = get_task_id(parameters)
    data = read_json_object(request)

    try:
        task = TASKS.update_task(task_id, data)
    except TaskValidationError as error:
        raise ApiError(400, str(error)) from None

    if task is None:
        raise ApiError(404, "Task not found")

    return json_response(task)


@api_endpoint
def delete_task(request: Request) -> Response:
    # DELETE /api/tasks?id=N  returns 204 with an empty body
    parameters = parse_query(request.target)
    reject_unknown_params(parameters, ("id",))

    if not TASKS.delete_task(get_task_id(parameters)):
        raise ApiError(404, "Task not found")

    return no_content_response()


@api_endpoint
def delay(request: Request) -> Response:
    # GET /api/delay?ms=N  sleeps N ms (0 to 5000) in THIS clients thread only
    # no lock is held while sleeping so every other client keeps going
    parameters = parse_query(request.target)
    reject_unknown_params(parameters, ("ms",))

    raw = get_single_param(parameters, "ms")
    if raw is None:
        raise ApiError(400, "Query parameter 'ms' is required")

    requested = parse_delay(raw)
    if requested > MAX_DELAY_MS:
        raise ApiError(400, "Delay must be at most " + str(MAX_DELAY_MS) + " ms")

    # perf_counter is the most precise clock python has and it never jumps if the computers clock
    # gets changed, so its the right one for measuring how long something took (not time.time)
    start_time = time.perf_counter()
    # sleep only pauses THIS thread. python lets the other threads run while one is sleeping,
    # which is why 5 delayed requests at once take ~500ms total and not 2500ms
    time.sleep(requested / 1000)  # sleep wants seconds, we have ms
    end_time = time.perf_counter()
    actual_ms = (end_time - start_time) * 1000

    if requested.is_integer():
        requested_output = int(requested)  # show 500 instead of 500.0
    else:
        requested_output = requested

    return json_response({
        "requested_delay_ms": requested_output,
        "actual_delay_ms": round(actual_ms, 2),
    })


@api_endpoint
def stats(request: Request) -> Response:
    # GET /api/stats  snapshot of rinos metrics plus uptime
    snapshot = get_snapshot(HOOKS.get_metrics)

    if "uptime_seconds" not in snapshot:
        snapshot["uptime_seconds"] = round(HOOKS.get_uptime(), 3)

    return json_response(snapshot)


@api_endpoint
def cache_stats(request: Request) -> Response:
    # GET /api/cache  snapshot of garretts cache stats
    snapshot = get_snapshot(HOOKS.get_cache_stats)

    hits = snapshot.get("hits")
    misses = snapshot.get("misses")
    hits_are_ints = isinstance(hits, int) and not isinstance(hits, bool)
    misses_are_ints = isinstance(misses, int) and not isinstance(misses, bool)

    # work out the hit rate ourselves if the cache didnt send one
    if "hit_rate" not in snapshot and hits_are_ints and misses_are_ints:
        total = hits + misses
        if total == 0:
            snapshot["hit_rate"] = 0.0  # no requests yet, dont divide by zero
        else:
            snapshot["hit_rate"] = round(100.0 * hits / total, 2)

    return json_response(snapshot)


@api_endpoint
def get_config(request: Request) -> Response:
    # GET /api/config
    return json_response(get_snapshot(HOOKS.get_config))


@api_endpoint
def update_config(request: Request) -> Response:
    # PUT /api/config  local clients only
    # everything is validated before anything changes, and if a setter fails the rest get put back
    # (thats best effort, if putting a value back ALSO fails that one can stay changed)
    # you can send just some of the settings, the ones you leave out dont change
    if not is_local_client(request):
        raise ApiError(403, "Configuration can only be changed from this machine")

    changes = read_json_object(request)
    if len(changes) == 0:
        raise ApiError(400, "No settings provided")

    try:
        updated = HOOKS.update_config(changes)
    except SettingValidationError as error:
        raise ApiError(400, str(error)) from None
    except ComponentUnavailable as error:
        logger.warning("%s", error, exc_info=error.__cause__ is not None)
        raise ApiError(503, str(error)) from None

    return json_response(make_json_safe(updated))


# same format as nands ROUTES: the key is a (method, path) tuple and the value is the function
# routes.py merges this into ROUTES, so dispatch finds my handlers the same way it finds his
API_ROUTES = {
    ("GET", "/api/health"): health,
    ("POST", "/api/echo"): echo,
    ("GET", "/api/query"): query,
    ("GET", "/api/tasks"): get_tasks,
    ("POST", "/api/tasks"): create_task,
    ("PUT", "/api/tasks"): update_task,
    ("DELETE", "/api/tasks"): delete_task,
    ("GET", "/api/delay"): delay,
    ("GET", "/api/stats"): stats,
    ("GET", "/api/cache"): cache_stats,
    ("GET", "/api/config"): get_config,
    ("PUT", "/api/config"): update_config,
}
