"""Opt-in structured logging helpers for the ``taiyiagent`` logger namespace.

The library never configures logging on its own. Call :func:`setup_json_logging`
from application code (or rely on the Worker CLI, which calls it explicitly) to
route every ``taiyiagent`` log record to a stream as one JSON object per line.
Only the ``taiyiagent`` logger is touched; the root logger and other libraries'
loggers are left alone.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import TextIO

from .errors import ConfigurationError, redact

_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

_STRING_FIELDS = ("session_id", "run_id", "tool_name")


class JsonLogFormatter(logging.Formatter):
    """Render a log record as a single redacted JSON line.

    Always emits ``timestamp`` (UTC ISO-8601, milliseconds), ``level``,
    ``logger`` and ``message``; adds ``exception`` when the record carries one.
    The optional context fields ``session_id``, ``run_id``, ``tool_name`` and
    ``duration_ms`` are emitted only when supplied via ``logging``'s ``extra=``.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        for field in _STRING_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = str(value)
        duration = getattr(record, "duration_ms", None)
        if isinstance(duration, int | float) and not isinstance(duration, bool):
            payload["duration_ms"] = duration
        if record.exc_info is not None:
            payload["exception"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


class RedactingFormatter(logging.Formatter):
    """Plain-text formatter that redacts the message and exception text.

    Drop-in replacement for ``logging.Formatter`` for callers that keep a
    text handler on the ``taiyiagent`` namespace; exception tracebacks pass
    through :func:`~taiyiagent.errors.redact` before being rendered (Q13/L5).
    The library never installs it automatically — attach it explicitly.
    """

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        if record.exc_info is not None:
            text = text.replace(
                self.formatException(record.exc_info),
                redact(self.formatException(record.exc_info)),
            )
        return redact(text)


def setup_json_logging(level: str | int = "INFO", stream: TextIO | None = None) -> None:
    """Route every ``taiyiagent`` log record to ``stream`` as JSON lines.

    Sets the namespace logger's level, disables propagation and replaces its
    existing handlers. ``level`` accepts a case-insensitive name (``DEBUG`` …
    ``CRITICAL``) or a numeric ``logging`` level; unknown names raise
    :class:`~taiyiagent.ConfigurationError`. ``stream`` defaults to
    ``sys.stdout``. This function must only be called explicitly by the
    embedding application or the Worker CLI — never by library code paths.
    """
    if isinstance(level, str):
        numeric = _LEVELS.get(level.strip().upper())
        if numeric is None:
            raise ConfigurationError(f"Unsupported log level: {level}")
    else:
        numeric = level
    logger = logging.getLogger("taiyiagent")
    logger.setLevel(numeric)
    logger.propagate = False
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(JsonLogFormatter())
    logger.addHandler(handler)
