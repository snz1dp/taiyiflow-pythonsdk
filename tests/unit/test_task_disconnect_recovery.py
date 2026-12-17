"""Phase 24.3 (D3, Java fd540d3): a task whose session drops mid-run stays
RUNNING until reconnect recovery resumes it, instead of being reported failed."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from taiyiagent import ChatRequest, SessionState, StreamEvent
from taiyiagent.collaboration.models import TaskCancel, TaskDispatch
from taiyiagent.worker import AgentSessionTaskHandler, TaskExecutionState, TaskExecutor
from taiyiagent.worker import session_tasks as module


def remote_task() -> TaskDispatch:
    return TaskDispatch.from_payload(
        {
            "task_id": "task-1",
            "task_kind": "remote_task",
            "version": 1,
            "flow_id": "flow-1",
            "input_value": "hello",
            "session_id": "session-1",
        },
        "task",
    )


class DropSession:
    """Streams one chunk, then drops the connection and stays DISCONNECTED."""

    def __init__(self) -> None:
        self.session_id = "session-1"
        self.state = SessionState.IDLE
        self.run_context = SimpleNamespace(
            run_id="run-1", waiting_call_ids=[], uncertain_call_ids=[]
        )
        self.dropped = asyncio.Event()
        self.interrupts = 0
        self.cancels = 0
        self._passes = 0

    def chat(self, request: ChatRequest) -> DropSession:
        self.state = SessionState.STREAMING
        return self

    def __aiter__(self) -> AsyncIterator[StreamEvent]:
        self._passes += 1

        async def gen() -> AsyncIterator[StreamEvent]:
            if self._passes == 1:
                yield StreamEvent(event="message", data={"chunk": "partial "})
                self.state = SessionState.DISCONNECTED
                self.dropped.set()
            # A later pass only happens when the session was resumed without a
            # dedicated consumer; it yields nothing and the state decides.
            return

        return gen()

    async def aclose(self) -> None:
        pass

    async def cancel(self) -> None:
        self.cancels += 1
        self.state = SessionState.CANCELLED

    async def interrupt(self) -> None:
        self.interrupts += 1

    async def resume(self, checkpoint: object = None) -> DropSession:
        self.state = SessionState.STREAMING
        return self


class RecordingReporter:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    async def running(self, task: TaskDispatch, progress: Any = None) -> None:
        self.events.append(("running", progress))

    async def success(self, task: TaskDispatch, result: Any) -> None:
        self.events.append(("success", result))

    async def failure(self, task: TaskDispatch, error: str) -> None:
        self.events.append(("failed", error))

    async def cancelled(self, task: TaskDispatch, cancel_request_id: str) -> None:
        self.events.append(("cancelled", cancel_request_id))


def build(
    session: DropSession, tmp_path: Path
) -> tuple[AgentSessionTaskHandler, TaskExecutor, RecordingReporter]:
    async def aclose() -> None:
        return None

    agent = SimpleNamespace(
        session=lambda session_id=None, **hooks: session, workspace=tmp_path, aclose=aclose
    )
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    reporter = RecordingReporter()
    return handler, TaskExecutor(handler, reporter), reporter


def execution_of(handler: AgentSessionTaskHandler) -> Any:
    return handler._sessions["flow-1\0session-1"]


async def start(executor: TaskExecutor) -> asyncio.Task[dict[str, Any]]:
    return asyncio.create_task(executor.execute_detached(remote_task()))


async def test_task_stays_running_across_disconnect_and_finishes_after_recovery(
    tmp_path: Path,
) -> None:
    session = DropSession()
    handler, executor, reporter = build(session, tmp_path)
    run = await start(executor)
    await asyncio.wait_for(session.dropped.wait(), timeout=2)
    # Well past the disconnect: the task is neither failed nor finished.
    await asyncio.sleep(0.5)
    assert not run.done()
    assert executor.state_of(remote_task()) is TaskExecutionState.RUNNING
    assert reporter.events == [("running", None)]

    # Reconnect recovery round: session.resume() plus a consumer for the new queue.
    execution = execution_of(handler)
    session.state = SessionState.STREAMING

    async def drain() -> None:
        execution.adopted_segments.add("answer")
        session.state = SessionState.DONE

    execution.resume_task = asyncio.create_task(drain())
    result = await asyncio.wait_for(run, timeout=2)
    assert result["status"] == "success"
    assert result["result"]["text"] == "partial answer"
    assert session.interrupts == 0 and session.cancels == 0
    assert reporter.events[-1] == ("success", result["result"])
    await handler.aclose()


async def test_task_recovers_when_no_dedicated_consumer_takes_the_queue(tmp_path: Path) -> None:
    """A session resumed outside the handler (no resume_task) is read by
    re-iterating the existing stream."""
    session = DropSession()
    handler, executor, reporter = build(session, tmp_path)
    run = await start(executor)
    await asyncio.wait_for(session.dropped.wait(), timeout=2)
    session.state = SessionState.DONE
    result = await asyncio.wait_for(run, timeout=2)
    assert result["status"] == "success"
    # Phase 25.8 (Java stripThinking): visible segments are trimmed.
    assert result["result"]["text"] == "partial"
    await handler.aclose()


async def test_task_fails_only_after_the_bounded_recovery_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = DropSession()
    handler, executor, reporter = build(session, tmp_path)
    monkeypatch.setattr(module, "_DISCONNECT_WAIT_TIMEOUT_SECONDS", 0.4)
    run = await start(executor)
    await asyncio.wait_for(session.dropped.wait(), timeout=2)
    result = await asyncio.wait_for(run, timeout=3)
    assert result["status"] == "failed"
    assert "automatic recovery did not complete" in result["error"]
    assert executor.state_of(remote_task()) is TaskExecutionState.FAILED
    await handler.aclose()


async def test_task_cancel_during_disconnect_wait_reports_cancelled(tmp_path: Path) -> None:
    session = DropSession()
    handler, executor, reporter = build(session, tmp_path)
    run = await start(executor)
    await asyncio.wait_for(session.dropped.wait(), timeout=2)
    assert await executor.cancel(
        TaskCancel(
            task_id="task-1",
            task_kind="remote_task",
            version=1,
            source_principal_type="user",
            correlation_id="",
            cancel_request_id="cancel-1",
            cancel_requested_at="",
            payload={},
        )
    )
    result = await asyncio.wait_for(run, timeout=2)
    assert result["status"] == "cancelled"
    await handler.aclose()


async def test_task_fails_when_the_recovered_session_errors(tmp_path: Path) -> None:
    session = DropSession()
    handler, executor, reporter = build(session, tmp_path)
    run = await start(executor)
    await asyncio.wait_for(session.dropped.wait(), timeout=2)
    execution = execution_of(handler)
    session.state = SessionState.STREAMING

    async def drain() -> None:
        execution.adopted_error = "upstream exploded"
        session.state = SessionState.ERROR

    execution.resume_task = asyncio.create_task(drain())
    result = await asyncio.wait_for(run, timeout=2)
    assert result["status"] == "failed"
    assert "upstream exploded" in result["error"]
    await handler.aclose()
