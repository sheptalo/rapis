"""Compile the router tree into the request resolver used by App.build()."""

from collections.abc import Callable, Iterable
from functools import partial
from itertools import chain
from typing import Any

from rapis._build.binding import Binders
from rapis._build.dispatch import build_resolver
from rapis._build.grouping import group_routes
from rapis._build.handlers import Target, compile_handler
from rapis._build.walk import walk_routes
from rapis.exceptions import BuildError
from rapis.responses import method_not_allowed
from rapis.router import Router
from rapis.types import PARAM, Request, Response

type Static = dict[str, dict[str, Target]]
type Resolver = Callable[[Request, str], Target]


async def _options_response(allow: str) -> Response:
    return Response(204, [("allow", allow)])


def build_dispatch(
    router: Router, max_body_size: int | None
) -> tuple[Static, Resolver]:
    static: dict[str, dict[str, Any]] = {}
    dynamic: dict[str, dict[str, Any]] = {}
    binders: Binders = {}
    for spec, prefix, inner, parser, serializer in walk_routes(router):
        path = prefix + spec.path
        handler = compile_handler(
            spec, path, inner, parser, serializer, binders, max_body_size
        )
        routes = dynamic if PARAM.search(path) else static
        table = routes.setdefault(path, {})
        for method in spec.methods:
            previous = table.get(method)
            if previous is None:
                table[method] = handler
            elif isinstance(previous, list):
                previous.append(handler.name)
            else:
                table[method] = [previous.name, handler.name]

    _finish_tables(chain(static.values(), dynamic.values()))
    return static, build_resolver(group_routes(dynamic))


def _finish_tables(tables: Iterable[dict[str, Any]]) -> None:
    denied: dict[str, Target] = {}
    options: dict[str, Target] = {}
    for table in tables:
        for method, candidate in table.items():
            if isinstance(candidate, list):
                raise BuildError(
                    f"ambiguous handlers for {method}: {candidate}"
                )
            table[method] = candidate.call
        # A registered method (including a wildcard) always wins. Synthesize
        # HEAD and OPTIONS only for paths with an explicit method table.
        if "*" not in table:
            if "GET" in table:
                table.setdefault("HEAD", table["GET"])
            allow = ", ".join(sorted(table.keys() | {"OPTIONS"}))
            if "OPTIONS" not in table:
                if allow not in options:
                    options[allow] = (
                        partial(_options_response, allow),
                        None,
                        None,
                    )
                table["OPTIONS"] = options[allow]
            if allow not in denied:
                denied[allow] = (
                    partial(method_not_allowed, allow),
                    None,
                    True,
                )
            table["*"] = denied[allow]
