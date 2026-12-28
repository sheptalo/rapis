"""In-process HTTP testing for Rapis applications."""

import asyncio
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self, cast
from urllib.parse import unquote, urlencode

import msgspec

from rapis.app import App
from rapis.types import Header, Headers

type HeaderInput = Mapping[str, str] | Iterable[Header]
type Content = str | bytes | Iterable[bytes]
_UNSET = object()


def _header_pairs(headers: HeaderInput) -> Iterable[Header]:
    if isinstance(headers, Mapping):
        return cast(Mapping[str, str], headers).items()
    return headers


class HTTPHeaders(Mapping[str, str]):
    """Case-insensitive headers. Use get_all() for repeated values."""

    def __init__(self, headers: HeaderInput = ()) -> None:
        self._values: dict[str, list[str]] = {}
        pairs = _header_pairs(headers)
        for name, value in pairs:
            self._values.setdefault(name.lower(), []).append(value)

    def __getitem__(self, key: str) -> str:
        return self._values[key.lower()][0]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def get_all(self, key: str) -> list[str]:
        return list(self._values.get(key.lower(), ()))


@dataclass(frozen=True, slots=True)
class TestResponse:
    """A response captured from the application (without a network server)."""

    __test__ = False
    status_code: int
    headers: HTTPHeaders
    content: bytes

    @property
    def text(self) -> str:
        return self.content.decode("utf-8")

    def json(self) -> Any:
        return msgspec.json.decode(self.content)


@dataclass(slots=True)
class _Scope:
    method: str
    path: str
    query_string: str
    headers: Mapping[str, str]
    proto: Literal["http", "ws"] = "http"
    rsgi_version: str = "1.6"
    http_version: str = "1.1"
    server: str = "127.0.0.1:8000"
    client: str = "127.0.0.1:12345"
    scheme: str = "http"
    authority: str | None = None


class _TestStream:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []

    async def send_bytes(self, data: bytes) -> None:
        self.chunks.append(data)

    async def send_str(self, data: str) -> None:
        self.chunks.append(data.encode("utf-8"))


class _Protocol:
    def __init__(self, chunks: Iterable[bytes], method: str = "GET") -> None:
        self.method = method
        self._chunks: Iterable[bytes] | None = chunks
        self.response: TestResponse | None = None
        self._stream: _TestStream | None = None

    def _take_body(self) -> Iterable[bytes]:
        chunks = self._chunks
        if chunks is None:
            raise RuntimeError("Request body has already been consumed")
        self._chunks = None
        return chunks

    async def __call__(self) -> bytes:
        return b"".join(self._take_body())

    def __aiter__(self) -> AsyncIterator[bytes]:
        chunks = self._take_body()

        async def read() -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk

        return read()

    async def client_disconnect(self) -> None:
        # In-process requests remain connected until their response ends.
        await asyncio.Event().wait()

    def response_empty(self, status: int, headers: Headers) -> None:
        self.response_bytes(status, headers, b"")

    def response_str(self, status: int, headers: Headers, body: str) -> None:
        self.response_bytes(status, headers, body.encode("utf-8"))

    def response_bytes(
        self, status: int, headers: Headers, body: bytes
    ) -> None:
        if self.response is None:
            # Model the built-in server's bodyless HEAD framing, without
            # pretending to run the HTTP transport in process.
            if self.method == "HEAD":
                if (
                    body
                    and status >= 200
                    and status not in (204, 205, 304)
                    and not any(
                        key.lower() == "content-length" for key, _ in headers
                    )
                ):
                    headers = [*headers, ("content-length", str(len(body)))]
                body = b""
            self.response = TestResponse(status, HTTPHeaders(headers), body)

    def response_file(self, status: int, headers: Headers, file: str) -> None:
        self.response_bytes(status, headers, Path(file).read_bytes())

    def response_file_range(
        self, status: int, headers: Headers, file: str, start: int, end: int
    ) -> None:
        with Path(file).open("rb") as source:
            source.seek(start)
            self.response_bytes(status, headers, source.read(end - start))

    def response_stream(self, status: int, headers: Headers) -> _TestStream:
        if self.response is not None:
            raise RuntimeError("Response has already started")
        self.response_bytes(status, headers, b"")
        self._stream = _TestStream()
        return self._stream

    def finish(self) -> TestResponse:
        if self.response is None:
            raise RuntimeError("Application did not produce a response")
        if self._stream is None:
            return self.response
        return TestResponse(
            self.response.status_code,
            self.response.headers,
            b"".join(self._stream.chunks),
        )


