"""Tiny in-process metrics: labelled counters and one latency histogram.

Not a replacement for a real metrics library. It's here so the service can answer
"how many requests did each policy block?" and "how long do limit checks take?"
without a new dependency, and it renders the Prometheus text format so a real
scraper can read it.

Counts are per process. On a platform that runs many short-lived instances (like
Vercel) each instance has its own numbers; you'd push them to a metrics backend
instead of scraping.
"""

from __future__ import annotations

import bisect
import threading
from collections import Counter
from collections.abc import Callable

# Upper bounds in milliseconds. A limit check is a few ms with Redis close by;
# anything past 250 ms means the store is timing out.
LATENCY_BUCKETS_MS = (0.5, 1, 2.5, 5, 10, 25, 50, 100, 250, 500, 1000)

Labels = tuple[tuple[str, str], ...]

# The "# HELP" line for each metric, so someone looking at a dashboard (or the raw
# /api/metrics page) can tell what a number means without reading this code.
HELP = {
    "ratelimit_decisions_total": "Limit checks, by policy and result (allowed or blocked).",
    "ratelimit_fallback_total": "Checks decided by the local fallback while the store was down.",
    "ratelimit_fail_open_total": "Requests let through unchecked while the store was down.",
    "ratelimit_store_down_refused_total": "Requests refused with a 503 while the store was down.",
    "ratelimit_breaker_open": "1 while the circuit breaker is open or half-open, else 0.",
    "ratelimit_breaker_opens_total": "Times the circuit breaker has opened.",
    "ratelimit_memory_keys": "Keys held by in-memory limiters (on Redis: the fallbacks).",
    "ratelimit_memory_evictions_total": "Active keys dropped to stay under MEMORY_MAX_KEYS.",
    "ratelimit_check_duration_ms": "How long limit checks took, in milliseconds.",
    "ratelimit_batching": "1 while both limits are checked in one Redis call, else 0.",
    "ratelimit_build_info": "Always 1; the labels say which version and commit is running.",
}


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: Counter[tuple[str, Labels]] = Counter()
        self._buckets = [0] * (len(LATENCY_BUCKETS_MS) + 1)  # last one is +Inf
        self._latency_sum_ms = 0.0
        self._gauges: dict[str, Callable[[], float]] = {}
        self._read_counters: dict[str, Callable[[], float]] = {}
        self._info: dict[str, Labels] = {}

    def inc(self, name: str, amount: int = 1, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._counters[key] += amount

    def gauge(self, name: str, read: Callable[[], float]) -> None:
        """A value read fresh at render time, e.g. whether the breaker is open."""
        with self._lock:
            self._gauges[name] = read

    def info(self, name: str, **labels: str) -> None:
        """A constant 1 whose labels carry facts, like the running version. The usual
        Prometheus way to put "which build is this" on the same graphs as the rest."""
        with self._lock:
            self._info[name] = tuple(sorted(labels.items()))

    def counter(self, name: str, read: Callable[[], float]) -> None:
        """A counter kept somewhere else (e.g. how often the breaker opened), read at
        render time. Like a gauge, but it only goes up, so Prometheus can rate() it."""
        with self._lock:
            self._read_counters[name] = read

    def observe_latency(self, ms: float) -> None:
        index = bisect.bisect_left(LATENCY_BUCKETS_MS, ms)
        with self._lock:
            self._buckets[index] += 1
            self._latency_sum_ms += ms

    def value(self, name: str, **labels: str) -> int:
        with self._lock:
            return self._counters[(name, tuple(sorted(labels.items())))]

    def render(self) -> str:
        """Prometheus text exposition format."""
        with self._lock:
            counters = sorted(self._counters.items())
            buckets = list(self._buckets)
            total_ms = self._latency_sum_ms
            gauges = sorted(self._gauges.items())
            read_counters = sorted(self._read_counters.items())
            info = sorted(self._info.items())
        lines: list[str] = []
        for name, labels in info:
            lines.extend(_header(name, "gauge"))
            lines.append(f"{name}{_labels(labels)} 1")
        for name, read in gauges:
            lines.extend(_header(name, "gauge"))
            lines.append(f"{name} {read():g}")
        for name, read in read_counters:
            lines.extend(_header(name, "counter"))
            lines.append(f"{name} {read():g}")
        seen: set[str] = set()
        for (name, labels), count in counters:
            if name not in seen:
                lines.extend(_header(name, "counter"))
                seen.add(name)
            lines.append(f"{name}{_labels(labels)} {count}")
        name = "ratelimit_check_duration_ms"
        lines.extend(_header(name, "histogram"))
        cumulative = 0
        for bound, count in zip([*LATENCY_BUCKETS_MS, "+Inf"], buckets, strict=True):
            cumulative += count
            lines.append(f'{name}_bucket{{le="{bound}"}} {cumulative}')
        lines.append(f"{name}_sum {total_ms:.3f}")
        lines.append(f"{name}_count {cumulative}")
        return "\n".join(lines) + "\n"


def _header(name: str, kind: str) -> list[str]:
    help_line = [f"# HELP {name} {HELP[name]}"] if name in HELP else []
    return [*help_line, f"# TYPE {name} {kind}"]


def _labels(labels: Labels) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{_escape(v)}"' for k, v in labels)
    return "{" + inner + "}"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
