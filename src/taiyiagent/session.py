from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from .errors import (
    ApiError,
    ConfigurationError,
    LicenseError,
    LicenseExpiredError,
    ProtocolError,
    RecoveryError,
    ReportConflictError,
    SessionClosedError,
    SessionConflictError,
    is_license_detail,
    license_error_from_close_reason,
)
from .hooks import PermissionHook, SessionHook, StreamHook, ToolExecutionHook, maybe_await
from .models import (
    AgentLoopControlResult,
    ChatRequest,
    CloseCode,
    EventType,
    RecoveryPolicy,
    ResumableCheckpoint,
    RunContext,
    SessionState,
    StreamEvent,
    normalize_relation_sessions,
)
from .session_lease import ResumeLeaseRegistry
from .tools import (
    CheckpointToolResultsAdapter,
    OutboxEntry,
    OutboxStatus,
    OutboxType,
    PlatformResultReconciler,
    ReconcileVerdict,
)
from .tools.code_mode import CodeModeOverride, validate_code_mode_override
from .tools.outbox import PreparedToolResults, entry_id
from .transport.websocket import StreamClosedError
from .watchdog import StreamIdleWatchdog

if TYPE_CHECKING:
    from opentelemetry.trace import Span

    from .agent import TaiyiAgent

log = logging.getLogger(__name__)

EXECUTING_STATES = frozenset(
    {
        SessionState.CONNECTING,
        SessionState.STREAMING,
        SessionState.TOOL_CALLING,
        SessionState.PAUSING,
        SessionState.PAUSED,
        SessionState.RESUMING,
        SessionState.RESTARTING,
    }
)

_ACTIVE_RUN_STATUSES = {
    "running",
    "resuming",
    "network_freezing",
    "pause_requested",
    "pausing",
    "waiting",
}
_COMPLETED_RUN_STATUSES = {"completed", "complete", "done", "success", "succeeded"}
_FAILED_RUN_STATUSES = {"failed", "error", "expired", "producer_lost"}


@dataclass(frozen=True, slots=True)
class _QueueItem:
    event: StreamEvent | None = None
    close_reason: str | None = None
    error: BaseException | None = None

    @property
    def terminal(self) -> bool:
        return self.event is None


class SessionEventQueue:
    def __init__(self, capacity: int) -> None:
        if capacity <= 0:
            raise ValueError("event_queue_size must be positive")
        self._queue: asyncio.Queue[_QueueItem] = asyncio.Queue(capacity)
        self.dropped_heartbeats = 0

    async def put_event(self, event: StreamEvent) -> None:
        if event.is_heartbeat:
            if self._queue.full():
                self.dropped_heartbeats += 1
                return
            self._queue.put_nowait(_QueueItem(event=event))
            return
        await self._put_preserving_events(_QueueItem(event=event))

    async def close(self, reason: str) -> None:
        await self._put_preserving_events(_QueueItem(close_reason=reason))

    async def fail(self, error: BaseException) -> None:
        await self._put_preserving_events(_QueueItem(error=error))

    async def get(self) -> _QueueItem:
        return await self._queue.get()

    def close_nowait(self, reason: str) -> None:
        # Append the terminal marker after already-queued events instead of
        # purging them: pause/cancel/interrupt must not swallow events the
        # consumer has not read yet (e.g. the pause checkpoint event itself).
        while self._queue.full():
            if not self._drop_heartbeat():
                break
        if self._queue.full():
            # The terminal marker must never be lost nor block: when the queue
            # is saturated with real events, replace the oldest queued event
            # (bounded buffer, guaranteed close delivery).
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            log.warning("Session event queue overflow; oldest event replaced by close marker")
        self._queue.put_nowait(_QueueItem(close_reason=reason))

    async def _put_preserving_events(self, item: _QueueItem) -> None:
        while self._queue.full():
            if not self._drop_heartbeat():
                break
        await self._queue.put(item)

    def _drop_heartbeat(self) -> bool:
        retained: list[_QueueItem] = []
        dropped = False
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if not dropped and item.event is not None and item.event.is_heartbeat:
                self.dropped_heartbeats += 1
                dropped = True
            else:
                retained.append(item)
        for item in retained:
            self._queue.put_nowait(item)
        return dropped


class SessionStream(AsyncIterator[StreamEvent]):
    def __init__(self, session: AgentSession, *, notify_start: bool) -> None:
        self._session = session
        self._notify_start = notify_start
        self._task: asyncio.Task[None] | None = None
        self._done = asyncio.Event()

    def _start(self) -> None:
        self._task = asyncio.create_task(
            self._session._produce(self), name=f"taiyiagent:{self._session.session_id}"
        )

    def __aiter__(self) -> SessionStream:
        return self

    async def __anext__(self) -> StreamEvent:
        while True:
            item = await self._session._events.get()
            if item.event is not None:
                return item.event
            self._done.set()
            if item.error is not None:
                raise item.error
            raise StopAsyncIteration

    async def wait(self, timeout: float | None = None) -> bool:  # noqa: ASYNC109
        if self._task is None:
            return True
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout)
        except TimeoutError:
            return False
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            return True
        return True

    async def aclose(self) -> None:
        await self._session.interrupt()


