"""Typed multipart/form-data parsing for Rapis."""

from __future__ import annotations

import re
from collections.abc import Sequence
from types import ModuleType, UnionType
from typing import TYPE_CHECKING, Any, Union, get_args, get_origin

import msgspec

from rapis._annotations import strip_annotated
from rapis.exceptions import HTTPError
from rapis.types import Param, Parser, ParserCallable, Request

if TYPE_CHECKING:
    from multipart import MultipartSegment

_BOUNDARY = re.compile(r"[a-zA-Z0-9'()+_,./:=? -]{1,70}")


class UploadFile(msgspec.Struct, frozen=True):
    """An uploaded file buffered in memory; filename and type are untrusted."""

    filename: str
    content_type: str | None
    data: bytes


class MultipartParser(Parser):
    """Bind multipart text and file parts to typed handler parameters.

    Install the `multipart` extra and decorate a route with
    `@MultipartParser()`. Use `UploadFile` for files and `list[T]` for
    repeated names. `fields` can select only some handler parameters.
    The whole request is buffered up to `max_body_size` bytes (8 MiB by
    default), and at most `max_parts` parts are accepted (100 by default).
    """

    needs_body = True

    def __init__(
        self,
        fields: Sequence[str] | None = None,
        *,
        max_body_size: int = 8 * 1024 * 1024,
        max_parts: int = 100,
    ) -> None:
        if max_body_size < 1 or max_parts < 1:
            raise ValueError("multipart limits must be positive")
        self.fields = fields
        self.max_body_size = max_body_size
        self.max_parts = max_parts

    def build(self, params: list[Param]) -> ParserCallable:
        try:
            import multipart

            # A similarly named package also uses the multipart namespace.
            if not hasattr(multipart, "PushMultipartParser"):
                raise ImportError(
                    "the installed multipart module is incompatible"
                )
        except ImportError as exc:
            raise RuntimeError(
                "MultipartParser requires the rapis[multipart] extra"
            ) from exc

        model = msgspec.defstruct(
            "MultipartParams",
            [
                (p.name, p.type) if p.required else (p.name, p.type, p.default)
                for p in params
            ],
            kw_only=True,
        )
        repeated = {p.name: _is_list(p.type) for p in params}

        def parse(req: Request) -> dict[str, Any]:
            values = _read_parts(req, multipart, self.max_parts, repeated)
            return msgspec.structs.asdict(
                msgspec.convert(values, model, strict=False)
            )

        return parse


def _read_parts(
    req: Request,
    backend: ModuleType,
    max_parts: int,
    repeated: dict[str, bool],
) -> dict[str, Any]:
    content_type, options = backend.parse_options_header(
        req.scope.headers.get("content-type", "")
    )
    if content_type != "multipart/form-data":
        raise HTTPError(415, "Expected multipart/form-data")
    boundary = options.get("boundary", "")
    if not _BOUNDARY.fullmatch(boundary) or boundary.endswith(" "):
        raise HTTPError(400, "Invalid multipart boundary")

    values: dict[str, Any] = {}
    part: MultipartSegment | None = None
    chunks: list[bytes] = []
    try:
        with backend.PushMultipartParser(
            boundary,
            max_segment_count=max_parts,
            strict=True,
        ) as parser:
            for event in parser.parse(req.body):
                if isinstance(event, backend.MultipartSegment):
                    part = event if event.name in repeated else None
                elif part is not None and event is None:
                    _store(values, repeated, part, chunks)
                    chunks.clear()
                    part = None
                elif part is not None:
                    chunks.append(event)
    except backend.ParserLimitReached as exc:
        raise HTTPError(413, "Multipart form limit exceeded") from exc
    except backend.ParserError as exc:
        raise HTTPError(400, "Malformed multipart form") from exc
    return values


def _is_list(tp: Any) -> bool:
    tp = strip_annotated(tp)
    origin = get_origin(tp)
    if origin in (Union, UnionType):
        return any(_is_list(arg) for arg in get_args(tp))
    return origin is list or tp is list


def _store(
    values: dict[str, Any],
    repeated: dict[str, bool],
    part: MultipartSegment,
    chunks: list[bytes],
) -> None:
    name = part.name
    if name is None:
        raise HTTPError(400, "Missing multipart field name")
    data = b"".join(chunks)
    value: str | UploadFile
    if part.filename is not None:
        value = UploadFile(part.filename, part.content_type, data)
    else:
        try:
            value = data.decode(part.charset or "utf-8")
        except (LookupError, ValueError) as exc:
            raise HTTPError(400, "Invalid multipart text encoding") from exc

    if repeated[name]:
        values.setdefault(name, []).append(value)
    elif name in values:
        raise HTTPError(400, "Duplicate scalar multipart field")
    else:
        values[name] = value
