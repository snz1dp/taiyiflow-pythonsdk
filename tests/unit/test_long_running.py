"""Long-running stability tests (plan 15.5).

All scenarios run against local fakes only: a patched stream opener, an
httpx MockTransport REST endpoint, and a loopback WebSocket server. No real
network access, no real credentials, and all filesystem state lives in
temporary directories.

Every test in this module is marked ``slow`` and excluded from the default
pytest run and CI. Run them explicitly with ``make stress`` or
``pytest -m slow``.

Scenarios (plan 15.5):
1. 1000 session create/chat/close cycles with tracemalloc leak checks.
2. 100 WebSocket connect/disconnect/reconnect cycles against a local server.
3. 10000 outbox writes followed by capacity-control and flush verification.
4. A simulated 30-minute continuous event stream (virtual-clock producer
   pacing, real event pipeline) plus a slow-consumer backpressure variant.
"""

from __future__ import annotations

import asyncio
import gc
import json
import tracemalloc
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from websockets.asyncio.server import ServerConnection, serve

from taiyiagent import StreamEvent, TaiyiAgent
from taiyiagent.errors import OutboxError
from taiyiagent.models import ChatRequest, SessionState
from taiyiagent.tools.outbox import FileReportOutbox, OutboxLimits, client_result_entry
from taiyiagent.tools.reporter import ReportStatus, ToolResultReporter
from taiyiagent.transport import RestClient
from taiyiagent.transport.config import ServiceConfig
from taiyiagent.transport.websocket import StreamConnectionError, WebSocketStreamClient

pytestmark = pytest.mark.slow

BASE_URL = "https://stress.invalid"


def make_agent(identity_path: Path, **overrides: Any) -> TaiyiAgent:
    """Agent wired for offline stress runs: no builtin tools, explicit SSE,
    unlimited local concurrency, and a pre-seeded service config so no path
    ever touches /api/v1/config."""
    options: dict[str, Any] = {
        "base_url": BASE_URL,
        "flow_id": "stress-flow",
        "api_key": "stress-key",
        "stream_protocol": "sse",
        "identity_path": identity_path,
        "enable_builtin_tools": False,
        "client_id": "stress-client",
    }
    options.update(overrides)
    agent = TaiyiAgent(**options)
    agent._service_config = ServiceConfig({"client_max_session_concurrency": -1})
    return agent


def patch_stream(
    agent: TaiyiAgent,
    factory: Callable[[ChatRequest], AsyncIterator[StreamEvent]],
) -> None:
    """Replace the transport-level stream opener with a local fake, mirroring
    the seam used by the unit tests and benchmarks."""

    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return factory(request)

    agent._open_stream = open_stream  # type: ignore[method-assign]


def message_event(index: int, run_id: str) -> StreamEvent:
    return StreamEvent(event="message", data={"chunk": f"chunk-{index}", "run_id": run_id})


def heartbeat_event(run_id: str) -> StreamEvent:
    return StreamEvent(event="heartbeat", data={"run_id": run_id})


def close_event(run_id: str) -> StreamEvent:
    return StreamEvent(event="close", data={"reason": "done", "run_id": run_id})


def assert_registries_empty(agent: TaiyiAgent) -> None:
    assert agent.sessions._sessions == {}
    assert agent.sessions.resume_leases._leases == {}
    assert agent.tools.approvals._pending == {}
    assert agent._resume_drains == set()


async def assert_no_orphan_tasks(baseline: set[asyncio.Task[Any]]) -> None:
    # Let done-callbacks and cancelled producers finish unwinding first.
    for _ in range(5):
        await asyncio.sleep(0)
    gc.collect()
    leaked = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task() and task not in baseline and not task.done()
    ]
    assert leaked == [], f"orphan tasks after close: {leaked}"


# ---------------------------------------------------------------------------
# Scenario 1: 1000 session create/chat/close cycles, tracemalloc leak check.
# ---------------------------------------------------------------------------


