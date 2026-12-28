"""Wire-level Response tests using the installed RSGI server."""

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

_APP = """
import asyncio
from pathlib import Path
from rapis import App, Router, FileResponse, StreamingResponse

root = Path(__file__).parent
router = Router()

@router.route("/file", methods=("GET", "HEAD"))
async def file() -> FileResponse:
    return FileResponse(path=root / "data.bin")

@router.route("/stream", methods=("GET", "HEAD"))
async def stream() -> StreamingResponse:
    async def chunks():
        yield b"first"
        await asyncio.sleep(0.01)
        yield "猫"
    return StreamingResponse(stream=chunks(), media_type="text/plain")

@router.get("/idle")
async def idle() -> StreamingResponse:
    async def chunks():
        try:
            yield b"first"
            await asyncio.sleep(600)
        finally:
            (root / "closed").write_text("yes")
    return StreamingResponse(stream=chunks())

@router.get("/health")
async def health() -> dict:
    return {"ok": True}

app = App(router)
"""


def _request(
    port: int, method: str, path: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return (
            response.status,
            {key.lower(): value for key, value in response.getheaders()},
            response.read(),
        )
    finally:
        connection.close()


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX server shutdown test"
)
def test_granian_file_stream_and_disconnect(tmp_path: Path) -> None:
    pytest.importorskip("granian")
    data = bytes(range(256)) * 1024
    (tmp_path / "data.bin").write_bytes(data)
    (tmp_path / "wire_app.py").write_text(_APP)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    log = tmp_path / "server.log"
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    with log.open("wb") as output:
        server = subprocess.Popen(  # noqa: S603 - fixed executable, local fixture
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
                "wire_app:app",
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
                    if _request(port, "GET", "/health")[0] == 200:
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                pytest.fail(f"Granian did not start: {log.read_text()}")

            status, headers, body = _request(port, "GET", "/file")
            assert (status, body) == (200, data)
            assert int(headers["content-length"]) == len(data)

            status, headers, body = _request(
                port, "GET", "/file", {"Range": "bytes=90000-210000"}
            )
            assert (status, body) == (206, data[90000:210001])
            assert (
                headers["content-range"] == f"bytes 90000-210000/{len(data)}"
            )
            assert int(headers["content-length"]) == len(body)

            status, headers, body = _request(
                port, "GET", "/file", {"Range": "bytes=999999-"}
            )
            assert (status, body) == (416, b"")
            assert headers["content-range"] == f"bytes */{len(data)}"

            status, headers, body = _request(
                port, "HEAD", "/file", {"Range": "bytes=0-1"}
            )
            assert (status, body) == (200, b"")
            assert int(headers["content-length"]) == len(data)

            # Stream completion must not break the next keep-alive request.
            connection = http.client.HTTPConnection(
                "127.0.0.1", port, timeout=5
            )
            try:
                connection.request("GET", "/stream")
                response = connection.getresponse()
                assert response.status == 200
                assert response.read() == "first猫".encode()
                connection.request("GET", "/health")
                response = connection.getresponse()
                assert response.status == 200
                assert json.loads(response.read()) == {"ok": True}
            finally:
                connection.close()

            with socket.create_connection(
                ("127.0.0.1", port), timeout=5
            ) as conn:
                conn.sendall(b"GET /idle HTTP/1.1\r\nHost: localhost\r\n\r\n")
                received = b""
                while b"first" not in received:
                    chunk = conn.recv(1024)
                    assert chunk, "stream ended before first chunk"
                    received += chunk

            deadline = time.monotonic() + 5
            closed = tmp_path / "closed"
            while time.monotonic() < deadline:
                # The file becomes visible before write_text finishes.
                if closed.exists() and closed.read_text() == "yes":
                    break
                time.sleep(0.05)
            else:
                pytest.fail("stream generator did not close")
            assert _request(port, "GET", "/health")[0] == 200
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)
