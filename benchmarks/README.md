# Benchmarks

Ten scenarios measure [in-process request time](#in-process-request-time)
without a server. [Run the benchmark](#run) on your machine, or see
[HttpArena HTTP/1.1 Python rankings](https://http-arena.com/#type=experimental,emerging,flagship&tuned=1&lang=Python)
for end-to-end HTTP performance.

## In-process request time

Bars show the best average time per request in nanoseconds (ns). Shorter is
faster. Each chart starts at zero and uses its own scale. The query chart
also shows rapis with its pure-Python parser.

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
    x-axis ["rapis 368 ns", "BlackSheep 1389 ns", "Litestar 7025 ns", "FastAPI 15103 ns"]
    y-axis 0 --> 16000
    bar [368, 1389, 7025, 15103]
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
    x-axis ["rapis 889 ns", "BlackSheep 19624 ns", "Litestar 9874 ns", "FastAPI 75855 ns"]
    y-axis 0 --> 80000
    bar [889, 19624, 9874, 75855]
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
    x-axis ["rapis 886 ns", "rapis (no C) 3991 ns", "BlackSheep 9040 ns", "Litestar 8887 ns", "FastAPI 29988 ns"]
    y-axis 0 --> 32000
    bar [886, 3991, 9040, 8887, 29988]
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
    x-axis ["rapis 763 ns", "BlackSheep 1898 ns", "Litestar 7775 ns", "FastAPI 15577 ns"]
    y-axis 0 --> 16000
    bar [763, 1898, 7775, 15577]
```

<details>
<summary>All 10 scenarios, including times and ratios to rapis</summary>

### Best time per request (ns, lower is better)

| scenario                 | rapis | rapis (no C) | BlackSheep | Litestar | FastAPI |
| ------------------------ | ----: | -----------: | ---------: | -------: | ------: |
| empty, 204               |   368 |          372 |       1389 |     7025 |   15103 |
| path, 1 dynamic route    |   796 |          804 |       2542 |    10007 |   18949 |
| path, 50 dynamic routes  |   890 |          878 |       6839 |     9885 |   33188 |
| path, 200 dynamic routes |   889 |          889 |      19624 |     9874 |   75855 |
| query, 2 params          |   869 |          989 |       4344 |     8884 |   23626 |
| query, 6 params          |  1051 |         1282 |      16464 |     9209 |   36084 |
| query, %-encoded         |   886 |         3991 |       9040 |     8887 |   29988 |
| empty + 1 middleware     |   458 |          453 |       1486 |     7512 |   15288 |
| empty + 3 middleware     |   617 |          619 |       1710 |     7674 |   15493 |
| empty + 5 middleware     |   763 |          764 |       1898 |     7775 |   15577 |

### Relative to rapis (lower is better)

| scenario                 | rapis | rapis (no C) | BlackSheep | Litestar | FastAPI |
| ------------------------ | ----: | -----------: | ---------: | -------: | ------: |
| empty, 204               |  1.00 |         1.00 |       3.69 |    18.76 |   40.31 |
| path, 1 dynamic route    |  1.00 |         1.00 |       3.15 |    12.46 |   23.58 |
| path, 50 dynamic routes  |  1.00 |         0.99 |       7.52 |    11.06 |   36.92 |
| path, 200 dynamic routes |  1.00 |         1.00 |      21.77 |    11.13 |   83.70 |
| query, 2 params          |  1.00 |         1.16 |       5.00 |    10.31 |   28.18 |
| query, 6 params          |  1.00 |         1.22 |      15.50 |     8.78 |   34.15 |
| query, %-encoded         |  1.00 |         4.48 |      10.11 |    10.16 |   33.64 |
| empty + 1 middleware     |  1.00 |         1.00 |       3.26 |    16.40 |   33.45 |
| empty + 3 middleware     |  1.00 |         1.00 |       2.77 |    12.47 |   25.20 |
| empty + 5 middleware     |  1.00 |         1.00 |       2.49 |    10.20 |   20.52 |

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

Apple M4, macOS 26.7.3, Python 3.12.16, rapis 0.2.0a1, msgspec 0.23.0,
BlackSheep 2.6.4, Litestar 2.25.0, FastAPI 0.168.1 (Starlette 1.10.0).
The run used the defaults on 2026-12-16.

```bash
taskpolicy -t 0 -l 0 uv run benchmarks/frameworks.py
```
