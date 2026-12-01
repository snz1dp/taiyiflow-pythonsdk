from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from taiyiagent import SessionState, StreamEvent, TaiyiAgent, ToolResult
from taiyiagent.collaboration import TaskCancel, TaskDispatch
from taiyiagent.plugins import PluginManager
from taiyiagent.transport import RestClient
from taiyiagent.worker import AgentSessionTaskHandler, TaskExecutionState, TaskExecutor
from taiyiagent.worker.session_tasks import _SessionControl
from taiyiagent.worker.subtasks import SubtaskOrchestrator, SubtaskTask, _CreatedTask
from taiyiagent.worker.tasks import TaskCancelledError

BASE = "https://example.test"


def task(task_id: str = "task-1", *, version: int = 1) -> TaskDispatch:
    return TaskDispatch(
        task_id=task_id,
        task_kind="remote_task",
        task_type="task",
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
        run_record_id="",
        request_mode="agent",
        instance_id="",
        payload={},
    )


def cancel(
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


class Handler:
    def __init__(self) -> None:
        self.calls = 0
        self.release = asyncio.Event()
        self.release.set()

    async def execute(self, task: TaskDispatch, progress: object) -> object:
        self.calls += 1
        await self.release.wait()
        return {"ok": True}


class Reporter:
    def __init__(self) -> None:
        self.running_calls = 0
        self.cancel_calls = 0

    async def running(self, task: TaskDispatch, progress: object = None) -> None:
        self.running_calls += 1

    async def success(self, task: TaskDispatch, result: object) -> None:
        pass

    async def failure(self, task: TaskDispatch, error: str) -> None:
        pass

    async def cancelled(self, task: TaskDispatch, cancel_request_id: str) -> None:
        self.cancel_calls += 1


class GatedReporter(Reporter):
    def __init__(self) -> None:
        super().__init__()
        self.in_running = asyncio.Event()
        self.release = asyncio.Event()

    async def running(self, task: TaskDispatch, progress: object = None) -> None:
        self.running_calls += 1
        self.in_running.set()
        try:
            await asyncio.shield(self.release.wait())
        except asyncio.CancelledError:
            # Simulates a REST client that completes the report despite cancellation.
            return


class FakeControl:
    def __init__(self, *, fail_cancel: bool = False) -> None:
        self.calls: list[str] = []
        self.invalidated = False
        self.fail_cancel = fail_cancel

    async def pause(self) -> None:
        self.calls.append("pause")

    async def resume(self) -> None:
        self.calls.append("resume")

    async def cancel(self) -> None:
        self.calls.append("cancel")
        if self.fail_cancel:
            raise RuntimeError("control cancel failed")

    def invalidate(self) -> None:
        self.invalidated = True


async def test_cancel_before_dispatch_is_remembered_and_applied_on_prepare() -> None:
    handler = Handler()
    reporter = Reporter()
    executor = TaskExecutor(handler, reporter)
    assert await executor.cancel(cancel()) is True
    result = await executor.execute_detached(task())
    assert result["status"] == "cancelled"
    assert handler.calls == 0
    assert reporter.cancel_calls == 1


async def test_pending_cancel_with_older_version_does_not_block_newer_dispatch() -> None:
    handler = Handler()
    executor = TaskExecutor(handler, Reporter())
    assert await executor.cancel(cancel(version=1)) is True
    result = await executor.execute_detached(task(version=2))
    assert result["status"] == "success"
    assert handler.calls == 1


async def test_pending_cancel_registry_evicts_oldest_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    handler = Handler()
    executor = TaskExecutor(handler, Reporter(), registry_capacity=2)
    with caplog.at_level(logging.WARNING, logger="taiyiagent.worker.tasks"):
        assert await executor.cancel(cancel("task-a")) is True
        assert await executor.cancel(cancel("task-b")) is True
        assert await executor.cancel(cancel("task-c")) is True
    assert any(
        "evicting oldest cancel for task:task-a" in record.message for record in caplog.records
    )
    assert (await executor.execute_detached(task("task-a")))["status"] == "success"
    assert (await executor.execute_detached(task("task-c")))["status"] == "cancelled"


async def test_cancel_during_running_report_window_never_starts_handler() -> None:
    handler = Handler()
    reporter = GatedReporter()
    executor = TaskExecutor(handler, reporter)
    reservation = executor.prepare(task())
    runner = asyncio.create_task(executor.execute(reservation))
    await executor.attach(reservation, runner)
    await asyncio.wait_for(reporter.in_running.wait(), 1)
    assert await executor.cancel(cancel()) is True
    reporter.release.set()
    await asyncio.wait_for(runner, 1)
    assert handler.calls == 0
    assert reporter.cancel_calls == 1
    assert executor.state_of(task()) is TaskExecutionState.CANCELLED


async def test_cancel_with_older_version_than_live_execution_is_rejected() -> None:
    executor = TaskExecutor(Handler(), Reporter())
    executor.prepare(task(version=2))
    assert await executor.cancel(cancel(version=1)) is False


async def test_register_control_replays_pending_cancel_and_pause() -> None:
    executor = TaskExecutor(Handler(), Reporter())
    dispatch = task()
    reservation = executor.prepare(dispatch)
    execution = reservation.execution
    execution.cancel_requested = True
    control = FakeControl()
    await executor.register_control(dispatch, control)
    assert control.calls == ["cancel"]
    assert control.invalidated is False

    execution.cancel_requested = False
    execution.pause_requested = True
    paused = FakeControl()
    await executor.register_control(dispatch, paused)
    assert paused.calls == ["pause"]
    assert control.invalidated is True


async def test_register_control_invalidates_on_mismatch_terminal_and_replay_failure() -> None:
    executor = TaskExecutor(Handler(), Reporter())
    dispatch = task()
    reservation = executor.prepare(dispatch)
    execution = reservation.execution

    mismatched = FakeControl()
    await executor.register_control(task("other"), mismatched)
    assert mismatched.invalidated is True
    assert mismatched.calls == []

    execution.state = TaskExecutionState.SUCCESS
    terminal = FakeControl()
    await executor.register_control(dispatch, terminal)
    assert terminal.invalidated is True

    execution.state = TaskExecutionState.RUNNING
    execution.cancel_requested = True
    failing = FakeControl(fail_cancel=True)
    await executor.register_control(dispatch, failing)
    assert failing.calls == ["cancel"]
    assert execution.state is TaskExecutionState.REPORT_UNKNOWN


async def test_unregister_control_invalidates() -> None:
    executor = TaskExecutor(Handler(), Reporter())
    dispatch = task()
    executor.prepare(dispatch)
    control = FakeControl()
    await executor.register_control(dispatch, control)
    executor.unregister_control(dispatch, control)
    assert control.invalidated is True


class FakeStream:
    def __init__(self) -> None:
        self.closed = False

    def __aiter__(self) -> FakeStream:
        return self

    async def __anext__(self) -> StreamEvent:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self, state: SessionState = SessionState.IDLE) -> None:
        self.session_id = "session-1"
        self.state = state
        self.run_context = SimpleNamespace(run_id="run-1")
        self.chat_calls = 0
        self.cancel_calls = 0
        self.resume_calls = 0
        self.stream = FakeStream()

    def chat(self, request: object) -> FakeStream:
        self.chat_calls += 1
        return self.stream

    async def cancel(self) -> None:
        self.cancel_calls += 1
        self.state = SessionState.CANCELLED

    async def resume(self, checkpoint: object = None) -> FakeStream:
        self.resume_calls += 1
        return self.stream


