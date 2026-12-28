"""Public body/cache and cookie contracts, including middleware ordering."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from http.cookies import SimpleCookie
from types import SimpleNamespace
from typing import Any

import pytest

from rapis import (
    App,
    BodyParser,
    FromCookie,
    Handler,
    HTTPError,
    Request,
    Response,
    Router,
)
from rapis.testing import TestClient


@pytest.mark.parametrize("layer", ["direct", "inner", "outer", "both"])
@pytest.mark.parametrize("path", ["/", "/{item}"])
@pytest.mark.parametrize("app_limit", [None, 32])
def test_read_is_cached_across_middleware_parser_and_handler(
    layer: str, path: str, app_limit: int | None
) -> None:
    router = Router()
    data = b'{"value":7}'
    seen: list[bytes] = []
    calls = []

    async def read(handler: Handler, request: Request) -> Response:
        value = await request.read()
        seen.append(value)
        assert request.body is value
        assert await request.read() is value
        return await handler(request)

    if layer in ("inner", "both"):
        router.middlewares.append(read)
    if layer in ("outer", "both"):
        router.outer_middlewares.append(read)

    if path == "/":

        @router.post(path)
        @BodyParser()
        async def handler(request: Request, value: int) -> Response:
            calls.append(value)
            assert request.body is await request.read()
            return Response(body=request.body)

    else:

        @router.post(path)
        @BodyParser(fields=("value",))
        async def handler_path(
            request: Request, item: str, value: int
        ) -> Response:
            assert item == "item"
            calls.append(value)
            assert request.body is await request.read()
            return Response(body=request.body)

    with TestClient(App(router, max_body_size=app_limit)) as client:
        response = client.post(
            "/" if path == "/" else "/item", content=[b"", data[:5], data[5:]]
        )
        assert (response.status_code, response.content) == (200, data)
    assert calls == [7]
    assert all(value == data for value in seen)
    assert len(seen) == {"direct": 0, "inner": 1, "outer": 1, "both": 2}[layer]


@pytest.mark.parametrize("limit", [None, 4])
@pytest.mark.parametrize("body", [b"", b"1234"])
def test_manual_read_cached_exactly_once(
    limit: int | None, body: bytes
) -> None:
    router = Router()
    consumed = []

    @router.post("/")
    async def handler(request: Request) -> Response:
        assert request.body == b""
        value = await request.read()
        assert request.body is value
        assert await request.read() is value
        return Response(body=value)

    def content() -> Iterator[bytes]:
        consumed.append(body)
        yield body

    with TestClient(App(router, max_body_size=limit)) as client:
        response = client.post("/", content=content())
    assert response.content == body
    assert response.status_code == 200
    assert consumed == [body]


@pytest.mark.parametrize("layer", ["handler", "inner", "outer"])
def test_manual_read_cap_stops_early_and_cannot_retry(layer: str) -> None:
    router = Router()
    consumed = []

    async def check(request: Request) -> None:
        for _ in range(2):
            with pytest.raises(HTTPError) as raised:
                await request.read()
            assert raised.value.status == 413
        raise HTTPError(413)

    async def middleware(handler: Handler, request: Request) -> Response:
        await check(request)
        return await handler(request)

    if layer == "inner":
        router.middlewares.append(middleware)
    elif layer == "outer":
        router.outer_middlewares.append(middleware)

    @router.post("/")
    async def handler(request: Request) -> Response:
        await check(request)
        return Response()

    def chunks() -> Iterator[bytes]:
        for part in (b"1234", b"5"):
            consumed.append(part)
            yield part
        pytest.fail("over-limit body must not consume further chunks")

    with TestClient(App(router, max_body_size=4)) as client:
        assert client.post("/", content=chunks()).status_code == 413
    assert consumed == [b"1234", b"5"]


@pytest.mark.parametrize("app_limit", [None, 24])
@pytest.mark.parametrize("layer", ["inner", "outer"])
def test_parser_cap_applies_to_cached_or_early_middleware_reads(
    app_limit: int | None, layer: str
) -> None:
    router = Router()
    parser = BodyParser()
    parser.max_body_size = 11
    body = b'{"value":7}'
    consumed = []
    hits = []

    async def read(handler: Handler, request: Request) -> Response:
        await request.read()
        return await handler(request)

    (
        router.middlewares if layer == "inner" else router.outer_middlewares
    ).append(read)

    @router.post("/")
    @parser
    async def handler(value: int) -> int:
        hits.append(value)
        return value

    def chunks() -> Iterator[bytes]:
        for part in (body, b" ", b"  "):
            consumed.append(part)
            yield part

    with TestClient(App(router, max_body_size=app_limit)) as client:
        assert client.post("/", content=chunks()).status_code == 413
        assert client.post("/", content=body).json() == 7
    expected = [body, b" "] if layer == "inner" else [body, b" ", b"  "]
    assert consumed == expected
    assert hits == [7]


def test_transport_failure_cannot_resume_partial_body() -> None:
    class Broken:
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"partial"
            raise OSError("disconnect")

    async def check() -> None:
        request = Request(SimpleNamespace(), Broken())
        with pytest.raises(OSError, match="disconnect"):
            await request.read()
        with pytest.raises(RuntimeError, match="failed"):
            await request.read()

    asyncio.run(check())


def test_concurrent_first_read_is_rejected() -> None:
    async def check() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        class Slow:
            async def __aiter__(self) -> AsyncIterator[bytes]:
                started.set()
                await release.wait()
                yield b"data"

        request = Request(SimpleNamespace(), Slow())
        pending = asyncio.create_task(request.read())
        await started.wait()
        with pytest.raises(RuntimeError, match="in progress"):
            await request.read()
        release.set()
        result = await pending
        assert await request.read() is result

    asyncio.run(check())


def test_cancelled_body_read_cannot_resume() -> None:
    async def check() -> None:
        started = asyncio.Event()

        class Slow:
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b"partial"
                started.set()
                await asyncio.Event().wait()

        request = Request(SimpleNamespace(), Slow())
        pending = asyncio.create_task(request.read())
        await started.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        with pytest.raises(RuntimeError, match="failed"):
            await request.read()

    asyncio.run(check())


def test_route_limit_applies_if_outer_read_is_in_progress() -> None:
    async def check() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        class Slow:
            async def __aiter__(self) -> AsyncIterator[bytes]:
                started.set()
                await release.wait()
                yield b"12345"

        request = Request(SimpleNamespace(), Slow(), _body_limit=10)
        pending = asyncio.create_task(request.read())
        await started.wait()
        request._set_body_limit(4)  # noqa: SLF001 - route selection
        release.set()
        with pytest.raises(HTTPError) as raised:
            await pending
        assert raised.value.status == 413
        with pytest.raises(HTTPError) as raised:
            await request.read()
        assert raised.value.status == 413

    asyncio.run(check())


def test_response_cookie_defaults_and_delete() -> None:
    router = Router()

    @router.get("/")
    async def handler() -> Response:
        response = Response(headers=[("x-test", "1")])
        response.set_cookie("__Host-session", "secret", max_age=3600)
        response.set_cookie("theme", "dark mode", secure=False, httponly=False)
        response.delete_cookie(
            "old", path="/account", domain="example.test", samesite="strict"
        )
        return response

    with TestClient(App(router)) as client:
        result = client.get("/")
    raw = result.headers.get_all("set-cookie")
    assert len(raw) == 3
    assert result.headers["x-test"] == "1"
    first, second, third = SimpleCookie(), SimpleCookie(), SimpleCookie()
    first.load(raw[0])
    second.load(raw[1])
    third.load(raw[2])
    session = first["__Host-session"]
    assert session.value == "secret"
    assert session["secure"] and session["httponly"]
    assert session["samesite"] == "Lax"
    assert session["path"] == "/" and session["max-age"] == "3600"
    theme = second["theme"]
    assert theme.value == "dark mode"
    assert not theme["secure"] and not theme["httponly"]
    old = third["old"]
    assert old["domain"] == "example.test"
    assert old["path"] == "/account"
    assert old["max-age"] == "0"
    assert old["expires"] == "Thu, 01 Jan 1970 00:00:00 GMT"
    assert old["samesite"] == "Strict"


@pytest.mark.parametrize(
    ("key", "value", "kwargs"),
    [
        ("bad\r\nheader", "ok", {}),
        ("key", "bad\r\nheader", {}),
        ("key", "ok", {"path": "/; Secure"}),
        ("key", "ok", {"domain": "bad\r\nheader"}),
        ("key", "ok", {"samesite": "none", "secure": False}),
        ("__Secure-key", "ok", {"secure": False}),
        ("__Host-key", "ok", {"domain": "example.test"}),
        ("__Host-key", "ok", {"path": "/other"}),
        ("key", "ok", {"samesite": "invalid"}),
    ],
)
def test_invalid_cookie_cannot_append_header(
    key: str, value: str, kwargs: dict[str, Any]
) -> None:
    response = Response()
    with pytest.raises(ValueError):
        response.set_cookie(key, value, **kwargs)
    assert response.headers == []


def test_request_cookies_are_lazy_cached_and_shared_with_binder() -> None:
    router = Router()

    async def middleware(handler: Handler, request: Request) -> Response:
        cookies = request.cookies
        assert cookies is request.cookies
        assert cookies == {"name": "last", "Name": "case", "theme": "dark"}
        cookies["name"] = "middleware"
        return await handler(request)

    router.middlewares.append(middleware)

    @router.get("/")
    async def handler(
        request: Request, name: FromCookie[str]
    ) -> dict[str, str]:
        assert request.cookies["name"] == name == "middleware"
        return request.cookies

    with TestClient(App(router)) as client:
        result = client.get(
            "/",
            headers=[
                ("Cookie", "name=first; Name=case"),
                ("cookie", "name=last; theme=dark"),
            ],
        )
    assert result.json() == {
        "name": "middleware",
        "Name": "case",
        "theme": "dark",
    }


def test_default_static_route_still_skips_request_allocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import rapis._dispatch as dispatch

    def unexpected_request(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("A static zero-argument route must not allocate Request")

    monkeypatch.setattr(dispatch, "Request", unexpected_request)
    router = Router()

    @router.get("/")
    async def handler() -> None:
        pass

    with TestClient(App(router)) as client:
        assert client.get("/").status_code == 204


def test_bounded_empty_response_preserves_custom_error_mapping() -> None:
    router = Router()
    seen = []

    @router.post("/", status=202)
    @BodyParser()
    async def handler(value: int) -> None:
        seen.append(value)

    def map_error(error: HTTPError, request: Request) -> Response:
        return Response(error.status, [("x-path", request.scope.path)])

    with TestClient(
        App(
            router, max_body_size=11, exception_handlers={HTTPError: map_error}
        )
    ) as client:
        response = client.post("/", content=b'{"value":7}')
        assert (response.status_code, response.content) == (202, b"")
        too_large = client.post("/", content=b'{"value":7} ')
        assert too_large.status_code == 413
        assert too_large.headers["x-path"] == "/"
    assert seen == [7]


def test_cookie_max_age_must_be_integer() -> None:
    response = Response()
    with pytest.raises(TypeError, match="max_age"):
        response.set_cookie("example", "value", max_age=True)
    assert response.headers == []


@pytest.mark.parametrize("layer", ["inner", "outer"])
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("cap", ["app", "route"])
@pytest.mark.parametrize("result", ["raw", "empty", "json"])
def test_replacement_request_cannot_bypass_compiled_body_cap(
    layer: str, cached: bool, cap: str, result: str
) -> None:
    router = Router()
    parser = BodyParser()
    if cap == "route":
        parser.max_body_size = 11
    app_limit = 11 if cap == "app" else None
    hits = []

    async def replace(handler: Handler, request: Request) -> Response:
        replacement = Request(request.scope, request.proto)
        if cached:
            await replacement.read()
        return await handler(replacement)

    (
        router.middlewares if layer == "inner" else router.outer_middlewares
    ).append(replace)

    if result == "raw":

        @router.post("/")
        @parser
        async def handler_raw(value: int) -> Response:
            hits.append(value)
            return Response()

    elif result == "empty":

        @router.post("/")
        @parser
        async def handler_empty(value: int) -> None:
            hits.append(value)

    else:

        @router.post("/")
        @parser
        async def handler_json(value: int) -> int:
            hits.append(value)
            return value

    with TestClient(App(router, max_body_size=app_limit)) as client:
        assert client.post("/", content=b'{"value":7} ').status_code == 413
        response = client.post("/", content=b'{"value":7}')
        assert response.status_code == (204 if result == "empty" else 200)
    assert hits == [7]


@pytest.mark.parametrize("layer", ["inner", "outer"])
@pytest.mark.parametrize("result", ["raw", "empty", "json"])
def test_replacement_request_honors_application_opt_out(
    layer: str, result: str
) -> None:
    router = Router()
    hits = []

    async def replace(handler: Handler, request: Request) -> Response:
        return await handler(Request(request.scope, request.proto))

    (
        router.middlewares if layer == "inner" else router.outer_middlewares
    ).append(replace)

    if result == "raw":

        @router.post("/")
        @BodyParser()
        async def handler_raw(value: int) -> Response:
            hits.append(value)
            return Response()

    elif result == "empty":

        @router.post("/")
        @BodyParser()
        async def handler_empty(value: int) -> None:
            hits.append(value)

    else:

        @router.post("/")
        @BodyParser()
        async def handler_json(value: int) -> int:
            hits.append(value)
            return value

    # Larger than a manually constructed Request's default 8 MiB cap.
    data = b'{"value":7}' + b" " * (8 * 1024 * 1024)
    with TestClient(App(router, max_body_size=None)) as client:
        response = client.post("/", content=data)
        assert response.status_code == (204 if result == "empty" else 200)
    assert hits == [7]
