from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from taiyiagent import (
    ChatRequest,
    CheckpointToolResultsAdapter,
    PlatformResultReconciler,
    ReconcileVerdict,
    RecoveryError,
    ResumableCheckpoint,
    SessionState,
    StreamEvent,
    TaiyiAgent,
    ToolCallRecordClient,
)
from taiyiagent.errors import ReportConflictError
from taiyiagent.tools import (
    FileReportOutbox,
    InMemoryReportOutbox,
    OutboxStatus,
    reconcile_outbox_dead_letters,
)
from taiyiagent.tools.outbox import (
    OutboxEntry,
    checkpoint_results_entry,
    client_result_entry,
)
from taiyiagent.transport import RestClient, SuspendedToolCallClient
from taiyiagent.worker import DigitalWorker, WorkerAuth, WorkerIdentity

BASE = "https://example.test"
RECORDS_PATH = f"{BASE}/api/v1/agents/flows/flow-1/sessions/session-1/messages/message-1/tool-calls"


def record(call_id: str, status: str, message_id: str = "message-1") -> dict[str, object]:
    return {
        "call_id": call_id,
        "status": status,
        "message_id": message_id,
        "run_id": "run-1",
        "via_client": True,
    }


def page(data: list[dict[str, object]], total: int, offset: int = 0) -> httpx.Response:
    return httpx.Response(200, json={"total": total, "offset": offset, "data": data})


def client_payload(call_id: str = "call-1", message_id: str = "message-1") -> dict[str, object]:
    return {
        "flow_id": "flow-1",
        "session_id": "session-1",
        "run_id": "run-1",
        "message_id": message_id,
        "call_id": call_id,
        "success": True,
        "result": {"ok": True},
        "error_message": None,
    }


def make_checkpoint(**overrides: object) -> ResumableCheckpoint:
    values: dict[str, object] = {
        "id": "checkpoint-1",
        "flow_id": "flow-1",
        "session_id": "session-1",
        "run_id": "run-1",
        "status": "waiting",
        "version": 3,
        "waiting_call_ids": ["call-1"],
    }
    values.update(overrides)
    return ResumableCheckpoint(**values)


def checkpoint_entry(payload: list[dict[str, object]]) -> OutboxEntry:
    return checkpoint_results_entry(
        flow_id="flow-1",
        session_id="session-1",
        run_id="run-1",
        checkpoint_id="checkpoint-1",
        checkpoint_version=3,
        submission_id="submission-1",
        payload=payload,
    )


def make_agent(tmp_path: Path, **kwargs: object) -> TaiyiAgent:
    options: dict[str, object] = {
        "base_url": BASE,
        "flow_id": "flow-1",
        "api_key": "secret",
        "stream_protocol": "sse",
        "identity_path": tmp_path / "client-id",
        "enable_builtin_tools": False,
        "permission_policy": "auto",
    }
    options.update(kwargs)
    return TaiyiAgent(**options)


@respx.mock
async def test_record_client_pages_first_wins_and_stops() -> None:
    route = respx.get(RECORDS_PATH).mock(
        side_effect=[
            page([record("call-1", "waiting"), record("call-2", "success")], total=3),
            page([record("call-1", "success"), record("call-3", "error")], total=3, offset=2),
        ]
    )
    client = ToolCallRecordClient(RestClient(BASE, api_key="key"))
    records = await client.by_call_id("flow-1", "session-1", "message-1", "run-1")
    assert route.call_count == 2
    assert records["call-1"].status == "waiting"
    assert records["call-2"].status == "success"
    assert records["call-3"].status == "error"
    first = route.calls[0].request.url.params
    assert first["via_client"] == "true"
    assert first["order_by"] == "created_at asc"
    assert first["limit"] == "1000"
    assert first["run_id"] == "run-1"
    assert route.calls[1].request.url.params["offset"] == "2"


@respx.mock
async def test_record_client_stops_on_empty_page() -> None:
    route = respx.get(RECORDS_PATH).mock(return_value=page([], total=5))
    client = ToolCallRecordClient(RestClient(BASE, api_key="key"))
    assert await client.by_call_id("flow-1", "session-1", "message-1", "run-1") == {}
    assert route.call_count == 1


async def test_record_client_validates_paging() -> None:
    client = ToolCallRecordClient(RestClient(BASE, api_key="key"))
    with pytest.raises(ValueError):
        await client.list("flow-1", "session-1", "message-1", offset=-1)
    with pytest.raises(ValueError):
        await client.list("flow-1", "session-1", "message-1", limit=0)
    with pytest.raises(ValueError):
        await client.list("flow-1", "session-1", "message-1", limit=1001)


