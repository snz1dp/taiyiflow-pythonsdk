"""Optional OpenTelemetry integration (plan 16.6, ``otel`` extra).

The core package never imports this module. Importing it without the ``otel``
extra installed raises :class:`~taiyiagent.ConfigurationError` with install
instructions. Call :func:`setup` explicitly from application code to attach
spans and metrics to an existing :class:`~taiyiagent.TaiyiAgent` and/or
``DigitalWorker``; nothing is configured implicitly.

Spans: ``session.chat``, ``tool.execute``, ``ws.connect``, ``mcp.call``,
``worker.task``. Metrics: ``chat_duration`` / ``tool_duration`` (histograms,
milliseconds), ``ws_reconnect_count`` (counter), ``outbox_depth`` (observable
gauge). Attributes carry identifiers and states only — never tokens,
credential headers, message bodies or tool result payloads.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from .errors import ConfigurationError, redact

try:
    from opentelemetry import metrics, trace
    from opentelemetry.metrics import CallbackOptions, Meter, Observation
    from opentelemetry.trace import Span, StatusCode, Tracer
except ImportError as exc:  # pragma: no cover - exercised via subprocess test
    raise ConfigurationError(
        "taiyiagent.otel requires the 'otel' extra: python -m pip install 'taiyiflow-sdk[otel]'"
    ) from exc

if TYPE_CHECKING:
    from .agent import TaiyiAgent
    from .models import ToolCall, ToolResult
    from .worker import DigitalWorker, TaskExecutionState
    from .worker.tasks import TaskExecutor

_ATTRIBUTES = Mapping[str, str | bool | int | float]

_INSTRUMENTATION_NAME = "taiyiagent"


class OtelIntegration:
    """Handle returned by :func:`setup`; owns every wiring it installed.

    ``aclose()`` detaches all instrumentation and is idempotent. Closing the
    agent (``await agent.aclose()``) calls it automatically.
    """

    def __init__(self, tracer: Tracer, meter: Meter) -> None:
        self._tracer = tracer
        self._meter = meter
        self._chat_duration = meter.create_histogram(
            "chat_duration", unit="ms", description="Session stream duration"
        )
        self._tool_duration = meter.create_histogram(
            "tool_duration", unit="ms", description="Tool dispatch chain duration"
        )
        self._ws_reconnects = meter.create_counter(
            "ws_reconnect_count", description="Automatic stream recovery attempts"
        )
        self._detach: list[Callable[[], None]] = []
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        for detach in reversed(self._detach):
            detach()
        self._detach.clear()

    # -- span helpers ------------------------------------------------------

    def start_span(self, name: str, attributes: _ATTRIBUTES) -> Span:
        return self._tracer.start_span(name, attributes=dict(attributes))

    @staticmethod
    def end_span(span: Span, error: BaseException | None = None) -> None:
        """End ``span``; record exceptions (redacted) and propagate cancellation semantics."""
        if isinstance(error, asyncio.CancelledError):
            span.set_attribute("cancelled", True)
        elif error is not None:
            span.set_attribute("error.type", type(error).__name__)
            message = redact(error)
            span.add_event(
                "exception",
                {
                    "exception.type": type(error).__name__,
                    "exception.message": message,
                },
            )
            span.set_status(StatusCode.ERROR, message)
        span.end()

    # -- session.chat ------------------------------------------------------

    def begin_chat(self, session_id: str, run_id: str | None, execution_mode: str | None) -> Span:
        attributes: dict[str, str | bool | int | float] = {"session_id": session_id}
        if run_id:
            attributes["run_id"] = run_id
        if execution_mode:
            attributes["execution_mode"] = execution_mode
        return self.start_span("session.chat", attributes)

    def end_chat(
        self,
        span: Span,
        *,
        session_id: str,
        run_id: str | None = None,
        state: str,
        duration_ms: float,
        error: BaseException | None = None,
    ) -> None:
        if run_id:
            span.set_attribute("run_id", run_id)
        span.set_attribute("session.state", state)
        self._chat_duration.record(duration_ms, {"session.state": state})
        self.end_span(span, error)

    def record_reconnect(self, session_id: str) -> None:
        self._ws_reconnects.add(1, {"session_id": session_id})

    # -- tool.execute ------------------------------------------------------

    def begin_tool(self, call: ToolCall) -> Span:
        attributes: dict[str, str | bool | int | float] = {"tool.name": call.name}
        if call.session_id:
            attributes["session_id"] = call.session_id
        if call.run_id:
            attributes["run_id"] = call.run_id
        return self.start_span("tool.execute", attributes)

    def end_tool(
        self,
        span: Span,
        call: ToolCall,
        result: ToolResult | None,
        duration_ms: float,
        error: BaseException | None = None,
    ) -> None:
        success = bool(result.success) if result is not None else False
        span.set_attribute("tool.success", success)
        if result is not None and result.is_suspend:
            span.set_attribute("tool.suspended", True)
        self._tool_duration.record(duration_ms, {"tool.name": call.name, "tool.success": success})
        self.end_span(span, error)

    # -- worker.task -------------------------------------------------------

    def begin_task(self, task_id: str, task_kind: str) -> Span:
        return self.start_span("worker.task", {"task_id": task_id, "task_kind": task_kind})

    def end_task(
        self, span: Span, state: TaskExecutionState, error: BaseException | None = None
    ) -> None:
        span.set_attribute("task.state", state.value)
        self.end_span(span, error)


def setup(
    agent: TaiyiAgent | None = None,
    *,
    tracer_provider: trace.TracerProvider | None = None,
    meter_provider: metrics.MeterProvider | None = None,
    worker: DigitalWorker | None = None,
) -> OtelIntegration:
    """Attach OpenTelemetry spans and metrics to ``agent`` and/or ``worker``.

    Providers default to the globally configured ones (``opentelemetry.trace``
    / ``opentelemetry.metrics``); pass explicit providers to keep SDK telemetry
    separate from the host application's pipeline. Re-running ``setup`` on an
    already instrumented agent or worker raises ``ConfigurationError``; call
    ``integration.aclose()`` (or close the agent) first.
    """
    if agent is None and worker is None:
        raise ConfigurationError("setup() requires an agent or a worker")
    if agent is not None and getattr(agent, "_otel", None) is not None:
        raise ConfigurationError("Agent is already instrumented for OpenTelemetry")
    executor = worker._executor if worker is not None else None
    if executor is not None and getattr(executor, "_otel", None) is not None:
        raise ConfigurationError("Worker is already instrumented for OpenTelemetry")
    tracer = (tracer_provider or trace.get_tracer_provider()).get_tracer(_INSTRUMENTATION_NAME)
    meter = (meter_provider or metrics.get_meter_provider()).get_meter(_INSTRUMENTATION_NAME)
    integration = OtelIntegration(tracer, meter)
    if agent is not None:
        _wire_agent(agent, integration)
    if executor is not None:
        _wire_executor(executor, integration)
    return integration


def _wire_agent(agent: TaiyiAgent, integration: OtelIntegration) -> None:
    agent._otel = integration
    agent.tools._otel = integration
    agent._otel_ws_integration = integration

    def observe_outbox(options: CallbackOptions) -> Iterable[Observation]:
        integration = agent._otel
        if integration is None or integration.closed:
            return []
        return [Observation(len(agent.outbox.list_all()))]

    integration._meter.create_observable_gauge(
        "outbox_depth",
        callbacks=[observe_outbox],
        description="Report outbox entries awaiting delivery or reconciliation",
    )

    def detach() -> None:
        agent._otel = None
        agent.tools._otel = None
        agent._otel_ws_integration = None
        # The API has no callback-removal call; the callback itself checks
        # agent._otel and stops reading the outbox once detached.

    integration._detach.append(detach)


def _wire_executor(executor: TaskExecutor, integration: OtelIntegration) -> None:
    executor._otel = integration

    def detach() -> None:
        executor._otel = None

    integration._detach.append(detach)


def wrap_mcp_client(client: Any, integration: OtelIntegration, transport: str) -> None:
    """Internal: attach ``mcp.call`` spans to an MCP client instance."""
    client._otel = integration
    client._otel_transport = transport


def current_ws_integration(agent: TaiyiAgent) -> OtelIntegration | None:
    """Internal: integration passed to per-connection WebSocket clients."""
    return getattr(agent, "_otel_ws_integration", None)
