import ipaddress
import logging
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ratelimit.limits import Algorithm, LimitSpec
from webapp import identity
from webapp.main import create_app
from webapp.settings import Backend, Settings


def client(ip_limit: int = 100, user_limit: int = 3) -> TestClient:
    settings = Settings(
        ip_limit=LimitSpec(ip_limit, 60),
        user_limit=LimitSpec(user_limit, 60),
        trusted_ip_header="x-real-ip",
    )
    return TestClient(create_app(settings))


def get(c: TestClient, user: str | None = "alice", ip: str = "203.0.113.1") -> int:
    headers = {"x-real-ip": ip}
    if user is not None:
        headers["x-user-id"] = user
    return c.get("/api/hello", headers=headers).status_code


def test_hello_returns_identity() -> None:
    c = client()
    body = c.get("/api/hello", headers={"x-real-ip": "203.0.113.1", "x-user-id": "alice"}).json()
    limits = body.pop("limits")
    assert body == {
        "message": "hello",
        "ip": "203.0.113.1",
        "limited_as": "203.0.113.1",
        "user": "alice",
    }
    assert limits["ip"]["limit"] == 100 and limits["ip"]["remaining"] == 99
    assert limits["user"]["limit"] == 3 and limits["user"]["remaining"] == 2


def test_user_limit_blocks_with_429() -> None:
    c = client(user_limit=3)
    assert [get(c) for _ in range(4)] == [200, 200, 200, 429]
    assert get(c, user="bob") == 200  # other users are unaffected


def test_ip_limit_applies_across_users() -> None:
    c = client(ip_limit=2, user_limit=10)
    assert [get(c, user=f"u{n}") for n in range(3)] == [200, 200, 429]
    assert get(c, user="u9", ip="203.0.113.2") == 200


def test_anonymous_requests_are_limited_by_ip() -> None:
    c = client(ip_limit=1)
    assert [get(c, user=None) for _ in range(2)] == [200, 429]


def test_bad_user_header_is_a_400() -> None:
    assert get(client(), user="not valid!") == 400


def test_health_and_info_are_not_limited() -> None:
    c = client(ip_limit=1)
    for _ in range(5):
        assert c.get("/api/health").status_code == 200
    info = c.get("/api/info").json()
    assert info["algorithm"] == "token_bucket"
    assert info["limits"] == {"ip": "1/1m", "user": "3/1m"}


def test_ready_without_redis() -> None:
    assert client().get("/api/ready").json() == {"ok": True, "backend": "memory"}


def test_ipv6_clients_share_a_limit_per_64() -> None:
    """Rotating through addresses in one /64 doesn't dodge the per-IP limit."""
    c = client(ip_limit=3)
    codes = [get(c, user=None, ip=f"2001:db8:1:2::{n:x}") for n in range(1, 5)]
    assert codes == [200, 200, 200, 429]
    assert get(c, user=None, ip="2001:db8:1:3::1") == 200  # a different /64


def test_expensive_endpoint_spends_five_at_once() -> None:
    c = client(user_limit=12)
    headers = {"x-real-ip": "203.0.113.1", "x-user-id": "alice"}
    first = c.get("/api/report", headers=headers)
    assert first.status_code == 200 and first.headers["RateLimit-Remaining"] == "7"
    assert c.get("/api/report", headers=headers).status_code == 200  # 2 left
    blocked = c.get("/api/report", headers=headers)
    assert blocked.status_code == 429  # 5 don't fit in 2...
    assert get(c) == 200  # ...but a normal request still does


def test_allowlisted_ips_skip_every_limit() -> None:
    settings = Settings(
        ip_limit=LimitSpec(1, 60),
        user_limit=LimitSpec(1, 60),
        trusted_ip_header="x-real-ip",
        ip_allowlist=(ipaddress.ip_network("10.0.0.0/8"),),
    )
    c = TestClient(create_app(settings))
    inside = {"x-real-ip": "10.1.2.3", "x-user-id": "monitor"}
    responses = [c.get("/api/hello", headers=inside) for _ in range(5)]
    assert all(r.status_code == 200 for r in responses)
    assert "RateLimit-Limit" not in responses[0].headers
    assert responses[0].headers["Cache-Control"] == "no-store"
    outside = {"x-real-ip": "11.1.2.3"}
    assert [c.get("/api/hello", headers=outside).status_code for _ in range(2)] == [200, 429]


