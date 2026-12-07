"""What happens when Redis is down: fail open (default) or fail closed."""

import logging
import time
from typing import Any

import pytest
import redis
from fastapi.testclient import TestClient

from ratelimit import FakeClock
from ratelimit.breaker import BreakerState, CircuitBreaker
from ratelimit.decision import LimiterUnavailable
from ratelimit.limits import LimitSpec
from ratelimit.redis_limiters import RedisTokenBucket, connect
from webapp.main import build_service, create_app
from webapp.settings import Backend, Settings

DEAD_REDIS = "redis://127.0.0.1:1/0"  # nothing listens on port 1


def settings(fail_open: bool, local_fallback: bool = False) -> Settings:
    return Settings(
        backend=Backend.REDIS,
        redis_url=DEAD_REDIS,
        fail_open=fail_open,
        local_fallback=local_fallback,
        ip_limit=LimitSpec(5, 60),
        user_limit=LimitSpec(5, 60),
    )


def test_unreachable_redis_raises_limiter_unavailable() -> None:
    bucket = RedisTokenBucket(connect(DEAD_REDIS), 5, 1.0)
    with pytest.raises(LimiterUnavailable):
        bucket.hit("k")
    with pytest.raises(LimiterUnavailable):
        bucket.reset("k")


def test_fail_open_serves_requests_without_limit_headers() -> None:
    c = TestClient(create_app(settings(fail_open=True)))
    response = c.get("/api/hello", headers={"x-user-id": "alice"})
    assert response.status_code == 200
    assert "RateLimit-Limit" not in response.headers


def test_fail_closed_returns_503() -> None:
    c = TestClient(create_app(settings(fail_open=False)))
    response = c.get("/api/hello")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert response.json()["error"] == "limiter_unavailable"
    assert response.headers["Content-Type"] == "application/problem+json"
    # The failed check still shows up in the latency histogram.
    assert "ratelimit_check_duration_ms_count 1" in c.get("/api/metrics").text


def test_local_fallback_keeps_limiting_when_redis_is_down() -> None:
    c = TestClient(create_app(settings(fail_open=False, local_fallback=True)))
    codes = [c.get("/api/hello", headers={"x-user-id": "alice"}).status_code for _ in range(7)]
    assert codes == [200] * 5 + [429] * 2  # limits are 5/60s, enforced from memory
    # A new user from the same IP: the per-IP limit is held in memory too.
    response = c.get("/api/hello", headers={"x-user-id": "bob"})
    assert response.status_code == 429
    assert response.json()["policy"] == "ip"


def test_an_outage_fails_fast() -> None:
    c = TestClient(create_app(settings(fail_open=True)))
    started = time.monotonic()
    c.get("/api/hello")
    assert time.monotonic() - started < 2


class FlakyRedis:
    """Just enough of a Redis client to count calls and fail on demand."""

    def __init__(self) -> None:
        self.calls = 0
        self.up = False

    def register_script(self, source: str) -> Any:
        def run(keys: list[str], args: list[Any]) -> list[Any]:
            self.calls += 1
            if not self.up:
                raise redis.ConnectionError("connection refused")
            return [1, 4, "0", "1000"]

        return run


def state_of(breaker: CircuitBreaker) -> BreakerState:
    """Read the state through a call. After `assert breaker.state is OPEN`, mypy treats
    breaker.state as OPEN for the rest of the function, but it changes underneath."""
    return breaker.state


def test_breaker_stops_calling_redis_during_an_outage() -> None:
    client = FlakyRedis()
    clock = FakeClock()
    breaker = CircuitBreaker(threshold=3, cooldown=5, clock=clock)
    bucket = RedisTokenBucket(client, 5, 1.0, breaker=breaker)  # type: ignore[arg-type]
    for _ in range(10):
        with pytest.raises(LimiterUnavailable):
            bucket.hit("k")
    assert client.calls == 3  # the other 7 failed instantly without touching Redis
    assert breaker.state is BreakerState.OPEN

    client.up = True
    clock.advance(5)
    assert bucket.hit("k").allowed  # the trial call goes through and closes it
    assert state_of(breaker) is BreakerState.CLOSED


