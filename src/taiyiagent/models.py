from __future__ import annotations

from copy import deepcopy
from enum import IntEnum, StrEnum
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WireModel(BaseModel):
    """Base for protocol models: snake_case attributes, wire aliases on the
    JSON boundary, ``None`` fields excluded on serialization, and unknown
    inbound fields preserved for forward compatibility."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    def to_wire(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True, exclude_none=True)

    @classmethod
    def from_wire(cls, value: dict[str, Any]) -> Self:
        return cls.model_validate(value)


class EventType(StrEnum):
    MESSAGE = "message"
    HEARTBEAT = "heartbeat"
    ERROR = "error"
    CLOSE = "close"
    CUSTOM = "custom"
    BYTES = "bytes"
    TOOL_CALL = "tool_call"
    FILE_WRITTEN = "file_written"
    CLIENT_TOOL = "client_tool"
    MCP_TOOL = "mcp_tool"
    BUILT_IN = "built_in"


class CloseCode(IntEnum):
    NORMAL = 1000
    # Server draining for a restart: a recoverable disconnect, not an error.
    SERVICE_RESTART = 1012
    INVALID_PATH = 4000
    AUTH_FAILED = 4001
    INVALID_FIRST_FRAME = 4002
    PERMISSION_DENIED = 4003
    FLOW_UNAVAILABLE = 4004
    SESSION_CONFLICT = 4009

    @property
    def description(self) -> str:
        return CLOSE_DESCRIPTIONS[int(self)]

    @property
    def is_error(self) -> bool:
        return self >= 4000


CLOSE_DESCRIPTIONS = {
    1000: "Normal closure",
    1012: "Service restart (server draining)",
    4000: "Invalid WebSocket endpoint path",
    4001: "Authentication failed",
    4002: "First frame timeout or invalid request",
    4003: "Permission, quota, license, or model key denied",
    4004: "Flow not found or unavailable",
    4009: "Session execution conflict",
}


def describe_close(code: int, reason: str | None = None) -> str:
    description = CLOSE_DESCRIPTIONS.get(code, f"Unknown close code: {code}")
    return f"{description}: {reason}" if reason else description


class StreamProtocol(StrEnum):
    AUTO = "auto"
    SSE = "sse"
    WEBSOCKET = "websocket"


class RecoveryPolicy(StrEnum):
    MANUAL = "manual"
    AUTO = "auto"


class SessionState(StrEnum):
    IDLE = "idle"
    CONNECTING = "connecting"
    STREAMING = "streaming"
    TOOL_CALLING = "tool_calling"
    PAUSING = "pausing"
    PAUSED = "paused"
    RESUMING = "resuming"
    CANCELLED = "cancelled"
    DISCONNECTED = "disconnected"
    RESTARTING = "restarting"
    DONE = "done"
    INTERRUPTED = "interrupted"
    ERROR = "error"
    SUSPENDED = "suspended"


class StreamEvent(WireModel):
    event: str
    data: Any = None

    def is_type(self, event_type: EventType) -> bool:
        return self.event == event_type.value

    @property
    def is_message(self) -> bool:
        return self.is_type(EventType.MESSAGE)

    @property
    def is_heartbeat(self) -> bool:
        return self.is_type(EventType.HEARTBEAT)

    @property
    def is_error(self) -> bool:
        return self.is_type(EventType.ERROR)

    @property
    def is_close(self) -> bool:
        return self.is_type(EventType.CLOSE)

    @property
    def is_tool(self) -> bool:
        return self.event in {
            EventType.TOOL_CALL,
            EventType.CLIENT_TOOL,
            EventType.MCP_TOOL,
            EventType.BUILT_IN,
        }

    @property
    def message_text(self) -> str | None:
        if isinstance(self.data, dict):
            chunk = self.data.get("chunk")
            if isinstance(chunk, str):
                return chunk
        return None

    @property
    def is_split_assistant_message(self) -> bool:
        """Backend segment-split signal (Phase 20.5, Java S-11 / Electron 034d03c7).

        A ``message`` event with ``data.split_assistant_message == true`` marks
        the end of the previous AI message; subsequent chunks belong to a new
        one. The backend never sends a text chunk on this event.
        """
        return (
            self.is_message
            and isinstance(self.data, dict)
            and self.data.get("split_assistant_message") is True
        )

    @property
    def error_message(self) -> str | None:
        if not isinstance(self.data, dict):
            return None
        error = self.data.get("error")
        if error is None:
            return None
        return error if isinstance(error, str) else str(error)

    @property
    def error_type(self) -> str | None:
        if not isinstance(self.data, dict):
            return None
        value = self.data.get("type")
        return value if isinstance(value, str) else None

    @property
    def message_name(self) -> str | None:
        """Named control message (``data.name``), e.g. checkpoint/waiting events."""
        if not isinstance(self.data, dict):
            return None
        value = self.data.get("name")
        return value if isinstance(value, str) else None

    @property
    def is_checkpoint_created(self) -> bool:
        return self.message_name == "agent_loop_checkpoint_created"

    @property
    def checkpoint_pause_reason(self) -> str | None:
        if not self.is_checkpoint_created or not isinstance(self.data, dict):
            return None
        value = self.data.get("pause_reason")
        return value if isinstance(value, str) else None

    @property
    def is_user_pause_checkpoint(self) -> bool:
        """Checkpoint of a run that stays paused until the user explicitly resumes
        it; the server ends the stream with a ``close`` right after it (Java fc769db)."""
        if not self.is_checkpoint_created or not isinstance(self.data, dict):
            return False
        return (
            self.data.get("requires_user_resume") is True or self.data.get("pause_reason") == "user"
        )

    @property
    def is_tool_suspend_checkpoint(self) -> bool:
        """Checkpoint frozen while tool calls wait for external final results."""
        return self.is_checkpoint_created and self.checkpoint_pause_reason == "tool_suspend"

    @property
    def checkpoint_status(self) -> str | None:
        if not self.is_checkpoint_created or not isinstance(self.data, dict):
            return None
        value = self.data.get("checkpoint_status")
        return value if isinstance(value, str) else None

    @property
    def is_network_freeze_requested(self) -> bool:
        """Server-initiated network freeze (graceful shutdown): a named
        ``agent_loop_network_freeze_requested`` message, or the
        ``network_freezing`` status form. A user pause is never a freeze."""
        if self.is_message and self.message_name == "agent_loop_network_freeze_requested":
            return True
        if not self.is_message or not isinstance(self.data, dict):
            return False
        if self.data.get("pause_reason") == "user":
            return False
        return any(
            self.data.get(key) == "network_freezing"
            for key in ("run_status", "status", "type", "code")
        )

    @property
    def is_network_resumable_checkpoint(self) -> bool:
        """Checkpoint of a network-frozen run that stays auto-resumable
        (``pause_reason=network`` with explicit ``requires_user_resume=false``).
        A missing flag stays conservative: older backends never trigger it."""
        if not self.is_checkpoint_created or self.checkpoint_pause_reason != "network":
            return False
        assert isinstance(self.data, dict)
        return self.data.get("requires_user_resume") is False

    @property
    def retry_after_seconds(self) -> int | None:
        """``retry_after`` seconds hint of a freeze/checkpoint event; only a
        lower bound for the client's own bounded backoff."""
        if not isinstance(self.data, dict):
            return None
        value = self.data.get("retry_after")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    @property
    def is_agent_loop_waiting(self) -> bool:
        """Resume reached a checkpoint whose tool results are not all in yet;
        the server follows this message with a ``close``."""
        return self.message_name == "agent_loop_waiting"

    @property
    def tool_call_status(self) -> dict[str, Any] | None:
        """``tool_call_status`` message payload (``data.tool_call``); carries the
        platform-redacted ``suspend_metadata`` and optional ``approval_tally``."""
        if self.message_name != "tool_call_status" or not isinstance(self.data, dict):
            return None
        value = self.data.get("tool_call")
        return value if isinstance(value, dict) else None

    @property
    def is_run_snapshot(self) -> bool:
        """``message`` event with ``data.name=run_snapshot``: the authoritative run
        state delivered on attach (run_status + latest checkpoint). Used to
        distinguish a run merely frozen at a resumable checkpoint from one that
        genuinely finished (Java d6aa402 D-AI2-SNAPSHOT)."""
        return self.message_name == "run_snapshot"

    @property
    def run_status(self) -> str | None:
        """``run_status`` of a run_snapshot event (ready/running/network_freezing/...)."""
        if not self.is_run_snapshot or not isinstance(self.data, dict):
            return None
        value = self.data.get("run_status")
        return value if isinstance(value, str) else None

    @property
    def snapshot_checkpoint(self) -> dict[str, Any] | None:
        """The ``checkpoint`` object of a run_snapshot event, or None when the run has none."""
        if not self.is_run_snapshot or not isinstance(self.data, dict):
            return None
        value = self.data.get("checkpoint")
        return value if isinstance(value, dict) else None


