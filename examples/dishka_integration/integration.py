import inspect
from collections.abc import Callable

from dishka import Container
from dishka.integrations.base import wrap_injection

from rapis import Handler, Middleware, Request, Response


class DishkaMiddleware(Middleware):
    provides = ("container",)

    def __init__(self, container: Container) -> None:
        self.container = container

    async def __call__(self, handler: Handler, request: Request) -> Response:
        with self.container() as container:
            request.state["container"] = container
            return await handler(request)


def inject(func: Callable) -> Callable:
    return wrap_injection(
        func=func,
        container_getter=lambda _, kwargs: kwargs["_request"].state[
            "container"
        ],
        additional_params=[
            inspect.Parameter(
                "_request", inspect.Parameter.KEYWORD_ONLY, annotation=Request
            )
        ],
    )
