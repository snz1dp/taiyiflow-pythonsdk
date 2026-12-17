from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from taiyiagent import ChatRequest, TaiyiAgent
from taiyiagent.instructions import (
    MAX_FILE_SIZE,
    MAX_TOTAL_SIZE,
    load_client_instructions,
    merge_client_instructions,
)
from taiyiagent.models import StreamProtocol

BASE = "https://example.test"


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_merge_returns_the_text_when_nothing_precedes_it(tmp_path: Path) -> None:
    assert merge_client_instructions(None, "hint") == "hint"
    assert merge_client_instructions("", "hint") == "hint"
    assert merge_client_instructions("  \n", "hint") == "hint"


def test_merge_appends_to_plain_text_and_to_the_package() -> None:
    assert merge_client_instructions("policy", "hint") == "policy\n\nhint"
    header = "[Instructions from AGENTS.md]"
    package = {"layers": [{"filePath": "AGENTS.md"}], "merged": f"{header}\npolicy"}
    merged = merge_client_instructions(package, "hint")
    assert merged["layers"] == package["layers"]
    assert merged["merged"] == f"{header}\npolicy\n\nhint"
    assert package["merged"].endswith("policy")
    assert merge_client_instructions({"layers": []}, "hint") == {"layers": [], "merged": "hint"}


def test_merge_leaves_an_unexpected_shape_untouched() -> None:
    assert merge_client_instructions(["unexpected"], "hint") == ["unexpected"]


@pytest.mark.asyncio
@respx.mock
async def test_agent_sends_extra_instructions_as_client_instructions(tmp_path: Path) -> None:
    respx.get(BASE + "/api/v1/run/flow/metadata").mock(
        return_value=httpx.Response(200, json={"id": "flow", "features": []})
    )
    agent = TaiyiAgent(
        base_url=BASE,
        api_key="secret",
        stream_protocol=StreamProtocol.SSE,
        identity_path=tmp_path / "client-id",
        enable_builtin_tools=False,
        flow_id="flow",
    )
    session = agent.session("session-1")
    try:
        plain = ChatRequest(input_value="hello", session_id="session-1")
        await agent._prepare_tool_supply(session, plain)
        assert plain.client_instructions is None

        agent.extra_client_instructions = "deliver hint"
        hinted = ChatRequest(input_value="hello", session_id="session-1")
        await agent._prepare_tool_supply(session, hinted)
        assert hinted.client_instructions == "deliver hint"
        assert hinted.input_value == "hello"
    finally:
        await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_agent_appends_extra_instructions_after_instruction_files(tmp_path: Path) -> None:
    respx.get(BASE + "/api/v1/run/flow/metadata").mock(
        return_value=httpx.Response(200, json={"id": "flow", "features": []})
    )
    project = tmp_path / "project"
    write(project / "AGENTS.md", "agents policy")
    agent = TaiyiAgent(
        base_url=BASE,
        api_key="secret",
        stream_protocol=StreamProtocol.SSE,
        identity_path=tmp_path / "client-id",
        enable_builtin_tools=False,
        flow_id="flow",
        instruction_directories=[project],
    )
    agent.extra_client_instructions = "deliver hint"
    session = agent.session("session-1")
    try:
        request = ChatRequest(input_value="hello", session_id="session-1")
        await agent._prepare_tool_supply(session, request)
        package: Any = request.client_instructions
        assert [layer["filePath"] for layer in package["layers"]] == ["AGENTS.md"]
        assert package["merged"].endswith("agents policy\n\ndeliver hint")
    finally:
        await agent.aclose()


def test_loader_is_opt_in_and_returns_none_without_content(tmp_path: Path) -> None:
    assert load_client_instructions([]) is None
    assert load_client_instructions([tmp_path]) is None
    assert load_client_instructions([tmp_path / "missing"]) is None
    write(tmp_path / "CLAUDE.md", "   \n")
    assert load_client_instructions([tmp_path]) is None


def test_loader_discovers_known_files_and_local_variants(tmp_path: Path) -> None:
    write(tmp_path / "CLAUDE.md", "claude policy")
    write(tmp_path / "AGENTS.md", "agents policy")
    write(tmp_path / ".github/copilot-instructions.md", "copilot policy")
    write(tmp_path / "CLAUDE.local.md", "claude local")
    write(tmp_path / "AGENTS.local.md", "agents local")
    write(tmp_path / ".github/copilot-instructions.local.md", "copilot local")
    write(tmp_path / "README.md", "not an instruction file")

    package = load_client_instructions([tmp_path])
    assert package is not None
    layers = package["layers"]
    assert [(layer["filePath"], layer["scope"], layer["priority"]) for layer in layers] == [
        ("CLAUDE.md", "project", 20),
        ("AGENTS.md", "project", 20),
        (".github/copilot-instructions.md", "project", 20),
        ("CLAUDE.local.md", "local", 25),
        ("AGENTS.local.md", "local", 25),
        (".github/copilot-instructions.local.md", "local", 25),
    ]
    merged = package["merged"]
    assert "[Instructions from CLAUDE.md (project, priority 20)]\nclaude policy" in merged
    assert "[Instructions from AGENTS.local.md (local, priority 25)]\nagents local" in merged
    assert "not an instruction file" not in merged
    assert str(tmp_path) not in merged
    assert merged.index("claude policy") < merged.index("claude local")


def test_loader_orders_multiple_directories_by_priority_then_discovery(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    write(first / "AGENTS.md", "first agents")
    write(second / "CLAUDE.md", "second claude")
    write(second / "AGENTS.local.md", "second local")

    package = load_client_instructions([first, second])
    assert package is not None
    assert [layer["filePath"] for layer in package["layers"]] == [
        "AGENTS.md",
        "CLAUDE.md",
        "AGENTS.local.md",
    ]
    assert package["merged"].index("first agents") < package["merged"].index("second claude")


def test_loader_skips_oversized_single_file(tmp_path: Path) -> None:
    write(tmp_path / "CLAUDE.md", "a" * (MAX_FILE_SIZE + 1))
    write(tmp_path / "AGENTS.md", "small policy")

    package = load_client_instructions([tmp_path])
    assert package is not None
    assert [layer["filePath"] for layer in package["layers"]] == ["AGENTS.md"]


def test_loader_budget_drops_remaining_layers_without_slicing(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    chunk = "a" * 200_000
    for root in (first, second):
        write(root / "CLAUDE.md", chunk)
        write(root / "AGENTS.md", chunk)
        write(root / ".github/copilot-instructions.md", chunk)

    package = load_client_instructions([first, second])
    assert package is not None
    layers = package["layers"]
    assert len(layers) == 5
    assert sum(len(layer["content"]) for layer in layers) == 1_000_000
    assert MAX_TOTAL_SIZE < 1_200_000
    assert all(len(layer["content"]) == 200_000 for layer in layers)
    assert package["merged"].count("[Instructions from") == 5


def test_loader_budget_counts_characters_not_merged_headers(tmp_path: Path) -> None:
    content = "a" * 209_715
    for name in (
        "CLAUDE.md",
        "AGENTS.md",
        ".github/copilot-instructions.md",
        "CLAUDE.local.md",
        "AGENTS.local.md",
    ):
        write(tmp_path / name, content)

    package = load_client_instructions([tmp_path])
    assert package is not None
    assert len(package["layers"]) == 5
    assert sum(len(layer["content"]) for layer in package["layers"]) == MAX_TOTAL_SIZE - 1
    assert len(package["merged"]) > MAX_TOTAL_SIZE
