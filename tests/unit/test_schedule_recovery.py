"""Phase 20.6 (S-12): schedule disconnect ladder recovery.

Aligned with Electron agent-loop-recovery-policy.js / _recoverScheduleRun:
10-round ladder (1/2/5/10/20/30x4 s), query failures do not consume rounds,
extended waiting while the server loop still executes, give-up never cancels
the server loop, run-record pre-check (final/superseded/unavailable).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from taiyiagent import SessionState, StreamEvent
from taiyiagent.collaboration.models import TaskDispatch
from taiyiagent.errors import ToolExecutionError
from taiyiagent.models import ResumableCheckpoint
from taiyiagent.worker import (
    AgentSessionTaskHandler,
    TaskCancelledError,
    TaskDetachedError,
    TaskTimeoutError,
)
from taiyiagent.worker import session_tasks as st
from taiyiagent.worker.session_tasks import (
    check_schedule_run_record,
    pick_schedule_checkpoint,
    schedule_recovery_delay_seconds,
    schedule_run_retry_delay_seconds,
)


def test_recovery_ladder_matches_electron() -> None:
    # First probe immediate; delays 1/2/5/10/20/30/30/30/30; 10 rounds total.
    assert st._SCHEDULE_RECOVERY_ROUNDS == 10
    assert st._SCHEDULE_RECOVERY_DELAYS == (1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 30.0, 30.0, 30.0)
    assert schedule_recovery_delay_seconds(1) == 1.0
    assert schedule_recovery_delay_seconds(5) == 20.0
    assert schedule_recovery_delay_seconds(9) == 30.0
    assert schedule_recovery_delay_seconds(99) == 30.0
    assert schedule_recovery_delay_seconds(0) == 1.0


def test_retry_delay_takes_larger_of_ladder_and_retry_after() -> None:
    assert schedule_run_retry_delay_seconds(1, 0) == 1.0
    assert schedule_run_retry_delay_seconds(1, 8) == 8.0
    # retry_after capped at the max delay
    assert schedule_run_retry_delay_seconds(1, 120) == 30.0
    assert schedule_run_retry_delay_seconds(6, 5) == 30.0


def test_run_record_state_matrix() -> None:
    mine = {"id": "r1", "status": "running", "triggered_at": "2026-12-02T10:00:00+08:00"}
    newer = {"id": "r2", "status": "running", "triggered_at": "2026-12-02T11:00:00+08:00"}
    older = {"id": "r0", "status": "success", "triggered_at": "2026-12-02T09:00:00+08:00"}
    assert check_schedule_run_record([mine], "r1") == "active"
    assert check_schedule_run_record([mine, older], "r1") == "active"
    assert check_schedule_run_record([mine, newer], "r1") == "superseded"
    assert check_schedule_run_record([], "r1") == "final"
    assert check_schedule_run_record([newer], "r1") == "superseded"
    for status in ("success", "failed", "timeout", "cancelled"):
        assert check_schedule_run_record([{**mine, "status": status}], "r1") == "final"
    # Unparseable triggered_at never supersedes.
    assert check_schedule_run_record([mine, {"id": "r2", "triggered_at": "junk"}], "r1") == "active"


def test_checkpoint_pick_requires_network_and_no_user_resume() -> None:
    def cp(**overrides: Any) -> ResumableCheckpoint:
        base: dict[str, Any] = {
            "id": "cp-1",
            "flow_id": "flow-1",
            "session_id": "session-1",
            "run_id": "run-record-1",
            "status": "ready",
            "version": 1,
            "pause_reason": "network",
            "requires_user_resume": False,
        }
        base.update(overrides)
        return ResumableCheckpoint.model_validate(base)

    good = cp()
    assert pick_schedule_checkpoint([good], "session-1", "run-record-1") is good
    assert pick_schedule_checkpoint([cp(pause_reason="user")], "session-1", "run-record-1") is None
    assert (
        pick_schedule_checkpoint([cp(requires_user_resume=True)], "session-1", "run-record-1")
        is None
    )
    assert pick_schedule_checkpoint([cp(run_id="other")], "session-1", "run-record-1") is None


def schedule_task(**overrides: Any) -> TaskDispatch:
    payload: dict[str, Any] = {
        "schedule_id": "schedule-1",
        "run_record_id": "run-record-1",
        "name": "夜间巡检",
        "prompt": "检查系统状态",
        "request_mode": "agent",
        "flow_id": "flow-1",
        "session_id": "session-1",
        "timeout_seconds": 300,
    }
    payload.update(overrides)
    return TaskDispatch.from_payload(payload, "schedule")


def event(name: str, **data: object) -> StreamEvent:
    return StreamEvent(event=name, data=data)


class RecoverySession:
    """Chat stream disconnects; resume(checkpoint) yields a scripted outcome."""

    def __init__(self, resume_events: list[StreamEvent], *, resume_disconnect: bool = False):
        self.session_id = "session-1"
        self.state = SessionState.IDLE
        self.run_context = SimpleNamespace(
            run_id="run-record-1", waiting_call_ids=[], uncertain_call_ids=[]
        )
        self.resume_calls: list[ResumableCheckpoint] = []
        self.interrupt_calls = 0
        self.cancel_calls = 0
        self._resume_events = resume_events
        self._resume_disconnect = resume_disconnect

    def chat(self, request: Any) -> RecoverySession:
        self.state = SessionState.STREAMING
        return self

    def __aiter__(self) -> AsyncIterator[StreamEvent]:
        async def gen() -> AsyncIterator[StreamEvent]:
            yield event("message", chunk="partial")
            self.state = SessionState.DISCONNECTED
            raise ToolExecutionError("stream disconnected")
            yield  # pragma: no cover

        return gen()

    async def resume(self, checkpoint: ResumableCheckpoint | None = None) -> RecoverySession:
        assert checkpoint is not None
        self.resume_calls.append(checkpoint)
        self.state = SessionState.RESUMING
        return self

    async def resumed_events(self) -> AsyncIterator[StreamEvent]:
        for item in self._resume_events:
            yield item
        if self._resume_disconnect:
            self.state = SessionState.DISCONNECTED
        else:
            self.state = SessionState.DONE

    async def aclose(self) -> None:
        pass

    async def cancel(self) -> None:
        self.cancel_calls += 1

    async def interrupt(self) -> None:
        self.interrupt_calls += 1


class ResumeStreamSession(RecoverySession):
    """resume() returns a distinct stream object (matches SessionStream API)."""

    async def resume(self, checkpoint: ResumableCheckpoint | None = None) -> Any:
        assert checkpoint is not None
        self.resume_calls.append(checkpoint)
        self.state = SessionState.RESUMING
        outer = self

        class Stream:
            def __aiter__(self) -> AsyncIterator[StreamEvent]:
                return outer.resumed_events()

            async def aclose(self) -> None:
                pass

        return Stream()


def recovery_agent(
    session: RecoverySession,
    *,
    records: list[dict[str, Any]] | None = None,
    saved: dict[str, Any] | None = None,
    executing: bool | None = True,
    checkpoints: list[ResumableCheckpoint] | None = None,
    discovery_error: bool = False,
    status_error: bool = False,
) -> SimpleNamespace:
    calls: dict[str, int] = {"runs": 0, "get": 0, "status": 0, "discovery": 0}

    async def runs(schedule_id: str, **kwargs: Any) -> Any:
        calls["runs"] += 1
        return (
            records
            if records is not None
            else [
                {
                    "id": "run-record-1",
                    "status": "running",
                    "triggered_at": "2026-12-02T10:00:00+08:00",
                }
            ]
        )

    async def get_task(schedule_id: str) -> Any:
        calls["get"] += 1
        return saved if saved is not None else {"id": schedule_id, "disabled": False}

    async def get_session(flow_id: str, session_id: str) -> Any:
        calls["status"] += 1
        if status_error:
            raise RuntimeError("status unavailable")
        return {"executing": executing} if executing is not None else {}

    async def list_resumable(flow_id: str | None, session_id: str | None) -> Any:
        calls["discovery"] += 1
        if discovery_error:
            raise RuntimeError("discovery unavailable")
        return (
            checkpoints
            if checkpoints is not None
            else [
                ResumableCheckpoint.model_validate(
                    {
                        "id": "cp-1",
                        "flow_id": "flow-1",
                        "session_id": "session-1",
                        "run_id": "run-record-1",
                        "status": "ready",
                        "version": 1,
                        "pause_reason": "network",
                        "requires_user_resume": False,
                    }
                )
            ]
        )

    async def rename(flow_id: str, session_id: str, name: str) -> Any:
        return {}

    return SimpleNamespace(
        session=lambda session_id=None, **hooks: session,
        session_api=SimpleNamespace(get=get_session, rename=rename),
        schedules=SimpleNamespace(runs=runs, get=get_task),
        execution=SimpleNamespace(list_resumable=list_resumable),
        calls=calls,
    )


_REAL_DELAYS = st._SCHEDULE_RECOVERY_DELAYS
_REAL_MAX_DELAY = st._SCHEDULE_RECOVERY_MAX_DELAY


@pytest.fixture(autouse=True)
def fast_ladder(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the ladder delays so async tests run fast; round count stays 10.

    Sync pure-function tests assert the real constants and are skipped.
    """
    if not request.node.get_closest_marker("asyncio"):
        return
    monkeypatch.setattr(st, "_SCHEDULE_RECOVERY_DELAYS", (0.01,) * 9)
    monkeypatch.setattr(st, "_SCHEDULE_RECOVERY_MAX_DELAY", 0.01)


