"""Smoke test the live deployment: is it up, on Redis, and actually limiting?

    python scripts/smoke.py                          # the live site
    python scripts/smoke.py http://127.0.0.1:8000    # or anywhere else
    python scripts/smoke.py --wait-for-commit SHA    # once that commit is live

Standard library only, so it runs anywhere with no install. Exits non-zero and says
what broke. Sends twice the user limit plus a few more requests (about 25 with
the default limits), well inside the per-IP limit.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

DEFAULT_URL = "https://rate-limiter-lac.vercel.app"


class Unreachable(Exception):
    pass


def get(base: str, path: str, headers: dict[str, str] | None = None) -> tuple[int, Any, Any]:
    """One GET. HTTP error statuses are answers, not failures. Connection errors (a
    reset, a DNS hiccup) are retried twice, since one network blip shouldn't page
    anyone; after that it's a real failure."""
    if not base.startswith(("https://", "http://")):
        raise ValueError(f"expected an http(s) URL, got {base!r}")
    request = urllib.request.Request(  # noqa: S310 - scheme checked just above
        base + path, headers={"user-agent": "smoke-test", **(headers or {})}
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            # An HTTPError is also the open response; close it, or the connection leaks
            # (Python 3.14+ reports that as a ResourceWarning).
            with error:
                return error.code, error.headers, error.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            if attempt == 2:
                raise Unreachable(f"{path}: {error}") from error
            time.sleep(2)
    raise AssertionError("unreachable")


def read_limit(text: str) -> tuple[int, float]:
    """``"10/10s"`` -> (10, 10.0). /api/info writes limits as <n>/<amount><unit>."""
    requests, period = text.split("/")
    seconds = {"s": 1, "m": 60, "h": 3600, "d": 86400}[period[-1]]
    return int(requests), float(period[:-1] or 1) * seconds


def main(base: str, backend: str = "redis") -> list[str]:
    """Run every check against ``base``; returns what failed. ``backend`` is the
    limit store the server should be using (production: Redis, shared by every
    instance; on memory each instance would count on its own)."""
    problems: list[str] = []

    def check(ok: bool, what: str) -> None:
        print(("ok    " if ok else "FAIL  ") + what)
        if not ok:
            problems.append(what)

    status, _, _ = get(base, "/api/health")
    check(status == 200, "/api/health answers 200")

    status, _, body = get(base, "/api/ready")
    ready = json.loads(body) if status in {200, 503} else {}
    check(status == 200 and ready.get("ok") is True, f"/api/ready is ok ({ready})")
    check(ready.get("backend") == backend, f"limits are kept in {backend}")
    check(ready.get("breaker") in {None, "closed"}, "circuit breaker is closed")

    status, headers, body = get(base, "/")
    check(status == 200 and "Content-Security-Policy" in headers, "demo page loads with a CSP")

    # Twice the user limit at once, as a fresh user (so earlier runs never matter).
    # The limit comes from /api/info, so changing USER_LIMIT doesn't break this.
    # Sending them one by one wouldn't work: at ~0.6s each, a token bucket refills
    # nearly as fast as they arrive.
    _, _, body = get(base, "/api/info")
    info = json.loads(body)
    limit, period = read_limit(info["limits"]["user"])
    burst = 2 * limit
    user = {"x-user-id": f"smoke-{uuid.uuid4().hex[:10]}"}
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=min(burst, 32)) as pool:
        replies = list(pool.map(lambda _: get(base, "/api/hello", user), range(burst)))
    took = time.monotonic() - started
    codes = sorted(status for status, _, _ in replies)
    allowed = codes.count(200)
    if info["algorithms"]["user"] == "token_bucket":
        most = limit + math.ceil(took * limit / period)  # plus what refilled meanwhile
    else:
        most = burst - 1  # a window edge can let up to 2x through; still some 429s
    check(
        set(codes) <= {200, 429} and limit <= allowed <= most,
        f"user limit holds: {allowed} of {burst} allowed in {took:.1f}s (expected {limit}-{most})",
    )
    blocked = [(headers, body) for status, headers, body in replies if status == 429]
    check(bool(blocked), "some of the burst got a 429")
    if blocked:
        headers, body = blocked[0]
        check("Retry-After" in headers, "the 429 says when to retry")
        check(json.loads(body).get("type") == "/problems/rate-limited", "429 is a problem document")
    return problems


def wait_for_commit(
    base: str,
    commit: str,
    timeout: float = 600,
    every: float = 10,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Wait until the site says it's running ``commit`` (from /api/info). After a push,
    the old build keeps serving until the new one is up; testing before then would
    test the old code and pass or fail for the wrong reason."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            status, _, body = get(base, "/api/info")
            if status == 200 and json.loads(body).get("commit") == commit:
                return True
        except (Unreachable, ValueError):
            pass  # mid-deploy; keep waiting
        if time.monotonic() >= deadline:
            return False
        sleep(every)


def cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("url", nargs="?", default=DEFAULT_URL)
    parser.add_argument(
        "--wait-for-commit", metavar="SHA", help="first wait until the site runs this commit"
    )
    args = parser.parse_args(argv)
    url = args.url.rstrip("/")
    started = time.monotonic()
    if args.wait_for_commit and not wait_for_commit(url, args.wait_for_commit):
        print(f"{url}: FAILED: {args.wait_for_commit[:7]} never went live (10 minutes)")
        return 1
    try:
        failed = main(url)
    except Unreachable as error:
        failed = [f"can't reach the site ({error})"]
    print(
        f"\n{url}: {'FAILED: ' + '; '.join(failed) if failed else 'all good'} "
        f"({time.monotonic() - started:.1f}s)"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
