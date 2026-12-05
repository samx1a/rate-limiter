# rate-limiter

[![CI](https://github.com/samx1a/rate-limiter/actions/workflows/ci.yml/badge.svg)](https://github.com/samx1a/rate-limiter/actions/workflows/ci.yml)

I wanted to actually understand how rate limiting works instead of just installing a
library, so I built one up step by step. It starts as a dumb counter and ends up as a
FastAPI service that keeps its state in Redis, where every check is a single Lua script
so the limit still holds when there are multiple servers.

**Live demo:** https://rate-limiter-lac.vercel.app
(FastAPI on Vercel, state in Redis Cloud, both in Washington, D.C.)

The demo lets you spam requests until you get a 429, and it also replays the same
traffic through four algorithms side by side so you can see where they differ.

## What's in here

```
ratelimit/
  algorithms/        in-memory limiters, each one fixes a problem with the one before
    counter.py         counts per key forever. just the baseline
    fixed_window.py    resets every N seconds. cheap, but leaks bursts at the edges
    sliding_window.py  looks back exactly N seconds from now
    sliding_counter.py same idea with two counts per key instead of a log
    token_bucket.py    bursts up to a capacity, then refills at a steady rate
  lua/               the same four time-based algorithms as Redis Lua scripts
  redis_limiters.py  Python side of the Redis version, incl. checking several keys at once
  service.py         applies a per-IP limit and a per-user limit to each request
  breaker.py         stops calling Redis while it's down
  metrics.py         counters for /api/metrics
webapp/              FastAPI app, 429s + headers, the demo page
loadtest/            load test tool, closed and open loop (results in docs/LOAD_TEST.md)
bench/               micro-benchmarks for one limit check (docs/BENCHMARKS.md)
examples/client.py   a client that backs off properly when it gets a 429
tests/               358 tests: unit, property-based, Python vs Lua fuzzing, multi-process
docs/                architecture, choosing an algorithm, load tests, benchmarks
PROMPT.md            the spec and checklist I wrote before starting
```

If you want the big picture first, [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) follows
one request through every layer and lists what happens when each piece fails.
[docs/ALGORITHMS.md](docs/ALGORITHMS.md) compares the four algorithms and says when I'd
pick each one.

## The fixed window edge problem

Fixed window splits time into back-to-back windows and counts requests per window. The
catch is that the limit is per *calendar* window, not per any 60 seconds. With 100
requests per minute:

- at 0:59.9 send 100 requests, all allowed (that window isn't full yet)
- at 1:00.0 send 100 more, all allowed (new window, count is back to 0)

That's 200 requests in a tenth of a second, double the limit, and you can do it every
minute. `test_edge_burst_lets_through_twice_the_limit` shows it happening. The sliding
window and token bucket don't have this problem, which is why they exist.

## Token bucket without a background thread

Each key stores two numbers: how many tokens it has and when it last refilled. When a
request comes in, I add `elapsed seconds * refill rate` tokens (capped at the capacity)
and then decide. Nothing runs in between requests, so an idle key costs nothing.

One thing that bit me: adding 0.1 ten times gives `0.9999999999999999`, which would block
a request that should go through. Comparisons use a tiny tolerance for that, and there's
a test that fails without it.

## Thread safety

Each limiter has one lock, held for the whole read, decide, write. The clock is read
inside the lock too, otherwise a thread that grabbed the time earlier could write after
a later one and the sliding window's log would end up out of order.

To test it, 32 threads hit one key 200 times each, with Python's thread switch interval
turned down to 1 microsecond so they interleave as much as possible. Exactly the limit
gets through every time. I also swapped the lock for a no-op to make sure the tests can
actually catch a race: 4 or 5 of them fail on every run without it.

## Forgetting idle keys

At first the in-memory limiters remembered every key they'd ever seen, so one request
from each of a million IPs meant a million entries that never went away. Now each
algorithm knows when a key's state is the same as having no state at all (token bucket
refilled to full, window over, log empty), and those get swept out.

There's no background thread for this either. The sweep runs inside `hit()` whenever
the map has doubled in size since the last sweep, the same trick a growable array
uses, so the cost averages out to O(1) per request. A test pushes 100,000 one-off
clients through and the map never goes past about 2,000 keys.

## The Redis part

With more than one server, each one keeping its own count in memory doesn't work. If
every server does `GET`, decides, then `SET`, two servers can read the same old value at
the same time and both let a request through. So each algorithm is a Lua script that
does the read, the decision and the write in one go. Redis runs a script start to finish
before doing anything else, so nothing can sneak in between.

Some details:

- Scripts run with `EVALSHA` and reload automatically if Redis loses its script cache.
- They use the Redis server's clock (`TIME`) by default, so app servers with slightly
  different clocks still agree on what "now" is. Tests pass their own time instead.
- Every key gets an expiry, so a user who stops sending requests disappears from Redis
  on their own. After a load test with 1,000 users, all 1,000 keys were gone about 11
  seconds later.
- The sliding window gives each request a unique id. Otherwise two requests in the same
  millisecond would count as one.
- To prove it across processes, `test_distributed.py` starts 8 separate Python
  processes (own memory, own connection) that all hammer one key. Together they get
  exactly the limit through. I ran it against the cloud Redis too, not just locally.

**One round trip for both limits.** At first the IP check and the user check were two
separate scripts, so two round trips to Redis, and a request blocked by the user limit
had already spent from the IP limit. Now each algorithm's Lua is split into a
`decide()` that only reads and a `commit()` that writes, and one script checks both
keys and only commits if both have room. The catch is Redis Cluster: a script can only
touch keys on one node, and an IP's key and a user's key usually won't be, so
`REDIS_BATCH=false` goes back to one script per limit.

**If Redis goes down:** each server switches to limiting from its own memory until
Redis is back. That isn't perfect, since with 4 servers a client could get up to 4x the
limit, but it's a lot better than no limit at all. If you turn that off
(`LOCAL_FALLBACK=false`), the service fails open: it logs the problem and lets requests
through. A rate limiter taking the whole site down seemed worse than briefly not
limiting. Set `FAIL_OPEN=false` too if you'd rather return 503.
Redis commands time out after 250 ms, so an outage doesn't make every request hang.
On top of that there's a circuit breaker: after 3 failures in a row it stops calling
Redis and fails instantly, then every 5 seconds lets one request try Redis again to see
if it's back. Without it, every request during an outage would still pay the 250 ms.

## Using the API

`GET /api/metrics` returns counters in the Prometheus text format: allowed and blocked
per policy, how often the Redis fallback kicked in, and a histogram of how long the
limit check takes. The numbers are per server process, so on Vercel each instance has
its own.

`GET /api/health` only says the process is up. `GET /api/ready` also pings Redis and
returns 503 if it can't reach it. I kept them separate on purpose: if a platform
restarts servers based on the health check, a Redis outage shouldn't get every healthy
server restarted.

`GET /api/hello` is rate limited per IP (60 per minute) and per user (10 per 10
seconds, token bucket). The user comes from an `X-User-Id` header. In a real app that
would come from a login token, but a header keeps the demo simple.

`GET /api/report` stands in for an expensive endpoint: each call counts as 5 requests
against both limits. Not every request costs the server the same, so the limiter
shouldn't treat them the same either.

Here's a real response from the live site after using up a user's limit:

```
HTTP/2 429
ratelimit-limit: 10
ratelimit-remaining: 0
ratelimit-reset: 10
ratelimit-policy: 60;w=60;name="ip", 10;w=10;name="user"
retry-after: 1

{"type":"/problems/rate-limited","title":"Too Many Requests","status":429,"detail":"Too many requests. Slow down and retry later.","error":"rate_limited","policy":"user","retry_after":1}
```

Errors use the standard "Problem Details" format (RFC 9457, `application/problem+json`),
so generic HTTP tools know how to read them. `error` is the same thing as `type` but
as a plain code that's easier to switch on.

[`examples/client.py`](examples/client.py) shows how a client should handle this:
wait `Retry-After` seconds plus a bit of random jitter (so a crowd of blocked clients
doesn't all come back in the same millisecond), and back off exponentially on network
errors. Pointed at the demo it goes 10 requests straight through, then about one a
second, without ever surfacing a 429.

The `RateLimit-*` headers follow the IETF draft. They always describe whichever limit
you're closest to hitting. Successful responses get them too, so a client can slow down
before it gets blocked.

For the IP, the app uses the socket address unless you tell it to trust a proxy header.
On Vercel I set `TRUSTED_IP_HEADER=x-real-ip`, since Vercel overwrites that header
itself. Sending a fake `X-Forwarded-For` to the live site doesn't change your IP (I
checked). If you use `X-Forwarded-For` instead, the IP is read from the right end,
because proxies append to it and everything on the left is whatever the client sent.

IPv6 clients are limited per /64 network instead of per address. A home connection or
a cloud server usually gets a whole /64 to itself, which is billions of addresses, so
limiting each address on its own would let someone pick a fresh one for every request.

## Does it actually work

- **Tests:** CI runs them on Python 3.11 to 3.14 against Redis 7, plus Redis 6 and
  Redis 8 (what the live site uses), with ruff, mypy in strict mode and a 90% coverage
  floor. In CI the Redis tests fail instead of skipping if Redis isn't there, so they
  can't quietly not run. The thread safety tests also run on free-threaded Python 3.14
  (no GIL), where taking the lock out made 8 of them fail on every run I tried.
- **Each algorithm keeps its promise on random traffic:** `test_properties.py` has
  Hypothesis generate request patterns and checks things like "the sliding log never
  lets more than the limit into any window" and "waiting retry_after always works".
  This found a real float rounding bug in the sliding log.
- **Python and Lua agree:** every algorithm exists twice. `test_differential.py` runs
  random traffic through both side by side and compares every decision.
- **Works in Docker:** CI builds the image, starts two containers on one Redis, and
  checks they share a limit (five 200s, then 429s).
- **Load tests** (full numbers in [docs/LOAD_TEST.md](docs/LOAD_TEST.md)):

  | Run | Req/s | Errors | Let through / max allowed |
  |-----|-------|--------|---------------------------|
  | In memory, 1 process, 100 users | 3,305 | 0 | 2,900 / 3,000 |
  | Redis, 4 processes, 1 hot user | 2,460 | 0 | 29 / 30 |
  | Redis, 4 processes, 1,000 users | 2,490 | 0 | 29,000 / 30,000 |
  | Live site, 10 clients | 32.5 | 0 | 79 / 80 |
  | Live site again on 0.2.0 | 31.3 | 0 | 79 / 80 |

  There's also an open-loop run that shows what happens past capacity: at a steady
  2,500 req/s the p99 climbs to 7.7 s, while a closed-loop run at the same moment
  reported under 90 ms.

- **Live:** 20 requests sent at the same moment as one user get 10 or 11 through and
  the rest blocked. 10 is the bucket size; the 11th happens when the requests take
  more than a second to all arrive, because the bucket refills 1 token per second in
  the meantime. That's the limiter working, not leaking. Inside the server, the limit
  check (one Redis script for both limits) takes about 1 ms (it reports this in a
  `Server-Timing` header).

## Using it as a library

The limiters don't need FastAPI. Everything is importable from `ratelimit`:

```python
from ratelimit import FakeClock, LimitSpec, TokenBucket, build_limiter

clock = FakeClock()  # leave it out to use real time
limiter = TokenBucket(capacity=3, refill_rate=1.0, clock=clock)  # bursts of 3, then 1/s

print([limiter.hit("alice").allowed for _ in range(4)])  # [True, True, True, False]
blocked = limiter.hit("alice")
print(blocked.retry_after)  # 1.0 (seconds until one token is back)
clock.advance(blocked.retry_after)
print(limiter.hit("alice").allowed)  # True

# or pick the algorithm by name, with the limit written like the settings
login = build_limiter("sliding_window", LimitSpec(5, 900), clock)  # 5 per 15 minutes
print(login.hit("alice").remaining)  # 4
```

For limits shared between servers, `ratelimit.redis_limiters` has the same algorithms
backed by Redis (`build_redis_limiter(...)` takes the same arguments plus a client).
That code block is run by the tests, so it can't go out of date.

## Running it

You need Python 3.11+ and [uv](https://docs.astral.sh/uv/). Redis is optional.

```bash
uv sync --extra dev
uv run uvicorn webapp.main:app --reload        # http://127.0.0.1:8000, in-memory
uv run pytest                                  # Redis tests skip if no Redis

# with Redis
redis-server --port 6399 --save ""
REDIS_URL=redis://127.0.0.1:6399/0 uv run uvicorn webapp.main:app --reload
REDIS_URL=redis://127.0.0.1:6399/0 uv run pytest
```

Or use the Makefile: `make redis` starts a throwaway Redis, `make check` runs what CI
runs, and `make` lists the rest. `make up` (or `docker compose up --build`) starts two
app servers sharing one Redis on ports 8001 and 8002, so you can watch them share a
limit.

| Setting | Default | What it does |
|---------|---------|--------------|
| `RATE_LIMIT_BACKEND` | `redis` if `REDIS_URL` is set, else `memory` | where the counts live |
| `REDIS_URL` | none | Redis connection string (`rediss://` for TLS) |
| `RATE_LIMIT_ALGORITHM` | `token_bucket` | `fixed_window`, `sliding_window`, `sliding_counter` or `token_bucket` |
| `IP_ALGORITHM`, `USER_ALGORITHM` | same as above | use a different algorithm for one limit (Redis batching needs them to match) |
| `IP_LIMIT` | `60/1m` | per-IP limit, written like `10/s`, `100/1m`, `5/30s` |
| `USER_LIMIT` | `10/10s` | per-user limit |
| `TRUSTED_IP_HEADER` | none | proxy header to read the client IP from (`x-real-ip` on Vercel) |
| `TRUSTED_PROXY_HOPS` | `1` | how many of your proxies append to that header; the client IP is that many entries from the right |
| `CORS_ORIGINS` | none | browser origins allowed to call the API cross-site; the RateLimit headers are exposed to them |
| `IP_ALLOWLIST` | none | IPs or CIDR ranges that skip limiting, e.g. `10.0.0.0/8, 192.0.2.7` |
| `ADMIN_TOKEN` | none | if set, enables `POST /api/admin/reset` (with `Authorization: Bearer <token>`) |
| `METRICS_TOKEN` | none | if set, `/api/metrics` needs `Authorization: Bearer <token>` |
| `MEMORY_MAX_KEYS` | `100000` | most keys each in-memory limiter keeps; least recently used are dropped past it |
| `LOCAL_FALLBACK` | `true` | when Redis is unreachable, limit per server from memory |
| `FAIL_OPEN` | `true` | with no local fallback, allow requests when Redis is unreachable |
| `REDIS_TIMEOUT_MS` | `250` | per-command Redis timeout |
| `REDIS_MAX_CONNECTIONS` | `10` | connection pool size per server process |
| `REDIS_BATCH` | `true` | check both limits in one script (turn off on Redis Cluster) |
| `BREAKER_THRESHOLD` | `3` | failures in a row before the circuit breaker stops calling Redis |
| `BREAKER_COOLDOWN_MS` | `5000` | how long it waits before letting one request try Redis again |
| `RATE_LIMIT_PREFIX` | `rl` | prefix for Redis keys |
| `RATELIMIT_HEADERS` | `legacy` | `legacy` (RateLimit-Limit/-Remaining/-Reset), `draft` (the newer structured `RateLimit` + `RateLimit-Policy`) or `both` |
| `LOG_FORMAT` | `text` | `json` for one JSON object per line (outage events get `event` and `policy` fields) |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |

## What I'd change at a bigger scale

- **Sliding window memory.** The sliding log stores one entry per allowed request, so a
  limit like 100,000 per hour means up to 100,000 entries per user. That's why I added
  the sliding window counter (`RATE_LIMIT_ALGORITHM=sliding_counter`): two numbers per
  key, and it estimates the last N seconds by weighting the previous window by how much
  of it is still in view. It can be a bit off when traffic is bunched up, but memory
  stays flat no matter how big the limit is.
- **Hot keys.** One very busy key always lands on one Redis shard. Past that point you'd
  want a small local allowance per server that syncs with Redis now and then, which
  trades a bit of accuracy for far fewer calls.
