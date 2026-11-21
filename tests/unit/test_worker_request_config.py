from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from taiyiagent.defaults import ImageGeneration, RequestDefaults
from taiyiagent.errors import ConfigurationError
from taiyiagent.models import ChatRequest, StreamEvent
from taiyiagent.worker.cli import build_worker
from taiyiagent.worker.config import WorkerConfig, WorkerRequestConfig

YAML_BASE = """
base-url: https://taiyi.test
auth:
  type: api_key
  token-secret: TEST_TOKEN
identity:
  worker-id: worker-1
  display-name: Worker
workspace: {workspace}
extensions:
  identity-validator: worker_request_test_extensions:validator
"""

YAML_REQUEST = """
request:
  request-type: agent
  input-type: chat
  output-type: chat
  model: model-a
  reasoning: true
  internet-search: false
  knowledge-scopes: [scope-a]
  knowledge-docs: [doc-a]
  auto-loop-enabled: true
  auto-loop-max-rounds: 3
  image-generation: "ON"
  group-id: group-1
  relation-sessions: [s-1, s-2]
  agent-app-id: app-1
  agent-app-owner-id: owner-1
  client-context-dir: /context
  long-term-memory-enabled: true
  cross-session-memory-enabled: false
  client-type: device
  instruction-directories: [{instructions}]
"""


@pytest.fixture(autouse=True)
def _extension_module() -> object:
    module = ModuleType("worker_request_test_extensions")
    module.validator = SimpleNamespace(validate=lambda *args: None)
    sys.modules[module.__name__] = module
    yield
    sys.modules.pop(module.__name__, None)


def load_yaml(tmp_path: Path, request_yaml: str = "") -> WorkerConfig:
    instructions = tmp_path / "instructions"
    instructions.mkdir(exist_ok=True)
    content = YAML_BASE.format(workspace=tmp_path / "workspace") + request_yaml.format(
        instructions=instructions
    )
    config_path = tmp_path / "worker.yml"
    config_path.write_text(content, encoding="utf-8")
    return WorkerConfig.load(config_path)


def test_yaml_request_defaults_match_constructor_layer(tmp_path: Path) -> None:
    config = load_yaml(tmp_path, YAML_REQUEST)
    request = config.request
    assert request.request_type == "agent"
    assert request.model == "model-a"
    assert request.reasoning is True
    assert request.internet_search is False
    assert request.knowledge_scopes == ("scope-a",)
    assert request.knowledge_docs == ("doc-a",)
    assert request.auto_loop_enabled is True
    assert request.auto_loop_max_rounds == 3
    assert request.image_generation is ImageGeneration.ON
    assert request.group_id == "group-1"
    assert request.relation_sessions == ("s-1", "s-2")
    assert request.agent_app_id == "app-1"
    assert request.agent_app_owner_id == "owner-1"
    assert request.client_context_dir == "/context"
    assert request.long_term_memory_enabled is True
    assert request.cross_session_memory_enabled is False
    assert request.client_type == "device"
    assert request.instruction_directories == (tmp_path / "instructions",)

    constructor_defaults = RequestDefaults(
        request_type="agent",
        model="model-a",
        reasoning=True,
        internet_search=False,
        knowledge_scopes=["scope-a"],
        knowledge_docs=["doc-a"],
        auto_loop_enabled=True,
        auto_loop_max_rounds=3,
        image_generation=ImageGeneration.ON,
        group_id="group-1",
        relation_sessions=("s-1", "s-2"),
        agent_app_id="app-1",
        agent_app_owner_id="owner-1",
        client_context_dir="/context",
        long_term_memory_enabled=True,
        cross_session_memory_enabled=False,
    )
    from_yaml = ChatRequest(input_value="hello")
    from_constructor = ChatRequest(input_value="hello")
    request.create_defaults().apply_to(from_yaml)
    constructor_defaults.apply_to(from_constructor)
    assert from_yaml.to_wire() == from_constructor.to_wire()


def test_yaml_request_defaults_are_opt_in(tmp_path: Path) -> None:
    config = load_yaml(tmp_path)
    assert config.request == WorkerRequestConfig()
    defaults = config.request.create_defaults()
    request = ChatRequest(input_value="hello")
    defaults.apply_to(request)
    wire = request.to_wire()
    assert wire["input_type"] == "chat"
    assert wire["output_type"] == "chat"
    assert wire["agent_auto_loop_enabled"] is False
    assert "image_generation_enabled" not in wire
    assert "model" not in wire


@pytest.mark.parametrize(
    ("fragment", "message"),
    [
        ("request:\n  relation-sessions: [s-1, ' ']\n", "blank"),
        ("request:\n  relation-sessions: [a, b, c, d, e, f]\n", "at most 5"),
        ("request:\n  image-generation: sometimes\n", "image-generation"),
        ("request:\n  request-type: shout\n", "request-type"),
        ("request:\n  client-type: phone\n", "client-type"),
        ("request:\n  auto-loop-max-rounds: -1\n", "auto-loop-max-rounds"),
        ("request:\n  input-type: ' '\n", "blank"),
    ],
)
def test_yaml_request_invalid_values_fail_fast(tmp_path: Path, fragment: str, message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        load_yaml(tmp_path, fragment)


async def test_worker_dispatch_carries_request_defaults(tmp_path: Path) -> None:
    instructions = tmp_path / "instructions"
    instructions.mkdir()
    (instructions / "AGENTS.md").write_text("worker policy", encoding="utf-8")
    config = load_yaml(tmp_path, YAML_REQUEST)
    worker = build_worker(config, {"TEST_TOKEN": "secret-token"})
    agent = worker._new_agent("flow-a")
    requests: list[ChatRequest] = []

    async def events(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        requests.append(request.model_copy(deep=True))
        yield StreamEvent(event="close", data={"reason": "done"})

    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return events(request)

    agent._open_stream = open_stream  # type: ignore[method-assign]
    try:
        assert agent.client_type == "device"
        assert agent.instruction_directories == (instructions,)
        assert agent.request_defaults.model == "model-a"
        session = agent.session("session-1")
        await session.chat("task input").wait(1)
        wire = requests[0].to_wire()
        assert wire["model"] == "model-a"
        assert wire["group_id"] == "group-1"
        assert wire["relation_sessions"] == ["s-1", "s-2"]
        assert wire["client_type"] == "device"
        assert wire["agent_auto_loop_enabled"] is True
    finally:
        await agent.aclose()
        await worker.aclose()
