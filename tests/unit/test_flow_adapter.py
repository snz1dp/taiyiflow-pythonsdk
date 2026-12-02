"""Phase 19.4: flow_adapter request customization (Java FlowAdapter.customize parity).

Java calls the adapter on chat(ChatRequest), startFromTemplate (retry/repeat)
and restartAfterExecutionLoss, after requestDefaults.applyTo and before
applyClientIdentity / setExecutionMode("start"). attach/resume never invoke it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from taiyiagent import ConfigurationError, SessionState, StreamEvent, TaiyiAgent
from taiyiagent.defaults import RequestDefaults
from taiyiagent.models import ChatRequest, StreamProtocol


def make_agent(tmp_path: Path, **kwargs: object) -> TaiyiAgent:
    options: dict[str, object] = {
        "base_url": "https://example.test",
        "flow_id": "flow-id",
        "api_key": "secret",
        "stream_protocol": StreamProtocol.SSE,
        "identity_path": tmp_path / "client-id",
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


def recording_stream(
    requests: list[ChatRequest],
) -> Callable[[ChatRequest], AsyncIterator[StreamEvent]]:
    async def events(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        requests.append(request.model_copy(deep=True))
        yield StreamEvent(event="message", data={"chunk": "ok", "run_id": "run-1"})
        yield StreamEvent(event="close", data={"reason": "done"})

    return events


@pytest.mark.asyncio
async def test_chat_adapter_mutates_in_place_and_wins_over_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str | None] = []

    def adapter(request: ChatRequest) -> None:
        # Defaults have already been applied when the adapter runs (Java order).
        seen.append(request.model_key)
        request.model_key = "adapter-model"
        request.message_id = "upstream-message-1"

    agent = make_agent(
        tmp_path,
        request_defaults=RequestDefaults(model="default-model"),
        flow_adapter=adapter,
    )
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat("hello").wait(1)

    assert seen == ["default-model"]
    assert requests[0].model_key == "adapter-model"
    # Java R4: adapter-set message_id survives the fresh-start assembly.
    assert requests[0].message_id == "upstream-message-1"
    assert requests[0].execution_mode == "start"
    await agent.aclose()


@pytest.mark.asyncio
async def test_retry_and_repeat_customize_rebuilt_snapshot_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def adapter(request: ChatRequest) -> ChatRequest | None:
        calls.append(request.input_value or "")
        request.group_id = f"group-{len(calls)}"
        return None

    agent = make_agent(tmp_path, flow_adapter=adapter)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat("hello").wait(1)
    await (await session.retry()).wait(1)
    await (await session.repeat()).wait(1)

    assert calls == ["hello", "hello", "hello"]
    assert [request.group_id for request in requests] == ["group-1", "group-2", "group-3"]
    assert len({request.run_id for request in requests}) == 3
    await agent.aclose()


@pytest.mark.asyncio
async def test_adapter_returning_request_replaces_and_pins_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def adapter(request: ChatRequest) -> ChatRequest:
        replacement = request.model_copy(deep=True)
        replacement.session_id = "wrong-session"
        replacement.model_key = "replacement-model"
        return replacement

    agent = make_agent(tmp_path, flow_adapter=adapter)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat("hello").wait(1)

    assert requests[0].session_id == "session-1"
    assert requests[0].model_key == "replacement-model"
    await agent.aclose()


@pytest.mark.asyncio
async def test_adapter_invalid_return_raises_configuration_error(tmp_path: Path) -> None:
    def adapter(request: ChatRequest) -> ChatRequest | None:
        return "not-a-request"  # type: ignore[return-value]

    agent = make_agent(tmp_path, flow_adapter=adapter)
    session = agent.session("session-1")
    with pytest.raises(ConfigurationError):
        session.chat("hello")
    assert session.state is SessionState.IDLE
    await agent.aclose()


@pytest.mark.asyncio
async def test_adapter_exception_propagates_without_starting(tmp_path: Path) -> None:
    def adapter(request: ChatRequest) -> None:
        raise RuntimeError("adapter failure")

    agent = make_agent(tmp_path, flow_adapter=adapter)
    session = agent.session("session-1")
    with pytest.raises(RuntimeError, match="adapter failure"):
        session.chat("hello")
    assert session.state is SessionState.IDLE
    await agent.aclose()


@pytest.mark.asyncio
async def test_restart_after_execution_loss_invokes_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def adapter(request: ChatRequest) -> None:
        calls.append(request.input_value or "")
        request.group_id = "restart-group"

    agent = make_agent(tmp_path, flow_adapter=adapter)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat("hello").wait(1)

    restart = await session._restart_after_execution_loss(False)
    assert calls == ["hello", "hello"]
    assert restart.group_id == "restart-group"
    assert restart.execution_mode == "start"
    await agent.aclose()


@pytest.mark.asyncio
async def test_attach_and_resume_never_invoke_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def adapter(request: ChatRequest) -> None:
        calls.append(request.execution_mode or "")

    agent = make_agent(tmp_path, flow_adapter=adapter)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat("hello").wait(1)

    session._state = SessionState.DISCONNECTED
    await (await session.attach()).wait(1)
    assert requests[-1].execution_mode == "attach"
    # Only the chat start invoked the adapter; execution_mode is assigned
    # after customization (Java order), so it is still unset at adapter time.
    assert calls == [""]

    # resume via explicit checkpoint also bypasses the adapter.
    from taiyiagent import ResumableCheckpoint

    session._state = SessionState.DISCONNECTED
    checkpoint = ResumableCheckpoint(
        id="cp-1",
        flow_id="flow-id",
        session_id="session-1",
        run_id="run-1",
        status="paused",
        version=1,
    )
    await (await session.resume(checkpoint)).wait(1)
    assert requests[-1].execution_mode == "resume"
    assert calls == [""]
    await agent.aclose()


@pytest.mark.asyncio
async def test_no_adapter_keeps_existing_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, request_defaults=RequestDefaults(model="model-a"))
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat("hello").wait(1)
    await (await session.retry()).wait(1)

    assert all(request.model_key == "model-a" for request in requests)
    await agent.aclose()
