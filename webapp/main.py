"""FastAPI wrapper around the rate limiting service.

No ``from __future__ import annotations`` here: FastAPI reads parameter annotations at
runtime, and string annotations cannot see aliases defined inside ``create_app``.
"""

import base64
import hashlib
import hmac
import logging
import math
import os
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated, Any, Literal

import redis
from fastapi import Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

from ratelimit import __version__
from ratelimit.algorithms.base import InMemoryLimiter
from ratelimit.breaker import BreakerState, CircuitBreaker
from ratelimit.decision import LimiterUnavailable, RateLimiter
from ratelimit.limits import Algorithm, LimitSpec, build_limiter
from ratelimit.redis_limiters import build_redis_limiter, connect, hit_many
from ratelimit.service import BatchHit, Identity, Policy, RateLimitService, Scope, Verdict
from webapp import logs, schemas
from webapp.headers import response_headers, whole_seconds
from webapp.identity import (
    USER_ID_PATTERN,
    InvalidIdentity,
    client_ip,
    is_allowlisted,
    limit_subject,
    parse_ip_subject,
    parse_user,
    user_from_headers,
)
from webapp.problems import Problem, explanation_page, openapi_example, problem_response
from webapp.problems import install as install_problems
from webapp.settings import Backend, Settings
from webapp.simulate import Scenario, simulate

log = logging.getLogger(__name__)

EXPENSIVE_WEIGHT = 5


def too_many_requests(
    policy: str | None, retry_after: int | None, headers: dict[str, str]
) -> Problem:
    return Problem(
        429,
        "rate_limited",
        "Too many requests. Slow down and retry later.",
        headers=headers,
        policy=policy,
        retry_after=retry_after,
    )


def limiter_unavailable(retry_after: int) -> Problem:
    return Problem(
        503,
        "limiter_unavailable",
        "The rate limit store is unreachable. Try again shortly.",
        headers={"Retry-After": str(retry_after)},
        retry_after=retry_after,
    )


class ResetRequest(BaseModel):
    scope: Literal["ip", "user"]
    subject: str = Field(min_length=1, max_length=64)


def require_bearer(request: Request, token: str, message: str) -> None:
    sent = request.headers.get("authorization", "")
    # compare_digest takes the same time however much of the token matches, so
    # response timing can't be used to guess it one character at a time.
    if not hmac.compare_digest(sent.encode(), f"Bearer {token}".encode()):
        raise Problem(401, "unauthorized", message, headers={"WWW-Authenticate": "Bearer"})


def limits_body(verdict: Verdict) -> dict[str, dict[str, Any]]:
    """Every limit that was checked, not just the one in the headers.

    The RateLimit-* headers only describe the limit you're closest to hitting, which is
    right for a client deciding when to slow down, but hides the other one. The body
    shows both, e.g. 59 left on the IP limit and 3 on the user limit.
    """
    return {
        result.policy.name: {
            "limit": result.decision.limit,
            "remaining": result.decision.remaining,
            "reset_after": round(result.decision.reset_after, 3)
            if math.isfinite(result.decision.reset_after)
            else None,
        }
        for result in verdict.results
    }


def _header(description: str) -> dict[str, Any]:
    return {"description": description, "schema": {"type": "integer"}}


_LIMIT_HEADERS = {
    "RateLimit-Limit": _header("Requests allowed by the limit you're closest to hitting"),
    "RateLimit-Remaining": _header("Requests left right now"),
    "RateLimit-Reset": _header("Seconds until the full limit is back"),
}
# Shown in /docs so API users can see the 429 and 503 shapes without triggering them.
LIMITED_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {
        "description": "X-User-Id is malformed. Still counts against the IP limit.",
        "content": openapi_example(
            Problem(400, "invalid_user_id", "X-User-Id must be 1-64 characters: ...")
        ),
    },
    429: {
        "description": "Rate limited. Wait Retry-After seconds before trying again.",
        "headers": {**_LIMIT_HEADERS, "Retry-After": _header("Seconds to wait")},
        "content": openapi_example(too_many_requests("user", 1, {})),
    },
    503: {
        "description": "The limit store is down and FAIL_OPEN=false (no local fallback).",
        "headers": {"Retry-After": _header("Seconds to wait")},
        "content": openapi_example(limiter_unavailable(5)),
    },
}
# The user id is read by hand in identify() (so a malformed one can still be counted
# against the IP limit), which means FastAPI doesn't know about it. Declared here so
# /docs has a field for it and "Try it out" can test the user limit.
USER_HEADER_PARAMETER = {
    "parameters": [
        {
            "name": "X-User-Id",
            "in": "header",
            "required": False,
            "description": "Who's asking. Adds a per-user limit on top of the per-IP one.",
            "schema": {"type": "string", "pattern": USER_ID_PATTERN},
        }
    ]
}
DEMO_PAGE = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")


