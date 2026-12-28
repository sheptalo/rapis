from typing import Annotated

import msgspec
import pytest

from rapis import (
    App,
    FromBody,
    FromHeader,
    FromQuery,
    Handler,
    MsgSpecParser,
    QueryParser,
    Request,
    Response,
    Router,
)
from rapis.testing import TestClient


class Filters(msgspec.Struct):
    search: str
    limit: Annotated[int, msgspec.Meta(ge=1, le=100)] = 20
    offset: int = 0


@pytest.mark.parametrize(
    "source", ["annotation", "decorator", "default", "legacy"]
)
def test_query_struct_binds_flat_fields(source: str) -> None:
    router = Router()

    async def items(filters: FromQuery[Filters]) -> Filters:
        assert isinstance(filters, Filters)
        return filters

    if source != "annotation":
        items.__annotations__["filters"] = Filters
        if source == "decorator":
            QueryParser()(items)
        elif source == "default":
            router.parser = QueryParser()
        else:
            with pytest.warns(DeprecationWarning):
                MsgSpecParser()(items)
    router.get("/items")(items)

    with TestClient(App(router)) as client:
        response = client.get("/items?search=python&limit=1&limit=10&offset=2")
        assert response.status_code == 200
        assert response.json() == {
            "search": "python",
            "limit": 10,
            "offset": 2,
        }
        assert client.get("/items?search=").json() == {
            "search": "",
            "limit": 20,
            "offset": 0,
        }
        assert client.get("/items?search=x&unknown=1").status_code == 200
        for qs in (
            "",
            "filters=python",
            "search=x&limit=bad",
            "search=x&limit=0",
            "search=x&limit=101",
        ):
            assert client.get(f"/items?{qs}").status_code == 400


class Tags(msgspec.Struct, rename={"tags": "tag[]"}):
    tags: Annotated[list[str], msgspec.Meta(min_length=2)]
    ids: tuple[int, int]
    optional: list[int] | None = None


def test_query_struct_collections_use_encoded_names() -> None:
    router = Router()

    @router.get("/")
    async def items(filters: FromQuery[Tags]) -> Tags:
        return filters

    with TestClient(App(router)) as client:
        response = client.get(
            "/?tag%5B%5D=a+b&tag%5B%5D=%D0%B1&tag%5B%5D=&ids=1&ids=2&optional=3"
        )
        assert response.status_code == 200
        assert response.json() == {
            "tag[]": ["a b", "б", ""],
            "ids": [1, 2],
            "optional": [3],
        }
        assert client.get("/?tag%5B%5D=a&ids=1&ids=2").status_code == 400
        assert client.get("/?tag%5B%5D=a&tag%5B%5D=b&ids=1").status_code == 400
        assert client.get("/?tags=a&tags=b&ids=1&ids=2").status_code == 400


class Strict(msgspec.Struct, forbid_unknown_fields=True):
    limit: int = 10
    labels: list[str] = msgspec.field(default_factory=list)


def test_query_model_defaults_unknown_fields_and_fresh_factory() -> None:
    router = Router()

    @router.get("/")
    async def items(filters: FromQuery[Strict]) -> Strict:
        filters.labels.append("new")
        return filters

    @router.get("/default")
    async def default(
        filters: FromQuery[Filters] = Filters("default"),
    ) -> Filters:
        return filters

    with TestClient(App(router)) as client:
        for _ in range(2):
            assert client.get("/").json() == {"limit": 10, "labels": ["new"]}
        assert client.get("/?other=1").status_code == 400
        assert client.get("/default").json()["search"] == "default"
        assert client.get("/default?search=real").json()["search"] == "real"


class Many(msgspec.Struct):
    tag: list[str]
    count: int


class One(msgspec.Struct):
    tag: str
    count: int


class Payload(msgspec.Struct):
    name: str


def test_query_models_compose_with_scalar_and_other_sources() -> None:
    router = Router()

    @router.post("/{item}")
    async def items(
        item: int,
        many: FromQuery[Many],
        one: FromQuery[One],
        count: FromQuery[int],
        body: FromBody[Payload],
        x_id: FromHeader[str],
        request: Request,
    ) -> dict:
        return {
            "item": item,
            "many": many,
            "one": one,
            "count": count,
            "body": body,
            "header": x_id,
            "scalar_view": request.query,
        }

    with TestClient(App(router)) as client:
        response = client.post(
            "/12?tag=a&tag=b&count=4",
            json={"name": "body"},
            headers={"x-id": "demo"},
        )
        assert response.status_code == 200
        assert response.json() == {
            "item": 12,
            "many": {"tag": ["a", "b"], "count": 4},
            "one": {"tag": "b", "count": 4},
            "count": 4,
            "body": {"name": "body"},
            "header": "demo",
            "scalar_view": {"tag": "b", "count": "4"},
        }


def test_struct_query_respects_middleware_mutation() -> None:
    router = Router()

    async def change(handler: Handler, request: Request) -> Response:
        request.query["tag"] = "new"
        request.query["count"] = "8"
        return await handler(request)

    router.middlewares.append(change)

    @router.get("/")
    async def items(filters: FromQuery[Many]) -> Many:
        return filters

    with TestClient(App(router)) as client:
        assert client.get("/?tag=a&tag=b&count=1").json() == {
            "tag": ["new"],
            "count": 8,
        }


class Generic[T](msgspec.Struct):
    values: list[T]


def test_generic_struct_uses_resolved_field_types() -> None:
    router = Router()

    @router.get("/")
    async def items(filters: FromQuery[Generic[int]]) -> list[int]:
        return filters.values

    with TestClient(App(router)) as client:
        assert client.get("/?values=1&values=2").json() == [1, 2]
        assert client.get("/?values=bad").status_code == 400
