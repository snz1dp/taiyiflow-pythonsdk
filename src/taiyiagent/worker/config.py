from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Literal, TypeVar, cast

from ..browser import BrowserMode, BrowserSettings
from ..defaults import MAX_RELATION_SESSIONS, ImageGeneration, RequestDefaults
from ..errors import ConfigurationError
from ..hooks import PermissionPolicy
from ..models import RecoveryPolicy
from ..security import (
    BrowserPermissionMode,
    PermissionRule,
    PermissionSettings,
    ToolCategory,
    WriteConfirmation,
)
from ..skills import SkillSyncMode
from .auth import WorkerAuth
from .credentials import EncryptedFileCredentialStore
from .identity import WorkerRole


class AuthType(StrEnum):
    API_KEY = "api_key"
    JWT = "jwt"
    PERSISTENT_TOKEN = "persistent_token"  # noqa: S105
    SSO_TICKET = "sso_ticket"
    # Worker 用 RSA 私钥自签短时效的 RS256 令牌；token 是签发方标识
    RS256_PRIVATE_KEY = "rs256_private_key"  # noqa: S105


class ApprovalChannel(StrEnum):
    PLATFORM = "platform"
    LOCAL = "local"


@dataclass(frozen=True)
class WorkerAuthConfig:
    type: AuthType
    token_secret: str = ""
    device_id: str = ""
    credential_file: Path | None = None
    key_file: Path | None = None
    # Name of the environment variable holding the optional tyac- principal
    # credential; never the credential itself.
    principal_credential_secret: str = ""
    # Name of the environment variable holding the RSA private key for
    # ``rs256_private_key``; never the key itself.
    private_key_secret: str = ""
    # Deployment-provided JSON file (worker.yml ``auth.secrets-file``) holding the
    # plaintext ``token``, the optional ``private-key`` and the optional
    # ``principal-credential``. Only the path is kept here; the values are read by
    # ``create_auth()`` and never stored on the config. Mutually exclusive with
    # the ``*_secret`` names above.
    secrets_file: Path | None = None

    def __post_init__(self) -> None:
        if self.secrets_file is None:
            return
        conflicts = [
            f"auth.{name}"
            for name, value in (
                ("token-secret", self.token_secret),
                ("principal-credential-secret", self.principal_credential_secret),
                ("private-key-secret", self.private_key_secret),
            )
            if value.strip()
        ]
        if conflicts:
            raise ConfigurationError(
                "auth.secrets-file cannot be combined with "
                + " or ".join(conflicts)
                + f": {self.secrets_file}"
            )


@dataclass(frozen=True)
class WorkerIdentityConfig:
    worker_id: str = ""
    display_name: str = ""
    role: WorkerRole = WorkerRole.COLLABORATION_WORKER
    abilities: tuple[str, ...] = ()
    # Explicit session-ownership principal; empty follows the auth form
    # (tyac-/service account: connection.ready principal_id; persistent token: none).
    principal_id: str = ""
    # Handshake device-name; empty uses the hostname cut to 64 characters.
    device_name: str = ""


@dataclass(frozen=True)
class WorkerApprovalConfig:
    channel: ApprovalChannel = ApprovalChannel.PLATFORM


@dataclass(frozen=True)
class WorkerPermissionRuleConfig:
    action: str = ""
    tool_name: str = ""
    command_prefix: str = ""


@dataclass(frozen=True)
class WorkerPermissionConfig:
    """Fine-grained gate settings (worker.yml ``permission:``); mirrors the constructor-level
    PermissionSettings entry. Invalid entries fall back stricter or are dropped."""

    rules: tuple[WorkerPermissionRuleConfig, ...] = ()
    write_confirmation: str = ""
    categories: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "categories", MappingProxyType(dict(self.categories)))

    def to_settings(
        self,
        policy: PermissionPolicy,
        browser_permission_mode: str | None = None,
    ) -> PermissionSettings:
        rules = []
        for rule in self.rules:
            normalized = PermissionRule.of(rule.action, rule.tool_name, rule.command_prefix)
            if normalized is not None:
                rules.append(normalized)
        categories: dict[ToolCategory, PermissionPolicy] = {}
        for key, value in self.categories.items():
            category = ToolCategory.from_key(key)
            category_policy = PermissionPolicy.from_key(value)
            if category is not None and category_policy is not None:
                categories[category] = category_policy
        return PermissionSettings(
            policy=policy,
            rules=rules,
            write_confirmation=WriteConfirmation.of(self.write_confirmation),
            browser_permission_mode=BrowserPermissionMode.of(browser_permission_mode),
            category_policies=categories,
        )


