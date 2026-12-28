"""Static checks for a downstream app; not collected as runtime tests."""

from typing import assert_type

from rapis import FromQuery, Router

router = Router()


@router.get("/items/{item_id}")
async def get_item(
    item_id: int,
    *,
    verbose: FromQuery[bool] = False,
) -> dict[str, int | bool]:
    return {"id": item_id, "verbose": verbose}


async def handler(value: int, *, offset: int = 0) -> int:
    return value + offset


def sync_handler(value: int) -> int:
    return value


async def check_handlers() -> None:
    assert_type(await get_item(42), dict[str, int | bool])
    assert_type(
        await get_item(item_id=42, verbose=True), dict[str, int | bool]
    )
    assert_type(await router.get("/get")(handler)(1, offset=2), int)
    assert_type(await router.post("/post")(handler)(1), int)
    assert_type(await router.put("/put")(handler)(1), int)
    assert_type(await router.patch("/patch")(handler)(1), int)
    assert_type(await router.delete("/delete")(handler)(1), int)
    assert_type(await router.head("/head")(handler)(1), int)
    assert_type(await router.options("/options")(handler)(1), int)
    assert_type(await router.route("/other", ("HEAD",))(handler)(1), int)

    # A reusable decorator remains generic at each call.
    decorator = router.get("/shared")
    assert_type(await decorator(handler)(1), int)
    assert_type(await decorator(get_item)(1), dict[str, int | bool])

    # These invalid calls must still be rejected after decoration. Both
    # checkers are configured to reject unused ignores for this fixture.
    await get_item("42")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    await get_item(42, verbose="yes")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    await get_item(42, True)  # type: ignore[call-arg]  # ty: ignore[too-many-positional-arguments]
    await router.post("/bad")(handler)("1")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    router.get("/sync")(sync_handler)  # type: ignore[type-var]  # ty: ignore[invalid-argument-type]