class _InlineScripts(HTMLParser):
    """Collects the text of every inline <script> (ones without src=), or of every
    <style> when ``tag="style"``.

    A real HTML parser rather than a regex: a regex like <script>(.*?)</script> misses
    <script type="module">, </script > and friends (CodeQL flags exactly that). Here a
    missed script would only get blocked by the CSP, but it should still be right.
    """

    def __init__(self, tag: str = "script") -> None:
        super().__init__(convert_charrefs=False)
        self.tag = tag
        self.scripts: list[str] = []
        self._current: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == self.tag and not any(name == "src" for name, _ in attrs):
            self._current = []

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == self.tag and self._current is not None:
            self.scripts.append("".join(self._current))
            self._current = None


def inline_scripts(html: str, tag: str = "script") -> list[str]:
    parser = _InlineScripts(tag)
    parser.feed(html)
    parser.close()
    return parser.scripts


def _hashes(html: str, tag: str) -> str:
    """CSP hashes of the page's inline <script> or <style> blocks, so the policy allows
    exactly those and nothing an attacker manages to inject."""
    blocks = inline_scripts(html, tag)
    digests = (base64.b64encode(hashlib.sha256(b.encode()).digest()).decode() for b in blocks)
    return " ".join(f"'sha256-{d}'" for d in digests)


DEMO_CSP = "; ".join(
    [
        "default-src 'none'",
        f"script-src {_hashes(DEMO_PAGE, 'script')}",
        # By hash too: the page has one <style> block and no style="" attributes. (The
        # script setting element.style.width is CSSOM, which CSP doesn't block.)
        f"style-src {_hashes(DEMO_PAGE, 'style')}",
        "connect-src 'self'",  # fetch() to /api/*
        "img-src 'self' data:",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ]
)
EXPOSED_HEADERS = (
    "RateLimit",
    "RateLimit-Limit",
    "RateLimit-Remaining",
    "RateLimit-Reset",
    "RateLimit-Policy",
    "Retry-After",
    "Server-Timing",
    "X-Request-ID",
)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def redis_client(settings: Settings) -> redis.Redis:
    if not settings.redis_url:  # Settings checks this too; an assert would vanish under -O
        raise ValueError("the Redis backend needs REDIS_URL")
    return connect(
        settings.redis_url,
        timeout=settings.redis_timeout,
        max_connections=settings.redis_max_connections,
    )


def build_service(
    settings: Settings,
    client: redis.Redis | None = None,
    breaker: CircuitBreaker | None = None,
) -> RateLimitService:
    def local(algorithm: Algorithm, spec: LimitSpec) -> RateLimiter:
        return build_limiter(algorithm, spec, max_keys=settings.memory_max_keys)

    if settings.backend is Backend.REDIS:
        client = client or redis_client(settings)
        # One breaker for the one Redis: if it's down for the IP check, it's down for
        # the user check too.
        breaker = breaker or CircuitBreaker(settings.breaker_threshold, settings.breaker_cooldown)

        def make(algorithm: Algorithm, spec: LimitSpec) -> RateLimiter:
            return build_redis_limiter(
                algorithm, spec, client, prefix=settings.key_prefix, breaker=breaker
            )

        def fallback(algorithm: Algorithm, spec: LimitSpec) -> RateLimiter | None:
            return local(algorithm, spec) if settings.local_fallback else None

    else:
        make = local

        def fallback(algorithm: Algorithm, spec: LimitSpec) -> RateLimiter | None:
            return None  # memory can't be "down"

    algorithms = settings.algorithms
    # IP + user limit in one round trip, all or nothing
    batch: BatchHit | None = hit_many if settings.batching else None

    def policy(name: str, scope: Scope, spec: LimitSpec) -> Policy:
        algorithm = algorithms[name]
        return Policy(
            name,
            scope,
            make(algorithm, spec),
            period=spec.period,
            fallback=fallback(algorithm, spec),
        )

    return RateLimitService(
        [
            policy("ip", Scope.IP, settings.ip_limit),
            policy("user", Scope.USER, settings.user_limit),
        ],
        fail_open=settings.fail_open,
        batch=batch,
    )


