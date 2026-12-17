from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import TypeAlias, cast
from urllib.parse import urlencode, urlsplit, urlunsplit

from websockets.asyncio.client import ClientConnection, connect

from ..errors import ConfigurationError, LicenseTerminalLimitError, TransportError, redact
from ..hooks import maybe_await
from ..transport.capabilities import JsonObject, JsonValue
from ..transport.rest import RestClient, path_segment
from .models import ReleasePush, ResumeRequest, ScheduleCancel, TaskCancel, TaskDispatch

log = logging.getLogger(__name__)

_RECENT_PAGE_SIZE = 20
# Upper bound on offset pagination rounds per reconnect (Java paginates
# without a cap; a backend that keeps returning full pages must not spin here).
_RECENT_PAGE_ROUNDS = 50
# Backend notification.recent pages oldest-first; one page would miss the
# newest unread deliveries. A cursor that does not advance stops the chain.
_MAX_NOTIFICATION_PAGES = 20
_ACK_REST_TIMEOUT = 10.0

ROLE_COLLABORATION_WORKER = "collaboration_worker"
ROLE_PRIMARY_CLI = "primary_cli"
WORKER_CAPABILITIES = (
    "notification.v1,task.remote_task.v1,task.dialogue_subtask.v1,task.todo.v1,"
    "coordination.v1,agent_loop.resume.v1"
)
CLIENT_TYPES = frozenset({"text", "agentbot", "assistant"})

TaskHandler: TypeAlias = Callable[[TaskDispatch], Awaitable[None] | None]
TaskDispatchHandler: TypeAlias = Callable[[TaskDispatch], Awaitable[bool] | bool]
TaskCancelHandler: TypeAlias = Callable[[TaskCancel], Awaitable[None] | None]
ScheduleCancelHandler: TypeAlias = Callable[[ScheduleCancel], Awaitable[None] | None]
TaskSnapshotHandler: TypeAlias = Callable[[JsonObject], Awaitable[None] | None]
ReleaseHandler: TypeAlias = Callable[[ReleasePush], Awaitable[None] | None]
NotificationHandler: TypeAlias = Callable[[JsonObject], Awaitable[None] | None]
ResumeRequestHandler: TypeAlias = Callable[[ResumeRequest], Awaitable[None] | None]
CheckpointStateHandler: TypeAlias = Callable[[JsonObject], Awaitable[None] | None]
OriginAvailableHandler: TypeAlias = Callable[[JsonObject], Awaitable[None] | None]
ConnectionReadyHandler: TypeAlias = Callable[[JsonObject], Awaitable[None] | None]
KickedHandler: TypeAlias = Callable[[str], Awaitable[None] | None]
ConnectionErrorHandler: TypeAlias = Callable[[TransportError], Awaitable[None] | None]
ConnectionLostHandler: TypeAlias = Callable[[], Awaitable[None] | None]
RestPoster: TypeAlias = Callable[[str, JsonObject], Awaitable[JsonValue]]


_STATUS_PATTERN = re.compile(r"(?:status code|response code|HTTP/)\s*(\d{3})")
_MAX_CAUSE_DEPTH = 10


def connection_error_summary(error: BaseException) -> str:
    """OBS-XD-2: a credential-safe summary of a connection failure.

    Only the outermost exception class name and an HTTP status code are
    reported; messages, URLs and headers never enter the summary.
    """
    name = type(error).__name__
    cause: BaseException | None = error
    for _ in range(_MAX_CAUSE_DEPTH):
        if cause is None:
            break
        match = _STATUS_PATTERN.search(str(cause))
        status = (
            int(match.group(1))
            if match
            else getattr(getattr(cause, "response", None), "status_code", None)
        )
        if isinstance(status, int):
            return f"{name} (HTTP {status})"
        cause = cause.__cause__ or cause.__context__
    return name


