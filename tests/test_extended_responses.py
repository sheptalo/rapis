import asyncio
from collections.abc import AsyncIterator
from contextvars import ContextVar
from pathlib import Path

import pytest

from rapis import (
    App,
    CORSMiddleware,
    FileResponse,
    GZipMiddleware,
    Handler,
    HTTPError,
    Request,
    Response,
    Router,
    StreamingResponse,
)
from rapis.testing import HTTPHeaders, TestClient, _Protocol, _Scope
from rapis.types import Headers


@pytest.mark.parametrize(
    ("header", "status", "data", "content_range"),
    [
        ("bytes=0-0", 206, b"a", "bytes 0-0/10"),
        ("bytes=2-5", 206, b"cdef", "bytes 2-5/10"),
        ("bytes=8-99", 206, b"ij", "bytes 8-9/10"),
        ("bytes=8-", 206, b"ij", "bytes 8-9/10"),
        ("bytes=-3", 206, b"hij", "bytes 7-9/10"),
        ("bytes=-999", 206, b"abcdefghij", "bytes 0-9/10"),
        ("bytes=10-", 416, b"", "bytes */10"),
        ("bytes=999-1000", 416, b"", "bytes */10"),
        ("bytes=-0", 416, b"", "bytes */10"),
        ("bytes=" + "9" * 5000 + "-", 416, b"", "bytes */10"),
        ("bytes=-" + "9" * 5000, 206, b"abcdefghij", "bytes 0-9/10"),
        ("bytes=5-2", 200, b"abcdefghij", None),
        ("bytes=1-2,5-6", 200, b"abcdefghij", None),
        ("items=1-3", 200, b"abcdefghij", None),
        ("bytes=abc", 200, b"abcdefghij", None),
        ("bytes=-", 200, b"abcdefghij", None),
    ],
)
def test_file_ranges(
    tmp_path: Path,
    header: str,
    status: int,
    data: bytes,
    content_range: str | None,
) -> None:
    path = tmp_path / "data.txt"
    path.write_bytes(b"abcdefghij")
    router = Router()

    @router.get("/")
    async def handler() -> FileResponse:
        return FileResponse(path=path)

    with TestClient(App(router)) as client:
        response = client.get("/", headers={"Range": header})
    assert (response.status_code, response.content) == (status, data)
    assert response.headers["content-length"] == str(len(data))
    assert response.headers.get("content-range") == content_range
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-type"] == "text/plain"


def test_file_middleware_and_head(tmp_path: Path) -> None:
    path = tmp_path / "file.bin"
    path.write_bytes(b"x" * 100)
    router = Router()
    router.outer_middlewares.append(CORSMiddleware())
    router.middlewares.append(GZipMiddleware(minimum_size=1))
    headers = [("x-test", "1"), ("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")]

    @router.route("/", methods=("GET", "HEAD"))
    async def handler() -> Response:
        return FileResponse(path=path, filename="猫.txt", headers=headers)

    with TestClient(App(router)) as client:
        result = client.get(
            "/",
            headers={
                "Origin": "https://example.test",
                "Accept-Encoding": "gzip",
            },
        )
        assert result.content == b"x" * 100
        assert result.headers["access-control-allow-origin"] == "*"
        assert result.headers.get("content-encoding") is None
        assert result.headers.get_all("set-cookie") == ["a=1", "b=2"]
        assert result.headers["content-disposition"] == (
            "attachment; filename*=UTF-8''%E7%8C%AB.txt"
        )
        result = client.head("/", headers={"Range": "bytes=0-1"})
        assert (result.status_code, result.content) == (200, b"")
        assert result.headers["content-length"] == "100"
    assert headers == [
        ("x-test", "1"),
        ("Set-Cookie", "a=1"),
        ("Set-Cookie", "b=2"),
    ]


def test_empty_file_and_if_range(tmp_path: Path) -> None:
    path = tmp_path / "data"
    path.write_bytes(b"1234")
    router = Router()

    @router.get("/")
    async def handler() -> FileResponse:
        return FileResponse(path=path, headers=[("etag", '"version"')])

    with TestClient(App(router)) as client:
        result = client.get(
            "/", headers={"Range": "bytes=1-2", "If-Range": '"version"'}
        )
        assert (result.status_code, result.content) == (206, b"23")
        for value in ('"old"', 'W/"version"', "Fri, 25 Dec 2026 00:00:00 GMT"):
            result = client.get(
                "/", headers={"Range": "bytes=1-2", "If-Range": value}
            )
            assert (result.status_code, result.content) == (200, b"1234")
        result = client.get(
            "/", headers=[("Range", "bytes=0-0"), ("Range", "bytes=2-2")]
        )
        assert (result.status_code, result.content) == (200, b"1234")
        path.write_bytes(b"")
        assert client.get("/").status_code == 200
        assert (
            client.get("/", headers={"Range": "bytes=0-"}).status_code == 416
        )