def test_openapi_documents_the_429() -> None:
    schema = client().get("/openapi.json").json()
    for path in ("/api/hello", "/api/report"):
        responses = schema["paths"][path]["get"]["responses"]
        assert {"200", "429", "503"} <= set(responses)
        assert "Retry-After" in responses["429"]["headers"]
        example = responses["429"]["content"]["application/problem+json"]["example"]
        assert example["error"] == "rate_limited" and example["status"] == 429


def test_documented_429_matches_a_real_one() -> None:
    c = client(user_limit=1)
    get(c)
    real = c.get("/api/hello", headers={"x-real-ip": "203.0.113.1", "x-user-id": "alice"})
    documented = c.get("/openapi.json").json()["paths"]["/api/hello"]["get"]["responses"]["429"]
    example = documented["content"]["application/problem+json"]["example"]
    assert real.headers["Content-Type"] == "application/problem+json"
    assert real.json().keys() == example.keys()
    assert all(name in real.headers for name in documented["headers"])  # case-insensitive


def test_metrics_endpoint() -> None:
    c = client(user_limit=1)
    get(c)
    get(c)
    response = c.get("/api/metrics")
    assert response.headers["content-type"].startswith("text/plain")
    text = response.text
    assert 'ratelimit_decisions_total{policy="user",result="allowed"} 1' in text
    assert 'ratelimit_decisions_total{policy="user",result="blocked"} 1' in text
    assert "ratelimit_check_duration_ms_count 2" in text


def test_hello_shows_the_real_ipv6_address_and_the_network_it_is_limited_as() -> None:
    body = client().get("/api/hello", headers={"x-real-ip": "2001:db8:1:2::abcd"}).json()
    assert body["ip"] == "2001:db8:1:2::abcd"
    assert body["limited_as"] == "2001:db8:1:2::/64"


def test_warns_when_a_route_can_never_fit_a_limit(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="webapp.main"):
        client(user_limit=3)
    assert any(
        "/api/report costs 5 but the 'user' limit only allows bursts of 3" in r.getMessage()
        for r in caplog.records
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="webapp.main"):
        client(user_limit=10)
    assert not caplog.records


def test_info_describes_outage_behaviour() -> None:
    info = client().get("/api/info").json()
    assert info["backend"] == "memory"
    assert info["redis_batch"] is False  # only meaningful with Redis
    assert {"local_fallback", "fail_open"} <= set(info)


def test_one_version_everywhere() -> None:
    from importlib.metadata import version

    import ratelimit

    c = client()
    assert c.get("/api/info").json()["version"] == ratelimit.__version__
    assert c.get("/openapi.json").json()["info"]["version"] == ratelimit.__version__
    assert version("rate-limiter") == ratelimit.__version__  # what pyproject builds


def test_metrics_token_protects_metrics_and_stays_out_of_repr() -> None:
    settings = Settings(metrics_token="s3cret")
    c = TestClient(create_app(settings))
    assert c.get("/api/metrics").status_code == 401
    assert c.get("/api/metrics", headers={"authorization": "Bearer wrong"}).status_code == 401
    ok = c.get("/api/metrics", headers={"authorization": "Bearer s3cret"})
    assert ok.status_code == 200 and "ratelimit_check_duration_ms" in ok.text
    assert "s3cret" not in repr(settings)
    assert "s3cret" not in c.get("/api/info").text


def test_metrics_report_keys_held_in_memory() -> None:
    c = client()
    assert "ratelimit_memory_keys 0" in c.get("/api/metrics").text
    for user in ("a", "b", "c"):
        get(c, user=user)
    # 1 IP key + 3 user keys
    assert "ratelimit_memory_keys 4" in c.get("/api/metrics").text


def test_malformed_user_headers_still_spend_the_ip_limit() -> None:
    c = client(ip_limit=3)
    bad = {"x-real-ip": "203.0.113.50", "x-user-id": "not valid!"}
    codes = [c.get("/api/hello", headers=bad).status_code for _ in range(5)]
    assert codes == [400, 400, 400, 429, 429]
    # and the IP really is used up for normal requests too
    assert get(c, user="alice", ip="203.0.113.50") == 429


