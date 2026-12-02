"""Add endpoints here. Handlers receive a complete request and return a response."""

from . import api
from .protocol import Request, Response


def index(request: Request) -> Response:
    return Response(body=b"Hello from the socket HTTP server!\n")


def health(request: Request) -> Response:
    return Response(body=b"ok\n")


ROUTES = {
    ("GET", "/"): index,
    ("GET", "/health"): health,
}
ROUTES.update(api.API_ROUTES)  # adds all my api routes into nands table


def dispatch(request: Request) -> Response:
    path = request.target.partition("?")[0]
    # HEAD uses GET's status and headers; the socket layer omits the body.
    method = "GET" if request.method == "HEAD" else request.method
    handler = ROUTES.get((method, path))
    if handler:
        return handler(request)
    allowed = {method for method, route_path in ROUTES if route_path == path}
    if allowed:
        if "GET" in allowed:
            allowed.add("HEAD")
        allow = ", ".join(sorted(allowed))
        if api.is_api_path(path):  # my api endpoints answer in json
            return api.method_not_allowed(allow)
        return Response(405, b"Method not allowed\n", {"Allow": allow})
    if api.is_api_path(path):
        return api.error_response("Not found", 404)
    return Response(404, b"Not found\n")