def test_file_preparation_uses_exception_handler(tmp_path: Path) -> None:
    router = Router()

    @router.get("/{name}")
    async def handler(name: str) -> FileResponse:
        return FileResponse(path=tmp_path / name)

    def error(exc: HTTPError, req: Request) -> Response:
        return Response(
            exc.status,
            headers=[("x-name", req.path_params["name"])],
            body=b"no",
        )

    with TestClient(
        App(router, exception_handlers={HTTPError: error})
    ) as client:
        result = client.get("/missing")
        assert (result.status_code, result.content) == (404, b"no")
        assert result.headers["x-name"] == "missing"
        (tmp_path / "dir").mkdir()
        assert client.get("/dir").status_code == 404


@pytest.mark.parametrize("outer", [False, True])
@pytest.mark.parametrize("replacement", ["file", "stream"])
def test_file_preparation_error_can_render_extended_response(
    tmp_path: Path, outer: bool, replacement: str
) -> None:
    fallback = tmp_path / "fallback.txt"
    fallback.write_bytes(b"not found")
    router = Router()

    async def passthrough(handler: Handler, request: Request) -> Response:
        return await handler(request)

    if outer:
        router.outer_middlewares.append(passthrough)

    @router.get("/{name}")
    async def handler(name: str) -> FileResponse:
        return FileResponse(path=tmp_path / name)

    async def chunks() -> AsyncIterator[bytes]:
        yield b"not found"

    def error(exc: HTTPError, req: Request) -> Response:
        assert req.path_params["name"] == "missing"
        headers = [("x-error", "yes")]
        if replacement == "file":
            return FileResponse(
                path=fallback, status=exc.status, headers=headers
            )
        return StreamingResponse(
            stream=chunks(), status=exc.status, headers=headers
        )

    with TestClient(
        App(router, exception_handlers={HTTPError: error})
    ) as client:
        response = client.get("/missing")
    assert (response.status_code, response.content) == (404, b"not found")
    assert response.headers["x-error"] == "yes"


@pytest.mark.parametrize("outer", [False, True])
def test_stream_with_middleware_and_head(outer: bool) -> None:
    router = Router()
    seen: list[str] = []

    async def middleware(handler: Handler, request: Request) -> Response:
        response = await handler(request)
        response.headers.append(("x-middleware", "yes"))
        return response

    (router.outer_middlewares if outer else router.middlewares).append(
        middleware
    )
    router.middlewares.append(GZipMiddleware(minimum_size=1))

    async def chunks() -> AsyncIterator[bytes | str]:
        try:
            seen.append("start")
            yield b"one"
            yield ""
            yield b""
            yield "猫"
        finally:
            seen.append("closed")

    @router.route("/", methods=("GET", "HEAD"))
    async def handler() -> StreamingResponse:
        return StreamingResponse(stream=chunks(), media_type="text/plain")

    with TestClient(App(router)) as client:
        response = client.head("/")
        assert (response.status_code, response.content) == (200, b"")
        assert seen == []
        response = client.get("/", headers={"Accept-Encoding": "gzip"})
        assert response.content == "one猫".encode()
        assert response.headers["content-type"] == "text/plain"
        assert response.headers["x-middleware"] == "yes"
        assert response.headers.get("content-encoding") is None
        assert seen == ["start", "closed"]


class _BlockedTransport:
    def __init__(self) -> None:
        self.writing = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def send_bytes(self, _data: bytes) -> None:
        self.writing.set()
        try:
            await self.release.wait()
        finally:
            self.cancelled.set()

    async def send_str(self, data: str) -> None:
        await self.send_bytes(data.encode())


class _DisconnectProtocol(_Protocol):
    def __init__(self) -> None:
        super().__init__(())
        self.transport = _BlockedTransport()
        self.disconnected = asyncio.Event()
        self.watcher_closed = asyncio.Event()

    async def client_disconnect(self) -> None:
        try:
            await self.disconnected.wait()
        finally:
            self.watcher_closed.set()

    def response_stream(
        self, status: int, headers: Headers
    ) -> _BlockedTransport:
        self.response_bytes(status, headers, b"")
        return self.transport