@dataclass(frozen=True)
class WorkerRequestConfig:
    """First-frame request defaults and opt-in instruction directories (worker.yml
    ``request:``); mirrors the constructor-level RequestDefaults entry."""

    request_type: str = ""
    input_type: str = "chat"
    output_type: str = "chat"
    model: str = ""
    reasoning: bool | None = None
    internet_search: bool | None = None
    knowledge_scopes: tuple[str, ...] = ()
    knowledge_docs: tuple[str, ...] = ()
    auto_loop_enabled: bool = False
    auto_loop_max_rounds: int | None = None
    image_generation: ImageGeneration = ImageGeneration.AUTO
    group_id: str = ""
    relation_sessions: tuple[str, ...] = ()
    agent_app_id: str = ""
    agent_app_owner_id: str = ""
    client_context_dir: str = ""
    long_term_memory_enabled: bool | None = None
    cross_session_memory_enabled: bool | None = None
    instruction_directories: tuple[Path, ...] = ()
    client_type: str = ""
    # Fallback for dispatches whose payload carries no flow_id; empty keeps the
    # fail-fast behavior unless the platform advertises a default flow.
    default_flow_id: str = ""

    def __post_init__(self) -> None:
        if self.request_type and self.request_type not in {"ask", "agent", "plan"}:
            raise ConfigurationError("Unsupported request.request-type")
        if self.client_type and self.client_type not in {"web", "device", "cli", "desktop"}:
            raise ConfigurationError("Unsupported request.client-type")
        if not self.input_type.strip() or not self.output_type.strip():
            raise ConfigurationError("request.input-type and request.output-type must not be blank")
        if self.auto_loop_max_rounds is not None and self.auto_loop_max_rounds < 0:
            raise ConfigurationError("request.auto-loop-max-rounds must be >= 0")
        normalized: list[str] = []
        for session_id in self.relation_sessions:
            if not session_id.strip():
                raise ConfigurationError("request.relation-sessions entries must not be blank")
            trimmed = session_id.strip()
            if trimmed not in normalized:
                normalized.append(trimmed)
        if len(normalized) > MAX_RELATION_SESSIONS:
            raise ConfigurationError(
                f"request.relation-sessions supports at most {MAX_RELATION_SESSIONS} sessions"
            )
        object.__setattr__(self, "relation_sessions", tuple(normalized))

    def create_defaults(self) -> RequestDefaults:
        return RequestDefaults(
            request_type=(
                cast(Literal["ask", "agent", "plan"], self.request_type)
                if self.request_type
                else None
            ),
            input_type=self.input_type,
            output_type=self.output_type,
            model=self.model or None,
            reasoning=self.reasoning,
            internet_search=self.internet_search,
            knowledge_scopes=list(self.knowledge_scopes) or None,
            knowledge_docs=list(self.knowledge_docs) or None,
            auto_loop_enabled=self.auto_loop_enabled,
            auto_loop_max_rounds=self.auto_loop_max_rounds,
            image_generation=self.image_generation,
            group_id=self.group_id or None,
            relation_sessions=self.relation_sessions,
            agent_app_id=self.agent_app_id or None,
            agent_app_owner_id=self.agent_app_owner_id or None,
            client_context_dir=self.client_context_dir or None,
            long_term_memory_enabled=self.long_term_memory_enabled,
            cross_session_memory_enabled=self.cross_session_memory_enabled,
        )


@dataclass(frozen=True)
class WorkerExecutionConfig:
    concurrency: int = 3
    connect_timeout: float = 15.0
    drain_timeout: float = 30.0
    request_timeout: float = 30.0
    stream_idle_timeout: float = 1200.0
    tool_execution_timeout: float | None = None

    def __post_init__(self) -> None:
        if (
            self.concurrency <= 0
            or min(self.connect_timeout, self.drain_timeout, self.request_timeout) <= 0
        ):
            raise ConfigurationError("Worker concurrency and timeouts must be positive")
        if self.stream_idle_timeout < 0:
            raise ConfigurationError("execution.stream-idle-timeout must be non-negative")
        if self.tool_execution_timeout is not None and self.tool_execution_timeout <= 0:
            raise ConfigurationError("execution.tool-execution-timeout must be positive")


@dataclass(frozen=True)
class WorkerHealthCheckConfig:
    """Local liveness endpoint (worker.yml ``health_check:``); port 0 disables it."""

    port: int = 0
    host: str = "127.0.0.1"

    def __post_init__(self) -> None:
        if not 0 <= self.port <= 65535:
            raise ConfigurationError("health_check.port must be between 0 and 65535")
        if not self.host.strip():
            raise ConfigurationError("health_check.host must not be blank")


@dataclass(frozen=True)
class WorkerExtensionsConfig:
    identity_validator: str = ""
    worker_registrar: str = ""
    task_handler: str = ""
    task_reporter: str = ""
    approval_handler: str = ""
    approval_audit: str = ""
    subtask_mcp_resolver: str = ""
    hooks: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkerOutboxConfig:
    max_entries: int = 1000
    max_entry_bytes: int = 1024 * 1024
    max_total_bytes: int = 16 * 1024 * 1024
    max_retries: int = 32

    def __post_init__(self) -> None:
        if min(self.max_entries, self.max_entry_bytes, self.max_total_bytes, self.max_retries) <= 0:
            raise ConfigurationError("Worker outbox limits must be positive")


