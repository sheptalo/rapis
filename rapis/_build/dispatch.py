"""Resolve each request against the compiled dynamic routes."""

from collections.abc import Callable

from rapis._build.grouping import (
    Group,
    Overlap,
    RouteGroups,
    Terminal,
    TerminalRoutes,
)
from rapis._build.handlers import Target
from rapis.responses import not_found
from rapis.types import Request

_NOT_FOUND: Target = (not_found, None, True)


def _overlap_resolver(
    alternatives: Overlap,
) -> Callable[[Request, str], Target]:
    first, local = alternatives.local
    second, shared = alternatives.shared
    first_shared = alternatives.first_shared
    limit = 1 + max(first, second or 0)

    def resolve(req: Request, path: str) -> Target:
        parts = path.split("/", limit)
        primary = local.get(parts[first] if first < len(parts) else None)
        winner = best = None
        if primary and (winner := primary[0](path)):
            best = primary[1][winner.lastindex]
        if best is None or best[0] > first_shared:
            key = (
                parts[second]
                if second is not None and second < len(parts)
                else None
            )
            alternate = shared.get(key)
            if alternate and (found := alternate[0](path)):
                candidate = alternate[1][found.lastindex]
                if best is None or candidate[0] < best[0]:
                    best, winner = candidate, found
        if best is None or winner is None:
            return _NOT_FOUND
        table: dict[str, Target]
        _, (table, params) = best
        req.path_params = {name: winner[i] for name, i in params}
        return table.get(req.scope.method) or table["*"]

    return resolve


def build_resolver(
    dynamic: RouteGroups,
) -> Callable[[Request, str], Target]:
    if dynamic.overlap is not None:
        return _overlap_resolver(dynamic.overlap)
    return _grouped_resolver(dynamic)


def _grouped_resolver(
    dynamic: RouteGroups,
) -> Callable[[Request, str], Target]:
    groups = dynamic.groups
    start = dynamic.offset
    fallback = dynamic.fallback
    if isinstance(fallback, dict):
        return _terminal_resolver(fallback)

    limit = 1 + max(
        [dynamic.index, *(i for i, _ in dynamic.subgroups.values())]
    )
    split = dynamic.index, limit, dynamic.subgroups

    def resolve(req: Request, path: str) -> Target:
        selected: Group | None
        table: dict[str, Target]
        if groups is None:
            selected = fallback
        elif start is not None:
            # A literal before the first parameter always ends in "/".
            end = path.find("/", start)
            selected = (
                fallback if end < 0 else groups.get(path[start:end], fallback)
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
                return _NOT_FOUND
            table, params = by_last[found.lastindex]
            req.path_params = {name: found[i] for name, i in params}
        else:
            prefix, sep, value = path.rpartition("/")
            if not isinstance(selected, Terminal):
                selected = selected.get(prefix)
            if (
                selected is None
                or prefix != selected.prefix
                or not sep
                or not value
            ):
                return _NOT_FOUND
            table = selected.table
            req.path_params = {selected.name: value}
        return table.get(req.scope.method) or table["*"]

    return resolve


def _terminal_resolver(
    terminals: TerminalRoutes,
) -> Callable[[Request, str], Target]:
    if not terminals:
        return lambda _req, _path: _NOT_FOUND
    # Avoid hashing a potentially long prefix when only one can match.
    single = next(iter(terminals.values())) if len(terminals) == 1 else None

    def resolve(req: Request, path: str) -> Target:
        prefix, sep, value = path.rpartition("/")
        if not sep or not value:
            return _NOT_FOUND
        selected = single
        if selected is None:
            selected = terminals.get(prefix)
            if selected is None:
                return _NOT_FOUND
        elif prefix != selected.prefix:
            return _NOT_FOUND
        table = selected.table
        req.path_params = {selected.name: value}
        return table.get(req.scope.method) or table["*"]

    return resolve
