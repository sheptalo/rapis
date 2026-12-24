import asyncio
import json
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import cast
from urllib.parse import parse_qsl, urlencode

import msgspec
import pytest

from rapis import (
    App,
    BuildError,
    CORSMiddleware,
    FromQuery,
    MsgSpecParser,
    Param,
    QueryParser,
    Router,
)
from rapis._build.grouping import _group_index, group_routes
from rapis._query import parse_query as python_parse_query
from rapis.parser import _query_groups
from rapis.types import Handler, ParserCallable, Request, Response, parse_query

TOKENS = [
    *"ab1=&;%+ /2F?#xAf9",
    *("é", "€", "😀", "\ud800"),
    *("%C3", "%A9", "%E2%82", "%FF", "%D0%BF", "%ED%A0%80", "%zz", "%4", "%%"),
]


@pytest.mark.parametrize(
    "parse", [python_parse_query, parse_query], ids=["python", "rapis"]
)
def test_parse_query_matches_parse_qsl(
    parse: Callable[[str], dict[str, str]],
) -> None:
    rnd = random.Random(0)
    cases = [
        "".join(rnd.choices(TOKENS, k=rnd.randint(0, 30)))
        for _ in range(20_000)
    ]
    cases.append("q=" + "%D0%BF" * 100)  # длиннее стекового буфера в C
    cases.extend(
        [
            "a+b=1&%61%20b=c%2Bd&x=%26%3D",
            "ключ=один+%2B+два&ключ=%D0%BF+%2B",
        ]
    )
    for qs in cases:
        expected = dict(parse_qsl(qs, keep_blank_values=True))
        got = parse(qs)
        assert got == expected, qs
        assert list(got) == list(expected), qs


def test_repeated_query_matches_parse_qsl() -> None:
    rng = random.Random(246)
    names = {"q", "x", "a b", "ключ", ""}
    tokens = ["q", "x", "a+b", "%71", "ключ", "unknown", ""]
    samples = [
        "q=&&x&=empty-key&q&",
        "q=a%26b&x=%FF&%71=%2b+%20&unknown=skip",
        "q=1&x=2&q=3&x=4",
        "q=" + "%D0%BF" * 100,
    ]
    samples.extend(
        "&".join(
            rng.choice(tokens) + "=" + "".join(rng.choices(TOKENS, k=8))
            for _ in range(rng.randint(0, 12))
        )
        for _ in range(500)
    )
    for qs in samples:
        expected: dict[str, list[str]] = {}
        for key, value in parse_qsl(qs, keep_blank_values=True):
            if key in names:
                expected.setdefault(key, []).append(value)
        assert _query_groups(qs, names) == expected


class Proto:
    def __init__(self, request_body: bytes = b"") -> None:
        self.request_body = request_body
        self.status = 0
        self.body = b""

    async def __call__(self) -> bytes:
        return self.request_body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self.request_body:
            yield self.request_body

    def response_bytes(
        self, status: int, _headers: list[tuple[str, str]], body: bytes
    ) -> None:
        self.status, self.body = status, body


def call(
    app: App, method: str, path: str, query: str = "", body: bytes = b""
) -> tuple[int, bytes]:
    proto = Proto(body)
    scope = SimpleNamespace(
        method=method, path=path, query_string=query, headers={}
    )
    asyncio.run(app.__rsgi__(scope, proto))
    return proto.status, proto.body


def test_repeated_query_values_are_local_to_each_request() -> None:
    router = Router()
    router.parser = QueryParser()

    @router.get("/")
    async def read(
        req: Request, q: FromQuery[list[str]], n: int
    ) -> list[object]:
        q.append("local")
        return [q, n, req.query]

    app = App(router)
    for raw in ("q=a&%71=b&n=5&n=7", "q=a&q=b&n=7"):
        assert call(app, "GET", "/", raw) == (
            200,
            b'[["a","b","local"],7,{"q":"b","n":"7"}]',
        )