@pytest.mark.asyncio
async def test_disconnect_recovers_via_checkpoint_resume() -> None:
    session = ResumeStreamSession([event("message", chunk="recovered answer")])
    agent = recovery_agent(session)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    result = await handler.execute(schedule_task(), lambda value: asyncio.sleep(0))
    assert isinstance(result, dict)
    assert result["summary"] == "recovered answer"
    assert len(session.resume_calls) == 1
    assert session.cancel_calls == 0


@pytest.mark.asyncio
async def test_final_record_stops_without_report() -> None:
    session = ResumeStreamSession([])
    agent = recovery_agent(session, records=[{"id": "run-record-1", "status": "success"}])
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    with pytest.raises(TaskDetachedError):
        await handler.execute(schedule_task(), lambda value: asyncio.sleep(0))
    assert session.resume_calls == []
    assert session.cancel_calls == 0


@pytest.mark.asyncio
async def test_superseded_record_reports_cancelled() -> None:
    session = ResumeStreamSession([])
    agent = recovery_agent(
        session,
        records=[
            {
                "id": "run-record-1",
                "status": "running",
                "triggered_at": "2026-12-02T10:00:00+08:00",
            },
            {"id": "run-2", "status": "running", "triggered_at": "2026-12-02T11:00:00+08:00"},
        ],
    )
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    with pytest.raises(TaskCancelledError):
        await handler.execute(schedule_task(), lambda value: asyncio.sleep(0))
    assert session.cancel_calls == 0


