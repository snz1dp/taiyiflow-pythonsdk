from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from ..collaboration import ScheduleCancel, TaskCancel, TaskDispatch
from ..errors import ApiError, ConfigurationError, ReportConflictError, TransportError, redact
from ..transport import CollaborationTaskClient, JsonObject, JsonValue, RestClient, ScheduleClient
from .auth import WorkerAuth

if TYPE_CHECKING:
    from ..otel import OtelIntegration

log = logging.getLogger(__name__)


class TaskExecutionState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    SUCCESS = "success"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    REPORT_UNKNOWN = "report_unknown"


class TaskCancelledError(Exception):
    pass


class TaskTimeoutError(Exception):
    """Client-side schedule budget exhausted (Phase 20.4, Java S-10).

    The backend asyncio.wait_for only covers server-routed schedules; WS
    dispatched tasks rely on the client's own budget. The handler interrupts
    local execution and raises this so TaskExecutor reports the ``timeout``
    terminal status instead of ``failed``. ``duration_ms`` is the measured
    run time reported alongside the terminal status.
    """

    def __init__(self, message: str = "", duration_ms: int = 0) -> None:
        super().__init__(message)
        self.duration_ms = duration_ms


class TaskDetachedError(Exception):
    """Local-only shutdown detach (Phase 17.7, Java TaskDetachedException parity).

    The worker releases its execution slot without cancelling or reporting the
    platform run. The task stays RUNNING server-side and a restarted instance
    re-adopts it. Never reported as a terminal task status.
    """


class TaskControl(Protocol):
    async def pause(self) -> None: ...

    async def resume(self) -> None: ...

    async def cancel(self) -> None: ...

    async def detach(self) -> None:
        """Local-only detach for worker shutdown/restart: stop occupying the
        local execution slot without cancelling the platform run. Default
        falls back to cancel for controls without detach support (Java
        TaskControl.detach default method parity)."""
        await self.cancel()

    def invalidate(self) -> None: ...


ProgressReporter = Callable[[JsonValue], Awaitable[None]]

CancelledStatusSender = Callable[[str, str, int | None], Awaitable[None]]
"""Sends task.status(status=cancelled) over the collaboration WS (D-AI4-CANCEL).

Arguments: (task_id, cancel_request_id, expected_version). Must raise when
undeliverable: the backend REST PATCH schema rejects cancelled (422), so the
WS channel is authoritative; a missing sender / disconnected socket must
surface as REPORT_UNKNOWN for flush_unknown_reports() compensation, never a
silent drop (Java 0a75f3a CancelledStatusSender parity).
"""

ScheduleStatusSender = Callable[["ScheduleStatusReport"], Awaitable[None]]
"""Sends a schedule run report over the collaboration WS (Java S-7).

Must raise when undeliverable (no plugin / disconnected socket): the report
then surfaces as REPORT_UNKNOWN for flush_unknown_reports() compensation after
connection.ready, never as a silent drop.
"""


@dataclass(frozen=True, slots=True)
class ScheduleStatusReport:
    schedule_id: str
    run_record_id: str
    status: str
    result: JsonObject | None = None
    error: str | None = None
    duration_ms: int | None = None
    cancel_request_id: str | None = None


class WorkerTaskHandler(Protocol):
    def execute(
        self,
        task: TaskDispatch,
        progress: ProgressReporter,
    ) -> Awaitable[JsonValue]: ...


class TaskReporter(Protocol):
    async def acknowledged(self, task: TaskDispatch) -> None:
        """Report dispatched -> acknowledged (Java R5 D-STATE, 8275dca).

        The platform lifecycle is dispatched -> acknowledged -> running ->
        success. The WS ``task.ack`` sent on dispatch acceptance already moves
        the task to acknowledged, so TaskExecutor only reports running;
        custom reporters may override this for REST-only flows. The default
        falls back to running for compatibility.
        """
        await self.running(task)

    async def running(self, task: TaskDispatch, progress: JsonValue = None) -> None: ...

    async def success(self, task: TaskDispatch, result: JsonValue) -> None: ...

    async def failure(self, task: TaskDispatch, error: str) -> None: ...

    async def timeout(self, task: TaskDispatch, error: str, duration_ms: int = 0) -> None:
        """Client-side budget exhaustion (Phase 20.4, S-10). Only schedule run
        records accept the ``timeout`` terminal status; other tasks fall back
        to failure so custom reporters keep working unchanged."""
        await self.failure(task, error)

    async def cancelled(self, task: TaskDispatch, cancel_request_id: str) -> None: ...


