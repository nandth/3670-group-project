# helper functions for the rest api: json bodies, error responses and query strings
# content-length and connection headers are NOT set here, nands encode_response does that

import functools
import json
import logging
import math

from .protocol import Request, Response

# __name__ is "http_server.api_utils" so log messages say which file they came from
logger = logging.getLogger(__name__)

JSON_TYPE = "application/json; charset=utf-8"
MAX_PARAMS = 100
MAX_JSON_DEPTH = 100
HEX_DIGITS = "0123456789abcdefABCDEF"


class ApiError(Exception):
    # thrown anywhere inside a handler, api_endpoint turns it into a json error for the client

    def __init__(self, status: int, message: str, headers: dict = None):
        super().__init__(message)  # lets the normal Exception stuff (like str(error)) still work
        self.status = status
        self.message = message

        # default is None and not {} on purpose. a {} default gets made ONCE and shared by every
        # call, so if one error changed it every later error would see the change
        if headers is None:
            headers = {}
        self.headers = dict(headers)  # copy so changing ours cant change the callers dict


# ------------------------------------------------------------------ responses

def json_response(data, status: int = 200, extra_headers: dict = None) -> Response:
    # allow_nan=False so we never send NaN or Infinity, those arent real json and break JSON.parse on the dashboard
    # ensure_ascii=False keeps letters like é as real utf-8 instead of \u00e9 escapes
    # separators=(",", ":") takes out the spaces json.dumps normally adds, so less bytes on the wire
    body = json.dumps(data, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    # no-store tells browsers and garretts cache to never keep a copy, api data changes every request
    headers = {"Content-Type": JSON_TYPE, "Cache-Control": "no-store"}
    if extra_headers is not None:
        for name in extra_headers:
            headers[name] = extra_headers[name]

    return Response(status, body, headers)


def error_response(message: str, status: int = 400, extra_headers: dict = None) -> Response:
    # every error looks like {"error": "..."}
    # ensure_ascii is left on here so an error can ALWAYS be encoded, even if the message
    # has a bad character from the client in it (like a lone surrogate in a duplicate key)
    body = json.dumps({"error": message}).encode("ascii")

    headers = {"Content-Type": JSON_TYPE, "Cache-Control": "no-store"}
    if extra_headers is not None:
        for name in extra_headers:
            headers[name] = extra_headers[name]

    return Response(status, body, headers)


def no_content_response() -> Response:
    # 204 is not allowed to have a body so only the cache header goes in
    return Response(204, b"", {"Cache-Control": "no-store"})


def method_not_allowed(allowed_methods: str) -> Response:
    # 405 has to say which methods ARE allowed in the Allow header
    return error_response("Method not allowed", 405, {"Allow": allowed_methods})


def api_endpoint(handler):
    # wraps a handler so ApiError becomes a json error and any other crash becomes a 500
    # the real traceback only goes to the server log, the client never sees it
    #
    # this is a decorator. writing @api_endpoint above a function is the same as writing
    #     health = api_endpoint(health)
    # so the name health ends up pointing at wrapper, and wrapper calls the real health inside a try

    # functools.wraps copies the real handlers name onto wrapper, otherwise every handler would
    # just be called "wrapper" in logs and error messages
    @functools.wraps(handler)
    def wrapper(request: Request) -> Response:
        try:
            return handler(request)
        except ApiError as error:
            return error_response(error.message, error.status, error.headers)
        except Exception:
            # logger.exception logs the message AND the full traceback, only for us in the terminal
            logger.exception("Unhandled error in %s", handler.__name__)
            return error_response("Internal server error", 500)

    return wrapper


# ------------------------------------------------------------------ reading json

def reject_constant(name: str):
    # json.loads calls this for NaN, Infinity and -Infinity
    # pythons json accepts those by default even though theyre not real json
    raise ApiError(400, "Non-standard JSON value " + name + " is not allowed")


def check_float(text: str) -> float:
    # json.loads hands us every decimal number as text and uses whatever we return
    number = float(text)

    if not math.isfinite(number):  # something like 1e400 turns into inf without this
        raise ApiError(400, "JSON number is out of range")

    return number


def no_duplicate_keys(pairs: list) -> dict:
    # {"a": 1, "a": 2} is ambiguous so we reject it instead of silently keeping the last one
    # json.loads gives us every object as a list of (key, value) pairs in order, and we build the dict
    result = {}

    for key, value in pairs:
        if key in result:
            raise ApiError(400, "Duplicate JSON key: " + key)
        result[key] = value

    return result


def check_content_type(request: Request):
    # only application/json is allowed, and if a charset is given it has to be utf-8
    content_type = request.headers.get("content-type", "")
    parts = content_type.split(";")

    if parts[0].strip().lower() != "application/json":
        raise ApiError(415, "Content-Type must be application/json")

    # parts[0] is the type, everything after a ; is a parameter like  charset=utf-8
    for i in range(1, len(parts)):
        # partition splits on the FIRST = only and always gives back 3 pieces, even if theres no =
        name, separator, value = parts[i].partition("=")
        charset = value.strip().strip('"').lower()

        if name.strip().lower() == "charset" and charset != "utf-8" and charset != "utf8":
            raise ApiError(415, "JSON request bodies must be UTF-8")


def check_encodable(data):
    # the bytes can be perfect utf-8 but an escape like "\ud800" still decodes to a lone surrogate,
    # which cant be encoded back to utf-8. if we stored that, every later GET /api/tasks would crash
    # so we try encoding it right now, before any handler gets to store it
    try:
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        # "from None" hides the original UnicodeEncodeError so the log doesnt show 2 errors for 1 problem
        raise ApiError(400, "JSON contains invalid Unicode (unpaired surrogate)") from None


def check_json_depth(text: str):
    # limit nesting ourselves instead of relying on pythons recursion limit
    depth = 0
    in_string = False
    escaped = False

    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False

        elif char == '"':
            in_string = True

        elif char in "[{":
            depth += 1

            if depth > MAX_JSON_DEPTH:
                raise ApiError(400, "JSON is nested too deeply")

        elif char in "]}":
            depth -= 1

def read_json(request: Request):
    # returns any json value (object, array, string, number, bool or null)
    # raises ApiError (400 or 415) for every kind of bad input

    if len(request.body.strip()) == 0:
        raise ApiError(400, "Request body is empty")

    check_content_type(request)

    try:
        text = request.body.decode("utf-8")
    except UnicodeDecodeError:
        raise ApiError(400, "Request body is not valid UTF-8") from None
    
    check_json_depth(text)

    # the 3 hooks let json.loads call my functions while its parsing:
    #   parse_constant    -> NaN / Infinity
    #   parse_float       -> every decimal number
    #   object_pairs_hook -> every {...} object
    # ApiError isnt a ValueError, so if a hook raises it, it goes straight past the except blocks below
    try:
        data = json.loads(text, parse_constant=reject_constant, parse_float=check_float,
                          object_pairs_hook=no_duplicate_keys)
    except RecursionError:  # [[[[[[... nested thousands deep, the parser runs out of stack
        raise ApiError(400, "JSON is nested too deeply") from None
    except ValueError:  # covers JSONDecodeError and ints too long for python
        raise ApiError(400, "Malformed JSON") from None

    check_encodable(data)
    return data


def read_json_object(request: Request) -> dict:
    # same as read_json but the top level has to be {...}
    data = read_json(request)

    if not isinstance(data, dict):
        raise ApiError(400, "Request body must be a JSON object")

    return data


# ------------------------------------------------------------------ query strings

def decode_bytes(raw: bytearray) -> str:
    # %C3%A9 is 2 bytes that only make é TOGETHER, so we collect bytes first and decode at the end
    try:
        return bytes(raw).decode("utf-8")
    except UnicodeDecodeError:  # like %FF, or %C3 with the second byte missing
        raise ApiError(400, "Query string is not valid UTF-8") from None


def parse_query(target: str, max_params: int = MAX_PARAMS) -> dict:
    # turns "/x?topic=TCP&topic=HTTP&name=John%20Smith" into {"topic": ["TCP", "HTTP"], "name": ["John Smith"]}
    # works like a little state machine: we read the NAME until we see =, then the VALUE until we see &
    # + and %20 both become a space, a=  and a bare  a  both give "", and only & separates pairs
    # (pythons parse_qs also splits on ; in 3.9.0/3.9.1 which is why im not using it)

    parameters = {}
    query = target.partition("?")[2]
    query = query.partition("#")[0]
    query = query + "&"  # end marker so the last pair gets saved, same idea as the $ in my lexer

    state = "NAME"
    # bytearray is like a list of bytes we can keep adding to (bytes itself cant be changed)
    name = bytearray()
    value = bytearray()
    count = 0

    # while loop instead of for, cuz with %41 we have to jump i ahead by 2 and a for loop cant do that
    i = 0
    while i < len(query):  # loop runs n times, n = length of the query
        next_char = query[i]

        if next_char == "&":
            if state == "NAME" and len(name) == 0:
                i += 1
                continue  # empty piece like a=1&&b=2, just skip it

            count += 1
            if count > max_params:
                raise ApiError(400, "Too many query parameters (maximum " + str(max_params) + ")")

            decoded_name = decode_bytes(name)
            if decoded_name == "":
                raise ApiError(400, "Query parameter name must not be empty")

            if decoded_name not in parameters:
                parameters[decoded_name] = []
            parameters[decoded_name].append(decode_bytes(value))

            # reset for the next pair
            state = "NAME"
            name = bytearray()
            value = bytearray()

        elif next_char == "=" and state == "NAME":
            state = "VALUE"  # a second = (like a=b=c) is just part of the value

        else:
            if next_char == "%":
                # % has to be followed by exactly 2 hex digits
                if i + 2 < len(query) and query[i + 1] in HEX_DIGITS and query[i + 2] in HEX_DIGITS:
                    # int(..., 16) reads the 2 characters as base 16, so "41" -> 65 -> the byte for A
                    piece = bytes([int(query[i + 1:i + 3], 16)])
                    i += 2  # skip over the 2 hex digits
                else:
                    raise ApiError(400, "Invalid percent-encoding in query string")
            elif next_char == "+":
                piece = b" "
            else:
                piece = next_char.encode("utf-8")

            if state == "NAME":
                name.extend(piece)
            else:
                value.extend(piece)

        i += 1

    return parameters


def reject_unknown_params(parameters: dict, allowed: tuple):
    unknown = []

    for name in parameters:
        if name not in allowed:
            unknown.append(name)

    if len(unknown) > 0:
        unknown.sort()
        raise ApiError(400, "Unsupported query parameter: " + ", ".join(unknown))


def get_single_param(parameters: dict, name: str):
    # returns the one value for name, None if its missing, and 400 if it shows up more than once
    if name not in parameters:
        return None

    values = parameters[name]
    if len(values) != 1:
        raise ApiError(400, "Query parameter '" + name + "' must appear only once")

    return values[0]
