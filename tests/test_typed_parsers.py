import asyncio
import functools
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from types import SimpleNamespace
from typing import Annotated, get_origin

import msgspec
import pytest

from rapis import (
    App,
    BodyParser,
    BuildError,
    CookieParser,
    FromBody,
    FromCookie,
    FromHeader,
    FromQuery,
    Handler,
    HeaderParser,
    MsgSpecParser,
    MultipartParser,
    Param,
    Parser,
    QueryParser,
    Request,
    Response,
    Router,
)


class Proto:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.status = 0
        self.payload = b""

    async def __call__(self) -> bytes:
        return self.body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body

    def response_bytes(
        self, status: int, _headers: list[tuple[str, str]], body: bytes
    ) -> None:
        self.status, self.payload = status, body


class Headers(dict[str, str]):
    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        super().__init__(pairs)
        self.pairs = pairs

    def items(self) -> list[tuple[str, str]]:  # noqa: A003
        return self.pairs


class FirstValueHeaders(Headers):
    """Mapping-style items() exposes only one value; get_all preserves all."""

    def items(self) -> list[tuple[str, str]]:
        first: dict[str, str] = {}
        for key, value in self.pairs:
            first.setdefault(key.lower(), value)
        return list(first.items())

    def get_all(self, key: str) -> list[str]:
        return [v for k, v in self.pairs if k.lower() == key.lower()]


def call(
    app: App,
    *,
    path: str = "/",
    method: str = "GET",
    query: str = "",
    body: bytes = b"",
    headers: list[tuple[str, str]] | None = None,
    header_type: type[Headers] = Headers,
) -> tuple[int, bytes]:
    proto = Proto(body)
    scope = SimpleNamespace(
        path=path,
        method=method,
        query_string=query,
        headers=header_type(headers or []),
    )
    asyncio.run(app.__rsgi__(scope, proto))
    return proto.status, proto.payload


def test_annotated_query_and_path_constraints() -> None:
    router = Router()

    @router.get("/{id_}")
    @MsgSpecParser()
    async def handler(
        id_: Annotated[int, msgspec.Meta(ge=1)],
        limit: Annotated[int, msgspec.Meta(ge=1, le=10)],
    ) -> dict[str, int]:
        return {"id": id_, "limit": limit}

    app = App(router)
    assert call(app, path="/1", query="limit=3") == (
        200,
        b'{"id":1,"limit":3}',
    )
    assert call(app, path="/0", query="limit=3")[0] == 400
    assert call(app, path="/1", query="limit=0")[0] == 400
    assert call(app, path="/1", query="limit=11")[0] == 400


@pytest.mark.parametrize(
    ("body", "expected"),
    [(b'{"value":null}', b"null"), (b'{"value":7}', b"7")],
)
def test_nullable_single_body_parameter(body: bytes, expected: bytes) -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser("body")
    async def handler(value: int | None) -> int | None:
        return value

    app = App(router)
    assert call(app, method="POST", body=body) == (200, expected)
    assert call(app, method="POST", body=b'{"value":"no"}')[0] == 400
    assert call(app, method="POST", body=b"{}")[0] == 400


def test_single_collection_and_annotated_body_parameters() -> None:
    router = Router()

    @router.post("/items")
    @MsgSpecParser("body")
    async def items(
        values: Annotated[list[int], msgspec.Meta(min_length=2)],
    ) -> list[int]:
        return values

    class Item(msgspec.Struct):
        name: Annotated[str, msgspec.Meta(min_length=1)]

    @router.post("/item")
    @MsgSpecParser("body")
    async def item(
        value: Annotated[Item, msgspec.Meta(description="an item")],
    ) -> str:
        return value.name

    app = App(router)
    assert call(
        app, method="POST", path="/items", body=b'{"values":[1,2]}'
    ) == (200, b"[1,2]")
    assert (
        call(app, method="POST", path="/items", body=b'{"values":[1]}')[0]
        == 400
    )
    assert call(app, method="POST", path="/item", body=b'{"name":"a"}') == (
        200,
        b'"a"',
    )
    assert (
        call(app, method="POST", path="/item", body=b'{"name":""}')[0] == 400
    )


