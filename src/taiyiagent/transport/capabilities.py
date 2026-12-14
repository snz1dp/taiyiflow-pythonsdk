from __future__ import annotations

import asyncio
import mimetypes
import stat
from collections.abc import AsyncIterator, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias, cast

from ..errors import ApiError, ConfigurationError, ProtocolError
from .config import FlowMetadata, ServiceConfig
from .rest import RestClient, append_query, path_segment

JsonValue: TypeAlias = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]
JsonMapping: TypeAlias = Mapping[str, JsonValue]
QueryMapping: TypeAlias = Mapping[str, object]


def _json(value: object) -> JsonValue:
    return cast(JsonValue, value)


def _object(value: object, operation: str) -> JsonObject:
    if not isinstance(value, dict):
        raise ProtocolError(f"{operation} response must be an object")
    return cast(JsonObject, value)


def _query(params: Mapping[str, object]) -> dict[str, object]:
    return {key: value for key, value in params.items() if value is not None}


class SessionClient:
    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def create_session_id(self) -> str:
        response = _object(await self._rest.get("/api/v1/session_id"), "Create session ID")
        session_id = response.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise ProtocolError("Create session ID response is missing session_id")
        return session_id

    async def list(
        self,
        flow_id: str,
        *,
        offset: int = 0,
        limit: int = 100,
        filters: QueryMapping | None = None,
    ) -> JsonValue:
        return _json(
            await self._rest.get(
                _flow_sessions(flow_id),
                params={**(filters or {}), "offset": offset, "limit": limit},
            )
        )

    async def get(self, flow_id: str, session_id: str) -> JsonValue:
        return _json(await self._rest.get(_session_path(flow_id, session_id)))

    async def rename(self, flow_id: str, session_id: str, session_name: str) -> JsonValue:
        return _json(
            await self._rest.post(
                _session_path(flow_id, session_id), {"session_name": session_name}
            )
        )

    async def delete(self, flow_id: str, session_id: str) -> None:
        await self._rest.delete(_session_path(flow_id, session_id))

    async def delete_all(self, flow_id: str, session_ids: Collection[str]) -> None:
        for session_id in session_ids:
            await self.delete(flow_id, session_id)

    async def messages(
        self, flow_id: str, session_id: str, *, filters: QueryMapping | None = None
    ) -> JsonValue:
        return _json(
            await self._rest.get(_session_path(flow_id, session_id) + "/messages", params=filters)
        )

    async def delete_messages(
        self, flow_id: str, session_id: str, message_ids: Collection[str]
    ) -> None:
        await self._rest.request(
            "DELETE",
            _session_path(flow_id, session_id) + "/messages",
            params={"message_ids": ",".join(message_ids)},
        )


class ModelsClient:
    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def list(self, flow_id: str, *, client_type: str | None = None) -> JsonValue:
        params: dict[str, object] = {}
        if client_type is not None:
            params["client_type"] = client_type
        return _json(
            await self._rest.get(
                f"/api/v1/agents/flows/{path_segment(flow_id)}/models", params=params
            )
        )