def warn_about_unreachable_weights(service: RateLimitService, weights: dict[str, int]) -> None:
    """A route that costs more than a limit's burst size can never succeed: it gets a
    429 with no Retry-After forever. That's almost always a config mistake (say
    USER_LIMIT=3/s with a route that costs 5), so say so at startup."""
    for route, weight in weights.items():
        for policy in service.policies:
            cost = policy.cost * weight
            if cost > policy.limiter.limit:
                log.warning(
                    "%s costs %d but the %r limit only allows bursts of %d, "
                    "so it will always get a 429",
                    route,
                    cost,
                    policy.name,
                    policy.limiter.limit,
                )


def create_app(
    settings: Settings | None = None, service: RateLimitService | None = None
) -> FastAPI:
    settings = settings or Settings.from_env()
    client = None
    breaker = None
    if service is None:
        if settings.backend is Backend.REDIS:
            client = redis_client(settings)
            breaker = CircuitBreaker(settings.breaker_threshold, settings.breaker_cooldown)
        service = build_service(settings, client, breaker)
    if breaker is not None:
        b = breaker
        service.metrics.gauge("ratelimit_breaker_open", lambda: b.state is not BreakerState.CLOSED)
        # The gauge only shows the state when scraped; a short outage can open and close
        # between two scrapes. This counts every time it opened.
        service.metrics.counter("ratelimit_breaker_opens_total", lambda: b.opens)
    # Keys held in process memory: the limiters themselves on the memory backend, the
    # fallbacks on Redis (0 until an outage). Lets you check the auto-sweep keeps it flat.
    in_memory = [
        limiter
        for policy in service.policies
        for limiter in (policy.limiter, policy.fallback)
        if isinstance(limiter, InMemoryLimiter)
    ]
    service.metrics.gauge("ratelimit_memory_keys", lambda: sum(len(lim) for lim in in_memory))
    # Non-zero means MEMORY_MAX_KEYS was hit with keys still active: a flood of clients.
    # Only ever goes up, so it's a counter (rate() works on it), not a gauge.
    service.metrics.counter(
        "ratelimit_memory_evictions_total", lambda: sum(lim.evictions for lim in in_memory)
    )

    # 1 while both limits are checked in one Redis call. It drops to 0 by itself if
    # the store turns out not to support that (a sharded Redis), so it's worth seeing.
    svc = service
    service.metrics.gauge("ratelimit_batching", lambda: svc.batching)
    service.metrics.info(
        "ratelimit_build_info", version=__version__, commit=settings.commit or "unknown"
    )

    warn_about_unreachable_weights(service, {"/api/report": EXPENSIVE_WEIGHT})

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        if client is not None:
            client.close()  # give the pooled connections back on shutdown

    app = FastAPI(
        title="rate-limiter",
        version=__version__,
        lifespan=lifespan,
        description=(
            "Per-IP and per-user rate limits in front of a couple of demo endpoints. "
            "Every limited response carries RateLimit-* headers; a 429 also has "
            "Retry-After and an application/problem+json body. "
            "Source: https://github.com/samx1a/rate-limiter"
        ),
        openapi_tags=[
            {"name": "limited", "description": "Rate limited endpoints to try it on."},
            {"name": "operations", "description": "Health, readiness, metrics, config."},
            {"name": "demo page", "description": "Data behind the demo page."},
        ],
    )
    install_problems(app)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_methods=["GET"],
            allow_headers=["X-User-Id", "X-Request-ID"],
            # Browsers hide response headers from other origins unless they're listed
            # here, and a frontend that can't read RateLimit-Remaining or Retry-After
            # can't back off politely.
            expose_headers=[*EXPOSED_HEADERS],
            max_age=600,
        )

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Any:
        # A request id ties this request's log lines together and lets a user quote it
        # in a bug report. A load balancer may already have set one; keep it if so.
        rid = logs.pick_request_id(request.headers.get("x-request-id"))
        token = logs.request_id.set(rid)
        try:
            response = await call_next(request)
        except Exception:
            # A bug. Log it here, while the request id is still set, so the traceback
            # carries the same id the client gets back. The client gets the usual
            # problem document and no internals.
            log.exception(
                "unhandled error in %s %s",
                request.method,
                request.url.path,
                extra={"request_id": rid, "event": "unhandled_error"},
            )
            response = problem_response(
                Problem(
                    500,
                    "internal_error",
                    "Something went wrong on our side. Quote the request id if you report it.",
                    request_id=rid,
                )
            )
        finally:
            logs.request_id.reset(token)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        response.headers["X-Request-ID"] = rid
        return response

    app.state.settings = settings
    app.state.service = service

    def identify(request: Request) -> Identity:
        peer = request.client.host if request.client else None
        ip = client_ip(
            peer, request.headers, settings.trusted_ip_header, settings.trusted_proxy_hops
        )
        request.state.allowlisted = is_allowlisted(ip, settings.ip_allowlist)
        request.state.client_ip = ip  # the real address; Identity.ip is what's limited
        try:
            user = user_from_headers(request.headers)
        except InvalidIdentity as exc:
            # Still count it against the IP. Otherwise a malformed header is a free pass:
            # every such request gets a 400 without ever touching a limit.
            if not request.state.allowlisted:
                reject_if_ip_limited(Identity(ip=limit_subject(ip)))
            raise Problem(400, "invalid_user_id", str(exc)) from exc
        return Identity(ip=limit_subject(ip), user=user)

    def reject_if_ip_limited(anonymous: Identity) -> None:
        try:
            verdict = service.check(anonymous)  # no user, so only IP policies apply
        except LimiterUnavailable:
            return  # it's getting a 400 anyway
        if not verdict.allowed:
            headers = response_headers(verdict, service.policies, settings.ratelimit_headers)
            raise too_many_requests("ip", int(headers.get("Retry-After", "0")) or None, headers)

    def store_retry_after() -> int:
        """Retry-After for a 503. While the breaker is open nothing will change until
        its cooldown ends, so say exactly that instead of inviting a retry every
        second."""
        wait = breaker.retry_after() if breaker is not None else 0.0
        return max(1, whole_seconds(wait))

    def check_token(request: Request, token: str, message: str) -> None:
        """require_bearer, but every wrong guess also spends from the caller's per-IP
        limit, so guessing the token runs into a 429 after IP_LIMIT tries. The right
        token spends nothing, so a metrics scraper never gets limited."""
        try:
            require_bearer(request, token, message)
        except Problem:
            peer = request.client.host if request.client else None
            ip = client_ip(
                peer, request.headers, settings.trusted_ip_header, settings.trusted_proxy_hops
            )
            if not is_allowlisted(ip, settings.ip_allowlist):
                reject_if_ip_limited(Identity(ip=limit_subject(ip)))
            raise

    # A plain (sync) dependency: FastAPI runs it in a worker thread, so a slow
    # limiter store never blocks the event loop.
    def rate_limited(weight: int = 1) -> Callable[..., Verdict]:
        """A dependency that spends ``weight`` requests' worth of every limit."""

        def rate_limit(
            identity: Annotated[Identity, Depends(identify)],
            request: Request,
            response: Response,
        ) -> Verdict:
            if request.state.allowlisted:
                # No limits, no limit headers. Still no-store: /api/hello's body has the
                # caller's IP in it, which a shared cache must not hand to anyone else.
                response.headers["Cache-Control"] = "no-store"
                return Verdict(True, ())
            started = time.perf_counter()
            try:
                verdict = service.check(identity, weight)
            except LimiterUnavailable as exc:  # only reached when FAIL_OPEN=false
                # Record it too: a check that timed out is exactly the slow one the
                # histogram is there to show.
                service.metrics.observe_latency((time.perf_counter() - started) * 1000)
                raise limiter_unavailable(store_retry_after()) from exc
            headers = response_headers(verdict, service.policies, settings.ratelimit_headers)
            # How long the limit check took, visible in browser dev tools. This is how the
            # Redis round trip was measured in production (see docs/LOAD_TEST.md).
            elapsed_ms = (time.perf_counter() - started) * 1000
            timing = f"ratelimit;dur={elapsed_ms:.2f}"
            if verdict.degraded:
                # Decided by the in-memory fallback, or let through because the store
                # was down. Visible in dev tools, so "why wasn't I limited?" has an answer.
                timing += ';desc="degraded"'
            headers["Server-Timing"] = timing
            # Each answer is a fresh decision. A cache serving a stored 200 would skip the
            # limiter, and a stored 429 would keep blocking after the limit refilled.
            headers["Cache-Control"] = "no-store"
            service.metrics.observe_latency(elapsed_ms)
            if not verdict.allowed:
                binding = verdict.binding
                if binding is not None and math.isinf(binding.decision.retry_after):
                    # Bigger than the whole limit: waiting won't help, so don't let
                    # clients treat it like an ordinary 429 and retry forever.
                    raise Problem(
                        429,
                        "cost_exceeds_limit",
                        f"This request counts as {binding.policy.cost * weight} requests, "
                        f"but the {binding.policy.name!r} limit only allows "
                        f"{binding.decision.limit} at once. It can never succeed; "
                        "don't retry it.",
                        headers=headers,
                        policy=binding.policy.name,
                        cost=binding.policy.cost * weight,
                        limit=binding.decision.limit,
                    )
                raise too_many_requests(
                    binding.policy.name if binding else None,
                    int(headers.get("Retry-After", "0")) or None,
                    headers,
                )
            response.headers.update(headers)
            return verdict

        return rate_limit

    Limited = Annotated[Verdict, Depends(rate_limited())]
    Expensive = Annotated[Verdict, Depends(rate_limited(EXPENSIVE_WEIGHT))]

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def demo_page() -> HTMLResponse:
        return HTMLResponse(
            DEMO_PAGE,
            headers={"Cache-Control": "public, max-age=300", "Content-Security-Policy": DEMO_CSP},
        )

    @app.get(
        "/api/simulate",
        tags=["demo page"],
        responses={
            422: {
                "description": "Unknown scenario",
                "content": openapi_example(
                    Problem(
                        422,
                        "invalid_request",
                        "Some of the request is invalid.",
                        errors=[{"loc": ["query", "scenario"], "msg": "...", "type": "enum"}],
                    )
                ),
            }
        },
    )
    def simulate_route(
        response: Response, scenario: Scenario = Scenario.EDGE_BURST
    ) -> dict[str, Any]:
        # Same input, same answer, until the code changes. Computing it is cheap; the
        # point is letting a CDN answer without running the app at all. s-maxage is
        # for shared caches (Vercel's edge, which clears its cache on every deploy).
        response.headers["Cache-Control"] = "public, max-age=3600, s-maxage=86400"
        return simulate(scenario)

    @app.get("/problems/{slug}", response_class=HTMLResponse, include_in_schema=False)
    def problem_type(slug: str) -> HTMLResponse:
        """Where an error's "type" leads: what it means and what to do."""
        page = explanation_page(slug)
        if page is None:
            raise Problem(404, "not_found", f"no problem type {slug!r}")
        # No scripts, styles or images at all, so the tightest policy there is.
        headers = {
            "Cache-Control": "public, max-age=3600",
            "Content-Security-Policy": "default-src 'none'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'",
        }
        return HTMLResponse(page, headers=headers)

    @app.get("/api/health", tags=["operations"], response_model=schemas.Health)
    def health() -> dict[str, bool]:
        """Liveness: the process is up. Doesn't touch Redis on purpose, so a Redis
        outage never gets healthy app servers restarted."""
        return {"ok": True}

    @app.get(
        "/api/ready",
        tags=["operations"],
        response_model=schemas.Ready,
        response_model_exclude_none=True,
        responses={503: {"model": schemas.Ready, "description": "Redis is unreachable"}},
    )
    def ready(response: Response) -> dict[str, Any]:
        """Readiness: can this server reach its limit store right now?"""
        if client is None:
            return {"ok": True, "backend": str(settings.backend)}
        started = time.perf_counter()
        try:
            client.ping()
        except redis.RedisError as exc:  # not only unreachable: a bad ACL, a wrong password
            response.status_code = 503
            down: dict[str, Any] = {"ok": False, "backend": "redis", "error": type(exc).__name__}
            if breaker is not None:
                down["breaker"] = str(breaker.state)
            return down
        ping_ms = round((time.perf_counter() - started) * 1000, 2)
        body: dict[str, Any] = {"ok": True, "backend": "redis", "ping_ms": ping_ms}
        if breaker is not None:
            # Redis can answer this ping while the breaker is still open (it only tries
            # again every cooldown), so show both.
            body["breaker"] = str(breaker.state)
        return body

    # HEAD too: many load balancers and uptime checkers probe with HEAD, and a 405 there
    # reads as "server down". Registered separately and kept out of the schema, since
    # one route with both methods gives the OpenAPI document duplicate operation ids.
    app.add_api_route("/api/health", health, methods=["HEAD"], include_in_schema=False)
    app.add_api_route(
        "/api/ready", ready, methods=["HEAD"], include_in_schema=False, response_model=None
    )

    @app.get(
        "/api/metrics",
        tags=["operations"],
        response_class=PlainTextResponse,
        responses={
            401: {
                "description": "METRICS_TOKEN is set and the bearer token is missing or wrong.",
                "content": openapi_example(
                    Problem(401, "unauthorized", "metrics need a bearer token")
                ),
            }
        },
    )
    def metrics(request: Request) -> PlainTextResponse:
        """Prometheus text format. Per process: each server instance has its own."""
        if settings.metrics_token is not None:
            check_token(request, settings.metrics_token, "metrics need a bearer token")
        return PlainTextResponse(service.metrics.render(), media_type="text/plain; version=0.0.4")

    if settings.admin_token is not None:
        admin_token = settings.admin_token

        @app.post("/api/admin/reset", include_in_schema=False)
        def admin_reset(body: ResetRequest, request: Request) -> dict[str, Any]:
            """Clear one user's or one IP's usage, in Redis and in the local fallback."""
            check_token(request, admin_token, "admin endpoints need a bearer token")
            scope = Scope(body.scope)
            try:
                if scope is Scope.IP:
                    subject = parse_ip_subject(body.subject)
                else:
                    subject = parse_user(body.subject)
            except InvalidIdentity as exc:
                # A subject that can't be a key would "reset" nothing and still say
                # it worked, so whoever asked thinks the customer is unblocked.
                raise Problem(422, "invalid_subject", str(exc)) from exc
            try:
                reset = service.reset(scope, subject)
            except LimiterUnavailable as exc:
                raise limiter_unavailable(store_retry_after()) from exc
            log.info(
                "reset %s %s", scope, subject, extra={"event": "admin_reset", "policies": reset}
            )
            return {"reset": reset, "scope": str(scope), "subject": subject}

    @app.get("/api/info", tags=["operations"], response_model=schemas.Info)
    def info() -> dict[str, Any]:
        return {
            "version": __version__,
            "commit": settings.commit,
            "backend": str(settings.backend),
            "algorithm": str(settings.algorithm),
            "limits": {"ip": str(settings.ip_limit), "user": str(settings.user_limit)},
            "algorithms": {name: str(a) for name, a in settings.algorithms.items()},
            "redis_batch": service.batching,  # can turn off at runtime (a sharded Redis)
            "local_fallback": settings.local_fallback,
            "fail_open": settings.fail_open,
        }

    @app.get(
        "/api/hello",
        tags=["limited"],
        response_model=schemas.Hello,
        responses=LIMITED_RESPONSES,
        openapi_extra=USER_HEADER_PARAMETER,
    )
    def hello(
        verdict: Limited, identity: Annotated[Identity, Depends(identify)], request: Request
    ) -> dict[str, Any]:
        return {
            "message": "hello",
            "ip": request.state.client_ip,
            "limited_as": identity.ip,  # same as ip, or the /64 for IPv6
            "user": identity.user,
            "limits": limits_body(verdict),
        }

    @app.get(
        "/api/report",
        tags=["limited"],
        response_model=schemas.Report,
        responses=LIMITED_RESPONSES,
        openapi_extra=USER_HEADER_PARAMETER,
    )
    def report(verdict: Expensive) -> dict[str, Any]:
        """Stands in for a slow, expensive endpoint: each call counts as 5 requests."""
        return {"message": "report ready", "cost": EXPENSIVE_WEIGHT, "limits": limits_body(verdict)}

    return app


