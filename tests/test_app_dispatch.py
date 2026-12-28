import asyncio
import functools
import gc
import gzip
import json
import logging
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import msgspec
import pytest

from rapis import (
    App,
    BodyParser,
    CORSMiddleware,
    FromCookie,
    FromHeader,
    FromQuery,
    GZipMiddleware,
    MsgSpecParser,
    QueryParser,
    Router,
)
from rapis.exceptions import HTTPError
from rapis.responses import internal_server_error, json_response
from rapis.types import (
    Handler,
    HttpProtocol,
    Param,
    Parser,
    ParserCallable,
    Request,
    Response,
    Serializer,
    SerializerCallable,
)


class Proto:
    def __init__(self, body: bytes = b"") -> None:
        self.body = body
        self.status = 0
        self.headers: list[tuple[str, str]] = []
        self.payload = b""

    async def __call__(self) -> bytes:
        return self.body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self.body:
            yield self.body

    def response_bytes(
        self, status: int, headers: list[tuple[str, str]], body: bytes
    ) -> None:
        self.status, self.headers, self.payload = status, headers, body


def call(
    app: App,
    method: str = "GET",
    path: str = "/",
    *,
    query: str = "",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    proto: Proto | None = None,
) -> Proto:
    if proto is None:
        proto = Proto(body)
    scope = SimpleNamespace(
        method=method,
        path=path,
        query_string=query,
        headers=headers or {},
    )
    asyncio.run(app.__rsgi__(scope, proto))
    return proto


def test_none_return_is_204() -> None:
    router = Router()

    @router.get("/")
    async def handler() -> None: ...

    proto = call(App(router))
    assert (proto.status, proto.headers, proto.payload) == (204, [], b"")


def test_rebuild_uses_current_outer_middleware() -> None:
    router = Router()

    @router.get("/")
    async def handler() -> None: ...

    async def middleware(next_handler: Handler, request: Request) -> Response:
        result = await next_handler(request)
        result.headers.append(("x-outer", "yes"))
        return result

    app = App(router)
    assert call(app).headers == []  # Lazy initial build.

    router.outer_middlewares.append(middleware)
    app.build()
    assert call(app).headers == [("x-outer", "yes")]

    router.outer_middlewares.clear()
    app.build()
    assert call(app).headers == []


def test_empty_response_is_fresh_and_preserves_status() -> None:
    router = Router()
    seen = []

    @router.get("/", status=202)
    async def accept(*, request: Request) -> None:
        seen.append(request.scope.method)

    app = App(router)
    first = call(app)
    first.headers.append(("x-request", "first"))
    second = call(app)
    assert seen == ["GET", "GET"]
    assert (second.status, second.headers, second.payload) == (202, [], b"")


@pytest.mark.parametrize("layer", ["direct", "inner", "outer", "both"])
def test_direct_request_can_read_body_and_query(layer: str) -> None:
    router = Router()
    if layer in ("inner", "both"):
        router.middlewares.append(PassThrough())
    if layer in ("outer", "both"):
        router.outer_middlewares.append(PassThrough())

    @router.post("/")
    async def echo(request: Request) -> Response:
        payload = await request.proto()
        return Response(201, [("x-id", request.query["id"])], payload)

    proto = call(App(router), "POST", query="id=a+b", body=b"data")
    assert (proto.status, proto.headers, proto.payload) == (
        201,
        [("x-id", "a b")],
        b"data",
    )


@pytest.mark.parametrize("inner", [False, True])
def test_wrapped_request_still_uses_keywords(inner: bool) -> None:
    router = Router()
    if inner:
        router.middlewares.append(PassThrough())

    async def handler(request: Request) -> Response:
        return Response(body=request.query["name"].encode())

    @router.get("/")
    @functools.wraps(handler)
    async def wrapper(**kwargs: Request) -> Response:
        return await handler(**kwargs)

    assert call(App(router), query="name=Alice").payload == b"Alice"


def test_custom_serializer_handles_response_and_none() -> None:
    class Custom(Serializer):
        def build(self, tp: Any, status: int) -> SerializerCallable:
            def render(value: Any) -> Response:
                assert type(value) is tp
                return Response(status, body=b"custom")

            return render

    router = Router()
    router.serializer = Custom()

    @router.get("/none", status=202)
    async def empty() -> None: ...

    @router.get("/{code}", status=201)
    async def response(code: int) -> Response:
        return Response(code)

    nested = Router()
    nested.middlewares.append(PassThrough())
    router.include_router(nested)

    @nested.get("/request", status=203)
    async def direct(req: Request) -> Response:
        return Response(200, body=req.scope.method.encode())

    app = App(router)
    for path, status in [("/none", 202), ("/204", 201), ("/request", 203)]:
        proto = call(app, path=path)
        assert (proto.status, proto.payload) == (status, b"custom")


