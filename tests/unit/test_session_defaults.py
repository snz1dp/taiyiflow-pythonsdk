from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from taiyiagent import SessionState, StreamEvent, TaiyiAgent
from taiyiagent.defaults import ImageGeneration, RequestDefaults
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
async def test_chat_applies_agent_request_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(
        tmp_path,
        request_defaults=RequestDefaults(
            model="model-a",
            group_id="group-1",
            relation_sessions=("s-1", "s-2"),
            image_generation=ImageGeneration.ON,
            auto_loop_enabled=True,
            auto_loop_max_rounds=2,
        ),
    )
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat("hello").wait(1)

    wire = requests[0].to_wire()
    assert wire["input_type"] == "chat"
    assert wire["output_type"] == "chat"
    assert wire["model"] == "model-a"
    assert wire["group_id"] == "group-1"
    assert wire["relation_sessions"] == ["s-1", "s-2"]
    assert wire["image_generation_enabled"] is True
    assert wire["agent_auto_loop_enabled"] is True
    assert wire["agent_auto_loop_max_rounds"] == 2
    assert wire["client_type"] == "device"
    await agent.aclose()


@pytest.mark.asyncio
async def test_chat_explicit_request_values_win_over_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, request_defaults=RequestDefaults(model="default-model"))
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat(
        ChatRequest(input_value="hello", model="explicit-model", client_type="web")
    ).wait(1)

    assert requests[0].model_key == "explicit-model"
    assert requests[0].client_type == "web"
    await agent.aclose()


@pytest.mark.asyncio
async def test_retry_and_repeat_reuse_snapshot_without_config_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(
        tmp_path,
        request_defaults=RequestDefaults(model="model-a", group_id="group-1"),
    )
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat(ChatRequest(input_value="hello", client_type="web")).wait(1)

    agent.request_defaults = RequestDefaults(model="model-b", group_id="group-2")
    await (await session.retry()).wait(1)
    await (await session.repeat()).wait(1)

    for request in requests[1:]:
        assert request.model_key == "model-a"
        assert request.group_id == "group-1"
        assert request.client_type == "web"
        assert request.input_type == "chat"
        assert request.execution_mode == "start"
    assert requests[1].input_value == "hello"
    assert requests[2].input_value == "hello"
    assert len({request.run_id for request in requests}) == 3
    await agent.aclose()


@pytest.mark.asyncio
async def test_restart_after_execution_loss_reuses_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, request_defaults=RequestDefaults(model="model-a"))
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat("hello").wait(1)

    agent.request_defaults = RequestDefaults(model="model-b")
    restart = await session._restart_after_execution_loss(False)

    assert restart.model_key == "model-a"
    assert restart.execution_mode == "start"
    assert restart.input_value == "hello"
    assert session.state is SessionState.RESTARTING
    await agent.aclose()


@pytest.mark.asyncio
async def test_attach_and_resume_do_not_resend_request_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, request_defaults=RequestDefaults(model="model-a"))
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat("hello").wait(1)

    session._state = SessionState.DISCONNECTED
    await (await session.attach()).wait(1)
    attach_request = requests[-1]
    assert attach_request.execution_mode == "attach"
    assert attach_request.model_key is None
    assert attach_request.input_type is None
    assert attach_request.input_value == ""
    assert attach_request.client_type == "device"
    await agent.aclose()


@pytest.mark.asyncio
async def test_prepare_tool_supply_loads_instructions_once(tmp_path: Path) -> None:
    instructions_dir = tmp_path / "instructions"
    instructions_dir.mkdir()
    (instructions_dir / "AGENTS.md").write_text("project policy", encoding="utf-8")
    agent = make_agent(
        tmp_path, instruction_directories=[instructions_dir], enable_builtin_tools=False
    )
    session = agent.session("session-1")
    request = ChatRequest(input_value="hello", session_id="session-1", execution_mode="start")
    await agent._prepare_tool_supply(session, request)

    assert isinstance(request.client_instructions, dict)
    assert "project policy" in request.client_instructions["merged"]
    assert str(instructions_dir) not in request.client_instructions["merged"]

    supplied = request.client_instructions
    await agent._prepare_tool_supply(session, request)
    assert request.client_instructions is supplied

    explicit = ChatRequest(
        input_value="hello",
        session_id="session-1",
        execution_mode="start",
        client_instructions={"merged": "explicit"},
    )
    await agent._prepare_tool_supply(session, explicit)
    assert explicit.client_instructions == {"merged": "explicit"}

    attach = ChatRequest(input_value="", session_id="session-1", execution_mode="attach")
    await agent._prepare_tool_supply(session, attach)
    assert attach.client_instructions is None
    await agent.aclose()


@pytest.mark.asyncio
async def test_instructions_default_off(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("must not be picked up", encoding="utf-8")
    agent = make_agent(tmp_path, workspace=tmp_path, enable_builtin_tools=False)
    session = agent.session("session-1")
    request = ChatRequest(input_value="hello", session_id="session-1", execution_mode="start")
    await agent._prepare_tool_supply(session, request)
    assert request.client_instructions is None
    await agent.aclose()


@pytest.mark.asyncio
async def test_chat_injects_the_session_principal_lazily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 25.3 (Java sessionPrincipalId): principal_id is read per request
    because the collaboration ready frame may arrive after the agent is built."""
    principal = {"value": None}
    agent = make_agent(
        tmp_path,
        principal_id_supplier=lambda: principal["value"],
        stream_protocol=StreamProtocol.SSE,
    )
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, recording_stream(requests))
    session = agent.session("session-1")
    await session.chat("hello").wait(1)
    assert requests[0].principal_id is None
    assert "principal_id" not in requests[0].to_wire()

    principal["value"] = "principal-1"
    await session.chat("again").wait(1)
    assert requests[1].to_wire()["principal_id"] == "principal-1"

    # An explicit request value is never overwritten.
    await session.chat(ChatRequest(input_value="x", principal_id="explicit")).wait(1)
    assert requests[2].to_wire()["principal_id"] == "explicit"
    principal["value"] = " "
    await session.chat("blank supplier").wait(1)
    assert requests[3].principal_id is None
    await agent.aclose()