def test_query_collections_preserve_order_and_scalar_view() -> None:
    router = Router()

    @router.get("/")
    @MsgSpecParser()
    async def handler(
        request: Request,
        tag: list[str],
        count: int,
        pair: tuple[int, int],
        nums: list[int] | None = None,
    ) -> dict:
        return {
            "tag": tag,
            "count": count,
            "pair": pair,
            "nums": nums,
            "query": request.query,
        }

    app = App(router)
    status, payload = call(
        app, query="tag=a&tag=%D0%B1&tag=&count=1&count=2&pair=3&pair=4"
    )
    assert status == 200
    assert msgspec.json.decode(payload) == {
        "tag": ["a", "б", ""],
        "count": 2,
        "pair": [3, 4],
        "nums": None,
        "query": {"tag": "", "count": "2", "pair": "4"},
    }
    status, payload = call(app, query="tag=a&count=1&pair=3&pair=4&nums=8")
    assert status == 200
    assert msgspec.json.decode(payload)["nums"] == [8]
    assert call(app, query="count=1&pair=3&pair=4")[0] == 400
    assert call(app, query="tag=a&count=1&pair=3")[0] == 400
    assert call(app, query="tag=a&count=1&pair=3&pair=%XX")[0] == 400


def test_query_collection_constraints_and_defaults() -> None:
    router = Router()

    @router.get("/")
    @MsgSpecParser()
    async def handler(
        tags: Annotated[Sequence[int], msgspec.Meta(min_length=2)],
        optional: list[str] | None = None,
    ) -> list:
        return [tags, optional]

    app = App(router)
    assert call(app, query="tags=1&tags=2&optional=") == (200, b'[[1,2],[""]]')
    assert call(app, query="tags=1&tags=2") == (200, b"[[1,2],null]")
    assert call(app, query="tags=1")[0] == 400


def test_collection_parser_respects_query_mutation() -> None:
    router = Router()

    class Change:
        async def __call__(
            self, handler: Handler, request: Request
        ) -> Response:
            request.query["tag"] = "new"
            request.query.pop("removed", None)
            return await handler(request)

    router.middlewares.append(Change())

    @router.get("/")
    @MsgSpecParser()
    async def handler(
        tag: list[str],
        removed: list[str] | None = None,
    ) -> list:
        return [tag, removed]

    assert call(App(router), query="tag=a&tag=b&removed=secret") == (
        200,
        b'[["new"],null]',
    )


@pytest.mark.parametrize("header_type", [Headers, FirstValueHeaders])
def test_headers_cookies_query_body_and_state_compose(
    header_type: type[Headers],
) -> None:
    router = Router()

    class Supply:
        provides = ("identity",)

        async def __call__(
            self, handler: Handler, request: Request
        ) -> Response:
            request.state["identity"] = "di"
            return await handler(request)

    router.middlewares.append(Supply())

    @router.post("/{item}")
    @MsgSpecParser("headers", fields=("x_request_id", "x_tag"))
    @MsgSpecParser("cookies", fields=("Session", "optional"))
    @MsgSpecParser("body", fields=("count",))
    @MsgSpecParser("query")
    async def handler(
        item: str,
        identity: str,
        request: Annotated[Request, "injection"],
        x_request_id: Annotated[int, msgspec.Meta(ge=1)],
        x_tag: list[str],
        Session: int,  # noqa: N803
        count: int,
        q: int,
        optional: str | None = None,
    ) -> dict:
        return {
            "item": item,
            "identity": identity,
            "request": request.scope.path,
            "request_id": x_request_id,
            "tags": x_tag,
            "session": Session,
            "count": count,
            "q": q,
            "optional": optional,
        }

    app = App(router)
    headers = [
        ("X-Request-ID", "4"),
        ("x-request-id", "5"),
        ("X-Tag", "a,b"),
        ("x-tag", "c"),
        ("Cookie", "Session=7; session=8"),
        ("cookie", "Session=9"),
        ("x-ignored", "ignored"),
    ]
    status, payload = call(
        app,
        path="/item",
        method="POST",
        query="q=1&q=2",
        body=b'{"count":3}',
        headers=headers,
        header_type=header_type,
    )
    assert status == 200
    assert msgspec.json.decode(payload) == {
        "item": "item",
        "identity": "di",
        "request": "/item",
        "request_id": 4,
        "tags": ["a,b", "c"],
        "session": 9,
        "count": 3,
        "q": 2,
        "optional": None,
    }
    status, _ = call(
        app,
        path="/item",
        method="POST",
        query="q=2",
        body=b'{"count":3}',
        headers=headers[1:],
        header_type=header_type,
    )
    assert status == 200
    status, _ = call(
        app,
        path="/item",
        method="POST",
        query="q=2",
        body=b'{"count":3}',
        headers=[("X-Request-ID", "0"), *headers[2:]],
        header_type=header_type,
    )
    assert status == 400


