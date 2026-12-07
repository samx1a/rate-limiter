"""What every in-memory limiter shares: one lock, one dict of per-key state.

Subclasses only write ``_hit``, the read-decide-write for one key. The base class
holds the lock around it, so no subclass can forget to (or take it twice).
"""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from typing import Generic, TypeVar

from ratelimit.clock import Clock, MonotonicClock
from ratelimit.decision import Decision, validate_cost

S = TypeVar("S")

# Don't bother sweeping tiny maps.
MIN_SWEEP_SIZE = 1024


class InMemoryLimiter(ABC, Generic[S]):
    def __init__(
        self, limit: int, clock: Clock | None = None, *, max_keys: int | None = None
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        if max_keys is not None and max_keys < 1:
            raise ValueError("max_keys must be >= 1")
        self._limit = limit
        self._clock = clock or MonotonicClock()
        # Insertion order doubles as recency order when max_keys is set (see hit()).
        self._state: dict[str, S] = {}
        self._max_keys = max_keys
        self.evictions = 0  # keys dropped to stay under max_keys while still active
        # One lock guards the whole read-decide-write in hit(). The clock is read
        # inside the lock, so state is always updated in time order.
        self._lock = threading.Lock()
        self._sweep_at = MIN_SWEEP_SIZE

    @property
    def limit(self) -> int:
        return self._limit

    def hit(self, key: str, cost: int = 1) -> Decision:
        validate_cost(cost)
        with self._lock:
            decision = self._hit(key, cost)
            if len(self._state) >= self._sweep_at:
                self._auto_sweep()
            if self._max_keys is not None:
                self._enforce_cap(key, self._max_keys)
            return decision

    def _enforce_cap(self, key: str, max_keys: int) -> None:
        """Hard memory cap. The sweep only drops idle keys, so a flood of distinct
        clients that all stay active (easy with IPv6) would still grow the map without
        bound. Past max_keys, drop the least recently used keys.

        Dropping an active key forgets its count, so that client briefly gets a fresh
        limit. That's the trade: a bounded process that's slightly lenient under a
        flood beats one that runs out of memory. Each new client in such a flood gets a
        fresh limit anyway, so the stale ones are the least useful to keep.
        """
        state = self._state.pop(key, None)  # move to the end: most recently used
        if state is not None:
            self._state[key] = state
        while len(self._state) > max_keys:
            del self._state[next(iter(self._state))]
            self.evictions += 1

    def reset(self, key: str) -> None:
        """Forget ``key``: its next request sees the full limit."""
        with self._lock:
            self._state.pop(key, None)

    def clear(self) -> None:
        """Forget every key."""
        with self._lock:
            self._state.clear()
            self._sweep_at = MIN_SWEEP_SIZE

    def sweep(self) -> int:
        """Drop every key whose state is the same as a missing key (bucket full again,
        window over, log empty) and return how many were dropped.

        Without this, an in-memory limiter remembers every key it has ever seen: one
        request from each of a million IPs is a million entries that never go away.
        """
        with self._lock:
            return self._sweep()

    def _sweep(self) -> int:
        now = self._clock.now()
        idle = [key for key, state in self._state.items() if self._is_idle(state, now)]
        for key in idle:
            del self._state[key]
        return len(idle)

    def _auto_sweep(self) -> None:
        """Sweep when the map has doubled since the last sweep.

        Same trick as a growable array: a sweep costs O(keys), but it only runs after
        the map has grown by as many keys as it holds, so the cost per hit averages
        out to O(1). No background thread needed. If most keys are active the sweep
        frees little and the next one waits for the map to double again, so a busy
        limiter is never swept on every hit.
        """
        self._sweep()
        self._sweep_at = max(MIN_SWEEP_SIZE, 2 * len(self._state))

    def __len__(self) -> int:
        """Keys currently held in memory."""
        return len(self._state)

    def _is_idle(self, state: S, now: float) -> bool:
        """True if forgetting this state would not change any future decision."""
        return False

    @abstractmethod
    def _hit(self, key: str, cost: int) -> Decision:
        """Decide and record one request. Called with the lock held."""


class WindowedLimiter(InMemoryLimiter[S]):
    """A limiter defined by ``limit`` per ``window`` seconds."""

    def __init__(
        self,
        limit: int,
        window: float,
        clock: Clock | None = None,
        *,
        max_keys: int | None = None,
    ) -> None:
        super().__init__(limit, clock, max_keys=max_keys)
        if window <= 0:
            raise ValueError("window must be > 0 seconds")
        self._window = window
