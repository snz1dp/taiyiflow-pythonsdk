"""Phase 17 contract tests: suspension payload, checkpoint tri-state events,
waiting-call views and backfill/vote wire shapes against backend schemas."""

import pytest
from pydantic import ValidationError

from taiyiagent.models import (
    ApprovalTally,
    StreamEvent,
    SuspendedToolResultItem,
    SuspendedToolResultSubmitResult,
    ToolDecisionResult,
    ToolResult,
    ToolSuspendAck,
    ToolSuspendPayload,
    WaitingToolCall,
)

from .fixtures import load_fixture


def test_suspend_result_wire_shape_matches_fixture() -> None:
    fixtures = load_fixture("tool_call_result.json")
    result = ToolResult.suspended(
        "call-0003",
        result=fixtures["suspend"]["suspend"]["result"],
        response="等待财务审批",
        deadline="2026-11-30T10:00:00+08:00",
    )
    assert result.is_suspend
    assert result.success is None
    assert result.to_wire() == fixtures["suspend"]


def test_suspend_ack_parses_fixture() -> None:
    fixtures = load_fixture("tool_call_result.json")
    ack = ToolSuspendAck.model_validate(fixtures["suspend_ack"])
    assert ack.correlation_id == "corr-0001"
    assert ack.notify is False
    assert ack.todo_url == "https://platform.example.com/todo/corr-0001"


def test_suspend_payload_forbids_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ToolSuspendPayload(result={}, corelation_id="typo")


def test_suspend_payload_rejects_non_iso_deadline() -> None:
    with pytest.raises(ValidationError):
        ToolSuspendPayload(deadline="tomorrow")
    assert ToolSuspendPayload(deadline="2026-11-30T10:00:00Z").deadline is not None


def test_checkpoint_created_tool_suspend_fixture() -> None:
    event = StreamEvent.from_wire(
        load_fixture("stream_events/checkpoint_created_tool_suspend.json")
    )
    assert event.is_checkpoint_created
    assert event.is_tool_suspend_checkpoint
    assert not event.is_user_pause_checkpoint
    assert event.checkpoint_pause_reason == "tool_suspend"


def test_checkpoint_created_user_pause_fixture() -> None:
    event = StreamEvent.from_wire(load_fixture("stream_events/checkpoint_created_user_pause.json"))
    assert event.is_user_pause_checkpoint
    assert not event.is_tool_suspend_checkpoint


def test_agent_loop_waiting_fixture() -> None:
    event = StreamEvent.from_wire(load_fixture("stream_events/agent_loop_waiting.json"))
    assert event.is_agent_loop_waiting
    assert not event.is_checkpoint_created
    assert event.message_text is None


def test_tool_call_status_exposes_redacted_metadata_and_tally() -> None:
    event = StreamEvent.from_wire(load_fixture("stream_events/tool_call_status_suspended.json"))
    tool_call = event.tool_call_status
    assert tool_call is not None
    assert tool_call["status"] == "suspended"
    metadata = tool_call["suspend_metadata"]
    assert "result_token_hash" not in metadata
    assert metadata["correlation_id"] == "corr-0001"
    tally = ApprovalTally.model_validate(tool_call["approval_tally"])
    assert tally.outcome == "pending"
    assert tally.approve_threshold == 2
    assert tally.pending == ["user-b"]


def test_plain_message_has_no_checkpoint_semantics() -> None:
    event = StreamEvent.from_wire(load_fixture("stream_events/message.json"))
    assert event.message_name is None
    assert not event.is_checkpoint_created
    assert not event.is_agent_loop_waiting
    assert event.tool_call_status is None