def test_missing_invalid_and_quoted_cookie_values() -> None:
    router = Router()

    @router.get("/")
    @MsgSpecParser("cookies")
    async def handler(
        session: Annotated[int, msgspec.Meta(ge=1)],
        label: str = "",
    ) -> list:
        return [session, label]

    app = App(router)
    assert call(app, headers=[("Cookie", 'session=3; label="a b"')]) == (
        200,
        b'[3,"a b"]',
    )
    for cookie in ("Session=3", "session=0", "session=bad", "malformed"):
        assert call(app, headers=[("cookie", cookie)])[0] == 400


def test_header_default_missing_and_invalid() -> None:
    router = Router()

    @router.get("/")
    @MsgSpecParser("headers")
    async def handler(x_count: int, x_name: str = "default") -> list:
        return [x_count, x_name]

    app = App(router)
    assert call(app, headers=[("X-Count", "9")]) == (200, b'[9,"default"]')
    assert call(app)[0] == 400
    assert call(app, headers=[("X-Count", "abc")])[0] == 400


def test_annotated_request_and_response_and_custom_parser() -> None:
    router = Router()

    class Custom(Parser):
        fields = ("value",)
        needs_body = False

        def build(self, params: list[Param]) -> Callable[[Request], dict]:
            assert get_origin(params[0].type) is Annotated
            return lambda req: {"value": int(req.scope.query_string)}

    def wrapper(
        func: Callable[..., Awaitable[Response]],
    ) -> Callable[..., Awaitable[Response]]:
        @functools.wraps(func)
        async def wrapped(**kwargs: object) -> Response:
            return await func(**kwargs)

        return wrapped

    @router.get("/")
    @Custom()
    @wrapper
    async def handler(
        *,
        request: Annotated[Request, "inject"],
        value: Annotated[int, msgspec.Meta(ge=1)],
    ) -> Annotated[Response, "passthrough"]:
        return Response(201, body=f"{request.scope.path}/{value}".encode())

    @router.get("/none")
    async def none() -> Annotated[None, "empty"]:
        return None

    app = App(router)
    assert call(app, query="3") == (201, b"//3")
    assert call(app, path="/none") == (204, b"")


def test_annotated_multipart_collection() -> None:
    router = Router()

    @router.post("/")
    @MultipartParser()
    async def handler(
        tag: Annotated[list[int], msgspec.Meta(min_length=2)],
    ) -> list[int]:
        return tag

    app = App(router)
    first = (
        b'--boundary\r\nContent-Disposition: form-data; name="tag"'
        b"\r\n\r\n1\r\n"
    )
    second = (
        b'--boundary\r\nContent-Disposition: form-data; name="tag"'
        b"\r\n\r\n2\r\n"
    )
    end = b"--boundary--\r\n"
    headers = [("content-type", "multipart/form-data; boundary=boundary")]
    assert call(
        app, method="POST", headers=headers, body=first + second + end
    ) == (200, b"[1,2]")
    assert (
        call(app, method="POST", headers=headers, body=first + end)[0] == 400
    )


