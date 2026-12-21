"""Walk nested routers in registration order and inherit their defaults."""

from collections.abc import Generator

from rapis.exceptions import BuildError
from rapis.router import Router
from rapis.types import Middleware, Parser, Serializer, Walked


def walk_routes(
    router: Router,
    prefix: str = "",
    inner: tuple[Middleware, ...] = (),
    parser: Parser | None = None,
    serializer: Serializer | None = None,
    *,
    root: bool = True,
) -> Generator[Walked, None, None]:
    if router.outer_middlewares and not root:
        raise BuildError("outer middlewares allowed only in root router")
    prefix += router.prefix
    inner += tuple(router.middlewares)
    parser = router.parser or parser
    serializer = router.serializer or serializer
    for spec in router.handlers:
        yield spec, prefix, inner, parser, serializer
    for child in router.children:
        yield from walk_routes(
            child, prefix, inner, parser, serializer, root=False
        )
