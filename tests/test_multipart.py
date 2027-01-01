import asyncio
import json
import sys
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest

from rapis import (
    App,
    MsgSpecParser,
    MultipartParser,
    Request,
    Router,
    UploadFile,
)

BOUNDARY = b"rapis-test"
CONTENT_TYPE = 'multipart/form-data; boundary="rapis-test"'


def part(
    name: str,
    data: bytes,
    *,
    filename: str | None = None,
    content_type: str | None = None,
) -> bytes:
    disposition = f'Content-Disposition: form-data; name="{name}"'
    if filename is not None:
        disposition += f'; filename="{filename}"'
    headers = [disposition]
    if content_type:
        headers.append(f"Content-Type: {content_type}")
    return b"\r\n".join(h.encode() for h in headers) + b"\r\n\r\n" + data


def form(*parts: bytes) -> bytes:
    delimiter = b"--" + BOUNDARY
    return b"".join(delimiter + b"\r\n" + p + b"\r\n" for p in parts) + (
        delimiter + b"--\r\n"
    )


class Proto:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.chunks_read = 0
        self.status = 0
        self.payload = b""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.chunks_read += 1
            yield chunk

    def response_bytes(
        self, status: int, _headers: list[tuple[str, str]], body: bytes
    ) -> None:
        self.status = status
        self.payload = body


def call(
    app: App,
    data: bytes | list[bytes],
    content_type: str = CONTENT_TYPE,
    query: str = "",
) -> Proto:
    scope = SimpleNamespace(
        method="POST",
        path="/42",
        query_string=query,
        headers={"content-type": content_type},
    )
    proto = Proto([data] if isinstance(data, bytes) else data)
    asyncio.run(app.__rsgi__(scope, proto))
    return proto


def test_bind_fields_files_and_query_through_rsgi() -> None:
    router = Router()

    @router.post("/{item_id}")
    @MultipartParser(fields=("title", "amount", "files", "tags", "optional"))
    @MsgSpecParser(fields=("enabled",))
    async def handler(
        item_id: int,
        title: str,
        amount: int,
        files: list[UploadFile],
        enabled: bool,
        req: Request,
        tags: list[str] | None = None,
        optional: UploadFile | None = None,
    ) -> dict:
        assert req.body
        return {
            "id": item_id,
            "title": title,
            "amount": amount,
            "files": [
                [f.filename, f.content_type, f.data.hex()] for f in files
            ],
            "enabled": enabled,
            "tags": tags,
            "optional": optional,
        }

    binary = b"\x00\xff\r\n--rapis-tes\r\n"
    data = form(
        part(
            "title",
            "Café".encode("latin-1"),
            content_type="text/plain; charset=latin-1",
        ),
        part("amount", b"42"),
        part(
            "files",
            binary,
            filename="a.bin",
            content_type="application/octet-stream",
        ),
        part("files", b"", filename=""),
        part("tags", b"first"),
        part("tags", b"second"),
        part("unknown", b"\xff"),
    )
    proto = call(
        App(router),
        [data[i : i + 17] for i in range(0, len(data), 17)],
        query="enabled=true",
    )
    assert proto.status == 200
    assert json.loads(proto.payload) == {
        "id": 42,
        "title": "Café",
        "amount": 42,
        "files": [
            ["a.bin", "application/octet-stream", binary.hex()],
            ["", None, ""],
        ],
        "enabled": True,
        "tags": ["first", "second"],
        "optional": None,
    }


