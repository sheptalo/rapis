import re
from collections.abc import Sequence

import msgspec

from rapis.types import Handler, Headers, Request, Response


class CORSMiddleware:
    """Add CORS headers and handle browser preflight requests.

    Install as the first root outer middleware to cover all HTTP responses.
    An explicit origin allowlist is required when allowing credentials;
    the wildcard must not be used with credentials. By default requested
    preflight header names are echoed, including Authorization.

    Set `expose_headers` to let browser scripts read additional response
    headers on allowed origins. An empty list keeps handler-provided
    exposure headers; a nonempty list replaces them. With credentials,
    list explicit names instead of "*".

    Preflight requests check the configured origin and method independently
    of route matching. A successful preflight is not authorization to call
    a route. Ordinary HTTP requests still use normal application dispatch.
    """

    def __init__(
        self,
        allow_origins: Sequence[str] = ("*",),
        allow_methods: Sequence[str] = (
            "GET",
            "HEAD",
            "OPTIONS",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        ),
        max_age: int = 600,
        *,
        allow_credentials: bool = False,
        expose_headers: Sequence[str] = (),
    ) -> None:
        self.origins = frozenset(allow_origins)
        self.any_origin = "*" in self.origins
        if allow_credentials and self.any_origin:
            raise ValueError("CORS credentials require explicit origins")
        if max_age < 0:
            raise ValueError("max_age must be non-negative")
        self.allow_credentials = allow_credentials
        if isinstance(expose_headers, str) or any(
            not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", header)
            for header in expose_headers
        ):
            raise ValueError("expose_headers must contain HTTP header names")
        if allow_credentials and "*" in expose_headers:
            raise ValueError(
                "CORS credentials require explicit exposed headers"
            )
        self.exposed_headers = ", ".join(expose_headers)
        self._managed_headers: tuple[str, ...] = (
            "access-control-allow-origin",
            "access-control-allow-credentials",
        )
        if self.exposed_headers:
            self._managed_headers += ("access-control-expose-headers",)
        methods = tuple(
            dict.fromkeys(method.upper() for method in allow_methods)
        )
        self.methods = frozenset(methods)
        self.any_method = "*" in self.methods
        self.allowed_methods = ", ".join(methods)
        self.max_age = str(max_age)

    def _allowed_origin(self, request: Request) -> str | None:
        origin = _single_header(request, "origin")
        if not origin or "," in origin:
            return None
        if self.any_origin:
            return "*"
        return origin if origin in self.origins else None

    def _origin_headers(self, allowed: str | None) -> Headers:
        if allowed is None:
            return []
        headers = [("access-control-allow-origin", allowed)]
        if self.allow_credentials:
            headers.append(("access-control-allow-credentials", "true"))
        return headers

    def _decorate(self, response: Response, request: Request) -> Response:
        """Apply this policy to a response, including a mapped error."""
        allowed = self._allowed_origin(request)
        # Keep duplicate unrelated headers (e.g. Set-Cookie) and subclasses.
        # Replace managed CORS headers rather than mutating shared responses.
        headers = [
            (key, value)
            for key, value in response.headers
            if key.lower() not in self._managed_headers
        ]
        headers.extend(self._origin_headers(allowed))
        if allowed is not None and self.exposed_headers:
            headers.append(
                ("access-control-expose-headers", self.exposed_headers)
            )
        if not any(
            key.lower() == "vary"
            and any(
                entry.strip().lower() in ("origin", "*")
                for entry in value.split(",")
            )
            for key, value in headers
        ):
            headers.append(("vary", "origin"))
        return msgspec.structs.replace(response, headers=headers)

    async def __call__(self, handler: Handler, request: Request) -> Response:
        headers = request.scope.headers
        if (
            request.scope.method == "OPTIONS"
            and (method := headers.get("access-control-request-method"))
            and headers.get("origin")
        ):
            allowed = self._allowed_origin(request)
            method = _single_header(request, "access-control-request-method")
            preflight_vary = [
                (
                    "vary",
                    "origin, access-control-request-method, "
                    "access-control-request-headers",
                ),
            ]
            if (
                allowed is None
                or not method
                or "," in method
                or (method not in self.methods and not self.any_method)
            ):
                return Response(400, preflight_vary)
            # A wildcard is not a wildcard under credentialed Fetch.
            methods = (
                method
                if self.any_method and self.allow_credentials
                else self.allowed_methods
            )
            cors = [
                *self._origin_headers(allowed),
                *preflight_vary,
                ("access-control-allow-methods", methods),
                ("access-control-max-age", self.max_age),
            ]
            if requested := headers.get("access-control-request-headers"):
                cors.append(("access-control-allow-headers", requested))
            return Response(204, cors)
        return self._decorate(await handler(request), request)


def _single_header(request: Request, name: str) -> str | None:
    headers = request.scope.headers
    get_all = getattr(headers, "get_all", None)
    if get_all is not None:
        values = get_all(name)
        return values[0] if len(values) == 1 else None
    return headers.get(name)
