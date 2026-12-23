import inspect
from typing import Any

from rapis.responses import json_response
from rapis.types import Response, Serializer, SerializerCallable


def empty_status(status: int) -> int:
    return 204 if status == 200 else status


class JsonSerializer(Serializer):
    """Render handler results as JSON using the route's status.

    A handler annotated with `-> Response` supplies its own status,
    headers and body. A `None` annotation produces an empty response
    (204 if the configured status is 200). For an unannotated handler
    or one annotated with `Any`, a returned `Response` is passed through;
    other values are encoded as JSON.

    Rapis uses the `json` instance by default. It can also be used as
    a route decorator to override a custom router default.
    """

    def build(self, tp: Any, status: int) -> SerializerCallable:
        if tp is None or tp is type(None):
            code = empty_status(status)
            return lambda _value: Response(code)
        if isinstance(tp, type) and issubclass(tp, Response):
            return lambda value: value
        if tp is Any or tp is inspect.Parameter.empty:
            return lambda value: (
                value
                if isinstance(value, Response)
                else json_response(value, status)
            )
        return lambda value: json_response(value, status)


json = JsonSerializer()
