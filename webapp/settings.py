"""Configuration from environment variables (12-factor style)."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from typing import TypeVar
from urllib.parse import urlsplit, urlunsplit

from ratelimit.limits import Algorithm, LimitSpec, parse_limit

T = TypeVar("T")
E = TypeVar("E", bound=Enum)


class ConfigError(ValueError):
    """An environment variable has a value we can't use."""


def _flag(value: str) -> bool:
    if value.lower() in {"1", "true", "yes", "on"}:
        return True
    if value.lower() in {"0", "false", "no", "off"}:
        return False
    raise ValueError("expected true or false")


class Backend(StrEnum):
    MEMORY = "memory"  # one server: thread-safe in-process state
    REDIS = "redis"  # many servers: shared state, atomic Lua scripts


REDIS_SCHEMES = ("redis", "rediss", "unix")
LOG_FORMATS = ("text", "json")
HEADER_STYLES = ("legacy", "draft", "both")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

DEFAULT_IP_LIMIT = LimitSpec(60, 60)  # 60 per minute per IP
DEFAULT_USER_LIMIT = LimitSpec(10, 10)  # 10 per 10 seconds per user


@dataclass(frozen=True, slots=True)
class Settings:
    backend: Backend = Backend.MEMORY
    # Usually has a password in it (rediss://default:<password>@host). Left out of the
    # repr so a Settings object in a log line or traceback can't leak it.
    redis_url: str | None = field(default=None, repr=False)
    key_prefix: str = "rl"
    # Check the IP and user limits in one Redis round trip, all or nothing. Turn off on
    # Redis Cluster, where the two keys usually live on different nodes.
    redis_batch: bool = True
    # Per server process. Hosted Redis plans cap total connections (free tier: 30).
    redis_max_connections: int = 10
    # Circuit breaker: stop calling Redis after this many failures in a row, then try
    # one request every breaker_cooldown seconds.
    breaker_threshold: int = 3
    breaker_cooldown: float = 5.0
    # Per-command Redis timeout. Keep it short in production (same region as Redis);
    # raise it when Redis is far away, e.g. running tests against a cloud database.
    redis_timeout: float = 0.25
    algorithm: Algorithm = Algorithm.TOKEN_BUCKET
    # Per-limit overrides, e.g. a cheap fixed window for the IP flood limit and a token
    # bucket for users. None means "use algorithm".
    ip_algorithm: Algorithm | None = None
    user_algorithm: Algorithm | None = None
    ip_limit: LimitSpec = DEFAULT_IP_LIMIT
    user_limit: LimitSpec = DEFAULT_USER_LIMIT
    trusted_ip_header: str | None = None
    # How many proxies in front of the app append to trusted_ip_header. The client IP
    # is that many entries from the right (see webapp/identity.py).
    trusted_proxy_hops: int = 1
    # Clients that skip rate limiting entirely, e.g. your own monitoring or an
    # internal service. Matched against the resolved client IP.
    ip_allowlist: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    # Browser origins allowed to call the API from other sites. Empty: same-origin only.
    cors_origins: tuple[str, ...] = ()
    # While Redis is down: limit per server from memory (local_fallback), else let
    # everything through (fail_open) or refuse with 503.
    local_fallback: bool = True
    # Hard cap on keys each in-memory limiter keeps (memory backend and the fallbacks).
    # Past it, least recently used keys are dropped. ~100k keys is a few tens of MB.
    memory_max_keys: int = 100_000
    # If set, /api/metrics needs "Authorization: Bearer <token>". Unset: public.
    metrics_token: str | None = field(default=None, repr=False)  # keep it out of logs
    # If set, POST /api/admin/reset (with this bearer token) can clear a user's or IP's
    # usage. Unset: the endpoint doesn't exist.
    admin_token: str | None = field(default=None, repr=False)
    fail_open: bool = True
    log_format: str = "text"  # "text" or "json" (one JSON object per line)
    # Which rate limit headers to send: "legacy" RateLimit-Limit/-Remaining/-Reset,
    # "draft" (the newer structured RateLimit + RateLimit-Policy) or "both".
    ratelimit_headers: str = "legacy"
    log_level: str = "INFO"
    # The commit this build came from, shown in /api/info so you can tell which
    # build is live. Vercel sets VERCEL_GIT_COMMIT_SHA itself; elsewhere pass
    # GIT_COMMIT (the Dockerfile takes it as a build argument).
    commit: str | None = None

    def __post_init__(self) -> None:
        if self.backend is Backend.REDIS and not self.redis_url:
            raise ValueError("RATE_LIMIT_BACKEND=redis needs REDIS_URL")
        if self.backend is Backend.REDIS and Algorithm.COUNTER in self.algorithms.values():
            raise ValueError("the naive counter has no Redis version")
        if self.redis_timeout <= 0:
            raise ValueError("redis_timeout must be > 0 seconds")
        if self.ratelimit_headers not in HEADER_STYLES:
            raise ValueError(f"ratelimit_headers must be one of {HEADER_STYLES}")
        if self.log_format not in LOG_FORMATS or self.log_level not in LOG_LEVELS:
            raise ValueError(f"log_format must be one of {LOG_FORMATS}, level one of {LOG_LEVELS}")
        if self.breaker_threshold < 1 or self.breaker_cooldown <= 0:
            raise ValueError("breaker_threshold must be >= 1 and breaker_cooldown > 0")

    @property
    def redis_url_redacted(self) -> str | None:
        """The Redis URL with any password replaced by ***, safe to log."""
        if self.redis_url is None:
            return None
        parts = urlsplit(self.redis_url)
        if parts.password is None:
            return self.redis_url
        netloc = parts.netloc.replace(f":{parts.password}@", ":***@", 1)
        return urlunsplit(parts._replace(netloc=netloc))

    @property
    def algorithms(self) -> dict[str, Algorithm]:
        """The algorithm each limit actually uses."""
        return {
            "ip": self.ip_algorithm or self.algorithm,
            "user": self.user_algorithm or self.algorithm,
        }

    @property
    def batching(self) -> bool:
        """Are the IP and user limits checked in one Redis round trip? Needs Redis,
        REDIS_BATCH, and the same algorithm for both (one script per algorithm)."""
        return (
            self.backend is Backend.REDIS
            and self.redis_batch
            and len(set(self.algorithms.values())) == 1
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Read settings from environment variables.

        A bad value fails at startup with a message naming the variable, instead of a
        bare ``ValueError`` from deep inside a parser (or worse, a typo silently
        falling back to a default).
        """
        env = os.environ if env is None else env
        defaults = cls()

        def read(name: str, parse: Callable[[str], T], default: T) -> T:
            if name not in env:
                return default
            try:
                return parse(env[name])
            except ValueError as exc:
                raise ConfigError(f"{name}={env[name]!r}: {exc}") from None

        redis_url = _secret(env, "REDIS_URL")
        if redis_url is not None and urlsplit(redis_url).scheme not in REDIS_SCHEMES:
            # Not through read(): its message repeats the value, and this one usually
            # has a password in it.
            raise ConfigError("REDIS_URL: expected a redis://, rediss:// or unix:// URL")
        # Default to Redis whenever a Redis URL is configured.
        backend_default = Backend.REDIS if redis_url else Backend.MEMORY
        try:
            return cls(
                backend=read("RATE_LIMIT_BACKEND", _choice(Backend), backend_default),
                redis_url=redis_url,
                key_prefix=read("RATE_LIMIT_PREFIX", str, defaults.key_prefix),
                redis_timeout=read("REDIS_TIMEOUT_MS", _millis, defaults.redis_timeout),
                redis_batch=read("REDIS_BATCH", _flag, defaults.redis_batch),
                redis_max_connections=read(
                    "REDIS_MAX_CONNECTIONS", _positive_int, defaults.redis_max_connections
                ),
                breaker_threshold=read(
                    "BREAKER_THRESHOLD", _positive_int, defaults.breaker_threshold
                ),
                breaker_cooldown=read("BREAKER_COOLDOWN_MS", _millis, defaults.breaker_cooldown),
                algorithm=read("RATE_LIMIT_ALGORITHM", _choice(Algorithm), defaults.algorithm),
                ip_algorithm=read("IP_ALGORITHM", _choice(Algorithm), None),
                user_algorithm=read("USER_ALGORITHM", _choice(Algorithm), None),
                ip_limit=read("IP_LIMIT", parse_limit, defaults.ip_limit),
                user_limit=read("USER_LIMIT", parse_limit, defaults.user_limit),
                trusted_ip_header=read("TRUSTED_IP_HEADER", _header_name, None),
                trusted_proxy_hops=read(
                    "TRUSTED_PROXY_HOPS", _positive_int, defaults.trusted_proxy_hops
                ),
                ip_allowlist=read("IP_ALLOWLIST", _networks, defaults.ip_allowlist),
                cors_origins=read("CORS_ORIGINS", _origins, defaults.cors_origins),
                local_fallback=read("LOCAL_FALLBACK", _flag, defaults.local_fallback),
                memory_max_keys=read("MEMORY_MAX_KEYS", _positive_int, defaults.memory_max_keys),
                metrics_token=_secret(env, "METRICS_TOKEN"),
                admin_token=_secret(env, "ADMIN_TOKEN"),
                fail_open=read("FAIL_OPEN", _flag, defaults.fail_open),
                log_format=read("LOG_FORMAT", _one_of(LOG_FORMATS, str.lower), defaults.log_format),
                ratelimit_headers=read(
                    "RATELIMIT_HEADERS",
                    _one_of(HEADER_STYLES, str.lower),
                    defaults.ratelimit_headers,
                ),
                log_level=read("LOG_LEVEL", _one_of(LOG_LEVELS, str.upper), defaults.log_level),
                commit=env.get("GIT_COMMIT") or env.get("VERCEL_GIT_COMMIT_SHA") or None,
            )
        except ConfigError:
            raise
        except ValueError as exc:  # cross-field checks in __post_init__
            raise ConfigError(str(exc)) from None


def _secret(env: Mapping[str, str], name: str) -> str | None:
    """A password-like value, trimmed. Dashboards make it easy to paste one with a
    trailing newline, and then a token never matches or Redis says the password is
    wrong, with nothing pointing at the newline. Errors never repeat the value."""
    value = env.get(name, "").strip()
    if any(char.isspace() for char in value):
        raise ConfigError(f"{name}: has a space or line break in the middle")
    return value or None


def _choice(enum: type[E]) -> Callable[[str], E]:
    def parse(value: str) -> E:
        try:
            return enum(value.strip().lower())
        except ValueError:
            options = ", ".join(str(m) for m in enum)
            raise ValueError(f"expected one of: {options}") from None

    return parse


def _networks(value: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Comma-separated IPs or CIDR ranges: ``10.0.0.0/8, 2001:db8::/32, 192.0.2.7``."""
    parts = [part.strip() for part in value.split(",") if part.strip()]
    try:
        return tuple(ipaddress.ip_network(part) for part in parts)
    except ValueError as exc:
        raise ValueError(f"expected IPs or CIDR ranges ({exc})") from None


def _one_of(options: tuple[str, ...], normalize: Callable[[str], str]) -> Callable[[str], str]:
    def parse(value: str) -> str:
        value = normalize(value.strip())
        if value not in options:
            raise ValueError(f"expected one of: {', '.join(options)}")
        return value

    return parse


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise ValueError("expected a whole number") from None
    if number < 1:
        raise ValueError("must be >= 1")
    return number


def _origins(value: str) -> tuple[str, ...]:
    """Comma-separated origins like https://app.example.com (scheme + host, no path)."""
    origins = tuple(part.strip().rstrip("/") for part in value.split(",") if part.strip())
    for origin in origins:
        parts = urlsplit(origin)
        if origin != "*" and (
            parts.scheme not in {"http", "https"} or not parts.netloc or parts.path
        ):
            raise ValueError(f"{origin!r} isn't an origin like https://app.example.com")
    return origins


# The characters HTTP allows in a header name (RFC 9110 "token").
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")


def _header_name(value: str) -> str | None:
    """A header name like ``x-real-ip``, lowercased. A typo here (a stray colon, a
    space) would never match any request, so per-IP limits would silently key on
    the proxy's address instead; better to refuse to start."""
    name = value.strip()
    if not name:
        return None
    if not _HEADER_NAME.fullmatch(name):
        raise ValueError("expected a header name like x-real-ip")
    return name.lower()


def _millis(value: str) -> float:
    try:
        ms = int(value)
    except ValueError:
        raise ValueError("expected a whole number of milliseconds") from None
    if ms <= 0:
        raise ValueError("must be > 0")
    return ms / 1000
