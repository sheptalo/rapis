import asyncio
import random
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from urllib.parse import parse_qsl

import pytest

from rapis import App, BuildError, CORSMiddleware, MsgSpecParser, Router
from rapis._build.grouping import _group_index, group_routes
from rapis._query import parse_query as python_parse_query
from rapis.types import parse_query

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
    for qs in cases:
        expected = dict(parse_qsl(qs, keep_blank_values=True))
        got = parse(qs)
        assert got == expected, qs
        assert list(got) == list(expected), qs


class Proto:
    def __init__(self) -> None:
        self.status = 0
        self.body = b""

    async def __call__(self) -> bytes:
        return b""

    def response_bytes(
        self, status: int, _headers: list[tuple[str, str]], body: bytes
    ) -> None:
        self.status, self.body = status, body


def call(app: App, method: str, path: str) -> tuple[int, bytes]:
    proto = Proto()
    scope = SimpleNamespace(
        method=method, path=path, query_string="", headers={}
    )
    asyncio.run(app.__rsgi__(scope, proto))
    return proto.status, proto.body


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

    with pytest.raises(BuildError, match="ambiguous handlers for GET"):
        App(router).build()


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
