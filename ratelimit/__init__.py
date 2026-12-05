"""Rate limiting, from a naive counter to atomic Redis scripts.

Use it on its own, no web framework needed:

    from ratelimit import TokenBucket

    limiter = TokenBucket(capacity=10, refill_rate=1.0)  # bursts of 10, then 1/s
    decision = limiter.hit("user:alice")
    if not decision.allowed:
        print(f"slow down, retry in {decision.retry_after:.1f}s")

Redis-backed limiters (shared across servers) are in ``ratelimit.redis_limiters``.
"""

from ratelimit.algorithms.counter import NaiveCounter
from ratelimit.algorithms.fixed_window import FixedWindow
from ratelimit.algorithms.sliding_counter import SlidingWindowCounter
from ratelimit.algorithms.sliding_window import SlidingWindowLog
from ratelimit.algorithms.token_bucket import TokenBucket
from ratelimit.clock import Clock, FakeClock, MonotonicClock
from ratelimit.decision import Decision, LimiterUnavailable, RateLimiter
from ratelimit.limits import Algorithm, LimitSpec, build_limiter, parse_limit
from ratelimit.service import Identity, Policy, RateLimitService, Scope, Verdict

__version__ = "0.3.0"

__all__ = [
    "Algorithm",
    "Clock",
    "Decision",
    "FakeClock",
    "FixedWindow",
    "Identity",
    "LimitSpec",
    "LimiterUnavailable",
    "MonotonicClock",
    "NaiveCounter",
    "Policy",
    "RateLimitService",
    "RateLimiter",
    "Scope",
    "SlidingWindowCounter",
    "SlidingWindowLog",
    "TokenBucket",
    "Verdict",
    "build_limiter",
    "parse_limit",
]
