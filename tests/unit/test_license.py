from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from taiyiagent import (
    LicenseExpiredError,
    LicenseSummary,
    LicenseTerminalLimitError,
    SessionState,
    StreamEvent,
    TaiyiAgent,
)
from taiyiagent.collaboration import CollaborationPlugin
from taiyiagent.errors import ApiError, LicenseError, ProtocolError, TransportError
from taiyiagent.models import ChatRequest, RecoveryPolicy, StreamProtocol
from taiyiagent.session import AgentSession
from taiyiagent.transport import StreamClosedError, WebSocketStreamClient
from taiyiagent.transport.config import ServiceConfig

BASE = "https://example.test"


def make_agent(tmp_path: Path, **kwargs: object) -> TaiyiAgent:
    options: dict[str, object] = {
        "base_url": BASE,
        "flow_id": "flow-id",
        "api_key": "secret",
        "stream_protocol": StreamProtocol.SSE,
        "identity_path": tmp_path / "client-id",
        "enable_builtin_tools": False,
    }
    options.update(kwargs)
    return TaiyiAgent(**options)  # type: ignore[arg-type]


def patch_stream(
    monkeypatch: pytest.MonkeyPatch,
    agent: TaiyiAgent,
    factory: Callable[[ChatRequest], AsyncIterator[StreamEvent]],
) -> None:
    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return factory(request)

    monkeypatch.setattr(agent, "_open_stream", open_stream)


def test_license_summary_full_payload() -> None:
    config = ServiceConfig(
        {
            "license": {
                "start_time": "2026-01-01T00:00:00+08:00",
                "end_time": "2027-01-01T00:00:00Z",
                "user_limit": 10,
                "user_count": 4,
                "terminal_limit": 30,
                "expired": False,
                "licensed": True,
            }
        }
    )
    summary = config.license()
    assert summary is not None
    assert summary.start_time == datetime.fromisoformat("2026-01-01T00:00:00+08:00")
    assert summary.end_time == datetime.fromisoformat("2027-01-01T00:00:00+00:00")
    assert (summary.user_limit, summary.user_count, summary.terminal_limit) == (10, 4, 30)
    assert summary.expired is False
    assert summary.licensed is True


def test_license_summary_absent_or_invalid() -> None:
    assert ServiceConfig({}).license() is None
    assert ServiceConfig({"license": "expired"}).license() is None
    assert ServiceConfig({"license": []}).license() is None


def test_license_summary_defaults_and_tolerance() -> None:
    summary = ServiceConfig({"license": {}}).license()
    assert summary == LicenseSummary()
    tolerant = ServiceConfig(
        {
            "license": {
                "start_time": "not-a-date",
                "end_time": 123,
                "user_limit": True,
                "user_count": "4",
                "terminal_limit": None,
                "expired": "true",
                "licensed": False,
            }
        }
    ).license()
    assert tolerant is not None
    assert tolerant.start_time is None
    assert tolerant.end_time is None
    assert (tolerant.user_limit, tolerant.user_count, tolerant.terminal_limit) == (-1, 0, -1)
    assert tolerant.expired is False
    assert tolerant.licensed is False
    expired = ServiceConfig({"license": {"expired": True}}).license()
    assert expired is not None and expired.expired is True


def test_stream_event_error_type() -> None:
    event = StreamEvent(event="error", data={"error": "denied", "type": "license_expired"})
    assert event.error_type == "license_expired"
    assert StreamEvent(event="error", data={"error": "denied"}).error_type is None
    assert StreamEvent(event="error", data="denied").error_type is None
    assert StreamEvent(event="error", data={"type": 4003}).error_type is None


def license_stream_factory(
    counter: list[int],
) -> Callable[[ChatRequest], AsyncIterator[StreamEvent]]:
    async def events(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        counter.append(1)
        yield StreamEvent(
            event="error",
            data={
                "error": "产品服务授权已到期，请联系厂商购买授权",
                "type": "license_expired",
                "persisted": False,
            },
        )
        yield StreamEvent(event="close", data={"reason": "license_expired"})

    return events


@respx.mock
async def test_license_error_event_fails_without_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = respx.route().mock(return_value=httpx.Response(500))
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO)
    calls: list[int] = []
    patch_stream(monkeypatch, agent, license_stream_factory(calls))
    session = agent.session("session-1")
    with pytest.raises(LicenseExpiredError) as excinfo:
        async for _ in session.chat("hello"):
            pass
    assert excinfo.value.code == "license_expired"
    assert excinfo.value.detail == {
        "error": "产品服务授权已到期，请联系厂商购买授权",
        "type": "license_expired",
        "persisted": False,
    }
    assert session.state is SessionState.ERROR
    assert len(calls) == 1
    assert route.call_count == 0
    await agent.aclose()