@pytest.mark.parametrize(
    ("statuses", "verdict"),
    [
        (["success", "error"], ReconcileVerdict.RECEIVED),
        (["success", "client_paused"], ReconcileVerdict.DISCARD_PAUSED),
        (["client_paused"], ReconcileVerdict.DISCARD_PAUSED),
        (["cancelled"], ReconcileVerdict.DISCARD_PAUSED),
        (["success", "cancelled"], ReconcileVerdict.DISCARD_PAUSED),
        (["waiting"], ReconcileVerdict.UNKNOWN),
        (["client_offline"], ReconcileVerdict.UNKNOWN),
        (["uncertain"], ReconcileVerdict.UNKNOWN),
        (["pending"], ReconcileVerdict.UNKNOWN),
    ],
)
@respx.mock
async def test_reconciler_verdicts(statuses: list[str], verdict: ReconcileVerdict) -> None:
    call_ids = [f"call-{index}" for index in range(len(statuses))]
    respx.get(RECORDS_PATH).mock(
        return_value=page(
            [record(call_id, status) for call_id, status in zip(call_ids, statuses, strict=True)],
            total=len(call_ids),
        )
    )
    reconciler = PlatformResultReconciler(ToolCallRecordClient(RestClient(BASE, api_key="key")))
    assert (
        await reconciler.classify("flow-1", "session-1", "run-1", {"message-1": set(call_ids)})
        is verdict
    )


@respx.mock
async def test_reconciler_missing_record_and_query_failure_are_unknown() -> None:
    respx.get(RECORDS_PATH).mock(return_value=page([record("call-1", "success")], total=1))
    reconciler = PlatformResultReconciler(ToolCallRecordClient(RestClient(BASE, api_key="key")))
    assert (
        await reconciler.classify("flow-1", "session-1", "run-1", {"message-1": {"call-9"}})
        is ReconcileVerdict.UNKNOWN
    )
    respx.get(RECORDS_PATH).mock(return_value=httpx.Response(500))
    assert (
        await reconciler.classify("flow-1", "session-1", "run-1", {"message-1": {"call-1"}})
        is ReconcileVerdict.UNKNOWN
    )


async def test_reconciler_blank_message_and_empty_groups_are_unknown() -> None:
    reconciler = PlatformResultReconciler(ToolCallRecordClient(RestClient(BASE, api_key="key")))
    assert await reconciler.classify("flow-1", "session-1", "run-1", {}) is ReconcileVerdict.UNKNOWN
    assert (
        await reconciler.classify("flow-1", "session-1", "run-1", {" ": {"call-1"}})
        is ReconcileVerdict.UNKNOWN
    )
    assert (
        await reconciler.classify("flow-1", "session-1", "run-1", {"message-1": set()})
        is ReconcileVerdict.UNKNOWN
    )


@respx.mock
async def test_classify_client_payload_requires_full_identity() -> None:
    route = respx.get(RECORDS_PATH).mock(return_value=page([record("call-1", "success")], total=1))
    reconciler = PlatformResultReconciler(ToolCallRecordClient(RestClient(BASE, api_key="key")))
    payload = client_payload()
    del payload["run_id"]
    assert await reconciler.classify_client_payload(payload) is ReconcileVerdict.UNKNOWN
    assert route.call_count == 0
    assert await reconciler.classify_client_payload(client_payload()) is ReconcileVerdict.RECEIVED
    assert route.call_count == 1


@respx.mock
async def test_classify_checkpoint_calls_groups_and_counts() -> None:
    route = respx.get(RECORDS_PATH).mock(return_value=page([record("call-1", "success")], total=1))
    reconciler = PlatformResultReconciler(ToolCallRecordClient(RestClient(BASE, api_key="key")))
    results = [client_payload("call-1"), client_payload("call-2")]
    assert (
        await reconciler.classify_checkpoint_calls(
            results, "flow-1", "session-1", "run-1", {"call-1", "call-3"}
        )
        is ReconcileVerdict.UNKNOWN
    )
    assert route.call_count == 0
    missing_message = client_payload("call-1")
    del missing_message["message_id"]
    assert (
        await reconciler.classify_checkpoint_calls(
            [missing_message], "flow-1", "session-1", "run-1", {"call-1"}
        )
        is ReconcileVerdict.UNKNOWN
    )
    assert (
        await reconciler.classify_checkpoint_calls(
            results, "flow-1", "session-1", "run-1", {"call-1"}
        )
        is ReconcileVerdict.RECEIVED
    )


