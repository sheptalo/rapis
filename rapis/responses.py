from collections.abc import Mapping
from typing import Any

import msgspec

from rapis.exceptions import HTTPError
from rapis.types import Headers, Request, Response

encode = msgspec.json.Encoder().encode
_json_header = ("content-type", "application/json")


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
