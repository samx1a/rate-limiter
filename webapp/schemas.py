"""Response shapes, so /docs shows what each endpoint returns instead of "object".

FastAPI also checks every response against these, so a typo'd key in a handler fails
the tests instead of quietly reaching clients.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class Health(BaseModel):
    ok: bool


class Ready(BaseModel):
    ok: bool
    backend: str = Field(examples=["redis"])
    ping_ms: float | None = Field(None, description="Redis round trip, when reachable")
    breaker: str | None = Field(None, examples=["closed"], description="circuit breaker state")
    error: str | None = Field(None, description="why Redis is unreachable (with a 503)")


class LimitState(BaseModel):
    limit: int
    remaining: int
    reset_after: float | None = Field(description="seconds until the full limit is back")


class Hello(BaseModel):
    message: str
    ip: str = Field(description="the client's address")
    limited_as: str = Field(description="what the IP limit is keyed on (the /64 for IPv6)")
    user: str | None
    limits: dict[str, LimitState] = Field(
        description="every limit that was checked; the headers only show the closest one"
    )


class Report(BaseModel):
    message: str
    cost: int
    limits: dict[str, LimitState]


class Info(BaseModel):
    version: str
    commit: str | None = Field(
        description="The git commit this build came from, if the build said",
        examples=["274cff9e1d0b3a6f8c2e5d7b9a1c3e5f7b9d1f3a"],
    )
    backend: str
    algorithm: str
    limits: dict[str, str] = Field(examples=[{"ip": "60/1m", "user": "10/10s"}])
    algorithms: dict[str, str]
    redis_batch: bool
    local_fallback: bool
    fail_open: bool
