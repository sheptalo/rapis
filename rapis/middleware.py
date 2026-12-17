import gzip
from collections.abc import Sequence

from rapis.types import Handler, Headers, Request, Response


class CORSMiddleware:
    """Add CORS headers and handle browser preflight requests.

    Add an instance to the root router's `outer_middlewares` so it can
    answer preflight requests before route matching. Set `allow_origins`
    to an explicit list or use the default wildcard. For allowed origins,
    `allow_methods` and `max_age` are advertised on preflight responses;
    the middleware does not enforce a route's allowed methods.
    """

    def __init__(
        self,
        allow_origins: Sequence[str] = ("*",),
        allow_methods: Sequence[str] = (
            "GET",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        ),
        max_age: int = 600,
    ) -> None:
        self.origins = frozenset(allow_origins)
        self.any_origin = "*" in self.origins
        self.preflight = [
            ("access-control-allow-methods", ", ".join(allow_methods)),
            ("access-control-max-age", str(max_age)),
        ]

    async def __call__(self, handler: Handler, request: Request) -> Response:
        headers = request.scope.headers
        origin = headers.get("origin")
        if origin is None or not (self.any_origin or origin in self.origins):
            return await handler(request)
        cors = [
            (
                "access-control-allow-origin",
                "*" if self.any_origin else origin,
            ),
            ("vary", "origin"),
        ]
        if request.scope.method == "OPTIONS" and headers.get(
            "access-control-request-method"
        ):
            requested = headers.get("access-control-request-headers")
            extra = (
                [("access-control-allow-headers", requested)]
                if requested
                else []
            )
            return Response(204, cors + self.preflight + extra)
        response = await handler(request)
        response.headers = response.headers + cors
        return response


class GZipMiddleware:
    """Compress eligible response bodies when the client accepts gzip.

    Add an instance to `router.middlewares` for selected routes or to the
    root router's `outer_middlewares` for the whole application. Responses
    smaller than `minimum_size` bytes are passed through. `compresslevel`
    is the gzip level (0 to 9). Already encoded responses, partial
    responses, event streams and responses marked `no-transform` are
    left alone.
    """

    def __init__(
        self, minimum_size: int = 1000, compresslevel: int = 5
    ) -> None:
        if minimum_size < 0:
            raise ValueError("minimum_size must be non-negative")
        if not 0 <= compresslevel <= 9:
            raise ValueError("compresslevel must be between 0 and 9")
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(self, handler: Handler, request: Request) -> Response:
        response = await handler(request)
        if (
            not response.body
            or len(response.body) < self.minimum_size
            or request.scope.method == "HEAD"
            or response.status < 200
            or response.status in (204, 205, 206, 304)
            or not _can_gzip(response.headers)
        ):
            return response

        headers = _vary_on_encoding(response.headers)
        if not _accepts_gzip(request):
            if headers is response.headers:
                return response
            return Response(response.status, headers, response.body)

        body = gzip.compress(response.body, self.compresslevel, mtime=0)
        compressed_headers = []
        for name, value in headers:
            key = name.lower()
            if key == "content-length":
                continue
            # A strong validator cannot describe both wire representations.
            if key == "etag" and value.startswith('"'):
                compressed_headers.append((name, f"W/{value}"))
            else:
                compressed_headers.append((name, value))
        compressed_headers.extend(
            [("content-encoding", "gzip"), ("content-length", str(len(body)))]
        )
        return Response(response.status, compressed_headers, body)


def _can_gzip(headers: Headers) -> bool:
    for name, value in headers:
        key = name.lower()
        if key in (
            "content-encoding",
            "content-range",
            "content-md5",
            "content-digest",
            "repr-digest",
            "digest",
        ):
            return False
        if (
            key == "content-type"
            and value.partition(";")[0].strip().lower() == "text/event-stream"
        ):
            return False
        if key == "cache-control" and any(
            part.strip().lower() == "no-transform" for part in value.split(",")
        ):
            return False
    return True


def _vary_on_encoding(headers: Headers) -> Headers:
    if any(
        part.strip().lower() in ("accept-encoding", "*")
        for name, value in headers
        if name.lower() == "vary"
        for part in value.split(",")
    ):
        return headers
    return [*headers, ("vary", "Accept-Encoding")]


def _accepts_gzip(request: Request) -> bool:
    headers = request.scope.headers
    # RSGI exposes all values for a repeated header via get_all.
    get_all = getattr(headers, "get_all", None)
    if get_all is None:
        values = (headers.get("accept-encoding", ""),)
    else:
        values = get_all("accept-encoding")

    qualities: dict[str, float] = {}
    for value in values:
        for entry in value.split(","):
            coding, _, params = entry.partition(";")
            coding = coding.strip().lower()
            if coding in ("gzip", "*"):
                quality = _gzip_quality(params)
                qualities[coding] = max(quality, qualities.get(coding, 0.0))
    return qualities.get("gzip", qualities.get("*", 0.0)) > 0


def _gzip_quality(params: str) -> float:
    if not params:
        return 1.0
    key, _, value = params.partition("=")
    if key.strip().lower() != "q":
        return 0.0
    try:
        quality = float(value)
    except ValueError:
        return 0.0
    return quality if 0.0 <= quality <= 1.0 else 0.0
