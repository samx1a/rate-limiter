import ipaddress

import pytest

from ratelimit.limits import Algorithm, LimitSpec
from webapp.settings import Backend, ConfigError, Settings


def test_every_variable_is_read() -> None:
    s = Settings.from_env(
        {
            "RATE_LIMIT_BACKEND": "Redis",
            "REDIS_URL": "redis://x:1/0",
            "RATE_LIMIT_PREFIX": "app",
            "REDIS_TIMEOUT_MS": "500",
            "REDIS_BATCH": "off",
            "REDIS_MAX_CONNECTIONS": "4",
            "BREAKER_THRESHOLD": "5",
            "BREAKER_COOLDOWN_MS": "2000",
            "RATE_LIMIT_ALGORITHM": "fixed_window",
            "IP_ALGORITHM": "token_bucket",
            "USER_ALGORITHM": "sliding_counter",
            "IP_LIMIT": "100/1m",
            "USER_LIMIT": "5/s",
            "TRUSTED_IP_HEADER": "x-real-ip",
            "TRUSTED_PROXY_HOPS": "2",
            "LOCAL_FALLBACK": "false",
            "FAIL_OPEN": "no",
        }
    )
    assert s == Settings(
        backend=Backend.REDIS,
        redis_url="redis://x:1/0",
        key_prefix="app",
        redis_timeout=0.5,
        redis_batch=False,
        redis_max_connections=4,
        breaker_threshold=5,
        breaker_cooldown=2.0,
        algorithm=Algorithm.FIXED_WINDOW,
        ip_algorithm=Algorithm.TOKEN_BUCKET,
        user_algorithm=Algorithm.SLIDING_COUNTER,
        ip_limit=LimitSpec(100, 60),
        user_limit=LimitSpec(5, 1),
        trusted_ip_header="x-real-ip",
        trusted_proxy_hops=2,
        local_fallback=False,
        fail_open=False,
    )


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("REDIS_TIMEOUT_MS", "0.5", "whole number of milliseconds"),
        ("REDIS_TIMEOUT_MS", "0", "must be > 0"),
        ("RATE_LIMIT_ALGORITHM", "leaky", "expected one of: counter, fixed_window"),
        ("RATE_LIMIT_BACKEND", "memcached", "expected one of: memory, redis"),
        ("IP_LIMIT", "lots", "bad limit"),
        ("USER_LIMIT", "0/s", "at least 1 request"),
        ("FAIL_OPEN", "maybe", "expected true or false"),
        ("BREAKER_THRESHOLD", "0", "must be >= 1"),
        ("BREAKER_THRESHOLD", "three", "expected a whole number"),
        ("BREAKER_COOLDOWN_MS", "-5", "must be > 0"),
        ("TRUSTED_IP_HEADER", "X-Real-IP:", "expected a header name"),
        ("TRUSTED_IP_HEADER", "x real ip", "expected a header name"),
    ],
)
def test_bad_values_name_the_variable(name: str, value: str, message: str) -> None:
    with pytest.raises(ConfigError) as info:
        Settings.from_env({name: value})
    assert str(info.value).startswith(f"{name}={value!r}: ")
    assert message in str(info.value)


def test_cross_field_problems_are_config_errors_too() -> None:
    with pytest.raises(ConfigError, match="needs REDIS_URL"):
        Settings.from_env({"RATE_LIMIT_BACKEND": "redis"})


def test_defaults_and_partial_env() -> None:
    s = Settings.from_env(
        {
            "RATE_LIMIT_ALGORITHM": "sliding_window",
            "IP_LIMIT": "100/1m",
            "USER_LIMIT": "5/10s",
            "TRUSTED_IP_HEADER": "x-real-ip",
            "FAIL_OPEN": "false",
        }
    )
    assert str(s.algorithm) == "sliding_window"
    assert s.ip_limit == LimitSpec(100, 60) and s.user_limit == LimitSpec(5, 10)
    assert s.trusted_ip_header == "x-real-ip" and s.fail_open is False
    assert Settings.from_env({}) == Settings()


def test_settings_pick_redis_when_a_url_is_set() -> None:
    s = Settings.from_env({"REDIS_URL": "redis://example:6379/0"})
    assert str(s.backend) == "redis"
    assert str(Settings.from_env({}).backend) == "memory"


def test_redis_backend_needs_a_url_and_a_redis_algorithm() -> None:
    with pytest.raises(ValueError, match="needs REDIS_URL"):
        Settings(backend=Backend.REDIS)
    with pytest.raises(ValueError, match="no Redis version"):
        Settings.from_env({"REDIS_URL": "redis://x:1/0", "RATE_LIMIT_ALGORITHM": "counter"})


