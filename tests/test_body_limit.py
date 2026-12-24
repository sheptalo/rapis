import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest

from rapis import App, MsgSpecParser, Request, Router


class Proto:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.chunks_read = 0
        self.full_reads = 0
        self.status = 0
        self.payload = b""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.chunks_read += 1
            yield chunk

    async def __call__(self) -> bytes:
        self.full_reads += 1
        return b"".join(self.chunks)

    def response_bytes(
        self, status: int, _headers: list[tuple[str, str]], body: bytes
    ) -> None:
        self.status = status
        self.payload = body


def call(
    app: App, chunks: list[bytes], headers: dict[str, str] | None = None
) -> Proto:
    proto = Proto(chunks)
    scope = SimpleNamespace(
        method="POST", path="/", query_string="", headers=headers or {}
    )
    asyncio.run(app.__rsgi__(scope, proto))
    return proto


@pytest.mark.parametrize("headers", [{}, {"content-length": "1"}])
def test_body_limit_counts_actual_bytes(headers: dict[str, str]) -> None:
    router = Router()
    data = b'{"value":7}'

    @router.post("/")
    @MsgSpecParser("body")
    async def handler(value: int) -> int:
        return value

    app = App(router, max_body_size=len(data))
    accepted = call(app, [data[:4], data[4:]], headers)
    assert (accepted.status, accepted.payload) == (200, b"7")
    assert accepted.chunks_read == 2
    assert accepted.full_reads == 0

    oversized = call(app, [data, b" ", b"unread"], headers)
    assert oversized.status == 413
    assert oversized.payload == b'{"detail":"Request body too large"}'
    assert oversized.chunks_read == 2
    assert oversized.full_reads == 0


def test_default_body_limit() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser("body")
    async def handler(value: int) -> int:
        return value

    chunk = b" " * (1024 * 1024)
    proto = call(App(router), [chunk] * 10)
    assert proto.status == 413
    assert proto.chunks_read == 9
    assert proto.full_reads == 0


def test_selected_parser_limit_and_app_opt_out() -> None:
    router = Router()
    data = b'{"a":1,"b":2}'

    first = MsgSpecParser("body", fields=("a",))
    first.max_body_size = len(data) + 10
    second = MsgSpecParser("body", fields=("b",))
    second.max_body_size = len(data)

    @router.post("/")
    @first
    @second
    async def handler(a: int, b: int) -> int:
        return a + b

    for app_limit in (None, len(data) + 10):
        app = App(router, max_body_size=app_limit)
        accepted = call(app, [data])
        assert (accepted.status, accepted.payload) == (200, b"3")
        assert accepted.chunks_read == 1
        assert accepted.full_reads == 0
        assert call(app, [data, b" "]).status == 413
    assert call(App(router, max_body_size=len(data) - 1), [data]).status == 413


def test_app_cap_can_be_disabled() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser("body")
    async def handler(value: int) -> int:
        return value

    proto = call(App(router, max_body_size=None), [b'{"value":7}'])
    assert (proto.status, proto.payload) == (200, b"7")
    assert proto.full_reads == 1
    assert proto.chunks_read == 0


def test_routes_without_selected_body_parser_do_not_read_body() -> None:
    router = Router()
    router.parser = MsgSpecParser("body")

    @router.post("/")
    async def handler() -> str:
        return "ok"

    proto = call(App(router, max_body_size=1), [b"too much"])
    assert (proto.status, proto.payload) == (200, b'"ok"')
    assert proto.full_reads == 0
    assert proto.chunks_read == 0


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_app_limit(limit: int) -> None:
    with pytest.raises(ValueError, match="max_body_size"):
        App(Router(), max_body_size=limit)


def test_single_chunk_body_needs_no_copy() -> None:
    router = Router()
    data = b'{"value":7}'

    @router.post("/")
    @MsgSpecParser("body")
    async def handler(value: int, request: Request) -> int:
        assert request.body == data
        assert request.body is data
        return value

    proto = call(App(router), [data])
    assert (proto.status, proto.payload) == (200, b"7")
