import inspect
from functools import lru_cache
from types import UnionType
from typing import Any, Union, get_args, get_origin

from rapis.responses import _json_header, encode
from rapis.responses import json_response as json_response
from rapis.types import Response, Serializer, SerializerCallable


def empty_status(status: int) -> int:
    return 204 if status == 200 else status


def _no_content(_value: Any) -> Response:
    return Response(204)


def _identity(value: Response) -> Response:
    return value


def _renderer(status: int, passthrough: bool) -> SerializerCallable:
    if passthrough:
        return lambda value: (
            value
            if isinstance(value, Response)
            else Response(status, [_json_header], encode(value))
        )
    return lambda value: Response(status, [_json_header], encode(value))


# Cache only integer status codes and the passthrough flag. Neither the
# annotation nor the response (including its mutable headers) is shared.
_cached_renderer = lru_cache(maxsize=32)(_renderer)


def _response_type(tp: Any) -> bool:
    return isinstance(tp, type) and issubclass(tp, Response)


class JsonSerializer(Serializer):
    """Render handler results as JSON using the route's status.

    A handler annotated with `-> Response` supplies its own status,
    headers and body. A `None` annotation produces an empty response
    (204 if the configured status is 200). For an unannotated handler
    or one annotated with `Any` or a union containing a response type, a
    returned `Response` is passed through;
    other values are encoded as JSON.

    Rapis uses the `json` instance by default. It can also be used as
    a route decorator to override a custom router default.
    """

    def build(self, tp: Any, status: int) -> SerializerCallable:
        if tp is None or tp is type(None):
            code = empty_status(status)
            if type(code) is int and code == 204:
                return _no_content
            return lambda _value: Response(code)
        if _response_type(tp):
            return _identity
        members = get_args(tp) if get_origin(tp) in (Union, UnionType) else ()
        if members and all(_response_type(member) for member in members):
            return _identity
        passthrough = (
            tp is Any
            or tp is inspect.Parameter.empty
            or any(_response_type(member) for member in members)
        )
        render = _cached_renderer if type(status) is int else _renderer
        return render(status, passthrough)


json = JsonSerializer()
