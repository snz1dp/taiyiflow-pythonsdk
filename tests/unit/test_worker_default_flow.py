"""Phase 24.7 (D6, Java AgentSessionTaskHandler.defaultFlowId): a dispatch
whose payload carries no flow_id is filled from the worker default flow.
Unset fails fast (Java default); the SERVER_DEFAULT sentinel resolves the
platform /config default_flow_id instead of failing the task."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from taiyiagent import ChatRequest, SessionState, StreamEvent, TaiyiAgent
from taiyiagent.collaboration.models import TaskDispatch
from taiyiagent.errors import ConfigurationError, ProtocolError
from taiyiagent.worker import AgentSessionTaskHandler
from taiyiagent.worker.cli import build_worker
from taiyiagent.worker.config import WorkerConfig
from taiyiagent.worker.session_tasks import SERVER_DEFAULT_FLOW

BASE = "https://taiyi.test"


def dispatch(*, flow_id: str | None = "flow-1", task_type: str = "task") -> TaskDispatch:
    payload: dict[str, Any] = {
        "task_id": "task-1",
        "task_kind": "remote_task",
        "version": 1,
        "input_value": "hello",
        "session_id": "session-1",
    }
    if flow_id is not None:
        payload["flow_id"] = flow_id
    if task_type == "schedule":
        payload.update(
            schedule_id="schedule-1",
            run_record_id="run-record-1",
            request_mode="agent",
            prompt="hello",
        )
    return TaskDispatch.from_payload(payload, task_type)


class ScriptedSession:
    def __init__(self) -> None:
        self.session_id = "session-1"
        self.state = SessionState.IDLE
        self.run_context = SimpleNamespace(
            run_id="run-1", waiting_call_ids=[], uncertain_call_ids=[]
        )

    def chat(self, request: ChatRequest) -> ScriptedSession:
        self.state = SessionState.STREAMING
        return self

    async def __aiter__(self) -> AsyncIterator[StreamEvent]:
        self.state = SessionState.DONE
        yield StreamEvent(event="message", data={"chunk": "answer"})

    async def aclose(self) -> None:
        return None


def fake_agent(*, resolved_flow_id: str = "") -> SimpleNamespace:
    async def resolve_flow_id() -> str:
        return resolved_flow_id

    closed = False

    async def aclose() -> None:
        nonlocal closed
        closed = True

    return SimpleNamespace(
        session=lambda session_id=None, **hooks: ScriptedSession(),
        resolve_flow_id=resolve_flow_id,
        aclose=aclose,
        is_closed=lambda: closed,
    )


def build(**kwargs: Any) -> tuple[AgentSessionTaskHandler, list[str | None]]:
    factory_calls: list[str | None] = []
    seen: list[TaskDispatch] = []

    async def on_control(task: TaskDispatch, control: Any, active: bool) -> None:
        if active:
            seen.append(task)

    def factory(flow_id: str) -> SimpleNamespace:
        factory_calls.append(flow_id)
        return fake_agent(resolved_flow_id="flow-platform")

    handler = AgentSessionTaskHandler(factory, on_control=on_control, **kwargs)
    return handler, factory_calls


async def test_missing_flow_id_uses_the_configured_default() -> None:
    handler, factory_calls = build(default_flow_id="flow-default")

    result = await handler.execute(dispatch(flow_id=None), SimpleNamespace())

    assert result["text"] == "answer"
    assert factory_calls == ["flow-default"]
    assert list(handler._sessions) == ["flow-default\0session-1"]


async def test_missing_flow_id_resolves_the_platform_default_flow() -> None:
    handler, factory_calls = build(default_flow_id=SERVER_DEFAULT_FLOW)

    await handler.execute(dispatch(flow_id=None), SimpleNamespace())

    # The platform default is resolved through a dedicated lazy agent, which is
    # then reused; the run itself uses an agent bound to the resolved flow.
    assert factory_calls == [None, "flow-platform"]
    assert list(handler._sessions) == ["flow-platform\0session-1"]
    await handler.execute(dispatch(flow_id=None), SimpleNamespace())
    assert factory_calls == [None, "flow-platform"]


async def test_missing_flow_id_without_any_default_fails_fast() -> None:
    """Java default (no builder.defaultFlowId): no /config lookup, no agent."""
    factory_calls: list[str | None] = []

    def factory(flow_id: str) -> SimpleNamespace:
        factory_calls.append(flow_id)
        return fake_agent()

    handler = AgentSessionTaskHandler(factory)

    with pytest.raises(ConfigurationError, match="no default flow is configured"):
        await handler.execute(dispatch(flow_id=None), SimpleNamespace())

    assert handler._sessions == {}
    assert factory_calls == []


async def test_explicit_payload_flow_id_is_never_rewritten() -> None:
    handler, factory_calls = build(default_flow_id="flow-default")

    await handler.execute(dispatch(flow_id="flow-1"), SimpleNamespace())

    assert factory_calls == ["flow-1"]
    assert list(handler._sessions) == ["flow-1\0session-1"]


async def test_schedule_dispatch_without_flow_id_is_filled_too() -> None:
    handler, factory_calls = build(default_flow_id="flow-default")

    result = await handler.execute(dispatch(flow_id=None, task_type="schedule"), SimpleNamespace())

    assert result["session_id"] == "session-1"
    assert factory_calls == ["flow-default"]


async def test_aclose_closes_the_default_flow_agent() -> None:
    agents: list[SimpleNamespace] = []

    def factory(flow_id: str) -> SimpleNamespace:
        agent = fake_agent(resolved_flow_id="flow-platform")
        agents.append(agent)
        return agent

    handler = AgentSessionTaskHandler(factory, default_flow_id=SERVER_DEFAULT_FLOW)
    await handler.execute(dispatch(flow_id=None), SimpleNamespace())
    await handler.aclose()

    assert [agent.is_closed() for agent in agents] == [True, True]


def make_agent(tmp_path: Path, **kwargs: Any) -> TaiyiAgent:
    options: dict[str, Any] = {
        "base_url": BASE,
        "api_key": "secret",
        "stream_protocol": "sse",
        "identity_path": tmp_path / "client-id",
        "enable_builtin_tools": False,
    }
    options.update(kwargs)
    return TaiyiAgent(**options)


@pytest.mark.asyncio
@respx.mock
async def test_platform_default_flow_comes_from_config(tmp_path: Path) -> None:
    config_route = respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"default_flow_id": "flow-platform"})
    )
    requests: list[ChatRequest] = []

    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        requests.append(request.model_copy(deep=True))

        async def events() -> AsyncIterator[StreamEvent]:
            yield StreamEvent(event="close", data={"reason": "done"})

        return events()

    def factory(flow_id: str | None) -> TaiyiAgent:
        agent = make_agent(tmp_path, flow_id=flow_id)
        agent._open_stream = open_stream  # type: ignore[method-assign]
        return agent

    handler = AgentSessionTaskHandler(factory, default_flow_id=SERVER_DEFAULT_FLOW)
    try:
        result = await handler.execute(dispatch(flow_id=None), SimpleNamespace())

        assert result["text"] == ""
        assert list(handler._sessions) == ["flow-platform\0session-1"]
        assert len(requests) == 1
        assert config_route.call_count == 1
    finally:
        await handler.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_platform_config_without_default_flow_fails_before_any_run(
    tmp_path: Path,
) -> None:
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"stream_protocol": "sse"})
    )

    def factory(flow_id: str | None) -> TaiyiAgent:
        return make_agent(tmp_path, flow_id=flow_id)

    handler = AgentSessionTaskHandler(factory, default_flow_id=SERVER_DEFAULT_FLOW)
    try:
        with pytest.raises(ProtocolError, match="default_flow_id"):
            await handler.execute(dispatch(flow_id=None), SimpleNamespace())

        assert handler._sessions == {}
    finally:
        await handler.aclose()


async def test_worker_wires_the_default_flow_into_the_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules,
        "default_flow_test_extensions",
        SimpleNamespace(
            validator=SimpleNamespace(validate=lambda *args: None),
        ),
    )
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        f"""
base-url: {BASE}
auth:
  type: api_key
  token-secret: TEST_TOKEN
identity:
  worker-id: worker-1
  display-name: Worker
workspace: {tmp_path / "workspace"}
extensions:
  identity-validator: default_flow_test_extensions:validator
request:
  default-flow-id: flow-default
""",
        encoding="utf-8",
    )
    config = WorkerConfig.load(config_path)

    assert config.request.default_flow_id == "flow-default"
    worker = build_worker(config, {"TEST_TOKEN": "secret-token"})
    assert worker._session_handler._default_flow_id == "flow-default"
