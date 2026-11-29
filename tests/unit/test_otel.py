"""16.6 optional OpenTelemetry integration: spans, metrics, wiring and detachment."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    HistogramDataPoint,
    InMemoryMetricReader,
    NumberDataPoint,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from taiyiagent import (
    ChatRequest,
    PermissionPolicy,
    SessionState,
    StreamEvent,
    TaiyiAgent,
    ToolCall,
    ToolExecutionContext,
    ToolResult,
)
from taiyiagent.collaboration import TaskDispatch
from taiyiagent.errors import ConfigurationError
from taiyiagent.mcp import (
    StdioMcpManager,
    StdioMcpPolicy,
    StdioMcpServerConfig,
    StreamableHttpMcpClient,
)
from taiyiagent.models import StreamProtocol
from taiyiagent.otel import OtelIntegration, setup, wrap_mcp_client
from taiyiagent.plugins import PluginManager
from taiyiagent.tools import ToolDispatcher
from taiyiagent.tools.outbox import client_result_entry
from taiyiagent.transport import JsonValue
from taiyiagent.transport.websocket import WebSocketStreamClient
from taiyiagent.worker import (
    Ability,
    DigitalWorker,
    TaskExecutionState,
    TaskExecutor,
    WorkerAuth,
    WorkerIdentity,
    WorkerRole,
)


@dataclass
class Telemetry:
    exporter: InMemorySpanExporter
    reader: InMemoryMetricReader
    tracer_provider: TracerProvider
    meter_provider: MeterProvider

    def spans(self, name: str) -> list[Any]:
        return [span for span in self.exporter.get_finished_spans() if span.name == name]

    def points(self, metric_name: str) -> list[Any]:
        data = self.reader.get_metrics_data()
        if data is None:
            return []
        found: list[Any] = []
        for resource_metric in data.resource_metrics:
            for scope_metric in resource_metric.scope_metrics:
                for metric in scope_metric.metrics:
                    if metric.name == metric_name:
                        found.extend(metric.data.data_points)
        return found


@pytest.fixture
def telemetry() -> Iterator[Telemetry]:
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    yield Telemetry(exporter, reader, tracer_provider, meter_provider)
    tracer_provider.shutdown()
    meter_provider.shutdown()


def make_agent(tmp_path: Path, **kwargs: object) -> TaiyiAgent:
    options: dict[str, object] = {
        "base_url": "https://example.test",
        "flow_id": "flow-1",
        "api_key": "secret",
        "stream_protocol": StreamProtocol.SSE,
        "identity_path": tmp_path / "client-id",
        "enable_builtin_tools": False,
        "permission_policy": "auto",
        "recovery_min_backoff": 0,
        "recovery_max_backoff": 0,
        "recovery_max_attempts": 1,
    }
    options.update(kwargs)
    return TaiyiAgent(**options)  # type: ignore[arg-type]


def attach(
    agent: TaiyiAgent, telemetry: Telemetry, *, worker: DigitalWorker | None = None
) -> OtelIntegration:
    return setup(
        agent,
        tracer_provider=telemetry.tracer_provider,
        meter_provider=telemetry.meter_provider,
        worker=worker,
    )


def patch_stream(
    monkeypatch: pytest.MonkeyPatch,
    agent: TaiyiAgent,
    factory: Callable[[ChatRequest], AsyncIterator[StreamEvent]],
) -> None:
    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return factory(request)

    monkeypatch.setattr(agent, "_open_stream", open_stream)


def event(name: str, **data: object) -> StreamEvent:
    return StreamEvent(event=name, data=data)


async def complete_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
    yield event("message", chunk="hello", run_id="run-1", event_id="event-1")
    yield event("close", reason="done")


def tool_call(name: str = "echo") -> ToolCall:
    return ToolCall(
        id="call-1",
        name=name,
        arguments={},
        flow_id="flow-1",
        session_id="session-1",
        run_id="run-1",
        message_id="message-1",
    )


def dispatch(task_id: str = "task-1") -> TaskDispatch:
    return TaskDispatch(
        task_id=task_id,
        task_kind="remote_task",
        task_type="task",
        version=1,
        flow_id="flow-1",
        input_value="hello",
        session_id="session-1",
        child_session_id="",
        child_run_id="",
        source_session_id="",
        source_run_id="",
        source_message_id="",
        schedule_id="",
        run_record_id="",
        request_mode="agent",
        instance_id="",
        payload={},
    )


class ImmediateHandler:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def execute(self, task: TaskDispatch, progress: Any) -> JsonValue:
        if self.error is not None:
            raise self.error
        return {"ok": True}


class RecordingReporter:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def running(self, task: TaskDispatch, progress: JsonValue = None) -> None:
        self.events.append("running")

    async def success(self, task: TaskDispatch, result: JsonValue) -> None:
        self.events.append("success")

    async def failure(self, task: TaskDispatch, error: str) -> None:
        self.events.append("failed")

    async def cancelled(self, task: TaskDispatch, cancel_request_id: str) -> None:
        self.events.append("cancelled")


class IdentityValidator:
    def validate(
        self, identity: WorkerIdentity, role: WorkerRole, abilities: frozenset[Ability]
    ) -> None:
        return None


# -- setup / detach ---------------------------------------------------------


def test_setup_requires_agent_or_worker(telemetry: Telemetry) -> None:
    with pytest.raises(ConfigurationError, match="agent or a worker"):
        setup(tracer_provider=telemetry.tracer_provider)


@pytest.mark.asyncio
async def test_setup_is_exclusive_until_detached(tmp_path: Path, telemetry: Telemetry) -> None:
    agent = make_agent(tmp_path)
    integration = attach(agent, telemetry)
    with pytest.raises(ConfigurationError, match="already instrumented"):
        attach(agent, telemetry)
    integration.aclose()
    integration.aclose()  # idempotent
    assert integration.closed
    assert agent._otel is None
    assert agent.tools._otel is None
    assert agent._otel_ws_integration is None
    second = attach(agent, telemetry)
    assert agent._otel is second
    await agent.aclose()
    assert second.closed


@pytest.mark.asyncio
async def test_agent_aclose_detaches_integration(tmp_path: Path, telemetry: Telemetry) -> None:
    agent = make_agent(tmp_path)
    integration = attach(agent, telemetry)
    await agent.aclose()
    assert integration.closed
    assert agent._otel is None


# -- session.chat / chat_duration -------------------------------------------


@pytest.mark.asyncio
async def test_chat_span_and_duration_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, telemetry: Telemetry
) -> None:
    agent = make_agent(tmp_path)
    attach(agent, telemetry)
    patch_stream(monkeypatch, agent, complete_stream)
    session = agent.session("session-1")
    assert [item.event async for item in session.chat("hello")] == ["message", "close"]
    spans = telemetry.spans("session.chat")
    assert len(spans) == 1
    span = spans[0]
    assert span.attributes["session_id"] == "session-1"
    assert span.attributes["run_id"]  # client-generated run id, known at stream start
    assert span.attributes["execution_mode"] == "start"
    assert span.attributes["session.state"] == SessionState.DONE.value
    assert span.status.status_code is not StatusCode.ERROR
    points = telemetry.points("chat_duration")
    assert isinstance(points[0], HistogramDataPoint)
    assert points[0].count == 1
    assert points[0].attributes == {"session.state": "done"}
    await agent.aclose()


@pytest.mark.asyncio
async def test_chat_span_records_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, telemetry: Telemetry
) -> None:
    agent = make_agent(tmp_path)
    attach(agent, telemetry)

    async def failing(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("error", error="boom", type="agent_error")

    patch_stream(monkeypatch, agent, failing)
    session = agent.session("session-1")
    with pytest.raises(Exception, match="boom"):
        [item async for item in session.chat("hello")]
    span = telemetry.spans("session.chat")[0]
    assert span.status.status_code is StatusCode.ERROR
    assert span.attributes["error.type"] == "ProtocolError"
    assert span.attributes["session.state"] == SessionState.ERROR.value
    assert any(event.name == "exception" for event in span.events)
    await agent.aclose()


@pytest.mark.asyncio
async def test_chat_span_ends_on_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, telemetry: Telemetry
) -> None:
    agent = make_agent(tmp_path)
    attach(agent, telemetry)
    started = asyncio.Event()

    async def hanging(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", run_id="run-1", event_id="event-1")
        started.set()
        await asyncio.Event().wait()

    patch_stream(monkeypatch, agent, hanging)
    session = agent.session("session-1")
    stream = session.chat("hello")
    consumer = asyncio.create_task(_consume(stream))
    await asyncio.wait_for(started.wait(), timeout=1)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    await session.interrupt()
    span = telemetry.spans("session.chat")[0]
    assert span.attributes["session.state"] == SessionState.INTERRUPTED.value
    await agent.aclose()


async def _consume(stream: Any) -> None:
    async for _ in stream:
        pass


# -- ws_reconnect_count -------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_reconnect_counter_increments_per_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, telemetry: Telemetry
) -> None:
    respx.get("https://example.test/api/v1/run/checkpoints/resumable").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.get("https://example.test/api/v1/agents/flows/flow-1/sessions/session-1").mock(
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
    agent = make_agent(tmp_path, recovery_policy="auto")
    attach(agent, telemetry)

    async def initial_eof(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield event("message", run_id="run-1", event_id="event-1")

    def factory(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return (
            initial_eof(request) if request.execution_mode == "start" else complete_stream(request)
        )

    patch_stream(monkeypatch, agent, factory)
    session = agent.session("session-1")
    received = [item.event async for item in session.chat("hello")]
    assert received[0] == "message" and received[-1] == "close"
    points = telemetry.points("ws_reconnect_count")
    assert isinstance(points[0], NumberDataPoint)
    assert points[0].value == 1
    assert points[0].attributes == {"session_id": "session-1"}
    await agent.aclose()


# -- outbox_depth ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_outbox_gauge_reads_pending_entries_and_stops_after_detach(
    tmp_path: Path, telemetry: Telemetry
) -> None:
    agent = make_agent(tmp_path)
    integration = attach(agent, telemetry)
    agent.outbox.put(
        client_result_entry(
            {
                "flow_id": "flow-1",
                "session_id": "session-1",
                "message_id": "message-1",
                "run_id": "run-1",
                "call_id": "call-1",
                "success": True,
                "result": "done",
            }
        )
    )
    points = telemetry.points("outbox_depth")
    assert points[0].value == 1
    integration.aclose()
    assert telemetry.points("outbox_depth") == []
    await agent.aclose()


# -- tool.execute / tool_duration -------------------------------------------------


@pytest.mark.asyncio
async def test_tool_span_covers_full_dispatch_chain(telemetry: Telemetry) -> None:
    plugins = PluginManager()
    order: list[str] = []

    async def execute(context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        order.append("execute")
        return ToolResult.ok(call.id, "done")

    plugins.register("echo", execute)
    dispatcher = ToolDispatcher(plugins, permission_policy=PermissionPolicy.AUTO)
    integration = OtelIntegration(
        telemetry.tracer_provider.get_tracer("test"),
        telemetry.meter_provider.get_meter("test"),
    )
    dispatcher._otel = integration
    result = await dispatcher.dispatch(
        ToolExecutionContext(session_id="session-1", run_id="run-1"), tool_call()
    )
    assert result.success
    span = telemetry.spans("tool.execute")[0]
    assert span.attributes["tool.name"] == "echo"
    assert span.attributes["session_id"] == "session-1"
    assert span.attributes["run_id"] == "run-1"
    assert span.attributes["tool.success"] is True
    points = telemetry.points("tool_duration")
    assert isinstance(points[0], HistogramDataPoint)
    assert points[0].attributes == {"tool.name": "echo", "tool.success": True}
    integration.aclose()
    await plugins.aclose()


@pytest.mark.asyncio
async def test_tool_span_records_failure_and_cancellation(telemetry: Telemetry) -> None:
    plugins = PluginManager()
    started = asyncio.Event()

    async def execute(context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        if call.name == "fail":
            return ToolResult.fail(call.id, "denied")
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    plugins.register("fail", execute)
    plugins.register("hang", execute)
    dispatcher = ToolDispatcher(plugins, permission_policy=PermissionPolicy.AUTO)
    integration = OtelIntegration(
        telemetry.tracer_provider.get_tracer("test"),
        telemetry.meter_provider.get_meter("test"),
    )
    dispatcher._otel = integration
    context = ToolExecutionContext(session_id="session-1", run_id="run-1")
    failed = await dispatcher.dispatch(context, tool_call("fail"))
    assert not failed.success
    fail_span = telemetry.spans("tool.execute")[0]
    assert fail_span.attributes["tool.success"] is False

    task = asyncio.create_task(dispatcher.dispatch(context, tool_call("hang")))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    hang_span = telemetry.spans("tool.execute")[1]
    assert hang_span.attributes["cancelled"] is True
    assert hang_span.attributes["tool.success"] is False
    integration.aclose()
    await plugins.aclose()


# -- ws.connect ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_connect_span_success_and_failure(
    monkeypatch: pytest.MonkeyPatch, telemetry: Telemetry
) -> None:
    integration = OtelIntegration(
        telemetry.tracer_provider.get_tracer("test"),
        telemetry.meter_provider.get_meter("test"),
    )
    client = WebSocketStreamClient("https://example.test", lambda: "token", "flow-1")
    client._otel = integration

    class FakeSocket:
        def __aiter__(self) -> FakeSocket:
            return self

        async def __anext__(self) -> str:
            raise StopAsyncIteration

        async def send(self, message: str) -> None:
            return None

        async def close(self) -> None:
            return None

    async def fake_connect(*args: Any, **kwargs: Any) -> FakeSocket:
        return FakeSocket()

    monkeypatch.setattr("taiyiagent.transport.websocket.connect", fake_connect)
    request = ChatRequest(input_value="hello", session_id="session-1")
    assert [item async for item in client.stream(request)] == []
    span = telemetry.spans("ws.connect")[0]
    assert span.attributes["flow_id"] == "flow-1"
    assert span.status.status_code is not StatusCode.ERROR

    async def refused(*args: Any, **kwargs: Any) -> FakeSocket:
        raise OSError("connection refused __TOKEN__=secret")

    monkeypatch.setattr("taiyiagent.transport.websocket.connect", refused)
    from taiyiagent.transport import StreamConnectionError

    with pytest.raises(StreamConnectionError):
        [item async for item in client.stream(request)]
    failed = telemetry.spans("ws.connect")[1]
    assert failed.status.status_code is StatusCode.ERROR
    assert "secret" not in json.dumps(
        {event.name: dict(event.attributes or {}) for event in failed.events}
    )
    integration.aclose()


# -- mcp.call ------------------------------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_http_mcp_call_span(telemetry: Telemetry) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": {}})

    respx.post("https://mcp.example.test/").mock(side_effect=respond)
    integration = OtelIntegration(
        telemetry.tracer_provider.get_tracer("test"),
        telemetry.meter_provider.get_meter("test"),
    )
    client = StreamableHttpMcpClient("https://mcp.example.test/")
    wrap_mcp_client(client, integration, "streamable_http")
    try:
        await client.call_tool("lookup", {"key": "value"})
    finally:
        await client.aclose()
    span = telemetry.spans("mcp.call")[0]
    assert span.attributes["mcp.method"] == "tools/call"
    assert span.attributes["mcp.transport"] == "streamable_http"
    assert span.attributes["mcp.tool"] == "lookup"
    assert span.status.status_code is not StatusCode.ERROR
    integration.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_http_mcp_call_span_records_error(telemetry: Telemetry) -> None:
    respx.post("https://mcp.example.test/").mock(side_effect=httpx.ConnectError("down"))
    integration = OtelIntegration(
        telemetry.tracer_provider.get_tracer("test"),
        telemetry.meter_provider.get_meter("test"),
    )
    client = StreamableHttpMcpClient("https://mcp.example.test/")
    wrap_mcp_client(client, integration, "streamable_http")
    try:
        from taiyiagent.mcp import McpError

        with pytest.raises(McpError):
            await client.call_tool("lookup", {})
    finally:
        await client.aclose()
    span = telemetry.spans("mcp.call")[0]
    assert span.status.status_code is StatusCode.ERROR
    assert span.attributes["mcp.tool"] == "lookup"
    integration.aclose()


class _StdioWriter:
    def __init__(self, process: _StdioProcess) -> None:
        self._process = process
        self._buffer = bytearray()

    def write(self, content: bytes) -> None:
        self._buffer.extend(content)
        while (newline := self._buffer.find(b"\n")) >= 0:
            frame = bytes(self._buffer[:newline])
            del self._buffer[: newline + 1]
            payload = json.loads(frame)
            if payload.get("method") == "notifications/initialized":
                continue
            response = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode()
            self._process.stdout.feed_data(response + b"\n")

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self._process.stdout.feed_eof()


class _StdioProcess:
    def __init__(self) -> None:
        self.stdin = _StdioWriter(self)
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode: int | None = None

    def terminate(self) -> None:
        self._finish()

    def kill(self) -> None:
        self._finish()

    def _finish(self) -> None:
        if self.returncode is None:
            self.returncode = 0
            self.stdout.feed_eof()
            self.stderr.feed_eof()

    async def wait(self) -> int:
        return 0


@pytest.mark.asyncio
async def test_stdio_mcp_call_span(tmp_path: Path, telemetry: Telemetry) -> None:
    async def factory(*command: str, **kwargs: Any) -> _StdioProcess:
        return _StdioProcess()

    policy = StdioMcpPolicy(
        workspace=tmp_path,
        allowed_commands=frozenset({"fake-mcp"}),
        inherited_environment=frozenset(),
    )
    manager = StdioMcpManager(policy, process_factory=factory)
    client = manager.instance(StdioMcpServerConfig(command="fake-mcp"))
    integration = OtelIntegration(
        telemetry.tracer_provider.get_tracer("test"),
        telemetry.meter_provider.get_meter("test"),
    )
    wrap_mcp_client(client, integration, "stdio")
    await client.call_tool("local", {})
    await manager.aclose()
    span = telemetry.spans("mcp.call")[0]
    assert span.attributes["mcp.transport"] == "stdio"
    assert span.attributes["mcp.tool"] == "local"
    integration.aclose()


# -- worker.task ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_task_span_success_and_failure(telemetry: Telemetry) -> None:
    integration = OtelIntegration(
        telemetry.tracer_provider.get_tracer("test"),
        telemetry.meter_provider.get_meter("test"),
    )
    reporter = RecordingReporter()
    executor = TaskExecutor(ImmediateHandler(), reporter)
    executor._otel = integration
    reservation = executor.prepare(dispatch())
    assert await executor.execute(reservation) is TaskExecutionState.SUCCESS
    span = telemetry.spans("worker.task")[0]
    assert span.attributes["task_id"] == "task-1"
    assert span.attributes["task_kind"] == "remote_task"
    assert span.attributes["task.state"] == TaskExecutionState.SUCCESS.value
    assert reporter.events == ["running", "success"]

    failing = TaskExecutor(ImmediateHandler(RuntimeError("handler failed")), reporter)
    failing._otel = integration
    failed_reservation = failing.prepare(dispatch("task-2"))
    assert await failing.execute(failed_reservation) is TaskExecutionState.FAILED
    failed_span = telemetry.spans("worker.task")[1]
    assert failed_span.attributes["task.state"] == TaskExecutionState.FAILED.value
    integration.aclose()
    assert executor._otel is integration  # direct wiring is not auto-detached


@pytest.mark.asyncio
async def test_worker_setup_wires_executor_and_detaches(
    tmp_path: Path, telemetry: Telemetry
) -> None:
    worker = DigitalWorker(
        base_url="https://example.test",
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path / "workspace",
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=IdentityValidator(),
        task_handler=ImmediateHandler(),
        task_reporter=RecordingReporter(),
    )
    integration = setup(
        worker=worker,
        tracer_provider=telemetry.tracer_provider,
        meter_provider=telemetry.meter_provider,
    )
    assert worker._executor._otel is integration
    with pytest.raises(ConfigurationError, match="already instrumented"):
        setup(worker=worker, tracer_provider=telemetry.tracer_provider)
    assert telemetry.points("outbox_depth") == []  # worker-only setup registers no gauge
    integration.aclose()
    assert worker._executor._otel is None
    await worker.aclose()


# -- optional dependency boundary -----------------------------------------------------------


def test_core_import_does_not_require_otel() -> None:
    code = (
        "import sys\n"
        "class Blocker:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'opentelemetry' or name.startswith('opentelemetry.'):\n"
        "            raise ImportError('blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Blocker())\n"
        "import taiyiagent\n"
        "assert 'opentelemetry' not in sys.modules\n"
        "print('ok')\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_otel_module_without_extra_raises_configuration_error() -> None:
    code = (
        "import sys\n"
        "class Blocker:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'opentelemetry' or name.startswith('opentelemetry.'):\n"
        "            raise ImportError('blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Blocker())\n"
        "from taiyiagent.errors import ConfigurationError\n"
        "try:\n"
        "    import taiyiagent.otel\n"
        "except ConfigurationError as exc:\n"
        "    assert 'otel' in str(exc)\n"
        "    print('ok')\n"
        "else:\n"
        "    raise AssertionError('expected ConfigurationError')\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
