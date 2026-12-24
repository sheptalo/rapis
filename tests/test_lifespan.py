import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

import pytest

from rapis import App, BuildError, Router


def test_lifespan_uses_one_task_and_context_for_startup_and_shutdown() -> None:
    events: list[str] = []
    marker: ContextVar[str] = ContextVar("marker", default="unset")
    loop = asyncio.new_event_loop()

    @asynccontextmanager
    async def lifespan(app: App) -> AsyncIterator[None]:
        assert app is application
        task = asyncio.current_task()
        await asyncio.sleep(0)
        token = marker.set("active")
        events.append("startup")
        try:
            yield
        finally:
            assert asyncio.current_task() is task
            marker.reset(token)
            await asyncio.sleep(0)
            events.append("shutdown")

    application = App(Router(), lifespan=lifespan)
    try:
        application.build()
        assert not events
        application.__rsgi_init__(loop)
        assert events == ["startup"]
        with pytest.raises(RuntimeError, match="already active"):
            application.__rsgi_init__(loop)
        application.__rsgi_del__(loop)
        assert events == ["startup", "shutdown"]
        application.__rsgi_del__(loop)
        assert events == ["startup", "shutdown"]
        application.__rsgi_init__(loop)
        application.__rsgi_del__(loop)
        assert events == ["startup", "shutdown"] * 2
        assert not asyncio.all_tasks(loop)
    finally:
        loop.close()


def test_lifespan_startup_failure_propagates() -> None:
    loop = asyncio.new_event_loop()
    count = 0

    @asynccontextmanager
    async def lifespan(_app: App) -> AsyncIterator[None]:
        nonlocal count
        count += 1
        await asyncio.sleep(0)
        if count == 1:
            raise ValueError("startup failed")
        yield

    app = App(Router(), lifespan=lifespan)
    try:
        with pytest.raises(ValueError, match="startup failed"):
            app.__rsgi_init__(loop)
        assert not asyncio.all_tasks(loop)
        app.__rsgi_del__(loop)
        app.__rsgi_init__(loop)
        app.__rsgi_del__(loop)
        assert count == 2
        assert not asyncio.all_tasks(loop)
    finally:
        loop.close()


def test_lifespan_shutdown_failure_propagates() -> None:
    loop = asyncio.new_event_loop()

    @asynccontextmanager
    async def lifespan(_app: App) -> AsyncIterator[None]:
        yield
        raise ValueError("shutdown failed")

    app = App(Router(), lifespan=lifespan)
    try:
        app.__rsgi_init__(loop)
        with pytest.raises(ValueError, match="shutdown failed"):
            app.__rsgi_del__(loop)
        app.__rsgi_del__(loop)
        assert not asyncio.all_tasks(loop)
    finally:
        loop.close()


def test_lifespan_rejects_running_loop() -> None:
    @asynccontextmanager
    async def lifespan(_app: App) -> AsyncIterator[None]:
        yield

    app = App(Router(), lifespan=lifespan)

    async def check() -> None:
        with pytest.raises(RuntimeError, match="non-running loop"):
            app.__rsgi_init__(asyncio.get_running_loop())

    asyncio.run(check())


def test_no_lifespan_can_use_running_loop() -> None:
    async def check() -> None:
        app = App(Router())
        loop = asyncio.get_running_loop()
        app.__rsgi_init__(loop)
        app.__rsgi_del__(loop)

    asyncio.run(check())


def test_failed_build_does_not_enter_lifespan() -> None:
    router = Router()
    entered = False

    @router.get("/")
    async def index(unbound: int) -> int:
        return unbound

    @asynccontextmanager
    async def lifespan(_app: App) -> AsyncIterator[None]:
        nonlocal entered
        entered = True
        yield

    app = App(router, lifespan=lifespan)
    loop = asyncio.new_event_loop()
    try:
        with pytest.raises(BuildError):
            app.__rsgi_init__(loop)
        assert not entered
        assert not asyncio.all_tasks(loop)
    finally:
        loop.close()


def test_lifespan_startup_cancellation_propagates() -> None:
    @asynccontextmanager
    async def lifespan(_app: App) -> AsyncIterator[None]:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        await asyncio.sleep(0)
        yield

    app = App(Router(), lifespan=lifespan)
    loop = asyncio.new_event_loop()
    try:
        with pytest.raises(asyncio.CancelledError):
            app.__rsgi_init__(loop)
        app.__rsgi_del__(loop)
        assert not asyncio.all_tasks(loop)
    finally:
        loop.close()