class FakeAgent:
    def __init__(self, session: FakeSession) -> None:
        self._session = session

    def session(self, session_id: str | None = None, **hooks: object) -> FakeSession:
        return self._session


async def test_session_control_cancel_only_calls_remote_when_active() -> None:
    idle = FakeSession(SessionState.IDLE)
    control = _SessionControl(idle)
    await control.cancel()
    assert control.cancel_requested is True
    assert idle.cancel_calls == 0

    streaming = FakeSession(SessionState.STREAMING)
    control = _SessionControl(streaming)
    await control.cancel()
    assert control.cancel_requested is True
    assert streaming.cancel_calls == 1


async def test_replayed_cancel_stops_session_task_before_chat() -> None:
    session = FakeSession()
    controls: list[_SessionControl] = []

    def on_control(dispatch: TaskDispatch, control: _SessionControl, registered: bool) -> None:
        if registered:
            controls.append(control)
            control.cancel_requested = True

    handler = AgentSessionTaskHandler(lambda flow: FakeAgent(session), on_control=on_control)

    async def progress(value: object) -> None:
        pass

    with pytest.raises(TaskCancelledError):
        await handler.execute(task(), progress)
    assert session.chat_calls == 0


async def test_cancel_during_pause_wakes_wait_without_resuming() -> None:
    session = FakeSession(SessionState.PAUSED)
    controls: list[_SessionControl] = []
    registered = asyncio.Event()

    def on_control(dispatch: TaskDispatch, control: _SessionControl, registered_flag: bool) -> None:
        if registered_flag:
            controls.append(control)
            registered.set()

    handler = AgentSessionTaskHandler(lambda flow: FakeAgent(session), on_control=on_control)

    async def progress(value: object) -> None:
        pass

    runner = asyncio.create_task(handler.execute(task(), progress))
    await asyncio.wait_for(registered.wait(), 1)
    await controls[0].cancel()
    with pytest.raises(TaskCancelledError):
        await asyncio.wait_for(runner, 1)
    assert session.chat_calls == 1
    assert session.resume_calls == 0
    # Phase 17.7: frozen runs (PAUSED/SUSPENDED) are cancellable server-side;
    # cancel() marks unfinished calls cancelled at the cancel checkpoint.
    assert session.cancel_calls == 1


