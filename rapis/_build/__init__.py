"""Compile the router tree into the request resolver used by App.build()."""

from collections.abc import Callable
from typing import Any

from rapis._build.dispatch import build_resolver
from rapis._build.grouping import group_routes
from rapis._build.handlers import compile_handler
from rapis._build.walk import walk_routes
from rapis.exceptions import BuildError
from rapis.router import Router
from rapis.types import PARAM, Handler, Request


def build_dispatch(
    router: Router, max_body_size: int | None
) -> Callable[[Request], Handler]:
    static: dict[str, dict[str, Any]] = {}
    dynamic: dict[str, dict[str, Any]] = {}
    for spec, prefix, inner, parser, serializer in walk_routes(router):
        path = prefix + spec.path
        handler = compile_handler(
            spec, path, inner, parser, serializer, max_body_size
        )
        routes = dynamic if PARAM.search(path) else static
        table = routes.setdefault(path, {})
        for method in spec.methods:
            table.setdefault(method, []).append(handler)

    for table in [*static.values(), *dynamic.values()]:
        for method, candidates in table.items():
            if len(candidates) > 1:
                names = [handler.name for handler in candidates]
                raise BuildError(f"ambiguous handlers for {method}: {names}")
            table[method] = candidates[0].call

    return build_resolver(static, group_routes(dynamic))
