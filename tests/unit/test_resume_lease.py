from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from taiyiagent import (
    ChatRequest,
    RecoveryError,
    ResumableCheckpoint,
    SessionConflictError,
    SessionState,
    StreamEvent,
    TaiyiAgent,
)
from taiyiagent.session import AgentSession
from taiyiagent.session_lease import ResumeLeaseRegistry
from taiyiagent.tools import FileReportOutbox
from taiyiagent.tools.outbox import OutboxEntry, checkpoint_results_entry
from taiyiagent.worker import DigitalWorker, WorkerAuth, WorkerIdentity, WorkerRole
from taiyiagent.worker.session_tasks import AgentSessionTaskHandler, _SessionExecution

BASE = "https://example.test"
RESUMABLE = f"{BASE}/api/v1/run/checkpoints/resumable"
RECORDS = f"{BASE}/api/v1/agents/flows/flow-1/sessions/session-1/messages/message-1/tool-calls"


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
        "recovery_policy": "manual",
        "recovery_min_backoff": 0,
        "recovery_max_backoff": 0,
        "recovery_max_attempts": 1,
    }
    options.update(kwargs)
    return TaiyiAgent(**options)  # type: ignore[arg-type]


def checkpoint(status: str = "ready", **overrides: object) -> ResumableCheckpoint:
    values: dict[str, object] = {
        "id": "checkpoint-1",
        "flow_id": "flow-1",
        "session_id": "session-1",
        "run_id": "run-1",
        "status": status,
        "version": 3,
    }
    values.update(overrides)
    return ResumableCheckpoint(**values)  # type: ignore[arg-type]


def patch_stream(
    monkeypatch: pytest.MonkeyPatch,
    agent: TaiyiAgent,
    factory: object,
    requests: list[ChatRequest],
) -> None:
    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        requests.append(request.model_copy(deep=True))
        return factory(request)  # type: ignore[operator]

    monkeypatch.setattr(agent, "_open_stream", open_stream)


def mock_resumable(value: ResumableCheckpoint | None = None) -> None:
    item = value if value is not None else checkpoint()
    respx.get(RESUMABLE).mock(return_value=httpx.Response(200, json=[item.model_dump(mode="json")]))


async def complete(request: ChatRequest) -> AsyncIterator[StreamEvent]:
    yield event("close", run_finished=True)


async def disconnect(request: ChatRequest) -> AsyncIterator[StreamEvent]:
    yield event("message", chunk="x", run_id="run-1", event_id="e1")


def test_registry_acquire_renew_release_and_expired_takeover() -> None:
    registry = ResumeLeaseRegistry()
    assert registry.try_acquire("s/c", "owner-1") is True
    assert registry.try_acquire("s/c", "owner-2") is False
    assert registry.try_acquire("s/c", "owner-1") is True
    registry.release("s/c", "owner-2")
    assert registry.try_acquire("s/c", "owner-2") is False
    registry.release("s/c", "owner-1")
    assert registry.try_acquire("s/c", "owner-2") is True


async def test_registry_expired_lease_is_taken_over_and_ttl_clamped() -> None:
    registry = ResumeLeaseRegistry()
    assert registry.try_acquire("s/c", "owner-1", ttl=0.01) is True
    await asyncio.sleep(0.02)
    assert registry.try_acquire("s/c", "owner-2") is True
    assert registry.try_acquire("s/d", "owner-1", ttl=0) is True
    await asyncio.sleep(0.01)
    assert registry.try_acquire("s/d", "owner-2") is True


@respx.mock
async def test_resume_lease_spans_execution_and_blocks_concurrent_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_resumable()
    agent = make_agent(tmp_path)
    gate = asyncio.Event()

    async def held(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="x", run_id="run-1", event_id="e1")
        await gate.wait()
        yield event("close", run_finished=True)

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, held, requests)
    session = agent.session("session-1")
    stream = await session.resume(checkpoint())
    assert (await stream.__anext__()).event == "message"
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "other") is False

    rival = AgentSession(agent, "session-1")
    with pytest.raises(SessionConflictError, match="Resume lease"):
        await rival.resume(checkpoint())
    assert rival.state is SessionState.IDLE

    gate.set()
    assert [item.event async for item in stream] == ["close"]
    assert session.state is SessionState.DONE
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "other") is True
    await agent.aclose()


