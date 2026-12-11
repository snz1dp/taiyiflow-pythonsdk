"""Phase 24.4 (D4/G3/G18, Java AgentSessionNetworkFreezeTest + AT-D): a
server-initiated network freeze settles DISCONNECTED, never a false DONE —
including when the close carries run_finished=true."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
import respx

from taiyiagent import (
    ChatRequest,
    CloseCode,
    LicenseExpiredError,
    RecoveryError,
    RecoveryPolicy,
    ResumableCheckpoint,
    ResumeRequest,
    SessionState,
    StreamEvent,
    TaiyiAgent,
    ToolResult,
)
from taiyiagent.collaboration.models import TaskDispatch
from taiyiagent.errors import license_error_from_close_reason
from taiyiagent.models import RunContext, ToolCall, describe_close
from taiyiagent.session import AgentSession
from taiyiagent.transport.websocket import StreamClosedError
from taiyiagent.worker import AgentSessionTaskHandler, TaskExecutionState, TaskExecutor

BASE = "https://example.test"
RESUMABLE = f"{BASE}/api/v1/run/checkpoints/resumable"
SESSION_STATUS = f"{BASE}/api/v1/agents/flows/flow-1/sessions/session-1"
KEY = "flow-1\0session-1"


def event(kind: str, **data: object) -> StreamEvent:
    return StreamEvent(event=kind, data=data)


def freeze_event(**overrides: object) -> StreamEvent:
    data: dict[str, object] = {
        "name": "agent_loop_network_freeze_requested",
        "session_id": "session-1",
        "run_id": "run-1",
        "execution_attempt_id": "attempt-1",
        "run_status": "network_freezing",
        "pause_reason": "network",
        "requires_user_resume": False,
        "retry_after": 1,
        "checkpoint_id": None,
        "request_id": None,
    }
    data.update(overrides)
    return StreamEvent(event="message", data=data)


def network_checkpoint(**overrides: object) -> StreamEvent:
    data: dict[str, object] = {
        "name": "agent_loop_checkpoint_created",
        "session_id": "session-1",
        "run_id": "run-1",
        "checkpoint_id": "checkpoint-n1",
        "checkpoint_status": "ready",
        "pause_reason": "network",
        "requires_user_resume": False,
    }
    data.update(overrides)
    return StreamEvent(event="message", data=data)


def user_pause_checkpoint() -> StreamEvent:
    return event(
        "message",
        name="agent_loop_checkpoint_created",
        session_id="session-1",
        run_id="run-1",
        checkpoint_id="checkpoint-u1",
        checkpoint_status="paused",
        pause_reason="user",
        requires_user_resume=True,
    )


def license_error() -> StreamEvent:
    return event("error", error="产品服务授权已到期，请联系厂商购买授权", type="license_expired")


def working() -> StreamEvent:
    return event(
        "message",
        chunk="working",
        run_id="run-1",
        execution_attempt_id="attempt-1",
        event_id="event-1",
    )


async def complete(request: ChatRequest) -> AsyncIterator[StreamEvent]:
    yield event("close", run_finished=True)


def checkpoint(**overrides: object) -> ResumableCheckpoint:
    values: dict[str, object] = {
        "id": "checkpoint-n1",
        "flow_id": "flow-1",
        "session_id": "session-1",
        "run_id": "run-1",
        "status": "ready",
        "version": 2,
    }
    values.update(overrides)
    return ResumableCheckpoint(**values)  # type: ignore[arg-type]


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
    requests: list[ChatRequest],
) -> None:
    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        requests.append(request.model_copy(deep=True))
        return factory(request)

    monkeypatch.setattr(agent, "_open_stream", open_stream)


def scripted(*scripts: list[StreamEvent]) -> Callable[[ChatRequest], AsyncIterator[StreamEvent]]:
    """Each stream connection plays the next script; the last one repeats."""

    async def play(items: list[StreamEvent]) -> AsyncIterator[StreamEvent]:
        for item in items:
            yield item

    def factory(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        index = min(requests_seen[0], len(scripts) - 1)
        requests_seen[0] += 1
        return play(scripts[index])

    requests_seen = [0]
    return factory


def mock_resumable(*responses: httpx.Response) -> respx.Route:
    """The responses cycle, so a route answers any number of recovery probes."""
    if not responses:
        responses = (httpx.Response(200, json=[checkpoint().model_dump(mode="json")]),)
    cycle = itertools.cycle(responses)
    return respx.get(RESUMABLE).mock(side_effect=lambda *_args, **_kwargs: next(cycle))


def mock_session_status() -> None:
    respx.get(SESSION_STATUS).mock(return_value=httpx.Response(200, json={"run_status": "ready"}))


# ---- event predicates ----


def test_freeze_predicates_match_backend_payload_and_compatibility_forms() -> None:
    freeze = freeze_event()
    assert freeze.is_network_freeze_requested
    assert freeze.is_message and not freeze.is_error
    assert freeze.error_message is None
    assert freeze.retry_after_seconds == 1
    assert not freeze.is_checkpoint_created and not freeze.is_user_pause_checkpoint
    assert not freeze.is_network_resumable_checkpoint
    for field in ("run_status", "status", "type", "code"):
        assert event("message", **{field: "network_freezing"}).is_network_freeze_requested
    assert network_checkpoint().is_network_resumable_checkpoint
    assert network_checkpoint().is_network_freeze_requested is False


def test_user_pause_and_legacy_payloads_are_never_a_network_freeze() -> None:
    assert not user_pause_checkpoint().is_network_freeze_requested
    assert not user_pause_checkpoint().is_network_resumable_checkpoint
    assert not event(
        "message", run_status="network_freezing", pause_reason="user"
    ).is_network_freeze_requested
    assert not event(
        "custom", name="agent_loop_network_freeze_requested"
    ).is_network_freeze_requested
    assert not StreamEvent(event="message").is_network_freeze_requested
    assert not StreamEvent(event="message").is_network_resumable_checkpoint
    # Missing requires_user_resume stays conservative (older backend).
    bare = network_checkpoint()
    del bare.data["requires_user_resume"]  # type: ignore[index]
    assert not bare.is_network_resumable_checkpoint
    assert not network_checkpoint(requires_user_resume=True).is_network_resumable_checkpoint
    assert not network_checkpoint(pause_reason="tool_suspend").is_network_resumable_checkpoint


def test_retry_after_hint_parsing_is_conservative() -> None:
    assert freeze_event().retry_after_seconds == 1
    assert freeze_event(retry_after=0).retry_after_seconds == 0
    assert network_checkpoint().retry_after_seconds is None
    assert freeze_event(retry_after="1").retry_after_seconds is None
    assert freeze_event(retry_after=-1).retry_after_seconds is None
    assert freeze_event(retry_after=1.5).retry_after_seconds is None
    assert StreamEvent(event="message").retry_after_seconds is None


def test_service_restart_close_code_is_recoverable() -> None:
    assert CloseCode.SERVICE_RESTART == 1012
    assert not CloseCode.SERVICE_RESTART.is_error
    reason = describe_close(1012, "service restart")
    assert reason == "Service restart (server draining): service restart"
    assert license_error_from_close_reason(reason) is None
    assert not AgentSession._nonrecoverable(StreamClosedError(reason, 1012))


def test_run_context_records_the_freeze_in_any_event_order_and_clears_it() -> None:
    for order in ([freeze_event(), network_checkpoint()], [network_checkpoint(), freeze_event()]):
        context = RunContext(run_id="run-1")
        for item in order:
            context.update(item)
        assert context.network_freeze_seen
        context.consume_network_freeze()
        assert not context.network_freeze_seen
    # The checkpoint alone proves the freeze when the freeze event was lost.
    context = RunContext(run_id="run-1")
    context.update(network_checkpoint())
    assert context.network_freeze_seen
    # A user pause checkpoint never arms it.
    context = RunContext(run_id="run-1")
    context.update(user_pause_checkpoint())
    assert not context.network_freeze_seen
    # A new execution clears the marker and the hint.
    context = RunContext(run_id="run-1", network_freeze_seen=True, retry_after_hint_seconds=3)
    context.begin(ChatRequest(input_value="x"))
    assert not context.network_freeze_seen and context.retry_after_hint_seconds is None


def test_run_context_takes_the_retry_after_hint_from_the_freeze_event() -> None:
    context = RunContext(run_id="run-1")
    context.update(freeze_event(retry_after=7))
    assert context.retry_after_hint_seconds == 7
    context.update(network_checkpoint())
    assert context.retry_after_hint_seconds == 7
    context.note_retry_after_hint(2)
    assert context.retry_after_hint_seconds == 2
    context.note_retry_after_hint(-1)
    assert context.retry_after_hint_seconds == 2


# ---- session close settlement ----


FREEZE_CHECKPOINT_CLOSE = [
    working(),
    freeze_event(),
    network_checkpoint(),
    event("close", run_finished=True),
]


@respx.mock
async def test_freeze_with_run_finished_close_settles_disconnected_under_manual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[ChatRequest] = []
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.MANUAL)
    patch_stream(monkeypatch, agent, scripted(FREEZE_CHECKPOINT_CLOSE), requests)
    session = agent.session("session-1")

    received = [item async for item in session.chat("hello")]

    assert session.state is SessionState.DISCONNECTED
    assert received[-1].event == "close"
    assert len(requests) == 1
    await agent.aclose()


@respx.mock
@pytest.mark.parametrize(
    "script",
    [
        pytest.param([working(), freeze_event(), network_checkpoint()], id="freeze-checkpoint-eof"),
        pytest.param(
            [working(), network_checkpoint(), event("close", run_finished=True)],
            id="checkpoint-alone",
        ),
        pytest.param([working(), network_checkpoint()], id="checkpoint-alone-eof"),
        pytest.param(
            [working(), network_checkpoint(), freeze_event(), event("close", run_finished=True)],
            id="checkpoint-before-freeze",
        ),
        pytest.param([working(), freeze_event()], id="freeze-alone-eof"),
    ],
)
async def test_freeze_variants_settle_disconnected_under_manual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: list[StreamEvent]
) -> None:
    agent = make_agent(tmp_path)
    patch_stream(monkeypatch, agent, scripted(script), [])
    session = agent.session("session-1")

    [item async for item in session.chat("hello")]

    assert session.state is SessionState.DISCONNECTED
    await agent.aclose()


@respx.mock
async def test_run_finished_close_without_a_freeze_still_completes_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    patch_stream(monkeypatch, agent, scripted([working(), event("close", run_finished=True)]), [])
    session = agent.session("session-1")

    [item async for item in session.chat("hello")]

    assert session.state is SessionState.DONE
    await agent.aclose()


@respx.mock
async def test_freeze_then_auto_recovery_resumes_from_the_network_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_session_status()
    mock_resumable()
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO, recovery_max_attempts=2)
    requests: list[ChatRequest] = []
    patch_stream(
        monkeypatch,
        agent,
        scripted(
            [working(), freeze_event(), network_checkpoint()], [event("close", run_finished=True)]
        ),
        requests,
    )
    session = agent.session("session-1")

    received = [item async for item in session.chat("hello")]

    assert session.state is SessionState.DONE
    assert len(requests) == 2
    resume = requests[1]
    assert resume.execution_mode == "resume"
    assert resume.input_value == ""
    assert resume.run_id == "run-1"
    assert resume.checkpoint_id == "checkpoint-n1"
    assert resume.checkpoint_version == 2
    assert received[-1].event == "close"
    await agent.aclose()


@respx.mock
async def test_attach_freeze_close_disconnects_and_explicit_resume_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_session_status()
    mock_resumable()
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.MANUAL)
    requests: list[ChatRequest] = []
    patch_stream(
        monkeypatch,
        agent,
        scripted([working()], FREEZE_CHECKPOINT_CLOSE, [event("close", run_finished=True)]),
        requests,
    )
    session = agent.session("session-1")

    [item async for item in session.chat("hello")]
    assert session.state is SessionState.DISCONNECTED

    [item async for item in await session.attach()]
    assert session.state is SessionState.DISCONNECTED
    assert requests[1].execution_mode == "attach"

    [item async for item in await session.resume()]
    assert session.state is SessionState.DONE
    assert len(requests) == 3
    assert requests[2].execution_mode == "resume"
    await agent.aclose()


@respx.mock
async def test_duplicate_freeze_events_drive_exactly_one_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_session_status()
    route = mock_resumable()
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO, recovery_max_attempts=3)
    requests: list[ChatRequest] = []
    patch_stream(
        monkeypatch,
        agent,
        scripted(
            [
                working(),
                freeze_event(),
                network_checkpoint(),
                freeze_event(),
                network_checkpoint(),
                event("close", run_finished=True),
            ],
            [event("close", run_finished=True)],
        ),
        requests,
    )
    session = agent.session("session-1")

    [item async for item in session.chat("hello")]

    assert session.state is SessionState.DONE
    assert len(requests) == 2
    assert route.call_count == 1
    await agent.aclose()


@respx.mock
async def test_user_pause_keeps_precedence_over_the_freeze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO, recovery_max_attempts=3)
    requests: list[ChatRequest] = []
    patch_stream(
        monkeypatch,
        agent,
        scripted(
            [working(), freeze_event(), user_pause_checkpoint(), event("close", run_finished=True)]
        ),
        requests,
    )
    session = agent.session("session-1")

    [item async for item in session.chat("hello")]

    assert session.state is SessionState.PAUSED
    assert len(requests) == 1
    await agent.aclose()


@respx.mock
async def test_license_error_after_a_freeze_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_session_status()
    route = mock_resumable()
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO, recovery_max_attempts=5)
    requests: list[ChatRequest] = []
    patch_stream(
        monkeypatch,
        agent,
        scripted([working(), freeze_event(), license_error(), event("close", run_finished=True)]),
        requests,
    )
    session = agent.session("session-1")

    with pytest.raises(LicenseExpiredError, match="授权已到期"):
        [item async for item in session.chat("hello")]

    assert session.state is SessionState.ERROR
    await asyncio.sleep(0.05)
    assert len(requests) == 1
    assert route.call_count == 0
    await agent.aclose()


@respx.mock
async def test_repeated_freeze_cycles_then_error_frame_stop_the_ladder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_session_status()
    mock_resumable()
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO, recovery_max_attempts=5)
    requests: list[ChatRequest] = []
    patch_stream(
        monkeypatch,
        agent,
        scripted(
            FREEZE_CHECKPOINT_CLOSE,
            FREEZE_CHECKPOINT_CLOSE,
            [
                event(
                    "error", error="模型连续失败次数已达上限，任务终止", type="model_failure_limit"
                ),
                event("close", run_finished=True),
            ],
        ),
        requests,
    )
    session = agent.session("session-1")

    with pytest.raises(Exception, match="已达上限"):
        [item async for item in session.chat("hello")]

    assert session.state is SessionState.ERROR
    assert len(requests) == 3
    for resume in requests[1:]:
        assert resume.execution_mode == "resume"
        assert resume.run_id == "run-1" and resume.input_value == ""
    await agent.aclose()


@respx.mock
async def test_service_restart_close_settles_disconnected_under_manual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.MANUAL)
    requests: list[ChatRequest] = []

    async def draining(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield working()
        raise StreamClosedError(describe_close(1012, "server draining"), 1012)

    patch_stream(monkeypatch, agent, draining, requests)
    session = agent.session("session-1")

    [item async for item in session.chat("hello")]

    assert session.state is SessionState.DISCONNECTED
    assert len(requests) == 1
    await agent.aclose()


# ---- retry_after hint ----


def _draining(retry_after: int) -> httpx.Response:
    return httpx.Response(
        503,
        json={
            "error": "服务正在重启，请稍后重试",
            "type": "server_draining",
            "retry_after": retry_after,
        },
    )


@respx.mock
async def test_draining_probe_is_retried_with_the_hint_as_backoff_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_session_status()
    route = mock_resumable(
        _draining(1), httpx.Response(200, json=[checkpoint().model_dump(mode="json")])
    )
    agent = make_agent(
        tmp_path,
        recovery_policy=RecoveryPolicy.AUTO,
        recovery_max_attempts=3,
        recovery_max_backoff=0.2,
    )
    requests: list[ChatRequest] = []
    patch_stream(
        monkeypatch,
        agent,
        scripted(
            [working(), freeze_event(), network_checkpoint()], [event("close", run_finished=True)]
        ),
        requests,
    )
    session = agent.session("session-1")
    started = time.monotonic()

    [item async for item in session.chat("hello")]

    elapsed = time.monotonic() - started
    assert session.state is SessionState.DONE
    # retry_after=1 floors the (zero) backoff but stays capped by recovery_max_backoff.
    assert 0.15 <= elapsed < 0.9
    assert route.call_count == 2
    assert len(requests) == 2 and requests[1].execution_mode == "resume"
    await agent.aclose()


@respx.mock
async def test_freeze_event_hint_floors_the_first_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_session_status()
    route = mock_resumable()
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO, recovery_max_backoff=0.2)
    requests: list[ChatRequest] = []
    patch_stream(
        monkeypatch,
        agent,
        scripted(
            [working(), freeze_event(retry_after=1000), network_checkpoint()],
            [event("close", run_finished=True)],
        ),
        requests,
    )
    session = agent.session("session-1")
    started = time.monotonic()

    [item async for item in session.chat("hello")]

    assert session.state is SessionState.DONE
    assert time.monotonic() - started >= 0.15
    assert route.call_count == 1
    await agent.aclose()


@respx.mock
async def test_draining_exhaustion_fails_without_replaying_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = mock_resumable(_draining(0), _draining(0), _draining(0))
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO, recovery_max_attempts=2)
    requests: list[ChatRequest] = []
    patch_stream(
        monkeypatch,
        agent,
        scripted([working(), freeze_event(), network_checkpoint()]),
        requests,
    )
    session = agent.session("session-1")

    with pytest.raises(RecoveryError):
        [item async for item in session.chat("hello")]

    assert session.state is SessionState.ERROR
    assert len(requests) == 1
    assert route.call_count == 2
    await agent.aclose()


# ---- freeze while a tool is executing ----


@respx.mock
async def test_freeze_close_during_tool_execution_settles_disconnected_after_the_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.post(f"{BASE}/api/v1/agents/client/call/result").mock(
        return_value=httpx.Response(200, json={})
    )
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.MANUAL)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_tool(_context: object, call: ToolCall) -> ToolResult:
        started.set()
        await release.wait()
        return ToolResult.ok(call.id, {"ok": True})

    agent.register_tool("slow_tool", slow_tool)
    requests: list[ChatRequest] = []

    async def freeze_during_tool(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield working()
        yield event(
            "client_tool",
            function={"id": "call-1", "name": "slow_tool", "arguments": {}},
            context={"session_id": "session-1", "run_id": "run-1", "message_id": "message-1"},
        )
        await started.wait()
        yield freeze_event()
        yield network_checkpoint()
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, freeze_during_tool, requests)
    session = agent.session("session-1")

    async def consume() -> None:
        async for _ in session.chat("hello"):
            pass

    consumer = asyncio.create_task(consume())
    async with asyncio.timeout(2):
        while session.state is not SessionState.TOOL_CALLING:  # noqa: ASYNC110
            await asyncio.sleep(0.005)
    await asyncio.sleep(0.05)
    assert session.state is SessionState.TOOL_CALLING

    release.set()
    await asyncio.wait_for(consumer, timeout=2)

    assert session.state is SessionState.DISCONNECTED
    await agent.aclose()


# ---- worker: platform resume redelivery after a freeze ----


def resume_request() -> ResumeRequest:
    return ResumeRequest(
        notification_id="checkpoint-n1:2",
        checkpoint_id="checkpoint-n1",
        checkpoint_version=2,
        session_id="session-1",
        run_id="run-1",
        flow_id="flow-1",
        resume_stage="tool_results",
        reason="tool_results_ready",
        expires_at=None,
        payload={},
    )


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


class RecordingReporter:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def running(self, task: TaskDispatch, progress: object = None) -> None:
        self.events.append("running")

    async def success(self, task: TaskDispatch, result: object) -> None:
        self.events.append("success")

    async def failure(self, task: TaskDispatch, error: str) -> None:
        self.events.append("failed")

    async def cancelled(self, task: TaskDispatch, cancel_request_id: str) -> None:
        self.events.append("cancelled")


@respx.mock
async def test_worker_freeze_waits_for_a_redelivered_resume_without_a_registry_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A frozen task session stays RUNNING under MANUAL; a platform resume
    notification (re-delivered) adopts the same execution instead of colliding
    with the local session registry."""

    route = mock_resumable(httpx.Response(200, json=[checkpoint().model_dump(mode="json")]))
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []

    async def play(items: list[StreamEvent]) -> AsyncIterator[StreamEvent]:
        for item in items:
            yield item

    async def resumed(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="answer", run_id="run-1")
        yield event("close", run_finished=True)

    def factory(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        if request.execution_mode == "resume":
            return resumed(request)
        return play(FREEZE_CHECKPOINT_CLOSE)

    patch_stream(monkeypatch, agent, factory, requests)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    reporter = RecordingReporter()
    executor = TaskExecutor(handler, reporter)
    run = asyncio.create_task(executor.execute_detached(remote_task()))
    async with asyncio.timeout(2):
        while (  # noqa: ASYNC110
            executor.state_of(remote_task()) is not TaskExecutionState.RUNNING or not requests
        ):
            await asyncio.sleep(0.005)
    await asyncio.sleep(0.1)
    assert handler._sessions[KEY].session.state is SessionState.DISCONNECTED
    assert not run.done()

    acks: list[str] = []

    async def ack(result: str) -> None:
        acks.append(result)

    await handler.resume_agent_loop(resume_request(), ack)
    await handler.resume_agent_loop(resume_request(), ack)

    result = await asyncio.wait_for(run, timeout=2)
    assert result["status"] == "success"
    assert result["result"]["text"] == "workinganswer"
    assert sorted(acks) == ["accepted", "already_running"]
    assert list(handler._sessions) == [KEY]
    assert route.call_count == 1
    await handler.aclose()
