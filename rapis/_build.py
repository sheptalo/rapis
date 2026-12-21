import functools
import inspect
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Generator, Iterable, Sequence
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any, get_type_hints

import msgspec

from rapis.exceptions import BuildError, HTTPError
from rapis.responses import method_not_allowed, not_found
from rapis.router import Router
from rapis.serializer import json
from rapis.types import (
    PARAM,
    PARSER_LITERAL,
    SERIALIZER_LITERAL,
    Dynamic,
    Handler,
    HandlerSpec,
    Matcher,
    Middleware,
    Param,
    Parser,
    ParserCallable,
    Request,
    Response,
    Serializer,
    Step,
    Walked,
)

_GROUPS_FROM = 32


@dataclass(slots=True)
class _Route:
    call: Handler
    name: str


def _walk(
    router: "Router",
    prefix: str = "",
    inner: tuple[Middleware, ...] = (),
    parser: Parser | None = None,
    serializer: Serializer | None = None,
    *,
    root: bool = True,
) -> Generator[Walked, None, None]:
    if router.outer_middlewares and not root:
        raise BuildError("outer middlewares allowed only in root router")
    prefix += router.prefix
    inner += tuple(router.middlewares)
    parser = router.parser or parser
    serializer = router.serializer or serializer
    for spec in router.handlers:
        yield spec, prefix, inner, parser, serializer
    for child in router.children:
        yield from _walk(child, prefix, inner, parser, serializer, root=False)


def _compile(
    spec: HandlerSpec,
    prefix: str,
    inner: tuple[Middleware, ...],
    default_parser: Parser | None,
    default_serializer: Serializer | None,
) -> tuple[str, tuple[str, ...], _Route]:
    func = spec.func
    name = getattr(func, "__qualname__", repr(func))
    full_path = prefix + spec.path

    hints = get_type_hints(func)
    params = [
        Param(n, hints.get(n, str), p.default)
        for n, p in inspect.signature(func).parameters.items()
    ]
    found = PARAM.findall(full_path)
    path_names = set(found)
    if len(path_names) != len(found):
        raise BuildError(f"{name}: path params repeated {found}")
    provided = {key for mw in inner for key in getattr(mw, "provides", ())}

    parsers: list[Parser] = getattr(
        func, PARSER_LITERAL, [default_parser] if default_parser else []
    )
    rest = [pr for pr in parsers if pr.fields is None]
    if len(rest) > 1:
        raise BuildError(
            f"{name}: Only one parser can take the remaining parameters"
        )
    request_names, path_params, state_names, per_parser = _distribute(
        name, params, path_names, provided, parsers, rest
    )

    steps = [_put_request(n) for n in request_names]
    if path_params:
        steps.append(_put_path(path_params))
    if state_names:
        steps.append(_put_state(state_names))
    used = [pr for pr in parsers if per_parser[id(pr)]]
    parsed = [pr.build(per_parser[id(pr)]) for pr in used]

    serializer = getattr(func, SERIALIZER_LITERAL, default_serializer) or json
    render = serializer.build(
        hints.get("return", inspect.Parameter.empty), spec.status
    )
    body_parsers = [pr for pr in used if pr.needs_body]
    body_limit = min(
        (
            limit
            for pr in body_parsers
            if (limit := getattr(pr, "max_body_size", None)) is not None
        ),
        default=None,
    )
    bind = _compose(steps, parsed)
    call = _pipeline(func, bind, bool(body_parsers), render, body_limit)
    for mw in reversed(inner):
        call = functools.partial(mw, call)
    return full_path, spec.methods, _Route(call, name)


def _distribute(
    name: str,
    params: Sequence[Param],
    path_names: set[str],
    provided: set[str],
    parsers: Sequence[Parser],
    rest: Sequence[Parser],
) -> tuple[list[str], list[Param], list[str], dict[int, list[Param]]]:
    explicit = {f: pr for pr in parsers if pr.fields for f in pr.fields}
    request_names, path_params, state_names = [], [], []
    per_parser: dict[int, list[Param]] = {id(pr): [] for pr in parsers}
    for p in params:
        if p.type is Request:
            request_names.append(p.name)
        elif p.name in path_names:
            path_params.append(p)
        elif p.name in provided:
            state_names.append(p.name)
        elif p.name in explicit:
            per_parser[id(explicit[p.name])].append(p)
        elif rest:
            per_parser[id(rest[0])].append(p)
        elif p.required:
            raise BuildError(
                f"{name}: parameter {p.name!r} seems to not have an source "
                "(path, middleware.provides, parser or default)"
            )
    if missing := path_names - {p.name for p in path_params}:
        raise BuildError(f"{name}: not allowed {sorted(missing)}")
    if unknown := set(explicit) - {p.name for p in params}:
        raise BuildError(f"{name}: unknown parser fields: {sorted(unknown)}")
    return request_names, path_params, state_names, per_parser


def _put_request(name: str) -> Step:
    def step(req: Request, kw: dict[str, Any]) -> None:
        kw[name] = req

    return step


