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


class MsgSpecParser(Parser):
    """Bind and validate query strings, JSON bodies, headers or cookies.

    Assign `MsgSpecParser()` to `router.parser` for a query default,
    or decorate a route with `@MsgSpecParser("body")` to read JSON.
    Pass `fields=("limit",)` to target specific handler arguments, or
    annotate them with `FromQuery[T]`, `FromBody[T]`, `FromHeader[T]`
    or `FromCookie[T]` for parameter-level source selection.
    When a body parser is assigned a single `msgspec.Struct` parameter,
    the entire JSON document is decoded into that struct.

    Query scalars use the last value (as in `request.query`). Collection
    annotations, such as `list[int]` and `tuple[str, ...]`, receive all
    values in order, even a single value. Missing values use the usual
    msgspec defaults and validation.

    Use `@MsgSpecParser("headers", fields=("x_request_id",))` to bind
    `X-Request-Id`. Header names are case-insensitive; underscores in
    argument names become hyphens. Scalar headers use the first value,
    and collections receive all field occurrences without splitting commas.
    Use `@MsgSpecParser("cookies", fields=("session",))` to bind the named
    cookie. Cookie names are case-sensitive, and duplicate names use
    the last parsed value. All sources support msgspec's Annotated
    constraints and use its validation errors for invalid values.
    """

    def __init__(
        self, source: str = "query", fields: Sequence[str] | None = None
    ) -> None:
        if source not in ("query", "body", "headers", "cookies"):
            raise ValueError(f"unknown source {source!r}")
        self.source = source
        self.fields = fields
        self.needs_body = source == "body"

    def build(self, params: list[Param]) -> ParserCallable:
        asdict = msgspec.structs.asdict
        if self.source == "body" and len(params) == 1:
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
        model = msgspec.defstruct(
            "Params",
            [
                (p.name, p.type) if p.required else (p.name, p.type, p.default)
                for p in params
            ],
            kw_only=True,
        )
        if self.source == "body":
            decode = msgspec.json.Decoder(model).decode
            return lambda req: asdict(decode(req.body or b"{}"))
        convert = msgspec.convert
        if self.source == "query":
            repeated = {p.name for p in params if _is_collection(p.type)}
            if not repeated:
                return lambda req: asdict(
                    convert(req.query, model, strict=False)
                )
            return lambda req: asdict(
                convert(_query_values(req, repeated), model, strict=False)
            )
        if self.source == "headers":
            names = [
                (
                    p.name,
                    p.name.replace("_", "-").lower(),
                    _is_collection(p.type),
                )
                for p in params
            ]
            return lambda req: asdict(
                convert(_header_values(req, names), model, strict=False)
            )
        return lambda req: asdict(
            convert(_cookie_values(req), model, strict=False)
        )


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
