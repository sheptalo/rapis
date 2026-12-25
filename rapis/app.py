import asyncio
import functools
import logging
from asyncio import AbstractEventLoop
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any
from weakref import WeakKeyDictionary

import msgspec

from rapis import types
from rapis._build import Resolver, Static, build_dispatch
from rapis._send import prepare_file, send_stream
from rapis.exceptions import HTTPError
from rapis.parser import _ScalarFields
from rapis.responses import (
    FileResponse,
    StreamingResponse,
    decode_error,
    http_error,
    validation_error,
)
from rapis.router import Router
from rapis.types import (
    ExceptionHandler,
    Handler,
    HttpProtocol,
    Request,
    Response,
    Scope,
)

logger = logging.getLogger("rapis")

type ErrorMapper = Callable[[Exception, Request], Response | None]
type Entry = Callable[[Scope, HttpProtocol], Awaitable[None]]
type Lifespan = Callable[[App], AbstractAsyncContextManager[None]]


class App:
    """Run an HTTP router tree as an RSGI application.

    Register routes and middleware, then expose `app = App(router)` to
    an RSGI server such as Granian. The server compiles the routes at
    startup; `build()` can also be called explicitly to validate the
    configuration. Optional `exception_handlers` map exception types
    to synchronous callables that accept the exception and the request
    and return a `Response`.

    Body parsers buffer up to `max_body_size` bytes (8 MiB by default).
    Set it to `None` to remove the application cap. If a body parser
    specifies a smaller cap, that still applies. Oversized bodies
    return HTTP 413 before parsing. This only governs reads performed
    by the framework: routes without a body parser do not read the
    body automatically, and direct reads from `request.proto` bypass it.

    Pass an async context manager factory as `lifespan` to initialise
    resources before accepting requests and release them at graceful
    shutdown. Granian invokes it once per process worker. The factory
    accepts this app; code before `yield` runs at startup and code after
    `yield` runs at shutdown. It is not invoked by `build()` or direct
    request calls. Share worker-local resources explicitly, for example
    through middleware and `request.state`; context variables set in
    lifespan do not automatically propagate to request tasks. Embedded
    and shared-app thread workers are not supported with lifespan.
    """

    def __init__(
        self,
        router: Router,
        exception_handlers: dict[type, ExceptionHandler[Any]] | None = None,
        *,
        lifespan: Lifespan | None = None,
        max_body_size: int | None = 8 * 1024 * 1024,
    ) -> None:
        if max_body_size is not None and (
            not isinstance(max_body_size, int)
            or isinstance(max_body_size, bool)
            or max_body_size < 1
        ):
            raise ValueError(
                "max_body_size must be a positive integer or None"
            )
        self.router = router
        self._max_body_size = max_body_size
        self.exception_handlers: dict[type, ExceptionHandler[Any]] = {
            HTTPError: http_error,
            msgspec.ValidationError: validation_error,
            msgspec.DecodeError: decode_error,
            **(exception_handlers or {}),
        }
        self._entry: Entry = self._build_and_handle
        self._lifespan = lifespan
        self._lifespan_run: tuple[asyncio.Task[None], asyncio.Event] | None = (
            None
        )

    def __rsgi_init__(self, loop: AbstractEventLoop) -> None:
        lifespan = self._lifespan
        if lifespan is None:
            self.build()
            return
        if loop.is_running():
            raise RuntimeError("Rapis lifespan requires a non-running loop")
        if self._lifespan_run is not None:
            raise RuntimeError("Rapis lifespan is already active on this app")
        self.build()
        started = asyncio.Event()
        stopping = asyncio.Event()

        async def run() -> None:
            async with lifespan(self):
                started.set()
                await stopping.wait()

        task = loop.create_task(run())
        # Wake startup even if the context fails before yielding.
        task.add_done_callback(lambda _: started.set())
        self._lifespan_run = task, stopping
        try:
            loop.run_until_complete(started.wait())
            if task.done():
                task.result()
        except BaseException:
            self._lifespan_run = None
            if not task.done():
                task.cancel()
                loop.run_until_complete(
                    asyncio.gather(task, return_exceptions=True)
                )
            raise

    def __rsgi_del__(self, loop: AbstractEventLoop) -> None:
        run = self._lifespan_run
        if run is None:
            return
        task, stopping = run
        if loop is not task.get_loop() or loop.is_running():
            raise RuntimeError("Rapis lifespan must stop on its worker loop")
        stopping.set()
        try:
            loop.run_until_complete(task)
        finally:
            self._lifespan_run = None

    def __rsgi__(self, scope: Scope, proto: HttpProtocol) -> Awaitable[None]:
        return self._entry(scope, proto)

    def build(self) -> None:
        static, resolve = build_dispatch(self.router, self._max_body_size)
        map_error = _error_mapper(self.exception_handlers)
        if self.router.outer_middlewares:
            call = _serve(static, resolve, map_error)
            for mw in reversed(self.router.outer_middlewares):
                call = functools.partial(mw, call)
            self._entry = _entry_chain(call, map_error)
        else:
            self._entry = _entry_direct(static, resolve, map_error)

    async def _build_and_handle(self, scope: Any, proto: Any) -> None:
        self.build()
        await self._entry(scope, proto)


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