def test_unknown_source_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown source"):
        MsgSpecParser("form")


@pytest.mark.filterwarnings("error:MsgSpecParser is deprecated")
def test_source_annotations_compose_and_keep_validation() -> None:
    router = Router()

    class Supply:
        provides = ("identity",)

        async def __call__(
            self, handler: Handler, request: Request
        ) -> Response:
            request.state["identity"] = "trusted"
            return await handler(request)

    router.middlewares.append(Supply())

    @router.post("/{item}")
    async def handler(
        item: int,
        identity: str,
        request: Request,
        tag: FromQuery[Annotated[list[str], msgspec.Meta(min_length=2)]],
        x_request_id: Annotated[FromHeader[int], msgspec.Meta(ge=1)],
        count: FromBody[Annotated[int, msgspec.Meta(ge=1)]],
        label: FromBody[str],
        session: FromCookie[str | None] = None,
    ) -> dict:
        return {
            "item": item + count,
            "identity": identity,
            "path": request.scope.path,
            "tags": tag,
            "request_id": x_request_id,
            "label": label,
            "session": session,
        }

    app = App(router)
    kwargs = {
        "path": "/3",
        "method": "POST",
        "query": "tag=a&tag=b&identity=untrusted",
        "body": b'{"count":7,"label":"ok"}',
        "headers": [("X-Request-ID", "4"), ("Cookie", "session=abc")],
    }
    status, payload = call(app, **kwargs)
    assert status == 200
    assert msgspec.json.decode(payload) == {
        "item": 10,
        "identity": "trusted",
        "path": "/3",
        "tags": ["a", "b"],
        "request_id": 4,
        "label": "ok",
        "session": "abc",
    }
    assert call(app, **(kwargs | {"query": "tag=a"}))[0] == 400
    assert (
        call(app, **(kwargs | {"headers": [("X-Request-ID", "0")]}))[0] == 400
    )
    assert (
        call(app, **(kwargs | {"body": b'{"count":0,"label":"ok"}'}))[0] == 400
    )


def test_source_annotation_struct_body() -> None:
    router = Router()

    class Item(msgspec.Struct):
        amount: Annotated[int, msgspec.Meta(ge=1)]

    @router.post("/")
    async def handler(
        item: FromBody[Item], x_request_id: FromHeader[str]
    ) -> list:
        return [item.amount, x_request_id]

    app = App(router)
    assert call(
        app,
        method="POST",
        body=b'{"amount":3}',
        headers=[("x-request-id", "id")],
    ) == (200, b'[3,"id"]')
    assert (
        call(
            app,
            method="POST",
            body=b'{"amount":0}',
            headers=[("x-request-id", "id")],
        )[0]
        == 400
    )


def test_source_annotation_with_default_and_custom_parser() -> None:
    router = Router()
    router.parser = MsgSpecParser()

    class Custom(Parser):
        fields = ("value",)
        needs_body = False

        def build(self, params: list[Param]) -> Callable[[Request], dict]:
            assert [p.name for p in params] == ["value"]
            return lambda _req: {"value": 7}

    @router.get("/default")
    async def default(x_count: FromHeader[int], q: int) -> list:
        return [x_count, q]

    @router.get("/custom")
    @Custom()
    @MsgSpecParser()
    async def custom(value: int, q: int, tag: FromQuery[str]) -> list:
        return [value, q, tag]

    app = App(router)
    assert call(
        app, path="/default", query="q=8", headers=[("x-count", "3")]
    ) == (200, b"[3,8]")
    assert call(app, path="/custom", query="q=8&tag=a") == (200, b'[7,8,"a"]')