def _put_path(params: Sequence[Param]) -> Step:
    names = [p.name for p in params]
    if all(p.type is str for p in params):

        def step_str(req: Request, kw: dict[str, Any]) -> None:
            for n in names:
                kw[n] = req.path_params[n]

        return step_str
    model = msgspec.defstruct(
        "PathParams", [(p.name, p.type) for p in params], kw_only=True
    )
    convert, asdict = msgspec.convert, msgspec.structs.asdict

    def slow(req: Request, kw: dict[str, Any]) -> None:
        kw.update(asdict(convert(req.path_params, model, strict=False)))

    if not all(p.type in (int, str) for p in params):
        return slow
    # int берём напрямую только из простой десятичной строки; всё остальное
    # (знак, пробелы, ведущие нули, не-ASCII) отдаём msgspec, чтобы ошибки
    # и результаты совпадали с прежними
    typed = [(p.name, p.type is int) for p in params]

    def step(req: Request, kw: dict[str, Any]) -> None:
        pp = req.path_params
        for n, is_int in typed:
            raw = pp[n]
            if is_int:
                if not (
                    raw.isascii()
                    and raw.isdecimal()
                    and (raw[0] != "0" or raw == "0")
                ):
                    slow(req, kw)
                    return
                kw[n] = int(raw)
            else:
                kw[n] = raw

    return step


def _put_state(names: list[str]) -> Step:
    def step(req: Request, kw: dict[str, Any]) -> None:
        state = req.state
        for n in names:
            kw[n] = state[n]

    return step


def _put_parsed(parse: ParserCallable) -> Step:
    def step(req: Request, kw: dict[str, Any]) -> None:
        kw.update(parse(req))

    return step


def _compose(
    sources: Sequence[Step], parsers: Sequence[ParserCallable]
) -> ParserCallable | None:
    if not sources and len(parsers) == 1:
        return parsers[0]

    steps = (*sources, *map(_put_parsed, parsers))
    if not steps:
        return None
    if len(steps) == 1:
        (only,) = steps

        def bind_one(req: Request) -> dict[str, Any]:
            kw: dict[str, Any] = {}
            only(req, kw)
            return kw

        return bind_one

    def bind(req: Request) -> dict[str, Any]:
        kw: dict[str, Any] = {}
        for step in steps:
            step(req, kw)
        return kw

    return bind


def _pipeline(
    func: Callable[..., Awaitable[Any]],
    bind: ParserCallable | None,
    needs_body: bool,
    render: Callable[[Any], Response],
    body_limit: int | None = None,
) -> Handler:

    if bind is None:

        async def run_plain(_req: Request) -> Response:
            result = await func()
            return render(result)

        return run_plain
    if body_limit is not None:

        async def run_bounded(req: Request) -> Response:
            req.body = await _read_bounded_body(req, body_limit)
            result = await func(**bind(req))
            return render(result)

        return run_bounded
    if needs_body:

        async def run_body(req: Request) -> Response:
            req.body = await req.proto()
            result = await func(**bind(req))
            return render(result)

        return run_body

    async def run(req: Request) -> Response:
        result = await func(**bind(req))
        return render(result)

    return run


async def _read_bounded_body(req: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in req.proto:
        if len(body) + len(chunk) > limit:
            raise HTTPError(413, "Request body too large")
        body.extend(chunk)
    return bytes(body)


def build_dispatch(router: "Router") -> Callable[[Request], Handler]:
    static: dict[str, dict[str, Any]] = {}
    dynamic: dict[str, dict[str, Any]] = {}
    for spec, prefix, inner, parser, serializer in _walk(router):
        full_path, methods, route = _compile(
            spec, prefix, inner, parser, serializer
        )
        table = (dynamic if PARAM.search(full_path) else static).setdefault(
            full_path, {}
        )
        for m in methods:
            table.setdefault(m, []).append(route)

    for table in [*static.values(), *dynamic.values()]:
        for method, routes in table.items():
            plain = [r.name for r in routes]
            if len(plain) > 1:
                raise BuildError(f"ambiguous handlers for {method}: {plain}")
            table[method] = routes[0].call

    return _dispatcher(static, dynamic)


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


@dataclass(slots=True)
class _TerminalParam:
    prefix: str
    name: str
    table: dict[str, Any]


type _Routes = list[tuple[str, dict[str, Any]]]
type _Group = Matcher | _TerminalParam
type _Groups = dict[str | None, _Group]
type _Subgroups = dict[str | None, tuple[int, _Groups]]


def _group_matcher(routes: _Routes) -> _Group:
    # A single /literal/{param} template needs only an exact prefix check
    # and a non-empty final segment. Overlapping routes keep their order.
    if len(routes) == 1:
        path, table = routes[0]
        prefix, sep, last = path.rpartition("/")
        if sep and "{" not in prefix and (param := PARAM.fullmatch(last)):
            return _TerminalParam(prefix, param[1], table)
    return _alternation(routes)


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


def _group_routes(
    dynamic: dict[str, dict[str, Any]],
) -> tuple[int, int | None, _Groups | None, _Subgroups, _Group]:
    if len(dynamic) < _GROUPS_FROM:
        return 0, None, None, {}, _group_matcher(list(dynamic.items()))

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
    return index, offset, groups, subgroups, _alternation(shared)


def _dispatcher(
    static: dict[str, dict[str, Any]], dynamic: dict[str, dict[str, Any]]
) -> Callable[[Request], Handler]:
    index, start, groups, subgroups, ungrouped = _group_routes(dynamic)
    limit = 1 + max([index, *(i for i, _ in subgroups.values())])
    split = index, limit, subgroups

    def resolve(req: Request) -> Handler:
        scope = req.scope
        path = scope.path
        table = static.get(path)
        if table is None:
            selected: _Group | None
            if groups is None:
                selected = ungrouped
            elif start is not None:
                # A literal before the first parameter always ends in "/".
                selected = groups.get(
                    path[start : path.find("/", start)], ungrouped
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
                selected = selected or ungrouped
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
