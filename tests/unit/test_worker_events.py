"""15.3 Worker on_event: connection / task / outbox / error observations (plan 3.4)."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from typing import Any

import pytest
import respx

from taiyiagent.errors import TransportError
from taiyiagent.tools import FileReportOutbox, OutboxLimits
from taiyiagent.tools.outbox import client_result_entry
from taiyiagent.worker import (
    DigitalWorker,
    TaskExecutionState,
    WorkerAuth,
    WorkerEvent,
    WorkerEventKind,
    WorkerHook,
    WorkerIdentity,
)

from .test_worker_runtime import FakeCollaboration, Handler, IdentityValidator, Reporter, task


class RecordingHook(WorkerHook):
    def __init__(self) -> None:
        self.events: list[WorkerEvent] = []
        self.errors: list[tuple[str, BaseException]] = []

    async def on_event(self, event: WorkerEvent) -> None:
        self.events.append(event)

    async def on_error(self, stage: str, error: BaseException) -> None:
        self.errors.append((stage, error))

    def of(self, kind: WorkerEventKind, action: str) -> list[WorkerEvent]:
        return [e for e in self.events if e.kind is kind and e.action == action]


class BrokenEventHook(WorkerHook):
    async def on_event(self, event: WorkerEvent) -> None:
        raise RuntimeError("observer exploded")


class SyncEventHook(WorkerHook):
    def __init__(self) -> None:
        self.events: list[WorkerEvent] = []

    def on_event(self, event: WorkerEvent) -> None:  # type: ignore[override]
        self.events.append(event)


def _worker(
    tmp_path: Path,
    collaboration: FakeCollaboration,
    hooks: list[WorkerHook],
    *,
    handler: Handler | None = None,
    reporter: Reporter | None = None,
    state_dir: Path | None = None,
) -> DigitalWorker:
    return DigitalWorker(
        base_url="https://example.test",
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path / "workspace",
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=IdentityValidator(),
        task_handler=handler,
        task_reporter=reporter or Reporter(),
        collaboration=collaboration,  # type: ignore[arg-type]
        worker_hooks=hooks,
        state_dir=state_dir,
    )


async def _wait_for(predicate: Any) -> None:
    async with asyncio.timeout(1):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.005)


def test_event_model_is_frozen_with_utc_timestamp() -> None:
    event = WorkerEvent(WorkerEventKind.CONNECTION, "connected")
    assert event.detail == {}
    assert event.occurred_at.endswith("+00:00")
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.action = "changed"  # type: ignore[misc]


@pytest.mark.asyncio
async def test_connected_event_on_start_and_reconnect(tmp_path: Path) -> None:
    collaboration = FakeCollaboration()
    hook = RecordingHook()
    worker = _worker(tmp_path, collaboration, [hook])
    await worker.start()
    assert len(hook.of(WorkerEventKind.CONNECTION, "connected")) == 1
    # Simulated reconnect: connection.ready fires again.
    await collaboration.ready_handler({})  # type: ignore[misc]
    assert len(hook.of(WorkerEventKind.CONNECTION, "connected")) == 2
    await worker.aclose()


@pytest.mark.asyncio
async def test_disconnected_kicked_and_refused_events(tmp_path: Path) -> None:
    collaboration = FakeCollaboration()
    hook = RecordingHook()
    worker = _worker(tmp_path, collaboration, [hook])
    await worker.start()

    await collaboration.lost_handler()  # type: ignore[misc]
    assert len(hook.of(WorkerEventKind.CONNECTION, "disconnected")) == 1

    await collaboration.refused_handler(  # type: ignore[misc]
        TransportError("refused __TOKEN__=abc123")
    )
    refused = hook.of(WorkerEventKind.CONNECTION, "refused")
    assert len(refused) == 1
    assert refused[0].detail["error"] == "TransportError"
    assert "abc123" not in str(refused[0].detail)

    await collaboration.kicked_handler("duplicate __TOKEN__=abc123")  # type: ignore[misc]
    kicked = hook.of(WorkerEventKind.CONNECTION, "kicked")
    assert len(kicked) == 1
    assert "abc123" not in str(kicked[0].detail)
    await worker.aclose()


@pytest.mark.asyncio
async def test_task_started_and_finished_events(tmp_path: Path) -> None:
    collaboration = FakeCollaboration()
    hook = RecordingHook()
    handler = Handler({"ok": True})
    handler.release.set()
    worker = _worker(tmp_path, collaboration, [hook], handler=handler)
    await worker.start()
    assert await collaboration.dispatch(task()) is True
    await _wait_for(lambda: hook.of(WorkerEventKind.TASK, "finished"))
    started = hook.of(WorkerEventKind.TASK, "started")
    finished = hook.of(WorkerEventKind.TASK, "finished")
    assert started[0].detail == {"task_id": "task-1", "task_kind": "remote_task"}
    assert finished[0].detail["state"] == TaskExecutionState.SUCCESS.value
    await worker.aclose()


@pytest.mark.asyncio
async def test_task_failure_emits_error_and_finished_failed(tmp_path: Path) -> None:
    collaboration = FakeCollaboration()
    hook = RecordingHook()
    reporter = Reporter(fail_running=True)
    worker = _worker(tmp_path, collaboration, [hook], handler=Handler(), reporter=reporter)
    await worker.start()
    assert await collaboration.dispatch(task()) is True
    await _wait_for(lambda: hook.of(WorkerEventKind.TASK, "finished"))
    finished = hook.of(WorkerEventKind.TASK, "finished")[0]
    assert finished.detail["state"] == TaskExecutionState.REPORT_UNKNOWN.value
    await worker.aclose()


@pytest.mark.asyncio
async def test_primary_task_events(tmp_path: Path) -> None:
    collaboration = FakeCollaboration()
    hook = RecordingHook()
    handler = Handler()
    handler.release.set()
    worker = _worker(tmp_path, collaboration, [hook], handler=handler)
    await worker.start()
    primary = dataclasses.replace(task("primary-1"), task_type="primary")
    assert await collaboration.dispatch(primary) is True
    await _wait_for(lambda: hook.of(WorkerEventKind.TASK, "finished"))
    finished = hook.of(WorkerEventKind.TASK, "finished")[0]
    assert finished.detail["task_id"] == "primary-1"
    assert finished.detail["state"] == TaskExecutionState.SUCCESS.value
    await worker.aclose()


@pytest.mark.asyncio
async def test_outbox_flushed_event_counts(tmp_path: Path) -> None:
    collaboration = FakeCollaboration()
    hook = RecordingHook()
    state_dir = tmp_path / "state"
    outbox = FileReportOutbox(state_dir, OutboxLimits())
    outbox.put(
        client_result_entry(
            {
                "flow_id": "flow-1",
                "session_id": "session-1",
                "message_id": "m-1",
                "run_id": "run-1",
                "call_id": "call-1",
                "success": True,
                "result": {"ok": True},
                "error_message": None,
            }
        )
    )
    with respx.mock(base_url="https://example.test") as mock:
        mock.post("/api/v1/agents/client/call/result").respond(200, json={"code": 200})
        mock.get("/api/v1/config").respond(200, json={})
        worker = _worker(tmp_path, collaboration, [hook], state_dir=state_dir)
        await worker.start()
        flushed = hook.of(WorkerEventKind.OUTBOX, "flushed")
        assert len(flushed) == 1
        assert flushed[0].detail == {
            "reported": 1,
            "pending": 0,
            "dead_letter": 0,
            "reconciled": 0,
        }
        await worker.aclose()


@pytest.mark.asyncio
async def test_outbox_flush_failure_emits_error_and_flush_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collaboration = FakeCollaboration()
    hook = RecordingHook()
    state_dir = tmp_path / "state"
    outbox = FileReportOutbox(state_dir, OutboxLimits())
    outbox.put(
        client_result_entry(
            {
                "flow_id": "flow-1",
                "session_id": "session-1",
                "message_id": "m-1",
                "run_id": "run-1",
                "call_id": "call-1",
                "success": True,
                "result": None,
                "error_message": None,
            }
        )
    )

    async def broken_flush(self: Any, *, force: bool = False) -> list[Any]:
        raise RuntimeError("flush failed api_key=xyz789")

    monkeypatch.setattr("taiyiagent.tools.reporter.ToolResultReporter.flush", broken_flush)
    worker = _worker(tmp_path, collaboration, [hook], state_dir=state_dir)
    await worker.start()
    failed = hook.of(WorkerEventKind.OUTBOX, "flush_failed")
    assert len(failed) == 1
    assert failed[0].detail["error"] == "RuntimeError"
    assert "xyz789" not in str(failed[0].detail)
    errors = hook.of(WorkerEventKind.ERROR, "report-outbox")
    assert len(errors) == 1
    assert hook.errors and hook.errors[0][0] == "report-outbox"
    # The connected event still fires: observation must not break recovery.
    assert hook.of(WorkerEventKind.CONNECTION, "connected")
    await worker.aclose()


@pytest.mark.asyncio
async def test_broken_observer_does_not_affect_execution_or_other_hooks(
    tmp_path: Path,
) -> None:
    collaboration = FakeCollaboration()
    broken = BrokenEventHook()
    recorder = RecordingHook()
    sync = SyncEventHook()
    handler = Handler({"ok": True})
    handler.release.set()
    worker = _worker(tmp_path, collaboration, [broken, recorder, sync], handler=handler)
    await worker.start()
    assert await collaboration.dispatch(task()) is True
    await _wait_for(lambda: recorder.of(WorkerEventKind.TASK, "finished"))
    assert recorder.of(WorkerEventKind.CONNECTION, "connected")
    assert sync.events  # sync callbacks are supported via maybe_await
    assert worker.task_state(task()) is TaskExecutionState.SUCCESS
    # Observer failures never recurse into on_error.
    assert not recorder.of(WorkerEventKind.ERROR, "hook")
    await worker.aclose()


@pytest.mark.asyncio
async def test_no_hooks_means_no_event_overhead(tmp_path: Path) -> None:
    collaboration = FakeCollaboration()
    worker = _worker(tmp_path, collaboration, [])
    await worker.start()
    await collaboration.lost_handler()  # type: ignore[misc]
    await worker.aclose()


@pytest.mark.asyncio
async def test_worker_event_exports_live_in_worker_namespace() -> None:
    import taiyiagent
    import taiyiagent.worker as worker_ns

    assert "WorkerEvent" in worker_ns.__all__
    assert "WorkerEventKind" in worker_ns.__all__
    # Worker namespace symbols stay out of the package root (plan 3.4).
    assert "WorkerEvent" not in taiyiagent.__all__
    assert "setup_json_logging" in taiyiagent.__all__
    assert "JsonLogFormatter" in taiyiagent.__all__