async def test_session_lifecycle_1000_cycles(tmp_path: Path) -> None:
    cycles = 1000
    agent = make_agent(tmp_path / "client-id", workspace=tmp_path / "workspace")

    def factory(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        run_id = request.run_id or "run"

        async def events() -> AsyncIterator[StreamEvent]:
            for index in range(5):
                yield message_event(index, run_id)
            yield close_event(run_id)

        return events()

    patch_stream(agent, factory)
    baseline_tasks = set(asyncio.all_tasks())

    async def run_cycle(index: int) -> None:
        session = agent.session()
        stream = session.chat(f"cycle-{index}")
        received = 0
        async for event in stream:
            assert event.is_message or event.is_close
            received += 1
        assert received == 6
        assert await stream.wait(10)
        assert session.state is SessionState.DONE
        await session.aclose()

    # Warm-up so one-time caches (locks, imports, interned strings) are not
    # counted as leaked memory.
    for index in range(20):
        await run_cycle(index)
    assert_registries_empty(agent)
    gc.collect()
    tracemalloc.start()
    snapshot_before = tracemalloc.take_snapshot()

    for index in range(cycles):
        await run_cycle(index)

    gc.collect()
    snapshot_after = tracemalloc.take_snapshot()
    tracemalloc.stop()

    assert_registries_empty(agent)
    assert agent.sessions.active_session_count == 0
    await agent.aclose()
    await assert_no_orphan_tasks(baseline_tasks)

    growth = sum(
        stat.size_diff
        for stat in snapshot_after.compare_to(snapshot_before, "lineno")
        if stat.size_diff > 0
    )
    # 1000 fully closed sessions must not retain per-session state; allow a
    # generous fixed overhead for allocator noise but far below one retained
    # session per cycle (~21 KiB/session measured in the 15.4 benchmark).
    assert growth < 2 * 1024 * 1024, f"tracemalloc growth after {cycles} cycles: {growth} bytes"


# ---------------------------------------------------------------------------
# Scenario 2: 100 WS connect/disconnect/reconnect cycles, local loopback server.
# ---------------------------------------------------------------------------


async def test_websocket_reconnect_100_cycles(tmp_path: Path) -> None:
    cycles = 100
    connections = 0
    first_frames: list[dict[str, Any]] = []

    async def handler(websocket: ServerConnection) -> None:
        nonlocal connections
        connections += 1
        raw = await websocket.recv()
        assert isinstance(raw, str)
        frame = json.loads(raw)
        first_frames.append(frame)
        run_id = frame.get("run_id") or "ws-run"
        # First segment ends without a close event: an abnormal stream end.
        for index in range(3):
            await websocket.send(
                json.dumps({"event": "message", "data": {"chunk": f"c{index}", "run_id": run_id}})
            )
        if frame.get("execution_mode") == "attach":
            # Reconnect segment completes the run.
            await websocket.send(
                json.dumps({"event": "close", "data": {"reason": "done", "run_id": run_id}})
            )
            await websocket.close()
        else:
            await websocket.close(code=1001, reason="going away")

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        def handler_rest(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v1/run/checkpoints/resumable":
                return httpx.Response(200, json=[])
            if path.startswith("/api/v1/agents/flows/") and "/sessions/" in path:
                session_id = path.rsplit("/", 1)[-1]
                return httpx.Response(
                    200,
                    json={
                        "session_id": session_id,
                        "executing": True,
                        "executing_run_id": "ws-run",
                        "run_status": "running",
                    },
                )
            raise AssertionError(f"unexpected REST call: {request.method} {path}")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_rest)) as http:
            agent = make_agent(
                tmp_path / "client-id",
                base_url=base_url,
                stream_protocol="websocket",
                recovery_policy="auto",
                recovery_min_backoff=0.0,
                recovery_max_backoff=0.0,
                workspace=tmp_path / "workspace",
                http_client=http,
            )
            baseline_tasks = set(asyncio.all_tasks())
            try:
                for cycle in range(cycles):
                    session = agent.session()
                    request = ChatRequest(input_value=f"cycle-{cycle}", run_id="ws-run")
                    stream = session.chat(request)
                    texts: list[str] = []
                    saw_close = False
                    async for event in stream:
                        if event.is_message and event.message_text is not None:
                            texts.append(event.message_text)
                        saw_close = saw_close or event.is_close
                    assert await stream.wait(30)
                    assert session.state is SessionState.DONE, session.state
                    assert saw_close
                    assert texts == ["c0", "c1", "c2", "c0", "c1", "c2"], texts
                    await session.aclose()
                    assert_registries_empty(agent)
            finally:
                await agent.aclose()
            await assert_no_orphan_tasks(baseline_tasks)

    assert connections == 2 * cycles
    assert len(first_frames) == 2 * cycles
    assert sum(1 for frame in first_frames if frame.get("execution_mode") == "start") == cycles
    assert sum(1 for frame in first_frames if frame.get("execution_mode") == "attach") == cycles


