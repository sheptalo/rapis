"""HTTP behavior at the application and real RSGI transport boundaries."""

import gzip
import http.client
import os
import socket
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from rapis import (
    App,
    CORSMiddleware,
    FileResponse,
    GZipMiddleware,
    HTTPError,
    Request,
    Response,
    Router,
)
from rapis.testing import TestClient
from rapis.types import Handler


@pytest.mark.parametrize("outer", [False, True])
def test_implicit_methods_and_path_precedence(  # noqa: C901
    outer: bool,
) -> None:
    router = Router()
    if outer:

        async def middleware(next_handler: Handler, req: Request) -> Response:
            response = await next_handler(req)
            response.headers.append(("x-outer", "yes"))
            return response

        router.outer_middlewares.append(middleware)

    @router.get("/item/{item_id}")
    async def get_item(item_id: int, request: Request) -> Response:
        return Response(
            headers=[("x-method", request.scope.method)],
            body=str(item_id).encode(),
        )

    @router.post("/item/{item_id}")
    async def create_item(item_id: int) -> Response:
        return Response(201, body=str(item_id).encode())

    @router.post("/item/new")
    async def create_new() -> None: ...

    @router.get("/explicit")
    async def get_explicit() -> Response:
        return Response(200, body=b"get")

    @router.route("/explicit", methods=("HEAD",))
    async def explicit_head() -> Response:
        return Response(202, body=b"head")

    @router.route("/explicit", methods=("OPTIONS",))
    async def explicit_options() -> Response:
        return Response(201, body=b"options")

    @router.get("/any")
    async def get_any() -> Response:
        return Response(200, body=b"get")

    @router.route("/any")
    async def any_method() -> Response:
        return Response(203, body=b"wildcard")

    with TestClient(App(router)) as client:
        response = client.head("/item/42")
        assert (response.status_code, response.content) == (200, b"")
        assert response.headers["x-method"] == "HEAD"
        assert response.headers["content-length"] == "2"

        options = client.options("/item/42")
        denied = client.delete("/item/42")
        assert options.status_code == 204
        assert options.content == b""
        assert denied.status_code == 405
        assert options.headers["allow"] == denied.headers["allow"]
        assert options.headers["allow"] == "GET, HEAD, OPTIONS, POST"
        if outer:
            assert options.headers["x-outer"] == "yes"

        denied = client.head("/item/new")
        assert denied.status_code == 405
        assert denied.headers["allow"] == "OPTIONS, POST"
        assert client.options("/missing").status_code == 404

        response = client.head("/explicit")
        assert response.status_code == 202
        assert response.headers["content-length"] == "4"
        assert client.options("/explicit").content == b"options"
        assert client.head("/any").status_code == 203
        assert client.options("/any").content == b"wildcard"


def test_options_keeps_first_matching_dynamic_path() -> None:
    router = Router()

    @router.post("/collision/{name}")
    async def first(name: str) -> Response:
        return Response(201, body=name.encode())

    @router.get("/collision/{other}")
    async def later(other: str) -> Response:
        return Response(200, body=other.encode())

    @router.delete("/collision/exact")
    async def exact() -> None: ...

    with TestClient(App(router)) as client:
        for path, allow in (
            ("/collision/value", "OPTIONS, POST"),
            ("/collision/exact", "DELETE, OPTIONS"),
        ):
            assert client.head(path).status_code == 405
            assert client.options(path).headers["allow"] == allow
            assert client.get(path).headers["allow"] == allow


@pytest.mark.parametrize("status", [103, 204, 205, 304])
@pytest.mark.parametrize("outer", [False, True])
def test_status_forbids_payload_and_conflicting_headers(
    status: int, outer: bool
) -> None:
    router = Router()
    if outer:
        router.outer_middlewares.append(CORSMiddleware())

    original = Response(
        status,
        [("Content-Length", "4"), ("Transfer-Encoding", "chunked")],
        b"body",
    )

    @router.get("/")
    async def handler() -> Response:
        return original

    with TestClient(App(router)) as client:
        response = client.get("/")
        assert (response.status_code, response.content) == (status, b"")
        assert "transfer-encoding" not in response.headers
        assert response.headers.get("content-length") == {
            205: "0",
            304: "4",
        }.get(status)
    assert original.body == b"body"
    assert original.headers == [
        ("Content-Length", "4"),
        ("Transfer-Encoding", "chunked"),
    ]