def warn_about_proxy_setup(settings: Settings, env: Mapping[str, str]) -> None:
    """Behind a platform proxy, the connection address isn't the client. Vercel puts the
    client's address in x-real-ip (overwriting anything the client sent), so running
    there without TRUSTED_IP_HEADER means per-IP limits key on the wrong address."""
    if env.get("VERCEL") and not settings.trusted_ip_header:
        log.warning(
            "running on Vercel without TRUSTED_IP_HEADER: per-IP limits use the connection "
            "address, not the client's. Set TRUSTED_IP_HEADER=x-real-ip.",
            extra={"event": "config_warning"},
        )


def warn_about_batching(settings: Settings) -> None:
    """REDIS_BATCH asks for one all-or-nothing round trip, but that needs one script,
    so one algorithm. With two, it's quietly off: two round trips, and a request the
    user limit blocks has already spent from the IP limit. Say so."""
    algorithms = settings.algorithms
    if settings.backend is Backend.REDIS and settings.redis_batch and not settings.batching:
        log.warning(
            "REDIS_BATCH is on, but the ip limit uses %s and the user limit %s, so they "
            "can't share one script: batching is off. Use one algorithm for both, or set "
            "REDIS_BATCH=false to silence this.",
            algorithms["ip"],
            algorithms["user"],
            extra={"event": "config_warning"},
        )


