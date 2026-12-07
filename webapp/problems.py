"""Error responses as RFC 9457 "Problem Details" (application/problem+json).

A standard shape means generic HTTP clients, API gateways and docs tools understand
our errors without custom parsing:

    HTTP/1.1 429 Too Many Requests
    Content-Type: application/problem+json
    Retry-After: 2

    {"type": "/problems/rate-limited", "title": "Too Many Requests", "status": 429,
     "detail": "Too many requests. Slow down and retry later.",
     "error": "rate_limited", "policy": "user", "retry_after": 2}

``type`` says which kind of problem it is; ``error`` is the same thing as a plain code,
kept because it's easier to switch on. Extra fields carry the specifics.
"""

from __future__ import annotations

import html
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from webapp.logs import request_id

MEDIA_TYPE = "application/problem+json"


class Problem(Exception):
    def __init__(
        self,
        status: int,
        error: str,
        detail: str,
        *,
        headers: dict[str, str] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.error = error
        self.detail = detail
        self.headers = headers or {}
        self.extra = extra

    def body(self) -> dict[str, Any]:
        body = {
            "type": "/problems/" + self.error.replace("_", "-"),
            "title": HTTPStatus(self.status).phrase,
            "status": self.status,
            "detail": self.detail,
            "error": self.error,
            **self.extra,
        }
        # The same id as the X-Request-ID header and this request's log lines. People
        # paste error bodies into bug reports far more often than headers.
        rid = request_id.get()
        if rid is not None:
            body.setdefault("request_id", rid)
        return body


# What each problem "type" means and what to do about it. RFC 9457 says a type URI
# should lead to human-readable documentation, so /problems/<type> serves these.
EXPLANATIONS = {
    "rate_limited": (
        "You went over a rate limit.",
        "Wait the number of seconds in Retry-After (or retry_after in the body), then try "
        "again. Retrying sooner just gets another 429.",
    ),
    "cost_exceeds_limit": (
        "This request costs more than the whole limit allows at once.",
        "It can never succeed, however long you wait, so don't retry it.",
    ),
    "invalid_user_id": (
        "X-User-Id isn't 1-64 letters, digits, '_', '.', '@' or '-'.",
        "Fix the header or leave it out. The request still counted against your IP limit.",
    ),
    "limiter_unavailable": (
        "The rate limit store is down, and this server is set to refuse requests then.",
        "Retry after the number of seconds in Retry-After.",
    ),
    "unauthorized": (
        "This endpoint needs a bearer token, and it was missing or wrong.",
        "Send Authorization: Bearer <token>.",
    ),
    "invalid_request": (
        "A query parameter or body field is wrong.",
        "The errors list in the body says which one and why.",
    ),
    "invalid_subject": (
        "An admin reset named an IP or user that can't be a key.",
        "Use an IP address, the /64 shown in limited_as, or a valid user id.",
    ),
    "not_found": ("There's no endpoint at this path.", "See /docs for the endpoints."),
    "method_not_allowed": (
        "This endpoint doesn't take that HTTP method.",
        "The Allow header lists the methods it does take.",
    ),
    "internal_error": (
        "A bug on the server.",
        "Retry later, and quote the request_id if you report it.",
    ),
}


def explanation_page(slug: str) -> str | None:
    """The HTML page for ``/problems/<slug>``, or None if there's no such type."""
    found = EXPLANATIONS.get(slug.replace("-", "_"))
    if found is None:
        return None
    what, todo = (html.escape(text) for text in found)
    name = html.escape(slug)
    return (
        f"<!doctype html><meta charset=utf-8><title>{name}</title>"
        f"<h1>{name}</h1><p>{what}</p><p>{todo}</p>"
        '<p><a href="/docs">API docs</a></p>'
    )


def problem_response(problem: Problem) -> JSONResponse:
    return JSONResponse(
        problem.body(), status_code=problem.status, headers=problem.headers, media_type=MEDIA_TYPE
    )


def install(app: FastAPI) -> None:
    @app.exception_handler(Problem)
    async def handle_problem(request: Request, problem: Problem) -> JSONResponse:
        return problem_response(problem)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # 404 for an unknown path, 405 for the wrong method (its Allow header is kept).
        error = HTTPStatus(exc.status_code).phrase.lower().replace(" ", "_")
        return problem_response(
            Problem(exc.status_code, error, str(exc.detail), headers=dict(exc.headers or {}))
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's own 422 is a different shape ({"detail": [...]}), so a client would
        # need two error parsers. Same list of what's wrong, in the same envelope.
        errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return problem_response(
            Problem(422, "invalid_request", "Some of the request is invalid.", errors=errors)
        )


def openapi_example(problem: Problem) -> dict[str, Any]:
    """For ``responses=`` in route decorators, so /docs shows the real shape."""
    body = problem.body()
    body.setdefault("request_id", "5b0d3c1e9a2f4e7c8d6b1a0f3e2d4c5b")  # set per request
    return {MEDIA_TYPE: {"example": body}}
