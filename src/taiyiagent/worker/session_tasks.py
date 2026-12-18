from __future__ import annotations

import asyncio
import copy
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Literal, cast

from ..agent import TaiyiAgent
from ..collaboration import ResumeRequest, TaskDispatch
from ..errors import ConfigurationError, SessionConflictError, ToolExecutionError, redact
from ..hooks import StreamHook, maybe_await
from ..models import ChatRequest, ResumableCheckpoint, SessionState, StreamEvent, ToolCall
from ..plugins import ToolExecutionContext
from ..session import EXECUTING_STATES, AgentSession, SessionStream
from ..tools import InMemoryReportOutbox, OutboxType
from ..transport import JsonObject, JsonValue
from .session_owners import SessionOwnerStore
from .subtasks import SubtaskCapabilitySnapshot, SubtaskMcpResolver
from .tasks import ProgressReporter, TaskCancelledError, TaskDetachedError, TaskTimeoutError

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
# A platform resume notification may arrive while the frozen origin stream is
# still active (D-AT-RESUME-RACE): these are the states it can still be in.
_PRE_FREEZE_ACTIVE_STATES = frozenset(
    {SessionState.CONNECTING, SessionState.STREAMING, SessionState.TOOL_CALLING}
)
_DEFERRED_RESUME_WAIT_SECONDS = 120.0
_DEFERRED_RESUME_POLL_SECONDS = 0.2

# Schedule run defaults (Phase 20.3/20.4, Electron schedule-run-policy.js).
_SCHEDULE_DEFAULT_TIMEOUT_SECONDS = 300.0
_SCHEDULE_REQUEST_MODES = frozenset({"agent", "ask", "plan", "command"})
# Opt-in fallback for dispatches without a payload flow_id (Java
# DigitalWorker.USE_SERVER_DEFAULT_FLOW): resolve /config default_flow_id.
SERVER_DEFAULT_FLOW = "SERVER_DEFAULT"
_THINK_OPEN_TAG = "<think>"
_THINK_CLOSE_TAG = "</think>"

# D3 (Java fd540d3): a task whose session drops mid-run stays RUNNING while
# reconnect recovery resumes it. Java waits without a bound; here the wait is
# capped so a worker that never reconnects still reports a failure.
_DISCONNECT_WAIT_TIMEOUT_SECONDS = 300.0
_DISCONNECT_POLL_SECONDS = 0.2

# Disconnect recovery ladder (Phase 20.6 S-12, Electron
# agent-loop-recovery-policy.js): first probe immediately, then one round per
# delay step; the last four rounds all wait 30s. Query failures do not consume
# a round; while the server loop is still executing, waiting extends at the
# max delay instead of giving up.
_SCHEDULE_RECOVERY_DELAYS: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 30.0, 30.0, 30.0)
_SCHEDULE_RECOVERY_ROUNDS = len(_SCHEDULE_RECOVERY_DELAYS) + 1
_SCHEDULE_RECOVERY_MAX_DELAY = _SCHEDULE_RECOVERY_DELAYS[-1]
_SCHEDULE_FINAL_STATUSES = frozenset({"success", "failed", "timeout", "cancelled"})


def schedule_recovery_delay_seconds(next_attempt: int) -> float:
    """Wait before round `next_attempt` (1-based); beyond the ladder use the last step."""
    index = min(max(next_attempt - 1, 0), len(_SCHEDULE_RECOVERY_DELAYS) - 1)
    return _SCHEDULE_RECOVERY_DELAYS[index]


def schedule_run_retry_delay_seconds(next_attempt: int, retry_after_seconds: float = 0.0) -> float:
    """Ladder delay vs network_freezing retry_after: take the larger, retry_after capped."""
    scheduled = schedule_recovery_delay_seconds(next_attempt)
    retry_after = max(retry_after_seconds, 0.0)
    return max(scheduled, min(retry_after, _SCHEDULE_RECOVERY_MAX_DELAY))


def check_schedule_run_record(
    records: list[JsonValue], run_record_id: str
) -> Literal["final", "superseded", "active"]:
    """Run-record state before a recovery round (Electron checkScheduleRunRecord).

    Missing record: superseded when other records exist, final when the list
    is empty. A newer triggered_at on another record supersedes this run.
    """
    mine: Mapping[str, JsonValue] | None = None
    for item in records:
        if isinstance(item, Mapping) and item.get("id") == run_record_id:
            mine = item
            break
    if mine is None:
        return "superseded" if records else "final"
    if mine.get("status") in _SCHEDULE_FINAL_STATUSES:
        return "final"
    my_triggered = _parse_iso(mine.get("triggered_at"))
    if my_triggered is not None:
        for item in records:
            if not isinstance(item, Mapping) or item.get("id") == run_record_id:
                continue
            other = _parse_iso(item.get("triggered_at"))
            if other is not None and other > my_triggered:
                return "superseded"
    return "active"