@pytest.mark.asyncio
@respx.mock
async def test_late_tool_result_after_interrupt_is_discarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = respx.post(f"{BASE}/api/v1/agents/client/call/result").mock(
        return_value=httpx.Response(200, json={})
    )
    agent = TaiyiAgent(
        base_url=BASE,
        flow_id="flow-1",
        api_key="secret",
        stream_protocol="sse",
        identity_path=tmp_path / "client-id",
        enable_builtin_tools=False,
        permission_policy="auto",
    )
    started = asyncio.Event()
    seen: dict[str, object] = {}

    async def slow_tool(context: object, tool_call: object) -> ToolResult:
        seen["task_id"] = context.task_id  # type: ignore[attr-defined]
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen["cancelled"] = context.cancellation_requested()  # type: ignore[attr-defined]
            return ToolResult.ok(tool_call.id, "late")  # type: ignore[attr-defined]

    agent.register_tool("echo", slow_tool)

    async def events(request: object) -> object:
        yield StreamEvent(
            event="client_tool",
            data={
                "function": {"id": "call-1", "name": "echo", "arguments": {}},
                "context": {"session_id": "session-1", "run_id": "run-1"},
            },
        )
        yield StreamEvent(event="close", data={})

    async def open_stream(request: object) -> object:
        return events(request)

    monkeypatch.setattr(agent, "_open_stream", open_stream)
    session = agent.session("session-1")
    stream = session.chat("hello")
    assert (await stream.__anext__()).event == "client_tool"
    await asyncio.wait_for(started.wait(), 1)
    await session.interrupt()
    async for _ in stream:
        pass
    assert await stream.wait(1) is True
    assert seen["task_id"] == "call-1"
    assert seen["cancelled"] is True
    assert route.call_count == 0
    await agent.aclose()


@respx.mock
async def test_subtask_cancel_is_once_and_passes_updated_version() -> None:
    versions: list[int] = []

    async def canceller(task: SubtaskTask) -> None:
        versions.append(task.version)

    rest = RestClient(BASE, api_key="key")
    orchestrator = SubtaskOrchestrator(rest, PluginManager(), canceller=canceller)
    with respx.mock(base_url=BASE) as mocked:
        route = mocked.post("/api/v1/agents/client/collaborations/child-task/cancel").respond(
            json={"id": "child-task", "version": 5, "status": "cancelled"}
        )
        holder = _CreatedTask(SubtaskTask("child-task", 2, {}))
        await orchestrator._cancel(holder)
        await orchestrator._cancel(holder)
    await rest.aclose()
    assert route.call_count == 1
    assert versions == [5]
    assert holder.task.version == 5
