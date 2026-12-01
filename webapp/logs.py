"""Logging setup: readable text by default, one JSON object per line on request.

Log platforms (Vercel, Datadog, CloudWatch, ...) can filter and graph JSON fields, so
in production ``LOG_FORMAT=json`` turns

    rate limit store for 'user' unavailable (...); limiting from local memory

into

    {"time": "...", "level": "WARNING", "logger": "ratelimit.service",
     "message": "rate limit store for 'user' unavailable (...); ...",
     "policy": "user", "event": "store_down"}

Anything passed as ``extra={...}`` to a log call becomes a field.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime

# The current request's id, so every log line during that request can carry it.
request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

# Accept the caller's id only if it looks like an id: no newlines or quotes that could
# forge log lines, and short enough not to bloat every line.
_VALID_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def pick_request_id(incoming: str | None) -> str:
    if incoming and _VALID_ID.fullmatch(incoming):
        return incoming
    return uuid.uuid4().hex


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        current = request_id.get()
        if current is not None and not hasattr(record, "request_id"):
            record.request_id = current
        return True


# Attributes every LogRecord has; anything else came from extra={...}.
_STANDARD = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in _STANDARD and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure(fmt: str = "text", level: str = "INFO") -> None:
    """Set up the root handler once. Safe to call again (replaces our handler)."""
    handler = logging.StreamHandler()
    handler.set_name("ratelimit")
    handler.addFilter(RequestIdFilter())
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers = [h for h in root.handlers if h.get_name() != "ratelimit"]
    root.addHandler(handler)
    root.setLevel(level)
