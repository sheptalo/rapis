"""Partial development stub for multipart 1.3.x (defnull/multipart)."""

from collections.abc import Callable, Generator
from types import TracebackType
from typing import Self

class MultipartError(ValueError): ...
class ParserError(MultipartError): ...
class ParserLimitReached(MultipartError): ...  # noqa: N818

class MultipartSegment:
    name: str
    filename: str | None
    content_type: str | None
    charset: str | None
    def __init__(self, parser: PushMultipartParser) -> None: ...

class PushMultipartParser:
    def __init__(
        self,
        boundary: str | bytes | bytearray,
        content_length: int = ...,
        max_header_size: int = ...,
        max_header_count: int = ...,
        max_segment_size: float = ...,
        max_segment_count: float = ...,
        header_charset: str = ...,
        strict: bool = ...,
    ) -> None: ...
    def __enter__(self) -> Self: ...
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None: ...
    def parse(
        self, chunk: bytes | bytearray
    ) -> Generator[MultipartSegment | bytes | bytearray | None]: ...

def parse_options_header(
    header: str,
    options: dict[str, str] | None = ...,
    unquote: Callable[[str, bool], str] = ...,
) -> tuple[str, dict[str, str]]: ...