@pytest.mark.parametrize("cancel_request", [False, True])
def test_stream_waits_for_transport_and_closes_on_disconnect(
    cancel_request: bool,
) -> None:
    async def run() -> None:
        router = Router()
        seen: list[str] = []
        context = ContextVar("stream_context", default="outside")

        async def chunks() -> AsyncIterator[bytes]:
            owner = asyncio.current_task()
            token = context.set("inside")
            try:
                seen.append("first")
                yield b"one"
                seen.append("second")
                yield b"two"
            finally:
                assert asyncio.current_task() is owner
                context.reset(token)
                assert context.get() == "outside"
                seen.append("closed")

        @router.get("/")
        async def handler() -> StreamingResponse:
            return StreamingResponse(stream=chunks())

        proto = _DisconnectProtocol()
        app = App(router)
        scope = _Scope("GET", "/", "", HTTPHeaders())
        task = asyncio.create_task(app.__rsgi__(scope, proto))
        await asyncio.wait_for(proto.transport.writing.wait(), 1)
        assert seen == ["first"]
        if cancel_request:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        else:
            proto.disconnected.set()
            await asyncio.wait_for(task, 1)
        assert seen == ["first", "closed"]
        assert proto.transport.cancelled.is_set()
        assert proto.watcher_closed.is_set()
        assert context.get() == "outside"
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(run())


class _CloseTrackingIterator:
    def __init__(self) -> None:
        self.reads = 0
        self.closes = 0
        self.owner: asyncio.Task | None = None
        self.closing = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.closed = asyncio.Event()

    def __aiter__(self) -> "_CloseTrackingIterator":
        return self

    async def __anext__(self) -> bytes:
        self.owner = asyncio.current_task()
        self.reads += 1
        if self.reads > 1:
            raise StopAsyncIteration
        return b"one"

    async def aclose(self) -> None:
        self.closes += 1
        if self.owner is not None:
            assert asyncio.current_task() is self.owner
        self.closing.set()
        await self.release.wait()
        self.closed.set()


@pytest.mark.parametrize(("method", "status"), [("HEAD", 200), ("GET", 204)])
def test_stream_without_body_closes_unstarted_iterator(
    method: str, status: int
) -> None:
    async def run() -> None:
        router = Router()
        iterator = _CloseTrackingIterator()

        @router.route("/", methods=("GET", "HEAD"))
        async def handler() -> StreamingResponse:
            return StreamingResponse(stream=iterator, status=status)

        proto = _DisconnectProtocol()
        await App(router).__rsgi__(
            _Scope(method, "/", "", HTTPHeaders()), proto
        )
        assert iterator.reads == 0
        assert iterator.closes == 1
        assert iterator.closed.is_set()
        assert not proto.transport.writing.is_set()

    asyncio.run(run())


@pytest.mark.parametrize("fail_start", [False, True])
def test_stream_iterable_acquisition_and_close_share_context(
    fail_start: bool,
) -> None:
    context = ContextVar("stream_context", default="outside")
    seen: list[str] = []

    class Iterable:
        def __aiter__(self) -> AsyncIterator[bytes]:
            owner = asyncio.current_task()
            token = context.set("inside")

            class Iterator(_CloseTrackingIterator):
                async def __anext__(self) -> bytes:
                    assert asyncio.current_task() is owner
                    assert context.get() == "inside"
                    return await super().__anext__()

                async def aclose(self) -> None:
                    assert asyncio.current_task() is owner
                    context.reset(token)
                    await super().aclose()
                    seen.append("closed")

            return Iterator()

    class StartFailingProtocol(_DisconnectProtocol):
        def response_stream(
            self, status: int, headers: Headers
        ) -> _BlockedTransport:
            if fail_start:
                raise RuntimeError("start failed")
            return super().response_stream(status, headers)

    async def run() -> None:
        router = Router()

        @router.get("/")
        async def handler() -> StreamingResponse:
            return StreamingResponse(stream=Iterable())

        proto = StartFailingProtocol()
        proto.transport.release.set()
        app = App(router)
        scope = _Scope("GET", "/", "", HTTPHeaders())
        if fail_start:
            with pytest.raises(RuntimeError, match="start failed"):
                await app.__rsgi__(scope, proto)
        else:
            await app.__rsgi__(scope, proto)
        assert seen == ["closed"]
        assert context.get() == "outside"
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(run())


def test_stream_cancelled_before_writer_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def cancel_before_schedule(
        *_args: object, **_kwargs: object
    ) -> None:
        raise asyncio.CancelledError

    async def run() -> None:
        router = Router()
        iterator = _CloseTrackingIterator()

        @router.get("/")
        async def handler() -> StreamingResponse:
            return StreamingResponse(stream=iterator)

        proto = _DisconnectProtocol()
        monkeypatch.setattr(asyncio, "wait", cancel_before_schedule)
        with pytest.raises(asyncio.CancelledError):
            await App(router).__rsgi__(
                _Scope("GET", "/", "", HTTPHeaders()), proto
            )
        assert iterator.reads == 0
        assert iterator.closes == 1
        assert iterator.closed.is_set()
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(run())


