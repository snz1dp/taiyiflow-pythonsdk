from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, cast

from ..agent import TaiyiAgent
from ..collaboration import ResumeRequest, TaskDispatch
from ..errors import ConfigurationError, SessionConflictError, ToolExecutionError
from ..hooks import StreamHook, maybe_await
from ..models import ChatRequest, ResumableCheckpoint, SessionState, StreamEvent
from ..session import EXECUTING_STATES, AgentSession, SessionStream
from ..tools import InMemoryReportOutbox, OutboxType
from ..transport import JsonObject, JsonValue
from .subtasks import SubtaskCapabilitySnapshot, SubtaskMcpResolver
from .tasks import ProgressReporter, TaskCancelledError, TaskDetachedError

log = logging.getLogger(__name__)

# SUSPENDED sessions hold no local execution; once the platform marks the
# checkpoint resumable (tool results ready), a resume push may adopt them
# (Phase 17.5). Waiting checkpoints never appear in the resumable list.
_ADOPTABLE_STATES = frozenset(
    {
        SessionState.IDLE,
        SessionState.DISCONNECTED,
        SessionState.ERROR,
        SessionState.SUSPENDED,
    }
)
_ACTIVE_STATES = frozenset(
    {
        SessionState.CONNECTING,
        SessionState.STREAMING,
        SessionState.TOOL_CALLING,
        SessionState.PAUSING,
        SessionState.RESUMING,
        SessionState.DISCONNECTED,
        SessionState.RESTARTING,
    }
)
# Frozen runs hold no local execution but stay RUNNING as platform tasks
# (Phase 17.7, Java WAITING == Python SUSPENDED): the task loop waits for an
# external wake-up instead of reporting a terminal status.
_FROZEN_STATES = frozenset({SessionState.PAUSED, SessionState.SUSPENDED})


@dataclass
class _ResumeAck:
    callback: Callable[[str], Awaitable[None]] | None = None
    accepted: bool = False


class _ResumeAckHook(StreamHook):
    def __init__(self, ack: _ResumeAck) -> None:
        self._ack = ack

    async def on_event(self, session_id: str, event: StreamEvent) -> None:
        # The first stream event proves the backend processed the resume first frame;
        # setting the flag before the await is the single-loop equivalent of a CAS.
        if self._ack.callback is not None and not self._ack.accepted:
            self._ack.accepted = True
            await self._ack.callback("accepted")


@dataclass
class _SessionExecution:
    session: AgentSession
    resume_ack: _ResumeAck = field(default_factory=_ResumeAck)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    resume_task: asyncio.Task[None] | None = None
    # Adopted-task terminal watch (Phase 17.7, TS-7c): text/error observed on
    # the platform-driven resume stream after restart re-adoption.
    adopted_text: list[str] = field(default_factory=list)
    adopted_error: str | None = None
    adopted_watch: asyncio.Task[None] | None = None


def _new_execution(agent: TaiyiAgent, session_id: str | None = None) -> _SessionExecution:
    ack = _ResumeAck()
    session = agent.session(session_id, stream_hooks=[_ResumeAckHook(ack)])
    return _SessionExecution(session, ack)


