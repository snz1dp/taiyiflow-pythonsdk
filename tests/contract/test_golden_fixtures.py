"""Contract tests backed by golden fixtures in ``tests/fixtures``.

The fixtures mirror backend wire shapes (see ``tests/fixtures/README.md``);
these tests pin alias spelling, None-exclusion, event strings and parsing
semantics against those files instead of inline dictionaries.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from taiyiagent.collaboration.models import TaskDispatch
from taiyiagent.models import (
    ChatRequest,
    EventType,
    StreamEvent,
    ToolCall,
    ToolResult,
)
from taiyiagent.transport.config import ServiceConfig

from .fixtures import load_fixture


def test_chat_request_full_fixture_round_trip() -> None:
    wire = load_fixture("chat_request_full.json")

    request = ChatRequest.from_wire(wire)

    assert request.to_wire() == wire
    # Wire aliases must survive the round trip with backend spelling.
    assert request.input_files == ["/workspace/docs/report.pdf"]
    assert request.reasoning_enabled is True
    assert request.model_key == "model-a"
    assert request.async_ is False
    assert "files" in wire and "input_files" not in wire
    assert "reasoning" in wire and "reasoning_enabled" not in wire
    assert "model" in wire and "model_key" not in wire
    assert "async" in wire and "async_" not in wire


def test_chat_request_fixture_omits_none_fields() -> None:
    wire = load_fixture("chat_request_full.json")

    minimal = ChatRequest(input_value="hello").to_wire()

    assert minimal == {"input_value": "hello"}
    assert set(minimal) < set(wire)


@pytest.mark.parametrize("event_type", list(EventType))
def test_stream_event_fixtures_cover_all_eleven_types(event_type: EventType) -> None:
    raw = load_fixture(f"stream_events/{event_type.value}.json")

    event = StreamEvent.from_wire(raw)

    assert event.event == event_type.value
    assert event.to_wire() == raw
    assert event.is_type(event_type)


def test_stream_event_fixture_semantics() -> None:
    message = StreamEvent.from_wire(load_fixture("stream_events/message.json"))
    assert message.is_message
    assert message.message_text == "你好，"

    heartbeat = StreamEvent.from_wire(load_fixture("stream_events/heartbeat.json"))
    assert heartbeat.is_heartbeat
    assert heartbeat.message_text is None

    error = StreamEvent.from_wire(load_fixture("stream_events/error.json"))
    assert error.is_error
    assert error.error_type == "model_unavailable"
    assert error.error_message == "模型服务暂时不可用，请稍后重试"

    close = StreamEvent.from_wire(load_fixture("stream_events/close.json"))
    assert close.is_close

    for name in ("client_tool", "mcp_tool", "built_in"):
        tool_event = StreamEvent.from_wire(load_fixture(f"stream_events/{name}.json"))
        assert tool_event.is_tool
    progress = StreamEvent.from_wire(load_fixture("stream_events/tool_call.json"))
    assert progress.is_tool


def test_tool_call_from_client_tool_fixture() -> None:
    event = StreamEvent.from_wire(load_fixture("stream_events/client_tool.json"))

    call = ToolCall.from_event(event, default_flow_id="flow-x", default_session_id="session-x")

    assert call.id == "call-0001"
    assert call.name == "read_file"
    assert call.arguments_dict == {"path": "a.txt"}
    assert call.flow_id == "flow-0001"
    assert call.session_id == "session-0001"
    assert call.run_id == "run-0001"
    assert call.message_id == "msg-0001"
    assert call.type == "client_tool"


def test_tool_call_from_built_in_fixture_defaults_to_shell_exec() -> None:
    event = StreamEvent.from_wire(load_fixture("stream_events/built_in.json"))

    call = ToolCall.from_event(event, default_flow_id="flow-x", default_session_id="session-x")

    assert call.id == "call-0004"
    assert call.name == "shell_exec"
    assert call.arguments_dict == {"command": "pwd"}
    assert call.message_id is None


def test_tool_result_fixtures_match_wire_shape() -> None:
    fixtures = load_fixture("tool_call_result.json")

    ok = ToolResult.ok("call-0001", {"content": "file body", "path": "/workspace/a.txt"})
    fail = ToolResult.fail("call-0002", "Permission denied by user")

    assert ok.to_wire() == fixtures["ok"]
    assert fail.to_wire() == fixtures["fail"]
    assert ToolResult.from_wire(fixtures["ok"]).to_wire() == fixtures["ok"]
    assert ToolResult.from_wire(fixtures["fail"]).to_wire() == fixtures["fail"]


def test_collaboration_envelope_fixture_parses_dispatch() -> None:
    envelope = load_fixture("collaboration_envelope.json")

    assert envelope["type"] == "collaboration"
    assert envelope["event"] == "task.dispatch"
    task = TaskDispatch.from_payload(envelope["payload"], "remote")

    assert task.task_id == "task-0001"
    assert task.task_kind == "remote_task"
    assert task.task_type == "remote"
    assert task.version == 2
    assert task.flow_id == "flow-0001"
    assert task.input_value == "执行巡检任务"
    assert task.session_id == "session-0001"
    assert task.request_mode == "agent"
    assert task.source_session_id == "session-source"
    assert task.instance_id == "instance-0001"
    assert task.payload == envelope["payload"]


def test_config_full_fixture_accessors() -> None:
    config = ServiceConfig(load_fixture("config_full.json"))

    assert config.stream_protocol == "websocket"
    assert config.default_flow_id() == "flow-default"
    assert config.document_flow_id() == "flow-doc"
    assert config.image_flow_id() == "flow-image"
    assert config.audio_flow_id() == "flow-audio"
    assert config.video_flow_id() == "flow-video"
    assert config.document_extensions() == ("pdf", "docx", "txt")
    assert config.max_file_size_upload() == 100
    assert config.max_file_size_bytes() == 100 * 1024 * 1024
    assert config.once_max_file_count() == 10
    assert config.max_parallelism_subtask() == 4
    assert config.client_max_session_concurrency() == 5
    assert config.agent_auto_loop_max_rounds() == 3
    assert config.max_input_tokens() == 200000
    assert config.ontology() is True

    license_summary = config.license()
    assert license_summary is not None
    assert license_summary.start_time == datetime.fromisoformat("2026-01-01T00:00:00+08:00")
    assert license_summary.end_time == datetime.fromisoformat("2027-01-01T00:00:00+00:00")
    assert (license_summary.user_limit, license_summary.user_count) == (10, 4)
    assert license_summary.terminal_limit == 30
    assert license_summary.expired is False
    assert license_summary.licensed is True
