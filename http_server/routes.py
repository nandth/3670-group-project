"""Add endpoints here. Handlers receive a complete request and return a response."""

from .protocol import Request, Response
from .static_files import config_endpoint, serve_static, static_exists, stats_endpoint


def index(request: Request) -> Response:
    return serve_static(request)  # serves static/index.html


def health(request: Request) -> Response:
    return Response(body=b"ok\n")


ROUTES = {
    ("GET", "/"): index,
    ("GET", "/health"): health,
    ("GET", "/api/static-stats"): stats_endpoint,
    ("POST", "/api/static-config"): config_endpoint,
}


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
        return Response(405, b"Method not allowed\n", {"Allow": ", ".join(sorted(allowed))})
    if method == "GET":
        return serve_static(request)  # fall back to files in http_server/static
    if static_exists(request.target):  # a real file that doesn't accept this method
        return Response(405, b"Method not allowed\n", {"Allow": "GET, HEAD"})
    return Response(404, b"Not found\n")