class SessionGroupClient:
    _BASE = "/api/v1/agents/session-groups"

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def list(
        self,
        flow_id: str,
        *,
        client_id: str | None = None,
        keyword: str | None = None,
        order_by: str | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> JsonValue:
        params: dict[str, object] = {"flow_id": flow_id, "offset": offset, "limit": limit}
        if client_id is not None:
            params["client_id"] = client_id
        if keyword is not None:
            params["keyword"] = keyword
        if order_by is not None:
            params["order_by"] = order_by
        return _json(await self._rest.get(self._BASE, params=params))

    async def create(self, group: JsonMapping) -> JsonValue:
        return _json(await self._rest.post(self._BASE, dict(group)))

    async def get(self, group_id: str) -> JsonValue:
        return _json(await self._rest.get(self._path(group_id)))

    async def update(self, group_id: str, group: JsonMapping) -> JsonValue:
        return _json(await self._rest.post(self._path(group_id) + "/update", dict(group)))

    async def delete(self, group_id: str) -> None:
        await self._rest.delete(self._path(group_id))

    async def move_sessions(self, session_ids: Collection[str], group_id: str | None) -> JsonValue:
        return _json(
            await self._rest.post(
                self._BASE + "/sessions",
                {"session_ids": list(session_ids), "group_id": group_id},
            )
        )

    def _path(self, group_id: str) -> str:
        return f"{self._BASE}/{path_segment(group_id)}"


class SkillClient:
    _BASE = "/api/v1/agents/skills"

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def list(self, *, context: QueryMapping | None = None) -> JsonValue:
        return _json(await self._rest.get(self._BASE, params=context))

    async def get_content(self, skill_id: str, *, context: QueryMapping | None = None) -> JsonValue:
        return _json(await self._rest.get(f"{self._BASE}/{path_segment(skill_id)}", params=context))

    async def upload(self, skill: JsonMapping) -> JsonValue:
        return _json(await self._rest.post(f"{self._BASE}/upload", dict(skill)))

    async def upload_archive(
        self,
        *,
        name: str,
        display_name: str,
        filename: str,
        zip_content: bytes,
        summary: str | None = None,
        version: str | None = None,
    ) -> JsonValue:
        fields: dict[str, str] = {"name": name, "display_name": display_name}
        if summary:
            fields["summary"] = summary
        if version:
            fields["version"] = version
        return _json(
            await self._rest.post_multipart(
                f"{self._BASE}/upload",
                fields=fields,
                field_name="package_file",
                filename=filename,
                content=zip_content,
                content_type="application/zip",
            )
        )

    async def delete(self, skill_id: str) -> None:
        await self._rest.delete(f"{self._BASE}/{path_segment(skill_id)}")

    async def report_installation(self, installation: JsonMapping) -> JsonValue:
        return _json(await self._rest.post(f"{self._BASE}/installations", dict(installation)))

    async def installations(self, *, filters: QueryMapping | None = None) -> JsonValue:
        return _json(await self._rest.get(f"{self._BASE}/installations", params=filters))

    async def uninstall(self, record_id: str) -> JsonValue:
        return _json(
            await self._rest.post(f"{self._BASE}/installations/{path_segment(record_id)}/uninstall")
        )


class MemoryClient:
    _BASE = "/api/v1/agents/memories"

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def list(self, *, filters: QueryMapping | None = None) -> JsonValue:
        return _json(await self._rest.get(self._BASE, params=filters))

    async def create(self, memory: JsonMapping) -> JsonValue:
        return _json(await self._rest.post(self._BASE, dict(memory)))

    async def get(self, memory_id: str) -> JsonValue:
        return _json(await self._rest.get(f"{self._BASE}/{path_segment(memory_id)}"))

    async def forget(self, memory_id: str) -> JsonValue:
        return _json(await self._rest.post(f"{self._BASE}/{path_segment(memory_id)}/forget"))

    async def restore(self, memory_id: str) -> JsonValue:
        return _json(await self._rest.post(f"{self._BASE}/{path_segment(memory_id)}/restore"))


class ConfigClient:
    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def get(self) -> JsonObject:
        return _object(await self._rest.get("/api/v1/config"), "Get config")

    async def get_service_config(self) -> ServiceConfig:
        return ServiceConfig(await self.get())


class FlowMetadataClient:
    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def get(self, flow_id_or_name: str) -> FlowMetadata:
        response = await self._rest.get(f"/api/v1/run/{path_segment(flow_id_or_name)}/metadata")
        return FlowMetadata(_object(response, "Get flow metadata"))


@dataclass(frozen=True, slots=True)
class UploadedFile:
    flow_id: str
    file_path: str


class FileClient:
    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def upload(
        self,
        flow_id: str,
        session_id: str,
        file: str | Path,
        *,
        remote_path: str | None = None,
        limits: ServiceConfig | None = None,
        allowed_extensions: Collection[str] | None = None,
    ) -> UploadedFile:
        source = Path(file)
        await _validate_upload(source, limits, allowed_extensions)
        # Backend declares session_id as a query parameter (FastAPI bare str),
        # not a form field (Java R4 fix, 8275dca).
        fields: dict[str, object] = {}
        if remote_path and remote_path.strip():
            fields["file_path"] = remote_path
        content_type = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
        response = _object(
            await self._rest.post_multipart(
                append_query(
                    f"/api/v1/agents/upload/{path_segment(flow_id)}",
                    {"session_id": session_id},
                ),
                fields=fields,
                field_name="file",
                filename=source.name,
                content=lambda: _read_file_chunks(source),
                content_type=content_type,
            ),
            "Upload file",
        )
        # Backend UploadFileResponse serializes camelCase flowId (Pydantic
        # serialization alias); accept snake_case for forward compatibility.
        uploaded_flow_id = response.get("flow_id", response.get("flowId"))
        file_path = response.get("file_path")
        if not isinstance(uploaded_flow_id, str) or not isinstance(file_path, str):
            raise ProtocolError("Upload file response is missing flow_id or file_path")
        return UploadedFile(uploaded_flow_id, file_path)

    async def upload_many(
        self,
        flow_id: str,
        session_id: str,
        files: Collection[str | Path],
        *,
        limits: ServiceConfig,
        allowed_extensions: Collection[str] | None = None,
    ) -> list[UploadedFile]:
        # Batch pre-upload validation: any invalid file fails the whole batch
        # before a single upload happens (Java cee51a3 D-MEDIA-VALIDATION).
        await validate_files(files, limits, allowed_extensions)
        return [
            await self.upload(
                flow_id,
                session_id,
                file,
                limits=limits,
                allowed_extensions=allowed_extensions,
            )
            for file in files
        ]

    async def download(self, flow_id: str, session_id: str, file_path: str) -> bytes:
        encoded_path = "/".join(path_segment(part) for part in file_path.split("/"))
        return await self._rest.get_bytes(
            f"/api/v1/agents/download/{path_segment(flow_id)}/{path_segment(session_id)}"
            f"/{encoded_path}"
        )


class ScheduleClient:
    _BASE = "/api/v1/agents/client/schedules"

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def list(self, *, filters: QueryMapping | None = None) -> JsonValue:
        return _json(await self._rest.get(self._BASE, params=filters))

    async def get(self, schedule_id: str) -> JsonValue:
        return _json(await self._rest.get(self._path(schedule_id)))

    async def create(self, schedule: JsonMapping) -> JsonValue:
        return _json(await self._rest.post(self._BASE, dict(schedule)))

    async def update(self, schedule_id: str, schedule: JsonMapping) -> JsonValue:
        return _json(await self._rest.patch(self._path(schedule_id), dict(schedule)))

    async def delete(self, schedule_id: str) -> None:
        await self._rest.delete(self._path(schedule_id))

    async def enable(self, schedule_id: str, *, route: QueryMapping | None = None) -> JsonValue:
        return _json(await self._rest.post(self._path(schedule_id) + "/enable", params=route))

    async def disable(self, schedule_id: str, *, route: QueryMapping | None = None) -> JsonValue:
        return _json(await self._rest.post(self._path(schedule_id) + "/disable", params=route))

    async def runs(
        self,
        schedule_id: str,
        *,
        offset: int = 0,
        limit: int = 20,
        filters: QueryMapping | None = None,
    ) -> JsonValue:
        return _json(
            await self._rest.get(
                self._path(schedule_id) + "/runs",
                params={**(filters or {}), "offset": offset, "limit": limit},
            )
        )

    async def report(self, run_record_id: str, report: JsonMapping) -> JsonValue:
        return _json(
            await self._rest.post(
                f"{self._BASE}/runs/{path_segment(run_record_id)}/report", dict(report)
            )
        )

    def _path(self, schedule_id: str) -> str:
        return f"{self._BASE}/{path_segment(schedule_id)}"


class CollaborationTaskClient:
    _BASE = "/api/v1/agents/client/collaborations"

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def create(self, payload: JsonMapping) -> JsonValue:
        return _json(await self._rest.post(self._BASE, dict(payload)))

    async def get(self, task_id: str) -> JsonValue:
        return _json(await self._rest.get(self._path(task_id)))

    async def list(self, *, filters: QueryMapping | None = None) -> JsonValue:
        return _json(await self._rest.get(self._BASE, params=filters))

    async def cancel(
        self, task_id: str, request_id: str, *, expected_version: int | None = None
    ) -> JsonValue:
        payload: JsonObject = {"request_id": request_id}
        _put_version(payload, expected_version)
        return _json(await self._rest.post(self._path(task_id) + "/cancel", payload))

    async def feedback(self, task_id: str, event: str, fields: JsonObject) -> JsonValue:
        """POST the collaboration feedback face (the REST twin of the WS task.* events).

        ``event`` is ack/status/result/error; client_id and device_id are
        required by the backend. A version or transition conflict is 409.
        """
        payload = dict(fields)
        payload["event"] = event
        return _json(await self._rest.post(self._path(task_id) + "/feedback", payload))

    async def acknowledged(self, task_id: str, *, expected_version: int | None = None) -> JsonValue:
        """Report dispatched -> acknowledged (Java R5 D-STATE, 8275dca).

        The platform lifecycle is dispatched -> acknowledged -> running ->
        success; with expected_version the transition is validated strictly,
        so dispatched cannot jump straight to running (409).
        """
        payload: JsonObject = {"status": "acknowledged"}
        _put_version(payload, expected_version)
        return _json(await self._rest.patch(self._path(task_id), payload))

    async def running(
        self,
        task_id: str,
        progress: JsonValue = None,
        *,
        expected_version: int | None = None,
    ) -> JsonValue:
        payload: JsonObject = {"status": "running"}
        if progress is not None:
            payload["status_payload"] = _object_payload(progress, "progress")
        _put_version(payload, expected_version)
        return _json(await self._rest.patch(self._path(task_id), payload))

    async def progress(
        self,
        task_id: str,
        progress: JsonValue = None,
        *,
        expected_version: int | None = None,
    ) -> JsonValue:
        """In-flight progress update: status_payload only, no status field.

        The platform rejects running -> running transitions (409); omitting
        status skips the transition check and only advances version/progress
        (Java R5 D-STATE, 8275dca).
        """
        payload: JsonObject = {}
        if progress is not None:
            payload["status_payload"] = _object_payload(progress, "progress")
        _put_version(payload, expected_version)
        return _json(await self._rest.patch(self._path(task_id), payload))

    async def success(
        self, task_id: str, result: JsonValue = None, *, expected_version: int | None = None
    ) -> JsonValue:
        payload: JsonObject = {
            "status": "success",
            "result_payload": _object_payload(result, "result"),
        }
        _put_version(payload, expected_version)
        return _json(await self._rest.patch(self._path(task_id), payload))

    async def failure(
        self, task_id: str, error: str | None = None, *, expected_version: int | None = None
    ) -> JsonValue:
        payload: JsonObject = {
            "status": "failed",
            "error_message": error.strip() if error and error.strip() else "Task execution failed",
        }
        _put_version(payload, expected_version)
        return _json(await self._rest.patch(self._path(task_id), payload))

    async def cancelled(
        self,
        task_id: str,
        cancel_request_id: str,
        *,
        expected_version: int | None = None,
    ) -> JsonValue:
        """REST PATCH status=cancelled — rejected by the backend (422).

        D-AI4-CANCEL (Java 0a75f3a): ClientCollaborationTaskUpdate's status
        enum has no cancelled; the authoritative confirmation channel is the
        collaboration WS task.status (see PlatformTaskReporter.cancelled).
        Kept for wire-contract parity only; do not use for confirmations.
        """
        payload: JsonObject = {
            "status": "cancelled",
            "status_payload": {"cancel_request_id": cancel_request_id},
        }
        _put_version(payload, expected_version)
        return _json(await self._rest.patch(self._path(task_id), payload))

    def _path(self, task_id: str) -> str:
        return f"{self._BASE}/{path_segment(task_id)}"


@dataclass(frozen=True, slots=True)
class ToolCallRecord:
    call_id: str | None
    status: str
    message_id: str | None
    run_id: str | None
    raw: JsonObject

    @property
    def result_received(self) -> bool:
        return self.status in {"success", "error"}

    @property
    def frozen_paused(self) -> bool:
        return self.status == "client_paused"

    @property
    def cancelled(self) -> bool:
        """Cancelled agent loop: late results are rejected with tool_call_cancelled."""
        return self.status == "cancelled"

    @property
    def suspend_accepted(self) -> bool:
        """Platform accepted a suspend declaration (waiting/uncertain proves receipt;
        terminal states prove later resolution). Never a final result by itself."""
        return self.status in {"waiting", "uncertain"} or self.result_received or self.cancelled

    @classmethod
    def from_json(cls, value: JsonObject) -> ToolCallRecord:
        return cls(
            call_id=_record_text(value, "call_id"),
            status=_record_text(value, "status") or "",
            message_id=_record_text(value, "message_id"),
            run_id=_record_text(value, "run_id"),
            raw=value,
        )


def _record_text(value: JsonObject, field: str) -> str | None:
    item = value.get(field)
    return item if isinstance(item, str) else None


class ToolCallRecordClient:
    """Platform-authoritative tool call records for one message."""

    MAX_PAGE_SIZE = 1000

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def list(
        self,
        flow_id: str,
        session_id: str,
        message_id: str,
        *,
        run_id: str | None = None,
        tool_type: str | None = None,
        via_client: bool | None = None,
        order_by: str | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> JsonObject:
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if not 1 <= limit <= self.MAX_PAGE_SIZE:
            raise ValueError(f"limit must be within 1..{self.MAX_PAGE_SIZE}")
        params: dict[str, object] = {"offset": offset, "limit": limit}
        if run_id is not None:
            params["run_id"] = run_id
        if tool_type is not None:
            params["tool_type"] = tool_type
        if via_client is not None:
            params["via_client"] = via_client
        if order_by is not None:
            params["order_by"] = order_by
        return _object(
            await self._rest.get(self._base_path(flow_id, session_id, message_id), params=params),
            "Tool call record list",
        )

    async def by_call_id(
        self,
        flow_id: str,
        session_id: str,
        message_id: str,
        run_id: str | None,
        *,
        via_client: bool = True,
    ) -> dict[str, ToolCallRecord]:
        records: dict[str, ToolCallRecord] = {}
        offset = 0
        while True:
            page = await self.list(
                flow_id,
                session_id,
                message_id,
                run_id=run_id,
                via_client=via_client,
                order_by="created_at asc",
                offset=offset,
                limit=self.MAX_PAGE_SIZE,
            )
            data = page.get("data")
            items = data if isinstance(data, list) else []
            for item in items:
                if not isinstance(item, dict):
                    continue
                record = ToolCallRecord.from_json(item)
                if record.call_id is not None and record.call_id not in records:
                    records[record.call_id] = record
            offset += len(items)
            total = page.get("total")
            if not items or offset >= (total if isinstance(total, int) else 0):
                return records

    @staticmethod
    def _base_path(flow_id: str, session_id: str, message_id: str) -> str:
        return (
            f"/api/v1/agents/flows/{path_segment(flow_id)}"
            f"/sessions/{path_segment(session_id)}"
            f"/messages/{path_segment(message_id)}/tool-calls"
        )


@dataclass(frozen=True, slots=True)
class Delivery:
    """Notification delivery payload as built by the platform; full record in ``raw``."""

    notification_id: str | None
    delivery_id: str | None
    sender_principal_id: str | None
    target_principal_id: str | None
    intent: str | None
    channel_hint: str | None
    correlation_id: str | None
    dedup_key: str | None
    payload: JsonValue | None
    category: str | None
    level: str | None
    title: str | None
    content: JsonValue | None
    created_at: str | None
    expires_at: str | None
    metadata: JsonValue | None
    delivery_status: str | None
    attempt_count: int | None
    ack_at: str | None
    read_at: str | None
    ack_kind: str | None
    play_at: str | None
    raw: JsonObject

    @property
    def acknowledged(self) -> bool:
        return self.ack_at is not None

    @property
    def read(self) -> bool:
        return self.read_at is not None

    @classmethod
    def from_json(cls, value: JsonObject) -> Delivery:
        nested = value.get("delivery")
        delivery = nested if isinstance(nested, dict) else {}
        attempt_count = delivery.get("attempt_count")
        return cls(
            notification_id=_record_text(value, "notification_id"),
            delivery_id=_record_text(value, "delivery_id"),
            sender_principal_id=_record_text(value, "sender_principal_id"),
            target_principal_id=_record_text(value, "target_principal_id"),
            intent=_record_text(value, "intent"),
            channel_hint=_record_text(value, "channel_hint"),
            correlation_id=_record_text(value, "correlation_id"),
            dedup_key=_record_text(value, "dedup_key"),
            payload=value.get("payload"),
            category=_record_text(value, "category"),
            level=_record_text(value, "level"),
            title=_record_text(value, "title"),
            content=value.get("content"),
            created_at=_record_text(value, "created_at"),
            expires_at=_record_text(value, "expires_at"),
            metadata=value.get("metadata"),
            delivery_status=_record_text(delivery, "status"),
            attempt_count=(
                attempt_count
                if isinstance(attempt_count, int) and not isinstance(attempt_count, bool)
                else None
            ),
            ack_at=_record_text(delivery, "ack_at"),
            read_at=_record_text(delivery, "read_at"),
            ack_kind=_record_text(delivery, "ack_kind"),
            play_at=_record_text(delivery, "play_at"),
            raw=value,
        )


@dataclass(frozen=True, slots=True)
class NotificationReadResult:
    notification_id: str
    read_at: str | None


class NotificationClient:
    """Notification REST fallback for restart unread pull
    (GET /api/v1/client/notifications/recent, POST /api/v1/client/notifications/{id}/read).

    Backend authority: api/v1/client_notification.py (prefix "/client/notifications");
    Electron uses the same path (src/stores/notification-sync.js). Java bc4ab4d parity.
    """

    _BASE = "/api/v1/client/notifications"

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def recent(self, limit: int = 100) -> list[Delivery]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be within 1..100")
        response = _object(
            await self._rest.get(f"{self._BASE}/recent", params={"limit": limit}),
            "Notification recent list",
        )
        items = response.get("notifications")
        if not isinstance(items, list):
            return []
        return [Delivery.from_json(item) for item in items if isinstance(item, dict)]

    async def mark_read(self, notification_id: str) -> NotificationReadResult:
        """Mark read by notification_id (not delivery_id); 404 when missing or expired."""
        if not notification_id.strip():
            raise ValueError("notification_id is required")
        response = _object(
            await self._rest.post(f"{self._BASE}/{path_segment(notification_id)}/read"),
            "Notification mark read",
        )
        return NotificationReadResult(
            notification_id=_record_text(response, "notification_id") or notification_id,
            read_at=_record_text(response, "read_at"),
        )


class McpServerClient:
    _BASE = "/api/v1/agents/mcp/servers"

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def list(self, flow_id: str, *, client_type: str = "web") -> JsonValue:
        return _json(
            await self._rest.get(
                self._BASE, params={"flow_id": flow_id, "client_type": client_type}
            )
        )

    async def create(self, server: JsonMapping) -> JsonValue:
        return _json(await self._rest.post(self._BASE, dict(server)))

    async def update(self, server_id: str, server: JsonMapping) -> JsonValue:
        return _json(await self._rest.post(self._path(server_id), dict(server)))

    async def delete(self, server_id: str) -> None:
        await self._rest.delete(self._path(server_id))

    async def set_enabled(self, server_id: str, enabled: bool) -> JsonValue:
        return _json(
            await self._rest.post_form(
                self._path(server_id) + "/status", {"enabled": str(enabled).lower()}
            )
        )

    def _path(self, server_id: str) -> str:
        return f"{self._BASE}/{path_segment(server_id)}"


async def validate_files(
    files: Collection[str | Path],
    limits: ServiceConfig | None = None,
    allowed_extensions: Collection[str] | None = None,
) -> None:
    """Batch pre-upload validation (Java FileClient.validateFiles, cee51a3).

    Validates every file before any upload starts so an invalid file fails
    the whole batch with zero uploads.
    """
    if not files:
        raise ValueError("At least one upload file is required")
    if limits is not None:
        maximum = limits.once_max_file_count()
        if maximum is not None and len(files) > maximum:
            raise ValueError("Upload file count exceeds once_max_file_count")
    for file in files:
        await _validate_upload(Path(file), limits, allowed_extensions)


async def _validate_upload(
    source: Path,
    limits: ServiceConfig | None,
    allowed_extensions: Collection[str] | None,
) -> None:
    try:
        details = await asyncio.to_thread(source.lstat)
    except OSError as exc:
        message = f"Upload must be a regular, non-symbolic-link file: {source.name}"
        raise ValueError(message) from exc
    if not stat.S_ISREG(details.st_mode):
        raise ValueError(f"Upload must be a regular, non-symbolic-link file: {source.name}")
    if details.st_size == 0:
        raise ValueError(f"Upload file must not be empty: {source.name}")
    if limits is not None:
        maximum = limits.max_file_size_bytes()
        if maximum is not None and details.st_size > maximum:
            raise ValueError(f"Upload file exceeds max_file_size_upload: {source.name}")
    if allowed_extensions is not None:
        normalized = {item.strip().lower().removeprefix(".") for item in allowed_extensions}
        if source.suffix.lower().removeprefix(".") not in normalized:
            raise ValueError(f"Upload file extension is not allowed: {source.name}")


async def _read_file_chunks(source: Path, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
    handle = await asyncio.to_thread(source.open, "rb")
    try:
        while True:
            chunk = await asyncio.to_thread(handle.read, chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        await asyncio.to_thread(handle.close)


class IntentionClient:
    """Run/message intention records, used as a fallback after stream close."""

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def for_run(self, flow_id: str, run_id: str) -> JsonObject | None:
        return await self._get_or_null(
            f"/api/v1/agents/flows/{path_segment(flow_id)}/runs/{path_segment(run_id)}/intention"
        )

    async def for_message(self, flow_id: str, message_id: str) -> JsonObject | None:
        return await self._get_or_null(
            f"/api/v1/agents/flows/{path_segment(flow_id)}/messages/"
            f"{path_segment(message_id)}/intention"
        )

    async def _get_or_null(self, path: str) -> JsonObject | None:
        try:
            return _object(await self._rest.get(path), "Intention")
        except ApiError as exc:
            if exc.status_code == 404:
                return None
            raise


NOTICE_CHANNELS = ("auto", "desktop_ws", "voice", "inbox")
NOTICE_INTENTS = ("info", "reminder", "task_result", "ask", "report")
TODO_DELIVERY_POLICIES = ("queue_until_online", "fail_if_offline")
# Backend limits (client_task_tools.py MAX_TASK_TIMEOUT_SECONDS, client/notifications.py).
MAX_TODO_EXPIRES_IN_SECONDS = 86400
MAX_NOTICE_TTL_SECONDS = 31536000
MAX_NOTICE_PER_HOUR = 60


@dataclass(frozen=True)
class TodoCreate:
    """Body of POST /agents/client/principals/todos (backend ClientTodoCreate).

    Unset optional fields stay absent so the backend defaults apply. The
    source principal is fixed by the platform; it is never sent.
    """

    target_principal_id: str
    prompt: str
    flow_id: str | None = None
    request_mode: str | None = None
    expires_in_seconds: int | None = None
    delivery_policy: str | None = None
    idempotency_key: str | None = None
    files: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_principal_id", self.target_principal_id.strip())
        object.__setattr__(self, "prompt", self.prompt.strip())
        if not self.target_principal_id:
            raise ConfigurationError("target_principal_id is required")
        if not self.prompt:
            raise ConfigurationError("prompt is required")
        for name in ("flow_id", "request_mode", "delivery_policy", "idempotency_key"):
            value = getattr(self, name)
            object.__setattr__(self, name, value.strip() if isinstance(value, str) else value)
            if getattr(self, name) == "":
                object.__setattr__(self, name, None)
        if self.delivery_policy is not None and self.delivery_policy not in TODO_DELIVERY_POLICIES:
            raise ConfigurationError(
                "delivery_policy must be queue_until_online or fail_if_offline"
            )
        if self.expires_in_seconds is not None and not (
            1 <= self.expires_in_seconds <= MAX_TODO_EXPIRES_IN_SECONDS
        ):
            raise ConfigurationError(
                f"expires_in_seconds must be within 1..{MAX_TODO_EXPIRES_IN_SECONDS}"
            )

    def to_payload(self) -> JsonObject:
        payload: JsonObject = {
            "target_principal_id": self.target_principal_id,
            "prompt": self.prompt,
        }
        for name in (
            "flow_id",
            "request_mode",
            "expires_in_seconds",
            "delivery_policy",
            "idempotency_key",
        ):
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        if self.files:
            payload["files"] = list(self.files)
        return payload


@dataclass(frozen=True)
class NoticeCreate:
    """Body of POST /agents/client/principals/notices (backend ClientNoticeCreate).

    The sender is fixed by the platform from the credential account; there is
    deliberately no sender field.
    """

    target_principal_id: str
    text: str
    intent: str | None = None
    channel: str | None = None
    title: str | None = None
    ttl_seconds: int | None = None
    dedup_key: str | None = None
    correlation_id: str | None = None
    deliver_when_offline: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_principal_id", self.target_principal_id.strip())
        object.__setattr__(self, "text", self.text.strip())
        if not self.target_principal_id:
            raise ConfigurationError("target_principal_id is required")
        if not self.text:
            raise ConfigurationError("text is required")
        for name in ("intent", "channel", "title", "dedup_key", "correlation_id"):
            value = getattr(self, name)
            object.__setattr__(self, name, value.strip() if isinstance(value, str) else value)
            if getattr(self, name) == "":
                object.__setattr__(self, name, None)
        if self.intent is not None and self.intent not in NOTICE_INTENTS:
            raise ConfigurationError(f"intent must be one of {', '.join(NOTICE_INTENTS)}")
        if self.channel is not None and self.channel not in NOTICE_CHANNELS:
            raise ConfigurationError(f"channel must be one of {', '.join(NOTICE_CHANNELS)}")
        if self.ttl_seconds is not None and not (1 <= self.ttl_seconds <= MAX_NOTICE_TTL_SECONDS):
            raise ConfigurationError(f"ttl_seconds must be within 1..{MAX_NOTICE_TTL_SECONDS}")

    def to_payload(self) -> JsonObject:
        payload: JsonObject = {
            "target_principal_id": self.target_principal_id,
            "text": self.text,
        }
        for name in (
            "intent",
            "channel",
            "title",
            "ttl_seconds",
            "dedup_key",
            "correlation_id",
            "deliver_when_offline",
        ):
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        return payload


@dataclass(frozen=True)
class NotificationPolicy:
    """Body of PUT /agents/client/principals/{id}/notification-policy.

    Locally validated with the backend rules (agent_principal/service.py
    validate_reachability) so an invalid policy fails before any HTTP call.
    """

    channels: tuple[str, ...]
    preferred_channel: str = "auto"
    quiet_hours: str | None = None
    max_notice_per_hour: int = 20

    def __post_init__(self) -> None:
        object.__setattr__(self, "channels", tuple(self.channels))
        if not self.channels or any(channel not in NOTICE_CHANNELS for channel in self.channels):
            raise ConfigurationError(
                f"channels must be a non-empty subset of {', '.join(NOTICE_CHANNELS)}"
            )
        preferred = self.preferred_channel.strip() or "auto"
        if preferred != "auto" and preferred not in NOTICE_CHANNELS:
            raise ConfigurationError(
                f"preferred_channel must be auto or one of {', '.join(NOTICE_CHANNELS)}"
            )
        object.__setattr__(self, "preferred_channel", preferred)
        quiet = self.quiet_hours.strip() if self.quiet_hours else ""
        object.__setattr__(self, "quiet_hours", quiet or None)
        if quiet and not _is_clock_range(quiet):
            raise ConfigurationError("quiet_hours must use the HH:MM-HH:MM format")
        if not 1 <= self.max_notice_per_hour <= MAX_NOTICE_PER_HOUR:
            raise ConfigurationError(f"max_notice_per_hour must be within 1..{MAX_NOTICE_PER_HOUR}")

    def to_payload(self) -> JsonObject:
        payload: JsonObject = {
            "channels": list(self.channels),
            "preferred_channel": self.preferred_channel,
            "quiet_hours": self.quiet_hours,
            "max_notice_per_hour": self.max_notice_per_hour,
        }
        return payload


def _is_clock_range(value: str) -> bool:
    start, separator, end = value.partition("-")
    if not separator or len(start) != 5 or len(end) != 5:
        return False
    return all(_is_clock(part) for part in (start, end))


def _is_clock(value: str) -> bool:
    if value[2] != ":" or not value[:2].isdigit() or not value[3:].isdigit():
        return False
    return int(value[:2]) <= 23 and int(value[3:]) <= 59


class PrincipalClient:
    """Todo dispatch and notification policy against /agents/client/principals (PN-D).

    /agents/client/principals/* is outside the backend tyac- principal-credential
    REST whitelist: these calls need an account credential (API key, JWT or
    persistent token). Error details (409 idempotency conflict, 403 admission
    denied, 400 invalid target, 404 missing principal) pass through as ApiError.
    """

    _BASE = "/api/v1/agents/client/principals"

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def create_todo(self, request: TodoCreate) -> JsonValue:
        """201 with the collaboration task; ``id`` is the todo task id."""
        return _json(await self._rest.post(self._BASE + "/todos", request.to_payload()))

    async def create_notice(self, request: NoticeCreate) -> JsonValue:
        """201 with the notice (notification_id, sender_principal_id, deliveries)."""
        return _json(await self._rest.post(self._BASE + "/notices", request.to_payload()))

    async def get_notification_policy(self, principal_id: str) -> JsonValue:
        return _json(await self._rest.get(self._policy_path(principal_id)))

    async def update_notification_policy(
        self, principal_id: str, policy: NotificationPolicy
    ) -> JsonValue:
        return _json(
            await self._rest.request(
                "PUT", self._policy_path(principal_id), json=policy.to_payload()
            )
        )

    def _policy_path(self, principal_id: str) -> str:
        if not principal_id.strip():
            raise ConfigurationError("principal_id is required")
        return self._BASE + "/" + path_segment(principal_id.strip()) + "/notification-policy"


class ClientDirectoryClient:
    """Initiator-side directory for remote subtask dispatch.

    Callers must filter out connections with ``can_receive_task == false`` (e.g. dialogue
    voice connections) before dispatching; the SDK does not filter them automatically.
    """

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def online_desktops(self) -> JsonObject:
        return _object(
            await self._rest.get("/api/v1/agents/client/online-desktops"), "Online desktops"
        )

    async def principals(self) -> JsonObject:
        return _object(await self._rest.get("/api/v1/agents/client/principals"), "Principals")


class QuotaCreditClient:
    """Quota and credit preflight; check before chat so exhaustion is a structured result.

    HTTP 4003 is a WebSocket close code (quota_session_exceeded), not an HTTP status.
    """

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def current_usage(self) -> JsonObject:
        return _object(await self._rest.get("/api/v1/quotas/usage/current"), "Quota usage")

    async def check_quota(self, required_credits: int) -> JsonObject:
        if required_credits < 1:
            raise ConfigurationError("required_credits must be >= 1")
        return _object(
            await self._rest.post("/api/v1/quotas/check", {"required_credits": required_credits}),
            "Quota check",
        )

    async def balance(self, owner_appid: str | None = None) -> JsonObject:
        return _object(
            await self._rest.get(
                "/api/v1/credits/balance", params=_query({"owner_appid": owner_appid})
            ),
            "Credit balance",
        )

    async def check_credits(
        self,
        model_key: str,
        *,
        model_feature: str | None = None,
        estimated_input_tokens: int | None = None,
        estimated_output_tokens: int | None = None,
        owner_appid: str | None = None,
    ) -> JsonObject:
        body: JsonObject = {"model_key": model_key}
        if model_feature is not None:
            body["model_feature"] = model_feature
        if estimated_input_tokens is not None:
            body["estimated_input_tokens"] = estimated_input_tokens
        if estimated_output_tokens is not None:
            body["estimated_output_tokens"] = estimated_output_tokens
        if owner_appid is not None:
            body["owner_appid"] = owner_appid
        return _object(await self._rest.post("/api/v1/credits/check", body), "Credit check")


class PlatformProbeClient:
    """Liveness/readiness probes and server version.

    All endpoints require authentication: the gateway intercepts anonymous
    access to ``/health`` and ``/api/health_check`` with a 302/401 redirect
    (confirmed by integration testing 2026-12-14).
    """

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def health(self) -> JsonObject:
        return _object(await self._rest.get("/health"), "Health probe")

    async def health_check(self) -> JsonObject:
        return _object(await self._rest.get("/api/health_check"), "Health check")

    async def version(self) -> JsonObject:
        return _object(await self._rest.get("/api/v1/version"), "Server version")


class AgentAppClient:
    """Read-only agent app catalog; installation lifecycle stays on the platform/desktop.

    ``get``/``download``/``icon`` wrap backend endpoints that the Java SDK does not expose;
    download artifacts may be zip/tgz/tar.gz and icon returns 404 for non-image icons.
    """

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def list(
        self, *, installed_only: bool | None = None, offset: int = 0, limit: int = 100
    ) -> JsonValue:
        return _json(
            await self._rest.get(
                "/api/v1/agents/agent-apps",
                params=_query({"installed_only": installed_only, "offset": offset, "limit": limit}),
            )
        )

    async def get(self, app_id: str) -> JsonObject:
        return _object(
            await self._rest.get(f"/api/v1/agents/agent-apps/{path_segment(app_id)}"), "Agent app"
        )

    async def download(self, app_id: str) -> bytes:
        return await self._rest.get_bytes(
            f"/api/v1/agents/agent-apps/{path_segment(app_id)}/download"
        )

    async def icon(self, app_id: str) -> bytes:
        return await self._rest.get_bytes(f"/api/v1/agents/agent-apps/{path_segment(app_id)}/icon")


class AgentPluginClient:
    """Read-only agent plugin catalog; install/uninstall/enable are desktop lifecycle operations.

    ``terminal_type`` is one of desktop|web|cli (validated by the backend). ``get``/``download``
    wrap backend endpoints absent from the Java SDK; plugins have no icon endpoint.
    """

    def __init__(self, rest: RestClient) -> None:
        self._rest = rest

    async def list(
        self,
        *,
        installed_only: bool | None = None,
        agent_app_id: str | None = None,
        terminal_type: str | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> JsonValue:
        return _json(
            await self._rest.get(
                "/api/v1/agents/plugins",
                params=_query(
                    {
                        "installed_only": installed_only,
                        "agent_app_id": agent_app_id,
                        "terminal_type": terminal_type,
                        "offset": offset,
                        "limit": limit,
                    }
                ),
            )
        )

    async def get(self, plugin_id: str) -> JsonObject:
        return _object(
            await self._rest.get(f"/api/v1/agents/plugins/{path_segment(plugin_id)}"),
            "Agent plugin",
        )

    async def download(self, plugin_id: str) -> bytes:
        return await self._rest.get_bytes(
            f"/api/v1/agents/plugins/{path_segment(plugin_id)}/download"
        )


def _flow_sessions(flow_id: str) -> str:
    return f"/api/v1/agents/flows/{path_segment(flow_id)}/sessions"


def _session_path(flow_id: str, session_id: str) -> str:
    return f"{_flow_sessions(flow_id)}/{path_segment(session_id)}"


def _put_version(payload: JsonObject, expected_version: int | None) -> None:
    if expected_version is not None:
        payload["expected_version"] = expected_version


def _object_payload(value: JsonValue, field: str) -> JsonObject:
    if isinstance(value, dict):
        return value
    return {field: value}
