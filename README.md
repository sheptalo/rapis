# Rapis

[![Python versions](https://img.shields.io/pypi/pyversions/rapis.svg?color=%2334D058)](https://pypi.org/project/rapis)
[![Current version](https://img.shields.io/pypi/v/rapis?color=%2334D058&label=PyPI)](https://pypi.org/project/rapis)
[![Current status](https://img.shields.io/pypi/status/rapis)](https://pypi.org/project/rapis)
![PyPI - Downloads](https://img.shields.io/pypi/dm/rapis)
[![HttpArena HTTP/1.1 Python Experimental](https://img.shields.io/endpoint?url=https://http-arena.com/badge/rapis/h1-python-with-tuned.json&label=HttpArena%20H%2F1.1%20Python%20Experimental)](https://http-arena.com/#type=experimental&tuned=1&lang=Python)

Rapis is a small async HTTP framework for [RSGI 1.6](https://github.com/emmett-framework/granian/blob/v2.8.10/docs/spec/RSGI.md).
It runs on Granian 2.x and uses [msgspec](https://msgspec.dev/) for JSON validation
and serialization.

Rapis is in beta: APIs may still change between releases.
Granian 3.x (RSGI 2.0) is not supported yet.

## Quick start

In a Python virtual environment, install Rapis with Granian:

```bash
pip install 'rapis[standard]'
```

Save this as `main.py`:

```python
from rapis import App, FromQuery, Router

router = Router()


@router.get("/items/{item_id}")
async def get_item(item_id: int, verbose: FromQuery[bool] = False) -> dict:
    return {"id": item_id, "verbose": verbose}


app = App(router)
```

Start the server:

```bash
granian main:app
```

In another terminal:

```bash
curl 'http://127.0.0.1:8000/items/42?verbose=true'
```

```json
{"id":42,"verbose":true}
```

## Request sources

Select request sources directly in handler annotations.
Query collections such as `list[str]` receive repeated values in order.
Header argument names replace underscores with hyphens; cookie names are
case-sensitive.

```python
from rapis import FromCookie, FromHeader, FromQuery


@router.get("/search")
async def search(
    tag: FromQuery[list[str]],
    x_request_id: FromHeader[str],
    session: FromCookie[str | None] = None,
) -> dict:
    return {
        "tags": tag,
        "request_id": x_request_id,
        "signed_in": session is not None,
    }
```

```bash
curl 'http://127.0.0.1:8000/search?tag=a&tag=b' -H 'X-Request-ID: demo'
```

Use a `msgspec.Struct` when several query fields belong to one model:

```python
from msgspec import Struct
from rapis import FromQuery


class Filters(Struct):
    search: str = ""
    limit: int = 20


@router.get("/items")
async def items(filters: FromQuery[Filters]) -> Filters:
    return filters
```

`GET /items?search=python&limit=10` binds a `Filters` instance.
The argument name is not a query key. The model receives the flat query
using its encoded field names, defaults, and validation rules. Collection
fields receive repeated values; nested objects are not decoded from
query strings. Other query arguments can read the same query independently.
A model with `forbid_unknown_fields=True` rejects any key outside the model,
even if another query argument uses it.

Use `FromBody[T]` for JSON, including entire `msgspec.Struct` bodies.
Source annotations work alongside explicit parser decorators and router defaults
for the other parameters; unmarked parameters still need an existing source or a
Python default. Place optional and collection types inside the source annotation.

For explicit decorators or router defaults, use `QueryParser`, `BodyParser`,
`HeaderParser` or `CookieParser`. Each accepts optional `fields`.
`MsgSpecParser` remains available but is deprecated and will be removed in 0.4.0.

Parameters annotated with `Annotated[T, msgspec.Meta(...)]` keep their
validation constraints for path, query, JSON, headers, cookies and multipart
parsing.

## Manual body and cookie access

Use `await request.read()` when a route or middleware needs raw bytes.
The first read buffers the body under the application limit (8 MiB by
default), and subsequent reads reuse the same bytes. Body parsers share
this cache, including when middleware has already read the body. A
selected parser's smaller limit still applies. Read sequentially; do not
mix this API with direct reads from `request.proto`, which bypass the
framework's cap and cache. Assigning to `request.body` does not consume
the transport.

```python
from rapis import Request, Response


@router.post("/echo")
async def echo(request: Request) -> Response:
    response = Response(body=await request.read())
    theme = request.cookies.get("theme", "light")
    response.set_cookie("theme", theme, max_age=3600)
    return response
```

Cookies default to Secure, HttpOnly and SameSite=Lax. For local HTTP
development, explicitly pass `secure=False`. Use
`response.delete_cookie("theme")` to expire a cookie, using the same
path and domain as when setting it. Each call appends a separate
Set-Cookie header.

## File and streaming responses

Return a response object rather than writing to the RSGI protocol yourself:

```python
from rapis import FileResponse, StreamingResponse


@router.route("/download", methods=("GET", "HEAD"))
async def download() -> FileResponse:
    return FileResponse(path="report.pdf", filename="report.pdf")


@router.get("/events")
async def events() -> StreamingResponse:
    async def chunks():
        yield "data: hello\n\n"

    return StreamingResponse(stream=chunks(), media_type="text/event-stream")
```

Files are sent by the server, not loaded into Python memory. A single
`Range: bytes=...` on GET supports closed, open-ended and suffix ranges
(206 or 416); multiple ranges are ignored. `If-Range` requires a matching
explicit strong ETag; otherwise the whole file is sent. HEAD sends headers
only. Only pass trusted file paths and keep files available until sent.

For streaming, Rapis awaits each server write, watches for disconnects and
closes the async iterator if it provides `aclose()`. Actual network
backpressure is server-dependent: Granian 2.x uses an unbounded RSGI
stream buffer, so avoid fast producers of unbounded data. Stream resources
must be opened within the iterator because handler middleware has already
returned when streaming begins. GZipMiddleware skips file and stream bodies.

## Example: game lobby

The [lobby example](https://github.com/sheptalo/rapis/tree/main/examples/lobby) shows typed JSON bodies, validation errors,
and two routes for creating and reading rooms. Run it from a checkout with
[uv](https://docs.astral.sh/uv/):

```bash
uv run granian examples.lobby.main:app
```

## Tests

Test your application in process, with lifespan startup and shutdown, without
running Granian:

```python
from rapis.testing import TestClient
from main import app


def test_get_item():
    with TestClient(app) as client:
        response = client.get("/items/42", params={"verbose": "true"})
        assert response.status_code == 200
        assert response.json() == {"id": 42, "verbose": True}
```

The client tests application behavior, not HTTP transport or connection handling.
File and finite streaming responses are collected in memory.

To run the Rapis test suite:

```bash
uv run --locked pytest --cov --cov-report=term-missing
```

CI reports Python line and branch coverage in the Python 3.12 job summary.
The C extension is not included in that percentage.

## HTTP methods and CORS

For a path without a wildcard handler, GET also handles HEAD unless HEAD is
registered explicitly. The GET handler observes the original HEAD method;
Granian handles ordinary HEAD response framing and omits the body. The
in-process TestClient follows HEAD semantics too. File and stream HEAD
responses do not read response contents. A path's explicit OPTIONS handler
wins; otherwise OPTIONS returns 204 with the path's allowed methods, without
executing the route or its inner middleware. Unknown paths remain 404.
A 405 response includes the same Allow list. Registered wildcard handlers keep
their existing precedence.

Responses with statuses 1xx, 204, 205 and 304 do not carry a body. The
framework is a final-response API, not an informational-response API.
Content-Length is removed for 1xx and 204, reset to zero for 205, and
may be supplied for the corresponding representation on 304. Granian
can omit that optional 304 header.

For browser APIs with credentials, declare the permitted origins:

```python
from rapis import CORSMiddleware

router.outer_middlewares.insert(
    0,
    CORSMiddleware(
        allow_origins=("https://frontend.example",),
        allow_credentials=True,
        expose_headers=("X-Request-ID", "Content-Disposition"),
    ),
)
```

Install CORS as the first root outer middleware; allowed origins receive its
headers on mapped errors, including unhandled 500 responses. Preflight
requests are checked against the configured methods and origins; successful
preflight does not authorize an application operation. A wildcard origin
cannot be combined with credentials. By default requested preflight headers
are echoed, so existing Authorization header flows continue to work.

Set `expose_headers` to let cross-origin browser scripts read additional
response headers. The middleware emits `Access-Control-Expose-Headers`
on ordinary responses to allowed origins, including error responses.
A nonempty configuration replaces handler-provided exposure headers;
the empty default leaves them unchanged. Use explicit header names with
credentials; `("*",)` is available only without credentials. Browsers
never expose forbidden response headers such as `Set-Cookie`.

## More

- [Documentation](https://github.com/sheptalo/rapis/wiki): routing, request handling, responses,
  middleware, and the public API.
- [Dishka integration](https://github.com/sheptalo/rapis/tree/main/examples/dishka_integration) shows how to inject an
  application-scoped dependency into a route handler.
- [In-process benchmarks](https://github.com/sheptalo/rapis/tree/main/benchmarks) compare request overhead with
  FastAPI, Litestar, and BlackSheep.
- [HttpArena HTTP/1.1 Python rankings](https://http-arena.com/#type=experimental,emerging,flagship&tuned=1&lang=Python)
  compare end-to-end HTTP performance across Python frameworks, including tuned entries.
