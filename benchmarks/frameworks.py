# /// script
# requires-python = ">=3.12"
# dependencies = ["rapis", "blacksheep", "litestar", "fastapi"]
#
# [tool.uv.sources]
# rapis = { path = "..", editable = true }
# ///
"""Per-request latency of rapis, BlackSheep, Litestar and FastAPI.

In-process, no server: see benchmarks/README.md for the method.

    uv run benchmarks/frameworks.py
    ROUNDS=40 N=20000 uv run benchmarks/frameworks.py
"""

import argparse
import asyncio
import gc
import os
import random
import statistics
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from importlib.metadata import version
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import patch

from blacksheep import Application
from blacksheep.server.routing import Router as BlackSheepRouter
from fastapi import FastAPI
from litestar import Litestar, get

import rapis
import rapis.parser
import rapis.types
from rapis._query import parse_query as python_parse_query

ROUNDS = int(os.environ.get("ROUNDS", "20"))
REQUESTS_PER_BATCH = int(os.environ.get("N", "10000"))
WARMUP_REQUESTS = 500
RAPIS = "rapis"
RAPIS_NO_C = "rapis (no C)"

# Query parsing happens at request time. Argument binders are built once.
NATIVE_QUERY = rapis.types.parse_query

SIX_PARAMS = "a=1&b=2&c=3&d=4&e=5&f=6"
ENCODED_QUERY = (
    "q=%D0%BF%D1%80%D0%B8%D0%B2%D0%B5%D1%82+%D0%BC%D0%B8%D1%80&page=2"
)


class Scenario(NamedTuple):
    name: str
    app_key: str
    path: str
    query: str = ""

    @property
    def target(self) -> str:
        return f"{self.path}?{self.query}" if self.query else self.path


SCENARIOS = [
    Scenario("empty, 204", "empty", "/"),
    Scenario("path, 1 dynamic route", "item", "/items/{id}"),
    Scenario("path, 50 dynamic routes", "dyn50", "/r49/{id}"),
    Scenario("path, 200 dynamic routes", "dyn200", "/r199/{id}"),
    Scenario("query, 2 params", "query", "/query", "skip=256&limit=10"),
    Scenario("query, 6 params", "query6", "/query6", SIX_PARAMS),
    Scenario("query, %-encoded", "search", "/search", ENCODED_QUERY),
    Scenario("empty + 1 middleware", "mw1", "/"),
    Scenario("empty + 3 middleware", "mw3", "/"),
    Scenario("empty + 5 middleware", "mw5", "/"),
]


class RapisMiddleware:
    async def __call__(
        self, handler: rapis.Handler, request: rapis.Request
    ) -> rapis.Response:
        return await handler(request)


# Separate apps keep unrelated routes out of each router's search path.
def rapis_apps() -> dict:
    apps = {}

    router = rapis.Router()

    @router.get("/")
    async def empty() -> None: ...

    apps["empty"] = rapis.App(router)

    router = rapis.Router()

    @router.get("/items/{item_id}")
    async def item(item_id: int) -> None: ...

    apps["item"] = rapis.App(router)

    router = rapis.Router()

    @router.get("/query")
    @rapis.QueryParser()
    async def query(skip: int = 0, limit: int = 10) -> None: ...

    apps["query"] = rapis.App(router)

    router = rapis.Router()

    @router.get("/query6")
    @rapis.QueryParser()
    async def query6(
        a: int = 0, b: int = 0, c: int = 0, d: int = 0, e: int = 0, f: int = 0
    ) -> None: ...

    apps["query6"] = rapis.App(router)

    router = rapis.Router()

    @router.get("/search")
    @rapis.QueryParser()
    async def search(q: str = "", page: int = 1) -> None: ...

    apps["search"] = rapis.App(router)

    for route_count in (50, 200):
        router = rapis.Router()
        for index in range(route_count):

            @router.get(f"/r{index}/{{item_id}}")
            async def dynamic_item(item_id: int) -> None: ...

        apps[f"dyn{route_count}"] = rapis.App(router)

    for layers in (1, 3, 5):
        router = rapis.Router()
        router.middlewares.extend(RapisMiddleware() for _ in range(layers))
        router.get("/")(empty)
        apps[f"mw{layers}"] = rapis.App(router)

    for app in apps.values():
        app.build()
    return apps


