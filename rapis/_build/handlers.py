"""Compile handlers with their argument binding, serializer and middleware."""

import functools
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from io import SEEK_END, BytesIO
from typing import Any, Literal, get_type_hints

import msgspec

from rapis._annotations import strip_annotated
from rapis._build.binding import Binders, build_binding, builtin_source
from rapis.exceptions import HTTPError
from rapis.serializer import _identity, empty_status, json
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

_FieldType = type(msgspec.field())

# A target is unpacked in the RSGI entry point. None means no arguments,
# True passes the request directly, and a binder builds keyword arguments.
type Target = tuple[
    Callable[..., Awaitable[Any]],
    SerializerCallable | None,
    ParserCallable | Literal[True] | None,
]


@dataclass(slots=True)
class CompiledHandler:
    call: Target
    name: str


def compile_handler(
    spec: HandlerSpec,
    path: str,
    inner: tuple[Middleware, ...],
    default_parser: Parser | None,
    default_serializer: Serializer | None,
    binders: Binders,
    max_body_size: int | None,
) -> CompiledHandler:
    func = spec.func
    name = getattr(func, "__qualname__", None) or repr(func)
    hints = get_type_hints(func, include_extras=True)
    params = [
        Param(n, hints.get(n, str), p.default)
        for n, p in inspect.signature(func).parameters.items()
    ]
    parsers: list[Parser] = getattr(
        func, PARSER_LITERAL, [default_parser] if default_parser else []
    )
    bind, used = build_binding(name, params, path, inner, parsers, binders)

    serializer = getattr(func, SERIALIZER_LITERAL, default_serializer) or json
    return_type = strip_annotated(hints.get("return", inspect.Parameter.empty))
    # Custom serializers can configure the parser while building.
    render = serializer.build(return_type, spec.status)
    needs_body, body_limit = _body_options(used, max_body_size)
    # Keep user-supplied synchronous callbacks inside a coroutine so that
    # StopIteration has the same exception mapping with or without middleware.
    if (
        not inner
        and not needs_body
        and serializer is json
        and all(builtin_source(parser) is not None for parser in used)
        and all(type(p.default) is not _FieldType for p in params)
        and inspect.iscoroutinefunction(func)
    ):
        direct = _takes_request(func, params)
        output = None if render is _identity else render
        return CompiledHandler((func, output, True if direct else bind), name)

    # Bounded reads must stop at the limit even for empty responses.
    specialize = serializer is json and body_limit is None
    if inner and _takes_request(func, params):
        call = _request_pipeline(func, render)
    elif specialize and render is _identity:
        call = _response_pipeline(func, bind, needs_body)
    elif specialize and return_type is type(None):
        call = _empty_pipeline(
            func, bind, needs_body, empty_status(spec.status)
        )
    else:
        call = _pipeline(func, bind, needs_body, render, body_limit)
    for mw in reversed(inner):
        call = functools.partial(mw, call)
    return CompiledHandler((call, None, True), name)


def _takes_request(func: Callable[..., Any], params: list[Param]) -> bool:
    # Wrappers can advertise the wrapped signature but accept only kwargs.
    if len(params) != 1 or strip_annotated(params[0].type) is not Request:
        return False
    if not inspect.isfunction(func) or hasattr(func, "__wrapped__"):
        return False
    code = func.__code__
    return (
        code.co_argcount == 1
        and not code.co_posonlyargcount
        and code.co_varnames[0] == params[0].name
    )


def _body_options(
    parsers: list[Parser], limit: int | None
) -> tuple[bool, int | None]:
    needs_body = False
    for parser in parsers:
        if parser.needs_body:
            needs_body = True
            size = getattr(parser, "max_body_size", None)
            if size is not None and (limit is None or size < limit):
                limit = size
    return needs_body, limit if needs_body else None


def _request_pipeline(
    func: Callable[..., Awaitable[Any]], render: SerializerCallable
) -> Handler:
    async def run(req: Request) -> Response:
        return render(await func(req))

    return run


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
        return _bounded_pipeline(func, bind, render, body_limit)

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


def _bounded_pipeline(
    func: Callable[..., Awaitable[Any]],
    bind: ParserCallable,
    render: SerializerCallable,
    body_limit: int,
) -> Handler:
    async def run(req: Request) -> Response:
        remaining = body_limit
        first = b""
        body = None
        async for chunk in req.proto:
            remaining -= len(chunk)
            if remaining < 0:
                raise HTTPError(413, "Request body too large")
            if body is None:
                if not first:
                    first = chunk if type(chunk) is bytes else bytes(chunk)
                    del chunk
                    continue
                if not chunk:
                    continue
                # Only allocate a buffer for multiple non-empty chunks.
                body = BytesIO(first)
                body.seek(0, SEEK_END)
                first = b""
            body.write(chunk)
            del chunk
        req.body = first if body is None else body.getvalue()
        del first, body
        result = await func(**bind(req))
        return render(result)

    return run
