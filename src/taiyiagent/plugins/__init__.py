from collections.abc import Awaitable, Callable
from pathlib import Path

from ..transport.config import FlowMetadata
from ..transport.rest import RestClient
from .code_mode import CodeModePlugin
from .delivery import DELIVER_FILE_TOOL, DELIVER_PROMPT_HINT, FileDelivery
from .files import FilePlugin
from .interaction import RequestUserActionPlugin
from .manager import (
    PluginManager,
    ToolDefinition,
    ToolExecutionContext,
    ToolHandler,
)
from .media import ImageUnderstandingService, MediaUnderstandingPlugin
from .runtime import (
    AskUserPlugin,
    InteractionImage,
    InteractionQuestion,
    ScheduleRoute,
    ScheduleTools,
    SessionContextPlugin,
    TodoPlugin,
    UserInteractionHandler,
    UserInteractionRequest,
    UserInteractionResponse,
)
from .search import SearchPlugin
from .shell import ShellPlugin
from .workspace import WorkspaceAudit


def register_builtin_plugins(
    manager: PluginManager,
    sandbox_root: str | Path,
    allowed_shell_commands: list[str] | tuple[str, ...] = (),
    *,
    rest: RestClient | None = None,
    metadata_provider: Callable[[], Awaitable[FlowMetadata]] | None = None,
    user_interaction_handler: UserInteractionHandler | None = None,
    enable_media: bool = True,
    shell_command_timeout: float = 30.0,
    schedule_route: ScheduleRoute | None = None,
) -> None:
    workspace_audit = WorkspaceAudit(sandbox_root)
    ShellPlugin.register(
        manager,
        sandbox_root,
        allowed_shell_commands,
        timeout=shell_command_timeout,
        user_interaction_handler=user_interaction_handler,
        workspace_audit=workspace_audit,
    )
    FilePlugin.register(manager, sandbox_root, workspace_audit=workspace_audit)
    SearchPlugin.register(manager, sandbox_root)
    if rest is not None:
        if enable_media:
            MediaUnderstandingPlugin.register(manager, rest)
        ScheduleTools.register(manager, rest, schedule_route)
    if metadata_provider is not None:
        SessionContextPlugin.register(manager, metadata_provider)
    TodoPlugin.register(manager)
    AskUserPlugin.register(manager, user_interaction_handler)


__all__ = [
    "AskUserPlugin",
    "CodeModePlugin",
    "DELIVER_FILE_TOOL",
    "DELIVER_PROMPT_HINT",
    "FileDelivery",
    "FilePlugin",
    "ImageUnderstandingService",
    "InteractionImage",
    "InteractionQuestion",
    "MediaUnderstandingPlugin",
    "PluginManager",
    "RequestUserActionPlugin",
    "ScheduleRoute",
    "ScheduleTools",
    "SearchPlugin",
    "SessionContextPlugin",
    "ShellPlugin",
    "TodoPlugin",
    "UserInteractionHandler",
    "UserInteractionRequest",
    "UserInteractionResponse",
    "ToolDefinition",
    "ToolExecutionContext",
    "ToolHandler",
    "WorkspaceAudit",
    "register_builtin_plugins",
]