@dataclass(frozen=True)
class WorkerSkillsConfig:
    enabled: bool = True
    platform_enabled: bool = True
    workspace_dir: Path | None = None
    user_dir: Path | None = None
    compat_dir: Path | None = None
    default_names: tuple[str, ...] = ()
    bundled_resources: tuple[str, ...] = ()
    tolerate_platform_failure: bool = True
    sync_mode: SkillSyncMode = SkillSyncMode.DISABLED

    def __post_init__(self) -> None:
        if self.sync_mode is not SkillSyncMode.DISABLED:
            raise ConfigurationError("Only skills.sync-mode=DISABLED is supported by the runtime")


@dataclass(frozen=True)
class WorkerMcpConfig:
    enabled: bool = True
    request_timeout: float = 30.0

    def __post_init__(self) -> None:
        if self.request_timeout <= 0:
            raise ConfigurationError("mcp.request-timeout must be positive")


@dataclass(frozen=True)
class WorkerBrowserConfig:
    mode: BrowserMode = BrowserMode.DISABLED
    executable_path: Path | None = None
    launch_arguments: tuple[str, ...] = ()
    action_timeout: float = 15.0
    max_pages_per_session: int = 10
    max_read_text_characters: int = 8000
    max_console_messages: int = 200
    max_screenshot_bytes: int = 10 * 1024 * 1024
    execute_js_enabled: bool = False
    allowed_hosts: frozenset[str] = frozenset()
    allowed_cidrs: frozenset[str] = frozenset()
    remote_endpoint_secret: str = ""
    remote_authorization_secret: str = ""
    permission_mode: str = ""
    login_gate_detection: bool = True
    login_path_patterns: tuple[str, ...] = ()
    sso_login_url: str | None = None

    def create_settings(self, secrets: Mapping[str, str]) -> BrowserSettings:
        endpoint = secrets.get(self.remote_endpoint_secret) if self.remote_endpoint_secret else None
        headers: dict[str, str] = {}
        if self.remote_authorization_secret:
            authorization = secrets.get(self.remote_authorization_secret, "")
            if not authorization.strip():
                raise ConfigurationError(
                    f"Secret is missing or blank: {self.remote_authorization_secret}"
                )
            headers["Authorization"] = authorization
        return BrowserSettings(
            mode=self.mode,
            executable_path=self.executable_path,
            launch_arguments=self.launch_arguments,
            action_timeout=self.action_timeout,
            max_pages_per_session=self.max_pages_per_session,
            max_read_text_characters=self.max_read_text_characters,
            max_console_messages=self.max_console_messages,
            max_screenshot_bytes=self.max_screenshot_bytes,
            execute_js_enabled=self.execute_js_enabled,
            allowed_hosts=self.allowed_hosts,
            allowed_cidrs=self.allowed_cidrs,
            remote_endpoint=endpoint,
            remote_headers=headers,
            login_gate_detection=self.login_gate_detection,
            login_path_patterns=self.login_path_patterns,
            sso_login_url=self.sso_login_url,
        )


@dataclass(frozen=True)
class WorkerShellConfig:
    command_timeout: float = 30.0

    def __post_init__(self) -> None:
        if self.command_timeout <= 0:
            raise ConfigurationError("tools.shell.command-timeout must be positive")


@dataclass(frozen=True)
class WorkerSubtaskConfig:
    max_tasks: int = 16
    max_parallelism: int = 4
    timeout: float = 3600.0

    def __post_init__(self) -> None:
        if self.max_tasks <= 0 or self.max_parallelism <= 0 or self.timeout <= 0:
            raise ConfigurationError("tools.subtask limits must be positive")


@dataclass(frozen=True)
class WorkerRequestUserActionConfig:
    """request_user_action opt-in; execution is still gated on feature_flags.support_suspend."""

    enabled: bool = False


@dataclass(frozen=True)
class WorkerToolsConfig:
    builtin_tools: bool = False
    allowed_shell_commands: tuple[str, ...] = ()
    media: bool = False
    skills: WorkerSkillsConfig = field(default_factory=WorkerSkillsConfig)
    browser: WorkerBrowserConfig = field(default_factory=WorkerBrowserConfig)
    shell: WorkerShellConfig = field(default_factory=WorkerShellConfig)
    subtask: WorkerSubtaskConfig = field(default_factory=WorkerSubtaskConfig)
    request_user_action: WorkerRequestUserActionConfig = field(
        default_factory=WorkerRequestUserActionConfig
    )


