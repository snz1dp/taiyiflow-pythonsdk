"""Phase 25.3/25.4: todo dispatch execution (Java 17b8921 AgentSessionTaskHandler
PN-C). Todos run through the same agent-session path as remote_task; the
differences are the child identifiers, attachments, request_mode and the
forwarded caller principal."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from taiyiagent.collaboration.models import TaskDispatch
from taiyiagent.errors import ConfigurationError
from taiyiagent.worker import AgentSessionTaskHandler
from taiyiagent.worker.session_tasks import SERVER_DEFAULT_FLOW

from .test_schedule_execution import ScriptedSession, event, noop_progress, scripted_agent


def todo(**overrides: Any) -> TaskDispatch:
    payload: dict[str, Any] = {
        "task_id": "todo-1",
        "task_kind": "todo",
        "version": 3,
        "flow_id": "flow-1",
        "prompt": "整理今天的日报",
        "request_mode": "agent",
        "session_id": "dispatcher-session",
        "child_session_id": "child-session-1",
        "child_run_id": "child-run-1",
        "target_principal_id": "principal-worker",
        "source_principal_type": "agent",
        "source_principal_id": "principal-source",
        "files": ["report.xlsx", " ", 7, "notes.md"],
    }
    payload.update(overrides)
    return TaskDispatch.from_payload(payload, "task")


OPENED: list[str | None] = []


def agent_for(session: ScriptedSession, **extra: Any) -> SimpleNamespace:
    """Agent stub whose session() records the session id it was opened with."""

    def open_session(session_id: str | None = None, **hooks: object) -> ScriptedSession:
        OPENED.append(session_id)
        return session

    async def aclose() -> None:
        return None

    OPENED.clear()
    agent = scripted_agent(session)
    agent.session = open_session
    agent.aclose = aclose
    for name, value in extra.items():
        setattr(agent, name, value)
    return agent


async def run(handler: AgentSessionTaskHandler, task: TaskDispatch) -> dict[str, Any]:
    result = await handler.execute(task, noop_progress)
    assert isinstance(result, dict)
    return result


def test_todo_payload_fields_are_parsed() -> None:
    task = todo()
    assert task.task_kind == "todo"
    assert task.target_principal_id == "principal-worker"
    assert task.source_principal_type == "agent"
    assert task.source_principal_id == "principal-source"
    assert task.files == ("report.xlsx", "notes.md")
    assert todo(files=None).files is None
    assert todo().child_session_id == "child-session-1"
    assert todo().child_run_id == "child-run-1"


@pytest.mark.asyncio
async def test_todo_runs_on_the_child_session_and_forwards_attachments() -> None:
    session = ScriptedSession([event("message", chunk="done"), event("close", reason="done")])
    agent = agent_for(session)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    task = todo(request_mode="plan")
    result = await run(handler, task)

    assert OPENED == ["child-session-1"]
    assert session.requests[0].input_value == "整理今天的日报"
    assert session.requests[0].input_files == ["report.xlsx", "notes.md"]
    assert session.requests[0].request_type == "plan"
    assert session.requests[0].run_id == "child-run-1"
    assert session.requests[0].actor_principal_id is None
    assert result["text"] == "done"
    await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ask", "plan", "agent"])
async def test_todo_request_modes_map_to_request_type(mode: str) -> None:
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    handler = AgentSessionTaskHandler(lambda flow_id: agent_for(session))
    await run(handler, todo(request_mode=mode))
    assert session.requests[0].request_type == mode
    await handler.aclose()


@pytest.mark.asyncio
async def test_todo_without_request_mode_keeps_the_agent_default() -> None:
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    handler = AgentSessionTaskHandler(lambda flow_id: agent_for(session))
    await run(handler, todo(request_mode=""))
    assert session.requests[0].request_type is None
    await handler.aclose()


@pytest.mark.asyncio
async def test_todo_run_options_are_applied_to_the_chat_request() -> None:
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    handler = AgentSessionTaskHandler(lambda flow_id: agent_for(session))
    options = {
        "reasoning": True,
        "thinking_effort": "high",
        "model": " gpt-x ",
        "internet_search": True,
        "knowledge_scopes": ["kb-1"],
        "knowledge_docs": [],
    }
    # The backend flattens the options onto command_payload itself (no run_options sub-object).
    command: dict[str, object] = {
        "schema_version": 1,
        "prompt": "整理会议纪要",
        "request_mode": "agent",
        "flow_id": "flow-1",
    }
    command.update(options)
    await run(handler, todo(command_payload=command))
    request = session.requests[0]
    assert request.reasoning_enabled is True
    assert request.thinking_effort == "high"
    assert request.model_key == "gpt-x"
    assert request.internet_search is True
    assert request.knowledge_scopes == ["kb-1"]
    assert request.knowledge_docs is None
    wire = request.to_wire()
    assert wire["thinking_effort"] == "high"
    assert wire["model"] == "gpt-x"
    await handler.aclose()


@pytest.mark.asyncio
async def test_todo_run_options_ignore_invalid_values() -> None:
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    handler = AgentSessionTaskHandler(lambda flow_id: agent_for(session))
    options = {
        "reasoning": "yes",
        "thinking_effort": "extreme",
        "model": "  ",
        "internet_search": 1,
    }
    await run(handler, todo(command_payload=options))
    request = session.requests[0]
    assert request.reasoning_enabled is None
    assert request.thinking_effort is None
    assert request.model_key is None
    assert request.internet_search is None
    await handler.aclose()


@pytest.mark.asyncio
async def test_todo_run_options_drop_a_custom_model() -> None:
    """A custom model may need the user's desktop tunnel; a background Worker keeps the default."""
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    handler = AgentSessionTaskHandler(lambda flow_id: agent_for(session))
    await run(handler, todo(command_payload={"model": "custom:abc123", "reasoning": True}))
    request = session.requests[0]
    assert request.model_key is None
    assert "model" not in request.to_wire()
    assert request.reasoning_enabled is True
    await handler.aclose()


