"""Bind handler arguments from the request, path, middleware and parsers."""

from collections.abc import Callable, Sequence
from operator import attrgetter
from typing import Annotated, Any, get_args, get_origin

import msgspec

from rapis._annotations import _Source, strip_annotated
from rapis.exceptions import BuildError
from rapis.parser import (
    _SOURCE_PARSERS,
    MsgSpecParser,
    _ScalarFields,
    bind_params,
)
from rapis.types import (
    PARAM,
    Middleware,
    Param,
    Parser,
    ParserCallable,
    Request,
)

type _Signature = tuple[tuple[str, type, int], ...]
type Binders = dict[tuple[type[Parser] | None, _Signature], ParserCallable]
_MAX_BINDERS = 128
_parser_builds: dict[type[Parser], Callable[..., ParserCallable]] = {
    tp: tp.build for tp in _SOURCE_PARSERS.values()
}
_parser_builds[MsgSpecParser] = MsgSpecParser.build
_path_values = attrgetter("path_params")


def build_binding(
    name: str,
    params: Sequence[Param],
    path: str,
    inner: tuple[Middleware, ...],
    parsers: Sequence[Parser],
    binders: Binders,
) -> tuple[ParserCallable | None, list[Parser]]:
    """Return the argument binder and the parsers used by this handler."""
    found = PARAM.findall(path)
    if not found and not inner:
        if not params and not parsers:
            return None, []
        if params and _uses_default_parser(params, parsers):
            parser = parsers[0]
            return _bind_source(list(params), binders, parser), [parser]

    path_names = set(found)
    if len(path_names) != len(found):
        raise BuildError(f"{name}: path params repeated {found}")
    provided = {key for mw in inner for key in getattr(mw, "provides", ())}
    params, parsers = _lower_sources(
        name, params, path_names, provided, parsers
    )
    rest = [pr for pr in parsers if pr.fields is None]
    if len(rest) > 1:
        raise BuildError(
            f"{name}: Only one parser can take the remaining parameters"
        )
    request_names, path_params, state_names, per_parser = _distribute(
        name, params, path_names, provided, parsers, rest
    )

    used = [pr for pr in parsers if per_parser[id(pr)]]
    if path_params and len(path_params) == len(params) and not used:
        # Only pass through unmodified path values in handler order.
        if (
            not inner
            and _all_str(path_params)
            and [p.name for p in path_params] == found
        ):
            return _path_values, []
        return _bind_source(path_params, binders), []

    sources = [_bind_request(n) for n in request_names]
    if path_params:
        sources.append(_bind_source(path_params, binders))
    if state_names:
        sources.append(_bind_state(state_names))
    parsed = [_bind_source(per_parser[id(pr)], binders, pr) for pr in used]
    return _compose(sources, parsed), used


def _uses_default_parser(
    params: Sequence[Param], parsers: Sequence[Parser]
) -> bool:
    return (
        len(parsers) == 1
        and builtin_source(parsers[0]) is not None
        and parsers[0].fields is None
        and all(p.type is int or p.type is str for p in params)
    )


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
        lowered_param = p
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
                lowered_param = Param(p.name, tp, p.default)
        lowered.append(lowered_param)
    return lowered, [
        *parsers,
        *(
            _SOURCE_PARSERS[source.value](fields=fields)
            for source, fields in groups.items()
        ),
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


def _bind_request(name: str) -> ParserCallable:
    return lambda req: {name: req}


def builtin_source(parser: Parser) -> type[Parser] | None:
    """Return the effective parser class only for unmodified built-ins."""
    cls = type(parser)
    if (
        type(cls) is not type
        or cls not in _parser_builds
        or cls.build is not _parser_builds[cls]
        or "build" in vars(parser)
    ):
        return None
    if type(parser) is MsgSpecParser:
        if type(parser.source) is not str:
            return None
        source = _SOURCE_PARSERS.get(parser.source)
        if source is None or source.build is not _parser_builds.get(source):
            return None
        return source
    return cls


def _bind_source(
    params: list[Param], binders: Binders, parser: Parser | None = None
) -> ParserCallable:
    # Custom parsers may use route-local state, even with identical fields.
    source = builtin_source(parser) if parser is not None else None
    if parser is not None and source is None:
        return parser.build(params)

    signature = _signature(params)
    key = source, signature
    if signature and (cached := binders.get(key)) is not None:
        return cached
    bind = _bind_path(params) if parser is None else parser.build(params)
    if signature and len(binders) < _MAX_BINDERS:
        binders[key] = bind
    return bind


def _signature(params: list[Param]) -> _Signature:
    # Reuse only simple field layouts within this App.build(). The identity
    # of each default matters, even when two immutable values compare equal.
    fields = []
    for p in params:
        if (
            type(p.name) is not str
            or (p.type is not int and p.type is not str)
            or (not p.required and type(p.default) is not p.type)
        ):
            return ()
        fields.append((p.name, p.type, id(p.default)))
    return tuple(fields)


def _all_str(params: Sequence[Param]) -> bool:
    if len(params) == 1:
        return params[0].type is str
    return all(p.type is str for p in params)


def _bind_path(params: Sequence[Param]) -> ParserCallable:
    if _all_str(params):
        if len(params) == 1:
            name = params[0].name
            return lambda req: {name: req.path_params[name]}
        names = [p.name for p in params]
        return lambda req: {n: req.path_params[n] for n in names}

    fields = tuple((p.name, p.type) for p in params)
    if not all(tp in (int, str) for _, tp in fields):
        return bind_params(list(fields), query=False)
    return _bind_numeric_path(fields)


def _bind_numeric_path(fields: tuple[tuple[str, Any], ...]) -> ParserCallable:
    # Resolve the optional accelerator when the route is built.
    from rapis.parser import _bind_fields

    model = msgspec.defstruct("PathParams", fields, kw_only=True)
    convert, asdict = msgspec.convert, msgspec.structs.asdict
    parse = _bind_fields
    if any(
        name.startswith("__") and name.endswith("__") for name, _ in fields
    ):
        parse = None

    def bind(req: Request) -> dict[str, Any]:
        values = req.path_params
        if parse is not None and (bound := parse(values, fields)) is not None:
            return bound

        # Preserve direct lookups after middleware and Python's int limit.
        # Non-canonical integers require validation of the whole path model.
        result: dict[str, Any] = {}
        for name, tp in fields:
            raw = values[name]
            if tp is int:
                if not (
                    raw.isascii()
                    and raw.isdecimal()
                    and (raw[0] != "0" or raw == "0")
                ):
                    return asdict(convert(values, model, strict=False))
                result[name] = int(raw)
            else:
                result[name] = raw
        return result

    return bind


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
    rest.extend(p.__call__ if type(p) is _ScalarFields else p for p in parsers)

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