@dataclass(frozen=True)
class WorkerConfig:
    base_url: str
    auth: WorkerAuthConfig
    identity: WorkerIdentityConfig
    workspace: Path
    # Service-channel base URL for external tool-result backfill (worker.yml
    # ``service-base-url``, gateway jwt: /taiyi/backend/api route). Optional:
    # when unset, derived from base_url (trailing /taiyi/composer ->
    # /taiyi/backend); see taiyiagent.transport.resolve_service_base_url.
    service_base_url: str = ""
    # Credential-exchange base URL (worker.yml auth-base-url) for persistent
    # tokens: the xeai service's own URL, ending with /xeai. Empty means
    # <origin of base_url>/xeai.
    auth_base_url: str = ""
    # Gateway login-page path fragments (worker.yml top-level login-path-patterns).
    # A declared list replaces the built-in "/login"; empty keeps the default.
    login_path_patterns: tuple[str, ...] = ()
    # Collaboration handshake client-type override (text/agentbot/assistant);
    # empty derives it from the auth form.
    collaboration_client_type: str = ""
    client_id: str = ""
    device_id: str = ""
    recovery_policy: RecoveryPolicy = RecoveryPolicy.AUTO
    permission_policy: PermissionPolicy = PermissionPolicy.CONFIRM
    permission: WorkerPermissionConfig = field(default_factory=WorkerPermissionConfig)
    approval: WorkerApprovalConfig = field(default_factory=WorkerApprovalConfig)
    request: WorkerRequestConfig = field(default_factory=WorkerRequestConfig)
    execution: WorkerExecutionConfig = field(default_factory=WorkerExecutionConfig)
    extensions: WorkerExtensionsConfig = field(default_factory=WorkerExtensionsConfig)
    health_check: WorkerHealthCheckConfig = field(default_factory=WorkerHealthCheckConfig)
    state_dir: Path | None = None
    # The loaded YAML file; the AGENTS.md beside it is installed into the workspace.
    config_path: Path | None = None
    outbox: WorkerOutboxConfig = field(default_factory=WorkerOutboxConfig)
    tools: WorkerToolsConfig = field(default_factory=WorkerToolsConfig)
    mcp: WorkerMcpConfig = field(default_factory=WorkerMcpConfig)

    def __post_init__(self) -> None:
        if not self.base_url.strip():
            raise ConfigurationError("base_url is required")
        if self.collaboration_client_type and self.collaboration_client_type not in {
            "text",
            "agentbot",
            "assistant",
        }:
            raise ConfigurationError("Unsupported collaboration-client-type")

    @classmethod
    def load(
        cls,
        path: str | Path,
        environment: Callable[[str], str | None] | None = None,
    ) -> WorkerConfig:
        try:
            import yaml
        except ImportError as exc:
            raise ConfigurationError(
                "Worker YAML configuration requires the 'worker' extra"
            ) from exc
        config_path = Path(path)
        try:
            raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigurationError("Unable to load worker YAML configuration") from exc
        if not isinstance(raw, dict):
            raise ConfigurationError("Worker configuration must be a mapping")
        resolver = environment if environment is not None else os.environ.get
        resolved = _resolve_environment_variables(raw, resolver)
        assert isinstance(resolved, dict)
        values = _kebab_mapping(resolved)
        auth_values = _section(values, "auth")
        identity_values = _section(values, "identity")
        try:
            return cls(
                base_url=_text(values, "base_url"),
                auth=WorkerAuthConfig(
                    type=_enum(AuthType, _text(auth_values, "type"), "auth.type"),
                    token_secret=_text(auth_values, "token_secret"),
                    device_id=_text(auth_values, "device_id"),
                    credential_file=_path(auth_values.get("credential_file")),
                    key_file=_path(auth_values.get("key_file")),
                    principal_credential_secret=_text(auth_values, "principal_credential_secret"),
                    private_key_secret=_text(auth_values, "private_key_secret"),
                    secrets_file=_path(auth_values.get("secrets_file")),
                ),
                identity=WorkerIdentityConfig(
                    worker_id=_text(identity_values, "worker_id"),
                    display_name=_text(identity_values, "display_name"),
                    role=_enum(
                        WorkerRole,
                        identity_values.get("role", WorkerRole.COLLABORATION_WORKER.value),
                        "identity.role",
                    ),
                    abilities=_strings(identity_values.get("abilities")),
                    principal_id=_text(identity_values, "principal_id"),
                    device_name=_text(identity_values, "device_name"),
                ),
                workspace=_required_path(values, "workspace"),
                service_base_url=_text(values, "service_base_url"),
                auth_base_url=_text(values, "auth_base_url"),
                login_path_patterns=tuple(
                    item for item in _strings(values.get("login_path_patterns")) if item.strip()
                ),
                collaboration_client_type=_text(values, "collaboration_client_type"),
                client_id=_text(values, "client_id"),
                device_id=_text(values, "device_id"),
                recovery_policy=_enum(
                    RecoveryPolicy,
                    values.get("recovery_policy", RecoveryPolicy.AUTO.value),
                    "recovery-policy",
                ),
                permission_policy=_enum(
                    PermissionPolicy,
                    values.get("permission_policy", PermissionPolicy.CONFIRM.value),
                    "permission-policy",
                ),
                permission=_permission(values),
                approval=WorkerApprovalConfig(
                    channel=_enum(
                        ApprovalChannel,
                        _section(values, "approval").get("channel", ApprovalChannel.PLATFORM.value),
                        "approval.channel",
                    )
                ),
                request=_request(values),
                execution=_execution(values),
                extensions=_extensions(values),
                health_check=_health_check(values),
                state_dir=_path(values.get("state_dir")),
                config_path=config_path,
                outbox=_outbox(values),
                tools=_tools(values),
                mcp=_mcp(values),
            )
        except (TypeError, ValueError) as exc:
            if isinstance(exc, ConfigurationError):
                raise
            raise ConfigurationError("Invalid worker configuration") from exc

    def create_auth(
        self,
        secrets: Mapping[str, str],
    ) -> WorkerAuth:
        # Values from auth.secrets-file stay in this call frame and the WorkerAuth;
        # they are never written back onto the config.
        file_secrets = (
            None if self.auth.secrets_file is None else _secrets_file_values(self.auth.secrets_file)
        )
        if file_secrets is not None:
            token = file_secrets[SECRETS_FILE_TOKEN_KEY]
            private_key = file_secrets.get(SECRETS_FILE_PRIVATE_KEY_KEY, "")
        else:
            token = secrets.get(self.auth.token_secret, "") if self.auth.token_secret else ""
            if self.auth.private_key_secret:
                private_key = secrets.get(self.auth.private_key_secret, "")
            else:
                private_key = ""
        if self.auth.type is AuthType.RS256_PRIVATE_KEY:
            if not token.strip():
                raise ConfigurationError(
                    f"Secret is missing or blank: {self.auth.token_secret or '<unset>'}"
                )
            if not private_key.strip():
                source = (
                    f"'{SECRETS_FILE_PRIVATE_KEY_KEY}' key of auth.secrets-file"
                    if file_secrets is not None
                    else self.auth.private_key_secret or "<unset>"
                )
                raise ConfigurationError(f"Secret is missing or blank: {source}")
            auth = WorkerAuth.rs256_private_key(token, private_key)
        elif self.auth.type in (AuthType.PERSISTENT_TOKEN, AuthType.SSO_TICKET):
            if self.auth.credential_file is None or self.auth.key_file is None:
                raise ConfigurationError(
                    "auth.credential-file and auth.key-file are required for "
                    "persistent tokens and SSO tickets"
                )
            store = EncryptedFileCredentialStore(
                self.auth.credential_file,
                self.auth.key_file,
                workspace=self.workspace,
            )
            if self.auth.type is AuthType.SSO_TICKET:
                if not token.strip():
                    raise ConfigurationError(
                        "A deploy ticket is required for sso_ticket: put it in the "
                        f"{SECRETS_FILE_TOKEN_KEY} key of the secrets file or the environment "
                        "variable named by auth.token-secret"
                    )
                auth = WorkerAuth.sso_ticket(
                    token,
                    store,
                    device_id=self.auth.device_id or self.device_id,
                )
            else:
                auth = WorkerAuth.persistent_token(
                    token,
                    self.auth.device_id or self.device_id,
                    store,
                )
        else:
            if not token.strip():
                raise ConfigurationError(
                    f"Secret is missing or blank: {self.auth.token_secret or '<unset>'}"
                )
            auth = (
                WorkerAuth.api_key(token)
                if self.auth.type is AuthType.API_KEY
                else WorkerAuth.jwt(token)
            )
        return self._with_principal_credential(auth, secrets, file_secrets)

    def _with_principal_credential(
        self,
        auth: WorkerAuth,
        secrets: Mapping[str, str],
        file_secrets: Mapping[str, str] | None = None,
    ) -> WorkerAuth:
        if file_secrets is not None:
            credential = file_secrets.get(SECRETS_FILE_PRINCIPAL_CREDENTIAL_KEY, "")
            # The key is optional; an absent one leaves the base credential untouched.
            return auth.with_principal_credential(credential) if credential else auth
        name = self.auth.principal_credential_secret
        if not name:
            return auth
        credential = secrets.get(name, "")
        if not credential.strip():
            raise ConfigurationError(f"Secret is missing or blank: {name}")
        return auth.with_principal_credential(credential)


