"""Compile handlers with their argument binding, serializer and middleware."""

import functools
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, get_type_hints

from rapis._annotations import strip_annotated
from rapis._build.binding import build_binding
from rapis.exceptions import HTTPError
from rapis.serializer import json
from rapis.types import (
    PARSER_LITERAL,
    SERIALIZER_LITERAL,
    Handler,
    HandlerSpec,
    Middleware,
    Param,
    Parser,
    ParserCallable,
    Request,
    Response,
    Serializer,
)


@dataclass(slots=True)
class CompiledHandler:
    call: Handler
    name: str


def compile_handler(
    spec: HandlerSpec,
    path: str,
    inner: tuple[Middleware, ...],
    default_parser: Parser | None,
    default_serializer: Serializer | None,
    max_body_size: int | None,
) -> CompiledHandler:
    func = spec.func
    name = getattr(func, "__qualname__", repr(func))
    hints = get_type_hints(func, include_extras=True)
    params = [
        Param(n, hints.get(n, str), p.default)
        for n, p in inspect.signature(func).parameters.items()
    ]
    parsers: list[Parser] = getattr(
        func, PARSER_LITERAL, [default_parser] if default_parser else []
    )
    bind, used = build_binding(name, params, path, inner, parsers)

    serializer = getattr(func, SERIALIZER_LITERAL, default_serializer) or json
    render = serializer.build(
        strip_annotated(hints.get("return", inspect.Parameter.empty)),
        spec.status,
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
    if body_parsers and max_body_size is not None:
        body_limit = (
            max_body_size
            if body_limit is None
            else min(max_body_size, body_limit)
        )
    call = _pipeline(func, bind, bool(body_parsers), render, body_limit)
    for mw in reversed(inner):
        call = functools.partial(mw, call)
    return CompiledHandler(call, name)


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
    first: bytes | None = None
    body: bytearray | None = None
    async for chunk in req.proto:
        if body is None:
            if first is None:
                if len(chunk) > limit:
                    raise HTTPError(413, "Request body too large")
                first = chunk
                continue
            # Allocate an accumulator only for a multi-chunk body.
            body = bytearray(first)
            first = None
        if len(body) + len(chunk) > limit:
            raise HTTPError(413, "Request body too large")
        body.extend(chunk)
    return bytes(body) if body is not None else (first or b"")
