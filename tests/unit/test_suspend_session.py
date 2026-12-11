"""Phase 17.1/17.2/17.4: suspension reporting, checkpoint tri-state and
waiting reconciliation in the session state machine."""

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
import respx

from taiyiagent import (
    ChatRequest,
    RecoveryError,
    ResumableCheckpoint,
    SessionState,
    StreamEvent,
    TaiyiAgent,
    ToolCall,
    ToolExecutionError,
    ToolResult,
)
from taiyiagent.tools import ReportStatus, ToolResultReporter
from taiyiagent.transport import RestClient


def event(event_type: str, **data: object) -> StreamEvent:
    return StreamEvent(event=event_type, data=data)


def make_agent(tmp_path: Path, **kwargs: object) -> TaiyiAgent:
    options: dict[str, object] = {
        "base_url": "https://example.test",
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


def tool_call() -> ToolCall:
    return ToolCall(
        id="call-1",
        name="expense_approval",
        arguments={},
        flow_id="flow-1",
        session_id="session-1",
        run_id="run-1",
        message_id="message-1",
    )


def checkpoint(status: str = "paused", **overrides: object) -> ResumableCheckpoint:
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


# ---------------------------------------------------------------------------
# 17.1 reporter


def test_build_payload_suspend_omits_success() -> None:
    result = ToolResult.suspended("call-1", result={"amount": 100}, response="等待审批")
    payload = ToolResultReporter.build_payload(tool_call(), result)
    assert payload["suspend"] == {"result": {"amount": 100}, "response": "等待审批"}
    assert "success" not in payload
    assert "result" not in payload
    assert "error_message" not in payload


def test_build_payload_requires_success_for_non_suspend() -> None:
    with pytest.raises(ToolExecutionError):
        ToolResultReporter.build_payload(tool_call(), ToolResult(tool_call_id="call-1"))


@pytest.mark.asyncio
@respx.mock
async def test_report_suspend_parses_ack() -> None:
    respx.post("https://example.test/api/v1/agents/client/call/result").mock(
        return_value=httpx.Response(
            200,
            json={
                "suspend": {
                    "correlation_id": "corr-1",
                    "deadline": "2026-11-30T10:00:00+08:00",
                    "notify": False,
                    "todo_url": "https://platform.example.com/todo/corr-1",
                }
            },
        )
    )
    reporter = ToolResultReporter(RestClient("https://example.test", "secret"))
    outcome = await reporter.report_persisted(
        tool_call(), ToolResult.suspended("call-1", result={"correlation_id": "corr-1"})
    )
    assert outcome.status is ReportStatus.REPORTED
    assert outcome.suspend_ack is not None
    assert outcome.suspend_ack.correlation_id == "corr-1"
    assert outcome.suspend_ack.notify is False


@pytest.mark.asyncio
@respx.mock
async def test_report_invalid_suspend_payload_is_dead_letter_without_retry() -> None:
    route = respx.post("https://example.test/api/v1/agents/client/call/result").mock(
        return_value=httpx.Response(
            400,
            json={"detail": {"code": "invalid_suspend_payload", "message": "非法挂起载荷"}},
        )
    )
    reporter = ToolResultReporter(
        RestClient("https://example.test", "secret"), max_retries=3, initial_retry_delay=0
    )
    outcome = await reporter.report_persisted(tool_call(), ToolResult.suspended("call-1"))
    assert outcome.status is ReportStatus.DEAD_LETTER
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_report_success_required_is_dead_letter() -> None:
    route = respx.post("https://example.test/api/v1/agents/client/call/result").mock(
        return_value=httpx.Response(
            400,
            json={"detail": {"code": "tool_call_success_required", "message": "缺少 success"}},
        )
    )
    reporter = ToolResultReporter(
        RestClient("https://example.test", "secret"), max_retries=2, initial_retry_delay=0
    )
    outcome = await reporter.report_payload(
        {
            "flow_id": "flow-1",
            "session_id": "session-1",
            "run_id": "run-1",
            "call_id": "call-1",
        }
    )
    assert outcome.status is ReportStatus.DEAD_LETTER
    assert route.call_count == 1


# ---------------------------------------------------------------------------
# 17.2 session tri-state


@pytest.mark.asyncio
@respx.mock
async def test_tool_suspend_checkpoint_then_close_ends_suspended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []

    async def suspended_run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", run_id="run-1", event_id="event-1")
        yield event(
            "message",
            name="agent_loop_checkpoint_created",
            run_id="run-1",
            checkpoint_id="checkpoint-1",
            checkpoint_status="waiting",
            pause_reason="tool_suspend",
            requires_user_resume=False,
        )
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, suspended_run, requests)
    session = agent.session("session-1")
    received = [item async for item in session.chat("hello")]
    assert [item.event for item in received] == ["message", "message", "close"]
    assert session.state is SessionState.SUSPENDED
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_user_pause_checkpoint_then_close_ends_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []

    async def paused_run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", run_id="run-1", event_id="event-1")
        yield event(
            "message",
            name="agent_loop_checkpoint_created",
            run_id="run-1",
            checkpoint_id="checkpoint-1",
            checkpoint_status="paused",
            pause_reason="user",
            requires_user_resume=True,
        )
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, paused_run, requests)
    session = agent.session("session-1")
    received = [item async for item in session.chat("hello")]
    # Java fc769db：用户暂停终态化后不再消费后续 close，最后事件是 checkpoint。
    assert received[-1].event == "message"
    assert session.state is SessionState.PAUSED
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_local_pause_requested_checkpoint_finalizes_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本地 pause() 受理（pause_requested）后，服务端 checkpoint-created 事件
    落地即终态化 PAUSED（Java finalizeUserPause 的 PAUSING 分支；2026-12-03
    联调 #4 发现 Python 漏掉该分支导致误读 DONE）。"""
    from taiyiagent import AgentLoopControlResult

    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []
    checkpoint_seen = __import__("asyncio").Event()

    async def paused_run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", run_id="run-1", event_id="event-1", chunk="第一段")
        await checkpoint_seen.wait()
        yield event(
            "message",
            name="agent_loop_checkpoint_created",
            run_id="run-1",
            checkpoint_id="checkpoint-1",
            checkpoint_status="paused",
            pause_reason="user",
            requires_user_resume=True,
        )
        yield event("close", run_finished=True)

    async def pause(session_id: str, run_id: str | None = None) -> AgentLoopControlResult:
        return AgentLoopControlResult(
            session_id=session_id,
            run_id=run_id or "run-1",
            status="pause_requested",
            request_id="pause-req-1",
        )

    monkeypatch.setattr(agent.execution, "pause", pause)
    patch_stream(monkeypatch, agent, paused_run, requests)
    session = agent.session("session-1")
    received: list[StreamEvent] = []
    async for item in session.chat("hello"):
        received.append(item)
        if item.message_text:
            result = await session.pause()
            assert result.status == "pause_requested"
            assert session.state is SessionState.PAUSING
            checkpoint_seen.set()
    assert session.state is SessionState.PAUSED
    assert received[-1].message_name == "agent_loop_checkpoint_created"
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_local_pause_requested_close_without_checkpoint_finalizes_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pause 已受理但 checkpoint-created 事件丢失（跨实例发布失败）：服务端
    close 即持久暂停确认，终态化 PAUSED 而非 DONE（Java handleStreamClose
    PAUSING 分支）。"""
    from taiyiagent import AgentLoopControlResult

    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []
    close_gate = __import__("asyncio").Event()

    async def paused_run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", run_id="run-1", event_id="event-1", chunk="第一段")
        await close_gate.wait()
        yield event("close", run_finished=True)

    async def pause(session_id: str, run_id: str | None = None) -> AgentLoopControlResult:
        return AgentLoopControlResult(
            session_id=session_id,
            run_id=run_id or "run-1",
            status="pause_requested",
            request_id="pause-req-1",
        )

    monkeypatch.setattr(agent.execution, "pause", pause)
    patch_stream(monkeypatch, agent, paused_run, requests)
    session = agent.session("session-1")
    async for item in session.chat("hello"):
        if item.message_text:
            await session.pause()
            close_gate.set()
    assert session.state is SessionState.PAUSED
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_agent_loop_waiting_then_close_ends_suspended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []

    async def waiting_run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event(
            "message",
            name="agent_loop_waiting",
            run_id="run-1",
            checkpoint_id="checkpoint-1",
            run_status="waiting",
            waiting_call_ids=["call-1"],
        )
        yield event("close", message="over")

    patch_stream(monkeypatch, agent, waiting_run, requests)
    session = agent.session("session-1")
    received = [item async for item in session.chat("hello")]
    assert [item.event for item in received] == ["message", "close"]
    assert session.state is SessionState.SUSPENDED
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_plain_close_still_ends_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []

    async def normal_run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", chunk="hi", run_id="run-1")
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, normal_run, requests)
    session = agent.session("session-1")
    _ = [item async for item in session.chat("hello")]
    assert session.state is SessionState.DONE
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_suspended_session_can_be_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.post("https://example.test/api/v1/run/sessions/session-1/cancel").mock(
        return_value=httpx.Response(
            202,
            json={
                "session_id": "session-1",
                "run_id": "run-1",
                "status": "cancel_requested",
                "request_id": "request-1",
            },
        )
    )
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []

    async def suspended_run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event(
            "message",
            name="agent_loop_checkpoint_created",
            run_id="run-1",
            checkpoint_id="checkpoint-1",
            checkpoint_status="waiting",
            pause_reason="tool_suspend",
            requires_user_resume=False,
        )
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, suspended_run, requests)
    session = agent.session("session-1")
    _ = [item async for item in session.chat("hello")]
    assert session.state is SessionState.SUSPENDED
    result = await session.cancel()
    assert result.status == "cancel_requested"
    assert session.state is SessionState.CANCELLED
    await agent.aclose()


# ---------------------------------------------------------------------------
# 17.4 reconciliation


@pytest.mark.asyncio
@respx.mock
async def test_auto_recovery_waiting_run_ends_suspended_not_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.get("https://example.test/api/v1/run/checkpoints/resumable").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get("https://example.test/api/v1/agents/flows/flow-1/sessions/session-1").mock(
        return_value=httpx.Response(
            200,
            json={"run_status": "waiting", "executing": False, "executing_run_id": "run-1"},
        )
    )
    agent = make_agent(tmp_path, recovery_policy="auto", auto_restart_on_execution_loss=True)
    requests: list[ChatRequest] = []

    async def initial_eof(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", run_id="run-1", event_id="event-1")

    patch_stream(monkeypatch, agent, initial_eof, requests)
    session = agent.session("session-1")
    received = [item async for item in session.chat("hello")]
    assert [item.event for item in received] == ["message"]
    assert session.state is SessionState.SUSPENDED
    # No attach/resume/start request was issued for the waiting run.
    assert len(requests) == 1
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_waiting_checkpoint_is_not_lease_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.get("https://example.test/api/v1/run/checkpoints/resumable").mock(
        return_value=httpx.Response(200, json=[])
    )
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []

    async def suspended_run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event(
            "message",
            name="agent_loop_checkpoint_created",
            run_id="run-1",
            checkpoint_id="checkpoint-1",
            checkpoint_status="waiting",
            pause_reason="tool_suspend",
            requires_user_resume=False,
        )
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, suspended_run, requests)
    session = agent.session("session-1")
    _ = [item async for item in session.chat("hello")]
    assert session.state is SessionState.SUSPENDED
    waiting = checkpoint("waiting", pause_reason="tool_suspend")
    with pytest.raises(RecoveryError):
        await session.resume(waiting)
    await agent.aclose()


def test_usable_checkpoint_excludes_waiting() -> None:
    from taiyiagent.session import AgentSession

    assert AgentSession._usable_checkpoint(checkpoint("paused"))
    assert AgentSession._usable_checkpoint(checkpoint("ready"))
    assert not AgentSession._usable_checkpoint(checkpoint("waiting"))
    assert not AgentSession._usable_checkpoint(checkpoint("expired"))
    assert not AgentSession._usable_checkpoint(None)


def test_result_token_is_redacted_in_diagnostics() -> None:
    from taiyiagent.errors import redact

    text = json.dumps({"result_token": "super-secret-token", "correlation_id": "corr-1"})
    redacted = redact(text)
    assert "super-secret-token" not in redacted
    assert "corr-1" in redacted


# ---------------------------------------------------------------------------
# D-AT-RESUME-RACE-2 (Java 17b8921 parity): the tool_suspend checkpoint is the
# authoritative suspension set of the run


def tool_suspend_checkpoint(status: str, **extra: object) -> StreamEvent:
    return event(
        "message",
        name="agent_loop_checkpoint_created",
        run_id="run-1",
        checkpoint_id="checkpoint-1",
        checkpoint_status=status,
        pause_reason="tool_suspend",
        requires_user_resume=False,
        **extra,
    )


@pytest.mark.asyncio
@respx.mock
async def test_waiting_checkpoint_without_a_resolving_status_ends_suspended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)

    async def suspended_run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield tool_suspend_checkpoint("waiting")
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, suspended_run, [])
    session = agent.session("session-1")
    _ = [item async for item in session.chat("hello")]
    assert session.state is SessionState.SUSPENDED
    await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_ready_checkpoint_on_the_same_stream_ends_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)

    async def finished_run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield tool_suspend_checkpoint("waiting")
        yield tool_suspend_checkpoint("ready")
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, finished_run, [])
    session = agent.session("session-1")
    _ = [item async for item in session.chat("hello")]
    assert session.state is SessionState.DONE, "a ready checkpoint supersedes the waiting one"
    await agent.aclose()


def test_run_context_takes_the_suspension_set_from_the_checkpoint() -> None:
    from taiyiagent.models import RunContext

    context = RunContext()
    context.update(tool_suspend_checkpoint("waiting", waiting_call_ids=["call-1"]))
    assert context.has_outstanding_suspensions, "a waiting checkpoint seeds the ids"

    context.update(
        event(
            "message",
            name="tool_call_status",
            run_id="run-1",
            tool_call={"call_id": "call-9", "status": "waiting"},
        )
    )
    context.update(tool_suspend_checkpoint("ready", waiting_call_ids=[], uncertain_call_ids=[]))
    assert not context.has_outstanding_suspensions, "a ready checkpoint clears stale ids"

    context.update(
        event(
            "message",
            name="tool_call_status",
            run_id="run-1",
            tool_call={"call_id": "call-2", "status": "waiting"},
        )
    )
    context.update(tool_suspend_checkpoint("waiting"))
    assert context.waiting_call_ids == ["call-2"], "missing arrays keep the observed set"
