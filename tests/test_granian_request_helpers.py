"""Wire-level coverage of bounded manual reads and repeated cookies."""

import http.client
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

_APP = """
from rapis import App, Router, Request, Response, BodyParser

router = Router()

async def read(handler, request):
    await request.read()
    return await handler(request)

router.outer_middlewares.append(read)
parser = BodyParser()
parser.max_body_size = 11

@router.post("/body")
@parser
async def body(request: Request, value: int) -> Response:
    assert await request.read() is request.body
    response = Response(body=request.body)
    response.set_cookie("a", request.cookies.get("test", "missing"))
    response.delete_cookie("b")
    return response

@router.post("/raw")
async def raw(request: Request) -> Response:
    return Response(body=await request.read())

@router.get("/health")
async def health() -> Response:
    return Response(body=b"ok")

app = App(router, max_body_size=24)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX server fixture")
def test_granian_request_helpers(tmp_path: Path) -> None:
    pytest.importorskip("granian")
    (tmp_path / "request_helpers_app.py").write_text(_APP)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    def request(
        method: str,
        path: str,
        body: bytes | list[bytes] | None = None,
    ) -> tuple[int, bytes, list[str]]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request(
                method,
                path,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Cookie": "test=ok",
                },
                encode_chunked=isinstance(body, list),
            )
            response = connection.getresponse()
            cookies = [
                value
                for key, value in response.getheaders()
                if key.lower() == "set-cookie"
            ]
            return response.status, response.read(), cookies
        finally:
            connection.close()

    log = tmp_path / "server.log"
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    with log.open("wb") as output:
        server = subprocess.Popen(  # noqa: S603 - fixed local command
            [
                sys.executable,
                "-m",
                "granian",
                "--interface",
                "rsgi",
                "--loop",
                "asyncio",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "request_helpers_app:app",
            ],
            cwd=tmp_path,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and server.poll() is None:
                try:
                    if request("GET", "/health")[0] == 200:
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                pytest.fail(f"Granian did not start: {log.read_text()}")

            data = b'{"value":7}'
            for payload in (data, [data[:5], data[5:]]):
                status, content, cookies = request("POST", "/body", payload)
                assert (status, content) == (200, data)
                assert len(cookies) == 2
                assert cookies[0].startswith("a=ok;")
                assert "Secure" in cookies[0] and "HttpOnly" in cookies[0]
                assert "Max-Age=0" in cookies[1]

            assert request("POST", "/body", data + b" ")[0] == 413
            assert request("POST", "/body", [data, b" "])[0] == 413
            assert request("POST", "/raw", b"x" * 24)[:2] == (200, b"x" * 24)
            assert request("POST", "/raw", b"x" * 25)[0] == 413
            assert request("POST", "/raw", [b"x" * 24, b"x"])[0] == 413
            assert request("GET", "/health")[:2] == (200, b"ok")
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