@dataclass
class _Execution:
    key: str
    task: TaskDispatch
    state: TaskExecutionState = TaskExecutionState.QUEUED
    runner: asyncio.Task[None] | None = None
    control: TaskControl | None = None
    handler_started: bool = False
    cancel_requested: bool = False
    pause_requested: bool = False
    cancel_request_id: str = ""
    pending_status: str | None = None
    pending_duration_ms: int = 0
    pending_result: JsonValue = None
    pending_error: str | None = None
    result: JsonValue = None
    error: str | None = None
    completed_at: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def terminal(self) -> bool:
        return self.state in {
            TaskExecutionState.SUCCESS,
            TaskExecutionState.FAILED,
            TaskExecutionState.TIMEOUT,
            TaskExecutionState.CANCELLED,
        }


@dataclass(frozen=True)
class TaskReservation:
    execution: _Execution
    accepted: bool


class TaskExecutor:
    def __init__(
        self,
        handler: WorkerTaskHandler,
        reporter: TaskReporter,
        *,
        registry_capacity: int = 1024,
    ) -> None:
        if registry_capacity <= 0:
            raise ConfigurationError("Task registry capacity must be positive")
        self._handler = handler
        self._reporter = reporter
        self._registry_capacity = registry_capacity
        self._executions: dict[str, _Execution] = {}
        # Cancels may arrive before the dispatch is registered; remember them so
        # prepare() can refuse to start, mirroring the platform cancel registry.
        self._pending_cancels: OrderedDict[str, TaskCancel] = OrderedDict()
        # Optional OpenTelemetry wiring (taiyiagent.otel.setup(worker=...)).
        self._otel: OtelIntegration | None = None

    def prepare(self, task: TaskDispatch) -> TaskReservation:
        key = _task_key(task)
        self._evict_terminal()
        current = self._executions.get(key)
        if current is not None and not (current.terminal and task.version > current.task.version):
            return TaskReservation(current, False)
        if len(self._executions) >= self._registry_capacity and key not in self._executions:
            return TaskReservation(_Execution(key, task), False)
        execution = _Execution(key, task)
        self._executions[key] = execution
        self._apply_pending_cancel(execution)
        return TaskReservation(execution, True)

    def _apply_pending_cancel(self, execution: _Execution) -> None:
        pending = self._pending_cancels.pop(execution.key, None)
        if pending is None:
            return
        if (
            pending.version > 0
            and execution.task.version > 0
            and pending.version < execution.task.version
        ):
            return
        if pending.version > execution.task.version:
            execution.task = replace(execution.task, version=pending.version)
        execution.cancel_requested = True
        execution.cancel_request_id = pending.cancel_request_id

    def _put_pending_cancel(self, key: str, cancel: TaskCancel) -> None:
        self._pending_cancels[key] = cancel
        while len(self._pending_cancels) > self._registry_capacity:
            oldest_key, _ = self._pending_cancels.popitem(last=False)
            log.warning(
                "Pending cancel registry exceeded capacity %s; evicting oldest cancel for %s "
                "which may now start unchecked",
                self._registry_capacity,
                oldest_key,
            )

    async def attach(self, reservation: TaskReservation, runner: asyncio.Task[None]) -> None:
        execution = reservation.execution
        handler_started = execution.handler_started
        execution.runner = runner
        if execution.cancel_requested:
            runner.cancel()
            if not handler_started:
                await self._complete_cancellation(execution)

    def reject(self, reservation: TaskReservation) -> None:
        if reservation.accepted:
            self._executions.pop(reservation.execution.key, None)

    async def execute(self, reservation: TaskReservation) -> TaskExecutionState:
        otel = self._otel
        if otel is None:
            return await self._execute(reservation)
        task = reservation.execution.task
        span = otel.begin_task(task.task_id, task.task_kind)
        error: BaseException | None = None
        try:
            state = await self._execute(reservation)
            return state
        except BaseException as exc:
            error = exc
            raise
        finally:
            otel.end_task(span, reservation.execution.state, error)

    async def _execute(self, reservation: TaskReservation) -> TaskExecutionState:
        execution = reservation.execution
        if not reservation.accepted:
            return execution.state
        async with execution.lock:
            cancelled = execution.cancel_requested
            if not cancelled:
                if execution.state is not TaskExecutionState.QUEUED:
                    return execution.state
                execution.handler_started = True
                execution.state = TaskExecutionState.RUNNING
        if cancelled:
            return await self._complete_cancellation(execution)
        try:
            # Java R5 D-STATE (8275dca): the platform lifecycle is
            # dispatched -> acknowledged -> running -> success. The WS
            # task.ack sent on dispatch acceptance already moved the task to
            # acknowledged, so only report running here (acknowledged ->
            # running). Never REST-report acknowledged again (409), and never
            # jump dispatched -> running (409).
            await self._reporter.running(execution.task)
        except asyncio.CancelledError:
            if not execution.cancel_requested:
                raise
            return await self._complete_cancellation(execution)
        except Exception:
            if execution.cancel_requested:
                return await self._complete_cancellation(execution)
            execution.state = TaskExecutionState.REPORT_UNKNOWN
            return execution.state
        # A cancel may land during the running-report REST window, before the handler
        # registers its control; never start the handler for an already-cancelled task.
        if execution.cancel_requested:
            return await self._complete_cancellation(execution)
        try:
            result = await self._handler.execute(
                execution.task,
                lambda progress: self._progress(execution, progress),
            )
        except asyncio.CancelledError:
            if execution.cancel_requested:
                return await self._complete_cancellation(execution)
            raise
        except TaskCancelledError:
            return await self._complete_cancellation(execution)
        except TaskTimeoutError as exc:
            if execution.cancel_requested:
                return await self._complete_cancellation(execution)
            return await self._complete_timeout(execution, str(exc), exc.duration_ms)
        except TaskDetachedError:
            # Local shutdown detach: never report a terminal status; the
            # platform run stays RUNNING for restart re-adoption.
            async with execution.lock:
                execution.state = TaskExecutionState.REPORT_UNKNOWN
                execution.pending_status = None
            return execution.state
        except Exception as exc:
            if execution.cancel_requested:
                return await self._complete_cancellation(execution)
            return await self._complete_failure(execution, str(exc))
        if execution.cancel_requested:
            return await self._complete_cancellation(execution)
        return await self._complete_success(execution, result)

    async def execute_detached(self, task: TaskDispatch) -> JsonObject:
        reservation = self.prepare(task)
        execution = reservation.execution
        if not reservation.accepted:
            return _execution_result(execution)

        async def run() -> None:
            await self.execute(reservation)

        runner = asyncio.create_task(run())
        await self.attach(reservation, runner)
        try:
            await runner
        except asyncio.CancelledError:
            if not runner.cancelled() or not execution.cancel_requested:
                raise
        return _execution_result(execution)

    def state_of(self, task: TaskDispatch) -> TaskExecutionState | None:
        execution = self._executions.get(_task_key(task))
        return execution.state if execution is not None else None

    def state_of_task_id(self, task_id: str) -> TaskExecutionState | None:
        """Local state of a collaboration task id; None when this worker has no record."""
        if not task_id.strip():
            return None
        execution = self._executions.get(f"task:{task_id}")
        return execution.state if execution is not None else None

    async def register_control(self, task: TaskDispatch, control: TaskControl) -> None:
        execution = self._executions.get(_task_key(task))
        if execution is None or execution.task is not task:
            control.invalidate()
            return
        async with execution.lock:
            if execution.terminal:
                control.invalidate()
                return
            previous = execution.control
            execution.control = control
            if previous is not None and previous is not control:
                previous.invalidate()
            cancel = execution.cancel_requested
            pause = execution.pause_requested
        try:
            if cancel:
                await control.cancel()
            elif pause:
                await control.pause()
        except asyncio.CancelledError:
            raise
        except Exception:
            execution.state = TaskExecutionState.REPORT_UNKNOWN

    def unregister_control(self, task: TaskDispatch, control: TaskControl) -> None:
        execution = self._executions.get(_task_key(task))
        if execution is not None and execution.control is control:
            execution.control = None
        control.invalidate()

    async def cancel(self, cancel: TaskCancel) -> bool:
        if not cancel.task_id.strip():
            return False
        return await self._cancel_key(
            f"task:{cancel.task_id}", cancel.version, cancel.cancel_request_id
        )

    async def schedule_cancel(self, cancel: ScheduleCancel) -> bool:
        """Platform cancel of a schedule run, anchored on run_record_id (D6).

        A cancel that arrives before the dispatch is remembered and replayed by
        prepare(), so the run is refused instead of started."""
        if not cancel.run_record_id.strip():
            return False
        return await self._cancel_key(
            f"schedule:{cancel.run_record_id}", 0, cancel.cancel_request_id
        )

    async def _cancel_key(self, key: str, version: int, cancel_request_id: str) -> bool:
        execution = self._executions.get(key)
        if execution is None:
            self._put_pending_cancel(
                key,
                TaskCancel(
                    task_id="",
                    task_kind="",
                    version=version,
                    source_principal_type="",
                    correlation_id="",
                    cancel_request_id=cancel_request_id,
                    cancel_requested_at="",
                    payload={},
                ),
            )
            execution = self._executions.get(key)
            if execution is None:
                return True
        self._pending_cancels.pop(key, None)
        async with execution.lock:
            if version > 0 and execution.task.version > 0 and version < execution.task.version:
                return False
            if cancel_request_id and cancel_request_id == execution.cancel_request_id:
                return True
            if execution.state is TaskExecutionState.CANCELLED:
                return True
            if version > execution.task.version:
                execution.task = replace(execution.task, version=version)
            if execution.terminal:
                return False
            execution.cancel_requested = True
            execution.cancel_request_id = cancel_request_id
        if not execution.handler_started:
            if execution.runner is not None:
                execution.runner.cancel()
            await self._complete_cancellation(execution)
            return True
        try:
            if execution.control is not None:
                await execution.control.cancel()
        except asyncio.CancelledError:
            raise
        except Exception:
            execution.state = TaskExecutionState.REPORT_UNKNOWN
            return True
        finally:
            if execution.runner is not None:
                execution.runner.cancel()
        await self._complete_cancellation(execution)
        return True

    async def pause_all(self) -> None:
        for execution in list(self._executions.values()):
            if execution.control is None or execution.state is not TaskExecutionState.RUNNING:
                continue
            try:
                await execution.control.pause()
                execution.pause_requested = True
                execution.state = TaskExecutionState.PAUSED
            except Exception:
                execution.state = TaskExecutionState.REPORT_UNKNOWN

    async def resume_all(self) -> None:
        for execution in list(self._executions.values()):
            if (
                execution.control is None
                or execution.state is not TaskExecutionState.PAUSED
                or execution.cancel_requested
            ):
                continue
            try:
                await execution.control.resume()
                execution.pause_requested = False
                execution.state = TaskExecutionState.RUNNING
            except Exception:
                execution.state = TaskExecutionState.REPORT_UNKNOWN

    async def cancel_all(self, request_prefix: str) -> None:
        for execution in list(self._executions.values()):
            if execution.terminal:
                continue
            if execution.task.task_type == "schedule":
                await self.schedule_cancel(
                    ScheduleCancel(
                        schedule_id=execution.task.schedule_id,
                        run_record_id=execution.task.run_record_id,
                        cancel_request_id=f"{request_prefix}:{execution.key}",
                        cancel_requested_at="",
                        payload={},
                    )
                )
                continue
            cancel = TaskCancel(
                task_id=execution.task.task_id,
                task_kind=execution.task.task_kind,
                version=execution.task.version,
                source_principal_type="worker",
                correlation_id="",
                cancel_request_id=f"{request_prefix}:{execution.key}",
                cancel_requested_at="",
                payload={},
            )
            await self.cancel(cancel)

    async def detach_all(self) -> None:
        """Local-only shutdown detach (Phase 17.7, Java TaskExecutor.detachAll).

        Release local execution slots without cancelling or reporting to the
        platform: tasks stay RUNNING server-side; a restarted instance
        re-adopts frozen runs via waiting-task reconciliation and active runs
        via attach/resume. Never use for user-requested cancels.
        """
        for execution in list(self._executions.values()):
            if execution.terminal:
                continue
            control = execution.control
            try:
                if control is not None:
                    await control.detach()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("Local detach failed for %s", execution.key, exc_info=True)
            if execution.runner is not None:
                execution.runner.cancel()
            async with execution.lock:
                # REPORT_UNKNOWN is non-terminal and never reported; restart
                # reconciliation re-establishes the authoritative state from
                # the platform snapshot.
                execution.state = TaskExecutionState.REPORT_UNKNOWN
                execution.pending_status = None

    async def complete_adopted(
        self, task: TaskDispatch, result: JsonValue = None, error: str | None = None
    ) -> TaskExecutionState | None:
        """Terminal outcome for an adopted (restart-reconciled) task whose
        original execute() loop unwound during the previous instance's local
        detach (Phase 17.7, Java completeAdopted). Reports exactly once and
        never re-executes the task."""
        key = _task_key(task)
        execution = self._executions.get(key)
        if execution is None:
            execution = _Execution(key, task)
            self._executions[key] = execution
        async with execution.lock:
            if execution.terminal or execution.cancel_requested:
                return execution.state
        if error is None:
            return await self._complete_success(execution, result)
        return await self._complete_failure(execution, error)

    async def flush_unknown_reports(self) -> None:
        for execution in list(self._executions.values()):
            if execution.state is not TaskExecutionState.REPORT_UNKNOWN:
                continue
            if execution.pending_status == "success":
                await self._complete_success(execution, execution.pending_result)
            elif execution.pending_status == "failed":
                await self._complete_failure(execution, execution.pending_error or "")
            elif execution.pending_status == "timeout":
                await self._complete_timeout(
                    execution, execution.pending_error or "", execution.pending_duration_ms
                )
            elif execution.pending_status == "cancelled":
                await self._complete_cancellation(execution)

    def reconcile(self, snapshot: JsonObject) -> None:
        task_id = _text(snapshot, "task_id") or _text(snapshot, "id")
        run_record_id = _text(snapshot, "run_record_id")
        key = f"schedule:{run_record_id}" if run_record_id else f"task:{task_id}"
        if not task_id and not run_record_id:
            return
        status = snapshot.get("status")
        # A ``pending`` snapshot must NOT occupy the registry: pending means the
        # platform has not handed this task to the terminal yet, and
        # ``tasks.recent`` replays the same task right before ``task.dispatch``.
        # Registering it here made prepare() reject that very dispatch as a
        # duplicate of a non-terminal record, so queued backfill tasks were
        # never executed while the platform kept them pending.
        if status == "pending":
            return
        states = {
            "success": TaskExecutionState.SUCCESS,
            "failed": TaskExecutionState.FAILED,
            "offline": TaskExecutionState.FAILED,
            "timeout": TaskExecutionState.TIMEOUT,
            "cancelled": TaskExecutionState.CANCELLED,
            "dispatched": TaskExecutionState.REPORT_UNKNOWN,
            "acknowledged": TaskExecutionState.REPORT_UNKNOWN,
            "running": TaskExecutionState.REPORT_UNKNOWN,
        }
        state = states.get(status) if isinstance(status, str) else None
        if state is None:
            return
        execution = self._executions.get(key)
        version = snapshot.get("version")
        snapshot_version = (
            version if isinstance(version, int) and not isinstance(version, bool) else 0
        )
        if execution is None:
            task = TaskDispatch.from_payload(snapshot, "schedule" if run_record_id else "task")
            execution = _Execution(key, task, state=state)
            self._executions[key] = execution
            return
        if snapshot_version > 0 and execution.task.version > snapshot_version:
            return
        execution.state = state
        if execution.terminal:
            execution.pending_status = None
            execution.pending_result = None
            execution.pending_error = None

    @property
    def registry_size(self) -> int:
        return len(self._executions)

    async def _progress(self, execution: _Execution, progress: JsonValue) -> None:
        if not execution.cancel_requested and execution.state is TaskExecutionState.RUNNING:
            await self._reporter.running(execution.task, progress)

    async def _complete_success(
        self,
        execution: _Execution,
        result: JsonValue,
    ) -> TaskExecutionState:
        async with execution.lock:
            if execution.terminal or execution.cancel_requested:
                return execution.state
            execution.pending_status = "success"
            execution.pending_result = result
            execution.pending_error = None
            execution.result = result
            execution.error = None
            try:
                await self._reporter.success(execution.task, result)
                execution.state = TaskExecutionState.SUCCESS
                execution.pending_status = None
                execution.pending_result = None
            except Exception:
                execution.state = TaskExecutionState.REPORT_UNKNOWN
            execution.completed_at = time.monotonic()
            return execution.state

    async def _complete_failure(
        self,
        execution: _Execution,
        error: str,
    ) -> TaskExecutionState:
        async with execution.lock:
            if execution.terminal or execution.cancel_requested:
                return execution.state
            execution.pending_status = "failed"
            execution.pending_result = None
            execution.pending_error = redact(error) or "Task execution failed"
            execution.error = execution.pending_error
            try:
                await self._reporter.failure(execution.task, execution.pending_error)
                execution.state = TaskExecutionState.FAILED
                execution.pending_status = None
                execution.pending_error = None
            except Exception:
                execution.state = TaskExecutionState.REPORT_UNKNOWN
            execution.completed_at = time.monotonic()
            return execution.state

    async def _complete_timeout(
        self,
        execution: _Execution,
        error: str,
        duration_ms: int = 0,
    ) -> TaskExecutionState:
        async with execution.lock:
            if execution.terminal or execution.cancel_requested:
                return execution.state
            execution.pending_status = "timeout"
            execution.pending_duration_ms = duration_ms
            execution.pending_result = None
            execution.pending_error = redact(error) or "Task execution timed out"
            execution.error = execution.pending_error
            try:
                await self._reporter.timeout(execution.task, execution.pending_error, duration_ms)
                execution.state = TaskExecutionState.TIMEOUT
                execution.pending_status = None
                execution.pending_duration_ms = 0
                execution.pending_error = None
            except Exception:
                execution.state = TaskExecutionState.REPORT_UNKNOWN
            execution.completed_at = time.monotonic()
            return execution.state

    async def _complete_cancellation(self, execution: _Execution) -> TaskExecutionState:
        async with execution.lock:
            if execution.terminal:
                return execution.state
            execution.pending_status = "cancelled"
            execution.pending_result = None
            execution.pending_error = None
            try:
                await self._reporter.cancelled(execution.task, execution.cancel_request_id)
                execution.state = TaskExecutionState.CANCELLED
                execution.pending_status = None
            except Exception:
                execution.state = TaskExecutionState.REPORT_UNKNOWN
            execution.completed_at = time.monotonic()
            return execution.state

    def _evict_terminal(self) -> None:
        while len(self._executions) >= self._registry_capacity:
            terminal = [item for item in self._executions.values() if item.terminal]
            if not terminal:
                return
            oldest = min(terminal, key=lambda item: item.completed_at)
            self._executions.pop(oldest.key, None)