def test_head_has_gzip_representation_metadata_without_body() -> None:
    router = Router()
    router.outer_middlewares.append(GZipMiddleware(minimum_size=1))

    @router.get("/")
    async def handler() -> Response:
        return Response(body=b"representation")

    with TestClient(App(router)) as client:
        headers = {"accept-encoding": "gzip"}
        get = client.get("/", headers=headers)
        head = client.head("/", headers=headers)
        assert head.content == b""
        assert head.status_code == get.status_code
        assert head.headers["content-encoding"] == "gzip"
        assert head.headers["content-length"] == str(len(get.content))
        assert gzip.decompress(get.content) == b"representation"


_ORIGIN = "https://allowed.example"


def test_credentialed_cors_and_shared_response() -> None:
    with pytest.raises(ValueError, match="explicit origins"):
        CORSMiddleware(allow_credentials=True)

    router = Router()
    router.outer_middlewares.append(
        CORSMiddleware(
            (_ORIGIN,),
            allow_credentials=True,
            expose_headers=("X-Request-ID", "Content-Disposition"),
        )
    )
    shared = Response(
        headers=[
            ("Vary", "Accept-Encoding, Origin"),
            ("Set-Cookie", "a=1"),
            ("Set-Cookie", "b=2"),
            ("X-Request-ID", "id"),
            ("Access-Control-Expose-Headers", "X-Stale"),
            ("access-control-expose-headers", "X-Other"),
        ],
    )
    original = shared.headers.copy()

    @router.get("/")
    async def handler() -> Response:
        return shared

    with TestClient(App(router)) as client:
        allowed = client.get("/", headers={"Origin": _ORIGIN})
        assert allowed.headers.get_all("access-control-allow-origin") == [
            _ORIGIN
        ]
        assert allowed.headers["access-control-allow-credentials"] == "true"
        assert allowed.headers.get_all("vary") == ["Accept-Encoding, Origin"]
        assert allowed.headers.get_all("set-cookie") == ["a=1", "b=2"]
        assert allowed.headers.get_all("access-control-expose-headers") == [
            "X-Request-ID, Content-Disposition"
        ]
        assert allowed.headers["x-request-id"] == "id"
        for headers in (
            {},
            {"origin": "https://denied.example"},
            [("Origin", _ORIGIN), ("Origin", "https://denied.example")],
        ):
            denied = client.get("/", headers=headers)
            assert "access-control-allow-origin" not in denied.headers
            assert "access-control-allow-credentials" not in denied.headers
            assert "access-control-expose-headers" not in denied.headers
            assert denied.headers.get_all("vary") == [
                "Accept-Encoding, Origin"
            ]
    assert shared.headers == original


def test_default_cors_preserves_manual_exposed_headers() -> None:
    router = Router()
    router.outer_middlewares.append(CORSMiddleware())

    @router.get("/manual")
    async def manual() -> Response:
        return Response(
            headers=[("Access-Control-Expose-Headers", "X-Manual")]
        )

    @router.get("/default")
    async def default() -> Response:
        return Response()

    with TestClient(App(router)) as client:
        headers = {"origin": _ORIGIN}
        assert (
            client.get("/manual", headers=headers).headers[
                "access-control-expose-headers"
            ]
            == "X-Manual"
        )
        assert (
            "access-control-expose-headers"
            not in client.get("/default", headers=headers).headers
        )


def test_cors_expose_wildcard_without_credentials() -> None:
    router = Router()
    router.outer_middlewares.append(CORSMiddleware(expose_headers=("*",)))

    @router.get("/")
    async def handler() -> Response:
        return Response(headers=[("X-Example", "value")])

    with TestClient(App(router)) as client:
        response = client.get("/", headers={"Origin": _ORIGIN})
        assert response.headers["access-control-expose-headers"] == "*"
    with pytest.raises(ValueError, match="explicit exposed headers"):
        CORSMiddleware(
            (_ORIGIN,), allow_credentials=True, expose_headers=("*",)
        )


@pytest.mark.parametrize(
    "names", [("",), ("X Bad",), ("X-A, X-B",), ("X-A\r\nFake: yes",), "X-A"]
)
def test_invalid_exposed_header_names(names: Sequence[str]) -> None:
    with pytest.raises(ValueError, match="HTTP header names"):
        CORSMiddleware(expose_headers=names)


