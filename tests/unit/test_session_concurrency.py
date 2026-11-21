from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest
import respx

from taiyiagent import SessionState, StreamEvent, TaiyiAgent
from taiyiagent.errors import ConfigurationError, SessionConflictError
from taiyiagent.models import ChatRequest, StreamProtocol
from taiyiagent.transport.config import ServiceConfig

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


def patch_stream(
    monkeypatch: pytest.MonkeyPatch,
    agent: TaiyiAgent,
    factory: Callable[[ChatRequest], AsyncIterator[StreamEvent]],
) -> None:
    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return factory(request)

    monkeypatch.setattr(agent, "_open_stream", open_stream)


def blocking_stream(release: asyncio.Event) -> Callable[[ChatRequest], AsyncIterator[StreamEvent]]:
    async def events(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield StreamEvent(event="message", data={"chunk": request.session_id, "run_id": "run-1"})
        await release.wait()
        yield StreamEvent(event="close", data={"reason": "done"})

    return events


def test_negative_override_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="max_session_concurrency must be >= 0"):
        make_agent(tmp_path, max_session_concurrency=-1)


def test_override_zero_blocks_first_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = make_agent(tmp_path, max_session_concurrency=0)
    patch_stream(monkeypatch, agent, blocking_stream(asyncio.Event()))
    session = agent.session("session-1")
    with pytest.raises(
        SessionConflictError, match="Maximum concurrent executing sessions reached: 0"
    ):
        session.chat("hello")


async def test_override_limits_concurrent_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, max_session_concurrency=1)
    release = asyncio.Event()
    patch_stream(monkeypatch, agent, blocking_stream(release))
    first = agent.session("first")
    second = agent.session("second")
    stream = first.chat("one")
    assert (await stream.__anext__()).message_text == "first"
    assert first.state is SessionState.STREAMING
    with pytest.raises(
        SessionConflictError, match="Maximum concurrent executing sessions reached: 1"
    ):
        second.chat("two")
    release.set()
    assert await stream.wait(1)
    await agent.aclose()


async def test_cached_server_quota_blocks_second_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    agent._service_config = ServiceConfig({"client_max_session_concurrency": 1})
    release = asyncio.Event()
    patch_stream(monkeypatch, agent, blocking_stream(release))
    first = agent.session("first")
    second = agent.session("second")
    stream = first.chat("one")
    await stream.__anext__()
    with pytest.raises(SessionConflictError):
        second.chat("two")
    release.set()
    await stream.wait(1)
    await agent.aclose()


async def test_finished_session_frees_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path, max_session_concurrency=1)

    async def events(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield StreamEvent(event="message", data={"chunk": "ok", "run_id": "run-1"})
        yield StreamEvent(event="close", data={"reason": "done"})

    patch_stream(monkeypatch, agent, events)
    first = agent.session("first")
    await first.chat("one").wait(1)
    assert first.state is SessionState.DONE
    second = agent.session("second")
    await second.chat("two").wait(1)
    assert second.state is SessionState.DONE
    await agent.aclose()


async def test_negative_server_quota_is_unlimited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    agent._service_config = ServiceConfig({"client_max_session_concurrency": -1})
    release = asyncio.Event()
    patch_stream(monkeypatch, agent, blocking_stream(release))
    first = agent.session("first")
    second = agent.session("second")
    first_stream = first.chat("one")
    second_stream = second.chat("two")
    await first_stream.__anext__()
    await second_stream.__anext__()
    assert first.state is SessionState.STREAMING
    assert second.state is SessionState.STREAMING
    release.set()
    await first_stream.wait(1)
    await second_stream.wait(1)
    await agent.aclose()


@respx.mock
async def test_cold_start_recheck_enforces_server_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"client_max_session_concurrency": 1})
    )
    agent = make_agent(tmp_path)
    release = asyncio.Event()
    patch_stream(monkeypatch, agent, blocking_stream(release))
    first = agent.session("first")
    second = agent.session("second")
    first_stream = first.chat("one")
    await first_stream.__anext__()
    assert first.state is SessionState.STREAMING
    second_stream = second.chat("two")
    with pytest.raises(
        SessionConflictError, match="Maximum concurrent executing sessions reached: 1"
    ):
        await second_stream.__anext__()
    assert second.state is SessionState.ERROR
    assert route.call_count == 1
    release.set()
    await first_stream.wait(1)
    await agent.aclose()


@respx.mock
async def test_cold_start_config_failure_stays_unlimited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = respx.get(BASE + "/api/v1/config").mock(return_value=httpx.Response(500))
    agent = make_agent(tmp_path)
    release = asyncio.Event()
    patch_stream(monkeypatch, agent, blocking_stream(release))
    first = agent.session("first")
    second = agent.session("second")
    first_stream = first.chat("one")
    second_stream = second.chat("two")
    await first_stream.__anext__()
    await second_stream.__anext__()
    assert first.state is SessionState.STREAMING
    assert second.state is SessionState.STREAMING
    assert route.call_count == 1
    release.set()
    await first_stream.wait(1)
    await second_stream.wait(1)
    await agent.aclose()


async def test_occupancy_warning_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    agent = make_agent(tmp_path, max_session_concurrency=5)
    release = asyncio.Event()
    patch_stream(monkeypatch, agent, blocking_stream(release))
    first = agent.session("first")
    second = agent.session("second")
    first_stream = first.chat("one")
    await first_stream.__anext__()
    with caplog.at_level(logging.WARNING, logger="taiyiagent.agent"):
        second_stream = second.chat("two")
    assert "parallel execution may overwrite files" in caplog.text
    release.set()
    await first_stream.wait(1)
    await second_stream.wait(1)
    await agent.aclose()
