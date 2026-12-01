import json
import logging

import pytest

from webapp.logs import JsonFormatter, configure
from webapp.settings import ConfigError, Settings


def record(**extra: object) -> logging.LogRecord:
    rec = logging.makeLogRecord(
        {
            "name": "ratelimit.service",
            "levelname": "WARNING",
            "msg": "store %r down",
            "args": ("ip",),
        }
    )
    for key, value in extra.items():
        setattr(rec, key, value)
    return rec


def test_json_lines_carry_message_and_extra_fields() -> None:
    line = JsonFormatter().format(record(event="store_down", policy="ip"))
    entry = json.loads(line)
    assert entry["message"] == "store 'ip' down"
    assert entry["level"] == "WARNING" and entry["logger"] == "ratelimit.service"
    assert entry["event"] == "store_down" and entry["policy"] == "ip"
    assert "args" not in entry and "msg" not in entry  # standard attributes stay out


def test_exceptions_are_included() -> None:
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        import sys

        rec = record()
        rec.exc_info = sys.exc_info()
    assert "RuntimeError: boom" in json.loads(JsonFormatter().format(rec))["exception"]


def test_configure_replaces_its_own_handler() -> None:
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        configure("json")
        configure("json")
        ours = [h for h in root.handlers if h.get_name() == "ratelimit"]
        assert len(ours) == 1 and isinstance(ours[0].formatter, JsonFormatter)
    finally:
        root.handlers = before


def test_settings_read_log_options() -> None:
    s = Settings.from_env({"LOG_FORMAT": "JSON", "LOG_LEVEL": "warning"})
    assert (s.log_format, s.log_level) == ("json", "WARNING")
    with pytest.raises(ConfigError, match="LOG_FORMAT='xml': expected one of: text, json"):
        Settings.from_env({"LOG_FORMAT": "xml"})