class _ToolCancellation:
    __slots__ = ("cancelled",)

    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class AgentSession:
    def __init__(
        self,
        agent: TaiyiAgent,
        session_id: str,
        *,
        stream_hooks: list[StreamHook] | None = None,
        tool_hooks: list[ToolExecutionHook] | None = None,
        permission_hooks: list[PermissionHook] | None = None,
        session_hooks: list[SessionHook] | None = None,
        code_mode_override: CodeModeOverride = None,
    ) -> None:
        self._agent = agent
        self._session_id = session_id
        self._code_mode_override = validate_code_mode_override(code_mode_override)
        self._stream_hooks = stream_hooks or []
        self._tool_hooks = tool_hooks or []
        self._permission_hooks = permission_hooks or []
        self._session_hooks = session_hooks or []
        self._events = SessionEventQueue(agent.event_queue_size)
        self._state = SessionState.IDLE
        self._context = RunContext()
        self._stream: SessionStream | None = None
        self._terminal_notified = False
        self._closed = False
        self._pending_tool_results: dict[str, dict[str, Any]] = {}
        self._tool_execution_observed = False
        self._automatic_recovery_safe = True
        self._active_resume_entry: OutboxEntry | None = None
        self._active_resume_persisted = False
        self._terminal_stream_error: Exception | None = None
        self._suspension_observed = False
        self._tool_cancellation = _ToolCancellation()
        self._resume_lease: tuple[str, str] | None = None
        self._concurrency_pending = False
        self._otel_chat_span: Span | None = None
        self._otel_chat_started: float = 0.0
        self._tool_tasks: set[asyncio.Task[None]] = set()

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def code_mode_override(self) -> CodeModeOverride:
        """Session-level code mode switch (``"on"``/``"off"``/``None`` = agent default)."""
        return self._code_mode_override

    @code_mode_override.setter
    def code_mode_override(self, value: CodeModeOverride) -> None:
        self._code_mode_override = validate_code_mode_override(value)

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def run_context(self) -> RunContext:
        return self._context

    @property
    def dropped_heartbeats(self) -> int:
        return self._events.dropped_heartbeats

    def chat(
        self,
        message: str | ChatRequest,
        *,
        tweaks: dict[str, Any] | None = None,
        input_files: list[str] | None = None,
        request_type: Literal["ask", "agent", "plan"] | None = None,
    ) -> SessionStream:
        self._require_restart_state(
            {
                SessionState.IDLE,
                SessionState.DONE,
                SessionState.CANCELLED,
                SessionState.INTERRUPTED,
                SessionState.ERROR,
                SessionState.DISCONNECTED,
            }
        )
        concurrency_pending = self._agent._check_execution_concurrency(self)
        if isinstance(message, ChatRequest):
            if tweaks is not None or input_files is not None or request_type is not None:
                raise ValueError("ChatRequest cannot be combined with chat field overrides")
            request = message.model_copy(deep=True)
        else:
            request = ChatRequest(input_value=message, tweaks=tweaks, request_type=request_type)
            request.input_files = input_files
        request.session_id = self._session_id
        self._agent.request_defaults.apply_to(request)
        self._agent.apply_principal_default(request)
        request = self._apply_flow_adapter(request)
        request.relation_sessions = normalize_relation_sessions(request.relation_sessions)
        self._apply_identity(request)
        request.execution_mode = "start"
        # Fresh run: no upstream message exists, so message_id must stay unset
        # unless the caller explicitly references an existing platform message
        # (backend resolve_origin_input_message rejects unknown ids with 500).
        # Mirrors Java AgentSessionImpl.prepareNewStart -> setMessageId(null).
        request.subscription_id = request.subscription_id or str(uuid.uuid4())
        self._context.begin(request)
        self._reset_execution_tracking()
        return self._start_stream(
            request,
            SessionState.CONNECTING,
            notify_start=True,
            concurrency_pending=concurrency_pending,
        )

    async def attach(self) -> SessionStream:
        self._require_recoverable_state()
        if self._context.run_id is None:
            raise RecoveryError("No run is available to attach")
        request = self._build_attach_request()
        return self._start_stream(request, SessionState.RESUMING, notify_start=False)

    async def resume(self, checkpoint: ResumableCheckpoint | None = None) -> SessionStream:
        previous = (
            self._require_checkpoint_resume_state()
            if checkpoint is not None
            else self._require_recoverable_state()
        )
        flow_id = await self._agent.resolve_flow_id()
        if checkpoint is None:
            if self._context.run_id is None and self._context.checkpoint_id is None:
                raise RecoveryError("No run or checkpoint is available to resume")
            self._state = SessionState.RESUMING
            try:
                checkpoints = await self._agent.execution.list_resumable(flow_id, self.session_id)
                checkpoint = self._select_checkpoint(checkpoints)
            except Exception as exc:
                self._state = previous
                raise RecoveryError("Unable to discover a resumable checkpoint") from exc
            if checkpoint is None:
                self._state = previous
                raise RecoveryError("No resumable checkpoint found")
        self._validate_checkpoint(checkpoint)
        try:
            self._hold_resume_lease(checkpoint.id)
        except SessionConflictError:
            self._state = previous
            raise
        try:
            generation = self._context.next_recovery_generation()
            self._context.update_checkpoint(checkpoint, generation)
            request = self._build_resume_request(checkpoint, flow_id)
            return self._start_stream(
                request, SessionState.RESUMING, notify_start=False, increment_generation=False
            )
        except Exception:
            self._release_resume_lease()
            raise

    async def recover_report(self, entry: OutboxEntry) -> SessionStream | None:
        if self._closed:
            raise SessionClosedError("Session has been closed")
        if self._state is not SessionState.IDLE:
            raise SessionConflictError("Stored reports can only be recovered by an idle session")
        flow_id = await self._agent.resolve_flow_id()
        if (
            entry.type is not OutboxType.CHECKPOINT_TOOL_RESULTS
            or entry.status is OutboxStatus.DEAD_LETTER
            or entry.flow_id != flow_id
            or entry.session_id != self.session_id
            or not entry.run_id
            or not entry.checkpoint_id
        ):
            raise RecoveryError("Stored checkpoint report identity is invalid")
        generation = self._context.next_recovery_generation()
        if not self._context.adopt_execution(entry.run_id, None, generation):
            raise RecoveryError("Stored checkpoint report run is invalid")
        self._state = SessionState.RESUMING
        try:
            checkpoints = await self._agent.execution.list_resumable(flow_id, self.session_id)
            checkpoint = next(
                (item for item in checkpoints if item.id == entry.checkpoint_id), None
            )
            if checkpoint is None:
                verdict = await PlatformResultReconciler(
                    self._agent.tool_call_records, self._agent.suspended_tools
                ).classify_checkpoint_payload(entry.payload, flow_id, self.session_id, entry.run_id)
                if verdict is not ReconcileVerdict.UNKNOWN:
                    self._agent.outbox.delete(entry.id)
                    self._state = SessionState.DONE
                    return None
                self._agent.outbox.mark_dead_letter(entry.id, "checkpoint-not-resumable")
                raise RecoveryError(f"Checkpoint is not resumable: {entry.checkpoint_id}")
            adapter = CheckpointToolResultsAdapter(self._agent.outbox)
            prepared = await adapter.reconcile_with_records(
                entry,
                checkpoint,
                flow_id,
                self.session_id,
                self._agent.tool_call_records,
                self._agent.suspended_tools,
            )
            if self._agent.outbox.find(entry.id) is None:
                self._state = SessionState.DONE
                return None
            self._context.update_checkpoint(checkpoint, generation)
            self._hold_resume_lease(checkpoint.id)
            try:
                request = self._build_resume_request(checkpoint, flow_id, prepared=prepared)
                return self._start_stream(
                    request, SessionState.RESUMING, notify_start=False, increment_generation=False
                )
            except Exception:
                self._release_resume_lease()
                raise
        except Exception:
            if not self._terminal_notified:
                self._state = SessionState.ERROR
            raise

    async def retry(self) -> SessionStream:
        self._require_restart_state(
            {
                SessionState.DONE,
                SessionState.ERROR,
                SessionState.CANCELLED,
                SessionState.DISCONNECTED,
                SessionState.INTERRUPTED,
            }
        )
        if self._context.last_input_value is None:
            raise RecoveryError("No previous input is available")
        input_value = (
            "请继续完成上面的任务" if self._context.persisted else self._context.last_input_value
        )
        return self._start_from_template(input_value)

    async def repeat(self) -> SessionStream:
        if self._state in {SessionState.PAUSED, SessionState.SUSPENDED}:
            await self.cancel()
        self._require_restart_state(
            {
                SessionState.DONE,
                SessionState.ERROR,
                SessionState.CANCELLED,
                SessionState.DISCONNECTED,
                SessionState.INTERRUPTED,
            }
        )
        if self._context.last_input_value is None:
            raise RecoveryError("No previous input is available")
        return self._start_from_template(self._context.last_input_value)

    def approve(self, call_id: str) -> bool:
        return self._agent.tools.approvals.approve(call_id)

    def deny(self, call_id: str, reason: str | None = None) -> bool:
        return self._agent.tools.approvals.deny(call_id, reason)

    async def wait(self, timeout: float | None = None) -> bool:  # noqa: ASYNC109
        if self._stream is None:
            return True
        return await self._stream.wait(timeout)

    async def pause(self) -> AgentLoopControlResult:
        previous = self._state
        if previous not in {
            SessionState.CONNECTING,
            SessionState.STREAMING,
            SessionState.TOOL_CALLING,
        }:
            raise SessionConflictError(f"Session cannot be paused: {previous.value}")
        self._state = SessionState.PAUSING
        generation = self._context.recovery_generation
        try:
            result = await self._agent.execution.pause(self.session_id, self._context.run_id)
        except Exception:
            if self._state is SessionState.PAUSING:
                self._state = previous
            raise
        if self._context.update_control(result, generation) and result.status == "paused":
            # Unfinished calls are marked cancelled by the server at the pause checkpoint;
            # in-flight tools must stop and their late results must not be reported.
            self._tool_cancellation.cancel()
            self._stop_local(SessionState.PAUSED, "Paused")
            await self._notify_stream_close("Paused")
        return result

    async def cancel(self) -> AgentLoopControlResult:
        self._tool_cancellation.cancel()
        current = self._state
        if current not in {
            SessionState.CONNECTING,
            SessionState.STREAMING,
            SessionState.TOOL_CALLING,
            SessionState.PAUSING,
            SessionState.PAUSED,
            SessionState.SUSPENDED,
            SessionState.RESUMING,
            SessionState.DISCONNECTED,
            SessionState.RESTARTING,
        }:
            raise SessionConflictError(f"Session cannot be cancelled: {current.value}")
        result = await self._agent.execution.cancel(self.session_id, self._context.run_id)
        self._context.update_control(result, self._context.recovery_generation)
        self._stop_local(SessionState.CANCELLED, "Cancelled by user")
        await self._notify_interrupt("Cancelled by user")
        await self._notify_stream_close("Cancelled by user")
        return result

    def attach_waiting(self, run_id: str) -> AgentSession:
        """Passively adopt a platform-confirmed waiting run after a restart
        (Phase 17.7, Java AgentSession.attachWaiting parity).

        Requires a fresh session (IDLE, no run identity). No stream is opened
        and nothing is replayed: the platform resume notification drives
        ``resume(checkpoint)`` later; ``cancel()`` still reaches the server.
        """
        if self._closed:
            raise SessionClosedError("Session has been closed")
        if self._state is not SessionState.IDLE:
            raise SessionConflictError(f"Waiting adoption requires a fresh session: {self.state}")
        if not self._context.adopt_waiting_run(run_id):
            raise SessionConflictError("A run identity is already known; cannot adopt waiting run")
        self._agent.sessions.register(self)
        self._state = SessionState.SUSPENDED
        return self

    async def interrupt(self) -> None:
        self._tool_cancellation.cancel()
        if self._terminal_notified:
            return
        if self._state in {SessionState.PAUSED, SessionState.SUSPENDED}:
            # Frozen runs stay frozen server-side (Java interruptLocally frozen
            # short-circuit): a local interrupt must not tear down the freeze.
            return
        self._stop_local(SessionState.INTERRUPTED, "Execution interrupted")
        await self._notify_interrupt("Execution interrupted")
        await self._notify_finish()
        await self._notify_stream_close("Execution interrupted")

    async def aclose(self) -> None:
        if self._closed:
            return
        await self.interrupt()
        self._closed = True
        self._agent.sessions.remove(self)
        await self._agent.plugins.close_session(self.session_id)
        await self._notify_close()

    def _start_from_template(self, input_value: str) -> SessionStream:
        request = self._template_request(input_value)
        self._context.begin(request)
        self._reset_execution_tracking()
        return self._start_stream(request, SessionState.CONNECTING, notify_start=True)

    def _template_request(self, input_value: str) -> ChatRequest:
        request = ChatRequest(
            input_value=input_value,
            session_id=self.session_id,
            tweaks=dict(self._context.last_tweaks),
            request_type=self._context.request_type,
            client_mcp_servers=deepcopy(self._context.client_mcp_servers),
            requested_skill_names=list(self._context.requested_skill_names),
            client_skill_packages=deepcopy(self._context.client_skill_packages),
            run_id=str(uuid.uuid4()),
            execution_mode="start",
            # Fresh run (retry/repeat): message_id stays unset, see chat().
            subscription_id=str(uuid.uuid4()),
        )
        request.input_files = list(self._context.last_input_files)
        if self._context.options_snapshot is not None:
            request.copy_options_from(self._context.options_snapshot)
        self._agent.request_defaults.apply_to(request)
        self._agent.apply_principal_default(request)
        request = self._apply_flow_adapter(request)
        self._apply_identity(request)
        return request

    def _start_stream(
        self,
        request: ChatRequest,
        state: SessionState,
        *,
        notify_start: bool,
        increment_generation: bool = True,
        concurrency_pending: bool = False,
    ) -> SessionStream:
        if self._closed:
            raise SessionClosedError("Session has been closed")
        self._agent.sessions.register(self)
        if increment_generation:
            self._context.next_recovery_generation()
        self._context.last_request = request.model_copy(deep=True)
        self._state = state
        self._concurrency_pending = concurrency_pending
        self._tool_cancellation = _ToolCancellation()
        self._events = SessionEventQueue(self._agent.event_queue_size)
        self._terminal_notified = False
        self._terminal_stream_error = None
        self._suspension_observed = False
        # A new stream supersedes any in-flight tool dispatch of the previous run.
        for task in list(self._tool_tasks):
            task.cancel()
        # A real resume/restart supersedes the attach snapshot; its terminal close is
        # authoritative. attach() keeps the snapshot observable so its run_finished=true
        # close is not misread DONE (Java d6aa402 D-AI2-SNAPSHOT). A fresh start clears
        # the snapshot via RunContext.begin(); only resume needs the explicit consume
        # (Java restart mode maps to Python's start template path).
        if request.execution_mode == "resume":
            self._context.consume_snapshot()
        self._otel_chat_span = None
        otel = self._agent._otel
        if otel is not None:
            self._otel_chat_started = time.monotonic()
            self._otel_chat_span = otel.begin_chat(
                self.session_id, request.run_id, request.execution_mode
            )
        self._stream = SessionStream(self, notify_start=notify_start)
        self._stream._start()
        return self._stream

    def _end_otel_chat(self, error: BaseException | None = None) -> None:
        span = self._otel_chat_span
        if span is None:
            return
        self._otel_chat_span = None
        otel = self._agent._otel
        if otel is None:
            span.end()
            return
        otel.end_chat(
            span,
            session_id=self.session_id,
            run_id=self._context.run_id,
            state=self._state.value,
            duration_ms=(time.monotonic() - self._otel_chat_started) * 1000.0,
            error=error,
        )

    def _reset_execution_tracking(self) -> None:
        self._pending_tool_results.clear()
        self._tool_execution_observed = False
        self._automatic_recovery_safe = True
        self._active_resume_entry = None
        self._active_resume_persisted = False
        self._suspension_observed = False

    def _require_recoverable_state(self) -> SessionState:
        if self._closed:
            raise SessionClosedError("Session has been closed")
        if self._state not in {
            SessionState.PAUSED,
            SessionState.SUSPENDED,
            SessionState.DISCONNECTED,
            SessionState.ERROR,
        }:
            raise SessionConflictError(f"Session cannot be recovered: {self._state.value}")
        return self._state

    def _require_checkpoint_resume_state(self) -> SessionState:
        if self._closed:
            raise SessionClosedError("Session has been closed")
        if self._state not in {
            SessionState.IDLE,
            SessionState.PAUSED,
            SessionState.SUSPENDED,
            SessionState.DISCONNECTED,
            SessionState.ERROR,
        }:
            raise SessionConflictError(f"Session cannot be recovered: {self._state.value}")
        return self._state

    def _require_restart_state(self, allowed: set[SessionState]) -> None:
        if self._closed:
            raise SessionClosedError("Session has been closed")
        if self._state not in allowed:
            raise SessionConflictError(f"Session cannot start a new run: {self._state.value}")

    def _apply_flow_adapter(self, request: ChatRequest) -> ChatRequest:
        # Java AgentSessionImpl: requestDefaults.applyTo -> flowAdapter.customize
        # -> applyClientIdentity -> setExecutionMode("start"). Only new-start
        # paths (chat / retry / repeat / safe restart) invoke the adapter;
        # attach/resume recovery requests never do. A returned ChatRequest
        # replaces the request (session identity is re-pinned); None keeps the
        # possibly-mutated original. Adapter exceptions propagate to the caller.
        adapter = self._agent.flow_adapter
        if adapter is None:
            return request
        customized = adapter(request)
        if customized is None:
            return request
        if not isinstance(customized, ChatRequest):
            raise ConfigurationError("flow_adapter must return a ChatRequest or None")
        customized.session_id = self._session_id
        return customized

    def _apply_identity(self, request: ChatRequest) -> None:
        request.client_id = self._agent.client_id
        request.device_id = self._agent.device_id
        if request.client_type is None or not request.client_type.strip():
            request.client_type = self._agent.client_type

    async def _produce(self, stream: SessionStream) -> None:
        request = self._context.last_request
        try:
            if request is None:
                raise RuntimeError("Session request has not been initialized")
            if self._concurrency_pending:
                await self._agent._recheck_execution_concurrency(self)
            if stream._notify_start:
                await self._notify_start()
            while self._stream is stream and not self._terminal_notified:
                server_closed = False
                establish: asyncio.Timeout | None = None
                self._context.last_request = request.model_copy(deep=True)
                try:
                    if request.execution_mode == "attach":
                        await self._agent.tool_reporter.flush_now()
                        self._prune_acknowledged_results()
                    watchdog = self._agent._new_stream_watchdog()
                    if (
                        request.execution_mode in {"resume", "attach"}
                        and self._agent.resume_establish_timeout > 0
                    ):
                        establish = asyncio.timeout(self._agent.resume_establish_timeout)
                    async with AsyncExitStack() as stack:
                        if establish is not None:
                            await stack.enter_async_context(establish)
                        async with asyncio.timeout(watchdog.initial_timeout()) as stream_timeout:
                            events = await self._agent._open_stream(request)
                            self._state = SessionState.STREAMING
                            async for event in events:
                                if self._stream is not stream or self._terminal_notified:
                                    return
                                if establish is not None:
                                    establish.reschedule(None)
                                    establish = None
                                watchdog.activity(stream_timeout)
                                self._renew_resume_lease()
                                self._acknowledge_resume_submission()
                                self._context.update(event)
                                await self._notify_stream_event(event)
                                if event.is_user_pause_checkpoint:
                                    if self._state is SessionState.PAUSING:
                                        # pause() 已受理（pause_requested），服务端检查点
                                        # 在此落地：终态化 PAUSED（Java finalizeUserPause，
                                        # 含 PAUSING 分支——此前 Python 漏掉该分支，导致
                                        # 本地发起的 pause 在检查点事件后被误读 DONE）。
                                        self._tool_cancellation.cancel()
                                        await self._events.put_event(event)
                                        await self._finish(SessionState.PAUSED, "Paused")
                                        return
                                    if self._state not in {
                                        SessionState.PAUSED,
                                        SessionState.CANCELLED,
                                        SessionState.INTERRUPTED,
                                    }:
                                        # Java fc769db parity: the server marks unfinished
                                        # calls cancelled at the pause checkpoint and ends
                                        # the stream with close {run_finished:true}; without
                                        # this branch the run would be misread as DONE.
                                        self._tool_cancellation.cancel()
                                        await self._events.put_event(event)
                                        await self._finish(
                                            SessionState.PAUSED, "Execution requires user resume"
                                        )
                                        return
                                if event.is_tool_suspend_checkpoint:
                                    # Waiting checkpoint: results arrive externally and
                                    # the platform drives resume (resume_requested). The
                                    # trailing close must not terminate the run as DONE.
                                    # A ready checkpoint on the same stream supersedes the
                                    # waiting one (the backfill landed): a run that then
                                    # closes really finished and settles DONE.
                                    self._suspension_observed = event.checkpoint_status != "ready"
                                elif event.is_agent_loop_waiting:
                                    self._suspension_observed = True
                                server_closed = server_closed or event.is_close
                                if event.is_error:
                                    if event.error_type == "license_expired":
                                        self._terminal_stream_error = LicenseExpiredError(
                                            event.error_message or "License expired",
                                            detail=event.data,
                                        )
                                    else:
                                        self._terminal_stream_error = ProtocolError(
                                            f"Agent error: {event.error_message or 'Unknown error'}"
                                        )
                                is_tool = event.event in {
                                    EventType.CLIENT_TOOL,
                                    EventType.MCP_TOOL,
                                    EventType.BUILT_IN,
                                }
                                if is_tool:
                                    watchdog.tool_started(stream_timeout)
                                    # Observe the tool call synchronously: recovery
                                    # safety (_tool_execution_observed / TOOL_CALLING)
                                    # must hold before the producer can reach EOF or
                                    # close, even though execution runs concurrently.
                                    self._agent._observe_tool_call(self, event)
                                    # Dispatch concurrently: a tool awaiting approval
                                    # must not block the producer loop, or a consumer
                                    # callback calling pause()/cancel() would deadlock
                                    # (the control call needs the producer to observe
                                    # the server's pause checkpoint / close).
                                    task = asyncio.create_task(
                                        self._run_tool_dispatch(event, stream_timeout, watchdog),
                                        name=f"taiyiagent-tool:{self.session_id}",
                                    )
                                    self._tool_tasks.add(task)
                                    task.add_done_callback(self._tool_tasks.discard)
                                    # Let the dispatch register its approval request
                                    # before the consumer can observe the tool event
                                    # (approve(call_id) right after reading it must
                                    # find the pending approval). A bounded spin is
                                    # needed: the dispatch path crosses several
                                    # coroutine awaits before wait_for registers.
                                    for _ in range(8):
                                        await asyncio.sleep(0)
                                        if self._agent.tools.approvals.has_pending(self.session_id):
                                            break
                                await self._events.put_event(event)
                    if self._stream is not stream or self._terminal_notified:
                        return
                    # A server-initiated network freeze outranks run_finished=true
                    # on the close: the run is frozen at a resumable checkpoint, not
                    # completed. User pause / cancel / tool suspend keep precedence;
                    # a license terminal error still fails (renewal is required).
                    freeze_outranks_close = server_closed and self._context.network_freeze_seen
                    if self._terminal_stream_error is not None and not (
                        freeze_outranks_close
                        and not isinstance(self._terminal_stream_error, LicenseError)
                    ):
                        await self._fail(self._terminal_stream_error)
                        return
                    if server_closed:
                        # Tool dispatch runs concurrently with the producer; let
                        # in-flight dispatches finish their REST report before the
                        # terminal transition would cancel them.
                        pending = [t for t in self._tool_tasks if not t.done()]
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                        if self._stream is not stream or self._terminal_notified:
                            return
                        if self._state is SessionState.PAUSING:
                            # Java handleStreamClose PAUSING 分支：pause 已受理
                            # （pause_requested）但 checkpoint-created 事件可能丢失
                            # （跨实例发布失败）；服务端在暂停检查点结束流，此 close
                            # 即持久暂停的确认——终态化 PAUSED 而非误读 DONE。
                            self._tool_cancellation.cancel()
                            await self._finish(SessionState.PAUSED, "Paused")
                            return
                        if self._suspension_observed:
                            await self._finish(
                                SessionState.SUSPENDED,
                                "Execution is waiting for external tool results",
                            )
                        elif (
                            request.execution_mode == "attach"
                            and self._context.is_snapshot_resumable
                        ):
                            # Attach to a network-frozen run (Java d6aa402): the run_snapshot
                            # proved run_status=ready with a ready auto-resumable checkpoint,
                            # and the attach stream closes with run_finished=true merely
                            # because the subscription ended (the producer loop is not
                            # executing). The model has NOT continued — only an explicit
                            # resume(checkpoint) drives it forward. Settle DISCONNECTED
                            # (recoverable) instead of a false DONE so the caller/worker can
                            # discover the checkpoint and resume; AUTO recovery resumes it.
                            try:
                                request = await self._disconnected(
                                    stream, "attach-snapshot-resumable"
                                )
                            except _RecoveryFinished:
                                return
                            continue
                        elif freeze_outranks_close:
                            # AUTO recovery / the worker recovery round resumes from
                            # the checkpoint without replaying the start.
                            try:
                                request = await self._disconnected(stream, "network-freeze")
                            except _RecoveryFinished:
                                return
                            continue
                        else:
                            await self._finish(SessionState.DONE, "Execution completed")
                        return
                    # EOF without a server close: let in-flight dispatches finish
                    # their REST report before recovery decides (a persisted result
                    # keeps automatic recovery safe; an unpersisted one must not be
                    # silently discarded by the terminal transition below).
                    pending = [t for t in self._tool_tasks if not t.done()]
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    if self._stream is not stream or self._terminal_notified:
                        return
                    request = await self._disconnected(
                        stream, "Stream ended before the server close event"
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._stream is not stream or self._terminal_notified:
                        return
                    error: Exception = exc
                    if establish is not None and establish.expired():
                        error = RecoveryError(
                            "Resume stream establishment timed out after "
                            f"{self._agent.resume_establish_timeout:g}s"
                        )
                    self._fail_resume_submission(error)
                    if (
                        isinstance(error, StreamClosedError)
                        and error.close_code == CloseCode.SERVICE_RESTART
                        and self._agent.recovery_policy is RecoveryPolicy.MANUAL
                    ):
                        # Server draining for a restart: a recoverable disconnect. Under
                        # MANUAL the caller attaches/resumes; never a terminal failure.
                        await self._disconnected(stream, str(error))
                        return
                    if (
                        self._nonrecoverable(error)
                        or self._agent.recovery_policy is RecoveryPolicy.MANUAL
                    ):
                        await self._fail(error)
                        return
                    await self._notify_stream_error(error)
                    request = await self._recover(stream, error)
        except asyncio.CancelledError:
            if self._stream is stream and not self._terminal_notified:
                self._stop_local(SessionState.INTERRUPTED, "Execution interrupted")
                await self._notify_interrupt("Execution interrupted")
                await self._notify_finish()
                await self._notify_stream_close("Execution interrupted")
        except Exception as exc:
            if self._stream is stream and not self._terminal_notified:
                await self._fail(exc)
        finally:
            stream._done.set()

    async def _run_tool_dispatch(
        self,
        event: StreamEvent,
        stream_timeout: asyncio.Timeout,
        watchdog: StreamIdleWatchdog,
    ) -> None:
        try:
            await self._agent._dispatch_tool_event(self, event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The producer no longer awaits dispatch; surface protocol-level
            # failures (invalid tool event, report failure) as a terminal
            # session error instead of an unretrieved task exception.
            log.exception("Tool dispatch failed for session %s", self.session_id)
            if not self._terminal_notified:
                await self._fail(exc)
        finally:
            watchdog.tool_finished(stream_timeout)

    async def _disconnected(self, stream: SessionStream, reason: str) -> ChatRequest:
        if self._active_resume_entry is not None:
            self._fail_resume_submission(
                RecoveryError("resume-stream-ended-before-acknowledgement")
            )
        self._state = SessionState.DISCONNECTED
        # One freeze fact drives exactly one disconnect settlement.
        self._context.consume_network_freeze()
        self._release_resume_lease()
        await self._notify_stream_close(reason)
        if self._agent.recovery_policy is RecoveryPolicy.MANUAL:
            await self._finish(SessionState.DISCONNECTED, reason)
            raise _RecoveryFinished
        if not self._automatic_recovery_safe:
            await self._fail(RecoveryError("Automatic recovery is unsafe after report failure"))
            raise _RecoveryFinished
        return await self._recover(stream, None)

    async def _recover(
        self, stream: SessionStream, disconnect_cause: Exception | None
    ) -> ChatRequest:
        self._state = SessionState.DISCONNECTED
        self._context.consume_network_freeze()
        self._note_draining_retry_after(disconnect_cause)
        self._release_resume_lease()
        last_error = disconnect_cause
        for attempt in range(1, self._agent.recovery_max_attempts + 1):
            otel = self._agent._otel
            if otel is not None:
                otel.record_reconnect(self.session_id)
            delay = min(
                self._agent.recovery_max_backoff,
                self._agent.recovery_min_backoff * (2 ** (attempt - 1)),
            )
            # retry_after from a freeze event / 503 server_draining only floors the
            # bounded backoff; it never shortens it and stays capped by the maximum.
            hint = self._context.retry_after_hint_seconds
            if hint is not None:
                delay = max(delay, min(self._agent.recovery_max_backoff, hint * 1000))
            if delay:
                await asyncio.sleep(delay)
            if self._stream is not stream or self._terminal_notified:
                raise _RecoveryFinished
            try:
                await self._agent.protocol.refresh()
                flow_id = await self._agent.resolve_flow_id()
                checkpoints = await self._agent.execution.list_resumable(flow_id, self.session_id)
                checkpoint = self._select_checkpoint(checkpoints)
                session = await self._agent._session_status(self.session_id)
                generation = self._context.recovery_generation
                if self._stream is not stream or self._terminal_notified:
                    raise _RecoveryFinished
                if checkpoint is not None and self._usable_checkpoint(checkpoint):
                    self._context.update_checkpoint(checkpoint, generation)
                    if checkpoint.requires_user_resume:
                        await self._finish(SessionState.PAUSED, "Execution requires user resume")
                        raise _RecoveryFinished
                    try:
                        self._hold_resume_lease(checkpoint.id)
                    except SessionConflictError as exc:
                        # Another recovery path owns this checkpoint; Java treats the lease
                        # conflict as recoverable, so back off and retry instead of failing.
                        last_error = exc
                        continue
                    try:
                        return self._build_resume_request(checkpoint, flow_id)
                    except Exception:
                        self._release_resume_lease()
                        raise
                run_status = self._text(session, "run_status") if session else None
                if run_status == "waiting" or (
                    checkpoint is not None and checkpoint.status == "waiting"
                ):
                    # Phase 17.4: waiting is not execution loss and never a safe
                    # start; external backfill drives resume via resume_requested.
                    await self._finish(
                        SessionState.SUSPENDED,
                        "Execution is waiting for external tool results",
                    )
                    raise _RecoveryFinished
                if (
                    self._context.run_id is None
                    and session is not None
                    and (session.get("executing") is True or run_status in _ACTIVE_RUN_STATUSES)
                ):
                    self._context.adopt_execution(
                        self._text(session, "executing_run_id"),
                        self._text(session, "execution_attempt_id"),
                        generation,
                    )
                if self._original_run_active(session):
                    return self._build_attach_request(
                        self._text(session, "execution_attempt_id") if session else None
                    )
                if run_status in _COMPLETED_RUN_STATUSES:
                    await self._finish(SessionState.DONE, "Run completed on server")
                    raise _RecoveryFinished
                if run_status in {"cancelled", "cancel_requested"}:
                    self._stop_local(SessionState.CANCELLED, "Cancelled on server")
                    await self._notify_interrupt("Cancelled on server")
                    await self._notify_stream_close("Cancelled on server")
                    raise _RecoveryFinished
                checkpoint_lost = checkpoint is not None and checkpoint.status == "expired"
                execution_lost = (
                    session is None or run_status in _FAILED_RUN_STATUSES or checkpoint_lost
                )
                if execution_lost and self._can_restart(checkpoint):
                    return await self._restart_after_execution_loss(session is None)
                if execution_lost:
                    raise RecoveryError("Server execution is no longer safely recoverable")
                last_error = RecoveryError(
                    f"Server execution state is not yet recoverable: {run_status or 'unknown'}"
                )
            except _RecoveryFinished:
                raise
            except Exception as exc:
                if self._nonrecoverable(exc):
                    await self._fail(exc)
                    raise _RecoveryFinished from exc
                last_error = exc
                self._note_draining_retry_after(exc)
        error = RecoveryError("Recovery attempts exhausted")
        if last_error is not None:
            error.__cause__ = last_error
        await self._fail(error)
        raise _RecoveryFinished

    async def _restart_after_execution_loss(self, session_missing: bool) -> ChatRequest:
        self._release_resume_lease()
        if session_missing:
            resolved_id = await self._agent._new_session_id()
            self._agent.sessions.update_id(self.session_id, resolved_id, self)
        input_value = self._context.last_input_value
        if input_value is None:
            raise RecoveryError("No previous input is available for safe restart")
        request = self._template_request(input_value)
        self._context.begin(request)
        self._pending_tool_results.clear()
        self._active_resume_entry = None
        self._state = SessionState.RESTARTING
        return request

    def _build_attach_request(self, execution_attempt_id: str | None = None) -> ChatRequest:
        self._active_resume_entry = None
        request = self._recovery_request("attach")
        request.execution_attempt_id = execution_attempt_id or self._context.execution_attempt_id
        request.after_event_id = self._context.after_event_id
        request.subscription_id = str(uuid.uuid4())
        return request

    def _build_resume_request(
        self,
        checkpoint: ResumableCheckpoint,
        flow_id: str,
        *,
        prepared: PreparedToolResults | None = None,
    ) -> ChatRequest:
        request = self._recovery_request("resume")
        request.checkpoint_id = checkpoint.id
        request.checkpoint_version = checkpoint.version
        if prepared is None:
            adapter = CheckpointToolResultsAdapter(self._agent.outbox)
            try:
                prepared = adapter.prepare(
                    checkpoint, flow_id, self.session_id, self._pending_tool_results
                )
                self._active_resume_persisted = True
            except ReportConflictError:
                self._active_resume_entry = None
                raise
            except Exception:
                prepared = adapter.direct(
                    checkpoint, flow_id, self.session_id, self._pending_tool_results
                )
                self._active_resume_persisted = False
                log.error(
                    "Unable to persist checkpoint tool results for session %s", self.session_id
                )
        else:
            self._active_resume_persisted = True
        self._active_resume_entry = prepared.entry
        if prepared.has_results:
            request.tool_results = prepared.tool_results
            request.submission_id = prepared.entry.submission_id if prepared.entry else None
        request.subscription_id = str(uuid.uuid4())
        return request

    def _recovery_request(self, mode: Literal["attach", "resume"]) -> ChatRequest:
        request = ChatRequest(
            input_value="",
            session_id=self.session_id,
            run_id=self._context.run_id,
            execution_mode=mode,
        )
        # Recovery must carry the original request_type (Java AgentSessionImpl
        # recoveryRequest; Electron assits-chat-core sends it on resume too).
        # Omitting it lets the backend fall back to the client_type default
        # (desktop -> agent -> hermes), which mismatches the checkpoint's
        # runtime_strategy for ask/plan runs and blocks resume.
        request.request_type = self._context.request_type
        self._apply_identity(request)
        request.available_tools = deepcopy(self._context.available_tools)
        request.client_mcp_servers = deepcopy(self._context.client_mcp_servers)
        request.client_skill_packages = deepcopy(self._context.client_skill_packages)
        request.requested_skill_names = list(self._context.requested_skill_names)
        return request

    def _hold_resume_lease(self, checkpoint_id: str) -> None:
        # The lease spans the whole resumed execution (Java H1): a concurrent resume of the
        # same checkpoint must fail while the first one is still streaming. Renewed on stream
        # activity, released at every terminal/paused/disconnected transition.
        key = f"{self.session_id}/{checkpoint_id}"
        owner = str(uuid.uuid4())
        if not self._agent.sessions.resume_leases.try_acquire(key, owner):
            raise SessionConflictError(
                f"Resume lease is already held for checkpoint {checkpoint_id}"
            )
        self._release_resume_lease()
        self._resume_lease = (key, owner)

    def _release_resume_lease(self) -> None:
        if self._resume_lease is not None:
            key, owner = self._resume_lease
            self._agent.sessions.resume_leases.release(key, owner)
            self._resume_lease = None

    def _renew_resume_lease(self) -> None:
        if self._resume_lease is not None:
            key, owner = self._resume_lease
            self._agent.sessions.resume_leases.try_acquire(key, owner)

    def _select_checkpoint(
        self, checkpoints: list[ResumableCheckpoint]
    ) -> ResumableCheckpoint | None:
        if self._context.checkpoint_id is not None:
            return next(
                (item for item in checkpoints if item.id == self._context.checkpoint_id), None
            )
        if self._context.run_id is not None:
            return next((item for item in checkpoints if item.run_id == self._context.run_id), None)
        return checkpoints[0] if len(checkpoints) == 1 else None

    def _validate_checkpoint(self, checkpoint: ResumableCheckpoint) -> None:
        if not checkpoint.id or not checkpoint.run_id:
            raise RecoveryError("Checkpoint id and run id are required")
        if checkpoint.session_id and checkpoint.session_id != self.session_id:
            raise RecoveryError("Checkpoint belongs to another session")
        if self._context.run_id and checkpoint.run_id != self._context.run_id:
            raise RecoveryError("Checkpoint belongs to another run")
        if checkpoint.status == "waiting":
            # Waiting checkpoints are not lease-resumable; the platform drives
            # resume once external tool results are complete (Phase 17.4).
            raise RecoveryError("Checkpoint is waiting for external tool results")

    @staticmethod
    def _usable_checkpoint(checkpoint: ResumableCheckpoint | None) -> bool:
        # The platform's /run/checkpoints/resumable only returns paused/ready;
        # a waiting checkpoint is never lease-resumable (Phase 17.4). Results
        # arrive externally and the platform drives resume via resume_requested.
        return checkpoint is not None and checkpoint.status in {"ready", "paused"}

    def _original_run_active(self, session: dict[str, Any] | None) -> bool:
        if session is None or self._context.run_id is None:
            return False
        if self._text(session, "executing_run_id") != self._context.run_id:
            return False
        return (
            session.get("executing") is True
            or self._text(session, "run_status") in _ACTIVE_RUN_STATUSES
        )

    def _can_restart(self, checkpoint: ResumableCheckpoint | None) -> bool:
        if (
            not self._agent.auto_restart_on_execution_loss
            or self._context.last_input_value is None
            or self._tool_execution_observed
            or not self._automatic_recovery_safe
        ):
            return False
        return checkpoint is None or (
            not checkpoint.waiting_call_ids and not checkpoint.has_uncertain_side_effects
        )

    def _prune_acknowledged_results(self) -> None:
        for call_id, payload in list(self._pending_tool_results.items()):
            run_id = payload.get("run_id")
            if not isinstance(run_id, str):
                continue
            stored_id = entry_id(OutboxType.CLIENT_TOOL_RESULT, run_id + "\0" + call_id)
            stored = self._agent.outbox.find(stored_id)
            if stored is None:
                self._pending_tool_results.pop(call_id, None)

    def _acknowledge_resume_submission(self) -> None:
        entry = self._active_resume_entry
        if entry is None:
            return
        self._active_resume_entry = None
        if self._active_resume_persisted:
            try:
                CheckpointToolResultsAdapter(self._agent.outbox).accepted(entry)
            except Exception:
                log.exception("Unable to clean acknowledged checkpoint submission")

    def _fail_resume_submission(self, error: Exception) -> None:
        entry = self._active_resume_entry
        if entry is None:
            return
        self._active_resume_entry = None
        if not self._active_resume_persisted:
            self._automatic_recovery_safe = False
            log.error("Unpersisted checkpoint tool results could not be acknowledged")
            return
        try:
            CheckpointToolResultsAdapter(self._agent.outbox).failed(entry, error)
        except Exception:
            log.exception("Unable to update checkpoint submission")

    @staticmethod
    def _nonrecoverable(error: Exception) -> bool:
        if isinstance(
            error, (ProtocolError, ReportConflictError, SessionConflictError, LicenseError)
        ):
            return True
        # 4003 covers permission/quota/license/model-key entry refusal; none is safe to auto-retry.
        if isinstance(error, StreamClosedError) and error.close_code == 4003:
            return True
        return isinstance(error, ApiError) and error.status_code in {400, 401, 402, 403, 404, 422}

    def _note_draining_retry_after(self, error: Exception | None) -> None:
        if (
            isinstance(error, ApiError)
            and error.status_code == 503
            and isinstance(error.detail, dict)
        ):
            value = error.detail.get("retry_after")
            if isinstance(value, int) and not isinstance(value, bool):
                self._context.note_retry_after_hint(value)

    @staticmethod
    def _text(value: dict[str, Any] | None, key: str) -> str | None:
        if value is None:
            return None
        item = value.get(key)
        return item if isinstance(item, str) and item.strip() else None

    def _stop_local(self, state: SessionState, reason: str) -> None:
        self._release_resume_lease()
        self._agent.tools.approvals.deny_all(reason, session_id=self.session_id)
        self._terminal_notified = True
        self._state = state
        self._end_otel_chat()
        self._context.next_recovery_generation()
        self._events.close_nowait(reason)
        stream = self._stream
        if (
            stream is not None
            and stream._task is not None
            and stream._task is not asyncio.current_task()
        ):
            stream._task.cancel()
        # In-flight tool dispatch tasks belong to this run: cancel them so a
        # denied/timed-out approval or a paused run never leaves an orphan
        # executing after the terminal transition (late results are already
        # discarded by the generation/cancellation guards in _dispatch_tool_event).
        for task in list(self._tool_tasks):
            if task is not asyncio.current_task():
                task.cancel()
        self._agent.sessions.remove(self)

    async def _finish(self, state: SessionState, reason: str) -> None:
        self._release_resume_lease()
        self._terminal_notified = True
        self._state = state
        self._end_otel_chat()
        if state not in {SessionState.PAUSED, SessionState.SUSPENDED}:
            # Terminal runs must not leave in-flight tool dispatch tasks behind.
            for task in list(self._tool_tasks):
                if task is not asyncio.current_task():
                    task.cancel()
            await self._notify_finish()
        await self._notify_stream_close(reason)
        self._agent.sessions.remove(self)
        await self._events.close(reason)

    @staticmethod
    def _as_license_error(error: Exception) -> Exception:
        """Surface a license-derived HTTP 403 (REST/SSE) or close-4003 reason as the
        distinct terminal type; other errors pass through unchanged."""
        if isinstance(error, ApiError) and error.status_code == 403:
            if is_license_detail(error.detail):
                return LicenseExpiredError(str(error.detail), detail=error.detail)
        if isinstance(error, StreamClosedError) and error.close_code == 4003:
            license_error = license_error_from_close_reason(str(error))
            if license_error is not None:
                return license_error
        return error

    async def _fail(self, error: Exception) -> None:
        error = self._as_license_error(error)
        self._release_resume_lease()
        self._terminal_notified = True
        self._state = SessionState.ERROR
        self._end_otel_chat(error)
        for task in list(self._tool_tasks):
            if task is not asyncio.current_task():
                task.cancel()
        self._agent.tools.approvals.deny_all("Session execution failed", session_id=self.session_id)
        await self._notify_stream_error(error)
        await self._notify_finish()
        await self._notify_stream_close(str(error))
        self._agent.sessions.remove(self)
        await self._events.fail(error)

    async def _notify_stream_event(self, event: StreamEvent) -> None:
        for hook in self._all_stream_hooks():
            try:
                await maybe_await(hook.on_event(self.session_id, event))
            except Exception:
                log.exception("Stream event hook failed")
        text = event.message_text
        if text is not None:
            for hook in self._all_stream_hooks():
                try:
                    await maybe_await(hook.on_chunk(self.session_id, text))
                except Exception:
                    log.exception("Stream chunk hook failed")

    async def _notify_start(self) -> None:
        for hook in self._all_session_hooks():
            try:
                await maybe_await(hook.on_start(self.session_id))
            except Exception:
                log.exception("Session start hook failed")

    async def _notify_finish(self) -> None:
        await self._agent.plugins.finish_session(self.session_id)
        for hook in self._all_session_hooks():
            try:
                await maybe_await(hook.on_finish(self.session_id))
            except Exception:
                log.exception("Session finish hook failed")

    async def _notify_interrupt(self, reason: str) -> None:
        for hook in self._all_session_hooks():
            try:
                await maybe_await(hook.on_interrupt(self.session_id, reason))
            except Exception:
                log.exception("Session interrupt hook failed")

    async def _notify_close(self) -> None:
        for hook in self._all_session_hooks():
            try:
                await maybe_await(hook.on_close(self.session_id))
            except Exception:
                log.exception("Session close hook failed")

    async def _notify_stream_error(self, error: BaseException) -> None:
        for hook in self._all_stream_hooks():
            try:
                await maybe_await(hook.on_error(self.session_id, error))
            except Exception:
                log.exception("Stream error hook failed")

    async def _notify_stream_close(self, reason: str) -> None:
        for hook in self._all_stream_hooks():
            try:
                await maybe_await(hook.on_close(self.session_id, reason))
            except Exception:
                log.exception("Stream close hook failed")

    def _all_stream_hooks(self) -> list[StreamHook]:
        return [*self._agent._stream_hooks, *self._stream_hooks]

    def _all_session_hooks(self) -> list[SessionHook]:
        return [*self._agent._session_hooks, *self._session_hooks]


class _RecoveryFinished(Exception):
    pass


class SessionManager:
    def __init__(self, agent: TaiyiAgent, max_sessions: int) -> None:
        self._agent = agent
        self._max_sessions = max_sessions
        self._sessions: dict[str, AgentSession] = {}
        self._lock = asyncio.Lock()
        self.resume_leases = ResumeLeaseRegistry()

    def create(self, session_id: str | None = None, **hooks: Any) -> AgentSession:
        session = AgentSession(self._agent, session_id or str(uuid.uuid4()), **hooks)
        self.register(session)
        return session

    def register(self, session: AgentSession) -> None:
        existing = self._sessions.get(session.session_id)
        if existing is session:
            return
        if existing is not None:
            raise SessionConflictError(f"Session ID is already registered: {session.session_id}")
        if len(self._sessions) >= self._max_sessions:
            raise SessionConflictError(f"Maximum number of sessions reached: {self._max_sessions}")
        self._sessions[session.session_id] = session

    def get(self, session_id: str) -> AgentSession | None:
        return self._sessions.get(session_id)

    def update_id(self, previous_id: str, resolved_id: str, session: AgentSession) -> None:
        existing = self._sessions.get(resolved_id)
        if existing is not None and existing is not session:
            raise SessionConflictError(f"Session ID is already registered: {resolved_id}")
        if self._sessions.get(previous_id) is not session:
            raise SessionConflictError("Session registration changed during stream startup")
        del self._sessions[previous_id]
        self._sessions[resolved_id] = session
        session._session_id = resolved_id

    def remove(self, session: AgentSession) -> None:
        if self._sessions.get(session.session_id) is session:
            del self._sessions[session.session_id]

    def executing_count(
        self, *, excluding: AgentSession | None = None, admitted_only: bool = False
    ) -> int:
        return sum(
            session is not excluding
            and session.state in EXECUTING_STATES
            and (not admitted_only or not session._concurrency_pending)
            for session in self._sessions.values()
        )

    async def interrupt_all(self) -> None:
        await asyncio.gather(
            *(session.interrupt() for session in list(self._sessions.values())),
            return_exceptions=True,
        )

    @property
    def active_session_count(self) -> int:
        return sum(
            session.state
            not in {
                SessionState.DONE,
                SessionState.ERROR,
                SessionState.CANCELLED,
                SessionState.INTERRUPTED,
            }
            for session in self._sessions.values()
        )
