import inspect
import re
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from io import SEEK_END, BytesIO
from typing import Any, Literal, Protocol

import msgspec

from rapis._cookies import cookie_header, parse_cookies
from rapis.exceptions import HTTPError

try:
    from rapis._speedups import parse_query as parse_query
except ImportError:
    from rapis._query import parse_query as parse_query

SERIALIZER_LITERAL = "__rapis_serializer__"
PARSER_LITERAL = "__rapis_parsers__"
_DEFAULT_MAX_BODY_SIZE = 8 * 1024 * 1024


type Header = tuple[str, str]
type Headers = list[Header]
type Step = Callable[[Request, dict[str, Any]], None]
type Walked = tuple[
    HandlerSpec, str, tuple[Middleware, ...], Parser | None, Serializer | None
]
type Dynamic = tuple[dict[str, Any], list[tuple[str, int]]]
type Matcher = tuple[
    Callable[[str], re.Match[str] | None], dict[int | None, Dynamic]
]
PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class HttpStream(Protocol):
    """RSGI stream transport; await each write before producing more."""

    def send_bytes(self, data: bytes) -> Awaitable[None]: ...
    def send_str(self, data: str) -> Awaitable[None]: ...


class HttpProtocol(Protocol):
    """The RSGI server interface for an HTTP exchange.

    Use `await request.read()` for bounded, cached body access. Rapis
    sends the final `Response` through this protocol; handlers normally
    return rather than send it. Direct reads through this low-level
    protocol bypass the application limit and body cache; do not mix
    them with `Request.read()` or body parsers.
    """

    async def __call__(self) -> bytes: ...
    def __aiter__(self) -> AsyncIterator[bytes]: ...
    async def client_disconnect(self) -> None: ...
    def response_empty(self, status: int, headers: Headers) -> None: ...
    def response_str(
        self, status: int, headers: Headers, body: str
    ) -> None: ...
    def response_bytes(
        self, status: int, headers: Headers, body: bytes
    ) -> None: ...
    def response_file(
        self, status: int, headers: Headers, file: str
    ) -> None: ...
    def response_file_range(
        self, status: int, headers: Headers, file: str, start: int, end: int
    ) -> None: ...
    def response_stream(self, status: int, headers: Headers) -> HttpStream: ...


class Scope(
    Protocol
):  # source: https://github.com/emmett-framework/granian/blob/v2.8.10/docs/spec/RSGI.md
    """Request metadata supplied by the RSGI server.

    Use `request.scope` for the HTTP method, headers and raw URL data.
    Use `request.query` for parsed query values.
    """

    proto: Literal["http", "ws"]
    rsgi_version: str
    http_version: str
    server: str
    client: str
    scheme: str
    method: str
    path: str
    query_string: str
    headers: Mapping[str, str]
    authority: str | None


class Response(msgspec.Struct):
    """An HTTP response with a status code, header pairs and a bytes body.

    Return it directly from a handler annotated with `-> Response` to
    control the wire response, for example
    `Response(302, [("Location", "/login")])` for a redirect.
    """

    status: int = 200
    headers: Headers = msgspec.field(default_factory=list)
    body: bytes = b""

    def set_cookie(
        self,
        key: str,
        value: str = "",
        *,
        max_age: int | None = None,
        path: str = "/",
        domain: str | None = None,
        secure: bool = True,
        httponly: bool = True,
        samesite: Literal["lax", "strict", "none"] = "lax",
    ) -> None:
        """Append a Set-Cookie header.

        Cookies default to Secure, HttpOnly and SameSite=Lax. For local
        HTTP development, explicitly pass `secure=False`. Use a separate
        call for each cookie; Set-Cookie headers are never combined.
        """
        self.headers.append(
            (
                "set-cookie",
                cookie_header(
                    key,
                    value,
                    max_age,
                    path,
                    domain,
                    secure,
                    httponly,
                    samesite,
                ),
            )
        )

    def delete_cookie(
        self,
        key: str,
        *,
        path: str = "/",
        domain: str | None = None,
        secure: bool = True,
        httponly: bool = True,
        samesite: Literal["lax", "strict", "none"] = "lax",
    ) -> None:
        """Expire a cookie using the same path and domain as when set."""
        self.headers.append(
            (
                "set-cookie",
                cookie_header(
                    key,
                    "",
                    0,
                    path,
                    domain,
                    secure,
                    httponly,
                    samesite,
                    expires="Thu, 01 Jan 1970 00:00:00 GMT",
                ),
            )
        )


