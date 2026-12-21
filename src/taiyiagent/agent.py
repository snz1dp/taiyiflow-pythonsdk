from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

import httpx

from .browser import BrowserRuntime, BrowserSettings, register_browser_tools
from .defaults import RequestDefaults
from .environment import apply_environment_hint
from .errors import (
    ApiError,
    ConfigurationError,
    ProtocolError,
    SessionConflictError,
    ToolExecutionError,
    redact,
)
from .hooks import PermissionHook, PermissionPolicy, SessionHook, StreamHook, ToolExecutionHook
from .instructions import load_client_instructions, merge_client_instructions
from .models import (
    ChatRequest,
    EventType,
    RecoveryPolicy,
    SessionState,
    StreamEvent,
    StreamProtocol,
    ToolCall,
)
from .plugins import (
    CodeModePlugin,
    FileDelivery,
    MediaUnderstandingPlugin,
    PluginManager,
    RequestUserActionPlugin,
    ScheduleRoute,
    ToolDefinition,
    ToolExecutionContext,
    ToolHandler,
    UserInteractionHandler,
    register_builtin_plugins,
)
from .security import PermissionGate, PermissionSettings
from .session import AgentSession, SessionManager, SessionStream
from .skills import (
    SkillManager,
    SkillQuery,
    SkillSelection,
    SkillSupplier,
    SkillTools,
    validate_skill_package_payloads,
)
from .tools import (
    CodeModeToolClient,
    FileReportOutbox,
    InMemoryReportOutbox,
    OutboxStatus,
    OutboxType,
    ReportStatus,
    ToolDispatcher,
    ToolResultReporter,
    reconcile_outbox_dead_letters,
)
from .tools.code_mode import (
    RUN_CODE_TOOL_NAME,
    append_code_mode_instructions,
    build_code_mode_instructions,
    code_mode_available_tools,
    filter_code_mode_direct_tools,
    resolve_code_mode_enabled,
    run_code_tool_definition,
    string_list,
)
from .transport import (
    ExecutionController,
    ExternalToolResultClient,
    RestClient,
    SseStreamClient,
    StreamConnectionError,
    StreamProtocolResolver,
    SuspendedToolCallClient,
    WebSocketStreamClient,
    resolve_service_base_url,
)
from .transport.capabilities import (
    AgentAppClient,
    AgentPluginClient,
    ClientDirectoryClient,
    CollaborationTaskClient,
    ConfigClient,
    FileClient,
    FlowMetadataClient,
    IntentionClient,
    McpServerClient,
    MemoryClient,
    ModelsClient,
    NotificationClient,
    PlatformProbeClient,
    QuotaCreditClient,
    ScheduleClient,
    SessionClient,
    SessionGroupClient,
    SkillClient,
    ToolCallRecordClient,
)
from .transport.config import FlowMetadata, ServiceConfig
from .watchdog import StreamIdleWatchdog

if TYPE_CHECKING:
    from .otel import OtelIntegration
    from .worker.platform_mcp import PlatformMcpConnector

log = logging.getLogger(__name__)

SERVICE_CONFIG_NEGATIVE_CACHE_SECONDS = 30.0


