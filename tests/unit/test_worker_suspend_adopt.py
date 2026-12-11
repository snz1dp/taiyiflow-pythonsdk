"""Phase 17.7: worker-side SUSPEND freeze waiting, local-only shutdown detach
and restart re-adoption of waiting tasks (Java TS-D / TS-7c parity)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from taiyiagent import (
    ChatRequest,
    ResumableCheckpoint,
    ResumeRequest,
    SessionState,
    StreamEvent,
    TaiyiAgent,
    WaitingToolCall,
)
from taiyiagent.collaboration.models import TaskDispatch
from taiyiagent.worker import (
    DigitalWorker,
    TaskDetachedError,
    TaskExecutionState,
    TaskExecutor,
    WorkerAuth,
    WorkerIdentity,
    session_tasks,
)
from taiyiagent.worker.session_tasks import (
    AgentSessionTaskHandler,
    _new_execution,
    _SessionControl,
)

BASE = "https://example.test"
WAITING_PATH = f"{BASE}/api/v1/run/tool-calls/waiting"
RESUMABLE_PATH = f"{BASE}/api/v1/run/checkpoints/resumable"
KEY = "flow-1\0session-1"


def event(name: str, **data: object) -> StreamEvent:
    return StreamEvent(event=name, data=data)


def make_agent(tmp_path: Path, **kwargs: object) -> TaiyiAgent:
    options: dict[str, object] = {
        "base_url": BASE,
        "flow_id": "flow-1",
        "api_key": "secret",
        "stream_protocol": "sse",
        "identity_path": tmp_path / "client-id",
        "enable_builtin_tools": False,
        "permission_policy": "auto",
        "recovery_min_backoff": 0,
        "recovery_max_backoff": 0,
        "recovery_max_attempts": 1,
    }
    options.update(kwargs)
    return TaiyiAgent(**options)  # type: ignore[arg-type]


def patch_stream(
    monkeypatch: pytest.MonkeyPatch,
    agent: TaiyiAgent,
    factory: Callable[[ChatRequest], AsyncIterator[StreamEvent]],
) -> None:
    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return factory(request)

    monkeypatch.setattr(agent, "_open_stream", open_stream)


class ScriptedSession:
    """Session stub with a settable state, mirroring FakeSession in
    test_cancel_contract: the handler creates its own session via
    agent.session(), so the stub is returned from there."""

    def __init__(
        self,
        stream: AsyncIterator[StreamEvent],
        resume_stream: AsyncIterator[StreamEvent] | None = None,
    ) -> None:
        self.session_id = "session-1"
        self.state = SessionState.IDLE
        self.run_context = SimpleNamespace(
            run_id="run-1", waiting_call_ids=[], uncertain_call_ids=[]
        )
        self._stream = stream
        self._resume_stream = resume_stream
        self.cancel_calls = 0
        self.interrupt_calls = 0
        self.resume_calls = 0

    def chat(self, request: object) -> ScriptedSession:
        self.state = SessionState.STREAMING
        return self

    def __aiter__(self) -> AsyncIterator[StreamEvent]:
        return self._stream

    async def aclose(self) -> None:
        pass

    async def cancel(self) -> None:
        self.cancel_calls += 1
        self.state = SessionState.CANCELLED

    async def interrupt(self) -> None:
        self.interrupt_calls += 1

    async def resume(self, checkpoint: object = None) -> ScriptedSession:
        self.resume_calls += 1
        self.state = SessionState.RESUMING
        if self._resume_stream is not None:
            self._stream = self._resume_stream
        return self


def scripted_agent(session: ScriptedSession) -> SimpleNamespace:
    return SimpleNamespace(session=lambda session_id=None, **hooks: session)


def task(task_id: str = "task-1", *, kind: str = "remote_task") -> TaskDispatch:
    return TaskDispatch(
        task_id=task_id,
        task_kind=kind,
        task_type="task",
        version=1,
        flow_id="flow-1",
        input_value="hello",
        session_id="session-1",
        child_session_id="",
        child_run_id="",
        source_session_id="",
        source_run_id="",
        source_message_id="",
        schedule_id="",
        run_record_id="",
        request_mode="agent",
        instance_id="",
        payload={},
    )


def checkpoint(**overrides: object) -> ResumableCheckpoint:
    values: dict[str, object] = {
        "id": "checkpoint-1",
        "flow_id": "flow-1",
        "session_id": "session-1",
        "run_id": "run-1",
        "status": "ready",
        "version": 3,
    }
    values.update(overrides)
    return ResumableCheckpoint(**values)  # type: ignore[arg-type]


def resume_request() -> ResumeRequest:
    return ResumeRequest(
        notification_id="checkpoint-1:3",
        checkpoint_id="checkpoint-1",
        checkpoint_version=3,
        session_id="session-1",
        run_id="run-1",
        flow_id="flow-1",
        resume_stage="tool_results",
        reason="tool_results_ready",
        expires_at=None,
        payload={},
    )


async def wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(2):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.005)


class RecordingReporter:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def running(self, task: TaskDispatch, progress: object = None) -> None:
        self.calls.append("running")

    async def success(self, task: TaskDispatch, result: object) -> None:
        self.calls.append("success")

    async def failure(self, task: TaskDispatch, error: str) -> None:
        self.calls.append("failure")

    async def cancelled(self, task: TaskDispatch, cancel_request_id: str) -> None:
        self.calls.append("cancelled")


class WaitingHook:
    def __init__(self) -> None:
        self.waiting: list[tuple[str, list[str]]] = []
        self.finished: list[tuple[str, TaskExecutionState]] = []

    async def on_task_waiting(self, task_id: str, waiting_call_ids: list[str]) -> None:
        self.waiting.append((task_id, waiting_call_ids))

    async def on_task_finish(self, task: TaskDispatch, state: TaskExecutionState) -> None:
        self.finished.append((task.task_id, state))


class SnapshotCollaboration:
    """Minimal collaboration stub exposing only the snapshot channel."""

    def __init__(self) -> None:
        self.snapshot_handler: Callable[[dict[str, object]], None] | None = None
        self.closed = False

    def on_task_dispatch(self, handler: object) -> SnapshotCollaboration:
        return self

    def on_task_cancel(self, handler: object) -> SnapshotCollaboration:
        return self

    def on_schedule_cancel(self, handler: object) -> SnapshotCollaboration:
        return self

    def on_task_snapshot(self, handler: object) -> SnapshotCollaboration:
        self.snapshot_handler = handler  # type: ignore[assignment]
        return self

    def on_connection_ready(self, handler: object) -> SnapshotCollaboration:
        self._ready = handler
        return self

    def on_kicked(self, handler: object) -> SnapshotCollaboration:
        return self

    def on_connection_lost(self, handler: object) -> SnapshotCollaboration:
        return self

    def on_connection_error(self, handler: object) -> SnapshotCollaboration:
        return self

    def on_resume_requested(self, handler: object) -> SnapshotCollaboration:
        self._resume = handler
        return self

    def on_notification(self, handler: object) -> SnapshotCollaboration:
        return self

    async def start(self) -> None:
        await self._ready({})  # type: ignore[misc]

    async def aclose(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# TS-D: SUSPENDED freeze keeps the task RUNNING and waits for external wake-up


@pytest.mark.asyncio
async def test_suspended_task_waits_without_terminal_report() -> None:
    frozen = asyncio.Event()
    release = asyncio.Event()
    session_holder: list[ScriptedSession] = []

    async def freeze_then_finish() -> AsyncIterator[StreamEvent]:
        session = session_holder[0]
        yield event("message", chunk="working", run_id="run-1")
        # Simulate the tool_suspend freeze: the session enters SUSPENDED and
        # the stream ends; the platform resume notification wakes it later.
        session.state = SessionState.SUSPENDED
        session.run_context.waiting_call_ids.append("call-1")
        frozen.set()

    async def resumed() -> AsyncIterator[StreamEvent]:
        session = session_holder[0]
        await release.wait()
        yield event("message", chunk="done", run_id="run-1")
        session.state = SessionState.DONE

    waiting: list[tuple[str, list[str]]] = []

    async def on_waiting(task_id: str, call_ids: list[str]) -> None:
        waiting.append((task_id, call_ids))

    session = ScriptedSession(freeze_then_finish(), resumed())
    session_holder.append(session)
    controls: list[_SessionControl] = []

    def on_control(dispatch: TaskDispatch, control: _SessionControl, registered: bool) -> None:
        if registered:
            controls.append(control)

    handler = AgentSessionTaskHandler(
        lambda flow: scripted_agent(session),
        on_task_waiting=on_waiting,
        on_control=on_control,
    )
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)

    runner = asyncio.create_task(executor.execute_detached(task()))
    await asyncio.wait_for(frozen.wait(), 2)
    await wait_until(lambda: bool(waiting))
    assert waiting == [("task-1", ["call-1"])]
    # The task stays RUNNING: no success/failure/cancelled report.
    assert reporter.calls == ["running"]
    assert executor.state_of(task()) is TaskExecutionState.RUNNING

    # External wake-up (platform resume notification path): the control is
    # signalled while the session is still frozen; the run loop discovers the
    # checkpoint and calls session.resume(), which leaves the frozen state.
    release.set()
    await controls[0].resume()
    await asyncio.wait_for(runner, 2)
    assert reporter.calls == ["running", "success"]
    assert session.resume_calls == 1


@pytest.mark.asyncio
async def test_waiting_observer_failure_does_not_break_execution() -> None:
    release = asyncio.Event()
    session_holder: list[ScriptedSession] = []

    async def freeze_then_finish() -> AsyncIterator[StreamEvent]:
        session = session_holder[0]
        session.state = SessionState.SUSPENDED
        await release.wait()
        session.state = SessionState.DONE
        yield event("message", chunk="ok", run_id="run-1")

    async def broken_observer(task_id: str, call_ids: list[str]) -> None:
        raise RuntimeError("observer exploded")

    session = ScriptedSession(freeze_then_finish())
    session_holder.append(session)
    handler = AgentSessionTaskHandler(
        lambda flow: scripted_agent(session), on_task_waiting=broken_observer
    )
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)

    runner = asyncio.create_task(executor.execute_detached(task()))
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.wait_for(runner, 2)
    assert reporter.calls == ["running", "success"]


# ---------------------------------------------------------------------------
# Local-only detach: shutdown never cancels or reports platform tasks


@pytest.mark.asyncio
async def test_detach_all_marks_report_unknown_without_terminal_report() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingHandler:
        async def execute(self, task: TaskDispatch, progress: object) -> object:
            started.set()
            await release.wait()
            return {"done": True}

    reporter = RecordingReporter()
    executor = TaskExecutor(BlockingHandler(), reporter)
    runner = asyncio.create_task(executor.execute_detached(task()))
    await asyncio.wait_for(started.wait(), 2)

    await executor.detach_all()
    release.set()
    # detach_all cancels the local runner; the platform task is never
    # cancelled or terminally reported.
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner, 2)
    assert executor.state_of(task()) is TaskExecutionState.REPORT_UNKNOWN
    assert reporter.calls == ["running"]


@pytest.mark.asyncio
async def test_session_control_detach_raises_detached_not_cancelled() -> None:
    frozen = asyncio.Event()
    session_holder: list[ScriptedSession] = []

    async def freeze() -> AsyncIterator[StreamEvent]:
        session = session_holder[0]
        yield event("message", chunk="working", run_id="run-1")
        session.state = SessionState.SUSPENDED
        frozen.set()

    controls: list[_SessionControl] = []

    def on_control(dispatch: TaskDispatch, control: _SessionControl, registered: bool) -> None:
        if registered:
            controls.append(control)

    session = ScriptedSession(freeze())
    session_holder.append(session)
    handler = AgentSessionTaskHandler(lambda flow: scripted_agent(session), on_control=on_control)

    async def progress(value: object) -> None:
        pass

    runner = asyncio.create_task(handler.execute(task(), progress))
    await asyncio.wait_for(frozen.wait(), 2)
    await wait_until(lambda: bool(controls))
    await controls[0].detach()
    with pytest.raises(TaskDetachedError):
        await asyncio.wait_for(runner, 2)
    # Frozen run stays frozen server-side: no cancel, no resume.
    assert session.state is SessionState.SUSPENDED
    assert session.cancel_calls == 0
    assert session.resume_calls == 0
    assert session.interrupt_calls == 1


@pytest.mark.asyncio
async def test_complete_adopted_reports_once_and_never_reexecutes() -> None:
    class NeverHandler:
        async def execute(self, task: TaskDispatch, progress: object) -> object:
            raise AssertionError("adopted tasks must never re-execute")

    reporter = RecordingReporter()
    executor = TaskExecutor(NeverHandler(), reporter)
    state = await executor.complete_adopted(task(), {"text": "finished"})
    assert state is TaskExecutionState.SUCCESS
    assert reporter.calls == ["success"]
    # Idempotent: a second terminal completion is a no-op.
    again = await executor.complete_adopted(task(), error="late failure")
    assert again is TaskExecutionState.SUCCESS
    assert reporter.calls == ["success"]


# ---------------------------------------------------------------------------
# TS-D restart reconciliation: RUNNING snapshot -> passive SUSPENDED adoption


def waiting_call(**overrides: object) -> WaitingToolCall:
    values: dict[str, object] = {
        "call_id": "call-1",
        "status": "waiting",
        "run_id": "run-1",
        "session_id": "session-1",
        "flow_id": "flow-1",
        "tool_name": "expense_approval",
    }
    values.update(overrides)
    return WaitingToolCall(**values)  # type: ignore[arg-type]


@pytest.mark.asyncio
@respx.mock
async def test_adopt_waiting_task_creates_passive_suspended_session(tmp_path: Path) -> None:
    respx.get(WAITING_PATH).mock(
        return_value=httpx.Response(200, json=[waiting_call().model_dump(mode="json")])
    )
    agent = make_agent(tmp_path)
    waiting: list[tuple[str, list[str]]] = []

    async def on_waiting(task_id: str, call_ids: list[str]) -> None:
        waiting.append((task_id, call_ids))

    handler = AgentSessionTaskHandler(lambda flow: agent, on_task_waiting=on_waiting)
    await handler.adopt_waiting_task(task())

    execution = handler._sessions[KEY]  # noqa: SLF001
    assert execution.session.state is SessionState.SUSPENDED
    assert execution.session.run_context.run_id == "run-1"
    # Stale snapshot call ids are deliberately not adopted locally.
    assert execution.session.run_context.waiting_call_ids == []
    assert waiting == [("task-1", ["call-1"])]
    assert execution.adopted_watch is not None
    await handler.aclose()
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_adopt_waiting_task_without_waiting_calls_is_noop(tmp_path: Path) -> None:
    respx.get(WAITING_PATH).mock(return_value=httpx.Response(200, json=[]))
    agent = make_agent(tmp_path)
    handler = AgentSessionTaskHandler(lambda flow: agent)
    await handler.adopt_waiting_task(task())
    assert KEY not in handler._sessions  # noqa: SLF001
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_adopt_waiting_task_probe_failure_stays_pending(tmp_path: Path) -> None:
    respx.get(WAITING_PATH).mock(return_value=httpx.Response(500, json={"detail": "boom"}))
    agent = make_agent(tmp_path)
    handler = AgentSessionTaskHandler(lambda flow: agent)
    # Best-effort: failure leaves the task untouched for the next round.
    await handler.adopt_waiting_task(task())
    assert KEY not in handler._sessions  # noqa: SLF001
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_adopted_session_resume_reports_success_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.get(WAITING_PATH).mock(
        return_value=httpx.Response(200, json=[waiting_call().model_dump(mode="json")])
    )
    respx.get(RESUMABLE_PATH).mock(
        return_value=httpx.Response(200, json=[checkpoint().model_dump(mode="json")])
    )
    agent = make_agent(tmp_path)

    async def resumed(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="final ", run_id="run-1")
        yield event("message", chunk="answer", run_id="run-1")
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, resumed)
    successes: list[tuple[TaskDispatch, dict[str, object]]] = []
    failures: list[tuple[TaskDispatch, str]] = []

    async def on_success(dispatch: TaskDispatch, result: dict[str, object]) -> None:
        successes.append((dispatch, result))

    async def on_failure(dispatch: TaskDispatch, error: str) -> None:
        failures.append((dispatch, error))

    handler = AgentSessionTaskHandler(
        lambda flow: agent,
        on_adopted_success=on_success,
        on_adopted_failure=on_failure,
    )
    await handler.adopt_waiting_task(task())
    acks: list[str] = []

    async def ack(status: str) -> None:
        acks.append(status)

    await handler.resume_agent_loop(resume_request(), ack)
    await wait_until(lambda: bool(successes))
    assert acks == ["accepted"]
    assert failures == []
    dispatch, result = successes[0]
    assert dispatch.task_id == "task-1"
    assert result["text"] == "final answer"
    assert result["run_id"] == "run-1"
    await handler.aclose()
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_adopted_session_error_reports_failure_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.get(WAITING_PATH).mock(
        return_value=httpx.Response(200, json=[waiting_call().model_dump(mode="json")])
    )
    respx.get(RESUMABLE_PATH).mock(
        return_value=httpx.Response(200, json=[checkpoint().model_dump(mode="json")])
    )
    agent = make_agent(tmp_path)

    async def resumed(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("error", error="platform exploded", run_id="run-1")

    patch_stream(monkeypatch, agent, resumed)
    successes: list[object] = []
    failures: list[tuple[TaskDispatch, str]] = []

    async def on_success(dispatch: TaskDispatch, result: dict[str, object]) -> None:
        successes.append(result)

    async def on_failure(dispatch: TaskDispatch, error: str) -> None:
        failures.append((dispatch, error))

    handler = AgentSessionTaskHandler(
        lambda flow: agent,
        on_adopted_success=on_success,
        on_adopted_failure=on_failure,
    )
    await handler.adopt_waiting_task(task())

    async def ack(status: str) -> None:
        pass

    await handler.resume_agent_loop(resume_request(), ack)
    await wait_until(lambda: bool(failures))
    assert successes == []
    assert "platform exploded" in failures[0][1]
    await handler.aclose()
    await agent.aclose()


# ---------------------------------------------------------------------------
# Worker wiring: snapshot channel triggers adoption; hook observes waiting


@pytest.mark.asyncio
@respx.mock
async def test_worker_running_snapshot_triggers_waiting_adoption(tmp_path: Path) -> None:
    respx.get(WAITING_PATH).mock(
        return_value=httpx.Response(200, json=[waiting_call().model_dump(mode="json")])
    )
    collaboration = SnapshotCollaboration()
    hook = WaitingHook()
    worker = DigitalWorker(
        base_url=BASE,
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path / "workspace",
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=SimpleNamespace(validate=lambda *args: None),
        worker_hooks=[hook],
        collaboration=collaboration,  # type: ignore[arg-type]
    )
    await worker.start()
    assert collaboration.snapshot_handler is not None
    collaboration.snapshot_handler(
        {
            "task_id": "task-1",
            "task_kind": "remote_task",
            "status": "running",
            "version": 1,
            "flow_id": "flow-1",
            "session_id": "session-1",
            "input_value": "hello",
        }
    )
    await wait_until(lambda: bool(hook.waiting))
    assert hook.waiting == [("task-1", ["call-1"])]
    assert hook.finished == []
    await worker.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_worker_non_running_snapshot_does_not_probe(tmp_path: Path) -> None:
    route = respx.get(WAITING_PATH).mock(return_value=httpx.Response(200, json=[]))
    collaboration = SnapshotCollaboration()
    hook = WaitingHook()
    worker = DigitalWorker(
        base_url=BASE,
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path / "workspace",
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=SimpleNamespace(validate=lambda *args: None),
        worker_hooks=[hook],
        collaboration=collaboration,  # type: ignore[arg-type]
    )
    await worker.start()
    assert collaboration.snapshot_handler is not None
    collaboration.snapshot_handler(
        {
            "task_id": "task-1",
            "task_kind": "remote_task",
            "status": "success",
            "version": 1,
            "flow_id": "flow-1",
            "session_id": "session-1",
        }
    )
    await asyncio.sleep(0.05)
    assert route.call_count == 0
    assert hook.waiting == []
    await worker.aclose()


# ---------------------------------------------------------------------------
# D-AT-RESUME-RACE (Java 17b8921 parity): resume notification before the frozen
# origin stream closes


class HookedSession(ScriptedSession):
    """ScriptedSession whose streams reach the stream hooks (the resume ack rides them)."""

    hooks: list[object]

    async def _notify(self, source: AsyncIterator[StreamEvent]) -> AsyncIterator[StreamEvent]:
        async for item in source:
            for hook in self.hooks:
                await hook.on_event(self.session_id, item)
            yield item

    def __aiter__(self) -> AsyncIterator[StreamEvent]:
        return self._notify(self._stream)


def attach(session: HookedSession, hooks: dict[str, object]) -> HookedSession:
    session.hooks = list(hooks.get("stream_hooks") or [])
    return session


def frozen_before_close() -> tuple[ScriptedSession, SimpleNamespace]:
    async def origin() -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="partial ", run_id="run-1")
        await asyncio.Event().wait()

    async def resumed() -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="done", run_id="run-1")
        yield event("close", run_finished=True)

    async def list_resumable(flow_id: str, session_id: str) -> list[ResumableCheckpoint]:
        return [checkpoint()]

    session = HookedSession(origin(), resumed())
    session.state = SessionState.STREAMING
    session.run_context.has_outstanding_suspensions = True
    agent = SimpleNamespace(
        session=lambda session_id=None, **hooks: attach(session, hooks),
        execution=SimpleNamespace(list_resumable=list_resumable),
    )

    async def aclose() -> None:
        return None

    agent.aclose = aclose
    return session, agent


class Ack:
    def __init__(self) -> None:
        self.results: list[str] = []

    async def __call__(self, status: str) -> None:
        self.results.append(status)


@pytest.mark.asyncio
async def test_resume_before_the_origin_stream_settles_is_driven_after_suspension() -> None:
    session, agent = frozen_before_close()
    handler = AgentSessionTaskHandler(lambda flow: agent)
    handler._sessions[KEY] = _new_execution(agent)
    ack = Ack()
    try:
        await handler.resume_agent_loop(resume_request(), ack)
        await handler.resume_agent_loop(resume_request(), ack)
        assert ack.results == [], "no early ack while the origin stream is active"
        assert session.resume_calls == 0
        parked = handler._sessions[KEY].deferred_resume
        assert parked is not None and not parked.done(), "one waiter absorbs redeliveries"

        session.state = SessionState.SUSPENDED
        await wait_until(lambda: ack.results == ["accepted"])
        assert session.resume_calls == 1
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_resume_without_observed_suspensions_still_answers_already_running() -> None:
    session, agent = frozen_before_close()
    session.run_context.has_outstanding_suspensions = False
    handler = AgentSessionTaskHandler(lambda flow: agent)
    handler._sessions[KEY] = _new_execution(agent)
    ack = Ack()
    try:
        await handler.resume_agent_loop(resume_request(), ack)
        assert ack.results == ["already_running"]
        assert handler._sessions[KEY].deferred_resume is None
        assert session.resume_calls == 0
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_deferred_resume_is_stale_when_the_run_ends_without_it() -> None:
    session, agent = frozen_before_close()
    handler = AgentSessionTaskHandler(lambda flow: agent)
    handler._sessions[KEY] = _new_execution(agent)
    ack = Ack()
    try:
        await handler.resume_agent_loop(resume_request(), ack)
        session.state = SessionState.DONE
        await wait_until(lambda: bool(ack.results))
        assert ack.results == ["ignored_stale"]
        assert session.resume_calls == 0
    finally:
        await handler.aclose()


@pytest.mark.asyncio
async def test_deferred_resume_times_out_unacked_and_a_redelivery_parks_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_tasks, "_DEFERRED_RESUME_WAIT_SECONDS", 0.05)
    session, agent = frozen_before_close()
    handler = AgentSessionTaskHandler(lambda flow: agent)
    execution = _new_execution(agent)
    handler._sessions[KEY] = execution
    ack = Ack()
    try:
        await handler.resume_agent_loop(resume_request(), ack)
        await wait_until(lambda: execution.deferred_resume is None)
        assert ack.results == [], "expiry leaves the notification to platform redelivery"

        await handler.resume_agent_loop(resume_request(), ack)
        assert execution.deferred_resume is not None
    finally:
        await handler.aclose()
    assert execution.deferred_resume is None or execution.deferred_resume.done()


@pytest.mark.asyncio
async def test_handler_close_cancels_a_parked_resume() -> None:
    session, agent = frozen_before_close()
    handler = AgentSessionTaskHandler(lambda flow: agent)
    execution = _new_execution(agent)
    handler._sessions[KEY] = execution
    ack = Ack()
    await handler.resume_agent_loop(resume_request(), ack)
    parked = execution.deferred_resume
    assert parked is not None

    await handler.aclose()

    assert parked.done()
    assert ack.results == []
