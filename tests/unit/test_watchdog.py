from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest
import respx

from taiyiagent import ChatRequest, SessionState, StreamEvent, TaiyiAgent, ToolResult
from taiyiagent.errors import ConfigurationError
from taiyiagent.plugins.manager import PluginManager
from taiyiagent.plugins.media import MediaUnderstandingPlugin
from taiyiagent.transport import RestClient
from taiyiagent.watchdog import StreamIdleWatchdog
from taiyiagent.worker import DigitalWorker, WorkerAuth, WorkerIdentity
from taiyiagent.worker.cli import build_worker
from taiyiagent.worker.config import WorkerConfig
from taiyiagent.worker.subtasks import SubtaskOrchestrator

BASE = "https://example.test"


def event(name: str, **data: object) -> StreamEvent:
    return StreamEvent(event=name, data=data)


def make_agent(tmp_path: Path, **kwargs: object) -> TaiyiAgent:
    options: dict[str, object] = {
        "base_url": BASE,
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
    factory: object,
    requests: list[ChatRequest],
) -> None:
    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        requests.append(request.model_copy(deep=True))
        return factory(request)  # type: ignore[operator]

    monkeypatch.setattr(agent, "_open_stream", open_stream)


async def initial_hold(request: ChatRequest) -> AsyncIterator[StreamEvent]:
    yield event("message", chunk="working", run_id="run-1", event_id="event-1")
    await asyncio.Event().wait()


async def complete(request: ChatRequest) -> AsyncIterator[StreamEvent]:
    yield event("close", run_finished=True)


@pytest.mark.parametrize(
    ("max_registered", "expected"),
    [(None, 1860.0), (1740.0, 1860.0), (3540.0, 3600.0), (3600.0, 3660.0)],
)
def test_derive_tool_timeout_formula(max_registered: float | None, expected: float) -> None:
    assert StreamIdleWatchdog.derive_tool_timeout(max_registered) == expected


def test_watchdog_rejects_invalid_periods() -> None:
    with pytest.raises(ValueError):
        StreamIdleWatchdog(-1, 60)
    with pytest.raises(ValueError):
        StreamIdleWatchdog(60, 0)


def test_plugin_manager_tracks_durations() -> None:
    manager = PluginManager()
    handler = lambda context, call: ToolResult.ok(call.id, "ok")  # noqa: E731
    manager.register("echo", handler, max_execution_time=10)
    manager.register("slow", handler, max_execution_time=100)
    assert manager.max_tool_execution_time() == 100
    manager.unregister("slow")
    assert manager.max_tool_execution_time() == 10
    manager.register("echo", handler)
    assert manager.max_tool_execution_time() is None
    with pytest.raises(ValueError):
        manager.register("bad", handler, max_execution_time=0)


def test_media_plugin_declares_durations() -> None:
    manager = PluginManager()
    MediaUnderstandingPlugin.register(manager, RestClient(BASE, api_key="key"))
    assert manager._tool_timeouts == {
        "document_unstructured": 1740.0,
        "image_understanding": 1740.0,
        "audio_understanding": 3540.0,
        "video_understanding": 3540.0,
    }
    assert manager.max_tool_execution_time() == 3540.0


def test_subtask_declares_duration() -> None:
    plugins = PluginManager()
    SubtaskOrchestrator(RestClient(BASE, api_key="key"), plugins)
    assert plugins._tool_timeouts["run_subtask"] == 3600.0
    custom = PluginManager()
    SubtaskOrchestrator(RestClient(BASE, api_key="key"), custom, timeout=120)
    assert custom._tool_timeouts["run_subtask"] == 120.0


async def test_explicit_timeout_only_overrides_when_larger(tmp_path: Path) -> None:
    agent = make_agent(tmp_path)
    agent.register_tool(
        "subtask", lambda context, call: ToolResult.ok(call.id, "ok"), max_execution_time=3600
    )
    assert agent._new_stream_watchdog()._tool_timeout == 3660.0
    smaller = make_agent(tmp_path / "smaller", tool_execution_timeout=100)
    smaller.register_tool(
        "subtask", lambda context, call: ToolResult.ok(call.id, "ok"), max_execution_time=3600
    )
    assert smaller._new_stream_watchdog()._tool_timeout == 3660.0
    larger = make_agent(tmp_path / "larger", tool_execution_timeout=7200)
    larger.register_tool(
        "subtask", lambda context, call: ToolResult.ok(call.id, "ok"), max_execution_time=3600
    )
    assert larger._new_stream_watchdog()._tool_timeout == 7200.0
    bare = make_agent(tmp_path / "bare")
    assert bare._new_stream_watchdog()._tool_timeout == 1860.0
    for item in (agent, smaller, larger, bare):
        await item.aclose()