@pytest.mark.parametrize("method, expected", [("POST", 204), ("DELETE", 400)])
def test_credentialed_preflight(method: str, expected: int) -> None:
    router = Router()
    router.outer_middlewares.append(
        CORSMiddleware(
            (_ORIGIN,),
            ("POST",),
            600,
            allow_credentials=True,
            expose_headers=("X-Request-ID",),
        )
    )
    with TestClient(App(router)) as client:
        response = client.options(
            "/any",
            headers={
                "origin": _ORIGIN,
                "access-control-request-method": method,
                "access-control-request-headers": "authorization, x-token",
            },
        )
        assert response.status_code == expected
        assert "access-control-expose-headers" not in response.headers
        if expected == 204:
            assert response.headers["access-control-allow-origin"] == _ORIGIN
            assert (
                response.headers["access-control-allow-credentials"] == "true"
            )
            assert response.headers["access-control-allow-methods"] == "POST"
            assert response.headers["access-control-allow-headers"] == (
                "authorization, x-token"
            )
        else:
            assert "access-control-allow-origin" not in response.headers
        assert "access-control-request-method" in response.headers["vary"]
        assert "access-control-request-headers" in response.headers["vary"]


def test_credentialed_method_wildcard_echoes_concrete_method() -> None:
    router = Router()
    router.outer_middlewares.append(
        CORSMiddleware((_ORIGIN,), ("*",), allow_credentials=True)
    )
    with TestClient(App(router)) as client:
        response = client.options(
            "/",
            headers={
                "origin": _ORIGIN,
                "access-control-request-method": "PUT",
            },
        )
        assert response.status_code == 204
        assert response.headers["access-control-allow-methods"] == "PUT"


def test_cors_survives_escaped_errors_and_file_errors(tmp_path: Path) -> None:
    router = Router()
    router.outer_middlewares.append(
        CORSMiddleware(
            (_ORIGIN,),
            allow_credentials=True,
            expose_headers=("X-Request-ID",),
        )
    )

    class BrokenError(Exception):
        pass

    def broken_mapper(exc: BrokenError, req: Request) -> Response:
        assert isinstance(exc, BrokenError)
        assert req.scope.path == "/broken"
        raise RuntimeError("mapping failed")

    async def crash_middleware(handler: Handler, req: Request) -> Response:
        if req.scope.path == "/middleware":
            raise RuntimeError("middleware failed")
        return await handler(req)

    router.outer_middlewares.append(crash_middleware)

    @router.get("/crash")
    async def crash() -> None:
        raise RuntimeError("route failed")

    @router.get("/broken")
    async def broken() -> None:
        raise BrokenError

    @router.get("/conflict")
    async def conflict() -> None:
        raise HTTPError(409, "conflict")

    @router.get("/file")
    async def missing_file() -> FileResponse:
        return FileResponse(path=tmp_path / "not-found")

    app = App(router, exception_handlers={BrokenError: broken_mapper})
    with TestClient(app) as client:
        for path, code in (
            ("/crash", 500),
            ("/broken", 500),
            ("/middleware", 500),
            ("/conflict", 409),
            ("/file", 404),
            ("/unknown", 404),
        ):
            result = client.get(path, headers={"origin": _ORIGIN})
            assert result.status_code == code
            assert result.headers.get_all("access-control-allow-origin") == [
                _ORIGIN
            ]
            assert result.headers.get_all(
                "access-control-allow-credentials"
            ) == ["true"]
            assert result.headers.get_all("access-control-expose-headers") == [
                "X-Request-ID"
            ]
            assert result.headers.get_all("vary") == ["origin"]


def test_cors_applies_on_second_file_preparation_failure(
    tmp_path: Path,
) -> None:
    router = Router()
    router.outer_middlewares.append(CORSMiddleware((_ORIGIN,)))

    @router.get("/")
    async def file() -> FileResponse:
        return FileResponse(path=tmp_path / "missing")

    def mapped_error(exc: HTTPError, req: Request) -> Response:
        assert exc.status == 404 and req.scope.path == "/"
        return FileResponse(path=tmp_path / "also-missing")

    with TestClient(
        App(router, exception_handlers={HTTPError: mapped_error})
    ) as client:
        response = client.get("/", headers={"Origin": _ORIGIN})
        assert response.status_code == 500
        assert response.headers["access-control-allow-origin"] == _ORIGIN