class RSGIProtocol:
    def __init__(self) -> None:
        self.status = None

    async def __call__(self) -> bytes:
        return b""

    def response_bytes(
        self, status: int, _headers: list, _body: bytes
    ) -> None:
        self.status = status


def rsgi_caller(app: rapis.App):
    protocol = RSGIProtocol()
    rsgi = app.__rsgi__

    async def call(scope) -> None:
        await rsgi(scope, protocol)

    return call, lambda: protocol.status


async def blacksheep_middleware(request, handler):
    return await handler(request)


def blacksheep_apps() -> dict:
    apps = {}

    app = Application(router=BlackSheepRouter())

    @app.router.get("/")
    async def empty() -> None: ...

    apps["empty"] = app

    app = Application(router=BlackSheepRouter())

    @app.router.get("/items/{item_id}")
    async def item(item_id: int) -> None: ...

    apps["item"] = app

    app = Application(router=BlackSheepRouter())

    @app.router.get("/query")
    async def query(skip: int = 0, limit: int = 10) -> None: ...

    apps["query"] = app

    app = Application(router=BlackSheepRouter())

    @app.router.get("/query6")
    async def query6(
        a: int = 0, b: int = 0, c: int = 0, d: int = 0, e: int = 0, f: int = 0
    ) -> None: ...

    apps["query6"] = app

    app = Application(router=BlackSheepRouter())

    @app.router.get("/search")
    async def search(q: str = "", page: int = 1) -> None: ...

    apps["search"] = app

    for route_count in (50, 200):
        app = Application(router=BlackSheepRouter())
        for index in range(route_count):

            @app.router.get(f"/r{index}/{{item_id}}")
            async def dynamic_item(item_id: int) -> None: ...

        apps[f"dyn{route_count}"] = app

    for layers in (1, 3, 5):
        app = Application(router=BlackSheepRouter())
        app.middlewares.extend(blacksheep_middleware for _ in range(layers))
        app.router.get("/")(empty)
        apps[f"mw{layers}"] = app
    return apps


def litestar_middleware(app):
    async def middleware(scope, receive, send):
        await app(scope, receive, send)

    return middleware


def litestar_apps() -> dict:
    def dynamic_handlers(route_count: int) -> list:
        handlers = []
        for index in range(route_count):

            @get(
                f"/r{index}/{{item_id:int}}", status_code=204, name=f"r{index}"
            )
            async def dynamic_item(item_id: int) -> None: ...

            handlers.append(dynamic_item)
        return handlers

    def empty_routes() -> list:
        @get("/", status_code=204)
        async def empty() -> None: ...

        return [empty]

    apps = {"empty": Litestar(empty_routes(), openapi_config=None)}

    @get("/items/{item_id:int}", status_code=204)
    async def item(item_id: int) -> None: ...

    apps["item"] = Litestar([item], openapi_config=None)

    @get("/query", status_code=204)
    async def query(skip: int = 0, limit: int = 10) -> None: ...

    apps["query"] = Litestar([query], openapi_config=None)

    @get("/query6", status_code=204)
    async def query6(
        a: int = 0,
        b: int = 0,
        c: int = 0,
        d: int = 0,
        e: int = 0,
        f: int = 0,
    ) -> None: ...

    apps["query6"] = Litestar([query6], openapi_config=None)

    @get("/search", status_code=204)
    async def search(q: str = "", page: int = 1) -> None: ...

    apps["search"] = Litestar([search], openapi_config=None)

    for route_count in (50, 200):
        apps[f"dyn{route_count}"] = Litestar(
            dynamic_handlers(route_count), openapi_config=None
        )
    for layers in (1, 3, 5):
        apps[f"mw{layers}"] = Litestar(
            empty_routes(),
            openapi_config=None,
            middleware=[litestar_middleware] * layers,
        )
    return apps


class FastAPIMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        await self.app(scope, receive, send)


def fastapi_apps() -> dict:
    def new_app() -> FastAPI:
        return FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    apps = {}

    app = new_app()

    @app.get("/", status_code=204)
    async def empty() -> None: ...

    apps["empty"] = app

    app = new_app()

    @app.get("/items/{item_id}", status_code=204)
    async def item(item_id: int) -> None: ...

    apps["item"] = app

    app = new_app()

    @app.get("/query", status_code=204)
    async def query(skip: int = 0, limit: int = 10) -> None: ...

    apps["query"] = app

    app = new_app()

    @app.get("/query6", status_code=204)
    async def query6(
        a: int = 0, b: int = 0, c: int = 0, d: int = 0, e: int = 0, f: int = 0
    ) -> None: ...

    apps["query6"] = app

    app = new_app()

    @app.get("/search", status_code=204)
    async def search(q: str = "", page: int = 1) -> None: ...

    apps["search"] = app

    for route_count in (50, 200):
        app = new_app()
        for index in range(route_count):

            async def dynamic_item(item_id: int) -> None: ...

            app.get(f"/r{index}/{{item_id}}", status_code=204)(dynamic_item)

        apps[f"dyn{route_count}"] = app

    for layers in (1, 3, 5):
        app = new_app()
        for _ in range(layers):
            app.add_middleware(FastAPIMiddleware)
        app.get("/", status_code=204)(empty)
        apps[f"mw{layers}"] = app
    return apps


ASGI_FACTORIES = {
    "BlackSheep": blacksheep_apps,
    "Litestar": litestar_apps,
    "FastAPI": fastapi_apps,
}
VARIANTS = (RAPIS, RAPIS_NO_C, *ASGI_FACTORIES)


@contextmanager
def query_parser(variant: str) -> Iterator[None]:
    if variant != RAPIS_NO_C:
        yield
        return
    with (
        patch.object(rapis.types, "parse_query", python_parse_query),
        patch.object(rapis.parser, "_group_query", None),
    ):
        yield


def print_versions(*extra: str) -> None:
    packages = (
        "msgspec",
        "blacksheep",
        "litestar",
        "fastapi",
        "starlette",
        *extra,
    )
    versions = ", ".join(f"{name} {version(name)}" for name in packages)
    print(f"Python {sys.version.split()[0]}, {versions}")
    if NATIVE_QUERY is python_parse_query:
        print("rapis C module is not built: both rapis columns are the same")


def print_table(title: str, rows: list, number_format: str) -> None:
    print(f"\n{title:26}" + "".join(f"{name:>17}" for name in VARIANTS))
    for label, results in rows:
        values = (format(results[name], number_format) for name in VARIANTS)
        print(f"{label:26}" + "".join(f"{value:>17}" for value in values))


def asgi_scope(path: str, query: str) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query.encode(),
        "headers": [(b"host", b"127.0.0.1")],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }


def asgi_caller(app):
    message = {"type": "http.request", "body": b"", "more_body": False}
    response_state = {}

    async def receive() -> dict:
        return message

    async def send(response: dict) -> None:
        if response["type"] == "http.response.start":
            response_state["status"] = response["status"]

    async def call(template) -> None:
        scope = template.copy()
        scope["state"] = {}
        await app(scope, receive, send)

    return call, lambda: response_state.get("status")


def build_scopes(scenario: Scenario) -> tuple[list, list]:
    def rsgi_scope(path: str) -> SimpleNamespace:
        return SimpleNamespace(
            method="GET", path=path, query_string=scenario.query, headers={}
        )

    if "{id}" not in scenario.path:
        return (
            [rsgi_scope(scenario.path)] * REQUESTS_PER_BATCH,
            [asgi_scope(scenario.path, scenario.query)] * REQUESTS_PER_BATCH,
        )

    # Reusing a single URL would measure route cache hits.
    paths = [scenario.path.format(id=i) for i in range(REQUESTS_PER_BATCH)]
    return (
        [rsgi_scope(path) for path in paths],
        [asgi_scope(path, scenario.query) for path in paths],
    )


