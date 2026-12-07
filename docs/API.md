# API

Run the server and open `/docs` for the interactive version of this page.

## Limited endpoints

| Endpoint | Costs | Notes |
|----------|-------|-------|
| `GET /api/hello` | 1 | returns who you are and the state of every limit that was checked |
| `GET /api/report` | 5 | stands in for an expensive endpoint |

Both are limited per IP and, if you send `X-User-Id`, per user. The body lists every
limit, while the headers describe only the one you're closest to hitting:

```json
{"message": "hello", "ip": "203.0.113.7", "limited_as": "203.0.113.7", "user": "alice",
 "limits": {"ip": {"limit": 60, "remaining": 59, "reset_after": 1.0},
            "user": {"limit": 10, "remaining": 9, "reset_after": 1.0}}}
```

`limited_as` is what the IP limit is keyed on: the address itself, or its /64 for IPv6.

## Headers

On every response from a limited endpoint:

| Header | Meaning |
|--------|---------|
| `RateLimit-Limit` | requests allowed by the limit you're closest to |
| `RateLimit-Remaining` | requests left on it right now |
| `RateLimit-Reset` | seconds until it's fully back |
| `RateLimit-Policy` | every limit, e.g. `60;w=60;name="ip", 10;w=10;name="user"` |
| `Retry-After` | on a 429: seconds to wait |
| `Server-Timing` | `ratelimit;dur=0.98` is how long the check took; `desc="degraded"` means Redis was down and the local fallback decided |
| `X-Request-ID` | the id on this request's log lines (yours, if you sent a sane one) |
| `Cache-Control: no-store` | each answer is a fresh decision |

`RATELIMIT_HEADERS=draft` sends the newer draft's structured fields instead,
`RateLimit: "user";r=9;t=1` and `RateLimit-Policy: "ip";q=60;w=60, "user";q=10;w=10`, and
`both` sends both sets. With `CORS_ORIGINS` set, all of these are exposed to browser
apps on those origins (browsers hide them otherwise).

## Errors

Errors are RFC 9457 Problem Details (`application/problem+json`). Each `type`, like
`/problems/rate-limited`, is a page saying what the error means and what to do. `error` is the same
as `type`, as a plain code. Every one has a `request_id`, the same as the `X-Request-ID`
header and the id on that request's log lines; quote it when reporting a problem.

| Status | `error` | When |
|--------|---------|------|
| 429 | `rate_limited` | over a limit; wait `Retry-After` |
| 429 | `cost_exceeds_limit` | this request costs more than the whole limit; don't retry |
| 422 | `invalid_request` | a query parameter or body field is wrong; `errors` says which |
| 400 | `invalid_user_id` | `X-User-Id` isn't 1-64 of letters, digits, `_.@-` (still counts against the IP limit) |
| 503 | `limiter_unavailable` | Redis is down, no local fallback, and `FAIL_OPEN=false` |
| 404, 405 | `not_found`, `method_not_allowed` | no such path, or the wrong method for it (`Allow` lists the right ones) |
| 401 | `unauthorized` | missing or wrong bearer token on metrics or admin |

## Who you are

- **IP:** the connection address, unless `TRUSTED_IP_HEADER` names a header your proxy
  writes. Proxies append to `X-Forwarded-For`, so it's read from the right
  (`TRUSTED_PROXY_HOPS` entries in): the left end is whatever the client sent.
  Sending a fake `X-Forwarded-For` to the live site doesn't change your IP.
  A port after the address (`203.0.113.9:51234`, `[2001:db8::1]:443`), which some load
  balancers add, is dropped.
- **IPv6** is limited per /64, since a home connection or a VM usually owns a whole /64.
- **User:** the `X-User-Id` header. A real app would take it from a verified login;
  a header keeps the demo easy to poke at.
- `IP_ALLOWLIST` ranges skip limiting entirely.

## Operations

| Endpoint | What it's for |
|----------|---------------|
| `GET /api/health` | the process is up. Never touches Redis, so a Redis outage can't get healthy servers restarted. `HEAD` works too. |
| `GET /api/ready` | can this server reach Redis right now: ping time and the circuit breaker's state, 503 if not. `HEAD` works too. |
| `GET /api/metrics` | Prometheus text: decisions per policy, fallbacks, the breaker (open now, and how often it has opened), keys in memory, check latency. Per process. Needs `METRICS_TOKEN` as a bearer token if that's set. |
| `GET /api/info` | version, backend, algorithms, limits, outage behaviour |
| `POST /api/admin/reset` | `{"scope": "user", "subject": "alice"}` clears that usage everywhere. For `"ip"` the subject is an address or the /64 from `limited_as`; anything that can't be a key is a 422 rather than a reset that silently does nothing. Only exists with `ADMIN_TOKEN` set, and needs it as a bearer token. |
| `GET /api/simulate` | the demo page's algorithm comparison; cacheable |