def test_todo_run_options_are_parsed_from_the_payload() -> None:
    # The options ride as top-level keys of the dispatch, next to the other dispatch fields.
    task = todo(
        command_payload={
            "schema_version": 1,
            "prompt": "整理会议纪要",
            "request_mode": "agent",
            "reasoning": True,
            "model": "gpt-x",
            "knowledge_scopes": ["kb-1", ""],
            "knowledge_docs": "doc-1",
        }
    )
    # Blank scope entries and a string where a list is expected are both dropped; dispatch
    # fields that are not run options are ignored.
    assert task.run_options == {"reasoning": True, "model": "gpt-x"}
    assert todo().run_options == {}
    assert todo(command_payload={"prompt": "x"}).run_options == {}
    assert todo(
        command_payload={"internet_search": False, "knowledge_docs": ["doc-1"]}
    ).run_options == {"internet_search": False, "knowledge_docs": ["doc-1"]}


@pytest.mark.asyncio
async def test_todo_rejects_an_unsupported_request_mode_before_any_stream() -> None:
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    handler = AgentSessionTaskHandler(lambda flow_id: agent_for(session))
    with pytest.raises(ConfigurationError, match="request_mode"):
        await handler.execute(todo(request_mode="command"), noop_progress)
    assert session.requests == []
    await handler.aclose()


@pytest.mark.asyncio
async def test_todo_without_child_session_uses_the_dispatch_session() -> None:
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    agent = agent_for(session)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    await run(handler, todo(child_session_id="", session_id="dispatcher-session"))
    assert OPENED == ["dispatcher-session"]
    await handler.aclose()


@pytest.mark.asyncio
async def test_cross_flow_todo_is_refused_before_creating_a_session() -> None:
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    factory_calls: list[str] = []

    def factory(flow_id: str) -> SimpleNamespace:
        factory_calls.append(flow_id)
        return agent_for(session)

    handler = AgentSessionTaskHandler(factory, bound_flow_id="flow-1")
    with pytest.raises(ConfigurationError, match="cross-flow todo execution is not supported"):
        await handler.execute(todo(flow_id="flow-2"), noop_progress)
    assert factory_calls == []
    assert session.requests == []
    await run(handler, todo(flow_id="flow-1"))
    assert len(factory_calls) == 1
    await handler.aclose()