def test_a_script_error_still_finishes_the_half_open_trial() -> None:
    class BrokenScript(FlakyRedis):
        def register_script(self, source: str) -> Any:
            def run(keys: list[str], args: list[Any]) -> list[Any]:
                raise redis.ResponseError("ERR user_script:1: boom")

            return run

    clock = FakeClock()
    breaker = CircuitBreaker(threshold=1, cooldown=5, clock=clock)
    breaker.record_failure()
    clock.advance(5)
    bucket = RedisTokenBucket(BrokenScript(), 5, 1.0, breaker=breaker)  # type: ignore[arg-type]
    with pytest.raises(redis.ResponseError):
        bucket.hit("k")  # a real bug propagates...
    assert breaker.state is BreakerState.CLOSED  # ...but Redis answered, so it's up


def test_ready_reports_503_while_health_stays_ok() -> None:
    c = TestClient(create_app(settings(fail_open=True)))
    ready = c.get("/api/ready")
    assert ready.status_code == 503
    assert ready.json() == {
        "ok": False,
        "backend": "redis",
        "error": "ConnectionError",
        "breaker": "closed",
    }
    assert c.get("/api/health").status_code == 200  # don't restart over a Redis outage


def test_breaker_state_shows_up_in_ready_and_metrics() -> None:
    c = TestClient(create_app(settings(fail_open=True, local_fallback=True)))
    for _ in range(3):  # default threshold: 3 failures in a row
        c.get("/api/hello")
    assert c.get("/api/ready").json()["breaker"] == "open"
    metrics = c.get("/api/metrics").text
    assert "ratelimit_breaker_open 1" in metrics
    assert (
        "# TYPE ratelimit_breaker_opens_total counter\nratelimit_breaker_opens_total 1" in metrics
    )


def test_503_retry_after_matches_the_breaker_cooldown() -> None:
    dead = Settings(
        backend=Backend.REDIS,
        redis_url=DEAD_REDIS,
        fail_open=False,
        local_fallback=False,
        breaker_threshold=1,
        breaker_cooldown=7.0,
    )
    c = TestClient(create_app(dead))
    c.get("/api/hello")  # trips the breaker
    response = c.get("/api/hello")
    assert response.status_code == 503
    assert response.headers["Retry-After"] in {"6", "7"}  # not "1"


def test_memory_keys_count_the_fallback_during_an_outage() -> None:
    c = TestClient(create_app(settings(fail_open=False, local_fallback=True)))
    assert "ratelimit_memory_keys 0" in c.get("/api/metrics").text
    c.get("/api/hello", headers={"x-user-id": "alice"})
    assert "ratelimit_memory_keys 2" in c.get("/api/metrics").text  # IP + alice


def test_an_unreachable_host_fails_within_one_timeout() -> None:
    """10.255.255.1 is unroutable, so the connect times out rather than being refused.
    That's the slow kind of outage; it must cost one timeout, not one per retry."""
    client = connect("redis://10.255.255.1:6379/0", timeout=0.25, connect_timeout=0.25)
    bucket = RedisTokenBucket(client, 5, 1.0)
    started = time.monotonic()
    with pytest.raises(LimiterUnavailable):
        bucket.hit("k")
    assert time.monotonic() - started < 0.6
    # _retries, not get_retries(): that method is newer than redis 5.0.1, the oldest
    # version pyproject allows.
    assert client.connection_pool.connection_kwargs["retry"]._retries == 0


def test_degraded_decisions_say_so_in_server_timing() -> None:
    c = TestClient(create_app(settings(fail_open=False, local_fallback=True)))
    response = c.get("/api/hello", headers={"x-user-id": "alice"})
    assert response.status_code == 200
    assert response.headers["Server-Timing"].endswith(';desc="degraded"')


def test_head_on_ready_reports_503_while_redis_is_down() -> None:
    assert TestClient(create_app(settings(fail_open=True))).head("/api/ready").status_code == 503


class RefusingRedis(FlakyRedis):
    """Answers every call with an error reply, like a Redis that's up but can't serve."""

    def __init__(self, error: redis.RedisError) -> None:
        super().__init__()
        self.error = error

    def register_script(self, source: str) -> Any:
        def run(keys: list[str], args: list[Any]) -> list[Any]:
            self.calls += 1
            raise self.error

        return run


