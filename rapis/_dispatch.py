"""Run compiled HTTP routes, middleware and response sending."""

import functools
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from weakref import WeakKeyDictionary

from rapis import types
from rapis._build import Resolver, Static
from rapis._send import prepare_file, send_bodyless, send_stream
from rapis.middleware.cors import CORSMiddleware
from rapis.parser import _ScalarFields
from rapis.responses import (
    FileResponse,
    StreamingResponse,
    internal_server_error,
)
from rapis.types import (
    _DEFAULT_MAX_BODY_SIZE,
    ExceptionHandler,
    Handler,
    HttpProtocol,
    Middleware,
    Request,
    Response,
    Scope,
)

logger = logging.getLogger("rapis")
_BODYLESS = frozenset(range(100, 200)) | {204, 205, 304}

type ErrorMapper = Callable[[Exception, Request], Response | None]
type Entry = Callable[[Scope, HttpProtocol], Awaitable[None]]
type RequestFactory = Callable[..., Request]


def build_entry(
    static: Static,
    resolve: Resolver,
    outer_middlewares: Sequence[Middleware],
    handlers: dict[type, ExceptionHandler[Any]],
    max_body_size: int | None,
) -> Entry:
    """Select the RSGI entry point once, when the application builds."""
    map_error = _error_mapper(handlers)
    make_request = (
        Request
        if max_body_size == _DEFAULT_MAX_BODY_SIZE
        else functools.partial(Request, _body_limit=max_body_size)
    )
    if not outer_middlewares:
        return _entry_direct(static, resolve, map_error, make_request)
    call = _serve(static, resolve, map_error)
    for mw in reversed(outer_middlewares):
        call = functools.partial(mw, call)
    cors = next(
        (mw for mw in outer_middlewares if isinstance(mw, CORSMiddleware)),
        None,
    )
    return _entry_chain(call, map_error, make_request, cors)


def _entry_direct(  # noqa: C901 - keep the request fast path inline
    static: Static,
    resolve: Resolver,
    map_error: ErrorMapper,
    make_request: RequestFactory,
) -> Entry:
    """Run a route without allocating Request unless the route needs it."""

    async def entry(scope: Scope, proto: HttpProtocol) -> None:  # noqa: C901
        req = query = None
        try:
            path = scope.path
            if static and (table := static.get(path)) is not None:
                func, render, bind = table.get(scope.method) or table["*"]
            else:
                req = make_request(scope, proto)
                func, render, bind = resolve(req, path)
            del path
            if bind is None:
                response = await func()
            elif bind is True:
                req = req if req is not None else make_request(scope, proto)
                response = await func(req)
            elif req is None and type(bind) is _ScalarFields:
                # Only a failed query-only request needs a Request object.
                qs = scope.query_string
                query = types.parse_query(qs) if qs else {}
                del qs
                # Every native plan has at least one field. An empty
                # result therefore always needs full validation.
                response = await func(
                    **(bind.parse(query, bind.fields) or bind.validate(query))
                )
            else:
                req = req if req is not None else make_request(scope, proto)
                response = await func(**bind(req))
            if render is not None:
                response = render(response)
        except Exception as exc:  # noqa: BLE001 - RSGI exception boundary
            if req is None:
                req = make_request(scope, proto, _query=query)
            response = _handle_error(exc, req, map_error)
        if type(response) is Response:
            status = response.status
            headers = response.headers
            body = response.body
            if (body or headers) and status in _BODYLESS:
                send_bodyless(proto, response)
                return
            proto.response_bytes(status, headers, body)
        else:
            await _send_extended(
                scope, proto, response, req, map_error, make_request
            )

    return entry