def test_source_annotation_does_not_activate_query_default() -> None:
    router = Router()

    @router.get("/")
    async def handler(value: FromQuery[int], unmarked: int = 5) -> list:
        return [value, unmarked]

    assert call(App(router), query="value=7&unmarked=99") == (200, b"[7,5]")

    @router.get("/missing")
    async def missing(value: FromQuery[int], unmarked: int) -> list:
        return [value, unmarked]

    with pytest.raises(BuildError, match="unmarked"):
        App(router).build()


@pytest.mark.parametrize(
    "conflict", ["path", "state", "request", "parser", "multiple"]
)
def test_source_annotation_conflict(conflict: str) -> None:
    router = Router()

    class Supply:
        provides = ("value",)

        async def __call__(
            self, handler: Handler, request: Request
        ) -> Response:
            return await handler(request)

    async def handler(value: FromQuery[int]) -> int:
        return value

    path = "/{value}" if conflict == "path" else "/"
    if conflict == "state":
        router.middlewares.append(Supply())
    elif conflict == "request":
        handler.__annotations__["value"] = FromQuery[Request]
    elif conflict == "parser":
        MsgSpecParser("headers", fields=("value",))(handler)
    elif conflict == "multiple":
        handler.__annotations__["value"] = FromQuery[FromHeader[int]]
    router.get(path)(handler)
    with pytest.raises(BuildError, match="conflicting sources.*value"):
        App(router).build()


@pytest.mark.parametrize("legacy", [False, True])
def test_concrete_parser_decorators_match_legacy(legacy: bool) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        if legacy:
            query = MsgSpecParser("query", fields=("tag",))
            body = MsgSpecParser("body", fields=("count",))
            header = MsgSpecParser("headers", fields=("x_tag",))
            cookie = MsgSpecParser("cookies", fields=("session",))
        else:
            query = QueryParser(fields=("tag",))
            body = BodyParser(fields=("count",))
            header = HeaderParser(fields=("x_tag",))
            cookie = CookieParser(fields=("session",))
    assert len(caught) == (4 if legacy else 0)
    assert all(
        issubclass(w.category, DeprecationWarning)
        and "0.4.0" in str(w.message)
        for w in caught
    )
    assert body.needs_body
    assert not query.needs_body
    assert not header.needs_body
    assert not cookie.needs_body

    router = Router()

    @router.post("/")
    @query
    @body
    @header
    @cookie
    async def handler(
        tag: list[int],
        count: Annotated[int, msgspec.Meta(ge=1)],
        x_tag: list[str],
        session: int = 0,
    ) -> list:
        return [tag, count, x_tag, session]

    app = App(router)
    headers = [
        ("X-Tag", "a,b"),
        ("x-tag", "c"),
        ("Cookie", "session=7"),
    ]
    assert call(
        app,
        method="POST",
        query="tag=1&tag=2",
        body=b'{"count":3}',
        headers=headers,
    ) == (200, b'[[1,2],3,["a,b","c"],7]')
    assert (
        call(
            app,
            method="POST",
            query="tag=1",
            body=b'{"count":0}',
            headers=headers,
        )[0]
        == 400
    )
    assert call(
        app,
        method="POST",
        query="tag=1",
        body=b'{"count":3}',
        headers=headers[:2],
    ) == (200, b'[[1],3,["a,b","c"],0]')


def test_legacy_parser_subclass_and_mutable_fields() -> None:
    class LegacyParser(MsgSpecParser):
        def build(self, params: list[Param]) -> Callable[[Request], dict]:
            parse = super().build(params)

            def wrapped(request: Request) -> dict:
                result = parse(request)
                result["x_count"] += 1
                return result

            return wrapped

    with pytest.warns(DeprecationWarning, match="0.4.0"):
        parser = LegacyParser(fields=("other",))
    parser.source = "headers"
    parser.fields = ("x_count",)
    parser.max_body_size = 100
    assert parser.source == "headers"
    assert parser.fields == ("x_count",)
    assert parser.max_body_size == 100
    assert not parser.needs_body

    router = Router()

    @router.get("/")
    @parser
    async def handler(x_count: int) -> int:
        return x_count

    assert call(App(router), headers=[("X-Count", "3")]) == (200, b"4")
