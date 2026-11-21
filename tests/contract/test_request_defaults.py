from __future__ import annotations

import pytest

from taiyiagent.defaults import ImageGeneration, RequestDefaults
from taiyiagent.errors import ConfigurationError
from taiyiagent.models import ChatRequest, RunContext, normalize_relation_sessions


def test_defaults_fill_chat_types_and_explicit_auto_loop_off() -> None:
    request = ChatRequest(input_value="hello")
    RequestDefaults().apply_to(request)

    wire = request.to_wire()
    assert wire["input_type"] == "chat"
    assert wire["output_type"] == "chat"
    assert wire["agent_auto_loop_enabled"] is False
    assert "image_generation_enabled" not in wire
    assert "model" not in wire
    assert "relation_sessions" not in wire


def test_defaults_never_override_explicit_values() -> None:
    defaults = RequestDefaults(
        request_type="plan",
        input_type="voice",
        output_type="voice",
        model="default-model",
        reasoning=True,
        internet_search=True,
        knowledge_scopes=["scope-a"],
        knowledge_docs=["doc-a"],
        auto_loop_enabled=True,
        auto_loop_max_rounds=4,
        image_generation=ImageGeneration.ON,
        group_id="group-default",
        relation_sessions=("s-default",),
        agent_app_id="app-default",
        agent_app_owner_id="owner-default",
        client_context_dir="/default",
        long_term_memory_enabled=True,
        cross_session_memory_enabled=True,
    )
    request = ChatRequest(
        input_value="hello",
        request_type="ask",
        input_type="chat",
        output_type="chat",
        model="explicit-model",
        reasoning=False,
        internet_search=False,
        knowledge_scopes=["scope-explicit"],
        knowledge_docs=["doc-explicit"],
        agent_auto_loop_enabled=False,
        agent_auto_loop_max_rounds=1,
        image_generation_enabled=False,
        group_id="group-explicit",
        relation_sessions=["s-explicit"],
        agent_app_id="app-explicit",
        agent_app_owner_id="owner-explicit",
        client_context_dir="/explicit",
        long_term_memory_enabled=False,
        cross_session_memory_enabled=False,
    )
    defaults.apply_to(request)

    wire = request.to_wire()
    assert wire["request_type"] == "ask"
    assert wire["model"] == "explicit-model"
    assert wire["reasoning"] is False
    assert wire["internet_search"] is False
    assert wire["knowledge_scopes"] == ["scope-explicit"]
    assert wire["knowledge_docs"] == ["doc-explicit"]
    assert wire["agent_auto_loop_enabled"] is False
    assert wire["agent_auto_loop_max_rounds"] == 1
    assert wire["image_generation_enabled"] is False
    assert wire["group_id"] == "group-explicit"
    assert wire["relation_sessions"] == ["s-explicit"]
    assert wire["agent_app_id"] == "app-explicit"
    assert wire["agent_app_owner_id"] == "owner-explicit"
    assert wire["client_context_dir"] == "/explicit"
    assert wire["long_term_memory_enabled"] is False
    assert wire["cross_session_memory_enabled"] is False


def test_defaults_fill_unset_fields_and_image_modes() -> None:
    defaults = RequestDefaults(
        request_type="agent",
        model="model-a",
        reasoning=True,
        internet_search=False,
        knowledge_scopes=["scope"],
        knowledge_docs=["doc"],
        auto_loop_enabled=True,
        auto_loop_max_rounds=3,
        image_generation=ImageGeneration.OFF,
        group_id="group-1",
        relation_sessions=("s-1", "s-2"),
        agent_app_id="app-1",
        agent_app_owner_id="owner-1",
        client_context_dir="/context",
        long_term_memory_enabled=True,
        cross_session_memory_enabled=False,
    )
    request = ChatRequest(input_value="hello")
    defaults.apply_to(request)

    wire = request.to_wire()
    assert wire["request_type"] == "agent"
    assert wire["model"] == "model-a"
    assert wire["reasoning"] is True
    assert wire["internet_search"] is False
    assert wire["knowledge_scopes"] == ["scope"]
    assert wire["knowledge_docs"] == ["doc"]
    assert wire["agent_auto_loop_enabled"] is True
    assert wire["agent_auto_loop_max_rounds"] == 3
    assert wire["image_generation_enabled"] is False
    assert wire["group_id"] == "group-1"
    assert wire["relation_sessions"] == ["s-1", "s-2"]
    assert wire["agent_app_id"] == "app-1"
    assert wire["agent_app_owner_id"] == "owner-1"
    assert wire["client_context_dir"] == "/context"
    assert wire["long_term_memory_enabled"] is True
    assert wire["cross_session_memory_enabled"] is False

    on_request = ChatRequest(input_value="hello")
    RequestDefaults(image_generation=ImageGeneration.ON).apply_to(on_request)
    assert on_request.to_wire()["image_generation_enabled"] is True