def test_dict_return_is_json_200() -> None:
    router = Router()

    @router.get("/")
    async def handler() -> dict[str, str]:
        return {"ok": "true"}

    proto = call(App(router))
    assert proto.status == 200
    assert proto.headers == [("content-type", "application/json")]
    assert proto.payload == b'{"ok":"true"}'


def test_json_result_released_before_protocol_send() -> None:
    class Payload(dict[str, str]):
        pass

    refs: list[weakref.ReferenceType[Payload]] = []

    class CheckingProto(Proto):
        def response_bytes(
            self, status: int, headers: list[tuple[str, str]], body: bytes
        ) -> None:
            gc.collect()
            assert refs[0]() is None
            super().response_bytes(status, headers, body)

    router = Router()

    @router.get("/")
    async def handler() -> dict[str, str]:
        result = Payload(message="ok")
        refs.append(weakref.ref(result))
        return result

    proto = call(App(router), proto=CheckingProto())
    assert (proto.status, proto.payload) == (200, b'{"message":"ok"}')


def test_int_path_param_is_converted_and_checked() -> None:
    router = Router()

    @router.get("/items/{item_id}")
    async def item(item_id: int) -> dict[str, int]:
        return {"id": item_id}

    app = App(router)
    assert call(app, path="/items/7").payload == b'{"id":7}'
    proto = call(app, path="/items/abc")
    assert proto.status == 400
    assert isinstance(json.loads(proto.payload)["detail"], str)


def test_unknown_path_is_404() -> None:
    proto = call(App(Router()), path="/nope")
    assert (proto.status, proto.payload) == (404, b'{"detail":"Not Found"}')


def test_method_not_allowed_lists_allowed_methods() -> None:
    router = Router()

    @router.get("/x")
    async def get_x() -> None: ...

    @router.post("/x")
    async def post_x() -> None: ...

    proto = call(App(router), "DELETE", "/x")
    assert (proto.status, proto.headers) == (
        405,
        [("allow", "GET, HEAD, OPTIONS, POST")],
    )


def test_crud_shortcuts_dispatch_on_the_same_path() -> None:
    router = Router()
    path = "/items/{item_id}"
    removed_ids: list[int] = []

    @router.put(path, status=201)
    @MsgSpecParser("body")
    async def replace(item_id: int, name: str) -> dict[str, int | str]:
        return {"replaced": item_id, "name": name}

    @router.patch(path, status=202)
    @MsgSpecParser("body")
    async def update(item_id: int, name: str) -> dict[str, int | str]:
        return {"updated": item_id, "name": name}

    @router.delete(path)
    async def remove(item_id: int) -> None:
        removed_ids.append(item_id)

    app = App(router)
    headers = {"content-type": "application/json"}
    body = b'{"name":"new"}'
    replaced = call(app, "PUT", "/items/7", body=body, headers=headers)
    assert (replaced.status, replaced.payload) == (
        201,
        b'{"replaced":7,"name":"new"}',
    )
    updated = call(app, "PATCH", "/items/7", body=body, headers=headers)
    assert (updated.status, updated.payload) == (
        202,
        b'{"updated":7,"name":"new"}',
    )
    deleted = call(app, "DELETE", "/items/7")
    assert (deleted.status, deleted.payload) == (204, b"")
    assert removed_ids == [7]
    denied = call(app, "GET", "/items/7")
    assert (denied.status, denied.headers) == (
        405,
        [("allow", "DELETE, OPTIONS, PATCH, PUT")],
    )


def test_star_method_accepts_any_method() -> None:
    router = Router()

    @router.route("/any")
    async def any_method() -> None: ...

    assert call(App(router), "PATCH", "/any").status == 204


def test_query_parser_binds_keyword_only_arguments_per_request() -> None:
    router = Router()
    router.parser = MsgSpecParser()

    @router.get("/")
    async def add(a: int, *, b: int = 1) -> int:
        return a + b

    app = App(router)
    assert call(app, query="b=4&a=3").payload == b"7"
    assert call(app, query="a=8").payload == b"9"


def test_keyword_only_request_path_and_query_return_response() -> None:
    router = Router()

    @router.get("/{item}")
    @MsgSpecParser()
    async def get(*, request: Request, item: int, q: str = "all") -> Response:
        assert request.path_params == {"item": str(item)}
        assert "item" not in request.query
        return Response(201, body=f"{item}/{q}".encode())

    app = App(router)
    for query, want in [
        ("q=one&q=two+words&extra=42", b"7/two words"),
        ("q=", b"7/"),
        ("", b"7/all"),
    ]:
        proto = call(app, path="/7", query=query)
        assert (proto.status, proto.payload) == (201, want)