def test_ip_allowlist() -> None:
    s = Settings.from_env({"IP_ALLOWLIST": "10.0.0.0/8, 192.0.2.7 ,2001:db8::/32,"})
    assert s.ip_allowlist == (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("192.0.2.7/32"),
        ipaddress.ip_network("2001:db8::/32"),
    )
    with pytest.raises(ConfigError, match=r"IP_ALLOWLIST='10\.0\.0\.1/8': expected IPs or CIDR"):
        Settings.from_env({"IP_ALLOWLIST": "10.0.0.1/8"})  # host bits set: likely a typo


def test_counter_is_rejected_on_redis_for_any_limit() -> None:
    with pytest.raises(ConfigError, match="no Redis version"):
        Settings.from_env({"REDIS_URL": "redis://x:1/0", "USER_ALGORITHM": "counter"})


def test_the_redis_password_never_shows_up_in_repr() -> None:
    s = Settings.from_env({"REDIS_URL": "rediss://default:hunter2@redis.example.com:12345/0"})
    assert "hunter2" not in repr(s)
    assert s.redis_url_redacted == "rediss://default:***@redis.example.com:12345/0"
    assert Settings.from_env({"REDIS_URL": "redis://localhost:6379/0"}).redis_url_redacted == (
        "redis://localhost:6379/0"
    )


def test_cors_origins() -> None:
    s = Settings.from_env({"CORS_ORIGINS": "https://a.example.com/, http://localhost:3000"})
    assert s.cors_origins == ("https://a.example.com", "http://localhost:3000")
    with pytest.raises(ConfigError, match="isn't an origin"):
        Settings.from_env({"CORS_ORIGINS": "https://a.example.com/app"})


def test_trusted_ip_header_is_trimmed_and_lowercased() -> None:
    assert Settings.from_env({"TRUSTED_IP_HEADER": " X-Real-IP "}).trusted_ip_header == "x-real-ip"
    assert Settings.from_env({"TRUSTED_IP_HEADER": ""}).trusted_ip_header is None


def test_batching_needs_redis_the_flag_and_one_algorithm() -> None:
    redis = Settings(backend=Backend.REDIS, redis_url="redis://x:1/0")
    assert redis.batching
    assert not Settings().batching  # memory
    assert not Settings(
        backend=Backend.REDIS, redis_url="redis://x:1/0", redis_batch=False
    ).batching
    mixed = Settings(
        backend=Backend.REDIS, redis_url="redis://x:1/0", ip_algorithm=Algorithm.FIXED_WINDOW
    )
    assert not mixed.batching


@pytest.mark.parametrize("url", ["https://default:s3cret@host:6379", "default:s3cret@host:6379"])
def test_a_bad_redis_url_fails_at_startup_without_printing_the_password(url: str) -> None:
    with pytest.raises(ConfigError, match="REDIS_URL: expected a redis://") as info:
        Settings.from_env({"REDIS_URL": url})
    assert "s3cret" not in str(info.value)


def test_redis_url_schemes_that_work() -> None:
    for url in ("redis://h:6379/0", "rediss://default:pw@h:6380", "unix:///tmp/redis.sock"):
        assert Settings.from_env({"REDIS_URL": url}).redis_url == url


def test_commit_comes_from_git_commit_or_vercel() -> None:
    assert Settings.from_env({}).commit is None
    assert Settings.from_env({"VERCEL_GIT_COMMIT_SHA": "abc"}).commit == "abc"
    both = {"VERCEL_GIT_COMMIT_SHA": "abc", "GIT_COMMIT": "def"}
    assert Settings.from_env(both).commit == "def"  # set by hand wins


def test_pasted_secrets_are_trimmed() -> None:
    s = Settings.from_env(
        {
            "REDIS_URL": "rediss://default:pw@h:6380\n",
            "ADMIN_TOKEN": " t0k3n\n",
            "METRICS_TOKEN": "\n",
        }
    )
    assert s.redis_url == "rediss://default:pw@h:6380"
    assert s.admin_token == "t0k3n"
    assert s.metrics_token is None  # only whitespace: not set


def test_a_secret_with_a_break_in_the_middle_is_refused_without_echoing_it() -> None:
    with pytest.raises(ConfigError, match="ADMIN_TOKEN: has a space") as info:
        Settings.from_env({"ADMIN_TOKEN": "first-half\nsecond-half"})
    assert "half" not in str(info.value)