@respx.mock
async def test_stream_activity_renews_lease_until_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_resumable()
    agent = make_agent(tmp_path)
    agent.sessions.resume_leases = ResumeLeaseRegistry(default_ttl=0.5)

    async def slow(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="x", run_id="run-1", event_id="e1")
        await asyncio.sleep(0.3)
        yield event("message", chunk="y", run_id="run-1", event_id="e2")
        await asyncio.sleep(0.3)
        yield event("close", run_finished=True)

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, slow, requests)
    session = agent.session("session-1")
    stream = await session.resume(checkpoint())
    assert (await stream.__anext__()).event == "message"
    assert (await stream.__anext__()).event == "message"
    await asyncio.sleep(0.15)
    # Past the original 0.5s TTL: only the per-event renewal keeps the lease held.
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "other") is False
    assert [item.event async for item in stream] == ["close"]
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "other") is True
    await agent.aclose()


@respx.mock
async def test_idle_lease_expires_and_can_be_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_resumable()
    agent = make_agent(tmp_path)
    agent.sessions.resume_leases = ResumeLeaseRegistry(default_ttl=0.05)
    gate = asyncio.Event()

    async def held(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="x", run_id="run-1", event_id="e1")
        await gate.wait()
        yield event("close", run_finished=True)

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, held, requests)
    session = agent.session("session-1")
    stream = await session.resume(checkpoint())
    assert (await stream.__anext__()).event == "message"
    await asyncio.sleep(0.08)
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "other") is True
    gate.set()
    assert [item.event async for item in stream] == ["close"]
    await agent.aclose()


@respx.mock
async def test_interrupt_and_disconnect_release_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_resumable()
    agent = make_agent(tmp_path)
    gate = asyncio.Event()

    async def held(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="x", run_id="run-1", event_id="e1")
        await gate.wait()
        yield event("close", run_finished=True)

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, held, requests)
    session = agent.session("session-1")
    stream = await session.resume(checkpoint())
    assert (await stream.__anext__()).event == "message"
    await session.interrupt()
    assert session.state is SessionState.INTERRUPTED
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "other") is True
    gate.set()
    await stream.wait(1)

    patch_stream(monkeypatch, agent, disconnect, requests)
    dropped = agent.session("session-2")
    chat = dropped.chat("hello")
    assert [item.event async for item in chat] == ["message"]
    assert dropped.state is SessionState.DISCONNECTED
    assert dropped._resume_lease is None
    await agent.aclose()


@respx.mock
async def test_attach_does_not_acquire_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, disconnect, requests)
    session = agent.session("session-1")
    chat = session.chat("hello")
    assert [item.event async for item in chat] == ["message"]
    assert session.state is SessionState.DISCONNECTED
    respx.get(f"{BASE}/api/v1/agents/flows/flow-1/sessions/session-1").mock(
        return_value=httpx.Response(
            200, json={"run_status": "running", "executing": True, "executing_run_id": "run-1"}
        )
    )
    patch_stream(monkeypatch, agent, complete, requests)
    attached = await session.attach()
    assert [item.event async for item in attached] == ["close"]
    assert session._resume_lease is None
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "other") is True
    await agent.aclose()


@respx.mock
async def test_auto_recovery_lease_conflict_retries_then_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, recovery_policy="auto", recovery_max_attempts=2)
    route = respx.get(RESUMABLE).mock(
        return_value=httpx.Response(200, json=[checkpoint().model_dump(mode="json")])
    )
    respx.get(f"{BASE}/api/v1/agents/flows/flow-1/sessions/session-1").mock(
        return_value=httpx.Response(200, json={"run_status": "paused", "executing": False})
    )
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "other") is True

    async def broken(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="x", run_id="run-1", event_id="e1")
        raise ConnectionError("stream dropped")

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, broken, requests)
    session = agent.session("session-1")
    stream = session.chat("hello")
    with pytest.raises(RecoveryError, match="Recovery attempts exhausted"):
        async for _ in stream:
            pass
    assert session.state is SessionState.ERROR
    assert route.call_count == 2
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "intruder") is False
    await agent.aclose()