def test_agent_rejects_invalid_watchdog_config(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        make_agent(tmp_path, stream_idle_timeout=-1)
    with pytest.raises(ConfigurationError):
        make_agent(tmp_path / "other", tool_execution_timeout=0)


def test_worker_rejects_invalid_watchdog_config(tmp_path: Path) -> None:
    values: dict[str, object] = {
        "base_url": BASE,
        "auth": WorkerAuth.api_key("secret"),
        "workspace": tmp_path,
        "identity": WorkerIdentity("worker-1", "Worker"),
        "identity_validator": SimpleNamespace(validate=lambda *args: None),
    }
    with pytest.raises(ConfigurationError):
        DigitalWorker(**values, stream_idle_timeout=-1)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        DigitalWorker(**values, tool_execution_timeout=0)  # type: ignore[arg-type]


async def test_watchdog_period_switching() -> None:
    watchdog = StreamIdleWatchdog(0.02, 0.08)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(watchdog.initial_timeout()) as timeout:
            assert timeout is not None
            await asyncio.sleep(0.05)
    async with asyncio.timeout(watchdog.initial_timeout()) as timeout:
        watchdog.tool_started(timeout)
        await asyncio.sleep(0.05)
        watchdog.tool_finished(timeout)
        watchdog.activity(timeout)
        await asyncio.sleep(0.01)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(watchdog.initial_timeout()) as timeout:
            watchdog.tool_started(timeout)
            await asyncio.sleep(0.12)


async def test_watchdog_idle_zero_keeps_tool_period() -> None:
    watchdog = StreamIdleWatchdog(0, 0.03)
    assert watchdog.initial_timeout() is None
    async with asyncio.timeout(watchdog.initial_timeout()) as timeout:
        await asyncio.sleep(0.05)
        watchdog.tool_started(timeout)
        await asyncio.sleep(0.01)
        watchdog.tool_finished(timeout)
        await asyncio.sleep(0.05)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(watchdog.initial_timeout()) as timeout:
            watchdog.tool_started(timeout)
            await asyncio.sleep(0.06)


@respx.mock
async def test_idle_expiry_manual_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = make_agent(tmp_path, stream_idle_timeout=0.02, recovery_policy="manual")
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, initial_hold, requests)
    session = agent.session("session-1")
    stream = session.chat("hello")
    assert (await stream.__anext__()).event == "message"
    with pytest.raises(TimeoutError):
        await stream.__anext__()
    assert session.state is SessionState.ERROR
    assert len(requests) == 1
    await agent.aclose()