class PlatformTaskReporter:
    def __init__(
        self,
        base_url: str,
        auth: WorkerAuth,
        *,
        timeout: float = 30.0,
        rest: RestClient | None = None,
        credential_headers: Mapping[str, str] | None = None,
    ) -> None:
        self._auth = auth
        self._rest = rest or RestClient(
            base_url,
            access_token=auth.access_token,
            timeout=timeout,
            credential_headers=credential_headers,
        )
        self._tasks = CollaborationTaskClient(self._rest)
        self._schedules = ScheduleClient(self._rest)
        # D-AI4-CANCEL (Java 0a75f3a): the backend REST PATCH status enum has
        # no cancelled (ClientCollaborationTaskUpdate accepts only
        # acknowledged/running/success/failed/offline; PATCH cancelled -> 422).
        # The authoritative channel for cancelled confirmation is the
        # collaboration WS task.status(status=cancelled), allowed by the
        # backend _resolve_feedback_status. Non-schedule cancelled reports
        # must go through this sender; a missing sender or an unavailable WS
        # raises into REPORT_UNKNOWN so flush_unknown_reports() retries after
        # connection.ready instead of silently dropping the confirmation.
        self._cancelled_status_sender: CancelledStatusSender | None = None
        self._cancelled_feedback_identity: tuple[str, str] | None = None
        self._schedule_status_sender: ScheduleStatusSender | None = None

    def set_cancelled_status_sender(self, sender: CancelledStatusSender) -> PlatformTaskReporter:
        """Wire the collaboration-WS sender for cancelled terminal confirmation."""
        self._cancelled_status_sender = sender
        return self

    def set_cancelled_feedback_identity(
        self, client_id: str, device_id: str
    ) -> PlatformTaskReporter:
        """Enable the REST feedback channel for cancelled confirmation.

        Without an identity the confirmation only uses the WS sender.
        """
        self._cancelled_feedback_identity = (client_id, device_id)
        return self

    def set_schedule_status_sender(self, sender: ScheduleStatusSender) -> PlatformTaskReporter:
        """Wire the collaboration-WS sender for schedule run reports (Java S-7).

        Once wired, schedule reports travel over the WS only; a failed WS send
        raises (REPORT_UNKNOWN) instead of falling back to REST, so a report is
        never delivered twice on two channels.
        """
        self._schedule_status_sender = sender
        return self

    async def acknowledged(self, task: TaskDispatch) -> None:
        if _is_schedule(task):
            # Schedules have no acknowledged lifecycle; keep running semantics.
            await self._report_schedule(task, {"status": "running"})
            return
        await self._report_task(task, "acknowledged")

    async def running(self, task: TaskDispatch, progress: JsonValue = None) -> None:
        if _is_schedule(task):
            await self._report_schedule(task, {"status": "running"})
            return
        # Java R5 D-STATE (8275dca): a running report with progress is an
        # in-flight progress update; the platform rejects running -> running
        # (409), so send status_payload only (no status). Without progress it
        # is the acknowledged -> running transition and keeps status=running.
        if progress is not None:
            await self._report_task(task, "progress", progress=progress)
        else:
            await self._report_task(task, "running")

    async def success(self, task: TaskDispatch, result: JsonValue) -> None:
        payload = _object_payload(result, "result")
        if _is_schedule(task):
            await self._report_schedule(
                task,
                {"status": "success", "result_payload": payload},
            )
            return
        await self._report_task(task, "success", result=payload)

    async def failure(self, task: TaskDispatch, error: str) -> None:
        message = redact(error) or "Task execution failed"
        if _is_schedule(task):
            await self._report_schedule(
                task,
                {"status": "failed", "error_message": message},
            )
            return
        await self._report_task(task, "failed", detail=message)

    async def timeout(self, task: TaskDispatch, error: str, duration_ms: int = 0) -> None:
        message = redact(error) or "Task execution timed out"
        if _is_schedule(task):
            # Only schedule run records accept the timeout terminal status
            # (backend report_schedule_run valid_statuses); collaboration
            # tasks keep the failure fallback from the TaskReporter default.
            await self._report_schedule(
                task,
                {"status": "timeout", "error_message": message},
                duration_ms=duration_ms,
            )
            return
        await self.failure(task, message)

    async def cancelled(self, task: TaskDispatch, cancel_request_id: str) -> None:
        if _is_schedule(task):
            await self._report_schedule(
                task,
                {
                    "status": "cancelled",
                    "status_payload": {"cancel_request_id": cancel_request_id},
                },
            )
            return
        # D-AI4-CANCEL: REST PATCH rejects cancelled (422). The confirmation
        # goes over REST POST .../feedback (Java f85c875), falling back to the
        # collaboration WS task.status. Read the REST snapshot first for an
        # idempotent short-circuit (already cancelled with the same
        # cancel_request_id); when both channels are unusable the call raises
        # so TaskExecutor records REPORT_UNKNOWN and flush_unknown_reports()
        # retries after connection.ready.
        if not task.task_id.strip():
            raise ConfigurationError("Platform reporting requires task_id")

        async def report() -> None:
            for attempt in range(2):
                snapshot = _object(await self._tasks.get(task.task_id))
                if _matches_terminal(snapshot, "cancelled", None, cancel_request_id):
                    return
                _require_mutable(snapshot, task.task_id, "cancelled")
                if self._cancelled_feedback_identity is None:
                    break
                try:
                    if await self._report_cancelled_over_rest(
                        task.task_id, snapshot, cancel_request_id
                    ):
                        return
                    break
                except ApiError as exc:
                    # 409: the task changed under us; re-read once. 401 is
                    # left to execute_with_retry (a refresh may fix it).
                    if exc.status_code != 409 or attempt == 1:
                        raise
            sender = self._cancelled_status_sender
            if sender is None:
                raise TransportError(
                    "Cancelled confirmation requires the collaboration WS task.status "
                    "channel; no sender wired (REST PATCH rejects status=cancelled)"
                )
            version = snapshot.get("version")
            expected = (
                version if isinstance(version, int) and not isinstance(version, bool) else None
            )
            await sender(task.task_id, cancel_request_id, expected)

        await self._auth.execute_with_retry(report)

    async def _report_cancelled_over_rest(
        self, task_id: str, snapshot: JsonObject, cancel_request_id: str
    ) -> bool:
        """Return True once the platform shows the task as cancelled, False when
        the caller should fall back to the WS sender."""
        client_id, device_id = self._cancelled_feedback_identity or ("", "")
        status_payload: JsonObject = {}
        if cancel_request_id.strip():
            status_payload["cancel_request_id"] = cancel_request_id
        fields: JsonObject = {
            "status": "cancelled",
            "client_id": client_id,
            "device_id": device_id,
            "status_payload": status_payload,
        }
        version = snapshot.get("version")
        if isinstance(version, int) and not isinstance(version, bool):
            fields["expected_version"] = version
        try:
            await self._tasks.feedback(task_id, "status", fields)
        except ApiError as exc:
            if exc.status_code not in {409, 401}:
                return False
            raise
        except TransportError:
            return False
        latest = _object(await self._tasks.get(task_id))
        return latest.get("status") == "cancelled"

    async def _report_task(
        self,
        task: TaskDispatch,
        status: str,
        *,
        result: JsonObject | None = None,
        progress: JsonValue = None,
        detail: str | None = None,
    ) -> None:
        if not task.task_id.strip():
            raise ConfigurationError("Platform reporting requires task_id")

        async def report() -> None:
            for attempt in range(2):
                snapshot = _object(await self._tasks.get(task.task_id))
                if _matches_terminal(snapshot, status, result, detail):
                    return
                _require_mutable(snapshot, task.task_id, status)
                version = snapshot.get("version")
                expected = (
                    version if isinstance(version, int) and not isinstance(version, bool) else None
                )
                try:
                    if status == "acknowledged":
                        await self._tasks.acknowledged(task.task_id, expected_version=expected)
                    elif status == "running":
                        await self._tasks.running(task.task_id, expected_version=expected)
                    elif status == "progress":
                        await self._tasks.progress(
                            task.task_id, progress, expected_version=expected
                        )
                    elif status == "success":
                        await self._tasks.success(task.task_id, result, expected_version=expected)
                    elif status == "failed":
                        await self._tasks.failure(task.task_id, detail, expected_version=expected)
                    else:
                        # cancelled is routed via the collaboration WS in
                        # cancelled() (D-AI4-CANCEL); REST PATCH would be 422.
                        raise ConfigurationError(f"Unsupported task report status {status}")
                    return
                except Exception as exc:
                    if getattr(exc, "status_code", None) != 409 or attempt == 1:
                        raise

        await self._auth.execute_with_retry(report)

    async def _report_schedule(
        self,
        task: TaskDispatch,
        report: JsonObject,
        *,
        duration_ms: int | None = None,
    ) -> None:
        if not task.run_record_id.strip():
            raise ConfigurationError("Schedule reporting requires run_record_id")
        sender = self._schedule_status_sender
        if sender is not None:
            status_payload = report.get("status_payload")
            result = report.get("result_payload")
            await sender(
                ScheduleStatusReport(
                    schedule_id=task.schedule_id,
                    run_record_id=task.run_record_id,
                    status=_text(report, "status"),
                    result=result if isinstance(result, dict) else None,
                    error=_text(report, "error_message") or None,
                    duration_ms=duration_ms,
                    cancel_request_id=(
                        _text(status_payload, "cancel_request_id")
                        if isinstance(status_payload, dict)
                        else ""
                    ),
                )
            )
            return
        await self._auth.execute_with_retry(
            lambda: _discard(self._schedules.report(task.run_record_id, report))
        )

    async def aclose(self) -> None:
        await self._rest.aclose()


