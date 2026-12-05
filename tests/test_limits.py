import pytest
from hypothesis import given
from hypothesis import strategies as st

from ratelimit import FakeClock
from ratelimit.algorithms.counter import NaiveCounter
from ratelimit.algorithms.fixed_window import FixedWindow
from ratelimit.algorithms.sliding_counter import SlidingWindowCounter
from ratelimit.algorithms.sliding_window import SlidingWindowLog
from ratelimit.algorithms.token_bucket import TokenBucket
from ratelimit.limits import Algorithm, LimitSpec, build_limiter, parse_limit


@pytest.mark.parametrize(
    ("text", "requests", "period"),
    [
        ("10/s", 10, 1),
        ("10/10s", 10, 10),
        ("100/1m", 100, 60),
        ("100 / 2 min", 100, 120),
        ("5/1.5h", 5, 5400),
        ("1000/1d", 1000, 86400),
        ("3/SEC", 3, 1),
        ("100/5 minutes", 100, 300),
        ("1/second", 1, 1),
        ("20/2 hours", 20, 7200),
        ("500/days", 500, 86400),
    ],
)
def test_parse_limit(text: str, requests: int, period: float) -> None:
    assert parse_limit(text) == LimitSpec(requests, period)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "bad limit"),
        ("10", "bad limit"),
        ("10/", "bad limit"),
        ("10/10", "bad limit"),  # no unit
        ("-1/s", "bad limit"),
        ("a/s", "bad limit"),
        ("10/5y", "bad unit 'y'"),
        ("0/s", "at least 1 request"),
        ("10/0s", "period must be > 0"),
    ],
)
def test_parse_limit_rejects_bad_input(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_limit(text)


def test_spec_rate() -> None:
    assert parse_limit("30/1m").rate == 0.5


@pytest.mark.parametrize(
    ("spec", "text"),
    [
        (LimitSpec(30, 60), "30/1m"),
        (LimitSpec(10, 10), "10/10s"),
        (LimitSpec(5, 90), "5/90s"),  # not a whole number of minutes
        (LimitSpec(5, 5400), "5/90m"),
        (LimitSpec(1000, 86400), "1000/1d"),
        (LimitSpec(3, 0.5), "3/0.5s"),
        (LimitSpec(7, 1234567), "7/1234567s"),
    ],
)
def test_spec_str_is_how_you_would_write_it(spec: LimitSpec, text: str) -> None:
    assert str(spec) == text


@given(
    requests=st.integers(1, 10**9),
    period=st.one_of(
        st.integers(1, 10**8).map(float),
        st.floats(0.001, 10**6, allow_nan=False, allow_infinity=False),
    ),
)
def test_spec_str_reads_back_to_the_same_spec(requests: int, period: float) -> None:
    spec = LimitSpec(requests, period)
    assert parse_limit(str(spec)) == spec


@pytest.mark.parametrize(
    ("algorithm", "cls"),
    [
        ("counter", NaiveCounter),
        ("fixed_window", FixedWindow),
        ("sliding_window", SlidingWindowLog),
        ("sliding_counter", SlidingWindowCounter),
        (Algorithm.TOKEN_BUCKET, TokenBucket),
    ],
)
def test_build_limiter(algorithm: str, cls: type) -> None:
    limiter = build_limiter(algorithm, LimitSpec(5, 10), FakeClock())
    assert isinstance(limiter, cls)
    assert limiter.limit == 5


def test_token_bucket_refills_at_requests_per_period() -> None:
    clock = FakeClock()
    bucket = build_limiter("token_bucket", parse_limit("10/10s"), clock)
    for _ in range(10):
        bucket.hit("k")
    clock.advance(1)  # 1 token per second
    assert bucket.hit("k").allowed
    assert not bucket.hit("k").allowed


def test_unknown_algorithm() -> None:
    with pytest.raises(ValueError, match="'leaky' is not a valid Algorithm"):
        build_limiter("leaky", LimitSpec(1, 1))
