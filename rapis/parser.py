import warnings
from collections.abc import Callable, Sequence
from types import UnionType
from typing import Any, Union, get_args, get_origin
from urllib.parse import parse_qsl

import msgspec

from rapis._annotations import strip_annotated
from rapis.types import Param, Parser, ParserCallable, Request

type _Arguments = dict[str, Any]
type _Field = tuple[str, Any] | tuple[str, Any, Any]
type _Binder = Callable[
    [dict[str, str], tuple[_Field, ...]], _Arguments | None
]
_bind_fields: _Binder | None
_group_query: Callable[[str, set[str]], dict[str, list[str]] | None] | None

try:
    from rapis._speedups import bind_fields, group_query
except ImportError:
    _bind_fields = None
    _group_query = None
else:
    _bind_fields = bind_fields
    _group_query = group_query


def _is_collection(tp: Any) -> bool:
    tp = strip_annotated(tp)
    origin = get_origin(tp)
    if origin in (Union, UnionType):
        args = [arg for arg in get_args(tp) if arg is not type(None)]
        return len(args) == 1 and _is_collection(args[0])
    return (origin or tp) in (list, tuple, set, frozenset, Sequence)


def _fields(params: list[Param]) -> list[_Field]:
    return [
        (p.name, p.type) if p.required else (p.name, p.type, p.default)
        for p in params
    ]


def _model(params: list[Param]) -> type[msgspec.Struct]:
    return msgspec.defstruct("Params", _fields(params), kw_only=True)


class QueryParser(Parser):
    """Bind typed query parameters.

    Assign to `router.parser` as a default, use as a route decorator
    with optional `fields`, or annotate parameters with `FromQuery[T]`.
    Scalars use the last value (as in `request.query`); collections
    receive all values in order. A msgspec.Struct parameter receives the
    whole flat query, using its encoded field names, defaults and validation.
    Other parameters still bind by name.
    """

    needs_body = False

    def __init__(self, fields: Sequence[str] | None = None) -> None:
        self.fields = fields

    def build(self, params: list[Param]) -> ParserCallable:
        fields: list[Param] = []
        models: list[ParserCallable] = []
        for p in params:
            tp = strip_annotated(p.type)
            origin = get_origin(tp) or tp
            if isinstance(origin, type) and issubclass(origin, msgspec.Struct):
                models.append(_bind_query_struct(p, tp))
            else:
                fields.append(p)
        if not models:
            return _bind_query_fields(fields)
        if fields:
            models.insert(0, _bind_query_fields(fields))
        if len(models) == 1:
            return models[0]

        def bind(req: Request) -> _Arguments:
            result: _Arguments = {}
            for parser in models:
                result.update(parser(req))
            return result

        return bind


def _bind_query_fields(params: list[Param]) -> ParserCallable:
    repeated = {p.name for p in params if _is_collection(p.type)}
    if not repeated:
        return bind_params(_fields(params), query=True)
    model = _model(params)
    convert, asdict = msgspec.convert, msgspec.structs.asdict
    return lambda req: asdict(
        convert(_query_values(req, repeated), model, strict=False)
    )


def _bind_query_struct(p: Param, tp: Any) -> ParserCallable:
    repeated = {
        f.encode_name
        for f in msgspec.structs.fields(tp)
        if _is_collection(f.type)
    }
    convert = msgspec.convert
    name, model, default, required = p.name, p.type, p.default, p.required

    def bind(req: Request) -> _Arguments:
        values = _query_values(req, repeated) if repeated else req.query
        return {
            name: default
            if not required and not values
            else convert(values, model, strict=False)
        }

    return bind


class BodyParser(Parser):
    """Bind a JSON request body using msgspec.

    Use as a route decorator with optional `fields`, or annotate
    parameters with `FromBody[T]`. A single msgspec.Struct parameter
    receives the entire JSON document; other fields are read by name.
    """

    needs_body = True

    def __init__(self, fields: Sequence[str] | None = None) -> None:
        self.fields = fields

    def build(self, params: list[Param]) -> ParserCallable:
        if len(params) == 1:
            (p,) = params
            tp = strip_annotated(p.type)
            if isinstance(tp, type) and issubclass(tp, msgspec.Struct):
                decode = msgspec.json.Decoder(p.type).decode
                name, default = p.name, p.default
                if p.required:
                    return lambda req: {name: decode(req.body)}
                return lambda req: {
                    name: decode(req.body) if req.body else default
                }
        decode = msgspec.json.Decoder(_model(params)).decode
        asdict = msgspec.structs.asdict
        return lambda req: asdict(decode(req.body or b"{}"))


class HeaderParser(Parser):
    """Bind typed HTTP header values.

    Use as a route decorator with optional `fields`, or annotate
    parameters with `FromHeader[T]`. Names are case-insensitive;
    underscores map to hyphens. Scalars use the first value, while
    collections receive all field occurrences without splitting commas.
    """

    needs_body = False

    def __init__(self, fields: Sequence[str] | None = None) -> None:
        self.fields = fields

    def build(self, params: list[Param]) -> ParserCallable:
        model = _model(params)
        convert, asdict = msgspec.convert, msgspec.structs.asdict
        names = [
            (p.name, p.name.replace("_", "-").lower(), _is_collection(p.type))
            for p in params
        ]
        return lambda req: asdict(
            convert(_header_values(req, names), model, strict=False)
        )


class CookieParser(Parser):
    """Bind typed cookie values.

    Use as a route decorator with optional `fields`, or annotate
    parameters with `FromCookie[T]`. Names are case-sensitive and
    duplicate names use the last parsed value.
    """

    needs_body = False

    def __init__(self, fields: Sequence[str] | None = None) -> None:
        self.fields = fields

    def build(self, params: list[Param]) -> ParserCallable:
        model = _model(params)
        convert, asdict = msgspec.convert, msgspec.structs.asdict
        return lambda req: asdict(convert(req.cookies, model, strict=False))


