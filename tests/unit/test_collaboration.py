from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from taiyiagent.collaboration import (
    CollaborationPlugin,
    ResumeRequest,
    ScheduleCancel,
    SchedulePlugin,
    TaskDispatch,
)
from taiyiagent.collaboration.client import (
    _RECENT_PAGE_ROUNDS,
    connection_error_summary,
)
from taiyiagent.errors import ConfigurationError, TransportError


class FakeWebSocket:
    def __init__(self) -> None:
        self.incoming: asyncio.Queue[str | bytes | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = asyncio.Event()
        self.close_calls: list[tuple[int, str]] = []

    def feed(self, event: str, payload: dict[str, Any] | None = None) -> None:
        self.incoming.put_nowait(
            json.dumps({"type": "collaboration", "event": event, "payload": payload or {}})
        )

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls.append((code, reason))
        if not self.closed.is_set():
            self.closed.set()
            self.incoming.put_nowait(None)

    def __aiter__(self) -> FakeWebSocket:
        return self

    async def __anext__(self) -> str | bytes:
        message = await self.incoming.get()
        if message is None:
            raise StopAsyncIteration
        return message


async def wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(1):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.005)


async def _rest_down(path: str, body: dict[str, Any]) -> dict[str, Any]:
    raise TransportError("REST unavailable in this test")


def _plugin(**overrides: Any) -> CollaborationPlugin:
    values: dict[str, Any] = {
        "rest_poster": _rest_down,
        "base_url": "https://platform.example.test/root",
        "api_key": "token-1",
        "client_id": "client-1",
        "heartbeat_interval": 10.0,
        "inbound_silence_timeout": 30.0,
        "reconnect_delay": 0.01,
        "max_reconnect_delay": 0.02,
    }
    values.update(overrides)
    return CollaborationPlugin(**values)


@pytest.mark.asyncio
async def test_collaboration_is_passive_until_started(monkeypatch: pytest.MonkeyPatch) -> None:
    connections = 0

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        nonlocal connections
        connections += 1
        return FakeWebSocket()

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin()
    await asyncio.sleep(0)
    assert connections == 0
    assert not plugin.is_running
    await plugin.aclose()


@pytest.mark.asyncio
async def test_ready_session_recent_and_no_register_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    captured: list[tuple[str, dict[str, Any]]] = []
    ready = asyncio.Event()

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        captured.append((url, kwargs))
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin(credential_headers={"X-Credential": "secret"})
    plugin.on_connection_ready(lambda payload: ready.set())
    assert not await plugin.send_session_update("session-1")
    await plugin.start()
    await wait_until(lambda: len(captured) == 1)
    assert not websocket.sent
    websocket.feed("connection.ready", {"client_id": "client-1"})
    await asyncio.wait_for(ready.wait(), timeout=1)
    await wait_until(lambda: len(websocket.sent) == 3)
    assert [item["event"] for item in websocket.sent] == [
        "session.update",
        "tasks.fetch_recent",
        "schedule_runs.fetch_recent",
    ]
    query = parse_qs(urlsplit(captured[0][0]).query)
    assert "__TOKEN__" not in query  # 令牌只走 Bearer 头（与 Java SDK 对齐）
    assert query["device-type"] == ["python"]
    assert query["connection-role"] == ["collaboration_worker"]
    assert "task.remote_task.v1" in query["capabilities"][0]
    assert "notification.v1" in query["capabilities"][0]
    assert "agent_loop.resume.v1" in query["capabilities"][0]
    assert captured[0][1]["additional_headers"] == {
        "X-Credential": "secret",
        "Authorization": "Bearer token-1",
    }
    await plugin.aclose()


@pytest.mark.asyncio
async def test_dispatch_versions_ack_and_rejected_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    accepted: list[TaskDispatch] = []
    allow = True

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return websocket

    async def dispatch(task: TaskDispatch) -> bool:
        accepted.append(task)
        return allow

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin().on_task_dispatch(dispatch)
    await plugin.start()
    await wait_until(lambda: plugin._websocket is websocket)
    payload = {
        "task_id": "task-1",
        "task_kind": "remote_task",
        "version": 2,
        "source_principal_type": "system",
        "command_payload": {"flow_id": "flow-1", "input_value": "run"},
    }
    allow = False
    websocket.feed("task.dispatch", payload)
    await wait_until(lambda: len(accepted) == 1)
    assert not websocket.sent
    allow = True
    websocket.feed("task.dispatch", payload)
    websocket.feed("task.dispatch", payload)
    await wait_until(lambda: len(websocket.sent) == 1)
    assert len(accepted) == 2
    assert websocket.sent[0]["event"] == "task.ack"
    assert websocket.sent[0]["payload"]["expected_version"] == 2
    payload["version"] = 3
    payload["source_principal_type"] = "user"
    websocket.feed("task.dispatch", payload)
    await wait_until(lambda: len(websocket.sent) == 2)
    assert "expected_version" not in websocket.sent[1]["payload"]
    assert len(accepted) == 3
    await plugin.aclose()


