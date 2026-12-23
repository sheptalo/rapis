# Dependency injection with Dishka

This Rapis app uses [Dishka](https://github.com/reagento/dishka) to inject
a `Something` instance into the `GET /` handler. The handler returns the
object's Python `id()` so you can see which requests share an instance.

## Run

From the repository root, start Granian with [uv](https://docs.astral.sh/uv/).
The `--with dishka` flag adds Dishka just for this command.

```bash
uv run --with dishka granian examples.dishka_integration.main:app
```

In another terminal, send two requests.

```bash
curl -sS -w '\n' http://127.0.0.1:8000/
curl -sS -w '\n' http://127.0.0.1:8000/
```

With the default single worker, both requests return HTTP 200 and the same
number. The exact value varies between runs.

```json
{"something": 4438238816}
```

## How it works

1. In [main.py](main.py), `YourProvider` registers `Something` with
   `Scope.APP`. Dishka creates it on first use and reuses it for the
   lifetime of the application container.
2. In [integration.py](integration.py), `DishkaMiddleware` opens a child
   container for each request, stores it in `request.state["container"]`,
   and closes it when the handler finishes.
3. `@inject` adds a keyword-only `_request: Request` parameter to the
   wrapper. Rapis supplies the request, and the wrapper uses its container
   to resolve parameters annotated with `FromDishka`.
4. `App(router, lifespan=lifespan)` closes the root container during
   graceful shutdown. A lifespan is an async context manager factory
   accepting the app: code before `yield` runs before requests, and
   cleanup runs after `yield`. Each Granian process worker has its own
   lifecycle.

Keep `@inject` directly above the function so `@router.get` registers
the wrapped handler.

```python
@router.get("/")
@inject
async def index(something: FromDishka[Something]) -> dict:
    return {"something": id(something)}
```
