# Benchmarks

Ten scenarios measure [in-process request time](#in-process-request-time)
without a server. [Run the benchmark](#run) on your machine, or see
[HttpArena HTTP/1.1 Python rankings](https://http-arena.com/#type=experimental,emerging,flagship&tuned=1&lang=Python)
for end-to-end HTTP performance.

## In-process request time

Bars show the best average time per request in nanoseconds (ns). Shorter is
faster. Each chart starts at zero and uses its own scale. The query chart
also shows rapis with the optional C extension disabled.

### Empty response (204)

```mermaid
---
config:
  xyChart:
    width: 460
    height: 140
    plotReservedSpacePercent: 35
    xAxis: {labelFontSize: 15, labelPadding: 56, showTick: false, showAxisLine: false}
    yAxis: {showLabel: false, showTick: false, showAxisLine: false}
  themeVariables:
    xyChart: {plotColorPalette: "#3887c9"}
---
xychart-beta horizontal
    x-axis ["rapis 269 ns", "BlackSheep 1429 ns", "Litestar 7333 ns", "FastAPI 15632 ns"]
    y-axis 0 --> 16000
    bar [269, 1429, 7333, 15632]
```

### Last of 200 dynamic routes

```mermaid
---
config:
  xyChart:
    width: 460
    height: 140
    plotReservedSpacePercent: 35
    xAxis: {labelFontSize: 15, labelPadding: 56, showTick: false, showAxisLine: false}
    yAxis: {showLabel: false, showTick: false, showAxisLine: false}
  themeVariables:
    xyChart: {plotColorPalette: "#3887c9"}
---
xychart-beta horizontal
    x-axis ["rapis 569 ns", "BlackSheep 19873 ns", "Litestar 10190 ns", "FastAPI 76709 ns"]
    y-axis 0 --> 80000
    bar [569, 19873, 10190, 76709]
```

### Percent-encoded query

```mermaid
---
config:
  xyChart:
    width: 460
    height: 175
    plotReservedSpacePercent: 35
    xAxis: {labelFontSize: 15, labelPadding: 56, showTick: false, showAxisLine: false}
    yAxis: {showLabel: false, showTick: false, showAxisLine: false}
  themeVariables:
    xyChart: {plotColorPalette: "#3887c9"}
---
xychart-beta horizontal
    x-axis ["rapis 550 ns", "rapis (no C) 3398 ns", "BlackSheep 9437 ns", "Litestar 9168 ns", "FastAPI 30945 ns"]
    y-axis 0 --> 32000
    bar [550, 3398, 9437, 9168, 30945]
```

### Five middleware layers

```mermaid
---
config:
  xyChart:
    width: 460
    height: 140
    plotReservedSpacePercent: 35
    xAxis: {labelFontSize: 15, labelPadding: 56, showTick: false, showAxisLine: false}
    yAxis: {showLabel: false, showTick: false, showAxisLine: false}
  themeVariables:
    xyChart: {plotColorPalette: "#3887c9"}
---
xychart-beta horizontal
    x-axis ["rapis 774 ns", "BlackSheep 1898 ns", "Litestar 7994 ns", "FastAPI 16199 ns"]
    y-axis 0 --> 17000
    bar [774, 1898, 7994, 16199]
```

<details>
<summary>All 10 scenarios, including times and ratios to rapis</summary>

### Best time per request (ns, lower is better)

| scenario                 | rapis | rapis (no C) | BlackSheep | Litestar | FastAPI |
| ------------------------ | ----: | -----------: | ---------: | -------: | ------: |
| empty, 204               |   269 |          260 |       1429 |     7333 |   15632 |
| path, 1 dynamic route    |   558 |          632 |       2615 |    10145 |   19313 |
| path, 50 dynamic routes  |   571 |          639 |       6889 |    10148 |   33998 |
| path, 200 dynamic routes |   569 |          633 |      19873 |    10190 |   76709 |
| query, 2 params          |   508 |          857 |       4409 |     9096 |   24763 |
| query, 6 params          |   674 |         1164 |      16733 |     9421 |   38230 |
| query, %-encoded         |   550 |         3398 |       9437 |     9168 |   30945 |
| empty + 1 middleware     |   446 |          447 |       1526 |     7816 |   15802 |
| empty + 3 middleware     |   605 |          602 |       1736 |     7969 |   15971 |
| empty + 5 middleware     |   774 |          771 |       1898 |     7994 |   16199 |

### Relative to rapis (lower is better)

| scenario                 | rapis | rapis (no C) | BlackSheep | Litestar | FastAPI |
| ------------------------ | ----: | -----------: | ---------: | -------: | ------: |
| empty, 204               |  1.00 |         0.99 |       5.24 |    26.98 |   57.38 |
| path, 1 dynamic route    |  1.00 |         1.11 |       4.61 |    18.07 |   34.09 |
| path, 50 dynamic routes  |  1.00 |         1.11 |      11.76 |    17.47 |   57.88 |
| path, 200 dynamic routes |  1.00 |         1.12 |      34.09 |    17.80 |  131.33 |
| query, 2 params          |  1.00 |         1.68 |       8.56 |    17.89 |   48.92 |
| query, 6 params          |  1.00 |         1.70 |      24.67 |    13.82 |   55.74 |
| query, %-encoded         |  1.00 |         6.14 |      16.98 |    16.51 |   55.55 |
| empty + 1 middleware     |  1.00 |         0.99 |       3.39 |    17.27 |   35.11 |
| empty + 3 middleware     |  1.00 |         0.99 |       2.86 |    13.04 |   25.97 |
| empty + 5 middleware     |  1.00 |         1.00 |       2.49 |    10.50 |   21.11 |

</details>

## Run

From the repository root, run the script with [uv](https://docs.astral.sh/uv/).
It installs rapis from this checkout and declares its Python dependencies inline.

```bash
uv run benchmarks/frameworks.py
```

The benchmark defaults to `N=10000` requests per batch and `ROUNDS=20`.

## Method

The benchmark uses ten scenarios and app factories. Each scenario
has a dedicated router. Dynamic route requests target the last registered
route and vary the integer ID to avoid measuring route cache hits.
The handlers accept integer path parameters or integer and string query
parameters and return `None` for a 204 response with an empty body.
FastAPI has `/docs` and `/openapi.json` turned off. Middleware passes requests
through at the request level in rapis and BlackSheep and at the ASGI level
in Litestar and FastAPI.

Variants run in a shuffled order within each round. The `rapis (no C)`
variant builds the same routes with Python argument binders and uses the
pure-Python query parser (`rapis/_query.py`).

### In-process

- Each app is called directly. The benchmark subtracts the cost of the
  empty call or, for ASGI, the cost of copying the request scope.
- Each batch starts with a short warm-up. **Best time** is the lowest batch
  average. **Relative to rapis** is the median of the per-round ratios,
  so it can differ from the ratio of the best times.

## Benchmark environment

Apple M4, macOS 26.7.3, Python 3.12.16, rapis
[`2eb0545`](https://github.com/sheptalo/rapis/commit/2eb05456f4a733886abaff9bc13325933f2defbd)
(package version 0.2.0), msgspec 0.23.0, BlackSheep 2.6.4, Litestar 2.25.0,
FastAPI 0.168.3 (Starlette 1.11.2). The run used the default batch size and
round count on 2026-12-24.

```bash
PYTHONHASHSEED=0 taskpolicy -t 0 -l 0 uv run --python 3.12 benchmarks/frameworks.py
```