@pytest.mark.asyncio
async def test_unbound_worker_does_not_guard_cross_flow_todos() -> None:
    """Without a configured default flow there is no binding to compare against."""
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    handler = AgentSessionTaskHandler(lambda flow_id: agent_for(session))
    result = await run(handler, todo(flow_id="flow-9"))
    assert result["text"] == "ok"
    await handler.aclose()


@pytest.mark.asyncio
async def test_unresolved_server_default_binding_does_not_block_a_todo_with_flow_id() -> None:
    """SERVER_DEFAULT is bound to the platform default flow once it resolves;
    when /config is unreachable the todo still runs on its own flow_id."""

    def factory(flow_id: str) -> SimpleNamespace:
        agent = agent_for(
            ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
        )

        async def resolve_flow_id() -> str:
            raise ConnectionError("gateway down")

        agent.resolve_flow_id = resolve_flow_id
        return agent

    handler = AgentSessionTaskHandler(
        factory, default_flow_id=SERVER_DEFAULT_FLOW, bound_flow_id=SERVER_DEFAULT_FLOW
    )
    result = await run(handler, todo(flow_id="flow-9"))
    assert result["text"] == "ok"
    await handler.aclose()


@pytest.mark.asyncio
async def test_server_default_binding_guards_cross_flow_todos() -> None:
    def factory(flow_id: str) -> SimpleNamespace:
        agent = agent_for(
            ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
        )

        async def resolve_flow_id() -> str:
            return "flow-1"

        agent.resolve_flow_id = resolve_flow_id
        return agent

    handler = AgentSessionTaskHandler(
        factory, default_flow_id=SERVER_DEFAULT_FLOW, bound_flow_id=SERVER_DEFAULT_FLOW
    )
    with pytest.raises(ConfigurationError, match="does not match the worker's bound flow"):
        await handler.execute(todo(flow_id="flow-2"), noop_progress)
    await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("probe_result", "expected"),
    [(True, "principal-source"), (False, None), (None, None)],
)
async def test_actor_principal_is_forwarded_only_on_a_positive_same_owner_probe(
    probe_result: bool | None, expected: str | None
) -> None:
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    probed: list[str] = []

    async def probe(task: TaskDispatch) -> bool | None:
        probed.append(task.task_id)
        return probe_result

    handler = AgentSessionTaskHandler(
        lambda flow_id: agent_for(session),
        session_principal_id=lambda: "principal-worker",
        same_owner_probe=probe,
    )
    await run(handler, todo())
    assert probed == ["todo-1"]
    assert session.requests[0].actor_principal_id == expected
    assert session.requests[0].principal_id is None
    await handler.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"source_principal_type": "user"},
        {"source_principal_type": ""},
        {"source_principal_id": ""},
        {"source_principal_id": "principal-self"},
    ],
)
async def test_non_agent_or_self_sources_never_probe_or_forward(overrides: dict[str, Any]) -> None:
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])
    probed: list[str] = []

    def probe(task: TaskDispatch) -> bool:
        probed.append(task.task_id)
        return True

    handler = AgentSessionTaskHandler(
        lambda flow_id: agent_for(session),
        session_principal_id=lambda: "principal-self",
        same_owner_probe=probe,
    )
    await run(handler, todo(**overrides))
    assert probed == []
    assert session.requests[0].actor_principal_id is None
    await handler.aclose()


@pytest.mark.asyncio
async def test_probe_failure_does_not_block_the_todo() -> None:
    session = ScriptedSession([event("message", chunk="ok"), event("close", reason="done")])

    async def probe(task: TaskDispatch) -> bool:
        raise ConnectionError("gateway down")

    handler = AgentSessionTaskHandler(lambda flow_id: agent_for(session), same_owner_probe=probe)
    result = await run(handler, todo())
    assert result["text"] == "ok"
    assert session.requests[0].actor_principal_id is None
    await handler.aclose()
