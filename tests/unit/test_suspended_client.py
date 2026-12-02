"""Phase 17.3: suspended tool call backfill / query / vote REST client."""

import httpx
import pytest
import respx

from taiyiagent import (
    ApiError,
    ConfigurationError,
    SuspendedToolCallClient,
    SuspendedToolResultItem,
)
from taiyiagent.transport import RestClient

BASE = "https://example.test"


def make_client() -> SuspendedToolCallClient:
    return SuspendedToolCallClient(RestClient(BASE, "secret"))


def submit_response(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "checkpoint_id": "checkpoint-1",
        "run_id": "run-1",
        "session_id": "session-1",
        "status": "ready",
        "changed": True,
        "ready": True,
        "waiting_call_ids": [],
        "uncertain_call_ids": [],
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
@respx.mock
async def test_submit_results_posts_idempotent_payload() -> None:
    route = respx.post(f"{BASE}/api/v1/run/sessions/session-1/tool-results").mock(
        return_value=httpx.Response(200, json=submit_response())
    )
    client = make_client()
    result = await client.submit_results(
        "session-1",
        [SuspendedToolResultItem(call_id="call-1", success=True, result={"ok": True})],
        submission_id="submit-1",
        run_id="run-1",
    )
    assert result.ready
    assert result.checkpoint_id == "checkpoint-1"
    body = route.calls.last.request.read()
    import json

    payload = json.loads(body)
    assert payload["submission_id"] == "submit-1"
    assert payload["run_id"] == "run-1"
    assert payload["tool_results"] == [
        {"call_id": "call-1", "success": True, "result": {"ok": True}}
    ]


@pytest.mark.asyncio
@respx.mock
async def test_submit_results_generates_submission_id_when_omitted() -> None:
    route = respx.post(f"{BASE}/api/v1/run/sessions/session-1/tool-results").mock(
        return_value=httpx.Response(200, json=submit_response())
    )
    client = make_client()
    await client.submit_results(
        "session-1",
        [SuspendedToolResultItem(correlation_id="corr-1", error="审批超时")],
    )
    import json

    payload = json.loads(route.calls.last.request.read())
    assert payload["submission_id"]
    assert "run_id" not in payload
    assert payload["tool_results"] == [{"correlation_id": "corr-1", "error": "审批超时"}]


@pytest.mark.asyncio
async def test_submit_results_validates_locators_and_failure_error() -> None:
    client = make_client()
    with pytest.raises(ConfigurationError):
        await client.submit_results("session-1", [])
    with pytest.raises(ConfigurationError):
        await client.submit_results("session-1", [SuspendedToolResultItem(success=True)])
    with pytest.raises(ConfigurationError):
        await client.submit_results(
            "session-1",
            [SuspendedToolResultItem(call_id="c", correlation_id="x", success=True)],
        )
    with pytest.raises(ConfigurationError):
        await client.submit_results(
            "session-1", [SuspendedToolResultItem(call_id="c", success=False)]
        )
    with pytest.raises(ConfigurationError):
        await client.submit_results(
            "session-1",
            [SuspendedToolResultItem(call_id="c", success=True)],
            submission_id="x" * 65,
        )


@pytest.mark.asyncio
@respx.mock
async def test_submit_results_conflict_surfaces_structured_code() -> None:
    respx.post(f"{BASE}/api/v1/run/sessions/session-1/tool-results").mock(
        return_value=httpx.Response(
            409,
            json={
                "detail": {
                    "code": "agent_loop_submit_rejected",
                    "message": "同标识不同内容",
                }
            },
        )
    )
    client = make_client()
    with pytest.raises(ApiError) as excinfo:
        await client.submit_results(
            "session-1",
            [SuspendedToolResultItem(call_id="call-1", success=True)],
            submission_id="submit-1",
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail_code == "agent_loop_submit_rejected"


@pytest.mark.asyncio
@respx.mock
async def test_list_waiting_parses_calls_and_paginates() -> None:
    route = respx.get(f"{BASE}/api/v1/run/tool-calls/waiting").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "call_id": "call-1",
                    "run_id": "run-1",
                    "session_id": "session-1",
                    "session_title": "报销审批会话",
                    "requester_user_id": "user-r",
                    "requester_name": "申请人",
                    "requester_kind": "agentbot",
                    "status": "suspended",
                    "tool_name": "expense_approval",
                    "approval": {"mode": "any"},
                    "notify": True,
                    "tally": None,
                }
            ],
        )
    )
    client = make_client()
    calls = await client.list_waiting(limit=10, offset=20)
    assert len(calls) == 1
    assert calls[0].call_id == "call-1"
    assert calls[0].tally is None
    # Phase 21.1: backend 839f34b7ed display fields survive the REST parse.
    assert calls[0].session_title == "报销审批会话"
    assert calls[0].requester_user_id == "user-r"
    assert calls[0].requester_name == "申请人"
    assert calls[0].requester_kind == "agentbot"
    assert route.calls.last.request.url.params["limit"] == "10"
    assert route.calls.last.request.url.params["offset"] == "20"


