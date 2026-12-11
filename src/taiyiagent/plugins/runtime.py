from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Protocol

from ..errors import redact
from ..models import ToolCall, ToolResult
from ..transport.capabilities import (
    MAX_NOTICE_TTL_SECONDS,
    NOTICE_CHANNELS,
    NOTICE_INTENTS,
    ScheduleClient,
)
from ..transport.config import FlowMetadata
from ..transport.rest import RestClient
from .definitions import tool_definition
from .manager import PluginManager, ToolExecutionContext

# Top-level fields accepted by backend ClientScheduleTaskCreate/Update (Phase 20.1,
# Java a78c9c8 S-1). Extension options (session_mode/timeout_seconds/mcp_server_ids/
# skill_names) have no backend columns and are persisted through metadata_payload only.
_SCHEDULE_FIELDS = frozenset(
    {
        "name",
        "description",
        "schedule_type",
        "run_at",
        "interval_seconds",
        "cron_expr",
        "prompt",
        "request_mode",
        "working_directory",
        "session_id",
        "group_id",
        "timezone",
        "effective_start_at",
        "effective_end_at",
        "action_kind",
        "notice_payload",
    }
)
# Notice payload keys the backend notice router consumes (S-14); others are dropped.
_NOTICE_STRING_FIELDS = frozenset(
    {"target_principal_id", "title", "dedup_key", "channel", "intent"}
)
_ACTION_KINDS = ("agent_prompt", "notice", "voice_broadcast")
# Extension option keys persisted inside metadata_payload, aligned with Electron
# SCHEDULE_OPTION_KEYS (schedule-tool-handle.js).
_SCHEDULE_OPTION_KEYS = ("timeout_seconds", "session_mode", "mcp_server_ids", "skill_names")
_SCHEDULE_PROPERTIES: dict[str, Any] = {
    "name": {"type": "string"},
    "description": {"type": "string"},
    "schedule_type": {"type": "string", "enum": ["once", "interval", "cron"]},
    "run_at": {"type": "string"},
    "interval_seconds": {"type": "integer", "minimum": 60},
    "cron_expr": {"type": "string"},
    "prompt": {"type": "string"},
    "request_mode": {"type": "string", "enum": ["agent", "ask", "plan", "command"]},
    "working_directory": {"type": "string"},
    "session_mode": {"type": "string", "enum": ["always_new", "new_once", "existing"]},
    "session_id": {"type": "string"},
    "group_id": {"type": "string"},
    "timezone": {"type": "string"},
    "effective_start_at": {"type": "string"},
    "effective_end_at": {"type": "string"},
    "timeout_seconds": {"type": "integer", "minimum": 1},
    "mcp_server_ids": {"type": "array", "items": {"type": "string"}},
    "skill_names": {"type": "array", "items": {"type": "string"}},
    "reasoning": {"type": "boolean"},
    "model": {"type": "string"},
    "action_kind": {"type": "string", "enum": list(_ACTION_KINDS)},
    "notice_payload": {"type": "object"},
}


