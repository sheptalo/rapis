"""Regression cases for RSGI dispatch, optional native binding and errors."""

import asyncio
import gc
import re
import sys
import sysconfig
import weakref
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from typing import Any
from urllib.parse import parse_qsl

import msgspec
import pytest

from rapis import (
    App,
    BodyParser,
    FromHeader,
    FromQuery,
    Handler,
    QueryParser,
    Request,
    Response,
    Router,
)
from rapis.testing import TestClient


@pytest.mark.parametrize("layer", ["direct", "inner", "outer", "both"])
def test_unbounded_body_dispatch_preserves_validation_and_rendering(
    layer: str,
) -> None:
    router = Router()
    seen: list[tuple[str, bytes]] = []

    async def passthrough(handler: Handler, request: Request) -> Response:
        return await handler(request)

    if layer in ("inner", "both"):
        router.middlewares.append(passthrough)
    if layer in ("outer", "both"):
        router.outer_middlewares.append(passthrough)

    @router.post("/raw")
    @BodyParser()
    async def raw(request: Request, name: str) -> Response:
        seen.append((name, request.body))
        return Response(201, [("x-result", name)], b"raw")

    @router.post("/empty", status=202)
    @BodyParser()
    async def empty(request: Request, name: str) -> None:
        seen.append((name, request.body))

    @router.post("/json")
    @BodyParser()
    async def parsed(request: Request, name: str) -> dict[str, str]:
        seen.append((name, request.body))
        return {"name": name}

    payload = b'{"name":"alice"}'
    chunks = [b"", payload[:6], b"", payload[6:], b""]
    with TestClient(App(router, max_body_size=None)) as client:
        for path, code, body in (
            ("/raw", 201, b"raw"),
            ("/empty", 202, b""),
            ("/json", 200, payload),
        ):
            result = client.post(path, content=chunks)
            assert (result.status_code, result.content) == (code, body)
            if path == "/raw":
                assert result.headers["x-result"] == "alice"
            assert client.post(path, content=b"{}").status_code == 400
            assert client.post(path, content=b"{").status_code == 400

    assert seen == [("alice", payload)] * 3


def test_bounded_body_counts_only_nonempty_payload_and_stops_early() -> None:
    router = Router()
    consumed = []
    calls = []

    @router.post("/")
    @BodyParser()
    async def handler(request: Request, n: int) -> Response:
        calls.append(n)
        return Response(200, body=request.body)

    def chunks(over: bool) -> Iterator[bytes]:
        for part in (b"", b'{"n":', b"", b"7}", b"", b"x" if over else b""):
            consumed.append(part)
            yield part
        if over:
            pytest.fail("body was consumed after the configured limit")

    with TestClient(App(router, max_body_size=7)) as client:
        ok = client.post("/", content=chunks(False))
        assert (ok.status_code, ok.content) == (200, b'{"n":7}')
        assert client.post("/", content=chunks(True)).status_code == 413
        assert client.post("/", content=b'{"n":8}').content == b'{"n":8}'
    assert calls == [7, 8]
    assert consumed.count(b"x") == 1


