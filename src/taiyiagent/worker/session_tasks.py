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
from ..transport import JsonValue
from .subtasks import SubtaskCapabilitySnapshot, SubtaskMcpResolver
from .tasks import ProgressReporter, TaskCancelledError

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
                # Before chat() there is no run to cancel remotely; the flag alone stops the start.
                if self._session.state in _ACTIVE_STATES:
                    await self._session.cancel()
            finally:
                self._resume.set()

    def invalidate(self) -> None:
        self._valid = False
        self._resume.set()

    async def wait_resume(self) -> None:
        await self._resume.wait()
        self._resume.clear()


class AgentSessionTaskHandler:
    def __init__(
        self,
        agent_factory: Callable[[str], TaiyiAgent],
        *,
        on_control: Callable[[TaskDispatch, _SessionControl, bool], Awaitable[None] | None]
        | None = None,
        mcp_resolver: SubtaskMcpResolver | None = None,
    ) -> None:
        self._agent_factory = agent_factory
        self._agents: dict[str, TaiyiAgent] = {}
        self._sessions: dict[str, _SessionExecution] = {}
        self._resume_gates: dict[str, asyncio.Lock] = {}
        self._recovery_in_flight = False
        self._on_control = on_control
        self._mcp_resolver = mcp_resolver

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
            return await self._run(execution.session, task)

    async def _run(self, session: AgentSession, task: TaskDispatch) -> JsonValue:
        control = _SessionControl(session)
        if self._on_control is not None:
            await maybe_await(self._on_control(task, control, True))
        text: list[str] = []
        stream: SessionStream | None = None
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
                async for event in stream:
                    if event.message_text is not None:
                        text.append(event.message_text)
                    if event.is_error:
                        raise ToolExecutionError(
                            f"Agent session failed: {event.error_message or 'unknown error'}"
                        )
                if session.state is SessionState.PAUSED:
                    await control.wait_resume()
                    if control.cancel_requested:
                        continue
                    stream = await session.resume()
                    continue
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
            if stream is not None:
                await stream.aclose()
            if self._on_control is not None:
                await maybe_await(self._on_control(task, control, False))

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
        execution.resume_task = asyncio.create_task(self._drain_resumed(stream))

    @staticmethod
    async def _drain_resumed(stream: SessionStream) -> None:
        try:
            async for _ in stream:
                pass
        except asyncio.CancelledError:
            raise
        except Exception:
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
        execution.resume_task = asyncio.create_task(self._drain_resumed(stream))

    async def aclose(self) -> None:
        agents = list(self._agents.values())
        executions = list(self._sessions.values())
        self._agents.clear()
        self._sessions.clear()
        self._resume_gates.clear()
        tasks = [
            execution.resume_task
            for execution in executions
            if execution.resume_task is not None and not execution.resume_task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for agent in agents:
            await agent.aclose()