SECRETS_FILE_TOKEN_KEY = "token"  # noqa: S105 - JSON key name, not a credential
SECRETS_FILE_PRINCIPAL_CREDENTIAL_KEY = "principal-credential"
SECRETS_FILE_PRIVATE_KEY_KEY = "private-key"


def _secrets_file_values(path: Path) -> dict[str, str]:
    """Read the plaintext secrets referenced by ``auth.secrets-file``.

    Every failure names only the path and the problem kind; the file contents
    never reach an exception message (the original error is not chained).
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise ConfigurationError(f"Unable to read auth.secrets-file: {path}") from None
    try:
        raw: object = json.loads(text)
    except ValueError:
        raise ConfigurationError(f"auth.secrets-file is not valid JSON: {path}") from None
    if not isinstance(raw, dict):
        raise ConfigurationError(f"auth.secrets-file must contain a JSON object: {path}")
    token = raw.get(SECRETS_FILE_TOKEN_KEY)
    if not isinstance(token, str) or not token.strip():
        raise ConfigurationError(f"auth.secrets-file is missing the 'token' key: {path}")
    private_key = raw.get(SECRETS_FILE_PRIVATE_KEY_KEY)
    if private_key is not None and not isinstance(private_key, str):
        raise ConfigurationError(
            f"auth.secrets-file has an invalid '{SECRETS_FILE_PRIVATE_KEY_KEY}' key: {path}"
        )
    credential = raw.get(SECRETS_FILE_PRINCIPAL_CREDENTIAL_KEY)
    if credential is not None and not isinstance(credential, str):
        raise ConfigurationError(
            f"auth.secrets-file has an invalid '{SECRETS_FILE_PRINCIPAL_CREDENTIAL_KEY}' key: "
            f"{path}"
        )
    # Same handling as the env-var path: surrounding whitespace is not part of a
    # credential, and a whitespace-only principal credential counts as absent.
    return {
        SECRETS_FILE_TOKEN_KEY: token.strip(),
        SECRETS_FILE_PRINCIPAL_CREDENTIAL_KEY: (credential or "").strip(),
        SECRETS_FILE_PRIVATE_KEY_KEY: (private_key or "").strip(),
    }


E = TypeVar("E", bound=StrEnum)


def _section(values: dict[str, object], name: str) -> dict[str, object]:
    value = values.get(name, {})
    if not isinstance(value, dict):
        raise ConfigurationError(f"{name} must be a mapping")
    return _kebab_mapping(value)


def _kebab_mapping(values: dict[object, object]) -> dict[str, object]:
    return {str(key).replace("-", "_"): value for key, value in values.items()}


def _text(values: Mapping[str, object], name: str, default: str = "") -> str:
    value = values.get(name, default)
    return value if isinstance(value, str) else str(value)


def _path(value: object) -> Path | None:
    return Path(value) if isinstance(value, str) and value.strip() else None


def _required_path(values: Mapping[str, object], name: str) -> Path:
    path = _path(values.get(name))
    if path is None:
        raise ConfigurationError(f"{name} is required")
    return path


def _enum(enum_type: type[E], value: object, name: str) -> E:
    text = str(value)
    try:
        return enum_type(text.lower())
    except ValueError:
        try:
            return enum_type(text.upper())
        except ValueError as exc:
            raise ConfigurationError(f"Unsupported {name}") from exc


def _strings(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigurationError("Expected a list of strings")
    return tuple(value)


def _integer(value: object, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise ConfigurationError("Expected an integer")
    return int(value)


def _number(values: Mapping[str, object], name: str, default: float) -> float:
    value = values.get(name, default)
    if isinstance(value, bool):
        raise ConfigurationError(f"{name} must be numeric")
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        return _duration(value)
    raise ConfigurationError(f"{name} must be numeric")


def _duration(value: str) -> float:
    match = re.fullmatch(
        r"PT(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
        r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?",
        value,
        flags=re.IGNORECASE,
    )
    if match is None or not any(match.groupdict().values()):
        raise ConfigurationError("Duration must use ISO-8601 PT format")
    return (
        float(match.group("hours") or 0) * 3600
        + float(match.group("minutes") or 0) * 60
        + float(match.group("seconds") or 0)
    )


def _request(values: dict[str, object]) -> WorkerRequestConfig:
    section = {
        key: value for key, value in _section(values, "request").items() if value is not None
    }
    rounds = section.get("auto_loop_max_rounds")
    return WorkerRequestConfig(
        request_type=_text(section, "request_type"),
        input_type=_text(section, "input_type", "chat"),
        output_type=_text(section, "output_type", "chat"),
        model=_text(section, "model"),
        reasoning=_optional_boolean(section.get("reasoning")),
        internet_search=_optional_boolean(section.get("internet_search")),
        knowledge_scopes=_strings(section.get("knowledge_scopes")),
        knowledge_docs=_strings(section.get("knowledge_docs")),
        auto_loop_enabled=_boolean_value(section.get("auto_loop_enabled"), False),
        auto_loop_max_rounds=None if rounds is None else _integer(rounds, 0),
        image_generation=_enum(
            ImageGeneration,
            section.get("image_generation", ImageGeneration.AUTO.value),
            "request.image-generation",
        ),
        group_id=_text(section, "group_id"),
        relation_sessions=_strings(section.get("relation_sessions")),
        agent_app_id=_text(section, "agent_app_id"),
        agent_app_owner_id=_text(section, "agent_app_owner_id"),
        client_context_dir=_text(section, "client_context_dir"),
        long_term_memory_enabled=_optional_boolean(section.get("long_term_memory_enabled")),
        cross_session_memory_enabled=_optional_boolean(section.get("cross_session_memory_enabled")),
        instruction_directories=tuple(
            Path(item) for item in _strings(section.get("instruction_directories"))
        ),
        client_type=_text(section, "client_type"),
        default_flow_id=_text(section, "default_flow_id"),
    )


def _execution(values: dict[str, object]) -> WorkerExecutionConfig:
    section = _section(values, "execution")
    tool_timeout = section.get("tool_execution_timeout")
    return WorkerExecutionConfig(
        concurrency=_integer(section.get("concurrency"), 3),
        connect_timeout=_number(section, "connect_timeout", 15.0),
        drain_timeout=_number(section, "drain_timeout", 30.0),
        request_timeout=_number(section, "request_timeout", 30.0),
        stream_idle_timeout=_number(section, "stream_idle_timeout", 1200.0),
        tool_execution_timeout=(
            None if tool_timeout is None else _number(section, "tool_execution_timeout", 0.0)
        ),
    )


def _extensions(values: dict[str, object]) -> WorkerExtensionsConfig:
    section = _section(values, "extensions")
    return WorkerExtensionsConfig(
        identity_validator=_text(section, "identity_validator"),
        worker_registrar=_text(section, "worker_registrar"),
        task_handler=_text(section, "task_handler"),
        task_reporter=_text(section, "task_reporter"),
        approval_handler=_text(section, "approval_handler"),
        approval_audit=_text(section, "approval_audit"),
        subtask_mcp_resolver=_text(section, "subtask_mcp_resolver"),
        hooks=_strings(section.get("hooks")),
    )


def _health_check(values: dict[str, object]) -> WorkerHealthCheckConfig:
    section = _section(values, "health_check")
    return WorkerHealthCheckConfig(
        port=_integer(section.get("port"), 0),
        host=_text(section, "host", "127.0.0.1"),
    )


def _permission(values: dict[str, object]) -> WorkerPermissionConfig:
    section = _section(values, "permission")
    raw_rules = section.get("rules")
    rules: list[WorkerPermissionRuleConfig] = []
    if raw_rules is not None:
        if not isinstance(raw_rules, list):
            raise ConfigurationError("permission.rules must be a list")
        for entry in raw_rules:
            if not isinstance(entry, dict):
                raise ConfigurationError("permission.rules entries must be mappings")
            rule = _kebab_mapping(entry)
            rules.append(
                WorkerPermissionRuleConfig(
                    action=_text(rule, "action"),
                    tool_name=_text(rule, "tool_name"),
                    command_prefix=_text(rule, "command_prefix"),
                )
            )
    raw_categories = section.get("categories")
    categories: dict[str, str] = {}
    if raw_categories is not None:
        if not isinstance(raw_categories, dict):
            raise ConfigurationError("permission.categories must be a mapping")
        for key, value in raw_categories.items():
            categories[str(key)] = "" if value is None else str(value)
    return WorkerPermissionConfig(
        rules=tuple(rules),
        write_confirmation=_text(section, "write_confirmation"),
        categories=categories,
    )


def _outbox(values: dict[str, object]) -> WorkerOutboxConfig:
    section = _section(values, "outbox")
    return WorkerOutboxConfig(
        max_entries=_integer(section.get("max_entries"), 1000),
        max_entry_bytes=_integer(section.get("max_entry_bytes"), 1024 * 1024),
        max_total_bytes=_integer(section.get("max_total_bytes"), 16 * 1024 * 1024),
        max_retries=_integer(section.get("max_retries"), 32),
    )


def _mcp(values: dict[str, object]) -> WorkerMcpConfig:
    section = _section(values, "mcp")
    return WorkerMcpConfig(
        enabled=_boolean_value(section.get("enabled"), True),
        request_timeout=_number(section, "request_timeout", 30.0),
    )


def _tools(values: dict[str, object]) -> WorkerToolsConfig:
    section = _section(values, "tools")
    skills = _section(section, "skills")
    browser = _section(section, "browser")
    shell = _section(section, "shell")
    subtask = _section(section, "subtask")
    request_user_action = _section(section, "request_user_action")
    return WorkerToolsConfig(
        builtin_tools=_boolean_value(section.get("builtin_tools"), False),
        allowed_shell_commands=_strings(section.get("allowed_shell_commands")),
        media=_boolean_value(section.get("media"), False),
        shell=WorkerShellConfig(command_timeout=_number(shell, "command_timeout", 30.0)),
        subtask=WorkerSubtaskConfig(
            max_tasks=_integer(subtask.get("max_tasks"), 16),
            max_parallelism=_integer(subtask.get("max_parallelism"), 4),
            timeout=_number(subtask, "timeout", 3600.0),
        ),
        request_user_action=WorkerRequestUserActionConfig(
            enabled=_boolean_value(request_user_action.get("enabled"), False)
        ),
        skills=WorkerSkillsConfig(
            enabled=_boolean_value(skills.get("enabled"), True),
            platform_enabled=_boolean_value(skills.get("platform_enabled"), True),
            workspace_dir=_path(skills.get("workspace_dir")),
            user_dir=_path(skills.get("user_dir")),
            compat_dir=_path(skills.get("compat_dir")),
            default_names=_strings(skills.get("default_names")),
            bundled_resources=_strings(skills.get("bundled_resources")),
            tolerate_platform_failure=_boolean_value(skills.get("tolerate_platform_failure"), True),
            sync_mode=_enum(
                SkillSyncMode,
                skills.get("sync_mode", SkillSyncMode.DISABLED.value),
                "skills.sync-mode",
            ),
        ),
        browser=WorkerBrowserConfig(
            mode=_enum(
                BrowserMode,
                browser.get("mode", BrowserMode.DISABLED.value),
                "browser.mode",
            ),
            executable_path=_path(browser.get("executable_path")),
            launch_arguments=_strings(browser.get("launch_arguments")),
            action_timeout=_number(browser, "action_timeout", 15.0),
            max_pages_per_session=_integer(browser.get("max_pages_per_session"), 10),
            max_read_text_characters=_integer(browser.get("max_read_text_characters"), 8000),
            max_console_messages=_integer(browser.get("max_console_messages"), 200),
            max_screenshot_bytes=_integer(browser.get("max_screenshot_bytes"), 10 * 1024 * 1024),
            execute_js_enabled=_boolean_value(browser.get("execute_js_enabled"), False),
            allowed_hosts=frozenset(_strings(browser.get("allowed_hosts"))),
            allowed_cidrs=frozenset(_strings(browser.get("allowed_cidrs"))),
            remote_endpoint_secret=_text(browser, "remote_endpoint_secret"),
            remote_authorization_secret=_text(browser, "remote_authorization_secret"),
            permission_mode=_text(browser, "permission_mode"),
            login_gate_detection=_boolean_value(browser.get("login_gate_detection"), True),
            login_path_patterns=_strings(browser.get("login_path_patterns")),
            sso_login_url=_optional_text(browser.get("sso_login_url")),
        ),
    )


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigurationError("Expected a string")
    return value.strip() or None


def _coerce_bool(value: object) -> bool:
    """Coerce a YAML/env-injected scalar to bool.

    YAML native booleans (``true``/``false``) arrive as ``bool``. Environment-variable
    placeholders (``${VAR:default}``) always expand to ``str``, so we accept the common
    textual forms (``true``/``false``/``yes``/``no``/``1``/``0``, case-insensitive) the
    same way ``_integer`` accepts string scalars. This mirrors Java SDK behaviour where
    Jackson coerces injected strings to primitive booleans.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1", "on"):
            return True
        if lowered in ("false", "no", "0", "off"):
            return False
    raise ConfigurationError("Expected a boolean")


