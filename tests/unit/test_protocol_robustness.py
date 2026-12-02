"""Protocol robustness: SSE framing, WS message handling and JSON tolerance.

Complements test_transport.py (happy paths, token refresh, cancellation) with
parameterized edge cases: BOM, CRLF vs LF, invalid UTF-8, oversized frames,
fragmented text, binary frames, empty frames, unknown fields, null and
wrong-typed values, and deeply nested payloads. All traffic is local fakes.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx
import pytest
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
from websockets.frames import Close

from taiyiagent.errors import ProtocolError
from taiyiagent.models import ChatRequest, RunContext, StreamEvent, ToolCall
from taiyiagent.transport import RestClient, SseStreamClient
from taiyiagent.transport.sse import parse_sse_event
from taiyiagent.transport.websocket import (
    StreamClosedError,
    WebSocketStreamClient,
    _parse_event,
)

# ---------------------------------------------------------------------------
# SSE frame parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event_type", "data"),
    [
        ("message", '{"chunk": "hello"}'),
        (None, '{"event": "message", "data": {"chunk": "hello"}}'),
        ("close", "{}"),
        ("heartbeat", '{"message": "keep-alive"}'),
        ("message", '{"chunk": "中文与 emoji 🚀"}'),
    ],
)
def test_parse_sse_event_valid_shapes(event_type: str | None, data: str) -> None:
    event = parse_sse_event(event_type, data)
    assert isinstance(event, StreamEvent)
    assert event.event == (event_type or "message")


@pytest.mark.parametrize(
    "data",
    [
        "",  # empty frame
        "not json",
        '{"event": "message"',  # truncated JSON
        "[1, 2, 3]",  # envelope must be an object (no explicit event type)
        '"just a string"',
        "null",
        '{"data": {"chunk": "x"}}',  # missing event field
        '{"event": 42, "data": {}}',  # wrong-typed event field
    ],
)
def test_parse_sse_event_invalid_payloads_raise_protocol_error(data: str) -> None:
    with pytest.raises(ProtocolError):
        parse_sse_event(None, data)


def test_parse_sse_event_bom_is_not_silently_stripped() -> None:
    # A BOM inside the data payload is not valid JSON; the parser must fail
    # loudly instead of guessing.
    with pytest.raises(ProtocolError):
        parse_sse_event(None, '\ufeff{"event": "message", "data": {}}')


def test_parse_sse_event_oversized_frame() -> None:
    chunk = "x" * (1024 * 1024)
    event = parse_sse_event("message", json.dumps({"chunk": chunk}))
    assert event.message_text == chunk


async def _sse_events(payload: bytes) -> list[StreamEvent]:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=payload,
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rest = RestClient("https://example.test", "secret", client=http_client)
    try:
        return [
            event
            async for event in SseStreamClient(rest, "flow").stream(ChatRequest(input_value="hi"))
        ]
    finally:
        await http_client.aclose()


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
async def test_sse_stream_accepts_lf_crlf_and_cr(newline: str) -> None:
    frame = f'event: message{newline}data: {{"chunk": "hello"}}{newline}{newline}'
    events = await _sse_events(frame.encode())
    assert [event.message_text for event in events] == ["hello"]


async def test_sse_stream_leading_bom_frame_is_rejected() -> None:
    payload = b'event: message\ndata: {"chunk": "hi"}\n\n'
    with pytest.raises(ProtocolError):
        await _sse_events(b"\xef\xbb\xbf" + payload)


async def test_sse_stream_invalid_utf8_is_replaced_not_crashing() -> None:
    # httpx decodes text lines with replacement characters when the response
    # has no charset; the SDK must keep streaming instead of crashing. This
    # pins the observed tolerant behavior (documented deviation from a
    # strict-reject stance; the JSON structure itself stays intact).
    payload = b'event: message\ndata: {"chunk": "\xff\xfe"}\n\n'
    events = await _sse_events(payload)
    assert len(events) == 1
    assert events[0].event == "message"
    assert events[0].message_text == "\ufffd\ufffd"


async def test_sse_stream_invalid_utf8_breaking_json_raises_protocol_error() -> None:
    # Invalid bytes that destroy the JSON structure must fail loudly.
    payload = b'event: message\ndata: {"chunk": "abc\n\n'
    with pytest.raises(ProtocolError):
        await _sse_events(payload)


async def test_sse_stream_empty_event_name_keeps_explicit_type() -> None:
    # "event:" with an empty value still counts as an explicit event type;
    # the data payload is then used verbatim.
    events = await _sse_events(b'event:\ndata: {"chunk": "raw"}\n\n')
    assert len(events) == 1
    assert events[0].event == ""
    assert events[0].data == {"chunk": "raw"}


async def test_sse_stream_comments_and_empty_frames_are_skipped() -> None:
    payload = (
        b": keepalive comment\n\n"
        b"\n\n"
        b'data: {"event": "message", "data": {"chunk": "a"}}\n\n'
        b": another comment\n"
        b'data: {"event": "close", "data": {}}\n\n'
    )
    events = await _sse_events(payload)
    assert [event.event for event in events] == ["message", "close"]


async def test_sse_stream_multiline_data_joined_with_lf() -> None:
    payload = b'event: message\ndata: {"chunk":\ndata: "hello"}\n\n'
    events = await _sse_events(payload)
    assert events[0].message_text == "hello"


async def test_sse_stream_flushes_trailing_frame_without_blank_line() -> None:
    payload = b'data: {"event": "close", "data": {}}'
    events = await _sse_events(payload)
    assert [event.event for event in events] == ["close"]


async def test_sse_stream_oversized_frame_across_chunks() -> None:
    chunk = "y" * (2 * 1024 * 1024)
    body = json.dumps({"chunk": chunk}, ensure_ascii=False).encode()

    frame = b"event: message\ndata: " + body + b"\n\n"

    async def content() -> AsyncIterator[bytes]:
        for offset in range(0, len(frame), 8192):
            yield frame[offset : offset + 8192]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=content())

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rest = RestClient("https://example.test", "secret", client=http_client)
    try:
        events = [
            event
            async for event in SseStreamClient(rest, "flow").stream(ChatRequest(input_value="hi"))
        ]
    finally:
        await http_client.aclose()
    assert events[0].message_text == chunk


# ---------------------------------------------------------------------------
# WS message parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        '{"event": "message", "data": {"chunk": "hello"}}',
        {"event": "message", "data": {"chunk": "hello"}},
    ],
)
def test_parse_ws_event_accepts_text_and_dict(message: str | dict[str, object]) -> None:
    event = _parse_event(message)
    assert event.event == "message"
    assert event.message_text == "hello"


@pytest.mark.parametrize(
    "message",
    [
        "",
        "not json",
        "[1, 2]",
        "null",
        '"text"',
        '{"data": {}}',
        '{"event": null, "data": {}}',
        '{"event": "message", "data": {"chunk": "x"}',
    ],
)
def test_parse_ws_event_invalid_payloads_raise_protocol_error(message: str) -> None:
    with pytest.raises(ProtocolError):
        _parse_event(message)


def test_parse_ws_event_oversized_text() -> None:
    chunk = "z" * (1024 * 1024)
    event = _parse_event(json.dumps({"event": "message", "data": {"chunk": chunk}}))
    assert event.message_text == chunk


class ScriptedWebSocket:
    """Fake WS connection replaying a scripted message sequence."""

    def __init__(self, messages: list[str | bytes], close: Exception | None = None) -> None:
        self._messages = messages
        self._close = close
        self.sent: list[str] = []
        self.closed = False

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        return self._replay()

    async def _replay(self) -> AsyncIterator[str | bytes]:
        for message in self._messages:
            yield message
        if self._close is not None:
            raise self._close

    async def send(self, value: str) -> None:
        self.sent.append(value)

    async def close(self) -> None:
        self.closed = True


def _ws_client(
    monkeypatch: pytest.MonkeyPatch, websocket: ScriptedWebSocket
) -> WebSocketStreamClient:
    async def connect(url: str, **kwargs: object) -> ScriptedWebSocket:
        return websocket

    monkeypatch.setattr("taiyiagent.transport.websocket.connect", connect)
    return WebSocketStreamClient("https://example.test", lambda: "secret", "flow")


async def test_ws_stream_skips_binary_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    websocket = ScriptedWebSocket(
        [
            b"\x00\x01\x02",
            json.dumps({"event": "message", "data": {"chunk": "hello"}}),
            b"",
            json.dumps({"event": "close", "data": {}}),
        ]
    )
    client = _ws_client(monkeypatch, websocket)
    events = [event async for event in client.stream(ChatRequest(input_value="hi"))]
    assert [event.event for event in events] == ["message", "close"]
    assert websocket.closed


async def test_ws_stream_fragmented_text_reassembled(monkeypatch: pytest.MonkeyPatch) -> None:
    # The websockets library reassembles fragments before delivery; the SDK
    # sees one complete text message even when the payload is huge.
    chunk = "f" * (2 * 1024 * 1024)
    websocket = ScriptedWebSocket([json.dumps({"event": "message", "data": {"chunk": chunk}})])
    client = _ws_client(monkeypatch, websocket)
    events = [event async for event in client.stream(ChatRequest(input_value="hi"))]
    assert events[0].message_text == chunk


async def test_ws_stream_empty_text_frame_raises_protocol_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = ScriptedWebSocket([""])
    client = _ws_client(monkeypatch, websocket)
    with pytest.raises(ProtocolError):
        [event async for event in client.stream(ChatRequest(input_value="hi"))]
    assert websocket.closed


@pytest.mark.parametrize(
    ("code", "reason"),
    [(4001, "bad token"), (4003, "license_expired"), (4009, "busy"), (1006, None)],
)
async def test_ws_stream_abnormal_close_maps_to_stream_closed_error(
    monkeypatch: pytest.MonkeyPatch, code: int, reason: str | None
) -> None:
    close = ConnectionClosedError(Close(code, reason or ""), None)
    websocket = ScriptedWebSocket([], close=close)
    client = _ws_client(monkeypatch, websocket)
    with pytest.raises(StreamClosedError) as excinfo:
        [event async for event in client.stream(ChatRequest(input_value="hi"))]
    assert excinfo.value.close_code == code
    assert websocket.closed


async def test_ws_stream_normal_close_ends_iteration(monkeypatch: pytest.MonkeyPatch) -> None:
    # The real websockets library ends iteration silently on a 1000 close;
    # the fake mirrors that by exhausting the message sequence.
    websocket = ScriptedWebSocket([json.dumps({"event": "close", "data": {}})])
    client = _ws_client(monkeypatch, websocket)
    events = [event async for event in client.stream(ChatRequest(input_value="hi"))]
    assert [event.event for event in events] == ["close"]
    assert websocket.closed


async def test_ws_stream_close_ok_exception_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    # ConnectionClosedOK is not mapped to StreamClosedError; only abnormal
    # closures are. Pin that distinction so a refactor cannot silently
    # swallow or reclassify normal closures.
    websocket = ScriptedWebSocket([], close=ConnectionClosedOK(Close(1000, ""), None))
    client = _ws_client(monkeypatch, websocket)
    with pytest.raises(ConnectionClosedOK):
        [event async for event in client.stream(ChatRequest(input_value="hi"))]
    assert websocket.closed


# ---------------------------------------------------------------------------
# JSON tolerance of inbound models
# ---------------------------------------------------------------------------


def test_stream_event_keeps_unknown_fields_and_null_data() -> None:
    event = StreamEvent.from_wire(
        {"event": "message", "data": {"chunk": "hi", "future_field": {"a": 1}}, "extra_top": 7}
    )
    assert event.message_text == "hi"
    assert event.to_wire()["extra_top"] == 7
    assert StreamEvent(event="heartbeat").data is None
    assert StreamEvent(event="message", data=None).message_text is None


@pytest.mark.parametrize(
    "chunk",
    [1, True, None, ["a"], {"nested": "object"}],
)
def test_message_text_ignores_non_string_chunks(chunk: object) -> None:
    assert StreamEvent(event="message", data={"chunk": chunk}).message_text is None


@pytest.mark.parametrize(
    "data",
    [None, "text", 42, [], {"error": None}],
)
def test_error_message_tolerates_bad_shapes(data: object) -> None:
    event = StreamEvent(event="error", data=data)
    assert event.error_message is None
    assert event.error_type is None


def test_error_message_stringifies_structured_error() -> None:
    event = StreamEvent(event="error", data={"error": {"code": "x"}, "type": 5})
    assert event.error_message == "{'code': 'x'}"
    assert event.error_type is None


@pytest.mark.parametrize(
    "data",
    [None, "text", {}, {"function": "not-an-object"}, {"command": []}],
)
def test_tool_call_from_event_rejects_bad_shapes(data: object) -> None:
    with pytest.raises(ValueError, match="Tool event"):
        ToolCall.from_event(
            StreamEvent(event="client_tool", data=data),
            default_flow_id="f",
            default_session_id="s",
        )


def test_tool_call_arguments_dict_rejects_non_object() -> None:
    call = ToolCall(name="t", arguments="[1]")
    with pytest.raises(ValueError, match="arguments"):
        _ = call.arguments_dict
    assert ToolCall(name="t").arguments_dict == {}


def test_deeply_nested_payload_parses_without_recursion_guard_changes() -> None:
    nested: object = {"chunk": "leaf"}
    for _ in range(64):
        nested = {"level": nested}
    event = StreamEvent(event="custom", data=nested)
    assert event.to_wire()["data"] == nested
    # Non-dict top-level data still yields no message text.
    assert event.message_text is None


def test_run_context_ignores_events_from_other_runs() -> None:
    from taiyiagent.models import RunContext

    context = RunContext(run_id="run-1")
    context.update(StreamEvent(event="message", data={"run_id": "run-2", "event_id": "evt-x"}))
    assert context.after_event_id is None
    context.update(StreamEvent(event="message", data={"run_id": "run-1", "event_id": "evt-1"}))
    assert context.after_event_id == "evt-1"
    # Non-dict data and blank identifiers are ignored.
    context.update(StreamEvent(event="message", data="text"))
    context.update(StreamEvent(event="message", data={"run_id": "  ", "event_id": ""}))
    assert context.after_event_id == "evt-1"


# ---------------------------------------------------------------------------
# run_snapshot authoritative state (Java d6aa402 D-AI2-SNAPSHOT parity)
# ---------------------------------------------------------------------------


def _run_snapshot(run_status: str, checkpoint: dict[str, object] | None) -> StreamEvent:
    return StreamEvent(
        event="message",
        data={
            "name": "run_snapshot",
            "run_id": "run-1",
            "run_status": run_status,
            "checkpoint": checkpoint,
        },
    )


def _ready_checkpoint(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "id": "cp-1",
        "version": 1,
        "status": "ready",
        "resume_stage": "request_model",
        "waiting_call_ids": [],
        "uncertain_call_ids": [],
        "requires_user_resume": False,
    }
    values.update(overrides)
    return values


def _started_context() -> RunContext:
    context = RunContext()
    context.begin(ChatRequest(input_value="hello", session_id="session-1", run_id="run-1"))
    return context


def test_ready_snapshot_with_resumable_checkpoint_is_recoverable_not_done() -> None:
    context = _started_context()
    assert not context.is_snapshot_resumable

    context.update(_run_snapshot("ready", _ready_checkpoint()))

    assert context.is_snapshot_resumable
    assert context.checkpoint_id == "cp-1"
    assert context.checkpoint_version == 1


def test_snapshot_not_resumable_when_run_still_running() -> None:
    context = _started_context()
    context.update(_run_snapshot("running", _ready_checkpoint()))
    assert not context.is_snapshot_resumable


def test_snapshot_not_resumable_when_checkpoint_still_waiting() -> None:
    context = _started_context()
    context.update(
        _run_snapshot("ready", _ready_checkpoint(status="waiting", waiting_call_ids=["c-1"]))
    )
    assert not context.is_snapshot_resumable


def test_snapshot_not_resumable_when_user_resume_required() -> None:
    context = _started_context()
    context.update(_run_snapshot("ready", _ready_checkpoint(requires_user_resume=True)))
    assert not context.is_snapshot_resumable


def test_snapshot_without_checkpoint_is_not_resumable() -> None:
    context = _started_context()
    context.update(_run_snapshot("ready", None))
    assert not context.is_snapshot_resumable


def test_snapshot_non_array_call_ids_do_not_block_recovery() -> None:
    # Java d6aa402 isEmptyArray parity: a malformed non-array value counts as
    # "no outstanding calls" and must not block the frozen-snapshot fallback.
    context = _started_context()
    context.update(
        _run_snapshot("ready", _ready_checkpoint(waiting_call_ids="oops", uncertain_call_ids=7))
    )
    assert context.is_snapshot_resumable


def test_consume_snapshot_makes_resumed_close_authoritative() -> None:
    context = _started_context()
    context.update(_run_snapshot("ready", _ready_checkpoint()))
    assert context.is_snapshot_resumable

    context.consume_snapshot()
    assert not context.is_snapshot_resumable


def test_fresh_snapshot_supersedes_consumed_one() -> None:
    # A later attach replays a NEW run_snapshot: it must reset snapshot_consumed,
    # otherwise a stale consumed flag from an earlier resume would make the frozen
    # ready snapshot read as non-resumable and missettle DONE.
    context = _started_context()
    context.update(_run_snapshot("ready", _ready_checkpoint()))
    context.consume_snapshot()
    assert not context.is_snapshot_resumable

    context.update(_run_snapshot("ready", _ready_checkpoint()))
    assert context.is_snapshot_resumable


def test_begin_resets_snapshot() -> None:
    context = _started_context()
    context.update(_run_snapshot("ready", _ready_checkpoint()))
    assert context.is_snapshot_resumable

    context.begin(ChatRequest(input_value="again", session_id="session-1", run_id="run-2"))
    assert not context.is_snapshot_resumable


def test_begin_snapshots_client_mcp_servers_deep_copy() -> None:
    # Phase 19.3 (Java RunContext.begin parity): the finalized binding is
    # deep-copied at begin; later request mutation must not leak into the
    # snapshot, and a new begin without the field resets it to None.
    binding: dict[str, object] = {"local": [{"name": "echo", "input_schema": {"type": "object"}}]}
    request = ChatRequest(
        input_value="hello",
        session_id="session-1",
        run_id="run-1",
        client_mcp_servers=binding,
    )
    context = RunContext()
    context.begin(request)
    assert context.client_mcp_servers == binding
    assert context.client_mcp_servers is not binding
    local = context.client_mcp_servers["local"]  # type: ignore[index]
    local[0]["name"] = "mutated"  # type: ignore[index]
    assert binding["local"][0]["name"] == "echo"  # type: ignore[index]

    context.begin(ChatRequest(input_value="again", session_id="session-1", run_id="run-2"))
    assert context.client_mcp_servers is None
