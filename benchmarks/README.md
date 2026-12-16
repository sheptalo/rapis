# Benchmarks

The same ten scenarios measure [HTTP round trips](#http-round-trip) over TCP
and [in-process request time](#in-process-request-time) without a server.
[Run both benchmarks](#run) to compare them on your machine.

## HTTP round trip

These charts show an empty 204 response from Granian over HTTP/1.1 on
localhost. The latency run sends one request at a time. The throughput
run uses 50 concurrent connections.

### Median latency (lower is better)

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
    x-axis ["rapis 55.42 µs", "BlackSheep 59.29 µs", "Litestar 67.42 µs", "FastAPI 76.75 µs"]
    y-axis 0 --> 80
    bar [55.42, 59.29, 67.42, 76.75]
```

### Requests per second (higher is better)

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
    xyChart: {plotColorPalette: "#269779"}
---
xychart-beta horizontal
    x-axis ["rapis 171062", "BlackSheep 136886", "Litestar 74451", "FastAPI 41871"]
    y-axis 0 --> 180000
    bar [171062, 136886, 74451, 41871]
```

<details>
<summary>HTTP latency and throughput for all 10 scenarios</summary>

### Median latency (µs per request, one connection)

| scenario                 | rapis | rapis (no C) | BlackSheep | Litestar | FastAPI |
| ------------------------ | ----: | -----------: | ---------: | -------: | ------: |
| empty, 204               | 55.42 |        55.42 |      59.29 |    67.42 |   76.75 |
| path, 1 dynamic route    | 56.33 |        56.54 |      61.75 |    70.79 |   84.96 |
| path, 50 dynamic routes  | 56.42 |        56.38 |      66.38 |    70.58 |  100.00 |
| path, 200 dynamic routes | 56.33 |        56.38 |      79.25 |    70.62 |  146.50 |
| query, 2 params          | 56.50 |        56.67 |      62.96 |    69.17 |   91.25 |
| query, 6 params          | 56.58 |        56.67 |      75.38 |    69.17 |  103.04 |
| query, %-encoded         | 56.62 |        60.75 |      68.79 |    69.54 |   96.54 |
| empty + 1 middleware     | 55.46 |        55.42 |      58.58 |    67.54 |   78.08 |
| empty + 3 middleware     | 55.46 |        55.46 |      59.17 |    67.62 |   78.00 |
| empty + 5 middleware     | 55.75 |        56.25 |      59.50 |    68.42 |   78.42 |

### Throughput (requests per second, 50 connections)

| scenario                 |  rapis | rapis (no C) | BlackSheep | Litestar | FastAPI |
| ------------------------ | -----: | -----------: | ---------: | -------: | ------: |
| empty, 204               | 171062 |       168400 |     136886 |    74451 |   41871 |
| path, 1 dynamic route    | 158292 |       164069 |     125750 |    58427 |   32834 |
| path, 50 dynamic routes  | 167305 |       165069 |      82206 |    61052 |   20277 |
| path, 200 dynamic routes | 165239 |       161074 |      33954 |    59895 |   10267 |
| query, 2 params          | 162469 |       162210 |     111611 |    67218 |   26449 |
| query, 6 params          | 163499 |       162660 |      42235 |    64980 |   18833 |
| query, %-encoded         | 167392 |       103875 |      60345 |    67634 |   22121 |
| empty + 1 middleware     | 173697 |       168055 |     141199 |    76926 |   42497 |
| empty + 3 middleware     | 173018 |       168073 |     140526 |    75927 |   41676 |
| empty + 5 middleware     | 169571 |       171113 |     120226 |    73583 |   41487 |

</details>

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

From the repository root, run either script with [uv](https://docs.astral.sh/uv/).
Both scripts install rapis from this checkout and declare their Python
dependencies inline. The HTTP benchmark also needs [oha](https://github.com/hatoo/oha)
on `PATH` (`brew install oha` on macOS).

```bash
uv run benchmarks/frameworks.py
uv run benchmarks/http_cycle.py
```

Both scripts default to `N=10000` requests per batch. The in-process benchmark
uses `ROUNDS=20`. The HTTP benchmark uses `ROUNDS=3` and `CONNECTIONS=50`
for throughput. This shorter run checks the HTTP setup.

```bash
ROUNDS=1 N=1000 CONNECTIONS=10 uv run benchmarks/http_cycle.py
```

## Method

Both scripts use the same ten scenarios and app factories. Each scenario
has a dedicated router. Dynamic route requests target the last registered
route and vary the integer ID to avoid measuring route cache hits.
The handlers accept integer path parameters or integer and string query
parameters and return `None` for a 204 response with an empty body.
FastAPI has `/docs` and `/openapi.json` turned off. Middleware passes requests
through at the request level in rapis and BlackSheep and at the ASGI level
in Litestar and FastAPI.

Variants run in a shuffled order within each round. The `rapis (no C)`
variant uses the same app with the pure-Python query parser
(`rapis/_query.py`) instead of the C module.

### HTTP

- Each variant runs on its own loopback port with one Granian worker.
  rapis uses RSGI. BlackSheep, Litestar and FastAPI use ASGI.
  Only one variant receives traffic at a time.
- Each server gets a readiness check and 500 warm-up requests before timing.
  oha sends HTTP/1.1 GET requests with keep-alive and generates random
  eight-digit IDs for dynamic routes. Each batch opens its own connections.
  Any failed request or status other than 204 invalidates the run.
- **Latency** is the median of the per-round p50 response times reported by
  oha with one connection. **Throughput** is the median requests per second
  from separate batches with `CONNECTIONS` concurrent connections.
  The client and server share a machine, so both can limit throughput.

### In-process

- Each app is called directly. The benchmark subtracts the cost of the
  empty call or, for ASGI, the cost of copying the request scope.
- Each batch starts with a short warm-up. **Best time** is the lowest batch
  average. **Relative to rapis** is the median of the per-round ratios,
  so it can differ from the ratio of the best times.

## Benchmark environment

Apple M4, macOS 26.7.3, Python 3.12.16, rapis 0.2.0a1, msgspec 0.23.0,
BlackSheep 2.6.4, Litestar 2.25.0, FastAPI 0.168.1 (Starlette 1.10.0).
The HTTP run used Granian 2.8.10, uvloop 0.24.0 and oha 1.16.0.

Both runs used the defaults on 2026-12-16.

```bash
taskpolicy -t 0 -l 0 uv run benchmarks/frameworks.py
taskpolicy -t 0 -l 0 uv run benchmarks/http_cycle.py
```
