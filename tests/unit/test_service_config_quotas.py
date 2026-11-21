from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from taiyiagent import TaiyiAgent
from taiyiagent.errors import ApiError
from taiyiagent.models import ChatRequest, StreamProtocol
from taiyiagent.transport.config import FlowMetadata, ServiceConfig

BASE = "https://example.test"


def make_agent(tmp_path: Path, **kwargs: object) -> TaiyiAgent:
    options: dict[str, object] = {
        "base_url": BASE,
        "flow_id": "flow-id",
        "api_key": "secret",
        "stream_protocol": StreamProtocol.SSE,
        "identity_path": tmp_path / "client-id",
    }
    options.update(kwargs)
    return TaiyiAgent(**options)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({}, None),
        ({"max_parallelism_subtask": None}, None),
        ({"max_parallelism_subtask": "4"}, None),
        ({"max_parallelism_subtask": True}, None),
        ({"max_parallelism_subtask": -1}, None),
        ({"max_parallelism_subtask": 0}, 0),
        ({"max_parallelism_subtask": 4}, 4),
        ({"max_parallelism_subtask": 32}, 32),
        ({"max_parallelism_subtask": 100}, 32),
    ],
)
def test_max_parallelism_subtask(raw: dict[str, object], expected: int | None) -> None:
    assert ServiceConfig(raw).max_parallelism_subtask() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({}, 3),
        ({"client_max_session_concurrency": None}, 3),
        ({"client_max_session_concurrency": "5"}, 3),
        ({"client_max_session_concurrency": True}, 3),
        ({"client_max_session_concurrency": 0}, 0),
        ({"client_max_session_concurrency": 5}, 5),
        ({"client_max_session_concurrency": -1}, -1),
        ({"client_max_session_concurrency": -7}, -7),
    ],
)
def test_client_max_session_concurrency(raw: dict[str, object], expected: int) -> None:
    assert ServiceConfig(raw).client_max_session_concurrency() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({}, None),
        ({"agent_auto_loop_max_rounds": None}, None),
        ({"agent_auto_loop_max_rounds": "3"}, None),
        ({"agent_auto_loop_max_rounds": True}, None),
        ({"agent_auto_loop_max_rounds": -1}, None),
        ({"agent_auto_loop_max_rounds": 0}, 0),
        ({"agent_auto_loop_max_rounds": 3}, 3),
    ],
)
def test_agent_auto_loop_max_rounds(raw: dict[str, object], expected: int | None) -> None:
    assert ServiceConfig(raw).agent_auto_loop_max_rounds() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({}, None),
        ({"max_input_tokens": 0}, None),
        ({"max_input_tokens": -5}, None),
        ({"max_input_tokens": "200000"}, None),
        ({"max_input_tokens": True}, None),
        ({"max_input_tokens": 200000}, 200000),
    ],
)
def test_max_input_tokens(raw: dict[str, object], expected: int | None) -> None:
    assert ServiceConfig(raw).max_input_tokens() == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({}, False),
        ({"ontology": True}, True),
        ({"ontology": False}, False),
        ({"ontology": "true"}, False),
        ({"ontology": 1}, False),
        ({"ontology": None}, False),
    ],
)
def test_ontology_strict_boolean(raw: dict[str, object], expected: bool) -> None:
    assert ServiceConfig(raw).ontology() is expected


def test_flow_metadata_features_tolerant() -> None:
    metadata = FlowMetadata(
        {"features": ["graph_search", "ontology", 3, None], "unknown_key": {"a": 1}}
    )
    assert metadata.features == ("graph_search", "ontology")
    assert metadata.supports("graph_search")
    assert metadata.supports("ontology")
    assert not metadata.supports("missing")
    assert metadata.additional_properties["unknown_key"] == {"a": 1}
    assert FlowMetadata({"features": "graph_search"}).features == ()
    assert FlowMetadata({}).features == ()