@respx.mock
async def test_classify_checkpoint_payload_groups_by_message() -> None:
    first = respx.get(RECORDS_PATH).mock(return_value=page([record("call-1", "success")], total=1))
    second_path = RECORDS_PATH.replace("message-1", "message-2")
    second = respx.get(second_path).mock(
        return_value=page([record("call-2", "error", "message-2")], total=1)
    )
    reconciler = PlatformResultReconciler(ToolCallRecordClient(RestClient(BASE, api_key="key")))
    results = [client_payload("call-1"), client_payload("call-2", "message-2")]
    assert (
        await reconciler.classify_checkpoint_payload(results, "flow-1", "session-1", "run-1")
        is ReconcileVerdict.RECEIVED
    )
    assert first.call_count == 1
    assert second.call_count == 1


@respx.mock
async def test_reconcile_outbox_dead_letters_deletes_resolved_only() -> None:
    outbox = InMemoryReportOutbox()
    received = outbox.put(client_result_entry(client_payload("call-1")))
    outbox.mark_dead_letter(received.id, "http-404")
    frozen = outbox.put(client_result_entry(client_payload("call-2")))
    outbox.mark_dead_letter(frozen.id, "http-404")
    unknown = outbox.put(client_result_entry(client_payload("call-3")))
    outbox.mark_dead_letter(unknown.id, "http-404")
    pending = outbox.put(client_result_entry(client_payload("call-4")))
    checkpoint = outbox.put(checkpoint_entry([client_payload("call-5")]))
    outbox.mark_dead_letter(checkpoint.id, "checkpoint-not-resumable")
    respx.get(RECORDS_PATH).mock(
        return_value=page(
            [
                record("call-1", "success"),
                record("call-2", "client_paused"),
                record("call-3", "waiting"),
                record("call-5", "error"),
            ],
            total=4,
        )
    )
    resolved = await reconcile_outbox_dead_letters(
        outbox, ToolCallRecordClient(RestClient(BASE, api_key="key"))
    )
    assert resolved == 3
    assert outbox.find(received.id) is None
    assert outbox.find(frozen.id) is None
    assert outbox.find(checkpoint.id) is None
    assert outbox.find(unknown.id) is not None
    assert outbox.find(unknown.id).status is OutboxStatus.DEAD_LETTER  # type: ignore[union-attr]
    assert outbox.find(pending.id) is not None


@respx.mock
async def test_checkpoint_reconcile_replays_only_outstanding() -> None:
    outbox = InMemoryReportOutbox()
    entry = outbox.put(checkpoint_entry([client_payload("call-1"), client_payload("call-2")]))
    respx.get(RECORDS_PATH).mock(
        return_value=page([record("call-1", "waiting"), record("call-2", "success")], total=2)
    )
    adapter = CheckpointToolResultsAdapter(outbox)
    prepared = await adapter.reconcile_with_records(
        entry,
        make_checkpoint(),
        "flow-1",
        "session-1",
        ToolCallRecordClient(RestClient(BASE, api_key="key")),
    )
    assert prepared.entry is entry
    assert [item["call_id"] for item in prepared.tool_results] == ["call-1"]
    assert outbox.find(entry.id) is not None


@respx.mock
async def test_checkpoint_reconcile_unknown_conflicts_and_all_received_deletes() -> None:
    outbox = InMemoryReportOutbox()
    entry = outbox.put(checkpoint_entry([client_payload("call-1"), client_payload("call-2")]))
    respx.get(RECORDS_PATH).mock(
        return_value=page([record("call-1", "waiting"), record("call-2", "waiting")], total=2)
    )
    adapter = CheckpointToolResultsAdapter(outbox)
    records = ToolCallRecordClient(RestClient(BASE, api_key="key"))
    with pytest.raises(ReportConflictError):
        await adapter.reconcile_with_records(
            entry, make_checkpoint(), "flow-1", "session-1", records
        )
    assert outbox.find(entry.id).last_error == "call-not-waiting-or-uncertain"  # type: ignore[union-attr]

    fresh = outbox.put(checkpoint_entry([client_payload("call-1"), client_payload("call-2")]))
    respx.get(RECORDS_PATH).mock(
        return_value=page([record("call-1", "success"), record("call-2", "client_paused")], total=2)
    )
    prepared = await adapter.reconcile_with_records(
        fresh, make_checkpoint(waiting_call_ids=[]), "flow-1", "session-1", records
    )
    assert prepared.entry is None
    assert prepared.tool_results == []
    assert outbox.find(fresh.id) is None