class _SessionControl:
    def __init__(self, session: AgentSession) -> None:
        self._session = session
        self._resume = asyncio.Event()
        self._valid = True
        self.cancel_requested = False
        self.detached = False

    async def pause(self) -> None:
        if self._valid:
            await self._session.pause()

    async def resume(self) -> None:
        if self._valid:
            self._resume.set()

    async def cancel(self) -> None:
        if self._valid:
            self.cancel_requested = True
            try:
                # Before chat() there is no run to cancel remotely; the flag alone stops the
                # start. Frozen runs (PAUSED/SUSPENDED) are not "active" but are cancellable:
                # the server marks their unfinished calls cancelled at the cancel checkpoint.
                if self._session.state in _ACTIVE_STATES or self._session.state in _FROZEN_STATES:
                    await self._session.cancel()
            finally:
                self._resume.set()

    async def detach(self) -> None:
        """Local-only shutdown detach (Phase 17.7, Java SessionControl.detach).

        Release the local slot without touching the platform run: interrupt()
        is a no-op on frozen states, so SUSPENDED/PAUSED runs stay frozen
        server-side for restart re-adoption; active runs are interrupted
        locally only (no server cancel), letting attach/resume recover them.
        """
        self.detached = True
        await self._session.interrupt()
        self._resume.set()

    def invalidate(self) -> None:
        self._valid = False
        self._resume.set()

    async def wait_resume(self) -> None:
        # SUSPENDED is woken by the platform resume notification (resume_agent_loop
        # -> session.resume(checkpoint) leaves the frozen state); the poll fallback
        # covers state transitions that never set the event.
        while True:
            if self.detached:
                # Unwind the run loop; TaskExecutor.detach_all marks the execution
                # REPORT_UNKNOWN so no terminal status is reported to the platform.
                raise TaskDetachedError
            if not self._valid or self._session.state not in _FROZEN_STATES:
                return
            try:
                await asyncio.wait_for(self._resume.wait(), 0.2)
            except TimeoutError:
                continue
            self._resume.clear()
            # Woken by an explicit signal (control.resume / cancel / detach):
            # return so the run loop can drive session.resume() itself. The
            # state may still be frozen here; only the poll-timeout path above
            # keeps looping to catch transitions that never set the event.
            return


