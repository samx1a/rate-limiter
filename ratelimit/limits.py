"""Turn config strings like ``"10/10s"`` into limiters.

Limits are written as ``<requests>/<period>``: ``10/s``, ``100/1m``, ``5/30s``,
``1000/1h``, ``20000/1d``. Units can be spelled out too: ``100/5 minutes``.
Keeping limits in config (not code) lets operators tune them per environment
without a deploy.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from ratelimit.algorithms.counter import NaiveCounter
from ratelimit.algorithms.fixed_window import FixedWindow
from ratelimit.algorithms.sliding_counter import SlidingWindowCounter
from ratelimit.algorithms.sliding_window import SlidingWindowLog
from ratelimit.algorithms.token_bucket import TokenBucket
from ratelimit.clock import Clock
from ratelimit.decision import RateLimiter

_UNIT_NAMES = {
    1: ("s", "sec", "secs", "second", "seconds"),
    60: ("m", "min", "mins", "minute", "minutes"),
    3600: ("h", "hr", "hrs", "hour", "hours"),
    86400: ("d", "day", "days"),
}
_UNITS = {name: seconds for seconds, names in _UNIT_NAMES.items() for name in names}
_PATTERN = re.compile(r"^\s*(\d+)\s*/\s*(\d+(?:\.\d+)?)?\s*([a-z]+)\s*$")


class Algorithm(StrEnum):
    COUNTER = "counter"
    FIXED_WINDOW = "fixed_window"
    SLIDING_WINDOW = "sliding_window"
    SLIDING_COUNTER = "sliding_counter"
    TOKEN_BUCKET = "token_bucket"  # noqa: S105 - an algorithm name, not a password


@dataclass(frozen=True, slots=True)
class LimitSpec:
    """``requests`` per ``period`` seconds."""

    requests: int
    period: float

    def __post_init__(self) -> None:
        if self.requests < 1:
            raise ValueError("a limit must allow at least 1 request")
        if self.period <= 0:
            raise ValueError("a limit period must be > 0 seconds")

    @property
    def rate(self) -> float:
        """Long-run requests per second."""
        return self.requests / self.period

    def __str__(self) -> str:
        """Written the way you'd configure it, in the largest whole unit: ``60/1m``,
        ``10/10s``, ``1000/1d``. ``parse_limit`` reads it back to the same spec."""
        for unit, seconds in (("d", 86400), ("h", 3600), ("m", 60)):
            amount = self.period / seconds
            if amount >= 1 and amount.is_integer():
                return f"{self.requests}/{int(amount)}{unit}"
        # 17 significant digits: a float written this way reads back exactly. (The
        # old "{:g}" kept 6, so 1234567s came out as "1.23457e+06s".)
        return f"{self.requests}/{self.period:.17g}s"


def parse_limit(text: str) -> LimitSpec:
    match = _PATTERN.match(text.lower())
    if not match:
        raise ValueError(f"bad limit {text!r}; expected e.g. '10/s', '100/1m', '5/30s'")
    requests, amount, unit = match.groups()
    if unit not in _UNITS:
        raise ValueError(f"bad unit {unit!r} in {text!r}; use s, m, h or d")
    return LimitSpec(int(requests), float(amount or 1) * _UNITS[unit])


def build_limiter(
    algorithm: Algorithm | str,
    spec: LimitSpec,
    clock: Clock | None = None,
    *,
    max_keys: int | None = None,
) -> RateLimiter:
    """Build an in-memory limiter. For token bucket, ``requests`` is the burst size and
    the bucket refills at ``requests / period`` per second. ``max_keys`` caps memory
    (least recently used keys are dropped past it); the counter ignores it, since
    forgetting a key would hand out a fresh quota that never resets."""
    match Algorithm(algorithm):
        case Algorithm.COUNTER:
            return NaiveCounter(spec.requests)
        case Algorithm.FIXED_WINDOW:
            return FixedWindow(spec.requests, spec.period, clock, max_keys=max_keys)
        case Algorithm.SLIDING_WINDOW:
            return SlidingWindowLog(spec.requests, spec.period, clock, max_keys=max_keys)
        case Algorithm.SLIDING_COUNTER:
            return SlidingWindowCounter(spec.requests, spec.period, clock, max_keys=max_keys)
        case Algorithm.TOKEN_BUCKET:
            return TokenBucket(spec.requests, spec.rate, clock, max_keys=max_keys)
