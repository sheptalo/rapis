from collections.abc import Sequence

from rapis.types import Handler, Request, Response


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
        allowed = "*" if self.any_origin else origin
        if request.scope.method == "OPTIONS" and headers.get(
            "access-control-request-method"
        ):
            cors = [
                ("access-control-allow-origin", allowed),
                ("vary", "origin"),
                *self.preflight,
            ]
            if requested := headers.get("access-control-request-headers"):
                cors.append(("access-control-allow-headers", requested))
            return Response(204, cors)
        response = await handler(request)
        response.headers = response.headers + [
            ("access-control-allow-origin", allowed),
            ("vary", "origin"),
        ]
        return response
