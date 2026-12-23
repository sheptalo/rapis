from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from dishka import FromDishka, Provider, Scope, make_container, provide

from rapis import App, Router

from .integration import DishkaMiddleware, inject


class Something:
    pass


class YourProvider(Provider):
    @provide(scope=Scope.APP)
    def something(self) -> Something:
        return Something()


container = make_container(YourProvider())

router = Router()
router.middlewares.append(DishkaMiddleware(container))


@router.get("/")
@inject
async def index(something: FromDishka[Something]) -> dict:
    return {"something": id(something)}


@asynccontextmanager
async def lifespan(_app: App) -> AsyncIterator[None]:
    try:
        yield
    finally:
        container.close()


app = App(router, lifespan=lifespan)