class ChatRequest(WireModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    input_value: str | None = None
    session_id: str | None = None
    tweaks: dict[str, Any] | None = None
    run_id: str | None = None
    execution_mode: Literal["start", "attach", "resume"] | None = None
    execution_attempt_id: str | None = None
    after_event_id: str | None = None
    subscription_id: str | None = None
    checkpoint_id: str | None = None
    checkpoint_version: int | None = Field(default=None, ge=1)
    tool_results: list[dict[str, Any]] | None = None
    submission_id: str | None = None
    message_id: str | None = None
    input_files: list[str] | None = Field(default=None, alias="files")
    request_type: Literal["ask", "agent", "plan"] | None = None
    parent_id: str | None = None
    reasoning_enabled: bool | None = Field(default=None, alias="reasoning")
    thinking_effort: Literal["low", "medium", "high"] | None = None
    internet_search: bool | None = None
    knowledge_scopes: list[str] | str | None = None
    knowledge_docs: list[str] | str | None = None
    requested_skill_names: list[str] | None = None
    available_tools: list[Any] | None = None
    client_mcp_servers: dict[str, Any] | str | None = None
    client_id: str | None = None
    device_id: str | None = None
    client_type: Literal["web", "device", "cli", "desktop"] | None = None
    input_type: str | None = None
    output_type: str | None = None
    output_component: str | None = None
    async_: bool | None = Field(default=None, alias="async")
    long_term_memory_enabled: bool | None = None
    cross_session_memory_enabled: bool | None = None
    relation_sessions: list[str] | None = None
    client_context_dir: str | None = None
    current_context_dir: str | None = None
    client_ip: str | None = None
    is_voice_dialogue: bool | None = None
    agent_auto_loop_enabled: bool | None = None
    agent_auto_loop_max_rounds: int | None = Field(default=None, ge=0)
    image_generation_enabled: bool | None = None
    command_execution_target: Literal["server", "client"] | None = None
    max_iterations: int | None = Field(default=None, gt=0)
    agent_continue_windows: int | None = Field(default=None, ge=0)
    agent_app_id: str | None = None
    agent_app_owner_id: str | None = None
    # Session-ownership and acting principal (backend run.py); the agent fills
    # principal_id lazily from its principal_id_supplier when left unset.
    principal_id: str | None = None
    actor_principal_id: str | None = None
    agent_inputs: dict[str, Any] | None = None
    group_id: str | None = None
    master_flow_id: str | None = None
    client_skill_packages: dict[str, Any] | list[dict[str, Any]] | str | None = None
    client_instructions: dict[str, Any] | str | None = None
    model_key: str | None = Field(default=None, alias="model")

    @field_validator("relation_sessions", mode="before")
    @classmethod
    def _normalize_relation_sessions(cls, value: Any) -> list[str] | None:
        return normalize_relation_sessions(value)

    def copy_options_from(self, source: ChatRequest) -> None:
        """Copy request-option fields from a finalized first-frame snapshot
        (retry/repeat/restart); identity and run-correlation fields are excluded."""
        for name in _REQUEST_OPTION_FIELDS:
            setattr(self, name, deepcopy(getattr(source, name)))


_REQUEST_OPTION_FIELDS = (
    "request_type",
    "input_type",
    "output_type",
    "model_key",
    "reasoning_enabled",
    "thinking_effort",
    "internet_search",
    "knowledge_scopes",
    "knowledge_docs",
    "agent_auto_loop_enabled",
    "agent_auto_loop_max_rounds",
    "image_generation_enabled",
    "group_id",
    "relation_sessions",
    "client_instructions",
    "agent_app_id",
    "agent_app_owner_id",
    "client_context_dir",
    "long_term_memory_enabled",
    "cross_session_memory_enabled",
    "command_execution_target",
    "max_iterations",
    "agent_continue_windows",
    "agent_inputs",
    "master_flow_id",
    "output_component",
    "client_type",
)


def normalize_relation_sessions(value: Any) -> list[str] | None:
    """Session-level API semantics: strip blanks, dedupe in order, cap at 5,
    and collapse an empty result to None so the wire omits the field."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("relation_sessions must be a list of session IDs")
    normalized: list[str] = []
    for item in value:
        trimmed = item.strip() if isinstance(item, str) else ""
        if not trimmed or trimmed in normalized:
            continue
        normalized.append(trimmed)
        if len(normalized) >= 5:
            break
    return normalized or None


class ToolCall(WireModel):
    id: str = ""
    name: str
    arguments: Any = None
    type: str | None = None
    flow_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    message_id: str | None = None
    # Server run budget of the tool event, read by code mode to cap the script.
    timeout_seconds: float | None = None

    @property
    def arguments_dict(self) -> dict[str, Any]:
        if self.arguments is None:
            return {}
        if isinstance(self.arguments, dict):
            return self.arguments
        raise ValueError("Tool arguments must be an object")

    @classmethod
    def from_event(
        cls,
        event: StreamEvent,
        *,
        default_flow_id: str,
        default_session_id: str,
    ) -> Self:
        if not isinstance(event.data, dict):
            raise ValueError("Tool event data must be an object")
        function = event.data.get("function") or event.data.get("command")
        if not isinstance(function, dict):
            raise ValueError("Tool event is missing function or command")
        context = event.data.get("context")
        if not isinstance(context, dict):
            context = {}
        default_name = "shell_exec" if event.event == EventType.BUILT_IN else "unknown"
        return cls(
            id=str(function.get("id") or ""),
            name=str(function.get("name") or default_name),
            arguments=function.get("arguments"),
            type=event.event,
            flow_id=str(event.data.get("flow_id") or default_flow_id),
            session_id=str(context.get("session_id") or default_session_id),
            run_id=context.get("run_id"),
            message_id=context.get("message_id"),
            timeout_seconds=(
                timeout_seconds
                if isinstance(timeout_seconds := event.data.get("timeout_seconds"), (int, float))
                and not isinstance(timeout_seconds, bool)
                else None
            ),
        )


class ToolSuspendPayload(WireModel):
    """Client tool suspension declaration (Phase 17.1).

    Wire shape mirrors backend ``ToolSuspendPayload`` (extra=forbid): only
    ``result`` / ``response`` / ``deadline``. ``result`` may carry
    ``correlation_id`` (<=128 chars), ``result_token`` (provider backfill
    secret; the platform keeps only its sha256), ``approvers`` (<=64),
    ``approval`` (any/all/quorum rule) and ``notify`` (False = fully silent).
    ``result_token`` must never be logged or persisted outside the report
    payload itself.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    result: Any = None
    response: str | None = None
    deadline: str | None = None

    @field_validator("deadline")
    @classmethod
    def _validate_deadline(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from datetime import datetime

        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("suspend deadline must be an ISO 8601 timestamp") from exc
        return value


class ToolSuspendAck(WireModel):
    """Server acknowledgement of a suspension report (``suspend`` in the ack).

    ``todo_url`` is only present when ``notify`` is False and the platform has
    an approval page template configured.
    """

    correlation_id: str
    deadline: str | None = None
    notify: bool = True
    todo_url: str | None = None


class ToolResult(WireModel):
    tool_call_id: str
    success: bool | None = None
    result: Any = None
    error: str | None = None
    suspend: ToolSuspendPayload | None = None

    @classmethod
    def ok(cls, tool_call_id: str, result: Any = None) -> Self:
        return cls(tool_call_id=tool_call_id, success=True, result=result)

    @classmethod
    def fail(cls, tool_call_id: str, error: str) -> Self:
        return cls(tool_call_id=tool_call_id, success=False, error=error)

    @classmethod
    def suspended(
        cls,
        tool_call_id: str,
        *,
        result: Any = None,
        response: str | None = None,
        deadline: str | None = None,
    ) -> Self:
        """Accepted-but-not-finished: the platform waits for an external final
        result (approval vote, provider backfill or deadline expiry)."""
        return cls(
            tool_call_id=tool_call_id,
            suspend=ToolSuspendPayload(result=result, response=response, deadline=deadline),
        )

    @property
    def is_suspend(self) -> bool:
        return self.suspend is not None


class SuspendedToolResultItem(WireModel):
    """One final-result backfill entry (Phase 17.3).

    ``call_id`` and ``correlation_id`` are mutually exclusive locators; when
    backfilling by ``call_id`` the run comes from the item-level or
    request-level ``run_id``. ``success`` may be omitted when ``error`` is
    provided (the platform then treats it as failure).
    """

    call_id: str | None = None
    run_id: str | None = None
    correlation_id: str | None = None
    success: bool | None = None
    result: Any = None
    error: str | None = None


class SuspendedToolResultSubmitResult(WireModel):
    """Response of ``POST /run/sessions/{sid}/tool-results``."""

    checkpoint_id: str
    run_id: str
    session_id: str
    status: str
    changed: bool
    ready: bool
    waiting_call_ids: list[str] = Field(default_factory=list)
    uncertain_call_ids: list[str] = Field(default_factory=list)


class ApprovalTally(WireModel):
    """Multi-approver tally snapshot; ``None`` on a call means any-mode."""

    approved_by: list[str] = Field(default_factory=list)
    rejected_by: list[str] = Field(default_factory=list)
    pending: list[str] = Field(default_factory=list)
    approve_threshold: int = 1
    reject_min: int = 1
    outcome: str = "pending"
    reason: str | None = None


class WaitingToolCall(WireModel):
    """Suspended tool call view (waiting list and detail share this shape).

    ``result``/``response`` are the provider-declared suspension metadata with
    secrets already stripped by the platform; ``approval`` carries the
    any/all/quorum rule and ``tally`` is ``None`` for any-mode calls.

    Display fields (backend 839f34b7ed, Phase 21.1): ``session_title`` is the
    owning session's title (``None`` when untitled); ``requester_user_id`` is
    the user who initiated the call; ``requester_name`` falls back to username
    then user id server-side (``None`` when the user no longer exists);
    ``requester_kind`` is the requester principal kind — ``desktop`` for human
    accounts, ``agentbot`` for service accounts (renamed from ``virtual_person``
    by backend 68944120f6). Kept as plain ``str | None`` for forward
    compatibility with future principal kinds.
    """

    call_id: str
    status: str
    run_id: str | None = None
    session_id: str | None = None
    session_title: str | None = None
    flow_id: str | None = None
    tool_name: str | None = None
    requester_user_id: str | None = None
    requester_name: str | None = None
    requester_kind: str | None = None
    correlation_id: str | None = None
    result: Any = None
    response: str | None = None
    suspended_at: str | None = None
    deadline: str | None = None
    approver_user_ids: list[str] = Field(default_factory=list)
    approval: dict[str, Any] = Field(default_factory=dict)
    notify: bool = True
    tally: ApprovalTally | None = None


class ToolDecisionResult(WireModel):
    """Response of ``POST /run/tool-calls/{run}/{call}/decisions``."""

    decision: str
    outcome: str
    tally: ApprovalTally | None = None
    changed: bool = False
    ready: bool = False


class AgentLoopControlResult(WireModel):
    session_id: str
    run_id: str
    status: str
    request_id: str
    checkpoint_id: str | None = None
    subtask_cancel_requested: int = 0
    subtask_cancel_pending: int = 0
    subtask_cancel_failed: bool = False


class ResumableCheckpoint(WireModel):
    id: str
    flow_id: str
    session_id: str
    run_id: str
    origin_client_id: str | None = None
    origin_device_id: str | None = None
    status: str
    version: int
    resume_stage: str | None = None
    pause_reason: str | None = None
    requires_user_resume: bool = False
    waiting_call_ids: list[str] = Field(default_factory=list)
    pending_call_ids: list[str] = Field(default_factory=list)
    uncertain_call_ids: list[str] = Field(default_factory=list)
    last_submission_id: str | None = None
    last_submission_hash: str | None = None
    updated_at: str | None = None
    expires_at: str | None = None

    @property
    def has_uncertain_side_effects(self) -> bool:
        return bool(self.pending_call_ids or self.uncertain_call_ids)


class RunContext(WireModel):
    run_id: str | None = None
    checkpoint_id: str | None = None
    checkpoint_version: int | None = None
    after_event_id: str | None = None
    execution_attempt_id: str | None = None
    last_input_value: str | None = None
    last_tweaks: dict[str, Any] = Field(default_factory=dict)
    last_input_files: list[str] = Field(default_factory=list)
    request_type: Literal["ask", "agent", "plan"] | None = None
    recovery_generation: int = 0
    persisted: bool = False
    last_request: ChatRequest | None = None
    options_snapshot: ChatRequest | None = None
    available_tools: list[Any] | None = None
    # Finalized client_mcp_servers snapshot (Java RunContext.clientMcpServers
    # parity, Phase 19.3): attach/resume recovery and retry/repeat templates
    # replay the binding instead of re-deriving it from current plugins.
    client_mcp_servers: dict[str, Any] | str | None = None
    client_skill_packages: list[dict[str, Any]] = Field(default_factory=list)
    requested_skill_names: list[str] = Field(default_factory=list)
    skill_diagnostics: list[str] = Field(default_factory=list)
    # Observation-only suspension tracking (Phase 17.7, Java RunContext parity):
    # waiting/uncertain call ids from tool_call_status and agent_loop_waiting
    # events. Never fed back into resume requests or recovery decisions.
    waiting_call_ids: list[str] = Field(default_factory=list)
    uncertain_call_ids: list[str] = Field(default_factory=list)
    # Authoritative run state from the attach run_snapshot (Java d6aa402
    # D-AI2-SNAPSHOT): a run frozen at a resumable checkpoint reports
    # run_status=ready with a ready checkpoint even though the attach stream
    # closes with run_finished=true. The close handler must not misread DONE.
    snapshot_run_status: str | None = None
    snapshot_checkpoint_resumable: bool = False
    # The run_snapshot is an attach-time observation. Once a resume/restart
    # begins it is stale: the resumed run's own terminal close must finalize
    # DONE, not re-trigger the attach-snapshot DISCONNECTED fallback.
    snapshot_consumed: bool = False
    # Server-initiated network freeze observed on this run and not yet settled.
    # It outranks a run_finished=true close: the run is frozen at a resumable
    # checkpoint, not completed.
    network_freeze_seen: bool = False
    retry_after_hint_seconds: int | None = None

    def begin(self, request: ChatRequest) -> None:
        self.run_id = request.run_id
        self.checkpoint_id = request.checkpoint_id
        self.checkpoint_version = request.checkpoint_version
        self.after_event_id = request.after_event_id
        self.execution_attempt_id = request.execution_attempt_id
        self.last_input_value = request.input_value
        self.last_tweaks = dict(request.tweaks or {})
        self.last_input_files = list(request.input_files or [])
        self.request_type = request.request_type
        self.client_mcp_servers = deepcopy(request.client_mcp_servers)
        self.client_skill_packages = deepcopy(
            request.client_skill_packages if isinstance(request.client_skill_packages, list) else []
        )
        self.requested_skill_names = list(request.requested_skill_names or [])
        self.skill_diagnostics = []
        self.last_request = request.model_copy(deep=True)
        snapshot = ChatRequest()
        snapshot.copy_options_from(request)
        self.options_snapshot = snapshot
        self.persisted = False
        self.waiting_call_ids = []
        self.uncertain_call_ids = []
        self.snapshot_run_status = None
        self.snapshot_checkpoint_resumable = False
        self.snapshot_consumed = False
        self.network_freeze_seen = False
        self.retry_after_hint_seconds = None

    def next_recovery_generation(self) -> int:
        self.recovery_generation += 1
        return self.recovery_generation

    def update_control(self, result: AgentLoopControlResult, expected_generation: int) -> bool:
        if self.recovery_generation != expected_generation:
            return False
        self.run_id = result.run_id or self.run_id
        self.checkpoint_id = result.checkpoint_id or self.checkpoint_id
        return True

    def update_checkpoint(self, checkpoint: ResumableCheckpoint, expected_generation: int) -> bool:
        if self.recovery_generation != expected_generation:
            return False
        self.run_id = checkpoint.run_id
        self.checkpoint_id = checkpoint.id
        self.checkpoint_version = checkpoint.version
        self.persisted = True
        return True

    def adopt_execution(
        self,
        run_id: str | None,
        execution_attempt_id: str | None,
        expected_generation: int,
    ) -> bool:
        if (
            self.recovery_generation != expected_generation
            or not run_id
            or (self.run_id is not None and self.run_id != run_id)
        ):
            return False
        self.run_id = run_id
        if execution_attempt_id:
            self.execution_attempt_id = execution_attempt_id
        return True

    def update(self, event: StreamEvent) -> None:
        if not isinstance(event.data, dict):
            return
        event_run_id = _nonblank(event.data.get("run_id"))
        if self.run_id and event_run_id and self.run_id != event_run_id:
            return
        if event_run_id:
            self.run_id = event_run_id
        attempt_id = _nonblank(event.data.get("execution_attempt_id"))
        if attempt_id:
            self.execution_attempt_id = attempt_id
        event_id = _nonblank(event.data.get("event_id"))
        if event_id:
            self.after_event_id = event_id
            self.persisted = True
        checkpoint_id = _nonblank(event.data.get("checkpoint_id"))
        if checkpoint_id:
            self.checkpoint_id = checkpoint_id
        version = event.data.get("checkpoint_version")
        if isinstance(version, int) and not isinstance(version, bool):
            self.checkpoint_version = version
        # The freeze fact is recorded whatever the event order (freeze before or
        # after the checkpoint, or the checkpoint alone when the freeze event was
        # lost). A user pause checkpoint never matches either predicate.
        if event.is_network_freeze_requested or event.is_network_resumable_checkpoint:
            self.network_freeze_seen = True
            hint = event.retry_after_seconds
            if hint is not None:
                self.retry_after_hint_seconds = hint
        status = event.tool_call_status
        if status is not None:
            call_id = _nonblank(status.get("call_id"))
            call_status = _nonblank(status.get("status"))
            if call_id is not None:
                if call_status == "waiting":
                    if call_id not in self.waiting_call_ids:
                        self.waiting_call_ids.append(call_id)
                elif call_status == "uncertain":
                    if call_id not in self.uncertain_call_ids:
                        self.uncertain_call_ids.append(call_id)
                elif call_status is not None:
                    # Any other status (success/error/cancelled/...) resolves the wait.
                    if call_id in self.waiting_call_ids:
                        self.waiting_call_ids.remove(call_id)
                    if call_id in self.uncertain_call_ids:
                        self.uncertain_call_ids.remove(call_id)
        elif event.is_agent_loop_waiting:
            self._replace_ids(self.waiting_call_ids, event.data.get("waiting_call_ids"))
            self._replace_ids(self.uncertain_call_ids, event.data.get("uncertain_call_ids"))
        elif event.is_tool_suspend_checkpoint:
            # The checkpoint-created event is this run's authoritative suspension
            # set (Java D-AT-RESUME-RACE-2). A ready checkpoint means the backfill
            # landed: ids observed waiting earlier on the stream are stale. A
            # waiting checkpoint seeds the ids so a missed tool_call_status still
            # leaves a non-empty set. Backends that send no arrays leave the
            # observed set untouched.
            if event.checkpoint_status == "ready":
                self.waiting_call_ids.clear()
                self.uncertain_call_ids.clear()
            else:
                self._replace_ids(self.waiting_call_ids, event.data.get("waiting_call_ids"))
                self._replace_ids(self.uncertain_call_ids, event.data.get("uncertain_call_ids"))
        elif event.is_run_snapshot:
            # A fresh snapshot is a new observation and supersedes any consumed
            # one; otherwise a stale snapshot_consumed=True (set when an earlier
            # resume began) would make a later attach's frozen ready snapshot
            # read as non-resumable and missettle DONE (Java d6aa402 parity).
            self.snapshot_consumed = False
            self.snapshot_run_status = event.run_status
            checkpoint = event.snapshot_checkpoint
            self.snapshot_checkpoint_resumable = (
                checkpoint is not None
                and checkpoint.get("status") == "ready"
                and checkpoint.get("requires_user_resume") is not True
                and self._is_empty_array(checkpoint.get("waiting_call_ids"))
                and self._is_empty_array(checkpoint.get("uncertain_call_ids"))
            )
            if checkpoint is not None:
                snapshot_checkpoint_id = _nonblank(checkpoint.get("id"))
                if snapshot_checkpoint_id is not None:
                    self.checkpoint_id = snapshot_checkpoint_id
                snapshot_version = checkpoint.get("version")
                if isinstance(snapshot_version, int) and not isinstance(snapshot_version, bool):
                    self.checkpoint_version = snapshot_version

    @property
    def has_outstanding_suspensions(self) -> bool:
        """Tool calls observed waiting or with an uncertain outcome on this run."""
        return bool(self.waiting_call_ids or self.uncertain_call_ids)

    @property
    def is_snapshot_resumable(self) -> bool:
        """True when the attach run_snapshot proved the run is frozen at a ready,
        auto-resumable checkpoint (run_status=ready). The attach stream's
        run_finished=true close only means the subscription ended; the model
        still needs an explicit resume(checkpoint) to continue."""
        return (
            self.snapshot_checkpoint_resumable
            and self.snapshot_run_status == "ready"
            and not self.snapshot_consumed
        )

    def consume_network_freeze(self) -> None:
        """Consume the freeze fact: it drove one DISCONNECTED settlement; a
        later freeze on the resumed run re-arms it via ``update``."""
        self.network_freeze_seen = False

    def note_retry_after_hint(self, seconds: int) -> None:
        if seconds >= 0:
            self.retry_after_hint_seconds = seconds

    def consume_snapshot(self) -> None:
        """Mark the attach snapshot consumed: a resume/restart has begun, so its
        terminal close is authoritative (Java d6aa402 RunContext parity)."""
        self.snapshot_consumed = True

    @staticmethod
    def _is_empty_array(value: Any) -> bool:
        # Java d6aa402 isEmptyArray parity: null, non-array, or empty array all
        # count as "no outstanding calls"; a malformed non-array value must not
        # block the frozen-snapshot recovery fallback.
        return value is None or not isinstance(value, list) or not value

    @staticmethod
    def _replace_ids(target: list[str], values: Any) -> None:
        if not isinstance(values, list):
            return
        replacement = [item for item in values if _nonblank(item) is not None]
        target[:] = replacement

    def adopt_waiting_run(self, run_id: str) -> bool:
        """Restart reconciliation of a platform-confirmed waiting freeze
        (Phase 17.7, Java RunContext.adoptWaitingRun parity).

        Only valid while no run identity is known locally. Deliberately does
        not adopt the snapshot's call ids: they may be stale after a restart
        and could wrongly re-trigger the missed-event freeze fallback.
        """
        if self.run_id is not None or not run_id.strip():
            return False
        self.run_id = run_id
        self.waiting_call_ids = []
        self.uncertain_call_ids = []
        return True


def _nonblank(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None