def warn_about_allowlist(settings: Settings) -> None:
    """0.0.0.0/0 or ::/0 in IP_ALLOWLIST matches every address of that kind, so
    nothing from it is limited at all. Easy to paste from a firewall rule by
    mistake, and the app would look perfectly healthy."""
    for network in settings.ip_allowlist:
        if network.prefixlen == 0:
            log.warning(
                "IP_ALLOWLIST contains %s, which is every IPv%d address: none of them "
                "are rate limited",
                network,
                network.version,
                extra={"event": "config_warning"},
            )


MIN_TOKEN_LENGTH = 32


def warn_about_tokens(settings: Settings) -> None:
    """Wrong guesses at the admin or metrics token are only held to the per-IP limit,
    and an attacker with many IPs gets many tries, so a short token like "admin123"
    can still be guessed."""
    for name, token in (
        ("ADMIN_TOKEN", settings.admin_token),
        ("METRICS_TOKEN", settings.metrics_token),
    ):
        if token is not None and len(token) < MIN_TOKEN_LENGTH:
            log.warning(
                "%s is only %d characters, short enough to guess from enough IPs; use %d "
                "or more random characters (openssl rand -hex 32)",
                name,
                len(token),
                MIN_TOKEN_LENGTH,
                extra={"event": "config_warning"},
            )


