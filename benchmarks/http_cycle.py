# /// script
# requires-python = ">=3.12"
# dependencies = ["rapis[standard]", "blacksheep", "litestar", "fastapi"]
#
# [tool.uv.sources]
# rapis = { path = "..", editable = true }
# ///
"""HTTP/1.1 latency and throughput on localhost with Granian and oha.

uv run benchmarks/http_cycle.py
ROUNDS=1 N=1000 CONNECTIONS=10 uv run benchmarks/http_cycle.py
"""

import argparse
import json
import os
import random
import shutil
import socket
import statistics
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection
from pathlib import Path

import frameworks as bench

HOST = "127.0.0.1"
OHA = shutil.which("oha")
ROUNDS = int(os.environ.get("ROUNDS", "3"))
CONNECTIONS = int(os.environ.get("CONNECTIONS", "50"))


def app() -> object:
    """Build the selected application inside the Granian worker."""
    variant = os.environ["BENCH_VARIANT"]
    bench.select_query_parser(variant)
    factory = bench.ASGI_FACTORIES.get(variant, bench.rapis_apps)
    return factory()[os.environ["BENCH_SCENARIO"]]


@contextmanager
def granian_server(
    variant: str, app_key: str
) -> Iterator[tuple[subprocess.Popen, int]]:
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
    interface = "asgi" if variant in bench.ASGI_FACTORIES else "rsgi"
    command = [
        sys.executable,
        "-m",
        "granian",
        "--factory",
        "http_cycle:app",
        f"--host={HOST}",
        f"--port={port}",
        f"--interface={interface}",
        "--http=1",
        "--http1-keep-alive",
        "--workers=1",
        "--log-level=warning",
        "--no-access-log",
        "--workers-kill-timeout=5",
    ]
    env = dict(os.environ, BENCH_VARIANT=variant, BENCH_SCENARIO=app_key)
    with subprocess.Popen(
        command, cwd=Path(__file__).parent, env=env
    ) as process:
        try:
            yield process, port
        finally:
            process.terminate()


def wait_until_ready(
    process: subprocess.Popen, port: int, target: str
) -> None:
    deadline = time.monotonic() + 30
    while process.poll() is None and time.monotonic() < deadline:
        connection = HTTPConnection(HOST, port, timeout=15)
        try:
            connection.request("GET", target)
            with connection.getresponse() as response:
                if response.status != 204:
                    raise RuntimeError(
                        f"GET {target} returned {response.status}"
                    )
                return
        except ConnectionRefusedError:
            time.sleep(0.05)
        finally:
            connection.close()
    raise RuntimeError(f"Granian failed to start on {HOST}:{port}")


def run_oha(port: int, target: str, count: int, connections: int) -> dict:
    command = [
        OHA,
        "--no-tui",
        "--output-format=json",
        "--http-version=1.1",
        "-t",
        "5s",
        "-n",
        str(count),
        "-c",
        str(connections),
    ]
    if "{id}" in target:
        # Vary the route ID without changing the host or the TCP connection.
        command.append("--rand-regex-url")
        target = target.replace("{id}", "[1-9][0-9]{7}")
    command.append(f"http://{HOST}:{port}{target}")
    report = json.loads(subprocess.check_output(command))
    statuses = report["statusCodeDistribution"]
    errors = report["errorDistribution"]
    if statuses != {"204": count} or errors:
        raise RuntimeError(
            f"Expected {count} HTTP 204, got {statuses}, {errors}"
        )
    return report


@contextmanager
def ready_servers(scenario: bench.Scenario) -> Iterator[dict[str, int]]:
    with ExitStack() as stack:
        servers = {
            variant: stack.enter_context(
                granian_server(variant, scenario.app_key)
            )
            for variant in bench.VARIANTS
        }
        target = scenario.target
        for process, port in servers.values():
            wait_until_ready(process, port, target.format(id=0))

        ports = {variant: port for variant, (_, port) in servers.items()}
        for port in ports.values():
            run_oha(port, target, bench.WARMUP_REQUESTS, 1)
        yield ports


def measure_scenario(
    scenario: bench.Scenario, rng: random.Random
) -> tuple[dict, dict]:
    latencies = {variant: [] for variant in bench.VARIANTS}
    rates = {variant: [] for variant in bench.VARIANTS}
    target = scenario.target
    requests = bench.REQUESTS_PER_BATCH

    with ready_servers(scenario) as ports:
        for _ in range(ROUNDS):
            for variant in rng.sample(bench.VARIANTS, len(bench.VARIANTS)):
                port = ports[variant]
                # Latency and throughput come from separate load levels.
                single = run_oha(port, target, requests, 1)
                p50_seconds = single["latencyPercentiles"]["p50"]
                latencies[variant].append(p50_seconds * 1_000_000)

                concurrent = run_oha(port, target, requests, CONNECTIONS)
                rates[variant].append(concurrent["summary"]["requestsPerSec"])

    return (
        {
            name: statistics.median(values)
            for name, values in latencies.items()
        },
        {name: statistics.median(values) for name, values in rates.items()},
    )


def main() -> None:
    if not OHA:
        raise SystemExit(
            "Install oha and add it to PATH (see benchmarks/README.md)"
        )
    if min(ROUNDS, CONNECTIONS, bench.REQUESTS_PER_BATCH) < 1:
        raise SystemExit("ROUNDS, N and CONNECTIONS must be positive")

    bench.print_versions("granian")
    client = subprocess.check_output([OHA, "--version"], text=True).strip()
    print(
        f"{client}, HTTP/1.1, ROUNDS={ROUNDS}, N={bench.REQUESTS_PER_BATCH}, "
        f"CONNECTIONS={CONNECTIONS}",
        flush=True,
    )

    latency_rows, throughput_rows = [], []
    rng = random.Random(0)
    for scenario in bench.SCENARIOS:
        latency, throughput = measure_scenario(scenario, rng)
        latency_rows.append((scenario.name, latency))
        throughput_rows.append((scenario.name, throughput))
        print(f"  {scenario.name}: done", file=sys.stderr)

    bench.print_table("p50 us/request, c=1", latency_rows, ".2f")
    bench.print_table(f"RPS, c={CONNECTIONS}", throughput_rows, ".0f")


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    main()
