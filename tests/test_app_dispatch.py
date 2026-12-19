import asyncio
import gzip
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Annotated, NotRequired, TypedDict
from unittest.mock import Mock
from urllib.parse import urlencode

import msgspec
import pytest

from rapis import App, CORSMiddleware, GZipMiddleware, MsgSpecParser, Router
from rapis.exceptions import HTTPError
from rapis.responses import json_response
from rapis.types import Handler, HttpProtocol, Request, Response


class Proto:
    def __init__(self, body: bytes = b"") -> None:
        self.body = body
        self.status = 0
        self.headers: list[tuple[str, str]] = []
        self.payload = b""

    async def __call__(self) -> bytes:
        return self.body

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
) -> Proto:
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


def test_dict_return_is_json_200() -> None:
    router = Router()

    @router.get("/")
    async def handler() -> dict[str, str]:
        return {"ok": "true"}

    proto = call(App(router))
    assert proto.status == 200
    assert proto.headers == [("content-type", "application/json")]
    assert proto.payload == b'{"ok":"true"}'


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
    assert (proto.status, proto.headers) == (405, [("allow", "GET, POST")])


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
        [("allow", "DELETE, PATCH, PUT")],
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


def test_query_and_body_parsers_combine_arguments() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser()
    @MsgSpecParser("body", fields=("quantity",))
    async def total(price: int, quantity: int) -> int:
        return price * quantity

    proto = call(App(router), "POST", query="price=5", body=b'{"quantity":3}')
    assert (proto.status, proto.payload) == (200, b"15")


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


def test_outer_middleware_raised_error_is_mapped_without_cors() -> None:
    # контракт: мидлварь возвращает Response; бросок мимо CORS даёт статус
    # из маппинга на входе, но CORS-заголовков не будет
    router = Router()
    router.outer_middlewares.append(
        CORSMiddleware(allow_origins=["https://example.com"])
    )
    router.outer_middlewares.append(Raise())

    @router.get("/")
    async def handler() -> None: ...

    proto = call(App(router), headers={"origin": "https://example.com"})
    assert (proto.status, proto.payload) == (403, b'{"detail":"no"}')
    assert all(
        name != "access-control-allow-origin" for name, _ in proto.headers
    )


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

    proto = call(app, "OPTIONS", headers=headers)
    assert proto.status == 204
    assert proto.payload == b""
    assert dict(proto.headers) == {
        "access-control-allow-origin": "https://allowed.example",
        "access-control-allow-methods": "POST",
        "access-control-max-age": "42",
        "access-control-allow-headers": "content-type",
        "vary": "origin",
    }

    del headers["access-control-request-headers"]
    proto = call(app, "OPTIONS", headers=headers)
    assert proto.status == 204
    assert "access-control-allow-headers" not in dict(proto.headers)

    headers["origin"] = "https://other.example"
    proto = call(app, "OPTIONS", headers=headers)
    assert proto.status == 404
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
        ("HEAD", 200, [], b"body"),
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


@pytest.mark.parametrize("outer", [False, True])
@pytest.mark.parametrize("path", ["/struct", "/fields"])
def test_invalid_utf8_json_is_400(outer: bool, path: str) -> None:
    router = Router()
    if outer:
        router.outer_middlewares.append(PassThrough())

    @router.post("/struct")
    @MsgSpecParser("body")
    async def create(item: Item) -> str:
        return item.name

    @router.post("/fields")
    @MsgSpecParser("body")
    async def create_from_fields(name: str) -> str:
        return name

    app = App(router)
    invalid = call(app, "POST", path, body=b'{"name":"\xff"}')
    assert invalid.status == 400
    assert json.loads(invalid.payload) == {"detail": "JSON Decode Error"}

    valid = call(app, "POST", path, body=b'{"name":"caf\xc3\xa9"}')
    assert valid.status == 200
    assert json.loads(valid.payload) == "café"


@pytest.mark.parametrize(
    "value",
    [
        "2026-10-26T10:11:12\x00+05:00",
        "253402300800",
    ],
)
def test_invalid_datetime_query_is_400(value: str) -> None:
    router = Router()

    @router.get("/")
    @MsgSpecParser()
    async def handler(when: datetime) -> str:
        return when.isoformat()

    app = App(router)
    invalid = call(app, query=urlencode({"when": value}))
    assert invalid.status == 400
    assert "$.when" in json.loads(invalid.payload)["detail"]

    valid = call(app, query=urlencode({"when": "2026-10-26T10:11:12Z"}))
    assert valid.status == 200
    assert json.loads(valid.payload) == "2026-10-26T10:11:12+00:00"