@pytest.mark.parametrize("native", [False, True])
def test_query_scalar_boundary_fallback_and_error_context(
    native: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import rapis.parser as parsers

    if native:
        pytest.importorskip("rapis._speedups")
    else:
        monkeypatch.setattr(parsers, "_bind_fields", None)
        monkeypatch.setattr(parsers, "_group_query", None)

    router = Router()
    seen = []

    @router.get("/")
    @QueryParser()
    async def handler(n: int, value: str = "default") -> dict[str, Any]:
        return {"n": n, "value": value}

    def on_error(exc: msgspec.ValidationError, request: Request) -> Response:
        seen.append((dict(request.query), request.scope.path))
        return Response(422, body=str(exc).encode())

    model = msgspec.defstruct(
        "Params", [("n", int), ("value", str, "default")], kw_only=True
    )
    numbers = [
        "0",
        "-0",
        "00",
        "-01",
        "+7",
        "١٢",
        "9" * 19,
        "9" * 20,
        "-" + "9" * 19,
        "9" * 512,
        "9" * 513,
        "-" + "9" * 512,
        "",
        "not-an-int",
    ]
    with TestClient(
        App(router, exception_handlers={msgspec.ValidationError: on_error})
    ) as client:
        for number in numbers:
            result = client.get("/", params={"n": number, "extra": "é"})
            expected = {"n": number, "extra": "é"}
            try:
                wanted = msgspec.structs.asdict(
                    msgspec.convert(expected, model, strict=False)
                )
            except msgspec.ValidationError as exc:
                assert result.status_code == 422
                assert result.text == str(exc)
                assert seen[-1] == (expected, "/")
            else:
                assert result.status_code == 200
                assert result.json() == wanted
        assert client.get("/").status_code == 422
        assert seen[-1] == ({}, "/")


def test_native_query_long_escapes_and_invalid_field_plans() -> None:
    native = pytest.importorskip("rapis._speedups")
    from rapis._query import parse_query

    for raw in (
        "a=" + "%41" * 85 + "+&a=%2B",
        "%61=" + "%FF" * 86 + "&a=%",
        "a=" + "x" * 256 + "%E3%81%82&b&=value&&",
        "a=one&a=%2520&a=%2B&other=ignore",
        "a=é&b=%FF",
    ):
        pairs = parse_qsl(raw, keep_blank_values=True)
        assert parse_query(raw) == dict(pairs) == native.parse_query(raw)
        if raw.isascii():
            expected = [v for k, v in pairs if k == "a"]
            assert native.group_query(raw, {"a"}) == (
                {"a": expected} if expected else {}
            )
        else:
            assert native.group_query(raw, {"a"}) is None

    assert native.group_query("a=1", frozenset({"a"})) is None
    assert native.group_query("a=1") is None
    assert native.bind_fields({"n": "1"}) is None
    assert native.bind_fields({"n": "1"}, [("n", int)]) is None
    assert native.bind_fields({"n": "1"}, (("n", int, 0, 0),)) is None
    assert native.bind_fields({"n": "1"}, (("n", int), (3, int))) is None
    assert native.bind_fields({"n": "1"}, (("n", int), ("v", str, 2))) is None


def _register_route(
    router: Router, path: str, method: str, label: str
) -> None:
    names = re.findall(r"\{(\w+)\}", path)
    if names == ["key"]:

        async def handler(key: str) -> dict[str, Any]:
            return {"label": label, "params": {"key": key}}
    elif names == ["team", "key"]:

        async def pair(team: str, key: str) -> dict[str, Any]:
            return {"label": label, "params": {"team": team, "key": key}}

        router.route(path, methods=(method,))(pair)
        return
    elif names == ["team"]:

        async def team_only(team: str) -> dict[str, Any]:
            return {"label": label, "params": {"team": team}}

        router.route(path, methods=(method,))(team_only)
        return
    else:

        async def literal() -> dict[str, Any]:
            return {"label": label, "params": {}}

        router.route(path, methods=(method,))(literal)
        return
    router.route(path, methods=(method,))(handler)


@pytest.mark.parametrize("prefix", ["/api", "/" + "x" * 513])
def test_route_precedence_against_registration_order_oracle(
    prefix: str,
) -> None:
    router = Router()
    routes: list[tuple[str, str, str]] = []
    for i in range(20):
        routes.extend(
            [
                (f"{prefix}/r{i}/{{key}}", "GET", f"local{i}"),
                (f"{prefix}/{{team}}/r{i}/{{key}}", "POST", f"shared{i}"),
                (f"{prefix}/{{team}}/r{i}", "PUT", f"short{i}"),
            ]
        )
    routes.extend(
        [
            (f"{prefix}/r3/r4", "DELETE", "static"),
            (f"{prefix}/odd.+/{{key}}.txt", "*", "partial"),
        ]
    )
    for path, method, label in routes:
        _register_route(router, path, method, label)

    matchers = []
    # Static exact match owns the path before dynamic routes.
    for path, method, label in sorted(routes, key=lambda x: "{" in x[0]):
        fragments = re.split(r"\{(\w+)\}", path)
        pattern = "".join(
            f"(?P<{fragment}>[^/]+)" if i % 2 else re.escape(fragment)
            for i, fragment in enumerate(fragments)
        )
        matchers.append((re.compile(pattern), method, label))

    probes = (
        [f"{prefix}/r{i}/r{j}" for i in (0, 3, 19, 20) for j in (0, 4, 19, 20)]
        + [f"{prefix}/r{i}/r{j}/é" for i in (0, 19) for j in (0, 19, 20)]
        + [
            f"{prefix}/odd.+/a.txt",
            f"{prefix}/oddA/a.txt",
            f"{prefix}/r0/",
            f"{prefix}/r0",
            f"{prefix}/r0/r1/",
        ]
    )
    with TestClient(App(router)) as client:
        for path in probes:
            for method in ("GET", "POST", "PUT", "DELETE", "PATCH"):
                result = client.request(method, path)
                for pattern, allowed, label in matchers:
                    if match := pattern.fullmatch(path):
                        if allowed in (method, "*"):
                            assert result.status_code == 200
                            assert result.json() == {
                                "label": label,
                                "params": match.groupdict(),
                            }
                        else:
                            assert result.status_code == 405
                            expected = {"OPTIONS", allowed}
                            if allowed == "GET":
                                expected.add("HEAD")
                            assert result.headers["allow"] == ", ".join(
                                sorted(expected)
                            )
                        break
                else:
                    assert result.status_code == 404


def test_error_cache_miss_is_rebuilt_and_cancellation_propagates() -> None:
    router = Router()

    class FirstError(Exception):
        pass

    @router.get("/fail")
    async def fail() -> None:
        raise FirstError

    @router.get("/cancel")
    async def cancel() -> None:
        raise asyncio.CancelledError

    app = App(router)
    with TestClient(app) as client:
        assert client.get("/fail").status_code == 500
        app.exception_handlers[FirstError] = lambda _exc, _req: Response(409)
        assert client.get("/fail").status_code == 500
        app.build()
        assert client.get("/fail").status_code == 409
        with pytest.raises(asyncio.CancelledError):
            client.get("/cancel")
        assert client.get("/fail").status_code == 409


@pytest.mark.skipif(
    not sysconfig.get_config_var("Py_GIL_DISABLED"),
    reason="requires free-threaded CPython",
)
def test_native_binding_snapshots_concurrent_writes() -> None:
    native = pytest.importorskip("rapis._speedups")
    assert not sys._is_gil_enabled()  # noqa: SLF001
    values = {"n": "0", "copy": "0"}
    fields = (("n", int), ("copy", str))
    start = Barrier(5)
    done = Event()

    def writer() -> None:
        start.wait(timeout=10)
        value = 0
        while not done.is_set():
            text = str(value)
            values.update({"n": text, "copy": text, "extra": "ignored"})
            values.pop("extra")
            value += 1

    def reader() -> None:
        start.wait(timeout=10)
        for _ in range(10_000):
            result = native.bind_fields(values, fields)
            assert result is not None
            assert str(result["n"]) == result["copy"]

    with ThreadPoolExecutor(max_workers=5) as executor:
        write = executor.submit(writer)
        reads = [executor.submit(reader) for _ in range(4)]
        try:
            for read in reads:
                read.result(timeout=30)
        finally:
            done.set()
        write.result(timeout=10)


@pytest.mark.skipif(
    not sysconfig.get_config_var("Py_GIL_DISABLED"),
    reason="requires free-threaded CPython",
)
def test_shared_app_maps_and_releases_concurrent_exception_types() -> None:
    assert not sys._is_gil_enabled()  # noqa: SLF001
    router = Router()

    @router.get("/error")
    async def error(n: FromQuery[int], token: FromHeader[str]) -> None:
        if n % 2:
            raise type("Odd", (LookupError,), {})((n, token))
        raise type("Even", (ValueError,), {})((n, token))

    classes: list[weakref.ReferenceType[type[Exception]]] = []

    def handle(exc: Exception, request: Request) -> Response:
        classes.append(weakref.ref(type(exc)))
        n, token = exc.args[0]
        return Response(
            409 if isinstance(exc, LookupError) else 422,
            body=f"{n}:{token}:{request.query['n']}".encode(),
        )

    app = App(
        router, exception_handlers={LookupError: handle, ValueError: handle}
    )
    app.build()
    barrier = Barrier(4)

    def worker(offset: int) -> None:
        # Use the same built app, not the same TestClient or event loop.
        with asyncio.Runner() as runner:
            from rapis.testing import HTTPHeaders, _Protocol, _Scope

            barrier.wait(timeout=10)
            for i in range(500):
                n = offset * 1000 + i
                token = f"thread-{offset}"
                scope = _Scope(
                    "GET", "/error", f"n={n}", HTTPHeaders({"token": token})
                )
                proto = _Protocol(())
                runner.run(app.__rsgi__(scope, proto))
                response = proto.response
                assert response is not None
                assert response.status_code == (409 if n % 2 else 422)
                assert response.content == f"{n}:{token}:{n}".encode()

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(worker, range(4)))

    gc.collect()
    assert len(classes) == 2000
    assert all(ref() is None for ref in classes)