@respx.mock
async def test_auto_recovery_holds_lease_and_releases_on_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, recovery_policy="auto")
    mock_resumable()
    respx.get(f"{BASE}/api/v1/agents/flows/flow-1/sessions/session-1").mock(
        return_value=httpx.Response(200, json={"run_status": "paused", "executing": False})
    )
    seen: list[str] = []

    def factory(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        seen.append(request.execution_mode or "")
        if request.execution_mode == "start":
            return disconnect(request)
        return complete(request)

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, factory, requests)
    session = agent.session("session-1")
    stream = session.chat("hello")
    assert [item.event async for item in stream] == ["message", "close"]
    assert seen == ["start", "resume"]
    assert session.state is SessionState.DONE
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "other") is True
    await agent.aclose()


@respx.mock
async def test_establish_timeout_manual_fails_with_explicit_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_resumable()
    agent = make_agent(tmp_path, resume_establish_timeout=0.05)

    async def silent(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        await asyncio.sleep(10)
        yield event("close", run_finished=True)

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, silent, requests)
    session = agent.session("session-1")
    stream = await session.resume(checkpoint())
    with pytest.raises(RecoveryError, match="Resume stream establishment timed out after 0.05s"):
        async for _ in stream:
            pass
    assert session.state is SessionState.ERROR
    assert agent.sessions.resume_leases.try_acquire("session-1/checkpoint-1", "other") is True
    await agent.aclose()


@respx.mock
async def test_establish_timeout_auto_retries_with_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_resumable()
    respx.get(f"{BASE}/api/v1/agents/flows/flow-1/sessions/session-1").mock(
        return_value=httpx.Response(200, json={"run_status": "paused", "executing": False})
    )
    agent = make_agent(tmp_path, recovery_policy="auto", resume_establish_timeout=0.05)
    errors: list[BaseException] = []

    class Recorder:
        async def on_error(self, session_id: str, error: BaseException) -> None:
            errors.append(error)

    agent.on_stream(Recorder())
    opens = 0

    def factory(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        nonlocal opens
        opens += 1
        if opens == 1:
            return silent(request)
        return complete(request)

    async def silent(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        await asyncio.sleep(10)
        yield event("close", run_finished=True)

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, factory, requests)
    session = agent.session("session-1")
    stream = await session.resume(checkpoint())
    assert [item.event async for item in stream] == ["close"]
    assert session.state is SessionState.DONE
    assert opens == 2
    assert any("Resume stream establishment timed out" in str(error) for error in errors)
    await agent.aclose()


@respx.mock
async def test_first_event_disables_establish_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_resumable()
    agent = make_agent(tmp_path, resume_establish_timeout=0.05)

    async def slow_close(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="x", run_id="run-1", event_id="e1")
        await asyncio.sleep(0.1)
        yield event("close", run_finished=True)

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, slow_close, requests)
    session = agent.session("session-1")
    stream = await session.resume(checkpoint())
    assert [item.event async for item in stream] == ["message", "close"]
    assert session.state is SessionState.DONE
    await agent.aclose()


@respx.mock
async def test_zero_establish_timeout_disables_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_resumable()
    agent = make_agent(tmp_path, resume_establish_timeout=0)

    async def slow_close(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        await asyncio.sleep(0.05)
        yield event("close", run_finished=True)

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, slow_close, requests)
    session = agent.session("session-1")
    stream = await session.resume(checkpoint())
    assert [item.event async for item in stream] == ["close"]
    assert session.state is SessionState.DONE
    await agent.aclose()


async def _disconnected_session(
    agent: TaiyiAgent,
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    run_id: str,
) -> AgentSession:
    async def drop(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="x", run_id=run_id, event_id="e1")

    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, drop, requests)
    session = agent.session(session_id)
    stream = session.chat("hello")
    assert [item.event async for item in stream] == ["message"]
    assert session.state is SessionState.DISCONNECTED
    return session