def test_combining_parsers_does_not_mutate_shared_results() -> None:
    shared = {"a": 5}

    class Fixed(Parser):
        fields = ("a",)
        needs_body = False

        def build(self, params: list[Param]) -> ParserCallable:
            assert [p.name for p in params] == ["a"]
            return lambda _req: shared

    router = Router()

    @router.get("/")
    @MsgSpecParser()
    @Fixed()
    async def add(a: int, b: int = 2) -> int:
        return a + b

    app = App(router)
    assert call(app, query="b=4").payload == b"9"
    assert call(app).payload == b"7"
    assert shared == {"a": 5}


def test_query_and_body_parsers_combine_arguments() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser()
    @MsgSpecParser("body", fields=("quantity",))
    async def total(price: int, quantity: int) -> int:
        return price * quantity

    proto = call(App(router), "POST", query="price=5", body=b'{"quantity":3}')
    assert (proto.status, proto.payload) == (200, b"15")


def test_body_parser_runs_for_response_handlers() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser("body")
    async def create(*, value: str) -> Response:
        return Response(201, body=value.encode())

    app = App(router)
    proto = call(app, "POST", body=b'{"value":"ok"}')
    assert (proto.status, proto.payload) == (201, b"ok")
    assert call(app, "POST", body=b"{}").status == 400


def test_body_parser_validates_before_empty_response() -> None:
    router = Router()
    seen = []

    @router.post("/", status=202)
    @MsgSpecParser("body")
    async def accept(*, count: int) -> None:
        seen.append(count)

    app = App(router)
    assert call(app, "POST", body=b'{"count":3}').status == 202
    assert call(app, "POST", body=b"{}").status == 400
    assert seen == [3]


def test_query_validation_error_is_400() -> None:
    router = Router()

    @router.get("/")
    @MsgSpecParser()
    async def handler(q: int = 0) -> None: ...

    proto = call(App(router), query="q=abc")
    assert proto.status == 400
    assert isinstance(json.loads(proto.payload)["detail"], str)


class Item(msgspec.Struct):
    name: str


def test_bad_json_body_is_400() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser(source="body")
    async def create(item: Item) -> None: ...

    proto = call(App(router), "POST", "/", body=b"{")
    assert (proto.status, proto.payload) == (
        400,
        b'{"detail":"JSON Decode Error"}',
    )


def test_http_error_becomes_its_status_and_detail() -> None:
    router = Router()

    @router.get("/")
    async def handler() -> None:
        raise HTTPError(409, "conflict")

    proto = call(App(router))
    assert (proto.status, proto.payload) == (409, b'{"detail":"conflict"}')


def test_custom_exception_handler_matches_by_mro() -> None:
    router = Router()

    @router.get("/")
    async def handler() -> None:
        raise KeyError("missing")

    def lookup_error(_exc: LookupError, _req: Request) -> Response:
        return json_response({"detail": "custom"}, 422)

    app = App(router, exception_handlers={LookupError: lookup_error})
    proto = call(app)
    assert (proto.status, proto.payload) == (422, b'{"detail":"custom"}')
    app.exception_handlers[LookupError] = lambda _exc, _req: Response(409)
    assert call(app).status == 422
    app.build()
    assert call(app).status == 409


def test_exception_cache_respects_a_changed_mro() -> None:
    class FirstError(Exception): ...

    class SecondError(Exception): ...

    class AdapterError(FirstError): ...

    router = Router()

    @router.get("/")
    async def handler() -> None:
        raise AdapterError

    app = App(
        router,
        exception_handlers={
            FirstError: lambda _exc, _req: Response(409),
            SecondError: lambda _exc, _req: Response(422),
        },
    )
    assert call(app).status == 409
    AdapterError.__bases__ = (SecondError,)
    assert call(app).status == 422


def test_serializer_setup_precedes_body_limit_selection() -> None:
    class Deferred(BodyParser):
        max_body_size: int | None = None

    parser = Deferred()

    class Configure(Serializer):
        def build(self, tp: Any, status: int) -> SerializerCallable:
            assert tp is int
            parser.max_body_size = 3
            return lambda value: Response(status, body=str(value).encode())

    router = Router()

    @router.post("/")
    @Configure()
    @parser
    async def handler(a: int) -> int:
        return a

    assert call(App(router), "POST", body=b'{"a":42}').status == 413