@pytest.mark.asyncio
async def test_disabled_task_reports_cancelled() -> None:
    session = ResumeStreamSession([])
    agent = recovery_agent(session, saved={"id": "schedule-1", "disabled": True})
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    with pytest.raises(TaskCancelledError):
        await handler.execute(schedule_task(), lambda value: asyncio.sleep(0))


@pytest.mark.asyncio
async def test_server_loop_finished_gives_up_without_cancel() -> None:
    session = ResumeStreamSession([])
    agent = recovery_agent(session, executing=False)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    with pytest.raises(ToolExecutionError, match="自动恢复未成功"):
        await handler.execute(schedule_task(), lambda value: asyncio.sleep(0))
    assert session.cancel_calls == 0
    assert session.resume_calls == []


@pytest.mark.asyncio
async def test_status_unavailable_consumes_rounds_then_gives_up() -> None:
    session = ResumeStreamSession([])
    agent = recovery_agent(session, status_error=True)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    with pytest.raises(ToolExecutionError, match="自动恢复未成功"):
        await handler.execute(schedule_task(), lambda value: asyncio.sleep(0))
    # 10 rounds: first probe + 9 ladder steps, each querying the status.
    assert agent.calls["status"] == st._SCHEDULE_RECOVERY_ROUNDS


@pytest.mark.asyncio
async def test_discovery_failures_do_not_consume_rounds() -> None:
    session = ResumeStreamSession([])
    agent = recovery_agent(session, discovery_error=True)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    task = schedule_task(timeout_seconds=0.15)
    with pytest.raises(TaskTimeoutError):
        await handler.execute(task, lambda value: asyncio.sleep(0))
    # Discovery keeps retrying on its own counter until the budget expires
    # (each loop iteration re-probes the session, like Electron); the outcome
    # is a budget timeout, never a ladder-exhausted give-up failure.
    assert agent.calls["discovery"] >= 3
    assert agent.calls["status"] == agent.calls["discovery"]
    assert session.interrupt_calls == 1


@pytest.mark.asyncio
async def test_no_checkpoint_extends_while_server_executes() -> None:
    session = ResumeStreamSession([])
    agent = recovery_agent(session, checkpoints=[])
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    task = schedule_task(timeout_seconds=0.2)
    with pytest.raises(TaskTimeoutError):
        await handler.execute(task, lambda value: asyncio.sleep(0))
    # Extended waiting keeps probing past the 10-round ladder.
    assert agent.calls["discovery"] > st._SCHEDULE_RECOVERY_ROUNDS
    assert session.cancel_calls == 0


@pytest.mark.asyncio
async def test_precheck_failure_does_not_consume_round() -> None:
    session = ResumeStreamSession([event("message", chunk="ok")])
    agent = recovery_agent(session)
    original_runs = agent.schedules.runs
    failed_once = {"done": False}

    async def flaky_runs(schedule_id: str, **kwargs: Any) -> Any:
        if not failed_once["done"]:
            failed_once["done"] = True
            raise RuntimeError("records unavailable")
        return await original_runs(schedule_id, **kwargs)

    agent.schedules.runs = flaky_runs
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    result = await handler.execute(schedule_task(), lambda value: asyncio.sleep(0))
    assert isinstance(result, dict)
    assert result["summary"] == "ok"
    assert len(session.resume_calls) == 1


@pytest.mark.asyncio
async def test_resume_redisconnect_retries_then_succeeds() -> None:
    session = ResumeStreamSession([event("message", chunk="final")])
    outcomes = iter([True, False])  # first resume disconnects, second succeeds
    original = session.resumed_events

    async def scripted() -> AsyncIterator[StreamEvent]:
        disconnect = next(outcomes)
        if disconnect:
            session.state = SessionState.DISCONNECTED
            return
            yield  # pragma: no cover
        async for item in original():
            yield item

    session.resumed_events = scripted  # type: ignore[method-assign]
    agent = recovery_agent(session)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    result = await handler.execute(schedule_task(), lambda value: asyncio.sleep(0))
    assert isinstance(result, dict)
    assert result["summary"] == "final"
    assert len(session.resume_calls) == 2
