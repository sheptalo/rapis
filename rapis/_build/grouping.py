"""Group dynamic paths by literal segments and compile each group's matcher."""

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any

from rapis.types import PARAM, Dynamic, Matcher

_GROUPS_FROM = 32


@dataclass(slots=True)
class _TerminalParam:
    prefix: str
    name: str
    table: dict[str, Any]


type _Routes = list[tuple[str, dict[str, Any]]]
type Group = Matcher | _TerminalParam
type _Groups = dict[str | None, Group]
type _Subgroups = dict[str | None, tuple[int, _Groups]]


@dataclass(slots=True)
class RouteGroups:
    index: int
    offset: int | None
    groups: _Groups | None
    subgroups: _Subgroups
    fallback: Group
    terminals: dict[str, _TerminalParam] | None = None


def group_routes(dynamic: dict[str, dict[str, Any]]) -> RouteGroups:
    if terminals := _terminal_groups(dynamic):
        return RouteGroups(0, None, None, {}, _alternation(()), terminals)
    if len(dynamic) < _GROUPS_FROM:
        return RouteGroups(
            0, None, None, {}, _group_matcher(list(dynamic.items()))
        )

    paths = [path.split("/") for path in dynamic]
    first = start = 0
    for column in zip(*paths, strict=False):
        if "{" in column[0] or len(set(column)) > 1:
            break
        first += 1
        start += len(column[0]) + 1
    index = _group_index(paths, first)
    buckets, shared = _partition(paths, dynamic.items(), index)
    if shared:
        # Merge overlapping templates in registration order.
        order = {path: i for i, path in enumerate(dynamic)}
        for routes in buckets.values():
            routes.extend(shared)
            routes.sort(key=lambda route: order[route[0]])

    groups: _Groups = {}
    subgroups: _Subgroups = {}
    for key, routes in buckets.items():
        nested = _subgroup(routes)
        if nested is None:
            groups[key] = _group_matcher(routes)
        else:
            subgroups[key] = nested
    # With two levels, split the URL once up to the furthest selected segment.
    offset = start if index == first and not subgroups else None
    return RouteGroups(index, offset, groups, subgroups, _alternation(shared))


def _group_index(parts: list[list[str]], first: int) -> int:
    # Estimate the total candidates for one hit per route. Each group of n
    # contributes n², and shared patterns participate in every lookup.
    counts = Counter(row[first] for row in parts if "{" not in row[first])
    shared = len(parts) - counts.total()
    cost = sum(n * n for n in counts.values()) + shared * len(parts)
    if cost == len(parts):
        return first
    best = _literal_index(parts, cost)
    return first if best is None else best


def _literal_index(parts: list[list[str]], cost: int) -> int | None:
    best = None
    for index, column in enumerate(zip_longest(*parts)):
        # A deeper split is safe only when every present segment is literal.
        # None denotes a shorter path, distinct from a trailing slash ("").
        if any(part is not None and "{" in part for part in column):
            continue
        score = sum(n * n for n in Counter(column).values())
        if score < cost:
            best, cost = index, score
    return best


def _partition(
    paths: list[list[str]],
    routes: Iterable[tuple[str, dict[str, Any]]],
    index: int,
) -> tuple[dict[str | None, _Routes], _Routes]:
    buckets: dict[str | None, _Routes] = {}
    shared = []
    for parts, route in zip(paths, routes, strict=True):
        key = parts[index] if index < len(parts) else None
        if key is not None and "{" in key:
            shared.append(route)
        else:
            buckets.setdefault(key, []).append(route)
    return buckets, shared


def _subgroup(routes: _Routes) -> tuple[int, _Groups] | None:
    if len(routes) < _GROUPS_FROM:
        return None

    # A segment may be literal within this group even if other groups use
    # parameters there. Split once more without copying shared routes.
    paths = [path.split("/") for path, _ in routes]
    index = _literal_index(paths, len(routes) ** 2)
    if index is None:
        return None
    buckets, _ = _partition(paths, routes, index)
    return index, {
        key: _group_matcher(items) for key, items in buckets.items()
    }


def _group_matcher(routes: _Routes) -> Group:
    # A single /literal/{param} template needs only an exact prefix check
    # and a non-empty final segment. Overlapping routes keep their order.
    if len(routes) == 1:
        path, table = routes[0]
        prefix, sep, last = path.rpartition("/")
        if sep and "{" not in prefix and (param := PARAM.fullmatch(last)):
            return _TerminalParam(prefix, param[1], table)
    return _alternation(routes)


def _alternation(routes: Iterable[tuple[str, dict[str, Any]]]) -> Matcher:
    alternatives: list[str] = []
    by_last: dict[int | None, Dynamic] = {}
    group = 0
    for full_path, table in routes:
        parts = PARAM.split(full_path)
        groups = []
        for name in parts[1::2]:
            group += 1
            groups.append((name, group))
        alternatives.append(
            "".join(
                "([^/]+)" if i % 2 else re.escape(part)
                for i, part in enumerate(parts)
            )
        )
        by_last[group] = (table, groups)
    return re.compile("|".join(alternatives) or "(?!)").fullmatch, by_last


def _terminal_groups(
    dynamic: dict[str, dict[str, Any]],
) -> dict[str, _TerminalParam] | None:
    if len(dynamic) < 2:
        return None
    terminals: dict[str, _TerminalParam] = {}
    for path, table in dynamic.items():
        prefix, sep, last = path.rpartition("/")
        if not sep or "{" in prefix or not (param := PARAM.fullmatch(last)):
            return None
        if prefix in terminals:
            return None
        terminals[prefix] = _TerminalParam(prefix, param[1], table)
    return terminals