async def test_websocket_connect_failure_100_cycles(tmp_path: Path) -> None:
    # Port 1 on loopback refuses connections; each attempt must surface a
    # StreamConnectionError without leaking connections or tasks.
    client = WebSocketStreamClient(
        "http://127.0.0.1:1",
        lambda: "stress-key",
        "stress-flow",
        connect_timeout=2.0,
    )
    baseline_tasks = set(asyncio.all_tasks())
    for cycle in range(100):
        request = ChatRequest(input_value=f"cycle-{cycle}", session_id="s", run_id="r")
        with pytest.raises(StreamConnectionError):
            async for _ in client.stream(request):
                pytest.fail("no events expected from a refused connection")
    await assert_no_orphan_tasks(baseline_tasks)


# ---------------------------------------------------------------------------
# Scenario 3: 10000 outbox writes, capacity control, reload, and flush.
# ---------------------------------------------------------------------------


def outbox_payload(index: int) -> dict[str, Any]:
    return {
        "flow_id": "stress-flow",
        "session_id": "stress-session",
        "message_id": "stress-message",
        "run_id": "stress-run",
        "call_id": f"call-{index}",
        "success": True,
        "result": {"index": index, "text": "stress result payload"},
        "error_message": None,
    }


async def test_outbox_10000_writes_capacity_and_flush(tmp_path: Path) -> None:
    entries = 10000
    limits = OutboxLimits(max_entries=entries, max_total_bytes=64 * 1024 * 1024)
    state_dir = tmp_path / "state"
    outbox = FileReportOutbox(state_dir, limits)

    for index in range(entries):
        outbox.put(client_result_entry(outbox_payload(index)))

    # Capacity control: the entry-count bound must reject further writes.
    with pytest.raises(OutboxError):
        outbox.put(client_result_entry(outbox_payload(entries)))
    assert len(outbox.list_all()) == entries

    # Restart reload keeps every record and still enforces the bound.
    reopened = FileReportOutbox(state_dir, limits)
    assert len(reopened.list_all()) == entries
    with pytest.raises(OutboxError):
        reopened.put(client_result_entry(outbox_payload(entries + 1)))

    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        assert request.url.path == ToolResultReporter.RESULT_PATH
        posts += 1
        return httpx.Response(200, json={"success": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        rest = RestClient(BASE_URL, "stress-key", client=http)
        reporter = ToolResultReporter(rest, outbox=reopened)
        outcomes = await reporter.flush_now()

    assert posts == entries
    assert len(outcomes) == entries
    assert all(outcome.status is ReportStatus.REPORTED for outcome in outcomes)
    assert reopened.list_all() == []
    # Deleting every entry must release the byte accounting as well.
    assert reopened._total_bytes == 0
    reopened.put(client_result_entry(outbox_payload(0)))
    assert len(reopened.list_all()) == 1


async def test_outbox_default_capacity_enforced(tmp_path: Path) -> None:
    # With the default limits (1000 entries) the 1001st write must fail and
    # the stored set must stay intact and reloadable.
    outbox = FileReportOutbox(tmp_path / "default-state")
    for index in range(1000):
        outbox.put(client_result_entry(outbox_payload(index)))
    with pytest.raises(OutboxError):
        outbox.put(client_result_entry(outbox_payload(1000)))
    assert len(outbox.list_all()) == 1000
    reloaded = FileReportOutbox(tmp_path / "default-state")
    assert len(reloaded.list_all()) == 1000


# ---------------------------------------------------------------------------
# Scenario 4: simulated 30-minute continuous event stream.
# ---------------------------------------------------------------------------


async def test_continuous_stream_simulated_30_minutes(tmp_path: Path) -> None:
    # Virtual 30 minutes at 10 events/s: 18000 events (16200 messages + 1800
    # heartbeats) plus the terminal close. The producer paces against a
    # virtual clock (each virtual 0.1s step yields to the loop) so the real
    # event pipeline, watchdog rescheduling, and queue run at full speed
    # without a 30-minute wall-clock wait.
    virtual_seconds = 30 * 60
    steps = virtual_seconds * 10
    agent = make_agent(tmp_path / "client-id", workspace=tmp_path / "workspace")
    baseline_tasks = set(asyncio.all_tasks())

    def factory(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        run_id = request.run_id or "run"

        async def events() -> AsyncIterator[StreamEvent]:
            for step in range(steps):
                if step % 10 == 9:
                    yield heartbeat_event(run_id)
                else:
                    yield message_event(step, run_id)
                await asyncio.sleep(0)
            yield close_event(run_id)

        return events()

    patch_stream(agent, factory)
    session = agent.session()
    stream = session.chat("long-run")
    messages = 0
    heartbeats = 0
    closes = 0
    async for event in stream:
        if event.is_message:
            messages += 1
        elif event.is_heartbeat:
            heartbeats += 1
        elif event.is_close:
            closes += 1
    assert await stream.wait(30)
    assert session.state is SessionState.DONE
    assert messages == steps - steps // 10
    assert heartbeats == steps // 10
    assert closes == 1
    assert session.dropped_heartbeats == 0
    await session.aclose()
    assert_registries_empty(agent)
    await agent.aclose()
    await assert_no_orphan_tasks(baseline_tasks)


async def test_continuous_stream_slow_consumer_backpressure(tmp_path: Path) -> None:
    # A consumer slower than the producer must not lose messages: the bounded
    # queue applies backpressure and only heartbeats may be dropped.
    total_messages = 5000
    agent = make_agent(
        tmp_path / "client-id",
        workspace=tmp_path / "workspace",
        event_queue_size=8,
    )
    baseline_tasks = set(asyncio.all_tasks())

    def factory(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        run_id = request.run_id or "run"

        async def events() -> AsyncIterator[StreamEvent]:
            for index in range(total_messages):
                yield message_event(index, run_id)
                if index % 5 == 0:
                    yield heartbeat_event(run_id)
            yield close_event(run_id)

        return events()

    patch_stream(agent, factory)
    session = agent.session()
    stream = session.chat("slow-consumer")
    received: list[str] = []
    async for event in stream:
        if event.is_message and event.message_text is not None:
            received.append(event.message_text)
        # Simulate a slow consumer: yield control so the producer can fill
        # the bounded queue between reads.
        if len(received) % 50 == 0:
            await asyncio.sleep(0)
    assert await stream.wait(30)
    assert session.state is SessionState.DONE
    assert received == [f"chunk-{index}" for index in range(total_messages)]
    assert session.dropped_heartbeats > 0
    await session.aclose()
    assert_registries_empty(agent)
    await agent.aclose()
    await assert_no_orphan_tasks(baseline_tasks)