def test_each_limit_can_use_its_own_algorithm() -> None:
    from ratelimit.algorithms.fixed_window import FixedWindow
    from ratelimit.algorithms.token_bucket import TokenBucket
    from ratelimit.limits import Algorithm

    settings = Settings(ip_algorithm=Algorithm.FIXED_WINDOW)
    app = create_app(settings)
    limiters = {p.name: p.limiter for p in app.state.service.policies}
    assert isinstance(limiters["ip"], FixedWindow)
    assert isinstance(limiters["user"], TokenBucket)  # the default
    info = TestClient(app).get("/api/info").json()
    assert info["algorithms"] == {"ip": "fixed_window", "user": "token_bucket"}


def test_invalid_user_header_is_a_problem_document() -> None:
    response = client().get("/api/hello", headers={"x-user-id": "no spaces allowed"})
    assert response.status_code == 400
    assert response.headers["Content-Type"] == "application/problem+json"
    body = response.json()
    assert body["type"] == "/problems/invalid-user-id" and body["status"] == 400
    assert "X-User-Id must be" in body["detail"]


def test_normal_decisions_are_not_marked_degraded() -> None:
    assert "degraded" not in client().get("/api/hello").headers["Server-Timing"]


def test_body_shows_every_limit_while_headers_show_the_closest() -> None:
    c = client(ip_limit=100, user_limit=3)
    response = c.get("/api/hello", headers={"x-real-ip": "203.0.113.2", "x-user-id": "bo"})
    assert response.headers["RateLimit-Limit"] == "3"  # user: closest to blocking
    assert set(response.json()["limits"]) == {"ip", "user"}
    anonymous = c.get("/api/hello", headers={"x-real-ip": "203.0.113.3"}).json()
    assert set(anonymous["limits"]) == {"ip"}  # no user, no user limit


def test_warns_on_vercel_without_a_trusted_ip_header(caplog: pytest.LogCaptureFixture) -> None:
    from webapp.main import warn_about_proxy_setup

    with caplog.at_level(logging.WARNING, logger="webapp.main"):
        warn_about_proxy_setup(Settings(), {"VERCEL": "1"})
        warn_about_proxy_setup(Settings(trusted_ip_header="x-real-ip"), {"VERCEL": "1"})
        warn_about_proxy_setup(Settings(), {})  # not on Vercel
    assert len(caplog.records) == 1
    assert "TRUSTED_IP_HEADER=x-real-ip" in caplog.records[0].getMessage()


def test_warns_when_mixed_algorithms_turn_batching_off(caplog: pytest.LogCaptureFixture) -> None:
    from webapp.main import warn_about_batching

    def redis(**overrides: Any) -> Settings:
        return Settings(backend=Backend.REDIS, redis_url="redis://x:1/0", **overrides)

    fixed = Algorithm.FIXED_WINDOW
    with caplog.at_level(logging.WARNING, logger="webapp.main"):
        warn_about_batching(redis())  # one algorithm: batched
        warn_about_batching(redis(redis_batch=False, ip_algorithm=fixed))  # asked for none
        warn_about_batching(Settings(ip_algorithm=fixed))  # memory: nothing to batch
        warn_about_batching(redis(ip_algorithm=fixed))
    assert len(caplog.records) == 1
    assert "ip limit uses fixed_window and the user limit token_bucket" in caplog.text


def test_memory_cap_applies_to_the_app_and_shows_in_metrics() -> None:
    c = TestClient(create_app(Settings(memory_max_keys=2, trusted_ip_header="x-real-ip")))
    for n in range(4):
        c.get("/api/hello", headers={"x-real-ip": f"203.0.113.{n}"})
    text = c.get("/api/metrics").text
    assert "ratelimit_memory_keys 2" in text
    assert "# TYPE ratelimit_memory_evictions_total counter" in text
    assert "ratelimit_memory_evictions_total 2" in text


def test_a_request_bigger_than_the_whole_limit_says_it_can_never_succeed() -> None:
    c = client(user_limit=3)  # /api/report costs 5
    response = c.get("/api/report", headers={"x-real-ip": "203.0.113.70", "x-user-id": "big"})
    assert response.status_code == 429
    assert "Retry-After" not in response.headers
    body = response.json()
    assert body["error"] == "cost_exceeds_limit"
    assert (body["policy"], body["cost"], body["limit"]) == ("user", 5, 3)
    assert "never succeed" in body["detail"]


