import asyncio
from asyncio import AbstractEventLoop
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import msgspec

from rapis._build import build_dispatch
from rapis._dispatch import Entry as Entry
from rapis._dispatch import ErrorMapper as ErrorMapper
from rapis._dispatch import build_entry
from rapis.exceptions import HTTPError
from rapis.responses import (
    decode_error,
    http_error,
    validation_error,
)
from rapis.router import Router
from rapis.types import (
    _DEFAULT_MAX_BODY_SIZE,
    ExceptionHandler,
    HttpProtocol,
    Scope,
)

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
    return HTTP 413 before parsing. The cap also applies to
    `await request.read()`. Routes without a body parser do not read
    automatically; direct reads from `request.proto` bypass the cap
    and body cache.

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
        max_body_size: int | None = _DEFAULT_MAX_BODY_SIZE,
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
        self._entry = build_entry(
            static,
            resolve,
            self.router.outer_middlewares,
            self.exception_handlers,
            self._max_body_size,
        )

    async def _build_and_handle(self, scope: Any, proto: Any) -> None:
        self.build()
        await self._entry(scope, proto)