@respx.mock
async def test_sync_reconcile_without_records_conflicts_on_not_waiting() -> None:
    outbox = InMemoryReportOutbox()
    entry = outbox.put(checkpoint_entry([client_payload("call-1"), client_payload("call-2")]))
    route = respx.get(RECORDS_PATH).mock(return_value=page([], total=0))
    adapter = CheckpointToolResultsAdapter(outbox)
    with pytest.raises(ReportConflictError):
        adapter.reconcile(entry, make_checkpoint(), "flow-1", "session-1")
    assert route.call_count == 0


@respx.mock
async def test_recover_report_checkpoint_gone_received_completes(tmp_path: Path) -> None:
    respx.get(f"{BASE}/api/v1/run/checkpoints/resumable").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(RECORDS_PATH).mock(return_value=page([record("call-1", "success")], total=1))
    agent = make_agent(tmp_path)
    entry = agent.outbox.put(checkpoint_entry([client_payload("call-1")]))
    session = agent.session("session-1")
    assert await session.recover_report(entry) is None
    assert session.state is SessionState.DONE
    assert agent.outbox.find(entry.id) is None
    await agent.aclose()


@respx.mock
async def test_recover_report_checkpoint_gone_unknown_dead_letters(tmp_path: Path) -> None:
    respx.get(f"{BASE}/api/v1/run/checkpoints/resumable").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(RECORDS_PATH).mock(return_value=page([record("call-1", "waiting")], total=1))
    agent = make_agent(tmp_path)
    entry = agent.outbox.put(checkpoint_entry([client_payload("call-1")]))
    session = agent.session("session-1")
    with pytest.raises(RecoveryError):
        await session.recover_report(entry)
    assert session.state is SessionState.ERROR
    stored = agent.outbox.find(entry.id)
    assert stored is not None
    assert stored.status is OutboxStatus.DEAD_LETTER
    assert stored.last_error == "checkpoint-not-resumable"
    await agent.aclose()


