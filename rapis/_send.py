"""File and streaming responses on RSGI 1.6."""

import asyncio
import mimetypes
import os
import re
import stat
from collections.abc import AsyncIterator
from dataclasses import dataclass
from email.utils import formatdate
from urllib.parse import quote

from rapis.exceptions import HTTPError
from rapis.responses import FileResponse, StreamingResponse
from rapis.types import Headers, HttpProtocol, HttpStream, Response, Scope

_RANGE = re.compile(r"bytes=([0-9]*)-([0-9]*)", re.IGNORECASE | re.ASCII)


def send_bodyless(proto: HttpProtocol, response: Response) -> None:
    """Suppress status-forbidden bodies without mutating shared responses.

    A caller may supply a representation Content-Length for 304.
    1xx/204 cannot carry Content-Length; 205 must carry no content.
    """
    status = response.status
    headers = [
        (name, value)
        for name, value in response.headers
        if name.lower() != "transfer-encoding"
        and (status == 304 or name.lower() != "content-length")
    ]
    if status == 205:
        headers.append(("content-length", "0"))
    proto.response_bytes(status, headers, b"")


def _without_body(status: int) -> bool:
    return status < 200 or status in (204, 205, 304)


def _default_header(headers: Headers, name: str, value: str) -> None:
    if not any(key.lower() == name for key, _ in headers):
        headers.append((name, value))


def _number(digits: str, size: int) -> int:
    # Clamp enormous decimal values before converting to an integer.
    digits = digits.lstrip("0") or "0"
    if len(digits) > len(str(size)):
        return size + 1
    return min(int(digits), size + 1)


def _byte_range(value: str, size: int) -> tuple[int, int] | None:
    """Return an exclusive-end range, None to ignore, or raise for 416."""
    match = _RANGE.fullmatch(value.strip())
    if not match:
        # Multiple ranges and unknown units can be ignored (RFC 9110).
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if first:
        start = _number(first, size)
        end = _number(last, size) if last else size
        if last and start > end:
            return None
        if start < size:
            return start, min(end + 1, size)
    elif size and (length := _number(last, size)):
        return max(0, size - length), size
    raise HTTPError(416, "Range not satisfiable")


def _request_header(scope: Scope, name: str) -> str:
    get_all = getattr(scope.headers, "get_all", None)
    if get_all is not None:
        return ",".join(get_all(name))
    return scope.headers.get(name, "")


def _allow_range(scope: Scope, headers: Headers) -> bool:
    condition = _request_header(scope, "if-range").strip()
    if not condition:
        return True
    # Match only an explicitly supplied strong ETag. Date validation
    # requires a strong Last-Modified validator; otherwise send the file.
    return condition.startswith('"') and any(
        name.lower() == "etag" and value == condition
        for name, value in headers
    )


@dataclass(slots=True)
class FileTransfer:
    """Prepared file metadata; no response has been sent yet."""

    path: str
    status: int
    headers: Headers
    range: tuple[int, int] | None = None
    empty: bool = False

    def send(self, proto: HttpProtocol) -> None:
        if self.empty:
            proto.response_empty(self.status, self.headers)
        elif self.range is None:
            proto.response_file(self.status, self.headers, self.path)
        else:
            start, end = self.range
            proto.response_file_range(
                self.status, self.headers, self.path, start, end
            )