@pytest.mark.parametrize("cancel_request", [False, True])
def test_stream_close_already_started_can_finish(
    cancel_request: bool,
) -> None:
    async def run() -> None:
        router = Router()
        iterator = _CloseTrackingIterator()
        iterator.release.clear()

        @router.get("/")
        async def handler() -> StreamingResponse:
            return StreamingResponse(stream=iterator)

        proto = _DisconnectProtocol()
        proto.transport.release.set()
        task = asyncio.create_task(
            App(router).__rsgi__(_Scope("GET", "/", "", HTTPHeaders()), proto)
        )
        await asyncio.wait_for(iterator.closing.wait(), 1)
        if cancel_request:
            task.cancel()
        else:
            proto.disconnected.set()
        await asyncio.wait_for(proto.watcher_closed.wait(), 1)
        iterator.release.set()
        if cancel_request:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        else:
            await asyncio.wait_for(task, 1)
        assert iterator.reads == 2
        assert iterator.closes == 1
        assert iterator.closed.is_set()
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(run())


def test_transport_error_closes_generator_in_writer_context() -> None:
    class FailingTransport(_BlockedTransport):
        async def send_bytes(self, _data: bytes) -> None:
            raise RuntimeError("transport failed")

    async def run() -> None:
        router = Router()
        context = ContextVar("stream_context", default="outside")
        seen: list[str] = []

        async def chunks() -> AsyncIterator[bytes]:
            owner = asyncio.current_task()
            token = context.set("inside")
            try:
                yield b"one"
            finally:
                assert asyncio.current_task() is owner
                context.reset(token)
                seen.append("closed")

        @router.get("/")
        async def handler() -> StreamingResponse:
            return StreamingResponse(stream=chunks())

        proto = _DisconnectProtocol()
        proto.transport = FailingTransport()
        with pytest.raises(RuntimeError, match="transport failed"):
            await App(router).__rsgi__(
                _Scope("GET", "/", "", HTTPHeaders()), proto
            )
        assert seen == ["closed"]
        assert context.get() == "outside"
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(run())


def test_stream_close_error_is_not_swallowed_on_disconnect() -> None:
    class FailingIterator(_CloseTrackingIterator):
        async def aclose(self) -> None:
            await super().aclose()
            raise ValueError("close failed")

    async def run() -> None:
        router = Router()
        iterator = FailingIterator()

        @router.get("/")
        async def handler() -> StreamingResponse:
            return StreamingResponse(stream=iterator)

        proto = _DisconnectProtocol()
        task = asyncio.create_task(
            App(router).__rsgi__(_Scope("GET", "/", "", HTTPHeaders()), proto)
        )
        await asyncio.wait_for(proto.transport.writing.wait(), 1)
        proto.disconnected.set()
        with pytest.raises(ValueError, match="close failed"):
            await asyncio.wait_for(task, 1)
        assert iterator.closes == 1
        assert proto.watcher_closed.is_set()
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(run())


def test_stream_error_closes_generator_without_second_response() -> None:
    router = Router()
    seen = []

    async def chunks() -> AsyncIterator[bytes]:
        try:
            yield b"one"
            raise RuntimeError("stream failed")
        finally:
            seen.append("closed")

    @router.get("/")
    async def handler() -> StreamingResponse:
        return StreamingResponse(stream=chunks())

    with (
        TestClient(App(router)) as client,
        pytest.raises(RuntimeError, match="stream failed"),
    ):
        client.get("/")
    assert seen == ["closed"]


def test_empty_status_does_not_consume_stream() -> None:
    router = Router()

    async def chunks() -> AsyncIterator[bytes]:
        pytest.fail("body was consumed")
        yield b"unreachable"

    @router.get("/")
    async def handler() -> StreamingResponse:
        return StreamingResponse(stream=chunks(), status=204)

    with TestClient(App(router)) as client:
        response = client.get("/")
    assert (response.status_code, response.content) == (204, b"")
    assert response.headers.get("content-length") is None


def test_response_union_and_unannotated_stream(tmp_path: Path) -> None:
    path = tmp_path / "test.bin"
    path.write_bytes(b"file")
    router = Router()

    async def chunks() -> AsyncIterator[bytes]:
        yield b"stream"

    @router.get("/{kind}")
    async def handler(kind: str) -> FileResponse | StreamingResponse | dict:
        if kind == "file":
            return FileResponse(path=path)
        if kind == "stream":
            return StreamingResponse(stream=chunks())
        return {"ok": True}

    @router.get("/unannotated")
    async def unannotated():  # noqa: ANN202 - exercise missing return annotation
        return StreamingResponse(stream=chunks())

    with TestClient(App(router)) as client:
        assert client.get("/file").content == b"file"
        assert client.get("/stream").content == b"stream"
        assert client.get("/json").json() == {"ok": True}
        assert client.get("/unannotated").content == b"stream"