@pytest.mark.parametrize(
    ("body", "media_type", "status"),
    [
        (form(part("count", b"1")), "application/json", 415),
        (b"", "multipart/form-data", 400),
        (b"", 'multipart/form-data; boundary="x "', 400),
        (b"", CONTENT_TYPE, 400),
        (form(part("count", b"1"))[:-6], CONTENT_TYPE, 400),
        (form(part("count", b"no")), CONTENT_TYPE, 400),
        (form(part("other", b"1")), CONTENT_TYPE, 400),
        (
            form(
                part("count", b"1"),
                b"Content-Disposition: form-data\r\n\r\nunnamed",
            ),
            CONTENT_TYPE,
            400,
        ),
        (form(part("count", b"1"), part("count", b"2")), CONTENT_TYPE, 400),
        (form(part("count", b"\xff")), CONTENT_TYPE, 400),
        (
            form(
                part(
                    "count",
                    b"1",
                    content_type="text/plain; charset=no-such-encoding",
                )
            ),
            CONTENT_TYPE,
            400,
        ),
        (form(part("count", b"1", filename="wrong")), CONTENT_TYPE, 400),
    ],
)
def test_multipart_errors(body: bytes, media_type: str, status: int) -> None:
    router = Router()

    @router.post("/{item_id}")
    @MultipartParser()
    async def handler(item_id: int, count: int) -> dict:
        return {"id": item_id, "count": count}

    proto = call(App(router), body, media_type)
    assert proto.status == status


def test_multipart_body_limit_stops_reading_early() -> None:
    router = Router()
    data = form(part("title", b"012"))

    @router.post("/{item_id}")
    @MultipartParser(max_body_size=len(data))
    async def handler(item_id: int, title: str) -> dict:
        return {"id": item_id, "title": title}

    app = App(router)
    assert call(app, [b"", data, b""]).status == 200
    assert call(app, [data[:40], data[40:]]).status == 200
    assert call(app, [data[:1], b"", data[1:40], data[40:]]).status == 200
    oversized = call(app, [data, b"1", b"should not be read"])
    assert oversized.status == 413
    assert oversized.chunks_read == 2
    assert call(App(router, max_body_size=len(data) - 1), data).status == 413
    assert call(App(router, max_body_size=None), data + b"1").status == 413


@pytest.mark.parametrize("extra", [(0, 4), (4, 0)])
def test_multiple_body_parsers_apply_smallest_limit(
    extra: tuple[int, int],
) -> None:
    router = Router()
    data = form(part("a", b"2"), part("b", b"3"))

    @router.post("/{item_id}")
    @MultipartParser(fields=("a",), max_body_size=len(data) + extra[0])
    @MultipartParser(fields=("b",), max_body_size=len(data) + extra[1])
    async def total(item_id: int, a: int, b: int) -> int:
        return item_id + a + b

    app = App(router)
    assert call(app, [data]).payload == b"47"
    too_big = call(app, [data, b"1", b"unread"])
    assert (too_big.status, too_big.chunks_read) == (413, 2)


def test_empty_response_still_enforces_body_limit() -> None:
    router = Router()
    data = form(part("title", b"012"))

    @router.post("/{item_id}")
    @MultipartParser(max_body_size=len(data))
    async def handler(item_id: int, title: str) -> None:
        assert (item_id, title) == (42, "012")

    app = App(router)
    assert call(app, [data]).status == 204
    oversized = call(app, [data, b"1", b"unread"])
    assert oversized.status == 413
    assert oversized.chunks_read == 2


def test_multipart_part_limit_counts_unknown_fields() -> None:
    router = Router()

    @router.post("/{item_id}")
    @MultipartParser(max_parts=1)
    async def handler(item_id: int, title: str) -> dict:
        return {"id": item_id, "title": title}

    proto = call(App(router), form(part("title", b"ok"), part("other", b"x")))
    assert proto.status == 413


@pytest.mark.parametrize("kwargs", [{"max_parts": 0}, {"max_body_size": 0}])
def test_multipart_configuration(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="limits must be positive"):
        MultipartParser(**kwargs)


def test_multipart_requires_extra_only_when_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "multipart", None)
    router = Router()

    @router.post("/{item_id}")
    @MultipartParser()
    async def handler(item_id: int, title: str) -> dict:
        return {"id": item_id, "title": title}

    with pytest.raises(RuntimeError, match=r"rapis\[multipart\]"):
        App(router).build()
