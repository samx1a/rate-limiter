"""A real Redis that's up but refuses writes: out of memory, or a read-only replica.

test_redis_failure.py fakes these errors. These make a real server refuse, because
the error text differs between Redis versions (Redis 6 wraps errors from inside a
script in "Error running script ...") and a fake only shows what I expected.
Server-wide settings change here, so they need REDIS_DISPOSABLE=1.
"""

import contextlib
from collections.abc import Iterator

import pytest
import redis

from ratelimit.decision import LimiterUnavailable
from ratelimit.limits import Algorithm, LimitSpec
from ratelimit.redis_limiters import build_redis_limiter, is_unavailable
from tests.conftest import REDIS_URL

pytestmark = pytest.mark.redis
REDIS_ALGORITHMS = [a for a in Algorithm if a is not Algorithm.COUNTER]


@pytest.fixture
def out_of_memory(disposable_redis: redis.Redis) -> Iterator[None]:
    before = disposable_redis.config_get("maxmemory*")
    disposable_redis.config_set("maxmemory-policy", "noeviction")
    disposable_redis.config_set("maxmemory", 1)  # 1 byte: every write that needs memory fails
    try:
        yield
    finally:
        disposable_redis.config_set("maxmemory", str(before["maxmemory"]))
        disposable_redis.config_set("maxmemory-policy", str(before["maxmemory-policy"]))


def test_the_refusal_patterns_match_both_redis_versions() -> None:
    redis6 = redis.ResponseError(
        "Error running script (call to f_d3f0): @user_script:67: @user_script: 67: "
        "-OOM command not allowed when used memory > 'maxmemory'."
    )
    assert is_unavailable(redis6)
    assert is_unavailable(redis.ResponseError("BUSY Redis is busy running a script."))
    assert not is_unavailable(redis.ResponseError("ERR user_script:1: attempt to call nil"))


@pytest.mark.parametrize("algorithm", REDIS_ALGORITHMS)
def test_an_out_of_memory_redis_is_an_outage_not_a_crash(
    algorithm: Algorithm, prefix: str, out_of_memory: None
) -> None:
    limiter = build_redis_limiter(
        algorithm, LimitSpec(5, 10), redis.Redis.from_url(REDIS_URL), prefix=prefix
    )
    with contextlib.suppress(LimiterUnavailable):  # what we want: the service falls back
        limiter.hit("k")
    # Anything else (a ResponseError) would have been raised out of here: a 500.
    # Allowed is fine too: Redis 6 only checks memory before a script's first write,
    # and the sliding log's first write (pruning) frees memory rather than using it.


@pytest.fixture
def read_only(disposable_redis: redis.Redis) -> Iterator[None]:
    """A replica of a primary that doesn't exist (nothing listens on port 1): what a
    client still pointed at the old node sees after a failover. Reads work, writes
    get READONLY."""
    disposable_redis.replicaof("127.0.0.1", 1)
    try:
        yield
    finally:
        disposable_redis.replicaof("NO", "ONE")


@pytest.mark.parametrize("algorithm", REDIS_ALGORITHMS)
def test_a_read_only_replica_is_an_outage_not_a_crash(
    algorithm: Algorithm, prefix: str, read_only: None
) -> None:
    limiter = build_redis_limiter(
        algorithm, LimitSpec(5, 10), redis.Redis.from_url(REDIS_URL), prefix=prefix
    )
    with pytest.raises(LimiterUnavailable):  # every script writes, so all must refuse
        limiter.hit("k")