@respx.mock
async def test_service_config_success_cached_permanently(tmp_path: Path) -> None:
    route = respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"default_flow_id": "flow-id"})
    )
    agent = make_agent(tmp_path)
    first = await agent.get_service_config()
    second = await agent.get_service_config()
    assert first is second
    assert route.call_count == 1
    await agent.aclose()


@respx.mock
async def test_service_config_failure_negative_cached(tmp_path: Path) -> None:
    route = respx.get(BASE + "/api/v1/config").mock(return_value=httpx.Response(500))
    agent = make_agent(tmp_path)
    with pytest.raises(ApiError):
        await agent.get_service_config()
    with pytest.raises(ApiError):
        await agent.get_service_config()
    assert route.call_count == 1
    await agent.aclose()


@respx.mock
async def test_service_config_failure_retries_after_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("taiyiagent.agent.SERVICE_CONFIG_NEGATIVE_CACHE_SECONDS", 0.0)
    route = respx.get(BASE + "/api/v1/config").mock(
        side_effect=[
            httpx.Response(500),
            httpx.Response(200, json={"default_flow_id": "flow-id"}),
        ]
    )
    agent = make_agent(tmp_path)
    with pytest.raises(ApiError):
        await agent.get_service_config()
    config = await agent.get_service_config()
    assert config.default_flow_id() == "flow-id"
    assert route.call_count == 2
    await agent.aclose()


@respx.mock
async def test_service_config_refresh_bypasses_cache(tmp_path: Path) -> None:
    route = respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"default_flow_id": "flow-id"})
    )
    agent = make_agent(tmp_path)
    await agent.get_service_config()
    await agent.get_service_config(refresh=True)
    assert route.call_count == 2
    await agent.aclose()


@respx.mock
async def test_auto_loop_rounds_fill_from_server(tmp_path: Path) -> None:
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"agent_auto_loop_max_rounds": 7})
    )
    agent = make_agent(tmp_path, enable_builtin_tools=False)
    session = agent.session("session-1")
    request = ChatRequest(
        input_value="hello",
        session_id="session-1",
        execution_mode="start",
        agent_auto_loop_enabled=True,
    )
    await agent._prepare_tool_supply(session, request)
    assert request.agent_auto_loop_max_rounds == 7
    await agent.aclose()


@respx.mock
async def test_auto_loop_rounds_explicit_value_wins(tmp_path: Path) -> None:
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"agent_auto_loop_max_rounds": 7})
    )
    agent = make_agent(tmp_path, enable_builtin_tools=False)
    session = agent.session("session-1")
    request = ChatRequest(
        input_value="hello",
        session_id="session-1",
        execution_mode="start",
        agent_auto_loop_enabled=True,
        agent_auto_loop_max_rounds=2,
    )
    await agent._prepare_tool_supply(session, request)
    assert request.agent_auto_loop_max_rounds == 2
    await agent.aclose()


@respx.mock
async def test_auto_loop_rounds_unset_when_disabled(tmp_path: Path) -> None:
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"agent_auto_loop_max_rounds": 7})
    )
    agent = make_agent(tmp_path, enable_builtin_tools=False)
    session = agent.session("session-1")
    request = ChatRequest(input_value="hello", session_id="session-1", execution_mode="start")
    await agent._prepare_tool_supply(session, request)
    assert request.agent_auto_loop_max_rounds is None
    await agent.aclose()


@respx.mock
async def test_auto_loop_rounds_config_failure_does_not_block(tmp_path: Path) -> None:
    respx.get(BASE + "/api/v1/config").mock(return_value=httpx.Response(500))
    agent = make_agent(tmp_path, enable_builtin_tools=False)
    session = agent.session("session-1")
    request = ChatRequest(
        input_value="hello",
        session_id="session-1",
        execution_mode="start",
        agent_auto_loop_enabled=True,
    )
    await agent._prepare_tool_supply(session, request)
    assert request.agent_auto_loop_max_rounds is None
    await agent.aclose()
