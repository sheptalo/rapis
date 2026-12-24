"""Group dynamic paths by literal segments and compile each group's matcher."""

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from itertools import zip_longest
from sys import intern

from rapis._build.handlers import Target
from rapis.types import PARAM, Dynamic, Matcher

_GROUPS_FROM = 32
_LONG_PREFIX = 512


@dataclass(slots=True)
class Terminal:
    prefix: str
    name: str
    table: dict[str, Target]


type TerminalRoutes = dict[str, Terminal]
type _RoutesByPath = dict[str, dict[str, Target]]
type _Route = tuple[str, dict[str, Target]]
type _Routes = list[_Route]
type _Buckets = dict[str | None, _Routes]
type _Capture = tuple[str, int]
type Group = Matcher | TerminalRoutes | Terminal
type _Groups = dict[str | None, Group]
type _Subgroups = dict[str | None, tuple[int, _Groups]]
type _Match = Callable[[str], re.Match[str] | None]
type _PriorityMatcher = tuple[_Match, dict[int | None, tuple[int, Dynamic]]]
type _Ranked = dict[str | None, _PriorityMatcher]


@dataclass(slots=True)
class Overlap:
    local: tuple[int, _Ranked]
    shared: tuple[int | None, _Ranked]
    first_shared: int


@dataclass(slots=True)
class RouteGroups:
    index: int = 0
    offset: int | None = None
    groups: _Groups | None = None
    subgroups: _Subgroups = field(default_factory=dict)
    fallback: Matcher | TerminalRoutes = field(default_factory=dict)
    overlap: Overlap | None = None


def group_routes(dynamic: _RoutesByPath) -> RouteGroups:
    # For long mount points a short grouping key beats hashing the whole path.
    long_prefixes = len(dynamic) >= _GROUPS_FROM and all(
        path.rfind("/") >= _LONG_PREFIX for path in dynamic
    )
    if (
        not long_prefixes
        and (terminals := _terminal_routes(dynamic.items())) is not None
    ):
        return RouteGroups(fallback=terminals)
    matchers = _Matchers()
    if len(dynamic) < _GROUPS_FROM:
        return RouteGroups(fallback=matchers.compile(dynamic.items()))

    index, start, buckets, shared = _buckets(dynamic)
    if shared:
        # Keep overlapping templates in registration order.
        order = {path: i for i, path in enumerate(dynamic)}
        if len(shared) * len(buckets) > 2 * len(dynamic):
            # Index the shared routes once to avoid quadratic duplication.
            pos, rest = _literal_buckets(shared) or (None, {None: shared})
            return RouteGroups(
                overlap=Overlap(
                    (index, matchers.ranked(buckets, index, order)),
                    (pos, matchers.ranked(rest, pos, order)),
                    order[shared[0][0]],
                )
            )
        for routes in buckets.values():
            routes.extend(shared)
            routes.sort(key=lambda route: order[route[0]])

    groups: _Groups = {}
    subgroups: _Subgroups = {}
    for key, routes in buckets.items():
        if terminal := _terminal_group(routes):
            groups[key] = terminal
        elif nested := _subgroup(routes, matchers):
            subgroups[key] = nested
        else:
            groups[key] = matchers.compile(routes, index)
    # Split once to the furthest selected segment for two-level groups.
    offset = None if subgroups else start
    return RouteGroups(
        index, offset, groups, subgroups, matchers.compile(shared)
    )


def _buckets(
    dynamic: _RoutesByPath,
) -> tuple[int, int | None, _Buckets, _Routes]:
    paths = [path.split("/") for path in dynamic]
    first = start = 0
    for column in zip(*paths, strict=False):
        if "{" in column[0] or len(set(column)) > 1:
            break
        first += 1
        start += len(column[0]) + 1
    index = _group_index(paths, first)
    buckets, shared = _partition(paths, dynamic.items(), index)
    return index, start if index == first else None, buckets, shared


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
    routes: Iterable[_Route],
    index: int,
) -> tuple[_Buckets, _Routes]:
    buckets: _Buckets = {}
    shared = []
    for parts, route in zip(paths, routes, strict=True):
        key = parts[index] if index < len(parts) else None
        if key is not None and "{" in key:
            shared.append(route)
        else:
            buckets.setdefault(key, []).append(route)
    return buckets, shared


def _literal_buckets(
    routes: _Routes,
) -> tuple[int, _Buckets] | None:
    paths = [path.split("/") for path, _ in routes]
    index = _literal_index(paths, len(routes) ** 2)
    if index is None:
        return None
    buckets, _ = _partition(paths, routes, index)
    return index, buckets


def _subgroup(
    routes: _Routes, matchers: "_Matchers"
) -> tuple[int, _Groups] | None:
    # A segment may be literal within this group even if other groups use
    # parameters there. Split once more without copying shared routes.
    if len(routes) < _GROUPS_FROM or not (split := _literal_buckets(routes)):
        return None
    index, buckets = split
    return index, {
        key: _terminal_group(items) or matchers.compile(items, index)
        for key, items in buckets.items()
    }


def _terminal_group(routes: _Routes) -> Terminal | TerminalRoutes | None:
    targets = _terminal_routes(routes)
    if targets and len(targets) == 1:
        return next(iter(targets.values()))
    return targets


def _terminal_routes(
    routes: Iterable[_Route],
) -> TerminalRoutes | None:
    terminals: TerminalRoutes = {}
    for path, table in routes:
        prefix, sep, last = path.rpartition("/")
        if not sep or "{" in prefix or not (param := PARAM.fullmatch(last)):
            return None
        # The first matching path owns all methods, including 405 responses.
        terminals.setdefault(prefix, Terminal(prefix, intern(param[1]), table))
    return terminals


@dataclass(slots=True)
class _Matchers:
    """Share patterns and capture layouts only while compiling this router."""

    captures: dict[tuple[_Capture, ...], list[_Capture]] = field(
        default_factory=dict
    )
    patterns: dict[str, _Match] = field(default_factory=dict)

    def ranked(
        self, buckets: _Buckets, index: int | None, order: dict[str, int]
    ) -> _Ranked:
        ranked = {}
        for key, routes in buckets.items():
            match, by_last = self.compile(routes, index)
            ranked[key] = (
                match,
                {
                    last: (order[path], candidate)
                    for (last, candidate), (path, _) in zip(
                        by_last.items(), routes, strict=True
                    )
                },
            )
        return ranked

    def compile(
        self, routes: Iterable[_Route], index: int | None = None
    ) -> Matcher:
        alternatives: list[str] = []
        by_last: dict[int | None, Dynamic] = {}
        group = 0
        for path, table in routes:
            groups = []
            for name in PARAM.findall(path):
                group += 1
                groups.append((intern(name), group))
            alternatives.append(_pattern(path, index))
            by_last[group] = (
                table,
                self.captures.setdefault(tuple(groups), groups),
            )
        pattern = "|".join(alternatives) or "(?!)"
        if pattern not in self.patterns:
            self.patterns[pattern] = re.compile(pattern).fullmatch
        return self.patterns[pattern], by_last


def _pattern(path: str, index: int | None) -> str:
    # Dispatch already checked this entire literal segment. Routes differing
    # only in that segment can share one regular expression.
    if index is None:
        return _escape(path)
    return "/".join(
        "[^/]+" if i == index and part and "{" not in part else _escape(part)
        for i, part in enumerate(path.split("/", index + 1))
    )


def _escape(path: str) -> str:
    return "".join(
        "([^/]+)" if i % 2 else re.escape(part)
        for i, part in enumerate(PARAM.split(path))
    )