class Run(NamedTuple):
    call: Callable[..., Awaitable[None]]
    status: Callable[[], int | None]
    scopes: list


class PreparedScenario(NamedTuple):
    name: str
    runs: dict[str, Run]
    rsgi_scopes: list
    asgi_scopes: list


def prepare_scenario(scenario: Scenario, apps: dict) -> PreparedScenario:
    rsgi_scopes, asgi_scopes = build_scopes(scenario)
    runs = {}
    for variant in VARIANTS:
        app = apps[variant][scenario.app_key]
        if variant in ASGI_FACTORIES:
            runs[variant] = Run(*asgi_caller(app), asgi_scopes)
        else:
            runs[variant] = Run(*rsgi_caller(app), rsgi_scopes)
    return PreparedScenario(scenario.name, runs, rsgi_scopes, asgi_scopes)


async def noop(_scope) -> None:
    pass


async def copy_scope(template: dict) -> None:
    scope = template.copy()
    scope["state"] = {}


async def time_batch(call: Callable, scopes: list) -> float:
    for scope in scopes[:WARMUP_REQUESTS]:
        await call(scope)
    clock = time.perf_counter_ns
    start = clock()
    for scope in scopes:
        await call(scope)
    return (clock() - start) / len(scopes)


async def prepare_benchmarks() -> list[PreparedScenario]:
    with patch.object(rapis.parser, "_bind_fields", None):
        python_apps = rapis_apps()
    apps = {
        RAPIS: rapis_apps(),
        RAPIS_NO_C: python_apps,
        **{name: factory() for name, factory in ASGI_FACTORIES.items()},
    }
    for app in apps["BlackSheep"].values():
        await app.start()

    scenarios = [prepare_scenario(scenario, apps) for scenario in SCENARIOS]
    for scenario in scenarios:
        for variant, run in scenario.runs.items():
            with query_parser(variant):
                await time_batch(run.call, run.scopes)
            if run.status() != 204:
                print(f"  {variant}: status {run.status()} instead of 204")

    # Keep objects allocated during setup out of timed GC cycles.
    gc.collect()
    gc.freeze()
    return scenarios


async def measure_scenario(
    scenario: PreparedScenario, rng: random.Random
) -> tuple[dict, dict]:
    samples = {variant: [] for variant in VARIANTS}
    rsgi_baseline, asgi_baseline = [], []
    for _ in range(ROUNDS):
        rsgi_baseline.append(await time_batch(noop, scenario.rsgi_scopes))
        asgi_baseline.append(
            await time_batch(copy_scope, scenario.asgi_scopes)
        )
        for variant in rng.sample(VARIANTS, len(VARIANTS)):
            run = scenario.runs[variant]
            with query_parser(variant):
                elapsed = await time_batch(run.call, run.scopes)
            samples[variant].append(elapsed)

    # Subtract the fastest baseline for each interface from every round.
    for variant, times in samples.items():
        baseline = (
            asgi_baseline if variant in ASGI_FACTORIES else rsgi_baseline
        )
        overhead = min(baseline)
        samples[variant] = [elapsed - overhead for elapsed in times]

    best = {variant: min(times) for variant, times in samples.items()}
    ratios = {
        variant: statistics.median(
            elapsed / reference
            for elapsed, reference in zip(times, samples[RAPIS], strict=True)
        )
        for variant, times in samples.items()
    }
    return best, ratios


async def main() -> None:
    print_versions()
    scenarios = await prepare_benchmarks()
    best_times, ratios = [], []
    rng = random.Random(0)
    for scenario in scenarios:
        best, relative = await measure_scenario(scenario, rng)
        best_times.append((scenario.name, best))
        ratios.append((scenario.name, relative))
        print(f"  {scenario.name}: done", file=sys.stderr)

    print_table("ns per request, best", best_times, ".0f")
    print_table("relative to rapis", ratios, ".2f")


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    asyncio.run(main())