_WIRE_APP = """
from rapis import App, Router, Response, CORSMiddleware, GZipMiddleware

r = Router()
r.outer_middlewares.append(
    CORSMiddleware(
        ("https://allowed.example",), allow_credentials=True,
        expose_headers=("X-Request-ID",),
    )
)
r.outer_middlewares.append(GZipMiddleware(minimum_size=1))

@r.get("/head")
async def head() -> Response:
    return Response(body=b"representation")

@r.get("/explicit")
async def explicit_get() -> Response:
    return Response(body=b"get")

@r.route("/explicit", methods=("HEAD",))
async def explicit_head() -> Response:
    return Response(202, body=b"head")

@r.route("/any")
async def any_method() -> Response:
    return Response(203, body=b"any")

@r.get("/status/{status}")
async def status(status: int) -> Response:
    return Response(status, [("Content-Length", "4")], b"body")

@r.get("/empty205")
async def empty205() -> Response:
    return Response(205)

@r.get("/crash")
async def crash() -> None:
    raise RuntimeError("boom")

app = App(r)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX server shutdown")
def test_granian_http_semantics(tmp_path: Path) -> None:
    pytest.importorskip("granian")
    (tmp_path / "semantics_app.py").write_text(_WIRE_APP)
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    log = tmp_path / "granian.log"
    with log.open("wb") as stream:
        server = subprocess.Popen(  # noqa: S603 - local fixture
            [
                sys.executable,
                "-m",
                "granian",
                "--interface",
                "rsgi",
                "--loop",
                "asyncio",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "semantics_app:app",
            ],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(tmp_path)},
            stdout=stream,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 15
            connection = http.client.HTTPConnection(
                "127.0.0.1", port, timeout=5
            )
            try:
                while time.monotonic() < deadline and server.poll() is None:
                    try:
                        connection.request("GET", "/head")
                        response = connection.getresponse()
                        assert response.read() == b"representation"
                        break
                    except OSError:
                        connection.close()
                        time.sleep(0.05)
                else:
                    pytest.fail(f"Granian did not start: {log.read_text()}")
                # Keep the same socket across bodyless responses to catch
                # framing errors when the next request is made.
                for method, path, status, length in (
                    ("HEAD", "/head", 200, "14"),
                    ("HEAD", "/explicit", 202, "4"),
                    ("HEAD", "/any", 203, "3"),
                    ("OPTIONS", "/head", 204, None),
                    ("GET", "/status/204", 204, None),
                    ("GET", "/status/205", 205, "0"),
                    ("GET", "/empty205", 205, "0"),
                    ("GET", "/status/304", 304, None),
                ):
                    connection.request(method, path)
                    response = connection.getresponse()
                    assert response.status == status
                    if method == "OPTIONS":
                        assert (
                            response.getheader("Allow") == "GET, HEAD, OPTIONS"
                        )
                    actual_length = response.getheader("Content-Length")
                    if status == 304:
                        # The optional representation length can be omitted
                        # by the server, or preserved if explicitly supplied.
                        assert actual_length in (None, "4")
                    else:
                        assert actual_length == length
                    assert response.read() == b""
                encoding = {"accept-encoding": "gzip"}
                connection.request("GET", "/head", headers=encoding)
                response = connection.getresponse()
                get_body = response.read()
                assert gzip.decompress(get_body) == b"representation"
                connection.request("HEAD", "/head", headers=encoding)
                response = connection.getresponse()
                assert response.getheader("Content-Encoding") == "gzip"
                assert response.getheader("Content-Length") == str(
                    len(get_body)
                )
                assert response.read() == b""
                connection.request(
                    "GET", "/crash", headers={"Origin": _ORIGIN}
                )
                response = connection.getresponse()
                assert response.status == 500
                assert (
                    response.getheader("Access-Control-Allow-Origin")
                    == _ORIGIN
                )
                assert (
                    response.getheader("Access-Control-Allow-Credentials")
                    == "true"
                )
                assert (
                    response.getheader("Access-Control-Expose-Headers")
                    == "X-Request-ID"
                )
                assert response.read() == b"Internal Server Error"
                connection.request("GET", "/head", headers={"Origin": _ORIGIN})
                response = connection.getresponse()
                assert response.getheader("Access-Control-Expose-Headers") == (
                    "X-Request-ID"
                )
                assert response.read() == b"representation"
                connection.request("GET", "/head")
                response = connection.getresponse()
                assert (
                    response.getheader("Access-Control-Expose-Headers") is None
                )
                assert response.read() == b"representation"
            finally:
                connection.close()
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
