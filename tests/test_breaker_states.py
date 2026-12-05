"""The circuit breaker driven by random sequences of calls, results and time passing.

The unit tests in test_breaker.py check the paths I thought of. This throws every
order of allow / success / failure / time at it, including results that arrive late
(a call that started before the breaker opened) and checks the rules still hold.
"""

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from ratelimit import FakeClock
from ratelimit.breaker import BreakerState, CircuitBreaker


class BreakerMachine(RuleBasedStateMachine):
    @initialize(threshold=st.integers(1, 4), cooldown=st.sampled_from([0.5, 1.0, 5.0]))
    def start(self, threshold: int, cooldown: float) -> None:
        self.clock = FakeClock()
        self.threshold = threshold
        self.cooldown = cooldown
        self.breaker = CircuitBreaker(threshold, cooldown, self.clock)
        self.failures_in_a_row = 0
        self.ever_opened = False
        self.trials_given = 0  # True answers from allow() while half-open, unreported
        self.cooldown_started = 0.0

    @rule()
    def allow(self) -> None:
        before = self.breaker.state
        allowed = self.breaker.allow()
        if before is BreakerState.CLOSED:
            assert allowed
        elif before is BreakerState.OPEN:
            assert not allowed  # never call Redis during the cooldown
        elif allowed:
            self.trials_given += 1
            assert self.trials_given == 1  # exactly one trial at a time

    @rule()
    def success(self) -> None:
        self.breaker.record_success()
        self.failures_in_a_row = 0
        self.trials_given = 0
        assert self.breaker.state is BreakerState.CLOSED

    @rule()
    def failure(self) -> None:
        was_closed = self.breaker.state is BreakerState.CLOSED
        trial_failed = self.trials_given > 0
        self.breaker.record_failure()
        self.failures_in_a_row += 1
        self.trials_given = 0
        if was_closed and self.failures_in_a_row >= self.threshold:
            assert self.breaker.state is BreakerState.OPEN
        if trial_failed or (was_closed and self.breaker.state is BreakerState.OPEN):
            self.cooldown_started = self.clock.now()
        if self.breaker.state is not BreakerState.CLOSED:
            self.ever_opened = True

    @rule(seconds=st.sampled_from([0.1, 0.5, 1.0, 5.0]))
    def wait(self, seconds: float) -> None:
        self.clock.advance(seconds)

    @invariant()
    def closed_until_enough_failures_in_a_row(self) -> None:
        if not self.ever_opened:
            assert (self.breaker.state is BreakerState.CLOSED) == (
                self.failures_in_a_row < self.threshold
            )

    @invariant()
    def open_for_one_cooldown_at_most(self) -> None:
        # Only opening and a failed trial start a cooldown; late results don't.
        if self.breaker.state is BreakerState.OPEN:
            assert self.clock.now() - self.cooldown_started < self.cooldown

    @invariant()
    def retry_after_matches_the_state(self) -> None:
        wait = self.breaker.retry_after()
        if self.breaker.state is BreakerState.OPEN:
            assert 0 < wait <= self.cooldown
        else:
            assert wait == 0


BreakerMachine.TestCase.settings = settings(max_examples=200, stateful_step_count=40)
TestBreakerStates = BreakerMachine.TestCase