def _parse_iso(value: JsonValue) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    from datetime import datetime

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _schedule_records_list(response: JsonValue) -> list[JsonValue]:
    """Runs endpoint may return a bare list or a paginated {data: [...]} body."""
    if isinstance(response, list):
        return response
    if isinstance(response, Mapping):
        data = response.get("data")
        if isinstance(data, list):
            return data
    return []


def pick_schedule_checkpoint(
    checkpoints: list[ResumableCheckpoint], session_id: str, run_id: str
) -> ResumableCheckpoint | None:
    """Only network checkpoints that need no user resume are schedule-resumable
    (Electron pickScheduleRunCheckpoint)."""
    for checkpoint in checkpoints:
        if (
            checkpoint.session_id == session_id
            and checkpoint.run_id == run_id
            and checkpoint.pause_reason == "network"
            and checkpoint.requires_user_resume is False
        ):
            return checkpoint
    return None


def _strip_think(text: str) -> str:
    """Keep only the non-think segments (Java stripThinking, Phase 25.8).

    Every closed think block is removed; an unclosed block (interrupted run)
    drops everything after the tag, since the remainder is reasoning.
    """
    visible: list[str] = []
    cursor = 0
    while cursor < len(text):
        open_index = text.find(_THINK_OPEN_TAG, cursor)
        segment = text[cursor:] if open_index < 0 else text[cursor:open_index]
        if segment.strip():
            visible.append(segment.strip())
        if open_index < 0:
            break
        close_index = text.find(_THINK_CLOSE_TAG, open_index + len(_THINK_OPEN_TAG))
        if close_index < 0:
            break
        cursor = close_index + len(_THINK_CLOSE_TAG)
    return "\n\n".join(visible)


def _apply_run_options(request: ChatRequest, options: Mapping[str, object]) -> None:
    """Copy dispatch run options onto the chat request; absent keys keep defaults."""
    reasoning = options.get("reasoning")
    if isinstance(reasoning, bool):
        request.reasoning_enabled = reasoning
    effort = options.get("thinking_effort")
    if isinstance(effort, str) and effort.strip() in {"low", "medium", "high"}:
        request.thinking_effort = cast(Literal["low", "medium", "high"], effort.strip())
    # A custom model may need the user's desktop tunnel; a background Worker has no client network.
    model = str(options.get("model") or "").strip()
    if model and not model.startswith("custom:"):
        request.model_key = model
    internet_search = options.get("internet_search")
    if isinstance(internet_search, bool):
        request.internet_search = internet_search
    for key in ("knowledge_scopes", "knowledge_docs"):
        values = options.get(key)
        if isinstance(values, list) and values and all(isinstance(item, str) for item in values):
            setattr(request, key, list(values))


def _schedule_summary(text: str) -> str:
    """Last AI message, think-stripped, truncated to 100 chars (S-11)."""
    raw = _strip_think(text)
    return raw[:100] + "..." if len(raw) > 100 else raw


def _schedule_budget_seconds(task: TaskDispatch) -> float:
    """timeout_seconds from the dispatch payload (backend defaults to 300)."""
    value = task.payload.get("timeout_seconds")
    if isinstance(value, bool):
        return _SCHEDULE_DEFAULT_TIMEOUT_SECONDS
    if isinstance(value, int | float) and value > 0:
        return float(value)
    return _SCHEDULE_DEFAULT_TIMEOUT_SECONDS