class TestClient:
    """Run an App in process using a synchronous context manager.

    Startup, requests and shutdown share one asyncio event loop. Supply
    origin-form paths, optional query params, headers, content (bytes,
    text or iterable of byte chunks), or a JSON value. Responses expose
    the application's bytes and headers, without HTTP wire processing.
    This client cannot run inside a running event loop and doesn't
    simulate network I/O or disconnects. File and finite streaming responses
    are collected in memory.
    """

    __test__ = False

    def __init__(self, app: App) -> None:
        self.app = app
        self._runner: asyncio.Runner | None = None

    @staticmethod
    def _check_loop() -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        raise RuntimeError("TestClient requires a non-running event loop")

    def __enter__(self) -> Self:
        self._check_loop()
        if self._runner is not None:
            raise RuntimeError("TestClient is already active")
        runner = asyncio.Runner(loop_factory=asyncio.new_event_loop)
        try:
            self.app.__rsgi_init__(runner.get_loop())
        except BaseException:
            runner.close()
            raise
        self._runner = runner
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        runner = self._runner
        if runner is None:
            return
        self._check_loop()
        self._runner = None
        try:
            self.app.__rsgi_del__(runner.get_loop())
        finally:
            runner.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | Iterable[tuple[str, Any]] | None = None,
        headers: HeaderInput = (),
        content: Content | None = None,
        json: Any = _UNSET,
    ) -> TestResponse:
        """Make a request; content and json are mutually exclusive."""
        runner = self._runner
        if runner is None:
            raise RuntimeError("Use TestClient as a context manager")
        self._check_loop()
        if not path.startswith("/") or "#" in path:
            raise ValueError(
                "Expected an absolute request path without fragment"
            )
        path, _, query = path.partition("?")
        if params is not None:
            encoded = urlencode(
                cast(Mapping[str, Any], params)
                if isinstance(params, Mapping)
                else list(params),
                doseq=True,
            )
            if encoded:
                query = f"{query}&{encoded}" if query else encoded

        request_headers, chunks = _prepare_body(headers, content, json)
        scope = _Scope(method.upper(), unquote(path), query, request_headers)
        protocol = _Protocol(chunks, scope.method)

        async def run() -> TestResponse:
            await self.app.__rsgi__(scope, protocol)
            return protocol.finish()

        return runner.run(run())

    def get(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("DELETE", path, **kwargs)

    def head(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("HEAD", path, **kwargs)

    def options(self, path: str, **kwargs: Any) -> TestResponse:
        return self.request("OPTIONS", path, **kwargs)


def _prepare_body(
    headers: HeaderInput, content: Content | None, json: Any
) -> tuple[HTTPHeaders, Iterable[bytes]]:
    pairs = list(_header_pairs(headers))
    names = {name.lower() for name, _ in pairs}
    if "host" not in names:
        pairs.append(("host", "testserver"))

    if json is not _UNSET:
        if content is not None:
            raise ValueError("Specify either content or json, not both")
        content = msgspec.json.encode(json)
        if "content-type" not in names:
            pairs.append(("content-type", "application/json"))
    if isinstance(content, str):
        content = content.encode("utf-8")
    if isinstance(content, bytes):
        if "content-length" not in names and "transfer-encoding" not in names:
            pairs.append(("content-length", str(len(content))))
        chunks: Iterable[bytes] = (content,)
    else:
        chunks = () if content is None else content

    return HTTPHeaders(pairs), chunks
