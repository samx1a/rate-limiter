import re
from pathlib import Path

from ratelimit import FakeClock
from ratelimit.algorithms.token_bucket import TokenBucket
from ratelimit.metrics import HELP, Metrics
from ratelimit.service import Identity, Policy, RateLimitService, Scope
from tests.test_service import BrokenLimiter


def test_counters_and_render() -> None:
    m = Metrics()
    m.inc("hits_total", policy="ip", result="allowed")
    m.inc("hits_total", result="allowed", policy="ip")  # label order doesn't matter
    m.inc("hits_total", policy='we"ird')
    assert m.value("hits_total", policy="ip", result="allowed") == 2
    text = m.render()
    assert "# TYPE hits_total counter" in text
    assert 'hits_total{policy="ip",result="allowed"} 2' in text
    assert 'hits_total{policy="we\\"ird"} 1' in text


def test_latency_histogram_is_cumulative() -> None:
    m = Metrics()
    for ms in (0.2, 3, 3, 700, 5000):
        m.observe_latency(ms)
    text = m.render()
    assert 'ratelimit_check_duration_ms_bucket{le="0.5"} 1' in text
    assert 'ratelimit_check_duration_ms_bucket{le="5"} 3' in text
    assert 'ratelimit_check_duration_ms_bucket{le="1000"} 4' in text
    assert 'ratelimit_check_duration_ms_bucket{le="+Inf"} 5' in text
    assert "ratelimit_check_duration_ms_count 5" in text
    assert "ratelimit_check_duration_ms_sum 5706.200" in text


def test_service_counts_decisions_per_policy() -> None:
    clock = FakeClock()
    svc = RateLimitService(
        [
            Policy("ip", Scope.IP, TokenBucket(10, 1.0, clock), period=10),
            Policy("user", Scope.USER, TokenBucket(2, 1.0, clock), period=2),
        ]
    )
    for _ in range(3):
        svc.check(Identity(ip="1.2.3.4", user="alice"))
    m = svc.metrics
    assert m.value("ratelimit_decisions_total", policy="ip", result="allowed") == 3
    assert m.value("ratelimit_decisions_total", policy="user", result="allowed") == 2
    assert m.value("ratelimit_decisions_total", policy="user", result="blocked") == 1


def test_service_counts_outage_handling() -> None:
    fallback = TokenBucket(5, 1.0, FakeClock())
    svc = RateLimitService(
        [
            Policy("ip", Scope.IP, BrokenLimiter(), period=1, fallback=fallback),
            Policy("user", Scope.USER, BrokenLimiter(), period=1),
        ]
    )
    svc.check(Identity(ip="1.2.3.4", user="alice"))
    assert svc.metrics.value("ratelimit_fallback_total", policy="ip") == 1
    assert svc.metrics.value("ratelimit_fail_open_total", policy="user") == 1


def test_gauges_are_read_at_render_time() -> None:
    m = Metrics()
    value = [0.0]
    m.gauge("thing_open", lambda: value[0])
    assert "thing_open 0" in m.render()
    value[0] = 1
    assert "# TYPE thing_open gauge\nthing_open 1" in m.render()


def test_every_metric_the_app_exports_has_help() -> None:
    """Every metric name used anywhere in the code has a HELP line, including the
    outage ones that only show up during an outage."""
    root = Path(__file__).parent.parent
    source = "\n".join(
        p.read_text() for p in [*root.glob("ratelimit/*.py"), *root.glob("webapp/*.py")]
    )
    used = set(re.findall(r'"(ratelimit_[a-z_]+)"', source))
    assert used, "found no metric names; did the pattern break?"
    assert used <= set(HELP), f"no HELP for {sorted(used - set(HELP))}"


def test_help_comes_right_before_type() -> None:
    m = Metrics()
    m.inc("ratelimit_decisions_total", policy="ip", result="allowed")
    lines = m.render().splitlines()
    i = lines.index("# TYPE ratelimit_decisions_total counter")
    assert lines[i - 1].startswith("# HELP ratelimit_decisions_total Limit checks")


def test_info_metrics_carry_their_facts_in_labels() -> None:
    m = Metrics()
    m.info("ratelimit_build_info", version="0.3.0", commit="abc")
    assert 'ratelimit_build_info{commit="abc",version="0.3.0"} 1' in m.render()
