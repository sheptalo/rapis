import asyncio
import json
from types import SimpleNamespace
from urllib.parse import urlencode

import msgspec
import pytest

from rapis import App, Handler, MsgSpecParser, Request, Response, Router
from rapis._build.grouping import group_routes

TOKENS = [
    "0",
    "00",
    "007",
    "7",
    "42",
    "99999999999999999999",
    "-3",
    "-0",
    "+7",
    " 7",
    "7 ",
    "1_000",
    "7.0",
    "1e3",
    "abc",
    "١٢",  # арабско-индийские цифры
    "７",  # полноширинная цифра
    "²",  # надстрочный индекс, isdigit() = True
]


class Proto:
    def __init__(self) -> None:
        self.status = 0
        self.headers: list[tuple[str, str]] = []
        self.body = b""

    async def __call__(self) -> bytes:
        return b""

    def response_bytes(
        self, status: int, headers: list[tuple[str, str]], body: bytes
    ) -> None:
        self.status, self.headers, self.body = status, headers, body


def request(app: App, path: str, method: str, query: str = "") -> Proto:
    proto = Proto()
    scope = SimpleNamespace(
        method=method, path=path, query_string=query, headers={}
    )
    asyncio.run(app.__rsgi__(scope, proto))
    return proto


def call(app: App, path: str, query: str = "") -> tuple[int, bytes]:
    proto = request(app, path, "GET", query)
    return proto.status, proto.body


def test_missing_numeric_path_field_still_raises_key_error() -> None:
    router = Router()

    async def remove(handler: Handler, request: Request) -> Response:
        del request.path_params["n"]
        return await handler(request)

    router.middlewares.append(remove)

    @router.get("/{n}/{name}")
    async def read(n: int, name: str) -> str:
        return name * n

    def missing(exc: KeyError, _req: Request) -> Response:
        return Response(409, body=str(exc.args[0]).encode())

    app = App(router, exception_handlers={KeyError: missing})
    assert call(app, "/2/test") == (409, b"n")


@pytest.mark.parametrize("size", [2, 3, 31, 32, 64])
def test_terminal_paths_keep_first_template_and_static_priority(
    size: int,
) -> None:
    router = Router()

    @router.post("/items/{slug}")
    @router.get("/items/{slug}")
    async def item(slug: str, req: Request) -> dict[str, str]:
        assert req.path_params == {"slug": slug}
        return req.path_params

    @router.route("/items/{other}")
    async def shadowed(other: str) -> str:
        return other

    @router.get("/items/new")
    async def fixed() -> str:
        return "fixed"

    prefixes = [f"/items/v{i}/details" for i in range(size - 2)]
    for prefix in prefixes:
        router.get(prefix + "/{slug}")(item)
    app = App(router)
    assert call(app, "/items/new") == (200, b'"fixed"')
    assert request(app, "/items/new", "POST").status == 405
    assert call(app, "/items/007") == (200, b'{"slug":"007"}')
    denied = request(app, "/items/007", "DELETE")
    assert (denied.status, denied.headers) == (
        405,
        [("allow", "GET, HEAD, OPTIONS, POST")],
    )
    for prefix in prefixes:
        assert call(app, prefix + "/42") == (200, b'{"slug":"42"}')
        assert call(app, prefix + "/")[0] == 404


def test_terminal_prefixes_preserve_wildcards_and_segment_boundaries() -> None:
    router = Router()

    @router.route("/{name}")
    async def root(name: str) -> str:
        return name

    @router.route("/api//{key}")
    async def wildcard(key: str) -> str:
        return f"any:{key}"

    @router.post("/api//{key}")
    async def post(key: str) -> str:
        return f"post:{key}"

    app = App(router)
    assert call(app, "/hello") == (200, b'"hello"')
    assert request(app, "/api//x", "POST").body == b'"post:x"'
    assert request(app, "/api//x", "PUT").body == b'"any:x"'
    for path in ("hello", "/", "/api/x", "/api//", "/api//x/y", "/bad//x"):
        assert call(app, path)[0] == 404