def _execution_result(execution: _Execution) -> JsonObject:
    return {
        "task_id": execution.task.task_id,
        "status": execution.state.value,
        "result": execution.result,
        "error": execution.error,
    }


def _task_key(task: TaskDispatch) -> str:
    if task.task_type == "schedule":
        if not task.run_record_id.strip():
            raise ConfigurationError("Schedule task requires run_record_id")
        return f"schedule:{task.run_record_id}"
    if not task.task_id.strip():
        raise ConfigurationError("Collaboration task requires task_id")
    return f"task:{task.task_id}"


def _text(value: JsonObject, name: str) -> str:
    result = value.get(name)
    return result if isinstance(result, str) else ""


def _object(value: JsonValue) -> JsonObject:
    if not isinstance(value, dict):
        raise ConfigurationError("Platform task snapshot must be an object")
    return value


def _object_payload(value: JsonValue, field: str) -> JsonObject:
    return value if isinstance(value, dict) else {field: value}


def _is_schedule(task: TaskDispatch) -> bool:
    return task.task_type == "schedule"


def _matches_terminal(
    snapshot: JsonObject,
    target: str,
    result: JsonObject | None,
    detail: str | None,
) -> bool:
    status = snapshot.get("status")
    if status not in {"success", "failed", "cancelled", "timeout", "offline"} or status != target:
        return False
    if target == "success":
        return snapshot.get("result_payload") == result
    if target == "failed":
        return snapshot.get("error_message", "") == detail
    if target == "cancelled":
        # Java parity (0a75f3a matchesTerminal): top-level cancel_request_id
        # wins; fall back to status_payload.cancel_request_id only when the
        # top-level value is absent or empty (backend cancelled_before_dispatch
        # snapshots carry an empty top-level field).
        actual = snapshot.get("cancel_request_id") or ""
        if not actual:
            payload = snapshot.get("status_payload")
            actual = (payload.get("cancel_request_id") or "") if isinstance(payload, dict) else ""
        return actual == (detail or "")
    return True


def _require_mutable(snapshot: JsonObject, task_id: str, target: str) -> None:
    status = snapshot.get("status")
    if status in {"success", "failed", "cancelled", "timeout", "offline"}:
        raise ReportConflictError(
            f"Platform task {task_id} is already {status}; cannot report {target}"
        )


async def _discard(value: Awaitable[JsonValue]) -> None:
    await value