def _serve(
    static: Static, resolve: Resolver, map_error: ErrorMapper
) -> Handler:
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


def _entry_direct(
    static: Static, resolve: Resolver, map_error: ErrorMapper
) -> Entry:
    async def entry(scope: Scope, proto: HttpProtocol) -> None:
        req = query = None
        try:
            path = scope.path
            if static and (table := static.get(path)) is not None:
                func, render, bind = table.get(scope.method) or table["*"]
            else:
                req = Request(scope, proto)
                func, render, bind = resolve(req, path)
            del path
            if bind is None:
                response = await func()
            elif bind is True:
                req = req if req is not None else Request(scope, proto)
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
                req = req if req is not None else Request(scope, proto)
                response = await func(**bind(req))
            if render is not None:
                response = render(response)
        except Exception as exc:  # noqa: BLE001 - RSGI exception boundary
            if req is None:
                req = Request(scope, proto, _query=query)
            response = _handle_error(exc, req, map_error)
        if type(response) is Response:
            proto.response_bytes(
                response.status, response.headers, response.body
            )
        else:
            await _send_extended(scope, proto, response, req, map_error)

    return entry


def _entry_chain(call: Handler, map_error: ErrorMapper) -> Entry:
    async def entry(scope: Scope, proto: HttpProtocol) -> None:
        req = Request(scope, proto)
        try:
            response = await call(req)
        except Exception as exc:  # noqa: BLE001 - RSGI exception boundary
            response = _handle_error(exc, req, map_error)
        if type(response) is Response:
            proto.response_bytes(
                response.status, response.headers, response.body
            )
        else:
            await _send_extended(scope, proto, response, req, map_error)

    return entry


async def _send_extended(
    scope: Scope,
    proto: HttpProtocol,
    response: Response,
    req: Request | None,
    map_error: ErrorMapper,
) -> None:
    if isinstance(response, FileResponse):
        try:
            transfer = await prepare_file(scope, response)
        except Exception as exc:  # noqa: BLE001 - before response starts
            req = req if req is not None else Request(scope, proto)
            response = _handle_error(exc, req, map_error)
        else:
            transfer.send(proto)
            return
    # Do not try to send a second response if the transport has started.
    if isinstance(response, FileResponse):
        (await prepare_file(scope, response)).send(proto)
    elif isinstance(response, StreamingResponse):
        await send_stream(scope, proto, response)
    else:
        proto.response_bytes(response.status, response.headers, response.body)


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
    return Response(500, [], b"Internal Server Error")
