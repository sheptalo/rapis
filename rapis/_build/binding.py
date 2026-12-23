"""Bind handler arguments from the request, path, middleware and parsers."""

from collections.abc import Sequence
from typing import Any

import msgspec

from rapis.exceptions import BuildError
from rapis.parser import bind_int
from rapis.types import (
    PARAM,
    Middleware,
    Param,
    Parser,
    ParserCallable,
    Request,
)


def build_binding(
    name: str,
    params: Sequence[Param],
    path: str,
    inner: tuple[Middleware, ...],
    parsers: Sequence[Parser],
) -> tuple[ParserCallable | None, list[Parser]]:
    """Return the argument binder and the parsers used by this handler."""
    found = PARAM.findall(path)
    path_names = set(found)
    if len(path_names) != len(found):
        raise BuildError(f"{name}: path params repeated {found}")
    provided = {key for mw in inner for key in getattr(mw, "provides", ())}
    rest = [pr for pr in parsers if pr.fields is None]
    if len(rest) > 1:
        raise BuildError(
            f"{name}: Only one parser can take the remaining parameters"
        )
    request_names, path_params, state_names, per_parser = _distribute(
        name, params, path_names, provided, parsers, rest
    )

    sources = [_bind_request(n) for n in request_names]
    if path_params:
        sources.append(_bind_path(path_params))
    if state_names:
        sources.append(_bind_state(state_names))
    used = [pr for pr in parsers if per_parser[id(pr)]]
    parsed = [pr.build(per_parser[id(pr)]) for pr in used]
    return _compose(sources, parsed), used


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


def _bind_request(name: str) -> ParserCallable:
    return lambda req: {name: req}


def _bind_path(params: Sequence[Param]) -> ParserCallable:
    names = [p.name for p in params]
    if all(p.type is str for p in params):
        if len(names) == 1:
            name = names[0]
            return lambda req: {name: req.path_params[name]}
        return lambda req: {n: req.path_params[n] for n in names}

    model = msgspec.defstruct(
        "PathParams", [(p.name, p.type) for p in params], kw_only=True
    )
    if len(params) == 1 and params[0].type is int:
        return bind_int(names[0], model, query=False)
    convert, asdict = msgspec.convert, msgspec.structs.asdict
    return lambda req: asdict(convert(req.path_params, model, strict=False))


def _bind_state(names: list[str]) -> ParserCallable:
    if len(names) == 1:
        name = names[0]
        return lambda req: {name: req.state[name]}
    return lambda req: {n: req.state[n] for n in names}


def _compose(
    sources: list[ParserCallable], parsers: list[ParserCallable]
) -> ParserCallable | None:
    if not sources and len(parsers) <= 1:
        return parsers[0] if parsers else None

    # Built-in sources return fresh dicts. Custom parsers may reuse theirs.
    first, *rest = sources or [_empty]
    rest.extend(parsers)

    if not rest:
        return first

    # Avoid a loop for the common path/query and request/path/query cases.
    if len(rest) == 1:
        second = rest[0]

        def pair(req: Request) -> dict[str, Any]:
            kw = first(req)
            kw |= second(req)
            return kw

        return pair
    if len(rest) == 2:
        second, third = rest

        def triple(req: Request) -> dict[str, Any]:
            kw = first(req)
            kw |= second(req)
            kw |= third(req)
            return kw

        return triple

    def bind(req: Request) -> dict[str, Any]:
        kw = first(req)
        for source in rest:
            kw |= source(req)
        return kw

    return bind


def _empty(_req: Request) -> dict[str, Any]:
    return {}