def test_shared_binder_preserves_equal_but_distinct_defaults() -> None:
    router = Router()
    first = "".join(["same", " default value", "!"])
    second = "".join(["same", " default value", "!"])
    assert first == second and first is not second

    def register(path: str, default: str) -> None:
        @router.get(path)
        async def handler(value: FromQuery[str] = default) -> bool:
            return value is default

    register("/first", first)
    register("/second", second)
    with TestClient(App(router)) as client:
        assert client.get("/first").json() is True
        assert client.get("/second").json() is True


def test_grouped_terminal_prefixes_keep_each_literal_segment() -> None:
    prefix = "/" + "x" * 513
    router = Router()

    def register(group: int, version: int) -> None:
        @router.get(f"{prefix}/g{group}/v{version}/{{name}}")
        async def handler(name: str) -> list[Any]:
            return [group, version, name]

    for group in range(8):
        for version in range(4):
            register(group, version)

    with TestClient(App(router)) as client:
        for group in range(8):
            for version in range(4):
                result = client.get(f"{prefix}/g{group}/v{version}/é")
                assert result.status_code == 200
                assert result.json() == [group, version, "é"]
        assert client.get(f"{prefix}/g1/v4/a").status_code == 404
        assert client.get(f"{prefix}/g1/v0/").status_code == 404
        wrong = "/" + "y" * 513
        assert client.get(f"{wrong}/g1/v0/a").status_code == 404


def test_inner_middleware_empty_response_with_and_without_binder() -> None:
    router = Router()
    seen = []

    async def middleware(handler: Handler, request: Request) -> Response:
        result = await handler(request)
        result.headers.append(("x-middleware", "yes"))
        return result

    router.middlewares.append(middleware)

    @router.get("/plain", status=202)
    async def plain() -> None:
        seen.append("plain")

    @router.get("/query")
    async def query(n: FromQuery[int]) -> None:
        seen.append(n)

    with TestClient(App(router)) as client:
        plain_response = client.get("/plain")
        assert (plain_response.status_code, plain_response.content) == (
            202,
            b"",
        )
        assert plain_response.headers["x-middleware"] == "yes"
        parsed_response = client.get("/query?n=7")
        assert (parsed_response.status_code, parsed_response.content) == (
            204,
            b"",
        )
        assert parsed_response.headers["x-middleware"] == "yes"
        assert client.get("/query?n=bad").status_code == 400
    assert seen == ["plain", 7]