@pytest.mark.asyncio
async def test_recent_tasks_only_execute_pending_and_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    accepted: list[str] = []
    snapshots: list[str] = []

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin().on_task_dispatch(lambda task: accepted.append(task.task_id) or True)
    plugin.on_task_snapshot(lambda task: snapshots.append(str(task["task_id"])))
    await plugin.start()
    await wait_until(lambda: plugin._websocket is websocket)
    websocket.feed("connection.ready", {"client_id": "client-1"})
    await wait_until(lambda: len(websocket.sent) == 2)
    # Reconnect backlog: the worker role pulls pending tasks and the schedule
    # cancel backlog side by side, both with offset pagination (D2 / D6).
    assert [(item["event"], item["payload"]) for item in websocket.sent] == [
        ("tasks.fetch_recent", {"limit": 20, "offset": 0}),
        ("schedule_runs.fetch_recent", {"limit": 20, "offset": 0}),
    ]
    websocket.feed(
        "tasks.recent",
        {
            "offset": 0,
            "limit": 20,
            "total": 3,
            "tasks": [
                {"task_id": "pending", "status": "pending", "version": 1},
                {"task_id": "running", "status": "running", "version": 1},
                {
                    "task_id": "cancelled",
                    "status": "pending",
                    "cancel_requested_at": "2026-11-14T00:00:00Z",
                },
            ],
        },
    )
    await wait_until(lambda: accepted == ["pending"] and len(snapshots) == 3)
    assert snapshots == ["pending", "running", "cancelled"]
    # offset + size reached total: only the dispatch ack follows, no further page.
    await asyncio.sleep(0.02)
    assert [item["event"] for item in websocket.sent] == [
        "tasks.fetch_recent",
        "schedule_runs.fetch_recent",
        "task.ack",
    ]
    await plugin.aclose()


@pytest.mark.asyncio
async def test_recent_tasks_offset_paging_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    """D2: the backend returns offset/limit/total instead of next_cursor."""
    websocket = FakeWebSocket()

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin()
    await plugin.start()
    websocket.feed("connection.ready", {"client_id": "client-1"})
    await wait_until(lambda: len(websocket.sent) == 2)
    sent = websocket.sent

    def fetches() -> list[dict[str, Any]]:
        return [item["payload"] for item in sent if item["event"] == "tasks.fetch_recent"]

    def page(offset: int, size: int, **extra: Any) -> None:
        websocket.feed(
            "tasks.recent",
            {
                "offset": offset,
                "limit": 20,
                "tasks": [{"task_id": f"t{offset}-{n}"} for n in range(size)],
                **extra,
            },
        )

    # Three pages with total: stops once offset + size reaches total.
    page(0, 20, total=50)
    await wait_until(lambda: len(fetches()) == 2)
    assert fetches()[1] == {"limit": 20, "offset": 20}
    page(20, 20, total=50)
    await wait_until(lambda: len(fetches()) == 3)
    page(40, 10, total=50)
    await asyncio.sleep(0.02)
    assert len(fetches()) == 3

    # Without total: a full page means more, a short page means the end.
    websocket.feed("tasks.recent", {"offset": 0, "limit": 20, "tasks": [{"task_id": "a"}] * 20})
    await wait_until(lambda: len(fetches()) == 4)
    websocket.feed("tasks.recent", {"offset": 20, "limit": 20, "tasks": [{"task_id": "b"}] * 5})
    await asyncio.sleep(0.02)
    assert len(fetches()) == 4

    # An empty page stops even when total claims there is more.
    websocket.feed("tasks.recent", {"offset": 0, "limit": 20, "total": 99, "tasks": []})
    await asyncio.sleep(0.02)
    assert len(fetches()) == 4

    # A backend that always reports more is cut off after the page-round cap.
    for _ in range(70):
        websocket.feed(
            "tasks.recent",
            {"offset": 0, "limit": 20, "total": 10**9, "tasks": [{"task_id": "c"}] * 20},
        )
        await asyncio.sleep(0.001)
    await asyncio.sleep(0.05)
    # Six pages were already handled on this connection before the loop.
    assert len(fetches()) == 4 + (_RECENT_PAGE_ROUNDS - 6)
    await plugin.aclose()


@pytest.mark.asyncio
async def test_schedule_cancel_push_and_redelivery_dedupe(monkeypatch: pytest.MonkeyPatch) -> None:
    """D6/G2: schedule_task.cancel reaches the handler anchored on
    run_record_id; schedule_runs.recent replays only persisted cancels and
    drops duplicates by cancel_request_id."""
    websocket = FakeWebSocket()
    cancels: list[ScheduleCancel] = []

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin().on_schedule_cancel(lambda cancel: cancels.append(cancel))
    await plugin.start()
    websocket.feed("connection.ready", {"client_id": "client-1"})
    await wait_until(lambda: len(websocket.sent) == 2)

    cancel = {
        "schedule_id": "schedule-1",
        "run_record_id": "run-1",
        "cancel_request_id": "cancel-1",
        "cancel_requested_at": "2026-12-11T00:00:00Z",
    }
    websocket.feed("schedule_task.cancel", cancel)
    websocket.feed("schedule_task.cancel", {"schedule_id": "schedule-2"})
    await wait_until(lambda: len(cancels) == 1)
    assert cancels[0].run_record_id == "run-1"
    assert cancels[0].cancel_request_id == "cancel-1"

    runs = [
        dict(cancel),
        # A run without a cancel is not part of the cancel backlog (Q3=A).
        {"schedule_id": "schedule-3", "run_record_id": "run-3"},
        {"schedule_id": "schedule-4", "run_record_id": "run-4", "cancel_request_id": "cancel-2"},
    ]
    websocket.feed("schedule_runs.recent", {"offset": 0, "limit": 20, "total": 4, "runs": runs})
    # A live push is not claimed by the redelivery set (Java parity); the
    # executor treats a repeated cancel_request_id as idempotent.
    await wait_until(lambda: len(cancels) == 3)
    await wait_until(lambda: len(websocket.sent) == 3)
    assert websocket.sent[2]["event"] == "schedule_runs.fetch_recent"
    assert websocket.sent[2]["payload"] == {"limit": 20, "offset": 3}
    # The next page repeats cancel-1: dropped by cancel_request_id.
    websocket.feed(
        "schedule_runs.recent", {"offset": 3, "limit": 20, "total": 4, "runs": [dict(cancel)]}
    )
    await asyncio.sleep(0.02)
    assert [item.cancel_request_id for item in cancels] == ["cancel-1", "cancel-1", "cancel-2"]
    assert len(websocket.sent) == 3
    await plugin.aclose()