@respx.mock
async def test_recovery_round_parallel_isolation_under_manual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    gate = asyncio.Event()

    def resumable(request: httpx.Request) -> httpx.Response:
        session_id = request.url.params.get("session_id")
        if session_id == "s2":
            return httpx.Response(500)
        return httpx.Response(
            200,
            json=[
                checkpoint(session_id=session_id, run_id=f"run-{session_id}").model_dump(
                    mode="json"
                )
            ],
        )

    respx.get(RESUMABLE).mock(side_effect=resumable)

    def factory(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        if request.session_id == "s1":
            return held(request)
        return complete(request)

    async def held(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="x", run_id="run-s1", event_id="e1")
        await gate.wait()
        yield event("close", run_finished=True)

    requests: list[ChatRequest] = []
    first = await _disconnected_session(agent, monkeypatch, "s1", "run-s1")
    second = await _disconnected_session(agent, monkeypatch, "s2", "run-s2")
    patch_stream(monkeypatch, agent, factory, requests)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    handler._sessions["flow-1\0s1"] = _SessionExecution(first)
    handler._sessions["flow-1\0s2"] = _SessionExecution(second)

    await handler.recover_disconnected_sessions()
    assert second.state is SessionState.DISCONNECTED
    assert first.state in {SessionState.RESUMING, SessionState.STREAMING}
    second_execution = handler._sessions["flow-1\0s2"]
    assert second_execution.resume_task is None
    gate.set()
    first_execution = handler._sessions["flow-1\0s1"]
    assert first_execution.resume_task is not None
    await asyncio.wait_for(first_execution.resume_task, 1)
    assert first.state is SessionState.DONE
    await handler.aclose()


@respx.mock
async def test_recovery_round_is_single_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    session = await _disconnected_session(agent, monkeypatch, "s1", "run-1")
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    handler._sessions["flow-1\0s1"] = _SessionExecution(session)
    gate = asyncio.Event()
    calls = 0

    async def blocked(execution: _SessionExecution) -> None:
        nonlocal calls
        calls += 1
        await gate.wait()

    monkeypatch.setattr(handler, "_recover_one", blocked)
    round_one = asyncio.create_task(handler.recover_disconnected_sessions())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await handler.recover_disconnected_sessions()
    assert calls == 1
    gate.set()
    await round_one
    assert handler._recovery_in_flight is False
    await handler.aclose()


@respx.mock
async def test_connection_ready_flush_failure_still_recovers_and_goes_online(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    mock_resumable(checkpoint(session_id="s1", run_id="run-s1"))
    session = await _disconnected_session(agent, monkeypatch, "s1", "run-s1")
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, complete, requests)
    stages: list[str] = []

    class Recorder:
        async def on_error(self, stage: str, error: BaseException) -> None:
            stages.append(stage)

    worker = DigitalWorker(
        base_url=BASE,
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path / "workspace",
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=SimpleNamespace(validate=lambda *args: None),
        role=WorkerRole.COLLABORATION_WORKER,
        worker_hooks=[Recorder()],
    )
    monkeypatch.setattr(worker, "_new_agent", lambda flow_id: agent)
    worker._session_handler._agents["flow-1"] = agent
    worker._session_handler._sessions["flow-1\0s1"] = _SessionExecution(session)

    async def broken_flush() -> None:
        stages.append("flush")
        raise RuntimeError("outbox unavailable")

    monkeypatch.setattr(worker._executor, "flush_unknown_reports", broken_flush)
    await worker._connection_ready({})
    assert stages == ["flush", "report-outbox"]
    assert worker.state.value == "online"
    execution = worker._session_handler._sessions["flow-1\0s1"]
    assert execution.resume_task is not None
    await asyncio.wait_for(execution.resume_task, 1)
    assert session.state is SessionState.DONE
    await worker.aclose()


def record(call_id: str, status: str) -> dict[str, object]:
    return {
        "call_id": call_id,
        "status": status,
        "message_id": "message-1",
        "run_id": "run-1",
        "via_client": True,
    }


def client_payload(call_id: str = "call-1") -> dict[str, object]:
    return {
        "flow_id": "flow-1",
        "session_id": "session-1",
        "run_id": "run-1",
        "message_id": "message-1",
        "call_id": call_id,
        "success": True,
        "result": {"ok": True},
        "error_message": None,
    }


def stored_entry(payload: list[dict[str, object]]) -> OutboxEntry:
    return checkpoint_results_entry(
        flow_id="flow-1",
        session_id="session-1",
        run_id="run-1",
        checkpoint_id="checkpoint-1",
        checkpoint_version=3,
        submission_id="submission-1",
        payload=payload,
    )


@respx.mock
async def test_agent_flush_resume_reports_resumes_stored_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.get(RESUMABLE).mock(
        return_value=httpx.Response(
            200,
            json=[
                checkpoint(status="waiting", waiting_call_ids=["call-1"]).model_dump(mode="json")
            ],
        )
    )
    respx.get(RECORDS).mock(
        return_value=httpx.Response(
            200, json={"total": 1, "offset": 0, "data": [record("call-1", "waiting")]}
        )
    )
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, complete, requests)
    entry = agent.outbox.put(stored_entry([client_payload()]))
    await agent.flush_resume_reports()
    assert len(agent._resume_drains) == 1
    await asyncio.wait_for(asyncio.gather(*agent._resume_drains), 1)
    session = agent.sessions.get("session-1")
    assert session is None
    assert requests[0].execution_mode == "resume"
    assert requests[0].tool_results is not None
    assert requests[0].tool_results[0]["call_id"] == "call-1"
    assert agent.outbox.find(entry.id) is None
    await agent.aclose()


