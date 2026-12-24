"""Bind handler arguments from the request, path, middleware and parsers."""

from collections.abc import Sequence
from typing import Annotated, Any, get_args, get_origin

import msgspec

from rapis._annotations import _Source, strip_annotated
from rapis.exceptions import BuildError
from rapis.parser import _SOURCE_PARSERS
from rapis.types import (
    PARAM,
    Middleware,
    Param,
    Parser,
    ParserCallable,
    Request,
    Step,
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
    params, parsers = _lower_sources(name, params, path_names, provided, parsers)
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
    return _compose(steps, parsed), used


def _lower_sources(
    name: str,
    params: Sequence[Param],
    path_names: set[str],
    provided: set[str],
    parsers: Sequence[Parser],
) -> tuple[list[Param], list[Parser]]:
    """Lower parameter-level sources to ordinary field-specific parsers."""
    explicit = {f for pr in parsers if pr.fields for f in pr.fields}
    groups: dict[_Source, list[str]] = {}
    lowered = []
    for p in params:
        if get_origin(p.type) is Annotated:
            tp, *metadata = get_args(p.type)
            sources = [m for m in metadata if isinstance(m, _Source)]
            if sources:
                if (
                    len(sources) != 1
                    or tp is Request
                    or p.name in path_names
                    or p.name in provided
                    or p.name in explicit
                ):
                    raise BuildError(
                        f"{name}: conflicting sources for parameter {p.name!r}"
                    )
                groups.setdefault(sources[0], []).append(p.name)
                extras = [m for m in metadata if not isinstance(m, _Source)]
                if extras:
                    tp = Annotated[tp, *extras]
                p = Param(p.name, tp, p.default)
        lowered.append(p)
    return lowered, [
        *parsers,
        *(_SOURCE_PARSERS[source.value](fields=fields) for source, fields in groups.items()),
    ]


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
        if strip_annotated(p.type) is Request:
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
