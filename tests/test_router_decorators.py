import inspect

import pytest

from rapis import App, Router
from rapis.testing import TestClient
from rapis.types import Response


@pytest.mark.parametrize(
    "method",
    ("get", "post", "put", "patch", "delete", "head", "options"),
)
def test_decorator_preserves_handler_and_registers_method(method: str) -> None:
    router = Router()

    async def handler() -> Response:
        return Response(202, [("x-method", method.upper())])

    decorator = getattr(router, method)("/", status=202)
    registered = decorator(handler)
    assert registered is handler
    assert inspect.signature(registered) == inspect.signature(handler)
    assert router.handlers[0].func is handler
    assert router.handlers[0].methods == (method.upper(),)

    with TestClient(App(router)) as client:
        response = client.request(method.upper(), "/")
    assert response.status_code == 202
    assert response.headers["x-method"] == method.upper()
