# Contributing to Rapis

For a bug report, include the smallest app that reproduces the issue, the
request you sent, and the response you expected and received. Include your
Python, Rapis and Granian versions. You can [open an issue](https://github.com/sheptalo/rapis/issues)
or send a pull request with a failing test and a fix.

Please follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Set up a checkout

Install [uv](https://docs.astral.sh/uv/) and clone the repository. If you
plan to submit a pull request from a fork, use your fork's URL below.

```bash
git clone https://github.com/sheptalo/rapis.git
cd rapis
uv sync --locked
```

Rapis requires Python 3.12 or newer. The checkout defaults to Python 3.12.
`uv sync --locked` installs the local package and development tools in
`.venv`. Run the remaining commands from the repository root.

To try the app locally, start the [lobby example](examples/lobby/README.md)
and follow its curl examples in a second terminal.

```bash
uv run --no-sync granian examples.lobby.main:app
```

## Make a change

- For routing or request handling changes, start with the
  [request handling guides](https://github.com/sheptalo/rapis/wiki). Add a test in
  [tests/](tests/) that exercises the affected request and checks the
  status, headers or body.
- For a public API change, update the relevant docstrings and any affected
  examples. Run the example using its README instructions.
- If you change dependencies in `pyproject.toml`, run `uv sync` and include
  the resulting `uv.lock` changes.

## Run the checks

These are the [CI checks](.github/workflows/ci.yml) for Python 3.12.

```bash
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync pytest -q --cov --cov-report=term-missing
```

CI also runs the test suite on Python 3.13, 3.14 and 3.15. During development
you can run a single test file with `uv run --no-sync pytest -q tests/test_app_dispatch.py`.

To enable the optional [pre-commit hooks](.pre-commit-config.yaml), run
`uv run --no-sync pre-commit install`. Some hooks edit files, so review
the diff before staging those changes.

### Query parser

Rapis uses the optional C extension in [`rapis/_speedups.c`](rapis/_speedups.c)
when available and falls back to [`rapis/_query.py`](rapis/_query.py).
Keep their behavior in sync. After editing the C source, rebuild with a C
compiler available, verify the extension loads, and run the parser tests.

```bash
uv sync --locked --reinstall-package rapis
uv run --no-sync python -c "import rapis._speedups"
uv run --no-sync pytest -q tests/test_parsing.py -k parse_query
```

The coverage report measures Python lines and branches. It excludes C code.

### Benchmarks

For performance changes, compare the same scenarios before and after the
change on the same machine. The [benchmark guide](benchmarks/README.md)
describes the default runs and the metrics. These shorter runs check that
the scripts work. The HTTP script requires [oha](https://github.com/hatoo/oha)
on `PATH`.

```bash
ROUNDS=1 N=1000 uv run benchmarks/frameworks.py
ROUNDS=1 N=1000 CONNECTIONS=10 uv run benchmarks/http_cycle.py
```

The HTTP script measures median latency with one connection and throughput
with 50 connections by default. To investigate a throughput gap, compare
the mean response time and requests per second from the same load run.

Report in-process time, HTTP latency and throughput separately. Include
the hardware, versions, batch size, rounds and connection count with your
results.

## Open a pull request

Target `main`. Describe the problem, the behavior after the change and how
you verified it. For a bug fix, include the reproduction steps or link to
the regression test. Mention any compatibility changes and checks you
couldn't run.
