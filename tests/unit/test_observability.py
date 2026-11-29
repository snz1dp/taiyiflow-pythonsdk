"""15.3 structured logging helper: opt-in, namespace-scoped, redacted JSON lines."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator

import pytest

from taiyiagent import JsonLogFormatter, setup_json_logging
from taiyiagent.errors import ConfigurationError


@pytest.fixture
def restore_logging() -> Iterator[None]:
    logger = logging.getLogger("taiyiagent")
    saved = (logger.level, logger.propagate, logger.handlers[:])
    yield
    logger.handlers[:] = saved[2]
    logger.setLevel(saved[0])
    logger.propagate = saved[1]


def test_setup_writes_redacted_json_to_given_stream(restore_logging: None) -> None:
    stream = io.StringIO()
    setup_json_logging("debug", stream)
    log = logging.getLogger("taiyiagent.session")
    log.info("open wss://h/x?__TOKEN__=abc123 done")
    log.debug("Authorization: Bearer s3cret")

    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [line["level"] for line in lines] == ["INFO", "DEBUG"]
    assert lines[0]["logger"] == "taiyiagent.session"
    assert lines[0]["message"] == "open wss://h/x?__TOKEN__=*** done"
    assert lines[1]["message"] == "Authorization: Bearer ***"
    assert all("timestamp" in line for line in lines)
    assert all(line["timestamp"].endswith("+00:00") for line in lines)


def test_setup_defaults_to_stdout(
    capsys: pytest.CaptureFixture[str], restore_logging: None
) -> None:
    setup_json_logging()
    logging.getLogger("taiyiagent.worker").info("hello")
    captured = capsys.readouterr()
    assert json.loads(captured.out)["message"] == "hello"
    assert captured.err == ""


def test_setup_is_case_insensitive_and_replaces_handlers(restore_logging: None) -> None:
    first = io.StringIO()
    second = io.StringIO()
    setup_json_logging("  warning ", first)
    setup_json_logging("INFO", second)
    logger = logging.getLogger("taiyiagent")
    assert len(logger.handlers) == 1
    assert logger.propagate is False
    logging.getLogger("taiyiagent.tools").info("only-second")
    assert first.getvalue() == ""
    assert json.loads(second.getvalue())["message"] == "only-second"


def test_setup_accepts_numeric_level(restore_logging: None) -> None:
    stream = io.StringIO()
    setup_json_logging(logging.ERROR, stream)
    log = logging.getLogger("taiyiagent.mcp")
    log.warning("hidden")
    log.error("shown")
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["level"] == "ERROR"


def test_setup_rejects_unknown_level(restore_logging: None) -> None:
    with pytest.raises(ConfigurationError, match="Unsupported log level"):
        setup_json_logging("VERBOSE")


def test_setup_does_not_touch_root_or_foreign_loggers(restore_logging: None) -> None:
    root = logging.getLogger()
    foreign = logging.getLogger("some_other_library")
    root_state = (root.level, root.handlers[:], root.propagate)
    foreign_state = (foreign.level, foreign.handlers[:], foreign.propagate)
    setup_json_logging("INFO", io.StringIO())
    assert (root.level, root.handlers, root.propagate) == root_state
    assert (foreign.level, foreign.handlers, foreign.propagate) == foreign_state


def test_context_fields_only_when_provided(restore_logging: None) -> None:
    stream = io.StringIO()
    setup_json_logging("INFO", stream)
    log = logging.getLogger("taiyiagent.tools")
    log.info("plain")
    log.info(
        "dispatched",
        extra={
            "session_id": "s-1",
            "run_id": "r-1",
            "tool_name": "read_file",
            "duration_ms": 12.5,
        },
    )
    plain, rich = (json.loads(line) for line in stream.getvalue().splitlines())
    assert "session_id" not in plain
    assert "duration_ms" not in plain
    assert rich["session_id"] == "s-1"
    assert rich["run_id"] == "r-1"
    assert rich["tool_name"] == "read_file"
    assert rich["duration_ms"] == 12.5


def test_context_fields_are_normalized(restore_logging: None) -> None:
    stream = io.StringIO()
    setup_json_logging("INFO", stream)
    logging.getLogger("taiyiagent.tools").info(
        "normalized",
        extra={"session_id": 42, "duration_ms": "not-a-number", "run_id": None},
    )
    record = json.loads(stream.getvalue())
    assert record["session_id"] == "42"
    assert "duration_ms" not in record
    assert "run_id" not in record


def test_exception_is_redacted(restore_logging: None) -> None:
    stream = io.StringIO()
    setup_json_logging("INFO", stream)
    try:
        raise RuntimeError("api_key=xyz789")
    except RuntimeError:
        logging.getLogger("taiyiagent.worker").exception("boom")
    record = json.loads(stream.getvalue())
    assert "RuntimeError" in record["exception"]
    assert "xyz789" not in record["exception"]


def test_formatter_is_reusable_standalone() -> None:
    formatter = JsonLogFormatter()
    record = logging.LogRecord("taiyiagent.x", logging.INFO, __file__, 1, "hi", None, None)
    payload = json.loads(formatter.format(record))
    assert payload["logger"] == "taiyiagent.x"
    assert payload["message"] == "hi"