class Request(msgspec.Struct):
    """The current HTTP request, injected into any parameter typed `Request`.

    `scope` exposes server metadata; `path_params` contains raw path
    strings, and `query` parses the query string on first access. Use
    `state` to share values with middleware on this request. Use
    `await request.read()` to read and cache the bounded body, or
    `request.body` after a parser has read it. Access `cookies` to
    lazily parse request cookies.
    """

    scope: Scope
    proto: HttpProtocol
    path_params: dict[str, str] = msgspec.field(default_factory=dict)
    state: dict[str, Any] = msgspec.field(default_factory=dict)
    body: bytes = b""
    _query: dict[str, str] | None = None
    _body_limit: int | None = _DEFAULT_MAX_BODY_SIZE
    _body_state: Literal[
        "unread", "reading", "read", "too_large", "failed"
    ] = "unread"
    _cookies: dict[str, str] | None = None

    async def read(self) -> bytes:
        """Read the body once, respecting the application and route caps.

        Sequential reads return the cached bytes (including an empty body).
        A concurrent first read or a retry after a failed transport read is
        rejected; a body that exceeds the limit cannot be read again.
        Direct reads from `proto` are outside this cache. Assigning to
        `body` does not mark the transport as read.
        """
        if self._body_state != "unread":
            return self._cached_body()
        self._body_state = "reading"
        limit = self._body_limit
        try:
            if limit is None:
                self.body = await self.proto()
            else:
                remaining = limit
                first = b""
                buffer = None
                async for chunk in self.proto:
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise HTTPError(413, "Request body too large")
                    if buffer is None:
                        if not first:
                            first = (
                                chunk if type(chunk) is bytes else bytes(chunk)
                            )
                            del chunk
                            continue
                        if not chunk:
                            continue
                        # Only allocate for multiple non-empty chunks.
                        buffer = BytesIO(first)
                        buffer.seek(0, SEEK_END)
                        first = b""
                    buffer.write(chunk)
                    del chunk
                self.body = first if buffer is None else buffer.getvalue()
        except BaseException as exc:
            self._body_state = (
                "too_large"
                if isinstance(exc, HTTPError) and exc.status == 413
                else "failed"
            )
            raise
        self._body_state = "read"
        # A route cap can be narrowed during an outer middleware read.
        if self._body_limit is not None and self._body_limit != limit:
            self._set_body_limit(self._body_limit)
        return self.body

    def _cached_body(self) -> bytes:
        if self._body_state == "read":
            return self.body
        if self._body_state == "too_large":
            raise HTTPError(413, "Request body too large")
        raise RuntimeError(
            "Request body reading is already in progress or failed"
        )

    def _set_body_limit(self, limit: int | None) -> None:
        """Apply the compiled limit, including to a cached body."""
        self._body_limit = limit
        if (
            limit is not None
            and self._body_state == "read"
            and len(self.body) > limit
        ):
            self._body_state = "too_large"
            raise HTTPError(413, "Request body too large")

    @property
    def cookies(self) -> dict[str, str]:
        """Parse all Cookie headers; duplicate names use the last value."""
        if self._cookies is None:
            self._cookies = parse_cookies(self.scope.headers)
        return self._cookies

    @property
    def query(self) -> dict[str, str]:
        if self._query is None:
            qs = self.scope.query_string
            self._query = parse_query(qs) if qs else {}
        return self._query


@dataclass(frozen=True, slots=True)
class Param:
    """One handler parameter as seen by `Parser.build()`.

    Use `name` as the key in the parsed arguments and `type` for
    conversion. If `required` is false, `default` holds the Python
    default value; otherwise it is `inspect.Parameter.empty`.
    """

    name: str
    type: Any
    default: Any

    @property
    def required(self) -> bool:
        return self.default is inspect.Parameter.empty


type Handler = Callable[[Request], Awaitable[Response]]
type ExceptionHandler[T] = Callable[[T, Request], Response]


class Middleware(Protocol):
    """An async callable that wraps the next handler.

    Implement `__call__(handler, request)` and return
    `await handler(request)`, or return a `Response` to stop the chain.
    Add an instance to `router.middlewares` to cover routes on that router
    and its children. The root's `outer_middlewares` wraps dispatch
    itself, including unmatched requests.

    Inner middleware can declare optional `provides = ("user",)`.
    Write `request.state["user"]` before calling the next handler to
    supply an argument named `user`. A regular middleware can omit
    `provides`; outer middleware does not declare injectable arguments.
    """

    async def __call__(
        self, handler: Handler, request: Request
    ) -> Response: ...


type ParserCallable = Callable[[Request], dict[str, Any]]


class Parser:
    """Build a function that binds request data to handler arguments.

    Use a parser instance as a route decorator, or assign it to
    `router.parser` as a default. Explicit route parsers replace the
    router default. Set `fields` to the names you handle, or to `None`
    to take arguments not claimed by another source. Named fields must
    exist on every handler the parser is applied to. Set `needs_body`
    to `True` if you read `request.body`.

    `build(params)` runs during route compilation with only the parameters
    assigned to this parser. Return a synchronous callable that accepts a
    `Request` and returns a dict of keyword arguments for the handler.
    Body parsers can set `max_body_size` to limit bytes while reading;
    the smallest limit among the application cap and the route's
    selected body parsers applies.
    """

    fields: Sequence[str] | None
    needs_body: bool
    max_body_size: int | None = None

    def __call__[F: Callable[..., Any]](self, func: F) -> F:
        func.__dict__.setdefault(PARSER_LITERAL, []).append(self)
        return func

    def build(self, params: list[Param]) -> ParserCallable:
        raise NotImplementedError


type SerializerCallable = Callable[[Any], Response]


class Serializer:
    """Build a function that turns a handler result into a `Response`.

    Use an instance as a route decorator or set `router.serializer`
    as a default. A route serializer overrides the router default;
    Rapis uses JSON when neither is configured.

    `build(tp, status)` receives the handler's return annotation
    (`inspect.Parameter.empty` if omitted) and the configured route
    status. It runs during route compilation. Return a synchronous
    callable that accepts the handler result and returns a `Response`.
    """

    def __call__[F: Callable[..., Any]](self, func: F) -> F:
        setattr(func, SERIALIZER_LITERAL, self)
        return func

    def build(self, tp: Any, status: int) -> SerializerCallable:
        raise NotImplementedError


@dataclass(slots=True)
class HandlerSpec:
    """Route registration data passed from `Router` to the builder."""

    func: Callable[..., Awaitable[Any]]
    path: str
    methods: tuple[str, ...]
    status: int