class TaiyiAgent:
    def __init__(
        self,
        *,
        base_url: str,
        flow_id: str | None = None,
        api_key: str | None = None,
        access_token: Callable[[], str] | None = None,
        external_credential: Callable[[], str] | None = None,
        external_base_url: str | None = None,
        service_base_url: str | None = None,
        credential_headers: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        connect_timeout: float = 10.0,
        event_queue_size: int = 256,
        max_sessions: int = 100,
        max_session_concurrency: int | None = None,
        stream_protocol: StreamProtocol | str = StreamProtocol.AUTO,
        recovery_policy: RecoveryPolicy | str = RecoveryPolicy.MANUAL,
        recovery_max_attempts: int = 2,
        recovery_min_backoff: float = 0.5,
        recovery_max_backoff: float = 5.0,
        auto_restart_on_execution_loss: bool = True,
        resume_establish_timeout: float = 60.0,
        stream_idle_timeout: float = 1200.0,
        tool_execution_timeout: float | None = None,
        state_dir: str | Path | None = None,
        outbox: InMemoryReportOutbox | None = None,
        permission_policy: PermissionPolicy | str = PermissionPolicy.CONFIRM,
        permission_hook: PermissionHook | None = None,
        permission_settings: PermissionSettings | None = None,
        permission_timeout: float = 300.0,
        workspace: str | Path | None = None,
        allowed_shell_commands: list[str] | tuple[str, ...] = (),
        shell_command_timeout: float = 30.0,
        enable_builtin_tools: bool = True,
        enable_media_tools: bool | None = None,
        user_interaction_handler: UserInteractionHandler | None = None,
        enable_request_user_action: bool = False,
        code_mode_enabled: bool = False,
        skill_supplier: SkillSupplier | None = None,
        default_skill_names: list[str] | tuple[str, ...] = (),
        skill_manager: SkillManager | None = None,
        browser_settings: BrowserSettings | None = None,
        client_id: str | None = None,
        device_id: str | None = None,
        identity_path: str | Path | None = None,
        client_type: Literal["web", "device", "cli", "desktop"] = "device",
        client_kind: str = "",
        request_defaults: RequestDefaults | None = None,
        flow_adapter: Callable[[ChatRequest], ChatRequest | None] | None = None,
        principal_id_supplier: Callable[[], str | None] | None = None,
        instruction_directories: Sequence[str | Path] = (),
        instruction_files: Sequence[str | Path] = (),
        http_client: httpx.AsyncClient | None = None,
        on_unauthorized: Callable[[], Awaitable[None]] | None = None,
        stream_hooks: list[StreamHook] | None = None,
        tool_hooks: list[ToolExecutionHook] | None = None,
        permission_hooks: list[PermissionHook] | None = None,
        session_hooks: list[SessionHook] | None = None,
    ) -> None:
        if flow_id is not None and not flow_id.strip():
            raise ConfigurationError("flow_id must not be blank")
        if client_type not in {"web", "device", "cli", "desktop"}:
            raise ConfigurationError("Unsupported client_type")
        if max_sessions <= 0:
            raise ConfigurationError("max_sessions must be positive")
        if max_session_concurrency is not None and max_session_concurrency < 0:
            raise ConfigurationError("max_session_concurrency must be >= 0")
        if recovery_max_attempts <= 0:
            raise ConfigurationError("recovery_max_attempts must be positive")
        if recovery_min_backoff < 0 or recovery_max_backoff < recovery_min_backoff:
            raise ConfigurationError("Recovery backoff bounds are invalid")
        if stream_idle_timeout < 0:
            raise ConfigurationError("stream_idle_timeout must be non-negative (0 disables)")
        if resume_establish_timeout < 0:
            raise ConfigurationError("resume_establish_timeout must be non-negative (0 disables)")
        if tool_execution_timeout is not None and tool_execution_timeout <= 0:
            raise ConfigurationError("tool_execution_timeout must be positive")
        if shell_command_timeout <= 0:
            raise ConfigurationError("shell_command_timeout must be positive")
        if state_dir is not None and outbox is not None:
            raise ConfigurationError("state_dir and outbox are mutually exclusive")
        self.base_url = base_url.rstrip("/")
        # Service-channel base URL (gateway ``jwt: /taiyi/backend/api`` route,
        # Phase 17.7 / Java c396989): explicit configuration wins; otherwise a
        # trailing /taiyi/composer segment is replaced with /taiyi/backend and
        # non-gateway base URLs are reused unchanged.
        self.service_base_url = resolve_service_base_url(self.base_url, service_base_url)
        self.flow_id = flow_id.strip() if flow_id is not None else None
        self.workspace = Path(workspace or Path.cwd()).expanduser().absolute()
        self.connect_timeout = connect_timeout
        self.event_queue_size = event_queue_size
        self.recovery_policy = _enum_value(RecoveryPolicy, recovery_policy)
        self.recovery_max_attempts = recovery_max_attempts
        self.recovery_min_backoff = recovery_min_backoff
        self.recovery_max_backoff = recovery_max_backoff
        self.auto_restart_on_execution_loss = auto_restart_on_execution_loss
        self.resume_establish_timeout = resume_establish_timeout
        self.stream_idle_timeout = stream_idle_timeout
        self.tool_execution_timeout = tool_execution_timeout
        self.permission_policy = _enum_value(PermissionPolicy, permission_policy)
        # Code mode (代码编排): off by default; a session may override it per
        # AgentSession.code_mode_override. Execution tools then move behind run_code.
        self.code_mode_enabled = code_mode_enabled
        self.permission_gate = PermissionGate(
            permission_settings
            if permission_settings is not None
            else PermissionSettings(policy=self.permission_policy)
        )
        self.client_id = client_id or _load_or_create_client_id(identity_path)
        self.device_id = device_id or self.client_id
        self.client_type = client_type
        if client_kind not in {"", "assistant", "agentbot", "text"}:
            raise ConfigurationError("Unsupported client_kind")
        self.client_kind = client_kind
        self.max_session_concurrency = max_session_concurrency
        self.request_defaults = request_defaults or RequestDefaults()
        # Read at request assembly time so a worker picks up the principal the
        # platform confirms on connection.ready without a startup snapshot.
        self.principal_id_supplier = principal_id_supplier
        # Java FlowAdapter.customize parity (Phase 19.4): a synchronous in-place
        # customizer applied to every new-start request (chat / retry / repeat /
        # safe restart) after request_defaults and before identity/execution-mode
        # assignment. Returning a ChatRequest replaces the request; returning
        # None keeps the (possibly mutated) original. attach/resume never invoke it.
        self.flow_adapter = flow_adapter
        self.instruction_directories = tuple(Path(item) for item in instruction_directories)
        self.instruction_files = tuple(Path(item) for item in instruction_files)
        self._session_owners: dict[str, str] = {}
        self._credential_headers = dict(credential_headers or {})
        self._access_token = access_token or (lambda: api_key or "")
        self._stream_hooks = list(stream_hooks or [])
        self._tool_hooks = list(tool_hooks or [])
        self._permission_hooks = list(permission_hooks or [])
        self._session_hooks = list(session_hooks or [])
        self._closed = False
        self.rest = RestClient(
            self.base_url,
            api_key,
            access_token=access_token,
            timeout=timeout,
            credential_headers=credential_headers,
            client=http_client,
            on_unauthorized=on_unauthorized,
        )
        self.execution = ExecutionController(self.rest, self.client_id, self.device_id)
        self.suspended_tools = SuspendedToolCallClient(self.rest)
        # External backfill channel (Phase 17.6, Q16=A): dedicated credential
        # supplier — the gateway JWT for the backend JWT route (BUILD.yaml
        # ``jwt: /taiyi/backend/api``) or a service-account Bearer. Production
        # external backfill goes through that route, which the composer SSO
        # access token cannot pass; configure ``external_credential`` when the
        # agent's own credential is an SSO token. Defaults to the agent's
        # credential supplier. The result token is passed per call and never
        # held by the client.
        # Route base precedence (Phase 17.7): explicit ``external_base_url``
        # wins; otherwise the service-channel address ``service_base_url``
        # (explicit or derived: trailing /taiyi/composer -> /taiyi/backend,
        # non-gateway base URLs reused). The composer SSO route cannot pass a
        # gateway JWT, so external backfill defaults to the service channel.
        self.external_tool_results = ExternalToolResultClient(
            external_base_url or self.service_base_url,
            external_credential if external_credential is not None else self._access_token,
            timeout=timeout,
        )
        self.session_api = SessionClient(self.rest)
        self.session_groups = SessionGroupClient(self.rest)
        self.models = ModelsClient(self.rest)
        self.skills = SkillClient(self.rest)
        self.memories = MemoryClient(self.rest)
        self.config = ConfigClient(self.rest)
        self.flow_metadata_api = FlowMetadataClient(self.rest)
        self.files = FileClient(self.rest)
        self._service_config: ServiceConfig | None = None
        self._service_config_lock = asyncio.Lock()
        self._service_config_failure: tuple[float, Exception] | None = None
        self._concurrency_check_lock = asyncio.Lock()
        self._flow_metadata: dict[str, FlowMetadata] = {}
        self._flow_metadata_locks: dict[str, asyncio.Lock] = {}
        self._flow_metadata_guard = asyncio.Lock()
        self.schedules = ScheduleClient(self.rest)
        self.collaboration_tasks = CollaborationTaskClient(self.rest)
        self.mcp_servers = McpServerClient(self.rest)
        self.intentions = IntentionClient(self.rest)
        self.client_directory = ClientDirectoryClient(self.rest)
        self.quota_credits = QuotaCreditClient(self.rest)
        self.probes = PlatformProbeClient(self.rest)
        self.agent_apps = AgentAppClient(self.rest)
        self.agent_plugins = AgentPluginClient(self.rest)
        self.protocol = StreamProtocolResolver(
            self.rest, _enum_value(StreamProtocol, stream_protocol)
        )
        self.sessions = SessionManager(self, max_sessions)
        self.plugins = PluginManager()
        self._code_mode = CodeModeToolClient(self.rest)
        self.skill_supplier = skill_supplier
        self.default_skill_names = tuple(default_skill_names)
        # Worker-only ledger for task output files (plugins.delivery); None for
        # embedded agents, which never report task results.
        self.file_delivery: FileDelivery | None = None
        # Text appended to every request's client_instructions; the server places
        # it in the system prompt.
        self.extra_client_instructions: str | None = None
        self.client_tool_groups: dict[str, list[dict[str, Any]]] = {}
        self.platform_mcp: PlatformMcpConnector | None = None
        media_tools_enabled = (
            enable_builtin_tools if enable_media_tools is None else enable_media_tools
        )
        if enable_builtin_tools:
            register_builtin_plugins(
                self.plugins,
                self.workspace,
                allowed_shell_commands,
                rest=self.rest,
                metadata_provider=self.get_flow_metadata,
                user_interaction_handler=user_interaction_handler,
                enable_media=media_tools_enabled,
                shell_command_timeout=shell_command_timeout,
                # Phase 20.1 (S-4, route source A): the agent's own identity is
                # the trusted schedule dispatch route; without it the platform
                # would default-route created tasks to the user's desktop.
                schedule_route=ScheduleRoute(self.client_type, self.client_id, self.device_id),
            )
        elif media_tools_enabled:
            MediaUnderstandingPlugin.register(self.plugins, self.rest)
        if enable_request_user_action:
            RequestUserActionPlugin.register(self.plugins, self.support_suspend)
        CodeModePlugin.register(
            self.plugins,
            client=self._code_mode,
            client_tool_groups=lambda: self.client_tool_groups,
        )
        self.browser_runtime: BrowserRuntime | None = register_browser_tools(
            self.plugins, self.rest, browser_settings or BrowserSettings.disabled()
        )
        if skill_supplier is not None and skill_manager is not None:
            SkillTools(skill_supplier, skill_manager, self.default_skill_names).register(
                self.plugins
            )
        self.tools = ToolDispatcher(
            self.plugins,
            permission_policy=self.permission_policy,
            permission_hook=permission_hook or self.permission_gate,
            permission_timeout=permission_timeout,
        )
        self.outbox = outbox or (
            FileReportOutbox(state_dir) if state_dir is not None else InMemoryReportOutbox()
        )
        self.tool_reporter = ToolResultReporter(self.rest, outbox=self.outbox)
        self._resume_drains: set[asyncio.Task[None]] = set()
        # Optional OpenTelemetry wiring (taiyiagent.otel.setup); core never imports otel.
        self._otel: OtelIntegration | None = None
        self._otel_ws_integration: OtelIntegration | None = None

    def session(self, session_id: str | None = None, **hooks: Any) -> AgentSession:
        if self._closed:
            raise ConfigurationError("Agent has been closed")
        return self.sessions.create(session_id, **hooks)

    def register_tool(
        self,
        name: str,
        handler: ToolHandler,
        *,
        definition: ToolDefinition | None = None,
        max_execution_time: float | None = None,
    ) -> TaiyiAgent:
        self.plugins.register(
            name, handler, definition=definition, max_execution_time=max_execution_time
        )
        return self

    @property
    def tool_call_records(self) -> ToolCallRecordClient:
        return ToolCallRecordClient(self.rest)

    @property
    def notifications(self) -> NotificationClient:
        return NotificationClient(self.rest)

    async def reconcile_dead_letters(self) -> int:
        """Resolve dead-letter outbox entries against platform tool call records.

        The run/call-keyed fallback covers records whose message_id was rebound
        by the backend after a cancelled loop (dangling-anchor settlement).
        """
        return await reconcile_outbox_dead_letters(
            self.outbox, self.tool_call_records, self.suspended_tools
        )

    async def flush_resume_reports(self) -> None:
        """Resume persisted checkpoint submissions for this flow without executing any tools."""
        flow_id = await self.resolve_flow_id()
        entries = self.outbox.list_all()
        if any(
            entry.type is OutboxType.CHECKPOINT_TOOL_RESULTS
            and entry.flow_id == flow_id
            and entry.status is OutboxStatus.DEAD_LETTER
            for entry in entries
        ):
            await self.reconcile_dead_letters()
        for entry in entries:
            if entry.type is not OutboxType.CHECKPOINT_TOOL_RESULTS or entry.flow_id != flow_id:
                continue
            if entry.status is OutboxStatus.DEAD_LETTER or not entry.is_due:
                continue
            if not entry.session_id or self.sessions.get(entry.session_id) is not None:
                continue
            session = self.session(entry.session_id)
            try:
                stream = await session.recover_report(entry)
            except Exception:
                self.sessions.remove(session)
                log.warning(
                    "Unable to resume stored report %s for session %s",
                    entry.id,
                    entry.session_id,
                    exc_info=True,
                )
                continue
            if stream is None:
                self.sessions.remove(session)
                continue
            drain = asyncio.create_task(
                _drain_stored_report(stream), name=f"taiyiagent:stored-report:{entry.session_id}"
            )
            self._resume_drains.add(drain)
            drain.add_done_callback(self._resume_drains.discard)

    def on_stream(self, hook: StreamHook) -> TaiyiAgent:
        self._stream_hooks.append(hook)
        return self

    def on_tool(self, hook: ToolExecutionHook) -> TaiyiAgent:
        self._tool_hooks.append(hook)
        return self

    def on_permission(self, hook: PermissionHook) -> TaiyiAgent:
        self._permission_hooks.append(hook)
        return self

    def on_session(self, hook: SessionHook) -> TaiyiAgent:
        self._session_hooks.append(hook)
        return self

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.sessions.interrupt_all()
        drains = list(self._resume_drains)
        for drain in drains:
            drain.cancel()
        if drains:
            await asyncio.gather(*drains, return_exceptions=True)
        await self.plugins.aclose()
        await self.external_tool_results.aclose()
        await self.rest.aclose()
        otel = self._otel
        if otel is not None:
            otel.aclose()

    async def __aenter__(self) -> TaiyiAgent:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def apply_principal_default(self, request: ChatRequest) -> None:
        """Fill an unset principal_id from the lazy supplier; explicit values win."""
        if request.principal_id is not None or self.principal_id_supplier is None:
            return
        principal_id = self.principal_id_supplier()
        if principal_id is not None and principal_id.strip():
            request.principal_id = principal_id

    async def resolve_flow_id(self) -> str:
        if self.flow_id is not None:
            return self.flow_id
        config = await self.get_service_config()
        if self.flow_id is None:
            self.flow_id = config.default_flow_id()
        return self.flow_id

    async def get_service_config(self, *, refresh: bool = False) -> ServiceConfig:
        if self._service_config is not None and not refresh:
            return self._service_config
        async with self._service_config_lock:
            if self._service_config is not None and not refresh:
                return self._service_config
            now = asyncio.get_running_loop().time()
            if not refresh and self._service_config_failure is not None:
                failed_at, failure = self._service_config_failure
                if now - failed_at < SERVICE_CONFIG_NEGATIVE_CACHE_SECONDS:
                    raise failure
            try:
                config = await self.config.get_service_config()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._service_config_failure = (now, exc)
                log.warning("Unable to load /api/v1/config: %s", redact(exc))
                raise
            self._service_config = config
            self._service_config_failure = None
            return config

    async def support_suspend(self) -> bool:
        """Whether the platform can resume a suspended run; unresolved config reads as false."""
        try:
            return (await self.get_service_config()).support_suspend()
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    def _check_execution_concurrency(self, starting: AgentSession) -> bool:
        """Sync guard at chat() entry; True means the limit still needs an async re-check."""
        limit = self.max_session_concurrency
        if limit is None:
            limit = (
                self._service_config.client_max_session_concurrency()
                if self._service_config is not None
                else -1
            )
        executing = self.sessions.executing_count(excluding=starting)
        if executing > 0:
            log.warning(
                "Workspace %s is concurrently used by %d other executing session(s); "
                "parallel execution may overwrite files",
                self.workspace,
                executing,
            )
        if limit >= 0 and executing >= limit:
            raise SessionConflictError(f"Maximum concurrent executing sessions reached: {limit}")
        return self.max_session_concurrency is None and self._service_config is None

    async def _recheck_execution_concurrency(self, starting: AgentSession) -> None:
        # chat() cannot block on /config; cold-start chats re-check here once the
        # limit resolves. A solitary chat admits without fetching; the quota is
        # enforced from the second concurrent session onward (cold-start deviation).
        async with self._concurrency_check_lock:
            limit = self.max_session_concurrency
            if limit is None:
                others = self.sessions.executing_count(excluding=starting, admitted_only=True)
                if others == 0 and self._service_config is None:
                    starting._concurrency_pending = False
                    return
                try:
                    limit = (await self.get_service_config()).client_max_session_concurrency()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    limit = -1
            starting._concurrency_pending = False
            if (
                limit >= 0
                and self.sessions.executing_count(excluding=starting, admitted_only=True) >= limit
            ):
                raise SessionConflictError(
                    f"Maximum concurrent executing sessions reached: {limit}"
                )

    async def get_flow_metadata(
        self, flow_id_or_name: str | None = None, *, refresh: bool = False
    ) -> FlowMetadata:
        flow_id = flow_id_or_name or await self.resolve_flow_id()
        cached = self._flow_metadata.get(flow_id)
        if cached is not None and not refresh:
            return cached
        async with self._flow_metadata_guard:
            lock = self._flow_metadata_locks.setdefault(flow_id, asyncio.Lock())
        async with lock:
            cached = self._flow_metadata.get(flow_id)
            if cached is not None and not refresh:
                return cached
            metadata = await self.flow_metadata_api.get(flow_id)
            self._flow_metadata[flow_id] = metadata
            return metadata

    def bind_session_owner(self, flow_id: str, session_id: str, owner: str) -> None:
        """Make a session share the workspace of every session bound to ``owner``.

        Unbound sessions keep one directory per session.
        """
        if session_id and owner.strip():
            self._session_owners[f"{flow_id}\0{session_id}"] = owner.strip()

    def workspace_for(self, flow_id: str, session_id: str) -> Path:
        owner = self._session_owners.get(f"{flow_id}\0{session_id}")
        identity = f"{flow_id}\0{owner or session_id}".encode()
        digest = bytearray(hashlib.md5(identity, usedforsecurity=False).digest())
        directory = str(uuid.UUID(bytes=bytes(digest), version=3))
        root = self.workspace.resolve()
        workspace = (root / directory).resolve()
        if workspace == root or root not in workspace.parents:
            raise ConfigurationError("Session workspace escapes the configured root")
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    async def _prepare_tool_supply(self, session: AgentSession, request: ChatRequest) -> None:
        flow_id = await self.resolve_flow_id()
        if request.execution_mode in {"attach", "resume"}:
            request.available_tools = deepcopy(session.run_context.available_tools)
            request.client_mcp_servers = deepcopy(session.run_context.client_mcp_servers)
            request.client_skill_packages = deepcopy(session.run_context.client_skill_packages)
            request.requested_skill_names = list(session.run_context.requested_skill_names)
            session.run_context.last_request = request.model_copy(deep=True)
            return
        if request.agent_auto_loop_enabled is True and request.agent_auto_loop_max_rounds is None:
            # Server rounds only fill an unset value; /config failure must not block chat.
            config: ServiceConfig | None
            try:
                config = await self.get_service_config()
            except asyncio.CancelledError:
                raise
            except Exception:
                config = None
            if config is not None:
                request.agent_auto_loop_max_rounds = config.agent_auto_loop_max_rounds()
        metadata = await self.get_flow_metadata(flow_id) if self.plugins.definitions else None
        allowed_tools = _request_tool_names(request)
        if request.available_tools is None:
            supply: list[Any] = self.plugins.automatic_tools(
                metadata, request.request_type, allowed_tools, self.permission_policy
            )
        else:
            supply = self.plugins.explicit_tools(
                request.available_tools,
                metadata,
                request.request_type,
                allowed_tools,
                self.permission_policy,
            )
        code_mode = request.request_type == "agent" and resolve_code_mode_enabled(
            self.code_mode_enabled, session.code_mode_override
        )
        if not code_mode:
            supply = [item for item in supply if _item_name(item) != RUN_CODE_TOOL_NAME]
        elif not any(_item_name(item) == RUN_CODE_TOOL_NAME for item in supply):
            supply = [*supply, run_code_tool_definition()]
        session.run_context.available_tools = deepcopy(supply)
        request.available_tools = deepcopy(supply)
        # Client tools bind to the model only through client_mcp_servers;
        # available_tools alone is a server-side MCP tool-ID selector and the
        # backend silently drops definition objects there (Java ToolCatalog
        # parity: {local: [definitions]} + c_local_{name} client-form names).
        if request.client_mcp_servers is None and (supply or self.client_tool_groups):
            local_names = self.plugins.tool_names
            definitions = [
                deepcopy(item)
                for item in supply
                if isinstance(item, Mapping)
                and isinstance(item.get("name"), str)
                and item["name"] in local_names
            ]
            servers: dict[str, Any] = {
                name: deepcopy(group) for name, group in self.client_tool_groups.items() if group
            }
            if definitions:
                servers["local"] = definitions
                defined = {str(item["name"]) for item in definitions}
                passthrough = [
                    deepcopy(item)
                    for item in supply
                    if not (
                        isinstance(item, Mapping)
                        and isinstance(item.get("name"), str)
                        and item["name"] in defined
                    )
                ]
                request.available_tools = [
                    item["name"]
                    if str(item["name"]).startswith("c_")
                    else f"c_local_{item['name']}"
                    for item in definitions
                ] + passthrough
            if servers:
                request.client_mcp_servers = servers
        # Snapshot the finalized binding after the start-path preparation so
        # attach/resume/retry/repeat replay it verbatim (Java RunContext.begin
        # parity). The backend resume path restores client_mcp_servers from the
        # persisted origin_message and ignores the recovery first frame; the
        # snapshot keeps the SDK wire contract complete regardless.
        if code_mode:
            await self._apply_code_mode(session, request, flow_id)
        session.run_context.client_mcp_servers = deepcopy(request.client_mcp_servers)
        if self.skill_supplier is not None and request.client_skill_packages is None:
            query = SkillQuery(
                flow_id=flow_id,
                session_id=session.session_id,
                request_mode=request.request_type,
                principal=f"{flow_id}\0{session.session_id}",
                available_tools=_request_tool_names(request),
            )
            selection = SkillSelection(
                requested_names=tuple(request.requested_skill_names or ()),
                default_names=self.default_skill_names,
            )
            snapshot = await self.skill_supplier.supply(query, selection)
            request.client_skill_packages = snapshot.as_wire()
            request.requested_skill_names = list(snapshot.requested_skill_names)
            session.run_context.skill_diagnostics = list(snapshot.diagnostics)
        if request.client_instructions is None and (
            self.instruction_directories or self.instruction_files
        ):
            request.client_instructions = load_client_instructions(
                self.instruction_directories, files=self.instruction_files
            )
        if self.extra_client_instructions:
            request.client_instructions = merge_client_instructions(
                request.client_instructions, self.extra_client_instructions
            )
        if request.client_skill_packages is not None:
            if not isinstance(request.client_skill_packages, list):
                raise ValueError("client_skill_packages must be an array")
            validate_skill_package_payloads(request.client_skill_packages)
        packages = (
            request.client_skill_packages if isinstance(request.client_skill_packages, list) else []
        )
        session.run_context.client_skill_packages = deepcopy(packages)
        session.run_context.requested_skill_names = list(request.requested_skill_names or [])
        await apply_environment_hint(
            request, self.workspace_for(flow_id, session.session_id), self.client_kind
        )
        session.run_context.last_request = request.model_copy(deep=True)

    async def _apply_code_mode(
        self, session: AgentSession, request: ChatRequest, flow_id: str
    ) -> None:
        servers: dict[str, Any] = dict(request.client_mcp_servers or {})
        local = [
            item for item in servers.get("local", []) if _item_name(item) != RUN_CODE_TOOL_NAME
        ]
        servers["local"] = [*local, run_code_tool_definition()]
        script_names = set(code_mode_available_tools(servers))
        others = [
            item
            for item in request.available_tools or []
            if _item_name(item) is None
            or (
                _item_name(item) not in script_names
                and f"c_local_{_item_name(item)}" not in script_names
            )
        ]
        request.available_tools = [*script_names, *others]
        request.client_mcp_servers = filter_code_mode_direct_tools(servers)
        server_tools: list[dict[str, Any]] = []
        try:
            server_tools = await self._code_mode.list_tools(
                flow_id=flow_id,
                session_id=session.session_id,
                client_type=self.client_type,
                client_tools=sorted(script_names),
                knowledge_scopes=string_list(request.knowledge_scopes),
                knowledge_docs=string_list(request.knowledge_docs),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - discovery is best effort
            log.warning("Unable to discover code mode server tools: %s", redact(exc))
        request.client_instructions = append_code_mode_instructions(
            request.client_instructions,
            build_code_mode_instructions(
                server_tools,
                servers,
                subtask=request.parent_id is not None,
            ),
        )

    def _new_stream_watchdog(self) -> StreamIdleWatchdog:
        derived = StreamIdleWatchdog.derive_tool_timeout(self.plugins.max_tool_execution_time())
        explicit = self.tool_execution_timeout
        tool_timeout = explicit if explicit is not None and explicit > derived else derived
        return StreamIdleWatchdog(self.stream_idle_timeout, tool_timeout)

    async def _open_stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        session = self.sessions.get(request.session_id) if request.session_id else None
        flow_id = await self.resolve_flow_id()
        if session is not None:
            await self._prepare_tool_supply(session, request)
        protocol = await self.protocol.resolve()

        async def websocket_events() -> AsyncIterator[StreamEvent]:
            client = WebSocketStreamClient(
                self.base_url,
                self._access_token,
                flow_id,
                credential_headers=self._credential_headers,
                connect_timeout=self.connect_timeout,
            )
            client._otel = self._otel_ws_integration
            async for event in client.stream(request):
                yield event

        async def sse_events() -> AsyncIterator[StreamEvent]:
            client = SseStreamClient(self.rest, flow_id)
            async for event in client.stream(
                request,
                on_session_id=lambda value: self._resolve_session_identity(session, value),
            ):
                yield event

        if protocol == StreamProtocol.SSE:
            return sse_events()
        if protocol == StreamProtocol.WEBSOCKET and not self.protocol.automatic:
            return websocket_events()

        async def automatic_events() -> AsyncIterator[StreamEvent]:
            try:
                async for event in websocket_events():
                    yield event
            except StreamConnectionError:
                async for event in sse_events():
                    yield event

        return automatic_events()

    def _resolve_session_identity(self, session: AgentSession | None, resolved_id: str) -> None:
        if session is None or not resolved_id or session.session_id == resolved_id:
            return
        previous_id = session.session_id
        self.sessions.update_id(previous_id, resolved_id, session)
        if session.run_context.last_request is not None:
            session.run_context.last_request.session_id = resolved_id

    async def _session_status(self, session_id: str) -> dict[str, Any] | None:
        flow_id = await self.resolve_flow_id()
        try:
            response = await self.session_api.get(flow_id, session_id)
        except ApiError as exc:
            if exc.status_code == 404:
                return None
            raise
        if not isinstance(response, dict):
            raise ProtocolError("Session status response must be an object")
        return response

    async def _new_session_id(self) -> str:
        return await self.session_api.create_session_id()

    def _observe_tool_call(self, session: AgentSession, event: StreamEvent) -> None:
        """Synchronously mark a tool call as observed before concurrent dispatch.

        Recovery safety must not depend on the dispatch task getting a chance
        to run: the producer can reach EOF/close in the same loop iteration
        (e.g. a tool event immediately followed by stream end), and an
        unobserved tool side effect would wrongly permit an automatic restart.
        """
        if event.event not in {EventType.CLIENT_TOOL, EventType.MCP_TOOL, EventType.BUILT_IN}:
            return
        if session.state in {
            SessionState.PAUSING,
            SessionState.PAUSED,
            SessionState.CANCELLED,
            SessionState.INTERRUPTED,
        }:
            return
        session._tool_execution_observed = True
        session._state = SessionState.TOOL_CALLING

    async def _dispatch_tool_event(self, session: AgentSession, event: StreamEvent) -> None:
        if event.event not in {EventType.CLIENT_TOOL, EventType.MCP_TOOL, EventType.BUILT_IN}:
            return
        if session.state in {
            SessionState.PAUSING,
            SessionState.PAUSED,
            SessionState.CANCELLED,
            SessionState.INTERRUPTED,
        }:
            return
        session._tool_execution_observed = True
        session._state = SessionState.TOOL_CALLING
        generation = session.run_context.recovery_generation
        cancellation = session._tool_cancellation
        flow_id = await self.resolve_flow_id()
        try:
            try:
                call = ToolCall.from_event(
                    event,
                    default_flow_id=flow_id,
                    default_session_id=session.session_id,
                )
            except ValueError as exc:
                raise ProtocolError("Invalid client tool event") from exc
            call.run_id = call.run_id or session.run_context.run_id
            tool_hooks = [*self._tool_hooks, *session._tool_hooks]
            permission_hooks = [*self._permission_hooks, *session._permission_hooks]
            context: ToolExecutionContext

            def dispatch_script_call(script_call: ToolCall) -> Any:
                # The outer run_code already passed the gate; the script's own
                # calls keep the hook chain but skip a second user prompt.
                return self.tools.dispatch(
                    context,
                    script_call,
                    tool_hooks=tool_hooks,
                    permission_hooks=permission_hooks,
                    pre_approved=True,
                )

            context = ToolExecutionContext(
                session_id=session.session_id,
                run_id=call.run_id,
                task_id=call.id,
                request_mode=session.run_context.request_type,
                flow_id=flow_id,
                message_id=call.message_id,
                chat_request=session.run_context.last_request,
                allowed_tools=_request_tool_names(session.run_context.last_request),
                workspace=self.workspace_for(flow_id, session.session_id),
                cancellation_requested=lambda: cancellation.cancelled,
                dispatch_script_call=dispatch_script_call,
                capabilities={
                    "requested_skill_names": list(session.run_context.requested_skill_names),
                    "skill_diagnostics": list(session.run_context.skill_diagnostics),
                    # Phase 20.1 (S-2): schedule_create persists the effective
                    # run policy (reasoning/model) of the current request.
                    "reasoning": (
                        session.run_context.last_request.reasoning_enabled
                        if session.run_context.last_request is not None
                        else None
                    ),
                    "model": (
                        session.run_context.last_request.model_key
                        if session.run_context.last_request is not None
                        else None
                    ),
                },
            )
            result = await self.tools.dispatch(
                context,
                call,
                tool_hooks=tool_hooks,
                permission_hooks=permission_hooks,
            )
            # Late results after abort/pause must not drive a terminated run; the server
            # marks unfinished calls cancelled at its cancel/pause checkpoint.
            if (
                session.run_context.recovery_generation != generation
                or cancellation.cancelled
                or session.state
                in {
                    SessionState.PAUSING,
                    SessionState.PAUSED,
                    SessionState.SUSPENDED,
                    SessionState.CANCELLED,
                    SessionState.INTERRUPTED,
                }
            ):
                log.debug(
                    "Discarding late tool result for call %s in session %s",
                    call.id,
                    session.session_id,
                )
                return
            payload = self.tool_reporter.build_payload(call, result)
            session._pending_tool_results[call.id] = payload
            outcome = await self.tool_reporter.report_payload(payload)
            if outcome.terminal:
                session._pending_tool_results.pop(call.id, None)
            if outcome.status is not ReportStatus.REPORTED:
                if not outcome.persisted:
                    session._automatic_recovery_safe = False
                await session._notify_stream_error(
                    ToolExecutionError(f"Failed to report tool result for call {call.id}")
                )
        finally:
            if session.state is SessionState.TOOL_CALLING:
                session._state = SessionState.STREAMING


async def _drain_stored_report(stream: SessionStream) -> None:
    try:
        async for _ in stream:
            pass
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("Stored-report resume stream failed", exc_info=True)
    finally:
        await stream.aclose()


def _item_name(item: Any) -> str | None:
    if isinstance(item, str):
        return item.strip() or None
    if isinstance(item, Mapping) and isinstance(item.get("name"), str):
        return item["name"].strip() or None
    return None


def _request_tool_names(request: ChatRequest | None) -> frozenset[str] | None:
    if request is None or request.available_tools is None:
        return None
    names: set[str] = set()
    for item in request.available_tools:
        if isinstance(item, str) and item.strip():
            names.add(item)
        elif isinstance(item, Mapping):
            name = item.get("name")
            if isinstance(name, str) and name.strip():
                names.add(name)
    return frozenset(names)


EnumT = TypeVar("EnumT")


def _enum_value(enum_type: type[EnumT], value: EnumT | str) -> EnumT:
    if isinstance(value, enum_type):
        return value
    try:
        return enum_type(str(value).lower())  # type: ignore[call-arg]
    except ValueError as exc:
        raise ConfigurationError(f"Unsupported {enum_type.__name__}: {value}") from exc


_CLIENT_IDENTITY_LOCK = threading.Lock()


def _load_or_create_client_id(identity_path: str | Path | None) -> str:
    path = Path(identity_path) if identity_path else Path.home() / ".taiyiflow" / "client-id"
    try:
        with _CLIENT_IDENTITY_LOCK:
            if path.exists():
                value = path.read_text(encoding="utf-8").strip()
                if value:
                    return value
            path.parent.mkdir(parents=True, exist_ok=True)
            value = str(uuid.uuid4())
            temporary = path.with_name(f".{path.name}.{uuid.uuid4()}.tmp")
            try:
                temporary.write_text(value, encoding="utf-8")
                os.chmod(temporary, 0o600)
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            return value
    except OSError as exc:
        raise ConfigurationError(f"Unable to persist client identity at {path}") from exc