def admin_client(**limits: int) -> TestClient:
    settings = Settings(
        admin_token="adm1n",
        trusted_ip_header="x-real-ip",
        user_limit=LimitSpec(limits.get("user", 2), 60),
        ip_limit=LimitSpec(limits.get("ip", 100), 60),
    )
    return TestClient(create_app(settings))


AUTH = {"authorization": "Bearer adm1n"}


def test_admin_reset_unblocks_a_user() -> None:
    c = admin_client(user=2)
    assert [get(c, user="cust") for _ in range(3)] == [200, 200, 429]
    response = c.post("/api/admin/reset", json={"scope": "user", "subject": "cust"}, headers=AUTH)
    assert response.json() == {"reset": ["user"], "scope": "user", "subject": "cust"}
    assert get(c, user="cust") == 200


def test_admin_reset_of_an_ipv6_address_clears_its_64() -> None:
    c = admin_client(ip=1)
    assert get(c, user=None, ip="2001:db8:9::1") == 200
    assert get(c, user=None, ip="2001:db8:9::2") == 429  # same /64
    body = {"scope": "ip", "subject": "2001:db8:9::abcd"}
    assert c.post("/api/admin/reset", json=body, headers=AUTH).json()["subject"] == (
        "2001:db8:9::/64"
    )
    assert get(c, user=None, ip="2001:db8:9::1") == 200


@pytest.mark.parametrize(
    ("scope", "subject"),
    [("ip", "1.2.3"), ("ip", "alice"), ("ip", "10.0.0.0/8"), ("user", "alice bob")],
)
def test_admin_reset_refuses_a_subject_that_cannot_be_a_key(scope: str, subject: str) -> None:
    body = {"scope": scope, "subject": subject}
    response = admin_client().post("/api/admin/reset", json=body, headers=AUTH)
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_subject"


def test_admin_reset_takes_the_64_as_shown_in_limited_as() -> None:
    c = admin_client(ip=1)
    assert get(c, user=None, ip="2001:db8:9::1") == 200
    limited_as = "2001:db8:9::/64"
    body = {"scope": "ip", "subject": limited_as}
    assert c.post("/api/admin/reset", json=body, headers=AUTH).json()["subject"] == limited_as
    assert get(c, user=None, ip="2001:db8:9::1") == 200


def test_admin_reset_needs_the_token_and_is_off_by_default() -> None:
    c = admin_client()
    body = {"scope": "user", "subject": "x"}
    assert c.post("/api/admin/reset", json=body).status_code == 401
    assert (
        c.post("/api/admin/reset", json=body, headers={"authorization": "Bearer no"}).status_code
        == 401
    )
    assert (
        c.post(
            "/api/admin/reset", json={"scope": "planet", "subject": "x"}, headers=AUTH
        ).status_code
        == 422
    )
    assert client().post("/api/admin/reset", json=body, headers=AUTH).status_code == 404


def test_cors_exposes_the_rate_limit_headers_to_allowed_origins() -> None:
    c = TestClient(create_app(Settings(cors_origins=("https://app.example.com",))))
    origin = {"origin": "https://app.example.com"}
    response = c.get("/api/hello", headers=origin)
    assert response.headers["access-control-allow-origin"] == "https://app.example.com"
    exposed = response.headers["access-control-expose-headers"]
    for name in ("RateLimit-Remaining", "Retry-After", "X-Request-ID"):
        assert name in exposed
    preflight = c.options(
        "/api/hello",
        headers={
            **origin,
            "access-control-request-method": "GET",
            "access-control-request-headers": "x-user-id",
        },
    )
    assert preflight.status_code == 200
    other = c.get("/api/hello", headers={"origin": "https://evil.example"})
    assert "access-control-allow-origin" not in other.headers


def test_no_cors_headers_unless_configured() -> None:
    response = client().get("/api/hello", headers={"origin": "https://app.example.com"})
    assert "access-control-allow-origin" not in response.headers


def test_openapi_documents_the_400_for_a_bad_user_id() -> None:
    responses = client().get("/openapi.json").json()["paths"]["/api/report"]["get"]["responses"]
    example = responses["400"]["content"]["application/problem+json"]["example"]
    assert example["error"] == "invalid_user_id"


def test_openapi_lets_you_send_a_user_id() -> None:
    paths = client().get("/openapi.json").json()["paths"]
    for path in ("/api/hello", "/api/report"):
        (param,) = paths[path]["get"]["parameters"]
        assert (param["name"], param["in"]) == ("X-User-Id", "header")
        assert param["schema"]["pattern"] == identity.USER_ID_PATTERN


