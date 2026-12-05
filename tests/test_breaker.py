import threading

import pytest

from ratelimit import FakeClock
from ratelimit.breaker import BreakerState, CircuitBreaker


def make(threshold: int = 3, cooldown: float = 5.0) -> tuple[CircuitBreaker, FakeClock]:
    clock = FakeClock()
    return CircuitBreaker(threshold, cooldown, clock), clock


def test_stays_closed_below_the_threshold() -> None:
    breaker, _ = make(threshold=3)
    for _ in range(2):
        assert breaker.allow()
        breaker.record_failure()
    assert breaker.state is BreakerState.CLOSED and breaker.allow()


def test_a_success_resets_the_failure_count() -> None:
    breaker, _ = make(threshold=3)
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state is BreakerState.CLOSED


def test_opens_after_threshold_failures_in_a_row() -> None:
    breaker, clock = make(threshold=3, cooldown=5)
    for _ in range(3):
        breaker.record_failure()
    assert breaker.state is BreakerState.OPEN
    assert not breaker.allow()
    clock.advance(4.9)
    assert not breaker.allow()


def test_half_open_lets_exactly_one_trial_through() -> None:
    breaker, clock = make(threshold=1, cooldown=5)
    breaker.record_failure()
    clock.advance(5)
    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.allow()
    assert not breaker.allow()  # the trial is still running


def test_successful_trial_closes_it() -> None:
    breaker, clock = make(threshold=1, cooldown=5)
    breaker.record_failure()
    clock.advance(5)
    assert breaker.allow()
    breaker.record_success()
    assert breaker.state is BreakerState.CLOSED
    assert breaker.allow() and breaker.allow()


def test_failed_trial_opens_it_for_another_cooldown() -> None:
    breaker, clock = make(threshold=3, cooldown=5)
    for _ in range(3):
        breaker.record_failure()
    clock.advance(5)
    assert breaker.allow()
    breaker.record_failure()  # one failure is enough while half-open
    assert breaker.state is BreakerState.OPEN
    clock.advance(4.9)
    assert not breaker.allow()
    clock.advance(0.1)
    assert breaker.allow()


def test_only_one_thread_gets_the_trial() -> None:
    breaker, clock = make(threshold=1, cooldown=5)
    breaker.record_failure()
    clock.advance(5)
    barrier = threading.Barrier(16)
    allowed: list[bool] = []

    def worker() -> None:
        barrier.wait()
        allowed.append(breaker.allow())

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert allowed.count(True) == 1


@pytest.mark.parametrize(
    ("threshold", "cooldown", "message"),
    [(0, 1.0, "threshold must be >= 1"), (1, 0.0, "cooldown must be > 0")],
)
def test_rejects_bad_config(threshold: int, cooldown: float, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        CircuitBreaker(threshold, cooldown)


def test_retry_after_counts_down_the_cooldown() -> None:
    breaker, clock = make(threshold=1, cooldown=5)
    assert breaker.retry_after() == 0
    breaker.record_failure()
    assert breaker.retry_after() == 5
    clock.advance(3.5)
    assert breaker.retry_after() == 1.5
    clock.advance(1.5)
    assert breaker.retry_after() == 0  # half-open: a trial may go now


def test_late_failures_from_calls_already_in_flight_do_not_extend_the_cooldown() -> None:
    breaker, clock = make(threshold=2, cooldown=5)
    breaker.record_failure()
    breaker.record_failure()  # opens at t=0
    clock.advance(4)
    breaker.record_failure()  # a call that started before it opened, timing out now
    clock.advance(1)
    assert breaker.state is BreakerState.HALF_OPEN  # cooldown still counted from t=0


def test_counts_how_often_it_opened() -> None:
    breaker, clock = make(threshold=2, cooldown=5)
    breaker.record_failure()
    assert breaker.opens == 0
    breaker.record_failure()
    breaker.record_failure()  # already open: not another opening
    assert breaker.opens == 1
    clock.advance(5)
    assert breaker.allow()
    breaker.record_failure()  # the trial failed: open again
    assert breaker.opens == 2