@respx.mock
async def test_flush_resume_reports_skips_registered_and_reconciles_dead_letters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.get(RECORDS).mock(
        return_value=httpx.Response(
            200, json={"total": 1, "offset": 0, "data": [record("call-1", "success")]}
        )
    )
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, complete, requests)
    registered = agent.session("session-1")
    entry = agent.outbox.put(stored_entry([client_payload()]))
    await agent.flush_resume_reports()
    assert requests == []
    assert agent.outbox.find(entry.id) is not None
    agent.sessions.remove(registered)
    agent.outbox.mark_dead_letter(entry.id, "http-404")
    await agent.flush_resume_reports()
    assert agent.outbox.find(entry.id) is None
    assert requests == []
    await agent.aclose()


@respx.mock
async def test_handler_flush_resume_reports_selects_due_flows_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.get(RESUMABLE).mock(
        return_value=httpx.Response(
            200,
            json=[
                checkpoint(status="waiting", waiting_call_ids=["call-1"]).model_dump(mode="json")
            ],
        )
    )
    respx.get(RECORDS).mock(
        return_value=httpx.Response(
            200, json={"total": 1, "offset": 0, "data": [record("call-1", "waiting")]}
        )
    )
    outbox = FileReportOutbox(tmp_path / "state")
    due = outbox.put(stored_entry([client_payload()]))
    later = outbox.put(
        checkpoint_results_entry(
            flow_id="flow-2",
            session_id="session-2",
            run_id="run-2",
            checkpoint_id="checkpoint-2",
            checkpoint_version=1,
            submission_id="submission-2",
            payload=[client_payload()],
        )
    )
    outbox.mark_retry(later.id, "transient", 3600)
    created: list[str] = []

    def factory(flow_id: str) -> TaiyiAgent:
        created.append(flow_id)
        agent = make_agent(tmp_path / flow_id, outbox=outbox)
        requests: list[ChatRequest] = []
        patch_stream(monkeypatch, agent, complete, requests)
        return agent

    handler = AgentSessionTaskHandler(factory)
    await handler.flush_resume_reports(outbox)
    assert created == ["flow-1"]
    agent = handler._agents["flow-1"]
    await asyncio.wait_for(asyncio.gather(*agent._resume_drains), 1)
    assert outbox.find(due.id) is None
    assert outbox.find(later.id) is not None
    await handler.aclose()