@pytest.mark.parametrize(
    "error",
    [
        redis.exceptions.OutOfMemoryError("command not allowed when used memory > 'maxmemory'"),
        redis.exceptions.ReadOnlyError("You can't write against a read only replica."),
        redis.exceptions.ClusterDownError("The cluster is down"),
        redis.exceptions.MasterDownError("Link with MASTER is down"),
        redis.exceptions.TryAgainError("Multiple keys request during rehashing of slot"),
        redis.ResponseError("BUSY Redis is busy running a script."),
    ],
    ids=["OOM", "READONLY", "CLUSTERDOWN", "MASTERDOWN", "TRYAGAIN", "BUSY"],
)
def test_redis_that_answers_but_cannot_serve_counts_as_down(error: redis.RedisError) -> None:
    client = RefusingRedis(error)
    breaker = CircuitBreaker(threshold=2, cooldown=5, clock=FakeClock())
    bucket = RedisTokenBucket(client, 5, 1.0, breaker=breaker)  # type: ignore[arg-type]
    for _ in range(3):
        with pytest.raises(LimiterUnavailable):
            bucket.hit("k")
    assert client.calls == 2  # and it trips the breaker like any outage
    assert breaker.state is BreakerState.OPEN


def test_a_full_redis_falls_back_instead_of_500s() -> None:
    client = RefusingRedis(redis.exceptions.OutOfMemoryError("OOM command not allowed"))
    s = settings(fail_open=False, local_fallback=True)
    app = create_app(s, build_service(s, client))  # type: ignore[arg-type]
    response = TestClient(app).get("/api/hello", headers={"x-user-id": "alice"})
    assert response.status_code == 200
    assert response.headers["Server-Timing"].endswith(';desc="degraded"')


def test_ready_is_a_503_not_a_500_when_redis_refuses_the_ping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoPing:
        def register_script(self, source: str) -> Any:
            return None

        def ping(self) -> bool:
            raise redis.exceptions.NoPermissionError("this user has no permissions to run 'ping'")

    monkeypatch.setattr("webapp.main.redis_client", lambda settings: NoPing())
    response = TestClient(create_app(settings(fail_open=True))).get("/api/ready")
    assert response.status_code == 503
    assert response.json()["error"] == "NoPermissionError"


class ShardedRedis(FlakyRedis):
    """Single-key scripts work; the batched one is refused, like a sharded database
    does when the keys are in different slots."""

    def __init__(self) -> None:
        super().__init__()
        self.batched_calls = 0

    def register_script(self, source: str) -> Any:
        def run(keys: list[str], args: list[Any]) -> list[Any]:
            if len(keys) > 1:
                self.batched_calls += 1
                raise redis.exceptions.ClusterCrossSlotError(
                    "Keys in request don't hash to the same slot"
                )
            return [1, 4, "0", "1000"]

        return run


def test_a_store_that_cannot_batch_turns_batching_off_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    on_redis = Settings(backend=Backend.REDIS, redis_url=DEAD_REDIS)
    client = ShardedRedis()
    app = create_app(on_redis, build_service(on_redis, client))  # type: ignore[arg-type]
    c = TestClient(app)
    assert c.get("/api/info").json()["redis_batch"] is True
    assert "ratelimit_batching 1" in c.get("/api/metrics").text
    with caplog.at_level(logging.WARNING, logger="ratelimit.service"):
        codes = [c.get("/api/hello", headers={"x-user-id": "alice"}).status_code for _ in range(5)]
    assert codes == [200] * 5  # not a 500 each
    assert client.batched_calls == 1  # tried once, then stopped asking
    warnings = [r for r in caplog.records if r.name == "ratelimit.service"]
    assert [r.event for r in warnings] == ["batching_off"]  # type: ignore[attr-defined]
    assert c.get("/api/info").json()["redis_batch"] is False
    assert "ratelimit_batching 0" in c.get("/api/metrics").text


def test_admin_reset_503_also_waits_for_the_breaker() -> None:
    dead = Settings(
        backend=Backend.REDIS,
        redis_url=DEAD_REDIS,
        admin_token="adm1n",
        breaker_threshold=1,
        breaker_cooldown=7.0,
    )
    c = TestClient(create_app(dead))
    c.get("/api/hello")  # trips the breaker (and falls back)
    response = c.post(
        "/api/admin/reset",
        json={"scope": "user", "subject": "alice"},
        headers={"authorization": "Bearer adm1n"},
    )
    assert response.status_code == 503
    assert response.headers["Retry-After"] in {"6", "7"}  # not "1"
