import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

import pytest

from rapis import App, MsgSpecParser, MultipartParser, Router, UploadFile
from rapis.testing import TestClient
from rapis.types import Handler, Request, Response


def test_request_and_response() -> None:
    router = Router()

    @router.get("/items/{item}")
    async def handler(item: str, request: Request) -> dict:
        return {
            "item": item,
            "query": request.query,
            "method": request.scope.method,
            "path": request.scope.path,
            "proto": request.scope.proto,
            "host": request.scope.headers["HOST"],
            "headers": request.scope.headers.get("X-Test"),
            "repeated": request.scope.headers.get_all("x-test"),
        }

    with TestClient(App(router)) as client:
        response = client.get(
            "/items/a%20b?x=old",
            params=[("x", "new"), ("tag", ["a", "b"])],
            headers=[("X-Test", "one"), ("x-test", "two")],
        )
        assert response.status_code == 200
        assert response.headers["CONTENT-TYPE"] == "application/json"
        assert response.json() == {
            "item": "a b",
            "query": {"x": "new", "tag": "b"},
            "method": "GET",
            "path": "/items/a b",
            "proto": "http",
            "host": "testserver",
            "headers": "one",
            "repeated": ["one", "two"],
        }
        assert client.get("/missing").status_code == 404


def test_json_and_middleware() -> None:
    router = Router()

    class Provide:
        provides = ("offset",)

        async def __call__(
            self, handler: Handler, request: Request
        ) -> Response:
            request.state["offset"] = 3
            return await handler(request)

    router.middlewares.append(Provide())

    @router.post("/", status=201)
    @MsgSpecParser("body")
    async def handler(value: int, offset: int) -> dict:
        return {"result": value + offset}

    @router.post("/raw")
    async def raw(request: Request) -> Response:
        return Response(
            headers=[
                ("set-cookie", "a=1"),
                ("Set-Cookie", "b=2"),
                ("x-type", request.scope.headers["content-type"]),
                ("x-size", request.scope.headers["content-length"]),
            ],
            body=await request.proto(),
        )

    with TestClient(App(router)) as client:
        response = client.post("/", json={"value": 2})
        assert response.status_code == 201
        assert response.json() == {"result": 5}
        assert client.post("/", json={"value": "bad"}).status_code == 400
        raw_response = client.post("/raw", json=None)
        assert raw_response.content == b"null"
        assert raw_response.text == "null"
        assert raw_response.json() is None
        assert raw_response.headers.get_all("SET-COOKIE") == ["a=1", "b=2"]
        assert raw_response.headers["x-type"] == "application/json"
        assert raw_response.headers["x-size"] == "4"


def test_multipart_chunks_and_limit() -> None:
    router = Router()

    @router.post("/")
    @MultipartParser(max_body_size=256)
    async def upload(file: UploadFile) -> Response:
        return Response(body=file.data)

    body = (
        b"--test\r\n"
        b'Content-Disposition: form-data; name="file"; filename="a.txt"\r\n'
        b"Content-Type: text/plain\r\n\r\n"
        b"file data\r\n--test--\r\n"
    )
    headers = {"Content-Type": "multipart/form-data; boundary=test"}
    seen: list[int] = []

    def oversized() -> Iterator[bytes]:
        for i in range(3):
            seen.append(i)
            yield b"x" * 150

    with TestClient(App(router)) as client:
        response = client.post(
            "/", content=[body[:40], body[40:]], headers=headers
        )
        assert response.status_code == 200
        assert response.content == b"file data"
        response = client.post("/", content=oversized(), headers=headers)
        assert response.status_code == 413
        assert seen == [0, 1]


def test_raw_body_is_consumed_once() -> None:
    router = Router()

    @router.post("/")
    async def raw(request: Request) -> Response:
        body = b"".join([chunk async for chunk in request.proto])
        with pytest.raises(RuntimeError, match="already been consumed"):
            await request.proto()
        return Response(body=body)

    with TestClient(App(router)) as client:
        assert client.post("/", content=[b"a", b"b"]).text == "ab"
        assert client.post("/", content="hello").text == "hello"


def test_lifespan_uses_same_loop_and_cleans_up_after_error() -> None:
    router = Router()
    loops = []

    @asynccontextmanager
    async def lifespan(_app: App) -> AsyncIterator[None]:
        loops.append(asyncio.get_running_loop())
        try:
            yield
        finally:
            loops.append(asyncio.get_running_loop())

    @router.get("/")
    async def handler() -> None:
        loops.append(asyncio.get_running_loop())

    client = TestClient(App(router, lifespan=lifespan))

    with pytest.raises(ValueError, match="test error"), client:
        client.get("/")
        client.get("/")
        raise ValueError("test error")

    assert len(loops) == 4
    assert all(loop is loops[0] for loop in loops)
    assert loops[0].is_closed()
    with client:
        assert client.get("/").status_code == 204
    assert len(loops) == 7
    assert loops[4] is not loops[0]


def test_startup_error_closes_loop_and_allows_retry() -> None:
    loops = []

    @asynccontextmanager
    async def lifespan(_app: App) -> AsyncIterator[None]:
        loops.append(asyncio.get_running_loop())
        if len(loops) == 1:
            raise ValueError("startup failed")
        yield

    client = TestClient(App(Router(), lifespan=lifespan))
    with pytest.raises(ValueError, match="startup failed"), client:
        pytest.fail("startup should not succeed")
    assert loops[0].is_closed()
    with client:
        assert client.get("/").status_code == 404
    assert loops[1].is_closed()


def test_shutdown_failure_closes_loop() -> None:
    loops = []

    @asynccontextmanager
    async def lifespan(_app: App) -> AsyncIterator[None]:
        loops.append(asyncio.get_running_loop())
        yield
        raise ValueError("shutdown failed")

    client = TestClient(App(Router(), lifespan=lifespan))
    with pytest.raises(ValueError, match="shutdown failed"), client:
        assert client.get("/").status_code == 404
    assert loops[0].is_closed()


def test_invalid_client_usage() -> None:
    client = TestClient(App(Router()))
    with pytest.raises(RuntimeError, match="context manager"):
        client.get("/")
    with client:
        with pytest.raises(RuntimeError, match="already active"), client:
            pytest.fail("re-enter should not succeed")
        with pytest.raises(ValueError, match="either content or json"):
            client.post("/", json=None, content=b"")
        with pytest.raises(ValueError, match="absolute request path"):
            client.get("relative")

    async def running() -> None:
        with pytest.raises(RuntimeError, match="non-running"), client:
            pytest.fail("running loop should be rejected")

    asyncio.run(running())


@pytest.mark.parametrize(
    "method", ["get", "post", "put", "patch", "delete", "head", "options"]
)
def test_method_shortcuts(method: str) -> None:
    router = Router()

    @router.route("/")
    async def handler(request: Request) -> Response:
        return Response(body=request.scope.method.encode())

    with TestClient(App(router)) as client:
        response = getattr(client, method)("/")
        assert response.text == ("" if method == "head" else method.upper())