def test_defaults_knowledge_values_are_deep_copied() -> None:
    scopes = ["scope-a"]
    defaults = RequestDefaults(knowledge_scopes=scopes)
    request = ChatRequest(input_value="hello")
    defaults.apply_to(request)
    assert isinstance(request.knowledge_scopes, list)
    request.knowledge_scopes.append("scope-b")
    assert scopes == ["scope-a"]
    assert defaults.knowledge_scopes == ["scope-a"]


def test_relation_sessions_session_api_normalizes() -> None:
    assert normalize_relation_sessions(None) is None
    assert normalize_relation_sessions([]) is None
    assert normalize_relation_sessions(["  ", ""]) is None
    assert normalize_relation_sessions([" s-1 ", "s-1", "s-2"]) == ["s-1", "s-2"]
    assert normalize_relation_sessions(["1", "2", "3", "4", "5", "6", "7"]) == [
        "1",
        "2",
        "3",
        "4",
        "5",
    ]
    request = ChatRequest(input_value="hello", relation_sessions=[" s-1 ", "s-1", " "])
    assert request.relation_sessions == ["s-1"]
    assert (
        ChatRequest(input_value="hello", relation_sessions=[]).to_wire().get("relation_sessions")
        is None
    )


def test_relation_sessions_config_defaults_fail_fast() -> None:
    with pytest.raises(ConfigurationError, match="blank"):
        RequestDefaults(relation_sessions=("s-1", "  "))
    with pytest.raises(ConfigurationError, match="at most 5"):
        RequestDefaults(relation_sessions=("1", "2", "3", "4", "5", "6"))
    defaults = RequestDefaults(relation_sessions=(" s-1 ", "s-1", "s-2"))
    assert defaults.relation_sessions == ("s-1", "s-2")


def test_defaults_validate_types_and_rounds() -> None:
    with pytest.raises(ConfigurationError):
        RequestDefaults(input_type=" ")
    with pytest.raises(ConfigurationError):
        RequestDefaults(output_type="")
    with pytest.raises(ConfigurationError):
        RequestDefaults(auto_loop_max_rounds=-1)


def test_copy_options_from_covers_request_options_only() -> None:
    source = ChatRequest(
        input_value="original",
        session_id="session-source",
        run_id="run-source",
        client_id="client-source",
        device_id="device-source",
        client_type="web",
        request_type="plan",
        input_type="chat",
        output_type="chat",
        model="model-a",
        reasoning=True,
        internet_search=True,
        knowledge_scopes=["scope"],
        knowledge_docs=["doc"],
        agent_auto_loop_enabled=True,
        agent_auto_loop_max_rounds=2,
        image_generation_enabled=True,
        group_id="group-1",
        relation_sessions=["s-1"],
        client_instructions={"merged": "policy"},
        agent_app_id="app-1",
        agent_app_owner_id="owner-1",
        client_context_dir="/context",
        long_term_memory_enabled=True,
        cross_session_memory_enabled=True,
        runtime_strategy="hermes",
        command_execution_target="client",
        max_iterations=5,
        agent_continue_windows=2,
        agent_inputs={"key": "value"},
        master_flow_id="master",
        output_component="component",
    )
    target = ChatRequest(input_value="new", session_id="session-target")
    target.copy_options_from(source)

    assert target.input_value == "new"
    assert target.session_id == "session-target"
    assert target.run_id is None
    assert target.client_id is None
    assert target.device_id is None
    assert target.client_type == "web"
    assert target.request_type == "plan"
    assert target.model_key == "model-a"
    assert target.reasoning_enabled is True
    assert target.knowledge_scopes == ["scope"]
    assert target.agent_auto_loop_enabled is True
    assert target.agent_auto_loop_max_rounds == 2
    assert target.image_generation_enabled is True
    assert target.group_id == "group-1"
    assert target.relation_sessions == ["s-1"]
    assert target.client_instructions == {"merged": "policy"}
    assert target.agent_app_id == "app-1"
    assert target.agent_app_owner_id == "owner-1"
    assert target.client_context_dir == "/context"
    assert target.long_term_memory_enabled is True
    assert target.cross_session_memory_enabled is True
    assert target.runtime_strategy == "hermes"
    assert target.command_execution_target == "client"
    assert target.max_iterations == 5
    assert target.agent_continue_windows == 2
    assert target.agent_inputs == {"key": "value"}
    assert target.master_flow_id == "master"
    assert target.output_component == "component"

    assert isinstance(target.client_instructions, dict)
    target.client_instructions["merged"] = "tampered"
    assert source.client_instructions == {"merged": "policy"}


def test_run_context_begin_captures_options_snapshot() -> None:
    context = RunContext()
    request = ChatRequest(
        input_value="hello",
        model="model-a",
        client_type="device",
        relation_sessions=["s-1"],
        agent_auto_loop_enabled=True,
    )
    context.begin(request)

    snapshot = context.options_snapshot
    assert snapshot is not None
    assert snapshot.model_key == "model-a"
    assert snapshot.client_type == "device"
    assert snapshot.relation_sessions == ["s-1"]
    assert snapshot.agent_auto_loop_enabled is True
    assert snapshot.input_value is None
    assert snapshot.run_id is None

    request.model_key = "mutated"
    assert snapshot.model_key == "model-a"
