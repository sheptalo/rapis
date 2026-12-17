# Request handling

## Where handler parameters come from

Resolved once, when the app is built, in this order:

1. annotated as `Request` — the request itself;
2. named like a `{placeholder}` of the path — converted to the annotated type;
3. listed in some middleware's `provides` — taken from `request.state`;
4. a parser: `MsgSpecParser("query")` (default) or `MsgSpecParser("body")`; a parser with `fields=[...]` takes exactly those names, a parser without `fields` takes the rest. Set it per handler as a decorator or per router with `router.parser = ...` (inherited by child routers);
5. otherwise the parameter needs a default value — a missing source raises `BuildError` at startup, not at request time.

With the default JSON serializer, values are encoded with the route status.
A handler annotated `-> None` returns no body; the default `200` becomes
`204`, while an explicitly different status is kept. Annotate a handler
`-> Response` to send a `Response` directly.

`Request` and `Response` are `msgspec.Struct`s: `==` compares their fields, not identity, and they are unhashable, so they cannot be used as dict keys or in sets.

## Middleware and errors

```python
from rapis import (
    App,
    CORSMiddleware,
    Handler,
    HTTPError,
    Request,
    Response,
    Router,
)

# The example header is request data, not authentication.
root = Router()
# outer middlewares live on the root router only and see every request, 404 included
root.outer_middlewares.append(
    CORSMiddleware(allow_origins=["https://example.com"])
)


class ClientName:
    # The `user` parameter of handlers comes from request.state.
    provides = ("user",)

    async def __call__(self, handler: Handler, request: Request) -> Response:
        request.state["user"] = request.scope.headers.get(
            "x-client-name", "anonymous"
        )
        return await handler(request)


api = Router(prefix="/api")
api.middlewares.append(ClientName())  # this router and its children
root.include_router(api)


@api.get("/me")
async def me(user: str) -> dict:
    return {"user": user}


# Register one handler for more than one HTTP method.
@api.route("/items/{item_id}", methods=["PUT", "PATCH"])
async def update_item(item_id: int) -> None:
    # For item 3: 404 {"detail": "item 3 not found"}
    raise HTTPError(404, f"item {item_id} not found")


app = App(root)
```

A middleware should return a `Response` instead of raising. If it raises, its own code after `await handler(request)` is skipped, so CORS, for example, cannot add headers to that error; the app still turns the exception into a response (`HTTPError` mapping) or a `500`. Errors raised deeper, in handlers or in inner middlewares, are already responses by the time an outer middleware sees them, so outer middlewares decorate them as usual.

Use `@router.put(path)`, `@router.patch(path)`, and
`@router.delete(path)` to register separate handlers. Like `get` and
`post`, these decorators default to status 200 and accept `status=`.
Use `route(path, methods=[...])` for several methods on one handler.

### Response compression

Gzip is opt-in. To enable it for a router and its children, register
the middleware before building the app:

```python
from rapis import GZipMiddleware

root.middlewares.append(GZipMiddleware())
```

Use `root.outer_middlewares` instead to wrap dispatch itself, including
404s. The middleware runs after serialization and checks the request's
`Accept-Encoding`. By default it compresses bodies of at least 1,000
bytes at gzip level 5. Eligible responses include `Vary: Accept-Encoding`
even when sent without compression, so caches can distinguish them.

## Multipart forms and file uploads

Install `rapis[standard,multipart]`, then use `MultipartParser` on a
route that accepts `multipart/form-data`:

```python
from rapis import App, MultipartParser, Router, UploadFile

router = Router()


@router.post("/upload")
@MultipartParser()
async def upload(title: str, file: UploadFile) -> dict:
    return {"title": title, "bytes": len(file.data)}


app = App(router)
```

With the app running:

```bash
curl -F 'title=Notes' -F 'file=@notes.txt' http://127.0.0.1:8000/upload
```

Text fields are decoded as UTF-8 by default (or using their part's
declared charset) and converted to the handler's annotated types. Use
`list[str]` or `list[UploadFile]` for repeated names. Duplicate values
for a scalar parameter return 400; absent optional parameters keep their
defaults. This parser can be combined with a query parser by assigning
explicit `fields` to one of them.

`UploadFile` exposes `filename`, `content_type` (which may be `None`),
and `data` as bytes. The filename and content type are client-supplied;
do not trust them as a path or proof of the file format. Rapis does not
write uploaded files to disk. The body is buffered in memory, with an
8 MiB total body limit and a 100-part limit by default. Change these
per parser with `max_body_size` (bytes) and `max_parts`. The app returns
413 when a limit is exceeded, 415 for other media types, and 400 for
malformed forms or invalid field values.