@respx.mock
async def test_recover_report_resumes_with_outstanding_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint = make_checkpoint()
    respx.get(f"{BASE}/api/v1/run/checkpoints/resumable").mock(
        return_value=httpx.Response(200, json=[checkpoint.model_dump(mode="json")])
    )
    respx.get(RECORDS_PATH).mock(
        return_value=page([record("call-1", "waiting"), record("call-2", "success")], total=2)
    )
    agent = make_agent(tmp_path)
    entry = agent.outbox.put(checkpoint_entry([client_payload("call-1"), client_payload("call-2")]))
    requests: list[ChatRequest] = []

    async def events(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield StreamEvent(event="close", data={"run_finished": True})

    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        requests.append(request.model_copy(deep=True))
        return events(request)

    monkeypatch.setattr(agent, "_open_stream", open_stream)
    session = agent.session("session-1")
    stream = await session.recover_report(entry)
    assert stream is not None
    assert [item.event async for item in stream] == ["close"]
    assert session.state is SessionState.DONE
    assert requests[0].execution_mode == "resume"
    assert requests[0].tool_results is not None
    assert [item["call_id"] for item in requests[0].tool_results] == ["call-1"]
    assert agent.outbox.find(entry.id) is None
    await agent.aclose()


@respx.mock
async def test_agent_reconcile_dead_letters(tmp_path: Path) -> None:
    respx.get(RECORDS_PATH).mock(return_value=page([record("call-1", "error")], total=1))
    agent = make_agent(tmp_path)
    entry = agent.outbox.put(client_result_entry(client_payload()))
    agent.outbox.mark_dead_letter(entry.id, "http-404")
    assert await agent.reconcile_dead_letters() == 1
    assert agent.outbox.find(entry.id) is None
    await agent.aclose()


@respx.mock
async def test_worker_connection_ready_reconciles_shared_outbox(tmp_path: Path) -> None:
    respx.get(RECORDS_PATH).mock(return_value=page([record("call-1", "success")], total=1))
    outbox = FileReportOutbox(tmp_path / "state")
    entry = outbox.put(client_result_entry(client_payload()))
    outbox.mark_dead_letter(entry.id, "http-404")
    worker = DigitalWorker(
        base_url=BASE,
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path / "workspace",
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=SimpleNamespace(validate=lambda *args: None),
        state_dir=tmp_path / "state",
    )
    await worker._connection_ready({})
    assert worker.state.value == "online"
    assert FileReportOutbox(tmp_path / "state").find(entry.id) is None
    await worker.aclose()


# --- Java R5 follow-up (backend 9a77f158e6): cancelled rejection + run/call fallback ---

FALLBACK_PATH = f"{BASE}/api/v1/run/tool-calls/run-1/call-1"


def suspend_payload(call_id: str = "call-1") -> dict[str, object]:
    payload = client_payload(call_id)
    del payload["success"]
    del payload["result"]
    del payload["error_message"]
    payload["suspend"] = {"result": {"correlation_id": "corr-1"}, "response": "等待审批"}
    return payload


@respx.mock
async def test_cancelled_dead_letter_is_discarded_without_replay() -> None:
    outbox = InMemoryReportOutbox()
    entry = outbox.put(client_result_entry(client_payload()))
    outbox.mark_dead_letter(entry.id, "http-400")
    respx.get(RECORDS_PATH).mock(return_value=page([record("call-1", "cancelled")], total=1))
    resolved = await reconcile_outbox_dead_letters(
        outbox, ToolCallRecordClient(RestClient(BASE, api_key="key"))
    )
    assert resolved == 1
    assert outbox.find(entry.id) is None


@respx.mock
async def test_rebound_message_id_falls_back_to_run_call_lookup() -> None:
    # The message-scoped query finds nothing: the backend rebound message_id
    # after cancellation (dangling-anchor settlement). The run/call-keyed
    # fallback proves the cancelled terminal state; discard, never replay.
    respx.get(RECORDS_PATH).mock(return_value=page([], total=0))
    fallback = respx.get(FALLBACK_PATH).mock(
        return_value=httpx.Response(
            200, json={"run_id": "run-1", "call_id": "call-1", "status": "cancelled"}
        )
    )
    reconciler = PlatformResultReconciler(
        ToolCallRecordClient(RestClient(BASE, api_key="key")),
        SuspendedToolCallClient(RestClient(BASE, api_key="key")),
    )
    assert (
        await reconciler.classify_client_payload(client_payload())
        is ReconcileVerdict.DISCARD_PAUSED
    )
    assert fallback.call_count == 1


@respx.mock
async def test_run_call_fallback_non_deterministic_state_stays_unknown() -> None:
    respx.get(RECORDS_PATH).mock(return_value=page([], total=0))
    respx.get(FALLBACK_PATH).mock(
        return_value=httpx.Response(
            200, json={"run_id": "run-1", "call_id": "call-1", "status": "dispatching"}
        )
    )
    reconciler = PlatformResultReconciler(
        ToolCallRecordClient(RestClient(BASE, api_key="key")),
        SuspendedToolCallClient(RestClient(BASE, api_key="key")),
    )
    assert await reconciler.classify_client_payload(client_payload()) is ReconcileVerdict.UNKNOWN


@respx.mock
async def test_run_call_fallback_failure_stays_unknown() -> None:
    respx.get(RECORDS_PATH).mock(return_value=page([], total=0))
    respx.get(FALLBACK_PATH).mock(return_value=httpx.Response(500))
    reconciler = PlatformResultReconciler(
        ToolCallRecordClient(RestClient(BASE, api_key="key")),
        SuspendedToolCallClient(RestClient(BASE, api_key="key")),
    )
    assert await reconciler.classify_client_payload(client_payload()) is ReconcileVerdict.UNKNOWN


@respx.mock
async def test_suspend_declaration_dead_letter_resolves_only_when_accepted() -> None:
    outbox = InMemoryReportOutbox()
    accepted = outbox.put(client_result_entry(suspend_payload("call-1")))
    outbox.mark_dead_letter(accepted.id, "http-404")
    unknown = outbox.put(client_result_entry(suspend_payload("call-2")))
    outbox.mark_dead_letter(unknown.id, "http-404")
    respx.get(RECORDS_PATH).mock(
        return_value=page([record("call-1", "waiting"), record("call-2", "pending")], total=2)
    )
    resolved = await reconcile_outbox_dead_letters(
        outbox, ToolCallRecordClient(RestClient(BASE, api_key="key"))
    )
    # waiting proves the declaration was accepted (never re-posted); pending
    # is not deterministic: the entry stays for manual reconciliation.
    assert resolved == 1
    assert outbox.find(accepted.id) is None
    assert outbox.find(unknown.id) is not None


@respx.mock
async def test_suspend_accepted_via_run_call_fallback_after_rebind() -> None:
    respx.get(RECORDS_PATH).mock(return_value=page([], total=0))
    respx.get(FALLBACK_PATH).mock(
        return_value=httpx.Response(
            200, json={"run_id": "run-1", "call_id": "call-1", "status": "waiting"}
        )
    )
    reconciler = PlatformResultReconciler(
        ToolCallRecordClient(RestClient(BASE, api_key="key")),
        SuspendedToolCallClient(RestClient(BASE, api_key="key")),
    )
    assert await reconciler.suspend_accepted(suspend_payload()) is True
    incomplete = suspend_payload()
    del incomplete["run_id"]
    assert await reconciler.suspend_accepted(incomplete) is False