def test_reused_query_binding_preserves_path_values_and_defaults() -> None:
    router = Router()
    router.parser = MsgSpecParser()

    @router.get("/path/{q}/{page}")
    @router.get("/first")
    @router.get("/second")
    async def read(*, q: str = "all", page: int = 1) -> list[str | int]:
        return [q, page]

    @router.post("/post")
    @router.post("/post2")
    @MsgSpecParser("body")
    async def posted(*, q: str = "all", page: int = 1) -> list[str | int]:
        return [q, page]

    @router.get("/other")
    async def other(*, q: str = "recent", page: int = 2) -> list[str | int]:
        return [q, page]

    app = App(router)
    assert call(app, "GET", "/path/path/3", "q=query") == (200, b'["path",3]')
    assert call(app, "GET", "/first", "q=a&q=b+c&page=9&extra=x") == (
        200,
        b'["b c",9]',
    )
    assert call(app, "GET", "/second") == (200, b'["all",1]')
    assert call(app, "GET", "/other") == (200, b'["recent",2]')
    assert call(app, "POST", "/post", "q=query", b'{"q":"body"}') == (
        200,
        b'["body",1]',
    )
    assert call(app, "POST", "/post2", body=b'{"page":"3"}')[0] == 400
    assert call(app, "POST", "/post2", body=b'{"page":3}') == (
        200,
        b'["all",3]',
    )