_SOURCE_PARSERS = {
    "query": QueryParser,
    "body": BodyParser,
    "headers": HeaderParser,
    "cookies": CookieParser,
}


class MsgSpecParser(Parser):
    """Deprecated compatibility parser; scheduled for removal in 0.4.0.

    Use `QueryParser`, `BodyParser`, `HeaderParser`, or `CookieParser`
    instead. Existing source and fields settings are supported.
    """

    def __init__(
        self, source: str = "query", fields: Sequence[str] | None = None
    ) -> None:
        if source not in _SOURCE_PARSERS:
            raise ValueError(f"unknown source {source!r}")
        warnings.warn(
            "MsgSpecParser is deprecated and will be removed in 0.4.0. "
            "Use QueryParser, BodyParser, HeaderParser or CookieParser "
            "instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.source = source
        self.fields = fields
        self.needs_body = source == "body"

    def build(self, params: list[Param]) -> ParserCallable:
        return _SOURCE_PARSERS[self.source](fields=self.fields).build(params)


def _query_groups(qs: str, names: set[str]) -> dict[str, list[str]]:
    if _group_query is not None:
        groups = _group_query(qs, names)
        if groups is not None:
            return groups
    out: dict[str, list[str]] = {}
    if type(qs) is not str or "%" in qs or "+" in qs:
        for key, value in parse_qsl(qs, keep_blank_values=True):
            if key in names:
                out.setdefault(key, []).append(value)
    else:
        for pair in qs.split("&"):
            if pair:
                key, _, value = pair.partition("=")
                if key in names:
                    out.setdefault(key, []).append(value)
    return out


def _query_values(req: Request, repeated: set[str]) -> dict[str, Any]:
    values: dict[str, Any] = req.query.copy()
    raw = req.scope.query_string
    groups = _query_groups(raw, repeated)

    for name in repeated:
        if name in values:
            items = groups.get(name)
            # If middleware changed the scalar view, respect that change
            # instead of reintroducing a removed or replaced query value.
            values[name] = (
                items
                if items and items[-1] == values[name]
                else [values[name]]
            )
    return values


def _header_values(
    req: Request, names: list[tuple[str, str, bool]]
) -> dict[str, Any]:
    headers = req.scope.headers
    get_all = getattr(headers, "get_all", None)
    if get_all is None:
        grouped: dict[str, list[str]] = {}
        for key, value in headers.items():
            grouped.setdefault(key.lower(), []).append(value)
        get_all = grouped.get
    return {
        name: items if repeated else items[0]
        for name, header, repeated in names
        if (items := get_all(header))
    }


def _simple_fields(fields: list[_Field]) -> bool:
    for field in fields:
        name = field[0]
        # A dunder field may affect model construction or msgspec hooks.
        if type(name) is not str or (
            name.startswith("__") and name.endswith("__")
        ):
            return False
        if field[1] is not int and field[1] is not str:
            return False
        if len(field) == 3 and type(field[2]) is not field[1]:
            return False
    return True


class _ScalarFields(msgspec.Struct, frozen=True):
    """Keep the native field layout and its validating fallback together."""

    parse: _Binder
    model: type[msgspec.Struct]
    query: bool
    fields: tuple[_Field, ...]

    def __call__(self, req: Request) -> _Arguments:
        values = req.query if self.query else req.path_params
        result = self.parse(values, self.fields)
        return self.validate(values) if result is None else result

    def validate(self, values: dict[str, str]) -> _Arguments:
        return msgspec.structs.asdict(
            msgspec.convert(values, self.model, strict=False)
        )


def bind_params(fields: list[_Field], *, query: bool) -> ParserCallable:
    title = "Params" if query else "PathParams"
    model = msgspec.defstruct(title, fields, kw_only=True)

    convert, asdict = msgspec.convert, msgspec.structs.asdict
    simple = _simple_fields(fields)
    if fields and simple and _bind_fields is not None:
        plan = _ScalarFields(_bind_fields, model, query, tuple(fields))
        return plan if query else plan.__call__

    if simple and len(fields) == 1:
        name, tp = fields[0][:2]
        if tp is int:
            return _bind_int(name, model, query=query)
        if query and tp is str:

            def text(req: Request) -> _Arguments:
                query_values = req.query
                if (
                    type(query_values) is dict
                    and len(query_values) == 1
                    and type(next(iter(query_values))) is str
                ):
                    raw = query_values.get(name)
                    if type(raw) is str:
                        return {name: raw}
                return asdict(convert(query_values, model, strict=False))

            return text

    if query:
        return lambda req: asdict(convert(req.query, model, strict=False))
    return lambda req: asdict(convert(req.path_params, model, strict=False))


def _bind_int(
    name: str, model: type[msgspec.Struct], *, query: bool
) -> ParserCallable:
    convert, asdict = msgspec.convert, msgspec.structs.asdict

    def bind(req: Request) -> _Arguments:
        values = req.query if query else req.path_params
        # Only shortcut ordinary unsigned decimals that fit in 64 bits.
        # Let msgspec handle signs, leading zeros, defaults and range errors.
        if (
            type(values) is dict
            and len(values) == 1
            and type(next(iter(values))) is str
            and type(raw := values.get(name)) is str
            and len(raw) <= 19
            and raw.isascii()
            and raw.isdecimal()
            and (raw[0] != "0" or raw == "0")
        ):
            return {name: int(raw)}
        return asdict(convert(values, model, strict=False))

    return bind
