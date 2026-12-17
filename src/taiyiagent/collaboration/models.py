from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from ..transport.capabilities import JsonObject


@dataclass(frozen=True, slots=True)
class TaskDispatch:
    task_id: str
    task_kind: str
    task_type: str
    version: int
    flow_id: str
    input_value: str
    session_id: str
    child_session_id: str
    child_run_id: str
    source_session_id: str
    source_run_id: str
    source_message_id: str
    schedule_id: str
    run_record_id: str
    request_mode: str
    instance_id: str
    payload: JsonObject
    # Caller identity (backend _build_dispatch_payload). source_principal_id is a
    # principal id only for source_principal_type=agent; the user form carries a
    # raw userid and must never be used as a principal id.
    target_principal_id: str = ""
    source_principal_type: str = ""
    source_principal_id: str = ""
    # Dispatch attachments (command_payload.files), passed through to input_files.
    files: tuple[str, ...] | None = None
    # Dispatch run options (reasoning, thinking_effort, model, internet_search,
    # knowledge_scopes) keyed like the chat request; empty when none were sent.
    run_options: JsonObject = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: JsonObject, task_type: str) -> TaskDispatch:
        command_value = payload.get("command_payload", payload.get("command"))
        command = command_value if isinstance(command_value, dict) else payload
        task_id = _text(payload, "task_id") or _text(payload, "id")
        child_session_id = _first_text(command, payload, "child_session_id")
        session_id = _first_text(command, payload, "session_id")
        if _text(payload, "task_kind") == "dialogue_subtask" and child_session_id:
            session_id = child_session_id
        return cls(
            task_id=task_id,
            task_kind=_text(payload, "task_kind"),
            task_type=task_type,
            version=_integer(payload.get("version")),
            flow_id=_first_text(command, payload, "flow_id"),
            input_value=_first_text(command, payload, "input_value")
            or _first_text(command, payload, "input")
            or _first_text(command, payload, "prompt"),
            session_id=session_id,
            child_session_id=child_session_id,
            child_run_id=_first_text(command, payload, "child_run_id"),
            source_session_id=_text(payload, "source_session_id"),
            source_run_id=_text(payload, "source_run_id"),
            source_message_id=_text(payload, "source_message_id"),
            schedule_id=_text(payload, "schedule_id"),
            run_record_id=_text(payload, "run_record_id"),
            request_mode=_first_text(command, payload, "request_mode"),
            instance_id=_text(payload, "instance_id"),
            payload=payload,
            target_principal_id=_first_text(command, payload, "target_principal_id"),
            source_principal_type=_text(payload, "source_principal_type"),
            source_principal_id=_text(payload, "source_principal_id"),
            files=_files(command.get("files")),
            run_options=_run_options(command),
        )


@dataclass(frozen=True, slots=True)
class TaskCancel:
    task_id: str
    task_kind: str
    version: int
    source_principal_type: str
    correlation_id: str
    cancel_request_id: str
    cancel_requested_at: str
    payload: JsonObject

    @classmethod
    def from_payload(cls, payload: JsonObject) -> TaskCancel:
        return cls(
            task_id=_text(payload, "task_id"),
            task_kind=_text(payload, "task_kind"),
            version=_integer(payload.get("version")),
            source_principal_type=_text(payload, "source_principal_type"),
            correlation_id=_text(payload, "correlation_id"),
            cancel_request_id=_text(payload, "cancel_request_id"),
            cancel_requested_at=_text(payload, "cancel_requested_at"),
            payload=payload,
        )


@dataclass(frozen=True, slots=True)
class ScheduleCancel:
    """schedule_task.cancel payload (and a schedule_runs.recent entry); the
    run record id is the cancel anchor because a schedule run has no task id."""

    schedule_id: str
    run_record_id: str
    cancel_request_id: str
    cancel_requested_at: str
    payload: JsonObject

    @classmethod
    def from_payload(cls, payload: JsonObject) -> ScheduleCancel:
        return cls(
            schedule_id=_text(payload, "schedule_id"),
            run_record_id=_text(payload, "run_record_id"),
            cancel_request_id=_text(payload, "cancel_request_id"),
            cancel_requested_at=_text(payload, "cancel_requested_at"),
            payload=payload,
        )


@dataclass(frozen=True, slots=True)
class ReleasePush:
    version: str
    payload: JsonObject


@dataclass(frozen=True, slots=True)
class ResumeRequest:
    """agent_loop.resume_requested payload; notification/checkpoint fields are required."""

    notification_id: str
    checkpoint_id: str
    checkpoint_version: int
    session_id: str
    run_id: str
    flow_id: str
    resume_stage: str
    reason: str
    expires_at: str | None
    payload: JsonObject

    @classmethod
    def from_payload(cls, payload: JsonObject) -> ResumeRequest:
        expires_at = _text(payload, "expires_at")
        return cls(
            notification_id=_text(payload, "notification_id"),
            checkpoint_id=_text(payload, "checkpoint_id"),
            checkpoint_version=_integer(payload.get("checkpoint_version")),
            session_id=_text(payload, "session_id"),
            run_id=_text(payload, "run_id"),
            flow_id=_text(payload, "flow_id"),
            resume_stage=_text(payload, "resume_stage"),
            reason=_text(payload, "reason"),
            expires_at=expires_at or None,
            payload=payload,
        )


def _files(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list):
        return None
    files = tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
    return files or None


_RUN_OPTION_KEYS = (
    "reasoning",
    "thinking_effort",
    "model",
    "internet_search",
    "knowledge_scopes",
    "knowledge_docs",
)


def _run_options(value: object) -> JsonObject:
    if not isinstance(value, Mapping):
        return {}
    options: JsonObject = {}
    for key in _RUN_OPTION_KEYS:
        item = value.get(key)
        if key in ("reasoning", "internet_search") and isinstance(item, bool):
            options[key] = item
        elif key in ("thinking_effort", "model") and isinstance(item, str) and item.strip():
            options[key] = item
        elif (
            key in ("knowledge_scopes", "knowledge_docs")
            and isinstance(item, list)
            and item
            and all(isinstance(entry, str) and entry.strip() for entry in item)
        ):
            options[key] = list(item)
    return options


def _text(payload: JsonObject, field: str) -> str:
    value = payload.get(field)
    return value if isinstance(value, str) else ""


def _first_text(primary: JsonObject, fallback: JsonObject, field: str) -> str:
    return _text(primary, field) or _text(fallback, field)


def _integer(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
