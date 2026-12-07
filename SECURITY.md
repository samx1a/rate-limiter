# Security

## Reporting a problem

Please don't open a public issue for a security problem. Use GitHub's private
reporting instead: the **Security** tab, then **Report a vulnerability**. I'll reply
there.

## What this protects against, and what it doesn't

A rate limiter is only as good as its idea of who the client is, so most of the
thinking here is about that.

| Attack | What happens |
|--------|--------------|
| Faking your IP with `X-Forwarded-For` | Ignored unless `TRUSTED_IP_HEADER` is set. When it is, the IP is read from the right end, the part your own proxies wrote, not the left end the client controls. |
| Rotating through IPv6 addresses | Limited per /64 network, since one connection usually owns a whole /64. |
| Sending a malformed `X-User-Id` to skip the user limit | Still counts against the IP limit, then 400. |
| Flooding with millions of distinct clients | Redis keys expire on their own; in memory, idle keys are swept and `MEMORY_MAX_KEYS` is a hard cap. |
| Racing many servers on one key | Every check is one atomic Lua script, so the limit holds across servers (tested with 8 processes). |
| Injecting script or style into the demo page | The CSP allows exactly one script and one style block, by hash. Nothing inline, nothing from elsewhere. |
| Forging log lines through `X-Request-ID` | Only short ids made of safe characters are echoed; anything else is replaced. |
| Guessing `METRICS_TOKEN` / `ADMIN_TOKEN` | Compared in constant time, so timing gives nothing away. Each wrong guess spends from the caller's IP limit, so one address gets `IP_LIMIT` tries; the app also warns at startup if a token is under 32 characters, since many addresses get many tries. |

Things that are **not** protected, on purpose or because they're out of scope:

- **The user id is a plain header.** That keeps the demo easy to try. In a real app the
  user would come from a verified session or token; as it is, anyone can claim any
  user id (they're still held to the per-IP limit).
- **During a Redis outage, each server limits on its own** (`LOCAL_FALLBACK`), so a
  client spread across N servers can get up to N times the limit. The alternative is
  no limiting (`FAIL_OPEN`) or refusing everything (503); I picked the middle.
- **Under a flood big enough to hit `MEMORY_MAX_KEYS`,** the least recently used keys are
  forgotten, so a client that was limited can get a fresh limit. Bounded memory
  seemed worth more than strictness at that point.
- **Not a DDoS defense.** It keeps one client from hogging the API. A real flood needs
  to be stopped before it reaches the app (a CDN or the platform's protection).

## Keeping it that way

CodeQL and ruff's security rules run in CI, Dependabot keeps dependencies current,
GitHub Actions are pinned to commit SHAs, and secrets (the Redis password, tokens)
stay out of logs and `repr()`.