def test_openapi_documents_the_metrics_401() -> None:
    metrics = client().get("/openapi.json").json()["paths"]["/api/metrics"]["get"]
    assert "application/problem+json" in metrics["responses"]["401"]["content"]


def test_openapi_describes_the_response_bodies() -> None:
    schema = client().get("/openapi.json").json()
    ok = schema["paths"]["/api/hello"]["get"]["responses"]["200"]["content"]["application/json"]
    assert ok["schema"] == {"$ref": "#/components/schemas/Hello"}
    hello = schema["components"]["schemas"]["Hello"]
    assert {"ip", "limited_as", "user", "limits"} <= set(hello["properties"])
    assert "Ready" in schema["components"]["schemas"] and "Info" in schema["components"]["schemas"]


def test_limited_responses_are_never_cached() -> None:
    c = client(user_limit=1)
    assert get(c) == 200
    ok = c.get("/api/hello", headers={"x-real-ip": "203.0.113.1", "x-user-id": "other"})
    blocked = c.get("/api/hello", headers={"x-real-ip": "203.0.113.1", "x-user-id": "alice"})
    assert ok.headers["Cache-Control"] == "no-store"
    assert blocked.status_code == 429 and blocked.headers["Cache-Control"] == "no-store"
    assert "s-maxage" in c.get("/api/simulate").headers["Cache-Control"]  # still cacheable


def test_health_checks_answer_head_too() -> None:
    c = client()
    for path in ("/api/health", "/api/ready"):
        response = c.head(path)
        assert response.status_code == 200, path
        assert response.content == b""


def test_endpoints_are_grouped_in_the_docs() -> None:
    schema = client().get("/openapi.json").json()
    assert schema["paths"]["/api/hello"]["get"]["tags"] == ["limited"]
    assert schema["paths"]["/api/ready"]["get"]["tags"] == ["operations"]
    assert {t["name"] for t in schema["tags"]} == {"limited", "operations", "demo page"}
    assert "Retry-After" in schema["info"]["description"]


def test_openapi_operation_ids_are_unique() -> None:
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")  # FastAPI warns on duplicate operation ids
        schema = client().get("/openapi.json").json()
    ids = [op["operationId"] for path in schema["paths"].values() for op in path.values()]
    assert len(ids) == len(set(ids))


def test_invalid_input_is_a_problem_document_too() -> None:
    response = TestClient(create_app(Settings())).get("/api/simulate?scenario=nope")
    assert response.status_code == 422
    assert response.headers["Content-Type"] == "application/problem+json"
    body = response.json()
    assert body["type"] == "/problems/invalid-request"
    assert body["errors"][0]["loc"] == ["query", "scenario"]
    # and /docs says so, instead of FastAPI's default {"detail": [...]} shape
    schema = TestClient(create_app(Settings())).get("/openapi.json").json()
    documented = schema["paths"]["/api/simulate"]["get"]["responses"]["422"]
    assert "application/problem+json" in documented["content"]


def test_unknown_paths_and_methods_are_problem_documents() -> None:
    c = TestClient(create_app(Settings()))
    missing = c.get("/api/nope")
    assert missing.status_code == 404
    assert missing.headers["Content-Type"] == "application/problem+json"
    assert missing.json()["type"] == "/problems/not-found"
    wrong = c.post("/api/hello")
    assert wrong.status_code == 405
    assert wrong.json()["error"] == "method_not_allowed"
    assert wrong.headers["Allow"] == "GET"  # still says what would work


