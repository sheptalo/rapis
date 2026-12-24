"""Inspect annotations without discarding validation metadata."""

from typing import Annotated, Any, get_args, get_origin


def strip_annotated(tp: Any) -> Any:
    while get_origin(tp) is Annotated:
        tp = get_args(tp)[0]
    return tp