@pytest.mark.asyncio
async def test_list_waiting_rejects_out_of_range_pagination() -> None:
    client = make_client()
    with pytest.raises(ConfigurationError):
        await client.list_waiting(limit=0)
    with pytest.raises(ConfigurationError):
        await client.list_waiting(limit=201)
    with pytest.raises(ConfigurationError):
        await client.list_waiting(offset=-1)


@pytest.mark.asyncio
@respx.mock
async def test_get_call_includes_tally() -> None:
    respx.get(f"{BASE}/api/v1/run/tool-calls/run-1/call-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "call_id": "call-1",
                "run_id": "run-1",
                "status": "suspended",
                "approval": {"mode": "quorum", "min": 2},
                "tally": {
                    "approved_by": ["user-a"],
                    "rejected_by": [],
                    "pending": ["user-b"],
                    "approve_threshold": 2,
                    "reject_min": 1,
                    "outcome": "pending",
                },
            },
        )
    )
    client = make_client()
    call = await client.get("run-1", "call-1")
    assert call.tally is not None
    assert call.tally.pending == ["user-b"]


@pytest.mark.asyncio
@respx.mock
async def test_get_call_forbidden_surfaces_code() -> None:
    respx.get(f"{BASE}/api/v1/run/tool-calls/run-1/call-1").mock(
        return_value=httpx.Response(
            403, json={"detail": {"code": "tool_call_forbidden", "message": "无权查看"}}
        )
    )
    client = make_client()
    with pytest.raises(ApiError) as excinfo:
        await client.get("run-1", "call-1")
    assert excinfo.value.detail_code == "tool_call_forbidden"


@pytest.mark.asyncio
@respx.mock
async def test_decide_approve_posts_vote() -> None:
    route = respx.post(f"{BASE}/api/v1/run/tool-calls/run-1/call-1/decisions").mock(
        return_value=httpx.Response(
            200,
            json={
                "decision": "approve",
                "outcome": "approved",
                "tally": {
                    "approved_by": ["user-a"],
                    "rejected_by": [],
                    "pending": [],
                    "approve_threshold": 1,
                    "reject_min": 1,
                    "outcome": "approved",
                },
                "changed": True,
                "ready": True,
            },
        )
    )
    client = make_client()
    result = await client.decide("run-1", "call-1", "approve", result={"approved": True})
    assert result.outcome == "approved"
    assert result.changed and result.ready
    import json

    payload = json.loads(route.calls.last.request.read())
    assert payload == {"decision": "approve", "result": {"approved": True}}


@pytest.mark.asyncio
async def test_decide_reject_requires_comment() -> None:
    client = make_client()
    with pytest.raises(ConfigurationError):
        await client.decide("run-1", "call-1", "reject")
    with pytest.raises(ConfigurationError):
        await client.decide("run-1", "call-1", "reject", comment="   ")
    with pytest.raises(ConfigurationError):
        await client.decide("run-1", "call-1", "approve", comment="x" * 2001)


@pytest.mark.asyncio
@respx.mock
async def test_decide_revote_conflict_surfaces_code() -> None:
    respx.post(f"{BASE}/api/v1/run/tool-calls/run-1/call-1/decisions").mock(
        return_value=httpx.Response(
            409, json={"detail": {"code": "approval_already_voted", "message": "不能改投"}}
        )
    )
    client = make_client()
    with pytest.raises(ApiError) as excinfo:
        await client.decide("run-1", "call-1", "reject", comment="金额不符")
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail_code == "approval_already_voted"


@pytest.mark.asyncio
@respx.mock
async def test_decide_not_suspended_conflict() -> None:
    respx.post(f"{BASE}/api/v1/run/tool-calls/run-1/call-1/decisions").mock(
        return_value=httpx.Response(
            409, json={"detail": {"code": "tool_call_not_suspended", "message": "已结束"}}
        )
    )
    client = make_client()
    with pytest.raises(ApiError) as excinfo:
        await client.decide("run-1", "call-1", "approve")
    assert excinfo.value.detail_code == "tool_call_not_suspended"


@pytest.mark.asyncio
async def test_call_path_requires_ids() -> None:
    client = make_client()
    with pytest.raises(ConfigurationError):
        await client.get("", "call-1")
    with pytest.raises(ConfigurationError):
        await client.get("run-1", " ")