def test_waiting_tool_call_round_trip() -> None:
    wire = {
        "run_id": "run-0001",
        "call_id": "call-0003",
        "session_id": "session-0001",
        "session_title": "报销审批会话",
        "flow_id": "flow-0001",
        "tool_name": "expense_approval",
        "requester_user_id": "user-r",
        "requester_name": "申请人",
        "requester_kind": "desktop",
        "status": "suspended",
        "correlation_id": "corr-0001",
        "result": {"amount": 1200},
        "response": "等待财务审批",
        "suspended_at": "2026-11-29T10:00:00+08:00",
        "deadline": "2026-11-30T10:00:00+08:00",
        "approver_user_ids": ["user-a", "user-b"],
        "approval": {"mode": "quorum", "min": 2, "reject_min": 1},
        "notify": True,
        "tally": {
            "approved_by": ["user-a"],
            "rejected_by": [],
            "pending": ["user-b"],
            "approve_threshold": 2,
            "reject_min": 1,
            "outcome": "pending",
            "reason": None,
        },
    }
    call = WaitingToolCall.from_wire(wire)
    assert call.tally is not None
    assert call.tally.approved_by == ["user-a"]
    assert call.session_title == "报销审批会话"
    assert call.requester_user_id == "user-r"
    assert call.requester_name == "申请人"
    assert call.requester_kind == "desktop"
    assert WaitingToolCall.from_wire(call.to_wire()).to_wire() == call.to_wire()
    # any-mode calls carry no tally
    any_mode = WaitingToolCall.from_wire({**wire, "tally": None, "approval": {"mode": "any"}})
    assert any_mode.tally is None


def test_waiting_tool_call_display_fields_forward_compatible() -> None:
    # Backend 839f34b7ed display fields are all optional: older payloads
    # without them still parse; requester_kind stays a plain string so the
    # agentbot rename (68944120f6) and future kinds need no model change.
    legacy = WaitingToolCall.from_wire({"call_id": "call-0003", "status": "suspended"})
    assert legacy.session_title is None
    assert legacy.requester_user_id is None
    assert legacy.requester_name is None
    assert legacy.requester_kind is None
    wire = legacy.to_wire()
    assert wire["call_id"] == "call-0003"
    assert "session_title" not in wire
    assert "requester_user_id" not in wire
    assert "requester_name" not in wire
    assert "requester_kind" not in wire
    service_account = WaitingToolCall.from_wire(
        {
            "call_id": "call-0004",
            "status": "suspended",
            "requester_user_id": "svc-1",
            "requester_name": "服务账号",
            "requester_kind": "agentbot",
        }
    )
    assert service_account.requester_kind == "agentbot"
    # Unknown future kinds pass through untouched (no Literal narrowing).
    future = WaitingToolCall.from_wire(
        {"call_id": "call-0005", "status": "suspended", "requester_kind": "assistant"}
    )
    assert future.requester_kind == "assistant"


def test_submit_result_wire_shape() -> None:
    item = SuspendedToolResultItem(call_id="call-0003", success=True, result={"approved": True})
    assert item.to_wire() == {
        "call_id": "call-0003",
        "success": True,
        "result": {"approved": True},
    }
    failure = SuspendedToolResultItem(correlation_id="corr-0001", error="审批超时")
    assert failure.to_wire() == {"correlation_id": "corr-0001", "error": "审批超时"}
    response = SuspendedToolResultSubmitResult.model_validate(
        {
            "checkpoint_id": "checkpoint-0001",
            "run_id": "run-0001",
            "session_id": "session-0001",
            "status": "ready",
            "changed": True,
            "ready": True,
            "waiting_call_ids": [],
            "uncertain_call_ids": [],
        }
    )
    assert response.ready and response.changed


def test_decision_result_wire_shape() -> None:
    result = ToolDecisionResult.model_validate(
        {
            "decision": "approve",
            "outcome": "approved",
            "tally": {
                "approved_by": ["user-a", "user-b"],
                "rejected_by": [],
                "pending": [],
                "approve_threshold": 2,
                "reject_min": 1,
                "outcome": "approved",
            },
            "changed": True,
            "ready": True,
        }
    )
    assert result.outcome == "approved"
    assert result.tally is not None
    assert result.tally.pending == []
