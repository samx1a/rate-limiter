# Configuration

Everything is set with environment variables (copy `.env.example` to `.env.local` for
local runs). A bad value stops the app at startup with a message naming the variable,
like `RATE_LIMIT_ALGORITHM='leaky': expected one of: ...`, rather than running with a
surprise default. A test checks every variable the code reads is in this table and in
`.env.example`.

| Setting | Default | What it does |
|---------|---------|--------------|
| `RATE_LIMIT_BACKEND` | `redis` if `REDIS_URL` is set, else `memory` | where the counts live |
| `REDIS_URL` | none | Redis connection string (`rediss://` for TLS) |
| `RATE_LIMIT_ALGORITHM` | `token_bucket` | `fixed_window`, `sliding_window`, `sliding_counter` or `token_bucket` |
| `IP_ALGORITHM`, `USER_ALGORITHM` | same as above | use a different algorithm for one limit (Redis batching needs them to match) |
| `IP_LIMIT` | `60/1m` | per-IP limit, written like `10/s`, `100/1m`, `5/30s` or `100/5 minutes` |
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
| `REDIS_BATCH` | `true` | check both limits in one script; a sharded Redis can't, and the app turns it off by itself after the first refusal (`false` skips that try) |
| `BREAKER_THRESHOLD` | `3` | failures in a row before the circuit breaker stops calling Redis |
| `BREAKER_COOLDOWN_MS` | `5000` | how long it waits before letting one request try Redis again |
| `RATE_LIMIT_PREFIX` | `rl` | prefix for Redis keys |
| `RATELIMIT_HEADERS` | `legacy` | `legacy` (RateLimit-Limit/-Remaining/-Reset), `draft` (the newer structured `RateLimit` + `RateLimit-Policy`) or `both` |
| `LOG_FORMAT` | `text` | `json` for one JSON object per line (outage events get `event` and `policy` fields) |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `GIT_COMMIT`, `VERCEL_GIT_COMMIT_SHA` | none | the commit being run, shown in `/api/info`; Vercel sets the second itself, the Dockerfile takes the first as a build argument |

## The ones that matter on a real deploy

- **`REDIS_URL`**: without it every server keeps its own counts, which is only right
  for a single server.
- **`TRUSTED_IP_HEADER`**: behind a proxy or platform (Vercel, a load balancer) the
  connection address is the proxy's. Set this to the header your proxy writes
  (`x-real-ip` on Vercel), or every client shares one IP limit. The app warns on
  Vercel if it's missing.
- **`IP_LIMIT` / `USER_LIMIT`**: written like `10/s`, `100/1m`, `5/30s`, `1000/1h`.
- **`REDIS_BATCH=false`** on a sharded Redis, where one script can't reach both keys.
  The app works that out by itself too, after one refused try.