def _entry_chain(
    call: Handler,
    map_error: ErrorMapper,
    make_request: RequestFactory,
    cors: CORSMiddleware | None,
) -> Entry:
    """Give outer middleware a Request before route lookup."""

    async def entry(scope: Scope, proto: HttpProtocol) -> None:
        req = make_request(scope, proto)
        try:
            response = await call(req)
        except Exception as exc:  # noqa: BLE001 - RSGI exception boundary
            response = _handle_error(exc, req, map_error)
            if cors is not None:
                response = cors._decorate(response, req)  # noqa: SLF001
        if type(response) is Response:
            status = response.status
            headers = response.headers
            body = response.body
            if (body or headers) and status in _BODYLESS:
                send_bodyless(proto, response)
                return
            proto.response_bytes(status, headers, body)
        else:
            await _send_extended(
                scope, proto, response, req, map_error, make_request, cors
            )

    return entry


def _serve(
    static: Static, resolve: Resolver, map_error: ErrorMapper
) -> Handler:
    """Resolve and run the route inside the outer middleware chain."""

    async def serve(req: Request) -> Response:
        try:
            path = req.scope.path
            table = static.get(path)
            if table is not None:
                func, render, bind = table.get(req.scope.method) or table["*"]
            else:
                func, render, bind = resolve(req, path)
            # Granian decodes a fresh string. Release it before suspending.
            del path
            if bind is True:
                value = await func(req)
            elif bind is None:
                value = await func()
            else:
                value = await func(**bind(req))
            result: Response = value if render is None else render(value)
            return result
        except Exception as exc:
            response = map_error(exc, req)
            if response is None:
                raise
            return response

    return serve


async def _send_extended(  # noqa: C901 - distinct response transport paths
    scope: Scope,
    proto: HttpProtocol,
    response: Response,
    req: Request | None,
    map_error: ErrorMapper,
    make_request: RequestFactory,
    cors: CORSMiddleware | None = None,
) -> None:
    if isinstance(response, FileResponse):
        try:
            transfer = await prepare_file(scope, response)
        except Exception as exc:  # noqa: BLE001 - before response starts
            req = req if req is not None else make_request(scope, proto)
            response = _handle_error(exc, req, map_error)
            if cors is not None:
                response = cors._decorate(response, req)  # noqa: SLF001
        else:
            transfer.send(proto)
            return
    # An exception handler may replace a missing file with another file or
    # a stream. Do not map a second preparation/send failure recursively.
    if isinstance(response, FileResponse):
        try:
            transfer = await prepare_file(scope, response)
        except Exception:  # noqa: BLE001 - prevent recursive file errors
            response = _unhandled()
            if cors is not None and req is not None:
                response = cors._decorate(response, req)  # noqa: SLF001
            proto.response_bytes(
                response.status, response.headers, response.body
            )
        else:
            transfer.send(proto)
    elif isinstance(response, StreamingResponse):
        await send_stream(scope, proto, response)
    elif response.status in _BODYLESS:
        send_bodyless(proto, response)
    else:
        proto.response_bytes(response.status, response.headers, response.body)


def _error_mapper(
    handlers: dict[type, ExceptionHandler[Any]],
) -> ErrorMapper:
    # Keep the first match until the next build without retaining every
    # temporary exception class raised during the worker's lifetime.
    cache: WeakKeyDictionary[
        type, tuple[tuple[type, ...], ExceptionHandler[Any] | None]
    ] = WeakKeyDictionary()

    def map_error(exc: Exception, req: Request) -> Response | None:
        cls = type(exc)
        # The MRO can change at runtime. Storing the class itself in the
        # value would keep the weak key alive.
        mro = cls.__mro__
        bases = mro[1:]
        cached = cache.get(cls)
        if cached is not None and cached[0] == bases:
            handler = cached[1]
        else:
            handler = next((handlers[k] for k in mro if k in handlers), None)
            cache[cls] = bases, handler
        return None if handler is None else handler(exc, req)

    return map_error


def _handle_error(
    exc: Exception, req: Request, map_error: ErrorMapper
) -> Response:
    try:
        response = map_error(exc, req)
        if response is not None:
            return response
    except Exception:  # noqa: BLE001 - report the mapping failure
        return _unhandled()
    return _unhandled()


def _unhandled() -> Response:
    logger.exception("unhandled error")
    return internal_server_error()