def describe(settings: Settings) -> str:
    """One line saying how this instance is set up, logged at startup. When limits
    behave oddly, the first question is what the server was actually running with.
    The Redis password is masked."""
    parts = [
        f"rate-limiter {__version__}" + (f" ({settings.commit[:7]})" if settings.commit else ""),
        f"backend={settings.backend}",
    ]
    if settings.backend is Backend.REDIS:
        parts.append(f"redis={settings.redis_url_redacted}")
    parts += [
        "limits="
        + ", ".join(
            f"{name} {spec} {settings.algorithms[name]}"
            for name, spec in (("ip", settings.ip_limit), ("user", settings.user_limit))
        ),
        f"batching={settings.batching}",
        f"local_fallback={settings.local_fallback}",
        f"fail_open={settings.fail_open}",
        f"trusted_ip_header={settings.trusted_ip_header}",
    ]
    return " ".join(parts)


def _app_from_env() -> FastAPI:
    settings = Settings.from_env()
    logs.configure(settings.log_format, settings.log_level)
    log.info(describe(settings), extra={"event": "startup"})
    warn_about_proxy_setup(settings, os.environ)
    warn_about_batching(settings)
    warn_about_allowlist(settings)
    warn_about_tokens(settings)
    return create_app(settings)


app = _app_from_env()