@pytest.mark.parametrize("outer", [False, True])
def test_custom_callbacks_keep_coroutine_error_boundary(
    outer: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    class First(Serializer):
        def build(self, tp: Any, status: int) -> SerializerCallable:
            assert tp == list[Response] and status == 200
            return lambda values: next(iter(values))

    class Exhausted(Parser):
        fields = None
        needs_body = False

        def build(self, params: list[Param]) -> ParserCallable:
            assert [p.name for p in params] == ["value"]
            return lambda _req: next(iter(()))

    router = Router()
    if outer:
        router.outer_middlewares.append(PassThrough())

    @router.get("/render")
    @First()
    async def render() -> list[Response]:
        return []

    @router.get("/parse")
    @Exhausted()
    async def parse(value: int) -> int:
        return value

    overridden = QueryParser()
    monkeypatch.setattr(overridden, "build", Exhausted().build)

    @router.get("/override")
    @overridden
    async def override(value: int) -> int:
        return value

    _check_exhausted(router, "/render", "/parse", "/override")


@pytest.mark.parametrize("outer", [False, True])
def test_default_factories_keep_coroutine_error_boundary(outer: bool) -> None:
    router = Router()
    if outer:
        router.outer_middlewares.append(PassThrough())

    def exhausted() -> str:
        return next(iter(()))

    default = msgspec.field(default_factory=exhausted)

    @router.get("/query")
    async def query(q: FromQuery[str] = default) -> str:
        return q

    @router.get("/cookie")
    async def cookie(q: FromCookie[str] = default) -> str:
        return q

    @router.get("/header")
    async def header(q: FromHeader[str] = default) -> str:
        return q

    _check_exhausted(router, "/query", "/cookie", "/header")


def _check_exhausted(router: Router, *paths: str) -> None:
    def handle(exc: RuntimeError, _req: Request) -> Response:
        assert isinstance(exc.__cause__, StopIteration)
        return Response(422)

    app = App(
        router,
        exception_handlers={
            RuntimeError: handle,
            StopIteration: lambda _exc, _req: Response(409),
        },
    )
    for path in paths:
        assert call(app, path=path).status == 422


def test_error_mapping_has_request_and_releases_temporary_types() -> None:
    router = Router()
    seen: list[weakref.ReferenceType[type[LookupError]]] = []

    @router.get("/")
    async def handler() -> None:
        class TemporaryError(LookupError):
            pass

        seen.append(weakref.ref(TemporaryError))
        raise TemporaryError

    def handle(_exc: LookupError, req: Request) -> Response:
        return Response(409, body=req.query["name"].encode())

    app = App(router, exception_handlers={LookupError: handle})
    proto = call(app, query="name=conflict")
    assert (proto.status, proto.payload) == (409, b"conflict")
    gc.collect()
    assert seen[0]() is None


def test_failed_exception_handler_logs_the_mapping_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = Router()

    class MappingError(ValueError):
        def __bool__(self) -> bool:
            return False

        def __getattribute__(self, name: str) -> Any:
            if name == "__traceback__":
                raise ValueError("unavailable")
            return super().__getattribute__(name)

    @router.get("/")
    async def handler() -> None:
        raise LookupError

    def broken(_exc: LookupError, _req: Request) -> Response:
        raise MappingError("error while rendering")

    proto = call(App(router, exception_handlers={LookupError: broken}))
    assert (proto.status, proto.payload) == (500, b"Internal Server Error")
    [record] = [r for r in caplog.records if r.name == "rapis"]
    assert record.exc_info
    assert record.exc_info[0] is MappingError


def test_internal_server_error_is_a_fresh_response(
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = internal_server_error()
    first.headers.append(("x-test", "first"))
    with caplog.at_level(logging.ERROR, logger="rapis"):
        second = internal_server_error()
    assert (second.status, second.headers, second.body) == (
        500,
        [],
        b"Internal Server Error",
    )
    assert not caplog.records


def test_unhandled_error_is_500_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = Router()

    @router.get("/")
    async def handler() -> None:
        raise RuntimeError("boom")

    with caplog.at_level(logging.ERROR, logger="rapis"):
        proto = call(App(router))

    assert (proto.status, proto.payload) == (500, b"Internal Server Error")
    [record] = [r for r in caplog.records if r.name == "rapis"]
    assert record.getMessage() == "unhandled error"
    assert record.exc_info is not None
    assert record.exc_info[0] is RuntimeError


def test_route_middleware_errors_are_mapped() -> None:
    class Forbid:
        async def __call__(
            self,
            handler: Handler,  # noqa: ARG002
            request: Request,  # noqa: ARG002
        ) -> Response:
            raise HTTPError(403, "no")

    router = Router()
    router.middlewares.append(Forbid())

    @router.get("/")
    async def handler() -> None: ...

    proto = call(App(router))
    assert (proto.status, proto.payload) == (403, b'{"detail":"no"}')


class Raise:
    async def __call__(
        self,
        handler: Handler,  # noqa: ARG002
        request: Request,  # noqa: ARG002
    ) -> Response:
        raise HTTPError(403, "no")


class Deny:
    async def __call__(
        self,
        handler: Handler,  # noqa: ARG002
        request: Request,  # noqa: ARG002
    ) -> Response:
        return json_response({"detail": "no"}, 401)


class Crash:
    async def __call__(
        self,
        handler: Handler,  # noqa: ARG002
        request: Request,  # noqa: ARG002
    ) -> Response:
        raise RuntimeError("boom")


def test_outer_middleware_raised_error_is_mapped_with_cors() -> None:
    router = Router()
    router.outer_middlewares.append(
        CORSMiddleware(allow_origins=["https://example.com"])
    )
    router.outer_middlewares.append(Raise())

    @router.get("/")
    async def handler() -> None: ...

    proto = call(App(router), headers={"origin": "https://example.com"})
    assert (proto.status, proto.payload) == (403, b'{"detail":"no"}')
    assert (
        "access-control-allow-origin",
        "https://example.com",
    ) in proto.headers


def test_outer_middleware_returned_error_gets_cors() -> None:
    router = Router()
    router.outer_middlewares.append(
        CORSMiddleware(allow_origins=["https://example.com"])
    )
    router.outer_middlewares.append(Deny())

    @router.get("/")
    async def handler() -> None: ...

    proto = call(App(router), headers={"origin": "https://example.com"})
    assert (proto.status, proto.payload) == (401, b'{"detail":"no"}')
    cors = ("access-control-allow-origin", "https://example.com")
    assert cors in proto.headers


def test_outer_middleware_unmapped_exception_is_500_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = Router()
    router.outer_middlewares.append(Crash())

    @router.get("/")
    async def handler() -> None: ...

    with caplog.at_level(logging.ERROR, logger="rapis"):
        proto = call(App(router))

    assert (proto.status, proto.payload) == (500, b"Internal Server Error")
    assert any(r.getMessage() == "unhandled error" for r in caplog.records)


def test_outer_cors_decorates_error_responses() -> None:
    router = Router()

    @router.get("/boom")
    async def boom() -> None:
        raise HTTPError(409, "conflict")

    router.outer_middlewares.append(
        CORSMiddleware(allow_origins=["https://example.com"])
    )
    app = App(router)
    origin = {"origin": "https://example.com"}
    cors = ("access-control-allow-origin", "https://example.com")

    boom_proto = call(app, path="/boom", headers=origin)
    assert boom_proto.status == 409
    assert cors in boom_proto.headers

    missing = call(app, path="/missing", headers=origin)
    assert missing.status == 404
    assert cors in missing.headers


class PassThrough:
    async def __call__(self, handler: Handler, request: Request) -> Response:
        return await handler(request)


@pytest.mark.parametrize("outer", [False, True], ids=["plain", "outer"])
def test_mapping_is_the_same_with_and_without_outer(outer: bool) -> None:
    router = Router()
    if outer:
        router.outer_middlewares.append(PassThrough())

    @router.get("/ok")
    async def ok() -> None: ...

    @router.get("/http")
    async def http() -> None:
        raise HTTPError(409, "conflict")

    @router.get("/crash")
    async def crash() -> None:
        raise RuntimeError("boom")

    app = App(router)
    assert call(app, path="/ok").status == 204
    assert call(app, path="/http").payload == b'{"detail":"conflict"}'
    assert call(app, path="/missing").payload == b'{"detail":"Not Found"}'
    assert call(app, path="/crash").status == 500


def test_empty_state_keeps_its_identity_within_one_request() -> None:
    request = Request(SimpleNamespace(), Mock(spec=HttpProtocol))
    state = request.state
    assert request.state is state
    state["user"] = "alice"
    assert request.state["user"] == "alice"
    assert Request(SimpleNamespace(), Mock(spec=HttpProtocol)).state == {}
    state.clear()
    assert request.state is state


def test_request_state_can_be_supplied_and_replaced() -> None:
    scope, proto = SimpleNamespace(), Mock(spec=HttpProtocol)
    state = {"user": "alice"}
    request = Request(scope, proto, state=state)
    assert request.state is state
    assert Request(scope, proto, {}, state).state is state
    request.state = {}
    assert request.state == {}
    assert state == {"user": "alice"}


def test_nested_routes_inherit_parser_and_middleware() -> None:
    class ProvideLabel:
        provides = ("label",)

        async def __call__(
            self, handler: Handler, request: Request
        ) -> Response:
            request.state["label"] = "parent"
            return await handler(request)

    root = Router(prefix="/api")
    root.parser = MsgSpecParser()
    root.middlewares.append(ProvideLabel())
    nested = Router(prefix="/items")
    root.include_router(nested)

    @nested.get("/{item_id}")
    async def item(
        request: Request, item_id: int, label: str, limit: int
    ) -> dict[str, int | str]:
        return {
            "method": request.scope.method,
            "item": item_id,
            "label": label,
            "limit": limit,
        }

    proto = call(App(root), path="/api/items/7", query="limit=2")
    assert proto.status == 200
    assert json.loads(proto.payload) == {
        "method": "GET",
        "item": 7,
        "label": "parent",
        "limit": 2,
    }


def test_state_binding_only_exposes_declared_arguments() -> None:
    class ProvideState:
        provides = ("a", "b", "extra")

        async def __call__(
            self, handler: Handler, request: Request
        ) -> Response:
            request.state.update(a=1, b=2, extra=3)
            return await handler(request)

    router = Router()
    router.middlewares.append(ProvideState())

    @router.get("/")
    async def total(*, a: int, b: int, bonus: int = 4) -> int:
        return a + b + bonus

    assert call(App(router)).payload == b"7"


@pytest.mark.parametrize(
    ("body", "want"),
    [(b"", {"quantity": 3}), (b'{"quantity":7}', {"quantity": 7})],
)
def test_body_parser_binds_explicit_fields(
    body: bytes, want: dict[str, int]
) -> None:
    router = Router()

    @router.post("/", status=201)
    @MsgSpecParser("body", fields=("quantity",))
    async def create(quantity: int = 3) -> dict[str, int]:
        return {"quantity": quantity}

    proto = call(App(router), "POST", body=body)
    assert proto.status == 201
    assert json.loads(proto.payload) == want


@pytest.mark.parametrize(
    ("body", "want"),
    [(b"", {"quantity": 3}), (b'{"quantity":7}', {"quantity": 7})],
)
def test_struct_body_uses_default_only_when_empty(
    body: bytes, want: dict[str, int]
) -> None:
    class Payload(msgspec.Struct):
        quantity: int

    router = Router()

    @router.post("/")
    @MsgSpecParser("body")
    async def create(payload: Payload = Payload(3)) -> dict[str, int]:
        return {"quantity": payload.quantity}

    proto = call(App(router), "POST", body=body)
    assert proto.status == 200
    assert json.loads(proto.payload) == want


def test_cors_preflight_echoes_headers_and_respects_origin() -> None:
    router = Router()
    router.outer_middlewares.append(
        CORSMiddleware(("https://allowed.example",), ("POST",), 42)
    )
    app = App(router)
    headers = {
        "origin": "https://allowed.example",
        "access-control-request-method": "POST",
        "access-control-request-headers": "content-type",
    }

    assert call(app, "POST", headers=headers).status == 404
    proto = call(app, "OPTIONS", headers=headers)
    assert proto.status == 204
    assert proto.payload == b""
    assert dict(proto.headers) == {
        "access-control-allow-origin": "https://allowed.example",
        "access-control-allow-methods": "POST",
        "access-control-max-age": "42",
        "access-control-allow-headers": "content-type",
        "vary": (
            "origin, access-control-request-method, "
            "access-control-request-headers"
        ),
    }

    del headers["access-control-request-headers"]
    proto = call(app, "OPTIONS", headers=headers)
    assert proto.status == 204
    assert "access-control-allow-headers" not in dict(proto.headers)

    headers["origin"] = "https://other.example"
    proto = call(app, "OPTIONS", headers=headers)
    assert proto.status == 400
    assert "access-control-allow-origin" not in dict(proto.headers)


def test_explicit_and_unannotated_responses_are_not_reencoded() -> None:
    router = Router()

    @router.get("/typed")
    async def typed() -> Response:
        return Response(202, [("x-test", "raw")], b"raw")

    @router.get("/inferred")
    async def inferred():  # noqa: ANN202
        return Response(202, [("x-test", "raw")], b"raw")

    @router.get("/json")
    async def json_body():  # noqa: ANN202
        return {"raw": False}

    app = App(router)
    for path in ("/typed", "/inferred"):
        proto = call(app, path=path)
        assert (proto.status, proto.headers, proto.payload) == (
            202,
            [("x-test", "raw")],
            b"raw",
        )
    proto = call(app, path="/json")
    assert (proto.status, proto.payload) == (200, b'{"raw":false}')


def test_float_path_parameter_uses_typed_conversion() -> None:
    router = Router()

    @router.get("/{value}")
    async def handler(value: float) -> dict[str, float]:
        return {"value": value}

    app = App(router)
    proto = call(app, path="/2.5")
    assert proto.status == 200
    assert json.loads(proto.payload) == {"value": 2.5}
    assert call(app, path="/not-a-float").status == 400


def test_gzip_middleware_compresses_serialized_json() -> None:
    router = Router()
    router.middlewares.append(GZipMiddleware())
    data = {"message": "a" * 1000}

    @router.get("/")
    async def handler() -> dict[str, str]:
        return data

    app = App(router)
    compressed = call(app, headers={"accept-encoding": "gzip, br"})
    plain = call(app)
    assert compressed.status == plain.status == 200
    assert json.loads(plain.payload) == data
    assert gzip.decompress(compressed.payload) == plain.payload
    assert dict(compressed.headers) == {
        "content-type": "application/json",
        "content-encoding": "gzip",
        "content-length": str(len(compressed.payload)),
        "vary": "Accept-Encoding",
    }
    assert dict(plain.headers)["vary"] == "Accept-Encoding"
    assert "content-encoding" not in dict(plain.headers)


@pytest.mark.parametrize(
    ("accept_encoding", "compressed"),
    [
        ("gzip;q=0, *;q=1", False),
        ("*;q=0", False),
        ("*;q=1", True),
        ("*;q=1, gzip;q=0", False),
        ("gzip;q=0, gzip;q=0.2", True),
        ("gzip, gzip;q=0", True),
        ("br", False),
        ("xgzip", False),
        ("gzip;q=2", False),
        ("gzip;q=invalid", False),
        ("gzip;foo=1", False),
        ("gzip;q=nan", False),
        ("gzip;q=0.1", True),
        ("GZIP; Q = 0.1", True),
        ("br, *;q=0.25", True),
    ],
)
def test_gzip_negotiates_accept_encoding(
    accept_encoding: str, compressed: bool
) -> None:
    router = Router()
    router.outer_middlewares.append(GZipMiddleware(minimum_size=4))

    @router.get("/")
    async def handler() -> Response:
        return Response(body=b"data")

    proto = call(App(router), headers={"accept-encoding": accept_encoding})
    headers = dict(proto.headers)
    assert headers["vary"] == "Accept-Encoding"
    if compressed:
        assert headers["content-encoding"] == "gzip"
        assert gzip.decompress(proto.payload) == b"data"
    else:
        assert "content-encoding" not in headers
        assert proto.payload == b"data"


@pytest.mark.parametrize(
    ("method", "status", "headers", "body"),
    [
        ("GET", 200, [], b"abc"),
        ("GET", 200, [], b""),
        ("GET", 103, [], b"body"),
        ("GET", 204, [], b"body"),
        ("GET", 205, [], b"body"),
        ("GET", 206, [], b"body"),
        ("GET", 304, [], b"body"),
        ("GET", 200, [("Content-Encoding", "br")], b"body"),
        ("GET", 200, [("Content-Range", "bytes 0-3/10")], b"body"),
        ("GET", 200, [("Cache-Control", "public, No-Transform")], b"body"),
        ("GET", 200, [("Content-Type", "Text/Event-Stream; x=y")], b"body"),
        ("GET", 200, [("Content-Digest", "sha-256=:abcd:")], b"body"),
    ],
)
def test_gzip_leaves_ineligible_responses_unchanged(
    method: str, status: int, headers: list[tuple[str, str]], body: bytes
) -> None:
    router = Router()
    router.outer_middlewares.append(GZipMiddleware(minimum_size=4))

    @router.route("/", methods=["GET", "HEAD"])
    async def handler() -> Response:
        return Response(status, headers, body)

    proto = call(App(router), method, headers={"accept-encoding": "gzip"})
    # The gzip middleware leaves the content alone; the response sender
    # then suppresses bodies forbidden by the response status.
    assert "content-encoding" not in dict(proto.headers)
    if status < 200 or status in (204, 205, 304):
        assert (proto.status, proto.payload) == (status, b"")
        expected = [("content-length", "0")] if status == 205 else []
        assert proto.headers == expected
    else:
        assert (proto.status, proto.headers, proto.payload) == (
            status,
            headers,
            body,
        )


@pytest.mark.parametrize(
    ("vary", "extra_vary"),
    [
        ("Origin", ["Accept-Encoding"]),
        ("Origin, accept-encoding", []),
        ("*", []),
    ],
)
def test_gzip_preserves_vary_and_does_not_mutate_shared_response(
    vary: str, extra_vary: list[str]
) -> None:
    router = Router()
    router.middlewares.append(GZipMiddleware(minimum_size=4))
    shared = Response(
        201,
        [("Vary", vary), ("Content-Length", "4"), ("ETag", '"v1"')],
        b"data",
    )

    @router.get("/")
    async def handler() -> Response:
        return shared

    app = App(router)
    compressed = call(app, headers={"accept-encoding": "gzip"})
    plain = call(app)
    headers = {name.lower(): value for name, value in compressed.headers}
    assert compressed.status == plain.status == 201
    assert gzip.decompress(compressed.payload) == plain.payload == b"data"
    assert headers["content-length"] == str(len(compressed.payload))
    assert headers["etag"] == 'W/"v1"'
    assert dict(plain.headers)["ETag"] == '"v1"'
    assert [v for k, v in compressed.headers if k.lower() == "vary"] == [
        vary,
        *extra_vary,
    ]
    assert shared.headers == [
        ("Vary", vary),
        ("Content-Length", "4"),
        ("ETag", '"v1"'),
    ]
    assert shared.body == b"data"


@pytest.mark.parametrize(
    ("minimum_size", "compresslevel"), [(-1, 5), (1, -1), (1, 10)]
)
def test_gzip_rejects_invalid_configuration(
    minimum_size: int, compresslevel: int
) -> None:
    with pytest.raises(ValueError, match="minimum_size|compresslevel"):
        GZipMiddleware(minimum_size, compresslevel)


@pytest.mark.parametrize("level", [0, 9])
def test_gzip_preserves_weak_etag_and_matches_level_limits(level: int) -> None:
    router = Router()
    router.middlewares.append(GZipMiddleware(0, level))

    @router.get("/")
    async def handler() -> Response:
        return Response(
            200, [("etag", 'W/"v1"'), ("cache-control", "public")], b"abc"
        )

    proto = call(App(router), headers={"accept-encoding": "gzip"})
    assert dict(proto.headers)["etag"] == 'W/"v1"'
    assert proto.payload == gzip.compress(b"abc", level, mtime=0)


def test_gzip_reads_repeated_accept_encoding_fields() -> None:
    class RequestHeaders(dict[str, str]):
        def get_all(self, name: str) -> list[str]:
            assert name == "accept-encoding"
            return ["br", "gzip"]

    router = Router()
    router.middlewares.append(GZipMiddleware(minimum_size=4))

    @router.get("/")
    async def handler() -> Response:
        return Response(body=b"data")

    proto = call(
        App(router), headers=RequestHeaders({"accept-encoding": "br"})
    )
    assert gzip.decompress(proto.payload) == b"data"


def test_path_binding_preserves_kwargs_order_and_request_state() -> None:
    router = Router()
    seen: list[tuple[str, ...]] = []
    after: list[dict[str, str]] = []

    class Observe:
        async def __call__(
            self, handler: Handler, request: Request
        ) -> Response:
            response = await handler(request)
            after.append(request.path_params.copy())
            return response

    router.outer_middlewares.append(Observe())

    def observe(
        func: Callable[..., Awaitable[Response]],
    ) -> Callable[..., Awaitable[Response]]:
        @functools.wraps(func)
        async def wrapped(**kwargs: str) -> Response:
            seen.append(tuple(kwargs))
            kwargs["x"] = "changed"
            return await func(**kwargs)

        return wrapped

    @router.get("/same/{x}/{y}")
    @observe
    async def same(*, x: str, y: str) -> Response:
        return Response(body=f"{x}/{y}".encode())

    @router.get("/reverse/{x}/{y}")
    @observe
    async def reverse(*, y: str, x: str) -> Response:
        return Response(body=f"{x}/{y}".encode())

    app = App(router)
    assert call(app, path="/same/a/b").payload == b"changed/b"
    assert call(app, path="/reverse/a/b").payload == b"changed/b"
    assert seen == [("x", "y"), ("y", "x")]
    assert after == [{"x": "a", "y": "b"}] * 2


def test_path_binding_filters_inner_middleware_changes() -> None:
    router = Router()

    class Mutate:
        async def __call__(
            self, handler: Handler, request: Request
        ) -> Response:
            request.path_params["x"] = "changed"
            request.path_params["extra"] = "not a handler argument"
            return await handler(request)

    router.middlewares.append(Mutate())

    @router.get("/{x}")
    async def item(x: str) -> Response:
        return Response(body=x.encode())

    assert call(App(router), path="/original").payload == b"changed"
