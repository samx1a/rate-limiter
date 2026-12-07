"""The smoke test script, pointed at a local server instead of production."""

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
import uvicorn

from ratelimit.limits import Algorithm, LimitSpec
from scripts import smoke
from webapp.main import create_app
from webapp.settings import Settings


@contextmanager
def serve(settings: Settings) -> Iterator[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(settings), port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.fixture
def local_server() -> Iterator[str]:
    with serve(Settings()) as url:
        yield url


def test_smoke_passes_against_a_healthy_server(local_server: str) -> None:
    assert smoke.main(local_server, backend="memory") == []


def test_smoke_fails_if_the_server_is_not_on_redis(local_server: str) -> None:
    assert smoke.main(local_server) == ["limits are kept in redis"]


def test_smoke_rejects_non_http_urls() -> None:
    with pytest.raises(ValueError, match="expected an http"):
        smoke.get("file:///etc", "/passwd")


def test_smoke_reads_the_user_limit_from_the_server() -> None:
    settings = Settings(user_limit=LimitSpec(4, 60), algorithm=Algorithm.FIXED_WINDOW)
    with serve(settings) as url:
        assert smoke.main(url, backend="memory") == []


@pytest.mark.parametrize(
    ("text", "limit"), [("10/10s", (10, 10.0)), ("60/1m", (60, 60.0)), ("3/0.5s", (3, 0.5))]
)
def test_read_limit(text: str, limit: tuple[int, float]) -> None:
    assert smoke.read_limit(text) == limit


def test_wait_for_commit_returns_once_the_site_runs_it() -> None:
    naps: list[float] = []
    with serve(Settings(commit="abc123")) as url:
        assert smoke.wait_for_commit(url, "abc123", sleep=naps.append)
        assert naps == []  # already live: no waiting
        assert not smoke.wait_for_commit(url, "def456", timeout=0, sleep=naps.append)
        assert naps == []  # timed out without sleeping past the deadline


def test_cli_fails_if_the_commit_never_goes_live(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(smoke, "wait_for_commit", lambda *args, **kwargs: False)
    assert smoke.cli(["http://127.0.0.1:9", "--wait-for-commit", "def4567890"]) == 1
    assert "def4567 never went live" in capsys.readouterr().out
