# Rapis

Rapis is a small async HTTP framework for [RSGI](https://github.com/emmett-framework/granian/blob/master/docs/spec/RSGI.md).
It runs on Granian, uses [msgspec](https://msgspec.dev/) for JSON validation
and serialization, and resolves handler arguments when the app is built.

**Python 3.12+ · MIT · Pre-alpha**

> This README describes `main`. The [PyPI release, 0.0.4](https://pypi.org/project/rapis/0.0.4/),
> still uses `WebApp` and `AppRouter`. Use the checkout below for the
> `App` and `Router` API shown here.

## Quick start

Clone the project and run the [lobby example](examples/lobby) with [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/sheptalo/rapis.git
cd rapis
uv run granian examples.lobby.main:app
```

In another terminal, create a room:

```bash
curl -i http://127.0.0.1:8000/rooms \
  -H 'Content-Type: application/json' \
  -d '{"name":"Night Shift","host":"pilot"}'
```

The app returns `201 Created` and JSON with the room ID.

## Write a route

Save this as `main.py` at the root of the checkout:

```python
from rapis import App, MsgSpecParser, Router

router = Router()
router.parser = MsgSpecParser()


@router.get("/items/{item_id}")
async def get_item(item_id: int, verbose: bool = False) -> dict:
    return {"id": item_id, "verbose": verbose}


app = App(router)
```

Run `uv run granian main:app` instead of the lobby server. Request
`/items/42?verbose=true` to get `{"id":42,"verbose":true}`.

## More

- [Lobby API](examples/lobby): typed JSON bodies, validation errors and a
  two-route app you can run.
- [Request handling](docs/request-handling.md): argument resolution, responses,
  and scoped middleware.
- [Benchmarks](benchmarks): in-process comparisons with FastAPI, Litestar, and
  BlackSheep. They measure framework overhead, not HTTP throughput.
