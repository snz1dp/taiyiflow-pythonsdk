import json
from pathlib import Path

import httpx
import pytest
import respx

from taiyiagent import ChatRequest, StreamProtocol, TaiyiAgent, environment
from taiyiagent.errors import ConfigurationError

BASE = "https://example.test"


def make_agent(tmp_path: Path, **kwargs) -> TaiyiAgent:
    options = {
        "base_url": BASE,
        "api_key": "secret",
        "stream_protocol": StreamProtocol.SSE,
        "identity_path": tmp_path / "client-id",
        "enable_builtin_tools": False,
    }
    options.update(kwargs)
    return TaiyiAgent(**options)


def test_build_environment_hint_matches_electron_format() -> None:
    hint = environment.build_environment_hint(None, "")
    assert hint == (
        "<taiyiflow_environment>\n"
        f"操作系统: {environment._goos()}\n"
        f"CPU架构: {environment._goarch()}\n"
        "工作目录: (未设置)\n"
        "执行目标: client\n"
        "</taiyiflow_environment>"
    )
    assert environment.build_environment_hint("/work/dir", "node v20.19.4").endswith(
        "工作目录: /work/dir\n执行目标: client\n可用工具: node v20.19.4\n</taiyiflow_environment>"
    )
    for kind in ("assistant", "agentbot", "text"):
        assert environment.build_environment_hint("/work/dir", "", kind).endswith(
            f"工作目录: /work/dir\n执行目标: client\n客户端类型: {kind}\n</taiyiflow_environment>"
        )


def test_detect_runtime_tools_uses_first_candidate_and_first_line(monkeypatch) -> None:
    monkeypatch.setattr(environment.shutil, "which", lambda name: f"/bin/{name}" if name else None)

    class Completed:
        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

    def fake_run(args, **kwargs) -> Completed:
        if args[0] == "/bin/python3":
            raise environment.subprocess.TimeoutExpired(args, kwargs["timeout"])
        return Completed("15.1.0\nextra\n")

    monkeypatch.setattr(environment.subprocess, "run", fake_run)
    assert environment.detect_runtime_tools_inline() == (
        "node 15.1.0, python 15.1.0, rg 15.1.0, uv 15.1.0"
    )


@pytest.mark.asyncio
@respx.mock
async def test_start_request_carries_environment_hint_and_overrides_caller_key(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(environment, "_runtime_tools_cache", None)
    monkeypatch.setattr(
        environment, "detect_runtime_tools_inline", lambda: "node v20.19.4, rg ripgrep 15.1.0"
    )
    run_route = respx.post(BASE + "/api/v1/run/flow/stream").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content='data: {"event":"close","data":{}}\n\n',
        )
    )
    agent = make_agent(tmp_path, flow_id="flow", client_kind="assistant")
    try:
        session = agent.session("session-1")
        request = ChatRequest(
            input_value="hello",
            session_id="session-1",
            tweaks={"custom": {"a": 1}, environment.ENVIRONMENT_TWEAK_KEY: "caller"},
        )
        events = [event async for event in session.chat(request)]
        assert events[-1].event == "close"
    finally:
        await agent.aclose()
    tweaks = json.loads(run_route.calls[0].request.content)["tweaks"]
    assert tweaks["custom"] == {"a": 1}
    assert tweaks[environment.ENVIRONMENT_TWEAK_KEY] == (
        "<taiyiflow_environment>\n"
        f"操作系统: {environment._goos()}\n"
        f"CPU架构: {environment._goarch()}\n"
        f"工作目录: {agent.workspace_for('flow', 'session-1')}\n"
        "执行目标: client\n"
        "客户端类型: assistant\n"
        "可用工具: node v20.19.4, rg ripgrep 15.1.0\n"
        "</taiyiflow_environment>"
    )


def test_unsupported_client_kind_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="Unsupported client_kind"):
        make_agent(tmp_path, flow_id="flow", client_kind="desktop")