@pytest.mark.asyncio
async def test_schedule_envelopes_carry_task_id_and_optional_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 24.1 (D1): the backend validate_client_event requires task_id on
    every task.* event, so a schedule envelope repeats run_record_id there."""
    websocket = FakeWebSocket()

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin()
    await plugin.start()
    await wait_until(lambda: plugin._websocket is websocket)
    envelope = {
        "schedule_id": "schedule-1",
        "run_record_id": "run-1",
        "task_type": "schedule",
        "task_id": "run-1",
    }
    assert await plugin.send_schedule_ack("schedule-1", "run-1")
    assert await plugin.send_schedule_status("schedule-1", "run-1", "running")
    assert await plugin.send_schedule_status("schedule-1", "run-1", "timeout", duration_ms=1500)
    # Non-positive duration and empty cancel id are omitted from the wire.
    assert await plugin.send_schedule_status("schedule-1", "run-1", "running", duration_ms=0)
    assert await plugin.send_schedule_result("schedule-1", "run-1", {"text": "done"})
    assert await plugin.send_schedule_error("schedule-1", "run-1", "boom __TOKEN__=leaked")
    assert await plugin.send_schedule_status(
        "schedule-1", "run-1", "cancelled", cancel_request_id="cancel-1"
    )
    sent = [
        (item["event"], item["payload"])
        for item in websocket.sent
        if item["event"].startswith("task.")
    ]
    assert [item[0] for item in sent] == [
        "task.ack",
        "task.status",
        "task.status",
        "task.status",
        "task.result",
        "task.error",
        "task.status",
    ]
    for _, payload in sent:
        assert {key: payload[key] for key in envelope} == envelope
    assert sent[1][1] == {**envelope, "status": "running"}
    assert sent[2][1] == {**envelope, "status": "timeout", "duration_ms": 1500}
    assert sent[3][1] == {**envelope, "status": "running"}
    assert sent[4][1] == {**envelope, "result": {"text": "done"}}
    assert sent[5][1] == {
        **envelope,
        "error": "boom __TOKEN__=<redacted>",
    } or "leaked" not in json.dumps(sent[5][1])
    assert sent[6][1] == {**envelope, "status": "cancelled", "cancel_request_id": "cancel-1"}
    await plugin.aclose()


@pytest.mark.asyncio
async def test_schedule_dispatch_release_cancel_ping_and_kicked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    tasks: list[TaskDispatch] = []
    cancels: list[str] = []
    releases: list[str] = []
    kicked = asyncio.Event()

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin().on_task_dispatch(lambda task: tasks.append(task) or True)
    plugin.on_task_cancel(lambda cancel: cancels.append(cancel.task_id))
    plugin.on_release(lambda release: releases.append(release.version))
    plugin.on_kicked(lambda reason: kicked.set())
    await plugin.start()
    await wait_until(lambda: plugin._websocket is websocket)
    schedule = {"schedule_id": "schedule-1", "run_record_id": "run-1"}
    websocket.feed("schedule_task.dispatch", schedule)
    websocket.feed("schedule_task.dispatch", schedule)
    websocket.feed("connection.ping")
    websocket.feed("release.push", {"version": "v2"})
    websocket.feed("task.cancel", {"task_id": "task-1"})
    websocket.feed("connection.kicked", {"reason": "replaced"})
    await asyncio.wait_for(kicked.wait(), timeout=1)
    await wait_until(lambda: len(websocket.sent) == 2)
    assert len(tasks) == 1
    assert tasks[0].task_type == "schedule"
    assert websocket.sent[0]["payload"] == {
        **schedule,
        "task_type": "schedule",
        "task_id": "run-1",
    }
    assert websocket.sent[1]["event"] == "connection.pong"
    assert releases == ["v2"]
    assert cancels == ["task-1"]
    assert not plugin.is_running
    await plugin.aclose()


@pytest.mark.asyncio
async def test_reconnect_refreshes_token_and_close_cancels_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websockets = [FakeWebSocket(), FakeWebSocket()]
    urls: list[str] = []
    headers_seen: list[str] = []
    tokens = iter(("token-1", "token-2"))
    connected_twice = asyncio.Event()
    task_started = asyncio.Event()
    task_cancelled = asyncio.Event()

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        urls.append(url)
        # 令牌每次重连动态取最新值注入 Bearer 头，URL 不携带令牌（与 Java 对齐）
        assert "__TOKEN__" not in url
        headers_seen.append(kwargs["additional_headers"]["Authorization"])
        if len(urls) == 2:
            connected_twice.set()
        return websockets[len(urls) - 1]

    async def handler(task: TaskDispatch) -> None:
        task_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            task_cancelled.set()
            raise

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin(access_token=lambda: next(tokens), api_key=None)
    plugin.on_task(handler)
    await plugin.start()
    await wait_until(lambda: len(urls) == 1)
    websockets[0].feed("task.dispatch", {"task_id": "task-1", "version": 1})
    await asyncio.wait_for(task_started.wait(), timeout=1)
    await websockets[0].close()
    await asyncio.wait_for(connected_twice.wait(), timeout=1)
    assert headers_seen == ["Bearer token-1", "Bearer token-2"]
    assert all("__TOKEN__" not in url for url in urls)
    await plugin.aclose()
    await asyncio.wait_for(task_cancelled.wait(), timeout=1)
    assert plugin.task_count == 0


@pytest.mark.asyncio
async def test_heartbeat_and_inbound_silence_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin(heartbeat_interval=0.01, inbound_silence_timeout=0.03)
    await plugin.start()
    await wait_until(lambda: plugin._websocket is websocket)
    websocket.feed("connection.ready")
    await wait_until(lambda: any(item["event"] == "connection.ping" for item in websocket.sent))
    await asyncio.wait_for(websocket.closed.wait(), timeout=1)
    await wait_until(lambda: plugin._websocket is None)
    assert websocket.close_calls == [(1012, "inbound silence")]
    await plugin.aclose()


@pytest.mark.asyncio
async def test_connection_lost_fires_once_per_established_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sockets = [FakeWebSocket(), FakeWebSocket()]
    lost = 0

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return sockets.pop(0) if sockets else FakeWebSocket()

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin()

    def on_lost() -> None:
        nonlocal lost
        lost += 1

    plugin.on_connection_lost(on_lost)
    await plugin.start()
    await wait_until(lambda: plugin._websocket is not None)
    # Socket ends before connection.ready: never connected, no lost event.
    await sockets[0].close()
    await wait_until(lambda: plugin._websocket is not None and lost == 0)
    second = plugin._websocket
    assert second is not None
    second.feed("connection.ready")
    await wait_until(lambda: plugin.is_connected)
    await second.close()
    await wait_until(lambda: lost == 1)
    # Reconnect wait must not fire additional lost events.
    await asyncio.sleep(0.05)
    assert lost == 1
    await plugin.aclose()


@pytest.mark.asyncio
async def test_connection_lost_on_inbound_silence_and_observer_errors_are_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin(heartbeat_interval=0.01, inbound_silence_timeout=0.03)
    lost = 0

    def on_lost() -> None:
        nonlocal lost
        lost += 1
        raise RuntimeError("observer exploded")

    plugin.on_connection_lost(on_lost)
    await plugin.start()
    await wait_until(lambda: plugin._websocket is websocket)
    websocket.feed("connection.ready")
    await wait_until(lambda: plugin.is_connected)
    await asyncio.wait_for(websocket.closed.wait(), timeout=1)
    await wait_until(lambda: lost >= 1)
    # Observer failure must not break the reconnect loop.
    assert plugin.is_running
    await plugin.aclose()


@pytest.mark.asyncio
async def test_task_status_carries_status_payload_and_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # D-AI4-CANCEL (Java 0a75f3a): cancelled confirmation rides task.status
    # with status_payload.cancel_request_id and the snapshot expected_version.
    websocket = FakeWebSocket()
    plugin = await _started_plugin(monkeypatch, websocket)
    websocket.feed("connection.ready")
    await wait_until(lambda: plugin.is_connected)
    assert await plugin.send_task_status(
        "task-1", "cancelled", 9, {"cancel_request_id": "cancel-1"}
    )
    envelope = websocket.sent[-1]
    assert envelope["event"] == "task.status"
    assert envelope["payload"] == {
        "task_id": "task-1",
        "status": "cancelled",
        "status_payload": {"cancel_request_id": "cancel-1"},
        "expected_version": 9,
    }
    await plugin.aclose()


@pytest.mark.asyncio
async def test_task_status_without_socket_raises_instead_of_silent_drop() -> None:
    # Terminal confirmations must be deliverable: no socket -> raise so the
    # caller enters REPORT_UNKNOWN compensation (never a silent False).
    from taiyiagent.errors import TransportError

    plugin = _plugin()
    with pytest.raises(TransportError, match="undeliverable"):
        await plugin.send_task_status("task-1", "cancelled", None, {"cancel_request_id": "c"})
    await plugin.aclose()


class RecordingCollaboration:
    def __init__(self) -> None:
        self.results: list[tuple[str, Any]] = []
        self.errors: list[tuple[str, str]] = []
        self.reported = asyncio.Event()

    async def send_task_result(self, task_id: str, result: Any) -> bool:
        self.results.append((task_id, result))
        self.reported.set()
        return True

    async def send_task_error(self, task_id: str, error: str) -> bool:
        self.errors.append((task_id, error))
        self.reported.set()
        return True


@pytest.mark.asyncio
async def test_schedule_once_success_failure_and_close() -> None:
    collaboration = RecordingCollaboration()
    plugin = SchedulePlugin(collaboration)  # type: ignore[arg-type]
    plugin.schedule_once("once", lambda: None, delay=0)
    await asyncio.wait_for(collaboration.reported.wait(), timeout=1)
    assert collaboration.results == [("once", "completed")]
    assert plugin.task_count == 0

    collaboration.reported.clear()

    def fail() -> None:
        raise ValueError("bad schedule")

    plugin.schedule_once("failure", fail, delay=0)
    await asyncio.wait_for(collaboration.reported.wait(), timeout=1)
    assert collaboration.errors == [("failure", "bad schedule")]

    started = asyncio.Event()

    async def recurring() -> None:
        started.set()

    plugin.schedule("periodic", recurring, initial_delay=0, period=0.01)
    await asyncio.wait_for(started.wait(), timeout=1)
    assert plugin.cancel("periodic")
    assert not plugin.cancel("periodic")
    await plugin.aclose()
    assert plugin.task_count == 0


async def _started_plugin(
    monkeypatch: pytest.MonkeyPatch, websocket: FakeWebSocket, **overrides: Any
) -> CollaborationPlugin:
    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin(**overrides)
    await plugin.start()
    await wait_until(lambda: plugin._websocket is not None)
    return plugin


@pytest.mark.asyncio
async def test_notification_deliver_acks_unconditionally_and_dedups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    received: list[dict[str, Any]] = []
    plugin = await _started_plugin(monkeypatch, websocket)
    plugin.on_notification(received.append)
    payload = {
        "notification_id": "n-1",
        "delivery_id": "d-1",
        "intent": "notice",
        "title": "审批提醒",
        "delivery": {"status": "pending", "ack_at": None, "read_at": None},
    }
    websocket.feed("notification.deliver", payload)
    websocket.feed("notification.deliver", payload)
    await wait_until(lambda: len(websocket.sent) == 2)
    assert len(received) == 1
    assert received[0]["notification_id"] == "n-1"
    assert received[0]["title"] == "审批提醒"
    for ack in websocket.sent:
        assert ack["event"] == "notification.ack"
        assert ack["payload"] == {"delivery_id": "d-1"}

    websocket.feed("notification.deliver", {"notification_id": "n-2"})
    await asyncio.sleep(0.02)
    assert len(websocket.sent) == 2
    assert len(received) == 1
    await plugin.aclose()


@pytest.mark.asyncio
async def test_notification_recent_acks_only_unacked_and_dedups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    received: list[dict[str, Any]] = []
    plugin = await _started_plugin(monkeypatch, websocket)
    plugin.on_notification(received.append)
    assert await plugin.fetch_recent_notifications(50)
    request = websocket.sent.pop()
    assert request["event"] == "notification.fetch_recent"
    assert request["payload"] == {"limit": 50, "unread_only": True, "unacked_only": True}
    websocket.feed(
        "notification.recent",
        {
            "notifications": [
                {"notification_id": "n-1", "delivery_id": "d-1", "delivery": {"ack_at": None}},
                {
                    "notification_id": "n-2",
                    "delivery_id": "d-2",
                    "delivery": {"ack_at": "2026-11-21T10:00:00+00:00"},
                },
                {"notification_id": "n-3", "delivery_id": "d-3"},
                {"notification_id": "n-4"},
                "not-an-object",
            ],
            "next_cursor": "cursor-2",
        },
    )
    await wait_until(lambda: len(received) == 3 and len(websocket.sent) == 3)
    assert [item["payload"]["delivery_id"] for item in websocket.sent[:2]] == ["d-1", "d-3"]
    assert all(item["event"] == "notification.ack" for item in websocket.sent[:2])
    # oldest-first pages are chained along next_cursor
    chained = websocket.sent[2]
    assert chained["event"] == "notification.fetch_recent"
    assert chained["payload"] == {
        "limit": 50,
        "unread_only": True,
        "unacked_only": True,
        "cursor": "cursor-2",
    }

    websocket.sent.clear()
    websocket.feed("notification.recent", {"notifications": [], "next_cursor": "cursor-3"})
    await asyncio.sleep(0.02)
    assert websocket.sent[0]["payload"]["cursor"] == "cursor-3"

    # a cursor that does not advance stops the chain
    websocket.sent.clear()
    websocket.feed("notification.recent", {"notifications": [], "next_cursor": "cursor-3"})
    await asyncio.sleep(0.02)
    assert websocket.sent == []

    websocket.feed("notification.deliver", {"notification_id": "n-1", "delivery_id": "d-1"})
    await wait_until(lambda: len(websocket.sent) == 1)
    assert len(received) == 3
    assert websocket.sent[0]["event"] == "notification.ack"
    assert websocket.sent[0]["payload"] == {"delivery_id": "d-1"}
    await plugin.aclose()


@pytest.mark.asyncio
async def test_resume_ack_prefers_rest_and_suppresses_redelivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Java f85c875: the REST resume-notification-ack is the primary channel
    # (the Electron call); no WS frame is sent when it settles.
    websocket = FakeWebSocket()
    posted: list[tuple[str, dict[str, Any]]] = []

    async def poster(path: str, body: dict[str, Any]) -> dict[str, Any]:
        posted.append((path, body))
        return {"acknowledged": True}

    plugin = await _started_plugin(monkeypatch, websocket, rest_poster=poster)
    received: list[ResumeRequest] = []

    async def on_resume(request: ResumeRequest) -> None:
        received.append(request)
        await plugin.send_resume_notification_ack(
            request.notification_id, request.checkpoint_id, request.checkpoint_version, "accepted"
        )

    plugin.on_resume_requested(on_resume)
    payload = {
        "notification_id": "checkpoint/1:4",
        "checkpoint_id": "checkpoint/1",
        "checkpoint_version": 4,
        "session_id": "session-1",
    }
    websocket.feed("agent_loop.resume_requested", payload)
    await wait_until(lambda: len(received) == 1 and len(posted) == 1)
    assert posted[0] == (
        "/api/v1/run/checkpoints/checkpoint%2F1/resume-notification-ack",
        {"notification_id": "checkpoint/1:4", "checkpoint_version": 4, "client_id": "client-1"},
    )
    websocket.feed("agent_loop.resume_requested", payload)
    await asyncio.sleep(0.02)
    assert len(received) == 1
    assert len(posted) == 1
    assert websocket.sent == []
    await plugin.aclose()


@pytest.mark.asyncio
async def test_unsettled_resume_ack_releases_the_receipt_claim() -> None:
    # Neither channel settles (no socket, REST unavailable): the ack returns
    # False and the platform's redelivery must reach the handler again.
    plugin = _plugin()
    received: list[ResumeRequest] = []
    plugin.on_resume_requested(received.append)
    payload: dict[str, Any] = {
        "notification_id": "checkpoint-1:4",
        "checkpoint_id": "checkpoint-1",
        "checkpoint_version": 4,
    }
    assert not await plugin.send_resume_notification_ack("checkpoint-1:4", "checkpoint-1", 4)
    await plugin._resume_requested(payload)
    await plugin._resume_requested(payload)
    assert len(received) == 2
    await plugin.aclose()


@pytest.mark.asyncio
async def test_notification_replay_is_capped_per_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("taiyiagent.collaboration.client._MAX_NOTIFICATION_PAGES", 3)
    websocket = FakeWebSocket()
    plugin = await _started_plugin(monkeypatch, websocket)
    assert await plugin.fetch_recent_notifications(50)
    websocket.sent.clear()
    for index in range(10):
        websocket.feed("notification.recent", {"notifications": [], "next_cursor": f"c{index}"})
        await asyncio.sleep(0.005)
    # the first page plus at most two chained pages: three pages in total
    assert len(websocket.sent) == 2
    assert websocket.sent[-1]["payload"]["cursor"] == "c1"


@pytest.mark.asyncio
async def test_notification_handler_failure_keeps_claim_and_acks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    calls = 0

    async def handler(payload: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("notification bootstrap failed")

    plugin = await _started_plugin(monkeypatch, websocket)
    plugin.on_notification(handler)
    websocket.feed("notification.deliver", {"delivery_id": "d-1"})
    websocket.feed("notification.deliver", {"delivery_id": "d-1"})
    await wait_until(lambda: len(websocket.sent) == 2)
    assert calls == 1
    assert all(item["event"] == "notification.ack" for item in websocket.sent)
    await plugin.aclose()


@pytest.mark.asyncio
async def test_notification_read_and_fetch_recent_use_backend_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    plugin = await _started_plugin(monkeypatch, websocket)

    assert await plugin.mark_notification_read("d-1")
    assert websocket.sent[-1] == {
        "type": "collaboration",
        "event": "notification.read",
        "payload": {"delivery_id": "d-1"},
    }
    with pytest.raises(ValueError):
        await plugin.mark_notification_read(" ")

    assert await plugin.fetch_recent_notifications(50, "d-2")
    assert websocket.sent[-1]["event"] == "notification.fetch_recent"
    assert websocket.sent[-1]["payload"] == {
        "limit": 50,
        "unread_only": True,
        "unacked_only": True,
        "cursor": "d-2",
    }

    assert await plugin.fetch_recent_notifications(100)
    assert websocket.sent[-1]["payload"] == {
        "limit": 100,
        "unread_only": True,
        "unacked_only": True,
    }

    assert await plugin.fetch_recent_notifications(10, "  ")
    assert websocket.sent[-1]["payload"] == {"limit": 10, "unread_only": True, "unacked_only": True}

    with pytest.raises(ValueError):
        await plugin.fetch_recent_notifications(0)
    with pytest.raises(ValueError):
        await plugin.fetch_recent_notifications(101)
    await plugin.aclose()


@pytest.mark.asyncio
async def test_notification_dedup_lru_evicts_eldest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    received: list[dict[str, Any]] = []
    plugin = await _started_plugin(monkeypatch, websocket)
    plugin.on_notification(received.append)
    for index in range(1001):
        websocket.feed("notification.deliver", {"delivery_id": f"d-{index}"})
    await wait_until(lambda: len(received) == 1001)

    websocket.feed("notification.deliver", {"delivery_id": "d-0"})
    await wait_until(lambda: len(received) == 1002)
    websocket.feed("notification.deliver", {"delivery_id": "d-1000"})
    await asyncio.sleep(0.02)
    assert len(received) == 1002
    await plugin.aclose()


@pytest.mark.asyncio
async def test_cli_tunnel_and_unknown_events_are_ignored(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    websocket = FakeWebSocket()
    received: list[dict[str, Any]] = []
    plugin = await _started_plugin(monkeypatch, websocket)
    plugin.on_notification(received.append)
    caplog.set_level(logging.DEBUG, logger="taiyiagent.collaboration.client")
    for event in (
        "agent_loop.persistence_activate",
        "agent_loop.persistence_active",
        "agent_loop.event",
        "totally.unknown",
    ):
        websocket.feed(event, {"x": 1})
    await asyncio.sleep(0.02)
    assert not websocket.sent
    assert not received
    messages = [record.getMessage() for record in caplog.records]
    assert sum("Ignoring CLI-tunnel agent_loop event" in message for message in messages) == 3
    assert any("Unhandled collaboration event: totally.unknown" in message for message in messages)
    await plugin.aclose()


@pytest.mark.asyncio
async def test_resume_request_delivers_typed_fields_and_dedups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    received: list[ResumeRequest] = []
    plugin = await _started_plugin(monkeypatch, websocket)
    plugin.on_resume_requested(received.append)
    payload = {
        "notification_id": "checkpoint-1:4",
        "checkpoint_id": "checkpoint-1",
        "checkpoint_version": 4,
        "session_id": "session-1",
        "run_id": "run-1",
        "flow_id": "flow-1",
        "resume_stage": "tool_results",
        "reason": "tool_results_ready",
        "expires_at": "2099-01-01T00:00:00+00:00",
    }
    websocket.feed("agent_loop.resume_requested", payload)
    websocket.feed("agent_loop.resume_requested", payload)
    # The handler below never acks, so the receipt claim is released and the
    # platform's redelivery must reach it again.
    await wait_until(lambda: len(received) == 2)
    await asyncio.sleep(0.02)
    assert len(received) == 2
    request = received[0]
    assert request.notification_id == "checkpoint-1:4"
    assert request.checkpoint_id == "checkpoint-1"
    assert request.checkpoint_version == 4
    assert request.session_id == "session-1"
    assert request.run_id == "run-1"
    assert request.flow_id == "flow-1"
    assert request.resume_stage == "tool_results"
    assert request.reason == "tool_results_ready"
    assert request.expires_at == "2099-01-01T00:00:00+00:00"
    assert request.payload == payload
    assert not websocket.sent

    assert await plugin.send_resume_notification_ack(
        "checkpoint-1:4", "checkpoint-1", 4, "accepted"
    )
    assert websocket.sent[-1] == {
        "type": "collaboration",
        "event": "agent_loop.resume_notification_ack",
        "payload": {
            "notification_id": "checkpoint-1:4",
            "checkpoint_id": "checkpoint-1",
            "checkpoint_version": 4,
            "result": "accepted",
        },
    }

    # once the ack settled, the same notification_id is suppressed
    websocket.feed("agent_loop.resume_requested", payload)
    await asyncio.sleep(0.02)
    assert len(received) == 2
    assert len(websocket.sent) == 1
    await plugin.aclose()


@pytest.mark.asyncio
async def test_resume_request_without_handler_acks_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    plugin = await _started_plugin(monkeypatch, websocket)
    websocket.feed(
        "agent_loop.resume_requested",
        {"notification_id": "n-1", "checkpoint_id": "checkpoint-1", "checkpoint_version": 2},
    )
    await wait_until(lambda: len(websocket.sent) == 1)
    assert websocket.sent[0]["event"] == "agent_loop.resume_notification_ack"
    assert websocket.sent[0]["payload"]["result"] == "ignored_unsupported"
    await plugin.aclose()


@pytest.mark.asyncio
async def test_resume_request_expired_stale_and_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    received: list[ResumeRequest] = []
    plugin = await _started_plugin(monkeypatch, websocket)
    plugin.on_resume_requested(received.append)
    websocket.feed(
        "agent_loop.resume_requested",
        {
            "notification_id": "n-expired",
            "checkpoint_id": "checkpoint-1",
            "checkpoint_version": 2,
            "expires_at": "2000-01-01T00:00:00+00:00",
        },
    )
    websocket.feed(
        "agent_loop.checkpoint_state", {"checkpoint_id": "checkpoint-2", "checkpoint_version": 8}
    )
    websocket.feed(
        "agent_loop.resume_requested",
        {"notification_id": "n-stale", "checkpoint_id": "checkpoint-2", "checkpoint_version": 7},
    )
    websocket.feed(
        "agent_loop.resume_requested",
        {"notification_id": "n-equal", "checkpoint_id": "checkpoint-2", "checkpoint_version": 8},
    )
    websocket.feed(
        "agent_loop.resume_requested",
        {
            "notification_id": "n-bad-date",
            "checkpoint_id": "checkpoint-9",
            "checkpoint_version": 1,
            "expires_at": "not-a-date",
        },
    )
    websocket.feed(
        "agent_loop.resume_requested",
        {"notification_id": "n-invalid", "checkpoint_id": "checkpoint-3"},
    )
    websocket.feed(
        "agent_loop.resume_requested",
        {
            "notification_id": "n-invalid-2",
            "checkpoint_id": "checkpoint-3",
            "checkpoint_version": 0,
        },
    )
    websocket.feed(
        "agent_loop.resume_requested",
        {"notification_id": " ", "checkpoint_id": "checkpoint-3", "checkpoint_version": 1},
    )
    await wait_until(lambda: len(received) >= 2)
    await asyncio.sleep(0.02)
    assert [request.notification_id for request in received] == ["n-equal", "n-bad-date"]
    acks = [
        item for item in websocket.sent if item["event"] == "agent_loop.resume_notification_ack"
    ]
    assert [(ack["payload"]["notification_id"], ack["payload"]["result"]) for ack in acks] == [
        ("n-expired", "ignored_expired"),
        ("n-stale", "ignored_stale"),
    ]
    await plugin.aclose()


@pytest.mark.asyncio
async def test_resume_handler_failure_allows_redelivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    attempts = 0
    received: list[ResumeRequest] = []

    async def handler(request: ResumeRequest) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("resume bootstrap failed")
        received.append(request)

    plugin = await _started_plugin(monkeypatch, websocket)
    plugin.on_resume_requested(handler)
    payload = {
        "notification_id": "n-redeliver",
        "checkpoint_id": "checkpoint-1",
        "checkpoint_version": 3,
        "session_id": "session-1",
    }
    websocket.feed("agent_loop.resume_requested", payload)
    websocket.feed("agent_loop.resume_requested", payload)
    await wait_until(lambda: len(received) == 1)
    assert attempts == 2
    assert not websocket.sent
    await plugin.aclose()


@pytest.mark.asyncio
async def test_checkpoint_state_merges_max_and_origin_available_passes_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    states: list[dict[str, Any]] = []
    origins: list[dict[str, Any]] = []
    received: list[ResumeRequest] = []
    plugin = await _started_plugin(monkeypatch, websocket)
    plugin.on_checkpoint_state(states.append)
    plugin.on_origin_available(origins.append)
    plugin.on_resume_requested(received.append)
    websocket.feed("agent_loop.checkpoint_state", {"checkpoint_id": "c-1", "checkpoint_version": 5})
    websocket.feed("agent_loop.checkpoint_state", {"checkpoint_id": "c-1", "checkpoint_version": 3})
    websocket.feed("agent_loop.checkpoint_state", {"checkpoint_id": "c-1", "checkpoint_version": 9})
    websocket.feed("agent_loop.checkpoint_state", {"checkpoint_id": "", "checkpoint_version": 5})
    websocket.feed("agent_loop.origin_available", {"session_id": "session-1"})
    await wait_until(lambda: len(states) == 4 and len(origins) == 1)
    assert plugin._checkpoint_versions == {"c-1": 9}
    assert origins[0] == {"session_id": "session-1"}

    websocket.feed(
        "agent_loop.resume_requested",
        {"notification_id": "n-1", "checkpoint_id": "c-1", "checkpoint_version": 8},
    )
    await wait_until(lambda: len(websocket.sent) == 1)
    assert websocket.sent[0]["payload"]["result"] == "ignored_stale"
    assert not received
    await plugin.aclose()


@pytest.mark.asyncio
async def test_resume_ack_requires_ids_and_omits_blank_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    plugin = await _started_plugin(monkeypatch, websocket)
    with pytest.raises(ValueError):
        await plugin.send_resume_notification_ack(" ", "c-1", 1)
    with pytest.raises(ValueError):
        await plugin.send_resume_notification_ack("n-1", " ", 1)
    assert await plugin.send_resume_notification_ack("n-1", "c-1", 2)
    assert websocket.sent[-1]["payload"] == {
        "notification_id": "n-1",
        "checkpoint_id": "c-1",
        "checkpoint_version": 2,
    }
    assert await plugin.send_resume_notification_ack("n-1", "c-1", 2, "  ")
    assert "result" not in websocket.sent[-1]["payload"]
    await plugin.aclose()


def test_device_name_rides_the_handshake_only_when_configured() -> None:
    plain = _plugin()._build_websocket_url()
    assert "device-name=" not in plain
    named = _plugin(device_name="my worker")._build_websocket_url()
    assert parse_qs(urlsplit(named).query)["device-name"] == ["my worker"]
    tunnel = _plugin(device_name="my worker", instance_id="inst-1")._build_websocket_url()
    query = urlsplit(tunnel).query
    assert (
        query.index("instance-id=")
        < query.index("device-name=my+worker")
        < query.index("capabilities=")
    )
    with pytest.raises(ConfigurationError, match="device_name must not be blank"):
        _plugin(device_name=" ")


@pytest.mark.asyncio
async def test_read_sync_is_logged_once_then_debug_and_never_answered(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    websocket = FakeWebSocket()
    plugin = await _started_plugin(monkeypatch, websocket)
    received: list[dict[str, Any]] = []
    plugin.on_notification(received.append)
    caplog.set_level(logging.DEBUG, logger="taiyiagent.collaboration.client")
    for _ in range(2):
        websocket.feed("notification.read_sync", {"notification_id": "n-1"})
    await asyncio.sleep(0.02)
    assert not websocket.sent and not received
    records = [r for r in caplog.records if "notification.read_sync" in r.getMessage()]
    assert [r.levelname for r in records] == ["INFO", "DEBUG"]
    assert (
        "Python workers do not implement multi-terminal read-sync consumption"
        in records[0].getMessage()
    )
    assert "role=collaboration_worker, clientId=client-1" in records[1].getMessage()
    await plugin.aclose()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (Exception("Unexpected HTTP response status code 401"), "Exception (HTTP 401)"),
        (OSError("connection reset"), "OSError"),
        (Exception("handshake failed: timeout"), "Exception"),
        (Exception("HTTP/ 503"), "Exception (HTTP 503)"),
        (
            RuntimeError(
                "wrapper", ValueError("InvalidStatus: server rejected WebSocket connection")
            ),
            "RuntimeError",
        ),
    ],
)
def test_connection_error_summary_carries_only_class_name_and_status(
    error: Exception, expected: str
) -> None:
    assert connection_error_summary(error) == expected


def test_connection_error_summary_reads_the_status_attribute_without_a_message() -> None:
    error = Exception("secret-key must not appear")
    error.response = SimpleNamespace(status_code=403)  # type: ignore[attr-defined]
    assert connection_error_summary(error) == "Exception (HTTP 403)"


@pytest.mark.asyncio
async def test_handshake_401_refreshes_credentials_before_reconnecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Rejected(Exception):
        def __init__(self) -> None:
            super().__init__("server rejected WebSocket connection: HTTP 401")
            self.response = SimpleNamespace(status_code=401)

    tokens: list[str | None] = []
    refreshes = 0

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        nonlocal refreshes
        tokens.append(kwargs["additional_headers"].get("Authorization"))
        if len(tokens) == 1:
            raise Rejected()
        assert refreshes == 1
        return FakeWebSocket()

    async def refresh() -> None:
        nonlocal refreshes
        refreshes += 1
        state["token"] = "token-2"

    state: dict[str, str] = {"token": "token-1"}
    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin(access_token=lambda: state["token"], on_unauthorized=refresh)
    await plugin.start()
    await wait_until(lambda: refreshes == 1 and len(tokens) == 2)
    assert tokens == ["Bearer token-1", "Bearer token-2"]
    await plugin.aclose()


@pytest.mark.asyncio
async def test_handshake_401_without_a_refresh_hook_keeps_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Rejected(Exception):
        def __init__(self) -> None:
            super().__init__("server rejected WebSocket connection: HTTP 401")
            self.response = SimpleNamespace(status_code=401)

    attempts = 0

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        nonlocal attempts
        attempts += 1
        raise Rejected()

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin()
    await plugin.start()
    await wait_until(lambda: attempts >= 2)
    await plugin.aclose()


@pytest.mark.asyncio
async def test_connect_failure_records_a_sanitized_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        raise OSError("Unexpected HTTP response status code 401 for token-1")

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = _plugin()
    await plugin.start()
    await wait_until(lambda: plugin.last_connection_error == "OSError (HTTP 401)")
    await plugin.aclose()