@pytest.mark.parametrize("nested", [False, True])
def test_grouped_patterns_verify_each_literal_and_capture(
    nested: bool,
) -> None:
    router = Router()
    root = "/api.+/{org}" if nested else "/api.+"
    prefix = "/api.+/team" if nested else "/api.+"
    keys = ["", "a", "ab", "[a]+", "x|y", *map(str, range(32))]

    def register(key: str) -> None:
        @router.get(f"{root}/{key}/p.{{value}}")
        async def route(value: str, org: str = "") -> list[str]:
            return [key, org, value]

    for key in keys:
        register(key)
    app = App(router)
    for key in keys:
        status, body = call(app, f"{prefix}/{key}/p.42")
        assert status == 200
        assert json.loads(body) == [key, "team" if nested else "", "42"]
    for suffix in ("ab", "a/", "a/p.", "aa/p.42", "x/p.42", "a/pX42"):
        assert call(app, f"{prefix}/{suffix}")[0] == 404
    assert call(app, prefix.replace("api.+", "other") + "/a/p.42")[0] == 404


@pytest.mark.parametrize("suffix", ["", "/{key}"])
def test_shared_templates_keep_registration_order(suffix: str) -> None:
    router = Router()

    async def short(key: str) -> str:
        return key

    async def nested(team: str, key: str = "") -> list[str]:
        return [team, key]

    for i in range(16):
        router.get(f"/api/r{i}/{{key}}")(short)
        router.post(f"/api/{{team}}/resource{i}" + suffix)(nested)

    groups = group_routes({spec.path: {} for spec in router.handlers})
    assert groups.overlap is not None
    assert len(groups.overlap.local[1]) == len(groups.overlap.shared[1]) == 16
    app = App(router)
    assert call(app, "/api/r15/a") == (200, b'"a"')
    path = "/api/r15/resource0" + ("/b" if suffix else "")
    assert json.loads(request(app, path, "POST").body) == [
        "r15",
        "b" if suffix else "",
    ]
    assert call(app, path)[0] == 405
    assert call(app, path + "/extra")[0] == 404
    assert call(app, "/api")[0] == 404
    assert call(app, "/api/r1")[0] == 404
    assert call(app, "/api/r1/resource15") == (200, b'"resource15"')
    assert call(app, "/api/r0/resource15") == (200, b'"resource15"')
    assert request(app, "/api/r0/resource15", "POST").status == 405


@pytest.mark.parametrize("raw", TOKENS)
def test_int_path_param_matches_msgspec(raw: str) -> None:
    router = Router()

    @router.get("/items/{item_id}")
    async def item(item_id: int) -> dict[str, int]:
        return {"v": item_id}

    oracle = msgspec.defstruct("PathParams", [("item_id", int)], kw_only=True)
    status, body = call(App(router), f"/items/{raw}")
    try:
        value = msgspec.convert({"item_id": raw}, oracle, strict=False)
    except msgspec.ValidationError as exc:
        assert status == 400
        assert json.loads(body) == {"detail": str(exc)}
    else:
        assert status == 200
        assert json.loads(body) == {"v": value.item_id}


@pytest.mark.parametrize("raw", [*TOKENS, "", None])
def test_single_query_int_matches_msgspec(raw: str | None) -> None:
    router = Router()

    @router.get("/")
    @MsgSpecParser()
    async def item(*, limit: int = 5) -> int:
        return limit

    values = {} if raw is None else {"limit": raw}
    status, body = call(App(router), "/", urlencode(values))
    model = msgspec.defstruct("Params", [("limit", int, 5)], kw_only=True)
    try:
        expected = msgspec.convert(values, model, strict=False)
    except msgspec.ValidationError as exc:
        assert status == 400
        assert json.loads(body) == {"detail": str(exc)}
    else:
        assert status == 200
        assert json.loads(body) == msgspec.structs.asdict(expected)["limit"]


@pytest.mark.parametrize(
    ("a", "b"), [("7", "x"), ("007", "x"), ("x", "y"), ("-1", "y")]
)
def test_mixed_path_params_match_msgspec(a: str, b: str) -> None:
    router = Router()

    @router.get("/pair/{a}/{b}")
    async def pair(a: int, b: str) -> dict[str, object]:
        return {"a": a, "b": b}

    oracle = msgspec.defstruct(
        "PathParams", [("a", int), ("b", str)], kw_only=True
    )
    status, body = call(App(router), f"/pair/{a}/{b}")
    try:
        value = msgspec.convert({"a": a, "b": b}, oracle, strict=False)
    except msgspec.ValidationError as exc:
        assert status == 400
        assert json.loads(body) == {"detail": str(exc)}
    else:
        assert status == 200
        assert json.loads(body) == {"a": value.a, "b": value.b}