@dataclass(frozen=True)
class ScheduleRoute:
    """Trusted routing identity for schedule tasks (Phase 20.1, Java ScheduleRoute S-4).

    The platform routes a schedule with a missing ``client_type`` to the user's
    desktop client by default. An SDK client must stamp its own identity onto
    every create/update/list/toggle call, otherwise tasks are dispatched to the
    wrong executor. Per user decision (2026-12-02, route source A) TaiyiAgent
    reuses its own client_id/device_id/client_type as the default route; a route
    that is missing or incomplete rejects create/update instead of silently
    falling back to the desktop default (Java D2).
    """

    client_type: str | None = None
    client_id: str | None = None
    device_id: str | None = None
    # Source principal for notice / voice_broadcast schedules (S-14); unset lets
    # the backend resolve the default for the calling account.
    principal_id: str | None = None

    def __post_init__(self) -> None:
        for name in ("client_type", "client_id", "device_id", "principal_id"):
            value = getattr(self, name)
            normalized = value.strip() if isinstance(value, str) and value.strip() else None
            object.__setattr__(self, name, normalized)

    @classmethod
    def worker(cls, client_id: str | None, device_id: str | None) -> ScheduleRoute:
        """Route of a collaboration worker connection (client-type maps to cli)."""
        return cls("cli", client_id, device_id)

    @property
    def is_complete(self) -> bool:
        return self.client_type is not None and (
            self.client_id is not None or self.device_id is not None
        )

    def query(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.client_id is not None:
            out["client_id"] = self.client_id
        if self.device_id is not None:
            out["device_id"] = self.device_id
        return out


class ScheduleTools:
    def __init__(self, rest: RestClient, route: ScheduleRoute | None = None) -> None:
        self.schedules = ScheduleClient(rest)
        self.route = route

    async def list(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        filters: dict[str, Any] = {
            "offset": 0,
            "limit": 100,
            "is_template": call.arguments_dict.get("is_template") is True,
            "flow_id": _flow_id(context),
        }
        if self.route is not None:
            filters.update(self.route.query())
        return await self._run(call, lambda: self.schedules.list(filters=filters))

    async def create(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            arguments = call.arguments_dict
            _validate_schedule(arguments)
            _validate_existing_session(arguments)
            self._require_route()
            # S-14: notice / voice_broadcast schedules carry action_kind and a
            # normalized notice_payload as backend columns; the prompt defaults
            # to the notice text because the backend requires a non-blank prompt.
            action_kind = _action_kind(arguments, "agent_prompt")
            payload = _schedule_payload(arguments)
            if action_kind == "agent_prompt":
                payload.pop("notice_payload", None)
            else:
                notice = _normalize_notice_payload(arguments.get("notice_payload"), action_kind)
                payload["notice_payload"] = notice
                payload["action_kind"] = action_kind
                if not str(payload.get("prompt") or "").strip():
                    payload["prompt"] = notice["text"]
            # S-5: default the working directory to the trusted session workspace
            # so an LLM omission never leaves the execution directory empty.
            if not str(payload.get("working_directory") or "").strip():
                if context.workspace is not None:
                    payload["working_directory"] = str(context.workspace)
            _clean_schedule_params(payload)
            payload["flow_id"] = _flow_id(context)
            self._apply_route(payload)
            # S-2: reasoning/model must be persisted with the task; what the UI
            # selects at trigger time is irrelevant. Explicit tool arguments
            # override the session capability snapshot.
            metadata: dict[str, Any] = {}
            capabilities = context.capabilities or {}
            if "reasoning" in arguments:
                if not isinstance(arguments["reasoning"], bool):
                    raise ValueError("reasoning must be a boolean")
                reasoning = arguments["reasoning"]
            else:
                reasoning = capabilities.get("reasoning") is True
            metadata["reasoning"] = reasoning
            if "model" in arguments:
                if not isinstance(arguments["model"], str):
                    raise ValueError("model must be a string")
                model: str | None = arguments["model"]
            else:
                snapshot_model = capabilities.get("model")
                model = snapshot_model if isinstance(snapshot_model, str) else None
            if model is not None and model.strip():
                metadata["model"] = model
            # S-1: extension options are only persisted through metadata_payload;
            # the backend silently drops unknown top-level fields.
            _merge_schedule_options(metadata, arguments)
            payload["metadata_payload"] = metadata
        except Exception as exc:
            return ToolResult.fail(call.id, redact(exc))
        return await self._run(call, lambda: self.schedules.create(payload))

    async def update(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            arguments = call.arguments_dict
            schedule_id = _required(arguments, "schedule_id")
            self._require_route()
            payload = _schedule_payload(arguments)
            if "schedule_type" in payload:
                _validate_schedule(payload)
                _clean_schedule_params(payload)
            has_options = any(key in arguments for key in _SCHEDULE_OPTION_KEYS) or (
                "reasoning" in arguments or "model" in arguments
            )
            touches_session = "session_mode" in arguments or "session_id" in arguments
            touches_action = "action_kind" in arguments or "notice_payload" in arguments
            existing: dict[str, Any] | None = None
            if not payload and not has_options and not touches_session and not touches_action:
                raise ValueError("No schedule fields were supplied")
            if has_options or touches_session:
                # S-3: metadata_payload is replaced wholesale by the backend; read
                # the saved task first and merge so untouched options (and
                # reasoning/model) survive the update.
                # Known boundary (Java review #2): GET -> merge -> PATCH has no
                # etag/version guard, so a concurrent writer (e.g. the desktop UI)
                # inside this window can be overwritten. Electron has the same
                # window; a cross-SDK fix needs backend merge semantics or
                # optimistic locking and is tracked separately.
                fetched = await self.schedules.get(schedule_id)
                existing = fetched if isinstance(fetched, dict) else None
                saved = existing.get("metadata_payload") if isinstance(existing, dict) else None
                metadata = deepcopy(saved) if isinstance(saved, dict) else {}
                if has_options:
                    _merge_schedule_options(metadata, arguments)
                    if "reasoning" in arguments:
                        if not isinstance(arguments["reasoning"], bool):
                            raise ValueError("reasoning must be a boolean")
                        metadata["reasoning"] = arguments["reasoning"]
                    if "model" in arguments:
                        if not isinstance(arguments["model"], str):
                            raise ValueError("model must be a string")
                        if arguments["model"].strip():
                            metadata["model"] = arguments["model"]
                        else:
                            metadata.pop("model", None)
                if has_options:
                    payload["metadata_payload"] = metadata
                if touches_session:
                    # Java review #1: validate the FINAL state, not just this
                    # call's arguments. The backend allows clearing session_id
                    # via explicit null; clearing it while the saved session_mode
                    # stays "existing" would persist a contradictory task.
                    final_mode = (
                        arguments["session_mode"]
                        if isinstance(arguments.get("session_mode"), str)
                        else str(metadata.get("session_mode") or "")
                    )
                    if "session_id" in payload:
                        final_session_id = str(payload.get("session_id") or "")
                    elif isinstance(existing, dict):
                        final_session_id = str(existing.get("session_id") or "")
                    else:
                        final_session_id = ""
                    if final_mode == "existing" and not final_session_id.strip():
                        raise ValueError(
                            "session_id is required when session_mode is existing "
                            "(the saved task uses existing mode; supply a session_id "
                            "or change session_mode)"
                        )
            else:
                _validate_existing_session(arguments)
            if touches_action:
                # S-14: validate the action_kind transition against the saved
                # task; the backend rejects a notice task without a payload and
                # an agent_prompt task carrying one.
                # argument errors are rejected before the saved task is read.
                explicit_kind = arguments.get("action_kind")
                if isinstance(explicit_kind, str) and explicit_kind.strip():
                    final_kind = _action_kind(arguments, "agent_prompt")
                    if final_kind == "agent_prompt" and arguments.get("notice_payload") is not None:
                        raise ValueError(
                            "notice_payload is only valid for notice/voice_broadcast schedules"
                        )
                else:
                    final_kind = ""
                if existing is None:
                    needs_saved = final_kind == "" or "notice_payload" not in arguments
                    if (
                        final_kind == "agent_prompt"
                        and not str(payload.get("prompt") or "").strip()
                    ):
                        needs_saved = True
                    if needs_saved:
                        fetched = await self.schedules.get(schedule_id)
                        existing = fetched if isinstance(fetched, dict) else None
                saved_task = existing if isinstance(existing, dict) else {}
                if not final_kind:
                    saved_kind = saved_task.get("action_kind")
                    final_kind = _action_kind(
                        arguments,
                        saved_kind
                        if isinstance(saved_kind, str) and saved_kind.strip()
                        else "agent_prompt",
                    )
                if final_kind == "agent_prompt":
                    payload["notice_payload"] = None
                    if not str(payload.get("prompt") or "").strip():
                        saved_prompt = str(saved_task.get("prompt") or "")
                        if not saved_prompt.strip():
                            raise ValueError(
                                "prompt is required when switching a schedule to agent_prompt"
                            )
                        payload["prompt"] = saved_prompt
                else:
                    payload["notice_payload"] = _normalize_notice_payload(
                        arguments["notice_payload"]
                        if "notice_payload" in arguments
                        else saved_task.get("notice_payload"),
                        final_kind,
                    )
                payload["action_kind"] = final_kind
            payload["flow_id"] = _flow_id(context)
            self._apply_route(payload)
        except Exception as exc:
            return ToolResult.fail(call.id, redact(exc))
        return await self._run(call, lambda: self.schedules.update(schedule_id, payload))

    async def delete(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            schedule_id = _required(call.arguments_dict, "schedule_id")
            await self.schedules.delete(schedule_id)
            return ToolResult.ok(call.id, {"schedule_id": schedule_id, "deleted": True})
        except Exception as exc:
            return ToolResult.fail(call.id, redact(exc))

    async def toggle(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            schedule_id = _required(call.arguments_dict, "schedule_id")
            disabled = call.arguments_dict.get("disabled")
            if not isinstance(disabled, bool):
                raise ValueError("disabled must be boolean")
            route_query = self.route.query() if self.route is not None else {}
            operation = self.schedules.disable if disabled else self.schedules.enable
            result = await operation(schedule_id, route=route_query)
            if result is None:
                result = {"schedule_id": schedule_id, "disabled": disabled}
            return ToolResult.ok(call.id, result)
        except Exception as exc:
            return ToolResult.fail(call.id, redact(exc))

    async def runs(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            schedule_id = _required(call.arguments_dict, "schedule_id")
            limit = call.arguments_dict.get("limit", 10)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
                raise ValueError("limit must be between 1 and 100")
        except Exception as exc:
            return ToolResult.fail(call.id, redact(exc))
        return await self._run(
            call, lambda: self.schedules.runs(schedule_id, offset=0, limit=limit)
        )

    def _require_route(self) -> None:
        if self.route is None or not self.route.is_complete:
            raise ValueError(
                "Schedule create/update requires a trusted route "
                "(client_type plus client_id or device_id); without it the platform "
                "would dispatch the task to the user's desktop client. Register "
                "ScheduleTools with a ScheduleRoute from the client identity."
            )

    def _apply_route(self, payload: dict[str, Any]) -> None:
        # Trusted identity always wins: LLM-supplied client_type/client_id/device_id
        # are overwritten and can never forge the dispatch target (S-4).
        assert self.route is not None
        payload["client_type"] = self.route.client_type
        payload.pop("client_id", None)
        payload.pop("device_id", None)
        payload.pop("principal_id", None)
        payload.update(self.route.query())
        if self.route.principal_id is not None:
            payload["principal_id"] = self.route.principal_id

    @staticmethod
    async def _run(call: ToolCall, operation: Callable[[], Awaitable[Any]]) -> ToolResult:
        try:
            return ToolResult.ok(call.id, await operation())
        except Exception as exc:
            return ToolResult.fail(call.id, redact(exc))

    @staticmethod
    def register(
        manager: PluginManager, rest: RestClient, route: ScheduleRoute | None = None
    ) -> ScheduleTools:
        plugin = ScheduleTools(rest, route)
        entries = (
            (
                "schedule_list",
                "List platform schedules visible to the current user.",
                {"is_template": {"type": "boolean"}},
                (),
                plugin.list,
            ),
            (
                "schedule_create",
                "Create a platform schedule.",
                _SCHEDULE_PROPERTIES,
                ("name", "schedule_type", "prompt"),
                plugin.create,
            ),
            (
                "schedule_update",
                "Update selected fields of a platform schedule.",
                {"schedule_id": {"type": "string"}, **_SCHEDULE_PROPERTIES},
                ("schedule_id",),
                plugin.update,
            ),
            (
                "schedule_delete",
                "Delete a platform schedule.",
                {"schedule_id": {"type": "string"}},
                ("schedule_id",),
                plugin.delete,
            ),
            (
                "schedule_toggle",
                "Enable or disable a platform schedule.",
                {"schedule_id": {"type": "string"}, "disabled": {"type": "boolean"}},
                ("schedule_id", "disabled"),
                plugin.toggle,
            ),
            (
                "schedule_runs",
                "List execution records for a schedule.",
                {
                    "schedule_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                ("schedule_id",),
                plugin.runs,
            ),
        )
        for name, description, properties, required, handler in entries:
            manager.register(
                name,
                handler,
                definition=tool_definition(name, description, properties, required=required),
            )
        return plugin


class SessionContextPlugin:
    def __init__(self, metadata_provider: Callable[[], Awaitable[FlowMetadata]]) -> None:
        self.metadata_provider = metadata_provider

    async def read(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            metadata = await self.metadata_provider()
            return ToolResult.ok(
                call.id,
                {
                    "flow_id": context.flow_id,
                    "session_id": context.session_id,
                    "run_id": context.run_id,
                    "task_id": context.task_id,
                    "message_id": context.message_id,
                    "request_mode": context.request_mode,
                    "capabilities": deepcopy(dict(context.capabilities or {})),
                    "allowed_tools": sorted(context.allowed_tools or ()),
                    "flow_metadata": metadata.raw,
                },
            )
        except Exception as exc:
            return ToolResult.fail(call.id, redact(exc))

    @staticmethod
    def register(
        manager: PluginManager, metadata_provider: Callable[[], Awaitable[FlowMetadata]]
    ) -> SessionContextPlugin:
        plugin = SessionContextPlugin(metadata_provider)
        manager.register(
            "session_context",
            plugin.read,
            definition=tool_definition(
                "session_context",
                "Read trusted session identity, subtask capabilities, and current Flow metadata.",
                {},
            ),
        )
        return plugin


class TodoPlugin:
    def __init__(self) -> None:
        self._sessions: dict[str, list[dict[str, Any]]] = {}

    async def write(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            if not context.session_id.strip():
                raise ValueError("sessionId is required")
            items = call.arguments_dict.get("items")
            if not isinstance(items, list) or len(items) > 100:
                raise ValueError("items must be an array with at most 100 entries")
            normalized: list[dict[str, Any]] = []
            characters = 0
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("Each Todo item must be an object")
                title = item.get("title", "")
                notes = item.get("notes", "")
                status = item.get("status", "not_started")
                if not isinstance(title, str) or not 1 <= len(title.strip()) <= 500:
                    raise ValueError("Each Todo title must contain 1 to 500 characters")
                if not isinstance(notes, str) or len(notes.strip()) > 4000:
                    raise ValueError("Todo notes exceed the length limit")
                if status not in {"not_started", "in_progress", "completed"}:
                    raise ValueError("Unsupported Todo status")
                characters += len(title.strip()) + len(notes.strip())
                if characters > 100_000:
                    raise ValueError("Todo memory limit exceeded")
                normalized.append(
                    {"title": title.strip(), "status": status, "notes": notes.strip()}
                )
            key = f"{context.flow_id or ''}\0{context.session_id}"
            if key not in self._sessions and len(self._sessions) >= 100:
                raise ValueError("Todo session limit exceeded")
            self._sessions[key] = normalized
            return ToolResult.ok(
                call.id,
                {"items": deepcopy(normalized), "count": len(normalized), "transient": True},
            )
        except Exception as exc:
            return ToolResult.fail(call.id, redact(exc))

    def close_session(self, session_id: str) -> None:
        suffix = f"\0{session_id}"
        for key in [key for key in self._sessions if key.endswith(suffix)]:
            del self._sessions[key]

    async def aclose(self) -> None:
        self._sessions.clear()

    @staticmethod
    def register(manager: PluginManager) -> TodoPlugin:
        plugin = TodoPlugin()
        manager.register(
            "todo_write",
            plugin.write,
            definition=tool_definition(
                "todo_write",
                "Replace the transient in-memory Todo list for this session.",
                {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "status": {
                                    "type": "string",
                                    "enum": ["not_started", "in_progress", "completed"],
                                },
                                "notes": {"type": "string"},
                            },
                            "required": ["title"],
                        },
                    }
                },
                required=("items",),
            ),
        )
        manager.register_session_cleanup(plugin.close_session)
        manager.register_closeable(plugin)
        return plugin


@dataclass(frozen=True, slots=True)
class InteractionQuestion:
    id: str
    prompt: str
    options: tuple[str, ...] = ()
    multi_select: bool = False


@dataclass(frozen=True, slots=True)
class InteractionImage:
    media_type: str
    base64_data: str


@dataclass(frozen=True, slots=True)
class UserInteractionRequest:
    flow_id: str | None
    session_id: str
    run_id: str | None
    task_id: str | None
    questions: tuple[InteractionQuestion, ...]
    images: tuple[InteractionImage, ...]
    timeout_seconds: int


@dataclass(frozen=True, slots=True)
class UserInteractionResponse:
    answers: Mapping[str, tuple[str, ...]]
    cancelled: bool = False


class UserInteractionHandler(Protocol):
    def ask(
        self, request: UserInteractionRequest, cancellation_requested: Callable[[], bool]
    ) -> Awaitable[UserInteractionResponse]: ...


class AskUserPlugin:
    def __init__(self, handler: UserInteractionHandler) -> None:
        self.handler = handler

    async def ask(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        pending: asyncio.Future[UserInteractionResponse] | None = None
        monitor: asyncio.Task[bool] | None = None
        try:
            questions, images, timeout = _parse_interaction(call.arguments_dict)
            request = UserInteractionRequest(
                context.flow_id,
                context.session_id,
                context.run_id,
                context.task_id,
                questions,
                images,
                timeout,
            )
            cancelled = context.cancellation_requested or (lambda: False)
            pending = asyncio.ensure_future(self.handler.ask(request, cancelled))
            monitor = asyncio.create_task(_watch_cancellation(cancelled))
            done, _ = await asyncio.wait(
                {pending, monitor}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if pending not in done:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                if monitor in done and monitor.result():
                    return ToolResult.fail(call.id, "User interaction cancelled")
                return ToolResult.fail(call.id, "User interaction timed out")
            try:
                response = pending.result()
            except asyncio.CancelledError:
                return ToolResult.fail(call.id, "User interaction cancelled")
            answers = _validate_answers(response, questions)
            return ToolResult.ok(call.id, {"cancelled": response.cancelled, "answers": answers})
        except asyncio.CancelledError:
            if pending is not None:
                pending.cancel()
            raise
        except Exception as exc:
            return ToolResult.fail(call.id, redact(exc))
        finally:
            if monitor is not None:
                monitor.cancel()
            if pending is not None and not pending.done():
                pending.cancel()

    @staticmethod
    def register(manager: PluginManager, handler: UserInteractionHandler | None) -> None:
        if handler is None:
            return
        plugin = AskUserPlugin(handler)
        manager.register(
            "ask_user",
            plugin.ask,
            definition=tool_definition(
                "ask_user",
                "Ask structured questions through the injected user interaction handler.",
                {
                    "questions": {"type": "array", "items": {"type": "object"}},
                    "images": {"type": "array", "items": {"type": "object"}},
                    "timeout_seconds": {"type": "integer"},
                },
                required=("questions",),
            ),
        )


async def _watch_cancellation(cancelled: Callable[[], bool]) -> bool:
    wakeup = asyncio.Event()
    while not cancelled():
        try:
            await asyncio.wait_for(wakeup.wait(), 0.05)
        except TimeoutError:
            continue
    return True


def _parse_interaction(
    arguments: Mapping[str, Any],
) -> tuple[tuple[InteractionQuestion, ...], tuple[InteractionImage, ...], int]:
    raw_questions = arguments.get("questions")
    if not isinstance(raw_questions, list) or not 1 <= len(raw_questions) <= 10:
        raise ValueError("ask_user requires 1 to 10 questions")
    questions: list[InteractionQuestion] = []
    identifiers: set[str] = set()
    for item in raw_questions:
        if not isinstance(item, dict):
            raise ValueError("Invalid question")
        identifier = item.get("id")
        prompt = item.get("prompt")
        if (
            not isinstance(identifier, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identifier) is None
            or identifier in identifiers
            or not isinstance(prompt, str)
            or not 1 <= len(prompt.strip()) <= 4000
        ):
            raise ValueError("Invalid or duplicate question")
        identifiers.add(identifier)
        raw_options = item.get("options", [])
        if not isinstance(raw_options, list) or len(raw_options) > 20:
            raise ValueError("Too many question options")
        if any(not isinstance(value, str) or len(value) > 500 for value in raw_options):
            raise ValueError("Question option is too long")
        questions.append(
            InteractionQuestion(
                identifier, prompt.strip(), tuple(raw_options), item.get("multi_select") is True
            )
        )
    raw_images = arguments.get("images", [])
    if not isinstance(raw_images, list) or len(raw_images) > 4:
        raise ValueError("Too many interaction images")
    images: list[InteractionImage] = []
    image_characters = 0
    for item in raw_images:
        if not isinstance(item, dict):
            raise ValueError("Unsupported interaction image")
        media_type = item.get("media_type")
        data = item.get("base64_data")
        if (
            not isinstance(media_type, str)
            or re.fullmatch(r"image/(png|jpeg|webp)", media_type) is None
            or not isinstance(data, str)
            or not data.strip()
        ):
            raise ValueError("Unsupported interaction image")
        image_characters += len(data)
        if image_characters > 2_000_000:
            raise ValueError("Interaction images are too large")
        images.append(InteractionImage(media_type, data))
    timeout = arguments.get("timeout_seconds", 300)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 1800:
        raise ValueError("Invalid interaction timeout")
    return tuple(questions), tuple(images), timeout


def _validate_answers(
    response: UserInteractionResponse, questions: tuple[InteractionQuestion, ...]
) -> dict[str, list[str]]:
    valid_ids = {question.id for question in questions}
    answers: dict[str, list[str]] = {}
    characters = 0
    for identifier, values in response.answers.items():
        if identifier not in valid_ids or len(values) > 20:
            raise ValueError(
                "Interaction response contains an unknown question or too many answers"
            )
        normalized: list[str] = []
        for value in values:
            if not isinstance(value, str) or len(value) > 4000:
                raise ValueError("Interaction answer exceeds the length limit")
            characters += len(value)
            if characters > 64_000:
                raise ValueError("Interaction response is too large")
            normalized.append(value)
        answers[identifier] = normalized
    return answers


def _action_kind(arguments: Mapping[str, Any], fallback: str) -> str:
    value = arguments.get("action_kind")
    kind = value.strip() if isinstance(value, str) and value.strip() else fallback
    if kind not in _ACTION_KINDS:
        raise ValueError("action_kind must be agent_prompt, notice, or voice_broadcast")
    return kind


def _normalize_notice_payload(source: object, action_kind: str) -> dict[str, Any]:
    """Whitelist the notice fields (S-14); unknown keys are dropped instead of
    being persisted (the backend notice_payload is a free-form dict)."""
    if not isinstance(source, Mapping):
        raise ValueError(f"notice_payload object is required for {action_kind} schedules")
    raw_text = source.get("text")
    text = raw_text.strip() if isinstance(raw_text, str) else ""
    if not text:
        raise ValueError("notice_payload.text is required")
    notice: dict[str, Any] = {"text": text}
    for key, value in source.items():
        if key == "text" or value is None:
            continue
        if key in _NOTICE_STRING_FIELDS:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"notice_payload.{key} must be a non-empty string")
            normalized = value.strip()
            if key == "channel" and normalized not in NOTICE_CHANNELS:
                raise ValueError("notice_payload.channel must be auto, desktop_ws, voice, or inbox")
            if key == "intent" and normalized not in NOTICE_INTENTS:
                raise ValueError(
                    "notice_payload.intent must be info, reminder, task_result, ask, or report"
                )
            notice[key] = normalized
        elif key == "ttl_seconds":
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 1 <= value <= MAX_NOTICE_TTL_SECONDS
            ):
                raise ValueError(
                    f"notice_payload.ttl_seconds must be between 1 and {MAX_NOTICE_TTL_SECONDS}"
                )
            notice[key] = value
        elif key == "deliver_when_offline":
            if not isinstance(value, bool):
                raise ValueError("notice_payload.deliver_when_offline must be a boolean")
            notice[key] = value
    return notice


def _schedule_payload(arguments: Mapping[str, Any]) -> dict[str, Any]:
    return {key: deepcopy(arguments[key]) for key in _SCHEDULE_FIELDS if key in arguments}


def _merge_schedule_options(metadata: dict[str, Any], arguments: Mapping[str, Any]) -> None:
    """Move extension options from tool arguments into metadata (Phase 20.1, S-1).

    Aligned with Electron pickScheduleOptions and Java mergeOptions (a78c9c8
    review #3/#5): timeout_seconds accepts numbers and numeric strings and rounds
    like Electron Math.round; a present-but-wrong-typed value is a parameter error
    instead of silently deleting the saved option; explicit null/empty clears.
    """
    for key in _SCHEDULE_OPTION_KEYS:
        if key not in arguments:
            continue
        value = arguments[key]
        if key == "timeout_seconds":
            if value is None:
                metadata.pop(key, None)
                continue
            seconds: float | None = None
            if isinstance(value, bool):
                seconds = None
            elif isinstance(value, int | float):
                seconds = float(value)
            elif isinstance(value, str):
                try:
                    seconds = float(value.strip())
                except ValueError:
                    seconds = None
            if seconds is None or not math.isfinite(seconds):
                raise ValueError("timeout_seconds must be a number or numeric string")
            rounded = math.floor(seconds + 0.5)
            if rounded > 0:
                metadata[key] = rounded
            else:
                metadata.pop(key, None)
        elif key == "session_mode":
            if value is None:
                metadata.pop(key, None)
                continue
            if not isinstance(value, str):
                raise ValueError("session_mode must be a string")
            if value.strip():
                metadata[key] = value
            else:
                metadata.pop(key, None)
        else:
            if value is None:
                metadata.pop(key, None)
                continue
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise ValueError(f"{key} must be an array of strings")
            if value:
                metadata[key] = deepcopy(value)
            else:
                metadata.pop(key, None)


def _clean_schedule_params(payload: dict[str, Any]) -> None:
    """Null out scheduling params of other types (Phase 20.2, S-6).

    Backend validate_schedule_fields requires exactly one of delay_seconds/
    run_at/interval_seconds/cron_expr; Electron cleanScheduleParams sets the
    unrelated ones to null so an LLM over-supplying params does not 422.
    """
    schedule_type = payload.get("schedule_type")
    if schedule_type == "once":
        payload["interval_seconds"] = None
        payload["cron_expr"] = None
    elif schedule_type == "interval":
        payload["run_at"] = None
        payload["cron_expr"] = None
    elif schedule_type == "cron":
        payload["run_at"] = None
        payload["interval_seconds"] = None


def _validate_existing_session(arguments: Mapping[str, Any]) -> None:
    if (
        arguments.get("session_mode") == "existing"
        and not str(arguments.get("session_id") or "").strip()
    ):
        raise ValueError("session_id is required when session_mode is existing")


def _validate_schedule(arguments: Mapping[str, Any]) -> None:
    schedule_type = _required(arguments, "schedule_type")
    if schedule_type == "once":
        _required(arguments, "run_at")
    elif schedule_type == "interval":
        interval = arguments.get("interval_seconds")
        if isinstance(interval, bool) or not isinstance(interval, int) or interval < 60:
            raise ValueError("interval_seconds must be at least 60")
    elif schedule_type == "cron":
        if len(_required(arguments, "cron_expr").split()) != 5:
            raise ValueError("cron_expr must contain five fields")
    else:
        raise ValueError("schedule_type must be once, interval, or cron")


def _required(arguments: Mapping[str, Any], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value.strip()


def _flow_id(context: ToolExecutionContext) -> str:
    if context.flow_id is None or not context.flow_id.strip():
        raise ValueError("Schedule tools require a trusted flowId")
    return context.flow_id