@pytest.mark.parametrize(
    "raw",
    [
        "0",
        "9999999999999999999",
        "10000000000000000000",
        "-5",
        "-0",
        "-01",
        "-9223372036854775808",
        "9" * 512,
        "9" * 513,
        "1e2",
        "007",
        "",
        "a",
        "1_2",
        "１２",
    ],
)
def test_mixed_query_matches_msgspec(raw: str) -> None:
    router = Router()

    @router.get("/")
    @MsgSpecParser()
    async def read(*, q: str, page: int) -> list[str | int]:
        return [q, page]

    values = {"q": "тест", "page": raw}
    model = msgspec.defstruct(
        "Params", [("q", str), ("page", int)], kw_only=True
    )
    status, body = call(App(router), "GET", "/", urlencode(values))
    try:
        expected = msgspec.convert(values, model, strict=False)
    except msgspec.ValidationError as exc:
        assert status == 400
        assert json.loads(body) == {"detail": str(exc)}
    else:
        assert status == 200
        assert json.loads(body) == list(msgspec.structs.astuple(expected))


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ("q=one&q=two+words&n=2", ValueError),
        ("q=two+words&n=x", msgspec.ValidationError),
    ],
)
def test_query_failure_keeps_the_parsed_values(
    raw: str, error: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = []

    def counted(qs: str) -> dict[str, str]:
        reads.append(qs)
        return parse_query(qs)

    monkeypatch.setattr("rapis.types.parse_query", counted)
    router = Router()
    router.parser = MsgSpecParser()

    @router.get("/")
    async def read(*, q: str, n: int) -> str:
        raise ValueError(q * n)

    def report(exc: Exception, request: Request) -> Response:
        assert type(exc) is error
        assert request.query is request.query
        assert request.query == {"q": "two words", "n": raw[-1]}
        return Response(409)

    app = App(router, exception_handlers={error: report})
    assert call(app, "GET", "/", raw)[0] == 409
    assert reads == [raw]


@pytest.mark.parametrize("path", ["/number", "/text"])
def test_query_key_subclass_keeps_model_validation(path: str) -> None:
    class Key(str):
        pass

    async def change(handler: Handler, request: Request) -> Response:
        request.query[Key("q")] = "9"
        return await handler(request)

    router = Router()
    router.parser = MsgSpecParser()
    router.middlewares.append(change)

    @router.get("/number")
    async def number(q: int) -> int:
        return q

    @router.get("/text")
    async def text(q: str) -> str:
        return q

    status, body = call(App(router), "GET", path)
    assert status == 400
    assert "key" in json.loads(body)["detail"]


def test_model_hook_fields_keep_msgspec_validation() -> None:
    router = Router()
    router.parser = MsgSpecParser()

    @router.get("/")
    @router.get("/{__post_init__}/{q}")
    async def read(__post_init__: str, q: int) -> str:
        return __post_init__ * q

    @router.get("/single")
    async def single(__post_init__: str) -> str:
        return __post_init__

    app = App(router)
    assert call(app, "GET", "/", "__post_init__=x&q=2")[0] == 400
    # Ordinary path integers bypass model construction on each request.
    assert call(app, "GET", "/x/2") == (200, b'"xx"')
    assert call(app, "GET", "/x/-2")[0] == 400
    assert call(app, "GET", "/single", "__post_init__=x")[0] == 400


def test_query_alias_and_bool_use_model_conversion() -> None:
    router = Router()
    router.parser = MsgSpecParser()

    @router.get("/alias")
    async def alias(q: str, page: int = msgspec.field(name="p")) -> int:
        return len(q) + page

    @router.get("/flag")
    async def flag(q: str, enabled: bool) -> str:
        return q if enabled else ""

    @router.get("/page")
    async def page(page: int = msgspec.field(name="p")) -> int:
        return page

    @router.get("/text")
    async def text(q: str = msgspec.field(name="s")) -> str:
        return q

    app = App(router)
    assert call(app, "GET", "/alias", "q=a&p=3&page=5") == (200, b"4")
    assert call(app, "GET", "/flag", "q=ok&enabled=false") == (200, b'""')
    assert call(app, "GET", "/page", "p=3&page=5") == (200, b"3")
    assert call(app, "GET", "/page", "page=5")[0] == 400
    assert call(app, "GET", "/text", "q=a&s=b") == (200, b'"b"')


def test_custom_query_parser_builds_each_route() -> None:
    class Counted(MsgSpecParser):
        calls = 0

        def build(self, params: list[Param]) -> ParserCallable:
            assert [p.name for p in params] == ["value"]
            self.calls += 1
            count = self.calls
            return lambda _req: {"value": count}

    router = Router()
    router.parser = Counted()

    @router.get("/two")
    @router.get("/one")
    async def read(value: int) -> int:
        return value

    app = App(router)
    assert call(app, "GET", "/one") == (200, b"1")
    assert call(app, "GET", "/two") == (200, b"2")


def test_native_field_binding_declines_unsupported_values() -> None:
    speedups = pytest.importorskip("rapis._speedups")

    class Text(str):
        pass

    fields = (("q", str), ("page", int))
    assert speedups.bind_fields({"q": "a", "page": "9"}, fields) == {
        "q": "a",
        "page": 9,
    }

    # Exercise the native entry point outside its typed Python contract.
    group = cast(Callable[..., object], speedups.group_query)
    assert group("q=one&q=two", {"q"}) == {"q": ["one", "two"]}
    assert group("é=two", {"é"}) is None
    assert group("q=one", ["q"]) is None
    assert group(None, {"q"}) is None
    assert group() is None
    bind = cast(Callable[..., object], speedups.bind_fields)
    for values in (
        {"q": "a", "page": "01"},
        {"q": Text("a"), "page": "9"},
        {"q": "a", "page": True},
        {"q": "a", "page": "9", 1: "ignored"},
        {"q": "a", "page": "9", "\ud800": "ignored"},
    ):
        assert bind(values, fields) is None
    for invalid in (None, (), 1, ("q",), ("q", bool), ([], int)):
        assert bind({}, (invalid,)) is None


def test_dynamic_routes_first_registered_wins() -> None:
    router = Router()

    @router.get("/a/{x}/b")
    async def first(x: str) -> list[str]:
        return ["first", x]

    @router.get("/a/c/{y}")
    async def second(y: str) -> list[str]:
        return ["second", y]

    @router.get("/files/{name}.txt")
    async def text(name: str) -> list[str]:
        return ["text", name]

    @router.get("/files/{name}")
    async def file(name: str) -> list[str]:
        return ["file", name]

    @router.get("/u/{a}/{b}")
    async def pair(a: str, b: str) -> list[str]:
        return ["pair", a, b]

    app = App(router)
    assert call(app, "GET", "/a/c/b") == (200, b'["first","c"]')
    assert call(app, "GET", "/a/c/d") == (200, b'["second","d"]')
    assert call(app, "GET", "/files/doc.txt") == (200, b'["text","doc"]')
    assert call(app, "GET", "/files/doc") == (200, b'["file","doc"]')
    assert call(app, "GET", "/u/1/2") == (200, b'["pair","1","2"]')
    assert call(app, "POST", "/u/1/2")[0] == 405
    assert call(app, "GET", "/nope")[0] == 404


def test_group_index_prefers_balanced_literal_segments() -> None:
    paths = [
        f"/v{i % 2}/{{team}}/r{i % 8}/file{i}-{{id}}".split("/")
        for i in range(32)
    ]
    # Eight groups of four. The more varied file names contain parameters.
    assert _group_index(paths, 1) == 3


@pytest.mark.parametrize(("shared", "expected"), [(1, 1), (12, 2)])
def test_group_index_accounts_for_shared_prefixes(
    shared: int, expected: int
) -> None:
    paths = []
    for i in range(32):
        prefix = "{lang}" if i < shared else f"lang{i}"
        paths.append(f"/{prefix}/section{i % 4}/file{i}-{{id}}".split("/"))
    # Each prefix group must also check every route starting with {lang}.
    assert _group_index(paths, 1) == expected


@pytest.mark.parametrize("versions", [4, 32])
def test_group_index_keeps_prefix_when_it_is_as_selective(
    versions: int,
) -> None:
    paths = [
        f"/v{i % versions}/{{team}}/r{i // 8}/{{id}}".split("/")
        for i in range(32)
    ]
    assert _group_index(paths, 1) == 1


def test_grouped_routes_keep_registration_order() -> None:
    # от 32 динамических маршрутов поиск идёт по группам
    router = Router(prefix="/api")

    @router.get("/early/{page}")
    async def early(page: str) -> list[str]:
        return ["early", page]

    @router.get("/{lang}/home")
    async def home(lang: str) -> list[str]:
        return ["home", lang]

    def item(i: int) -> Callable[[str], Awaitable[list[str]]]:
        async def handler(x: str) -> list[str]:
            return [f"r{i}", x]

        return handler

    for i in range(40):
        router.get(f"/r{i}/{{x}}")(item(i))

    app = App(router)
    assert call(app, "GET", "/api/early/home") == (200, b'["early","home"]')
    assert call(app, "GET", "/api/r7/home") == (200, b'["home","r7"]')
    assert call(app, "GET", "/api/r7/42") == (200, b'["r7","42"]')
    assert call(app, "GET", "/api/r39/5") == (200, b'["r39","5"]')
    assert call(app, "GET", "/api/zz/home") == (200, b'["home","zz"]')
    assert call(app, "GET", "/api/zz/42")[0] == 404
    assert call(app, "GET", "/other/r7/42")[0] == 404


@pytest.mark.parametrize("size", [31, 32])
def test_only_large_groups_with_a_literal_split_are_regrouped(
    size: int,
) -> None:
    paths = [
        path
        for i in range(size)
        for path in (
            f"/r{i}/{{id}}",
            f"/teams/{{team}}/section{i}/{{id}}",
            f"/files/{{folder}}/file{i}-{{id}}",
        )
    ]
    routes = group_routes({path: {} for path in paths})
    assert set(routes.subgroups) == ({"teams"} if size == 32 else set())
    assert routes.groups is not None and "files" in routes.groups
    if size == 32:
        index, sections = routes.subgroups["teams"]
        assert index == 3
        section = sections["section31"]
        assert isinstance(section, tuple)
        _, candidates = section
        assert len(candidates) == 1


@pytest.mark.parametrize("mixed", [False, True])
def test_terminal_parameter_checks_the_full_path(mixed: bool) -> None:
    router = Router(prefix="/api")

    @router.get("/items/{item}")
    async def item(item: str) -> str:
        return item

    if mixed:

        async def nested(org: str, item: str) -> list[str]:
            return [org, item]

        for i in range(32):
            router.get(f"/r{i}/{{item}}")(item)
            router.get(f"/orgs/{{org}}/r{i}/{{item}}")(nested)

    app = App(router)
    assert call(app, "GET", "/api/items/x.json") == (200, b'"x.json"')
    assert call(app, "POST", "/api/items/1")[0] == 405
    for path in (
        "/bad/items/1",
        "/api/items",
        "/api/items/",
        "/api/items/a/b",
    ):
        assert call(app, "GET", path)[0] == 404
    if mixed:
        assert call(app, "GET", "/api/orgs/a/r31/b") == (200, b'["a","b"]')


def test_terminal_parameter_at_root_requires_a_slash() -> None:
    router = Router()

    @router.get("/{name}")
    async def root(name: str) -> str:
        return name

    app = App(router)
    assert call(app, "GET", "/file") == (200, b'"file"')
    assert call(app, "GET", "file")[0] == 404
    assert call(app, "GET", "/")[0] == 404


def test_regrouped_routes_preserve_shared_template_order() -> None:
    router = Router()

    @router.get("/teams/{team}/early/{item}")
    async def specific(team: str, item: int) -> list[str | int]:
        return [team, item]

    @router.post("/{area}/{team}/early/{item}")
    @router.post("/{area}/{team}/late/{item}")
    async def shared(area: str, team: str, item: int) -> list[str | int]:
        return [area, team, item]

    router.get("/teams/{team}/late/{item}")(specific)
    for i in range(32):
        router.get(f"/teams/{{team}}/section{i}/{{item}}")(specific)
        router.get(f"/r{i}/details/{{team}}/{{item}}")(specific)

    app = App(router)
    assert call(app, "GET", "/teams/a/early/1") == (200, b'["a",1]')
    assert call(app, "POST", "/teams/a/early/1")[0] == 405
    assert call(app, "GET", "/teams/a/late/2")[0] == 405
    assert call(app, "POST", "/teams/a/late/2") == (200, b'["teams","a",2]')
    assert call(app, "POST", "/other/a/late/3") == (200, b'["other","a",3]')
    assert call(app, "GET", "/teams/a/section31/4") == (200, b'["a",4]')
    assert call(app, "GET", "/teams/a/section31/bad")[0] == 400
    assert call(app, "GET", "/teams/a/missing/4")[0] == 404


def test_all_groups_can_split_at_different_positions() -> None:
    router = Router()

    @router.get("/teams/{team}")
    async def root(team: str) -> str:
        return team

    @router.get("/teams/{team}/")
    async def slash(team: str) -> str:
        return f"{team}/"

    async def item(team: str, name: str) -> list[str]:
        return [team, name]

    for i in range(32):
        router.get(f"/teams/{{team}}/section{i}/{{name}}")(item)
        router.get(f"/users/{{team}}/{{name}}/section{i}")(item)

    app = App(router)
    assert call(app, "GET", "/teams/a") == (200, b'"a"')
    assert call(app, "GET", "/teams/a/") == (200, b'"a/"')
    assert call(app, "GET", "/teams/a/section7/b") == (200, b'["a","b"]')
    assert call(app, "GET", "/users/a/b/section3") == (200, b'["a","b"]')
    assert call(app, "GET", "/users/a/b")[0] == 404


@pytest.mark.parametrize("size", [4, 31, 32, 65])
def test_nested_routes_keep_path_and_method_priority(size: int) -> None:
    root = Router(prefix="/api")
    teams = Router(prefix="/teams/{team}")
    root.include_router(teams)

    @teams.get("")
    async def team_root(team: str) -> str:
        return team

    @teams.get("/")
    async def slash(team: str) -> str:
        return f"{team}/"

    @teams.get("/docs/{doc}.json")
    async def document(team: str, doc: str) -> list[str]:
        return ["json", team, doc]

    @teams.route("/docs/{name}")
    async def fallback(team: str, name: str) -> list[str]:
        return ["any", team, name]

    @teams.post("/docs/{name}")
    async def create(team: str, name: str) -> list[str]:
        return ["post", team, name]

    @root.get("/teams/a/docs/fixed.json")
    async def fixed() -> str:
        return "fixed"

    for i in range(size - 4):
        teams.get(f"/section{i}")(team_root)

    app = App(root)
    assert call(app, "GET", "/api/teams/a") == (200, b'"a"')
    assert call(app, "GET", "/api/teams/a/") == (200, b'"a/"')
    assert call(app, "GET", "/api/teams/a/docs/fixed.json") == (
        200,
        b'"fixed"',
    )
    assert call(app, "GET", "/api/teams/long/docs/x.json") == (
        200,
        b'["json","long","x"]',
    )
    # The first matching path owns the 405, even if a later path accepts POST.
    assert call(app, "POST", "/api/teams/a/docs/x.json")[0] == 405
    assert call(app, "POST", "/api/teams/a/docs/x")[1] == b'["post","a","x"]'
    assert call(app, "PUT", "/api/teams/a/docs/x")[1] == b'["any","a","x"]'
    assert call(app, "GET", "/api/teams/a/missing")[0] == 404
    assert call(app, "GET", "/api")[0] == 404
    if size > 4:
        assert call(app, "GET", f"/api/teams/b/section{size - 5}") == (
            200,
            b'"b"',
        )


def test_repeated_path_param_is_rejected() -> None:
    router = Router()

    @router.get("/a/{x}/{x}")
    async def handler(x: str) -> str:
        return x

    with pytest.raises(BuildError):
        App(router).build()


def test_duplicate_route_fails_at_build() -> None:
    router = Router()

    @router.get("/")
    async def first() -> None: ...

    @router.get("/")
    async def second() -> None: ...

    @router.get("/")
    async def third() -> None: ...

    with pytest.raises(BuildError, match="ambiguous handlers for GET") as exc:
        App(router).build()
    names = [first.__qualname__, second.__qualname__, third.__qualname__]
    assert str(exc.value) == f"ambiguous handlers for GET: {names}"


def test_required_parameter_without_source_fails_at_build() -> None:
    router = Router()

    @router.get("/")
    async def handler(unbound: int) -> int:
        return unbound

    with pytest.raises(
        BuildError, match="parameter 'unbound'.*not have an? source"
    ):
        App(router).build()


def test_path_parameter_without_handler_argument_fails_at_build() -> None:
    router = Router()

    @router.get("/{item_id}")
    async def handler() -> None: ...

    with pytest.raises(BuildError, match="not allowed.*item_id"):
        App(router).build()


def test_nested_outer_middleware_fails_at_build() -> None:
    root = Router()
    child = Router(prefix="/nested")
    child.outer_middlewares.append(CORSMiddleware())
    root.include_router(child)

    with pytest.raises(BuildError, match="outer middlewares.*root router"):
        App(root).build()


def test_two_parsers_cannot_both_claim_remaining_arguments() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser("query")
    @MsgSpecParser("body")
    async def handler(value: int) -> int:
        return value

    with pytest.raises(BuildError, match="Only one parser"):
        App(router).build()


def test_parser_cannot_claim_unknown_handler_field() -> None:
    router = Router()

    @router.post("/")
    @MsgSpecParser("body", fields=("unknown",))
    async def handler() -> None: ...

    with pytest.raises(BuildError, match="unknown parser fields.*unknown"):
        App(router).build()