@respx.mock
async def test_generic_error_event_stays_protocol_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)

    async def events(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield StreamEvent(event="error", data={"error": "boom", "type": "internal_error"})

    patch_stream(monkeypatch, agent, events)
    session = agent.session("session-1")
    with pytest.raises(ProtocolError, match="Agent error: boom"):
        async for _ in session.chat("hello"):
            pass
    await agent.aclose()


@respx.mock
async def test_rest_403_license_refusal_not_retried(tmp_path: Path) -> None:
    route = respx.post(BASE + "/api/v1/run/flow-id/stream").mock(
        return_value=httpx.Response(403, json={"detail": "产品服务授权已到期，请联系厂商购买授权"})
    )
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO)
    session = agent.session("session-1")
    with pytest.raises(LicenseExpiredError) as excinfo:
        async for _ in session.chat("hello"):
            pass
    assert excinfo.value.code == "license_expired"
    assert excinfo.value.detail == "产品服务授权已到期，请联系厂商购买授权"
    assert session.state is SessionState.ERROR
    assert route.call_count == 1
    await agent.aclose()


@respx.mock
async def test_rest_403_license_not_started_maps_license_error(tmp_path: Path) -> None:
    route = respx.post(BASE + "/api/v1/run/flow-id/stream").mock(
        return_value=httpx.Response(
            403, json={"detail": "产品服务授权尚未生效，请核对授权开始时间"}
        )
    )
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO)
    session = agent.session("session-1")
    with pytest.raises(LicenseExpiredError) as excinfo:
        async for _ in session.chat("hello"):
            pass
    assert excinfo.value.detail == "产品服务授权尚未生效，请核对授权开始时间"
    assert session.state is SessionState.ERROR
    assert route.call_count == 1
    await agent.aclose()


@respx.mock
async def test_rest_403_non_license_stays_api_error(tmp_path: Path) -> None:
    respx.post(BASE + "/api/v1/run/flow-id/stream").mock(
        return_value=httpx.Response(403, json={"detail": "无权访问此智能服务应用"})
    )
    agent = make_agent(tmp_path, recovery_policy=RecoveryPolicy.AUTO)
    session = agent.session("session-1")
    with pytest.raises(ApiError) as excinfo:
        async for _ in session.chat("hello"):
            pass
    assert excinfo.value.status_code == 403
    assert not isinstance(excinfo.value, LicenseError)
    assert session.state is SessionState.ERROR
    await agent.aclose()


def test_as_license_error_classification() -> None:
    expired = AgentSession._as_license_error(
        ApiError(403, "产品服务授权已到期，请联系厂商购买授权")
    )
    assert isinstance(expired, LicenseExpiredError)
    assert expired.code == "license_expired"
    not_started = AgentSession._as_license_error(
        ApiError(403, "产品服务授权尚未生效，请核对授权开始时间")
    )
    assert isinstance(not_started, LicenseExpiredError)
    # Non-license 403, other status codes and substring-only matches pass through.
    plain = ApiError(403, "无权访问此智能服务应用")
    assert AgentSession._as_license_error(plain) is plain
    other = ApiError(401, "产品服务授权已到期，请联系厂商购买授权")
    assert AgentSession._as_license_error(other) is other
    padded = ApiError(403, "前缀 产品服务授权已到期，请联系厂商购买授权 后缀")
    assert AgentSession._as_license_error(padded) is padded
    # Close-4003 fallback: the backend appends the license detail to the close reason.
    closed = StreamClosedError("产品服务授权已到期，请联系厂商购买授权", 4003)
    mapped = AgentSession._as_license_error(closed)
    assert isinstance(mapped, LicenseExpiredError)
    assert mapped.detail == "产品服务授权已到期，请联系厂商购买授权"
    generic_close = StreamClosedError("无权访问此智能服务应用", 4003)
    assert AgentSession._as_license_error(generic_close) is generic_close
    recoverable_close = StreamClosedError("产品服务授权已到期，请联系厂商购买授权", 1006)
    assert AgentSession._as_license_error(recoverable_close) is recoverable_close


