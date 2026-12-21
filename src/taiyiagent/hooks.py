from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .models import StreamEvent, ToolCall, ToolResult


async def maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class StreamHook:
    async def on_chunk(self, session_id: str, chunk: str) -> None:
        pass

    async def on_event(self, session_id: str, event: StreamEvent) -> None:
        pass

    async def on_error(self, session_id: str, error: BaseException) -> None:
        pass

    async def on_close(self, session_id: str, reason: str | None) -> None:
        pass


class ToolExecutionHook:
    async def before(self, session_id: str, tool_call: ToolCall) -> ToolCall | None:
        return tool_call

    async def after(self, session_id: str, tool_call: ToolCall, result: ToolResult) -> ToolResult:
        return result

    async def takeover(self, session_id: str, tool_call: ToolCall) -> ToolResult | None:
        return None


class PermissionDecision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


@dataclass(frozen=True, slots=True)
class PermissionResult:
    decision: PermissionDecision
    reason: str | None = None


class PermissionHook:
    async def on_permission(self, session_id: str, tool_call: ToolCall) -> PermissionDecision:
        return PermissionPolicy.READONLY.decide(tool_call)

    async def evaluate(self, session_id: str, tool_call: ToolCall) -> PermissionResult:
        decision = await maybe_await(self.on_permission(session_id, tool_call))
        return PermissionResult(decision)


class SessionHook:
    async def on_start(self, session_id: str) -> None:
        pass

    async def on_finish(self, session_id: str) -> None:
        pass

    async def on_interrupt(self, session_id: str, reason: str) -> None:
        pass

    async def on_close(self, session_id: str) -> None:
        pass


class PermissionPolicy(StrEnum):
    AUTO = "auto"
    CONFIRM = "confirm"
    READONLY = "readonly"

    def decide(self, tool_call: ToolCall) -> PermissionDecision:
        if self is PermissionPolicy.AUTO:
            return PermissionDecision.ALLOW
        if self is PermissionPolicy.READONLY:
            # Fail-closed whitelist (cross-SDK proposal H1, decision D1-A): tools outside
            # READONLY_TOOLS (MCP, custom registrations, run_subtask) are denied.
            return (
                PermissionDecision.ALLOW
                if self.is_read_only(tool_call.name)
                else PermissionDecision.DENY
            )
        return (
            PermissionDecision.ASK if self.is_mutating(tool_call.name) else PermissionDecision.ALLOW
        )

    @classmethod
    def from_key(cls, key: str | None) -> PermissionPolicy | None:
        if key is None:
            return None
        try:
            return cls(key.strip().lower())
        except ValueError:
            return None

    @staticmethod
    def is_mutating(tool_name: str) -> bool:
        for prefix, readonly in _READONLY_PREFIXES.items():
            if tool_name.startswith(prefix):
                return tool_name.removeprefix(prefix) not in readonly
        return tool_name in MUTATING_TOOLS

    @staticmethod
    def is_read_only(tool_name: str) -> bool:
        """Whitelist classification for the READONLY policy (fail-closed).

        Browser/computer tools reuse the existing prefix + read-only suffix whitelist;
        built-in tools must appear in READONLY_TOOLS. Unknown names (MCP ``c_*`` tools,
        custom registrations) are not read-only. ``is_mutating`` keeps its blacklist
        semantics for CONFIRM and ask/plan request-mode filtering.
        """
        for prefix, readonly in _READONLY_PREFIXES.items():
            if tool_name.startswith(prefix):
                return tool_name.removeprefix(prefix) in readonly
        return tool_name in READONLY_TOOLS


_READONLY_PREFIXES = {
    "taiyiflow-in-chrome__": {"tabs_context", "read_text", "read_console"},
    "taiyiflow-computer__": {"displays_context", "windows_context", "screenshot"},
}

MUTATING_TOOLS = {
    "run_code",
    "shell",
    "bash",
    "execute_command",
    "shell_exec",
    "process_stop",
    "process_cleanup",
    "task_stop",
    "task_delete",
    "task_cleanup",
    "todo_write",
    "schedule_create",
    "schedule_update",
    "schedule_delete",
    "schedule_toggle",
    "skill_create",
    "skill_upload",
    "skill_delete",
    "file_edit",
    "document_unstructured",
    "write_file",
    "run_subtask",
    "request_user_action",
}

# Read-only whitelist for the READONLY policy (cross-SDK proposal H1, decision D1-A).
# Collected from the tools actually registered by the SDK plugins; desktop-only names
# (terminal_capture/terminal_read/get_sso_token) are intentionally not included.
READONLY_TOOLS = frozenset(
    {
        "deliver_file",
        "read_file",
        "glob_files",
        "search_files",
        "list_files",
        "search",
        "grep",
        "task_list",
        "task_output",
        "process_list",
        "process_output",
        "ask_user",
        "skill_list",
        "skill_fetch",
        "image_understanding",
        "audio_understanding",
        "video_understanding",
        "schedule_list",
        "schedule_runs",
        "session_context",
    }
)

StreamCallback = Callable[[str, StreamEvent], Awaitable[None] | None]
