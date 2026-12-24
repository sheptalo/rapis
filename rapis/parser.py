import warnings
from collections.abc import Sequence
from http.cookies import CookieError, SimpleCookie
from types import UnionType
from typing import Any, Union, get_args, get_origin
from urllib.parse import parse_qsl

import msgspec

from rapis._annotations import strip_annotated
from rapis.exceptions import HTTPError
from rapis.types import Param, Parser, ParserCallable, Request


def _is_collection(tp: Any) -> bool:
    tp = strip_annotated(tp)
    origin = get_origin(tp)
    if origin in (Union, UnionType):
        args = [arg for arg in get_args(tp) if arg is not type(None)]
        return len(args) == 1 and _is_collection(args[0])
    return (origin or tp) in (list, tuple, set, frozenset, Sequence)


def _model(params: list[Param]) -> type[msgspec.Struct]:
    return msgspec.defstruct(
        "Params",
        [
            (p.name, p.type) if p.required else (p.name, p.type, p.default)
            for p in params
        ],
        kw_only=True,
    )


class QueryParser(Parser):
    """Bind typed query parameters.

    Assign to `router.parser` as a default, use as a route decorator
    with optional `fields`, or annotate parameters with `FromQuery[T]`.
    Scalars use the last value (as in `request.query`); collections
    receive all values in order. Missing values use msgspec defaults.
    """

    needs_body = False

    def __init__(self, fields: Sequence[str] | None = None) -> None:
        self.fields = fields

    def build(self, params: list[Param]) -> ParserCallable:
        model = _model(params)
        convert, asdict = msgspec.convert, msgspec.structs.asdict
        repeated = {p.name for p in params if _is_collection(p.type)}
        if not repeated:
            return lambda req: asdict(convert(req.query, model, strict=False))
        return lambda req: asdict(
            convert(_query_values(req, repeated), model, strict=False)
        )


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
        return lambda req: asdict(
            convert(_cookie_values(req), model, strict=False)
        )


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


def _query_values(req: Request, repeated: set[str]) -> dict[str, Any]:
    values: dict[str, Any] = req.query.copy()
    groups: dict[str, list[str]] = {}
    for key, value in parse_qsl(
        req.scope.query_string, keep_blank_values=True
    ):
        if key in repeated:
            groups.setdefault(key, []).append(value)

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


def _cookie_values(req: Request) -> dict[str, str]:
    headers = req.scope.headers
    get_all = getattr(headers, "get_all", None)
    values = (
        get_all("cookie")
        if get_all is not None
        else [
            value for key, value in headers.items() if key.lower() == "cookie"
        ]
    )
    cookies = SimpleCookie()
    try:
        for value in values:
            cookies.load(value)
    except CookieError as exc:
        raise HTTPError(400, "Malformed Cookie header") from exc
    return {key: morsel.value for key, morsel in cookies.items()}
