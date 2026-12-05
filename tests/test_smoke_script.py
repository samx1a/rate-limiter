"""The smoke test script, pointed at a local server instead of production."""

import socket
import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn

from scripts import smoke
from webapp.main import create_app
from webapp.settings import Settings


@pytest.fixture
def local_server() -> Iterator[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(Settings()), port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


def test_smoke_passes_against_a_healthy_server(local_server: str) -> None:
    assert smoke.main(local_server, backend="memory") == []


def test_smoke_fails_if_the_server_is_not_on_redis(local_server: str) -> None:
    assert smoke.main(local_server) == ["limits are kept in redis"]


def test_smoke_rejects_non_http_urls() -> None:
    with pytest.raises(ValueError, match="expected an http"):
        smoke.get("file:///etc", "/passwd")
