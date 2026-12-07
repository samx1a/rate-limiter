"""Rate limiters whose state lives in Redis, shared by every app server.

Each limiter is one Lua script that reads, decides and writes in a single atomic
step. Python never does "GET, then decide, then SET": two servers doing that at the
same moment would both see the old value and both admit a request (a race).

Time comes from the Redis server clock by default, so app servers with slightly
different clocks still agree. Tests can pass ``now_ms`` to control time.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Callable, Sequence
from importlib import resources
from typing import Any, TypeVar

import redis
from redis.backoff import NoBackoff
from redis.exceptions import (
    ClusterCrossSlotError,
    ClusterDownError,
    OutOfMemoryError,
    ReadOnlyError,
    TryAgainError,
)
from redis.retry import Retry

from ratelimit.breaker import CircuitBreaker
from ratelimit.decision import (
    BatchUnsupported,
    Decision,
    LimiterUnavailable,
    RateLimiter,
    validate_cost,
)
from ratelimit.limits import Algorithm, LimitSpec

NowMs = Callable[[], float]
R = TypeVar("R")


def script_source(algorithm: str, driver: str = "single") -> str:
    """One Lua script: the shared prelude, one algorithm's ``decide()``, and a driver
    (``single`` checks one key, ``multi`` checks several, all or nothing)."""
    lua = resources.files("ratelimit.lua")
    parts = ("_prelude.lua", f"{algorithm}.lua", f"_{driver}.lua")
    return "\n".join(lua.joinpath(part).read_text() for part in parts)


def load_script(client: redis.Redis, algorithm: str, driver: str = "single") -> Any:
    # register_script runs via EVALSHA and reloads the script if Redis lost it (NOSCRIPT).
    return client.register_script(script_source(algorithm, driver))


def is_unavailable(exc: BaseException) -> bool:
    """Is this Redis error "can't serve you right now" rather than a bug?

    Unreachable and too slow, obviously. But Redis can also answer and still refuse:
    out of memory (OOM), a replica that was promoted late or not at all (READONLY),
    a cluster or primary that's down (CLUSTERDOWN, MASTERDOWN), a slot moving
    (TRYAGAIN), or another script hogging the server (BUSY). For a limiter those are
    an outage like any other: use the fallback, don't turn every request into a 500.
    """
    if isinstance(
        exc,
        redis.ConnectionError
        | redis.TimeoutError
        | OutOfMemoryError
        | ReadOnlyError
        | ClusterDownError
        | TryAgainError,
    ):
        return True
    # BUSY never gets its own class. And Redis 6 wraps an error from inside a script
    # as "Error running script (...): @user_script: 67: -OOM command not allowed...",
    # so the code is only in the message (Redis 7 sends it as the reply's code).
    return isinstance(exc, redis.ResponseError) and _REFUSAL.search(str(exc)) is not None


_REFUSAL = re.compile(r"(?:^|: -)(?:OOM|READONLY|CLUSTERDOWN|MASTERDOWN|TRYAGAIN|BUSY) ")


def _ms_to_s(value: Any) -> float:
    ms = float(value)
    return math.inf if ms < 0 else ms / 1000


class _RedisLimiter:
    """Shared plumbing: key naming, the clock argument, the breaker, decoding replies.

    Subclasses set ``script_name``, ``key_tag`` and ``_param`` (the algorithm's second
    number: window length in ms, or refill rate per second).
    """

    script_name: str
    key_tag: str
    needs_id = False  # the sliding log needs a unique id per request
    _param: str

    def __init__(
        self,
        client: redis.Redis,
        limit: int,
        *,
        prefix: str,
        now_ms: NowMs | None,
        breaker: CircuitBreaker | None,
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self._limit = limit
        self._prefix = prefix
        self._now_ms = now_ms
        self._breaker = breaker
        self._client = client
        self._script = load_script(client, self.script_name)
        self._multi_script = load_script(client, self.script_name, "multi")

    @property
    def limit(self) -> int:
        return self._limit

    def redis_key(self, key: str) -> str:
        return f"{self._prefix}:{self.key_tag}:{key}"

    def hit(self, key: str, cost: int = 1) -> Decision:
        validate_cost(cost)
        limit, param, cost, request_id = self._key_args(cost)
        args = [limit, param, cost, self._now_arg(), request_id]
        reply = self._call(lambda: self._script(keys=[self.redis_key(key)], args=args))
        return self._decode(reply)

    def reset(self, key: str) -> None:
        self._call(lambda: self._client.delete(self.redis_key(key)))

    def _key_args(self, cost: int) -> tuple[int, str, int, str]:
        request_id = uuid.uuid4().hex if self.needs_id else ""
        return self._limit, self._param, cost, request_id

    def _now_arg(self) -> str:
        return "" if self._now_ms is None else repr(float(self._now_ms()))

    def _call(self, fn: Callable[[], R]) -> R:
        """Call Redis through the breaker. Unreachable, too slow or refusing to serve
        (see ``is_unavailable``) becomes ``LimiterUnavailable``; the service decides
        whether to fail open or closed."""
        breaker = self._breaker
        if breaker is not None and not breaker.allow():
            raise LimiterUnavailable("circuit open: not calling Redis for now")
        try:
            result = fn()
        except BaseException as exc:
            if not is_unavailable(exc):
                # Redis answered (e.g. a script error): it's up. These are real bugs
                # and propagate, but the breaker must still hear back or a half-open
                # trial would never finish.
                if breaker is not None:
                    breaker.record_success()
                raise
            if breaker is not None:
                breaker.record_failure()
            raise LimiterUnavailable(str(exc)) from exc
        if breaker is not None:
            breaker.record_success()
        return result

    def _decode(self, reply: Sequence[Any]) -> Decision:
        allowed, remaining, retry_ms, reset_ms = reply
        reset = _ms_to_s(reset_ms)
        if int(allowed):
            return Decision(True, self._limit, int(remaining), reset)
        return Decision(False, self._limit, int(remaining), reset, retry_after=_ms_to_s(retry_ms))


class RedisTokenBucket(_RedisLimiter):
    script_name = "token_bucket"
    key_tag = "tb"

    def __init__(
        self,
        client: redis.Redis,
        capacity: int,
        refill_rate: float,
        *,
        prefix: str = "rl",
        now_ms: NowMs | None = None,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        if refill_rate <= 0:
            raise ValueError("refill_rate must be > 0 tokens per second")
        super().__init__(client, capacity, prefix=prefix, now_ms=now_ms, breaker=breaker)
        self._param = repr(float(refill_rate))


class _RedisWindowed(_RedisLimiter):
    def __init__(
        self,
        client: redis.Redis,
        limit: int,
        window: float,
        *,
        prefix: str = "rl",
        now_ms: NowMs | None = None,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        if window <= 0:
            raise ValueError("window must be > 0 seconds")
        super().__init__(client, limit, prefix=prefix, now_ms=now_ms, breaker=breaker)
        self._param = repr(float(window * 1000))


class RedisFixedWindow(_RedisWindowed):
    script_name = "fixed_window"
    key_tag = "fw"


class RedisSlidingWindow(_RedisWindowed):
    script_name = "sliding_window"
    key_tag = "sw"
    needs_id = True


class RedisSlidingCounter(_RedisWindowed):
    """Sliding window counter: two counts per key, see ``algorithms/sliding_counter.py``."""

    script_name = "sliding_counter"
    key_tag = "sc"


def hit_many(checks: Sequence[tuple[RateLimiter, str, int]]) -> list[Decision]:
    """Check several (limiter, key, cost) in one Redis round trip, all or nothing.

    Stops at the first check that blocks and returns the decisions up to and including
    it. Nothing is spent from any key unless every check allowed. All limiters must be
    the same algorithm on the same Redis client.

    On Redis Cluster this only works if every key hashes to the same slot, which
    different users' and IPs' keys won't, so keep it off there.
    """
    if not checks:
        return []
    first = checks[0][0]
    if not isinstance(first, _RedisLimiter):
        raise TypeError("hit_many needs Redis limiters")
    limiters: list[_RedisLimiter] = []
    for limiter, _, cost in checks:
        if type(limiter) is not type(first) or limiter._client is not first._client:
            raise TypeError("hit_many needs one algorithm on one Redis client")
        validate_cost(cost)
        limiters.append(limiter)
    keys = [limiter.redis_key(key) for limiter, (_, key, _) in zip(limiters, checks, strict=True)]
    args: list[Any] = [first._now_arg()]
    for limiter, (_, _, cost) in zip(limiters, checks, strict=True):
        args.extend(limiter._key_args(cost))
    try:
        reply = first._call(lambda: first._multi_script(keys=keys, args=args))
    except ClusterCrossSlotError as exc:
        # A sharded database refuses a script whose keys are in different slots.
        raise BatchUnsupported(f"the keys are in different slots: {exc}") from exc
    return [limiters[i]._decode(reply[i * 4 : i * 4 + 4]) for i in range(len(reply) // 4)]


def build_redis_limiter(
    algorithm: Algorithm | str,
    spec: LimitSpec,
    client: redis.Redis,
    *,
    prefix: str = "rl",
    now_ms: NowMs | None = None,
    breaker: CircuitBreaker | None = None,
) -> RateLimiter:
    """The Redis twin of ``ratelimit.limits.build_limiter``. Pass one ``breaker`` to all
    limiters that share a Redis, so they trip together."""
    options: dict[str, Any] = {"prefix": prefix, "now_ms": now_ms, "breaker": breaker}
    match Algorithm(algorithm):
        case Algorithm.FIXED_WINDOW:
            return RedisFixedWindow(client, spec.requests, spec.period, **options)
        case Algorithm.SLIDING_WINDOW:
            return RedisSlidingWindow(client, spec.requests, spec.period, **options)
        case Algorithm.SLIDING_COUNTER:
            return RedisSlidingCounter(client, spec.requests, spec.period, **options)
        case Algorithm.TOKEN_BUCKET:
            return RedisTokenBucket(client, spec.requests, spec.rate, **options)
        case Algorithm.COUNTER:
            raise ValueError("the naive counter is a teaching baseline; it has no Redis version")


def connect(
    url: str,
    timeout: float = 0.25,
    connect_timeout: float = 1.0,
    max_connections: int = 10,
) -> redis.Redis:
    """A client tuned for a limiter on the request path: fail fast, never hang.

    A rate limiter must not become the slowest part of a request. Short timeouts plus
    fail-open in the service mean a Redis outage degrades to "no limiting", not to
    "every request hangs". Connecting gets a bit longer than each command because a
    new TLS connection (rediss://) needs a handshake first.

    The pool is capped, because every server instance opens its own and hosted Redis
    plans cap connections (30 on the free Redis Cloud plan). When all of them are busy
    a request waits up to ``timeout`` for one to free up instead of failing straight
    away; past that it counts as Redis being unavailable.
    """
    pool = redis.BlockingConnectionPool.from_url(
        url,
        max_connections=max_connections,
        timeout=timeout,
        socket_timeout=timeout,
        socket_connect_timeout=connect_timeout,
        health_check_interval=30,
        # No retries, on purpose and spelled out: a retry multiplies the timeout on the
        # request path, and the circuit breaker already handles "Redis is down". Some
        # redis-py versions default to retrying, so this must not be left implicit.
        retry=Retry(NoBackoff(), 0),
    )
    return redis.Redis.from_pool(pool)  # from_pool: close() also closes the pool