def test_a_bug_is_a_500_problem_document_with_the_request_id(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = create_app(Settings())

    def broken(identity: object, weight: int = 1) -> object:
        raise RuntimeError("secret internals")

    monkeypatch.setattr(app.state.service, "check", broken)
    with caplog.at_level(logging.ERROR, logger="webapp.main"):
        response = TestClient(app).get("/api/hello", headers={"x-request-id": "bug-123"})
    assert response.status_code == 500
    assert response.headers["Content-Type"] == "application/problem+json"
    assert response.headers["X-Request-ID"] == "bug-123"
    body = response.json()
    assert (body["error"], body["request_id"]) == ("internal_error", "bug-123")
    assert "secret internals" not in response.text  # no internals to the client
    (record,) = caplog.records
    assert record.request_id == "bug-123"  # type: ignore[attr-defined]  # same id in the log
    assert record.exc_info is not None  # with the traceback


def test_error_bodies_carry_the_request_id() -> None:
    c = client(user_limit=1)
    get(c)
    limited = c.get("/api/hello", headers={"x-user-id": "alice", "x-request-id": "abc-1"})
    assert limited.status_code == 429
    assert limited.json()["request_id"] == limited.headers["X-Request-ID"] == "abc-1"
    missing = c.get("/api/nope")
    assert missing.json()["request_id"] == missing.headers["X-Request-ID"]


def test_every_problem_type_leads_to_an_explanation() -> None:
    """Every error the code can produce has a page at its type URI."""
    source = "\n".join(
        p.read_text() for p in (Path(__file__).parent.parent / "webapp").glob("*.py")
    )
    produced = set(re.findall(r'Problem\(\s*\d+,\s*"([a-z_]+)"', source))
    produced |= {"not_found", "method_not_allowed"}  # from Starlette's own errors
    assert {"rate_limited", "cost_exceeds_limit", "internal_error"} <= produced
    c = client()
    for error in sorted(produced):
        page = c.get("/problems/" + error.replace("_", "-"))
        assert page.status_code == 200, error
        assert page.headers["Content-Type"].startswith("text/html")
        assert page.headers["Content-Security-Policy"].startswith("default-src 'none'")
    assert c.get("/problems/made-up").status_code == 404


def test_info_says_which_commit_is_running() -> None:
    assert client().get("/api/info").json()["commit"] is None
    built = TestClient(create_app(Settings(commit="274cff9")))
    assert built.get("/api/info").json()["commit"] == "274cff9"
    assert 'commit="274cff9"' in built.get("/api/metrics").text  # and in the build info metric


def test_warns_when_the_allowlist_covers_everything(caplog: pytest.LogCaptureFixture) -> None:
    from webapp.main import warn_about_allowlist

    def allow(*networks: str) -> Settings:
        return Settings(ip_allowlist=tuple(ipaddress.ip_network(n) for n in networks))

    with caplog.at_level(logging.WARNING, logger="webapp.main"):
        warn_about_allowlist(allow("10.0.0.0/8", "2001:db8::/32"))
        warn_about_allowlist(allow("0.0.0.0/0", "::/0"))
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 2
    assert "every IPv4 address" in messages[0] and "every IPv6 address" in messages[1]


def test_startup_line_says_how_it_is_set_up_without_the_password() -> None:
    from webapp.main import describe

    line = describe(
        Settings(
            backend=Backend.REDIS,
            redis_url="rediss://default:hunter2@db.example.com:6380",
            commit="274cff9e1d0b",
            trusted_ip_header="x-real-ip",
        )
    )
    assert "(274cff9)" in line
    assert "redis=rediss://default:***@db.example.com:6380" in line
    assert "hunter2" not in line
    assert "limits=ip 60/1m token_bucket, user 10/10s token_bucket" in line
    assert "trusted_ip_header=x-real-ip" in line


def test_warns_about_tokens_short_enough_to_guess(caplog: pytest.LogCaptureFixture) -> None:
    from webapp.main import warn_about_tokens

    strong = "a" * 64
    with caplog.at_level(logging.WARNING, logger="webapp.main"):
        warn_about_tokens(Settings(admin_token=strong, metrics_token=strong))
        warn_about_tokens(Settings())  # neither set: nothing to guess
        warn_about_tokens(Settings(admin_token="admin123", metrics_token=strong))
    (record,) = caplog.records
    assert record.getMessage().startswith("ADMIN_TOKEN is only 8 characters")
    assert "admin123" not in record.getMessage()


def test_wrong_token_guesses_spend_the_ip_limit() -> None:
    c = admin_client(ip=3)
    body = {"scope": "user", "subject": "x"}
    wrong = {"authorization": "Bearer guess", "x-real-ip": "203.0.113.50"}
    codes = [c.post("/api/admin/reset", json=body, headers=wrong).status_code for _ in range(4)]
    assert codes == [401, 401, 401, 429]  # the fourth guess hits the IP limit
    right = {**AUTH, "x-real-ip": "203.0.113.51"}
    for _ in range(5):  # the right token never spends anything
        assert c.post("/api/admin/reset", json=body, headers=right).status_code == 200
