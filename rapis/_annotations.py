"""Inspect annotations without discarding validation metadata."""

from enum import Enum
from typing import Annotated, Any, TypeAlias, TypeVar, get_args, get_origin


class _Source(Enum):
    QUERY = "query"
    HEADER = "headers"
    COOKIE = "cookies"
    BODY = "body"


_T = TypeVar("_T")

# Eager aliases expand to Annotated at runtime on every supported Python.
# PEP 695 aliases remain TypeAliasType objects, hiding source metadata.
FromQuery: TypeAlias = Annotated[_T, _Source.QUERY]  # noqa: UP040
FromHeader: TypeAlias = Annotated[_T, _Source.HEADER]  # noqa: UP040
FromCookie: TypeAlias = Annotated[_T, _Source.COOKIE]  # noqa: UP040
FromBody: TypeAlias = Annotated[_T, _Source.BODY]  # noqa: UP040


def strip_annotated(tp: Any) -> Any:
    while get_origin(tp) is Annotated:
        tp = get_args(tp)[0]
    return tp
