import gzip

from rapis.types import Handler, Headers, Request, Response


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
        for header in headers:
            name, value = header
            key = name.lower()
            if key == "content-length":
                continue
            # A strong validator cannot describe both wire representations.
            if key == "etag" and value.startswith('"'):
                compressed_headers.append((name, f"W/{value}"))
            else:
                compressed_headers.append(header)
        compressed_headers.extend(
            [("content-encoding", "gzip"), ("content-length", str(len(body)))]
        )
        return Response(response.status, compressed_headers, body)


def _can_gzip(headers: Headers) -> bool:
    for name, value in headers:
        key = name.lower()
        if key in {
            "content-encoding",
            "content-range",
            "content-md5",
            "content-digest",
            "repr-digest",
            "digest",
        }:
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
    for name, value in headers:
        if name.lower() == "vary":
            for part in value.split(","):
                if part.strip().lower() in ("accept-encoding", "*"):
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

    allow = None
    wildcard = False
    for value in values:
        for entry in value.split(","):
            coding, _, params = entry.partition(";")
            coding = coding.strip().lower()
            if coding == "gzip":
                allow = allow or _gzip_quality(params) > 0
            elif coding == "*":
                wildcard = wildcard or _gzip_quality(params) > 0
    return wildcard if allow is None else allow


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