class AgentSessionTaskHandler:
    def __init__(
        self,
        agent_factory: Callable[[str], TaiyiAgent],
        *,
        on_control: Callable[[TaskDispatch, _SessionControl, bool], Awaitable[None] | None]
        | None = None,
        mcp_resolver: SubtaskMcpResolver | None = None,
        on_task_waiting: Callable[[str, list[str]], Awaitable[None] | None] | None = None,
        on_adopted_success: Callable[[TaskDispatch, JsonObject], Awaitable[None] | None]
        | None = None,
        on_adopted_failure: Callable[[TaskDispatch, str], Awaitable[None] | None] | None = None,
    ) -> None:
        self._agent_factory = agent_factory
        self._agents: dict[str, TaiyiAgent] = {}
        self._sessions: dict[str, _SessionExecution] = {}
        self._resume_gates: dict[str, asyncio.Lock] = {}
        self._recovery_in_flight = False
        self._on_control = on_control
        self._mcp_resolver = mcp_resolver
        # Local-only observation of tool_suspend freezes (TS-D): no platform
        # progress is reported; observer exceptions never break execution.
        self._on_task_waiting = on_task_waiting
        # Terminal outcome of adopted (restart-reconciled) tasks (TS-7c): the
        # original execute() unwound during the previous instance's detach.
        self._on_adopted_success = on_adopted_success
        self._on_adopted_failure = on_adopted_failure

    def agent_for(self, flow_id: str) -> TaiyiAgent:
        agent = self._agents.get(flow_id)
        if agent is None:
            agent = self._agent_factory(flow_id)
            self._agents[flow_id] = agent
        return agent

    async def execute(self, task: TaskDispatch, progress: ProgressReporter) -> JsonValue:
        if not task.flow_id.strip() or not task.input_value.strip():
            raise ConfigurationError("Agent session task requires flow_id and input_value")
        agent = self.agent_for(task.flow_id)
        if task.session_id:
            key = f"{task.flow_id}\0{task.session_id}"
            execution = self._sessions.get(key)
            if execution is None:
                execution = _new_execution(agent, task.session_id)
                self._sessions[key] = execution
        else:
            execution = _new_execution(agent)
        async with execution.lock:
            return await self._run(execution, task)

    async def _run(self, execution: _SessionExecution, task: TaskDispatch) -> JsonValue:
        session = execution.session
        control = _SessionControl(session)
        if self._on_control is not None:
            await maybe_await(self._on_control(task, control, True))
        text: list[str] = []
        stream: SessionStream | None = None
        waiting_notified = False
        try:
            # Registration replays a pending cancel; re-check before opening the stream
            # so a cancel that arrived during preparation is never lost.
            if control.cancel_requested:
                raise TaskCancelledError
            request = await self._chat_request(task)
            stream = session.chat(request)
            while True:
                if control.cancel_requested:
                    # Covers a cancel that slipped between the pre-start check and chat().
                    if session.state in _ACTIVE_STATES:
                        try:
                            await session.cancel()
                        except SessionConflictError:
                            pass
                    raise TaskCancelledError
                if stream is not None:
                    async for event in stream:
                        if event.message_text is not None:
                            text.append(event.message_text)
                        if event.is_error:
                            raise ToolExecutionError(
                                f"Agent session failed: {event.error_message or 'unknown error'}"
                            )
                if session.state in _FROZEN_STATES:
                    # SUSPENDED (tool_suspend freeze) waits for an external wake-up
                    # like PAUSED: the task stays RUNNING and no success/failure
                    # is reported. The platform resume notification (checkpoint
                    # ready) drives resume_agent_loop -> session.resume(checkpoint).
                    if session.state is SessionState.SUSPENDED and not waiting_notified:
                        waiting_notified = True
                        await self._notify_task_waiting(
                            task.task_id, list(session.run_context.waiting_call_ids)
                        )
                    await control.wait_resume()
                    if control.cancel_requested or control.detached:
                        continue
                    if session.state in _FROZEN_STATES:
                        # Woken by something other than a platform resume
                        # (e.g. local control.resume); discover and resume.
                        stream = await session.resume()
                        continue
                    # The session already left the frozen state (platform
                    # resume drove session.resume(checkpoint), or a local
                    # wake-up raced the transition). The old stream is
                    # exhausted; do NOT re-iterate it (busy loop). Let the
                    # platform-driven resume task finish consuming the new
                    # stream, then fall through to the terminal checks below.
                    resume_task = execution.resume_task
                    if resume_task is not None and not resume_task.done():
                        await asyncio.wait({resume_task}, timeout=1.0)
                    stream = None
                waiting_notified = False
                if session.state in {SessionState.CANCELLED, SessionState.INTERRUPTED}:
                    raise TaskCancelledError
                if session.state is not SessionState.DONE:
                    raise ToolExecutionError(f"Agent session ended in state {session.state.value}")
                return {
                    "session_id": session.session_id,
                    "run_id": session.run_context.run_id,
                    "text": "".join(text),
                }
        finally:
            control.invalidate()
            if stream is not None and not control.detached:
                # A detached run keeps its server-side state untouched;
                # interrupt() already released local resources.
                await stream.aclose()
            if self._on_control is not None:
                await maybe_await(self._on_control(task, control, False))

    async def _notify_task_waiting(self, task_id: str, waiting_call_ids: list[str]) -> None:
        if self._on_task_waiting is None:
            return
        try:
            await maybe_await(self._on_task_waiting(task_id, waiting_call_ids))
        except asyncio.CancelledError:
            raise
        except Exception:
            # Observer failures must never break task execution (WorkerHook policy).
            log.warning("Task waiting observer failed", exc_info=True)

    async def adopt_waiting_task(self, task: TaskDispatch) -> None:
        """Restart reconciliation for RUNNING task snapshots (Phase 17.7, TS-D).

        After a worker restart the local registry is empty, so a platform
        RUNNING task lands as REPORT_UNKNOWN and is never re-executed. If its
        session still has waiting suspensions on the platform, adopt a passive
        SUSPENDED session so the later platform resume notification can drive
        resume_agent_loop on this instance. Read-only: never replays suspend
        declarations or backfills, never reports task status.
        """
        if not task.flow_id.strip() or not task.session_id.strip():
            return
        key = f"{task.flow_id}\0{task.session_id}"
        gate = self._resume_gates.get(key)
        if gate is None:
            gate = asyncio.Lock()
            self._resume_gates[key] = gate
        async with gate:
            if key in self._sessions:
                return
            try:
                agent = self.agent_for(task.flow_id)
                waiting_calls = [
                    call
                    for call in await agent.suspended_tools.list_waiting(limit=200)
                    if call.session_id == task.session_id
                ]
                if not waiting_calls:
                    return
                run_id = waiting_calls[0].run_id
                if not run_id:
                    return
                call_ids = [call.call_id for call in waiting_calls if call.run_id == run_id]
                execution = _new_execution(agent, task.session_id)
                # Only the run identity is adopted locally; seeding call ids
                # from this stale snapshot could wrongly re-trigger the
                # missed-event freeze fallback on the resumed stream's close.
                execution.session.attach_waiting(run_id)
                self._sessions[key] = execution
                await self._notify_task_waiting(task.task_id, call_ids)
                execution.adopted_watch = asyncio.create_task(
                    self._watch_adopted_outcome(execution, task)
                )
                log.info(
                    "Adopted waiting session %s for RUNNING task %s after restart",
                    task.session_id,
                    task.task_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                # Best-effort: a failed probe leaves the task untouched
                # (REPORT_UNKNOWN) for the next round; never replay work on
                # unknown state.
                log.warning(
                    "Waiting-task reconciliation stays pending for task %s",
                    task.task_id,
                    exc_info=True,
                )

    async def _watch_adopted_outcome(
        self, execution: _SessionExecution, task: TaskDispatch
    ) -> None:
        """Adopted-task terminal watch (TS-7c): report the outcome exactly once
        after the platform resume drives the adopted session to DONE/ERROR.
        WAITING re-freezes keep watching; DISCONNECTED and other transport
        states stay pending for the recovery round instead of a false failure.
        """
        session = execution.session
        try:
            while True:
                resume_task = execution.resume_task
                if resume_task is not None and not resume_task.done():
                    await asyncio.wait({resume_task}, timeout=0.5)
                else:
                    await asyncio.sleep(0.5)
                state = session.state
                if state in _FROZEN_STATES or state in _ACTIVE_STATES:
                    continue
                if state in {SessionState.CANCELLED, SessionState.INTERRUPTED}:
                    # Platform-side cancel already reconciles the task.
                    return
                if state is SessionState.DONE and execution.adopted_error is None:
                    result: JsonObject = {
                        "session_id": session.session_id,
                        "run_id": session.run_context.run_id,
                        "text": "".join(execution.adopted_text),
                    }
                    if self._on_adopted_success is not None:
                        await maybe_await(self._on_adopted_success(task, result))
                else:
                    message = execution.adopted_error or (
                        f"Adopted session ended in state {state.value}"
                    )
                    if self._on_adopted_failure is not None:
                        await maybe_await(self._on_adopted_failure(task, message))
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning(
                "Adopted-task outcome watch failed for task %s", task.task_id, exc_info=True
            )

    async def _chat_request(self, task: TaskDispatch) -> ChatRequest:
        if task.task_kind != "dialogue_subtask":
            return ChatRequest(input_value=task.input_value)
        if not task.child_run_id or not task.child_session_id or not task.source_run_id:
            raise ConfigurationError(
                "Dialogue subtask requires child_run_id, child_session_id and source_run_id"
            )
        if task.request_mode not in {"ask", "plan", "agent"}:
            raise ConfigurationError("Dialogue subtask request_mode is invalid")
        command_value = task.payload.get("command_payload", task.payload.get("command"))
        command = command_value if isinstance(command_value, Mapping) else task.payload
        snapshot = SubtaskCapabilitySnapshot.from_mapping(command)
        request = ChatRequest(
            input_value=task.input_value,
            run_id=task.child_run_id,
            parent_id=task.source_run_id,
            request_type=cast(Literal["ask", "plan", "agent"], task.request_mode),
        )
        snapshot.apply(request)
        if snapshot.client_mcp_server_names:
            if self._mcp_resolver is None:
                raise ConfigurationError("Dialogue subtask MCP resolver is not configured")
            allowed = frozenset(snapshot.client_mcp_server_names)
            resolved = await maybe_await(self._mcp_resolver.resolve(task.flow_id, allowed))
            if not isinstance(resolved, Mapping):
                raise ConfigurationError("Subtask MCP resolver must return an object")
            request.client_mcp_servers = {
                name: copy.deepcopy(dict(config))
                for name, config in resolved.items()
                if name in allowed and isinstance(config, Mapping)
            }
        return request

    async def resume_agent_loop(
        self, request: ResumeRequest, ack: Callable[[str], Awaitable[None]]
    ) -> None:
        """Platform-driven checkpoint resume (agent_loop.resume.v1).

        Unacknowledged failures propagate so the plugin releases its dedup claim and the
        platform can re-deliver; the per-key gate keeps concurrent retries from racing.
        """
        agent = self.agent_for(request.flow_id)
        key = f"{request.flow_id}\0{request.session_id}"
        gate = self._resume_gates.get(key)
        if gate is None:
            gate = asyncio.Lock()
            self._resume_gates[key] = gate
        async with gate:
            existing = self._sessions.get(key)
            if existing is not None and existing.session.state in EXECUTING_STATES:
                await ack("already_running")
                return
            checkpoints = await agent.execution.list_resumable(request.flow_id, request.session_id)
            match = next(
                (
                    candidate
                    for candidate in checkpoints
                    if candidate.id == request.checkpoint_id
                    and candidate.version == request.checkpoint_version
                ),
                None,
            )
            if match is None:
                await ack("ignored_stale")
                return
            if existing is not None and existing.session.state in _ADOPTABLE_STATES:
                current_run_id = existing.session.run_context.run_id
                if current_run_id is not None and current_run_id != match.run_id:
                    await ack("ignored_stale")
                    return
                await self._resume_checkpoint(existing, match, ack)
                return
            if existing is not None and self._sessions.get(key) is existing:
                del self._sessions[key]
            execution = _new_execution(agent, request.session_id)
            self._sessions[key] = execution
            await self._resume_checkpoint(execution, match, ack)

    async def _resume_checkpoint(
        self,
        execution: _SessionExecution,
        checkpoint: ResumableCheckpoint,
        ack: Callable[[str], Awaitable[None]],
    ) -> None:
        previous = execution.resume_task
        if previous is not None and not previous.done():
            previous.cancel()
        execution.resume_ack.accepted = False
        execution.resume_ack.callback = ack
        stream = await execution.session.resume(checkpoint)
        execution.resume_task = asyncio.create_task(self._drain_resumed(stream, execution))

    async def _drain_resumed(
        self, stream: SessionStream, execution: _SessionExecution | None = None
    ) -> None:
        try:
            async for event in stream:
                if execution is not None:
                    # Adopted-task watch inputs (TS-7c): text and protocol
                    # error observed on the platform-driven resume stream.
                    if event.message_text is not None:
                        execution.adopted_text.append(event.message_text)
                    if event.is_error:
                        execution.adopted_error = event.error_message or "unknown error"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if execution is not None:
                execution.adopted_error = str(exc)
            log.warning("Platform-driven agent loop resume failed", exc_info=True)
        finally:
            await stream.aclose()

    async def flush_tool_reports(self) -> None:
        for agent in list(self._agents.values()):
            await agent.tool_reporter.flush()
            await agent.reconcile_dead_letters()

    async def flush_resume_reports(self, outbox: InMemoryReportOutbox | None) -> None:
        if outbox is None:
            for agent in list(self._agents.values()):
                await agent.flush_resume_reports()
            return
        flow_ids: set[str] = set()
        for entry in outbox.list(OutboxType.CHECKPOINT_TOOL_RESULTS):
            if entry.is_due and entry.flow_id:
                flow_ids.add(entry.flow_id)
        for flow_id in sorted(flow_ids):
            await self.agent_for(flow_id).flush_resume_reports()

    async def recover_disconnected_sessions(self) -> None:
        """Reconnect recovery round: single-flight, every disconnected session resumes in
        parallel. An explicit external trigger, so it also applies under MANUAL policy; a
        session-level failure leaves that session pending and never aborts the round.
        """
        if self._recovery_in_flight:
            return
        self._recovery_in_flight = True
        try:
            await asyncio.gather(
                *(
                    self._recover_one(execution)
                    for execution in list(self._sessions.values())
                    if execution.session.state is SessionState.DISCONNECTED
                )
            )
        finally:
            self._recovery_in_flight = False

    async def _recover_one(self, execution: _SessionExecution) -> None:
        session = execution.session
        try:
            stream = await session.resume()
        except Exception:
            log.warning("Recovery stays pending for session %s", session.session_id, exc_info=True)
            return
        previous = execution.resume_task
        if previous is not None and not previous.done():
            previous.cancel()
        execution.resume_task = asyncio.create_task(self._drain_resumed(stream, execution))

    async def aclose(self) -> None:
        agents = list(self._agents.values())
        executions = list(self._sessions.values())
        self._agents.clear()
        self._sessions.clear()
        self._resume_gates.clear()
        tasks = [
            pending
            for execution in executions
            for pending in (execution.resume_task, execution.adopted_watch)
            if pending is not None and not pending.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for agent in agents:
            await agent.aclose()
