"""TaskExecutor control paths and PlatformTaskReporter REST semantics (Phase 15.1c)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from taiyiagent.collaboration import ScheduleCancel, TaskCancel, TaskDispatch
from taiyiagent.errors import ApiError, ConfigurationError, ReportConflictError, TransportError
from taiyiagent.transport import JsonValue
from taiyiagent.worker import (
    PlatformTaskReporter,
    TaskExecutionState,
    TaskExecutor,
    WorkerAuth,
)
from taiyiagent.worker.tasks import TaskCancelledError

BASE = "https://platform.test"
TASK_PATH = f"{BASE}/api/v1/agents/client/collaborations/task-1"


def dispatch(
    task_id: str = "task-1",
    *,
    version: int = 1,
    task_type: str = "task",
    run_record_id: str = "",
) -> TaskDispatch:
    return TaskDispatch(
        task_id=task_id,
        task_kind="remote_task",
        task_type=task_type,
        version=version,
        flow_id="flow-1",
        input_value="hello",
        session_id="session-1",
        child_session_id="",
        child_run_id="",
        source_session_id="",
        source_run_id="",
        source_message_id="",
        schedule_id="",
        run_record_id=run_record_id,
        request_mode="agent",
        instance_id="",
        payload={},
    )


def cancel_request(
    task_id: str = "task-1", *, version: int = 1, request_id: str = "cancel-1"
) -> TaskCancel:
    return TaskCancel(
        task_id=task_id,
        task_kind="remote_task",
        version=version,
        source_principal_type="user",
        correlation_id="",
        cancel_request_id=request_id,
        cancel_requested_at="",
        payload={},
    )


class RecordingReporter:
    def __init__(self) -> None:
        self.events: list[tuple[str, JsonValue]] = []
        self.fail_cancelled = False

    async def running(self, task: TaskDispatch, progress: JsonValue = None) -> None:
        self.events.append(("running", progress))

    async def success(self, task: TaskDispatch, result: JsonValue) -> None:
        self.events.append(("success", result))

    async def failure(self, task: TaskDispatch, error: str) -> None:
        self.events.append(("failed", error))

    async def cancelled(self, task: TaskDispatch, cancel_request_id: str) -> None:
        if self.fail_cancelled:
            raise RuntimeError("cancel report failed")
        self.events.append(("cancelled", cancel_request_id))


class ImmediateHandler:
    def __init__(self, result: JsonValue = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls = 0

    async def execute(self, task: TaskDispatch, progress: Any) -> JsonValue:
        self.calls += 1
        await progress({"step": self.calls})
        if self.error is not None:
            raise self.error
        return self.result


class Control:
    def __init__(self, *, fail: bool = False) -> None:
        self.paused = 0
        self.resumed = 0
        self.cancelled = 0
        self.invalidated = 0
        self.fail = fail

    async def pause(self) -> None:
        self.paused += 1
        if self.fail:
            raise RuntimeError("pause failed")

    async def resume(self) -> None:
        self.resumed += 1

    async def cancel(self) -> None:
        self.cancelled += 1

    def invalidate(self) -> None:
        self.invalidated += 1


# ---------------------------------------------------------------------------
# TaskExecutor: detached execution, failure, capacity, pending cancels
# ---------------------------------------------------------------------------


async def test_execute_detached_success_and_duplicate() -> None:
    handler = ImmediateHandler({"ok": True})
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)
    result = await executor.execute_detached(dispatch())
    assert result["status"] == "success"
    assert result["result"] == {"ok": True}
    assert [name for name, _ in reporter.events] == ["running", "running", "success"]
    duplicate = await executor.execute_detached(dispatch())
    assert duplicate["status"] == "success"
    assert handler.calls == 1


async def test_execute_detached_failure_redacts_error() -> None:
    handler = ImmediateHandler(error=RuntimeError("__TOKEN__=super-secret-value failed"))
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)
    result = await executor.execute_detached(dispatch())
    assert result["status"] == "failed"
    assert "super-secret-value" not in str(result["error"])
    assert reporter.events[-1][0] == "failed"


async def test_task_cancelled_error_reports_cancelled() -> None:
    handler = ImmediateHandler(error=TaskCancelledError())
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)
    result = await executor.execute_detached(dispatch())
    assert result["status"] == "cancelled"


async def test_pending_cancel_before_dispatch_blocks_execution() -> None:
    handler = ImmediateHandler({"ok": True})
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)
    assert await executor.cancel(cancel_request(version=2)) is True
    result = await executor.execute_detached(dispatch(version=1))
    assert result["status"] == "cancelled"
    assert handler.calls == 0
    # stale pending cancel must not block a newer dispatch
    executor2 = TaskExecutor(handler, reporter)
    await executor2.cancel(cancel_request(task_id="task-2", version=1))
    result2 = await executor2.execute_detached(dispatch(task_id="task-2", version=3))
    assert result2["status"] == "success"


async def test_cancel_rejects_stale_version_and_blank_id() -> None:
    handler = ImmediateHandler({"ok": True})
    executor = TaskExecutor(handler, RecordingReporter())
    await executor.execute_detached(dispatch(version=5))
    assert await executor.cancel(cancel_request(version=1)) is False
    assert await executor.cancel(cancel_request(task_id="  ")) is False


async def test_registry_capacity_evicts_terminal_and_rejects_when_full() -> None:
    handler = ImmediateHandler({"ok": True})
    executor = TaskExecutor(handler, RecordingReporter(), registry_capacity=2)
    await executor.execute_detached(dispatch("a"))
    await executor.execute_detached(dispatch("b"))
    assert executor.registry_size == 2
    # terminal entries are evicted to make room
    await executor.execute_detached(dispatch("c"))
    assert executor.state_of(dispatch("a")) is None
    assert executor.state_of(dispatch("c")) is TaskExecutionState.SUCCESS
    with pytest.raises(ConfigurationError):
        TaskExecutor(handler, RecordingReporter(), registry_capacity=0)


async def test_higher_version_redispatch_after_terminal() -> None:
    handler = ImmediateHandler({"ok": True})
    executor = TaskExecutor(handler, RecordingReporter())
    await executor.execute_detached(dispatch(version=1))
    reservation = executor.prepare(dispatch(version=2))
    assert reservation.accepted is True
    await executor.execute(reservation)
    assert handler.calls == 2


async def test_reject_removes_reservation() -> None:
    executor = TaskExecutor(ImmediateHandler(), RecordingReporter())
    reservation = executor.prepare(dispatch())
    executor.reject(reservation)
    assert executor.state_of(dispatch()) is None


async def test_schedule_task_requires_run_record_id() -> None:
    executor = TaskExecutor(ImmediateHandler(), RecordingReporter())
    with pytest.raises(ConfigurationError):
        executor.prepare(dispatch(task_type="schedule"))
    with pytest.raises(ConfigurationError):
        executor.prepare(dispatch(task_id=" "))


# ---------------------------------------------------------------------------
# TaskExecutor: pause/resume/cancel_all, control registration, reconcile
# ---------------------------------------------------------------------------


class BlockingHandler:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.control: Control | None = None
        self.executor: TaskExecutor | None = None
        self.task: TaskDispatch | None = None

    async def execute(self, task: TaskDispatch, progress: Any) -> JsonValue:
        self.task = task
        assert self.executor is not None and self.control is not None
        await self.executor.register_control(task, self.control)
        self.started.set()
        await self.release.wait()
        return {"done": True}


async def test_pause_resume_and_control_lifecycle() -> None:
    handler = BlockingHandler()
    handler.control = Control()
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)
    handler.executor = executor
    reservation = executor.prepare(dispatch())
    runner = asyncio.create_task(executor.execute(reservation))
    await executor.attach(reservation, runner)
    await handler.started.wait()

    await executor.pause_all()
    assert handler.control.paused == 1
    assert executor.state_of(dispatch()) is TaskExecutionState.PAUSED
    await executor.resume_all()
    assert handler.control.resumed == 1
    assert executor.state_of(dispatch()) is TaskExecutionState.RUNNING

    # replacing the control invalidates the previous one
    replacement = Control()
    assert handler.task is not None
    await executor.register_control(handler.task, replacement)
    assert handler.control.invalidated == 1
    # a control for an unknown task is invalidated immediately
    orphan = Control()
    await executor.register_control(dispatch("ghost"), orphan)
    assert orphan.invalidated == 1

    executor.unregister_control(handler.task, replacement)
    assert replacement.invalidated == 1
    handler.release.set()
    assert await runner is TaskExecutionState.SUCCESS
    # registering after terminal invalidates
    late = Control()
    await executor.register_control(handler.task, late)
    assert late.invalidated == 1


async def test_pause_failure_marks_report_unknown() -> None:
    handler = BlockingHandler()
    handler.control = Control(fail=True)
    executor = TaskExecutor(handler, RecordingReporter())
    handler.executor = executor
    reservation = executor.prepare(dispatch())
    runner = asyncio.create_task(executor.execute(reservation))
    await executor.attach(reservation, runner)
    await handler.started.wait()
    await executor.pause_all()
    assert executor.state_of(dispatch()) is TaskExecutionState.REPORT_UNKNOWN
    handler.release.set()
    await runner


async def test_cancel_also_cancels_schedule_runs() -> None:
    """D6: cancel_all used to skip schedule runs, so a worker shutdown left
    them running on the platform."""
    handler = BlockingHandler()
    handler.control = Control()
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)
    handler.executor = executor
    reservation = executor.prepare(dispatch())
    runner = asyncio.create_task(executor.execute(reservation))
    await executor.attach(reservation, runner)
    await handler.started.wait()
    schedule = executor.prepare(dispatch("sched", task_type="schedule", run_record_id="run-1"))
    assert schedule.accepted is True
    await executor.cancel_all("shutdown")
    assert await runner is TaskExecutionState.CANCELLED
    assert handler.control.cancelled == 1
    assert executor.state_of(schedule.execution.task) is TaskExecutionState.CANCELLED
    assert ("cancelled", "shutdown:schedule:run-1") in reporter.events


def schedule_cancel(
    run_record_id: str = "run-1", cancel_request_id: str = "cancel-1"
) -> ScheduleCancel:
    return ScheduleCancel(
        schedule_id="schedule-1",
        run_record_id=run_record_id,
        cancel_request_id=cancel_request_id,
        cancel_requested_at="",
        payload={},
    )


async def test_schedule_cancel_stops_running_run_and_reports_cancel_request_id() -> None:
    """D6: a platform cancel of a running schedule run stops the local control
    and the cancelled confirmation carries the cancel_request_id."""
    handler = BlockingHandler()
    handler.control = Control()
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)
    handler.executor = executor
    task = dispatch("sched", task_type="schedule", run_record_id="run-1")
    reservation = executor.prepare(task)
    runner = asyncio.create_task(executor.execute(reservation))
    await executor.attach(reservation, runner)
    await handler.started.wait()
    assert await executor.schedule_cancel(schedule_cancel()) is True
    assert await asyncio.wait_for(runner, timeout=2) is TaskExecutionState.CANCELLED
    assert handler.control.cancelled == 1
    assert reporter.events[-1] == ("cancelled", "cancel-1")


async def test_schedule_cancel_before_dispatch_blocks_the_run() -> None:
    """A cancel that outruns its dispatch is kept and replayed by prepare()."""
    handler = ImmediateHandler({"ok": True})
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)
    assert await executor.schedule_cancel(schedule_cancel()) is True
    result = await executor.execute_detached(
        dispatch("sched", task_type="schedule", run_record_id="run-1")
    )
    assert result["status"] == "cancelled"
    assert handler.calls == 0
    # A different run record is unaffected.
    other = await executor.execute_detached(
        dispatch("sched", task_type="schedule", run_record_id="run-2")
    )
    assert other["status"] == "success"


async def test_schedule_cancel_is_idempotent_and_rejects_terminal_runs() -> None:
    handler = ImmediateHandler({"ok": True})
    executor = TaskExecutor(handler, RecordingReporter())
    task = dispatch("sched", task_type="schedule", run_record_id="run-1")
    await executor.execute_detached(task)
    assert executor.state_of(task) is TaskExecutionState.SUCCESS
    assert await executor.schedule_cancel(schedule_cancel()) is False
    assert await executor.schedule_cancel(schedule_cancel(run_record_id=" ")) is False
    cancelled = dispatch("sched", task_type="schedule", run_record_id="run-3")
    await executor.schedule_cancel(schedule_cancel("run-3"))
    assert (await executor.execute_detached(cancelled))["status"] == "cancelled"
    # Repeated with the same id: idempotent, never a second report.
    assert await executor.schedule_cancel(schedule_cancel("run-3")) is True
    assert executor.state_of(cancelled) is TaskExecutionState.CANCELLED


async def test_cancel_report_failure_marks_unknown_then_flush_recovers() -> None:
    reporter = RecordingReporter()
    reporter.fail_cancelled = True
    executor = TaskExecutor(ImmediateHandler(), reporter)
    executor.prepare(dispatch())
    assert await executor.cancel(cancel_request()) is True
    assert executor.state_of(dispatch()) is TaskExecutionState.REPORT_UNKNOWN
    reporter.fail_cancelled = False
    await executor.flush_unknown_reports()
    assert executor.state_of(dispatch()) is TaskExecutionState.CANCELLED


async def test_flush_unknown_failure_branch() -> None:
    class FailOnceReporter(RecordingReporter):
        def __init__(self) -> None:
            super().__init__()
            self.fail_failure = True

        async def failure(self, task: TaskDispatch, error: str) -> None:
            if self.fail_failure:
                raise RuntimeError("report failed")
            await super().failure(task, error)

    reporter = FailOnceReporter()
    executor = TaskExecutor(ImmediateHandler(error=RuntimeError("boom")), reporter)
    result = await executor.execute_detached(dispatch())
    assert result["status"] == "report_unknown"
    reporter.fail_failure = False
    await executor.flush_unknown_reports()
    assert executor.state_of(dispatch()) is TaskExecutionState.FAILED


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("success", TaskExecutionState.SUCCESS),
        ("failed", TaskExecutionState.FAILED),
        ("offline", TaskExecutionState.FAILED),
        # Phase 20.4 (S-10): timeout is a distinct terminal state, no longer
        # folded into failed.
        ("timeout", TaskExecutionState.TIMEOUT),
        ("cancelled", TaskExecutionState.CANCELLED),
        ("running", TaskExecutionState.REPORT_UNKNOWN),
    ],
)
async def test_reconcile_creates_execution_from_snapshot(
    status: str, expected: TaskExecutionState
) -> None:
    executor = TaskExecutor(ImmediateHandler(), RecordingReporter())
    executor.reconcile({"task_id": "task-1", "status": status, "version": 2})
    assert executor.state_of(dispatch()) is expected


async def test_reconcile_pending_snapshot_does_not_block_backfill_dispatch() -> None:
    """pending 快照不得占用注册表，否则排队补投的 dispatch 会被 prepare 拒绝。

    tasks.recent 会先回放同一任务的 pending 快照，紧接着下发 task.dispatch；
    若 pending 快照在注册表里占了一个非终态记录，dispatch 会被判为重复而丢弃，
    平台侧任务永远停在 pending（真实平台 2026-12-15 复现）。
    """
    handler = ImmediateHandler({"ok": True})
    executor = TaskExecutor(handler, RecordingReporter())

    executor.reconcile({"task_id": "task-1", "status": "pending", "version": 3})
    assert executor.state_of(dispatch()) is None

    reservation = executor.prepare(dispatch(version=3))
    assert reservation.accepted is True
    assert await executor.execute(reservation) is TaskExecutionState.SUCCESS


async def test_reconcile_ignores_unknown_and_stale_snapshots() -> None:
    handler = ImmediateHandler({"ok": True})
    executor = TaskExecutor(handler, RecordingReporter())
    executor.reconcile({})
    executor.reconcile({"task_id": "task-1", "status": "weird"})
    assert executor.state_of(dispatch()) is None
    await executor.execute_detached(dispatch(version=5))
    executor.reconcile({"task_id": "task-1", "status": "running", "version": 1})
    assert executor.state_of(dispatch()) is TaskExecutionState.SUCCESS
    executor.reconcile({"task_id": "task-1", "status": "cancelled", "version": 9})
    assert executor.state_of(dispatch()) is TaskExecutionState.CANCELLED
    # schedule snapshots key on run_record_id
    executor.reconcile({"run_record_id": "run-9", "status": "success"})
    assert (
        executor.state_of(dispatch("s", task_type="schedule", run_record_id="run-9"))
        is TaskExecutionState.SUCCESS
    )


# ---------------------------------------------------------------------------
# PlatformTaskReporter: REST semantics against a fake platform
# ---------------------------------------------------------------------------


def reporter_for(rest_client: httpx.AsyncClient) -> PlatformTaskReporter:
    from taiyiagent.transport import RestClient

    rest = RestClient(BASE, api_key="key", client=rest_client)
    return PlatformTaskReporter(BASE, WorkerAuth.api_key("key"), rest=rest)


@respx.mock
async def test_reporter_running_success_with_version_guard() -> None:
    snapshot = {"status": "acknowledged", "version": 7}
    respx.get(TASK_PATH).mock(return_value=httpx.Response(200, json=snapshot))
    patch = respx.patch(TASK_PATH).mock(return_value=httpx.Response(200, json={}))
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        await reporter.running(dispatch(), {"percent": 10})
        await reporter.success(dispatch(), {"answer": 42})
    bodies = [json.loads(call.request.content) for call in patch.calls]
    # D-STATE (Java 8275dca): running with progress is an in-flight progress
    # update — status_payload only, no status field (running -> running 409).
    assert bodies[0] == {
        "status_payload": {"percent": 10},
        "expected_version": 7,
    }
    assert bodies[1]["status"] == "success"
    assert bodies[1]["result_payload"] == {"answer": 42}


@respx.mock
async def test_reporter_acknowledged_and_running_transition() -> None:
    respx.get(TASK_PATH).mock(
        side_effect=[
            httpx.Response(200, json={"status": "dispatched", "version": 2}),
            httpx.Response(200, json={"status": "acknowledged", "version": 3}),
        ]
    )
    patch = respx.patch(TASK_PATH).mock(return_value=httpx.Response(200, json={}))
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        await reporter.acknowledged(dispatch())
        await reporter.running(dispatch())
    bodies = [json.loads(call.request.content) for call in patch.calls]
    assert bodies[0] == {"status": "acknowledged", "expected_version": 2}
    # Without progress, running keeps status=running (acknowledged -> running).
    assert bodies[1] == {"status": "running", "expected_version": 3}


@respx.mock
async def test_reporter_acknowledged_schedule_keeps_running() -> None:
    report = respx.post(f"{BASE}/api/v1/agents/client/schedules/runs/run-1/report").mock(
        return_value=httpx.Response(200, json={})
    )
    task = dispatch("sched", task_type="schedule", run_record_id="run-1")
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        await reporter.acknowledged(task)
    assert json.loads(report.calls[0].request.content) == {"status": "running"}


@respx.mock
async def test_reporter_skips_when_terminal_already_matches() -> None:
    snapshot = {
        "status": "success",
        "version": 3,
        "result_payload": {"answer": 42},
    }
    respx.get(TASK_PATH).mock(return_value=httpx.Response(200, json=snapshot))
    patch = respx.patch(TASK_PATH).mock(return_value=httpx.Response(200, json={}))
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        await reporter.success(dispatch(), {"answer": 42})
    assert patch.call_count == 0


@respx.mock
async def test_reporter_conflict_when_terminal_differs() -> None:
    respx.get(TASK_PATH).mock(
        return_value=httpx.Response(200, json={"status": "cancelled", "version": 3})
    )
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        with pytest.raises(ReportConflictError):
            await reporter.success(dispatch(), {"answer": 42})


@respx.mock
async def test_reporter_retries_once_on_409() -> None:
    respx.get(TASK_PATH).mock(
        side_effect=[
            httpx.Response(200, json={"status": "pending", "version": 1}),
            httpx.Response(200, json={"status": "running", "version": 2}),
        ]
    )
    patch = respx.patch(TASK_PATH).mock(
        side_effect=[
            httpx.Response(409, json={"detail": "version conflict"}),
            httpx.Response(200, json={}),
        ]
    )
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        await reporter.running(dispatch())
    assert patch.call_count == 2
    assert json.loads(patch.calls[1].request.content)["expected_version"] == 2


@respx.mock
async def test_reporter_gives_up_after_second_409() -> None:
    respx.get(TASK_PATH).mock(
        return_value=httpx.Response(200, json={"status": "pending", "version": 1})
    )
    respx.patch(TASK_PATH).mock(return_value=httpx.Response(409, json={"detail": "conflict"}))
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        with pytest.raises(ApiError) as excinfo:
            await reporter.running(dispatch())
    assert excinfo.value.status_code == 409


@respx.mock
async def test_reporter_failure_payload_redacts_secrets() -> None:
    respx.get(TASK_PATH).mock(
        return_value=httpx.Response(200, json={"status": "running", "version": 1})
    )
    patch = respx.patch(TASK_PATH).mock(return_value=httpx.Response(200, json={}))
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        await reporter.failure(dispatch(), "bad __TOKEN__=leaked-secret")
    bodies = [json.loads(call.request.content) for call in patch.calls]
    assert "leaked-secret" not in bodies[0]["error_message"]


@respx.mock
async def test_reporter_cancelled_uses_ws_channel_and_repeats_without_resending() -> None:
    # D-AI4-CANCEL (Java 0a75f3a): REST is snapshot-read only, never PATCH
    # (backend schema rejects cancelled with 422).
    snapshot: dict[str, Any] = {"status": "running", "version": 9}
    get = respx.get(TASK_PATH).mock(side_effect=lambda request: httpx.Response(200, json=snapshot))
    patch = respx.patch(TASK_PATH).mock(return_value=httpx.Response(200, json={}))
    sent: list[tuple[str, str, int | None]] = []

    async def sender(task_id: str, request_id: str, version: int | None) -> None:
        sent.append((task_id, request_id, version))
        # Simulate the platform persisting cancelled after WS delivery
        # (backend _resolve_feedback_status).
        snapshot.update(
            status="cancelled", version=10, status_payload={"cancel_request_id": request_id}
        )

    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client).set_cancelled_status_sender(sender)
        await reporter.cancelled(dispatch(), "cancel-1")
        await reporter.cancelled(dispatch(), "cancel-1")
    assert sent == [("task-1", "cancel-1", 9)]
    assert get.call_count == 2
    assert patch.call_count == 0


FEEDBACK_PATH = TASK_PATH + "/feedback"


def _cancelled_reporter(client: httpx.AsyncClient) -> PlatformTaskReporter:
    reporter = reporter_for(client).set_cancelled_feedback_identity("client-1", "device-1")
    assert isinstance(reporter, PlatformTaskReporter)
    return reporter


@respx.mock
async def test_reporter_cancelled_prefers_rest_feedback() -> None:
    # Java f85c875: POST .../feedback is the primary channel; the WS sender
    # is only the fallback. The body mirrors the backend feedback face.
    snapshot: dict[str, Any] = {"status": "running", "version": 9}
    respx.get(TASK_PATH).mock(side_effect=lambda request: httpx.Response(200, json=snapshot))

    def accept(request: httpx.Request) -> httpx.Response:
        snapshot.update(status="cancelled", version=10)
        return httpx.Response(200, json={"task_id": "task-1", "accepted": True})

    feedback = respx.post(FEEDBACK_PATH).mock(side_effect=accept)

    async def sender(task_id: str, request_id: str, version: int | None) -> None:
        raise AssertionError("the WS sender is only the fallback")

    async with httpx.AsyncClient() as client:
        await (
            _cancelled_reporter(client)
            .set_cancelled_status_sender(sender)
            .cancelled(dispatch(), "cancel-1")
        )
    assert feedback.call_count == 1
    assert json.loads(feedback.calls[0].request.content) == {
        "status": "cancelled",
        "client_id": "client-1",
        "device_id": "device-1",
        "status_payload": {"cancel_request_id": "cancel-1"},
        "expected_version": 9,
        "event": "status",
    }


@respx.mock
@pytest.mark.parametrize("accepted", [False, True])
async def test_reporter_cancelled_falls_back_to_ws_when_rest_does_not_settle(
    accepted: bool,
) -> None:
    # A rejected feedback call (here 403: a tyac- credential outside the
    # route whitelist) or an accepted call that the snapshot does not show
    # as cancelled both leave the WS sender to confirm.
    snapshot: dict[str, Any] = {"status": "running", "version": 9}
    respx.get(TASK_PATH).mock(side_effect=lambda request: httpx.Response(200, json=snapshot))
    respx.post(FEEDBACK_PATH).mock(
        return_value=(
            httpx.Response(200, json={"task_id": "task-1", "accepted": True})
            if accepted
            else httpx.Response(403, json={"detail": "forbidden"})
        )
    )
    sent: list[int | None] = []

    async def sender(task_id: str, request_id: str, version: int | None) -> None:
        sent.append(version)
        snapshot.update(status="cancelled", version=10)

    async with httpx.AsyncClient() as client:
        await (
            _cancelled_reporter(client)
            .set_cancelled_status_sender(sender)
            .cancelled(dispatch(), "cancel-1")
        )
    assert sent == [9]


@respx.mock
async def test_reporter_cancelled_feedback_conflict_rereads_once_then_raises() -> None:
    respx.get(TASK_PATH).mock(
        side_effect=[
            httpx.Response(200, json={"status": "running", "version": 9}),
            httpx.Response(200, json={"status": "running", "version": 10}),
        ]
    )
    feedback = respx.post(FEEDBACK_PATH).mock(
        return_value=httpx.Response(409, json={"detail": "version conflict"})
    )

    async def sender(task_id: str, request_id: str, version: int | None) -> None:
        raise AssertionError("a version conflict must not be masked by the WS fallback")

    async with httpx.AsyncClient() as client:
        reporter = _cancelled_reporter(client).set_cancelled_status_sender(sender)
        # the conflict is retried once with the re-read version, then raised
        with pytest.raises(ApiError) as excinfo:
            await reporter.cancelled(dispatch(), "cancel-1")
    assert excinfo.value.status_code == 409
    assert [json.loads(call.request.content)["expected_version"] for call in feedback.calls] == [
        9,
        10,
    ]


@respx.mock
async def test_reporter_cancelled_feedback_401_is_not_treated_as_unavailable() -> None:
    # Java 8ec6e70: 401 must reach the credential refresh instead of being
    # masked by a WS fallback that would report under a stale identity.
    respx.get(TASK_PATH).mock(
        return_value=httpx.Response(200, json={"status": "running", "version": 9})
    )
    respx.post(FEEDBACK_PATH).mock(return_value=httpx.Response(401, json={"detail": "expired"}))

    async def sender(task_id: str, request_id: str, version: int | None) -> None:
        raise AssertionError("a 401 must not fall back to the WS sender")

    async with httpx.AsyncClient() as client:
        reporter = _cancelled_reporter(client).set_cancelled_status_sender(sender)
        with pytest.raises(ApiError) as excinfo:
            await reporter.cancelled(dispatch(), "cancel-1")
    assert excinfo.value.status_code == 401


@respx.mock
async def test_reporter_cancelled_without_sender_raises_for_report_unknown() -> None:
    respx.get(TASK_PATH).mock(
        return_value=httpx.Response(200, json={"status": "running", "version": 9})
    )
    patch = respx.patch(TASK_PATH).mock(return_value=httpx.Response(200, json={}))
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        with pytest.raises(TransportError, match="no sender wired"):
            await reporter.cancelled(dispatch(), "cancel-1")
    assert patch.call_count == 0


@respx.mock
async def test_reporter_cancelled_sender_failure_propagates_and_terminal_short_circuits() -> None:
    snapshot: dict[str, Any] = {"status": "running", "version": 9}
    respx.get(TASK_PATH).mock(side_effect=lambda request: httpx.Response(200, json=snapshot))
    calls = 0

    async def sender(task_id: str, request_id: str, version: int | None) -> None:
        nonlocal calls
        calls += 1
        raise TransportError("Collaboration WS not connected; task.status undeliverable")

    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client).set_cancelled_status_sender(sender)
        with pytest.raises(TransportError, match="undeliverable"):
            await reporter.cancelled(dispatch(), "cancel-1")
        assert calls == 1
        # Platform already cancelled with the same request id: idempotent
        # short-circuit, the sender is never invoked again.
        snapshot.update(
            status="cancelled", version=10, status_payload={"cancel_request_id": "cancel-1"}
        )
        await reporter.cancelled(dispatch(), "cancel-1")
        assert calls == 1


@respx.mock
async def test_reporter_cancelled_conflicts_with_other_terminal() -> None:
    respx.get(TASK_PATH).mock(
        return_value=httpx.Response(200, json={"status": "success", "version": 3})
    )

    async def sender(task_id: str, request_id: str, version: int | None) -> None:
        raise AssertionError("sender must not run for a conflicting terminal snapshot")

    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client).set_cancelled_status_sender(sender)
        with pytest.raises(ReportConflictError):
            await reporter.cancelled(dispatch(), "cancel-1")


@respx.mock
async def test_reporter_cancelled_top_level_request_id_wins_over_nested() -> None:
    # Java 0a75f3a matchesTerminal parity: the top-level cancel_request_id is
    # authoritative; the nested status_payload value is only a fallback when
    # the top-level field is absent/empty. A mismatching top-level id must
    # NOT short-circuit via the nested payload (it hits requireMutable and
    # raises ReportConflictError for a cancelled snapshot).
    respx.get(TASK_PATH).mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "cancelled",
                "version": 10,
                "cancel_request_id": "cancel-other",
                "status_payload": {"cancel_request_id": "cancel-1"},
            },
        )
    )

    async def sender(task_id: str, request_id: str, version: int | None) -> None:
        raise AssertionError("sender must not run for a terminal snapshot")

    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client).set_cancelled_status_sender(sender)
        with pytest.raises(ReportConflictError):
            await reporter.cancelled(dispatch(), "cancel-1")


@respx.mock
async def test_reporter_cancelled_empty_top_level_falls_back_to_nested() -> None:
    # Backend cancelled_before_dispatch snapshots may carry an empty
    # top-level cancel_request_id; the nested payload then provides the
    # idempotent short-circuit (Java parity).
    respx.get(TASK_PATH).mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "cancelled",
                "version": 2,
                "cancel_request_id": "",
                "status_payload": {"cancel_request_id": "cancel-1"},
            },
        )
    )

    async def sender(task_id: str, request_id: str, version: int | None) -> None:
        raise AssertionError("idempotent short-circuit must skip the sender")

    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client).set_cancelled_status_sender(sender)
        await reporter.cancelled(dispatch(), "cancel-1")


@respx.mock
async def test_reporter_schedule_routes() -> None:
    report = respx.post(f"{BASE}/api/v1/agents/client/schedules/runs/run-1/report").mock(
        return_value=httpx.Response(200, json={})
    )
    task = dispatch("sched", task_type="schedule", run_record_id="run-1")
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        await reporter.running(task)
        await reporter.success(task, {"ok": True})
        await reporter.failure(task, "boom")
        await reporter.cancelled(task, "cancel-1")
    bodies = [json.loads(call.request.content) for call in report.calls]
    assert [body["status"] for body in bodies] == ["running", "success", "failed", "cancelled"]
    assert bodies[1]["result_payload"] == {"ok": True}
    assert bodies[3]["status_payload"] == {"cancel_request_id": "cancel-1"}


async def test_worker_default_schedule_sender_maps_statuses_to_ws(
    tmp_path: Path,  # noqa: ARG001
) -> None:
    """S-7: DigitalWorker's default sender maps the five schedule statuses onto
    the WS task.* events and raises when the send is not possible, so the
    report reaches REPORT_UNKNOWN compensation instead of being dropped."""
    from types import SimpleNamespace

    from taiyiagent.worker import ScheduleStatusReport, WorkerAuth, WorkerIdentity
    from taiyiagent.worker.worker import DigitalWorker

    calls: list[tuple[object, ...]] = []
    delivered = True

    async def aclose() -> None:
        return None

    async def status(schedule_id: str, run_record_id: str, value: str, **extra: object) -> bool:
        calls.append(("status", schedule_id, run_record_id, value, extra))
        return delivered

    async def result(schedule_id: str, run_record_id: str, value: object) -> bool:
        calls.append(("result", schedule_id, run_record_id, value))
        return delivered

    async def error(schedule_id: str, run_record_id: str, value: str) -> bool:
        calls.append(("error", schedule_id, run_record_id, value))
        return delivered

    worker = DigitalWorker(
        base_url=BASE,
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path / "workspace",
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=SimpleNamespace(validate=lambda *args: None),
    )
    try:
        with pytest.raises(TransportError, match="not started"):
            await worker._send_schedule_status(
                ScheduleStatusReport("s1", "run-1", "success", {"text": "ok"})
            )
        worker._collaboration = SimpleNamespace(  # type: ignore[assignment]
            send_schedule_status=status,
            send_schedule_result=result,
            send_schedule_error=error,
            aclose=aclose,
        )
        report = ScheduleStatusReport
        await worker._send_schedule_status(report("s1", "run-1", "running"))
        await worker._send_schedule_status(report("s1", "run-1", "success", {"text": "ok"}))
        await worker._send_schedule_status(report("s1", "run-1", "failed", None, "boom"))
        await worker._send_schedule_status(report("s1", "run-1", "timeout", None, "slow", 1500))
        await worker._send_schedule_status(
            report("s1", "run-1", "cancelled", None, None, None, "cancel-1")
        )
        assert [call[0] for call in calls] == ["status", "result", "error", "status", "status"]
        assert calls[3][3] == "timeout" and calls[3][4] == {
            "duration_ms": 1500,
            "cancel_request_id": None,
        }
        assert calls[4][3] == "cancelled" and calls[4][4] == {
            "duration_ms": None,
            "cancel_request_id": "cancel-1",
        }
        with pytest.raises(ConfigurationError, match="Unsupported schedule report status"):
            await worker._send_schedule_status(report("s1", "run-1", "paused"))
        delivered = False
        with pytest.raises(TransportError, match="unavailable"):
            await worker._send_schedule_status(report("s1", "run-1", "running"))
    finally:
        await worker.aclose()


async def test_reporter_requires_identifiers() -> None:
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        with pytest.raises(ConfigurationError):
            await reporter.running(dispatch(task_id=" "))
        with pytest.raises(ConfigurationError):
            await reporter.running(dispatch("s", task_type="schedule", run_record_id=" "))


@respx.mock
async def test_reporter_rejects_non_object_snapshot() -> None:
    respx.get(TASK_PATH).mock(return_value=httpx.Response(200, json=["not", "an", "object"]))
    async with httpx.AsyncClient() as client:
        reporter = reporter_for(client)
        with pytest.raises(ConfigurationError):
            await reporter.running(dispatch())