class CollaborationPlugin:
    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        access_token: Callable[[], str] | None = None,
        role: str = ROLE_COLLABORATION_WORKER,
        client_id: str = "",
        device_id: str = "",
        instance_id: str = "",
        credential_headers: Mapping[str, str] | None = None,
        heartbeat_interval: float = 30.0,
        inbound_silence_timeout: float = 90.0,
        reconnect_delay: float = 5.0,
        max_reconnect_delay: float = 60.0,
        connect_timeout: float = 10.0,
        max_dispatch_versions: int = 4096,
        client_type: str = "text",
        device_name: str = "",
        rest_poster: RestPoster | None = None,
        on_unauthorized: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if device_name and not device_name.strip():
            raise ConfigurationError("device_name must not be blank when provided")
        if client_type not in CLIENT_TYPES:
            raise ConfigurationError("Unsupported collaboration client_type")
        if access_token is None and api_key is None:
            raise ConfigurationError("api_key or access_token is required")
        if role not in {ROLE_COLLABORATION_WORKER, ROLE_PRIMARY_CLI}:
            raise ConfigurationError("Unsupported collaboration role")
        if not client_id.strip() and not device_id.strip():
            raise ConfigurationError("client_id or device_id is required")
        if role == ROLE_PRIMARY_CLI and not instance_id.strip():
            raise ConfigurationError("instance_id is required for primary_cli")
        if not 0 < heartbeat_interval < inbound_silence_timeout:
            raise ConfigurationError(
                "Inbound silence timeout must be greater than heartbeat interval"
            )
        if min(reconnect_delay, max_reconnect_delay, connect_timeout) <= 0:
            raise ConfigurationError("Collaboration timeouts must be positive")
        if max_dispatch_versions <= 0:
            raise ConfigurationError("max_dispatch_versions must be positive")
        self._base_url = base_url.rstrip("/")
        self._access_token = access_token or (lambda: api_key or "")
        self._role = role
        self._client_id = client_id
        self._device_id = device_id
        self._instance_id = instance_id
        self._client_type = client_type
        self._device_name = device_name
        self._principal_id: str | None = None
        self._last_connection_error: str | None = None
        self._read_sync_seen = False
        self._credential_headers = dict(credential_headers or {})
        self._on_unauthorized = on_unauthorized
        self._heartbeat_interval = heartbeat_interval
        self._inbound_silence_timeout = inbound_silence_timeout
        self._reconnect_delay = reconnect_delay
        self._max_reconnect_delay = max_reconnect_delay
        self._connect_timeout = connect_timeout
        self._max_dispatch_versions = max_dispatch_versions
        self._running = False
        self._closed = False
        self._connected = False
        self._websocket: ClientConnection | None = None
        self._runner: asyncio.Task[None] | None = None
        self._heartbeat: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._write_lock = asyncio.Lock()
        self._dispatch_versions: OrderedDict[str, int] = OrderedDict()
        self._seen_notifications: OrderedDict[str, None] = OrderedDict()
        self._seen_resume_notifications: OrderedDict[str, None] = OrderedDict()
        self._acked_resume_notifications: OrderedDict[str, None] = OrderedDict()
        self._rest_poster = rest_poster
        self._ack_rest: RestClient | None = None
        self._notification_replay_limit = 50
        self._notification_replay_cursor: str | None = None
        self._notification_replay_pages = 0
        self._seen_schedule_cancel_requests: OrderedDict[str, None] = OrderedDict()
        self._recent_pages: dict[str, int] = {}
        self._checkpoint_versions: dict[str, int] = {}
        self._session_id = ""
        self._last_inbound = 0.0
        self._last_inbound_wall = 0.0
        self._reconnect_attempts = 0
        self._task_handler: TaskHandler | None = None
        self._task_dispatch_handler: TaskDispatchHandler | None = None
        self._task_cancel_handler: TaskCancelHandler | None = None
        self._schedule_cancel_handler: ScheduleCancelHandler | None = None
        self._task_snapshot_handler: TaskSnapshotHandler | None = None
        self._release_handler: ReleaseHandler | None = None
        self._notification_handler: NotificationHandler | None = None
        self._resume_requested_handler: ResumeRequestHandler | None = None
        self._checkpoint_state_handler: CheckpointStateHandler | None = None
        self._origin_available_handler: OriginAvailableHandler | None = None
        self._connection_ready_handler: ConnectionReadyHandler | None = None
        self._kicked_handler: KickedHandler | None = None
        self._connection_error_handler: ConnectionErrorHandler | None = None
        self._connection_lost_handler: ConnectionLostHandler | None = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def principal_id(self) -> str | None:
        """Principal confirmed by the platform in connection.ready (PN-B)."""
        return self._principal_id

    @property
    def last_connection_error(self) -> str | None:
        """Summary of the most recent connect/handshake failure (OBS-XD-2), or None."""
        return self._last_connection_error

    @property
    def last_heartbeat_at(self) -> str | None:
        """UTC time of the last connect success or inbound frame; None before the first one."""
        if not self._last_inbound_wall:
            return None
        return datetime.fromtimestamp(self._last_inbound_wall, UTC).isoformat(
            timespec="milliseconds"
        )

    def _touch_inbound(self) -> None:
        self._last_inbound = asyncio.get_running_loop().time()
        self._last_inbound_wall = datetime.now(UTC).timestamp()

    @property
    def task_count(self) -> int:
        return len(self._tasks)

    def on_task(self, handler: TaskHandler) -> CollaborationPlugin:
        self._task_handler = handler
        self._task_dispatch_handler = None
        return self

    def on_task_dispatch(self, handler: TaskDispatchHandler) -> CollaborationPlugin:
        self._task_dispatch_handler = handler
        self._task_handler = None
        return self

    def on_task_cancel(self, handler: TaskCancelHandler) -> CollaborationPlugin:
        self._task_cancel_handler = handler
        return self

    def on_schedule_cancel(self, handler: ScheduleCancelHandler) -> CollaborationPlugin:
        self._schedule_cancel_handler = handler
        return self

    def on_task_snapshot(self, handler: TaskSnapshotHandler) -> CollaborationPlugin:
        self._task_snapshot_handler = handler
        return self

    def on_release(self, handler: ReleaseHandler) -> CollaborationPlugin:
        self._release_handler = handler
        return self

    def on_notification(self, handler: NotificationHandler) -> CollaborationPlugin:
        """Handle notification.v1 deliveries; each delivery is acknowledged automatically."""
        self._notification_handler = handler
        return self

    def on_resume_requested(self, handler: ResumeRequestHandler) -> CollaborationPlugin:
        self._resume_requested_handler = handler
        return self

    def on_checkpoint_state(self, handler: CheckpointStateHandler) -> CollaborationPlugin:
        self._checkpoint_state_handler = handler
        return self

    def on_origin_available(self, handler: OriginAvailableHandler) -> CollaborationPlugin:
        self._origin_available_handler = handler
        return self

    def on_connection_ready(self, handler: ConnectionReadyHandler) -> CollaborationPlugin:
        self._connection_ready_handler = handler
        return self

    def on_kicked(self, handler: KickedHandler) -> CollaborationPlugin:
        self._kicked_handler = handler
        return self

    def on_connection_error(self, handler: ConnectionErrorHandler) -> CollaborationPlugin:
        """Handle connection.error refusals; license_terminal_limit also stops reconnecting."""
        self._connection_error_handler = handler
        return self

    def on_connection_lost(self, handler: ConnectionLostHandler) -> CollaborationPlugin:
        """Observe established connections dropping (socket end or inbound silence).

        Fires once per lost connection, only when the link was previously
        connected; observation only, reconnection behaviour is unchanged.
        """
        self._connection_lost_handler = handler
        return self

    async def start(self) -> None:
        if self._closed:
            raise ConfigurationError("Collaboration plugin is closed")
        if self._running:
            return
        self._running = True
        # Seed only the monotonic silence clock: no frame has arrived yet.
        self._last_inbound = asyncio.get_running_loop().time()
        self._runner = asyncio.create_task(self._run())
        self._heartbeat = asyncio.create_task(self._heartbeat_loop())

    async def aclose(self) -> None:
        if self._closed and not self._running:
            return
        self._closed = True
        self._running = False
        self._connected = False
        ack_rest, self._ack_rest = self._ack_rest, None
        if ack_rest is not None:
            await ack_rest.aclose()
        websocket = self._websocket
        self._websocket = None
        if websocket is not None:
            try:
                await websocket.close()
            except Exception:
                log.warning("Collaboration WebSocket close failed", exc_info=True)
        current = asyncio.current_task()
        tasks = [
            task
            for task in (self._runner, self._heartbeat, *self._tasks)
            if task is not None and task is not current
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._runner = None
        self._heartbeat = None
        self._tasks.clear()

    async def send_session_update(self, session_id: str | None) -> bool:
        self._session_id = session_id or ""
        if not self._connected:
            return False
        return await self._send_envelope("session.update", {"session_id": self._session_id})

    async def fetch_recent_notifications(self, limit: int, cursor: str | None = None) -> bool:
        """Request unread, unacknowledged recent notifications.

        The platform replies notification.recent.

        The reply is chained along next_cursor, at most 20 pages per request. Backends without
        unacked_only support ignore the field and filter by unread_only only.
        """
        if not 1 <= limit <= 100:
            raise ValueError("limit must be within 1..100")
        self._notification_replay_pages = 0
        return await self._request_notification_page(limit, cursor)

    async def _request_notification_page(self, limit: int, cursor: str | None) -> bool:
        payload: JsonObject = {"limit": limit, "unread_only": True, "unacked_only": True}
        if cursor is not None and cursor.strip():
            payload["cursor"] = cursor
        self._notification_replay_limit = limit
        self._notification_replay_cursor = cursor
        return await self._send_envelope("notification.fetch_recent", payload)

    async def mark_notification_read(self, delivery_id: str) -> bool:
        """Mark one delivery read on the platform (WS notification.read uses delivery_id)."""
        if not delivery_id.strip():
            raise ValueError("delivery_id is required")
        return await self._send_envelope("notification.read", {"delivery_id": delivery_id})

    async def send_resume_notification_ack(
        self,
        notification_id: str,
        checkpoint_id: str,
        checkpoint_version: int,
        result: str | None = None,
    ) -> bool:
        """Acknowledge a resume notification: REST first, WS frame fallback.

        The platform redelivers the same notification_id until an ack arrives,
        so redelivery is suppressed only when one channel settled (returned
        True). Only the fallback frame carries a result.
        """
        if not notification_id.strip() or not checkpoint_id.strip():
            raise ValueError("notification_id and checkpoint_id are required")
        settled = await self._post_resume_notification_ack(
            notification_id, checkpoint_id, checkpoint_version
        )
        if not settled:
            payload: JsonObject = {
                "notification_id": notification_id,
                "checkpoint_id": checkpoint_id,
                "checkpoint_version": checkpoint_version,
            }
            if result is not None and result.strip():
                payload["result"] = result
            settled = await self._send_envelope("agent_loop.resume_notification_ack", payload)
        if settled:
            self._claim_lru(self._acked_resume_notifications, notification_id)
        return settled

    async def _post_resume_notification_ack(
        self, notification_id: str, checkpoint_id: str, checkpoint_version: int
    ) -> bool:
        body: JsonObject = {
            "notification_id": notification_id,
            "checkpoint_version": checkpoint_version,
        }
        if self._client_id.strip():
            body["client_id"] = self._client_id
        if self._device_id.strip():
            body["device_id"] = self._device_id
        path = f"/api/v1/run/checkpoints/{path_segment(checkpoint_id)}/resume-notification-ack"
        try:
            if self._rest_poster is not None:
                await self._rest_poster(path, body)
            else:
                if self._ack_rest is None:
                    self._ack_rest = RestClient(
                        self._base_url,
                        access_token=self._access_token,
                        timeout=_ACK_REST_TIMEOUT,
                        credential_headers=self._credential_headers,
                    )
                await self._ack_rest.post(path, body)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug(
                "Resume notification ack REST failed for checkpoint %s; falling back to WS",
                checkpoint_id,
                exc_info=True,
            )
            return False
        return True

    async def send_task_ack(self, task_id: str, expected_version: int | None = None) -> bool:
        return await self._send_task_envelope("task.ack", task_id, expected_version)

    async def send_task_result(
        self,
        task_id: str,
        result: JsonValue,
        expected_version: int | None = None,
    ) -> bool:
        return await self._send_task_envelope(
            "task.result", task_id, expected_version, result=result
        )

    async def send_task_error(
        self, task_id: str, error: str, expected_version: int | None = None
    ) -> bool:
        return await self._send_task_envelope(
            "task.error", task_id, expected_version, error=redact(error)
        )

    async def send_task_status(
        self,
        task_id: str,
        status: str,
        expected_version: int | None = None,
        status_payload: JsonObject | None = None,
    ) -> bool:
        """Send task.status over the collaboration WS.

        D-AI4-CANCEL (Java 0a75f3a): terminal confirmations must be deliverable.
        When the socket is absent this raises instead of silently returning
        False, so callers enter the REPORT_UNKNOWN compensation path. Socket
        presence (not the connected handshake flag) matches the actual
        delivery precondition of _send_envelope.
        """
        if self._websocket is None:
            raise TransportError("Collaboration WS not connected; task.status undeliverable")
        values: dict[str, JsonValue] = {"status": status}
        if status_payload is not None:
            values["status_payload"] = status_payload
        return await self._send_task_envelope("task.status", task_id, expected_version, **values)

    async def send_schedule_ack(self, schedule_id: str, run_record_id: str) -> bool:
        return await self._send_schedule_envelope("task.ack", schedule_id, run_record_id)

    async def send_schedule_status(
        self,
        schedule_id: str,
        run_record_id: str,
        status: str,
        *,
        duration_ms: int | None = None,
        cancel_request_id: str | None = None,
    ) -> bool:
        values: dict[str, JsonValue] = {"status": status}
        if duration_ms is not None and duration_ms > 0:
            values["duration_ms"] = duration_ms
        if cancel_request_id:
            values["cancel_request_id"] = cancel_request_id
        return await self._send_schedule_envelope(
            "task.status", schedule_id, run_record_id, **values
        )

    async def send_schedule_result(
        self, schedule_id: str, run_record_id: str, result: JsonValue
    ) -> bool:
        return await self._send_schedule_envelope(
            "task.result", schedule_id, run_record_id, result=result
        )

    async def send_schedule_error(self, schedule_id: str, run_record_id: str, error: str) -> bool:
        return await self._send_schedule_envelope(
            "task.error", schedule_id, run_record_id, error=redact(error)
        )

    async def _send_task_envelope(
        self,
        event: str,
        task_id: str,
        expected_version: int | None,
        **values: JsonValue,
    ) -> bool:
        payload: JsonObject = {"task_id": task_id, **values}
        if expected_version is not None:
            payload["expected_version"] = expected_version
        return await self._send_envelope(event, payload)

    async def _send_schedule_envelope(
        self,
        event: str,
        schedule_id: str,
        run_record_id: str,
        **values: JsonValue,
    ) -> bool:
        # The backend validate_client_event requires task_id on every task.* event;
        # a schedule run has no task id of its own, so run_record_id stands in.
        return await self._send_envelope(
            event,
            {
                "schedule_id": schedule_id,
                "run_record_id": run_record_id,
                "task_type": "schedule",
                "task_id": run_record_id,
                **values,
            },
        )

    async def _send_envelope(self, event: str, payload: JsonObject) -> bool:
        async with self._write_lock:
            websocket = self._websocket
            if websocket is None or not self._running:
                return False
            envelope = {
                "type": ROLE_PRIMARY_CLI if self._role == ROLE_PRIMARY_CLI else "collaboration",
                "event": event,
                "payload": payload,
            }
            try:
                await websocket.send(json.dumps(envelope, separators=(",", ":")))
                return True
            except Exception:
                log.warning("Failed to send collaboration event %s", event, exc_info=True)
                return False

    def _build_websocket_url(self) -> str:
        parsed = urlsplit(self._base_url if "://" in self._base_url else f"wss://{self._base_url}")
        scheme = {"http": "ws", "https": "wss"}.get(parsed.scheme, parsed.scheme)
        if scheme not in {"ws", "wss"}:
            raise ConfigurationError("base_url must use HTTP(S) or WS(S)")
        path = parsed.path.rstrip("/") + "/api/v1/agents/client/websocket"
        query = {
            "client-id": self._client_id,
            "device-id": self._device_id,
            "connection-role": self._role,
            "device-type": "python",
            "client-type": self._client_type,
            "instance-id": self._instance_id,
            "device-name": self._device_name,
        }
        if self._role == ROLE_COLLABORATION_WORKER:
            query["capabilities"] = WORKER_CAPABILITIES
        return urlunsplit(
            (scheme, parsed.netloc, path, urlencode({k: v for k, v in query.items() if v}), "")
        )

    async def _run(self) -> None:
        while self._running:
            websocket: ClientConnection | None = None
            try:
                # 对齐 Java SDK（2026-12-03 双侧移除 __TOKEN__ query）：生产网关
                # 对 WS 握手只认 Authorization: Bearer 头，后端身份解析同样只读
                # headers，query 无消费点；每次重连动态取最新令牌，不缓存过期凭证。
                token = self._access_token()
                headers = dict(self._credential_headers)
                if token:
                    headers.setdefault("Authorization", f"Bearer {token}")
                websocket = await connect(
                    self._build_websocket_url(),
                    additional_headers=headers,
                    open_timeout=self._connect_timeout,
                    close_timeout=self._connect_timeout,
                )
                if not self._running:
                    await websocket.close()
                    break
                self._websocket = websocket
                self._touch_inbound()
                async for message in websocket:
                    self._touch_inbound()
                    if isinstance(message, str):
                        await self._handle_message(message)
                    if not self._running:
                        break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._running:
                    log.warning("Collaboration connection failed: %s", redact(exc))
                    self._last_connection_error = connection_error_summary(exc)
                    await self._refresh_rejected_handshake(exc)
            finally:
                was_connected = self._connected
                self._connected = False
                if self._websocket is websocket:
                    self._websocket = None
                    if websocket is not None:
                        try:
                            await websocket.close()
                        except Exception:
                            log.debug("Collaboration socket cleanup failed", exc_info=True)
                if was_connected:
                    await self._notify_connection_lost()
            if self._running:
                delay = self.reconnect_delay_seconds(self._reconnect_attempts)
                self._reconnect_attempts += 1
                await asyncio.sleep(delay)

    async def _refresh_rejected_handshake(self, error: BaseException) -> None:
        """握手被 401 拒绝说明令牌已过期，先换牌再重连；否则空闲的 Worker 没有别的触发点。"""
        response = getattr(error, "response", None)
        if self._on_unauthorized is None or getattr(response, "status_code", None) != 401:
            return
        try:
            await self._on_unauthorized()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Collaboration credential refresh failed: %s", redact(exc))

    async def _heartbeat_loop(self) -> None:
        while self._running:
            await asyncio.sleep(self._heartbeat_interval)
            if not self._connected:
                continue
            now = asyncio.get_running_loop().time()
            if now - self._last_inbound > self._inbound_silence_timeout:
                self._connected = False
                websocket = self._websocket
                if websocket is not None:
                    self._websocket = None
                    await websocket.close(code=1012, reason="inbound silence")
                await self._notify_connection_lost()
                continue
            await self._send_envelope("connection.ping", {})

    async def _notify_connection_lost(self) -> None:
        if self._connection_lost_handler is None:
            return
        try:
            await maybe_await(self._connection_lost_handler())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Connection-lost observer failed", exc_info=True)

    def reconnect_delay_seconds(self, attempt: int) -> float:
        ceiling = min(
            self._max_reconnect_delay,
            self._reconnect_delay * (1 << min(max(attempt, 0), 4)),
        )
        return random.SystemRandom().uniform(ceiling / 2, ceiling)

    async def _handle_message(self, message: str) -> None:
        try:
            envelope = json.loads(message)
            if not isinstance(envelope, dict):
                raise ValueError("envelope must be an object")
            event = envelope.get("event")
            payload = envelope.get("payload", {})
            if not isinstance(event, str) or not isinstance(payload, dict):
                raise ValueError("invalid collaboration envelope")
            body = cast(JsonObject, payload)
            if event == "connection.ready":
                await self._connection_ready(body)
            elif event == "task.dispatch":
                await self._task_dispatch(body)
            elif event == "task.cancel":
                if self._task_cancel_handler is not None:
                    await maybe_await(self._task_cancel_handler(TaskCancel.from_payload(body)))
            elif event == "primary_task.dispatch":
                await self._submit(TaskDispatch.from_payload(body, "primary"))
            elif event == "schedule_task.dispatch":
                await self._schedule_dispatch(body)
            elif event == "tasks.recent":
                await self._recent_tasks(body)
            elif event == "schedule_task.cancel":
                if self._schedule_cancel_handler is not None:
                    await self._schedule_task_cancel(body, self._schedule_cancel_handler)
            elif event == "schedule_runs.recent":
                await self._recent_schedule_runs(body)
            elif event == "connection.kicked":
                reason = body.get("reason", "Kicked by platform")
                self._closed = True
                self._running = False
                self._connected = False
                if self._kicked_handler is not None:
                    await maybe_await(self._kicked_handler(str(reason)))
            elif event == "connection.error":
                await self._connection_error(body)
            elif event == "release.push":
                if self._release_handler is not None:
                    version = body.get("version", "")
                    await maybe_await(self._release_handler(ReleasePush(str(version), body)))
            elif event == "notification.deliver":
                await self._notification_deliver(body)
            elif event == "notification.recent":
                await self._notification_recent(body)
            elif event == "agent_loop.resume_requested":
                await self._resume_requested(body)
            elif event == "agent_loop.checkpoint_state":
                await self._checkpoint_state(body)
            elif event == "agent_loop.origin_available":
                if self._origin_available_handler is not None:
                    await maybe_await(self._origin_available_handler(body))
            elif event in {
                "agent_loop.persistence_activate",
                "agent_loop.persistence_active",
                "agent_loop.event",
            }:
                log.debug("Ignoring CLI-tunnel agent_loop event: %s", event)
            elif event == "notification.read_sync":
                self._observe_read_sync()
            elif event == "connection.ping":
                await self._send_envelope("connection.pong", {})
            else:
                log.debug("Unhandled collaboration event: %s", event)
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            log.warning("Invalid collaboration message: %s", redact(exc))
        except Exception:
            log.warning("Failed to handle collaboration event", exc_info=True)

    def _observe_read_sync(self) -> None:
        """N-4: Python workers do not consume multi-terminal read-sync events."""
        if self._read_sync_seen:
            log.debug(
                "Ignoring notification.read_sync (role=%s, clientId=%s, deviceId=%s)",
                self._role,
                self._client_id,
                self._device_id,
            )
            return
        self._read_sync_seen = True
        log.info(
            "Ignoring notification.read_sync for role=%s, clientId=%s, deviceId=%s; "
            "Python workers do not implement multi-terminal read-sync consumption",
            self._role,
            self._client_id,
            self._device_id,
        )

    async def _connection_error(self, payload: JsonObject) -> None:
        code = payload.get("error_code")
        error_code = code if isinstance(code, str) else None
        message = str(payload.get("message", "Collaboration connection error"))
        error: TransportError
        if error_code == "license_terminal_limit":
            error = LicenseTerminalLimitError(message, detail=payload)
            log.warning(
                "Collaboration connection refused by license terminal limit: %s", redact(message)
            )
            self._closed = True
            self._running = False
            self._connected = False
        else:
            error = TransportError(message)
            log.warning("Collaboration connection error: %s", redact(message))
        if self._connection_error_handler is not None:
            await maybe_await(self._connection_error_handler(error))

    async def _connection_ready(self, payload: JsonObject) -> None:
        if self._closed:
            return
        self._connected = True
        self._reconnect_attempts = 0
        self._touch_inbound()
        # The platform confirms the resolved principal here; an absent field
        # keeps the previous value (older backends).
        principal_id = payload.get("principal_id")
        if isinstance(principal_id, str) and principal_id.strip():
            self._principal_id = principal_id
        if self._session_id:
            await self.send_session_update(self._session_id)
        if self._role == ROLE_COLLABORATION_WORKER:
            await self._fetch_recent("tasks.fetch_recent")
            await self._fetch_recent("schedule_runs.fetch_recent")
        if self._connection_ready_handler is not None:
            await maybe_await(self._connection_ready_handler(payload))

    async def _task_dispatch(self, payload: JsonObject) -> None:
        if self._task_handler is None and self._task_dispatch_handler is None:
            return
        if (
            not _text(payload, "task_id")
            and _text(payload, "schedule_id")
            and _text(payload, "run_record_id")
        ):
            await self._schedule_dispatch(payload)
            return
        task_id = _text(payload, "task_id")
        if not task_id:
            return
        version = payload.get("version", 0)
        numeric_version = (
            version if isinstance(version, int) and not isinstance(version, bool) else 0
        )
        previous = self._dispatch_versions.get(task_id)
        if not self._accept_dispatch(task_id, numeric_version):
            return
        task = TaskDispatch.from_payload(payload, "task")
        accepted = await self._submit(task)
        if accepted:
            source = _text(payload, "source_principal_type") or "user"
            await self.send_task_ack(task_id, None if source == "user" else numeric_version)
        else:
            self._restore_dispatch(task_id, previous)

    async def _schedule_dispatch(self, payload: JsonObject) -> None:
        if self._task_handler is None and self._task_dispatch_handler is None:
            return
        schedule_id = _text(payload, "schedule_id")
        run_record_id = _text(payload, "run_record_id")
        if not schedule_id or not run_record_id:
            return
        key = f"schedule:{run_record_id}"
        previous = self._dispatch_versions.get(key)
        if not self._accept_dispatch(key, 0):
            return
        accepted = await self._submit(TaskDispatch.from_payload(payload, "schedule"))
        if accepted:
            await self.send_schedule_ack(schedule_id, run_record_id)
        else:
            self._restore_dispatch(key, previous)

    async def _recent_tasks(self, payload: JsonObject) -> None:
        tasks = payload.get("tasks")
        if isinstance(tasks, list):
            for item in tasks:
                if not isinstance(item, dict):
                    continue
                task = item
                if self._task_snapshot_handler is not None:
                    await maybe_await(self._task_snapshot_handler(task))
                if task.get("status") == "pending" and task.get("cancel_requested_at") is None:
                    await self._task_dispatch(task)
        await self._fetch_next_page("tasks.fetch_recent", payload, "tasks")

    async def _schedule_task_cancel(
        self, payload: JsonObject, handler: ScheduleCancelHandler
    ) -> None:
        if not _text(payload, "run_record_id"):
            log.warning("Ignoring schedule_task.cancel without run_record_id")
            return
        try:
            await maybe_await(handler(ScheduleCancel.from_payload(payload)))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Schedule cancel handler failed", exc_info=True)

    async def _recent_schedule_runs(self, payload: JsonObject) -> None:
        handler = self._schedule_cancel_handler
        runs = payload.get("runs")
        if handler is None or not isinstance(runs, list):
            return
        for item in runs:
            if not isinstance(item, dict):
                continue
            run_record_id = _text(item, "run_record_id")
            cancel_request_id = _text(item, "cancel_request_id")
            if not run_record_id or not cancel_request_id:
                continue
            if not self._claim_lru(self._seen_schedule_cancel_requests, cancel_request_id):
                continue
            await self._schedule_task_cancel(item, handler)
        await self._fetch_next_page("schedule_runs.fetch_recent", payload, "runs")

    async def _fetch_recent(self, event: str, offset: int = 0) -> None:
        if offset == 0:
            self._recent_pages[event] = 0
        await self._send_envelope(event, {"limit": _RECENT_PAGE_SIZE, "offset": max(offset, 0)})

    async def _fetch_next_page(self, event: str, payload: JsonObject, items_field: str) -> None:
        """Offset pagination: the backend no longer returns next_cursor. Stop on
        an empty page, once offset+size reaches total (when supplied), or after
        _RECENT_PAGE_ROUNDS pages per connection."""
        items = payload.get(items_field)
        size = len(items) if isinstance(items, list) else 0
        if size == 0:
            return
        rounds = self._recent_pages[event] = self._recent_pages.get(event, 0) + 1
        offset = _count(payload.get("offset"), 0)
        next_offset = offset + size
        total = _count(payload.get("total"), -1)
        if total >= 0:
            more = next_offset < total
        else:
            more = size == _count(payload.get("limit"), _RECENT_PAGE_SIZE)
        if more and rounds < _RECENT_PAGE_ROUNDS:
            await self._fetch_recent(event, next_offset)

    async def _notification_deliver(self, payload: JsonObject) -> None:
        delivery_id = _text(payload, "delivery_id")
        if not delivery_id.strip():
            log.warning("Ignoring notification delivery without delivery_id")
            return
        await self._dispatch_notification(payload, delivery_id)
        # The platform re-delivers until acknowledged; ack is idempotent and unconditional.
        await self._send_envelope("notification.ack", {"delivery_id": delivery_id})

    async def _notification_recent(self, payload: JsonObject) -> None:
        items = payload.get("notifications")
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            delivery_id = _text(item, "delivery_id")
            if not delivery_id.strip():
                continue
            await self._dispatch_notification(item, delivery_id)
            delivery = item.get("delivery")
            if not (isinstance(delivery, dict) and delivery.get("ack_at") is not None):
                await self._send_envelope("notification.ack", {"delivery_id": delivery_id})
        next_cursor = _text(payload, "next_cursor")
        if not next_cursor.strip() or next_cursor == (self._notification_replay_cursor or ""):
            return
        self._notification_replay_pages += 1
        if self._notification_replay_pages < _MAX_NOTIFICATION_PAGES:
            await self._request_notification_page(self._notification_replay_limit, next_cursor)
        else:
            log.warning(
                "Notification replay stopped after %d pages; the newest unread deliveries "
                "were not replayed",
                _MAX_NOTIFICATION_PAGES,
            )

    async def _dispatch_notification(self, payload: JsonObject, delivery_id: str) -> None:
        handler = self._notification_handler
        if handler is None or not self._claim_lru(self._seen_notifications, delivery_id):
            return
        try:
            await maybe_await(handler(payload))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.error("Notification handler failed for delivery %s", delivery_id, exc_info=True)

    async def _resume_requested(self, payload: JsonObject) -> None:
        notification_id = _text(payload, "notification_id")
        checkpoint_id = _text(payload, "checkpoint_id")
        version = payload.get("checkpoint_version")
        checkpoint_version = (
            version if isinstance(version, int) and not isinstance(version, bool) else 0
        )
        if not notification_id.strip() or not checkpoint_id.strip() or checkpoint_version <= 0:
            log.warning(
                "Ignoring resume request with missing required fields for checkpoint %s",
                checkpoint_id,
            )
            return
        if notification_id in self._acked_resume_notifications:
            return
        if not self._claim_lru(self._seen_resume_notifications, notification_id):
            return
        try:
            await self._dispatch_resume(payload, notification_id, checkpoint_id, checkpoint_version)
        finally:
            # The platform redelivers this notification_id until an ack settles.
            # Keep the receipt claim only then; otherwise release it so the next
            # attempt reaches the handler again instead of being swallowed.
            if notification_id not in self._acked_resume_notifications:
                self._seen_resume_notifications.pop(notification_id, None)

    async def _dispatch_resume(
        self,
        payload: JsonObject,
        notification_id: str,
        checkpoint_id: str,
        checkpoint_version: int,
    ) -> None:
        expires_at = _text(payload, "expires_at")
        if expires_at and _is_expired(expires_at):
            await self.send_resume_notification_ack(
                notification_id, checkpoint_id, checkpoint_version, "ignored_expired"
            )
            return
        known_version = self._checkpoint_versions.get(checkpoint_id)
        if known_version is not None and checkpoint_version < known_version:
            await self.send_resume_notification_ack(
                notification_id, checkpoint_id, checkpoint_version, "ignored_stale"
            )
            return
        self._checkpoint_versions[checkpoint_id] = checkpoint_version
        handler = self._resume_requested_handler
        if handler is None:
            await self.send_resume_notification_ack(
                notification_id, checkpoint_id, checkpoint_version, "ignored_unsupported"
            )
            return
        try:
            await maybe_await(handler(ResumeRequest.from_payload(payload)))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.error(
                "Resume request handler failed for checkpoint %s", checkpoint_id, exc_info=True
            )

    async def _checkpoint_state(self, payload: JsonObject) -> None:
        checkpoint_id = _text(payload, "checkpoint_id")
        version = payload.get("checkpoint_version")
        if (
            checkpoint_id.strip()
            and isinstance(version, int)
            and not isinstance(version, bool)
            and version > 0
        ):
            known = self._checkpoint_versions.get(checkpoint_id)
            self._checkpoint_versions[checkpoint_id] = (
                version if known is None else max(known, version)
            )
        if self._checkpoint_state_handler is not None:
            await maybe_await(self._checkpoint_state_handler(payload))

    @staticmethod
    def _claim_lru(store: OrderedDict[str, None], key: str) -> bool:
        if key in store:
            return False
        store[key] = None
        while len(store) > 1000:
            store.popitem(last=False)
        return True

    async def _submit(self, task: TaskDispatch) -> bool:
        dispatch_handler = self._task_dispatch_handler
        if dispatch_handler is not None:
            try:
                return bool(await maybe_await(dispatch_handler(task)))
            except Exception:
                log.warning("Task dispatch handler failed: %s", task.task_id, exc_info=True)
                return False
        handler = self._task_handler
        if handler is None:
            return False

        async def run() -> None:
            try:
                await maybe_await(handler(task))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("Task handler failed: %s", task.task_id, exc_info=True)

        running = asyncio.create_task(run())
        self._tasks.add(running)
        running.add_done_callback(self._tasks.discard)
        return True

    def _accept_dispatch(self, key: str, version: int) -> bool:
        previous = self._dispatch_versions.get(key)
        if previous is not None and (version == 0 or previous >= version):
            return False
        self._dispatch_versions[key] = version
        self._dispatch_versions.move_to_end(key)
        while len(self._dispatch_versions) > self._max_dispatch_versions:
            self._dispatch_versions.popitem(last=False)
        return True

    def _restore_dispatch(self, key: str, previous: int | None) -> None:
        if previous is None:
            self._dispatch_versions.pop(key, None)
        else:
            self._dispatch_versions[key] = previous


def _text(payload: JsonObject, field: str) -> str:
    value = payload.get(field)
    return value if isinstance(value, str) else ""


def _count(value: JsonValue, default: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return default


def _is_expired(expires_at: str) -> bool:
    try:
        parsed = datetime.fromisoformat(expires_at)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    return parsed <= datetime.now(UTC)
