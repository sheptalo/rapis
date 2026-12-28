from collections.abc import AsyncIterable, Mapping
from os import PathLike
from typing import Any

import msgspec

from rapis.exceptions import HTTPError
from rapis.types import Headers, Request, Response

encode = msgspec.json.Encoder().encode
_json_header = ("content-type", "application/json")


class FileResponse(Response, kw_only=True):
    """Send a regular file using the server's file transport.

    Return `FileResponse(path=...)` from a handler. The content type is
    inferred unless supplied in headers or as `media_type`. Set
    `filename` to suggest a download name.

    GET supports a single byte range. HEAD sends the file headers only.
    The path must be trusted and remain available until the server has
    finished sending it. The inherited `body` field is not used.
    """

    path: str | PathLike[str]
    media_type: str | None = None
    filename: str | None = None


class StreamingResponse(Response, kw_only=True):
    """Send an async iterable of bytes or strings.

    Return `StreamingResponse(stream=iterator, media_type=...)`.
    Each server write is awaited before the next chunk is requested.
    Network backpressure depends on the server. An async generator
    is closed when the response ends, errors or the client disconnects.

    The stream is consumed after handler middleware has returned. Open
    resources needed during iteration inside the generator itself. The
    inherited `body` field is not used.
    """

    stream: AsyncIterable[bytes | str]
    media_type: str = "application/octet-stream"


def json_response(
    body: Mapping[str, Any], status: int = 200, headers: Headers | None = None
) -> Response:
    headers = [_json_header, *headers] if headers else [_json_header]
    return Response(status, headers, encode(body))


async def not_found(_req: Request) -> Response:
    return Response(404, [_json_header], b'{"detail":"Not Found"}')


async def method_not_allowed(allow: str, _req: Request) -> Response:
    return Response(405, [("allow", allow)])


def http_error(exc: HTTPError, _req: Request) -> Response:
    return Response(exc.status, [_json_header], encode({"detail": exc.detail}))


def validation_error(exc: msgspec.ValidationError, _req: Request) -> Response:
    return Response(400, [_json_header], encode({"detail": str(exc)}))


def decode_error(_exc: msgspec.DecodeError, _req: Request) -> Response:
    return Response(400, [_json_header], b'{"detail":"JSON Decode Error"}')


def internal_server_error() -> Response:
    return Response(500, [], b"Internal Server Error")
