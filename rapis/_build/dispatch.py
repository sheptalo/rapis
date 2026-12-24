"""Resolve each request against the compiled static and dynamic routes."""

import functools
from collections.abc import Callable
from typing import Any

from rapis._build.grouping import Group, RouteGroups, _TerminalParam
from rapis.responses import method_not_allowed, not_found
from rapis.types import Handler, Request


def build_resolver(
    static: dict[str, dict[str, Any]], dynamic: RouteGroups
) -> Callable[[Request], Handler]:
    if terminals := dynamic.terminals:
        return _terminal_resolver(static, terminals)
    groups = dynamic.groups
    start = dynamic.offset
    fallback = dynamic.fallback
    limit = 1 + max(
        [dynamic.index, *(i for i, _ in dynamic.subgroups.values())]
    )
    split = dynamic.index, limit, dynamic.subgroups

    def resolve(req: Request) -> Handler:
        scope = req.scope
        path = scope.path
        table = static.get(path)
        if table is None:
            selected: Group | None
            if groups is None:
                selected = fallback
            elif start is not None:
                # A literal before the first parameter always ends in "/".
                selected = groups.get(
                    path[start : path.find("/", start)], fallback
                )
            else:
                index, limit, subgroups = split
                parts = path.split("/", limit)
                key = parts[index] if index < len(parts) else None
                selected = groups.get(key)
                if selected is None and (nested := subgroups.get(key)):
                    pos, choices = nested
                    part = parts[pos] if pos < len(parts) else None
                    selected = choices.get(part)
                selected = selected or fallback
            if isinstance(selected, tuple):
                match, by_last = selected
                found = match(path)
                if found is None:
                    return not_found
                table, params = by_last[found.lastindex]
                req.path_params = {name: found[i] for name, i in params}
            else:
                prefix, sep, value = path.rpartition("/")
                if prefix != selected.prefix or not sep or not value:
                    return not_found
                table = selected.table
                req.path_params = {selected.name: value}
        handler: Handler | None = table.get(scope.method) or table.get("*")
        if handler is None:
            allow = ", ".join(sorted(table))
            return functools.partial(method_not_allowed, allow)
        return handler

    return resolve


def _terminal_resolver(
    static: dict[str, dict[str, Any]],
    terminals: dict[str, _TerminalParam],
) -> Callable[[Request], Handler]:
    def resolve(req: Request) -> Handler:
        scope = req.scope
        path = scope.path
        table = static.get(path)
        if table is None:
            prefix, sep, value = path.rpartition("/")
            selected = terminals.get(prefix)
            if selected is None or not sep or not value:
                return not_found
            table = selected.table
            req.path_params = {selected.name: value}
        handler: Handler | None = table.get(scope.method) or table.get("*")
        if handler is None:
            allow = ", ".join(sorted(table))
            return functools.partial(method_not_allowed, allow)
        return handler

    return resolve