def test_nonrecoverable_classification() -> None:
    assert AgentSession._nonrecoverable(LicenseExpiredError("expired"))
    assert AgentSession._nonrecoverable(LicenseTerminalLimitError("limit"))
    assert AgentSession._nonrecoverable(StreamClosedError("denied", 4003))
    assert not AgentSession._nonrecoverable(StreamClosedError("lost", 1006))
    assert AgentSession._nonrecoverable(ApiError(403, "产品服务授权已到期"))
    assert issubclass(LicenseError, TransportError)


async def test_ws_close_4003_fallback_carries_code(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeWebSocket:
        async def send(self, message: str) -> None:
            pass

        def __aiter__(self) -> FakeWebSocket:
            return self

        async def __anext__(self) -> str:
            raise ConnectionClosedError(Close(4003, "denied"), None)

        async def close(self) -> None:
            pass

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return FakeWebSocket()

    monkeypatch.setattr("taiyiagent.transport.websocket.connect", connect)
    client = WebSocketStreamClient(BASE, lambda: "secret", "flow-id")
    with pytest.raises(StreamClosedError) as excinfo:
        async for _ in client.stream(ChatRequest(input_value="hello")):
            pass
    assert excinfo.value.close_code == 4003
    assert AgentSession._nonrecoverable(excinfo.value)


class FakeCollabSocket:
    def __init__(self) -> None:
        self.incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.closed = asyncio.Event()

    def feed(self, event: str, payload: dict[str, Any]) -> None:
        self.incoming.put_nowait(
            json.dumps({"type": "collaboration", "event": event, "payload": payload})
        )

    async def send(self, message: str) -> None:
        pass

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if not self.closed.is_set():
            self.closed.set()
            self.incoming.put_nowait(None)

    def __aiter__(self) -> FakeCollabSocket:
        return self

    async def __anext__(self) -> str:
        message = await self.incoming.get()
        if message is None:
            raise StopAsyncIteration
        return message


async def wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(1):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.005)


def collab_plugin() -> CollaborationPlugin:
    return CollaborationPlugin(
        base_url=BASE,
        api_key="token-1",
        client_id="client-1",
        heartbeat_interval=10.0,
        inbound_silence_timeout=30.0,
        reconnect_delay=0.01,
        max_reconnect_delay=0.02,
    )


async def test_collab_license_terminal_limit_stops_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeCollabSocket()
    connections = 0

    async def connect(url: str, **kwargs: Any) -> FakeCollabSocket:
        nonlocal connections
        connections += 1
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = collab_plugin()
    errors: list[TransportError] = []
    received = asyncio.Event()

    def on_error(error: TransportError) -> None:
        errors.append(error)
        received.set()

    plugin.on_connection_error(on_error)
    await plugin.start()
    await wait_until(lambda: connections == 1)
    websocket.feed(
        "connection.error",
        {
            "message": "平台在线终端数已达授权上限（3），当前在线 3 个连接",
            "error_code": "license_terminal_limit",
        },
    )
    await asyncio.wait_for(received.wait(), timeout=1)
    assert isinstance(errors[0], LicenseTerminalLimitError)
    assert errors[0].code == "license_terminal_limit"
    assert errors[0].detail is not None
    assert not plugin.is_running
    assert not plugin.is_connected
    await asyncio.sleep(0.05)
    assert connections == 1
    await plugin.aclose()


async def test_collab_generic_connection_error_keeps_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeCollabSocket()

    async def connect(url: str, **kwargs: Any) -> FakeCollabSocket:
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = collab_plugin()
    errors: list[TransportError] = []
    received = asyncio.Event()

    def on_error(error: TransportError) -> None:
        errors.append(error)
        received.set()

    plugin.on_connection_error(on_error)
    await plugin.start()
    await wait_until(lambda: plugin.is_running)
    websocket.feed("connection.error", {"message": "终端连接数已达上限（3）"})
    await asyncio.wait_for(received.wait(), timeout=1)
    assert type(errors[0]) is TransportError
    assert plugin.is_running
    await plugin.aclose()