async def _stat_file(path: str) -> os.stat_result:
    try:
        info = await asyncio.to_thread(os.stat, path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise HTTPError(404, "File not found") from exc
    except PermissionError as exc:
        raise HTTPError(403, "File is not accessible") from exc
    if not stat.S_ISREG(info.st_mode):
        raise HTTPError(404, "File not found")
    return info


async def prepare_file(scope: Scope, response: FileResponse) -> FileTransfer:
    path = os.fspath(response.path)
    info = await _stat_file(path)
    size = info.st_size
    status = response.status
    excluded = {"content-range", "transfer-encoding"}
    if status != 304:
        excluded.add("content-length")
    headers = [
        (name, value)
        for name, value in response.headers
        if name.lower() not in excluded
    ]
    media_type = (
        response.media_type
        or mimetypes.guess_type(path)[0]
        or "application/octet-stream"
    )
    _default_header(headers, "content-type", media_type)
    _default_header(
        headers, "last-modified", formatdate(info.st_mtime, usegmt=True)
    )
    if response.filename is not None:
        filename = quote(response.filename, safe="")
        _default_header(
            headers,
            "content-disposition",
            f"attachment; filename*=UTF-8''{filename}",
        )

    if _without_body(status):
        if status == 205:
            headers.append(("content-length", "0"))
        return FileTransfer(path, status, headers, empty=True)

    _default_header(headers, "accept-ranges", "bytes")
    if (
        status == 200
        and scope.method == "GET"
        and _allow_range(scope, headers)
    ):
        try:
            bounds = _byte_range(_request_header(scope, "range"), size)
        except HTTPError:
            headers.extend(
                [
                    ("content-range", f"bytes */{size}"),
                    ("content-length", "0"),
                ]
            )
            return FileTransfer(path, 416, headers, empty=True)
        if bounds is not None:
            start, end = bounds
            headers.extend(
                [
                    ("content-range", f"bytes {start}-{end - 1}/{size}"),
                    ("content-length", str(end - start)),
                ]
            )
            return FileTransfer(path, 206, headers, bounds)

    headers.append(("content-length", str(size)))
    return FileTransfer(
        path, status, headers, empty=scope.method == "HEAD" or size == 0
    )


async def send_stream(
    scope: Scope, proto: HttpProtocol, response: StreamingResponse
) -> None:
    headers = [
        (key, value)
        for key, value in response.headers
        if key.lower() != "transfer-encoding"
    ]
    _default_header(headers, "content-type", response.media_type)
    if _without_body(response.status):
        headers = [
            (key, value)
            for key, value in headers
            if key.lower() != "content-length" or response.status == 304
        ]
        if response.status == 205:
            headers.append(("content-length", "0"))
    if scope.method == "HEAD" or _without_body(response.status):
        iterator = aiter(response.stream)
        try:
            proto.response_empty(response.status, headers)
        finally:
            await _close_stream(iterator)
        return
    await _stream_until_disconnect(proto, response, headers)


async def _close_stream(iterator: AsyncIterator[bytes | str]) -> None:
    if (close := getattr(iterator, "aclose", None)) is not None:
        await close()


async def _write_chunks(
    transport: HttpStream, iterator: AsyncIterator[bytes | str]
) -> None:
    async for chunk in iterator:
        if isinstance(chunk, bytes):
            if chunk:
                await transport.send_bytes(chunk)
        elif isinstance(chunk, str):
            if chunk:
                await transport.send_str(chunk)
        else:
            raise TypeError("Stream chunks must be bytes or str")
        # Granian 2.x can complete a write without yielding. Give the
        # disconnect watcher a chance to run even for synchronous yields.
        await asyncio.sleep(0)


async def _stream_until_disconnect(
    proto: HttpProtocol,
    response: StreamingResponse,
    headers: Headers,
) -> None:
    async def watch() -> None:
        await proto.client_disconnect()

    started = False
    closing = False
    close_error: BaseException | None = None

    async def write() -> None:
        nonlocal started, closing, close_error
        started = True
        iterator = aiter(response.stream)
        try:
            transport = proto.response_stream(response.status, headers)
            await _write_chunks(transport, iterator)
        finally:
            # Finalize in the task and context that consumed the iterator.
            closing = True
            try:
                await _close_stream(iterator)
            except BaseException as exc:
                close_error = exc
                raise

    disconnect: asyncio.Task[None] | None = None
    writer: asyncio.Task[None] | None = None
    try:
        disconnect = asyncio.create_task(watch())
        writer = asyncio.create_task(write())
        done, _ = await asyncio.wait(
            (writer, disconnect), return_when=asyncio.FIRST_COMPLETED
        )
        if disconnect in done:
            disconnect.result()
        else:
            writer.result()
    finally:
        if writer is not None and not closing:
            writer.cancel()
        if disconnect is not None:
            disconnect.cancel()
        await asyncio.gather(
            *(task for task in (writer, disconnect) if task is not None),
            return_exceptions=True,
        )
        if not started:
            await _close_stream(aiter(response.stream))
        if close_error is not None:
            raise close_error