@respx.mock
async def test_idle_expiry_auto_recovers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    respx.get(f"{BASE}/api/v1/run/checkpoints/resumable").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get(f"{BASE}/api/v1/agents/flows/flow-1/sessions/session-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "run_status": "running",
                "executing": True,
                "executing_run_id": "run-1",
                "execution_attempt_id": "attempt-2",
            },
        )
    )
    agent = make_agent(tmp_path, stream_idle_timeout=0.02, recovery_policy="auto")
    requests: list[ChatRequest] = []

    def factory(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return initial_hold(request) if request.execution_mode == "start" else complete(request)

    patch_stream(monkeypatch, agent, factory, requests)
    session = agent.session("session-1")
    received = [item async for item in session.chat("hello")]
    assert [item.event for item in received] == ["message", "close"]
    assert session.state is SessionState.DONE
    assert requests[1].execution_mode == "attach"
    await agent.aclose()


@respx.mock
async def test_stream_activity_resets_idle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = make_agent(tmp_path, stream_idle_timeout=0.05, recovery_policy="manual")
    requests: list[ChatRequest] = []

    async def chatty(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        for index in range(6):
            yield event("message", chunk=f"part-{index}", run_id="run-1")
            await asyncio.sleep(0.02)
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, chatty, requests)
    session = agent.session("session-1")
    received = [item async for item in session.chat("hello")]
    assert [item.event for item in received] == ["message"] * 6 + ["close"]
    assert session.state is SessionState.DONE
    await agent.aclose()


@respx.mock
async def test_tool_period_protects_slow_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = respx.post(f"{BASE}/api/v1/agents/client/call/result").mock(
        return_value=httpx.Response(200, json={})
    )
    agent = make_agent(tmp_path, stream_idle_timeout=0.02, recovery_policy="manual")
    done = asyncio.Event()

    async def slow_tool(context: object, call: object) -> ToolResult:
        await asyncio.sleep(0.08)
        done.set()
        return ToolResult.ok("call-1", "finished")

    agent.register_tool("echo", slow_tool)
    requests: list[ChatRequest] = []

    async def tool_then_close(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", run_id="run-1", event_id="event-1")
        yield event(
            "client_tool",
            function={"id": "call-1", "name": "echo", "arguments": {}},
            context={"session_id": "session-1", "run_id": "run-1", "message_id": "message-1"},
        )
        await done.wait()
        yield event("close", run_finished=True)

    patch_stream(monkeypatch, agent, tool_then_close, requests)
    session = agent.session("session-1")
    received = [item async for item in session.chat("hello")]
    assert [item.event for item in received] == ["message", "client_tool", "close"]
    assert session.state is SessionState.DONE
    assert report.call_count == 1
    assert len(requests) == 1
    await agent.aclose()


@respx.mock
async def test_idle_zero_disables_idle_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, stream_idle_timeout=0, recovery_policy="manual")
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, initial_hold, requests)
    session = agent.session("session-1")
    stream = session.chat("hello")
    assert (await stream.__anext__()).event == "message"
    await asyncio.sleep(0.05)
    assert session.state is SessionState.STREAMING
    await agent.aclose()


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
  identity-validator: worker_watchdog_test_extensions:validator
"""


@pytest.fixture
def extension_module() -> object:
    module = ModuleType("worker_watchdog_test_extensions")
    module.validator = SimpleNamespace(validate=lambda *args: None)
    sys.modules[module.__name__] = module
    yield
    sys.modules.pop(module.__name__, None)


def load_yaml(tmp_path: Path, execution_yaml: str = "") -> WorkerConfig:
    content = YAML_BASE.format(workspace=tmp_path / "workspace") + execution_yaml
    config_path = tmp_path / "worker.yml"
    config_path.write_text(content, encoding="utf-8")
    return WorkerConfig.load(config_path)


@pytest.mark.usefixtures("extension_module")
async def test_yaml_execution_watchdog_two_layers(tmp_path: Path) -> None:
    config = load_yaml(
        tmp_path,
        "execution:\n  stream-idle-timeout: 600\n  tool-execution-timeout: PT40M\n",
    )
    assert config.execution.stream_idle_timeout == 600.0
    assert config.execution.tool_execution_timeout == 2400.0
    worker = build_worker(config, {"TEST_TOKEN": "secret-token"})
    assert worker.stream_idle_timeout == 600.0
    assert worker.tool_execution_timeout == 2400.0
    agent = worker._new_agent("flow-a")
    try:
        assert agent.stream_idle_timeout == 600.0
        assert agent.tool_execution_timeout == 2400.0
    finally:
        await agent.aclose()
        await worker.aclose()


@pytest.mark.usefixtures("extension_module")
def test_yaml_execution_watchdog_defaults(tmp_path: Path) -> None:
    config = load_yaml(tmp_path)
    assert config.execution.stream_idle_timeout == 1200.0
    assert config.execution.tool_execution_timeout is None


@pytest.mark.usefixtures("extension_module")
@pytest.mark.parametrize(
    ("fragment", "message"),
    [
        ("execution:\n  stream-idle-timeout: -1\n", "non-negative"),
        ("execution:\n  tool-execution-timeout: 0\n", "positive"),
    ],
)
def test_yaml_execution_watchdog_invalid_values_fail_fast(
    tmp_path: Path, fragment: str, message: str
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        load_yaml(tmp_path, fragment)
