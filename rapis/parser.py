from collections.abc import Sequence
from typing import Any

import msgspec

from rapis.types import Param, Parser, ParserCallable, Request


class MsgSpecParser(Parser):
    """Bind and validate query strings or JSON bodies using msgspec.

    Assign `MsgSpecParser()` to `router.parser` for a query default,
    or decorate a route with `@MsgSpecParser("body")` to read JSON.
    Pass `fields=("limit",)` to target specific handler arguments.
    When a body parser is assigned a single `msgspec.Struct` parameter,
    the entire JSON document is decoded into that struct.
    """

    def __init__(
        self, source: str = "query", fields: Sequence[str] | None = None
    ) -> None:
        if source not in ("query", "body"):
            raise ValueError(f"unknown source {source!r}")
        self.source = source
        self.fields = fields
        self.needs_body = source == "body"

    def build(self, params: list[Param]) -> ParserCallable:
        asdict = msgspec.structs.asdict
        if (
            self.source == "body"
            and len(params) == 1
            and issubclass(params[0].type, msgspec.Struct)
        ):
            (p,) = params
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
        if self.source == "query":
            return _bind_query(params, model)
        decode = msgspec.json.Decoder(model).decode
        return lambda req: asdict(decode(req.body or b"{}"))


def _bind_query(
    params: list[Param], model: type[msgspec.Struct]
) -> ParserCallable:
    convert, asdict = msgspec.convert, msgspec.structs.asdict
    if len(params) == 1:
        (param,) = params
        name = param.name
        if param.type is int:
            return bind_int(name, model, query=True)
        if param.type is str:

            def text(req: Request) -> dict[str, Any]:
                query = req.query
                raw = query.get(name)
                if type(raw) is str:
                    return {name: raw}
                return asdict(convert(query, model, strict=False))

            return text

    return lambda req: asdict(convert(req.query, model, strict=False))


def bind_int(
    name: str, model: type[msgspec.Struct], *, query: bool
) -> ParserCallable:
    convert, asdict = msgspec.convert, msgspec.structs.asdict

    def bind(req: Request) -> dict[str, Any]:
        values = req.query if query else req.path_params
        raw = values.get(name)
        # Only shortcut ordinary unsigned decimals that fit in 64 bits.
        # Let msgspec handle signs, leading zeros, defaults and range errors.
        if (
            type(raw) is str
            and len(raw) <= 19
            and raw.isascii()
            and raw.isdecimal()
            and (raw[0] != "0" or raw == "0")
        ):
            return {name: int(raw)}
        return asdict(convert(values, model, strict=False))

    return bind