def _boolean_value(value: object, default: bool) -> bool:
    if value is None:
        return default
    return _coerce_bool(value)


def _optional_boolean(value: object) -> bool | None:
    if value is None:
        return None
    return _coerce_bool(value)


def _resolve_environment_variables(
    node: object,
    resolver: Callable[[str], str | None],
) -> object:
    """Recursively replace ``${ENV_VAR}`` / ``${ENV_VAR:default}`` placeholders in every
    string scalar. A placeholder whose variable is unset and carries no default fails fast,
    reporting only the variable name — never its value. ``$${...}`` escapes to a literal
    ``${...}`` without lookup."""
    if isinstance(node, dict):
        return {key: _resolve_environment_variables(value, resolver) for key, value in node.items()}
    if isinstance(node, list):
        return [_resolve_environment_variables(item, resolver) for item in node]
    if isinstance(node, str):
        return _resolve_placeholder(node, resolver)
    return node


def _resolve_placeholder(
    raw: str,
    resolver: Callable[[str], str | None],
) -> str:
    if "$" not in raw or "{" not in raw:
        return raw
    result: list[str] = []
    unresolved: list[str] = []
    index = 0
    while index < len(raw):
        character = raw[index]
        if character != "$":
            result.append(character)
            index += 1
            continue
        # "$${" escapes to a literal "${" without any environment lookup.
        if index + 2 < len(raw) and raw[index + 1] == "$" and raw[index + 2] == "{":
            result.append("${")
            index += 3
            continue
        # "${NAME}" or "${NAME:default}" placeholder.
        if index + 1 < len(raw) and raw[index + 1] == "{":
            closing = _find_closing_brace(raw, index + 2)
            if closing < 0:
                # Unclosed placeholder: keep verbatim, no lookup.
                result.append(character)
                index += 1
                continue
            expression = raw[index + 2 : closing]
            resolved = _resolve_expression(expression, resolver, unresolved)
            result.append(resolved)
            index = closing + 1
            continue
        # A lone "$" not followed by "{": keep verbatim.
        result.append(character)
        index += 1
    if unresolved:
        raise ConfigurationError(
            "Missing required environment variable(s) for worker configuration: "
            + ", ".join(unresolved)
            + "; set them or provide a ${VAR:default} fallback"
        )
    return "".join(result)


def _resolve_expression(
    expression: str,
    resolver: Callable[[str], str | None],
    unresolved: list[str],
) -> str:
    colon = expression.find(":")
    name = expression if colon < 0 else expression[:colon]
    inline_default = None if colon < 0 else expression[colon + 1 :]
    value = resolver(name)
    if value is not None:
        # The resolved value is itself scanned so a default may nest further placeholders.
        return _resolve_placeholder(value, resolver)
    if inline_default is not None:
        return _resolve_placeholder(inline_default, resolver)
    if name not in unresolved:
        unresolved.append(name)
    return ""


def _find_closing_brace(raw: str, start: int) -> int:
    """Returns the index of the brace closing the placeholder that opens at *start*, or -1."""
    depth = 1
    for index in range(start, len(raw)):
        character = raw[index]
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return index
    return -1