def test_datetime_body_with_nul_is_400() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser("body")
    async def handler(when: datetime) -> str:
        return when.isoformat()

    app = App(router)
    invalid = call(app, "POST", body=b'{"when":"2026-10-26T10:11:12\\u0000Z"}')
    assert invalid.status == 400
    assert "$.when" in json.loads(invalid.payload)["detail"]

    valid = call(app, "POST", body=b'{"when":"2026-10-26T10:11:12Z"}')
    assert valid.status == 200
    assert json.loads(valid.payload) == "2026-10-26T10:11:12+00:00"


def test_invalid_epoch_path_is_400() -> None:
    router = Router()

    @router.get("/{when}")
    async def handler(when: datetime) -> str:
        return when.isoformat()

    app = App(router)
    invalid = call(app, path="/253402300800")
    assert invalid.status == 400
    assert "$.when" in json.loads(invalid.payload)["detail"]

    valid = call(app, path="/253402300799")
    assert valid.status == 200
    assert json.loads(valid.payload) == "9999-12-31T23:59:59+00:00"


@pytest.mark.parametrize(
    "duration", ["P106751991167301D", "P140737488355328D"]
)
def test_overflowing_duration_body_is_400(duration: str) -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser("body")
    async def handler(value: timedelta) -> float:
        return value.total_seconds()

    app = App(router)
    invalid = call(app, "POST", body=json.dumps({"value": duration}).encode())
    assert invalid.status == 400
    assert "$.value" in json.loads(invalid.payload)["detail"]

    valid = call(app, "POST", body=b'{"value":"P1D"}')
    assert valid.status == 200
    assert json.loads(valid.payload) == 86400


def test_unhashable_set_item_in_body_is_400() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser("body")
    async def handler(values: set) -> int:
        return len(values)

    app = App(router)
    invalid = call(app, "POST", body=b'{"values":[[1,2]]}')
    assert invalid.status == 400
    assert "$.values[0]" in json.loads(invalid.payload)["detail"]

    valid = call(app, "POST", body=b'{"values":[1,2,2]}')
    assert valid.status == 200
    assert json.loads(valid.payload) == 2


class GenericPayload[T](TypedDict):
    value: T


class IntegerPayload(GenericPayload[int]):
    label: str


def test_inherited_generic_typed_dict_body_validates_type() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser("body")
    async def handler(payload: IntegerPayload) -> IntegerPayload:
        return payload

    app = App(router)
    invalid = call(
        app, "POST", body=b'{"payload":{"value":"bad","label":"ok"}}'
    )
    assert invalid.status == 400
    assert "$.payload.value" in json.loads(invalid.payload)["detail"]

    valid = call(app, "POST", body=b'{"payload":{"value":7,"label":"ok"}}')
    assert valid.status == 200
    assert json.loads(valid.payload) == {"value": 7, "label": "ok"}


class OptionalPayload(TypedDict):
    value: Annotated[NotRequired[int], msgspec.Meta(ge=0)]


def test_typed_dict_outer_annotated_preserves_optional_and_constraint() -> (
    None
):
    router = Router()

    @router.post("/")
    @MsgSpecParser("body")
    async def handler(payload: OptionalPayload) -> OptionalPayload:
        return payload

    app = App(router)
    app.build()
    for payload in ({}, {"value": 0}):
        valid = call(
            app, "POST", body=json.dumps({"payload": payload}).encode()
        )
        assert valid.status == 200
        assert json.loads(valid.payload) == payload

    invalid = call(app, "POST", body=b'{"payload":{"value":-1}}')
    assert invalid.status == 400
    assert "$.payload.value" in json.loads(invalid.payload)["detail"]


@pytest.mark.parametrize("sign", [1, -1])
def test_json_serializer_keeps_utc_offset_sign_near_24_hours(
    sign: int,
) -> None:
    router = Router()
    offset = timedelta(hours=23, minutes=59, seconds=45) * sign
    value = datetime(2026, 1, 1, 12, tzinfo=timezone(offset))

    @router.get("/")
    async def handler() -> datetime:
        return value

    proto = call(App(router))
    assert proto.status == 200
    suffix = "+23:59" if sign == 1 else "-23:59"
    assert json.loads(proto.payload) == f"2026-01-01T12:00:00{suffix}"