class _TextSegments:
    """Full text plus the last AI message, split by split_assistant_message
    (Phase 20.5, Electron subtask-stream-handler commitSegment semantics).

    A segment only becomes the 'last message' when it has visible non-think
    text; a pure-thinking tail keeps the previous visible segment.
    """

    def __init__(self) -> None:
        self.chunks: list[str] = []
        self._segment: list[str] = []
        self._last_visible = ""

    def add(self, chunk: str) -> None:
        self.chunks.append(chunk)
        self._segment.append(chunk)

    def split(self) -> None:
        self._commit()
        self._segment = []

    def _commit(self) -> None:
        text = "".join(self._segment)
        if _strip_think(text):
            self._last_visible = text

    @property
    def full_text(self) -> str:
        return "".join(self.chunks)

    @property
    def last_text(self) -> str:
        self._commit()
        return self._last_visible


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
    adopted_segments: _TextSegments = field(default_factory=_TextSegments)
    adopted_error: str | None = None
    adopted_watch: asyncio.Task[None] | None = None
    # One parked resume waiter per execution; redeliveries while parked are absorbed.
    deferred_resume: asyncio.Task[None] | None = None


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

    @property
    def valid(self) -> bool:
        return self._valid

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
        default_flow_id: str = "",
        bound_flow_id: str = "",
        session_principal_id: Callable[[], str | None] | None = None,
        same_owner_probe: Callable[[TaskDispatch], Awaitable[bool | None] | bool | None]
        | None = None,
        session_owner: Callable[[TaskDispatch], str] | None = None,
        session_owner_store: SessionOwnerStore | None = None,
    ) -> None:
        self._agent_factory = agent_factory
        # Sessions of one source user share a workspace (D10); None keeps one
        # directory per session.
        self._session_owner = session_owner
        self._session_owner_store = session_owner_store
        # PN-C: a todo whose payload flow_id differs from the worker's binding
        # is refused instead of silently switching flows. An unset binding (or
        # SERVER_DEFAULT before /config resolves) disables the check.
        self._bound_flow_id = bound_flow_id.strip()
        # Caller-identity attribution (PN-B / Q29=A): resolved per request.
        self._session_principal_id = session_principal_id
        self._same_owner_probe = same_owner_probe
        # Fallback for dispatches whose payload carries no flow_id (Java
        # AgentSessionTaskHandler.defaultFlowId): an explicit flow id, the
        # SERVER_DEFAULT sentinel, or empty = fail fast. An explicit payload
        # flow_id always wins; it is never rewritten.
        self._default_flow_id = default_flow_id.strip()
        self._default_flow_agent: TaiyiAgent | None = None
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
            if self._session_owner_store is not None:
                self._session_owner_store.restore(agent, flow_id)
            self._agents[flow_id] = agent
        return agent

    async def _with_flow_id(self, task: TaskDispatch) -> TaskDispatch:
        """Fill a missing payload flow_id from the configured default.

        Unset fails fast (Java default); an explicit flow id is used as-is;
        SERVER_DEFAULT resolves the platform default flow (/config
        default_flow_id), which also becomes the todo cross-flow binding. The
        resolved value is written back so session keys, checkpoints and
        platform reports carry the same flow identity."""
        if task.flow_id.strip():
            return task
        if not self._default_flow_id:
            raise ConfigurationError(
                "Agent session task requires flow_id (payload flow_id is missing "
                "and no default flow is configured)"
            )
        flow_id = await self._resolve_default_flow_id()
        log.info("Task %s has no payload flow_id; falling back to default flow", task.task_id)
        return replace(task, flow_id=flow_id)

    async def _resolve_default_flow_id(self) -> str:
        flow_id = self._default_flow_id
        if flow_id != SERVER_DEFAULT_FLOW:
            return flow_id
        if self._default_flow_agent is None:
            # The factory receives None: the agent resolves /config
            # default_flow_id lazily, like an agent built without a flow.
            self._default_flow_agent = self._agent_factory(cast("str", None))
        return (await self._default_flow_agent.resolve_flow_id()).strip()

    async def _bound_flow_id_or_none(self) -> str:
        """The todo cross-flow binding, or empty when it is unknown.

        Unset disables the check. SERVER_DEFAULT is bound to the platform
        default flow once it resolves; unlike the dispatch fallback an
        unresolved binding never blocks a todo that already carries a flow_id.
        """
        if self._bound_flow_id != SERVER_DEFAULT_FLOW:
            return self._bound_flow_id
        try:
            return await self._resolve_default_flow_id()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("Flow binding unavailable; todo cross-flow check skipped", exc_info=True)
            return ""

    async def execute(self, task: TaskDispatch, progress: ProgressReporter) -> JsonValue:
        if task.task_kind == "todo" and task.flow_id.strip():
            # PN-C: refuse a cross-flow todo before any agent/session is created.
            bound = await self._bound_flow_id_or_none()
            if bound and bound != task.flow_id.strip():
                raise ConfigurationError(
                    f"Todo task flow_id {task.flow_id} does not match the worker's bound "
                    f"flow {bound}; cross-flow todo execution is not supported"
                )
        task = await self._with_flow_id(task)
        if not task.flow_id.strip() or not task.input_value.strip():
            raise ConfigurationError("Agent session task requires flow_id and input_value")
        if task.task_type == "schedule":
            return await self._run_schedule(task)
        if task.task_kind == "todo" and task.child_session_id.strip():
            # The platform-issued child session identifies the run's owner side.
            task = replace(task, session_id=task.child_session_id)
        agent = self.agent_for(task.flow_id)
        self._bind_session_owner(agent, task, task.session_id)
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

    def _bind_session_owner(self, agent: TaiyiAgent, task: TaskDispatch, session_id: str) -> None:
        if self._session_owner is not None:
            owner = self._session_owner(task)
            agent.bind_session_owner(task.flow_id, session_id, owner)
            if self._session_owner_store is not None:
                self._session_owner_store.bind(task.flow_id, session_id, owner)

    async def _run_schedule(self, task: TaskDispatch) -> JsonValue:
        """Schedule dispatch execution (Phase 20.3/20.4/20.5, Java S-8~S-11).

        request_mode routes the run: command executes the prompt through the
        same shell tool chain (permission -> before -> plugin -> after, user
        decision command_mode A / Java D3); ask/plan/agent start a chat with
        the persisted metadata.reasoning/model applied. A client-side budget
        (timeout_seconds) interrupts local execution and reports timeout.
        """
        mode = task.request_mode or "agent"
        if mode not in _SCHEDULE_REQUEST_MODES:
            raise ConfigurationError(f"Unsupported schedule request_mode: {mode}")
        if mode == "command":
            return await self._run_schedule_command(task)
        return await self._run_schedule_prompt(task, cast(Literal["ask", "plan", "agent"], mode))

    async def _run_schedule_command(self, task: TaskDispatch) -> JsonValue:
        """command mode: execute the prompt via the agent's shell tool chain.

        The call goes through ToolDispatcher so permission rules, the AUTO
        dangerous-command guard, before/takeover/after hooks and the shell
        whitelist all apply — no separate execution channel (D3). The result
        is returned locally; it is not REST-reported as a tool result because
        no platform tool call exists for a schedule command.
        """
        agent = self.agent_for(task.flow_id)
        command = task.input_value.strip()
        budget = _schedule_budget_seconds(task)
        working_directory = task.payload.get("working_directory")
        arguments: JsonObject = {"command": command, "timeout": budget}
        if isinstance(working_directory, str) and working_directory.strip():
            arguments["workingDirectory"] = working_directory
        context = ToolExecutionContext(
            session_id=task.session_id or f"schedule:{task.run_record_id}",
            run_id=task.run_record_id or None,
            task_id=task.task_id or None,
            request_mode="agent",
            flow_id=task.flow_id,
            workspace=agent.workspace,
        )
        call = ToolCall(
            id=task.run_record_id or task.task_id,
            name="shell_exec",
            arguments=arguments,
        )
        started = time.monotonic()
        result = await agent.tools.dispatch(
            context,
            call,
            tool_hooks=list(agent._tool_hooks),
            permission_hooks=list(agent._permission_hooks),
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        if not result.success:
            if result.result is not None and isinstance(result.result, dict):
                if result.result.get("timedOut") is True:
                    raise TaskTimeoutError(f"任务执行超时（{int(budget)} 秒）")
            raise ToolExecutionError(result.error or "command 执行失败")
        payload: JsonObject = {"output": result.result, "exit_code": 0, "duration_ms": duration_ms}
        return payload

    async def _run_schedule_prompt(
        self, task: TaskDispatch, mode: Literal["ask", "plan", "agent"]
    ) -> JsonValue:
        agent = self.agent_for(task.flow_id)
        if task.session_id:
            key = f"{task.flow_id}\0{task.session_id}"
            execution = self._sessions.get(key)
            if execution is None:
                execution = _new_execution(agent, task.session_id)
                self._sessions[key] = execution
            new_session = False
        else:
            execution = _new_execution(agent)
            new_session = True
        self._bind_session_owner(agent, task, execution.session.session_id)
        budget = _schedule_budget_seconds(task)
        started = time.monotonic()
        async with execution.lock:
            try:
                async with asyncio.timeout(budget):
                    result = await self._run(
                        execution, task, request_type=mode, wait_for_recovery=False
                    )
            except TimeoutError:
                # S-10: interrupt local execution only; the platform task
                # terminal status is decided by the timeout report, never by
                # a server-side cancel of a possibly-frozen loop.
                await execution.session.interrupt()
                elapsed = int((time.monotonic() - started) * 1000)
                raise TaskTimeoutError(f"任务执行超时（{int(budget)} 秒）", elapsed) from None
            except ToolExecutionError:
                # S-12: a mid-stream disconnect leaves the session
                # DISCONNECTED with the server loop frozen; run the ladder
                # recovery inside the remaining budget instead of failing.
                if execution.session.state is not SessionState.DISCONNECTED:
                    raise
                remaining = budget - (time.monotonic() - started)
                result = await self._recover_schedule_run(execution, task, remaining)
        duration_ms = int((time.monotonic() - started) * 1000)
        if isinstance(result, dict):
            result["duration_ms"] = duration_ms
            summary = _schedule_summary(str(result.pop("last_text", "") or result.get("text", "")))
            result["summary"] = summary
        if new_session:
            await self._title_schedule_session(agent, task, execution)
        return result

    async def _recover_schedule_run(
        self, execution: _SessionExecution, task: TaskDispatch, remaining: float
    ) -> JsonValue:
        """S-12 ladder recovery (Electron _recoverScheduleRun, 10 rounds).

        Semantics kept from Electron:
        - run-record pre-check once: final -> stop silently (late reports are
          ignored by the platform); superseded / task unavailable -> report
          cancelled; a failed pre-check does not consume a round.
        - each round queries the session executing flag first; executing is
          False -> give up with failed (never cancel the server loop);
          an unavailable status consumes a round only after the ladder.
        - checkpoint discovery failures back off on their own counter and
          never consume recovery rounds.
        - no checkpoint while the server loop still executes -> extend at the
          max delay instead of giving up.
        - give-up never issues a server-side cancel of an unknown-state loop.
        The remaining client budget bounds every wait; exhaustion reports
        timeout.
        """
        session = execution.session
        agent = self.agent_for(task.flow_id)
        deadline = time.monotonic() + max(remaining, 0.0)
        attempt = 0
        discovery_failures = 0
        extended = False
        checked = False
        delay = 0.0
        while True:
            if delay > 0:
                wait = min(delay, max(deadline - time.monotonic(), 0.0))
                delay = 0.0
                if wait > 0:
                    await asyncio.sleep(wait)
            if time.monotonic() >= deadline:
                await session.interrupt()
                raise TaskTimeoutError(f"任务执行超时（{int(_schedule_budget_seconds(task))} 秒）")
            if not checked:
                try:
                    state = await self._check_schedule_recoverable(agent, task)
                    checked = True
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.warning(
                        "Schedule recovery pre-check failed for %s; retrying later",
                        task.run_record_id,
                        exc_info=True,
                    )
                    state = "active"
                if state == "final":
                    # The run already settled on the platform; a late report
                    # would be ignored. Surface a terminal local outcome
                    # without reporting (executor keeps SUCCESS semantics via
                    # a detached-style unwind is not available here, so raise
                    # TaskDetachedError to leave the platform record alone).
                    raise TaskDetachedError
                if state == "superseded":
                    raise TaskCancelledError
                if state == "unavailable":
                    raise TaskCancelledError
            # Each round: is the server loop still executing?
            executing = await self._schedule_session_executing(agent, task)
            if executing is False:
                raise ToolExecutionError("连接中断，自动恢复未成功")
            if executing is None:
                if not extended and attempt + 1 < _SCHEDULE_RECOVERY_ROUNDS:
                    attempt += 1
                    delay = schedule_run_retry_delay_seconds(attempt)
                    continue
                raise ToolExecutionError("连接中断，自动恢复未成功")
            checkpoint: ResumableCheckpoint | None = None
            try:
                checkpoints = await agent.execution.list_resumable(task.flow_id, session.session_id)
                checkpoint = pick_schedule_checkpoint(
                    checkpoints, session.session_id, task.run_record_id
                )
                discovery_failures = 0
            except asyncio.CancelledError:
                raise
            except Exception:
                discovery_failures += 1
                log.warning(
                    "Schedule checkpoint discovery failed (%d consecutive) for %s",
                    discovery_failures,
                    task.run_record_id,
                    exc_info=True,
                )
                delay = schedule_recovery_delay_seconds(discovery_failures)
                continue
            if checkpoint is not None:
                try:
                    async with asyncio.timeout(max(deadline - time.monotonic(), 0.0)):
                        return await self._drain_schedule_resume(execution, task, checkpoint)
                except TimeoutError:
                    await session.interrupt()
                    raise TaskTimeoutError(
                        f"任务执行超时（{int(_schedule_budget_seconds(task))} 秒）"
                    ) from None
                except ToolExecutionError:
                    if session.state is not SessionState.DISCONNECTED:
                        raise
                    # Interrupted again mid-resume: ladder on, then extend
                    # while the server loop keeps executing.
                    if not extended:
                        attempt += 1
                        if attempt >= _SCHEDULE_RECOVERY_ROUNDS:
                            extended = True
                    delay = (
                        _SCHEDULE_RECOVERY_MAX_DELAY
                        if extended
                        else schedule_run_retry_delay_seconds(attempt)
                    )
                    continue
            if not extended and attempt + 1 < _SCHEDULE_RECOVERY_ROUNDS:
                attempt += 1
                delay = schedule_run_retry_delay_seconds(attempt)
                continue
            extended = True
            delay = _SCHEDULE_RECOVERY_MAX_DELAY

    async def _check_schedule_recoverable(
        self, agent: TaiyiAgent, task: TaskDispatch
    ) -> Literal["final", "superseded", "active", "unavailable"]:
        records = _schedule_records_list(await agent.schedules.runs(task.schedule_id, limit=20))
        state = check_schedule_run_record(records, task.run_record_id)
        if state != "active":
            return state
        saved = await agent.schedules.get(task.schedule_id)
        if isinstance(saved, Mapping):
            if saved.get("disabled") is True:
                return "unavailable"
            end_at = _parse_iso(saved.get("effective_end_at"))
            if end_at is not None and end_at <= time.time():
                return "unavailable"
        return "active"

    async def _schedule_session_executing(
        self, agent: TaiyiAgent, task: TaskDispatch
    ) -> bool | None:
        """True/False from the session snapshot; None when unavailable."""
        if not task.flow_id.strip() or not task.session_id.strip():
            return None
        try:
            snapshot = await agent.session_api.get(task.flow_id, task.session_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning(
                "Schedule session status unavailable for %s", task.session_id, exc_info=True
            )
            return None
        if isinstance(snapshot, Mapping):
            executing = snapshot.get("executing")
            if isinstance(executing, bool):
                return executing
        return None

    async def _drain_schedule_resume(
        self,
        execution: _SessionExecution,
        task: TaskDispatch,
        checkpoint: ResumableCheckpoint,
    ) -> JsonValue:
        """Resume from a network checkpoint and drain to the terminal state.

        Resume never re-sends the original prompt (Electron
        buildScheduleRunStreamParams: resuming -> prompt ''). A mid-stream
        disconnect surfaces as ToolExecutionError with the session left
        DISCONNECTED so the ladder can retry.
        """
        session = execution.session
        segments = _TextSegments()
        stream = await session.resume(checkpoint)
        try:
            async for event in stream:
                if event.is_split_assistant_message:
                    segments.split()
                if event.message_text is not None:
                    segments.add(event.message_text)
                if event.is_error:
                    raise ToolExecutionError(
                        f"Agent session failed: {event.error_message or 'unknown error'}"
                    )
            if session.state is SessionState.DISCONNECTED:
                raise ToolExecutionError("Schedule resume stream disconnected")
            if session.state in {SessionState.CANCELLED, SessionState.INTERRUPTED}:
                raise TaskCancelledError
            if session.state is not SessionState.DONE:
                raise ToolExecutionError(f"Agent session ended in state {session.state.value}")
            return {
                "session_id": session.session_id,
                "run_id": session.run_context.run_id,
                "text": _strip_think(segments.full_text),
                "last_text": segments.last_text,
            }
        finally:
            await stream.aclose()

    async def _title_schedule_session(
        self, agent: TaiyiAgent, task: TaskDispatch, execution: _SessionExecution
    ) -> None:
        """S-13: name a freshly created session after the schedule title."""
        name = task.payload.get("name")
        session_id = execution.session.session_id
        if not isinstance(name, str) or not name.strip() or not session_id:
            return
        try:
            await agent.session_api.rename(task.flow_id, session_id, f"定时任务标题：{name}")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Failed to title schedule session %s", session_id, exc_info=True)

    async def _connect_platform_mcp(self, agent: TaiyiAgent, flow_id: str) -> None:
        connector = getattr(agent, "platform_mcp", None)
        if connector is None:
            return
        try:
            agent.client_tool_groups = await connector.connect(flow_id, agent.plugins)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Platform MCP assembly skipped: %s", redact(exc))

    async def _run(
        self,
        execution: _SessionExecution,
        task: TaskDispatch,
        *,
        request_type: Literal["ask", "plan", "agent"] | None = None,
        wait_for_recovery: bool = True,
    ) -> JsonValue:
        session = execution.session
        control = _SessionControl(session)
        if self._on_control is not None:
            await maybe_await(self._on_control(task, control, True))
        segments = _TextSegments()
        stream: SessionStream | None = None
        waiting_notified = False
        agent = self.agent_for(task.flow_id)
        delivery = getattr(agent, "file_delivery", None) if task.task_kind == "todo" else None
        delivery_started = False
        try:
            # Registration replays a pending cancel; re-check before opening the stream
            # so a cancel that arrived during preparation is never lost.
            if control.cancel_requested:
                raise TaskCancelledError
            await self._connect_platform_mcp(agent, task.flow_id)
            request = await self._chat_request(task, request_type=request_type)
            stream = session.chat(request)
            while True:
                if delivery is not None and not delivery_started and session.session_id:
                    delivery_started = True
                    workspace = agent.workspace_for(task.flow_id, session.session_id)
                    delivery.begin(session.session_id, task.flow_id, workspace)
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
                        if event.is_split_assistant_message:
                            segments.split()
                        if event.message_text is not None:
                            segments.add(event.message_text)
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
                if (
                    session.state is SessionState.DISCONNECTED
                    and wait_for_recovery
                    and not control.cancel_requested
                ):
                    # D3 (Java fd540d3): a dropped connection is not a task
                    # failure. Keep the task RUNNING until a reconnect recovery
                    # round resumes the session, then judge the terminal state.
                    marker = len(execution.adopted_segments.chunks)
                    owner = await self._await_disconnect_recovery(execution, control)
                    if owner is not None:
                        # The recovery resume consumes the new queue itself.
                        await asyncio.wait({owner})
                        for text in execution.adopted_segments.chunks[marker:]:
                            segments.add(text)
                        stream = None
                    continue
                if session.state in {SessionState.CANCELLED, SessionState.INTERRUPTED}:
                    raise TaskCancelledError
                if session.state is not SessionState.DONE:
                    detail = (
                        execution.adopted_error if session.state is SessionState.ERROR else None
                    )
                    raise ToolExecutionError(
                        f"Agent session ended in state {session.state.value}"
                        + (f": {detail}" if detail else "")
                    )
                # A todo result is the final AI message; earlier rounds only narrate tool calls.
                text = _strip_think(segments.full_text)
                if task.task_kind == "todo":
                    text = _strip_think(segments.last_text) or text
                result: JsonValue = {
                    "session_id": session.session_id,
                    "run_id": session.run_context.run_id,
                    "text": text,
                }
                if task.task_type == "schedule":
                    result["last_text"] = segments.last_text
                if delivery is not None and delivery_started:
                    files = await delivery.flush(session.session_id)
                    delivery_started = False
                    if files:
                        result["files"] = files
                return result
        finally:
            if delivery is not None and delivery_started:
                delivery.discard(session.session_id)
            control.invalidate()
            if stream is not None and not control.detached:
                # A detached run keeps its server-side state untouched;
                # interrupt() already released local resources.
                await stream.aclose()
            if self._on_control is not None:
                await maybe_await(self._on_control(task, control, False))

    async def _await_disconnect_recovery(
        self,
        execution: _SessionExecution,
        control: _SessionControl,
    ) -> asyncio.Task[None] | None:
        """Wait for the session to leave DISCONNECTED (D3).

        Returns the recovery consumer that now owns the session queue, or None
        when the existing stream can simply be iterated again. Raises once the
        bounded wait runs out or the control is detached/invalidated.
        """
        session = execution.session
        resume_before = execution.resume_task
        deadline = time.monotonic() + _DISCONNECT_WAIT_TIMEOUT_SECONDS
        while session.state is SessionState.DISCONNECTED:
            if control.detached:
                raise TaskDetachedError
            if control.cancel_requested:
                return None
            if not control.valid or time.monotonic() >= deadline:
                raise ToolExecutionError(
                    "Agent session disconnected; automatic recovery did not complete"
                )
            await asyncio.sleep(_DISCONNECT_POLL_SECONDS)
        # A recovery that is mid-flight may not have published its consumer
        # yet; give it one poll before reusing the existing stream.
        await asyncio.sleep(_DISCONNECT_POLL_SECONDS)
        owner = execution.resume_task
        # A consumer created since this disconnect owns the resumed queue even
        # when it has already finished (a short resumed run).
        if owner is not None and owner is not resume_before:
            return owner
        return None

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
                self._bind_session_owner(agent, task, task.session_id)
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
                    text = _strip_think(execution.adopted_segments.full_text)
                    if task.task_kind == "todo":
                        text = _strip_think(execution.adopted_segments.last_text) or text
                    result: JsonObject = {
                        "session_id": session.session_id,
                        "run_id": session.run_context.run_id,
                        "text": text,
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

    async def _chat_request(
        self,
        task: TaskDispatch,
        *,
        request_type: Literal["ask", "plan", "agent"] | None = None,
    ) -> ChatRequest:
        if task.task_kind == "todo":
            return await self._todo_chat_request(task)
        if task.task_type == "schedule":
            # S-8: consume the persisted run policy from the dispatch metadata;
            # what the desktop UI selects at trigger time is irrelevant.
            metadata = task.payload.get("metadata")
            metadata = metadata if isinstance(metadata, Mapping) else {}
            request = ChatRequest(input_value=task.input_value)
            if request_type is not None:
                request.request_type = request_type
            if metadata.get("reasoning") is True:
                request.reasoning_enabled = True
            model = metadata.get("model")
            if isinstance(model, str) and model.strip():
                request.model_key = model
            return request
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

    async def _todo_chat_request(self, task: TaskDispatch) -> ChatRequest:
        """Todo dispatch (PN-C): prompt, request_mode, attachments and caller identity.

        A missing request_mode keeps the agent-level defaults; an invalid one
        fails fast before any stream. The dispatching principal is forwarded as
        actor_principal_id only for the agent source form and only after a
        read-only same-owner probe; the user form carries a raw userid and is
        never forwarded. A failed or inconclusive probe never blocks the task.
        """
        request = ChatRequest(input_value=task.input_value)
        if task.files:
            request.input_files = list(task.files)
        mode = task.request_mode.strip()
        if mode:
            if mode not in {"ask", "plan", "agent"}:
                raise ConfigurationError(f"Todo task requires a valid request_mode, got: {mode}")
            request.request_type = cast(Literal["ask", "plan", "agent"], mode)
        if task.child_run_id.strip():
            request.run_id = task.child_run_id
        _apply_run_options(request, task.run_options)
        actor = task.source_principal_id.strip()
        own = self._session_principal_id() if self._session_principal_id is not None else None
        if task.source_principal_type == "agent" and actor and actor != (own or ""):
            same_owner: bool | None = None
            try:
                if self._same_owner_probe is not None:
                    same_owner = await maybe_await(self._same_owner_probe(task))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug(
                    "Same-owner probe failed for todo %s; actor_principal_id not forwarded",
                    task.task_id,
                    exc_info=True,
                )
            if same_owner is True:
                request.actor_principal_id = actor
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
                # D-AT-RESUME-RACE (Java 17b8921 parity): the resume notification can
                # arrive before the frozen origin stream closes. Acking already_running
                # here consumes it; once the origin stream settles SUSPENDED no further
                # notification comes and the task strands. Park the resume instead.
                if (
                    existing.session.state in _PRE_FREEZE_ACTIVE_STATES
                    and existing.session.run_context.has_outstanding_suspensions
                ):
                    self._defer_resume_until_settled(existing, request, ack)
                    return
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

    def _defer_resume_until_settled(
        self,
        execution: _SessionExecution,
        request: ResumeRequest,
        ack: Callable[[str], Awaitable[None]],
    ) -> None:
        parked = execution.deferred_resume
        if parked is not None and not parked.done():
            # Already parked: no second driver and no early ack. The platform
            # re-delivers until the parked attempt settles the notification.
            return
        execution.deferred_resume = asyncio.create_task(
            self._deferred_resume_waiter(execution, request, ack)
        )

    async def _deferred_resume_waiter(
        self,
        execution: _SessionExecution,
        request: ResumeRequest,
        ack: Callable[[str], Awaitable[None]],
    ) -> None:
        """Re-enter resume_agent_loop once the origin stream settles; a run that
        ends without needing the checkpoint settles the notification as stale.

        The wait is bounded: on expiry nothing is acked, so the platform re-delivers.
        """
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _DEFERRED_RESUME_WAIT_SECONDS
            while (remaining := deadline - loop.time()) > 0:
                state = execution.session.state
                if state is SessionState.SUSPENDED or state in _ADOPTABLE_STATES:
                    await self.resume_agent_loop(request, ack)
                    return
                if state in {SessionState.DONE, SessionState.CANCELLED, SessionState.INTERRUPTED}:
                    await ack("ignored_stale")
                    return
                await asyncio.sleep(min(_DEFERRED_RESUME_POLL_SECONDS, remaining))
            log.warning(
                "Deferred resume for checkpoint %s timed out; leaving the notification "
                "unacknowledged for platform redelivery",
                request.checkpoint_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning(
                "Deferred resume for checkpoint %s failed; leaving the notification "
                "unacknowledged for platform redelivery",
                request.checkpoint_id,
                exc_info=True,
            )
        finally:
            execution.deferred_resume = None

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
                    if event.is_split_assistant_message:
                        execution.adopted_segments.split()
                    if event.message_text is not None:
                        execution.adopted_segments.add(event.message_text)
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
        if self._default_flow_agent is not None:
            agents.append(self._default_flow_agent)
        self._default_flow_agent = None
        executions = list(self._sessions.values())
        self._agents.clear()
        self._sessions.clear()
        self._resume_gates.clear()
        tasks = [
            pending
            for execution in executions
            for pending in (
                execution.resume_task,
                execution.adopted_watch,
                execution.deferred_resume,
            )
            if pending is not None and not pending.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for agent in agents:
            await agent.aclose()
