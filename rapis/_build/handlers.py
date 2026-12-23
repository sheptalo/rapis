"""Compile handlers with their argument binding, serializer and middleware."""

import functools
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, get_type_hints

from rapis._build.binding import build_binding
from rapis.exceptions import HTTPError
from rapis.serializer import empty_status, json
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
    SerializerCallable,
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
) -> CompiledHandler:
    func = spec.func
    name = getattr(func, "__qualname__", repr(func))
    hints = get_type_hints(func)
    params = [
        Param(n, hints.get(n, str), p.default)
        for n, p in inspect.signature(func).parameters.items()
    ]
    parsers: list[Parser] = getattr(
        func, PARSER_LITERAL, [default_parser] if default_parser else []
    )
    bind, used = build_binding(name, params, path, inner, parsers)

    serializer = getattr(func, SERIALIZER_LITERAL, default_serializer) or json
    return_type = hints.get("return", inspect.Parameter.empty)
    needs_body, body_limit = _body_options(used)
    # Bounded reads must stop at the limit even for empty responses.
    specialize = serializer is json and body_limit is None
    if specialize and return_type is Response:
        call = _response_pipeline(func, bind, needs_body)
    elif specialize and return_type is type(None):
        call = _empty_pipeline(
            func, bind, needs_body, empty_status(spec.status)
        )
    else:
        render = serializer.build(return_type, spec.status)
        call = _pipeline(func, bind, needs_body, render, body_limit)
    for mw in reversed(inner):
        call = functools.partial(mw, call)
    return CompiledHandler(call, name)


def _body_options(parsers: list[Parser]) -> tuple[bool, int | None]:
    body_parsers = [pr for pr in parsers if pr.needs_body]
    limits = (getattr(pr, "max_body_size", None) for pr in body_parsers)
    return bool(body_parsers), min(
        (limit for limit in limits if limit is not None), default=None
    )


def _response_pipeline(
    func: Callable[..., Awaitable[Response]],
    bind: ParserCallable | None,
    needs_body: bool,
) -> Handler:
    if bind is None:

        async def plain(_req: Request) -> Response:
            return await func()

        return plain

    if needs_body:

        async def with_body(req: Request) -> Response:
            req.body = await req.proto()
            return await func(**bind(req))

        return with_body

    async def run(req: Request) -> Response:
        return await func(**bind(req))

    return run


def _empty_pipeline(
    func: Callable[..., Awaitable[Any]],
    bind: ParserCallable | None,
    needs_body: bool,
    status: int,
) -> Handler:
    if bind is None:

        async def plain(_req: Request) -> Response:
            await func()
            return Response(status)

        return plain

    if needs_body:

        async def with_body(req: Request) -> Response:
            req.body = await req.proto()
            await func(**bind(req))
            return Response(status)

        return with_body

    async def run(req: Request) -> Response:
        await func(**bind(req))
        return Response(status)

    return run


def _pipeline(
    func: Callable[..., Awaitable[Any]],
    bind: ParserCallable | None,
    needs_body: bool,
    render: SerializerCallable,
    body_limit: int | None,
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
